"""/diagnose — "it worked before, now it doesn't": find what changed, why it broke, and stage the fix.

Evidence it gathers (no AI needed for the first two):
  1. STATIC: every .py in the repo HEAD → syntax, `from bot.x import y` where x/y don't exist,
     third-party imports missing from requirements.txt.
  2. TRACEBACK: last runtime error → failing repo file+line, and which recent commit last touched it.
  3. HISTORY: last commits + their diffs for the suspect files.
  4. AI (Gemini, optional) reads all of it and returns root cause + action:
       revert  → restore file(s) to the last version before the culprit commit
       patch   → line-range fix
       config  → env/requirements/host problem (explained, nothing staged)
     revert/patch are STAGED into the normal /fix push flow → you tap Push.

Usage: /diagnose            (uses last captured runtime error)
       /diagnose <words>    ("buy button stopped working after last update")
"""
from __future__ import annotations

import ast
import asyncio
import base64
import html
import json
import logging
import os
import posixpath
import re
import sys
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from bot import file_push
from bot.file_push import GitHub, GitHubError

log = logging.getLogger(__name__)

PIP_ALIASES = {"telegram": "python-telegram-bot", "dotenv": "python-dotenv", "cryptography": "cryptography",
               "yaml": "pyyaml", "PIL": "pillow", "bs4": "beautifulsoup4", "cv2": "opencv-python",
               "pypdf": "pypdf", "tradelocker": "tradelocker", "openai": "openai", "flask": "flask",
               "requests": "requests", "urllib3": "urllib3"}
MAX_AI_CHARS = 38000


# ───────────────────────── static analysis ─────────────────────────

def _top_level_names(tree: ast.AST) -> set:
    names = set()
    for n in getattr(tree, "body", []):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tg = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in tg:
                for x in ast.walk(t):
                    if isinstance(x, ast.Name):
                        names.add(x.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.If, ast.Try, ast.With)):  # conditional defs/imports
            names |= _top_level_names(n)
            for sub in ("orelse", "finalbody"):
                for s in getattr(n, sub, []):
                    names |= _top_level_names(ast.Module(body=[s], type_ignores=[]))
            for h in getattr(n, "handlers", []):
                names |= _top_level_names(h)
    return names


def static_checks(sources: Dict[str, bytes], requirements: str) -> List[dict]:
    """Return findings: {file, line, kind, msg}."""
    out: List[dict] = []
    trees: Dict[str, ast.AST] = {}
    for path, data in sources.items():
        try:
            trees[path] = ast.parse(data.decode("utf-8"), path)
        except SyntaxError as e:
            out.append({"file": path, "line": e.lineno or 0, "kind": "syntax", "msg": f"syntax error: {e.msg}"})
        except UnicodeDecodeError:
            out.append({"file": path, "line": 0, "kind": "syntax", "msg": "not valid UTF-8"})
    defined = {p: _top_level_names(t) for p, t in trees.items()}
    req = {re.split(r"[<>=!~\[; ]", l.strip(), 1)[0].lower().replace("_", "-")
           for l in requirements.splitlines() if l.strip() and not l.startswith("#")}
    stdlib = set(getattr(sys, "stdlib_module_names", ()))
    local_tops = {p.split("/")[0] for p in sources} | {posixpath.splitext(p)[0] for p in sources if "/" not in p}
    for path, t in trees.items():
        for n in ast.walk(t):
            if isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
                mod = n.module
                cand = [mod.replace(".", "/") + ".py", mod.replace(".", "/") + "/__init__.py"]
                if mod.split(".")[0] in local_tops:
                    hit = next((c for c in cand if c in sources), None)
                    if not hit:
                        out.append({"file": path, "line": n.lineno, "kind": "import",
                                    "msg": f"imports module '{mod}' but {cand[0]} isn't in the repo"})
                        continue
                    for a in n.names:
                        if a.name != "*" and a.name not in defined.get(hit, set()):
                            sub = mod.replace(".", "/") + "/" + a.name + ".py"
                            if sub not in sources:
                                out.append({"file": path, "line": n.lineno, "kind": "import",
                                            "msg": f"imports '{a.name}' from {mod}, but {hit} doesn't define it"})
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                if isinstance(n, ast.ImportFrom) and (n.level or not n.module):
                    continue
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module]
                for m in mods:
                    top = m.split(".")[0]
                    if top in stdlib or top in local_tops or top == "__future__":
                        continue
                    pkg = PIP_ALIASES.get(top, top).lower().replace("_", "-")
                    if pkg not in req and req:
                        # only flag at top level / not inside try (optional deps are normal)
                        out.append({"file": path, "line": n.lineno, "kind": "dep",
                                    "msg": f"imports '{top}' but '{pkg}' isn't in requirements.txt (crashes on a fresh deploy)",
                                    "optional": True})
    # dedupe; drop 'dep' noise inside try/except ImportError blocks
    optional_lines = set()
    for path, t in trees.items():
        for n in ast.walk(t):
            if isinstance(n, ast.Try) and any(
                (h.type is not None and "ImportError" in ast.dump(h.type)) or h.type is None for h in n.handlers
            ):
                for s in ast.walk(n):
                    if hasattr(s, "lineno"):
                        optional_lines.add((path, s.lineno))
    seen, res = set(), []
    for f in out:
        if f["kind"] == "dep" and (f["file"], f["line"]) in optional_lines:
            continue
        k = (f["file"], f["line"], f["msg"])
        if k not in seen:
            seen.add(k)
            res.append(f)
    return res


# ───────────────────────── traceback / history ─────────────────────────

def parse_traceback(tb: str, tree: Dict[str, Any]) -> List[Tuple[str, int]]:
    """Frames that live in the repo, innermost last."""
    frames = []
    for m in re.finditer(r'File "([^"]+\.py)", line (\d+)', tb or ""):
        raw, line = m.group(1).replace("\\", "/"), int(m.group(2))
        parts = raw.split("/")
        for k in range(len(parts)):
            cand = "/".join(parts[k:])
            if cand in tree:
                frames.append((cand, line))
                break
    return frames


def recent_commits(gh: GitHub, n: int = 8) -> List[dict]:
    return gh.req(f"/repos/{gh.repo}/commits?sha={gh.branch}&per_page={n}")


def commit_detail(gh: GitHub, sha: str) -> dict:
    return gh.req(f"/repos/{gh.repo}/commits/{sha}")


def file_at(gh: GitHub, path: str, ref: str) -> Optional[bytes]:
    try:
        r = gh.req(f"/repos/{gh.repo}/contents/{path}?ref={ref}")
        return base64.b64decode(r["content"])
    except GitHubError:
        return None


def window(data: bytes, line: int, radius: int = 25) -> str:
    ls = data.decode("utf-8", "replace").splitlines()
    a, b = max(line - radius - 1, 0), min(line + radius, len(ls))
    return "\n".join(f"{i + 1}{'>>' if i + 1 == line else ': '}{ls[i]}" for i in range(a, b))


# ───────────────────────── AI ─────────────────────────

def _ai_json(system: str, user: str) -> dict:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    primary = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    last = ""
    for mdl in dict.fromkeys([primary, "gemini-2.5-flash-lite", "gemini-2.0-flash"]):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent?key={key}",
                data=json.dumps({"systemInstruction": {"parts": [{"text": system}]},
                                 "contents": [{"role": "user", "parts": [{"text": user}]}],
                                 "generationConfig": {"temperature": 0.1, "maxOutputTokens": 4096,
                                                      "responseMimeType": "application/json"}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                d = json.loads(resp.read().decode())
            raw = "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"]).strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
            return json.loads(raw, strict=False)
        except Exception as e:
            last = str(e)
    raise RuntimeError(f"AI unavailable ({last})")


SYSTEM = (
    "You are a senior Python debugger for a Telegram trading bot (python-telegram-bot, Render/Railway deploy). "
    "The owner says something worked before and is broken now. You get: static-check findings, the last runtime "
    "traceback, recent commits with diffs, and code around the failing line. Find the ROOT CAUSE — often a recent "
    "commit changed something upstream (renamed function, removed import, changed signature, missing env var, new "
    "dependency not in requirements.txt), and the crash shows up somewhere else. Name the culprit commit sha if one exists. "
    'Return ONLY JSON: {"root_cause": "plain English, 1-3 sentences", "culprit_commit": "sha7 or empty", '
    '"what_went_wrong": "why it broke, plain English", "action": "revert|patch|config|none", '
    '"revert_files": ["paths to restore to their pre-culprit version"], '
    '"patch": {"file": "path", "start_line": 1, "end_line": 1, "replace": "code, no line numbers, exact indentation"} or null, '
    '"config_advice": "env var / requirements / host step if action=config"}. '
    "Prefer the smallest change that fixes it. Use revert only if the culprit commit is clearly the cause and the old "
    "version is safe. Use patch line numbers from the numbered code you were given (current HEAD)."
)


# ───────────────────────── core (sync, run in thread) ─────────────────────────

def diagnose(gh: GitHub, st: dict, description: str, last_error: str) -> Dict[str, Any]:
    rep: Dict[str, Any] = {"static": [], "frames": [], "culprit_hits": [], "ai": None, "ai_error": "", "staged": [], "commits": []}
    tree, _ = gh.tree()
    st["tree"], st["tree_ts"] = tree, __import__("time").time()
    pys = [p for p in tree if p.endswith(".py") and not p.startswith(("tests/", "venv/"))][:120]
    sources = {p: gh.blob(tree[p][0]) for p in pys}
    reqs = gh.blob(tree["requirements.txt"][0]).decode() if "requirements.txt" in tree else ""
    rep["static"] = static_checks(sources, reqs)

    frames = parse_traceback(last_error, tree)
    rep["frames"] = frames
    commits = recent_commits(gh, 8)
    rep["commits"] = [(c["sha"][:7], c["commit"]["message"].splitlines()[0][:70], c["commit"]["author"]["date"][:16].replace("T", " "))
                      for c in commits]

    suspect = []
    for f, _ln in reversed(frames):
        if f not in suspect:
            suspect.append(f)
    for fnd in rep["static"]:
        if fnd["kind"] != "dep" and fnd["file"] not in suspect:
            suspect.append(fnd["file"])
    suspect = suspect[:3]

    # files the suspects import from — the real culprit is often upstream (renamed/removed helper)
    related = set()
    for f in suspect:
        try:
            for n in ast.walk(ast.parse(sources[f].decode("utf-8"))):
                if isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    for c_ in (n.module.replace(".", "/") + ".py", n.module.replace(".", "/") + "/__init__.py"):
                        if c_ in sources:
                            related.add(c_)
        except Exception:
            pass
    watch = set(suspect) | related
    diffs, ctx_parts = [], []
    for c in commits[:5]:
        det = commit_detail(gh, c["sha"])
        for fl in det.get("files", []):
            if fl["filename"] in watch or not suspect:
                diffs.append((c["sha"][:7], c["commit"]["message"].splitlines()[0][:70], fl["filename"], fl.get("patch", "")[:5000]))
                if fl["filename"] in watch:
                    rep["culprit_hits"].append((c["sha"][:7], fl["filename"]))
    for f, ln in frames[-3:]:
        ctx_parts.append(f"--- {f} around line {ln} ---\n{window(sources.get(f) or b'', ln)}")

    numbered = ""
    for f in suspect[:1]:
        if f in sources:
            numbered = f"\n\nNUMBERED HEAD OF {f}:\n" + "\n".join(
                f"{i + 1}: {l}" for i, l in enumerate(sources[f].decode("utf-8", "replace").splitlines()))
    usr = (f"OWNER SAYS: {description or '(no description — use the traceback)'}\n\n"
           f"STATIC FINDINGS: {json.dumps([{k: v for k, v in x.items() if k != 'optional'} for x in rep['static']][:25])}\n\n"
           f"LAST TRACEBACK:\n{last_error}\n\n"
           f"RECENT COMMITS (newest first): {json.dumps(rep['commits'])}\n\n"
           "DIFFS TOUCHING SUSPECT FILES:\n" + "\n\n".join(f"[{s}] {m} :: {fn}\n{p}" for s, m, fn, p in diffs) +
           "\n\nCODE AT FAILURE:\n" + "\n\n".join(ctx_parts) + numbered)
    usr = usr[:MAX_AI_CHARS]
    try:
        ai = _ai_json(SYSTEM, usr)
        rep["ai"] = ai
    except Exception as e:
        rep["ai_error"] = str(e)
        return rep

    # ── stage the fix into the normal /fix push flow
    act = (ai.get("action") or "none").lower()
    st["report"].clear()
    if act == "revert":
        sha = (ai.get("culprit_commit") or "").strip()
        full = next((c["sha"] for c in commits if c["sha"].startswith(sha)), "") if sha else ""
        if full:
            det = commit_detail(gh, full)
            parent = det["parents"][0]["sha"] if det.get("parents") else ""
            for path in ai.get("revert_files") or []:
                old = file_at(gh, path, parent) if parent else None
                if old is None:
                    rep["staged"].append(f"❌ {path}: no pre-{sha} version found")
                    continue
                err = file_push.validate(path, old)
                if err:
                    rep["staged"].append(f"❌ {path}: old version invalid ({err})")
                    continue
                st["files"][path] = old
                rep["staged"].append(f"↩️ {path} → version before {sha}")
        else:
            rep["staged"].append("❌ revert asked for but culprit commit not in the last 8 commits")
    elif act == "patch" and ai.get("patch"):
        p = ai["patch"]
        path = file_push.clean_path(str(p.get("file", "")))
        try:
            if not path or path not in sources:
                raise ValueError(f"unknown file {p.get('file')}")
            lines = sources[path].decode("utf-8").split("\n")
            trail = lines[-1] == ""
            if trail:
                lines.pop()
            s, e = int(p["start_line"]), int(p["end_line"])
            if s < 1 or e < s or e > len(lines):
                raise ValueError(f"bad line range {s}-{e} (file has {len(lines)})")
            new = lines[:s - 1] + str(p.get("replace", "")).split("\n") + lines[e:]
            data = ("\n".join(new) + ("\n" if trail else "")).encode()
            err = file_push.validate(path, data)
            if err:
                raise ValueError(f"patched file fails check: {err}")
            st["files"][path] = data
            rep["staged"].append(f"🩹 {path} lines {s}-{e}")
        except Exception as ex:
            rep["staged"].append(f"❌ patch rejected: {ex}")
    if st["files"]:
        st["msg"] = f"Lil Ronin diagnose: {str(ai.get('root_cause', 'fix'))[:120]}"
        for f in st["files"]:
            st["report"].append(f"✏️ {f}")
    return rep


def format_report(rep: Dict[str, Any]) -> str:
    e = lambda s: html.escape(s, quote=False)
    out = ["🩺 <b>DIAGNOSIS</b>"]
    st = rep["static"]
    hard = [x for x in st if x["kind"] != "dep"]
    if hard:
        out.append("\n<b>Broken in repo right now:</b>")
        out += [f"• <code>{e(x['file'])}:{x['line']}</code> {e(x['msg'])}" for x in hard[:8]]
    deps = [x for x in st if x["kind"] == "dep"]
    if deps:
        out.append("\n<b>Missing from requirements.txt:</b>")
        out += [f"• <code>{e(x['file'])}:{x['line']}</code> {e(x['msg'])}" for x in deps[:5]]
    if not st:
        out.append("\n✅ Static check clean: all .py compile, all internal imports resolve.")
    if rep["frames"]:
        f, ln = rep["frames"][-1]
        out.append(f"\n<b>Crash point:</b> <code>{e(f)}:{ln}</code>")
    if rep["culprit_hits"]:
        out.append("<b>Recently changed there:</b> " + ", ".join(f"<code>{s}</code> ({e(fn)})" for s, fn in rep["culprit_hits"][:4]))
    ai = rep["ai"]
    if ai:
        out.append(f"\n🎯 <b>Root cause:</b> {e(str(ai.get('root_cause', '?')))}")
        if ai.get("what_went_wrong"):
            out.append(f"🧩 <b>What went wrong:</b> {e(str(ai['what_went_wrong']))}")
        if ai.get("culprit_commit"):
            out.append(f"🔎 <b>Culprit commit:</b> <code>{e(str(ai['culprit_commit']))}</code>")
        if ai.get("action") == "config" and ai.get("config_advice"):
            out.append(f"⚙️ <b>Do this:</b> {e(str(ai['config_advice']))}")
        if rep["staged"]:
            out.append("\n<b>Fix staged:</b>\n" + "\n".join(e(s) for s in rep["staged"]))
    elif rep["ai_error"]:
        out.append(f"\n⚠️ AI step skipped ({e(rep['ai_error'][:120])}). Findings above are from static checks + history only.")
    if rep["commits"]:
        out.append("\n<b>Recent commits:</b>")
        out += [f"• <code>{s}</code> {e(m)} <i>{d}</i>" for s, m, d in rep["commits"][:5]]
    text = "\n".join(out)
    return text[:3900]


# ───────────────────────── telegram ─────────────────────────

async def cmd_diagnose(update, context) -> None:
    msg = update.effective_message
    if not file_push.is_authorized(update):
        await file_push._deny(update)
        return
    from bot.advisor import get_last_runtime_error
    description = " ".join(context.args or []).strip()
    await msg.reply_text("🩺 Digging through the repo history, imports and the last error…")
    st = file_push._stage(context.user_data)
    st["files"].clear(); st["report"].clear(); st["modes"].clear(); st["msg"] = ""
    try:
        gh = file_push.get_github()
        rep = await asyncio.to_thread(diagnose, gh, st, description, get_last_runtime_error())
    except Exception as e:
        log.exception("diagnose failed")
        await msg.reply_text(f"❌ Diagnosis failed: {e}")
        return
    context.user_data["last_diagnosis"] = format_report(rep)
    kb = file_push._kb(len(st["files"])) if st["files"] else None
    await msg.reply_text(format_report(rep), parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


def register(app) -> None:
    from telegram.ext import CommandHandler
    app.add_handler(CommandHandler("diagnose", cmd_diagnose))
    app.add_handler(CommandHandler("why", cmd_diagnose))

"""Telegram -> GitHub file pusher.

/fix            arm upload mode (10 min). Then drop files in the chat.
/fix + file     (caption "/fix") works without arming too.
Accepts: .py/.txt/.md/.json/... (any text), .pdf/.png/... (binary), .zip (unpacked),
         .patch/.diff (unified diff applied against the repo).
Everything staged is shown in one summary (NEW / CHANGED / unchanged / blocked),
then ONE tap pushes all of it as a single atomic commit.

Env: GITHUB_TOKEN (repo write), GITHUB_REPO (required: your own owner/repo), GITHUB_BRANCH (optional),
     TELEGRAM_CHAT_ID and/or ALLOWED_USER_IDS (comma list) = who may push.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import fnmatch
import hashlib
import html
import io
import json
import logging
import os
import posixpath
import re
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20 * 1024 * 1024        # Telegram bot download limit
MAX_ZIP_UNCOMPRESSED = 120 * 1024 * 1024
MAX_ZIP_ENTRIES = 3000
MAX_PUSH_FILES = 300
ARM_SECONDS = 600
DEBOUNCE_SECONDS = 3.0

TEXT_EXTS = {
    ".py", ".txt", ".md", ".json", ".toml", ".yml", ".yaml", ".html", ".htm", ".css", ".js", ".ts",
    ".sh", ".bat", ".cfg", ".ini", ".env.example", ".csv", ".rst", ".sql", ".xml", ".gitignore",
    ".dockerignore", ".patch", ".diff",
}
TEXT_NAMES = {"Procfile", "Dockerfile", "Makefile", "runtime.txt", "requirements.txt", ".gitignore", ".dockerignore"}

JUNK_PARTS = {"__MACOSX", "__pycache__", ".git", ".idea", ".vscode", "node_modules", ".venv", "venv", ".pytest_cache"}
JUNK_NAMES = {".DS_Store", "Thumbs.db"}
DENY_GLOBS = [".env", ".env.*", "*.pem", "*.key", "*.pyc", "*.pyo", "*.sqlite", "*.sqlite3", "*.db", "id_rsa*"]
DENY_ALLOW_EXAMPLE = {".env.example"}


# ───────────────────────── auth ─────────────────────────

def _allowed_ids() -> set:
    ids = set()
    for raw in (os.getenv("TELEGRAM_CHAT_ID", ""), os.getenv("ALLOWED_USER_IDS", "")):
        for part in re.split(r"[,\s]+", raw.strip()):
            if part.lstrip("-").isdigit():
                ids.add(int(part))
    return ids


def is_authorized(update) -> bool:
    ids = _allowed_ids()
    if not ids:
        return False
    user = update.effective_user
    chat = update.effective_chat
    return bool((user and user.id in ids) or (chat and chat.id in ids))


# ───────────────────────── github ─────────────────────────

class GitHubError(RuntimeError):
    pass


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class GitHub:
    def __init__(self, token: str, repo: str, branch: str = "") -> None:
        if not token:
            raise GitHubError("Missing GITHUB_TOKEN env var (needs repo write access).")
        self.token, self.repo, self._branch = token, repo, branch.strip()

    def req(self, path: str, method: str = "GET", payload: Optional[dict] = None) -> Any:
        data = json.dumps(payload).encode() if payload is not None else None
        r = urllib.request.Request(
            "https://api.github.com" + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "LilRoninBot", "Content-Type": "application/json",
                     "X-GitHub-Api-Version": "2022-11-28"},
        )
        try:
            with urllib.request.urlopen(r, timeout=40) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode()).get("message", "")
            except Exception:
                pass
            hint = " (check GITHUB_TOKEN scope / GITHUB_REPO)" if e.code in (401, 403, 404) else ""
            raise GitHubError(f"GitHub {e.code} on {method} {path.split('?')[0]}: {detail}{hint}") from None

    @property
    def branch(self) -> str:
        if not self._branch:
            self._branch = self.req(f"/repos/{self.repo}")["default_branch"]
        return self._branch

    def head(self) -> Tuple[str, str]:
        ref = self.req(f"/repos/{self.repo}/git/ref/heads/{self.branch}")
        csha = ref["object"]["sha"]
        commit = self.req(f"/repos/{self.repo}/git/commits/{csha}")
        return csha, commit["tree"]["sha"]

    def tree(self) -> Tuple[Dict[str, Tuple[str, str]], bool]:
        _, tsha = self.head()
        t = self.req(f"/repos/{self.repo}/git/trees/{tsha}?recursive=1")
        out = {e["path"]: (e["sha"], e["mode"]) for e in t.get("tree", []) if e["type"] == "blob"}
        return out, bool(t.get("truncated"))

    def blob(self, sha: str) -> bytes:
        b = self.req(f"/repos/{self.repo}/git/blobs/{sha}")
        return base64.b64decode(b["content"])

    def download_zip(self) -> bytes:
        r = urllib.request.Request(f"https://api.github.com/repos/{self.repo}/zipball/{self.branch}",
                                   headers={"Authorization": f"Bearer {self.token}", "User-Agent": "LilRoninBot"})
        try:
            with urllib.request.urlopen(r, timeout=90) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise GitHubError(f"GitHub {e.code} downloading repo zip") from None

    def commit_files(self, files: Dict[str, bytes], message: str, modes: Optional[Dict[str, str]] = None,
                     deletes: Optional[set] = None) -> str:
        modes = modes or {}
        deletes = set(deletes or ())

        def mk(item):
            p, data = item
            sha = self.req(f"/repos/{self.repo}/git/blobs", "POST",
                           {"content": base64.b64encode(data).decode(), "encoding": "base64"})["sha"]
            return p, sha

        with ThreadPoolExecutor(max_workers=6) as ex:
            blobs = list(ex.map(mk, files.items())) if files else []
        for attempt in (1, 2):
            csha, tsha = self.head()
            tree = self.req(f"/repos/{self.repo}/git/trees", "POST", {
                "base_tree": tsha,
                "tree": [{"path": p, "mode": modes.get(p, "100644"), "type": "blob", "sha": s} for p, s in blobs]
                        + [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in sorted(deletes)],
            })
            commit = self.req(f"/repos/{self.repo}/git/commits", "POST",
                              {"message": message, "tree": tree["sha"], "parents": [csha]})
            try:
                self.req(f"/repos/{self.repo}/git/refs/heads/{self.branch}", "PATCH", {"sha": commit["sha"]})
                return f"https://github.com/{self.repo}/commit/{commit['sha'][:7]}"
            except GitHubError as e:
                if attempt == 2 or "422" not in str(e):
                    raise
        raise GitHubError("push failed")


def get_github() -> GitHub:
    repo = os.getenv("GITHUB_REPO", "").strip()
    if not repo or "/" not in repo or repo.startswith("/") or repo.endswith("/"):
        raise GitHubError(
            "Missing GITHUB_REPO. Set it to your own repo (owner/name) in .env or secrets."
        )
    return GitHub(os.getenv("GITHUB_TOKEN", "").strip(), repo,
                  os.getenv("GITHUB_BRANCH", "").strip())


# ───────────────────────── file helpers ─────────────────────────

def is_text_name(path: str) -> bool:
    base = posixpath.basename(path)
    if base in TEXT_NAMES:
        return True
    return posixpath.splitext(base)[1].lower() in TEXT_EXTS or base.lower().endswith(".env.example")


def looks_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def deny_reason(path: str) -> Optional[str]:
    parts = path.split("/")
    base = parts[-1]
    if base in DENY_ALLOW_EXAMPLE:
        return None
    if any(p in JUNK_PARTS for p in parts[:-1]) or base in JUNK_NAMES:
        return "junk"
    for g in DENY_GLOBS:
        if fnmatch.fnmatch(base, g):
            return "secret/binary-state file"
    if parts[0] == "data" and path != "data/vest_selectors.json":
        return "runtime data dir"
    if len(path) > 220:
        return "path too long"
    return None


def clean_path(p: str) -> Optional[str]:
    p = p.replace("\\", "/").strip().lstrip("/")
    p = posixpath.normpath(p)
    if p in (".", "") or p.startswith("../") or p == ".." or "\0" in p:
        return None
    return p


def strip_dup_suffix(name: str) -> str:
    """Browsers/Telegram rename duplicates: 'bot (1).py' -> 'bot.py'."""
    return re.sub(r" \(\d+\)(?=(\.[^.]+)?$)", "", name)


def normalize_text(path: str, data: bytes, existing: Optional[bytes]) -> bytes:
    if not is_text_name(path) or looks_binary(data):
        return data
    if data.startswith(b"\xef\xbb\xbf") and path.endswith(".py"):
        data = data[3:]
    if b"\r\n" in data and (existing is None or b"\r\n" not in existing):
        data = data.replace(b"\r\n", b"\n")
    return data


def validate(path: str, data: bytes) -> Optional[str]:
    try:
        if path.endswith(".py"):
            compile(data.decode("utf-8"), path, "exec")
        elif path.endswith(".json"):
            json.loads(data.decode("utf-8"))
    except SyntaxError as e:
        return f"syntax error line {e.lineno}: {e.msg}"
    except UnicodeDecodeError:
        return "not valid UTF-8"
    except ValueError as e:
        return f"invalid JSON: {e}"
    return None


def diff_stat(old: bytes, new: bytes) -> str:
    if looks_binary(old) or looks_binary(new) or len(old) > 600_000 or len(new) > 600_000:
        return f"{len(old)}→{len(new)} B"
    a, b = old.decode("utf-8", "replace").splitlines(), new.decode("utf-8", "replace").splitlines()
    add = rem = 0
    for ln in difflib.unified_diff(a, b, lineterm="", n=0):
        if ln.startswith("+") and not ln.startswith("+++"):
            add += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            rem += 1
    return f"+{add}/-{rem}"


def pdf_preview(data: bytes) -> str:
    try:
        from pypdf import PdfReader  # optional dep
        r = PdfReader(io.BytesIO(data))
        txt = (r.pages[0].extract_text() or "").strip().replace("\n", " ") if r.pages else ""
        return f"{len(r.pages)}p" + (f" “{txt[:50]}…”" if txt else " (no text layer)")
    except Exception:
        return "pdf"


# ───────────────────────── unified diff ─────────────────────────

class PatchError(RuntimeError):
    pass


def parse_unified_diff(text: str) -> List[dict]:
    lines = text.replace("\r\n", "\n").split("\n")
    files, i = [], 0

    def pth(s: str) -> str:
        s = s.split("\t")[0].strip()
        if s == "/dev/null":
            return s
        return s[2:] if s[:2] in ("a/", "b/") else s

    while i < len(lines):
        if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            f = {"old": pth(lines[i][4:]), "new": pth(lines[i + 1][4:]), "hunks": []}
            i += 2
            while i < len(lines) and lines[i].startswith("@@"):
                m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[i])
                if not m:
                    raise PatchError(f"bad hunk header: {lines[i][:60]}")
                h = {"old_start": int(m.group(1)), "lines": []}
                i += 1
                while i < len(lines) and (lines[i][:1] in (" ", "-", "+", "\\") or lines[i] == ""):
                    if lines[i] == "" and (i + 1 >= len(lines) or lines[i + 1].startswith(("diff ", "--- ", "@@"))):
                        break
                    h["lines"].append(lines[i] if lines[i] else " ")
                    i += 1
                f["hunks"].append(h)
            files.append(f)
        else:
            i += 1
    return files


def apply_hunks(src: List[str], hunks: List[dict], name: str) -> List[str]:
    out, pos = list(src), 0
    for n, h in enumerate(hunks, 1):
        old = [l[1:] for l in h["lines"] if l[0] in " -"]
        new = [l[1:] for l in h["lines"] if l[0] in " +"]
        want = max(h["old_start"] - 1, 0)
        found = None
        for strip in (False, True):
            norm = (lambda s: s.rstrip()) if strip else (lambda s: s)
            cands = sorted(range(max(pos, 0), len(out) - len(old) + 1), key=lambda k: abs(k - want))
            if not old:
                cands = [min(want, len(out))]
            for k in cands:
                if all(norm(out[k + j]) == norm(old[j]) for j in range(len(old))):
                    found = k
                    break
            if found is not None:
                break
        if found is None:
            raise PatchError(f"{name}: hunk {n} doesn't match current file (already applied or file changed)")
        out[found:found + len(old)] = new
        pos = found + len(new)
    return out


# ───────────────────────── expansion (file → repo paths) ─────────────────────────

class Item:
    __slots__ = ("path", "data", "src", "note")

    def __init__(self, path: str, data: bytes, src: str, note: str = "") -> None:
        self.path, self.data, self.src, self.note = path, data, src, note


def expand_zip(name: str, data: bytes, tree: Dict[str, Any]) -> Tuple[List[Item], List[str], str]:
    skipped: List[str] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PatchError(f"{name}: not a valid zip")
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_ZIP_ENTRIES:
        raise PatchError(f"{name}: too many entries ({len(infos)})")
    if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
        raise PatchError(f"{name}: unpacks to more than {MAX_ZIP_UNCOMPRESSED // 1048576} MB")
    entries: List[Tuple[str, zipfile.ZipInfo]] = []
    for i in infos:
        p = clean_path(i.filename)
        if p is None:
            skipped.append(f"{i.filename} (unsafe path)")
            continue
        if deny_reason(p) == "junk":
            continue
        entries.append((p, i))
    if not entries:
        raise PatchError(f"{name}: zip has no usable files")

    # manifest.json (from update bundles): honors "files/" root + commit_message
    commit_msg = ""
    for p, i in entries:
        if posixpath.basename(p) == "manifest.json":
            try:
                mf = json.loads(zf.read(i).decode())
                if isinstance(mf, dict) and "files" in mf:
                    commit_msg = str(mf.get("commit_message", ""))[:200]
            except Exception:
                pass

    # choose root prefix that best lines up with the repo
    prefixes = {""}
    for p, _ in entries:
        parts = p.split("/")
        for k in range(1, min(len(parts), 4)):
            prefixes.add("/".join(parts[:k]) + "/")

    def score(pref: str) -> Tuple[int, int, int]:
        inside = [p for p, _ in entries if p.startswith(pref)]
        hit = sum(1 for p in inside if p[len(pref):] in tree)
        return (hit, len(inside), -len(pref))

    best = max(prefixes, key=score)
    if score(best)[0] == 0:
        tops = {p.split("/")[0] for p, _ in entries if "/" in p}
        if len(tops) == 1 and all("/" in p for p, _ in entries):
            best = next(iter(tops)) + "/"
        else:
            best = ""
    items: List[Item] = []
    for p, i in entries:
        if not p.startswith(best):
            skipped.append(f"{p} (outside root '{best}')")
            continue
        rel = p[len(best):]
        if not rel:
            continue
        if rel.lower().endswith(".zip"):
            skipped.append(f"{rel} (nested zip)")
            continue
        items.append(Item(rel, zf.read(i), name))
    return items, skipped, commit_msg


PATH_HINT = re.compile(r"^[\w.\-]+(/[\w.\-]+)*$")


def parse_caption(caption: str) -> Tuple[str, str]:
    """'/fix bot/x.py my message' -> (path_hint, message)."""
    c = (caption or "").strip()
    c = re.sub(r"^/fix(@\w+)?", "", c, flags=re.I).strip()
    hint, rest = "", []
    for tok in c.split():
        if not hint and PATH_HINT.match(tok) and ("/" in tok or re.search(r"\.\w{1,6}$", tok)):
            hint = tok
        else:
            rest.append(tok)
    return hint, " ".join(rest)


def resolve_single(name: str, data: bytes, tree: Dict[str, Any], hint: str) -> Tuple[Optional[str], str]:
    if hint:
        p = clean_path(hint)
        if p:
            if p.endswith("/") or (p not in tree and "." not in posixpath.basename(p)):
                p = posixpath.join(p, name)
            return p, "path from caption"
    if is_text_name(name) and not looks_binary(data):
        head = data[:600].decode("utf-8", "ignore").splitlines()[:3]
        for ln in head:
            m = re.match(r"^\s*(?:#|//|<!--)\s*(?:path|file)\s*:\s*(\S+)", ln, re.I)
            if m and clean_path(m.group(1)):
                return clean_path(m.group(1)), "path from header comment"
    for cand in dict.fromkeys([name, strip_dup_suffix(name)]):
        if cand in tree:
            return cand, ""
        matches = [t for t in tree if posixpath.basename(t) == cand]
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, f"'{cand}' exists in {len(matches)} places ({', '.join(sorted(matches)[:3])}…) — resend with /fix <path>"
    base = strip_dup_suffix(name)
    if base.startswith("test_") and base.endswith(".py"):
        return f"tests/{base}", "new file"
    return base, "new file at repo root (resend with /fix <path> to place it elsewhere)"


# ───────────────────────── staging ─────────────────────────

def _stage(user_data: dict) -> dict:
    st = user_data.get("push_stage")
    if not st:
        st = {"files": {}, "deletes": set(), "modes": {}, "report": [], "msg": "", "groups": set(), "seq": 0, "tree": None,
              "tree_ts": 0.0, "summary_msg": None}
        user_data["push_stage"] = st
    return st


def _clear(user_data: dict) -> None:
    user_data.pop("push_stage", None)


def _get_tree(st: dict, gh: GitHub) -> Dict[str, Tuple[str, str]]:
    if st["tree"] is None or time.time() - st["tree_ts"] > 60:
        tree, truncated = gh.tree()
        st["tree"], st["tree_ts"] = tree, time.time()
        if truncated:
            st["report"].append("⚠️ repo tree truncated by GitHub — path matching may miss files")
    return st["tree"]


def process_blob(st: dict, gh: GitHub, name: str, data: bytes, hint: str, user_msg: str) -> None:
    """Turn one uploaded file into staged repo changes + report lines. Sync (run in a thread)."""
    tree = _get_tree(st, gh)
    rep = st["report"]
    low = name.lower()
    items: List[Item] = []

    if low.endswith(".zip"):
        try:
            zitems, skipped, mmsg = expand_zip(name, data, tree)
        except PatchError as e:
            rep.append(f"❌ {e}")
            return
        items = zitems
        if mmsg and not st["msg"]:
            st["msg"] = mmsg
        for s in skipped[:5]:
            rep.append(f"⏭ skipped {s}")
        if len(skipped) > 5:
            rep.append(f"⏭ …and {len(skipped) - 5} more skipped")
    elif low.endswith((".patch", ".diff")):
        try:
            parsed = parse_unified_diff(data.decode("utf-8", "replace"))
            if not parsed:
                raise PatchError(f"{name}: no diff hunks found")
            for f in parsed:
                if f["new"] == "/dev/null":
                    rep.append(f"⏭ {f['old']}: deletions via patch aren't supported (skipped)")
                    continue
                path = clean_path(f["new"])
                if not path:
                    rep.append(f"❌ {name}: unsafe path {f['new']}")
                    continue
                if f["old"] == "/dev/null":
                    src_lines: List[str] = []
                else:
                    if path in st["files"]:
                        cur = st["files"][path]
                    elif path in tree:
                        cur = gh.blob(tree[path][0])
                    else:
                        raise PatchError(f"{path}: not in repo, can't patch")
                    src_lines = cur.decode("utf-8").split("\n")
                    if src_lines and src_lines[-1] == "":
                        src_lines.pop()
                out = apply_hunks(src_lines, f["hunks"], path)
                items.append(Item(path, ("\n".join(out) + "\n").encode(), name, "patched"))
        except PatchError as e:
            rep.append(f"❌ {e}")
            return
    else:
        path, note = resolve_single(name, data, tree, hint)
        if path is None:
            rep.append(f"❓ {name}: {note}")
            return
        items.append(Item(path, data, name, note))
        if low.endswith(".pdf"):
            items[-1].note = (note + " " if note else "") + pdf_preview(data)

    for it in items:
        path = it.path
        why = deny_reason(path)
        if why:
            if why != "junk":
                rep.append(f"🚫 {path}: blocked ({why})")
            continue
        cache: List[bytes] = []

        def repo_old() -> bytes:
            if not cache:
                cache.append(gh.blob(tree[path][0]) if path in tree and len(cache) == 0 else b"")
            return cache[0]

        if path in tree and tree[path][1] == "100755":
            st["modes"][path] = "100755"
        existing = st["files"].get(path)
        if existing is None and path in tree and b"\r\n" in it.data:
            existing = repo_old()
        data2 = normalize_text(path, it.data, existing)
        err = validate(path, data2)
        if err:
            rep.append(f"❌ {path}: {err} — NOT staged")
            continue
        if path in tree and git_blob_sha(data2) == tree[path][0] and path not in st["files"]:
            rep.append(f"＝ {path}: unchanged")
            continue
        if len(st["files"]) >= MAX_PUSH_FILES and path not in st["files"]:
            rep.append(f"❌ {path}: over the {MAX_PUSH_FILES}-file limit")
            continue
        st["files"][path] = data2
        if user_msg and not st["msg"]:
            st["msg"] = user_msg
        if path in tree:
            old = repo_old() if len(data2) < 3_000_000 else b""
            tag = f"✏️ {path}  {diff_stat(old, data2) if old else ''}"
        else:
            tag = f"🆕 {path}  {len(data2):,} B"
        if it.note:
            tag += f"  ({it.note})"
        rep.append(tag)


def build_summary(st: dict, limit: int = 3600) -> str:
    files = st["files"]
    dels = st.get("deletes") or set()
    new = sum(1 for p in files if st["tree"] is not None and p not in st["tree"])
    head = (f"📦 <b>{len(files) + len(dels)} change(s) staged</b> — {len(files) - new} changed, {new} new"
            + (f", {len(dels)} deleted" if dels else "") + "\n"
            if (files or dels) else "📦 <b>Nothing to push yet.</b>\n")
    seen, lines = set(), []
    for r in st["report"]:
        if r not in seen:
            seen.add(r)
            lines.append(html.escape(r))
    body, used = [], len(head)
    for ln in lines:
        if used + len(ln) > limit:
            body.append(f"…+{len(lines) - len(body)} more lines")
            break
        body.append(ln)
        used += len(ln) + 1
    tail = f"\n\n💬 <code>{html.escape(_commit_message(st))}</code>" if (files or dels) else ""
    return head + "\n".join(body) + tail


def _commit_message(st: dict) -> str:
    if st["msg"]:
        return st["msg"][:200]
    names = [posixpath.basename(p) for p in list(st["files"]) + sorted(st.get("deletes") or ())]
    s = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    return f"Nova upload via Telegram: {s}"


def do_push(st: dict) -> str:
    gh = get_github()
    return gh.commit_files(st["files"], _commit_message(st), st["modes"], st.get("deletes"))


# ───────────────────────── telegram handlers ─────────────────────────

def _kb(n: int):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    row = []
    if n:
        row.append(InlineKeyboardButton(f"✅ Push {n} file{'s' if n != 1 else ''}", callback_data="ronin_push:approve"))
    row.append(InlineKeyboardButton("❌ Cancel", callback_data="ronin_push:cancel"))
    return InlineKeyboardMarkup([row])


async def _deny(update) -> None:
    msg = update.effective_message
    if msg:
        await msg.reply_text(
            "🚫 Not authorized to push. Set TELEGRAM_CHAT_ID (or ALLOWED_USER_IDS) env var to your Telegram id."
        )


def _is_armed(ud: dict) -> bool:
    return time.time() < ud.get("fix_armed_until", 0)


async def handle_fix_command(update, context) -> bool:
    """Called from /fix. True = handled here; False = fall through to the AI /fix flow."""
    args = [a for a in (context.args or [])]
    ud = context.user_data
    sub = args[0].lower() if args else ""
    if sub in ("error", "err", "last"):
        return False
    if args and sub not in ("status", "cancel", "clear", "push", "on", "upload"):
        return False  # free-text instruction → old AI flow
    if not is_authorized(update):
        await _deny(update)
        return True
    msg = update.effective_message
    if sub in ("cancel", "clear"):
        _clear(ud)
        ud["fix_armed_until"] = 0
        await msg.reply_text("🧹 Cleared. Nothing pushed.")
        return True
    if sub in ("status", "push"):
        st = ud.get("push_stage")
        if not st or not (st["files"] or st["deletes"]):
            await msg.reply_text("Nothing staged. Drop files (or a zip) here.")
            return True
        await msg.reply_text(build_summary(st), parse_mode="HTML", reply_markup=_kb(len(st["files"]) + len(st["deletes"])))
        return True
    ud["fix_armed_until"] = time.time() + ARM_SECONDS
    st = ud.get("push_stage")
    if not args and st and (st["files"] or st["deletes"]):  # files were sent before /fix
        await msg.reply_text(build_summary(st), parse_mode="HTML", reply_markup=_kb(len(st["files"]) + len(st["deletes"])))
        return True
    await msg.reply_text(
        "📥 <b>Upload mode ON (10 min)</b>\n"
        "Drop files here — .py .txt .md .json .pdf .zip .patch, anything. Several at once is fine.\n"
        "I'll show what's new/changed, then you tap Push. One commit.\n\n"
        "Tips: caption <code>/fix bot/x.py</code> to force a path · <code>/fix cancel</code> to clear · "
        "<code>/fix error</code> for the AI error-fixer.",
        parse_mode="HTML",
    )
    return True


def _remember(ud: dict, name: str, data: bytes) -> None:
    """Let /ask see files dropped in chat."""
    from bot import agent  # agent imports this module
    try:
        text = agent.read_document(name, data)
    except Exception:
        return
    if not text:
        return
    old = ud.get("ronin_doc") if agent.doc_context(ud) else None
    joined = f"--- {name} ---\n{text}" + (f"\n\n{old['text']}" if old else "")
    ud["ronin_doc"] = {"name": name, "text": joined[:agent.MAX_DOC_CHARS], "ts": time.time()}


async def on_document(update, context) -> None:
    msg = update.effective_message
    doc = msg.document if msg else None
    if not doc:
        return
    cap = msg.caption or ""
    ud = context.user_data
    st0 = ud.get("push_stage")
    gid = msg.media_group_id
    if re.match(r"^/ask(@\w+)?(\s|$)", cap, re.I):
        return  # /ask reads the file instead of staging it
    wants = (re.match(r"^/fix(@\w+)?(\s|$)", cap, re.I) is not None or _is_armed(ud)
             or bool(gid and st0 and gid in st0["groups"]))
    if not is_authorized(update):
        if wants:
            await _deny(update)
        return
    if re.match(r"^/fix(@\w+)?(\s|$)", cap, re.I):
        ud["fix_armed_until"] = time.time() + ARM_SECONDS
    name = doc.file_name or "file"
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await msg.reply_text(f"❌ {name} is over Telegram's 20 MB bot download limit. Split it or push it via git.")
        return
    st = _stage(ud)
    if gid:
        st["groups"].add(gid)
    hint, user_msg = parse_caption(cap)
    try:
        f = await doc.get_file()
        data = bytes(await f.download_as_bytearray())
        gh = get_github()
        _remember(ud, name, data)
        await asyncio.to_thread(process_blob, st, gh, name, data, hint, user_msg)
    except GitHubError as e:
        st["report"].append(f"❌ {name}: {e}")
    except Exception as e:  # never die silently
        log.exception("file push processing failed")
        st["report"].append(f"❌ {name}: {type(e).__name__}: {e}")
    st["seq"] += 1
    seq = st["seq"]
    asyncio.create_task(_summary_later(context, msg.chat_id, st, seq))


async def _summary_later(context, chat_id: int, st: dict, seq: int) -> None:
    await asyncio.sleep(DEBOUNCE_SECONDS)
    if st["seq"] != seq:
        return
    text, kb = build_summary(st), _kb(len(st["files"]) + len(st["deletes"]))
    old = st.get("summary_msg")
    if old:
        try:
            await context.bot.edit_message_text(text, chat_id=chat_id, message_id=old, parse_mode="HTML", reply_markup=kb)
            return
        except Exception:
            pass
    m = await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    st["summary_msg"] = m.message_id


async def on_push_callback(update, context) -> None:
    q = update.callback_query
    if not is_authorized(update):
        await q.answer("Not authorized", show_alert=True)
        return
    await q.answer()
    ud = context.user_data
    if q.data == "ronin_push:cancel":
        _clear(ud)
        ud["fix_armed_until"] = 0
        await q.edit_message_text("❌ Cancelled. Nothing was pushed.")
        return
    st = ud.get("push_stage")
    if not st or not (st["files"] or st["deletes"]):
        await q.edit_message_text("⚠️ Nothing staged (expired or already pushed).")
        return
    n = len(st["files"]) + len(st["deletes"])
    await q.edit_message_text(f"⏳ Pushing {n} file(s)…")
    try:
        url = await asyncio.to_thread(do_push, st)
    except Exception as e:
        await q.edit_message_text(f"❌ Push failed: {e}\nStaged files kept — tap /fix status to retry.")
        return
    names = "\n".join([f"• {p}" for p in list(st["files"])[:25]] + [f"• 🗑 {p}" for p in sorted(st["deletes"])[:10]])
    more = f"\n…+{n - 25} more" if n > 25 else ""
    _clear(ud)
    ud["fix_armed_until"] = 0
    if ud.get("shell"):
        ud["shell"]["base"] = None  # workspace re-syncs from GitHub on next /sh
    await q.edit_message_text(f"✅ Pushed {n} file(s) in one commit.\n{url}\n\n{names}{more}\n\nHost redeploys automatically.",
                              disable_web_page_preview=True)


def register(app) -> None:
    from telegram.ext import CallbackQueryHandler, MessageHandler, filters
    app.add_handler(MessageHandler(filters.Document.ALL, on_document), group=5)
    app.add_handler(CallbackQueryHandler(on_push_callback, pattern=r"^ronin_push:"), group=-1)

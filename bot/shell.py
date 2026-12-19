"""/sh — a terminal the bot runs by itself, inside a working copy of your repo.

How it works
  • First command downloads your repo (GITHUB_REPO@branch) into a scratch workspace on the host.
  • Commands run there (curl/wget/unzip/pip/python/pytest/sed/anything installed). Output comes back to Telegram.
  • After every command the bot diffs the workspace vs GitHub and STAGES whatever is new/changed/deleted.
    You tap Push → one commit. (Same push button as /fix.)

  /sh curl -L -o VEST_SETUP.md https://example.com/VEST_SETUP.md
  /sh unzip -o ~/x.zip            (cwd is the workspace)
  /sh python3 -m pytest -q
  /sh -t 120 pip download foo     (custom timeout, seconds, max 300)
  /sh cd bot                      (cwd persists)
  /sh reset                       re-download repo, drop all local changes + staged
  /sh status                      re-show staged changes
  /sh off  |  /sh on              turn the terminal off / on (ON by default)

SAFETY
  • ON by default; /sh off disables it (persists). Env ENABLE_SHELL=0 force-disables. Only TELEGRAM_CHAT_ID / ALLOWED_USER_IDS can use it.
  • Commands see your host's env vars (Render), and git is logged in with GITHUB_TOKEN. Secret values are
    masked in replies. Set SHELL_SECRETS=0 to hide them from commands. Read a command before you run it.
  • Runs in the workspace dir with a timeout; output is truncated; process group is killed on timeout.
  • It is still a shell on your host: /sh off when you don't need it.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import shutil
import signal
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Dict, Optional

from bot import file_push
from bot.file_push import GitHubError

log = logging.getLogger(__name__)

WS_ROOT = Path(os.getenv("SHELL_WORKDIR", "/tmp/ronin_ws"))
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
MAX_OUT = 3300
SECRET_HINTS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASS", "CREDENTIAL", "AUTH", "DATABASE_URL", "PRIVATE")


def _flag() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    base = Path(raw).parent if (raw and Path(raw).suffix) else (Path(raw) if raw else Path("data"))
    return base / "shell_off.flag"


def enabled() -> bool:
    """ON by default. Off if you run /sh off (persists) or set env ENABLE_SHELL=0."""
    if os.getenv("ENABLE_SHELL", "").strip().lower() in ("0", "false", "no", "off"):
        return False
    return not _flag().exists()


def set_enabled(on: bool) -> None:
    f = _flag()
    if on:
        f.unlink(missing_ok=True)
    else:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("off\n")


def _is_secret(name: str) -> bool:
    return any(h in name.upper() for h in SECRET_HINTS)


def _git_auth() -> str:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    return base64.b64encode(f"x-access-token:{token}".encode()).decode() if token else ""


def clean_env(ws: Path) -> Dict[str, str]:
    share = os.getenv("SHELL_SECRETS", "1").strip().lower() not in ("0", "false", "no", "off")
    env = {k: v for k, v in os.environ.items() if share or not _is_secret(k)}
    env.update({"HOME": str(ws.parent / "home"), "PWD": str(ws), "GIT_TERMINAL_PROMPT": "0", "PIP_BREAK_SYSTEM_PACKAGES": "1"})
    auth = _git_auth()
    if share and auth:
        # log git in through the environment, so the token is never written to disk
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {auth}"})
        for who in ("AUTHOR", "COMMITTER"):
            env.setdefault(f"GIT_{who}_NAME", "Nova Prime")
            env.setdefault(f"GIT_{who}_EMAIL", "lil-ronin@users.noreply.github.com")
    (ws.parent / "home").mkdir(parents=True, exist_ok=True)
    return env


def redact(text: str) -> str:
    """Mask secret values so they don't land in Telegram or the AI prompt."""
    values = [v.strip() for k, v in os.environ.items() if _is_secret(k) and len(v.strip()) >= 8]
    values.append(_git_auth())
    for v in sorted(filter(None, values), key=len, reverse=True):
        text = text.replace(v, "***")
    return text


def link_git(ws: Path, repo: str, branch: str, url: str = "") -> bool:
    """Turn the downloaded copy into a real git checkout. Best effort: /sh works without it."""
    if not shutil.which("git"):
        return False
    url = url or f"https://github.com/{repo}.git"
    steps = [["init", "-q"], ["remote", "add", "origin", url], ["fetch", "-q", "--depth", "1", "origin", branch],
             ["symbolic-ref", "HEAD", f"refs/heads/{branch}"], ["update-ref", f"refs/heads/{branch}", "FETCH_HEAD"],
             ["reset", "-q"], ["branch", "-q", f"--set-upstream-to=origin/{branch}"]]
    try:
        for step in steps:
            subprocess.run(["git", *step], cwd=ws, env=clean_env(ws), check=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("git link failed (%s)", type(exc).__name__)
        shutil.rmtree(ws / ".git", ignore_errors=True)
        return False
    return True


def _ws(user_id: int) -> Path:
    return WS_ROOT / str(user_id) / "repo"


def sync_workspace(ws: Path, gh) -> Dict[str, str]:
    """Download repo into ws. Returns baseline {path: git blob sha}."""
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True)
    zf = zipfile.ZipFile(io.BytesIO(gh.download_zip()))
    names = [i for i in zf.infolist() if not i.is_dir()]
    top = names[0].filename.split("/")[0] + "/" if names else ""
    base: Dict[str, str] = {}
    for i in names:
        rel = file_push.clean_path(i.filename[len(top):] if i.filename.startswith(top) else i.filename)
        if not rel:
            continue
        dest = (ws / rel).resolve()
        if ws.resolve() not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = zf.read(i)
        dest.write_bytes(data)
        base[rel] = file_push.git_blob_sha(data)
    if getattr(gh, "repo", ""):
        link_git(ws, gh.repo, gh.branch)
    return base


def scan_changes(ws: Path, base: Dict[str, str]):
    """(changed_or_new {path: bytes}, deleted set, notes)."""
    seen, changed, notes = set(), {}, []
    for p in ws.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(ws).as_posix()
        if file_push.deny_reason(rel) == "junk":
            continue
        seen.add(rel)
        try:
            if p.stat().st_size > file_push.MAX_FILE_BYTES:
                notes.append(f"⏭ {rel}: over 20 MB")
                continue
            data = p.read_bytes()
        except OSError:
            continue
        if base.get(rel) != file_push.git_blob_sha(data):
            changed[rel] = data
    deleted = {r for r in base if r not in seen and not file_push.deny_reason(r)}
    return changed, deleted, notes


def stage_changes(st: dict, ws: Path, base: Dict[str, str]) -> None:
    """Replace staged state with the workspace diff."""
    st["files"].clear(); st["deletes"].clear(); st["modes"].clear(); st["report"].clear()
    changed, deleted, notes = scan_changes(ws, base)
    st["report"].extend(notes)
    for path, data in sorted(changed.items()):
        why = file_push.deny_reason(path)
        if why:
            st["report"].append(f"🚫 {path}: blocked ({why})")
            continue
        data = file_push.normalize_text(path, data, None)
        err = file_push.validate(path, data)
        if err:
            st["report"].append(f"❌ {path}: {err} — NOT staged")
            continue
        if len(st["files"]) >= file_push.MAX_PUSH_FILES:
            st["report"].append(f"❌ {path}: over file limit")
            continue
        st["files"][path] = data
        st["report"].append(f"{'✏️' if path in base else '🆕'} {path}  {len(data):,} B")
    if len(deleted) > 20:
        st["report"].append(f"⚠️ {len(deleted)} files missing from workspace — not staging mass deletes. /sh reset if unintended.")
    else:
        for path in sorted(deleted):
            st["deletes"].add(path)
            st["report"].append(f"🗑 {path}")
    st["tree"] = {p: (h, "100644") for p, h in base.items()}
    st["tree_ts"] = time.time()


async def run_cmd(cmd: str, cwd: Path, ws: Path, timeout: int) -> str:
    proc = await asyncio.create_subprocess_shell(
        cmd, cwd=str(cwd), env=clean_env(ws), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        tail = f"\n[exit {proc.returncode}]"
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()
        out, _ = await proc.communicate()
        tail = f"\n[killed after {timeout}s]"
    text = redact(out.decode("utf-8", "replace"))
    if len(text) > MAX_OUT:
        text = text[:MAX_OUT // 2] + "\n…[truncated]…\n" + text[-MAX_OUT // 2:]
    return text.rstrip() + tail


def _state(ud: dict) -> dict:
    return ud.setdefault("shell", {"base": None, "cwd": ""})


async def cmd_sh(update, context) -> None:
    import html
    msg = update.effective_message
    if not file_push.is_authorized(update):
        await file_push._deny(update)
        return
    first = (context.args[0].lower() if context.args else "")
    if first in ("on", "off"):
        if os.getenv("ENABLE_SHELL", "").strip().lower() in ("0", "false", "no", "off") and first == "on":
            await msg.reply_text("Env var ENABLE_SHELL=0 is forcing it off — remove it on your host first.")
            return
        set_enabled(first == "on")
        await msg.reply_text("🟢 Shell ON." if first == "on" else "🔒 Shell OFF. /sh on to turn it back on.")
        return
    if not enabled():
        await msg.reply_text("🔒 Shell is off. Send /sh on to turn it on.")
        return
    ud = context.user_data
    uid = update.effective_user.id
    ws = _ws(uid)
    sh = _state(ud)
    args = list(context.args or [])
    sub = args[0].lower() if args else ""
    if not args or sub == "help":
        await msg.reply_text(__doc__.split("SAFETY")[0][:3500])
        return

    if sub == "status":
        st = file_push._stage(ud)
        if not (st["files"] or st["deletes"]):
            await msg.reply_text("Workspace matches GitHub. Nothing staged.")
            return
        await msg.reply_text(file_push.build_summary(st), parse_mode="HTML",
                             reply_markup=file_push._kb(len(st["files"]) + len(st["deletes"])))
        return

    need_sync = sub == "reset" or sh["base"] is None or not ws.exists()
    if need_sync:
        await msg.reply_text("⬇️ Syncing workspace from GitHub…")
        try:
            sh["base"] = await asyncio.to_thread(lambda: sync_workspace(ws, file_push.get_github()))
        except Exception as e:
            await msg.reply_text(f"❌ Couldn't sync repo: {e}")
            return
        sh["cwd"] = ""
        file_push._clear(ud)
        if sub == "reset":
            await msg.reply_text(f"✅ Workspace reset ({len(sh['base'])} files). Staged changes cleared.")
            return

    timeout = DEFAULT_TIMEOUT
    if args[0] == "-t" and len(args) > 2 and args[1].isdigit():
        timeout = max(1, min(int(args[1]), MAX_TIMEOUT))
        args = args[2:]
    cmd = " ".join(args)
    # tolerate Telegram smart quotes / dashes
    cmd = cmd.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'").replace("—", "--")
    cwd = (ws / sh["cwd"]).resolve()

    m = re.fullmatch(r"cd(?:\s+(\S+))?", cmd.strip())
    if m:
        target = (cwd / (m.group(1) or "")).resolve() if m.group(1) else ws.resolve()
        if target != ws.resolve() and ws.resolve() not in target.parents or not target.is_dir():
            await msg.reply_text("❌ can't cd there (must stay inside the workspace)")
            return
        sh["cwd"] = str(target.relative_to(ws.resolve())) if target != ws.resolve() else ""
        await msg.reply_text(f"📂 /{sh['cwd']}")
        return

    await msg.reply_text(f"💻 <code>{html.escape(cmd[:200])}</code>", parse_mode="HTML")
    out = await run_cmd(cmd, cwd, ws, timeout)
    sh["last_out"] = out
    if re.search(r"\bgit\b.*\bpush\b", cmd):
        sh["base"] = None  # GitHub may have moved: re-sync next time, don't offer a second push
        file_push._clear(ud)
        return
    await msg.reply_text(f"<pre>{html.escape(out)}</pre>", parse_mode="HTML")

    st = file_push._stage(ud)
    keep_msg = st.get("msg", "")
    try:
        await asyncio.to_thread(stage_changes, st, ws, sh["base"])
    except Exception as e:
        await msg.reply_text(f"⚠️ Couldn't scan workspace changes: {e}")
        return
    st["msg"] = keep_msg
    if st["files"] or st["deletes"]:
        await msg.reply_text(file_push.build_summary(st), parse_mode="HTML",
                             reply_markup=file_push._kb(len(st["files"]) + len(st["deletes"])))


async def after_push(ud: dict) -> None:
    """Called after a successful push so the workspace baseline matches GitHub again."""
    sh = ud.get("shell")
    if sh:
        sh["base"] = None  # next /sh re-syncs


def register(app) -> None:
    from telegram.ext import CommandHandler
    app.add_handler(CommandHandler("sh", cmd_sh))
    app.add_handler(CommandHandler("shell", cmd_sh))

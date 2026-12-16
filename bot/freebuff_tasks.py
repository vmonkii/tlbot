"""Persistent task plan + progress log for /freebuff.

Lives on the persistent data volume (next to STORAGE_PATH), so it survives timeouts, /freebuff stop and redeploys.
  • TASKS.md   - plan checklist freebuff maintains + a bot-managed status block (status, last screen, history)
  • state.json - machine-readable run state
  • pending.json - unpushed file edits from the last run, restored onto a fresh workspace if the repo file is unchanged
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Dict, List, Set

STOP = threading.Event()
BOT_START = "<!-- BOT:START (managed by the bot - do not edit) -->"
BOT_END = "<!-- BOT:END -->"
MAX_PENDING_BYTES = 5 * 1024 * 1024

TEMPLATE = """# Freebuff task plan

Freebuff: READ THIS FILE FIRST on every run. Keep the Plan checklist below current - tick items off,
add steps you discover, note blockers. Never edit the BOT block. If a previous run was interrupted
(timeout / stop / redeploy), continue from the first unticked item.

## Plan
- [ ] (freebuff: write the plan for the current task here)

## Notes
(decisions, files touched, things still to verify)

""" + BOT_START + "\n" + BOT_END + "\n"


def store_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    base = Path(raw).parent if (raw and Path(raw).suffix) else (Path(raw) if raw else Path("data"))
    d = base / "freebuff"
    d.mkdir(parents=True, exist_ok=True)
    return d


def tasks_path() -> Path:
    return store_dir() / "TASKS.md"


def _state_path() -> Path:
    return store_dir() / "state.json"


def load_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {"status": "idle", "task": "", "started": "", "ended": "", "tail": "", "history": [], "runs": 0}


def save_state(st: dict) -> None:
    try:
        _state_path().write_text(json.dumps(st, indent=1), encoding="utf-8")
    except OSError:
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())


def _block(st: dict) -> str:
    hist = "\n".join(f"- {h}" for h in st.get("history", [])[-10:]) or "- (none yet)"
    tail = (st.get("tail") or "").strip()[-1500:] or "(nothing captured yet)"
    return (
        f"{BOT_START}\n## Run status (bot)\n"
        f"- status: **{st.get('status')}**\n- current/last task: {st.get('task', '')[:400]}\n"
        f"- started: {st.get('started', '')}\n- ended: {st.get('ended', '') or '-'}\n"
        f"- runs so far: {st.get('runs', 0)}\n\n### Last screen snapshot\n```\n{tail}\n```\n\n"
        f"### History\n{hist}\n{BOT_END}"
    )


def read_tasks() -> str:
    p = tasks_path()
    if not p.exists():
        p.write_text(TEMPLATE, encoding="utf-8")
    return p.read_text(encoding="utf-8")


def _write_block(st: dict) -> None:
    text = read_tasks()
    block = _block(st)
    if BOT_START in text and BOT_END in text:
        text = re.sub(re.escape(BOT_START) + r".*?" + re.escape(BOT_END), lambda m: block, text, flags=re.S)
    else:
        text = text.rstrip() + "\n\n" + block + "\n"
    try:
        tasks_path().write_text(text, encoding="utf-8")
    except OSError:
        pass


def begin(task: str) -> bool:
    """Start a run. Returns True if the previous run was cut off (e.g. redeploy) while 'running'."""
    st = load_state()
    interrupted = st.get("status") == "running"
    if interrupted:
        st.setdefault("history", []).append(f"{st.get('started', '')} [interrupted] {st.get('task', '')[:120]}")
    STOP.clear()
    st.update(status="running", task=task, started=_now(), ended="", tail="", runs=int(st.get("runs", 0)) + 1)
    save_state(st)
    _write_block(st)
    return interrupted


def checkpoint(tail: str) -> None:
    st = load_state()
    if st.get("status") != "running":
        return
    st["tail"] = tail
    save_state(st)
    _write_block(st)


def finish(status: str, tail: str) -> None:
    st = load_state()
    st.update(status=status, ended=_now(), tail=tail or st.get("tail", ""))
    st.setdefault("history", []).append(f"{_now()} [{status}] {st.get('task', '')[:120]}")
    st["history"] = st["history"][-30:]
    save_state(st)
    _write_block(st)


def reset_plan() -> None:
    st = load_state()
    st.update(status="idle", task="", started="", ended="", tail="")
    save_state(st)
    try:
        tasks_path().write_text(TEMPLATE, encoding="utf-8")
    except OSError:
        pass
    _write_block(st)


# --- workspace sync of the plan file -------------------------------------------------------------
def put_in_workspace(ws: Path) -> None:
    read_tasks()
    d = ws / ".freebuff"
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tasks_path(), d / "TASKS.md")


def collect_from_workspace(ws: Path) -> None:
    """Take back the plan freebuff updated (keeps the bot block fresh)."""
    f = ws / ".freebuff" / "TASKS.md"
    try:
        if f.exists() and f.read_text(encoding="utf-8").strip():
            tasks_path().write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        return
    _write_block(load_state())


# --- unpushed edits survive redeploys ------------------------------------------------------------
def _pending_path() -> Path:
    return store_dir() / "pending.json"


def save_pending(changed: Dict[str, bytes], deleted: Set[str], base: Dict[str, str]) -> int:
    if not changed and not deleted:
        _pending_path().unlink(missing_ok=True)
        return 0
    files, total = {}, 0
    for path, data in changed.items():
        total += len(data)
        if total > MAX_PENDING_BYTES:
            break
        files[path] = {"base": base.get(path), "data": base64.b64encode(data).decode()}
    dels = {p: base.get(p) for p in deleted}
    try:
        _pending_path().write_text(json.dumps({"files": files, "deletes": dels, "saved": _now()}), encoding="utf-8")
    except OSError:
        return 0
    return len(files) + len(dels)


def restore_pending(ws: Path, base: Dict[str, str]) -> List[str]:
    """Re-apply saved edits onto a fresh workspace, only where GitHub's file is still what the edit started from."""
    try:
        rec = json.loads(_pending_path().read_text(encoding="utf-8"))
    except Exception:
        return []
    done: List[str] = []
    for path, info in rec.get("files", {}).items():
        if base.get(path) != info.get("base"):
            continue
        dest = (ws / path).resolve()
        if ws.resolve() not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(info["data"]))
        done.append(path)
    for path, sha in rec.get("deletes", {}).items():
        if base.get(path) == sha and (ws / path).is_file():
            (ws / path).unlink()
            done.append(f"{path} (deleted)")
    return done


# --- is the data volume really persistent? login lives there too -----------------------------------
def _mark_boot() -> dict:
    """Count process starts in a marker on the data volume. boots > 1 proves the volume survived a redeploy."""
    try:
        f = store_dir() / ".boots.json"
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            d = {"first": _now(), "boots": 0}
        d["boots"] = int(d.get("boots", 0)) + 1
        d["last"] = _now()
        f.write_text(json.dumps(d), encoding="utf-8")
        return d
    except Exception:
        return {"first": "", "boots": 0}


BOOT = _mark_boot()


def volume_line() -> str:
    b = BOOT.get("boots", 0)
    if not b:
        return "⚠️ data folder not writable - login/plan will NOT survive a redeploy"
    if b == 1:
        return (f"💾 data folder first used {BOOT.get('first')} - not yet proven to survive a redeploy "
                "(needs a Railway volume mounted at /app/data; this count rises after each redeploy if it works)")
    return f"💾 data volume OK - survived {b - 1} redeploy(s) since {BOOT.get('first')}"


def login_files(home: str) -> List[str]:
    """Where freebuff saved its login under the given HOME."""
    out: List[str] = []
    try:
        root = Path(home) / ".config"
        if root.exists():
            for p in root.rglob("*"):
                if p.is_file() and "credential" in p.name.lower() and len(p.relative_to(root).parts) <= 3:
                    out.append(str(p))
    except OSError:
        pass
    return out


# --- keep freebuff's login across redeploys WITHOUT moving its HOME ---------------------------------
# freebuff keeps its login (and remembered projects) in ~/.config/manicode. Moving HOME onto the volume made it
# behave like a first run, so we leave HOME alone and just back up / restore that small config on the data volume.
MAX_CFG_FILE = 1024 * 1024


def _cfg_dir(home: str = "") -> Path:
    return Path(home or os.path.expanduser("~")) / ".config" / "manicode"


def _backup_dir() -> Path:
    d = store_dir() / "login-backup"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def backup_login(home: str = "") -> int:
    """Copy freebuff's small config files (credentials etc.) to the data volume. Returns files copied."""
    src, n = _cfg_dir(home), 0
    if not src.is_dir():
        return 0
    try:
        dst = _backup_dir()
        for f in src.rglob("*"):
            if f.is_file() and f.stat().st_size <= MAX_CFG_FILE:
                rel = f.relative_to(src)
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst / rel)
                try:
                    os.chmod(dst / rel, 0o600)
                except OSError:
                    pass
                n += 1
    except OSError:
        pass
    return n


def restore_login(home: str = "") -> int:
    """After a redeploy: put the saved login back if freebuff's config is missing it."""
    dst = _cfg_dir(home)
    try:
        bk = store_dir() / "login-backup"
        if not bk.is_dir() or not any(bk.rglob("*")):
            return 0
        if any("credential" in f.name.lower() for f in dst.rglob("*") if f.is_file()) if dst.is_dir() else False:
            return 0  # already logged in here
        n = 0
        for f in bk.rglob("*"):
            if f.is_file():
                rel = f.relative_to(bk)
                if (dst / rel).exists():
                    continue
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst / rel)
                n += 1
        return n
    except OSError:
        return 0


try:
    RESTORED = restore_login()
except Exception:
    RESTORED = 0

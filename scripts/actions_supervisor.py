#!/usr/bin/env python3
"""Run the bot for one GitHub Actions job, then hand off cleanly.

GitHub-hosted jobs are capped at 6 hours. This supervisor runs main.py for
BOT_RUN_SECONDS (default 5h40m), stops it with SIGINT so python-telegram-bot
shuts down cleanly, uploads the final state to MongoDB, and exits 0. The
workflow then queues the next run. A crash inside the run is restarted with a
short backoff; config, token and Telegram-conflict exits are not retried.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUN_SECONDS = 20400  # 5h40m; leaves a buffer before the 6h job cap
MAX_RUN_SECONDS = 21000
NON_RETRY_EXIT_CODES = {2, 3, 5, 11}
RESTART_DELAYS = (5, 15, 45, 120, 300)
HEARTBEAT_SECONDS = 900


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    print(f"[supervisor {stamp} UTC] {message}", flush=True)


def _run_seconds() -> int:
    raw = (os.getenv("BOT_RUN_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_RUN_SECONDS
    try:
        value = int(float(raw))
    except ValueError:
        _log(f"Invalid BOT_RUN_SECONDS={raw!r}; using {DEFAULT_RUN_SECONDS}s")
        return DEFAULT_RUN_SECONDS
    if value < 20:
        _log(f"BOT_RUN_SECONDS={value} is too short; using 20s")
        return 20
    return min(value, MAX_RUN_SECONDS)


def _start_bot(deadline: float) -> subprocess.Popen:
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("STORAGE_PATH", "./data/bot.db")
    # The bot's own event loop stops itself at the handoff time. This does not
    # depend on OS signal handlers, which can be ignored in hosted runners.
    remaining = max(1.0, deadline - time.monotonic())
    env["BOT_SELF_STOP_SECONDS"] = str(int(remaining) + 2)
    return subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "main.py")],
        cwd=str(ROOT),
        env=env,
    )


def _stop_bot(proc: subprocess.Popen, *, grace: int = 45) -> None:
    if proc.poll() is not None:
        return
    _log(f"Stopping bot pid={proc.pid} cleanly (SIGINT)...")
    try:
        proc.send_signal(signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
        _log(f"Bot stopped with code {proc.returncode}")
        return
    except subprocess.TimeoutExpired:
        _log("SIGINT timeout; sending SIGTERM")
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _log("SIGTERM timeout; killing bot")
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _final_sync() -> None:
    """Upload local state to MongoDB after the bot process exits."""
    if (os.getenv("MONGODB_URI") or "").strip() == "":
        _log("Final cloud backup skipped: MONGODB_URI is not set")
        return
    try:
        sys.path.insert(0, str(ROOT))
        from bot import cloud_store

        storage_path = os.getenv("STORAGE_PATH", "./data/bot.db")
        res = cloud_store.sync_now(storage_path, only_changed=False)
        if res.get("error"):
            _log(f"Final cloud backup error: {res['error']}")
        else:
            uploaded = ", ".join(res.get("uploaded") or []) or "no changed files"
            _log(f"Final cloud backup complete: {uploaded}")
    except Exception as exc:  # noqa: BLE001 - backup must never break the handoff
        _log(f"Final cloud backup failed: {type(exc).__name__}: {str(exc)[:160]}")


def main() -> int:
    os.chdir(ROOT)
    limit = _run_seconds()
    deadline = time.monotonic() + limit
    _log(f"Starting bot for up to {limit}s ({limit / 3600:.2f}h)")
    proc = _start_bot(deadline)
    restarts = 0
    next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS

    def _handle_signal(signum, _frame):
        _log(f"Supervisor received signal {signum}; shutting down")
        _stop_bot(proc)
        _final_sync()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while True:
        code = proc.poll()
        if code is not None:
            if code == 0:
                _log("Bot exited cleanly before the handoff time")
                break
            _log(f"Bot exited early with code {code}")
            if code in NON_RETRY_EXIT_CODES:
                _final_sync()
                return code
            if restarts >= len(RESTART_DELAYS):
                _log("Bot failed too many times in this run; giving up")
                _final_sync()
                return code or 1
            delay = RESTART_DELAYS[restarts]
            restarts += 1
            remaining = deadline - time.monotonic()
            if remaining <= delay + 5:
                _log("Not enough time left to restart; ending run")
                _final_sync()
                return code or 1
            _log(f"Restarting bot in {delay}s (restart {restarts}/{len(RESTART_DELAYS)})")
            time.sleep(delay)
            proc = _start_bot(deadline)
            next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
            continue
        now = time.monotonic()
        if now >= deadline:
            _log("Handoff time reached")
            _stop_bot(proc)
            break
        if now >= next_heartbeat:
            _log(f"Bot alive pid={proc.pid}; {deadline - now:.0f}s until handoff")
            next_heartbeat = now + HEARTBEAT_SECONDS
        time.sleep(2)

    _final_sync()
    _log("Run finished; workflow will queue the next run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

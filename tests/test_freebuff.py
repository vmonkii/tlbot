"""/freebuff tests: TUI screen helpers, login/task pty drivers (fake CLI), plan/state/pending/login persistence."""
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

# Isolate persisted state before importing bot.freebuff_tasks (module marks boot on import).
_TMP_ROOT = tempfile.mkdtemp(prefix="freebuff-test-")
os.environ.setdefault("STORAGE_PATH", os.path.join(_TMP_ROOT, "data", "bot.db"))

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import freebuff_tasks  # noqa: E402
from bot.telegram_app import TelegramTradingBot  # noqa: E402


# ---------------------------------------------------------------- helpers
def _fake_bin(tmp_path: Path, body: str) -> Path:
    d = tmp_path / "bin"
    d.mkdir(parents=True, exist_ok=True)
    script = d / "freebuff"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return d


FAKE_TASK = r'''
import sys, time

def paint(lines):
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines) + "\r\n")
    sys.stdout.flush()

paint([
    "\x1b[32mFreebuff\x1b[0m",
    "Sign in with ChatGPT…",
    "We lose money on every free user. Give your friends freebuff!",
    "Invite a friend · freebuff.com",
    "Ad",
    "VPN proxy: custom themes",
    "Try one of these: Explain this codebase | Improve my test coverage",
    "Enter a coding task",
])
line = sys.stdin.readline()
paint(["Freebuff", "working... 0m 02s  Esc"])
time.sleep(0.6)
paint(["Freebuff", "ANSWER: fixed the bug in bot/example.py", "Enter a coding task"])
time.sleep(30)
'''

FAKE_LOGIN = r'''
import sys, time

def out(s):
    sys.stdout.write(s + "\r\n")
    sys.stdout.flush()

out("\x1b[33mSign in with ChatGPT…\x1b[0m")
out("Press ENTER to login")
out("Open this URL in your browser: https://freebuff.com/login/device-abc")
out("Code: ABCD-1234")
line = sys.stdin.readline()
out("Successfully logged in as vmonkii")
time.sleep(30)
'''

FAKE_LOGIN_REQUIRED = r'''
import sys, time

def out(s):
    sys.stdout.write(s + "\r\n")
    sys.stdout.flush()

out("Freebuff")
out("Press ENTER to login")
out("Open this URL in your browser: https://freebuff.com/login/device-xyz")
time.sleep(30)
'''

FAKE_BUSY_FOREVER = r'''
import sys, time

def paint(lines):
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines) + "\r\n")
    sys.stdout.flush()

paint(["Freebuff", "Enter a coding task"])
sys.stdin.readline()
i = 0
while True:
    i += 1
    paint(["Freebuff", f"working... 0m 0{i}s  Esc"])
    time.sleep(0.4)
'''


def _fast_env(monkeypatch):
    monkeypatch.setenv("FREEBUFF_READY_IDLE", "0.8")
    monkeypatch.setenv("FREEBUFF_DONE_QUIET", "1.2")
    monkeypatch.setenv("FREEBUFF_FALLBACK_QUIET", "2.0")
    monkeypatch.setenv("FREEBUFF_NO_REPLY_IDLE", "1.5")
    monkeypatch.setenv("FREEBUFF_START_TIMEOUT", "10")
    monkeypatch.setenv("FREEBUFF_PING_EVERY", "999")


# ---------------------------------------------------------------- screen helpers
def test_screen_helpers_filter_ads_and_detect_state():
    rows = [
        "╭──────────────────────────────────────╮",
        "│ Freebuff   Sign in with ChatGPT…       │",
        "│ We lose money on every free user. Give your friends freebuff! │",
        "│ Invite a friend · freebuff.com        │",
        "│ Ad                                    │",
        "│ VPN proxy: hours remaining 3          │",
        "│ working... 9m 36s  Esc                │",
        "│ Enter a coding task                   │",
    ]
    st = freebuff_tasks.screen_state(rows)
    assert st["busy"] is True
    assert st["ready"] is True
    assert st["needs_login"] is False
    cleaned = " ".join(freebuff_tasks.clean_screen_lines(rows))
    for bad in ("Sign in with ChatGPT", "We lose money", "Invite a friend", "freebuff.com",
                "working...", "VPN", "Ad", "Enter a coding task"):
        assert bad not in cleaned

    # ads/footers that appear after typing must not count as the answer
    answer_rows = [
        "│ Freebuff │",
        "│ working... 0m 01s  Esc │",
        "│ ANSWER: real text │",
        "│ Enter a coding task │",
    ]
    assert freebuff_tasks.answer_lines(answer_rows, prompt="fix bug", baseline={"Freebuff"}) == ["ANSWER: real text"]

    st_login = freebuff_tasks.screen_state(
        ["Press ENTER to login", "Open this URL in your browser: https://freebuff.com/login/abc"])
    assert st_login["needs_login"] is True
    assert st_login["login_urls"] == ["https://freebuff.com/login/abc"]

    info = freebuff_tasks.extract_login_info("Open https://example.com/auth. Code: ABCD-1234")
    assert "https://example.com/auth" in info["urls"]
    assert "ABCD-1234" in info["codes"]

    st_proj = freebuff_tasks.screen_state(["Navigate to your project folder", "Select project directory"])
    assert st_proj["needs_project"] is True

    st_perm = freebuff_tasks.screen_state(["Do you want to proceed? (y/n)"])
    assert st_perm["permission"] is True


def test_env_and_binary_lookup(tmp_path, monkeypatch):
    env = freebuff_tasks.freebuff_env()
    assert env["TERM"] == "xterm-256color"
    assert "--max-old-space-size" in env["NODE_OPTIONS"]
    assert env["LINES"] == "60" and env["COLUMNS"] == "220"
    d = _fake_bin(tmp_path, "print('ok')\n")
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    assert Path(freebuff_tasks.find_freebuff_bin()).parent == d


# ---------------------------------------------------------------- pty drivers (fake CLI)
def test_login_flow_extracts_url_and_code(tmp_path, monkeypatch):
    d = _fake_bin(tmp_path, FAKE_LOGIN)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    sent = []
    result = freebuff_tasks.run_freebuff_login(sent.append, timeout=10)
    joined = "\n".join(sent)
    assert "https://freebuff.com/login/device-abc" in joined
    assert "ABCD-1234" in joined
    assert result.startswith("✅ Logged in.")


def test_pty_task_ignores_ads_and_returns_answer(tmp_path, monkeypatch):
    _fast_env(monkeypatch)
    d = _fake_bin(tmp_path, FAKE_TASK)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    t0 = time.time()
    out = TelegramTradingBot._run_freebuff_pty("fix the bug")
    elapsed = time.time() - t0
    assert TelegramTradingBot._fb_status == "done"
    assert "ANSWER: fixed the bug in bot/example.py" in out
    for bad in ("Sign in with ChatGPT", "We lose money", "Invite a friend", "working...", "VPN"):
        assert bad not in out
    assert elapsed < 20, f"driver waited too long: {elapsed:.1f}s"


def test_pty_asks_for_login(tmp_path, monkeypatch):
    _fast_env(monkeypatch)
    d = _fake_bin(tmp_path, FAKE_LOGIN_REQUIRED)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    out = TelegramTradingBot._run_freebuff_pty("do work")
    assert TelegramTradingBot._fb_status == "login"
    assert "isn't logged in" in out and "/freebuff login" in out


def test_pty_stop_flag(tmp_path, monkeypatch):
    _fast_env(monkeypatch)
    d = _fake_bin(tmp_path, FAKE_BUSY_FOREVER)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    freebuff_tasks.STOP.set()
    try:
        t0 = time.time()
        out = TelegramTradingBot._run_freebuff_pty("do work")
        assert TelegramTradingBot._fb_status == "stopped"
        assert time.time() - t0 < 5
        assert out
    finally:
        freebuff_tasks.STOP.clear()


# ---------------------------------------------------------------- plan / state / pending / login backup
def test_plan_state_and_pending_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "data" / "bot.db"))
    freebuff_tasks.reset_plan()
    assert freebuff_tasks.begin("fix the bot") is False
    freebuff_tasks.checkpoint("working... step 1")
    st = freebuff_tasks.load_state()
    assert st["status"] == "running" and st["task"] == "fix the bot" and "step 1" in st["tail"]

    ws = tmp_path / "ws"
    (ws / ".freebuff").mkdir(parents=True)
    freebuff_tasks.put_in_workspace(ws)
    tasks = ws / ".freebuff" / "TASKS.md"
    text = tasks.read_text(encoding="utf-8")
    assert "BOT:START" in text and "Freebuff task plan" in text
    tasks.write_text(text.replace("- [ ] (freebuff: write the plan", "- [x] added step\n- [ ] (freebuff: write the plan"),
                     encoding="utf-8")
    freebuff_tasks.collect_from_workspace(ws)
    assert "added step" in freebuff_tasks.read_tasks()

    freebuff_tasks.finish("done", "all done")
    assert freebuff_tasks.load_state()["status"] == "done"

    base = {"a.py": "sha-old", "b.py": "sha-b"}
    assert freebuff_tasks.save_pending({"a.py": b"print('new')\n"}, {"b.py"}, base) == 2
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / "b.py").write_text("old")
    restored = freebuff_tasks.restore_pending(ws2, base)
    assert "a.py" in restored and (ws2 / "a.py").read_bytes() == b"print('new')\n"
    assert not (ws2 / "b.py").exists()
    # a changed base file is never overwritten
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    assert freebuff_tasks.restore_pending(ws3, {"a.py": "sha-changed"}) == []
    assert not (ws3 / "a.py").exists()


def test_login_backup_restore_logout(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "data" / "bot.db"))
    home = tmp_path / "home"
    cfg = home / ".config" / "manicode"
    cfg.mkdir(parents=True)
    cred = cfg / "credentials.json"
    cred.write_text('{"token":"x"}', encoding="utf-8")
    assert freebuff_tasks.is_logged_in(str(home)) is True
    assert freebuff_tasks.backup_login(str(home)) >= 1
    cred.unlink()
    assert freebuff_tasks.restore_login(str(home)) >= 1
    assert cred.exists()
    removed = freebuff_tasks.logout(str(home))
    assert removed and not cred.exists()
    assert freebuff_tasks.is_logged_in(str(home)) is False


def test_cmd_freebuff_logout_and_reset(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "data" / "bot.db"))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.setenv("FREEBUFF_HOME", str(tmp_path / "home"))
    home = tmp_path / "home"
    cfg = home / ".config" / "manicode"
    cfg.mkdir(parents=True)
    cred = cfg / "credentials.json"
    cred.write_text('{"token":"x"}', encoding="utf-8")
    freebuff_tasks.backup_login(str(home))
    bot = object.__new__(TelegramTradingBot)
    sent = []

    async def reply(text="", **kwargs):
        sent.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=111), effective_chat=SimpleNamespace(id=111),
                             message=SimpleNamespace(reply_text=reply))
    asyncio.run(bot._cmd_freebuff(update, SimpleNamespace(args=["logout"], user_data={})))
    assert not cred.exists()
    assert any("Removed saved freebuff login" in s for s in sent)

    freebuff_tasks.begin("old task")
    asyncio.run(bot._cmd_freebuff(update, SimpleNamespace(args=["reset"], user_data={})))
    assert freebuff_tasks.load_state()["status"] == "idle"

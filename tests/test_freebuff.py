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


def test_chat_available_needs_official_developer_api_key(monkeypatch):
    monkeypatch.delenv("FREEBUFF_API_KEY", raising=False)
    monkeypatch.setenv("FREEBUFF_CHAT", "1")
    assert freebuff_tasks.chat_available() is False  # no Developer API key: never drive the CLI
    monkeypatch.setenv("FREEBUFF_API_KEY", "fb_test")
    assert freebuff_tasks.chat_available() is True
    monkeypatch.setenv("FREEBUFF_CHAT", "0")
    assert freebuff_tasks.chat_available() is False
    freebuff_tasks.CHAT_BUSY.set()
    try:
        monkeypatch.setenv("FREEBUFF_CHAT", "1")
        assert freebuff_tasks.ask_chat("hi") == ("", "busy")
    finally:
        freebuff_tasks.CHAT_BUSY.clear()


def test_chat_task_and_context_carry_nova_mind(tmp_path):
    ws = tmp_path / "ws"
    ctx_path = freebuff_tasks.write_chat_context(
        ws, extra="LIVE BOT STATE: balance 609", history="You: remember my plan",
        commands="/risk, /pnl", prompt="check my risk")
    text = ctx_path.read_text(encoding="utf-8")
    assert ctx_path.parent.name == ".freebuff" and ctx_path.name == "CHAT_CONTEXT.md"
    assert "mind inside Nova Prime" in text and "balance 609" in text
    assert "remember my plan" in text and "/risk, /pnl" in text and "BOT_ACTIONS" in text
    assert "check my risk" in text
    task = freebuff_tasks.build_chat_task("fix the bug", edit_mode=True)
    assert "mind inside Nova Prime" in task and "CHAT_CONTEXT.md" in task and "Push" in task
    ro = freebuff_tasks.build_chat_task("why did today lose money?", edit_mode=False,
                                        context_file=".freebuff/CHAT_CONTEXT.md")
    assert "mind inside Nova Prime" in ro and "read-only" in ro and ".freebuff/CHAT_CONTEXT.md" in ro
    assert len(ro) < 700  # short prompt; long facts stay in the context file
    inline = freebuff_tasks.build_chat_task("why did today lose money?", edit_mode=False,
                                            extra="NOVA TEAM: risk manager", history="You: hi")
    assert "mind inside Nova Prime" in inline and "read-only" in inline and "NOVA TEAM" in inline
    assert freebuff_tasks.is_chrome_line("Reply to Freebuff on the go                                      Ad")
    assert freebuff_tasks.is_chrome_line("Answer its questions from your phone so work keeps moving.")


def test_ask_readonly_uses_official_developer_api(tmp_path, monkeypatch):
    import json
    import urllib.request
    monkeypatch.setenv("FREEBUFF_CHAT", "1")
    monkeypatch.setenv("FREEBUFF_API_KEY", "fb_test")
    monkeypatch.delenv("FREEBUFF_API_BASE", raising=False)
    monkeypatch.delenv("FREEBUFF_API_MODEL", raising=False)
    captured = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"role": "assistant", "content": "Nova answer"}}]}).encode()

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["body"] = json.loads(req.data.decode())
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out, status = freebuff_tasks.ask_readonly("who are you?", extra="NOVA TEAM: risk manager",
                                              history="You: hi", commands="/risk", root=tmp_path)
    assert (out, status) == ("Nova answer", "done")
    assert captured["url"] == "https://freebuff.com/api/v1/paid/chat/completions"
    assert captured["auth"] == "Bearer fb_test"
    body = captured["body"]
    assert body["model"] == "deepseek-v4.1-flash" and body["stream"] is False
    assert body["messages"][1] == {"role": "user", "content": "who are you?"}
    sysmsg = body["messages"][0]["content"]
    assert "mind inside Nova Prime" in sysmsg and "NOVA TEAM: risk manager" in sysmsg
    assert "You: hi" in sysmsg and "/risk" in sysmsg and "BOT_ACTIONS" in sysmsg


def test_telegram_text_and_ask_route_to_freebuff_first(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from bot import file_push, ultron

    bot = object.__new__(TelegramTradingBot)
    sent = []

    class Msg:
        async def reply_text(self, text="", **kwargs):
            sent.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=111),
                             effective_chat=SimpleNamespace(id=111),
                             message=Msg())
    context = SimpleNamespace(args=[], user_data={})
    calls = []

    async def fake_start(update, context, prompt, **kw):
        calls.append((prompt, kw))

    bot._start_freebuff_job = fake_start
    bot._fallback_text = lambda *a, **kw: calls.append(("fallback", kw))
    bot._command_map = lambda: {}
    monkeypatch.setattr(file_push, "is_authorized", lambda update: True)
    monkeypatch.setattr(freebuff_tasks, "chat_available", lambda: True)
    asyncio.run(bot._process_ronin_text(update, context, "check my risk"))
    assert calls and calls[0][0] == "check my risk" and calls[0][1].get("chat_mode") is True
    calls.clear()
    context.args = ["explain my risk"]
    asyncio.run(bot._cmd_ask(update, context))
    assert calls and calls[0][0] == "explain my risk" and calls[0][1].get("chat_mode") is True


def test_telegram_text_falls_back_to_nova_only_when_freebuff_unavailable(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from bot import file_push

    bot = object.__new__(TelegramTradingBot)
    sent = []

    class Msg:
        async def reply_text(self, text="", **kwargs):
            sent.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=111),
                             effective_chat=SimpleNamespace(id=111), message=Msg())
    context = SimpleNamespace(args=[], user_data={})
    fallback = []

    async def fake_ronin(update, context, question, depth=0, untrusted=False):
        fallback.append(question)

    bot._run_ronin_question = fake_ronin
    bot._command_map = lambda: {}
    monkeypatch.setattr(file_push, "is_authorized", lambda update: True)
    monkeypatch.setattr(freebuff_tasks, "chat_available", lambda: False)
    monkeypatch.setattr("bot.ultron.route", lambda q: "chat")
    asyncio.run(bot._process_ronin_text(update, context, "hello"))
    assert fallback == ["hello"]


def test_freebuff_chat_job_replies_as_nova_and_applies_actions(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from bot import shell

    monkeypatch.setenv("STORAGE_PATH", str(freebuff_tasks.store_dir().parent / "jobtest" / "bot.db"))
    monkeypatch.setattr(shell, "enabled", lambda: False)
    bot = object.__new__(TelegramTradingBot)
    sent, logged = [], []

    class Msg:
        async def reply_text(self, text="", **kwargs):
            sent.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=111),
                             effective_chat=SimpleNamespace(id=111), message=Msg())
    context = SimpleNamespace(args=[], user_data={})
    bot._command_map = lambda: {}
    bot._get_chat_history_text = lambda q="": ""
    bot._append_chat_log = lambda role, text: logged.append((role, text))
    seen_actions = []

    async def fake_apply(update, context, actions, untrusted=False):
        seen_actions.extend(actions)
        return (["/risk"], [])

    bot._apply_bot_actions = fake_apply

    seen_ask = {}

    def fake_ask(question, **kw):
        seen_ask["question"] = question
        seen_ask["kw"] = kw
        return "Answer as Nova Prime.\n<BOT_ACTIONS>[\"/risk\"]</BOT_ACTIONS>", "done"

    monkeypatch.setattr(freebuff_tasks, "ask_readonly", fake_ask)

    async def run():
        await bot._start_freebuff_job(update, context, "check my risk", chat_mode=True, fallback_text="check my risk")
        for t in list(getattr(bot, "_bg_tasks", set())):
            await t

    asyncio.run(run())
    assert seen_ask["question"] == "check my risk" and "extra" in seen_ask["kw"]
    assert any("Freebuff is thinking as Nova" in s for s in sent)
    assert any("Answer as Nova Prime." in s and "/risk" in s for s in sent)
    assert seen_actions == ["/risk"] and "/risk" in context.user_data.get("last_reply", "")
    assert any(r == "NOVA" and "Answer as Nova Prime." in t for r, t in logged)


def test_freebuff_chat_job_falls_back_on_login_or_no_reply(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from bot import shell

    monkeypatch.setattr(shell, "enabled", lambda: False)
    bot = object.__new__(TelegramTradingBot)
    sent, fallback = [], []

    class Msg:
        async def reply_text(self, text="", **kwargs):
            sent.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=111),
                             effective_chat=SimpleNamespace(id=111), message=Msg())
    context = SimpleNamespace(args=[], user_data={})
    bot._command_map = lambda: {}
    bot._get_chat_history_text = lambda q="": ""
    bot._append_chat_log = lambda *a, **k: None

    async def fake_fallback(update, context, txt, allow_code=True):
        fallback.append((txt, allow_code))

    bot._fallback_text = fake_fallback

    def fake_ask(question, **kw):
        return "", "no_reply"

    monkeypatch.setattr(freebuff_tasks, "ask_readonly", fake_ask)

    async def run():
        await bot._start_freebuff_job(update, context, "hello", chat_mode=True, fallback_text="hello")
        for t in list(getattr(bot, "_bg_tasks", set())):
            await t

    asyncio.run(run())
    assert fallback == [("hello", True)]
    assert any("Using Nova fallback" in s for s in sent)
    assert freebuff_tasks.CHAT_BUSY.is_set() is False

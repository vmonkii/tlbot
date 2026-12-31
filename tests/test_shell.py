"""/sh terminal: workspace sync, command run, secret stripping, timeout, auto-stage, delete, push."""
import asyncio, io, os, shutil, sys, zipfile
from pathlib import Path
from unittest.mock import MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import telegram
from telegram import Update
from bot import file_push, shell
shell.WS_ROOT = Path("/tmp/ws_test")

REPO = {"bot/a.py": b"A=1\n", "bot/old.txt": b"x\n", "README.md": b"hi\n"}
class FG:
    commits = []
    def download_zip(self):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for p, d in REPO.items(): z.writestr("o-r-abc123/" + p, d)
        return b.getvalue()
    def commit_files(self, files, msg, modes=None, deletes=None):
        FG.commits.append((files, msg, deletes)); return "https://github.com/x/commit/abc"
SENT = []
async def send(self, chat_id, text, *a, **k):
    SENT.append((text, k.get("reply_markup"))); return telegram.Message(message_id=len(SENT), date=None, chat=telegram.Chat(111, "private"))
async def edit(self, text=None, *a, **k): SENT.append((text, None)); return True
async def ans(self, *a, **k): return True
telegram.Bot.send_message = send; telegram.Bot.edit_message_text = edit; telegram.Bot.answer_callback_query = ans
n = [0]
def msg(uid, text):
    n[0] += 1
    return {"update_id": n[0], "message": {"message_id": n[0], "date": 1, "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": "V"}, "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}}
def cb(uid, data):
    n[0] += 1
    return {"update_id": n[0], "callback_query": {"id": str(n[0]), "chat_instance": "c", "data": data,
            "from": {"id": uid, "is_bot": False, "first_name": "V"},
            "message": {"message_id": 5, "date": 1, "chat": {"id": uid, "type": "private"}, "text": "x"}}}

async def main():
    telegram.Bot.send_message = send; telegram.Bot.edit_message_text = edit; telegram.Bot.answer_callback_query = ans
    file_push.get_github = lambda: FG()
    shell.WS_ROOT = Path('/tmp/ws_test')
    shutil.rmtree("/tmp/ws_test", ignore_errors=True)
    from bot.telegram_app import TelegramTradingBot
    app = TelegramTradingBot("123:ABC", MagicMock(), MagicMock())._app
    bot = app.bot; bot._bot_user = telegram.User(1, "b", True, username="bb"); bot._initialized = True; app._initialized = True
    async def feed(u): await app.process_update(Update.de_json(u, bot))
    def txt(): return "\n".join(t or "" for t, _ in SENT)
    ok = 0
    def check(name, c, x=""):
        nonlocal ok
        print(("PASS " if c else "FAIL ") + name + ("" if c else f" -> {x}")); assert c, x; ok += 1

    await feed(msg(999, "/sh echo hi")); check("unauthorized denied", "Not authorized" in txt())
    shutil.rmtree("/tmp/ws_test_store", ignore_errors=True)
    check("ON by default (no env var needed)", shell.enabled())
    SENT.clear(); await feed(msg(111, "/sh off")); await feed(msg(111, "/sh echo hi"))
    check("/sh off disables", "Shell is off" in txt() and not shell.enabled(), txt())
    SENT.clear(); await feed(msg(111, "/sh on")); check("/sh on re-enables", shell.enabled())

    SENT.clear(); await feed(msg(111, "/sh echo 'new doc' > VEST_SETUP.md && printf 'B=2\\n' > bot/b.py && rm bot/old.txt"))
    t = txt()
    check("new file staged", "🆕 VEST_SETUP.md" in t and "🆕 bot/b.py" in t, t)
    check("deletion staged", "🗑 bot/old.txt" in t, t)

    SENT.clear(); await feed(msg(111, "/sh env"))
    check("secret values masked", "ghp_SECRET123" not in txt(), txt()[:300])

    SENT.clear(); await feed(msg(111, "/sh -t 1 sleep 5"))
    check("timeout kills", "killed after 1s" in txt(), txt())

    SENT.clear(); await feed(msg(111, "/sh printf 'def x(:\\n' > bot/bad.py"))
    check("syntax error blocked", "bot/bad.py" in txt() and "NOT staged" in txt(), txt())
    await feed(msg(111, "/sh rm bot/bad.py"))

    SENT.clear(); await feed(msg(111, "/sh cd bot")); await feed(msg(111, "/sh pwd"))
    check("cd persists", "/bot" in txt() and "ws_test" in txt(), txt())
    await feed(msg(111, "/sh cd .."))
    SENT.clear(); await feed(msg(111, "/sh cd /etc")); check("cd outside blocked", "can't cd" in txt(), txt())
    await feed(msg(111, "/sh cd"))

    SENT.clear(); await feed(msg(111, "/sh python3 -c \"print(1+1)\""))
    check("quotes handled / command output", "2" in txt())

    SENT.clear(); await feed(cb(111, "ronin_push:approve")); await asyncio.sleep(0.2)
    check("one commit", len(FG.commits) == 1)
    files, m, dels = FG.commits[0]
    check("commit has new files + deletion", set(files) == {"VEST_SETUP.md", "bot/b.py"} and dels == {"bot/old.txt"}, str((set(files), dels)))
    check("success msg mentions 3", "Pushed 3" in txt(), txt())

    SENT.clear(); await feed(msg(111, "/sh ls")); check("re-syncs after push", "Syncing" in txt())
    print(f"{ok} checks passed")

def test_shell():
    keys = ("TELEGRAM_CHAT_ID", "GITHUB_TOKEN", "SHELL_WORKDIR", "STORAGE_PATH", "ENABLE_SHELL")
    old_env = {k: os.environ.get(k) for k in keys}
    old_get = file_push.get_github
    os.environ.update(TELEGRAM_CHAT_ID="111", GITHUB_TOKEN="ghp_SECRET123",
                      SHELL_WORKDIR="/tmp/ws_test", STORAGE_PATH="/tmp/ws_test_store")
    os.environ.pop("ENABLE_SHELL", None)
    file_push.get_github = lambda: FG()
    try:
        asyncio.run(main())
    finally:
        file_push.get_github = old_get
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
if __name__ == "__main__": test_shell()

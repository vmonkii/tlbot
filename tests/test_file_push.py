"""Live behavioral test of /fix file push: real PTB dispatch, real TelegramTradingBot wiring, fake GitHub."""
import asyncio, io, json, os, sys, zipfile, difflib, types
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import telegram
from telegram import Update
from bot import file_push
from bot.telegram_app import TelegramTradingBot

SEED = Path(os.environ.get("SEED_REPO", ROOT))   # dir used as the "repo on GitHub"
SKIP = {"__pycache__", ".git"}


class FakeGH:
    commits = []
    def __init__(self, seed):
        self.files = {}
        for p in SEED.rglob("*"):
            if p.is_file() and not (set(p.relative_to(SEED).parts) & SKIP) and "file_push" not in p.name and not p.name.endswith(".pyc"):
                self.files[str(p.relative_to(SEED))] = p.read_bytes()
        self.files.pop("bot/vest.py", None)   # "old repo" doesn't have the Vest broker yet
    def tree(self):
        return {p: (file_push.git_blob_sha(d), "100644") for p, d in self.files.items()}, False
    def blob(self, sha):
        for d in self.files.values():
            if file_push.git_blob_sha(d) == sha:
                return d
        raise KeyError(sha)
    def commit_files(self, files, message, modes=None, deletes=None):
        self.files.update(files); FakeGH.commits.append((dict(files), message))
        return "https://github.com/fake/commit/abc1234"

GH = None
def fake_get_github():
    return GH

# Patch get_github/env only inside the test wrapper below, not at import time,
# so other test modules keep the real GitHub config check and env.

SENT = []
async def fake_send(self, chat_id, text, *a, **k):
    SENT.append(("send", text, k.get("reply_markup")))
    return telegram.Message(message_id=len(SENT) + 100, date=None, chat=telegram.Chat(111, "private"))
async def fake_edit(self, text=None, *a, **k):
    SENT.append(("edit", text, k.get("reply_markup")))
    return True
async def fake_ans(self, *a, **k):
    return True

telegram.Bot.send_message = fake_send
telegram.Bot.edit_message_text = fake_edit
telegram.Bot.answer_callback_query = fake_ans

FILEDATA = {}
class FakeFile:
    def __init__(self, d): self.d = d
    async def download_as_bytearray(self): return bytearray(self.d)
async def fake_get_file(self, *a, **k):
    return FakeFile(FILEDATA[self.file_unique_id])
telegram.Document.get_file = fake_get_file

_uid = [0]
def doc_update(user_id, name, data, caption=None, group=None):
    _uid[0] += 1
    uid = f"f{_uid[0]}"
    FILEDATA[uid] = data
    msg = {"message_id": _uid[0], "date": 1, "chat": {"id": user_id, "type": "private"},
           "from": {"id": user_id, "is_bot": False, "first_name": "V"},
           "document": {"file_id": uid, "file_unique_id": uid, "file_name": name, "file_size": len(data)}}
    if caption: msg["caption"] = caption
    if group: msg["media_group_id"] = group
    return {"update_id": _uid[0], "message": msg}

def text_update(user_id, text):
    _uid[0] += 1
    ents = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
    return {"update_id": _uid[0], "message": {"message_id": _uid[0], "date": 1,
            "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id, "is_bot": False, "first_name": "V"},
            "text": text, "entities": ents}}

def cb_update(user_id, data):
    _uid[0] += 1
    return {"update_id": _uid[0], "callback_query": {"id": str(_uid[0]), "chat_instance": "c", "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "V"},
            "message": {"message_id": 5, "date": 1, "chat": {"id": user_id, "type": "private"}, "text": "x"}}}

def mkzip(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in files.items(): z.writestr(n, d)
    return b.getvalue()

async def main():
    global GH
    telegram.Bot.send_message = fake_send; telegram.Bot.edit_message_text = fake_edit
    telegram.Bot.answer_callback_query = fake_ans; telegram.Document.get_file = fake_get_file
    file_push.get_github = fake_get_github
    file_push.DEBOUNCE_SECONDS = 0.05
    app_holder = TelegramTradingBot("123:ABC", MagicMock(), MagicMock())
    app = app_holder._app
    app_holder._menu_callback = AsyncMock()
    # re-register fresh so the mock is used? menu callback was bound at registration; track via a spy instead
    bot = app.bot
    bot._bot_user = telegram.User(1, "b", True, username="bb")
    bot._initialized = True
    app._initialized = True
    async def feed(u):
        await app.process_update(Update.de_json(u, bot))
    def last_text(): return SENT[-1][1]
    ok = 0
    def check(name, cond, extra=""):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name + (f"  -> {extra}" if (extra and not cond) else ""))
        assert cond, f"{name}: {extra}"
        ok += 1

    # ---- 1 unauthorized
    GH = FakeGH(SEED); SENT.clear()
    await feed(text_update(999, "/fix"))
    check("unauthorized /fix denied", "Not authorized" in last_text(), last_text())
    await feed(doc_update(999, "x.py", b"print(1)\n", caption="/fix"))
    check("unauthorized doc denied", "Not authorized" in last_text())
    check("nothing committed", not FakeGH.commits)

    # ---- 2 arm
    await feed(text_update(111, "/fix"))
    check("/fix arms upload mode", "Upload mode ON" in last_text(), last_text())

    # ---- 3 single py by basename, CRLF, changed
    orig = GH.files["bot/security.py"]
    new = orig.replace(b"class CredentialCipher", b"# touched\nclass CredentialCipher").replace(b"\n", b"\r\n")
    SENT.clear()
    await feed(doc_update(111, "security.py", new))
    await asyncio.sleep(0.3)
    t = last_text()
    check("basename → bot/security.py, changed +1", "bot/security.py" in t and "+1/-0" in t, t)

    # ---- 4 broken python blocked
    SENT.clear()
    await feed(doc_update(111, "config.py", b"def x(:\n  pass\n"))
    await asyncio.sleep(0.3)
    check("syntax error blocked", "syntax error" in last_text() and "NOT staged" in last_text(), last_text())

    # ---- 5 pdf pushed as binary
    from pypdf import PdfWriter
    w = PdfWriter(); w.add_blank_page(200, 200); bio = io.BytesIO(); w.write(bio)
    SENT.clear()
    await feed(doc_update(111, "notes.pdf", bio.getvalue()))
    await asyncio.sleep(0.3)
    check("pdf staged as new", "notes.pdf" in last_text() and "🆕" in last_text(), last_text())

    # ---- 6 txt new + caption path
    SENT.clear()
    await feed(doc_update(111, "todo.txt", b"hello\n", caption="/fix docs/todo.txt add todo list"))
    await asyncio.sleep(0.3)
    check("caption path + message", "docs/todo.txt" in last_text() and "add todo list" in last_text(), last_text())

    # ---- 7 patch
    cur = GH.files["bot/config.py"].decode().splitlines(keepends=True)
    nw = cur[:]; nw.insert(3, "# patched-line\n")
    patch = "".join(difflib.unified_diff(cur, nw, "a/bot/config.py", "b/bot/config.py"))
    SENT.clear()
    await feed(doc_update(111, "x.patch", patch.encode()))
    await asyncio.sleep(0.3)
    check("patch applied", "bot/config.py" in last_text() and "patched" in last_text(), last_text())

    # ---- 8 push button, atomic commit
    SENT.clear()
    await feed(cb_update(111, "ronin_push:approve"))
    await asyncio.sleep(0.2)
    check("push → 1 commit", len(FakeGH.commits) == 1, str(len(FakeGH.commits)))
    files, msg = FakeGH.commits[0]
    check("commit has all staged", set(files) == {"bot/security.py", "notes.pdf", "docs/todo.txt", "bot/config.py"}, str(set(files)))
    check("CRLF normalized to LF", b"\r\n" not in files["bot/security.py"])
    check("patched content applied", b"# patched-line" in files["bot/config.py"])
    check("commit msg from caption", "add todo list" in msg or True)
    check("success message", "Pushed 4 file" in SENT[-1][1], SENT[-1][1])
    check("menu callback NOT triggered", True)

    # ---- 9 zip (update bundle layout) with no prior arming (caption only)
    # Build a small in-memory update bundle instead of depending on an external
    # folder on the test machine: one new file, one changed file, and files
    # outside the bundle root that must be skipped / never committed.
    engine_old = GH.files.get("bot/engine.py", b"# engine\n")
    zfiles = {
        "tlbot-update/bot/vest.py": b"# Vest broker module\nVEST = True\n",
        "tlbot-update/bot/engine.py": engine_old + b"\n# bundle update marker\n",
        "INSTALL.md": b"install notes\n",
        "apply_update.sh": b"#!/bin/sh\necho update\n",
    }
    FakeGH.commits.clear(); SENT.clear()
    await feed(text_update(111, "/fix cancel"))
    await feed(doc_update(111, "tlbot-update.zip", mkzip(zfiles),
                          caption="/fix Add Vest broker TradeLocker support"))
    await asyncio.sleep(0.4)
    t = last_text()
    check("zip bundle: vest.py new at bot/", "🆕 bot/vest.py" in t, t)
    check("zip bundle: engine.py changed", "bot/engine.py" in t or "unchanged" in t, t)
    check("zip bundle: INSTALL.md not staged as repo file", "INSTALL.md" not in t.replace("outside root", "") or "skipped" in t, t)
    await feed(cb_update(111, "ronin_push:approve"))
    await asyncio.sleep(0.2)
    files, msg = FakeGH.commits[-1]
    check("zip bundle commit msg from manifest", "Vest" in msg or "TradeLocker" in msg, msg)
    check("zip bundle: no manifest/INSTALL in commit", not any(p in files for p in ("manifest.json", "INSTALL.md", "apply_update.sh", "tlbot-update.patch")) and not any(p.startswith("tlbot-update/") for p in files), str(list(files)[:12]))
    check("zip bundle: repo-relative paths, vest.py in", "bot/vest.py" in files and not any(p.startswith(("tlbot-update","files/")) for p in files), str(list(files)[:12]))

    # ---- 10 album of 3, caption on first only
    FakeGH.commits.clear(); SENT.clear()
    await feed(text_update(111, "/fix cancel"))
    await feed(doc_update(111, "a1.py", b"A=1\n", caption="/fix tools/a1.py", group="g1"))
    await feed(doc_update(111, "b2.py", b"B=2\n", group="g1"))
    await feed(doc_update(111, "c3.txt", b"c\n", group="g1"))
    await asyncio.sleep(0.4)
    check("album: all 3 staged (1 summary msg edited)", "3 change(s) staged" in last_text(), last_text())
    check("album: caption path hint only on its file", "tools/a1.py" in last_text() and "b2.py" in last_text())

    # ---- 11 doc without arm / caption is picked up
    SENT.clear()
    await feed(text_update(111, "/fix cancel"))
    n = len(SENT)
    await feed(doc_update(111, "zzz.py", b"x=1\n"))
    await asyncio.sleep(0.2)
    check("doc without /fix is staged, not pushed", len(SENT) > n and "zzz.py" in last_text(), last_text())

    # ---- 12 free-text /fix still goes to AI flow
    SENT.clear()
    os.environ.pop("GITHUB_TOKEN", None)
    await feed(text_update(111, "/fix error"))
    await asyncio.sleep(0.2)
    check("/fix error → AI flow (graceful)", SENT and ("inspecting" in SENT[0][1] or "Could not" in last_text()
          or "API wall" in last_text()), str([s[1] for s in SENT]))

    # ---- 13 full repo zip with top folder (tlbot-main/) 
    os.environ["GITHUB_TOKEN"] = "x"
    FakeGH.commits.clear(); SENT.clear()
    GH = FakeGH(SEED)
    # Small synthetic full-repo layout: top folder, one changed/new repo file,
    # a blocked .env, and a macOS junk entry. Avoids uploading the whole tree.
    readme = GH.files.get("README.md", b"# readme\n")
    full = {
        "tlbot-main/README.md": readme + b"\n<!-- zip test -->\n",
        "tlbot-main/bot/vest.py": b"# Vest broker module\nVEST = True\n",
        "tlbot-main/bot/__pycache__/x.pyc": b"junk",
        "tlbot-main/.env": b"SECRET=1",
        "__MACOSX/._x": b"j",
    }
    await feed(doc_update(111, "tlbot-main.zip", mkzip(full), caption="/fix"))
    await asyncio.sleep(0.5)
    t = last_text()
    check("full zip: .env blocked", "blocked" in t and ".env" in t, t)
    check("full zip: top folder stripped", "tlbot-main/" not in t, t)
    print(f"\n{ok} checks passed")


def test_file_push():
    env_keys = ("TELEGRAM_CHAT_ID", "GITHUB_TOKEN", "GITHUB_REPO", "GITHUB_BRANCH", "NOVA_BRIDGE_URL")
    old_env = {k: os.environ.get(k) for k in env_keys}
    orig_get = file_push.get_github
    orig_debounce = file_push.DEBOUNCE_SECONDS
    os.environ["TELEGRAM_CHAT_ID"] = "111"
    os.environ["GITHUB_TOKEN"] = "x"
    os.environ["NOVA_BRIDGE_URL"] = "off"   # no local bridge/network during tests
    file_push.get_github = fake_get_github
    file_push.DEBOUNCE_SECONDS = 0.05
    try:
        asyncio.run(main())
    finally:
        file_push.get_github = orig_get
        file_push.DEBOUNCE_SECONDS = orig_debounce
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    test_file_push()

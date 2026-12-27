"""First-run onboarding, private owner lock, and removal of owner defaults."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet

from bot import advisor, file_push, onboarding
from bot.models import UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import TelegramTradingBot

# test_file_push monkeypatches file_push.get_github; keep the real one for this check.
_REAL_GET_GITHUB = file_push.get_github


def _store(tmp: str) -> UserConfigStore:
    return UserConfigStore(str(Path(tmp) / "bot.db"), CredentialCipher(Fernet.generate_key().decode()))


def _update(uid: int, **extra):
    values = {
        "effective_user": SimpleNamespace(id=uid),
        "effective_chat": SimpleNamespace(id=uid),
        "callback_query": None,
        "message": None,
        "effective_message": None,
    }
    values.update(extra)
    return SimpleNamespace(**values)


class OnboardingTextTest(unittest.TestCase):
    def test_disclosure_and_guide_cover_required_topics(self):
        disc = onboarding.disclosure_text()
        self.assertIn("USE AT YOUR OWN RISK", disc)
        self.assertIn("not financial advice", disc)
        guide = onboarding.guide_text()
        for needle in ("MONGODB_URI", "/youpick", "/setcreds", "crypto_paper", "ALLOWED_USER_IDS", "your own copy"):
            self.assertIn(needle, guide)
        for part in onboarding.guide_parts():
            self.assertLess(len(part), 3900)
            self.assertNotIn("<id>", part)
            self.assertNotIn("<area>", part)

    def test_default_memory_has_no_owner_details(self):
        mem = advisor._default_memory()
        joined = " ".join(str(x) for x in mem["core_profile"])
        self.assertNotIn("deployed on Render", joined)
        self.assertNotIn("Phoenix", joined)
        self.assertNotIn("America/", joined)
        self.assertNotIn("/tlbot", joined)


class OwnerLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = _store(self.tmp.name)
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        os.environ.pop("ALLOWED_USER_IDS", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_fresh_bot_first_user_claims_and_others_are_blocked(self):
        bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
        self.assertTrue(bot._access_allowed(_update(501)))
        self.assertEqual(self.store.get_bot_owner(), 501)
        self.assertFalse(bot._access_allowed(_update(502)))
        self.assertTrue(bot._access_allowed(_update(501)))

    def test_env_allowlist_blocks_everyone_else(self):
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "777"}):
            bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
            self.assertTrue(bot._access_allowed(_update(777)))
            self.assertFalse(bot._access_allowed(_update(778)))

    def test_legacy_user_keeps_access_and_skips_onboarding(self):
        self.store.save_user_config(888, UserConfig())
        bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
        self.assertTrue(self.store.is_onboarded(888))
        self.assertTrue(bot._access_allowed(_update(888)))
        self.assertFalse(bot._needs_onboarding(888))
        self.assertFalse(bot._access_allowed(_update(999)))
        self.assertTrue(bot._needs_onboarding(999))

    def test_fresh_user_needs_onboarding_until_accept(self):
        bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
        self.assertTrue(bot._needs_onboarding(42))
        self.store.mark_onboarded(42)
        self.assertFalse(bot._needs_onboarding(42))


class FirstStartFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        os.environ.pop("ALLOWED_USER_IDS", None)
        self.store = _store(self.tmp.name)
        self.bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
        self.uid = 42

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_start_shows_disclosure_not_menu_for_new_user(self):
        msg = SimpleNamespace(reply_text=AsyncMock())
        upd = _update(self.uid, message=msg)
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), args=[])
        asyncio.run(self.bot._start(upd, ctx))
        text = msg.reply_text.await_args.args[0]
        self.assertIn("USE AT YOUR OWN RISK", text)
        self.assertNotIn("Trading Bot ready", text)
        self.assertEqual(self.store.list_user_configs(), [])

    def test_run_is_locked_until_accept(self):
        manager = MagicMock()
        manager.start = AsyncMock()
        self.bot._manager = manager
        msg = SimpleNamespace(reply_text=AsyncMock())
        upd = _update(self.uid, message=msg)
        asyncio.run(self.bot._do_run(upd, self.uid))
        manager.start.assert_not_awaited()
        text = msg.reply_text.await_args.args[0]
        self.assertIn("USE AT YOUR OWN RISK", text)

    def test_accept_callback_saves_flag_and_sends_guide(self):
        self.assertTrue(self.bot._access_allowed(_update(self.uid)))
        query = SimpleNamespace(
            data="onboard:accept",
            message=SimpleNamespace(chat_id=self.uid, message_id=10, chat=SimpleNamespace(type="private")),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        upd = _update(self.uid, callback_query=query)
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), user_data={}, args=[])
        asyncio.run(self.bot._menu_callback(upd, ctx))
        self.assertTrue(self.store.is_onboarded(self.uid))
        self.assertGreaterEqual(ctx.bot.send_message.await_count, len(onboarding.guide_parts()) + 1)
        query.answer.assert_awaited()

    def test_existing_user_start_still_shows_ready_and_menu(self):
        self.store.mark_onboarded(self.uid)
        self.store.save_user_config(self.uid, UserConfig())
        self.bot._show_main_menu = AsyncMock()
        msg = SimpleNamespace(reply_text=AsyncMock())
        upd = _update(self.uid, message=msg)
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), args=[])
        asyncio.run(self.bot._start(upd, ctx))
        texts = [c.args[0] for c in msg.reply_text.await_args_list]
        self.assertIn("Trading Bot ready", texts[0])
        self.assertNotIn("USE AT YOUR OWN RISK", "\n".join(texts))
        self.bot._show_main_menu.assert_awaited_once()


class RepoDefaultTest(unittest.TestCase):
    def test_get_github_requires_own_repo(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "x"}, clear=False):
            os.environ.pop("GITHUB_REPO", None)
            with self.assertRaises(Exception) as ctx:
                _REAL_GET_GITHUB()
            self.assertIn("GITHUB_REPO", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

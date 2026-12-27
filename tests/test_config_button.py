"""Config button and /showconfig render without errors."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from cryptography.fernet import Fernet

from bot.brain import Brain
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import TelegramTradingBot


class ConfigButtonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserConfigStore(
            str(Path(self.tmp.name) / "bot.db"),
            CredentialCipher(Fernet.generate_key().decode()),
        )
        self.bot = TelegramTradingBot("123:ABC", self.store, MagicMock())
        self.cfg = self.bot._get_or_create_config(42)

    def tearDown(self):
        self.tmp.cleanup()

    def test_config_text_renders(self):
        allout = Brain.for_store(self.store).settings(42)["allout"]
        txt = self.bot._config_text(self.cfg, detailed=True, allout=allout)
        self.assertIn("CONFIGURATION", txt)
        self.assertIn("Trailing stop", txt)

    def test_menu_config_callback_edits_message(self):
        sent: dict = {}

        class Q:
            data = "menu:config"
            message = MagicMock()
            message.chat_id = 1
            message.message_id = 2
            message.chat.type = "private"

            async def answer(self):
                pass

            async def edit_message_text(self, text, **kw):
                sent["text"] = text
                sent["kw"] = kw

        class U:
            callback_query = Q()
            effective_user = MagicMock()
            effective_user.id = 42
            effective_chat = MagicMock()
            effective_chat.id = 1
            message = None

        asyncio.run(self.bot._menu_callback(U(), MagicMock()))
        self.assertIn("CONFIGURATION", sent["text"])
        self.assertIsNotNone(sent["kw"].get("reply_markup"))


if __name__ == "__main__":
    unittest.main()

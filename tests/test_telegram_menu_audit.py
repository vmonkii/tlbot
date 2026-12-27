"""Every Telegram menu button routes, command menu is published, and slow paths stay fast."""
from __future__ import annotations

import asyncio
import re
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from telegram import BotCommand, InlineKeyboardMarkup

from bot import mainframe, telegram_app, youpick
from bot.engine import StatusSnapshot
from bot.instruments import CATEGORIES
from bot.models import UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import TelegramTradingBot

CALM = {"level": "calm", "headlines": []}
UID = 111


class _Query:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = types.SimpleNamespace(
            chat_id=1, message_id=2, chat=types.SimpleNamespace(type="private"))
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _Update:
    def __init__(self, data: str) -> None:
        self.callback_query = _Query(data)
        self.effective_user = types.SimpleNamespace(id=UID)
        self.effective_chat = types.SimpleNamespace(id=1)
        self.message = None
        self.effective_message = None


class _Ctx:
    def __init__(self) -> None:
        self.user_data: dict = {}
        self.args: list[str] = []
        self.bot = types.SimpleNamespace(send_message=AsyncMock())


class TelegramMenuAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserConfigStore(
            str(Path(self.tmp.name) / "bot.db"),
            CredentialCipher(Fernet.generate_key().decode()),
        )
        self.manager = MagicMock()
        self.manager.status = MagicMock(return_value=StatusSnapshot(running=False))
        self.manager.start = AsyncMock(return_value="paper_started")
        self.manager.stop = AsyncMock(return_value="stopped")
        self.manager.apply_settings_change = AsyncMock(
            side_effect=lambda _uid, change: (change(), ""))
        self.bot = TelegramTradingBot("123:ABC", self.store, self.manager)
        self.bot._send_menu_message = AsyncMock()
        self.bot._fetch_accounts = MagicMock(return_value=[])
        self.bot._selected_trade_locker_report = AsyncMock(return_value=None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _callbacks(kb: InlineKeyboardMarkup, out: list[str]) -> None:
        for row in kb.inline_keyboard:
            for button in row:
                if button.callback_data and button.callback_data not in out:
                    out.append(button.callback_data)

    def _all_menu_callbacks(self) -> list[str]:
        datas: list[str] = []
        builders = (
            TelegramTradingBot._main_menu_markup,
            TelegramTradingBot._more_menu_markup,
            TelegramTradingBot._strategy_menu_markup,
            TelegramTradingBot._risk_menu_markup,
            TelegramTradingBot._presets_menu_markup,
            TelegramTradingBot._best_menu_markup,
            TelegramTradingBot._traders_menu_markup,
            TelegramTradingBot._library_menu_markup,
            TelegramTradingBot._rapid_menu_markup,
            TelegramTradingBot._setups_menu_markup,
            TelegramTradingBot._setups2_menu_markup,
            TelegramTradingBot._levels_menu_markup,
            TelegramTradingBot._dashboard_markup,
            TelegramTradingBot._add_account_markup,
            TelegramTradingBot._instruments_root_markup,
        )
        for builder in builders:
            self._callbacks(builder(), datas)
        for category in CATEGORIES:
            self._callbacks(TelegramTradingBot._instruments_category_markup(category), datas)
        for field in youpick.FIELDS:
            self._callbacks(TelegramTradingBot._youpick_question_markup(field, 5000.0), datas)
        with patch.object(telegram_app, "account_snapshot", return_value={}):
            _text, accounts_kb = asyncio.run(self.bot._accounts_menu_payload(UID))
        self._callbacks(accounts_kb, datas)
        return datas

    def test_every_menu_button_routes_without_error_or_fallthrough(self) -> None:
        datas = self._all_menu_callbacks()
        self.assertGreater(len(datas), 100)
        with patch.object(youpick, "world_risk", return_value=CALM), \
                patch.object(telegram_app, "account_snapshot", return_value={}):
            async def check_all() -> None:
                for data in datas:
                    if data.startswith(("nova:", "mf:")):
                        continue
                    update = _Update(data)
                    self.bot._show_main_menu = AsyncMock()
                    try:
                        await self.bot._menu_callback(update, _Ctx())
                    except Exception as exc:  # noqa: BLE001
                        self.fail(f"{data!r} raised {type(exc).__name__}: {exc}")
                    if data == "menu:main":
                        self.assertEqual(self.bot._show_main_menu.await_count, 1, data)
                    else:
                        self.assertEqual(
                            self.bot._show_main_menu.await_count, 0,
                            f"{data!r} fell through to the main menu (no handler)",
                        )
            asyncio.run(check_all())

        # The two buttons handled by feature modules still have real handlers.
        mainframe.register(self.bot._app)
        patterns = " ".join(
            str(getattr(handler, "pattern", ""))
            for handlers in self.bot._app.handlers.values()
            for handler in handlers
        )
        self.assertIn("nova:", patterns)
        self.assertIn("mf:web", patterns)

    def test_back_buttons_go_to_their_parent_menu(self) -> None:
        def back(kb: InlineKeyboardMarkup) -> str:
            row = kb.inline_keyboard[-1]
            self.assertEqual(len(row), 1)
            self.assertIn("Back", row[0].text)
            return row[0].callback_data

        self.assertEqual(back(TelegramTradingBot._strategy_menu_markup()), "menu:main")
        self.assertEqual(back(TelegramTradingBot._presets_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._traders_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._library_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._rapid_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._setups_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._levels_menu_markup()), "menu:strategy")
        self.assertEqual(back(TelegramTradingBot._setups2_menu_markup()), "menu:levels")

    def test_command_menu_lists_every_registered_handler(self) -> None:
        registered = self.bot._registered_commands()
        self.assertGreater(len(registered), 60)
        entries = TelegramTradingBot._command_menu_entries(registered)
        names = [name for name, _desc in entries]
        self.assertEqual(set(names), set(registered))
        self.assertEqual(len(names), len(set(names)))
        self.assertLessEqual(len(entries), 100)
        for name, desc in entries:
            self.assertRegex(name, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(desc) <= 256)

        fake_app = types.SimpleNamespace(
            bot=types.SimpleNamespace(set_my_commands=AsyncMock()))
        asyncio.run(self.bot._publish_command_menu(fake_app))
        sent = fake_app.bot.set_my_commands.await_args.args[0]
        self.assertTrue(all(isinstance(item, BotCommand) for item in sent))
        self.assertEqual({item.command for item in sent}, set(registered))

    def test_tradelocker_dashboard_uses_cached_snapshot_not_a_broker_call(self) -> None:
        cfg = UserConfig()
        cfg.broker = "tradelocker"
        cfg.credentials = {"email": "a@b.c", "password": "x", "server": "demo"}
        cfg.account_id = "A1"
        cfg.account_spec = "Demo 1"
        self.store.save_user_config(UID, cfg)
        snap = {
            "available": True, "account": "Demo 1", "fetched": time.time(),
            "balance": 1000.0, "equity": 1010.0, "free_margin": 900.0,
            "open_net_pnl": 10.0, "today_gross": 25.0, "today_fees": 2.0,
            "today_net": 23.0, "today_count": 3, "lots": 1.5, "unpriced": 0,
            "today_wins": 2, "today_losses": 1, "today_win_rate": 66.7,
        }
        self.bot._fetch_selected_account_balance = MagicMock(
            side_effect=AssertionError("dashboard must not block on a fresh balance read"))
        with patch.object(telegram_app, "account_snapshot", return_value=snap) as cached:
            text = asyncio.run(self.bot._dashboard_text(UID))
        self.assertIn("Today net P&amp;L: 23.00", text)
        self.assertIn("Today gross P&amp;L: 25.00", text)
        self.assertEqual(cached.call_args.kwargs.get("wait"), False)

    def test_account_list_cache_avoids_repeated_broker_logins(self) -> None:
        bot = object.__new__(TelegramTradingBot)
        bot._fetch_accounts = MagicMock(return_value=[{"id": "A1", "name": "Demo"}])
        first = bot._fetch_accounts_cached("tradelocker", {"email": "a", "server": "s"})
        first[0]["name"] = "Changed"
        second = bot._fetch_accounts_cached("tradelocker", {"email": "a", "server": "s"})
        self.assertEqual(bot._fetch_accounts.call_count, 1)
        self.assertEqual(second[0]["name"], "Demo")
        bot._fetch_accounts_cached("tradelocker", {"email": "other", "server": "s"})
        self.assertEqual(bot._fetch_accounts.call_count, 2)


if __name__ == "__main__":
    unittest.main()

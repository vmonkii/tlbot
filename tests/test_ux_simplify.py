"""Simplified menu and unified AllOut / You pick survey flow."""
from __future__ import annotations

import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import ANY, AsyncMock, patch

from bot import youpick
from bot.brain import Brain
from bot.models import UserConfig
from bot.telegram_app import TelegramTradingBot

CALM = {"level": "calm", "headlines": []}
UID = 111


class _Store:
    def __init__(self) -> None:
        self.cfg = UserConfig()

    def get_user_config(self, _uid):
        return self.cfg

    def save_user_config(self, _uid, cfg):
        self.cfg = cfg


class _Manager:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.running = False

    async def apply_settings_change(self, _uid, change):
        self.events.append("off")
        try:
            res = change()
            if hasattr(res, "__await__"):
                res = await res
        finally:
            self.events.append("on")
        return res, ""

    def status(self, _uid):
        return types.SimpleNamespace(running=self.running, equity=None, account_balance=None)


class _Query:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = types.SimpleNamespace(chat_id=1, message_id=2, chat=types.SimpleNamespace(type="private"))
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _Update:
    def __init__(self, data: str | None = None) -> None:
        self.callback_query = _Query(data) if data is not None else None
        self.effective_user = types.SimpleNamespace(id=UID)
        self.effective_chat = types.SimpleNamespace(id=1)
        self.message = None


class _Ctx:
    def __init__(self) -> None:
        self.user_data: dict = {}


class UxSimplifyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = Brain(Path(self.tmp.name) / "brain.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _bot(self) -> TelegramTradingBot:
        bot = object.__new__(TelegramTradingBot)
        bot._store = _Store()
        bot._store._db_path = str(Path(self.tmp.name) / "bot.db")
        bot._manager = _Manager()
        bot._live_dashboards = {}
        bot._live_pending = {}
        return bot

    def _cb(self, bot, ctx, data):
        upd = _Update(data)
        asyncio.run(TelegramTradingBot._menu_callback(bot, upd, ctx))
        return upd.callback_query

    def test_main_menu_is_simple_and_allout_opens_the_survey(self):
        kb = TelegramTradingBot._main_menu_markup()
        datas = {b.callback_data for row in kb.inline_keyboard for b in row}
        for needed in ("menu:run", "menu:stop", "menu:dashboard", "menu:status",
                       "youpick:start", "menu:copy", "menu:accounts", "menu:strategy",
                       "menu:instruments", "menu:more", "nova:home", "mf:web"):
            self.assertIn(needed, datas)
        self.assertLessEqual(len(kb.inline_keyboard), 6)
        allout = [b for row in kb.inline_keyboard for b in row if b.callback_data == "youpick:start"]
        self.assertEqual(len(allout), 1)
        self.assertIn("AllOut", allout[0].text)
        labels = {b.callback_data: b.text for row in kb.inline_keyboard for b in row}
        self.assertEqual(labels["nova:home"], "🟣 Nova — AI, ideas & review")
        self.assertEqual(labels["mf:web"], "🌐 Mainframe")
        # Manual one-setup / one-market controls stay on Strategy & Risk.
        strategy = {b.callback_data for row in TelegramTradingBot._strategy_menu_markup().inline_keyboard for b in row}
        self.assertIn("menu:traders", strategy)
        self.assertIn("menu:library", strategy)
        self.assertIn("youpick:start", strategy)

    def test_allout_buttons_start_the_same_five_question_survey(self):
        bot = self._bot()
        for data in ("allout:start", "allout:all", "allout:menu"):
            ctx = _Ctx()
            q = self._cb(bot, ctx, data)
            text = q.edit_message_text.await_args.args[0]
            self.assertIn("setup survey (1/5)", text)
            self.assertIn("How do you want me to trade", text)
            self.assertIn("AllOut", text)

    def test_allout_advanced_keeps_manual_controls(self):
        bot = self._bot()
        bot._allout_apply = AsyncMock()
        self._cb(bot, _Ctx(), "allout:execpaper")
        bot._allout_apply.assert_awaited_with(ANY, ["execpaper"])
        bot._allout_apply.reset_mock()
        self._cb(bot, _Ctx(), "allout:advanced")
        bot._allout_apply.assert_awaited_with(ANY, [])
        bot._allout_apply.reset_mock()
        self._cb(bot, _Ctx(), "allout:all")
        bot._allout_apply.assert_not_awaited()

    def test_allout_survey_applies_plan_and_tells_user_to_press_run(self):
        bot = self._bot()
        ctx = _Ctx()
        self._cb(bot, ctx, "allout:start")
        with patch.object(youpick, "world_risk", return_value=CALM):
            for data in ("youpick:ans:style:balanced", "youpick:ans:goal_pct:10",
                         "youpick:ans:max_loss_pct:10", "youpick:ans:trades_per_day:5",
                         "youpick:ans:balance:5000"):
                q = self._cb(bot, ctx, data)
        final = q.edit_message_text.await_args.args[0]
        kb = q.edit_message_text.await_args.kwargs["reply_markup"]
        datas = {b.callback_data for row in kb.inline_keyboard for b in row}
        self.assertIn("You pick — best equity curve", final)
        self.assertIn("Press Run", final)
        self.assertIn("menu:run", datas)
        s = self.brain.settings(UID)
        self.assertTrue(s["allout"]["on"])
        self.assertTrue(s["allout"]["setups"])
        self.assertTrue(s["allout"]["symbols"])
        self.assertLessEqual(len(s["allout"]["symbols"]), 10)
        self.assertEqual(s["allout"]["timeframes"], s["youpick"]["plan"]["timeframes"])
        self.assertEqual(bot._manager.events, ["off", "on"])


if __name__ == "__main__":
    unittest.main()

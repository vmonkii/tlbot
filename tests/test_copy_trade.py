"""Copy trading across brokers: order mirroring, sizing, symbol maps, /copy UI."""
from __future__ import annotations

import asyncio
import os
import tempfile
import time
import types
import unittest
from pathlib import Path

# Keep test runs away from the live copy state file and the software-stop thread.
os.environ.setdefault("COPY_STATE_FILE", str(Path(tempfile.gettempdir()) / "tlbot_copy_test_state.json"))
os.environ.setdefault("COPY_SOFTWARE_STOP", "0")
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from bot import copy_trade
from bot.instruments import route_symbol_for_broker
from bot.models import UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import TelegramTradingBot


class FakeBroker:
    """Small broker double that records every call."""

    def __init__(self, *, price=20000.0, equity=100000.0,
                 value_per_point=1.0, risk_qty=None, place_result=None):
        self.price = price
        self.equity = equity
        self.value_per_point = value_per_point
        self.risk_qty = risk_qty
        self.place_result = place_result if place_result is not None else {"ok": True}
        self.calls = []
        self.risk_calls = []
        self.position = None
        self.closed = False

    def list_accounts(self):
        return [{"id": "P1", "name": "Primary", "accountBalance": self.equity,
                 "availableMargin": self.equity}]

    def get_account_balance(self, *, account_id=None, account_spec=None):
        return self.equity

    def contract_spec(self, symbol, price=0.0):
        return {"value_per_point": self.value_per_point, "step": 0.01, "min": 0.01, "max": 0.0}

    def get_last_price(self, symbol):
        return self.price

    def quantity_for_risk(self, symbol, entry_price, stop_price, risk_amount,
                          fallback_quantity, **kwargs):
        self.risk_calls.append({"symbol": symbol, "entry": entry_price, "stop": stop_price,
                                "risk": risk_amount, "kwargs": kwargs})
        return self.risk_qty if self.risk_qty is not None else 1.0

    def get_open_position(self, *, account_id=None, symbol=None):
        return self.position

    def place_market_order(self, **kwargs):
        self.calls.append(("place", dict(kwargs)))
        return self.place_result

    def close_symbol_position(self, **kwargs):
        self.calls.append(("close", dict(kwargs)))
        return {"closed": True}

    def modify_position_stop_loss(self, **kwargs):
        self.calls.append(("stop", dict(kwargs)))
        return {"modified": True}

    def close_partial_position(self, **kwargs):
        self.calls.append(("partial", dict(kwargs)))
        return {"status": "partial"}

    def close(self):
        self.closed = True


def _config(**over) -> UserConfig:
    cfg = UserConfig(
        broker="tradelocker",
        credentials={"email": "a@b.c", "password": "pw", "server": "srv",
                     "environment": "demo", "selected_environment": "demo"},
        account_id="P1", account_spec="Primary",
        copy_logins=[{
            "id": "L1", "broker": "tradovate",
            "credentials": {"name": "u", "password": "p", "app_id": "1", "cid": "2",
                            "sec": "3", "environment": "demo"},
            "accounts": [{"id": "F1", "name": "Follower", "environment": "demo"},
                         {"id": "F2", "name": "Second", "environment": "demo"}],
        }],
    )
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def _acc(account_id="F1", broker="tradovate", env="demo", enabled=True, scale=1.0, login_id="L1"):
    return {"login_id": login_id, "broker": broker, "account_id": account_id,
            "account_spec": "Follower", "environment": env, "enabled": enabled, "scale": scale}


class TestConfigRoundTrip(unittest.TestCase):
    def test_copy_fields_survive_save_and_load(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            store = UserConfigStore(str(Path(tmp.name) / "bot.db"),
                                    CredentialCipher(Fernet.generate_key().decode()))
            cfg = _config(copy_accounts=[_acc()])
            store.save_user_config(7, cfg)
            loaded = store.get_user_config(7)
            self.assertEqual(loaded.copy_logins[0]["id"], "L1")
            self.assertEqual(loaded.copy_accounts[0]["account_id"], "F1")
            self.assertEqual(loaded.copy_accounts[0]["scale"], 1.0)
        finally:
            tmp.cleanup()


class TestCopyOrders(unittest.TestCase):
    def setUp(self):
        copy_trade.reset_results()

    def tearDown(self):
        copy_trade.reset_results()

    def _wrap(self, primary, cfg):
        return copy_trade.wrap_client(primary, user_id=1, config_getter=lambda: cfg,
                                      primary_broker="tradelocker")

    def test_open_copies_symbol_size_and_stop_to_other_broker(self):
        primary = FakeBroker(price=20000.0, equity=100000.0, value_per_point=1.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=2.0)
        cfg = _config(copy_accounts=[_acc(account_id="F1")])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            client = self._wrap(primary, cfg)
            client.place_market_order(account_id="P1", account_spec="Primary", symbol="US100",
                                      side="buy", quantity=1.0, stop_loss_price=19900.0,
                                      take_profit_price=20300.0)
        # Primary fired first with its own order.
        self.assertEqual(primary.calls[0][0], "place")
        self.assertEqual(primary.calls[0][1]["symbol"], "US100")
        # Primary risk = 100 pts * $1/pt * 1 lot = $100 on $100k = 0.1% risk.
        # Follower equity $50k -> $50 risk; symbol mapped to the Tradovate contract.
        expected_symbol, _cat = route_symbol_for_broker("US100", "tradovate")
        self.assertEqual(len(follower.risk_calls), 1)
        rc = follower.risk_calls[0]
        self.assertEqual(rc["symbol"], expected_symbol)
        self.assertAlmostEqual(rc["risk"], 50.0, places=6)
        self.assertAlmostEqual(rc["stop"], 19900.0, places=6)
        action, order = follower.calls[0]
        self.assertEqual(action, "place")
        self.assertEqual(order["symbol"], expected_symbol)
        self.assertEqual(order["side"], "buy")
        self.assertEqual(order["quantity"], 2.0)
        self.assertEqual(order["account_id"], "F1")
        self.assertEqual(order["account_spec"], "Follower")
        self.assertAlmostEqual(order["stop_loss_price"], 19900.0, places=6)
        self.assertAlmostEqual(order["take_profit_price"], 20300.0, places=6)
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertTrue(st["ok"])
        self.assertIn("fired buy 2", st["detail"])

    def test_scale_multiplies_follower_risk(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
        cfg = _config(copy_accounts=[_acc(scale=0.5)])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="sell",
                quantity=2.0, stop_loss_price=20100.0)
        # Primary risk = 2 lots * 100 pts * $1 = $200 on $100k = 0.2%; follower $50k * 0.2% * 0.5 = $50.
        self.assertAlmostEqual(follower.risk_calls[0]["risk"], 50.0, places=6)
        self.assertEqual(follower.calls[0][1]["side"], "sell")
        self.assertGreater(follower.calls[0][1]["stop_loss_price"], 20000.0)

    def test_disabled_and_active_account_are_not_copied(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker()
        cfg = _config(copy_accounts=[
            _acc(account_id="F1", enabled=False),
            _acc(account_id="P1", broker="tradelocker", env="demo"),
        ])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)
        self.assertEqual(follower.calls, [])
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(copy_trade.last_events(1), [])

    def test_close_and_stop_are_copied_with_mapped_symbol(self):
        primary = FakeBroker(price=20000.0)
        follower = FakeBroker(price=20000.0)
        cfg = _config(copy_accounts=[_acc(account_id="F1")])
        expected_symbol, _cat = route_symbol_for_broker("US100", "tradovate")
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            client = self._wrap(primary, cfg)
            client.close_symbol_position(account_id="P1", symbol="US100")
            client.modify_position_stop_loss(account_id="P1", symbol="US100", side=1,
                                             new_stop_price=19950.0)
        self.assertEqual(primary.calls[0][0], "close")
        self.assertEqual(follower.calls[0][0], "close")
        self.assertEqual(follower.calls[0][1]["symbol"], expected_symbol)
        self.assertEqual(follower.calls[0][1]["account_id"], "F1")
        self.assertEqual(follower.calls[1][0], "stop")
        self.assertEqual(follower.calls[1][1]["symbol"], expected_symbol)
        self.assertEqual(follower.calls[1][1]["side"], 1)
        self.assertAlmostEqual(follower.calls[1][1]["new_stop_price"], 19950.0)

    def test_close_via_opposite_market_order_closes_follower_side(self):
        # Primary engine closes with an opposite market order when the broker has no close_symbol_position.
        primary = FakeBroker(price=20000.0)
        follower = FakeBroker(price=20000.0)
        follower.position = {"side": "buy", "qty": 2.0, "entry_price": 20000.0}
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="sell",
                quantity=1.0, stop_loss_price=20100.0)
        self.assertEqual(follower.calls[0][0], "close")
        self.assertEqual(follower.calls[0][1]["account_id"], "F1")
        expected_symbol, _cat = route_symbol_for_broker("US100", "tradovate")
        self.assertEqual(follower.calls[0][1]["symbol"], expected_symbol)

    def test_vest_skips_non_crypto_and_never_claims_dry_run(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        vest = FakeBroker(price=20000.0, equity=10000.0, risk_qty=0.01,
                          place_result={"mode": "dry"})
        cfg = _config(copy_accounts=[_acc(account_id="V1", broker="vest")])
        with patch.object(copy_trade, "create_broker_client", return_value=vest):
            client = self._wrap(primary, cfg)
            client.place_market_order(account_id="P1", account_spec="Primary", symbol="US100",
                                      side="buy", quantity=1.0, stop_loss_price=19900.0)
            st = copy_trade.account_status(1, cfg.copy_accounts[0])
            self.assertFalse(st["ok"])
            self.assertIn("crypto only", st["detail"])
            self.assertEqual(vest.calls, [])
        # Crypto market: Vest order returns dry -> must be reported as not fired.
        primary2 = FakeBroker(price=60000.0, equity=100000.0, value_per_point=1.0)
        cfg2 = _config(copy_accounts=[_acc(account_id="V1", broker="vest")])
        with patch.object(copy_trade, "create_broker_client", return_value=vest):
            client = self._wrap(primary2, cfg2)
            client.place_market_order(account_id="P1", account_spec="Primary", symbol="BTCUSDT",
                                      side="buy", quantity=0.01, stop_loss_price=59000.0)
            st = copy_trade.account_status(1, cfg2.copy_accounts[0])
            self.assertFalse(st["ok"])
            self.assertIn("did not fire", st["detail"])
        # Live Vest order is recorded as fired.
        vest.place_result = {"mode": "live"}
        vest.calls.clear()
        with patch.object(copy_trade, "create_broker_client", return_value=vest):
            cfg3 = _config(copy_accounts=[_acc(account_id="V1", broker="vest")])
            self._wrap(primary2, cfg3).place_market_order(
                account_id="P1", account_spec="Primary", symbol="BTCUSDT", side="buy",
                quantity=0.01, stop_loss_price=59000.0)
            st = copy_trade.account_status(1, cfg3.copy_accounts[0])
            self.assertTrue(st["ok"])
            self.assertEqual(vest.calls[0][0], "place")

    def test_zero_follower_size_is_skipped_not_fired(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=0.0)
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)
        self.assertEqual(follower.calls, [])
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("minimum size", st["detail"])

    def test_close_closes_followers(self):
        primary = FakeBroker()
        follower = FakeBroker()
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            client = self._wrap(primary, cfg)
            client.place_market_order(account_id="P1", account_spec="Primary", symbol="US100",
                                      side="buy", quantity=1.0, stop_loss_price=19900.0)
            client.close()
        self.assertTrue(primary.closed)
        self.assertTrue(follower.closed)
        copy_trade.reset_results()

    def test_switched_off_account_still_gets_close_and_stop_updates(self):
        # OFF stops NEW copies only. An open copy must still be closed or re-stopped.
        primary = FakeBroker(price=20000.0)
        follower = FakeBroker(price=20000.0)
        cfg = _config(copy_accounts=[_acc(account_id="F1", enabled=False)])
        expected_symbol, _cat = route_symbol_for_broker("US100", "tradovate")
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            client = self._wrap(primary, cfg)
            client.place_market_order(account_id="P1", account_spec="Primary", symbol="US100",
                                      side="buy", quantity=1.0, stop_loss_price=19900.0)
            self.assertEqual(follower.calls, [])      # no new copy while OFF
            client.modify_position_stop_loss(account_id="P1", symbol="US100", side=1,
                                             new_stop_price=19950.0)
            client.close_symbol_position(account_id="P1", symbol="US100")
        actions = [c[0] for c in follower.calls]
        self.assertEqual(actions, ["stop", "close"])
        self.assertEqual(follower.calls[0][1]["symbol"], expected_symbol)
        self.assertEqual(follower.calls[1][1]["symbol"], expected_symbol)

    def test_stop_price_is_converted_to_follower_price_scale(self):
        # Primary trades near 20000, copy trades near 10000. A 50-point stop
        # below entry is 0.25%; on the copy that is 25 points.
        primary = FakeBroker(price=20000.0)
        follower = FakeBroker(price=10000.0)
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).modify_position_stop_loss(
                account_id="P1", symbol="US100", side=1, new_stop_price=19950.0)
        self.assertEqual(follower.calls[0][0], "stop")
        self.assertAlmostEqual(follower.calls[0][1]["new_stop_price"], 9975.0, places=6)
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertTrue(st["ok"])

    def test_stop_update_on_broker_without_stop_support_is_reported(self):
        class NoStop(FakeBroker):
            pass

        primary = FakeBroker(price=20000.0)
        follower = NoStop(price=20000.0)
        follower.modify_position_stop_loss = None      # e.g. NinjaTrader / Tradovate client
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).modify_position_stop_loss(
                account_id="P1", symbol="US100", side=1, new_stop_price=19950.0)
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("has no stop order to move", st["detail"])
        self.assertIn("software stop now tracks", st["detail"])

    def test_partial_exit_closes_same_fraction_of_follower(self):
        primary = FakeBroker(price=20000.0)
        primary.position = {"side": "buy", "qty": 4.0}
        follower = FakeBroker(price=20000.0)
        follower.position = {"side": "buy", "qty": 2.0}
        cfg = _config(copy_accounts=[_acc()], broker="crypto_paper")
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            client = self._wrap(primary, cfg)
            client.close_partial_position(account_id="P1", symbol="US100", quantity=2.0)
        # Half the main position was closed -> half of the copy (1.0) is closed.
        partials = [c for c in follower.calls if c[0] == "partial"]
        self.assertEqual(len(partials), 1)
        self.assertAlmostEqual(partials[0][1]["quantity"], 1.0, places=6)
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertTrue(st["ok"])
        self.assertIn("50%", st["detail"])

    def test_partial_exit_when_broker_cannot_split_is_reported(self):
        class WholeOnly(FakeBroker):
            def close_symbol_position(self, *, account_id=None, symbol=None):
                self.calls.append(("close", {"account_id": account_id, "symbol": symbol}))
                return {"closed": True}

            close_partial_position = None

        primary = FakeBroker(price=20000.0)
        primary.position = {"side": "buy", "qty": 4.0}
        follower = WholeOnly(price=20000.0)
        follower.position = {"side": "buy", "qty": 2.0}
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).close_partial_position(
                account_id="P1", symbol="US100", quantity=2.0)
        self.assertEqual(follower.calls, [])
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("cannot close part", st["detail"])

    def test_close_retries_once_after_a_broker_error(self):
        class FlakyClose(FakeBroker):
            def __init__(self):
                super().__init__()
                self.fails = 1

            def close_symbol_position(self, **kwargs):
                self.calls.append(("close", dict(kwargs)))
                if self.fails:
                    self.fails -= 1
                    raise RuntimeError("temporary broker error")
                return {"closed": True}

        primary = FakeBroker()
        follower = FlakyClose()
        cfg = _config(copy_accounts=[_acc()])
        with patch.object(copy_trade, "create_broker_client", return_value=follower), \
                patch.object(copy_trade.time, "sleep", lambda *_: None):
            self._wrap(primary, cfg).close_symbol_position(account_id="P1", symbol="US100")
        self.assertEqual([c[0] for c in follower.calls], ["close", "close"])
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertTrue(st["ok"])

    def test_slow_follower_times_out_without_blocking_the_main_order(self):
        class Slow(FakeBroker):
            def place_market_order(self, **kwargs):
                time.sleep(0.6)
                return super().place_market_order(**kwargs)

        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = Slow(price=20000.0, equity=50000.0, risk_qty=1.0)
        cfg = _config(copy_accounts=[_acc()])
        started = time.time()
        with patch.object(copy_trade, "create_broker_client", return_value=follower), \
                patch.object(copy_trade, "_copy_timeout", lambda: 0.15):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)
            elapsed = time.time() - started
            st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertLess(elapsed, 0.5)
        self.assertFalse(st["ok"])
        self.assertIn("timed out", st["detail"])

    def test_main_menu_is_compact_and_keeps_core_buttons(self):
        kb = TelegramTradingBot._main_menu_markup()
        datas = {b.callback_data for row in kb.inline_keyboard for b in row}
        for needed in ("menu:run", "menu:stop", "menu:dashboard", "menu:status",
                       "youpick:start", "menu:copy", "menu:accounts", "menu:strategy",
                       "menu:instruments", "menu:more", "nova:home", "mf:web"):
            self.assertIn(needed, datas)
        # Old clutter lives in the More menu now.
        for moved in ("menu:setups", "menu:best", "menu:rapid", "menu:presets", "menu:config", "menu:help"):
            self.assertNotIn(moved, datas)
            more_datas = {b.callback_data for row in TelegramTradingBot._more_menu_markup().inline_keyboard for b in row}
            self.assertIn(moved, more_datas)
        self.assertLessEqual(len(kb.inline_keyboard), 8)


class _Query:
    def __init__(self, data):
        self.data = data
        self.message = types.SimpleNamespace(chat_id=111, message_id=1)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _Msg:
    def __init__(self):
        self.reply_text = AsyncMock()


class _Update:
    def __init__(self, data=None):
        self.effective_user = types.SimpleNamespace(id=111)
        self.message = _Msg()
        self.callback_query = _Query(data) if data else None


class _Ctx:
    def __init__(self, args=None):
        self.args = list(args or [])
        self.user_data = {}


class TestCopyTelegram(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserConfigStore(str(Path(self.tmp.name) / "bot.db"),
                                     CredentialCipher(Fernet.generate_key().decode()))
        self.bot = object.__new__(TelegramTradingBot)
        self.bot._store = self.store
        self.store.save_user_config(111, _config())

    def tearDown(self):
        self.tmp.cleanup()
        copy_trade.reset_results()

    def test_copy_menu_lists_accounts_and_never_shows_secrets(self):
        cfg = self.store.get_user_config(111)
        cfg.copy_accounts = [_acc()]
        self.store.save_user_config(111, cfg)
        text, kb = self.bot._copy_menu_payload(111, cfg)
        self.assertIn("Active account: tradelocker P1 (demo)", text)
        self.assertIn("1. ✅ ON tradovate demo F1 (Follower)", text)
        self.assertIn("L1 tradovate", text)
        self.assertNotIn("pw", text)
        self.assertNotIn("password", text.lower())
        self.assertIsNotNone(kb)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "copy:toggle:0")

    def test_pick_callback_toggles_copy_account_and_rejects_primary(self):
        upd = _Update("copy:pick:L1:demo:F1")
        asyncio.run(TelegramTradingBot._copy_callback(self.bot, upd, _Ctx(), "copy:pick:L1:demo:F1"))
        cfg = self.store.get_user_config(111)
        self.assertEqual(len(cfg.copy_accounts), 1)
        self.assertEqual(cfg.copy_accounts[0]["account_id"], "F1")
        self.assertTrue(cfg.copy_accounts[0]["enabled"])
        sent = upd.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertIn("Copy ON", sent)
        self.assertIn("1. ✅ ON tradovate demo F1", sent)
        # Tapping the same account again turns it off.
        upd2 = _Update("copy:pick:L1:demo:F1")
        asyncio.run(TelegramTradingBot._copy_callback(self.bot, upd2, _Ctx(), "copy:pick:L1:demo:F1"))
        self.assertEqual(self.store.get_user_config(111).copy_accounts, [])
        # Toggling the active primary account is refused.
        cfg = self.store.get_user_config(111)
        cfg.copy_logins.append({"id": "L2", "broker": "tradelocker", "credentials": cfg.credentials,
                                "accounts": [{"id": "P1", "name": "Primary", "environment": "demo"}]})
        self.store.save_user_config(111, cfg)
        upd3 = _Update("copy:pick:L2:demo:P1")
        asyncio.run(TelegramTradingBot._copy_callback(self.bot, upd3, _Ctx(), "copy:pick:L2:demo:P1"))
        self.assertEqual(self.store.get_user_config(111).copy_accounts, [])
        self.assertIn("active account", upd3.callback_query.edit_message_text.await_args_list[-1].args[0])

    def test_copy_command_off_on_del_and_scale(self):
        cfg = self.store.get_user_config(111)
        cfg.copy_accounts = [_acc()]
        self.store.save_user_config(111, cfg)
        upd = _Update()
        asyncio.run(TelegramTradingBot._copy_command(self.bot, upd, _Ctx(["off", "1"])))
        self.assertFalse(self.store.get_user_config(111).copy_accounts[0]["enabled"])
        asyncio.run(TelegramTradingBot._copy_command(self.bot, upd, _Ctx(["scale", "1", "0.5"])))
        self.assertEqual(self.store.get_user_config(111).copy_accounts[0]["scale"], 0.5)
        asyncio.run(TelegramTradingBot._copy_command(self.bot, upd, _Ctx(["on", "1"])))
        self.assertTrue(self.store.get_user_config(111).copy_accounts[0]["enabled"])
        asyncio.run(TelegramTradingBot._copy_command(self.bot, upd, _Ctx(["del", "1"])))
        self.assertEqual(self.store.get_user_config(111).copy_accounts, [])

    def test_copy_add_saves_login_and_lists_accounts(self):
        upd = _Update()
        accounts = [{"id": "2284270", "name": "Prop 50k", "accountBalance": 50000.0},
                    {"id": "2284271", "name": "Prop 100k", "accountBalance": 100000.0}]
        with patch.object(self.bot, "_fetch_accounts", return_value=accounts):
            asyncio.run(TelegramTradingBot._copy_command(
                self.bot, upd, _Ctx(["add", "tradelocker", "me@x.com", "secret", "srv", "demo"])))
        cfg = self.store.get_user_config(111)
        login = [l for l in cfg.copy_logins if l["broker"] == "tradelocker"][0]
        self.assertEqual(login["id"], "L2")
        self.assertEqual(len(login["accounts"]), 2)
        text = upd.message.reply_text.await_args_list[-1].args[0]
        self.assertIn("Login L2 saved (tradelocker)", text)
        self.assertIn("id=2284270", text)
        self.assertNotIn("secret", text)
        markup = upd.message.reply_text.await_args_list[-1].kwargs["reply_markup"]
        datas = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("copy:pick:L2:demo:2284270", datas)

    def test_copy_parse_creds_formats(self):
        creds, err = TelegramTradingBot._copy_parse_creds(
            "tradovate", ["user", "pass", "app", "cid", "sec", "demo"])
        self.assertEqual(err, "")
        self.assertEqual(creds["environment"], "demo")
        self.assertEqual(creds["name"], "user")
        creds, err = TelegramTradingBot._copy_parse_creds("vest", ["a@b.c", "pw"])
        self.assertEqual(creds["mode"], "auto")
        creds, err = TelegramTradingBot._copy_parse_creds("tradelocker", ["a@b.c"])
        self.assertIsNone(creds)
        self.assertIn("Usage", err)
        creds, err = TelegramTradingBot._copy_parse_creds("crypto_paper", [])
        self.assertIsNone(creds)
        self.assertIn("real broker", err)


class TestCopyRepairAndLimits(unittest.TestCase):
    def setUp(self):
        copy_trade.reset_results()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "COPY_STATE_FILE": str(Path(self.tmp.name) / "copy_state.json"),
            "COPY_SOFTWARE_STOP": "0",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
        copy_trade.reset_results()

    def _wrap(self, primary, cfg):
        return copy_trade.wrap_client(primary, user_id=1, config_getter=lambda: cfg,
                                      primary_broker="tradelocker")

    def _open_one(self, primary, follower, cfg):
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)

    def test_reconcile_closes_leftover_copy_when_main_is_flat(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
        cfg = _config(copy_accounts=[_acc()])
        self._open_one(primary, follower, cfg)
        self.assertEqual(len(copy_trade._open_records(1)), 1)
        # Main is now flat (closed while the bot was off), copy still open.
        primary.position = None
        follower.position = {"side": "buy", "qty": 1.0}
        follower.calls.clear()
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).reconcile_open_copies()
        closes = [c for c in follower.calls if c[0] == "close"]
        self.assertEqual(len(closes), 1)
        expected_symbol, _cat = route_symbol_for_broker("US100", "tradovate")
        self.assertEqual(closes[0][1]["symbol"], expected_symbol)
        self.assertEqual(copy_trade._open_records(1), [])
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertTrue(st["ok"])
        self.assertEqual(st["action"], "reconcile")
        self.assertIn("main trade is flat", st["detail"])

    def test_reconcile_warns_when_copy_is_missing_but_main_is_open(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
        cfg = _config(copy_accounts=[_acc()])
        self._open_one(primary, follower, cfg)
        primary.position = {"side": "buy", "qty": 1.0}
        follower.position = None
        follower.calls.clear()
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).reconcile_open_copies()
        self.assertEqual([c for c in follower.calls if c[0] in ("place", "close")], [])
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("was not found", st["detail"])
        self.assertEqual(copy_trade._open_records(1), [])

    def test_reconcile_never_treats_unknown_position_state_as_flat(self):
        class NoPositions(FakeBroker):
            def get_open_position(self, *, account_id=None, symbol=None):
                raise RuntimeError("position endpoint down")

        primary = NoPositions(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
        follower.position = {"side": "buy", "qty": 1.0}
        cfg = _config(copy_accounts=[_acc()])
        self._open_one(primary, follower, cfg)
        follower.calls.clear()
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            self._wrap(primary, cfg).reconcile_open_copies()
        self.assertEqual(follower.calls, [])
        self.assertEqual(len(copy_trade._open_records(1)), 1)

    def test_saved_status_and_open_copies_survive_a_restart(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
        cfg = _config(copy_accounts=[_acc()])
        self._open_one(primary, follower, cfg)
        copy_trade.reload_state()
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertIsNotNone(st)
        self.assertTrue(st["ok"])
        self.assertIn("fired buy 1", st["detail"])
        self.assertEqual(len(copy_trade.last_events(1)), 1)
        self.assertEqual(len(copy_trade._open_records(1)), 1)

    def test_daily_loss_limit_blocks_new_copies_on_that_account_only(self):
        primary = FakeBroker(price=20000.0, equity=100000.0)
        follower = FakeBroker(price=20000.0, equity=1000.0, risk_qty=1.0)
        second = FakeBroker(price=20000.0, equity=1000.0, risk_qty=1.0)
        cfg = _config(
            copy_accounts=[_acc(account_id="F1", login_id="L1"), _acc(account_id="F2", login_id="L2")],
            copy_logins=[
                {"id": "L1", "broker": "tradovate", "credentials": {"name": "u1", "environment": "demo"},
                 "accounts": [{"id": "F1", "environment": "demo"}]},
                {"id": "L2", "broker": "tradovate", "credentials": {"name": "u2", "environment": "demo"},
                 "accounts": [{"id": "F2", "environment": "demo"}]},
            ],
        )
        cfg.strategy.daily_loss_mode = "usd"
        cfg.strategy.daily_loss_value = 100.0

        def factory(_broker, creds):
            return follower if creds.get("name") == "u1" else second

        with patch.object(copy_trade, "create_broker_client", side_effect=factory):
            # First trade: both accounts copy and record their day-start equity ($1000).
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)
            self.assertEqual(len([c for c in follower.calls if c[0] == "place"]), 1)
            # F1 loses $150 (below its $100 daily limit); F2 is still inside its limit.
            follower.equity = 850.0
            second.equity = 980.0
            self._wrap(primary, cfg).place_market_order(
                account_id="P1", account_spec="Primary", symbol="US100", side="buy",
                quantity=1.0, stop_loss_price=19900.0)
        self.assertEqual(len([c for c in follower.calls if c[0] == "place"]), 1)   # F1 blocked
        self.assertEqual(len([c for c in second.calls if c[0] == "place"]), 2)    # F2 still copies
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("daily loss limit hit", st["detail"])

    def test_software_stop_watches_copy_without_broker_stop_and_closes_it(self):
        with patch.dict(os.environ, {"COPY_SOFTWARE_STOP": "1", "COPY_WATCH_SECONDS": "0.2"}):
            primary = FakeBroker(price=20000.0, equity=100000.0)
            follower = FakeBroker(price=20000.0, equity=50000.0, risk_qty=1.0)
            follower.modify_position_stop_loss = None      # e.g. Vest live copy
            follower.place_result = {"ok": True, "mode": "live"}
            cfg = _config(copy_accounts=[_acc(account_id="V1", broker="vest")])
            with patch.object(copy_trade, "create_broker_client", return_value=follower):
                self._wrap(primary, cfg).place_market_order(
                    account_id="P1", account_spec="Primary", symbol="BTCUSDT", side="buy",
                    quantity=0.01, stop_loss_price=19900.0)
            monitors = copy_trade._MONITORS.get(1) or {}
            self.assertEqual(len(monitors), 1)
            entry = next(iter(monitors.values()))
            self.assertAlmostEqual(entry["stop"], 19900.0, places=6)
            # Price is above the stop: no close yet.
            follower.price = 19950.0
            follower.calls.clear()
            copy_trade._monitor_pass()
            self.assertEqual(follower.calls, [])
            # Price drops through the stop: the copy is closed.
            follower.price = 19850.0
            copy_trade._monitor_pass()
            closes = [c for c in follower.calls if c[0] == "close"]
            self.assertEqual(len(closes), 1)
            self.assertEqual(copy_trade._open_records(1), [])
            self.assertEqual(copy_trade._MONITORS.get(1), {})
            st = copy_trade.account_status(1, cfg.copy_accounts[0])
            self.assertIn("software stop hit", st["detail"])


class TestBrokerStopOrders(unittest.TestCase):
    def test_tradovate_places_moves_and_cancels_protective_stop(self):
        from bot import brokers

        class FakeTV:
            account_spec = "ACC1"

            def __init__(self):
                self.calls = []

            def get_cash_balance_snapshot(self, account_id):
                return {"availableMargin": 100000.0}

            def get_last_price(self, symbol):
                return 20000.0

            def place_market_order(self, **kw):
                self.calls.append(("market", kw))
                return {"orderId": 10}

            def place_stop_order(self, **kw):
                self.calls.append(("stop", kw))
                return {"orderId": 11}

            def modify_stop_order(self, **kw):
                self.calls.append(("modify", kw))
                return {"orderId": 11}

            def cancel_order(self, order_id):
                self.calls.append(("cancel", order_id))
                return {}

            def liquidate_position(self, **kw):
                self.calls.append(("liquidate", kw))
                return {"ok": True}

            def find_contract_id(self, symbol):
                return 501

            def list_positions(self):
                return [{"accountId": 7, "contractId": 501, "netPos": 1, "netPrice": 20000.0}]

            def close(self):
                pass

        fake = FakeTV()
        with patch.object(brokers, "TradovateClient", return_value=fake):
            client = brokers.TradovateBrokerClient(
                {"name": "u", "password": "p", "app_id": "a", "cid": "c", "sec": "s"})
            res = client.place_market_order(account_id="7", account_spec="ACC1", symbol="MNQ",
                                            side="buy", quantity=1.0, stop_loss_price=19950.0)
            self.assertEqual(res["orderId"], 10)
            stops = [c for c in fake.calls if c[0] == "stop"]
            self.assertEqual(len(stops), 1)
            self.assertEqual(stops[0][1]["action"], "Sell")
            self.assertEqual(stops[0][1]["quantity"], 1)
            self.assertAlmostEqual(stops[0][1]["stop_price"], 19950.0)
            mod = client.modify_position_stop_loss(account_id="7", symbol="MNQ", side=1,
                                                   new_stop_price=19975.0)
            self.assertTrue(mod["modified"])
            modifies = [c for c in fake.calls if c[0] == "modify"]
            self.assertEqual(len(modifies), 1)
            self.assertEqual(modifies[0][1]["order_id"], 11)
            self.assertAlmostEqual(modifies[0][1]["stop_price"], 19975.0)
            close = client.close_symbol_position(account_id="7", symbol="MNQ")
            self.assertTrue(close)
            kinds = [c[0] for c in fake.calls]
            self.assertIn("cancel", kinds)
            self.assertLess(kinds.index("cancel"), kinds.index("liquidate"))

    def test_ninjatrader_stop_change_and_tracked_close(self):
        from bot import brokers

        with tempfile.TemporaryDirectory() as tmp:
            ni = brokers.NinjaTraderOIFBrokerClient({"account_name": "SIM", "incoming_dir": tmp})
            ni.get_last_price = lambda symbol: 20000.0
            ni.place_market_order(account_id="SIM", account_spec="SIM", symbol="MNQ 06-26",
                                  side="buy", quantity=2.0, stop_loss_price=19950.0)
            texts = [p.read_text() for p in Path(tmp).iterdir()]
            self.assertTrue(any(t.startswith("PLACE;SIM;MNQ 06-26;BUY;2;MARKET;") for t in texts))
            self.assertTrue(any(";STOPMARKET;0;19950;DAY;;OIF_" in t for t in texts))
            pos = ni.get_open_position(account_id="SIM", symbol="MNQ 06-26")
            self.assertEqual(pos, {"qty": 2.0, "side": "buy"})
            mod = ni.modify_position_stop_loss(account_id="SIM", symbol="MNQ 06-26", side=1,
                                               new_stop_price=19975.0)
            self.assertTrue(mod["modified"])
            changes = [p.read_text() for p in Path(tmp).iterdir() if p.read_text().startswith("CHANGE;")]
            self.assertEqual(len(changes), 1)
            self.assertIn(";2;STOPMARKET;0;19975;DAY;;;", changes[0])
            close = ni.close_symbol_position(account_id="SIM", symbol="MNQ 06-26")
            self.assertTrue(close["closed"])
            self.assertEqual(close["qty"], 2)
            self.assertIsNone(ni.get_open_position(account_id="SIM", symbol="MNQ 06-26"))
            all_texts = "\n".join(p.read_text() for p in Path(tmp).iterdir())
            self.assertIn("CANCEL;", all_texts)
            self.assertIn(";SELL;2;MARKET;", all_texts)

    def test_tradovate_flattens_if_stop_order_is_rejected(self):
        from bot import brokers

        class NoStopTV:
            account_spec = "ACC1"

            def __init__(self):
                self.calls = []

            def get_cash_balance_snapshot(self, account_id):
                return {"availableMargin": 100000.0}

            def place_market_order(self, **kw):
                self.calls.append("market")
                return {"orderId": 10}

            def place_stop_order(self, **kw):
                raise Exception("stop rejected")

            def liquidate_position(self, **kw):
                self.calls.append("liquidate")
                return {"ok": True}

            def find_contract_id(self, symbol):
                return 501

            def close(self):
                pass

        fake = NoStopTV()
        with patch.object(brokers, "TradovateClient", return_value=fake):
            client = brokers.TradovateBrokerClient(
                {"name": "u", "password": "p", "app_id": "a", "cid": "c", "sec": "s"})
            with self.assertRaises(brokers.BrokerApiError) as ctx:
                client.place_market_order(account_id="7", account_spec="ACC1", symbol="MNQ",
                                          side="buy", quantity=1.0, stop_loss_price=19950.0)
        self.assertIn("flattened", str(ctx.exception))
        self.assertEqual(fake.calls, ["market", "liquidate"])


if __name__ == "__main__":
    unittest.main()

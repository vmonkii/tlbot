"""End-to-end firing check: engine entry -> copy wrapper -> broker clients.

Uses the real UserTradingEngine, the real CopyBrokerClient wrapper, the real
TradovateBrokerClient (with a fake HTTP layer) and the real NinjaTrader OIF
client (writing real OIF files into a temp folder). No network, no live money.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("COPY_STATE_FILE", str(Path(tempfile.gettempdir()) / "tlbot_fire_path_state.json"))
os.environ.setdefault("COPY_SOFTWARE_STOP", "0")

from bot import brokers, copy_trade
from bot.engine import UserTradingEngine
from bot.models import StrategySettings, UserConfig
from bot.strategy import StrategySignal


class _Store:
    def __init__(self, cfg: UserConfig) -> None:
        self.cfg = cfg

    def get_user_config(self, _uid: int) -> UserConfig:
        return self.cfg

    def save_user_config(self, *_args) -> None:
        return None


class _Primary:
    """TradeLocker-like main account used by the real engine."""

    def __init__(self, price: float = 20000.0, equity: float = 100000.0) -> None:
        self.price = price
        self.equity = equity
        self.orders: list[dict] = []
        self.stops: list[dict] = []
        self.closes: list[dict] = []
        self.position = None

    def list_accounts(self):
        return [{"id": "P1", "name": "Primary", "accountBalance": self.equity,
                 "availableMargin": self.equity}]

    def get_account_balance(self, *, account_id=None, account_spec=None):
        return self.equity

    def get_last_price(self, symbol):
        return self.price

    def contract_spec(self, symbol, price=0.0):
        return {"value_per_point": 1.0, "step": 1.0, "min": 1.0, "max": 0.0}

    def quantity_for_risk(self, symbol, entry_price, stop_price, risk_amount, fallback_quantity, **kw):
        from bot.sizing import size_for_risk
        return size_for_risk(risk_amount, entry_price, stop_price,
                             {"value_per_point": 1.0, "step": 1.0, "min": 1.0, "max": 0.0})

    def get_open_position(self, *, account_id=None, symbol=None):
        return self.position

    def place_market_order(self, **kw):
        self.orders.append(dict(kw))
        self.position = {"side": kw.get("side"), "qty": kw.get("quantity", 1.0),
                         "entry_price": self.price}
        return {"ok": True}

    def close_symbol_position(self, **kw):
        self.closes.append(dict(kw))
        self.position = None
        return {"ok": True}

    def modify_position_stop_loss(self, **kw):
        self.stops.append(dict(kw))
        return {"modified": True, "new_stop_price": kw.get("new_stop_price")}

    def close(self):
        pass


class _FakeTradovateApi:
    account_spec = "TV1"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.open = False

    def list_accounts(self):
        return [{"id": 7, "name": "TV1", "accountBalance": 50000.0, "availableMargin": 50000.0}]

    def get_cash_balance_snapshot(self, account_id):
        return {"availableMargin": 50000.0, "totalCashValue": 50000.0}

    def get_last_price(self, symbol):
        return 20000.0

    def find_contract_id(self, symbol):
        return 501

    def list_positions(self):
        if not self.open:
            return []
        return [{"accountId": 7, "contractId": 501, "netPos": 1, "netPrice": 20000.0}]

    def place_market_order(self, **kw):
        self.calls.append(("market", kw))
        self.open = True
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
        self.open = False
        return {"ok": True}

    def close(self):
        pass


def _strategy(symbol: str = "US100", asset: str = "indices") -> StrategySettings:
    st = StrategySettings()
    st.symbol = symbol
    st.asset_class = asset
    st.strategy_mode = "ema_cross_sma_filter"
    st.timeframe_seconds = 60
    st.stop_loss_points = 0.0
    st.take_profit_points = 0.0
    st.cooldown_seconds = 0
    st.max_trades_per_session = 0
    st.max_daily_loss = 0.0
    st.daily_loss_mode = "legacy"
    st.daily_loss_value = 0.0
    st.daily_target_mode = "off"
    st.daily_target_value = 0.0
    st.risk_mode = "auto"
    st.risk_value = 0.0
    st.min_risk_percent = 1.0
    st.max_risk_percent = 1.0
    return st


class FirePathTest(unittest.TestCase):
    def setUp(self):
        copy_trade.reset_results()

    def tearDown(self):
        copy_trade.reset_results()

    def _copy_config(self) -> UserConfig:
        cfg = UserConfig(
            broker="tradelocker",
            credentials={"email": "a@b.c", "password": "pw", "server": "srv",
                         "environment": "demo", "selected_environment": "demo"},
            strategy=_strategy(),
            copy_logins=[
                {"id": "L1", "broker": "tradovate",
                 "credentials": {"name": "u", "password": "p", "app_id": "1", "cid": "2",
                                 "sec": "3", "environment": "live"},
                 "environment": "live", "accounts": [{"id": "7", "name": "TV1", "environment": ""}]},
                {"id": "L2", "broker": "ninjatrader",
                 "credentials": {"account_name": "NT1", "account_balance": 50000.0},
                 "environment": "", "accounts": [{"id": "NT1", "name": "NT1", "environment": ""}]},
            ],
            copy_accounts=[
                {"login_id": "L1", "broker": "tradovate", "account_id": "7",
                 "account_spec": "TV1", "environment": "", "enabled": True, "scale": 1.0},
                {"login_id": "L2", "broker": "ninjatrader", "account_id": "NT1",
                 "account_spec": "NT1", "environment": "", "enabled": True, "scale": 1.0},
            ],
        )
        cfg.account_id = "P1"
        cfg.account_spec = "Primary"
        return cfg

    def test_engine_entry_fires_main_and_both_copies_with_stops_then_moves_and_closes(self):
        cfg = self._copy_config()
        primary = _Primary()
        tv_api = _FakeTradovateApi()
        with patch.object(brokers, "TradovateClient", return_value=tv_api):
            tv_client = brokers.TradovateBrokerClient(
                {"name": "u", "password": "p", "app_id": "a", "cid": "c", "sec": "s"})

        ninja_dir = tempfile.TemporaryDirectory()
        self.addCleanup(ninja_dir.cleanup)
        ninja = brokers.NinjaTraderOIFBrokerClient(
            {"account_name": "NT1", "incoming_dir": ninja_dir.name, "account_balance": 50000.0})
        ninja.get_last_price = lambda symbol: 20000.0      # no network in the test

        def factory(broker_name, _creds):
            name = str(broker_name).lower()
            if name == "tradovate":
                return tv_client
            if name == "ninjatrader":
                return ninja
            raise AssertionError(f"unexpected copy broker {broker_name}")

        eng = UserTradingEngine(1, cfg, _Store(cfg))
        eng._last_price = 20000.0
        eng._cached_account_balance = 100000.0
        eng._cached_equity = 100000.0
        eng._reset_daily_if_needed()
        wrapped = copy_trade.wrap_client(primary, user_id=1, config_getter=lambda: cfg,
                                        primary_broker="tradelocker")

        with patch.object(copy_trade, "create_broker_client", side_effect=factory):
            asyncio.run(eng._handle_entry(wrapped, StrategySignal(entry_signal=1)))

        # 1) Main account fired with a stop.
        self.assertEqual(len(primary.orders), 1)
        main_order = primary.orders[0]
        self.assertEqual(main_order["side"], "buy")
        self.assertEqual(main_order["symbol"], "US100")
        self.assertGreater(float(main_order["stop_loss_price"]), 0.0)
        self.assertEqual(eng._state.position_side, 1)

        # 2) Tradovate copy fired a market entry AND a protective stop order.
        tv_markets = [kw for kind, kw in tv_api.calls if kind == "market"]
        tv_stops = [kw for kind, kw in tv_api.calls if kind == "stop"]
        self.assertEqual(len(tv_markets), 1)
        self.assertEqual(tv_markets[0]["symbol"], "MNQM6")
        self.assertEqual(tv_markets[0]["action"], "Buy")
        self.assertEqual(tv_markets[0]["quantity"], 1)
        self.assertEqual(len(tv_stops), 1)
        self.assertEqual(tv_stops[0]["action"], "Sell")
        self.assertEqual(tv_stops[0]["quantity"], 1)
        self.assertLess(tv_stops[0]["stop_price"], 20000.0)

        # 3) NinjaTrader copy fired a market order AND a stop-market order.
        ninja_texts = [p.read_text() for p in Path(ninja_dir.name).iterdir()]
        self.assertTrue(any(t.startswith("PLACE;NT1;MNQM6;BUY;1;MARKET;") for t in ninja_texts), ninja_texts)
        self.assertTrue(any(";SELL;1;STOPMARKET;0;" in t for t in ninja_texts), ninja_texts)

        # 4) Copy status shows real fires for both accounts.
        for acc in cfg.copy_accounts:
            st = copy_trade.account_status(1, acc)
            self.assertIsNotNone(st)
            self.assertTrue(st["ok"], st)
            self.assertEqual(st["action"], "open")
            self.assertIn("fired buy 1", st["detail"])
        self.assertEqual(len(copy_trade._open_records(1)), 2)

        # 5) Trailing stop push from the engine moves BOTH broker stops.
        with patch.object(copy_trade, "create_broker_client", side_effect=factory):
            asyncio.run(eng._push_trailing_stop_to_broker(
                wrapped, side=1, new_stop=19900.0, entry_price=20000.0))

        tv_mods = [kw for kind, kw in tv_api.calls if kind == "modify"]
        self.assertEqual(len(tv_mods), 1)
        self.assertEqual(tv_mods[0]["order_id"], 11)
        self.assertAlmostEqual(tv_mods[0]["stop_price"], 19900.0)
        after = [p.read_text() for p in Path(ninja_dir.name).iterdir()]
        changes = [t for t in after if t.startswith("CHANGE;")]
        self.assertEqual(len(changes), 1)
        self.assertIn(";STOPMARKET;0;19900;DAY;;;", changes[0])
        for acc in cfg.copy_accounts:
            st = copy_trade.account_status(1, acc)
            self.assertTrue(st["ok"], st)
            self.assertIn("stop moved to 19900", st["detail"])

        # 6) Full exit from the engine closes BOTH copies and cancels their stops.
        with patch.object(copy_trade, "create_broker_client", side_effect=factory):
            wrapped.close_symbol_position(account_id="P1", symbol="US100")

        kinds = [kind for kind, _kw in tv_api.calls]
        self.assertIn("cancel", kinds)
        self.assertIn("liquidate", kinds)
        self.assertLess(kinds.index("cancel"), kinds.index("liquidate"))
        final = [p.read_text() for p in Path(ninja_dir.name).iterdir()]
        all_text = "\n".join(final)
        self.assertIn("CANCEL;", all_text)
        self.assertIn(";SELL;1;MARKET;", all_text)
        self.assertEqual(copy_trade._open_records(1), [])
        self.assertFalse(copy_trade._MONITORS.get(1))

    def test_ninjatrader_balance_lets_main_account_size_and_fire(self):
        with tempfile.TemporaryDirectory() as tmp:
            ni = brokers.NinjaTraderOIFBrokerClient(
                {"account_name": "SIM", "incoming_dir": tmp, "account_balance": 25000.0})
            ni.get_last_price = lambda symbol: 20000.0
            self.assertEqual(ni.get_account_balance(account_id="SIM"), 25000.0)
            self.assertEqual(ni.list_accounts()[0]["accountBalance"], 25000.0)

            cfg = UserConfig(
                broker="ninjatrader",
                credentials={"account_name": "SIM", "incoming_dir": tmp, "account_balance": 25000.0},
                strategy=_strategy(symbol="MNQM6", asset="futures"),
            )
            cfg.account_id = "SIM"
            cfg.account_spec = "SIM"
            follower = _Primary(price=20000.0, equity=50000.0)
            cfg.copy_logins = [{"id": "L1", "broker": "tradelocker",
                                "credentials": {"email": "a@b.c", "password": "p", "server": "s"},
                                "environment": "demo",
                                "accounts": [{"id": "P1", "name": "Primary", "environment": "demo"}]}]
            cfg.copy_accounts = [{"login_id": "L1", "broker": "tradelocker", "account_id": "P1",
                                  "account_spec": "Primary", "environment": "demo",
                                  "enabled": True, "scale": 1.0}]
            eng = UserTradingEngine(2, cfg, _Store(cfg))
            eng._last_price = 20000.0
            eng._reset_daily_if_needed()
            wrapped = copy_trade.wrap_client(ni, user_id=2, config_getter=lambda: cfg,
                                            primary_broker="ninjatrader")
            with patch.object(copy_trade, "create_broker_client", return_value=follower):
                asyncio.run(eng._handle_entry(wrapped, StrategySignal(entry_signal=1)))

            pos = ni.get_open_position(account_id="SIM", symbol="MNQM6")
            self.assertIsNotNone(pos, eng._state.last_error)
            self.assertEqual(pos["side"], "buy")
            texts = [p.read_text() for p in Path(tmp).iterdir()]
            self.assertTrue(any(t.startswith("PLACE;SIM;MNQM6;BUY;") and ";MARKET;" in t for t in texts), texts)
            self.assertTrue(any(";STOPMARKET;0;" in t for t in texts), texts)
            # The copy still fires when NinjaTrader is the MAIN account.
            self.assertEqual(len(follower.orders), 1,
                             (copy_trade.last_events(2), copy_trade._open_records(2)))
            self.assertEqual(follower.orders[0]["symbol"], "US100")
            st = copy_trade.account_status(2, cfg.copy_accounts[0])
            self.assertTrue(st["ok"], st)
            self.assertIn("fired buy", st["detail"])

    def test_ninjatrader_copy_without_balance_is_skipped_with_clear_reason(self):
        cfg = UserConfig(broker="tradelocker", credentials={"email": "a@b.c"},
                         strategy=_strategy(symbol="US100"))
        cfg.account_id = "P1"
        cfg.account_spec = "Primary"
        cfg.copy_logins = [{"id": "L1", "broker": "ninjatrader",
                            "credentials": {"account_name": "NT1"}, "environment": "",
                            "accounts": [{"id": "NT1", "name": "NT1", "environment": ""}]}]
        cfg.copy_accounts = [{"login_id": "L1", "broker": "ninjatrader", "account_id": "NT1",
                              "account_spec": "NT1", "environment": "", "enabled": True, "scale": 1.0}]
        primary = _Primary()
        wrapped = copy_trade.wrap_client(primary, user_id=1, config_getter=lambda: cfg,
                                        primary_broker="tradelocker")
        with tempfile.TemporaryDirectory() as tmp:
            ni = brokers.NinjaTraderOIFBrokerClient({"account_name": "NT1", "incoming_dir": tmp})
            ni.get_last_price = lambda symbol: 20000.0
            with patch.object(copy_trade, "create_broker_client", return_value=ni):
                wrapped.place_market_order(account_id="P1", account_spec="Primary", symbol="US100",
                                           side="buy", quantity=1.0, stop_loss_price=19900.0)
            self.assertEqual(list(Path(tmp).iterdir()), [])      # no order was sent
        st = copy_trade.account_status(1, cfg.copy_accounts[0])
        self.assertFalse(st["ok"])
        self.assertIn("NinjaTrader balance is not set", st["detail"])


if __name__ == "__main__":
    unittest.main()

"""Execution-core safety fixes: error containment, trail retry, partial exits, copy partials."""
from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from bot import brokers, copy_trade
from bot.engine import UserTradingEngine
from bot.instruments import route_symbol_for_broker
from bot.models import StrategySettings, UserConfig
from bot.strategy import StrategySignal


class _Store:
    def __init__(self, cfg):
        self.cfg = cfg
        # Isolate Brain.for_store() from the machine's shared ./data/brain.db.
        self._db_path = str(Path(tempfile.mkdtemp()) / "bot.db")

    def get_user_config(self, _uid):
        return self.cfg

    def save_user_config(self, _uid, _cfg):
        return None


class _CoreClient:
    """Engine broker stub with optional failures and broker-reported size."""

    def __init__(self, position=None, *, price=6000.0, step=1.0, fill_qty=None,
                 place_raises=None, close_raises=None):
        self.position = dict(position) if position else None
        self.price = price
        self.step = step
        self.fill_qty = fill_qty
        self.visible = True
        self.place_raises = place_raises
        self.close_raises = close_raises
        self.orders: list[dict] = []
        self.close_calls: list[dict] = []
        self.partial_calls: list[dict] = []
        self.modify_calls: list[dict] = []

    def list_accounts(self):
        return [{"id": "1", "name": "demo", "accountBalance": 10000.0, "availableMargin": 10000.0}]

    def get_account_balance(self, *, account_id=None, account_spec=None):
        return 10000.0

    def contract_spec(self, symbol, price=0.0):
        return {"value_per_point": 1.0, "step": self.step, "min": self.step, "max": 0.0}

    def get_open_position(self, *, account_id=None, symbol=None):
        return dict(self.position) if (self.position and self.visible) else None

    def place_market_order(self, **kwargs):
        if self.place_raises is not None:
            raise self.place_raises
        self.orders.append(dict(kwargs))
        side = kwargs.get("side")
        qty = float(self.fill_qty if self.fill_qty is not None else kwargs.get("quantity", 1.0))
        self.position = {"side": side, "qty": qty, "entry_price": self.price}
        return {"ok": True, "quantity": qty}

    def close_symbol_position(self, *, account_id=None, symbol=None, quantity=None):
        if self.close_raises is not None:
            raise self.close_raises
        self.close_calls.append({"symbol": symbol, "quantity": quantity})
        if not self.position:
            return {"ok": True, "already_flat": True}
        if quantity is None or float(quantity) >= float(self.position["qty"]) - 1e-9:
            self.position = None
        else:
            self.position["qty"] = float(self.position["qty"]) - float(quantity)
        return {"ok": True}

    def close_partial_position(self, *, account_id=None, symbol=None, quantity=None):
        self.partial_calls.append({"symbol": symbol, "quantity": quantity})
        if self.position and quantity:
            left = float(self.position["qty"]) - float(quantity)
            if left <= 1e-9:
                self.position = None
            else:
                self.position["qty"] = left
        return {"ok": True}

    def modify_position_stop_loss(self, **kwargs):
        self.modify_calls.append(dict(kwargs))
        return {"modified": True, "new_stop_price": kwargs.get("new_stop_price")}


def _settings(**overrides):
    st = StrategySettings()
    st.symbol = "MES"
    st.asset_class = "futures"
    st.strategy_mode = "ema_cross_sma_filter"
    st.timeframe_seconds = 3
    st.stop_loss_points = 10.0
    st.take_profit_points = 20.0
    st.cooldown_seconds = 0
    st.max_trades_per_session = 0
    st.max_daily_loss = 0.0
    st.daily_loss_mode = "legacy"
    st.daily_loss_value = 0.0
    st.daily_target_mode = "off"
    st.daily_target_value = 0.0
    st.risk_mode = "auto"
    st.risk_value = 0.0
    st.trailing_mode = "points"
    st.trailing_value = 0.0
    st.trailing_activation_mode = "points"
    st.trailing_activation_value = 0.0
    st.trailing_lock_mode = "points"
    st.trailing_lock_value = 0.0
    for key, value in overrides.items():
        setattr(st, key, value)
    return st


def _engine(**overrides):
    st = _settings(**overrides)
    cfg = UserConfig(broker="tradelocker", credentials={}, strategy=st)
    cfg.account_id = "1"
    cfg.account_spec = "demo"
    eng = UserTradingEngine(1, cfg, _Store(cfg))
    eng._last_price = 6000.0
    eng._cached_account_balance = 10000.0
    eng._cached_equity = 10000.0
    eng._reset_daily_if_needed()
    return eng


def _open_state(eng, *, side=1, qty=1.0, entry=6000.0, sl=5990.0):
    eng._state.position_side = side
    eng._state.position_qty = qty
    eng._state.entry_price = entry
    eng._state.entry_timestamp = time.time()
    eng._state.high_water_price = entry
    eng._state.low_water_price = entry
    eng._model_sl = sl


# ---------------------------------------------------------------- error safety

def test_place_market_order_unexpected_exception_does_not_kill_engine():
    eng = _engine()
    client = _CoreClient(place_raises=RuntimeError("network reset"))
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert eng._state.position_side == 0
    assert "order failed" in eng._state.last_error
    assert client.orders == []


def test_close_unexpected_exception_keeps_position_and_engine_alive():
    eng = _engine()
    eng._last_price = 5980.0
    _open_state(eng)
    client = _CoreClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0},
                         close_raises=RuntimeError("close socket died"))
    ok = asyncio.run(eng._close_position(client, reason="stop_loss"))
    assert ok is False
    assert eng._state.position_side == 1
    assert "close failed" in eng._state.last_error


def test_engine_cooldown_keeps_exit_pending_and_flushes_it_first():
    eng = _engine(stop_loss_points=0.0, take_profit_points=0.0)
    client = _CoreClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0})
    _open_state(eng, entry=6000.0, sl=5990.0)
    eng._last_price = 5985.0
    eng._broker_paused = True
    asyncio.run(eng._handle_position(client, StrategySignal()))
    assert client.close_calls == []
    assert eng._state.position_side == 1
    assert eng._pending_exit_reason == "stop_loss"
    # The broker is back and price recovered: the pending stop exit still runs.
    eng._broker_paused = False
    eng._last_price = 6005.0
    asyncio.run(eng._handle_position(client, StrategySignal()))
    assert len(client.close_calls) == 1
    assert eng._state.position_side == 0


def test_engine_cooldown_remembers_entry_and_drops_stale_chase():
    eng = _engine()
    eng._last_price = 6000.0
    client = _CoreClient()
    signal = StrategySignal(entry_signal=1, atr=1.0)
    eng._broker_paused = True
    asyncio.run(eng._handle_entry(client, signal))
    assert client.orders == []
    assert eng._pending_entry is not None
    assert eng._take_pending_entry() is signal
    eng._remember_pending_entry(signal)
    eng._last_price = 6100.0       # price ran far away during the pause
    assert eng._take_pending_entry() is None


def test_engine_reconcile_after_pause_books_broker_flat():
    eng = _engine()
    _open_state(eng, side=1, qty=1.0, entry=6000.0, sl=5990.0)
    client = _CoreClient(position=None)     # broker stop closed it during the pause
    asyncio.run(eng._reconcile_after_pause(client))
    assert eng._state.position_side == 0


def test_entry_uses_broker_reported_filled_quantity_when_position_feed_is_slow():
    eng = _engine(stop_loss_points=5.0)     # risk sizes 4 MES, broker reports 1 filled
    client = _CoreClient(fill_qty=1.0)
    client.visible = False
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert eng._state.position_side == 1
    assert eng._state.position_qty == pytest.approx(1.0)


# ---------------------------------------------------------------- trailing retry

def test_trailing_stop_push_is_retried_after_debounce_skip():
    eng = _engine(trailing_mode="points", trailing_value=10.0,
                  trailing_activation_mode="points", trailing_activation_value=10.0,
                  trailing_lock_mode="points", trailing_lock_value=0.0,
                  stop_loss_points=0.0, take_profit_points=0.0)
    client = _CoreClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0})
    _open_state(eng, entry=6000.0, sl=5990.0)
    eng._last_price = 6010.0
    eng._state.broker_stop_last_push_ts = time.time()   # force the first push to be debounced
    signal = StrategySignal()
    asyncio.run(eng._handle_position(client, signal))
    assert eng._state.trailing_stop_price == pytest.approx(6000.0)
    assert client.modify_calls == []                    # debounced, not pushed yet
    # Time passes; price does not advance. The lagging broker stop must still be pushed.
    eng._state.broker_stop_last_push_ts = time.time() - 5.0
    asyncio.run(eng._handle_position(client, signal))
    assert len(client.modify_calls) == 1
    assert client.modify_calls[0]["new_stop_price"] == pytest.approx(6000.0)
    assert eng._state.broker_stop_price == pytest.approx(6000.0)
    # Once the broker stop caught up, no repeated pushes.
    eng._state.broker_stop_last_push_ts = time.time() - 5.0
    asyncio.run(eng._handle_position(client, signal))
    assert len(client.modify_calls) == 1


# ---------------------------------------------------------------- partial / time exits

def test_partial_exit_closes_fraction_reduces_size_and_full_exit_finishes():
    eng = _engine(stop_loss_points=0.0, take_profit_points=0.0)
    client = _CoreClient(position={"side": "buy", "qty": 3.0, "entry_price": 6000.0})
    _open_state(eng, qty=3.0, entry=6000.0, sl=5990.0)   # 1R = 10 points
    eng._last_price = 6006.0                             # +0.6R
    signal = StrategySignal(partial_at_r=0.5, partial_fraction=0.5)
    asyncio.run(eng._handle_position(client, signal))
    assert len(client.partial_calls) == 1
    assert client.partial_calls[0]["quantity"] == pytest.approx(1.0)
    assert eng._state.position_qty == pytest.approx(2.0)
    assert client.position["qty"] == pytest.approx(2.0)
    assert eng._state.daily_realized_pnl > 0
    # Only one partial per position.
    asyncio.run(eng._handle_position(client, signal))
    assert len(client.partial_calls) == 1
    # Stop hit later closes the remaining size.
    eng._last_price = 5985.0
    asyncio.run(eng._handle_position(client, signal))
    assert len(client.close_calls) == 1
    assert eng._state.position_side == 0
    assert client.position is None


def test_signal_max_hold_bars_triggers_time_exit():
    eng = _engine(stop_loss_points=0.0, take_profit_points=0.0)
    client = _CoreClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0})
    _open_state(eng, qty=1.0, entry=6000.0, sl=5990.0)
    eng._state.entry_timestamp = time.time() - 30.0       # 10 x 3-second bars ago
    eng._last_price = 6000.0
    asyncio.run(eng._handle_position(client, StrategySignal(max_hold_bars=5)))
    assert len(client.close_calls) == 1
    assert eng._state.position_side == 0
    assert eng._state.last_exit_reason == "time_exit"


# ---------------------------------------------------------------- copy partials

class _CopyBroker:
    def __init__(self, position=None):
        self.position = dict(position) if position else None
        self.calls = []

    def list_accounts(self):
        return [{"id": "F1", "name": "Follower", "accountBalance": 50000.0,
                 "availableMargin": 50000.0}]

    def get_account_balance(self, *, account_id=None, account_spec=None):
        return 50000.0

    def get_last_price(self, symbol):
        return 20000.0

    def contract_spec(self, symbol, price=0.0):
        return {"value_per_point": 1.0, "step": 0.01, "min": 0.01, "max": 0.0}

    def get_open_position(self, *, account_id=None, symbol=None):
        return dict(self.position) if self.position else None

    def place_market_order(self, **kwargs):
        self.calls.append(("place", dict(kwargs)))
        return {"ok": True}

    def close_symbol_position(self, *, account_id=None, symbol=None, quantity=None):
        self.calls.append(("close", {"account_id": account_id, "symbol": symbol,
                                     "quantity": quantity}))
        if self.position:
            if quantity is None or float(quantity) >= float(self.position["qty"]) - 1e-9:
                self.position = None
            else:
                self.position["qty"] = float(self.position["qty"]) - float(quantity)
        return {"ok": True}

    def modify_position_stop_loss(self, **kwargs):
        return {"modified": True}

    def close(self):
        pass


def test_copy_wrapper_mirrors_partial_close_symbol_position_as_partial(monkeypatch, tmp_path):
    monkeypatch.setenv("COPY_STATE_FILE", str(tmp_path / "copy_state.json"))
    monkeypatch.setenv("COPY_SOFTWARE_STOP", "0")
    copy_trade.reset_results()
    try:
        cfg = UserConfig(
            broker="tradelocker",
            credentials={"email": "a@b.c", "password": "pw", "server": "srv",
                         "environment": "demo", "selected_environment": "demo"},
            strategy=_settings(),
            copy_logins=[{"id": "L1", "broker": "tradelocker",
                          "credentials": {"email": "a@b.c", "password": "pw", "server": "srv",
                                          "environment": "demo"},
                          "environment": "demo",
                          "accounts": [{"id": "F1", "name": "Follower", "environment": "demo"}]}],
            copy_accounts=[{"login_id": "L1", "broker": "tradelocker", "account_id": "F1",
                            "account_spec": "Follower", "environment": "demo",
                            "enabled": True, "scale": 1.0}],
        )
        cfg.account_id = "P1"
        cfg.account_spec = "Primary"
        primary = _CopyBroker(position={"side": "buy", "qty": 2.0, "entry_price": 20000.0})
        follower = _CopyBroker(position={"side": "buy", "qty": 2.0, "entry_price": 20000.0})
        with patch.object(copy_trade, "create_broker_client", return_value=follower):
            wrapped = copy_trade.wrap_client(primary, user_id=1, config_getter=lambda: cfg,
                                             primary_broker="tradelocker")
            wrapped.close_symbol_position(account_id="P1", symbol="US100", quantity=1.0)
            # Primary and copy both keep half their size.
            assert primary.position["qty"] == pytest.approx(1.0)
            assert follower.position["qty"] == pytest.approx(1.0)
            closes = [kw for kind, kw in follower.calls if kind == "close"]
            assert len(closes) == 1
            assert closes[0]["quantity"] == pytest.approx(1.0)
            expected_symbol, _cat = route_symbol_for_broker("US100", "tradelocker")
            assert closes[0]["symbol"] == expected_symbol
            st = copy_trade.account_status(1, cfg.copy_accounts[0])
            assert st["action"] == "partial"
            assert st["ok"] is True
            assert "closed 50%" in st["detail"]
            # A full close with no quantity still closes the whole copy.
            wrapped.close_symbol_position(account_id="P1", symbol="US100")
            assert follower.position is None
            closes = [kw for kind, kw in follower.calls if kind == "close"]
            assert closes[-1]["quantity"] is None
    finally:
        copy_trade.reset_results()


# ---------------------------------------------------------------- broker safety

def test_tradovate_rearms_stop_when_liquidation_fails():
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

        def cancel_order(self, order_id):
            self.calls.append(("cancel", order_id))
            return {}

        def liquidate_position(self, **kw):
            self.calls.append(("liquidate", kw))
            raise RuntimeError("liquidation rejected")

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
        client.place_market_order(account_id="7", account_spec="ACC1", symbol="MNQ",
                                  side="buy", quantity=1.0, stop_loss_price=19950.0)
        fake.calls.clear()
        with pytest.raises(brokers.BrokerApiError):
            client.close_symbol_position(account_id="7", symbol="MNQ")
        stops = [kw for kind, kw in fake.calls if kind == "stop"]
        assert len(stops) == 1                  # stop re-armed after failed liquidation
        assert stops[0]["action"] == "Sell"
        assert stops[0]["quantity"] == 1
        assert stops[0]["stop_price"] == pytest.approx(19950.0)


def test_ninjatrader_close_failure_leaves_stop_untouched_and_success_orders_close_first():
    with tempfile.TemporaryDirectory() as tmp:
        ni = brokers.NinjaTraderOIFBrokerClient(
            {"account_name": "SIM", "incoming_dir": tmp, "account_balance": 50000.0})
        ni.get_last_price = lambda symbol: 20000.0
        ni.place_market_order(account_id="SIM", account_spec="SIM", symbol="MNQ 06-26",
                              side="buy", quantity=1.0, stop_loss_price=19950.0)
        orig_write = ni._write_oif

        def failing_close(line):
            if line.startswith("PLACE;SIM;MNQ 06-26;SELL;") and ";MARKET;" in line:
                raise brokers.BrokerApiError("disk full")
            return orig_write(line)

        ni._write_oif = failing_close
        with pytest.raises(brokers.BrokerApiError):
            ni.close_symbol_position(account_id="SIM", symbol="MNQ 06-26")
        assert ni.get_open_position(account_id="SIM", symbol="MNQ 06-26") is not None
        assert ni._stop_orders, "stop must stay tracked when the close write fails"
        texts = "\n".join(p.read_text() for p in Path(tmp).iterdir())
        assert "CANCEL;" not in texts

        recorded: list[str] = []

        def recording_write(line):
            recorded.append(line)
            return orig_write(line)

        ni._write_oif = recording_write
        ni.close_symbol_position(account_id="SIM", symbol="MNQ 06-26")
        assert ni.get_open_position(account_id="SIM", symbol="MNQ 06-26") is None
        assert not ni._stop_orders
        place_idx = next(i for i, line in enumerate(recorded)
                         if line.startswith("PLACE;SIM;MNQ 06-26;SELL;") and ";MARKET;" in line)
        cancel_idx = next(i for i, line in enumerate(recorded) if line.startswith("CANCEL;"))
        assert place_idx < cancel_idx

        # Partial close re-arms a smaller stop for the remaining size.
        ni.place_market_order(account_id="SIM", account_spec="SIM", symbol="MNQ 06-26",
                              side="buy", quantity=2.0, stop_loss_price=19950.0)
        res = ni.close_symbol_position(account_id="SIM", symbol="MNQ 06-26", quantity=1.0)
        assert res["qty"] == 1
        assert ni.get_open_position(account_id="SIM", symbol="MNQ 06-26")["qty"] == pytest.approx(1.0)
        stop = next(iter(ni._stop_orders.values()))
        assert stop["qty"] == 1
        assert stop["stop_price"] == pytest.approx(19950.0)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))

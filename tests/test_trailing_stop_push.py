"""Tests for the broker-side trailing-stop push logic.

Covers the two new pieces:

1. TradeLockerBrokerClient.modify_position_stop_loss
   * ratchets only in the profitable direction
   * refuses to place a stop on the wrong side of market price
   * calls the SDK's modify_position with the expected params
2. UserTradingEngine._push_trailing_stop_to_broker
   * fires when the internal trail advances
   * rate-limits and de-duplicates redundant pushes
   * survives broker errors without crashing
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bot.brokers import TradeLockerBrokerClient


class _FakeTL:
    """Minimal fake of the tradelocker.TLAPI surface we use."""

    def __init__(self, positions, current_price=100.0):
        self._positions = positions
        self._current_price = current_price
        self.modify_calls = []

    def get_all_positions(self):
        return list(self._positions)

    def modify_position(self, position_id, modification_params):
        self.modify_calls.append((position_id, dict(modification_params)))
        return True

    def get_latest_asking_price(self, *_a, **_kw):
        return self._current_price

    def get_latest_bid_price(self, *_a, **_kw):
        return self._current_price


def _make_client(fake_tl, *, instrument_id=42):
    client = TradeLockerBrokerClient.__new__(TradeLockerBrokerClient)
    client._tl = fake_tl
    client._is_live = False
    client._selected_acc_num = None
    client._symbol_overrides = {}
    # Stub the helpers our method calls.
    client._select_account_context = MagicMock(return_value=(True, 1))
    client._resolve_instrument_id = MagicMock(return_value=instrument_id)
    client._normalize_price = lambda symbol, price: (
        None if price is None else round(float(price), 2)
    )
    client._call_with_retry = lambda fn, *a, **kw: fn(*a, **kw)
    client.get_last_price = lambda symbol: fake_tl._current_price
    return client


def test_get_bid_price_returns_the_live_bid():
    fake = _FakeTL([], current_price=100.0)
    fake.get_latest_bid_price = lambda *_a, **_kw: 99.5
    client = _make_client(fake)
    assert client.get_last_price("EURUSD") == 100.0
    assert client.get_bid_price("EURUSD") == 99.5


def test_modify_stop_loss_ratchets_up_for_longs():
    positions = [
        {
            "id": 111,
            "tradableInstrumentId": 42,
            "side": "buy",
            "qty": 1.0,
            "stopLoss": 99.0,
        }
    ]
    fake = _FakeTL(positions, current_price=101.5)
    client = _make_client(fake)

    # New stop = 100.2 > existing 99.0 and < market 101.5 -> should push.
    result = client.modify_position_stop_loss(
        account_id="A1", symbol="EURUSD", side=+1, new_stop_price=100.2
    )
    assert result["modified"] is True
    assert result["modified_positions"] == 1
    assert fake.modify_calls == [
        (111, {"stopLoss": 100.2, "stopLossType": "absolute"})
    ]


def test_modify_stop_loss_refuses_backward_move_for_longs():
    positions = [
        {
            "id": 111,
            "tradableInstrumentId": 42,
            "side": "buy",
            "qty": 1.0,
            "stopLoss": 100.5,
        }
    ]
    fake = _FakeTL(positions, current_price=101.5)
    client = _make_client(fake)

    # New stop = 100.2 < existing 100.5 -> must be skipped.
    result = client.modify_position_stop_loss(
        account_id="A1", symbol="EURUSD", side=+1, new_stop_price=100.2
    )
    assert result["modified"] is False
    assert result["skipped_worse"] == 1
    assert fake.modify_calls == []


def test_modify_stop_loss_refuses_stop_above_market_for_longs():
    positions = [
        {"id": 111, "tradableInstrumentId": 42, "side": "buy", "qty": 1.0}
    ]
    fake = _FakeTL(positions, current_price=101.5)
    client = _make_client(fake)

    # New stop above market for a long -> would fire instantly. Must refuse.
    result = client.modify_position_stop_loss(
        account_id="A1", symbol="EURUSD", side=+1, new_stop_price=102.0
    )
    assert result == {"modified": False, "reason": "stop_above_market_long"}
    assert fake.modify_calls == []


def test_modify_stop_loss_ratchets_down_for_shorts():
    positions = [
        {
            "id": 222,
            "tradableInstrumentId": 42,
            "side": "sell",
            "qty": 1.0,
            "stopLoss": 105.0,
        }
    ]
    fake = _FakeTL(positions, current_price=100.0)
    client = _make_client(fake)

    result = client.modify_position_stop_loss(
        account_id="A1", symbol="EURUSD", side=-1, new_stop_price=104.0
    )
    assert result["modified"] is True
    assert fake.modify_calls == [
        (222, {"stopLoss": 104.0, "stopLossType": "absolute"})
    ]


def test_engine_push_helper_debounces_and_survives_errors():
    """The engine helper must:
      * skip when broker doesn't support modify_position_stop_loss,
      * rate-limit repeated pushes within 1.5s,
      * catch broker errors and never raise.
    """
    from bot.engine import UserTradingEngine
    from bot.models import RuntimeState

    # Build a bare-bones engine without going through full __init__.
    engine = UserTradingEngine.__new__(UserTradingEngine)
    engine._state = RuntimeState()
    engine._config = SimpleNamespace(
        strategy=SimpleNamespace(symbol="EURUSD"),
        account_id="A1",
    )

    # (a) Broker without modify_position_stop_loss -> no-op, no crash.
    client_noop = SimpleNamespace()
    asyncio.run(
        engine._push_trailing_stop_to_broker(
            client_noop, side=+1, new_stop=100.2, entry_price=100.0
        )
    )
    assert engine._state.broker_stop_price == 0.0

    # (b) Broker that always raises -> engine records error, does not crash.
    def _bad_modify(**kwargs):
        raise RuntimeError("boom")

    client_bad = SimpleNamespace(modify_position_stop_loss=_bad_modify)
    asyncio.run(
        engine._push_trailing_stop_to_broker(
            client_bad, side=+1, new_stop=100.2, entry_price=100.0
        )
    )
    assert "trailing_modify_failed" in engine._state.last_error
    first_ts = engine._state.broker_stop_last_push_ts
    assert first_ts > 0

    # (c) Working broker but within debounce window -> should be skipped.
    calls = []

    def _good_modify(**kwargs):
        calls.append(kwargs)
        return {"modified": True, "new_stop_price": kwargs["new_stop_price"]}

    client_good = SimpleNamespace(modify_position_stop_loss=_good_modify)
    asyncio.run(
        engine._push_trailing_stop_to_broker(
            client_good, side=+1, new_stop=100.3, entry_price=100.0
        )
    )
    assert calls == []  # debounced

    # (d) After clearing the debounce, a real advance should push through.
    engine._state.broker_stop_last_push_ts = time.time() - 5.0
    asyncio.run(
        engine._push_trailing_stop_to_broker(
            client_good, side=+1, new_stop=100.5, entry_price=100.0
        )
    )
    assert len(calls) == 1
    assert engine._state.broker_stop_price == pytest.approx(100.5)

    # (e) A near-identical follow-up (< 0.05% delta) must be skipped even
    #     after the debounce window has elapsed \u2014 prevents modify storms.
    engine._state.broker_stop_last_push_ts = time.time() - 5.0
    asyncio.run(
        engine._push_trailing_stop_to_broker(
            client_good, side=+1, new_stop=100.5001, entry_price=100.0
        )
    )
    assert len(calls) == 1  # still just the one push

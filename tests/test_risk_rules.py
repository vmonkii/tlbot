"""Risk-rule tests: daily loss limit, daily target, daily trade cap, loss-streak
pause, no averaging into losers, trailing stops that never loosen, sizing sanity.

No network, no real broker, no real database.
"""
from __future__ import annotations

import asyncio
import math
import time
import types

import pytest

from bot.allout import AllOutScanner, PaperTrade
from bot.engine import UserTradingEngine
from bot.margin import (
    cap_qty_by_margin,
    resolve_daily_limit,
    resolve_daily_target,
    resolve_risk_usd,
)
from bot.models import StrategySettings, UserConfig
from bot.sizing import size_for_risk
from bot.strategy import StrategySignal


# --------------------------------------------------------------------- helpers

def _settings(**overrides) -> StrategySettings:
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
    for key, value in overrides.items():
        setattr(st, key, value)
    return st


class _FakeStore:
    def __init__(self, cfg: UserConfig):
        import tempfile
        from pathlib import Path
        self._cfg = cfg
        # Isolate the brain DB per test: the default ./data/brain.db is shared
        # machine state and can already hold today's live/test trades.
        self._db_path = str(Path(tempfile.mkdtemp()) / "bot.db")

    def get_user_config(self, _uid):
        return self._cfg

    def save_user_config(self, _uid, _cfg):
        return None


class _FakeClient:
    """Minimal broker stub: records orders, keeps one open position."""

    def __init__(self, position=None):
        self.position = position
        self.orders: list[dict] = []
        self.closes = 0

    def get_open_position(self, account_id=None, symbol=None):
        return self.position

    def place_market_order(self, **kwargs):
        self.orders.append(kwargs)
        side = kwargs.get("side")
        if side in ("buy", "sell"):
            self.position = {
                "side": side,
                "qty": kwargs.get("quantity", 1.0),
                "entry_price": 6000.0,
            }
        return {"ok": True}

    def close_symbol_position(self, account_id=None, symbol=None):
        self.closes += 1
        self.position = None
        return {"ok": True}


def _make_engine(**overrides) -> UserTradingEngine:
    st = _settings(**overrides)
    cfg = UserConfig(broker="tradelocker", credentials={}, strategy=st)
    cfg.account_id = "1"
    cfg.account_spec = "demo"
    eng = UserTradingEngine(1, cfg, _FakeStore(cfg))  # type: ignore[arg-type]
    eng._last_price = 6000.0
    eng._cached_account_balance = 10000.0
    eng._cached_equity = 10000.0
    eng._reset_daily_if_needed()  # same state the run loop sets before entries
    return eng


class _FakeBrain:
    def __init__(self):
        self.trades: list[dict] = []
        self.totals = (0.0, 0.0, 0, 0.0)

    def paper_totals(self, user_id, day_start, scope="sim"):
        return self.totals

    def record_trade(self, **kwargs):
        self.trades.append(kwargs)
        return len(self.trades)

    def _settings_cached(self, uid):
        return {}


def _make_scanner(**overrides) -> AllOutScanner:
    st = _settings(symbol="BTCUSDT", asset_class="crypto", **overrides)
    cfg = UserConfig(broker="crypto_paper", credentials={}, strategy=st)
    cfg.account_id = "1"
    cfg.account_spec = "demo"
    brain = _FakeBrain()
    return AllOutScanner(
        1, cfg, brain, {"exec": "paper", "scope": "market", "timeframes": [5]},
    )


def _paper(symbol="BTCUSDT", side=1, entry=100.0, stop=90.0, qty=1.0, cost=1.0) -> PaperTrade:
    return PaperTrade(
        symbol, "ronin_trinity", 15, side, entry, stop, None, qty, cost,
        1.0, abs(entry - stop) * qty, 1.0, 1.0, time.time(), 0.7, "test", False,
    )


# ------------------------------------------------------- pure risk helpers

def test_resolve_daily_limit_modes():
    s = types.SimpleNamespace(daily_loss_mode="legacy", daily_loss_value=0.0, max_daily_loss=300.0)
    assert resolve_daily_limit(10000.0, s) == 300.0

    s.daily_loss_mode = "auto"
    assert resolve_daily_limit(10000.0, s) == pytest.approx(300.0)  # 3% of equity

    s.daily_loss_mode, s.daily_loss_value = "usd", 50.0
    assert resolve_daily_limit(10000.0, s) == 50.0

    s.daily_loss_mode, s.daily_loss_value = "pct", 2.0
    assert resolve_daily_limit(10000.0, s) == pytest.approx(200.0)

    s.daily_loss_mode, s.daily_loss_value = "off", 0.0
    assert resolve_daily_limit(10000.0, s) == 300.0  # falls back to legacy max_daily_loss


def test_resolve_daily_target_modes():
    s = types.SimpleNamespace(daily_target_mode="off", daily_target_value=0.0)
    assert resolve_daily_target(10000.0, s) == 0.0

    s.daily_target_mode, s.daily_target_value = "usd", 250.0
    assert resolve_daily_target(10000.0, s) == 250.0

    s.daily_target_mode, s.daily_target_value = "pct", 2.0
    assert resolve_daily_target(10000.0, s) == pytest.approx(200.0)
    assert resolve_daily_target(None, s) == 0.0


def test_resolve_risk_usd_auto_halves_after_half_daily_loss():
    s = types.SimpleNamespace(risk_mode="auto", risk_value=0.0,
                              daily_loss_mode="auto", daily_loss_value=0.0, max_daily_loss=0.0)
    assert resolve_risk_usd(10000.0, s, day_net=0.0) == pytest.approx(100.0)       # 1%
    assert resolve_risk_usd(10000.0, s, day_net=-100.0) == pytest.approx(100.0)  # below half of 300
    assert resolve_risk_usd(10000.0, s, day_net=-150.0) == pytest.approx(50.0)   # halved
    assert resolve_risk_usd(10000.0, s, day_net=-500.0) == pytest.approx(50.0)

    s.risk_mode, s.risk_value = "usd", 25.0
    assert resolve_risk_usd(10000.0, s, day_net=-500.0) == 25.0
    s.risk_mode, s.risk_value = "pct", 2.0
    assert resolve_risk_usd(10000.0, s, day_net=-500.0) == pytest.approx(200.0)


def test_size_for_risk_and_margin_sanity():
    spec = {"value_per_point": 5.0, "step": 1.0, "min": 1.0, "max": 0.0}
    assert size_for_risk(100.0, 6000.0, 5990.0, spec) == pytest.approx(2.0)
    assert size_for_risk(10.0, 6000.0, 5990.0, spec) == pytest.approx(1.0)  # broker minimum
    assert size_for_risk(1000.0, 6000.0, 5990.0, {**spec, "max": 3.0}) == pytest.approx(3.0)
    assert size_for_risk(100.0, 6000.0, 5990.0, {**spec, "step": 0.0}) == 0.0
    assert size_for_risk(0.0, 6000.0, 5990.0, spec) == 0.0
    assert size_for_risk(float("nan"), 6000.0, 5990.0, spec) == 0.0
    assert size_for_risk(100.0, float("nan"), 5990.0, spec) == 0.0
    assert size_for_risk(100.0, 6000.0, 5990.0, {"value_per_point": 5.0}) == 0.0

    # Margin cap never lets requested size exceed the free-margin room.
    assert cap_qty_by_margin(10.0, available=100.0, mpu=50.0) == 1.0
    assert cap_qty_by_margin(10.0, available=0.0, mpu=50.0) == 0.0
    assert cap_qty_by_margin(10.0, available=None, mpu=50.0) == 10.0


# ------------------------------------------------------- engine risk gates

def test_engine_daily_loss_blocks_entry_but_not_exit():
    eng = _make_engine(daily_loss_mode="usd", daily_loss_value=100.0)
    eng._state.daily_realized_pnl = -150.0
    client = _FakeClient()
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []
    assert eng._state.position_side == 0
    assert "Daily loss limit" in eng._last_skip_reason

    # An already-open position still exits on its stop while the limit is hit.
    eng._state.position_side = 1
    eng._state.position_qty = 1.0
    eng._state.entry_price = 6000.0
    eng._last_price = 5985.0
    eng._brain_note_entry(StrategySignal(), side=1, sl_price=5990.0, quantity=1.0)
    client2 = _FakeClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0})
    asyncio.run(eng._handle_position(client2, StrategySignal()))
    assert client2.closes == 1
    assert eng._state.position_side == 0
    assert eng._state.daily_realized_pnl < -150.0  # loss booked, limit stays hit


def test_engine_daily_target_blocks_entry():
    eng = _make_engine(daily_target_mode="usd", daily_target_value=100.0)
    eng._state.daily_realized_pnl = 120.0
    client = _FakeClient()
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []
    assert "Daily profit target" in eng._last_skip_reason

    # Percentage target behaves the same.
    eng2 = _make_engine(daily_target_mode="pct", daily_target_value=1.0)
    eng2._state.daily_realized_pnl = 150.0  # 1% of 10,000 = 100
    client2 = _FakeClient()
    asyncio.run(eng2._handle_entry(client2, StrategySignal(entry_signal=1)))
    assert client2.orders == []
    assert "Daily profit target" in eng2._last_skip_reason


def test_engine_daily_trade_cap_and_utc_reset():
    eng = _make_engine(max_trades_per_day=2, max_daily_loss=500.0)
    eng._state.trade_count = 2
    client = _FakeClient()
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []
    assert "Daily trade limit" in eng._last_skip_reason

    # Simulate a stored state from a previous trading day: all daily counters reset.
    eng._state.utc_day = "2000-01-01"
    eng._state.trade_count = 2
    eng._state.daily_realized_pnl = -400.0
    eng._state.daily_fees = 25.0
    eng._state.fee_blocked = 7
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert eng._state.trade_count == 1
    assert eng._state.daily_realized_pnl == 0.0
    assert eng._state.daily_fees == 0.0
    assert eng._state.fee_blocked == 0
    assert len(client.orders) == 1


def test_engine_loss_streak_pause_blocks_then_win_clears():
    eng = _make_engine(loss_streak_pause=2, loss_streak_pause_minutes=60)
    for _ in range(2):
        eng._brain_note_entry(StrategySignal(), side=1, sl_price=5990.0, quantity=1.0)
        eng._brain_note_close(gross_pnl=-10.0, fees=1.0, reason="stop_loss")
    assert eng._loss_streak == 2
    assert eng._loss_pause_reason() != ""

    client = _FakeClient()
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []
    assert "Loss-streak pause" in eng._last_skip_reason

    # A win resets the streak and lifts the pause.
    eng._brain_note_entry(StrategySignal(), side=1, sl_price=5990.0, quantity=1.0)
    eng._brain_note_close(gross_pnl=50.0, fees=1.0, reason="take_profit")
    assert eng._loss_streak == 0
    assert eng._loss_pause_reason() == ""
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert len(client.orders) == 1


def test_engine_loss_streak_pause_zero_minutes_lasts_until_utc_midnight():
    eng = _make_engine(loss_streak_pause=1, loss_streak_pause_minutes=0)
    eng._brain_note_entry(StrategySignal(), side=1, sl_price=5990.0, quantity=1.0)
    eng._brain_note_close(gross_pnl=-10.0, fees=1.0, reason="stop_loss")
    assert eng._loss_pause_reason() != ""
    client = _FakeClient()
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []
    # A new trading day (15:00 MST) clears the pause.
    eng._state.utc_day = "2000-01-01"
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert len(client.orders) == 1


def test_engine_never_averages_into_a_losing_position():
    eng = _make_engine()
    eng._state.position_side = 1
    eng._state.position_qty = 1.0
    eng._state.entry_price = 6000.0
    eng._last_price = 5970.0  # losing long
    eng._brain_note_entry(StrategySignal(), side=1, sl_price=5990.0, quantity=1.0)
    client = _FakeClient(position={"side": "buy", "qty": 1.0, "entry_price": 6000.0})
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=1)))
    assert client.orders == []  # same-side signal never adds to the position
    assert eng._state.position_qty == 1.0

    # Opposite signal closes the loser, but a daily loss limit blocks the flip entry.
    eng._config.strategy.daily_loss_mode = "usd"
    eng._config.strategy.daily_loss_value = 10.0
    eng._state.daily_realized_pnl = -100.0
    asyncio.run(eng._handle_entry(client, StrategySignal(entry_signal=-1)))
    assert eng._state.position_side == 0
    assert client.orders == []  # only the close happened, no new entry


def test_engine_trailing_stop_never_moves_backwards():
    eng = _make_engine(stop_loss_points=0.0, take_profit_points=0.0, trailing_stop_points=10.0)
    eng._state.position_side = 1
    eng._state.position_qty = 1.0
    eng._state.entry_price = 6000.0
    client = _FakeClient()

    eng._last_price = 6030.0
    asyncio.run(eng._handle_position(client, StrategySignal()))
    assert eng._state.trailing_stop_price == pytest.approx(6020.0)

    eng._last_price = 6025.0  # pullback, still above the trail: no loosening
    asyncio.run(eng._handle_position(client, StrategySignal()))
    assert eng._state.trailing_stop_price == pytest.approx(6020.0)

    eng._last_price = 6028.0
    asyncio.run(eng._handle_position(client, StrategySignal()))
    assert eng._state.trailing_stop_price == pytest.approx(6020.0)

    # Short side: the trail only moves down.
    eng2 = _make_engine(stop_loss_points=0.0, take_profit_points=0.0, trailing_stop_points=10.0)
    eng2._state.position_side = -1
    eng2._state.position_qty = 1.0
    eng2._state.entry_price = 6000.0
    eng2._last_price = 5970.0
    asyncio.run(eng2._handle_position(client, StrategySignal()))
    assert eng2._state.trailing_stop_price == pytest.approx(5980.0)
    eng2._last_price = 5975.0
    asyncio.run(eng2._handle_position(client, StrategySignal()))
    assert eng2._state.trailing_stop_price == pytest.approx(5980.0)


# ------------------------------------------------------- AllOut risk gates

def test_allout_tick_blocks_on_daily_loss_target_and_trade_cap():
    sc = _make_scanner(max_trades_per_day=2, max_daily_loss=300.0)
    now = time.time()

    sc.count = 2
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily trade limit reached (resets at 15:00 MST)."

    sc.count = 0
    sc.config.strategy.daily_loss_mode = "usd"
    sc.config.strategy.daily_loss_value = 100.0
    sc.net = -150.0
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily loss limit reached (resets at 15:00 MST)."

    sc.net = 250.0
    sc.config.strategy.daily_loss_mode = "legacy"
    sc.config.strategy.max_daily_loss = 0.0
    sc.config.strategy.daily_target_mode = "usd"
    sc.config.strategy.daily_target_value = 100.0
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily profit target reached (resets at 15:00 MST)."

    # New trading day (15:00 MST): counters and limits come back from the ledger reset.
    sc._reset_day(now + 86400)
    assert sc.count == 0 and sc.net == 0.0
    assert sc._loss_pause_until == 0.0 and sc._loss_streak == 0


def test_allout_loss_streak_and_take_chart_gates():
    sc = _make_scanner(max_trades_per_day=2, loss_streak_pause=2, loss_streak_pause_minutes=30)
    now = time.time()

    asyncio.run(sc._book(_install_scanner_trade(sc), 95.0, now, "stop"))
    asyncio.run(sc._book(_install_scanner_trade(sc), 95.0, now, "stop"))
    assert sc._loss_streak == 2
    assert sc._loss_pause_reason(now) != ""

    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip.startswith("Loss-streak pause")

    # _take_chart gates before it ever asks for a quote.
    assert asyncio.run(sc._take_chart(None, "BTCUSDT", 1, 100.0, 2.0, "test")).startswith("Loss-streak pause")
    sc._loss_pause_until = 0.0
    sc.count = 2
    assert asyncio.run(sc._take_chart(None, "BTCUSDT", 1, 100.0, 2.0, "test")) == "daily trade limit reached."
    sc.count = 0
    sc.config.strategy.daily_target_mode = "usd"
    sc.config.strategy.daily_target_value = 50.0
    sc.net = 100.0
    assert asyncio.run(sc._take_chart(None, "BTCUSDT", 1, 100.0, 2.0, "test")) == "daily profit target reached."


def test_take_chart_rule_trades_bypass_daily_caps_loss_pause_cooldown_and_slippage(monkeypatch):
    sc = _make_scanner(max_trades_per_day=2, loss_streak_pause=2, loss_streak_pause_minutes=30,
                       daily_target_mode="usd", daily_target_value=10.0)
    now = time.time()
    sc.markets = {"NAS100": None, "SPX500": None}
    sc.count = 5
    sc.net = 1_000_000.0
    sc._loss_pause_until = now + 3600
    sc.positions["SPX500"] = _paper(symbol="SPX500", side=-1)

    from bot import discovery
    monkeypatch.setattr(discovery, "same_day_big_loss_plan",
                        lambda *a, **k: {"active": True, "reason": "cooldown"})
    monkeypatch.setattr(discovery, "slippage_plan",
                        lambda *a, **k: {"action": "pause", "reason": "slippage pause"})

    class _ReachedQuote(Exception):
        pass

    async def fake_closed(symbol):
        return False

    async def fake_quote(client, symbol):
        raise _ReachedQuote()

    sc._market_closed_now = fake_closed
    sc._quote = fake_quote
    label = "chart NAS100 rsi2_5m_22_24 5m"
    with pytest.raises(_ReachedQuote):
        asyncio.run(sc._take_chart(None, "NAS100", 1, 20.0, 2.0, label, tf=300))


def _install_scanner_trade(sc: AllOutScanner, side: int = 1, entry: float = 100.0, stop: float = 90.0) -> PaperTrade:
    p = _paper(symbol="BTCUSDT", side=side, entry=entry, stop=stop)
    sc.positions[p.symbol] = p
    return p


def test_allout_win_clears_loss_streak_and_blocks_adding_to_open_position():
    sc = _make_scanner(loss_streak_pause=1, loss_streak_pause_minutes=60)
    now = time.time()
    asyncio.run(sc._book(_install_scanner_trade(sc), 95.0, now, "stop"))
    assert sc._loss_pause_until > now

    p = _install_scanner_trade(sc)
    asyncio.run(sc._book(p, 120.0, now + 1, "target"))
    assert sc._loss_streak == 0
    assert sc._loss_pause_until == 0.0

    # _open_real refuses to add to a position that is already on the account.
    sc._client = types.SimpleNamespace(
        get_open_position=lambda account_id=None, symbol=None: {
            "side": "buy", "qty": 1.0, "entry_price": 100.0,
        }
    )
    trade = _paper()
    out = asyncio.run(sc._open_real(trade, 100.0, now))
    assert out is None
    assert "already on this account" in sc.skip


def test_allout_trail_only_tightens():
    sc = _make_scanner()
    p = _paper(side=1, entry=100.0, stop=95.0)
    p.trail, p.best = 5.0, 100.0
    sc._trail(p, 110.0)
    assert p.stop == pytest.approx(105.0)
    sc._trail(p, 104.0)  # best stays 110, candidate 105 is not lower
    assert p.stop == pytest.approx(105.0)
    sc._trail(p, 112.0)
    assert p.stop == pytest.approx(107.0)

    q = _paper(side=-1, entry=100.0, stop=105.0)
    q.trail, q.best = 5.0, 100.0
    sc._trail(q, 90.0)
    assert q.stop == pytest.approx(95.0)
    sc._trail(q, 96.0)  # best stays 90, candidate 95 is not higher
    assert q.stop == pytest.approx(95.0)
    sc._trail(q, 88.0)
    assert q.stop == pytest.approx(93.0)


def test_allout_daily_trade_cap_resets_with_day_and_live_counter():
    sc = _make_scanner(max_trades_per_day=2)
    now = time.time()
    # Fake ledger reports 5 trades today for the active scope after a restart.
    sc.brain.totals = (0.0, 0.0, 5, 0.0)
    sc._reset_day(now + 86400)  # next day: counts come from the ledger (5)
    assert sc.count == 5
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now + 86400))
    assert sc.skip == "Daily trade limit reached (resets at 15:00 MST)."

    # Next trading day the ledger reports 0 trades.
    sc.brain.totals = (0.0, 0.0, 0, 0.0)
    sc._reset_day(now + 2 * 86400)
    assert sc.count == 0


def test_allout_risk_caps_still_block_when_another_slot_is_open():
    now = time.time()
    sc = _make_scanner(max_trades_per_day=2, daily_loss_mode="usd", daily_loss_value=100.0)
    sc.positions["ETHUSDT"] = _paper(symbol="ETHUSDT")
    sc.count = 2
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily trade limit reached (resets at 15:00 MST)."

    sc.count = 0
    sc.positions["ETHUSDT"] = _paper(symbol="ETHUSDT")
    sc.net = -150.0
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily loss limit reached (resets at 15:00 MST)."
    # The open slot was never closed or changed by the entry gate.
    assert sc.positions["ETHUSDT"].symbol == "ETHUSDT"

    sc.net = 250.0
    sc.config.strategy.daily_loss_mode = "legacy"
    sc.config.strategy.daily_target_mode = "usd"
    sc.config.strategy.daily_target_value = 100.0
    sc.positions["ETHUSDT"] = _paper(symbol="ETHUSDT")
    asyncio.run(sc._tick("BTCUSDT", 50000.0, now))
    assert sc.skip == "Daily profit target reached (resets at 15:00 MST)."

    sc2 = _make_scanner(max_trades_per_session=1)
    sc2.positions["ETHUSDT"] = _paper(symbol="ETHUSDT")
    sc2.count = 1
    asyncio.run(sc2._tick("BTCUSDT", 50000.0, now))
    assert sc2.skip == "Session trade limit reached (resets at 15:00 MST)."

    sc3 = _make_scanner(loss_streak_pause=2, loss_streak_pause_minutes=30)
    sc3._loss_pause_until = now + 600
    sc3.positions["ETHUSDT"] = _paper(symbol="ETHUSDT")
    asyncio.run(sc3._tick("BTCUSDT", 50000.0, now))
    assert sc3.skip.startswith("Loss-streak pause")

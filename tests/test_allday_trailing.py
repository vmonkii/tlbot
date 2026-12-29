"""Tests for all-day setups, R trailing exits and trailing unit parsing."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from bot.allout import AllOutScanner, resolve_execution
from bot.brain import Brain
from bot.models import StrategySettings, UserConfig
from bot.strategy import ScalpStrategy, StrategySignal, _desk_close_signal
from bot.telegram_app import STRATEGY_PRESETS, TelegramTradingBot
from bot.trailing import resolve_trailing


def _ts(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()


def test_allday_signals_fire_without_session_window():
    st = StrategySettings(timeframe_seconds=300)
    base = [100 + i * 0.02 for i in range(200)]
    # False sweep long: prior 20 closes at 105, sweep to 104.8, reclaim 105.6.
    sweep = base + [105.0] * 20 + [104.8, 105.6]
    for hh in (3, 15, 20):
        sig = _desk_close_signal("false_sweep_reversal", sweep, 1.0, _ts(2026, 12, 17, hh, 0), st)
        assert sig is not None and sig[0] == 1 and sig[2] is None
        assert sig[1] < sweep[-1]

    base2 = [100 + i * 0.01 for i in range(210)]
    # Inverse FVG long: bear gap 104/102/100, invert above 104, retest and turn up.
    ifvg = base2 + [104, 102, 100, 100.5, 100.8, 106, 105.5, 102.5, 103.5]
    sig = _desk_close_signal("ifvg_inversion", ifvg, 1.0, _ts(2026, 12, 17, 3, 0), st)
    assert sig is not None and sig[0] == 1 and sig[2] is None
    assert "Inverse FVG long" in sig[3]

    # Inverse order block long: down impulse from 101.5, block at 101.5/100,
    # close above the block, then retest and turn up.
    base3 = [100.0] * 210
    iob = base3 + [101.5, 100, 99, 98, 98.5, 99, 102, 101.4, 100.8, 101.5]
    sig = _desk_close_signal("iob_inversion", iob, 1.0, _ts(2026, 12, 17, 20, 0), st)
    assert sig is not None and sig[0] == 1 and sig[2] is None
    assert "Inverse order block long" in sig[3]


def test_trail_fields_max_hold_and_preset():
    for mode in ("false_sweep_reversal", "ifvg_inversion", "iob_inversion", "ny_orb_1m_trail"):
        preset = STRATEGY_PRESETS[mode]
        assert preset["trailing_mode"] == "r"
        assert preset["trailing_value"] == 0.8
        assert preset["trailing_activation_value"] == 1.0
        assert preset["max_trades_per_day"] >= 1
        assert preset["loss_streak_pause"] == 0
        assert preset["take_profit_points"] == 0.0
    assert STRATEGY_PRESETS["false_sweep_reversal"]["timeframe_seconds"] == 300
    assert STRATEGY_PRESETS["ny_orb_1m_trail"]["timeframe_seconds"] == 60

    base = [100 + i * 0.02 for i in range(200)]
    seed = base + [105.0] * 20 + [104.8, 105.6]
    strat = ScalpStrategy(StrategySettings(strategy_mode="false_sweep_reversal",
                                           timeframe_seconds=300, stop_loss_points=0,
                                           take_profit_points=0))
    assert strat.seed(seed) == len(seed)
    ts = _ts(2026, 12, 17, 15, 0)
    sig = strat.update_modes(105.7, ("false_sweep_reversal",), event_timestamp=ts,
                             once_per_bucket=True)["false_sweep_reversal"]
    assert sig.entry_signal == 1 and sig.target_price is None and sig.trail_only
    risk = abs(105.7 - sig.estimated_stop_price)
    assert abs(sig.trail_distance - 0.8 * risk) < 1e-9
    assert abs(sig.trail_activation - risk) < 1e-9
    assert sig.exit_now is False
    later = strat.update_modes(105.8, ("false_sweep_reversal",),
                               event_timestamp=ts + 37 * 300,
                               once_per_bucket=True)["false_sweep_reversal"]
    assert later.exit_now is True
    assert later.trail_distance is not None and later.trail_only


def test_trailing_units_and_parser():
    st = StrategySettings(trailing_mode="r", trailing_value=0.8,
                          trailing_activation_mode="r", trailing_activation_value=1.0,
                          trailing_lock_mode="points", trailing_lock_value=0.0,
                          trailing_lock_in_points=0.0)
    trail, act, lock = resolve_trailing(st, symbol="ES", entry_price=100.0, stop_price=95.0)
    assert trail == 4.0 and act == 5.0 and lock == 0.0

    st2 = StrategySettings(trailing_mode="percent", trailing_value=0.5,
                           trailing_activation_mode="atr", trailing_activation_value=1.5,
                           trailing_lock_mode="points", trailing_lock_value=0.0,
                           trailing_lock_in_points=0.0)
    trail, act, _ = resolve_trailing(st2, symbol="ES", entry_price=100.0, stop_price=95.0, atr=2.0)
    assert abs(trail - 0.5) < 1e-9 and abs(act - 3.0) < 1e-9

    parse = TelegramTradingBot._parse_trail_token
    assert parse("8") == ("points", 8.0)
    assert parse("0.5%") == ("percent", 0.5)
    assert parse("1.5atr") == ("atr", 1.5)
    assert parse("r:0.8") == ("r", 0.8)
    assert parse("1r") == ("r", 1.0)
    assert parse("off") == ("points", 0.0)


def test_allout_uses_dynamic_r_trail_and_no_fixed_target(monkeypatch):
    from bot import live_validation

    # No fresh replay stored for this test: the entry gate stays open.
    monkeypatch.setattr(live_validation, "fresh_check", lambda *a, **k: None)

    class _FakeEngine:
        def update_settings(self, st):
            pass

        def bars_ready(self):
            return 260

        def update_modes(self, price, modes, event_timestamp=None, once_per_bucket=False):
            return {"false_sweep_reversal": StrategySignal(
                entry_signal=1, estimated_stop_price=price - 2.0, target_price=None,
                trail_distance=1.6, trail_activation=2.0, trail_lock_in=0.0,
                trail_only=True, atr=1.0, note="test")}

        def seed(self, closes):
            pass

    cfg = UserConfig(broker="tradelocker")
    cfg.strategy.symbol = "XAUUSD"
    cfg.strategy.strategy_mode = "false_sweep_reversal"
    cfg.strategy.asset_class = "metals"
    cfg.strategy.take_profit_points = 0.0
    settings = {"exec": "paper", "scope": "market",
                "setups": ["false_sweep_reversal"], "style": "all"}
    sc = AllOutScanner(1, cfg, Brain("/tmp/test_allday_trailing.db"), settings,
                       plan=resolve_execution(cfg, settings))
    assert sc.modes == ("false_sweep_reversal",) and sc.tfs == [300]
    sym = next(iter(sc.markets))
    sc._engines[(sym, 300)] = _FakeEngine()
    sc._client = object()
    asyncio.run(sc._tick(sym, 2000.0, time.time()))
    assert sym in sc.positions
    trade = sc.positions[sym]
    assert trade.target is None
    assert trade.trail > 0 and trade.activate > 0


def test_engine_trail_only_bracket_has_no_2r_target():
    from bot.engine import UserTradingEngine

    class _Store:
        def get_user_config(self, _uid):
            return None

        def save_user_config(self, _uid, _cfg):
            return None

    cfg = UserConfig(broker="tradelocker", credentials={})
    cfg.strategy.symbol = "ES"
    cfg.strategy.asset_class = "futures"
    cfg.strategy.stop_loss_points = 0.0
    cfg.strategy.take_profit_points = 0.0
    eng = UserTradingEngine(1, cfg, _Store())
    sig = StrategySignal(entry_signal=1, estimated_stop_price=95.0, target_price=None,
                         trail_distance=4.0, trail_activation=5.0, trail_only=True)
    sl, tp = eng._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=100.0)
    assert sl == 95.0 and tp is None

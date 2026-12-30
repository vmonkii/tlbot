"""User /settargets commands must win over model stops; exits must fit the mode."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.allout import bracket
from bot.engine import TREND_EXIT_MODES, UserTradingEngine
from bot.margin import resolve_daily_target
from bot.models import StrategySettings, UserConfig
from bot.strategy import StrategySignal


def make_engine(**overrides) -> UserTradingEngine:
    kw = {"symbol": "MESM6", "stop_loss_points": 10.0, "take_profit_points": 20.0,
          "timeframe_seconds": 3}
    kw.update(overrides)
    st = StrategySettings(**kw)
    return UserTradingEngine(1, UserConfig(strategy=st), None)


def test_user_targets_win_over_model_bracket():
    eng = make_engine()
    sig = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5030.0, atr=5.0)
    sl, tp = eng._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=5000.0)
    assert sl == 4990.0 and tp == 5020.0
    assert eng._model_sl == 4990.0 and eng._model_tp == 5020.0
    # short side mirrors
    sl_s, tp_s = eng._compute_entry_bracket(signal=sig, side=-1, entry_price_estimate=5000.0)
    assert sl_s == 5010.0 and tp_s == 4980.0


def test_model_bracket_used_when_user_points_are_zero():
    eng = make_engine(stop_loss_points=0.0, take_profit_points=0.0)
    sig = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5030.0, atr=5.0)
    sl, tp = eng._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=5000.0)
    assert sl == 4995.0 and tp == 5030.0
    # no model target -> 2R of the model stop
    sig2 = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=None, atr=5.0)
    sl2, tp2 = eng._compute_entry_bracket(signal=sig2, side=1, entry_price_estimate=5000.0)
    assert sl2 == 4995.0 and tp2 == 5010.0


def test_snapshot_uses_same_bracket():
    eng = make_engine()
    sig = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5030.0, atr=5.0)
    eng._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=5000.0)
    eng._state.position_side = 1
    eng._state.position_qty = 1.0
    eng._state.entry_price = 5000.0
    sl, tp, _ = eng._compute_sl_tp_prices()
    assert sl == 4990.0 and tp == 5020.0


def test_non_trend_mode_not_exited_by_supertrend_flip():
    assert "ronin_trinity" not in TREND_EXIT_MODES
    assert "bollinger_mean_revert" not in TREND_EXIT_MODES
    assert "ema_cross_sma_filter" in TREND_EXIT_MODES

    async def run(mode: str):
        eng = make_engine(strategy_mode=mode, stop_loss_points=0.0, take_profit_points=0.0)
        eng._state.position_side = 1
        eng._state.position_qty = 1.0
        eng._state.entry_price = 100.0
        eng._last_price = 101.0
        eng._close_position = AsyncMock(return_value=True)
        sig = StrategySignal(entry_signal=0, supertrend_direction=-1, supertrend_line=102.0, atr=1.0)
        await eng._handle_position(None, sig)
        return eng._close_position

    close = asyncio.run(run("ronin_trinity"))
    assert close.await_count == 0
    close = asyncio.run(run("ema_cross_sma_filter"))
    assert close.await_count == 1
    assert close.await_args.kwargs.get("reason") == "supertrend_flip"


def test_allout_bracket_honors_user_targets():
    sig = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5010.0, atr=5.0)
    stop, target = bracket(5000.0, 1, sig, 0.25, 0.0, 1.5, 0.0,
                           sl_points=10.0, tp_points=20.0, symbol="MESM6")
    assert stop == 4990.0 and target == 5020.0
    # zero user points -> model stop/target
    stop, target = bracket(5000.0, 1, sig, 0.25, 0.0, 1.5, 0.0,
                           sl_points=0.0, tp_points=0.0, symbol="MESM6")
    assert stop == 4995.0 and target == 5010.0
    # crypto points scale: 12 pts = 0.6% of 60000 = 360
    sig_c = StrategySignal(entry_signal=1, estimated_stop_price=59000.0, target_price=None, atr=200.0)
    stop, target = bracket(60000.0, 1, sig_c, 0.5, 0.0, 1.5, 0.0,
                           sl_points=12.0, tp_points=24.0, symbol="BTCUSDT")
    assert stop == 59640.0 and target == 60720.0


def test_allout_bracket_enforces_fee_gate_and_rr_after_costs():
    from bot.allout import bracket
    from bot.strategy import StrategySignal

    # Target 6 pts cannot clear 1.5x a 5.0 round-trip cost (fee gate).
    sig = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5001.0, atr=5.0)
    assert bracket(5000.0, 1, sig, 0.25, 5.0, 1.5, 1.5, symbol="MESM6") is None

    # A setup's own target is taken whatever its R:R, as long as it pays the fees:
    # 0.4R (risk 5, reward 2) clears a 0.1 cost and its 1.5x fee gate.
    sig_small = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5002.0, atr=5.0)
    stop, target = bracket(5000.0, 1, sig_small, 0.25, 0.1, 1.5, 1.5, symbol="MESM6")
    assert stop == 4995.0 and target == 5002.0
    # Target below the round-trip cost is still refused (reward 0.25, cost 0.5).
    sig_tiny = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5000.05, atr=5.0)
    assert bracket(5000.0, 1, sig_tiny, 0.25, 0.5, 1.5, 0.0, symbol="MESM6") is None
    # Below the fee gate (1.5 x 0.5 = 0.75) is refused too.
    sig_nofee = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5000.5, atr=5.0)
    assert bracket(5000.0, 1, sig_nofee, 0.25, 0.5, 1.5, 1.5, symbol="MESM6") is None
    sig_ok = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5010.0, atr=5.0)
    stop, target = bracket(5000.0, 1, sig_ok, 0.25, 0.5, 1.5, 1.0, symbol="MESM6")
    assert stop == 4995.0 and target == 5010.0

    # Fallback target is sized so R:R after costs still meets min_rr.
    sig_fb = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=None, atr=5.0)
    stop, target = bracket(5000.0, 1, sig_fb, 0.25, 0.5, 2.0, 0.0, symbol="MESM6")
    assert stop == 4995.0 and target == 5011.5

    # Explicit /settargets points still win, but the fee gate still applies.
    sig_user = StrategySignal(entry_signal=1, estimated_stop_price=4995.0, target_price=5010.0, atr=5.0)
    assert bracket(5000.0, 1, sig_user, 0.25, 160.0, 1.5, 1.5,
                   sl_points=10.0, tp_points=20.0, symbol="MESM6") is None
    stop, target = bracket(5000.0, 1, sig_user, 0.25, 0.5, 1.5, 1.0,
                           sl_points=10.0, tp_points=20.0, symbol="MESM6")
    assert stop == 4990.0 and target == 5020.0


def test_scaled_risk_pct_risks_more_only_on_strong_setups():
    from types import SimpleNamespace
    from bot.allout import _scaled_risk_pct

    # Old flat config (min=max=plan risk) still climbs to 2x for a strong edge.
    flat = SimpleNamespace(risk_mode="pct", risk_value=1.25,
                           min_risk_percent=1.25, max_risk_percent=1.25)
    assert _scaled_risk_pct(flat, 0.5) == pytest.approx(0.625)
    assert _scaled_risk_pct(flat, 1.0) == pytest.approx(1.25)
    assert _scaled_risk_pct(flat, 3.0) == pytest.approx(2.5)
    # New range config: weak setups shrink, strong setups climb to the cap.
    ranged = SimpleNamespace(risk_mode="pct", risk_value=1.25,
                             min_risk_percent=0.31, max_risk_percent=2.5)
    assert _scaled_risk_pct(ranged, 0.5) == pytest.approx(0.625)
    assert _scaled_risk_pct(ranged, 2.0) == pytest.approx(1.875)
    assert _scaled_risk_pct(ranged, 3.0) == pytest.approx(2.5)


def test_flip_levels_respect_fee_gate_and_max_trail():
    from bot.allout import flip_levels
    from bot.models import StrategySettings
    from bot.strategy import StrategySignal

    sig = StrategySignal(entry_signal=1, atr=0.5)
    cfg = StrategySettings(flip_trail_atr=1.0, flip_max_trail_ticks=100.0)
    # Trail 0.5 is below gate 1.5*0.5=0.75 -> widened to 0.75 within the max trail.
    stop, trail = flip_levels(100.0, 1, sig, 0.01, 0.5, cfg, 1.5)
    assert trail == pytest.approx(0.75) and stop == pytest.approx(99.25)
    # Gate needs more than the max trail allows -> setup skipped.
    cfg_tight = StrategySettings(flip_trail_atr=1.0, flip_max_trail_ticks=40.0)
    assert flip_levels(100.0, 1, sig, 0.01, 1.0, cfg_tight, 1.5) is None


def test_resolve_daily_target():
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="usd", daily_target_value=500)) == 500.0
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="pct", daily_target_value=2)) == 200.0
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="off", daily_target_value=500)) == 0.0
    assert resolve_daily_target(10000.0, SimpleNamespace()) == 0.0

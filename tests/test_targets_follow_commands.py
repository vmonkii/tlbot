"""User /settargets commands must win over model stops; exits must fit the mode."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


def test_resolve_daily_target():
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="usd", daily_target_value=500)) == 500.0
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="pct", daily_target_value=2)) == 200.0
    assert resolve_daily_target(10000.0, SimpleNamespace(daily_target_mode="off", daily_target_value=500)) == 0.0
    assert resolve_daily_target(10000.0, SimpleNamespace()) == 0.0

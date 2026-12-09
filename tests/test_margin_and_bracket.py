"""Margin-aware sizing + timeframe-scaled SL/TP bracket tests."""
from __future__ import annotations

import math
import types

import pytest

from bot.engine import UserTradingEngine, _points_to_price_distance, _asset_class_for
from bot.models import StrategySettings, UserConfig, RuntimeState
from bot.strategy import StrategySignal


# --------------------------------------------------------------------- helpers


def _make_engine(symbol: str, timeframe_seconds: int = 3,
                 sl_points: float = 0.0, tp_points: float = 0.0) -> UserTradingEngine:
    settings = StrategySettings()
    settings.symbol = symbol
    settings.timeframe_seconds = timeframe_seconds
    settings.stop_loss_points = sl_points
    settings.take_profit_points = tp_points
    cfg = UserConfig(broker="tradelocker", credentials={}, strategy=settings)
    cfg.account_id = "1"
    cfg.account_spec = "demo"

    class _FakeStore:
        def get_user_config(self, _uid):
            return cfg

        def save_user_config(self, _uid, _cfg):
            return None

    eng = UserTradingEngine(1, cfg, _FakeStore())  # type: ignore[arg-type]
    eng._last_price = 6000.0
    return eng


# --------------------------------------------------------------------- tests


def test_bracket_timeframe_scaling_widens_with_bigger_tf():
    """A 5m bracket must be wider than a 3s bracket on the same symbol."""
    e_short = _make_engine("SPX500", timeframe_seconds=3)
    e_long = _make_engine("SPX500", timeframe_seconds=300)

    sig = StrategySignal()
    sl_short, tp_short = e_short._compute_entry_bracket(
        signal=sig, side=1, entry_price_estimate=6000.0
    )
    sl_long, tp_long = e_long._compute_entry_bracket(
        signal=sig, side=1, entry_price_estimate=6000.0
    )
    short_dist = 6000.0 - sl_short
    long_dist = 6000.0 - sl_long
    assert long_dist > short_dist > 0
    # Reward:risk ratio is positive on both
    assert tp_short > 6000.0 and tp_long > 6000.0


def test_bracket_buy_side_below_entry():
    e = _make_engine("BTCUSD", timeframe_seconds=60)
    sig = StrategySignal()
    sl, tp = e._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=60000.0)
    assert sl is not None and tp is not None
    assert sl < 60000.0 < tp


def test_bracket_sell_side_inverted():
    e = _make_engine("EURUSD", timeframe_seconds=60)
    sig = StrategySignal()
    sl, tp = e._compute_entry_bracket(signal=sig, side=-1, entry_price_estimate=1.10000)
    assert sl is not None and tp is not None
    assert tp < 1.10000 < sl


def test_bracket_min_distance_floor():
    """SL must be at least 5 ticks / 0.05% away to avoid spread clipping."""
    e = _make_engine("EURUSD", timeframe_seconds=1, sl_points=0.01)
    sig = StrategySignal()
    sl, _ = e._compute_entry_bracket(signal=sig, side=1, entry_price_estimate=1.10000)
    # 0.05% of 1.10000 = 0.00055 (the floor)
    assert (1.10000 - sl) >= 0.00050


def test_clamp_quantity_preserves_zero():
    """Zero from quantity_for_risk must NOT be bumped to 0.01 anymore."""
    out = UserTradingEngine._clamp_quantity(
        candidate_quantity=0.0, base_quantity=0.10, max_multiplier=3.0
    )
    assert out == 0.0


def test_clamp_quantity_clamps_to_max():
    out = UserTradingEngine._clamp_quantity(
        candidate_quantity=10.0, base_quantity=1.0, max_multiplier=2.0
    )
    assert out == 2.0


def test_clamp_quantity_passes_through_normal():
    out = UserTradingEngine._clamp_quantity(
        candidate_quantity=0.5, base_quantity=1.0, max_multiplier=3.0
    )
    assert out == 0.5


def test_asset_class_resolution():
    assert _asset_class_for("SPX500") == "indices"
    assert _asset_class_for("BTCUSD") == "crypto"
    assert _asset_class_for("EURUSD") == "fx"
    assert _asset_class_for("MES") == "futures"


def test_points_to_price_scaling():
    # FX 10 points = 10 pips = 0.001 on EURUSD
    assert _points_to_price_distance(10.0, symbol="EURUSD", reference_price=1.10000) == pytest.approx(0.001, rel=0.01)
    # Indices use raw points
    assert _points_to_price_distance(10.0, symbol="SPX500", reference_price=6000.0) == 10.0

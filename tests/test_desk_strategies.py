"""Tests for the public desk strategies (research_desk_a/b/c/d)."""
from __future__ import annotations

from datetime import datetime, timezone

from bot import desk
from bot.desk_strategies import (
    DESK_STRATEGIES,
    LEAD_MODES,
    LIBRARY_MODES,
    RAPID_LEAD_MODES,
    RAPID_MODES,
    RAPID_PASSED_MODES,
    STRATEGIES,
    TRADER_LEAD_MODES,
    TRADER_MODES,
    get_strategy,
)
from bot.models import SUPPORTED_STRATEGY_MODES, StrategySettings
from bot.strategy import COH_MODE_PARAMS, ScalpStrategy, _desk_close_signal
from bot.telegram_app import (
    STRATEGY_MODE_NAMES,
    STRATEGY_PRESETS,
    _normalize_strategy_mode,
)


def _ts(y: int, m: int, d: int, hh: int, mm: int) -> float:
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()


def test_catalog_counts_and_modes():
    assert len(STRATEGIES) == 46
    assert len(LIBRARY_MODES) == 20
    assert len(LEAD_MODES) == 16
    assert len(RAPID_MODES) == 10
    assert set(LIBRARY_MODES) | set(LEAD_MODES) | set(RAPID_MODES) == set(STRATEGIES)
    assert len(TRADER_MODES) == 13 and len(TRADER_LEAD_MODES) == 8
    assert set(LIBRARY_MODES) <= set(SUPPORTED_STRATEGY_MODES)
    assert set(TRADER_LEAD_MODES) <= set(SUPPORTED_STRATEGY_MODES)
    assert not ((set(LEAD_MODES) - set(TRADER_LEAD_MODES)) & set(SUPPORTED_STRATEGY_MODES))
    for mode in LIBRARY_MODES:
        s = get_strategy(mode)
        assert s and s["status"] in ("library", "near_pass")
        assert s["metrics"]["trades"] > 0
        assert s["params"]
        assert s["source"] and s["rules"] and s["why"] and s["warnings"]
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode
    for mode in LEAD_MODES:
        s = get_strategy(mode)
        assert s and s["status"] == "lead"
        assert s["metrics"]["trades"] > 0
        assert s["warnings"]
        if mode in TRADER_LEAD_MODES:
            assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
            assert _normalize_strategy_mode(mode) == mode
            assert any("No exact public performance stats" in w for w in s["warnings"])
            assert any("Tested live proxy" in r for r in s["rules"])
    # Rapid setups: real sweep metrics, honest gate label (none reached PF 2.5 / 500+ trades).
    assert RAPID_PASSED_MODES == ()
    for mode in RAPID_MODES:
        s = get_strategy(mode)
        assert s and s["status"] == "rapid"
        assert s["metrics"]["trades"] > 0
        assert s["metrics"]["profit_factor"] > 0
        assert s["train"]["trades"] > 0 and s["test"]["trades"] > 0
        assert s["params"] and s["rules"] and s["why"] and s["warnings"]
        assert any("below the PF 2.5" in w or "far below the PF 2.5" in w for w in s["warnings"])
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode


def test_active_modes_and_card_markdown():
    modes, params = desk._active_modes()
    assert set(modes) == set(COH_MODE_PARAMS) | set(LIBRARY_MODES)
    assert not (set(TRADER_LEAD_MODES) & set(modes))
    for mode in LIBRARY_MODES:
        assert mode in params
        md = desk._desk_card_md("Q-9999", mode, get_strategy(mode))
        assert f"mode: {mode}" in md
        assert "## Warnings" in md and "## Rules" in md and "## Parameters" in md
        assert "trades:" in md and "win_rate:" in md


def test_desk_close_signal_short_input_is_safe():
    settings = StrategySettings(strategy_mode="orb15_breakout", timeframe_seconds=15)
    assert _desk_close_signal("orb15_breakout", [100.0], 1.0, _ts(2026, 12, 17, 14, 0), settings) is None
    for mode in tuple(dict.fromkeys(LIBRARY_MODES + TRADER_LEAD_MODES + RAPID_MODES)):
        assert _desk_close_signal(mode, [100.0, 100.1], 1.0, _ts(2026, 12, 17, 14, 0), settings) is None


def test_orb15_and_turn_of_month_signals():
    settings = StrategySettings(strategy_mode="orb15_breakout", timeframe_seconds=15)
    prices = [90.0] * 250 + [100.0, 101.0]
    sig = _desk_close_signal("orb15_breakout", prices, 1.0, _ts(2026, 12, 17, 14, 0), settings, orb=(99.0, 100.0))
    assert sig is not None and sig[0] == 1 and sig[1] == 99.0 and sig[2] > 101.0
    # Monday is skipped.
    assert _desk_close_signal("orb15_breakout", prices, 1.0, _ts(2026, 12, 14, 14, 0), settings, orb=(99.0, 100.0)) is None

    rising = [100.0 + 0.05 * i for i in range(250)]
    tom = _desk_close_signal("turn_of_month", rising, 1.0, _ts(2026, 12, 31, 15, 0), settings)
    assert tom is not None and tom[0] == 1
    assert _desk_close_signal("turn_of_month", rising, 1.0, _ts(2026, 12, 15, 15, 0), settings) is None


def test_morning_range_and_ibs_signals():
    settings = StrategySettings(strategy_mode="ath_morning_range_breakout", timeframe_seconds=15)
    falling = [110.0] * 250 + [99.0]
    sig = _desk_close_signal("ath_morning_range_breakout", falling, 1.0, _ts(2026, 12, 17, 12, 0),
                             settings, buch={6: (105.0, 100.0)})
    assert sig is not None and sig[0] == -1 and sig[1] == 105.0
    both = _desk_close_signal("ath_morning_range_both", falling, 1.0, _ts(2026, 12, 17, 12, 0),
                              settings, buch={4: (105.0, 100.0)})
    assert both is not None and both[0] == -1

    ibs = _desk_close_signal("ath_internal_bar_strength", [100.0, 100.2], 1.0,
                             _ts(2026, 12, 17, 20, 58), settings, rth=(110.0, 100.0))
    assert ibs is not None and ibs[0] == 1


def test_turnaround_tuesday_signal():
    settings = StrategySettings(strategy_mode="ath_turnaround_tuesday", timeframe_seconds=15)
    falling = [120.0 - 0.05 * i for i in range(250)]
    sig = _desk_close_signal("ath_turnaround_tuesday", falling, 1.0, _ts(2026, 12, 15, 14, 35), settings)
    assert sig is not None and sig[0] == 1
    assert _desk_close_signal("ath_turnaround_tuesday", falling, 1.0, _ts(2026, 12, 16, 14, 35), settings) is None


def test_rapid_close_signals_fire():
    settings = StrategySettings(strategy_mode="rapid_donchian_breakout", timeframe_seconds=15)
    base = [100.0 + 0.05 * i for i in range(230)]
    ts = _ts(2026, 12, 17, 14, 0)
    # Donchian: close breaks the prior 10-bar high above EMA200 -> long.
    don = _desk_close_signal("rapid_donchian_breakout", base + [base[-1] + 0.2], 1.0, ts, settings)
    assert don is not None and don[0] == 1
    # Sweep reclaim: prior bar sweeps the 5-bar low, current close back inside -> long.
    lo5 = min(base[-5:])
    swp = _desk_close_signal("rapid_sweep_reclaim", base + [lo5 - 0.3, lo5 + 0.2], 1.0, ts, settings)
    assert swp is not None and swp[0] == 1
    # RSI(2) scalp: sharp drop then an up close -> long.
    chop = [100.0 + 0.4 * ((-1) ** i) for i in range(30)] + [100.0, 90.0, 90.2]
    rsi_sig = _desk_close_signal("rapid_rsi2_scalp", chop, 1.0, ts, settings)
    assert rsi_sig is not None and rsi_sig[0] == 1
    # FX VWAP fade: z below -2.5 with turn up, target is the rolling mean (> entry).
    fx = [100.0 + 0.05 * i for i in range(120)]
    fx += [100.0, 100.0, 100.0, 99.0, 98.0, 98.2]
    vw = _desk_close_signal("rapid_fx_vwap_fade", fx, 1.0, ts, settings)
    assert vw is not None and vw[0] == 1 and vw[2] > vw[1]


def test_every_library_mode_runs_in_live_engine():
    for mode in tuple(dict.fromkeys(LIBRARY_MODES + TRADER_LEAD_MODES + RAPID_MODES)):
        strat = ScalpStrategy(StrategySettings(strategy_mode=mode, timeframe_seconds=15))
        ts0 = _ts(2026, 12, 17, 13, 30)
        for k in range(260):
            price = 100.0 + 0.02 * k + (0.5 if k % 7 == 0 else 0.0)
            sig = strat.update_modes(price, (mode,), event_timestamp=ts0 + k * 15, once_per_bucket=True)
            assert isinstance(sig, dict)

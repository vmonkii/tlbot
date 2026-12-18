"""Tests for the public desk strategies (research_desk_a/b/c/d)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from bot import desk
from bot.desk_strategies import (
    DESK_STRATEGIES,
    LEAD_MODES,
    LIBRARY_MODES,
    RAPID_LEAD_MODES,
    RAPID_MODES,
    RAPID_PASSED_MODES,
    RAPID_TIMEFRAMES,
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
    assert len(STRATEGIES) == 41
    assert len(LIBRARY_MODES) == 20
    assert len(LEAD_MODES) == 16
    assert len(RAPID_MODES) == 5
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
    # Rapid setups: only PF >= 1.0 setups on their live bar size; honest gate label.
    assert RAPID_PASSED_MODES == ()
    assert RAPID_LEAD_MODES == RAPID_MODES
    for mode in RAPID_MODES:
        s = get_strategy(mode)
        assert s and s["status"] == "rapid"
        assert s["metrics"]["trades"] > 0
        assert s["metrics"]["profit_factor"] >= 1.0
        assert s["train"]["trades"] > 0 and s["test"]["trades"] > 0
        assert s["params"] and s["rules"] and s["why"] and s["warnings"]
        assert any("below the PF 2.5" in w for w in s["warnings"])
        assert any(f"Live preset uses {s['timeframe']} bars" in w for w in s["warnings"])
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode
        expect_tf = {"5m": 300, "15m": 900}.get(s["timeframe"])
        assert expect_tf is not None
        assert s["timeframe"] == ("15m" if mode == "rapid_orb_ny" else "5m")
        assert RAPID_TIMEFRAMES[mode] == expect_tf
        assert STRATEGY_PRESETS[mode]["timeframe_seconds"] == expect_tf
    for gone in ("rapid_sweep_reclaim", "rapid_donchian_breakout", "rapid_macd_momentum",
                 "rapid_rsi_trend", "rapid_s15_vwap_fade"):
        assert gone not in STRATEGIES and gone not in STRATEGY_PRESETS
        assert gone not in STRATEGY_MODE_NAMES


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
    base = [100.0 + 0.05 * i for i in range(300)]
    ts = _ts(2026, 12, 17, 14, 0)
    # RSI(2) scalp: sharp drop then an up close -> long.
    chop = [100.0 + 0.4 * ((-1) ** i) for i in range(30)] + [100.0, 90.0, 90.2]
    rsi_sig = _desk_close_signal(
        "rapid_rsi2_scalp", chop, 1.0, ts,
        StrategySettings(strategy_mode="rapid_rsi2_scalp", timeframe_seconds=300))
    assert rsi_sig is not None and rsi_sig[0] == 1
    # VWAP z-fade: z below -1.5 with turn up and close still above EMA200 -> long.
    vw_sig = _desk_close_signal(
        "rapid_vwap_reversion", base + [112.0, 111.0, 110.8, 110.9, 111.2], 1.0, ts,
        StrategySettings(strategy_mode="rapid_vwap_reversion", timeframe_seconds=300))
    assert vw_sig is not None and vw_sig[0] == 1
    # Z-score scalp: 50-bar z below -2.5 with turn up -> long.
    z_sig = _desk_close_signal(
        "rapid_zscore_scalp", base + [105.0, 103.0, 102.0, 102.2], 1.0, ts,
        StrategySettings(strategy_mode="rapid_zscore_scalp", timeframe_seconds=300))
    assert z_sig is not None and z_sig[0] == 1
    # FX VWAP fade: z below -2.5 with turn up, target is the rolling mean (> entry).
    fx = [100.0 + 0.05 * i for i in range(120)]
    fx += [100.0, 100.0, 100.0, 99.0, 98.0, 98.2]
    fx_sig = _desk_close_signal(
        "rapid_fx_vwap_fade", fx, 1.0, ts,
        StrategySettings(strategy_mode="rapid_fx_vwap_fade", timeframe_seconds=300))
    assert fx_sig is not None and fx_sig[0] == 1 and fx_sig[2] > fx_sig[1]
    # NY ORB: break of the 30m range above EMA200 during the 10:00-11:00 ET window.
    orb_base = [80.0 + 0.05 * i for i in range(250)]
    hi = orb_base[-1]
    orb_sig = _desk_close_signal(
        "rapid_orb_ny", orb_base + [hi + 0.2], 1.0, _ts(2026, 12, 17, 15, 0),
        StrategySettings(strategy_mode="rapid_orb_ny", timeframe_seconds=900,
                         orb_range_min=30, asset_class="futures"),
        orb=(hi - 1.0, hi))
    assert orb_sig is not None and orb_sig[0] == 1


def test_rapid_cards_match_live_timeframe_research_results():
    data = json.loads((Path(__file__).resolve().parent.parent / "data"
                       / "rapid_research_results.json").read_text(encoding="utf-8"))
    mapping = {
        "rapid_orb_ny": ("futures", "orb"),
        "rapid_vwap_reversion": ("futures", "vwap_fade"),
        "rapid_fx_vwap_fade": ("fx", "vwap_fade"),
        "rapid_rsi2_scalp": ("futures", "rsi_scalp"),
        "rapid_zscore_scalp": ("futures", "zscalp"),
    }
    for mode, (scope, fam) in mapping.items():
        s = get_strategy(mode)
        m = data["scopes"][scope][fam]["top"][0]["per_timeframe"][s["timeframe"]]
        assert s["metrics"]["trades"] == m["all"]["trades"]
        assert abs(s["metrics"]["profit_factor"] - m["all"]["profit_factor"]) < 0.01
        assert s["train"]["trades"] == m["train"]["trades"]
        assert abs(s["train"]["profit_factor"] - m["train"]["profit_factor"]) < 0.01
        assert s["test"]["trades"] == m["test"]["trades"]
        assert abs(s["test"]["profit_factor"] - m["test"]["profit_factor"]) < 0.01


def test_rapid_history_is_seeded_at_preset_timeframe(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from bot import tradingview
    from bot.engine import UserTradingEngine

    st = StrategySettings(strategy_mode="rapid_fx_vwap_fade", timeframe_seconds=300)
    strat = ScalpStrategy(st)
    fake = SimpleNamespace(_config=SimpleNamespace(strategy=st), _strategy=strat,
                           _seed_signature=None)
    monkeypatch.setattr(tradingview, "history_closes", lambda *a, **k: [100.0] * 120)
    asyncio.run(UserTradingEngine._seed_rapid_history(fake, 101.0))
    assert strat.bars_ready() == 120
    assert abs(strat._prices[-1] - 101.0) < 1e-6
    # Wrong (seconds) timeframe must not seed or trade on untested bars.
    st2 = StrategySettings(strategy_mode="rapid_fx_vwap_fade", timeframe_seconds=15)
    strat2 = ScalpStrategy(st2)
    fake2 = SimpleNamespace(_config=SimpleNamespace(strategy=st2), _strategy=strat2,
                            _seed_signature=None)
    asyncio.run(UserTradingEngine._seed_rapid_history(fake2, 101.0))
    assert strat2.bars_ready() == 0


def test_every_library_mode_runs_in_live_engine():
    for mode in tuple(dict.fromkeys(LIBRARY_MODES + TRADER_LEAD_MODES + RAPID_MODES)):
        strat = ScalpStrategy(StrategySettings(strategy_mode=mode, timeframe_seconds=15))
        ts0 = _ts(2026, 12, 17, 13, 30)
        for k in range(260):
            price = 100.0 + 0.02 * k + (0.5 if k % 7 == 0 else 0.0)
            sig = strat.update_modes(price, (mode,), event_timestamp=ts0 + k * 15, once_per_bucket=True)
            assert isinstance(sig, dict)

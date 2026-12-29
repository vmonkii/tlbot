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
    assert len(STRATEGIES) == 49
    # All 49 cards are now live library strategies: the 17 old leads and 5
    # rapid setups were promoted instead of removed.
    assert len(LIBRARY_MODES) == 49
    assert len(LEAD_MODES) == 0
    assert len(RAPID_MODES) == 5
    assert set(LIBRARY_MODES) == set(STRATEGIES)
    assert set(RAPID_MODES) <= set(LIBRARY_MODES)
    assert len(TRADER_MODES) == 13 and len(TRADER_LEAD_MODES) == 0
    assert set(LIBRARY_MODES) == set(SUPPORTED_STRATEGY_MODES) - set(COH_MODE_PARAMS)
    assert set(TRADER_MODES) <= set(LIBRARY_MODES)
    assert not (set(LEAD_MODES) & set(SUPPORTED_STRATEGY_MODES))
    for mode in LIBRARY_MODES:
        s = get_strategy(mode)
        assert s and s["status"] in ("library", "near_pass")
        assert s["metrics"]["trades"] > 0
        assert s["params"]
        assert s["source"] and s["rules"] and s["why"] and s["warnings"]
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode
        assert StrategySettings.from_dict({"strategy_mode": mode}).strategy_mode == mode
    # Promoted trader/desk models keep their honest warnings and live proxies.
    for mode in TRADER_MODES:
        s = get_strategy(mode)
        assert s and s["status"] == "library"
        assert any("No exact public performance stats" in w for w in s["warnings"])
        assert s["rules"]
    # Rapid setups: only PF >= 1.0 setups kept, on their live bar size; now live
    # library strategies with an honest weak-edge warning (none passed 2.5 gate).
    assert RAPID_PASSED_MODES == ()
    assert RAPID_LEAD_MODES == RAPID_MODES
    for mode in RAPID_MODES:
        s = get_strategy(mode)
        assert s and s["status"] == "library"
        assert s["metrics"]["trades"] > 0
        assert s["train"]["trades"] > 0 and s["test"]["trades"] > 0
        assert s["warnings"] and s["warnings"][0].startswith("MEGA BACKTEST")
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
        assert "weak edge" in STRATEGY_MODE_NAMES[mode]
    for gone in ("rapid_sweep_reclaim", "rapid_donchian_breakout", "rapid_macd_momentum",
                 "rapid_rsi_trend", "rapid_s15_vwap_fade"):
        assert gone not in STRATEGIES and gone not in STRATEGY_PRESETS
        assert gone not in STRATEGY_MODE_NAMES


def test_promoted_research_cards_are_live_with_weak_warnings():
    from bot.desk_strategies import MODE_TIMEFRAMES
    from bot.telegram_app import TelegramTradingBot

    assert LEAD_MODES == ()
    assert TRADER_LEAD_MODES == ()
    assert RAPID_LEAD_MODES == RAPID_MODES
    expected_tf = {
        "pre_ny_range_fade": 300, "rsi2_15m_pullback": 900,
        "vwap_sd2_reversion": 300, "donchian20_trail": 900,
        "supertrend_ema200": 3600, "ath_friday_range_monday_short": 86400,
        "crypto_evening_drift": 3600, "last_half_hour": 300,
    }
    for mode, tf in expected_tf.items():
        info = get_strategy(mode)
        assert info and info["status"] == "library"
        assert MODE_TIMEFRAMES[mode] == tf
        assert STRATEGY_PRESETS[mode]["timeframe_seconds"] == tf
        assert info["warnings"]
        assert mode in LIBRARY_MODES
    for mode in TRADER_MODES:
        info = get_strategy(mode)
        assert info["status"] == "library"
        assert "research lead" not in " ".join(info["warnings"]).lower()
    for text in (TelegramTradingBot._rapid_menu_text(), TelegramTradingBot._traders_menu_text(),
                 TelegramTradingBot._library_menu_text()):
        assert "research lead" not in text.lower()
    assert "49" in TelegramTradingBot._library_menu_text()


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
    for mode in LIBRARY_MODES:
        assert _desk_close_signal(mode, [100.0, 100.1], 1.0, _ts(2026, 12, 17, 14, 0), settings) is None


def test_every_card_mode_is_selectable_and_handles_warm_input():
    assert set(STRATEGIES) <= set(SUPPORTED_STRATEGY_MODES)
    assert len(STRATEGIES) == len(LIBRARY_MODES) == 49
    settings = StrategySettings(strategy_mode="orb15_breakout", timeframe_seconds=15)
    warm = [100.0 + 0.05 * i + (0.4 if i % 11 == 0 else 0.0) for i in range(260)]
    for mode in STRATEGIES:
        assert mode in LIBRARY_MODES
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode
        sig = _desk_close_signal(mode, warm, 1.0, _ts(2026, 12, 17, 14, 0), settings)
        assert sig is None or (
            isinstance(sig, tuple) and len(sig) == 4 and sig[0] in (-1, 1)
            and isinstance(sig[1], (int, float)) and sig[1] > 0
            and (sig[2] is None or isinstance(sig[2], (int, float)))
            and isinstance(sig[3], str) and sig[3]
        )


def test_promoted_research_modes_fire_close_signals():
    from zoneinfo import ZoneInfo

    st = StrategySettings()
    # pre-NY range fade: sweep below the prior range then close back inside.
    pre = [90 + 0.05 * i for i in range(100)] + [108 + 0.4 * ((i % 4) - 1.5) for i in range(160)]
    sig = _desk_close_signal("pre_ny_range_fade", pre + [107.3, 107.9], 1.0,
                             _ts(2026, 12, 17, 14, 0), st)
    assert sig is not None and sig[0] == 1 and sig[3].startswith("Pre-NY range fade")

    # RSI(2) pullback: oversold RSI(4) with price still above EMA100.
    rsi_path = [100 + 0.05 * i for i in range(120)] + [105.5, 105.0, 104.7, 104.8]
    sig = _desk_close_signal("rsi2_15m_pullback", rsi_path, 0.5,
                             _ts(2026, 12, 17, 15, 0), st)
    assert sig is not None and sig[0] == 1 and "EMA100" in sig[3]

    # VWAP SD2 reversion: close below lower band then close back above.
    vwap_path = [100.0] * 100 + [99.0, 100.0]
    sig = _desk_close_signal("vwap_sd2_reversion", vwap_path, 1.0,
                             _ts(2026, 12, 17, 7, 0), st)
    assert sig is not None and sig[0] == 1 and "lower band" in sig[3]

    # Donchian 55 breakout in the 13:00-16:00 UTC session.
    sig = _desk_close_signal("donchian20_trail", [100 + 0.01 * i for i in range(60)] + [101.0], 1.0,
                             _ts(2026, 12, 17, 14, 0), st)
    assert sig is not None and sig[0] == 1 and sig[2] is None

    # Supertrend warm input is handled without error; a flip is trend-gated.
    st_path = [100 + 0.05 * i for i in range(250)] + [112, 110, 108, 106, 104, 102, 100, 98, 96]
    sig = _desk_close_signal("supertrend_ema200", st_path, 1.0,
                             _ts(2026, 12, 17, 14, 0), st)
    assert sig is None or sig[0] in (-1, 1)

    # Friday range Monday short: Monday's first RTH bar inside Friday's range.
    ts_mon = datetime(2026, 12, 21, 9, 35, tzinfo=ZoneInfo("America/New_York")).timestamp()
    sig = _desk_close_signal("ath_friday_range_monday_short", [100.0, 101.0], 10.0, ts_mon, st,
                             prev_rth=(105.0, 95.0), day_open=100.0)
    assert sig is not None and sig[0] == -1 and sig[2] < sig[1]

    # Crypto evening drift: long at 22:00 UTC.
    sig = _desk_close_signal("crypto_evening_drift", [100.0, 101.0], 1.0,
                             _ts(2026, 12, 17, 22, 0), st)
    assert sig is not None and sig[0] == 1 and "22:00 UTC" in sig[3]

    # Last-half-hour momentum: direction of the first half-hour at 15:30 ET.
    ts_l30 = datetime(2026, 12, 17, 15, 30, tzinfo=ZoneInfo("America/New_York")).timestamp()
    sig = _desk_close_signal("last_half_hour", [99.0, 101.0], 1.0, ts_l30, st, day_open=100.0)
    assert sig is not None and sig[0] == 1 and "15:30 ET" in sig[3]
    sig = _desk_close_signal("last_half_hour", [101.0, 99.0], 1.0, ts_l30, st, day_open=100.0)
    assert sig is not None and sig[0] == -1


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


def test_rapid_cards_match_mega_backtest_results():
    mega = json.loads((Path(__file__).resolve().parent.parent / "data"
                       / "mega_backtest_results.json").read_text(encoding="utf-8"))["modes"]
    for mode in RAPID_MODES:
        s = get_strategy(mode)
        m = mega[mode]
        assert s["metrics"]["trades"] == m["trades"]
        assert abs(s["metrics"]["profit_factor"] - m["profit_factor"]) < 1e-3
        assert s["train"]["trades"] == m["train"]["trades"]
        assert abs(s["train"]["profit_factor"] - m["train"]["profit_factor"]) < 1e-3
        assert s["test"]["trades"] == m["test"]["trades"]
        assert abs(s["test"]["profit_factor"] - m["test"]["profit_factor"]) < 1e-3
        assert bool(s["target_met"]) == bool(m["target_met"])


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


def _hvn_test_bars(prices: list[float], signal_bar: tuple[float, float, float, float]) -> list[tuple[float, float, float, float, float]]:
    bars: list[tuple[float, float, float, float, float]] = []
    prev = prices[0]
    for cl in prices[1:]:
        o = prev
        h = max(o, cl)
        l = min(o, cl)
        bars.append((o, h, l, cl, max(h - l, 1e-12)))
        prev = cl
    o, h, l, c = signal_bar
    bars.append((o, h, l, c, max(h - l, 1e-12)))
    bars[-2] = (105.2, 105.4, 104.8, 105.1, max(0.6, 1e-12))
    return bars


def test_hvn_absorption_card_and_preset():
    mega = json.loads((Path(__file__).resolve().parent.parent / "data"
                       / "mega_backtest_results.json").read_text(encoding="utf-8"))["modes"]
    s = get_strategy("hvn_absorption")
    fin = mega["hvn_absorption"]
    assert s["status"] == "library" and s["timeframe"] == "15m"
    assert s["metrics"]["trades"] == fin["trades"]
    assert abs(s["metrics"]["profit_factor"] - fin["profit_factor"]) < 1e-3
    assert abs(s["metrics"]["expectancy"] - fin["expectancy"]) < 1e-3
    assert s["train"]["trades"] == fin["train"]["trades"]
    assert abs(s["train"]["profit_factor"] - fin["train"]["profit_factor"]) < 1e-3
    assert s["test"]["trades"] == fin["test"]["trades"]
    assert abs(s["test"]["profit_factor"] - fin["test"]["profit_factor"]) < 1e-3
    assert abs(s["positive_datasets_pct"] - fin["positive_datasets_pct"]) < 0.01
    assert s["target_met"] is False and "Did NOT reach the 1,000-trade target" in s["warnings"][0]
    preset = STRATEGY_PRESETS["hvn_absorption"]
    assert preset["timeframe_seconds"] == 900
    assert preset["trailing_mode"] == "points" and preset["trailing_value"] == 0.0
    assert preset["max_trades_per_day"] == 20
    assert _normalize_strategy_mode("hvn") == "hvn_absorption"
    assert "NOT available" in " ".join(s["warnings"])


def test_hvn_absorption_signal_fires_and_filters():
    settings = StrategySettings(strategy_mode="hvn_absorption", timeframe_seconds=900)
    pattern = [104.8, 105.2, 104.7, 105.3, 105.0, 105.4, 104.6, 105.1]
    up = [80.0 + 0.1 * i for i in range(172)]
    while len(up) < 172 + 48:
        up.append(pattern[len(up) % len(pattern)])
    # Red bar closing in the top 40% of its range at the HVN zone -> long.
    long_prices = up + [105.0]
    long_bars = _hvn_test_bars(up, (105.4, 105.5, 104.2, 105.0))
    ts = _ts(2026, 12, 17, 14, 0)      # 09:00 ET, Thursday
    sig = _desk_close_signal("hvn_absorption", long_prices, 0.1, ts, settings, bars=long_bars)
    assert sig is not None and sig[0] == 1
    assert sig[1] < 105.0 < sig[2] and "HVN absorption long" in sig[3]
    # Outside the 08:00-12:00 ET window and on weekends: no signal.
    assert _desk_close_signal("hvn_absorption", long_prices, 0.1, _ts(2026, 12, 17, 18, 0), settings, bars=long_bars) is None
    assert _desk_close_signal("hvn_absorption", long_prices, 0.1, _ts(2026, 12, 19, 14, 0), settings, bars=long_bars) is None
    assert _desk_close_signal("hvn_absorption", [105.0, 105.1], 0.1, ts, settings, bars=long_bars) is None
    # Mirror: green bar closing in the bottom 40% of its range at the zone -> short.
    down = [140.0 - 0.105 * i for i in range(172)]
    while len(down) < 172 + 48:
        down.append(pattern[len(down) % len(pattern)])
    short_prices = down + [105.0]
    short_bars = _hvn_test_bars(down, (104.6, 105.8, 104.5, 105.0))
    ssig = _desk_close_signal("hvn_absorption", short_prices, 0.1, ts, settings, bars=short_bars)
    assert ssig is not None and ssig[0] == -1
    assert ssig[2] < 105.0 < ssig[1] and "HVN absorption short" in ssig[3]


def test_hvn_absorption_builds_bars_from_ticks_and_honors_max_hold():
    st = StrategySettings(strategy_mode="hvn_absorption", timeframe_seconds=900)
    strat = ScalpStrategy(st)
    ts0 = _ts(2026, 12, 17, 14, 0)
    strat.update_modes(100.0, ("hvn_absorption",), event_timestamp=ts0)
    strat.update_modes(101.0, ("hvn_absorption",), event_timestamp=ts0 + 1)
    strat.update_modes(99.0, ("hvn_absorption",), event_timestamp=ts0 + 900)
    assert len(strat._hvn_bars) == 1
    o, h, l, c, act = strat._hvn_bars[0]
    assert (o, h, l, c, act) == (100.0, 101.0, 100.0, 101.0, 1.0)
    # Seeded closes warm the profile but cannot fire a synthetic-bar signal.
    strat2 = ScalpStrategy(st)
    strat2.seed([100.0 + 0.02 * i for i in range(260)])
    assert len(strat2._hvn_bars) >= 200
    # Fixed 48-bar max hold via exit_now once the mode is warm.
    strat3 = ScalpStrategy(st)
    strat3.seed([100.0 + 0.02 * i for i in range(260)])
    strat3._entry_ts["hvn_absorption"] = ts0 - 49 * 900
    sig = strat3.update_modes(105.2, ("hvn_absorption",), event_timestamp=ts0, once_per_bucket=True)["hvn_absorption"]
    assert sig.exit_now is True
    strat4 = ScalpStrategy(st)
    strat4.seed([100.0 + 0.02 * i for i in range(260)])
    strat4._entry_ts["hvn_absorption"] = ts0 - 10 * 900
    sig4 = strat4.update_modes(105.2, ("hvn_absorption",), event_timestamp=ts0, once_per_bucket=True)["hvn_absorption"]
    assert sig4.exit_now is False


def test_external_trader_names_are_not_user_facing():
    import re

    from bot.telegram_app import TelegramTradingBot

    banned = ("powell", "doyle", "aval", "mentfx", "ntg", "jake ryan", "jakeryann",
              "andre diaz", "patty", "blake", "mmxm", "po3", "silver bullet", "turtle soup")
    words = re.compile(r"\b(ict|mmxm|po3)\b", re.I)
    blobs: list[str] = []
    for entry in STRATEGIES.values():
        for key in ("mode", "title", "family", "source"):
            blobs.append(str(entry.get(key, "")))
        for key in ("rules", "why", "warnings"):
            blobs.extend(str(item) for item in entry.get(key, []))
    blobs.extend(str(v) for v in STRATEGY_MODE_NAMES.values())
    for markup in (
        TelegramTradingBot._main_menu_markup(),
        TelegramTradingBot._best_menu_markup(),
        TelegramTradingBot._strategy_menu_markup(),
        TelegramTradingBot._setups_menu_markup(),
        TelegramTradingBot._traders_menu_markup(),
        TelegramTradingBot._library_menu_markup(),
        TelegramTradingBot._presets_menu_markup(),
        TelegramTradingBot._rapid_menu_markup(),
    ):
        for row in markup.inline_keyboard:
            for button in row:
                blobs.append(button.text)
    blobs.extend([
        TelegramTradingBot._best_menu_text(),
        TelegramTradingBot._traders_menu_text(),
        TelegramTradingBot._library_menu_text(),
        TelegramTradingBot._rapid_menu_text(),
    ])
    text = "\n".join(blobs)
    for word in banned:
        assert word not in text.lower(), word
    assert not words.search(text)


def test_legacy_mode_aliases_map_to_generic_modes():
    from bot.desk_strategies import LEGACY_MODE_ALIASES

    for old, new in LEGACY_MODE_ALIASES.items():
        assert old not in STRATEGIES and new in STRATEGIES
        assert _normalize_strategy_mode(old) == new
        assert StrategySettings.from_dict({"strategy_mode": old}).strategy_mode == new
        assert old not in STRATEGY_MODE_NAMES


def test_top_validated_modes_are_selectable_and_in_best_menu():
    from bot.desk_strategies import MODE_TIMEFRAMES, TOP_VALIDATED_MODES
    from bot.telegram_app import TelegramTradingBot

    assert TOP_VALIDATED_MODES == ("orb_retest_5m", "orb_retest_momentum_5m", "expansion_thrust_15m")
    payloads = {b.callback_data for row in TelegramTradingBot._best_menu_markup().inline_keyboard for b in row}
    for mode in TOP_VALIDATED_MODES:
        assert mode in LIBRARY_MODES
        assert mode in STRATEGY_PRESETS and mode in STRATEGY_MODE_NAMES
        assert f"preset:{mode}" in payloads
        assert STRATEGY_PRESETS[mode]["timeframe_seconds"] == MODE_TIMEFRAMES[mode]
        info = get_strategy(mode) or {}
        assert info.get("status") == "library"
        mega = info["mega_backtest"]
        assert info["target_met"] is False
        assert abs(info["metrics"]["profit_factor"] - mega["profit_factor"]) < 1e-3
        assert mega["futures_only"]["profit_factor"] >= 2.2
        assert "Did NOT reach the 1,000-trade target" in info["warnings"][0]
        assert "Futures-only subset" in info["warnings"][0]
        assert info["warnings"]
    # Every one of the 49 cards carries the fresh Mega Backtest first.
    mega_all = json.loads((Path(__file__).resolve().parent.parent / "data"
                           / "mega_backtest_results.json").read_text(encoding="utf-8"))["modes"]
    assert set(mega_all) == set(STRATEGIES)
    for mode in LIBRARY_MODES:
        info = get_strategy(mode)
        m = mega_all[mode]
        assert info["metrics"]["trades"] == m["trades"]
        assert abs(info["metrics"]["profit_factor"] - m["profit_factor"]) < 1e-3
        assert info["target_met"] == bool(m["target_met"])
        assert info["warnings"][0].startswith("MEGA BACKTEST")
        if not m["target_met"]:
            assert "Did NOT reach the 1,000-trade target" in info["warnings"][0]
    text = TelegramTradingBot._best_menu_text()
    assert "60 days" in text and "not a guarantee" in text.lower()


def test_orb_retest_arms_on_breakout_and_triggers_on_tick_retest():
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")

    def ets(y, m, d, hh, mm):
        return datetime(y, m, d, hh, mm, tzinfo=et).timestamp()

    bars = []
    for day in range(1, 15):
        base = datetime(2026, 12, 1, tzinfo=et) + timedelta(days=day)
        if base.weekday() >= 5:
            continue
        for k in range(20):
            t = ets(base.year, base.month, base.day, 2, 0) + k * 900
            px = 1980 + day * 2 + k * 0.2
            bars.append((t, px, px + 1, px - 1, px + 0.5))
    shift = 2005 - bars[-1][4]
    bars = [(t, o + shift, h + shift, l + shift, c + shift) for t, o, h, l, c in bars]
    for k in range(12):
        t = ets(2026, 12, 15, 9, 30) + k * 300
        bars.append((t, 2004 if k == 0 else (2001 if k % 2 else 2009),
                     2010, 2000, 2002 if k % 2 else 2008))
    bars.append((ets(2026, 12, 15, 10, 30), 2007, 2013, 2006, 2012))
    bars.sort()
    st = StrategySettings(symbol="XAUUSD", asset_class="metals", timeframe_seconds=300,
                          strategy_mode="orb_retest_5m")
    strat = ScalpStrategy(st)
    assert strat.seed_ohlc(bars, now=ets(2026, 12, 15, 10, 35)) >= 200
    t0 = ets(2026, 12, 15, 10, 35) + 5
    arm = strat.update_modes(2012.0, ("orb_retest_5m",), event_timestamp=t0,
                             once_per_bucket=True, tick_size=0.01).get("orb_retest_5m")
    assert arm is not None and arm.entry_signal == 0 and "orb_retest_5m" in strat._orb_pending
    trig = strat.update_modes(2009.8, ("orb_retest_5m",), event_timestamp=t0 + 1,
                              once_per_bucket=True, tick_size=0.01)["orb_retest_5m"]
    assert trig.entry_signal == 1
    assert trig.estimated_stop_price is not None and trig.estimated_stop_price < 2000
    assert trig.target_price is not None and trig.target_price > 2009.8
    again = strat.update_modes(2009.8, ("orb_retest_5m",), event_timestamp=t0 + 2,
                               once_per_bucket=True, tick_size=0.01).get("orb_retest_5m")
    assert again is None or again.entry_signal == 0
    assert not strat._orb_pending and strat._orb_day["orb_retest_5m"] == datetime(2026, 12, 15).date()
    # FX and crypto are not validated for the new setups: no setup is armed.
    fx = ScalpStrategy(StrategySettings(symbol="EURUSD", asset_class="fx", timeframe_seconds=300,
                                        strategy_mode="orb_retest_5m"))
    fx.seed_ohlc(bars, now=ets(2026, 12, 15, 10, 35))
    fx.update_modes(2012.0, ("orb_retest_5m",), event_timestamp=t0,
                    once_per_bucket=True, tick_size=0.0001)
    assert not fx._orb_pending


def test_expansion_thrust_fires_with_honest_fields_and_warmup_analog():
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")

    def ets(y, m, d, hh, mm):
        return datetime(y, m, d, hh, mm, tzinfo=et).timestamp()

    bars = []
    px = 1900.0
    for day in range(1, 14):
        base = datetime(2026, 12, 1, tzinfo=et) + timedelta(days=day)
        if base.weekday() >= 5:
            continue
        for k in range(30):
            t = ets(base.year, base.month, base.day, 9, 0) + k * 900
            if k % 4 == 0:
                o, c = px, px + 0.3
            elif k % 4 == 1:
                o, c = px, px - 0.35
            elif k % 4 == 2:
                o, c = px, px + 0.25
            else:
                o, c = px, px - 0.2
            bars.append((t, o, max(o, c) + 0.15, min(o, c) - 0.15, c))
            px = c
    px = 1900.2
    for k in range(9):
        t = ets(2026, 12, 15, 9, 30) + k * 900
        if k < 8:
            o, c = px, px + (0.08 if k % 2 == 0 else -0.2)
            h, l = max(o, c) + 0.12, min(o, c) - 0.12
        else:
            o, c = px, px + 2.6
            h, l = c + 0.1, o - 0.1
        bars.append((t, o, h, l, c))
        px = c
    bars.sort()
    strat = ScalpStrategy(StrategySettings(symbol="XAUUSD", asset_class="metals", timeframe_seconds=900,
                                           strategy_mode="expansion_thrust_15m"))
    assert strat.seed_ohlc(bars, now=ets(2026, 12, 15, 11, 45)) >= 220
    # Force the <10 analog warm-up branch for this unit check.
    strat._analog_pool.clear()
    sig = strat.update_modes(bars[-1][4], ("expansion_thrust_15m",),
                             event_timestamp=ets(2026, 12, 15, 11, 45) + 5,
                             once_per_bucket=True, tick_size=0.1)["expansion_thrust_15m"]
    assert sig.entry_signal == 1 and "warmup" in sig.note
    assert sig.estimated_stop_price is not None and sig.target_price is not None
    assert sig.target_price > bars[-1][4] > sig.estimated_stop_price
    assert (sig.partial_at_r, sig.partial_fraction) == (0.5, 0.33)
    assert (sig.scale_in_at_r, sig.scale_in_fraction) == (1.0, 0.25)
    assert sig.max_hold_bars == 16
    again = strat.update_modes(bars[-1][4], ("expansion_thrust_15m",),
                               event_timestamp=ets(2026, 12, 15, 11, 45) + 10,
                               once_per_bucket=True, tick_size=0.1).get("expansion_thrust_15m")
    assert again is None or again.entry_signal == 0


def test_structural_targets_and_runners_are_not_fixed_1_to_2():
    from bot.indicators import bollinger_bands
    from bot.strategy import TRAIL_R_MODES, ema

    st = StrategySettings()

    # Stop-hunt reclaim: target the other side of the Asia range. Here that is
    # only 0.22R, and it is kept because the level is what the trade is for.
    prices = [100.0] * 250 + [100.5] * 9 + [101.5]
    sig = _desk_close_signal("asia_range_sweep", prices, 1.0, _ts(2026, 12, 17, 8, 0), st,
                             asia=(100.0, 102.0), kz=(99.5, 102.5))
    assert sig is not None and sig[0] == 1 and sig[2] == 102.0
    assert 0 < (sig[2] - prices[-1]) / (prices[-1] - sig[1]) < 1.0

    # Bollinger reversion: target the middle band, not a fixed 2R.
    bb = [100 + 0.04 * i for i in range(250)] + [107.0]
    _low, mid, _up = bollinger_bands(bb, 50, 2.5)
    assert bb[-1] > ema(bb, 200) and bb[-1] < _low
    sig = _desk_close_signal("bollinger_5m_reversion", bb, 0.5, _ts(2026, 12, 17, 14, 0), st)
    assert sig is not None and sig[0] == 1 and abs(sig[2] - mid) < 1e-9
    assert (sig[2] - bb[-1]) / (bb[-1] - sig[1]) > 2.0

    # RSI(2) pullback: target the recent 20-bar high.
    rsi_path = [100 + 0.05 * i for i in range(120)] + [105.5, 105.0, 104.7, 104.8]
    sig = _desk_close_signal("rsi2_15m_pullback", rsi_path, 0.5, _ts(2026, 12, 17, 15, 0), st)
    assert sig is not None and sig[0] == 1 and abs(sig[2] - max(rsi_path[-21:-1])) < 1e-9

    # ORB15: measured move, two range-heights above the breakout level.
    sig = _desk_close_signal("orb15_breakout", [90.0] * 250 + [100.0, 101.0], 1.0,
                             _ts(2026, 12, 17, 14, 0), st, orb=(99.0, 100.0))
    assert sig is not None and sig[1] == 99.0 and sig[2] == 102.0

    # Trend runners carry no fixed take-profit: the R trail lets a winner run.
    assert {"volume_breakout_15m", "supertrend_ema200"} <= set(TRAIL_R_MODES)
    vol = [100 + 0.02 * i for i in range(250)] + [106.5]
    sig = _desk_close_signal("volume_breakout_15m", vol, 0.5, _ts(2026, 12, 17, 14, 0), st)
    assert sig is not None and sig[0] == 1 and sig[2] is None

"""Tests for the 5 Code of Honor winners from the 11,139-variant research."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from bot.desk_strategies import (
    LIBRARY_MODES, RAPID_LEAD_MODES, RAPID_MODES, RAPID_TIMEFRAMES, TRADER_LEAD_MODES,
    TRADER_MODES, get_strategy,
)
from bot.models import SUPPORTED_STRATEGY_MODES, StrategySettings
from bot.strategy import COH_MODE_PARAMS, ScalpStrategy, _coh_close_signal
from bot.telegram_app import (
    STRATEGY_MODE_ALIASES,
    STRATEGY_MODE_NAMES,
    STRATEGY_PRESETS,
    TelegramTradingBot,
    _normalize_strategy_mode,
)

WINNERS = {
    "ronin_fvg_reclaim",
    "ronin_range_choch",
    "ronin_range_choch_fast",
    "ronin_range_choch_slow",
    "ronin_range_choch_tight",
}

KZ_START = datetime(2026, 12, 17, 13, 5, tzinfo=timezone.utc).timestamp()   # 06:05 MST
NON_KZ_START = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc).timestamp()  # 02:00 MST


def _range_path() -> list[float]:
    prices = [96 + 1.2 * math.sin(i / 3.0) + 0.01 * i for i in range(100)]
    prices += [100 + 1.0 * math.sin(i * 1.3) for i in range(8)]
    prices += [100.5, 95.8, 102.5]  # sweep of the swing low, CHoCH close above 3-bar high
    return prices


def _fvg_path() -> list[float]:
    prices = [96 + 1.2 * math.sin(i / 3.0) + 0.01 * i for i in range(100)]
    prices += [100.0, 104.0, 101.5, 102.5, 101.8, 103.2, 102.0, 102.8, 99.5, 103.5]
    return prices


def _drive(prices: list[float], mode: str, ts0: float) -> list[tuple]:
    strat = ScalpStrategy(StrategySettings(strategy_mode=mode, timeframe_seconds=15))
    out = []
    for k, price in enumerate(prices):
        sig = strat.update_modes(price, (mode,), event_timestamp=ts0 + k * 15, once_per_bucket=True)
        s = sig.get(mode) if sig else None
        if s is not None and s.entry_signal:
            out.append((k, s.entry_signal, s.estimated_stop_price, s.target_price, s.note))
    return out


def test_supported_modes_are_the_five_winners():
    assert set(COH_MODE_PARAMS) == WINNERS
    assert set(SUPPORTED_STRATEGY_MODES) == (
        WINNERS | set(LIBRARY_MODES) | set(TRADER_LEAD_MODES) | set(RAPID_MODES)
    )
    # old money-drainer modes are no longer selectable
    assert "ema_cross_sma_filter" not in SUPPORTED_STRATEGY_MODES
    assert "ronin_trinity" not in SUPPORTED_STRATEGY_MODES


def test_presets_aliases_and_names_exist_for_every_winner():
    for mode in WINNERS:
        assert mode in STRATEGY_PRESETS, f"missing preset for {mode}"
        assert mode in STRATEGY_MODE_NAMES
        assert _normalize_strategy_mode(mode) == mode
    assert _normalize_strategy_mode("ronin") == "ronin_fvg_reclaim"
    assert _normalize_strategy_mode("choch") == "ronin_range_choch"
    assert _normalize_strategy_mode("trinity") == "ronin_range_choch"
    assert _normalize_strategy_mode("fvg") == "ronin_fvg_reclaim"
    for old in ("ema_cross_sma_filter", "ronin_trinity", "rapid_trend_flip"):
        try:
            _normalize_strategy_mode(old)
        except ValueError:
            pass
        else:
            raise AssertionError(f"removed mode {old} must be rejected")


def test_all_trader_models_are_selectable_in_telegram():
    for mode in TRADER_MODES:
        assert mode in STRATEGY_PRESETS, f"missing preset for {mode}"
        assert mode in STRATEGY_MODE_NAMES, f"missing name for {mode}"
        assert _normalize_strategy_mode(mode) == mode
        assert StrategySettings.from_dict({"strategy_mode": mode}).strategy_mode == mode
    payloads = {b.callback_data for row in TelegramTradingBot._traders_menu_markup().inline_keyboard for b in row}
    for mode in TRADER_MODES:
        assert f"preset:{mode}" in payloads
    library_payloads = {b.callback_data for row in TelegramTradingBot._library_menu_markup().inline_keyboard for b in row}
    for mode in LIBRARY_MODES:
        assert f"preset:{mode}" in library_payloads
    for markup in (
        TelegramTradingBot._strategy_menu_markup(),
        TelegramTradingBot._setups_menu_markup(),
        TelegramTradingBot._presets_menu_markup(),
    ):
        calls = {b.callback_data for row in markup.inline_keyboard for b in row}
        assert "menu:traders" in calls and "menu:library" in calls
    for mode in TRADER_LEAD_MODES:
        assert "Research lead" in TelegramTradingBot._trader_lead_note(mode)
        assert "Risk amount comes from /risk" in TelegramTradingBot._trader_lead_note(mode)
    assert "Risk amount comes from /risk" in TelegramTradingBot._trader_lead_note("powell_10am_po3")


def test_all_rapid_setups_are_selectable_in_telegram():
    assert len(RAPID_MODES) == 5
    for mode in RAPID_MODES:
        assert mode in STRATEGY_PRESETS, f"missing preset for {mode}"
        assert mode in STRATEGY_MODE_NAMES, f"missing name for {mode}"
        assert _normalize_strategy_mode(mode) == mode
        assert StrategySettings.from_dict({"strategy_mode": mode}).strategy_mode == mode
        assert "Risk amount comes from /risk" in TelegramTradingBot._trader_lead_note(mode)
        assert "Below the PF 2.5 gate" in TelegramTradingBot._trader_lead_note(mode)
    for mode in RAPID_LEAD_MODES:
        assert "Below the PF 2.5 gate" in TelegramTradingBot._trader_lead_note(mode)
    payloads = {b.callback_data for row in TelegramTradingBot._rapid_menu_markup().inline_keyboard for b in row}
    for mode in RAPID_MODES:
        assert f"preset:{mode}" in payloads
    text = TelegramTradingBot._rapid_menu_text()
    assert "below the 2.5 gate" in text.lower()
    assert "5m" in text and "15m" in text
    assert "1s-15s" not in text
    for gone in ("rapid_sweep_reclaim", "rapid_donchian_breakout", "rapid_macd_momentum",
                 "rapid_rsi_trend", "rapid_s15_vwap_fade"):
        assert gone not in STRATEGY_PRESETS and gone not in STRATEGY_MODE_NAMES
        try:
            _normalize_strategy_mode(gone)
        except ValueError:
            pass
        else:
            raise AssertionError(f"removed rapid mode {gone} must be rejected")
    assert not RAPID_MODES[0] in ("rapid_trend_flip",)  # old removed mode is not reused


def test_rapid_presets_run_researched_timeframes_and_are_below_gate():
    expected = {"rapid_orb_ny": 900, "rapid_vwap_reversion": 300, "rapid_fx_vwap_fade": 300,
                "rapid_rsi2_scalp": 300, "rapid_zscore_scalp": 300}
    assert {m: RAPID_TIMEFRAMES[m] for m in RAPID_MODES} == expected
    st = StrategySettings()
    for mode, tf in expected.items():
        TelegramTradingBot._apply_strategy_preset(st, STRATEGY_PRESETS[mode])
        assert st.timeframe_seconds == tf
        s = get_strategy(mode)
        # Honest fresh Mega Backtest: card metrics must match the result,
        # even when PF is below 1.0 (all 5 rapid modes are below the 2.5 gate).
        assert s["metrics"]["profit_factor"] < 2.5
        assert s["warnings"] and s["warnings"][0].startswith("MEGA BACKTEST")
        assert {"300": "5m", "900": "15m"}[str(tf)] == s["timeframe"]
        assert "weak edge" in STRATEGY_MODE_NAMES[mode]
        assert s["status"] == "library"
        assert any("below the PF 2.5" in w for w in s["warnings"])


def test_trader_presets_apply_rules_only_not_risk_amounts():
    for mode in TRADER_MODES + RAPID_MODES:
        st = StrategySettings(
            risk_mode="usd", risk_value=50.0, min_risk_percent=1.0, max_risk_percent=2.0,
            daily_loss_mode="usd", daily_loss_value=100.0,
            daily_target_mode="usd", daily_target_value=80.0,
        )
        TelegramTradingBot._apply_strategy_preset(st, STRATEGY_PRESETS[mode])
        assert st.strategy_mode == mode
        assert st.risk_mode == "usd" and st.risk_value == 50.0
        assert st.min_risk_percent == 1.0 and st.max_risk_percent == 2.0
        assert st.daily_loss_mode == "usd" and st.daily_loss_value == 100.0
        assert st.daily_target_mode == "usd" and st.daily_target_value == 80.0
        assert StrategySettings.from_dict(st.to_dict()).strategy_mode == mode


def test_preset_applies_setup_rules_only_not_risk_amounts():
    for mode in WINNERS:
        st = StrategySettings(
            risk_mode="usd", risk_value=75.0, min_risk_percent=1.5, max_risk_percent=3.5,
            daily_loss_mode="usd", daily_loss_value=200.0,
            daily_target_mode="usd", daily_target_value=150.0,
        )
        TelegramTradingBot._apply_strategy_preset(st, STRATEGY_PRESETS[mode])
        assert st.strategy_mode == mode
        # structural stop / 3R target from the strategy (no manual override)
        assert st.stop_loss_points == 0.0
        assert st.take_profit_points == 0.0
        assert st.max_trades_per_day == 2
        assert st.max_trades_per_session == 2
        assert st.loss_streak_pause == 2
        # The owner's risk amount and daily limits are untouched.
        assert st.risk_mode == "usd" and st.risk_value == 75.0
        assert st.min_risk_percent == 1.5 and st.max_risk_percent == 3.5
        assert st.daily_loss_mode == "usd" and st.daily_loss_value == 200.0
        assert st.daily_target_mode == "usd" and st.daily_target_value == 150.0
        restored = StrategySettings.from_dict(st.to_dict())
        assert restored.strategy_mode == mode
        assert restored.max_trades_per_day == 2
        assert restored.loss_streak_pause == 2


def test_no_preset_sets_risk_amounts_or_daily_money_limits():
    risk_keys = {"min_risk", "max_risk", "risk_mode", "risk_value",
                 "daily_loss_mode", "daily_loss_value", "daily_target_mode", "daily_target_value"}
    for name, preset in STRATEGY_PRESETS.items():
        assert not (risk_keys & set(preset)), f"{name} sets risk fields"


def test_old_saved_mode_falls_back_to_winner():
    from bot.desk_strategies import BEST_PF_MODE
    st = StrategySettings.from_dict({"strategy_mode": "ema_cross_sma_filter"})
    assert st.strategy_mode == BEST_PF_MODE


def test_range_choch_modes_fire_only_in_ny_killzone():
    path = _range_path()
    for mode in ("ronin_range_choch", "ronin_range_choch_fast",
                 "ronin_range_choch_slow", "ronin_range_choch_tight"):
        in_kz = _drive(path, mode, KZ_START)
        assert in_kz, f"{mode} did not fire inside the NY killzone"
        assert _drive(path, mode, NON_KZ_START) == [], f"{mode} fired outside the killzone"
        _, side, stop, target, note = in_kz[0]
        assert side == 1 and "Code of Honor" in note
        assert stop < 95.8  # stop is beyond the swept leg extreme
        risk = 102.5 - stop
        assert target > 102.5 + 2.9 * risk  # 3R target


def test_fvg_reclaim_fires_only_in_ny_killzone():
    path = _fvg_path()
    in_kz = _drive(path, "ronin_fvg_reclaim", KZ_START)
    assert in_kz, "ronin_fvg_reclaim did not fire inside the NY killzone"
    assert _drive(path, "ronin_fvg_reclaim", NON_KZ_START) == []
    _, side, stop, target, _ = in_kz[0]
    assert side == 1
    assert stop < 99.5  # beyond the swept low
    risk = 103.5 - stop
    assert abs(target - (103.5 + 3.0 * risk)) < 1e-6


def test_no_signal_when_a_leg_is_missing():
    # Uptrend but no sweep / no CHoCH: must stay flat.
    path = [100 + 0.05 * i + 0.2 * math.sin(i / 2.0) for i in range(130)]
    for mode in WINNERS:
        assert _coh_close_signal(mode, path, 0.5) is None

import json
import os
from bot import media, onboarding
from bot import agent, desk, diagnose, file_push, freebuff_tasks, llm, seed_data, shell, ultron
from bot.advisor import get_last_runtime_error
from bot.advisor import ask_bot_ai, build_daily_reset_review, commit_github_fix, format_clean_brain_report, get_random_samurai_quote, load_memory, propose_github_fix, set_last_runtime_error

import asyncio
import hashlib
import logging
import json
import os
import html as _html
import re
import shutil
import math
import threading
import time
import uuid
from datetime import datetime, time as dt_time, timedelta, timezone, tzinfo
try:                       # zoneinfo ships with 3.9+
    from zoneinfo import ZoneInfo
except Exception:          # pragma: no cover - very old Python
    ZoneInfo = None  # type: ignore[assignment]
from pathlib import Path
from typing import Any
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, Conflict, NetworkError, TimedOut
from telegram.ext import (
    ApplicationHandlerStop,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.account_report import (
    account_snapshot, capture_state_baseline, normalize_pnl_period, report_error_hint, snapshot_report,
    trade_locker_pnl_report, trade_locker_report,
)
from bot.trading_day import RESET_TEXT, day_id, next_reset_ts, reset_label
from bot.allout import resolve_execution
from bot import blocks as _blocks
from bot import youpick
from types import SimpleNamespace as _NS
from bot.brain import (
    DEFAULT_ALLOUT_SLOTS, DEFAULT_ALLOUT_SYMBOLS, DEFAULT_ALLOUT_TIMEFRAMES, Brain,
)
from bot.desk_strategies import (
    ALL_TIMEFRAMES, BEST_PF_MODE, BEST_PF_MODES, LEGACY_MODE_ALIASES, LIBRARY_MODES,
    MODE_TIMEFRAMES, RAPID_LEAD_MODES, RAPID_MODES, TOP_VALIDATED_MODES, TRADER_LEAD_MODES,
    TRADER_MODES, TUNED_MODES, get_strategy,
)
from bot.models import SUPPORTED_STRATEGY_MODES
from bot.brokers import BrokerApiError, create_broker_client, normalize_broker_name
from bot.costs import cost_in_ticks, required_move_price, round_trip_cost_money, round_trip_cost_price
from bot.engine import EngineManager, StatusSnapshot, _symbol_meta
from bot.instruments import (
    ALL_INSTRUMENTS,
    CATEGORIES,
    CATEGORY_LABEL,
    INSTRUMENTS_BY_KEY,
    Instrument,
    default_symbol_for_broker,
    find_instrument,
    instruments_by_category,
    route_config_symbol,
    route_symbol_for_broker,
    symbol_for_broker,
)
from bot.models import UserConfig
from bot.storage import UserConfigStore


BROKER_ALIASES = {
    "tradovate",
    "tv",
    "herofx",
    "hankotrade",
    "hankox",
    "tradelocker",
    "tl",
    "ninjatrader",
    "ninja",
    "nt8",
    "ninjatrader_oif",
    "oif",
    "crypto_paper",
    "crypto",
    "paper",
    "binance_paper",
    "binance",
    "vest",
    "vestmarkets",
    "vest_markets",
    "vestcapital",
}
BOOL_TRUE_VALUES = {"1", "true", "yes", "y", "on"}
BOOL_FALSE_VALUES = {"0", "false", "no", "n", "off"}
TRAILING_PRESETS: dict[str, dict[str, Any]] = {
    "cut_fast": {
        "trailing_mode": "atr", "trailing_value": 1.0,
        "trailing_activation_mode": "r", "trailing_activation_value": 0.5,
        "trailing_lock_mode": "r", "trailing_lock_value": 0.2,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0, "stop_loss_points": 0.0, "take_profit_points": 0.0,
    },
    "balanced": {
        "trailing_mode": "atr", "trailing_value": 1.5,
        "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
        "trailing_lock_mode": "r", "trailing_lock_value": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0, "stop_loss_points": 0.0, "take_profit_points": 0.0,
    },
    "runner": {
        "trailing_mode": "r", "trailing_value": 0.8,
        "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
        "trailing_lock_mode": "r", "trailing_lock_value": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0, "stop_loss_points": 0.0, "take_profit_points": 0.0,
    },
    "off": {
        "trailing_mode": "points", "trailing_value": 0.0,
        "trailing_activation_mode": "points", "trailing_activation_value": 0.0,
        "trailing_lock_mode": "points", "trailing_lock_value": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
}
TRAILING_PRESET_NAMES = {
    "cut_fast": "Cut Losses Fast",
    "balanced": "Balanced",
    "runner": "Winner Runner",
    "off": "Trailing Off",
}
STRATEGY_MODE_ALIASES = {
    "ema": "ema_cross_sma_filter",
    "ema_cross": "ema_cross_sma_filter",
    "ema_cross_sma_filter": "ema_cross_sma_filter",
    "supertrend": "supertrend_flip_sma_filter",
    "supertrend_flip": "supertrend_flip_sma_filter",
    "supertrend_flip_sma_filter": "supertrend_flip_sma_filter",
    "ema_rsi": "ema_rsi_momentum",
    "ema_rsi_momentum": "ema_rsi_momentum",
    "ema_retest": "ema_retest_continuation",
    "ema_retest_continuation": "ema_retest_continuation",
    "breakout": "breakout_sma_momentum",
    "breakout_sma_momentum": "breakout_sma_momentum",
    "sweep": "liquidity_sweep_reversal",
    "liquidity_sweep": "liquidity_sweep_reversal",
    "liquidity_sweep_reversal": "liquidity_sweep_reversal",
    "order_block": "order_block_reversal",
    "ob": "order_block_reversal",
    "order_block_reversal": "order_block_reversal",
    "trinity": "ronin_trinity",
    "ronin_trinity": "ronin_trinity",
    "bb": "bollinger_mean_revert",
    "bollinger": "bollinger_mean_revert",
    "bollinger_mean_revert": "bollinger_mean_revert",
    "macd": "macd_trend_pullback",
    "macd_trend_pullback": "macd_trend_pullback",
    "donchian": "donchian_breakout",
    "donchian_breakout": "donchian_breakout",
    "vwap": "vwap_reversion",
    "vwap_reversion": "vwap_reversion",
    "engulfing": "engulfing_reversal",
    "engulfing_reversal": "engulfing_reversal",
    "rsi2": "rsi2_reversion",
    "rsi2_reversion": "rsi2_reversion",
    "cum_rsi2": "cum_rsi2_reversion",
    "cum_rsi2_reversion": "cum_rsi2_reversion",
    "double7": "double_seven_reversion",
    "double_seven": "double_seven_reversion",
    "double_seven_reversion": "double_seven_reversion",
    "williams": "williams_r_reversion",
    "williams_r": "williams_r_reversion",
    "williams_r_reversion": "williams_r_reversion",
    "three_bar": "three_bar_pullback",
    "three_bar_pullback": "three_bar_pullback",
    "callwall": "call_wall_rejection",
    "call_wall": "call_wall_rejection",
    "call_wall_rejection": "call_wall_rejection",
    "putwall": "put_wall_bounce",
    "put_wall": "put_wall_bounce",
    "put_wall_bounce": "put_wall_bounce",
    "gexbreak": "gex_wall_breakout",
    "gex_wall_breakout": "gex_wall_breakout",
    "gflip": "gamma_flip_regime",
    "gamma_flip": "gamma_flip_regime",
    "gamma_flip_regime": "gamma_flip_regime",
    "ivfade": "iv_wall_fade",
    "iv_wall_fade": "iv_wall_fade",
    "va": "value_area_reentry",
    "value_area": "value_area_reentry",
    "value_area_reentry": "value_area_reentry",
    "poc": "poc_magnet",
    "poc_magnet": "poc_magnet",
    "deltadiv": "orderflow_delta_divergence",
    "orderflow_delta_divergence": "orderflow_delta_divergence",
    "imbalance": "orderflow_stacked_imbalance",
    "orderflow_stacked_imbalance": "orderflow_stacked_imbalance",
    "confluence": "confluence_master",
    "confluence_master": "confluence_master",
}
STRATEGY_MODE_NAMES = {
    "rapid_trend_flip": "♻️ Rapid Trend Flip (always-in stop-and-reverse)",
    "ema_cross_sma_filter": "EMA Cross + SMA Filter",
    "supertrend_flip_sma_filter": "Supertrend Flip + SMA Filter",
    "ema_rsi_momentum": "EMA + RSI Momentum",
    "ema_retest_continuation": "EMA Retest Continuation",
    "breakout_sma_momentum": "Breakout + SMA Momentum",
    "liquidity_sweep_reversal": "🔪 Liquidity Sweep + Reversal (SMC)",
    "order_block_reversal": "🧱 Order Block Continuation (SMC)",
    "ronin_trinity": "🔱 Ronin Trinity (sweep + HTF/GEX/IV zone, NY AM)",
    "bollinger_mean_revert": "🌊 Bollinger Mean Reversion",
    "macd_trend_pullback": "⚡ MACD Trend Pullback",
    "donchian_breakout": "🚀 Donchian Breakout",
    "vwap_reversion": "📍 VWAP Reversion",
    "engulfing_reversal": "🔄 Engulfing Reversal",
    "rsi2_reversion": "🎯 RSI(2) Reversion (65%+ WR)",
    "cum_rsi2_reversion": "🎯 Cumulative RSI(2) (65%+ WR)",
    "double_seven_reversion": "7️⃣ Double-7 Reversion (65%+ WR)",
    "williams_r_reversion": "📉 Williams %R Reversion (65%+ WR)",
    "three_bar_pullback": "🔻 3-Bar Pullback (65%+ WR)",
    "call_wall_rejection": "🧱 Call Wall Rejection (est. 55-62%)",
    "put_wall_bounce": "🛡 Put Wall Bounce (est. 55-62%)",
    "gex_wall_breakout": "💥 GEX Wall Breakout (est. 40-50%, high R:R)",
    "gamma_flip_regime": "🧲 Gamma Flip Regime (est. 52-60%)",
    "iv_wall_fade": "📏 IV Wall Fade (est. 58-66%)",
    "value_area_reentry": "📦 Value Area Re-entry / 80% Rule (est. 58-68%)",
    "poc_magnet": "🎯 POC Magnet (est. 58-66%)",
    "orderflow_delta_divergence": "🌊 Delta Divergence (est. 52-60%)",
    "orderflow_stacked_imbalance": "📶 Stacked Imbalance (est. 45-55%)",
    "confluence_master": "👑 Confluence Master (est. 62-72%, fewer trades)",
    # rapid setups (research_rapid.py): live library strategies (experimental) on
    # the bar size the preset runs; honest labels flag the weak PF.
    "rapid_orb_ny": "⚡ Rapid NY ORB 15m · PF 0.83 (weak edge, 1,000 trades)",
    "rapid_vwap_reversion": "⚡ Rapid VWAP Z-Fade 5m · PF 0.44 (weak edge, 1,000 trades)",
    "rapid_fx_vwap_fade": "⚡ Rapid FX VWAP Fade 5m · PF 1.25 (weak edge, 1,000 trades)",
    "rapid_rsi2_scalp": "⚡ Rapid RSI(2) Scalp 5m · PF 0.19 (weak edge, 1,000 trades)",
    "rapid_zscore_scalp": "⚡ Rapid Z-Score Scalp 5m · PF 0.28 (weak edge, 1,000 trades)",
}
STRATEGY_MODE_ALIASES.update({
    "rapid_orb": "rapid_orb_ny", "rapid_orb_ny": "rapid_orb_ny", "ny_orb": "rapid_orb_ny",
    "rapid_vwap": "rapid_vwap_reversion", "vwap_fade": "rapid_vwap_reversion",
    "fx_vwap": "rapid_fx_vwap_fade", "fx_vwap_fade": "rapid_fx_vwap_fade",
    "rsi2_scalp": "rapid_rsi2_scalp", "zscore_scalp": "rapid_zscore_scalp",
})

# Modes that read user-supplied key levels (/setlevels). Any ONE of the listed
# levels being set is enough for the mode to be able to trade.
MODE_REQUIRED_LEVELS: dict[str, tuple[str, ...]] = {
    "call_wall_rejection": ("gex_call_wall",),
    "put_wall_bounce": ("gex_put_wall",),
    "gex_wall_breakout": ("gex_call_wall", "gex_put_wall"),
    "gamma_flip_regime": ("gex_flip",),
    "iv_wall_fade": ("iv_upper", "iv_lower"),
    "confluence_master": ("gex_call_wall", "gex_put_wall", "iv_upper", "iv_lower"),
}
LEVEL_KEY_ALIASES = {
    "call": "gex_call_wall", "callwall": "gex_call_wall", "cw": "gex_call_wall",
    "put": "gex_put_wall", "putwall": "gex_put_wall", "pw": "gex_put_wall",
    "flip": "gex_flip", "gflip": "gex_flip", "zerogamma": "gex_flip",
    "ivhi": "iv_upper", "ivup": "iv_upper", "ivupper": "iv_upper",
    "ivlo": "iv_lower", "ivlow": "iv_lower", "ivlower": "iv_lower",
    "tol": "level_tolerance_pct", "profile": "profile_lookback", "delta": "delta_lookback",
    "htf": "htf_zone", "htfzone": "htf_zone", "poi": "htf_zone",
}
STRATEGY_PRESETS: dict[str, dict[str, float | int | bool | str]] = {
    "ema_scalp_5_10": {
        "strategy_mode": "ema_cross_sma_filter",
        "ema_fast_period": 5,
        "ema_slow_period": 10,
        "sma_period": 100,
        "atr_period": 10,
        "atr_multiplier": 1.5,
        "use_wilder": True,
        "timeframe_seconds": 2,
        "min_risk": 1.0,
        "max_risk": 3.0,
        "cooldown_seconds": 1,
        "max_trades": 200,
        "stop_loss_points": 8.0,
        "take_profit_points": 15.0,
        "trailing_stop_points": 5.0,
        "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "supertrend_classic": {
        "strategy_mode": "supertrend_flip_sma_filter",
        "ema_fast_period": 5,
        "ema_slow_period": 10,
        "sma_period": 100,
        "atr_period": 10,
        "atr_multiplier": 1.7,
        "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0,
        "max_risk": 2.5,
        "cooldown_seconds": 2,
        "max_trades": 150,
        "stop_loss_points": 15.0,
        "take_profit_points": 25.0,
        "trailing_stop_points": 10.0,
        "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 1.0,
    },
    "ema_rsi_momentum": {
        "strategy_mode": "ema_rsi_momentum",
        "ema_fast_period": 8,
        "ema_slow_period": 21,
        "sma_period": 100,
        "atr_period": 10,
        "atr_multiplier": 1.5,
        "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0,
        "max_risk": 2.0,
        "cooldown_seconds": 2,
        "max_trades": 120,
        "stop_loss_points": 10.0,
        "take_profit_points": 20.0,
        "trailing_stop_points": 8.0,
        "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 1.0,
    },
    "ema_retest_hf": {
        "strategy_mode": "ema_retest_continuation",
        "ema_fast_period": 5,
        "ema_slow_period": 13,
        "sma_period": 100,
        "atr_period": 10,
        "atr_multiplier": 1.5,
        "use_wilder": True,
        "timeframe_seconds": 2,
        "min_risk": 1.0,
        "max_risk": 3.0,
        "cooldown_seconds": 1,
        "max_trades": 200,
        "stop_loss_points": 7.0,
        "take_profit_points": 15.0,
        "trailing_stop_points": 5.0,
        "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "breakout_momentum_hf": {
        "strategy_mode": "breakout_sma_momentum",
        "ema_fast_period": 9,
        "ema_slow_period": 21,
        "sma_period": 100,
        "atr_period": 10,
        "atr_multiplier": 1.8,
        "use_wilder": True,
        "timeframe_seconds": 2,
        "min_risk": 1.0,
        "max_risk": 2.5,
        "cooldown_seconds": 1,
        "max_trades": 180,
        "stop_loss_points": 10.0,
        "take_profit_points": 0.0,
        "trailing_stop_points": 15.0,
        "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 1.5,
    },
    # ===================== ADVANCED SETUPS =====================
    "liquidity_sweep_reversal": {
        "strategy_mode": "liquidity_sweep_reversal",
        "ema_fast_period": 8, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 12.0, "take_profit_points": 24.0,
        "trailing_stop_points": 10.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 2.0,
    },
    "order_block_reversal": {
        "strategy_mode": "order_block_reversal",
        "ema_fast_period": 8, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 12.0, "take_profit_points": 28.0,
        "trailing_stop_points": 10.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 2.0,
    },
    # Code of Honor: Perfect Trinity (HTF POI + LTF sweep + D-flip), NY kill
    # hours 6-9 AM MST, max 2 trades/day, SL beyond the swept leg, TP at the
    # opposite liquidity pool, RR min 1:1 preferred 1:2. 0/0 = use the
    # strategy's own structural stop/target.
    "ronin_trinity": {
        "strategy_mode": "ronin_trinity",
        "ema_fast_period": 8, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 15,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "bollinger_mean_revert": {
        "strategy_mode": "bollinger_mean_revert",
        "ema_fast_period": 5, "ema_slow_period": 10, "sma_period": 50,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 2, "max_trades": 120,
        "stop_loss_points": 10.0, "take_profit_points": 15.0,
        "trailing_stop_points": 6.0, "trailing_activation_points": 4.0,
        "trailing_lock_in_points": 1.0,
    },
    "macd_trend_pullback": {
        "strategy_mode": "macd_trend_pullback",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 2, "max_trades": 100,
        "stop_loss_points": 12.0, "take_profit_points": 24.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 5.0,
        "trailing_lock_in_points": 1.5,
    },
    "donchian_breakout": {
        "strategy_mode": "donchian_breakout",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 3.0,
        "cooldown_seconds": 2, "max_trades": 120,
        "stop_loss_points": 12.0, "take_profit_points": 0.0,
        "trailing_stop_points": 14.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 2.0,
    },
    "vwap_reversion": {
        "strategy_mode": "vwap_reversion",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 2, "max_trades": 120,
        "stop_loss_points": 10.0, "take_profit_points": 18.0,
        "trailing_stop_points": 6.0, "trailing_activation_points": 3.0,
        "trailing_lock_in_points": 1.0,
    },
    "engulfing_reversal": {
        "strategy_mode": "engulfing_reversal",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 2, "max_trades": 120,
        "stop_loss_points": 10.0, "take_profit_points": 18.0,
        "trailing_stop_points": 6.0, "trailing_activation_points": 3.0,
        "trailing_lock_in_points": 1.0,
    },
    "rsi2_reversion": {
        "strategy_mode": "rsi2_reversion",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 14.0, "take_profit_points": 10.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "cum_rsi2_reversion": {
        "strategy_mode": "cum_rsi2_reversion",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 14.0, "take_profit_points": 10.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "double_seven_reversion": {
        "strategy_mode": "double_seven_reversion",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 14.0, "take_profit_points": 10.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "williams_r_reversion": {
        "strategy_mode": "williams_r_reversion",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 12.0, "take_profit_points": 10.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "three_bar_pullback": {
        "strategy_mode": "three_bar_pullback",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 100,
        "atr_period": 10, "atr_multiplier": 1.5, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 3, "max_trades": 80,
        "stop_loss_points": 12.0, "take_profit_points": 9.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    },
    "call_wall_rejection": {
        "strategy_mode": "call_wall_rejection",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 20.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 1.5,
    },
    "put_wall_bounce": {
        "strategy_mode": "put_wall_bounce",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 20.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 1.5,
    },
    "gex_wall_breakout": {
        "strategy_mode": "gex_wall_breakout",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 0.0,
        "trailing_stop_points": 14.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 2.0,
    },
    "gamma_flip_regime": {
        "strategy_mode": "gamma_flip_regime",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 18.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 5.0,
        "trailing_lock_in_points": 1.0,
    },
    "iv_wall_fade": {
        "strategy_mode": "iv_wall_fade",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 18.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 5.0,
        "trailing_lock_in_points": 1.0,
    },
    "value_area_reentry": {
        "strategy_mode": "value_area_reentry",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 12.0, "take_profit_points": 18.0,
        "trailing_stop_points": 8.0, "trailing_activation_points": 5.0,
        "trailing_lock_in_points": 1.0,
    },
    "poc_magnet": {
        "strategy_mode": "poc_magnet",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 10.0, "take_profit_points": 14.0,
        "trailing_stop_points": 6.0, "trailing_activation_points": 4.0,
        "trailing_lock_in_points": 1.0,
    },
    "orderflow_delta_divergence": {
        "strategy_mode": "orderflow_delta_divergence",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 10.0, "take_profit_points": 16.0,
        "trailing_stop_points": 6.0, "trailing_activation_points": 4.0,
        "trailing_lock_in_points": 1.0,
    },
    "orderflow_stacked_imbalance": {
        "strategy_mode": "orderflow_stacked_imbalance",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 3,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 10.0, "take_profit_points": 0.0,
        "trailing_stop_points": 10.0, "trailing_activation_points": 4.0,
        "trailing_lock_in_points": 1.5,
    },
    "confluence_master": {
        "strategy_mode": "confluence_master",
        "ema_fast_period": 5, "ema_slow_period": 13, "sma_period": 50,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 5, "max_trades": 40,
        "stop_loss_points": 12.0, "take_profit_points": 24.0,
        "trailing_stop_points": 10.0, "trailing_activation_points": 6.0,
        "trailing_lock_in_points": 2.0,
    },
    # Crypto-tuned: 1 point = 0.05% of price on crypto. So 12 points on BTC@60k
    # ~ $360 stop, 24 points ~ $720 target. Real movement, real exits.
    "crypto_scalp": {
        "strategy_mode": "ema_cross_sma_filter",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 5,
        "min_risk": 1.0, "max_risk": 3.0,
        "cooldown_seconds": 3, "max_trades": 100,
        "stop_loss_points": 12.0,           # ~0.6% stop
        "take_profit_points": 24.0,         # ~1.2% target (2R)
        "trailing_stop_points": 16.0,       # ~0.8% trail
        "trailing_activation_points": 8.0,  # arm after 0.4%
        "trailing_lock_in_points": 4.0,     # lock 0.2% profit
    },
    "crypto_sweep_reversal": {
        "strategy_mode": "liquidity_sweep_reversal",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 10,
        "min_risk": 1.0, "max_risk": 2.5,
        "cooldown_seconds": 5, "max_trades": 60,
        "stop_loss_points": 14.0,           # ~0.7% stop
        "take_profit_points": 35.0,         # ~1.75% target (2.5R)
        "trailing_stop_points": 20.0,
        "trailing_activation_points": 10.0,
        "trailing_lock_in_points": 5.0,
    },
    # --- Code of Honor winners (research.py: 11,139 variants, 116 datasets, net of fees) ---
    "ronin_fvg_reclaim": {
        "strategy_mode": "ronin_fvg_reclaim",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 15,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        "max_trades_per_day": 2, "loss_streak_pause": 2, "loss_streak_pause_minutes": 0,
        "daily_loss_mode": "pct", "daily_loss_value": 2.0,
        "daily_target_mode": "pct", "daily_target_value": 3.0,
    },
    "ronin_range_choch": {
        "strategy_mode": "ronin_range_choch",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 15,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        "max_trades_per_day": 2, "loss_streak_pause": 2, "loss_streak_pause_minutes": 0,
        "daily_loss_mode": "pct", "daily_loss_value": 2.0,
        "daily_target_mode": "pct", "daily_target_value": 3.0,
    },
    "ronin_range_choch_fast": {
        "strategy_mode": "ronin_range_choch_fast",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 15,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        "max_trades_per_day": 2, "loss_streak_pause": 2, "loss_streak_pause_minutes": 0,
        "daily_loss_mode": "pct", "daily_loss_value": 2.0,
        "daily_target_mode": "pct", "daily_target_value": 3.0,
    },
    "ronin_range_choch_slow": {
        "strategy_mode": "ronin_range_choch_slow",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 30,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        "max_trades_per_day": 2, "loss_streak_pause": 2, "loss_streak_pause_minutes": 0,
        "daily_loss_mode": "pct", "daily_loss_value": 2.0,
        "daily_target_mode": "pct", "daily_target_value": 3.0,
    },
    "ronin_range_choch_tight": {
        "strategy_mode": "ronin_range_choch_tight",
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": 15,
        "min_risk": 1.0, "max_risk": 2.0,
        "cooldown_seconds": 30, "max_trades": 2,
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        "max_trades_per_day": 2, "loss_streak_pause": 2, "loss_streak_pause_minutes": 0,
        "daily_loss_mode": "pct", "daily_loss_value": 2.0,
        "daily_target_mode": "pct", "daily_target_value": 3.0,
    },
}
# Public desk strategies (research_desk_a/b/c/d, data/desk_research_results.json).
# The live bot runs on its tick stream; the research timeframes are in the cards.
_DESK_PRESET_CONFIG: dict[str, dict[str, float | int | str]] = {
    "orb15_breakout": {"timeframe_seconds": 15, "orb_range_min": 10, "asset_class": "indices"},
    "orb5_first_candle": {"timeframe_seconds": 15, "asset_class": "indices"},
    "ema_stack_atr_trail": {"timeframe_seconds": 15},
    "bollinger_5m_reversion": {"timeframe_seconds": 15},
    "asia_range_sweep": {"timeframe_seconds": 15},
    "silver_bullet_fvg": {"timeframe_seconds": 15},
    "turtle_soup_15m": {"timeframe_seconds": 15},
    "volume_breakout_15m": {"timeframe_seconds": 15},
    "macd_ema200": {"timeframe_seconds": 15},
    "turn_of_month": {"timeframe_seconds": 30},
    "ath_turnaround_tuesday": {"timeframe_seconds": 30},
    "ath_morning_range_breakout": {"timeframe_seconds": 30},
    "ath_morning_range_both": {"timeframe_seconds": 30},
    "chandelier_trend": {"timeframe_seconds": 15},
    "ath_internal_bar_strength": {"timeframe_seconds": 15},
    # desk setup models (public-source sweeps, 2026-12-17; generic setup names)
    "open_ten_sweep_reclaim": {"timeframe_seconds": 15, "asset_class": "indices", "max_trades_per_day": 1},
    "ny_rejection_wick_block": {"timeframe_seconds": 15, "asset_class": "indices", "max_trades_per_day": 2},
    "zone_supply_demand_tap": {"timeframe_seconds": 15, "asset_class": "indices"},
    "trend_ema_retest_2r": {"timeframe_seconds": 15, "asset_class": "indices"},
    "premarket_sweep_reclaim": {"timeframe_seconds": 15, "asset_class": "indices", "max_trades_per_day": 1},
    "range40_sweep_reclaim": {"timeframe_seconds": 15, "asset_class": "indices", "max_trades_per_day": 2},
    "ote_session_retrace": {"timeframe_seconds": 15, "asset_class": "indices"},
    "high_pullback_continuation": {"timeframe_seconds": 15, "asset_class": "indices"},
    "impulse_correction_breakout": {"timeframe_seconds": 15},
    "three_touch_trendline_break": {"timeframe_seconds": 15},
    "ema50_cross_trend": {"timeframe_seconds": 15},
    "ny_range_failed_break": {"timeframe_seconds": 15, "asset_class": "indices"},
    "imbalance_retracement": {"timeframe_seconds": 15, "asset_class": "indices", "max_trades_per_day": 1},
    # promoted research-only setups now live as selectable library modes;
    # MODE_TIMEFRAMES sets the tested bar size for each one below.
    "pre_ny_range_fade": {"timeframe_seconds": 300, "max_trades_per_day": 1},
    "rsi2_15m_pullback": {"timeframe_seconds": 900, "max_trades_per_day": 1},
    "vwap_sd2_reversion": {"timeframe_seconds": 300, "max_trades_per_day": 1},
    "donchian20_trail": {"timeframe_seconds": 900, "max_trades_per_day": 1},
    "supertrend_ema200": {"timeframe_seconds": 3600, "max_trades_per_day": 1},
    "ath_friday_range_monday_short": {"timeframe_seconds": 300, "max_trades_per_day": 1},
    "crypto_evening_drift": {"timeframe_seconds": 3600, "max_trades_per_day": 1},
    "last_half_hour": {"timeframe_seconds": 300, "max_trades_per_day": 1},
    # rapid setups (research_rapid.py, 2026-12-18): only PF >= 1 setups kept; every
    # preset runs the same bar size as its research (300s = 5m, 900s = 15m for ORB).
    # Risk still comes from /risk.
    "rapid_orb_ny": {"timeframe_seconds": 900, "orb_range_min": 30, "asset_class": "futures", "max_trades_per_day": 1, "cooldown_seconds": 900, "max_trades": 20},
    "rapid_vwap_reversion": {"timeframe_seconds": 300, "cooldown_seconds": 300, "max_trades": 200, "max_trades_per_day": 10, "loss_streak_pause": 4},
    "rapid_fx_vwap_fade": {"timeframe_seconds": 300, "cooldown_seconds": 300, "max_trades": 200, "max_trades_per_day": 10, "loss_streak_pause": 4},
    "rapid_rsi2_scalp": {"timeframe_seconds": 300, "cooldown_seconds": 300, "max_trades": 200, "max_trades_per_day": 10, "loss_streak_pause": 4},
    "rapid_zscore_scalp": {"timeframe_seconds": 300, "cooldown_seconds": 300, "max_trades": 200, "max_trades_per_day": 10, "loss_streak_pause": 4},
    # all-day low-timeframe winners (2026-12-18): no session window, no day skip,
    # R trailing 0.8R after +1R, no fixed target so winners can run.
    "false_sweep_reversal": {"timeframe_seconds": 300, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 60, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "r", "trailing_value": 0.8, "trailing_activation_mode": "r", "trailing_activation_value": 1.0},
    "ifvg_inversion": {"timeframe_seconds": 300, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 100, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "r", "trailing_value": 0.8, "trailing_activation_mode": "r", "trailing_activation_value": 1.0},
    "iob_inversion": {"timeframe_seconds": 300, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 80, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "r", "trailing_value": 0.8, "trailing_activation_mode": "r", "trailing_activation_value": 1.0},
    "ny_orb_1m_trail": {"timeframe_seconds": 60, "cooldown_seconds": 60, "max_trades": 100, "max_trades_per_day": 1, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "r", "trailing_value": 0.8, "trailing_activation_mode": "r", "trailing_activation_value": 1.0},
    # HVN absorption (order-flow research 2026-12-20): fixed 3R target, 48-bar
    # max hold, no trailing stop; risk still comes from /risk.
    "hvn_absorption": {"timeframe_seconds": 900, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 20, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "points", "trailing_value": 0.0, "trailing_activation_mode": "points", "trailing_activation_value": 0.0, "trailing_lock_mode": "points", "trailing_lock_value": 0.0},
    # validated top/bottom-tick setups (2026-12-21 honest research): no trail;
    # ORB exits at 0.5R/EOD, expansion uses partial + scale-in + 4R/16 bars.
    "orb_retest_5m": {"timeframe_seconds": 300, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 1, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "points", "trailing_value": 0.0, "trailing_activation_mode": "points", "trailing_activation_value": 0.0, "trailing_lock_mode": "points", "trailing_lock_value": 0.0},
    "orb_retest_momentum_5m": {"timeframe_seconds": 300, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 1, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "points", "trailing_value": 0.0, "trailing_activation_mode": "points", "trailing_activation_value": 0.0, "trailing_lock_mode": "points", "trailing_lock_value": 0.0},
    "expansion_thrust_15m": {"timeframe_seconds": 900, "cooldown_seconds": 0, "max_trades": 1000, "max_trades_per_day": 1, "loss_streak_pause": 0, "loss_streak_pause_minutes": 0, "trailing_mode": "points", "trailing_value": 0.0, "trailing_activation_mode": "points", "trailing_activation_value": 0.0, "trailing_lock_mode": "points", "trailing_lock_value": 0.0},
}
for _desk_mode, _desk_cfg in _DESK_PRESET_CONFIG.items():
    _preset: dict[str, float | int | bool | str] = {
        "strategy_mode": _desk_mode,
        "ema_fast_period": 9, "ema_slow_period": 21, "sma_period": 100,
        "atr_period": 14, "atr_multiplier": 2.0, "use_wilder": True,
        "timeframe_seconds": int(_desk_cfg["timeframe_seconds"]),
        "cooldown_seconds": int(_desk_cfg.get("cooldown_seconds", 30)),
        "max_trades": int(_desk_cfg.get("max_trades", 20)),
        "stop_loss_points": 0.0, "take_profit_points": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
        # Every desk/trader/rapid preset gets trailing by default. ATR trail
        # after +1R unless the mode overrides it (R-based 0.8R after +1R).
        "trailing_mode": str(_desk_cfg.get("trailing_mode", "atr")),
        "trailing_value": float(_desk_cfg.get("trailing_value", 1.5)),
        "trailing_activation_mode": str(_desk_cfg.get("trailing_activation_mode", "r")),
        "trailing_activation_value": float(_desk_cfg.get("trailing_activation_value", 1.0)),
        "trailing_lock_mode": str(_desk_cfg.get("trailing_lock_mode", "r")),
        "trailing_lock_value": float(_desk_cfg.get("trailing_lock_value", 0.0)),
        "max_trades_per_day": int(_desk_cfg.get("max_trades_per_day", 8)),
        "loss_streak_pause": int(_desk_cfg.get("loss_streak_pause", 0)),
        "loss_streak_pause_minutes": int(_desk_cfg.get("loss_streak_pause_minutes", 0)),
    }
    for _k in ("orb_range_min", "orb_start_utc_min", "asset_class"):
        if _k in _desk_cfg:
            _preset[_k] = _desk_cfg[_k]
    STRATEGY_PRESETS[_desk_mode] = _preset
# One bar size per mode for presets, single engine and AllOut (researched bars).
for _pn, _p in STRATEGY_PRESETS.items():
    _pm = str(_p.get("strategy_mode", _pn))
    if _pm in MODE_TIMEFRAMES:
        _p["timeframe_seconds"] = int(MODE_TIMEFRAMES[_pm])
# Presets set the setup, entries, stops and targets only. The owner sets the
# risk amount with /risk; no preset may override risk or daily money limits.
_PRESET_RISK_KEYS = (
    "min_risk", "max_risk", "risk_mode", "risk_value",
    "daily_loss_mode", "daily_loss_value", "daily_target_mode", "daily_target_value",
)
for _preset_entry in STRATEGY_PRESETS.values():
    for _risk_key in _PRESET_RISK_KEYS:
        _preset_entry.pop(_risk_key, None)
# Every preset gets a real trailing rule and no loss-streak pause, so trades
# keep firing. Older presets that only had legacy points get the tested
# 0.8R trail after +1R default; desk/all-day presets keep their own rule.
for _pn, _p in STRATEGY_PRESETS.items():
    if "trailing_mode" not in _p:
        _p.update({
            "trailing_mode": "r", "trailing_value": 0.8,
            "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
            "trailing_lock_mode": "r", "trailing_lock_value": 0.0,
        })
    _p.setdefault("loss_streak_pause", 0)
    _p.setdefault("loss_streak_pause_minutes", 0)
    _p.setdefault("max_trades_per_day", 8)
STRATEGY_QUICK_SETUPS: dict[str, dict[str, float | str]] = {
    "fx_eurusd": {
        "label": "FX EURUSD One-Tap",
        "symbol": "EURUSD",
        "quantity": 0.01,
        "preset": "ronin_range_choch",
    },
    "gold_xauusd": {
        "label": "Gold XAUUSD One-Tap",
        "symbol": "XAUUSD",
        "quantity": 0.01,
        "preset": "ronin_fvg_reclaim",
    },
    "nas100_index": {
        "label": "Index NAS100 One-Tap",
        "symbol": "NAS100",
        "quantity": 0.10,
        "preset": "ronin_range_choch_fast",
    },
    "mes_futures": {
        "label": "Futures MES One-Tap",
        "symbol": "MESM6",
        "quantity": 1.0,
        "preset": "ronin_range_choch_tight",
    },
    "crypto_btc": {
        "label": "₿ BTC 24/7 FVG Reclaim",
        "symbol": "BTCUSDT",
        "quantity": 0.001,
        "preset": "ronin_fvg_reclaim",
    },
    "crypto_eth": {
        "label": "Ξ ETH 24/7 Range CHoCH",
        "symbol": "ETHUSDT",
        "quantity": 0.01,
        "preset": "ronin_range_choch",
    },
    "crypto_sol": {
        "label": "◎ SOL 24/7 Fast CHoCH",
        "symbol": "SOLUSDT",
        "quantity": 0.1,
        "preset": "ronin_range_choch_fast",
    },
}


# ======================= UI helpers (look & feel) =======================
HTML = "HTML"
DIVIDER = "━━━━━━━━━━━━━━━━━━━━"
QUICK_DASHBOARD = "📉 Dashboard"
QUICK_STATUS = "📊 Status"
QUICK_RUN = "▶️ Run"
QUICK_STOP = "⏹ Stop"
QUICK_MENU = "🏠 Menu"
QUICK_ASK = "⚔️ Ask"
QUICK_KEYBOARD = ReplyKeyboardMarkup(
    [[QUICK_DASHBOARD, QUICK_STATUS], [QUICK_RUN, QUICK_STOP], [QUICK_ASK, QUICK_MENU]],
    resize_keyboard=True,
)

# Telegram's "/" command menu. Core actions come first; extra registered commands
# are appended automatically so no handler is missing from the menu.
COMMAND_MENU: tuple[tuple[str, str], ...] = (
    ("start", "Start the bot and open the main menu"),
    ("menu", "Open the main menu"),
    ("help", "Show help and all commands"),
    ("status", "Show bot status and P&L"),
    ("dashboard", "Open the live trading dashboard"),
    ("run", "Start auto trading on the active account"),
    ("stop", "Stop auto trading"),
    ("youpick", "AllOut / You pick survey and settings"),
    ("accounts", "List accounts and choose the active one"),
    ("setbroker", "Choose a broker"),
    ("setcreds", "Save broker login details"),
    ("setaccount", "Select a broker account"),
    ("copy", "Copy trading settings"),
    ("invest", "Stock investing and options"),
    ("portfolio", "Show stock portfolio"),
    ("clearstock", "Clear stock trading state"),
    ("vestscan", "Scan Vest pages for setup"),
    ("risk", "Set risk, daily loss stop and target"),
    ("settargets", "Set stop-loss and take-profit points"),
    ("settrailing", "Set trailing stop"),
    ("settrailpreset", "Apply a trailing preset"),
    ("setstrategy", "Set strategy mode"),
    ("setmode", "Set strategy or AllOut mode"),
    ("allout", "AllOut settings and survey"),
    ("alloutsymbols", "Set AllOut markets"),
    ("brain", "Show the trading brain report"),
    ("plan", "Daily plan on, off, run, revert or reset"),
    ("today", "Today's P&L"),
    ("pnl", "Broker P&L today, week, month or all"),
    ("week", "Last 7 days P&L"),
    ("month", "Last 30 days P&L"),
    ("all", "All-time P&L"),
    ("setvalue", "Set account value"),
    ("setfees", "Set fee assumptions"),
    ("fees", "Show fee estimates"),
    ("timezone", "Set your timezone"),
    ("tz", "Set your timezone"),
    ("desk", "Quant Desk board and research"),
    ("ask", "Ask Nova a question"),
    ("nova", "Open Nova"),
    ("agents", "List Nova agents"),
    ("swarm", "Run a Nova swarm"),
    ("ideas", "Get Nova ideas"),
    ("ronin", "Ask Ronin"),
    ("musashi", "Ask Ronin (alias)"),
    ("memory", "Show Ronin memory"),
    ("freebuff", "Freebuff status and login"),
    ("fix", "Request a code fix"),
    ("redeploy", "Save state and restart the latest version"),
    ("permission", "Deep-change permission on, off or status"),
    ("changes", "List recent bot changes"),
    ("revert", "Revert a recent change"),
    ("undo", "Revert a recent change (alias)"),
    ("resetchanges", "Revert all bot changes back to before"),
    ("web", "Open the web Mainframe link"),
    ("showconfig", "Show full configuration"),
    ("clearcreds", "Remove saved broker login"),
    ("listsymbols", "Find broker symbol names"),
    ("setsymbol", "Set trading symbol"),
    ("setlevels", "Set key price levels"),
    ("levels", "Set key price levels (alias)"),
    ("link", "Get the bot link"),
    ("diagnose", "Diagnose bot issues"),
    ("why", "Diagnose why something happened"),
    ("chart", "Chart a trading setup"),
    ("setups", "Find trading setups"),
    ("alerts", "Chart alerts on or off"),
    ("minscore", "Set minimum chart score"),
    ("news", "Market news for a symbol"),
    ("search", "Web search"),
    ("say", "Convert text to speech"),
    ("voice", "Voice mode"),
    ("imagine", "Generate an image"),
    ("think", "Ask Ultron to think"),
    ("debate", "Debate a topic"),
    ("code", "Run a coding task"),
    ("ultron", "Open Ultron"),
    ("tvlogin", "TradingView login"),
    ("tvcookie", "Save TradingView cookie"),
    ("tvchart", "Open a TradingView chart"),
    ("tvlogout", "TradingView logout"),
    ("sh", "Run a shell command (owner)"),
    ("shell", "Run a shell command (owner)"),
)


def _esc(value: Any) -> str:
    """HTML-escape any value for Telegram HTML parse mode."""
    return _html.escape(str(value), quote=False)


def _strip_tags(text: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", text))


def _signed_money(value: float | None) -> str:
    if value is None:
        return "n/a"
    icon = "🟢" if value > 0 else "🔴" if value < 0 else "⚪"
    return f"{icon} {value:+,.2f}"


def _session_window(block: int, zone: tzinfo) -> str:
    """A stored 4-hour UTC session block, printed in the user's own clock."""
    start = datetime.now(timezone.utc).replace(hour=block * 4 % 24, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=4)
    return (start.astimezone(zone).strftime("%H:%M") + "–"
            + end.astimezone(zone).strftime("%H:%M") + " " + tz_label(zone))


def _quality_bar(quality: float) -> str:
    q = max(0.0, min(1.0, float(quality)))
    filled = int(round(q * 10))
    return "█" * filled + "░" * (10 - filled) + f" {q * 100:.0f}%"


def _position_badge(position: str | None) -> str:
    pos = (position or "flat").strip()
    low = pos.lower()
    if low.startswith("long"):
        return f"🟢 {_esc(pos)}"
    if low.startswith("short"):
        return f"🔴 {_esc(pos)}"
    return f"⚪ {_esc(pos or 'flat')}"


def _host_tz() -> tzinfo:
    """The machine's own zone - where the bot actually runs."""
    try:
        zone = datetime.now().astimezone().tzinfo
        if zone is not None:
            return zone
    except Exception:  # noqa: BLE001
        pass
    return timezone.utc


def resolve_tz(name: str | None) -> tzinfo:
    """Turn a saved zone name, an offset, or blank (=auto) into a tzinfo."""
    raw = (name or "").strip()
    if not raw or raw.lower() in {"auto", "local", "system"}:
        return _host_tz()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(raw)
        except Exception:  # noqa: BLE001 - fall through to an offset
            pass
    match = re.fullmatch(r"(?:utc|gmt)?\s*([+-]?\d{1,2})(?:[:.]?(\d{2}))?", raw.lower())
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2) or 0)
        sign = -1 if hours < 0 else 1
        if abs(hours) <= 14 and minutes < 60:
            return timezone(timedelta(hours=hours, minutes=sign * minutes))
    raise ValueError(
        "Unknown timezone. Try /timezone America/Phoenix, /timezone -7, or /timezone auto."
    )


def tz_label(zone: tzinfo) -> str:
    try:
        return datetime.now(zone).strftime("%Z") or zone.tzname(None) or "local"
    except Exception:  # noqa: BLE001
        return "local"


def stamp_in(zone: tzinfo) -> str:
    return datetime.now(zone).strftime("%H:%M:%S") + " " + tz_label(zone)



def _parse_bool(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in BOOL_TRUE_VALUES:
        return True
    if lowered in BOOL_FALSE_VALUES:
        return False
    raise ValueError("Boolean value must be one of: true/false, yes/no, 1/0, on/off.")


def _normalize_strategy_mode(value: str) -> str:
    lowered = value.strip().lower()
    normalized = STRATEGY_MODE_ALIASES.get(lowered) or lowered
    if normalized not in SUPPORTED_STRATEGY_MODES:
        options = ", ".join(sorted(SUPPORTED_STRATEGY_MODES))
        raise ValueError(
            f"Unknown or removed strategy mode '{value}'. "
            f"Active Code of Honor modes: {options}"
        )
    return normalized


def _strategy_mode_name(mode: str) -> str:
    return STRATEGY_MODE_NAMES.get(mode, mode)


STRATEGY_MODE_ALIASES.update(LEGACY_MODE_ALIASES)
STRATEGY_MODE_ALIASES.update({
    "rapid_sar": "rapid_fire_sar", "rapid_pullback": "rapid_fire_pullback",
    "vwapgamma": "vwap_gamma_fade", "orb": "orb_ma_trend",
    "flip": "rapid_trend_flip", "rapid": "rapid_trend_flip",
    "rapid_trend": "rapid_trend_flip", "sar": "rapid_trend_flip",
    "stop_and_reverse": "rapid_trend_flip", "stopreverse": "rapid_trend_flip",
})
STRATEGY_MODE_NAMES.update({
    "rapid_trend_flip": "♻️ Rapid Trend Flip (always-in stop-and-reverse)",
    "rapid_fire_sar": "Rapid-Fire Micro-Range",
    "rapid_fire_pullback": "Rapid-Fire Trend Pullback",
    "vwap_gamma_fade": "VWAP Proxy + Gamma Fade",
    "orb_ma_trend": "Opening Range + MA Trend",
    # Code of Honor winners (research.py, net of fees, train/test validated)
    "ronin_fvg_reclaim": "🔱 Ronin FVG Sweep Reclaim (Code of Honor)",
    "ronin_range_choch": "🔱 Ronin Range Sweep CHoCH (Code of Honor)",
    "ronin_range_choch_fast": "🔱 Ronin Range Sweep CHoCH · Fast (5)",
    "ronin_range_choch_slow": "🔱 Ronin Range Sweep CHoCH · Slow (13)",
    "ronin_range_choch_tight": "🔱 Ronin Range Sweep CHoCH · Tight (0 buffer)",
})
STRATEGY_MODE_ALIASES.update({
    "ronin": "ronin_fvg_reclaim", "fvg": "ronin_fvg_reclaim",
    "fvg_reclaim": "ronin_fvg_reclaim", "ronin_fvg": "ronin_fvg_reclaim",
    "ronin_fvg_reclaim": "ronin_fvg_reclaim", "trinity_prime": "ronin_fvg_reclaim",
    "choch": "ronin_range_choch", "range_choch": "ronin_range_choch",
    "ronin_range_choch": "ronin_range_choch", "trinity": "ronin_range_choch",
    "range_choch_fast": "ronin_range_choch_fast",
    "ronin_range_choch_fast": "ronin_range_choch_fast",
    "range_choch_slow": "ronin_range_choch_slow",
    "ronin_range_choch_slow": "ronin_range_choch_slow",
    "range_choch_tight": "ronin_range_choch_tight",
    "ronin_range_choch_tight": "ronin_range_choch_tight",
})
_DESK_MODE_NAMES = {
    "orb15_breakout": "📐 ORB 15m Breakout (NY Open)",
    "orb5_first_candle": "🕯 First 5m Candle Breakout",
    "ema_stack_atr_trail": "📈 EMA Stack Pullback + ATR Stop",
    "bollinger_5m_reversion": "🌊 Bollinger Lower-Band Reversion 5m",
    "asia_range_sweep": "🌏 Asian Range Sweep + CHoCH",
    "silver_bullet_fvg": "🔫 NY Open FVG Retest (10-11 ET)",
    "turtle_soup_15m": "🐢 Failed Breakout Reclaim 15m",
    "volume_breakout_15m": "📊 Price + Volume Breakout 15m",
    "macd_ema200": "⚡ MACD Pullback + EMA Trend (1h)",
    "turn_of_month": "📅 Turn-of-the-Month (Daily)",
    "ath_turnaround_tuesday": "🔄 Turnaround Tuesday (Day-of-Week)",
    "ath_morning_range_breakout": "🌅 Morning Range Breakout (Short)",
    "ath_morning_range_both": "🌅 Morning Range Breakout (Both)",
    "chandelier_trend": "🕯 EMA Cross + Chandelier ATR Trail",
    "ath_internal_bar_strength": "🌙 Internal Bar Strength: Weak Close",
    "pre_ny_range_fade": "🌙 Pre-NY Range Fade (US100 5m)",
    "rsi2_15m_pullback": "📉 RSI(2) 15m Pullback",
    "vwap_sd2_reversion": "📍 VWAP SD2 Reversion (Long)",
    "donchian20_trail": "🚀 Donchian 55 Breakout + Channel Exit",
    "supertrend_ema200": "📈 Supertrend + EMA200 (1h)",
    "ath_friday_range_monday_short": "📅 Friday Range Monday Short",
    "crypto_evening_drift": "🌆 Crypto Evening Drift (1h)",
    "last_half_hour": "🕒 Last-Half-Hour Momentum",
    "open_ten_sweep_reclaim": "⏰ 10:00 ET Open Sweep & Reclaim",
    "ny_rejection_wick_block": "🕯 NY Morning Rejection Wick Block",
    "zone_supply_demand_tap": "📦 Supply & Demand Zone Tap",
    "trend_ema_retest_2r": "🧩 Trend EMA Retest Continuation",
    "premarket_sweep_reclaim": "🔔 Premarket Sweep & Reclaim",
    "range40_sweep_reclaim": "⚙️ 40-Bar Range Sweep & Reclaim",
    "ote_session_retrace": "🎯 Session OTE Retracement",
    "high_pullback_continuation": "🏔️ High Pullback Continuation",
    "impulse_correction_breakout": "🌊 Impulse-Correction-Impulse Continuation",
    "three_touch_trendline_break": "📐 3-Touch Trendline Breakout",
    "ema50_cross_trend": "📈 50 EMA Trend Scalp",
    "ny_range_failed_break": "↩️ NY Range Reversion",
    "imbalance_retracement": "⚡ 1H/4H Imbalance Retracement",
    "orb_retest_5m": "🎯 NY Opening-Range Retest (5m, tick-trigger)",
    "orb_retest_momentum_5m": "⚡ Opening-Range Retest Momentum Filter (5m)",
    "expansion_thrust_15m": "🚀 Opening Expansion Thrust + Pattern Filter (15m)",
    "false_sweep_reversal": "🔪 All-Day False Sweep Reversal (5m)",
    "ifvg_inversion": "🔄 All-Day Inverse FVG Retest (5m)",
    "iob_inversion": "🧱 All-Day Inverse Order Block Retest (5m)",
    "ny_orb_1m_trail": "📐 NY Opening Range Breakout 1m + Trail",
    "hvn_absorption": "🏛 HVN Absorption Reversal (Order-Flow Proxy)",
}
STRATEGY_MODE_NAMES.update(_DESK_MODE_NAMES)
STRATEGY_MODE_ALIASES.update({
    "sweep": "false_sweep_reversal", "false_sweep": "false_sweep_reversal",
    "ifvg": "ifvg_inversion", "inverse_fvg": "ifvg_inversion",
    "iob": "iob_inversion", "inverse_ob": "iob_inversion",
    "orb1m": "ny_orb_1m_trail", "ny_orb_1m": "ny_orb_1m_trail",
    "hvn": "hvn_absorption", "absorption": "hvn_absorption", "hvn_absorption": "hvn_absorption",
    "orb15": "orb15_breakout", "orb5": "orb5_first_candle",
    "ema_stack": "ema_stack_atr_trail", "bollinger5": "bollinger_5m_reversion",
    "asia_sweep": "asia_range_sweep", "silver_bullet": "silver_bullet_fvg",
    "turtle_soup": "turtle_soup_15m", "volume_breakout": "volume_breakout_15m",
    "macd_ema": "macd_ema200", "tom": "turn_of_month",
    "turnaround": "ath_turnaround_tuesday", "morning_range": "ath_morning_range_breakout",
    "morning_range_both": "ath_morning_range_both", "chandelier": "chandelier_trend",
    "ibs": "ath_internal_bar_strength", "weak_close": "ath_internal_bar_strength",
    "open_sweep": "open_ten_sweep_reclaim", "open10": "open_ten_sweep_reclaim",
    "rejection_block": "ny_rejection_wick_block", "snd_tap": "zone_supply_demand_tap",
    "ema_retest_trend": "trend_ema_retest_2r", "premarket_sweep": "premarket_sweep_reclaim",
    "range_sweep": "range40_sweep_reclaim", "ote": "ote_session_retrace",
    "high_pullback": "high_pullback_continuation", "ici": "impulse_correction_breakout",
    "trendline_break": "three_touch_trendline_break", "ema50_trend": "ema50_cross_trend",
    "range_reversion": "ny_range_failed_break", "imbalance_retrace": "imbalance_retracement",
    "pre_ny_fade": "pre_ny_range_fade", "pre_ny": "pre_ny_range_fade",
    "rsi2_pullback": "rsi2_15m_pullback", "vwap_sd2": "vwap_sd2_reversion",
    "donchian20": "donchian20_trail", "donchian_trail": "donchian20_trail",
    "supertrend200": "supertrend_ema200", "supertrend_ema": "supertrend_ema200",
    "friday_range": "ath_friday_range_monday_short", "monday_short": "ath_friday_range_monday_short",
    "evening_drift": "crypto_evening_drift", "last_30": "last_half_hour",
    "orb_retest": "orb_retest_5m", "orb_retest_5m": "orb_retest_5m",
    "orb_momentum": "orb_retest_momentum_5m", "orb_retest_momentum": "orb_retest_momentum_5m",
    "orb_retest_momentum_5m": "orb_retest_momentum_5m",
    "expansion": "expansion_thrust_15m", "expansion_thrust": "expansion_thrust_15m",
    "expansion_thrust_15m": "expansion_thrust_15m",
})


def _allout_badge(mode: str) -> str:
    return {"live": "🎯 ACCOUNT · real orders on the selected account",
            "demo": "🎯 ACCOUNT · real orders on the selected account"}.get(
        mode, "📝 PAPER · simulation, no orders")


def _allout_title(snapshot: StatusSnapshot) -> str:
    return {"live": "AllOut · Account", "demo": "AllOut · Account"}.get(
        snapshot.allout_mode, "AllOut · Paper")


def _route_symbol_for_config(symbol: str, broker: str, *, fallback: bool = True) -> str:
    """Broker-aware symbol for single-strategy settings, same map as AllOut."""
    raw = str(symbol or "").strip().upper()
    br = str(broker or "").strip().lower()
    mapped, category = route_symbol_for_broker(raw, br)
    allowed = {"crypto_paper": {"crypto"}, "vest": {"crypto"},
               "tradovate": {"futures"}, "ninjatrader": {"futures"}}.get(
                   br, {"crypto", "fx", "indices", "metals", "energy"})
    if mapped and (category is None or category in allowed):
        return mapped
    if fallback and (not raw or category not in allowed):
        return default_symbol_for_broker(br)
    return raw


def _allout_tfs_text(tfs: Any) -> str:
    """Friendly bar sizes with seconds: 1m (60s), 5m (300s), 15m (900s)."""
    parts: list[str] = []
    for raw in (tfs or []):
        try:
            tf = int(raw)
        except (TypeError, ValueError):
            continue
        if tf <= 0:
            continue
        if tf % 86400 == 0:
            short = f"{tf // 86400}d"
        elif tf % 3600 == 0:
            short = f"{tf // 3600}h"
        elif tf % 60 == 0:
            short = f"{tf // 60}m"
        else:
            short = f"{tf}s"
        parts.append(f"{short} ({tf}s)" if short != f"{tf}s" else short)
    return ", ".join(parts) or "n/a"


def _allout_symbols_text(symbols: Any, broker: str) -> str:
    """Show the broker-routed tickers AllOut will actually scan."""
    picked = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    show_all = not picked
    source = list(DEFAULT_ALLOUT_SYMBOLS) if show_all else picked
    br = str(broker or "").strip().lower()
    if not br:
        return ", ".join(source)
    routed: list[str] = []
    skipped: list[str] = []
    for sym in source:
        mapped, _cat = route_symbol_for_broker(sym, br)
        if mapped:
            if mapped not in routed:
                routed.append(mapped)
        else:
            skipped.append(sym)
    if show_all:
        text = "every broker market (defaults: " + (", ".join(routed) or "none") + ")"
    else:
        text = ", ".join(routed) or "none"
    if skipped:
        text += f" · not on {br}: {', '.join(skipped)}"
    return text


def _allout_exit_text(config: Any, allout: dict[str, Any]) -> str:
    """Human summary of the stop, target and trailing rules AllOut will use."""
    st = getattr(config, "strategy", None)
    sl = float(getattr(st, "stop_loss_points", 0.0) or 0.0)
    tp = float(getattr(st, "take_profit_points", 0.0) or 0.0)
    tm = str(getattr(st, "trailing_mode", "r") or "r").lower()
    tv = float(getattr(st, "trailing_value", 0.8) or 0.0)
    am = str(getattr(st, "trailing_activation_mode", "r") or "r").lower()
    av = float(getattr(st, "trailing_activation_value", 1.0) or 0.0)
    legacy = (
        sl == 10.0 and tp == 20.0 and tm == "points" and tv <= 0
        and float(getattr(st, "trailing_stop_points", 0.0) or 0.0) <= 0
        and float(getattr(st, "trailing_lock_in_points", 0.0) or 0.0) == 1.0
    )
    if legacy:
        sl = tp = 0.0
    stop_txt = f"fixed stop {sl:g} pts" if sl > 0 else "setup structural stop"
    tp_txt = f"fixed TP {tp:g} pts" if tp > 0 else "no fixed TP"
    if not allout.get("trail", True):
        trail_txt = "trailing off"
    elif legacy or (tm == "r" and abs(tv - 0.8) < 1e-9 and am == "r" and abs(av - 1.0) < 1e-9):
        trail_txt = "trail 0.8R after +1R"
    else:
        def _unit(mode: str, val: float, legacy_pts: float) -> str:
            if val <= 0 and mode == "points":
                val = float(legacy_pts or 0.0)
            if val <= 0:
                return "off"
            suffix = {"r": "R", "atr": " ATR", "percent": "%"}.get(mode, " pts")
            return f"{val:g}{suffix}"
        trail_txt = f"trail {_unit(tm, tv, float(getattr(st, 'trailing_stop_points', 0.0) or 0.0))}"
        if av > 0 or (am == "points" and float(getattr(st, "trailing_activation_points", 0.0) or 0.0) > 0):
            trail_txt += f" after +{_unit(am, av, float(getattr(st, 'trailing_activation_points', 0.0) or 0.0))}"
    return f"{stop_txt} · {tp_txt} · {trail_txt}"


def _paper_lines(snapshot: StatusSnapshot) -> list[str]:
    lines = ["", f"<b>⚡ AllOut · {_allout_badge(snapshot.allout_mode)}</b>"]
    if snapshot.allout_mode in {"demo", "live"}:
        lines.append(f"Trading account: <code>{_esc(snapshot.allout_account)}</code>")
    lines += [f"Scope: {_esc(snapshot.allout_scope)} | Quoted markets: {snapshot.allout_quoted}/{snapshot.allout_markets}",
              f"Setup runs per scan: {snapshot.allout_slots} (live setups × markets, each on its tested bar size) | Bar sizes: {_esc(_allout_tfs_text(snapshot.allout_timeframes))}"]
    if getattr(snapshot, "allout_symbols", ()):
        lines.append(f"Symbols: {_esc(', '.join(snapshot.allout_symbols))}")
    if getattr(snapshot, "allout_max_open", 0):
        lines.append(f"Markets at once: {snapshot.allout_max_open}")
    if getattr(snapshot, "allout_exit_summary", ""):
        lines.append(f"Exits: {_esc(snapshot.allout_exit_summary)}")
    if snapshot.active_mode:
        setup = ("Adopted (was already open)" if snapshot.active_mode == "adopted"
                 else f"{_esc(_strategy_mode_name(snapshot.active_mode))} · {snapshot.active_tf}s")
        lines.append(f"Open setup: {setup} · risking ${snapshot.last_risk_usd:,.2f} ({snapshot.last_risk_percent:.2f}% · {snapshot.risk_multiplier:.2f}× learned)")
    if snapshot.skip_reason:
        lines.append(f"Last skip: {_esc(snapshot.skip_reason)}")
    return lines


class _Collector:
    """Stands in for update.message while a block runs: swallows replies so one summary is sent instead."""
    def __init__(self, real):
        self._real = real
        self.out: list[str] = []

    async def reply_text(self, text=None, *a, **k):
        self.out.append(str(text or ""))

    reply_html = reply_markdown = reply_text

    def __getattr__(self, name):
        return getattr(self._real, name)


_BAD_LINE = re.compile(r"^(usage|use /stop|must|choose|enter|example|unknown|invalid|values must|target values|"
                       r"trailing values|environment must|slots must|no broker|expired)|\bfailed\b|\berror\b|matches \d+ setups", re.I)
RONIN_DEBOUNCE = float(os.getenv("RONIN_DEBOUNCE", "1.0"))   # seconds of quiet before a burst of messages is read as one


class TelegramTradingBot:
    def __init__(self, token: str, store: UserConfigStore, manager: EngineManager) -> None:
        self._store = store
        self._manager = manager
        # Handle updates side by side: a slow command must never hold /start and
        # approval taps behind it.
        self._app = Application.builder().token(token).concurrent_updates(True).build()
        self._live_dashboards: dict[tuple[int, int], asyncio.Task] = {}
        self._denied_at: dict[int, float] = {}
        try:  # one-time upgrade: existing users keep access and skip the new onboarding
            self._store.migrate_legacy_access()
        except Exception:  # noqa: BLE001 - migration must never stop the bot from starting
            logging.getLogger(__name__).exception("Legacy access migration failed")
        self._register_handlers()

    def _register_handlers(self) -> None:
        # Private-bot gate runs before every other handler (group -20 goes first).
        self._app.add_handler(MessageHandler(filters.ALL, self._gate_message), group=-20)
        self._app.add_handler(CallbackQueryHandler(self._gate_callback, pattern=r".*"), group=-20)
        self._app.add_handler(CommandHandler("start", self._start))
        self._app.add_handler(CommandHandler("menu", self._menu))
        self._app.add_handler(CommandHandler("link", self._link))
        self._app.add_handler(CommandHandler("help", self._help))
        self._app.add_handler(CommandHandler("setbroker", self._setbroker))
        self._app.add_handler(CommandHandler("setcreds", self._setcreds))
        self._app.add_handler(CommandHandler("invest", self._invest))
        self._app.add_handler(CommandHandler("portfolio", self._portfolio))
        self._app.add_handler(CommandHandler("clearstock", self._clearstock))
        self._app.add_handler(CommandHandler("vestscan", self._vestscan))
        self._app.add_handler(CommandHandler("accounts", self._accounts))
        self._app.add_handler(CommandHandler("copy", self._copy_command))
        self._app.add_handler(CommandHandler("setaccount", self._setaccount))
        self._app.add_handler(CommandHandler("setmode", self._setmode))
        self._app.add_handler(CommandHandler("setstrategy", self._setstrategy))
        self._app.add_handler(CommandHandler("risk", self._risk))
        self._app.add_handler(CommandHandler("settargets", self._settargets))
        self._app.add_handler(CommandHandler("settrailing", self._settrailing))
        self._app.add_handler(CommandHandler("settrailpreset", self._settrailpreset))
        self._app.add_handler(CommandHandler("run", self._run))
        self._app.add_handler(CommandHandler("allout", self._allout_command))
        self._app.add_handler(CommandHandler("alloutsymbols", self._alloutsymbols_command))
        self._app.add_handler(CommandHandler("brain", self._cmd_brain_clean))
        self._app.add_handler(CommandHandler("plan", self._plan_command))
        self._app.add_handler(CommandHandler("youpick", self._youpick_command))
        self._app.add_handler(CommandHandler("today", self._today_command))
        self._app.add_handler(CommandHandler("pnl", self._pnl_command))
        self._app.add_handler(CommandHandler("week", self._pnl_week_command))
        self._app.add_handler(CommandHandler("month", self._pnl_month_command))
        self._app.add_handler(CommandHandler("all", self._pnl_all_command))
        self._app.add_handler(CommandHandler("setvalue", self._setvalue_command))
        self._app.add_handler(CommandHandler("setfees", self._setfees_command))
        self._app.add_handler(CommandHandler("fees", self._fees_command))
        self._app.add_handler(CommandHandler("timezone", self._timezone_command))
        self._app.add_handler(CommandHandler("tz", self._timezone_command))
        self._app.add_handler(CommandHandler("stop", self._stop))
        self._app.add_handler(CommandHandler("dashboard", self._dashboard))
        self._app.add_handler(CommandHandler("status", self._status))
        self._app.add_handler(CommandHandler("desk", self._cmd_desk))
        self._app.add_handler(CommandHandler("losses", self._losses_command))
        self._app.add_handler(CommandHandler("review", self._review_command))
        self._app.add_handler(CommandHandler("ask", self._cmd_ask))
        self._app.add_handler(CommandHandler("freebuff", self._cmd_freebuff))
        self._app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_ronin_chat), group=10)
        self._app.add_handler(MessageHandler(filters.TEXT & filters.COMMAND, self._on_command_block), group=-2)
        self._app.add_handler(CommandHandler("ronin", self._cmd_ronin))
        self._app.add_handler(CommandHandler("musashi", self._cmd_ronin))
        self._app.add_handler(CommandHandler("memory", self._cmd_memory))
        self._app.add_handler(CommandHandler("fix", self._cmd_fix))
        self._app.add_handler(CommandHandler("redeploy", self._cmd_redeploy))
        self._app.add_handler(CommandHandler("permission", self._cmd_permission))
        self._app.add_handler(CommandHandler("changes", self._cmd_changes))
        self._app.add_handler(CommandHandler("revert", self._cmd_revert))
        self._app.add_handler(CommandHandler("undo", self._cmd_revert))
        self._app.add_handler(CommandHandler("resetchanges", self._cmd_reset_changes))
        self._app.add_handler(CallbackQueryHandler(self._on_ronin_fix_callback, pattern=r"^ronin_fix:"), group=-1)
        self._app.add_handler(CallbackQueryHandler(self._on_permission_callback, pattern=r"^perm:"), group=-1)
        self._app.add_handler(CallbackQueryHandler(self._on_change_callback, pattern=r"^change:undo:"), group=-1)
        self._app.add_handler(CallbackQueryHandler(self._menu_callback, pattern=r"^(?!ronin_fix:|ronin_push:|ronin_do:|perm:|change:|mf:web|nova:)"))
        self._app.add_handler(CallbackQueryHandler(self._on_ronin_do, pattern=r"^ronin_do:"), group=-1)
        self._app.add_handler(MessageHandler(filters.Document.ALL, self._on_document_ask), group=6)
        file_push.register(self._app)
        diagnose.register(self._app)
        shell.register(self._app)
        ultron.register(self._app)
        try:  # Nova Prime: /nova, /agents, /swarm, /ideas and the Nova buttons
            from bot import nova as nova_mod
            nova_mod.register(self._app, self._store, self._manager)
        except Exception:
            logging.getLogger(__name__).exception("Nova handlers not registered")
        self._app.add_handler(
            MessageHandler(
                filters.Regex(
                    "^(" + "|".join(re.escape(x) for x in (QUICK_DASHBOARD, QUICK_STATUS, QUICK_RUN, QUICK_STOP, QUICK_MENU)) + ")$"
                ),
                self._quick_button,
            )
        )
        self._app.add_handler(CommandHandler("showconfig", self._showconfig))
        self._app.add_handler(CommandHandler("clearcreds", self._clearcreds))
        self._app.add_handler(CommandHandler("listsymbols", self._listsymbols))
        self._app.add_handler(CommandHandler("setsymbol", self._setsymbol))
        self._app.add_handler(CommandHandler("setlevels", self._setlevels))
        self._app.add_handler(CommandHandler("levels", self._setlevels))
        try:  # extras must never stop the trading bot from starting
            media.register(self._app, self)
        except Exception:
            logging.getLogger(__name__).exception("Media features not registered")
        from bot.vision_handler import register_vision_handler
        try:
            register_vision_handler(self._app, self._store)
        except Exception as e:
            logging.getLogger(__name__).warning(f"Vision handler registration skipped or encountered 404/error: {e}")

    # ── private-bot gate + first-run onboarding ─────────────────────────────

    def _access_allowed(self, update: Update) -> bool:
        """Only the owner (or env allowlist) may use this copy of the bot."""
        ids = file_push._allowed_ids()
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        uid = getattr(user, "id", None)
        cid = getattr(chat, "id", None)
        if ids:
            return bool((uid is not None and uid in ids) or (cid is not None and cid in ids))
        if uid is None:
            return False
        try:
            owner = self._store.get_bot_owner()
            if owner is None:
                owner = self._store.claim_bot_owner(int(uid))
            return int(uid) == int(owner)
        except Exception:  # noqa: BLE001 - never let a storage hiccup open the bot
            logging.getLogger(__name__).exception("Access check failed")
            return False

    async def _gate_message(self, update, context) -> None:
        if self._access_allowed(update):
            return
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", 0) or 0
        now = time.time()
        if now - self._denied_at.get(uid, 0.0) > 60:
            self._denied_at[uid] = now
            msg = getattr(update, "effective_message", None)
            if msg is not None:
                try:
                    await msg.reply_text(
                        "🚫 Not authorized. This is a private bot; only its owner can use it.\n"
                        "If this is your own copy, set TELEGRAM_CHAT_ID (or ALLOWED_USER_IDS) "
                        "to your Telegram ID in your env/.env and restart it. See SETUP.md."
                    )
                except Exception:  # noqa: BLE001 - a blocked user must not break polling
                    pass
        raise ApplicationHandlerStop

    async def _gate_callback(self, update, context) -> None:
        if self._access_allowed(update):
            return
        try:
            await update.callback_query.answer("Not authorized — this is a private bot.", show_alert=True)
        except Exception:  # noqa: BLE001
            pass
        raise ApplicationHandlerStop

    def _needs_onboarding(self, user_id: int) -> bool:
        try:
            return not self._store.is_onboarded(int(user_id))
        except Exception:  # noqa: BLE001 - storage errors must not lock out the owner
            return False

    @staticmethod
    def _onboarding_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ I understand — show setup", callback_data="onboard:accept")],
            [InlineKeyboardButton("📖 Read the guide first", callback_data="onboard:guide")],
        ])

    async def _show_onboarding(self, update: Update) -> None:
        await self._send_menu_message(
            update,
            onboarding.disclosure_text(),
            reply_markup=self._onboarding_markup(),
            parse_mode="HTML",
        )

    def _chat_id_for(self, update: Update) -> int | None:
        chat = getattr(update, "effective_chat", None)
        if chat is not None and getattr(chat, "id", None) is not None:
            return int(chat.id)
        user = getattr(update, "effective_user", None)
        if user is not None and getattr(user, "id", None) is not None:
            return int(user.id)
        return None

    async def _send_onboarding_guide(self, update, context, *, accepted: bool) -> None:
        chat_id = self._chat_id_for(update)
        if chat_id is None:
            return
        for part in onboarding.guide_parts():
            try:
                await context.bot.send_message(
                    chat_id=chat_id, text=part, parse_mode="HTML", disable_web_page_preview=True
                )
            except BadRequest:
                await context.bot.send_message(chat_id=chat_id, text=_strip_tags(part))
        if accepted:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🎯 Start You pick survey", callback_data="youpick:start")],
                [InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                 InlineKeyboardButton("🏠 Main menu", callback_data="menu:main")],
                [InlineKeyboardButton("❓ All commands", callback_data="onboard:help")],
            ])
            tail = onboarding.ready_text()
        else:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I accept — continue", callback_data="onboard:accept")],
                [InlineKeyboardButton("❓ All commands", callback_data="onboard:help")],
            ])
            tail = onboarding.pending_accept_text()
        try:
            await context.bot.send_message(chat_id=chat_id, text=tail, reply_markup=kb, parse_mode="HTML")
        except BadRequest:
            await context.bot.send_message(chat_id=chat_id, text=_strip_tags(tail), reply_markup=kb)

    async def _onboarding_callback(self, update, context, data: str) -> None:
        query = update.callback_query
        uid = int(update.effective_user.id)
        if data == "onboard:accept":
            try:
                self._store.mark_onboarded(uid)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("Could not save onboarding acceptance")
            try:
                await query.edit_message_text(onboarding.accepted_text(), parse_mode="HTML")
            except Exception:  # noqa: BLE001 - the guide still goes out below
                pass
            await self._send_onboarding_guide(update, context, accepted=True)
            return
        if data == "onboard:guide":
            await self._send_onboarding_guide(update, context, accepted=self._store.is_onboarded(uid))
            return
        if data == "onboard:help":
            chat_id = self._chat_id_for(update)
            if chat_id is None:
                return
            for part in self._help_parts():
                try:
                    await context.bot.send_message(
                        chat_id=chat_id, text=part, parse_mode="HTML", disable_web_page_preview=True
                    )
                except BadRequest:
                    await context.bot.send_message(chat_id=chat_id, text=_strip_tags(part))
            return

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        error = getattr(context, "error", None)
        if isinstance(error, (Conflict, NetworkError, TimedOut)):
            # Transport trouble, not a broken command. main.py already logs it;
            # replying would spam the chat on every network blip.
            return
        import traceback as _tb; detail = f"{type(error).__name__}: {error}" if error is not None else "unknown error"; set_last_runtime_error("".join(_tb.format_exception(type(error), error, error.__traceback__)) if error else detail)
        try:
            if isinstance(update, Update) and update.effective_message is not None:
                await update.effective_message.reply_text(
                    ("Something in that command failed: " + detail[:600] +
                     "\nNothing was changed. Try again, or /fees for a plain read-out.")
                )
        except Exception:  # noqa: BLE001 - never let the error handler raise
            pass

    async def _cmd_ronin(self, update, context) -> None:
        quote = get_random_samurai_quote()
        gif_path = Path("bot/samurai.gif")
        if gif_path.exists():
            with gif_path.open("rb") as f:
                await update.message.reply_animation(animation=f, caption=quote, parse_mode="Markdown")
        else:
            await update.message.reply_text(f"{quote}\n\n_(Tip: upload bot/samurai.gif to see the animation)_", parse_mode="Markdown")
    def _chat_log_path(self) -> Path:
        from bot import chat_memory
        return chat_memory.chat_log_path()

    def _append_chat_log(self, role: str, text: str) -> None:
        try:
            from bot import chat_memory
            chat_memory.append(role, text, source="telegram")
        except Exception:
            pass

    def _get_chat_history_text(self, question: str = "") -> str:
        try:
            from bot import chat_memory
            if question:
                return chat_memory.history_for_prompt(question)
            return chat_memory.history_text()
        except Exception:
            return ""

    async def _passive_chat_logger(self, update, context) -> None:
        if update.message and update.message.text:
            self._append_chat_log("USER", update.message.text)
    def _command_map(self) -> dict:
        cmd_map = {}
        try:
            for grp_handlers in getattr(self._app, "handlers", {}).values():
                for h in grp_handlers:
                    cmds = getattr(h, "commands", None)
                    cb = getattr(h, "callback", None)
                    if cmds and callable(cb):
                        for c in cmds:
                            cmd_map[str(c).lstrip("/").lower()] = cb
        except Exception:
            pass
        for m in sorted(dir(self)):
            if not callable(getattr(self, m)):
                continue
            if m.startswith("_cmd_"):
                cmd_map.setdefault(m[5:].lower(), getattr(self, m))
            elif m.endswith("_command") and m.startswith("_"):
                cmd_map.setdefault(m[1:-8].lower(), getattr(self, m))
        cmd_map["fix"] = self._fix_direct  # never route an AI action back into the AI
        return cmd_map

    async def _run_ronin_question(self, update, context, question: str, depth: int = 0,
                                  untrusted: bool = False) -> None:
        await update.message.reply_text(ultron.thinking_line(), parse_mode="Markdown")
        extra = ""
        try:
            from bot import partner
            extra = await asyncio.to_thread(partner.live_state, self._store, self._manager, update.effective_user.id)
        except Exception:
            log.debug("live state unavailable", exc_info=True)

        try:
            config = self._store.get_user_config(update.effective_user.id)
            if config:
                extra += f"\nConfigured symbol: {config.strategy.symbol}"
        except Exception:
            pass

        cmd_map = self._command_map()
        avail_cmds = ", ".join(f"/{k}" for k in sorted(cmd_map))
        history_txt = self._get_chat_history_text(question)
        self._append_chat_log("USER", question)

        doc = agent.doc_context(context.user_data)
        # anything that may carry outside text means every action needs a tap
        untrusted = untrusted or bool(doc) or depth > 0
        res = await asyncio.to_thread(
            ask_bot_ai,
            question,
            extra_context="\n\n".join(x for x in (agent.CAPABILITIES, extra, doc) if x),
            chat_history=history_txt,
            available_cmds=avail_cmds,
        )
        if isinstance(res, tuple):
            reply, actions = res
        else:
            reply, actions = str(res), []

        applied, to_approve = await self._apply_bot_actions(update, context, actions, untrusted=untrusted)
        if applied:
            reply += "\n\n*Executed commands:*\n" + "\n".join(f"• `{a}`" for a in applied)

        self._append_chat_log("NOVA", reply)
        await self._send_ronin_reply(update, reply or "On it.")
        context.user_data["last_reply"] = reply
        if context.user_data.get("voice_mode") == "on":
            await media.speak(update.message, reply)
        if len(to_approve) == 1:
            await agent.offer(update, context, to_approve[0], depth)
        elif to_approve:
            await agent.offer_batch(update, context, to_approve, depth)

        report = context.user_data.pop("last_diagnosis", None)
        if report and depth < agent.MAX_STEPS:
            await self._run_ronin_question(update, context, agent.diagnosis_followup(report), depth=depth + 1)

    async def _apply_bot_actions(self, update, context, actions, *, untrusted: bool = False):
        """Run bot commands requested by the AI (same approval rules as before)."""
        cmd_map = self._command_map()
        applied = []
        to_approve = []
        tainted = untrusted or llm.needs_tap()  # fixed before any action can change it
        for act in actions or []:
            raw_cmd = ""
            try:
                raw_cmd = act if isinstance(act, str) else str(act.get("command") or act.get("cmd") or "")
                parts = raw_cmd.strip().split()
                if not parts:
                    continue
                base = parts[0].lstrip("/").lower()
                args = parts[1:]
                handler_fn = cmd_map.get(base)
                if callable(handler_fn) and agent.needs_approval(raw_cmd, tainted or llm.needs_tap()):
                    to_approve.append(raw_cmd)
                elif callable(handler_fn):
                    old_args = getattr(context, "args", None)
                    context.args = args
                    try:
                        await handler_fn(update, context)
                        applied.append(raw_cmd if raw_cmd.startswith("/") else f"/{raw_cmd}")
                    finally:
                        context.args = old_args
            except Exception as exc:
                applied.append(f"{raw_cmd} (err: {exc})")
        return applied, to_approve

    async def _send_ronin_reply(self, update, reply: str) -> None:

        gif_path = Path("bot/samurai.gif")
        if gif_path.exists():
            try:
                with gif_path.open("rb") as f:
                    if len(reply) <= 1000:
                        await update.message.reply_animation(animation=f, caption=reply, parse_mode="Markdown")
                        return
                    else:
                        await update.message.reply_animation(animation=f)
            except Exception:
                pass
        try:
            await update.message.reply_text(reply[:4000], parse_mode="Markdown")
        except Exception:
            await update.message.reply_text(reply[:4000])  # bad Markdown must not eat the buttons

    async def _on_document_ask(self, update, context) -> None:
        msg = update.effective_message
        m = re.match(r"^/ask(?:@\w+)?(?:\s+|$)(.*)", msg.caption or "", re.S | re.I)
        if m:
            await agent.ask_about_document(self, update, context, msg.document, m.group(1).strip())

    async def _on_ronin_do(self, update, context) -> None:
        await agent.on_callback(self, update, context)

    async def _handle_ronin_chat(self, update, context) -> None:
        if not update.message or not update.message.text:
            return
        txt = update.message.text.strip()
        if await self._handle_stock_login_text(update, context, txt):
            return
        if await self._handle_youpick_text(update, context, txt):
            return
        if txt in ("⚔️ Ask", "Ask"):
            context.user_data["ronin_chat_active"] = True
            await update.message.reply_text(
                f"{'🔴' if ultron.active() else '⚔️'} *{ultron.name()} is listening.* Type anything you want to ask or discuss — no `/ask` needed!",
                parse_mode="Markdown",
            )
            return
        if txt.startswith("/"):
            return
        if txt in (QUICK_DASHBOARD, QUICK_STATUS, QUICK_RUN, QUICK_STOP, QUICK_MENU, "📊 Dashboard", "📈 Status", "▶️ Run", "⏹️ Stop", "Dashboard", "Status", "Run", "Stop", "Menu"):
            context.user_data["ronin_chat_active"] = False
            return
        await self._queue_ronin_text(update, context, txt)

    # ── burst handling: read everything first, then act once ──
    async def _queue_ronin_text(self, update, context, txt: str) -> None:
        uid = update.effective_user.id if update.effective_user else 0
        bufs = self.__dict__.setdefault("_ronin_bufs", {})
        buf = bufs.setdefault(uid, {"texts": [], "task": None, "update": None})
        buf["texts"].append(txt)
        buf["update"] = update
        if buf["task"] and not buf["task"].done():
            buf["task"].cancel()                       # still waiting: extend the window
        buf["task"] = asyncio.create_task(self._flush_ronin_buf(uid, context))

    async def _flush_ronin_buf(self, uid: int, context) -> None:
        try:
            await asyncio.sleep(RONIN_DEBOUNCE)
        except asyncio.CancelledError:
            return
        buf = self._ronin_bufs.get(uid)
        if not buf or not buf["texts"]:
            return
        texts, upd = buf["texts"], buf["update"]
        buf["texts"], buf["task"] = [], None            # from here a new message starts a new burst
        locks = self.__dict__.setdefault("_ronin_locks", {})
        async with locks.setdefault(uid, asyncio.Lock()):
            try:
                await self._process_ronin_text(upd, context, "\n".join(texts))
            except Exception:
                log.exception("ronin burst failed")
                try:
                    await upd.message.reply_text("⚠️ That one failed internally. Nothing half-applied was hidden: check /showconfig.")
                except Exception:
                    pass

    async def _on_command_block(self, update, context) -> None:
        """A message that starts with '/' but carries several commands (pasted block): handle it whole."""
        msg = update.message
        if not msg or not msg.text or not file_push.is_authorized(update):
            return
        blk = _blocks.parse(msg.text, available=set(self._command_map()))
        pending = bool(getattr(self, "_ronin_bufs", {}).get(update.effective_user.id, {}).get("texts"))
        if len(blk.cmds) >= 2 or (pending and msg.text.startswith("/")):
            await self._queue_ronin_text(update, context, msg.text)
            raise ApplicationHandlerStop

    async def _run_text_brain(self, update, context, question: str, *, allow_code_fallback: bool = True) -> None:
        """All free text goes through Freebuff first. Nova/other models only when it cannot answer."""
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        perm_action, rest = self._permission_text_action(question)
        if perm_action:
            uid = update.effective_user.id if update.effective_user else 0
            reply = await self._set_deep_permission(update, int(uid), perm_action == "on")
            msg = getattr(update, "message", None) or getattr(update, "effective_message", None)
            if msg is not None:
                await msg.reply_text(reply[:4000])
            if not rest or not re.search(r"[A-Za-z0-9]", rest):
                return
            question = rest
        from bot import stock_invest
        if stock_invest.looks_like_stock_request(question):
            reply = await asyncio.to_thread(stock_invest.handle_text, self._store, update.effective_user.id, question)
            if reply:
                self._append_chat_log("USER", question)
                self._append_chat_log("NOVA", reply)
                await update.message.reply_text(reply[:4000])
                return
        if freebuff_tasks.chat_available():
            if getattr(self, "_freebuff_busy", False):
                await update.message.reply_text("⏳ Freebuff is still working on the last task. Wait, or send /freebuff stop.")
                return
            self._append_chat_log("USER", question)
            await self._start_freebuff_job(update, context, question, chat_mode=True,
                                           fallback_text=question, fallback_allow_code=allow_code_fallback)
            return
        await self._fallback_text(update, context, question, allow_code=allow_code_fallback)

    async def _fallback_text(self, update, context, txt: str, *, allow_code: bool = True) -> None:
        """Nova / old code route. Runs only when Freebuff is missing, logged out or gave no reply."""
        if allow_code and ultron.route(txt) == "code":
            from bot import shell
            if shell.enabled():  # sandboxed write -> compile -> test -> stage (never pushes; you tap Push)
                context.args = txt.split()
                await ultron.cmd_code(update, context)
            else:                # sandbox off: fall back to the GitHub patch proposal flow
                await self._route_fix(update, context, txt)
            return
        await self._run_ronin_question(update, context, txt)

    async def _process_ronin_text(self, update, context, txt: str) -> None:
        blk = _blocks.parse(txt, available=set(self._command_map()))
        if blk.cmds and (txt.lstrip().startswith("/") or len(blk.cmds) >= 2) and file_push.is_authorized(update):
            await self._run_block(update, context, blk)
            return
        await self._run_text_brain(update, context, txt)

    async def _run_block(self, update, context, blk) -> None:
        """Run every parsed command in order, no AI in the loop, one summary back."""
        cmap = self._command_map()
        quiet = _Collector(update.message)
        shim = _NS(message=quiet, effective_message=quiet, callback_query=None,
                   effective_user=update.effective_user, effective_chat=update.effective_chat)
        rows, tap, allout_ok = [], [], False
        for cmd in blk.cmds:
            name, _, rest = cmd.lstrip("/").partition(" ")
            name = name.lower()
            if name in _blocks.NEEDS_TAP:
                tap.append(cmd)
                continue
            fn = cmap.get(name)
            if not callable(fn):
                rows.append(("⚠️", cmd, "unknown command"))
                continue
            quiet.out.clear()
            old_args = context.args
            context.args = rest.split()
            try:
                await fn(shim, context)
                txt = "\n".join(quiet.out)
                paras = [p for p in re.split(r"\n\s*\n", re.sub(r"<[^>]+>", "", txt)) if p.strip()]
                line = (paras[-1] if name == "allout" and paras else (txt.strip().splitlines() or [""])[0])
                line = re.sub(r"\s+", " ", _html.unescape(line)).strip()[:120]
                bad = bool(_BAD_LINE.search(line))
                rows.append(("⚠️" if bad else "✅", _blocks.redact(cmd), line if (bad or name in ("allout", "timezone", "risk")) else ""))
                allout_ok = allout_ok or (name == "allout" and not bad)
            except Exception as exc:
                log.exception("block command failed: %s", name)
                rows.append(("⚠️", _blocks.redact(cmd), str(exc)[:120]))
            finally:
                context.args = old_args
        lines = [f"⚔️ Block applied ({sum(r[0] == '✅' for r in rows)}/{len(rows)})"]
        for icon, c, note in rows:
            lines.append(f"{icon} {c}" + (f" — {note}" if note and note != c else ""))
        if any("use /stop" in r[2].lower() for r in rows):
            lines.append("\nEngine is running: /stop, then resend the block.")
        await update.message.reply_text("\n".join(lines))
        self._append_chat_log("NOVA", "\n".join(lines))
        if allout_ok:
            await self._allout_apply(update, [])        # one final snapshot with the buttons
        if tap:
            await agent.offer_batch(update, context, tap, 0)
        if _blocks.wants_ai(blk.rest):
            done = ", ".join(_blocks.redact(c) for c in blk.cmds)
            await self._run_text_brain(
                update, context,
                f"{blk.rest}\n\n[ALREADY EXECUTED, do not repeat: {done}]",
                allow_code_fallback=False)

    def _schedule_clean_stop(self, delay: float = 2.5) -> None:
        """Stop the polling loop cleanly so the host can start the newest code."""
        loop = asyncio.get_running_loop()
        loop.call_later(max(0.2, float(delay)), loop.stop)
        logging.getLogger(__name__).info("Clean stop scheduled in %.1fs for redeploy", delay)

    async def _cmd_redeploy(self, update, context) -> None:
        """Owner-only: save state, stop this copy and start the latest GitHub version."""
        msg = update.message
        allowed = file_push.is_authorized(update)
        if not allowed:
            try:  # no env allowlist yet: the private-bot gate already matched the claimed owner
                allowed = bool(self._access_allowed(update))
            except Exception:  # noqa: BLE001 - keep the command safe if storage fails
                allowed = False
        if not allowed:
            await msg.reply_text("🚫 Not authorized.")
            return
        from bot import cloud_store, redeploy
        if getattr(self, "_redeploying", False):
            await msg.reply_text("♻️ Redeploy is already starting.")
            return
        mode = redeploy.mode()
        if mode == "unsupported":
            await msg.reply_text(
                "⚠️ /redeploy cannot switch this copy to the latest GitHub version.\n"
                "• GitHub Actions: it works automatically.\n"
                "• Other cloud hosts: set REDEPLOY_HOOK_URL to the host deploy hook.\n"
                "• Local PC: pull the latest GitHub code and start the bot again."
            )
            return
        self._redeploying = True
        storage_path = os.getenv("STORAGE_PATH", "./data/bot.db")
        hook_sent = False
        try:
            latest = await asyncio.to_thread(redeploy.github_latest)
            sync = await asyncio.to_thread(cloud_store.sync_now, storage_path, only_changed=False)
            if mode == "actions" and not sync.get("enabled"):
                self._redeploying = False
                await msg.reply_text(
                    "❌ Redeploy cancelled: MONGODB_URI is not set. This cloud run cannot save "
                    "your state for the next run. The bot is still running."
                )
                return
            if sync.get("error") and (mode == "actions" or sync.get("enabled")):
                self._redeploying = False
                await msg.reply_text(
                    "❌ Redeploy cancelled: state backup failed: " + redeploy.short_error(sync.get("error"))
                    + "\nThe bot is still running. Try /redeploy again."
                )
                return
            if mode == "hook":
                ok, err = await asyncio.to_thread(redeploy.trigger_hook)
                if not ok:
                    self._redeploying = False
                    await msg.reply_text(
                        "❌ Redeploy hook failed: " + redeploy.short_error(err)
                        + "\nThe bot is still running."
                    )
                    return
                hook_sent = True
            branch = redeploy.branch()
            lines = ["♻️ Redeploy started."]
            if latest.get("ok"):
                lead = "Latest GitHub: " + str(latest.get("short") or "")
                note = str(latest.get("message") or "").strip()
                lines.append(lead + (" · " + note if note else ""))
                current = (os.getenv("GITHUB_SHA") or "").strip()[:7]
                if mode == "actions" and current and current == latest.get("short"):
                    lines.append("This run already uses that version. A fresh copy reloads code and state.")
            else:
                lines.append("The next run checks out the latest " + branch + " from GitHub.")
            if mode == "actions":
                changed = bool(sync.get("uploaded") or sync.get("deleted"))
                lines.append("State saved to MongoDB." if changed else "State is already up to date in MongoDB.")
                lines.append(
                    "This run stops cleanly now. GitHub Actions starts a fresh run on the latest "
                    + branch + ". It takes about 1–2 minutes. Your settings, accounts, brain and "
                    "memory come back from the backup."
                )
            else:
                if sync.get("enabled"):
                    changed = bool(sync.get("uploaded") or sync.get("deleted"))
                    lines.append("State is saved to MongoDB." if changed else "State is already up to date in MongoDB.")
                else:
                    lines.append("Cloud backup is off: this host keeps state only if it has a persistent disk.")
                lines.append("Deploy hook accepted. This copy stops now and the host starts the latest GitHub version.")
            try:
                await msg.reply_text("\n".join(lines))
            except Exception:  # noqa: BLE001 - keep the redeploy going if the notice fails
                logging.getLogger(__name__).exception("Redeploy notice could not be sent")
            self._schedule_clean_stop(2.5)
        except Exception as exc:  # noqa: BLE001 - never leave the bot half stopped
            logging.getLogger(__name__).exception("Redeploy failed")
            if hook_sent:
                # The host is already replacing this copy; do not claim it is still running.
                try:
                    await msg.reply_text("♻️ Deploy hook accepted, but the notice hit an error: " + redeploy.short_error(exc))
                except Exception:  # noqa: BLE001
                    pass
                self._schedule_clean_stop(1.0)
                return
            self._redeploying = False
            try:
                await msg.reply_text(
                    "❌ Redeploy failed before stopping: " + redeploy.short_error(exc)
                    + "\nThe bot is still running."
                )
            except Exception:  # noqa: BLE001
                pass

    # ── deep permission + approvals ──
    @staticmethod
    def _permission_text_action(text: str) -> tuple[str, str]:
        """Return ('on'|'off'|'', rest) for natural permission phrases. Questions never change it."""
        raw = (text or "").strip()
        if not raw or "?" in raw:
            return "", raw
        low = raw.lower()
        if re.match(r"^(do|did|does|have|has|are|is|was|were|can|could|would|will|should|why|what|when|where|who|how)\b", low) \
                and not re.match(r"^(do\s+it|do\s+whatever|act|work)\b", low):
            return "", raw
        revoke = (
            r"\b(?:permission\s+(?:off|removed|revoked|denied|is\s+off)|(?:deep\s+)?permission\s+(?:off|is\s+off)|no\s+permission|"
            r"revoke\s+(?:my\s+|the\s+|your\s+)?permission|remove\s+(?:my\s+|the\s+|your\s+)?permission|"
            r"ask\s+me\s+(?:first|before)|(?:you\s+|u\s+)?(?:do\s+not|don'?t|dont|did\s+not|didn'?t|didnt)\s+(?:got\s+|have\s+)?permission|"
            r"(?:i\s+)?(?:did\s+not|didn'?t|didnt|do\s+not|don'?t|dont)\s+give\s+you\s+permission|"
            r"(?:you\s+are|you'?re|u\s+are)\s+not\s+allowed|(?:do\s+not|don'?t|dont)\s+do\s+it\s+(?:by\s+)?yourself)\b"
        )
        m = re.search(revoke, raw, re.I)
        if m:
            rest = (raw[:m.start()] + " " + raw[m.end():]).strip(" \t,.;:!-\n")
            return "off", rest
        grant = (
            r"\b(?:you\s+got\s+(?:my\s+)?permission|u\s+got\s+(?:my\s+)?permission|you\s+have\s+(?:my\s+)?permission|"
            r"u\s+have\s+(?:my\s+)?permission|i\s+give\s+you\s+(?:deep\s+)?permission|permission\s+(?:granted|given|on)|"
            r"deep\s+permission\s+(?:on|granted)|you(?:'re|\s+are)\s+allowed|u\s+are\s+allowed|"
            r"(?:do\s+it|act|work)\s+(?:by\s+)?yourself|auto[-\s]?approve(?:\s+(?:on|everything|all))?|"
            r"you\s+can\s+do\s+it\s+(?:by\s+)?yourself)\b"
        )
        m = re.search(grant, raw, re.I)
        if m:
            rest = (raw[:m.start()] + " " + raw[m.end():]).strip(" \t,.;:!-\n")
            return "on", rest
        return "", raw

    async def _set_deep_permission(self, update, uid: int, on: bool) -> str:
        brain = Brain.for_store(self._store)
        if on:
            try:
                res, restart_error = await self._manager.apply_settings_change(
                    uid, lambda: brain.set_deep_permission(uid, True, self._store))
            except Exception:  # noqa: BLE001
                res = await asyncio.to_thread(brain.set_deep_permission, uid, True, self._store)
                restart_error = ""
            text = ("Deep permission is ON. I can now disable losing setups and change daily "
                    "and You pick plans by myself. I log every change. Send /permission off "
                    "to make me ask again.")
            for item in (res or {}).get("applied", []):
                text += "\n• Applied: " + str(item.get("summary") or item.get("title") or "pending request")[:500]
                if item.get("halted"):
                    try:
                        if self._manager.status(uid).running:
                            await self._manager.stop(uid)
                        text += " (Trading stopped: loss budget reached.)"
                    except Exception:  # noqa: BLE001
                        pass
            if restart_error:
                text += "\n⚠️ Trading did not start again: " + str(restart_error)[:200]
            return text
        await asyncio.to_thread(brain.set_deep_permission, uid, False, self._store)
        return ("Deep permission is OFF. I will ask you with a reason before disabling a setup "
                "or changing a deep plan. Tap Allow or Deny in my message.")

    async def _cmd_permission(self, update, context) -> None:
        if not (file_push.is_authorized(update) or self._access_allowed(update)):
            await update.message.reply_text("🚫 Not authorized.")
            return
        uid = update.effective_user.id
        arg = (context.args[0].lower() if getattr(context, "args", None) else "status")
        brain = Brain.for_store(self._store)
        if arg in ("on", "yes", "grant", "allow", "start"):
            text = await self._set_deep_permission(update, uid, True)
        elif arg in ("off", "no", "revoke", "stop", "ask"):
            text = await self._set_deep_permission(update, uid, False)
        else:
            on = await asyncio.to_thread(brain.deep_permission, uid)
            pending = await asyncio.to_thread(brain.pending_approvals, uid)
            text = ("Deep permission is ON. I can act on deep changes by myself." if on
                    else "Deep permission is OFF. I ask you with a reason before any deep change.")
            if pending:
                text += f"\nWaiting for your answer: {len(pending)}."
            text += "\nUse /permission on or /permission off."
        await update.message.reply_text(text[:4000])

    @staticmethod
    def _approval_message_text(a: dict) -> str:
        title = _esc(str(a.get("title") or "Approve this action?"))
        reason = _esc(str(a.get("reason") or ""))
        return (f"⚠️ <b>Approval needed</b>\n<b>{title}</b>\n\n{reason}\n\n"
                "Deep permission is OFF. I will not make this change unless you tap Allow.\n"
                "Tip: send “you got permission” to let me act by myself, or /permission off to ask again.")

    async def _notify_pending_approvals(self, app) -> int:
        """Send each unnotified pending approval to its owner once, with Allow/Deny buttons."""
        brain = Brain.for_store(self._store)
        rows = await asyncio.to_thread(brain.unnotified_approvals, 20)
        sent = 0
        logger = logging.getLogger(__name__)
        for a in rows:
            uid = int(a.get("user_id") or 0)
            aid = int(a.get("id") or 0)
            if not uid or not aid:
                continue
            text = self._approval_message_text(a)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Allow", callback_data=f"perm:yes:{aid}"),
                InlineKeyboardButton("❌ Deny", callback_data=f"perm:no:{aid}"),
            ]])
            targets = [uid]
            env_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
            if env_chat.lstrip("-").isdigit() and int(env_chat) != uid:
                targets.append(int(env_chat))
            delivered = False
            permanent = False
            for chat_id in targets:
                try:
                    await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb)
                    delivered = True
                    break
                except BadRequest:
                    permanent = True
                    continue
                except Exception as exc:  # noqa: BLE001 - retry transient errors on the next loop
                    logger.warning("Approval notice failed for %s: %s", uid, exc)
                    break
            if delivered:
                sent += 1
                await asyncio.to_thread(brain.mark_approval_notified, aid)
            elif permanent:
                logger.warning("Approval %s could not be sent to chat %s", aid, uid)
                await asyncio.to_thread(brain.mark_approval_notified, aid)
        return sent

    async def _approval_loop(self, app) -> None:
        while True:
            try:
                await self._notify_pending_approvals(app)
                await self._notify_pending_changes(app)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - notifier must never stop the bot
                logging.getLogger(__name__).exception("Approval notification loop failed")
            await asyncio.sleep(5)

    @staticmethod
    def _change_message_text(c: dict) -> str:
        title = _esc(str(c.get("title") or "Bot change"))
        summary = _esc(str(c.get("summary") or ""))
        return (f"🔧 <b>Bot change #{int(c.get('id') or 0)}</b>\n<b>{title}</b>\n{summary[:1800]}\n\n"
                "Tap Revert to undo it, or send /changes to see all changes.")

    async def _notify_pending_changes(self, app) -> int:
        """Send a short note with a Revert button for each new deep change."""
        brain = Brain.for_store(self._store)
        rows = await asyncio.to_thread(brain.unnotified_changes, 20)
        sent = 0
        logger = logging.getLogger(__name__)
        for c in rows:
            uid = int(c.get("user_id") or 0)
            cid = int(c.get("id") or 0)
            if not uid or not cid:
                continue
            text = self._change_message_text(c)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("↩️ Revert this change", callback_data=f"change:undo:{cid}"),
            ]])
            targets = [uid]
            env_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
            if env_chat.lstrip("-").isdigit() and int(env_chat) != uid:
                targets.append(int(env_chat))
            delivered = False
            permanent = False
            for chat_id in targets:
                try:
                    await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb)
                    delivered = True
                    break
                except BadRequest:
                    permanent = True
                    continue
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Change note failed for %s: %s", uid, exc)
                    break
            if delivered:
                sent += 1
                await asyncio.to_thread(brain.mark_change_notified, cid)
            elif permanent:
                logger.warning("Change %s could not be sent to chat %s", cid, uid)
                await asyncio.to_thread(brain.mark_change_notified, cid)
        return sent

    async def _cmd_changes(self, update, context) -> None:
        if not (file_push.is_authorized(update) or self._access_allowed(update)):
            await update.message.reply_text("🚫 Not authorized.")
            return
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        rows = await asyncio.to_thread(brain.changes, uid, 12)
        if not rows:
            await update.message.reply_text("No bot changes yet. I will tell you here when I change a setup or rule.")
            return
        lines = ["Recent bot changes (newest first):"]
        active = []
        for c in rows:
            status = "REVERTED" if c.get("reverted") else "ACTIVE"
            lines.append(f"#{c['id']} [{status}] {c['title']}\n  {str(c.get('summary') or '')[:260]}")
            if not c.get("reverted"):
                active.append(c)
        lines.append("\nRevert: /revert <number> or /revert for the newest active change."
                     "\nRevert all: /resetchanges")
        kb = None
        if active:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"↩️ Revert #{c['id']}", callback_data=f"change:undo:{c['id']}")]
                for c in active[:5]
            ])
        try:
            await update.message.reply_text("\n".join(lines)[:4000], reply_markup=kb)
        except Exception:  # noqa: BLE001
            await update.message.reply_text("\n".join(lines)[:4000])

    async def _cmd_revert(self, update, context) -> None:
        if not (file_push.is_authorized(update) or self._access_allowed(update)):
            await update.message.reply_text("🚫 Not authorized.")
            return
        uid = update.effective_user.id
        args = getattr(context, "args", None) or []
        change_id = 0
        if args:
            if not str(args[0]).lstrip("#").isdigit():
                await update.message.reply_text("Usage: /revert [change number]\nSend /changes to see the numbers.")
                return
            change_id = int(str(args[0]).lstrip("#"))
        brain = Brain.for_store(self._store)
        try:
            res, restart_error = await self._manager.apply_settings_change(
                uid, lambda: (brain.revert_change(uid, change_id, store=self._store) if change_id
                              else brain.revert_latest_change(uid, store=self._store)))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("Revert failed")
            await update.message.reply_text("⚠️ Could not revert: " + str(exc)[:200])
            return
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "Change not found."
            await update.message.reply_text("⚠️ " + str(err)[:300])
            return
        text = f"↩️ Reverted change #{res['id']}: {res['summary']}"
        if res.get("kind") == "youpick_update":
            text += "\nIf trading was stopped, send /run to start it."
        if restart_error:
            text += f"\n⚠️ Trading did not start again: {str(restart_error)[:200]}"
        await update.message.reply_text(text[:4000])

    async def _cmd_reset_changes(self, update, context) -> None:
        if not (file_push.is_authorized(update) or self._access_allowed(update)):
            await update.message.reply_text("🚫 Not authorized.")
            return
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        try:
            res, restart_error = await self._manager.apply_settings_change(
                uid, lambda: brain.reset_changes(uid, store=self._store))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("Reset changes failed")
            await update.message.reply_text("⚠️ Could not reset changes: " + str(exc)[:200])
            return
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "No active changes to reset."
            await update.message.reply_text("⚠️ " + str(err)[:300])
            return
        reverted = res.get("reverted") or []
        failed = res.get("failed") or []
        lines = [f"↩️ Reset {len(reverted)} change{'s' if len(reverted) != 1 else ''}. "
                 "The bot is back to how it was before them."]
        for item in reverted[:15]:
            lines.append(f"#{item['id']} {item['title']}")
        if len(reverted) > 15:
            lines.append(f"... and {len(reverted) - 15} more")
        if failed:
            lines.append("")
            lines.append(f"⚠️ {len(failed)} change{'s' if len(failed) != 1 else ''} could not be reverted:")
            for item in failed[:5]:
                lines.append(f"#{item['id']} {item['title']}: {str(item.get('error') or '')[:120]}")
        if any(item.get("kind") == "youpick_update" for item in reverted):
            lines.append("If trading was stopped, send /run to start it.")
        if restart_error:
            lines.append(f"⚠️ Trading did not start again: {str(restart_error)[:200]}")
        await update.message.reply_text("\n".join(lines)[:4000])

    async def _on_change_callback(self, update, context) -> None:
        q = update.callback_query
        if not self._access_allowed(update):
            await q.answer("Not authorized", show_alert=True)
            return
        try:  # an old button tap must still do its job
            await q.answer()
        except Exception:  # noqa: BLE001 - Telegram drops answers for old taps only
            pass
        parts = str(q.data or "").split(":")
        try:
            cid = int(parts[2]) if len(parts) == 3 and parts[1] == "undo" else 0
        except ValueError:
            cid = 0
        if cid <= 0:
            await q.edit_message_text("⚠️ Bad revert button.")
            return
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        try:
            res, restart_error = await self._manager.apply_settings_change(
                uid, lambda: brain.revert_change(uid, cid, store=self._store))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("Revert callback failed")
            await q.edit_message_text("⚠️ Could not revert: " + str(exc)[:200])
            return
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "Change not found."
            await q.edit_message_text("⚠️ " + str(err)[:300])
            return
        text = f"↩️ <b>Reverted change #{cid}</b>\n{_esc(str(res.get('summary') or '')[:2000])}"
        if res.get("kind") == "youpick_update":
            text += "\nIf trading was stopped, send /run to start it."
        if restart_error:
            text += "\n⚠️ Trading did not start again: " + _esc(str(restart_error)[:200])
        try:
            await q.edit_message_text(text[:4000], parse_mode="HTML")
        except Exception:  # noqa: BLE001
            try:
                await q.edit_message_text(text[:3500])
            except Exception:
                pass

    async def _on_permission_callback(self, update, context) -> None:
        q = update.callback_query
        if not self._access_allowed(update):
            await q.answer("Not authorized", show_alert=True)
            return
        try:  # an old button tap must still do its job
            await q.answer()
        except Exception:  # noqa: BLE001 - Telegram drops answers for old taps only
            pass
        parts = str(q.data or "").split(":")
        approved = parts[1] == "yes" if len(parts) == 3 and parts[1] in ("yes", "no") else None
        try:
            aid = int(parts[2])
        except (IndexError, ValueError):
            aid = 0
        if approved is None or aid <= 0:
            await q.edit_message_text("⚠️ Bad approval button.")
            return
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        restart_error = ""
        try:
            if approved:
                res, restart_error = await self._manager.apply_settings_change(
                    uid, lambda: brain.resolve_approval(uid, aid, True, store=self._store))
            else:
                res = await asyncio.to_thread(lambda: brain.resolve_approval(uid, aid, False, store=self._store))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("Approval callback failed")
            await q.edit_message_text("⚠️ Could not handle approval: " + str(exc)[:200])
            return
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "Request not found."
            await q.edit_message_text("⚠️ " + str(err)[:300])
            return
        title = str(res.get("title") or "Approval")
        summary = str(res.get("summary") or "")
        head = "✅" if res.get("approved") else "❌"
        verb = "Allowed" if res.get("approved") else "Denied"
        text = f"{head} <b>{verb}: {_esc(title)}</b>\n{_esc(summary[:2000])}"
        if res.get("halted"):
            try:
                if self._manager.status(uid).running:
                    await self._manager.stop(uid)
                text += "\n⏹ Trading stopped: loss budget reached."
            except Exception:  # noqa: BLE001
                pass
        if res.get("change_id"):
            text += f"\nChange #{res['change_id']} saved. Revert it with /revert {res['change_id']} or the Revert button in the change note."
        if restart_error:
            text += "\n⚠️ Trading did not start again: " + _esc(str(restart_error)[:200])
        try:
            await q.edit_message_text(text[:4000], parse_mode="HTML")
        except Exception:  # noqa: BLE001
            try:
                await q.edit_message_text((text[:3500] + ("\nTrading did not start again." if restart_error else "")))
            except Exception:
                pass

    async def _propose_fix_ui(self, update, context, instruction: str) -> None:
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized. Set TELEGRAM_CHAT_ID env var to your Telegram id.")
            return
        await update.message.reply_text(f"🛠️ *{ultron.name()} is inspecting GitHub code & preparing a verified patch...*", parse_mode="Markdown")
        try:
            patch = propose_github_fix(instruction, chat_history=self._get_chat_history_text())
        except Exception as exc:
            await update.message.reply_text(f"⚠️ *Could not prepare patch:* `{exc}`", parse_mode="Markdown")
            return
        context.user_data["pending_gh_patch"] = patch
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Approve & Push Fix", callback_data="ronin_fix:approve"),
                InlineKeyboardButton("❌ Cancel", callback_data="ronin_fix:cancel"),
            ]
        ])
        msg = (
            f"⚔️ *ULTRON RONIN SELF-PATCH READY*\n\n"
            f"• *File:* `{patch['file_path']}`\n"
            f"• *Syntax Check:* `PASSED ✅`\n"
            f"• *Fix:* {patch['summary']}\n\n"
            "Tap below to commit directly to GitHub and trigger Render redeploy:"
        )
        await update.message.reply_text(msg, reply_markup=kb, parse_mode="Markdown")

    async def _cmd_fix(self, update, context) -> None:
        if await file_push.handle_fix_command(update, context):
            return
        instr = " ".join(context.args or []).strip() or "Fix the most recent runtime error"
        await self._route_fix(update, context, instr)

    async def _route_fix(self, update, context, instruction: str) -> None:
        """Let the AI pick: diagnose, shell or code patch."""
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized. Set TELEGRAM_CHAT_ID env var to your Telegram id.")
            return
        await self._run_ronin_question(update, context, agent.fix_request(instruction, get_last_runtime_error()))

    async def _fix_direct(self, update, context) -> None:
        """The /fix action when the AI (or a Run button) calls it: go straight to the patcher."""
        if await file_push.handle_fix_command(update, context):
            return
        instr = " ".join(context.args or []).strip() or "Fix the most recent runtime error"
        await self._propose_fix_ui(update, context, instr)

    async def _on_ronin_fix_callback(self, update, context) -> None:
        q = update.callback_query
        if not file_push.is_authorized(update):
            await q.answer("Not authorized", show_alert=True)
            return
        try:  # an old button tap must still do its job
            await q.answer()
        except Exception:  # noqa: BLE001 - Telegram drops answers for old taps only
            pass
        if q.data == "ronin_fix:cancel":
            context.user_data.pop("pending_gh_patch", None)
            await q.edit_message_text("❌ *Patch cancelled.* Nothing was pushed to GitHub.", parse_mode="Markdown")
            return
        patch = context.user_data.pop("pending_gh_patch", None)
        if not patch:
            await q.edit_message_text("⚠️ *Patch expired or already applied.*", parse_mode="Markdown")
            return
        try:
            commit_url = commit_github_fix(patch)
            await q.edit_message_text(
                f"✅ *Pushed to GitHub!* Render is redeploying now.\n• *File:* `{patch['file_path']}`\n• *Commit:* {commit_url}",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await q.edit_message_text(f"❌ *GitHub push failed:* `{exc}`", parse_mode="Markdown")
    async def _cmd_ask(self, update, context) -> None:
        question = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        replied = getattr(update.message, "reply_to_message", None)
        if replied is not None and getattr(replied, "document", None):
            await agent.ask_about_document(self, update, context, replied.document, question)
            return
        if not question:
            await update.message.reply_text(f"Ask {ultron.name()} anything — or just type without `/ask`!", parse_mode="Markdown")
            return
        await self._run_text_brain(update, context, question)

    @staticmethod
    def _freebuff_env() -> dict:
        return freebuff_tasks.freebuff_env()

    @staticmethod
    def _run_freebuff_login(notify, timeout: int = 300) -> str:
        """Run `freebuff login` in a pty; push any login URL/code to `notify` as soon as it appears."""
        return freebuff_tasks.run_freebuff_login(notify, timeout=timeout)

    @staticmethod
    def _run_freebuff_pty(prompt: str, timeout: int | None = None, notify=None, cwd: str | None = None) -> str:
        """Drive the freebuff TUI in a pty: wait until ready, type the task, wait until done, return the reply."""
        out, status = freebuff_tasks.run_freebuff_pty(prompt, timeout=timeout, notify=notify, cwd=cwd)
        TelegramTradingBot._fb_status = status
        return out

    async def _cmd_freebuff(self, update, context) -> None:
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        prompt = " ".join(context.args or []).strip()
        if not prompt:
            await update.message.reply_text(
                "Usage: /freebuff login | status | stop | reset | logout\n"
                "Free text chat uses Freebuff's official Developer API when FREEBUFF_API_KEY is set.")
            return
        _home = self._freebuff_env().get("HOME", "")
        if prompt.lower() == "login":
            loop = asyncio.get_running_loop()

            def _notify(msg: str) -> None:
                asyncio.run_coroutine_threadsafe(update.message.reply_text(msg), loop)

            await update.message.reply_text("🔑 Starting Freebuff login (up to 5 min)...")
            try:
                tail = await asyncio.to_thread(self._run_freebuff_login, _notify)
                await update.message.reply_text(f"<pre>{_html.escape(tail)}</pre>", parse_mode="HTML")
                await asyncio.to_thread(freebuff_tasks.backup_login, _home)
                saved = (freebuff_tasks.login_files(_home)
                         or [str(f) for f in (freebuff_tasks.store_dir() / "login-backup").rglob("*") if f.is_file()])
                await update.message.reply_text(
                    ("🔐 Login saved (backed up to the data volume):\n" + "\n".join(f"• {f}" for f in saved[:3]) if saved
                     else "⚠️ Couldn't find a saved login file - check /freebuff status after a run.")
                    + "\n" + freebuff_tasks.volume_line())
            except FileNotFoundError:
                await update.message.reply_text("⚠️ freebuff not found. Rebuild/redeploy or install via /sh.")
            except Exception as exc:
                await update.message.reply_text(f"❌ Freebuff login error: {_html.escape(str(exc))}", parse_mode="HTML")
            return
        sub = prompt.lower()
        if sub == "stop":
            if getattr(self, "_freebuff_busy", False):
                freebuff_tasks.STOP.set()
                await update.message.reply_text("🛑 Stopping Freebuff... progress and edits will be saved.")
            else:
                await update.message.reply_text("Freebuff isn't running.")
            return
        if sub in ("status", "plan"):
            login_txt = "🔐 Freebuff login: saved ✓" if freebuff_tasks.is_logged_in(_home) else "🔐 Freebuff login: not saved (send /freebuff login)"
            txt = (login_txt + "\n" + freebuff_tasks.volume_line() + "\n" + seed_data.status_line() + "\n\n"
                   + freebuff_tasks.read_tasks())
            await update.message.reply_text(f"<pre>{_html.escape(txt[-3800:])}</pre>", parse_mode="HTML")
            return
        if sub in ("logout", "signout"):
            if getattr(self, "_freebuff_busy", False):
                await update.message.reply_text("Stop it first: /freebuff stop")
                return
            removed = await asyncio.to_thread(freebuff_tasks.logout, _home)
            await update.message.reply_text(
                ("🗑 Removed saved freebuff login:\n" + "\n".join(f"• {r}" for r in removed[:5])) if removed
                else "No saved freebuff login found.")
            return
        if sub in ("clear", "reset"):
            if getattr(self, "_freebuff_busy", False):
                await update.message.reply_text("Stop it first: /freebuff stop")
                return
            freebuff_tasks.reset_plan()
            await update.message.reply_text("🧹 Freebuff plan and task log cleared.")
            return
        if sub == "resume":
            prompt = "Continue the unfinished plan in .freebuff/TASKS.md from the first unticked item. The previous run was interrupted."
        await self._start_freebuff_job(update, context, prompt, chat_mode=False)

    async def _start_freebuff_job(self, update, context, prompt: str, *, chat_mode: bool = False,
                                  fallback_text: str | None = None, fallback_allow_code: bool = True) -> None:
        if not chat_mode:
            await update.message.reply_text(
                "⚠️ Freebuff CLI tasks cannot be driven by a bot: Freebuff free mode refuses them and records account strikes.\n"
                "Free text chat uses Freebuff's official Developer API when FREEBUFF_API_KEY is set. "
                "/freebuff login, status, stop, reset and logout still work.")
            return
        if getattr(self, "_freebuff_busy", False):
            await update.message.reply_text(
                "⏳ Freebuff is still working on the last task. Wait, or send /freebuff stop." if chat_mode
                else "⏳ Freebuff is already running a task. /freebuff stop to cancel it.")
            return
        # Chat goes through Freebuff's official Developer API; edit mode (staged diffs) only exists for CLI tasks,
        # which are disabled because the Freebuff free tier refuses bot-driven CLI use.
        edit_mode = shell.enabled() and not chat_mode
        ws = sh_state = None
        if edit_mode:
            ws = shell._ws(update.effective_user.id)
            sh_state = shell._state(context.user_data)
            if sh_state["base"] is None or not ws.exists():
                await update.message.reply_text("⬇️ Syncing workspace from GitHub…")
                try:
                    sh_state["base"] = await asyncio.to_thread(lambda: shell.sync_workspace(ws, file_push.get_github()))
                    sh_state["cwd"] = ""
                    file_push._clear(context.user_data)
                    restored = await asyncio.to_thread(freebuff_tasks.restore_pending, ws, sh_state["base"])
                    if restored:
                        await update.message.reply_text(
                            "♻️ Restored unpushed edits from the last run:\n" + "\n".join(f"• {r}" for r in restored[:15]))
                except Exception as exc:
                    await update.message.reply_text(f"❌ Couldn't sync repo ({_html.escape(str(exc))}). Running read-only in the app folder.", parse_mode="HTML")
                    edit_mode = False
        if edit_mode and not (ws / ".git").exists() and shutil.which("git"):
            try:  # freebuff needs a recognizable project root; shell.link_git can fail silently
                await asyncio.to_thread(
                    lambda: __import__("subprocess").run(["git", "init", "-q"], cwd=str(ws), capture_output=True, timeout=30))
            except Exception:
                pass
        was_cut = freebuff_tasks.begin(prompt)
        if was_cut and not chat_mode:
            await update.message.reply_text("♻️ Last run was cut off (redeploy/crash). Its plan and progress are in the task log.")
        extra = history = commands = ""
        if chat_mode:
            uid_ = update.effective_user.id if update.effective_user else 0
            try:
                from bot import nova, partner
                st_ = getattr(self, "_store", None)
                mgr_ = getattr(self, "_manager", None)
                raw_state = ""
                if st_ is not None and mgr_ is not None:
                    raw_state = await asyncio.to_thread(partner.live_state, st_, mgr_, uid_)
                if st_ is not None:
                    try:
                        cfg_ = st_.get_user_config(uid_)
                        if cfg_:
                            raw_state += f"\nConfigured symbol: {cfg_.strategy.symbol}"
                    except Exception:
                        pass
                extra = await asyncio.to_thread(nova.freebuff_context, prompt, context=raw_state,
                                                 uid=uid_, store=st_, manager=mgr_)
            except Exception:
                log.debug("freebuff chat context unavailable", exc_info=True)
            try:
                history = self._get_chat_history_text(prompt)
            except Exception:
                history = ""
            try:
                commands = ", ".join(f"/{k}" for k in sorted(self._command_map()))
            except Exception:
                commands = ""
        if edit_mode:
            try:
                freebuff_tasks.put_in_workspace(ws)
            except OSError:
                pass
            if chat_mode:
                try:
                    freebuff_tasks.write_chat_context(ws, extra=extra, history=history, commands=commands,
                                                      prompt=prompt)
                except OSError:
                    pass
                task = freebuff_tasks.build_chat_task(prompt, edit_mode=True)
            else:
                task = ("First read .freebuff/TASKS.md: follow and keep updating its Plan checklist (tick done items). "
                        "Edit the files in this repo directly to complete the task. Do not run git push or git commit. "
                        "Do not delete working features, only improve them. Task: " + prompt)
        else:
            task = (freebuff_tasks.build_chat_task(prompt, edit_mode=False, extra=extra, history=history,
                                                   commands=commands) if chat_mode else prompt)
        if chat_mode:
            await update.message.reply_text("⚡ Freebuff is thinking as Nova..." +
                                            (" — changes get staged for Push" if edit_mode else " (read-only)"))
        else:
            await update.message.reply_text("⚡ Asking Freebuff..." + (" (edit mode: changes get staged for Push)" if edit_mode else " (read-only)"))
        loop = asyncio.get_running_loop()

        def _snap() -> None:
            """Save progress so a timeout/redeploy never loses the plan or the edits."""
            if not edit_mode:
                return
            try:
                freebuff_tasks.collect_from_workspace(ws)
                ch, dl, _n = shell.scan_changes(ws, sh_state["base"])
                ch = {k: v for k, v in ch.items() if not k.startswith(".freebuff/")}
                dl = {k for k in dl if not k.startswith(".freebuff/")}
                freebuff_tasks.save_pending(ch, dl if len(dl) <= 20 else set(), sh_state["base"])
            except Exception:
                pass

        def _ping(msg: str) -> None:
            tail = msg.split("\n", 1)[1] if "\n" in msg else ""
            try:
                freebuff_tasks.checkpoint(tail)
            except Exception:
                pass
            _snap()
            asyncio.run_coroutine_threadsafe(update.message.reply_text(msg), loop)

        async def _job() -> None:
            fallback_reason = ""
            try:
                if chat_mode:
                    out, status = await asyncio.to_thread(
                        freebuff_tasks.ask_readonly, prompt, extra=extra, history=history,
                        commands=commands, root=str(Path(__file__).resolve().parents[1]),
                        timeout=freebuff_tasks.chat_timeout())
                else:
                    out = await asyncio.to_thread(
                        self._run_freebuff_pty, task, None, _ping, str(ws) if edit_mode else None)
                    status = getattr(TelegramTradingBot, "_fb_status", "done")
                clean_out, actions = (ultron.split_actions(out) if chat_mode else (out, []))
                if edit_mode:
                    await asyncio.to_thread(freebuff_tasks.collect_from_workspace, ws)
                    await asyncio.to_thread(_snap)
                freebuff_tasks.finish(status, "\n".join(out.splitlines()[-25:]))
                st = None
                has_changes = False
                if edit_mode:
                    fb_dir = ws / ".freebuff"
                    if fb_dir.exists() and not any(k.startswith(".freebuff/") for k in sh_state["base"]):
                        shutil.rmtree(fb_dir, ignore_errors=True)
                    st = file_push._stage(context.user_data)
                    keep_msg = st.get("msg", "")
                    await asyncio.to_thread(shell.stage_changes, st, ws, sh_state["base"])
                    for k in [k for k in st["files"] if k.startswith(".freebuff/")]:
                        st["files"].pop(k, None)
                    for k in [k for k in st["deletes"] if k.startswith(".freebuff/")]:
                        st["deletes"].discard(k)
                    st["report"][:] = [r for r in st["report"] if ".freebuff/" not in r]
                    st["msg"] = keep_msg
                    has_changes = bool(st["files"] or st["deletes"])
                if chat_mode and status != "done" and not has_changes and fallback_text is not None:
                    fallback_reason = status or "no_reply"
                elif chat_mode and status == "done":
                    applied, to_approve = await self._apply_bot_actions(update, context, actions)
                    reply = clean_out.strip() or "(No reply from Freebuff)"
                    if applied:
                        reply += "\n\nExecuted commands:\n" + "\n".join(f"• {a}" for a in applied)
                    chunks = [reply[i:i + 3800] for i in range(0, len(reply), 3800)] or ["(No reply from Freebuff)"]
                    for chunk in chunks[-3:]:
                        await update.message.reply_text(chunk)
                    self._append_chat_log("NOVA", reply)
                    context.user_data["last_reply"] = reply
                    if context.user_data.get("voice_mode") == "on":
                        try:
                            await media.speak(update.message, reply)
                        except Exception:
                            pass
                    if len(to_approve) == 1:
                        await agent.offer(update, context, to_approve[0], 0)
                    elif to_approve:
                        await agent.offer_batch(update, context, to_approve, 0)
                else:
                    chunks = [clean_out[i:i + 3800] for i in range(0, len(clean_out), 3800)] or ["(No output from freebuff)"]
                    for chunk in chunks[-3:]:
                        if chat_mode:
                            await update.message.reply_text(chunk)
                        else:
                            await update.message.reply_text(f"<pre>{_html.escape(chunk)}</pre>", parse_mode="HTML")
                    if status in ("timeout", "stopped", "no_reply", "exited"):
                        await update.message.reply_text(
                            {"timeout": "⏱ Timed out", "stopped": "🛑 Stopped",
                             "no_reply": "⚠️ No reply from freebuff",
                             "exited": "⚠️ Freebuff exited before finishing"}[status]
                            + " - plan, progress and edits are saved. Send /freebuff resume to continue (survives redeploys).")
                if edit_mode:
                    if has_changes:
                        await update.message.reply_text(
                            file_push.build_summary(st), parse_mode="HTML",
                            reply_markup=file_push._kb(len(st["files"]) + len(st["deletes"])))
                    elif not chat_mode:
                        await update.message.reply_text("ℹ️ Freebuff didn't change any files.")
            except FileNotFoundError:
                freebuff_tasks.finish("error", "freebuff not found")
                if chat_mode and fallback_text is not None:
                    fallback_reason = "missing"
                else:
                    await update.message.reply_text(
                        "⚠️ freebuff not found. Rebuild/redeploy (Dockerfile installs it) or install via /sh.")
            except Exception as exc:
                try:
                    freebuff_tasks.finish("error", str(exc))
                except Exception:
                    pass
                await update.message.reply_text(f"❌ Freebuff error: {_html.escape(str(exc))}", parse_mode="HTML")
            finally:
                self._freebuff_busy = False
                freebuff_tasks.CHAT_BUSY.clear()
                try:
                    freebuff_tasks.backup_login(freebuff_tasks.freebuff_home())
                except Exception:
                    pass
            if fallback_reason:
                note = {"login": "⚠️ Freebuff isn't logged in. Using Nova fallback. Send /freebuff login to restore Freebuff.",
                        "no_reply": "⚠️ Freebuff gave no reply. Using Nova fallback.",
                        "missing": "⚠️ Freebuff is not installed. Using Nova fallback."}.get(fallback_reason, "⚠️ Using Nova fallback.")
                await update.message.reply_text(note)
                await self._fallback_text(update, context, fallback_text, allow_code=fallback_allow_code)

        # run in the background so the bot keeps taking other commands meanwhile
        self._freebuff_busy = True
        freebuff_tasks.CHAT_BUSY.set()
        task_ref = asyncio.create_task(_job())
        self._bg_tasks = getattr(self, "_bg_tasks", set())
        self._bg_tasks.add(task_ref)
        task_ref.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    def _desk_usage() -> str:
        return (
            "🗂 <b>Quant Desk</b>\n"
            "<code>/desk</code> — board and library\n"
            "<code>/desk run &lt;role|all&gt; [topic]</code> — run one AI role or the full swarm\n"
            "<code>/desk card &lt;id&gt;</code> — card, warnings and last log lines\n"
            "<code>/desk idea &lt;title&gt; | &lt;thesis&gt;</code> — put a new lead on the board\n"
            "<code>/desk doc &lt;role|charter|design|pipeline&gt;</code> — read a playbook or document\n"
            "<code>/desk library</code> — desk-approved strategies (winning recently first)\n"
            "<code>/desk learn</code> — learned setups, missed-move shadows and win study\n"
            "Roles: scout, designer, analyst, builder, verifier, quant, portfolio-manager, "
            "prop-strategist, head-of-desk.\n"
            "Visual desk: Mainframe → <b>Quant Desk</b>."
        )

    @staticmethod
    def _desk_run_text(res, label: str = "") -> str:
        if not isinstance(res, dict):
            return _esc(str(res))[:3900]
        lines: list[str] = []
        roles = res.get("roles")
        if isinstance(roles, dict) and roles:
            lines.append("🗂 <b>Quant Desk swarm</b>")
            for key, r in roles.items():
                if not isinstance(r, dict):
                    continue
                icon = "✅" if r.get("ok") else "⚠️"
                acts = r.get("actions") or []
                detail = "; ".join(str(a) for a in acts) if acts else str(r.get("error") or r.get("summary") or "no work waiting")
                lines.append(f"{icon} <b>{_esc(key)}</b> — {_esc(detail[:280])}")
            for err in res.get("errors") or []:
                lines.append(f"⚠️ {_esc(str(err)[:280])}")
        else:
            icon = "✅" if res.get("ok") else "⚠️"
            name = str(res.get("name") or label or "desk")
            acts = res.get("actions") or []
            detail = "; ".join(str(a) for a in acts) if acts else str(res.get("error") or res.get("summary") or "done")
            lines.append(f"{icon} <b>{_esc(name)}</b> — {_esc(detail[:600])}")
        text = "\n".join(lines) or "No actions."
        return text[:3900]

    async def _cmd_desk(self, update, context) -> None:
        """Quant Desk: board, AI roles, cards, ideas, playbooks and library."""
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        args = [str(a) for a in (getattr(context, "args", None) or [])]
        sub = args[0].lower().lstrip("/") if args else ""
        try:
            if not sub or sub in ("board", "status"):
                await update.message.reply_text((desk.status_text() or "Quant Desk is empty.")[:3900], parse_mode="HTML")
                return
            if sub in ("help", "?"):
                await update.message.reply_text(self._desk_usage(), parse_mode="HTML")
                return
            if sub == "run":
                role = args[1].strip().lower() if len(args) > 1 else "all"
                topic = " ".join(args[2:]).strip()
                if role in ("all", "swarm", "desk"):
                    res = await asyncio.to_thread(desk.run_swarm, topic)
                else:
                    res = await asyncio.to_thread(desk.run_role, role, topic)
                await update.message.reply_text(self._desk_run_text(res, role), parse_mode="HTML")
                return
            if sub == "idea" or sub == "new":
                body = " ".join(args[1:]).strip()
                if not body:
                    await update.message.reply_text("Usage: /desk idea <title> | <thesis>")
                    return
                title, _, thesis = body.partition("|")
                res = await asyncio.to_thread(
                    desk.create_lead, title.strip(), thesis.strip(), "owner via Telegram", "owner")
                if isinstance(res, dict) and res.get("ok"):
                    cid = res.get("card") or ""
                    await update.message.reply_text(
                        f"🗂 New lead <code>{_esc(cid)}</code> added to 1-research/ready.\n"
                        "Run <code>/desk run analyst</code> to pick it up.", parse_mode="HTML")
                else:
                    err = res.get("error") if isinstance(res, dict) else res
                    await update.message.reply_text(f"⚠️ Could not add the idea: {_esc(str(err or 'unknown error')[:200])}", parse_mode="HTML")
                return
            if sub == "card":
                cid = args[1].strip().upper() if len(args) > 1 else ""
                if not cid:
                    await update.message.reply_text("Usage: /desk card <id>\n" + self._desk_usage(), parse_mode="HTML")
                    return
                card = await asyncio.to_thread(desk.get_card, cid)
                if not card:
                    b = await asyncio.to_thread(desk.board)
                    open_cards = [c for c in (b.get("cards") or []) if c.get("stage") not in ("library", "parked", "retired")]
                    lines = [f"⚠️ Card <code>{_esc(cid)}</code> not found."]
                    if open_cards:
                        lines.append("Open cards:")
                        lines += [f"• <code>{_esc(c['id'])}</code> {_esc(c.get('title', ''))} — {_esc(c.get('location', ''))}" for c in open_cards[:10]]
                    else:
                        lines.append("No open cards. Use /desk to see the library.")
                    await update.message.reply_text("\n".join(lines)[:3900], parse_mode="HTML")
                    return
                lines = [f"🗂 <b>{_esc(card.get('id', cid))} · {_esc(card.get('title', ''))}</b>",
                         f"Location: <code>{_esc(card.get('location', ''))}</code>"
                         + (f" · mode <code>{_esc(card.get('mode'))}</code>" if card.get("mode") else "")]
                warns = card.get("warnings") or []
                if warns:
                    lines.append(f"⚠️ Warnings ({len(warns)}): " + _esc("; ".join(str(w) for w in warns[:3])[:400]))
                logs = (card.get("log") or "").strip().splitlines()[-6:]
                if logs:
                    lines.append("<b>Last log lines</b>\n<pre>" + _esc("\n".join(logs))[:1100] + "</pre>")
                body = (card.get("card") or card.get("lead") or "").strip()
                if body:
                    lines.append("<pre>" + _esc(body[:1500]) + "</pre>")
                await update.message.reply_text("\n".join(lines)[:3900], parse_mode="HTML")
                return
            if sub in ("doc", "docs"):
                raw = " ".join(args[1:]).strip()
                key = desk.resolve_doc_key(raw) if raw else ""
                doc = await asyncio.to_thread(desk.read_doc, key) if key else None
                if not doc:
                    docs = await asyncio.to_thread(desk.documents)
                    lines = ["Available desk documents:"]
                    lines += [f"• <code>{_esc(d['key'])}</code> — {_esc(d['title'])}" for d in (docs or [])[:40]]
                    lines.append("Usage: /desk doc <role|charter|design|pipeline|card id>")
                    await update.message.reply_text("\n".join(lines)[:3900], parse_mode="HTML")
                    return
                text = f"📜 <b>{_esc(doc.get('title', ''))}</b> (<code>{_esc(doc.get('key', ''))}</code>)\n<pre>" + _esc((doc.get("text") or "")[:3500]) + "</pre>"
                await update.message.reply_text(text[:3900], parse_mode="HTML")
                return
            if sub == "library":
                rows = await asyncio.to_thread(desk.library_cards)
                lines = ["🗂 <b>Quant Desk library</b>",
                         "Sorted by what is winning recently. Live numbers come from the background backtest.",
                         "Code of Honor: <code>ronin_fvg_reclaim</code>, <code>ronin_range_choch</code>, "
                         "<code>ronin_range_choch_fast</code>, <code>ronin_range_choch_slow</code>, "
                         "<code>ronin_range_choch_tight</code>"]
                for r in (rows or [])[:20]:
                    hot = "🔥 " if r.get("hot") else ""
                    extra = ""
                    if r.get("avg_r") is not None:
                        extra += f" · avg {float(r.get('avg_r') or 0.0):+.2f}R"
                    if r.get("avg_rr"):
                        extra += f" · RR {float(r.get('avg_rr') or 0.0):.2f}"
                    if r.get("recent_r") is not None:
                        extra += f" · recent {float(r.get('recent_r') or 0.0):+.2f}R"
                    if r.get("live_avg_r") is not None and int(r.get("live_n") or 0) >= 12:
                        extra += f" · live {float(r.get('live_avg_r') or 0.0):+.2f}R n={int(r.get('live_n') or 0)}"
                    if r.get("learned"):
                        extra += f" · learned/{_esc(r.get('status', 'learning'))}"
                    lines.append(f"• {hot}<code>{_esc(r.get('card_id', ''))}</code> <b>{_esc(r.get('title', ''))}</b> — "
                                 f"<code>{_esc(r.get('name', ''))}</code> · trades {r.get('trades', 0)} · "
                                 f"PF {r.get('profit_factor', 0)}{extra}")
                if not rows:
                    lines.append("No strategies in the library yet.")
                await update.message.reply_text("\n".join(lines)[:3900], parse_mode="HTML")
                return
            if sub in ("learn", "learned", "market"):
                from bot import discovery
                uid = None
                try:
                    uid = update.effective_user.id if update.effective_user else None
                except Exception:  # noqa: BLE001
                    uid = None
                text = await asyncio.to_thread(discovery.summary_text, uid)
                await update.message.reply_text(_esc(text)[:3900], parse_mode="HTML")
                return
            await update.message.reply_text("Unknown /desk subcommand.\n" + self._desk_usage(), parse_mode="HTML")
        except Exception as exc:  # noqa: BLE001 - never let the desk crash a handler
            logging.getLogger(__name__).exception("desk command failed")
            await update.message.reply_text(f"❌ Quant Desk error: {_esc(str(exc)[:160])}", parse_mode="HTML")

    async def _cmd_memory(self, update, context) -> None:
        mem = load_memory()
        def _fmt(item):
            return item["text"] if isinstance(item, dict) else str(item)
        core_lines = [f"• {_fmt(c)}" for c in mem.get("core_profile", [])] or ["• (None locked yet)"]
        note_lines = [f"• {_fmt(n)}" for n in mem.get("notes", [])] or ["• (No active notes yet)"]
        msg = (
            "🧠 *ULTRON RONIN MEMORY BANK*\n\n"
            "*Locked Core Profile (Permanent):*\n" + "\n".join(core_lines) + "\n\n"
            "*Active Learning Notes (Auto-pruned):*\n" + "\n".join(note_lines)
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
    async def _selected_trade_locker_report(self, user_id: int, *, include_fills: bool = False) -> str | None:
        config = self._store.get_user_config(user_id)
        if config is None or normalize_broker_name(config.broker) != "tradelocker":
            return None
        try:
            return await asyncio.to_thread(trade_locker_report, config, include_fills=include_fills)
        except Exception as exc:  # noqa: BLE001
            # Full error goes to the server log only; Telegram gets a credential-safe reason.
            logging.getLogger(__name__).exception("TradeLocker report failed")
            return (f"TradeLocker report unavailable ({report_error_hint(exc)}). "
                    "Check the account, demo/live environment and connection.")

    async def _cmd_brain_clean(self, update, context) -> None:
        broker_report = await self._selected_trade_locker_report(update.effective_user.id, include_fills=True)
        if broker_report is not None:
            await self._send_menu_message(update, _esc(broker_report), parse_mode=HTML)
            return
        report = format_clean_brain_report()
        await self._send_menu_message(update, report, parse_mode="Markdown")

    async def _send_samurai_popup(self, chat_id: int, caption: str) -> None:
        gif_path = os.path.join(os.path.dirname(__file__), "samurai.gif")
        try:
            if os.path.exists(gif_path):
                with open(gif_path, "rb") as f:
                    await self._app.bot.send_animation(chat_id=chat_id, animation=f, caption=caption)
                return
        except Exception:
            pass
        await self._app.bot.send_message(chat_id=chat_id, text=f"🗡️ {caption}")

    def _journal_broker_rows(self, uid: int | None) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
        """TradeLocker closed-position rows for the daily journal (None if unavailable).

        The broker app's Closed Positions list is the truth for real trades.
        The journal uses it for today's results so it never shows a win that
        the broker booked as a loss, and never misses a broker-closed trade.
        """
        if uid is None:
            return None, {}
        try:
            config = self._store.get_user_config(uid)
        except Exception:  # noqa: BLE001
            return None, {}
        if config is None or not config.credentials or not str(config.account_id or "").strip():
            return None, {}
        try:
            if normalize_broker_name(config.broker) != "tradelocker":
                return None, {}
        except Exception:  # noqa: BLE001
            return None, {}
        try:
            from bot import account_report
            _account, rows, _state, info = account_report._read(config, orders_ttl=30.0)
            if info.get("orders_error"):
                return None, {}
            creds = config.credentials if isinstance(config.credentials, dict) else {}
            env = str(creds.get("selected_environment") or creds.get("environment") or "demo").strip().lower()
            return list(rows or []), {"account": "demo" if env == "demo" else "live",
                                      "is_paper": env == "demo"}
        except Exception:  # noqa: BLE001 - keep the journal usable without the broker
            return None, {}

    def _daily_review_text(self, uid: int | None) -> str:
        rows, meta = self._journal_broker_rows(uid)
        return build_daily_reset_review(uid, broker_rows=rows, broker_meta=meta)

    async def _samurai_daily_reset_review(self, context) -> None:
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not chat_id:
            return
        try:
            uid = int(chat_id) if chat_id.lstrip("-").isdigit() else None
            review = await asyncio.to_thread(self._daily_review_text, uid)
            await context.bot.send_message(chat_id=int(chat_id), text=review, parse_mode="Markdown")
        except Exception:
            pass

    async def _daily_plan_tick(self) -> None:
        """Once-a-day brain review and You pick update: bot off, settings change, bot back on."""
        try:
            users = [int(uid) for uid, _cfg in self._store.list_user_configs()]
        except Exception:
            return
        brain = Brain.for_store(self._store)
        log = logging.getLogger(__name__)
        for uid in users:
            try:
                if await asyncio.to_thread(brain.daily_review_due, uid):
                    result, restart_error = await self._manager.apply_settings_change(
                        uid, lambda u=uid: brain.daily_review(u, auto=True))
                    if restart_error:
                        log.warning(
                            "Daily review applied, but trading did not start again: %s", restart_error)
            except Exception:
                log.exception("Daily review failed")
            try:
                if not await asyncio.to_thread(youpick.due, brain, uid):
                    continue
                world = await asyncio.to_thread(youpick.world_risk)
                plan, restart_error = await self._manager.apply_settings_change(
                    uid, lambda u=uid, w=world: youpick.run_daily_update(self._store, brain, u, world=w, auto=True))
                if plan and plan.get("halted") and not plan.get("pending_approval"):
                    try:
                        if self._manager.status(uid).running:
                            await self._manager.stop(uid)
                        log.warning("You pick stopped trading: loss budget reached")
                    except Exception:
                        log.exception("You pick could not stop trading")
                if restart_error:
                    log.warning(
                        "You pick updated, but trading did not start again: %s", restart_error)
            except Exception:
                log.exception("You pick daily update failed")

    async def _capture_report_baselines(self) -> None:
        """Sample TradeLocker state right after the 5 PM New York app-day reset."""
        try:
            users = self._store.list_user_configs()
        except Exception:
            return
        for uid, cfg in users:
            try:
                if cfg is None or normalize_broker_name(getattr(cfg, "broker", "")) != "tradelocker":
                    continue
                if not cfg.credentials or not cfg.account_id:
                    continue
                await asyncio.to_thread(capture_state_baseline, cfg)
            except Exception:
                logging.getLogger(__name__).info("Broker day baseline skipped for %s", uid)

    async def _daily_reset_loop(self, app) -> None:
        last_sent_day = ""
        last_broker_day = ""
        while True:
            try:
                await self._daily_plan_tick()
                today = day_id()
                if today != last_broker_day:
                    last_broker_day = today
                    await self._capture_report_baselines()
                now_utc = datetime.now(timezone.utc)
                day_key = now_utc.strftime("%Y-%m-%d")
                if now_utc.hour == 22 and now_utc.minute == 5 and last_sent_day != day_key:
                    last_sent_day = day_key
                    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
                    if chat_id:
                        uid = int(chat_id) if chat_id.lstrip("-").isdigit() else None
                        review = await asyncio.to_thread(self._daily_review_text, uid)
                        await app.bot.send_message(chat_id=int(chat_id), text=review, parse_mode="Markdown")
            except Exception:
                pass
            try:
                until_reset = next_reset_ts() - time.time()
            except Exception:
                until_reset = 3600.0
            await asyncio.sleep(2 if 0 < until_reset <= 45 else 30)

    async def _resume_after_restart(self) -> None:
        """Put auto trading back on the same account after a restart."""
        try:
            await self._manager.resume_running()
        except Exception as exc:  # noqa: BLE001 - resume must never stop the bot
            logging.getLogger(__name__).warning("Auto-resume failed: %s", exc)

    async def _on_post_init(self, app) -> None:
        # The Actions supervisor asks for a clean stop before the 6h job cap.
        raw = os.getenv("BOT_SELF_STOP_SECONDS", "").strip()
        if raw:
            try:
                seconds = float(raw)
            except ValueError:
                seconds = 0.0
            if seconds > 0:
                loop = asyncio.get_running_loop()
                loop.call_later(seconds, loop.stop)
                logging.getLogger(__name__).info("Timed self-stop set for %.0fs", seconds)
        await self._publish_command_menu(app)
        self._resume_task = asyncio.create_task(self._resume_after_restart())
        self._daily_reset_task = asyncio.create_task(self._daily_reset_loop(app))
        self._approval_task = asyncio.create_task(self._approval_loop(app))

    def _registered_commands(self) -> list[str]:
        seen: list[str] = []
        try:
            for grp_handlers in getattr(self._app, "handlers", {}).values():
                for h in grp_handlers:
                    for c in getattr(h, "commands", None) or ():
                        name = str(c).lstrip("/").lower()
                        if name and name not in seen:
                            seen.append(name)
        except Exception:  # noqa: BLE001 - menu publishing must never stop the bot
            pass
        return seen

    @staticmethod
    def _command_menu_entries(commands: list[str] | tuple[str, ...] | None = None) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for name, desc in COMMAND_MENU:
            if commands is not None and name not in commands:
                continue
            entries.append((name, desc))
            seen.add(name)
        if commands is not None:
            for name in sorted(commands):
                if name in seen or not re.match(r"^[a-z0-9_]{1,32}$", name):
                    continue
                entries.append((name, "Extra command"))
                seen.add(name)
        return entries[:100]

    async def _publish_command_menu(self, app) -> None:
        try:
            from telegram import BotCommand
            entries = self._command_menu_entries(self._registered_commands())
            if entries and getattr(app, "bot", None) is not None:
                await asyncio.wait_for(
                    app.bot.set_my_commands([BotCommand(name, desc) for name, desc in entries]),
                    timeout=10,
                )
        except Exception as exc:  # noqa: BLE001 - menu setup is optional
            logging.getLogger(__name__).warning("Telegram command menu not set: %s", type(exc).__name__)

    async def _on_post_shutdown(self, app) -> None:
        for attr in ("_resume_task", "_daily_reset_task", "_approval_task"):
            task = getattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    def run(self) -> None:
        self._app.post_init = self._on_post_init
        self._app.post_shutdown = self._on_post_shutdown
        self._app.run_polling(drop_pending_updates=True)

    def _disarm_allout(self, user_id: int) -> str:
        """Picking a regular strategy switches AllOut off, so /run trades what was just chosen."""
        try:
            brain = Brain.for_store(self._store)
            if brain.settings(user_id)["allout"].get("on"):
                brain.update_settings(user_id, {"allout": {"on": False}})
                return "\n\nℹ️ AllOut is now off; /run uses this strategy."
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _get_or_create_config(self, user_id: int) -> UserConfig:
        existing = self._store.get_user_config(user_id)
        if existing:
            try:
                if route_config_symbol(existing, existing.broker):
                    self._store.save_user_config(user_id, existing)
            except Exception:  # noqa: BLE001
                pass
            return existing
        config = UserConfig()
        route_config_symbol(config, config.broker)
        self._store.save_user_config(user_id, config)
        return config

    @staticmethod
    def _main_menu_markup() -> InlineKeyboardMarkup:
        # Simple daily flow: connect accounts, press AllOut (5-question survey),
        # then press Run. Deeper controls stay under Strategy & Risk or More.
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("▶️ Run", callback_data="menu:run"),
                    InlineKeyboardButton("⏹ Stop", callback_data="menu:stop"),
                ],
                [
                    InlineKeyboardButton("📉 Dashboard", callback_data="menu:dashboard"),
                    InlineKeyboardButton("📊 Status", callback_data="menu:status"),
                ],
                [
                    InlineKeyboardButton("⚡ AllOut · best setups", callback_data="youpick:start"),
                    InlineKeyboardButton("🔁 Copy trading", callback_data="menu:copy"),
                ],
                [
                    InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                    InlineKeyboardButton("🎯 Strategy & Risk", callback_data="menu:strategy"),
                ],
                [
                    InlineKeyboardButton("🟣 Nova — AI, ideas & review", callback_data="nova:home"),
                    InlineKeyboardButton("🌐 Mainframe", callback_data="mf:web"),
                ],
                [
                    InlineKeyboardButton("🪙 Markets", callback_data="menu:instruments"),
                    InlineKeyboardButton("⚙️ More", callback_data="menu:more"),
                ],
            ]
        )

    @staticmethod
    def _more_menu_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🏆 Best PF auto · tuned", callback_data="preset:best_pf"),
                    InlineKeyboardButton("🧠 Trade Setups", callback_data="menu:setups"),
                ],
                [
                    InlineKeyboardButton("🏆 Futures-Only Pass (3)", callback_data="menu:best"),
                    InlineKeyboardButton("⚡ Rapid Setups", callback_data="menu:rapid"),
                ],
                [
                    InlineKeyboardButton("📈 Advanced Presets", callback_data="menu:presets"),
                    InlineKeyboardButton("➕ Add Account", callback_data="menu:addacct"),
                ],
                [
                    InlineKeyboardButton("🧾 Config", callback_data="menu:config"),
                    InlineKeyboardButton("❓ Help", callback_data="menu:help"),
                ],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:main")],
            ]
        )

    @staticmethod
    def _strategy_menu_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"🏆 Best PF auto · {STRATEGY_MODE_NAMES.get(BEST_PF_MODE, BEST_PF_MODE)}", callback_data="preset:best_pf")],
                [InlineKeyboardButton("⚡ AllOut · best setups survey", callback_data="youpick:start")],
                [
                    InlineKeyboardButton("🎯 Desk Setups", callback_data="menu:traders"),
                    InlineKeyboardButton(f"📚 Library ({len(LIBRARY_MODES)})", callback_data="menu:library"),
                ],
                [InlineKeyboardButton("⚡ Rapid Setups", callback_data="menu:rapid")],
                [
                    InlineKeyboardButton("TF 1m", callback_data="tf:60"),
                    InlineKeyboardButton("TF 5m", callback_data="tf:300"),
                    InlineKeyboardButton("TF 15m", callback_data="tf:900"),
                ],
                [
                    InlineKeyboardButton("Auto exits (best)", callback_data="targets:0:0"),
                    InlineKeyboardButton("Trail OFF", callback_data="trail:0"),
                ],
                [
                    InlineKeyboardButton("Cut Fast", callback_data="trailpreset:cut_fast"),
                    InlineKeyboardButton("Balanced", callback_data="trailpreset:balanced"),
                    InlineKeyboardButton("Runner (0.8R)", callback_data="trailpreset:runner"),
                ],
                [
                    InlineKeyboardButton("🔱 FVG Reclaim", callback_data="stratmode:ronin_fvg_reclaim"),
                    InlineKeyboardButton("🔱 Range CHoCH", callback_data="stratmode:ronin_range_choch"),
                ],
                [InlineKeyboardButton("📐 Key Levels", callback_data="menu:levels")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:main")],
            ]
        )

    @staticmethod
    def _risk_menu_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("1 sec TF", callback_data="tf:1"),
                    InlineKeyboardButton("3 sec TF", callback_data="tf:3"),
                    InlineKeyboardButton("5 sec TF", callback_data="tf:5"),
                ],
                [
                    InlineKeyboardButton("10 sec TF", callback_data="tf:10"),
                    InlineKeyboardButton("15 sec TF", callback_data="tf:15"),
                    InlineKeyboardButton("30 sec TF", callback_data="tf:30"),
                ],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:main")],
            ]
        )

    @staticmethod
    def _presets_menu_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"🏆 Best PF auto · {STRATEGY_MODE_NAMES.get(BEST_PF_MODE, BEST_PF_MODE)}", callback_data="preset:best_pf")],
                [InlineKeyboardButton("🔱 Ronin FVG Sweep Reclaim", callback_data="preset:ronin_fvg_reclaim")],
                [InlineKeyboardButton("🔱 Ronin Range Sweep CHoCH", callback_data="preset:ronin_range_choch")],
                [InlineKeyboardButton("🔱 Ronin CHoCH · Fast (5)", callback_data="preset:ronin_range_choch_fast")],
                [InlineKeyboardButton("🔱 Ronin CHoCH · Slow (13)", callback_data="preset:ronin_range_choch_slow")],
                [InlineKeyboardButton("🔱 Ronin CHoCH · Tight (0 buffer)", callback_data="preset:ronin_range_choch_tight")],
                [InlineKeyboardButton("🏆 Futures-Only Pass (3)", callback_data="menu:best")],
                [InlineKeyboardButton(f"🎯 Desk Setups ({len(TRADER_MODES)})", callback_data="menu:traders")],
                [InlineKeyboardButton(f"📚 Public Library ({len(LIBRARY_MODES)} modes)", callback_data="menu:library")],
                [InlineKeyboardButton("⚡ Rapid Setups (5 live modes, 5m/15m, weak edge)", callback_data="menu:rapid")],
                [InlineKeyboardButton("🧠 More: Premium Setups", callback_data="menu:setups")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")],
            ]
        )

    @staticmethod
    def _best_menu_markup() -> InlineKeyboardMarkup:
        rows = [[InlineKeyboardButton(
            f"🏆 Best PF auto · {STRATEGY_MODE_NAMES.get(BEST_PF_MODE, BEST_PF_MODE)}",
            callback_data="preset:best_pf")]]
        rows += [
            [InlineKeyboardButton(STRATEGY_MODE_NAMES.get(m, m), callback_data=f"preset:{m}")]
            for m in TOP_VALIDATED_MODES
        ]
        rows.append([InlineKeyboardButton("⚡ AllOut / You pick · setup survey", callback_data="youpick:start")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:main")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _best_menu_text() -> str:
        _best = get_strategy(BEST_PF_MODE) or {}
        _bm = _best.get("metrics") or {}
        _btr = _best.get("train") or {}
        _bte = _best.get("test") or {}
        lines = [
            f"🏆 BEST PF AUTO · {STRATEGY_MODE_NAMES.get(BEST_PF_MODE, BEST_PF_MODE)}",
            f"{int(_bm.get('trades') or 0):,} trades · PF {float(_bm.get('profit_factor') or 0):.2f} · "
            f"train PF {float(_btr.get('profit_factor') or 0):.2f} · test PF {float(_bte.get('profit_factor') or 0):.2f} · "
            f"{len(TUNED_MODES)} tuned modes reached 1,000 trades and PF 2.0+.",
            "The bot defaults to this mode and its tested bar size. Your symbol, account and risk stay yours.",
            "Tuned on historical data; this is not a guarantee of profit. Use small size or demo first.",
            "",
            "🏆 FUTURES-ONLY RESEARCH PASS (3) - FRESH EXPANDED RESULTS WEAK",
            "These 3 setups passed the old net-of-fees 60-day futures gate. The fresh expanded Mega Backtest is weak on all 3 (see numbers below). Tap one to apply its preset; risk comes from /risk.",
            "",
            "Tested markets: index, metal, energy and US futures proxies. FX and crypto are skipped by these modes.",
            "",
        ]
        for m in TOP_VALIDATED_MODES:
            info = get_strategy(m) or {}
            met = info.get("metrics") or {}
            tr = info.get("train") or {}
            te = info.get("test") or {}
            lines.append(
                f"• {info.get('title') or STRATEGY_MODE_NAMES.get(m, m)}\n"
                f"  {int(met.get('trades') or 0)} trades · WR {float(met.get('win_rate') or 0):.1f}% · "
                f"PF {float(met.get('profit_factor') or 0):.2f} · train PF {float(tr.get('profit_factor') or 0):.2f} · "
                f"test PF {float(te.get('profit_factor') or 0):.2f}"
            )
        lines += [
            "",
            "⚠️ Fresh Mega Backtest (expanded 35-market cache, net of fees, 70/30 train/test): none of the three reached 1,000 trades; expanded-universe PF is 0.96, 1.10 and 1.71. Their futures-only subset (~70 days) still holds PF 2.72, 7.59 and 3.85 on only 77, 48 and 79 trades.",
            "⚠️ Honest limits: only 60 days of 5m/15m futures data, results were selected in-sample, samples are small, and a multi-year 1h analogue failed. Live ticks, fees and partial fills can differ. Not a guarantee of profit; demo first and use small size.",
        ]
        return "\n".join(lines)

    @staticmethod
    def _trader_label(mode: str) -> str:
        label = STRATEGY_MODE_NAMES.get(mode, mode)
        return f"⚠️ {label} (lead)" if mode in TRADER_LEAD_MODES else label

    @staticmethod
    def _traders_menu_markup() -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(TelegramTradingBot._trader_label(m), callback_data=f"preset:{m}")]
            for m in TRADER_MODES
        ]
        rows.append([InlineKeyboardButton(f"📚 Public Library ({len(LIBRARY_MODES)} modes)", callback_data="menu:library")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _library_menu_markup() -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(STRATEGY_MODE_NAMES.get(m, m), callback_data=f"preset:{m}")]
            for m in LIBRARY_MODES
        ]
        rows.append([InlineKeyboardButton("🎯 Desk Setups (13)", callback_data="menu:traders")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _traders_menu_text() -> str:
        passed = [STRATEGY_MODE_NAMES.get(m, m) for m in TRADER_MODES]
        text = (
            f"🎯 Desk Setups ({len(TRADER_MODES)} live strategies)\n"
            "Tap a model to apply its preset. The preset sets setup, entry, stop and target only. "
            "You set the risk amount with /risk.\n\n"
            "✅ Live strategies:\n• " + "\n• ".join(passed)
        )
        if TRADER_LEAD_MODES:
            leads = [STRATEGY_MODE_NAMES.get(m, m) for m in TRADER_LEAD_MODES]
            text += (
                "\n\n⚠️ Weak backtests (experimental; use small size):\n• "
                + "\n• ".join(leads)
            )
        else:
            text += ("\n\n⚠️ Backtest strength differs by strategy: check each card warning. "
                     "Weak or failed backtests are live experimental strategies - use small size.")
        return text

    @staticmethod
    def _library_menu_text() -> str:
        return (
            f"📚 Public Strategy Library ({len(LIBRARY_MODES)} live modes)\n"
            "Each mode comes from a public strategy and was backtested on tlbot cached data. "
            "Previously research-only setups are included as live experimental strategies; "
            "check each card warning. The preset sets setup, entry, stop and target only. "
            "You set risk with /risk.\n\n"
            "Tap a mode to apply. Desk setups are also under 🎯 Desk Setups."
        )

    @staticmethod
    def _rapid_label(mode: str) -> str:
        label = STRATEGY_MODE_NAMES.get(mode, mode)
        return label if label.startswith("⚠️") else f"⚠️ {label}"

    @staticmethod
    def _rapid_menu_markup() -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(TelegramTradingBot._rapid_label(m), callback_data=f"preset:{m}")]
            for m in RAPID_MODES
        ]
        rows.append([InlineKeyboardButton("🎯 Desk Setups (13)", callback_data="menu:traders")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _rapid_menu_text() -> str:
        lines = [
            "⚡ RAPID SETUPS (5 live strategies · weak backtests)",
            "Tap a setup to apply its preset. The preset sets setup, entry, stop and target only. "
            "You set the risk amount with /risk.",
            "",
            "All 5 are live library strategies (experimental). Fresh Mega Backtest (expanded 35-market "
            "cache, net of fees): 4 of 5 lose money after fees, and none passed the PF 2.5 / 500+ trade "
            "gate with train AND test PF >= 2.0. Use tiny size or skip.",
            "Every preset runs the same bar size as the research: 5m for ES/NQ/GC/CL and "
            "EURUSD/GBPUSD, 15m for the NY Open ORB.",
            "",
            "⚠️ All 5 are below the 2.5 gate: weak backtest, experimental. Use small size.",
            "Fresh Mega Backtest numbers (expanded universe, net of fees, 70/30 train/test):",
        ]
        for m in RAPID_MODES:
            info = get_strategy(m) or {}
            met = info.get("metrics") or {}
            tr = info.get("train") or {}
            te = info.get("test") or {}
            pf = float(met.get("profit_factor") or 0.0)
            n = int(met.get("trades") or 0)
            tf = info.get("timeframe") or ""
            title = info.get("title") or STRATEGY_MODE_NAMES.get(m, m)
            lines.append(
                f"• {title} — live {tf} bars, PF {pf:.2f}, {n:,} trades "
                f"(train {float(tr.get('profit_factor') or 0.0):.2f}, "
                f"test {float(te.get('profit_factor') or 0.0):.2f}) — below 2.5 gate"
            )
        return "\n".join(lines)

    @staticmethod
    def _trader_lead_note(mode: str) -> str:
        mode = LEGACY_MODE_ALIASES.get(mode, mode)
        if mode in RAPID_MODES:
            if mode in RAPID_LEAD_MODES:
                info = get_strategy(mode) or {}
                tf = info.get("timeframe") or "tested"
                return (
                    f"\n\n⚠️ Below the PF 2.5 gate: live strategy with a weak backtest. "
                    f"The research and this preset both run {tf} bars. "
                    "Experimental - use small size. Risk amount comes from /risk."
                )
            return "\n\nℹ️ Rapid setup passed the PF 2.5 / 500+ trade gate. Risk amount comes from /risk."
        if mode in TRADER_LEAD_MODES:
            return (
                "\n\n⚠️ Weak backtest: live experimental strategy. "
                "Use small size. Risk amount comes from /risk."
            )
        if mode in TRADER_MODES:
            return "\n\nℹ️ Risk amount comes from /risk; the preset sets setup, entry, stop and target only."
        if mode in LIBRARY_MODES:
            info = get_strategy(mode) or {}
            weak = any("experimental" in str(w).lower() or "failed" in str(w).lower()
                       for w in (info.get("warnings") or []))
            if weak:
                return ("\n\n⚠️ Live experimental strategy with a weak/failed backtest. "
                        "Use small size. Risk amount comes from /risk.")
            return "\n\nℹ️ Risk amount comes from /risk; the preset sets setup, entry, stop and target only."
        return ""

    @staticmethod
    def _setups_menu_markup() -> InlineKeyboardMarkup:
        """Code of Honor winners + public trader models + public strategy library."""
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⚡ AllOut", callback_data="allout:menu")],
                [InlineKeyboardButton("🏆 Futures-Only Pass (3)", callback_data="menu:best")],
                [InlineKeyboardButton(f"🎯 Desk Setups ({len(TRADER_MODES)})", callback_data="menu:traders")],
                [InlineKeyboardButton(f"📚 Public Strategy Library ({len(LIBRARY_MODES)} modes)", callback_data="menu:library")],
                [InlineKeyboardButton("⚡ Rapid Setups (5 live modes, 5m/15m, weak edge)", callback_data="menu:rapid")],
                [InlineKeyboardButton("🔱 FVG Sweep Reclaim", callback_data="preset:ronin_fvg_reclaim")],
                [InlineKeyboardButton("🔱 Range Sweep CHoCH", callback_data="preset:ronin_range_choch")],
                [InlineKeyboardButton("🔱 Range Sweep CHoCH · Fast (5)", callback_data="preset:ronin_range_choch_fast")],
                [InlineKeyboardButton("🔱 Range Sweep CHoCH · Slow (13)", callback_data="preset:ronin_range_choch_slow")],
                [InlineKeyboardButton("🔱 Range Sweep CHoCH · Tight", callback_data="preset:ronin_range_choch_tight")],
                [InlineKeyboardButton("⚙️ Risk & Timeframe", callback_data="menu:risk")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")],
            ]
        )

    @staticmethod
    def _setups2_menu_markup() -> InlineKeyboardMarkup:
        """Key-level helper menu (legacy options modes were removed as money drainers)."""
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📐 Key Levels (set GEX / IV walls)", callback_data="menu:levels")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:levels")],
            ]
        )

    @staticmethod
    def _levels_menu_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🧲 Options Setups", callback_data="menu:setups2")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:strategy")],
            ]
        )

    @staticmethod
    def _levels_text(strategy: Any) -> str:
        def lv(value: float) -> str:
            return f"<code>{value:,.2f}</code>" if value and value > 0 else "<i>not set</i>"

        return (
            "📐 <b>KEY LEVELS</b>\n"
            f"{DIVIDER}\n"
            f"🧱 Call wall: {lv(strategy.gex_call_wall)}\n"
            f"🛡 Put wall: {lv(strategy.gex_put_wall)}\n"
            f"🧲 Gamma flip: {lv(strategy.gex_flip)}\n"
            f"📏 IV upper: {lv(strategy.iv_upper)}\n"
            f"📏 IV lower: {lv(strategy.iv_lower)}\n"
            f"🔱 HTF POI zone: {lv(getattr(strategy, 'htf_zone', 0.0))}\n\n"
            f"Proximity tolerance: <code>{strategy.level_tolerance_pct}%</code> of price\n"
            f"Profile lookback: <code>{strategy.profile_lookback}</code> bars  ·  "
            f"Delta lookback: <code>{strategy.delta_lookback}</code> bars\n\n"
            "Set from your options-data tool (SpotGamma, Barchart, TradingView, Deribit...):\n"
            "<code>/setlevels call=5400 put=5200 flip=5300 ivhi=5450 ivlo=5180</code>\n"
            "HTF POI for Ronin Trinity: <code>/setlevels htf=5350</code>\n"
            "Optional: <code>tol=0.05 profile=300 delta=20</code>\n"
            "Remove one: <code>/setlevels call=off</code>  ·  Reset all: <code>/setlevels clear</code>\n\n"
            "⚠️ <i>Walls move daily - refresh them each session. Stale levels = bad trades.</i>"
        )

    @staticmethod
    def _levels_warning(strategy: Any) -> str:
        needed = MODE_REQUIRED_LEVELS.get(strategy.strategy_mode)
        if not needed:
            return ""
        if any(float(getattr(strategy, key, 0.0) or 0.0) > 0 for key in needed):
            return ""
        return (
            "\n\n⚠️ This setup trades off key levels and none are set - it will stay flat. "
            "Set them with /setlevels (e.g. /setlevels call=5400 put=5200)."
        )

    @staticmethod
    def _instruments_root_markup() -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for category in CATEGORIES:
            rows.append(
                [InlineKeyboardButton(
                    CATEGORY_LABEL[category],
                    callback_data=f"cat:{category}",
                )]
            )
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:main")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _instruments_category_markup(category: str) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        bucket: list[InlineKeyboardButton] = []
        for inst in instruments_by_category(category):
            bucket.append(
                InlineKeyboardButton(inst.label, callback_data=f"inst:{inst.key}")
            )
            if len(bucket) == 2:
                rows.append(bucket)
                bucket = []
        if bucket:
            rows.append(bucket)
        rows.append([InlineKeyboardButton("⬅️ Asset Classes", callback_data="menu:instruments")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _dashboard_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Live refresh · 5 min", callback_data="dashboard:live"),
                 InlineKeyboardButton("⚡ AllOut survey", callback_data="allout:start")],
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="dashboard:refresh"),
                    InlineKeyboardButton("📊 Status", callback_data="menu:status"),
                ],
                [
                    InlineKeyboardButton("▶️ Run", callback_data="menu:run"),
                    InlineKeyboardButton("⏹ Stop", callback_data="menu:stop"),
                ],
                [
                    InlineKeyboardButton("🎯 Strategy", callback_data="menu:strategy"),
                    InlineKeyboardButton("🧠 Setups", callback_data="menu:setups"),
                ],
                [
                    InlineKeyboardButton("🧾 Config", callback_data="menu:config"),
                    InlineKeyboardButton("🏠 Main", callback_data="menu:main"),
                ],
                [InlineKeyboardButton("🌐 Open Mainframe", callback_data="mf:web")],
            ]
        )

    @staticmethod
    def _add_account_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📈 Robinhood login", callback_data="stocklogin:robinhood"),
                    InlineKeyboardButton("📈 Webull login", callback_data="stocklogin:webull"),
                ],
                [
                    InlineKeyboardButton("🧪 Robinhood dry run", callback_data="stockdry:robinhood"),
                    InlineKeyboardButton("🧪 Webull dry run", callback_data="stockdry:webull"),
                ],
                [
                    InlineKeyboardButton("Tradovate", callback_data="broker:tradovate"),
                    InlineKeyboardButton("TradeLocker", callback_data="broker:tradelocker"),
                ],
                [
                    InlineKeyboardButton("NinjaTrader", callback_data="broker:ninjatrader"),
                    InlineKeyboardButton("₿ Crypto (24/7 Paper)", callback_data="broker:crypto_paper"),
                ],
                [InlineKeyboardButton("Vest Markets", callback_data="broker:vest")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:main")],
            ]
        )

    @staticmethod
    def _format_account_button_label(account: dict[str, Any]) -> str:
        account_id = str(account.get("id", "n/a"))
        account_name = str(account.get("name", "")).strip()
        label = account_name if account_name else account_id
        if len(label) > 26:
            label = f"{label[:23]}..."
        return label

    @staticmethod
    def _selected_environment_from_credentials(credentials: dict[str, Any] | None) -> str | None:
        if not isinstance(credentials, dict):
            return None
        selected_environment = str(
            credentials.get("selected_environment")
            or credentials.get("environment", "")
        ).strip().lower()
        if selected_environment in {"live", "demo"}:
            return selected_environment
        return None

    @staticmethod
    def _apply_account_selection(config: UserConfig, broker: str, account: dict[str, Any]) -> None:
        config.account_id = str(account.get("id"))
        config.account_spec = str(account.get("name") or config.account_id)
        if broker == "tradelocker" and isinstance(config.credentials, dict):
            if account.get("accNum") is not None:
                config.credentials["selected_acc_num"] = account.get("accNum")
            else:
                config.credentials.pop("selected_acc_num", None)
            selected_environment = str(account.get("environment", "")).strip().lower()
            if selected_environment in {"live", "demo"}:
                config.credentials["selected_environment"] = selected_environment

    async def _restart_on_account_switch(
        self, user_id: int, config: UserConfig, old_account_id: str | None
    ) -> str:
        """Restart a running bot on the newly selected account. Returns a note."""
        if str(old_account_id or "").strip() == str(config.account_id or "").strip():
            return ""
        try:
            if not self._manager.status(user_id).running:
                return ""
        except Exception:  # noqa: BLE001
            return ""
        try:
            state, old_open = await self._manager.restart(user_id)
        except Exception as exc:  # noqa: BLE001
            return (f"\n\n⚠️ Bot stopped: could not restart on the new account ({exc}). "
                    "Press ▶️ Run to start it again.")
        if state in {"started", "demo_started", "live_started", "paper_started"}:
            note = "\n\n♻️ Bot restarted on the selected account."
            if old_open:
                note += "\n⚠️ A position from the old account may still be OPEN. Check it manually."
            return note
        return ""

    def _accounts_menu_markup(
        self,
        accounts: list[dict[str, Any]],
        *,
        selected_account_id: str | None = None,
        selected_environment: str | None = None,
        stock_linked: dict[str, dict[str, Any]] | None = None,
        show_add: bool = False,
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for account in accounts[:8]:
            account_id = str(account.get("id", "")).strip()
            if not account_id:
                continue
            account_environment = str(account.get("environment", "")).strip().lower()
            label = self._format_account_button_label(account)
            is_selected = account_id == str(selected_account_id or "").strip()
            if is_selected and selected_environment in {"live", "demo"} and account_environment in {
                "live",
                "demo",
            }:
                is_selected = account_environment == selected_environment
            if account_environment in {"live", "demo"}:
                callback_data = f"acct:{account_environment}:{account_id}"
                button_text = (
                    f"✅ [{account_environment}] {label}"
                    if is_selected
                    else f"Use [{account_environment}] {label}"
                )
            else:
                callback_data = f"acct:{account_id}"
                button_text = f"✅ {label}" if is_selected else f"Use {label}"
            rows.append(
                [
                    InlineKeyboardButton(
                        button_text,
                        callback_data=callback_data,
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("📈 Log in to Robinhood", callback_data="stocklogin:robinhood"),
                InlineKeyboardButton("📈 Log in to Webull", callback_data="stocklogin:webull"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("🧪 Robinhood dry run", callback_data="stockdry:robinhood"),
                InlineKeyboardButton("🧪 Webull dry run", callback_data="stockdry:webull"),
            ]
        )
        for stock_broker in ("robinhood", "webull"):
            if stock_linked and stock_broker in stock_linked:
                rows.append(
                    [InlineKeyboardButton(f"➖ Unlink {stock_broker.title()}", callback_data=f"stockunlink:{stock_broker}")]
                )
        if show_add:
            rows.append([InlineKeyboardButton("➕ Add engine broker account", callback_data="menu:addacct")])
        rows.append(
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="menu:accounts"),
                InlineKeyboardButton("⬅️ Back", callback_data="menu:main"),
            ]
        )
        return InlineKeyboardMarkup(rows)

    async def _send_menu_message(
        self,
        update: Update,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = None,
    ) -> None:
        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return  # Refresh produced identical content - nothing to do.
                if parse_mode:
                    # Formatting problem: fall back to clean plain text.
                    await update.callback_query.edit_message_text(
                        _strip_tags(text),
                        reply_markup=reply_markup,
                    )
                    return
                raise
            return
        if update.message:
            try:
                await update.message.reply_text(
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
            except BadRequest:
                if not parse_mode:
                    raise
                await update.message.reply_text(
                    _strip_tags(text),
                    reply_markup=reply_markup,
                )

    @staticmethod
    def _clamp_timeframe(seconds: int) -> int:
        # Allow up to 15m so research presets keep their tested 5m/15m bar size.
        return max(1, min(900, int(seconds)))

    @staticmethod
    def _apply_risk_bounds(strategy: Any, min_risk: float, max_risk: float) -> None:
        strategy.min_risk_percent = max(1.0, min(5.0, float(min_risk)))
        strategy.max_risk_percent = max(
            strategy.min_risk_percent,
            min(5.0, float(max_risk)),
        )
    @staticmethod
    def _extract_account_balance(account: dict[str, Any]) -> float | None:
        for key in (
            "accountBalance",
            "balance",
            "cashBalance",
            "netLiq",
            "equity",
            "account_balance",
        ):
            raw = account.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            return value
        return None

    @staticmethod
    def _format_money(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:,.2f}"

    @staticmethod
    def _format_price(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:,.5f}"

    @staticmethod
    def _apply_strategy_preset(strategy: Any, preset: dict[str, float | int | bool | str]) -> None:
        strategy.strategy_mode = str(preset["strategy_mode"])
        strategy.ema_fast_period = int(preset["ema_fast_period"])
        strategy.ema_slow_period = int(preset["ema_slow_period"])
        strategy.sma_period = int(preset["sma_period"])
        strategy.supertrend_atr_period = int(preset["atr_period"])
        strategy.supertrend_multiplier = float(preset["atr_multiplier"])
        strategy.supertrend_use_wilder = bool(preset["use_wilder"])
        strategy.timeframe_seconds = TelegramTradingBot._clamp_timeframe(
            int(preset["timeframe_seconds"])
        )
        if "min_risk" in preset and "max_risk" in preset:
            TelegramTradingBot._apply_risk_bounds(
                strategy,
                float(preset["min_risk"]),
                float(preset["max_risk"]),
            )
        strategy.cooldown_seconds = int(preset["cooldown_seconds"])
        strategy.max_trades_per_session = int(preset["max_trades"])
        if "stop_loss_points" in preset:
            strategy.stop_loss_points = max(0.0, float(preset["stop_loss_points"]))
        if "take_profit_points" in preset:
            strategy.take_profit_points = max(0.0, float(preset["take_profit_points"]))
        if "trailing_stop_points" in preset:
            strategy.trailing_stop_points = max(0.0, float(preset["trailing_stop_points"]))
        if "trailing_activation_points" in preset:
            strategy.trailing_activation_points = max(
                0.0,
                float(preset["trailing_activation_points"]),
            )
        if "trailing_lock_in_points" in preset:
            strategy.trailing_lock_in_points = max(
                0.0,
                float(preset["trailing_lock_in_points"]),
            )
        for _mode_key in ("trailing_mode", "trailing_activation_mode", "trailing_lock_mode"):
            if _mode_key in preset:
                setattr(strategy, _mode_key, str(preset[_mode_key]))
        for _val_key in ("trailing_value", "trailing_activation_value", "trailing_lock_value"):
            if _val_key in preset:
                setattr(strategy, _val_key, max(0.0, float(preset[_val_key])))
        for key in ("max_trades_per_day", "loss_streak_pause", "loss_streak_pause_minutes"):
            if key in preset:
                setattr(strategy, key, max(0, int(preset[key])))
        for key in ("risk_mode", "daily_loss_mode", "daily_target_mode"):
            if key in preset:
                setattr(strategy, key, str(preset[key]))
        for key in ("risk_value", "daily_loss_value", "daily_target_value", "max_daily_loss"):
            if key in preset:
                setattr(strategy, key, max(0.0, float(preset[key])))
        for key in ("orb_range_min", "orb_start_utc_min", "swing_lookback", "bollinger_period",
                    "macd_fast", "macd_slow", "macd_signal", "donchian_period", "vwap_period"):
            if key in preset:
                setattr(strategy, key, int(preset[key]))
        if "bollinger_std" in preset:
            strategy.bollinger_std = float(preset["bollinger_std"])
        if "asset_class" in preset:
            strategy.asset_class = str(preset["asset_class"])

    @staticmethod
    def _apply_trailing_preset(strategy: Any, preset: dict[str, Any]) -> None:
        strategy.trailing_stop_points = max(0.0, float(preset.get("trailing_stop_points", 0.0)))
        strategy.trailing_activation_points = max(
            0.0,
            float(preset.get("trailing_activation_points", 0.0)),
        )
        strategy.trailing_lock_in_points = max(
            0.0,
            float(preset.get("trailing_lock_in_points", 0.0)),
        )
        for _mode_key in ("trailing_mode", "trailing_activation_mode", "trailing_lock_mode"):
            if _mode_key in preset:
                setattr(strategy, _mode_key, str(preset[_mode_key]))
        for _val_key in ("trailing_value", "trailing_activation_value", "trailing_lock_value"):
            if _val_key in preset:
                setattr(strategy, _val_key, max(0.0, float(preset[_val_key])))
        if "stop_loss_points" in preset:
            strategy.stop_loss_points = max(0.0, float(preset["stop_loss_points"]))
        if "take_profit_points" in preset:
            strategy.take_profit_points = max(0.0, float(preset["take_profit_points"]))

    @staticmethod
    def _trail_unit_text(mode: Any, value: Any, legacy_points: Any) -> str:
        kind = str(mode or "points").lower()
        val = float(value or 0.0)
        if kind == "points" and val <= 0:
            val = float(legacy_points or 0.0)
        if val <= 0:
            return "off"
        suffix = {"atr": " ATR", "r": "R", "percent": "%"}.get(kind, " pts")
        return f"{val:g}{suffix}"

    @staticmethod
    def _trailing_brief(strategy: Any) -> str:
        trail = TelegramTradingBot._trail_unit_text(
            getattr(strategy, "trailing_mode", "points"),
            getattr(strategy, "trailing_value", 0.0),
            getattr(strategy, "trailing_stop_points", 0.0))
        act = TelegramTradingBot._trail_unit_text(
            getattr(strategy, "trailing_activation_mode", "points"),
            getattr(strategy, "trailing_activation_value", 0.0),
            getattr(strategy, "trailing_activation_points", 0.0))
        lock = TelegramTradingBot._trail_unit_text(
            getattr(strategy, "trailing_lock_mode", "points"),
            getattr(strategy, "trailing_lock_value", 0.0),
            getattr(strategy, "trailing_lock_in_points", 0.0))
        return f"Trail {trail} · act {act} · lock {lock}"

    @staticmethod
    def _strategy_brief(strategy: Any) -> str:
        return (
            f"🎯 Mode: {_strategy_mode_name(strategy.strategy_mode)}\n"
            f"📌 Symbol: {strategy.symbol}  ·  Qty: {strategy.quantity}\n"
            f"📈 EMA {strategy.ema_fast_period}/{strategy.ema_slow_period}  ·  "
            f"TF {strategy.timeframe_seconds}s\n"
            f"⚖️ Risk: {strategy.min_risk_percent:.1f}-{strategy.max_risk_percent:.1f}%\n"
            f"🛡 SL {f'{strategy.stop_loss_points:.1f}pts' if strategy.stop_loss_points > 0 else 'structural'}  ·  "
            f"TP {f'{strategy.take_profit_points:.1f}pts' if strategy.take_profit_points > 0 else 'trail-only'}\n"
            f"🔁 {TelegramTradingBot._trailing_brief(strategy)}"
        )

    def _fetch_selected_account_balance(self, config: UserConfig) -> float | None:
        if not config.credentials:
            return None
        broker = normalize_broker_name(config.broker)
        client = create_broker_client(broker, config.credentials)
        try:
            getter = getattr(client, "get_account_balance", None)
            if callable(getter):
                direct = getter(account_id=config.account_id, account_spec=config.account_spec)
                if direct is not None:
                    try:
                        return float(direct)
                    except (TypeError, ValueError):
                        pass

            accounts = client.list_accounts()
            selected_id = str(config.account_id or "").strip().lower()
            selected_spec = str(config.account_spec or "").strip().lower()
            for account in accounts:
                account_id = str(account.get("id", "")).strip().lower()
                account_name = str(account.get("name", "")).strip().lower()
                if selected_id and account_id == selected_id:
                    return self._extract_account_balance(account)
                if selected_spec and account_name == selected_spec:
                    return self._extract_account_balance(account)
            if accounts:
                return self._extract_account_balance(accounts[0])
            return None
        finally:
            client.close()

    @staticmethod
    def _format_level(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:,.2f}"

    @staticmethod
    def _exit_levels_text(snapshot: StatusSnapshot) -> str:
        """Format SL / TP / Trailing SL with the trigger direction."""
        fmt = TelegramTradingBot._format_level
        is_long = snapshot.position.startswith("long")
        is_short = snapshot.position.startswith("short")
        broker_stop = getattr(snapshot, "broker_stop_price", None)
        if is_long:
            sl_tag = f"SL <= {fmt(snapshot.stop_loss_price)}"
            tp_tag = f"TP >= {fmt(snapshot.take_profit_price)}"
            trail_tag = f"Trailing SL <= {fmt(snapshot.trailing_sl_price)}"
            broker_tag = f"Broker Stop (live @ TradeLocker) <= {fmt(broker_stop)}"
        elif is_short:
            sl_tag = f"SL >= {fmt(snapshot.stop_loss_price)}"
            tp_tag = f"TP <= {fmt(snapshot.take_profit_price)}"
            trail_tag = f"Trailing SL >= {fmt(snapshot.trailing_sl_price)}"
            broker_tag = f"Broker Stop (live @ TradeLocker) >= {fmt(broker_stop)}"
        else:
            sl_tag = f"SL ({fmt(snapshot.stop_loss_price)})"
            tp_tag = f"TP ({fmt(snapshot.take_profit_price)})"
            trail_tag = f"Trailing SL ({fmt(snapshot.trailing_sl_price)})"
            broker_tag = f"Broker Stop (live @ TradeLocker) ({fmt(broker_stop)})"
        return f"{sl_tag}\n{tp_tag}\n{trail_tag}\n{broker_tag}"

    @staticmethod
    def _exit_levels_html(snapshot: StatusSnapshot) -> str:
        """SL / TP / trailing / broker stop with trigger direction (HTML)."""
        fmt = TelegramTradingBot._format_level
        pos = (snapshot.position or "").lower()
        broker_stop = getattr(snapshot, "broker_stop_price", None)
        if pos.startswith("long"):
            sl_op, tp_op = "&lt;=", "&gt;="
        elif pos.startswith("short"):
            sl_op, tp_op = "&gt;=", "&lt;="
        else:
            sl_op, tp_op = "", ""
        rows = [
            ("🛑 Stop loss", sl_op, snapshot.stop_loss_price),
            ("🎯 Take profit", tp_op, snapshot.take_profit_price),
            ("🔁 Trailing SL", sl_op, snapshot.trailing_sl_price),
            ("📡 Broker stop", sl_op, broker_stop),
        ]
        return "\n".join(
            f"{label} {op} <code>{fmt(value)}</code>".replace("  ", " ")
            for label, op, value in rows
        )

    @staticmethod
    def _status_text(snapshot: StatusSnapshot, tz: tzinfo | None = None) -> str:
        state = "🟢 <b>RUNNING</b>" if snapshot.running else "🔴 <b>STOPPED</b>"
        fmt_price = TelegramTradingBot._format_price
        fmt_money = TelegramTradingBot._format_money
        lines = [
            "📊 <b>BOT STATUS</b>",
            DIVIDER,
            f"{state}  ·  <b>{_esc(snapshot.symbol or 'n/a')}</b>",
            "",
            "💹 <b>Market</b>",
            f"Last price: <code>{fmt_price(snapshot.last_price)}</code>",
            f"Position: {_position_badge(snapshot.position)}",
            f"Entry: <code>{fmt_price(snapshot.entry_price)}</code>",
            "",
            "🛡 <b>Exit levels</b>",
            TelegramTradingBot._exit_levels_html(snapshot),
            "",
            "💰 <b>P&amp;L</b>",
            f"Equity: <code>{fmt_money(getattr(snapshot, 'equity', None))}</code>",
            f"Free margin: <code>{fmt_money(snapshot.account_balance)}</code>",
            f"Unrealized: {_signed_money(snapshot.unrealized_pnl)}",
            f"Today realized: {_signed_money(snapshot.daily_realized_pnl)}",
            f"Today total: {_signed_money(snapshot.total_pnl)}",
            f"Trades today: <b>{snapshot.trade_count}</b>",
            "",
            "🧠 <b>Last signal</b>",
            f"Quality: <code>{_quality_bar(snapshot.last_signal_quality)}</code>",
            f"Risk used: <code>${snapshot.last_risk_usd:,.2f} ({snapshot.last_risk_percent:.2f}%)</code>",
            f"Last exit: {_esc(snapshot.last_exit_reason or 'n/a')}",
        ]
        lines.append(f"Estimated costs today: {_signed_money(snapshot.daily_fees)} · Entries filtered: {snapshot.fee_blocked}")
        if snapshot.allout:
            lines.extend(_paper_lines(snapshot))
        if snapshot.last_error:
            lines += ["", f"⚠️ <b>Last error</b>\n<code>{_esc(snapshot.last_error)}</code>"]
        zone = tz or _host_tz()
        lines += ["", f"🕒 Updated {stamp_in(zone)} · day resets {reset_label(zone)}"]
        return "\n".join(lines)

    async def _dashboard_text(self, user_id: int) -> str:
        snapshot = self._manager.status(user_id)
        config = self._store.get_user_config(user_id)

        broker_report = None
        if config is not None and normalize_broker_name(config.broker) == "tradelocker":
            # Dashboard must answer fast. Use the cached broker snapshot and let
            # the existing background refresh update it; /pnl and /today still
            # read the broker directly for fresh numbers.
            try:
                snap = await asyncio.to_thread(account_snapshot, config, ttl=30, wait=False)
            except Exception:  # noqa: BLE001
                snap = None
            broker_report = snapshot_report(snap) or (
                "Broker figures are loading or unavailable. Tap Refresh in a few seconds."
            )
        account_balance = snapshot.account_balance
        if (
            broker_report is None
            and (not snapshot.allout or snapshot.allout_mode in {"demo", "live"})
            and account_balance is None
            and config is not None
            and config.credentials is not None
            and config.account_id is not None
        ):
            try:
                account_balance = await asyncio.to_thread(
                    self._fetch_selected_account_balance,
                    config,
                )
            except Exception:  # noqa: BLE001
                account_balance = None

        broker_name = config.broker if config else "n/a"
        account_id = config.account_id if config else None
        account_spec = config.account_spec if config else None
        strategy_mode = (
            (_allout_title(snapshot) if snapshot.allout else _strategy_mode_name(config.strategy.strategy_mode))
            if config is not None
            else "n/a"
        )
        state = "🟢 <b>RUNNING</b>" if snapshot.running else "🔴 <b>STOPPED</b>"
        acct = _esc(account_id or "n/a")
        if account_spec:
            acct += f" ({_esc(account_spec)})"
        if snapshot.allout and snapshot.allout_mode in {"demo", "live"} and snapshot.allout_account:
            acct = _esc(snapshot.allout_account)   # the account AllOut is really trading, even if /setaccount changed since

        lines = [
            "📉 <b>TRADING DASHBOARD</b>",
            DIVIDER,
            f"{state}  ·  🏦 {_esc(broker_name)}",
            f"Account: <code>{acct}</code>",
            f"Symbol: <b>{_esc(snapshot.symbol or 'n/a')}</b>",
            f"Strategy: <b>{_esc(strategy_mode)}</b>",
            "",
            "💹 <b>Market</b>",
            f"Last price: <code>{self._format_price(snapshot.last_price)}</code>",
            f"Position: {_position_badge(snapshot.position)}",
            f"Entry: <code>{self._format_price(snapshot.entry_price)}</code>",
            "",
            "🛡 <b>Exit levels</b>",
            self._exit_levels_html(snapshot),
            "",
            "💰 <b>P&amp;L</b>",
            f"Equity: <code>{self._format_money(getattr(snapshot, 'equity', None) or account_balance)}</code>",
            f"Free margin: <code>{self._format_money(account_balance)}</code>",
            f"Unrealized: {_signed_money(snapshot.unrealized_pnl)}",
            f"Today realized: {_signed_money(snapshot.daily_realized_pnl)}",
            f"Today total: {_signed_money(snapshot.total_pnl)}",
            f"Trades today: <b>{snapshot.trade_count}</b>",
        ]
        if broker_report is not None:
            # Keep engine estimates out of the broker section, including on fetch failure.
            pnl_section = lines.index("💰 <b>P&amp;L</b>")
            lines[pnl_section:] = ["💰 <b>Selected account · broker figures</b>", _esc(broker_report)]
            lines.append(f"Bot entries filtered: {snapshot.fee_blocked}")
            if snapshot.allout:
                lines.extend(_paper_lines(snapshot))
        else:
            lines.append(f"Estimated costs today: {_signed_money(snapshot.daily_fees)} · Entries filtered: {snapshot.fee_blocked}")
            if snapshot.allout:
                lines.extend(_paper_lines(snapshot))
        if snapshot.last_error:
            lines += ["", f"⚠️ <b>Last error</b>\n<code>{_esc(snapshot.last_error)}</code>"]
        zone = self._user_tz(user_id)
        lines += ["", f"🕒 Updated {stamp_in(zone)} · day resets {reset_label(zone)}"]
        return "\n".join(lines)

    async def _main_menu_text(self, user_id: int) -> str:
        """Home screen: live state at a glance above the menu buttons."""
        lines = ["🏠 <b>MAIN MENU</b>", DIVIDER]
        try:
            snapshot = self._manager.status(user_id)
            config = self._get_or_create_config(user_id)  # saves defaults on first use
        except Exception:  # noqa: BLE001
            return "🏠 <b>MAIN MENU</b>"
        lines.append(
            "🟢 <b>RUNNING</b>" if snapshot.running else "🔴 <b>STOPPED</b>"
        )
        if config is None or not config.credentials:
            lines.append("⚠️ No account linked yet - tap <b>➕ Add Account</b> to begin.")
        else:
            active_symbol = snapshot.symbol if (snapshot and snapshot.symbol) else (config.strategy.symbol if config and config.strategy else "n/a")
            lines.append(
                f"🏦 {_esc(config.broker)}  ·  📌 <b>{_esc(active_symbol)}</b>"
            )
            try:
                scan = Brain.for_store(self._store).settings(user_id)["allout"]
                plan = resolve_execution(config, scan) if scan.get("on") else None
            except Exception:  # noqa: BLE001
                plan = None
            if plan is not None:
                n_markets = len(scan.get("symbols") or DEFAULT_ALLOUT_SYMBOLS)
                lines.append(f"🎯 ⚡ AllOut · {_allout_badge(plan.mode)} · {n_markets} markets")
                lines.append(f"⏱ {_esc(_allout_tfs_text(scan.get('timeframes') or DEFAULT_ALLOUT_TIMEFRAMES))}")
                lines.append(f"🛡 {_esc(_allout_exit_text(config, scan))}")
            else:
                lines.append(
                    f"🎯 {_esc(_strategy_mode_name(config.strategy.strategy_mode))}"
                )
        lines.append(f"Position: {_position_badge(snapshot.position)}")
        is_tradelocker = config is not None and normalize_broker_name(config.broker) == "tradelocker"
        broker_today: dict[str, Any] | None = None
        if is_tradelocker and config.credentials and config.account_id:
            try:
                broker_today = await asyncio.to_thread(account_snapshot, config, ttl=30, wait=False)
            except Exception:  # noqa: BLE001 - keep the menu usable if the report fails
                broker_today = None
        if is_tradelocker:
            if broker_today and broker_today.get("today_gross") is not None:
                line = f"💰 Broker today: {_signed_money(broker_today.get('today_gross'))}"
                if broker_today.get("today_net") is not None:
                    line += f"  ·  net {_signed_money(broker_today.get('today_net'))}"
                if (broker_today.get("today_count") or 0) > 0:
                    line += f"  ·  closed <b>{int(broker_today['today_count'])}</b>"
                lines.append(line)
            else:
                lines.append("💰 Broker today: unavailable - tap Menu to try again.")
        else:
            lines.append(
                f"💰 Bot estimate today: {_signed_money(snapshot.total_pnl)}  ·  Bot trades: <b>{snapshot.trade_count}</b>"
            )
        return "\n".join(lines)
    async def _show_main_menu(self, update: Update) -> None:
        user_id = update.effective_user.id if update.effective_user else 0
        if self._needs_onboarding(user_id):
            await self._show_onboarding(update)
            return
        await self._send_menu_message(
            update,
            await self._main_menu_text(user_id),
            reply_markup=self._main_menu_markup(),
            parse_mode=HTML,
        )

    async def _menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._show_main_menu(update)

    async def _link(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        username = context.bot.username
        if not username:
            me = await context.bot.get_me()
            username = me.username
        if not username:
            await update.message.reply_text("Could not resolve bot username yet.")
            return
        await update.message.reply_text(f"https://t.me/{username}")

    async def _start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id if update.effective_user else 0
        if self._needs_onboarding(user_id):
            await self._show_onboarding(update)
            return
        await update.message.reply_text(
            "👋 <b>Trading Bot ready</b>\n"
            "Quick controls are pinned below ⌨️ - tap <b>🏠 Menu</b> any time.\n"
            "Full command list: /help",
            parse_mode=HTML,
            reply_markup=QUICK_KEYBOARD,
        )
        await self._show_main_menu(update)

    async def _quick_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Route the pinned bottom-keyboard buttons to the existing handlers."""
        if update.message is None or update.message.text is None:
            return
        label = update.message.text.strip()
        if label == QUICK_DASHBOARD:
            await self._dashboard(update, context)
        elif label == QUICK_STATUS:
            await self._status(update, context)
        elif label == QUICK_RUN:
            await self._run(update, context)
        elif label == QUICK_STOP:
            await self._stop(update, context)
        elif label == QUICK_MENU:
            await self._show_main_menu(update)

    @staticmethod
    def _stock_help_text() -> str:
        return (
            "📈 <b>Stock investing &amp; options (Robinhood / Webull)</b>\n"
            "Tap 📂 Accounts → Log in to Robinhood / Webull for a guided login here in Telegram.\n"
            "<code>/setcreds robinhood &lt;email&gt; &lt;password&gt; [mfa_secret|6-digit_code|-] [live|dry]</code>\n"
            "<code>/setcreds webull &lt;app_key&gt; &lt;app_secret&gt; [access_token|-] [live|dry] [account=...]</code>\n"
            "Preview with no login and no real orders: <code>/setcreds robinhood dry</code> or "
            "<code>/setcreds webull dry</code> (optional <code>cash=5000</code>).\n"
            "<code>/invest ...</code> or plain text:\n"
            "• use my robinhood funds to diversify into 5 stocks\n"
            "• invest $500 in NVDA and AMD on webull\n"
            "• buy 10 shares of Apple on robinhood\n"
            "• buy 1 NVDA 200 call exp 2027-01-15 [limit 20.50]\n"
            "• sell to close 1 NVDA 200 call exp 2027-01-15 limit 25\n"
            "<code>/portfolio</code> stocks + options · <code>/clearstock [robinhood|webull]</code>\n"
            "Auto picks use web/news/social research + Yahoo trending. Stock orders are market buys; "
            "options are single-leg limit orders (GFD, buy-to-open / sell-to-close only). Not investment advice."
        )

    def _help_text() -> str:
        return (
            "❓ <b>HELP &amp; COMMANDS</b>\n"
            f"{DIVIDER}\n"
            "⚡ <b>Quick start</b>\n"
            "1) /setbroker → 2) /setcreds → 3) /accounts → 4) /setaccount\n"
            "5) Pick a setup in /menu → 🧠 Trade Setups\n"
            "6) /run  (watch it with /dashboard)\n\n"
            "🔌 <b>Broker &amp; account</b>\n"
            "<code>/setbroker &lt;tradovate|tradelocker|ninjatrader|crypto_paper|vest&gt;</code>\n"
            "<code>/setcreds vest &lt;email&gt; &lt;pass&gt; [auto|dry|live]</code>  ·  <code>/vestscan</code>\n"
            "<code>/setcreds tradovate &lt;user&gt; &lt;pass&gt; &lt;appId&gt; &lt;cid&gt; &lt;sec&gt; [live|demo]</code>\n"
            "<code>/setcreds tradelocker &lt;email&gt; &lt;pass&gt; &lt;server&gt; [live|demo|both]</code>\n"
            "<code>/setcreds ninjatrader &lt;accountName&gt; [incomingDir] [priceSymbolOverride|-] [accountBalance]</code>\n"
            "  (NinjaTrader OIF has no balance feed. Add your account balance so risk sizing works, e.g. 5000.)\n"
            "<code>/setcreds crypto_paper [startingBalance=10000] [accountName=PAPER-CRYPTO]</code>\n"
            "<code>/accounts</code>  ·  <code>/setaccount &lt;accountId|accNum|name|live:id|demo:id&gt;</code>\n"
            "<code>/copy</code>  ·  <code>/copy add &lt;broker&gt; &lt;same login as /setcreds&gt;</code> - link more accounts on any broker and copy every real order to them\n"
            "<code>/copy on|off|del &lt;n&gt;</code>  ·  <code>/copy scale &lt;n&gt; &lt;x&gt;</code>  ·  <code>/copy remove &lt;loginId&gt;</code>\n"
            "<code>/clearcreds</code>\n\n"
            "🎯 <b>Strategy</b>\n"
            "<code>/setmode &lt;ema|supertrend|ema_rsi|ema_retest|breakout|sweep|order_block|bollinger|macd|donchian|vwap|engulfing|rsi2|cum_rsi2|double7|williams|three_bar|callwall|putwall|gexbreak|gflip|ivfade|va|poc|deltadiv|imbalance|confluence&gt;</code>\n"
            "<code>/setstrategy &lt;symbol&gt; [qty] [emaFast] [emaSlow] [sma] [atrP] [atrMult] [wilder] [tfSec 1-30] [minRisk] [maxRisk]</code>\n"
            "<code>/risk</code> | <code>/risk auto</code> | <code>/risk usd 25</code> | <code>/risk pct 1.5</code> | "
            "<code>/risk daily usd 100|pct 3|auto|off</code> - per-trade + daily loss off live equity\n"
            "<code>/risk</code> - per-trade risk, daily loss stop, max trades, cooldown\n"
            "<code>/settargets &lt;slPoints&gt; &lt;tpPoints&gt;</code>\n"
            "<code>/settrailing &lt;trail&gt; [activation] [lock-in]</code> (points, %, atr, r)\n"
            "<code>/settrailpreset &lt;cut_fast|balanced|runner|off&gt;</code>\n"
            "<code>/setlevels call=5400 put=5200 flip=5300 ivhi=5450 ivlo=5180</code> - GEX / IV levels (<code>/setlevels clear</code> to reset)\n\n"
            "📺 <b>TradingView charts</b>\n"
            "<code>/chart [symbol]</code>  ·  <code>/setups</code>  ·  <code>/alerts on|off</code>  ·  <code>/minscore 0-100</code>\n"
            "<code>/tvlogin &lt;email&gt; &lt;password&gt;</code>  ·  <code>/tvcookie &lt;sessionid&gt;</code>  ·  <code>/tvchart &lt;url&gt;</code>  ·  <code>/tvlogout</code>\n"
            "Charts and positions use TradingView. Login is optional and adds your own chart.\n\n"
            "🗂 <b>Quant Desk</b> (AI roles on every strategy)\n"
            "<code>/desk</code> board  ·  <code>/desk run &lt;role|all&gt; [topic]</code>  ·  <code>/desk card &lt;id&gt;</code>\n"
            "<code>/desk idea &lt;title&gt; | &lt;thesis&gt;</code>  ·  <code>/desk doc &lt;role|charter|design|pipeline&gt;</code>  ·  <code>/desk library</code>\n"
            "Roles: scout, designer, analyst, builder, verifier, quant, portfolio-manager, prop-strategist, head-of-desk. Visual desk: Mainframe → Quant Desk.\n\n"
            "🔎 <b>Loss study</b>\n"
            "<code>/losses</code> - loss review for every market and account type\n"
            "<code>/review [symbol]</code> - loss review for one market (for example <code>/review XAUUSD</code>)\n\n"
            "🪙 <b>Symbols</b>\n"
            "<code>/listsymbols [prefix...]</code> - what your broker offers\n"
            "<code>/fix</code> - upload mode: drop .py/.zip/.pdf/.txt/.patch → pushes to GitHub (<code>/fix error</code> = AI error fixer)\n"
            "<code>/sh &lt;cmd&gt;</code> - run a command in a repo workspace (curl, unzip, pytest…); changes auto-stage for Push; <code>/sh off</code> disables\n"
            "<code>/diagnose [what broke]</code> - find why it stopped working + stage the fix\n"
            "🧠 <b>Nova (mind: Freebuff)</b> - type to chat. All free text and <code>/ask</code> go to Freebuff, the mind inside Nova, with Nova's models, agents and memory. Nova is the fallback.\n"
            "<code>/freebuff login | status | stop | reset</code> - Freebuff login and runner status. Free text uses Freebuff's Developer API when FREEBUFF_API_KEY is set.\n"
            "<code>/swarm &lt;task&gt;</code> - full Nova swarm (only when you ask)  ·  <code>/think &lt;q&gt;</code> - deep reasoning\n"
            "<code>/debate &lt;trade idea&gt;</code> - bull vs bear vs verdict\n"
            "<code>/code &lt;task&gt;</code> - Nova code fallback; writes, compiles + tests code, stages it for Push\n"
            "<code>/ultron</code> status  ·  \n"
            "<code>/setsymbol &lt;SYMBOL&gt; [qty]</code> - set the symbol manually\n\n"
            "⚡ <b>AllOut</b> (every strategy × market × timeframe)\n"
            "Default basket: indices SPX500/NAS100/US30, crypto BTC/ETH/SOL, FX EURUSD/GBPUSD/USDJPY, gold XAUUSD. "
            "Symbols route to your broker (TradeLocker names, Tradovate futures).\n"
            "Defaults: 1m/5m/15m bars, 10 markets at once, setup structural stop, trailing 0.8R after +1R, no fixed TP.\n"
            "Fires real orders on whichever account is <b>selected</b> (demo or live). Switch with /accounts. "
            "No extra confirmation: /run starts on the selected account.\n"
            "<code>/allout</code> menu  ·  <code>/allout market</code> + <code>/allout setups &lt;name&gt;</code> = 1 setup, 1 market  ·  "
            "<code>/allout symbols all</code> = whole catalog  ·  <code>/allout exec account|paper</code>  ·  <code>/setmode allout</code>\n\n"
            "🎯 <b>You pick</b> (the bot picks the best equity curve for you)\n"
            "<code>/youpick</code> - 5-question survey: style, monthly goal, loss budget, trades/day, balance. "
            "Then the bot ranks every strategy and sets the setups, symbols, timeframes, risk, daily stops and slots itself.\n"
            "<code>/youpick show</code>  ·  <code>/youpick now</code>  ·  <code>/youpick off</code> - "
            "while it is on, it studies the news and your results and updates itself once a day.\n\n"
            "🕹 <b>Control</b>\n"
            "/run  ·  /stop  ·  /dashboard  ·  /status  ·  /showconfig  ·  /menu  ·  /link\n"
            "<code>/redeploy</code> - save state, stop cleanly and start the latest GitHub version (GitHub Actions, or a host with REDEPLOY_HOOK_URL)\n"
            "<code>/permission on|off|status</code> - deep changes. OFF by default: I ask you with a reason before disabling a setup or changing daily/You pick plans. ON: I can do it by myself.\n"
            "Say <i>you got permission</i> to turn it ON, or <i>ask me first</i> / <i>permission off</i> to turn it OFF.\n"
            "<code>/changes</code> - list recent bot changes: disabled setups and rule changes, with reasons.\n"
            "<code>/revert [number]</code> - undo a change (or /revert for the newest active one). Each change note also has a Revert button.\n"
            "<code>/resetchanges</code> - revert all active changes at once and go back to how it was before them.\n"
            "<code>/pnl [today|week|month|all]</code> - broker P&amp;L (also <code>/week</code> <code>/month</code> <code>/all</code>)\n\n"
            "💡 <b>Tips</b>\n"
            "• TradeLocker says 'instrument not found'? Run <code>/listsymbols btc</code>, "
            "then <code>/setsymbol &lt;THAT_NAME&gt;</code>.\n"
            "• 🎯 setups (RSI2, CumRSI2, Double-7, Williams %R, 3-Bar) are in /menu → 🧠 Trade Setups.\n"
            "• ₿ Crypto trades 24/7 via the built-in Binance feed + paper broker.\n\n"
            "⚠️ <i>This bot places real automated orders once /run is active. Paper trade first.</i>"
        )

    @staticmethod
    def _help_parts() -> list[str]:
        """Split help (including the stock/options section) into Telegram-safe messages."""
        text = TelegramTradingBot._help_text() + "\n\n" + TelegramTradingBot._stock_help_text()
        chunks: list[str] = []
        cur = ""
        for block in re.split(r"\n\s*\n", text):
            candidate = block if not cur else cur + "\n\n" + block
            if len(candidate) > 3800 and cur:
                chunks.append(cur)
                cur = block
            else:
                cur = candidate
        if cur:
            chunks.append(cur)
        return chunks

    @staticmethod
    def _loss_filter(args: Any) -> tuple[str | None, str | None]:
        symbol = ""
        account = ""
        for raw in (args or []):
            value = str(raw or "").strip()
            low = value.lower()
            if low in ("sim", "paper", "demo", "live"):
                account = "sim" if low == "paper" else low
            elif value and not symbol:
                symbol = value.upper()
        return symbol or None, account or None

    async def _losses_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        from bot import discovery
        symbol, account = self._loss_filter(getattr(context, "args", None))
        text = discovery.loss_review_text(update.effective_user.id, symbol=symbol, account=account)
        await update.message.reply_text(text)

    async def _review_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._losses_command(update, context)

    async def _help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        for part in self._help_parts():
            try:
                await update.message.reply_text(part, parse_mode=HTML)
            except Exception:  # noqa: BLE001 - HTML/limit issues must not hide the help
                await update.message.reply_text(_strip_tags(part))

    async def _setbroker(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if len(context.args) != 1:
            await update.message.reply_text(
                "Usage: /setbroker <tradovate|tradelocker|ninjatrader|crypto_paper|vest>"
            )
            return
        try:
            broker = normalize_broker_name(context.args[0])
        except BrokerApiError as exc:
            await update.message.reply_text(str(exc))
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        config.broker = broker
        config.enabled = False
        route_config_symbol(config, broker)
        self._store.save_user_config(user_id, config)
        await update.message.reply_text(
            f"Broker set to: {broker}\nDefault symbol for this broker: {config.strategy.symbol}"
        )

    async def _vestscan(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log into Vest server-side and send back screenshots + a page map (for selector capture)."""
        import io

        config = self._store.get_user_config(update.effective_user.id)
        if not config or normalize_broker_name(config.broker) != "vest" or not config.credentials:
            await update.message.reply_text("Set it up first: /setbroker vest, then /setcreds vest <email> <password>")
            return
        await update.message.reply_text("Scanning Vest... (up to a minute)")
        try:
            client = create_broker_client("vest", config.credentials)
            stages = await asyncio.to_thread(client.scan_pages)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("Vest scan failed")
            reason = str(exc) if isinstance(exc, BrokerApiError) else type(exc).__name__
            await update.message.reply_text(f"Vest scan failed: {reason}")
            return
        report: list[str] = []
        for stage in stages:
            await update.message.reply_photo(io.BytesIO(stage["png"]), caption=f"{stage['label']}\n{stage['url']}"[:900])
            report.append(f"=== {stage['label']} | {stage['url']}")
            report += [f"$ {line}" for line in stage["money_lines"]]
            for el in stage["elements"]:
                parts = [f"{k}={el[k]!r}" for k in ("text", "placeholder", "aria", "id", "name", "testid", "role", "type") if el.get(k)]
                report.append(f"{el['tag']} " + " ".join(parts))
        doc = io.BytesIO("\n".join(report).encode("utf-8"))
        doc.name = "vest_scan.txt"
        await update.message.reply_document(doc, caption="Forward this file to Claude to capture the selectors.")

    async def _set_stock_creds(self, update: Update, context: ContextTypes.DEFAULT_TYPE, args: list[str]) -> None:
        """Save & verify Robinhood/Webull credentials (separate from the engine broker)."""
        from bot import stock_brokers
        broker = stock_brokers.canonical_stock_broker(args[0]) if args else ""
        if not broker:
            await update.message.reply_text("Usage: /setcreds robinhood ... | /setcreds webull ... (see /help)")
            return
        try:
            creds = stock_brokers.parse_stock_creds(broker, args[1:])
        except stock_brokers.StockBrokerError as exc:
            await update.message.reply_text(str(exc))
            return
        user_id = update.effective_user.id
        mode = str(creds.get("mode") or "live").lower()
        if mode == "dry":
            self._store.save_stock_creds(user_id, broker, creds)
            cash = float(creds.get("dry_cash") or 10000.0)
            await update.message.reply_text(
                f"{broker.title()} linked in DRY RUN mode (preview only, no login, no real orders).\n"
                f"Simulated cash: ${cash:,.2f}\n"
                "Ask: 'use my robinhood funds to diversify into 5 stocks' or "
                "'buy 1 NVDA 200 call exp 2027-01-15'. /portfolio shows it."
            )
            return
        await update.message.reply_text(f"Checking {broker.title()} login...")
        try:
            client = stock_brokers.get_stock_client(broker, creds, user_id)
            summary = await asyncio.to_thread(client.account_summary)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc) if isinstance(exc, stock_brokers.StockBrokerError) else f"{type(exc).__name__}: {exc}"
            await update.message.reply_text(
                f"Could not link {broker.title()}: {detail[:500]}\nNothing was saved. Check the details and try again."
            )
            return
        self._store.save_stock_creds(user_id, broker, creds)
        await update.message.reply_text(self._stock_linked_text(broker, summary))

    @staticmethod
    def _stock_linked_text(broker: str, summary: Any) -> str:
        data = summary if isinstance(summary, dict) else {}

        def _num(value: Any) -> float:
            try:
                return float(value or 0)
            except (TypeError, ValueError):
                return 0.0

        acct = data.get("account_id") or data.get("account_number") or "default"
        return (
            f"{broker.title()} linked (LIVE). Credentials saved encrypted.\n"
            f"Account: {acct}\n"
            f"Equity ${_num(data.get('equity')):,.2f} · Cash ${_num(data.get('cash')):,.2f} · "
            f"Buying power ${_num(data.get('buying_power')):,.2f}\n"
            "Ask in plain text: 'use my robinhood funds to diversify into 5 stocks', "
            "'buy $500 of NVDA on webull', or 'buy 1 NVDA 200 call exp 2027-01-15'. /portfolio to view."
        )

    @staticmethod
    def _stock_accounts_lines(linked: dict[str, dict[str, Any]] | None) -> list[str]:
        from bot import stock_brokers
        data = linked if isinstance(linked, dict) else {}
        lines = ["📈 Stock brokers (Robinhood / Webull):"]
        for broker in ("robinhood", "webull"):
            creds = data.get(broker)
            if not creds:
                lines.append(f"• {broker.title()}: not linked")
            else:
                lines.append(f"• {broker.title()}: {stock_brokers.stock_creds_hint(broker, creds)}")
        return lines

    async def _accounts_menu_payload(self, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        """Text and buttons for the Accounts menu: engine accounts plus Robinhood/Webull logins."""
        config = self._store.get_user_config(user_id)
        linked = self._store.list_stock_creds(user_id) or {}
        lines: list[str] = []
        accounts: list[dict[str, Any]] = []
        selected_account_id = None
        selected_environment = None
        if not config or not config.credentials:
            lines.append("Engine broker account: not linked yet.")
            lines.append("Use ➕ Add engine broker account or /setcreds <broker> ..., or log in to Robinhood / Webull below.")
        else:
            broker = normalize_broker_name(config.broker)
            selected_environment = self._selected_environment_from_credentials(config.credentials)
            selected_account_id = config.account_id
            fetch_error = ""
            try:
                accounts = await asyncio.to_thread(self._fetch_accounts_cached, broker, config.credentials)
            except Exception as exc:  # noqa: BLE001
                fetch_error = str(exc)
            if fetch_error:
                lines.append(f"Engine accounts ({broker}): failed to fetch accounts: {fetch_error}")
            elif not accounts:
                lines.append(f"Engine accounts ({broker}): no accounts returned for these credentials.")
            else:
                lines.append(f"Accounts ({broker})")
                for account in accounts[:8]:
                    environment = str(account.get("environment", "")).strip().lower()
                    env_suffix = f" env={environment}" if environment in {"live", "demo"} else ""
                    acc_num = account.get("accNum")
                    acc_num_suffix = f" accNum={acc_num}" if acc_num is not None else ""
                    selected_marker = (
                        " ✅"
                        if str(account.get("id", "")).strip() == str(config.account_id or "").strip()
                        and (
                            selected_environment is None
                            or environment not in {"live", "demo"}
                            or environment == selected_environment
                        )
                        else ""
                    )
                    lines.append(
                        f"- id={account.get('id')} name={account.get('name')} balance={account.get('accountBalance')}"
                        f"{acc_num_suffix}{env_suffix}{selected_marker}"
                    )
        lines.append("")
        lines.extend(self._stock_accounts_lines(linked))
        markup = self._accounts_menu_markup(
            accounts,
            selected_account_id=selected_account_id,
            selected_environment=selected_environment,
            stock_linked=linked,
            show_add=True,
        )
        return "\n".join(lines), markup

    async def _show_accounts_menu(self, update: Update, note: str, user_id: int) -> None:
        text, markup = await self._accounts_menu_payload(user_id)
        await self._send_menu_message(update, (note + "\n\n" + text) if note else text, reply_markup=markup)

    @staticmethod
    def _stock_login_cancel_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton("✖ Cancel login", callback_data="stocklogin:cancel")]])

    async def _stock_login_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE, choice: str) -> None:
        user_data = getattr(context, "user_data", None)
        if not isinstance(user_data, dict):
            user_data = {}
            try:
                context.user_data = user_data
            except Exception:  # noqa: BLE001
                pass
        if choice == "cancel":
            user_data.pop("stock_login", None)
            await self._send_menu_message(
                update,
                "Login cancelled. Nothing was saved.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                        InlineKeyboardButton("🏠 Main", callback_data="menu:main"),
                    ]
                ]),
            )
            return
        from bot import stock_brokers
        broker = stock_brokers.canonical_stock_broker(choice)
        if not broker:
            await self._send_menu_message(update, "Unknown stock broker. Choose Robinhood or Webull.",
                                          reply_markup=self._add_account_markup())
            return
        if broker == "robinhood":
            prompt = (
                "🔐 Robinhood login · step 1 of 3\n\n"
                "Send your Robinhood email.\n"
                "Your password and 2FA code are asked next. I will try to delete those messages."
            )
            step = "username"
        else:
            prompt = (
                "🔐 Webull login · step 1 of 3\n\n"
                "Send your Webull App Key (from Webull OpenAPI).\n"
                "Next I ask for the App Secret and an access token (send `skip` if 2FA is off)."
            )
            step = "app_key"
        user_data["stock_login"] = {
            "broker": broker,
            "step": step,
            "data": {},
            "ts": time.time(),
            "tries": 0,
        }
        await self._send_menu_message(update, prompt, reply_markup=self._stock_login_cancel_markup())

    async def _handle_stock_login_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE, txt: str) -> bool:
        """Consume a plain-text reply while a Robinhood/Webull login prompt is open."""
        user_data = getattr(context, "user_data", None)
        if not isinstance(user_data, dict):
            return False
        state = user_data.get("stock_login")
        if not isinstance(state, dict):
            return False
        if time.time() - float(state.get("ts") or 0.0) > 600:
            user_data.pop("stock_login", None)
            return False
        from bot import stock_invest
        if stock_invest.looks_like_stock_request(txt):
            user_data.pop("stock_login", None)
            return False
        msg = update.message
        broker = str(state.get("broker") or "")
        step = str(state.get("step") or "")
        data = state.get("data")
        if not isinstance(data, dict):
            data = {}
            state["data"] = data
        raw = getattr(msg, "text", None) or txt
        low = raw.strip().lower()
        if low in {"cancel", "stop", "abort"}:
            user_data.pop("stock_login", None)
            await self._send_menu_message(update, "Login cancelled. Nothing was saved.",
                                          reply_markup=self._stock_login_cancel_markup())
            return True

        async def _delete_secret() -> None:
            try:
                await msg.delete()
            except Exception:  # noqa: BLE001 - deleting the secret message is a best-effort extra
                pass

        async def _ask(text: str, *, cancellable: bool = True) -> None:
            await self._send_menu_message(
                update, text, reply_markup=self._stock_login_cancel_markup() if cancellable else None
            )

        async def _fail(reason: str, next_step: str, hint: str) -> None:
            state["tries"] = int(state.get("tries") or 0) + 1
            if state["tries"] >= 6:
                user_data.pop("stock_login", None)
                await self._send_menu_message(
                    update,
                    f"{broker.title()} login failed after several tries: {reason[:400]}\nNothing was saved.",
                    reply_markup=InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("🔁 Try again", callback_data=f"stocklogin:{broker}"),
                            InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                        ]
                    ]),
                )
                return
            state["step"] = next_step
            await _ask(f"Could not log in to {broker.title()}: {reason[:400]}\nNothing was saved.\n\n{hint}")

        async def _verify(creds: dict[str, Any]) -> bool:
            from bot import stock_brokers
            await _ask(f"Checking {broker.title()} login...", cancellable=False)
            try:
                client = stock_brokers.get_stock_client(broker, creds, int(update.effective_user.id))
                summary = await asyncio.wait_for(asyncio.to_thread(client.account_summary), timeout=75.0)
            except Exception as exc:  # noqa: BLE001
                reason = str(exc) if isinstance(exc, stock_brokers.StockBrokerError) else f"{type(exc).__name__}: {exc}"
                low_reason = reason.lower()
                if broker == "robinhood":
                    if any(w in low_reason for w in ("verification", "sms", "email code", "mfa", "6-digit", "code", "device", "challenge")):
                        state["data"]["mfa_code"] = ""
                        await _fail(reason, "mfa", "Send a fresh 6-digit code (or your base32 TOTP secret). Say `skip` only if 2FA is off.")
                    else:
                        await _fail(reason, "password", "Send your Robinhood password again.")
                else:
                    if any(w in low_reason for w in ("401", "403", "token", "unauthor", "2fa", "mfa", "permission")):
                        await _fail(reason, "access_token", "Send a new Webull access token, or `skip` if 2FA is off.")
                    else:
                        await _fail(reason, "app_secret", "Send your Webull App Secret again.")
                return True
            self._store.save_stock_creds(int(update.effective_user.id), broker, creds)
            user_data.pop("stock_login", None)
            await self._send_menu_message(
                update,
                self._stock_linked_text(broker, summary),
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("📊 Portfolio", callback_data="stock:portfolio"),
                        InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                    ]
                ]),
            )
            return True

        if broker == "robinhood":
            if step == "username":
                if not txt or len(txt) > 200 or " " in txt or "@" not in txt:
                    await _ask("Send your Robinhood email (for example name@example.com), or tap Cancel.")
                    return True
                data["username"] = txt
                state["step"] = "password"
                await _ask("Send your Robinhood password.\nIt is stored encrypted only. I will try to delete that message.")
                return True
            if step == "password":
                if not raw:
                    await _ask("Send your Robinhood password, or tap Cancel.")
                    return True
                data["password"] = raw
                await _delete_secret()
                state["step"] = "mfa"
                await _ask("Robinhood 2FA: send your 6-digit code, your base32 TOTP secret, or `skip` if 2FA is off.")
                return True
            if step == "mfa":
                token = txt.strip()
                for prefix in ("code=", "code:", "code ", "secret=", "secret:", "secret "):
                    if token.lower().startswith(prefix):
                        token = token[len(prefix):].strip()
                        break
                mfa_code = ""
                mfa_secret = ""
                if token.lower() in {"", "skip", "-", "none", "no", "off"}:
                    pass
                elif re.fullmatch(r"\d{6}", token):
                    mfa_code = token
                else:
                    clean = re.sub(r"[\s-]+", "", token).upper()
                    if re.fullmatch(r"[A-Z2-7]{16,64}", clean):
                        mfa_secret = clean
                    else:
                        await _ask("That is not a 6-digit code or a base32 TOTP secret. "
                                   "Send a 6-digit code, your TOTP secret, or `skip` if 2FA is off.")
                        return True
                creds = {
                    "mode": "live",
                    "username": str(data.get("username") or ""),
                    "password": str(data.get("password") or ""),
                    "mfa_secret": mfa_secret,
                    "mfa_code": mfa_code,
                    "dry_cash": 10000.0,
                }
                if mfa_secret or mfa_code:
                    await _delete_secret()
                return await _verify(creds)
            state["step"] = "username"
            await _ask("Send your Robinhood email to start again, or tap Cancel.")
            return True

        if broker == "webull":
            if step == "app_key":
                if not txt or " " in txt or len(txt) > 300:
                    await _ask("Send your Webull App Key (one line, no spaces), or tap Cancel.")
                    return True
                data["app_key"] = txt
                state["step"] = "app_secret"
                await _ask("Send your Webull App Secret.\nIt is stored encrypted only. I will try to delete that message.")
                return True
            if step == "app_secret":
                if not raw:
                    await _ask("Send your Webull App Secret, or tap Cancel.")
                    return True
                data["app_secret"] = raw
                await _delete_secret()
                state["step"] = "access_token"
                await _ask("Send your Webull access token if 2FA is on. Send `skip` if 2FA is off.")
                return True
            if step == "access_token":
                token = "" if low in {"skip", "-", "none", "no", "off"} else raw.strip()
                if token:
                    await _delete_secret()
                creds = {
                    "mode": "live",
                    "app_key": str(data.get("app_key") or ""),
                    "app_secret": str(data.get("app_secret") or ""),
                    "access_token": token,
                    "account_id": "",
                    "host": "",
                    "dry_cash": 10000.0,
                }
                return await _verify(creds)
            state["step"] = "app_key"
            await _ask("Send your Webull App Key to start again, or tap Cancel.")
            return True

        user_data.pop("stock_login", None)
        return False

    async def _invest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        from bot import stock_invest
        text = " ".join(context.args or [])
        reply = await asyncio.to_thread(
            stock_invest.handle_invest_command, self._store, update.effective_user.id, text
        )
        self._append_chat_log("USER", f"/invest {text}".strip())
        self._append_chat_log("NOVA", reply)
        await update.message.reply_text(reply[:4000])

    async def _portfolio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        from bot import stock_invest
        reply = await asyncio.to_thread(
            stock_invest.handle_portfolio_command, self._store, update.effective_user.id
        )
        await update.message.reply_text(reply[:4000])

    async def _clearstock(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        from bot import stock_brokers
        args = context.args or []
        user_id = update.effective_user.id
        if not args:
            self._store.delete_stock_creds(user_id)
            await update.message.reply_text("Stock broker credentials removed (Robinhood + Webull).")
            return
        broker = stock_brokers.canonical_stock_broker(args[0])
        if not broker:
            await update.message.reply_text("Usage: /clearstock [robinhood|webull]")
            return
        self._store.delete_stock_creds(user_id, broker)
        await update.message.reply_text(f"{broker.title()} credentials removed.")

    async def _setcreds(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = context.args
        if not args:
            await update.message.reply_text("Use /help to see broker-specific /setcreds formats.")
            return
        from bot import stock_brokers
        if stock_brokers.canonical_stock_broker(args[0]):
            await self._set_stock_creds(update, context, args)
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)

        if args[0].lower() in BROKER_ALIASES:
            try:
                broker = normalize_broker_name(args[0])
            except BrokerApiError as exc:
                await update.message.reply_text(str(exc))
                return
            cred_args = args[1:]
        else:
            broker = normalize_broker_name(config.broker)
            cred_args = args

        if broker == "tradovate":
            if len(cred_args) < 5:
                await update.message.reply_text(
                    "Usage: /setcreds tradovate <username> <password> <appId> <cid> <sec> "
                    "[live|demo] [appVersion] [deviceId]"
                )
                return
            username, password, app_id, cid, sec = cred_args[:5]
            environment = cred_args[5].lower() if len(cred_args) > 5 else "live"
            app_version = cred_args[6] if len(cred_args) > 6 else "1.0.0"
            device_id = cred_args[7] if len(cred_args) > 7 else str(uuid.uuid4())
            if environment not in {"live", "demo"}:
                await update.message.reply_text("Environment must be either live or demo.")
                return
            config.credentials = {
                "name": username,
                "password": password,
                "app_id": app_id,
                "cid": cid,
                "sec": sec,
                "environment": environment,
                "app_version": app_version,
                "device_id": device_id,
            }
            config.account_id = None
            config.account_spec = None

        elif broker == "tradelocker":
            if len(cred_args) < 3:
                await update.message.reply_text(
                    "Usage: /setcreds tradelocker <email> <password> <server> [live|demo|both]"
                )
                return
            email, password, server = cred_args[:3]
            # No separate demo/live choice needed: both endpoints are tried and
            # the account you select decides where orders go.
            environment = cred_args[3].lower() if len(cred_args) > 3 else "both"
            if environment not in {"live", "demo", "both"}:
                await update.message.reply_text(
                    "Environment must be one of: live, demo, both."
                )
                return
            config.credentials = {
                "email": email,
                "password": password,
                "server": server,
                "environment": environment,
                "selected_environment": (
                    environment if environment in {"live", "demo"} else "demo"
                ),
            }
            config.account_id = None
            config.account_spec = None

        elif broker == "ninjatrader":
            if len(cred_args) < 1:
                await update.message.reply_text(
                    "Usage: /setcreds ninjatrader <accountName> [incomingDir] [priceSymbolOverride|-] [accountBalance]\n"
                    "Example: /setcreds ninjatrader Sim101 \"/path/to/incoming\" - 5000\n"
                    "The balance is needed because NinjaTrader OIF has no balance feed."
                )
                return
            account_name = cred_args[0]
            incoming_dir = (
                cred_args[1]
                if len(cred_args) > 1
                else str(Path.home() / "Documents" / "NinjaTrader 8" / "incoming")
            )
            price_override = cred_args[2] if len(cred_args) > 2 else ""
            if price_override == "-":
                price_override = ""
            balance: float | None = None
            if len(cred_args) > 3:
                try:
                    balance = float(cred_args[3])
                except ValueError:
                    balance = None
                if balance is None or balance <= 0:
                    await update.message.reply_text(
                        "Account balance must be a positive number. "
                        "Usage: /setcreds ninjatrader <accountName> [incomingDir] [priceSymbolOverride|-] [accountBalance]"
                    )
                    return
            config.credentials = {
                "account_name": account_name,
                "incoming_dir": incoming_dir,
                "price_symbol_override": price_override,
            }
            if balance is not None:
                config.credentials["account_balance"] = balance
            config.account_id = account_name
            config.account_spec = account_name

        elif broker == "crypto_paper":
            # /setcreds crypto_paper [startingBalance] [accountName]
            try:
                starting_balance = float(cred_args[0]) if len(cred_args) > 0 else 10_000.0
            except ValueError:
                await update.message.reply_text(
                    "Starting balance must be numeric. e.g. /setcreds crypto_paper 5000"
                )
                return
            account_name = cred_args[1] if len(cred_args) > 1 else "PAPER-CRYPTO"
            config.credentials = {
                "starting_balance": max(100.0, starting_balance),
                "account_name": account_name,
            }
            config.account_id = account_name
            config.account_spec = account_name
            # Default to BTC 24/7 if no crypto symbol set yet
            if not (config.strategy.symbol or "").upper().endswith("USDT"):
                config.strategy.symbol = "BTCUSDT"
                config.strategy.quantity = max(0.001, config.strategy.quantity)
                config.strategy.asset_class = "crypto"

        elif broker == "vest":
            if len(cred_args) < 2:
                await update.message.reply_text(
                    "Usage: /setcreds vest <email> <password> [auto|dry|live]  (auto = real orders only if funded, default)"
                )
                return
            email, password = cred_args[:2]
            mode = cred_args[2].lower() if len(cred_args) > 2 else "auto"
            if mode not in {"auto", "dry", "live"}:
                await update.message.reply_text("Mode must be auto, dry or live.")
                return
            config.credentials = {"email": email, "password": password, "mode": mode}
            config.account_id = None
            config.account_spec = None
            config.strategy.symbol = "BTCUSDT"
            config.strategy.quantity = min(max(0.001, config.strategy.quantity), 0.05)
            config.strategy.asset_class = "crypto"

        else:
            await update.message.reply_text("Unsupported broker.")
            return

        config.broker = broker
        config.enabled = False
        route_config_symbol(config, broker)
        self._store.save_user_config(user_id, config)
        accounts: list[dict[str, Any]] = []
        fetch_error: str | None = None
        try:
            accounts = await asyncio.to_thread(
                self._fetch_accounts,
                broker,
                config.credentials or {},
            )
        except Exception as exc:  # noqa: BLE001
            fetch_error = str(exc)

        auto_selected = False
        if accounts and (config.account_id is None or not config.account_spec):
            self._apply_account_selection(config, broker, accounts[0])
            self._store.save_user_config(user_id, config)
            auto_selected = True

        if auto_selected:
            await update.message.reply_text(
                f"Credentials saved (encrypted) for broker={broker}. "
                f"Auto-selected account id={config.account_id}."
            )
        elif fetch_error:
            await update.message.reply_text(
                f"Credentials saved (encrypted) for broker={broker}. "
                f"Could not auto-load accounts yet: {fetch_error}"
            )
        else:
            await update.message.reply_text(
                f"Credentials saved (encrypted) for broker={broker}. "
                "Accounts are loaded below for one-tap selection."
            )

        if accounts:
            selected_environment = self._selected_environment_from_credentials(config.credentials)
            lines = [f"Accounts ({broker})"]
            for account in accounts[:8]:
                environment = str(account.get("environment", "")).strip().lower()
                env_suffix = f" env={environment}" if environment in {"live", "demo"} else ""
                acc_num = account.get("accNum")
                acc_num_suffix = f" accNum={acc_num}" if acc_num is not None else ""
                selected_marker = (
                    " ✅"
                    if str(account.get("id", "")).strip() == str(config.account_id or "").strip()
                    and (
                        selected_environment is None
                        or environment not in {"live", "demo"}
                        or environment == selected_environment
                    )
                    else ""
                )
                selected_marker = (
                    " ✅"
                    if str(account.get("id", "")).strip() == str(config.account_id or "").strip()
                    and (
                        selected_environment is None
                        or environment not in {"live", "demo"}
                        or environment == selected_environment
                    )
                    else ""
                )
                lines.append(
                    f"- id={account.get('id')} name={account.get('name')} balance={account.get('accountBalance')}{acc_num_suffix}{env_suffix}{selected_marker}"
                )
            await update.message.reply_text(
                "\n".join(lines),
                reply_markup=self._accounts_menu_markup(
                    accounts,
                    selected_account_id=config.account_id,
                    selected_environment=selected_environment,
                    stock_linked=self._store.list_stock_creds(user_id),
                ),
            )

    def _fetch_accounts(self, broker: str, credentials: dict[str, Any]) -> list[dict[str, Any]]:
        normalized_broker = normalize_broker_name(broker)
        if normalized_broker != "tradelocker":
            client = create_broker_client(normalized_broker, credentials)
            try:
                return client.list_accounts()
            finally:
                client.close()

        configured_environment = str(credentials.get("environment", "") or "").strip().lower()
        selected = str(
            credentials.get("selected_environment") or configured_environment or ""
        ).strip().lower()
        first = configured_environment if configured_environment in {"demo", "live"} else (
            selected if selected in {"demo", "live"} else "demo")
        # Log in to the environment that worked before first, then try the other.
        # A login typed for one account type still finds accounts on the other
        # endpoint, so the selected account alone decides where orders go.
        environments = [first, "live" if first == "demo" else "demo"]

        combined_accounts: list[dict[str, Any]] = []
        errors: list[Exception] = []
        for env in environments:
            env_credentials = dict(credentials)
            env_credentials["environment"] = env
            env_credentials["selected_environment"] = env
            try:
                client = create_broker_client(normalized_broker, env_credentials)
                try:
                    accounts = client.list_accounts()
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001 - one endpoint may reject the login
                errors.append(exc)
                continue

            for account in accounts:
                account_with_env = dict(account)
                account_with_env["environment"] = env
                combined_accounts.append(account_with_env)
        if not combined_accounts and errors:
            raise errors[0]
        return combined_accounts

    def _fetch_accounts_cached(self, broker: str, credentials: dict[str, Any], max_age: float = 20.0) -> list[dict[str, Any]]:
        """Short cache for account menus and account switches (avoids repeated logins)."""
        try:
            raw = json.dumps(credentials or {}, sort_keys=True, default=str)
            key = f"{normalize_broker_name(broker)}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
        except Exception:  # noqa: BLE001 - cache failure must not block the call
            return self._fetch_accounts(broker, credentials)
        cache = getattr(self, "_accounts_cache", None)
        if cache is None:
            cache = {}
            self._accounts_cache = cache
        now = time.monotonic()
        hit = cache.get(key)
        if hit and now - hit[0] < max_age:
            return [dict(a) for a in hit[1]]
        accounts = self._fetch_accounts(broker, credentials)
        cache[key] = (now, [dict(a) for a in accounts])
        return [dict(a) for a in accounts]

    # ----- Copy trading: link more accounts (any broker) and mirror orders ----
    @staticmethod
    def _copy_parse_creds(broker: str, cred_args: list[str]) -> tuple[dict[str, Any] | None, str]:
        """Same login formats as /setcreds, for a copy-trading login."""
        if broker == "tradovate":
            if len(cred_args) < 5:
                return None, ("Usage: /copy add tradovate <username> <password> <appId> <cid> <sec> "
                              "[live|demo] [appVersion] [deviceId]")
            username, password, app_id, cid, sec = cred_args[:5]
            environment = cred_args[5].lower() if len(cred_args) > 5 else "live"
            app_version = cred_args[6] if len(cred_args) > 6 else "1.0.0"
            device_id = cred_args[7] if len(cred_args) > 7 else str(uuid.uuid4())
            if environment not in {"live", "demo"}:
                return None, "Environment must be either live or demo."
            return {"name": username, "password": password, "app_id": app_id, "cid": cid,
                    "sec": sec, "environment": environment, "app_version": app_version,
                    "device_id": device_id}, ""
        if broker == "tradelocker":
            if len(cred_args) < 3:
                return None, "Usage: /copy add tradelocker <email> <password> <server> [live|demo|both]"
            email, password, server = cred_args[:3]
            environment = cred_args[3].lower() if len(cred_args) > 3 else "demo"
            if environment not in {"live", "demo", "both"}:
                return None, "Environment must be one of: live, demo, both."
            return {"email": email, "password": password, "server": server,
                    "environment": environment,
                    "selected_environment": environment if environment in {"live", "demo"} else "demo"}, ""
        if broker == "ninjatrader":
            if len(cred_args) < 1:
                return None, ("Usage: /copy add ninjatrader <accountName> [incomingDir] "
                              "[priceSymbolOverride|-] [accountBalance]")
            account_name = cred_args[0]
            incoming_dir = (cred_args[1] if len(cred_args) > 1
                            else str(Path.home() / "Documents" / "NinjaTrader 8" / "incoming"))
            price_override = cred_args[2] if len(cred_args) > 2 else ""
            if price_override == "-":
                price_override = ""
            creds: dict[str, Any] = {"account_name": account_name, "incoming_dir": incoming_dir,
                                      "price_symbol_override": price_override}
            if len(cred_args) > 3:
                try:
                    balance = float(cred_args[3])
                except ValueError:
                    balance = -1.0
                if balance <= 0:
                    return None, ("Account balance must be a positive number. Usage: /copy add ninjatrader "
                                  "<accountName> [incomingDir] [priceSymbolOverride|-] [accountBalance]")
                creds["account_balance"] = balance
            return creds, ""
        if broker == "vest":
            if len(cred_args) < 2:
                return None, "Usage: /copy add vest <email> <password> [auto|dry|live]"
            email, password = cred_args[:2]
            mode = cred_args[2].lower() if len(cred_args) > 2 else "auto"
            if mode not in {"auto", "dry", "live"}:
                return None, "Mode must be auto, dry or live."
            return {"email": email, "password": password, "mode": mode}, ""
        return None, "Copy accounts must be a real broker: tradovate, tradelocker, ninjatrader or vest."

    @staticmethod
    def _copy_is_primary(config: UserConfig, broker: str, env: str, account_id: str) -> bool:
        try:
            if normalize_broker_name(config.broker) != broker:
                return False
        except Exception:  # noqa: BLE001
            return False
        if str(config.account_id or "").strip().lower() != str(account_id or "").strip().lower():
            return False
        creds = config.credentials or {}
        p_env = str(creds.get("selected_environment") or creds.get("environment") or "").lower()
        if p_env in {"demo", "live"} and env in {"demo", "live"}:
            return p_env == env
        return True

    def _copy_menu_payload(self, uid: int, config: UserConfig) -> tuple[str, InlineKeyboardMarkup | None]:
        from bot import copy_trade
        accounts = list(config.copy_accounts or [])
        lines = ["🔁 Copy trading"]
        if config.credentials and config.account_id:
            creds = config.credentials or {}
            env = str(creds.get("selected_environment") or creds.get("environment") or "").lower()
            env_txt = f" ({env})" if env in {"demo", "live"} else ""
            lines.append(f"Active account: {config.broker} {config.account_id}{env_txt}")
            broker = str(config.broker or "").lower()
            if broker == "crypto_paper" or (broker == "vest" and str(creds.get("mode", "auto")).lower() == "dry"):
                lines.append("Note: your active account is on simulation/dry mode now, so no real orders fire yet. Copy orders start when it fires real orders.")
        else:
            lines.append("Active account: not set yet. Use /setcreds, then /accounts.")
        lines += ["", "Every ON account gets each real order with the same % risk on its own balance. Symbols convert per broker. If a copy cannot fire safely, it is skipped and the reason shows here.",
                  "Turning an account OFF stops NEW copies only. Open copies still get the close and stop updates, so they never stay open alone.",
                  "Stops: TradeLocker, Tradovate and NinjaTrader copies move their broker stop with the main account. "
                  "If a broker stop cannot be moved, or on Vest (no broker stop), a software stop watches the copy while the bot runs.",
                  "Restarts: the bot checks saved copies against the real accounts at start, closes copies whose main trade is flat, and warns when a copy is missing. Copy results and last status survive a restart.",
                  "Partial exits: copied on TradeLocker and any broker that can close part of a position. If a broker cannot, the copy keeps full size until the full exit.", ""]
        rows: list[list[InlineKeyboardButton]] = []
        if not accounts:
            lines.append("Copy accounts: none yet. Add a login, then tap the account to copy:")
            lines.append("/copy add tradelocker <email> <pass> <server> [live|demo|both]")
            lines.append("/copy add tradovate <user> <pass> <appId> <cid> <sec> [live|demo]")
            lines.append("/copy add vest <email> <pass> [auto|dry|live]")
            lines.append("/copy add ninjatrader <accountName> [incomingDir] [priceSymbolOverride|-] [accountBalance]")
            lines.append("  (NinjaTrader OIF has no balance feed. Add your balance, or copies on it are skipped.)")
        else:
            lines.append("Copy accounts:")
            for i, acc in enumerate(accounts, 1):
                on = bool(acc.get("enabled", True))
                env = str(acc.get("environment") or "")
                env_txt = f" {env}" if env in {"demo", "live"} else ""
                name = str(acc.get("account_spec") or "")
                name_txt = f" ({name})" if name and name != str(acc.get("account_id")) else ""
                try:
                    scale = float(acc.get("scale", 1.0) or 1.0)
                except (TypeError, ValueError):
                    scale = 1.0
                row = f"{i}. {'✅ ON' if on else '⏸ OFF'} {acc.get('broker')}{env_txt} {acc.get('account_id')}{name_txt} · x{scale:g}"
                st = copy_trade.account_status(uid, acc)
                if st:
                    detail = str(st.get("detail") or "")[:110]
                    row += f" · last {st.get('action')} {'OK' if st.get('ok') else 'SKIPPED'}: {detail}"
                lines.append(row)
                rows.append([
                    InlineKeyboardButton(f"{'⏸ Turn off' if on else '▶️ Turn on'} {i}", callback_data=f"copy:toggle:{i - 1}"),
                    InlineKeyboardButton(f"🗑 Remove {i}", callback_data=f"copy:del:{i - 1}"),
                ])
        logins = list(config.copy_logins or [])
        if logins:
            lines.append("")
            lines.append("Logins: " + ", ".join(f"{l.get('id')} {l.get('broker')}" for l in logins))
        if accounts or logins:
            lines.append("")
            lines.append("Switch: /copy on <n> · /copy off <n> · /copy del <n> · /copy scale <n> <x> · /copy remove <loginId>")
        return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)

    async def _copy_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        config = self._get_or_create_config(uid)
        args = list(context.args or [])
        sub = args[0].lower() if args else ""
        usage = ("Usage: /copy | /copy add <broker> <login...> | /copy on|off|del <n> | "
                 "/copy scale <n> <x> | /copy remove <loginId>")
        if sub in ("", "show", "status"):
            text, kb = self._copy_menu_payload(uid, config)
            await update.message.reply_text(text, reply_markup=kb)
            return
        if sub == "add":
            if len(args) < 2:
                await update.message.reply_text(usage)
                return
            try:
                broker = normalize_broker_name(args[1])
            except BrokerApiError as exc:
                await update.message.reply_text(str(exc))
                return
            if broker not in ("tradovate", "tradelocker", "ninjatrader", "vest"):
                await update.message.reply_text("Copy accounts must be a real broker: tradovate, tradelocker, ninjatrader or vest.")
                return
            creds, err = self._copy_parse_creds(broker, args[2:])
            if err or creds is None:
                await update.message.reply_text(err or usage)
                return
            try:
                accounts = await asyncio.to_thread(self._fetch_accounts, broker, creds)
            except Exception as exc:  # noqa: BLE001
                await update.message.reply_text(f"Could not log in to {broker}: {exc}")
                return
            if not accounts:
                await update.message.reply_text(f"No accounts returned for {broker}. Nothing was saved.")
                return
            env_default = str(creds.get("selected_environment") or creds.get("environment") or "").lower()
            snapshot: list[dict[str, Any]] = []
            for acc in accounts[:12]:
                env = str(acc.get("environment") or env_default or "").lower()
                if env not in {"demo", "live"}:
                    env = env_default if env_default in {"demo", "live"} else ""
                snapshot.append({
                    "id": str(acc.get("id")), "name": str(acc.get("name") or acc.get("id")),
                    "accNum": acc.get("accNum"), "environment": env,
                    "balance": acc.get("accountBalance"),
                })
            existing_ids = [str(l.get("id") or "") for l in (config.copy_logins or [])]
            nums = [int(x[1:]) for x in existing_ids if x.startswith("L") and x[1:].isdigit()]
            login_id = f"L{max(nums or [0]) + 1}"
            logins = [l for l in (config.copy_logins or []) if str(l.get("id")) != login_id]
            logins.append({"id": login_id, "broker": broker, "credentials": creds,
                           "environment": env_default, "accounts": snapshot})
            config.copy_logins = logins
            self._store.save_user_config(uid, config)
            lines = [f"Login {login_id} saved ({broker}). Tap an account to copy-trade it:"]
            rows: list[list[InlineKeyboardButton]] = []
            for acc in snapshot:
                env = acc.get("environment") or ""
                bal = acc.get("balance")
                bal_txt = f" balance={bal}" if bal is not None else ""
                env_txt = f" env={env}" if env else ""
                lines.append(f"- id={acc['id']} name={acc['name']}{bal_txt}{env_txt}")
                key_env = env or ""
                on = any(str(a.get("broker")) == broker and str(a.get("account_id")) == str(acc["id"])
                         and str(a.get("environment") or "") == key_env for a in (config.copy_accounts or []))
                mark = "✅ ON" if on else "➕ Copy"
                env_lbl = f"{env.upper()} " if env in {"demo", "live"} else ""
                label = f"{mark}: {env_lbl}{acc['name']} ({acc['id']})"[:60]
                rows.append([InlineKeyboardButton(label, callback_data=f"copy:pick:{login_id}:{key_env}:{acc['id']}")])
            rows.append([InlineKeyboardButton("✅ Done", callback_data="copy:menu")])
            await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
            return
        if sub in ("on", "off", "del", "delete", "scale"):
            accounts = list(config.copy_accounts or [])
            try:
                idx = int(args[1]) - 1 if len(args) > 1 else -1
            except ValueError:
                idx = -1
            if idx < 0 or idx >= len(accounts):
                await update.message.reply_text(usage)
                return
            if sub in ("on", "off"):
                accounts[idx]["enabled"] = sub == "on"
                note = f"Copy {sub.upper()} for account {idx + 1}."
                if sub == "off":
                    note += " Open copies still get the close and stop updates."
            elif sub in ("del", "delete"):
                removed = accounts.pop(idx)
                note = f"Removed copy account {removed.get('broker')} {removed.get('account_id')}."
                note += " If a copy trade is open on it, close it on the broker: the bot can no longer reach it."
            else:
                try:
                    scale = float(args[2]) if len(args) > 2 else 0.0
                except ValueError:
                    scale = 0.0
                if not (0.05 <= scale <= 10.0):
                    await update.message.reply_text("Scale must be between 0.05 and 10. Example: /copy scale 1 0.5")
                    return
                accounts[idx]["scale"] = round(scale, 4)
                note = f"Copies on account {idx + 1} now use risk x{scale:g}."
            config.copy_accounts = accounts
            self._store.save_user_config(uid, config)
            text, kb = self._copy_menu_payload(uid, config)
            await update.message.reply_text(note + "\n\n" + text, reply_markup=kb)
            return
        if sub == "remove":
            if len(args) < 2:
                await update.message.reply_text(usage)
                return
            login_id = args[1].strip()
            logins = [l for l in (config.copy_logins or []) if str(l.get("id")) != login_id]
            if len(logins) == len(config.copy_logins or []):
                await update.message.reply_text(f"No copy login {login_id}. Use /copy to see logins.")
                return
            accounts = [a for a in (config.copy_accounts or []) if str(a.get("login_id")) != login_id]
            config.copy_logins = logins
            config.copy_accounts = accounts
            self._store.save_user_config(uid, config)
            text, kb = self._copy_menu_payload(uid, config)
            await update.message.reply_text(
                f"Removed login {login_id} and its copy accounts. If a copy trade is open on that login, "
                f"close it on the broker: the bot can no longer reach it.\n\n" + text, reply_markup=kb)
            return
        await update.message.reply_text(usage)

    async def _copy_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        uid = update.effective_user.id
        config = self._get_or_create_config(uid)
        parts = data.split(":", 4)
        action = parts[1] if len(parts) > 1 else ""
        note = ""
        if action == "pick":
            login_id = parts[2] if len(parts) > 2 else ""
            env = parts[3] if len(parts) > 3 else ""
            acc_id = parts[4] if len(parts) > 4 else ""
            login = next((l for l in (config.copy_logins or []) if str(l.get("id")) == login_id), None)
            acc = None
            if login is not None:
                acc = next((a for a in (login.get("accounts") or [])
                            if str(a.get("id")) == acc_id and str(a.get("environment") or "") == env), None)
            if login is None or acc is None:
                note = "That login or account was not found. Run /copy add again."
            else:
                broker = str(login.get("broker") or "")
                if self._copy_is_primary(config, broker, env, acc_id):
                    note = "That is your active account. It already fires the orders that get copied."
                else:
                    accounts = list(config.copy_accounts or [])
                    hit = next((i for i, a in enumerate(accounts)
                                if str(a.get("broker")) == broker and str(a.get("account_id")) == acc_id
                                and str(a.get("environment") or "") == env), None)
                    if hit is not None:
                        accounts.pop(hit)
                        note = f"Removed copy: {broker} {env} {acc_id}. If a copy trade is open there, close it on the broker."
                    else:
                        accounts.append({"login_id": login_id, "broker": broker, "account_id": acc_id,
                                         "account_spec": str(acc.get("name") or acc_id), "environment": env,
                                         "enabled": True, "scale": 1.0})
                        note = f"Copy ON: {broker} {env} {acc_id}. Real orders on your active account now copy here."
                        if env == "live":
                            note += " LIVE account: these are real orders."
                        if broker == "vest":
                            note += " Vest has no broker-side stop; a software stop watches it while the bot runs."
                    config.copy_accounts = accounts
                    self._store.save_user_config(uid, config)
        elif action in ("toggle", "del"):
            accounts = list(config.copy_accounts or [])
            try:
                idx = int(parts[2]) if len(parts) > 2 else -1
            except ValueError:
                idx = -1
            if 0 <= idx < len(accounts):
                if action == "toggle":
                    accounts[idx]["enabled"] = not bool(accounts[idx].get("enabled", True))
                    note = f"Copy {'ON' if accounts[idx]['enabled'] else 'OFF'} for account {idx + 1}."
                    if not accounts[idx]["enabled"]:
                        note += " Open copies still get the close and stop updates."
                else:
                    removed = accounts.pop(idx)
                    note = (f"Removed copy account {removed.get('broker')} {removed.get('account_id')}. "
                            "If a copy trade is open there, close it on the broker.")
                config.copy_accounts = accounts
                self._store.save_user_config(uid, config)
            else:
                note = "That copy account is not there anymore."
        text, kb = self._copy_menu_payload(uid, config)
        await self._send_menu_message(update, (note + "\n\n" + text) if note else text, reply_markup=kb)

    async def _accounts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        config = self._store.get_user_config(user_id)
        if not config or not config.credentials:
            text, markup = await self._accounts_menu_payload(user_id)
            await update.message.reply_text(text, reply_markup=markup)
            return

        broker = normalize_broker_name(config.broker)
        try:
            accounts = await asyncio.to_thread(self._fetch_accounts_cached, broker, config.credentials)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Failed to fetch accounts: {exc}")
            return

        if not accounts:
            await update.message.reply_text("No accounts returned for these credentials.")
            return

        selected_environment = self._selected_environment_from_credentials(config.credentials)
        lines = [f"Accounts ({broker}):"]
        for account in accounts:
            account_id = account.get("id")
            name = account.get("name")
            active = account.get("active", True)
            acc_num = account.get("accNum")
            balance = account.get("accountBalance")
            environment = str(account.get("environment", "")).strip().lower()
            env_suffix = f" env={environment}" if environment in {"live", "demo"} else ""
            selected_marker = (
                " ✅"
                if str(account_id or "").strip() == str(config.account_id or "").strip()
                and (
                    selected_environment is None
                    or environment not in {"live", "demo"}
                    or environment == selected_environment
                )
                else ""
            )
            if acc_num is None:
                lines.append(
                    f"- id={account_id} name={name} active={active} balance={balance}{env_suffix}{selected_marker}"
                )
            else:
                lines.append(
                    f"- id={account_id} name={name} active={active} accNum={acc_num} balance={balance}{env_suffix}{selected_marker}"
                )
        await update.message.reply_text(
            "\n".join(lines),
            reply_markup=self._accounts_menu_markup(
                accounts,
                selected_account_id=config.account_id,
                selected_environment=selected_environment,
                stock_linked=self._store.list_stock_creds(user_id),
            ),
        )

    async def _setaccount(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if len(context.args) != 1:
            await update.message.reply_text(
                "Usage: /setaccount <accountId|accNum|name|live:accountId|demo:accountId>"
            )
            return
        selected_arg = str(context.args[0]).strip()
        selected_environment: str | None = None
        selected_id = selected_arg
        if ":" in selected_arg:
            env_prefix, raw_identifier = selected_arg.split(":", 1)
            env_prefix = env_prefix.strip().lower()
            raw_identifier = raw_identifier.strip()
            if env_prefix in {"live", "demo"} and raw_identifier:
                selected_environment = env_prefix
                selected_id = raw_identifier
        user_id = update.effective_user.id
        config = self._store.get_user_config(user_id)
        if not config or not config.credentials:
            await update.message.reply_text("No credentials found. Use /setcreds first.")
            return

        broker = normalize_broker_name(config.broker)
        try:
            accounts = await asyncio.to_thread(self._fetch_accounts_cached, broker, config.credentials)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Failed to fetch accounts: {exc}")
            return

        selected_normalized = selected_id.lower()
        candidates = [
            account
            for account in accounts
            if selected_normalized
            in {
                str(account.get("id", "")).strip().lower(),
                str(account.get("accNum", "")).strip().lower(),
                str(account.get("name", "")).strip().lower(),
            }
            and (
                selected_environment is None
                or str(account.get("environment", "")).strip().lower() == selected_environment
            )
        ]
        if not candidates:
            await update.message.reply_text(
                "That account was not found. Use /accounts and pass id, accNum, or exact name."
            )
            return
        if selected_environment is None and len(candidates) > 1:
            candidate_envs = sorted(
                {
                    str(account.get("environment", "")).strip().lower()
                    for account in candidates
                    if str(account.get("environment", "")).strip().lower() in {"live", "demo"}
                }
            )
            if len(candidate_envs) > 1:
                await update.message.reply_text(
                    "That identifier matches accounts in multiple environments. "
                    "Use live:<accountId> or demo:<accountId>."
                )
                return

        match = candidates[0]
        old_account_id = config.account_id
        self._apply_account_selection(config, broker, match)
        self._store.save_user_config(user_id, config)
        environment_suffix = ""
        if (
            broker == "tradelocker"
            and isinstance(config.credentials, dict)
            and str(config.credentials.get("selected_environment", "")).strip().lower()
            in {"live", "demo"}
        ):
            environment_suffix = (
                f", environment={str(config.credentials['selected_environment']).strip().lower()}"
            )
        switch_note = await self._restart_on_account_switch(user_id, config, old_account_id)
        await update.message.reply_text(
            f"Selected account id={config.account_id}, accountSpec={config.account_spec}{environment_suffix}.{switch_note}"
        )
    async def _refresh_dashboard(self, query: Any, user_id: int, key: tuple[int, int]) -> None:
        try:
            for _ in range(30):
                await asyncio.sleep(10)
                await query.edit_message_text(await self._dashboard_text(user_id),
                                              reply_markup=self._dashboard_markup(), parse_mode=HTML)
                if not self._manager.status(user_id).running:
                    break
        except Exception:
            return  # A deleted/expired message stops live refresh.
        finally:
            if self._live_dashboards.get(key) is asyncio.current_task():
                self._live_dashboards.pop(key, None)

    async def _alloutsymbols_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._allout_apply(update, ["symbols"] + list(context.args or []))
    async def _allout_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = list(context.args or [])
        if not args:
            # Pressing /allout with no arguments now uses the same 5-question
            # survey as the AllOut button and You pick. Manual flags still work.
            uid = update.effective_user.id
            await self._youpick_start_survey(update, context, uid)
            return
        await self._allout_apply(update, args)

    async def _allout_apply(self, update: Update, args: list[str]) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        # Allow "minpf=1" / "minpf:1" style input as well as "minpf 1".
        if len(args) == 1 and args[0].lower().startswith(("minpf", "min_pf", "pf")):
            for sep in ("=", ":"):
                if sep in args[0]:
                    left, right = args[0].split(sep, 1)
                    args = [left, right]
                    break
        cmd = args[0].lower() if args else ""
        notice = ""
        try:
            patch: dict[str, Any] = {}
            if cmd:
                if self._manager.status(uid).running:
                    raise ValueError("Use /stop before changing the scanner setup.")
                if cmd in {"all", "everything", "on", "market", "markets", "strategies", "alltf"} and len(args) == 1:
                    patch = {"on": True, "scope": "all" if cmd in {"on", "alltf"} else cmd}
                    if cmd in {"all", "everything", "on", "strategies", "alltf"}:
                        patch.update({"style": "all", "setups": []})     # every setup, no stale picks
                    if cmd in {"all", "everything", "alltf"}:
                        patch.update({"timeframes": list(ALL_TIMEFRAMES), "timeframes_custom": True})
                        notice = "All strategies + all timeframes + all markets selected."
                    elif cmd in {"on", "strategies"}:
                        notice = "Scanning every setup."
                elif cmd in {"setups", "setup"}:
                    from bot.models import SUPPORTED_STRATEGY_MODES as _M
                    names = sorted(_M)
                    want = [a.lower() for a in re.split(r"[ ,]+", " ".join(args[1:]).strip()) if a]
                    if not want or want == ["list"]:
                        raise ValueError("Setups: " + ", ".join(names) + "\nUse /allout setups all, or /allout setups <name> [name...] (partial names ok).")
                    if want == ["all"]:
                        patch = {"setups": [], "style": "all"}
                        notice = "Scanning every setup."
                    else:
                        picked: list[str] = []
                        for w in want:
                            hits = [n for n in names if n == w] or [n for n in names if w in n]
                            if len(hits) != 1:
                                raise ValueError(f"'{w}' matches {len(hits)} setups. /allout setups list")
                            picked.append(hits[0])
                        patch = {"setups": list(dict.fromkeys(picked))}
                        notice = "Only scanning: " + ", ".join(patch["setups"]) + ". Markets: /allout symbols ... or all."
                elif cmd == "off" and len(args) == 1:
                    patch = {"on": False}
                elif cmd in {"tf", "timeframes"}:
                    items = re.split(r"[ ,]+", " ".join(args[1:]).strip().lower())
                    if items == ["all"]:
                        patch = {"timeframes": list(ALL_TIMEFRAMES), "timeframes_custom": True}
                        notice = "Scanning every supported timeframe (1s to 1d)."
                    else:
                        times = set()
                        for item in items:
                            match = re.fullmatch(r"(\d+)([smhd]?)", item.lower())
                            if not match:
                                raise ValueError("Example: /allout tf all  or  /allout tf 5s 15s 1m 5m")
                            times.add(int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]])
                        if not 1 <= len(times) <= 10 or not all(1 <= tf <= 86400 for tf in times):
                            raise ValueError("Choose 1–10 timeframes between 1s and 1d, or /allout tf all.")
                        patch = {"timeframes": sorted(times), "timeframes_custom": True}
                elif cmd == "symbols" and len(args) > 1:
                    symbols = re.split(r"[ ,]+", " ".join(args[1:]).upper().strip())
                    if symbols == ["ALL"]:
                        symbols = []
                    if len(symbols) > 50 or any(not re.fullmatch(r"[A-Z0-9._:/-]{1,28}", sy) for sy in symbols):
                        raise ValueError("Enter up to 50 broker symbols, or /allout symbols all.")
                    patch = {"symbols": list(dict.fromkeys(symbols))}
                elif cmd in {"execaccount", "execpaper"} or (cmd == "exec" and len(args) == 2 and args[1].lower() in {"account", "paper"}):
                    target = cmd[4:] if cmd.startswith("exec") and len(cmd) > 4 else args[1].lower()
                    patch = {"exec": target}
                    notice = ("AllOut will fire real orders on the active account." if target == "account"
                              else "AllOut will only simulate: no orders are sent.")
                elif cmd in {"minpf", "min_pf", "pf"} and len(args) == 2:
                    val = float(args[1])
                    if not (0 <= val <= 10):
                        raise ValueError("Min PF must be between 0 and 10 (0 = keep all).")
                    patch = {"min_pf": val}
                    notice = ("Keeping every setup." if val <= 0
                              else f"Only firing setups with Mega Backtest PF >= {val:g}.")
                elif cmd == "rr" and len(args) == 2 and 1 <= float(args[1]) <= 10:
                    patch = {"min_rr": float(args[1])}
                elif cmd == "style" and len(args) == 2 and args[1].lower() in {"rapid", "classic", "all"}:
                    patch = {"style": args[1].lower(), "setups": []}
                    notice = ("Rapid: always-in stop-and-reverse first, then the fast setups." if args[1].lower() == "rapid"
                              else "Every setup, all timeframes." )
                elif cmd == "slots" and len(args) == 2:
                    slots = int(args[1])
                    if not 1 <= slots <= 20:
                        raise ValueError("Slots must be between 1 and 20.")
                    patch = {"slots": slots}
                    notice = ("One trade at a time." if slots == 1
                              else f"Up to {slots} markets held at once - each one risks its own share.")
                elif cmd in {"trail", "trailing", "trailon", "trailoff"} and (
                        (len(args) == 2 and args[1].lower() in {"on", "off"})
                        or (len(args) == 1 and cmd in {"trailon", "trailoff"})):
                    enabled = cmd in {"trailon"} or (len(args) == 2 and args[1].lower() == "on")
                    patch = {"trail": enabled}
                    notice = ("Trailing stop on: the stop rides behind price and ratchets." if enabled
                              else "Trailing stop off: the stop stays where it was placed at entry.")
                elif cmd == "levels" and len(args) == 2 and args[1].lower() in {"on", "off"}:
                    brain.update_settings(uid, {"auto_levels": args[1].lower() == "on"})
                    notice = "Options feed setting saved."
                else:
                    raise ValueError("Use the buttons below or the listed commands.")
            if patch:
                brain.update_settings(uid, {"allout": patch})
                notice = notice or "Saved. Use /run to start."
        except ValueError as exc:
            notice = str(exc)
        settings = brain.settings(uid)
        opts = settings["allout"]
        config = self._store.get_user_config(uid)
        symbols = _allout_symbols_text(opts.get("symbols"), config.broker if config else "")
        tfs_text = _allout_tfs_text(opts.get("timeframes") or DEFAULT_ALLOUT_TIMEFRAMES)
        exits_text = (_allout_exit_text(config, opts) if config
                      else "setup structural stop · no fixed TP · trail 0.8R after +1R")
        plan = resolve_execution(config, opts) if config else None
        if plan is None:
            target = "⚠️ No broker linked yet: /setcreds, then /accounts."
        elif not plan.real:
            why = "Crypto Paper broker" if plan.broker == "crypto_paper" else "simulate-only is selected"
            target = f"📝 <b>Simulation only</b> ({why}): no orders are sent."
        elif not plan.account_id:
            target = ("⚠️ <b>No account selected.</b> AllOut will fire on the account you choose "
                      "(demo or live) — tap 📂 below.")
        else:
            target = f"🎯 <b>Selected account</b> · real orders on <code>{_esc(plan.account_label)}</code>"
        text = (f"<b>⚡ AllOut</b> · {'Armed' if opts.get('on') else 'Off'}\n"
                f"🎯 Fires on: {target}\n"
                f"Scope: {_esc(opts.get('scope'))} | Style: {_esc(opts.get('style', 'all'))} | R:R ≥ {opts['min_rr']:g} after costs\n"
                f"Min PF: {float(opts.get('min_pf', 0.0) or 0.0):g} (0 = keep all setups)\n"
                f"Trailing stop: {'on (rides behind price)' if opts.get('trail', True) else 'off (fixed at entry)'}"
                f" | Slots: {opts.get('slots', DEFAULT_ALLOUT_SLOTS)}\n"
                f"Timeframes: {_esc(tfs_text)}\nSymbols: {_esc(symbols)}\n"
                f"Exits: {_esc(exits_text)}\n"
                f"Setups: {_esc(', '.join(opts.get('setups') or []) or 'every setup (style ' + str(opts.get('style', 'all')) + ')')}\n"
                f"Free options feed: {'on' if settings.get('auto_levels') else 'off'}\n\n"
                "It fires on whichever account is active: pick a demo or live account under 📂 and AllOut follows. "
                "Rapid style keeps you in the market: the stop sits under a long and over a short, and every hit "
                "flips the position (buy with the sell stop under it, sell with the buy stop over it) - no take-profit. "
                "Each market risks its own share; slots limit how many markets can be open at once. "
                "Your quantity, risk % and daily-loss limit always apply.\n\n"
                "/allout setups list|all|<name>... · /allout tf all | 5s 15s 1m · /allout symbols all · /allout rr 1.5 · /allout minpf 1 · /allout style all|rapid|classic\n"
                "/allout trail on|off · /allout slots 3 · "
                "/allout exec account|paper · /allout levels on · /fees · /brain · /run · /stop")
        if notice:
            text += "\n\n" + _esc(notice)
        exec_now = str(opts.get("exec", "account"))
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎯 Best-setup survey (same as You pick)", callback_data="youpick:start")],
            [InlineKeyboardButton("✅ All strategies · all timeframes · all markets (manual)", callback_data="allout:everything")],
            [InlineKeyboardButton("All strategies", callback_data="allout:strategies"),
             InlineKeyboardButton("All timeframes", callback_data="allout:alltf")],
            [InlineKeyboardButton("All markets", callback_data="allout:markets")],
            [InlineKeyboardButton("🎯 1 setup · 1 market (current)", callback_data="allout:market")],
            [InlineKeyboardButton(("✅ " if opts.get("trail", True) else "") + "Trailing stop",
                                  callback_data="allout:trailon"),
             InlineKeyboardButton(("✅ " if not opts.get("trail", True) else "") + "Fixed stop",
                                  callback_data="allout:trailoff")],
            [InlineKeyboardButton(("✅ " if exec_now == "account" else "") + "Fire on active account", callback_data="allout:execaccount"),
             InlineKeyboardButton(("✅ " if exec_now == "paper" else "") + "Simulate only", callback_data="allout:execpaper")],
            [InlineKeyboardButton("📂 Choose account (demo / live)", callback_data="menu:accounts")],
            [InlineKeyboardButton("▶️ Run", callback_data="menu:run"),
             InlineKeyboardButton("⏹ Stop", callback_data="menu:stop")],
            [InlineKeyboardButton("Off", callback_data="allout:off"),
             InlineKeyboardButton("Dashboard", callback_data="menu:dashboard")],
        ])
        await self._send_menu_message(update, text, reply_markup=keyboard, parse_mode=HTML)

    async def _brain_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        args = [a.lower() for a in (context.args or [])]
        if len(args) == 1 and args[0] in {"on", "off"}:
            brain.update_settings(uid, {"adapt": args[0] == "on"})
        config = self._store.get_user_config(uid)
        real = bool(config and resolve_execution(config, brain.settings(uid)["allout"]).real)
        grouped = await asyncio.to_thread(brain._grouped, uid, paper_scan="real" if real else True)
        adapt = brain.settings(uid).get("adapt", True)
        ranked = sorted(grouped["arm"].items(), key=lambda item: item[1]["exp_r"] * item[1]["n"] / (item[1]["n"] + 20), reverse=True)
        lines = [f"<b>🧠 AllOut learning</b> · {'on' if adapt else 'off'}",
                 f"Closed {'account (demo + live)' if real else 'simulated'} trades: {grouped['rows']}",
                 "Net R after estimated trading costs (n = trades):"]
        for (mode, symbol, tf), stat in ranked[:8]:
            lines.append(f"{_esc(symbol)} · {_esc(_strategy_mode_name(mode))} · {tf}s: {stat['exp_r']:+.2f}R (n={stat['n']})")
        if not ranked:
            lines.append("Waiting for closed trades; no performance claimed.")
        tz = self._user_tz(uid)
        session_rows = sorted(grouped["sess_sym"].items(), key=lambda item: item[1]["n"], reverse=True)
        for (symbol, block), stat in session_rows[:5]:
            lines.append(f"{_esc(symbol)} {_session_window(block, tz)}: {stat['exp_r']:+.2f}R (n={stat['n']})")
        lines.append("/brain on or /brain off")
        await self._send_menu_message(update, "\n".join(lines), parse_mode=HTML)

    async def _setvalue_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/setvalue SYMBOL USD  - dollars per 1.0 price move per 1 lot (fixes wrong risk sizing)."""
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        args = [a.strip() for a in (context.args or [])]
        vals = dict(brain.settings(uid).get("point_values") or {})
        hint = ("Usage: /setvalue NAS100 1  |  /setvalue reset NAS100\n"
                "How to get the number: take any open or closed trade in your broker app and divide its "
                "stop-loss P&L by (lots x stop distance in price). Example: -$2.15 / (0.25 lots x 8.58) = 1.")
        try:
            if len(args) == 2 and args[0].lower() == "reset":
                vals.pop(args[1].upper(), None)
                brain.update_settings(uid, {"point_values": vals})
            elif len(args) == 2:
                v = float(args[1].lstrip("$"))
                if not math.isfinite(v) or v <= 0:
                    raise ValueError()
                vals[args[0].upper()] = v
                brain.update_settings(uid, {"point_values": vals})
            elif args:
                raise ValueError()
        except ValueError:
            await self._send_menu_message(update, _esc(hint), parse_mode=HTML)
            return
        shown = ", ".join(f"{k} = {v:g}" for k, v in sorted(vals.items())) or "none (auto from broker)"
        await self._send_menu_message(update, _esc(f"Point values (USD per 1.0 move per lot): {shown}\nApplies to the next entry.\n{hint}"), parse_mode=HTML)

    async def _today_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        text = await self._selected_trade_locker_report(uid)
        if text is None:
            text = await asyncio.to_thread(brain.today_summary, uid)
        await self._send_menu_message(update, _esc(text), parse_mode=HTML)

    async def _send_pnl(self, update: Update, uid: int, period: str) -> None:
        config = self._store.get_user_config(uid)
        if config is not None and normalize_broker_name(config.broker) == 'tradelocker':
            try:
                text = await asyncio.to_thread(trade_locker_pnl_report, config, period)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).exception("TradeLocker P&L report failed")
                text = (f"Broker P&L unavailable ({report_error_hint(exc)}). "
                        "Check the account, demo/live environment and connection.")
            await self._send_menu_message(update, _esc(text), parse_mode=HTML)
            return
        if period == 'today':
            brain = Brain.for_store(self._store)
            text = await asyncio.to_thread(brain.today_summary, uid)
            await self._send_menu_message(update, _esc(text), parse_mode=HTML)
            return
        await self._send_menu_message(
            update,
            "Weekly, monthly and all-time broker P&L need a TradeLocker account. Use /today for the bot estimate.",
        )

    async def _pnl_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        raw = context.args[0] if context.args else 'today'
        period = normalize_pnl_period(raw)
        if period is None:
            await self._send_menu_message(
                update, "Usage: /pnl today|week|month|all\nAlso: /week  ·  /month  ·  /all")
            return
        await self._send_pnl(update, update.effective_user.id, period)

    async def _pnl_week_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_pnl(update, update.effective_user.id, 'week')

    async def _pnl_month_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_pnl(update, update.effective_user.id, 'month')

    async def _pnl_all_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_pnl(update, update.effective_user.id, 'all')

    async def _plan_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        args = [a.lower() for a in (context.args or [])]
        note = ""
        if args in (["on"], ["off"]):
            await self._manager.apply_settings_change(uid, lambda: brain.set_daily(uid, args[0] == "on"))
        elif args == ["run"]:
            await self._manager.apply_settings_change(uid, lambda: brain.daily_review(uid, True))
        elif args == ["revert"]:
            result, restart_error = await self._manager.apply_settings_change(uid, lambda: brain.daily_revert(uid))
            note = str(result or "") + "\n"
            if restart_error:
                note += f"Trading did not start again: {restart_error}\n"
        elif args == ["reset"]:
            await self._manager.apply_settings_change(uid, lambda: brain.daily_reset(uid))
            note = "Daily plan cleared.\n"
        await self._send_menu_message(update, _esc(note + brain.daily_report(uid)), parse_mode=HTML)

    # ----- You pick: survey -> best settings -> daily auto-update -----------
    def _youpick_detected_balance(self, uid: int) -> float | None:
        try:
            snap = self._manager.status(uid)
            for attr in ("equity", "account_balance"):
                val = getattr(snap, attr, None)
                if val and float(val) > 0:
                    return float(val)
        except Exception:  # noqa: BLE001
            pass
        try:
            config = self._store.get_user_config(uid)
            creds = getattr(config, "credentials", None) or {}
            if isinstance(creds, dict):
                for key in ("starting_balance", "balance"):
                    val = creds.get(key)
                    if val and float(val) > 0:
                        return float(val)
        except Exception:  # noqa: BLE001
            pass
        return None

    @staticmethod
    def _youpick_question_text(field: str, answers: dict) -> str:
        q = youpick.question(field)
        step = youpick.FIELDS.index(field) + 1
        lines = [f"⚡ AllOut — setup survey ({step}/{len(youpick.FIELDS)})",
                 "You pick and AllOut use the same survey. I pick the setups, timeframes, markets and risk.",
                 "", q["text"]]
        if q.get("hint"):
            lines.append(q["hint"])
        if answers:
            lines += ["", "Saved: " + youpick.answers_line(answers)]
        return "\n".join(lines)

    @staticmethod
    def _youpick_question_markup(field: str, detected: float | None = None) -> InlineKeyboardMarkup:
        q = youpick.question(field)
        rows: list[list[InlineKeyboardButton]] = []
        if field == "balance" and detected and detected > 0:
            rows.append([InlineKeyboardButton(f"Use my balance (${detected:,.2f})",
                                              callback_data=f"youpick:ans:balance:{detected:.2f}")])
        for value, label in q["choices"]:
            rows.append([InlineKeyboardButton(label, callback_data=f"youpick:ans:{field}:{value}")])
        if field != "style":
            rows.append([InlineKeyboardButton("✏️ Type my own", callback_data=f"youpick:type:{field}")])
        return InlineKeyboardMarkup(rows)

    async def _youpick_ask(self, update: Update, context, uid: int, field: str, answers: dict) -> None:
        detected = None
        if field == "balance":
            state = context.user_data.get("youpick_survey") or {}
            detected = state.get("detected") or self._youpick_detected_balance(uid)
        await self._send_menu_message(update, self._youpick_question_text(field, answers),
                                      reply_markup=self._youpick_question_markup(field, detected))

    async def _youpick_start_survey(self, update, context, uid: int) -> None:
        detected = self._youpick_detected_balance(uid)
        context.user_data["youpick_survey"] = {"answers": {}, "step": "", "ts": time.time(), "detected": detected}
        # Warm the daily news check while the user answers, so the final plan
        # does not wait for the network.
        self._start_world_risk_prefetch()
        await self._youpick_ask(update, context, uid, youpick.FIELDS[0], {})

    def _start_world_risk_prefetch(self) -> None:
        event = getattr(self, "_world_prefetch_event", None)
        if event is not None and not event.is_set():
            return
        event = threading.Event()
        self._world_prefetch_event = event
        self._world_prefetch_value = None

        def _worker() -> None:
            try:
                self._world_prefetch_value = youpick.world_risk()
            except Exception:  # noqa: BLE001
                self._world_prefetch_value = None
            finally:
                event.set()

        threading.Thread(target=_worker, name="youpick-world", daemon=True).start()

    async def _world_risk_ready(self) -> dict[str, Any]:
        event = getattr(self, "_world_prefetch_event", None)
        self._world_prefetch_event = None
        if event is not None:
            await asyncio.to_thread(event.wait, 12.0)
            value = getattr(self, "_world_prefetch_value", None)
            if isinstance(value, dict):
                return dict(value)
        return await asyncio.to_thread(youpick.world_risk)

    async def _youpick_continue(self, update, context, uid: int, answers: dict) -> None:
        nxt = youpick.next_field(answers)
        if nxt:
            state = context.user_data.get("youpick_survey")
            if isinstance(state, dict):
                state["ts"] = time.time()
            await self._youpick_ask(update, context, uid, nxt, answers)
            return
        await self._youpick_finish(update, context, uid, dict(answers))

    async def _youpick_finish(self, update, context, uid: int, answers: dict) -> None:
        context.user_data.pop("youpick_survey", None)
        brain = Brain.for_store(self._store)
        world = await self._world_risk_ready()

        def _apply():
            config = self._store.get_user_config(uid) or self._get_or_create_config(uid)
            return youpick.run_profile_update(self._store, brain, uid, answers, config=config, world=world)

        try:
            plan, restart_error = await self._manager.apply_settings_change(uid, _apply)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("You pick apply failed")
            await self._send_menu_message(
                update, f"⚠️ I could not apply the You pick settings: {exc}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Try the survey again", callback_data="youpick:start")]]),
            )
            return
        text = youpick.format_plan(plan)
        if not plan.get("halted"):
            text += "\n\n▶️ Settings saved. Press Run to start trading."
        if restart_error:
            text += f"\n\n⚠️ The bot did not start again: {restart_error}"
        rows = []
        if not plan.get("halted"):
            rows.append([InlineKeyboardButton("▶️ Run", callback_data="menu:run"),
                         InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")])
        else:
            rows.append([InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")])
        rows.append([InlineKeyboardButton("📊 Plan status", callback_data="youpick:show"),
                     InlineKeyboardButton("⏹ Stop auto-updates", callback_data="youpick:off")])
        rows.append([InlineKeyboardButton("🏠 Main menu", callback_data="menu:main")])
        kb = InlineKeyboardMarkup(rows)
        await self._send_menu_message(update, text, reply_markup=kb)

    async def _handle_youpick_text(self, update, context, txt: str) -> bool:
        """Consume a typed survey answer while a You pick question waits for one."""
        user_data = getattr(context, "user_data", None)
        if not isinstance(user_data, dict):
            return False
        state = user_data.get("youpick_survey")
        if not isinstance(state, dict) or not state.get("step"):
            return False
        if txt.startswith("/"):
            return False
        if time.time() - float(state.get("ts") or 0.0) > 900:
            user_data.pop("youpick_survey", None)
            return False
        field = str(state.get("step"))
        if field not in youpick.FIELDS:
            user_data.pop("youpick_survey", None)
            return False
        ans = youpick.parse_answer(field, txt)
        if ans is None:
            await update.message.reply_text("That answer is not valid. " + str(youpick.question(field).get("hint") or ""))
            return True
        state["answers"][field] = ans
        state["step"] = ""
        await self._youpick_continue(update, context, update.effective_user.id, state["answers"])
        return True

    async def _youpick_run_update(self, update, context, uid: int) -> None:
        """Turn auto-updates on and run the best-settings update now (bot off, change, bot on)."""
        brain = Brain.for_store(self._store)
        world = await self._world_risk_ready()

        def _apply():
            yp = dict((brain.settings(uid).get("youpick") or {}))
            yp["on"] = True
            brain.update_settings(uid, {"youpick": yp})
            return youpick.run_daily_update(self._store, brain, uid, world=world)

        try:
            plan, restart_error = await self._manager.apply_settings_change(uid, _apply)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception("You pick update failed")
            await self._send_menu_message(update, f"⚠️ You pick update failed: {exc}")
            return
        extra = ""
        if plan.get("halted"):
            try:
                if self._manager.status(uid).running:
                    await self._manager.stop(uid)
                extra = "\n⏹ I stopped the bot because the loss budget is reached."
            except Exception:  # noqa: BLE001
                pass
        if restart_error:
            extra += f"\n⚠️ The bot did not start again: {restart_error}"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("▶️ Run", callback_data="menu:run"),
             InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")],
            [InlineKeyboardButton("📊 Plan status", callback_data="youpick:show"),
             InlineKeyboardButton("🏠 Main menu", callback_data="menu:main")],
        ])
        await self._send_menu_message(update, youpick.format_plan(plan) + extra, reply_markup=kb)

    async def _youpick_callback(self, update: Update, context, data: str) -> None:
        uid = update.effective_user.id
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""
        if action in ("start", "again"):
            await self._youpick_start_survey(update, context, uid)
            return
        if action == "choose":
            field = rest.strip()
            if field not in youpick.FIELDS:
                field = youpick.FIELDS[0]
            state = context.user_data.get("youpick_survey")
            answers = state.get("answers", {}) if isinstance(state, dict) else {}
            await self._youpick_ask(update, context, uid, field, answers)
            return
        if action == "type":
            field = rest.strip()
            state = context.user_data.get("youpick_survey")
            if field not in youpick.FIELDS or not isinstance(state, dict):
                await self._youpick_start_survey(update, context, uid)
                return
            state["step"] = field
            state["ts"] = time.time()
            q = youpick.question(field)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to choices", callback_data=f"youpick:choose:{field}")]])
            await self._send_menu_message(update, f"✏️ {q['text']}\n{q.get('hint') or ''}", reply_markup=kb)
            return
        if action == "ans":
            field, _, value = rest.partition(":")
            state = context.user_data.get("youpick_survey")
            if not isinstance(state, dict) or field not in youpick.FIELDS:
                await self._youpick_start_survey(update, context, uid)
                return
            ans = youpick.parse_answer(field, value)
            if ans is None:
                await self._youpick_ask(update, context, uid, field, state.get("answers", {}))
                return
            state["answers"][field] = ans
            state["step"] = ""
            await self._youpick_continue(update, context, uid, state["answers"])
            return
        if action == "off":
            brain = Brain.for_store(self._store)
            await self._manager.apply_settings_change(uid, lambda: youpick.set_auto(brain, uid, False))
            text = await asyncio.to_thread(youpick.status_text, brain, uid)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("▶️ Turn auto-updates on", callback_data="youpick:on")],
                [InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")],
            ])
            await self._send_menu_message(update, text, reply_markup=kb)
            return
        if action in ("on", "now"):
            brain = Brain.for_store(self._store)
            yp = brain.settings(uid).get("youpick") or {}
            if not yp.get("profile"):
                await self._youpick_start_survey(update, context, uid)
                return
            await self._youpick_run_update(update, context, uid)
            return
        if action == "show":
            brain = Brain.for_store(self._store)
            text = await asyncio.to_thread(youpick.status_text, brain, uid)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")],
                [InlineKeyboardButton("🏠 Main menu", callback_data="menu:main")],
            ])
            await self._send_menu_message(update, text, reply_markup=kb)
            return
        await self._youpick_start_survey(update, context, uid)

    async def _youpick_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Usage: /youpick (survey) | show | now | off."""
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        args = [a.lower() for a in (context.args or [])]
        arg = args[0] if args else ""
        if arg in ("off", "stop"):
            await self._manager.apply_settings_change(uid, lambda: youpick.set_auto(brain, uid, False))
            text = await asyncio.to_thread(youpick.status_text, brain, uid)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("▶️ Turn auto-updates on", callback_data="youpick:on"),
                 InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")],
            ])
            await self._send_menu_message(update, text, reply_markup=kb)
            return
        if arg in ("show", "status"):
            text = await asyncio.to_thread(youpick.status_text, brain, uid)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Survey again", callback_data="youpick:start")]])
            await self._send_menu_message(update, text, reply_markup=kb)
            return
        if arg in ("on", "now", "run", "update"):
            yp = brain.settings(uid).get("youpick") or {}
            if not yp.get("profile"):
                await self._youpick_start_survey(update, context, uid)
                return
            await self._youpick_run_update(update, context, uid)
            return
        await self._youpick_start_survey(update, context, uid)

    async def _setfees_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        args = list(context.args or [])
        hints = "Usage: /setfees pct <round-trip %> | usd <commission per contract per side> | lot <fee per lot> | slip <ticks per side> | gate <target/cost multiple> | reset"
        if not args:
            current = brain.settings(uid)
            await self._send_menu_message(update, f"{hints}\nOverrides: {current['fees'] or 'defaults'} · gate: {current['fee_gate_x']:g}×")
            return
        names = {"pct": "pct_round_trip", "usd": "usd_per_contract_side", "lot": "usd_per_lot", "slip": "slip_ticks_side"}
        try:
            if args == ["reset"]:
                brain.update_settings(uid, {"fees": {}, "fee_gate_x": 3.0})
            elif len(args) == 2 and args[0] in {*names, "gate"}:
                value = float(args[1])
                if not math.isfinite(value) or value < 0:
                    raise ValueError()
                if args[0] == "gate":
                    brain.update_settings(uid, {"fee_gate_x": value})
                else:
                    fees = brain.settings(uid)["fees"]
                    brain.update_settings(uid, {"fees": {**fees, names[args[0]]: value}})
            else:
                raise ValueError()
        except ValueError:
            await self._send_menu_message(update, hints)
            return
        await self._send_menu_message(update, "Fee estimates saved for new entries.")

    async def _fees_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Always answers, in plain text, using only local arithmetic.

        The old version threw before replying whenever a saved override or the
        fee-gate value was malformed (or the settings row could not be read),
        and Telegram shows nothing at all when a handler raises. Every part of
        this command is now individually guarded, and the reply is built first
        and sent last.
        """
        uid = update.effective_user.id
        lines: list[str] = []
        try:
            brain = Brain.for_store(self._store)
            current = brain.settings(uid)
        except Exception as exc:  # noqa: BLE001 - the command must never go silent
            await self._send_menu_message(
                update,
                "Fee screen could not read your saved settings "
                f"({type(exc).__name__}). Defaults still apply:\n"
                "Crypto ~0.12% · FX ~0.012% · Indices ~0.025% · Metals ~0.02% · Energy ~0.05% round trip\n"
                "Micro futures $0.75 / contract / side · Standard $2.25 · Slippage 0.5 ticks per side\n"
                "/setfees reset clears a broken override.",
            )
            return
        try:
            fees = current.get("fees") or {}
            if not isinstance(fees, dict):
                fees = {}
        except Exception:  # noqa: BLE001
            fees = {}
        try:
            gate = float(current.get("fee_gate_x", 1.5))
            if not math.isfinite(gate) or gate < 0:
                gate = 1.5
        except (TypeError, ValueError):
            gate = 1.5

        lines.append("💵 Trading costs")
        lines.append(f"Fee gate: trade must clear {gate:g}× the round-trip cost (0 = off)")
        if fees:
            lines.append("Custom overrides:")
            for key, label, unit in (
                ("pct_round_trip", "Round-trip", "%" ),
                ("usd_per_contract_side", "Commission / contract / side", " USD"),
                ("usd_per_lot", "Fee per lot", " USD"),
                ("slip_ticks_side", "Slippage per side", " ticks"),
            ):
                if key not in fees:
                    continue
                try:
                    lines.append(f"  • {label}: {float(fees[key]):g}{unit}")
                except (TypeError, ValueError):
                    lines.append(f"  • {label}: <invalid save: {fees[key]!r}> — /setfees reset")
        else:
            lines.append("Custom overrides: none (defaults below)")
        # Show the real numbers for the symbol that is actually being traded.
        symbol = None
        try:
            config = self._store.get_user_config(uid)
            if config:
                symbol = config.strategy.symbol
        except Exception:  # noqa: BLE001
            symbol = None
        if symbol:
            try:
                price = self._last_known_price(uid) or 0.0
                basis = price if price > 0 else 1.0
                cost_p = round_trip_cost_price(symbol, basis, fees)
                ticks = cost_in_ticks(symbol, basis, fees)
                need = required_move_price(symbol, basis, gate, fees)
                tick_size, tick_value = _symbol_meta(symbol)
                per_point = (tick_value / tick_size) if tick_size > 0 else 1.0
                money = cost_p * per_point
                lines.append("")
                lines.append(f"Your symbol {symbol}" + ("" if price > 0 else " (no quote yet — per 1.0 price)"))
                lines.append(f"  • Round trip ≈ {cost_p:.4g} price ({ticks:.1f} ticks ≈ ${money:.2f} per contract)")
                lines.append(f"  • Minimum move to clear the gate ≈ {need:.4g} price ({need / tick_size:.1f} ticks)"
                             if tick_size > 0 else f"  • Minimum move to clear the gate ≈ {need:.4g} price")
            except Exception as exc:  # noqa: BLE001
                lines.append("")
                lines.append(f"Your symbol {symbol}: cost preview unavailable ({type(exc).__name__}).")
        lines.append("")
        lines.append("/setfees pct 0.12 · /setfees usd 0.75 · /setfees slip 0.5 · /setfees gate 1.5 · /setfees reset")
        await self._send_menu_message(update, "\n".join(lines))

    def _user_tz(self, user_id: int) -> tzinfo:
        try:
            zone = Brain.for_store(self._store)._settings_cached(user_id).get("timezone", "")
        except Exception:  # noqa: BLE001
            zone = ""
        try:
            return resolve_tz(zone)
        except ValueError:
            return _host_tz()

    def _day_boundary_text(self, user_id: int) -> str:
        """When the broker trading day rolls over (3pm MST), in their clock."""
        try:
            return reset_label(self._user_tz(user_id))
        except Exception:  # noqa: BLE001
            return RESET_TEXT

    async def _timezone_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        brain = Brain.for_store(self._store)
        arg = " ".join(context.args or []).strip()
        if arg:
            try:
                zone = resolve_tz(arg)
            except ValueError as exc:
                await self._send_menu_message(update, str(exc))
                return
            auto = arg.lower() in {"auto", "local", "system"}
            brain.update_settings(uid, {"timezone": "" if auto else arg})
            head = f"Timezone set to {tz_label(zone)}" + (" (this machine)." if auto else ".")
        else:
            zone = self._user_tz(uid)
            head = f"Timezone: {tz_label(zone)}."
        await self._send_menu_message(
            update,
            (head + "\n"
             f"Right now: {datetime.now(zone).strftime('%a %d %b %H:%M:%S')}\n"
             f"Trading day rolls over at {self._day_boundary_text(uid)}\n\n"
             "Change it: /timezone America/Phoenix · /timezone -7 · /timezone auto "
             "(auto follows the machine the bot runs on)."),
        )

    def _last_known_price(self, user_id: int) -> float | None:
        try:
            snapshot = self._manager.status(user_id)
            price = getattr(snapshot, "last_price", None)
            return float(price) if price else None
        except Exception:  # noqa: BLE001
            return None

    async def _setmode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if len(context.args) != 1:
            await update.message.reply_text(
                "Usage: /setmode <ema|supertrend|ema_rsi|ema_retest|breakout>"
            )
            return
        if context.args[0].lower() == "allout":
            await self._allout_apply(update, ["all"])
            return
        try:
            mode = _normalize_strategy_mode(context.args[0])
        except ValueError as exc:
            await update.message.reply_text(str(exc))
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        config.strategy.strategy_mode = mode
        self._store.save_user_config(user_id, config)
        await update.message.reply_text(
            "Strategy mode updated:\n"
            f"{self._strategy_brief(config.strategy)}"
            f"{self._trader_lead_note(config.strategy.strategy_mode)}"
            f"{self._levels_warning(config.strategy)}"
            f"{self._disarm_allout(user_id)}",
            reply_markup=self._strategy_menu_markup(),
        )

    async def _setlevels(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/setlevels call=5400 put=5200 flip=5300 ivhi=5450 ivlo=5180 [tol=0.05 profile=300 delta=20]"""
        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        strategy = config.strategy
        level_fields = ("gex_call_wall", "gex_put_wall", "gex_flip", "iv_upper", "iv_lower", "htf_zone")
        problems: list[str] = []

        if context.args and context.args[0].lower() in {"clear", "reset", "off"}:
            for field_name in level_fields:
                setattr(strategy, field_name, 0.0)
            self._store.save_user_config(user_id, config)
        elif context.args:
            for token in context.args:
                if "=" not in token:
                    problems.append(f"'{token}' is not key=value")
                    continue
                key_raw, value_raw = token.split("=", 1)
                field_name = LEVEL_KEY_ALIASES.get(key_raw.strip().lower())
                if field_name is None:
                    problems.append(f"unknown key '{key_raw}'")
                    continue
                value_text = value_raw.strip().lower()
                try:
                    value = 0.0 if value_text in {"off", "clear", "none", ""} else float(value_text.replace(",", ""))
                except ValueError:
                    problems.append(f"'{value_raw}' is not a number")
                    continue
                if value < 0:
                    problems.append(f"{key_raw} must be positive")
                    continue
                if field_name in {"profile_lookback", "delta_lookback"}:
                    value = float(max(8, min(600, int(value))))
                    setattr(strategy, field_name, int(value))
                elif field_name == "level_tolerance_pct":
                    setattr(strategy, field_name, max(0.005, min(1.0, value)))
                else:
                    setattr(strategy, field_name, value)
            if (
                strategy.gex_call_wall > 0
                and strategy.gex_put_wall > 0
                and strategy.gex_call_wall <= strategy.gex_put_wall
            ):
                problems.append("call wall should be ABOVE the put wall")
            if strategy.iv_upper > 0 and strategy.iv_lower > 0 and strategy.iv_upper <= strategy.iv_lower:
                problems.append("IV upper should be ABOVE IV lower")
            self._store.save_user_config(user_id, config)

        text = self._levels_text(strategy)
        if problems:
            text += "\n\n⚠️ <b>Check:</b> " + _esc("; ".join(problems))
        await self._send_menu_message(
            update,
            text,
            reply_markup=self._levels_menu_markup(),
            parse_mode=HTML,
        )

    async def _setstrategy(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = context.args
        if len(args) < 1:
            await update.message.reply_text(
                "Usage: /setstrategy <symbol> [qty] [emaFastPeriod] [emaSlowPeriod] [smaPeriod] [atrPeriod] [atrMultiplier] [wilderAtr true|false] [timeframeSeconds 1-30] [minRiskPct 1-5] [maxRiskPct 1-5]"
            )
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        strategy = config.strategy
        symbol = args[0].upper()
        cursor = 1
        try:
            qty = float(args[cursor]) if len(args) > cursor else strategy.quantity
            cursor += 1
            ema_fast_period = int(args[cursor]) if len(args) > cursor else strategy.ema_fast_period
            cursor += 1
            ema_slow_period = int(args[cursor]) if len(args) > cursor else strategy.ema_slow_period
            cursor += 1
            sma_period = int(args[cursor]) if len(args) > cursor else strategy.sma_period
            cursor += 1
            atr_period = int(args[cursor]) if len(args) > cursor else strategy.supertrend_atr_period
            cursor += 1
            atr_multiplier = float(args[cursor]) if len(args) > cursor else strategy.supertrend_multiplier
            cursor += 1
            use_wilder = _parse_bool(args[cursor]) if len(args) > cursor else strategy.supertrend_use_wilder
            cursor += 1
            timeframe_seconds = int(args[cursor]) if len(args) > cursor else strategy.timeframe_seconds
            cursor += 1
            min_risk_pct = float(args[cursor]) if len(args) > cursor else strategy.min_risk_percent
            cursor += 1
            max_risk_pct = float(args[cursor]) if len(args) > cursor else strategy.max_risk_percent
        except ValueError as exc:
            await update.message.reply_text(f"Invalid strategy values: {exc}")
            return
        if ema_fast_period < 2 or ema_slow_period < 2:
            await update.message.reply_text("EMA periods must be >= 2.")
            return
        if ema_fast_period >= ema_slow_period:
            await update.message.reply_text("emaFastPeriod must be smaller than emaSlowPeriod.")
            return
        strategy.symbol = symbol
        strategy.quantity = max(0.01, qty)
        strategy.ema_fast_period = ema_fast_period
        strategy.ema_slow_period = ema_slow_period
        strategy.sma_period = max(2, sma_period)
        strategy.supertrend_atr_period = max(2, atr_period)
        strategy.supertrend_multiplier = max(0.1, atr_multiplier)
        strategy.supertrend_use_wilder = use_wilder
        strategy.timeframe_seconds = self._clamp_timeframe(timeframe_seconds)
        self._apply_risk_bounds(strategy, min_risk_pct, max_risk_pct)
        self._store.save_user_config(user_id, config)

        await update.message.reply_text(
            "Strategy updated:\n"
            f"{self._strategy_brief(strategy)}",
            reply_markup=self._strategy_menu_markup(),
        )

    async def _risk(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/risk [auto | usd N | pct N | daily usd N|pct N|auto|off | trades N | cooldown S]"""
        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        st = config.strategy
        args = [a.lower().lstrip("$") for a in context.args]
        if len(args) == 1:
            try:
                float(args[0])
                args = ["usd", args[0]]       # "/risk 25" means $25 per trade
            except ValueError:
                pass

        def parse(a: list[str]) -> tuple[str, float]:
            if a and a[0] in ("auto", "smart"):
                return "auto", 0.0
            if a and a[0] in ("off", "none", "legacy"):
                return "legacy", 0.0
            if len(a) >= 2 and a[0] in ("usd", "pct"):
                v = float(a[1].rstrip("%"))
                if v <= 0 or (a[0] == "pct" and v > 100):
                    raise ValueError
                return a[0], v
            raise ValueError

        try:
            if args and args[0] in ("trades", "cooldown"):
                n = int(args[1])
                if n < 0:
                    raise ValueError
                if args[0] == "trades":
                    st.max_trades_per_session = n
                    st.max_trades_per_day = n
                else:
                    st.cooldown_seconds = n
            elif args and args[0] == "daily":
                mode, val = parse(args[1:])
                st.daily_loss_mode, st.daily_loss_value = mode, val
            elif args and args[0] == "target":
                if len(args) >= 2 and args[1] in ("off", "none"):
                    st.daily_target_mode, st.daily_target_value = "off", 0.0
                else:
                    mode, val = parse(args[1:])
                    if mode in ("auto", "legacy"):
                        raise ValueError
                    st.daily_target_mode, st.daily_target_value = mode, val
            elif args:
                mode, val = parse(args)
                if mode == "legacy":
                    raise ValueError
                st.risk_mode, st.risk_value = mode, val
            if args:
                self._store.save_user_config(user_id, config)
        except (ValueError, IndexError):
            await update.message.reply_text(
                "Usage:\n/risk auto\n/risk usd 25  (risk $25 per trade)\n/risk pct 1.5  (1.5% of equity per trade)\n"
                "/risk daily usd 100 | pct 3 | auto | off\n/risk target usd 500 | pct 2 | off  (stop for the day when hit)\n"
                "/risk trades 20  (0 = no limit)\n/risk cooldown 30  (seconds)")
            return

        def desc(mode: str, val: float, auto: str) -> str:
            return {"usd": f"${val:,.2f}", "pct": f"{val:g}% of equity", "auto": auto}.get(mode, "legacy/off")
        target_desc = (desc(st.daily_target_mode, st.daily_target_value, 'off')
                       if getattr(st, 'daily_target_mode', 'off') in ('usd', 'pct') else 'off')
        await update.message.reply_text(
            f"Per trade: {desc(st.risk_mode, st.risk_value, 'auto (1% of equity, halves after heavy losses)')}\n"
            f"Daily loss: {desc(st.daily_loss_mode, st.daily_loss_value, 'auto (3% of equity)') if st.daily_loss_mode != 'legacy' else (f'${st.max_daily_loss:,.2f}' if st.max_daily_loss else 'none')}\n"
            f"Daily target: {target_desc}\n"
            f"Max trades: {st.max_trades_per_session or 'no limit'} · Cooldown: {st.cooldown_seconds}s\n"
            "Sizing uses live equity; quantity is capped by free margin.\n"
            "A running AllOut picks this up on its next entry - no restart needed.")

    async def _settargets(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = [str(a).strip().lower() for a in (context.args or [])]
        if len(args) == 1 and args[0] in {"auto", "strategy", "model", "reset"}:
            sl_pts = tp_pts = 0.0
        elif len(args) == 2:
            try:
                sl_pts = float(args[0])
                tp_pts = float(args[1])
            except ValueError:
                await update.message.reply_text(
                    "Target values must be numeric points, e.g. /settargets 10 20"
                )
                return
        else:
            await update.message.reply_text(
                "Usage: /settargets <slPoints> <tpPoints>\n"
                "Example: /settargets 10 20\n"
                "Use 0 to let the strategy choose that level, or /settargets auto for both.\n"
                "Your values override the strategy's own stop/target when above 0."
            )
            return
        if sl_pts < 0 or tp_pts < 0:
            await update.message.reply_text("Stop-loss and take-profit points must be >= 0.")
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        config.strategy.stop_loss_points = sl_pts
        config.strategy.take_profit_points = tp_pts
        self._store.save_user_config(user_id, config)

        sl_txt = f"{sl_pts:.1f}pts" if sl_pts > 0 else "strategy stop"
        tp_txt = f"{tp_pts:.1f}pts" if tp_pts > 0 else "strategy target"
        await update.message.reply_text(
            f"Targets updated: SL={sl_txt} / TP={tp_txt}.\n"
            "These now override the strategy's own levels (0 = strategy chooses)."
        )

    @staticmethod
    def _parse_trail_token(token: str) -> tuple[str, float]:
        """Parse '8', '0.5%', '1.5atr', '1r', 'atr:1.5', 'r:1', 'pct:0.5'."""
        raw = str(token).strip().lower().replace(" ", "")
        if not raw:
            raise ValueError("empty")
        if raw in {"off", "none", "0", "0.0"}:
            return "points", 0.0
        mode = "points"
        number = raw
        for prefix, kind in (("atr:", "atr"), ("r:", "r"), ("risk:", "r"),
                             ("pct:", "percent"), ("%:", "percent"),
                             ("percent:", "percent"), ("pts:", "points"),
                             ("points:", "points")):
            if raw.startswith(prefix):
                mode = kind
                number = raw[len(prefix):]
                break
        else:
            for suffix, kind in (("atr", "atr"), ("risk", "r"), ("r", "r"),
                                 ("%", "percent"), ("pct", "percent"),
                                 ("pts", "points"), ("pt", "points")):
                if raw.endswith(suffix) and len(raw) > len(suffix):
                    mode = kind
                    number = raw[:-len(suffix)]
                    break
        value = float(number)
        if value < 0 or not math.isfinite(value):
            raise ValueError("negative")
        return mode, value

    async def _settrailing(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not 1 <= len(context.args) <= 3:
            await update.message.reply_text(
                "Usage: /settrailing <trail> [activation] [lock-in]\n"
                "Each value can be points (plain number), percent (%), ATR (atr) or R multiple (r).\n"
                "Examples:\n"
                "  /settrailing 0.5%\n"
                "  /settrailing 1.5atr 1r\n"
                "  /settrailing r:0.8 r:1\n"
                "  /settrailing 8 0 1   (legacy points)\n"
                "Use /settrailing 0 or /settrailing off to disable."
            )
            return

        try:
            trail_mode, trail_val = self._parse_trail_token(context.args[0])
            act = self._parse_trail_token(context.args[1]) if len(context.args) > 1 else None
            lock = self._parse_trail_token(context.args[2]) if len(context.args) > 2 else None
        except ValueError:
            await update.message.reply_text(
                "Values must be numbers with optional unit, e.g. /settrailing 1.5atr 1r or /settrailing 0.5%"
            )
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        st = config.strategy
        disabled = trail_val <= 0
        st.trailing_mode = trail_mode
        st.trailing_value = trail_val
        if trail_mode == "points":
            st.trailing_stop_points = trail_val
        else:
            st.trailing_stop_points = 0.0
        if act is not None:
            st.trailing_activation_mode, st.trailing_activation_value = act
            if act[0] == "points":
                st.trailing_activation_points = act[1]
            else:
                st.trailing_activation_points = 0.0
        elif disabled:
            st.trailing_activation_mode, st.trailing_activation_value = "points", 0.0
            st.trailing_activation_points = 0.0
        if lock is not None:
            st.trailing_lock_mode, st.trailing_lock_value = lock
            if lock[0] == "points":
                st.trailing_lock_in_points = lock[1]
            else:
                st.trailing_lock_in_points = 0.0
        elif disabled:
            st.trailing_lock_mode, st.trailing_lock_value = "points", 0.0
            st.trailing_lock_in_points = 0.0
        self._store.save_user_config(user_id, config)

        if disabled:
            await update.message.reply_text("Trailing stop disabled (static SL/TP still active).")
        else:
            await update.message.reply_text(
                f"Trailing set: {self._trailing_brief(st)}.\n"
                "Three entries per leg: trail, activation, lock-in. Works on every mode."
            )

    async def _settrailpreset(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if len(context.args) != 1:
            await update.message.reply_text(
                "Usage: /settrailpreset <cut_fast|balanced|runner|off>"
            )
            return
        preset_key = str(context.args[0]).strip().lower()
        preset = TRAILING_PRESETS.get(preset_key)
        if preset is None:
            await update.message.reply_text(
                "Unknown trailing preset. Use one of: cut_fast, balanced, runner, off."
            )
            return

        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        self._apply_trailing_preset(config.strategy, preset)
        self._store.save_user_config(user_id, config)
        await update.message.reply_text(
            f"Trailing preset applied: {TRAILING_PRESET_NAMES.get(preset_key, preset_key)}\n"
            f"{self._strategy_brief(config.strategy)}",
            reply_markup=self._strategy_menu_markup(),
        )

    _STARTED_TEXT = {
        "paper_started": "🟢 <b>AllOut STARTED</b> · 📝 simulation, no orders",
        "demo_started": "🟢 <b>AllOut STARTED</b> · real orders on your selected account",
        "live_started": "🟢 <b>AllOut STARTED</b> · real orders on your selected account",
        "started": "🟢 <b>Auto trading STARTED</b>",
    }

    async def _do_run(self, update: Update, user_id: int, *, confirm_live: bool = False) -> None:
        if self._needs_onboarding(user_id):
            await self._show_onboarding(update)
            return
        try:
            state = await self._manager.start(user_id)
        except Exception as exc:  # noqa: BLE001
            await self._send_menu_message(update, f"Could not start bot: {exc}", reply_markup=self._main_menu_markup())
            return
        if state == "already_running":
            await self._send_menu_message(update, "🟡 <b>Bot is already running.</b>",
                                          reply_markup=self._dashboard_markup(), parse_mode=HTML)
            return
        text = self._STARTED_TEXT.get(state, self._STARTED_TEXT["started"])
        await self._send_menu_message(update, f"{text}\nWatch it live: /dashboard",
                                      reply_markup=self._dashboard_markup(), parse_mode=HTML)

    async def _stop_reply(self, update: Update, user_id: int, state: str) -> None:
        if state == "not_running":
            await self._send_menu_message(update, "⚪ <b>Bot was not running.</b>",
                                          reply_markup=self._main_menu_markup(), parse_mode=HTML)
            return
        text = "🔴 <b>Auto trading STOPPED</b>"
        if state == "stopped_open":
            detail = self._manager.status(user_id).last_error
            text = ("🔴 <b>AllOut STOPPED</b>\n⚠️ <b>A position may still be OPEN on your account.</b> "
                    "Check it and close it manually.\n" + (f"<code>{_esc(detail)}</code>" if detail else ""))
        try:
            cfg = self._store.get_user_config(user_id)
            if cfg and cfg.copy_accounts:
                text += ("\n🔁 Copy trading: open copies stay on your other accounts until the exit is copied. "
                         "Check them in /copy.")
        except Exception:  # noqa: BLE001 - the stop message must always send
            pass
        await self._send_menu_message(update, text, reply_markup=self._dashboard_markup(), parse_mode=HTML)

    async def _run(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._do_run(update, update.effective_user.id)

    async def _stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        await self._stop_reply(update, user_id, await self._manager.stop(user_id))

    async def _dashboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        dashboard_text = await self._dashboard_text(user_id)
        await self._send_menu_message(
            update,
            dashboard_text,
            reply_markup=self._dashboard_markup(),
            parse_mode=HTML,
        )

    async def _status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        config = self._store.get_user_config(user_id)
        if config is not None and normalize_broker_name(config.broker) == "tradelocker":
            await self._dashboard(update, context)
            return
        snapshot = self._manager.status(user_id)
        await self._send_menu_message(
            update,
            self._status_text(snapshot, tz=self._user_tz(user_id)),
            reply_markup=self._dashboard_markup(),
            parse_mode=HTML,
        )

    @staticmethod
    def _config_text(config: UserConfig, *, detailed: bool,
                     allout: dict[str, Any] | None = None) -> str:
        st = config.strategy
        creds = config.credentials or {}
        allout = allout or {}
        allout_on = bool(allout.get("on"))

        def row(label: str, value: Any) -> str:
            return f"{label}: <code>{_esc(value)}</code>"

        lines = [
            "🧾 <b>CONFIGURATION</b>",
            DIVIDER,
            "🏦 <b>Account</b>",
            row("Broker", config.broker),
            row("Credentials", "saved" if config.credentials else "missing"),
            row("Account ID", config.account_id),
        ]
        if detailed:
            lines.append(row("Account spec", config.account_spec))
        if allout_on:
            scope = str(allout.get("scope", "all"))
            scope_text = {
                "all": "every market, every strategy",
                "markets": "every market, this one strategy",
                "strategies": "this market, every strategy",
                "market": "this market, this strategy",
            }.get(scope, scope)
            tfs = allout.get("timeframes") or []
            picked = allout.get("symbols") or []
            lines += [
                "",
                "⚡ <b>AllOut is ON — this is what trades</b>",
                row("Scope", scope_text),
                row("Setups", ", ".join(allout.get("setups") or []) or f"every setup ({allout.get('style', 'all')})"),
                row("Markets at once", allout.get("slots", DEFAULT_ALLOUT_SLOTS)),
                row("Timeframes", _allout_tfs_text(tfs or DEFAULT_ALLOUT_TIMEFRAMES)),
                row("Symbols", _allout_symbols_text(picked, config.broker)),
                row("Exits", _allout_exit_text(config, allout)),
                row("Size", "balance x risk % / stop, per trade"),
            ]
        lines += [
            "",
            ("🎯 <b>Strategy</b> (used when AllOut is off)" if allout_on else "🎯 <b>Strategy</b>"),
            row("Symbol", st.symbol),
            row("Qty", ("adaptive from balance + stop" if st.flip_fixed_qty <= 0
                        else f"{st.flip_fixed_qty:g} fixed")),
            row("Mode", f"{_strategy_mode_name(st.strategy_mode)}"
                + (f" [{st.strategy_mode}]" if detailed else "")),
            row("EMA fast/slow", f"{st.ema_fast_period}/{st.ema_slow_period}"),
            row("SMA", st.sma_period),
            row("ATR period / mult", f"{st.supertrend_atr_period} / {st.supertrend_multiplier}"),
            row("Timeframe", _allout_tfs_text([st.timeframe_seconds])),
        ]
        if detailed:
            lines.append(row("Wilder ATR", st.supertrend_use_wilder))
            lines.append(row("Base qty / max multiplier",
                             f"{st.quantity:g} / {st.max_position_size_multiplier:g}"))
            lines.append(row("Adaptive trail", "on" if allout.get("trail", True) else "off"))
        lines += [
            "",
            "⚖️ <b>Risk</b>",
        ]
        if detailed:
            lines.append(row("Max position multiplier", st.max_position_size_multiplier))

        def risk_desc(mode: str, val: float, auto: str) -> str:
            return {"usd": f"${val:,.2f}", "pct": f"{val:g}% of equity", "auto": auto}.get(mode, "off")

        daily = (f"${st.max_daily_loss:,.2f}" if st.max_daily_loss else "off") if st.daily_loss_mode == "legacy" \
            else risk_desc(st.daily_loss_mode, st.daily_loss_value, "auto (3% of equity)")
        lines += [
            row("Per trade", risk_desc(st.risk_mode, st.risk_value, "auto (1% of equity)")),
            row("Daily loss stop", daily),
            row("Max trades", st.max_trades_per_session),
            row("Cooldown", f"{st.cooldown_seconds}s"),
            "",
            "🛡 <b>Exits</b>",
            row("Stop loss", f"{st.stop_loss_points:.1f} pts" if st.stop_loss_points > 0 else "structural stop (setup)"),
            row("Take profit", f"{st.take_profit_points:.1f} pts" if st.take_profit_points > 0 else "trail-only (no fixed TP)"),
            row("Trailing stop", TelegramTradingBot._trail_unit_text(st.trailing_mode, st.trailing_value, st.trailing_stop_points)),
            row("Trail activation", TelegramTradingBot._trail_unit_text(st.trailing_activation_mode, st.trailing_activation_value, st.trailing_activation_points)),
            row("Trail lock-in", TelegramTradingBot._trail_unit_text(st.trailing_lock_mode, st.trailing_lock_value, st.trailing_lock_in_points)),
        ]
        if detailed:
            extra: list[str] = []
            if config.broker == "tradovate":
                extra += [
                    row("Environment", creds.get("environment", "n/a")),
                    row("App ID", creds.get("app_id", "n/a")),
                    row("Device ID", creds.get("device_id", "n/a")),
                ]
            elif config.broker == "tradelocker":
                extra += [
                    row("Email", creds.get("email", "n/a")),
                    row("Server", creds.get("server", "n/a")),
                    row("Environment", creds.get("environment", "n/a")),
                    row("Selected environment", creds.get("selected_environment", "n/a")),
                    row("Selected acc num", creds.get("selected_acc_num", "n/a")),
                ]
            elif config.broker == "ninjatrader":
                extra += [
                    row("Account name", creds.get("account_name", "n/a")),
                    row("Incoming dir", creds.get("incoming_dir", "n/a")),
                    row("Account balance", creds.get("account_balance", "not set")),
                    row("Price symbol override", creds.get("price_symbol_override", "n/a")),
                ]
            if extra:
                lines += ["", "🔌 <b>Broker details</b>"] + extra
        return "\n".join(lines)

    async def _showconfig(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        allout = Brain.for_store(self._store).settings(user_id)["allout"]
        await self._send_menu_message(
            update,
            self._config_text(config, detailed=True, allout=allout),
            parse_mode=HTML,
        )

    async def _clearcreds(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        await self._manager.stop(user_id)
        config.credentials = None
        config.account_id = None
        config.account_spec = None
        config.enabled = False
        self._store.save_user_config(user_id, config)
        self._store.delete_stock_creds(user_id)
        await update.message.reply_text(
            "Credentials removed (engine broker + linked Robinhood/Webull) and account selection cleared."
        )

    async def _listsymbols(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show what symbols are actually available on the user's broker.

        Usage: /listsymbols          -> show all crypto-like symbols
               /listsymbols btc      -> show all symbols starting with 'BTC'
               /listsymbols xau eur  -> filter by multiple prefixes
        """
        user_id = update.effective_user.id
        config = self._store.get_user_config(user_id)
        if not config or not config.credentials:
            await update.message.reply_text(
                "No broker credentials saved yet. Run /setcreds first."
            )
            return
        try:
            broker = normalize_broker_name(config.broker)
        except BrokerApiError as exc:
            await update.message.reply_text(str(exc))
            return

        filter_prefixes = [str(a).strip().upper() for a in (context.args or []) if a]
        if not filter_prefixes:
            # Default: show all common crypto + FX + index prefixes
            filter_prefixes = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA",
                               "AVAX", "LINK", "LTC", "MATIC", "DOT",
                               "XAU", "XAG", "USOIL", "UKOIL", "NAS",
                               "US30", "US500", "SPX", "GER", "UK1", "JP"]

        await update.message.reply_text(
            f"Fetching available symbols from {broker}... "
            "(this can take 5-15 seconds)"
        )

        def _fetch() -> list[str]:
            client = create_broker_client(broker, config.credentials or {})
            try:
                # TradeLocker exposes get_all_instruments via the underlying SDK
                inner = getattr(client, "_tl", None)
                if inner is None:
                    return []
                getter = getattr(inner, "get_all_instruments", None)
                if not callable(getter):
                    return []
                payload = getter()
                from bot.brokers import _records_from_any
                records = _records_from_any(payload)
                symbols: set[str] = set()
                for row in records:
                    for field in ("symbol", "name", "instrument",
                                  "tradableInstrumentName"):
                        value = str(row.get(field, "")).strip()
                        if value:
                            symbols.add(value.upper())
                return sorted(symbols)
            finally:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

        try:
            all_symbols = await asyncio.to_thread(_fetch)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Could not fetch symbols: {exc}")
            return

        if not all_symbols:
            await update.message.reply_text(
                "No symbols returned by the broker. Verify your credentials "
                "and that your account is funded / activated."
            )
            return

        # Apply prefix filter
        matched = [s for s in all_symbols
                   if any(s.startswith(p) for p in filter_prefixes)]
        if not matched:
            # No match — show first 20 symbols so user sees the naming style
            sample = all_symbols[:20]
            await update.message.reply_text(
                f"No symbols matched prefixes {filter_prefixes}. "
                f"Sample of available symbols ({len(all_symbols)} total):\n"
                + "\n".join(f"  - {s}" for s in sample)
                + ("\n  ..." if len(all_symbols) > 20 else "")
                + "\n\nRetry with: /listsymbols <prefix>"
            )
            return

        # Build the message (truncate to avoid Telegram's 4096-char limit)
        lines = [f"{broker} symbols matching {filter_prefixes}:"]
        for s in matched[:60]:
            lines.append(f"  {s}")
        if len(matched) > 60:
            lines.append(f"  ... and {len(matched) - 60} more")
        lines.append("")
        lines.append("Use /setsymbol <SYMBOL> to set the bot's active symbol.")
        await update.message.reply_text("\n".join(lines))

    async def _setsymbol(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Manually set the trading symbol (bypasses the Instruments menu).

        Usage: /setsymbol BTCUSD
               /setsymbol BTCUSD.P
               /setsymbol BTCUSD 0.01     (symbol + quantity)
        """
        args = context.args or []
        if not args:
            await update.message.reply_text(
                "Usage: /setsymbol <SYMBOL> [quantity]\n"
                "Example: /setsymbol BTCUSD\n"
                "         /setsymbol BTCUSD 0.01\n\n"
                "Tip: run /listsymbols btc to see what symbols your broker actually offers."
            )
            return
        user_id = update.effective_user.id
        config = self._get_or_create_config(user_id)
        entered = args[0].strip().upper()
        new_symbol = _route_symbol_for_config(entered, config.broker, fallback=False)
        config.strategy.symbol = new_symbol
        inst = find_instrument(new_symbol)
        if inst is not None:
            config.strategy.asset_class = inst.category
        if len(args) > 1:
            try:
                config.strategy.quantity = max(0.00001, float(args[1]))
            except ValueError:
                await update.message.reply_text(
                    f"Quantity must be numeric. Symbol set to {new_symbol}, "
                    f"quantity unchanged ({config.strategy.quantity})."
                )
                self._store.save_user_config(user_id, config)
                return
        self._store.save_user_config(user_id, config)
        await update.message.reply_text(
            f"✅ Symbol set to {new_symbol}\n"
            f"Quantity: {config.strategy.quantity}\n\n"
            f"{self._strategy_brief(config.strategy)}"
        )

    async def _menu_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or query.data is None:
            return
        try:  # an old button tap must still open its menu
            await query.answer()
        except Exception:  # noqa: BLE001 - Telegram drops answers for old taps only
            pass
        data = query.data
        user_id = update.effective_user.id
        if not str(data).startswith("stocklogin:"):
            try:
                context.user_data.pop("stock_login", None)
            except Exception:  # noqa: BLE001
                pass
        if query.message:
            key = (query.message.chat_id, query.message.message_id)
            pending = self._live_dashboards.pop(key, None)
            if pending:
                pending.cancel()
        if data.startswith("onboard:"):
            await self._onboarding_callback(update, context, str(data))
            return
        if data == "allout:golive":
            # Old confirmation buttons now simply start on the selected account.
            await self._do_run(update, user_id)
            return
        if data.startswith("copy:"):
            await self._copy_callback(update, context, data)
            return
        if data.startswith("youpick:"):
            await self._youpick_callback(update, context, data)
            return
        if data.startswith("allout:"):
            choice = data.split(":", 1)[1]
            # AllOut and You pick are the same experience now: the main AllOut
            # buttons open the 5-question survey and apply the best plan.
            if choice in {"all", "menu", "start", "survey"}:
                await self._youpick_start_survey(update, context, user_id)
                return
            if choice == "advanced":
                await self._allout_apply(update, [])
                return
            await self._allout_apply(update, [choice])
            return
        if data == "dashboard:live":
            if not query.message or query.message.chat.type != "private":
                return
            await self._send_menu_message(update, await self._dashboard_text(user_id),
                                          reply_markup=self._dashboard_markup(), parse_mode=HTML)
            self._live_dashboards[key] = asyncio.create_task(self._refresh_dashboard(query, user_id, key))
            return

        if data.startswith("stocklogin:"):
            await self._stock_login_callback(update, context, data.split(":", 1)[1].strip().lower())
            return

        if data.startswith("stockdry:"):
            from bot import stock_brokers
            broker = stock_brokers.canonical_stock_broker(data.split(":", 1)[1])
            if not broker:
                await self._send_menu_message(update, "Unknown stock broker.", reply_markup=self._main_menu_markup())
                return
            self._store.save_stock_creds(user_id, broker, {"mode": "dry", "dry_cash": stock_brokers.DEFAULT_DRY_CASH})
            await self._show_accounts_menu(
                update,
                f"{broker.title()} linked in DRY RUN mode (preview only, no login, no real orders). "
                f"Simulated cash: ${stock_brokers.DEFAULT_DRY_CASH:,.2f}",
                user_id,
            )
            return

        if data.startswith("stockunlink:"):
            from bot import stock_brokers
            broker = stock_brokers.canonical_stock_broker(data.split(":", 1)[1])
            if broker:
                self._store.delete_stock_creds(user_id, broker)
            await self._show_accounts_menu(
                update,
                f"{broker.title() if broker else 'Stock broker'} credentials removed.",
                user_id,
            )
            return

        if data == "stock:portfolio":
            from bot import stock_invest
            reply = await asyncio.to_thread(stock_invest.handle_portfolio_command, self._store, user_id)
            await self._send_menu_message(
                update,
                reply[:4000],
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("📂 Accounts", callback_data="menu:accounts"),
                        InlineKeyboardButton("🏠 Main", callback_data="menu:main"),
                    ]
                ]),
            )
            return

        if data == "menu:main":
            await self._show_main_menu(update)
            return

        if data == "menu:more":
            await self._send_menu_message(
                update,
                "⚙️ More\n\nBest PF preset, trade setups, futures pass, rapid setups, presets, add account, config and help.\n"
                "Main actions stay on the main menu.",
                reply_markup=self._more_menu_markup(),
            )
            return

        if data == "menu:copy":
            config = self._get_or_create_config(user_id)
            text, markup = self._copy_menu_payload(user_id, config)
            await self._send_menu_message(update, text, reply_markup=markup)
            return

        if data == "menu:help":
            parts = self._help_parts()
            await self._send_menu_message(
                update,
                parts[0],
                reply_markup=self._main_menu_markup(),
                parse_mode=HTML,
            )
            chat_id = update.effective_chat.id if update.effective_chat else None
            for extra_part in parts[1:]:
                if chat_id is not None and getattr(context, "bot", None) is not None:
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=extra_part, parse_mode=HTML)
                    except Exception:  # noqa: BLE001
                        await context.bot.send_message(chat_id=chat_id, text=_strip_tags(extra_part))
            return

        if data == "menu:instruments":
            config = self._get_or_create_config(user_id)
            await self._send_menu_message(
                update,
                "🪙 Choose an asset class to browse instruments.\n\n"
                f"Current symbol: {config.strategy.symbol}\n"
                f"Asset class: {config.strategy.asset_class}\n\n"
                "Crypto instruments trade 24/7 via the built-in Binance\n"
                "price feed + paper broker (real prices, simulated fills).",
                reply_markup=self._instruments_root_markup(),
            )
            return

        if data == "menu:setups2":
            await self._send_menu_message(
                update,
                "🧲 <b>Options · Levels · Order Flow</b>\n"
                f"{DIVIDER}\n"
                "Level setups need your GEX / IV levels (📐 Key Levels). "
                "Profile and order-flow setups work with no extra input.\n\n"
                "👑 Confluence Master - needs 3+ agreeing signals\n"
                "🧱 Call Wall · 🛡 Put Wall - fade the wall\n"
                "💥 GEX Breakout - trade a wall that breaks\n"
                "🧲 Gamma Flip - dip-buy above, rip-sell below\n"
                "📏 IV Wall Fade - fade the expected-move edge\n"
                "📦 Value Area 80% · 🎯 POC Magnet - time-at-price profile\n"
                "🌊 Delta Divergence · 📶 Stacked Imbalance - tick-delta proxy\n\n"
                "<i>Win rates shown in names are rough estimates, not backtests.</i>",
                reply_markup=self._setups2_menu_markup(),
                parse_mode=HTML,
            )
            return

        if data == "menu:levels":
            config = self._get_or_create_config(user_id)
            await self._send_menu_message(
                update,
                self._levels_text(config.strategy),
                reply_markup=self._levels_menu_markup(),
                parse_mode=HTML,
            )
            return

        if data == "menu:setups":
            await self._send_menu_message(
                update,
                "🧠 Setups & Strategies - one tap to apply.\n"
                "A preset sets setup, entry, stop and target only. You set risk with /risk.\n\n"
                f"🏆 Futures-Only Pass - 3 setups that passed the old 60-day futures gate; fresh expanded Mega Backtest is weak (see menu)\n"
                f"🎯 Desk Setups - {len(TRADER_MODES)} mechanical setup models (10:00 sweep, rejection block, "
                "supply/demand, range sweep, retracements, continuation)\n"
                f"📚 Public Library - {len(LIBRARY_MODES)} backtested modes (opening-range retest, expansion thrust + analog filter, all-day sweep/iFVG/iOB, ORB, MACD, VWAP, ...)\n"
                "🔱 Code of Honor - Ronin FVG Sweep Reclaim and Range Sweep CHoCH (4 variants)\n"
                "⚡ AllOut - scans every strategy x market x timeframe\n\n"
                "Tap a button below.",
                reply_markup=self._setups_menu_markup(),
            )
            return

        if data.startswith("cat:"):
            category = data.split(":", 1)[1].strip().lower()
            if category not in CATEGORIES:
                await self._send_menu_message(
                    update,
                    "Unknown category.",
                    reply_markup=self._instruments_root_markup(),
                )
                return
            await self._send_menu_message(
                update,
                f"{CATEGORY_LABEL[category]}\n\nPick an instrument:",
                reply_markup=self._instruments_category_markup(category),
            )
            return

        if data.startswith("inst:"):
            inst_key = data.split(":", 1)[1].strip().lower()
            inst = INSTRUMENTS_BY_KEY.get(inst_key)
            if inst is None:
                await self._send_menu_message(
                    update,
                    "Unknown instrument.",
                    reply_markup=self._instruments_root_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            try:
                current_broker = normalize_broker_name(config.broker)
            except BrokerApiError:
                current_broker = "tradovate"
            switched_broker = False
            # Auto-switch to crypto_paper if user picks a crypto instrument
            # and isn't on a broker that quotes crypto.
            if inst.category == "crypto" and current_broker not in {"crypto_paper", "tradelocker"}:
                config.broker = "crypto_paper"
                config.credentials = {
                    "starting_balance": 10_000.0,
                    "account_name": "PAPER-CRYPTO",
                }
                config.account_id = "PAPER-CRYPTO"
                config.account_spec = "PAPER-CRYPTO"
                current_broker = "crypto_paper"
                switched_broker = True
            symbol = symbol_for_broker(inst, current_broker)
            config.strategy.symbol = symbol
            config.strategy.quantity = max(0.0001, inst.default_qty)
            config.strategy.asset_class = inst.category
            self._store.save_user_config(user_id, config)
            tail = (
                "\n\n₿ Auto-switched to 24/7 Crypto Paper broker so this market is always tradable."
                if switched_broker
                else ""
            )
            twenty_four = " (open 24/7)" if inst.open_24_7 else ""
            await self._send_menu_message(
                update,
                f"✅ Instrument set: {inst.label}{twenty_four}\n"
                f"symbol = {symbol}\n"
                f"default quantity = {config.strategy.quantity}\n"
                f"asset_class = {inst.category}{tail}\n\n"
                f"{self._strategy_brief(config.strategy)}",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data in {"menu:dashboard", "dashboard:refresh"}:
            dashboard_text = await self._dashboard_text(user_id)
            await self._send_menu_message(
                update,
                dashboard_text,
                reply_markup=self._dashboard_markup(),
                parse_mode=HTML,
            )
            return

        if data == "menu:addacct":
            await self._send_menu_message(
                update,
                "Choose a broker. For Robinhood or Webull, tap the login button and answer the prompts here. "
                "For an engine broker (Tradovate, TradeLocker, NinjaTrader, Vest), tap it, then run /setcreds <broker> ...",
                reply_markup=self._add_account_markup(),
            )
            return

        if data.startswith("broker:"):
            broker = data.split(":", 1)[1]
            config = self._get_or_create_config(user_id)
            config.broker = normalize_broker_name(broker)
            config.enabled = False
            route_config_symbol(config, config.broker)
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                f"Broker set to {config.broker}. Default symbol: {config.strategy.symbol}. Now run /setcreds for this broker.",
                reply_markup=self._add_account_markup(),
            )
            return

        if data == "menu:accounts":
            text, markup = await self._accounts_menu_payload(user_id)
            await self._send_menu_message(update, text, reply_markup=markup)
            return

        if data.startswith("acct:"):
            selected_environment: str | None = None
            selected_id = ""
            callback_parts = data.split(":", 2)
            if len(callback_parts) == 3:
                selected_environment = callback_parts[1].strip().lower()
                selected_id = callback_parts[2].strip()
            elif len(callback_parts) == 2:
                selected_id = callback_parts[1].strip()
            config = self._store.get_user_config(user_id)
            if not config or not config.credentials:
                await self._send_menu_message(
                    update,
                    "No credentials found. Use /setcreds first.",
                    reply_markup=self._main_menu_markup(),
                )
                return
            broker = normalize_broker_name(config.broker)
            try:
                accounts = await asyncio.to_thread(
                    self._fetch_accounts_cached,
                    broker,
                    config.credentials,
                )
            except Exception as exc:  # noqa: BLE001
                await self._send_menu_message(
                    update,
                    f"Failed to fetch accounts: {exc}",
                    reply_markup=self._main_menu_markup(),
                )
                return

            match = next(
                (
                    account
                    for account in accounts
                    if str(account.get("id", "")).strip().lower() == selected_id.lower()
                    and (
                        selected_environment is None
                        or str(account.get("environment", "")).strip().lower()
                        == selected_environment
                    )
                ),
                None,
            )
            if not match:
                await self._send_menu_message(
                    update,
                    "That account was not found anymore. Refresh and try again.",
                    reply_markup=self._main_menu_markup(),
                )
                return

            old_account_id = config.account_id
            self._apply_account_selection(config, broker, match)
            self._store.save_user_config(user_id, config)
            environment_suffix = ""
            if (
                broker == "tradelocker"
                and isinstance(config.credentials, dict)
                and str(config.credentials.get("selected_environment", "")).strip().lower()
                in {"live", "demo"}
            ):
                environment_suffix = (
                    f" ({str(config.credentials['selected_environment']).strip().lower()})"
                )
            switch_note = await self._restart_on_account_switch(user_id, config, old_account_id)
            if config.copy_accounts and str(old_account_id or "").strip() != str(config.account_id or "").strip():
                switch_note += ("\n🔁 Copy trading: accounts linked to the old account stay in your copy list. "
                                "Check open copy positions on your brokers.")
            await self._send_menu_message(
                update,
                f"Account selected: id={config.account_id}{environment_suffix}{switch_note}",
                reply_markup=self._main_menu_markup(),
            )
            return

        if data == "menu:strategy":
            config = self._get_or_create_config(user_id)
            await self._send_menu_message(
                update,
                "Unified strategy + risk + timeframe setup\n"
                f"{self._strategy_brief(config.strategy)}",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data.startswith("stratmode:"):
            mode_raw = data.split(":", 1)[1]
            try:
                mode = _normalize_strategy_mode(mode_raw)
            except ValueError as exc:
                await self._send_menu_message(
                    update,
                    str(exc),
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            config.strategy.strategy_mode = mode
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                "Strategy mode set.\n"
                f"{self._strategy_brief(config.strategy)}"
                f"{self._trader_lead_note(config.strategy.strategy_mode)}"
                f"{self._levels_warning(config.strategy)}"
                f"{self._disarm_allout(user_id)}",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data.startswith("stratquick:"):
            quick_key = data.split(":", 1)[1]
            quick_setup = STRATEGY_QUICK_SETUPS.get(quick_key)
            if quick_setup is None:
                await self._send_menu_message(
                    update,
                    "Unknown quick setup.",
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            preset_name = str(quick_setup["preset"])
            preset = STRATEGY_PRESETS.get(preset_name)
            if preset is None:
                await self._send_menu_message(
                    update,
                    "Quick setup preset is unavailable.",
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            strategy = config.strategy
            self._apply_strategy_preset(strategy, preset)
            qsym = _route_symbol_for_config(str(quick_setup["symbol"]), config.broker)
            strategy.symbol = qsym
            inst = find_instrument(qsym)
            if inst is not None:
                strategy.asset_class = inst.category
            strategy.quantity = max(0.01, float(quick_setup["quantity"]))
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                f"Quick setup applied: {quick_setup['label']}\n"
                f"{self._strategy_brief(strategy)}"
                f"{self._disarm_allout(user_id)}",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data == "menu:risk":
            await self._send_menu_message(
                update,
                "Unified setup: strategy mode, timeframe, and targets. For risk, use /risk.",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data.startswith("tf:"):
            try:
                seconds = int(data.split(":", 1)[1])
            except ValueError:
                seconds = 15
            config = self._get_or_create_config(user_id)
            config.strategy.timeframe_seconds = self._clamp_timeframe(seconds)
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                f"Timeframe set to {config.strategy.timeframe_seconds} seconds.",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data.startswith("targets:"):
            parts = data.split(":")
            if len(parts) != 3:
                await self._send_menu_message(
                    update,
                    "Invalid target preset.",
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            try:
                sl_pts = float(parts[1])
                tp_pts = float(parts[2])
            except ValueError:
                await self._send_menu_message(
                    update,
                    "Invalid target values.",
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            config.strategy.stop_loss_points = max(0.0, sl_pts)
            config.strategy.take_profit_points = max(0.0, tp_pts)
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                f"Targets set: SL={config.strategy.stop_loss_points:.1f}pts / "
                f"TP={config.strategy.take_profit_points:.1f}pts",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data.startswith("trail:"):
            try:
                trail_pts = float(data.split(":", 1)[1])
            except ValueError:
                trail_pts = 0.0
            config = self._get_or_create_config(user_id)
            st = config.strategy
            st.trailing_stop_points = max(0.0, trail_pts)
            st.trailing_mode = "points"
            st.trailing_value = max(0.0, trail_pts)
            st.trailing_activation_points = 0.0
            st.trailing_activation_mode = "points"
            st.trailing_activation_value = 0.0
            st.trailing_lock_in_points = 0.0
            st.trailing_lock_mode = "points"
            st.trailing_lock_value = 0.0
            self._store.save_user_config(user_id, config)
            if trail_pts == 0:
                await self._send_menu_message(
                    update,
                    "Trailing stop disabled.",
                    reply_markup=self._strategy_menu_markup(),
                )
            else:
                await self._send_menu_message(
                    update,
                    f"Trailing stop set: {self._trailing_brief(config.strategy)}.",
                    reply_markup=self._strategy_menu_markup(),
                )
            return

        if data.startswith("trailpreset:"):
            preset_key = data.split(":", 1)[1]
            preset = TRAILING_PRESETS.get(preset_key)
            if preset is None:
                await self._send_menu_message(
                    update,
                    "Unknown trailing preset.",
                    reply_markup=self._strategy_menu_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            self._apply_trailing_preset(config.strategy, preset)
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                f"Preset applied: {TRAILING_PRESET_NAMES.get(preset_key, preset_key)}\n"
                f"{self._strategy_brief(config.strategy)}",
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data == "menu:best":
            await self._send_menu_message(
                update,
                self._best_menu_text(),
                reply_markup=self._best_menu_markup(),
            )
            return

        if data == "menu:traders":
            await self._send_menu_message(
                update,
                self._traders_menu_text(),
                reply_markup=self._traders_menu_markup(),
            )
            return

        if data == "menu:library":
            await self._send_menu_message(
                update,
                self._library_menu_text(),
                reply_markup=self._library_menu_markup(),
            )
            return

        if data == "menu:rapid":
            await self._send_menu_message(
                update,
                self._rapid_menu_text(),
                reply_markup=self._rapid_menu_markup(),
            )
            return

        if data == "menu:presets":
            await self._send_menu_message(
                update,
                "Choose a one-tap strategy preset.",
                reply_markup=self._presets_menu_markup(),
            )
            return

        if data.startswith("preset:"):
            preset_name = data.split(":", 1)[1]
            if preset_name == "best_pf":
                preset_name = BEST_PF_MODE
            preset = STRATEGY_PRESETS.get(preset_name)
            if preset is None:
                await self._send_menu_message(
                    update,
                    "Unknown preset.",
                    reply_markup=self._presets_menu_markup(),
                )
                return
            config = self._get_or_create_config(user_id)
            strategy = config.strategy
            self._apply_strategy_preset(strategy, preset)
            self._store.save_user_config(user_id, config)
            await self._send_menu_message(
                update,
                (
                    f"Preset applied: {preset_name}\n"
                    f"{self._strategy_brief(strategy)}"
                    f"{self._trader_lead_note(strategy.strategy_mode)}"
                    f"{self._levels_warning(strategy)}"
                    f"{self._disarm_allout(user_id)}"
                ),
                reply_markup=self._strategy_menu_markup(),
            )
            return

        if data == "menu:run":
            await self._do_run(update, user_id)
            return

        if data == "menu:stop":
            await self._stop_reply(update, user_id, await self._manager.stop(user_id))
            return

        if data == "menu:status":
            await self._status(update, context)
            return

        if data == "menu:config":
            config = self._get_or_create_config(user_id)
            allout = Brain.for_store(self._store).settings(user_id)["allout"]
            await self._send_menu_message(
                update,
                self._config_text(config, detailed=True, allout=allout),
                reply_markup=self._main_menu_markup(),
                parse_mode=HTML,
            )
            return

        await self._show_main_menu(update)



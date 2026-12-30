"""Self-learning market study for tlbot.

Three jobs, all from price bars and the bot's own trade log:

1. Price-action discovery: test a wide library of 45 patterns (levels, double
   tops/bottoms, head and shoulders, flags, EMA trends, candlesticks, bars,
   gaps, squeezes, sweeps, opening range, Smart Money Concepts models such as
   order blocks, fair value gaps, breakers, mitigation blocks, structure shifts,
   BOS, equal-high/low sweeps and OTE, plus ICT models such as Judas swing,
   silver bullet, power of three, turtle soup, 2022 model and new-day gap) on
   real OHLC bars, net of costs, with a train/test split. New patterns can be
   added to the pattern map, so the library is not limited to a fixed few. Any
   pattern that stays positive out of sample gets its own generated name and
   mode (``pa_...``), is added to the Quant Desk library and is replayed by the
   background backtest like every other setup. It is re-tested every cycle;
   its average R, average win/loss (avg RR), recent R and status update on the
   card. There is no cap on how many setups can be active or shown. A setup
   that turns negative is marked watch or retired automatically, and it comes
   back when its results turn positive again.

2. Skipped-move learning: when the brain skips a setup (daily plan or a failed
   live backtest), AllOut records a shadow candidate. Price is checked on later
   ticks and bars. Missed winners are stored in a shadow ledger. Enough shadow
   winners revive the skipped cell at half size and feed the daily plan, so a
   setup is never blocked forever without watching what it would have done.

3. Win maximizer: every closed trade is reviewed against the OHLC bars around
   it. The review measures how far price ran after the exit (left on the
   table), how deep the best pullback entry was (would a limit order have
   filled?), and the peak favourable move inside the trade. Strong evidence
   that winners keep running widens the profit target slightly (capped), and
   the desk and brain reports show the findings.

All state is JSON in STORAGE_PATH and is included in the cloud backup.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA = 1
MIN_DISCOVERY_TRADES = 12
MAX_HOLD_BARS = 40
DEFAULT_BARS_LIMIT = 900

TEMPLATES: tuple[str, ...] = (
    # Classic level / range setups
    "resistance_rejection",
    "failed_breakout",
    "level_breakout",
    "breakout_retest",
    "momentum_continuation",
    "range_fade",
    # Chart patterns
    "double_top_reversal",
    "double_bottom_reversal",
    "head_shoulders_top",
    "inverse_head_shoulders",
    "higher_high_continuation",
    "lower_low_continuation",
    "flag_breakout",
    # Trend / moving-average setups
    "ema_pullback",
    "ema_reclaim",
    "ema_rejection",
    "exhaustion_reversal",
    "rsi_divergence",
    # Candlestick and bar patterns
    "bullish_engulfing",
    "bearish_engulfing",
    "hammer_reversal",
    "shooting_star_reversal",
    "inside_bar_breakout",
    "outside_bar_reversal",
    "three_bar_momentum",
    # Volatility, gaps, liquidity and session setups
    "volatility_squeeze_breakout",
    "gap_fill",
    "gap_continuation",
    "liquidity_sweep_reversal",
    "opening_range_breakout",
    # Smart Money Concepts (SMC)
    "order_block",
    "fair_value_gap",
    "breaker_block",
    "mitigation_block",
    "market_structure_shift",
    "bos_continuation",
    "equal_highs_sweep",
    "equal_lows_sweep",
    "premium_discount_ote",
    # ICT models
    "ict_judas_swing",
    "ict_silver_bullet",
    "ict_power_of_three",
    "ict_turtle_soup",
    "ict_2022_model",
    "ict_new_day_gap",
    "inversion_killer",
)

TEMPLATE_TITLES: dict[str, str] = {
    "resistance_rejection": "Resistance Rejection",
    "failed_breakout": "Failed Breakout Reversal",
    "level_breakout": "Level Breakout",
    "breakout_retest": "Breakout Retest",
    "momentum_continuation": "Momentum Continuation",
    "range_fade": "Range Fade",
    "double_top_reversal": "Double Top Rejection",
    "double_bottom_reversal": "Double Bottom Rejection",
    "head_shoulders_top": "Head and Shoulders Breakdown",
    "inverse_head_shoulders": "Inverse Head and Shoulders Breakout",
    "higher_high_continuation": "Higher High Continuation",
    "lower_low_continuation": "Lower Low Continuation",
    "flag_breakout": "Flag Breakout",
    "ema_pullback": "EMA20 Pullback",
    "ema_reclaim": "EMA20 Reclaim",
    "ema_rejection": "EMA20 Rejection",
    "exhaustion_reversal": "Exhaustion Reversal",
    "rsi_divergence": "RSI Divergence Reversal",
    "bullish_engulfing": "Bullish Engulfing",
    "bearish_engulfing": "Bearish Engulfing",
    "hammer_reversal": "Hammer at Support",
    "shooting_star_reversal": "Shooting Star at Resistance",
    "inside_bar_breakout": "Inside Bar Breakout",
    "outside_bar_reversal": "Outside Bar Reversal",
    "three_bar_momentum": "Three Bar Momentum",
    "volatility_squeeze_breakout": "Volatility Squeeze Breakout",
    "gap_fill": "Gap Fill",
    "gap_continuation": "Gap Continuation",
    "liquidity_sweep_reversal": "Liquidity Sweep Reversal",
    "opening_range_breakout": "Opening Range Breakout",
    "order_block": "SMC Order Block Retest",
    "fair_value_gap": "SMC Fair Value Gap Retest",
    "breaker_block": "SMC Breaker Block Retest",
    "mitigation_block": "SMC Mitigation Block Retest",
    "market_structure_shift": "SMC Market Structure Shift",
    "bos_continuation": "SMC Break of Structure Continuation",
    "equal_highs_sweep": "SMC Equal Highs Sweep",
    "equal_lows_sweep": "SMC Equal Lows Sweep",
    "premium_discount_ote": "SMC Premium/Discount OTE",
    "ict_judas_swing": "ICT Judas Swing",
    "ict_silver_bullet": "ICT Silver Bullet FVG",
    "ict_power_of_three": "ICT Power of Three",
    "ict_turtle_soup": "ICT Turtle Soup",
    "ict_2022_model": "ICT 2022 Model",
    "ict_new_day_gap": "ICT New Day Gap",
    "inversion_killer": "Inversion Killer",
}

TEMPLATE_RULES: dict[str, str] = {
    "resistance_rejection": (
        "Price trades into the prior range high (short) or low (long), then closes "
        "back inside the range with a rejection candle. Stop beyond the rejection "
        "wick; target is a fixed R multiple."
    ),
    "failed_breakout": (
        "Price wicks beyond the prior range high (short) or low (long) but closes "
        "back inside. Stop beyond the wick; target is a fixed R multiple."
    ),
    "level_breakout": (
        "A strong candle closes beyond the prior range high (long) or low (short) "
        "with a body filter and closes near the break side. Stop back at the broken "
        "level; target is a fixed R multiple."
    ),
    "breakout_retest": (
        "After a close beyond the prior range, price pulls back to the broken level "
        "and holds it (long above / short below). Stop beyond the retest low/high; "
        "target is a fixed R multiple."
    ),
    "momentum_continuation": (
        "A wide body candle closes near its high (long) or low (short) in the "
        "direction of the EMA20/EMA50 trend, without being over-extended. Stop is "
        "an ATR distance; target is a fixed R multiple."
    ),
    "range_fade": (
        "Price tests the range high (short) or low (long) with an overbought or "
        "oversold RSI reading and closes back inside. Stop beyond the range edge; "
        "target is a fixed R multiple."
    ),
    "double_top_reversal": (
        "Two similar highs form in the lookback window. Price tests that zone and "
        "rejects it (short), or tests a double bottom and holds it (long). Stop "
        "beyond the rejection wick; target is a fixed R multiple."
    ),
    "double_bottom_reversal": (
        "Two similar lows form in the lookback window. Price tests that zone and "
        "rejects it (long), or tests a double top and rejects it (short). Stop "
        "beyond the rejection wick; target is a fixed R multiple."
    ),
    "head_shoulders_top": (
        "Three swing highs form with the middle one highest. Price closes below "
        "the neckline. Stop above the right shoulder; target is a fixed R multiple."
    ),
    "inverse_head_shoulders": (
        "Three swing lows form with the middle one lowest. Price closes above the "
        "neckline. Stop below the right shoulder; target is a fixed R multiple."
    ),
    "higher_high_continuation": (
        "An uptrend makes a higher high and a higher low. Price breaks the last "
        "swing high; stop below the higher low (capped at 2.5 ATR); fixed R target."
    ),
    "lower_low_continuation": (
        "A downtrend makes a lower low and a lower high. Price breaks the last "
        "swing low; stop above the lower high (capped at 2.5 ATR); fixed R target."
    ),
    "flag_breakout": (
        "A strong impulse leg is followed by a tight pullback flag. Price breaks "
        "out of the flag in the impulse direction. Stop beyond the flag; fixed R target."
    ),
    "ema_pullback": (
        "Price pulls back to EMA20 in an EMA20/EMA50 trend and resumes with a "
        "candle closing away from the EMA. Stop beyond the candle; fixed R target."
    ),
    "ema_reclaim": (
        "Price closes back across EMA20 against its prior side with a solid body. "
        "Stop beyond the reclaim candle; target is a fixed R multiple."
    ),
    "ema_rejection": (
        "Price touches EMA20 in a trend and rejects it, closing back with the "
        "trend. Stop beyond the rejection wick; target is a fixed R multiple."
    ),
    "exhaustion_reversal": (
        "Price is stretched far from EMA20 and RSI is extreme, then a reversal "
        "candle closes back. Stop beyond the reversal wick; fixed R target."
    ),
    "rsi_divergence": (
        "Price makes a new low while RSI makes a higher low (long), or a new high "
        "while RSI makes a lower high (short), then confirms with a close. Stop "
        "beyond the swing; target is a fixed R multiple."
    ),
    "bullish_engulfing": (
        "A bullish candle fully engulfs the prior bearish candle body with a solid "
        "body. Stop below both lows; target is a fixed R multiple."
    ),
    "bearish_engulfing": (
        "A bearish candle fully engulfs the prior bullish candle body with a solid "
        "body. Stop above both highs; target is a fixed R multiple."
    ),
    "hammer_reversal": (
        "A hammer with a long lower wick forms at the lookback low and closes in "
        "the top part of its range. Stop below the wick; fixed R target."
    ),
    "shooting_star_reversal": (
        "A shooting star with a long upper wick forms at the lookback high and "
        "closes in the bottom part of its range. Stop above the wick; fixed R target."
    ),
    "inside_bar_breakout": (
        "An inside bar forms inside its mother bar, then price closes beyond the "
        "inside bar range. Stop beyond the inside/mother bar extreme; fixed R target."
    ),
    "outside_bar_reversal": (
        "An outside bar sweeps both sides of the prior bar and closes beyond it "
        "in the breakout direction. Stop beyond the outside bar wick; fixed R target."
    ),
    "three_bar_momentum": (
        "Three bars in a row make higher closes and higher highs (long), or lower "
        "closes and lower lows (short). Stop beyond the three-bar extreme; fixed R target."
    ),
    "volatility_squeeze_breakout": (
        "A tight squeeze range forms over several bars. Price breaks the range "
        "with a solid candle. Stop beyond the opposite range edge; fixed R target."
    ),
    "gap_fill": (
        "Price gaps away from the prior bar and then closes back through the prior "
        "extreme, filling the gap. Stop beyond the gap bar wick; fixed R target."
    ),
    "gap_continuation": (
        "Price gaps away from the prior bar and closes strongly in the gap "
        "direction. Stop on the far side of the prior bar; fixed R target."
    ),
    "liquidity_sweep_reversal": (
        "Price sweeps beyond the lookback high (short) or low (long), then closes "
        "back inside with a strong reversal candle. Stop beyond the sweep wick; fixed R target."
    ),
    "opening_range_breakout": (
        "The first bars of the UTC day set an opening range. The first close "
        "outside that range is traded. Stop at the other side of the range; fixed R target."
    ),
    "order_block": (
        "The last opposite candle before a strong displacement move is the order "
        "block. Price returns to that candle's zone and closes back out of it. "
        "Stop beyond the block; target is a fixed R multiple."
    ),
    "fair_value_gap": (
        "A three-bar imbalance leaves a gap between the first and third candle "
        "ranges. Price trades back into the gap and closes back in the trend "
        "direction. Stop beyond the gap; target is a fixed R multiple."
    ),
    "breaker_block": (
        "An order block fails when price closes through it. Price then retests "
        "the failed block from the other side and continues. Stop beyond the "
        "block; target is a fixed R multiple."
    ),
    "mitigation_block": (
        "After a strong close through a prior opposite candle, price returns "
        "to the middle of that candle (mitigation) and holds. Stop beyond the "
        "block; target is a fixed R multiple."
    ),
    "market_structure_shift": (
        "Price sweeps a recent swing low, then closes above the recent swing "
        "high (bullish shift) or sweeps a high and closes below the swing low "
        "(bearish shift). Stop beyond the sweep; fixed R target."
    ),
    "bos_continuation": (
        "In an EMA20/EMA50 trend with a higher low (long) or lower high "
        "(short), price breaks the last swing level. Stop below the higher low "
        "or above the lower high (capped at 2.5 ATR); fixed R target."
    ),
    "equal_highs_sweep": (
        "Two similar highs form an equal-highs liquidity pool. Price wicks "
        "above both highs and closes back below them. Stop above the sweep "
        "wick; target is a fixed R multiple."
    ),
    "equal_lows_sweep": (
        "Two similar lows form an equal-lows liquidity pool. Price wicks below "
        "both lows and closes back above them. Stop below the sweep wick; "
        "target is a fixed R multiple."
    ),
    "premium_discount_ote": (
        "An impulse leg forms, then price retraces into the 62 to 79 percent "
        "optimal trade entry zone and turns. Stop beyond the leg origin; target "
        "is a fixed R multiple."
    ),
    "ict_judas_swing": (
        "Inside a kill zone (UTC hours), price raids the prior range high or low "
        "and closes back inside, trapping breakout traders. Stop beyond the raid "
        "wick; target is a fixed R multiple."
    ),
    "ict_silver_bullet": (
        "Inside the silver bullet time window (UTC hours), price retests a "
        "three-bar fair value gap and holds it. Stop beyond the gap; fixed R target."
    ),
    "ict_power_of_three": (
        "A tight accumulation range forms. Inside a kill zone price manipulates "
        "one side of the range, then closes out the other side (distribution). "
        "Stop beyond the range; target is a fixed R multiple."
    ),
    "ict_turtle_soup": (
        "Price sweeps the prior range high or low and closes back inside it, "
        "fading breakout traders. Stop beyond the sweep wick; fixed R target."
    ),
    "ict_2022_model": (
        "Price sweeps a prior low (or high), shifts structure and leaves a fair "
        "value gap. Price retests that gap for entry. Stop beyond the gap; fixed R target."
    ),
    "ict_new_day_gap": (
        "The first bar of a new UTC day opens with a gap from the prior close "
        "and closes back toward the prior close. Stop beyond the bar wick; "
        "target is a fixed R multiple."
    ),
    "inversion_killer": (
        "Price wicks through a prior swing low (or high) and closes back inside. "
        "It then closes through the opposite swing (structure shift) and leaves a "
        "three-bar gap. Price returns to the gap and rejects it, which is the entry. "
        "Stop beyond the sweep wick; target is a fixed R multiple of at least 2R."
    ),
}

PARAM_GRID: dict[str, list[dict[str, float]]] = {
    "resistance_rejection": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0, 3.0)
    ],
    "failed_breakout": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0, 3.0)
    ],
    "level_breakout": [
        {"lookback": lb, "body_atr": bd, "rr": rr}
        for lb in (20, 40) for bd in (0.6, 1.0) for rr in (1.5, 2.0)
    ],
    "breakout_retest": [
        {"lookback": lb, "hold_bars": hb, "rr": rr}
        for lb in (20, 40) for hb in (6, 10) for rr in (1.5, 2.0)
    ],
    "momentum_continuation": [
        {"body_atr": bd, "rr": rr} for bd in (0.8, 1.2) for rr in (1.5, 2.0)
    ],
    "range_fade": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "double_top_reversal": [
        {"lookback": lb, "rr": rr} for lb in (24, 40) for rr in (1.5, 2.0)
    ],
    "double_bottom_reversal": [
        {"lookback": lb, "rr": rr} for lb in (24, 40) for rr in (1.5, 2.0)
    ],
    "head_shoulders_top": [
        {"lookback": lb, "rr": rr} for lb in (30, 50) for rr in (1.5, 2.0)
    ],
    "inverse_head_shoulders": [
        {"lookback": lb, "rr": rr} for lb in (30, 50) for rr in (1.5, 2.0)
    ],
    "higher_high_continuation": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "lower_low_continuation": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "flag_breakout": [
        {"lookback": 28, "pull_bars": pb, "rr": rr}
        for pb in (5, 8) for rr in (1.5, 2.0)
    ],
    "ema_pullback": [{"rr": rr} for rr in (1.5, 2.0)],
    "ema_reclaim": [{"rr": rr} for rr in (1.5, 2.0)],
    "ema_rejection": [{"rr": rr} for rr in (1.5, 2.0)],
    "exhaustion_reversal": [
        {"ext_atr": ex, "rr": rr} for ex in (1.8, 2.5) for rr in (1.5, 2.0)
    ],
    "rsi_divergence": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "bullish_engulfing": [
        {"body_atr": bd, "rr": rr} for bd in (0.4, 0.7) for rr in (1.5, 2.0)
    ],
    "bearish_engulfing": [
        {"body_atr": bd, "rr": rr} for bd in (0.4, 0.7) for rr in (1.5, 2.0)
    ],
    "hammer_reversal": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "shooting_star_reversal": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "inside_bar_breakout": [{"rr": rr} for rr in (1.5, 2.0)],
    "outside_bar_reversal": [{"rr": rr} for rr in (1.5, 2.0)],
    "three_bar_momentum": [{"rr": rr} for rr in (1.5, 2.0)],
    "volatility_squeeze_breakout": [
        {"sq_bars": sb, "rr": rr} for sb in (6, 10) for rr in (1.5, 2.0)
    ],
    "gap_fill": [
        {"gap_atr": ga, "rr": rr} for ga in (0.3, 0.6) for rr in (1.5, 2.0)
    ],
    "gap_continuation": [
        {"gap_atr": ga, "rr": rr} for ga in (0.4, 0.7) for rr in (1.5, 2.0)
    ],
    "liquidity_sweep_reversal": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "opening_range_breakout": [
        {"or_bars": ob, "rr": rr} for ob in (4, 8) for rr in (1.5, 2.0)
    ],
    "order_block": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "fair_value_gap": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "breaker_block": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "mitigation_block": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "market_structure_shift": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "bos_continuation": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "equal_highs_sweep": [
        {"lookback": lb, "rr": rr} for lb in (24, 40) for rr in (1.5, 2.0)
    ],
    "equal_lows_sweep": [
        {"lookback": lb, "rr": rr} for lb in (24, 40) for rr in (1.5, 2.0)
    ],
    "premium_discount_ote": [
        {"lookback": lb, "rr": rr} for lb in (24, 40) for rr in (1.5, 2.0)
    ],
    "ict_judas_swing": [
        {"lookback": 20, "start_hour": sh, "end_hour": eh, "rr": rr}
        for sh, eh in ((7.0, 10.0), (12.0, 15.0)) for rr in (1.5, 2.0)
    ],
    "ict_silver_bullet": [
        {"lookback": 20, "start_hour": 15.0, "end_hour": 16.0, "rr": rr}
        for rr in (1.5, 2.0)
    ],
    "ict_power_of_three": [
        {"start_hour": sh, "end_hour": eh, "rr": rr}
        for sh, eh in ((7.0, 10.0), (12.0, 15.0)) for rr in (1.5, 2.0)
    ],
    "ict_turtle_soup": [
        {"lookback": lb, "rr": rr} for lb in (20, 40) for rr in (1.5, 2.0)
    ],
    "ict_2022_model": [
        {"lookback": lb, "rr": rr} for lb in (20, 35) for rr in (1.5, 2.0)
    ],
    "ict_new_day_gap": [
        {"gap_atr": ga, "rr": rr} for ga in (0.2, 0.5) for rr in (1.5, 2.0)
    ],
    "inversion_killer": [
        {"lookback": lb, "rr": rr} for lb in (20, 35) for rr in (2.0, 3.0)
    ],
}

_TF_LABEL = {60: "1m", 300: "5m", 900: "15m", 1800: "30m", 3600: "1h",
             14400: "4h", 86400: "1d"}
_DISCOVERY_TFS = (300, 900, 3600)

_reg_lock = threading.RLock()
_registered: set[str] = set()
_json_cache: dict[str, tuple[tuple[int, int] | None, Any]] = {}
_json_lock = threading.RLock()


# ------------------------------------------------------------------ storage ---
def storage_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p.parent if p.suffix else p
    return Path("data")


def registry_path() -> Path:
    return storage_dir() / "learned_strategies.json"


def shadow_path() -> Path:
    return storage_dir() / "shadow_ledger.json"


def reflection_path() -> Path:
    return storage_dir() / "trade_reflections.json"


def _touch_cloud() -> None:
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001
        pass


def _read_json(path: Path, default: Any) -> Any:
    key = str(path)
    try:
        st = path.stat()
        fp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        return copy.deepcopy(default)
    with _json_lock:
        hit = _json_cache.get(key)
        if hit and hit[0] == fp:
            return copy.deepcopy(hit[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return copy.deepcopy(default)
    with _json_lock:
        _json_cache[key] = (fp, data)
    return copy.deepcopy(data)


def _write_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, path)
        st = path.stat()
        with _json_lock:
            _json_cache[str(path)] = ((st.st_mtime_ns, st.st_size), copy.deepcopy(data))
        _touch_cloud()
    except Exception:  # noqa: BLE001 - learning must not break trading
        pass


def _default_fetch(symbol: str, tf: int, limit: int = DEFAULT_BARS_LIMIT, *,
                   prefer_broker: bool = False) -> list[dict[str, float]]:
    try:
        from bot import live_validation
        return live_validation.fetch_bars(symbol, int(tf), int(limit), prefer_broker=prefer_broker)
    except Exception:  # noqa: BLE001
        return []


def _norm_bars(rows: Any) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for row in rows or []:
        try:
            if isinstance(row, dict):
                t = float(row.get("t", row.get("time", row.get("timestamp", row.get("ts")))))
                o = float(row.get("o", row.get("open")))
                h = float(row.get("h", row.get("high")))
                l = float(row.get("l", row.get("low")))
                c = float(row.get("c", row.get("close")))
            else:
                if len(row) < 5:
                    continue
                t, o, h, l, c = (float(x) for x in row[:5])
            if t > 1e11:
                t /= 1000.0
            if not all(math.isfinite(x) and x > 0 for x in (t, o, h, l, c)):
                continue
            if h < max(o, c) - 1e-9 or l > min(o, c) + 1e-9 or h < l:
                continue
            out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda b: b["t"])
    dedup: list[dict[str, float]] = []
    for b in out:
        if dedup and abs(dedup[-1]["t"] - b["t"]) < 1e-6:
            dedup[-1] = b
        else:
            dedup.append(b)
    return dedup


def _tf_label(tf: Any) -> str:
    try:
        return _TF_LABEL.get(int(tf or 0), f"{int(tf or 0)}s")
    except (TypeError, ValueError):
        return "5m"


def _sfx(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):+.{digits}f}R"
    except (TypeError, ValueError):
        return "n/a"


# ---------------------------------------------------------------- indicators ---
def indicators(bars: list[dict[str, float]]) -> dict[str, list[float | None]]:
    """ATR(14), RSI(14), EMA20 and EMA50 series; causal for each bar index."""
    n = len(bars)
    atr: list[float | None] = [None] * n
    rsi_s: list[float] = [50.0] * n
    ema20: list[float] = [0.0] * n
    ema50: list[float] = [0.0] * n
    if n == 0:
        return {"atr": atr, "rsi": rsi_s, "ema20": ema20, "ema50": ema50}
    trs: list[float] = []
    prev_close = None
    for i, b in enumerate(bars):
        tr = (b["h"] - b["l"]) if prev_close is None else max(
            b["h"] - b["l"], abs(b["h"] - prev_close), abs(b["l"] - prev_close))
        trs.append(max(float(tr), 1e-12))
        prev_close = b["c"]
        if i >= 13:
            atr[i] = sum(trs[i - 13:i + 1]) / 14.0
    gains: list[float] = []
    losses: list[float] = []
    avg_gain = avg_loss = 0.0
    for i, b in enumerate(bars):
        if i == 0:
            ema20[i] = ema50[i] = b["c"]
            rsi_s[i] = 50.0
            continue
        diff = b["c"] - bars[i - 1]["c"]
        gain = max(diff, 0.0)
        loss = max(-diff, 0.0)
        gains.append(gain)
        losses.append(loss)
        if i == 1:
            avg_gain, avg_loss = gain, loss
        else:
            avg_gain = (avg_gain * 13 + gain) / 14.0
            avg_loss = (avg_loss * 13 + loss) / 14.0
        if avg_loss <= 1e-12:
            rsi_s[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi_s[i] = 100.0 - 100.0 / (1.0 + rs)
        a20, a50 = 2.0 / 21.0, 2.0 / 51.0
        ema20[i] = (b["c"] - ema20[i - 1]) * a20 + ema20[i - 1]
        ema50[i] = (b["c"] - ema50[i - 1]) * a50 + ema50[i - 1]
    return {"atr": atr, "rsi": rsi_s, "ema20": ema20, "ema50": ema50}


# ----------------------------------------------------------------- templates ---
def _defaults(template: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    base: dict[str, Any] = {"lookback": 20, "tol": 0.15, "buf": 0.25, "rr": 2.0,
                            "body_atr": 0.8, "hold_bars": 8, "rsi_hi": 65.0, "rsi_lo": 35.0,
                            "eq_tol": 0.35, "wick_frac": 0.5, "sq_bars": 7,
                            "squeeze_frac": 2.2, "gap_atr": 0.4, "sweep_atr": 0.15,
                            "div": 2.0, "ext_atr": 2.0, "pull_bars": 6,
                            "flag_atr": 1.6, "or_bars": 6, "acc_bars": 12,
                            "manip_bars": 3, "acc_atr": 2.0, "disp_atr": 1.2,
                            "start_hour": 7.0, "end_hour": 10.0}
    if params:
        base.update(params)
    return base


# --- wider price-action pattern library --------------------------------------
# Each function is causal at the close of bar ``i`` and returns
# (side, stop, quality, note) or None. Add new patterns to this map and to
# TEMPLATES / TEMPLATE_TITLES / TEMPLATE_RULES / PARAM_GRID to widen the study.
def _pivot_indices(bars: list[dict[str, float]], start: int, end: int,
                   high: bool) -> list[int]:
    out: list[int] = []
    lo = max(1, int(start))
    hi = min(len(bars) - 1, int(end))
    for j in range(lo, hi):
        if high:
            v, a, b = bars[j]["h"], bars[j - 1]["h"], bars[j + 1]["h"]
            if v >= a and v > b:
                out.append(j)
        else:
            v, a, b = bars[j]["l"], bars[j - 1]["l"], bars[j + 1]["l"]
            if v <= a and v < b:
                out.append(j)
    return out


def _sig_double_top(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    win = bars[i - lookback:i]
    half = len(win) // 2
    if half < 3:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    eq = float(p.get("eq_tol", 0.35)) * atr
    h1 = max(x["h"] for x in win[:half])
    h2 = max(x["h"] for x in win[half:])
    if (abs(h1 - h2) <= eq and b["h"] >= max(h1, h2) - tol and b["c"] < min(h1, h2)
            and b["c"] < b["o"] and b["c"] <= b["h"] - 0.45 * rng):
        return (-1, b["h"] + buf, 0.70, f"double top rejection near {max(h1, h2):.5g}")
    return None


def _sig_double_bottom(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    win = bars[i - lookback:i]
    half = len(win) // 2
    if half < 3:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    eq = float(p.get("eq_tol", 0.35)) * atr
    l1 = min(x["l"] for x in win[:half])
    l2 = min(x["l"] for x in win[half:])
    if (abs(l1 - l2) <= eq and b["l"] <= max(l1, l2) + tol and b["c"] > max(l1, l2)
            and b["c"] > b["o"] and b["c"] >= b["l"] + 0.45 * rng):
        return (1, b["l"] - buf, 0.70, f"double bottom rejection near {min(l1, l2):.5g}")
    return None


def _sig_head_shoulders_top(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    piv = _pivot_indices(bars, i - lookback, i, True)
    if len(piv) < 3:
        return None
    p1, p2, p3 = piv[-3:]
    h1, h2, h3 = bars[p1]["h"], bars[p2]["h"], bars[p3]["h"]
    if not (h2 > h1 + 0.15 * atr and h2 > h3 + 0.15 * atr):
        return None
    if abs(h1 - h3) > float(p.get("eq_tol", 0.35)) * atr * 1.5:
        return None
    neck = min(x["l"] for x in bars[p1:p3 + 1])
    b = bars[i]
    if b["c"] < neck - tol and b["c"] < b["o"]:
        stop = max(b["h"], h3) + buf
        if stop - b["c"] <= 3.5 * atr:
            return (-1, stop, 0.66, f"head and shoulders break below {neck:.5g}")
    return None


def _sig_inverse_head_shoulders(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    piv = _pivot_indices(bars, i - lookback, i, False)
    if len(piv) < 3:
        return None
    p1, p2, p3 = piv[-3:]
    l1, l2, l3 = bars[p1]["l"], bars[p2]["l"], bars[p3]["l"]
    if not (l2 < l1 - 0.15 * atr and l2 < l3 - 0.15 * atr):
        return None
    if abs(l1 - l3) > float(p.get("eq_tol", 0.35)) * atr * 1.5:
        return None
    neck = max(x["h"] for x in bars[p1:p3 + 1])
    b = bars[i]
    if b["c"] > neck + tol and b["c"] > b["o"]:
        stop = min(b["l"], l3) - buf
        if b["c"] - stop <= 3.5 * atr:
            return (1, stop, 0.66, f"inverse head and shoulders break above {neck:.5g}")
    return None


def _sig_higher_high_continuation(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 2 * lookback + 2:
        return None
    old = bars[i - 2 * lookback:i - lookback]
    new = bars[i - lookback:i - 1]
    oh, ol = max(x["h"] for x in old), min(x["l"] for x in old)
    nh, nl = max(x["h"] for x in new), min(x["l"] for x in new)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (nh > oh + tol and nl > ol + tol and b["c"] > nh + tol and b["c"] > b["o"]
            and b["c"] >= b["h"] - 0.3 * rng):
        stop = max(nl, b["c"] - 2.5 * atr) - buf
        if stop < b["c"]:
            return (1, stop, 0.66, f"higher-high continuation above {nh:.5g}")
    return None


def _sig_lower_low_continuation(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 2 * lookback + 2:
        return None
    old = bars[i - 2 * lookback:i - lookback]
    new = bars[i - lookback:i - 1]
    oh, ol = max(x["h"] for x in old), min(x["l"] for x in old)
    nh, nl = max(x["h"] for x in new), min(x["l"] for x in new)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (nh < oh - tol and nl < ol - tol and b["c"] < nl - tol and b["c"] < b["o"]
            and b["c"] <= b["l"] + 0.3 * rng):
        stop = min(nh, b["c"] + 2.5 * atr) + buf
        if stop > b["c"]:
            return (-1, stop, 0.66, f"lower-low continuation below {nl:.5g}")
    return None


def _sig_flag_breakout(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    pb = max(3, int(p.get("pull_bars", 6)))
    look = max(pb + 4, lookback)
    if i < look + 2:
        return None
    imp_start = i - look
    imp_end = i - pb
    rec = bars[imp_end:i]
    if len(rec) < 3:
        return None
    fh = max(x["h"] for x in rec)
    fl = min(x["l"] for x in rec)
    width = fh - fl
    if width <= 0 or width > float(p.get("flag_atr", 1.6)) * atr:
        return None
    leg = bars[imp_end]["c"] - bars[imp_start]["c"]
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if leg >= 1.6 * atr and b["c"] > fh and b["c"] > b["o"] and b["c"] >= b["h"] - 0.3 * rng:
        return (1, fl - buf, 0.67, "bull flag breakout")
    if leg <= -1.6 * atr and b["c"] < fl and b["c"] < b["o"] and b["c"] <= b["l"] + 0.3 * rng:
        return (-1, fh + buf, 0.67, "bear flag breakdown")
    return None


def _sig_ema_pullback(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    e20 = float(ind["ema20"][i] or 0.0)
    e50 = float(ind["ema50"][i] or 0.0)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0 or e20 <= 0 or e50 <= 0:
        return None
    if (e20 > e50 and b["l"] <= e20 + tol and b["c"] > e20 and b["c"] > b["o"]
            and b["c"] >= b["h"] - 0.35 * rng and b["c"] - e20 <= 2.5 * atr):
        return (1, b["l"] - buf, 0.66, "EMA20 pullback long")
    if (e20 < e50 and b["h"] >= e20 - tol and b["c"] < e20 and b["c"] < b["o"]
            and b["c"] <= b["l"] + 0.35 * rng and e20 - b["c"] <= 2.5 * atr):
        return (-1, b["h"] + buf, 0.66, "EMA20 pullback short")
    return None


def _sig_ema_reclaim(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    e20 = float(ind["ema20"][i] or 0.0)
    ep = float(ind["ema20"][i - 1] or 0.0)
    b, prev = bars[i], bars[i - 1]
    rng = b["h"] - b["l"]
    if rng <= 0 or e20 <= 0 or ep <= 0:
        return None
    body = abs(b["c"] - b["o"])
    if (prev["c"] < ep and b["c"] > e20 and b["c"] > b["o"] and body >= 0.4 * atr
            and b["c"] >= b["h"] - 0.3 * rng):
        return (1, min(b["l"], prev["l"]) - buf, 0.64, "EMA20 reclaim long")
    if (prev["c"] > ep and b["c"] < e20 and b["c"] < b["o"] and body >= 0.4 * atr
            and b["c"] <= b["l"] + 0.3 * rng):
        return (-1, max(b["h"], prev["h"]) + buf, 0.64, "EMA20 reclaim short")
    return None


def _sig_ema_rejection(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    e20 = float(ind["ema20"][i] or 0.0)
    e50 = float(ind["ema50"][i] or 0.0)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0 or e20 <= 0 or e50 <= 0:
        return None
    if (e20 > e50 and b["l"] <= e20 + tol and b["c"] > e20 and b["c"] > b["o"]
            and b["c"] >= b["l"] + 0.4 * rng):
        return (1, b["l"] - buf, 0.64, "EMA20 support rejection long")
    if (e20 < e50 and b["h"] >= e20 - tol and b["c"] < e20 and b["c"] < b["o"]
            and b["c"] <= b["h"] - 0.4 * rng):
        return (-1, b["h"] + buf, 0.64, "EMA20 resistance rejection short")
    return None


def _sig_exhaustion_reversal(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    e20 = float(ind["ema20"][i] or bars[i]["c"])
    rv = float(ind["rsi"][i] if ind["rsi"][i] is not None else 50.0)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    ext = float(p.get("ext_atr", 2.0)) * atr
    if (b["c"] - e20 >= ext and rv >= float(p["rsi_hi"]) and b["c"] < b["o"]
            and b["c"] <= b["h"] - 0.4 * rng):
        return (-1, b["h"] + buf, 0.62, f"exhaustion reversal short RSI {rv:.0f}")
    if (e20 - b["c"] >= ext and rv <= float(p["rsi_lo"]) and b["c"] > b["o"]
            and b["c"] >= b["l"] + 0.4 * rng):
        return (1, b["l"] - buf, 0.62, f"exhaustion reversal long RSI {rv:.0f}")
    return None


def _sig_rsi_divergence(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    off = i - lookback
    win = bars[off:i]
    half = len(win) // 2
    if half < 4:
        return None
    first, second = win[:half], win[half:]
    rsi_s = ind.get("rsi") or []
    b = bars[i]
    div = float(p.get("div", 2.0))
    li1 = min(range(len(first)), key=lambda k: first[k]["l"])
    li2 = min(range(len(second)), key=lambda k: second[k]["l"])
    j1, j2 = off + li1, off + half + li2
    l1, l2 = bars[j1]["l"], bars[j2]["l"]
    r1 = float(rsi_s[j1] if j1 < len(rsi_s) and rsi_s[j1] is not None else 50.0)
    r2 = float(rsi_s[j2] if j2 < len(rsi_s) and rsi_s[j2] is not None else 50.0)
    if l2 < l1 - tol and r2 >= r1 + div and b["c"] > b["o"] and b["c"] > bars[i - 1]["h"]:
        return (1, min(l1, l2, b["l"]) - buf, 0.64, f"bullish RSI divergence {r1:.0f}->{r2:.0f}")
    hi1 = max(range(len(first)), key=lambda k: first[k]["h"])
    hi2 = max(range(len(second)), key=lambda k: second[k]["h"])
    j3, j4 = off + hi1, off + half + hi2
    h1, h2 = bars[j3]["h"], bars[j4]["h"]
    r3 = float(rsi_s[j3] if j3 < len(rsi_s) and rsi_s[j3] is not None else 50.0)
    r4 = float(rsi_s[j4] if j4 < len(rsi_s) and rsi_s[j4] is not None else 50.0)
    if h2 > h1 + tol and r4 <= r3 - div and b["c"] < b["o"] and b["c"] < bars[i - 1]["l"]:
        return (-1, max(h1, h2, b["h"]) + buf, 0.64, f"bearish RSI divergence {r3:.0f}->{r4:.0f}")
    return None


def _sig_bullish_engulfing(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    b, prev = bars[i], bars[i - 1]
    if b["c"] > b["o"] and prev["c"] < prev["o"]:
        body = b["c"] - b["o"]
        if (b["c"] >= prev["o"] - 0.05 * atr and b["o"] <= prev["c"] + 0.05 * atr
                and body >= float(p["body_atr"]) * atr * 0.7
                and body > (prev["o"] - prev["c"])):
            return (1, min(b["l"], prev["l"]) - buf, 0.68, "bullish engulfing")
    return None


def _sig_bearish_engulfing(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    b, prev = bars[i], bars[i - 1]
    if b["c"] < b["o"] and prev["c"] > prev["o"]:
        body = b["o"] - b["c"]
        if (b["c"] <= prev["o"] + 0.05 * atr and b["o"] >= prev["c"] - 0.05 * atr
                and body >= float(p["body_atr"]) * atr * 0.7
                and body > (prev["c"] - prev["o"])):
            return (-1, max(b["h"], prev["h"]) + buf, 0.68, "bearish engulfing")
    return None


def _sig_hammer_reversal(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    lower_wick = b["l"] - min(b["o"], b["c"])
    if (b["l"] <= sup + tol and lower_wick >= float(p.get("wick_frac", 0.5)) * rng
            and b["c"] >= b["l"] + 0.65 * rng):
        return (1, b["l"] - buf, 0.66, "hammer at support")
    return None


def _sig_shooting_star_reversal(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    upper_wick = max(b["o"], b["c"]) - b["l"]
    if (b["h"] >= res - tol and upper_wick >= float(p.get("wick_frac", 0.5)) * rng
            and b["c"] <= b["l"] + 0.35 * rng):
        return (-1, b["h"] + buf, 0.66, "shooting star at resistance")
    return None


def _sig_inside_bar_breakout(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 4:
        return None
    inside, mother, b = bars[i - 1], bars[i - 2], bars[i]
    if not (inside["h"] <= mother["h"] and inside["l"] >= mother["l"]):
        return None
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (b["c"] > inside["h"] + 0.05 * atr and b["c"] > b["o"]
            and b["c"] >= b["h"] - 0.3 * rng):
        return (1, min(inside["l"], mother["l"]) - buf, 0.67, "inside bar breakout long")
    if (b["c"] < inside["l"] - 0.05 * atr and b["c"] < b["o"]
            and b["c"] <= b["l"] + 0.3 * rng):
        return (-1, max(inside["h"], mother["h"]) + buf, 0.67, "inside bar breakout short")
    return None


def _sig_outside_bar_reversal(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    prev, b = bars[i - 1], bars[i]
    if not (b["h"] > prev["h"] and b["l"] < prev["l"]):
        return None
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if b["c"] > prev["h"] and b["c"] > b["o"] and b["c"] >= b["h"] - 0.3 * rng:
        return (1, b["l"] - buf, 0.66, "outside bar bullish reversal")
    if b["c"] < prev["l"] and b["c"] < b["o"] and b["c"] <= b["l"] + 0.3 * rng:
        return (-1, b["h"] + buf, 0.66, "outside bar bearish reversal")
    return None


def _sig_three_bar_momentum(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    b1, b2, b = bars[i - 2], bars[i - 1], bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (b["c"] > b2["c"] > b1["c"] and b["h"] > b2["h"] > b1["h"]
            and b["c"] > b["o"] and b["c"] >= b["h"] - 0.3 * rng):
        return (1, min(b1["l"], b2["l"], b["l"]) - buf, 0.64, "three-bar momentum long")
    if (b["c"] < b2["c"] < b1["c"] and b["l"] < b2["l"] < b1["l"]
            and b["c"] < b["o"] and b["c"] <= b["l"] + 0.3 * rng):
        return (-1, max(b1["h"], b2["h"], b["h"]) + buf, 0.64, "three-bar momentum short")
    return None


def _sig_volatility_squeeze_breakout(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    sq = max(3, int(p.get("sq_bars", 7)))
    if i < sq + 2:
        return None
    prior = bars[i - sq:i]
    ph = max(x["h"] for x in prior)
    pl = min(x["l"] for x in prior)
    if ph - pl > float(p.get("squeeze_frac", 2.2)) * atr:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    body = abs(b["c"] - b["o"])
    if (b["c"] > ph + tol and b["c"] > b["o"] and body >= 0.5 * atr
            and b["c"] >= b["h"] - 0.3 * rng):
        return (1, pl - buf, 0.68, f"squeeze breakout above {ph:.5g}")
    if (b["c"] < pl - tol and b["c"] < b["o"] and body >= 0.5 * atr
            and b["c"] <= b["l"] + 0.3 * rng):
        return (-1, ph + buf, 0.68, f"squeeze breakdown below {pl:.5g}")
    return None


def _sig_gap_fill(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    prev, b = bars[i - 1], bars[i]
    gap = float(p.get("gap_atr", 0.4)) * atr
    if b["o"] < prev["l"] - gap and b["c"] > prev["l"] and b["c"] > b["o"]:
        return (1, b["l"] - buf, 0.64, "gap down filled")
    if b["o"] > prev["h"] + gap and b["c"] < prev["h"] and b["c"] < b["o"]:
        return (-1, b["h"] + buf, 0.64, "gap up filled")
    return None


def _sig_gap_continuation(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    prev, b = bars[i - 1], bars[i]
    gap = float(p.get("gap_atr", 0.4)) * atr
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if b["o"] > prev["h"] + gap and b["c"] > b["o"] and b["c"] >= b["h"] - 0.25 * rng:
        return (1, prev["h"] - buf, 0.65, "gap up continuation")
    if b["o"] < prev["l"] - gap and b["c"] < b["o"] and b["c"] <= b["l"] + 0.25 * rng:
        return (-1, prev["l"] + buf, 0.65, "gap down continuation")
    return None


def _sig_liquidity_sweep_reversal(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    if (b["h"] > res + sweep and b["c"] < res and b["c"] < b["o"]
            and b["c"] <= b["h"] - 0.5 * rng):
        return (-1, b["h"] + buf, 0.70, f"liquidity sweep above {res:.5g}")
    if (b["l"] < sup - sweep and b["c"] > sup and b["c"] > b["o"]
            and b["c"] >= b["l"] + 0.5 * rng):
        return (1, b["l"] - buf, 0.70, f"liquidity sweep below {sup:.5g}")
    return None


def _sig_opening_range_breakout(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    orb = max(2, int(p.get("or_bars", 6)))
    day = int(bars[i]["t"] // 86400)
    j = i - 1
    steps = 0
    while j >= 0 and steps < 200 and int(bars[j]["t"] // 86400) == day:
        j -= 1
        steps += 1
    start = j + 1
    count = i - start
    if count <= orb or count > orb * 12:
        return None
    rng_bars = bars[start:start + orb]
    orh = max(x["h"] for x in rng_bars)
    orl = min(x["l"] for x in rng_bars)
    if not all(orl <= bars[k]["c"] <= orh for k in range(start + orb, i)):
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if b["c"] > orh + tol and b["c"] > b["o"] and b["c"] >= b["h"] - 0.3 * rng:
        stop = orl - buf
        if b["c"] - stop <= 4.0 * atr:
            return (1, stop, 0.66, f"opening range breakout above {orh:.5g}")
    if b["c"] < orl - tol and b["c"] < b["o"] and b["c"] <= b["l"] + 0.3 * rng:
        stop = orh + buf
        if stop - b["c"] <= 4.0 * atr:
            return (-1, stop, 0.66, f"opening range breakdown below {orl:.5g}")
    return None


def _in_killzone(p, t):
    try:
        start = float(p.get("start_hour", 7.0))
        end = float(p.get("end_hour", 10.0))
        hr = (float(t) % 86400.0) / 3600.0
    except (TypeError, ValueError):
        return False
    if start <= end:
        return start <= hr < end
    return hr >= start or hr < end


def _fvg_retest(bars, i, lookback, atr, tol, buf):
    """Return (side, stop, quality, note, k) when bar i retests a recent FVG."""
    if i < 5:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    for k in range(i - 1, max(1, i - lookback) - 1, -1):
        b1, b2, b3 = bars[k - 2], bars[k - 1], bars[k]
        later = bars[k + 1:i]
        if b3["l"] > b1["h"] + 0.1 * atr and b2["c"] > b2["o"]:
            glo, ghi = b1["h"], b3["l"]
            if later and min(x["c"] for x in later) < glo - tol:
                continue
            if (b["l"] <= ghi + tol and b["l"] >= glo - tol and b["c"] >= glo
                    and b["c"] > b["o"] and b["c"] >= b["l"] + 0.35 * rng):
                return (1, glo - buf, 0.67, f"bullish FVG retest {glo:.5g}-{ghi:.5g}", k)
        if b3["h"] < b1["l"] - 0.1 * atr and b2["c"] < b2["o"]:
            glo, ghi = b3["h"], b1["l"]
            if later and max(x["c"] for x in later) > ghi + tol:
                continue
            if (b["h"] >= glo - tol and b["h"] <= ghi + tol and b["c"] <= ghi
                    and b["c"] < b["o"] and b["c"] <= b["h"] - 0.35 * rng):
                return (-1, ghi + buf, 0.67, f"bearish FVG retest {glo:.5g}-{ghi:.5g}", k)
    return None


def _block_signal(bars, i, lookback, disp_atr, atr, tol, buf, kind):
    if i < 6:
        return None
    start = max(1, i - lookback)
    cur = bars[i]
    rng = cur["h"] - cur["l"]
    if rng <= 0:
        return None
    for j in range(i - 2, start - 1, -1):
        blk = bars[j]
        later = bars[j + 1:i]
        if not later:
            continue
        if blk["c"] < blk["o"]:
            if kind == "ob":
                ok = (max(x["h"] for x in later) >= blk["h"] + disp_atr * atr
                      and min(x["c"] for x in later) > blk["l"])
            else:
                ok = (any(x["c"] > blk["h"] + 0.25 * atr for x in later)
                      and min(x["c"] for x in later) > blk["l"] - tol)
            if ok:
                if kind == "mitigation":
                    mid = (blk["l"] + blk["h"]) / 2.0
                    touched = cur["l"] <= mid + tol and cur["l"] >= blk["l"] - tol
                    closed = cur["c"] > mid and cur["c"] > cur["o"]
                else:
                    touched = cur["l"] <= blk["h"] + tol and cur["l"] >= blk["l"] - tol
                    closed = cur["c"] > blk["h"] and cur["c"] > cur["o"]
                if touched and closed and cur["c"] >= cur["l"] + 0.3 * rng:
                    return (1, blk["l"] - buf, 0.68 if kind == "ob" else 0.66,
                            f"bullish {kind} block retest {blk['l']:.5g}-{blk['h']:.5g}")
        elif blk["c"] > blk["o"]:
            if kind == "ob":
                ok = (min(x["l"] for x in later) <= blk["l"] - disp_atr * atr
                      and max(x["c"] for x in later) < blk["h"])
            else:
                ok = (any(x["c"] < blk["l"] - 0.25 * atr for x in later)
                      and max(x["c"] for x in later) < blk["h"] + tol)
            if ok:
                if kind == "mitigation":
                    mid = (blk["l"] + blk["h"]) / 2.0
                    touched = cur["h"] >= mid - tol and cur["h"] <= blk["h"] + tol
                    closed = cur["c"] < mid and cur["c"] < cur["o"]
                else:
                    touched = cur["h"] >= blk["l"] - tol and cur["h"] <= blk["h"] + tol
                    closed = cur["c"] < blk["l"] and cur["c"] < cur["o"]
                if touched and closed and cur["c"] <= cur["h"] - 0.3 * rng:
                    return (-1, blk["h"] + buf, 0.68 if kind == "ob" else 0.66,
                            f"bearish {kind} block retest {blk['l']:.5g}-{blk['h']:.5g}")
    return None


def _sig_order_block(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    return _block_signal(bars, i, lookback, float(p.get("disp_atr", 1.2)) * atr,
                         atr, tol, buf, "ob")


def _sig_breaker_block(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    return _block_signal(bars, i, lookback, float(p.get("disp_atr", 1.2)) * atr,
                         atr, tol, buf, "breaker")


def _sig_mitigation_block(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    return _block_signal(bars, i, lookback, float(p.get("disp_atr", 1.2)) * atr,
                         atr, tol, buf, "mitigation")


def _sig_fair_value_gap(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    hit = _fvg_retest(bars, i, lookback, atr, tol, buf)
    return hit[:4] if hit else None


def _sig_ict_silver_bullet(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if not _in_killzone(p, bars[i]["t"]):
        return None
    hit = _fvg_retest(bars, i, lookback, atr, tol, buf)
    if not hit:
        return None
    side, stop, q, note = hit[:4]
    return (side, stop, max(q, 0.68), f"silver bullet: {note}")


def _sig_market_structure_shift(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    highs = _pivot_indices(bars, i - lookback, i, True)
    lows = _pivot_indices(bars, i - lookback, i, False)
    if not highs or not lows:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    sh = bars[highs[-1]]["h"]
    sl = bars[lows[-1]]["l"]
    # A sweep can become the newest pivot itself, so check earlier pivots too.
    sweep_low = None
    for idx in reversed(lows):
        val = bars[idx]["l"]
        since = min(bars[j]["l"] for j in range(idx + 1, i + 1))
        if since < val - tol:
            sweep_low = (val, since)
            break
    if (sweep_low is not None and b["c"] > sh + tol and b["c"] > b["o"]
            and b["c"] >= b["h"] - 0.3 * rng):
        lo_val, lo_since = sweep_low
        stop = max(lo_since, b["c"] - 2.5 * atr) - buf
        if stop < b["c"]:
            return (1, stop, 0.68,
                    f"bullish structure shift above {sh:.5g} after low sweep {lo_since:.5g}")
    sweep_high = None
    for idx in reversed(highs):
        val = bars[idx]["h"]
        since = max(bars[j]["h"] for j in range(idx + 1, i + 1))
        if since > val + tol:
            sweep_high = (val, since)
            break
    if (sweep_high is not None and b["c"] < sl - tol and b["c"] < b["o"]
            and b["c"] <= b["l"] + 0.3 * rng):
        hi_val, hi_since = sweep_high
        stop = min(hi_since, b["c"] + 2.5 * atr) + buf
        if stop > b["c"]:
            return (-1, stop, 0.68,
                    f"bearish structure shift below {sl:.5g} after high sweep {hi_since:.5g}")
    return None


def _sig_bos_continuation(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    highs = _pivot_indices(bars, i - lookback, i, True)
    lows = _pivot_indices(bars, i - lookback, i, False)
    if not highs or len(lows) < 2:
        return None
    e20 = float(ind["ema20"][i] or 0.0)
    e50 = float(ind["ema50"][i] or 0.0)
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0 or e20 <= 0 or e50 <= 0:
        return None
    ph = bars[highs[-1]]["h"]
    pl1, pl2 = bars[lows[-2]]["l"], bars[lows[-1]]["l"]
    if (e20 > e50 and pl2 > pl1 + tol and b["c"] > ph + tol and b["c"] > b["o"]
            and b["c"] >= b["h"] - 0.3 * rng):
        stop = max(pl2, b["c"] - 2.5 * atr) - buf
        if stop < b["c"]:
            return (1, stop, 0.66, f"bullish break of structure above {ph:.5g}")
    if e20 < e50 and len(highs) >= 2:
        h1, h2 = bars[highs[-2]]["h"], bars[highs[-1]]["h"]
        last_low = bars[lows[-1]]["l"]
        if (h2 < h1 - tol and b["c"] < last_low - tol and b["c"] < b["o"]
                and b["c"] <= b["l"] + 0.3 * rng):
            stop = min(h2, b["c"] + 2.5 * atr) + buf
            if stop > b["c"]:
                return (-1, stop, 0.66, f"bearish break of structure below {last_low:.5g}")
    return None


def _sig_equal_highs_sweep(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    win = bars[i - lookback:i]
    half = len(win) // 2
    if half < 3:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    eq = float(p.get("eq_tol", 0.35)) * atr
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    h1 = max(x["h"] for x in win[:half])
    h2 = max(x["h"] for x in win[half:])
    if (abs(h1 - h2) <= eq and b["h"] > max(h1, h2) + sweep and b["c"] < min(h1, h2)
            and b["c"] < b["o"] and b["c"] <= b["h"] - 0.45 * rng):
        return (-1, b["h"] + buf, 0.70, f"equal highs {max(h1, h2):.5g} swept and rejected")
    return None


def _sig_equal_lows_sweep(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    win = bars[i - lookback:i]
    half = len(win) // 2
    if half < 3:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    eq = float(p.get("eq_tol", 0.35)) * atr
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    l1 = min(x["l"] for x in win[:half])
    l2 = min(x["l"] for x in win[half:])
    if (abs(l1 - l2) <= eq and b["l"] < min(l1, l2) - sweep and b["c"] > max(l1, l2)
            and b["c"] > b["o"] and b["c"] >= b["l"] + 0.45 * rng):
        return (1, b["l"] - buf, 0.70, f"equal lows {min(l1, l2):.5g} swept and reclaimed")
    return None


def _sig_premium_discount_ote(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < lookback + 2:
        return None
    win = bars[i - lookback:i]
    if len(win) < 8:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    li = min(range(len(win)), key=lambda k: win[k]["l"])
    if li < len(win) - 3:
        hi = max(range(li + 1, len(win)), key=lambda k: win[k]["h"])
        ll, lh = win[li]["l"], win[hi]["h"]
        if lh - ll >= 1.5 * atr and (len(win) - 1 - hi) <= 10:
            retr = (lh - b["l"]) / (lh - ll)
            if (0.55 <= retr <= 0.82 and b["l"] > ll and b["c"] > b["o"]
                    and b["c"] >= b["l"] + 0.4 * rng):
                return (1, ll - buf, 0.67, f"OTE {retr * 100:.0f}% long retracement")
    hi0 = max(range(len(win)), key=lambda k: win[k]["h"])
    if hi0 < len(win) - 3:
        li2 = min(range(hi0 + 1, len(win)), key=lambda k: win[k]["l"])
        lh, ll = win[hi0]["h"], win[li2]["l"]
        if lh - ll >= 1.5 * atr and (len(win) - 1 - li2) <= 10:
            retr = (b["h"] - ll) / (lh - ll)
            if (0.55 <= retr <= 0.82 and b["h"] < lh and b["c"] < b["o"]
                    and b["c"] <= b["h"] - 0.4 * rng):
                return (-1, lh + buf, 0.67, f"OTE {retr * 100:.0f}% short retracement")
    return None


def _sig_ict_judas_swing(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    b = bars[i]
    if not _in_killzone(p, b["t"]):
        return None
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    if (b["h"] > res + sweep and b["c"] < res and b["c"] < b["o"]
            and b["c"] <= b["h"] - 0.5 * rng):
        return (-1, b["h"] + buf, 0.69, f"Judas swing up through {res:.5g} rejected")
    if (b["l"] < sup - sweep and b["c"] > sup and b["c"] > b["o"]
            and b["c"] >= b["l"] + 0.5 * rng):
        return (1, b["l"] - buf, 0.69, f"Judas swing down through {sup:.5g} reclaimed")
    return None


def _sig_ict_power_of_three(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    acc_bars = max(6, int(p.get("acc_bars", 12)))
    manip = max(1, int(p.get("manip_bars", 3)))
    if i < acc_bars + manip + 2:
        return None
    b = bars[i]
    if not _in_killzone(p, b["t"]):
        return None
    end_acc = i - manip
    acc = bars[end_acc - acc_bars:end_acc]
    if len(acc) < acc_bars:
        return None
    ah = max(x["h"] for x in acc)
    al = min(x["l"] for x in acc)
    if ah - al > float(p.get("acc_atr", 2.0)) * atr:
        return None
    manip_b = bars[end_acc:i + 1]
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (min(x["l"] for x in manip_b) < al - sweep and b["c"] > ah + tol
            and b["c"] > b["o"] and b["c"] >= b["h"] - 0.3 * rng):
        return (1, al - buf, 0.68, f"power of three: swept {al:.5g}, closed above {ah:.5g}")
    if (max(x["h"] for x in manip_b) > ah + sweep and b["c"] < al - tol
            and b["c"] < b["o"] and b["c"] <= b["l"] + 0.3 * rng):
        return (-1, ah + buf, 0.68, f"power of three: swept {ah:.5g}, closed below {al:.5g}")
    return None


def _sig_ict_turtle_soup(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    sweep = float(p.get("sweep_atr", 0.15)) * atr
    if (b["h"] > res + sweep and b["c"] < res and b["c"] < b["o"]
            and b["c"] <= b["h"] - 0.45 * rng):
        return (-1, b["h"] + buf, 0.68, f"turtle soup: swept {res:.5g} and closed back inside")
    if (b["l"] < sup - sweep and b["c"] > sup and b["c"] > b["o"]
            and b["c"] >= b["l"] + 0.45 * rng):
        return (1, b["l"] - buf, 0.68, f"turtle soup: swept {sup:.5g} and closed back inside")
    return None


def _sig_ict_2022_model(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 2 * lookback + 4:
        return None
    hit = _fvg_retest(bars, i, lookback, atr, tol, buf)
    if not hit:
        return None
    side, stop, q, note, k = hit
    old = bars[i - 2 * lookback:i - lookback]
    recent = bars[i - lookback:int(k)]
    if not old or not recent:
        return None
    if side > 0:
        if min(x["l"] for x in recent) < min(x["l"] for x in old) - tol:
            return (1, stop, 0.67, f"ICT 2022 model: sweep, MSS, {note}")
    else:
        if max(x["h"] for x in recent) > max(x["h"] for x in old) + tol:
            return (-1, stop, 0.67, f"ICT 2022 model: sweep, MSS, {note}")
    return None


def _sig_inversion_killer(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    """Sweep, close through the prior swing, then retest of the gap left by the shift."""
    if i < lookback + 3:
        return None
    b = bars[i]
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    start = max(2, i - lookback)
    highs = _pivot_indices(bars, start, i, True)
    lows = _pivot_indices(bars, start, i, False)
    if not highs or not lows:
        return None
    sweep_tol = max(float(p.get("sweep_atr", 0.15)) * atr, tol)
    shift_tol = 0.05 * atr

    def last_before(pivots, j):
        best = None
        for idx in pivots:
            if idx <= j - 2:
                best = idx
            else:
                break
        return best

    for j in range(i - 2, start, -1):
        bj = bars[j]
        # ---- long: sweep a prior swing low, then close up through the swing high
        loidx = last_before(lows, j)
        hiidx = last_before(highs, j)
        if loidx is not None and hiidx is not None:
            pl, ph = bars[loidx]["l"], bars[hiidx]["h"]
            if ph > pl and bj["l"] < pl - sweep_tol and bj["c"] > pl:
                for s in range(j + 1, i):
                    if bars[s]["c"] <= ph + shift_tol:
                        continue
                    gap = None
                    for k in range(s, j, -1):
                        if k < 2:
                            break
                        if bars[k]["l"] > bars[k - 2]["h"]:
                            gap = (bars[k - 2]["h"], bars[k]["l"])
                            break
                    if gap is None:
                        break
                    if i <= s or b["l"] > gap[1] or b["c"] < gap[0] or b["c"] <= b["o"]:
                        break
                    ext = min(b["l"] for b in bars[j:i + 1])
                    stop = ext - buf
                    if stop < b["c"]:
                        return (1, stop, 0.68,
                                f"inversion killer long: swept {pl:.5g}, shifted above {ph:.5g}, "
                                f"gap {gap[0]:.5g}-{gap[1]:.5g} retested")
                    break
        # ---- short: sweep a prior swing high, then close down through the swing low
        if loidx is not None and hiidx is not None:
            pl, ph = bars[loidx]["l"], bars[hiidx]["h"]
            if ph > pl and bj["h"] > ph + sweep_tol and bj["c"] < ph:
                for s in range(j + 1, i):
                    if bars[s]["c"] >= pl - shift_tol:
                        continue
                    gap = None
                    for k in range(s, j, -1):
                        if k < 2:
                            break
                        if bars[k]["h"] < bars[k - 2]["l"]:
                            gap = (bars[k]["h"], bars[k - 2]["l"])
                            break
                    if gap is None:
                        break
                    if i <= s or b["h"] < gap[0] or b["c"] > gap[1] or b["c"] >= b["o"]:
                        break
                    ext = max(b["h"] for b in bars[j:i + 1])
                    stop = ext + buf
                    if stop > b["c"]:
                        return (-1, stop, 0.68,
                                f"inversion killer short: swept {ph:.5g}, shifted below {pl:.5g}, "
                                f"gap {gap[0]:.5g}-{gap[1]:.5g} retested")
                    break
    return None


def _sig_ict_new_day_gap(p, bars, i, ind, atr, tol, buf, res, sup, lookback):
    if i < 3:
        return None
    b, prev = bars[i], bars[i - 1]
    if int(b["t"] // 86400) == int(prev["t"] // 86400):
        return None
    gap = float(p.get("gap_atr", 0.4)) * atr
    rng = b["h"] - b["l"]
    if rng <= 0:
        return None
    if (b["o"] < prev["c"] - gap and b["c"] > b["o"]
            and b["c"] > (b["o"] + prev["c"]) / 2.0):
        return (1, b["l"] - buf, 0.63, "new day gap fill long")
    if (b["o"] > prev["c"] + gap and b["c"] < b["o"]
            and b["c"] < (b["o"] + prev["c"]) / 2.0):
        return (-1, b["h"] + buf, 0.63, "new day gap fill short")
    return None


_EXTRA_PATTERNS: dict[str, Callable[..., Any]] = {
    "double_top_reversal": _sig_double_top,
    "double_bottom_reversal": _sig_double_bottom,
    "head_shoulders_top": _sig_head_shoulders_top,
    "inverse_head_shoulders": _sig_inverse_head_shoulders,
    "higher_high_continuation": _sig_higher_high_continuation,
    "lower_low_continuation": _sig_lower_low_continuation,
    "flag_breakout": _sig_flag_breakout,
    "ema_pullback": _sig_ema_pullback,
    "ema_reclaim": _sig_ema_reclaim,
    "ema_rejection": _sig_ema_rejection,
    "exhaustion_reversal": _sig_exhaustion_reversal,
    "rsi_divergence": _sig_rsi_divergence,
    "bullish_engulfing": _sig_bullish_engulfing,
    "bearish_engulfing": _sig_bearish_engulfing,
    "hammer_reversal": _sig_hammer_reversal,
    "shooting_star_reversal": _sig_shooting_star_reversal,
    "inside_bar_breakout": _sig_inside_bar_breakout,
    "outside_bar_reversal": _sig_outside_bar_reversal,
    "three_bar_momentum": _sig_three_bar_momentum,
    "volatility_squeeze_breakout": _sig_volatility_squeeze_breakout,
    "gap_fill": _sig_gap_fill,
    "gap_continuation": _sig_gap_continuation,
    "liquidity_sweep_reversal": _sig_liquidity_sweep_reversal,
    "opening_range_breakout": _sig_opening_range_breakout,
    "order_block": _sig_order_block,
    "fair_value_gap": _sig_fair_value_gap,
    "breaker_block": _sig_breaker_block,
    "mitigation_block": _sig_mitigation_block,
    "market_structure_shift": _sig_market_structure_shift,
    "bos_continuation": _sig_bos_continuation,
    "equal_highs_sweep": _sig_equal_highs_sweep,
    "equal_lows_sweep": _sig_equal_lows_sweep,
    "premium_discount_ote": _sig_premium_discount_ote,
    "ict_judas_swing": _sig_ict_judas_swing,
    "ict_silver_bullet": _sig_ict_silver_bullet,
    "ict_power_of_three": _sig_ict_power_of_three,
    "ict_turtle_soup": _sig_ict_turtle_soup,
    "ict_2022_model": _sig_ict_2022_model,
    "ict_new_day_gap": _sig_ict_new_day_gap,
    "inversion_killer": _sig_inversion_killer,
}


def template_signal(template: str, params: dict[str, Any] | None, bars: list[dict[str, float]],
                    i: int, ind: dict[str, list[float | None]] | None = None) -> dict[str, Any] | None:
    """Causal price-action signal at the close of bar ``i``. Returns a dict or None."""
    if template not in TEMPLATES or i < 2 or i >= len(bars):
        return None
    p = _defaults(template, params)
    lookback = max(6, int(p["lookback"]))
    if i < lookback + 2:
        return None
    ind = ind or indicators(bars)
    atr_v = ind["atr"][i] if i < len(ind["atr"]) else None
    if atr_v is None or not math.isfinite(float(atr_v)) or atr_v <= 0:
        return None
    atr = float(atr_v)
    tol = float(p["tol"]) * atr
    buf = float(p["buf"]) * atr
    rr = max(1.0, float(p["rr"]))
    bar = bars[i]
    o, h, l, c = bar["o"], bar["h"], bar["l"], bar["c"]
    rng = h - l
    if rng <= 0 or c <= 0:
        return None
    prior = bars[i - lookback:i]
    res = max(b["h"] for b in prior)
    sup = min(b["l"] for b in prior)
    side = 0
    stop = 0.0
    quality = 0.65
    note = ""

    if template in _EXTRA_PATTERNS:
        ex = _EXTRA_PATTERNS[template](p, bars, i, ind, atr, tol, buf, res, sup, lookback)
        if not ex:
            return None
        side, stop, quality, note = ex
    elif template == "resistance_rejection":
        if h >= res - tol and c < res and c < o and c <= h - 0.45 * rng:
            side, stop, quality = -1, h + buf, 0.72
            note = f"rejected {lookback}-bar high {res:.5g}"
        elif l <= sup + tol and c > sup and c > o and c >= l + 0.45 * rng:
            side, stop, quality = 1, l - buf, 0.72
            note = f"held {lookback}-bar low {sup:.5g}"
    elif template == "failed_breakout":
        if h > res + tol and c < res and c < o:
            side, stop, quality = -1, h + buf, 0.70
            note = f"failed break above {res:.5g}"
        elif l < sup - tol and c > sup and c > o:
            side, stop, quality = 1, l - buf, 0.70
            note = f"failed break below {sup:.5g}"
    elif template == "level_breakout":
        body = abs(c - o)
        body_atr = float(p["body_atr"])
        if c > res and (c - o) >= body_atr * atr and body >= 0.5 * atr and c >= h - 0.25 * rng:
            side, stop, quality = 1, res - buf, 0.68
            note = f"broke {lookback}-bar high {res:.5g}"
        elif c < sup and (o - c) >= body_atr * atr and body >= 0.5 * atr and c <= l + 0.25 * rng:
            side, stop, quality = -1, sup + buf, 0.68
            note = f"broke {lookback}-bar low {sup:.5g}"
        if side:
            risk = abs(c - stop)
            if risk <= 0 or risk > 2.5 * atr:
                return None
    elif template == "breakout_retest":
        hold = max(2, int(p["hold_bars"]))
        start = max(lookback + 1, i - hold)
        for j in range(i - 1, start - 1, -1):
            if j < lookback + 1:
                break
            pj = bars[j - lookback:j]
            ph = max(b["h"] for b in pj)
            pl = min(b["l"] for b in pj)
            cj = bars[j]["c"]
            if cj > ph:
                if l <= ph + tol and c >= ph - 0.1 * atr and c > o:
                    side, stop, quality = 1, min(l, ph) - buf, 0.70
                    note = f"retest of broken high {ph:.5g}"
                    break
            elif cj < pl:
                if h >= pl - tol and c <= pl + 0.1 * atr and c < o:
                    side, stop, quality = -1, max(h, pl) + buf, 0.70
                    note = f"retest of broken low {pl:.5g}"
                    break
    elif template == "momentum_continuation":
        body = c - o
        body_atr = float(p["body_atr"])
        e20 = float(ind["ema20"][i] or c)
        e50 = float(ind["ema50"][i] or c)
        if (body >= body_atr * atr and c >= h - 0.25 * rng and e20 > e50
                and c > e20 and c - e20 <= 3.0 * atr):
            side, stop, quality = 1, c - 0.8 * atr, 0.66
            note = "momentum thrust long above EMA20/50"
        elif (body <= -body_atr * atr and c <= l + 0.25 * rng and e20 < e50
              and c < e20 and e20 - c <= 3.0 * atr):
            side, stop, quality = -1, c + 0.8 * atr, 0.66
            note = "momentum thrust short below EMA20/50"
    elif template == "range_fade":
        rv = float(ind["rsi"][i] or 50.0)
        if h >= res - tol and c < res and rv >= float(p["rsi_hi"]):
            side, stop, quality = -1, h + buf, 0.64
            note = f"range-top fade RSI {rv:.0f}"
        elif l <= sup + tol and c > sup and rv <= float(p["rsi_lo"]):
            side, stop, quality = 1, l - buf, 0.64
            note = f"range-low fade RSI {rv:.0f}"

    if side == 0:
        return None
    risk = side * (c - stop)
    if not (math.isfinite(risk) and risk > 0 and risk <= c * 0.10):
        return None
    target = c + side * rr * risk
    return {"side": side, "stop": float(stop), "target": float(target), "atr": atr,
            "quality": quality, "note": note, "rr": rr}


def scan_signals(template: str, params: dict[str, Any] | None, bars: list[dict[str, float]],
                 ind: dict[str, list[float | None]] | None = None) -> list[dict[str, Any]]:
    ind = ind or indicators(bars)
    out: list[dict[str, Any]] = []
    start = max(30, int(_defaults(template, params)["lookback"]) + 2)
    for i in range(start, len(bars)):
        sig = template_signal(template, params, bars, i, ind)
        if sig:
            out.append({"i": i, **sig})
    return out


# --------------------------------------------------------------- simulation ---
def _cost_price(symbol: str, price: float, overrides: dict[str, Any] | None = None) -> float:
    try:
        from bot.costs import round_trip_cost_price
        return max(0.0, float(round_trip_cost_price(symbol, price, overrides or {})))
    except Exception:  # noqa: BLE001
        return 0.0


def trade_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "exp_r": 0.0, "avg_r": 0.0, "avg_rr": 0.0, "win_rate": 0.0,
                "profit_factor": 0.0, "total_r": 0.0, "max_dd": 0.0,
                "recent_exp_r": 0.0, "recent_n": 0, "avg_win_r": 0.0, "avg_loss_r": 0.0}
    ordered = sorted(trades, key=lambda t: (float(t.get("exit_t") or 0), int(t.get("exit_i") or 0)))
    rs = [float(t.get("net_r") or 0.0) for t in ordered]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    cum = peak = dd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    tail = ordered[-max(5, len(ordered) // 3):]
    recent = [float(t.get("net_r") or 0.0) for t in tail]
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    avg_rr = (avg_win / abs(avg_loss)) if avg_loss < -1e-12 else (99.0 if wins else 0.0)
    exp_r = sum(rs) / len(rs)
    return {
        "n": len(rs), "exp_r": exp_r, "avg_r": exp_r, "avg_rr": avg_rr,
        "win_rate": len(wins) / len(rs),
        "profit_factor": (gw / gl) if gl > 1e-12 else (99.0 if gw > 0 else 0.0),
        "total_r": sum(rs), "max_dd": dd,
        "recent_exp_r": sum(recent) / len(recent), "recent_n": len(recent),
        "avg_win_r": avg_win, "avg_loss_r": avg_loss,
    }


def simulate_signals(signals: list[dict[str, Any]], bars: list[dict[str, float]], symbol: str,
                     *, cost_overrides: dict[str, Any] | None = None,
                     min_rr: float = 1.5, max_hold: int = MAX_HOLD_BARS) -> list[dict[str, Any]]:
    """Conservative one-position simulation: next-bar-open entry, stop before target."""
    by_i: dict[int, dict[str, Any]] = {}
    for s in signals:
        by_i.setdefault(int(s["i"]), s)
    trades: list[dict[str, Any]] = []
    n = len(bars)
    pos: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None

    def close_pos(exit_price: float, j: int, reason: str) -> None:
        nonlocal pos
        if pos is None:
            return
        side = pos["side"]
        risk = pos["risk"]
        net_r = side * (exit_price - pos["entry"]) / risk - pos["cost"] / risk
        trades.append({
            "side": side, "entry_i": pos["entry_i"], "exit_i": j,
            "entry": pos["entry"], "exit": exit_price, "risk": risk,
            "gross_r": side * (exit_price - pos["entry"]) / risk,
            "net_r": net_r, "reason": reason,
            "entry_t": bars[pos["entry_i"]]["t"], "exit_t": bars[j]["t"],
        })
        pos = None

    for i, bar in enumerate(bars):
        if pos is None and pending is not None:
            sig = pending
            pending = None
            side = int(sig["side"])
            entry = float(bar["o"])
            stop = float(sig["stop"])
            risk = side * (entry - stop)
            if (math.isfinite(risk) and risk > 0 and risk <= entry * 0.25):
                cost = _cost_price(symbol, entry, cost_overrides)
                target = float(sig["target"])
                min_reward = max(min_rr, 1.5) * (risk + cost) + cost
                if side * (target - entry) < min_reward:
                    target = entry + side * max(2.0 * risk, min_reward)
                pos = {"side": side, "entry": entry, "entry_i": i, "stop": stop,
                       "target": target, "risk": risk, "cost": cost}
        if pos is not None:
            side, entry, stop, target = pos["side"], pos["entry"], pos["stop"], pos["target"]
            hit = None
            if side > 0:
                if bar["l"] <= stop:
                    hit = (stop, "stop")
                elif bar["h"] >= target:
                    hit = (target, "target")
            else:
                if bar["h"] >= stop:
                    hit = (stop, "stop")
                elif bar["l"] <= target:
                    hit = (target, "target")
            if hit is not None:
                close_pos(hit[0], i, hit[1])
            elif i - pos["entry_i"] >= max_hold:
                close_pos(float(bar["c"]), i, "time")
        if pos is None and i in by_i and i < n - 1:
            pending = by_i[i]
    if pos is not None:
        close_pos(float(bars[-1]["c"]), n - 1, "end")
    return trades


def evaluate_template(template: str, params: dict[str, Any] | None, symbol: str, tf: int,
                      bars: list[dict[str, float]], *, cost_overrides: dict[str, Any] | None = None,
                      ind: dict[str, list[float | None]] | None = None) -> dict[str, Any]:
    ind = ind or indicators(bars)
    sigs = scan_signals(template, params, bars, ind)
    trades = simulate_signals(sigs, bars, symbol, cost_overrides=cost_overrides)
    split_t = bars[int(len(bars) * 0.7)]["t"] if len(bars) >= 20 else bars[-1]["t"]
    train = [t for t in trades if t["entry_t"] <= split_t]
    test = [t for t in trades if t["entry_t"] > split_t]
    met = trade_stats(trades)
    met = {**met, "signals": len(sigs), "window_start": bars[0]["t"],
           "window_end": bars[-1]["t"]}
    return {"trades": trades, "metrics": met, "train": trade_stats(train),
            "test": trade_stats(test), "signals": len(sigs)}


def _objective(rep: dict[str, Any]) -> float:
    m, test = rep["metrics"], rep["test"]
    if int(test.get("n") or 0) < 4:
        return float(m.get("exp_r") or 0.0)
    return (0.20 * float(m.get("exp_r") or 0.0)
            + 0.35 * float(m.get("recent_exp_r") or 0.0)
            + 0.45 * float(test.get("exp_r") or 0.0))


def _qualifies(metrics: dict[str, Any], train: dict[str, Any], test: dict[str, Any]) -> bool:
    return bool(
        int(metrics.get("n") or 0) >= MIN_DISCOVERY_TRADES
        and float(metrics.get("exp_r") or 0.0) >= 0.06
        and float(metrics.get("profit_factor") or 0.0) >= 1.2
        and float(metrics.get("recent_exp_r") or 0.0) >= 0.0
        and int(train.get("n") or 0) >= 6 and float(train.get("exp_r") or 0.0) > 0.0
        and int(test.get("n") or 0) >= 4 and float(test.get("exp_r") or 0.0) > 0.0
    )


# ------------------------------------------------------------------ registry ---
def _empty_registry() -> dict[str, Any]:
    return {"schema": SCHEMA, "rotation": 0, "strategies": {}, "updated": 0.0}


def registry() -> dict[str, Any]:
    data = _read_json(registry_path(), _empty_registry())
    if not isinstance(data, dict):
        data = _empty_registry()
    if not isinstance(data.get("strategies"), dict):
        data["strategies"] = {}
    return data


def _save_registry(data: dict[str, Any]) -> None:
    data["schema"] = SCHEMA
    data["updated"] = time.time()
    _write_json(registry_path(), data)


def mode_name(template: str, symbol: str, tf: Any) -> str:
    sym = "".join(ch for ch in str(symbol).lower() if ch.isalnum()) or "market"
    return f"pa_{template}_{sym}_{_tf_label(tf)}"[:64]


def learned_entries() -> list[dict[str, Any]]:
    return list((registry().get("strategies") or {}).values())


def active_modes() -> tuple[str, ...]:
    return tuple(sorted(
        m for m, e in (registry().get("strategies") or {}).items()
        if isinstance(e, dict) and e.get("status") in ("learning", "library")
    ))


def is_learned_mode(mode: str) -> bool:
    return str(mode or "").startswith("pa_") and mode in (registry().get("strategies") or {})


def is_retired(mode: str) -> bool:
    e = (registry().get("strategies") or {}).get(str(mode or ""))
    return bool(e and e.get("status") == "retired")


def mode_params(mode: str) -> dict[str, Any] | None:
    e = (registry().get("strategies") or {}).get(str(mode or ""))
    if not isinstance(e, dict) or e.get("status") not in ("learning", "library"):
        return None
    return dict(e)


def set_card_id(mode: str, card_id: str) -> None:
    reg = registry()
    e = reg["strategies"].get(mode)
    if isinstance(e, dict) and e.get("card_id") != card_id:
        e["card_id"] = card_id
        _save_registry(reg)


def _strategy_entry(e: dict[str, Any]) -> dict[str, Any]:
    m = e.get("metrics") or {}
    tf = e.get("tf") or 0
    label = e.get("timeframe") or _tf_label(tf)
    title = e.get("title") or e.get("mode")
    rules = [TEMPLATE_RULES.get(e.get("template"), "Learned price-action pattern."),
             "Parameters: " + json.dumps(e.get("params") or {}, sort_keys=True),
             f"Symbol: {e.get('symbol')} · timeframe: {label}."]
    warnings = list(e.get("warnings") or [])
    status = e.get("status") or "learning"
    if status == "retired":
        warnings = ["Retired by the background study after recent results turned negative."] + warnings
    elif status == "watch":
        warnings = ["On watch: recent results are no longer positive. Not auto-traded until it passes again."] + warnings
    metrics = {
        "trades": int(m.get("n") or 0), "expectancy": float(m.get("avg_r") or 0.0),
        "avg_r": float(m.get("avg_r") or 0.0), "avg_rr": float(m.get("avg_rr") or 0.0),
        "win_rate": float(m.get("win_rate") or 0.0),
        "profit_factor": float(m.get("profit_factor") or 0.0),
        "total_r": float(m.get("total_r") or 0.0), "max_dd": float(m.get("max_dd") or 0.0),
        "recent_r": float(m.get("recent_exp_r") or 0.0), "timeframe": label,
    }
    live = e.get("live") or {}
    if live:
        metrics.update({
            "live_n": int(live.get("n") or 0), "live_avg_r": float(live.get("avg_r") or 0.0),
            "live_avg_rr": float(live.get("avg_rr") or 0.0),
            "live_recent_r": float(live.get("recent_r") or 0.0),
        })
    return {
        "mode": e["mode"], "title": title, "family": "market memory (price action)",
        "timeframe": label, "source": "tlbot market study (price bars only)",
        "source_type": "bot learned", "rules": rules,
        "why": ["Learned from price action on this market. Tested net of fees with a "
                "train/test split and re-tested by the background backtest every cycle."],
        "warnings": warnings, "status": "library" if status in ("library", "learning") else "library",
        "learned": True, "learned_status": status,
        "default_params": dict(e.get("params") or {}),
        "default_metrics": metrics, "metrics": dict(metrics),
        "params": dict(e.get("params") or {}),
        "default_train": dict(e.get("train") or {}), "default_test": dict(e.get("test") or {}),
        "card_id": e.get("card_id") or "",
        "active": status in ("library", "learning"),
    }


def refresh_registries() -> tuple[list[str], list[str]]:
    """Sync learned modes into the strategy/desk registries. Returns (added, removed)."""
    reg = registry()
    strategies = reg.get("strategies") or {}
    active = {m for m, e in strategies.items()
              if isinstance(e, dict) and e.get("status") in ("library", "learning")}
    try:
        from bot.models import SUPPORTED_STRATEGY_MODES
        for m in [m for m in list(SUPPORTED_STRATEGY_MODES) if str(m).startswith("pa_") and m not in active]:
            SUPPORTED_STRATEGY_MODES.discard(m)
        for m in active:
            SUPPORTED_STRATEGY_MODES.add(m)
    except Exception:  # noqa: BLE001
        pass
    try:
        from bot import desk_strategies as ds
        for m in [m for m in list(ds.STRATEGIES) if str(m).startswith("pa_") and m not in strategies]:
            ds.STRATEGIES.pop(m, None)
        for m, e in strategies.items():
            if isinstance(e, dict):
                ds.STRATEGIES[m] = _strategy_entry(e)
                ds.MODE_TIMEFRAMES[m] = int(e.get("tf") or 300)
    except Exception:  # noqa: BLE001
        pass
    with _reg_lock:
        prev = set(_registered)
        if not prev:
            added: list[str] = []
            removed: list[str] = []
        else:
            added = sorted(active - prev)
            removed = sorted(prev - active)
        _registered.clear()
        _registered.update(active)
    return added, removed


# -------------------------------------------------------------------- shadow ---
def _empty_shadow() -> dict[str, Any]:
    return {"schema": SCHEMA, "open": [], "resolved": []}


def _load_shadow() -> dict[str, Any]:
    data = _read_json(shadow_path(), _empty_shadow())
    if not isinstance(data, dict):
        data = _empty_shadow()
    data.setdefault("open", [])
    data.setdefault("resolved", [])
    return data


def _save_shadow(data: dict[str, Any]) -> None:
    data["schema"] = SCHEMA
    data["open"] = list(data.get("open") or [])[-300:]
    data["resolved"] = list(data.get("resolved") or [])[-800:]
    _write_json(shadow_path(), data)


def record_skip(user_id: Any, symbol: str, mode: str, tf: Any, side: Any, entry: Any,
                stop: Any, target: Any, atr: Any, ts: Any, reason: str = "") -> None:
    """Track a setup the brain skipped so its would-be outcome is still learned."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return
    try:
        entry = float(entry); side = int(side); ts = float(ts); tf = int(tf or 0)
    except (TypeError, ValueError):
        return
    if not (entry > 0 and side in (1, -1)):
        return
    atr_v = float(atr) if isinstance(atr, (int, float)) and math.isfinite(float(atr)) and float(atr) > 0 else entry * 0.002
    try:
        stop_v = float(stop)
    except (TypeError, ValueError):
        stop_v = 0.0
    if not (math.isfinite(stop_v) and side * (entry - stop_v) > 0):
        stop_v = entry - side * 1.2 * atr_v
    risk = abs(entry - stop_v)
    if not (risk > 0 and risk <= entry * 0.25):
        return
    try:
        tgt_v = float(target)
    except (TypeError, ValueError):
        tgt_v = 0.0
    if not (math.isfinite(tgt_v) and side * (tgt_v - entry) >= 0.8 * risk):
        tgt_v = entry + side * 2.0 * risk
    data = _load_shadow()
    window = max(tf * 1.5, 120.0)
    for c in data["open"]:
        if (c.get("user_id") == uid and c.get("symbol") == str(symbol).upper()
                and c.get("mode") == mode and int(c.get("tf") or 0) == tf
                and int(c.get("side") or 0) == side and abs(ts - float(c.get("ts") or 0)) < window):
            return
    data["open"].append({
        "id": f"{uid}:{symbol}:{mode}:{int(ts * 1000)}",
        "user_id": uid, "symbol": str(symbol).upper(), "mode": str(mode), "tf": tf,
        "side": side, "entry": entry, "stop": stop_v, "target": tgt_v,
        "risk": risk, "atr": atr_v, "ts": ts,
        "expires_at": ts + max(tf * 4.0, 3600.0),
        "cost": _cost_price(str(symbol), entry), "reason": str(reason)[:160],
    })
    _save_shadow(data)


def _resolve_candidate(c: dict[str, Any], exit_price: float, ts: float, reason: str) -> dict[str, Any]:
    side = int(c["side"])
    risk = max(float(c["risk"] or 0.0), 1e-12)
    entry = float(c["entry"])
    net_r = side * (float(exit_price) - entry) / risk - float(c.get("cost") or 0.0) / risk
    opened = float(c.get("ts") or ts)
    hour = time.gmtime(opened).tm_hour
    return {
        "id": c.get("id"), "user_id": int(c.get("user_id") or 0),
        "symbol": c.get("symbol"), "mode": c.get("mode"), "tf": int(c.get("tf") or 0),
        "side": side, "ts": opened, "resolved_ts": float(ts),
        "entry": entry, "exit": float(exit_price), "reason": reason,
        "r": net_r, "win": net_r > 0.0, "hour": hour, "block": hour // 4,
        "skip_reason": c.get("reason") or "",
    }


def note_price(symbol: str, price: float, ts: float) -> None:
    """Resolve open shadow candidates for one market against a live tick."""
    sym = str(symbol or "").upper()
    try:
        price = float(price); ts = float(ts)
    except (TypeError, ValueError):
        return
    if not (math.isfinite(price) and price > 0):
        return
    data = _load_shadow()
    if not data["open"]:
        return
    keep: list[dict[str, Any]] = []
    changed = False
    for c in data["open"]:
        if str(c.get("symbol") or "").upper() != sym:
            keep.append(c)
            continue
        side = int(c.get("side") or 0)
        stop = float(c.get("stop") or 0.0)
        target = float(c.get("target") or 0.0)
        if side * (price - stop) <= 0:
            data["resolved"].append(_resolve_candidate(c, stop, ts, "stop"))
            changed = True
        elif side * (price - target) >= 0:
            data["resolved"].append(_resolve_candidate(c, target, ts, "target"))
            changed = True
        elif ts >= float(c.get("expires_at") or 0.0):
            data["resolved"].append(_resolve_candidate(c, price, ts, "time"))
            changed = True
        else:
            keep.append(c)
    if changed:
        data["open"] = keep
        _save_shadow(data)


def resolve_with_bars(symbol: str, tf: int, bars: list[dict[str, float]]) -> int:
    """Resolve open shadow candidates from OHLC bars (stop checked before target)."""
    sym = str(symbol or "").upper()
    if not bars:
        return 0
    data = _load_shadow()
    if not data["open"]:
        return 0
    keep: list[dict[str, Any]] = []
    changed = 0
    for c in data["open"]:
        if str(c.get("symbol") or "").upper() != sym:
            keep.append(c)
            continue
        side = int(c.get("side") or 0)
        stop, target = float(c.get("stop") or 0.0), float(c.get("target") or 0.0)
        ts0 = float(c.get("ts") or 0.0)
        expires = float(c.get("expires_at") or 0.0)
        resolved = False
        last_bar = None
        for b in bars:
            if b["t"] + int(tf or 0) <= ts0:
                continue
            last_bar = b
            if side > 0:
                if b["l"] <= stop:
                    data["resolved"].append(_resolve_candidate(c, stop, b["t"], "stop"))
                    resolved = True; break
                if b["h"] >= target:
                    data["resolved"].append(_resolve_candidate(c, target, b["t"], "target"))
                    resolved = True; break
            else:
                if b["h"] >= stop:
                    data["resolved"].append(_resolve_candidate(c, stop, b["t"], "stop"))
                    resolved = True; break
                if b["l"] <= target:
                    data["resolved"].append(_resolve_candidate(c, target, b["t"], "target"))
                    resolved = True; break
            if b["t"] >= expires:
                data["resolved"].append(_resolve_candidate(c, b["c"], b["t"], "time"))
                resolved = True; break
        if resolved:
            changed += 1
        elif last_bar is not None and last_bar["t"] >= expires:
            data["resolved"].append(_resolve_candidate(c, last_bar["c"], last_bar["t"], "time"))
            changed += 1
        elif ts0 + max(int(tf or 0) * 4.0, 3600.0) < bars[-1]["t"] - max(int(tf or 0) * 4.0, 3600.0):
            data["resolved"].append(_resolve_candidate(c, bars[-1]["c"], bars[-1]["t"], "expired"))
            changed += 1
        else:
            keep.append(c)
    if changed:
        data["open"] = keep
        _save_shadow(data)
    return changed


def shadow_evidence(user_id: Any, symbol: str, mode: str) -> dict[str, Any]:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return {"n": 0, "wins": 0, "avg_r": 0.0, "recent_r": 0.0, "net_r": 0.0}
    rows = [r for r in _load_shadow().get("resolved", [])
            if int(r.get("user_id") or 0) == uid
            and str(r.get("symbol") or "").upper() == str(symbol or "").upper()
            and r.get("mode") == mode]
    rows.sort(key=lambda r: float(r.get("resolved_ts") or 0.0))
    rows = rows[-60:]
    if not rows:
        return {"n": 0, "wins": 0, "avg_r": 0.0, "recent_r": 0.0, "net_r": 0.0}
    rs = [float(r.get("r") or 0.0) for r in rows]
    tail = rs[-max(3, len(rs) // 2):]
    return {"n": len(rs), "wins": sum(1 for x in rs if x > 0),
            "avg_r": sum(rs) / len(rs), "recent_r": sum(tail) / len(tail),
            "net_r": sum(rs)}


def shadow_rows(user_id: Any, since: float = 0.0) -> list[dict[str, Any]]:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return []
    out: list[dict[str, Any]] = []
    for r in _load_shadow().get("resolved", []):
        if int(r.get("user_id") or 0) != uid:
            continue
        if float(r.get("resolved_ts") or 0.0) < since:
            continue
        rv = float(r.get("r") or 0.0)
        hour = int(r.get("hour") if r.get("hour") is not None else time.gmtime(float(r.get("ts") or 0)).tm_hour)
        out.append({
            "id": r.get("id"), "symbol": r.get("symbol"), "mode": r.get("mode"),
            "tf": int(r.get("tf") or 0), "side": int(r.get("side") or 0),
            "opened_at": float(r.get("ts") or 0.0), "closed_at": float(r.get("resolved_ts") or 0.0),
            "r": rv, "net": rv, "net_r": rv, "fees": 0.0, "win": rv > 0.0,
            "hour": hour, "block": hour // 4, "shadow": True,
            "exit_reason": f"shadow {r.get('reason') or ''}".strip(),
            "allout": 1, "executed": 0, "is_paper": 1,
        })
    return out


def shadow_totals(user_id: Any = None) -> dict[str, Any]:
    rows = _load_shadow().get("resolved", [])
    if user_id is not None:
        try:
            uid = int(user_id)
            rows = [r for r in rows if int(r.get("user_id") or 0) == uid]
        except (TypeError, ValueError):
            rows = []
    wins = sum(1 for r in rows if float(r.get("r") or 0.0) > 0)
    rs = [float(r.get("r") or 0.0) for r in rows]
    return {"n": len(rows), "wins": wins, "avg_r": (sum(rs) / len(rs)) if rs else 0.0,
            "net_r": sum(rs), "open": len(_load_shadow().get("open", []))}


# ---------------------------------------------------------------- reflection ---
def _empty_reflect() -> dict[str, Any]:
    return {"schema": SCHEMA, "users": {}}


def _load_reflect() -> dict[str, Any]:
    data = _read_json(reflection_path(), _empty_reflect())
    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        data = _empty_reflect()
    return data


def _save_reflect(data: dict[str, Any]) -> None:
    data["schema"] = SCHEMA
    _write_json(reflection_path(), data)


def _atr_at(bars: list[dict[str, float]], ind: dict[str, list[float | None]], i: int) -> float:
    if 0 <= i < len(ind["atr"]) and ind["atr"][i]:
        return float(ind["atr"][i])
    return 0.0


OPPOSITE_TARGET_R = 1.5
BIG_LOSS_R = -0.75
REFLECT_HISTORY_LIMIT = 2000
FLIP_FAIL_MIN = 2
FLIP_FAIL_AVG_R = -0.25
SLIPPAGE_BUFFER_MIN_R = 0.25
SLIPPAGE_PAUSE_R = 0.50


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _utc_hour(ts: Any) -> int:
    try:
        return int(time.gmtime(float(ts or 0.0)).tm_hour)
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _session_label(hour: Any) -> str:
    try:
        h = int(hour) % 24
    except (TypeError, ValueError):
        h = 0
    start = (h // 4) * 4
    return f"{start:02d}-{start + 4:02d} UTC"


def _market_type(symbol: Any) -> str:
    try:
        from bot.engine import _asset_class_for
        return str(_asset_class_for(str(symbol or "")) or "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


def _trade_account(trade: dict[str, Any]) -> str:
    """Execution scope of a trade: sim, demo, live (unknown for legacy rows)."""
    ctx = trade.get("context") if isinstance(trade.get("context"), dict) else {}
    edge = ctx.get("edge") if isinstance(ctx.get("edge"), dict) else {}
    raw = str(trade.get("account") or trade.get("account_scope") or edge.get("account") or "").strip().lower()
    if raw in ("paper", "simulation", "simulated"):
        raw = "sim"
    if raw in ("sim", "demo", "live"):
        return raw
    broker = str(trade.get("broker") or "").strip().lower()
    is_paper = bool(int(trade.get("is_paper") or 0)) if trade.get("is_paper") is not None else False
    executed = bool(int(trade.get("executed") or 0))
    if trade.get("allout"):
        if executed:
            return "demo" if is_paper else "live"
        return "sim"
    if executed:
        return "demo" if is_paper else "live"
    if is_paper or broker in ("crypto_paper", "paper", "sim", "simulation"):
        if broker in ("crypto_paper", "paper", "sim", "simulation") or not broker:
            return "sim"
        return "demo"
    if broker:
        return "live"
    return "unknown"


def _setup_label_of(trade: dict[str, Any]) -> str:
    raw = str(trade.get("setup_label") or trade.get("setup") or "").strip()
    if raw:
        return raw[:64]
    note = str(trade.get("note") or "")
    if str(trade.get("mode") or "") == "chart_setup" or "chart setup" in note.lower():
        match = re.search(r"chart setup\s+([^|]+)", note, flags=re.I)
        if match:
            return match.group(1).strip()[:64]
    return ""


def _flip_from_of(trade: dict[str, Any], side: int) -> int:
    for key in ("flip_from_side", "flipped_from_side", "flip_from"):
        raw = trade.get(key)
        try:
            val = int(raw or 0)
        except (TypeError, ValueError):
            val = 0
        if val in (-1, 1) and val != side:
            return val
    if "opposite-side flip" in str(trade.get("note") or "").lower():
        return -side if side in (-1, 1) else 0
    return 0


def _trade_stop_price(trade: dict[str, Any]) -> float:
    for key in ("stop_price", "initial_stop", "stop"):
        val = _num(trade.get(key), 0.0)
        if val > 0:
            return val
    return 0.0


def _risk_price_for(trade: dict[str, Any], entry: float, exit_px: float,
                    risk_unit: float, loss_r: float | None = None) -> float:
    stop = _trade_stop_price(trade)
    if stop > 0 and abs(entry - stop) > 0:
        return abs(entry - stop)
    risk_px = 0.0
    rm = _num(trade.get("risk_money"), 0.0)
    net_v = _num(trade.get("net"), 0.0)
    move = abs(exit_px - entry)
    if rm > 0 and move > 0 and net_v < 0:
        risk_px = rm * move / abs(net_v)
    if not (math.isfinite(risk_px) and risk_px > 0):
        lr = loss_r if loss_r is not None else _num(trade.get("r"), 0.0)
        risk_px = move / abs(lr) if abs(lr) >= 0.05 and move > 0 else 0.0
    if not (math.isfinite(risk_px) and risk_px > 0):
        risk_px = max(float(risk_unit or 0.0), entry * 0.002, 1e-9)
    return risk_px


def _measure_scan(bars: list[dict[str, float]], entry_i: int, exit_i: int, *,
                  opened: float, closed: float, tf_sec: float,
                  opp_bars: list[dict[str, float]] | None = None) -> tuple[list[dict[str, float]], bool]:
    """Bars to review after entry. Prefer 1m bars so same-bar reversals count."""
    if opp_bars:
        fine = _norm_bars(opp_bars)
        if fine:
            oi: int | None = None
            for j, b in enumerate(fine):
                if b["t"] <= opened + 1e-6:
                    oi = j
                else:
                    break
            if oi is not None and (opened - fine[oi]["t"]) <= 120.0:
                tf_s = max(60.0, float(tf_sec or 300.0))
                end_ts = max(closed + 13.0 * tf_s, opened + 25.0 * tf_s)
                scan = [b for b in fine if b["t"] >= fine[oi]["t"] and b["t"] <= end_ts + 1e-6]
                if scan:
                    return scan, True
    end_i = max(exit_i + 13, entry_i + 25)
    return bars[entry_i + 1:min(len(bars), end_i)], False


def _path_measure(scan: list[dict[str, float]], entry: float, path_side: int,
                  risk_px: float) -> dict[str, Any]:
    """Conservative stop-first result for one side from entry, target +1.5R."""
    stop_px = entry - path_side * risk_px
    target_px = entry + path_side * OPPOSITE_TARGET_R * risk_px
    mfe = 0.0
    hit_1r = hit_target = stopped = False
    bars_to = 0
    final_move_r = 0.0
    for k, b in enumerate(scan):
        try:
            hi, lo, cl = float(b["h"]), float(b["l"]), float(b["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if path_side > 0:
            if lo <= stop_px:
                stopped = True
                break
            mfe = max(mfe, (hi - entry) / risk_px)
            if mfe >= 1.0:
                hit_1r = True
            if hi >= target_px:
                hit_target = True
                bars_to = k + 1
                break
            final_move_r = (cl - entry) / risk_px
        else:
            if hi >= stop_px:
                stopped = True
                break
            mfe = max(mfe, (entry - lo) / risk_px)
            if mfe >= 1.0:
                hit_1r = True
            if lo <= target_px:
                hit_target = True
                bars_to = k + 1
                break
            final_move_r = (entry - cl) / risk_px
    if hit_target:
        out_r = OPPOSITE_TARGET_R
    elif stopped:
        out_r = -1.0
    elif scan:
        out_r = max(-1.0, min(OPPOSITE_TARGET_R, final_move_r))
    else:
        out_r = 0.0
    return {"r": out_r, "mfe": max(0.0, mfe), "hit_1r": hit_1r,
            "target_hit": hit_target, "stopped": stopped, "bars_to": bars_to,
            "stop_px": stop_px, "target_px": target_px}


def _opposite_side_measure(trade: dict[str, Any], bars: list[dict[str, float]], entry_i: int,
                           exit_i: int, side: int, entry: float, exit_px: float,
                           win: bool, r: float, risk_unit: float, *,
                           opp_bars: list[dict[str, float]] | None = None,
                           opened: float = 0.0, closed: float = 0.0, tf_sec: float = 300.0) -> dict[str, Any]:
    """What the other side would have done from the same entry after a loss."""
    out: dict[str, Any] = {
        "big_loss": False, "opposite_side": "", "opposite_r": None,
        "opposite_mfe_r": 0.0, "opposite_hit_1r": False,
        "opposite_target_hit": False, "opposite_stop_hit": False,
        "opposite_bars_to_target": 0, "opposite_stop_px": 0.0,
        "opposite_target_px": 0.0, "opposite_note": "", "opposite_review_tf": 0,
    }
    if win or side not in (1, -1):
        return out
    loss_r = _num(r, 0.0)
    if not loss_r:
        rm = _num(trade.get("risk_money"), 0.0)
        if rm > 0:
            loss_r = _num(trade.get("net"), 0.0) / rm
    big_loss = loss_r <= BIG_LOSS_R
    opp_side = -side
    opp_name = "LONG" if opp_side > 0 else "SHORT"
    risk_px = _risk_price_for(trade, entry, exit_px, risk_unit, loss_r)
    scan, used_1m = _measure_scan(bars, entry_i, exit_i, opened=opened or entry,
                                  closed=closed or opened, tf_sec=tf_sec, opp_bars=opp_bars)
    measured = _path_measure(scan, entry, opp_side, risk_px)
    mfe = measured["mfe"]
    hit_1r = measured["hit_1r"]
    hit_target = measured["target_hit"]
    stopped = measured["stopped"]
    bars_to = measured["bars_to"]
    stop_px = measured["stop_px"]
    target_px = measured["target_px"]
    if not scan:
        note = f"Opposite {opp_name} not measured yet: no bars after entry."
    elif hit_target:
        note = (f"Opposite {opp_name} from {entry:.6g} would hit +{OPPOSITE_TARGET_R:g}R at {target_px:.6g} "
                f"in {bars_to} bar(s), before its stop at {stop_px:.6g}.")
    elif stopped:
        if hit_1r:
            note = (f"Opposite {opp_name} reached +{mfe:.2f}R but stopped at {stop_px:.6g} "
                    f"before +{OPPOSITE_TARGET_R:g}R.")
        else:
            note = f"Opposite {opp_name} would have stopped at {stop_px:.6g} first."
    else:
        note = (f"Opposite {opp_name} reached +{max(0.0, mfe):.2f}R in the review window; "
                f"+{OPPOSITE_TARGET_R:g}R not hit yet.")
    if used_1m:
        note += " (1m review)"
    out.update({
        "big_loss": big_loss, "opposite_side": opp_name, "opposite_r": round(measured["r"], 3),
        "opposite_mfe_r": round(mfe, 3), "opposite_hit_1r": hit_1r,
        "opposite_target_hit": hit_target, "opposite_stop_hit": stopped,
        "opposite_bars_to_target": bars_to, "opposite_stop_px": round(stop_px, 8),
        "opposite_target_px": round(target_px, 8), "opposite_note": note,
        "opposite_review_tf": 60 if used_1m else int(tf_sec or 0),
    })
    return out


def reflect_trade(trade: dict[str, Any], bars: list[dict[str, float]], tf: int, now: float, *,
                  opp_bars: list[dict[str, float]] | None = None) -> dict[str, Any] | None:
    """Measure one closed trade against the bars around it. Never raises."""
    try:
        side = int(trade.get("side") or 0)
        entry = float(trade.get("entry") or 0.0)
        exit_px = float(trade.get("exit") or 0.0)
        opened = float(trade.get("opened_at") or trade.get("closed_at") or 0.0)
        closed = float(trade.get("closed_at") or opened)
        if side not in (1, -1) or entry <= 0 or exit_px <= 0 or not bars:
            return None
        # Bars that start after the entry cannot measure this trade (e.g. a
        # short 1m/spot history). Skip it instead of inventing a path.
        if float(bars[0].get("t", 0.0)) > opened + 1e-6:
            return None
        tf_sec = int(trade.get("tf") or tf or 300)
        ind = indicators(bars)
        # index of the bar that contains the entry
        entry_i = 0
        for j, b in enumerate(bars):
            if b["t"] <= opened + 1e-6:
                entry_i = j
            else:
                break
        exit_i = entry_i
        for j in range(entry_i, len(bars)):
            if bars[j]["t"] <= closed + 1e-6:
                exit_i = j
            else:
                break
        risk_unit = _atr_at(bars, ind, entry_i) or abs(entry - exit_px) or entry * 0.002
        risk_unit = max(risk_unit, 1e-9)
        stop_price = _trade_stop_price(trade)
        r = _num(trade.get("r"), 0.0)
        # Path measures use the real planned stop risk, not ATR, so 1R means
        # the same thing here as on the trade card and in the brain stats.
        risk_px = _risk_price_for(trade, entry, exit_px, risk_unit, r if r < 0 else None)
        max_fav = entry
        max_adv = entry
        for b in bars[entry_i:exit_i + 1]:
            if side > 0:
                max_fav = max(max_fav, b["h"])
                max_adv = min(max_adv, b["l"])
            else:
                max_fav = min(max_fav, b["l"])
                max_adv = max(max_adv, b["h"])
        mfe_r = max(0.0, side * (max_fav - entry) / risk_px)
        mae_r = max(0.0, side * (entry - max_adv) / risk_px)
        mfe_atr = side * (max_fav - entry) / risk_unit
        mae_atr = max(0.0, side * (entry - max_adv) / risk_unit)
        pullback = max(0.0, side * (entry - max_adv) / risk_unit)
        # How far the entry was from the recent 5-bar pullback: high chase means
        # an earlier signal or a resting limit would have got a better price.
        prior_bars = bars[max(0, entry_i - 5):entry_i]
        chase = 0.0
        if prior_bars:
            if side > 0:
                chase = max(0.0, (entry - min(b["l"] for b in prior_bars)) / risk_unit)
            else:
                chase = max(0.0, (max(b["h"] for b in prior_bars) - entry) / risk_unit)
        left_r = 0.0
        post = [b for b in bars[exit_i + 1:exit_i + 13]]
        if post:
            if side > 0:
                best_after = max(b["h"] for b in post)
                left_r = max(0.0, (best_after - exit_px) / risk_px)
            else:
                worst_after = min(b["l"] for b in post)
                left_r = max(0.0, (exit_px - worst_after) / risk_px)
        win = bool(_num(trade.get("net"), 0.0) > 0 or r > 0)
        opp = _opposite_side_measure(trade, bars, entry_i, exit_i, side, entry, exit_px,
                                     win, r, risk_unit, opp_bars=opp_bars, opened=opened,
                                     closed=closed, tf_sec=tf_sec)
        hour = _utc_hour(opened or closed)
        session = _session_label(hour)
        account = _trade_account(trade)
        market_type = _market_type(trade.get("symbol"))
        setup_label = _setup_label_of(trade)
        raw_context = trade.get("context") if isinstance(trade.get("context"), dict) else {}
        strategy_ctx = raw_context.get("strategy") if isinstance(raw_context.get("strategy"), dict) else {}
        market_ctx = raw_context.get("market") if isinstance(raw_context.get("market"), dict) else {}
        edge_ctx = raw_context.get("edge") if isinstance(raw_context.get("edge"), dict) else {}
        tp_bucket = str(market_ctx.get("tp_bucket") or "").strip().lower()
        rel_volume = _num(market_ctx.get("rel_volume"), float("nan"))
        rel_volume = round(rel_volume, 3) if math.isfinite(rel_volume) else None
        atr_ratio = _num(market_ctx.get("atr_ratio"), float("nan"))
        atr_ratio = round(atr_ratio, 3) if math.isfinite(atr_ratio) else None
        if not setup_label:
            setup_label = str(strategy_ctx.get("setup_label") or "")[:64]
        asset_class = str(market_ctx.get("asset_class") or market_type or "unknown")
        trend = str(market_ctx.get("trend") or raw_context.get("trend") or "unknown")
        volatility = str(market_ctx.get("volatility") or raw_context.get("volatility") or "unknown")
        if account == "unknown" and str(edge_ctx.get("account") or "").lower() in ("sim", "demo", "live"):
            account = str(edge_ctx.get("account")).lower()
        context: dict[str, Any] = {
            **(raw_context or {}),
            "version": int(raw_context.get("version") or 1),
            "source": str(raw_context.get("source") or ("entry" if raw_context else "trade_row")),
            "strategy": {
                "mode": str(trade.get("mode") or ""), "setup_label": setup_label,
                "tf": int(tf_sec or 0), "side": int(side or 0),
                "quality": round(_num(trade.get("quality"), 0.0), 4), **(strategy_ctx or {}),
            },
            "market": {
                **(market_ctx or {}), "session": session, "hour_utc": hour,
                "asset_class": asset_class, "trend": trend, "volatility": volatility,
            },
            "edge": {**(edge_ctx or {}), "account": account},
        }
        flip_from = _flip_from_of(trade, side)
        flip_shadow: dict[str, Any] = {
            "flip_from_side": 0, "flipped": False, "flip_original_side": "",
            "flip_original_r": None, "flip_original_mfe_r": 0.0,
            "flip_original_hit": False, "flip_original_note": "",
        }
        if flip_from in (-1, 1):
            scan, used_1m = _measure_scan(bars, entry_i, exit_i, opened=opened, closed=closed,
                                          tf_sec=tf_sec, opp_bars=opp_bars)
            skipped = _path_measure(scan, entry, flip_from, risk_px)
            skipped_name = "LONG" if flip_from > 0 else "SHORT"
            if skipped["target_hit"]:
                skipped_note = (f"Original {skipped_name} (skipped by flip) would have hit "
                                f"+{OPPOSITE_TARGET_R:g}R in {skipped['bars_to']} bar(s).")
            elif skipped["stopped"]:
                skipped_note = f"Original {skipped_name} (skipped by flip) would have stopped first."
            else:
                skipped_note = (f"Original {skipped_name} (skipped by flip) reached "
                                f"+{skipped['mfe']:.2f}R in the review window.")
            if used_1m:
                skipped_note += " (1m review)"
            flip_shadow = {
                "flip_from_side": flip_from, "flipped": True,
                "flip_original_side": skipped_name,
                "flip_original_r": round(skipped["r"], 3),
                "flip_original_mfe_r": round(skipped["mfe"], 3),
                "flip_original_hit": skipped["target_hit"],
                "flip_original_note": skipped_note,
            }
        exit_reason = str(trade.get("exit_reason") or "")
        is_stop_exit = any(word in exit_reason.lower() for word in ("stop", "slippage"))
        slippage_r = 0.0
        if is_stop_exit and stop_price > 0 and risk_px > 0:
            slippage_r = round(max(0.0, side * (stop_price - exit_px) / risk_px), 3)
        gave_back_win = bool(win and mfe_r >= 1.0 and (mfe_r - max(0.0, r)) >= 0.5)
        gave_back_loss = bool((not win) and mfe_r >= 0.5)
        could_risk_more = bool(win and mae_r <= 0.35 and (mfe_r >= 1.0 or r >= 1.0))
        overrun = bool(r < -1.05)
        needs_less_risk = bool((not win) and (gave_back_loss or overrun))
        return {
            **opp, **flip_shadow,
            "trade_id": trade.get("id"), "symbol": trade.get("symbol"),
            "mode": trade.get("mode"), "tf": tf_sec,
            "side": side, "entry": entry, "exit": exit_px,
            "opened_at": opened, "closed_at": closed, "r": r, "win": win,
            "account": account, "session": session, "hour_utc": hour,
            "asset_class": asset_class, "setup_label": setup_label,
            "trend": trend, "volatility": volatility, "context": context,
            "rel_volume": rel_volume, "atr_ratio": atr_ratio, "tp_bucket": tp_bucket,
            "stop_price": stop_price, "risk_px": round(risk_px, 8), "exit_reason": exit_reason,
            "is_stop_exit": is_stop_exit, "slippage_r": slippage_r,
            "measure_v": 2,
            "mfe_r": round(mfe_r, 3), "mae_r": round(mae_r, 3),
            "mfe_atr": round(mfe_atr, 3), "mae_atr": round(mae_atr, 3),
            "best_exit_r": round(mfe_r, 3),
            "inside_giveback_r": round(max(0.0, mfe_r - max(0.0, r)), 3),
            "left_on_table_r": round(left_r, 3),
            "continued_after_exit": left_r >= 0.25,
            "gave_back_win": gave_back_win, "gave_back_loss": gave_back_loss,
            "could_risk_more": could_risk_more, "needs_less_risk": needs_less_risk,
            "overrun": overrun, "fade": bool(gave_back_win or gave_back_loss),
            "max_pullback_atr": round(pullback, 3),
            "entry_chase_atr": round(chase, 3),
            "limit_atr_better": 0.25,
            "limit_would_fill": pullback >= 0.25,
            "bars_in_trade": max(1, exit_i - entry_i + 1),
            "reflected_at": float(now),
        }
    except Exception:  # noqa: BLE001
        return None


def _path_basis(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Rows measured with real stop risk (v2); fall back to old rows for mocks."""
    valid = [r for r in rows if int(r.get("measure_v") or 0) >= 2]
    if valid:
        return valid, "risk"
    legacy = [r for r in rows if "mfe_atr" in r]
    if legacy:
        return legacy, "risk"
    return list(rows), "legacy"


def _risk_fit_flags(r: dict[str, Any]) -> dict[str, Any]:
    """Per-trade risk-fit flags: spare room, gave back gains, overran risk."""
    rv = _num(r.get("r"), 0.0)
    win = bool(r.get("win") or rv > 0)
    mfe = max(0.0, _num(r.get("mfe_r"), 0.0))
    mae = max(0.0, _num(r.get("mae_r"), 0.0))
    gave_back_win = (bool(r.get("gave_back_win")) if "gave_back_win" in r else
                     bool(win and mfe >= 1.0 and (mfe - max(0.0, rv)) >= 0.5))
    gave_back_loss = (bool(r.get("gave_back_loss")) if "gave_back_loss" in r else
                      bool((not win) and mfe >= 0.5))
    could_more = (bool(r.get("could_risk_more")) if "could_risk_more" in r else
                  bool(win and mae <= 0.35 and (mfe >= 1.0 or rv >= 1.0)))
    overrun = bool(r.get("overrun")) if "overrun" in r else bool(rv < -1.05)
    needs_less = (bool(r.get("needs_less_risk")) if "needs_less_risk" in r else
                  bool((not win) and (gave_back_loss or overrun)))
    fade = bool(r.get("fade")) if "fade" in r else bool(gave_back_win or gave_back_loss)
    return {"win": win, "r": rv, "mfe": mfe, "mae": mae,
            "gave_back_win": gave_back_win, "gave_back_loss": gave_back_loss,
            "could_risk_more": could_more, "needs_less_risk": needs_less,
            "overrun": overrun, "fade": fade}


def _regime_target_scales(rows: list[dict[str, Any]]) -> tuple[dict[str, float], list[str]]:
    """Learn whether widened (hot) or shortened (quiet) targets worked.

    Reviews carry the volume/volatility bucket measured at entry. With enough
    reviewed trades in a bucket: winners that keep running after the exit ask
    for a wider target (1.15x); trades that fade before target ask for a
    shorter one (0.80x). The entry rule already picks wide or short; this
    corrects it from real outcomes instead of trusting the rule forever.
    """
    scales = {"hot": 1.0, "quiet": 1.0}
    notes: list[str] = []
    for bucket in ("hot", "quiet"):
        br = [r for r in rows if str(r.get("tp_bucket") or "").strip().lower() == bucket]
        if len(br) < 6:
            continue
        flags = [_risk_fit_flags(r) for r in br]
        wins = [r for r, f in zip(br, flags) if f["win"]]
        nw = len(wins)
        fade = sum(1 for f in flags if f["fade"]) / len(br)
        cont = (sum(1 for r in wins if r.get("continued_after_exit")) / nw) if nw else 0.0
        left = (sum(_num(r.get("left_on_table_r"), 0.0) for r in wins) / nw) if nw else 0.0
        if nw >= 2 and cont >= 0.60 and left >= 0.25:
            scales[bucket] = 1.15
            notes.append(f"{bucket} entries keep running after exit (target 1.15x)")
        elif fade >= 0.60:
            scales[bucket] = 0.80
            notes.append(f"{bucket} entries fade before target (target 0.80x)")
    return scales, notes


def build_exit_plan(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Turn reviewed trade paths into one exit + risk plan.

    Holds winners longer only when they keep running after the exit. Protects
    gains when winners fade or losers give back a real open profit. Risk size
    goes up only where winners had spare room, and down where trades gave back
    or overran the planned stop risk. Volume/volatility target buckets learn
    from their own outcomes too (regime_scales).
    """
    rows = [r for r in rows if isinstance(r, dict)]
    n = len(rows)
    out: dict[str, Any] = {
        "n": n, "target_scale": 1.0, "protect": False, "breakeven_at_r": 0.0,
        "trail_scale": 1.0, "risk_scale": 1.0, "risk_action": "same",
        "risk_more_share": 0.0, "risk_less_share": 0.0, "fade_share": 0.0,
        "continued_share": 0.0, "avg_left_wins_r": 0.0,
        "regime_scales": {"hot": 1.0, "quiet": 1.0},
        "reason": "not enough trade reviews yet",
    }
    if not rows:
        return out
    flags = [_risk_fit_flags(r) for r in rows]
    wins = [r for r, f in zip(rows, flags) if f["win"]]
    nw = len(wins)
    def _mean(xs: Iterable[float]) -> float:
        xs = list(xs)
        return sum(xs) / len(xs) if xs else 0.0
    left_wins = _mean(_num(r.get("left_on_table_r"), 0.0) for r in wins)
    continued = (sum(1 for r in wins if r.get("continued_after_exit")) / nw) if nw else 0.0
    more_share = sum(1 for f in flags if f["could_risk_more"]) / n
    less_share = sum(1 for f in flags if f["needs_less_risk"]) / n
    fade_share = sum(1 for f in flags if f["fade"]) / n
    avg_r = _mean(f["r"] for f in flags)
    scale = 1.0
    if n >= 5 and nw >= 5 and continued >= 0.60 and left_wins >= 0.25:
        scale = 1.15
    if n >= 8 and nw >= 8 and continued >= 0.70 and left_wins >= 0.60:
        scale = 1.25
    protect = bool(n >= 8 and fade_share >= 0.40)
    trail_scale = 0.80 if protect else (1.15 if scale > 1.0 else 1.0)
    risk_scale = 1.0
    risk_action = "same"
    if n >= 8:
        if less_share >= 0.40:
            risk_scale = 0.80 if less_share >= 0.55 else 0.85
            risk_action = "less"
        elif more_share >= 0.45 and less_share <= 0.25 and avg_r > 0.05:
            risk_scale = 1.20 if (more_share >= 0.60 and less_share <= 0.15) else 1.10
            risk_action = "more"
    regime_scales, regime_notes = _regime_target_scales(rows)
    out.update({
        "target_scale": round(scale, 3), "protect": protect,
        "breakeven_at_r": 0.5 if protect else 0.0, "trail_scale": round(trail_scale, 3),
        "risk_scale": round(risk_scale, 3), "risk_action": risk_action,
        "risk_more_share": round(more_share, 3), "risk_less_share": round(less_share, 3),
        "fade_share": round(fade_share, 3), "continued_share": round(continued, 3),
        "avg_left_wins_r": round(left_wins, 3), "regime_scales": regime_scales,
    })
    if n >= 8:
        parts: list[str] = []
        if risk_action == "more":
            parts.append(f"could risk more: {more_share * 100:.0f}% of trades had spare room "
                         f"and {less_share * 100:.0f}% gave back (risk {risk_scale:.2f}x)")
        elif risk_action == "less":
            parts.append(f"less risk better: {less_share * 100:.0f}% of trades gave back or overran "
                         f"(risk {risk_scale:.2f}x)")
        else:
            parts.append("risk size neutral")
        if protect:
            parts.append(f"protect: {fade_share * 100:.0f}% gave back gains "
                         f"(activate trail at +0.5R, lock +0.15R, trail {trail_scale:.2f}x)")
        elif scale > 1.0:
            parts.append(f"hold winners: {continued * 100:.0f}% kept running, {left_wins:+.2f}R left "
                         f"(target {scale:.2f}x, trail {trail_scale:.2f}x)")
        else:
            parts.append("hold winners: no clear extension yet")
        if regime_notes:
            parts.extend(regime_notes)
        out["reason"] = "; ".join(parts)
    return out


def reflection_summary(user_id: Any, symbol: str | None = None, mode: str | None = None,
                       account: str | None = None) -> dict[str, Any]:
    try:
        uid = str(int(user_id))
    except (TypeError, ValueError):
        return {"n": 0, "wins": 0, "target_scale": 1.0, "limit_fill_share": 0.0, "avg_left_r": 0.0}
    data = (_load_reflect().get("users") or {}).get(uid) or {}
    rows = list((data.get("trades") or {}).values())
    if symbol:
        rows = [r for r in rows if str(r.get("symbol") or "").upper() == str(symbol).upper()]
    if mode:
        rows = [r for r in rows if r.get("mode") == mode]
    if account:
        rows = [r for r in rows if _trade_account(r) == account]
    rows = [r for r in rows if isinstance(r, dict)]
    rows.sort(key=lambda r: float(r.get("closed_at") or 0.0))
    if not rows:
        return {"n": 0, "wins": 0, "target_scale": 1.0, "limit_fill_share": 0.0,
                "avg_left_r": 0.0, "avg_left_wins_r": 0.0, "continued_share": 0.0,
                "avg_pullback_atr": 0.0, "avg_mfe_r": 0.0, "avg_mae_r": 0.0,
                "avg_giveback_r": 0.0, "limit_atr_better": 0.0, "advice": "",
                "big_losses": 0, "big_losses_reviewed": 0, "opposite_hits": 0,
                "opposite_rate": 0.0, "opposite_avg_r": 0.0,
                "opposite_avg_mfe_r": 0.0, "opposite_lessons": [],
                "flips_reviewed": 0, "flip_wins": 0, "flip_avg_r": 0.0,
                "path_n": 0, "basis": "none", "exit_plan": build_exit_plan([]),
                "risk_advice": "", "risk_scale": 1.0}
    wins = [r for r in rows if r.get("win")]
    n = len(rows)
    nw = len(wins)
    basis, basis_kind = _path_basis(rows)
    nb = len(basis)
    basis_wins = [r for r in basis if r.get("win")]
    nw_basis = len(basis_wins)
    def _mean(xs: Iterable[float]) -> float:
        xs = list(xs)
        return sum(xs) / len(xs) if xs else 0.0
    # Path measures only use rows measured in true stop-risk R (v2), so old
    # ATR-unit rows cannot distort what the plan learns from.
    left_all = _mean(float(r.get("left_on_table_r") or 0.0) for r in basis)
    left_wins = _mean(float(r.get("left_on_table_r") or 0.0) for r in basis_wins)
    continued = (sum(1 for r in basis_wins if r.get("continued_after_exit")) / nw_basis) if nw_basis else 0.0
    pullback = _mean(float(r.get("max_pullback_atr") or 0.0) for r in basis)
    limit_fill = (sum(1 for r in basis if r.get("limit_would_fill")) / nb) if nb else 0.0
    mfe = _mean(float(r.get("mfe_r") or 0.0) for r in basis)
    mae = _mean(float(r.get("mae_r") or 0.0) for r in basis)
    giveback = _mean(float(r.get("inside_giveback_r") or 0.0) for r in basis_wins)
    chase = _mean(float(r.get("entry_chase_atr") or 0.0) for r in basis)
    big_rows = [r for r in rows
                if r.get("big_loss") or ((not r.get("win")) and _num(r.get("r"), 0.0) <= BIG_LOSS_R)]
    opp_rows = [r for r in big_rows if r.get("opposite_side") and r.get("opposite_r") is not None]
    opp_hits = sum(1 for r in opp_rows if r.get("opposite_target_hit"))
    opp_rate = (opp_hits / len(opp_rows)) if opp_rows else 0.0
    opp_avg_r = _mean(_num(r.get("opposite_r"), 0.0) for r in opp_rows)
    opp_avg_mfe = _mean(_num(r.get("opposite_mfe_r"), 0.0) for r in opp_rows)
    flip_rows = [r for r in rows if int(r.get("flip_from_side") or 0) in (-1, 1)]
    flip_wins = sum(1 for r in flip_rows if r.get("win") or _num(r.get("r"), 0.0) > 0)
    flip_avg_r = _mean(_num(r.get("r"), 0.0) for r in flip_rows)
    opp_lessons = [str(r.get("opposite_note") or "") for r in opp_rows
                   if str(r.get("opposite_note") or "").strip()][-3:]
    scale = 1.0
    if nb >= 5 and nw_basis >= 5 and continued >= 0.60 and left_wins >= 0.25:
        scale = 1.15
    if nb >= 8 and nw_basis >= 8 and continued >= 0.70 and left_wins >= 0.60:
        scale = 1.25
    limit_atr = 0.25 if (nb >= 5 and limit_fill >= 0.60 and pullback >= 0.30) else 0.0
    advice = ""
    if scale > 1.0:
        advice = (f"winners keep running after the exit ({continued * 100:.0f}% of wins, "
                  f"{left_wins:+.2f}R left): target widened to {scale:.2f}x")
    elif limit_atr > 0:
        advice = (f"a limit {limit_atr:.2f} ATR better would have filled on "
                  f"{limit_fill * 100:.0f}% of trades")
    elif nb >= 5:
        advice = "no clear exit or entry improvement yet"
    plan = build_exit_plan(basis)
    return {
        "n": n, "wins": nw, "target_scale": scale, "limit_fill_share": round(limit_fill, 3),
        "avg_left_r": round(left_all, 3), "avg_left_wins_r": round(left_wins, 3),
        "continued_share": round(continued, 3), "avg_pullback_atr": round(pullback, 3),
        "avg_mfe_r": round(mfe, 3), "avg_mae_r": round(mae, 3),
        "avg_giveback_r": round(giveback, 3), "avg_entry_chase_atr": round(chase, 3),
        "limit_atr_better": limit_atr,
        "big_losses": len(big_rows), "big_losses_reviewed": len(opp_rows),
        "opposite_hits": opp_hits, "opposite_rate": round(opp_rate, 3),
        "opposite_avg_r": round(opp_avg_r, 3), "opposite_avg_mfe_r": round(opp_avg_mfe, 3),
        "opposite_lessons": opp_lessons,
        "flips_reviewed": len(flip_rows), "flip_wins": flip_wins,
        "flip_avg_r": round(flip_avg_r, 3),
        "path_n": nb, "basis": basis_kind, "exit_plan": plan,
        "risk_advice": str(plan.get("reason") or ""), "risk_scale": float(plan.get("risk_scale") or 1.0),
        "advice": advice, "updated_at": max(float(r.get("reflected_at") or 0.0) for r in rows),
    }


def target_scale(user_id: Any, symbol: str, mode: str, tf: Any = None,
                 *, account: str | None = None) -> tuple[float, str]:
    """Evidence-gated profit-target multiplier from the win maximizer (1.0 = no change)."""
    try:
        s = reflection_summary(user_id, symbol=symbol, mode=mode, account=account)
        if int(s.get("n") or 0) < 8:
            s = reflection_summary(user_id, mode=mode, account=account)
        scale = float(s.get("target_scale") or 1.0)
        if scale > 1.0 and int(s.get("wins") or 0) >= 5:
            return min(1.25, scale), str(s.get("advice") or "")
    except Exception:  # noqa: BLE001
        pass
    return 1.0, ""


def exit_plan(user_id: Any, symbol: str, mode: str, tf: Any = None, *,
              account: str | None = None, setup_label: str | None = None,
              hour: int | None = None, opened_at: float | None = None,
              now: float | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Best evidence-scoped exit + risk plan for one setup.

    Scope falls back from exact (symbol, mode, tf, setup, session) to broader
    pools when the exact pool has too few reviews. Only true-risk v2 rows feed
    the plan; old ATR-unit rows are ignored once new reviews exist.
    """
    out = build_exit_plan([])
    out.update({"scope": "", "basis": "none", "evidence_account": account or "all",
                "evidence_session": "", "evidence_n": 0})
    try:
        if rows is None:
            uid = str(int(user_id))
            data = (_load_reflect().get("users") or {}).get(uid) or {}
            rows = [r for r in (data.get("trades") or {}).values() if isinstance(r, dict)]
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            return out
        now_ts = float(now if now is not None else time.time())
        cur_hour = int(hour) if hour is not None else _utc_hour(opened_at or now_ts)
        cur_session = _session_label(cur_hour)
        want_symbol = str(symbol or "").upper()
        want_mode = str(mode or "")
        want_label = str(setup_label or "").strip().lower()
        want_market = _market_type(symbol)

        def _pick(use_tf: bool, use_session: bool, use_label: bool) -> list[dict[str, Any]]:
            picked: list[dict[str, Any]] = []
            for r in rows:
                if want_symbol and str(r.get("symbol") or "").upper() != want_symbol:
                    continue
                if want_mode and str(r.get("mode") or "") != want_mode:
                    continue
                row_acct = _trade_account(r)
                if account and row_acct != "unknown" and row_acct != account:
                    continue
                if use_label and want_label:
                    row_label = _setup_label_of(r)
                    if row_label and row_label.lower() != want_label:
                        continue
                if use_session and _row_has_time_scope(r) and _row_session(r) != cur_session:
                    continue
                row_market = str(r.get("asset_class") or r.get("market_type") or "").strip().lower()
                if row_market and want_market != "unknown" and row_market != want_market:
                    continue
                if use_tf and tf:
                    try:
                        if int(r.get("tf") or 0) != int(tf):
                            continue
                    except (TypeError, ValueError):
                        continue
                picked.append(r)
            return picked

        candidates: list[tuple[list[dict[str, Any]], str, bool]] = []
        if tf:
            if want_label:
                candidates.append((_pick(True, True, True),
                                   f"{want_symbol} {want_mode} {int(tf)}s {want_label} {cur_session}", True))
            candidates.append((_pick(True, False, True),
                               f"{want_symbol} {want_mode} {int(tf)}s" + (f" {want_label}" if want_label else ""), False))
        candidates.append((_pick(False, False, True),
                           f"{want_symbol} {want_mode}" + (f" {want_label}" if want_label else ""), False))
        candidates.append((_pick(False, False, False), f"{want_symbol} {want_mode}", False))
        chosen, scope_label, used_session = [], "", False
        largest = ([], "", False)
        for pool, label, sess in candidates:
            if len(pool) > len(largest[0]):
                largest = (pool, label, sess)
            if len(pool) >= 8:
                chosen, scope_label, used_session = pool, label, sess
                break
        if not chosen:
            chosen, scope_label, used_session = largest
        plan_rows, basis = _path_basis(chosen)
        plan = build_exit_plan(plan_rows)
        plan.update({
            "scope": scope_label, "basis": basis, "evidence_account": account or "all",
            "evidence_session": cur_session if used_session else "", "evidence_n": len(chosen),
        })
        if int(plan.get("n") or 0) < 8 and len(chosen) > len(plan_rows):
            plan["reason"] = (f"collecting true-risk reviews ({len(plan_rows)}/{8}); "
                              f"old-format rows ignored")
        return plan
    except Exception:  # noqa: BLE001
        return out


def apply_exit_plan(plan: dict[str, Any] | None, *, side: int, entry: float, stop: float,
                    target: float | None = None, trail: float = 0.0,
                    activate: float = 0.0, lock: float = 0.0) -> dict[str, Any]:
    """Apply one learned exit plan to bracket/trailing numbers (pure helper)."""
    out: dict[str, Any] = {
        "target": target, "trail": float(trail or 0.0), "activate": float(activate or 0.0),
        "lock": float(lock or 0.0), "target_scale": 1.0, "trail_scale": 1.0,
        "protect": False, "changed": False,
    }
    try:
        s = 1 if int(side) > 0 else (-1 if int(side) < 0 else 0)
        if not isinstance(plan, dict) or int(plan.get("n") or 0) < 8 or s == 0:
            return out
        px = float(entry or 0.0)
        stop_px = float(stop or 0.0)
        if not (math.isfinite(px) and px > 0):
            return out
        ts = max(1.0, min(1.25, _num(plan.get("target_scale"), 1.0)))
        trs = max(0.70, min(1.25, _num(plan.get("trail_scale"), 1.0)))
        protect = bool(plan.get("protect"))
        if target is not None and ts > 1.0 and math.isfinite(float(target)) and float(target) != px:
            out["target"] = px + s * abs(float(target) - px) * ts
            out["target_scale"] = round(ts, 3)
        if out["trail"] > 0 and abs(trs - 1.0) > 1e-9:
            out["trail"] = out["trail"] * trs
            out["trail_scale"] = round(trs, 3)
        risk = abs(px - stop_px) if stop_px > 0 else 0.0
        if protect and risk > 0:
            be_r = max(0.0, _num(plan.get("breakeven_at_r"), 0.5))
            be_dist = be_r * risk
            if out["activate"] <= 0 or out["activate"] > be_dist:
                out["activate"] = be_dist
            out["lock"] = max(out["lock"], 0.15 * risk)
            out["protect"] = True
        out["changed"] = bool(
            out["target"] != target or abs(out["trail"] - float(trail or 0.0)) > 1e-12
            or abs(out["activate"] - float(activate or 0.0)) > 1e-12
            or abs(out["lock"] - float(lock or 0.0)) > 1e-12
        )
    except Exception:  # noqa: BLE001
        return out
    return out


def _row_session(r: dict[str, Any]) -> str:
    raw = str(r.get("session") or "").strip()
    if raw:
        return raw
    if r.get("hour_utc") is not None:
        return _session_label(r.get("hour_utc"))
    if r.get("hour") is not None:
        try:
            return _session_label(int(r.get("hour")) % 24)
        except (TypeError, ValueError):
            pass
    if r.get("block") is not None:
        try:
            return _session_label((int(r.get("block")) * 4) % 24)
        except (TypeError, ValueError):
            pass
    ts = r.get("opened_at") or r.get("closed_at") or 0.0
    return _session_label(_utc_hour(ts)) if ts else ""


def _row_has_time_scope(r: dict[str, Any]) -> bool:
    return any(k in r for k in ("session", "hour_utc", "hour", "block"))


def opposite_side_plan(user_id: Any, symbol: str, mode: str, side: int, tf: Any = None,
                       *, now: float | None = None, account: str | None = None,
                       setup_label: str | None = None, hour: int | None = None) -> dict[str, Any]:
    """Big-loss opposite-side evidence for one setup side.

    Evidence is split by account (sim/demo/live), chart setup label, market
    type and 4h UTC session. Old trades do not expire. A flip that keeps
    losing is reverted. action="flip" enters the other side next time;
    action="trim" cuts risk while the pattern is forming.
    """
    out: dict[str, Any] = {"action": "", "flip": False, "side": int(side or 0),
                           "n": 0, "hits": 0, "rate": 0.0, "avg_opp_r": 0.0,
                           "avg_opp_mfe_r": 0.0, "reason": "", "reverted": False,
                           "flip_n": 0, "flip_wins": 0, "flip_avg_r": 0.0,
                           "evidence_session": ""}
    try:
        if int(side or 0) not in (-1, 1):
            return out
        uid = str(int(user_id))
        data = (_load_reflect().get("users") or {}).get(uid) or {}
        rows = [r for r in (data.get("trades") or {}).values() if isinstance(r, dict)]
        now_ts = float(now if now is not None else time.time())
        cur_hour = int(hour) if hour is not None else _utc_hour(now_ts)
        cur_session = _session_label(cur_hour)
        want_symbol = str(symbol or "").upper()
        want_mode = str(mode or "")
        want_label = str(setup_label or "").strip().lower()
        want_market = _market_type(symbol)

        def _scope(use_tf: bool) -> list[dict[str, Any]]:
            picked: list[dict[str, Any]] = []
            for r in rows:
                if str(r.get("symbol") or "").upper() != want_symbol:
                    continue
                if str(r.get("mode") or "") != want_mode:
                    continue
                row_acct = _trade_account(r)
                if account and row_acct != "unknown" and row_acct != account:
                    continue
                row_label = _setup_label_of(r)
                if want_label and row_label and row_label.lower() != want_label:
                    continue
                if _row_has_time_scope(r) and _row_session(r) != cur_session:
                    continue
                row_market = str(r.get("asset_class") or r.get("market_type") or "").strip().lower()
                if row_market and want_market != "unknown" and row_market != want_market:
                    continue
                if use_tf and tf:
                    try:
                        if int(r.get("tf") or 0) != int(tf):
                            continue
                    except (TypeError, ValueError):
                        continue
                picked.append(r)
            return picked

        def _flip_rows(use_tf: bool) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for r in _scope(use_tf):
                ff = int(r.get("flip_from_side") or 0)
                if ff not in (-1, 1):
                    ff = _flip_from_of(r, int(r.get("side") or 0))
                if ff == int(side):
                    found.append(r)
            found.sort(key=lambda x: _num(x.get("closed_at") or x.get("reflected_at"), 0.0))
            return found

        flip_rows = _flip_rows(True)
        if not flip_rows and tf:
            flip_rows = _flip_rows(False)
        recent_flips = flip_rows[-5:]
        if len(recent_flips) >= FLIP_FAIL_MIN:
            fw = sum(1 for r in recent_flips
                     if r.get("win") or _num(r.get("r"), 0.0) > 0)
            favg = sum(_num(r.get("r"), 0.0) for r in recent_flips) / len(recent_flips)
            out.update({"flip_n": len(recent_flips), "flip_wins": fw,
                        "flip_avg_r": round(favg, 3), "evidence_session": cur_session})
            if (fw / len(recent_flips)) < 0.5 or favg <= FLIP_FAIL_AVG_R:
                out.update({"reverted": True,
                            "reason": (f"flip failed: {fw}/{len(recent_flips)} wins, "
                                       f"avg {favg:+.2f}R; reverted to the original side")})
                return out

        def _loss_rows(use_tf: bool) -> list[dict[str, Any]]:
            picked: list[dict[str, Any]] = []
            for r in _scope(use_tf):
                if int(r.get("side") or 0) != int(side):
                    continue
                if not r.get("opposite_side") or r.get("opposite_r") is None:
                    continue
                if not (r.get("big_loss") or ((not r.get("win")) and _num(r.get("r"), 0.0) <= BIG_LOSS_R)):
                    continue
                picked.append(r)
            return picked

        picked = _loss_rows(True)
        if len(picked) < 2 and tf:
            picked = _loss_rows(False)
        n = len(picked)
        hits = sum(1 for r in picked if r.get("opposite_target_hit"))
        rate = (hits / n) if n else 0.0
        avg_r = sum(_num(r.get("opposite_r"), 0.0) for r in picked) / n if n else 0.0
        avg_mfe = sum(_num(r.get("opposite_mfe_r"), 0.0) for r in picked) / n if n else 0.0
        out.update({"n": n, "hits": hits, "rate": round(rate, 3),
                    "avg_opp_r": round(avg_r, 3), "avg_opp_mfe_r": round(avg_mfe, 3),
                    "evidence_session": cur_session})
        if n >= 4 and rate >= 0.65 and avg_r >= 0.5 and avg_mfe >= 1.0:
            out.update({"action": "flip", "flip": True, "side": -int(side),
                        "reason": (f"opposite side won {hits}/{n} big losses "
                                   f"({cur_session}, avg {avg_r:+.2f}R)")})
        elif n >= 2 and rate >= 0.5 and avg_mfe >= 0.75:
            out.update({"action": "trim",
                        "reason": (f"opposite side won {hits}/{n} big losses "
                                   f"({cur_session}): risk cut")})
    except Exception:  # noqa: BLE001
        return out
    return out


def same_day_big_loss_plan(user_id: Any, symbol: str, mode: str, side: int, tf: Any = None,
                           *, account: str | None = None, setup_label: str | None = None,
                           now: float | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Stop new trades on a setup side for the rest of the trading day after one big loss."""
    out: dict[str, Any] = {"action": "", "active": False, "n": 0, "loss_r": 0.0,
                           "until": 0.0, "reason": ""}
    try:
        from bot import trading_day
        if int(side or 0) not in (-1, 1):
            return out
        now_ts = float(now if now is not None else time.time())
        day_start = float(trading_day.day_start_ts(now_ts))
        until = float(trading_day.next_reset_ts(now_ts))
        if rows is None:
            uid = str(int(user_id))
            data = (_load_reflect().get("users") or {}).get(uid) or {}
            rows = [r for r in (data.get("trades") or {}).values() if isinstance(r, dict)]
        want_symbol = str(symbol or "").upper()
        want_mode = str(mode or "")
        want_label = str(setup_label or "").strip().lower()
        found: list[float] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("symbol") or "").upper() != want_symbol:
                continue
            if str(r.get("mode") or "") != want_mode:
                continue
            if int(r.get("side") or 0) != int(side):
                continue
            if tf:
                try:
                    row_tf = int(r.get("tf") or 0)
                    if row_tf and row_tf != int(tf):
                        continue
                except (TypeError, ValueError):
                    pass
            row_acct = _trade_account(r)
            if account and row_acct != "unknown" and row_acct != account:
                continue
            row_label = _setup_label_of(r)
            if want_label and row_label and row_label.lower() != want_label:
                continue
            closed = _num(r.get("closed_at") or r.get("opened_at"), 0.0)
            if closed < day_start or closed > now_ts + 60.0:
                continue
            if r.get("win"):
                continue
            rv = _num(r.get("r"), 0.0)
            if not rv:
                risk = _num(r.get("risk_money"), 0.0)
                if risk > 0:
                    rv = _num(r.get("net"), 0.0) / risk
            if not rv and r.get("big_loss"):
                rv = -1.0
            if rv > BIG_LOSS_R:
                continue
            found.append(rv)
        if found:
            worst = min(found)
            out.update({"action": "cooldown", "active": True, "n": len(found),
                        "loss_r": round(worst, 3), "until": until,
                        "reason": (f"same-day cooldown: {want_symbol} {want_mode} "
                                   f"{'LONG' if side > 0 else 'SHORT'} had a big loss "
                                   f"({worst:+.2f}R) today; resume next trading day")})
    except Exception:  # noqa: BLE001
        return out
    return out


def _is_stop_exit_row(r: dict[str, Any]) -> bool:
    if r.get("is_stop_exit"):
        return True
    reason = str(r.get("exit_reason") or "").lower()
    return any(word in reason for word in ("stop", "slippage"))


def trade_slippage_r(trade: dict[str, Any]) -> float:
    """Adverse stop-fill slippage in R; 0 when the stop filled at plan or not a stop."""
    if "slippage_r" in trade and trade.get("slippage_r") is not None:
        return max(0.0, _num(trade.get("slippage_r"), 0.0))
    if not _is_stop_exit_row(trade):
        return 0.0
    side = int(trade.get("side") or 0)
    entry = _num(trade.get("entry"), 0.0)
    exit_px = _num(trade.get("exit"), 0.0)
    stop = _trade_stop_price(trade)
    if side not in (-1, 1) or entry <= 0 or exit_px <= 0 or stop <= 0:
        return 0.0
    risk_px = _risk_price_for(trade, entry, exit_px, 0.0, _num(trade.get("r"), 0.0))
    if risk_px <= 0:
        return 0.0
    return round(max(0.0, side * (stop - exit_px) / risk_px), 3)


def slippage_plan(user_id: Any, symbol: str, account: str | None = None, *,
                  now: float | None = None, hour: int | None = None,
                  rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Recent stop-fill slippage for this market and session.

    Bad slippage pauses new entries; mild slippage adds a stop buffer.
    """
    out: dict[str, Any] = {"action": "", "buffer_r": 0.0, "n": 0,
                           "avg_slip_r": 0.0, "worse_share": 0.0,
                           "session": "", "reason": ""}
    try:
        now_ts = float(now if now is not None else time.time())
        cur_hour = int(hour) if hour is not None else _utc_hour(now_ts)
        cur_session = _session_label(cur_hour)
        if rows is None:
            uid = str(int(user_id))
            data = (_load_reflect().get("users") or {}).get(uid) or {}
            rows = [r for r in (data.get("trades") or {}).values() if isinstance(r, dict)]
        want_symbol = str(symbol or "").upper()
        vals: list[float] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("symbol") or "").upper() != want_symbol:
                continue
            row_acct = _trade_account(r)
            if account and row_acct != "unknown" and row_acct != account:
                continue
            if _row_has_time_scope(r) and _row_session(r) != cur_session:
                continue
            if not _is_stop_exit_row(r) and _num(r.get("slippage_r"), 0.0) <= 0:
                continue
            has_data = ("slippage_r" in r) or _trade_stop_price(r) > 0
            if not has_data:
                continue
            vals.append(trade_slippage_r(r))
        n = len(vals)
        avg = (sum(vals) / n) if n else 0.0
        worse = (sum(1 for v in vals if v > 0.05) / n) if n else 0.0
        out.update({"n": n, "avg_slip_r": round(avg, 3),
                    "worse_share": round(worse, 3), "session": cur_session})
        if n >= 3 and (avg >= SLIPPAGE_PAUSE_R or (worse >= 0.67 and avg >= 0.35)):
            out.update({"action": "pause",
                        "reason": (f"slippage pause: {n} stops in {cur_session} filled "
                                   f"{avg:+.2f}R worse on average")})
        elif n >= 2 and avg >= SLIPPAGE_BUFFER_MIN_R:
            buf = min(0.5, max(0.15, round(avg + 0.10, 2)))
            out.update({"action": "buffer", "buffer_r": buf,
                        "reason": (f"slippage buffer +{buf:.2f}R: {n} stops in {cur_session} "
                                   f"filled {avg:+.2f}R worse on average")})
    except Exception:  # noqa: BLE001
        return out
    return out


def loss_review_text(user_id: Any, symbol: str | None = None, account: str | None = None) -> str:
    """Plain-text loss study for /losses and /review: lessons, flips and slippage."""
    try:
        uid = str(int(user_id))
    except (TypeError, ValueError):
        return "No loss study yet."
    data = (_load_reflect().get("users") or {}).get(uid) or {}
    rows = [r for r in (data.get("trades") or {}).values() if isinstance(r, dict)]
    if symbol:
        rows = [r for r in rows if str(r.get("symbol") or "").upper() == str(symbol).upper()]
    if account:
        rows = [r for r in rows if _trade_account(r) == account]
    if not rows:
        scope = f" {symbol.upper()}" if symbol else ""
        return (f"No closed-trade study for{scope or ' this account'} yet. "
                "The background study reviews trades every cycle.")
    lines = ["Loss review" + (f" · {symbol.upper()}" if symbol else "")]
    accounts = sorted({_trade_account(r) for r in rows}, key=lambda a: ("sim", "demo", "live").index(a) if a in ("sim", "demo", "live") else 9)
    for acct in accounts:
        acct_rows = [r for r in rows if _trade_account(r) == acct]
        big = [r for r in acct_rows if r.get("big_loss") or ((not r.get("win")) and _num(r.get("r"), 0.0) <= BIG_LOSS_R)]
        reviewed = [r for r in big if r.get("opposite_side") and r.get("opposite_r") is not None]
        hits = sum(1 for r in reviewed if r.get("opposite_target_hit"))
        avg_r = (sum(_num(r.get("opposite_r"), 0.0) for r in reviewed) / len(reviewed)) if reviewed else 0.0
        label = acct.upper() if acct != "unknown" else "OTHER"
        if reviewed:
            lines.append(f"{label}: {len(big)} big losses, other side hit +{OPPOSITE_TARGET_R:g}R "
                         f"in {hits}/{len(reviewed)} ({hits / len(reviewed) * 100:.0f}%), avg {avg_r:+.2f}R")
        else:
            lines.append(f"{label}: {len(big)} big losses, opposite-side study still collecting")
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for r in big:
            key = (str(r.get("symbol") or "").upper(), str(r.get("mode") or ""),
                   _setup_label_of(r), int(r.get("tf") or 0), int(r.get("side") or 0))
            groups.setdefault(key, []).append(r)
        shown = 0
        for key, grp in sorted(groups.items(), key=lambda kv: -max(_num(x.get("closed_at"), 0.0) for x in kv[1])):
            if shown >= 8:
                break
            shown += 1
            grp.sort(key=lambda x: _num(x.get("closed_at") or x.get("reflected_at"), 0.0))
            sym, mode, lab, tfv, sd = key
            last_ts = _num(grp[-1].get("closed_at") or grp[-1].get("reflected_at"), 0.0)
            plan = opposite_side_plan(user_id, sym, mode, sd, tfv or None, now=last_ts or None,
                                      account=acct if acct != "unknown" else None,
                                      setup_label=lab or None)
            name = f"{sym} {lab or mode}" + (f" {tfv // 60}m" if tfv >= 60 and tfv % 60 == 0 else "")
            side_txt = "LONG" if sd > 0 else "SHORT"
            if plan.get("reverted"):
                status = f"flip REVERTED ({plan.get('reason')})"
            elif plan.get("action") == "flip":
                status = f"FLIP to {'SHORT' if sd > 0 else 'LONG'} ({plan.get('reason')})"
            elif plan.get("action") == "trim":
                status = f"TRIM risk ({plan.get('reason')})"
            else:
                status = "watching"
            lines.append(f"• {name} {side_txt}: {len(grp)} big loss(es) · {status}")
            note = str(grp[-1].get("opposite_note") or "").strip()
            if note:
                lines.append("  " + note[:160])
        for sym in sorted({str(r.get("symbol") or "").upper() for r in acct_rows}):
            sym_rows = [r for r in acct_rows if str(r.get("symbol") or "").upper() == sym]
            last_ts = max(_num(r.get("closed_at") or r.get("reflected_at"), 0.0) for r in sym_rows)
            slip = slippage_plan(user_id, sym, acct if acct != "unknown" else None,
                                 rows=acct_rows, now=last_ts or None,
                                 hour=_utc_hour(last_ts) if last_ts else None)
            if slip.get("action"):
                lines.append(f"Slippage {sym}: {slip.get('reason')}")
            elif int(slip.get("n") or 0) > 0 and float(slip.get("avg_slip_r") or 0.0) > 0:
                lines.append(f"Slippage {sym}: {int(slip['n'])} stop(s) in {slip.get('session')} "
                             f"filled {float(slip['avg_slip_r']):+.2f}R worse on average")
            risk_plan = reflection_summary(user_id, symbol=sym,
                                           account=acct if acct != "unknown" else None).get("exit_plan") or {}
            if int(risk_plan.get("n") or 0) >= 8:
                lines.append(f"Risk/exit {sym}: {risk_plan.get('reason')}")
    lines.append("Use /review XAUUSD to filter one market. /losses shows all markets.")
    return "\n".join(lines)[:3800]


def reflection_text(user_id: Any, account: str | None = None) -> str:
    s = reflection_summary(user_id, account=account)
    reviewed = int(s.get("big_losses_reviewed") or 0)
    if int(s.get("n") or 0) < 3 and reviewed <= 0:
        return ""
    parts: list[str] = []
    if int(s.get("n") or 0) >= 3:
        bits = []
        if s.get("wins"):
            bits.append(f"{s['wins']}/{s['n']} wins left {float(s.get('avg_left_wins_r') or 0.0):+.2f}R "
                        f"after exit ({float(s.get('continued_share') or 0.0) * 100:.0f}% kept running)")
        bits.append(f"better entry pullback {float(s.get('avg_pullback_atr') or 0.0):.2f} ATR "
                    f"(limit fill {float(s.get('limit_fill_share') or 0.0) * 100:.0f}%"
                    f", entry chase {float(s.get('avg_entry_chase_atr') or 0.0):.2f} ATR)")
        if s.get("target_scale", 1.0) > 1.0:
            bits.append(f"target scale {s['target_scale']:.2f}x")
        parts.append("Wins study: " + "; ".join(bits) + ".")
    if reviewed > 0:
        hits = int(s.get("opposite_hits") or 0)
        rate = float(s.get("opposite_rate") or 0.0) * 100.0
        line = (f"Big-loss opposite-side study: {reviewed} reviewed, the other side would hit "
                f"+{OPPOSITE_TARGET_R:g}R in {hits}/{reviewed} ({rate:.0f}%), "
                f"avg {float(s.get('opposite_avg_r') or 0.0):+.2f}R")
        lessons = s.get("opposite_lessons") or []
        if lessons:
            line += f". Latest: {lessons[-1]}"
        parts.append(line + ".")
    if int(s.get("flips_reviewed") or 0) > 0:
        parts.append(f"Flip check: {int(s.get('flip_wins') or 0)}/{int(s.get('flips_reviewed') or 0)} "
                     f"flipped trades won, avg {float(s.get('flip_avg_r') or 0.0):+.2f}R.")
    ep = s.get("exit_plan") or {}
    if isinstance(ep, dict) and int(ep.get("n") or 0) >= 8:
        parts.append(f"Risk/exit plan: {ep.get('reason')}.")
    return " ".join(parts)


def reflect_cycle(store: Any = None, fetch_fn: Callable[..., Any] | None = None,
                  now: float | None = None) -> dict[str, Any]:
    """Review recent closed trades the bot has not studied yet."""
    now_ts = float(now if now is not None else time.time())
    out: dict[str, Any] = {"reviewed": 0, "errors": []}
    if store is None:
        return out
    try:
        from bot import live_validation
        from bot.brain import Brain
        uids = live_validation._user_ids(store)
    except Exception:  # noqa: BLE001
        return out
    data = _load_reflect()
    changed = False
    for uid in uids:
        try:
            brain = Brain.for_store(store)
            trades = brain.trades(int(uid))
        except Exception:  # noqa: BLE001
            continue
        user = data["users"].setdefault(str(uid), {"trades": {}, "updated": 0.0})
        seen = user.setdefault("trades", {})
        pending = [t for t in trades
                   if str(t.get("id")) not in seen and t.get("entry") and t.get("exit")]
        pending.sort(key=lambda t: float(t.get("closed_at") or 0.0))
        by_pair: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for t in pending:
            tf = int(t.get("tf") or 0) or 300
            by_pair.setdefault((str(t.get("symbol") or "").upper(), tf), []).append(t)
        fetch_cache: dict[tuple[str, int], list[dict[str, float]]] = {}
        one_min_cache: dict[str, list[dict[str, float]]] = {}
        oldest_by_sym: dict[str, float] = {}
        for t in pending:
            sym_key = str(t.get("symbol") or "").upper()
            ts = float(t.get("opened_at") or t.get("closed_at") or now_ts)
            oldest_by_sym[sym_key] = min(oldest_by_sym.get(sym_key, ts), ts)

        def _review_fetch(sym_: str, tf_: int, lim_: int) -> Any:
            """Trade reviews use the broker-matching spot feed, not Yahoo futures."""
            if fetch_fn is not None:
                return fetch_fn(sym_, tf_, lim_)
            return _default_fetch(sym_, tf_, lim_, prefer_broker=True)

        for (sym, tf), rows in by_pair.items():
            key = (sym, tf)
            if key not in fetch_cache:
                try:
                    fetch_cache[key] = _norm_bars(_review_fetch(sym, tf, 500))
                except Exception:  # noqa: BLE001
                    fetch_cache[key] = []
            bars = fetch_cache[key]
            if sym not in one_min_cache:
                need_bars = int(max(0.0, (now_ts - oldest_by_sym.get(sym, now_ts)) / 60.0)) + 180
                limit_1m = max(500, min(2000, need_bars))
                try:
                    one_min_cache[sym] = _norm_bars(_review_fetch(sym, 60, limit_1m))
                except Exception:  # noqa: BLE001
                    one_min_cache[sym] = []
            one_min = one_min_cache.get(sym) or []
            if len(bars) < 5:
                continue
            for t in rows:
                ref = reflect_trade(t, bars, tf, now_ts, opp_bars=one_min or None)
                if ref is None:
                    continue
                seen[str(t.get("id"))] = ref
                out["reviewed"] += 1
                changed = True
        if len(seen) > REFLECT_HISTORY_LIMIT:
            keep = sorted(seen, key=lambda x: float((seen[x] or {}).get("closed_at") or 0.0))[-REFLECT_HISTORY_LIMIT:]
            for k in list(seen):
                if k not in keep:
                    seen.pop(k, None)
        user["updated"] = now_ts
    if changed:
        _save_reflect(data)
    return out


# -------------------------------------------------------------------- cycle ---
def _discovery_symbols(store: Any = None) -> list[str]:
    symbols: list[str] = []
    # Symbols the user actually watches come first; shadows and the defaults follow.
    if store is not None:
        try:
            from bot import live_validation
            from bot.brain import Brain
            brain = Brain.for_store(store)
            for uid in live_validation._user_ids(store)[:4]:
                opts = brain.settings(int(uid)).get("allout") or {}
                symbols.extend(str(s).upper() for s in (opts.get("symbols") or []) if s)
        except Exception:  # noqa: BLE001
            pass
    try:
        for r in _load_shadow().get("resolved", [])[-30:]:
            sym = str(r.get("symbol") or "").upper()
            if sym:
                symbols.append(sym)
        for c in _load_shadow().get("open", [])[-20:]:
            sym = str(c.get("symbol") or "").upper()
            if sym:
                symbols.append(sym)
    except Exception:  # noqa: BLE001
        pass
    try:
        from bot.brain import DEFAULT_ALLOUT_SYMBOLS
        symbols.extend(str(s).upper() for s in DEFAULT_ALLOUT_SYMBOLS)
    except Exception:  # noqa: BLE001
        pass
    out: list[str] = []
    for s in symbols:
        if s and s not in out:
            out.append(s)
    return out or ["BTCUSD", "NAS100", "EURUSD"]


def pair_rotation(store: Any = None, reg: dict[str, Any] | None = None) -> list[tuple[str, int]]:
    symbols = _discovery_symbols(store)
    pairs = [(s, tf) for s in symbols for tf in _DISCOVERY_TFS]
    idx = int((reg or registry()).get("rotation") or 0) % max(1, len(pairs))
    return pairs[idx:] + pairs[:idx]


def _entry_score(e: dict[str, Any]) -> float:
    m = e.get("metrics") or {}
    t = e.get("test") or {}
    return (0.20 * float(m.get("exp_r") or 0.0) + 0.35 * float(m.get("recent_exp_r") or 0.0)
            + 0.45 * float(t.get("exp_r") or 0.0)) if int(t.get("n") or 0) >= 4 else float(m.get("exp_r") or 0.0)


def _new_entry(template: str, params: dict[str, Any], symbol: str, tf: int,
               rep: dict[str, Any], now: float) -> dict[str, Any]:
    mode = mode_name(template, symbol, tf)
    label = _tf_label(tf)
    m = rep["metrics"]
    test = rep["test"]
    status = "library" if (int(m.get("n") or 0) >= 20 and int(test.get("n") or 0) >= 6) else "learning"
    return {
        "mode": mode, "title": f"Market Memory: {symbol} {label} {TEMPLATE_TITLES.get(template, template)}",
        "template": template, "symbol": symbol, "tf": int(tf), "timeframe": label,
        "params": dict(params), "status": status,
        "metrics": dict(m), "train": dict(rep["train"]), "test": dict(test),
        "created_at": now, "updated_at": now, "card_id": "",
        "history": [{"ts": now, "event": "discovered",
                     "n": int(m.get("n") or 0), "avg_r": round(float(m.get("exp_r") or 0.0), 4)}],
        "warnings": [],
    }


def _default_tfs_for(store: Any = None) -> list[tuple[str, int]]:
    return pair_rotation(store)[:1]


def learn_cycle(store: Any = None, fetch_fn: Callable[..., Any] | None = None,
                now: float | None = None, max_pairs: int = 1,
                cost_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Test every price-action template on a rotating market and update learned cards."""
    now_ts = float(now if now is not None else time.time())
    refresh_registries()
    reg = registry()
    pairs = pair_rotation(store, reg)[:max(1, int(max_pairs))]
    results: dict[str, Any] = {"pairs": [], "new": [], "updated": [], "retired": [], "errors": []}
    changed = False
    for sym, tf in pairs:
        results["pairs"].append(f"{sym} {tf}")
        try:
            raw = (fetch_fn or _default_fetch)(sym, tf, DEFAULT_BARS_LIMIT)
        except Exception as exc:  # noqa: BLE001
            results["errors"].append(f"{sym} {tf}: {type(exc).__name__}")
            continue
        bars = _norm_bars(raw)
        if len(bars) < 120:
            results["errors"].append(f"{sym} {tf}: short history")
            continue
        try:
            resolve_with_bars(sym, tf, bars)
        except Exception:  # noqa: BLE001
            pass
        ind = indicators(bars)
        existing = [e for e in reg["strategies"].values()
                    if e.get("symbol") == sym and int(e.get("tf") or 0) == int(tf)]
        for e in existing:
            rep = evaluate_template(e.get("template"), e.get("params"), sym, int(tf), bars,
                                    cost_overrides=cost_overrides, ind=ind)
            m, test = rep["metrics"], rep["test"]
            if int(m.get("n") or 0) >= 6:
                old_status = e.get("status") or "learning"
                new_status = old_status
                if _qualifies(m, rep["train"], test):
                    new_status = "library" if (int(m.get("n") or 0) >= 20 and int(test.get("n") or 0) >= 6) else "learning"
                elif int(m.get("n") or 0) >= 20 and (
                        float(test.get("exp_r") or 0.0) <= -0.08
                        or (float(m.get("exp_r") or 0.0) <= -0.05 and float(m.get("recent_exp_r") or 0.0) <= -0.05)):
                    new_status = "retired"
                elif old_status == "library":
                    new_status = "watch"
                e["metrics"], e["train"], e["test"] = m, rep["train"], rep["test"]
                e["updated_at"] = now_ts
                if new_status != old_status:
                    e["status"] = new_status
                    e.setdefault("history", []).append({
                        "ts": now_ts, "event": f"status:{old_status}->{new_status}",
                        "avg_r": round(float(m.get("exp_r") or 0.0), 4)})
                    (results["retired"] if new_status == "retired" else results["updated"]).append(e["mode"])
                else:
                    results["updated"].append(e["mode"])
                changed = True
        best_by_template: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] = {}
        for template in TEMPLATES:
            for params in PARAM_GRID[template]:
                rep = evaluate_template(template, params, sym, int(tf), bars,
                                        cost_overrides=cost_overrides, ind=ind)
                if not _qualifies(rep["metrics"], rep["train"], rep["test"]):
                    continue
                sc = _objective(rep)
                if template not in best_by_template or sc > best_by_template[template][0]:
                    best_by_template[template] = (sc, params, rep)
        candidates = sorted(best_by_template.items(), key=lambda kv: -kv[1][0])
        # Every template that passes is kept. What works works: no cap on the
        # number of learned setups, and a retired one can return when it passes.
        for template, (sc, params, rep) in candidates:
            mode = mode_name(template, sym, tf)
            e = reg["strategies"].get(mode)
            if isinstance(e, dict):
                if e.get("status") in ("retired", "watch"):
                    m = rep["metrics"]
                    back = ("library" if (int(m.get("n") or 0) >= 20
                                          and int(rep["test"].get("n") or 0) >= 6) else "learning")
                    e.update({
                        "status": back, "params": dict(params), "metrics": m,
                        "train": rep["train"], "test": rep["test"], "updated_at": now_ts,
                    })
                    e.pop("retired_at", None)
                    e.setdefault("history", []).append({
                        "ts": now_ts, "event": f"reactivated:{back}",
                        "avg_r": round(float(m.get("exp_r") or 0.0), 4)})
                    changed = True
                    results["new"].append(mode)
                elif sc > _entry_score(e) + 0.03:
                    e["params"] = dict(params)
                    e["metrics"], e["train"], e["test"] = rep["metrics"], rep["train"], rep["test"]
                    e["updated_at"] = now_ts
                    e.setdefault("history", []).append({
                        "ts": now_ts, "event": "params_adjusted",
                        "avg_r": round(float(rep["metrics"].get("exp_r") or 0.0), 4)})
                    changed = True
                    results["updated"].append(mode)
                continue
            reg["strategies"][mode] = _new_entry(template, params, sym, int(tf), rep, now_ts)
            changed = True
            results["new"].append(mode)
    reg["rotation"] = int(reg.get("rotation") or 0) + max(1, len(pairs))
    if changed or pairs:
        _save_registry(reg)
    refresh_registries()
    try:
        from bot import desk
        desk.sync_learned_cards()
    except Exception:  # noqa: BLE001
        pass
    if store is not None and (results["new"] or results["retired"]):
        try:
            from bot import live_validation
            from bot.brain import Brain
            brain = Brain.for_store(store)
            text = []
            if results["new"]:
                text.append("learned setup(s): " + ", ".join(results["new"][:4]))
            if results["retired"]:
                text.append("retired setup(s): " + ", ".join(results["retired"][:4]))
            for uid in live_validation._user_ids(store):
                brain.log_decision(int(uid), "market_study", " | ".join(text))
        except Exception:  # noqa: BLE001
            pass
    return results


def apply_validation_cells() -> None:
    """Copy background-backtest averages onto the learned strategy entries."""
    try:
        from bot import live_validation
        summary = live_validation.mode_summary(None) or {}
    except Exception:  # noqa: BLE001
        return
    reg = registry()
    changed = False
    for mode, e in (reg.get("strategies") or {}).items():
        if not isinstance(e, dict):
            continue
        lm = summary.get(mode)
        if not lm:
            continue
        live = {
            "n": int(lm.get("n") or 0),
            "avg_r": round(float(lm.get("avg_r") or 0.0), 4),
            "avg_rr": round(float(lm.get("avg_rr") or 0.0), 3),
            "recent_r": round(float(lm.get("recent_exp_r") or 0.0), 4),
            "win_rate": round(float(lm.get("win_rate") or 0.0), 4),
            "profit_factor": round(float(lm.get("profit_factor") or 0.0), 3),
            "updated_at": lm.get("updated_at") or time.time(),
        }
        if live != e.get("live"):
            e["live"] = live
            changed = True
    if changed:
        _save_registry(reg)
        try:
            from bot import desk
            desk.sync_learned_cards()
        except Exception:  # noqa: BLE001
            pass


def background_cycle(store: Any = None, fetch_fn: Callable[..., Any] | None = None,
                     now: float | None = None) -> dict[str, Any]:
    """One full study step: review wins, learn new price-action setups."""
    out: dict[str, Any] = {}
    try:
        out["reflect"] = reflect_cycle(store=store, fetch_fn=fetch_fn, now=now)
    except Exception as exc:  # noqa: BLE001
        out["reflect_error"] = type(exc).__name__
    try:
        out["learn"] = learn_cycle(store=store, fetch_fn=fetch_fn, now=now, max_pairs=2)
    except Exception as exc:  # noqa: BLE001
        out["learn_error"] = type(exc).__name__
    return out


# -------------------------------------------------------------------- report ---
def learned_summary() -> list[dict[str, Any]]:
    entries = learned_entries()
    entries.sort(key=lambda e: (
        0 if e.get("status") in ("library", "learning") else 1,
        -float((e.get("metrics") or {}).get("recent_exp_r") or 0.0),
        -float((e.get("metrics") or {}).get("avg_r") or 0.0),
    ))
    out = []
    for e in entries[:16]:
        m = e.get("metrics") or {}
        live = e.get("live") or {}
        out.append({
            "mode": e.get("mode"), "title": e.get("title"), "status": e.get("status"),
            "symbol": e.get("symbol"), "tf": e.get("tf"), "timeframe": e.get("timeframe"),
            "n": int(m.get("n") or 0), "avg_r": float(m.get("avg_r") or 0.0),
            "avg_rr": float(m.get("avg_rr") or 0.0), "win_rate": float(m.get("win_rate") or 0.0),
            "profit_factor": float(m.get("profit_factor") or 0.0),
            "recent_r": float(m.get("recent_exp_r") or 0.0),
            "live": live, "params": e.get("params") or {},
        })
    return out


def summary_text(user_id: Any = None) -> str:
    rows = learned_summary()
    lines: list[str] = []
    if rows:
        lines.append("Learned from price action (desk cards update every background cycle):")
        for r in rows[:10]:
            icon = {"library": "🟢", "learning": "🔬", "watch": "👀", "retired": "⏹"}.get(str(r["status"]), "•")
            live = r.get("live") or {}
            live_txt = (f" · live n={live.get('n', 0)} avg {_sfx(live.get('avg_r'))} "
                        f"recent {_sfx(live.get('recent_r'))}") if live else ""
            lines.append(
                f"{icon} {r['title']} — {r['mode']} · {r['status']} · n={r['n']} "
                f"avg {_sfx(r['avg_r'])} · avg RR {r['avg_rr']:.2f} · "
                f"recent {_sfx(r['recent_r'])}{live_txt}")
    else:
        lines.append("No learned setups yet. The background study adds one when a price-action pattern passes its tests.")
    st = shadow_totals(user_id)
    if st["n"] or st["open"]:
        lines.append(f"Missed-move shadows: {st['n']} resolved, {st['wins']} would have won "
                     f"(avg {_sfx(st['avg_r'])}), {st['open']} tracking.")
    if user_id is not None:
        line = reflection_text(user_id)
        if line:
            lines.append(line)
        s = reflection_summary(user_id)
        if s.get("n"):
            lines.append(f"Trade reviews: {s['n']} closed trades studied · wins left "
                         f"{float(s.get('avg_left_r') or 0.0):+.2f}R after exit · "
                         f"better entry pullback {float(s.get('avg_pullback_atr') or 0.0):.2f} ATR · "
                         f"limit would fill {float(s.get('limit_fill_share') or 0.0) * 100:.0f}% · "
                         f"entry chase {float(s.get('avg_entry_chase_atr') or 0.0):.2f} ATR.")
        if int(s.get("big_losses_reviewed") or 0):
            lines.append(f"Big-loss opposite side: {int(s.get('opposite_hits') or 0)}/"
                         f"{int(s.get('big_losses_reviewed') or 0)} would hit +{OPPOSITE_TARGET_R:g}R "
                         f"(avg {float(s.get('opposite_avg_r') or 0.0):+.2f}R) · "
                         f"strong flip evidence cuts or reverses that setup side.")
    lines.append("Self-improvement: price-action setups, skipped-move shadows and win reviews update automatically.")
    return "\n".join(lines)

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import calendar
import math
import time
from datetime import datetime, timedelta, timezone
from statistics import pstdev
from typing import Any
from zoneinfo import ZoneInfo

from bot.desk_strategies import DESK_STRATEGIES, SMART_EXIT_RULES

from bot.indicators import (
    atr_from_closes,
    bollinger_bands,
    donchian_channels,
    ema,
    find_swing_high,
    find_swing_low,
    structure_stop,
    is_bearish_engulfing,
    is_bullish_engulfing,
    macd,
    rolling_vwap,
    rsi,
    sma,
    supertrend_from_closes,
)
from bot.models import StrategySettings

RSI_PERIOD = 14
RAPID_FLIP_MIN_BARS = 12
RSI_BULL_THRESHOLD = 55.0
RSI_BEAR_THRESHOLD = 45.0
BREAKOUT_LOOKBACK = 20
# Bars each rapid setup needs before its close-only signal can be judged.
RAPID_MIN_BARS = {
    "rapid_orb_ny": 205,
    "rapid_vwap_reversion": 200,
    "rapid_fx_vwap_fade": 100,
    "rapid_rsi2_scalp": 30,
    "rapid_zscore_scalp": 50,
}
# All-day close-only setups + 1m NY ORB. These use R-based trailing exits and
# no fixed take-profit so one winner can pay for several small losses.
ALLDAY_TRAIL_MODES = tuple(sorted(("false_sweep_reversal", "ifvg_inversion", "iob_inversion")))
# Modes judged on a completed bar at the first tick of the new bar. The all-day
# modes use R trailing; HVN absorption keeps a fixed 3R target and a 48-bar hold.
BAR_CLOSE_MODES = frozenset(ALLDAY_TRAIL_MODES) | {"hvn_absorption", "expansion_thrust_15m"}
# Trend runners: no fixed take-profit. The R trailing stop lets a good winner
# run past 2R (8R+ when the move keeps going) and pay for small losses.
RUNNER_MODES = ("volume_breakout_15m", "supertrend_ema200")
TRAIL_R_MODES = frozenset(("ny_orb_1m_trail",) + ALLDAY_TRAIL_MODES + RUNNER_MODES)
MODE_MAX_HOLD_BARS = {
    "false_sweep_reversal": 36,
    "ifvg_inversion": 48,
    "iob_inversion": 48,
    "ny_orb_1m_trail": 120,
    "hvn_absorption": 48,
    "expansion_thrust_15m": 16,
    "orb_retest_5m": 96,
    "orb_retest_momentum_5m": 96,
}
MODE_MIN_BARS = {
    "false_sweep_reversal": 205,
    "ifvg_inversion": 205,
    "iob_inversion": 205,
    "ny_orb_1m_trail": 60,
    "hvn_absorption": 260,
    "orb_retest_5m": 220,
    "orb_retest_momentum_5m": 220,
    "expansion_thrust_15m": 220,
}

# Code of Honor winners from research.py (11,139 variants, 116 datasets, net of
# fees, train/test validated). All share: NY killzone 06:00-09:00 MST
# (13:00-16:00 UTC), HTF POI + LTF sweep + D-flip, stop beyond the swept leg,
# 3R target, max 2 trades/day, daily loss/target, loss-streak pause.
COH_MODE_PARAMS: dict[str, dict[str, float | int | str]] = {
    "ronin_fvg_reclaim": {"setup": "fvg_reclaim", "swing_n": 5, "htf_n": 100, "buf": 0.5, "rr": 3.0, "trend": 100},
    "ronin_range_choch": {"setup": "range_choch", "swing_n": 8, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_fast": {"setup": "range_choch", "swing_n": 5, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_slow": {"setup": "range_choch", "swing_n": 13, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_tight": {"setup": "range_choch", "swing_n": 5, "htf_n": 50, "buf": 0.0, "rr": 3.0, "trend": 50},
}


def _recent_fvg_zone(prices: list[float], lookback: int, atr: float, want: str = "bull") -> tuple[str, float, float] | None:
    """Close-only FVG proxy: a fast 2-bar impulse leaves a gap zone; price back inside it."""
    n = len(prices)
    cur = prices[-1]
    start = max(3, n - lookback)
    for k in range(n - 2, start - 1, -1):
        if want == "bull":
            up = prices[k] - prices[k - 2]
            if up > 0.5 * atr:
                lo, hi = prices[k - 2], prices[k]
                if lo <= cur <= hi:
                    return "bull", lo, hi
        else:
            down = prices[k - 2] - prices[k]
            if down > 0.5 * atr:
                lo, hi = prices[k], prices[k - 2]
                if lo <= cur <= hi:
                    return "bear", lo, hi
    return None


def _coh_close_signal(mode: str, prices: list[float], atr_value: float | None) -> tuple[int, float, float, str] | None:
    """Code of Honor signal on the close stream the live bot receives.

    Returns (side, stop_price, target_price, note) or None. Missing any leg = no trade.
    """
    params = COH_MODE_PARAMS[mode]
    setup = str(params["setup"]); swing_n = int(params["swing_n"]); htf_n = int(params["htf_n"])
    buf = float(params["buf"]); rr = float(params["rr"]); trend_n = int(params["trend"])
    need = max(swing_n + 4, htf_n + 3, trend_n + 3)
    if len(prices) < need:
        return None
    c = prices[-1]; prev = prices[-2]
    atr = float(atr_value) if atr_value and atr_value > 0 else c * 0.0005
    trend_ema = ema(prices, trend_n)
    sw_hist = prices[-(swing_n + 3):-2]
    sw_lo = min(sw_hist); sw_hi = max(sw_hist)
    leg_lo = min(prices[-2:]); leg_hi = max(prices[-2:])
    htf_hist = prices[-(htf_n + 1):-1]
    htf_lo = min(htf_hist); htf_hi = max(htf_hist)
    rng = max(htf_hi - htf_lo, 1e-12)
    uptrend = c > trend_ema
    downtrend = c < trend_ema
    # Close-only sweep + reclaim of the prior swing (wick approximation).
    sweep_low = prev <= sw_lo and c > sw_lo
    sweep_high = prev >= sw_hi and c < sw_hi
    dflip_up = c > max(prices[-4:-1])
    dflip_dn = c < min(prices[-4:-1])
    if setup == "fvg_reclaim":
        long_sig = (sweep_low and c > prev and uptrend
                    and _recent_fvg_zone(prices, htf_n, atr, "bull") is not None)
        short_sig = (sweep_high and c < prev and downtrend
                     and _recent_fvg_zone(prices, htf_n, atr, "bear") is not None)
    else:
        poi_long = leg_lo <= htf_lo + 0.30 * rng
        poi_short = leg_hi >= htf_hi - 0.30 * rng
        long_sig = poi_long and sweep_low and dflip_up and uptrend
        short_sig = poi_short and sweep_high and dflip_dn and downtrend
    if long_sig and not short_sig:
        stop_buf = max(buf, 0.05)  # SL must sit beyond the swept leg, never on it
        stop = leg_lo - stop_buf * atr
        risk = c - stop
        if risk <= 0:
            return None
        return 1, stop, c + rr * risk, f"Code of Honor long ({setup} {swing_n}/{htf_n})"
    if short_sig and not long_sig:
        stop_buf = max(buf, 0.05)
        stop = leg_hi + stop_buf * atr
        risk = stop - c
        if risk <= 0:
            return None
        return -1, stop, c - rr * risk, f"Code of Honor short ({setup} {swing_n}/{htf_n})"
    return None


def _allday_signal(mode: str, prices: list[float], atr: float, e200: float | None) -> tuple[int, float, float | None, str] | None:
    """Close-only all-day false sweep, inverse FVG and inverse OB signals."""
    n = len(prices)
    if n < 30 or atr <= 0:
        return None
    c = prices[-1]; prev = prices[-2]
    if mode == "false_sweep_reversal":
        N = 20
        if n < N + 4:
            return None
        prior = prices[-(N + 2):-2]
        if not prior:
            return None
        pl = min(prior); ph = max(prior)
        stop_buf = 0.5 * atr
        if prev <= pl and c > pl and c > prev + 0.2 * atr and (e200 is None or c > e200):
            stop = min(prices[-4:]) - stop_buf
            return 1, stop, None, "False sweep long: swept 20-bar low, reclaimed above EMA200"
        if prev >= ph and c < ph and c < prev - 0.2 * atr and (e200 is None or c < e200):
            stop = max(prices[-4:]) + stop_buf
            return -1, stop, None, "False sweep short: swept 20-bar high, lost below EMA200"
        return None
    # Inverse FVG / inverse order block: build recent zones, invert them on a
    # close through the far side, then take the first retest in the new direction.
    start = max(3, n - 140)
    zones: list[list[Any]] = []
    for i in range(start, n):
        ci = prices[i]; A = atr
        if mode == "ifvg_inversion":
            if i >= start + 2:
                c2 = prices[i - 2]; c1 = prices[i - 1]
                if ci - c2 > 0.8 * A and c1 > c2 and ci > c1:
                    zones.append([1, c2, ci, i, None])
                elif c2 - ci > 0.8 * A and c1 < c2 and ci < c1:
                    zones.append([-1, ci, c2, i, None])
        else:  # iob_inversion
            if i >= start + 3:
                c3 = prices[i - 3]
                if ci - c3 > 1.0 * A:
                    k = None
                    for j in range(i - 1, max(i - 5, start - 1), -1):
                        if prices[j] < prices[j - 1]:
                            k = j; break
                    if k is not None:
                        zones.append([1, min(prices[k], prices[k - 1]), max(prices[k], prices[k - 1]), k, None])
                elif c3 - ci > 1.0 * A:
                    k = None
                    for j in range(i - 1, max(i - 5, start - 1), -1):
                        if prices[j] > prices[j - 1]:
                            k = j; break
                    if k is not None:
                        zones.append([-1, min(prices[k], prices[k - 1]), max(prices[k], prices[k - 1]), k, None])
        if len(zones) > 60:
            zones = zones[-60:]
        for z in zones:
            d, lo, hi, formed, inv = z
            if formed >= i - 2 or inv == -1:
                continue
            if inv is None:
                if d == 1 and ci < lo:
                    z[4] = i
                elif d == -1 and ci > hi:
                    z[4] = i
                continue
            if i != n - 1:
                continue
            p1 = prices[i - 1]
            in_zone = lo <= ci <= hi
            label = "Inverse FVG" if mode == "ifvg_inversion" else "Inverse order block"
            if d == 1 and in_zone and ci < p1 - 0.15 * A and (e200 is None or ci < e200):
                stop = max(hi, max(prices[i - 2:i + 1])) + 0.3 * A
                z[4] = -1
                return -1, stop, None, f"{label} short: broken bull zone retested ({lo:.5g}-{hi:.5g})"
            if d == -1 and in_zone and ci > p1 + 0.15 * A and (e200 is None or ci > e200):
                stop = min(lo, min(prices[i - 2:i + 1])) - 0.3 * A
                z[4] = -1
                return 1, stop, None, f"{label} long: broken bear zone retested ({lo:.5g}-{hi:.5g})"
    return None


_HVN_LOOKBACK = 48
_HVN_BINS = 24
_HVN_HISTORY = 400
_HVN_SESSION = (480, 720)      # 08:00-12:00 ET, London/NY overlap


def _hvn_zones_from_bars(bars: list[tuple[float, float, float, float, float]], *,
                        bins: int = 24, k: float = 1.0, top_n: int = 3,
                        widen: bool = True) -> list[tuple[float, float, float, float]]:
    """HVN zones from completed OHLC bars (range activity spread across each bar).

    Returns [(strength, center, zone_lo, zone_hi)] strongest first. Mirrors
    research_orderflow._profile_range using bar range as the activity proxy.
    """
    if len(bars) < 12:
        return []
    lo = min(float(b[2]) for b in bars)
    hi = max(float(b[1]) for b in bars)
    if hi <= lo:
        return []
    w = (hi - lo) / bins
    hist = [0.0] * bins
    for _o, h, l, _c, act in bars:
        h = float(h)
        l = float(l)
        a = max(float(act), 0.0) or 1e-12
        if h <= l:
            idx = max(0, min(bins - 1, int((l - lo) / w)))
            hist[idx] += a
            continue
        span = h - l
        for j in range(bins):
            b_lo = lo + j * w
            ov = min(h, b_lo + w) - max(l, b_lo)
            if ov > 0:
                hist[j] += a * ov / span
    sm = list(hist)
    for j in range(1, bins - 1):
        sm[j] = (hist[j - 1] + hist[j] + hist[j + 1]) / 3.0
    avg = sum(sm) / bins
    if avg <= 0:
        return []
    peaks: list[tuple[float, float, float, float]] = []
    for j, val in enumerate(sm):
        if val < avg * k:
            continue
        left = sm[j - 1] if j > 0 else -1.0
        right = sm[j + 1] if j < bins - 1 else -1.0
        if val < left or val < right:
            continue
        wl = wh = j
        if widen:
            while wl > 0 and sm[wl - 1] >= 0.5 * val:
                wl -= 1
            while wh < bins - 1 and sm[wh + 1] >= 0.5 * val:
                wh += 1
        alo = lo + wl * w
        ahi = lo + (wh + 1) * w
        peaks.append((val / avg, (alo + ahi) / 2.0, alo, ahi))
    peaks.sort(key=lambda x: x[0], reverse=True)
    return peaks[:top_n]


def _hvn_tr_atr(bars: list[tuple[float, float, float, float, float]], period: int = 14) -> float | None:
    """Wilder ATR from completed OHLC bars (true range includes gaps)."""
    if len(bars) < period + 2:
        return None
    seq = bars[-(period + 1):]
    prev = float(bars[-(period + 2)][3])
    trs = []
    for _o, h, l, c, _act in seq:
        h = float(h)
        l = float(l)
        c = float(c)
        trs.append(max(h - l, abs(h - prev), abs(l - prev)))
        prev = c
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a if a > 0 else None


def _desk_close_signal(mode: str, prices: list[float], atr_value: float | None, now: float,
                       settings: StrategySettings, *, orb: tuple[float, float] | None = None,
                       first5: tuple[float, float, float, float] | None = None,
                       asia: tuple[float, float] | None = None,
                       kz: tuple[float, float] | None = None,
                       buch: dict[int, tuple[float, float]] | None = None,
                       rth: tuple[float, float] | None = None,
                       prev_rth: tuple[float, float] | None = None,
                       premarket: tuple[float, float] | None = None,
                       day_open: float | None = None,
                       open10: float | None = None,
                       bars: list[tuple[float, float, float, float, float]] | None = None
                       ) -> tuple[int, float, float, str] | None:
    """Live signal for the public desk strategies.

    The research sweeps use OHLC bars; most live modes see closes only, so they
    use close-based approximations. HVN absorption also receives tick-built
    completed bar OHLC (range as the volume proxy) to reproduce its bar-close
    absorption test. Every mode returns (side, stop, target, note) or None.
    """
    if len(prices) < 2:
        return None
    c = float(prices[-1])
    prev = float(prices[-2])
    atr = float(atr_value) if atr_value and atr_value > 0 else c * 0.0005
    et = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
    utc = datetime.fromtimestamp(now, timezone.utc)
    minute = et.hour * 60 + et.minute
    wd = et.weekday()
    skip_mon = wd == 0

    def _ema(n: int) -> float | None:
        return ema(prices, n) if len(prices) >= n else None

    if mode in ALLDAY_TRAIL_MODES or mode == "ny_orb_1m_trail":
        if mode == "ny_orb_1m_trail":
            return None      # handled with bar trackers inside ScalpStrategy
        atr_use = float(atr) if atr and atr > 0 else max(c * 0.0005, 1e-9)
        return _allday_signal(mode, prices, atr_use, _ema(200))

    def _sma(n: int) -> float | None:
        return sma(prices, n) if len(prices) >= n else None

    def _long(stop: float, rr: float, note: str) -> tuple[int, float, float, str] | None:
        risk = c - stop
        if risk <= 0:
            return None
        return 1, stop, c + rr * risk, note

    def _short(stop: float, rr: float, note: str) -> tuple[int, float, float, str] | None:
        risk = stop - c
        if risk <= 0:
            return None
        return -1, stop, c - rr * risk, note

    if mode == "orb15_breakout":
        if orb is None or skip_mon or minute >= 900:
            return None
        lo, hi = orb
        e200 = _ema(200)
        if e200 is None:
            return None
        rng = hi - lo
        if rng <= 0:
            return None
        if prev <= hi < c and c > e200:
            # Structural measured move: two range-heights above the breakout level.
            return 1, lo, hi + 2.0 * rng, "ORB15 long: range break above EMA200, 2x range target"
        if prev >= lo > c and c < e200:
            return -1, hi, lo - 2.0 * rng, "ORB15 short: range break below EMA200, 2x range target"
        return None

    if mode == "orb5_first_candle":
        if first5 is None or skip_mon or minute >= 660:
            return None
        o, hi, lo, fc = first5
        e200 = _ema(200)
        if e200 is None:
            return None
        if fc > o and c >= hi and c > e200:
            return _long(c - 1.0 * atr, 10.0, "ORB5 long: first candle up, stop break")
        if fc < o and c <= lo and c < e200:
            return _short(c + 1.0 * atr, 10.0, "ORB5 short: first candle down, stop break")
        return None

    if mode == "ema_stack_atr_trail":
        if not (13 <= utc.hour < 16):
            return None
        e10, e100, e200 = _ema(10), _ema(100), _ema(200)
        if e10 is None or e100 is None or e200 is None:
            return None
        e200_prev = ema(prices[:-5], 200) if len(prices) >= 205 else e200
        e10_prev = ema(prices[:-1], 10)
        if c > e200 and e100 > e200 and e200 > e200_prev and min(prices[-6:-1]) <= e10_prev and c > e10 and c > prev:
            return _long(c - 1.5 * atr, 3.0, "EMA stack pullback long")
        if c < e200 and e100 < e200 and e200 < e200_prev and max(prices[-6:-1]) >= e10_prev and c < e10 and c < prev:
            return _short(c + 1.5 * atr, 3.0, "EMA stack pullback short")
        return None

    if mode == "bollinger_5m_reversion":
        if skip_mon or not (13 <= utc.hour < 16):
            return None
        e200 = _ema(200)
        if e200 is None or c <= e200:
            return None
        lower, mid, _upper = bollinger_bands(prices, 50, 2.5)
        if c < lower and mid > c:
            # Reversion trade: target the middle band, so R:R follows the stretch.
            return 1, c - 1.5 * atr, mid, "Bollinger lower-band long, target the middle band"
        return None

    if mode == "asia_range_sweep":
        if skip_mon or not (120 <= minute < 300) or asia is None or kz is None:
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        alo, ahi = asia
        klo, khi = kz
        if klo < alo and c > alo and c > max(prices[-9:-1]) and c > e200:
            # Stop-hunt reclaim: target the other side of the Asia range (often under 1R).
            target = ahi if ahi > c else None
            return 1, klo - 0.25 * atr, target, "Asia range sweep long: swept Asia low, target Asia high"
        if khi > ahi and c < ahi and c < min(prices[-9:-1]) and c < e200:
            target = alo if alo < c else None
            return -1, khi + 0.25 * atr, target, "Asia range sweep short: swept Asia high, target Asia low"
        return None

    if mode == "silver_bullet_fvg":
        if skip_mon or not (600 <= minute < 660):
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        sw_lo = min(prices[-21:-1])
        sw_hi = max(prices[-21:-1])
        if prev <= sw_lo and c > sw_lo and c > e200 and _recent_fvg_zone(prices, 20, atr, "bull") is not None:
            return _long(min(prices[-2:]) - 0.1 * atr, 1.5, "NY open FVG retest long")
        if prev >= sw_hi and c < sw_hi and c < e200 and _recent_fvg_zone(prices, 20, atr, "bear") is not None:
            return _short(max(prices[-2:]) + 0.1 * atr, 1.5, "NY open FVG retest short")
        return None

    if mode == "turtle_soup_15m":
        if skip_mon or not (13 <= utc.hour < 16):
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        prior_lo = min(prices[-22:-2])
        prior_hi = max(prices[-22:-2])
        if prev <= prior_lo and c > prior_lo and c > e200:
            return _long(min(prices[-2:]) - 0.25 * atr, 3.0, "Failed breakout reclaim long")
        if prev >= prior_hi and c < prior_hi and c < e200:
            return _short(max(prices[-2:]) + 0.25 * atr, 3.0, "Failed breakout reclaim short")
        return None

    if mode == "volume_breakout_15m":
        s200 = _sma(200)
        if s200 is None:
            return None
        hi60 = max(prices[-61:-1])
        lo60 = min(prices[-61:-1])
        if c > hi60 and c > s200:
            return 1, c - 1.5 * atr, None, "60-bar breakout long (price-only live, trailing exit)"
        if c < lo60 and c < s200:
            return -1, c + 1.5 * atr, None, "60-bar breakout short (price-only live, trailing exit)"
        return None

    if mode == "macd_ema200":
        e100 = _ema(100)
        if e100 is None or len(prices) < 50:
            return None
        line, _sig, hist = macd(prices, 8, 34, 9)
        _line0, _sig0, prev_hist = macd(prices[:-1], 8, 34, 9)
        if hist > 0 and prev_hist <= 0 and line < 0 and c > e100:
            return _long(c - 2.0 * atr, 3.0, "MACD cross up below zero + EMA100")
        if hist < 0 and prev_hist >= 0 and line > 0 and c < e100:
            return _short(c + 2.0 * atr, 3.0, "MACD cross down above zero - EMA100")
        return None

    if mode == "turn_of_month":
        if et.month not in (11, 12, 1, 2, 3, 4):
            return None
        dim = calendar.monthrange(et.year, et.month)[1]
        if et.day < dim - 1:
            return None
        s50 = _sma(50)
        if s50 is None or c <= s50:
            return None
        return _long(c - 2.0 * atr, 3.0, "Turn-of-month long above SMA50")

    if mode == "ath_turnaround_tuesday":
        if wd != 1 or minute < 545:
            return None
        n = 960 if len(prices) >= 960 else 200
        s = _sma(n)
        if s is None or c >= s:
            return None
        return _long(c - 2.0 * atr, 3.0, "Turnaround Tuesday long below SMA")

    if mode in ("ath_morning_range_breakout", "ath_morning_range_both"):
        if buch is None:
            return None
        bt = datetime.fromtimestamp(now, ZoneInfo("Europe/Bucharest"))
        if not (6 <= bt.hour < 21):
            return None
        rh = 6 if mode == "ath_morning_range_breakout" else 4
        rng = buch.get(rh)
        if rng is None:
            return None
        hi, lo = rng
        e200 = _ema(200)
        if e200 is None:
            return None
        if mode == "ath_morning_range_breakout":
            if c < lo and c < e200:
                return _short(hi, 3.0, "Morning range short")
            return None
        buf = 0.1 * atr
        if c > hi + buf and c > e200:
            return _long(lo, 3.0, "Morning range long")
        if c < lo - buf and c < e200:
            return _short(hi, 3.0, "Morning range short")
        return None

    if mode == "chandelier_trend":
        e20, e100, e200 = _ema(20), _ema(100), _ema(200)
        if e20 is None or e100 is None or e200 is None:
            return None
        pe20 = ema(prices[:-1], 20)
        pe100 = ema(prices[:-1], 100)
        if e20 > e100 and pe20 <= pe100 and c > e200:
            return _long(c - 4.0 * atr, 4.0, "Chandelier trend long")
        if e20 < e100 and pe20 >= pe100 and c < e200:
            return _short(c + 4.0 * atr, 4.0, "Chandelier trend short")
        return None

    if mode == "ath_internal_bar_strength":
        if rth is None or not (955 <= minute < 960):
            return None
        hi, lo = rth
        if hi <= lo:
            return None
        ibs = (c - lo) / (hi - lo)
        if ibs < 0.05:
            return _long(c - 2.0 * atr, 3.0, "Weak-close IBS long")
        return None

    # ---- desk setup models (close-only live approximations) ----
    if mode == "open_ten_sweep_reclaim":
        if skip_mon or open10 is None or minute < 600 or minute >= 955:
            return None
        recent_hi = max(prices[-6:])
        recent_lo = min(prices[-6:])
        if prev <= open10 < c and recent_lo < open10:
            return _long(recent_lo, 5.0, "10:00 ET open sweep reclaim long: sweep below open, close back above")
        if prev >= open10 > c and recent_hi > open10:
            return _short(recent_hi, 5.0, "10:00 ET open sweep reclaim short: sweep above open, close back below")
        return None

    if mode == "ny_rejection_wick_block":
        if skip_mon or not (570 <= minute < 720) or len(prices) < 12:
            return None
        swing_lo = min(prices[-11:-1])
        swing_hi = max(prices[-11:-1])
        if min(prices[-3:-1]) < swing_lo and c > swing_lo and c > prev:
            return _long(min(prices[-3:]) - 0.1 * atr, 5.0, "NY rejection wick block long")
        if max(prices[-3:-1]) > swing_hi and c < swing_hi and c < prev:
            return _short(max(prices[-3:]) + 0.1 * atr, 5.0, "NY rejection wick block short")
        return None

    if mode == "zone_supply_demand_tap":
        e200 = _ema(200)
        if e200 is None or len(prices) < 22:
            return None
        prior_lo = min(prices[-21:-2])
        prior_hi = max(prices[-21:-2])
        if c > e200 and min(prices[-3:]) < prior_lo and c > prior_lo and c > prev:
            return _long(min(prices[-4:]) - 0.1 * atr, 3.0, "Supply/demand demand tap long")
        if c < e200 and max(prices[-3:]) > prior_hi and c < prior_hi and c < prev:
            return _short(max(prices[-4:]) + 0.1 * atr, 3.0, "Supply/demand supply tap short")
        return None

    if mode == "trend_ema_retest_2r":
        e200 = _ema(200)
        e20 = _ema(20)
        if e200 is None or e20 is None:
            return None
        if c > e200 and prev <= e20 < c:
            return _long(min(prices[-6:]) - 0.1 * atr, 2.0, "Trend EMA retest long")
        if c < e200 and prev >= e20 > c:
            return _short(max(prices[-6:]) + 0.1 * atr, 2.0, "Trend EMA retest short")
        return None

    if mode == "premarket_sweep_reclaim":
        if premarket is None or skip_mon or not (570 <= minute < 630):
            return None
        pm_hi, pm_lo = premarket
        if prev < pm_lo <= c and c < pm_hi:
            return _long(min(prices[-6:]) - 0.1 * atr, 1.5, "Premarket sweep reclaim long: sweep below premarket, close back inside")
        if prev > pm_hi >= c and c > pm_lo:
            return _short(max(prices[-6:]) + 0.1 * atr, 1.5, "Premarket sweep reclaim short: sweep above premarket, close back inside")
        return None

    if mode == "range40_sweep_reclaim":
        e200 = _ema(200)
        if e200 is None or skip_mon or not (570 <= minute < 660) or len(prices) < 42:
            return None
        prior_lo = min(prices[-41:-1])
        prior_hi = max(prices[-41:-1])
        if c > e200 and prev <= prior_lo < c:
            return _long(min(prices[-5:]) - 0.1 * atr, 2.0, "Range sweep reclaim long: sweep and close back inside")
        if c < e200 and prev >= prior_hi > c:
            return _short(max(prices[-5:]) + 0.1 * atr, 2.0, "Range sweep reclaim short: sweep and close back inside")
        return None

    if mode == "ote_session_retrace":
        e200 = _ema(200)
        if e200 is None or len(prices) < 13:
            return None
        hi = max(prices[-12:])
        lo = min(prices[-12:])
        if hi <= lo:
            return None
        rng = hi - lo
        if c > e200:
            l705 = hi - 0.705 * rng
            l79 = hi - 0.79 * rng
            if l79 <= c <= l705 and c > prev:
                return _long(l79 - 0.1 * atr, 3.0, "Session OTE retrace long: 0.705-0.79 retrace in uptrend")
        elif c < e200:
            l705 = lo + 0.705 * rng
            l79 = lo + 0.79 * rng
            if l705 <= c <= l79 and c < prev:
                return _short(l79 + 0.1 * atr, 3.0, "Session OTE retrace short: 0.705-0.79 retrace in downtrend")
        return None

    if mode == "high_pullback_continuation":
        e20 = _ema(20)
        if e20 is None or len(prices) < 55:
            return None
        hi50 = max(prices[-50:])
        if c < hi50 and c >= hi50 * 0.98 and c > e20 and c > prev:
            return _long(min(prices[-5:]) - 0.1 * atr, 2.0, "High pullback continuation long")
        return None

    if mode == "impulse_correction_breakout":
        e200 = _ema(200)
        if e200 is None or len(prices) < 12:
            return None
        recent_hi = max(prices[-11:-1])
        recent_lo = min(prices[-11:-1])
        if c > e200 and prev <= recent_hi < c and min(prices[-5:-1]) < e200:
            return _long(min(prices[-8:]) - 0.1 * atr, 3.0, "Impulse-correction continuation long: correction then break")
        if c < e200 and prev >= recent_lo > c and max(prices[-5:-1]) > e200:
            return _short(max(prices[-8:]) + 0.1 * atr, 3.0, "Impulse-correction continuation short: correction then break")
        return None

    if mode == "three_touch_trendline_break":
        e50 = _ema(50)
        if e50 is None or len(prices) < 22:
            return None
        prior_hi = max(prices[-21:-1])
        prior_lo = min(prices[-21:-1])
        if c > e50 and prev <= prior_hi < c:
            return _long(c - 1.0 * atr, 2.0, "3-touch trendline breakout long")
        if c < e50 and prev >= prior_lo > c:
            return _short(c + 1.0 * atr, 2.0, "3-touch trendline breakout short")
        return None

    if mode == "ema50_cross_trend":
        e50 = _ema(50)
        if e50 is None:
            return None
        if prev <= e50 < c:
            return _long(c - 1.5 * atr, 2.0, "50 EMA trend long")
        if prev >= e50 > c:
            return _short(c + 1.5 * atr, 2.0, "50 EMA trend short")
        return None

    if mode == "ny_range_failed_break":
        if skip_mon or not (570 <= minute < 720) or len(prices) < 42:
            return None
        r_hi = max(prices[-41:-1])
        r_lo = min(prices[-41:-1])
        if prev <= r_lo < c:
            return _long(c - 1.0 * atr, 2.0, "NY range reversion long: failed breakdown")
        if prev >= r_hi > c:
            return _short(c + 1.0 * atr, 2.0, "NY range reversion short: failed breakout")
        return None

    if mode == "imbalance_retracement":
        e200 = _ema(200)
        e20 = _ema(20)
        if e200 is None or e20 is None or skip_mon or not (570 <= minute < 660):
            return None
        if c > e200 and prev <= e20 < c:
            return _long(min(prices[-6:]) - 0.1 * atr, 3.0, "Imbalance retracement long")
        if c < e200 and prev >= e20 > c:
            return _short(max(prices[-6:]) + 0.1 * atr, 3.0, "Imbalance retracement short")
        return None

    # ---- promoted research-only setups (close-only live approximations) ----
    if mode == "pre_ny_range_fade":
        utc_min = utc.hour * 60 + utc.minute
        if wd == 2 or not (810 <= utc_min < 1200) or len(prices) < 30:
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        # 00:00-13:00 UTC range proxy: up to the prior 156 completed 5m closes,
        # excluding the sweep bar and the current close.
        span = min(156, len(prices) - 2)
        hist = prices[-(span + 2):-2]
        rng_hi, rng_lo = max(hist), min(hist)
        rng = rng_hi - rng_lo
        if rng <= 0:
            return None
        if prev < rng_lo and c > rng_lo and c > e200:
            stop = rng_lo - 0.25 * rng
            target = rng_lo + 0.5 * rng
            if stop < c < target:
                return 1, stop, target, "Pre-NY range fade long: sweep below range, close back inside"
        if prev > rng_hi and c < rng_hi and c < e200:
            stop = rng_hi + 0.25 * rng
            target = rng_hi - 0.5 * rng
            if target < c < stop:
                return -1, stop, target, "Pre-NY range fade short: sweep above range, close back inside"
        return None

    if mode == "rsi2_15m_pullback":
        if not (570 <= minute < 930) or len(prices) < 100:
            return None
        e100 = _ema(100)
        if e100 is None:
            return None
        r4 = rsi(prices, 4)
        if r4 is not None and r4 < 10 and c > e100:
            # Mean-reversion bounce: target the recent 20-bar high, not a fixed 2R.
            swing_hi = max(prices[-21:-1]) if len(prices) >= 21 else None
            target = swing_hi if swing_hi and swing_hi > c else None
            return 1, c - 2.0 * atr, target, "RSI(2) pullback long: RSI(4) below 10 above EMA100, target the recent high"
        return None

    if mode == "vwap_sd2_reversion":
        if not (120 <= minute < 300) or len(prices) < 102:
            return None
        mean = _sma(100)
        prev_mean = sma(prices[:-1], 100) if len(prices) > 100 else None
        if mean is None or prev_mean is None:
            return None
        sd = pstdev(prices[-100:])
        prev_sd = pstdev(prices[-101:-1])
        if sd <= 0 or prev_sd <= 0:
            return None
        prev_lower = prev_mean - 2.5 * prev_sd
        lower = mean - 2.5 * sd
        if prev < prev_lower and c > lower and c > prev:
            return _long(c - 1.5 * atr, 2.0, "VWAP SD2 reversion long: close back above lower band")
        return None

    if mode == "donchian20_trail":
        if not (13 <= utc.hour < 16) or len(prices) < 56:
            return None
        prior_hi = max(prices[-56:-1])
        prior_lo = min(prices[-56:-1])
        buf = 0.25 * atr
        note_tail = "(no fixed target; preset trailing stop manages the exit)"
        if c > prior_hi + buf:
            return 1, c - 1.0 * atr, None, "Donchian 55 breakout long " + note_tail
        if c < prior_lo - buf:
            return -1, c + 1.0 * atr, None, "Donchian 55 breakout short " + note_tail
        return None

    if mode == "supertrend_ema200":
        if len(prices) < 40:
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        lines, dirs = supertrend_from_closes(prices, 21, 3.5, use_wilder=True)
        if not lines or not dirs:
            return None
        cur_line = lines[-1]
        cur_dir = dirs[-1]
        prev_dir = next((d for d in reversed(dirs[:-1]) if d != 0), 0)
        if cur_line is None or cur_dir == 0:
            return None
        if cur_dir > 0 and prev_dir < 0 and c > e200:
            stop = cur_line if cur_line < c else c - 2.0 * atr
            return 1, stop, None, "Supertrend flip long above EMA200 (no fixed target)"
        if cur_dir < 0 and prev_dir > 0 and c < e200:
            stop = cur_line if cur_line > c else c + 2.0 * atr
            return -1, stop, None, "Supertrend flip short below EMA200 (no fixed target)"
        return None

    if mode == "ath_friday_range_monday_short":
        if wd != 0 or prev_rth is None or day_open is None or not (575 <= minute < 580):
            return None
        f_hi, f_lo = prev_rth
        if f_hi <= f_lo or not (f_lo <= day_open <= f_hi):
            return None
        atr_use = max(float(atr), c * 0.001)
        stop = c + 0.05 * atr_use
        target = c - 0.75 * atr_use
        return -1, stop, target, "Friday range Monday short: Monday first RTH bar closes"

    if mode == "crypto_evening_drift":
        if utc.hour != 22 or utc.minute != 0:
            return None
        # Entry at 22:00 UTC; the published 2-hour exit is approximated by a 1R
        # target and a 2 ATR safety stop (the study tested 0 and 2 ATR stops).
        return _long(c - 2.0 * atr, 1.0, "Crypto evening drift long: 22:00 UTC (2h exit approximated)")

    if mode == "last_half_hour":
        if day_open is None or not (930 <= minute < 935) or c == day_open:
            return None
        if c > day_open:
            return _long(c - 1.0 * atr, 0.5, "Last-half-hour momentum long: first half-hour up (15:30 ET)")
        return _short(c + 1.0 * atr, 0.5, "Last-half-hour momentum short: first half-hour down (15:30 ET)")

    # ---- rapid setups (close-only live proxies of research_rapid.py) ----
    if mode == "rapid_orb_ny":
        if orb is None or skip_mon or minute < 600 or minute >= 660:
            return None
        lo, hi = orb
        e200 = _ema(200)
        if e200 is None:
            return None
        if prev <= hi < c and c > e200:
            return _long(lo, 2.0, "Rapid NY ORB long: 30m range break + EMA200")
        if prev >= lo > c and c < e200:
            return _short(hi, 2.0, "Rapid NY ORB short: 30m range break - EMA200")
        return None

    if mode == "rapid_vwap_reversion":
        if len(prices) < 50:
            return None
        mean = sma(prices, 50)
        sd = pstdev(prices[-50:])
        e200 = _ema(200)
        if e200 is None or sd <= 0:
            return None
        z = (c - mean) / sd
        if z < -1.5 and c > prev and c > e200:
            return _long(c - 2.0 * atr, 2.0, "Rapid VWAP z-fade long: z below -1.5, above EMA200")
        if z > 1.5 and c < prev and c < e200:
            return _short(c + 2.0 * atr, 2.0, "Rapid VWAP z-fade short: z above +1.5, below EMA200")
        return None

    if mode == "rapid_fx_vwap_fade":
        if len(prices) < 100:
            return None
        mean = sma(prices, 100)
        sd = pstdev(prices[-100:])
        if sd <= 0:
            return None
        z = (c - mean) / sd
        if z < -2.5 and c > prev and mean > c:
            return (1, c - 1.0 * atr, mean, "Rapid FX VWAP fade long: z below -2.5, target mean")
        if z > 2.5 and c < prev and mean < c:
            return (-1, c + 1.0 * atr, mean, "Rapid FX VWAP fade short: z above +2.5, target mean")
        return None

    if mode == "rapid_rsi2_scalp":
        if len(prices) < 30:
            return None
        r = rsi(prices, 2)
        if r < 10 and c > prev:
            return _long(c - 3.0 * atr, 0.5, "Rapid RSI(2) scalp long: RSI below 10 and close turns up")
        if r > 90 and c < prev:
            return _short(c + 3.0 * atr, 0.5, "Rapid RSI(2) scalp short: RSI above 90 and close turns down")
        return None

    if mode == "rapid_zscore_scalp":
        if len(prices) < 50:
            return None
        mean = sma(prices, 50)
        sd = pstdev(prices[-50:])
        if sd <= 0:
            return None
        z = (c - mean) / sd
        if z < -2.5 and c > prev:
            return _long(c - 3.0 * atr, 0.5, "Rapid z-score scalp long: z below -2.5 and close turns up")
        if z > 2.5 and c < prev:
            return _short(c + 3.0 * atr, 0.5, "Rapid z-score scalp short: z above +2.5 and close turns down")
        return None

    if mode == "hvn_absorption":
        if bars is None or len(bars) < _HVN_LOOKBACK + 7 or len(prices) < 220:
            return None
        if wd >= 5 or not (_HVN_SESSION[0] <= minute < _HVN_SESSION[1]):
            return None
        e200 = _ema(200)
        if e200 is None:
            return None
        bo, bh, bl, bc, bact = (float(x) for x in bars[-1][:5])
        if not (bc > 0 and bh > bl):
            return None
        prior_act = [float(b[4]) for b in bars[-21:-1] if float(b[4]) > 0]
        if len(prior_act) < 10:
            return None
        avg_act = sum(prior_act) / len(prior_act)
        if avg_act <= 0 or bact < avg_act:
            return None
        clv = (bc - bl) / (bh - bl)
        if bc < bo and clv >= 0.60 and bc > e200:
            side = 1
        elif bc > bo and clv <= 0.40 and bc < e200:
            side = -1
        else:
            return None
        zones = _hvn_zones_from_bars(list(bars[-_HVN_LOOKBACK - 1:-1]), bins=_HVN_BINS,
                                     k=1.0, top_n=3, widen=True)
        if not zones:
            return None
        atr_h = _hvn_tr_atr(bars, 14) or atr
        touch = 0.15 * atr_h
        best = None
        best_dist = 1e18
        for _strength, center, alo, ahi in zones:
            if side > 0:
                if (bl <= ahi + touch and bl >= alo - atr_h
                        and bc >= alo and bc <= ahi + 1.5 * atr_h):
                    dist = abs(bl - center)
                    if dist < best_dist:
                        best_dist = dist
                        best = (center, alo, ahi)
            else:
                if (bh >= alo - touch and bh <= ahi + atr_h
                        and bc <= ahi and bc >= alo - 1.5 * atr_h):
                    dist = abs(bh - center)
                    if dist < best_dist:
                        best_dist = dist
                        best = (center, alo, ahi)
        if best is None:
            return None
        _center, alo, ahi = best
        tag = f"HVN absorption {'long' if side > 0 else 'short'}: {bact / avg_act:.2f}x range, zone {alo:.6g}-{ahi:.6g}"
        if side > 0:
            return _long(min(alo, bl) - 2.0 * atr_h, 3.0, tag)
        return _short(max(ahi, bh) + 2.0 * atr_h, 3.0, tag)

    return None


@dataclass
class StrategySignal:
    entry_signal: int = 0
    supertrend_line: float | None = None
    supertrend_direction: int = 0
    sma_value: float | None = None
    quality_score: float = 0.0
    estimated_stop_price: float | None = None
    ema_fast_value: float | None = None
    ema_slow_value: float | None = None
    timeframe_bucket: int | None = None
    note: str = ""
    atr: float | None = None
    target_price: float | None = None
    trail_distance: float | None = None
    trail_activation: float | None = None
    trail_lock_in: float | None = None
    trail_only: bool = False
    exit_now: bool = False
    partial_at_r: float = 0.0
    partial_fraction: float = 0.0
    scale_in_at_r: float = 0.0
    scale_in_fraction: float = 0.0
    max_hold_bars: int = 0


class ScalpStrategy:
    def __init__(self, settings: StrategySettings) -> None:
        self._settings = settings
        self._prices: deque[float] = deque(maxlen=self._required_history(settings))
        self._current_bucket: int | None = None
        self._opening_range: tuple[object, float, float, int] | None = None
        # Tick-rule order-flow proxy: +1 per up-tick, -1 per down-tick, summed per bar.
        self._last_tick_price: float | None = None
        self._cur_delta: int = 0
        self._delta_hist: deque[int] = deque(maxlen=self._prices.maxlen)
        # Session trackers for the public desk strategies (close-only live feed).
        self._first5: tuple[object, float, float, float, float] | None = None
        self._asia: tuple[object, float, float] | None = None
        self._kz_date: object = None
        self._kz_low: float | None = None
        self._kz_high: float | None = None
        self._buch: dict[int, tuple[object, float, float]] = {}
        self._rth: tuple[object, float, float] | None = None
        self._prev_rth: tuple[object, float, float] | None = None
        self._premarket: tuple[object, float, float] | None = None
        self._day_open: tuple[object, float] | None = None
        self._open10: tuple[object, float] | None = None
        # 1m NY ORB trackers (close-only opening range + 5m EMA trend).
        self._orb1m_day: object = None
        self._orb1m_day_closes: list[float] = []
        self._orb1m_range: tuple[object, float, float] | None = None
        self._orb1m_5m_closes: deque[float] = deque(maxlen=200)
        self._orb1m_last_day: object = None
        self._orb1m_entry_ts: float | None = None
        # Per-mode R-based trail + max-hold state for trail modes.
        self._active_trail: dict[str, tuple[float, float, float]] = {}
        self._entry_ts: dict[str, float] = {}
        # HVN absorption: tick-built completed OHLC bars + one-trade-per-level state.
        self._hvn_bars: deque[tuple[float, float, float, float, float]] = deque(maxlen=_HVN_HISTORY)
        self._hvn_bar_bucket: int | None = None
        self._hvn_bar: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._hvn_seen_day: object = None
        self._hvn_seen_levels: set[tuple[int, int]] = set()
        # Completed OHLC bars with bucket-start timestamps (seconds), for the
        # opening-range retest and expansion/analog modes.
        self._bar_history: deque[tuple[float, float, float, float, float]] = deque(
            maxlen=max(self._prices.maxlen, 600))
        self._orb_pending: dict[str, dict[str, Any]] = {}
        self._orb_day: dict[str, object] = {}
        self._orb_eval_bucket: int | None = None
        self._expansion_day: object = None
        self._analog_pending: list[dict[str, Any]] = []
        self._analog_pool: list[tuple[float, list[float], float, float]] = []

    @staticmethod
    def _required_history(settings: StrategySettings) -> int:
        return max(
            1200,
            settings.sma_period * 5,
            settings.supertrend_atr_period * 20,
            max(settings.ema_fast_period, settings.ema_slow_period) * 30,
            RSI_PERIOD + 1,
            BREAKOUT_LOOKBACK + 1,
            getattr(settings, "swing_lookback", 20) * 3 + 5,
            getattr(settings, "bollinger_period", 20) * 4,
            getattr(settings, "macd_slow", 26) + getattr(settings, "macd_signal", 9) + 5,
            getattr(settings, "donchian_period", 20) + 5,
            getattr(settings, "vwap_period", 30) + 5,
            int(getattr(settings, "profile_lookback", 300)) + 5,
            int(getattr(settings, "delta_lookback", 20)) * 3 + 5,
        )

    def _mode_minimum(self, mode: str) -> int:
        """Bars a single mode needs before it can be judged.

        The scanner used to wait for the deepest indicator of ANY mode it was
        asked about, so a light always-in mode sat idle for 100+ bars. Each
        mode now arms on its own requirement.
        """
        st = self._settings
        if mode in MODE_MIN_BARS:
            return MODE_MIN_BARS[mode]
        if mode in RAPID_MIN_BARS:
            return RAPID_MIN_BARS[mode]
        if str(mode).startswith("pa_"):
            return 60
        if mode in DESK_STRATEGIES:
            return 220
        coh = COH_MODE_PARAMS.get(mode)
        if coh is not None:
            return max(
                int(coh["swing_n"]) + 4,
                int(coh["htf_n"]) + 3,
                int(coh["trend"]) + 3,
                int(st.supertrend_atr_period) + 2,
                RSI_PERIOD + 1,
                int(st.ema_fast_period) + 1,
                int(st.ema_slow_period) + 1,
            )
        if mode == "rapid_trend_flip":
            return max(
                RAPID_FLIP_MIN_BARS,
                int(st.ema_slow_period) + 2,
                int(st.supertrend_atr_period) + 2,
                int(st.ema_fast_period) + 2,
            )
        if mode == "rapid_fire_sar":
            return max(int(getattr(st, "rapid_bars", 4)) + 4, 8)
        if mode == "rapid_fire_pullback":
            # Trend filter is SMA-based, so this one still needs the full SMA.
            return self._legacy_minimum()
        return self._legacy_minimum()

    def _legacy_minimum(self) -> int:
        return max(
            self._settings.sma_period,
            self._settings.supertrend_atr_period + 2,
            self._settings.ema_fast_period + 1,
            self._settings.ema_slow_period + 1,
            RSI_PERIOD + 1,
            BREAKOUT_LOOKBACK + 1,
            getattr(self._settings, "swing_lookback", 20) + 2,
            getattr(self._settings, "bollinger_period", 20) + 1,
            getattr(self._settings, "macd_slow", 26) + getattr(self._settings, "macd_signal", 9) + 2,
            getattr(self._settings, "donchian_period", 20) + 2,
            getattr(self._settings, "vwap_period", 30) + 2,
        )

    def seed(self, closes: list[float]) -> int:
        """Preload bar history (oldest first) so the first signal does not wait
        for the sampler to accumulate it. Returns how many bars were accepted."""
        added = 0
        for close in closes:
            try:
                value = float(close)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            self._prices.append(value)
            added += 1
        # Group seeded 1m history into completed 5m closes (from the end) so
        # the 1m NY ORB trend filter is warm immediately after seeding.
        try:
            vals = list(self._prices)
            if len(vals) >= 25:
                groups = len(vals) // 5
                self._orb1m_5m_closes.clear()
                tail = vals[-groups * 5:]
                for g in range(groups):
                    self._orb1m_5m_closes.append(float(tail[g * 5 + 4]))
            # Synthetic closed bars from seeded closes warm the HVN profile.
            # Their close-location value is 0 or 1, so they cannot fire a signal
            # themselves; real tick-built bars replace them bar by bar.
            if len(vals) >= 2:
                synth: list[tuple[float, float, float, float, float]] = []
                prev = float(vals[0])
                for close in vals[1:]:
                    o = prev
                    h = max(o, float(close))
                    l = min(o, float(close))
                    synth.append((o, h, l, float(close), max(h - l, 1e-12)))
                    prev = float(close)
                self._hvn_bars.clear()
                self._hvn_bars.extend(synth[-_HVN_HISTORY:])
        except Exception:  # noqa: BLE001
            pass
        return added

    def seed_ohlc(self, bars: Any, *, now: float | None = None) -> int:
        """Seed real completed OHLC bars: (timestamp_sec, open, high, low, close)."""
        now_ts = float(now if now is not None else time.time())
        tf = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
        parsed: list[tuple[float, float, float, float, float]] = []
        for row in bars or []:
            try:
                if isinstance(row, dict):
                    raw_ts = row.get("t", row.get("time", row.get("timestamp", row.get("ts"))))
                    o = row.get("o", row.get("open")); h = row.get("h", row.get("high"))
                    l = row.get("l", row.get("low")); c = row.get("c", row.get("close"))
                else:
                    if len(row) < 5:
                        continue
                    if len(row) >= 6:
                        raw_ts, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
                    else:
                        raw_ts, (o, h, l, c) = row[0], row[1:5]
                ts = float(raw_ts)
                if ts > 1e11:  # milliseconds
                    ts /= 1000.0
                o, h, l, c = float(o), float(h), float(l), float(c)
            except (TypeError, ValueError, IndexError):
                continue
            if not all(math.isfinite(x) and x > 0 for x in (ts, o, h, l, c)):
                continue
            if h < max(o, c) - 1e-9 or l > min(o, c) + 1e-9 or h < l:
                continue
            if ts + tf > now_ts + 1.0:  # still forming
                continue
            parsed.append((ts, o, h, l, c))
        if not parsed:
            return 0
        parsed.sort(key=lambda x: x[0])
        dedup: list[tuple[float, float, float, float, float]] = []
        for bar in parsed:
            if dedup and abs(dedup[-1][0] - bar[0]) < 1e-6:
                dedup[-1] = bar
            else:
                dedup.append(bar)
        parsed = dedup
        closes = [b[4] for b in parsed]
        self.seed(closes)
        self._bar_history = deque(parsed, maxlen=self._bar_history.maxlen)
        self._hvn_bars.clear()
        self._hvn_bars.extend((b[1], b[2], b[3], b[4], max(b[2] - b[3], 1e-12))
                             for b in parsed[-_HVN_HISTORY:])
        self._hvn_bar_bucket = None
        self._orb_eval_bucket = None
        self._orb_pending.clear()
        self._orb_day.clear()
        self._expansion_day = None
        self._backfill_analog_pool()
        return len(parsed)

    def bars_ready(self) -> int:
        return len(self._prices)

    @staticmethod
    def _last_non_zero(values: list[int]) -> int:
        for value in reversed(values):
            if value != 0:
                return value
        return 0

    @staticmethod
    def _clamp(value: float, minimum: float, maximum: float) -> float:
        return max(minimum, min(maximum, value))

    @staticmethod
    def _safe_timeframe_seconds(raw_value: int) -> int:
        return max(1, min(86400, int(raw_value)))

    def _timeframe_bucket_for(self, event_timestamp: float) -> int:
        timeframe = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
        return int(event_timestamp // timeframe)

    def _quality_score(
        self,
        *,
        current_price: float,
        sma_value: float | None,
        supertrend_line: float | None,
        current_direction: int,
        previous_direction: int,
        atr_value: float | None,
    ) -> float:
        if atr_value is None or atr_value <= 0:
            return 0.5
        if sma_value is None:
            # Light modes arm before the long SMA exists: score on the
            # Supertrend/ATR structure alone rather than refusing to score.
            sma_value = current_price

        regime_distance = abs(current_price - sma_value) / atr_value
        trend_distance_score = self._clamp(regime_distance / 2.0, 0.0, 1.0)

        trail_gap_score = 0.0
        if supertrend_line is not None:
            trail_gap = abs(current_price - supertrend_line) / atr_value
            trail_gap_score = self._clamp(trail_gap / 1.5, 0.0, 1.0)

        direction_alignment = 0.0
        if (current_direction > 0 and current_price > sma_value) or (
            current_direction < 0 and current_price < sma_value
        ):
            direction_alignment = 1.0

        flip_bonus = (
            1.0
            if previous_direction != 0 and current_direction != previous_direction
            else 0.6
        )

        score = (
            0.35 * trend_distance_score
            + 0.35 * trail_gap_score
            + 0.20 * flip_bonus
            + 0.10 * direction_alignment
        )
        return self._clamp(score, 0.0, 1.0)

    @staticmethod
    def _volume_profile(
        prices: list[float], bins: int = 24
    ) -> tuple[float, float, float] | None:
        """Time-at-price profile (no volume feed -> time is the weight).

        Returns (POC, VAL, VAH) with a 70% value area, or None if flat.
        """
        low, high = min(prices), max(prices)
        if high <= low:
            return None
        width = (high - low) / bins
        counts = [0] * bins
        for px in prices:
            counts[min(bins - 1, int((px - low) / width))] += 1
        poc_i = max(range(bins), key=lambda i: counts[i])
        target = 0.7 * sum(counts)
        acc = counts[poc_i]
        lo_i = hi_i = poc_i
        while acc < target and (lo_i > 0 or hi_i < bins - 1):
            up = counts[hi_i + 1] if hi_i < bins - 1 else -1
            dn = counts[lo_i - 1] if lo_i > 0 else -1
            if up >= dn:
                hi_i += 1
                acc += counts[hi_i]
            else:
                lo_i -= 1
                acc += counts[lo_i]
        return low + (poc_i + 0.5) * width, low + lo_i * width, low + (hi_i + 1) * width

    @staticmethod
    def _level_rejection(
        prices: list[float], level: float, tol: float, side: str
    ) -> float | None:
        """Price probed a level and is turning away. Returns a structural stop or None.

        side="short": level is resistance (call wall / IV upper).
        side="long":  level is support (put wall / IV lower).
        """
        if level <= 0 or len(prices) < 8:
            return None
        recent = prices[-6:]
        cur, prev = prices[-1], prices[-2]
        if side == "short":
            probed = max(recent) >= level - tol
            held = max(recent) <= level + 2 * tol
            turning = cur < prev and level - 8 * tol <= cur <= level - 0.25 * tol
            return max(recent) + tol if (probed and held and turning) else None
        probed = min(recent) <= level + tol
        held = min(recent) >= level - 2 * tol
        turning = cur > prev and level + 0.25 * tol <= cur <= level + 8 * tol
        return min(recent) - tol if (probed and held and turning) else None

    def _aligned_deltas(self, prices: list[float]) -> tuple[list[float], list[int]]:
        deltas = list(self._delta_hist) + [self._cur_delta]
        n = min(len(deltas), len(prices))
        return prices[-n:], deltas[-n:]

    def update_settings(self, settings: StrategySettings) -> None:
        if (settings.symbol, settings.timeframe_seconds) != (self._settings.symbol, self._settings.timeframe_seconds):
            self.__init__(settings)
            return
        required_history = self._required_history(settings)
        if required_history > self._prices.maxlen:
            self._prices = deque(self._prices, maxlen=required_history)
            self._delta_hist = deque(self._delta_hist, maxlen=required_history)
        self._settings = settings

    def _orb_range(self, price: float, ts: float) -> tuple[float, float] | None:
        st = self._settings
        custom = int(st.orb_start_utc_min)
        index_session = custom < 0 and st.asset_class in {"futures", "indices"}
        tz = ZoneInfo("America/New_York") if index_session else timezone.utc
        clock = datetime.fromtimestamp(ts, tz)
        if index_session and clock.weekday() >= 5:
            return None
        minute = clock.hour * 60 + clock.minute
        start = min(1439, custom) if custom >= 0 else (570 if index_session else 0)
        end = min(1440, start + max(1, int(st.orb_range_min)))
        if self._opening_range and self._opening_range[0] != clock.date():
            self._opening_range = None
        if start <= minute < end:
            if self._opening_range:
                day, lo, hi, count = self._opening_range
                self._opening_range = day, min(lo, price), max(hi, price), count + 1
            else:
                # First bar inside the opening window starts the range (works for
                # any bar size, not only bars landing on the first minute).
                self._opening_range = clock.date(), price, price, 1
        elif minute >= end and self._opening_range:
            _, lo, hi, count = self._opening_range
            if count >= 3 and hi > lo:
                return lo, hi
        return None

    def _update_desk_trackers(self, price: float, now: float) -> None:
        """Track session ranges the close-only desk strategies need."""
        et = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
        d = et.date()
        minute = et.hour * 60 + et.minute
        if et.weekday() < 5 and 570 <= minute < 575:
            if self._first5 and self._first5[0] == d:
                o, h, l, _c = self._first5[1:5]
                self._first5 = (d, o, max(h, price), min(l, price), price)
            else:
                self._first5 = (d, price, price, price, price)
        if 1200 <= minute < 1440:
            if self._asia and self._asia[0] == d:
                self._asia = (d, max(self._asia[1], price), min(self._asia[2], price))
            else:
                self._asia = (d, price, price)
        if 120 <= minute < 300:
            if self._kz_date != d:
                self._kz_date = d
                self._kz_low = price
                self._kz_high = price
            else:
                lo = self._kz_low if self._kz_low is not None else price
                hi = self._kz_high if self._kz_high is not None else price
                self._kz_low = min(lo, price)
                self._kz_high = max(hi, price)
        bt = datetime.fromtimestamp(now, ZoneInfo("Europe/Bucharest"))
        bd = bt.date()
        for rh in (4, 6):
            if bt.hour < rh:
                cur = self._buch.get(rh)
                if cur and cur[0] == bd:
                    self._buch[rh] = (bd, max(cur[1], price), min(cur[2], price))
                else:
                    self._buch[rh] = (bd, price, price)
        if et.weekday() < 5 and 540 <= minute < 570:
            if self._premarket and self._premarket[0] == d:
                self._premarket = (d, max(self._premarket[1], price), min(self._premarket[2], price))
            else:
                self._premarket = (d, price, price)
        if et.weekday() < 5 and 570 <= minute < 960:
            if self._rth and self._rth[0] != d:
                self._prev_rth = self._rth
            if self._rth and self._rth[0] == d:
                self._rth = (d, max(self._rth[1], price), min(self._rth[2], price))
            else:
                self._rth = (d, price, price)
            if self._day_open is None or self._day_open[0] != d:
                self._day_open = (d, price)
        if et.weekday() < 5 and minute >= 600:
            if self._open10 is None or self._open10[0] != d:
                self._open10 = (d, price)

    def _track_hvn_bar(self, price: float, bucket: int) -> None:
        """Build completed OHLC bars from live ticks for HVN absorption."""
        px = float(price)
        if self._hvn_bar_bucket is None:
            self._hvn_bar_bucket = bucket
            self._hvn_bar = (px, px, px, px)
            return
        if bucket < self._hvn_bar_bucket:
            return
        if bucket > self._hvn_bar_bucket:
            o, h, l, c = self._hvn_bar
            self._hvn_bars.append((o, h, l, c, max(h - l, 1e-12)))
            tf_sec = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
            self._bar_history.append((float(self._hvn_bar_bucket) * float(tf_sec), o, h, l, c))
            self._hvn_bar_bucket = bucket
            self._hvn_bar = (px, px, px, px)
            return
        o, h, l, _c = self._hvn_bar
        self._hvn_bar = (o, max(h, px), min(l, px), px)

    def _desk_context(self, now: float) -> dict[str, Any]:
        et = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
        d = et.date()
        minute = et.hour * 60 + et.minute
        out: dict[str, Any] = {}
        if self._first5 and self._first5[0] == d and minute >= 575:
            out["first5"] = self._first5[1:5]
        if self._asia and self._asia[0] == d - timedelta(days=1):
            out["asia"] = (self._asia[2], self._asia[1])
        if self._kz_date == d and self._kz_low is not None and self._kz_high is not None:
            out["kz"] = (self._kz_low, self._kz_high)
        bt = datetime.fromtimestamp(now, ZoneInfo("Europe/Bucharest"))
        bd = bt.date()
        buch: dict[int, tuple[float, float]] = {}
        for rh, cur in self._buch.items():
            if cur[0] == bd:
                buch[rh] = (cur[1], cur[2])
        if buch:
            out["buch"] = buch
        if self._rth and self._rth[0] == d:
            out["rth"] = (self._rth[1], self._rth[2])
        if self._prev_rth and self._prev_rth[0] != d:
            out["prev_rth"] = (self._prev_rth[1], self._prev_rth[2])
        if self._premarket and self._premarket[0] == d:
            out["premarket"] = (self._premarket[1], self._premarket[2])
        if self._day_open and self._day_open[0] == d:
            out["day_open"] = self._day_open[1]
        if self._open10 and self._open10[0] == d:
            out["open10"] = self._open10[1]
        return out

    def _record_orb1m_bar(self, bucket_start_ts: float, close: float) -> None:
        """Record one completed 1m bar for the NY ORB close-only tracker."""
        et = datetime.fromtimestamp(bucket_start_ts, ZoneInfo("America/New_York"))
        d = et.date()
        minute = et.hour * 60 + et.minute
        if d != self._orb1m_day:
            self._orb1m_day = d
            self._orb1m_day_closes = []
            self._orb1m_range = None
            self._orb1m_last_day = None
            self._orb1m_entry_ts = None
            self._active_trail.pop("ny_orb_1m_trail", None)
            self._entry_ts.pop("ny_orb_1m_trail", None)
        if et.weekday() >= 5:
            return
        if 570 <= minute < 615:
            self._orb1m_day_closes.append(float(close))
        if minute >= 615 and self._orb1m_range is None and len(self._orb1m_day_closes) >= 30:
            lo = min(self._orb1m_day_closes); hi = max(self._orb1m_day_closes)
            if hi > lo:
                self._orb1m_range = (d, lo, hi)
        # Last 1 minute of each 5-minute bucket closes a completed 5m bar.
        if minute % 5 == 4:
            self._orb1m_5m_closes.append(float(close))

    def _orb1m_entry_signal(self, now: float, prices_done: list[float]) -> tuple[int, float, float | None, str] | None:
        if len(prices_done) < 2 or not self._orb1m_day_closes:
            return None
        et = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
        d = et.date(); minute = et.hour * 60 + et.minute
        if et.weekday() >= 5 or not (615 <= minute < 810):
            return None
        if self._orb1m_last_day == d or self._orb1m_range is None or self._orb1m_range[0] != d:
            return None
        if len(self._orb1m_5m_closes) < 21:
            return None
        closes5 = list(self._orb1m_5m_closes)
        e8 = ema(closes5, 8); e21 = ema(closes5, 21)
        if e8 is None or e21 is None:
            return None
        c = prices_done[-1]
        _, lo, hi = self._orb1m_range
        if c > hi and e8 > e21:
            self._orb1m_last_day = d
            return 1, lo, None, "NY ORB 1m long: first close above 45m range, 5m EMA8>EMA21"
        if c < lo and e8 < e21:
            self._orb1m_last_day = d
            return -1, hi, None, "NY ORB 1m short: first close below 45m range, 5m EMA8<EMA21"
        return None

    @staticmethod
    def _et_now(ts: float) -> datetime:
        return datetime.fromtimestamp(float(ts), ZoneInfo("America/New_York"))

    def _session_market_allowed(self) -> bool:
        """The two new setups were validated on futures/index/metal/energy only."""
        ac = str(getattr(self._settings, "asset_class", "") or "").strip().lower()
        sym = str(getattr(self._settings, "symbol", "") or "").upper().split(".")[0]
        sym = sym.replace("/", "").replace("-", "")
        if ac in {"crypto", "fx", "forex"}:
            return False
        crypto_prefixes = ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "BNB", "LTC", "LINK", "AVAX", "DOT")
        if sym.startswith(crypto_prefixes):
            return False
        allowed_prefixes = (
            "XAU", "XAG", "GOLD", "SILVER", "SPX", "NAS", "US30", "US500", "NDX", "US100",
            "USTEC", "DJ30", "WS30", "JP225", "GER", "DE40", "UK100", "DAX", "FTSE",
            "ES", "NQ", "YM", "RTY", "GC", "SI", "HG", "CL", "BZ", "NG", "MES", "MNQ",
            "USOIL", "UKOIL",
        )
        if sym.startswith(allowed_prefixes):
            return True
        if len(sym) == 6 and sym.isalpha():
            return False  # six-letter FX pair such as EURUSD / GBPUSD / USDJPY
        if ac in {"futures", "indices", "metals", "energy", "index", "commodity", "metal"}:
            return True
        return True

    @staticmethod
    def _series_ema(values: list[float], span: int) -> list[float]:
        if not values:
            return []
        alpha = 2.0 / (span + 1.0)
        out = [float(values[0])]
        for v in values[1:]:
            out.append((float(v) - out[-1]) * alpha + out[-1])
        return out

    @staticmethod
    def _series_atr(bars: list[tuple[float, float, float, float, float]], period: int = 14) -> list[float | None]:
        trs: list[float] = []
        prev_close: float | None = None
        for _ts, _o, h, l, c in bars:
            tr = (h - l) if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
            trs.append(max(float(tr), 1e-12))
            prev_close = float(c)
        out: list[float | None] = [None] * len(trs)
        if len(trs) < period:
            return out
        value = sum(trs[:period]) / period
        out[period - 1] = value
        for i in range(period, len(trs)):
            value = (value * (period - 1) + trs[i]) / period
            out[i] = value
        return out

    def _pattern_vector(self, bars: list[tuple[float, float, float, float, float]], i: int,
                        atr_series: list[float | None], ema20: list[float],
                        ema50: list[float], ema200: list[float], rsi_value: float) -> list[float]:
        """28-feature causal pattern vector (ATR-normalized, mirrored by side at query time)."""
        o = [b[1] for b in bars]; h = [b[2] for b in bars]
        l = [b[3] for b in bars]; c = [b[4] for b in bars]
        atr_i = max(float(atr_series[i] or 0.0), 1e-12)

        def clip(v: float, lim: float) -> float:
            return max(-lim, min(lim, v))

        feats: list[float] = []
        for k in range(10):
            if k == 0:
                v = (c[i] - c[i - 1]) if i >= 1 else 0.0
            else:
                j = i - k
                v = (c[j] - c[j - 1]) if j >= 1 else 0.0
            feats.append(clip(v / atr_i, 6.0))
        for k in range(1, 4):
            idx = i - k + 1
            if idx >= 0:
                rng = h[idx] - l[idx]
                feats.extend([
                    clip(rng / atr_i, 6.0),
                    clip((c[idx] - o[idx]) / atr_i, 6.0),
                    clip((c[idx] - l[idx]) / max(rng, 1e-12) - 0.5, 0.5),
                ])
            else:
                feats.extend([0.0, 0.0, 0.0])
        atr50_vals = [x for x in atr_series[max(0, i - 49): i + 1] if x is not None]
        atr50 = (sum(atr50_vals) / len(atr50_vals)) if atr50_vals else atr_i
        feats.append(clip(atr_i / max(atr50, 1e-12), 5.0))
        feats.append(clip((ema50[i] - ema200[i]) / atr_i, 6.0))
        feats.append(clip((c[i] - ema20[i]) / atr_i, 6.0))
        feats.append(clip((rsi_value - 50.0) / 50.0, 1.0))
        et_tz = ZoneInfo("America/New_York")
        day = datetime.fromtimestamp(bars[i][0], et_tz).date()
        day_hi, day_lo = -math.inf, math.inf
        typical: list[float] = []
        prev_dates: dict[object, list[int]] = {}
        for j in range(i + 1):
            dj = datetime.fromtimestamp(bars[j][0], et_tz).date()
            if dj == day:
                day_hi = max(day_hi, h[j]); day_lo = min(day_lo, l[j])
                typical.append((h[j] + l[j] + c[j]) / 3.0)
            elif dj < day:
                prev_dates.setdefault(dj, []).append(j)
        vwap = (sum(typical) / len(typical)) if typical else c[i]
        feats.append(clip((c[i] - vwap) / atr_i, 6.0))
        day_range = clip((day_hi - day_lo) / atr_i, 20.0) if day_hi > day_lo else 0.0
        prev_range = 0.0
        if prev_dates:
            pd = max(prev_dates)
            idxs = prev_dates[pd]
            prev_range = clip((max(h[j] for j in idxs) - min(l[j] for j in idxs)) / atr_i, 20.0)
        feats.extend([day_range, prev_range, 1.0])  # 1.0 = neutral volume ratio proxy
        atr_hist = [x for x in atr_series[max(0, i - 199): i + 1] if x is not None]
        atr_pct = (sum(1 for x in atr_hist if x <= atr_i) / len(atr_hist)) if len(atr_hist) >= 30 else 0.5
        feats.append(atr_pct)
        return feats

    def _backfill_analog_pool(self) -> None:
        """Build the causal same-market analog pool from seeded OHLC history."""
        bars = list(self._bar_history)
        if len(bars) < 240:
            return
        closes = [b[4] for b in bars]
        atr_s = self._series_atr(bars, 14)
        ema20 = self._series_ema(closes, 20)
        ema50 = self._series_ema(closes, 50)
        ema200 = self._series_ema(closes, 200)
        closes_by_ts = {b[0]: b[4] for b in bars}
        et_tz = ZoneInfo("America/New_York")
        pool: list[tuple[float, list[float], float, float]] = []
        for i in range(220, len(bars)):
            ts_i, _o, _h, _l, close_i = bars[i]
            atr_i = atr_s[i]
            if atr_i is None or atr_i <= 0:
                continue
            et_i = datetime.fromtimestamp(ts_i, et_tz)
            minute_i = et_i.hour * 60 + et_i.minute
            if et_i.weekday() >= 5 or not (570 <= minute_i < 720):
                continue
            target_ts = ts_i + 16 * 900.0
            future_close = closes_by_ts.get(target_ts)
            if future_close is None:
                continue
            rv = rsi(closes[:i + 1], 14)
            feat = self._pattern_vector(bars, i, atr_s, ema20, ema50, ema200, rv)
            try:
                from bot.costs import round_trip_cost_price
                cst = float(round_trip_cost_price(self._settings.symbol, close_i, {}))
            except Exception:  # noqa: BLE001 - fee estimate is best effort
                cst = close_i * 0.0002
            raw_ret = (future_close - close_i) / atr_i
            pool.append((target_ts, feat, raw_ret, max(0.0, cst) / atr_i))
        self._analog_pool = pool[-1200:]
        self._analog_pending = []

    def _update_analog_pool(self, now: float) -> None:
        """Record morning 15m bars and label them 16 bars later (strictly causal)."""
        bars = list(self._bar_history)
        if len(bars) < 220:
            return
        last_ts = bars[-1][0]
        closes_by_ts = {b[0]: b[4] for b in bars}
        keep: list[dict[str, Any]] = []
        for rec in self._analog_pending:
            target_ts = rec["ts"] + 16 * 900.0
            if last_ts + 1e-6 < target_ts:
                keep.append(rec)
                continue
            future_close = closes_by_ts.get(target_ts)
            if future_close is not None:
                raw_ret = (future_close - rec["close"]) / max(rec["atr"], 1e-12)
                self._analog_pool.append((target_ts, rec["feat"], raw_ret, rec["cost"]))
        self._analog_pending = keep[-120:]
        if len(self._analog_pool) > 1200:
            self._analog_pool = self._analog_pool[-1200:]
        last = bars[-1]
        et = self._et_now(last[0])
        minute = et.hour * 60 + et.minute
        if et.weekday() >= 5 or not (570 <= minute < 720):
            return
        if any(abs(rec["ts"] - last_ts) < 1e-6 for rec in self._analog_pending):
            return
        closes = [b[4] for b in bars]
        atr_s = self._series_atr(bars, 14)
        if atr_s[-1] is None:
            return
        ema20 = self._series_ema(closes, 20)
        ema50 = self._series_ema(closes, 50)
        ema200 = self._series_ema(closes, 200)
        rv = rsi(closes, 14)
        feat = self._pattern_vector(bars, len(bars) - 1, atr_s, ema20, ema50, ema200, rv)
        close = float(last[4])
        atr_i = max(float(atr_s[-1]), close * 1e-12)
        try:
            from bot.costs import round_trip_cost_price
            cst = float(round_trip_cost_price(self._settings.symbol, close, {}))
        except Exception:  # noqa: BLE001 - fee estimate is best effort
            cst = close * 0.0002
        self._analog_pending.append({
            "ts": float(last_ts), "close": close, "atr": atr_i,
            "cost": max(0.0, cst) / atr_i, "feat": feat,
        })

    def _analog_check(self, side: int, feat: list[float], decision_ts: float) -> tuple[bool, float, float, int]:
        """Same-market causal analog filter: K=10 nearest, fam>=0.30, weighted WR>=0.45."""
        eligible = [rec for rec in self._analog_pool if rec[0] <= decision_ts - 86400.0 + 1e-6]
        if len(eligible) < 10:
            return True, 0.0, 0.0, len(eligible)  # unfiltered warm-up, same as research
        dir_mask = [True] * 10 + [False, True, True] * 3 + [False, True, True, True, True, False, False, False, False]
        scored: list[tuple[float, float]] = []
        for _label_ts, pfeat, raw_ret, cost in eligible:
            if len(pfeat) != len(feat):
                continue
            total = 0.0
            for a, b, dm in zip(pfeat, feat, dir_mask):
                diff = a - b
                if side < 0 and dm:
                    diff = -diff
                total += diff * diff
            dist = math.sqrt(total / max(len(feat), 1)) + 1e-9
            sim = math.exp(-dist)
            win = 1.0 if (side * raw_ret - cost) > 0.0 else 0.0
            scored.append((sim, win))
        if len(scored) < 10:
            return True, 0.0, 0.0, len(scored)
        scored.sort(key=lambda x: -x[0])
        top = scored[:10]
        wsum = sum(s + 1e-9 for s, _w in top)
        fam = sum(s for s, _w in top) / len(top)
        wr = sum((s + 1e-9) * w for s, w in top) / wsum if wsum > 0 else 0.0
        return (fam >= 0.30 and wr >= 0.45), fam, wr, len(eligible)

    def _expansion_signal(self, prices_done: list[float], now: float) -> dict[str, Any] | None:
        if not self._session_market_allowed():
            return None
        tf = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
        if tf != 900:
            return None
        bars = list(self._bar_history)
        if len(bars) < 220 or not prices_done:
            return None
        bucket = self._timeframe_bucket_for(now)
        expected_ts = float((bucket - 1) * tf)
        if abs(bars[-1][0] - expected_ts) > 1.0:
            return None
        sig_et = self._et_now(bars[-1][0])
        sig_min = sig_et.hour * 60 + sig_et.minute
        if sig_et.weekday() >= 5 or not (570 <= sig_min < 720):
            return None
        if self._expansion_day == sig_et.date():
            return None
        closes = [b[4] for b in bars]
        ema20 = self._series_ema(closes, 20)
        ema50 = self._series_ema(closes, 50)
        ema200 = self._series_ema(closes, 200)
        atr_s = self._series_atr(bars, 14)
        atr_last = atr_s[-1]
        if atr_last is None or atr_last <= 0:
            return None
        atr = float(atr_last)
        spread = (ema50[-1] - ema200[-1]) / atr
        if spread > 0.642:
            return None  # do not chase an over-extended trend
        _ts, o, h, l, c = bars[-1]
        rng = h - l
        body = c - o
        if rng <= 0:
            return None
        roc8 = (c - closes[-9]) if len(closes) >= 9 else 0.0
        rv = rsi(closes, 14)
        clv = (c - l) / rng
        long_ok = (ema20[-1] > ema50[-1] > ema200[-1] and roc8 > 0 and body > 0
                   and abs(body) >= 1.4 * atr and rng >= 1.5 * atr and clv >= 0.70 and rv <= 80.0)
        short_ok = (ema20[-1] < ema50[-1] < ema200[-1] and roc8 < 0 and body < 0
                    and abs(body) >= 1.4 * atr and rng >= 1.5 * atr and clv <= 0.30 and rv >= 20.0)
        side = 1 if long_ok else (-1 if short_ok else 0)
        if side == 0:
            return None
        stop = (l - 0.15 * atr) if side > 0 else (h + 0.15 * atr)
        entry = float(prices_done[-1])
        risk = side * (entry - stop)
        if not (risk > 0 and risk < entry * 0.08):
            return None
        feat = self._pattern_vector(bars, len(bars) - 1, atr_s, ema20, ema50, ema200, rv)
        passed, fam, wr, n_pool = self._analog_check(side, feat, float(bars[-1][0]))
        if not passed:
            return None
        self._expansion_day = sig_et.date()
        target = entry + side * 4.0 * risk
        rules = SMART_EXIT_RULES.get("expansion_thrust_15m", {})
        note = (f"15m expansion {'long' if side > 0 else 'short'} · analog "
                f"{('warmup' if n_pool < 10 else f'fam {fam:.2f} wr {wr:.0%}')}")
        return {
            "side": side, "stop": stop, "target": target, "note": note,
            "partial_at_r": float(rules.get("partial_at_r", 0.5)),
            "partial_fraction": float(rules.get("partial_fraction", 0.33)),
            "scale_in_at_r": float(rules.get("scale_in_at_r", 1.0)),
            "scale_in_fraction": float(rules.get("scale_in_fraction", 0.25)),
            "max_hold_bars": int(rules.get("max_hold_bars", 16)),
        }

    def _orb_tick(self, price: float, modes: tuple[str, ...], now: float, bucket: int,
                  tick_size: float = 0.0) -> dict[str, StrategySignal]:
        orb_modes = tuple(m for m in ("orb_retest_5m", "orb_retest_momentum_5m") if m in modes)
        if not orb_modes or self._safe_timeframe_seconds(self._settings.timeframe_seconds) != 300:
            return {}
        if not self._session_market_allowed():
            return {}
        hits: dict[str, StrategySignal] = {}
        if self._orb_eval_bucket != bucket:
            self._orb_eval_bucket = bucket
            for m in list(self._orb_pending):
                if self._orb_pending[m].get("bucket") != bucket:
                    self._orb_pending.pop(m, None)
            bars = list(self._bar_history)
            expected_ts = float((bucket - 1) * 300)
            if bars and abs(bars[-1][0] - expected_ts) <= 1.0 and len(bars) >= 201:
                sig_ts, _o, sh, sl, sc = bars[-1]
                sig_et = self._et_now(sig_ts)
                d = sig_et.date()
                sig_min = sig_et.hour * 60 + sig_et.minute
                if sig_et.weekday() < 5 and 630 <= sig_min < 660:
                    et_parts = [self._et_now(b[0]) for b in bars]
                    range_idx = [j for j, e in enumerate(et_parts)
                                 if e.date() == d and 570 <= e.hour * 60 + e.minute < 630]
                    if len(range_idx) == 12:
                        rhi = max(bars[j][2] for j in range_idx)
                        rlo = min(bars[j][3] for j in range_idx)
                        rng = rhi - rlo
                        closes = [b[4] for b in bars]
                        atr_s = self._series_atr(bars, 14)
                        atr_end = atr_s[range_idx[-1]]
                        atrb = atr_s[-1]
                        if rng > 0 and atr_end and atrb and atr_end > 0:
                            ema50 = self._series_ema(closes, 50)
                            ema200 = self._series_ema(closes, 200)
                            if rng <= 6.0 * float(atr_end):
                                side = 1 if sc > rhi else (-1 if sc < rlo else 0)
                                trend_ok = ((side > 0 and ema50[-1] > ema200[-1]) or
                                            (side < 0 and ema50[-1] < ema200[-1]))
                                if side != 0 and trend_ok:
                                    atr = float(atrb)
                                    level = rhi if side > 0 else rlo
                                    stop = (rlo - 0.6 * atr) if side > 0 else (rhi + 0.6 * atr)
                                    first_open = bars[range_idx[0]][1]
                                    first_close = bars[range_idx[-1]][4]
                                    atr_prev = atr_s[-21] if len(atr_s) >= 21 else None
                                    fh_align = side * (first_close - first_open) > 0
                                    expansion = (atr_prev is not None and atr_prev > 0
                                                 and atr / float(atr_prev) >= 1.063)
                                    for m in orb_modes:
                                        if self._orb_day.get(m) == d:
                                            continue
                                        if m == "orb_retest_momentum_5m" and not (fh_align and expansion):
                                            continue
                                        self._orb_pending[m] = {
                                            "side": side, "level": level, "stop": stop,
                                            "atr": atr, "bucket": bucket, "day": d,
                                        }
                                        self._orb_day[m] = d
        for m in orb_modes:
            pend = self._orb_pending.get(m)
            if not pend:
                continue
            if pend.get("bucket") != bucket:
                self._orb_pending.pop(m, None)
                continue
            side = int(pend["side"]); level = float(pend["level"]); stop = float(pend["stop"])
            through = float(tick_size) if (math.isfinite(float(tick_size)) and float(tick_size) > 0) else max(abs(level) * 1e-5, 1e-9)
            triggered = False
            if side > 0:
                if price <= stop:
                    self._orb_pending.pop(m, None); continue
                triggered = price <= level - through
            else:
                if price >= stop:
                    self._orb_pending.pop(m, None); continue
                triggered = price >= level + through
            if not triggered:
                continue
            self._orb_pending.pop(m, None)
            risk = side * (price - stop)
            if not (risk > 0):
                continue
            rr = 1.25 if m == "orb_retest_momentum_5m" else 0.5
            target = price + side * rr * risk
            sig = StrategySignal(
                entry_signal=side, quality_score=0.85, estimated_stop_price=stop,
                target_price=target, atr=float(pend.get("atr") or 0.0),
                timeframe_bucket=bucket, note=f"5m opening-range retest {'long' if side > 0 else 'short'}",
            )
            if m == "orb_retest_momentum_5m":
                sig.partial_at_r = 0.5
                sig.partial_fraction = 0.33
                sig.trail_distance = 0.5 * risk
                sig.trail_activation = 0.5 * risk
                sig.trail_lock_in = 0.0
            hits[m] = sig
        return hits

    def update_price(self, price: float, *, event_timestamp: float | None = None,
                     tick_size: float = 0.0) -> StrategySignal:
        mode = self._settings.strategy_mode
        return self.update_modes(price, (mode,), event_timestamp=event_timestamp,
                                 tick_size=tick_size)[mode]

    def update_modes(self, price: float, modes: tuple[str, ...], *,
                     event_timestamp: float | None = None,
                     once_per_bucket: bool = False,
                     tick_size: float = 0.0) -> dict[str, StrategySignal]:
        now = event_timestamp if event_timestamp is not None else time.time()
        bucket = self._timeframe_bucket_for(now)
        new_bucket = bucket != self._current_bucket
        if not math.isfinite(price) or price <= 0 or (self._current_bucket is not None and bucket < self._current_bucket):
            return {m: StrategySignal() for m in modes}
        tf_seconds = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
        orb_mode_active = any(m == "ny_orb_1m_trail" for m in modes)
        if self._current_bucket is None:
            self._current_bucket = bucket
            self._prices.append(float(price))
        elif bucket != self._current_bucket:
            old_bucket = self._current_bucket
            old_close = float(self._prices[-1]) if self._prices else float(price)
            self._current_bucket = bucket
            self._delta_hist.append(self._cur_delta)
            self._cur_delta = 0
            self._prices.append(float(price))
            if orb_mode_active and tf_seconds == 60 and old_bucket * 60 < bucket * 60:
                self._record_orb1m_bar(old_bucket * 60.0, old_close)
        else:
            self._prices[-1] = float(price)
        tick_px = float(price)
        if self._last_tick_price is not None:
            if tick_px > self._last_tick_price:
                self._cur_delta += 1
            elif tick_px < self._last_tick_price:
                self._cur_delta -= 1
        self._last_tick_price = tick_px
        self._update_desk_trackers(tick_px, now)
        self._track_hvn_bar(tick_px, bucket)
        if new_bucket and "expansion_thrust_15m" in modes:
            self._update_analog_pool(now)
        # Tick-triggered opening-range retest: checked on every tick, not only
        # at bar close, and before the once-per-bucket early return.
        pending_hits = self._orb_tick(tick_px, modes, now, bucket, tick_size)
        orb_modes = ("orb_ma_trend", "orb15_breakout", "rapid_orb_ny")
        orb = self._orb_range(tick_px, now) if any(m in orb_modes for m in modes) else None
        if once_per_bucket and not new_bucket:
            return pending_hits

        warm_modes = tuple(m for m in modes if len(self._prices) >= self._mode_minimum(m))
        if not warm_modes:
            return {**{m: StrategySignal(timeframe_bucket=bucket) for m in modes}, **pending_hits}
        # Only the modes that are actually warm drive the indicator set; the rest
        # come back as "still arming" instead of holding the warm ones hostage.
        required = max(self._mode_minimum(m) for m in warm_modes)
        # The shared indicator block below always needs these bars, even when
        # only a light mode (rapid_fire_sar) is warm.
        required = max(
            required,
            self._settings.supertrend_atr_period + 1,
            RSI_PERIOD + 1,
            self._settings.ema_fast_period + 1,
            self._settings.ema_slow_period + 1,
        )
        if len(self._prices) < required:
            return {**{m: StrategySignal(timeframe_bucket=bucket) for m in modes}, **pending_hits}

        prices = list(self._prices)
        supertrend_lines, directions = supertrend_from_closes(
            prices,
            self._settings.supertrend_atr_period,
            self._settings.supertrend_multiplier,
            use_wilder=self._settings.supertrend_use_wilder,
        )
        atr_values = atr_from_closes(
            prices,
            self._settings.supertrend_atr_period,
            use_wilder=self._settings.supertrend_use_wilder,
        )
        current_line = supertrend_lines[-1]
        current_direction = directions[-1]
        previous_direction = self._last_non_zero(directions[:-1])
        sma_value = sma(prices, self._settings.sma_period) if len(prices) >= self._settings.sma_period else None
        ema_fast_value = ema(prices, self._settings.ema_fast_period)
        ema_slow_value = ema(prices, self._settings.ema_slow_period)
        previous_ema_fast_value = ema(prices[:-1], self._settings.ema_fast_period)
        previous_ema_slow_value = ema(prices[:-1], self._settings.ema_slow_period)
        current_price = prices[-1]
        previous_price = prices[-2]
        rsi_value = rsi(prices, RSI_PERIOD)
        breakout_reference = prices[-(BREAKOUT_LOOKBACK + 1) : -1]
        recent_high = max(breakout_reference)
        recent_low = min(breakout_reference)
        atr_value = atr_values[-1] if atr_values[-1] is not None else None
        quality_score = self._quality_score(
            current_price=current_price,
            sma_value=sma_value,
            supertrend_line=current_line,
            current_direction=current_direction,
            previous_direction=previous_direction,
            atr_value=atr_value,
        )

        if current_line is None:
            waiting = StrategySignal(
                supertrend_line=current_line,
                supertrend_direction=current_direction,
                sma_value=sma_value,
                quality_score=quality_score,
                estimated_stop_price=current_line,
                ema_fast_value=ema_fast_value,
                ema_slow_value=ema_slow_value,
                timeframe_bucket=bucket,
            )
            return {**{m: waiting for m in modes}, **pending_hits}

        bullish_cross = (
            previous_ema_fast_value <= previous_ema_slow_value
            and ema_fast_value > ema_slow_value
        )
        bearish_cross = (
            previous_ema_fast_value >= previous_ema_slow_value
            and ema_fast_value < ema_slow_value
        )
        desk_ctx = self._desk_context(now) if any(m in DESK_STRATEGIES for m in modes) else {}
        results: dict[str, StrategySignal] = {}
        for mode in modes:
            if mode not in warm_modes:
                results[mode] = StrategySignal(
                    supertrend_line=current_line,
                    supertrend_direction=current_direction,
                    sma_value=sma_value,
                    quality_score=quality_score,
                    ema_fast_value=ema_fast_value,
                    ema_slow_value=ema_slow_value,
                    timeframe_bucket=bucket,
                    atr=atr_value,
                    note=f"arming ({len(self._prices)}/{self._mode_minimum(mode)})",
                )
                continue
            entry_signal = 0
            note = ""
            # Stop reference defaults to supertrend line; advanced setups override it
            # so risk sizing aligns with their structural invalidation level.
            stop_reference: float | None = current_line
            quality_override: float | None = None
            target: float | None = None
            exp_extra: dict[str, Any] | None = None

            if str(mode).startswith("pa_"):
                # Learned price-action setup (bot/discovery.py): judge the last
                # completed bar on the first tick of a new bar, enter at this price.
                learned = None
                try:
                    from bot import discovery
                    learned = discovery.mode_params(mode)
                except Exception:  # noqa: BLE001 - learned modes must never break other modes
                    learned = None
                if learned and new_bucket and len(self._bar_history) >= 40:
                    bars_d = [{"t": b[0], "o": b[1], "h": b[2], "l": b[3], "c": b[4]}
                              for b in self._bar_history]
                    lsig = discovery.template_signal(
                        str(learned.get("template") or ""), learned.get("params") or {},
                        bars_d, len(bars_d) - 1)
                    if lsig is not None:
                        entry_signal = int(lsig["side"])
                        stop_reference = float(lsig["stop"])
                        target = float(lsig["target"])
                        quality_override = float(lsig.get("quality") or 0.6)
                        note = f"Market Memory: {learned.get('title') or mode} ({lsig.get('note') or ''})".strip()

            if mode in COH_MODE_PARAMS:
                # Code of Honor winners from the 11,139-variant research:
                # NY kill hours 6-9 AM MST (13:00-16:00 UTC), HTF POI + LTF
                # sweep + D-flip, stop beyond the swept leg, 3R target.
                clock = datetime.fromtimestamp(now, ZoneInfo("America/Phoenix"))
                if 6 <= clock.hour < 9:
                    coh_sig = _coh_close_signal(mode, prices, atr_value)
                    if coh_sig is not None:
                        entry_signal, stop_reference, target, note = coh_sig

            if mode in DESK_STRATEGIES:
                desk_sig = None
                if mode == "expansion_thrust_15m":
                    if new_bucket:
                        exp_sig = self._expansion_signal(prices, now)
                        if exp_sig is not None:
                            exp_extra = exp_sig
                            desk_sig = (exp_sig["side"], exp_sig["stop"], exp_sig["target"], exp_sig["note"])
                elif mode in BAR_CLOSE_MODES:
                    # Bar-close only: judge the completed bar on the first tick
                    # of the new bar. The live entry fills at this new bar open,
                    # which matches the next-bar-entry backtest.
                    if new_bucket and len(prices) >= 2:
                        if mode == "hvn_absorption":
                            desk_sig = _desk_close_signal(mode, prices[:-1], atr_value, now, self._settings,
                                                          orb=orb, bars=list(self._hvn_bars), **desk_ctx)
                        else:
                            desk_sig = _desk_close_signal(mode, prices[:-1], atr_value, now, self._settings,
                                                          orb=orb, **desk_ctx)
                elif mode not in ("ny_orb_1m_trail", "orb_retest_5m", "orb_retest_momentum_5m"):
                    desk_sig = _desk_close_signal(mode, prices, atr_value, now, self._settings,
                                                  orb=orb, **desk_ctx)
                if desk_sig is not None and mode == "hvn_absorption":
                    # One trade per HVN level per ET day (price bucket = 0.25 ATR).
                    et_day = datetime.fromtimestamp(now, ZoneInfo("America/New_York")).date().toordinal()
                    if self._hvn_seen_day != et_day:
                        self._hvn_seen_day = et_day
                        self._hvn_seen_levels.clear()
                    atr_lvl = max(float(atr_value or 0.0), current_price * 1e-6)
                    sig_close = float(prices[-2]) if len(prices) >= 2 else current_price
                    key = (et_day, int(round(sig_close / max(0.25 * atr_lvl, 1e-9))))
                    if key in self._hvn_seen_levels:
                        desk_sig = None
                    else:
                        self._hvn_seen_levels.add(key)
                if desk_sig is not None:
                    entry_signal, stop_reference, target, note = desk_sig

            if mode == "ny_orb_1m_trail":
                if new_bucket and len(prices) >= 2:
                    orb_sig = self._orb1m_entry_signal(now, prices[:-1])
                    if orb_sig is not None:
                        entry_signal, stop_reference, target, note = orb_sig

            if mode == "supertrend_flip_sma_filter":
                if current_direction > 0 and current_price > sma_value and previous_direction < 0:
                    entry_signal = 1
                elif current_direction < 0 and current_price < sma_value and previous_direction > 0:
                    entry_signal = -1

            elif mode == "ema_rsi_momentum":
                if bullish_cross and current_price > sma_value and rsi_value >= RSI_BULL_THRESHOLD:
                    entry_signal = 1
                elif bearish_cross and current_price < sma_value and rsi_value <= RSI_BEAR_THRESHOLD:
                    entry_signal = -1

            elif mode == "ema_retest_continuation":
                bullish_retest = (
                    ema_fast_value > ema_slow_value
                    and previous_price <= ema_fast_value
                    and current_price > ema_fast_value
                )
                bearish_retest = (
                    ema_fast_value < ema_slow_value
                    and previous_price >= ema_fast_value
                    and current_price < ema_fast_value
                )
                if bullish_retest and current_price > sma_value:
                    entry_signal = 1
                elif bearish_retest and current_price < sma_value:
                    entry_signal = -1

            elif mode == "breakout_sma_momentum":
                if (
                    current_price > recent_high
                    and current_price > sma_value
                    and ema_fast_value > ema_slow_value
                ):
                    entry_signal = 1
                elif (
                    current_price < recent_low
                    and current_price < sma_value
                    and ema_fast_value < ema_slow_value
                ):
                    entry_signal = -1

            elif mode == "liquidity_sweep_reversal":
                # SMC: Look for a sweep of recent swing high/low followed by an
                # immediate reclaim back inside the prior range. This is the
                # 'stop hunt + reversal' pattern.
                lookback = max(8, int(getattr(self._settings, "swing_lookback", 20)))
                swing_high = find_swing_high(prices, lookback)
                swing_low = find_swing_low(prices, lookback)
                atr_buf = atr_value or (current_price * 0.0005)
                if swing_high is not None and swing_low is not None:
                    bull_sweep = (
                        previous_price > swing_low  # was inside range
                        and min(prices[-3:]) <= swing_low  # swept the low
                        and current_price > swing_low  # reclaimed
                        and rsi_value > 35  # not in capitulation
                    )
                    bear_sweep = (
                        previous_price < swing_high
                        and max(prices[-3:]) >= swing_high
                        and current_price < swing_high
                        and rsi_value < 65
                    )
                    if bull_sweep:
                        entry_signal = 1
                        stop_reference = min(prices[-3:]) - atr_buf * 0.25
                        note = f"sweep-low @ {swing_low:.5f} reclaimed"
                    elif bear_sweep:
                        entry_signal = -1
                        stop_reference = max(prices[-3:]) + atr_buf * 0.25
                        note = f"sweep-high @ {swing_high:.5f} reclaimed"

            elif mode == "order_block_reversal":
                # SMC order block continuation: price returns to the origin of
                # the last impulse (demand/supply zone) and rejects with trend.
                atr_buf = atr_value or (current_price * 0.0005)
                lookback = max(8, int(getattr(self._settings, "swing_lookback", 20)))
                swing_high = find_swing_high(prices, lookback)
                swing_low = find_swing_low(prices, lookback)
                bullish_ob = (
                    ema_fast_value > ema_slow_value
                    and current_price > sma_value
                    and previous_price <= ema_slow_value + atr_buf * 0.35
                    and current_price > ema_slow_value
                    and current_price > previous_price
                )
                bearish_ob = (
                    ema_fast_value < ema_slow_value
                    and current_price < sma_value
                    and previous_price >= ema_slow_value - atr_buf * 0.35
                    and current_price < ema_slow_value
                    and current_price < previous_price
                )
                if bullish_ob:
                    entry_signal = 1
                    stop_reference = min(previous_price, ema_slow_value) - atr_buf * 0.5
                    target = swing_high if swing_high and swing_high > current_price else current_price + atr_buf * 3.0
                    note = "OB long: demand retest in uptrend"
                elif bearish_ob:
                    entry_signal = -1
                    stop_reference = max(previous_price, ema_slow_value) + atr_buf * 0.5
                    target = swing_low if swing_low and swing_low < current_price else current_price - atr_buf * 3.0
                    note = "OB short: supply retest in downtrend"

            elif mode == "ronin_trinity":
                # Code of Honor - Perfect Trinity: HTF POI + LTF liquidity sweep
                # + D-flip (shift in order flow). NY kill hours 6-9 AM MST
                # (America/Phoenix, no DST) = 13:00-16:00 UTC. Missing any leg = no trade.
                st = self._settings
                clock = datetime.fromtimestamp(now, ZoneInfo("America/Phoenix"))
                in_killzone = 6 <= clock.hour < 9
                if not in_killzone:
                    entry_signal = 0
                else:
                    htf_zone = float(getattr(st, "htf_zone", 0.0) or 0.0)
                    gex_call = float(getattr(st, "gex_call_wall", 0.0) or 0.0)
                    gex_put = float(getattr(st, "gex_put_wall", 0.0) or 0.0)
                    iv_hi = float(getattr(st, "iv_upper", 0.0) or 0.0)
                    iv_lo = float(getattr(st, "iv_lower", 0.0) or 0.0)
                    lookback = max(8, int(getattr(st, "swing_lookback", 20)))
                    swing_high = find_swing_high(prices, lookback)
                    swing_low = find_swing_low(prices, lookback)
                    atr_buf = atr_value or (current_price * 0.0005)
                    poi_levels = [lvl for lvl in (htf_zone, gex_call, gex_put, iv_hi, iv_lo) if lvl > 0]
                    if not poi_levels and swing_high is not None and swing_low is not None:
                        # No marked levels: use the HTF swing liquidity pools as POIs.
                        poi_levels = [swing_high, swing_low]
                    if not poi_levels or swing_high is None or swing_low is None:
                        entry_signal = 0
                    else:
                        tol = max(current_price * float(getattr(st, "level_tolerance_pct", 0.05)) / 100.0,
                                  atr_buf * 0.5, 1e-9)
                        near_poi = any(abs(current_price - lvl) <= tol * 3 for lvl in poi_levels)
                        if not near_poi:
                            entry_signal = 0
                        else:
                            swept_bar_low = min(prices[-3:])
                            swept_bar_high = max(prices[-3:])
                            bar_mid = (swept_bar_high + swept_bar_low) / 2.0
                            bull_flip = current_direction > 0 or (
                                ema_fast_value > ema_slow_value and current_price > previous_price)
                            bear_flip = current_direction < 0 or (
                                ema_fast_value < ema_slow_value and current_price < previous_price)
                            bull_sweep = (
                                previous_price > swing_low
                                and swept_bar_low <= swing_low
                                and current_price > bar_mid
                                and bull_flip
                            )
                            bear_sweep = (
                                previous_price < swing_high
                                and swept_bar_high >= swing_high
                                and current_price < bar_mid
                                and bear_flip
                            )
                            if bull_sweep:
                                stop_reference = swept_bar_low - atr_buf * 0.25
                                target = swing_high if swing_high > current_price else current_price + atr_buf * 3.0
                                risk = current_price - stop_reference
                                reward = target - current_price
                                if risk > 0 and (reward / risk) >= 1.0:
                                    entry_signal = 1
                                    note = f"Trinity long: swept low {swing_low:.5f}, reclaimed mid {bar_mid:.5f}"
                            elif bear_sweep:
                                stop_reference = swept_bar_high + atr_buf * 0.25
                                target = swing_low if swing_low < current_price else current_price - atr_buf * 3.0
                                risk = stop_reference - current_price
                                reward = current_price - target
                                if risk > 0 and (reward / risk) >= 1.0:
                                    entry_signal = -1
                                    note = f"Trinity short: swept high {swing_high:.5f}, reclaimed mid {bar_mid:.5f}"

            elif mode == "bollinger_mean_revert":
                bb_period = max(10, int(getattr(self._settings, "bollinger_period", 20)))
                bb_std = float(getattr(self._settings, "bollinger_std", 2.0))
                lower, mid, upper = bollinger_bands(prices, bb_period, bb_std)
                if previous_price < lower and current_price > lower and rsi_value < 40:
                    entry_signal = 1
                    stop_reference = lower - (upper - lower) * 0.1
                    note = f"BB-revert long: closed back above lower {lower:.5f}"
                elif previous_price > upper and current_price < upper and rsi_value > 60:
                    entry_signal = -1
                    stop_reference = upper + (upper - lower) * 0.1
                    note = f"BB-revert short: closed back below upper {upper:.5f}"

            elif mode == "macd_trend_pullback":
                macd_value, signal_value, hist = macd(
                    prices,
                    int(getattr(self._settings, "macd_fast", 12)),
                    int(getattr(self._settings, "macd_slow", 26)),
                    int(getattr(self._settings, "macd_signal", 9)),
                )
                try:
                    prev_macd, prev_signal, _ = macd(
                        prices[:-1],
                        int(getattr(self._settings, "macd_fast", 12)),
                        int(getattr(self._settings, "macd_slow", 26)),
                        int(getattr(self._settings, "macd_signal", 9)),
                    )
                except ValueError:
                    prev_macd, prev_signal = macd_value, signal_value
                bullish_cross_macd = prev_macd <= prev_signal and macd_value > signal_value
                bearish_cross_macd = prev_macd >= prev_signal and macd_value < signal_value
                if bullish_cross_macd and current_price > sma_value:
                    entry_signal = 1
                    note = f"MACD bullish cross hist={hist:.5f}"
                elif bearish_cross_macd and current_price < sma_value:
                    entry_signal = -1
                    note = f"MACD bearish cross hist={hist:.5f}"

            elif mode == "donchian_breakout":
                don_period = max(10, int(getattr(self._settings, "donchian_period", 20)))
                d_low, d_mid, d_high = donchian_channels(prices, don_period)
                if current_price > d_high and ema_fast_value > ema_slow_value:
                    entry_signal = 1
                    stop_reference = d_mid
                    note = f"Donchian break {d_high:.5f}"
                elif current_price < d_low and ema_fast_value < ema_slow_value:
                    entry_signal = -1
                    stop_reference = d_mid
                    note = f"Donchian break {d_low:.5f}"

            elif mode == "vwap_reversion":
                vwap_period = max(10, int(getattr(self._settings, "vwap_period", 30)))
                vwap_value = rolling_vwap(prices, vwap_period)
                atr_buf = atr_value or (current_price * 0.0005)
                stretch = (current_price - vwap_value) / max(atr_buf, 1e-9)
                if stretch < -1.5 and current_price > previous_price:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 1.5
                    note = f"VWAP stretch={stretch:.2f}σ"
                elif stretch > 1.5 and current_price < previous_price:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 1.5
                    note = f"VWAP stretch={stretch:.2f}σ"

            elif mode == "engulfing_reversal":
                atr_buf = atr_value or (current_price * 0.0005)
                if is_bullish_engulfing(prices) and rsi_value < 45:
                    entry_signal = 1
                    stop_reference = min(prices[-3:]) - atr_buf * 0.25
                    note = "Bullish engulfing"
                elif is_bearish_engulfing(prices) and rsi_value > 55:
                    entry_signal = -1
                    stop_reference = max(prices[-3:]) + atr_buf * 0.25
                    note = "Bearish engulfing"

            # ================================================================
            # HIGH-WIN-RATE MEAN-REVERSION FAMILY
            # Public claims for these (Connors/Alvarez RSI(2), Cumulative RSI,
            # Double-7s, Williams %R pullbacks, 3-down-bars) are 65%+ win rate
            # on trend-filtered pullbacks. They trade WITH the SMA trend filter
            # and fade short-term exhaustion. Win rate is only half the story:
            # these tend to have small winners / large losers, so keep the
            # stop reasonably wide and judge by expectancy, not win rate.
            # ================================================================
            elif mode == "rsi2_reversion":
                rsi2 = rsi(prices, 2)
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and rsi2 < 10.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"RSI(2)={rsi2:.1f} oversold in uptrend"
                elif current_price < sma_value and rsi2 > 90.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"RSI(2)={rsi2:.1f} overbought in downtrend"

            elif mode == "cum_rsi2_reversion":
                rsi2_now = rsi(prices, 2)
                rsi2_prev = rsi(prices[:-1], 2)
                cum_rsi = rsi2_now + rsi2_prev
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and cum_rsi < 35.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"CumRSI(2)={cum_rsi:.1f} <35 in uptrend"
                elif current_price < sma_value and cum_rsi > 165.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"CumRSI(2)={cum_rsi:.1f} >165 in downtrend"

            elif mode == "double_seven_reversion":
                # Compare with the six PRIOR closes: including the current bar
                # in the window made the test trivially true.
                prior6 = prices[-7:-1]
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and current_price < min(prior6):
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = "Double-7: 7-bar closing low in uptrend"
                elif current_price < sma_value and current_price > max(prior6):
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = "Double-7: 7-bar closing high in downtrend"

            elif mode == "williams_r_reversion":
                wr_period = 14
                wr_window = prices[-wr_period:]
                prev_wr_window = prices[-(wr_period + 1):-1]
                hi, lo = max(wr_window), min(wr_window)
                p_hi, p_lo = max(prev_wr_window), min(prev_wr_window)
                wr_now = -100.0 * (hi - current_price) / (hi - lo) if hi > lo else -50.0
                wr_prev = -100.0 * (p_hi - previous_price) / (p_hi - p_lo) if p_hi > p_lo else -50.0
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and wr_prev < -80.0 <= wr_now:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"Williams %R({wr_period}) exit of oversold {wr_now:.0f}"
                elif current_price < sma_value and wr_prev > -20.0 >= wr_now:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"Williams %R({wr_period}) exit of overbought {wr_now:.0f}"

            elif mode == "three_bar_pullback":
                atr_buf = atr_value or (current_price * 0.0005)
                three_down = prices[-4] > prices[-3] > prices[-2] > prices[-1]
                three_up = prices[-4] < prices[-3] < prices[-2] < prices[-1]
                if current_price > sma_value and three_down and rsi(prices, 3) < 30.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = "3 consecutive lower closes in uptrend"
                elif current_price < sma_value and three_up and rsi(prices, 3) > 70.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = "3 consecutive higher closes in downtrend"

            # ================================================================
            # OPTIONS-LEVEL / PROFILE / ORDER-FLOW FAMILY
            # GEX walls, gamma flip and IV walls are NOT derivable from a price
            # stream - set them with /setlevels from your options-data tool.
            # POC / value area use time-at-price (no volume feed). "Order flow"
            # is a tick-rule delta proxy (up-ticks minus down-ticks), not real
            # bid/ask volume. Strategies that need an unset level stay flat.
            # ================================================================
            elif mode in {
                "call_wall_rejection",
                "put_wall_bounce",
                "gex_wall_breakout",
                "gamma_flip_regime",
                "iv_wall_fade",
                "value_area_reentry",
                "poc_magnet",
                "orderflow_delta_divergence",
                "orderflow_stacked_imbalance",
                "confluence_master",
            }:
                st = self._settings
                call_wall = float(getattr(st, "gex_call_wall", 0.0) or 0.0)
                put_wall = float(getattr(st, "gex_put_wall", 0.0) or 0.0)
                flip = float(getattr(st, "gex_flip", 0.0) or 0.0)
                iv_hi = float(getattr(st, "iv_upper", 0.0) or 0.0)
                iv_lo = float(getattr(st, "iv_lower", 0.0) or 0.0)
                tol = current_price * float(getattr(st, "level_tolerance_pct", 0.05)) / 100.0
                tol = max(tol, 1e-9)
                atr_buf = atr_value or (current_price * 0.0005)
                rsi5 = rsi(prices, 5)

                profile = None
                prof_n = max(60, int(getattr(st, "profile_lookback", 300)))
                if len(prices) >= 61:
                    profile = self._volume_profile(prices[-(prof_n + 1):-1])
                d_prices, d_vals = self._aligned_deltas(prices)
                d_len = max(8, int(getattr(st, "delta_lookback", 20)))

                def _delta_divergence() -> int:
                    if len(d_prices) < d_len + 3:
                        return 0
                    w, dw = d_prices[-d_len:], d_vals[-d_len:]
                    cum: list[float] = []
                    running = 0.0
                    for v in dw:
                        running += v
                        cum.append(running)
                    head = w[:-3]
                    i_low = head.index(min(head))
                    i_high = head.index(max(head))
                    if w[-1] < w[i_low] and cum[-1] > cum[i_low] and sum(dw[-3:]) > 0:
                        return 1
                    if w[-1] > w[i_high] and cum[-1] < cum[i_high] and sum(dw[-3:]) < 0:
                        return -1
                    return 0

                if mode == "call_wall_rejection":
                    stop = self._level_rejection(prices, call_wall, tol, "short")
                    if stop is not None:
                        entry_signal, stop_reference = -1, stop
                        note = f"Call wall rejection @ {call_wall:.2f}"

                elif mode == "put_wall_bounce":
                    stop = self._level_rejection(prices, put_wall, tol, "long")
                    if stop is not None:
                        entry_signal, stop_reference = 1, stop
                        note = f"Put wall bounce @ {put_wall:.2f}"

                elif mode == "gex_wall_breakout":
                    if (
                        call_wall > 0
                        and all(px > call_wall + tol for px in prices[-3:])
                        and prices[-4] <= call_wall + tol
                        and ema_fast_value > ema_slow_value
                    ):
                        entry_signal, stop_reference = 1, call_wall - tol
                        note = f"Call wall {call_wall:.2f} broken - gamma squeeze long"
                    elif (
                        put_wall > 0
                        and all(px < put_wall - tol for px in prices[-3:])
                        and prices[-4] >= put_wall - tol
                        and ema_fast_value < ema_slow_value
                    ):
                        entry_signal, stop_reference = -1, put_wall + tol
                        note = f"Put wall {put_wall:.2f} broken - dealer-short-gamma flush"

                elif mode == "gamma_flip_regime":
                    if flip > 0:
                        if current_price > flip + tol and rsi5 < 35 and current_price > previous_price:
                            entry_signal, stop_reference = 1, flip - tol
                            note = f"Above gamma flip {flip:.2f}: dip bought"
                        elif (
                            current_price < flip - tol
                            and rsi5 > 65
                            and current_price < previous_price
                            and ema_fast_value < ema_slow_value
                        ):
                            entry_signal, stop_reference = -1, flip + tol
                            note = f"Below gamma flip {flip:.2f}: rally sold"

                elif mode == "iv_wall_fade":
                    stop_s = self._level_rejection(prices, iv_hi, tol, "short")
                    stop_l = self._level_rejection(prices, iv_lo, tol, "long")
                    if stop_s is not None:
                        entry_signal, stop_reference = -1, stop_s
                        note = f"IV upper wall fade @ {iv_hi:.2f}"
                    elif stop_l is not None:
                        entry_signal, stop_reference = 1, stop_l
                        note = f"IV lower wall fade @ {iv_lo:.2f}"

                elif mode == "value_area_reentry":
                    if profile is not None:
                        poc, val, vah = profile
                        if previous_price < val <= current_price < poc and min(prices[-6:]) < val:
                            entry_signal = 1
                            stop_reference = min(prices[-6:]) - tol
                            note = f"VA re-entry long (VAL {val:.2f} -> POC {poc:.2f})"
                        elif previous_price > vah >= current_price > poc and max(prices[-6:]) > vah:
                            entry_signal = -1
                            stop_reference = max(prices[-6:]) + tol
                            note = f"VA re-entry short (VAH {vah:.2f} -> POC {poc:.2f})"

                elif mode == "poc_magnet":
                    if profile is not None:
                        poc, val, vah = profile
                        if (
                            val < current_price <= poc - 0.5 * (poc - val)
                            and rsi5 < 35
                            and current_price > previous_price
                        ):
                            entry_signal, stop_reference = 1, val - tol
                            target = poc
                            note = f"POC magnet long -> {poc:.2f}"
                        elif (
                            poc + 0.5 * (vah - poc) <= current_price < vah
                            and rsi5 > 65
                            and current_price < previous_price
                        ):
                            entry_signal, stop_reference = -1, vah + tol
                            target = poc
                            note = f"POC magnet short -> {poc:.2f}"

                elif mode == "orderflow_delta_divergence":
                    div = _delta_divergence()
                    if div > 0:
                        entry_signal, stop_reference = 1, min(prices[-3:]) - tol
                        note = "Delta divergence: lower low, buyers absorbing"
                    elif div < 0:
                        entry_signal, stop_reference = -1, max(prices[-3:]) + tol
                        note = "Delta divergence: higher high, sellers absorbing"

                elif mode == "orderflow_stacked_imbalance":
                    if len(d_vals) >= 3:
                        last3 = d_vals[-3:]
                        if (
                            all(v >= 2 for v in last3)
                            and current_price > max(prices[-11:-1])
                            and ema_fast_value > ema_slow_value
                        ):
                            entry_signal, stop_reference = 1, min(prices[-4:]) - tol
                            note = f"Stacked buy imbalance {last3}"
                        elif (
                            all(v <= -2 for v in last3)
                            and current_price < min(prices[-11:-1])
                            and ema_fast_value < ema_slow_value
                        ):
                            entry_signal, stop_reference = -1, max(prices[-4:]) + tol
                            note = f"Stacked sell imbalance {last3}"

                elif mode == "confluence_master":
                    longs: list[str] = []
                    shorts: list[str] = []
                    loc_long = loc_short = False
                    long_stop: float | None = None
                    short_stop: float | None = None
                    for lvl, tag, sd in (
                        (put_wall, "put wall", "long"),
                        (iv_lo, "IV low", "long"),
                        (call_wall, "call wall", "short"),
                        (iv_hi, "IV high", "short"),
                    ):
                        stp = self._level_rejection(prices, lvl, tol, sd)
                        if stp is None:
                            continue
                        if sd == "long":
                            longs.append(tag)
                            loc_long = True
                            long_stop = stp if long_stop is None else min(long_stop, stp)
                        else:
                            shorts.append(tag)
                            loc_short = True
                            short_stop = stp if short_stop is None else max(short_stop, stp)
                    if profile is not None:
                        poc, val, vah = profile
                        if min(prices[-6:]) <= val + tol and val - 2 * tol <= current_price < poc and current_price > previous_price:
                            longs.append("VAL")
                            loc_long = True
                        if max(prices[-6:]) >= vah - tol and poc < current_price <= vah + 2 * tol and current_price < previous_price:
                            shorts.append("VAH")
                            loc_short = True
                    div = _delta_divergence()
                    if div > 0 or (len(d_vals) >= 3 and sum(d_vals[-3:]) > 0 and current_price > previous_price):
                        longs.append("delta")
                    if div < 0 or (len(d_vals) >= 3 and sum(d_vals[-3:]) < 0 and current_price < previous_price):
                        shorts.append("delta")
                    if flip > 0:
                        if current_price > flip:
                            longs.append("above flip")
                        elif current_price < flip:
                            shorts.append("below flip")
                    if rsi5 < 35 and current_price > previous_price:
                        longs.append("RSI turn")
                    if rsi5 > 65 and current_price < previous_price:
                        shorts.append("RSI turn")
                    if loc_long and len(longs) >= 3 and len(longs) >= len(shorts):
                        entry_signal = 1
                        stop_reference = long_stop if long_stop is not None else current_price - atr_buf * 2.0
                        quality_override = min(1.0, 0.35 + 0.15 * len(longs))
                        note = "Confluence long: " + " + ".join(longs)
                    elif loc_short and len(shorts) >= 3:
                        entry_signal = -1
                        stop_reference = short_stop if short_stop is not None else current_price + atr_buf * 2.0
                        quality_override = min(1.0, 0.35 + 0.15 * len(shorts))
                        note = "Confluence short: " + " + ".join(shorts)

            elif mode == "rapid_fire_sar":
                # Stop-and-reverse micro-range, not the Parabolic SAR indicator.
                n = max(2, min(len(prices) - 2, int(self._settings.rapid_bars)))
                window = prices[-(n + 2):-2]
                lo, hi = min(window), max(window)
                buf = max(0.1 * (atr_value or 0.0), current_price * 1e-7)
                if previous_price <= hi + buf < current_price:
                    entry_signal, stop_reference = 1, lo - buf
                elif previous_price >= lo - buf > current_price:
                    entry_signal, stop_reference = -1, hi + buf
                note = "micro-range break"

            elif mode == "rapid_fire_pullback":
                buf = atr_value or current_price * 0.0005
                if ema_fast_value > ema_slow_value and current_price > sma_value and previous_price <= previous_ema_fast_value < current_price and previous_price >= previous_ema_slow_value - buf:
                    entry_signal, stop_reference = 1, min(prices[-4:-1]) - 0.25 * buf
                elif ema_fast_value < ema_slow_value and current_price < sma_value and previous_price >= previous_ema_fast_value > current_price and previous_price <= previous_ema_slow_value + buf:
                    entry_signal, stop_reference = -1, max(prices[-4:-1]) + 0.25 * buf
                note = "trend pullback reclaim"

            elif mode == "vwap_gamma_fade":
                st = self._settings
                n = max(10, int(st.vwap_period))
                prior = prices[-(n + 1):-1]
                mean = rolling_vwap(prior, n)  # close-only proxy, not true volume-weighted price
                width = max(1.0, st.vwap_dev_sigma) * pstdev(prior)
                flip = st.gex_flip
                if mean and width > 0 and flip > 0:
                    if current_price > flip:
                        # Above gamma flip: dealers damp moves -> buy the lower-band reclaim.
                        if previous_price <= mean - width and current_price > mean - width:
                            entry_signal, stop_reference, target = 1, min(prices[-3:]) - 0.2 * width, mean
                    else:
                        # Below gamma flip: rallies get sold -> fade the upper-band rejection.
                        if previous_price >= mean + width and current_price < mean + width:
                            entry_signal, stop_reference, target = -1, max(prices[-3:]) + 0.2 * width, mean
                note = "VWAP proxy stretch vs gamma flip"

            elif mode == "orb_ma_trend":
                if orb is not None:
                    lo, hi = orb
                    if previous_price <= hi < current_price and current_price > sma_value and ema_fast_value > ema_slow_value:
                        entry_signal, stop_reference = 1, lo
                    elif previous_price >= lo > current_price and current_price < sma_value and ema_fast_value < ema_slow_value:
                        entry_signal, stop_reference = -1, hi
                note = "opening-range break with MA trend"

            elif mode == "ema_cross_sma_filter":
                if bullish_cross and current_price > sma_value:
                    entry_signal = 1
                elif bearish_cross and current_price < sma_value:
                    entry_signal = -1

            elif mode == "rapid_trend_flip":
                # Always-in stop-and-reverse, exactly the reference videos:
                # hold a direction with a trailing stop behind the best price,
                # and turn the stop-out into an entry in the new direction.
                # This mode fires on STATE, not on a rare cross event, so the
                # scanner always has a fresh setup to take.
                trail = max(
                    (atr_value or 0.0) * max(0.05, float(getattr(self._settings, "flip_trail_atr", 1.0))),
                    current_price * 1e-6,
                )
                trend = 1 if ema_fast_value >= ema_slow_value else -1
                bias = trend
                if getattr(self._settings, "flip_use_trend_filter", False) and current_direction:
                    bias = trend if current_direction == trend else 0
                if bias and new_bucket:
                    # One attempt per bar: the all-out scanner asks once per
                    # bucket anyway, and the single engine polls 5x a second -
                    # without this it would fire an entry on every poll.
                    entry_signal = bias
                    stop_reference = current_price - bias * trail
                    note = ("always-in " + ("long" if bias > 0 else "short")
                            + (f" · trail {trail:.4g}" if atr_value else ""))

            trail_distance = None
            trail_activation = None
            trail_lock_in = None
            trail_only = False
            exit_now = False
            if mode in TRAIL_R_MODES:
                if entry_signal and stop_reference is not None:
                    risk = abs(current_price - stop_reference)
                    if risk > 0:
                        self._active_trail[mode] = (0.8 * risk, 1.0 * risk, 0.0)
                        self._entry_ts[mode] = now
                    target = None
                tr = self._active_trail.get(mode)
                if tr is not None:
                    trail_distance, trail_activation, trail_lock_in = tr
                    trail_only = True
                max_bars = MODE_MAX_HOLD_BARS.get(mode)
                if max_bars and mode in self._entry_ts:
                    if now - self._entry_ts[mode] >= max_bars * max(1, tf_seconds):
                        exit_now = True
            elif mode in MODE_MAX_HOLD_BARS:
                if entry_signal and stop_reference is not None:
                    self._entry_ts[mode] = now
                max_bars = MODE_MAX_HOLD_BARS.get(mode)
                if max_bars and mode in self._entry_ts:
                    if now - self._entry_ts[mode] >= max_bars * max(1, tf_seconds):
                        exit_now = True

            if mode in ("orb_retest_5m", "orb_retest_momentum_5m"):
                et_now = self._et_now(now)
                et_min = et_now.hour * 60 + et_now.minute
                if et_now.weekday() >= 5 or et_min >= 960 or et_min < 570:
                    exit_now = True  # flat before the cash close

            manual_sl = float(getattr(self._settings, "stop_loss_points", 0.0) or 0.0)
            unusable = stop_reference is None or (current_price - stop_reference) * entry_signal <= 0
            if entry_signal and unusable and manual_sl <= 0:
                stop_reference = structure_stop(
                    prices, entry_signal, atr_value,
                    max(8, int(getattr(self._settings, "swing_lookback", 20))),
                ) or stop_reference

            results[mode] = StrategySignal(
                entry_signal=entry_signal,
                supertrend_line=current_line,
                supertrend_direction=current_direction,
                sma_value=sma_value,
                quality_score=quality_override if quality_override is not None else quality_score,
                estimated_stop_price=stop_reference,
                ema_fast_value=ema_fast_value,
                ema_slow_value=ema_slow_value,
                timeframe_bucket=bucket,
                note=note,
                atr=atr_value,
                target_price=target,
                trail_distance=trail_distance,
                trail_activation=trail_activation,
                trail_lock_in=trail_lock_in,
                trail_only=trail_only,
                exit_now=exit_now,
                partial_at_r=float(exp_extra["partial_at_r"]) if exp_extra else 0.0,
                partial_fraction=float(exp_extra["partial_fraction"]) if exp_extra else 0.0,
                scale_in_at_r=float(exp_extra["scale_in_at_r"]) if exp_extra else 0.0,
                scale_in_fraction=float(exp_extra["scale_in_fraction"]) if exp_extra else 0.0,
                max_hold_bars=int(exp_extra["max_hold_bars"]) if exp_extra else 0,
            )
        results.update(pending_hits)
        return results

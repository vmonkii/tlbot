"""Order-flow rules built from the broker's own OHLCV bars.

What the reels show
  * Volume Profile: how much volume traded at each price.
  * Volume Delta: who pushed the move, buyers or sellers.
  * Footprint / absorption: heavy volume that does not move price.

Footprint data
  The broker API has /trade/history (OHLCV bars) and /trade/quotes (best
  bid/ask), but no traded buy/sell volume. bot.footprint supplies real
  footprint bars from free Dukascopy ticks or tickstream CME futures ticks
  (and Databento when a key is set). When a footprint bar matches a broker
  bar, its real delta and POC fields replace the proxy below. Without a
  footprint bar the module still builds honest broker-bar views:
    * daily volume profile (POC, VAH, VAL) from the previous New York
      session, using the broker bar's high-low range for volume placement;
    * bar delta proxy: buy = volume * (close-low)/range,
      sell = volume * (high-close)/range;
    * absorption: volume spike with a narrow range and a close against the
      move (delta divergence).

Footprint bars also carry POC/VAH/VAL. The `of_fp_poc` rules arm on a bar
closing away from POC (short below, long above). Live trading arms the level
in bot.poc_watch and enters only when a broker quote touches POC inside the
touch window; replay fills at that POC touch (or at the bar open when a later
bar opens through the level).

Bar-close rules read COMPLETED bars only and enter at the next bar open.
Every rule uses a fixed stop/target with no trailing. Costs use the measured
spread fraction.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")
MAX_AGE_MS = {60: 20_000, 300: 45_000, 900: 60_000}
DEFAULT_BINS = 24
DEFAULT_VA = 0.70


def _ordered(bars: list[dict[str, Any]]) -> dict[str, np.ndarray] | None:
    try:
        rows = sorted(bars, key=lambda b: float(b["t"]))
        o = np.array([float(b["o"]) for b in rows], dtype=float)
        h = np.array([float(b["h"]) for b in rows], dtype=float)
        l = np.array([float(b["l"]) for b in rows], dtype=float)
        c = np.array([float(b["c"]) for b in rows], dtype=float)
        v = np.array([float(b.get("v", 0.0) or 0.0) for b in rows], dtype=float)
        t = np.array([int(float(b["t"])) for b in rows], dtype=np.int64)
    except (KeyError, TypeError, ValueError):
        return None
    if len(c) == 0 or not np.isfinite(o).all() or not np.isfinite(h).all() \
            or not np.isfinite(l).all() or not np.isfinite(c).all():
        return None
    if (np.minimum.reduce([o, h, l, c]) <= 0).any() or (h < l).any():
        return None
    v = np.maximum(np.nan_to_num(v, nan=0.0, posinf=0.0, neginf=0.0), 0.0)
    return {"o": o, "h": h, "l": l, "c": c, "v": v, "t": t}


def _ema(values: np.ndarray, span: int) -> np.ndarray:
    n = len(values)
    if n == 0:
        return values.copy()
    k = 2.0 / (span + 1.0)
    out = np.empty(n, dtype=float)
    out[0] = float(values[0])
    for i in range(1, n):
        out[i] = float(values[i]) * k + out[i - 1] * (1.0 - k)
    return out


def _wilder(values: np.ndarray, period: int) -> np.ndarray:
    n = len(values)
    if n == 0:
        return values.copy()
    a = 1.0 / float(period)
    out = np.empty(n, dtype=float)
    out[0] = float(values[0])
    for i in range(1, n):
        out[i] = float(values[i]) * a + out[i - 1] * (1.0 - a)
    return out


def _atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(c)
    if n == 0:
        return np.empty(0, dtype=float)
    pc = np.concatenate(([c[0]], c[:-1]))
    tr = np.maximum.reduce([h - l, np.abs(h - pc), np.abs(l - pc)])
    return np.maximum(_wilder(tr, period), 1e-12)


def _rsi(c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    if n == 0:
        return np.empty(0, dtype=float)
    diff = np.diff(c, prepend=c[0])
    up = _wilder(np.where(diff > 0, diff, 0.0), period)
    dn = _wilder(np.where(diff < 0, -diff, 0.0), period)
    return 100.0 - 100.0 / (1.0 + up / np.maximum(dn, 1e-12))


def _clv(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray) -> np.ndarray:
    rng = h - l
    safe = np.where(rng > 0, rng, 1.0)
    return np.clip(np.where(rng > 0, (2.0 * c - h - l) / safe, 0.0), -1.0, 1.0)


def _sma(values: np.ndarray, period: int) -> np.ndarray:
    n = len(values)
    if n == 0:
        return values.copy()
    cs = np.concatenate(([0.0], np.cumsum(values)))
    out = np.empty(n, dtype=float)
    out[:period - 1] = np.nan
    if n >= period:
        out[period - 1:] = (cs[period:] - cs[:-period]) / float(period)
    return out


def _rolling_prev_min(arr: np.ndarray, d: int) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if d <= 0 or n < d:
        return out
    win = np.lib.stride_tricks.sliding_window_view(arr, d)
    out[d:] = win[: n - d].min(axis=1)
    return out


def _rolling_prev_max(arr: np.ndarray, d: int) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if d <= 0 or n < d:
        return out
    win = np.lib.stride_tricks.sliding_window_view(arr, d)
    out[d:] = win[: n - d].max(axis=1)
    return out


def _rolling_sum_prev(arr: np.ndarray, d: int) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if d <= 0 or n < d:
        return out
    cs = np.concatenate(([0.0], np.cumsum(arr)))
    out[d - 1:] = cs[d:] - cs[:-d]
    return out


def _ny_dates(t: np.ndarray) -> list:
    return [datetime.fromtimestamp(int(x) / 1000.0, tz=NY).date() for x in t]


def _hour_of(ts_ms: int) -> int:
    return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=NY).hour


def _profile(lo: float, hi: float, l: np.ndarray, h: np.ndarray, v: np.ndarray,
             bins: int = DEFAULT_BINS, value_area: float = DEFAULT_VA) -> tuple[float, float, float] | None:
    """POC, VAH, VAL from bars, placing each bar's volume across its high-low range."""
    if not (hi > lo):
        return None
    total_v = float(v.sum())
    if total_v <= 0:
        v = np.ones_like(v)
        total_v = float(len(v))
    span = hi - lo
    a = np.clip(((l - lo) / span * bins).astype(int), 0, bins - 1)
    b = np.clip(((h - lo) / span * bins).astype(int), 0, bins - 1)
    hist = np.zeros(bins, dtype=float)
    for ai, bi, vi in zip(a, b, v):
        hist[ai:bi + 1] += float(vi) / float(bi - ai + 1)
    poc_bin = int(hist.argmax())
    target = float(value_area) * total_v
    cum = float(hist[poc_bin])
    lo_i = hi_i = poc_bin
    while cum < target and (lo_i > 0 or hi_i < bins - 1):
        left = float(hist[lo_i - 1]) if lo_i > 0 else -1.0
        right = float(hist[hi_i + 1]) if hi_i < bins - 1 else -1.0
        if right >= left:
            hi_i += 1
            cum += right
        else:
            lo_i -= 1
            cum += left
    w = span / bins
    poc_px = lo + (poc_bin + 0.5) * w
    val = lo + lo_i * w
    vah = lo + (hi_i + 1) * w
    return float(poc_px), float(vah), float(val)


def _prior_session_profiles(dates: list, h: np.ndarray, l: np.ndarray, v: np.ndarray,
                            days: int = 1, bins: int = DEFAULT_BINS,
                            value_area: float = DEFAULT_VA) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """POC/VAH/VAL of the previous `days` complete New York sessions, per bar."""
    n = len(h)
    poc = np.full(n, np.nan, dtype=float)
    vah = np.full(n, np.nan, dtype=float)
    val = np.full(n, np.nan, dtype=float)
    grouped: dict[Any, list[int]] = {}
    for i, x in enumerate(dates):
        grouped.setdefault(x, []).append(i)
    udates = sorted(grouped)
    idx_by_day = {d: np.array(v, dtype=int) for d, v in grouped.items()}
    for pos, d in enumerate(udates):
        if pos < days:
            continue
        prev_days = udates[pos - days:pos]
        idx = np.concatenate([idx_by_day[pd] for pd in prev_days]) if days > 1 else idx_by_day[prev_days[0]]
        if len(idx) < 3:
            continue
        lo = float(l[idx].min())
        hi = float(h[idx].max())
        prof = _profile(lo, hi, l[idx], h[idx], v[idx], bins=bins, value_area=value_area)
        if prof is None:
            continue
        p, vh, vl = prof
        cur = idx_by_day[d]
        poc[cur] = p
        vah[cur] = vh
        val[cur] = vl
    return poc, vah, val


def build_features(parsed: dict[str, np.ndarray], *, profile_days: tuple[int, ...] = (1, 2),
                   bins: int = DEFAULT_BINS, value_area: float = DEFAULT_VA,
                   footprint: dict[str, np.ndarray] | None = None) -> dict[str, Any]:
    """All indicator arrays shared by the order-flow rules and the scanner.

    When true footprint delta is aligned to these bars, it replaces the
    bar-shape delta proxy on the matched bars. Missing bars keep the proxy.
    """
    o, h, l, c, v, t = parsed["o"], parsed["h"], parsed["l"], parsed["c"], parsed["v"], parsed["t"]
    n = len(c)
    clv = _clv(o, h, l, c)
    delta_proxy = clv * v
    delta = delta_proxy
    fp_has = np.zeros(n, dtype=bool)
    fp_delta = np.zeros(n, dtype=float)
    fp_ratio = np.zeros(n, dtype=float)
    fp_poc_imb = np.zeros(n, dtype=float)
    fp_poc_delta = np.zeros(n, dtype=float)
    fp_buy_levels = np.zeros(n, dtype=float)
    fp_sell_levels = np.zeros(n, dtype=float)
    fp_poc = np.zeros(n, dtype=float)
    fp_vah = np.zeros(n, dtype=float)
    fp_val = np.zeros(n, dtype=float)
    if footprint is not None:
        try:
            has = np.asarray(footprint.get("has"), dtype=bool)
            if len(has) == n:
                def _fp(name: str) -> np.ndarray:
                    arr = np.asarray(footprint.get(name, np.zeros(n)), dtype=float)
                    return arr if len(arr) == n else np.zeros(n, dtype=float)
                fp_has = has
                fp_delta = _fp("delta")
                fp_ratio = _fp("delta_ratio")
                fp_poc_imb = _fp("poc_imb")
                fp_poc_delta = _fp("poc_delta")
                fp_buy_levels = _fp("buy_levels")
                fp_sell_levels = _fp("sell_levels")
                fp_poc = _fp("poc")
                fp_vah = _fp("vah")
                fp_val = _fp("val")
                delta = np.where(fp_has, fp_delta, delta_proxy)
        except (TypeError, ValueError):
            pass
    dates = _ny_dates(t)
    vol_avg = _sma(v, 50)
    f: dict[str, Any] = {
        "o": o, "h": h, "l": l, "c": c, "v": v, "t": t, "n": n,
        "atr": _atr(h, l, c, 14), "clv": clv, "delta": delta,
        "delta_proxy": delta_proxy,
        "fp_has": fp_has, "fp_delta": fp_delta, "fp_ratio": fp_ratio,
        "fp_poc_imb": fp_poc_imb, "fp_poc_delta": fp_poc_delta,
        "fp_buy_levels": fp_buy_levels, "fp_sell_levels": fp_sell_levels,
        "fp_poc": fp_poc, "fp_vah": fp_vah, "fp_val": fp_val,
        "vol_avg": vol_avg,
        "vol_ratio": np.where(vol_avg > 0, v / np.where(vol_avg > 0, vol_avg, 1.0), 0.0),
        "dates": dates,
        "ema20": _ema(c, 20), "ema50": _ema(c, 50), "ema200": _ema(c, 200),
        "rsi2": _rsi(c, 2), "rsi3": _rsi(c, 3), "rsi5": _rsi(c, 5),
        "profiles": {},
        "_hours": {},
        "_rolling": {},
    }
    for days in profile_days:
        f["profiles"][int(days)] = _prior_session_profiles(dates, h, l, v, days=int(days),
                                                           bins=bins, value_area=value_area)
    return f


def _profile_arrays(f: dict[str, Any], days: int, bins: int = DEFAULT_BINS,
                    value_area: float = DEFAULT_VA) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    key = int(days)
    got = f["profiles"].get(key)
    if got is None:
        dates = f["dates"]
        got = _prior_session_profiles(dates, f["h"], f["l"], f["v"], days=key,
                                      bins=bins, value_area=value_area)
        f["profiles"][key] = got
    return got


def _entry_hours(f: dict[str, Any], tf_seconds: int) -> np.ndarray:
    key = int(tf_seconds)
    got = f["_hours"].get(key)
    if got is None:
        tf_ms = key * 1000
        got = np.array([_hour_of(int(x) + tf_ms) for x in f["t"]], dtype=int)
        f["_hours"][key] = got
    return got


def _roll(f: dict[str, Any], name: str, fn, arr_key: str, d: int) -> np.ndarray:
    key = (name, arr_key, int(d))
    got = f["_rolling"].get(key)
    if got is None:
        got = fn(f[arr_key], int(d))
        f["_rolling"][key] = got
    return got


def _vwap(f: dict[str, Any], length: int) -> np.ndarray:
    key = ("vwap", int(length))
    got = f["_rolling"].get(key)
    if got is None:
        tp = (f["h"] + f["l"] + f["c"]) / 3.0
        pv = tp * f["v"]
        cs_pv = np.concatenate(([0.0], np.cumsum(pv)))
        cs_v = np.concatenate(([0.0], np.cumsum(f["v"])))
        n = f["n"]
        out = np.full(n, np.nan, dtype=float)
        if n >= length:
            sv = cs_v[length:] - cs_v[:-length]
            out[length - 1:] = np.where(sv > 0, (cs_pv[length:] - cs_pv[:-length]) / np.where(sv > 0, sv, 1.0), tp[length - 1:])
        f["_rolling"][key] = out
        got = out
    return got


def _first(mask: np.ndarray) -> np.ndarray:
    out = mask.copy()
    if len(out) > 1:
        out[1:] &= ~mask[:-1]
    return out


def _base_masks(rule: dict[str, Any], f: dict[str, Any], tf_seconds: int) -> tuple[np.ndarray, np.ndarray]:
    """Boolean long/short trigger masks for the rule family (before filters)."""
    kind = str(rule.get("kind") or "")
    n = int(f["n"])
    o, h, l, c, v = f["o"], f["h"], f["l"], f["c"], f["v"]
    atr = f["atr"]
    long_m = np.zeros(n, dtype=bool)
    short_m = np.zeros(n, dtype=bool)
    if kind == "of_rsi":
        period = int(rule.get("rsi_period", 2))
        rsi = f.get(f"rsi{period}")
        if rsi is None:
            rsi = _rsi(c, period)
            f[f"rsi{period}"] = rsi
        lo = float(rule.get("rsi_lo", 10.0))
        hi = 100.0 - lo
        long_m = _first(rsi < lo)
        short_m = _first(rsi > hi)
    elif kind == "of_ema":
        fast = int(rule.get("ema_fast", 20))
        slow = int(rule.get("ema_slow", 50))
        ef = f.get(f"ema{fast}")
        if ef is None:
            ef = _ema(c, fast)
            f[f"ema{fast}"] = ef
        es = f.get(f"ema{slow}")
        if es is None:
            es = _ema(c, slow)
            f[f"ema{slow}"] = es
        touch = float(rule.get("touch", 0.1))
        long_m = _first((ef > es) & (l <= ef + touch * atr) & (c > ef) & (c > o))
        short_m = _first((ef < es) & (h >= ef - touch * atr) & (c < ef) & (c < o))
    elif kind == "of_poc":
        days = int(rule.get("prof_days", 1))
        poc, _vah, _val = _profile_arrays(f, days, int(rule.get("bins", DEFAULT_BINS)),
                                          float(rule.get("va", DEFAULT_VA)))
        touch = float(rule.get("touch", 0.1))
        ok = np.isfinite(poc)
        long_m = _first(ok & (l <= poc + touch * atr) & (c > poc) & (c > o))
        short_m = _first(ok & (h >= poc - touch * atr) & (c < poc) & (c < o))
    elif kind == "of_va":
        days = int(rule.get("prof_days", 1))
        _poc, vah, val = _profile_arrays(f, days, int(rule.get("bins", DEFAULT_BINS)),
                                         float(rule.get("va", DEFAULT_VA)))
        mode = str(rule.get("va_mode", "break"))
        touch = float(rule.get("touch", 0.1))
        ok = np.isfinite(vah) & np.isfinite(val)
        prev_c = np.concatenate(([c[0]], c[:-1]))
        if mode == "break":
            long_m = ok & (c > vah) & (prev_c <= vah)
            short_m = ok & (c < val) & (prev_c >= val)
        else:
            long_m = _first(ok & (l <= val + touch * atr) & (c > val) & (c > o))
            short_m = _first(ok & (h >= vah - touch * atr) & (c < vah) & (c < o))
    elif kind == "of_div":
        d = int(rule.get("div_d", 20))
        clv_min = float(rule.get("div_clv", 0.0))
        low_prev = _roll(f, "min", _rolling_prev_min, "c", d)
        high_prev = _roll(f, "max", _rolling_prev_max, "c", d)
        cd = _roll(f, "sum", _rolling_sum_prev, "delta", d)
        clv = f["clv"]
        ok = np.isfinite(low_prev) & np.isfinite(cd)
        long_m = ok & (c < low_prev) & (cd > 0) & (clv >= clv_min)
        short_m = ok & (c > high_prev) & (cd < 0) & (clv <= -clv_min)
    elif kind == "of_abs":
        vol_k = float(rule.get("abs_vol_k", 2.0))
        range_k = float(rule.get("abs_range_k", 0.8))
        pos = float(rule.get("abs_pos", 0.5))
        avg = f["vol_avg"]
        ok = np.isfinite(avg) & (avg > 0)
        spike = ok & (v >= vol_k * avg) & ((h - l) <= range_k * atr)
        long_m = _first(spike & (f["clv"] >= pos))
        short_m = _first(spike & (f["clv"] <= -pos))
    elif kind == "of_mom":
        d = int(rule.get("mom_d", 20))
        high_prev = _roll(f, "max", _rolling_prev_max, "h", d)
        low_prev = _roll(f, "min", _rolling_prev_min, "l", d)
        long_m = np.isfinite(high_prev) & (c > high_prev)
        short_m = np.isfinite(low_prev) & (c < low_prev)
    elif kind == "of_vwap":
        length = int(rule.get("vwap_len", 50))
        vw = _vwap(f, length)
        touch = float(rule.get("touch", 0.1))
        ok = np.isfinite(vw)
        long_m = _first(ok & (l <= vw + touch * atr) & (c > vw) & (c > o))
        short_m = _first(ok & (h >= vw - touch * atr) & (c < vw) & (c < o))
    elif kind == "of_fp_abs":
        # Footprint absorption reversal: price makes a new low/high, but real
        # aggressive flow is on the other side and the bar closes back.
        d = int(rule.get("fp_d", 20))
        min_ratio = float(rule.get("fp_ratio", 0.15))
        has = f["fp_has"]
        fp_delta = f["fp_delta"]
        ratio = f["fp_ratio"]
        low_prev = _roll(f, "min", _rolling_prev_min, "l", d)
        high_prev = _roll(f, "max", _rolling_prev_max, "h", d)
        rng = np.maximum(h - l, 1e-12)
        close_pos = (c - l) / rng
        ok = has & np.isfinite(low_prev) & np.isfinite(high_prev)
        long_m = _first(ok & (l <= low_prev) & (fp_delta > 0) & (ratio >= min_ratio)
                        & (close_pos >= 0.5))
        short_m = _first(ok & (h >= high_prev) & (fp_delta < 0) & (ratio <= -min_ratio)
                         & (close_pos <= 0.5))
    elif kind == "of_fp_mom":
        # Footprint momentum breakout: price breaks the prior range while real
        # delta and POC imbalance point in the break direction.
        d = int(rule.get("fp_d", 20))
        min_ratio = float(rule.get("fp_ratio", 0.15))
        min_poc = float(rule.get("fp_poc", 0.0))
        has = f["fp_has"]
        fp_delta = f["fp_delta"]
        ratio = f["fp_ratio"]
        pim = f["fp_poc_imb"]
        high_prev = _roll(f, "max", _rolling_prev_max, "h", d)
        low_prev = _roll(f, "min", _rolling_prev_min, "l", d)
        ok = has & np.isfinite(high_prev) & np.isfinite(low_prev)
        long_m = ok & (c > high_prev) & (fp_delta > 0) & (ratio >= min_ratio) & (pim >= min_poc)
        short_m = ok & (c < low_prev) & (fp_delta < 0) & (ratio <= -min_ratio) & (pim <= -min_poc)
    elif kind == "of_fp_imb":
        # Stacked buy/sell imbalance on the footprint price ladder.
        k = int(rule.get("fp_levels", 2))
        min_ratio = float(rule.get("fp_ratio", 0.0))
        has = f["fp_has"]
        fp_delta = f["fp_delta"]
        ratio = f["fp_ratio"]
        long_m = _first(has & (f["fp_buy_levels"] >= k) & (fp_delta > 0) & (ratio >= min_ratio))
        short_m = _first(has & (f["fp_sell_levels"] >= k) & (fp_delta < 0) & (ratio <= -min_ratio))
    elif kind == "of_fp_poc":
        # POC retest setup: the footprint bar shows one-sided aggressive flow
        # and price closed on the far side of that bar's POC. The trade is
        # armed at the POC level instead of entering at market; the entry fires
        # only when the live price touches POC (entry_mode='poc_touch').
        min_ratio = float(rule.get("fp_ratio", 0.1))
        min_poc = float(rule.get("fp_poc", 0.0) or 0.0)
        k = int(rule.get("fp_levels", 0) or 0)
        has = f["fp_has"]
        fp_delta = f["fp_delta"]
        ratio = f["fp_ratio"]
        pim = f["fp_poc_imb"]
        lvl = f.get("fp_poc")
        if lvl is None:
            lvl = np.zeros(n, dtype=float)
        ok = has & np.isfinite(lvl) & (lvl > 0)
        long_raw = ok & (fp_delta > 0) & (ratio >= min_ratio) & (c > lvl)
        short_raw = ok & (fp_delta < 0) & (ratio <= -min_ratio) & (c < lvl)
        if min_poc > 0:
            long_raw &= pim >= min_poc
            short_raw &= pim <= -min_poc
        if k > 0:
            long_raw &= f["fp_buy_levels"] >= k
            short_raw &= f["fp_sell_levels"] >= k
        long_m = _first(long_raw)
        short_m = _first(short_raw)
    return long_m, short_m


def _apply_filters(rule: dict[str, Any], f: dict[str, Any], tf_seconds: int,
                   long_m: np.ndarray, short_m: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    n = int(f["n"])
    c, v = f["c"], f["v"]
    long_m = long_m.copy()
    short_m = short_m.copy()
    mode = str(rule.get("side_mode", "both"))
    if mode == "long":
        short_m[:] = False
    elif mode == "short":
        long_m[:] = False
    trend = int(rule.get("trend", 0) or 0)
    if trend in (50, 200):
        ema = f.get(f"ema{trend}")
        if ema is None:
            ema = _ema(c, trend)
            f[f"ema{trend}"] = ema
        long_m &= c > ema
        short_m &= c < ema
    window = rule.get("window")
    if window:
        h0, h1 = int(window[0]), int(window[1])
        hours = _entry_hours(f, tf_seconds)
        wm = (hours >= h0) & (hours < h1)
        long_m &= wm
        short_m &= wm
    vol_filter = float(rule.get("vol_filter", 0.0) or 0.0)
    if vol_filter > 0:
        avg = f["vol_avg"]
        vm = np.isfinite(avg) & (avg > 0) & (v >= vol_filter * avg)
        long_m &= vm
        short_m &= vm
    df = str(rule.get("delta_filter", "none") or "none")
    if df == "sign":
        long_m &= f["delta"] > 0
        short_m &= f["delta"] < 0
    elif df == "strong":
        long_m &= f["clv"] >= 0.30
        short_m &= f["clv"] <= -0.30
    ff = str(rule.get("fp_filter", "none") or "none").strip().lower()
    if ff and ff != "none":
        has = f["fp_has"]
        fp_min = float(rule.get("fp_min", 0.15))
        if ff == "sign":
            long_m &= has & (f["fp_delta"] > 0)
            short_m &= has & (f["fp_delta"] < 0)
        elif ff == "strong":
            long_m &= has & (f["fp_ratio"] >= fp_min)
            short_m &= has & (f["fp_ratio"] <= -fp_min)
        elif ff == "poc":
            long_m &= has & (f["fp_poc_imb"] >= fp_min)
            short_m &= has & (f["fp_poc_imb"] <= -fp_min)
        elif ff == "stack":
            k = int(rule.get("fp_levels", 2))
            long_m &= has & (f["fp_buy_levels"] >= k)
            short_m &= has & (f["fp_sell_levels"] >= k)
        elif ff == "abs":
            long_m &= has & (f["fp_delta"] > 0) & (f["fp_ratio"] >= fp_min)
            short_m &= has & (f["fp_delta"] < 0) & (f["fp_ratio"] <= -fp_min)
        elif ff == "only":
            long_m &= has
            short_m &= has
    return long_m, short_m


def signal_masks(rule: dict[str, Any], f: dict[str, Any],
                 tf_seconds: int | None = None) -> tuple[np.ndarray, np.ndarray]:
    tf = int(tf_seconds if tf_seconds is not None else rule.get("tf", 300))
    long_m, short_m = _base_masks(rule, f, tf)
    return _apply_filters(rule, f, tf, long_m, short_m)


def _lag_footprint(fp: dict[str, np.ndarray], lag: int) -> dict[str, np.ndarray]:
    """Shift footprint fields back by lag bars (for delayed free feeds)."""
    if lag <= 0:
        return fp
    out: dict[str, np.ndarray] = {}
    for k, v in fp.items():
        arr = np.asarray(v)
        shifted = np.zeros_like(arr)
        if lag < len(arr):
            shifted[lag:] = arr[:-lag]
        out[k] = shifted
    return out


def _signal_indices(bars: list[dict[str, Any]], rule: dict[str, Any], *, market: str | None = None,
                    use_footprint: bool = False, footprint: dict[str, np.ndarray] | None = None,
                    ) -> tuple[dict[str, np.ndarray] | None, np.ndarray, np.ndarray]:
    parsed = _ordered(bars)
    if parsed is None:
        return None, np.empty(0), np.empty(0)
    kind = str(rule.get("kind") or "")
    tf = int(rule.get("tf", 300))
    days = (int(rule.get("prof_days", 1)),) if kind in ("of_poc", "of_va") else ()
    fp = footprint
    if fp is None and use_footprint and market:
        try:
            from bot import footprint as fp_mod
            fp = fp_mod.aligned(market, tf, parsed["t"])
        except Exception:  # noqa: BLE001 - missing footprint must not stop a signal
            fp = None
    if fp is not None:
        try:
            fp = _lag_footprint(fp, int(rule.get("fp_lag", 0) or 0))
        except (TypeError, ValueError):
            pass
    f = build_features(parsed, profile_days=days, footprint=fp)
    lm, sm = signal_masks(rule, f, tf)
    return f, np.flatnonzero(lm), np.flatnonzero(sm)


def signal(rule: dict[str, Any], market: str, bars: list[dict[str, Any]],
           tf_seconds: int | None = None) -> dict[str, Any] | None:
    """Live signal for the last completed bar, or None."""
    f, idx_l, idx_s = _signal_indices(bars, rule, market=market, use_footprint=True)
    if f is None:
        return None
    n = int(f["n"])
    last = n - 1
    is_long = bool(len(idx_l) and idx_l[-1] == last)
    is_short = bool(len(idx_s) and idx_s[-1] == last)
    if is_long == is_short:
        return None
    side = 1 if is_long else -1
    atr = float(f["atr"][-1])
    close = float(f["c"][-1])
    risk = float(rule.get("stop_atr", 1.5)) * atr
    if not (math.isfinite(risk) and risk > 0) or risk >= close * 0.10:
        return None
    tf = int(tf_seconds if tf_seconds is not None else rule.get("tf", 300))
    out = {
        "market": market, "side": side, "risk": risk, "rr": float(rule.get("rr", 2.0)),
        "label": "", "tf": tf, "bar_t": int(f["t"][-1]), "close": close,
        "stop_level": None, "target_level": None, "rule_id": rule.get("id", ""),
        "kind": rule.get("kind", ""),
    }
    if str(rule.get("entry_mode") or "") == "poc_touch":
        lvl = float(f["fp_poc"][-1]) if len(f.get("fp_poc", ())) else 0.0
        if not (math.isfinite(lvl) and lvl > 0):
            return None
        if (side > 0 and close <= lvl) or (side < 0 and close >= lvl):
            return None
        out.update({"entry_mode": "poc_touch", "poc_level": lvl,
                    "touch_bars": max(1, int(rule.get("touch_bars", 2)))})
    return out


def replay(rule: dict[str, Any], market: str, bars: list[dict[str, Any]], *,
           use_footprint: bool = False, footprint: dict[str, np.ndarray] | None = None,
           ) -> list[dict[str, Any]]:
    """Backtest one order-flow rule on fetched bars (spread-only cost)."""
    try:
        from bot import lowtf
        cfrac = float(lowtf.spread_fraction(market))
    except Exception:  # noqa: BLE001
        cfrac = 0.0002
    f, idx_l, idx_s = _signal_indices(bars, rule, market=market, use_footprint=use_footprint,
                                      footprint=footprint)
    if f is None:
        return []
    n = int(f["n"])
    o, h, l, c, t = f["o"], f["h"], f["l"], f["c"], f["t"]
    atr = f["atr"]
    tf_ms = int(rule.get("tf", 300)) * 1000
    side_at: dict[int, int] = {}
    for i in idx_l:
        side_at[int(i)] = 1
    for i in idx_s:
        i = int(i)
        if i in side_at:
            side_at.pop(i)
        else:
            side_at[i] = -1
    rr = float(rule.get("rr", 2.0))
    stop_atr = float(rule.get("stop_atr", 1.5))
    max_hold = int(rule.get("max_hold", 48))
    be = float(rule.get("be", 0.0) or 0.0)
    if str(rule.get("entry_mode") or "") == "poc_touch":
        return _replay_poc_touch(rule, market, f, side_at, cfrac)
    out: list[dict[str, Any]] = []
    pos_until = -1
    for i in sorted(side_at):
        s = side_at[i]
        e = i + 1
        if e >= n or e <= pos_until:
            continue
        entry = float(o[e])
        A = float(atr[i])
        risk = stop_atr * A
        if not (math.isfinite(risk) and risk > 0) or entry <= 0:
            continue
        if risk < 8.0 * cfrac * entry:
            continue
        stop = entry - s * risk
        tgt = entry + s * rr * risk
        last = min(n - 1, e + max_hold - 1)
        exit_i = last
        exit_px = float(c[last])
        reason = "time"
        be_done = False
        for j in range(e, last + 1):
            if s > 0:
                if l[j] <= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] < stop else stop), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
                if be > 0 and not be_done and h[j] >= entry + be * risk:
                    stop = entry
                    be_done = True
            else:
                if h[j] >= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] > stop else stop), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
                if be > 0 and not be_done and l[j] <= entry - be * risk:
                    stop = entry
                    be_done = True
        r = (s * (exit_px - entry) - cfrac * entry) / risk
        out.append({"rule_id": rule.get("id", ""), "market": market,
                    "bar_t": int(t[i]), "entry_t": int(t[e]), "side": s,
                    "r": float(r), "reason": reason, "exit_t": int(t[exit_i]),
                    "entry": entry, "stop": stop, "target": tgt})
        pos_until = exit_i
    return out


def _replay_poc_touch(rule: dict[str, Any], market: str, f: dict[str, Any],
                      side_at: dict[int, int], cfrac: float) -> list[dict[str, Any]]:
    """Backtest POC-retest entries: fill only when price touches the bar POC.

    A signal bar arms the POC level of its lag-safe footprint bar. The entry
    fills at the POC touch in the next `touch_bars` bars (a gap through POC
    fills at the bar open, which is better for a limit order). Stop, target
    and max hold start at the touch bar, the same as the live POC watcher.
    """
    n = int(f["n"])
    o, h, l, c, t = f["o"], f["h"], f["l"], f["c"], f["t"]
    atr = f["atr"]
    lvl_arr = f.get("fp_poc")
    if lvl_arr is None:
        return []
    rr = float(rule.get("rr", 2.0))
    stop_atr = float(rule.get("stop_atr", 1.5))
    max_hold = int(rule.get("max_hold", 48))
    touch_bars = max(1, int(rule.get("touch_bars", 2)))
    out: list[dict[str, Any]] = []
    pos_until = -1
    for i in sorted(side_at):
        s = side_at[i]
        if i + 1 <= pos_until:
            continue
        lvl = float(lvl_arr[i]) if i < len(lvl_arr) else 0.0
        if not (math.isfinite(lvl) and lvl > 0):
            continue
        if (s > 0 and c[i] <= lvl) or (s < 0 and c[i] >= lvl):
            continue
        entry_i = -1
        entry = 0.0
        for j in range(i + 1, min(n - 1, i + touch_bars) + 1):
            if s > 0:
                if l[j] <= lvl:
                    entry_i = j
                    entry = float(o[j]) if o[j] < lvl else lvl
                    break
            else:
                if h[j] >= lvl:
                    entry_i = j
                    entry = float(o[j]) if o[j] > lvl else lvl
                    break
        if entry_i < 0 or entry <= 0:
            continue
        risk = stop_atr * float(atr[i])
        if not (math.isfinite(risk) and risk > 0):
            continue
        if risk < 8.0 * cfrac * entry:
            continue
        stop = entry - s * risk
        tgt = entry + s * rr * risk
        last = min(n - 1, entry_i + max_hold - 1)
        exit_i = last
        exit_px = float(c[last])
        reason = "time"
        for j in range(entry_i, last + 1):
            if s > 0:
                if l[j] <= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] < stop else stop), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
            else:
                if h[j] >= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] > stop else stop), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
        r = (s * (exit_px - entry) - cfrac * entry) / risk
        out.append({"rule_id": rule.get("id", ""), "market": market,
                    "bar_t": int(t[i]), "entry_t": int(t[entry_i]), "side": s,
                    "r": float(r), "reason": reason, "exit_t": int(t[exit_i]),
                    "entry": entry, "stop": stop, "target": tgt, "poc": lvl,
                    "signal_i": int(i)})
        pos_until = exit_i
    return out

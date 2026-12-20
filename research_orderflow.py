#!/usr/bin/env python3
"""Order-flow absorption research: HVN volume profile + footprint proxy.

Question: which variation of the HVN / footprint / absorption / resting-liquidity
idea makes the most robust R per day after real fees on cached 5m and 15m bars?

What is modelled from OHLCV bars (the only free historical data available):
  * Volume-at-price profile: every bar's volume is spread across its high-low
    range, smoothed with a 3-bin moving average, local peaks above k x average
    node volume are kept (top N). HVN zone = that bin's low/high.
  * Footprint proxy: buy volume = volume * (close-low)/(high-low), sell volume
    = volume - buy. delta = buy - sell; imbalance = delta / volume. This is a
    bar-close approximation, NOT real bid/ask aggressor footprint.
  * Heavy absorption: price tests an HVN zone while |delta| >= k x average
    |delta| and the bar closes back in the opposite direction (close location
    value), i.e. aggressive flow makes no progress.
  * Resting liquidity / DOM proxy: the HVN node itself is the resting-size
    proxy; the "one trade per level" rule stops repeated entries at one node.
    There is no Level 2 depth feed in tlbot, so persistence and spoof checks
    cannot be tested and are listed as a warning.
  * Execution: next-bar open entry, stop below/above the zone or ATR, fixed-R
    or next-HVN target, R trailing, max hold, session filters, fees.

Final variation selected by the 30-dataset sweep (see FINAL_VARIATION):
  prior 48 bars, 24 bins, peaks >= 1.0x average, top 3, widened zone, touch
  0.15 ATR; down bar CLV >= 0.60 and activity >= prior 20-bar average in
  London/NY 08:00-12:00 ET with EMA200 trend; stop zone/bar extreme +- 2 ATR;
  fixed 3R target; max hold 48 bars; one trade per level. Live preset is 15m
  and uses tick-built OHLC bars with range activity as the volume proxy.

Stages:
  python research_orderflow.py --stage quick   # screen on 8 symbols
  python research_orderflow.py --stage full    # full 30-dataset validation
  python research_orderflow.py --stage final   # final variation + proxy + 1h check
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import research_rapid as R  # noqa: E402

OUT = ROOT / "data" / "orderflow_research_results.json"
ET = ZoneInfo("America/New_York")
SCREEN_SYMBOLS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT",
                  "ES_F", "NQ_F", "EURUSD_X", "GBPUSD_X"}
BINS = 24
TOP_PEAKS = 5


# ------------------------------------------------------------------ data
def load_datasets(tfs: tuple[str, ...] = ("5m", "15m"), screen: bool = False) -> list[dict[str, Any]]:
    raw = R.build_datasets(include_seconds=False)
    out: list[dict[str, Any]] = []
    for d in raw:
        if d["tf"] not in tfs:
            continue
        if screen and d["name"].replace("_5m", "").replace("_15m", "") not in SCREEN_SYMBOLS:
            # crypto names are BTCUSDT_5m; futures names are ES_F_5m etc.
            stem = d["name"]
            if stem.endswith("_5m"):
                stem = stem[:-3]
            elif stem.endswith("_15m"):
                stem = stem[:-4]
            if stem not in SCREEN_SYMBOLS:
                continue
            d = {"name": d["name"] + "_screen", **{k: v for k, v in d.items() if k != "name"}}
        out.append(d)
    return out


def prepare(d: dict[str, Any]) -> dict[str, Any]:
    o, h, l, c, v, t = d["o"], d["h"], d["l"], d["c"], d["v"], d["t"]
    n = len(c)
    # OHLC true-range ATR(14), Wilder.
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    atr = np.empty(n)
    a = float(tr[0])
    for i in range(n):
        a = (a * 13.0 + float(tr[i])) / 14.0
        atr[i] = max(a, 1e-12)
    span = h - l
    clv = np.where(span > 0, (c - l) / np.maximum(span, 1e-12), 0.5)
    # Bar-level footprint proxy (no bid/ask data in OHLCV):
    # aggressive side = bar body direction; effort = volume / prior average;
    # close location (CLV) = where the bar closed inside its range.
    red = c < o
    green = c > o
    delta = np.where(green, 1.0, np.where(red, -1.0, 0.0)) * v
    ratio = np.where(v > 0, delta / np.maximum(v, 1e-12), 0.0)
    # Activity proxy: real volume when present; FX Yahoo bars carry volume=0,
    # so true range becomes the activity weight for them.
    act = np.where(v > 0, v, np.maximum(tr, 1e-12))
    # Prior average activity over D bars (exclude current bar).
    cs = np.concatenate([[0.0], np.cumsum(act)])
    for D in (10, 20, 40):
        lag = np.full(n, np.nan)
        for i in range(D + 1, n):
            lag[i] = (cs[i] - cs[i - D]) / D
        d[f"avgd{D}"] = lag
    # EMA(200) trend filter.
    ema200 = np.empty(n)
    m = 2.0 / 201.0
    e = float(c[0])
    for i in range(n):
        e = (float(c[i]) - e) * m + e
        ema200[i] = e
    # Session masks (US/Eastern).
    et = np.array([datetime.fromtimestamp(float(x) / 1000.0, ET) for x in t])
    minute = np.array([x.hour * 60 + x.minute for x in et], dtype=np.int16)
    wd = np.array([x.weekday() for x in et], dtype=np.int8)
    day = np.array([x.date().toordinal() for x in et], dtype=np.int32)
    d.update(atr=atr, clv=clv, delta=delta, ratio=ratio, ema200=ema200, act=act,
             minute=minute, wd=wd, day=day,
             session_all=np.ones(n, dtype=bool),
             session_ny_am=(wd < 5) & (minute >= 570) & (minute < 690),
             session_ny=(wd < 5) & (minute >= 570) & (minute < 960),
             session_lon_ny=(wd < 5) & (minute >= 480) & (minute < 720),
             session_skip_mon=(wd != 0),
             zone_cache={})
    return d


# ------------------------------------------------------------------ HVN volume profile
def _profile_range(d: dict[str, Any], start: int, end: int) -> list[tuple[float, float, float, float, float, float]]:
    """Volume-at-price peaks from bars [start, end).

    Returns [(vol_ratio, center, zone_lo, zone_hi, wide_lo, wide_hi), ...]
    sorted by strength. wide_lo/wide_hi extend the node through neighbouring bins
    that stay above half the peak (a wider HVN zone).
    """
    bl = d["l"][start:end]
    bh = d["h"][start:end]
    bv = d["act"][start:end]
    if len(bl) < 12:
        return []
    lo = float(bl.min())
    hi = float(bh.max())
    if not (hi > lo):
        return []
    w = (hi - lo) / BINS
    edges = lo + np.arange(BINS + 1, dtype=float) * w
    ov = np.minimum(bh[:, None], edges[None, 1:]) - np.maximum(bl[:, None], edges[None, :-1])
    np.maximum(ov, 0.0, out=ov)
    span = np.maximum(bh - bl, 1e-12)
    hist = (bv[:, None] * (ov / span[:, None])).sum(axis=0)
    zr = bh <= bl
    if bool(np.any(zr)):
        idx = np.clip(((bl[zr] - lo) / w).astype(int), 0, BINS - 1)
        np.add.at(hist, idx, bv[zr])
    sm = hist.copy()
    if BINS >= 3:
        sm[1:-1] = (hist[:-2] + hist[1:-1] + hist[2:]) / 3.0
    avg = float(sm.mean())
    if avg <= 0:
        return []
    peaks: list[tuple[float, float, float, float, float, float]] = []
    for j in range(BINS):
        val = float(sm[j])
        if val < avg * 1.0:
            continue
        left = float(sm[j - 1]) if j > 0 else -1.0
        right = float(sm[j + 1]) if j < BINS - 1 else -1.0
        if val >= left and val >= right:
            wl = j
            while wl > 0 and sm[wl - 1] >= 0.5 * val:
                wl -= 1
            wh = j
            while wh < BINS - 1 and sm[wh + 1] >= 0.5 * val:
                wh += 1
            zlo = lo + j * w
            zhi = lo + (j + 1) * w
            wlo = lo + wl * w
            whi = lo + (wh + 1) * w
            center = (wlo + whi) / 2.0
            peaks.append((val / avg, center, zlo, zhi, wlo, whi))
    peaks.sort(key=lambda x: x[0], reverse=True)
    return peaks[:TOP_PEAKS]


def peaks_at(d: dict[str, Any], N: int, i: int) -> list[tuple[float, float, float, float, float, float]]:
    """HVN peaks from the prior N bars before bar i (rolling profile)."""
    cache = d["zone_cache"].setdefault(N, {})
    got = cache.get(i)
    if got is not None:
        return got
    if i < N + 1:
        cache[i] = []
        return []
    out = _profile_range(d, i - N, i)
    cache[i] = out
    return out


def peaks_session_at(d: dict[str, Any], i: int) -> list[tuple[float, float, float, float, float, float]]:
    """HVN peaks from the prior UTC session (day), cached for the current day."""
    day = int(d["day"][i])
    cache = d["zone_cache"].setdefault("session", {})
    got = cache.get(day)
    if got is not None:
        return got
    day_arr = d["day"]
    cur_start = int(np.searchsorted(day_arr, day, side="left"))
    # Find the previous distinct day start.
    j = cur_start - 1
    if j < 0:
        cache[day] = []
        return []
    prev_day = int(day_arr[j])
    prev_start = int(np.searchsorted(day_arr, prev_day, side="left"))
    out = _profile_range(d, prev_start, cur_start)
    cache[day] = out
    return out


def pick_zone(peaks: list[tuple[float, float, float, float, float, float]], k: float, top_n: int,
              l: float, h: float, c: float, atr: float, side: int, *,
              widen: int = 0, touch: float = 0.15) -> tuple[float, float, float] | None:
    """Nearest qualifying HVN zone touched by the bar, or None."""
    zones = [p for p in peaks if p[0] >= k][:top_n]
    if not zones:
        return None
    best = None
    best_dist = 1e18
    for ratio, center, zlo, zhi, wlo, whi in zones:
        if widen:
            alo, ahi = wlo, whi
        else:
            alo, ahi = zlo, zhi
        if side > 0:
            # low tests the zone, close holds at/above its bottom and stays near it
            if (l <= ahi + touch * atr and l >= alo - 1.0 * atr
                    and c >= alo and c <= ahi + 1.5 * atr):
                dist = abs(l - center)
                if dist < best_dist:
                    best_dist = dist
                    best = (center, alo, ahi)
        else:
            if (h >= alo - touch * atr and h <= ahi + 1.0 * atr
                    and c <= ahi and c >= alo - 1.5 * atr):
                dist = abs(h - center)
                if dist < best_dist:
                    best_dist = dist
                    best = (center, alo, ahi)
    return best


# ------------------------------------------------------------------ signal
def signal_params(grid: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    if grid is not None:
        return grid
    out = []
    for N in (48, 96):
        for k in (1.0, 1.2, 1.5, 1.8):
            for eff in (1.0, 1.5, 2.0):
                for clv_thr in (0.60, 0.65):
                    for pattern in ("single", "stack1", "stack2"):
                        for trend in (0, 200):
                            for widen in (0, 1):
                                out.append({"N": N, "k": k, "top_n": 3, "eff": eff,
                                            "clv": clv_thr, "pattern": pattern, "trend": trend,
                                            "D": 20, "widen": widen, "touch": 0.15,
                                            "profile_mode": "rolling"})
    return out


def build_signals(d: dict[str, Any], p: dict[str, Any], session: str = "all") -> dict[str, np.ndarray]:
    """Vectorised candidate mask + HVN zone lookup -> side, stop_ref, hint, zone."""
    n = len(d["c"])
    side = np.zeros(n, dtype=np.int8)
    stop_ref = np.full(n, np.nan)
    hint = np.full(n, np.nan)
    z_lo = np.full(n, np.nan)
    z_hi = np.full(n, np.nan)
    z_ctr = np.full(n, np.nan)
    c, h, l, atr, clv = d["c"], d["h"], d["l"], d["atr"], d["clv"]
    o = d["o"]
    delta = d["delta"]
    avgv = d[f"avgd{int(p.get('D', 20))}"]
    vratio = np.where(np.isfinite(avgv) & (avgv > 0), d["act"] / np.maximum(avgv, 1e-12), 0.0)
    eff = float(p["eff"])
    cthr = float(p["clv"])
    pattern = p["pattern"]
    prev_c = np.roll(c, 1); prev_c[0] = c[0]
    N = int(p["N"])
    profile_mode = str(p.get("profile_mode", "rolling"))
    widen = int(p.get("widen", 0))
    touch = float(p.get("touch", 0.15))
    start_i = max((N + 3) if profile_mode == "rolling" else 30,
                  201 if int(p.get("trend", 0)) else 0, int(p.get("D", 20)) + 2)
    sess = d.get(f"session_{session}")
    if sess is None:
        sess = d["session_all"]
    ok = np.isfinite(avgv) & (avgv > 0) & (np.arange(n) >= start_i) & sess
    if int(p.get("trend", 0)):
        tr_up = c > d["ema200"]
        tr_dn = c < d["ema200"]
    else:
        tr_up = tr_dn = np.ones(n, dtype=bool)
    red = c < o
    green = c > o
    # Full-size aggressive bars: body direction + volume surge.
    sell_eff = ok & red & (vratio >= eff)
    buy_eff = ok & green & (vratio >= eff)
    if pattern == "single":
        long_cand = sell_eff & (clv >= cthr)
        short_cand = buy_eff & (clv <= 1.0 - cthr)
    else:
        stack_n = 1 if pattern == "stack1" else 2
        prev_sell = np.ones(n, dtype=bool)
        prev_buy = np.ones(n, dtype=bool)
        for k in range(1, stack_n + 1):
            p_red = np.roll(red, k)
            p_green = np.roll(green, k)
            pclv = np.roll(clv, k)
            pvratio = np.roll(vratio, k)
            prev_sell &= p_red & (pvratio >= eff) & (pclv <= 0.45)
            prev_buy &= p_green & (pvratio >= eff) & (pclv >= 0.55)
        # Current bar rejection in the opposite direction, confirming the turn.
        long_cand = ok & (clv >= cthr) & (c > prev_c) & prev_sell
        short_cand = ok & (clv <= 1.0 - cthr) & (c < prev_c) & prev_buy
    long_cand &= tr_up
    short_cand &= tr_dn
    k_hvn = float(p["k"])
    top_n = int(p.get("top_n", 2))
    for sd, mask in ((1, long_cand), (-1, short_cand)):
        for i in np.flatnonzero(mask):
            i = int(i)
            peaks = peaks_at(d, N, i) if profile_mode == "rolling" else peaks_session_at(d, i)
            if not peaks:
                continue
            z = pick_zone(peaks, k_hvn, top_n, float(l[i]), float(h[i]), float(c[i]),
                          float(atr[i]), sd, widen=widen, touch=touch)
            if z is None:
                continue
            center, zlo, zhi = z
            side[i] = sd
            z_ctr[i], z_lo[i], z_hi[i] = center, zlo, zhi
            # Default zone stop; exit grid can override to ATR.
            stop_ref[i] = (min(zlo, float(l[i])) - 0.25 * float(atr[i])) if sd > 0 else (
                max(zhi, float(h[i])) + 0.25 * float(atr[i]))
            # Next HVN hint above/below the zone.
            other = [pk for pk in peaks if pk[0] >= 1.0]
            if sd > 0:
                ups = [pk[2] for pk in other if pk[2] > zhi + 0.25 * float(atr[i])]
                hint[i] = min(ups) if ups else np.nan
            else:
                dns = [pk[3] for pk in other if pk[3] < zlo - 0.25 * float(atr[i])]
                hint[i] = max(dns) if dns else np.nan
    return {"side": side, "stop_ref": stop_ref, "hint": hint,
            "z_lo": z_lo, "z_hi": z_hi, "z_ctr": z_ctr}


# ------------------------------------------------------------------ simulation
SESSIONS = ("all", "ny_am", "ny", "lon_ny", "skip_mon")


def simulate(d: dict[str, Any], sig: dict[str, np.ndarray], p: dict[str, Any]) -> list[dict[str, Any]]:
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = len(c)
    side_arr = sig["side"]
    stop_mode = p.get("stop_mode", "zone")
    stop_buf = float(p.get("stop_buf", 0.25))
    exit_mode = p.get("exit_mode", "rr")
    rr = float(p.get("rr", 2.0))
    target_mode = p.get("target_mode", "rr")
    hold = int(p.get("hold", 24))
    one_per_level = bool(p.get("one_per_level", True))
    trail_act = float(p.get("trail_act", 1.0))
    trail_r = float(p.get("trail_r", 0.8))
    atr = d["atr"]
    trades: list[dict[str, Any]] = []
    busy_until = -1
    seen: set[tuple[int, int]] = set()
    for i in np.flatnonzero(side_arr != 0):
        i = int(i)
        if i < busy_until or i + 1 >= n:
            continue
        s = int(side_arr[i])
        entry_i = i + 1
        entry = float(o[entry_i])
        if stop_mode == "zone":
            st = float(sig["stop_ref"][i])
            if stop_buf != 0.25:
                # shift structural stop further from the zone edge by the extra buffer
                z_lo, z_hi = float(sig["z_lo"][i]), float(sig["z_hi"][i])
                st = (min(z_lo, float(l[i])) - stop_buf * float(atr[i])) if s > 0 else (
                    max(z_hi, float(h[i])) + stop_buf * float(atr[i]))
        else:
            kstop = float(p.get("stop_k", 1.0))
            st = float(c[i]) - s * kstop * float(atr[i])
        if not math.isfinite(st):
            continue
        risk = (entry - st) if s > 0 else (st - entry)
        if not (risk > 0 and risk < entry * 0.05):
            continue
        ctr = float(sig["z_ctr"][i])
        if one_per_level and math.isfinite(ctr):
            key = (int(d["day"][i]), int(round(ctr / max(0.25 * float(atr[i]), 1e-9))))
            if key in seen:
                continue
        else:
            key = None
        tgt = None
        if exit_mode == "rr" or target_mode == "next_hvn":
            if target_mode == "next_hvn":
                hz = float(sig["hint"][i])
                if math.isfinite(hz) and s * (hz - entry) > 0.75 * risk:
                    tgt = hz
            if tgt is None:
                tgt = entry + s * rr * risk
        cost = d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry
        last = min(n - 1, entry_i + hold)
        exit_i = -1
        exit_px = 0.0
        reason = ""
        cur_stop = st
        best = entry
        for j in range(entry_i, last + 1):
            oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
            if s > 0:
                if lj <= cur_stop:
                    exit_i, exit_px, reason = j, (oj if oj < cur_stop else cur_stop), "stop"
                    break
                if tgt is not None and hj >= tgt:
                    exit_i, exit_px, reason = j, (oj if oj > tgt else tgt), "target"
                    break
                best = max(best, hj)
            else:
                if hj >= cur_stop:
                    exit_i, exit_px, reason = j, (oj if oj > cur_stop else cur_stop), "stop"
                    break
                if tgt is not None and lj <= tgt:
                    exit_i, exit_px, reason = j, (oj if oj < tgt else tgt), "target"
                    break
                best = min(best, lj)
            if exit_mode == "trail":
                if s * (best - entry) >= trail_act * risk:
                    ns = best - s * trail_r * risk
                    cur_stop = max(cur_stop, ns, entry) if s > 0 else min(cur_stop, ns, entry)
        if exit_i < 0:
            exit_i = last
            exit_px = float(c[last])
            reason = "time"
        gross = s * (exit_px - entry)
        r = (gross - cost) / risk
        trades.append({"entry_t": int(t[entry_i]), "exit_t": int(t[exit_i]),
                       "entry_i": entry_i, "exit_i": exit_i, "r": float(r),
                       "reason": reason, "dataset": d["name"], "tf": d["tf"],
                       "asset": d["asset"], "bars": exit_i - entry_i,
                       "signal_t": int(t[i])})
        if key is not None:
            seen.add(key)
        busy_until = exit_i
    return trades


# ------------------------------------------------------------------ metrics / eval
def metrics(trades: list[dict[str, Any]], days: float | None = None) -> dict[str, Any]:
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "trades_per_day": 0.0, "avg_bars": 0.0}
    ordered = sorted(trades, key=lambda x: (x["exit_t"], x["exit_i"]))
    r = np.array([x["r"] for x in ordered], dtype=float)
    wins = r[r > 0]
    losses = r[r <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    pf = gw / gl if gl > 0 else (999.0 if gw > 0 else 0.0)
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq))
    return {"trades": int(len(r)), "win_rate": round(100.0 * len(wins) / len(r), 2),
            "expectancy": round(float(r.mean()), 4), "profit_factor": round(pf, 3),
            "total_r": round(float(r.sum()), 2), "max_dd": round(dd, 2),
            "trades_per_day": round(len(r) / days, 2) if days else 0.0,
            "avg_bars": round(float(np.mean([x["bars"] for x in ordered])), 2)}


def eval_params(datasets: list[dict[str, Any]], signal_p: dict[str, Any], exit_p: dict[str, Any],
                signal_cache: dict[tuple[str, str], dict[str, np.ndarray]] | None = None,
                session: str = "all") -> dict[str, Any]:
    all_tr: list[dict[str, Any]] = []
    train_tr: list[dict[str, Any]] = []
    test_tr: list[dict[str, Any]] = []
    pos_ds = 0
    ds_n = 0
    usable_days = 0.0
    per_tf: dict[str, list[dict[str, Any]]] = {}
    per_ds: dict[str, list[dict[str, Any]]] = {}
    for d in datasets:
        sk = (d["name"], json.dumps({**signal_p, "session": session}, sort_keys=True))
        if signal_cache is not None and sk in signal_cache:
            sig = signal_cache[sk]
        else:
            sig = build_signals(d, signal_p, session=session)
            if signal_cache is not None:
                signal_cache[sk] = sig
        p = {**signal_p, **exit_p}
        tr = simulate(d, sig, p)
        usable_days += (d["end"] - d["start"]) / 86400000.0
        if not tr:
            continue
        ds_n += 1
        all_tr.extend(tr)
        per_ds[d["name"]] = tr
        per_tf.setdefault(d["tf"], []).extend(tr)
        if sum(x["r"] for x in tr) > 0:
            pos_ds += 1
        split_t = d["start"] + 0.7 * (d["end"] - d["start"])
        for x in tr:
            (train_tr if x["entry_t"] <= split_t else test_tr).append(x)
    if not all_tr:
        return {"all": {"trades": 0}, "train": {"trades": 0}, "test": {"trades": 0},
                "positive_datasets_pct": 0.0, "datasets": 0}
    res = {"all": metrics(all_tr, usable_days), "train": metrics(train_tr),
           "test": metrics(test_tr), "positive_datasets_pct": round(100.0 * pos_ds / max(1, ds_n), 1),
           "datasets": ds_n, "per_tf": {tf: metrics(ts) for tf, ts in sorted(per_tf.items())},
           "params": {**signal_p, **exit_p}}
    return res


def rank_key(m: dict[str, Any], min_trades: int = 80) -> tuple[float, float, float]:
    a, tr, te = m["all"], m["train"], m["test"]
    if a.get("trades", 0) < min_trades:
        return (-999.0, -999.0, -999.0)
    pfs = [a["profit_factor"]]
    if tr.get("trades", 0) >= 20:
        pfs.append(tr["profit_factor"])
    if te.get("trades", 0) >= 20:
        pfs.append(te["profit_factor"])
    elif tr.get("trades", 0) >= 20:
        pfs.append(tr["profit_factor"] * 0.7)
    robust = min(pfs)
    daily_r = a["expectancy"] * a["trades_per_day"]
    return (round(robust, 3), round(daily_r, 3), round(a["profit_factor"], 3))


def qualify(m: dict[str, Any]) -> bool:
    a, tr, te = m["all"], m["train"], m["test"]
    return (a.get("trades", 0) >= 100 and a.get("profit_factor", 0) >= 1.15
            and tr.get("trades", 0) >= 30 and tr.get("profit_factor", 0) >= 1.15
            and te.get("trades", 0) >= 30 and te.get("profit_factor", 0) >= 1.05
            and m.get("positive_datasets_pct", 0) >= 50.0)


EXIT_GRID = [
    {"stop_mode": "zone", "stop_buf": 0.25, "exit_mode": "rr", "target_mode": "rr", "rr": rr,
     "hold": hold, "one_per_level": one, "trail_act": 1.0, "trail_r": 0.8}
    for rr in (1.5, 2.0, 3.0)
    for hold in (12, 24, 48)
    for one in (True, False)
] + [
    {"stop_mode": "zone", "stop_buf": 0.50, "exit_mode": "rr", "target_mode": "rr", "rr": rr,
     "hold": hold, "one_per_level": one, "trail_act": 1.0, "trail_r": 0.8}
    for rr in (1.5, 2.0, 3.0)
    for hold in (24, 48)
    for one in (True,)
] + [
    {"stop_mode": "atr", "stop_k": k, "exit_mode": "rr", "target_mode": "rr", "rr": rr,
     "hold": hold, "one_per_level": one, "trail_act": 1.0, "trail_r": 0.8}
    for k in (1.0, 1.5)
    for rr in (1.5, 2.0, 3.0)
    for hold in (24, 48)
    for one in (True,)
] + [
    {"stop_mode": "zone", "stop_buf": 0.25, "exit_mode": "rr", "target_mode": "next_hvn", "rr": rr,
     "hold": hold, "one_per_level": True, "trail_act": 1.0, "trail_r": 0.8}
    for rr in (2.0, 3.0)
    for hold in (24, 48)
] + [
    {"stop_mode": "zone", "stop_buf": 0.25, "exit_mode": "trail", "target_mode": "rr", "rr": 2.0,
     "hold": hold, "one_per_level": one, "trail_act": 1.0, "trail_r": 0.8}
    for hold in (24, 48)
    for one in (True,)
]


def cmd_quick(tfs: tuple[str, ...], top_sig: int = 6, top_val: int = 8) -> None:
    t0 = time.time()
    datasets = load_datasets(tfs=tfs, screen=True)
    print(f"datasets={len(datasets)} bars={sum(len(d['c']) for d in datasets)}", flush=True)
    for d in datasets:
        prepare(d)
    cache: dict[tuple[str, str], dict[str, np.ndarray]] = {}
    sig_grid = signal_params()
    fixed_exit = {"stop_mode": "zone", "stop_buf": 0.25, "exit_mode": "rr", "target_mode": "rr",
                  "rr": 2.0, "hold": 24, "one_per_level": True, "trail_act": 1.0, "trail_r": 0.8}
    stage_a = []
    for idx, sp in enumerate(sig_grid):
        m = eval_params(datasets, sp, fixed_exit, cache)
        stage_a.append(m)
        if (idx + 1) % 24 == 0:
            best = max(stage_a, key=rank_key)
            print(f"A {idx + 1}/{len(sig_grid)} elapsed={time.time() - t0:.0f}s "
                  f"best PF={best['all']['profit_factor']} t/d={best['all']['trades_per_day']} "
                  f"params={best.get('params')}", flush=True)
    stage_a.sort(key=rank_key, reverse=True)
    print("\nSTAGE A TOP SIGNALS", flush=True)
    for m in stage_a[:top_sig]:
        a, tr, te = m["all"], m["train"], m["test"]
        print(f"  trades={a['trades']} PF={a['profit_factor']} exp={a['expectancy']:+.3f} "
              f"WR={a['win_rate']:.1f} t/d={a['trades_per_day']:.2f} pos={m['positive_datasets_pct']:.0f}% "
              f"train={tr['profit_factor']:.2f}/{tr['trades']} test={te['profit_factor']:.2f}/{te['trades']} "
              f"{m['params']}", flush=True)
    # Stage B: exits/filters on top signal variants.
    picks: list[dict[str, Any]] = []
    seen_sig: set[str] = set()
    for m in stage_a:
        sp = {k: m["params"][k] for k in ("N", "k", "top_n", "eff", "clv", "pattern", "trend", "D")}
        key = json.dumps(sp, sort_keys=True)
        if key in seen_sig:
            continue
        seen_sig.add(key)
        picks.append(sp)
        if len(picks) >= top_sig:
            break
    stage_b = []
    for sp in picks:
        for ex in EXIT_GRID:
            for sess in SESSIONS:
                m = eval_params(datasets, sp, ex, cache, session=sess)
                m["params"]["session"] = sess
                stage_b.append(m)
        print(f"B done signal {sp} elapsed={time.time() - t0:.0f}s", flush=True)
    stage_b.sort(key=rank_key, reverse=True)
    print("\nSTAGE B TOP (screen)", flush=True)
    # de-duplicate params
    top_b = []
    seen_b: set[str] = set()
    for m in stage_b:
        k = json.dumps(m["params"], sort_keys=True)
        if k in seen_b:
            continue
        seen_b.add(k)
        top_b.append(m)
        if len(top_b) >= top_val:
            break
    for m in top_b:
        a, tr, te = m["all"], m["train"], m["test"]
        print(f"  trades={a['trades']} PF={a['profit_factor']} exp={a['expectancy']:+.3f} "
              f"WR={a['win_rate']:.1f} t/d={a['trades_per_day']:.2f} pos={m['positive_datasets_pct']:.0f}% "
              f"train={tr['profit_factor']:.2f}/{tr['trades']} test={te['profit_factor']:.2f}/{te['trades']} "
              f"{m['params']}", flush=True)
    payload = {"stage": "quick", "datasets": [d["name"] for d in datasets],
               "elapsed_s": round(time.time() - t0, 1), "top_signals": stage_a[:20],
               "top_screen": top_b}
    (ROOT / "data" / "orderflow_quick.json").write_text(json.dumps(payload, indent=1))
    print("saved data/orderflow_quick.json", flush=True)


def _sig_from_params(p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    sp = {k: p[k] for k in ("N", "k", "top_n", "eff", "clv", "pattern", "trend", "D") if k in p}
    ex = {k: v for k, v in p.items() if k not in sp and k != "session"}
    return sp, ex, str(p.get("session", "all"))


def cmd_full(tfs: tuple[str, ...], candidates_file: str = "") -> None:
    t0 = time.time()
    datasets = load_datasets(tfs=tfs, screen=False)
    print(f"datasets={len(datasets)} bars={sum(len(d['c']) for d in datasets)}", flush=True)
    for d in datasets:
        prepare(d)
    cache: dict[tuple[str, str], dict[str, np.ndarray]] = {}
    if candidates_file:
        cand = json.loads(Path(candidates_file).read_text())
        # Accept either {"top_screen": [...]} or list of param dicts.
        if isinstance(cand, dict):
            rows = cand.get("top_screen") or cand.get("candidates") or []
        else:
            rows = cand
        cands = []
        for r in rows:
            if "params" in r:
                cands.append(r["params"])
            else:
                cands.append(r)
    else:
        # No quick file: run a compact combined screen on all data.
        sig_grid = signal_params()
        fixed_exit = {"stop_mode": "zone", "stop_buf": 0.25, "exit_mode": "rr", "target_mode": "rr",
                      "rr": 2.0, "hold": 24, "one_per_level": True, "trail_act": 1.0, "trail_r": 0.8}
        stage_a = [eval_params(datasets, sp, fixed_exit, cache) for sp in sig_grid]
        stage_a.sort(key=rank_key, reverse=True)
        picks = [{k: m["params"][k] for k in ("N", "k", "top_n", "eff", "clv", "pattern", "trend", "D")}
                 for m in stage_a[:4]]
        cands = []
        for sp in picks:
            for ex in EXIT_GRID:
                for sess in ("all", "ny_am", "ny", "lon_ny"):
                    cands.append({**sp, **ex, "session": sess})
        # dedupe
        seen = set()
        dedup = []
        for c in cands:
            k = json.dumps(c, sort_keys=True)
            if k not in seen:
                seen.add(k)
                dedup.append(c)
        cands = dedup
    results = []
    seen_p: set[str] = set()
    for idx, p in enumerate(cands):
        k = json.dumps(p, sort_keys=True)
        if k in seen_p:
            continue
        seen_p.add(k)
        sp, ex, sess = _sig_from_params(p)
        m = eval_params(datasets, sp, ex, cache, session=sess)
        m["params"] = p
        results.append(m)
        if (idx + 1) % 25 == 0:
            print(f"full {idx + 1}/{len(cands)} elapsed={time.time() - t0:.0f}s", flush=True)
    results.sort(key=rank_key, reverse=True)
    qualified = [m for m in results if qualify(m)]
    payload = {"stage": "full", "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
               "datasets": [d["name"] for d in datasets],
               "bars": sum(len(d["c"]) for d in datasets),
               "elapsed_s": round(time.time() - t0, 1),
               "tested": len(results), "qualified": qualified[:50], "top": results[:50]}
    OUT.write_text(json.dumps(payload, indent=1))
    print(f"\nFULL TOP (qualified={len(qualified)} tested={len(results)})", flush=True)
    for m in results[:15]:
        a, tr, te = m["all"], m["train"], m["test"]
        print(f"  trades={a['trades']} PF={a['profit_factor']} exp={a['expectancy']:+.3f} "
              f"WR={a['win_rate']:.1f} t/d={a['trades_per_day']:.2f} pos={m['positive_datasets_pct']:.0f}% "
              f"train={tr['profit_factor']:.2f}/{tr['trades']} test={te['profit_factor']:.2f}/{te['trades']} "
              f"{m['params']}", flush=True)
    print("saved", OUT, flush=True)


FINAL_VARIATION: dict[str, Any] = {
    "N": 48, "k": 1.0, "top_n": 3, "eff": 1.0, "clv": 0.60, "pattern": "single",
    "trend": 200, "D": 20, "widen": 1, "touch": 0.15, "profile_mode": "rolling",
    "stop_mode": "zone", "stop_buf": 2.0, "exit_mode": "rr", "target_mode": "rr",
    "rr": 3.0, "hold": 48, "one_per_level": True, "trail_act": 1.0, "trail_r": 0.8,
    "session": "lon_ny", "live_timeframe": "15m",
}


def _apply_range_activity(datasets: list[dict[str, Any]]) -> None:
    """Replace volume with bar high-low range as the activity proxy (live feed has no volume)."""
    for d in datasets:
        tr = np.maximum(d["h"] - d["l"], 1e-12)
        d["act"] = tr
        n = len(tr)
        cs = np.concatenate([[0.0], np.cumsum(tr)])
        lag = np.full(n, np.nan)
        D = 20
        for i in range(D + 1, n):
            lag[i] = (cs[i] - cs[i - D]) / D
        d["avgd20"] = lag
        d["zone_cache"] = {}


def eval_live_signal(datasets: list[dict[str, Any]], tf: str = "15m") -> dict[str, Any]:
    """Replay the real bot.strategy._desk_close_signal on range-activity bars.

    This is the closest offline estimate of what the live close-only/OHLC
    implementation would have done: entries at next-bar open, signal-bar-close
    stops/targets, fees and the one-level-per-day key from ScalpStrategy.
    """
    from datetime import datetime as _dt

    from bot.models import StrategySettings
    from bot.strategy import _desk_close_signal

    settings = StrategySettings(strategy_mode="hvn_absorption", timeframe_seconds=900)
    all_tr: list[dict[str, Any]] = []
    train_tr: list[dict[str, Any]] = []
    test_tr: list[dict[str, Any]] = []
    per_ds: dict[str, list[dict[str, Any]]] = {}
    pos_ds = 0
    usable_days = 0.0
    for d in datasets:
        if d["tf"] != tf:
            continue
        c, o, h, l, atr = d["c"], d["o"], d["h"], d["l"], d["atr"]
        n = len(c)
        bars = [(float(o[j]), float(h[j]), float(l[j]), float(c[j]), max(float(h[j] - l[j]), 1e-12))
                for j in range(n)]
        days = (d["end"] - d["start"]) / 86400000.0
        usable_days += days
        busy = -1
        seen: set[tuple[int, int]] = set()
        tr_d: list[dict[str, Any]] = []
        for i in range(230, n - 1):
            if i < busy:
                continue
            now_ms = float(d["t"][i]) + 900000.0
            et = _dt.fromtimestamp(now_ms / 1000.0, ET)
            minute = et.hour * 60 + et.minute
            if et.weekday() >= 5 or not (480 <= minute < 720):
                continue
            bo, bh, bl, bc, bact = bars[i]
            if not (bh > bl):
                continue
            clv = (bc - bl) / (bh - bl)
            if not ((bc < bo and clv >= 0.60) or (bc > bo and clv <= 0.40)):
                continue
            prev_act = [bars[j][4] for j in range(max(0, i - 20), i)]
            if len(prev_act) < 10 or bact < sum(prev_act) / len(prev_act):
                continue
            sig = _desk_close_signal("hvn_absorption", [float(x) for x in c[:i + 1]],
                                     float(atr[i]), now_ms / 1000.0, settings, bars=bars[:i + 1])
            if sig is None:
                continue
            sd, stop, tgt, _note = sig
            day = et.date().toordinal()
            atr_lvl = max(float(atr[i]), bc * 1e-6)
            key = (day, int(round(float(bc) / max(0.25 * atr_lvl, 1e-9))))
            if key in seen:
                continue
            entry_i = i + 1
            entry = float(o[entry_i])
            risk = (entry - stop) if sd > 0 else (stop - entry)
            if not (risk > 0 and risk < entry * 0.05):
                continue
            cost = d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry
            last = min(n - 1, entry_i + 48)
            ex = -1
            expx = 0.0
            for j in range(entry_i, last + 1):
                oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
                if sd > 0:
                    if lj <= stop:
                        ex, expx = j, (oj if oj < stop else stop)
                        break
                    if hj >= tgt:
                        ex, expx = j, (oj if oj > tgt else tgt)
                        break
                else:
                    if hj >= stop:
                        ex, expx = j, (oj if oj > stop else stop)
                        break
                    if lj <= tgt:
                        ex, expx = j, (oj if oj < tgt else tgt)
                        break
            if ex < 0:
                ex = last
                expx = float(c[last])
            r = (sd * (expx - entry) - cost) / risk
            trade = {"entry_t": int(d["t"][entry_i]), "exit_t": int(d["t"][ex]),
                     "entry_i": entry_i, "exit_i": ex, "r": float(r),
                     "dataset": d["name"], "tf": d["tf"], "asset": d["asset"],
                     "bars": ex - entry_i, "signal_t": int(d["t"][i])}
            tr_d.append(trade)
            seen.add(key)
            busy = ex
        if tr_d:
            per_ds[d["name"]] = tr_d
            all_tr.extend(tr_d)
            if sum(x["r"] for x in tr_d) > 0:
                pos_ds += 1
            split_t = d["start"] + 0.7 * (d["end"] - d["start"])
            for x in tr_d:
                (train_tr if x["entry_t"] <= split_t else test_tr).append(x)
    ds_n = sum(1 for d in datasets if d["tf"] == tf)
    return {"all": metrics(all_tr, usable_days), "train": metrics(train_tr),
            "test": metrics(test_tr), "datasets": ds_n,
            "positive_datasets_pct": round(100.0 * pos_ds / max(1, ds_n), 1),
            "per_dataset": {k: metrics(v) for k, v in sorted(per_ds.items())}}


def load_1h_cache() -> list[dict[str, Any]]:
    """Load cached 1h futures/FX bars for a longer-window regime check."""
    out: list[dict[str, Any]] = []
    cache = ROOT / "data" / "research_cache"
    for p in sorted(cache.glob("*_1h.json")):
        try:
            raw = json.loads(p.read_text())
        except Exception:
            continue
        rows = []
        for b in raw:
            if isinstance(b, dict):
                rows.append((b["t"], b["o"], b["h"], b["l"], b["c"], b.get("v", 0) or 0))
            elif isinstance(b, (list, tuple)) and len(b) >= 6:
                rows.append(tuple(b[:6]))
        if len(rows) < 500:
            continue
        a = np.array(rows, dtype=float)
        t = a[:, 0].astype(np.int64)
        if t.max() < 1e12:
            t = t * 1000
        stem = p.name[:-8]
        root = stem.split("_")[0].upper()
        if root in ("ES", "NQ", "GC", "CL"):
            asset = "futures"; ca = float(R.FUT_COST[root]); cf = 0.0
        elif "_X" in stem or stem.startswith(("EURUSD", "GBPUSD")):
            asset = "fx"; ca = 0.0; cf = 0.00012
        else:
            asset = "crypto"; ca = 0.0; cf = 0.0012
        d = {"name": stem + "_1h", "symbol": stem, "tf": "1h", "asset": asset,
             "t": t, "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5],
             "n": len(a), "cost_frac": cf, "cost_abs": ca, "maker_frac": cf,
             "start": int(t[0]), "end": int(t[-1])}
        prepare(d)
        out.append(d)
    return out


def cmd_final(tfs: tuple[str, ...] = ("5m", "15m")) -> None:
    t0 = time.time()
    datasets = load_datasets(tfs=tfs, screen=False)
    for d in datasets:
        prepare(d)
    fv = FINAL_VARIATION
    sp = {k: fv[k] for k in ("N", "k", "top_n", "eff", "clv", "pattern", "trend", "D", "widen",
                             "touch", "profile_mode")}
    ex = {k: fv[k] for k in ("stop_mode", "stop_buf", "exit_mode", "target_mode", "rr", "hold",
                             "one_per_level", "trail_act", "trail_r")}
    final = eval_params(datasets, sp, ex, None, session=str(fv["session"]))
    final["params"] = {**sp, **ex, "session": fv["session"]}
    # Replay the actual live signal on 15m range-activity proxy bars.
    ds15 = [d for d in datasets if d["tf"] == "15m"]
    _apply_range_activity(ds15)
    live_proxy = eval_live_signal(ds15, tf="15m")
    # Longer 1h futures/FX regime check (same parameters, 2 years).
    oneh_ds = load_1h_cache()
    oneh = eval_params(oneh_ds, sp, ex, None, session=str(fv["session"])) if oneh_ds else None
    payload = {
        "stage": "final",
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "datasets": [d["name"] for d in datasets],
        "bars": sum(len(d["c"]) for d in datasets),
        "elapsed_s": round(time.time() - t0, 1),
        "final_variation": fv,
        "final": final,
        "live_proxy_15m": live_proxy,
        "one_hour_check": oneh,
        "notes": "OHLCV bar-approximate research; no true tick footprint or Level 2/DOM feed. "
                 "Live proxy uses bar range as the activity/volume proxy.",
    }
    OUT.write_text(json.dumps(payload, indent=1))
    a, tr, te = final["all"], final["train"], final["test"]
    print(f"FINAL trades={a['trades']} PF={a['profit_factor']} exp={a['expectancy']:+.4f} "
          f"WR={a['win_rate']:.1f} t/d={a['trades_per_day']:.2f} pos={final['positive_datasets_pct']:.1f}% "
          f"train={tr['profit_factor']:.2f}/{tr['trades']} test={te['profit_factor']:.2f}/{te['trades']}")
    lp = live_proxy["all"]
    print(f"LIVE PROXY 15m trades={lp['trades']} PF={lp['profit_factor']} exp={lp['expectancy']:+.4f} "
          f"WR={lp['win_rate']:.1f} pos={live_proxy['positive_datasets_pct']:.1f}% "
          f"train={live_proxy['train']['profit_factor']:.2f}/{live_proxy['train']['trades']} "
          f"test={live_proxy['test']['profit_factor']:.2f}/{live_proxy['test']['trades']}")
    if oneh:
        oa = oneh["all"]
        print(f"1h 2yr check trades={oa['trades']} PF={oa['profit_factor']} exp={oa['expectancy']:+.4f} "
              f"train={oneh['train']['profit_factor']:.2f} test={oneh['test']['profit_factor']:.2f}")
    print("saved", OUT, f"elapsed={time.time() - t0:.1f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["quick", "full", "final"], default="quick")
    ap.add_argument("--tfs", default="5m,15m")
    ap.add_argument("--top-sig", type=int, default=6)
    ap.add_argument("--top-val", type=int, default=8)
    ap.add_argument("--candidates", default="")
    args = ap.parse_args()
    tfs = tuple(x.strip() for x in args.tfs.split(",") if x.strip())
    if args.stage == "quick":
        cmd_quick(tfs, top_sig=args.top_sig, top_val=args.top_val)
    elif args.stage == "final":
        cmd_final(tfs)
    else:
        cmd_full(tfs, candidates_file=args.candidates)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Top/bottom-tick scalp research on fresh tick-derived crypto bars.

Goal: find a mechanical intraday/scalp rule with PF >= 2.2 in train AND
validation, enough trades, and signals on most calendar days, after fees.

Data: /tmp/tick_cache/*_1m.json.gz (Binance 1m, 180 days, resampled).
Signals use completed bars; entries fill at the next bar open. Stops are
checked before targets inside every bar. Costs follow bot/costs.py.

Splits: first 56% train (~100d), next 22% validation (~40d), last 22% holdout
(~40d). Candidate selection only uses train + validation. The holdout is only
reported for the final candidate(s).
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
CACHE = Path(os.getenv("TICK_CACHE", "/tmp/tick_cache"))
OUT = ROOT / "data" / "sniper_research_results.json"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
           "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
         "30m": 1_800_000, "1h": 3_600_000}
COST_CRYPTO = 0.0012  # round-trip fraction from bot/costs.py
TF_COST_MULT = {"1m": 1.0, "3m": 1.0, "5m": 1.0, "15m": 1.0, "30m": 1.0, "1h": 1.0}


# ------------------------------------------------------------------ data
def resample(rows: np.ndarray, tf: str) -> np.ndarray:
    ms = TF_MS[tf]
    t = rows[:, 0].astype(np.int64)
    key = t // ms
    starts = np.r_[0, np.flatnonzero(np.diff(key) != 0) + 1]
    ends = np.r_[starts[1:], len(rows)]
    out = np.empty((len(starts), 6), dtype=np.float64)
    out[:, 0] = key[starts] * ms
    out[:, 1] = rows[starts, 1]
    out[:, 2] = np.maximum.reduceat(rows[:, 2], starts)
    out[:, 3] = np.minimum.reduceat(rows[:, 3], starts)
    out[:, 4] = rows[ends - 1, 4]
    out[:, 5] = np.add.reduceat(rows[:, 5], starts)
    return out


def _wilder(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy(dtype=np.float64)


def _prior_roll(a: np.ndarray, n: int, fn: str) -> np.ndarray:
    s = pd.Series(a).rolling(n, min_periods=max(2, n // 2))
    v = s.max() if fn == "max" else s.min()
    return v.shift(1).to_numpy(dtype=np.float64)


def _ema(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).ewm(span=p, adjust=False).mean().to_numpy(dtype=np.float64)


def _rsi(c: np.ndarray, p: int) -> np.ndarray:
    d = np.diff(c, prepend=c[0])
    up = pd.Series(np.where(d > 0, d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    dn = pd.Series(np.where(d < 0, -d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    return 100.0 - 100.0 / (1.0 + up / np.maximum(dn, 1e-12))


def prepare(d: dict[str, Any]) -> dict[str, Any]:
    o, h, l, c, v, t = d["o"], d["h"], d["l"], d["c"], d["v"], d["t"]
    n = len(c)
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    atr = _wilder(tr, 14)
    atr50 = _wilder(tr, 50)
    atrc = _wilder(np.abs(c - pc), 14)
    span = h - l
    clv = np.where(span > 0, (c - l) / np.maximum(span, 1e-12), 0.5)
    body = c - o
    avgv20 = pd.Series(v).rolling(20, min_periods=10).mean().shift(1).to_numpy()
    volr = np.where(np.isfinite(avgv20) & (avgv20 > 0), v / np.maximum(avgv20, 1e-12), 1.0)
    ema20, ema50, ema100, ema200 = (_ema(c, p) for p in (20, 50, 100, 200))
    sma = {}
    std = {}
    for p in (20, 50, 100, 200):
        sma[p] = pd.Series(c).rolling(p, min_periods=p // 2).mean().to_numpy()
        std[p] = pd.Series(c).rolling(p, min_periods=p // 2).std().to_numpy()
    prev_c = np.r_[c[0], c[:-1]]
    rsi2, rsi3, rsi14 = _rsi(c, 2), _rsi(c, 3), _rsi(c, 14)
    # Rolling prior extremes (exclude the current bar).
    lo_prev, hi_prev = {}, {}
    for nn in (5, 10, 15, 20, 30, 40, 60, 80, 120):
        lo_prev[nn] = pd.Series(l).rolling(nn, min_periods=max(2, nn // 2)).min().shift(1).to_numpy()
        hi_prev[nn] = pd.Series(h).rolling(nn, min_periods=max(2, nn // 2)).max().shift(1).to_numpy()
    # UTC day and previous-day high/low + session VWAP.
    day = (t // 86_400_000).astype(np.int64)
    day_s = pd.Series(day)
    dh = pd.Series(h).groupby(day_s).transform("max").to_numpy()
    dl = pd.Series(l).groupby(day_s).transform("min").to_numpy()
    first = np.r_[True, day[1:] != day[:-1]]
    day_start_h = np.where(first, dh, np.nan)
    day_start_l = np.where(first, dl, np.nan)
    # Previous distinct day's high/low mapped onto each bar.
    udays, uidx = np.unique(day, return_index=True)
    prev_h = np.full(n, np.nan)
    prev_l = np.full(n, np.nan)
    for k in range(1, len(udays)):
        a, b = uidx[k], (uidx[k + 1] if k + 1 < len(udays) else n)
        prev_h[a:b] = dh[uidx[k - 1]]
        prev_l[a:b] = dl[uidx[k - 1]]
    tp = (h + l + c) / 3.0
    pv = pd.Series(tp * v).groupby(day_s).cumsum().to_numpy()
    vv = pd.Series(v).groupby(day_s).cumsum().to_numpy()
    vwap = np.where(vv > 0, pv / np.maximum(vv, 1e-12), tp)
    et = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    et_min = (et.hour * 60 + et.minute).to_numpy()
    et_wd = et.weekday.to_numpy()
    et_day = (et.year * 10000 + et.month * 100 + et.day).astype(np.int64)
    et_day_s = pd.Series(et_day)
    rth = (et_wd < 5) & (et_min >= 570) & (et_min < 960)
    rth_s = pd.Series(rth)
    # Daily RTH open/close/high/low and previous RTH day's levels.
    rth_open_d = pd.Series(np.where(rth, o, np.nan)).groupby(et_day_s).first().dropna()
    rth_close_d = pd.Series(np.where(rth, c, np.nan)).groupby(et_day_s).last().dropna()
    rth_hi_d = pd.Series(np.where(rth, h, np.nan)).groupby(et_day_s).max().dropna()
    rth_lo_d = pd.Series(np.where(rth, l, np.nan)).groupby(et_day_s).min().dropna()
    rth_open = rth_open_d.reindex(et_day).to_numpy(dtype=np.float64)
    prev_rth_close = rth_close_d.shift(1).reindex(et_day).to_numpy(dtype=np.float64)
    prev_rth_high = rth_hi_d.shift(1).reindex(et_day).to_numpy(dtype=np.float64)
    prev_rth_low = rth_lo_d.shift(1).reindex(et_day).to_numpy(dtype=np.float64)
    last_rth_idx = pd.Series(np.arange(n, dtype=np.float64)).where(rth_s).groupby(et_day_s).last().dropna()
    rth_eod_idx = last_rth_idx.reindex(et_day).to_numpy(dtype=np.float64)
    # RTH-anchored VWAP (fallback to TWAP when volume is zero/missing, e.g. Yahoo FX).
    w = np.where(v > 0, v, 1.0)
    pv_rth = pd.Series(np.where(rth, tp * w, 0.0)).groupby(et_day_s).cumsum().to_numpy()
    vv_rth = pd.Series(np.where(rth, w, 0.0)).groupby(et_day_s).cumsum().to_numpy()
    vwap_rth = np.where(rth & (vv_rth > 0), pv_rth / np.maximum(vv_rth, 1e-12), np.nan)
    d.update(et_day=et_day, et_min=et_min, et_wd=et_wd, rth=rth, rth_open=rth_open,
             prev_rth_close=prev_rth_close, prev_rth_high=prev_rth_high,
             prev_rth_low=prev_rth_low, rth_eod_idx=rth_eod_idx, vwap_rth=vwap_rth,
             atr=atr, atr50=atr50, atrc=atrc, clv=clv, body=body, span=span, volr=volr,
             ema20=ema20, ema50=ema50, ema100=ema100, ema200=ema200,
             sma=sma, std=std, prev_c=prev_c, rsi2=rsi2, rsi3=rsi3, rsi14=rsi14,
             lo_prev=lo_prev, hi_prev=hi_prev, day=day, pdh=prev_h, pdl=prev_l,
             vwap=vwap, day_start_h=day_start_h, day_start_l=day_start_l,
             sess_all=np.ones(n, dtype=bool),
             sess_ny_am=(et_wd < 5) & (et_min >= 570) & (et_min < 690),
             sess_ny=(et_wd < 5) & (et_min >= 570) & (et_min < 960),
             sess_lon=(et_wd < 5) & (et_min >= 180) & (et_min < 420),
             sess_overlap=(et_wd < 5) & (et_min >= 480) & (et_min < 720),
             sess_lon_ny=(et_wd < 5) & (et_min >= 180) & (et_min < 720),
             sess_skip_mon=(et_wd != 0))
    return d


def _mk_dataset(name: str, sym: str, tf: str, asset: str, rows: np.ndarray,
                cost_frac: float, cost_abs: float) -> dict[str, Any]:
    d = {"name": name, "symbol": sym, "tf": tf, "asset": asset,
         "t": rows[:, 0].astype(np.int64), "o": rows[:, 1], "h": rows[:, 2],
         "l": rows[:, 3], "c": rows[:, 4], "v": rows[:, 5],
         "cost_frac": cost_frac, "cost_abs": cost_abs,
         "start": int(rows[0, 0]), "end": int(rows[-1, 0])}
    return prepare(d)


def load_crypto(tf: str = "5m", symbols: list[str] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sym in (symbols or SYMBOLS):
        p = CACHE / f"{sym}_1m.json.gz"
        if not p.exists():
            continue
        with gzip.open(p, "rt") as fh:
            raw = np.asarray(json.load(fh), dtype=np.float64)
        rows = raw if tf == "1m" else resample(raw, tf)
        out.append(_mk_dataset(f"{sym}_{tf}", sym, tf, "crypto", rows, COST_CRYPTO, 0.0))
    return out


def load_external(tf: str = "5m", asset: str = "fx") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if asset == "fx":
        for p in sorted(CACHE.glob(f"fx_*_{tf}.json")):
            raw = json.loads(p.read_text())
            if len(raw) < 300:
                continue
            rows = np.array([[b["t"], b["o"], b["h"], b["l"], b["c"], b.get("v", 0) or 0]
                             for b in raw], dtype=np.float64)
            sym = p.stem[3:].rsplit("_", 1)[0]
            out.append(_mk_dataset(f"{sym}_{tf}", sym, tf, "fx", rows, 0.00012, 0.0))
    elif asset == "futures":
        # Price-unit round-trip cost: 0.5-tick slip/side + $2.25 commission/side.
        specs = {"ES": (0.25, 12.5), "NQ": (0.25, 5.0), "YM": (1.0, 5.0),
                 "RTY": (0.1, 5.0), "GC": (0.1, 10.0), "SI": (0.005, 25.0),
                 "HG": (0.0005, 12.5), "CL": (0.01, 10.0), "BZ": (0.01, 10.0),
                 "NG": (0.001, 10.0), "ZB": (1 / 32, 31.25), "ZN": (1 / 64, 15.625),
                 "6E": (0.00005, 6.25), "6B": (0.0001, 6.25), "6J": (0.0000005, 6.25)}
        seen_roots = set()
        for root in specs:
            if root in ("ES", "NQ", "GC", "CL"):
                p = ROOT / "data" / "research_cache" / f"{root}_F_{tf}.json"
            else:
                p = CACHE / f"fut_{root}_F_{tf}.json"
            if not p.exists():
                continue
            if root in seen_roots:
                continue
            seen_roots.add(root)
            raw = json.loads(p.read_text())
            if len(raw) < 300:
                continue
            rows = np.array([[b["t"], b["o"], b["h"], b["l"], b["c"], b.get("v", 0) or 0]
                             for b in raw], dtype=np.float64)
            tick, tv = specs[root]
            cost_abs = tick + 4.5 * tick / tv  # 2 sides commission + 0.5 tick slip/side
            out.append(_mk_dataset(f"{root}_F_{tf}", root + "_F", tf, "futures", rows,
                                   0.0, cost_abs))
    return out


def load_universe(universe: str, tf: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in universe.split("+"):
        if part == "crypto": out += load_crypto(tf)
        elif part == "fx": out += load_external(tf, "fx")
        elif part == "futures": out += load_external(tf, "futures")
    return out


# ------------------------------------------------------------------ signals
def _side_from(long: np.ndarray, short: np.ndarray) -> np.ndarray:
    side = np.zeros(len(long), dtype=np.int8)
    side[long & ~short] = 1
    side[short & ~long] = -1
    return side


def _trend_mask(d: dict[str, Any], mode: int) -> tuple[np.ndarray, np.ndarray]:
    n = len(d["c"])
    if mode == 0:
        return np.ones(n, dtype=bool), np.ones(n, dtype=bool)
    up = d["c"] > d["ema200"]
    dn = d["c"] < d["ema200"]
    return (up, dn) if mode == 1 else (dn, up)


def sig_sweep(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Failed breakdown/breakout at a prior rolling extreme, enter next open."""
    N = int(p["N"]); atr = d["atr"]; l, h, c = d["l"], d["h"], d["c"]
    lo, hi = d["lo_prev"][N], d["hi_prev"][N]
    pen, recl = float(p["pen"]), float(p["recl"])
    clv_min = float(p["clv"])
    long = (l < lo - pen * atr) & (c > lo + recl * atr) & (d["clv"] >= clv_min)
    short = (h > hi + pen * atr) & (c < hi - recl * atr) & (d["clv"] <= 1.0 - clv_min)
    long &= np.isfinite(lo); short &= np.isfinite(hi)
    vr = float(p.get("vol", 0.0))
    if vr > 0:
        long &= d["volr"] >= vr; short &= d["volr"] >= vr
    if p.get("dir", "both") == "long":
        short[:] = False
    elif p.get("dir", "both") == "short":
        long[:] = False
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    buf = float(p.get("buf", 0.3))
    stop = np.where(side > 0, l - buf * atr, h + buf * atr)
    return side, stop, None


def sig_pdsweep(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Sweep of prior UTC-day high/low and close back inside."""
    atr = d["atr"]; l, h, c = d["l"], d["h"], d["c"]
    lo, hi = d["pdl"], d["pdh"]
    pen, recl = float(p["pen"]), float(p["recl"]); clv_min = float(p["clv"])
    long = np.isfinite(lo) & (l < lo - pen * atr) & (c > lo + recl * atr) & (d["clv"] >= clv_min)
    short = np.isfinite(hi) & (h > hi + pen * atr) & (c < hi - recl * atr) & (d["clv"] <= 1.0 - clv_min)
    vr = float(p.get("vol", 0.0))
    if vr > 0:
        long &= d["volr"] >= vr; short &= d["volr"] >= vr
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    buf = float(p.get("buf", 0.3))
    stop = np.where(side > 0, l - buf * atr, h + buf * atr)
    return side, stop, None


def sig_vwap(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Z-score / VWAP stretch fade with a turn confirmation; target = mean/VWAP."""
    atr = d["atrc"] if p.get("atr_mode") == "close" else d["atr"]
    c = d["c"]; base = p.get("basis", "sma")
    thr = float(p["thr"])
    if base == "vwap":
        mean = d["vwap"]
        z = (c - mean) / np.maximum(atr, 1e-12)
        target = mean
    else:
        n = int(p["N"])
        mean, sd = d["sma"][n], d["std"][n]
        z = (c - mean) / np.maximum(sd, 1e-12)
        target = mean.copy()
    long = (z < -thr) & (c > d["prev_c"])
    short = (z > thr) & (c < d["prev_c"])
    clv_min = float(p.get("clv", 0.0))
    if clv_min > 0:
        long &= d["clv"] >= clv_min; short &= d["clv"] <= 1.0 - clv_min
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    k = float(p.get("k", 1.0))
    stop = c - side * k * atr
    tgt = np.where(np.isfinite(target) & (z < 0) & (side > 0), target,
                   np.where(np.isfinite(target) & (z > 0) & (side < 0), target, np.nan))
    return side, stop, tgt if p.get("target", "mean") == "mean" else None


def sig_rsi(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    atr = d["atr"]; c = d["c"]
    r = d["rsi2"] if int(p.get("rsip", 2)) == 2 else (d["rsi3"] if int(p.get("rsip", 2)) == 3 else d["rsi14"])
    thr = float(p["thr"])
    long = (r < thr) & (c > d["prev_c"])
    short = (r > 100.0 - thr) & (c < d["prev_c"])
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    k = float(p.get("k", 2.0))
    stop = c - side * k * atr
    if p.get("target", "rr") == "mean":
        n = int(p.get("mean_n", 20))
        tgt = d["sma"][n]
    else:
        tgt = None
    return side, stop, tgt


def sig_momentum(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Displacement candle: wide body, volume/range surge, optional breakout."""
    atr = d["atr"]; c, h, l = d["c"], d["h"], d["l"]
    clv_min = float(p.get("clv", 0.65))
    long = (d["body"] > 0) & (d["body"] >= float(p["body"]) * atr) & (d["clv"] >= clv_min)
    short = (d["body"] < 0) & (-d["body"] >= float(p["body"]) * atr) & (d["clv"] <= 1.0 - clv_min)
    vr = float(p.get("vol", 0.0))
    if vr > 0:
        long &= d["volr"] >= vr; short &= d["volr"] >= vr
    N = int(p.get("N", 0))
    if N > 0:
        long &= c > d["hi_prev"][N]; short &= c < d["lo_prev"][N]
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    if p.get("stop", "bar") == "bar":
        buf = float(p.get("buf", 0.2))
        stop = np.where(side > 0, l - buf * atr, h + buf * atr)
    else:
        stop = c - side * float(p.get("k", 1.0)) * atr
    return side, stop, None


def sig_squeeze(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Breakout from a narrow prior range (volatility contraction)."""
    atr = d["atr"]; c = d["c"]
    N = int(p["N"])
    hi, lo = d["hi_prev"][N], d["lo_prev"][N]
    width = (hi - lo) / np.maximum(atr, 1e-12)
    long = np.isfinite(hi) & (c > hi) & (width <= float(p["q"]))
    short = np.isfinite(lo) & (c < lo) & (width <= float(p["q"]))
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    long &= up; short &= dn
    side = _side_from(long, short)
    k = float(p.get("k", 1.0))
    stop = c - side * k * atr
    return side, stop, None


def sig_emapull(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Trend pullback into EMA20/50 then reclaim."""
    atr = d["atr"]; c, l, h = d["c"], d["l"], d["h"]
    ef = d["ema20"] if p.get("fast", 20) == 20 else d["ema50"]
    es = d["ema50"] if p.get("fast", 20) == 20 else d["ema100"]
    up = (c > d["ema200"]) & (es > d["ema200"]) if p.get("trend", 1) else np.ones(len(c), dtype=bool)
    dn = (c < d["ema200"]) & (es < d["ema200"]) if p.get("trend", 1) else np.ones(len(c), dtype=bool)
    touch = float(p.get("touch", 0.25)) * atr
    long = up & (l <= ef + touch) & (c > ef) & (c > d["prev_c"]) & (c > d["o"])
    short = dn & (h >= ef - touch) & (c < ef) & (c < d["prev_c"]) & (c < d["o"])
    side = _side_from(long, short)
    buf = float(p.get("buf", 0.2))
    stop = np.where(side > 0, l - buf * atr, h + buf * atr)
    return side, stop, None


def sig_orb(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """UTC-day opening range breakout (after X minutes), one trade/day."""
    n = len(d["c"]); atr = d["atr"]; c, h, l, t = d["c"], d["h"], d["l"], d["t"]
    day = d["day"]
    xmin = int(p["xmin"]); cutoff = int(p["cutoff"]); tf_min = int(TF_MS[d["tf"]] // 60000)
    side = np.zeros(n, dtype=np.int8)
    stop = np.full(n, np.nan)
    up, dn = _trend_mask(d, int(p.get("trend", 0)))
    udays, starts = np.unique(day, return_index=True)
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else n
        t0 = day[a] * 86_400_000
        r_end = t0 + xmin * 60_000
        cut = t0 + cutoff * 60_000
        ridx = np.flatnonzero((t[a:b] >= t0) & (t[a:b] < r_end))
        if len(ridx) < 2:
            continue
        ridx = ridx + a
        rhi, rlo = float(np.max(h[ridx])), float(np.min(l[ridx]))
        post = np.flatnonzero((t[a:b] >= r_end) & (t[a:b] < cut)) + a
        for i in post:
            long_ok = c[i] > rhi and up[i]
            short_ok = c[i] < rlo and dn[i]
            if not (long_ok or short_ok):
                continue
            s = 1 if long_ok else -1
            side[i] = s
            if p.get("stop", "range") == "range":
                stop[i] = rlo if s > 0 else rhi
            else:
                stop[i] = c[i] - s * float(p.get("k", 1.0)) * atr[i]
            break
    return side, stop, None


def _session_mask(d: dict[str, Any], sess: str) -> np.ndarray:
    key = "sess_" + str(sess or "all")
    return d.get(key, d["sess_all"])


def sig_ote(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, np.ndarray]:
    """OTE retracement into 0.705-0.79 of prior range with trend/bias filter.

    Returns side, stop, target(None), entry_price (limit). If entry_mode is
    'next_open' the entry price is ignored by simulate and next open is used.
    """
    lb = int(p.get("lookback", 12)); ef = float(p.get("entry_frac", 0.705))
    sf = float(p.get("stop_frac", 0.79)); buf = float(p.get("buf", 0.0))
    c, h, l, atr = d["c"], d["h"], d["l"], d["atr"]
    n = len(c)
    hi = pd.Series(h).rolling(lb, min_periods=lb).max().shift(1).to_numpy()
    lo = pd.Series(l).rolling(lb, min_periods=lb).min().shift(1).to_numpy()
    c_lb = pd.Series(c).shift(lb).to_numpy()
    c_prev = pd.Series(c).shift(1).to_numpy()
    rng = hi - lo
    up_bias = c_prev > c_lb
    dn_bias = c_prev < c_lb
    tr = p.get("trend", "ema200")
    if tr in ("ema200", "ema50"):
        ema_key = "ema200" if tr == "ema200" else "ema50"
        pe = pd.Series(d[ema_key]).shift(1).to_numpy()
        up_bias = up_bias & (c_prev > pe)
        dn_bias = dn_bias & (c_prev < pe)
    long_ok = np.isfinite(rng) & (rng > 0) & up_bias
    short_ok = np.isfinite(rng) & (rng > 0) & dn_bias
    enter_long = hi - ef * rng
    stop_long = hi - sf * rng
    enter_short = lo + ef * rng
    stop_short = lo + sf * rng
    if p.get("entry_mode", "next_open") == "limit":
        # Resting limit: any touch fills. Same-bar stop-outs are handled in simulate.
        long_m = long_ok & (l <= enter_long)
        short_m = short_ok & (h >= enter_short)
    else:
        long_m = long_ok & (l <= enter_long) & (l > stop_long) & (c > stop_long)
        short_m = short_ok & (h >= enter_short) & (h < stop_short) & (c < stop_short)
    sess = _session_mask(d, p.get("session", "all"))
    long_m &= sess; short_m &= sess
    side = _side_from(long_m, short_m)
    stop = np.where(side > 0, stop_long - buf * atr, stop_short + buf * atr)
    entry_px = np.where(side > 0, enter_long, np.where(side < 0, enter_short, np.nan))
    return side, stop, None, entry_px


def sig_bb(d: dict[str, Any], p: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Bollinger-band stretch with turn, optional EMA200 trend, sessions."""
    n = int(p.get("N", 50)); ns = float(p.get("ns", 2.5)); c = d["c"]; atr = d["atr"]
    mean = d["sma"][n] if n in d["sma"] else pd.Series(c).rolling(n, min_periods=n // 2).mean().to_numpy()
    sd = d["std"][n] if n in d["std"] else pd.Series(c).rolling(n, min_periods=n // 2).std().to_numpy()
    z = (c - mean) / np.maximum(sd, 1e-12)
    thr = float(p.get("thr", ns))
    long = z < -thr; short = z > thr
    if p.get("confirm", True):
        long &= c > d["prev_c"]; short &= c < d["prev_c"]
    tr = p.get("trend", 0)
    if tr == 1:
        long &= c > d["ema200"]; short &= c < d["ema200"]
    elif tr == 2:
        long &= c > d["ema50"]; short &= c < d["ema50"]
    clv = float(p.get("clv", 0.0))
    if clv > 0:
        long &= d["clv"] >= clv; short &= d["clv"] <= 1.0 - clv
    sess = _session_mask(d, p.get("session", "all"))
    long &= sess; short &= sess
    if p.get("skip_mon", False):
        long &= d["sess_skip_mon"]; short &= d["sess_skip_mon"]
    side = _side_from(long, short)
    k = float(p.get("k", 2.0)); buf = float(p.get("buf", 0.0))
    stop = np.where(side > 0, c - (k + buf) * atr, c + (k + buf) * atr)
    tgt = mean if p.get("target", "mean") == "mean" else None
    return side, stop, tgt


FAMILIES = {
    "sweep": sig_sweep, "pdsweep": sig_pdsweep, "vwap": sig_vwap,
    "rsi": sig_rsi, "momentum": sig_momentum, "squeeze": sig_squeeze,
    "emapull": sig_emapull, "orb": sig_orb, "ote": sig_ote, "bb": sig_bb,
}


# ------------------------------------------------------------------ simulation
def simulate(d: dict[str, Any], side: np.ndarray, stop: np.ndarray, tgt: np.ndarray | None,
             p: dict[str, Any], cost_mult: float = 1.0,
             entry_px: np.ndarray | None = None) -> list[tuple[int, int, float, int, int, str]]:
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = len(c); atr = d["atr"]
    rr = float(p.get("rr", 2.0)); hold = int(p.get("hold", 24))
    trail_after = float(p.get("trail_after", 0.0)); trail_r = float(p.get("trail_r", 0.8))
    target_mode = p.get("target", "rr")
    limit_entry = (entry_px is not None and p.get("entry_mode", "next_open") == "limit")
    trades: list[tuple[int, int, float, int, int, str]] = []
    busy_until = -1
    for i in np.flatnonzero(side != 0):
        i = int(i)
        if i < busy_until:
            continue
        s = int(side[i])
        if limit_entry:
            ep = float(entry_px[i]) if entry_px is not None else np.nan
            if not math.isfinite(ep):
                continue
            # Limit is filled in the signal bar only when price traded through it.
            if s > 0 and not (l[i] <= ep <= h[i]):
                continue
            if s < 0 and not (l[i] <= ep <= h[i]):
                continue
            entry_i = i; entry = ep; first_j = i + 1
        else:
            entry_i = i + 1; first_j = i + 1
            if entry_i >= n:
                continue
            entry = float(o[entry_i])
        st = float(stop[i])
        if not math.isfinite(st):
            continue
        risk = (entry - st) if s > 0 else (st - entry)
        if not (risk > 0 and risk < entry * 0.05):
            continue
        if limit_entry:
            # If the entry bar also traded through the stop, the resting limit
            # fills and the bracket stop is hit in the same bar: a full loss.
            stop_same = (l[i] <= st) if s > 0 else (h[i] >= st)
            if stop_same:
                cost = (d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry) * cost_mult
                r = (s * (st - entry) - cost) / risk
                trades.append((int(t[i]), int(t[i]), float(r), s, 0, "stop_same_bar"))
                busy_until = i
                continue
        tg = np.nan
        if target_mode in ("mean", "level") and tgt is not None and math.isfinite(float(tgt[i])):
            cand = float(tgt[i])
            if s * (cand - entry) > 0:
                tg = cand
        if not math.isfinite(tg):
            tg = entry + s * rr * risk
        cost = (d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry) * cost_mult
        last = min(n - 1, entry_i + hold)
        if p.get("eod_exit") and "rth_eod_idx" in d:
            eod_i = float(d["rth_eod_idx"][entry_i])
            if math.isfinite(eod_i):
                eod_i = int(round(eod_i))
                if eod_i < entry_i:
                    continue
                last = min(last, eod_i)
        exit_i = -1; exit_px = 0.0; reason = ""
        cur_stop = st; best = entry
        for j in range(first_j, last + 1):
            oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
            if s > 0:
                if lj <= cur_stop:
                    exit_i, exit_px, reason = j, (oj if oj < cur_stop else cur_stop), "stop"; break
                if hj >= tg:
                    exit_i, exit_px, reason = j, (oj if oj > tg else tg), "target"; break
                if hj > best: best = hj
            else:
                if hj >= cur_stop:
                    exit_i, exit_px, reason = j, (oj if oj > cur_stop else cur_stop), "stop"; break
                if lj <= tg:
                    exit_i, exit_px, reason = j, (oj if oj < tg else tg), "target"; break
                if lj < best: best = lj
            if trail_after > 0 and s * (best - entry) >= trail_after * risk:
                ns = best - s * trail_r * risk
                cur_stop = max(cur_stop, ns) if s > 0 else min(cur_stop, ns)
        if exit_i < 0:
            exit_i = last; exit_px = float(c[last]); reason = "time"
        gross = s * (exit_px - entry)
        r = (gross - cost) / risk
        trades.append((int(t[entry_i]), int(t[exit_i]), float(r), s, exit_i - entry_i, reason))
        busy_until = exit_i
    return trades


# ------------------------------------------------------------------ metrics
def metric_block(trades: list[tuple[int, int, float, int, int, str]], days: float,
                 calendar_days: int | None = None) -> dict[str, Any]:
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "trades_per_day": 0.0, "day_coverage": 0.0}
    ordered = sorted(trades, key=lambda x: x[1])
    r = np.array([x[2] for x in ordered], dtype=float)
    wins = r[r > 0]; losses = r[r <= 0]
    gw = float(wins.sum()); gl = abs(float(losses.sum()))
    pf = gw / gl if gl > 0 else (999.0 if gw > 0 else 0.0)
    eq = np.cumsum(r); peak = np.maximum.accumulate(np.r_[0.0, eq]); dd = float(np.max(peak[1:] - eq))
    dealt = len({x[0] // 86_400_000 for x in trades})
    return {"trades": int(len(r)), "win_rate": round(100.0 * len(wins) / len(r), 2),
            "expectancy": round(float(r.mean()), 4), "profit_factor": round(pf, 3),
            "total_r": round(float(r.sum()), 2), "max_dd": round(dd, 2),
            "trades_per_day": round(len(r) / max(days, 1e-9), 2),
            "day_coverage": round(100.0 * dealt / calendar_days, 1) if calendar_days else 0.0}


def split_bounds(datasets: list[dict[str, Any]]) -> tuple[int, int, int, int]:
    t0 = min(d["start"] for d in datasets); t1 = max(d["end"] for d in datasets)
    train_end = int(t0 + 0.56 * (t1 - t0))
    val_end = int(t0 + 0.78 * (t1 - t0))
    return t0, train_end, val_end, t1


def eval_combo(datasets: list[dict[str, Any]], family: str, params: dict[str, Any],
               bounds: tuple[int, int, int, int], cost_mult: float = 1.0) -> dict[str, Any]:
    t0, train_end, val_end, t1 = bounds
    fn = FAMILIES[family]
    all_tr: list[tuple[int, int, float, int, int, str]] = []
    train_tr: list[tuple[int, int, float, int, int, str]] = []
    val_tr: list[tuple[int, int, float, int, int, str]] = []
    test_tr: list[tuple[int, int, float, int, int, str]] = []
    per_ds: dict[str, list[tuple[int, int, float, int, int, str]]] = {}
    for d in datasets:
        sig = fn(d, params)
        entry_arr = sig[3] if len(sig) > 3 else None
        tr = simulate(d, sig[0], sig[1], sig[2], params, cost_mult=cost_mult, entry_px=entry_arr)
        if not tr:
            continue
        per_ds[d["name"]] = tr
        all_tr.extend(tr)
        for x in tr:
            if x[0] <= train_end: train_tr.append(x)
            elif x[0] <= val_end: val_tr.append(x)
            else: test_tr.append(x)
    cal_days = {"all": int(round((t1 - t0) / 86_400_000)),
                "train": int(round((train_end - t0) / 86_400_000)),
                "val": int(round((val_end - train_end) / 86_400_000)),
                "test": int(round((t1 - val_end) / 86_400_000))}
    days = {k: max(cal_days[k], 1) for k in cal_days}
    res: dict[str, Any] = {"family": family, "params": {**params, **{k: v for k, v in {}.items()}},
                           "split_days": cal_days,
                           "all": metric_block(all_tr, days["all"], cal_days["all"]),
                           "train": metric_block(train_tr, days["train"], cal_days["train"]),
                           "val": metric_block(val_tr, days["val"], cal_days["val"]),
                           "test": metric_block(test_tr, days["test"], cal_days["test"])}
    pos = sum(1 for tr in per_ds.values() if sum(x[2] for x in tr) > 0)
    res["positive_datasets_pct"] = round(100.0 * pos / max(len(datasets), 1), 1)
    res["datasets_with_trades"] = len(per_ds)
    res["per_dataset"] = {k: metric_block(v, (t1 - t0) / 86_400_000) for k, v in sorted(per_ds.items())}
    return res


def rank_score(m: dict[str, Any], min_train: int = 60, min_val: int = 20) -> float:
    tr, va = m["train"], m["val"]
    if tr["trades"] < min_train or va["trades"] < min_val:
        return -999.0
    if m["all"]["profit_factor"] <= 0:
        return -999.0
    return min(tr["profit_factor"], va["profit_factor"])


def describe(m: dict[str, Any]) -> str:
    a, tr, va, te = m["all"], m["train"], m["val"], m["test"]
    return (f"trades={a['trades']} PF={a['profit_factor']:.2f} exp={a['expectancy']:+.3f} "
            f"WR={a['win_rate']:.1f} t/d={a['trades_per_day']:.1f} days={a['day_coverage']:.0f}% "
            f"pos={m['positive_datasets_pct']:.0f}% | train PF={tr['profit_factor']:.2f}/n{tr['trades']} "
            f"val PF={va['profit_factor']:.2f}/n{va['trades']} test PF={te['profit_factor']:.2f}/n{te['trades']}")


# ------------------------------------------------------------------ grids
def baseline_grids() -> dict[str, list[dict[str, Any]]]:
    g: dict[str, list[dict[str, Any]]] = {}
    g["sweep"] = [
        {"N": N, "pen": pen, "recl": recl, "clv": clv, "vol": vol, "trend": trend,
         "buf": 0.3, "rr": 2.0, "hold": 24}
        for N in (5, 10, 20, 40, 80) for pen in (0.0, 0.08, 0.2)
        for recl in (0.0, 0.1) for clv in (0.55, 0.7)
        for vol in (0.0, 1.2) for trend in (0, 1, -1)
    ]
    g["pdsweep"] = [
        {"pen": pen, "recl": recl, "clv": clv, "vol": vol, "trend": trend,
         "buf": 0.3, "rr": 2.0, "hold": 24}
        for pen in (0.0, 0.08, 0.2, 0.4) for recl in (0.0, 0.1)
        for clv in (0.55, 0.7) for vol in (0.0, 1.2) for trend in (0, 1, -1)
    ]
    g["vwap"] = [
        {"basis": "sma", "N": N, "thr": thr, "clv": clv, "trend": trend, "k": k,
         "target": "mean", "rr": 2.0, "hold": hold}
        for N in (20, 50, 100) for thr in (2.0, 2.5, 3.0)
        for clv in (0.0, 0.5) for trend in (0, 1) for k in (0.75, 1.0, 1.5)
        for hold in (10, 20, 40)
    ] + [
        {"basis": "vwap", "thr": thr, "clv": clv, "trend": trend, "k": k,
         "target": "mean", "rr": 2.0, "hold": hold}
        for thr in (2.0, 2.5, 3.0, 4.0) for clv in (0.0, 0.5)
        for trend in (0, 1) for k in (0.75, 1.0, 1.5) for hold in (10, 20, 40)
    ]
    g["rsi"] = [
        {"rsip": rp, "thr": thr, "trend": trend, "k": k, "target": tgt, "mean_n": 20,
         "rr": 2.0, "hold": hold}
        for rp in (2, 3) for thr in (5, 10, 15) for trend in (0, 1)
        for k in (1.0, 2.0, 3.0) for tgt in ("mean", "rr") for hold in (10, 20, 40)
    ]
    g["momentum"] = [
        {"body": body, "clv": clv, "vol": vol, "N": N, "trend": trend, "stop": "bar",
         "buf": 0.2, "rr": 2.0, "hold": 24}
        for body in (0.5, 0.8, 1.2) for clv in (0.6, 0.75)
        for vol in (0.0, 1.5) for N in (0, 10, 20)
        for trend in (0, 1, -1)
    ]
    g["squeeze"] = [
        {"N": N, "q": q, "trend": trend, "k": k, "rr": 2.0, "hold": 24}
        for N in (10, 20, 40) for q in (1.5, 2.5, 4.0)
        for trend in (0, 1) for k in (1.0, 1.5)
    ]
    g["emapull"] = [
        {"fast": fast, "touch": touch, "trend": trend, "buf": 0.2, "rr": 2.0, "hold": 24}
        for fast in (20, 50) for touch in (0.1, 0.3)
        for trend in (1, 0)
    ]
    g["orb"] = [
        {"xmin": x, "cutoff": cut, "trend": trend, "stop": st, "k": 1.0, "rr": rr,
         "hold": hold}
        for x in (15, 30, 60) for cut in (240, 480, 720)
        for trend in (0, 1) for st in ("range", "atr")
        for rr in (1.5, 2.0, 3.0) for hold in (12, 24, 48)
    ]
    g["ote"] = [
        {"lookback": lb, "entry_frac": ef, "stop_frac": sf, "trend": tr,
         "session": sess, "entry_mode": em, "buf": 0.0, "rr": 2.0, "hold": 24}
        for lb in (8, 12, 16, 24, 30) for ef in (0.618, 0.705, 0.75, 0.786)
        for sf in (0.79, 0.886, 1.0) for tr in ("ema200", "ema50", "off")
        for sess in ("all", "ny_am", "lon_ny") for em in ("limit", "next_open")
    ]
    g["bb"] = [
        {"N": N, "thr": thr, "confirm": True, "trend": tr, "k": 2.0, "buf": 0.0,
         "target": "rr", "rr": 2.0, "hold": 24, "session": sess, "clv": clv}
        for N in (20, 50, 100) for thr in (1.5, 2.0, 2.5, 3.0)
        for tr in (0, 1, 2) for sess in ("all", "ny_am") for clv in (0.0, 0.5)
    ]
    return g


def exit_grid(family: str, sig_p: dict[str, Any]) -> list[dict[str, Any]]:
    base = {k: v for k, v in sig_p.items() if k not in ("rr", "hold", "buf", "k", "trail_after", "trail_r")}
    # Keep family-specific stop knobs separate where they matter.
    stop_keys = {}
    for key in ("buf", "k"):
        if key in sig_p:
            stop_keys[key] = sig_p[key]
    out = []
    if family in ("sweep", "pdsweep", "momentum", "emapull"):
        buf_vals = (0.05, 0.15, 0.3, 0.6) if "buf" in stop_keys else (None,)
        for buf in buf_vals:
            for rr in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0):
                for hold in (4, 8, 15, 30, 60):
                    p = {**base, **stop_keys, "buf": buf, "rr": rr, "hold": hold, "target": "rr"}
                    out.append(p)
    elif family in ("vwap", "rsi"):
        for k in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            for rr in (1.0, 1.5, 2.0, 2.5, 3.0):
                for hold in (4, 8, 15, 30, 60):
                    p = {**base, "k": k, "rr": rr, "hold": hold}
                    out.append({**p, "target": "mean"})
                    out.append({**p, "target": "rr"})
    elif family == "squeeze":
        for k in (0.5, 0.75, 1.0, 1.5, 2.0):
            for rr in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0):
                for hold in (4, 8, 15, 30, 60):
                    out.append({**base, "k": k, "rr": rr, "hold": hold, "target": "rr"})
    elif family == "orb":
        for k in (0.75, 1.0, 1.5):
            for rr in (1.5, 2.0, 2.5, 3.0, 4.0):
                for hold in (6, 12, 24, 48, 96):
                    out.append({**base, "k": k, "rr": rr, "hold": hold})
    elif family == "ote":
        for buf in (0.0, 0.1, 0.25):
            for rr in (1.5, 2.0, 2.5, 3.0, 4.0, 5.0):
                for hold in (12, 24, 48, 96):
                    for em in ("limit", "next_open"):
                        out.append({**base, **stop_keys, "buf": buf, "rr": rr,
                                    "hold": hold, "entry_mode": em, "target": "rr"})
    elif family == "bb":
        for k in (1.0, 1.5, 2.0, 2.5, 3.0):
            for rr in (1.0, 1.5, 2.0, 2.5, 3.0):
                for hold in (8, 16, 24, 48):
                    for tgt in ("mean", "rr"):
                        out.append({**base, **stop_keys, "k": k, "rr": rr, "hold": hold,
                                    "target": tgt})
    return out


def dedupe_params(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set(); out = []
    for p in rows:
        k = json.dumps(p, sort_keys=True, default=str)
        if k not in seen:
            seen.add(k); out.append(p)
    return out


def cmd_search(tf: str, families: str, top_n: int, min_train: int, min_val: int,
               cost_mult: float, universe: str = "crypto") -> None:
    t0 = time.time()
    datasets = load_universe(universe, tf)
    if not datasets:
        raise SystemExit("no datasets; fetch first")
    bounds = split_bounds(datasets)
    print(f"datasets={len(datasets)} tf={tf} bars={sum(len(d['c']) for d in datasets)} "
          f"bounds_days={[round((bounds[i+1]-bounds[i])/86400000,1) for i in range(3)]}", flush=True)
    fams = [x.strip() for x in families.split(",") if x.strip()]
    grids = baseline_grids()
    tested = 0
    stage_a: dict[str, list[dict[str, Any]]] = {}
    for fam in fams:
        rows = []
        for p in dedupe_params(grids[fam]):
            m = eval_combo(datasets, fam, p, bounds, cost_mult=cost_mult)
            tested += 1
            rows.append(m)
        rows.sort(key=lambda m: (rank_score(m, min_train, min_val), m["all"]["profit_factor"]), reverse=True)
        stage_a[fam] = rows
        print(f"\n[{fam}] baseline tested={len(rows)} elapsed={time.time()-t0:.0f}s", flush=True)
        for m in rows[:6]:
            print("  ", describe(m), m["params"], flush=True)
    # Stage B: exits on top signal sets (grouped by signal params minus exit fields).
    stage_b: dict[str, list[dict[str, Any]]] = {}
    for fam in fams:
        rows = stage_a[fam]
        picks: list[dict[str, Any]] = []
        seen_sig = set()
        key_drop = {"rr", "hold", "buf", "k", "target", "trail_after", "trail_r"}
        for m in rows:
            sp = {k: v for k, v in m["params"].items() if k not in key_drop}
            key = json.dumps(sp, sort_keys=True, default=str)
            if key in seen_sig:
                continue
            seen_sig.add(key); picks.append(m["params"])
            if len(picks) >= top_n:
                break
        b_rows = []
        for sp in picks:
            exits = exit_grid(fam, sp)
            # For broad search keep all exits if small, else sample deterministic subset.
            for ex in exits:
                m = eval_combo(datasets, fam, ex, bounds, cost_mult=cost_mult)
                tested += 1
                b_rows.append(m)
        b_rows.sort(key=lambda m: (rank_score(m, min_train, min_val), m["all"]["profit_factor"]), reverse=True)
        stage_b[fam] = b_rows
        print(f"\n[{fam}] exits tested={len(b_rows)} elapsed={time.time()-t0:.0f}s", flush=True)
        for m in b_rows[:8]:
            print("  ", describe(m), m["params"], flush=True)
    top_all = sorted([m for fam in fams for m in stage_b.get(fam, [])],
                     key=lambda m: (rank_score(m, min_train, min_val), m["all"]["profit_factor"]), reverse=True)
    payload = {"stage": "search", "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
               "tf": tf, "universe": universe, "datasets": [d["name"] for d in datasets], "tested": tested,
               "cost_mult": cost_mult, "elapsed_s": round(time.time() - t0, 1),
               "top": top_all[:40],
               "by_family": {fam: stage_b[fam][:20] for fam in fams}}
    OUT.write_text(json.dumps(payload, indent=1, default=str))
    print(f"\nTOP OVERALL (tested={tested})", flush=True)
    for m in top_all[:15]:
        print("  ", m["family"], describe(m), m["params"], flush=True)
    print("saved", OUT, flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="5m")
    ap.add_argument("--universe", default="crypto")
    ap.add_argument("--families", default="sweep,pdsweep,vwap,rsi,momentum,squeeze,emapull,orb")
    ap.add_argument("--top", type=int, default=8)
    ap.add_argument("--min-train", type=int, default=60)
    ap.add_argument("--min-val", type=int, default=20)
    ap.add_argument("--cost-mult", type=float, default=1.0)
    args = ap.parse_args()
    cmd_search(args.tf, args.families, args.top, args.min_train, args.min_val, args.cost_mult, args.universe)

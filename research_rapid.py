#!/usr/bin/env python3
"""Rapid low-timeframe strategy research (1s .. 15m bars, real data, net fees).

Question: are there close-only rapid setups that reach profit factor >= 2.5 over
500+ trades with several trades a day, after realistic fees?

Data (fetched on demand into /tmp/rapid_cache, never committed):
  * Binance spot 1m for 10 crypto pairs, 45 days -> resampled 3m/5m/15m.
  * Binance spot 1s for BTC/ETH/SOL/DOGE, 3 days -> 1s/5s/15s.
  * Yahoo Finance 5m and 15m for ES/NQ/GC/CL/EURUSD/GBPUSD (60 days) and
    1m for ES/NQ/GC/CL (7 days).

Costs follow tlbot's own models (bot.costs / research.py):
  * crypto 0.12% round trip taker, 0.042% maker variant (limit entries)
  * futures ES 0.34, NQ 0.48, GC 0.145, CL 0.02 index points round trip
  * FX 0.012% round trip

Every combo is simulated with next-bar open entries, stop checked before target,
fixed R targets and a max hold. Each dataset is split 70/30 by time (train/test).

Stages:
  python research_rapid.py fetch
  python research_rapid.py sweep        # screen -> full validation -> results json
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
CACHE = Path(os.getenv("RAPID_CACHE", "/tmp/rapid_cache"))
CACHE.mkdir(parents=True, exist_ok=True)
OUT = ROOT / "data" / "rapid_research_results.json"

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")}
BINANCE = "https://data-api.binance.vision/api/v3/klines"
CRYPTO = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
          "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
FUTURES = ["ES=F", "NQ=F", "GC=F", "CL=F", "EURUSD=X", "GBPUSD=X"]
FUT_COST = {"ES": 0.34, "NQ": 0.48, "GC": 0.145, "CL": 0.02}
COST_CRYPTO = 0.0012
COST_CRYPTO_MAKER = 0.00042
COST_FX = 0.00012
COST_FX_MAKER = 0.000048


# ------------------------------------------------------------------ fetch
def _get_json(session: requests.Session, url: str, params: dict, tries: int = 5) -> Any:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            r = session.get(url, params=params, timeout=25)
            if r.status_code == 429:
                time.sleep(3 + attempt * 3)
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.5 + attempt * 2)
    raise RuntimeError(f"GET failed {url}: {last}")


def _save(name: str, rows: list[list[float]]) -> int:
    with gzip.open(CACHE / f"{name}.json.gz", "wt", compresslevel=6) as fh:
        json.dump(rows, fh, separators=(",", ":"))
    return len(rows)


def fetch_binance(symbol: str, interval: str, days: int) -> tuple[str, int]:
    name = f"{symbol}_{interval}"
    if (CACHE / f"{name}.json.gz").exists():
        return name, -1
    session = requests.Session()
    session.headers.update(UA)
    end = int(time.time() * 1000)
    cur = end - days * 86400 * 1000
    rows: dict[int, list[float]] = {}
    while cur < end:
        data = _get_json(session, BINANCE, {"symbol": symbol, "interval": interval,
                                            "startTime": cur, "limit": 1000})
        if not data:
            break
        for k in data:
            rows[int(k[0])] = [int(k[0]), float(k[1]), float(k[2]), float(k[3]),
                               float(k[4]), float(k[5])]
        nxt = int(data[-1][0]) + 1
        if nxt <= cur:
            break
        cur = nxt
        if len(data) < 1000 and cur > end - 120000:
            break
    out = [rows[k] for k in sorted(rows)]
    return name, _save(name, out)


def fetch_yahoo(ticker: str, interval: str, rng: str) -> tuple[str, int]:
    name = f"{ticker.replace('=', '_')}_{interval}"
    if (CACHE / f"{name}.json.gz").exists():
        return name, -1
    session = requests.Session()
    session.headers.update(UA)
    data = _get_json(session, f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     {"range": rng, "interval": interval})
    res = data["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    vols = q.get("volume") or [0] * len(ts)
    rows = []
    for t, o, h, l, c, v in zip(ts, q["open"], q["high"], q["low"], q["close"], vols):
        if None in (o, h, l, c):
            continue
        rows.append([int(t) * 1000, float(o), float(h), float(l), float(c), float(v or 0)])
    return name, _save(name, rows)


def cmd_fetch(seconds: bool = True) -> None:
    jobs = []
    for sym in CRYPTO:
        jobs.append(("b", sym, "1m", 45))
    for tk in FUTURES:
        jobs.append(("y", tk, "5m", "60d"))
    for tk in FUTURES[:4]:
        jobs.append(("y", tk, "15m", "60d"))
        jobs.append(("y", tk, "1m", "7d"))
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {}
        for j in jobs:
            if j[0] == "b":
                futs[ex.submit(fetch_binance, j[1], j[2], j[3])] = j
            else:
                futs[ex.submit(fetch_yahoo, j[1], j[2], j[3])] = j
        for fut in as_completed(futs):
            j = futs[fut]
            try:
                name, n = fut.result()
                print("fetch", name, n, flush=True)
            except Exception as exc:  # noqa: BLE001
                print("FAIL", j, type(exc).__name__, str(exc)[:160], flush=True)
    if seconds:
        for sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"]:
            try:
                name, n = fetch_binance(sym, "1s", 3)
                print("fetch", name, n, flush=True)
            except Exception as exc:  # noqa: BLE001
                print("FAIL 1s", sym, type(exc).__name__, str(exc)[:160], flush=True)


# ------------------------------------------------------------------ datasets
def _load_gz(name: str) -> list[list[float]] | None:
    p = CACHE / f"{name}.json.gz"
    if not p.exists():
        return None
    with gzip.open(p, "rt") as fh:
        return json.load(fh)


def resample(rows: list[list[float]], tf: str) -> list[list[float]]:
    sec = {"1s": 1, "5s": 5, "15s": 15, "1m": 60, "3m": 180, "5m": 300,
           "15m": 900, "1h": 3600}[tf] * 1000
    out: list[list[float]] = []
    cur_key = None
    agg = None
    for t, o, h, l, c, v in rows:
        k = int(t) // sec
        if k != cur_key:
            if agg is not None:
                out.append(agg)
            cur_key = k
            agg = [int(k * sec), float(o), float(h), float(l), float(c), float(v)]
        else:
            assert agg is not None
            agg[2] = max(agg[2], float(h))
            agg[3] = min(agg[3], float(l))
            agg[4] = float(c)
            agg[5] += float(v)
    if agg is not None:
        out.append(agg)
    return out


def _dataset(name: str, symbol: str, tf: str, asset: str, rows: list[list[float]]) -> dict[str, Any]:
    a = np.asarray(rows, dtype=np.float64)
    t = a[:, 0].astype(np.int64)
    o, h, l, c, v = a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5]
    if asset == "crypto":
        cost_frac = COST_CRYPTO_MAKER if tf in ("1s", "5s", "15s") else COST_CRYPTO
        maker_frac = COST_CRYPTO
    elif asset == "fx":
        cost_frac = COST_FX
        maker_frac = COST_FX_MAKER
    else:
        cost_frac = 0.0
        maker_frac = 0.0
    root = symbol.replace("_F", "").replace("_X", "")
    cost_abs = FUT_COST.get(root[:2], 0.0) if asset == "futures" else 0.0
    return {"name": name, "symbol": symbol, "tf": tf, "asset": asset,
            "t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "n": len(c),
            "cost_frac": cost_frac, "cost_abs": cost_abs, "maker_frac": maker_frac,
            "start": int(t[0]), "end": int(t[-1])}


def build_datasets(include_seconds: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sym in CRYPTO:
        rows = _load_gz(f"{sym}_1m")
        if not rows or len(rows) < 1000:
            continue
        for tf in ("1m", "3m", "5m", "15m"):
            rr = rows if tf == "1m" else resample(rows, tf)
            if len(rr) >= 500:
                out.append(_dataset(f"{sym}_{tf}", sym, tf, "crypto", rr))
    for tk in FUTURES:
        stem = tk.replace("=", "_")
        asset = "fx" if tk.endswith("=X") else "futures"
        for tf, rng in (("5m", "60d"), ("15m", "60d"), ("1m", "7d")):
            if tf == "1m" and tk not in FUTURES[:4]:
                continue
            rows = _load_gz(f"{stem}_{tf}")
            if rows and len(rows) >= 300:
                out.append(_dataset(f"{stem}_{tf}", tk, tf, asset, rows))
    if include_seconds:
        for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"):
            rows = _load_gz(f"{sym}_1s")
            if not rows:
                continue
            for tf in ("5s", "15s"):
                rr = resample(rows, tf)
                if len(rr) >= 500:
                    out.append(_dataset(f"{sym}_{tf}", sym, tf, "crypto", rr))
            out.append(_dataset(f"{sym}_1s", sym, "1s", "crypto", rows))
    return out


# ------------------------------------------------------------------ features
def ema(c: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(c).ewm(span=p, adjust=False).mean().to_numpy()


def rsi(c: np.ndarray, p: int) -> np.ndarray:
    d = np.diff(c, prepend=c[0])
    up = pd.Series(np.where(d > 0, d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    dn = pd.Series(np.where(d < 0, -d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    return 100.0 - 100.0 / (1.0 + up / np.maximum(dn, 1e-12))


def atr_close(c: np.ndarray, p: int = 14) -> np.ndarray:
    tr = np.abs(np.diff(c, prepend=c[0]))
    return pd.Series(tr).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()


def _prior_roll(c: np.ndarray, n: int, fn: str) -> np.ndarray:
    s = pd.Series(c).rolling(n, min_periods=max(2, n // 2))
    v = s.max() if fn == "max" else s.min()
    return v.shift(1).to_numpy()


def _roll(c: np.ndarray, n: int, fn: str) -> np.ndarray:
    s = pd.Series(c).rolling(n, min_periods=max(2, n // 2))
    if fn == "mean":
        return s.mean().to_numpy()
    if fn == "std":
        return s.std().to_numpy()
    if fn == "min":
        return s.min().to_numpy()
    return s.max().to_numpy()


def precompute(d: dict[str, Any]) -> dict[str, Any]:
    c = d["c"]
    I: dict[str, Any] = {"ema": {}, "rsi": {}, "atr": atr_close(c, 14),
                         "hi": {}, "lo": {}, "mean": {}, "std": {}, "min_prev": {}}
    for p in (5, 8, 9, 13, 20, 21, 34, 50, 100, 200):
        I["ema"][p] = ema(c, p)
    for p in (2, 3, 5, 14):
        I["rsi"][p] = rsi(c, p)
    for n in (5, 10, 15, 20, 30, 55, 60):
        I["hi"][n] = _prior_roll(c, n, "max")
        I["lo"][n] = _prior_roll(c, n, "min")
    for n in (20, 50, 100):
        I["mean"][n] = _roll(c, n, "mean")
        I["std"][n] = _roll(c, n, "std")
    for n in (3, 5):
        I["min_prev"][n] = pd.Series(c).rolling(n, min_periods=2).min().shift(1).to_numpy()
    return I


# ------------------------------------------------------------------ families
# Each family returns (side, stop, target_abs, max_hold). side is +1/-1/0 per
# bar close; stop is a price at the signal bar; target_abs is None -> RR target.
def fam_donchian(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    side = np.zeros(len(c), dtype=np.int8)
    up = c > I["hi"][p["n"]]
    dn = c < I["lo"][p["n"]]
    if p["trend"]:
        up &= c > I["ema"][p["trend"]]
        dn &= c < I["ema"][p["trend"]]
    side[up] = 1
    side[dn & ~up] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_vwap_fade(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    mean, std = I["mean"][p["n"]], np.maximum(I["std"][p["n"]], 1e-12)
    z = (c - mean) / std
    prev = np.roll(c, 1); prev[0] = c[0]
    long_ok = z < -p["z"]; short_ok = z > p["z"]
    if p["confirm"]:
        long_ok &= c > prev
        short_ok &= c < prev
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    target = mean.copy() if p["target"] == "mean" else None
    if target is not None:
        bad = (side != 0) & (side * (target - c) <= 0)
        target[bad] = np.nan
    return side, stop, target, p["hold"]


def fam_rsi_pullback(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    r = I["rsi"][p["rsip"]]
    prev = np.roll(c, 1); prev[0] = c[0]
    long_ok = r < p["thr"]; short_ok = r > 100 - p["thr"]
    if p["confirm"]:
        long_ok &= c > prev
        short_ok &= c < prev
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_sweep_reclaim(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    prev = np.roll(c, 1); prev[0] = c[0]
    lo, hi = I["lo"][p["n"]], I["hi"][p["n"]]
    long_ok = (prev <= lo) & (c > lo)
    short_ok = (prev >= hi) & (c < hi)
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    # structural stop at swept level is approximated by ATR (close-only live rule)
    return side, stop, None, p["hold"]


def fam_ema_pullback(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    prev = np.roll(c, 1); prev[0] = c[0]
    ef, es = I["ema"][p["fast"]], I["ema"][p["slow"]]
    mp = I["min_prev"][p["touch"]]
    trend_up = ef > es
    trend_dn = ef < es
    if p["trend"]:
        trend_up &= es > I["ema"][p["trend"]]
        trend_dn &= es < I["ema"][p["trend"]]
    long_ok = trend_up & (mp <= ef) & (c > ef) & (c > prev)
    short_ok = trend_dn & ~long_ok
    # short touch uses rolling max; approximate with symmetric condition on closes
    spot = np.zeros(len(c), dtype=np.int8)
    spot[long_ok] = 1
    maxt = _prior_roll(c, p["touch"], "max")
    short_ok = trend_dn & (maxt >= ef) & (c < ef) & (c < prev)
    spot[short_ok & ~long_ok] = -1
    stop = c - spot * p["k"] * atr
    return spot, stop, None, p["hold"]


def fam_macd(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    line = pd.Series(c).ewm(span=p["fast"], adjust=False).mean() - pd.Series(c).ewm(span=p["slow"], adjust=False).mean()
    sig = line.ewm(span=p["sig"], adjust=False).mean()
    hist = (line - sig).to_numpy()
    ph = np.roll(hist, 1); ph[0] = 0.0
    long_ok = (hist > 0) & (ph <= 0)
    short_ok = (hist < 0) & (ph >= 0)
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_bb_squeeze(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    c = d["c"]
    atr = I["atr"]
    mid = I["mean"][p["bbp"]]
    std = I["std"][p["bbp"]]
    up, dn = mid + p["bbs"] * std, mid - p["bbs"] * std
    bw = (up - dn) / np.maximum(mid, 1e-12)
    bw_mean = pd.Series(bw).rolling(100, min_periods=30).mean().to_numpy()
    squeeze = np.roll(bw < p["sq"] * bw_mean, 1)
    squeeze[0] = False
    long_ok = squeeze & (c > up)
    short_ok = squeeze & (c < dn)
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_rsi_trend(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    """Momentum RSI: buy strength in uptrend (RSI crosses above level), sell weakness in downtrend."""
    c = d["c"]
    atr = I["atr"]
    r = I["rsi"][p["rsip"]]
    pr = np.roll(r, 1)
    long_ok = (pr < p["thr"]) & (r >= p["thr"]) & (c > I["ema"][p["trend"]])
    short_ok = (pr > 100 - p["thr"]) & (r <= 100 - p["thr"]) & (c < I["ema"][p["trend"]])
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_orb(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    """NY opening range breakout (futures/FX only, needs timestamps)."""
    c, o, h, l, t = d["c"], d["o"], d["h"], d["l"], d["t"]
    atr = I["atr"]
    n = len(c)
    side = np.zeros(n, dtype=np.int8)
    stop = np.full(n, np.nan)
    tgt = np.full(n, np.nan)
    if d["asset"] not in ("futures", "fx"):
        return side, stop, None, p["hold"]
    et = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    mins = (et.hour * 60 + et.minute).to_numpy()
    days = np.asarray(et.date)
    mins = pd.Series(mins)
    x = int(p["xmin"])
    start, end = 570, 570 + x
    cur_day = None
    r_hi = r_lo = None
    done = False
    skip_mon = bool(p.get("skip_mon", False))
    for i in range(n):
        m = int(mins.iloc[i])
        if m < 570 or m >= 960:
            continue
        day = days[i]
        if day != cur_day:
            cur_day = day
            r_hi = r_lo = None
            done = False
        if start <= m < end:
            r_hi = h[i] if r_hi is None else max(r_hi, h[i])
            r_lo = l[i] if r_lo is None else min(r_lo, l[i])
            continue
        if r_hi is None or r_lo is None or done or m >= p["cutoff"]:
            continue
        if skip_mon and pd.Timestamp(day).weekday() == 0:
            continue
        up = c[i] > r_hi
        dn = c[i] < r_lo
        if p["trend"]:
            up &= c[i] > I["ema"][p["trend"]][i]
            dn &= c[i] < I["ema"][p["trend"]][i]
        if up or dn:
            s = 1 if up else -1
            side[i] = s
            if p["stop"] == "range":
                stop[i] = r_lo if s > 0 else r_hi
            else:
                stop[i] = c[i] - s * p["k"] * atr[i]
            done = True
    return side, stop, None, p["hold"]


def fam_rsi_scalp(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    """High-win-rate RSI fade: wide stop, small fixed-R target."""
    c = d["c"]
    atr = I["atr"]
    r = I["rsi"][p["rsip"]]
    prev = np.roll(c, 1); prev[0] = c[0]
    long_ok = (r < p["thr"]) & (c > prev)
    short_ok = (r > 100 - p["thr"]) & (c < prev)
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


def fam_zscalp(I: dict[str, Any], d: dict[str, Any], p: dict[str, Any]):
    """High-win-rate z-score fade: wide stop, small fixed-R target."""
    c = d["c"]
    atr = I["atr"]
    mean, std = I["mean"][p["n"]], np.maximum(I["std"][p["n"]], 1e-12)
    z = (c - mean) / std
    prev = np.roll(c, 1); prev[0] = c[0]
    long_ok = (z < -p["z"]) & (c > prev)
    short_ok = (z > p["z"]) & (c < prev)
    if p["trend"]:
        long_ok &= c > I["ema"][p["trend"]]
        short_ok &= c < I["ema"][p["trend"]]
    side = np.zeros(len(c), dtype=np.int8)
    side[long_ok] = 1
    side[short_ok & ~long_ok] = -1
    stop = c - side * p["k"] * atr
    return side, stop, None, p["hold"]


FAMILIES: dict[str, dict[str, Any]] = {
    "donchian_momo": {"fn": fam_donchian, "grid": lambda: [
        {"n": n, "trend": tr, "k": k, "rr": rr, "hold": h}
        for n in (10, 20, 30, 55) for tr in (0, 50, 200) for k in (1.0, 1.5, 2.0)
        for rr in (1.0, 1.5, 2.0, 3.0) for h in (10, 20, 40)]},
    "vwap_fade": {"fn": fam_vwap_fade, "grid": lambda: [
        {"n": n, "z": z, "trend": tr, "k": k, "target": tgt, "rr": rr, "confirm": True, "hold": h}
        for n in (20, 50, 100) for z in (1.5, 2.0, 2.5, 3.0) for tr in (0, 200)
        for k in (1.0, 1.5, 2.0) for tgt in ("mean", "rr") for rr in ((0.5, 1.0, 2.0) if tgt == "rr" else (2.0,))
        for h in (10, 20)]},
    "rsi_scalp": {"fn": fam_rsi_scalp, "grid": lambda: [
        {"rsip": rp, "thr": th, "trend": tr, "k": k, "rr": rr, "hold": h}
        for rp in (2, 3) for th in (5, 10, 15) for tr in (0, 50, 200)
        for k in (2.0, 2.5, 3.0) for rr in (0.3, 0.5, 0.75, 1.0) for h in (10, 20)]},
    "zscalp": {"fn": fam_zscalp, "grid": lambda: [
        {"n": n, "z": z, "trend": tr, "k": k, "rr": rr, "hold": h}
        for n in (20, 50) for z in (2.0, 2.5, 3.0) for tr in (0, 200)
        for k in (2.0, 2.5, 3.0) for rr in (0.3, 0.5, 0.75) for h in (10, 20)]},
    "rsi_pullback": {"fn": fam_rsi_pullback, "grid": lambda: [
        {"rsip": rp, "thr": th, "trend": tr, "k": k, "rr": rr, "confirm": True, "hold": h}
        for rp in (2, 3, 5) for th in (5, 10, 15, 20) for tr in (0, 100, 200)
        for k in (1.0, 1.5, 2.0) for rr in (1.0, 1.5, 2.0) for h in (10, 20)]},
    "sweep_reclaim": {"fn": fam_sweep_reclaim, "grid": lambda: [
        {"n": n, "trend": tr, "k": k, "rr": rr, "hold": h}
        for n in (5, 10, 20, 30) for tr in (0, 50, 200) for k in (1.0, 1.5)
        for rr in (1.0, 1.5, 2.0, 3.0) for h in (10, 20, 40)]},
    "ema_pullback": {"fn": fam_ema_pullback, "grid": lambda: [
        {"fast": f, "slow": s, "trend": tr, "k": k, "rr": rr, "touch": tc, "hold": h}
        for f, s in ((5, 13), (8, 21), (9, 21)) for tr in (0, 50, 200)
        for k in (1.0, 1.5) for rr in (1.0, 1.5, 2.0) for tc in (3, 5) for h in (10, 20)]},
    "macd_momo": {"fn": fam_macd, "grid": lambda: [
        {"fast": f, "slow": s, "sig": sg, "trend": tr, "k": k, "rr": rr, "hold": h}
        for f, s, sg in ((5, 13, 5), (8, 21, 5), (12, 26, 9)) for tr in (0, 100, 200)
        for k in (1.0, 1.5) for rr in (1.0, 1.5, 2.0) for h in (10, 20, 40)]},
    "bb_squeeze": {"fn": fam_bb_squeeze, "grid": lambda: [
        {"bbp": bp, "bbs": bs, "sq": sq, "trend": tr, "k": k, "rr": rr, "hold": h}
        for bp in (20, 50) for bs in (2.0, 2.5) for sq in (0.6, 0.8) for tr in (0, 100, 200)
        for k in (1.0, 1.5) for rr in (1.0, 1.5, 2.0) for h in (10, 20)]},
    "rsi_trend": {"fn": fam_rsi_trend, "grid": lambda: [
        {"rsip": rp, "thr": th, "trend": tr, "k": k, "rr": rr, "hold": h}
        for rp in (2, 3, 5) for th in (50, 60, 70) for tr in (50, 100, 200)
        for k in (1.0, 1.5) for rr in (1.0, 1.5, 2.0) for h in (10, 20, 40)]},
    "orb": {"fn": fam_orb, "grid": lambda: [
        {"xmin": x, "cutoff": cut, "trend": tr, "stop": st, "k": k, "rr": rr,
         "hold": 999, "hold_min": hm, "skip_mon": sm}
        for x in (5, 15, 30, 60) for cut in (600, 660, 720, 780) for tr in (0, 200)
        for st in ("range", "atr") for k in (1.0, 1.5) for rr in (2.0, 3.0, 5.0)
        for hm in (240, 390) for sm in (False, True)]},
}


# ------------------------------------------------------------------ simulation
def _cost_price(d: dict[str, Any], price: float, tf: str) -> float:
    if d["cost_abs"] > 0:
        return d["cost_abs"]
    frac = d["cost_frac"]
    if d["asset"] == "crypto" and tf in ("1s", "5s", "15s"):
        frac = d["cost_frac"]  # already the maker variant for seconds
    if frac <= 0:
        return 0.0
    return frac * price


def simulate(d: dict[str, Any], side: np.ndarray, stop_arr: np.ndarray,
             target_arr: np.ndarray | None, max_hold: int, rr: float) -> list[dict[str, Any]]:
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = len(c)
    cost_frac = d["cost_frac"]
    trades: list[dict[str, Any]] = []
    sig_idx = np.flatnonzero(side != 0)
    busy_until = -1
    for i in sig_idx:
        i = int(i)
        if i < busy_until or i + 1 >= n:
            continue
        st = float(stop_arr[i])
        if not math.isfinite(st):
            continue
        s = int(side[i])
        entry_i = i + 1
        entry = float(o[entry_i])
        risk = (entry - st) if s > 0 else (st - entry)
        if not (risk > 0 and risk < entry * 0.05):
            continue
        tgt = None
        if target_arr is not None:
            tg = float(target_arr[i])
            if math.isfinite(tg) and s * (tg - entry) > 0:
                tgt = tg
        if tgt is None:
            tgt = entry + s * rr * risk
        cost = d["cost_abs"] if d["cost_abs"] > 0 else cost_frac * entry
        last = min(n - 1, entry_i + max_hold)
        exit_i = -1
        exit_px = 0.0
        reason = ""
        for j in range(entry_i, last + 1):
            if s > 0:
                if l[j] <= st:
                    exit_i, exit_px, reason = j, (float(o[j]) if o[j] < st else st), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, (float(o[j]) if o[j] > tgt else tgt), "target"
                    break
            else:
                if h[j] >= st:
                    exit_i, exit_px, reason = j, (float(o[j]) if o[j] > st else st), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, (float(o[j]) if o[j] < tgt else tgt), "target"
                    break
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
        busy_until = exit_i
    return trades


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


def eval_combo(fam: str, params: dict[str, Any], datasets: list[dict[str, Any]],
               feats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    fn = FAMILIES[fam]["fn"]
    all_tr: list[dict[str, Any]] = []
    train_tr: list[dict[str, Any]] = []
    test_tr: list[dict[str, Any]] = []
    pos_ds = 0
    ds_n = 0
    usable_days = 0.0
    for d in datasets:
        if fam == "orb" and d["asset"] not in ("futures", "fx"):
            continue
        I = feats[d["name"]]
        side, stop, tgt, hold = fn(I, d, params)
        if "hold_min" in params:
            tf_sec = {"1s": 1, "5s": 5, "15s": 15, "1m": 60, "3m": 180, "5m": 300,
                      "15m": 900, "1h": 3600}[d["tf"]]
            hold = max(1, int(float(params["hold_min"]) * 60 / tf_sec))
        tr = simulate(d, side, stop, tgt, int(hold), float(params.get("rr", 2.0)))
        usable_days += (d["end"] - d["start"]) / 86400000.0
        if not tr:
            continue
        ds_n += 1
        all_tr.extend(tr)
        if sum(x["r"] for x in tr) > 0:
            pos_ds += 1
        split_t = d["start"] + 0.7 * (d["end"] - d["start"])
        for x in tr:
            (train_tr if x["entry_t"] <= split_t else test_tr).append(x)
    if not all_tr:
        return {"all": {"trades": 0}, "train": {"trades": 0}, "test": {"trades": 0}}
    res = {"all": metrics(all_tr, usable_days), "train": metrics(train_tr),
           "test": metrics(test_tr), "positive_datasets_pct": round(100.0 * pos_ds / max(1, ds_n), 1),
           "datasets": ds_n, "params": params}
    return res


def _screen_key(m: dict[str, Any]) -> tuple[float, float]:
    a, tr, te = m["all"], m["train"], m["test"]
    if a["trades"] < 60:
        return (-1.0, -1.0)
    a_pf = a["profit_factor"]
    if te["trades"] >= 20:
        robust = min(a_pf, tr["profit_factor"] if tr["trades"] >= 20 else a_pf, te["profit_factor"])
    else:
        robust = min(a_pf, tr["profit_factor"] * 0.6)
    return (round(robust, 3), round(a_pf, 3))


def _qualified(m: dict[str, Any]) -> bool:
    a, tr, te = m["all"], m["train"], m["test"]
    return (a["trades"] >= 500 and a["profit_factor"] >= 2.5
            and tr["trades"] >= 150 and tr["profit_factor"] >= 2.0
            and te["trades"] >= 100 and te["profit_factor"] >= 2.0)


def cmd_sweep(include_seconds: bool = True, only: str = "") -> None:
    t0 = time.time()
    datasets = build_datasets(include_seconds=include_seconds)
    if not datasets:
        raise SystemExit("no datasets; run fetch first")
    print(f"{len(datasets)} datasets", flush=True)
    feats = {d["name"]: precompute(d) for d in datasets}
    sec = [d for d in datasets if d["tf"] in ("5s", "15s", "1s")]
    only_set = {x.strip() for x in only.split(",") if x.strip()}
    if OUT.exists() and only_set:
        try:
            results: dict[str, Any] = json.loads(OUT.read_text())
            results.setdefault("scopes", {})
            results["generated_at"] = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
            results["datasets"] = [d["name"] for d in datasets]
        except Exception:  # noqa: BLE001
            results = {}
    else:
        results = {}
    results.setdefault("generated_at", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()))
    results["datasets"] = [d["name"] for d in datasets]
    results.setdefault("scopes", {})
    scopes: list[tuple[str, list[dict[str, Any]], set[str]]] = [
        ("futures", [d for d in datasets if d["asset"] == "futures"],
         {"ES_F_5m", "NQ_F_5m", "ES_F_1m", "NQ_F_1m"}),
        ("fx", [d for d in datasets if d["asset"] == "fx"], {"EURUSD_X_5m", "GBPUSD_X_5m"}),
        ("crypto", [d for d in datasets if d["asset"] == "crypto" and d not in sec],
         {"BTCUSDT_5m", "ETHUSDT_5m", "SOLUSDT_1m", "BTCUSDT_1m"}),
    ]
    if sec:
        scopes.append(("seconds", sec, {"BTCUSDT_5s", "ETHUSDT_5s", "SOLUSDT_5s"}))
    for scope_name, scope_ds, screen_names in scopes:
        if only_set and scope_name not in only_set:
            continue
        sc_ds = [d for d in scope_ds if d["name"] in screen_names]
        if not sc_ds or not scope_ds:
            continue
        out: dict[str, Any] = {}
        results["scopes"][scope_name] = out
        for fam in FAMILIES:
            if scope_name != "futures" and fam == "orb":
                continue
            grid = FAMILIES[fam]["grid"]()
            ranked = []
            for params in grid:
                m = eval_combo(fam, params, sc_ds, feats)
                if m["all"].get("trades", 0) < 50:
                    continue
                ranked.append((_screen_key(m), params))
            ranked.sort(key=lambda x: x[0], reverse=True)
            top_params = [p for _k, p in ranked[:20]]
            if not top_params:
                top_params = grid[:10]
            validated = []
            for params in top_params:
                m = eval_combo(fam, params, scope_ds, feats)
                if m["all"].get("trades", 0) >= 30:
                    validated.append(m)
            validated.sort(key=lambda m: (_screen_key(m), m["all"]["profit_factor"]), reverse=True)
            best5 = validated[:10]
            out[fam] = {"tested": len(grid), "top": best5,
                        "qualified": [m for m in best5 if _qualified(m)]}
            best = best5[0] if best5 else None
            if best:
                per_tf: dict[str, Any] = {}
                for tf_name in sorted({d["tf"] for d in scope_ds}):
                    sub_ds = [d for d in scope_ds if d["tf"] == tf_name]
                    if sub_ds:
                        per_tf[tf_name] = eval_combo(fam, best["params"], sub_ds, feats)
                best["per_timeframe"] = per_tf
                a, tr, te = best["all"], best["train"], best["test"]
                print(f"[{scope_name}] {fam:15s} tested={len(grid):4d} best trades={a['trades']:5d} "
                      f"PF={a['profit_factor']:.2f} exp={a['expectancy']:+.3f} WR={a['win_rate']:.1f} "
                      f"t/d={a['trades_per_day']:.1f} | train PF={tr['profit_factor']:.2f} n={tr['trades']} "
                      f"| test PF={te['profit_factor']:.2f} n={te['trades']} exp={te['expectancy']:+.3f} "
                      f"| params={best['params']}", flush=True)
            else:
                print(f"[{scope_name}] {fam:15s} no results", flush=True)
    results["qualified"] = []
    for scope_name, scopes_out in results["scopes"].items():
        for fam, block in scopes_out.items():
            for m in block.get("qualified", []):
                results["qualified"].append({"scope": scope_name, "family": fam, **m})
    results["elapsed_s"] = round(time.time() - t0, 1)
    OUT.write_text(json.dumps(results, indent=1))
    print(f"\nqualified (>=500 trades, all/train/test PF>=2.5/2/2): {len(results['qualified'])}")
    for q in results["qualified"]:
        a, tr, te = q["all"], q["train"], q["test"]
        print(f"  {q['scope']} {q['family']} PF={a['profit_factor']} trades={a['trades']} "
              f"train={tr['profit_factor']} test={te['profit_factor']} t/d={a['trades_per_day']} params={q['params']}")
    print(f"saved {OUT} in {results['elapsed_s']}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["fetch", "sweep"])
    ap.add_argument("--no-seconds", action="store_true")
    ap.add_argument("--only", default="", help="comma list of scopes: futures,fx,crypto,seconds")
    args = ap.parse_args()
    if args.stage == "fetch":
        cmd_fetch(seconds=not args.no_seconds)
    else:
        cmd_sweep(include_seconds=not args.no_seconds, only=args.only)


if __name__ == "__main__":
    main()

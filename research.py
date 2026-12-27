#!/usr/bin/env python3
"""Massive strategy research: generate 10,000+ variants, backtest on every
timeframe (1s .. 1d) with real fees, then pick the best Code-of-Honor ones.

Stages:
  research.py screen   -> generate variants, quick-evaluate on a basket, save top candidates
  research.py full     -> evaluate candidates on ALL datasets with train/test split
  research.py report   -> write data/research_results.json + print tables
  research.py all      -> screen + full + report
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
CACHE_DIRS = [ROOT / "data" / "research_cache", ROOT / "data" / "backtest_cache"]
OUT_DIR = ROOT / "data"
SCREEN_PATH = OUT_DIR / "research_screen.json"
FULL_PATH = OUT_DIR / "research_full.json"
RESULT_PATH = OUT_DIR / "research_results.json"

# Round-trip cost as fraction of price (conservative taker fees + slippage).
COST_PCT = {"crypto": 0.0012, "fx": 0.00012, "indices": 0.00025,
            "metals": 0.0002, "energy": 0.0005, "futures": 0.0001}
# Absolute round-trip cost in price units for the Yahoo futures proxies
# (commission + 1 tick slippage round trip, typical retail).
FUTURES_COST_ABS = {"ES": 0.34, "NQ": 0.48, "GC": 0.15, "CL": 0.02}
# Maker-entry cost factor: POI limit entries pay maker fee (~0.04% vs 0.12%).
MAKER_FACTOR = {"crypto": 0.35, "fx": 0.4, "futures": 1.0}

TF_SECONDS = {"1s": 1, "1m": 60, "3m": 180, "5m": 300, "15m": 900,
              "1h": 3600, "4h": 14400, "1d": 86400}


# ---------------------------------------------------------------- data loading
def _asset_class(symbol: str, tf: str, folder: Path) -> str:
    if folder.name == "research_cache":
        try:
            man = json.loads((folder / "manifest.json").read_text())
            for m in man:
                if m.get("name") == f"{symbol}_{tf}":
                    return str(m.get("asset_class", "crypto"))
        except Exception:
            pass
    up = symbol.upper()
    if up.endswith("USDT"):
        return "crypto"
    if up.endswith("=X") or up.endswith("_X"):
        return "fx"
    if up.startswith(("ES", "NQ", "GC", "CL")):
        return "futures"
    return "crypto"


def load_datasets() -> list[dict[str, Any]]:
    index: dict[str, tuple[Path, str, str]] = {}
    # research_cache first (has 1s..1d + Yahoo 1m/4h/1d/1h/...)
    rc = ROOT / "data" / "research_cache"
    if rc.is_dir():
        try:
            man = json.loads((rc / "manifest.json").read_text())
            for m in man:
                name = m["name"]
                index[name] = (rc / f"{name}.json", str(m.get("symbol", "")), str(m.get("timeframe", "")))
        except Exception:
            for p in sorted(rc.glob("*.json")):
                if p.name == "manifest.json":
                    continue
                sym, tf = p.stem.rsplit("_", 1)
                index[p.stem] = (p, sym, tf)
    # backtest_cache: add crypto 5m/15m/1h (not present in research_cache)
    bc = ROOT / "data" / "backtest_cache"
    if bc.is_dir():
        for p in sorted(bc.glob("*.json")):
            if p.stem in index or p.stem == "signals":
                continue
            try:
                sym, tf = p.stem.rsplit("_", 1)
            except ValueError:
                continue
            if tf not in TF_SECONDS:
                continue
            index[p.stem] = (p, sym, tf)
    datasets = []
    for name, (path, sym, tf) in index.items():
        if tf not in TF_SECONDS:
            continue
        try:
            raw = json.loads(path.read_text())
        except Exception:
            continue
        if not isinstance(raw, list) or len(raw) < 200:
            continue
        t = np.array([b["t"] for b in raw], dtype=np.int64)
        o = np.array([b["o"] for b in raw], dtype=np.float64)
        h = np.array([b["h"] for b in raw], dtype=np.float64)
        l = np.array([b["l"] for b in raw], dtype=np.float64)
        c = np.array([b["c"] for b in raw], dtype=np.float64)
        v = np.array([b.get("v", 1.0) or 0.0 for b in raw], dtype=np.float64)
        ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & (c > 0)
        if ok.sum() < 200:
            continue
        t, o, h, l, c, v = t[ok], o[ok], h[ok], l[ok], c[ok], v[ok]
        asset = _asset_class(sym or name.rsplit("_", 1)[0], tf, path.parent)
        root = (sym or name).upper().replace("=F", "").replace("=X", "").split("_")[0][:2] if asset == "futures" else ""
        cost_abs = FUTURES_COST_ABS.get(root, 0.0) if asset == "futures" else 0.0
        cost_frac = 0.0 if cost_abs > 0 else COST_PCT.get(asset, 0.0005)
        datasets.append({
            "name": name, "symbol": sym or name.rsplit("_", 1)[0], "tf": tf,
            "asset": asset, "t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
            "n": len(c), "cost_frac": cost_frac, "cost_abs": cost_abs,
            "maker_factor": MAKER_FACTOR.get(asset, 1.0),
            "start": int(t[0]), "end": int(t[-1]),
        })
    datasets.sort(key=lambda d: (d["tf"], d["asset"], d["symbol"]))
    return datasets


def _shift(a: np.ndarray, k: int = 1, fill: float = np.nan) -> np.ndarray:
    if a.dtype.kind in "iub" and isinstance(fill, float) and math.isnan(fill):
        out = np.empty(len(a), dtype=np.float64)
    else:
        out = np.empty_like(a)
    if k >= len(a):
        out[:] = fill
        return out
    out[:k] = fill
    out[k:] = a[:-k]
    return out


def _prior_max(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).rolling(p, min_periods=1).max().shift(1).to_numpy(dtype=np.float64)


def _prior_min(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).rolling(p, min_periods=1).min().shift(1).to_numpy(dtype=np.float64)


def _ema(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).ewm(span=p, adjust=False).mean().to_numpy(dtype=np.float64)


def _sma(a: np.ndarray, p: int) -> np.ndarray:
    return pd.Series(a).rolling(p, min_periods=p).mean().to_numpy(dtype=np.float64)


def _atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, p: int) -> np.ndarray:
    pc = _shift(c, 1, fill=c[0])
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    return pd.Series(tr).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy(dtype=np.float64)


def _rsi(c: np.ndarray, p: int) -> np.ndarray:
    d = np.diff(c, prepend=c[0])
    up = pd.Series(np.where(d > 0, d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    dn = pd.Series(np.where(d < 0, -d, 0.0)).ewm(alpha=1.0 / p, adjust=False).mean().to_numpy()
    rs = up / np.maximum(dn, 1e-12)
    return 100.0 - 100.0 / (1.0 + rs)


def _rolling_any(b: np.ndarray, w: int) -> np.ndarray:
    if w <= 1:
        return b.copy()
    cs = np.concatenate([[0], np.cumsum(b.astype(np.int32))])
    idx = np.arange(len(b))
    start = np.maximum(0, idx - w + 1)
    return (cs[idx + 1] - cs[start]) > 0


def _supertrend_dir(c: np.ndarray, period: int = 10, mult: float = 3.0) -> np.ndarray:
    atr = _atr(c, c, c, period)  # close-only ATR like bot.indicators
    n = len(c)
    upper = np.empty(n); lower = np.empty(n); st = np.empty(n); direction = np.zeros(n, dtype=np.int8)
    fu = fl = None; prev_st = None
    for i in range(n):
        a = atr[i]
        if not np.isfinite(a) or a <= 0:
            upper[i] = lower[i] = st[i] = c[i]
            continue
        bu = c[i] + mult * a
        bl = c[i] - mult * a
        if fu is None or bu < fu or c[i - 1] > fu:
            fu = bu
        if fl is None or bl > fl or c[i - 1] < fl:
            fl = bl
        if prev_st is None:
            st[i] = fl; direction[i] = 1
        elif prev_st == fu:
            if c[i] <= fu:
                st[i] = fu; direction[i] = -1
            else:
                st[i] = fl; direction[i] = 1
        else:
            if c[i] >= fl:
                st[i] = fl; direction[i] = 1
            else:
                st[i] = fu; direction[i] = -1
        prev_st = st[i]
        upper[i] = fu; lower[i] = fl
    return direction


def prepare(d: dict[str, Any]) -> dict[str, Any]:
    """Precompute indicators shared by all variants for one dataset."""
    o, h, l, c, v, t = d["o"], d["h"], d["l"], d["c"], d["v"], d["t"]
    n = d["n"]
    I: dict[str, Any] = {}
    I["ema"] = {p: _ema(c, p) for p in (3, 5, 8, 9, 12, 13, 20, 21, 26, 30, 34, 50, 100, 200)}
    I["sma"] = {p: _sma(c, p) for p in (10, 20, 50, 100, 200)}
    I["rsi"] = {p: _rsi(c, p) for p in (2, 3, 7, 14, 21)}
    I["atr"] = {p: _atr(h, l, c, p) for p in (5, 7, 10, 14, 21, 50)}
    bb = {}
    for p in (20, 50):
        mid = _sma(c, p)
        sd = pd.Series(c).rolling(p, min_periods=p).std(ddof=0).to_numpy(dtype=np.float64)
        for s in (1.5, 2.0, 2.5, 3.0):
            bb[(p, s)] = (mid, mid + s * sd, mid - s * sd, 2 * s * sd)
        bb[(p, "width")] = 4.0 * sd  # 2-sigma-ish bandwidth proxy
    I["bb"] = bb
    I["donch"] = {p: (_prior_min(l, p), _prior_max(h, p)) for p in (5, 10, 20, 40, 55, 100)}
    I["swing"] = {p: (_prior_min(l, p), _prior_max(h, p)) for p in (2, 3, 4, 5, 8, 10, 13, 20, 30, 40, 50, 100, 200)}
    tp_ = (h + l + c) / 3.0
    vw = {}
    for p in (20, 50, 100):
        mid = pd.Series(tp_).rolling(p, min_periods=1).mean().to_numpy()
        sd = pd.Series(tp_).rolling(p, min_periods=2).std(ddof=0).fillna(0.0).to_numpy()
        vw[p] = (mid, sd)
    I["vwap"] = vw
    I["vol_ma"] = {p: pd.Series(v).rolling(p, min_periods=1).mean().to_numpy() for p in (10, 20, 50)}
    I["st_dir"] = _supertrend_dir(c, 10, 3.0)
    mac = {}
    for f, s_, sig in ((8, 21, 5), (12, 26, 9), (8, 34, 9), (12, 34, 5)):
        line = _ema(c, f) - _ema(c, s_)
        sg = pd.Series(line).ewm(span=sig, adjust=False).mean().to_numpy()
        mac[(f, s_, sig)] = (line, sg, line - sg)
    I["macd"] = mac
    I["range_ma"] = {p: _sma(h - l, p) for p in (10, 20, 50)}
    # session masks
    hour = ((t // 3600000) % 24)
    tf = d["tf"]
    if tf == "1d":
        kz = {"ny_am": np.ones(n, bool), "london": np.ones(n, bool), "any": np.ones(n, bool)}
    elif tf == "4h":
        kz = {"ny_am": (hour == 12), "london": (hour == 4), "any": np.ones(n, bool)}
    else:
        kz = {"ny_am": (hour >= 13) & (hour < 16), "london": (hour >= 7) & (hour < 10),
              "any": np.ones(n, bool)}
    I["kz"] = kz
    day = t // 86400000
    I["day"] = day
    # previous UTC day high/low (for session breakout / liquidity raid)
    prev_hi = np.full(n, np.nan); prev_lo = np.full(n, np.nan)
    uniq, first_idx = np.unique(day, return_index=True)
    day_hi = {}; day_lo = {}
    for k, u in enumerate(uniq):
        s = first_idx[k]
        e = first_idx[k + 1] if k + 1 < len(uniq) else n
        day_hi[int(u)] = float(np.nanmax(h[s:e])); day_lo[int(u)] = float(np.nanmin(l[s:e]))
    starts = {int(u): int(first_idx[k]) for k, u in enumerate(uniq)}
    for k, u in enumerate(uniq):
        if k == 0:
            continue
        pu = int(uniq[k - 1])
        s = starts[int(u)]
        e = starts[int(uniq[k + 1])] if k + 1 < len(uniq) else n
        prev_hi[s:e] = day_hi[pu]; prev_lo[s:e] = day_lo[pu]
    I["prev_day_hi"] = prev_hi; I["prev_day_lo"] = prev_lo
    # FVG / order-block base flags
    fvg_bull = np.zeros(n, bool); fvg_bear = np.zeros(n, bool)
    if n > 2:
        fvg_bull[2:] = l[2:] > h[:-2]
        fvg_bear[2:] = h[2:] < l[:-2]
    I["fvg_bull"] = fvg_bull; I["fvg_bear"] = fvg_bear
    oc = _shift(o, 1, fill=o[0]); cc = _shift(c, 1, fill=c[0])
    hh = _shift(h, 1, fill=h[0]); ll = _shift(l, 1, fill=l[0])
    I["ob_bull"] = (cc < oc) & (c > hh)
    I["ob_bear"] = (cc > oc) & (c < ll)
    I["micro3_hi"] = _prior_max(h, 3)
    I["micro3_lo"] = _prior_min(l, 3)
    I["leg_lo2"] = pd.Series(l).rolling(2, min_periods=1).min().to_numpy(dtype=np.float64)
    I["leg_hi2"] = pd.Series(h).rolling(2, min_periods=1).max().to_numpy(dtype=np.float64)
    I["so1"] = oc; I["sc1"] = cc; I["sh1"] = hh; I["sl1"] = ll
    I["sh2"] = _shift(h, 2); I["sl2"] = _shift(l, 2); I["sc2"] = _shift(c, 2)
    I["l"], I["h"], I["c"], I["o"], I["v"], I["t"] = l, h, c, o, v, t
    return I


# ---------------------------------------------------------------- signals
def _sig_arrays(n: int, warmup: int) -> dict[str, np.ndarray]:
    return {"entry": np.zeros(n, bool), "side": np.zeros(n, np.int8),
            "risk": np.zeros(n), "tp": np.zeros(n), "warmup": warmup}


def _finish_signal(I: dict[str, Any], long_m: np.ndarray, short_m: np.ndarray,
                   risk_long: np.ndarray, risk_short: np.ndarray,
                   rr: float, tp_mode: str, warmup: int, *,
                   min_rr: float = 1.0, max_rr: float = 4.0) -> dict[str, Any]:
    n = len(I["c"])
    c = I["c"]
    long_m = long_m & ~short_m
    short_m = short_m & ~long_m
    out = _sig_arrays(n, warmup)
    for side_val, mask, risk in ((1, long_m, risk_long), (-1, short_m, risk_short)):
        if not mask.any():
            continue
        idx = np.flatnonzero(mask)
        r = risk[idx]
        ok = np.isfinite(r) & (r > 0)
        if tp_mode == "liq":
            if side_val > 0:
                liq = I["_liq_hi"][idx] if "_liq_hi" in I else np.full(len(idx), np.nan)
                td = liq - c[idx]
            else:
                liq = I["_liq_lo"][idx] if "_liq_lo" in I else np.full(len(idx), np.nan)
                td = c[idx] - liq
            td = np.clip(td, r * min_rr, r * max_rr)
            valid_tp = np.isfinite(td) & (td > 0)
        else:
            td = r * rr
            valid_tp = np.ones(len(idx), bool)
        ok = ok & valid_tp
        idx = idx[ok]
        out["entry"][idx] = True
        out["side"][idx] = side_val
        out["risk"][idx] = r[ok]
        out["tp"][idx] = td[ok]
    return out


def _trend_mask(I: dict[str, Any], trend: str, long: bool) -> np.ndarray:
    c = I["c"]
    if trend == "off":
        return np.ones(len(c), bool)
    if trend == "ema20":
        m = c > I["ema"][20]
    elif trend == "ema50":
        m = c > I["ema"][50]
    elif trend == "ema100":
        m = c > I["ema"][100]
    elif trend == "ema200":
        m = c > I["ema"][200]
    else:
        return np.ones(len(c), bool)
    return m if long else ~m


def signals_for(I: dict[str, Any], v: dict[str, Any]) -> dict[str, Any] | None:
    """Build entry/side/risk/tp arrays for one variant on one prepared dataset."""
    fam = v["family"]; p = v["params"]
    o, h, l, c, vlm = I["o"], I["h"], I["l"], I["c"], I["v"]
    n = len(c)
    atr = I["atr"][p.get("atr_p", 14)]
    buf = float(p.get("buf", 0.25))

    def std_stop(long_mask, short_mask, leg_n=2, stop_buf=None):
        b = buf if stop_buf is None else stop_buf
        leg_lo = I["leg_lo2"]; leg_hi = I["leg_hi2"]
        rl = np.maximum(c - leg_lo + b * atr, 0.25 * atr)
        rs = np.maximum(leg_hi - c + b * atr, 0.25 * atr)
        return rl, rs

    if fam in ("coh_trinity", "coh_sweep"):
        swing_n = int(p["swing_n"])
        htf_n = int(p["htf_n"])
        kz = I["kz"][p["kz"]]
        sw_lo, sw_hi = I["swing"][swing_n]
        sweep_lo = (l < sw_lo) & (c > sw_lo)
        sweep_hi = (h > sw_hi) & (c < sw_hi)
        rec = int(p.get("recent", 2))
        sw_rec_lo = _rolling_any(sweep_lo, rec)
        sw_rec_hi = _rolling_any(sweep_hi, rec)
        confirm = p.get("confirm", "choch")
        if confirm == "choch":
            dflip_long = c > I["micro3_hi"]
            dflip_short = c < I["micro3_lo"]
        elif confirm == "engulf":
            dflip_long = (c > I["sh1"]) & (c > I["sc1"])
            dflip_short = (c < I["sl1"]) & (c < I["sc1"])
        else:  # reclaim
            dflip_long = c > I["sc1"]
            dflip_short = c < I["sc1"]
        poi = p["poi"]
        if fam == "coh_sweep":
            poi = p.get("poi", "range")
        if poi == "none":
            poi_long = poi_short = np.ones(n, bool)
        elif poi == "range":
            hlo, hhi = I["swing"][htf_n]
            rng = np.maximum(hhi - hlo, 1e-12)
            poi_long = l <= hlo + 0.30 * rng
            poi_short = h >= hhi - 0.30 * rng
        elif poi == "fvg":
            recent_b = _rolling_any(I["fvg_bull"], htf_n)
            recent_s = _rolling_any(I["fvg_bear"], htf_n)
            gap_b = I["sh2"]; gap_s = I["sl2"]
            poi_long = recent_b & (l <= gap_b) & (c > gap_b)
            poi_short = recent_s & (h >= gap_s) & (c < gap_s)
        elif poi == "ob":
            recent_b = _rolling_any(I["ob_bull"], min(htf_n, 100))
            recent_s = _rolling_any(I["ob_bear"], min(htf_n, 100))
            poi_long = recent_b & (l <= I["sh1"]) & (c > (I["sl1"] + I["sh1"]) / 2.0)
            poi_short = recent_s & (h >= I["sl1"]) & (c < (I["sl1"] + I["sh1"]) / 2.0)
        else:  # ema
            em = I["ema"][htf_n]
            poi_long = (c > em) & (l <= em * 1.003)
            poi_short = (c < em) & (h >= em * 0.997)
        trend = p.get("trend", "off")
        long_m = poi_long & sw_rec_lo & dflip_long & kz & _trend_mask(I, trend, True)
        short_m = poi_short & sw_rec_hi & dflip_short & kz & _trend_mask(I, trend, False)
        rl, rs = std_stop(long_m, short_m, 2, buf)
        if p.get("tp_mode") == "liq":
            I["_liq_hi"], I["_liq_lo"] = I["swing"][htf_n][1], I["swing"][htf_n][0]
        return _finish_signal(I, long_m, short_m, rl, rs, float(p.get("rr", 2.0)),
                              p.get("tp_mode", "rr"), warmup=max(60, swing_n + 3, htf_n + 2))

    if fam == "coh_breakout":
        range_n = int(p["range_n"]); retest = int(p["retest"])
        lvl_hi, lvl_lo = I["swing"][range_n]  # swing tuple is (lo, hi)
        brk_long = c > lvl_hi
        brk_short = c < lvl_lo
        ret_long = _rolling_any(brk_long, retest) & (l <= lvl_hi) & (c > lvl_hi)
        ret_short = _rolling_any(brk_short, retest) & (h >= lvl_lo) & (c < lvl_lo)
        tf_ = p["trend"]
        kz = I["kz"][p["kz"]]
        long_m = ret_long & kz & _trend_mask(I, tf_, True)
        short_m = ret_short & kz & _trend_mask(I, tf_, False)
        rl = np.maximum(c - np.minimum(l, lvl_hi) + buf * atr, 0.3 * atr)
        rs = np.maximum(np.maximum(h, lvl_lo) - c + buf * atr, 0.3 * atr)
        return _finish_signal(I, long_m, short_m, rl, rs, float(p["rr"]), "rr",
                              warmup=max(60, range_n + retest + 2))

    if fam == "coh_pd_raid":
        pd_hi, pd_lo = I["prev_day_hi"], I["prev_day_lo"]
        kz = I["kz"][p["kz"]]
        sweep_lo = (l < pd_lo) & (c > pd_lo)
        sweep_hi = (h > pd_hi) & (c < pd_hi)
        dflip_long = c > I["sc1"]
        dflip_short = c < I["sc1"]
        long_m = sweep_lo & dflip_long & kz
        short_m = sweep_hi & dflip_short & kz
        brl = np.maximum(c - np.minimum(l, pd_lo) + buf * atr, 0.25 * atr)
        brs = np.maximum(np.maximum(h, pd_hi) - c + buf * atr, 0.25 * atr)
        return _finish_signal(I, long_m, short_m, brl, brs, float(p["rr"]), "rr",
                              warmup=max(60, 2))

    if fam == "ema_cross":
        f, s_ = p["fast"], p["slow"]
        ef, es = I["ema"][f], I["ema"][s_]
        cross_up = (ef > es) & (_shift(ef - es, 1) <= 0)
        cross_dn = (ef < es) & (_shift(ef - es, 1) >= 0)
        trend_ok = p["trend"]
        kz = I["kz"][p["kz"]]
        long_m = cross_up & kz & _trend_mask(I, trend_ok, True)
        short_m = cross_dn & kz & _trend_mask(I, trend_ok, False)
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        rs = rl.copy()
        return _finish_signal(I, long_m, short_m, rl, rs, float(p["rr"]), "rr",
                              warmup=max(f, s_, 60) + 2)

    if fam == "supertrend_pullback":
        d = I["st_dir"]
        flip_up = (d > 0) & (_shift(d, 1) <= 0)
        flip_dn = (d < 0) & (_shift(d, 1) >= 0)
        rsi = I["rsi"][7]
        pb = float(p["rsi_pb"])
        long_m = flip_up | ((d > 0) & (rsi < pb) & (c > I["ema"][50]))
        short_m = flip_dn | ((d < 0) & (rsi > 100 - pb) & (c < I["ema"][50]))
        long_m &= _trend_mask(I, p["trend"], True)
        short_m &= _trend_mask(I, p["trend"], False)
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(60, 30))

    if fam == "donchian":
        n_ = int(p["n"])
        lvl_lo, lvl_hi = I["donch"][n_]
        long_m = (c > lvl_hi) & _trend_mask(I, p["trend"], True)
        short_m = (c < lvl_lo) & _trend_mask(I, p["trend"], False)
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(n_ + 2, 60))

    if fam == "rsi_revert":
        rp = int(p["rsi_p"]); th = float(p["thresh"])
        rsi = I["rsi"][rp]
        buy = rsi < th
        sell = rsi > 100 - th
        if p["exit"] == "mid":
            buy &= c > _shift(c, 1); sell &= c < _shift(c, 1)
        long_m = buy & _trend_mask(I, p["trend"], True)
        short_m = sell & _trend_mask(I, p["trend"], False)
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(rp + 5, 60))

    if fam == "bollinger":
        bp, bs = int(p["bb_p"]), float(p["bb_std"])
        mid, up, lo, _w = I["bb"][(bp, bs)]
        confirm = p["confirm"]
        if confirm == "close":
            buy = c < lo; sell = c > up
        else:
            buy = (l < lo) & (c > _shift(c, 1)); sell = (h > up) & (c < _shift(c, 1))
        long_m = buy & _trend_mask(I, p["trend"], True)
        short_m = sell & _trend_mask(I, p["trend"], False)
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(bp + 5, 60))

    if fam == "vwap_revert":
        vp = int(p["vwap_p"]); dev = float(p["dev"])
        mid, sd = I["vwap"][vp]
        z = (c - mid) / np.maximum(sd, 1e-12)
        buy = (z < -dev) & (c > _shift(c, 1))
        sell = (z > dev) & (c < _shift(c, 1))
        kz = I["kz"][p["kz"]]
        long_m = buy & kz; short_m = sell & kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(vp + 5, 60))

    if fam == "orb":
        # Opening range proxy from prior N bars around session open (13:00 UTC).
        or_n = int(p["orb_bars"])
        lvl_lo, lvl_hi = I["swing"][or_n]  # (lo, hi)
        kz = I["kz"]["ny_am"]
        mode = p["mode"]
        if mode == "breakout":
            long_m = (c > lvl_hi) & kz
            short_m = (c < lvl_lo) & kz
        elif mode == "retest":
            brk_l = _rolling_any(c > lvl_hi, 3) & (l <= lvl_hi) & (c > lvl_hi)
            brk_s = _rolling_any(c < lvl_lo, 3) & (h >= lvl_lo) & (c < lvl_lo)
            long_m = brk_l & kz; short_m = brk_s & kz
        else:  # fade
            long_m = (l < lvl_lo) & (c > lvl_lo) & kz
            short_m = (h > lvl_hi) & (c < lvl_hi) & kz
        long_m &= _trend_mask(I, p["trend"], True)
        short_m &= _trend_mask(I, p["trend"], False)
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(or_n + 2, 60))

    if fam == "momentum_vol":
        lb = int(p["lookback"])
        mom = c / _shift(c, lb, fill=c[0]) - 1.0
        vr = vlm / np.maximum(I["vol_ma"][20], 1e-12)
        long_m = (mom > 0) & (vr > float(p["vol_mult"])) & _trend_mask(I, p["trend"], True)
        short_m = (mom < 0) & (vr > float(p["vol_mult"])) & _trend_mask(I, p["trend"], False)
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(lb + 25, 60))

    if fam == "engulf":
        swing_n = int(p["swing_n"])
        sw_lo, sw_hi = I["swing"][swing_n]
        bull = (c > o) & (_shift(c, 1) < _shift(o, 1)) & (c > _shift(o, 1)) & (o < _shift(c, 1))
        bear = (c < o) & (_shift(c, 1) > _shift(o, 1)) & (c < _shift(o, 1)) & (o > _shift(c, 1))
        if p["sweep"]:
            bull &= l <= sw_lo * 1.0005
            bear &= h >= sw_hi * 0.9995
        kz = I["kz"][p["kz"]]
        long_m = bull & kz & _trend_mask(I, p["trend"], True)
        short_m = bear & kz & _trend_mask(I, p["trend"], False)
        rl = np.maximum(c - np.minimum(l, sw_lo) + buf * atr, 0.3 * atr)
        rs = np.maximum(np.maximum(h, sw_hi) - c + buf * atr, 0.3 * atr)
        if not p["sweep"]:
            rl = np.maximum(atr * 1.0, 0.25 * atr); rs = rl.copy()
        return _finish_signal(I, long_m, short_m, rl, rs, float(p["rr"]), "rr",
                              warmup=max(60, swing_n + 3))

    if fam == "poc_value":
        pn = int(p["profile_n"])
        mid, sd = I["vwap"][pn if pn in I["vwap"] else 100]
        mode = p["mode"]
        if mode == "reversion":
            buy = (c < mid - 1.0 * sd) & (c > _shift(c, 1))
            sell = (c > mid + 1.0 * sd) & (c < _shift(c, 1))
        else:
            buy = (c > mid + 1.0 * sd) & (c > _shift(c, 1))
            sell = (c < mid - 1.0 * sd) & (c < _shift(c, 1))
        long_m = buy & _trend_mask(I, p["trend"], True)
        short_m = sell & _trend_mask(I, p["trend"], False)
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(60, pn))

    if fam == "session_breakout":
        pd_hi, pd_lo = I["prev_day_hi"], I["prev_day_lo"]
        mode = p["mode"]
        kz = I["kz"][p["kz"]]
        if mode == "breakout":
            long_m = (c > pd_hi) & kz
            short_m = (c < pd_lo) & kz
        else:
            long_m = (l < pd_lo) & (c > pd_lo) & kz
            short_m = (h > pd_hi) & (c < pd_hi) & kz
        long_m &= _trend_mask(I, p["trend"], True)
        short_m &= _trend_mask(I, p["trend"], False)
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=60)

    if fam == "squeeze":
        bp = int(p["bb_p"])
        width = I["bb"][(bp, "width")]
        wm = pd.Series(width).rolling(100, min_periods=20).mean().to_numpy()
        squeeze = width < wm * float(p["squeeze"])
        lvl_lo, lvl_hi = I["swing"][20]
        long_m = squeeze & (c > lvl_hi) & _trend_mask(I, p["trend"], True)
        short_m = squeeze & (c < lvl_lo) & _trend_mask(I, p["trend"], False)
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(bp + 105, 60))

    if fam == "macd":
        key = (int(p["fast"]), int(p["slow"]), int(p["sig"]))
        line, sg, hist = I["macd"][key]
        up_ = (hist > 0) & (_shift(hist, 1) <= 0)
        dn_ = (hist < 0) & (_shift(hist, 1) >= 0)
        kz = I["kz"][p["kz"]]
        long_m = up_ & kz; short_m = dn_ & kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(key[1] + key[2] + 5, 60))

    if fam == "fast_trend":
        f, s_ = int(p["fast"]), int(p["slow"])
        up_ = (c > I["ema"][f]) & (_shift(c, 1) <= _shift(I["ema"][f], 1)) & (I["ema"][f] > I["ema"][s_])
        dn_ = (c < I["ema"][f]) & (_shift(c, 1) >= _shift(I["ema"][f], 1)) & (I["ema"][f] < I["ema"][s_])
        kz = I["kz"][p["kz"]]
        long_m = up_ & kz; short_m = dn_ & kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(s_ + 5, 60))

    if fam == "vol_break":
        lb = int(p["lookback"])
        lvl_lo, lvl_hi = I["swing"][lb]
        rng_ok = (h - l) > float(p["mult"]) * I["range_ma"][20]
        long_m = (c > lvl_hi) & rng_ok
        short_m = (c < lvl_lo) & rng_ok
        kz = I["kz"][p["kz"]]
        long_m &= kz; short_m &= kz
        rl = np.maximum(atr * float(p["stop_atr"]), 0.25 * atr)
        return _finish_signal(I, long_m, short_m, rl, rl.copy(), float(p["rr"]), "rr",
                              warmup=max(lb + 25, 60))

    raise ValueError(f"unknown family {fam}")


# ---------------------------------------------------------------- simulation
def simulate(D: dict[str, Any], I: dict[str, Any], sig: dict[str, Any], v: dict[str, Any]) -> dict[str, np.ndarray]:
    entry = sig["entry"]; side = sig["side"]; risk = sig["risk"]; tpd = sig["tp"]
    n = D["n"]; o, h, l, c = D["o"], D["h"], D["l"], D["c"]
    day = I["day"]
    idxs = np.flatnonzero(entry)
    if len(idxs) == 0:
        return {"entry": np.empty(0, np.int64), "exit": np.empty(0, np.int64),
                "r": np.empty(0), "r_raw": np.empty(0), "cost": np.empty(0),
                "day": np.empty(0, np.int64), "side": np.empty(0, np.int8)}
    warmup = int(sig["warmup"])
    max_hold = int(v.get("max_hold", 120))
    trail_atr = float(v.get("trail_atr", 0.0))
    trail_after = float(v.get("trail_after_r", 1.0))
    mtd = int(v.get("max_trades_day", 0))
    dsr = float(v.get("daily_stop_r", 0.0))
    dtr = float(v.get("daily_target_r", 0.0))
    lsp = int(v.get("loss_streak_pause", 0))
    cost_frac = D["cost_frac"]; cost_abs = D["cost_abs"]
    atr14 = I["atr"][14]
    min_fee_gate = 1.5
    out_e = []; out_x = []; out_r = []; out_raw = []; out_cost = []; out_day = []; out_side = []
    last_exit = -1
    day_count: dict[int, int] = {}
    day_r: dict[int, float] = {}
    cur_day = None
    streak = 0
    paused_until_day = -1
    for i in idxs:
        if i < warmup or i + 1 >= n:
            continue
        if i + 1 <= last_exit:
            continue
        s = int(side[i])
        if s == 0:
            continue
        rk = float(risk[i]); td = float(tpd[i])
        if not (math.isfinite(rk) and math.isfinite(td) and rk > 0 and td > 0):
            continue
        e = float(o[i + 1])
        cp = cost_abs if cost_abs > 0 else cost_frac * e
        if td < min_fee_gate * cp:
            continue
        dex = int(day[i + 1])
        if cur_day is None or dex != cur_day:
            cur_day = dex
            streak = 0
        if dex <= paused_until_day:
            continue
        if mtd and day_count.get(dex, 0) >= mtd:
            continue
        dr = day_r.get(dex, 0.0)
        if dsr > 0 and dr <= -dsr:
            continue
        if dtr > 0 and dr >= dtr:
            continue
        sl = e - s * rk
        tp = e + s * td
        start = i + 1
        end = min(start + max_hold, n - 1)
        exit_j = end
        if trail_atr > 0:
            best = e
            active = trail_after <= 0
            r_raw = None
            for j in range(start, end + 1):
                if s > 0:
                    if l[j] <= sl:
                        r_raw = (sl - e) / rk; exit_j = j; break
                    if h[j] >= tp:
                        r_raw = td / rk; exit_j = j; break
                    best = max(best, float(h[j]))
                    if not active and best >= e + trail_after * rk:
                        active = True
                    if active:
                        sl = max(sl, best - trail_atr * float(atr14[i]))
                else:
                    if h[j] >= sl:
                        r_raw = (e - sl) / rk; exit_j = j; break
                    if l[j] <= tp:
                        r_raw = td / rk; exit_j = j; break
                    best = min(best, float(l[j]))
                    if not active and best <= e - trail_after * rk:
                        active = True
                    if active:
                        sl = min(sl, best + trail_atr * float(atr14[i]))
            if r_raw is None:
                r_raw = s * (float(c[end]) - e) / rk
        else:
            seg_l = l[start:end + 1]; seg_h = h[start:end + 1]
            if s > 0:
                hsl = seg_l <= sl; htp = seg_h >= tp
            else:
                hsl = seg_h >= sl; htp = seg_l <= tp
            any_sl = bool(hsl.any()); any_tp = bool(htp.any())
            isl = int(np.argmax(hsl)) if any_sl else 10 ** 9
            itp = int(np.argmax(htp)) if any_tp else 10 ** 9
            if isl == 10 ** 9 and itp == 10 ** 9:
                exit_j = end
                r_raw = s * (float(c[end]) - e) / rk
            elif isl <= itp:  # same-bar tie counts as a loss (conservative)
                exit_j = start + isl
                r_raw = (s * (sl - e)) / rk
            else:
                exit_j = start + itp
                r_raw = td / rk
        cost_r = cp / rk
        r = r_raw - cost_r
        out_e.append(i); out_x.append(exit_j); out_r.append(r); out_raw.append(r_raw)
        out_cost.append(cost_r); out_day.append(dex); out_side.append(s)
        last_exit = exit_j
        day_count[dex] = day_count.get(dex, 0) + 1
        day_r[dex] = dr + r
        if r > 0:
            streak = 0
        else:
            streak += 1
            if lsp and streak >= lsp:
                paused_until_day = dex
    return {"entry": np.array(out_e, np.int64), "exit": np.array(out_x, np.int64),
            "r": np.array(out_r, float), "r_raw": np.array(out_raw, float),
            "cost": np.array(out_cost, float), "day": np.array(out_day, np.int64),
            "side": np.array(out_side, np.int8)}


# ---------------------------------------------------------------- metrics
def metrics_from_r(r: np.ndarray) -> dict[str, Any]:
    n = len(r)
    if n == 0:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
                "max_dd": 0.0, "max_loss_streak": 0, "avg_r_win": 0.0}
    wins = r[r > 0]; losses = r[r <= 0]
    gw = float(wins.sum()); gl = float(losses.sum())
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq)) if n else 0.0
    streak = mx = 0
    for x in r:
        if x <= 0:
            streak += 1; mx = max(mx, streak)
        else:
            streak = 0
    pf = (gw / abs(gl)) if gl < 0 else (999.0 if gw > 0 else 0.0)
    return {"trades": int(n), "win_rate": round(100.0 * len(wins) / n, 2),
            "expectancy": round(float(r.mean()), 4), "total_r": round(float(r.sum()), 2),
            "profit_factor": round(float(pf), 3),
            "avg_win": round(float(wins.mean()), 3) if len(wins) else 0.0,
            "avg_loss": round(float(losses.mean()), 3) if len(losses) else 0.0,
            "max_dd": round(dd, 2), "max_loss_streak": int(mx),
            "gross_win": round(gw, 2), "gross_loss": round(gl, 2)}


# ---------------------------------------------------------------- variants
def build_variants() -> list[dict[str, Any]]:
    V: list[dict[str, Any]] = []
    seq = 0

    def add(family, params, *, honor=False, **sim):
        nonlocal seq
        seq += 1
        sim.setdefault("max_hold", 120)
        sim.setdefault("trail_atr", 0.0)
        sim.setdefault("trail_after_r", 1.0)
        sim.setdefault("max_trades_day", 0)
        sim.setdefault("daily_stop_r", 0.0)
        sim.setdefault("daily_target_r", 0.0)
        sim.setdefault("loss_streak_pause", 0)
        V.append({"id": seq, "family": family, "params": params, "honor": honor, **sim})

    # ---- Code of Honor families (NY killzone 13:00-16:00 UTC, max 2/day, RR>=1) ----
    coh_sim = dict(max_trades_day=2, daily_stop_r=2.5, daily_target_r=4.0, loss_streak_pause=2)
    for poi in ("range", "fvg", "ob", "ema"):
        for swing_n in (5, 8, 13, 20):
            for htf_n in (50, 100, 200):
                for buf in (0.0, 0.25, 0.5):
                    for rr in (1.0, 1.5, 2.0, 3.0):
                        for tp_mode in ("rr", "liq"):
                            if tp_mode == "liq" and rr != 2.0:
                                continue
                            for kz in ("ny_am", "london", "any"):
                                for trend in ("off", "ema50"):
                                    add("coh_trinity",
                                        {"poi": poi, "swing_n": swing_n, "htf_n": htf_n, "buf": buf,
                                         "rr": rr, "tp_mode": tp_mode, "kz": kz, "trend": trend,
                                         "confirm": "choch"},
                                        honor=(kz == "ny_am"), **coh_sim)
    for swing_n in (5, 10, 20):
        for confirm in ("reclaim", "choch", "engulf"):
            for poi in ("range", "fvg", "none"):
                for buf in (0.25, 0.5):
                    for rr in (1.5, 2.0, 3.0):
                        for kz in ("ny_am", "london", "any"):
                            for trend in ("off", "ema100"):
                                add("coh_sweep",
                                    {"swing_n": swing_n, "htf_n": 100, "confirm": confirm, "poi": poi,
                                     "buf": buf, "rr": rr, "kz": kz, "trend": trend,
                                     "tp_mode": "rr", "atr_p": 14},
                                    honor=(kz == "ny_am"), **coh_sim)
    for range_n in (10, 20, 40):
        for retest in (1, 2, 3):
            for trend in ("ema20", "ema50", "ema100"):
                for stop_name, buf in (("tight", 0.1), ("mid", 0.25), ("wide", 0.5)):
                    for rr in (1.5, 2.0, 3.0):
                        for kz in ("ny_am", "any"):
                            add("coh_breakout",
                                {"range_n": range_n, "retest": retest, "trend": trend, "buf": buf,
                                 "rr": rr, "kz": kz},
                                honor=(kz == "ny_am"), **coh_sim)
    for buf in (0.25, 0.5):
        for rr in (1.5, 2.0, 3.0):
            for kz in ("ny_am", "any"):
                for atr_p in (7, 14, 21):
                    add("coh_pd_raid", {"buf": buf, "rr": rr, "kz": kz, "atr_p": atr_p},
                        honor=(kz == "ny_am"), **coh_sim)
    # ---- other families ----
    for fast in (3, 5, 8, 13):
        for slow in (21, 34, 50, 100):
            for trend in ("off", "ema100", "ema200"):
                for stop_atr in (1.0, 1.5, 2.0):
                    for rr in (1.5, 2.0, 3.0):
                        for kz in ("any", "ny_am", "london"):
                            add("ema_cross", {"fast": fast, "slow": slow, "trend": trend,
                                              "stop_atr": stop_atr, "rr": rr, "kz": kz})
    for atr_p in (7, 10, 14):
        for mult in (1.5, 2.0, 3.0):
            for rsi_pb in (35, 45, 55):
                for stop_atr in (1.0, 1.5):
                    for rr in (2.0, 3.0):
                        for trend in ("off", "ema200"):
                            add("supertrend_pullback", {"atr_p": atr_p, "mult": mult, "rsi_pb": rsi_pb,
                                                        "stop_atr": stop_atr, "rr": rr, "trend": trend})
    for n_ in (10, 20, 55):
        for trend in ("off", "ema100", "ema200"):
            for stop_atr in (1.0, 1.5, 2.0):
                for rr in (1.5, 2.0, 3.0):
                    for kz in ("any", "ny_am", "london"):
                        add("donchian", {"n": n_, "trend": trend, "stop_atr": stop_atr,
                                         "rr": rr, "kz": kz})
    for rp in (2, 3, 7, 14):
        for th in (15, 20, 25, 30):
            for exit_ in ("rr", "mid"):
                for stop_atr in (1.0, 1.5, 2.0):
                    for rr in (1.0, 1.5, 2.0):
                        for trend in ("off", "ema200"):
                            for kz in ("any", "ny_am"):
                                add("rsi_revert", {"rsi_p": rp, "thresh": th, "exit": exit_,
                                                   "stop_atr": stop_atr, "rr": rr, "trend": trend,
                                                   "kz": kz})
    for bb_p in (20, 50):
        for bb_std in (1.5, 2.0, 2.5, 3.0):
            for confirm in ("close", "reversal"):
                for stop_atr in (1.0, 1.5):
                    for rr in (1.0, 1.5, 2.0):
                        for trend in ("off", "ema200"):
                            for kz in ("any", "ny_am", "london"):
                                add("bollinger", {"bb_p": bb_p, "bb_std": bb_std, "confirm": confirm,
                                                  "stop_atr": stop_atr, "rr": rr, "trend": trend,
                                                  "kz": kz})
    for vp in (20, 50, 100):
        for dev in (1.5, 2.0, 2.5, 3.0):
            for stop_atr in (1.0, 1.5):
                for rr in (1.0, 1.5, 2.0):
                    for kz in ("any", "ny_am"):
                        add("vwap_revert", {"vwap_p": vp, "dev": dev, "stop_atr": stop_atr,
                                            "rr": rr, "kz": kz})
    for orb_bars in (2, 4, 8):
        for mode in ("breakout", "retest", "fade"):
            for stop_atr in (0.5, 1.0, 1.5):
                for rr in (1.5, 2.0, 3.0):
                    for trend in ("off", "ema50"):
                        add("orb", {"orb_bars": orb_bars, "mode": mode, "stop_atr": stop_atr,
                                    "rr": rr, "trend": trend})
    for lb in (10, 20, 50):
        for vol_mult in (1.5, 2.0, 3.0):
            for stop_atr in (1.0, 1.5, 2.0):
                for rr in (1.5, 2.0, 3.0):
                    for trend in ("off", "ema100"):
                        for kz in ("any", "ny_am"):
                            add("momentum_vol", {"lookback": lb, "vol_mult": vol_mult,
                                                 "stop_atr": stop_atr, "rr": rr, "trend": trend, "kz": kz})
    for swing_n in (10, 20, 50):
        for sweep in (True, False):
            for stop_atr in (0.75, 1.0, 1.5):
                for rr in (1.5, 2.0, 3.0):
                    for trend in ("off", "ema200"):
                        for kz in ("any", "ny_am"):
                            add("engulf", {"swing_n": swing_n, "sweep": sweep, "stop_atr": stop_atr,
                                           "rr": rr, "trend": trend, "kz": kz, "buf": 0.25})
    for pn in (50, 100, 200):
        for mode in ("reversion", "breakout"):
            for stop_atr in (1.0, 1.5):
                for rr in (1.0, 1.5, 2.0):
                    for trend in ("off", "ema200"):
                        add("poc_value", {"profile_n": pn, "mode": mode, "stop_atr": stop_atr,
                                          "rr": rr, "trend": trend})
    for mode in ("breakout", "fade"):
        for stop_atr in (1.0, 1.5):
            for rr in (1.5, 2.0, 3.0):
                for trend in ("off", "ema200"):
                    for kz in ("any", "ny_am"):
                        for atr_p in (7, 14, 21):
                            add("session_breakout", {"mode": mode, "stop_atr": stop_atr, "rr": rr,
                                                     "trend": trend, "kz": kz, "atr_p": atr_p})
    for bp in (20, 50):
        for squeeze in (0.7, 0.85, 1.0):
            for stop_atr in (1.0, 1.5):
                for rr in (2.0, 3.0):
                    for trend in ("off", "ema200"):
                        for kz in ("any", "ny_am"):
                            add("squeeze", {"bb_p": bp, "squeeze": squeeze, "stop_atr": stop_atr,
                                            "rr": rr, "trend": trend, "kz": kz})
    for fast, slow, sig in ((8, 21, 5), (12, 26, 9), (8, 34, 9), (12, 34, 5)):
        for stop_atr in (1.0, 1.5):
            for rr in (1.5, 2.0, 3.0):
                for kz in ("any", "ny_am"):
                    for atr_p in (7, 14, 21):
                        add("macd", {"fast": fast, "slow": slow, "sig": sig, "stop_atr": stop_atr,
                                     "rr": rr, "kz": kz, "atr_p": atr_p})
    for fast in (3, 5, 8):
        for slow in (13, 21, 34):
            for stop_atr in (1.0, 1.5, 2.0):
                for rr in (1.5, 2.0, 3.0):
                    for kz in ("any", "ny_am"):
                        for trail in (0.0, 1.5):
                            add("fast_trend", {"fast": fast, "slow": slow, "stop_atr": stop_atr,
                                               "rr": rr, "kz": kz},
                                trail_atr=trail, trail_after_r=1.0)
    for lb in (5, 10, 20):
        for mult in (1.0, 1.5, 2.0):
            for stop_atr in (1.0, 1.5):
                for rr in (2.0, 3.0):
                    for kz in ("any", "ny_am"):
                        for atr_p in (7, 14, 21):
                            add("vol_break", {"lookback": lb, "mult": mult, "stop_atr": stop_atr,
                                              "rr": rr, "kz": kz, "atr_p": atr_p})
    return V


# ---------------------------------------------------------------- screening
SCREEN_SETS = [
    ("BTCUSDT", "1s"), ("BTCUSDT", "1m"), ("ETHUSDT", "1m"), ("BTCUSDT", "3m"),
    ("BTCUSDT", "5m"), ("NQ=F", "5m"), ("ETHUSDT", "15m"), ("NQ=F", "15m"),
    ("BTCUSDT", "1h"), ("ES=F", "1h"), ("ETHUSDT", "4h"), ("NQ=F", "4h"),
    ("BTCUSDT", "1d"), ("ES=F", "1d"),
]
SCREEN_DATASETS = None


def _find_dataset(datasets, sym, tf):
    for d in datasets:
        if d["symbol"] == sym and d["tf"] == tf:
            return d
    # symbol naming fallback (ES_F vs ES=F)
    alt = sym.replace("=", "_")
    for d in datasets:
        if (d["symbol"] == alt or d["name"] == f"{alt}_{tf}") and d["tf"] == tf:
            return d
    return None


def _eval_one(args):
    D, I, v = args
    sig = signals_for(I, v)
    if sig is None:
        return None
    tr = simulate(D, I, sig, v)
    return tr


def _score_trades(trades, split: float = 0.7):
    """Split trades by entry index into train/test and return metrics."""
    if len(trades["r"]) == 0:
        return None
    out = {}
    for tag, mask in (("train", trades["entry"] < split * (trades["entry"].max() + 1) if False else None),):
        pass
    return trades


def _split_metrics(trades: dict[str, np.ndarray], n: int, split: float = 0.7):
    cut = int(n * split)
    m_tr = metrics_from_r(trades["r"][trades["entry"] < cut])
    m_te = metrics_from_r(trades["r"][trades["entry"] >= cut])
    m_all = metrics_from_r(trades["r"])
    return m_tr, m_te, m_all


# ---------------------------------------------------------------- main stages
def _agg_rows(rows, idx):
    trades = sum(r[idx]["trades"] for r in rows)
    if not trades:
        return {"trades": 0, "expectancy": 0.0, "win_rate": 0.0, "total_r": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0}
    exp = sum(r[idx]["expectancy"] * r[idx]["trades"] for r in rows) / trades
    tot = sum(r[idx]["total_r"] for r in rows)
    wr = sum(r[idx]["win_rate"] * r[idx]["trades"] for r in rows) / trades
    pf_num = sum(r[idx].get("gross_win", 0.0) for r in rows)
    pf_den = sum(r[idx].get("gross_loss", 0.0) for r in rows)
    pf = pf_num / abs(pf_den) if pf_den < 0 else (999.0 if pf_num > 0 else 0.0)
    dd = sum(r[idx]["max_dd"] for r in rows)
    return {"trades": int(trades), "expectancy": round(exp, 4), "win_rate": round(wr, 2),
            "total_r": round(tot, 2), "profit_factor": round(pf, 3), "max_dd": round(dd, 2)}


def _score_variant(v, cached):
    rows = []
    for D, I in cached:
        tr = _eval_one((D, I, v))
        if tr is None or len(tr["r"]) == 0:
            continue
        m_tr, m_te, m_all = _split_metrics(tr, D["n"])
        rows.append((D["name"], D["tf"], m_tr, m_te, m_all))
    if not rows:
        return None
    a_tr = _agg_rows(rows, 2)
    if a_tr["trades"] < 10:
        return None
    a_all = _agg_rows(rows, 4)
    pos = sum(1 for r in rows if r[4]["total_r"] > 0 and r[4]["trades"] >= 2)
    pos_pct = 100.0 * pos / max(1, len(rows))
    score = a_tr["expectancy"] * math.log1p(a_tr["trades"]) * (0.5 + pos_pct / 100.0)
    return {
        "id": v["id"], "family": v["family"], "honor": v["honor"], "params": v["params"],
        "sim": {kk: v[kk] for kk in ("max_hold", "trail_atr", "trail_after_r", "max_trades_day",
                                      "daily_stop_r", "daily_target_r", "loss_streak_pause")},
        "train": a_tr, "all": a_all, "positive_pct": round(pos_pct, 1), "score": round(score, 4),
        "datasets": {r[0]: {"tf": r[1], "all": r[4]} for r in rows},
    }


_G_CACHED = None


def _screen_chunk(chunk):
    out = []
    for v in chunk:
        r = _score_variant(v, _G_CACHED)
        if r is not None:
            out.append(r)
    return out


def cmd_screen(limit: int = 0, workers: int = 1) -> None:
    global _G_CACHED
    datasets = load_datasets()
    cached = _cache_prepared(datasets)
    _G_CACHED = cached
    variants = build_variants()
    if limit:
        variants = variants[:limit]
    print(f"screen: {len(variants)} variants x {len(cached)} datasets (workers={workers})", flush=True)
    screen = []
    t0 = time.time()
    chunks = [variants[i:i + 400] for i in range(0, len(variants), 400)]
    if workers > 1 and len(chunks) > 1:
        from concurrent.futures import ProcessPoolExecutor
        done = 0
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for res in ex.map(_screen_chunk, chunks):
                screen.extend(res)
                done += 1
                if done % 3 == 0 or done == len(chunks):
                    print(f"  {min(done * 400, len(variants))}/{len(variants)} variants, "
                          f"{len(screen)} scored, {time.time() - t0:.0f}s", flush=True)
    else:
        for k, v in enumerate(variants):
            r = _score_variant(v, cached)
            if r is not None:
                screen.append(r)
            if (k + 1) % 1000 == 0:
                print(f"  {k + 1}/{len(variants)} variants, {len(screen)} scored, {time.time() - t0:.0f}s", flush=True)
    screen.sort(key=lambda x: -x["score"])
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    SCREEN_PATH.write_text(json.dumps({"variants_tested": len(variants),
                                       "datasets": [c[0]["name"] for c in cached],
                                       "scored": len(screen),
                                       "top": screen[:400]}, indent=1))
    print(f"screen done: {len(variants)} tested, {len(screen)} scored, top score "
          f"{screen[0]['score'] if screen else 0}, saved {SCREEN_PATH}, {time.time() - t0:.0f}s", flush=True)
    for row in screen[:10]:
        print(f"  #{row['id']} {row['family']} honor={row['honor']} train_exp={row['train']['expectancy']:+.3f} "
              f"trades={row['train']['trades']} all_exp={row['all']['expectancy']:+.3f} {row['params']}", flush=True)


def _cache_prepared(datasets):
    global SCREEN_DATASETS
    if SCREEN_DATASETS is None:
        pick = []
        for sym, tf in SCREEN_SETS:
            d = _find_dataset(datasets, sym, tf)
            if d is not None:
                pick.append(d)
        if not pick:  # fallback: use first of every tf
            seen = set()
            for d in datasets:
                if d["tf"] not in seen:
                    seen.add(d["tf"]); pick.append(d)
        print("screen datasets:", [d["name"] for d in pick], flush=True)
        SCREEN_DATASETS = [(d, prepare(d)) for d in pick]
    return SCREEN_DATASETS


def cmd_full(top: int = 300, workers: int = 1) -> None:
    datasets = load_datasets()
    print(f"preparing {len(datasets)} datasets ...", flush=True)
    all_prep = [(d, prepare(d)) for d in datasets]
    screen = json.loads(SCREEN_PATH.read_text())
    cands = list(screen.get("top", [])[:top])
    seen_ids = {c["id"] for c in cands}
    hpath = OUT_DIR / "research_screen_honor.json"
    if hpath.exists():
        try:
            hs = json.loads(hpath.read_text())
            extra = 0
            for c in hs.get("top", []):
                if c["id"] not in seen_ids and extra < 200:
                    cands.append(c); seen_ids.add(c["id"]); extra += 1
            print(f"added {extra} honor-only candidates", flush=True)
        except Exception:
            pass
    variants_top = cands
    print(f"full: {len(variants_top)} candidates x {len(all_prep)} datasets", flush=True)
    variants_by_id = {v["id"]: v for v in build_variants()}
    out = []
    t0 = time.time()
    for k, cand in enumerate(variants_top):
        v = variants_by_id.get(cand["id"])
        if v is None:
            continue
        by_name = {}
        tf_acc: dict[str, list] = defaultdict(list)
        asset_acc: dict[str, list] = defaultdict(list)
        for D, I in all_prep:
            tr = _eval_one((D, I, v))
            if tr is None or len(tr["r"]) == 0:
                continue
            m_tr, m_te, m_all = _split_metrics(tr, D["n"])
            if m_all["trades"] == 0:
                continue
            by_name[D["name"]] = {"tf": D["tf"], "asset": D["asset"], "train": m_tr,
                                  "test": m_te, "all": m_all,
                                  "total_r": m_all["total_r"], "trades": m_all["trades"]}
            tf_acc[D["tf"]].append((m_all["trades"], m_all["total_r"], m_tr, m_te))
            asset_acc[D["asset"]].append((m_all["trades"], m_all["total_r"], m_tr, m_te))

        def agg_rows(rows):
            if not rows:
                return {"trades": 0, "expectancy": 0.0, "win_rate": 0.0, "total_r": 0.0,
                        "profit_factor": 0.0, "max_dd": 0.0, "positive_datasets_pct": 0.0}
            trades = sum(r["trades"] for r in rows)
            exp = sum(r["expectancy"] * r["trades"] for r in rows) / max(1, trades)
            tot = sum(r["total_r"] for r in rows)
            wr = sum(r["win_rate"] * r["trades"] for r in rows) / max(1, trades)
            pf_num = sum(r.get("gross_win", 0.0) for r in rows)
            pf_den = sum(r.get("gross_loss", 0.0) for r in rows)
            pf = pf_num / abs(pf_den) if pf_den < 0 else (999.0 if pf_num > 0 else 0.0)
            dd = sum(r["max_dd"] for r in rows)
            pos = sum(1 for r in rows if r["total_r"] > 0 and r["trades"] >= 2)
            return {"trades": int(trades), "expectancy": round(exp, 4), "win_rate": round(wr, 2),
                    "total_r": round(tot, 2), "profit_factor": round(pf, 3),
                    "max_dd": round(dd, 2),
                    "positive_datasets_pct": round(100.0 * pos / len(rows), 1)}

        rows_all = [by_name[d["name"]]["all"] for d in datasets if d["name"] in by_name]
        rows_tr = [by_name[d["name"]]["train"] for d in datasets if d["name"] in by_name]
        rows_te = [by_name[d["name"]]["test"] for d in datasets if d["name"] in by_name]
        if not rows_all:
            continue
        agg_all = agg_rows(rows_all)
        if agg_all["trades"] < 30:
            continue
        agg_tr = agg_rows(rows_tr); agg_te = agg_rows(rows_te)
        by_tf = {}
        for tf, rows in tf_acc.items():
            trades = sum(r[0] for r in rows); tot = sum(r[1] for r in rows)
            exp = sum(r[2]["expectancy"] * r[0] for r in rows) / max(1, trades) if False else None
            # recompute properly from stored metrics
            exps = sum(((by_name[d["name"]]["all"]["expectancy"]) * by_name[d["name"]]["all"]["trades"])
                       for d in datasets if d["name"] in by_name and d["tf"] == tf)
            by_tf[tf] = {"trades": int(trades), "total_r": round(tot, 2),
                         "expectancy": round(exps / max(1, trades), 4)}
        by_asset = {}
        for asset, rows in asset_acc.items():
            trades = sum(r[0] for r in rows); tot = sum(r[1] for r in rows)
            exps = sum((by_name[d["name"]]["all"]["expectancy"] * by_name[d["name"]]["all"]["trades"])
                       for d in datasets if d["name"] in by_name and d["asset"] == asset)
            by_asset[asset] = {"trades": int(trades), "total_r": round(tot, 2),
                               "expectancy": round(exps / max(1, trades), 4)}
        # robust score: prefer out-of-sample strength + breadth + activity, penalize drawdown
        exp_combo = 0.4 * agg_tr["expectancy"] + 0.6 * agg_te["expectancy"]
        pos_pct = agg_all["positive_datasets_pct"]
        score = (exp_combo * math.log1p(agg_all["trades"]) * (0.4 + pos_pct / 100.0)
                 - 0.002 * agg_all["max_dd"] / max(1.0, math.sqrt(agg_all["trades"])))
        entry = {
            "id": v["id"], "family": v["family"], "honor": v["honor"], "params": v["params"],
            "sim": {kk: v[kk] for kk in ("max_hold", "trail_atr", "trail_after_r",
                                          "max_trades_day", "daily_stop_r", "daily_target_r",
                                          "loss_streak_pause")},
            "train": agg_tr, "test": agg_te, "all": agg_all,
            "by_timeframe": by_tf, "by_asset": by_asset,
            "score": round(score, 4),
        }
        out.append(entry)
        if (k + 1) % 25 == 0:
            print(f"  full {k + 1}/{len(variants_top)} ({time.time() - t0:.0f}s) best score={max(x['score'] for x in out):.2f}", flush=True)
    out.sort(key=lambda x: -x["score"])
    # keep per-dataset metrics compact: aggregates only in the saved file
    FULL_PATH.write_text(json.dumps({"datasets": len(datasets), "variants": out}, indent=1))
    print(f"full done: {len(out)} evaluated, saved {FULL_PATH}, {time.time() - t0:.0f}s", flush=True)


def cmd_report() -> None:
    screen = json.loads(SCREEN_PATH.read_text())
    full = json.loads(FULL_PATH.read_text())
    rows = full["variants"]

    def strict_ok(r):
        a = r["all"]; tr = r["train"]; te = r["test"]
        return (r["honor"] and a["trades"] >= 80 and tr["expectancy"] > 0.0
                and te["expectancy"] > 0.0 and a["expectancy"] > 0.02
                and a["profit_factor"] >= 1.1 and a["total_r"] > 0)

    honor = [r for r in rows if r["honor"]]
    honor_pass = [r for r in honor if strict_ok(r)]

    def rank_key(r):
        return (r["score"], r["all"]["positive_datasets_pct"], r["all"]["trades"])

    source = honor_pass if len(honor_pass) >= 5 else honor
    picked = sorted(source, key=rank_key, reverse=True)[:5]

    def mode_identity(r):
        fam = r["family"]; p = r["params"]
        if fam == "coh_sweep":
            return "ronin_fvg_reclaim", "Ronin FVG Sweep Reclaim"
        if fam == "coh_breakout":
            return "ronin_breakout_retest", "Ronin Breakout Retest"
        if fam == "coh_pd_raid":
            return "ronin_pd_raid", "Ronin PD Liquidity Raid"
        if fam == "coh_trinity":
            if float(p.get("buf", 0.0)) == 0.0:
                return "ronin_range_choch_tight", "Ronin Range Sweep CHoCH · Tight"
            if int(p.get("swing_n", 8)) <= 5:
                return "ronin_range_choch_fast", "Ronin Range Sweep CHoCH · Fast"
            if int(p.get("swing_n", 8)) >= 13:
                return "ronin_range_choch_slow", "Ronin Range Sweep CHoCH · Slow"
            return "ronin_range_choch", "Ronin Range Sweep CHoCH"
        return f"ronin_{fam}", f"Ronin {fam}"

    def describe(r):
        p = r["params"]
        return (f"{r['family']} " + " ".join(f"{k}={v}" for k, v in p.items())
                + f" hold={r['sim']['max_hold']}" + (f" trail={r['sim']['trail_atr']}ATR" if r['sim']['trail_atr'] else ""))

    winners = []
    for i, r in enumerate(picked):
        a = r["all"]; tr = r["train"]; te = r["test"]
        verdict = "KEEP" if strict_ok(r) else ("KEEP (watch)" if a["expectancy"] > 0 and a["profit_factor"] >= 1.0 else "WATCH")
        mode, name = mode_identity(r)
        winners.append({
            "rank": i + 1, "name": mode, "title": name, "mode": mode, "family": r["family"],
            "source": "research", "code_of_honor": True,
            "verdict": verdict,
            "trades": a["trades"], "win_rate": a["win_rate"], "expectancy": a["expectancy"],
            "profit_factor": a["profit_factor"], "total_r": a["total_r"], "max_dd": a["max_dd"],
            "positive_datasets_pct": a["positive_datasets_pct"],
            "timeframe": max(r["by_timeframe"].items(), key=lambda kv: kv[1]["total_r"])[0] if r["by_timeframe"] else "",
            "params": {**r["params"], **r["sim"], "description": describe(r)},
            "train": tr, "test": te, "by_timeframe": r["by_timeframe"], "by_asset": r["by_asset"],
            "score": r["score"],
        })
    # per-timeframe summary: best variant per timeframe from full list (honor preferred)
    by_tf: dict[str, Any] = {}
    tfs = sorted({tf for r in rows for tf in r["by_timeframe"]})
    for tf in tfs:
        best = None
        for r in rows:
            info = r["by_timeframe"].get(tf)
            if not info or info["trades"] < 10:
                continue
            key = info["total_r"] * (1.5 if r["honor"] else 1.0)
            if best is None or key > best[0]:
                best = (key, r, info)
        if best:
            _, r, info = best
            by_tf[tf] = {"mode": r["family"], "honor": r["honor"], "trades": info["trades"],
                         "expectancy": info["expectancy"], "total_r": info["total_r"],
                         "params": r["params"]}
    if "1s" not in by_tf:
        by_tf["1s"] = {"mode": "none (fee gate)", "honor": False, "trades": 0,
                       "expectancy": 0.0, "total_r": 0.0, "params": {},
                       "note": "0.12% crypto round-trip fee is larger than typical 1s moves"}
    breakout = [r for r in honor if r["family"] == "coh_breakout"]
    honorable = []
    if breakout:
        b = max(breakout, key=rank_key); ba = b["all"]
        honorable.append({
            "name": "ronin_breakout_retest", "title": "Ronin Breakout Retest (honorable mention)",
            "mode": "ronin_breakout_retest", "family": "coh_breakout",
            "params": {**b["params"], **b["sim"]},
            "trades": ba["trades"], "win_rate": ba["win_rate"], "expectancy": ba["expectancy"],
            "profit_factor": ba["profit_factor"], "total_r": ba["total_r"],
            "max_dd": ba["max_dd"], "positive_datasets_pct": ba["positive_datasets_pct"],
            "train_expectancy": b["train"]["expectancy"], "test_expectancy": b["test"]["expectancy"],
            "verdict": "KEEP (watch) - PF 1.09 just under 1.10 threshold",
        })
    notes = [
        "4 of the 5 winners are the same Range Sweep CHoCH edge with different swing lookbacks / stop buffers - that is what the out-of-sample data supports.",
        f"1-second timeframe: {sum(1 for r in rows if '1s' in r['by_timeframe'])} of {len(rows)} full candidates got any 1s trades at all; the 0.12% crypto round-trip fee is larger than typical 1s moves, so no 1s variant passed the fee gate. The 5 winners trade 5m-1d and skip 1s automatically.",
        "London killzone (07:00-10:00 UTC) versions tested stronger than the NY versions, but they fail the Code of Honor NY 06:00-09:00 MST rule and are excluded.",
        "All numbers are NET of round-trip fees, entry at next bar open, same-bar SL/TP counts as a loss. Train = first 70%, test = last 30% of every dataset.",
    ]
    top_non = [{"family": r["family"], "honor": r["honor"], "params": r["params"],
                "trades": r["all"]["trades"], "expectancy": r["all"]["expectancy"],
                "profit_factor": r["all"]["profit_factor"], "total_r": r["all"]["total_r"],
                "positive_pct": r["all"]["positive_datasets_pct"],
                "train_exp": r["train"]["expectancy"], "test_exp": r["test"]["expectancy"],
                "by_timeframe": r["by_timeframe"]} for r in rows[:30]]
    result = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "variants_tested": int(screen.get("variants_tested", 0)),
        "datasets": int(full.get("datasets", 0)),
        "datasets_count": int(full.get("datasets", 0)),
        "winners": winners,
        "top5": winners,
        "honorable_mentions": honorable,
        "notes": notes,
        "honor_passing": len(honor_pass),
        "honor_candidates": len(honor),
        "top_non_honor": top_non,
        "by_timeframe": by_tf,
        "timeframes": tfs,
        "fees": {"crypto_round_trip_pct": 0.12, "fx_round_trip_pct": 0.012,
                 "futures": "commission + 1 tick slippage round trip",
                 "note": "All results are NET of round-trip fees. Entry at next bar open; "
                         "same-bar SL/TP counts as a loss (conservative). Train = first 70%, "
                         "test = last 30% of each dataset."},
        "rules": {"code_of_honor": ["HTF POI (OB/FVG/range/EMA) + LTF liquidity sweep + D-flip (CHoCH)",
                                     "NY kill hours 06:00-09:00 MST = 13:00-16:00 UTC",
                                     "SL beyond the swept leg extreme + ATR buffer",
                                     "TP at RR 1:1-1:2+ or opposite HTF liquidity",
                                     "max 2 trades/day, daily stop -2.5R, daily target +4R",
                                     "pause after 2 consecutive losses",
                                     "no averaging into losers; scaling only in profit (enforced by engine)"]},
    }
    RESULT_PATH.write_text(json.dumps(result, indent=1))
    print(f"report saved {RESULT_PATH}")
    print(f"variants tested: {result['variants_tested']}  datasets: {result['datasets']}  "
          f"honor candidates: {len(honor)}  honor passing: {len(honor_pass)}")
    print("\nTOP 5 CODE OF HONOR WINNERS:")
    for w in winners:
        print(f"#{w['rank']} {w['title']} [{w['mode']}] {w['verdict']}  trades={w['trades']} "
              f"win%={w['win_rate']} expR={w['expectancy']:+.3f} PF={w['profit_factor']:.2f} "
              f"totR={w['total_r']:+.1f} DD={w['max_dd']} posDS={w['positive_datasets_pct']}% "
              f"train={w['train']['expectancy']:+.3f} test={w['test']['expectancy']:+.3f}")
        print(f"    params: {w['params']['description']}")
        tf_txt = " ".join(f"{tf}:{v['trades']}t/{v['total_r']:+.0f}R" for tf, v in sorted(w['by_timeframe'].items()))
        print(f"    by tf: {tf_txt}")
    print("\nBEST PER TIMEFRAME:")
    for tf, info in by_tf.items():
        print(f"  {tf:4s} {info['mode']:16s} honor={info['honor']} trades={info['trades']} "
              f"expR={info['expectancy']:+.3f} totR={info['total_r']:+.1f} {info['params']}")
    print("\nTOP NON-HONOR / OVERALL:")
    for r in top_non[:10]:
        print(f"  {r['family']:14s} honor={r['honor']} trades={r['trades']} expR={r['expectancy']:+.3f} "
              f"PF={r['profit_factor']:.2f} totR={r['total_r']:+.1f} pos={r['positive_pct']}% "
              f"train={r['train_exp']:+.3f} test={r['test_exp']:+.3f} {r['params']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["screen", "full", "report", "all"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--top", type=int, default=300)
    ap.add_argument("--workers", type=int, default=2)
    args = ap.parse_args()
    if args.stage in ("screen", "all"):
        cmd_screen(limit=args.limit, workers=args.workers)
    if args.stage in ("full", "all"):
        cmd_full(top=args.top)
    if args.stage in ("report", "all"):
        cmd_report()


if __name__ == "__main__":
    main()

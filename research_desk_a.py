#!/usr/bin/env python3
"""Desk sweep A: 8 intraday strategy families, vectorized on real cached bars.

Families (mode names):
  orb15_breakout, orb5_first_candle, pre_ny_range_fade, rsi2_15m_pullback,
  vwap_sd2_reversion, bollinger_5m_reversion, ema_stack_atr_trail, donchian20_trail

Quick run:
  python research_desk_a.py --bench 15
  python research_desk_a.py --workers 2
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import research as R  # noqa: E402

CACHE_A = Path("/tmp/desk_cache_a")
OUT = ROOT / "data" / "desk_research_a.json"
INF = 10 ** 9


# ---------------------------------------------------------------- data loading
def _load_extra() -> list[dict[str, Any]]:
    out = []
    if not CACHE_A.is_dir():
        return out
    for p in sorted(CACHE_A.glob("*.json")):
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, list) or len(raw) < 200:
            continue
        try:
            sym, tf = p.stem.rsplit("_", 1)
        except ValueError:
            continue
        if tf not in R.TF_SECONDS:
            continue
        t = np.array([b["t"] for b in raw], dtype=np.int64)
        o = np.array([b["o"] for b in raw], dtype=np.float64)
        h = np.array([b["h"] for b in raw], dtype=np.float64)
        lo = np.array([b["l"] for b in raw], dtype=np.float64)
        c = np.array([b["c"] for b in raw], dtype=np.float64)
        v = np.array([b.get("v", 1.0) or 0.0 for b in raw], dtype=np.float64)
        ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & np.isfinite(c) & (c > 0)
        if ok.sum() < 200:
            continue
        t, o, h, lo, c, v = t[ok], o[ok], h[ok], lo[ok], c[ok], v[ok]
        asset = "crypto" if sym.upper().endswith("USDT") else "crypto"
        cost_frac = R.COST_PCT.get(asset, 0.0005)
        out.append({
            "name": p.stem, "symbol": sym, "tf": tf, "asset": asset,
            "t": t, "o": o, "h": h, "l": lo, "c": c, "v": v, "n": len(c),
            "cost_frac": cost_frac, "cost_abs": 0.0, "maker_factor": R.MAKER_FACTOR.get(asset, 1.0),
            "start": int(t[0]), "end": int(t[-1]),
        })
    return out


def load_all_datasets() -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for d in R.load_datasets():
        by_name[d["name"]] = d
    for d in _load_extra():
        old = by_name.get(d["name"])
        if old is None or d["n"] > old["n"]:
            by_name[d["name"]] = d
    return list(by_name.values())


# ---------------------------------------------------------------- indicators
def prep_desk(d: dict[str, Any]) -> dict[str, Any]:
    """Extend research.prepare with ET clock, session ranges and opening ranges."""
    I = R.prepare(d)
    o, h, lo, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = d["n"]

    I["rsi"] = dict(I["rsi"])
    I["rsi"][4] = R._rsi(c, 4)
    # Extra Bollinger widths for wider tuning (derived from the existing 2-sigma base).
    try:
        for _bp in (20, 50):
            _mid, _up2, _lo2, _w4 = I["bb"][(_bp, 2.0)]
            _sd = _w4 / 4.0
            for _s in (0.5, 0.75, 1.0, 1.25, 1.75, 2.25, 2.75):
                if (_bp, _s) not in I["bb"]:
                    I["bb"][(_bp, _s)] = (_mid, _mid + _s * _sd, _mid - _s * _sd, 2.0 * _s * _sd)
    except Exception:  # noqa: BLE001
        pass
    I["ema"] = dict(I["ema"])
    I["ema"][10] = R._ema(c, 10)
    I["vwap"] = dict(I["vwap"])
    tp_ = (h + lo + c) / 3.0
    mid = pd.Series(tp_).rolling(200, min_periods=1).mean().to_numpy(dtype=np.float64)
    sd = pd.Series(tp_).rolling(200, min_periods=2).std(ddof=0).fillna(0.0).to_numpy(dtype=np.float64)
    I["vwap"][200] = (mid, sd)

    dt = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    et_min = (dt.hour * 60 + dt.minute).to_numpy(dtype=np.int32)
    et_wd = dt.day_of_week.to_numpy(dtype=np.int8)
    day_ord = pd.factorize(dt.normalize())[0].astype(np.int32)
    uniq, first_idx, counts = np.unique(day_ord, return_index=True, return_counts=True)
    starts = first_idx.astype(np.int64)
    ends = (first_idx + counts).astype(np.int64)
    day_start = np.repeat(starts, counts).astype(np.int32)
    day_end = np.repeat(ends, counts).astype(np.int32)
    idx = np.arange(n)
    eod = (idx == day_end - 1) | (et_min >= 959)
    rth = (et_wd < 5) & (et_min >= 570) & (et_min < 960)
    ny_am = (et_wd < 5) & (et_min >= 570) & (et_min < 720)
    london = (et_wd < 5) & (et_min >= 120) & (et_min < 300)
    utc_min = ((t // 60000) % 1440).astype(np.int32)
    utc_day = (t // 86400000).astype(np.int64)
    I.update({
        "et_min": et_min, "et_wd": et_wd, "et_day": day_ord, "day_start": day_start,
        "day_end": day_end, "eod": eod, "rth": rth, "ny_am": ny_am, "london": london,
        "utc_min": utc_min, "utc_day": utc_day,
    })

    # Pullback-touch masks for EMA stack family.
    touch_long: dict[int, np.ndarray] = {}
    touch_short: dict[int, np.ndarray] = {}
    for p in (10, 20, 30):
        em = I["ema"][p]
        touch_long[p] = R._rolling_any(lo <= em, 5)
        touch_short[p] = R._rolling_any(h >= em, 5)
    I["touch_long"] = touch_long
    I["touch_short"] = touch_short

    # Opening range high/low for 5/10/15/20/30 minutes from 09:30 ET.
    has_rth = bool(rth.any())
    orb: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    if has_rth:
        for rm in (5, 10, 15, 20, 30):
            hi_arr = np.full(n, np.nan)
            lo_arr = np.full(n, np.nan)
            ready = np.zeros(n, bool)
            wend = 570 + rm
            for s, e in zip(starts, ends):
                s = int(s)
                e = int(e)
                m = et_min[s:e]
                w = (m >= 570) & (m < wend)
                if not w.any():
                    continue
                hi_arr[s:e] = float(np.nanmax(h[s:e][w]))
                lo_arr[s:e] = float(np.nanmin(lo[s:e][w]))
                ready[s:e] = (m >= wend) & (m < 960) & (et_wd[s:e] < 5)
            orb[rm] = (lo_arr, hi_arr, ready)
    else:
        for rm in (5, 10, 15, 20, 30):
            orb[rm] = (np.full(n, np.nan), np.full(n, np.nan), np.zeros(n, bool))
    I["orb"] = orb

    # First-candle breakout data for 5/10/15 minutes from first RTH bar.
    fc: dict[int, dict[str, np.ndarray]] = {}
    if has_rth:
        for fm in (5, 10, 15):
            fc_hi = np.full(n, np.nan)
            fc_lo = np.full(n, np.nan)
            fc_dir = np.zeros(n, np.int8)
            fc_last = np.full(n, -1, dtype=np.int32)
            fc_after = np.zeros(n, bool)
            for s, e in zip(starts, ends):
                s = int(s)
                e = int(e)
                m = et_min[s:e]
                wd = et_wd[s:e]
                cand = np.flatnonzero((m >= 570) & (m < 960) & (wd < 5))
                if len(cand) == 0:
                    continue
                j0 = s + int(cand[0])
                start_min = int(et_min[j0])
                wend = start_min + fm
                win = np.flatnonzero((np.arange(s, e) >= j0) & (et_min[s:e] < wend) & (et_min[s:e] >= 570))
                if len(win) == 0:
                    continue
                last_j = s + int(win[-1])
                first_j = s + int(win[0])
                fc_hi[s:e] = float(np.nanmax(h[first_j:last_j + 1]))
                fc_lo[s:e] = float(np.nanmin(lo[first_j:last_j + 1]))
                cl = float(c[last_j])
                op = float(o[first_j])
                fc_dir[s:e] = 1 if cl > op else (-1 if cl < op else 0)
                fc_last[s:e] = last_j
                fc_after[s:e] = np.arange(s, e) > last_j
            fc[fm] = {"hi": fc_hi, "lo": fc_lo, "dir": fc_dir, "last": fc_last, "after": fc_after}
    else:
        for fm in (5, 10, 15):
            fc[fm] = {
                "hi": np.full(n, np.nan), "lo": np.full(n, np.nan),
                "dir": np.zeros(n, np.int8), "last": np.full(n, -1, dtype=np.int32),
                "after": np.zeros(n, bool),
            }
    I["fc"] = fc

    # Pre-NY range high/low over UTC bars before 13:00/13:25/13:30 UTC.
    preny: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for re_min in (780, 805, 810):
        hi_arr = np.full(n, np.nan)
        lo_arr = np.full(n, np.nan)
        uq, fidx, cnt = np.unique(utc_day, return_index=True, return_counts=True)
        for s, e in zip(fidx, fidx + cnt):
            s = int(s)
            e = int(e)
            m = utc_min[s:e]
            w = m < re_min
            if not w.any():
                continue
            hi_arr[s:e] = float(np.nanmax(h[s:e][w]))
            lo_arr[s:e] = float(np.nanmin(lo[s:e][w]))
        preny[re_min] = (lo_arr, hi_arr)
    I["preny"] = preny

    # Causal entry-filter features (all use only data available at the signal close).
    atr14 = I["atr"][14]
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = atr14 / np.maximum(c, 1e-12)
        med = pd.Series(rel).rolling(120, min_periods=20).median().to_numpy(dtype=np.float64)
        I["vol_ratio"] = rel / np.maximum(med, 1e-12)
        ema50 = I["ema"][50]
        ema200 = I["ema"][200]
        prev_c = R._shift(c, 1, fill=np.nan)
        I["trend_spread"] = (ema50 - ema200) / np.maximum(atr14, 1e-12)
        I["ema_slope"] = (ema50 - R._shift(ema50, 10, fill=np.nan)) / np.maximum(atr14, 1e-12)
        I["ema_dist"] = (c - ema50) / np.maximum(atr14, 1e-12)
        I["ret1"] = (c - prev_c) / np.maximum(atr14, 1e-12)
        I["ret3"] = (c - R._shift(c, 3, fill=np.nan)) / np.maximum(atr14, 1e-12)
        I["ret5"] = (c - R._shift(c, 5, fill=np.nan)) / np.maximum(atr14, 1e-12)
        # Bollinger-width regime feature (standard 20/2 band, causal rolling median).
        try:
            _bw = I["bb"][(20, 2.0)][3] / np.maximum(atr14, 1e-12)
            _bwmed = pd.Series(_bw).rolling(120, min_periods=20).median().to_numpy(dtype=np.float64)
            I["bb_width"] = _bw
            I["bb_width_ratio"] = _bw / np.maximum(_bwmed, 1e-12)
        except Exception:  # noqa: BLE001
            pass
    return I


# ---------------------------------------------------------------- helpers
def _trend_warmup(trend: str) -> int:
    s = str(trend or "off")
    if s == "off":
        return 0
    digits = "".join(ch for ch in s if ch.isdigit())
    return int(digits) + 5 if digits else 0


def _day_mask(I: dict[str, Any], day: str) -> np.ndarray:
    wd = I["et_wd"]
    if day == "skip_mon":
        return wd != 0
    if day == "skip_tue":
        return wd != 1
    if day == "skip_wed":
        return wd != 2
    if day == "skip_thu":
        return wd != 3
    if day == "skip_fri":
        return wd != 4
    return np.ones(len(wd), bool)


def _session_mask(I: dict[str, Any], name: str) -> np.ndarray:
    if name == "ny_am":
        return I["ny_am"]
    if name == "london":
        return I["london"]
    return np.ones(len(I["c"]), bool)


def _none_stop(n: int) -> np.ndarray:
    return np.full(n, np.nan)


def _entry_filters(entry: np.ndarray, side: np.ndarray, I: dict[str, Any],
                   p: dict[str, Any], ext: np.ndarray | None = None) -> np.ndarray:
    """Optional causal entry filters. Missing params change nothing."""
    keep = np.ones(len(entry), bool)
    if not bool(entry.any()):
        return keep
    n = len(entry)
    sd = np.asarray(side, dtype=float)

    def sym(key: str, vals: np.ndarray, *, mirror: bool = True) -> np.ndarray:
        v = np.asarray(vals, dtype=float)
        ok = np.isfinite(v)
        lo = p.get(key + "_min")
        hi = p.get(key + "_max")
        if lo is not None:
            lo = float(lo)
            if mirror:
                ok &= np.where(sd > 0, v >= lo, np.where(sd < 0, v <= -lo, False))
            else:
                ok &= v >= lo
        if hi is not None:
            hi = float(hi)
            if mirror:
                ok &= np.where(sd > 0, v <= hi, np.where(sd < 0, v >= -hi, False))
            else:
                ok &= v <= hi
        return ok

    if any(k in p for k in ("vol_ratio_min", "vol_ratio_max")):
        keep &= sym("vol_ratio", I.get("vol_ratio", np.full(n, np.nan)), mirror=False)
    if any(k in p for k in ("trend_spread_min", "trend_spread_max")):
        keep &= sym("trend_spread", I.get("trend_spread", np.full(n, np.nan)))
    if any(k in p for k in ("ema_slope_min", "ema_slope_max")):
        keep &= sym("ema_slope", I.get("ema_slope", np.full(n, np.nan)))
    for fk in ("ret1", "ret3", "ret5", "ema_dist"):
        if any(k in p for k in (fk + "_min", fk + "_max")):
            keep &= sym(fk, I.get(fk, np.full(n, np.nan)), mirror=True)
    for fk in ("bb_width", "bb_width_ratio"):
        if any(k in p for k in (fk + "_min", fk + "_max")):
            keep &= sym(fk, I.get(fk, np.full(n, np.nan)), mirror=False)
    o_, h_, l_, c_ = I["o"], I["h"], I["l"], I["c"]
    atr_ = np.maximum(I["atr"][14], 1e-12)
    if any(k in p for k in ("body_min", "body_max")):
        body = sd * (c_ - o_) / atr_
        keep &= sym("body", body)
    if any(k in p for k in ("bar_close_min", "bar_close_max")):
        spread = np.maximum(h_ - l_, 1e-12)
        cpos = np.where(sd > 0, (c_ - l_) / spread, np.where(sd < 0, (h_ - c_) / spread, np.nan))
        if "bar_close_min" in p:
            keep &= np.isfinite(cpos) & (cpos >= float(p["bar_close_min"]))
        if "bar_close_max" in p:
            keep &= np.isfinite(cpos) & (cpos <= float(p["bar_close_max"]))
    if any(k in p for k in ("wick_min", "wick_max")):
        wick = np.where(sd > 0, (np.minimum(o_, c_) - l_) / atr_,
                        np.where(sd < 0, (h_ - np.maximum(o_, c_)) / atr_, np.nan))
        if "wick_min" in p:
            keep &= np.isfinite(wick) & (wick >= float(p["wick_min"]))
        if "wick_max" in p:
            keep &= np.isfinite(wick) & (wick <= float(p["wick_max"]))
    if any(k in p for k in ("rsi_min", "rsi_max")):
        rsi = I["rsi"][14]
        if "rsi_min" in p:
            mn = float(p["rsi_min"])
            keep &= np.where(sd > 0, rsi >= mn, np.where(sd < 0, rsi <= 100.0 - mn, False))
        if "rsi_max" in p:
            mx = float(p["rsi_max"])
            keep &= np.where(sd > 0, rsi <= mx, np.where(sd < 0, rsi >= 100.0 - mx, False))
    if ext is not None and any(k in p for k in ("ext_min", "ext_max")):
        keep &= sym("ext", np.where(sd > 0, ext, np.where(sd < 0, ext, np.nan)), mirror=False)
    if p.get("et_min_min") is not None:
        keep &= I["et_min"] >= int(p["et_min_min"])
    if p.get("et_min_max") is not None:
        keep &= I["et_min"] <= int(p["et_min_max"])
    if p.get("weekdays") is not None:
        wd = p["weekdays"]
        if isinstance(wd, str):
            wd = [int(x) for x in wd.split(",") if x.strip() != ""]
        keep &= np.isin(I["et_wd"], [int(x) for x in wd])
    return keep


# ---------------------------------------------------------------- signals
def _build_signals_raw(fam: str, D: dict[str, Any], I: dict[str, Any], p: dict[str, Any]):
    n = D["n"]
    o, h, lo, c = D["o"], D["h"], D["l"], D["c"]
    atr14 = I["atr"][14]
    entry = np.zeros(n, bool)
    side = np.zeros(n, np.int8)
    stop = _none_stop(n)
    tp = _none_stop(n)
    risk_arr = None
    cfg: dict[str, Any] = {"tp_mode": "none", "rr": 0.0, "max_hold": 120, "warmup": 60,
                           "max_trades_day": 0, "trail_atr": 0.0, "trail_after_r": 1.0,
                           "atr_ref": atr14}

    if fam == "orb15_breakout":
        rm = int(p["range_min"])
        lo_r, hi_r, ready = I["orb"][rm]
        trend = p["trend"]
        trend_l = R._trend_mask(I, trend, True)
        trend_s = R._trend_mask(I, trend, False)
        buf = float(p.get("buf", 0.0)) * atr14
        both = ready & (h > hi_r) & (lo < lo_r)
        long_m = ready & (c > hi_r + buf) & trend_l & ~both
        short_m = ready & (c < lo_r - buf) & trend_s & ~both
        dm = _day_mask(I, p["day"])
        cutoff = int(p["cutoff"])
        long_m &= dm & (I["et_min"] < cutoff)
        short_m &= dm & (I["et_min"] < cutoff)
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        if any(k in p for k in ("ext_min", "ext_max")):
            ext_arr = np.where(long_m, (c - hi_r) / np.maximum(atr14, 1e-12),
                               np.where(short_m, (lo_r - c) / np.maximum(atr14, 1e-12), np.nan))
            keep = _entry_filters(long_m | short_m, np.where(long_m, 1, np.where(short_m, -1, 0)), I, p, ext_arr)
            long_m &= keep
            short_m &= keep
        sm = p["stop_mode"]
        if sm == "range":
            stop[long_m] = lo_r[long_m]
            stop[short_m] = hi_r[short_m]
        else:
            mult = float(str(sm).replace("atr", "") or 1.0)
            stop[long_m] = c[long_m] - mult * atr14[long_m]
            stop[short_m] = c[short_m] + mult * atr14[short_m]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        rr = p["rr"]
        if rr == "eod":
            cfg["time_exit"] = I["eod"]
        else:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(rr)
        cfg.update({
            "max_hold": 100, "max_trades_day": 1,
            "trail_atr": float(p["trail"]), "trail_after_r": 1.0 if float(p["trail"]) > 0 else 0.0,
            "warmup": max(rm + 3, 60, _trend_warmup(trend)),
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "orb5_first_candle":
        fm = int(p["first_min"])
        f = I["fc"][fm]
        fhi, flo, fdir, flast = f["hi"], f["lo"], f["dir"], f["last"]
        trend = p["trend"]
        trend_l = R._trend_mask(I, trend, True)
        trend_s = R._trend_mask(I, trend, False)
        dm = _day_mask(I, p["day"])
        cutoff = int(p["cutoff"])
        buf = float(p["stop_buf"]) * atr14
        if p["entry_mode"] == "next_open":
            at_last = (np.arange(n) == flast)
            long_m = at_last & (fdir > 0) & trend_l & dm & (I["et_min"] < cutoff)
            short_m = at_last & (fdir < 0) & trend_s & dm & (I["et_min"] < cutoff)
        else:
            after = f["after"]
            long_m = after & (fdir > 0) & (c > fhi + buf) & trend_l & dm & (I["et_min"] < cutoff)
            short_m = after & (fdir < 0) & (c < flo - buf) & trend_s & dm & (I["et_min"] < cutoff)
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        if any(k in p for k in ("ext_min", "ext_max")):
            ext_arr = np.where(long_m, (c - fhi) / np.maximum(atr14, 1e-12),
                               np.where(short_m, (flo - c) / np.maximum(atr14, 1e-12), np.nan))
            keep = _entry_filters(long_m | short_m, np.where(long_m, 1, np.where(short_m, -1, 0)), I, p, ext_arr)
            long_m &= keep
            short_m &= keep
        if p["stop_mode"] == "candle":
            stop[long_m] = flo[long_m]
            stop[short_m] = fhi[short_m]
        else:
            mult = float(str(p["stop_mode"]).replace("atr", "") or 1.0)
            stop[long_m] = c[long_m] - mult * atr14[long_m]
            stop[short_m] = c[short_m] + mult * atr14[short_m]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        if p["rr"] == "eod":
            cfg["time_exit"] = I["eod"]
        else:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(p["rr"])
        cfg.update({
            "max_hold": 100, "max_trades_day": 1,
            "warmup": max(fm + 3, 60, _trend_warmup(trend)),
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "pre_ny_range_fade":
        re_min = int(p["range_end"])
        lo_r, hi_r = I["preny"][re_min]
        start_min = int(p["entry_start"])
        end_min = int(p["win_end"])
        rng_ = hi_r - lo_r
        in_win = (I["utc_min"] >= start_min) & (I["utc_min"] < end_min) & np.isfinite(hi_r)
        in_win &= I["et_wd"] < 5
        long_m = in_win & (lo < lo_r) & (c > lo_r)
        short_m = in_win & (h > hi_r) & (c < hi_r)
        trend = p["trend"]
        if trend != "off":
            trend_l = R._trend_mask(I, trend, True)
            trend_s = R._trend_mask(I, trend, False)
            long_m &= trend_l
            short_m &= trend_s
        dm = _day_mask(I, p["day"])
        long_m &= dm
        short_m &= dm
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        if any(k in p for k in ("ext_min", "ext_max")):
            ext_arr = np.where(long_m, (lo_r - lo) / np.maximum(atr14, 1e-12),
                               np.where(short_m, (h - hi_r) / np.maximum(atr14, 1e-12), np.nan))
            keep = _entry_filters(long_m | short_m, np.where(long_m, 1, np.where(short_m, -1, 0)), I, p, ext_arr)
            long_m &= keep
            short_m &= keep
        sf = float(p["stop_fib"])
        tf = float(p["target_fib"])
        long_ok = np.isfinite(lo_r) & (rng_ > 0)
        short_ok = np.isfinite(hi_r) & (rng_ > 0)
        stop[long_m & long_ok] = lo_r[long_m & long_ok] - sf * rng_[long_m & long_ok]
        stop[short_m & short_ok] = hi_r[short_m & short_ok] + sf * rng_[short_m & short_ok]
        tp[long_m & long_ok] = lo_r[long_m & long_ok] + tf * rng_[long_m & long_ok]
        tp[short_m & short_ok] = hi_r[short_m & short_ok] - tf * rng_[short_m & short_ok]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        cfg.update({
            "tp_mode": "price", "time_exit": I["utc_min"] >= end_min,
            "max_hold": 240, "max_trades_day": 1,
            "warmup": max(60, _trend_warmup(trend)),
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "rsi2_15m_pullback":
        rp = int(p["rsi_p"])
        rsi = I["rsi"][rp]
        th = float(p["entry_th"])
        exit_th = float(p["exit_th"])
        trend = p["trend"]
        trend_l = R._trend_mask(I, trend, True)
        trend_s = R._trend_mask(I, trend, False)
        day_m = _day_mask(I, p["day"])
        long_m = I["rth"] & (I["et_min"] < 930) & (rsi < th) & trend_l & day_m
        short_m = np.zeros(n, bool)
        if p.get("side", "long") == "both":
            short_m = I["rth"] & (I["et_min"] < 930) & (rsi > 100.0 - th) & trend_s & day_m
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        sa = float(p["stop_atr"])
        if sa > 0:
            stop[long_m] = c[long_m] - sa * atr14[long_m]
            stop[short_m] = c[short_m] + sa * atr14[short_m]
        else:
            risk_arr = np.full(n, np.nan)
            risk_arr[entry] = 1.5 * atr14[entry]
        cfg.update({
            "tp_mode": "none", "exit_long": rsi > exit_th, "exit_short": rsi < 100.0 - exit_th,
            "time_exit": (I["et_min"] >= 945) | I["eod"],
            "max_hold": int(p.get("max_hold", 32)), "max_trades_day": 0,
            "warmup": max(rp + 6, 60, _trend_warmup(trend)),
        })
        rr_ = p.get("rr")
        if rr_ is not None and float(rr_) > 0:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(rr_)
        tr_atr = float(p.get("trail_atr", 0.0) or 0.0)
        if tr_atr > 0:
            cfg["trail_atr"] = tr_atr
            cfg["trail_after_r"] = float(p.get("trail_after", 1.0) or 0.0)
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "vwap_sd2_reversion":
        vp = int(p["vp"])
        dev = float(p["dev"])
        mean, sd = I["vwap"][vp]
        z = (c - mean) / np.maximum(sd, 1e-12)
        rsi14 = I["rsi"][14]
        hist = I["macd"][(12, 26, 9)][2]
        prev_c = R._shift(c, 1, fill=c[0])
        prev_hist = R._shift(hist, 1, fill=hist[0])
        if p["confirm"] == "close_up":
            conf_l = c > prev_c
            conf_s = c < prev_c
        else:
            conf_l = (rsi14 > 30) & (hist > prev_hist) & (hist > 0)
            conf_s = (rsi14 < 70) & (hist < prev_hist) & (hist < 0)
        sess = _session_mask(I, p["session"])
        long_m = (z < -dev) & conf_l & sess
        short_m = (z > dev) & conf_s & sess if p["side"] == "both" else np.zeros(n, bool)
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        if p.get("dev_max") is not None:
            dmx = float(p["dev_max"])
            long_m &= z >= -dmx
            short_m &= z <= dmx
        sa = float(p["stop_atr"])
        stop[long_m] = c[long_m] - sa * atr14[long_m]
        stop[short_m] = c[short_m] + sa * atr14[short_m]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        if p["target"] == "mean":
            cfg["exit_long"] = c > mean
            cfg["exit_short"] = c < mean
        else:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(p.get("rr") or (str(p["target"]).replace("rr", "") or 2.0))
        cfg.update({
            "max_hold": int(p.get("max_hold", 24)), "max_trades_day": 0,
            "warmup": max(vp + 6, 60),
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "bollinger_5m_reversion":
        bp = int(p["bb_p"])
        bs = float(p["bb_std"])
        mid, up, lower, _width = I["bb"][(bp, bs)]
        prev_c = R._shift(c, 1, fill=c[0])
        rsi14 = I["rsi"][14]
        conf = p["confirm"]
        if conf == "close":
            buy = c < lower
            short_buy = c > up
        elif conf == "rsi":
            buy = (c < lower) & (rsi14 < 35)
            short_buy = (c > up) & (rsi14 > 65)
        elif conf == "engulf":
            buy = (c < lower) & (c > o) & (c > prev_c)
            short_buy = (c > up) & (c < o) & (c < prev_c)
        else:
            buy = (lo < lower) & (c > prev_c)
            short_buy = (h > up) & (c < prev_c)
        trend = p["trend"]
        trend_l = R._trend_mask(I, trend, True)
        trend_s = R._trend_mask(I, trend, False)
        sess = _session_mask(I, p["session"])
        dm = _day_mask(I, p["day"])
        side_mode = p.get("side", "long")
        if side_mode in ("both", "short"):
            short_m = short_buy & trend_s & sess & dm
        else:
            short_m = np.zeros(n, bool)
        if side_mode == "short":
            long_m = np.zeros(n, bool)
        else:
            long_m = buy & trend_l & sess & dm
        if any(k in p for k in ("ext_min", "ext_max")):
            ext_arr = np.where(long_m, (lower - c) / np.maximum(atr14, 1e-12),
                               np.where(short_m, (c - up) / np.maximum(atr14, 1e-12), np.nan))
            keep = _entry_filters(long_m | short_m, np.where(long_m, 1, np.where(short_m, -1, 0)), I, p, ext_arr)
            long_m &= keep
            short_m &= keep
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        sa = float(p["stop_atr"])
        if sa > 0:
            stop[long_m] = c[long_m] - sa * atr14[long_m]
            stop[short_m] = c[short_m] + sa * atr14[short_m]
        else:
            risk_arr = np.full(n, np.nan)
            risk_arr[entry] = 2.0 * atr14[entry]
        if p["exit"] == "mid":
            cfg["exit_long"] = c > mid
            cfg["exit_short"] = c < mid
        elif p["exit"] == "opposite":
            cfg["exit_long"] = c > up
            cfg["exit_short"] = c < lower
        else:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(p.get("rr") or (str(p["exit"]).replace("rr", "") or 2.0))
        tr_atr = float(p.get("trail_atr", 0.0) or 0.0)
        if tr_atr > 0:
            cfg["trail_atr"] = tr_atr
            cfg["trail_after_r"] = float(p.get("trail_after", 1.0) or 0.0)
        cfg.update({
            "max_hold": int(p.get("max_hold", 48)), "max_trades_day": 0,
            "warmup": max(bp + 6, 60, _trend_warmup(trend)),
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "ema_stack_atr_trail":
        ef = int(p["ema_fast"])
        em_ = int(p["ema_mid"])
        ema_f = I["ema"][ef]
        ema_m = I["ema"][em_]
        ema_s = I["ema"][200]
        sess = _session_mask(I, p["session"])
        up = (
            (c > ema_s) & (ema_m > ema_s) & (ema_s > R._shift(ema_s, 5, fill=ema_s[0]))
            & I["touch_long"][ef] & (c > ema_f) & (c > I["sh1"])
        )
        dn = (
            (c < ema_s) & (ema_m < ema_s) & (ema_s < R._shift(ema_s, 5, fill=ema_s[0]))
            & I["touch_short"][ef] & (c < ema_f) & (c < I["sl1"])
        )
        long_m = up & sess
        short_m = dn & sess
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        sa = float(p["stop_atr"])
        stop[long_m] = c[long_m] - sa * atr14[long_m]
        stop[short_m] = c[short_m] + sa * atr14[short_m]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        if p["target"] != "none":
            cfg["tp_mode"] = "rr"
            tgt_s = str(p["target"]).upper().replace("R", "")
            cfg["rr"] = float(p.get("rr") or (tgt_s if tgt_s else 3.0))
        cfg.update({
            "max_hold": int(p.get("max_hold", 96)), "max_trades_day": 0,
            "trail_atr": float(p.get("trail_atr", 0.0)),
            "trail_after_r": float(p.get("trail_after", 0.0)),
            "warmup": 210,
        })
        return entry, side, stop, tp, risk_arr, cfg

    if fam == "donchian20_trail":
        n_ = int(p["n"])
        mn = int(p["exit_n"])
        lo_n, hi_n = I["donch"][n_]
        lo_m, hi_m = I["donch"][mn]
        trend = p["trend"]
        trend_l = R._trend_mask(I, trend, True)
        trend_s = R._trend_mask(I, trend, False)
        sess = _session_mask(I, p["session"])
        buf = float(p["buffer"]) * atr14
        long_m = (c > hi_n + buf) & trend_l & sess
        short_m = (c < lo_n - buf) & trend_s & sess
        clash = long_m & short_m
        long_m &= ~clash
        short_m &= ~clash
        sm = p["stop_mode"]
        if sm == "channel":
            stop[long_m] = lo_m[long_m]
            stop[short_m] = hi_m[short_m]
        else:
            mult = float(str(sm).replace("atr", "") or 1.0)
            stop[long_m] = c[long_m] - mult * atr14[long_m]
            stop[short_m] = c[short_m] + mult * atr14[short_m]
        side[long_m] = 1
        side[short_m] = -1
        entry = long_m | short_m
        if any(k in p for k in ("ext_min", "ext_max")):
            ext_arr = np.where(long_m, (c - hi_n) / np.maximum(atr14, 1e-12),
                               np.where(short_m, (lo_n - c) / np.maximum(atr14, 1e-12), np.nan))
            keep = _entry_filters(entry, side, I, p, ext_arr)
            long_m &= keep
            short_m &= keep
            entry = long_m | short_m
            side = np.where(entry, side, 0).astype(np.int8)
        cfg["exit_long"] = c < lo_m
        cfg["exit_short"] = c > hi_m
        if float(p.get("rr", 0.0) or 0.0) > 0:
            cfg["tp_mode"] = "rr"
            cfg["rr"] = float(p["rr"])
        if p["eod"]:
            cfg["time_exit"] = I["eod"]
        cfg.update({
            "max_hold": int(p.get("max_hold", 96)), "max_trades_day": 0,
            "warmup": max(n_, mn, 60) + 2 + _trend_warmup(trend),
        })
        return entry, side, stop, tp, risk_arr, cfg

    raise ValueError(f"unknown family {fam}")


def build_signals(fam: str, D: dict[str, Any], I: dict[str, Any], p: dict[str, Any]):
    """Raw strategy signals plus optional causal generic entry filters."""
    entry, side, stop, tp, risk_arr, cfg = _build_signals_raw(fam, D, I, p)
    if any(k in p for k in ("vol_ratio_min", "vol_ratio_max", "trend_spread_min",
                            "trend_spread_max", "ema_slope_min", "ema_slope_max",
                            "ret1_min", "ret1_max", "ret3_min", "ret3_max",
                            "ret5_min", "ret5_max", "ema_dist_min", "ema_dist_max",
                            "bb_width_min", "bb_width_max", "bb_width_ratio_min", "bb_width_ratio_max",
                            "body_min", "body_max", "bar_close_min", "bar_close_max",
                            "wick_min", "wick_max",
                            "rsi_min", "rsi_max", "et_min_min", "et_min_max", "weekdays")):
        keep = _entry_filters(entry, side, I, p)
        if not keep.all():
            entry = entry & keep
            side = np.where(entry, side, 0).astype(np.int8)
    return entry, side, stop, tp, risk_arr, cfg


# ---------------------------------------------------------------- simulation
def simulate_variant(
    D: dict[str, Any], I: dict[str, Any], entry: np.ndarray, side: np.ndarray,
    stop: np.ndarray, tp: np.ndarray, risk_arr: np.ndarray | None, cfg: dict[str, Any],
) -> dict[str, np.ndarray]:
    n = D["n"]
    o, h, lo, c = D["o"], D["h"], D["l"], D["c"]
    idxs = np.flatnonzero(entry)
    empty = {
        "entry": np.empty(0, np.int64), "exit": np.empty(0, np.int64),
        "r": np.empty(0, float), "raw": np.empty(0, float),
        "cost": np.empty(0, float), "side": np.empty(0, np.int8),
    }
    if len(idxs) == 0:
        return empty
    warmup = int(cfg.get("warmup", 0))
    max_hold = int(cfg.get("max_hold", 120))
    trail_atr = float(cfg.get("trail_atr", 0.0) or 0.0)
    trail_after = float(cfg.get("trail_after_r", 1.0) or 0.0)
    be_at = float(cfg.get("be_at_r", 0.0) or 0.0)
    tp_mode = cfg.get("tp_mode", "none")
    rr = float(cfg.get("rr", 0.0) or 0.0)
    time_exit = cfg.get("time_exit")
    exit_long = cfg.get("exit_long")
    exit_short = cfg.get("exit_short")
    atr_ref = cfg.get("atr_ref")
    mtd = int(cfg.get("max_trades_day", 0) or 0)
    day_arr = I["et_day"]
    cost_frac = D["cost_frac"]
    cost_abs = D["cost_abs"]
    min_fee_gate = 1.5

    out_e: list[int] = []
    out_x: list[int] = []
    out_r: list[float] = []
    out_raw: list[float] = []
    out_cost: list[float] = []
    out_side: list[int] = []
    last_exit = -1
    day_count: dict[int, int] = {}

    for i in idxs:
        i = int(i)
        if i < warmup or i + 1 >= n:
            continue
        if i + 1 <= last_exit:
            continue
        s = int(side[i])
        if s == 0:
            continue
        e = float(o[i + 1])
        if not math.isfinite(e) or e <= 0:
            continue
        dex = int(day_arr[i + 1])
        if mtd and day_count.get(dex, 0) >= mtd:
            continue
        sl0 = float(stop[i]) if stop is not None else math.nan
        has_stop = math.isfinite(sl0)
        if has_stop:
            if s * (e - sl0) <= 0:
                continue
            rk = abs(e - sl0)
        elif risk_arr is not None and math.isfinite(float(risk_arr[i])):
            rk = float(risk_arr[i])
        else:
            continue
        if not math.isfinite(rk) or rk <= 0 or rk > e * 0.25:
            continue
        tp_price = math.nan
        if tp_mode == "rr" and rr > 0:
            tp_price = e + s * rr * rk
        elif tp_mode == "price" and tp is not None and math.isfinite(float(tp[i])):
            cand = float(tp[i])
            if s * (cand - e) > 0:
                tp_price = cand
        cost = cost_abs if cost_abs > 0 else cost_frac * e
        if math.isfinite(tp_price):
            if abs(tp_price - e) < min_fee_gate * cost:
                continue
        elif rk < min_fee_gate * cost:
            continue

        start = i + 1
        end = n - 1 if max_hold <= 0 else min(start + max_hold, n - 1)
        exit_j = end
        exit_price = float(c[end])
        reason = "time"

        if trail_atr > 0 or be_at > 0:
            sl_cur = sl0 if has_stop else math.nan
            stop_on = has_stop
            best_px = e
            active = trail_after <= 0
            hit = False
            atr_v = float(atr_ref[i]) if atr_ref is not None else 0.0
            for j in range(start, end + 1):
                if stop_on:
                    if s > 0 and lo[j] <= sl_cur:
                        exit_price = float(o[j]) if o[j] < sl_cur else float(sl_cur)
                        exit_j = j
                        reason = "stop"
                        hit = True
                        break
                    if s < 0 and h[j] >= sl_cur:
                        exit_price = float(o[j]) if o[j] > sl_cur else float(sl_cur)
                        exit_j = j
                        reason = "stop"
                        hit = True
                        break
                if math.isfinite(tp_price):
                    if (s > 0 and h[j] >= tp_price) or (s < 0 and lo[j] <= tp_price):
                        exit_price = tp_price
                        exit_j = j
                        reason = "tp"
                        hit = True
                        break
                ex = False
                if time_exit is not None and bool(time_exit[j]):
                    ex = True
                if exit_long is not None and s > 0 and bool(exit_long[j]):
                    ex = True
                if exit_short is not None and s < 0 and bool(exit_short[j]):
                    ex = True
                if ex:
                    exit_price = float(c[j])
                    exit_j = j
                    reason = "exit"
                    hit = True
                    break
                if s > 0:
                    if h[j] > best_px:
                        best_px = float(h[j])
                    if be_at > 0 and best_px >= e + be_at * rk:
                        if not stop_on or sl_cur < e:
                            sl_cur = e
                            stop_on = True
                    if trail_atr > 0:
                        if not active and best_px >= e + trail_after * rk:
                            active = True
                        if active:
                            cand = best_px - trail_atr * atr_v
                            if stop_on:
                                if cand > sl_cur:
                                    sl_cur = cand
                            else:
                                sl_cur = cand
                                stop_on = True
                else:
                    if lo[j] < best_px:
                        best_px = float(lo[j])
                    if be_at > 0 and best_px <= e - be_at * rk:
                        if not stop_on or sl_cur > e:
                            sl_cur = e
                            stop_on = True
                    if trail_atr > 0:
                        if not active and best_px <= e - trail_after * rk:
                            active = True
                        if active:
                            cand = best_px + trail_atr * atr_v
                            if stop_on:
                                if cand < sl_cur:
                                    sl_cur = cand
                            else:
                                sl_cur = cand
                                stop_on = True
            if not hit:
                exit_price = float(c[end])
                exit_j = end
                reason = "time"
        else:
            seg_l = lo[start:end + 1]
            seg_h = h[start:end + 1]
            best = INF
            kind = "end"
            if has_stop:
                st_hit = (seg_l <= sl0) if s > 0 else (seg_h >= sl0)
                if st_hit.any():
                    best = int(np.argmax(st_hit))
                    kind = "stop"
            if math.isfinite(tp_price):
                tp_hit = (seg_h >= tp_price) if s > 0 else (seg_l <= tp_price)
                if tp_hit.any():
                    p_ = int(np.argmax(tp_hit))
                    if p_ < best:
                        best = p_
                        kind = "tp"
            if time_exit is not None or exit_long is not None or exit_short is not None:
                ex_hit = np.zeros(end - start + 1, dtype=bool)
                if time_exit is not None:
                    ex_hit |= np.asarray(time_exit[start:end + 1], dtype=bool)
                if exit_long is not None and s > 0:
                    ex_hit |= np.asarray(exit_long[start:end + 1], dtype=bool)
                if exit_short is not None and s < 0:
                    ex_hit |= np.asarray(exit_short[start:end + 1], dtype=bool)
                if ex_hit.any():
                    p_ = int(np.argmax(ex_hit))
                    if p_ < best:
                        best = p_
                        kind = "exit"
            if kind == "end":
                exit_j = end
                exit_price = float(c[end])
                reason = "time"
            elif kind == "stop":
                j = start + best
                exit_j = j
                exit_price = sl0
                if s > 0 and o[j] < sl0:
                    exit_price = float(o[j])
                elif s < 0 and o[j] > sl0:
                    exit_price = float(o[j])
                reason = "stop"
            elif kind == "tp":
                exit_j = start + best
                exit_price = tp_price
                reason = "tp"
            else:
                exit_j = start + best
                exit_price = float(c[exit_j])
                reason = "exit"

        raw_r = s * (exit_price - e) / rk
        cost_r = cost / rk
        r = raw_r - cost_r
        out_e.append(i + 1)
        out_x.append(exit_j)
        out_r.append(r)
        out_raw.append(raw_r)
        out_cost.append(cost_r)
        out_side.append(s)
        last_exit = exit_j
        day_count[dex] = day_count.get(dex, 0) + 1

    return {
        "entry": np.array(out_e, np.int64), "exit": np.array(out_x, np.int64),
        "r": np.array(out_r, float), "raw": np.array(out_raw, float),
        "cost": np.array(out_cost, float), "side": np.array(out_side, np.int8),
    }


# ---------------------------------------------------------------- variants
def build_variants() -> list[dict[str, Any]]:
    V: list[dict[str, Any]] = []
    seq = 0

    def add(family: str, params: dict[str, Any], **sim: Any) -> None:
        nonlocal seq
        seq += 1
        base = {"max_hold": 120, "trail_atr": 0.0, "trail_after_r": 1.0, "max_trades_day": 0}
        base.update(sim)
        V.append({"id": seq, "family": family, "params": params, "sim": base})

    # 1) 15m opening range breakout (NY open)
    for rm in (5, 10, 15, 20, 30):
        for sm in ("range", "atr1.0", "atr1.5"):
            for rr in (1.0, 1.5, 2.0, 3.0, "eod"):
                for trail in (0.0, 1.5):
                    for cutoff in (840, 900):
                        for trend in ("off", "ema200"):
                            for day in ("all", "skip_mon", "skip_fri"):
                                for buf in (0.0, 0.1):
                                    add("orb15_breakout", {
                                        "range_min": rm, "stop_mode": sm, "rr": rr, "trail": trail,
                                        "cutoff": cutoff, "trend": trend, "day": day, "buf": buf,
                                        "atr_p": 14,
                                    }, max_hold=100, trail_atr=trail,
                                        trail_after_r=1.0 if trail > 0 else 0.0, max_trades_day=1)

    # 2) first-candle breakout (5/10/15m)
    for fm in (5, 10, 15):
        for em in ("next_open", "stop_break"):
            for sm in ("candle", "atr1.0"):
                for rr in (2.0, 3.0, 5.0, 10.0, "eod"):
                    for buf in (0.0, 0.1, 0.25):
                        for trend in ("off", "ema200"):
                            for day in ("all", "skip_mon", "skip_fri"):
                                for cutoff in (660, 900):
                                    add("orb5_first_candle", {
                                        "first_min": fm, "entry_mode": em, "stop_mode": sm, "rr": rr,
                                        "stop_buf": buf, "trend": trend, "day": day, "cutoff": cutoff,
                                    }, max_hold=100, max_trades_day=1)

    # 3) pre-New-York range fade
    for re_min in (780, 805, 810):
        for win_end in (1080, 1200):
            for sf in (0.1, 0.25, 0.5):
                for tf in (0.25, 0.5, 0.75, 1.0):
                    for day in ("all", "skip_wed", "skip_mon"):
                        for trend in ("off", "ema200"):
                            for start_min in (810, 840, 870):
                                add("pre_ny_range_fade", {
                                    "range_end": re_min, "win_end": win_end, "stop_fib": sf,
                                    "target_fib": tf, "day": day, "trend": trend,
                                    "entry_start": start_min,
                                }, max_hold=240, max_trades_day=1)

    # 4) RSI(2) 15m pullback
    for rp in (2, 3, 4):
        for th in (5, 10, 15, 20):
            for exit_th in (60, 70, 80):
                for trend in ("off", "ema50", "ema100", "ema200"):
                    for sa in (0.0, 1.5, 2.0):
                        for mh in (8, 16, 32):
                            for day in ("all", "skip_mon"):
                                add("rsi2_15m_pullback", {
                                    "rsi_p": rp, "entry_th": th, "exit_th": exit_th, "trend": trend,
                                    "stop_atr": sa, "max_hold": mh, "day": day,
                                }, max_hold=mh, max_trades_day=0)

    # 5) VWAP SD2 reversion
    for vp in (20, 50, 100):
        for dev in (2.0, 2.5, 3.0):
            for confirm in ("close_up", "rsi_macd"):
                for sa in (1.0, 1.5, 2.0):
                    for target in ("mean", "rr1.5", "rr2.0"):
                        for session in ("any", "ny_am", "london"):
                            for mh in (24, 48):
                                for sd_ in ("long", "both"):
                                    add("vwap_sd2_reversion", {
                                        "vp": vp, "dev": dev, "confirm": confirm, "stop_atr": sa,
                                        "target": target, "session": session, "max_hold": mh,
                                        "side": sd_,
                                    }, max_hold=mh, max_trades_day=0)

    # 6) Bollinger 5m reversion
    for bp in (20, 50):
        for bs in (1.5, 2.0, 2.5, 3.0):
            for confirm in ("close", "reversal"):
                for sa in (0.0, 1.5, 2.0):
                    for exit_ in ("mid", "rr1.5", "rr2"):
                        for trend in ("off", "ema200"):
                            for session in ("any", "ny_am"):
                                for mh in (24, 48):
                                    for day in ("all", "skip_mon"):
                                        add("bollinger_5m_reversion", {
                                            "bb_p": bp, "bb_std": bs, "confirm": confirm,
                                            "stop_atr": sa, "exit": exit_, "trend": trend,
                                            "session": session, "max_hold": mh, "day": day,
                                        }, max_hold=mh, max_trades_day=0)

    # 7) EMA stack pullback with ATR trail
    for ef in (10, 20, 30):
        for em_ in (50, 100):
            for sa in (1.5, 2.0, 2.5):
                for trail in (0.0, 1.5, 2.0, 2.5, 3.0):
                    for aft in (0.0, 1.0):
                        for target in ("none", "2R", "3R"):
                            for session in ("any", "ny_am"):
                                for mh in (48, 96):
                                    add("ema_stack_atr_trail", {
                                        "ema_fast": ef, "ema_mid": em_, "stop_atr": sa,
                                        "trail_atr": trail, "trail_after": aft, "target": target,
                                        "session": session, "max_hold": mh,
                                    }, max_hold=mh, trail_atr=trail, trail_after_r=aft,
                                        max_trades_day=0)

    # 8) Donchian 20 breakout with channel exit / ATR trail
    for n_ in (10, 20, 40, 55):
        for mn in (5, 10, 20):
            for sm in ("atr1.0", "atr1.5", "atr2.0", "channel"):
                for trend in ("off", "ema200"):
                    for session in ("any", "ny_am"):
                        for eod in (True, False):
                            for buf in (0.0, 0.1, 0.25):
                                for mh in (48, 96):
                                    add("donchian20_trail", {
                                        "n": n_, "exit_n": mn, "stop_mode": sm, "trend": trend,
                                        "session": session, "eod": eod, "buffer": buf, "max_hold": mh,
                                    }, max_hold=mh, max_trades_day=0)

    return V


# ---------------------------------------------------------------- evaluation
def _agg_rows(rows: list[tuple], idx: int) -> dict[str, Any]:
    trades = sum(r[idx]["trades"] for r in rows)
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    exp = sum(r[idx]["expectancy"] * r[idx]["trades"] for r in rows) / trades
    tot = sum(r[idx]["total_r"] for r in rows)
    wr = sum(r[idx]["win_rate"] * r[idx]["trades"] for r in rows) / trades
    gw = sum(r[idx].get("gross_win", 0.0) for r in rows)
    gl = sum(r[idx].get("gross_loss", 0.0) for r in rows)
    pf = gw / abs(gl) if gl < 0 else (999.0 if gw > 0 else 0.0)
    dd = sum(r[idx].get("max_dd", 0.0) for r in rows)
    wins = wr / 100.0 * trades
    losses = trades - wins
    avg_win = gw / wins if wins > 0 else 0.0
    avg_loss = gl / losses if losses > 0 else 0.0
    return {
        "trades": int(trades), "win_rate": round(wr, 2), "expectancy": round(exp, 4),
        "total_r": round(tot, 2), "profit_factor": round(pf, 3), "max_dd": round(dd, 2),
        "avg_win": round(avg_win, 3), "avg_loss": round(avg_loss, 3),
    }


def _score_metrics(a_tr: dict[str, Any], a_te: dict[str, Any], a_all: dict[str, Any], pos_pct: float) -> float:
    ntr = a_all["trades"]
    if ntr < 10:
        return -99.0
    tr_e = a_tr["expectancy"]
    te_e = a_te["expectancy"]
    base = min(tr_e, te_e) if te_e > 0 else tr_e * 0.2
    return (
        base * math.log1p(ntr) * (0.5 + pos_pct / 100.0)
        - 0.01 * a_all["max_dd"] / max(1, ntr)
    )


def _eval_one(v: dict[str, Any], prepared: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any] | None:
    fam = v["family"]
    p = v["params"]
    sim = v["sim"]
    rows: list[tuple] = []
    for D, I in prepared:
        entry, side, stop, tp, risk_arr, cfg = build_signals(fam, D, I, p)
        cfg.update(sim)
        tr = simulate_variant(D, I, entry, side, stop, tp, risk_arr, cfg)
        if len(tr["r"]) == 0:
            continue
        cut = int(D["n"] * 0.7)
        m_tr = R.metrics_from_r(tr["r"][tr["entry"] < cut])
        m_te = R.metrics_from_r(tr["r"][tr["entry"] >= cut])
        m_all = R.metrics_from_r(tr["r"])
        rows.append((D["name"], D["tf"], m_tr, m_te, m_all))
    if not rows:
        return None
    a_tr = _agg_rows(rows, 2)
    a_te = _agg_rows(rows, 3)
    a_all = _agg_rows(rows, 4)
    pos = sum(1 for r in rows if r[4]["total_r"] > 0 and r[4]["trades"] >= 2)
    pos_pct = round(100.0 * pos / max(1, len(rows)), 1)
    score = _score_metrics(a_tr, a_te, a_all, pos_pct)
    return {
        "id": v["id"], "family": fam, "params": p, "sim": sim,
        "train": a_tr, "test": a_te, "all": a_all,
        "positive_datasets_pct": pos_pct, "score": round(score, 4),
        "datasets": {
            r[0]: {"tf": r[1], **{k: r[4][k] for k in ("trades", "win_rate", "expectancy", "total_r",
                                                       "profit_factor", "max_dd")}}
            for r in rows
        },
    }


_G_PREPARED: list[tuple[dict[str, Any], dict[str, Any]]] | None = None


def _worker(chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prepared = _G_PREPARED or []
    tops: dict[str, list[dict[str, Any]]] = {}
    for v in chunk:
        res = _eval_one(v, prepared)
        if res is None:
            continue
        lst = tops.setdefault(v["family"], [])
        lst.append(res)
        if len(lst) > 30:
            lst.sort(key=lambda x: -x["score"])
            del lst[25:]
    out = []
    for lst in tops.values():
        lst.sort(key=lambda x: -x["score"])
        out.extend(lst[:25])
    return out


def screen_datasets(all_ds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick 16 liquid 5m/15m/1h/1d datasets for the screening pass."""
    wanted = [
        ("BTCUSDT_5m", "5m"), ("ETHUSDT_5m", "5m"), ("SOLUSDT_5m", "5m"), ("BNBUSDT_5m", "5m"),
        ("BTCUSDT_15m", "15m"), ("ETHUSDT_15m", "15m"), ("SOLUSDT_15m", "15m"), ("BNBUSDT_15m", "15m"),
        ("BTCUSDT_1h", "1h"), ("ETHUSDT_1h", "1h"),
        ("BTCUSDT_1d", "1d"), ("ETHUSDT_1d", "1d"),
        ("NQ_F_5m", "5m"), ("ES_F_5m", "5m"), ("NQ_F_15m", "15m"), ("ES_F_15m", "15m"),
    ]
    by_name = {d["name"]: d for d in all_ds}
    pick = []
    for name, tf in wanted:
        d = by_name.get(name)
        if d is None:
            # fallback to any dataset with this timeframe
            used = {p["name"] for p in pick}
            d = next((x for x in all_ds if x["tf"] == tf and x["name"] not in used), None)
        if d is not None and d["name"] not in {p["name"] for p in pick}:
            pick.append(d)
    if len(pick) < 10:
        for d in sorted(all_ds, key=lambda x: -x["n"]):
            if d["tf"] in ("5m", "15m", "1h", "1d") and d["name"] not in {p["name"] for p in pick}:
                pick.append(d)
            if len(pick) >= 16:
                break
    return pick[:16]


def full_dataset_list(all_ds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in all_ds if d["tf"] in ("5m", "15m", "1h", "4h", "1d") and d["n"] >= 200]


def full_eval(
    candidates: list[dict[str, Any]], datasets: list[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Evaluate candidates on every dataset; returns id -> aggregated result."""
    rows_by_id: dict[int, list[tuple]] = {c["id"]: [] for c in candidates}
    for D in datasets:
        try:
            I = prep_desk(D)
        except Exception as exc:  # noqa: BLE001
            print(f"  full prep failed {D['name']}: {type(exc).__name__}: {exc}", flush=True)
            continue
        for c in candidates:
            try:
                entry, side, stop, tp, risk_arr, cfg = build_signals(c["family"], D, I, c["params"])
                cfg.update(c["sim"])
                tr = simulate_variant(D, I, entry, side, stop, tp, risk_arr, cfg)
            except Exception as exc:  # noqa: BLE001
                print(f"  full eval failed {c['family']} on {D['name']}: {type(exc).__name__}: {exc}", flush=True)
                continue
            if len(tr["r"]) == 0:
                continue
            cut = int(D["n"] * 0.7)
            m_tr = R.metrics_from_r(tr["r"][tr["entry"] < cut])
            m_te = R.metrics_from_r(tr["r"][tr["entry"] >= cut])
            m_all = R.metrics_from_r(tr["r"])
            rows_by_id[c["id"]].append((D["name"], D["tf"], m_tr, m_te, m_all))
        del I
    out: dict[int, dict[str, Any]] = {}
    for c in candidates:
        rows = rows_by_id.get(c["id"], [])
        if not rows:
            continue
        a_tr = _agg_rows(rows, 2)
        a_te = _agg_rows(rows, 3)
        a_all = _agg_rows(rows, 4)
        pos = sum(1 for r in rows if r[4]["total_r"] > 0 and r[4]["trades"] >= 2)
        pos_pct = round(100.0 * pos / max(1, len(rows)), 1)
        score = _score_metrics(a_tr, a_te, a_all, pos_pct)
        out[c["id"]] = {
            "id": c["id"], "family": c["family"], "params": c["params"], "sim": c["sim"],
            "train": a_tr, "test": a_te, "all": a_all,
            "positive_datasets_pct": pos_pct, "score": round(score, 4),
            "datasets": {
                r[0]: {"tf": r[1], **{k: r[4][k] for k in ("trades", "win_rate", "expectancy",
                                                           "total_r", "profit_factor", "max_dd")}}
                for r in rows
            },
            "datasets_traded": len(rows),
        }
    return out


def _passed(m: dict[str, Any]) -> bool:
    return bool(
        m["all"]["trades"] >= 30
        and m["train"]["expectancy"] > 0
        and m["test"]["expectancy"] > 0
        and m["all"]["profit_factor"] >= 1.05
        and m["positive_datasets_pct"] >= 35.0
    )


# ---------------------------------------------------------------- main
def main() -> None:
    global _G_PREPARED
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=max(1, min(2, os.cpu_count() or 1)))
    ap.add_argument("--bench", type=int, default=0, help="limit variants per family for a timing test")
    ap.add_argument("--top", type=int, default=5, help="final top variants per family")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    t0 = time.time()
    all_ds = load_all_datasets()
    print(f"loaded {len(all_ds)} datasets; preparing screen set ...", flush=True)
    screen = screen_datasets(all_ds)
    screen_names = [d["name"] for d in screen]
    print("screen datasets:", screen_names, flush=True)
    _G_PREPARED = [(d, prep_desk(d)) for d in screen]
    print(f"prepared {len(_G_PREPARED)} screen datasets in {time.time() - t0:.1f}s", flush=True)

    variants = build_variants()
    if args.bench:
        counts: dict[str, int] = {}
        limited = []
        for v in variants:
            k = counts.get(v["family"], 0)
            if k < args.bench:
                counts[v["family"]] = k + 1
                limited.append(v)
        variants = limited
    from collections import Counter
    fam_counts = Counter(v["family"] for v in variants)
    print("variants:", len(variants), dict(fam_counts), flush=True)

    if args.bench:
        t1 = time.time()
        for v in variants:
            _eval_one(v, _G_PREPARED)
        dt = time.time() - t1
        total_evals = len(variants) * len(screen)
        print(f"bench: {total_evals} evals in {dt:.2f}s = {dt / max(1, total_evals) * 1000:.2f} ms/eval", flush=True)
        return

    chunks = [variants[i:i + 120] for i in range(0, len(variants), 120)]
    screen_results: list[dict[str, Any]] = []
    t1 = time.time()
    workers = max(1, int(args.workers))
    if workers > 1:
        import multiprocessing as mp
        ctx = mp.get_context("fork")
        with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
            done = 0
            for res in ex.map(_worker, chunks):
                screen_results.extend(res)
                done += 1
                if done % 10 == 0 or done == len(chunks):
                    print(f"  chunk {done}/{len(chunks)} ({min(done * 120, len(variants))}/{len(variants)} variants), "
                          f"kept {len(screen_results)}, {time.time() - t1:.0f}s", flush=True)
    else:
        for k, chunk in enumerate(chunks):
            screen_results.extend(_worker(chunk))
            if (k + 1) % 10 == 0 or k + 1 == len(chunks):
                print(f"  chunk {k + 1}/{len(chunks)}, kept {len(screen_results)}, {time.time() - t1:.0f}s", flush=True)

    by_id = {r["id"]: r for r in screen_results}
    screen_results = list(by_id.values())
    for r in screen_results:
        v = next((x for x in variants if x["id"] == r["id"]), None)
        if v is not None:
            r["params"] = v["params"]
            r["sim"] = v["sim"]
            r["family"] = v["family"]
    by_fam: dict[str, list[dict[str, Any]]] = {}
    for r in screen_results:
        by_fam.setdefault(r["family"], []).append(r)
    for fam in by_fam:
        by_fam[fam].sort(key=lambda x: -x["score"])

    screen_evals = len(variants) * len(screen)
    print(f"screen done: {len(variants)} variants x {len(screen)} datasets = {screen_evals} backtests, "
          f"{time.time() - t1:.0f}s", flush=True)

    # pick top candidates per family for full evaluation on every 5m+ dataset
    cand: list[dict[str, Any]] = []
    for fam, lst in by_fam.items():
        for r in lst[:max(args.top, 5)]:
            cand.append({"id": r["id"], "family": fam, "params": r["params"], "sim": r["sim"]})
    full_ds = full_dataset_list(all_ds)
    print(f"full eval: {len(cand)} candidates x {len(full_ds)} datasets (5m/15m/1h/4h/1d) ...", flush=True)
    t2 = time.time()
    full_res = full_eval(cand, full_ds)
    print(f"full eval done in {time.time() - t2:.0f}s ({len(full_res)} candidates scored)", flush=True)
    full_evals = len(cand) * len(full_ds)

    families: dict[str, Any] = {}
    for fam in sorted(fam_counts):
        rows = [r for r in by_fam.get(fam, []) if r["id"] in full_res]
        rows_full = [full_res[r["id"]] for r in rows]
        rows_full.sort(key=lambda x: -x["score"])
        if not rows_full:
            # keep an honest empty record if nothing traded
            top_screen = by_fam.get(fam, [])[:args.top]
            families[fam] = {
                "mode": fam, "timeframe": "", "params": {}, "sim": {},
                "train": _agg_rows([], 2) if False else {"trades": 0, "win_rate": 0.0, "expectancy": 0.0,
                                                           "total_r": 0.0, "profit_factor": 0.0, "max_dd": 0.0,
                                                           "avg_win": 0.0, "avg_loss": 0.0},
                "test": {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                         "profit_factor": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0},
                "all": {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                        "profit_factor": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0},
                "positive_datasets_pct": 0.0, "datasets": {}, "passed": False, "top": [],
                "screen_top": top_screen[:args.top],
            }
            continue
        best = rows_full[0]
        tf = "15m"
        if fam in ("orb5_first_candle", "pre_ny_range_fade", "vwap_sd2_reversion", "bollinger_5m_reversion"):
            tf = "5m"
        elif fam in ("orb15_breakout", "rsi2_15m_pullback", "ema_stack_atr_trail", "donchian20_trail"):
            tf = "15m"
        top_list = []
        for r in rows_full[:args.top]:
            top_list.append({
                "id": r["id"], "params": r["params"], "sim": r["sim"],
                "train": r["train"], "test": r["test"], "all": r["all"],
                "positive_datasets_pct": r["positive_datasets_pct"], "score": r["score"],
                "datasets_traded": r.get("datasets_traded", 0),
            })
        families[fam] = {
            "mode": fam, "timeframe": tf, "params": best["params"], "sim": best["sim"],
            "train": best["train"], "test": best["test"], "all": best["all"],
            "positive_datasets_pct": best["positive_datasets_pct"],
            "datasets": best["datasets"], "datasets_traded": best.get("datasets_traded", 0),
            "passed": _passed(best), "top": top_list,
        }
        b = families[fam]
        print(f"  {fam:24s} passed={b['passed']} trades={b['all']['trades']:5d} "
              f"win={b['all']['win_rate']:5.1f}% expR={b['all']['expectancy']:+.3f} "
              f"PF={b['all']['profit_factor']:.2f} posDS={b['positive_datasets_pct']:.0f}% "
              f"train={b['train']['expectancy']:+.3f} test={b['test']['expectancy']:+.3f}", flush=True)

    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "variants_tested": len(variants),
        "variants_by_family": dict(fam_counts),
        "datasets": screen_names,
        "full_datasets": [d["name"] for d in full_ds],
        "screen_datasets_count": len(screen),
        "backtests": screen_evals + full_evals,
        "screen_backtests": screen_evals,
        "full_backtests": full_evals,
        "families": families,
        "notes": [
            "Entry at next bar open after signal close; stop checked before target; fees from cost_frac/cost_abs.",
            "70/30 chronological train/test split per dataset; aggregated metrics weighted by trades.",
            "Extended Binance caches in /tmp/desk_cache_a: 15m 12,000 bars for 10 symbols (~125 days) and 5m 12,000/30,000 bars (~42/104 days).",
            "Full evaluation uses every cached dataset with timeframe 5m/15m/1h/4h/1d.",
            "passed = total trades>=30, train expectancy>0, test expectancy>0, PF>=1.05, positive datasets>=35%.",
        ],
    }
    outp = Path(args.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"saved {outp} | variants={len(variants)} backtests={out['backtests']} total_time={time.time() - t0:.0f}s",
          flush=True)


if __name__ == "__main__":
    main()

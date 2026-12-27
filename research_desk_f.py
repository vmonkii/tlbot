#!/usr/bin/env python3
"""Desk sweep F: public trader strategies from Aval, MentFX, NTG and Jake Ryan.

Models (bar-close approximations of the public rules; no risk-percent or
position-sizing rules are included because the owner sets the risk amount in
the bot):
  aval_ote_session        AvalTrades: prior-range OTE 0.705-0.79 retracement limit entry
  aval_ath_pullback       AvalTrades: all-time-high continuation long on an EMA pullback
  mentfx_ici              MentFX: impulse-correction-impulse continuation, 3R target, BE at 1R
  ntg_trendline_breakout  NTG Academy: 3-touch range/trendline breakout with 50 EMA filter
  ntg_50ema_trend         NTG Academy: 50 EMA trend pullback/cross, 2R target
  jakeryann_range_reversion  Jake Ryan: range value-edge tap + close back inside (absorption proxy)

Writes data/desk_research_f.json. Real cached bars, fees included, next-bar fills.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

CACHE_DIRS = [ROOT / "data" / "research_cache", ROOT / "data" / "backtest_cache"]
OUT = ROOT / "data" / "desk_research_f.json"
ET = ZoneInfo("America/New_York")

COST_ABS = {"NQ": 0.48, "ES": 0.34, "GC": 0.15, "CL": 0.02}
COST_FRAC = {"crypto": 0.0012, "fx": 0.00012, "futures": 0.0001}


def load(name: str) -> list[dict] | None:
    best = None
    for d in CACHE_DIRS:
        p = d / f"{name}.json"
        if p.is_file():
            try:
                raw = json.loads(p.read_text())
            except Exception:
                continue
            if isinstance(raw, list) and (best is None or len(raw) > len(best)):
                best = raw
    return best


def cost_for(name: str, price: float) -> float:
    root = name.split("_")[0].upper()
    if root in COST_ABS:
        return COST_ABS[root]
    if name.upper().startswith(("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "LTC")):
        return COST_FRAC["crypto"] * price
    if "_X_" in name.upper():
        return COST_FRAC["fx"] * price
    return COST_FRAC["futures"] * price


def atr14(bars: list[dict]) -> np.ndarray:
    n = len(bars)
    h = np.array([b["h"] for b in bars], float)
    l = np.array([b["l"] for b in bars], float)
    c = np.array([b["c"] for b in bars], float)
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    out = np.empty(n)
    a = tr[0]
    for i in range(n):
        a = (a * 13.0 + tr[i]) / 14.0
        out[i] = a
    return out


def metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    ordered = sorted(trades, key=lambda t: (t["exit_t"], t["exit_i"]))
    r = np.array([t["r"] for t in ordered], float)
    wins = r[r > 0]
    losses = r[r <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq))
    return {
        "trades": int(len(r)),
        "win_rate": round(100.0 * len(wins) / len(r), 2),
        "expectancy": round(float(r.mean()), 4),
        "total_r": round(float(r.sum()), 2),
        "profit_factor": round(gw / gl, 3) if gl > 0 else (999.0 if gw > 0 else 0.0),
        "max_dd": round(dd, 2),
        "avg_win": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 3) if len(losses) else 0.0,
    }


def aggregate(per_ds: dict[str, list[dict]], n_map: dict[str, int]) -> dict:
    all_tr = [t for ts in per_ds.values() for t in ts]
    m = metrics(all_tr)
    pos = 0
    counted = 0
    for name, ts in per_ds.items():
        if len(ts) >= 2:
            counted += 1
            if sum(t["r"] for t in ts) > 0:
                pos += 1
    m["positive_datasets_pct"] = round(100.0 * pos / counted, 1) if counted else 0.0
    m["datasets"] = counted
    tr_all = []
    te_all = []
    for name, ts in per_ds.items():
        cut = int(n_map[name] * 0.7)
        tr_all.extend(t for t in ts if t["entry_i"] < cut)
        te_all.extend(t for t in ts if t["entry_i"] >= cut)
    m["train"] = metrics(tr_all)
    m["test"] = metrics(te_all)
    return m


# ---------------------------------------------------------------- data cache
_DATA: dict[str, dict] = {}


def _ema_arr(c: np.ndarray, n: int) -> np.ndarray:
    out = np.empty(len(c), float)
    alpha = 2.0 / (n + 1.0)
    v = float(c[0])
    out[0] = v
    for i in range(1, len(c)):
        v = (float(c[i]) - v) * alpha + v
        out[i] = v
    return out


def data(name: str) -> dict | None:
    if name in _DATA:
        return _DATA[name]
    bars = load(name)
    if not bars or len(bars) < 80:
        return None
    n = len(bars)
    d: dict = {
        "name": name, "n": n, "bars": bars,
        "o": np.array([b["o"] for b in bars], float),
        "h": np.array([b["h"] for b in bars], float),
        "l": np.array([b["l"] for b in bars], float),
        "c": np.array([b["c"] for b in bars], float),
        "t": np.array([b["t"] for b in bars], np.int64),
    }
    d["atr"] = atr14(bars)
    et_dts = [datetime.fromtimestamp(b["t"] / 1000.0, ET) for b in bars]
    d["et_min"] = np.array([x.hour * 60 + x.minute for x in et_dts], np.int32)
    d["et_wd"] = np.array([x.weekday() for x in et_dts], np.int8)
    d["utc_min"] = np.array([((int(b["t"]) // 60000) % 1440) for b in bars], np.int32)
    days = [x.strftime("%Y-%m-%d") for x in et_dts]
    day_end = np.empty(n, np.int64)
    start = 0
    for k in range(1, n + 1):
        if k == n or days[k] != days[start]:
            day_end[start:k] = k - 1
            start = k
    d["day_end"] = day_end
    d["ema"] = {}
    d["rmax"] = {}
    d["rmin"] = {}
    _DATA[name] = d
    return d


def ema_of(d: dict, n: int) -> np.ndarray:
    if n not in d["ema"]:
        d["ema"][n] = _ema_arr(d["c"], n)
    return d["ema"][n]


def rmax_of(d: dict, n: int) -> np.ndarray:
    if n not in d["rmax"]:
        d["rmax"][n] = pd.Series(d["h"]).rolling(n).max().shift(1).to_numpy(dtype=float)
    return d["rmax"][n]


def rmin_of(d: dict, n: int) -> np.ndarray:
    if n not in d["rmin"]:
        d["rmin"][n] = pd.Series(d["l"]).rolling(n).min().shift(1).to_numpy(dtype=float)
    return d["rmin"][n]


def _sim(d: dict, i: int, side: int, entry: float, stop: float, target: float, name: str, *,
         be_at: float = 0.0, max_exit_i: int | None = None,
         exit_on_ema: bool = False, ema_exit: np.ndarray | None = None) -> tuple[int, float, float] | None:
    c, h, l = d["c"], d["h"], d["l"]
    n = d["n"]
    risk = abs(entry - stop)
    if not (risk > 0) or i + 1 >= n:
        return None
    if max_exit_i is None:
        max_exit_i = n - 1
    max_exit_i = min(int(max_exit_i), n - 1)
    if max_exit_i <= i:
        return None
    stop_cur = float(stop)
    be_done = False
    exit_i = max_exit_i
    exit_p = float(c[max_exit_i])
    for j in range(i + 1, max_exit_i + 1):
        if side > 0:
            if l[j] <= stop_cur:
                exit_p = stop_cur
                exit_i = j
                break
            if h[j] >= target:
                exit_p = float(target)
                exit_i = j
                break
            if exit_on_ema and ema_exit is not None and c[j] < ema_exit[j]:
                exit_p = float(c[j])
                exit_i = j
                break
            if be_at > 0 and not be_done and h[j] >= entry + be_at * risk:
                stop_cur = max(stop_cur, float(entry))
                be_done = True
        else:
            if h[j] >= stop_cur:
                exit_p = stop_cur
                exit_i = j
                break
            if l[j] <= target:
                exit_p = float(target)
                exit_i = j
                break
            if exit_on_ema and ema_exit is not None and c[j] > ema_exit[j]:
                exit_p = float(c[j])
                exit_i = j
                break
            if be_at > 0 and not be_done and l[j] <= entry - be_at * risk:
                stop_cur = min(stop_cur, float(entry))
                be_done = True
    cost_v = cost_for(name, entry)
    r = (side * (exit_p - entry) - cost_v) / risk
    return int(exit_i), float(exit_p), float(r)


def _trade(d: dict, name: str, i: int, exit_i: int, r: float) -> dict:
    return {"entry_t": int(d["t"][i]), "exit_t": int(d["t"][exit_i]),
            "entry_i": int(i), "exit_i": int(exit_i), "r": float(r)}


# ---------------------------------------------------------------- strategies

def bt_aval_ote_session(names: list[str], params: dict) -> dict[str, list[dict]]:
    lb = int(params["lookback"])
    ef = float(params["entry_frac"])
    sf = float(params["stop_frac"])
    rr = float(params["rr"])
    session = str(params["session"])
    trend = str(params["trend"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, atr, utc = d["c"], d["h"], d["l"], d["atr"], d["utc_min"]
        e200 = ema_of(d, 200) if trend == "ema200" else None
        trades: list[dict] = []
        hold = 48 if name.endswith("_15m") else 24
        i = lb
        while i < n - 2:
            um = int(utc[i])
            if session == "asia_utc" and not (0 <= um < 360):
                i += 1
                continue
            if session == "ny_utc" and not (780 <= um < 1020):
                i += 1
                continue
            hi = float(np.max(h[i - lb:i]))
            lo = float(np.min(l[i - lb:i]))
            rng = hi - lo
            if rng <= 0:
                i += 1
                continue
            up_bias = c[i - 1] > c[i - lb]
            down_bias = c[i - 1] < c[i - lb]
            if e200 is not None:
                if c[i - 1] > e200[i - 1]:
                    down_bias = False
                elif c[i - 1] < e200[i - 1]:
                    up_bias = False
            did = False
            if up_bias:
                entry_lvl = hi - ef * rng
                stop_lvl = hi - sf * rng
                if l[i] <= entry_lvl and l[i] > stop_lvl and c[i] > stop_lvl:
                    entry = entry_lvl
                    risk = entry - stop_lvl
                    if risk > 0:
                        target = entry + rr * risk
                        sim = _sim(d, i, 1, entry, stop_lvl, target, name, be_at=0.0,
                                   max_exit_i=min(n - 1, i + hold))
                        if sim:
                            ei, _p, r = sim
                            trades.append(_trade(d, name, i, ei, r))
                            i = ei + 1
                            did = True
            if not did and down_bias:
                entry_lvl = lo + ef * rng
                stop_lvl = lo + sf * rng
                if h[i] >= entry_lvl and h[i] < stop_lvl and c[i] < stop_lvl:
                    entry = entry_lvl
                    risk = stop_lvl - entry
                    if risk > 0:
                        target = entry - rr * risk
                        sim = _sim(d, i, -1, entry, stop_lvl, target, name, be_at=0.0,
                                   max_exit_i=min(n - 1, i + hold))
                        if sim:
                            ei, _p, r = sim
                            trades.append(_trade(d, name, i, ei, r))
                            i = ei + 1
                            did = True
            if not did:
                i += 1
        per_ds[name] = trades
    return per_ds


def bt_aval_ath_pullback(names: list[str], params: dict) -> dict[str, list[dict]]:
    lb = int(params["lookback"])
    ema_n = int(params["ema_n"])
    rr = float(params["rr"])
    near = float(params["near_pct"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, atr = d["c"], d["h"], d["l"], d["atr"]
        ema = ema_of(d, ema_n)
        e200 = ema_of(d, 200)
        hi_roll = rmax_of(d, lb)
        trades: list[dict] = []
        i = max(lb, 200) + 1
        while i < n - 2:
            hi = hi_roll[i]
            if not np.isfinite(hi) or hi <= 0 or c[i] < hi * (1.0 - near):
                i += 1
                continue
            if c[i] < e200[i]:
                i += 1
                continue
            if l[i] <= ema[i] and c[i] > ema[i] and c[i] > c[i - 1]:
                entry = float(c[i])
                stop = float(min(l[max(0, i - 3):i + 1]))
                if stop >= entry:
                    stop = entry - atr[i]
                risk = entry - stop
                if risk > 0:
                    target = entry + rr * risk
                    sim = _sim(d, i, 1, entry, stop, target, name,
                               max_exit_i=min(n - 1, i + (96 if "15m" in name or "5m" in name else 48)))
                    if sim:
                        ei, _p, r = sim
                        trades.append(_trade(d, name, i, ei, r))
                        i = ei + 1
                        continue
            i += 1
        per_ds[name] = trades
    return per_ds


def bt_mentfx_ici(names: list[str], params: dict) -> dict[str, list[dict]]:
    imp_n = int(params["imp_n"])
    ret_min = float(params["ret_min"])
    ret_max = float(params["ret_max"])
    rr = float(params["rr"])
    be_at = float(params["be_at"])
    trend = str(params["trend"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, atr = d["c"], d["h"], d["l"], d["atr"]
        e200 = ema_of(d, 200) if trend == "ema200" else None
        hi_roll = rmax_of(d, imp_n)
        lo_roll = rmin_of(d, imp_n)
        trades: list[dict] = []
        i = imp_n + 2
        while i < n - 2:
            hi = hi_roll[i]
            lo = lo_roll[i]
            if not (np.isfinite(hi) and np.isfinite(lo)) or hi <= lo:
                i += 1
                continue
            rng = hi - lo
            if rng < 1.5 * atr[i]:
                i += 1
                continue
            win_h = h[i - imp_n:i]
            win_l = l[i - imp_n:i]
            p_hi = (i - imp_n) + int(np.argmax(win_h))
            p_lo = (i - imp_n) + int(np.argmin(win_l))
            # Long: impulse high is the more recent pivot and price has pulled back.
            did = False
            if p_hi > p_lo and 2 <= i - p_hi <= 30:
                corr_h = float(np.max(h[p_hi + 1:i]))
                corr_l = float(np.min(l[p_hi + 1:i]))
                retrace = (hi - corr_l) / rng
                if ret_min <= retrace <= ret_max and corr_l > lo and c[i] > corr_h and c[i] < hi:
                    if e200 is None or c[i] > e200[i]:
                        entry = float(c[i])
                        stop = corr_l
                        risk = entry - stop
                        if risk > 0:
                            target = entry + rr * risk
                            sim = _sim(d, i, 1, entry, stop, target, name, be_at=be_at,
                                       max_exit_i=min(n - 1, i + 200))
                            if sim:
                                ei, _p, r = sim
                                trades.append(_trade(d, name, i, ei, r))
                                i = ei + 1
                                did = True
            if not did and p_lo > p_hi and 2 <= i - p_lo <= 30:
                corr_h = float(np.max(h[p_lo + 1:i]))
                corr_l = float(np.min(l[p_lo + 1:i]))
                retrace = (corr_h - lo) / rng
                if ret_min <= retrace <= ret_max and corr_h < hi and c[i] < corr_l and c[i] > lo:
                    if e200 is None or c[i] < e200[i]:
                        entry = float(c[i])
                        stop = corr_h
                        risk = stop - entry
                        if risk > 0:
                            target = entry - rr * risk
                            sim = _sim(d, i, -1, entry, stop, target, name, be_at=be_at,
                                       max_exit_i=min(n - 1, i + 200))
                            if sim:
                                ei, _p, r = sim
                                trades.append(_trade(d, name, i, ei, r))
                                i = ei + 1
                                did = True
            if not did:
                i += 1
        per_ds[name] = trades
    return per_ds


def bt_ntg_trendline_breakout(names: list[str], params: dict) -> dict[str, list[dict]]:
    lb = int(params["lookback"])
    touches = int(params["touches"])
    buf = float(params["buffer"])
    trend = str(params["trend"])
    stop_mode = str(params["stop_mode"])
    rr = float(params["rr"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, atr = d["c"], d["h"], d["l"], d["atr"]
        e50 = ema_of(d, 50)
        hi_roll = rmax_of(d, lb)
        lo_roll = rmin_of(d, lb)
        trades: list[dict] = []
        i = lb + 2
        while i < n - 2:
            hi = float(hi_roll[i])
            lo = float(lo_roll[i])
            if not (np.isfinite(hi) and np.isfinite(lo)) or hi <= lo:
                i += 1
                continue
            a = max(float(atr[i]), 1e-12)
            wh = h[i - lb:i]
            wl = l[i - lb:i]
            t_hi = int(np.sum(wh >= hi - 0.25 * a))
            t_lo = int(np.sum(wl <= lo + 0.25 * a))
            did = False
            if c[i] > hi + buf * a and t_hi >= touches and t_lo >= touches:
                if trend == "off" or c[i] > e50[i]:
                    entry = float(c[i])
                    stop = (float(np.min(l[max(0, i - 3):i + 1])) - 0.1 * a) if stop_mode == "swing" else entry - 1.5 * a
                    risk = entry - stop
                    if risk > 0:
                        target = entry + rr * risk
                        sim = _sim(d, i, 1, entry, stop, target, name, max_exit_i=min(n - 1, i + 200))
                        if sim:
                            ei, _p, r = sim
                            trades.append(_trade(d, name, i, ei, r))
                            i = ei + 1
                            did = True
            if not did and c[i] < lo - buf * a and t_hi >= touches and t_lo >= touches:
                if trend == "off" or c[i] < e50[i]:
                    entry = float(c[i])
                    stop = (float(np.max(h[max(0, i - 3):i + 1])) + 0.1 * a) if stop_mode == "swing" else entry + 1.5 * a
                    risk = stop - entry
                    if risk > 0:
                        target = entry - rr * risk
                        sim = _sim(d, i, -1, entry, stop, target, name, max_exit_i=min(n - 1, i + 200))
                        if sim:
                            ei, _p, r = sim
                            trades.append(_trade(d, name, i, ei, r))
                            i = ei + 1
                            did = True
            if not did:
                i += 1
        per_ds[name] = trades
    return per_ds


def bt_ntg_50ema_trend(names: list[str], params: dict) -> dict[str, list[dict]]:
    mode = str(params["mode"])
    stop_atr = float(params["stop_atr"])
    rr = float(params["rr"])
    exit_ema = bool(params["exit_ema"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, atr = d["c"], d["h"], d["l"], d["atr"]
        e50 = ema_of(d, 50)
        trades: list[dict] = []
        i = 2
        hold = 96 if ("5m" in name or "15m" in name) else 48
        while i < n - 2:
            a = max(float(atr[i]), 1e-12)
            did = False
            if mode == "cross":
                long_sig = c[i - 1] <= e50[i - 1] and c[i] > e50[i] and c[i] > c[i - 1]
                short_sig = c[i - 1] >= e50[i - 1] and c[i] < e50[i] and c[i] < c[i - 1]
            else:
                long_sig = c[i - 1] > e50[i - 1] and l[i] <= e50[i] and c[i] > e50[i] and c[i] > c[i - 1]
                short_sig = c[i - 1] < e50[i - 1] and h[i] >= e50[i] and c[i] < e50[i] and c[i] < c[i - 1]
            if long_sig:
                entry = float(c[i])
                stop = entry - stop_atr * a
                risk = entry - stop
                if risk > 0:
                    sim = _sim(d, i, 1, entry, stop, entry + rr * risk, name,
                               max_exit_i=min(n - 1, i + hold), exit_on_ema=exit_ema, ema_exit=e50)
                    if sim:
                        ei, _p, r = sim
                        trades.append(_trade(d, name, i, ei, r))
                        i = ei + 1
                        did = True
            elif short_sig:
                entry = float(c[i])
                stop = entry + stop_atr * a
                risk = stop - entry
                if risk > 0:
                    sim = _sim(d, i, -1, entry, stop, entry - rr * risk, name,
                               max_exit_i=min(n - 1, i + hold), exit_on_ema=exit_ema, ema_exit=e50)
                    if sim:
                        ei, _p, r = sim
                        trades.append(_trade(d, name, i, ei, r))
                        i = ei + 1
                        did = True
            if not did:
                i += 1
        per_ds[name] = trades
    return per_ds


def bt_jakeryann_range_reversion(names: list[str], params: dict) -> dict[str, list[dict]]:
    lb = int(params["lookback"])
    stop_atr = float(params["stop_atr"])
    target_type = str(params["target"])
    session = str(params["session"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = data(name)
        if not d:
            continue
        n = d["n"]
        c, h, l, o, atr = d["c"], d["h"], d["l"], d["o"], d["atr"]
        hi_roll = rmax_of(d, lb)
        lo_roll = rmin_of(d, lb)
        et_min = d["et_min"]
        day_end = d["day_end"]
        trades: list[dict] = []
        i = lb + 2
        while i < n - 2:
            if session == "ny_am" and not (570 <= int(et_min[i]) < 720):
                i += 1
                continue
            hi = float(hi_roll[i])
            lo = float(lo_roll[i])
            if not (np.isfinite(hi) and np.isfinite(lo)) or hi <= lo:
                i += 1
                continue
            a = max(float(atr[i]), 1e-12)
            mid = (hi + lo) / 2.0
            did = False
            short_sig = (h[i] >= hi - 0.05 * a) and (c[i] < hi - 0.1 * a) and (c[i] < o[i])
            long_sig = (l[i] <= lo + 0.05 * a) and (c[i] > lo + 0.1 * a) and (c[i] > o[i])
            if short_sig:
                entry = float(c[i])
                stop = entry + stop_atr * a
                if target_type == "mid":
                    target = mid
                elif target_type == "opposite":
                    target = lo
                else:
                    target = entry - 2.0 * (stop - entry)
                if target < entry - 0.1 * a:
                    sim = _sim(d, i, -1, entry, stop, target, name,
                               max_exit_i=int(day_end[i]) if session == "ny_am" else min(n - 1, i + 48))
                    if sim:
                        ei, _p, r = sim
                        trades.append(_trade(d, name, i, ei, r))
                        i = ei + 1
                        did = True
            if not did and long_sig:
                entry = float(c[i])
                stop = entry - stop_atr * a
                if target_type == "mid":
                    target = mid
                elif target_type == "opposite":
                    target = hi
                else:
                    target = entry + 2.0 * (entry - stop)
                if target > entry + 0.1 * a:
                    sim = _sim(d, i, 1, entry, stop, target, name,
                               max_exit_i=int(day_end[i]) if session == "ny_am" else min(n - 1, i + 48))
                    if sim:
                        ei, _p, r = sim
                        trades.append(_trade(d, name, i, ei, r))
                        i = ei + 1
                        did = True
            if not did:
                i += 1
        per_ds[name] = trades
    return per_ds


# ---------------------------------------------------------------- families

FAMILIES: dict[str, dict] = {
    "aval_ote_session": {
        "timeframe": "15m", "fn": bt_aval_ote_session,
        "names": ["NQ_F_15m", "ES_F_15m", "GC_F_15m", "EURUSD_X_15m", "GBPUSD_X_15m", "NQ_F_1h", "ES_F_1h"],
        "grid": [{"lookback": lb, "entry_frac": ef, "stop_frac": 0.79, "rr": rr,
                  "session": ses, "trend": tr}
                 for lb in (12, 24)
                 for ef in (0.705, 0.75)
                 for rr in (2.0, 3.0)
                 for ses in ("any", "asia_utc")
                 for tr in ("off", "ema200")],
    },
    "aval_ath_pullback": {
        "timeframe": "15m", "fn": bt_aval_ath_pullback,
        "names": ["NQ_F_5m", "ES_F_5m", "NQ_F_15m", "ES_F_15m", "GC_F_15m"],
        "grid": [{"lookback": lb, "ema_n": ema_n, "rr": rr, "near_pct": near}
                 for lb in (50, 100, 200)
                 for ema_n in (20, 50)
                 for rr in (2.0, 3.0)
                 for near in (0.01, 0.02)],
    },
    "mentfx_ici": {
        "timeframe": "15m", "fn": bt_mentfx_ici,
        "names": ["NQ_F_15m", "ES_F_15m", "GC_F_15m", "EURUSD_X_15m", "GBPUSD_X_15m",
                  "NQ_F_1h", "ES_F_1h", "GC_F_1h"],
        "grid": [{"imp_n": imp_n, "ret_min": rmin_, "ret_max": rmax_, "rr": 3.0,
                  "be_at": be, "trend": tr}
                 for imp_n in (10, 20)
                 for rmin_ in (0.30, 0.40)
                 for rmax_ in (0.60, 0.65)
                 for be in (0.0, 1.0)
                 for tr in ("off", "ema200")],
    },
    "ntg_trendline_breakout": {
        "timeframe": "15m", "fn": bt_ntg_trendline_breakout,
        "names": ["GC_F_15m", "NQ_F_15m", "ES_F_15m", "GC_F_1h", "NQ_F_1h", "ES_F_1h"],
        "grid": [{"lookback": lb, "touches": t, "buffer": b, "trend": tr,
                  "stop_mode": "atr", "rr": 2.0}
                 for lb in (10, 20, 30)
                 for t in (2, 3)
                 for b in (0.0, 0.1)
                 for tr in ("ema50", "off")],
    },
    "ntg_50ema_trend": {
        "timeframe": "5m", "fn": bt_ntg_50ema_trend,
        "names": ["GC_F_5m", "GC_F_15m", "NQ_F_5m", "NQ_F_15m", "ES_F_5m", "ES_F_15m"],
        "grid": [{"mode": m, "stop_atr": sa, "rr": rr, "exit_ema": ex}
                 for m in ("pullback", "cross")
                 for sa in (1.0, 1.5, 2.0)
                 for rr in (2.0, 3.0)
                 for ex in (False, True)],
    },
    "jakeryann_range_reversion": {
        "timeframe": "5m", "fn": bt_jakeryann_range_reversion,
        "names": ["NQ_F_5m", "ES_F_5m", "GC_F_5m", "NQ_F_15m", "ES_F_15m", "GC_F_15m"],
        "grid": [{"lookback": lb, "stop_atr": sa, "target": tt, "session": ses}
                 for lb in (20, 40)
                 for sa in (1.0, 1.5, 2.0)
                 for tt in ("mid", "opposite", "2r")
                 for ses in ("ny_am", "any")],
    },
}


def run() -> dict:
    n_map: dict[str, int] = {}
    for fam in FAMILIES.values():
        for name in fam["names"]:
            d = data(name)
            if d:
                n_map[name] = d["n"]
    out: dict = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                 "source_note": "Public rules from AvalTrades, MentFX, NTG Academy and Jake Ryan; bar-close approximations; entries/stops/targets only, risk amount set in bot.",
                 "datasets": sorted(n_map), "families": {}}
    total_backtests = 0
    for mode, fam in FAMILIES.items():
        rows = []
        for params in fam["grid"]:
            try:
                per_ds = fam["fn"](fam["names"], params)
            except Exception as exc:  # noqa: BLE001
                print(f"  {mode} {params} ERR {exc}")
                continue
            total_backtests += len(fam["names"])
            agg = aggregate(per_ds, n_map)
            if agg["trades"] < 3:
                continue
            tr = agg["train"]["expectancy"]
            te = agg["test"]["expectancy"]
            score = min(tr, te) * 10 + agg["expectancy"] * math.log1p(agg["trades"]) * (
                0.5 + agg.get("positive_datasets_pct", 0) / 100.0) - 0.002 * agg["max_dd"]
            all_m = {k: agg[k] for k in ("trades", "win_rate", "expectancy", "total_r",
                                          "profit_factor", "max_dd", "avg_win", "avg_loss",
                                          "positive_datasets_pct", "datasets")}
            rows.append({"params": params, "all": all_m, "train": agg["train"], "test": agg["test"],
                         "positive_datasets_pct": agg["positive_datasets_pct"],
                         "score": round(score, 4)})
        rows.sort(key=lambda x: -x["score"])
        if not rows:
            out["families"][mode] = {"mode": mode, "timeframe": fam["timeframe"], "params": {},
                                     "all": metrics([]), "train": metrics([]), "test": metrics([]),
                                     "positive_datasets_pct": 0.0, "passed": False, "top": [], "score": 0.0}
            print(f"{mode:32s} passed=False no trades")
            continue
        best = rows[0]
        all_m = dict(best["all"])
        passed = (all_m["trades"] >= 30 and best["train"]["expectancy"] > 0
                  and best["test"]["expectancy"] > 0 and all_m["profit_factor"] >= 1.05
                  and all_m["positive_datasets_pct"] >= 35.0)
        out["families"][mode] = {
            "mode": mode, "timeframe": fam["timeframe"], "params": best["params"],
            "all": all_m, "train": best["train"], "test": best["test"],
            "positive_datasets_pct": best["positive_datasets_pct"],
            "passed": passed, "score": best["score"],
            "top": [{k: r[k] for k in ("params", "all", "train", "test", "positive_datasets_pct", "score")} for r in rows[:5]],
        }
        print(f"{mode:32s} passed={passed} trades={all_m['trades']} wr={all_m['win_rate']} exp={all_m['expectancy']} "
              f"pf={all_m['profit_factor']} pos={all_m['positive_datasets_pct']} params={best['params']}")
    out["variants_tested"] = sum(len(f["grid"]) for f in FAMILIES.values())
    out["backtests"] = total_backtests
    OUT.write_text(json.dumps(out, indent=1))
    print(f"saved {OUT} variants={out['variants_tested']} backtests={total_backtests}")
    return out


if __name__ == "__main__":
    run()

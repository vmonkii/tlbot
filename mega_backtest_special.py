#!/usr/bin/env python3
"""Mega backtest for the 8 special card strategies (expanded universe).

Modes:
  orb_retest_5m, orb_retest_momentum_5m, expansion_thrust_15m,
  false_sweep_reversal, ifvg_inversion, iob_inversion, hvn_absorption,
  ny_orb_1m_trail

Data: /tmp/mega_cache (15 futures + 10 FX + 10 crypto at 5m/15m/1h/4h/1d,
crypto resampled from Binance 1m; 1m crypto gz + 1m futures in /tmp/tick_cache
and /tmp/swarm_orbval_1m).

Method: exact card rules, honest fees and next-bar / tick-triggered fills,
same-bar stop-outs count as losses, no lookahead. Trades are collected across
all compatible datasets, sorted chronologically, and capped to the most recent
1000 trades (train = first 70%, test = last 30%). If fewer than 1000 exist on
the available data, the true count is reported with target_met=false.

Usage: .venv/bin/python mega_backtest_special.py [--modes m1,m2]
Checkpoint: data/mega_backtest_special.json (updated after every mode, retries
failed modes up to 3 times).
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import math
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, "/tmp")

import research_sniper as S  # noqa: E402
import swarm_filter_lab as F  # noqa: E402
import research_orderflow as OV  # noqa: E402

MEGA = Path("/tmp/mega_cache")
TICK = Path("/tmp/tick_cache")
ORBVAL1M = Path("/tmp/swarm_orbval_1m")
OUT = ROOT / "data" / "mega_backtest_special.json"
TARGET = 1000

CRYPTO_SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
               "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
FUT_SPECS = {
    "ES": (0.25, 12.5), "NQ": (0.25, 5.0), "YM": (1.0, 5.0),
    "RTY": (0.1, 5.0), "GC": (0.1, 10.0), "SI": (0.005, 25.0),
    "HG": (0.0005, 12.5), "CL": (0.01, 10.0), "BZ": (0.01, 10.0),
    "NG": (0.001, 10.0), "ZB": (1 / 32, 31.25), "ZN": (1 / 64, 15.625),
    "6E": (0.00005, 6.25), "6B": (0.0001, 6.25), "6J": (0.0000005, 6.25),
}
CRYPTO_TICKS = {"BTCUSDT": 0.01, "ETHUSDT": 0.01, "SOLUSDT": 0.01,
                "BNBUSDT": 0.01, "XRPUSDT": 0.0001, "DOGEUSDT": 0.00001,
                "ADAUSDT": 0.0001, "AVAXUSDT": 0.001, "LINKUSDT": 0.001,
                "LTCUSDT": 0.01}
FUT_TICKS = {k: v[0] for k, v in FUT_SPECS.items()}

_DATASET_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


# ------------------------------------------------------------------ helpers
def _round(x: float, nd: int = 3) -> float:
    try:
        v = float(x)
        if not math.isfinite(v):
            return 0.0
        return round(v, nd)
    except Exception:
        return 0.0


def _tick_for(name: str) -> float:
    root = name.split("_")[0].upper()
    if root in FUT_TICKS:
        return float(FUT_TICKS[root])
    if root in CRYPTO_TICKS:
        return float(CRYPTO_TICKS[root])
    if "_X_" in name.upper():
        return 0.001 if "JPY" in root else 0.00001
    return 0.0


def load_s_dataset(name: str) -> dict[str, Any]:
    """Load a /tmp/mega_cache dataset (full stem, e.g. ES_F_5m) into S prepared form."""
    if name in _DATASET_CACHE:
        return _DATASET_CACHE[name]
    p = MEGA / f"{name}.json"
    raw = json.loads(p.read_text())
    rows = np.array([[b["t"], b["o"], b["h"], b["l"], b["c"], b.get("v", 0) or 0]
                     for b in raw], dtype=np.float64)
    up = name.upper()
    tf = name.rsplit("_", 1)[-1]
    root = name.split("_")[0].upper()
    if root in CRYPTO_TICKS or "_USDT_" in up:
        asset, cost_frac, cost_abs = "crypto", 0.0012, 0.0
    elif "_X_" in up:
        asset, cost_frac, cost_abs = "fx", 0.00012, 0.0
    else:
        tick, tv = FUT_SPECS[root]
        asset, cost_frac = "futures", 0.0
        cost_abs = tick + 4.5 * tick / tv  # 0.5 tick slip/side + $4.5 round-trip commission
    d = S._mk_dataset(name, name, tf, asset, rows, cost_frac, cost_abs)
    d["tick_size"] = _tick_for(name)
    _DATASET_CACHE[name] = d
    return d


def datasets_for(tf: str, subset: str = "all") -> list[dict[str, Any]]:
    names = []
    for p in sorted(MEGA.glob(f"*_{tf}.json")):
        n = p.stem  # e.g. ES_F_5m, EURUSD_X_5m, BTCUSDT_5m
        if subset == "futures" and not n.endswith(f"_F_{tf}"):
            continue
        if subset == "expanded" and not (n.endswith(f"_F_{tf}") or f"_X_{tf}" in n or n.endswith(f"USDT_{tf}")):
            continue
        names.append(n)
    # futures, fx, then crypto (deterministic; final ordering is by trade time)
    names.sort(key=lambda n: (0 if n.endswith(f"_F_{tf}") else 1 if f"_X_{tf}" in n else 2, n))
    return [load_s_dataset(n) for n in names]


def metrics(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    ordered = sorted(trades, key=lambda t: (t.get("entry_time", 0), t.get("dataset", "")))
    r = np.array([float(t["r"]) for t in ordered], dtype=float)
    wins = r[r > 0]
    losses = r[r <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    pf = gw / gl if gl > 0 else (999.0 if gw > 0 else 0.0)
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq))
    return {
        "trades": int(len(r)),
        "win_rate": _round(100.0 * len(wins) / len(r), 2) if len(r) else 0.0,
        "expectancy": _round(float(r.mean()), 4) if len(r) else 0.0,
        "profit_factor": _round(pf, 3),
        "total_r": _round(float(r.sum()), 2),
        "max_dd": _round(dd, 2),
        "avg_win": _round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss": _round(float(losses.mean()), 3) if len(losses) else 0.0,
    }


def _split_metrics(trades: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    ordered = sorted(trades, key=lambda t: (t.get("entry_time", 0), t.get("dataset", "")))
    cut = int(len(ordered) * 0.7)
    return ordered, metrics(ordered[:cut]), metrics(ordered[cut:])


def summarize(trades: list[dict[str, Any]], params: dict[str, Any], universe: str,
              note: str, cap: int = TARGET) -> dict[str, Any]:
    """Chronological 70/30 split; cap to most recent `cap` trades when more exist."""
    ordered = sorted(trades, key=lambda t: (t.get("entry_time", 0), t.get("dataset", "")))
    total_available = len(ordered)
    if cap and len(ordered) > cap:
        ordered = ordered[-cap:]
    allm = metrics(ordered)
    train_m = metrics(ordered[: int(len(ordered) * 0.7)])
    test_m = metrics(ordered[int(len(ordered) * 0.7):])
    ds_used = sorted({str(t["dataset"]) for t in ordered if t.get("dataset")})
    ds_sum: dict[str, float] = {}
    for t in ordered:
        if t.get("dataset"):
            ds_sum[str(t["dataset"])] = ds_sum.get(str(t["dataset"]), 0.0) + float(t["r"])
    n_pos_ds = sum(1 for v in ds_sum.values() if v > 0)
    pos_pct = round(100.0 * n_pos_ds / max(1, len(ds_used)), 1) if ds_used else 0.0
    return {
        **allm,
        "positive_datasets_pct": pos_pct,
        "datasets": len(ds_used),
        "datasets_used": ds_used,
        "target_met": bool(len(ordered) >= TARGET),
        "sample_note": (f"{len(ordered)} most recent trades kept chronologically"
                        if total_available > len(ordered)
                        else "all available trades used"),
        "total_available": int(total_available),
        "train": train_m,
        "test": test_m,
        "universe": universe,
        "params": params,
        "note": note,
    }


def _mk_trade(d: dict[str, Any], setup: dict[str, Any], tr: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataset": d["name"], "asset": d.get("asset", ""), "tf": d.get("tf", ""),
        "entry_time": int(tr.get("entry_time", setup.get("entry_time", 0))),
        "exit_time": int(tr.get("exit_time", 0)),
        "r": float(tr["r"]), "side": int(tr.get("side", setup.get("side", 0))),
        "reason": tr.get("reason", ""),
    }


# ------------------------------------------------------ 1/2: ORB retest 5m
ORB_RANGE_START = 570      # 09:30 ET
ORB_RANGE_END = 630        # 10:30 ET
ORB_CUTOFF = 660           # 11:00 ET
ORB_MAX_WIDTH_ATR = 6.0
ORB_STOP_BUF_ATR = 0.6
ORB_TRIGGER_EXTRA_SLIP_TICKS = 0.5
ORB_PENETRATION_TICKS = 1.0


def orb_card_setups(d: dict[str, Any], momentum: bool) -> list[dict[str, Any]]:
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    atr, et_min, rth, et_day = d["atr"], d["et_min"], d["rth"], d["et_day"]
    ema50, ema200 = d["ema50"], d["ema200"]
    tick = float(d.get("tick_size", 0.0) or 0.0)
    if tick <= 0:
        return []
    n = len(c)
    starts = np.r_[0, np.flatnonzero(et_day[1:] != et_day[:-1]) + 1]
    ends = np.r_[starts[1:], n]
    out: list[dict[str, Any]] = []
    for a, b in zip(starts, ends):
        dm = et_min[a:b]
        ridx = np.flatnonzero((dm >= ORB_RANGE_START) & (dm < ORB_RANGE_END))
        if len(ridx) != 12:      # 12 completed 5m bars in 09:30-10:30 ET
            continue
        ridx = ridx + a
        if not np.all(rth[ridx]):
            continue
        rhi, rlo = float(np.max(h[ridx])), float(np.min(l[ridx]))
        rng = rhi - rlo
        if not rng > 0:
            continue
        atr_end = float(atr[ridx[-1]])
        if not np.isfinite(atr_end) or atr_end <= 0 or rng > ORB_MAX_WIDTH_ATR * atr_end:
            continue
        post = np.flatnonzero((dm >= ORB_RANGE_END) & (dm < ORB_CUTOFF)) + a
        post = post[rth[post]]
        if len(post) == 0:
            continue
        bi = None
        s = 0
        for ii in post:
            i = int(ii)
            if c[i] > rhi:
                ss = 1
            elif c[i] < rlo:
                ss = -1
            else:
                continue
            if ss > 0 and not (ema50[i] > ema200[i]):
                continue
            if ss < 0 and not (ema50[i] < ema200[i]):
                continue
            bi, s = i, ss
            break
        if bi is None:
            continue
        atrb = float(atr[bi])
        if not np.isfinite(atrb) or atrb <= 0:
            continue
        if momentum:
            # Causal first-hour direction: close of the 10:30 ET hour vs 09:30 open.
            fh_bars = ridx[(et_min[ridx] >= ORB_RANGE_START) & (et_min[ridx] < ORB_RANGE_END)]
            if len(fh_bars):
                fh_close = float(c[int(fh_bars[-1])])
                rth_op = float(d["rth_open"][bi]) if np.isfinite(d["rth_open"][bi]) else float(o[int(ridx[0])])
                if s * (fh_close - rth_op) < 0:
                    continue
            if bi < 20 or not (atrb >= 1.063 * float(atr[bi - 20])):
                continue
        j = bi + 1
        if j >= n or et_day[j] != et_day[bi] or not rth[j]:
            continue
        if s > 0:
            trig = rhi - ORB_PENETRATION_TICKS * tick
            if l[j] > trig:
                continue
            fill = min(float(o[j]), trig) + ORB_TRIGGER_EXTRA_SLIP_TICKS * tick
        else:
            trig = rlo + ORB_PENETRATION_TICKS * tick
            if h[j] < trig:
                continue
            fill = max(float(o[j]), trig) - ORB_TRIGGER_EXTRA_SLIP_TICKS * tick
        stop = (rlo - ORB_STOP_BUF_ATR * atrb) if s > 0 else (rhi + ORB_STOP_BUF_ATR * atrb)
        risk = (fill - stop) if s > 0 else (stop - fill)
        if not (risk > 0 and risk < fill * 0.10):
            continue
        stp = {
            "ds": d["name"], "symbol": d["symbol"], "tf": "5m", "kind": "orb",
            "decision_i": int(bi), "entry_i": int(j), "side": int(s),
            "entry": float(fill), "stop": float(stop), "limit": True,
            "decision_time": int(t[bi]), "entry_time": int(t[j]),
            "meta": {"range_hi": rhi, "range_lo": rlo, "width_atr": rng / atr_end},
            "params": {},
        }
        out.append(stp)
    return out


def run_orb_retest(tf: str = "5m") -> dict[str, Any]:
    base_params = {
        "range_start_et": 570, "range_end_et": 630, "breakout_cutoff_et": 660,
        "max_width_atr": 6.0, "stop_buffer_atr": 0.6, "rr": 0.5,
        "ema_fast": 50, "ema_slow": 200, "penetration_ticks": 1,
        "extra_slip_ticks": 0.5, "one_per_day": True, "eod_flat": True,
    }
    mom_params = {
        **base_params, "rr": 1.25, "partial_at_r": 0.5, "partial_fraction": 0.33,
        "trail_at_r": 0.5, "trail_distance_r": 0.5, "first_hour_align": True,
        "atr_expansion_min": 1.063,
    }
    mg_base = {"rr": 0.5, "hold": 10000, "trail_after": 0.0, "trail_r": 0.0,
               "eod_exit": True}
    mg_mom = {"rr": 1.25, "hold": 10000, "trail_after": 0.5, "trail_r": 0.5,
              "partials": ((0.5, 0.33),), "eod_exit": True}

    def collect(ds: list[dict[str, Any]], momentum: bool) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        for d in ds:
            mg = mg_mom if momentum else mg_base
            for stp in orb_card_setups(d, momentum):
                tr = F.simulate_setup(d, stp, mg)
                if tr is not None:
                    trades.append(_mk_trade(d, stp, tr))
        return trades

    all_ds = datasets_for(tf, "expanded")
    fut_ds = datasets_for(tf, "futures")
    fut_trades = collect(fut_ds, False)
    all_trades = collect(all_ds, False)
    note = ("Tick-triggered market variant (1 tick through broken range edge, +0.5 tick "
            "slippage); range width <=6xATR14; stop opposite edge -/+0.6 ATR14; target 0.5R "
            "full exit; EOD flat; 1 trade/market/day; EMA50/200 alignment. Futures-only is "
            "the live-gated universe; expanded adds FX/crypto where the mechanics are "
            "applicable but live mode skips them (FX failed validation).")
    result = summarize(all_trades, base_params,
                       "Expanded: 15 futures + 10 FX + 10 crypto 5m (crypto 180d, FX 84d, futures 70d)",
                       note)
    fo = summarize(fut_trades, base_params,
                   "Futures-only: 15 US futures 5m, ~70 days (live-gated universe)", note)
    result["futures_only"] = fo
    return result


def run_orb_retest_momentum(tf: str = "5m") -> dict[str, Any]:
    # Reuse setup/simulation but with momentum filters and smart exit.
    base_params = {
        "range_start_et": 570, "range_end_et": 630, "breakout_cutoff_et": 660,
        "max_width_atr": 6.0, "stop_buffer_atr": 0.6, "rr": 1.25,
        "partial_at_r": 0.5, "partial_fraction": 0.33, "trail_at_r": 0.5,
        "trail_distance_r": 0.5, "first_hour_align": True, "atr_expansion_min": 1.063,
        "ema_fast": 50, "ema_slow": 200, "penetration_ticks": 1,
        "extra_slip_ticks": 0.5, "one_per_day": True, "eod_flat": True,
    }
    mg = {"rr": 1.25, "hold": 10000, "trail_after": 0.5, "trail_r": 0.5,
          "partials": ((0.5, 0.33),), "eod_exit": True}

    def collect(ds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        trades = []
        for d in ds:
            for stp in orb_card_setups(d, True):
                tr = F.simulate_setup(d, stp, mg)
                if tr is not None:
                    trades.append(_mk_trade(d, stp, tr))
        return trades

    all_trades = collect(datasets_for(tf, "expanded"))
    fut_trades = collect(datasets_for(tf, "futures"))
    note = ("Same tick-triggered ORB retest as base + causal first-hour direction alignment + "
            "ATR14(breakout) >= 1.063 x ATR14 20 bars earlier; 33% partial at +0.5R, 1.25R "
            "target on rest, 0.5R trail after +0.5R, EOD flat. Futures-only is live-gated; "
            "expanded adds FX/crypto mechanically only.")
    params_out = dict(base_params)
    result = summarize(all_trades, params_out,
                       "Expanded: 15 futures + 10 FX + 10 crypto 5m (crypto 180d, FX 84d, futures 70d)",
                       note)
    result["futures_only"] = summarize(
        fut_trades, params_out, "Futures-only: 15 US futures 5m, ~70 days (live-gated universe)", note)
    return result


# ------------------------------------------------ 3: expansion thrust 15m
EXP_15_PARAMS = dict(F.TEXP_15)
EXP_15_SMART = {"rr": 4.0, "hold": 16, "trail_after": 0.0, "trail_r": 0.0,
                "partials": ((0.5, 0.33),), "adds": ((1.0, 0.25),), "eod_exit": False}


def _expansion_gate(stp: dict[str, Any], d: dict[str, Any]) -> bool:
    # Avoid-loss filter: (EMA50 - EMA200) / ATR14 <= 0.642 at signal close.
    if float(stp["regime"]["trend_spread"]) > 0.642:
        return False
    analog = stp.get("analog", {}).get("16", {})
    a10 = analog.get("10")
    if a10:
        return a10["fam"] >= 0.30 and a10["wr"] >= 0.45
    meta = analog.get("meta", {})
    # <10 past analogs: unfiltered warm-up pass.
    return int(meta.get("n_pool", 0)) < 10


def _run_expansion(ds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    for d in ds:
        setups = F.texpand_setups(d, EXP_15_PARAMS)
        if not setups:
            continue
        F.compute_analog_stats([d], {d["name"]: setups}, "15m", (570, 720), 16,
                               K_list=(10,), embargo_ms=86_400_000, min_pool=10)
        busy = -1
        day_taken: set[int] = set()
        for stp in setups:
            di = int(stp["decision_i"])
            ei = int(stp["entry_i"])
            if di < busy:
                continue
            day = int(d["et_day"][ei])
            if day in day_taken:
                continue
            if not _expansion_gate(stp, d):
                continue
            tr = F.simulate_setup(d, stp, EXP_15_SMART)
            if tr is None:
                continue
            day_taken.add(day)
            busy = int(tr["exit_i"])
            trades.append(_mk_trade(d, stp, tr))
    return trades


def run_expansion_thrust(tf: str = "15m") -> dict[str, Any]:
    params = {
        "session_start_et": 570, "session_end_et": 720, "body_atr": 1.4,
        "range_atr": 1.5, "close_frac": 0.7, "rsi_max": 80, "trend_spread_max": 0.642,
        "roc_bars": 8, "stop_buffer_atr": 0.15, "rr": 4.0, "max_hold_bars": 16,
        "partial_at_r": 0.5, "partial_fraction": 0.33, "scale_in_at_r": 1.0,
        "scale_in_fraction": 0.25, "analog_k": 10, "analog_fam_min": 0.30,
        "analog_wr_min": 0.45, "one_per_day": True,
    }
    all_trades = _run_expansion(datasets_for(tf, "expanded"))
    fut_trades = _run_expansion(datasets_for(tf, "futures"))
    note = ("15m 09:30-12:00 ET thrust: EMA20>EMA50>EMA200 + 8-bar ROC, body>=1.4 ATR14, "
            "range>=1.5 ATR14, close top/bottom 30%, RSI14 <=80 long / >=20 short; stop "
            "signal bar -/+0.15 ATR14; target 4R or 16 bars; trend spread <=0.642; "
            "same-market causal analog filter K=10, family similarity >=0.30, weighted "
            "analog WR >=0.45 (<10 past analogs passes warm-up); smart exits 33% partial "
            "at +0.5R, 25% add at next bar open after +1R. Futures-only is live-gated; "
            "expanded adds FX/crypto mechanically only.")
    result = summarize(all_trades, params,
                       "Expanded: 15 futures + 10 FX + 10 crypto 15m (crypto 180d, FX 84d, futures 70d)",
                       note)
    result["futures_only"] = summarize(
        fut_trades, params, "Futures-only: 15 US futures 15m, ~70 days (live-gated universe)", note)
    return result


# ------------------------------------------- 4-6: all-day 5m close-only modes
def _sim_trail_after(d: dict[str, Any], i: int, side: int, stop: float,
                     max_hold: int, trail_after_r: float = 1.0,
                     trail_r: float = 0.8) -> dict[str, Any] | None:
    """Next-bar-open entry, intrabar stop (conservative), R-trail, no target."""
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = len(c)
    entry_i = i + 1
    if entry_i >= n:
        return None
    entry = float(o[entry_i])
    risk = (entry - stop) if side > 0 else (stop - entry)
    if not (risk > 0 and risk < entry * 0.25):
        return None
    cost = d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry
    last = min(n - 1, entry_i + int(max_hold))
    cur_stop = float(stop)
    best = entry
    exit_i = last
    exit_px = float(c[last])
    reason = "time"
    for j in range(entry_i, last + 1):
        oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
        if side > 0:
            if oj <= cur_stop:
                exit_i, exit_px, reason = j, oj, "stop"
                break
            if lj <= cur_stop:
                exit_i, exit_px, reason = j, cur_stop, "stop"
                break
            best = max(best, hj)
            if best >= entry + trail_after_r * risk:
                cur_stop = max(cur_stop, best - trail_r * risk)
        else:
            if oj >= cur_stop:
                exit_i, exit_px, reason = j, oj, "stop"
                break
            if hj >= cur_stop:
                exit_i, exit_px, reason = j, cur_stop, "stop"
                break
            best = min(best, lj)
            if best <= entry - trail_after_r * risk:
                cur_stop = min(cur_stop, best + trail_r * risk)
    r = (side * (exit_px - entry) - cost) / risk
    return {"entry_time": int(t[entry_i]), "exit_time": int(t[exit_i]),
            "r": float(r), "side": int(side), "reason": reason, "dataset": d["name"]}


def _signals_false_sweep(d: dict[str, Any]) -> list[tuple[int, int, float]]:
    c, atr, ema200 = d["c"], d["atr"], d["ema200"]
    n = len(c)
    out: list[tuple[int, int, float]] = []
    if n < 30:
        return out
    # rolling prior range of 20 closes ending at i-2 (excludes sweep bar i-1 and signal bar i)
    s = pd.Series(c)
    pl = s.rolling(20).min().shift(2).to_numpy()
    ph = s.rolling(20).max().shift(2).to_numpy()
    long_m = ((c[1:-1] <= pl[2:]) & (c[2:] > pl[2:])
              & (c[2:] > c[1:-1] + 0.2 * atr[2:]) & (c[2:] > ema200[2:]))
    short_m = ((c[1:-1] >= ph[2:]) & (c[2:] < ph[2:])
               & (c[2:] < c[1:-1] - 0.2 * atr[2:]) & (c[2:] < ema200[2:]))
    li = np.flatnonzero(long_m) + 2
    si = np.flatnonzero(short_m) + 2
    for i in li:
        i = int(i)
        stop = float(np.min(c[max(0, i - 3): i + 1])) - 0.5 * float(atr[i])
        out.append((i, 1, stop))
    for i in si:
        i = int(i)
        stop = float(np.max(c[max(0, i - 3): i + 1])) + 0.5 * float(atr[i])
        out.append((i, -1, stop))
    out.sort(key=lambda x: x[0])
    return out


def _signals_inversion(d: dict[str, Any], mode: str) -> list[tuple[int, int, float]]:
    """Incremental causal close-only inverse FVG / inverse OB zone engine.

    Mirrors bot.strategy._allday_signal: zones need a 3-bar close gap > 0.8 ATR
    (iFVG) or 3-bar close impulse > 1.0 ATR from the last opposite close body
    (iOB); they must be at least 3 bars old before inversion/retest; inversion
    is a close through the far side; entry is the first close back inside the
    inverted zone rejecting by 0.15 ATR in the EMA200 direction; stop is the far
    side / recent 3 closes +/- 0.3 ATR. ATR for zone formation uses the ATR at
    the formation bar (known then); trigger uses ATR at the signal bar.
    """
    o, h, l, c, atr, ema200 = d["o"], d["h"], d["l"], d["c"], d["atr"], d["ema200"]
    n = len(c)
    out: list[tuple[int, int, float]] = []
    zones: list[list[Any]] = []  # [d, lo, hi, formed, inv_idx or None, consumed]
    for i in range(4, n):
        ci = float(c[i])
        # Form new zones from completed bar i.
        A = max(float(atr[i]), 1e-12)
        if mode == "ifvg_inversion":
            if i >= 5:
                c2, c1 = float(c[i - 2]), float(c[i - 1])
                if ci - c2 > 0.8 * A and c1 > c2 and ci > c1:
                    zones.append([1, c2, ci, i, None, False])
                elif c2 - ci > 0.8 * A and c1 < c2 and ci < c1:
                    zones.append([-1, ci, c2, i, None, False])
        else:  # iob_inversion
            if i >= 6:
                c3 = float(c[i - 3])
                if ci - c3 > 1.0 * A:
                    for j in range(i - 1, max(i - 5, 1), -1):
                        if c[j] < c[j - 1]:
                            lo, hi = min(float(c[j]), float(c[j - 1])), max(float(c[j]), float(c[j - 1]))
                            zones.append([1, lo, hi, i, None, False])
                            break
                elif c3 - ci > 1.0 * A:
                    for j in range(i - 1, max(i - 5, 1), -1):
                        if c[j] > c[j - 1]:
                            lo, hi = min(float(c[j]), float(c[j - 1])), max(float(c[j]), float(c[j - 1]))
                            zones.append([-1, lo, hi, i, None, False])
                            break
        if len(zones) > 60:
            zones = zones[-60:]
        # Drop zones older than 140 bars (live rebuilds from last 140 closes).
        if zones and zones[0][3] < i - 140:
            zones = [z for z in zones if z[3] >= i - 140]
        prev = float(c[i - 1])
        A_sig = max(float(atr[i]), 1e-12)
        for z in zones:
            zd, lo, hi, formed, inv, consumed = z
            if consumed or formed >= i - 2:
                continue
            if inv is None:
                if (zd == 1 and ci < lo) or (zd == -1 and ci > hi):
                    z[4] = i
                continue
            in_zone = lo <= ci <= hi
            if zd == 1 and in_zone and ci < prev - 0.15 * A_sig and (not np.isfinite(ema200[i]) or ci < ema200[i]):
                stop = max(hi, float(np.max(c[max(0, i - 2): i + 1]))) + 0.3 * A_sig
                z[5] = True
                out.append((i, -1, stop))
                break
            if zd == -1 and in_zone and ci > prev + 0.15 * A_sig and (not np.isfinite(ema200[i]) or ci > ema200[i]):
                stop = min(lo, float(np.min(c[max(0, i - 2): i + 1]))) - 0.3 * A_sig
                z[5] = True
                out.append((i, 1, stop))
                break
    return out


def run_all_day(mode: str, tf: str = "5m") -> dict[str, Any]:
    params = {
        "false_sweep_reversal": {"lookback": 20, "reclaim_atr": 0.2, "stop_atr": 0.5,
                                 "trend": "ema200", "trail_r": 0.8, "trail_after_r": 1.0,
                                 "max_hold": 36},
        "ifvg_inversion": {"gap_atr": 0.8, "reject_atr": 0.15, "stop_atr": 0.3,
                           "trend": "ema200", "trail_r": 0.8, "trail_after_r": 1.0,
                           "max_hold": 48},
        "iob_inversion": {"impulse_atr": 1.0, "reject_atr": 0.15, "stop_atr": 0.3,
                          "trend": "ema200", "trail_r": 0.8, "trail_after_r": 1.0,
                          "max_hold": 48},
    }[mode]
    max_hold = int(params["max_hold"])
    ds = datasets_for(tf, "expanded")
    trades: list[dict[str, Any]] = []
    for d in ds:
        if mode == "false_sweep_reversal":
            sigs = _signals_false_sweep(d)
        else:
            sigs = _signals_inversion(d, mode)
        busy = -1
        taken = 0
        for i, side, stop in sigs:
            if i < busy:
                continue
            tr = _sim_trail_after(d, i, side, stop, max_hold, 1.0, 0.8)
            if tr is None:
                continue
            busy = i + 1 + 10          # replaced below by actual exit index via timestamps
            # map exit index from exit_time for busy blocking
            ex_i = int(np.searchsorted(d["t"], tr["exit_time"], side="left"))
            busy = ex_i
            trades.append({
                "dataset": d["name"], "entry_time": tr["entry_time"],
                "exit_time": tr["exit_time"], "r": tr["r"], "side": side,
                "reason": tr["reason"],
            })
            taken += 1
            if taken >= 3000:       # plenty for chronological 1000-trade cap
                break
    note = {
        "false_sweep_reversal": (
            "5m all-day close-only false sweep: prior 20 closes range (excluding sweep bar), "
            "prev close sweeps range edge, current close reclaims by >=0.2 ATR and agrees "
            "with EMA200; stop extreme of last 4 closes -/+0.5 ATR; trail 0.8R behind best "
            "after +1R, no fixed target, max hold 36 bars; next-bar-open entry, intrabar "
            "H/L stop, fees included."),
        "ifvg_inversion": (
            "5m all-day close-only inverse FVG: 3-bar close gap >=0.8 ATR, inverted on close "
            "through far side, first close back inside zone rejecting by 0.15 ATR in EMA200 "
            "direction; stop far side / last 3 closes +/-0.3 ATR; trail 0.8R after +1R, max "
            "hold 48 bars; next-bar-open entry, fees included."),
        "iob_inversion": (
            "5m all-day close-only inverse order block: 3-bar close impulse >=1.0 ATR, block "
            "= body of last opposite close, inverted on close through far side, first close "
            "back inside block rejecting by 0.15 ATR in EMA200 direction; stop far side / "
            "last 3 closes +/-0.3 ATR; trail 0.8R after +1R, max hold 48 bars; next-bar-open "
            "entry, fees included."),
    }[mode]
    return summarize(trades, params,
                     "Expanded: 15 futures + 10 FX + 10 crypto 5m (crypto 180d, FX 84d, futures 70d)",
                     note)


# ----------------------------------------------------- 7: HVN absorption 15m
def run_hvn(tf: str = "15m") -> dict[str, Any]:
    fv = OV.FINAL_VARIATION
    sp = {k: fv[k] for k in ("N", "k", "top_n", "eff", "clv", "pattern", "trend", "D",
                             "widen", "touch", "profile_mode")}
    ex = {k: fv[k] for k in ("stop_mode", "stop_buf", "exit_mode", "target_mode", "rr",
                             "hold", "one_per_level", "trail_act", "trail_r")}
    session = str(fv["session"])
    trades: list[dict[str, Any]] = []
    for p in sorted(MEGA.glob(f"*_{tf}.json")):
        name = p.stem
        up = name.upper()
        if not (name.endswith(f"_F_{tf}") or f"_X_{tf}" in name or name.endswith(f"USDT_{tf}")):
            continue
        raw = json.loads(p.read_text())
        if len(raw) < 300:
            continue
        root = name.split("_")[0].upper()
        if root in CRYPTO_TICKS or "_USDT_" in up:
            asset, cost_frac, cost_abs = "crypto", 0.0012, 0.0
        elif "_X_" in up:
            asset, cost_frac, cost_abs = "fx", 0.00012, 0.0
        else:
            tick, tv = FUT_SPECS[root]
            asset, cost_frac, cost_abs = "futures", 0.0, tick + 4.5 * tick / tv
        d = {
            "name": name, "symbol": name, "tf": tf, "asset": asset,
            "t": np.array([b["t"] for b in raw], dtype=np.int64),
            "o": np.array([b["o"] for b in raw], dtype=np.float64),
            "h": np.array([b["h"] for b in raw], dtype=np.float64),
            "l": np.array([b["l"] for b in raw], dtype=np.float64),
            "c": np.array([b["c"] for b in raw], dtype=np.float64),
            "v": np.array([b.get("v", 0) or 0 for b in raw], dtype=np.float64),
            "cost_frac": cost_frac, "cost_abs": cost_abs,
            "start": int(raw[0]["t"]), "end": int(raw[-1]["t"]),
        }
        OV.prepare(d)
        OV._apply_range_activity([d])      # live preset uses bar range as volume/activity proxy
        sig = OV.build_signals(d, sp, session=session)
        trs = OV.simulate(d, sig, {**sp, **ex})
        for tr in trs:
            trades.append({
                "dataset": name, "entry_time": int(tr["entry_t"]),
                "exit_time": int(tr["exit_t"]), "r": float(tr["r"]),
                "side": 0, "reason": tr.get("reason", ""),
            })
    params = {**sp, **ex, "session": session, "volume_proxy": "bar_range"}
    note = ("15m HVN absorption range-activity proxy: prior 48 bars, 24 bins, peaks >=1.0x "
            "average, top 3, widened zone, touch 0.15 ATR; weekdays 08:00-12:00 ET; down bar "
            "with activity >=1.0x prior 20-bar average and CLV>=0.60 testing HVN zone -> buy "
            "next open, mirror for shorts; stop zone edge/bar extreme +/-2.0 ATR14; target 3R; "
            "max hold 48 bars; one trade per level/day; fees included. No true tick/DOM "
            "footprint: bar range is the activity proxy.")
    return summarize(trades, params,
                     "Expanded: 15 futures + 10 FX + 10 crypto 15m (crypto 180d, FX 84d, futures 70d)",
                     note)


# ------------------------------------------------------- 8: NY ORB 1m trail
def _sim_orb1m_trade(d: dict[str, Any], i: int, side: int, stop: float,
                     max_hold: int = 120) -> dict[str, Any] | None:
    o, h, l, c, t = d["o"], d["h"], d["l"], d["c"], d["t"]
    n = len(c)
    entry_i = i + 1
    if entry_i >= n:
        return None
    entry = float(o[entry_i])
    risk = (entry - stop) if side > 0 else (stop - entry)
    if not (risk > 0 and risk < entry * 0.10):
        return None
    cost = d["cost_abs"] if d["cost_abs"] > 0 else d["cost_frac"] * entry
    last = min(n - 1, entry_i + max_hold)
    cur_stop = float(stop)
    best = entry
    exit_i = last
    exit_px = float(c[last])
    reason = "time"
    for j in range(entry_i, last + 1):
        oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
        if side > 0:
            if oj <= cur_stop:
                exit_i, exit_px, reason = j, oj, "stop"
                break
            if lj <= cur_stop:
                exit_i, exit_px, reason = j, cur_stop, "stop"
                break
            best = max(best, hj)
            if best >= entry + 1.0 * risk:
                cur_stop = max(cur_stop, best - 0.8 * risk)
        else:
            if oj >= cur_stop:
                exit_i, exit_px, reason = j, oj, "stop"
                break
            if hj >= cur_stop:
                exit_i, exit_px, reason = j, cur_stop, "stop"
                break
            best = min(best, lj)
            if best <= entry - 1.0 * risk:
                cur_stop = min(cur_stop, best + 0.8 * risk)
    r = (side * (exit_px - entry) - cost) / risk
    return {"entry_time": int(t[entry_i]), "exit_time": int(t[exit_i]),
            "r": float(r), "side": int(side), "reason": reason}


def _orb1m_dataset(name: str, raw: list[dict[str, Any]], asset: str,
                   cost_frac: float, cost_abs: float) -> dict[str, Any]:
    d = {
        "name": name, "tf": "1m", "asset": asset,
        "t": np.array([int(b["t"]) for b in raw], dtype=np.int64),
        "o": np.array([float(b["o"]) for b in raw], dtype=np.float64),
        "h": np.array([float(b["h"]) for b in raw], dtype=np.float64),
        "l": np.array([float(b["l"]) for b in raw], dtype=np.float64),
        "c": np.array([float(b["c"]) for b in raw], dtype=np.float64),
        "cost_frac": float(cost_frac), "cost_abs": float(cost_abs),
    }
    return d


def _run_orb1m_one(d: dict[str, Any]) -> list[dict[str, Any]]:
    t = d["t"]; o, c = d["o"], d["c"]
    n = len(c)
    if n < 100:
        return []
    idx = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    et_min = (idx.hour * 60 + idx.minute).to_numpy(dtype=np.int32)
    et_day = pd.factorize(idx.normalize())[0].astype(np.int32)
    # 5m completed closes aligned to epoch 5m buckets.
    bucket = (t // 300_000).astype(np.int64)
    # last close per 5m bucket, chronological
    ub, first_pos = np.unique(bucket, return_index=True)
    # last position for each bucket
    ends = np.r_[first_pos[1:], n]
    closes5 = c[ends - 1]
    ema8 = pd.Series(closes5).ewm(span=8, adjust=False).mean().to_numpy()
    ema21 = pd.Series(closes5).ewm(span=21, adjust=False).mean().to_numpy()
    # bucket index for each bar (position in ub)
    bidx = np.searchsorted(ub, bucket)
    # completed 5m bucket for bar close at t+60000: last bucket whose end <= t+60000
    end_ms = t + 60_000
    last_completed_bucket_key = end_ms // 300_000 - 1
    lc = np.searchsorted(ub, last_completed_bucket_key, side="right") - 1
    ok_trend = lc >= 21
    e8 = np.where(ok_trend, ema8[np.clip(lc, 0, len(ema8) - 1)], np.nan)
    e21 = np.where(ok_trend, ema21[np.clip(lc, 0, len(ema21) - 1)], np.nan)
    # day starts
    starts = np.r_[0, np.flatnonzero(et_day[1:] != et_day[:-1]) + 1]
    ends_d = np.r_[starts[1:], n]
    out: list[dict[str, Any]] = []
    for a, b in zip(starts, ends_d):
        dm = et_min[a:b]
        ridx = np.flatnonzero((dm >= 570) & (dm < 615))
        if len(ridx) < 30:
            continue
        ridx = ridx + a
        rhi, rlo = float(np.max(c[ridx])), float(np.min(c[ridx]))
        if not (rhi > rlo):
            continue
        win = np.flatnonzero((dm >= 615) & (dm < 810)) + a
        if len(win) == 0:
            continue
        for ii in win:
            i = int(ii)
            if not ok_trend[i] or not (np.isfinite(e8[i]) and np.isfinite(e21[i])):
                continue
            ci = float(c[i])
            side = 0
            if ci > rhi and e8[i] > e21[i]:
                side = 1
            elif ci < rlo and e8[i] < e21[i]:
                side = -1
            if side == 0:
                continue
            stop = rlo if side > 0 else rhi
            tr = _sim_orb1m_trade(d, i, side, stop, 120)
            if tr is not None:
                out.append({"dataset": d["name"], **tr})
            break   # one trade per symbol/day
    return out


def run_ny_orb_1m() -> dict[str, Any]:
    params = {"range_min": 45, "trend": "5m_ema8_21", "trail_r": 0.8,
              "trail_after_r": 1.0, "max_hold_min": 120,
              "entry_start_et": "10:15", "entry_cutoff_et": "13:30"}
    trades: list[dict[str, Any]] = []
    ds_names: list[str] = []
    # Crypto 1m: 10 symbols x 180 days.
    for sym in CRYPTO_SYMS:
        p = TICK / f"{sym}_1m.json.gz"
        if not p.exists():
            continue
        with gzip.open(p, "rt") as fh:
            rows = json.load(fh)
        raw = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4]} for r in rows]
        d = _orb1m_dataset(f"{sym}_1m", raw, "crypto", 0.0012, 0.0)
        trs = _run_orb1m_one(d)
        ds_names.append(f"{sym}_1m")
        trades.extend(trs)
    # 1m futures (~8 days, 15 roots) if present.
    if ORBVAL1M.is_dir():
        for p in sorted(ORBVAL1M.glob("*_1m.json")):
            root = p.name.split("_")[0].upper()
            if root not in FUT_SPECS:
                continue
            raw = json.loads(p.read_text())
            tick, tv = FUT_SPECS[root]
            d = _orb1m_dataset(f"{root}_F_1m", raw, "futures", 0.0, tick + 4.5 * tick / tv)
            trs = _run_orb1m_one(d)
            ds_names.append(f"{root}_F_1m")
            trades.extend(trs)
    note = ("1m NY ORB: highest/lowest completed 1m closes 09:30-10:15 ET (>=30 bars), "
            "5m EMA8/21 trend filter, first aligned 1m close outside range between 10:15 "
            "and 13:30 ET, one trade/symbol/day; stop opposite range edge; trail 0.8R "
            "behind best after +1R, no fixed target, max hold 120 bars; next-bar-open "
            "entry, intrabar stop, fees included. Universe: 10 Binance crypto symbols "
            "(180d) + 15 US futures (about 8 days).")
    res = summarize(trades, params,
                    f"1m crypto {len(CRYPTO_SYMS)} symbols 180d + futures 1m ~8d", note)
    res["datasets"] = len(ds_names)
    res["datasets_used"] = sorted({t['dataset'] for t in sorted(trades, key=lambda x: x['entry_time'])[-TARGET:]})
    return res


# --------------------------------------------------------------- orchestration
RUNNERS = {
    "orb_retest_5m": lambda: run_orb_retest("5m"),
    "orb_retest_momentum_5m": lambda: run_orb_retest_momentum("5m"),
    "expansion_thrust_15m": lambda: run_expansion_thrust("15m"),
    "false_sweep_reversal": lambda: run_all_day("false_sweep_reversal", "5m"),
    "ifvg_inversion": lambda: run_all_day("ifvg_inversion", "5m"),
    "iob_inversion": lambda: run_all_day("iob_inversion", "5m"),
    "hvn_absorption": lambda: run_hvn("15m"),
    "ny_orb_1m_trail": run_ny_orb_1m,
}


def load_checkpoint() -> dict[str, Any]:
    if OUT.exists():
        try:
            d = json.loads(OUT.read_text())
            if isinstance(d, dict) and isinstance(d.get("modes"), dict):
                return d
        except Exception:
            pass
    return {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            "target_trades": TARGET, "modes": {}}


def save_checkpoint(cp: dict[str, Any]) -> None:
    cp["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(cp, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default="", help="comma list; default all")
    ap.add_argument("--force", action="store_true", help="rerun modes already in the checkpoint")
    args = ap.parse_args()
    modes = [m.strip() for m in args.modes.split(",") if m.strip()] or list(RUNNERS)
    cp = load_checkpoint()
    for mode in modes:
        if mode not in RUNNERS:
            print("unknown mode", mode, flush=True)
            continue
        if mode in cp.get("modes", {}) and not args.force:
            print(f"[{mode}] skip cached", flush=True)
            continue
        last_exc = None
        for attempt in range(1, 4):
            try:
                t0 = time.time()
                print(f"[{mode}] start attempt {attempt}", flush=True)
                res = RUNNERS[mode]()
                cp["modes"][mode] = res
                save_checkpoint(cp)
                tr = res.get("train", {})
                te = res.get("test", {})
                print(f"[{mode}] DONE {time.time()-t0:.1f}s trades={res['trades']} "
                      f"PF={res['profit_factor']} WR={res['win_rate']} "
                      f"exp={res['expectancy']} target_met={res['target_met']} "
                      f"train={tr.get('profit_factor')}/{tr.get('trades')} "
                      f"test={te.get('profit_factor')}/{te.get('trades')}", flush=True)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                print(f"[{mode}] attempt {attempt} FAILED: {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
                time.sleep(3 * attempt)
        else:
            print(f"[{mode}] GAVE UP after retries: {last_exc}", flush=True)
    print("saved", OUT, "modes:", sorted(cp["modes"]), flush=True)


if __name__ == "__main__":
    main()

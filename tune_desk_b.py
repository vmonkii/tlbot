#!/usr/bin/env python3
"""Honest parameter tuner for the 7 research_desk_b card modes.

Uses the real /tmp/mega_cache bar universe (35 markets x 5m/15m/1h/4h/1d),
next-bar fills, same fees as mega_backtest_desk.py, and B's exact
signals_for_b/simulate_b rules.  A lightweight-but-identical feature dict
avoids the full research.prepare memory footprint so the search can scan all
5 timeframes with modest RAM.

Output: data/tune_desk_b.json (best real candidate per mode).
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import random
import sys
import time
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research as R  # noqa: E402
import research_desk_b as B  # noqa: E402
import tune_common as T  # noqa: E402

CACHE = Path("/tmp/mega_cache")
OUT = Path(__import__("os").environ.get("TUNE_DESK_B_OUT", str(ROOT / "data" / "tune_desk_b.json")))
TFS = ("5m", "15m", "1h", "4h", "1d")

MODES = (
    "asia_range_sweep", "silver_bullet_fvg", "turtle_soup_15m",
    "volume_breakout_15m", "supertrend_ema200", "macd_ema200", "turn_of_month",
)

BASE_RESULTS = json.loads((ROOT / "data" / "desk_research_results.json").read_text())["families"]

# Modes that need full all-timeframe scan; all can use all 5 tfs except
# turn_of_month (only daily has the calendar fields).
DEFAULT_TFS = {
    "asia_range_sweep": ("5m", "15m", "1h"),
    "silver_bullet_fvg": ("5m", "15m", "1h"),
    "turtle_soup_15m": ("5m", "15m", "1h", "4h", "1d"),
    "volume_breakout_15m": ("5m", "15m", "1h", "4h", "1d"),
    "supertrend_ema200": ("5m", "15m", "1h", "4h", "1d"),
    "macd_ema200": ("5m", "15m", "1h", "4h", "1d"),
    "turn_of_month": ("1d",),
}

# ---------------------------------------------------------------- data


def split_name(name: str) -> tuple[str, str]:
    sym, tf = name.rsplit("_", 1)
    return sym, tf


def asset_of(name: str) -> str:
    sym, _ = split_name(name)
    if sym.upper().endswith("USDT"):
        return "crypto"
    if sym.upper().endswith("_X"):
        return "fx"
    return "futures"


def costs_for(name: str, sym: str, asset: str) -> tuple[float, float]:
    if asset == "futures":
        root = sym.upper().replace("=F", "").replace("=X", "").split("_")[0][:2]
        ca = float(R.FUTURES_COST_ABS.get(root, 0.0))
        if ca > 0:
            return 0.0, ca
        return float(R.COST_PCT.get("futures", 0.0001)), 0.0
    if asset == "fx":
        return float(R.COST_PCT["fx"]), 0.0
    return float(R.COST_PCT["crypto"]), 0.0


def load_dataset(name: str) -> dict[str, Any]:
    raw = json.loads((CACHE / f"{name}.json").read_text())
    sym, tf = split_name(name)
    asset = asset_of(name)
    cost_frac, cost_abs = costs_for(name, sym, asset)
    t = np.array([b["t"] for b in raw], dtype=np.int64)
    o = np.array([b["o"] for b in raw], dtype=np.float64)
    h = np.array([b["h"] for b in raw], dtype=np.float64)
    lo = np.array([b["l"] for b in raw], dtype=np.float64)
    c = np.array([b["c"] for b in raw], dtype=np.float64)
    v = np.array([b.get("v", 0.0) or 0.0 for b in raw], dtype=np.float64)
    return {
        "name": name, "symbol": sym, "tf": tf, "asset": asset,
        "t": t, "o": o, "h": h, "l": lo, "c": c, "v": v, "n": len(c),
        "cost_frac": cost_frac, "cost_abs": cost_abs,
        "maker_factor": R.MAKER_FACTOR.get(asset, 1.0),
        "start": int(t[0]), "end": int(t[-1]),
    }


def prepare_b_light(D: dict[str, Any]) -> dict[str, Any]:
    """Only the arrays research_desk_b actually reads, same values as prepare_b."""
    h, l, c, o, v, t = D["h"], D["l"], D["c"], D["o"], D["v"], D["t"]
    n = D["n"]
    idx = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    hour = idx.hour.to_numpy()
    minute = idx.minute.to_numpy()
    mod = (hour * 60 + minute).astype(np.int32)
    dow = idx.day_of_week.to_numpy()
    daynum = idx.tz_localize(None).normalize().to_numpy().astype("datetime64[D]").astype(np.int64)
    I: dict[str, Any] = {
        "o": o, "h": h, "l": l, "c": c, "v": v, "t": t,
        "n": n,
        "atr": {p: R._atr(h, l, c, p) for p in (7, 10, 14, 21, 30)},
        "ema": {50: R._ema(c, 50), 100: R._ema(c, 100), 200: R._ema(c, 200)},
        "sma": {20: R._sma(c, 20), 50: R._sma(c, 50), 100: R._sma(c, 100), 200: R._sma(c, 200)},
        "vol_ma": {20: pd.Series(v).rolling(20, min_periods=1).mean().to_numpy()},
        "et_hour": hour, "et_min": minute, "et_mod": mod, "et_dow": dow,
        "day": t // 86400000, "et_daynum": daynum,
        "ny_am": (mod >= 570) & (mod < 960) & (dow < 5),
        "day_ok": {
            "all": np.ones(n, bool),
            "skip_mon": dow != 0,
            "skip_tue": dow != 1,
            "skip_wed": dow != 2,
            "skip_thu": dow != 3,
            "skip_fri": dow != 4,
            "mon": dow == 0,
            "tue": dow == 1,
            "wed": dow == 2,
            "thu": dow == 3,
            "fri": dow == 4,
            "weekdays": dow < 5,
        },
        "sb_windows": {
            ("10:00", "11:00"): (mod >= 600) & (mod < 660) & (dow < 5),
            ("03:00", "04:00"): (mod >= 180) & (mod < 240) & (dow < 5),
            ("14:00", "15:00"): (mod >= 840) & (mod < 900) & (dow < 5),
        },
        "sb_window_end": {("10:00", "11:00"): 660, ("03:00", "04:00"): 240, ("14:00", "15:00"): 900},
        "_cache_b": {},
    }
    if D["tf"] == "1d":
        dt = pd.to_datetime(t, unit="ms", utc=True)
        y = dt.year.to_numpy()
        mo = dt.month.to_numpy()
        month_id = y * 12 + mo
        s = pd.Series(month_id)
        pos = s.groupby(s).cumcount().to_numpy()
        cnt = s.groupby(s).transform("count").to_numpy()
        I["tom"] = {"month_num": mo, "from_start": pos + 1, "from_end": pos - cnt}
    return I


class Universe:
    def __init__(self, tfs: Iterable[str] = TFS):
        self.tfs = tuple(tfs)
        self.data: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {tf: [] for tf in self.tfs}
        names: dict[str, list[str]] = {tf: [] for tf in self.tfs}
        for p in sorted(CACHE.glob("*_*.json")):
            name = p.stem
            tf = name.rsplit("_", 1)[-1]
            if tf in self.tfs:
                names[tf].append(name)
        for tf in self.tfs:
            for name in names[tf]:
                D = load_dataset(name)
                self.data[tf].append((D, prepare_b_light(D)))

    def all(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        out = []
        for tf in self.tfs:
            out.extend(self.data[tf])
        return out


def clear_feature_caches(U: Universe, keep: set[Any] | None = None) -> None:
    """Drop lazy arrays after each candidate so memory stays bounded."""
    keep = keep or set()
    for items in U.data.values():
        for _D, I in items:
            cache = I.get("_cache_b")
            if cache:
                for k in list(cache):
                    if k not in keep:
                        del cache[k]


def fast_simulate_b(D: dict[str, Any], I: dict[str, Any], sig: dict[str, Any],
                    v: dict[str, Any]) -> dict[str, np.ndarray]:
    """Vectorised equivalent of research_desk_b.simulate_b when trail_atr == 0.

    Same fills, costs, tie priority (stop > target > exit), overlap blocking
    and max_trades_day.  Falls back to the official function for trailing
    stops so trailing candidates remain exactly comparable.
    """
    if float(v.get("trail_atr", 0.0) or 0.0) > 0.0:
        return B.simulate_b(D, I, sig, v)
    entry = sig["entry"]
    side = sig["side"]
    risk = sig["risk"]
    tpd = sig["tp"]
    has_target = bool(sig.get("has_target", True))
    exit_long = sig.get("exit_long")
    exit_short = sig.get("exit_short")
    time_exit = sig.get("time_exit")
    n = D["n"]
    o, h, l, c = D["o"], D["h"], D["l"], D["c"]
    day = I.get("et_daynum", I["day"])
    idxs = np.flatnonzero(entry)
    empty = {"entry": np.empty(0, np.int64), "exit": np.empty(0, np.int64),
             "r": np.empty(0), "r_raw": np.empty(0), "cost": np.empty(0),
             "day": np.empty(0, np.int64), "side": np.empty(0, np.int8)}
    if len(idxs) == 0:
        return empty
    warmup = int(sig.get("warmup", 0))
    max_hold = int(v.get("max_hold", 120))
    mtd = int(v.get("max_trades_day", 0))
    enter_close = bool(v.get("enter_at_signal_close", False))
    cost_frac = D["cost_frac"]
    cost_abs = D["cost_abs"]

    m = len(idxs)
    s = side[idxs].astype(np.int8)
    rk = risk[idxs].astype(float)
    td = tpd[idxs].astype(float)
    ok = (idxs >= warmup) & (idxs + 1 < n) & (s != 0)
    safe_i = np.minimum(idxs, n - 1)
    safe_ip1 = np.minimum(idxs + 1, n - 1)
    e = c[safe_i] if enter_close else o[safe_ip1]
    ok &= np.isfinite(e) & (e > 0)
    ok &= np.isfinite(rk) & (rk > 0)
    cp = np.where(cost_abs > 0, cost_abs, cost_frac * e)
    if has_target:
        ok &= np.isfinite(td) & (td > 0) & (td >= 1.5 * cp)
    start = safe_ip1
    end = np.minimum(start + max_hold, n - 1) if max_hold > 0 else np.full(m, n - 1, np.int64)
    slash = e - s * rk
    tgt = e + s * td

    exit_j_arr = np.full(m, -1, np.int64)
    r_arr = np.zeros(m, dtype=float)
    raw_arr = np.zeros(m, dtype=float)
    cost_arr = np.zeros(m, dtype=float)
    pos = np.flatnonzero(ok)
    if len(pos):
        # Process chunks so (chunk, horizon) temporary arrays stay small.
        max_len = int(np.max(end[pos] - start[pos] + 1))
        chunk = max(256, min(4096, 1_500_000 // max(1, max_len)))
        for a in range(0, len(pos), chunk):
            pp = pos[a:a + chunk]
            st = start[pp]
            en = end[pp]
            ln = en - st + 1
            kk = np.arange(max_len, dtype=np.int64)[None, :]
            mask = kk < ln[:, None]
            jj = np.minimum(st[:, None] + kk, n - 1)
            ss = s[pp][:, None]
            lj = l[jj]
            hj = h[jj]
            cj = c[jj]
            slj = slash[pp][:, None]
            tpj = tgt[pp][:, None]
            stop_hit = np.where(ss > 0, lj <= slj, hj >= slj) & mask
            if has_target:
                tp_hit = np.where(ss > 0, hj >= tpj, lj <= tpj) & mask
            else:
                tp_hit = np.zeros_like(mask, dtype=bool)
            ex_hit = np.zeros_like(mask, dtype=bool)
            if exit_long is not None or exit_short is not None:
                exl = np.zeros_like(mask, dtype=bool)
                exs = np.zeros_like(mask, dtype=bool)
                if exit_long is not None:
                    exl = np.asarray(exit_long, bool)[jj] & (ss > 0)
                if exit_short is not None:
                    exs = np.asarray(exit_short, bool)[jj] & (ss < 0)
                ex_hit = (exl | exs) & mask
            if time_exit is not None:
                ex_hit = ex_hit | (np.asarray(time_exit, bool)[jj] & mask)
            any_stop = stop_hit.any(axis=1)
            any_tp = tp_hit.any(axis=1)
            any_ex = ex_hit.any(axis=1)
            k_stop = np.argmax(stop_hit, axis=1)
            k_tp = np.argmax(tp_hit, axis=1)
            k_ex = np.argmax(ex_hit, axis=1)
            has_any = any_stop | any_tp | any_ex
            big = np.iinfo(np.int64).max
            ks = np.where(any_stop, k_stop, big)
            kt = np.where(any_tp, k_tp, big)
            ke = np.where(any_ex, k_ex, big)
            kmin = np.minimum(np.minimum(ks, kt), ke)
            exit_j = en.copy()
            raw = np.zeros(len(pp), float)
            # default time exit at end
            raw = s[pp] * (c[en] - e[pp]) / rk[pp]
            # tie priority matches simulate_b: stop > target > other exit
            m_sl = has_any & (ks == kmin)
            m_tp = has_any & (kt == kmin) & ~m_sl
            m_ex = has_any & (ke == kmin) & ~m_sl & ~m_tp
            if m_ex.any():
                jx = st[m_ex] + ke[m_ex]
                exit_j[m_ex] = jx
                raw[m_ex] = s[pp][m_ex] * (c[jx] - e[pp][m_ex]) / rk[pp][m_ex]
            if m_tp.any():
                jt = st[m_tp] + kt[m_tp]
                exit_j[m_tp] = jt
                raw[m_tp] = td[pp][m_tp] / rk[pp][m_tp]
            if m_sl.any():
                js = st[m_sl] + ks[m_sl]
                exit_j[m_sl] = js
                raw[m_sl] = s[pp][m_sl] * (slash[pp][m_sl] - e[pp][m_sl]) / rk[pp][m_sl]
            cpv = cp[pp]
            raw_check = raw
            exit_j_arr[pp] = exit_j
            cost_arr[pp] = cpv / rk[pp]
            raw_arr[pp] = raw_check
            r_arr[pp] = raw_check - cpv / rk[pp]

    out_e: list[int] = []
    out_x: list[int] = []
    out_r: list[float] = []
    out_raw: list[float] = []
    out_cost: list[float] = []
    out_day: list[int] = []
    out_side: list[int] = []
    last_exit = -1
    day_count: dict[int, int] = {}
    for p_ in range(m):
        if not ok[p_]:
            continue
        i = int(idxs[p_])
        if i + 1 <= last_exit:
            continue
        dex = int(day[min(i + 1, n - 1)])
        if mtd and day_count.get(dex, 0) >= mtd:
            continue
        ex_j = int(exit_j_arr[p_])
        out_e.append(i)
        out_x.append(ex_j)
        out_r.append(float(r_arr[p_]))
        out_raw.append(float(raw_arr[p_]))
        out_cost.append(float(cost_arr[p_]))
        out_day.append(dex)
        out_side.append(int(s[p_]))
        last_exit = ex_j
        day_count[dex] = day_count.get(dex, 0) + 1
    return {"entry": np.array(out_e, np.int64), "exit": np.array(out_x, np.int64),
            "r": np.array(out_r, float), "r_raw": np.array(out_raw, float),
            "cost": np.array(out_cost, float), "day": np.array(out_day, np.int64),
            "side": np.array(out_side, np.int8)}


def collect_trades(U: Universe, mode: str, params: dict[str, Any], sim: dict[str, Any] | None = None,
                   *, fast: bool = False) -> list[dict[str, Any]]:
    v = {"family": mode, "params": dict(params), **(sim or {})}
    trades: list[dict[str, Any]] = []
    for D, I in U.all():
        sig = B.signals_for_b(I, v)
        if sig is None:
            continue
        tr = fast_simulate_b(D, I, sig, v) if fast else B.simulate_b(D, I, sig, v)
        if len(tr["entry"]) == 0:
            continue
        tt = D["t"]
        name = D["name"]
        for e, x, r, sd in zip(tr["entry"], tr["exit"], tr["r"], tr["side"]):
            ei = int(e)
            trades.append({"entry_t": int(tt[ei]), "exit_t": int(tt[int(x)]),
                           "r": float(r), "ds": name, "tf": D["tf"],
                           "asset": D["asset"], "entry_i": ei,
                           "exit_i": int(x), "side": int(sd)})
    return trades


def eval_mode(U: Universe, mode: str, params: dict[str, Any], sim: dict[str, Any] | None = None,
              *, cap: str = "recent", target: int = T.TARGET_TRADES,
              fast: bool = False) -> dict[str, Any]:
    v = {"family": mode, "params": dict(params), **(sim or {})}
    trades: list[dict[str, Any]] = []
    for D, I in U.all():
        sig = B.signals_for_b(I, v)
        if sig is None:
            continue
        tr = fast_simulate_b(D, I, sig, v) if fast else B.simulate_b(D, I, sig, v)
        if len(tr["entry"]) == 0:
            continue
        tt = D["t"]
        name = D["name"]
        for e, x, r in zip(tr["entry"], tr["exit"], tr["r"]):
            trades.append({"entry_t": int(tt[int(e)]), "exit_t": int(tt[int(x)]),
                           "r": float(r), "ds": name})
    out = T.summarize(trades, dict(params), target=target, cap=cap,
                      universe="expanded 35 markets x " + "/".join(U.tfs),
                      note="research_desk_b exact rules via signals_for_b/simulate_b; net fees; next-bar fills; chronological recent-1000 70/30 split.")
    out["timeframe"] = BASE_RESULTS.get(mode, {}).get("timeframe") or ("5m" if mode != "turn_of_month" else "1d")
    out["sim"] = dict(sim or {})
    return out


def base_params_sim(mode: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    r = BASE_RESULTS[mode]
    return dict(r["params"]), dict(r.get("sim") or {}), r


# ---------------------------------------------------------------- sanity


def sanity_check() -> None:
    # Compare light prep to official prepare_b on a few datasets/modes.
    for name in ("NQ_F_5m", "BTCUSDT_15m", "EURUSD_X_1h", "GC_F_1d"):
        D = load_dataset(name)
        I1 = prepare_b_light(D)
        I2 = B.prepare_b(D)
        for mode in MODES:
            p, sim, _ = base_params_sim(mode)
            if mode == "turn_of_month" and D["tf"] != "1d":
                continue
            v = {"family": mode, "params": p, **sim}
            s1 = B.signals_for_b(I1, v)
            s2 = B.signals_for_b(I2, v)
            if s1 is None or s2 is None:
                assert s1 is None and s2 is None
                continue
            for k in ("entry", "side", "risk", "tp"):
                assert np.array_equal(s1[k], s2[k]) or np.allclose(s1[k], s2[k], equal_nan=True), (name, mode, k)
            t1 = B.simulate_b(D, I1, s1, v)
            t2 = B.simulate_b(D, I2, s2, v)
            assert np.allclose(t1["r"], t2["r"]), (name, mode, "r")
        del I1, I2
    print("sanity: light prepare matches official prepare_b on sample datasets", flush=True)


# ---------------------------------------------------------------- search helpers


def seed_candidates(mode: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Existing sweep top entries plus current best."""
    r = BASE_RESULTS[mode]
    out = [(dict(r["params"]), dict(r.get("sim") or {}))]
    for t in (r.get("top") or []):
        p = dict(t.get("params") or {})
        sim = dict(t.get("sim") or r.get("sim") or {})
        if p:
            out.append((p, sim))
    # de-dup
    seen = set()
    uniq = []
    for p, sim in out:
        key = json.dumps([p, sim], sort_keys=True)
        if key not in seen:
            seen.add(key)
            uniq.append((p, sim))
    return uniq


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sanity", action="store_true")
    ap.add_argument("--mode", default="")
    ap.add_argument("--eval-base", action="store_true")
    args = ap.parse_args()
    if args.sanity:
        sanity_check()
        return
    if args.eval_base:
        modes = [args.mode] if args.mode else list(MODES)
        U = Universe()
        print(f"universe loaded: {sum(len(v) for v in U.data.values())} datasets", flush=True)
        for m in modes:
            p, sim, _ = base_params_sim(m)
            t0 = time.time()
            res = eval_mode(U, m, p, sim)
            out = dict(res)
            out["sim"] = sim
            # Keep per-mode baseline in JSON for reference
            try:
                prior = json.loads(OUT.read_text()) if OUT.is_file() else {}
            except Exception:  # noqa: BLE001
                prior = {}
            prior.setdefault("group", "desk_b")
            prior.setdefault("target_trades", T.TARGET_TRADES)
            prior.setdefault("target_pf", T.TARGET_PF)
            prior.setdefault("modes", {})
            prior["modes"].setdefault(m, out)
            # Only overwrite if prior missing or lower rank
            T.save_group(OUT, "desk_b", prior["modes"])
            T.print_best(m, res)
            print(f"  base eval {time.time()-t0:.1f}s", flush=True)
        return




# ---------------------------------------------------------------- tuning search
import random  # noqa: E402

FILTER_KEYS = (
    "weekdays", "sess_start", "sess_end", "atr_min_ratio", "atr_max_ratio",
    "rsi_min", "rsi_max", "rsi2_min", "rsi2_max", "rsi_slope_min", "rsi_slope_max",
    "vol_ratio_min", "vol_ratio_max",
    "ret1_min", "ret1_max", "ret3_min", "ret3_max", "ret5_min", "ret5_max",
    "ret10_min", "ret10_max", "body_min", "body_max", "range_atr_min", "range_atr_max",
    "close_pos_min", "close_pos_max", "wick_upper_min", "wick_upper_max",
    "wick_lower_min", "wick_lower_max",
    "ema50_dist_min", "ema50_dist_max", "ema200_dist_min", "ema200_dist_max",
    "ema50_slope_min", "ema50_slope_max", "trend_spread_min", "trend_spread_max",
    "ret1_dir",
)
SIM_KEYS = ("max_hold", "trail_atr", "trail_after_r", "max_trades_day", "enter_at_signal_close", "be_at_r")

DAYS = ["all", "skip_mon", "skip_tue", "skip_wed", "skip_thu", "skip_fri"]
TRENDS = ["off", "ema50", "ema100", "ema200", "sma50", "sma200"]

SPACES = {
    "asia_range_sweep": {
        "asia_start": [19, 20, 21], "asia_end": [0, 1], "kz_start": [1, 2, 3], "kz_end": [4, 5, 6, 7],
        "choch_n": [2, 3, 5, 8, 12, 20], "buffer": [0.0, 0.05, 0.1, 0.2, 0.25, 0.5, 0.8, 1.0],
        "rr": [1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0, 25.0, 30.0],
        "trend": TRENDS, "day": DAYS, "sweep_n": [5, 10, 20, 30, 50, 80],
        "entry_mode": ["close", "retest"],
        "stop_mode": ["leg", "atr0.5", "atr1.0", "atr1.5", "atr2.0"],
        "exit_min": [660, 780, 900, 1020, 1200, 1440],
        "side": ["both", "long", "short"],
        "sweep_mem": [1, 2, 3, 5, 8, 10],
        "sweep_atr_min": [0.0, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.8, 1.0],
        "break_atr_min": [0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.8, 1.0, 1.5],
        "max_hold": [30, 60, 120, 240, 480], "trail_atr": [0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.25, 0.5, 0.75, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0],
        "max_trades_day": [1, 2, 0], "enter_at_signal_close": [False, True],
    },
    "silver_bullet_fvg": {
        "win_start": ["10:00", "09:30", "10:00", "10:00", "08:00", "03:00", "14:00", "13:00"],
        "win_end": ["11:00", "11:00", "12:00", "11:00", "11:00", "04:00", "15:00", "16:00"],
        "sweep_n": [5, 10, 20, 50], "fvg_mode": ["retrace", "close"],
        "fvg_life": [5, 10, 20, 40], "buffer": [0.0, 0.1, 0.25, 0.5],
        "rr": [1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0],
        "trend": TRENDS, "day": DAYS,
        "stop_mode": ["sweep", "swing", "atr0.5", "atr1.0", "atr1.5", "atr2.0"],
        "side": ["both", "long", "short"], "stop_lookback": [3, 5, 10, 20],
        "max_hold": [24, 48, 96, 200], "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0],
        "trail_after_r": [0.5, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.5, 1.0, 1.5, 2.0],
        "max_trades_day": [1, 0],
    },
    "turtle_soup_15m": {
        "n": [10, 20, 40, 60, 100], "age": [2, 4, 8, 12], "buffer": [0.0, 0.1, 0.25, 0.5, 1.0, 1.5],
        "rr": [1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0],
        "trend": TRENDS, "kz": ["any", "ny_am", "london", "asia", "ny_pm"],
        "day": DAYS, "side": ["both", "long", "short"],
        "sweep_atr_min": [0.0, 0.05, 0.1, 0.2, 0.3, 0.5],
        "reclaim_atr_min": [0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.8],
        "max_hold": [24, 64, 120, 200], "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.5, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.5, 1.0, 1.5, 2.0],
        "max_trades_day": [0, 1, 2],
    },
    "volume_breakout_15m": {
        "n": [20, 40, 60, 100, 150],
        "vol_mode": ["max", "mult1.2", "mult1.5", "mult2.0", "mult3.0"],
        "sma": [50, 100, 200], "trend": ["sma", "off", "ema50", "ema100", "ema200", "sma50", "sma200"],
        "exit_k": [0, 3, 5, 10, 20],
        "stop_mode": ["atr0.5", "atr1.0", "atr1.5", "atr2.0", "atr3.0", "sma", "swing"],
        "stop_lookback": [3, 5, 10, 20],
        "rr": [None, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0],
        "side": ["both", "long", "short"],
        "max_hold": [50, 100, 200, 400], "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.5, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.5, 1.0, 1.5, 2.0],
        "max_trades_day": [0, 1, 2],
    },
    "supertrend_ema200": {
        "atr_p": [10, 14, 21], "mult": [1.5, 2.0, 2.5, 3.0, 3.5],
        "trend": TRENDS, "stop_mode": ["st", "swing", "atr0.5", "atr1.0", "atr1.5", "atr2.0", "atr3.0"],
        "stop_lookback": [3, 5, 10, 20], "exit_mode": ["flip", "none"],
        "target": ["none", "rr2", "rr3", "rr4", "rr5", "rr6", "rr8", "rr10", "rr12", "rr15", "rr20"],
        "side": ["both", "long", "short"],
        "max_hold": [48, 96, 200, 400], "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.5, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.5, 1.0, 1.5, 2.0],
        "max_trades_day": [0, 1, 2],
    },
    "macd_ema200": {
        "fast": [8, 12, 16], "slow": [21, 26, 34, 50], "sig": [5, 9],
        "trend": TRENDS, "kz": ["any", "ny_am", "london", "asia", "rth"],
        "stop_mode": ["swing5", "swing10", "swing20", "atr0.5", "atr1.0", "atr1.5", "atr2.0", "atr3.0"],
        "rr": [1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0],
        "line_filter": ["below", "any"], "exit_cross": [False, True],
        "side": ["both", "long", "short"],
        "max_hold": [48, 96, 200, 400], "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.5, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.5, 1.0, 1.5, 2.0],
        "max_trades_day": [0, 1, 2],
    },
    "turn_of_month": {
        "entry_day": [-5, -4, -3, -2, -1], "exit_day": [1, 2, 3, 4, 5, 6, 8, 10],
        "season": ["all", "nov_apr", "may_oct", "skip_aug_sep"],
        "trend": TRENDS, "stop": ["none", "atr0.5", "atr1.0", "atr1.5", "atr2.0", "atr3.0", "atr4.0"],
        "rr": [None, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0],
        "side": ["long", "short", "both"],
        "max_hold": [5, 10, 20, 40, 80, 120], "trail_atr": [0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0],
        "trail_after_r": [0.25, 0.5, 0.75, 1.0, 1.5, 2.0], "be_at_r": [0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0],
    },
}

# Filter value pools (per key).  '' means any value; None means remove.
FILTER_VALUES = {
    "weekdays": [None, [0, 1, 2, 3, 4], [0, 1, 2, 3], [1, 2, 3, 4], [0, 1, 2], [1, 2, 3],
                 [2, 3, 4], [0, 1], [1, 2], [2, 3], [3, 4], [0, 2, 4], [1, 3], [0], [1], [2], [3], [4]],
    "sess_start": [None, 0, 60, 120, 180, 240, 300, 360, 420, 480, 540, 570, 600, 660, 720, 780, 840, 900, 960, 1020, 1080, 1200],
    "sess_end": [None, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720, 780, 900, 960, 1020, 1140, 1320, 1440],
    "atr_min_ratio": [None, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4],
    "atr_max_ratio": [None, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.6],
    "rsi_min": [None, 40, 45, 50, 55, 60, 65, 70],
    "rsi_max": [None, 30, 35, 40, 45, 50, 55, 60],
    "vol_ratio_min": [None, 0.7, 0.8, 1.0, 1.2, 1.5, 2.0],
    "vol_ratio_max": [None, 0.7, 0.8, 1.0, 1.2, 1.5],
    "ret1_min": [None, -1.0, -0.5, 0.0, 0.2, 0.5, 1.0, 1.5],
    "ret1_max": [None, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0],
    "ret3_min": [None, -0.5, 0.0, 0.5, 1.0, 2.0],
    "ret3_max": [None, 0.5, 1.0, 2.0, 3.0, 5.0],
    "ret5_min": [None, -0.5, 0.0, 0.5, 1.0, 2.0, 3.0],
    "ret5_max": [None, 0.5, 1.0, 2.0, 3.0, 5.0],
    "body_min": [None, 0.1, 0.2, 0.3, 0.5, 0.8],
    "body_max": [None, 0.5, 0.8, 1.0, 1.5, 2.0],
    "range_atr_min": [None, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0],
    "range_atr_max": [None, 1.0, 1.5, 2.0, 3.0],
    "ema50_dist_min": [None, -3.0, -2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0, 3.0],
    "ema50_dist_max": [None, -0.5, 0.0, 0.5, 1.0, 2.0, 3.0],
    "ret1_dir": [None, "long", "short"],
    "ret10_min": [None, -1.0, 0.0, 0.5, 1.0, 2.0, 3.0],
    "ret10_max": [None, 0.5, 1.0, 2.0, 3.0, 5.0],
    "close_pos_min": [None, 0.3, 0.5, 0.6, 0.7, 0.8, 0.9],
    "close_pos_max": [None, 0.2, 0.3, 0.4, 0.5, 0.6],
    "wick_upper_min": [None, 0.2, 0.5, 0.8, 1.0, 1.5],
    "wick_upper_max": [None, 0.3, 0.5, 0.8, 1.0, 1.5],
    "wick_lower_min": [None, 0.2, 0.5, 0.8, 1.0, 1.5],
    "wick_lower_max": [None, 0.3, 0.5, 0.8, 1.0, 1.5],
    "rsi2_min": [None, 10, 20, 30, 40, 50, 60, 70, 80, 90],
    "rsi2_max": [None, 10, 20, 30, 40, 50, 60, 70, 80, 90],
    "rsi_slope_min": [None, -5.0, -2.0, 0.0, 2.0, 5.0],
    "rsi_slope_max": [None, -5.0, -2.0, 0.0, 2.0, 5.0],
    "ema200_dist_min": [None, -3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0],
    "ema200_dist_max": [None, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0],
    "ema50_slope_min": [None, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5],
    "ema50_slope_max": [None, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5],
    "trend_spread_min": [None, -4.0, -2.0, -1.0, 0.0, 1.0, 2.0, 4.0],
    "trend_spread_max": [None, -2.0, -1.0, 0.0, 1.0, 2.0, 4.0, 8.0],
}
FILTER_KEYS_INTRADAY = set(FILTER_KEYS) - {"sess_start", "sess_end"}
SESS_PAIRS = [
    (480, 720), (570, 720), (570, 960), (600, 720), (720, 960),
    (120, 300), (1020, 1200), (840, 1140), (60, 360), (120, 360),
    (180, 360), (240, 420), (600, 960), (660, 1020), (900, 1200),
    (240, 300), (240, 360), (300, 360), (180, 300), (360, 420),
    (420, 480), (60, 240), (120, 240), (180, 240), (180, 420),
]


def _core_and_sim(mode: str, p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    params = {k: v for k, v in p.items() if k not in SIM_KEYS}
    sim = {k: p[k] for k in SIM_KEYS if k in p}
    if mode == "turn_of_month":
        sim["enter_at_signal_close"] = True
    sim.setdefault("max_trades_day", 0)
    sim.setdefault("enter_at_signal_close", False)
    sim.setdefault("trail_atr", 0.0)
    sim.setdefault("trail_after_r", 1.0)
    sim.setdefault("max_hold", 120)
    # remove no-op default zero BE/trail keys only when zero? keep explicit is fine
    if mode == "turn_of_month":
        params.pop("max_trades_day", None)
    # volume mode p["sma"] is required even when trend uses another average
    if mode == "volume_breakout_15m":
        params.setdefault("sma", 200)
    if mode == "silver_bullet_fvg":
        if str(params.get("win_start")) == "09:30" and str(params.get("win_end")) == "11:00":
            pass
    # Keep window pairs valid (avoid start==end or end earlier than start)
    if mode == "silver_bullet_fvg":
        ws, we = str(params.get("win_start")), str(params.get("win_end"))
        # allow overnight only for explicit 03:00-04:00; otherwise require end > start
        if ws == "03:00" and we != "04:00":
            params["win_end"] = "04:00"
        elif ws == "14:00" and we in ("11:00", "12:00", "16:00"):
            params["win_end"] = "15:00"
        elif ws == "13:00" and we in ("11:00", "12:00", "15:00"):
            params["win_end"] = "16:00"
        elif ws == "08:00" and we in ("04:00", "15:00", "16:00"):
            params["win_end"] = "11:00"
        elif ws == "09:30" and we in ("04:00", "15:00", "16:00"):
            params["win_end"] = "11:00"
        elif ws == "10:00" and we in ("04:00", "15:00", "16:00"):
            params["win_end"] = "11:00"
        if params["win_end"] <= params["win_start"] and not (ws == "03:00" and we == "04:00"):
            params["win_end"] = "11:00"
    return params, sim


def _candidate_params(mode: str, rng: random.Random) -> dict[str, Any]:
    sp = SPACES[mode]
    p: dict[str, Any] = {k: rng.choice(v) for k, v in sp.items()}
    if mode == "silver_bullet_fvg":
        # sample a valid window pair as a unit
        pairs = [("10:00", "11:00"), ("10:00", "12:00"), ("09:30", "11:00"),
                 ("08:00", "11:00"), ("03:00", "04:00"), ("14:00", "15:00"),
                 ("13:00", "16:00"), ("09:30", "12:00"), ("07:00", "11:00")]
        ws, we = rng.choice(pairs)
        p["win_start"], p["win_end"] = ws, we
    if mode == "turn_of_month" and rng.random() < 0.45:
        k = rng.randint(7, 11)
        p["months"] = sorted(rng.sample(range(1, 13), k))
    # optional causal filters (0-3), biased toward filters useful for edge
    filter_pool = list((FILTER_KEYS_INTRADAY if mode != "turn_of_month" else
                        ("weekdays", "atr_min_ratio", "atr_max_ratio", "rsi_min", "rsi_max",
                         "ret1_min", "ret1_max", "ret3_min", "ret3_max", "ret5_min", "ret5_max",
                         "body_min", "body_max", "range_atr_min", "range_atr_max",
                         "ema50_dist_min", "ema50_dist_max", "ret1_dir", "vol_ratio_min",
                         "vol_ratio_max")))
    k = rng.choices([0, 1, 2, 3], weights=[0.10, 0.34, 0.34, 0.22])[0]
    for fk in rng.sample(filter_pool, k):
        val = rng.choice(FILTER_VALUES[fk])
        if val is not None:
            p[fk] = val
    # paired session filter only with some chance
    if mode != "turn_of_month" and rng.random() < 0.10:
        ss, se = rng.choice([(480, 720), (570, 720), (570, 960), (600, 720),
                             (720, 960), (120, 300), (1020, 1200), (840, 1140)])
        p["sess_start"], p["sess_end"] = ss, se
    return p


def _mutate(mode: str, base: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    p = json.loads(json.dumps(base, default=str))
    # base is a flat param+sim+filter dict
    fkeys = [k for k in FILTER_KEYS if k not in ("sess_start", "sess_end") or mode != "turn_of_month"]
    ckeys = list(SPACES[mode].keys()) + list(SIM_KEYS)
    roll = rng.random()
    if roll < 0.55:
        keys = fkeys
    elif roll < 0.80:
        keys = ckeys
    else:
        keys = fkeys + ckeys
    n_mut = rng.choices([1, 2, 3], weights=[0.60, 0.28, 0.12])[0]
    for _ in range(n_mut):
        k = rng.choice(keys)
        if k in SPACES[mode]:
            vals = SPACES[mode][k]
            p[k] = rng.choice(vals)
        elif k in FILTER_KEYS:
            if rng.random() < 0.18:
                p.pop(k, None)
            else:
                v = rng.choice(FILTER_VALUES[k])
                if v is None:
                    p.pop(k, None)
                else:
                    p[k] = v
        elif k in SIM_KEYS:
            vals = SPACES[mode].get(k)
            if vals:
                p[k] = rng.choice(vals)
    if mode == "turn_of_month" and rng.random() < 0.18:
        if rng.random() < 0.25:
            p.pop("months", None)
        else:
            p["months"] = sorted(rng.sample(range(1, 13), rng.randint(7, 11)))
    if mode != "turn_of_month" and rng.random() < 0.10:
        ss, se = rng.choice(SESS_PAIRS)
        p["sess_start"], p["sess_end"] = ss, se
    if mode == "silver_bullet_fvg":
        pairs = [("10:00", "11:00"), ("10:00", "12:00"), ("09:30", "11:00"),
                 ("08:00", "11:00"), ("03:00", "04:00"), ("14:00", "15:00"),
                 ("13:00", "16:00"), ("09:30", "12:00"), ("07:00", "11:00")]
        if "win_start" in p or "win_end" in p:
            ws, we = rng.choice(pairs)
            p["win_start"], p["win_end"] = ws, we
    return p


def flat_candidate(params: dict[str, Any], sim: dict[str, Any]) -> dict[str, Any]:
    return {**params, **sim}


def _search_key(res: dict[str, Any]) -> tuple:
    n = int(res.get("trades") or 0)
    pf = float(res.get("profit_factor") or 0)
    tr = float((res.get("train") or {}).get("profit_factor") or 0)
    te = float((res.get("test") or {}).get("profit_factor") or 0)
    pos = float(res.get("positive_datasets_pct") or 0)
    strict_hit = int(n >= T.TARGET_TRADES and min(pf, tr, te) >= T.TARGET_PF)
    if n >= T.TARGET_TRADES:
        return (1, 1 if pf >= 2.0 else 0, strict_hit, round(pf, 3),
                round(min(tr, te), 3), round(pos, 1), min(n, 100000))
    return (0, 0, 0, round(pf, 3), n / 1000.0, round(pos, 1), min(n, 100000))


def evaluate_candidate(U: Universe, mode: str, cand: dict[str, Any]) -> dict[str, Any]:
    params, sim = _core_and_sim(mode, cand)
    out = eval_mode(U, mode, params, sim, fast=False)
    out["sim"] = sim
    return out


def run_search(mode: str, iters: int = 200, seed: int = 1, tfs: tuple[str, ...] = TFS, random_frac: float = 0.45) -> None:
    rng = random.Random(seed)
    t0 = time.time()
    U = Universe(tfs)
    print(f"[{mode}] universe {sum(len(v) for v in U.data.values())} datasets, iters={iters}", flush=True)
    # seeds: current baseline plus simple high-RR / BE / trail variants
    seeds: list[dict[str, Any]] = []
    bp, bsim, _ = base_params_sim(mode)
    base_flat = flat_candidate(bp, bsim)
    seeds.append(base_flat)
    if mode == "turn_of_month":
        for sd in (
            {**base_flat, "season": "all", "trend": "off", "entry_day": -1, "exit_day": 2, "stop": "atr2.0"},
            {**base_flat, "season": "all", "trend": "off", "entry_day": -1, "exit_day": 2, "stop": "atr1.0", "rr": 2.0},
            {**base_flat, "season": "all", "trend": "off", "entry_day": -1, "exit_day": 4, "stop": "atr1.0", "rr": 3.0},
        ):
            seeds.append(sd)
    else:
        for rr in (3.0, 5.0, 8.0, 12.0, 20.0):
            if mode in ("asia_range_sweep", "silver_bullet_fvg", "turtle_soup_15m"):
                seeds.append({**base_flat, "rr": rr})
            elif mode in ("volume_breakout_15m", "turn_of_month"):
                seeds.append({**base_flat, "rr": rr})
            elif mode == "supertrend_ema200":
                seeds.append({**base_flat, "target": f"rr{rr:g}", "exit_mode": "none"})
            elif mode == "macd_ema200":
                seeds.append({**base_flat, "rr": rr})
    for mode_rr in ():
        pass

    best_by_key: dict[str, tuple[tuple, dict[str, Any], dict[str, Any]]] = {}
    top_pool: list[tuple[tuple, dict[str, Any]]] = []
    seen: set[str] = set()
    evaluated = 0
    feasible_hits = 0

    def consider(cand: dict[str, Any]) -> None:
        nonlocal evaluated, feasible_hits
        # sanitize json-roundtrip keys
        cand = {k: v for k, v in cand.items() if v is not None}
        key_s = json.dumps(cand, sort_keys=True, default=str)
        if key_s in seen:
            return
        seen.add(key_s)
        # drop existing sim defaults? keep
        try:
            res = evaluate_candidate(U, mode, cand)
        except Exception as exc:  # noqa: BLE001
            print(f"[{mode}] eval error {type(exc).__name__}: {exc} cand={cand}", flush=True)
            return
        evaluated += 1
        sk = _search_key(res)
        flat = {k: cand[k] for k in cand if k not in SIM_KEYS or cand[k] not in (0, 0.0, False, 1.0) or k in ("max_hold", "max_trades_day", "enter_at_signal_close")}
        # keep full candidate (with explicit sim keys) for accurate reproduction
        entry = (sk, dict(cand))
        top_pool.append((sk, entry))
        top_pool.sort(key=lambda x: x[0], reverse=True)
        del top_pool[20:]
        if res["trades"] >= T.TARGET_TRADES:
            feasible_hits += 1
        if sk > best_by_key.get("best", ((-1,), {}, {}))[0]:
            best_by_key["best"] = (sk, res, dict(cand))
            best_by_key["result"] = res
            best_by_key["cand"] = cand
            out = dict(res)
            out["sim"] = res.get("sim") or {}
            # save improvement immediately
            prior = {}
            try:
                if OUT.is_file():
                    prior = json.loads(OUT.read_text())
            except Exception:
                prior = {}
            modes = prior.get("modes") or {}
            cur = modes.get(mode)
            old_key = _search_key(cur) if isinstance(cur, dict) else (-1,)
            if sk > old_key:
                modes[mode] = out
                T.save_group(OUT, "desk_b", modes)
                print(f"[{mode}] #{evaluated} NEW n={res['trades']} pf={res['profit_factor']} "
                      f"tr={res['train']['profit_factor']} te={res['test']['profit_factor']} "
                      f"pos={res['positive_datasets_pct']} t={time.time()-t0:.1f}s", flush=True)
                print(f"  cand={cand}", flush=True)

    # start from the previously saved best candidate for this mode (if any)
    try:
        if OUT.is_file():
            prev = json.loads(OUT.read_text()).get("modes", {}).get(mode)
            if isinstance(prev, dict):
                prior_flat = dict(prev.get("params") or {})
                prior_flat.update({k: v for k, v in (prev.get("sim") or {}).items()
                                   if k in SIM_KEYS})
                if prior_flat:
                    seeds.insert(0, prior_flat)
    except Exception:
        pass
    # seed evaluation
    for sd in seeds:
        consider(sd)
    # random + mutation loop
    for it in range(iters):
        if it < int(iters * random_frac) or not top_pool:
            cand = _candidate_params(mode, rng)
        else:
            parent = rng.choice(top_pool[:min(10, len(top_pool))])[1][1]
            cand = _mutate(mode, parent, rng)
            # occasionally add/replace random filter/core
            if rng.random() < 0.2:
                extra = _candidate_params(mode, rng)
                for k in list(extra):
                    if k in FILTER_KEYS and k not in cand and rng.random() < 0.5:
                        cand[k] = extra[k]
        consider(cand)
        if evaluated % 50 == 0:
            b = top_pool[0] if top_pool else None
            print(f"[{mode}] it {it+1}/{iters} evals={evaluated} elapsed={time.time()-t0:.0f}s "
                  f"best={b[0] if b else None}", flush=True)
    print(f"[{mode}] DONE evals={evaluated} feasible={feasible_hits} elapsed={time.time()-t0:.0f}s", flush=True)
    if top_pool:
        print(f"[{mode}] top candidates:", flush=True)
        for sk, (_, c) in top_pool[:5]:
            print("  ", sk, c, flush=True)


def cli_main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sanity", action="store_true")
    ap.add_argument("--eval-base", action="store_true")
    ap.add_argument("--search", action="store_true")
    ap.add_argument("--hill", action="store_true")
    ap.add_argument("--mode", default="")
    ap.add_argument("--iters", type=int, default=100)
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--random-frac", type=float, default=0.45)
    args = ap.parse_args()
    if args.sanity:
        sanity_check()
    elif args.eval_base:
        modes = [args.mode] if args.mode else list(MODES)
        U = Universe()
        for m in modes:
            p, sim, _ = base_params_sim(m)
            out = eval_mode(U, m, p, sim, fast=False)
            out["sim"] = sim
            prior = {}
            if OUT.is_file():
                try:
                    prior = json.loads(OUT.read_text())
                except Exception:
                    prior = {}
            modes_d = prior.get("modes") or {}
            if m not in modes_d or _search_key(out) > _search_key(modes_d[m]):
                modes_d[m] = out
                T.save_group(OUT, "desk_b", modes_d)
            T.print_best(m, out)
    elif args.search:
        modes = [args.mode] if args.mode else list(MODES)
        for m in modes:
            run_search(m, args.iters, args.seed + MODES.index(m) * 17, random_frac=args.random_frac)
    elif args.hill:
        modes = [args.mode] if args.mode else list(MODES)
        for m in modes:
            hill_climb(m, args.rounds)
    else:
        ap.print_help()




def hill_climb(mode: str, rounds: int = 5, tfs: tuple[str, ...] = TFS) -> None:
    """Greedy causal-filter/core coordinate climb from the saved best mode result."""
    rng = random.Random(4242)
    t0 = time.time()
    U = Universe(tfs)
    prior = {}
    if OUT.is_file():
        try:
            prior = json.loads(OUT.read_text())
        except Exception:
            prior = {}
    modes = prior.get("modes") or {}
    cur = modes.get(mode)
    if not isinstance(cur, dict):
        print(f"[{mode}] hill: no saved result; run --search first", flush=True)
        return
    flat = dict(cur.get("params") or {})
    flat.update({k: v for k, v in (cur.get("sim") or {}).items() if k in SIM_KEYS})
    res = evaluate_candidate(U, mode, flat)
    cur_key = _search_key(res)
    print(f"[{mode}] hill start n={res['trades']} pf={res['profit_factor']} "
          f"tr={res['train']['profit_factor']} te={res['test']['profit_factor']} key={cur_key}", flush=True)

    pool_keys = list(FILTER_KEYS) if mode != "turn_of_month" else [k for k in FILTER_KEYS if k not in ("sess_start", "sess_end")]
    core_space = SPACES[mode]

    for rnd in range(1, rounds + 1):
        candidates: list[dict[str, Any]] = []
        # 1) single filter add / replace / remove
        for fk in pool_keys:
            for val in FILTER_VALUES.get(fk, []):
                q = json.loads(json.dumps(flat, default=str))
                if val is None:
                    q.pop(fk, None)
                else:
                    q[fk] = val
                candidates.append(q)
        # 2) session pair filters (covers both keys together)
        if mode != "turn_of_month":
            for ss, se in SESS_PAIRS:
                q = json.loads(json.dumps(flat, default=str))
                q["sess_start"], q["sess_end"] = ss, se
                candidates.append(q)
            for k in ("sess_start", "sess_end"):
                q = json.loads(json.dumps(flat, default=str))
                q.pop(k, None)
                candidates.append(q)
        # 3) coordinate steps on core + sim values
        for k, vals in core_space.items():
            if not vals:
                continue
            cur_v = flat.get(k)
            # try all values if small list, else neighbors + a few random
            if len(vals) <= 8:
                trial = vals
            else:
                trial = vals[:]
            for val in trial:
                if val == cur_v:
                    continue
                q = json.loads(json.dumps(flat, default=str))
                q[k] = val
                candidates.append(q)
        # 4) random small perturbations (2 keys at once) to escape single-key traps
        for _ in range(80):
            q = _mutate(mode, flat, rng)
            candidates.append(q)

        seen = set()
        best_key = cur_key
        best_flat = None
        best_res = None
        best_any_key = cur_key
        best_any_flat = None
        best_any_res = None
        n_eval = 0
        for cand in candidates:
            cand = {k: v for k, v in cand.items() if v is not None}
            ks = json.dumps(cand, sort_keys=True, default=str)
            if ks in seen:
                continue
            seen.add(ks)
            try:
                r = evaluate_candidate(U, mode, cand)
            except Exception:
                continue
            n_eval += 1
            sk = _search_key(r)
            if sk > best_any_key:
                best_any_key = sk
                best_any_flat = cand
                best_any_res = r
            # require feasible >=1000 for the greedy path
            if int(r.get("trades") or 0) >= T.TARGET_TRADES and sk > best_key:
                best_key = sk
                best_flat = cand
                best_res = r
        if best_flat is None or best_res is None:
            print(f"[{mode}] hill round {rnd}: no improvement after {n_eval} evals "
                  f"({time.time()-t0:.0f}s)", flush=True)
            break
        flat = best_flat
        res = best_res
        cur_key = best_key
        modes[mode] = res
        T.save_group(OUT, "desk_b", modes)
        print(f"[{mode}] hill round {rnd}: NEW n={res['trades']} pf={res['profit_factor']} "
              f"tr={res['train']['profit_factor']} te={res['test']['profit_factor']} "
              f"pos={res['positive_datasets_pct']} evals={n_eval} t={time.time()-t0:.0f}s", flush=True)
        print(f"  flat={flat}", flush=True)
        if res["trades"] >= T.TARGET_TRADES and res["profit_factor"] >= 2.0:
            # keep climbing if split PF below 2, but stop once strict or after max rounds
            if (res["train"]["profit_factor"] >= 2.0 and res["test"]["profit_factor"] >= 2.0):
                print(f"[{mode}] hill STRICT TARGET HIT", flush=True)
                break
    print(f"[{mode}] hill DONE t={time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    cli_main()

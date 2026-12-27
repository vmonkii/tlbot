#!/usr/bin/env python3
"""Honest parameter search for the 8 research_desk_c/d card modes.

Data: real /tmp/mega_cache bars (35 markets x 5m/15m/1h/4h/1d). Costs and
next-bar/next-session fills mirror research_desk_c/d. Outputs full metrics via
tune_common.summarize (most recent 1,000 trades, 70/30 chronological split).

Usage:
  .venv/bin/python tune_desk_cd.py cache
  .venv/bin/python tune_desk_cd.py mode <name>
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import pickle
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import research_desk_c as C  # noqa: E402
import research_desk_d as D  # noqa: E402
import tune_common as T  # noqa: E402

CACHE_DIR = Path("/tmp/mega_cache")
PREP_PKL = Path("/tmp/tune_cd_prep.pkl")
OUT = ROOT / "data" / "tune_desk_cd.json"
ET = ZoneInfo("America/New_York")
BUCHAREST = ZoneInfo("Europe/Bucharest")


def _atr_arr(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> np.ndarray:
    n = len(c)
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    out = np.empty(n)
    a = tr[0]
    for i in range(n):
        a = (a * 13.0 + tr[i]) / 14.0
        out[i] = a
    return out


def _asset(name: str) -> str:
    sym = name.rsplit("_", 1)[0].upper()
    if sym.endswith("USDT"):
        return "crypto"
    if sym.endswith("_X"):
        return "fx"
    return "futures"


def _cost_params(name: str) -> tuple[float, float]:
    root = name.split("_")[0].upper()
    if root in C.COST_ABS:
        return 0.0, float(C.COST_ABS[root])
    if name.upper().startswith(("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "LTC")):
        return float(C.COST_FRAC["crypto"]), 0.0
    if "_X_" in name.upper():
        return float(C.COST_FRAC["fx"]), 0.0
    return float(C.COST_FRAC["futures"]), 0.0


def _cost(name: str, price: float) -> float:
    cf, ca = _cost_params(name)
    return ca if ca > 0 else cf * float(price)


def build_cache() -> dict[str, Any]:
    t0 = time.time()
    tfs = ("5m", "15m", "1h", "4h", "1d")
    out: dict[str, list[dict[str, Any]]] = {tf: [] for tf in tfs}
    for tf in tfs:
        for fp in sorted(CACHE_DIR.glob(f"*_{tf}.json")):
            name = fp.stem
            raw = json.loads(fp.read_text())
            if len(raw) < 30:
                continue
            t = np.array([b["t"] for b in raw], dtype=np.int64)
            o = np.array([b["o"] for b in raw], dtype=float)
            h = np.array([b["h"] for b in raw], dtype=float)
            l = np.array([b["l"] for b in raw], dtype=float)
            c = np.array([b["c"] for b in raw], dtype=float)
            v = np.array([b.get("v", 0.0) or 0.0 for b in raw], dtype=float)
            atr = _atr_arr(h, l, c)
            idx = pd.to_datetime(t, unit="ms", utc=True)
            et = idx.tz_convert("America/New_York")
            bu = idx.tz_convert("Europe/Bucharest")
            utc_day = idx.strftime("%Y-%m-%d").to_numpy()
            et_day = et.strftime("%Y-%m-%d").to_numpy()
            bu_day = bu.strftime("%Y-%m-%d").to_numpy()
            out[tf].append({
                "name": name, "tf": tf, "asset": _asset(name),
                "t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "atr": atr,
                "et_min": (et.hour * 60 + et.minute).to_numpy(np.int32),
                "et_hour": et.hour.to_numpy(np.int16),
                "et_wd": et.day_of_week.to_numpy(np.int8),
                "et_day": et_day, "et_ord": np.array([pd.Timestamp(x).toordinal() for x in et_day], np.int32),
                "utc_day": utc_day, "utc_ord": np.array([pd.Timestamp(x).toordinal() for x in utc_day], np.int32),
                "utc_hour": idx.hour.to_numpy(np.int16),
                "bu_hour": bu.hour.to_numpy(np.int16),
                "bu_day": bu_day, "bu_ord": np.array([pd.Timestamp(x).toordinal() for x in bu_day], np.int32),
            })
        print(f"cache {tf}: {len(out[tf])} datasets in {time.time()-t0:.1f}s", flush=True)
    PREP_PKL.write_bytes(pickle.dumps(out, protocol=pickle.HIGHEST_PROTOCOL))
    return out


def load_cache() -> dict[str, list[dict[str, Any]]]:
    if not PREP_PKL.exists():
        return build_cache()
    return pickle.loads(PREP_PKL.read_bytes())


def _day_groups(ord_arr: np.ndarray) -> list[tuple[int, int]]:
    if len(ord_arr) == 0:
        return []
    starts = np.r_[0, np.flatnonzero(ord_arr[1:] != ord_arr[:-1]) + 1]
    ends = np.r_[starts[1:], len(ord_arr)]
    return [(int(a), int(b)) for a, b in zip(starts, ends)]


# ------------------------------------------------------------------ metrics
def _summarize(trades: list[dict[str, Any]], params: dict[str, Any],
               tf: str, universe: str, note: str, extra: dict | None = None) -> dict[str, Any]:
    r = T.summarize(trades, params, universe=universe, note=note, extra=extra)
    r["timeframe"] = tf
    return r


def load_out() -> dict[str, Any]:
    if OUT.exists():
        try:
            d = json.loads(OUT.read_text())
            if isinstance(d, dict) and isinstance(d.get("modes"), dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {"group": "desk_cd", "modes": {}}


def save_mode(mode: str, res: dict[str, Any], replace: bool = True) -> None:
    d = load_out()
    cur = d["modes"].get(mode)
    if replace or cur is None or T.rank_key(res) > T.rank_key(cur):
        d["modes"][mode] = res
        T.save_group(OUT, "desk_cd", d["modes"])
    T.print_best(mode, res)


# ------------------------------------------------------------------ 1 internal bar strength (daily)
def prep_internal(univ: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    ds = []
    for d in univ["1d"]:
        c = d["c"]
        n = len(c)
        ma = {}
        for p in (5, 10, 20, 50, 100, 200):
            s = np.full(n, np.nan)
            if n >= p:
                s[p - 1:] = np.convolve(c, np.ones(p), mode="valid") / p
            ma[p] = s
        ar = np.ones(n)
        for k in range(50, n):
            ar[k] = d["atr"][k] / max(float(np.mean(d["atr"][k - 50:k])), 1e-12)
        # daily RSI(14) simple rolling
        diff = np.diff(c, prepend=c[0])
        up = np.where(diff > 0, diff, 0.0)
        dn = np.where(diff < 0, -diff, 0.0)
        rsi = np.full(n, 50.0)
        for k in range(14, n):
            u = float(np.mean(up[k - 13:k + 1]))
            dd = float(np.mean(dn[k - 13:k + 1]))
            rsi[k] = 100.0 if dd <= 0 else 100.0 - 100.0 / (1.0 + u / dd)
        ds.append({"name": d["name"], "t": d["t"], "o": d["o"], "h": d["h"], "l": d["l"],
                   "c": c, "atr": d["atr"], "ma": ma, "ar": ar, "rsi": rsi, "wd": d["et_wd"]})
    return ds


def eval_internal(p: dict[str, Any], ds: list[dict[str, Any]]) -> dict[str, Any]:
    th = float(p["th"])
    ex = float(p["exit_th"])
    ms = int(p["max_sessions"])
    side_mode = p.get("side", "long")
    entry_mode = p.get("entry_mode", "close")
    trend = p.get("trend", "off")
    ma_n = int(p.get("ma_n", 50))
    atr_f = p.get("atr_filter", "all")
    atr_th = float(p.get("atr_th", 1.0))
    stop_atr = float(p.get("stop_atr", 0.0))
    tgt_atr = float(p.get("target_atr", 0.0))
    rsi_min = p.get("rsi_min")
    rsi_max = p.get("rsi_max")
    weekdays = p.get("weekdays")
    trades = []
    for d in ds:
        o, h, l, c, atr, t = d["o"], d["h"], d["l"], d["c"], d["atr"], d["t"]
        ma = d["ma"].get(ma_n) if ma_n else None
        n = len(c)
        rng = np.maximum(h - l, 1e-12)
        ibs = (c - l) / rng
        i = 0
        while i < n - 1:
            s = 0
            if ibs[i] < th:
                s = 1
            elif ibs[i] > 1.0 - th:
                s = -1
            if side_mode == "long" and s < 0:
                s = 0
            if side_mode == "short" and s > 0:
                s = 0
            if s != 0 and weekdays is not None and int(d["wd"][i]) not in weekdays:
                s = 0
            if s != 0 and trend != "off" and ma is not None and np.isfinite(ma[i]):
                above = c[i] > ma[i]
                if trend == "with" and ((s > 0 and not above) or (s < 0 and above)):
                    s = 0
                if trend == "against" and ((s > 0 and above) or (s < 0 and not above)):
                    s = 0
            if s != 0 and atr_f != "all":
                if atr_f == "high" and d["ar"][i] < atr_th:
                    s = 0
                if atr_f == "low" and d["ar"][i] > atr_th:
                    s = 0
            if s != 0 and rsi_min is not None and (not np.isfinite(d["rsi"][i]) or d["rsi"][i] < float(rsi_min)):
                s = 0
            if s != 0 and rsi_max is not None and (not np.isfinite(d["rsi"][i]) or d["rsi"][i] > float(rsi_max)):
                s = 0
            if s == 0:
                i += 1
                continue
            if entry_mode == "close":
                ei = i
                ent = float(c[i])
                check_start = i + 1
                risk = float(atr[i]) if atr[i] > 0 else ent * 0.005
            else:
                ei = i + 1
                ent = float(o[ei])
                check_start = ei
                risk = float(atr[i]) if atr[i] > 0 else ent * 0.005
            if not (ent > 0 and risk > 0 and np.isfinite(ent)):
                i += 1
                continue
            stop = ent - s * stop_atr * risk if stop_atr > 0 else None
            tgt = ent + s * tgt_atr * risk if tgt_atr > 0 else None
            cost = _cost(d["name"], ent)
            max_j = min(n - 1, ei + ms)
            exit_j = max_j
            exit_p = float(c[max_j])
            done = False
            for j in range(check_start, min(n, ei + ms + 1)):
                if stop is not None or tgt is not None:
                    if s > 0:
                        if stop is not None and l[j] <= stop:
                            exit_j, exit_p, done = j, stop, True
                            break
                        if tgt is not None and h[j] >= tgt:
                            exit_j, exit_p, done = j, tgt, True
                            break
                    else:
                        if stop is not None and h[j] >= stop:
                            exit_j, exit_p, done = j, stop, True
                            break
                        if tgt is not None and l[j] <= tgt:
                            exit_j, exit_p, done = j, tgt, True
                            break
                if j > ei:
                    ex_hit = (ibs[j] > ex) if s > 0 else (ibs[j] < 1.0 - ex)
                    if ex_hit or (j - ei) >= ms:
                        exit_j, exit_p, done = j, float(c[j]), True
                        break
            if not done:
                exit_j = max_j
                exit_p = float(c[exit_j])
            rr = (s * (exit_p - ent) - cost) / risk
            trades.append({"entry_t": int(t[ei]), "exit_t": int(t[exit_j]), "r": rr, "ds": d["name"]})
            i = exit_j + 1
    return _summarize(trades, p, "1d", "expanded 35 daily datasets (10y where available)",
                      "Daily OHLC weak-close IBS entry at close/next open; IBS exit or max_sessions; net fees; stop-first if stop/target same bar.")


def search_internal(ds: list[dict[str, Any]]) -> dict[str, Any]:
    best = None
    for th in (0.05, 0.075, 0.1, 0.125, 0.15, 0.2, 0.25):
        for ex in (0.6, 0.7, 0.8, 0.9):
            for ms in (3, 5, 10, 20, 40):
                for side in ("long", "short", "both"):
                    for entry_mode in ("close", "next_open"):
                        for trend in ("off", "with", "against"):
                            for ma_n in (20, 50, 200):
                                for atr_f, atr_th in (("all", 1.0), ("low", 1.2), ("high", 0.8)):
                                    p = {"th": th, "exit_th": ex, "max_sessions": ms, "side": side,
                                         "entry_mode": entry_mode, "trend": trend, "ma_n": ma_n,
                                         "atr_filter": atr_f, "atr_th": atr_th}
                                    r = eval_internal(p, ds)
                                    if r["trades"] < 1000:
                                        continue
                                    if best is None or T.rank_key(r) > T.rank_key(best):
                                        best = r
                                        print("best", p, r["trades"], r["profit_factor"],
                                              r["train"]["profit_factor"], r["test"]["profit_factor"], flush=True)
    return best


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["cache", "internal", "mode"])
    ap.add_argument("name", nargs="?")
    args = ap.parse_args()
    if args.cmd == "cache":
        univ = build_cache()
        print("cached", {k: len(v) for k, v in univ.items()})
        return
    univ = load_cache()
    if args.cmd == "internal":
        ds = prep_internal(univ)
        best = search_internal(ds)
        if best:
            save_mode("ath_internal_bar_strength", best)
        return


if __name__ == "__main__":
    main()

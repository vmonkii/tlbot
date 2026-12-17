#!/usr/bin/env python3
"""Extra trend/seasonality backtests: Chandelier trend + last-half-hour momentum."""
from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

import research_desk_c as C

ET = ZoneInfo("America/New_York")
OUT = Path(__file__).resolve().parent / "data" / "desk_research_d.json"


def ema_arr(a: np.ndarray, p: int) -> np.ndarray:
    out = np.empty(len(a))
    out[:] = np.nan
    if len(a) < p:
        return out
    v = float(a[:p].mean())
    out[p - 1] = v
    m = 2.0 / (p + 1)
    for i in range(p, len(a)):
        v = (a[i] - v) * m + v
        out[i] = v
    return out


def atr_ohlc(bars: list[dict], p: int) -> np.ndarray:
    n = len(bars)
    h = np.array([b["h"] for b in bars], float)
    l = np.array([b["l"] for b in bars], float)
    c = np.array([b["c"] for b in bars], float)
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    out = np.empty(n)
    a = tr[0]
    for i in range(n):
        a = (a * (p - 1) + tr[i]) / p
        out[i] = a
    return out


def bt_chandelier(name: str, params: dict) -> list[dict]:
    bars = C.load(name)
    if not bars:
        return []
    c = np.array([b["c"] for b in bars], float)
    h = np.array([b["h"] for b in bars], float)
    l = np.array([b["l"] for b in bars], float)
    o = np.array([b["o"] for b in bars], float)
    fast = ema_arr(c, int(params["fast"]))
    slow = ema_arr(c, int(params["slow"]))
    atr = atr_ohlc(bars, int(params["atr_p"]))
    trend_ema = ema_arr(c, 200) if params.get("trend") == "ema200" else None
    mult = float(params["mult"])
    trades = []
    pos = None
    for i in range(201, len(bars) - 1):
        if np.isnan(fast[i]) or np.isnan(slow[i]) or np.isnan(atr[i]) or atr[i] <= 0:
            continue
        if pos is not None:
            side = pos["side"]
            hit = l[i] <= pos["stop"] if side > 0 else h[i] >= pos["stop"]
            if hit:
                exit_p = pos["stop"]
                if side > 0 and o[i] < exit_p:
                    exit_p = o[i]
                if side < 0 and o[i] > exit_p:
                    exit_p = o[i]
                r = (side * (exit_p - pos["entry"]) - C.cost_for(name, pos["entry"])) / pos["risk"]
                trades.append({"entry_t": bars[pos["entry_i"]]["t"], "exit_t": bars[i]["t"],
                               "entry_i": pos["entry_i"], "exit_i": i, "r": r})
                pos = None
            else:
                if side > 0:
                    pos["best"] = max(pos["best"], h[i])
                    pos["stop"] = max(pos["stop"], pos["best"] - mult * atr[i])
                else:
                    pos["best"] = min(pos["best"], l[i])
                    pos["stop"] = min(pos["stop"], pos["best"] + mult * atr[i])
                if i - pos["entry_i"] > int(params.get("max_hold", 200)):
                    r = (side * (c[i] - pos["entry"]) - C.cost_for(name, pos["entry"])) / pos["risk"]
                    trades.append({"entry_t": bars[pos["entry_i"]]["t"], "exit_t": bars[i]["t"],
                                   "entry_i": pos["entry_i"], "exit_i": i, "r": r})
                    pos = None
        if pos is not None:
            continue
        up = fast[i] > slow[i] and fast[i - 1] <= slow[i - 1]
        dn = fast[i] < slow[i] and fast[i - 1] >= slow[i - 1]
        side = 0
        if up and (trend_ema is None or c[i] > trend_ema[i]):
            side = 1
        elif dn and (trend_ema is None or c[i] < trend_ema[i]):
            side = -1
        if side == 0:
            continue
        entry = o[i + 1]
        risk = mult * atr[i]
        if risk <= 0 or risk > entry * 0.25:
            continue
        stop = entry - side * risk
        pos = {"side": side, "entry": entry, "stop": stop, "risk": risk, "best": entry, "entry_i": i + 1}
    if pos is not None:
        i = len(bars) - 1
        r = (pos["side"] * (c[i] - pos["entry"]) - C.cost_for(name, pos["entry"])) / pos["risk"]
        trades.append({"entry_t": bars[pos["entry_i"]]["t"], "exit_t": bars[i]["t"],
                       "entry_i": pos["entry_i"], "exit_i": i, "r": r})
    return trades


def bt_last_half_hour(name: str, params: dict) -> list[dict]:
    bars = C.load(name)
    if not bars:
        return []
    atr = C.atr14(bars)
    sessions = C.rth_sessions(bars)
    trades = []
    for day, s in sorted(sessions.items()):
        if not s["bars"]:
            continue
        i0 = s["bars"][0]
        first = [i for i in s["bars"] if C.et_info(bars[i]["t"])[1] < 600]  # <= 10:00
        if not first:
            continue
        i_open = i0
        i_first_end = first[-1]
        ret1 = bars[i_first_end]["c"] - bars[i_open]["o"]
        # entry at 15:30 ET bar (or last bar before 15:55)
        entry_i = None
        exit_i = None
        for i in s["bars"]:
            minute = C.et_info(bars[i]["t"])[1]
            if minute >= 930 and entry_i is None:
                entry_i = i
            if minute >= 955:
                exit_i = i
                break
        if entry_i is None or exit_i is None:
            continue
        side = 1 if ret1 > 0 else (-1 if ret1 < 0 else 0)
        if params.get("side") == "long" and side < 0:
            side = 0
        if side == 0:
            continue
        entry = bars[entry_i]["c"]
        risk = float(atr[entry_i]) if atr[entry_i] > 0 else entry * 0.005
        exit_p = bars[exit_i]["c"]
        stop_atr = float(params.get("stop_atr", 0.0))
        if stop_atr > 0:
            stop = entry - side * stop_atr * risk
            for j in range(entry_i + 1, exit_i + 1):
                if (side > 0 and bars[j]["l"] <= stop) or (side < 0 and bars[j]["h"] >= stop):
                    exit_p = stop
                    exit_i = j
                    break
        r = (side * (exit_p - entry) - C.cost_for(name, entry)) / risk
        trades.append({"entry_t": bars[entry_i]["t"], "exit_t": bars[exit_i]["t"],
                       "entry_i": entry_i, "exit_i": exit_i, "r": r})
    return trades


FAMILIES = {
    "chandelier_trend": {
        "timeframe": "1h/4h",
        "names": ["NQ_F_1h", "ES_F_1h", "GC_F_1h", "CL_F_1h", "NQ_F_4h", "ES_F_4h", "GC_F_4h",
                  "BTCUSDT_4h", "ETHUSDT_4h", "SOLUSDT_4h"],
        "fn": lambda names, p: {n: bt_chandelier(n, p) for n in names},
        "grid": [{"fast": f, "slow": s, "atr_p": a, "mult": m, "trend": t}
                 for f in (20, 50) for s in (100, 200) for a in (14, 22)
                 for m in (2.0, 3.0, 4.0) for t in ("off", "ema200")],
    },
    "last_half_hour": {
        "timeframe": "5m",
        "names": ["NQ_F_5m", "ES_F_5m"],
        "fn": lambda names, p: {n: bt_last_half_hour(n, p) for n in names},
        "grid": [{"side": sd, "stop_atr": sa} for sd in ("both", "long") for sa in (0.0, 1.5)],
    },
}


def run() -> None:
    n_map = {}
    for fam in FAMILIES.values():
        for name in fam["names"]:
            bars = C.load(name)
            if bars:
                n_map[name] = len(bars)
    out: dict = {"generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                 "datasets": sorted(n_map), "families": {}}
    total = 0
    for mode, fam in FAMILIES.items():
        rows = []
        for p in fam["grid"]:
            per_ds = fam["fn"](fam["names"], p)
            total += len(fam["names"])
            agg = C.aggregate(per_ds, n_map)
            if agg["trades"] < 3:
                continue
            tr, te = agg["train"]["expectancy"], agg["test"]["expectancy"]
            score = min(tr, te) * 10 + agg["expectancy"] * math.log1p(agg["trades"]) * (
                0.5 + agg.get("positive_datasets_pct", 0) / 100.0) - 0.002 * agg["max_dd"]
            all_m = {k: agg[k] for k in ("trades", "win_rate", "expectancy", "total_r",
                                          "profit_factor", "max_dd", "avg_win", "avg_loss",
                                          "positive_datasets_pct", "datasets")}
            rows.append({"params": p, "all": all_m, "train": agg["train"], "test": agg["test"],
                         "positive_datasets_pct": agg["positive_datasets_pct"], "score": round(score, 4)})
        rows.sort(key=lambda r: -r["score"])
        if not rows:
            continue
        best = rows[0]
        all_m = best["all"]
        passed = (all_m["trades"] >= 30 and best["train"]["expectancy"] > 0
                  and best["test"]["expectancy"] > 0 and all_m["profit_factor"] >= 1.05
                  and all_m["positive_datasets_pct"] >= 35.0)
        out["families"][mode] = {"mode": mode, "timeframe": fam["timeframe"], "params": best["params"],
                                 "all": all_m, "train": best["train"], "test": best["test"],
                                 "positive_datasets_pct": best["positive_datasets_pct"],
                                 "passed": passed, "top": rows[:5]}
        print(f"{mode:24s} passed={passed} trades={all_m['trades']} wr={all_m['win_rate']} exp={all_m['expectancy']} "
              f"pf={all_m['profit_factor']} pos={all_m['positive_datasets_pct']} params={best['params']}")
    out["variants_tested"] = sum(len(f["grid"]) for f in FAMILIES.values())
    out["backtests"] = total
    OUT.write_text(json.dumps(out, indent=1))
    print("saved", OUT, "backtests", total)


if __name__ == "__main__":
    run()

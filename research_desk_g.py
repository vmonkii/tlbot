#!/usr/bin/env python3
"""Backtest Andre Diaz's NY 1H/4H imbalance retracement model.

Public rules (YouTube @FBACAPITAL / Instagram @iamandrediaz):
  - New York session only; entries around 09:30-11:00 ET; one trade per day.
  - Bias: trade with the short-term trend, using the prior day's direction plus
    the London session direction.
  - Setup: price retraces into a 1H/4H imbalance (FVG) left by an impulsive
    candle, then continues with the trend.
  - Entry: at the imbalance on the retracement (bar-close approximation).
  - Stop: beyond the local low/high (30-50 NQ points; ATR proxy here).
  - Target: TP1 about 1R, TP2 about 2R; stop to break-even at +1R.
  - Usually done by 10:00-11:00 ET.

Only entries, stops, targets and setup rules are modelled. Risk size is set by
the bot, so no risk percent or position sizing is used.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

CACHE_DIRS = [ROOT / "data" / "research_cache", ROOT / "data" / "backtest_cache"]
OUT = ROOT / "data" / "desk_research_g.json"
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


def et_info(ts_ms: int) -> tuple[str, int, int]:
    d = datetime.fromtimestamp(ts_ms / 1000.0, ET)
    return d.strftime("%Y-%m-%d"), d.hour * 60 + d.minute, d.weekday()


def _hourly_bars(bars: list[dict]) -> list[dict]:
    """Group input bars into UTC-hour bars for the 1H imbalance proxy."""
    out: list[dict] = []
    cur_key = None
    cur = None
    for b in bars:
        key = int(b["t"]) // 3600000
        if key != cur_key:
            if cur is not None:
                out.append(cur)
            cur_key = key
            cur = {"t": int(b["t"]), "t_end": int(b["t"]), "o": float(b["o"]),
                   "h": float(b["h"]), "l": float(b["l"]), "c": float(b["c"])}
        else:
            cur["h"] = max(cur["h"], float(b["h"]))
            cur["l"] = min(cur["l"], float(b["l"]))
            cur["c"] = float(b["c"])
            cur["t_end"] = int(b["t"])
    if cur is not None:
        out.append(cur)
    return out


def _prepare(bars: list[dict], life_hours: int = 12) -> dict:
    """Precompute ATR, daily/London bias and 1H FVG touch flags once per dataset."""
    n = len(bars)
    atr = atr14(bars)
    h1 = _hourly_bars(bars)
    zones: list[dict] = []
    for j in range(2, len(h1)):
        a, b = h1[j - 2], h1[j]
        created = b["t_end"] + 1
        if b["l"] > a["h"]:
            zones.append({"created": created, "lo": float(a["h"]), "hi": float(b["l"]), "side": 1})
        elif b["h"] < a["l"]:
            zones.append({"created": created, "lo": float(b["h"]), "hi": float(a["l"]), "side": -1})

    # Daily direction and London-session direction in ET.
    day_open: dict[str, float] = {}
    day_close: dict[str, float] = {}
    day_last_t: dict[str, int] = {}
    lon_open: dict[str, float] = {}
    lon_close: dict[str, float] = {}
    day_order: list[str] = []
    for i, bar in enumerate(bars):
        d, minute, wd = et_info(bar["t"])
        if wd >= 5:
            continue
        if d not in day_open:
            day_open[d] = float(bar["o"])
            day_order.append(d)
        day_close[d] = float(bar["c"])
        day_last_t[d] = i
        if 180 <= minute < 480:  # 03:00-08:00 ET London window
            if d not in lon_open:
                lon_open[d] = float(bar["o"])
            lon_close[d] = float(bar["c"])
    prev_dir: dict[str, int] = {}
    for k, d in enumerate(day_order):
        if k == 0:
            prev_dir[d] = 0
            continue
        pd = day_order[k - 1]
        diff = day_close[pd] - day_open[pd]
        prev_dir[d] = 1 if diff > 0 else (-1 if diff < 0 else 0)
    lon_dir: dict[str, int] = {}
    for d in day_order:
        if d in lon_open and d in lon_close:
            diff = lon_close[d] - lon_open[d]
            lon_dir[d] = 1 if diff > 0 else (-1 if diff < 0 else 0)
        else:
            lon_dir[d] = 0

    life_ms = int(life_hours) * 3600000
    long_zone = np.zeros(n, dtype=bool)
    short_zone = np.zeros(n, dtype=bool)
    for i, bar in enumerate(bars):
        t = int(bar["t"])
        hi = float(bar["h"])
        lo = float(bar["l"])
        c = float(bar["c"])
        # Scan recent zones only (oldest first, newest last).
        for z in reversed(zones):
            if z["created"] > t:
                continue
            if t - z["created"] > life_ms:
                break
            if z["side"] == 1:
                # bullish FVG: retrace down into [lo, hi], close holds above lo
                if lo <= z["hi"] and c >= z["lo"]:
                    long_zone[i] = True
                    break
            else:
                # bearish FVG: retrace up into [lo, hi], close holds below hi
                if hi >= z["lo"] and c <= z["hi"]:
                    short_zone[i] = True
                    break
    return {"atr": atr, "prev_dir": prev_dir, "lon_dir": lon_dir,
            "long_zone": long_zone, "short_zone": short_zone}


def _bias_ok(mode: str, side: int, day: str, prep: dict) -> bool:
    if mode == "off":
        return True
    p = prep["prev_dir"].get(day, 0)
    l = prep["lon_dir"].get(day, 0)
    if mode == "both":
        return p == side and l == side
    if mode == "prev":
        return p == side
    if mode == "london":
        return l == side
    return False


def bt_andre_diaz_imbalance(names: list[str], params: dict) -> dict[str, list[dict]]:
    bias_mode = str(params["bias"])
    stop_atr = float(params["stop_atr"])
    rr = float(params["rr"])
    exit_min = int(params["exit_min"])
    entries_end = int(params.get("entries_end", 660))
    be_at = float(params.get("be_at", 1.0))
    life_hours = int(params.get("fvg_life_hours", 12))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        prep = _prepare(bars, life_hours=life_hours)
        atr = prep["atr"]
        long_zone = prep["long_zone"]
        short_zone = prep["short_zone"]
        # Bars grouped by ET day, preserving order.
        by_day: dict[str, list[int]] = {}
        for i, bar in enumerate(bars):
            d, _minute, wd = et_info(bar["t"])
            if wd < 5:
                by_day.setdefault(d, []).append(i)
        trades: list[dict] = []
        for day, idxs in by_day.items():
            entry_i = None
            side = 0
            for i in idxs:
                _d, minute, _wd = et_info(bars[i]["t"])
                if minute < 570:
                    continue
                if minute >= entries_end:
                    break
                if long_zone[i] and _bias_ok(bias_mode, 1, day, prep):
                    entry_i = i
                    side = 1
                    break
                if short_zone[i] and _bias_ok(bias_mode, -1, day, prep):
                    entry_i = i
                    side = -1
                    break
            if entry_i is None:
                continue
            entry = float(bars[entry_i]["c"])
            risk = stop_atr * float(atr[entry_i])
            if not math.isfinite(risk) or risk <= 0:
                continue
            stop = entry - risk if side > 0 else entry + risk
            target = entry + rr * risk if side > 0 else entry - rr * risk
            exit_i = entry_i
            exit_p = entry
            be_moved = False
            # Walk forward within the same ET day, or until 15:55 ET.
            for j in idxs:
                if j <= entry_i:
                    continue
                _d2, m2, _wd2 = et_info(bars[j]["t"])
                bar = bars[j]
                hi = float(bar["h"])
                lo = float(bar["l"])
                c = float(bar["c"])
                if side > 0:
                    if lo <= stop:
                        exit_i, exit_p = j, stop
                        break
                    if hi >= target:
                        exit_i, exit_p = j, target
                        break
                else:
                    if hi >= stop:
                        exit_i, exit_p = j, stop
                        break
                    if lo <= target:
                        exit_i, exit_p = j, target
                        break
                if be_at > 0 and not be_moved:
                    reached = (hi >= entry + be_at * risk) if side > 0 else (lo <= entry - be_at * risk)
                    if reached:
                        stop = entry
                        be_moved = True
                if m2 >= exit_min or m2 >= 955:
                    exit_i, exit_p = j, c
                    break
            else:
                j = idxs[-1]
                exit_i, exit_p = j, float(bars[j]["c"])
            if exit_i == entry_i:
                continue
            r = (side * (exit_p - entry) - cost_for(name, entry)) / risk
            trades.append({"entry_t": bars[entry_i]["t"], "exit_t": bars[exit_i]["t"],
                           "entry_i": entry_i, "exit_i": exit_i, "r": r})
        per_ds[name] = trades
    return per_ds


FAMILIES: dict[str, dict] = {
    "andre_diaz_imbalance": {
        "timeframe": "15m", "fn": bt_andre_diaz_imbalance,
        "names": ["NQ_F_15m", "ES_F_15m", "NQ_F_5m", "ES_F_5m",
                  "GC_F_15m", "CL_F_15m", "EURUSD_X_15m", "GBPUSD_X_15m"],
        "grid": [
            {"bias": bias, "stop_atr": sa, "rr": rr, "exit_min": xm,
             "entries_end": 660, "be_at": 1.0, "fvg_life_hours": 12}
            for bias in ("both", "prev", "off")
            for sa in (1.0, 1.5)
            for rr in (2.0, 3.0)
            for xm in (660, 720)
        ],
    },
}


def run() -> dict:
    n_map: dict[str, int] = {}
    for fam in FAMILIES.values():
        for name in fam["names"]:
            bars = load(name)
            if bars:
                n_map[name] = len(bars)
    out: dict = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source_note": ("Andre Diaz public rules (YouTube @FBACAPITAL, Instagram @iamandrediaz): "
                        "NY session 09:30-11:00 ET, prior-day + London bias, 1H/4H FVG retracement, "
                        "ATR proxy for 30-50 point stop, 1R break-even, 2R/3R target. "
                        "15m/5m bar-close approximation; cached intraday data is about 46 days."),
        "datasets": sorted(n_map), "families": {},
    }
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
                                     "positive_datasets_pct": 0.0, "passed": False, "top": []}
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
            "top": [{k: r[k] for k in ("params", "all", "train", "test", "positive_datasets_pct", "score")}
                    for r in rows[:5]],
        }
        print(f"{mode:28s} passed={passed} trades={all_m['trades']} wr={all_m['win_rate']} "
              f"exp={all_m['expectancy']} pf={all_m['profit_factor']} "
              f"pos={all_m['positive_datasets_pct']} params={best['params']}")
    out["variants_tested"] = sum(len(f["grid"]) for f in FAMILIES.values())
    out["backtests"] = total_backtests
    OUT.write_text(json.dumps(out, indent=1))
    print(f"saved {OUT} variants={out['variants_tested']} backtests={total_backtests}")
    return out


if __name__ == "__main__":
    run()

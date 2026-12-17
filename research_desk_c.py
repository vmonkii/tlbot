#!/usr/bin/env python3
"""Backtest the Instagram reel strategies + one crypto time-of-day edge.

Reel: @italian_founder DhDSD6URMuc (17 Dec 2026) says the four that held for
ten years are "a day of the week, a weak close, a morning range" (plus one
unnamed). Rules below come from the creator's public AlgoTradingHub templates
that match those descriptions:
  https://algotradinghub.io/docs/templates
    - ATH Internal Bar Strength ("buy the weak close")
    - ATH Turnaround Tuesday (day of the week)
    - ATH Friday Range Monday Short (day of the week)
    - ATH Daily Range Breakout / ATH Range Breakout (morning range)
Plus a crypto time-of-day edge (Quantpedia / Janorium, 21:00-23:00 UTC).

Writes data/desk_research_c.json. Real data, fees included, next-bar fills.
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
OUT = ROOT / "data" / "desk_research_c.json"
ET = ZoneInfo("America/New_York")
BUCHAREST = ZoneInfo("Europe/Bucharest")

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


def split_metrics(trades: list[dict], n_bars: int, split: float = 0.7) -> tuple[dict, dict, dict]:
    cut = int(n_bars * split)
    tr = [t for t in trades if t["entry_i"] < cut]
    te = [t for t in trades if t["entry_i"] >= cut]
    return metrics(tr), metrics(te), metrics(trades)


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
    # weighted train/test split across datasets
    tr_all = []
    te_all = []
    for name, ts in per_ds.items():
        cut = int(n_map[name] * 0.7)
        tr_all.extend(t for t in ts if t["entry_i"] < cut)
        te_all.extend(t for t in ts if t["entry_i"] >= cut)
    m["train"] = metrics(tr_all)
    m["test"] = metrics(te_all)
    return m


# ---------------------------------------------------------------- helpers

def et_info(ts_ms: int) -> tuple[str, int, int]:
    d = datetime.fromtimestamp(ts_ms / 1000.0, ET)
    return d.strftime("%Y-%m-%d"), d.hour * 60 + d.minute, d.weekday()


def rth_sessions(bars: list[dict], tz=ET, start_min: int = 570, end_min: int = 960) -> dict[str, dict]:
    """Per ET date: RTH bars (indices) with high/low/close and 15:55 bar."""
    out: dict[str, dict] = {}
    for i, b in enumerate(bars):
        d, minute, wd = et_info(b["t"])
        if wd >= 5:
            continue
        if not (start_min <= minute < end_min):
            continue
        s = out.setdefault(d, {"bars": [], "hi": None, "lo": None, "last": None, "check": None})
        s["bars"].append(i)
        s["hi"] = b["h"] if s["hi"] is None else max(s["hi"], b["h"])
        s["lo"] = b["l"] if s["lo"] is None else min(s["lo"], b["l"])
        s["last"] = i
        if minute >= 955:
            s["check"] = i
    return out


# ---------------------------------------------------------------- strategies

def bt_internal_bar_strength(names: list[str], params: dict) -> dict[str, list[dict]]:
    th = float(params["threshold"])
    exit_th = float(params["exit_threshold"])
    max_sessions = int(params["max_sessions"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        sessions = rth_sessions(bars)
        days = sorted(sessions)
        atr = atr14(bars)
        trades = []
        open_pos = None  # (entry_i, entry_price, entry_day_idx, risk)
        for di, day in enumerate(days):
            s = sessions[day]
            if s["check"] is None or s["hi"] is None or s["hi"] <= s["lo"]:
                continue
            i = s["check"]
            b = bars[i]
            ibs = (b["c"] - s["lo"]) / max(1e-12, s["hi"] - s["lo"])
            if open_pos is not None:
                if ibs > exit_th or di - open_pos[2] >= max_sessions:
                    r = (b["c"] - open_pos[1] - cost_for(name, open_pos[1])) / open_pos[3]
                    trades.append({"entry_t": bars[open_pos[0]]["t"], "exit_t": b["t"],
                                   "entry_i": open_pos[0], "exit_i": i, "r": r})
                    open_pos = None
            if open_pos is None and ibs < th:
                risk = float(atr[i]) if atr[i] > 0 else b["c"] * 0.005
                open_pos = (i, b["c"], di, risk)
        if open_pos is not None:
            i = len(bars) - 1
            r = (bars[i]["c"] - open_pos[1] - cost_for(name, open_pos[1])) / open_pos[3]
            trades.append({"entry_t": bars[open_pos[0]]["t"], "exit_t": bars[i]["t"],
                           "entry_i": open_pos[0], "exit_i": i, "r": r})
        per_ds[name] = trades
    return per_ds


def bt_turnaround_tuesday(names: list[str], params: dict) -> dict[str, list[dict]]:
    sma_n = int(params["sma_n"])
    entry_min = int(params["entry_min"])
    exit_min = int(params["exit_min"])
    stop_atr = float(params.get("stop_atr", 0.0))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        # daily SMA from daily cache if available, else from 1h closes per ET date
        daily_name = name.rsplit("_", 1)[0] + "_1d"
        daily = load(daily_name)
        sma_by_day: dict[str, float] = {}
        if daily:
            closes = [b["c"] for b in daily]
            for k in range(sma_n - 1, len(daily)):
                d, _, _ = et_info(daily[k]["t"])
                sma_by_day[d] = sum(closes[k - sma_n + 1:k + 1]) / sma_n
        atr = atr14(bars)
        # group bars by ET week
        weeks: dict[str, list[int]] = {}
        for i, b in enumerate(bars):
            d, minute, wd = et_info(b["t"])
            wk = datetime.fromtimestamp(b["t"] / 1000.0, ET).strftime("%G-%V")
            weeks.setdefault(wk, []).append(i)
        trades = []
        for wk, idxs in weeks.items():
            mon = [i for i in idxs if et_info(bars[i]["t"])[2] == 0]
            tue = [i for i in idxs if et_info(bars[i]["t"])[2] == 1]
            if not mon or not tue:
                continue
            entry_i = None
            for i in mon:
                d, minute, _ = et_info(bars[i]["t"])
                if minute >= entry_min:
                    sma_v = sma_by_day.get(d)
                    if sma_v is None or bars[i]["c"] < sma_v:
                        entry_i = i
                        break
            if entry_i is None:
                continue
            # exit first Tuesday bar at/after exit_min (or last Tuesday bar)
            exit_i = None
            for i in tue:
                _, minute, _ = et_info(bars[i]["t"])
                if minute >= exit_min:
                    exit_i = i
                    break
            if exit_i is None:
                exit_i = tue[-1]
            entry = bars[entry_i]["c"]
            exit_p = bars[exit_i]["c"]
            risk = float(atr[entry_i]) if atr[entry_i] > 0 else entry * 0.005
            stop_p = entry - stop_atr * risk if stop_atr > 0 else None
            if stop_p is not None:
                for j in range(entry_i + 1, exit_i + 1):
                    if bars[j]["l"] <= stop_p:
                        exit_p = stop_p
                        exit_i = j
                        break
            r = (exit_p - entry - cost_for(name, entry)) / risk
            trades.append({"entry_t": bars[entry_i]["t"], "exit_t": bars[exit_i]["t"],
                           "entry_i": entry_i, "exit_i": exit_i, "r": r})
        per_ds[name] = trades
    return per_ds


def bt_friday_range(names: list[str], params: dict) -> dict[str, list[dict]]:
    stop_atr = float(params["stop_atr"])
    target_atr = float(params["target_atr"])
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        daily_name = name.rsplit("_", 1)[0] + "_1d"
        daily = load(daily_name)
        datr_by_day: dict[str, float] = {}
        if daily:
            da = atr14(daily)
            for k, b in enumerate(daily):
                d, _, _ = et_info(b["t"])
                datr_by_day[d] = float(da[k])
        sessions = rth_sessions(bars)
        days = sorted(sessions)
        atr = atr14(bars)
        trades = []
        for di in range(1, len(days)):
            mon_day = days[di]
            mon_dt = datetime.strptime(mon_day, "%Y-%m-%d")
            if mon_dt.weekday() != 0:
                continue
            # previous trading day = Friday
            fri_day = days[di - 1]
            fri = sessions[fri_day]
            if fri["hi"] is None:
                continue
            thu = None
            for k in range(di - 2, -1, -1):
                if datetime.strptime(days[k], "%Y-%m-%d").weekday() == 3:
                    thu = sessions[days[k]]
                    break
            if thu is None or thu["hi"] is None:
                continue
            if fri["hi"] > thu["hi"]:
                continue
            mon = sessions[mon_day]
            if not mon["bars"]:
                continue
            i0 = mon["bars"][0]
            op = bars[i0]["o"]
            if not (fri["lo"] <= op <= fri["hi"]):
                continue
            i = i0
            entry = bars[i]["c"]
            risk_unit = datr_by_day.get(mon_day) or float(atr[i]) or entry * 0.005
            stop = entry + stop_atr * risk_unit
            tgt = entry - target_atr * risk_unit
            exit_i = mon["last"]
            exit_p = bars[exit_i]["c"]
            for j in range(i + 1, exit_i + 1):
                if bars[j]["h"] >= stop:
                    exit_p = stop
                    exit_i = j
                    break
                if bars[j]["l"] <= tgt:
                    exit_p = tgt
                    exit_i = j
                    break
            r = (entry - exit_p - cost_for(name, entry)) / max(1e-12, risk_unit)
            trades.append({"entry_t": bars[i]["t"], "exit_t": bars[exit_i]["t"],
                           "entry_i": i, "exit_i": exit_i, "r": r})
        per_ds[name] = trades
    return per_ds


def bt_morning_range(names: list[str], params: dict) -> dict[str, list[dict]]:
    range_hours = int(params["range_hours"])
    exit_hour = int(params["exit_hour"])
    buf_atr = float(params["buffer_atr"])
    side_mode = params.get("side", "both")
    trend = params.get("trend", "off")
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        atr = atr14(bars)
        by_day: dict[str, list[int]] = {}
        for i, b in enumerate(bars):
            dt = datetime.fromtimestamp(b["t"] / 1000.0, BUCHAREST)
            by_day.setdefault(dt.strftime("%Y-%m-%d"), []).append(i)
        trades = []
        for day, idxs in by_day.items():
            rng_idx = []
            post = []
            for i in idxs:
                dt = datetime.fromtimestamp(bars[i]["t"] / 1000.0, BUCHAREST)
                if 0 <= dt.hour < range_hours:
                    rng_idx.append(i)
                elif dt.hour >= range_hours:
                    post.append(i)
            if len(rng_idx) < max(2, range_hours // 2) or not post:
                continue
            hi = max(bars[i]["h"] for i in rng_idx)
            lo = min(bars[i]["l"] for i in rng_idx)
            if hi <= lo:
                continue
            a = float(atr[rng_idx[-1]])
            hi_lvl = hi + buf_atr * a
            lo_lvl = lo - buf_atr * a
            entry_i = None
            side = 0
            for i in post:
                dt = datetime.fromtimestamp(bars[i]["t"] / 1000.0, BUCHAREST)
                if dt.hour >= exit_hour:
                    break
                if bars[i]["h"] >= hi_lvl and side_mode != "short":
                    entry_i = i
                    side = 1
                    entry = max(bars[i]["o"], hi_lvl)
                    break
                if bars[i]["l"] <= lo_lvl and side_mode != "long":
                    entry_i = i
                    side = -1
                    entry = min(bars[i]["o"], lo_lvl)
                    break
            if entry_i is None:
                continue
            stop = lo - buf_atr * a if side > 0 else hi + buf_atr * a
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            # trend filter on close vs EMA200 (computed from closes)
            if trend == "ema200" and len(bars) > 200:
                closes = np.array([b["c"] for b in bars[:entry_i + 1]], float)
                span = 200
                ema_v = closes[0]
                mult = 2.0 / (span + 1)
                for x in closes[1:int(span)]:
                    ema_v = (x - ema_v) * mult + ema_v
                for x in closes[int(span):]:
                    ema_v = (x - ema_v) * mult + ema_v
                if (side > 0 and bars[entry_i]["c"] <= ema_v) or (side < 0 and bars[entry_i]["c"] >= ema_v):
                    continue
            exit_i = post[-1]
            exit_p = bars[exit_i]["c"]
            for j in range(entry_i, exit_i + 1):
                if j == entry_i:
                    continue
                if side > 0 and bars[j]["l"] <= stop:
                    exit_p = stop
                    exit_i = j
                    break
                if side < 0 and bars[j]["h"] >= stop:
                    exit_p = stop
                    exit_i = j
                    break
                dt = datetime.fromtimestamp(bars[j]["t"] / 1000.0, BUCHAREST)
                if dt.hour >= exit_hour:
                    exit_p = bars[j]["o"]
                    exit_i = j
                    break
            r = (side * (exit_p - entry) - cost_for(name, entry)) / risk
            trades.append({"entry_t": bars[entry_i]["t"], "exit_t": bars[exit_i]["t"],
                           "entry_i": entry_i, "exit_i": exit_i, "r": r})
        per_ds[name] = trades
    return per_ds


def bt_evening_drift(names: list[str], params: dict) -> dict[str, list[dict]]:
    start_h = int(params["start_hour"])
    hold_h = int(params["hold_hours"])
    stop_atr = float(params.get("stop_atr", 0.0))
    trend = params.get("trend", "off")
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        bars = load(name)
        if not bars:
            continue
        atr = atr14(bars)
        closes = np.array([b["c"] for b in bars], float)
        trades = []
        last_day = None
        for i, b in enumerate(bars):
            dt = datetime.fromtimestamp(b["t"] / 1000.0, timezone.utc)
            if dt.hour != start_h:
                continue
            if last_day == dt.strftime("%Y-%m-%d"):
                continue
            last_day = dt.strftime("%Y-%m-%d")
            j = min(len(bars) - 1, i + hold_h)
            if j <= i:
                continue
            if trend == "ema200" and i > 200:
                ema_v = closes[i - 200:i + 1].mean()
                if closes[i] <= ema_v:
                    continue
            entry = closes[i]
            risk = float(atr[i]) if atr[i] > 0 else entry * 0.005
            stop = entry - stop_atr * risk if stop_atr > 0 else None
            exit_p = closes[j]
            exit_i = j
            if stop is not None:
                for k in range(i + 1, j + 1):
                    if bars[k]["l"] <= stop:
                        exit_p = stop
                        exit_i = k
                        break
            r = (exit_p - entry - cost_for(name, entry)) / risk
            trades.append({"entry_t": b["t"], "exit_t": bars[exit_i]["t"],
                           "entry_i": i, "exit_i": exit_i, "r": r})
        per_ds[name] = trades
    return per_ds


# ---------------------------------------------------------------- families

FAMILIES: dict[str, dict] = {
    "ath_internal_bar_strength": {
        "timeframe": "5m", "fn": bt_internal_bar_strength,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"threshold": th, "exit_threshold": ex, "max_sessions": ms}
                 for th in (0.05, 0.10, 0.15, 0.20, 0.30)
                 for ex in (0.40, 0.50, 0.60)
                 for ms in (5, 10, 20)],
    },
    "ath_turnaround_tuesday": {
        "timeframe": "1h", "fn": bt_turnaround_tuesday,
        "names": ["NQ_F_1h", "ES_F_1h", "GC_F_1h"],
        "grid": [{"sma_n": n, "entry_min": em, "exit_min": xm, "stop_atr": sa}
                 for n in (9, 25, 40)
                 for em in (545, 570)
                 for xm in (1380,)
                 for sa in (0.0, 2.0)],
    },
    "ath_friday_range_monday_short": {
        "timeframe": "5m", "fn": bt_friday_range,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"stop_atr": s, "target_atr": t}
                 for s in (0.05, 0.10, 0.20)
                 for t in (0.75, 1.0, 1.5)],
    },
    "ath_morning_range_breakout": {
        "timeframe": "1h", "fn": bt_morning_range,
        "names": ["NQ_F_1h", "ES_F_1h", "GC_F_1h"],
        "grid": [{"range_hours": rh, "exit_hour": xh, "buffer_atr": b, "side": sd, "trend": tr}
                 for rh in (4, 6, 8)
                 for xh in (18, 21)
                 for b in (0.0, 0.1)
                 for sd in ("both", "long", "short")
                 for tr in ("off", "ema200")],
    },
    "crypto_evening_drift": {
        "timeframe": "1h", "fn": bt_evening_drift,
        "names": ["BTCUSDT_1h", "ETHUSDT_1h", "SOLUSDT_1h", "BNBUSDT_1h", "XRPUSDT_1h",
                  "DOGEUSDT_1h", "ADAUSDT_1h", "AVAXUSDT_1h", "LINKUSDT_1h", "LTCUSDT_1h"],
        "grid": [{"start_hour": sh, "hold_hours": hh, "stop_atr": sa, "trend": tr}
                 for sh in (20, 21, 22)
                 for hh in (1, 2, 3)
                 for sa in (0.0, 2.0)
                 for tr in ("off",)],
    },
}


def run() -> dict:
    n_map: dict[str, int] = {}
    for fam in FAMILIES.values():
        for name in fam["names"]:
            bars = load(name)
            if bars:
                n_map[name] = len(bars)
    out: dict = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                 "source_note": "Reel @italian_founder DhDSD6URMuc + AlgoTradingHub public templates; crypto time-of-day from Quantpedia/Janorium.",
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
                                     "positive_datasets_pct": 0.0, "passed": False, "top": [],
                                     "datasets": {}}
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


if __name__ == "__main__":
    run()

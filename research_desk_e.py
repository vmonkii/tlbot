#!/usr/bin/env python3
"""Desk sweep E: public models from Doyle Exchange, PB Trading and Powell Trades.

All rules below are the public, testable parts of each trader's model, written
as bar-close approximations on cached bars. Discretionary parts (SMT, footprint,
news filters, exact "draw on liquidity" selection) are not modelled and must be
listed as warnings on the desk cards.

Families:
  doyle_supply_demand    - Doyle Exchange supply/demand: 200 EMA filter, zone =
                           last opposing candle before a 3-bar impulse, wick into
                           zone without a close inside, entry on close away from
                           the tapping candle, stop at local low/high, RR target.
  doyle_mmxm             - Doyle/ICT MMXM approximation: 200 EMA bias, 5m retest
                           of a recent FVG/order block, stop at local swing, 2R/3R.
  pb_patty_swing         - PB Trading 9:30 Patty Swing: premarket 9:00-9:30 ET
                           accumulation range, 9:30 sweep, close back inside, entry
                           opposite the sweep, stop at sweep extreme.
  blake_mechanical_model - PB Blake mechanical model approximation: EMA200 bias,
                           sweep of recent high/low then body close back inside
                           (IFVG proxy), stop at sweep extreme, 1R/1.5R/2R.
  powell_10am_po3        - Powell Trades 10:00 AM model: mark 10:00 ET open, sweep
                           then close back through it, stop at manipulation wick,
                           2R/3R/5R, exit by 15:55 ET.
  powell_rejection_block - Powell Trades rejection block: wick sweeps prior swing
                           or 10:00 ET open and closes back inside, stop beyond the
                           wick, 2R/3R/5R.

Only entries, stops, targets and setup rules are modelled. Position size and risk
amount are set by the bot's /risk setting; R-multiple results are normalised by
the stop distance. Intraday 5m cached bars cover roughly 46 days; this is noted
in the output's source_note so cards can carry the short-window warning.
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
OUT = ROOT / "data" / "desk_research_e.json"
ET = ZoneInfo("America/New_York")

COST_ABS = {"NQ": 0.48, "ES": 0.34, "GC": 0.15, "CL": 0.02}
COST_FRAC = {"crypto": 0.0012, "fx": 0.00012, "futures": 0.0001}

_BARS: dict[str, list[dict]] = {}
_PREP: dict[str, dict | None] = {}


def load(name: str) -> list[dict] | None:
    if name in _BARS:
        return _BARS[name]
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
    _BARS[name] = best  # type: ignore[assignment]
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


def ema(closes: np.ndarray, span: int) -> np.ndarray:
    n = len(closes)
    out = np.empty(n)
    if n == 0:
        return out
    mult = 2.0 / (span + 1.0)
    v = float(closes[0])
    out[0] = v
    for i in range(1, n):
        v = (float(closes[i]) - v) * mult + v
        out[i] = v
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
    tr_all = []
    te_all = []
    for name, ts in per_ds.items():
        cut = int(n_map.get(name, 0) * 0.7)
        tr_all.extend(t for t in ts if t["entry_i"] < cut)
        te_all.extend(t for t in ts if t["entry_i"] >= cut)
    m["train"] = metrics(tr_all)
    m["test"] = metrics(te_all)
    return m


def prep(name: str) -> dict | None:
    if name in _PREP:
        return _PREP[name]
    raw = load(name)
    if not raw:
        _PREP[name] = None
        return None
    bars = raw
    n = len(bars)
    closes = np.array([b["c"] for b in bars], float)
    d = {
        "bars": bars,
        "n": n,
        "atr": atr14(bars),
        "ema200": ema(closes, 200),
        "ema50": ema(closes, 50),
        "minute": np.empty(n, dtype=int),
        "wd": np.empty(n, dtype=int),
        "day": [""] * n,
        "by_day": {},
        "rth_last": {},
    }
    for i, b in enumerate(bars):
        dt = datetime.fromtimestamp(b["t"] / 1000.0, ET)
        minute = dt.hour * 60 + dt.minute
        day = dt.strftime("%Y-%m-%d")
        d["minute"][i] = minute
        d["wd"][i] = dt.weekday()
        d["day"][i] = day
        d["by_day"].setdefault(day, []).append(i)
        if 570 <= minute < 960:
            d["rth_last"][day] = i
        else:
            d["rth_last"].setdefault(day, i)
    _PREP[name] = d
    return d


def _add(trades: list[dict], bars: list[dict], entry_i: int, exit_i: int, side: int,
         entry: float, exit_p: float, risk: float, name: str) -> None:
    if risk <= 0 or exit_i < entry_i:
        return
    r = (side * (exit_p - entry) - cost_for(name, entry)) / risk
    trades.append({"entry_t": bars[entry_i]["t"], "exit_t": bars[exit_i]["t"],
                   "entry_i": entry_i, "exit_i": exit_i, "r": r})


def _exit(bars: list[dict], entry_i: int, side: int, entry: float, stop: float,
          target: float, max_i: int, be_at_r: float = 0.0) -> tuple[int, float]:
    risk = abs(entry - stop)
    if risk <= 0:
        return entry_i, entry
    moved = False
    end = min(max_i, len(bars) - 1)
    for j in range(entry_i + 1, end + 1):
        hi = float(bars[j]["h"])
        lo = float(bars[j]["l"])
        if side > 0:
            if lo <= stop:
                return j, stop
            if hi >= target:
                return j, target
            if be_at_r and not moved and hi >= entry + be_at_r * risk:
                stop = entry
                moved = True
        else:
            if hi >= stop:
                return j, stop
            if lo <= target:
                return j, target
            if be_at_r and not moved and lo <= entry - be_at_r * risk:
                stop = entry
                moved = True
    return end, float(bars[end]["c"])


def _rth_end(d: dict, day: str) -> int | None:
    idxs = d["by_day"].get(day) or []
    if not idxs:
        return None
    # last bar of the regular session; fall back to the last bar of the day.
    rth = [i for i in idxs if 570 <= d["minute"][i] < 960]
    return rth[-1] if rth else idxs[-1]


# ---------------------------------------------------------------- strategies


def bt_doyle_supply_demand(names: list[str], params: dict) -> dict[str, list[dict]]:
    impulse = float(params["impulse_atr"])
    rr = float(params["rr"])
    be = float(params.get("be_at_r", 0.0))
    one_day = bool(params.get("one_per_day", True))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        atr = d["atr"]
        ema200 = d["ema200"]
        trades: list[dict] = []
        used: set[str] = set()
        for i in range(210, n - 5):
            c_i = float(bars[i]["c"])
            o_i = float(bars[i]["o"])
            # supply zone: green candle before a 3-bar down impulse
            if c_i > o_i and float(bars[i + 3]["c"]) < c_i - impulse * float(atr[i]):
                zlo = float(bars[i]["l"])
                zhi = float(bars[i]["h"])
                for k in range(i + 4, min(n - 1, i + 40)):
                    day = d["day"][k]
                    if one_day and day in used:
                        break
                    h_k = float(bars[k]["h"])
                    c_k = float(bars[k]["c"])
                    if h_k >= zlo and c_k < zlo and c_k < float(ema200[k]):
                        entry = c_k
                        stop = max(float(bars[j]["h"]) for j in range(max(0, k - 5), k + 1))
                        if stop <= entry:
                            stop = zhi if zhi > entry else entry + float(atr[k])
                        risk = stop - entry
                        if risk <= 0:
                            continue
                        end = _rth_end(d, day) or min(n - 1, k + 100)
                        xi, xp = _exit(bars, k, -1, entry, stop, entry - rr * risk, end, be)
                        _add(trades, bars, k, xi, -1, entry, xp, risk, name)
                        used.add(day)
                        break
                    if c_k > zhi:
                        break
            # demand zone: red candle before a 3-bar up impulse
            if c_i < o_i and float(bars[i + 3]["c"]) > c_i + impulse * float(atr[i]):
                zlo = float(bars[i]["l"])
                zhi = float(bars[i]["h"])
                for k in range(i + 4, min(n - 1, i + 40)):
                    day = d["day"][k]
                    if one_day and day in used:
                        break
                    l_k = float(bars[k]["l"])
                    c_k = float(bars[k]["c"])
                    if l_k <= zhi and c_k > zhi and c_k > float(ema200[k]):
                        entry = c_k
                        stop = min(float(bars[j]["l"]) for j in range(max(0, k - 5), k + 1))
                        if stop >= entry:
                            stop = zlo if zlo < entry else entry - float(atr[k])
                        risk = entry - stop
                        if risk <= 0:
                            continue
                        end = _rth_end(d, day) or min(n - 1, k + 100)
                        xi, xp = _exit(bars, k, 1, entry, stop, entry + rr * risk, end, be)
                        _add(trades, bars, k, xi, 1, entry, xp, risk, name)
                        used.add(day)
                        break
                    if c_k < zlo:
                        break
        per_ds[name] = trades
    return per_ds


def bt_doyle_mmxm(names: list[str], params: dict) -> dict[str, list[dict]]:
    lookback = int(params["lookback"])
    rr = float(params["rr"])
    max_per_day = int(params.get("max_per_day", 1))
    start_min = int(params.get("start_min", 570))
    end_min = int(params.get("end_min", 900))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        ema200 = d["ema200"]
        trades: list[dict] = []
        counts: dict[str, int] = {}
        fvgs: list[tuple[int, int, float, float]] = []  # (bar, side, zone_bottom, zone_top)
        for k in range(2, n - 1):
            # detect 3-bar FVG
            if float(bars[k]["l"]) > float(bars[k - 2]["h"]):
                fvgs.append((k, 1, float(bars[k - 2]["h"]), float(bars[k]["l"])))
            if float(bars[k]["h"]) < float(bars[k - 2]["l"]):
                fvgs.append((k, -1, float(bars[k]["h"]), float(bars[k - 2]["l"])))
            fvgs = [x for x in fvgs if k - x[0] <= lookback]
            minute = int(d["minute"][k])
            if not (start_min <= minute <= end_min):
                continue
            day = d["day"][k]
            if counts.get(day, 0) >= max_per_day:
                continue
            c_k = float(bars[k]["c"])
            l_k = float(bars[k]["l"])
            h_k = float(bars[k]["h"])
            for (j, side, zlo, zhi) in reversed(fvgs):
                if side == 1:
                    # retest the bullish gap and close back above its top
                    if l_k <= zhi and c_k > zhi and c_k > float(ema200[k]):
                        entry = c_k
                        stop = min(float(bars[t]["l"]) for t in range(max(0, k - 5), k + 1))
                        if stop >= entry:
                            stop = zlo if zlo < entry else entry - float(d["atr"][k])
                        risk = entry - stop
                        if risk <= 0:
                            continue
                        end = _rth_end(d, day) or min(n - 1, k + 100)
                        xi, xp = _exit(bars, k, 1, entry, stop, entry + rr * risk, end)
                        _add(trades, bars, k, xi, 1, entry, xp, risk, name)
                        counts[day] = counts.get(day, 0) + 1
                        fvgs = []
                        break
                else:
                    # retest the bearish gap and close back below its bottom
                    if h_k >= zlo and c_k < zlo and c_k < float(ema200[k]):
                        entry = c_k
                        stop = max(float(bars[t]["h"]) for t in range(max(0, k - 5), k + 1))
                        if stop <= entry:
                            stop = zhi if zhi > entry else entry + float(d["atr"][k])
                        risk = stop - entry
                        if risk <= 0:
                            continue
                        end = _rth_end(d, day) or min(n - 1, k + 100)
                        xi, xp = _exit(bars, k, -1, entry, stop, entry - rr * risk, end)
                        _add(trades, bars, k, xi, -1, entry, xp, risk, name)
                        counts[day] = counts.get(day, 0) + 1
                        fvgs = []
                        break
        per_ds[name] = trades
    return per_ds


def bt_pb_patty_swing(names: list[str], params: dict) -> dict[str, list[dict]]:
    rr = float(params["rr"])
    target_mode = str(params.get("target_mode", "rr"))
    end_min = int(params.get("end_min", 630))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        trades: list[dict] = []
        for day in sorted(d["by_day"]):
            idxs = d["by_day"][day]
            pre = [i for i in idxs if 540 <= int(d["minute"][i]) < 570]
            if len(pre) < 2:
                continue
            pre_hi = max(float(bars[i]["h"]) for i in pre)
            pre_lo = min(float(bars[i]["l"]) for i in pre)
            if pre_hi <= pre_lo:
                continue
            post = [i for i in idxs if 570 <= int(d["minute"][i]) <= end_min]
            if not post:
                continue
            sweep_hi = pre_hi
            sweep_lo = pre_lo
            broke_up = False
            broke_dn = False
            for i in post:
                h_i = float(bars[i]["h"])
                l_i = float(bars[i]["l"])
                c_i = float(bars[i]["c"])
                if h_i > sweep_hi:
                    sweep_hi = h_i
                    broke_up = True
                if l_i < sweep_lo:
                    sweep_lo = l_i
                    broke_dn = True
                side = 0
                entry = stop = target = 0.0
                if broke_dn and c_i > pre_lo and l_i < pre_lo:
                    side = 1
                    entry = c_i
                    stop = sweep_lo
                    risk = entry - stop
                    if risk > 0:
                        target = pre_hi if target_mode == "range" else entry + rr * risk
                elif broke_up and c_i < pre_hi and h_i > pre_hi:
                    side = -1
                    entry = c_i
                    stop = sweep_hi
                    risk = stop - entry
                    if risk > 0:
                        target = pre_lo if target_mode == "range" else entry - rr * risk
                else:
                    continue
                if risk <= 0:
                    continue
                end = _rth_end(d, day) or idxs[-1]
                xi, xp = _exit(bars, i, side, entry, stop, target, end)
                _add(trades, bars, i, xi, side, entry, xp, risk, name)
                break
        per_ds[name] = trades
    return per_ds


def bt_blake_mechanical_model(names: list[str], params: dict) -> dict[str, list[dict]]:
    lookback = int(params["lookback"])
    rr = float(params["rr"])
    max_per_day = int(params.get("max_per_day", 1))
    bias = str(params.get("bias", "ema200"))
    end_min = int(params.get("end_min", 660))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        ema200 = d["ema200"]
        trades: list[dict] = []
        counts: dict[str, int] = {}
        for k in range(max(lookback + 1, 200), n - 1):
            minute = int(d["minute"][k])
            if not (570 <= minute <= end_min):
                continue
            day = d["day"][k]
            if counts.get(day, 0) >= max_per_day:
                continue
            c_k = float(bars[k]["c"])
            h_k = float(bars[k]["h"])
            l_k = float(bars[k]["l"])
            prev_hi = max(float(bars[j]["h"]) for j in range(k - lookback, k))
            prev_lo = min(float(bars[j]["l"]) for j in range(k - lookback, k))
            side = 0
            entry = stop = 0.0
            if l_k < prev_lo and c_k > prev_lo:
                if bias == "off" or c_k > float(ema200[k]):
                    side = 1
                    entry = c_k
                    stop = l_k
            if side == 0 and h_k > prev_hi and c_k < prev_hi:
                if bias == "off" or c_k < float(ema200[k]):
                    side = -1
                    entry = c_k
                    stop = h_k
            if side == 0:
                continue
            risk = (entry - stop) if side > 0 else (stop - entry)
            if risk <= 0:
                continue
            target = entry + side * rr * risk
            end = _rth_end(d, day) or min(n - 1, k + 80)
            xi, xp = _exit(bars, k, side, entry, stop, target, end)
            _add(trades, bars, k, xi, side, entry, xp, risk, name)
            counts[day] = counts.get(day, 0) + 1
        per_ds[name] = trades
    return per_ds


def bt_powell_10am_po3(names: list[str], params: dict) -> dict[str, list[dict]]:
    rr = float(params["rr"])
    skip_monday = bool(params.get("skip_monday", False))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        trades: list[dict] = []
        for day in sorted(d["by_day"]):
            idxs = d["by_day"][day]
            if skip_monday and d["wd"][idxs[0]] == 0:
                continue
            open_idx = None
            for i in idxs:
                minute = int(d["minute"][i])
                if 600 <= minute < 605:
                    open_idx = i
                    break
            if open_idx is None:
                continue
            open10 = float(bars[open_idx]["o"])
            rth_end = _rth_end(d, day) or idxs[-1]
            max_hi = float(bars[open_idx]["h"])
            min_lo = float(bars[open_idx]["l"])
            entered = False
            for i in idxs:
                if i <= open_idx or i > rth_end:
                    continue
                minute = int(d["minute"][i])
                if minute >= 960:
                    break
                h_i = float(bars[i]["h"])
                l_i = float(bars[i]["l"])
                c_i = float(bars[i]["c"])
                max_hi = max(max_hi, h_i)
                min_lo = min(min_lo, l_i)
                side = 0
                entry = stop = 0.0
                if min_lo < open10 and c_i > open10:
                    side = 1
                    entry = c_i
                    stop = min_lo
                elif max_hi > open10 and c_i < open10:
                    side = -1
                    entry = c_i
                    stop = max_hi
                if side == 0:
                    continue
                risk = (entry - stop) if side > 0 else (stop - entry)
                if risk <= 0:
                    continue
                target = entry + side * rr * risk
                xi, xp = _exit(bars, i, side, entry, stop, target, rth_end)
                _add(trades, bars, i, xi, side, entry, xp, risk, name)
                entered = True
                break
            if entered:
                continue
        per_ds[name] = trades
    return per_ds


def bt_powell_rejection_block(names: list[str], params: dict) -> dict[str, list[dict]]:
    lookback = int(params["lookback"])
    rr = float(params["rr"])
    level_mode = str(params.get("level_mode", "swing"))
    end_min = int(params.get("end_min", 720))
    per_ds: dict[str, list[dict]] = {}
    for name in names:
        d = prep(name)
        if not d:
            continue
        bars = d["bars"]
        n = d["n"]
        trades: list[dict] = []
        for day in sorted(d["by_day"]):
            idxs = d["by_day"][day]
            rth_end = _rth_end(d, day) or idxs[-1]
            open10 = None
            for i in idxs:
                minute = int(d["minute"][i])
                if 600 <= minute < 605:
                    open10 = float(bars[i]["o"])
                    break
            for i in idxs:
                minute = int(d["minute"][i])
                if not (570 <= minute <= end_min) or i > rth_end:
                    continue
                if i <= lookback:
                    continue
                c_i = float(bars[i]["c"])
                h_i = float(bars[i]["h"])
                l_i = float(bars[i]["l"])
                side = 0
                entry = stop = 0.0
                if level_mode == "10am":
                    if open10 is None:
                        continue
                    if h_i > open10 and c_i < open10:
                        side = -1
                        entry = c_i
                        stop = h_i
                    elif l_i < open10 and c_i > open10:
                        side = 1
                        entry = c_i
                        stop = l_i
                else:
                    prev_hi = max(float(bars[j]["h"]) for j in range(i - lookback, i))
                    prev_lo = min(float(bars[j]["l"]) for j in range(i - lookback, i))
                    if h_i > prev_hi and c_i < prev_hi:
                        side = -1
                        entry = c_i
                        stop = h_i
                    elif l_i < prev_lo and c_i > prev_lo:
                        side = 1
                        entry = c_i
                        stop = l_i
                if side == 0:
                    continue
                risk = (entry - stop) if side > 0 else (stop - entry)
                if risk <= 0:
                    continue
                target = entry + side * rr * risk
                xi, xp = _exit(bars, i, side, entry, stop, target, rth_end)
                _add(trades, bars, i, xi, side, entry, xp, risk, name)
                break
        per_ds[name] = trades
    return per_ds


# ---------------------------------------------------------------- families

FAMILIES: dict[str, dict] = {
    "doyle_supply_demand": {
        "timeframe": "5m", "fn": bt_doyle_supply_demand,
        "names": ["NQ_F_5m", "ES_F_5m", "GC_F_5m", "CL_F_5m", "EURUSD_X_5m", "GBPUSD_X_5m"],
        "grid": [{"impulse_atr": ia, "rr": rr, "be_at_r": be}
                 for ia in (1.0, 1.5, 2.0)
                 for rr in (2.0, 3.0)
                 for be in (0.0, 1.0)],
    },
    "doyle_mmxm": {
        "timeframe": "5m", "fn": bt_doyle_mmxm,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"lookback": lb, "rr": rr, "max_per_day": mp}
                 for lb in (20, 40)
                 for rr in (2.0, 3.0)
                 for mp in (1, 2)],
    },
    "pb_patty_swing": {
        "timeframe": "5m", "fn": bt_pb_patty_swing,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"rr": rr, "target_mode": tm, "end_min": em}
                 for rr in (1.5, 2.0, 3.0)
                 for tm in ("rr", "range")
                 for em in (600, 630)],
    },
    "blake_mechanical_model": {
        "timeframe": "5m", "fn": bt_blake_mechanical_model,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"lookback": lb, "rr": rr, "max_per_day": mp, "bias": b}
                 for lb in (20, 40)
                 for rr in (1.0, 1.5, 2.0)
                 for mp in (1, 2)
                 for b in ("ema200", "off")],
    },
    "powell_10am_po3": {
        "timeframe": "5m", "fn": bt_powell_10am_po3,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"rr": rr, "skip_monday": sm}
                 for rr in (2.0, 3.0, 5.0)
                 for sm in (True, False)],
    },
    "powell_rejection_block": {
        "timeframe": "5m", "fn": bt_powell_rejection_block,
        "names": ["NQ_F_5m", "ES_F_5m"],
        "grid": [{"lookback": lb, "rr": rr, "level_mode": lm, "end_min": em}
                 for lb in (10, 20)
                 for rr in (2.0, 3.0, 5.0)
                 for lm in ("swing", "10am")
                 for em in (720, 900)],
    },
}


def run() -> dict:
    n_map: dict[str, int] = {}
    for fam in FAMILIES.values():
        for name in fam["names"]:
            d = prep(name)
            if d:
                n_map[name] = d["n"]
    out: dict = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source_note": (
            "Public models from Doyle Exchange (Supply & Demand and ICT MMXM PDFs), "
            "PB Trading (9:30 Patty Swing) and Powell Trades (10AM PO3 and rejection block). "
            "Bar-close approximations on cached 5m bars; intraday 5m data covers roughly 46 days. "
            "Rules only: entry, stop, target and setup; risk amount is set by the bot."
        ),
        "datasets": sorted(n_map),
        "families": {},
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
                                     "positive_datasets_pct": 0.0, "passed": False, "top": [],
                                     "datasets": {}}
            print(f"{mode:28s} passed=False (no trades)")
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

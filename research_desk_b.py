#!/usr/bin/env python3
"""Desk sweep B: 7 public strategy families, >=200k variant-dataset backtests."""
from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import research as R  # noqa: E402

CACHE_DIR = Path("/tmp/desk_cache_b")
OUT_PATH = ROOT / "data" / "desk_research_b.json"
CRYPTO = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
          "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
LONG_5M = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
YAHOO = ["NQ_F", "ES_F", "GC_F", "EURUSD_X", "GBPUSD_X", "CL_F"]
TFS = ("5m", "15m", "1h", "1d")


# ---------------------------------------------------------------- data fetch
def _get_klines(symbol: str, interval: str, limit: int = 1000, end_time: int | None = None) -> list:
    params: dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": limit}
    if end_time is not None:
        params["endTime"] = end_time
    last: Exception | None = None
    for attempt in range(4):
        try:
            r = requests.get("https://data-api.binance.vision/api/v3/klines",
                             params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 + attempt)
    raise RuntimeError(f"klines failed {symbol} {interval}: {last}")


def _fetch_one(spec: tuple[str, str, int]) -> tuple[str, int]:
    symbol, interval, want = spec
    path = CACHE_DIR / f"{symbol}_{interval}.json"
    if path.is_file():
        try:
            old = json.loads(path.read_text())
            if isinstance(old, list) and len(old) >= want:
                return f"{symbol}_{interval}", len(old)
        except Exception:  # noqa: BLE001
            pass
    out: list[dict] = []
    end_time: int | None = None
    while len(out) < want:
        rows = _get_klines(symbol, interval, 1000, end_time)
        if not rows:
            break
        chunk = [{"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
                  "l": float(r[3]), "c": float(r[4]), "v": float(r[5])} for r in rows]
        out = chunk + out
        end_time = int(rows[0][0]) - 1
        if len(rows) < 1000:
            break
    seen = {b["t"]: b for b in out}
    bars = [seen[k] for k in sorted(seen)][-want:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bars))
    return f"{symbol}_{interval}", len(bars)


def ensure_data() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    wants: dict[tuple[str, str], int] = {}
    for sym in CRYPTO:
        wants[(sym, "15m")] = 12000
        wants[(sym, "5m")] = 12000
    for sym in LONG_5M:
        wants[(sym, "5m")] = 30000
    specs = [(s, tf, n) for (s, tf), n in wants.items()]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_fetch_one, sp) for sp in specs]
        for fut in as_completed(futs):
            name, count = fut.result()
            print(f"cache {name}: {count} bars", flush=True)
    print(f"data ready: {len(specs)} files in {time.time() - t0:.0f}s", flush=True)


def _ext_dataset(path: Path, symbol: str, tf: str) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, list) or len(raw) < 200:
        return None
    t = np.array([b["t"] for b in raw], dtype=np.int64)
    o = np.array([b["o"] for b in raw], dtype=np.float64)
    h = np.array([b["h"] for b in raw], dtype=np.float64)
    lo = np.array([b["l"] for b in raw], dtype=np.float64)
    c = np.array([b["c"] for b in raw], dtype=np.float64)
    v = np.array([b.get("v", 0.0) or 0.0 for b in raw], dtype=np.float64)
    ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & np.isfinite(c) & (c > 0)
    if ok.sum() < 200:
        return None
    t, o, h, lo, c, v = t[ok], o[ok], h[ok], lo[ok], c[ok], v[ok]
    return {
        "name": f"{symbol}_{tf}", "symbol": symbol, "tf": tf, "asset": "crypto",
        "t": t, "o": o, "h": h, "l": lo, "c": c, "v": v, "n": len(c),
        "cost_frac": R.COST_PCT["crypto"], "cost_abs": 0.0,
        "maker_factor": R.MAKER_FACTOR.get("crypto", 1.0),
        "start": int(t[0]), "end": int(t[-1]),
    }


def load_all() -> list[dict[str, Any]]:
    repo = [d for d in R.load_datasets() if d["tf"] in TFS]
    index = {d["name"]: d for d in repo}
    if CACHE_DIR.is_dir():
        for p in sorted(CACHE_DIR.glob("*.json")):
            try:
                sym, tf = p.stem.rsplit("_", 1)
            except ValueError:
                continue
            if tf not in TFS:
                continue
            ext = _ext_dataset(p, sym, tf)
            if ext is None:
                continue
            old = index.get(ext["name"])
            if old is None or ext["n"] > old["n"]:
                index[ext["name"]] = ext
    return sorted(index.values(), key=lambda d: (d["tf"], d["asset"], d["symbol"]))


def screen_names(tf: str) -> list[str]:
    crypto = [f"{s}_{tf}" for s in CRYPTO]
    extra = ["NQ_F", "ES_F", "GC_F", "EURUSD_X"]
    return crypto + [f"{y}_{tf}" for y in extra]


def full_names(tf: str) -> list[str]:
    return [f"{s}_{tf}" for s in CRYPTO] + [f"{y}_{tf}" for y in YAHOO]


# ---------------------------------------------------------------- caches
def _cget(I: dict[str, Any], key: Any, fn):
    cache = I.setdefault("_cache_b", {})
    if key not in cache:
        cache[key] = fn()
    return cache[key]


def _pmax(I: dict[str, Any], p: int, arr: str = "h") -> np.ndarray:
    def mk() -> np.ndarray:
        src = I["v"] if arr == "v" else I[arr]
        if arr == "l":
            return R._prior_min(src, p)
        return R._prior_max(src, p)
    return _cget(I, ("pmax", arr, p), mk)


def _pmin(I: dict[str, Any], p: int, arr: str = "l") -> np.ndarray:
    def mk() -> np.ndarray:
        src = I["v"] if arr == "v" else I[arr]
        if arr == "v":
            return R._prior_min(src, p)
        return R._prior_min(src, p)
    return _cget(I, ("pmin", arr, p), mk)


def _rmax_h(I: dict[str, Any], w: int) -> np.ndarray:
    return _cget(I, ("rmaxh", w), lambda: pd.Series(I["h"]).rolling(w, min_periods=1).max().to_numpy(dtype=np.float64))


def _rmin_l(I: dict[str, Any], w: int) -> np.ndarray:
    return _cget(I, ("rminl", w), lambda: pd.Series(I["l"]).rolling(w, min_periods=1).min().to_numpy(dtype=np.float64))


def _consec_below(c: np.ndarray, level: np.ndarray) -> np.ndarray:
    below = c < level
    out = np.zeros(len(c), dtype=np.int32)
    run = 0
    for i in range(len(c)):
        run = run + 1 if below[i] else 0
        out[i] = run
    return out


def _consec_above(c: np.ndarray, level: np.ndarray) -> np.ndarray:
    above = c > level
    out = np.zeros(len(c), dtype=np.int32)
    run = 0
    for i in range(len(c)):
        run = run + 1 if above[i] else 0
        out[i] = run
    return out


def _fvg_zones(I: dict[str, Any], life: int) -> dict[str, Any]:
    h, l = I["h"], I["l"]
    n = len(l)
    bull_lo = np.full(n, np.nan)
    bull_hi = np.full(n, np.nan)
    bear_lo = np.full(n, np.nan)
    bear_hi = np.full(n, np.nan)
    if n > 2:
        fb = np.zeros(n, bool)
        fs = np.zeros(n, bool)
        fb[2:] = l[2:] > h[:-2]
        fs[2:] = h[2:] < l[:-2]
        bi = np.flatnonzero(fb)
        si = np.flatnonzero(fs)
        bull_lo[bi] = h[bi - 2]
        bull_hi[bi] = l[bi]
        bear_lo[si] = h[si]
        bear_hi[si] = l[si - 2]

    def ff(a: np.ndarray) -> np.ndarray:
        return pd.Series(a).ffill(limit=life).to_numpy(dtype=np.float64)

    return {"bull": (ff(bull_lo), ff(bull_hi)), "bear": (ff(bear_lo), ff(bear_hi))}


def _supertrend_full(c: np.ndarray, period: int = 10, mult: float = 3.0) -> tuple[np.ndarray, np.ndarray]:
    atr = R._atr(c, c, c, period)
    n = len(c)
    st = np.empty(n, dtype=np.float64)
    direction = np.zeros(n, dtype=np.int8)
    fu = fl = None
    prev_st = None
    for i in range(n):
        a = atr[i]
        if not np.isfinite(a) or a <= 0:
            st[i] = c[i]
            direction[i] = 1 if prev_st is None else direction[i - 1]
            continue
        bu = c[i] + mult * a
        bl = c[i] - mult * a
        if fu is None or bu < fu or c[i - 1] > fu:
            fu = bu
        if fl is None or bl > fl or c[i - 1] < fl:
            fl = bl
        if prev_st is None:
            st[i] = fl
            direction[i] = 1
        elif prev_st == fu:
            if c[i] <= fu:
                st[i] = fu
                direction[i] = -1
            else:
                st[i] = fl
                direction[i] = 1
        else:
            if c[i] >= fl:
                st[i] = fl
                direction[i] = 1
            else:
                st[i] = fu
                direction[i] = -1
        prev_st = st[i]
    return direction, st


def _macd_arrays(c: np.ndarray, fast: int, slow: int, sig: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    line = R._ema(c, fast) - R._ema(c, slow)
    sg = pd.Series(line).ewm(span=sig, adjust=False).mean().to_numpy(dtype=np.float64)
    return line, sg, line - sg


def _asia_range_arrays(daynum: np.ndarray, mod: np.ndarray, h: np.ndarray, l: np.ndarray,
                       asia_start: int, asia_end: int, kz_start: int, kz_end: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    n = len(h)
    hi = np.full(n, np.nan)
    lo = np.full(n, np.nan)
    kz_mask = (mod >= kz_start * 60) & (mod < kz_end * 60)
    for d in np.unique(daynum):
        ev = (daynum == d) & (mod >= asia_start * 60)
        if asia_end > 0:
            ev = ev | ((daynum == d + 1) & (mod < asia_end * 60))
        if not ev.any():
            continue
        r_hi = float(np.nanmax(h[ev]))
        r_lo = float(np.nanmin(l[ev]))
        target = (daynum == d + 1) & kz_mask
        hi[target] = r_hi
        lo[target] = r_lo
    return hi, lo, kz_mask


def prepare_b(D: dict[str, Any]) -> dict[str, Any]:
    I = R.prepare(D)
    t = D["t"]
    n = D["n"]
    idx = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    hour = idx.hour.to_numpy()
    minute = idx.minute.to_numpy()
    mod = (hour * 60 + minute).astype(np.int32)
    dow = idx.day_of_week.to_numpy()
    daynum = idx.tz_localize(None).normalize().to_numpy().astype("datetime64[D]").astype(np.int64)
    I["et_hour"] = hour
    I["et_min"] = minute
    I["et_mod"] = mod
    I["et_dow"] = dow
    I["et_daynum"] = daynum
    I["ny_am"] = (mod >= 570) & (mod < 960) & (dow < 5)
    I["day_ok"] = {
        "all": np.ones(n, bool),
        "skip_mon": dow != 0,
        "skip_fri": dow != 4,
        "skip_wed": dow != 2,
    }
    I["sb_windows"] = {
        ("10:00", "11:00"): (mod >= 600) & (mod < 660) & (dow < 5),
        ("03:00", "04:00"): (mod >= 180) & (mod < 240) & (dow < 5),
        ("14:00", "15:00"): (mod >= 840) & (mod < 900) & (dow < 5),
    }
    I["sb_window_end"] = {("10:00", "11:00"): 660, ("03:00", "04:00"): 240, ("14:00", "15:00"): 900}
    if D["tf"] == "1d":
        dt = pd.to_datetime(t, unit="ms", utc=True)
        y = dt.year.to_numpy()
        mo = dt.month.to_numpy()
        month_id = y * 12 + mo
        s = pd.Series(month_id)
        pos = s.groupby(s).cumcount().to_numpy()
        cnt = s.groupby(s).transform("count").to_numpy()
        I["tom"] = {
            "month_num": mo,
            "from_start": pos + 1,
            "from_end": pos - cnt,
        }
    return I


def simulate_b(D: dict[str, Any], I: dict[str, Any], sig: dict[str, Any], v: dict[str, Any]) -> dict[str, np.ndarray]:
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
    atr_arr = sig.get("trail_atr_arr", I["atr"][14])
    idxs = np.flatnonzero(entry)
    empty = {"entry": np.empty(0, np.int64), "exit": np.empty(0, np.int64),
             "r": np.empty(0), "r_raw": np.empty(0), "cost": np.empty(0),
             "day": np.empty(0, np.int64), "side": np.empty(0, np.int8)}
    if len(idxs) == 0:
        return empty
    warmup = int(sig.get("warmup", 0))
    max_hold = int(v.get("max_hold", 120))
    trail_atr = float(v.get("trail_atr", 0.0))
    trail_after = float(v.get("trail_after_r", 1.0))
    mtd = int(v.get("max_trades_day", 0))
    enter_close = bool(v.get("enter_at_signal_close", False))
    cost_frac = D["cost_frac"]
    cost_abs = D["cost_abs"]
    out_e: list[int] = []
    out_x: list[int] = []
    out_r: list[float] = []
    out_raw: list[float] = []
    out_cost: list[float] = []
    out_day: list[int] = []
    out_side: list[int] = []
    last_exit = -1
    day_count: dict[int, int] = {}
    for i in idxs:
        if i < warmup or i + 1 >= n:
            continue
        if i + 1 <= last_exit:
            continue
        s = int(side[i])
        if s == 0:
            continue
        rk = float(risk[i])
        td = float(tpd[i])
        if not (math.isfinite(rk) and rk > 0):
            continue
        if has_target and not (math.isfinite(td) and td > 0):
            continue
        e = float(c[i]) if enter_close else float(o[i + 1])
        cp = cost_abs if cost_abs > 0 else cost_frac * e
        if has_target and td < 1.5 * cp:
            continue
        dex = int(day[i + 1])
        if mtd and day_count.get(dex, 0) >= mtd:
            continue
        sl = e - s * rk
        tp = e + s * td if has_target else None
        start = i + 1
        end = min(start + max_hold, n - 1)
        exit_j = end
        r_raw: float | None = None
        if trail_atr > 0:
            best = e
            active = trail_after <= 0
            for j in range(start, end + 1):
                if s > 0:
                    if l[j] <= sl:
                        r_raw = (sl - e) / rk
                        exit_j = j
                        break
                    if tp is not None and h[j] >= tp:
                        r_raw = td / rk
                        exit_j = j
                        break
                    if exit_long is not None and exit_long[j]:
                        r_raw = (c[j] - e) / rk
                        exit_j = j
                        break
                    if time_exit is not None and time_exit[j]:
                        r_raw = (c[j] - e) / rk
                        exit_j = j
                        break
                    if h[j] > best:
                        best = float(h[j])
                    if not active and best >= e + trail_after * rk:
                        active = True
                    if active:
                        cand = best - trail_atr * float(atr_arr[i])
                        if cand > sl:
                            sl = cand
                else:
                    if h[j] >= sl:
                        r_raw = (e - sl) / rk
                        exit_j = j
                        break
                    if tp is not None and l[j] <= tp:
                        r_raw = td / rk
                        exit_j = j
                        break
                    if exit_short is not None and exit_short[j]:
                        r_raw = (e - c[j]) / rk
                        exit_j = j
                        break
                    if time_exit is not None and time_exit[j]:
                        r_raw = (e - c[j]) / rk
                        exit_j = j
                        break
                    if l[j] < best:
                        best = float(l[j])
                    if not active and best <= e - trail_after * rk:
                        active = True
                    if active:
                        cand = best + trail_atr * float(atr_arr[i])
                        if cand < sl:
                            sl = cand
            if r_raw is None:
                r_raw = s * (float(c[end]) - e) / rk
        else:
            seg_l = l[start:end + 1]
            seg_h = h[start:end + 1]
            if s > 0:
                hit_sl = seg_l <= sl
                hit_tp = seg_h >= tp if tp is not None else np.zeros(len(seg_l), bool)
            else:
                hit_sl = seg_h >= sl
                hit_tp = seg_l <= tp if tp is not None else np.zeros(len(seg_l), bool)
            hit_ex = np.zeros(len(seg_l), bool)
            ex = exit_long if s > 0 else exit_short
            if ex is not None:
                hit_ex |= ex[start:end + 1]
            if time_exit is not None:
                hit_ex |= time_exit[start:end + 1]
            isl = int(np.argmax(hit_sl)) if hit_sl.any() else 10 ** 9
            itp = int(np.argmax(hit_tp)) if hit_tp.any() else 10 ** 9
            iex = int(np.argmax(hit_ex)) if hit_ex.any() else 10 ** 9
            jmin = min(isl, itp, iex)
            if jmin == 10 ** 9:
                exit_j = end
                r_raw = s * (float(c[end]) - e) / rk
            elif jmin == isl:
                exit_j = start + jmin
                r_raw = s * (sl - e) / rk
            elif jmin == itp:
                exit_j = start + jmin
                r_raw = td / rk
            else:
                exit_j = start + jmin
                r_raw = s * (float(c[exit_j]) - e) / rk
        cost_r = cp / rk
        r = r_raw - cost_r
        out_e.append(i)
        out_x.append(exit_j)
        out_r.append(r)
        out_raw.append(r_raw)
        out_cost.append(cost_r)
        out_day.append(dex)
        out_side.append(s)
        last_exit = exit_j
        day_count[dex] = day_count.get(dex, 0) + 1
    return {"entry": np.array(out_e, np.int64), "exit": np.array(out_x, np.int64),
            "r": np.array(out_r, float), "r_raw": np.array(out_raw, float),
            "cost": np.array(out_cost, float), "day": np.array(out_day, np.int64),
            "side": np.array(out_side, np.int8)}


def _mk_signal(I: dict[str, Any], long_m: Any, short_m: Any, risk_long: Any, risk_short: Any,
               *, rr: float | None = None, tp_long: Any = None, tp_short: Any = None,
               has_target: bool = True, exit_long: Any = None, exit_short: Any = None,
               time_exit: Any = None, warmup: int = 60) -> dict[str, Any]:
    n = len(I["c"])
    out: dict[str, Any] = {"entry": np.zeros(n, bool), "side": np.zeros(n, np.int8),
                           "risk": np.zeros(n), "tp": np.zeros(n),
                           "warmup": int(warmup), "has_target": bool(has_target)}
    if exit_long is not None:
        out["exit_long"] = np.asarray(exit_long, bool)
    if exit_short is not None:
        out["exit_short"] = np.asarray(exit_short, bool)
    if time_exit is not None:
        out["time_exit"] = np.asarray(time_exit, bool)
    lm = np.asarray(long_m, bool) & ~np.asarray(short_m, bool)
    sm = np.asarray(short_m, bool) & ~np.asarray(long_m, bool)
    for side_val, mask, rk, tk in ((1, lm, risk_long, tp_long), (-1, sm, risk_short, tp_short)):
        if not mask.any():
            continue
        idx = np.flatnonzero(mask)
        ra = np.asarray(rk, float)
        r = ra[idx] if ra.ndim else np.full(len(idx), float(ra))
        ok = np.isfinite(r) & (r > 0)
        if rr is not None:
            tp = r * float(rr)
        elif tk is not None:
            ta = np.asarray(tk, float)
            tp = ta[idx] if ta.ndim else np.full(len(idx), float(ta))
            if has_target:
                ok &= np.isfinite(tp) & (tp > 0)
        else:
            tp = np.zeros(len(idx))
        ok &= r <= 0.25 * I["c"][idx]
        idx = idx[ok]
        r = r[ok]
        tp = tp[ok]
        out["entry"][idx] = True
        out["side"][idx] = side_val
        out["risk"][idx] = r
        out["tp"][idx] = tp
    return out


def signals_for_b(I: dict[str, Any], v: dict[str, Any]) -> dict[str, Any] | None:
    fam = v["family"]
    p = v["params"]
    o, h, l, c, vlm = I["o"], I["h"], I["l"], I["c"], I["v"]
    n = len(c)
    atr = I["atr"][14]
    prev_c = R._shift(c, 1, fill=c[0])

    if fam == "asia_range_sweep":
        combo = (int(p["asia_start"]), int(p["asia_end"]), int(p["kz_start"]), int(p["kz_end"]))
        hi, lo, kz = _cget(I, ("asia", combo), lambda: _asia_range_arrays(I["et_daynum"], I["et_mod"], h, l, *combo))
        mem = max(1, int(p["sweep_n"]) // 10)
        sweep_lo = (l < lo) & (c > lo)
        sweep_hi = (h > hi) & (c < hi)
        sw_lo_rec = R._rolling_any(sweep_lo, mem)
        sw_hi_rec = R._rolling_any(sweep_hi, mem)
        choch_hi = _pmax(I, int(p["choch_n"]), "h")
        choch_lo = _pmin(I, int(p["choch_n"]), "l")
        long_m = kz & sw_lo_rec & (c > choch_hi) & np.isfinite(lo)
        short_m = kz & sw_hi_rec & (c < choch_lo) & np.isfinite(hi)
        day_ok = I["day_ok"][p["day"]]
        long_m = long_m & day_ok
        short_m = short_m & day_ok
        if p["trend"] == "ema200":
            long_m = long_m & (c > I["ema"][200])
            short_m = short_m & (c < I["ema"][200])
        if p["entry_mode"] == "retest":
            prev_l = R._shift(l, 1, fill=l[0])
            prev_h = R._shift(h, 1, fill=h[0])
            long_m = long_m & (l < prev_l) & (c > prev_c)
            short_m = short_m & (h > prev_h) & (c < prev_c)
        leg_lo = _rmin_l(I, mem + 1)
        leg_hi = _rmax_h(I, mem + 1)
        buf = float(p["buffer"])
        rl = np.where(np.isfinite(lo), np.maximum(c - (leg_lo - buf * atr), 0.25 * atr), np.nan)
        rs = np.where(np.isfinite(hi), np.maximum((leg_hi + buf * atr) - c, 0.25 * atr), np.nan)
        time_exit = I["et_mod"] >= 1020
        sig = _mk_signal(I, long_m, short_m, rl, rs, rr=float(p["rr"]), time_exit=time_exit,
                         warmup=max(60, int(p["choch_n"]) + 3, int(p["sweep_n"]) + 2))
        sig["trail_atr_arr"] = atr
        return sig

    if fam == "silver_bullet_fvg":
        win = (str(p["win_start"]), str(p["win_end"]))
        end_min = I["sb_window_end"][win]
        wmask = I["sb_windows"][win] & I["day_ok"][p["day"]]
        swing_lo = _pmin(I, int(p["sweep_n"]), "l")
        swing_hi = _pmax(I, int(p["sweep_n"]), "h")
        sweep_lo = (l < swing_lo) & (c > swing_lo)
        sweep_hi = (h > swing_hi) & (c < swing_hi)
        sw_lo_rec = R._rolling_any(sweep_lo, 5)
        sw_hi_rec = R._rolling_any(sweep_hi, 5)
        zones = _cget(I, ("fvg", int(p["fvg_life"])), lambda: _fvg_zones(I, int(p["fvg_life"])))
        bull_lo, bull_hi = zones["bull"]
        bear_lo, bear_hi = zones["bear"]
        if p["fvg_mode"] == "retrace":
            long_fvg = (l <= bull_hi) & (c > bull_hi) & (c > prev_c)
            short_fvg = (h >= bear_lo) & (c < bear_lo) & (c < prev_c)
        else:
            long_fvg = (c > bull_hi) & (prev_c <= bull_hi)
            short_fvg = (c < bear_lo) & (prev_c >= bear_lo)
        long_m = wmask & sw_lo_rec & long_fvg
        short_m = wmask & sw_hi_rec & short_fvg
        if p["trend"] == "ema200":
            long_m = long_m & (c > I["ema"][200])
            short_m = short_m & (c < I["ema"][200])
        buf = float(p["buffer"])
        if p["stop_mode"] == "sweep":
            leg_lo = _rmin_l(I, 5)
            leg_hi = _rmax_h(I, 5)
            rl = np.maximum(c - (leg_lo - buf * atr), 0.25 * atr)
            rs = np.maximum((leg_hi + buf * atr) - c, 0.25 * atr)
        else:
            rl = c - (bull_lo - buf * atr)
            rs = (bear_hi + buf * atr) - c
        time_exit = I["et_mod"] >= end_min
        sig = _mk_signal(I, long_m, short_m, rl, rs, rr=float(p["rr"]), time_exit=time_exit,
                         warmup=max(60, int(p["sweep_n"]) + 3, int(p["fvg_life"]) + 5))
        sig["trail_atr_arr"] = atr
        return sig

    if fam == "turtle_soup_15m":
        n_ = int(p["n"])
        age = int(p["age"])
        low_n = _pmin(I, n_, "l")
        high_n = _pmax(I, n_, "h")
        low_rec = _pmin(I, age, "l")
        high_rec = _pmax(I, age, "h")
        old_lo = low_n < low_rec
        old_hi = high_n > high_rec
        sweep_lo = (l < low_n) & old_lo & (c > low_n)
        sweep_hi = (h > high_n) & old_hi & (c < high_n)
        kz = I["ny_am"] if p["kz"] == "ny_am" else np.ones(n, bool)
        day_ok = I["day_ok"][p["day"]]
        tl = I["ema"][200]
        long_m = kz & day_ok & sweep_lo
        short_m = kz & day_ok & sweep_hi
        if p["trend"] == "ema200":
            long_m = long_m & (c > tl)
            short_m = short_m & (c < tl)
        if p["side"] == "long":
            short_m = np.zeros(n, bool)
        buf = float(p["buffer"])
        rl = np.maximum(c - (l - buf * atr), 0.1 * atr)
        rs = np.maximum((h + buf * atr) - c, 0.1 * atr)
        time_exit = (I["ny_am"] & (I["et_mod"] >= 955)) if p["kz"] == "ny_am" else None
        sig = _mk_signal(I, long_m, short_m, rl, rs, rr=float(p["rr"]), time_exit=time_exit,
                         warmup=max(60, n_ + 2, age + 2))
        sig["trail_atr_arr"] = atr
        return sig

    if fam == "volume_breakout_15m":
        n_ = int(p["n"])
        sma_p = int(p["sma"])
        sma_arr = I["sma"][sma_p]
        prior_hi = _pmax(I, n_, "h")
        prior_lo = _pmin(I, n_, "l")
        if p["vol_mode"] == "max":
            vol_ok = vlm >= _pmax(I, n_, "v")
        else:
            mult = float(str(p["vol_mode"]).replace("mult", ""))
            vol_ok = vlm > mult * I["vol_ma"][20]
        vol_ok = vol_ok & (vlm > 0)
        long_m = (c > prior_hi) & vol_ok & (c > sma_arr)
        short_m = np.zeros(n, bool)
        if p["side"] == "both":
            short_m = (c < prior_lo) & vol_ok & (c < sma_arr)
        if p["stop_mode"] == "sma":
            rl = c - sma_arr
            rs = sma_arr - c
        else:
            mult = float(str(p["stop_mode"]).replace("atr", ""))
            rl = mult * atr
            rs = mult * atr
        exit_k = int(p["exit_k"])
        below_run = _cget(I, ("below", sma_p), lambda: _consec_below(c, sma_arr))
        above_run = _cget(I, ("above", sma_p), lambda: _consec_above(c, sma_arr))
        sig = _mk_signal(I, long_m, short_m, rl, rs, has_target=False,
                         exit_long=below_run >= exit_k, exit_short=above_run >= exit_k,
                         warmup=max(60, n_ + 2, sma_p + 2))
        sig["trail_atr_arr"] = atr
        return sig

    if fam == "supertrend_ema200":
        p_atr = int(p["atr_p"])
        mult = float(p["mult"])
        d, st = _cget(I, ("st", p_atr, mult), lambda: _supertrend_full(c, p_atr, mult))
        d_prev = R._shift(d, 1, fill=0)
        flip_up = (d > 0) & (d_prev <= 0)
        flip_dn = (d < 0) & (d_prev >= 0)
        if p["trend"] == "ema100":
            tl = c > I["ema"][100]
            ts = c < I["ema"][100]
        elif p["trend"] == "ema200":
            tl = c > I["ema"][200]
            ts = c < I["ema"][200]
        else:
            tl = np.ones(n, bool)
            ts = np.ones(n, bool)
        long_m = flip_up & tl
        short_m = flip_dn & ts
        a = I["atr"][p_atr]
        rl = np.clip(c - st, 0.25 * a, 3.0 * a)
        rs = np.clip(st - c, 0.25 * a, 3.0 * a)
        exit_long = d < 0
        exit_short = d > 0
        if p["target"] == "none":
            has_target = False
            rr = None
        else:
            has_target = True
            rr = float(str(p["target"]).replace("rr", ""))
        sig = _mk_signal(I, long_m, short_m, rl, rs, rr=rr, has_target=has_target,
                         exit_long=exit_long, exit_short=exit_short,
                         warmup=max(60, p_atr * 3, 200 if p["trend"] == "ema200" else 0))
        sig["trail_atr_arr"] = a
        return sig

    if fam == "macd_ema200":
        key = (int(p["fast"]), int(p["slow"]), int(p["sig"]))
        line, sg, hist = _cget(I, ("macd", key), lambda: _macd_arrays(c, *key))
        prev_hist = R._shift(hist, 1, fill=0)
        up = (hist > 0) & (prev_hist <= 0) & (line < 0)
        dn = (hist < 0) & (prev_hist >= 0) & (line > 0)
        if p["trend"] == "ema100":
            tl = c > I["ema"][100]
            ts = c < I["ema"][100]
        elif p["trend"] == "ema200":
            tl = c > I["ema"][200]
            ts = c < I["ema"][200]
        else:
            tl = np.ones(n, bool)
            ts = np.ones(n, bool)
        kz = I["ny_am"] if p["kz"] == "ny_am" else np.ones(n, bool)
        long_m = up & tl & kz
        short_m = dn & ts & kz
        if p["stop_mode"] == "swing10":
            lo10 = _pmin(I, 10, "l")
            hi10 = _pmax(I, 10, "h")
            rl = np.maximum(c - lo10, 0.25 * atr)
            rs = np.maximum(hi10 - c, 0.25 * atr)
        else:
            mult = float(str(p["stop_mode"]).replace("atr", ""))
            rl = mult * atr
            rs = mult * atr
        sig = _mk_signal(I, long_m, short_m, rl, rs, rr=float(p["rr"]),
                         warmup=max(60, key[1] + key[2] + 2, 200 if p["trend"] == "ema200" else 0))
        sig["trail_atr_arr"] = atr
        return sig

    if fam == "turn_of_month":
        tom = I.get("tom")
        if not tom:
            return None
        from_end = tom["from_end"]
        from_start = tom["from_start"]
        month_num = tom["month_num"]
        season = p["season"]
        if season == "nov_apr":
            smask = np.isin(month_num, [11, 12, 1, 2, 3, 4])
        elif season == "may_oct":
            smask = np.isin(month_num, [5, 6, 7, 8, 9, 10])
        elif season == "skip_aug_sep":
            smask = ~np.isin(month_num, [8, 9])
        else:
            smask = np.ones(n, bool)
        entry_mask = (from_end == int(p["entry_day"])) & smask
        exit_mask = from_start == int(p["exit_day"])
        if p["trend"] == "sma50":
            tl = c > I["sma"][50]
        elif p["trend"] == "sma200":
            tl = c > I["sma"][200]
        else:
            tl = np.ones(n, bool)
        long_m = entry_mask & tl
        short_m = np.zeros(n, bool)
        if p["stop"] == "none":
            risk = np.minimum(10.0 * atr, 0.24 * c)
        else:
            risk = float(str(p["stop"]).replace("atr", "")) * atr
        sig = _mk_signal(I, long_m, short_m, risk, risk, has_target=False, time_exit=exit_mask,
                         warmup=max(50, 200 if p["trend"] == "sma200" else 0))
        sig["trail_atr_arr"] = atr
        return sig

    raise ValueError(f"unknown family {fam}")


from itertools import product  # noqa: E402

FAMILY_TF = {
    "asia_range_sweep": "5m",
    "silver_bullet_fvg": "5m",
    "turtle_soup_15m": "15m",
    "volume_breakout_15m": "15m",
    "supertrend_ema200": "1h",
    "macd_ema200": "1h",
    "turn_of_month": "1d",
}


def build_variants_b() -> list[dict[str, Any]]:
    V: list[dict[str, Any]] = []
    seq = 0

    def add(family: str, params: dict[str, Any], **sim: Any) -> None:
        nonlocal seq
        seq += 1
        sim.setdefault("max_hold", 120)
        sim.setdefault("trail_atr", 0.0)
        sim.setdefault("trail_after_r", 1.0)
        sim.setdefault("max_trades_day", 0)
        sim.setdefault("enter_at_signal_close", False)
        V.append({"id": seq, "family": family, "params": params, **sim})

    for (a_s, a_e), (k_s, k_e), choch, buf, rr, trend, day, sw_n, emode in product(
            [(20, 0), (19, 0)], [(2, 5), (1, 5)], [3, 5, 8, 12], [0.0, 0.1, 0.25],
            [1.5, 2.0, 3.0, 4.0], ["off", "ema200"], ["all", "skip_mon"], [20, 50],
            ["close", "retest"]):
        add("asia_range_sweep", {
            "asia_start": a_s, "asia_end": a_e, "kz_start": k_s, "kz_end": k_e,
            "choch_n": choch, "buffer": buf, "rr": rr, "trend": trend, "day": day,
            "sweep_n": sw_n, "entry_mode": emode}, max_hold=60, max_trades_day=1)

    for win, sw_n, fmode, life, buf, rr, trend, day, smode in product(
            [("10:00", "11:00"), ("03:00", "04:00"), ("14:00", "15:00")],
            [10, 20, 50], ["retrace", "close"], [10, 20], [0.0, 0.1, 0.25],
            [1.0, 1.5, 2.0, 3.0], ["off", "ema200"], ["all", "skip_mon"], ["sweep", "fvg"]):
        add("silver_bullet_fvg", {
            "win_start": win[0], "win_end": win[1], "sweep_n": sw_n, "fvg_mode": fmode,
            "fvg_life": life, "buffer": buf, "rr": rr, "trend": trend, "day": day,
            "stop_mode": smode}, max_hold=48, max_trades_day=1)

    for n_, age, buf, rr, mh, trend, kz, day, side in product(
            [10, 20, 40], [4, 8], [0.0, 0.1, 0.25], [1.5, 2.0, 3.0], [24, 64],
            ["off", "ema200"], ["any", "ny_am"], ["all", "skip_mon"], ["both", "long"]):
        add("turtle_soup_15m", {
            "n": n_, "age": age, "buffer": buf, "rr": rr, "trend": trend, "kz": kz,
            "day": day, "side": side}, max_hold=mh, max_trades_day=0)

    for n_, vmode, sma, ek, smode, trail, side in product(
            [20, 40, 60, 100], ["max", "mult1.5", "mult2.0", "mult3.0"], [100, 200],
            [3, 5, 10], ["atr1.5", "atr2.0", "atr2.5", "sma"],
            ["off", "atr1.5", "atr2.0"], ["long", "both"]):
        tr_atr = 0.0 if trail == "off" else float(str(trail).replace("atr", ""))
        add("volume_breakout_15m", {
            "n": n_, "vol_mode": vmode, "sma": sma, "exit_k": ek, "stop_mode": smode,
            "trail": trail, "side": side}, max_hold=200, trail_atr=tr_atr, trail_after_r=1.0)

    for p_atr, mult, trend, target, trail, mh in product(
            [7, 10, 14, 21], [1.5, 2.0, 3.0, 3.5], ["off", "ema100", "ema200"],
            ["rr2", "rr3", "none"], ["st_flip", "atr2.0"], [96, 200]):
        tr_atr = 0.0 if trail == "st_flip" else float(str(trail).replace("atr", ""))
        add("supertrend_ema200", {
            "atr_p": p_atr, "mult": mult, "trend": trend, "target": target, "trail": trail},
            max_hold=mh, trail_atr=tr_atr, trail_after_r=1.0)

    for fast, slow, sig, trend, smode, rr, trail, mh, kz in product(
            [8, 12], [21, 26, 34], [5, 9], ["off", "ema100", "ema200"],
            ["swing10", "atr1.5", "atr2.0"], [1.0, 1.5, 2.0, 3.0], ["off", "atr1.5"],
            [48, 96], ["any", "ny_am"]):
        tr_atr = 0.0 if trail == "off" else 1.5
        add("macd_ema200", {
            "fast": fast, "slow": slow, "sig": sig, "trend": trend, "stop_mode": smode,
            "rr": rr, "trail": trail, "kz": kz}, max_hold=mh, trail_atr=tr_atr, trail_after_r=1.0)

    for ed, xd, trend, stop, season in product(
            [-4, -3, -2, -1], [1, 2, 3, 4, 5], ["off", "sma50", "sma200"],
            ["none", "atr1.5", "atr2.0", "atr2.5", "atr3.0"],
            ["all", "nov_apr", "may_oct", "skip_aug_sep"]):
        add("turn_of_month", {
            "entry_day": ed, "exit_day": xd, "trend": trend, "stop": stop, "season": season},
            max_hold=80, max_trades_day=0, enter_at_signal_close=True)
    return V


def _pick_datasets(all_ds: list[dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
    by = {d["name"]: d for d in all_ds}
    return [by[n] for n in names if n in by]


def _eval_variant(v: dict[str, Any], cached: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any] | None:
    rows = []
    for D, I in cached:
        sig = signals_for_b(I, v)
        if sig is None:
            continue
        tr = simulate_b(D, I, sig, v)
        if tr is None or len(tr["r"]) == 0:
            continue
        m_tr, m_te, m_all = R._split_metrics(tr, D["n"])
        rows.append((D["name"], D["tf"], m_tr, m_te, m_all))
    if not rows:
        return None
    a_tr = R._agg_rows(rows, 2)
    a_te = R._agg_rows(rows, 3)
    a_all = R._agg_rows(rows, 4)
    for agg, idx in ((a_tr, 2), (a_te, 3), (a_all, 4)):
        wins = sum(r[idx]["trades"] * r[idx]["win_rate"] / 100.0 for r in rows)
        losses = sum(r[idx]["trades"] * (1.0 - r[idx]["win_rate"] / 100.0) for r in rows)
        if wins > 0:
            agg["avg_win"] = round(sum(r[idx]["avg_win"] * r[idx]["trades"] * r[idx]["win_rate"] / 100.0 for r in rows) / wins, 3)
        else:
            agg["avg_win"] = 0.0
        if losses > 0:
            agg["avg_loss"] = round(sum(r[idx]["avg_loss"] * r[idx]["trades"] * (1.0 - r[idx]["win_rate"] / 100.0) for r in rows) / losses, 3)
        else:
            agg["avg_loss"] = 0.0
    if a_all["trades"] < 20 or a_tr["trades"] < 8:
        return None
    pos = sum(1 for r in rows if r[4]["total_r"] > 0 and r[4]["trades"] >= 2)
    pos_pct = 100.0 * pos / max(1, len(rows))
    if a_te["trades"] >= 5:
        base = min(a_tr["expectancy"], a_te["expectancy"])
    else:
        base = min(a_tr["expectancy"], 0.0) - 0.5
    score = base * math.log1p(a_all["trades"]) * (0.5 + pos_pct / 100.0) - 0.002 * a_all["max_dd"]
    return {"variant": v, "train": a_tr, "test": a_te, "all": a_all,
            "positive_datasets_pct": round(pos_pct, 1), "score": round(score, 4),
            "datasets": {r[0]: {"tf": r[1], "all": r[4]} for r in rows}}


def _passed(m_all: dict[str, Any], m_tr: dict[str, Any], m_te: dict[str, Any], pos_pct: float) -> bool:
    return (m_all["trades"] >= 30 and m_tr["expectancy"] > 0 and m_te["expectancy"] > 0
            and m_all["profit_factor"] >= 1.05 and pos_pct >= 35.0)


_G_CACHED_B: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}


def _screen_chunk_b(chunk: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    fam = chunk[0]["family"]
    cached = _G_CACHED_B[FAMILY_TF[fam]]
    best: list[dict[str, Any]] = []
    for v in chunk:
        r = _eval_variant(v, cached)
        if r is None:
            continue
        best.append(r)
        best.sort(key=lambda x: -x["score"])
        if len(best) > 8:
            del best[8:]
    return fam, best


def screen_all(workers: int = 2) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], int, list[str]]:
    global _G_CACHED_B
    ensure_data()
    all_ds = load_all()
    variants = build_variants_b()
    screen_groups: dict[str, list[dict[str, Any]]] = {}
    for tf in TFS:
        screen_groups[tf] = _pick_datasets(all_ds, screen_names(tf))
    print("preparing screen datasets ...", {tf: len(ds) for tf, ds in screen_groups.items()}, flush=True)
    t0 = time.time()
    _G_CACHED_B = {tf: [(d, prepare_b(d)) for d in screen_groups[tf]] for tf in TFS if screen_groups[tf]}
    print(f"prepared in {time.time() - t0:.0f}s", flush=True)
    n_eval = sum(
        len([v for v in variants if FAMILY_TF[v["family"]] == tf]) * len(_G_CACHED_B.get(tf, []))
        for tf in TFS
    )
    print(f"screen: {len(variants)} variants, {n_eval} variant-dataset backtests, workers={workers}", flush=True)
    by_fam: dict[str, list[dict[str, Any]]] = {}
    for v in variants:
        by_fam.setdefault(v["family"], []).append(v)
    chunks: list[list[dict[str, Any]]] = []
    for fam, vs in by_fam.items():
        for k in range(0, len(vs), 150):
            chunks.append(vs[k:k + 150])
    tops: dict[str, list[dict[str, Any]]] = {fam: [] for fam in by_fam}
    t0 = time.time()
    done = 0
    if workers > 1 and len(chunks) > 1:
        ctx = mp.get_context("fork")
        with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
            futs = [ex.submit(_screen_chunk_b, ch) for ch in chunks]
            for fut in as_completed(futs):
                fam, res = fut.result()
                tops.setdefault(fam, []).extend(res)
                tops[fam].sort(key=lambda x: -x["score"])
                del tops[fam][10:]
                done += 1
                if done % 10 == 0 or done == len(chunks):
                    print(f"  {done}/{len(chunks)} chunks, {time.time() - t0:.0f}s", flush=True)
    else:
        for ch in chunks:
            fam, res = _screen_chunk_b(ch)
            tops.setdefault(fam, []).extend(res)
            tops[fam].sort(key=lambda x: -x["score"])
            del tops[fam][10:]
            done += 1
            if done % 10 == 0 or done == len(chunks):
                print(f"  {done}/{len(chunks)} chunks, {time.time() - t0:.0f}s", flush=True)
    ds_names = sorted({d["name"] for tf in TFS for d in screen_groups[tf]})
    return variants, tops, int(n_eval), ds_names


def full_eval(all_ds: list[dict[str, Any]], tops: dict[str, list[dict[str, Any]]]) -> tuple[dict[str, Any], int]:
    groups = {tf: _pick_datasets(all_ds, full_names(tf)) for tf in TFS}
    print("preparing full datasets ...", {tf: len(ds) for tf, ds in groups.items()}, flush=True)
    t0 = time.time()
    full_cached = {tf: [(d, prepare_b(d)) for d in groups[tf]] for tf in TFS if groups[tf]}
    print(f"full datasets prepared in {time.time() - t0:.0f}s", flush=True)
    out: dict[str, Any] = {}
    full_evals = 0
    for fam, top in tops.items():
        tf = FAMILY_TF[fam]
        cached = full_cached.get(tf, [])
        cand: list[dict[str, Any]] = []
        for entry in top[:10]:
            v = entry["variant"]
            r = _eval_variant(v, cached)
            full_evals += len(cached)
            if r is None:
                continue
            r["passed"] = _passed(r["all"], r["train"], r["test"], r["positive_datasets_pct"])
            cand.append(r)
        if not cand:
            out[fam] = {"mode": fam, "timeframe": tf, "params": {}, "sim": {},
                        "train": {}, "test": {}, "all": {}, "positive_datasets_pct": 0.0,
                        "datasets": {}, "passed": False, "top": []}
            print(f"{fam:22s} NO RESULT", flush=True)
            continue
        passed_c = [r for r in cand if r["passed"]]
        pool = passed_c if passed_c else cand
        pool.sort(key=lambda x: -x["score"])
        best = pool[0]
        passed = bool(_passed(best["all"], best["train"], best["test"], best["positive_datasets_pct"]))
        sim_keys = ("max_hold", "trail_atr", "trail_after_r", "max_trades_day", "enter_at_signal_close")
        out[fam] = {
            "mode": fam, "timeframe": tf,
            "params": best["variant"]["params"],
            "sim": {k: best["variant"].get(k) for k in sim_keys},
            "train": best["train"], "test": best["test"], "all": best["all"],
            "positive_datasets_pct": best["positive_datasets_pct"],
            "datasets": best["datasets"],
            "passed": passed,
            "top": [{"params": e["variant"]["params"],
                     "sim": {k: e["variant"].get(k) for k in sim_keys},
                     "train": e["train"], "test": e["test"], "all": e["all"],
                     "positive_datasets_pct": e["positive_datasets_pct"],
                     "score": e["score"]} for e in top[:5]],
        }
        b = out[fam]
        print(f"{fam:22s} passed={passed} trades={b['all'].get('trades')} win={b['all'].get('win_rate')} "
              f"exp={b['all'].get('expectancy')} train={b['train'].get('expectancy')} "
              f"test={b['test'].get('expectancy')} PF={b['all'].get('profit_factor')} "
              f"posDS={b['positive_datasets_pct']}%", flush=True)
    return out, int(full_evals)


def cmd_test(per_family: int = 3, max_ds: int = 0) -> None:
    ensure_data()
    all_ds = load_all()
    variants = build_variants_b()
    picked: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for v in variants:
        fam = v["family"]
        if counts.get(fam, 0) < per_family:
            picked.append(v)
            counts[fam] = counts.get(fam, 0) + 1
    groups: dict[str, list[dict[str, Any]]] = {}
    for tf in TFS:
        ds = _pick_datasets(all_ds, screen_names(tf))
        if max_ds:
            ds = ds[:max_ds]
        groups[tf] = ds
    print("test datasets:", {tf: len(ds) for tf, ds in groups.items()}, flush=True)
    t0 = time.time()
    cached = {tf: [(d, prepare_b(d)) for d in groups[tf]] for tf in TFS if groups[tf]}
    print(f"prepared in {time.time() - t0:.0f}s", flush=True)
    for v in picked:
        fam = v["family"]
        tf = FAMILY_TF[fam]
        t1 = time.time()
        r = _eval_variant(v, cached[tf])
        dt = time.time() - t1
        if r is None:
            print(f"{fam} #{v['id']} no result ({dt:.2f}s) {v['params']}", flush=True)
        else:
            print(f"{fam} #{v['id']} trades={r['all']['trades']} train={r['train']['expectancy']} "
                  f"test={r['test']['expectancy']} all={r['all']['expectancy']} PF={r['all']['profit_factor']} "
                  f"pos={r['positive_datasets_pct']}% ({dt:.2f}s)", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["fetch", "test", "run"])
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--per-family", type=int, default=3)
    ap.add_argument("--datasets", type=int, default=0)
    args = ap.parse_args()
    if args.stage == "fetch":
        ensure_data()
        return
    if args.stage == "test":
        cmd_test(args.per_family, args.datasets)
        return
    variants, tops, screen_evals, ds_names = screen_all(args.workers)
    all_ds = load_all()
    families, full_evals = full_eval(all_ds, tops)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "variants_tested": len(variants),
        "datasets": ds_names,
        "backtests": int(screen_evals + full_evals),
        "screen_backtests": int(screen_evals),
        "full_backtests": int(full_evals),
        "families": families,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
    print(f"WROTE {OUT_PATH} variants={len(variants)} backtests={out['backtests']}", flush=True)


if __name__ == "__main__":
    main()

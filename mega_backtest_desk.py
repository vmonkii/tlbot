#!/usr/bin/env python3
"""Fixed-parameter mega backtest for the 23 public desk families + 5 rapid setups.

Data come from /tmp/mega_cache (expanded 40-symbol intraday universe:
20 futures, 10 FX, 10 crypto). Every mode is evaluated with its already selected
best parameters in data/desk_research_results.json (or the live-timeframe params
in data/rapid_research_results.json for the 5 rapid setups). Trades are net of
costs using the same cost functions as the original research engines.

Each mode accumulates trades until at least 1000 are collected (target_met=true)
or the data is exhausted (true count reported, target_met=false). The collected
sample is sorted chronologically; the most recent 1000 trades are kept and split
70/30 into train/test by trade order. Checkpoint/resume state lives in
/tmp/mega_desk_state.json. Output: data/mega_backtest_desk.json.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CACHE = Path("/tmp/mega_cache")
STATE = Path("/tmp/mega_desk_state.json")
OUT = ROOT / "data" / "mega_backtest_desk.json"
TARGET = 1000

import research as R
import research_desk_a as A
import research_desk_b as B
import research_desk_c as C
import research_desk_d as D
import research_rapid as P

RESULTS = json.loads((ROOT / "data" / "desk_research_results.json").read_text())["families"]
TRADER = {
    "doyle_supply_demand", "doyle_mmxm", "pb_patty_swing", "blake_mechanical_model",
    "powell_10am_po3", "powell_rejection_block", "aval_ote_session", "aval_ath_pullback",
    "mentfx_ici", "ntg_trendline_breakout", "ntg_50ema_trend", "jakeryann_range_reversion",
    "andre_diaz_imbalance",
}
DESK_MODES = [m for m in RESULTS if m not in TRADER]  # 23 modes
A_MODES = [
    "orb15_breakout", "orb5_first_candle", "ema_stack_atr_trail", "bollinger_5m_reversion",
    "pre_ny_range_fade", "rsi2_15m_pullback", "vwap_sd2_reversion", "donchian20_trail",
]
B_MODES = [
    "asia_range_sweep", "silver_bullet_fvg", "turtle_soup_15m", "volume_breakout_15m",
    "supertrend_ema200", "macd_ema200", "turn_of_month",
]
C_MODES = [
    "ath_internal_bar_strength", "ath_turnaround_tuesday", "ath_friday_range_monday_short",
    "ath_morning_range_breakout", "ath_morning_range_both", "crypto_evening_drift",
]
D_MODES = ["chandelier_trend", "last_half_hour"]
RAPID_MODES = [
    "rapid_orb_ny", "rapid_vwap_reversion", "rapid_fx_vwap_fade",
    "rapid_rsi2_scalp", "rapid_zscore_scalp",
]
ALL_MODES = DESK_MODES + RAPID_MODES

# Sanity check that every expected mode has a result entry.
for m in DESK_MODES:
    assert m in RESULTS, m

# ------------------------------------------------------------------ helpers
TF_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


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


_BARS_CACHE: dict[str, list[dict]] = {}


def load_bars(name: str) -> list[dict] | None:
    if name in _BARS_CACHE:
        return _BARS_CACHE[name]
    p = CACHE / f"{name}.json"
    if not p.is_file():
        _BARS_CACHE[name] = None  # type: ignore[assignment]
        return None
    raw = json.loads(p.read_text())
    if not isinstance(raw, list) or len(raw) < 200:
        _BARS_CACHE[name] = None  # type: ignore[assignment]
        return None
    _BARS_CACHE[name] = raw
    return raw


def mega_load(name: str):
    p = CACHE / f"{name}.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text())
            if isinstance(raw, list):
                return raw
        except Exception:  # noqa: BLE001
            return None
    for d in (ROOT / "data" / "research_cache", ROOT / "data" / "backtest_cache"):
        q = d / f"{name}.json"
        if q.is_file():
            try:
                return json.loads(q.read_text())
            except Exception:  # noqa: BLE001
                return None
    return None


# Patch desk C + D loader to the expanded cache.
C.load = mega_load
D.C.load = mega_load


def dataset_dict(name: str) -> dict:
    bars = load_bars(name)
    if not bars:
        raise RuntimeError(f"missing bars {name}")
    sym, tf = split_name(name)
    asset = asset_of(name)
    cost_frac, cost_abs = costs_for(name, sym, asset)
    t = np.array([b["t"] for b in bars], dtype=np.int64)
    o = np.array([b["o"] for b in bars], dtype=np.float64)
    h = np.array([b["h"] for b in bars], dtype=np.float64)
    lo = np.array([b["l"] for b in bars], dtype=np.float64)
    c = np.array([b["c"] for b in bars], dtype=np.float64)
    v = np.array([b.get("v", 0.0) or 0.0 for b in bars], dtype=np.float64)
    return {
        "name": name, "symbol": sym, "tf": tf, "asset": asset,
        "t": t, "o": o, "h": h, "l": lo, "c": c, "v": v, "n": len(c),
        "cost_frac": cost_frac, "cost_abs": cost_abs,
        "maker_factor": R.MAKER_FACTOR.get(asset, 1.0),
        "start": int(t[0]), "end": int(t[-1]),
    }


def rapid_dataset(name: str) -> dict | None:
    bars = load_bars(name)
    if not bars:
        return None
    sym, tf = split_name(name)
    asset = asset_of(name)
    rows = [[b["t"], b["o"], b["h"], b["l"], b["c"], b.get("v", 0.0) or 0.0] for b in bars]
    d = P._dataset(name, sym, tf, asset, rows)
    if asset == "futures" and d["cost_abs"] <= 0:
        d["cost_frac"] = 0.0001
    return d


# ------------------------------------------------------------------ rapid params / ORB
RAPID_RES = json.loads((ROOT / "data" / "rapid_research_results.json").read_text())


def rapid_best(scope: str, family: str) -> dict:
    return dict(RAPID_RES["scopes"][scope][family]["top"][0]["params"])


RAPID_CFG = {
    "rapid_orb_ny": ("orb", rapid_best("futures", "orb")),
    "rapid_vwap_reversion": ("vwap_fade", rapid_best("futures", "vwap_fade")),
    "rapid_fx_vwap_fade": ("vwap_fade", rapid_best("fx", "vwap_fade")),
    "rapid_rsi2_scalp": ("rsi_scalp", rapid_best("futures", "rsi_scalp")),
    "rapid_zscore_scalp": ("zscalp", rapid_best("futures", "zscalp")),
}


def fam_orb_all(I: dict, d: dict, p: dict):
    """Same rule as research_rapid.fam_orb but allows crypto 15m bars too."""
    c, o, h, l, t = d["c"], d["o"], d["h"], d["l"], d["t"]
    atr = I["atr"]
    n = len(c)
    side = np.zeros(n, dtype=np.int8)
    stop = np.full(n, np.nan)
    import pandas as pd
    et = pd.to_datetime(t, unit="ms", utc=True).tz_convert("America/New_York")
    mins = (et.hour * 60 + et.minute).to_numpy()
    days = np.asarray(et.date)
    x = int(p["xmin"])
    start, end = 570, 570 + x
    cur_day = None
    r_hi = r_lo = None
    done = False
    skip_mon = bool(p.get("skip_mon", False))
    for i in range(n):
        m = int(mins[i])
        if m < 570 or m >= 960:
            continue
        day = days[i]
        if day != cur_day:
            cur_day = day
            r_hi = r_lo = None
            done = False
        if start <= m < end:
            r_hi = h[i] if r_hi is None else max(r_hi, h[i])
            r_lo = l[i] if r_lo is None else min(r_lo, l[i])
            continue
        if r_hi is None or r_lo is None or done or m >= p["cutoff"]:
            continue
        if skip_mon and pd.Timestamp(day).weekday() == 0:
            continue
        up = c[i] > r_hi
        dn = c[i] < r_lo
        if p["trend"]:
            up &= c[i] > I["ema"][p["trend"]][i]
            dn &= c[i] < I["ema"][p["trend"]][i]
        if up or dn:
            s = 1 if up else -1
            side[i] = s
            if p["stop"] == "range":
                stop[i] = r_lo if s > 0 else r_hi
            else:
                stop[i] = c[i] - s * p["k"] * atr[i]
            done = True
    hold = int(p.get("hold", 999))
    if "hold_min" in p:
        tf_sec = {"5m": 300, "15m": 900, "1h": 3600}.get(d["tf"], 300)
        hold = max(1, int(float(p["hold_min"]) * 60 / tf_sec))
    return side, stop, None, hold


# ------------------------------------------------------------------ trade accumulation
def trade_rec(entry_t, exit_t, r, ds):
    return {"entry_t": int(entry_t), "exit_t": int(exit_t), "r": float(r), "ds": ds}


def eval_desk_a(mode: str, Ddict: dict, I: dict, name: str):
    res = RESULTS[mode]
    p = res["params"]
    sim = res.get("sim") or {}
    entry, side, stop, tp, risk_arr, cfg = A.build_signals(mode, Ddict, I, p)
    cfg.update(sim)
    tr = A.simulate_variant(Ddict, I, entry, side, stop, tp, risk_arr, cfg)
    out = []
    t = Ddict["t"]
    for e, x, r in zip(tr["entry"], tr["exit"], tr["r"]):
        out.append(trade_rec(t[int(e)], t[int(x)], r, name))
    return out


def eval_desk_b(mode: str, Ddict: dict, I: dict, name: str):
    res = RESULTS[mode]
    p = res["params"]
    sim = res.get("sim") or {}
    v = {"family": mode, "params": p, **sim}
    sig = B.signals_for_b(I, v)
    if sig is None:
        return []
    tr = B.simulate_b(Ddict, I, sig, v)
    out = []
    t = Ddict["t"]
    for e, x, r in zip(tr["entry"], tr["exit"], tr["r"]):
        out.append(trade_rec(t[int(e)], t[int(x)], r, name))
    return out


def eval_desk_c(mode: str, name: str):
    res = RESULTS[mode]
    p = res["params"]
    if mode == "ath_internal_bar_strength":
        per = C.bt_internal_bar_strength([name], p)
    elif mode == "ath_turnaround_tuesday":
        per = C.bt_turnaround_tuesday([name], p)
    elif mode == "ath_friday_range_monday_short":
        per = C.bt_friday_range([name], p)
    elif mode in ("ath_morning_range_breakout", "ath_morning_range_both"):
        per = C.bt_morning_range([name], p)
    elif mode == "crypto_evening_drift":
        per = C.bt_evening_drift([name], p)
    else:
        raise ValueError(mode)
    return [trade_rec(x["entry_t"], x["exit_t"], x["r"], name) for x in per.get(name, [])]


def eval_desk_d(mode: str, name: str):
    res = RESULTS[mode]
    p = res["params"]
    if mode == "chandelier_trend":
        trs = D.bt_chandelier(name, p)
    elif mode == "last_half_hour":
        trs = D.bt_last_half_hour(name, p)
    else:
        raise ValueError(mode)
    return [trade_rec(x["entry_t"], x["exit_t"], x["r"], name) for x in trs]


_rapid_feats: dict[str, dict] = {}


def eval_rapid(mode: str, name: str):
    fam, p = RAPID_CFG[mode]
    d = rapid_dataset(name)
    if d is None:
        return []
    key = name
    if key not in _rapid_feats:
        _rapid_feats.clear()
        _rapid_feats[key] = P.precompute(d)
    I = _rapid_feats[key]
    if fam == "orb":
        side, stop, tgt, hold = fam_orb_all(I, d, p)
    else:
        side, stop, tgt, hold = P.FAMILIES[fam]["fn"](I, d, p)
        if "hold_min" in p:
            tf_sec = {"5m": 300, "15m": 900, "1h": 3600}.get(d["tf"], 300)
            hold = max(1, int(float(p["hold_min"]) * 60 / tf_sec))
    trs = P.simulate(d, side, stop, tgt, int(hold), float(p.get("rr", 2.0)))
    return [trade_rec(x["entry_t"], x["exit_t"], x["r"], name) for x in trs]


def quick_metric(r: list[float]) -> dict:
    if not r:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    rr = np.asarray(r, float)
    wins = rr[rr > 0]
    losses = rr[rr <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    eq = np.cumsum(rr)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq))
    return {
        "trades": int(len(rr)),
        "win_rate": round(100.0 * len(wins) / len(rr), 2),
        "expectancy": round(float(rr.mean()), 4),
        "profit_factor": round(gw / gl, 3) if gl > 0 else (999.0 if gw > 0 else 0.0),
        "total_r": round(float(rr.sum()), 2),
        "max_dd": round(dd, 2),
        "avg_win": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 3) if len(losses) else 0.0,
    }


def summarize(mode: str, trades: list[dict], target: int = TARGET) -> dict:
    ordered = sorted(trades, key=lambda x: (x["entry_t"], x["exit_t"]))
    collected = len(ordered)
    if len(ordered) > target:
        ordered = ordered[-target:]
    split = int(len(ordered) * 0.7)
    tr, te = ordered[:split], ordered[split:]
    allm = quick_metric([x["r"] for x in ordered])
    trm = quick_metric([x["r"] for x in tr])
    tem = quick_metric([x["r"] for x in te])
    per_ds: dict[str, list[float]] = defaultdict(list)
    for x in ordered:
        per_ds[x["ds"]].append(x["r"])
    counted = [v for v in per_ds.values() if len(v) >= 2]
    pos = sum(1 for v in counted if sum(v) > 0)
    pos_pct = round(100.0 * pos / len(counted), 1) if counted else 0.0
    params = RESULTS[mode]["params"] if mode in RESULTS else RAPID_CFG[mode][1]
    res = {
        **allm,
        "positive_datasets_pct": pos_pct,
        "datasets": len(counted),
        "datasets_used": sorted(per_ds),
        "target_met": collected >= target,
        "trades_collected": collected,
        "train": trm,
        "test": tem,
        "params": params,
        "note": (
            f"Fixed-parameter rerun on expanded /tmp/mega_cache universe; "
            f"{collected} trades collected, most recent {len(ordered)} used, "
            f"70/30 chronological train/test. Costs included. "
            f"Universe: 20 futures + 10 FX (5m/15m 70-84d, 1h ~2.4-2.8y, 4h/1d resampled) "
            f"+ 10 crypto (5m/15m/1h 180d from Binance 1m)."
        ),
    }
    if mode in RESULTS and RESULTS[mode].get("timeframe"):
        res["timeframe"] = RESULTS[mode]["timeframe"]
    if mode in RAPID_CFG:
        res["timeframe"] = "15m" if mode == "rapid_orb_ny" else "5m"
    return res


# ------------------------------------------------------------------ main loop
def main() -> None:
    t0 = time.time()
    files = sorted(CACHE.glob("*.json"))
    by_tf: dict[str, list[str]] = defaultdict(list)
    for p in files:
        name = p.stem
        tf = name.rsplit("_", 1)[-1]
        if tf in ("5m", "15m", "1h", "4h", "1d"):
            by_tf[tf].append(name)
    # deterministic interleaved order within timeframe via hash
    for tf in by_tf:
        by_tf[tf].sort(key=lambda n: hashlib.sha1(n.encode()).hexdigest())

    state = {"processed": [], "trades": {m: [] for m in ALL_MODES}, "errors": []}
    if STATE.exists() and "--fresh" not in sys.argv:
        try:
            old = json.loads(STATE.read_text())
            if old.get("trades") and all(m in old["trades"] for m in ALL_MODES):
                state = old
                print(f"resume: {len(state['processed'])} datasets already done", flush=True)
        except Exception:  # noqa: BLE001
            pass
    processed = set(state["processed"])

    # map modes by timeframe
    tf_modes: dict[str, list[str]] = defaultdict(list)
    for m in ALL_MODES:
        if m in A_MODES or m in B_MODES:
            # The original research full-eval scored A/B families on every
            # 5m/15m/1h/4h/1d dataset. Keep that exact methodology.
            for tf in ("5m", "15m", "1h", "4h", "1d"):
                tf_modes[tf].append(m)
        elif m in C_MODES or m in D_MODES:
            tf = str(RESULTS[m].get("timeframe", "5m"))
            if m == "chandelier_trend":
                tf_modes["1h"].append(m)
                tf_modes["4h"].append(m)
            elif "/" in tf:
                for part in tf.split("/"):
                    tf_modes[part].append(m)
            else:
                tf_modes[tf].append(m)
        else:
            if m == "rapid_orb_ny":
                tf_modes["15m"].append(m)
            elif m == "rapid_fx_vwap_fade":
                tf_modes["5m"].append(m)
            else:
                tf_modes["5m"].append(m)

    all_datasets = []
    for tf in ("5m", "15m", "1h", "4h", "1d"):
        all_datasets.extend(by_tf.get(tf, []))

    for di, name in enumerate(all_datasets):
        if name in processed:
            continue
        tf = name.rsplit("_", 1)[-1]
        modes_tf = tf_modes.get(tf, [])
        pending = [m for m in modes_tf if len(state["trades"][m]) < TARGET]
        if not pending:
            processed.add(name)
            state["processed"] = sorted(processed)
            STATE.write_text(json.dumps(state))
            continue
        asset = asset_of(name)
        # filter rapid scopes
        run_modes = []
        for m in pending:
            if m == "rapid_orb_ny" and tf != "15m":
                continue
            if m == "rapid_fx_vwap_fade" and asset != "fx":
                continue
            if m in ("rapid_vwap_reversion", "rapid_rsi2_scalp", "rapid_zscore_scalp") and tf != "5m":
                continue
            run_modes.append(m)
        if not run_modes:
            processed.add(name)
            state["processed"] = sorted(processed)
            STATE.write_text(json.dumps(state))
            continue
        print(f"[{di+1}/{len(all_datasets)}] {name} ({asset}) -> {len(run_modes)} modes", flush=True)
        try:
            Ddict = dataset_dict(name)
        except Exception as exc:  # noqa: BLE001
            print("  load error", name, exc, flush=True)
            state["errors"].append({"dataset": name, "error": str(exc)[:200]})
            continue

        bars = load_bars(name) or []
        I_a = I_b = None
        need_a = any(m in A_MODES for m in run_modes)
        need_b = any(m in B_MODES for m in run_modes)
        if need_a:
            for attempt in range(3):
                try:
                    I_a = A.prep_desk(Ddict)
                    break
                except Exception as exc:  # noqa: BLE001
                    print("  prep_desk error", name, attempt, exc, flush=True)
                    time.sleep(0.5)
        if need_b:
            for attempt in range(3):
                try:
                    I_b = B.prepare_b(Ddict)
                    break
                except Exception as exc:  # noqa: BLE001
                    print("  prepare_b error", name, attempt, exc, flush=True)
                    time.sleep(0.5)

        for mode in run_modes:
            if len(state["trades"][mode]) >= TARGET:
                continue
            trs: list[dict] = []
            last_exc = None
            for attempt in range(3):
                try:
                    if mode in A_MODES:
                        if I_a is None:
                            raise RuntimeError("prep_desk failed")
                        trs = eval_desk_a(mode, Ddict, I_a, name)
                    elif mode in B_MODES:
                        if I_b is None:
                            raise RuntimeError("prepare_b failed")
                        trs = eval_desk_b(mode, Ddict, I_b, name)
                    elif mode in C_MODES:
                        trs = eval_desk_c(mode, name)
                    elif mode in D_MODES:
                        trs = eval_desk_d(mode, name)
                    elif mode in RAPID_MODES:
                        trs = eval_rapid(mode, name)
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    print(f"  {mode} on {name} attempt {attempt+1} error: {exc}", flush=True)
                    if mode in RAPID_MODES:
                        _rapid_feats.clear()
                    time.sleep(0.5)
            if last_exc is not None:
                state["errors"].append({"dataset": name, "mode": mode, "error": str(last_exc)[:200]})
                continue
            if trs:
                state["trades"][mode].extend(trs)
                state["trades"][mode] = state["trades"][mode][-TARGET:] if len(state["trades"][mode]) > TARGET else state["trades"][mode]
        processed.add(name)
        state["processed"] = sorted(processed)
        STATE.write_text(json.dumps(state))
        # update partial output file
        write_output(state, t0)
        # free feature cache
        _rapid_feats.clear()
        if all(len(state["trades"][m]) >= TARGET for m in ALL_MODES):
            print("all modes reached target", flush=True)
            break

    write_output(state, t0)
    print(f"done in {time.time()-t0:.1f}s", flush=True)


def write_output(state: dict, t0: float) -> None:
    modes = {}
    for m in ALL_MODES:
        modes[m] = summarize(m, state["trades"].get(m, []))
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "target_trades": TARGET,
        "elapsed_s": round(time.time() - t0, 1),
        "method": "Fixed-parameter engines from research_desk_a/b/c/d + research_rapid on expanded /tmp/mega_cache; net of costs; chronological 70/30 split.",
        "errors": state.get("errors", []),
        "modes": modes,
    }
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=1))
    tmp.replace(OUT)


if __name__ == "__main__":
    main()

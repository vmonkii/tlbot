#!/usr/bin/env python3
"""Fresh fixed-parameter backtest of the 13 trader/public setup models.

Uses the exact bt_* functions and saved best parameters from desk research
E/F/G, on the expanded /tmp/mega_cache universe (20 futures, 10 FX, 10 crypto).
Each strategy accumulates real trades until it reaches 1,000 (or the data is
exhausted), then reports a 70/30 chronological train/test split of those 1,000
trades. Checkpoints after every mode and retries failed modes.
"""
from __future__ import annotations

import json
import math
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np

import research_desk_e as E
import research_desk_f as F
import research_desk_g as G

MEGA = Path("/tmp/mega_cache")
OUT = ROOT / "data" / "mega_backtest_trader.json"
RESULTS = ROOT / "data" / "desk_research_results.json"
TARGET = 1000

MAPPING = {
    "doyle_supply_demand": "zone_supply_demand_tap",
    "doyle_mmxm": "trend_ema_retest_2r",
    "pb_patty_swing": "premarket_sweep_reclaim",
    "blake_mechanical_model": "range40_sweep_reclaim",
    "powell_10am_po3": "open_ten_sweep_reclaim",
    "powell_rejection_block": "ny_rejection_wick_block",
    "aval_ote_session": "ote_session_retrace",
    "aval_ath_pullback": "high_pullback_continuation",
    "mentfx_ici": "impulse_correction_breakout",
    "ntg_trendline_breakout": "three_touch_trendline_break",
    "ntg_50ema_trend": "ema50_cross_trend",
    "jakeryann_range_reversion": "ny_range_failed_break",
    "andre_diaz_imbalance": "imbalance_retracement",
}

# Liquid, diversified ordering: index/metals/energy futures, crypto majors, FX majors, then the rest.
PRIORITY = [
    "NQ_F", "ES_F", "GC_F", "CL_F", "YM_F", "RTY_F",
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT",
    "EURUSD_X", "GBPUSD_X", "USDJPY_X", "AUDUSD_X", "USDCAD_X", "NZDUSD_X",
    "USDCHF_X", "EURJPY_X", "GBPJPY_X", "EURGBP_X",
    "SI_F", "HG_F", "NG_F", "ZB_F", "ZN_F", "6B_F", "6E_F", "6J_F", "BZ_F",
]


def datasets_for(tf: str) -> list[str]:
    files = sorted(MEGA.glob(f"*_{tf}.json"))
    names = [p.name[:-5] for p in files]
    rank = {s: i for i, s in enumerate(PRIORITY)}
    names.sort(key=lambda n: (rank.get(n[: -len(tf) - 1], 999), n))
    return names


def metrics(rows: list[float], max_dd: bool = True) -> dict:
    if not rows:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    r = np.asarray(rows, dtype=float)
    wins = r[r > 0]
    losses = r[r <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    pf = gw / gl if gl > 0 else (999.0 if gw > 0 else 0.0)
    eq = np.cumsum(r)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq)) if max_dd else 0.0
    return {
        "trades": int(len(r)),
        "win_rate": round(100.0 * len(wins) / len(r), 2),
        "expectancy": round(float(r.mean()), 4),
        "profit_factor": round(pf, 3),
        "total_r": round(float(r.sum()), 2),
        "max_dd": round(dd, 2),
        "avg_win": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 3) if len(losses) else 0.0,
    }


def clear_caches() -> None:
    if hasattr(E, "_BARS"):
        E._BARS.clear()
    if hasattr(E, "_PREP"):
        E._PREP.clear()
    if hasattr(F, "_DATA"):
        F._DATA.clear()


def evaluate_one(old: str, fn, params: dict, tf: str) -> dict:
    names = datasets_for(tf)
    collected: list[dict] = []
    datasets_used: list[str] = []
    pos_ds = 0
    failed: list[str] = []
    for name in names:
        try:
            clear_caches()
            per_ds = fn([name], dict(params))
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        trades = (per_ds or {}).get(name) or []
        if not trades:
            continue
        trades_sorted = sorted(trades, key=lambda t: (t.get("entry_t", 0), t.get("exit_t", 0)))
        collected.extend(trades_sorted)
        if len(trades_sorted) >= 2:
            ds_r = sum(float(t["r"]) for t in trades_sorted)
            datasets_used.append(name)
            if ds_r > 0:
                pos_ds += 1
        if len(collected) >= TARGET:
            break
    clear_caches()
    raw_count = len(collected)
    if not collected:
        raise RuntimeError(f"no trades produced for {old} on {tf} ({len(failed)} dataset errors)")
    collected.sort(key=lambda t: (t.get("entry_t", 0), t.get("exit_t", 0)))
    target_met = raw_count >= TARGET
    if target_met:
        collected = collected[:TARGET]
    rs = [float(t["r"]) for t in collected]
    split = int(len(rs) * 0.7)
    m = metrics(rs)
    m["train"] = metrics(rs[:split])
    m["test"] = metrics(rs[split:])
    m["positive_datasets_pct"] = round(100.0 * pos_ds / max(1, len(datasets_used)), 1)
    m["datasets"] = len(datasets_used)
    m["target_met"] = bool(target_met)
    m["universe"] = "expanded: 20 US futures + 10 FX + 10 crypto (Yahoo/Binance), net of modeled fees"
    m["datasets_used"] = datasets_used
    m["params"] = params
    m["source_family"] = old
    notes = []
    if not target_met:
        notes.append(f"available data produced {raw_count} trades (<{TARGET})")
    if failed:
        notes.append(f"{len(failed)} dataset errors: " + "; ".join(failed[:3]))
    notes.append("fixed parameters from desk_research_results.json; 1,000 trades capped from liquid-symbol scan; 70/30 split by trade order")
    m["note"] = " | ".join(notes)
    return m


def load_state() -> dict:
    if OUT.is_file():
        try:
            d = json.loads(OUT.read_text())
            if isinstance(d, dict) and isinstance(d.get("modes"), dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {"generated_at": None, "target_trades": TARGET, "modes": {}}


def save_state(state: dict) -> None:
    state["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    state["target_trades"] = TARGET
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(state, indent=1))


def main() -> None:
    for mod in (E, F, G):
        if hasattr(mod, "CACHE_DIRS"):
            if str(MEGA) not in [str(p) for p in mod.CACHE_DIRS]:
                mod.CACHE_DIRS.insert(0, MEGA)
    res_fams = json.loads(RESULTS.read_text())["families"]
    mods = {"old": E, "old2": F, "old3": G}
    fam_lookup = {}
    for old in MAPPING:
        if old in E.FAMILIES:
            fam_lookup[old] = (E, E.FAMILIES[old]["fn"], res_fams[old]["timeframe"], res_fams[old]["params"])
        elif old in F.FAMILIES:
            fam_lookup[old] = (F, F.FAMILIES[old]["fn"], res_fams[old]["timeframe"], res_fams[old]["params"])
        elif old in G.FAMILIES:
            fam_lookup[old] = (G, G.FAMILIES[old]["fn"], res_fams[old]["timeframe"], res_fams[old]["params"])
        else:
            raise SystemExit(f"missing family {old}")

    state = load_state()
    state["target_trades"] = TARGET
    for old, new in MAPPING.items():
        if new in state["modes"] and state["modes"][new].get("trades", 0) > 0:
            print(f"skip cached {new}", flush=True)
            continue
        mod, fn, tf, params = fam_lookup[old]
        print(f"run {old} -> {new} tf={tf} ...", flush=True)
        last_err = None
        for attempt in range(1, 4):
            try:
                t0 = time.time()
                m = evaluate_one(old, fn, params, tf)
                state["modes"][new] = m
                save_state(state)
                print(f"  OK {new}: {m['trades']} trades PF={m['profit_factor']} WR={m['win_rate']} "
                      f"trainPF={m['train']['profit_factor']} testPF={m['test']['profit_factor']} "
                      f"target_met={m['target_met']} ({time.time()-t0:.1f}s)", flush=True)
                last_err = None
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                print(f"  attempt {attempt} failed {new}: {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
                time.sleep(2.0 * attempt)
        if last_err is not None:
            print(f"  FAILED {new} after retries: {last_err}", flush=True)
    save_state(state)
    print("saved", OUT, "modes", len(state["modes"]), flush=True)


if __name__ == "__main__":
    main()

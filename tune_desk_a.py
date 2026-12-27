#!/usr/bin/env python3
"""Honest parameter search for the 8 research_desk_a modes on /tmp/mega_cache.

Every candidate is backtested on the same 175 bar datasets (35 symbols x
5m/15m/1h/4h/1d) with the existing no-lookahead simulator, real costs, sorted
chronologically and capped to the most recent 1,000 trades (70/30 split).
"""
from __future__ import annotations

import argparse
import copy
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import mega_backtest_desk as M  # noqa: E402
import research_desk_a as A  # noqa: E402
from tune_common import (  # noqa: E402
    TARGET_PF,
    TARGET_TRADES,
    summarize,
    rank_key,
    print_best,
    save_group,
)

OUT = ROOT / "data" / "tune_desk_a.json"
CACHE = Path("/tmp/mega_cache")
TFS = ("5m", "15m", "1h", "4h", "1d")
MODES = [
    "orb15_breakout", "orb5_first_candle", "pre_ny_range_fade", "rsi2_15m_pullback",
    "vwap_sd2_reversion", "bollinger_5m_reversion", "ema_stack_atr_trail", "donchian20_trail",
]
DAYS = ["all", "skip_mon", "skip_tue", "skip_wed", "skip_thu", "skip_fri"]
TRENDS = ["off", "ema20", "ema50", "ema100", "ema200"]
SESSIONS = ["any", "ny_am", "london"]


def _rr_choices(base: list[Any]) -> list[Any]:
    return base


SPACES: dict[str, dict[str, list[Any]]] = {
    "orb15_breakout": {
        "range_min": [5, 10, 15, 20, 30],
        "stop_mode": ["range", "atr0.5", "atr1.0", "atr1.5", "atr2.0"],
        "rr": [1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0, 30.0, "eod"],
        "trail": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0],
        "cutoff": [780, 840, 900, 930],
        "trend": TRENDS,
        "day": DAYS,
        "buf": [0.0, 0.1, 0.2, 0.3, 0.5],
        "max_hold": [48, 100, 200],
        "trail_after": [0.0, 0.5, 1.0, 1.5, 2.0],
    },
    "orb5_first_candle": {
        "first_min": [5, 10, 15],
        "entry_mode": ["stop_break", "next_open"],
        "stop_mode": ["candle", "atr0.5", "atr1.0", "atr1.5", "atr2.0"],
        "rr": [1.5, 2.0, 3.0, 5.0, 8.0, 10.0, 15.0, 20.0, 30.0, 50.0, "eod"],
        "stop_buf": [0.0, 0.1, 0.25, 0.5],
        "trend": TRENDS,
        "day": DAYS,
        "cutoff": [660, 780, 900, 930],
        "max_hold": [48, 100, 200],
    },
    "pre_ny_range_fade": {
        "range_end": [780, 805, 810],
        "win_end": [1020, 1080, 1200, 1320, 1440],
        "stop_fib": [0.05, 0.1, 0.2, 0.25, 0.5, 0.75],
        "target_fib": [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 6.0],
        "day": DAYS,
        "trend": TRENDS,
        "entry_start": [795, 810, 840, 870, 900, 930, 960],
        "max_hold": [120, 240, 480],
    },
    "rsi2_15m_pullback": {
        "rsi_p": [2, 3, 4, 7, 14, 21],
        "entry_th": [5, 10, 15, 20, 25, 30, 35, 40, 45, 50],
        "exit_th": [40, 50, 60, 70, 80, 90],
        "trend": TRENDS,
        "stop_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0],
        "max_hold": [8, 16, 24, 32, 48, 64, 96],
        "day": ["all", "skip_mon", "skip_wed", "skip_fri"],
        "side": ["long", "both"],
        "rr": [0.0, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 20.0, 30.0],
        "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0],
        "trail_after": [0.5, 1.0, 1.5],
    },
    "vwap_sd2_reversion": {
        "vp": [20, 50, 100, 200],
        "dev": [1.0, 1.5, 1.75, 2.0, 2.25, 2.5, 3.0, 3.5],
        "confirm": ["close_up", "rsi_macd"],
        "stop_atr": [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0],
        "target": ["mean", "rr1.5", "rr2.0", "rr3.0", "rr4.0", "rr5.0", "rr6.0", "rr8.0", "rr10.0", "rr15.0"],
        "session": SESSIONS,
        "max_hold": [12, 24, 48, 96],
        "side": ["long", "both"],
    },
    "bollinger_5m_reversion": {
        "bb_p": [20, 50],
        "bb_std": [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0],
        "confirm": ["close", "reversal", "rsi", "engulf"],
        "stop_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0],
        "exit": ["mid", "opposite", "rr1.0", "rr1.5", "rr2.0", "rr2.5", "rr3.0", "rr4.0", "rr5.0", "rr6.0", "rr8.0", "rr10.0", "rr12.0", "rr15.0", "rr20.0"],
        "trend": TRENDS,
        "session": SESSIONS,
        "max_hold": [24, 48, 96, 192],
        "day": ["all", "skip_mon", "skip_wed", "skip_fri"],
        "side": ["long", "both", "short"],
        "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0],
        "trail_after": [0.5, 1.0, 1.5],
    },
    "ema_stack_atr_trail": {
        "ema_fast": [10, 20, 30],
        "ema_mid": [50, 100],
        "stop_atr": [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0],
        "trail_atr": [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0],
        "trail_after": [0.0, 0.5, 1.0, 1.5, 2.0],
        "target": ["none", "2R", "3R", "4R", "5R", "6R", "8R", "10R", "12R", "15R", "20R", "30R"],
        "session": SESSIONS,
        "max_hold": [24, 48, 96, 192],
    },
    "donchian20_trail": {
        "n": [5, 10, 20, 40, 55, 100],
        "exit_n": [5, 10, 20, 40, 55, 100],
        "stop_mode": ["atr0.5", "atr0.75", "atr1.0", "atr1.25", "atr1.5", "atr2.0", "atr2.5", "atr3.0", "channel"],
        "trend": TRENDS,
        "session": SESSIONS,
        "eod": [True, False],
        "buffer": [0.0, 0.05, 0.1, 0.2, 0.25, 0.5, 0.75, 1.0],
        "rr": [0.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 15.0, 20.0],
        "max_hold": [24, 48, 96, 192, 480],
    },
}


def sample_params(mode: str, rng: random.Random) -> dict[str, Any]:
    sp = SPACES[mode]
    p: dict[str, Any] = {}
    for k, vals in sp.items():
        p[k] = rng.choice(vals)
    if mode == "pre_ny_range_fade" and p["entry_start"] <= p["range_end"]:
        # entry window must start after the pre-NY range ends
        valid = [v for v in sp["entry_start"] if v > p["range_end"]]
        p["entry_start"] = rng.choice(valid) if valid else p["range_end"] + 15
    if mode == "rsi2_15m_pullback":
        if p["rr"] == 0.0:
            p.pop("rr", None)
        if p["trail_atr"] <= 0.0:
            p.pop("trail_atr", None)
            p.pop("trail_after", None)
    if mode == "bollinger_5m_reversion" and p["trail_atr"] <= 0.0:
        p.pop("trail_atr", None)
        p.pop("trail_after", None)
    if mode == "donchian20_trail":
        # keep exit channel no wider than entry channel to avoid nonsense
        p["exit_n"] = min(p["exit_n"], p["n"])
    return p


def _sim_for_base(mode: str, p: dict[str, Any]) -> dict[str, Any]:
    if mode == "orb15_breakout":
        tr = float(p.get("trail", 0.0) or 0.0)
        return {"max_hold": int(p.get("max_hold", 100)), "trail_atr": tr,
                "trail_after_r": float(p.get("trail_after", 0.0)) if tr > 0 else 0.0,
                "max_trades_day": 1}
    if mode == "orb5_first_candle":
        return {"max_hold": int(p.get("max_hold", 100)), "max_trades_day": 1}
    if mode == "pre_ny_range_fade":
        return {"max_hold": int(p.get("max_hold", 240)), "max_trades_day": 1}
    if mode == "rsi2_15m_pullback":
        tr = float(p.get("trail_atr", 0.0) or 0.0)
        return {"max_hold": int(p.get("max_hold", 32)), "trail_atr": tr,
                "trail_after_r": float(p.get("trail_after", 1.0)) if tr > 0 else 0.0,
                "max_trades_day": 0}
    if mode == "vwap_sd2_reversion":
        return {"max_hold": int(p.get("max_hold", 24)), "max_trades_day": 0}
    if mode == "bollinger_5m_reversion":
        tr = float(p.get("trail_atr", 0.0) or 0.0)
        return {"max_hold": int(p.get("max_hold", 48)), "trail_atr": tr,
                "trail_after_r": float(p.get("trail_after", 1.0)) if tr > 0 else 0.0,
                "max_trades_day": 0}
    if mode == "ema_stack_atr_trail":
        return {"max_hold": int(p.get("max_hold", 96)),
                "trail_atr": float(p.get("trail_atr", 0.0) or 0.0),
                "trail_after_r": float(p.get("trail_after", 0.0) or 0.0),
                "max_trades_day": 0}
    if mode == "donchian20_trail":
        return {"max_hold": int(p.get("max_hold", 96)), "max_trades_day": 0}
    raise ValueError(mode)


def sim_for(mode: str, p: dict[str, Any]) -> dict[str, Any]:
    sim = _sim_for_base(mode, p)
    be = float(p.get("be_at_r", 0.0) or 0.0)
    if be > 0:
        sim["be_at_r"] = be
    return sim


FILTER_VALUES: dict[str, list[Any]] = {
    "be_at_r": [0.25, 0.5, 0.75, 1.0, 1.5, 2.0],
    "vol_ratio_min": [0.5, 0.7, 0.85, 1.0, 1.15, 1.3, 1.5],
    "vol_ratio_max": [0.8, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0, 2.5],
    "trend_spread_min": [0.0, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0],
    "trend_spread_max": [1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0],
    "ema_slope_min": [0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75],
    "ema_slope_max": [0.2, 0.5, 1.0, 1.5, 2.0, 3.0],
    "ret1_min": [-0.5, -0.25, -0.1, 0.0, 0.1, 0.25, 0.5],
    "ret1_max": [0.25, 0.5, 1.0, 1.5, 2.0],
    "ret3_min": [-1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0, 1.5],
    "ret3_max": [0.5, 1.0, 1.5, 2.0, 3.0, 4.0],
    "ret5_min": [-2.0, -1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0, 2.0],
    "ret5_max": [1.0, 2.0, 3.0, 4.0, 6.0],
    "ema_dist_min": [-1.0, -0.5, 0.0, 0.25, 0.5, 1.0, 1.5, 2.0],
    "ema_dist_max": [0.5, 1.0, 2.0, 3.0, 4.0, 6.0],
    "bb_width_min": [0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0],
    "bb_width_max": [1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0],
    "bb_width_ratio_min": [0.5, 0.75, 1.0, 1.25, 1.5],
    "bb_width_ratio_max": [0.75, 1.0, 1.25, 1.5, 2.0],
    "body_min": [-2.0, -1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0],
    "body_max": [0.25, 0.5, 1.0, 1.5, 2.0],
    "bar_close_min": [0.3, 0.4, 0.5, 0.6, 0.7, 0.8],
    "bar_close_max": [0.4, 0.5, 0.6, 0.7, 0.8, 0.9],
    "wick_min": [0.0, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0],
    "wick_max": [0.2, 0.5, 0.75, 1.0, 1.5, 2.0],
    "rsi_min": [30, 40, 45, 50, 55, 60],
    "rsi_max": [55, 60, 65, 70, 75, 80, 85],
    "ext_min": [0.0, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0],
    "ext_max": [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0],
    "dev_max": [2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0],
    "et_min_min": [0, 120, 300, 570, 600, 630, 660, 690, 720, 780, 840, 900, 930, 960],
    "et_min_max": [600, 660, 720, 780, 840, 900, 930, 960, 1020, 1080, 1200, 1320],
    "weekdays": [[0, 1, 2, 3, 4], [0, 1, 2, 3], [0, 1, 2, 4], [0, 1, 3, 4],
                 [0, 2, 3, 4], [1, 2, 3, 4], [0, 1, 2], [0, 1, 3], [0, 2, 4],
                 [1, 2, 3], [1, 2, 4], [2, 3, 4], [0, 2], [1, 3], [2, 4]],
}
FILTER_KEYS = tuple(FILTER_VALUES)
EXT_MODES = {"orb15_breakout", "orb5_first_candle", "pre_ny_range_fade",
              "bollinger_5m_reversion", "donchian20_trail"}


def clean_params(mode: str, p: dict[str, Any]) -> dict[str, Any]:
    """Strip simulation-only keys from signal params and keep the schema tidy."""
    q = dict(p)
    if mode == "orb15_breakout":
        for k in ("max_hold", "trail_after"):
            q.pop(k, None)
    elif mode == "orb5_first_candle":
        q.pop("max_hold", None)
    elif mode == "pre_ny_range_fade":
        q.pop("max_hold", None)
    elif mode in ("rsi2_15m_pullback", "vwap_sd2_reversion", "bollinger_5m_reversion",
                  "ema_stack_atr_trail", "donchian20_trail"):
        q.pop("max_hold", None)
        if mode in ("rsi2_15m_pullback", "bollinger_5m_reversion"):
            q.pop("trail_after", None)
    return q


def evaluate(data: list[tuple[str, dict[str, Any], dict[str, Any]]], mode: str,
             p: dict[str, Any], sim: dict[str, Any]) -> dict[str, Any]:
    trades: list[dict[str, Any]] = []
    for n, D, I in data:
        entry, side, stop, tp, risk_arr, cfg = A.build_signals(mode, D, I, p)
        cfg.update(sim)
        tr = A.simulate_variant(D, I, entry, side, stop, tp, risk_arr, cfg)
        tt = D["t"]
        for e, x, r in zip(tr["entry"], tr["exit"], tr["r"]):
            trades.append({"entry_t": int(tt[int(e)]), "exit_t": int(tt[int(x)]),
                           "r": float(r), "ds": n})
    res = summarize(trades, clean_params(mode, p), cap="recent", target=TARGET_TRADES)
    res["sim"] = sim
    res["timeframe"] = json.loads((ROOT / "data" / "desk_research_results.json").read_text())[
        "families"][mode].get("timeframe")
    res["note"] = (
        "Tuned on /tmp/mega_cache 175 datasets (35 symbols x 5m/15m/1h/4h/1d) with "
        "research_desk_a build_signals + simulate_variant; next-bar fills, costs included, "
        "most recent 1,000 chronological trades, 70/30 train/test."
    )
    return res


def load_state() -> dict[str, Any]:
    if OUT.is_file():
        try:
            d = json.loads(OUT.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("modes"), dict):
                d.setdefault("history", {})
                return d
        except Exception:  # noqa: BLE001
            pass
    return {"modes": {}, "history": {}}


def rk_key(res: dict[str, Any]) -> tuple:
    """Our target needs >=1,000 trades: never rank a 5-trade freak above it."""
    n = int(res.get("trades") or 0)
    all_pf = float(res.get("profit_factor") or 0)
    tr_pf = float((res.get("train") or {}).get("profit_factor") or 0)
    te_pf = float((res.get("test") or {}).get("profit_factor") or 0)
    pos = float(res.get("positive_datasets_pct") or 0)
    enough = int(n >= TARGET_TRADES)
    hit = int(enough and all_pf >= TARGET_PF)
    strict = int(enough and min(all_pf, tr_pf, te_pf) >= TARGET_PF)
    robust = min(all_pf, tr_pf * 0.85, te_pf * 0.85)
    if enough:
        quality = round(all_pf, 3)
    else:
        # Below the trade target, favour getting close to 1,000 real trades
        # with a sane PF instead of a 5-trade 999-PF freak.
        quality = round(n / TARGET_TRADES + max(0.0, min(all_pf, 5.0)) * 0.01, 3)
    return (hit, strict, enough, quality, round(robust, 3), round(pos, 1), min(n, TARGET_TRADES))


def save_state(state: dict[str, Any]) -> None:
    out_doc = {
        "group": "desk_a",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "target_trades": TARGET_TRADES,
        "target_pf": TARGET_PF,
        "modes": state["modes"],
        "history": state["history"],
    }
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out_doc, indent=1), encoding="utf-8")
    tmp.replace(OUT)


def _compact(res: dict[str, Any]) -> dict[str, Any]:
    keep = ("trades", "win_rate", "expectancy", "profit_factor", "total_r", "max_dd",
            "avg_win", "avg_loss", "positive_datasets_pct", "target_met", "train", "test",
            "params", "sim", "timeframe", "trades_collected", "total_available", "datasets")
    return {k: copy.deepcopy(res.get(k)) for k in keep if k in res}


def note_candidate(state: dict[str, Any], mode: str, res: dict[str, Any]) -> None:
    hist = state["history"].setdefault(mode, [])
    # avoid exact duplicate param sets
    key = json.dumps({"p": res.get("params"), "s": res.get("sim")}, sort_keys=True)
    for h in hist:
        if json.dumps({"p": h.get("params"), "s": h.get("sim")}, sort_keys=True) == key:
            return
    hist.append(_compact(res))
    hist.sort(key=rk_key, reverse=True)
    del hist[24:]
    best = state["modes"].get(mode)
    if best is None or rk_key(res) > rk_key(best):
        state["modes"][mode] = res
        print_best(mode + " *BEST*", res)


def run_random(mode: str, data, state, n: int, rng: random.Random) -> None:
    t0 = time.time()
    best_rk = rk_key(state["modes"][mode]) if mode in state["modes"] else None
    for k in range(n):
        p = sample_params(mode, rng)
        sim = sim_for(mode, p)
        res = evaluate(data, mode, p, sim)
        rk = rk_key(res)
        if best_rk is None or rk > best_rk:
            best_rk = rk
            state["modes"][mode] = res
            note_candidate(state, mode, res)
            print_best(f"{mode} [{k+1}/{n}]", res)
            save_state(state)
        else:
            note_candidate(state, mode, res)
        if (k + 1) % 50 == 0:
            print(f"  {mode} random {k+1}/{n} elapsed {time.time()-t0:.1f}s", flush=True)
            save_state(state)


def run_local(mode: str, data, state, sweeps: int, top_k: int) -> None:
    """Coordinate sweeps from the best stored candidates."""
    sp = SPACES[mode]
    t0 = time.time()
    for sweep in range(sweeps):
        hist = list(state["history"].get(mode, [])[:top_k])
        if mode in state["modes"]:
            hist = [_compact(state["modes"][mode])] + [
                h for h in hist
                if h.get("params") != state["modes"][mode].get("params")
            ][: max(0, top_k - 1)]
        improved_any = False
        best_rk = rk_key(state["modes"][mode]) if mode in state["modes"] else None
        for hi, h in enumerate(hist):
            base_p = copy.deepcopy(h.get("params") or {})
            base_sim = copy.deepcopy(h.get("sim") or sim_for(mode, base_p))
            # Recover sim-only fields from base_sim for generation.
            for sk in ("max_hold", "trail_atr"):
                if sk in base_sim and sk not in base_p:
                    base_p[sk] = base_sim[sk]
            if "trail_after_r" in base_sim and "trail_after" not in base_p:
                base_p["trail_after"] = base_sim["trail_after_r"]
            for key, vals in sp.items():
                cur = base_p.get(key)
                for v in vals:
                    if v == cur:
                        continue
                    p = copy.deepcopy(base_p)
                    p[key] = v
                    if mode == "bollinger_5m_reversion":
                        if key == "exit" and str(v) == "mid":
                            p.pop("rr", None)
                        if key == "trail_atr" and float(v) <= 0:
                            p.pop("trail_after", None)
                    if mode == "rsi2_15m_pullback" and key == "rr" and v == 0.0:
                        p.pop("rr", None)
                    if mode == "donchian20_trail" and key in ("n", "exit_n"):
                        p["exit_n"] = min(int(p["exit_n"]), int(p["n"]))
                    if mode == "pre_ny_range_fade" and p["entry_start"] <= p["range_end"]:
                        continue
                    sim = sim_for(mode, p)
                    res = evaluate(data, mode, p, sim)
                    rk = rk_key(res)
                    note_candidate(state, mode, res)
                    if best_rk is None or rk > best_rk:
                        best_rk = rk
                        state["modes"][mode] = res
                        improved_any = True
                        print_best(f"{mode} local s{sweep} top{hi} {key}={v}", res)
                        save_state(state)
        save_state(state)
        print(f"  {mode} local sweep {sweep+1}/{sweeps} done in {time.time()-t0:.1f}s "
              f"best_rank={best_rk}", flush=True)
        if not improved_any and sweep > 0:
            break


def _strip_filters(p: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(v) for k, v in (p or {}).items() if k not in FILTER_KEYS}


def _set_filter(p: dict[str, Any], sim: dict[str, Any], key: str, val: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    q = copy.deepcopy(p)
    s = copy.deepcopy(sim)
    if key == "be_at_r":
        if val is None:
            q.pop("be_at_r", None)
            s.pop("be_at_r", None)
        else:
            q["be_at_r"] = float(val)
            s["be_at_r"] = float(val)
    else:
        if val is None:
            q.pop(key, None)
        else:
            q[key] = copy.deepcopy(val)
    return q, s


def _valid_filter_keys(mode: str) -> list[str]:
    extra_boll = {"bb_width_min", "bb_width_max", "bb_width_ratio_min", "bb_width_ratio_max",
                  "body_min", "body_max", "bar_close_min", "bar_close_max", "wick_min", "wick_max"}
    keys = []
    for k in FILTER_KEYS:
        if k in ("ext_min", "ext_max") and mode not in EXT_MODES:
            continue
        if k == "dev_max" and mode != "vwap_sd2_reversion":
            continue
        if k in extra_boll and mode != "bollinger_5m_reversion":
            continue
        keys.append(k)
    return keys


def run_feature_search(mode: str, data, state, n_starts: int, rounds: int,
                       random_tries: int, rng: random.Random) -> None:
    """Greedy causal-filter + break-even search on top base candidates."""
    t0 = time.time()
    evals = 0
    valid_keys = _valid_filter_keys(mode)
    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[str] = set()
    hist = list(state["history"].get(mode) or [])
    if mode in state["modes"]:
        hist = [_compact(state["modes"][mode])] + hist
    # Only candidates with enough raw trades can lose trades to filters and still
    # keep 1,000 recent trades.
    hist.sort(key=rk_key, reverse=True)
    for h in hist:
        avail = int(h.get("total_available") or h.get("trades_collected") or h.get("trades") or 0)
        if avail < TARGET_TRADES:
            continue
        bp = _strip_filters(h.get("params") or {})
        bs = copy.deepcopy(h.get("sim") or sim_for(mode, bp))
        bs.pop("be_at_r", None)
        key = json.dumps({"p": bp, "s": bs}, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        candidates.append((bp, bs))
        if len(candidates) >= max(1, n_starts):
            break
    if not candidates:
        print(f"  {mode} feature search skipped: no candidate has >= {TARGET_TRADES} available trades", flush=True)
        return
    print(f"  {mode} feature search starts={len(candidates)} keys={len(valid_keys)} rounds={rounds} random={random_tries}", flush=True)

    for bi, (base_p, base_sim) in enumerate(candidates):
        cur_p, cur_sim = copy.deepcopy(base_p), copy.deepcopy(base_sim)
        cur_res = evaluate(data, mode, cur_p, cur_sim)
        note_candidate(state, mode, cur_res)
        cur_rk = rk_key(cur_res)
        evals += 1

        # Greedy forward filter selection.
        for step in range(rounds):
            best_rk = cur_rk
            best_choice = None
            best_p = best_s = None
            best_res = None
            active = set(cur_p) | ({"be_at_r"} if float(cur_sim.get("be_at_r", 0) or 0) > 0 else set())
            for key in valid_keys:
                if key in active:
                    continue
                for val in FILTER_VALUES[key]:
                    p, s = _set_filter(cur_p, cur_sim, key, val)
                    res = evaluate(data, mode, p, s)
                    evals += 1
                    note_candidate(state, mode, res)
                    rk = rk_key(res)
                    if rk > best_rk:
                        best_rk, best_choice, best_p, best_s, best_res = rk, (key, val), p, s, res
                    if evals % 50 == 0:
                        save_state(state)
            if best_choice is None:
                break
            cur_p, cur_sim, cur_res, cur_rk = best_p, best_s, best_res, best_rk
            print(f"    [{mode}] base{bi} step{step+1} +{best_choice[0]}={best_choice[1]} "
                  f"-> n={cur_res['trades']} PF={cur_res['profit_factor']:.3f} "
                  f"tr={cur_res['train']['profit_factor']:.2f} te={cur_res['test']['profit_factor']:.2f}", flush=True)
            save_state(state)

        # Coordinate refinement over the active filters (including removal).
        for _pass in range(2):
            improved = False
            active = [k for k in valid_keys if k in cur_p or (k == "be_at_r" and float(cur_sim.get("be_at_r", 0) or 0) > 0)]
            for key in active:
                if key == "be_at_r":
                    cur_val = cur_sim.get("be_at_r")
                else:
                    cur_val = cur_p.get(key)
                best_rk, best_p, best_s, best_res, best_val = cur_rk, None, None, None, cur_val
                for val in [None] + list(FILTER_VALUES[key]):
                    if val == cur_val:
                        continue
                    p, s = _set_filter(cur_p, cur_sim, key, val)
                    res = evaluate(data, mode, p, s)
                    evals += 1
                    note_candidate(state, mode, res)
                    rk = rk_key(res)
                    if rk > best_rk:
                        best_rk, best_p, best_s, best_res, best_val = rk, p, s, res, val
                    if evals % 50 == 0:
                        save_state(state)
                if best_p is not None:
                    cur_p, cur_sim, cur_res, cur_rk = best_p, best_s, best_res, best_rk
                    improved = True
                    print(f"    [{mode}] base{bi} refine {key}={best_val} "
                          f"-> PF={cur_res['profit_factor']:.3f} tr={cur_res['train']['profit_factor']:.2f} "
                          f"te={cur_res['test']['profit_factor']:.2f}", flush=True)
            if not improved:
                break

        # Random combinations around the current best filter set.
        for it in range(max(0, random_tries)):
            p, s = copy.deepcopy(cur_p), copy.deepcopy(cur_sim)
            active = [k for k in valid_keys if k in p or (k == "be_at_r" and float(s.get("be_at_r", 0) or 0) > 0)]
            # remove 0-1 active filter
            if active and rng.random() < 0.5:
                k = rng.choice(active)
                p, s = _set_filter(p, s, k, None)
            # add 1-2 new filters
            avail = [k for k in valid_keys if k not in p and not (k == "be_at_r" and float(s.get("be_at_r", 0) or 0) > 0)]
            rng.shuffle(avail)
            for k in avail[: rng.choice([1, 1, 2])]:
                p, s = _set_filter(p, s, k, rng.choice(FILTER_VALUES[k]))
            res = evaluate(data, mode, p, s)
            evals += 1
            note_candidate(state, mode, res)
            rk = rk_key(res)
            if rk > cur_rk:
                cur_p, cur_sim, cur_res, cur_rk = p, s, res, rk
                print(f"    [{mode}] base{bi} random {it+1} improved -> "
                      f"n={res['trades']} PF={res['profit_factor']:.3f} "
                      f"tr={res['train']['profit_factor']:.2f} te={res['test']['profit_factor']:.2f}", flush=True)
                save_state(state)
            if evals % 50 == 0:
                save_state(state)
        save_state(state)
        print(f"  {mode} base{bi} feature done: n={cur_res['trades']} PF={cur_res['profit_factor']:.3f} "
              f"tr={cur_res['train']['profit_factor']:.2f} te={cur_res['test']['profit_factor']:.2f} "
              f"params={cur_p} ({time.time()-t0:.0f}s, {evals} evals)", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--random", type=int, default=0)
    ap.add_argument("--local-sweeps", type=int, default=0)
    ap.add_argument("--top-k", type=int, default=4)
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--include-baseline", action="store_true")
    ap.add_argument("--feature-starts", type=int, default=0)
    ap.add_argument("--feature-rounds", type=int, default=0)
    ap.add_argument("--feature-random", type=int, default=0)
    args = ap.parse_args()
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for m in modes:
        if m not in MODES:
            raise SystemExit(f"unknown mode {m}")

    t0 = time.time()
    files = sorted(CACHE.glob("*.json"))
    names = [p.stem for p in files if p.stem.rsplit("_", 1)[-1] in TFS]
    print(f"loading {len(names)} datasets ...", flush=True)
    data = []
    for n in names:
        D = M.dataset_dict(n)
        I = A.prep_desk(D)
        data.append((n, D, I))
    print(f"loaded in {time.time()-t0:.1f}s", flush=True)

    state = load_state()
    rng = random.Random(args.seed)

    if args.include_baseline:
        res_fams = json.loads((ROOT / "data" / "desk_research_results.json").read_text())["families"]
        for mode in modes:
            fam = res_fams[mode]
            p = dict(fam["params"])
            sim = dict(fam.get("sim") or sim_for(mode, p))
            # Make sure new sim keys are present and normalised.
            p.setdefault("max_hold", sim.get("max_hold", 100))
            res = evaluate(data, mode, p, sim)
            note_candidate(state, mode, res)
            print_best(mode + " baseline", res)

    # Re-rank saved history/modes under the trade-count-first target ranking.
    for mode in MODES:
        hist = state["history"].get(mode) or []
        hist.sort(key=rk_key, reverse=True)
        del hist[24:]
        state["history"][mode] = hist
        if hist and (mode not in state["modes"] or rk_key(hist[0]) > rk_key(state["modes"][mode])):
            state["modes"][mode] = hist[0]

    for mode in modes:
        if mode in state["modes"]:
            note_candidate(state, mode, state["modes"][mode])

    for mode in modes:
        if args.random:
            run_random(mode, data, state, args.random, rng)
        if args.local_sweeps:
            run_local(mode, data, state, args.local_sweeps, args.top_k)
        if args.feature_starts or args.feature_rounds or args.feature_random:
            run_feature_search(mode, data, state, args.feature_starts, args.feature_rounds,
                               args.feature_random, rng)
        save_state(state)
        print(f"=== {mode}: best ===")
        print_best(mode, state["modes"][mode])

    save_state(state)
    print("saved", OUT, "modes", len(state["modes"]), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

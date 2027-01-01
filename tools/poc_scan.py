#!/usr/bin/env python3
"""Scan POC-retest footprint entries (arm the POC, fill only on the touch).

The footprint bar stores the POC: the price with the most traded volume. A
POC-retest setup arms that POC when the flow bar closes and enters only when
price comes back to the level. This is the same rule the live POC watcher
(bot.poc_watch) executes, so the scan and the bot share one entry model.

Grid: footprint flow filters (delta ratio, stacked imbalance levels, POC
imbalance), side, NY entry window, EMA trend, volume filter, touch window,
stop in ATR, reward multiple and max hold. Chronological 50/25/25 train /
validation / test split on the signal bar; the best candidates are re-run on
the exact non-overlap engine in bot.orderflow.replay (entry_mode=poc_touch).

Usage:
  python tools/poc_scan.py --dir ../live_state/footprint_dukascopy --fp-lag 1
  python tools/poc_scan.py --dir ../live_state/footprint_nq --markets NAS100 --fp-lag 1
"""
from __future__ import annotations

import argparse
import heapq
import itertools
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
for p in (str(ROOT), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from bot import footprint as FP  # noqa: E402
from bot import lowtf  # noqa: E402
from bot import orderflow as OF  # noqa: E402
import sequence_scan as SS  # noqa: E402

HEAP_KEEP = 140
MIN_TOTAL = 12
MIN_TRAIN = 12
MIN_VAL = 6
MIN_TEST = 5
SEQ = itertools.count()

TOUCHES = (1, 2, 4, 8)
STOPS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)
RRS = (1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0)
HOLDS = (12, 24, 48, 72, 96)
EXITS = tuple({"stop_atr": m, "rr": r, "max_hold": h}
              for m in STOPS for r in RRS for h in HOLDS)
WINDOWS = ((0, 24), (8, 10), (9, 11), (18, 20), (22, 24), (0, 2))

BASES = tuple(
    {"fp_ratio": r, "fp_levels": k, "fp_poc": p}
    for r in (0.05, 0.10, 0.15)
    for k in (0, 1, 2, 3)
    for p in (0.0, 0.15)
)
FILTERS = tuple(
    {"trend": tr, "window": w, "vol_filter": vf, "delta_filter": "none",
     "side_mode": sm, "fp_filter": "none"}
    for tr in (0, 50, 200)
    for w in WINDOWS
    for vf in (0.0, 1.2)
    for sm in ("both", "long", "short")
)


def _push(heap, score, cand):
    if not math.isfinite(float(score)):
        return
    item = (float(score), next(SEQ), cand)
    if len(heap) < HEAP_KEEP:
        heapq.heappush(heap, item)
    elif item[0] > heap[0][0]:
        heapq.heapreplace(heap, item)


def _first_hit_from(J: np.ndarray, bars: np.ndarray, levels: np.ndarray,
                    cond: str, hmax: int) -> np.ndarray:
    """First bar offset (0..hmax-1) from J where bars <= or >= level; hmax if none."""
    idx = np.clip(J[:, None] + np.arange(hmax, dtype=np.int64)[None, :], 0, len(bars) - 1)
    vals = bars[idx]
    hit = (vals <= levels[:, None]) if cond == "le" else (vals >= levels[:, None])
    any_ = hit.any(axis=1)
    return np.where(any_, hit.argmax(axis=1), hmax).astype(np.int16)


def _outcomes(f: dict, cfrac: float, limit: int) -> dict:
    """Outcome matrices for every (side, touch) and all exits, over signal bars."""
    n = int(f["n"])
    o, h, l, c = f["o"], f["h"], f["l"], f["c"]
    atr = f["atr"][:limit]
    lvl = f["fp_poc"][:limit] if "fp_poc" in f else np.zeros(limit)
    has = f["fp_has"][:limit]
    close = c[:limit]
    hmax = max(HOLDS)
    keys = sorted({round(m * r, 9) for m in STOPS for r in RRS})
    e_count = len(EXITS)
    out: dict = {}
    for side in (1, -1):
        for touch in TOUCHES:
            valid = has & np.isfinite(lvl) & (lvl > 0)
            if side > 0:
                valid &= close > lvl
                win = np.lib.stride_tricks.sliding_window_view(l, touch)[1:limit + 1]
                hit = win <= lvl[:, None]
            else:
                valid &= close < lvl
                win = np.lib.stride_tricks.sliding_window_view(h, touch)[1:limit + 1]
                hit = win >= lvl[:, None]
            any_hit = hit.any(axis=1) & valid
            first = hit.argmax(axis=1)
            sig_i = np.arange(limit, dtype=np.int64)
            J_all = sig_i + 1 + first
            J_all = np.clip(J_all, 0, n - 1)
            E_all = np.where(side > 0, np.minimum(o[J_all], lvl), np.maximum(o[J_all], lvl))
            mat = np.zeros((e_count, limit), dtype=np.float32)
            v = np.flatnonzero(any_hit)
            if len(v) == 0:
                out[(side, touch)] = {"r": mat, "valid": any_hit}
                continue
            J = J_all[v]
            E = E_all[v].astype(float)
            a = atr[v].astype(float)
            stop_off: dict[float, np.ndarray] = {}
            for m in STOPS:
                risk = m * a
                lv = E - risk if side > 0 else E + risk
                stop_off[m] = _first_hit_from(J, l, lv, "le", hmax) if side > 0 \
                    else _first_hit_from(J, h, lv, "ge", hmax)
            tgt_off: dict[float, np.ndarray] = {}
            for k in keys:
                lv = E + k * a if side > 0 else E - k * a
                tgt_off[k] = _first_hit_from(J, h, lv, "ge", hmax) if side > 0 \
                    else _first_hit_from(J, l, lv, "le", hmax)
            for ei, ex in enumerate(EXITS):
                m, rr, hold = ex["stop_atr"], ex["rr"], ex["max_hold"]
                k = round(m * rr, 9)
                risk = m * a
                so = stop_off[m]
                to = tgt_off[k]
                stopped = (so <= to) & (so < hold)
                targeted = (to < so) & (to < hold)
                j_stop = np.clip(J + so, 0, n - 1)
                stop_lv = E - risk if side > 0 else E + risk
                stop_px = np.where(side > 0, np.minimum(stop_lv, o[j_stop]),
                                   np.maximum(stop_lv, o[j_stop]))
                tgt_lv = E + side * k * a
                j_time = np.clip(J + hold - 1, 0, n - 1)
                exit_px = np.where(stopped, stop_px, np.where(targeted, tgt_lv, c[j_time]))
                raw = side * (exit_px - E) / risk
                r = raw - cfrac * E / risk
                r = np.where(np.isfinite(r), r, 0.0)
                mat[ei, v] = r.astype(np.float32)
            out[(side, touch)] = {"r": mat, "valid": any_hit}
    return out


def _scan_file(market: str, interval: str, path: Path, fp_lag: int, cfrac: float,
               heaps: dict, counters: dict) -> dict | None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    bars = payload.get("bars") or payload
    if not isinstance(bars, list) or len(bars) < 500:
        print(f"  skip {market} {interval}: too few bars", flush=True)
        return None
    tf_sec = int({"1": 60, "5": 300, "15": 900}.get(interval, 300))
    parsed = OF._ordered(bars)
    if parsed is None:
        print(f"  skip {market} {interval}: bad bars", flush=True)
        return None
    raw_fp = FP.footprint_arrays(bars)
    fp = OF._lag_footprint(raw_fp, int(fp_lag)) if fp_lag > 0 else raw_fp
    f = OF.build_features(parsed, profile_days=(), footprint=fp)
    n = int(f["n"])
    limit = n - (max(TOUCHES) + 1 + max(HOLDS)) - 1
    if limit < 500:
        print(f"  skip {market} {interval}: too few scan bars ({n})", flush=True)
        return None
    started = time.time()
    outs = _outcomes(f, cfrac, limit)
    s1, s2 = int(limit * 0.50), int(limit * 0.75)
    val_days = max(1.0, (float(f["t"][min(s2 + limit - 1, n - 1)]) -
                         float(f["t"][s1])) / 86_400_000.0)
    e_count = len(EXITS)
    masks = 0
    for base in BASES:
        for flt in FILTERS:
            rule = {"kind": "of_fp_poc", **base, **flt, "tf": tf_sec}
            lm, sm = OF.signal_masks(rule, f, tf_sec)
            lb = np.flatnonzero(lm)
            sb = np.flatnonzero(sm)
            lb = lb[lb < limit]
            sb = sb[sb < limit]
            if len(lb) + len(sb) < MIN_TOTAL:
                continue
            rule_core = dict(rule)
            if fp_lag:
                rule_core["fp_lag"] = int(fp_lag)
            for touch in TOUCHES:
                o_l = outs[(1, touch)]
                o_s = outs[(-1, touch)]
                l = lb[o_l["valid"][lb]]
                s = sb[o_s["valid"][sb]]
                if len(l) + len(s) < MIN_TOTAL:
                    continue
                masks += 1
                counters["masks_total"] += 1
                counters["combos_total"] += e_count
                ltr, str_ = SS._split_parts(l, s, None, s1)
                lva, sva = SS._split_parts(l, s, s1, s2)
                if len(ltr) + len(str_) < MIN_TRAIN or len(lva) + len(sva) < MIN_VAL:
                    continue
                lte, ste = SS._split_parts(l, s, s2, limit)
                counters["masks_eval"] += 1
                counters["combos_eval"] += e_count
                ntr, nva, nte = len(ltr) + len(str_), len(lva) + len(sva), len(lte) + len(ste)
                r_tr = np.concatenate((o_l["r"][:, ltr], o_s["r"][:, str_]), axis=1)
                r_va = np.concatenate((o_l["r"][:, lva], o_s["r"][:, sva]), axis=1)
                r_te = (np.concatenate((o_l["r"][:, lte], o_s["r"][:, ste]), axis=1)
                        if nte else np.zeros((e_count, 0), dtype=np.float32))
                t_tr, p_tr, ng_tr, w_tr, pf_tr = SS._matrix_stats(r_tr)
                t_va, p_va, ng_va, w_va, pf_va = SS._matrix_stats(r_va)
                t_te, p_te, ng_te, w_te, pf_te = SS._matrix_stats(r_te)
                ok = (t_tr > 0) & (t_va > 0) & (pf_tr >= 1.0) & (pf_va >= 1.05)
                if not ok.any():
                    continue
                metrics = {
                    "exp_val": t_va / nva,
                    "pf_val": pf_va,
                    "wr_val": w_va / nva,
                    "daily_val": t_va / val_days,
                }
                for metric, score in metrics.items():
                    masked = np.where(ok, score, -1e9)
                    ei = int(np.argmax(masked))
                    if not ok[ei]:
                        continue
                    cand = {
                        "market": market, "interval": interval, "tf": tf_sec,
                        "touch": int(touch), "fp_lag": int(fp_lag), "rule": rule_core,
                        "exit": dict(EXITS[ei]), "metric": metric,
                        "screen": {
                            "train": SS._pack_stats(t_tr, p_tr, ng_tr, w_tr, pf_tr, ntr, ei),
                            "val": SS._pack_stats(t_va, p_va, ng_va, w_va, pf_va, nva, ei),
                            "test": (SS._pack_stats(t_te, p_te, ng_te, w_te, pf_te, nte, ei)
                                     if nte else {"n": 0, "wr": 0.0, "exp_r": 0.0,
                                                  "pf": 0.0, "total_r": 0.0}),
                        },
                    }
                    _push(heaps[metric], float(score[ei]), cand)
    print(f"  {market} {interval}: bars={n} scan={limit} masks={masks} "
          f"elapsed={time.time() - started:.1f}s", flush=True)
    return {"bars": bars, "raw_fp": raw_fp, "s1": s1, "s2": s2, "limit": limit,
            "cfrac": cfrac, "market": market, "interval": interval}


def _exact(cand: dict, ctx: dict) -> dict:
    rule = {"id": "SCAN_POC", **cand["rule"], **cand["exit"],
            "touch_bars": int(cand["touch"]), "entry_mode": "poc_touch", "be": 0.0}
    trades = OF.replay(rule, cand["market"], ctx["bars"], use_footprint=True,
                       footprint=ctx["raw_fp"])
    s1, s2 = ctx["s1"], ctx["s2"]
    tr = [x for x in trades if int(x.get("signal_i", 0)) < s1]
    va = [x for x in trades if s1 <= int(x.get("signal_i", 0)) < s2]
    te = [x for x in trades if int(x.get("signal_i", 0)) >= s2]
    out = dict(cand)
    out["exact"] = {"all": SS._stats(trades), "train": SS._stats(tr),
                    "val": SS._stats(va), "test": SS._stats(te)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT.parent / "live_state" / "footprint_dukascopy"))
    ap.add_argument("--markets", default="")
    ap.add_argument("--intervals", default="5,15")
    ap.add_argument("--fp-lag", type=int, default=1)
    ap.add_argument("--out", default="")
    ap.add_argument("--top", type=int, default=12)
    args = ap.parse_args()
    base = Path(args.dir)
    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()] or list(FP.DUKASCOPY)
    intervals = [x.strip() for x in args.intervals.split(",") if x.strip()]
    heaps = {k: [] for k in ("exp_val", "pf_val", "wr_val", "daily_val")}
    counters = {"masks_total": 0, "masks_eval": 0, "combos_total": 0, "combos_eval": 0}
    contexts: dict[tuple[str, str], dict] = {}
    started = time.time()
    for market in markets:
        cfrac = float(lowtf.spread_fraction(market))
        for interval in intervals:
            path = base / f"{market}_{interval}m.json"
            if not path.exists():
                print(f"missing {path}", flush=True)
                continue
            ctx = _scan_file(market, interval, path, args.fp_lag, cfrac, heaps, counters)
            if ctx is not None:
                contexts[(market, interval)] = ctx

    exact: list[dict] = []
    seen: set[str] = set()
    for _metric, heap in heaps.items():
        for _score, _seq, cand in sorted(heap, key=lambda x: -x[0]):
            key = (f"{cand['market']}|{cand['interval']}|{cand['touch']}|"
                   f"{json.dumps(cand['rule'], sort_keys=True)}|"
                   f"{json.dumps(cand['exit'], sort_keys=True)}")
            if key in seen:
                continue
            seen.add(key)
            ctx = contexts.get((cand["market"], cand["interval"]))
            if ctx is None:
                continue
            try:
                ex = _exact(cand, ctx)
            except Exception as exc:  # noqa: BLE001
                print("exact failed", type(exc).__name__, str(exc)[:120], flush=True)
                continue
            exact.append(ex)

    def _ok(c: dict) -> bool:
        e = c["exact"]
        return (e["train"]["total_r"] > 0 and e["val"]["total_r"] > 0
                and e["test"]["total_r"] > 0 and e["test"]["n"] >= MIN_TEST
                and e["train"]["n"] >= MIN_TRAIN and e["all"]["n"] >= MIN_TOTAL)

    passing = [c for c in exact if _ok(c)]
    good = [c for c in passing if c["exact"]["test"].get("pf", 0) >= 1.2
            and c["exact"]["all"].get("pf", 0) >= 1.3]
    good.sort(key=lambda c: (c["exact"]["test"].get("pf", 0) *
                             c["exact"]["all"].get("pf", 0),
                             c["exact"]["all"].get("total_r", 0)), reverse=True)
    print(f"\ncounts: masks={counters['masks_total']} eval={counters['masks_eval']} "
          f"combos={counters['combos_total']} eval={counters['combos_eval']} "
          f"elapsed={time.time() - started:.0f}s", flush=True)
    print(f"exact={len(exact)} passing={len(passing)} good={len(good)}", flush=True)
    for c in good[:args.top]:
        r = c["rule"]
        e = c["exact"]
        params = {k: r[k] for k in r if k not in ("kind", "tf")}
        print(f"  {c['market']} {c['interval']} touch={c['touch']} {params} "
              f"exit={c['exit']} | all n={e['all']['n']} wr={e['all']['wr']} "
              f"pf={e['all']['pf']} exp={e['all']['exp_r']} | tr={e['train']['total_r']} "
              f"va={e['val']['total_r']} te={e['test']['total_r']} "
              f"(te n={e['test']['n']} pf={e['test']['pf']} wr={e['test']['wr']})",
              flush=True)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "dir": str(base), "fp_lag": int(args.fp_lag), "markets": markets,
        "intervals": intervals, "entry": "POC retest: arm the footprint bar POC, fill on touch",
        "spread_fractions": {m: float(lowtf.spread_fraction(m)) for m in markets},
        "grid": {"touches": TOUCHES, "exits": len(EXITS), "bases": len(BASES),
                 "filters": len(FILTERS)},
        "counts": {**counters, "exact_candidates": len(exact),
                   "positive_train_val_test": len(passing), "good": len(good),
                   "elapsed_s": round(time.time() - started, 1)},
        "top": good[:max(args.top, 25)],
        "passing": passing,
    }
    out_path = Path(args.out) if args.out else base / f"poc_scan_lag{args.fp_lag}.json"
    out_path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"saved {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

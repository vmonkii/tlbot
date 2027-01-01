#!/usr/bin/env python3
"""Scan real footprint entry rules and footprint filters.

Reads footprint bars written by tools/fetch_footprint.py (buy/sell volume at
each price, real delta, POC imbalance, stacked imbalance levels). Searches
entry setups and exit brackets on a chronological 50/25/25 split and reports
candidates that are positive in train, validation and test.

Usage:
  python tools/footprint_scan.py --dir ../live_state/footprint_dukascopy --fp-lag 0
  python tools/footprint_scan.py --dir ../live_state/footprint_dukascopy --fp-lag 1
"""
from __future__ import annotations

import argparse
import heapq
import itertools
import json
import math
import sys
import time
from datetime import datetime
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

NY = SS.NY
EXITS = SS.EXITS
HEAP_KEEP = 140
MIN_TOTAL = 12
MIN_TRAIN = 12
MIN_VAL = 6
MIN_TEST = 5
SEQ = itertools.count()

WINDOWS = ((0, 24), (22, 24), (0, 2), (8, 10), (9, 11), (18, 20))
FAMILIES: tuple[tuple[str, list[dict]], ...] = (
    ("of_fp_abs", [dict(fp_d=d, fp_ratio=r)
                   for d in (10, 20, 40) for r in (0.05, 0.10, 0.20)]),
    ("of_fp_mom", [dict(fp_d=d, fp_ratio=r, fp_poc=poc)
                   for d in (10, 20, 40) for r in (0.05, 0.10, 0.20)
                   for poc in (0.0, 0.10)]),
    ("of_fp_imb", [dict(fp_levels=k, fp_ratio=r)
                   for k in (1, 2, 3) for r in (0.0, 0.10)]),
    ("of_div", [dict(div_d=d, div_clv=c)
                for d in (10, 20, 40) for c in (0.0, 0.25)]),
    ("of_abs", [dict(abs_vol_k=vk, abs_range_k=rk, abs_pos=pos)
                for vk in (1.5, 2.0, 3.0) for rk in (0.6, 1.0)
                for pos in (0.4, 0.6)]),
    ("of_ema", [dict(ema_fast=fa, ema_slow=50, touch=t)
                for fa in (10, 20) for t in (0.0, 0.1)]),
    ("of_vwap", [dict(vwap_len=L, touch=t)
                 for L in (20, 50, 100) for t in (0.0, 0.1)]),
    ("of_va", [dict(prof_days=d, va_mode="break", touch=0.0) for d in (1, 2)]
     + [dict(prof_days=d, va_mode="fade", touch=t)
        for d in (1, 2) for t in (0.0, 0.1)]),
    ("of_rsi", [dict(rsi_period=p, rsi_lo=lo)
                for p in (2, 3) for lo in (10, 15)]),
    ("of_mom", [dict(mom_d=d) for d in (10, 20, 40)]),
)


def _build_filters() -> list[dict]:
    core = [
        {"trend": tr, "window": w, "vol_filter": vf, "delta_filter": df,
         "side_mode": sm, "fp_filter": "none", "fp_min": 0.15, "fp_levels": 2}
        for tr in (0, 50, 200) for w in WINDOWS for vf in (0.0, 1.2)
        for df in ("none", "sign") for sm in ("both", "long", "short")
    ]
    fp = [
        {"trend": tr, "window": w, "vol_filter": 0.0, "delta_filter": "none",
         "side_mode": sm, "fp_filter": ff, "fp_min": 0.15, "fp_levels": 2}
        for tr in (0, 50, 200) for w in WINDOWS
        for ff in ("sign", "strong", "poc", "stack")
        for sm in ("both", "long", "short")
    ]
    return core + fp


FILTERS = _build_filters()


def _filter_indices(l: np.ndarray, s: np.ndarray, flt: dict, f: dict,
                    tf_sec: int, limit: int) -> tuple[np.ndarray, np.ndarray]:
    l = l[l < limit]
    s = s[s < limit]
    mode = flt.get("side_mode", "both")
    if mode == "long":
        s = s[:0]
    elif mode == "short":
        l = l[:0]
    trend = int(flt.get("trend", 0) or 0)
    if trend in (50, 200):
        ema = f["ema50"] if trend == 50 else f["ema200"]
        c = f["c"]
        l = l[c[l] > ema[l]]
        s = s[c[s] < ema[s]]
    h0, h1 = flt["window"]
    if not (int(h0) == 0 and int(h1) == 24):
        hours = OF._entry_hours(f, int(tf_sec))
        l = l[(hours[l] >= h0) & (hours[l] < h1)]
        s = s[(hours[s] >= h0) & (hours[s] < h1)]
    vf = float(flt.get("vol_filter", 0.0) or 0.0)
    if vf > 0:
        avg = f["vol_avg"]
        vr = f["vol_ratio"]
        ok = np.isfinite(avg) & (avg > 0) & (vr >= vf)
        l = l[ok[l]]
        s = s[ok[s]]
    df = flt.get("delta_filter", "none")
    if df == "sign":
        d = f["delta"]
        l = l[d[l] > 0]
        s = s[d[s] < 0]
    ff = str(flt.get("fp_filter", "none") or "none").lower()
    if ff != "none":
        has = f["fp_has"]
        fp_min = float(flt.get("fp_min", 0.15))
        if ff == "sign":
            l = l[has[l] & (f["fp_delta"][l] > 0)]
            s = s[has[s] & (f["fp_delta"][s] < 0)]
        elif ff == "strong":
            l = l[has[l] & (f["fp_ratio"][l] >= fp_min)]
            s = s[has[s] & (f["fp_ratio"][s] <= -fp_min)]
        elif ff == "poc":
            l = l[has[l] & (f["fp_poc_imb"][l] >= fp_min)]
            s = s[has[s] & (f["fp_poc_imb"][s] <= -fp_min)]
        elif ff == "stack":
            k = int(flt.get("fp_levels", 2))
            l = l[has[l] & (f["fp_buy_levels"][l] >= k)]
            s = s[has[s] & (f["fp_sell_levels"][s] >= k)]
    return l, s


def _push(heap, score, cand):
    if not math.isfinite(float(score)):
        return
    item = (float(score), next(SEQ), cand)
    if len(heap) < HEAP_KEEP:
        heapq.heappush(heap, item)
    elif item[0] > heap[0][0]:
        heapq.heapreplace(heap, item)


def _base_indices(f, kind, base, tf_sec, cache):
    key = (int(tf_sec), kind, tuple(sorted(base.items())))
    hit = cache.get(key)
    if hit is None:
        rule = {"kind": kind, **base, "tf": int(tf_sec)}
        lm, sm = OF._base_masks(rule, f, int(tf_sec))
        hit = (np.flatnonzero(lm), np.flatnonzero(sm))
        cache[key] = hit
    return hit


def _exact_candidate(cand, ctx, cfrac):
    tf = int(cand["tf"])
    f = ctx["features"]
    rule = cand["rule"]
    base = {k: v for k, v in rule.items()
            if k not in ("kind", "tf", "trend", "window", "vol_filter", "delta_filter",
                         "side_mode", "fp_filter", "fp_min", "fp_levels")}
    base_l, base_s = _base_indices(f, rule["kind"], base, tf, ctx["base_cache"])
    flt = {k: rule[k] for k in ("trend", "window", "vol_filter", "delta_filter",
                                "side_mode", "fp_filter", "fp_min", "fp_levels")}
    l, s = _filter_indices(base_l, base_s, flt, f, tf, ctx["scan_bars"])
    trades = SS._exact_trades(l, s, cand["exit"], f, cfrac)
    s1, s2 = ctx["s1"], ctx["s2"]
    tr = [x for x in trades if x["i"] < s1]
    va = [x for x in trades if s1 <= x["i"] < s2]
    te = [x for x in trades if x["i"] >= s2]
    out = dict(cand)
    out["exact"] = {"all": SS._stats(trades), "train": SS._stats(tr),
                    "val": SS._stats(va), "test": SS._stats(te),
                    "signals": int(len(l) + len(s))}
    return out


def _scan_file(market: str, interval: str, path: Path, fp_lag: int, cfrac: float,
               heaps: dict, counters: dict, top_candidates: int):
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
    fp = FP.footprint_arrays(bars)
    if fp_lag > 0:
        fp = OF._lag_footprint(fp, int(fp_lag))
    f = OF.build_features(parsed, profile_days=(1, 2), footprint=fp)
    n = int(f["n"])
    limit = n - max(SS.HOLDS)
    if limit < 250:
        print(f"  skip {market} {interval}: too few scan bars", flush=True)
        return None
    s1, s2 = int(limit * 0.50), int(limit * 0.75)
    rr_long, rr_short = SS._outcomes(f, cfrac, limit)
    val_days = max(1.0, (float(f["t"][min(s2 + limit - 1, n - 1)]) -
                         float(f["t"][s1])) / 86_400_000.0)
    base_cache: dict = {}
    e_count = len(EXITS)
    started = time.time()
    fam_masks = 0
    for kind, bases in FAMILIES:
        for base in bases:
            base_l, base_s = _base_indices(f, kind, base, tf_sec, base_cache)
            for flt in FILTERS:
                fam_masks += 1
                counters["masks_total"] += 1
                counters["combos_total"] += e_count
                l, s = _filter_indices(base_l, base_s, flt, f, tf_sec, limit)
                if len(l) + len(s) < MIN_TOTAL:
                    continue
                ltr, str_ = SS._split_parts(l, s, None, s1)
                lva, sva = SS._split_parts(l, s, s1, s2)
                if len(ltr) + len(str_) < MIN_TRAIN or len(lva) + len(sva) < MIN_VAL:
                    continue
                lte, ste = SS._split_parts(l, s, s2, limit)
                counters["masks_eval"] += 1
                counters["combos_eval"] += e_count
                ntr, nva, nte = len(ltr) + len(str_), len(lva) + len(sva), len(lte) + len(ste)
                r_tr = np.concatenate((rr_long[:, ltr], rr_short[:, str_]), axis=1)
                r_va = np.concatenate((rr_long[:, lva], rr_short[:, sva]), axis=1)
                r_te = (np.concatenate((rr_long[:, lte], rr_short[:, ste]), axis=1)
                        if nte else np.zeros((e_count, 0), dtype=np.float32))
                t_tr, p_tr, ng_tr, w_tr, pf_tr = SS._matrix_stats(r_tr)
                t_va, p_va, ng_va, w_va, pf_va = SS._matrix_stats(r_va)
                t_te, p_te, ng_te, w_te, pf_te = SS._matrix_stats(r_te)
                valid = (t_tr > 0) & (t_va > 0) & (pf_tr >= 1.0) & (pf_va >= 1.05)
                if not valid.any():
                    continue
                metrics = {
                    "exp_val": t_va / nva,
                    "pf_val": pf_va,
                    "wr_val": w_va / nva,
                    "daily_val": t_va / val_days,
                }
                rule_core = {"kind": kind, **base, "tf": tf_sec, **flt}
                if fp_lag:
                    rule_core["fp_lag"] = int(fp_lag)
                for metric, score in metrics.items():
                    masked = np.where(valid, score, -1e9)
                    ei = int(np.argmax(masked))
                    if not valid[ei]:
                        continue
                    cand = {
                        "market": market, "interval": interval, "tf": tf_sec,
                        "fp_lag": int(fp_lag),
                        "rule": rule_core, "exit": dict(EXITS[ei]), "metric": metric,
                        "screen": {
                            "train": SS._pack_stats(t_tr, p_tr, ng_tr, w_tr, pf_tr, ntr, ei),
                            "val": SS._pack_stats(t_va, p_va, ng_va, w_va, pf_va, nva, ei),
                            "test": (SS._pack_stats(t_te, p_te, ng_te, w_te, pf_te, nte, ei)
                                     if nte else {"n": 0, "wr": 0.0, "exp_r": 0.0,
                                                  "pf": 0.0, "total_r": 0.0}),
                        },
                    }
                    _push(heaps[metric], float(score[ei]), cand)
        print(f"    {market} {interval} {kind}: done {time.time()-started:.1f}s", flush=True)
    print(f"  {market} {interval}: bars={n} scan={limit} masks={fam_masks} "
          f"elapsed={time.time()-started:.1f}s", flush=True)
    return {"features": f, "base_cache": base_cache, "tf_sec": tf_sec, "interval": interval,
            "s1": s1, "s2": s2, "scan_bars": limit, "market": market, "cfrac": cfrac}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT.parent / "live_state" / "footprint_dukascopy"))
    ap.add_argument("--markets", default="")
    ap.add_argument("--intervals", default="5,15")
    ap.add_argument("--fp-lag", type=int, default=0)
    ap.add_argument("--out", default="")
    ap.add_argument("--top", type=int, default=10)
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
            ctx = _scan_file(market, interval, path, args.fp_lag, cfrac, heaps, counters,
                             args.top)
            if ctx is not None:
                contexts[(market, interval)] = ctx

    exact: list[dict] = []
    seen: set[str] = set()
    for metric, heap in heaps.items():
        for _score, _seq, cand in sorted(heap, key=lambda x: -x[0]):
            key = (f"{cand['market']}|{cand['interval']}|{json.dumps(cand['rule'], sort_keys=True)}|"
                   f"{json.dumps(cand['exit'], sort_keys=True)}")
            if key in seen:
                continue
            seen.add(key)
            ctx = contexts.get((cand["market"], cand["interval"]))
            if ctx is None:
                continue
            try:
                ex = _exact_candidate(cand, ctx, ctx["cfrac"])
            except Exception as exc:  # noqa: BLE001
                print("exact failed", type(exc).__name__, str(exc)[:120], flush=True)
                continue
            ex["metric"] = metric
            exact.append(ex)

    def _ok(c):
        e = c["exact"]
        return (e["train"]["total_r"] > 0 and e["val"]["total_r"] > 0
                and e["test"]["total_r"] > 0 and e["test"]["n"] >= MIN_TEST
                and e["train"]["n"] >= MIN_TRAIN)

    passing = [c for c in exact if _ok(c)]
    # Prefer robust candidates: positive test PF and enough trades.
    good = [c for c in passing if c["exact"]["test"].get("pf", 0) >= 1.2
            and c["exact"]["all"].get("pf", 0) >= 1.3]
    good.sort(key=lambda c: (c["exact"]["test"].get("pf", 0) *
                             c["exact"]["all"].get("pf", 0), c["exact"]["all"].get("total_r", 0)),
              reverse=True)
    print(f"\ncounts: masks={counters['masks_total']} eval={counters['masks_eval']} "
          f"combos={counters['combos_total']} eval={counters['combos_eval']} "
          f"elapsed={time.time()-started:.0f}s", flush=True)
    print(f"exact={len(exact)} passing={len(passing)} good={len(good)}", flush=True)
    for c in good[:args.top]:
        r = c["rule"]
        e = c["exact"]
        params = {k: r[k] for k in r if k not in ("kind", "tf")}
        print(f"  {c['market']} {c['interval']} {r['kind']} {params} exit={c['exit']} | "
              f"all n={e['all']['n']} wr={e['all']['wr']} pf={e['all']['pf']} "
              f"exp={e['all']['exp_r']} | tr={e['train']['total_r']} "
              f"va={e['val']['total_r']} te={e['test']['total_r']} "
              f"(te n={e['test']['n']} pf={e['test']['pf']} wr={e['test']['wr']})", flush=True)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "dir": str(base), "fp_lag": int(args.fp_lag), "markets": markets,
        "intervals": intervals, "spread_fractions": {m: float(lowtf.spread_fraction(m))
                                                     for m in markets},
        "grid": {"exits": len(EXITS), "filters": len(FILTERS), "families": dict(FAMILIES)},
        "counts": {**counters, "exact_candidates": len(exact),
                   "positive_train_val_test": len(passing), "good": len(good),
                   "elapsed_s": round(time.time() - started, 1)},
        "top": good[:max(args.top, 25)],
        "passing": passing,
    }
    out_path = Path(args.out) if args.out else base / f"footprint_scan_lag{args.fp_lag}.json"
    out_path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"saved {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

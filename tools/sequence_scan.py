#!/usr/bin/env python3
"""Broker-bar sequence lab: search millions of setup+exit sequences on one market.

What is scanned
  * Families: order-flow rules built in bot/orderflow.py from broker candles
    (RSI2 dip, EMA pullback, POC reclaim, value-area break/fade, delta
    divergence/absorption, volume-spike absorption, momentum breakout, VWAP
    pullback). Each family has a parameter grid.
  * Filters: NY entry-hour window, EMA trend filter, volume filter, delta
    filter and long/short/both.
  * Exits: stop in ATR x reward multiple x max hold bars. Fixed bracket only.

How it stays fast and honest
  * For every exit on every signal bar the first stop/target hit and the
    resulting R are precomputed once with vectorised windows.
  * Every filter combination is evaluated against every exit in one matrix
    operation (no per-combination Python loop over bars).
  * Screening allows overlapping signals; the best candidates are re-run with
    the exact non-overlap engine (same code as the live replay), gap fills,
    and a minimum stop/cost check.
  * Bars are split 50% train / 25% validation / 25% chronological test.
    Ranking uses train+validation only; the test numbers are reported after.
  * Past results do not promise future profit. A large search needs the
    holdout check and neighbour checks before any real order.

Usage:
  python tools/sequence_scan.py --bars-dir ../live_state/seq_scan --market NAS100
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
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot import lowtf  # noqa: E402
from bot import orderflow as OF  # noqa: E402

NY = ZoneInfo("America/New_York")

STOPS = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)
RRS = (1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0)
HOLDS = (6, 12, 24, 48, 72, 96)
EXITS = tuple({"stop_atr": m, "rr": r, "max_hold": h}
              for m in STOPS for r in RRS for h in HOLDS)
HOUR_WINDOWS = ((0, 24), (22, 24), (0, 2), (8, 10), (9, 11), (14, 16), (18, 20), (20, 22))
FILTERS = tuple(
    {"trend": tr, "window": win, "vol_filter": vf, "delta_filter": df, "side_mode": sm}
    for tr in (0, 50, 200)
    for win in HOUR_WINDOWS
    for vf in (0.0, 1.2, 2.0)
    for df in ("none", "sign", "strong")
    for sm in ("both", "long", "short")
)

FAMILIES: tuple[tuple[str, list[dict]], ...] = (
    ("of_rsi", [dict(rsi_period=p, rsi_lo=lo) for p in (2, 3, 5) for lo in (5, 10, 15, 20)]),
    ("of_ema", [dict(ema_fast=fa, ema_slow=50, touch=t)
                for fa in (10, 20) for t in (0.0, 0.1, 0.25)]),
    ("of_poc", [dict(prof_days=d, touch=t) for d in (1, 2) for t in (0.0, 0.1, 0.25)]),
    ("of_va", [dict(prof_days=d, va_mode="break", touch=0.0) for d in (1, 2)]
     + [dict(prof_days=d, va_mode="fade", touch=t)
        for d in (1, 2) for t in (0.0, 0.1)]),
    ("of_div", [dict(div_d=d, div_clv=c) for d in (10, 20, 40) for c in (0.0, 0.25)]),
    ("of_abs", [dict(abs_vol_k=vk, abs_range_k=rk, abs_pos=pos)
                for vk in (1.5, 2.0, 3.0) for rk in (0.6, 1.0) for pos in (0.4, 0.6)]),
    ("of_mom", [dict(mom_d=d) for d in (10, 20, 40)]),
    ("of_vwap", [dict(vwap_len=L, touch=t) for L in (20, 50, 100) for t in (0.0, 0.1, 0.25)]),
)

MIN_TOTAL = 12
MIN_TRAIN = 12
MIN_VAL = 6
MIN_TEST_REPORT = 5
HEAP_KEEP = 260
SEQ = itertools.count()


def _push(heap, score, cand, keep=HEAP_KEEP):
    if not math.isfinite(float(score)):
        return
    item = (float(score), next(SEQ), cand)
    if len(heap) < keep:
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


def _filter_indices(l, s, flt, f, tf_sec, limit):
    l = l[l < limit]
    s = s[s < limit]
    mode = flt["side_mode"]
    if mode == "long":
        s = s[:0]
    elif mode == "short":
        l = l[:0]
    trend = int(flt["trend"])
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
    vf = float(flt["vol_filter"] or 0.0)
    if vf > 0:
        vr = f["vol_ratio"]
        avg = f["vol_avg"]
        ok = np.isfinite(avg) & (avg > 0) & (vr >= vf)
        l = l[ok[l]]
        s = s[ok[s]]
    df = flt["delta_filter"]
    if df == "sign":
        d = f["delta"]
        l = l[d[l] > 0]
        s = s[d[s] < 0]
    elif df == "strong":
        clv = f["clv"]
        l = l[clv[l] >= 0.30]
        s = s[clv[s] <= -0.30]
    return l, s


def _first_hit(windows, levels, mode):
    n, hmax = windows.shape
    out = np.full(n, hmax, dtype=np.int16)
    block = 4000
    for a in range(0, n, block):
        w = windows[a:a + block]
        lv = levels[a:a + block]
        hit = (w <= lv[:, None]) if mode == "le" else (w >= lv[:, None])
        any_ = hit.any(axis=1)
        out[a:a + block] = np.where(any_, hit.argmax(axis=1), hmax).astype(np.int16)
    return out


def _outcomes(f, cfrac, limit):
    """R outcome arrays (exits x signal bars) for long and short entries."""
    n = int(f["n"])
    hmax = max(HOLDS)
    o, h, l, c = f["o"], f["h"], f["l"], f["c"]
    atr = f["atr"]
    entry = o[1:limit + 1]
    a_sig = atr[:limit]
    win_hi = np.lib.stride_tricks.sliding_window_view(h, hmax)[1:limit + 1]
    win_lo = np.lib.stride_tricks.sliding_window_view(l, hmax)[1:limit + 1]
    stop_k_long, stop_k_short = {}, {}
    for m in STOPS:
        risk = m * a_sig
        stop_k_long[m] = _first_hit(win_lo, entry - risk, "le")
        stop_k_short[m] = _first_hit(win_hi, entry + risk, "ge")
    keys = sorted({round(m * r, 9) for m in STOPS for r in RRS})
    tgt_k_long, tgt_k_short = {}, {}
    for k in keys:
        risk = k * a_sig
        tgt_k_long[k] = _first_hit(win_hi, entry + risk, "ge")
        tgt_k_short[k] = _first_hit(win_lo, entry - risk, "le")
    e_count = len(EXITS)
    r_long = np.empty((e_count, limit), dtype=np.float32)
    r_short = np.empty((e_count, limit), dtype=np.float32)
    for ei, ex in enumerate(EXITS):
        m, rr, hold = ex["stop_atr"], ex["rr"], ex["max_hold"]
        key = round(m * rr, 9)
        risk = m * a_sig
        cost_r = (cfrac * entry / risk).astype(np.float32)
        time_px = c[hold:hold + limit]
        sk, tk = stop_k_long[m], tgt_k_long[key]
        stop_first = sk <= tk
        stopped = stop_first & (sk < hold)
        tgt = (~stop_first) & (tk < hold)
        raw = ((time_px - entry) / risk).astype(np.float32)
        raw[stopped] = -1.0
        raw[tgt] = rr
        r_long[ei] = raw - cost_r
        sk, tk = stop_k_short[m], tgt_k_short[key]
        stop_first = sk <= tk
        stopped = stop_first & (sk < hold)
        tgt = (~stop_first) & (tk < hold)
        raw = ((entry - time_px) / risk).astype(np.float32)
        raw[stopped] = -1.0
        raw[tgt] = rr
        r_short[ei] = raw - cost_r
    return r_long, r_short


def _matrix_stats(mat):
    n = int(mat.shape[1])
    if n == 0:
        z = np.zeros(mat.shape[0], dtype=float)
        return z, z, z, z, z
    total = mat.sum(axis=1).astype(float)
    pos = np.where(mat > 0, mat, 0.0).sum(axis=1).astype(float)
    neg = np.where(mat < 0, mat, 0.0).sum(axis=1).astype(float)
    wins = (mat > 0).sum(axis=1).astype(float)
    pf = np.where(neg < 0, pos / np.where(neg < 0, -neg, 1.0),
                  np.where(pos > 0, 99.0, 0.0))
    return total, pos, neg, wins, pf


def _pack_stats(total, pos, neg, wins, pf, n, idx):
    return {"n": int(n), "wr": round(100.0 * float(wins[idx]) / n, 1) if n else 0.0,
            "exp_r": round(float(total[idx]) / n, 4) if n else 0.0,
            "pf": round(float(pf[idx]), 3), "total_r": round(float(total[idx]), 3)}


def _split_parts(l, s, a, b):
    if a is None:
        lm = l < b
        sm = s < b
    else:
        lm = (l >= a) & (l < b)
        sm = (s >= a) & (s < b)
    return l[lm], s[sm]


def _screen_tf(market, interval, tf_sec, bars, cfrac, heaps, counters):
    t_start = time.time()
    parsed = OF._ordered(bars)
    if parsed is None:
        print(f"  {interval}: bad bars", flush=True)
        return None
    f = OF.build_features(parsed, profile_days=(1, 2))
    n = int(f["n"])
    limit = n - max(HOLDS)
    if limit < 200:
        print(f"  {interval}: too few bars ({n})", flush=True)
        return None
    s1 = int(limit * 0.50)
    s2 = int(limit * 0.75)
    rr_long, rr_short = _outcomes(f, cfrac, limit)
    val_days = max(1.0, (float(f["t"][min(s2 + limit - 1, n - 1)]) - float(f["t"][s1])) / 86_400_000.0)
    base_cache = {}
    e_count = len(EXITS)
    print(f"  {interval}: bars={n} scan_bars={limit} exits={e_count} filters={len(FILTERS)} "
          f"data={datetime.fromtimestamp(f['t'][0]/1000, tz=NY).date()}.."
          f"{datetime.fromtimestamp(f['t'][-1]/1000, tz=NY).date()} prep={time.time()-t_start:.1f}s", flush=True)
    for kind, bases in FAMILIES:
        fam_masks = 0
        for base in bases:
            base_l, base_s = _base_indices(f, kind, base, tf_sec, base_cache)
            for flt in FILTERS:
                fam_masks += 1
                counters["masks_total"] += 1
                counters["combos_total"] += e_count
                l, s = _filter_indices(base_l, base_s, flt, f, tf_sec, limit)
                if len(l) + len(s) < MIN_TOTAL:
                    continue
                ltr, str_ = _split_parts(l, s, None, s1)
                lva, sva = _split_parts(l, s, s1, s2)
                if len(ltr) + len(str_) < MIN_TRAIN or len(lva) + len(sva) < MIN_VAL:
                    continue
                lte, ste = _split_parts(l, s, s2, limit)
                counters["masks_eval"] += 1
                counters["combos_eval"] += e_count
                ntr, nva, nte = len(ltr) + len(str_), len(lva) + len(sva), len(lte) + len(ste)
                r_tr = np.concatenate((rr_long[:, ltr], rr_short[:, str_]), axis=1)
                r_va = np.concatenate((rr_long[:, lva], rr_short[:, sva]), axis=1)
                r_te = (np.concatenate((rr_long[:, lte], rr_short[:, ste]), axis=1)
                        if nte else np.zeros((e_count, 0), dtype=np.float32))
                t_tr, p_tr, ng_tr, w_tr, pf_tr = _matrix_stats(r_tr)
                t_va, p_va, ng_va, w_va, pf_va = _matrix_stats(r_va)
                t_te, p_te, ng_te, w_te, pf_te = _matrix_stats(r_te)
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
                for metric, score in metrics.items():
                    masked = np.where(valid, score, -1e9)
                    ei = int(np.argmax(masked))
                    if not valid[ei]:
                        continue
                    cand = {
                        "market": market, "interval": interval, "tf": tf_sec,
                        "rule": rule_core, "exit": dict(EXITS[ei]),
                        "metric": metric,
                        "screen": {
                            "train": _pack_stats(t_tr, p_tr, ng_tr, w_tr, pf_tr, ntr, ei),
                            "val": _pack_stats(t_va, p_va, ng_va, w_va, pf_va, nva, ei),
                            "test": (_pack_stats(t_te, p_te, ng_te, w_te, pf_te, nte, ei)
                                     if nte else {"n": 0, "wr": 0.0, "exp_r": 0.0,
                                                  "pf": 0.0, "total_r": 0.0}),
                        },
                    }
                    _push(heaps[metric], float(score[ei]), cand)
        print(f"    {kind}: {fam_masks} masks, {time.time()-t_start:.1f}s elapsed", flush=True)
    return {"bars": n, "scan_bars": limit, "s1": s1, "s2": s2,
            "features": f, "base_cache": base_cache, "tf_sec": tf_sec,
            "interval": interval, "prep_secs": round(time.time() - t_start, 1)}


def _exact_trades(idx_l, idx_s, ex, f, cfrac):
    n = int(f["n"])
    o, h, l, c, t = f["o"], f["h"], f["l"], f["c"], f["t"]
    atr = f["atr"]
    side_at = {}
    for i in idx_l:
        side_at[int(i)] = 1
    for i in idx_s:
        i = int(i)
        if i in side_at:
            side_at.pop(i)
        else:
            side_at[i] = -1
    out = []
    pos_until = -1
    m, rr, hold = ex["stop_atr"], ex["rr"], ex["max_hold"]
    for i in sorted(side_at):
        s = side_at[i]
        e = i + 1
        if e >= n or e <= pos_until:
            continue
        entry = float(o[e])
        risk = float(m) * float(atr[i])
        if not (math.isfinite(risk) and risk > 0) or risk < 8.0 * cfrac * entry:
            continue
        stop = entry - s * risk
        tgt = entry + s * float(rr) * risk
        last = min(n - 1, e + int(hold) - 1)
        exit_i = last
        exit_px = float(c[last])
        reason = "time"
        for j in range(e, last + 1):
            if s > 0:
                if l[j] <= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] < stop else stop), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
            else:
                if h[j] >= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] > stop else stop), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
        r = (s * (exit_px - entry) - cfrac * entry) / risk
        out.append({"i": i, "e": e, "r": float(r), "entry_t": int(t[e]), "exit_t": int(t[exit_i]),
                    "reason": reason, "side": s})
        pos_until = exit_i
    return out


def _stats(trades):
    n = len(trades)
    if n == 0:
        return {"n": 0, "wr": 0.0, "exp_r": 0.0, "pf": 0.0, "total_r": 0.0,
                "max_dd_r": 0.0, "days": 0, "trades_per_day": 0.0, "avg_day_r": 0.0,
                "green_day_pct": 0.0, "best_day_r": 0.0, "worst_day_r": 0.0}
    rs = [float(x["r"]) for x in trades]
    total = sum(rs)
    gp = sum(r for r in rs if r > 0)
    gl = -sum(r for r in rs if r < 0)
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    cum = peak = dd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    by_day = {}
    for x in trades:
        d = datetime.fromtimestamp(x["entry_t"] / 1000.0, tz=NY).date()
        by_day[d] = by_day.get(d, 0.0) + float(x["r"])
    n_days = len(by_day)
    vals = list(by_day.values())
    return {
        "n": n,
        "wr": round(100.0 * sum(1 for r in rs if r > 0) / n, 1),
        "exp_r": round(total / n, 4),
        "pf": round(pf, 3),
        "total_r": round(total, 3),
        "max_dd_r": round(dd, 3),
        "days": n_days,
        "trades_per_day": round(n / max(1, n_days), 2),
        "avg_day_r": round(total / max(1, n_days), 3),
        "green_day_pct": round(100.0 * sum(1 for v in vals if v > 0) / max(1, n_days), 1),
        "best_day_r": round(max(vals), 3) if vals else 0.0,
        "worst_day_r": round(min(vals), 3) if vals else 0.0,
    }


def _exact_candidate(cand, ctx, cfrac):
    tf = int(cand["tf"])
    f = ctx["features"]
    rule = cand["rule"]
    base = {k: v for k, v in rule.items()
            if k not in ("kind", "tf", "trend", "window", "vol_filter", "delta_filter", "side_mode")}
    base_l, base_s = _base_indices(f, rule["kind"], base, tf, ctx["base_cache"])
    flt = {k: rule[k] for k in ("trend", "window", "vol_filter", "delta_filter", "side_mode")}
    l, s = _filter_indices(base_l, base_s, flt, f, tf, ctx["scan_bars"])
    trades = _exact_trades(l, s, cand["exit"], f, cfrac)
    s1, s2 = ctx["s1"], ctx["s2"]
    tr = [x for x in trades if x["i"] < s1]
    va = [x for x in trades if s1 <= x["i"] < s2]
    te = [x for x in trades if x["i"] >= s2]
    out = dict(cand)
    out["exact"] = {"all": _stats(trades), "train": _stats(tr),
                    "val": _stats(va), "test": _stats(te), "signals": len(l) + len(s)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="NAS100")
    ap.add_argument("--bars-dir", default=str(ROOT.parent / "live_state" / "seq_scan"))
    ap.add_argument("--intervals", default="5,15")
    ap.add_argument("--out", default="")
    ap.add_argument("--top", type=int, default=25)
    args = ap.parse_args()
    bars_dir = Path(args.bars_dir)
    market = args.market.upper()
    cfrac = float(lowtf.spread_fraction(market))
    heaps = {k: [] for k in ("exp_val", "pf_val", "wr_val", "daily_val")}
    counters = {"masks_total": 0, "masks_eval": 0, "combos_total": 0, "combos_eval": 0}
    contexts = {}
    started = time.time()
    data_meta = {}
    for iv in [x.strip() for x in args.intervals.split(",") if x.strip()]:
        path = bars_dir / f"{market}_{iv}.json"
        if not path.exists():
            print(f"missing cache {path}", flush=True)
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        bars = payload.get("bars") or []
        tf_sec = int({"1": 60, "5": 300, "15": 900}.get(iv, 300))
        print(f"scan {market} {iv}: {len(bars)} bars", flush=True)
        ctx = _screen_tf(market, iv, tf_sec, bars, cfrac, heaps, counters)
        if ctx is not None:
            contexts[tf_sec] = ctx
            data_meta[iv] = {"bars": len(bars),
                             "from": int(bars[0]["t"]), "to": int(bars[-1]["t"])}
    exact = []
    seen = set()
    for metric, heap in heaps.items():
        for _score, _seq, cand in sorted(heap, key=lambda x: -x[0]):
            key = (cand["tf"], json.dumps(cand["rule"], sort_keys=True, default=str),
                   json.dumps(cand["exit"], sort_keys=True))
            if key in seen:
                continue
            seen.add(key)
            ctx = contexts.get(int(cand["tf"]))
            if ctx is None:
                continue
            try:
                ex = _exact_candidate(cand, ctx, cfrac)
            except Exception as exc:  # noqa: BLE001 - keep the scan running
                print("exact failed", type(exc).__name__, str(exc)[:120], flush=True)
                continue
            ex["metric"] = metric
            exact.append(ex)
    print(f"exact candidates: {len(exact)}", flush=True)

    def _ok(c):
        e = c["exact"]
        return (e["train"]["total_r"] > 0 and e["val"]["total_r"] > 0
                and e["test"]["total_r"] > 0 and e["test"]["n"] >= MIN_TEST_REPORT
                and e["train"]["n"] >= MIN_TRAIN)
    passing = [c for c in exact if _ok(c)]
    print(f"exact candidates with positive train/val/test: {len(passing)}", flush=True)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "market": market, "intervals": data_meta, "spread_fraction": cfrac,
        "grid": {"stops": list(STOPS), "rrs": list(RRS), "holds": list(HOLDS),
                 "hour_windows": [list(x) for x in HOUR_WINDOWS],
                 "filters": len(FILTERS),
                 "families": {k: v for k, v in FAMILIES}},
        "counts": {**counters, "exact_candidates": len(exact),
                   "exact_positive_train_val_test": len(passing),
                   "elapsed_s": round(time.time() - started, 1)},
        "top": passing,
        "all_exact_metrics": [{"metric": c["metric"], "rule": c["rule"], "exit": c["exit"],
                               "exact": c["exact"]} for c in exact],
    }
    out_path = Path(args.out) if args.out else bars_dir / f"sequence_scan_{market}.json"
    out_path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"\ncounts: masks={counters['masks_total']} evaluated={counters['masks_eval']} "
          f"combos={counters['combos_total']} combos_evaluated={counters['combos_eval']} "
          f"elapsed={time.time()-started:.0f}s", flush=True)
    for metric in ("exp_val", "daily_val", "pf_val", "wr_val"):
        rows = sorted([c for c in passing if c["metric"] == metric],
                      key=lambda c: -(c["exact"]["val"].get("exp_r", 0.0)
                                      if metric != "pf_val" else c["exact"]["val"].get("pf", 0.0)
                                      if metric != "wr_val" else c["exact"]["val"].get("wr", 0.0)))
        if metric == "daily_val":
            rows.sort(key=lambda c: -c["exact"]["val"]["avg_day_r"])
        print(f"\n== {metric} top ==", flush=True)
        for c in rows[:8]:
            e = c["exact"]
            r = c["rule"]
            params = {k: r[k] for k in r if k not in ("kind", "tf")}
            print(f"  {r['kind']} {params} exit={c['exit']} | "
                  f"all n={e['all']['n']} wr={e['all']['wr']} pf={e['all']['pf']} exp={e['all']['exp_r']} | "
                  f"train {e['train']['total_r']} val {e['val']['total_r']} test {e['test']['total_r']} "
                  f"(test n={e['test']['n']} pf={e['test']['pf']} wr={e['test']['wr']})", flush=True)
    print(f"\nsaved {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

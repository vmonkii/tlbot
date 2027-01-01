#!/usr/bin/env python3
"""Convert a tickstream preview tick CSV (.csv.zst) into footprint bars.

The free NQ preview has columns: ts (Unix microseconds), price, size, side
(1=buy aggressor, -1=sell aggressor, 0=unknown; side inferred by quote rule).
Requires the `zstd` command. Streams the file once and builds all timeframes.

  python tools/parse_tickstream_csv.py --file ../live_state/nq_ticks_preview.csv.zst \
      --market NAS100 --tfs 5,15 --out ../live_state/footprint_nq
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import footprint as FP  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--market", default="NAS100")
    ap.add_argument("--tfs", default="5,15", help="bar minutes")
    ap.add_argument("--out", default=str(ROOT.parent / "live_state" / "footprint_nq"))
    args = ap.parse_args()
    market = args.market.upper()
    info = FP.CME.get(market, {})
    tick = float(info.get("tick") or 0.25)
    flip = bool(info.get("flip"))
    tfs = [int(x.strip()) * 60 for x in args.tfs.split(",") if x.strip()]
    raws = {tf: None for tf in tfs}
    done = {tf: [] for tf in tfs}
    total = 0
    skipped = 0
    started = time.time()
    proc = subprocess.Popen(["zstd", "-dc", "--no-check", str(args.file)],
                            stdout=subprocess.PIPE, text=True, bufsize=1 << 20)
    assert proc.stdout is not None
    header = proc.stdout.readline()
    if not header.lower().startswith("ts"):
        print("unexpected header:", header[:80], file=sys.stderr)
        proc.kill()
        return 2
    for line in proc.stdout:
        parts = line.strip().split(",")
        if len(parts) < 4:
            continue
        try:
            t_us = int(parts[0])
            px = float(parts[1])
            sz = float(parts[2])
            side = int(float(parts[3]))
        except (TypeError, ValueError):
            skipped += 1
            continue
        if px <= 0 or sz <= 0:
            skipped += 1
            continue
        ts_ms = t_us / 1000.0
        sign = FP._side_sign(side)
        if flip:
            sign = -sign
        for tf in tfs:
            tf_ms = tf * 1000
            bucket = int(ts_ms // tf_ms) * tf_ms
            cur = raws[tf]
            if cur is None or cur["t"] != bucket:
                if cur is not None:
                    done[tf].append(FP._finalize_raw(cur))
                cur = FP._new_raw(bucket, px)
                raws[tf] = cur
            FP._update_raw(cur, px, sz, sign, tick)
        total += 1
        if total % 2_000_000 == 0:
            print(f"  {total:,} ticks {time.time()-started:.1f}s", flush=True)
    if proc.wait() != 0:
        print("zstd failed", file=sys.stderr)
        return 1
    for tf in tfs:
        if raws[tf] is not None:
            done[tf].append(FP._finalize_raw(raws[tf]))
            raws[tf] = None
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    state_markets: dict[str, dict[str, list]] = {}
    for tf in tfs:
        bars = sorted(done[tf], key=lambda b: int(b["t"]))
        mins = tf // 60
        FP.save_market_bars(out / f"{market}_{mins}m.json", market, tf, bars,
                            source="tickstream-preview")
        state_markets.setdefault(market, {})[str(tf)] = FP.compact_bars(bars)
        buy = sum(float(b["buy"]) for b in bars)
        sell = sum(float(b["sell"]) for b in bars)
        print(f"{market} {mins}m bars={len(bars)} buy={buy:.0f} sell={sell:.0f} "
              f"delta={buy-sell:+.0f} last={bars[-1]['t'] if bars else None}", flush=True)
    FP.write_state(out / "footprint_state.json", {
        "updated": time.time(), "source": "tickstream-preview",
        "markets": state_markets,
    })
    print(f"done ticks={total:,} skipped={skipped} elapsed={time.time()-started:.1f}s -> {out}",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

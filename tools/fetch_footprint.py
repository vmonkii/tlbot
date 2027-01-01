#!/usr/bin/env python3
"""Download real footprint bars (buy vs sell traded volume at each price).

Databento source (the bot's markets, CME futures trades with aggressor side):
  export DATABENTO_API_KEY=...   # never commit or print the key
  python tools/fetch_footprint.py --estimate-only --days 3
  python tools/fetch_footprint.py --markets NAS100,SPX500 --tf 5,15 --days 3

Historical data is pay-as-you-go (new accounts get $125 in credits). The
default end is 24 hours ago because the last 24 hours need a live plan. Use
--end with an ISO time when you have one.

Binance source (free, no key, crypto only, for testing the pipeline):
  python tools/fetch_footprint.py --source binance --markets BTCUSD --tf 5 --minutes 60

Outputs go to live_state/footprint/ by default: one file per market/timeframe
plus a combined footprint_state.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import footprint as FP  # noqa: E402


def _safe_err(exc: BaseException | str) -> str:
    text = re.sub(r"db-[A-Za-z0-9_-]+", "db-***", str(exc))
    return f"{type(exc).__name__}: {text[:300]}" if isinstance(exc, BaseException) else text[:300]


def _parse_dt(text: str) -> datetime | None:
    s = str(text or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_json(url: str, params: dict[str, Any]) -> Any:
    req = urllib.request.Request(
        url + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": "tlbot-footprint/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def binance_agg_trades(symbol: str, start_ms: int, end_ms: int,
                       max_trades: int = 200000) -> list[dict[str, Any]]:
    """Free real trade tape with aggressor side from Binance spot aggTrades.

    Binance field m = buyer is maker. m=True -> sell aggressor (side 'A'),
    m=False -> buy aggressor (side 'B').
    """
    bases = [
        "https://data-api.binance.vision/api/v3/aggTrades",
        "https://api.binance.com/api/v3/aggTrades",
    ]
    base = ""
    batch: list[Any] = []
    last_err: Exception | None = None
    for url in bases:
        try:
            batch = _get_json(url, {"symbol": symbol, "startTime": int(start_ms),
                                    "endTime": int(end_ms), "limit": 1000})
            base = url
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if not base:
        raise RuntimeError(_safe_err(last_err or "no Binance endpoint reachable"))

    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    while batch and len(out) < max_trades:
        stop = False
        for row in batch:
            try:
                t = int(row["T"])
                aid = int(row["a"])
            except (KeyError, TypeError, ValueError):
                continue
            if t > end_ms:
                stop = True
                break
            if t < start_ms or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "ts_event": t,
                "price": float(row["p"]),
                "size": float(row["q"]),
                "side": "A" if bool(row.get("m")) else "B",
            })
        if stop or len(batch) < 1000 or len(out) >= max_trades:
            break
        next_id = int(batch[-1]["a"]) + 1
        batch = _get_json(base, {"symbol": symbol, "fromId": next_id, "limit": 1000})
    return out


def _summary(market: str, tf_min: int, bars: list[dict[str, Any]], n_trades: int) -> None:
    if not bars:
        print(f"{market:8s} {tf_min:>2d}m  no bars ({n_trades} trades)", flush=True)
        return
    buy = sum(float(b.get("buy", 0.0)) for b in bars)
    sell = sum(float(b.get("sell", 0.0)) for b in bars)
    delta = buy - sell
    last = bars[-1]
    print(f"{market:8s} {tf_min:>2d}m  bars={len(bars):4d} trades={n_trades:7d} "
          f"buy={buy:.0f} sell={sell:.0f} delta={delta:+.0f} "
          f"poc={last.get('poc')} poc_buy={last.get('poc_buy')} poc_sell={last.get('poc_sell')} "
          f"poc_imb={float(last.get('poc_imb', 0.0)):+.2f}", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Download real footprint bars")
    ap.add_argument("--source", choices=("databento", "binance"), default="databento")
    ap.add_argument("--markets", default="", help="comma list, e.g. NAS100,SPX500 (default: all)")
    ap.add_argument("--tf", default="5,15", help="bar minutes, comma list (default 5,15)")
    ap.add_argument("--days", type=float, default=3.0, help="Databento lookback days (default 3)")
    ap.add_argument("--lag-hours", type=float, default=24.0,
                    help="Databento end lag in hours (default 24; recent data needs live plan)")
    ap.add_argument("--start", default="", help="ISO start time (UTC if no zone)")
    ap.add_argument("--end", default="", help="ISO end time (UTC if no zone)")
    ap.add_argument("--minutes", type=float, default=60.0, help="Binance recent window in minutes")
    ap.add_argument("--estimate-only", action="store_true", help="Databento: print cost and stop")
    ap.add_argument("--max-cost", type=float, default=25.0,
                    help="Databento: abort when estimated USD cost is above this (0 = no limit)")
    ap.add_argument("--out", default="live_state/footprint", help="output folder")
    args = ap.parse_args(argv)

    tfs = sorted({int(x.strip()) for x in str(args.tf).split(",") if x.strip()})
    if not tfs or any(tf <= 0 for tf in tfs):
        print("bad --tf; use minutes such as 1,5,15", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_markets: dict[str, dict[str, list[dict[str, Any]]]] = {}
    source = args.source

    if source == "binance":
        markets = [m.strip().upper() for m in (args.markets or "BTCUSD,ETHUSD").split(",") if m.strip()]
        bad = [m for m in markets if m not in FP.BINANCE]
        if bad:
            print(f"Binance markets must be from {sorted(FP.BINANCE)}; got {bad}", file=sys.stderr)
            return 2
        end_ms = int((time.time() - 30) * 1000)
        start_ms = end_ms - int(args.minutes * 60 * 1000)
        print(f"Binance aggTrades {start_ms}..{end_ms} UTC", flush=True)
        for market in markets:
            symbol = FP.BINANCE[market]
            try:
                trades = binance_agg_trades(symbol, start_ms, end_ms)
            except Exception as exc:  # noqa: BLE001
                print(f"{market}: Binance read failed: {_safe_err(exc)}", file=sys.stderr)
                return 1
            for tf in tfs:
                bars = FP.build_bars(trades, tf * 60)
                FP.save_market_bars(out_dir / f"{market}_{tf}m.json", market, tf * 60, bars,
                                    source="binance")
                state_markets.setdefault(market, {})[str(tf * 60)] = bars
                _summary(market, tf, bars, len(trades))
        FP.write_state(out_dir / "footprint_state.json", {
            "updated": time.time(), "source": "binance", "start_ms": start_ms,
            "end_ms": end_ms, "markets": state_markets,
        })
        print(f"saved {out_dir / 'footprint_state.json'}", flush=True)
        return 0

    if not os.getenv("DATABENTO_API_KEY", "").strip():
        print("DATABENTO_API_KEY is not set. Sign up at https://databento.com/signup, "
              "then save the key as the DATABENTO_API_KEY secret.", file=sys.stderr)
        return 2
    markets = [m.strip().upper() for m in (args.markets or ",".join(FP.CME)).split(",") if m.strip()]
    bad = [m for m in markets if m not in FP.CME]
    if bad:
        print(f"Databento markets must be from {sorted(FP.CME)}; got {bad}", file=sys.stderr)
        return 2
    end = _parse_dt(args.end) or (datetime.now(timezone.utc) - timedelta(hours=args.lag_hours))
    start = _parse_dt(args.start) or (end - timedelta(days=args.days))
    if end <= start:
        print("end must be after start", file=sys.stderr)
        return 2
    print(f"Databento {FP.DATASET} trades {start.isoformat()} .. {end.isoformat()}", flush=True)

    costs: dict[str, float] = {}
    for market in markets:
        try:
            cost, _ = FP.fetch_historical(market, start, end, estimate_only=True)
        except Exception as exc:  # noqa: BLE001
            print(f"{market}: cost estimate failed: {_safe_err(exc)}", file=sys.stderr)
            print("Hint: historical data must be at least 24 hours old unless you have a live plan; "
                  "try --lag-hours 24 or an older --end.", file=sys.stderr)
            return 1
        costs[market] = cost
        print(f"  {market:8s} {FP.cme_symbol(market)[0]:8s} estimated ${cost:.4f}", flush=True)
    total = sum(costs.values())
    print(f"estimated total: ${total:.4f}", flush=True)
    if args.estimate_only:
        return 0
    if args.max_cost > 0 and total > args.max_cost:
        print(f"estimated cost ${total:.4f} is above --max-cost ${args.max_cost:.2f}; "
              "raise --max-cost or lower --days.", file=sys.stderr)
        return 2

    for market in markets:
        try:
            cost, trades = FP.fetch_historical(market, start, end)
        except Exception as exc:  # noqa: BLE001
            print(f"{market}: download failed: {_safe_err(exc)}", file=sys.stderr)
            return 1
        info = FP.CME[market]
        print(f"{market}: {len(trades)} trades, cost ${cost:.4f}", flush=True)
        for tf in tfs:
            bars = FP.build_bars(trades, tf * 60, tick_size=info["tick"], flip=info["flip"])
            FP.save_market_bars(out_dir / f"{market}_{tf}m.json", market, tf * 60, bars,
                                source="databento")
            state_markets.setdefault(market, {})[str(tf * 60)] = bars
            _summary(market, tf, bars, len(trades))
    FP.write_state(out_dir / "footprint_state.json", {
        "updated": time.time(), "source": "databento",
        "start": start.isoformat(), "end": end.isoformat(), "markets": state_markets,
    })
    print(f"saved {out_dir / 'footprint_state.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

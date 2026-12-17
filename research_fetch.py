"""Fetch OHLCV bars for the multi-timeframe strategy research set.

Sources:
  * Binance mirror (data-api.binance.vision): crypto 1s / 1m / 3m / 4h / 1d
  * Yahoo Finance: futures + FX 1m / 5m / 15m / 1h / 1d, and 4h resampled from 1h

Writes data/research_cache/{NAME}.json (list of bars) + manifest.json.
Stdlib only, Python 3.11 compatible.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "research_cache"
MANIFEST = OUT / "manifest.json"

BINANCE_URL = "https://data-api.binance.vision/api/v3/klines"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"

CRYPTO = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
          "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
# (timeframe, seconds per bar, target bars)
CRYPTO_TFS = [("1s", 1, 3600), ("1m", 60, 5000), ("3m", 180, 3000),
              ("4h", 14400, 3000), ("1d", 86400, 1500)]

YAHOO = [("ES=F", "futures"), ("NQ=F", "futures"), ("GC=F", "futures"),
         ("CL=F", "futures"), ("EURUSD=X", "fx"), ("GBPUSD=X", "fx")]
# timeframe, yahoo interval, range, seconds per bar
YAHOO_TFS = [("1m", "1m", "7d", 60), ("5m", "5m", "60d", 300), ("15m", "15m", "60d", 900),
             ("1h", "1h", "730d", 3600), ("1d", "1d", "10y", 86400)]

UA = {"User-Agent": "Mozilla/5.0"}


def _get_json(url: str, timeout: int = 20, headers: dict | None = None, retries: int = 3):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers or UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"request failed: {url[:120]}: {last}")


def _clean(bars: list[dict]) -> list[dict]:
    out = []
    seen = set()
    for b in bars:
        try:
            t = int(b["t"])
            o, h, l, c = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
            v = float(b.get("v", 0.0) or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if t <= 0 or not all(math.isfinite(x) for x in (o, h, l, c, v)):
            continue
        if h < l or o <= 0 or h <= 0 or l <= 0 or c <= 0:
            continue
        if t in seen:
            continue
        seen.add(t)
        out.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v})
    out.sort(key=lambda x: x["t"])
    return out


def fetch_binance(symbol: str, interval: str, bars: int) -> list[dict]:
    now_ms = int(time.time() * 1000)
    end = None
    got: list[dict] = []
    for _ in range(bars // 1000 + 4):
        url = f"{BINANCE_URL}?symbol={symbol}&interval={interval}&limit=1000"
        if end is not None:
            url += f"&endTime={end}"
        rows = _get_json(url)
        if not rows:
            break
        chunk = []
        for r in rows:
            close_time = int(r[6])
            if close_time > now_ms:
                continue  # still forming
            chunk.append({"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
                          "l": float(r[3]), "c": float(r[4]), "v": float(r[5])})
        got.extend(chunk)
        oldest = min(int(r[0]) for r in rows)
        end = oldest - 1
        if len(got) >= bars:
            break
        if len(rows) < 1000:
            break
        time.sleep(0.08)
    got = _clean(got)
    return got[-bars:]


def _yahoo_bars(symbol: str, interval: str, rng: str) -> list[dict]:
    url = f"{YAHOO_URL.format(sym=symbol)}?interval={interval}&range={rng}"
    data = _get_json(url)
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return []
    res = result[0]
    stamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []
    now_s = int(time.time())
    bars = []
    for i, ts in enumerate(stamps):
        try:
            o = opens[i]
            h = highs[i]
            l = lows[i]
            c = closes[i]
        except IndexError:
            continue
        if None in (o, h, l, c):
            continue
        v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        if int(ts) > now_s + 60:
            continue
        bars.append({"t": int(ts) * 1000, "o": float(o), "h": float(h),
                     "l": float(l), "c": float(c), "v": float(v)})
    return _clean(bars)


def resample(bars: list[dict], seconds: int) -> list[dict]:
    if not bars:
        return []
    width = seconds * 1000
    out: list[dict] = []
    cur_key = None
    cur = None
    for b in bars:
        key = b["t"] // width
        if key != cur_key:
            if cur is not None:
                out.append(cur)
            cur_key = key
            cur = {"t": key * width, "o": b["o"], "h": b["h"], "l": b["l"],
                   "c": b["c"], "v": b["v"]}
        else:
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
            cur["v"] += b["v"]
    if cur is not None:
        out.append(cur)
    return out


def save(name: str, symbol: str, asset: str, tf: str, bars: list[dict], manifest: list[dict]) -> bool:
    f = OUT / f"{name}.json"
    if f.exists():
        try:
            bars = json.loads(f.read_text())
            if len(bars) >= 200:
                manifest.append({
                    "name": name, "symbol": symbol, "asset_class": asset, "timeframe": tf,
                    "bars": len(bars), "start_ms": bars[0]["t"], "end_ms": bars[-1]["t"],
                })
                print(f"cached {name:20s} {len(bars):5d} bars")
                return True
        except Exception:  # noqa: BLE001
            pass
    bars = _clean(bars)
    if len(bars) < 200:
        print(f"SKIP {name}: only {len(bars)} bars")
        return False
    (OUT / f"{name}.json").write_text(json.dumps(bars, separators=(",", ":")))
    manifest.append({
        "name": name, "symbol": symbol, "asset_class": asset, "timeframe": tf,
        "bars": len(bars), "start_ms": bars[0]["t"], "end_ms": bars[-1]["t"],
    })
    print(f"ok {name:22s} {len(bars):5d} bars  {bars[0]['t']} .. {bars[-1]['t']}")
    return True


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    failures: list[str] = []

    def cached(name: str) -> bool:
        return (OUT / f"{name}.json").exists()

    # --- Binance crypto ---
    for sym in CRYPTO:
        for tf, _secs, target in CRYPTO_TFS:
            name = f"{sym}_{tf}"
            if cached(name):
                save(name, sym, "crypto", tf, [], manifest)
                continue
            try:
                bars = fetch_binance(sym, tf, target)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {exc}")
                print(f"FAIL {name}: {exc}")
                continue
            if not save(name, sym, "crypto", tf, bars, manifest):
                failures.append(f"{name}: too few bars")

    # --- Yahoo futures / fx ---
    for sym, asset in YAHOO:
        base = sym.replace("=", "_").replace(".", "_")
        hourly: list[dict] = []
        for tf, iv, rng, secs in YAHOO_TFS:
            name = f"{base}_{tf}"
            if cached(name):
                if tf == "1h":
                    hourly = json.loads((OUT / f"{name}.json").read_text())
                save(name, sym, asset, tf, [], manifest)
                continue
            try:
                bars = _yahoo_bars(sym, iv, rng)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {exc}")
                print(f"FAIL {name}: {exc}")
                continue
            if tf == "1h":
                hourly = bars
            if not save(name, sym, asset, tf, bars, manifest):
                failures.append(f"{name}: too few bars")
        # 4h resampled from 1h
        name = f"{base}_4h"
        if cached(name):
            save(name, sym, asset, "4h", [], manifest)
        elif hourly:
            bars4 = resample(hourly, 14400)
            if not save(name, sym, asset, "4h", bars4, manifest):
                failures.append(f"{name}: too few bars")

    manifest.sort(key=lambda m: (m["asset_class"], m["symbol"], m["timeframe"]))
    MANIFEST.write_text(json.dumps(manifest, indent=1))
    print(f"\nTOTAL datasets: {len(manifest)}  failures: {len(failures)}")
    if failures:
        print("FAILURES:")
        for f in failures:
            print(" -", f)
    times = {}
    for m in manifest:
        times[m["timeframe"]] = times.get(m["timeframe"], 0) + 1
    print("by timeframe:", times)


if __name__ == "__main__":
    main()

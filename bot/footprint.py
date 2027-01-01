"""True footprint data from real exchange trades.

Footprint = traded buy volume and sold volume at each price inside a bar.

Sources
  * Dukascopy tick feed (free, no key, all 7 markets): bid/ask tick volume for
    NAS100, SPX500, US30, XAUUSD, EURUSD, GBPUSD and USDJPY. This is a CFD/spot
    proxy, not CME futures. Finished UTC hours are fetched; the live feed is
    delayed until each hour closes.
  * tickstream.xyz free Delayed plan: real CME futures trade tape with buy/sell
    aggressor side for NQ, ES, YM, GC, 6E, 6B and 6J (15-minute delay, 7-day
    history). Needs ``TICKSTREAM_API_KEY``. The bot maps the same markets as
    the CME futures below.
  * Databento ``GLBX.MDP3`` ``trades``: every CME Globex trade with its
    aggressor side. ``B`` = buyer aggressor, ``A`` = seller aggressor, ``N`` =
    no side (for example implied trades). The bot's markets map to CME futures:
    NAS100->NQ, SPX500->ES, US30->YM, XAUUSD->GC, EURUSD->6E, GBPUSD->6B,
    USDJPY->6J (6J is JPY per USD, so buy/sell sides are flipped for USDJPY).
    Needs ``DATABENTO_API_KEY``. Historical pulls use Databento credits; live
    streaming needs a Databento Standard subscription.
  * Binance public ``aggTrades`` (free, no key) for crypto BTCUSD/ETHUSD. The
    ``m`` flag means "buyer is maker": True is a sell aggressor, False is a
    buy aggressor.
  * TradeLocker ``/trade/depth`` returns resting bids and asks. That is order
    book liquidity, not traded volume, so it is not used as footprint.

The live feed keeps completed footprint bars in ``footprint_state.json`` in the
bot storage folder. ``aligned()`` matches those bars to broker bar timestamps so
the order-flow rules can use real footprint delta when it is present.
"""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np

log = logging.getLogger(__name__)

DATASET = "GLBX.MDP3"
DEFAULT_TFS = (300, 900)       # 5m and 15m footprint bars
DEFAULT_STYLE = "c"            # calendar continuous front month: NQ.c.0
VALUE_AREA = 0.70
LIVE_KEEP = 40                 # completed bars kept per market/timeframe

# market -> CME Globex root, tick size, and side flip (USDJPY is quoted inverted)
CME: dict[str, dict[str, Any]] = {
    "NAS100": {"root": "NQ", "tick": 0.25, "flip": False},
    "SPX500": {"root": "ES", "tick": 0.25, "flip": False},
    "US30": {"root": "YM", "tick": 1.0, "flip": False},
    "XAUUSD": {"root": "GC", "tick": 0.1, "flip": False},
    "EURUSD": {"root": "6E", "tick": 0.00005, "flip": False},
    "GBPUSD": {"root": "6B", "tick": 0.0001, "flip": False},
    "USDJPY": {"root": "6J", "tick": 0.0000005, "flip": True},
}
BINANCE: dict[str, str] = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}

# Free Dukascopy tick feed (no key). Bid/ask tick volume for all 7 markets.
# The feed is a CFD/spot proxy, not CME futures; prices are Dukascopy quotes.
DUKASCOPY: dict[str, dict[str, Any]] = {
    "NAS100": {"code": "USATECH.IDX-USD", "tick": 0.25, "flip": False},
    "SPX500": {"code": "USA500.IDX-USD", "tick": 0.25, "flip": False},
    "US30": {"code": "USA30.IDX-USD", "tick": 1.0, "flip": False},
    "XAUUSD": {"code": "XAU-USD", "tick": 0.1, "flip": False},
    "EURUSD": {"code": "EUR-USD", "tick": 0.00005, "flip": False},
    "GBPUSD": {"code": "GBP-USD", "tick": 0.0001, "flip": False},
    "USDJPY": {"code": "USD-JPY", "tick": 0.01, "flip": False},
}

# tickstream.xyz free 'Delayed' plan: real CME futures ticks, 15-minute delay,
# 7-day history, 10 symbols, one connection. Needs TICKSTREAM_API_KEY.
TICKSTREAM: dict[str, dict[str, Any]] = {
    "NAS100": {"root": "NQ", "tick": 0.25, "flip": False},
    "SPX500": {"root": "ES", "tick": 0.25, "flip": False},
    "US30": {"root": "YM", "tick": 1.0, "flip": False},
    "XAUUSD": {"root": "GC", "tick": 0.1, "flip": False},
    "EURUSD": {"root": "6E", "tick": 0.00005, "flip": False},
    "GBPUSD": {"root": "6B", "tick": 0.0001, "flip": False},
    "USDJPY": {"root": "6J", "tick": 0.0000005, "flip": True},
}
DUKASCOPY_API = "https://jetta.dukascopy.com/v1/ticks"
TICKSTREAM_API = "https://api.tick-stream.xyz/v1"
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/124.0.0.0 Safari/537.36")


def _mkt(market: str) -> str:
    return str(market or "").strip().upper()


def _base_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    return p.parent if p.suffix else p


def state_path() -> Path:
    return _base_dir() / "footprint_state.json"


def cme_symbol(market: str) -> tuple[str, str]:
    """Return (Databento symbol, stype_in) for a bot market.

    The optional env override ``DATABENTO_SYMBOL_<MARKET>`` (for example
    ``DATABENTO_SYMBOL_NAS100=NQH7``) pins a raw contract month.
    """
    m = _mkt(market)
    raw = os.getenv(f"DATABENTO_SYMBOL_{m}", "").strip()
    if raw:
        return raw, "raw_symbol"
    info = CME.get(m)
    if info is None:
        raise ValueError(f"no CME footprint symbol for market {market!r}")
    style = os.getenv("DATABENTO_CONTINUOUS", DEFAULT_STYLE).strip() or DEFAULT_STYLE
    return f"{info['root']}.{style}.0", "continuous"


def _ts_ms(value: Any) -> float:
    """Convert s/ms/us/ns epoch values, datetimes or pandas timestamps to ms."""
    if hasattr(value, "to_pydatetime"):
        try:
            value = value.to_pydatetime()
        except Exception:  # noqa: BLE001
            pass
    if isinstance(value, datetime):
        return value.timestamp() * 1000.0
    x = float(value)
    if x > 1e17:          # nanoseconds
        return x / 1e6
    if x > 1e14:          # microseconds
        return x / 1e3
    if x > 1e9 and x < 1e11:   # seconds
        return x * 1000.0
    return x              # milliseconds


def _side_sign(raw: Any) -> int:
    """+1 buyer aggressor, -1 seller aggressor, 0 unknown/no side."""
    if isinstance(raw, bool):
        # Binance aggTrades 'm': buyer is maker -> sell aggressor.
        return -1 if raw else 1
    if isinstance(raw, (int, float)):
        return 1 if raw > 0 else (-1 if raw < 0 else 0)
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "ignore")
    s = str(raw).strip().upper()
    if s in ("B", "BID", "BUY", "BUYER"):
        return 1
    if s in ("A", "ASK", "S", "SELL", "SELLER"):
        return -1
    return 0


def _new_raw(bucket: int, px: float) -> dict[str, Any]:
    return {"t": int(bucket), "o": px, "h": px, "l": px, "c": px, "v": 0.0,
            "buy": 0.0, "sell": 0.0, "neutral": 0.0, "trades": 0, "_levels": {}}


def _tick_index(price: float, tick_size: float | None) -> tuple[int, float]:
    if tick_size and tick_size > 0:
        idx = int(round(price / tick_size))
        return idx, idx * tick_size
    idx = int(round(price * 1_000_000_000))
    return idx, idx / 1_000_000_000


def _update_raw(b: dict[str, Any], px: float, size: float, sign: int,
                tick_size: float | None) -> None:
    if px > b["h"]:
        b["h"] = px
    if px < b["l"]:
        b["l"] = px
    b["c"] = px
    b["v"] += size
    b["trades"] += 1
    if sign > 0:
        b["buy"] += size
    elif sign < 0:
        b["sell"] += size
    else:
        b["neutral"] += size
    idx, rounded_px = _tick_index(px, tick_size)
    lv = b["_levels"].get(idx)
    if lv is None:
        lv = [rounded_px, 0.0, 0.0, 0.0]
        b["_levels"][idx] = lv
    if sign > 0:
        lv[1] += size
    elif sign < 0:
        lv[2] += size
    else:
        lv[3] += size


def _finalize_raw(b: dict[str, Any], value_area: float = VALUE_AREA) -> dict[str, Any]:
    levels = []
    for k in sorted(b["_levels"]):
        lv = b["_levels"][k]
        levels.append([round(float(lv[0]), 9), round(float(lv[1]), 4),
                       round(float(lv[2]), 4), round(float(lv[3]), 4)])
    close = float(b["c"])
    # POC = price with the most traded volume; ties go to the level nearest close.
    best = max(levels, key=lambda lv: (lv[1] + lv[2] + lv[3], -abs(lv[0] - close)))
    poc_i = levels.index(best)
    poc_buy, poc_sell, poc_neu = best[1], best[2], best[3]
    total = sum(lv[1] + lv[2] + lv[3] for lv in levels)
    cum = poc_buy + poc_sell + poc_neu
    target = float(value_area) * total
    lo_i = hi_i = poc_i
    while cum < target and (lo_i > 0 or hi_i < len(levels) - 1):
        left = sum(levels[lo_i - 1][1:]) if lo_i > 0 else -1.0
        right = sum(levels[hi_i + 1][1:]) if hi_i < len(levels) - 1 else -1.0
        if right >= left:
            hi_i += 1
            cum += right
        else:
            lo_i -= 1
            cum += left
    buy, sell = float(b["buy"]), float(b["sell"])
    directional = buy + sell
    delta = buy - sell
    poc_dir = poc_buy + poc_sell
    max_lv = max((float(lv[1]) + float(lv[2]) + float(lv[3]) for lv in levels), default=0.0)
    floor_lv = 0.15 * max_lv
    buy_imb_levels = 0
    sell_imb_levels = 0
    for lv in levels:
        lv_buy, lv_sell, lv_neu = float(lv[1]), float(lv[2]), float(lv[3])
        lv_total = lv_buy + lv_sell + lv_neu
        lv_dir = lv_buy + lv_sell
        if lv_total < floor_lv or lv_dir <= 0:
            continue
        if lv_buy / lv_dir >= 0.70:
            buy_imb_levels += 1
        elif lv_sell / lv_dir >= 0.70:
            sell_imb_levels += 1
    return {
        "buy_imb_levels": int(buy_imb_levels), "sell_imb_levels": int(sell_imb_levels),
        "t": int(b["t"]), "o": round(float(b["o"]), 9), "h": round(float(b["h"]), 9),
        "l": round(float(b["l"]), 9), "c": round(close, 9),
        "v": round(float(b["v"]), 4), "buy": round(buy, 4), "sell": round(sell, 4),
        "neutral": round(float(b["neutral"]), 4), "delta": round(delta, 4),
        "delta_ratio": round(delta / directional, 6) if directional > 0 else 0.0,
        "trades": int(b["trades"]),
        "poc": round(float(best[0]), 9),
        "poc_buy": round(float(poc_buy), 4), "poc_sell": round(float(poc_sell), 4),
        "poc_delta": round(float(poc_buy) - float(poc_sell), 4),
        "poc_imb": round((float(poc_buy) - float(poc_sell)) / poc_dir, 6) if poc_dir > 0 else 0.0,
        "vah": round(float(levels[hi_i][0]), 9), "val": round(float(levels[lo_i][0]), 9),
        "levels": levels,
    }


def build_bars(trades: Iterable[Any], tf_seconds: int, *, tick_size: float | None = None,
               flip: bool = False, value_area: float = VALUE_AREA) -> list[dict[str, Any]]:
    """Aggregate trades into footprint bars.

    Each trade is a dict (or 4-item tuple) with:
      ts_event: epoch ns/us/ms (Databento ns or Binance ms)
      price: dollars (float)
      size: contracts or units
      side: 'B' buyer aggressor, 'A' seller aggressor, 'N' unknown
    Returns bars sorted by time, each with per-price [price, buy, sell, neutral]
    levels, total buy/sell volume, delta, POC buy/sell and value area.
    """
    tf_ms = max(1, int(tf_seconds)) * 1000
    raw: dict[int, dict[str, Any]] = {}
    for tr in trades or ():
        if isinstance(tr, dict):
            ts = tr.get("ts_event", tr.get("ts", tr.get("T")))
            price = tr.get("price", tr.get("p"))
            size = tr.get("size", tr.get("qty", tr.get("q")))
            side = tr.get("side", tr.get("m"))
        else:
            ts, price, size, side = tr[0], tr[1], tr[2], tr[3]
        try:
            ts_ms = _ts_ms(ts)
            px = float(price)
            sz = float(size)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(ts_ms) and math.isfinite(px) and math.isfinite(sz)):
            continue
        if px <= 0 or sz <= 0:
            continue
        sign = _side_sign(side)
        if flip:
            sign = -sign
        bucket = int(ts_ms // tf_ms) * tf_ms
        b = raw.get(bucket)
        if b is None:
            b = _new_raw(bucket, px)
            raw[bucket] = b
        _update_raw(b, px, sz, sign, tick_size)
    return [_finalize_raw(raw[t], value_area) for t in sorted(raw)]


def trades_from_databento(store: Iterable[Any]) -> list[dict[str, Any]]:
    """Normalize Databento DBNStore / TradeMsg records into trade dicts."""
    out: list[dict[str, Any]] = []
    for rec in store or ():
        try:
            raw_price = getattr(rec, "price", None)
            if raw_price is None:
                continue
            # Databento DBN prices are fixed-point with 1e-9 scaling.
            price = float(raw_price) / 1_000_000_000.0
            out.append({
                "ts_event": getattr(rec, "ts_event"),
                "price": price,
                "size": float(getattr(rec, "size", 0.0) or 0.0),
                "side": getattr(rec, "side", "N"),
            })
        except (TypeError, ValueError):
            continue
    return out


# --------------------------------------------------------------- Dukascopy ---
def _hour_floor(when: datetime) -> datetime:
    return when.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def dukascopy_code(market: str) -> str:
    m = _mkt(market)
    over = os.getenv(f"DUKASCOPY_CODE_{m}", "").strip()
    if over:
        return over
    info = DUKASCOPY.get(m)
    if info is None:
        raise ValueError(f"no Dukascopy symbol for market {market!r}")
    return str(info["code"])


def dukascopy_url(market: str, when: datetime) -> str:
    h = _hour_floor(when)
    return f"{DUKASCOPY_API}/{dukascopy_code(market)}/{h.year}/{h.month}/{h.day}/{h.hour}"


def _http_bytes(url: str, headers: dict[str, str] | None = None, timeout: float = 30.0) -> bytes:
    hdrs = {"User-Agent": _UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        enc = str(resp.headers.get("Content-Encoding", "")).lower()
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:  # noqa: BLE001
            pass
    return raw


def fetch_dukascopy_hour(market: str, when: datetime, *, timeout: float = 30.0) -> dict[str, Any]:
    """One finished UTC hour of Dukascopy ticks (delta-encoded JSON)."""
    url = dukascopy_url(market, when)
    raw = _http_bytes(url, {"Referer": "https://dukascopy.com/"}, timeout=timeout)
    doc = json.loads(raw.decode("utf-8"))
    return doc if isinstance(doc, dict) else {}


def trades_from_dukascopy(doc: dict[str, Any], *, flip: bool = False,
                          volume_scale: float = 1_000_000.0) -> list[dict[str, Any]]:
    """Decode Dukascopy tick quotes into buy/sell trade rows.

    askVolumes are trades at the ask (buy aggressor), bidVolumes are trades at
    the bid (sell aggressor). The footprint price is the mid quote. Volumes are
    divided by 1e6 like Dukascopy's own SDK (relative size is what matters).

    Some hours publish one fixed volume on every quote (for example 290 ask
    and 220 bid on indices). That is a placeholder, not real size: trusting
    it makes every bar the same positive delta. When both arrays are constant,
    use the tick rule instead (up-tick buys, down-tick sells, flat splits).
    """
    if not isinstance(doc, dict):
        return []
    bid0, ask0 = doc.get("bid"), doc.get("ask")
    if bid0 is None or ask0 is None:
        return []
    try:
        mult = float(doc.get("multiplier") or 0.0)
        t0 = int(doc.get("timestamp") or 0)
    except (TypeError, ValueError):
        return []
    if mult <= 0 or t0 <= 0:
        return []
    row_keys = ("times", "bids", "asks", "bidVolumes", "askVolumes")
    if any(k not in doc for k in row_keys):
        return []
    try:
        bid_i = int(round(float(bid0) / mult))
        ask_i = int(round(float(ask0) / mult))
    except (TypeError, ValueError, OverflowError):
        return []
    def _constant_volumes(seq: Any) -> bool:
        first: float | None = None
        for idx, x in enumerate(seq or ()):
            try:
                v = float(x or 0.0)
            except (TypeError, ValueError):
                return False
            if idx == 0:
                first = v
            elif v != first:
                return False
        return first is not None

    placeholder_volumes = (_constant_volumes(doc.get("bidVolumes"))
                           and _constant_volumes(doc.get("askVolumes")))
    ts = 0
    out: list[dict[str, Any]] = []
    scale = float(volume_scale) if volume_scale else 1.0
    prev_price: float | None = None
    for dtm, db, da, bv, av in zip(doc.get("times") or (), doc.get("bids") or (),
                                   doc.get("asks") or (), doc.get("bidVolumes") or (),
                                   doc.get("askVolumes") or ()):
        try:
            ts += int(dtm)
            bid_i += int(db)
            ask_i += int(da)
            ask_vol = float(av or 0.0)
            bid_vol = float(bv or 0.0)
        except (TypeError, ValueError):
            continue
        price = (bid_i + ask_i) * 0.5 * mult
        if price <= 0 or not math.isfinite(price):
            continue
        # Constant volume arrays are placeholders. Also use the tick rule for
        # equal bid/ask volumes: an up-tick is buying volume and a down-tick is
        # selling volume. Unchanged ticks stay split evenly.
        if placeholder_volumes:
            total = ask_vol + bid_vol
            if total > 0:
                if prev_price is None or price > prev_price:
                    ask_vol, bid_vol = total, 0.0
                elif price < prev_price:
                    ask_vol, bid_vol = 0.0, total
                else:
                    ask_vol = bid_vol = total * 0.5
        elif ask_vol == bid_vol and ask_vol > 0:
            if prev_price is None or price > prev_price:
                ask_vol, bid_vol = ask_vol + bid_vol, 0.0
            elif price < prev_price:
                ask_vol, bid_vol = 0.0, ask_vol + bid_vol
        prev_price = price
        buy_sz = bid_vol if flip else ask_vol
        sell_sz = ask_vol if flip else bid_vol
        buy_sz /= scale
        sell_sz /= scale
        if buy_sz <= 0 and sell_sz <= 0:
            continue
        t_ms = t0 + ts
        if buy_sz > 0:
            out.append({"ts_event": t_ms, "price": price, "size": buy_sz, "side": "B"})
        if sell_sz > 0:
            out.append({"ts_event": t_ms, "price": price, "size": sell_sz, "side": "A"})
    return out


def dukascopy_bars(market: str, start: datetime, end: datetime, tfs: Iterable[int] = DEFAULT_TFS,
                   *, workers: int = 8, progress: Any = None) -> dict[int, list[dict[str, Any]]]:
    """Build footprint bars for one market from free Dukascopy hourly ticks."""
    m = _mkt(market)
    info = DUKASCOPY.get(m)
    if info is None:
        raise ValueError(f"no Dukascopy symbol for market {market!r}")
    tfs = tuple(sorted({int(tf) for tf in tfs}))
    out: dict[int, list[dict[str, Any]]] = {tf: [] for tf in tfs}
    start_ms = start.timestamp() * 1000.0
    end_ms = end.timestamp() * 1000.0
    first = _hour_floor(start)
    last = _hour_floor(end - timedelta(microseconds=1)) if end > start else first
    hours: list[datetime] = []
    cur = first
    while cur <= last:
        hours.append(cur)
        cur += timedelta(hours=1)
    if not hours:
        return out
    done = 0
    for i in range(0, len(hours), 48):
        chunk = hours[i:i + 48]

        def _one(h: datetime) -> dict[str, Any] | None:
            for attempt in range(4):
                try:
                    return fetch_dukascopy_hour(m, h)
                except urllib.error.HTTPError as exc:
                    if exc.code in (400, 404, 422):
                        return None
                    if attempt < 3:
                        time.sleep(0.5 * (attempt + 1))
                    else:
                        log.debug("Dukascopy %s %s HTTP %s", m, h.isoformat(), exc.code)
                except Exception as exc:  # noqa: BLE001 - a shut hour can fail
                    if attempt < 3:
                        time.sleep(0.4 * (attempt + 1))
                    else:
                        log.debug("Dukascopy %s %s failed: %s", m, h.isoformat(), type(exc).__name__)
            return None

        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            docs = list(pool.map(_one, chunk))
        for h, doc in zip(chunk, docs):
            done += 1
            if progress is not None:
                try:
                    progress(done, len(hours), h)
                except Exception:  # noqa: BLE001
                    pass
            if not doc:
                continue
            trades = trades_from_dukascopy(doc, flip=False)
            if not trades:
                continue
            if trades[0]["ts_event"] < start_ms or trades[-1]["ts_event"] >= end_ms:
                trades = [t for t in trades if start_ms <= t["ts_event"] < end_ms]
            for tf in tfs:
                out[tf].extend(build_bars(trades, tf, tick_size=info.get("tick"),
                                          flip=False, value_area=VALUE_AREA))
    for tf in tfs:
        by_t: dict[int, dict[str, Any]] = {}
        for b in out[tf]:
            by_t[int(b["t"])] = b
        out[tf] = [by_t[t] for t in sorted(by_t)]
    return out


# --------------------------------------------------------------- tickstream ---
def tickstream_symbol(market: str) -> str:
    m = _mkt(market)
    over = os.getenv(f"TICKSTREAM_SYMBOL_{m}", "").strip()
    if over:
        return over
    info = TICKSTREAM.get(m)
    if info is None:
        raise ValueError(f"no tickstream symbol for market {market!r}")
    return str(info["root"])


def tickstream_api_key() -> str:
    return os.getenv("TICKSTREAM_API_KEY", "").strip()


def _tsu_of(row: dict[str, Any]) -> int:
    if row.get("tsu") is not None:
        try:
            return int(row["tsu"])
        except (TypeError, ValueError):
            pass
    try:
        ts = float(row.get("ts") or 0.0)
    except (TypeError, ValueError):
        return 0
    if ts > 1e14:
        return int(ts)
    if ts > 1e11:
        return int(ts * 1000.0)
    return int(ts * 1_000_000.0)


def _tickstream_http(url: str, headers: dict[str, str], timeout: float = 35.0) -> bytes:
    """GET a tickstream URL and keep its API error code and message on failure."""
    try:
        return _http_bytes(url, headers=headers, timeout=timeout)
    except urllib.error.HTTPError as exc:
        code = ""
        message = ""
        try:
            body = exc.read(600).decode("utf-8", "replace")
            try:
                doc = json.loads(body)
                err = doc.get("error") if isinstance(doc, dict) else None
                if isinstance(err, dict):
                    code = str(err.get("code") or "")
                    message = str(err.get("message") or "")
                else:
                    message = body
            except Exception:  # noqa: BLE001 - non-JSON error page
                message = body
        except Exception:  # noqa: BLE001 - error body may be unavailable
            pass
        detail = " ".join(x.strip() for x in (code, message) if x and x.strip())[:260]
        raise RuntimeError(f"tickstream HTTP {exc.code}" +
                           (f": {detail}" if detail else "")) from None


def tickstream_ticks(market: str, start_ms: int, end_ms: int, *, key: str | None = None,
                     max_ticks: int = 500_000, after_tsu: int = 0) -> list[dict[str, Any]]:
    """Free tickstream REST ticks for one market (15-minute delayed on free plan)."""
    token = key if key is not None else tickstream_api_key()
    if not token:
        raise RuntimeError("TICKSTREAM_API_KEY is not set")
    sym = tickstream_symbol(market)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    out: list[dict[str, Any]] = []
    # Work in whole Unix seconds like the API does; end includes its whole
    # second. This keeps start strictly before end on every request.
    start_sec = int(start_ms) // 1000
    end_sec = int(end_ms) // 1000
    if end_sec <= start_sec:
        return out
    cur_sec = start_sec
    while cur_sec <= end_sec and len(out) < max_ticks:
        stop_sec = min(end_sec, cur_sec + 3600)
        window_sec = cur_sec
        guard = 0
        while guard < 20 and len(out) < max_ticks:
            guard += 1
            # A single remaining second still needs start < end; ask one second
            # past it and drop that extra second in the row filter below.
            end_param = stop_sec if window_sec < stop_sec else stop_sec + 1
            params = {
                "symbol": sym, "start": int(window_sec),
                "end": int(end_param), "limit": 10000, "order": "asc",
            }
            url = f"{TICKSTREAM_API}/ticks?" + urllib.parse.urlencode(params)
            try:
                raw = _tickstream_http(url, headers, timeout=35)
            except RuntimeError as exc:
                if "bad_range" in str(exc).lower():
                    # The free plan clamps end to its latest delayed tick; when
                    # no newer tick exists yet, start can reach the clamped end.
                    # Treat that as end of data, not a feed error.
                    return out
                raise RuntimeError(f"{exc} [symbol={sym} start={window_sec} end={end_param}]"
                                   ) from None
            doc = json.loads(raw.decode("utf-8"))
            rows = doc.get("ticks") if isinstance(doc, dict) else doc
            if not isinstance(rows, list) or not rows:
                break
            last_tsu = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                tsu = _tsu_of(row)
                # Track the page's last tick even when it is a duplicate of
                # the previous poll, so pagination can still move forward.
                last_tsu = max(last_tsu, tsu)
                if tsu <= after_tsu:
                    continue
                t_sec = int(tsu // 1_000_000)
                if t_sec < window_sec or t_sec > stop_sec or t_sec < start_sec or t_sec > end_sec:
                    continue
                try:
                    price = float(row.get("price"))
                    size = float(row.get("size"))
                except (TypeError, ValueError):
                    continue
                if price <= 0 or size <= 0:
                    continue
                side = str(row.get("side", "unknown"))
                # Identical rows are separate fills: never drop duplicates.
                out.append({"ts_event": tsu / 1000.0, "tsu": tsu, "price": price,
                            "size": size, "side": side})
            truncated = bool(doc.get("truncated")) if isinstance(doc, dict) else False
            if not truncated or last_tsu <= 0:
                break
            last_sec = int(last_tsu // 1_000_000)
            # Docs: when truncated, discard the last second from this page and
            # request again from that second, so every fill in it arrives once.
            keep = [r for r in out if int(r["tsu"]) // 1_000_000 < last_sec]
            if len(keep) == len(out):
                # All rows sit in the last second; move past it so the loop ends.
                next_sec = last_sec + 1
            else:
                out = keep
                next_sec = last_sec
            if next_sec <= window_sec:
                next_sec = window_sec + 1
            if next_sec > stop_sec:
                break
            window_sec = next_sec
        cur_sec = stop_sec + 1
    return out


def tickstream_bars(market: str, start: datetime, end: datetime, tfs: Iterable[int] = DEFAULT_TFS,
                    *, key: str | None = None) -> dict[int, list[dict[str, Any]]]:
    m = _mkt(market)
    info = TICKSTREAM.get(m)
    if info is None:
        raise ValueError(f"no tickstream symbol for market {market!r}")
    tfs = tuple(sorted({int(tf) for tf in tfs}))
    trades = tickstream_ticks(m, int(start.timestamp() * 1000), int(end.timestamp() * 1000), key=key)
    out: dict[int, list[dict[str, Any]]] = {}
    for tf in tfs:
        out[tf] = build_bars(trades, tf, tick_size=info.get("tick"),
                             flip=bool(info.get("flip")), value_area=VALUE_AREA)
    return out


# --------------------------------------------------------------- Databento ---
def _key() -> str:
    key = os.getenv("DATABENTO_API_KEY", "").strip()
    if not key:
        raise RuntimeError("DATABENTO_API_KEY is not set")
    return key


def _make_historical(key: str):
    import databento as db
    return db.Historical(key)


def _make_live(key: str):
    import databento as db
    return db.Live(key)


def fetch_historical(market: str, start: Any, end: Any, *, estimate_only: bool = False,
                     client: Any = None) -> tuple[float, list[dict[str, Any]]]:
    """Databento CME trades for one market. Returns (cost_usd, trades)."""
    symbol, stype = cme_symbol(market)
    cli = client if client is not None else _make_historical(_key())
    cost = float(cli.metadata.get_cost(
        dataset=DATASET, start=start, end=end, symbols=[symbol], schema="trades", stype_in=stype,
    ))
    if estimate_only:
        return cost, []
    store = cli.timeseries.get_range(
        dataset=DATASET, start=start, end=end, symbols=[symbol], schema="trades", stype_in=stype,
    )
    return cost, trades_from_databento(store)


# -------------------------------------------------------------------- store ---
STATE_KEEP = 3000


def compact_bar(b: dict[str, Any]) -> dict[str, Any]:
    """Drop the per-price ladder for cloud state; summary fields are enough to align."""
    return {k: v for k, v in b.items() if k != "levels"} if isinstance(b, dict) else {}


def compact_bars(bars: list[dict[str, Any]], keep: int = STATE_KEEP) -> list[dict[str, Any]]:
    rows = [compact_bar(b) for b in (bars or []) if isinstance(b, dict)]
    rows.sort(key=lambda b: int(b.get("t", 0) or 0))
    return rows[-int(keep):] if keep and keep > 0 else rows


def write_state(path: Path | str, payload: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(p)


def read_state(path: Path | str | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else state_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


_CACHE: dict[str, Any] = {"path": "", "stamp": None, "data": {}}


def state_stamp(path: Path | str | None = None) -> tuple[int, int]:
    """(mtime_ns, size) of the footprint state file; (0, 0) when it is missing."""
    p = Path(path) if path is not None else state_path()
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def load_state(path: Path | str | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else state_path()
    try:
        st = p.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    key = str(p)
    if _CACHE.get("path") == key and _CACHE.get("stamp") == stamp:
        return _CACHE.get("data") or {}
    data = read_state(p)
    _CACHE.update({"path": key, "stamp": stamp, "data": data})
    return data


def load_bars(market: str, tf_seconds: int, path: Path | str | None = None) -> list[dict[str, Any]]:
    st = load_state(path)
    m = _mkt(market)
    tf = str(int(tf_seconds))
    markets = st.get("markets")
    if isinstance(markets, dict):
        per = markets.get(m) or markets.get(market)
        if isinstance(per, dict):
            bars = per.get(tf) or per.get(int(tf_seconds))
            return bars if isinstance(bars, list) else []
    if _mkt(st.get("market", "")) == m and str(st.get("tf")) == tf:
        bars = st.get("bars")
        return bars if isinstance(bars, list) else []
    return []


def save_market_bars(path: Path | str, market: str, tf_seconds: int, bars: list[dict[str, Any]],
                     source: str = "databento") -> None:
    write_state(path, {"market": _mkt(market), "tf": int(tf_seconds), "source": source,
                       "updated": time.time(), "bars": bars})


def aligned(market: str, tf_seconds: int, timestamps_ms: Iterable[Any],
            path: Path | str | None = None) -> dict[str, np.ndarray]:
    """Footprint fields matched to bar open timestamps (ms)."""
    ts = np.asarray(list(timestamps_ms), dtype=np.int64)
    n = len(ts)
    keys = ("buy", "sell", "delta", "delta_ratio", "v", "poc_imb", "poc_delta",
            "buy_levels", "sell_levels", "poc", "vah", "val")
    out = {k: np.zeros(n, dtype=float) for k in keys}
    out["has"] = np.zeros(n, dtype=bool)
    bars = load_bars(market, tf_seconds, path=path)
    if not bars or n == 0:
        return out
    tf_ms = max(1, int(tf_seconds)) * 1000
    by_t: dict[int, dict[str, Any]] = {}
    for b in bars:
        if isinstance(b, dict):
            try:
                by_t[int(float(b.get("t", 0))) // tf_ms * tf_ms] = b
            except (TypeError, ValueError):
                continue
    for i in range(n):
        b = by_t.get(int(ts[i]) // tf_ms * tf_ms)
        if b is None:
            continue
        out["has"][i] = True
        for k in keys:
            src = {"buy_levels": "buy_imb_levels", "sell_levels": "sell_imb_levels"}.get(k, k)
            try:
                out[k][i] = float(b.get(src, 0.0) or 0.0)
            except (TypeError, ValueError):
                out[k][i] = 0.0
    return out


def has_bar(market: str, tf_seconds: int, t_ms: Any,
            path: Path | str | None = None) -> bool:
    """True when the footprint state holds a completed bar at this bucket."""
    tf_ms = max(1, int(tf_seconds)) * 1000
    try:
        want = int(float(t_ms)) // tf_ms * tf_ms
    except (TypeError, ValueError):
        return False
    for b in load_bars(market, tf_seconds, path=path):
        if not isinstance(b, dict):
            continue
        try:
            if int(float(b.get("t", 0))) // tf_ms * tf_ms == want:
                return True
        except (TypeError, ValueError):
            continue
    return False


def footprint_arrays(bars: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    """Aligned-style footprint arrays from footprint bars themselves (for scans)."""
    n = len(bars)
    keys = ("buy", "sell", "delta", "delta_ratio", "v", "poc_imb", "poc_delta",
            "buy_levels", "sell_levels", "poc", "vah", "val")
    out = {k: np.zeros(n, dtype=float) for k in keys}
    out["has"] = np.zeros(n, dtype=bool)
    for i, b in enumerate(bars):
        if not isinstance(b, dict) or "delta_ratio" not in b:
            continue
        out["has"][i] = True
        for k in keys:
            src = {"buy_levels": "buy_imb_levels", "sell_levels": "sell_imb_levels"}.get(k, k)
            try:
                out[k][i] = float(b.get(src, 0.0) or 0.0)
            except (TypeError, ValueError):
                out[k][i] = 0.0
    return out


def latest_poc(market: str, tf_seconds: int,
               path: Path | str | None = None) -> dict[str, Any] | None:
    """Newest completed footprint bar with a valid POC for this market/timeframe."""
    for b in reversed(load_bars(market, tf_seconds, path=path)):
        if not isinstance(b, dict):
            continue
        try:
            poc = float(b.get("poc") or 0.0)
            vah = float(b.get("vah") or 0.0)
            val = float(b.get("val") or 0.0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(poc) and poc > 0):
            continue
        return {"market": _mkt(market), "tf": int(tf_seconds),
                "t": int(b.get("t", 0) or 0), "poc": poc, "vah": vah, "val": val,
                "high": float(b.get("h") or 0.0), "low": float(b.get("l") or 0.0)}
    return None


# --------------------------------------------------------------- live feed ---
def _source_info(source: str, market: str) -> dict[str, Any]:
    m = _mkt(market)
    if source == "dukascopy":
        return DUKASCOPY.get(m, {})
    if source == "tickstream":
        return TICKSTREAM.get(m, {})
    return CME.get(m, {})


class _MarketAgg:
    """Incremental footprint bars for one market across several timeframes."""

    def __init__(self, market: str, tfs: Iterable[int] = DEFAULT_TFS, *,
                 tick: float | None = None, flip: bool | None = None, source: str = "databento"):
        m = _mkt(market)
        info = _source_info(source, m)
        self.market = m
        self.tfs = tuple(int(x) for x in tfs)
        self.tick = float(tick if tick is not None else (info.get("tick") or 0.0)) or None
        self.flip = bool(info.get("flip")) if flip is None else bool(flip)
        self.cur: dict[int, dict[str, Any] | None] = {tf: None for tf in self.tfs}
        self.done: dict[int, deque] = {tf: deque(maxlen=LIVE_KEEP) for tf in self.tfs}

    def add(self, ts_ms: float, price: float, size: float, sign: int) -> None:
        if self.flip:
            sign = -sign
        for tf in self.tfs:
            tf_ms = tf * 1000
            bucket = int(ts_ms // tf_ms) * tf_ms
            cur = self.cur[tf]
            if cur is None or cur["t"] != bucket:
                if cur is not None:
                    self.done[tf].append(_finalize_raw(cur))
                cur = _new_raw(bucket, price)
                self.cur[tf] = cur
            _update_raw(cur, price, size, sign, self.tick)

    def flush(self, now_ms: float) -> None:
        for tf in self.tfs:
            cur = self.cur[tf]
            if cur is not None and now_ms >= cur["t"] + tf * 1000:
                self.done[tf].append(_finalize_raw(cur))
                self.cur[tf] = None

    def snapshot(self, now_ms: float | None = None,
                 include_forming: bool = True) -> dict[int, list[dict[str, Any]]]:
        if now_ms is not None:
            self.flush(float(now_ms))
        out: dict[int, list[dict[str, Any]]] = {}
        for tf in self.tfs:
            bars = list(self.done[tf])
            cur = self.cur[tf]
            if include_forming and cur is not None:
                bars.append(_finalize_raw(cur))
            out[tf] = bars
        return out


class FootprintFeed:
    """Live footprint feed: Databento, tickstream free or Dukascopy free."""

    def __init__(self, markets: Iterable[str] | None = None, key: str | None = None,
                 tfs: Iterable[int] = DEFAULT_TFS, *, source: str = "databento",
                 backfill_hours: float | None = None, poll_seconds: float | None = None):
        self.source = str(source or "databento").strip().lower()
        default_markets = DUKASCOPY.keys() if self.source == "dukascopy" else CME.keys()
        self.markets = tuple(_mkt(m) for m in (markets or default_markets))
        if self.source == "tickstream":
            fallback_key = tickstream_api_key()
        elif self.source == "databento":
            fallback_key = os.getenv("DATABENTO_API_KEY", "").strip()
        else:
            fallback_key = ""
        self.key = key if key is not None else fallback_key
        self.aggs = {m: _MarketAgg(m, tfs, source=self.source) for m in self.markets}
        self.backfill_hours = float(backfill_hours if backfill_hours is not None else
                                    os.getenv("FOOTPRINT_BACKFILL_HOURS", "12"))
        self.poll_seconds = float(poll_seconds if poll_seconds is not None else
                                  os.getenv("FOOTPRINT_POLL_SECONDS", "20"))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self._started = False
        self._connected: set[str] = set()
        self._errors: list[str] = []
        self.started_at = 0.0
        self.last_write = 0.0

    def start(self) -> None:
        if self._started:
            return
        if self.source in ("databento", "tickstream") and not self.key:
            env_name = "DATABENTO_API_KEY" if self.source == "databento" else "TICKSTREAM_API_KEY"
            raise RuntimeError(f"{env_name} is not set")
        self._started = True
        self._stop.clear()
        self.started_at = time.time()
        for market in self.markets:
            threading.Thread(target=self._run_market, args=(market,), daemon=True,
                             name=f"footprint-{self.source}-{market}").start()
        threading.Thread(target=self._writer_loop, daemon=True, name="footprint-writer").start()
        log.info("Footprint live feed (%s) started for %s", self.source, ",".join(self.markets))

    def _feed_error(self, market: str, exc: Exception, mask: str = "") -> None:
        text = str(exc)[:160]
        for secret in (self.key, mask):
            if secret and secret in text:
                text = text.replace(secret, "***")
        msg = f"{market}: {type(exc).__name__}: {text}"
        with self._lock:
            if msg not in self._errors:
                self._errors.append(msg)
                self._errors = self._errors[-8:]
        log.warning("Footprint live feed error %s", msg)

    def _run_market(self, market: str) -> None:
        if self.source == "dukascopy":
            self._run_dukascopy(market)
        elif self.source == "tickstream":
            self._run_tickstream(market)
        else:
            self._run_databento(market)

    def _run_databento(self, market: str) -> None:
        backoff = 10.0
        while not self._stop.is_set():
            client = None
            try:
                symbol, stype = cme_symbol(market)
                client = _make_live(self.key)
                client.subscribe(dataset=DATASET, schema="trades", symbols=[symbol], stype_in=stype)
                client.add_callback(lambda rec, m=market: self._ingest_record(m, rec))
                client.start()
                with self._lock:
                    self._connected.add(market)
                backoff = 10.0
                while not self._stop.wait(0.5):
                    pass
            except Exception as exc:  # noqa: BLE001 - keep other markets alive
                with self._lock:
                    self._connected.discard(market)
                self._feed_error(market, exc)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2.0, 300.0)
            finally:
                if client is not None:
                    for fn in ("stop", "terminate"):
                        try:
                            getattr(client, fn)()
                        except Exception:  # noqa: BLE001
                            pass

    def _run_dukascopy(self, market: str) -> None:
        """Poll free finished Dukascopy hours and ingest their ticks."""
        backoff = 10.0
        hours_done: set[int] = set()
        while not self._stop.is_set():
            try:
                now = datetime.now(timezone.utc)
                last_complete = _hour_floor(now) - timedelta(hours=1)
                if not hours_done:
                    n_hours = max(1, int(round(self.backfill_hours)))
                    start_hour = last_complete - timedelta(hours=n_hours - 1)
                    todo = [start_hour + timedelta(hours=i) for i in range(n_hours)]
                else:
                    todo = [last_complete]
                    if int(last_complete.timestamp()) in hours_done:
                        todo = []
                fetched_any = False
                for h in todo:
                    if self._stop.is_set():
                        break
                    hkey = int(h.timestamp())
                    try:
                        doc = fetch_dukascopy_hour(market, h)
                    except Exception as exc:  # noqa: BLE001 - hour may not be published yet
                        self._feed_error(market, exc)
                        continue
                    fetched_any = True
                    hours_done.add(hkey)
                    trades = trades_from_dukascopy(doc, flip=False)
                    if trades:
                        with self._lock:
                            agg = self.aggs[market]
                            for tr in trades:
                                sign = _side_sign(tr["side"])
                                agg.add(tr["ts_event"], tr["price"], tr["size"], sign)
                    with self._lock:
                        self._dirty.set()
                if fetched_any:
                    with self._lock:
                        self._connected.add(market)
                    backoff = 10.0
                if self._stop.wait(self.poll_seconds):
                    break
            except Exception as exc:  # noqa: BLE001 - keep other markets alive
                with self._lock:
                    self._connected.discard(market)
                self._feed_error(market, exc)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2.0, 300.0)

    def _run_tickstream(self, market: str) -> None:
        """Poll free tickstream REST ticks (15-minute delay on the free plan)."""
        backoff = 10.0
        cursor_us = 0
        last_end_ms = 0
        first = True
        while not self._stop.is_set():
            try:
                now_ms = int(time.time() * 1000) + 1000
                if first:
                    start_ms = now_ms - int(max(1.0, self.backfill_hours) * 3600_000)
                elif cursor_us > 0:
                    # Overlap by 2 seconds so start stays before the API's
                    # latest tick even before any newer tick arrives.
                    start_ms = max(0, (int(cursor_us // 1_000_000) - 2) * 1000)
                else:
                    start_ms = max(0, last_end_ms - 3600_000)
                last_end_ms = now_ms
                trades: list[dict[str, Any]] = []
                start_cur = start_ms
                # Tickstream REST free history is 7 days; pull in 6-hour windows.
                while start_cur < now_ms and len(trades) < 500_000 and not self._stop.is_set():
                    stop = min(now_ms, start_cur + 6 * 3600_000)
                    rows = tickstream_ticks(market, start_cur, stop, key=self.key,
                                            after_tsu=cursor_us)
                    if rows:
                        trades.extend(rows)
                        cursor_us = max(cursor_us, max(int(r.get("tsu") or 0) for r in rows))
                    start_cur = stop
                if trades:
                    with self._lock:
                        agg = self.aggs[market]
                        for tr in trades:
                            sign = _side_sign(tr.get("side"))
                            if sign == 0:
                                continue
                            agg.add(float(tr["ts_event"]), float(tr["price"]),
                                    float(tr["size"]), sign)
                        self._dirty.set()
                if first:
                    log.info("Footprint tickstream %s: initial poll trades=%d", market, len(trades))
                first = False
                with self._lock:
                    self._connected.add(market)
                backoff = 10.0
                if self._stop.wait(self.poll_seconds):
                    break
            except Exception as exc:  # noqa: BLE001 - keep other markets alive
                with self._lock:
                    self._connected.discard(market)
                self._feed_error(market, exc)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2.0, 300.0)

    def _ingest_record(self, market: str, rec: Any) -> None:
        try:
            size = float(getattr(rec, "size", 0.0) or 0.0)
            price = float(getattr(rec, "price", 0.0) or 0.0) / 1_000_000_000.0
            ts_ms = _ts_ms(getattr(rec, "ts_event", 0))
            if size <= 0 or price <= 0 or ts_ms <= 0:
                return
            self._ingest_trade(market, ts_ms, price, size, getattr(rec, "side", "N"))
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                msg = f"{market}: trade parse {type(exc).__name__}"
                if msg not in self._errors:
                    self._errors.append(msg)
                    self._errors = self._errors[-8:]

    def _ingest_trade(self, market: str, ts_ms: float, price: float, size: float, side: Any) -> None:
        sign = _side_sign(side)
        agg = self.aggs.get(_mkt(market))
        if agg is None:
            return
        with self._lock:
            agg.add(ts_ms, price, size, sign)

    def snapshot(self, now_ms: float | None = None,
                 include_forming: bool = True) -> dict[str, dict[str, list[dict[str, Any]]]]:
        now_ms = time.time() * 1000.0 if now_ms is None else float(now_ms)
        with self._lock:
            return {m: {str(tf): bars for tf, bars in
                        self.aggs[m].snapshot(now_ms, include_forming=include_forming).items()}
                    for m in self.markets}

    def _done_counts(self) -> dict[str, int]:
        return {f"{m}:{tf}": len(self.aggs[m].done[tf])
                for m in self.markets for tf in self.aggs[m].tfs}

    def _merged_payload(self, data: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, Any]:
        """Keep older footprint bars from the state file and add live bars."""
        old = read_state(state_path())
        old_markets = old.get("markets") if isinstance(old.get("markets"), dict) else {}
        merged: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for m, per in old_markets.items():
            if isinstance(per, dict):
                merged[str(m)] = {str(tf): compact_bars(list(bars), STATE_KEEP)
                                  for tf, bars in per.items() if isinstance(bars, list)}
        for m, per in (data or {}).items():
            mm = merged.setdefault(str(m), {})
            for tf, bars in (per or {}).items():
                if not bars:
                    continue
                by_t = {int(b.get("t", 0)): b for b in mm.get(str(tf), [])
                        if isinstance(b, dict)}
                for b in bars:
                    if isinstance(b, dict):
                        by_t[int(b.get("t", 0))] = compact_bar(b)
                mm[str(tf)] = [by_t[t] for t in sorted(by_t)][-STATE_KEEP:]
        return {"updated": time.time(), "source": f"{self.source}-live", "markets": merged}

    def _writer_loop(self) -> None:
        try:
            path = state_path()
        except Exception:  # noqa: BLE001
            return
        last_counts: dict[str, int] | None = None
        while not self._stop.wait(2.0):
            try:
                # Flush bars whose time has passed, even with no new trades.
                data = self.snapshot(include_forming=False)
                counts = self._done_counts()
                if last_counts is not None and counts == last_counts and not self._dirty.is_set():
                    continue  # state holds completed bars only; no new bar, no write
                self._dirty.clear()
                payload = self._merged_payload(data)
                write_state(path, payload)
                last_counts = counts
                self.last_write = time.time()
            except Exception as exc:  # noqa: BLE001
                log.debug("Footprint state write failed: %s", type(exc).__name__)
                self._dirty.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            counts = {m: {str(tf): len(self.aggs[m].done[tf]) for tf in self.aggs[m].tfs}
                      for m in self.markets}
            return {"running": bool(self._started and not self._stop.is_set()),
                    "source": self.source,
                    "connected": sorted(self._connected), "errors": list(self._errors),
                    "started_at": self.started_at, "last_write": self.last_write,
                    "bars": counts}

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._connected.clear()


_FEED: FootprintFeed | None = None
_FEED_LOCK = threading.Lock()


def select_source() -> str:
    """Pick the live footprint source: explicit, else Databento, tickstream, Dukascopy."""
    raw = os.getenv("FOOTPRINT_SOURCE", "auto").strip().lower() or "auto"
    if raw in {"databento", "tickstream", "dukascopy"}:
        return raw
    if os.getenv("DATABENTO_API_KEY", "").strip():
        return "databento"
    if tickstream_api_key():
        return "tickstream"
    return "dukascopy"


def ensure_feed() -> FootprintFeed | None:
    """Start the best available free/paid footprint feed once."""
    global _FEED
    flag = os.getenv("FOOTPRINT_LIVE", "1").strip().lower()
    if flag in {"0", "off", "false", "no"}:
        return None
    source = select_source()
    with _FEED_LOCK:
        if _FEED is None:
            try:
                _FEED = FootprintFeed(source=source)
                _FEED.start()
            except Exception as exc:  # noqa: BLE001 - never stop trading
                log.warning("Footprint feed did not start: %s", type(exc).__name__)
                _FEED = None
        return _FEED


def feed_status() -> dict[str, Any]:
    feed = _FEED
    live_on = os.getenv("FOOTPRINT_LIVE", "1").strip().lower() not in {"0", "off", "false", "no"}
    source = select_source()
    if feed is None:
        configured = (source == "dukascopy" or
                      (source == "databento" and bool(os.getenv("DATABENTO_API_KEY", "").strip())) or
                      (source == "tickstream" and bool(tickstream_api_key())))
        return {"running": False, "configured": configured, "source": source,
                "live_enabled": live_on}
    st = feed.status()
    st["configured"] = True
    st["live_enabled"] = live_on
    return st


def reset_feed() -> None:
    """Tests only: stop and forget the live feed."""
    global _FEED
    with _FEED_LOCK:
        if _FEED is not None:
            _FEED.stop()
        _FEED = None

"""True footprint data from real exchange trades.

Footprint = traded buy volume and sold volume at each price inside a bar.

Sources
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

import json
import logging
import math
import os
import threading
import time
from collections import deque
from datetime import datetime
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
    """Convert ns/us/ms epoch values, datetimes or pandas timestamps to ms."""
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
    return x              # milliseconds


def _side_sign(raw: Any) -> int:
    """+1 buyer aggressor, -1 seller aggressor, 0 unknown/no side."""
    if isinstance(raw, bool):
        # Binance aggTrades 'm': buyer is maker -> sell aggressor.
        return -1 if raw else 1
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
    return {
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
    out = {k: np.zeros(n, dtype=float) for k in
           ("buy", "sell", "delta", "delta_ratio", "v", "poc_imb", "poc_delta")}
    out["has"] = np.zeros(n, dtype=bool)
    bars = load_bars(market, tf_seconds, path=path)
    if not bars or n == 0:
        return out
    by_t = {int(b.get("t", 0)): b for b in bars if isinstance(b, dict)}
    for i in range(n):
        b = by_t.get(int(ts[i]))
        if b is None:
            continue
        out["has"][i] = True
        for k in ("buy", "sell", "delta", "delta_ratio", "v", "poc_imb", "poc_delta"):
            try:
                out[k][i] = float(b.get(k, 0.0) or 0.0)
            except (TypeError, ValueError):
                out[k][i] = 0.0
    return out


# --------------------------------------------------------------- live feed ---
class _MarketAgg:
    """Incremental footprint bars for one market across several timeframes."""

    def __init__(self, market: str, tfs: Iterable[int] = DEFAULT_TFS):
        m = _mkt(market)
        info = CME.get(m, {})
        self.market = m
        self.tfs = tuple(int(x) for x in tfs)
        self.tick = float(info.get("tick") or 0.0) or None
        self.flip = bool(info.get("flip"))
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
    """Databento live CME trades -> footprint bars -> footprint_state.json."""

    def __init__(self, markets: Iterable[str] | None = None, key: str | None = None,
                 tfs: Iterable[int] = DEFAULT_TFS):
        self.markets = tuple(_mkt(m) for m in (markets or CME.keys()))
        self.key = key if key is not None else os.getenv("DATABENTO_API_KEY", "").strip()
        self.aggs = {m: _MarketAgg(m, tfs) for m in self.markets}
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
        if not self.key:
            raise RuntimeError("DATABENTO_API_KEY is not set")
        self._started = True
        self._stop.clear()
        self.started_at = time.time()
        for market in self.markets:
            threading.Thread(target=self._run_market, args=(market,), daemon=True,
                             name=f"footprint-{market}").start()
        threading.Thread(target=self._writer_loop, daemon=True, name="footprint-writer").start()
        log.info("Footprint live feed started for %s", ",".join(self.markets))

    def _run_market(self, market: str) -> None:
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
                text = str(exc)[:160]
                if self.key and self.key in text:
                    text = text.replace(self.key, "***")
                msg = f"{market}: {type(exc).__name__}: {text}"
                with self._lock:
                    self._connected.discard(market)
                    if msg not in self._errors:
                        self._errors.append(msg)
                        self._errors = self._errors[-8:]
                log.warning("Footprint live feed error %s", msg)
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
                payload = {
                    "updated": time.time(), "source": "databento-live",
                    "markets": data,
                }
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
                    "connected": sorted(self._connected), "errors": list(self._errors),
                    "started_at": self.started_at, "last_write": self.last_write,
                    "bars": counts}

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._connected.clear()


_FEED: FootprintFeed | None = None
_FEED_LOCK = threading.Lock()


def ensure_feed() -> FootprintFeed | None:
    """Start the Databento live footprint feed once if a key is configured."""
    global _FEED
    flag = os.getenv("FOOTPRINT_LIVE", "1").strip().lower()
    if flag in {"0", "off", "false", "no"}:
        return None
    key = os.getenv("DATABENTO_API_KEY", "").strip()
    if not key:
        return None
    with _FEED_LOCK:
        if _FEED is None:
            try:
                _FEED = FootprintFeed(key=key)
                _FEED.start()
            except Exception as exc:  # noqa: BLE001 - never stop trading
                log.warning("Footprint feed did not start: %s", type(exc).__name__)
                _FEED = None
        return _FEED


def feed_status() -> dict[str, Any]:
    feed = _FEED
    if feed is None:
        return {"running": False, "configured": bool(os.getenv("DATABENTO_API_KEY", "").strip()),
                "live_enabled": os.getenv("FOOTPRINT_LIVE", "1").strip().lower()
                not in {"0", "off", "false", "no"}}
    st = feed.status()
    st["configured"] = True
    return st


def reset_feed() -> None:
    """Tests only: stop and forget the live feed."""
    global _FEED
    with _FEED_LOCK:
        if _FEED is not None:
            _FEED.stop()
        _FEED = None

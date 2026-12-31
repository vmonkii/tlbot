"""Validated higher-timeframe setups (4h / 1d) for selected markets only.

Every market/setup pair below has real multi-year test results on cached bars
(see tlbot/data/robust_research.json and the per-market split): positive
profit factor before 2026 and in 2026. These pairs are the only ones enabled.

The rules are close-based copies of the tested families:
  * squeeze: prior 20-bar standard deviation ratio <= 0.55, then a break of
    the prior 20-bar high/low in the direction of EMA200.
  * momentum: a candle body above 1.2 ATR that closes in the top/bottom 20%
    of its range; 4h needs EMA200 alignment, 1d has no trend filter.

Stops are 1.5 ATR; targets are 8R or 10R (fixed, no target shrink, no fade,
no tight protection trail). Signals use completed bars and enter at the
broker's live price through the normal AllOut chart queue and risk gates.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Callable

from bot import tradingview

log = logging.getLogger(__name__)

TF_SECONDS = {"4h": 14400, "1d": 86400}
INTERVAL = {"4h": "240", "1d": "D"}
HOLD_HOURS = {"4h": 336.0, "1d": 1440.0}      # same caps as the research backtest
MAX_AGE_SECONDS = {"4h": 7200.0, "1d": 6 * 3600.0}  # enter near the bar open, never hours late

# (AllOut market, setup, timeframe, reward multiple)
PAIRS: tuple[tuple[str, str, str, float], ...] = (
    ("XAUUSD", "squeeze", "4h", 10.0),
    ("XAUUSD", "momentum", "4h", 8.0),
    ("GBPUSD", "squeeze", "4h", 10.0),
    ("SOLUSD", "momentum", "4h", 8.0),
    ("SOLUSD", "momentum", "1d", 8.0),
    ("BTCUSD", "momentum", "4h", 8.0),
    ("BTCUSD", "momentum", "1d", 8.0),
    ("ETHUSD", "momentum", "1d", 8.0),
)

_seen: dict[str, float] | None = None


def _seen_path() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    base = p.parent if p.suffix else p
    return base / "proven_seen.json"


def _load_seen() -> dict[str, float]:
    global _seen
    if _seen is not None:
        return _seen
    try:
        raw = json.loads(_seen_path().read_text(encoding="utf-8"))
        _seen = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - a missing/bad file must not stop scans
        _seen = {}
    return _seen


def _save_seen() -> None:
    if _seen is None:
        return
    try:
        path = _seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 45 * 86400
        keep = {k: v for k, v in _seen.items() if v >= cutoff}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(list(keep.items())[-500:])), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - dedupe must never break trading
        log.debug("proven seen save failed", exc_info=True)


def _ema(values: list[float], span: int) -> float | None:
    if len(values) < span or span <= 0:
        return None
    k = 2.0 / (span + 1.0)
    e = sum(values[:span]) / span
    for v in values[span:]:
        e = v * k + e * (1.0 - k)
    return e


def _atr(highs: list[float], lows: list[float], closes: list[float],
         period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((x - mean) ** 2 for x in values) / len(values))


def evaluate(market: str, setup: str, timeframe: str, bars: list[dict[str, Any]],
             rr: float = 8.0) -> dict[str, Any] | None:
    """Return a setup for the last completed bar, or None.

    `bars` are oldest-first OHLC dicts from the same feed the bot uses live.
    """
    if not bars or len(bars) < 210:
        return None
    try:
        ordered = sorted(bars, key=lambda b: float(b["t"]))
        o = [float(b["o"]) for b in ordered]
        h = [float(b["h"]) for b in ordered]
        l = [float(b["l"]) for b in ordered]
        c = [float(b["c"]) for b in ordered]
        t = [int(float(b["t"])) for b in ordered]
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(x) and x > 0 for x in c + o + h + l):
        return None
    atr = _atr(h, l, c)
    if atr is None or atr <= 0:
        return None
    ema200 = _ema(c, 200)
    side = 0
    if setup == "momentum":
        body = abs(c[-1] - o[-1])
        rng = max(h[-1] - l[-1], 1e-12)
        clv = min(1.0, max(0.0, (c[-1] - l[-1]) / rng))
        long = c[-1] > o[-1] and body > 1.2 * atr and clv >= 0.8
        short = c[-1] < o[-1] and body > 1.2 * atr and clv <= 0.2
        if timeframe == "4h":
            if ema200 is None:
                return None
            long = long and c[-1] > ema200
            short = short and c[-1] < ema200
        if long and not short:
            side = 1
        elif short and not long:
            side = -1
    elif setup == "squeeze":
        if ema200 is None or len(c) < 101:
            return None
        ratio_prev = _stdev(c[-21:-1]) / max(_stdev(c[-101:-1]), 1e-12)
        if ratio_prev > 0.55:
            return None
        hi = max(h[-21:-1])
        lo = min(l[-21:-1])
        long = c[-2] <= hi and c[-1] > hi and c[-1] > ema200
        short = c[-2] >= lo and c[-1] < lo and c[-1] < ema200
        if long and not short:
            side = 1
        elif short and not long:
            side = -1
    if side == 0:
        return None
    risk = 1.5 * atr
    if risk <= 0 or risk < c[-1] * 0.0005:
        return None
    label = f"proven {market} {setup} {timeframe}"
    return {
        "market": market, "setup": setup, "timeframe": timeframe,
        "side": side, "risk": float(risk), "rr": float(rr), "label": label,
        "bar_t": int(t[-1]), "close": c[-1],
    }


def scan_pair(market: str, setup: str, timeframe: str, rr: float,
              bars: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    if bars is None:
        bars = tradingview.history_bars(market, INTERVAL[timeframe], 400)
    return evaluate(market, setup, timeframe, bars, rr)


def poll(bot: Any, uid: int, *,
         fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
         pairs: tuple[tuple[str, str, str, float], ...] | None = None,
         now: float | None = None) -> list[str]:
    """Scan the validated pairs and queue new signals with the running AllOut scanner.

    Returns the labels queued in this call. A bar is queued at most once.
    """
    if bot is None or uid is None:
        return []
    try:
        sc = bot._manager.allout_scanner(int(uid))
    except Exception:  # noqa: BLE001
        return []
    if sc is None or not getattr(sc, "running", False):
        return []
    now = time.time() if now is None else float(now)
    seen = _load_seen()
    queued: list[str] = []
    blocked = set(getattr(sc, "positions", {}) or {})   # markets already in a trade
    taken_now: set[str] = set()                          # one queue item per market per poll
    for market, setup, timeframe, rr in (pairs or PAIRS):
        if market in blocked or market in taken_now:
            continue
        try:
            bars = (fetch(market, INTERVAL[timeframe], 400) if fetch is not None
                    else tradingview.history_bars(market, INTERVAL[timeframe], 400))
        except Exception as exc:  # noqa: BLE001 - one data error must not stop others
            log.debug("proven bars failed for %s %s (%s)", market, timeframe, type(exc).__name__)
            continue
        signal = evaluate(market, setup, timeframe, bars, rr)
        if signal is None:
            continue
        key = f"{market}|{setup}|{timeframe}|{signal['bar_t']}"
        if key in seen:
            continue
        close_t = (signal["bar_t"] + TF_SECONDS[timeframe] * 1000) / 1000.0
        if now - close_t > MAX_AGE_SECONDS.get(timeframe, 3600.0):
            log.debug("proven stale bar skipped: %s", key)
            continue
        taken_now.add(market)
        try:
            stop_level = signal["close"] - signal["side"] * signal["risk"]
            try:
                why = sc.request_chart_entry(
                    market, signal["side"], signal["risk"], signal["rr"],
                    label=signal["label"], tf=TF_SECONDS[timeframe],
                    ref_price=signal["close"], stop_level=stop_level)
            except TypeError:  # lightweight test/custom scanner without the new guard fields
                why = sc.request_chart_entry(
                    market, signal["side"], signal["risk"], signal["rr"],
                    label=signal["label"], tf=TF_SECONDS[timeframe])
        except Exception as exc:  # noqa: BLE001
            log.debug("proven queue failed for %s (%s)", market, type(exc).__name__)
            continue
        # Mark the bar handled on any queue attempt so a full slot list can
        # never make the bot enter the same signal hours later at a worse price.
        seen[key] = now
        _save_seen()
        if why:
            log.debug("proven skipped %s: %s", market, why)
            continue
        queued.append(signal["label"])
        log.info("proven setup queued: %s side=%+d risk=%.6g rr=%.1f",
                 signal["label"], signal["side"], signal["risk"], signal["rr"])
    return queued

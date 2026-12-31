"""Validated lower-timeframe (1m / 5m) price-action setups.

Only pairs that passed train / validation / holdout on real cached bars
(2026 price data, spread-only cost, stop checked before target) are enabled:

  5m  rsi_htf   US30, BTCUSD : RSI(2) reversal in the direction of the 1h
                               EMA200 trend. Stop 0.75 ATR(14), target 3R,
                               max hold 96 bars (8h), risk >= 8x spread.
  1m  rsi_1m    BTCUSD       : RSI(3) extreme reversal. Stop 2.5 ATR(14),
                               target 3R, max hold 24 bars (24 min),
                               risk >= 12x spread.

Signals use completed bars only. Entries go through the running AllOut chart
queue and its normal risk / spread / slot gates with live broker price. These
setups skip learning multipliers and trailing so they keep their tested fixed
bracket, the same way the higher-timeframe `proven` setups do.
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

TF_SECONDS = {"5m": 300, "1m": 60}
INTERVAL = {"5m": "5", "1m": "1"}
HTF_INTERVAL = "60"
MAX_AGE_SECONDS = {"5m": 30.0, "1m": 20.0}

# Round-trip spread fraction measured on the broker (zero commission), used
# for the risk-to-spread filter before the live spread check in AllOut.
SPREAD_FRAC = {
    "SPX500": 0.0001625, "NAS100": 0.00008, "US30": 0.00010, "XAUUSD": 0.00015,
    "EURUSD": 0.00012, "GBPUSD": 0.00014, "USDJPY": 0.00012,
    "BTCUSD": 0.0001433, "ETHUSD": 0.001314, "SOLUSD": 0.00060,
}

SETUPS: dict[str, dict[str, Any]] = {
    "rsi_htf": {
        "timeframe": "5m", "rsi_period": 2, "rsi_low": 10.0, "rsi_high": 90.0,
        "stop_atr": 0.75, "rr": 3.0, "hold_bars": 96, "min_rc": 8.0,
        "htf_ema": 200, "excluded_hours": (),
    },
    "rsi_1m": {
        "timeframe": "1m", "rsi_period": 3, "rsi_low": 5.0, "rsi_high": 95.0,
        "stop_atr": 2.5, "rr": 3.0, "hold_bars": 24, "min_rc": 12.0,
        "htf_ema": 0, "excluded_hours": (),
    },
}

# (AllOut market, setup, timeframe)
PAIRS: tuple[tuple[str, str, str], ...] = (
    ("US30", "rsi_htf", "5m"),
    ("BTCUSD", "rsi_htf", "5m"),
    ("BTCUSD", "rsi_1m", "1m"),
)

_seen: dict[str, float] | None = None
_checked: dict[tuple[str, str], int] = {}


def _seen_path() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    base = p.parent if p.suffix else p
    return base / "lowtf_seen.json"


def _load_seen() -> dict[str, float]:
    global _seen
    if _seen is not None:
        return _seen
    try:
        raw = json.loads(_seen_path().read_text(encoding="utf-8"))
        _seen = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - missing/bad file must not stop scans
        _seen = {}
    return _seen


def _save_seen() -> None:
    if _seen is None:
        return
    try:
        path = _seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 7 * 86400
        keep = {k: v for k, v in _seen.items() if v >= cutoff}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(list(keep.items())[-800:])), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - dedupe must never break trading
        log.debug("lowtf seen save failed", exc_info=True)


def _ema(values: list[float], span: int) -> float | None:
    if span <= 0 or len(values) < span:
        return None
    k = 2.0 / (span + 1.0)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1.0 - k)
    return e


def _rsi(closes: list[float], period: int) -> float | None:
    if period <= 0 or len(closes) < period + 1:
        return None
    diff = [0.0] + [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    up = max(diff[1], 0.0)
    dn = max(-diff[1], 0.0)
    for d in diff[2:]:
        up += (max(d, 0.0) - up) / period
        dn += (max(-d, 0.0) - dn) / period
    return 100.0 - 100.0 / (1.0 + up / max(dn, 1e-12))


def _atr(highs: list[float], lows: list[float], closes: list[float],
         period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    trs = [highs[0] - lows[0]]
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    a = trs[0]
    for tr in trs[1:]:
        a += (tr - a) / period
    return a


def spread_fraction(market: str) -> float:
    return SPREAD_FRAC.get(str(market or "").upper(), 0.0002)


def cost_price(market: str, price: float, spread: float | None = None) -> float:
    """Round-trip spread cost in price units (zero commission)."""
    if not (math.isfinite(price) and price > 0):
        return 0.0
    return max(spread_fraction(market) * float(price), float(spread or 0.0))


def required_risk(market: str, price: float, tf_seconds: int, spread: float | None = None) -> float:
    """Smallest allowed stop distance in price units for a low-timeframe setup."""
    if not (math.isfinite(price) and price > 0):
        return 0.0
    setup = next((s for s in SETUPS.values() if TF_SECONDS[s["timeframe"]] == int(tf_seconds)), None)
    if setup is None:
        return 0.0
    return float(setup["min_rc"]) * max(0.0, cost_price(market, price, spread))


def _ordered(bars: list[dict[str, Any]]) -> tuple[list[float], list[float], list[float], list[float], list[int]] | None:
    try:
        ordered = sorted(bars, key=lambda b: float(b["t"]))
        o = [float(b["o"]) for b in ordered]
        h = [float(b["h"]) for b in ordered]
        l = [float(b["l"]) for b in ordered]
        c = [float(b["c"]) for b in ordered]
        t = [int(float(b["t"])) for b in ordered]
    except (KeyError, TypeError, ValueError):
        return None
    if not c or not all(math.isfinite(x) and x > 0 for x in c + o + h + l):
        return None
    return o, h, l, c, t


def raw_signal(market: str, setup: str, timeframe: str,
               bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """RSI reversal signal before the optional HTF trend filter."""
    p = SETUPS.get(setup)
    if p is None or p["timeframe"] != timeframe or not bars:
        return None
    parsed = _ordered(bars)
    if parsed is None:
        return None
    _o, h, l, c, t = parsed
    if len(c) < 30:
        return None
    rsi = _rsi(c, int(p["rsi_period"]))
    atr = _atr(h, l, c, 14)
    if rsi is None or atr is None or atr <= 0:
        return None
    long = rsi < float(p["rsi_low"]) and c[-1] > c[-2]
    short = rsi > float(p["rsi_high"]) and c[-1] < c[-2]
    if long and not short:
        side = 1
    elif short and not long:
        side = -1
    else:
        return None
    hour = (t[-1] // 3_600_000) % 24
    if hour in p.get("excluded_hours", ()):
        return None
    risk = float(p["stop_atr"]) * atr
    if risk <= 0 or risk >= c[-1] * 0.10:
        return None
    if risk < required_risk(market, c[-1], int(TF_SECONDS[timeframe])):
        return None
    return {
        "market": market, "setup": setup, "timeframe": timeframe,
        "side": side, "risk": float(risk), "rr": float(p["rr"]),
        "label": f"ltf {market} {setup} {timeframe}",
        "bar_t": int(t[-1]), "close": float(c[-1]),
    }


def confirm_htf(setup: str, side: int, close: float,
                bars_htf: list[dict[str, Any]] | None) -> bool:
    p = SETUPS.get(setup)
    if p is None:
        return False
    span = int(p["htf_ema"])
    if span <= 0:
        return True
    parsed = _ordered(bars_htf or [])
    if parsed is None:
        return False
    _o, _h, _l, c, _t = parsed
    ema = _ema(c, span)
    if ema is None:
        return False
    return close > ema if side > 0 else close < ema


def evaluate(market: str, setup: str, timeframe: str, bars: list[dict[str, Any]],
             bars_htf: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Full evaluated signal for the last completed bar, or None."""
    sig = raw_signal(market, setup, timeframe, bars)
    if sig is None:
        return None
    p = SETUPS[setup]
    if int(p["htf_ema"]) > 0:
        if not confirm_htf(setup, sig["side"], sig["close"], bars_htf):
            return None
    return sig


def poll(bot: Any, uid: int, *,
         fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
         pairs: tuple[tuple[str, str, str], ...] | None = None,
         now: float | None = None) -> list[str]:
    """Scan validated 5m/1m pairs and queue new signals once per bar."""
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
    blocked = set(getattr(sc, "positions", {}) or {})
    try:
        for item in getattr(sc, "chart_queue", ()) or ():
            if item:
                blocked.add(str(item[0]))
    except Exception:  # noqa: BLE001
        pass
    taken_now: set[str] = set()
    for market, setup, timeframe in (pairs or PAIRS):
        p = SETUPS.get(setup)
        if p is None or p["timeframe"] != timeframe:
            continue
        if market in blocked or market in taken_now:
            continue
        tf_ms = int(TF_SECONDS[timeframe]) * 1000
        expected_bar = (int(now * 1000) // tf_ms - 1) * tf_ms
        if _checked.get((setup, market)) == expected_bar:
            continue
        _checked[(setup, market)] = expected_bar
        interval = INTERVAL[timeframe]
        limit = 150 if timeframe == "1m" else 120
        try:
            bars = (fetch(market, interval, limit) if fetch is not None
                    else tradingview.history_bars(market, interval, limit))
        except Exception as exc:  # noqa: BLE001
            log.debug("lowtf bars failed for %s %s (%s)", market, timeframe, type(exc).__name__)
            continue
        sig = raw_signal(market, setup, timeframe, bars)
        if sig is None:
            continue
        if int(p["htf_ema"]) > 0:
            try:
                bars_htf = (fetch(market, HTF_INTERVAL, 260) if fetch is not None
                            else tradingview.history_bars(market, HTF_INTERVAL, 260))
            except Exception as exc:  # noqa: BLE001
                log.debug("lowtf htf bars failed for %s (%s)", market, type(exc).__name__)
                continue
            if not confirm_htf(setup, sig["side"], sig["close"], bars_htf):
                continue
        key = f"{market}|{setup}|{timeframe}|{sig['bar_t']}"
        if key in seen:
            continue
        close_t = (sig["bar_t"] + tf_ms) / 1000.0
        if now - close_t > MAX_AGE_SECONDS.get(timeframe, 30.0):
            log.debug("lowtf stale bar skipped: %s", key)
            continue
        taken_now.add(market)
        try:
            try:
                why = sc.request_chart_entry(
                    market, sig["side"], sig["risk"], sig["rr"],
                    label=sig["label"], tf=TF_SECONDS[timeframe],
                    ref_price=sig["close"],
                    stop_level=sig["close"] - sig["side"] * sig["risk"])
            except TypeError:  # lightweight test/custom scanner without the new guard fields
                why = sc.request_chart_entry(
                    market, sig["side"], sig["risk"], sig["rr"],
                    label=sig["label"], tf=TF_SECONDS[timeframe])
        except Exception as exc:  # noqa: BLE001
            log.debug("lowtf queue failed for %s (%s)", market, type(exc).__name__)
            continue
        seen[key] = now
        _save_seen()
        if why:
            log.debug("lowtf skipped %s: %s", market, why)
            continue
        queued.append(sig["label"])
        log.info("lowtf setup queued: %s side=%+d risk=%.6g rr=%.1f",
                 sig["label"], sig["side"], sig["risk"], sig["rr"])
    return queued

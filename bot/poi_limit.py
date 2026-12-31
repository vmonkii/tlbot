"""Data-driven POI limit strategy across markets and timeframes.

Backtested on old cached bars across crypto, indices, metals and FX. It does
not wait for an engulfing or rejection candle. A displacement order block forms
a POI; a limit order waits at the far edge of the zone when another POI or
confluence aligns (daily swing structure + a nearby prior swing, prior-day
high/low or higher-timeframe pivot). Stop is just beyond the zone edge; target
is fixed R; one position at a time; spread-only cost; stop checked before target.

Only pairs that passed train/validation/holdout on cached data are enabled.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Callable

from bot import pa_zones

log = logging.getLogger(__name__)

TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
INTERVAL = {"5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}
MAX_AGE_SECONDS = {"5m": 120.0, "15m": 180.0, "1h": 240.0, "4h": 360.0, "1d": 600.0}
BARS_LIMIT = 400
DAILY_LIMIT = 160

# Hold limits match the research (24 hours on intraday, 4 days on daily).
POI_HOLD_HOURS = {"5m": 24.0, "15m": 24.0, "1h": 24.0, "4h": 24.0, "1d": 96.0}

SETUPS: dict[str, dict[str, Any]] = {
    "ob_edge": {
        "pos_frac": 1.0, "rr": 4.0, "buf": 0.5, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
    "ob_edge_tight": {
        "pos_frac": 1.0, "rr": 4.0, "buf": 0.25, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
    "ob_mid_fx": {
        "pos_frac": 0.5, "rr": 4.0, "buf": 0.5, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
    "ob_mid_tight": {
        "pos_frac": 0.5, "rr": 4.0, "buf": 0.25, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
    "ob_mid_rr3": {
        "pos_frac": 0.5, "rr": 3.0, "buf": 0.25, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
    "ob_mid_rr2": {
        "pos_frac": 0.5, "rr": 2.0, "buf": 0.25, "inval": 0.10,
        "max_age": 96, "disp": 1.0, "ob_lookback": 8, "min_rc": 8.0,
        "conf_tol": 0.75, "use_conf": True,
    },
}

# (AllOut market, setup, timeframe) - all passed old-data pre/test checks.
PAIRS: tuple[tuple[str, str, str], ...] = (
    # crypto
    ("BTCUSD", "ob_edge", "5m"),
    ("BTCUSD", "ob_edge", "15m"),
    ("BTCUSD", "ob_edge", "1h"),
    ("BTCUSD", "ob_edge", "4h"),
    ("SOLUSD", "ob_edge", "1h"),
    ("SOLUSD", "ob_edge", "4h"),
    # indices
    ("NAS100", "ob_edge", "5m"),
    ("NAS100", "ob_edge", "1h"),
    ("NAS100", "ob_edge", "4h"),
    ("NAS100", "ob_edge", "1d"),
    ("US30", "ob_edge", "1d"),
    ("SPX500", "ob_edge_tight", "4h"),
    # metals
    ("XAUUSD", "ob_edge", "1h"),
    ("XAUUSD", "ob_edge", "4h"),
    # FX
    ("EURUSD", "ob_mid_fx", "1h"),
    ("USDJPY", "ob_mid_tight", "1h"),
    ("EURUSD", "ob_mid_rr3", "4h"),
    ("GBPUSD", "ob_mid_rr2", "4h"),
    ("USDJPY", "ob_mid_tight", "4h"),
)

_seen: dict[str, float] | None = None
_checked: dict[tuple[str, str, str], int] = {}


def _seen_path() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    base = p.parent if p.suffix else p
    return base / "poi_seen.json"


def _load_seen() -> dict[str, float]:
    global _seen
    if _seen is not None:
        return _seen
    try:
        raw = json.loads(_seen_path().read_text(encoding="utf-8"))
        _seen = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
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
        tmp.write_text(json.dumps(dict(list(keep.items())[-1200:])), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        log.debug("poi seen save failed", exc_info=True)


def _norm_bars(bars: list[dict[str, Any]] | None) -> list[dict[str, float]]:
    return pa_zones._norm_bars(bars)


def _atr(h: list[float], l: list[float], c: list[float], period: int = 14) -> list[float]:
    return pa_zones._atr(h, l, c, period)


def _htf_levels(bars: list[dict[str, float]], tf_ms: int, factor: int = 4) -> tuple[list[float], list[float]]:
    """Causal 4x-timeframe confirmed swing high/low, as arrays per base bar."""
    n = len(bars)
    out_h = [math.nan] * n
    out_l = [math.nan] * n
    htf_ms = tf_ms * factor
    if n < 10 or htf_ms <= 0:
        return out_h, out_l
    buckets: dict[int, list[float]] = {}
    order: list[int] = []
    for b in bars:
        key = int(b["t"] // htf_ms) * htf_ms
        cur = buckets.get(key)
        if cur is None:
            buckets[key] = [b["h"], b["l"], b["t"], b["t"]]
            order.append(key)
        else:
            cur[0] = max(cur[0], b["h"])
            cur[1] = min(cur[1], b["l"])
    if len(order) < 6:
        return out_h, out_l
    hh = [buckets[k][0] for k in order]
    ll = [buckets[k][1] for k in order]
    # confirm index = last base bar whose time < next bucket start (bucket close)
    events: list[tuple[int, str, float]] = []
    for j in range(2, len(order) - 2):
        confirm_key = order[j + 2]
        if hh[j] >= max(hh[j - 2:j + 3]) - 1e-12:
            # event becomes known after bucket j+2 closes, i.e. at its end time
            confirm_t = confirm_key + htf_ms
            events.append((confirm_t, "h", hh[j]))
            # find first base bar with close time >= confirm_t
        if ll[j] <= min(ll[j - 2:j + 3]) + 1e-12:
            confirm_t = confirm_key + htf_ms
            events.append((confirm_t, "l", ll[j]))
    if not events:
        return out_h, out_l
    events.sort()
    last_h = math.nan
    last_l = math.nan
    e = 0
    for i, b in enumerate(bars):
        while e < len(events) and events[e][0] <= b["t"]:
            _, kind, val = events[e]
            if kind == "h":
                last_h = val
            else:
                last_l = val
            e += 1
        out_h[i] = last_h
        out_l[i] = last_l
    return out_h, out_l


def _prior_day_levels(bars: list[dict[str, float]], tf_ms: int) -> tuple[list[float], list[float]]:
    """Prior UTC day high/low for each bar, using only completed earlier days."""
    n = len(bars)
    pdh = [math.nan] * n
    pdl = [math.nan] * n
    if n == 0:
        return pdh, pdl
    day_h: dict[int, float] = {}
    day_l: dict[int, float] = {}
    order: list[int] = []
    for b in bars:
        key = int(b["t"] // 86_400_000)
        if key not in day_h:
            day_h[key] = b["h"]
            day_l[key] = b["l"]
            order.append(key)
        else:
            day_h[key] = max(day_h[key], b["h"])
            day_l[key] = min(day_l[key], b["l"])
    prev: dict[int, tuple[float, float]] = {}
    for k, key in enumerate(order):
        if k > 0:
            prev[key] = (day_h[order[k - 1]], day_l[order[k - 1]])
        else:
            prev[key] = (math.nan, math.nan)
    for i, b in enumerate(bars):
        key = int(b["t"] // 86_400_000)
        pdh[i], pdl[i] = prev.get(key, (math.nan, math.nan))
    return pdh, pdl


def _structure_dirs(bars: list[dict[str, float]], daily_bars: list[dict[str, Any]] | None,
                    tf_s: int) -> list[int]:
    """Causal market structure from completed daily swing breaks (or 3-day on 1d)."""
    bs = bars
    if not bs:
        return []
    tf_ms = tf_s * 1000
    if tf_s >= 86400:
        dd = pa_zones._agg_dirs(bs, 1440 * 3, 2, 2)
        return pa_zones._map_dirs(dd, bs, tf_ms)
    daily = _norm_bars(daily_bars)
    if len(daily) >= 6:
        dd = pa_zones.daily_structure(daily, 2, 2)
        return pa_zones._map_dirs(dd, bs, tf_ms)
    # Fallback: aggregate the fetched intraday bars to daily structure.
    dd = pa_zones._agg_dirs(bs, 1440, 2, 2)
    return pa_zones._map_dirs(dd, bs, tf_ms)


def replay(bars: list[dict[str, Any]] | None, daily_bars: list[dict[str, Any]] | None,
           p: dict[str, Any], tf_s: int, market: str = "") -> list[dict[str, Any]]:
    """Replay the limit-order rules and return fill events (entry bar index and levels)."""
    bs = _norm_bars(bars)
    n = len(bs)
    if n < 20:
        return []
    o = [b["o"] for b in bs]
    h = [b["h"] for b in bs]
    l = [b["l"] for b in bs]
    c = [b["c"] for b in bs]
    atr = _atr(h, l, c, 14)
    clv = [(c[i] - l[i]) / (h[i] - l[i]) if h[i] > l[i] else 0.5 for i in range(n)]
    struct = _structure_dirs(bs, daily_bars, tf_s)
    hi_h, hi_l = _htf_levels(bs, tf_s * 1000, 4)
    pdh, pdl = _prior_day_levels(bs, tf_s * 1000)
    cost_frac = float((pa_zones.SPREAD_FRAC or {}).get(str(market or "").upper(), 0.0) or 0.0002)

    pos_frac = float(p.get("pos_frac", 1.0))
    rr = float(p.get("rr", 4.0))
    buf = float(p.get("buf", 0.5))
    inval = float(p.get("inval", 0.10))
    max_age = int(p.get("max_age", 96))
    disp = float(p.get("disp", 1.0))
    look = int(p.get("ob_lookback", 8))
    conf_tol = float(p.get("conf_tol", 0.75))
    use_conf = bool(p.get("use_conf", True))
    min_rc = float(p.get("min_rc", 8.0))
    hold_bars = max(4, int(round(24 * 3600 / tf_s))) if tf_s < 86400 else 4

    orders: list[dict[str, Any]] = []
    pos: tuple[int, float, float, float, float, int, int] | None = None
    last_sh = last_sl = math.nan
    fills: list[dict[str, Any]] = []

    for i in range(n):
        ai = atr[i]
        oi, hi, li, ci = o[i], h[i], l[i], c[i]
        # 1) manage the open position
        if pos is not None:
            side, entry, stop, target, risk, ei, xmax = pos
            done = False
            if side > 0:
                if li <= stop or hi >= target:
                    done = True
            else:
                if hi >= stop or li <= target:
                    done = True
            if done or i >= xmax:
                pos = None
        # 2) cancel invalid or expired limit orders
        live: list[dict[str, Any]] = []
        for od in orders:
            if i > od["expire"]:
                continue
            if od["side"] > 0 and ci < od["inval"]:
                continue
            if od["side"] < 0 and ci > od["inval"]:
                continue
            live.append(od)
        orders = live
        # 3) check limit fills on this bar (earliest order first)
        if pos is None and orders:
            for od in list(orders):
                side, entry, stop, target, risk = od["side"], od["entry"], od["stop"], od["target"], od["risk"]
                if side > 0 and oi < entry:
                    orders.remove(od)
                    continue
                if side < 0 and oi > entry:
                    orders.remove(od)
                    continue
                touched = (li <= entry) if side > 0 else (hi >= entry)
                if not touched:
                    continue
                orders = []
                if (side > 0 and li <= stop) or (side < 0 and hi >= stop):
                    break  # filled and stopped inside the same bar; no live entry
                fills.append({
                    "bar_i": i, "side": side, "entry": float(entry), "stop": float(stop),
                    "target": float(target), "risk": float(risk), "rr": float(od["rr"]),
                    "zone_lo": float(od["zlo"]), "zone_hi": float(od["zhi"]),
                    "bar_t": int(round(bs[i]["t"])), "market": market,
                })
                pos = (side, entry, stop, target, risk, i, min(n - 1, i + hold_bars))
                break
        # 4) update confirmed swing levels (pivot is 2 bars back)
        if i >= 4:
            j = i - 2
            if h[j] >= max(h[j - 2:j + 3]) - 1e-12:
                last_sh = float(h[j])
            if l[j] <= min(l[j - 2:j + 3]) + 1e-12:
                last_sl = float(l[j])
        # 5) create a new POI limit order on this completed bar
        if i >= 2 and ai > 0 and len(orders) < 24:
            body = ci - oi
            zdir = 0
            zlo = zhi = 0.0
            if body >= disp * ai and clv[i] >= 0.65:
                for j in range(i - 1, max(-1, i - 1 - look), -1):
                    if c[j] < o[j]:
                        zlo, zhi, zdir = float(l[j]), float(h[j]), 1
                        break
            elif body <= -disp * ai and clv[i] <= 0.35:
                for j in range(i - 1, max(-1, i - 1 - look), -1):
                    if c[j] > o[j]:
                        zlo, zhi, zdir = float(l[j]), float(h[j]), -1
                        break
            if zdir and zhi > zlo and (zhi - zlo) <= 3.0 * ai:
                struct_ok = (zdir > 0 and struct[i] > 0) or (zdir < 0 and struct[i] < 0)
                if struct_ok:
                    if zdir > 0:
                        entry = zhi - pos_frac * (zhi - zlo)
                        stop = zlo - buf * ai
                        risk = entry - stop
                        inval_px = zlo - inval * ai
                    else:
                        entry = zlo + pos_frac * (zhi - zlo)
                        stop = zhi + buf * ai
                        risk = stop - entry
                        inval_px = zhi + inval * ai
                    if risk > 0 and entry > 0 and risk < entry * 0.15 and risk >= min_rc * cost_frac * entry:
                        conf = 1
                        if use_conf:
                            lvls = [x for x in (pdh[i], pdl[i], hi_h[i], hi_l[i], last_sh, last_sl)
                                    if isinstance(x, (int, float)) and math.isfinite(x)]
                            conf = sum(1 for lv in lvls if abs(lv - entry) <= conf_tol * ai)
                        if conf >= 1:
                            target = entry + zdir * rr * risk
                            orders.append({
                                "side": zdir, "entry": entry, "stop": stop, "target": target,
                                "risk": risk, "expire": i + max_age, "inval": inval_px,
                                "zlo": zlo, "zhi": zhi, "rr": rr,
                            })
    return fills


def evaluate(market: str, bars: list[dict[str, Any]] | None,
             daily_bars: list[dict[str, Any]] | None = None,
             setup: str = "ob_edge", timeframe: str = "15m") -> dict[str, Any] | None:
    """Return a POI limit fill signal on the latest completed bar, else None."""
    p = SETUPS.get(setup)
    if p is None or timeframe not in TF_SECONDS:
        return None
    bs = _norm_bars(bars)
    if len(bs) < 30:
        return None
    tf_s = int(TF_SECONDS[timeframe])
    fills = replay(bs, daily_bars, p, tf_s, market)
    if not fills or fills[-1]["bar_i"] != len(bs) - 1:
        return None
    f = fills[-1]
    close_t = (f["bar_t"] + tf_s * 1000) / 1000.0
    return {
        "market": market, "side": int(f["side"]), "bar_t": int(f["bar_t"]),
        "entry": float(f["entry"]), "ref_price": float(f["entry"]),
        "stop_level": float(f["stop"]), "risk": float(f["risk"]), "rr": float(f["rr"]),
        "target": float(f["target"]),
        "zone_lo": float(f["zone_lo"]), "zone_hi": float(f["zone_hi"]),
        "zone_bounds": (float(f["zone_lo"]), float(f["zone_hi"])),
        "close_t": close_t, "timeframe": timeframe, "setup": setup,
        "label": f"poi {market} {setup} {timeframe}",
        "hold_hours": POI_HOLD_HOURS[timeframe],
    }


def poll(bot: Any, uid: Any,
         fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
         pairs: tuple[tuple[str, str, str], ...] | None = None,
         now: float | None = None) -> list[str]:
    """Scan POI limit pairs once per completed bar and queue with AllOut."""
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
    daily_cache: dict[str, list[dict[str, Any]]] = {}
    for market, setup, timeframe in (pairs or PAIRS):
        p = SETUPS.get(setup)
        if p is None or timeframe not in TF_SECONDS:
            continue
        if market in blocked or market in taken_now:
            continue
        tf_ms = int(TF_SECONDS[timeframe]) * 1000
        expected_bar = (int(now * 1000) // tf_ms - 1) * tf_ms
        key_check = (setup, market, timeframe)
        if _checked.get(key_check) == expected_bar:
            continue
        _checked[key_check] = expected_bar
        interval = INTERVAL[timeframe]
        try:
            if fetch is not None:
                bars = fetch(market, interval, BARS_LIMIT)
                if timeframe == "1d":
                    daily = bars
                else:
                    if market not in daily_cache:
                        daily_cache[market] = fetch(market, "D", DAILY_LIMIT)
                    daily = daily_cache[market]
            else:
                from bot import tradingview
                bars = tradingview.history_bars(market, interval, BARS_LIMIT)
                if timeframe == "1d":
                    daily = bars
                else:
                    if market not in daily_cache:
                        daily_cache[market] = tradingview.history_bars(market, "D", DAILY_LIMIT)
                    daily = daily_cache[market]
        except Exception as exc:  # noqa: BLE001
            log.debug("poi bars failed for %s %s (%s)", market, timeframe, type(exc).__name__)
            continue
        try:
            sig = evaluate(market, bars, daily, setup=setup, timeframe=timeframe)
        except Exception as exc:  # noqa: BLE001
            log.debug("poi evaluate failed for %s %s (%s)", market, timeframe, type(exc).__name__)
            continue
        if sig is None:
            continue
        key = f"{market}|{setup}|{timeframe}|{sig['bar_t']}"
        if key in seen:
            continue
        if now - sig["close_t"] > MAX_AGE_SECONDS.get(timeframe, 180.0):
            log.debug("poi stale bar skipped: %s", key)
            continue
        if sig["risk"] < pa_zones.required_risk(market, sig["ref_price"]):
            continue
        taken_now.add(market)
        try:
            why = sc.request_chart_entry(
                market, sig["side"], sig["risk"], sig["rr"],
                label=sig["label"], tf=TF_SECONDS[timeframe],
                ref_price=sig["ref_price"], stop_level=sig["stop_level"],
                zone_bounds=sig["zone_bounds"])
        except Exception as exc:  # noqa: BLE001
            log.debug("poi queue failed for %s (%s)", market, type(exc).__name__)
            continue
        seen[key] = now
        _save_seen()
        if why:
            log.debug("poi skipped %s: %s", market, why)
            continue
        queued.append(sig["label"])
        log.info("poi setup queued: %s side=%+d risk=%.6g rr=%.1f",
                 sig["label"], sig["side"], sig["risk"], sig["rr"])
    return queued

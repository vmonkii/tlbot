"""Validated price-action zones (order blocks + daily structure), no indicator lines.

The only enabled automatic strategy is the one that passed train / validation /
holdout on real cached 15m bars with spread-only costs and stop-before-target:

  15m  order-block wick zone on BTCUSD and SOLUSD, long only while completed
       daily market structure is bullish (+1) and short only while it is
       bearish (-1). A displacement candle (body >= 1.0 ATR, close in the
       outer 35% of its range) creates the zone from the last opposite
       candle's full wick. Entry waits for a touch (0.15 ATR tolerance) and a
       rejection close (close beyond the near edge, candle direction agrees,
       close location >= 0.55 / <= 0.45). Stop is the far zone edge minus a
       0.25 ATR buffer, target 4R, max hold 24h, minimum risk 8x spread.
       One signal per zone. Completed bars only.

Indicators are used only to size zones / volatility (ATR), never as trend
lines or moving averages. Daily structure is pure swing high/low breaks.
Chart levels use the same completed-bar zones plus confirmed swing points.
"""
from __future__ import annotations

import bisect
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Callable

from bot import tradingview

log = logging.getLogger(__name__)

TF_SECONDS = {"15m": 900}
INTERVAL = {"15m": "15"}
MAX_AGE_SECONDS = {"15m": 120.0}
BARS_LIMIT = 400

# Round-trip spread fraction measured on the broker (zero commission); used
# before AllOut's live spread gate. Same map as the validated lowtf module.
from bot.lowtf import SPREAD_FRAC  # noqa: E402

SETUPS: dict[str, dict[str, Any]] = {
    "ob_daily": {
        "timeframe": "15m",
        "disp": 1.0,          # displacement body in ATR(14)
        "clv_impulse": 0.65,  # close in top/bottom 35% of the impulse range
        "clv_trigger": 0.55,
        "touch_tol": 0.15,    # ATR distance around the zone edge
        "inval": 0.10,        # close beyond the far edge in ATR
        "max_age": 160,       # bars after creation
        "max_zones": 24,
        "ob_lookback": 8,     # candles back for the last opposite candle
        "buf": 0.25,          # stop buffer beyond zone edge in ATR
        "rr": 4.0,
        "hold_bars": 96,      # 24h on 15m
        "min_rc": 8.0,
        "htf_left": 2,
        "htf_right": 2,
    },
}

# (AllOut market, setup, timeframe)
PAIRS: tuple[tuple[str, str, str], ...] = (
    ("BTCUSD", "ob_daily", "15m"),
    ("SOLUSD", "ob_daily", "15m"),
)

_seen: dict[str, float] | None = None
_checked: dict[tuple[str, str], int] = {}


def _seen_path() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    base = p.parent if p.suffix else p
    return base / "pa_seen.json"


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
    except Exception:  # noqa: BLE001
        log.debug("pa seen save failed", exc_info=True)


def _norm_bars(bars: list[dict[str, Any]] | None) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for b in bars or []:
        try:
            t = float(b["t"])
            if t < 1e11:  # seconds from older feeds -> ms
                t *= 1000.0
            o, h, l, c = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (t, o, h, l, c)) or h < l:
            continue
        out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    out.sort(key=lambda b: b["t"])
    dedup: list[dict[str, float]] = []
    for b in out:
        if dedup and int(dedup[-1]["t"]) == int(b["t"]):
            dedup[-1] = b
        else:
            dedup.append(b)
    return dedup


def _atr(h: list[float], l: list[float], c: list[float], period: int = 14) -> list[float]:
    n = len(c)
    if n == 0:
        return []
    tr = [h[0] - l[0]]
    for i in range(1, n):
        pc = c[i - 1]
        tr.append(max(h[i] - l[i], abs(h[i] - pc), abs(l[i] - pc)))
    a = tr[0]
    out = [a]
    for x in tr[1:]:
        a += (x - a) / period
        out.append(a)
    return out


def _structure_dirs(h: list[float], l: list[float], c: list[float],
                    left: int = 2, right: int = 2) -> list[int]:
    """Causal swing-break structure: +1 above last confirmed swing high, -1 below last low."""
    m = len(c)
    out = [0] * m
    last_sh = math.nan
    last_sl = math.nan
    cur = 0
    for i in range(m):
        if i >= left + right:
            j = i - right
            win_h = max(h[j - left:j + right + 1])
            win_l = min(l[j - left:j + right + 1])
            if h[j] >= win_h - 1e-12:
                last_sh = h[j]
            if l[j] <= win_l + 1e-12:
                last_sl = l[j]
        if math.isfinite(last_sh) and c[i] > last_sh:
            cur = 1
        elif math.isfinite(last_sl) and c[i] < last_sl:
            cur = -1
        out[i] = cur
    return out


def daily_structure(daily_bars: list[dict[str, Any]] | None, left: int = 2,
                    right: int = 2) -> list[tuple[int, int]]:
    """Return (bar_end_ms, direction) for each completed daily bar (oldest first)."""
    ds = _norm_bars(daily_bars)
    if len(ds) < left + right + 2:
        return []
    h = [b["h"] for b in ds]
    l = [b["l"] for b in ds]
    c = [b["c"] for b in ds]
    dirs = _structure_dirs(h, l, c, left=left, right=right)
    return [(int(round(ds[i]["t"])) + 86_400_000, dirs[i]) for i in range(len(ds))]


def daily_direction_at(daily_dirs: list[tuple[int, int]], close_ms: int) -> int:
    if not daily_dirs:
        return 0
    ends = [x[0] for x in daily_dirs]
    pos = bisect.bisect_right(ends, close_ms) - 1
    return int(daily_dirs[pos][1]) if pos >= 0 else 0


def _agg_dirs(bars: list[dict[str, float]], tf_min: int, left: int = 2,
              right: int = 2) -> list[tuple[int, int]]:
    """Aggregate base bars into higher-TF bars and return (end_ms, direction)."""
    tf_ms = int(tf_min) * 60_000
    if tf_ms <= 0:
        return []
    buckets: dict[int, dict[str, float]] = {}
    order: list[int] = []
    for b in bars:
        key = int(b["t"] // tf_ms) * tf_ms
        cur = buckets.get(key)
        if cur is None:
            buckets[key] = {"o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
            order.append(key)
        else:
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
    if len(order) < left + right + 2:
        return []
    o = [buckets[k]["o"] for k in order]
    h = [buckets[k]["h"] for k in order]
    l = [buckets[k]["l"] for k in order]
    c = [buckets[k]["c"] for k in order]
    dirs = _structure_dirs(h, l, c, left=left, right=right)
    return [(order[i] + tf_ms, dirs[i]) for i in range(len(order))]


def _map_dirs(dirs: list[tuple[int, int]], bars: list[dict[str, float]], tf_ms: int) -> list[int]:
    if not dirs:
        return [0] * len(bars)
    ends = [x[0] for x in dirs]
    out = []
    for b in bars:
        close_ms = int(round(b["t"])) + tf_ms
        pos = bisect.bisect_right(ends, close_ms) - 1
        out.append(int(dirs[pos][1]) if pos >= 0 else 0)
    return out


def _scan_ob(bars: list[dict[str, float]], struct: list[int], p: dict[str, Any]) -> tuple[dict | None, list[dict]]:
    """Replay the validated causal order-block zone rules on completed bars.

    Mirrors the research lab: existing zones are filtered, triggers are
    checked, then new zones are added at the end of the bar (usable next bar).
    Returns the signal on the final bar (if any) and active zones.
    """
    n = len(bars)
    if n < 20:
        return None, []
    o = [b["o"] for b in bars]
    h = [b["h"] for b in bars]
    l = [b["l"] for b in bars]
    c = [b["c"] for b in bars]
    atr = _atr(h, l, c, 14)
    clv = [(c[i] - l[i]) / (h[i] - l[i]) if h[i] > l[i] else 0.5 for i in range(n)]

    disp = float(p.get("disp", 1.0))
    clv_imp = float(p.get("clv_impulse", 0.65))
    clv_trg = float(p.get("clv_trigger", 0.55))
    touch_tol = float(p.get("touch_tol", 0.15))
    inval = float(p.get("inval", 0.10))
    max_age = int(p.get("max_age", 160))
    max_zones = int(p.get("max_zones", 24))
    lookback = int(p.get("ob_lookback", 8))
    buf = float(p.get("buf", 0.25))

    zones: list[dict[str, Any]] = []
    next_id = 0
    last_sig: dict | None = None
    for i in range(n):
        ai = float(atr[i])
        if not math.isfinite(ai) or ai <= 0:
            continue
        oi, hi, li, ci = o[i], h[i], l[i], c[i]

        kept: list[dict[str, Any]] = []
        for z in zones:
            if i - z["born"] > max_age:
                continue
            if z["dir"] > 0:
                if ci < z["lo"] - inval * ai:
                    continue
            else:
                if ci > z["hi"] + inval * ai:
                    continue
            kept.append(z)
        zones = kept

        long_z = None
        short_z = None
        long_base = 0.0
        short_base = 0.0
        for z in zones:
            if z["used"]:
                continue
            if z["dir"] > 0:
                touched = li <= z["hi"] + touch_tol * ai and hi >= z["lo"] - touch_tol * ai
                if not touched:
                    continue
                ok = ci > z["lo"] and ci > oi and clv[i] >= clv_trg
                if ok:
                    if long_z is None or (z["born"], z["id"]) > (long_z["born"], long_z["id"]):
                        long_z = z
                        long_base = z["lo"]
            else:
                touched = hi >= z["lo"] - touch_tol * ai and li <= z["hi"] + touch_tol * ai
                if not touched:
                    continue
                ok = ci < z["hi"] and ci < oi and clv[i] <= 1.0 - clv_trg
                if ok:
                    if short_z is None or (z["born"], z["id"]) > (short_z["born"], short_z["id"]):
                        short_z = z
                        short_base = z["hi"]

        lz = long_z if struct[i] > 0 else None
        sz = short_z if struct[i] < 0 else None
        if lz is not None and sz is None:
            lz["used"] = True
            lz["touches"] += 1
            stop = long_base - buf * ai
            last_sig = {
                "i": i, "bar_t": int(round(bars[i]["t"])), "side": 1, "close": ci,
                "zone_lo": lz["lo"], "zone_hi": lz["hi"], "zone_born": lz["born"],
                "zone_id": lz["id"], "atr": ai, "struct": struct[i],
                "stop_level": stop, "risk": max(ci - stop, 0.0), "disp_atr": lz.get("disp_atr", 0.0),
            }
        elif sz is not None and lz is None:
            sz["used"] = True
            sz["touches"] += 1
            stop = short_base + buf * ai
            last_sig = {
                "i": i, "bar_t": int(round(bars[i]["t"])), "side": -1, "close": ci,
                "zone_lo": sz["lo"], "zone_hi": sz["hi"], "zone_born": sz["born"],
                "zone_id": sz["id"], "atr": ai, "struct": struct[i],
                "stop_level": stop, "risk": max(stop - ci, 0.0), "disp_atr": sz.get("disp_atr", 0.0),
            }

        # ---- add zones completed at this bar (first usable next bar) ----
        if i >= 2:
            body = ci - oi
            if body >= disp * ai and clv[i] >= clv_imp:
                for j in range(i - 1, max(-1, i - 1 - lookback), -1):
                    if c[j] < o[j]:
                        zlo, zhi = l[j], h[j]
                        if zhi > zlo and zhi - zlo <= 3.0 * ai:
                            zones.append({"id": next_id, "dir": 1, "lo": float(zlo), "hi": float(zhi),
                                          "born": i, "used": False, "touches": 0,
                                          "disp_atr": float(body / max(ai, 1e-12))})
                            next_id += 1
                        break
            elif body <= -disp * ai and clv[i] <= 1.0 - clv_imp:
                for j in range(i - 1, max(-1, i - 1 - lookback), -1):
                    if c[j] > o[j]:
                        zlo, zhi = l[j], h[j]
                        if zhi > zlo and zhi - zlo <= 3.0 * ai:
                            zones.append({"id": next_id, "dir": -1, "lo": float(zlo), "hi": float(zhi),
                                          "born": i, "used": False, "touches": 0,
                                          "disp_atr": float(-body / max(ai, 1e-12))})
                            next_id += 1
                        break
            if len(zones) > max_zones:
                zones.sort(key=lambda x: (x["used"], x["born"]))
                del zones[:len(zones) - max_zones]

    sig = last_sig if (last_sig is not None and last_sig["i"] == n - 1) else None
    return sig, zones


def evaluate(market: str, bars: list[dict[str, Any]] | None,
             daily_bars: list[dict[str, Any]] | None = None,
             setup: str = "ob_daily", timeframe: str = "15m") -> dict[str, Any] | None:
    """Return the validated 15m order-block signal on the latest completed bar."""
    p = SETUPS.get(setup)
    if p is None or p["timeframe"] != timeframe:
        return None
    bs = _norm_bars(bars)
    if len(bs) < 30:
        return None
    dd = daily_structure(daily_bars, int(p["htf_left"]), int(p["htf_right"]))
    struct = _map_dirs(dd, bs, int(TF_SECONDS[timeframe]) * 1000)
    sig, _zones = _scan_ob(bs, struct, p)
    if sig is None:
        return None
    last = bs[-1]
    close_t = (last["t"] + int(TF_SECONDS[timeframe]) * 1000) / 1000.0
    return {
        "market": market, "side": int(sig["side"]), "bar_t": int(sig["bar_t"]),
        "close": float(sig["close"]), "ref_price": float(sig["close"]),
        "stop_level": float(sig["stop_level"]), "risk": float(sig["risk"]),
        "rr": float(p["rr"]), "zone_lo": float(sig["zone_lo"]), "zone_hi": float(sig["zone_hi"]),
        "zone_born": int(sig["zone_born"]), "atr": float(sig["atr"]),
        "struct": int(sig["struct"]), "close_t": close_t,
        "timeframe": timeframe, "setup": setup,
        "label": f"pa {market} {setup} {timeframe}",
        "zone_bounds": (float(sig["zone_lo"]), float(sig["zone_hi"])),
    }


def required_risk(market: str, price: float) -> float:
    """Minimum risk distance for the setup: 8x measured spread (zero fees)."""
    frac = SPREAD_FRAC.get(str(market).upper())
    if frac is None:
        return 0.0
    return float(price) * float(frac) * 8.0


def cost_price(market: str, price: float) -> float:
    """Spread-only round-trip cost estimate, matching the research cache."""
    frac = SPREAD_FRAC.get(str(market).upper())
    return float(price) * float(frac) if frac is not None else 0.0


def key_levels(market: str, bars: list[dict[str, Any]] | None,
               tf_min: int = 15, price: float | None = None,
               daily_bars: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Nearest price-action POI zones above and below price from completed bars.

    Levels are order blocks, fair-value gaps and confirmed swing pivots from
    real candles. No moving averages or indicator lines.
    """
    bs = _norm_bars(bars)
    if len(bs) < 20:
        return {}
    n = len(bs)
    o = [b["o"] for b in bs]
    h = [b["h"] for b in bs]
    l = [b["l"] for b in bs]
    c = [b["c"] for b in bs]
    atr = _atr(h, l, c, 14)
    px = float(price) if price and price > 0 else c[-1]
    zones: list[dict[str, Any]] = []
    start = max(2, n - 240)
    for i in range(start, n):
        ai = float(atr[i])
        if ai <= 0:
            continue
        # Fair value gaps (3-bar imbalance)
        if l[i] > h[i - 2]:
            zones.append({"kind": "fvg", "dir": 1, "lo": h[i - 2], "hi": l[i], "born": i})
        if h[i] < l[i - 2]:
            zones.append({"kind": "fvg", "dir": -1, "lo": h[i], "hi": l[i - 2], "born": i})
        # Displacement order block (same rule family as the validated setup)
        body = c[i] - o[i]
        clv = (c[i] - l[i]) / (h[i] - l[i]) if h[i] > l[i] else 0.5
        if body >= 1.0 * ai and clv >= 0.65:
            for j in range(i - 1, max(start - 1, i - 9), -1):
                if c[j] < o[j]:
                    zones.append({"kind": "order block", "dir": 1, "lo": l[j], "hi": h[j], "born": i})
                    break
        elif body <= -1.0 * ai and clv <= 0.35:
            for j in range(i - 1, max(start - 1, i - 9), -1):
                if c[j] > o[j]:
                    zones.append({"kind": "order block", "dir": -1, "lo": l[j], "hi": h[j], "born": i})
                    break
        # Confirmed swing pivots (2 left / 2 right)
        if i >= start + 4:
            j = i - 2
            if h[j] >= max(h[j - 2:j + 3]) - 1e-12:
                pad = 0.15 * ai
                zones.append({"kind": "swing high", "dir": -1, "lo": h[j] - pad, "hi": h[j] + pad, "born": i})
            if l[j] <= min(l[j - 2:j + 3]) + 1e-12:
                pad = 0.15 * ai
                zones.append({"kind": "swing low", "dir": 1, "lo": l[j] - pad, "hi": l[j] + pad, "born": i})
    # Keep zones near the current price (recent and relevant)
    live: list[dict[str, Any]] = []
    for z in zones:
        if z["hi"] < px - 6.0 * float(atr[-1]) or z["lo"] > px + 6.0 * float(atr[-1]):
            continue
        if z["dir"] > 0 and z["lo"] > px:
            continue  # demand below price only
        if z["dir"] < 0 and z["hi"] < px:
            continue  # supply above price only
        live.append(z)
    supports = sorted([z for z in live if z["dir"] > 0], key=lambda z: px - z["hi"])
    resistances = sorted([z for z in live if z["dir"] < 0], key=lambda z: z["lo"] - px)
    sup = supports[0] if supports else None
    res = resistances[0] if resistances else None
    out: dict[str, Any] = {"price": px, "atr": float(atr[-1]),
                           "support": sup, "resistance": res,
                           "nearest_support": sup, "nearest_resistance": res,
                           "zones": supports[:4] + resistances[:4]}
    ds = _norm_bars(daily_bars)
    if len(ds) >= 2:
        prev = ds[-2]
        out["pdh"] = prev["h"]
        out["pdl"] = prev["l"]
    return out


def chart_signal(market: str, tf_min: int, bars: list[dict[str, Any]] | None,
                 price: float | None = None,
                 daily_bars: list[dict[str, Any]] | None = None,
                 tv_symbol: str | None = None) -> dict[str, Any] | None:
    """Price-action zone setup for a chart timeframe (completed bars only)."""
    bs = _norm_bars(bars)
    if len(bs) < 50:
        return None
    tf_min = max(1, int(tf_min))
    tf_s = tf_min * 60
    p = SETUPS["ob_daily"]
    if tf_min == 15 and daily_bars:
        dd = daily_structure(daily_bars, int(p["htf_left"]), int(p["htf_right"]))
        struct = _map_dirs(dd, bs, tf_s * 1000)
    else:
        htf_min = min(1440, max(15, tf_min * 4))
        dd = _agg_dirs(bs, htf_min, 2, 2)
        struct = _map_dirs(dd, bs, tf_s * 1000)
    sig, zones = _scan_ob(bs, struct, p)
    if sig is None:
        return None
    px = float(price) if price and price > 0 else float(bs[-1]["c"])
    side = int(sig["side"])
    stop = float(sig["stop_level"])
    if (side > 0 and px <= stop) or (side < 0 and px >= stop):
        return None
    risk = abs(px - stop)
    if risk <= 0:
        return None
    # Target: fixed 3R unless a real opposing POI sits inside 3R but beyond 1.5R.
    target = px + side * 3.0 * risk
    if side > 0:
        opposes = [z["lo"] for z in zones if z["dir"] < 0 and z["lo"] > px + 1.5 * risk]
        if opposes and min(opposes) <= px + 3.0 * risk:
            target = min(opposes)
    else:
        opposes = [z["hi"] for z in zones if z["dir"] > 0 and z["hi"] < px - 1.5 * risk]
        if opposes and max(opposes) >= px - 3.0 * risk:
            target = max(opposes)
    structure = "bullish" if int(sig["struct"]) > 0 else ("bearish" if int(sig["struct"]) < 0 else "neutral")
    validated = (market.upper() in {m for m, _s, _t in PAIRS}) and tf_min == 15
    score = 62 + min(15, int(sig.get("disp_atr", 0.0) * 6)) + (8 if sig["zone_born"] >= sig["i"] - 20 else 3)
    if risk >= required_risk(market, px):
        score += 6
    score = max(0, min(99, int(score)))
    now = int(time.time())
    return {
        "name": str(market).upper(), "tv_symbol": tv_symbol or tradingview.tv_symbol(market),
        "side": side, "entry": px, "stop": stop, "target": target,
        "score": score, "kind": "order block zone",
        "tf": tf_min * 60, "tf_min": tf_min, "at": now,
        "bucket": now // max(60, tf_min * 60),
        "atr": float(sig["atr"]),
        "zone_lo": float(sig["zone_lo"]), "zone_hi": float(sig["zone_hi"]),
        "zone_born": int(sig["zone_born"]), "zone_age": int(sig["i"] - sig["zone_born"]),
        "ref_price": float(sig["close"]), "risk": risk,
        "rr": abs(target - px) / risk, "structure": structure,
        "validated": bool(validated), "reason": "zone rejection close",
        "rating": 0.0, "rsi": None,
    }


def raw_signal(market: str, setup: str, timeframe: str, bars: list[dict[str, Any]],
               daily_bars: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    return evaluate(market, bars, daily_bars, setup=setup, timeframe=timeframe)


def poll(bot: Any, uid: Any,
         fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
         pairs: tuple[tuple[str, str, str], ...] | None = None,
         now: float | None = None) -> list[str]:
    """Scan validated 15m PA pairs once per completed bar and queue with AllOut."""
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
        try:
            bars = (fetch(market, interval, BARS_LIMIT) if fetch is not None
                    else tradingview.history_bars(market, interval, BARS_LIMIT))
            daily = (fetch(market, "D", 120) if fetch is not None
                     else tradingview.history_bars(market, "D", 120))
        except Exception as exc:  # noqa: BLE001
            log.debug("pa bars failed for %s (%s)", market, type(exc).__name__)
            continue
        try:
            sig = evaluate(market, bars, daily, setup=setup, timeframe=timeframe)
        except Exception as exc:  # noqa: BLE001
            log.debug("pa evaluate failed for %s (%s)", market, type(exc).__name__)
            continue
        if sig is None:
            continue
        key = f"{market}|{setup}|{timeframe}|{sig['bar_t']}"
        if key in seen:
            continue
        close_t = (sig["bar_t"] + tf_ms) / 1000.0
        if now - close_t > MAX_AGE_SECONDS.get(timeframe, 120.0):
            log.debug("pa stale bar skipped: %s", key)
            continue
        if sig["risk"] < required_risk(market, sig["ref_price"]):
            continue
        taken_now.add(market)
        try:
            why = sc.request_chart_entry(
                market, sig["side"], sig["risk"], sig["rr"],
                label=sig["label"], tf=TF_SECONDS[timeframe],
                ref_price=sig["ref_price"], stop_level=sig["stop_level"],
                zone_bounds=sig["zone_bounds"])
        except Exception as exc:  # noqa: BLE001
            log.debug("pa queue failed for %s (%s)", market, type(exc).__name__)
            continue
        seen[key] = now
        _save_seen()
        if why:
            log.debug("pa skipped %s: %s", market, why)
            continue
        queued.append(sig["label"])
        log.info("pa setup queued: %s side=%+d risk=%.6g rr=%.1f",
                 sig["label"], sig["side"], sig["risk"], sig["rr"])
    return queued

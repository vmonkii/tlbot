"""Size the take-profit target by volume and volatility.

A volume/volatility spike at entry ("hot") usually means the move is already
stretched, so the target is shortened and profit is banked sooner. A thin or
quiet market ("quiet") also gets a shorter target. Normal conditions keep the
setup's own target. The reading is taken from real bars just before entry:

  rel_volume  last closed bar volume / median of the 20 bars before it
  atr_ratio   ATR(14) / median ATR(14) of the 50 bars before it

Volume is real on crypto and tick volume on forex/metals/indices. If the feed
gives no volume, volatility alone decides. If neither is readable the setup's
own target stays unchanged. Every reading is stored on the trade so reviews
can confirm or correct the size later.
"""
from __future__ import annotations

import math
import statistics
import threading
import time
from typing import Any

ATR_PERIOD = 14
VOL_LOOKBACK = 20
ATR_LOOKBACK = 50
BARS_LIMIT = 140
CACHE_TTL = 90.0
MIN_MULT = 0.50
MAX_MULT = 1.35

_CACHE: dict[tuple[str, int], tuple[dict[str, Any], float]] = {}
_LOCK = threading.Lock()


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def clear_cache() -> None:
    """Forget cached readings (tests and a fresh start)."""
    with _LOCK:
        _CACHE.clear()


def _empty() -> dict[str, Any]:
    return {"rel_volume": None, "atr_ratio": None, "atr_pct": None, "atr": None,
            "prev_high": None, "prev_low": None, "last_close": None,
            "bars": 0, "tp_mult": 1.0, "tp_reason": "", "bucket": "unknown",
            "tp_bucket": "unknown"}


def read_regime(bars: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Measure relative volume and ATR ratio on completed bars (oldest first)."""
    out = _empty()
    try:
        clean: list[tuple[float, float, float, float]] = []
        for b in bars or []:
            if not isinstance(b, dict):
                continue
            o = _num(b.get("o", b.get("open")))
            h = _num(b.get("h", b.get("high")))
            l = _num(b.get("l", b.get("low")))
            c = _num(b.get("c", b.get("close")))
            if None in (o, h, l, c) or min(o, h, l, c) <= 0 or h < l:
                continue
            v = _num(b.get("v", b.get("volume")))
            clean.append((h, l, c, v if v is not None and v > 0 else 0.0))
        n = len(clean)
        out["bars"] = n
        if n < ATR_PERIOD + 1:
            return out
        trs: list[float] = []
        prev_c: float | None = None
        for h, l, c, _v in clean:
            tr = h - l if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
            trs.append(tr)
            prev_c = c
        # Simple ATR(14) at each bar from the first full window onward.
        atrs: list[float] = []
        run = sum(trs[:ATR_PERIOD])
        atrs.append(run / ATR_PERIOD)
        for i in range(ATR_PERIOD, n):
            run += trs[i] - trs[i - ATR_PERIOD]
            atrs.append(run / ATR_PERIOD)
        atr = atrs[-1]
        close = clean[-1][2]
        recent = clean[-min(5, n):]
        out["prev_high"] = round(max(h for h, _l, _c, _v in recent), 8)
        out["prev_low"] = round(min(l for _h, l, _c, _v in recent), 8)
        out["last_close"] = round(close, 8)
        if atr > 0 and close > 0:
            out["atr"] = round(atr, 8)
            out["atr_pct"] = round(atr / close * 100.0, 4)
        prior_atrs = atrs[:-1][-ATR_LOOKBACK:]
        if len(prior_atrs) >= 10 and atr > 0:
            med_atr = statistics.median(prior_atrs)
            if med_atr > 0:
                out["atr_ratio"] = round(atr / med_atr, 3)
        prior_vols = [v for _h, _l, _c, v in clean[-VOL_LOOKBACK - 1:-1] if v > 0]
        last_vol = clean[-1][3]
        if last_vol > 0 and len(prior_vols) >= 10:
            med_vol = statistics.median(prior_vols)
            if med_vol > 0:
                out["rel_volume"] = round(last_vol / med_vol, 3)
    except Exception:  # noqa: BLE001 - a bad bar list must not block a trade
        return _empty()
    return out


def target_multiplier(regime: dict[str, Any] | None) -> tuple[float, str, str]:
    """Return (target multiplier, bucket, plain-language reason).

    bucket: 'hot' (volume/volatility spike, shortened so profit is banked
    sooner), 'quiet' (thin or quiet, shortened), 'normal' or 'unknown'.
    """
    reg = regime if isinstance(regime, dict) else {}
    rv = _num(reg.get("rel_volume"))
    ar = _num(reg.get("atr_ratio"))
    if rv is None and ar is None:
        return 1.0, "unknown", ""
    vol_hi = rv is not None and rv >= 1.4
    vol_low = rv is not None and rv <= 0.80
    atr_hi = ar is not None and ar >= 1.20
    atr_low = ar is not None and ar <= 0.85
    if vol_hi and atr_hi:
        mult, bucket, why = 0.65, "hot", "spike, bank sooner"
    elif vol_hi:
        mult, bucket, why = 0.65, "hot", "volume spike, bank sooner"
    elif atr_hi:
        mult, bucket, why = 0.65, "hot", "volatility spike, bank sooner"
    elif vol_low or atr_low:
        mult, bucket, why = 0.80, "quiet", "thin fuel, bank nearer"
    else:
        mult, bucket, why = 1.0, "normal", "target unchanged"
    mult = round(_clamp(mult, MIN_MULT, MAX_MULT), 3)
    bits: list[str] = []
    if rv is not None:
        bits.append(f"volume {rv:.1f}x normal")
    if ar is not None:
        bits.append(f"volatility {ar:.1f}x normal")
    detail = ", ".join(bits)
    return mult, bucket, f"{detail}: target {mult:.2f}x ({why})"


def stretch_atr(price: Any, side: int, regime: dict[str, Any] | None) -> float | None:
    """How far price already ran from the prior 5 bars, in ATR units.

    The bars are shifted to the live price first, so a feed with a small basis
    (index CFDs) still gives a true distance. None when data is missing.
    """
    try:
        px = _num(price)
        s = 1 if int(side) > 0 else (-1 if int(side) < 0 else 0)
        reg = regime if isinstance(regime, dict) else {}
        atr = _num(reg.get("atr"))
        last_close = _num(reg.get("last_close"))
        prev_high = _num(reg.get("prev_high"))
        prev_low = _num(reg.get("prev_low"))
        if s == 0 or px is None or px <= 0 or atr is None or atr <= 0:
            return None
        if last_close is None or prev_high is None or prev_low is None:
            return None
        shift = px - last_close
        if s > 0:
            return max(0.0, (px - (prev_low + shift)) / atr)
        return max(0.0, ((prev_high + shift) - px) / atr)
    except Exception:  # noqa: BLE001 - keep the entry path alive
        return None


def _regime_from_bars(bars: list[dict[str, Any]] | None) -> dict[str, Any]:
    reg = read_regime(bars)
    mult, bucket, reason = target_multiplier(reg)
    reg.update({"tp_mult": mult, "bucket": bucket, "tp_bucket": bucket, "tp_reason": reason})
    return reg


def _fetch_bars(symbol: str, tf: int, limit: int = BARS_LIMIT) -> list[dict[str, Any]]:
    """Recent completed bars with volume for one market/timeframe."""
    from bot import live_validation, tradingview
    interval = live_validation.INTERVAL_FOR_TF.get(int(tf or 0))
    if not interval:
        return []
    return tradingview.history_bars(symbol, interval, int(limit))


def regime_for(symbol: str, tf: int, *, now: float | None = None,
               bars: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Volume + volatility reading for one market/timeframe (cached ~90s).

    Never raises. Returns neutral values when bars are missing.
    """
    try:
        key = (str(symbol or "").upper(), int(tf or 0))
        now_ts = float(now if now is not None else time.time())
        if bars is not None:
            return _regime_from_bars(bars)
        with _LOCK:
            hit = _CACHE.get(key)
        if hit is not None and 0.0 <= now_ts - hit[1] < CACHE_TTL:
            return dict(hit[0])
        try:
            fetched = _fetch_bars(key[0], key[1])
        except Exception:  # noqa: BLE001 - no data is a neutral reading
            fetched = []
        reg = _regime_from_bars(fetched)
        with _LOCK:
            _CACHE[key] = (dict(reg), now_ts)
        return reg
    except Exception:  # noqa: BLE001
        return _empty()


def apply_target(target: float | None, *, side: int, entry: float, stop: float,
                 regime: dict[str, Any] | None, learned: float | None = 1.0
                 ) -> tuple[float | None, float, str]:
    """Apply the regime multiplier (and a learned correction) to one target.

    Returns (new_target, multiplier_used, plain note). Missing or bad inputs
    return the original target with multiplier 1.0, so an entry is never blocked.
    """
    try:
        tg = _num(target)
        if tg is None or tg <= 0:
            return target, 1.0, ""
        s = 1 if int(side) > 0 else (-1 if int(side) < 0 else 0)
        px = _num(entry)
        if s == 0 or px is None or px <= 0:
            return tg, 1.0, ""
        reg = regime if isinstance(regime, dict) else {}
        prior = _clamp(_num(reg.get("tp_mult")) or 1.0, 0.55, 1.30)
        learn = _clamp(_num(learned) or 1.0, 0.75, 1.30)
        mult = _clamp(prior * learn, MIN_MULT, MAX_MULT)
        if abs(mult - 1.0) < 1e-9:
            return tg, 1.0, ""
        dist = abs(tg - px)
        if dist <= 0:
            return tg, 1.0, ""
        new_tg = px + s * dist * mult
        if not (math.isfinite(new_tg) and new_tg > 0) or s * (new_tg - px) <= 0:
            return tg, 1.0, ""
        bits: list[str] = []
        why = str(reg.get("tp_reason") or "").strip()
        if why and abs(prior - 1.0) > 1e-9:
            bits.append(why)
        if abs(learn - 1.0) > 1e-9:
            bits.append(f"trade reviews: target x{learn:.2f}")
        return new_tg, round(mult, 3), "; ".join(bits)
    except Exception:  # noqa: BLE001
        return target, 1.0, ""


def context_fields(regime: dict[str, Any] | None) -> dict[str, Any]:
    """Small dict saved in the trade's market context for later reviews."""
    reg = regime if isinstance(regime, dict) else {}
    out: dict[str, Any] = {}
    rv = _num(reg.get("rel_volume"))
    ar = _num(reg.get("atr_ratio"))
    ap = _num(reg.get("atr_pct"))
    if rv is not None:
        out["rel_volume"] = round(rv, 3)
    if ar is not None:
        out["atr_ratio"] = round(ar, 3)
    if ap is not None:
        out["atr_pct"] = round(ap, 4)
    chase = _num(reg.get("chase_atr"))
    if chase is not None:
        out["chase_atr"] = round(chase, 3)
    bucket = str(reg.get("bucket") or "").strip().lower()
    if bucket and bucket != "unknown":
        out["tp_bucket"] = bucket
        mult = _num(reg.get("tp_mult"))
        if mult is not None:
            out["tp_mult"] = round(mult, 3)
        why = str(reg.get("tp_reason") or "").strip()
        if why:
            out["tp_reason"] = why[:160]
    return out

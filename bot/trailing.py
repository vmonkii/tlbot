"""Resolve trailing-stop settings into real price distances.

The user can set trailing rules in four units:
  points   - the legacy UI unit (asset-class scaled, same as /settargets)
  percent  - percent of the entry price
  atr      - multiple of the signal ATR
  r        - multiple of the setup's initial risk (entry to stop)

Each of trail / activation / lock is resolved on its own so a rule can mix
units, e.g. trail = 1.5 ATR, activation = 1R, lock = 0.
"""
from __future__ import annotations

import math
from typing import Any


def _float(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def _normalize_mode(mode: Any) -> str:
    text = str(mode or "points").strip().lower()
    if text in {"pt", "pts", "point", "points", "pips", "pip"}:
        return "points"
    if text in {"%", "pct", "percent", "percentage"}:
        return "percent"
    if text == "atr":
        return "atr"
    if text in {"r", "risk"}:
        return "r"
    return "points"


def _distance(
    mode: Any,
    value: Any,
    *,
    legacy_points: Any,
    symbol: str,
    entry_price: float,
    risk: float,
    atr: float | None,
) -> float:
    kind = _normalize_mode(mode)
    number = _float(value)
    if kind == "points":
        # Backward compatibility: old settings only fill the *_points fields.
        if number <= 0:
            number = _float(legacy_points)
        if number <= 0:
            return 0.0
        try:
            from bot.engine import _points_to_price_distance as _p2d
            out = _float(_p2d(number, symbol=symbol, reference_price=entry_price))
        except Exception:  # noqa: BLE001 - never break the exit loop
            out = number
        return max(0.0, out)
    if kind == "percent":
        if number <= 0 or entry_price <= 0:
            return 0.0
        return max(0.0, entry_price * number / 100.0)
    if kind == "atr":
        if number <= 0 or not atr or _float(atr) <= 0:
            return 0.0
        return max(0.0, _float(atr) * number)
    if kind == "r":
        if number <= 0 or risk <= 0:
            return 0.0
        return max(0.0, risk * number)
    return 0.0


def resolve_trailing(
    settings: Any,
    *,
    symbol: str,
    entry_price: float,
    stop_price: float | None,
    atr: float | None = None,
) -> tuple[float, float, float]:
    """Return (trail_distance, activation_distance, lock_distance) in price units."""
    entry = _float(entry_price)
    stop = _float(stop_price)
    risk = abs(entry - stop) if entry > 0 and stop > 0 else 0.0
    # Backward compatibility: old callers/tests set only the legacy
    # trailing_stop_points field. The new defaults are trailing_mode='r',
    # trailing_value=0.8, activation 1R, lock 0, so when the legacy points are
    # non-zero and the new R rule is still untouched, honor the points rule.
    legacy_points = (
        _normalize_mode(getattr(settings, "trailing_mode", "points")) == "r"
        and abs(_float(getattr(settings, "trailing_value", 0.0)) - 0.8) < 1e-9
        and _float(getattr(settings, "trailing_stop_points", 0.0)) > 0
        and abs(_float(getattr(settings, "trailing_activation_value", 0.0)) - 1.0) < 1e-9
        and _float(getattr(settings, "trailing_lock_value", 0.0)) <= 0
    )
    if legacy_points:
        trail = _distance(
            "points", 0, legacy_points=getattr(settings, "trailing_stop_points", 0.0),
            symbol=symbol, entry_price=entry, risk=risk, atr=atr)
        activation = _distance(
            "points", 0, legacy_points=getattr(settings, "trailing_activation_points", 0.0),
            symbol=symbol, entry_price=entry, risk=risk, atr=atr)
        lock = _distance(
            "points", 0, legacy_points=getattr(settings, "trailing_lock_in_points", 0.0),
            symbol=symbol, entry_price=entry, risk=risk, atr=atr)
        return trail, activation, lock
    trail = _distance(
        getattr(settings, "trailing_mode", "points"),
        getattr(settings, "trailing_value", 0.0),
        legacy_points=getattr(settings, "trailing_stop_points", 0.0),
        symbol=symbol,
        entry_price=entry,
        risk=risk,
        atr=atr,
    )
    activation = _distance(
        getattr(settings, "trailing_activation_mode", "points"),
        getattr(settings, "trailing_activation_value", 0.0),
        legacy_points=getattr(settings, "trailing_activation_points", 0.0),
        symbol=symbol,
        entry_price=entry,
        risk=risk,
        atr=atr,
    )
    lock = _distance(
        getattr(settings, "trailing_lock_mode", "points"),
        getattr(settings, "trailing_lock_value", 0.0),
        legacy_points=getattr(settings, "trailing_lock_in_points", 0.0),
        symbol=symbol,
        entry_price=entry,
        risk=risk,
        atr=atr,
    )
    return trail, activation, lock

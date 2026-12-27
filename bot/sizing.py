"""One rule for position size: loss at the stop should land on the risk budget.

A "spec" describes one unit of the broker's order quantity (lot/contract/coin):
  value_per_point  USD gained or lost per 1.0 price move
  step, min, max   the quantities the broker accepts (max 0 = no limit)
"""
from __future__ import annotations

import math


def floor_to_step(qty: float, step: float) -> float:
    return round(math.floor(qty / step + 1e-9) * step, 8)


def size_for_risk(risk_usd: float, entry: float, stop: float, spec: dict) -> float:
    """Broker step closest to the budget; never below the broker minimum.

    If even the minimum is bigger than the budget, the minimum is taken.
    Returns 0.0 when any input is missing or not a real number, so a broken
    quote or spec can never produce a negative or NaN order size.
    """
    try:
        entry, stop = float(entry), float(stop)
        risk_usd = float(risk_usd)
        value_per_point = float(spec["value_per_point"])
        step = float(spec["step"])
        min_qty = float(spec.get("min", 0.0) or 0.0)
        max_qty = float(spec.get("max", 0.0) or 0.0)
    except (KeyError, TypeError, ValueError):
        return 0.0
    if not all(map(math.isfinite, (entry, stop, risk_usd, value_per_point, step, min_qty, max_qty))):
        return 0.0
    if step <= 0 or value_per_point <= 0 or risk_usd <= 0 or min_qty < 0 or max_qty < 0:
        return 0.0
    per_unit = abs(entry - stop) * value_per_point
    if not (math.isfinite(per_unit) and per_unit > 0):
        return 0.0
    qty = max(min_qty, round(round(risk_usd / per_unit / step) * step, 8))
    if max_qty > 0:
        qty = min(qty, floor_to_step(max_qty, step))
    if not math.isfinite(qty) or qty <= 0:
        return 0.0
    return qty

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
    """
    per_unit = abs(float(entry) - float(stop)) * float(spec["value_per_point"])
    if not (math.isfinite(per_unit) and per_unit > 0 and risk_usd > 0):
        return 0.0
    step = spec["step"]
    qty = max(spec["min"], round(round(risk_usd / per_unit / step) * step, 8))
    if spec.get("max", 0) > 0:
        qty = min(qty, floor_to_step(spec["max"], step))
    return qty

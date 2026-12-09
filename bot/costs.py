"""Commission / spread / slippage model.

The engine previously booked GROSS pnl only. Rapid-fire scalping lives or dies
on costs (a +$2 scalp is often a net loser), so every strategy now:
  * is gated on target distance vs. round-trip cost (see fee gate in engine),
  * books fees into daily P&L,
  * is judged by the brain on NET results.

Defaults are deliberately conservative estimates; override with /setfees.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# Futures commissions + exchange fees, USD per contract per side (typical retail).
_MICRO_ROOTS = ("MES", "MNQ", "M2K", "MYM", "MGC", "MCL")
FUTURES_MICRO_USD_SIDE = 0.75
FUTURES_STD_USD_SIDE = 2.25
FUTURES_SLIP_TICKS_SIDE = 0.5

# Round-trip cost as % of price (commission + spread + slippage) for non-futures.
PCT_ROUND_TRIP = {
    "crypto": 0.12,    # ~0.05% taker/side + slippage
    "fx": 0.012,
    "indices": 0.025,
    "metals": 0.02,
    "energy": 0.05,
}
DEFAULT_PCT = 0.05


@dataclass(frozen=True)
class CostModel:
    pct_round_trip: float | None       # % of price, round trip (None for futures)
    usd_per_contract_side: float | None
    slip_ticks_side: float


def _meta(symbol: str) -> tuple[float, float, str]:
    from bot.engine import _asset_class_for, _symbol_meta  # lazy: avoids import cycle

    tick_size, tick_value = _symbol_meta(symbol)
    return tick_size, tick_value, _asset_class_for(symbol)


def _nonnegative(value: Any) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("Fee estimates must be finite and nonnegative.")
    return result


def cost_model_for(symbol: str, overrides: dict[str, Any] | None = None) -> CostModel:
    overrides = overrides or {}
    _tick, _val, asset = _meta(symbol)
    upper = (symbol or "").upper()
    if asset == "futures":
        micro = upper.startswith(_MICRO_ROOTS)
        usd = _nonnegative(overrides.get("usd_per_contract_side",
                           FUTURES_MICRO_USD_SIDE if micro else FUTURES_STD_USD_SIDE))
        slip = _nonnegative(overrides.get("slip_ticks_side") if overrides.get("slip_ticks_side") is not None
                     else FUTURES_SLIP_TICKS_SIDE)
        return CostModel(None, usd, slip)
    pct = _nonnegative(overrides.get("pct_round_trip", PCT_ROUND_TRIP.get(asset, DEFAULT_PCT)))
    return CostModel(pct, None, 0.0)


def round_trip_cost_price(symbol: str, price: float, overrides: dict[str, Any] | None = None) -> float:
    """Round-trip cost expressed in PRICE units (comparable to SL/TP distance)."""
    model = cost_model_for(symbol, overrides)
    tick_size, tick_value, _ = _meta(symbol)
    if model.pct_round_trip is not None:
        return max(0.0, float(price) * model.pct_round_trip / 100.0)
    if tick_size <= 0 or tick_value <= 0:
        return 0.0
    per_price_unit = tick_value / tick_size                  # USD per 1.0 price move per contract
    commission_price = (2.0 * float(model.usd_per_contract_side or 0.0)) / per_price_unit
    slip_price = 2.0 * model.slip_ticks_side * tick_size
    return commission_price + slip_price


def round_trip_cost_money(
    symbol: str, price: float, qty: float, overrides: dict[str, Any] | None = None
) -> float:
    """Round-trip cost in account currency for `qty` units/contracts."""
    tick_size, tick_value, _ = _meta(symbol)
    if tick_size <= 0 or tick_value <= 0 or qty <= 0:
        return 0.0
    per_price_unit = tick_value / tick_size
    return round_trip_cost_price(symbol, price, overrides) * per_price_unit * float(qty)


def required_move_price(symbol: str, price: float, gate_x: float = 1.5,
                        overrides: dict[str, Any] | None = None) -> float:
    """Smallest favourable move (price units) that clears the fee gate.

    A trade must travel this far before its round-trip cost is paid x times
    over; it is what /fees shows so the cost screen is never a mystery.
    """
    cost = round_trip_cost_price(symbol, price, overrides)
    return max(0.0, float(gate_x)) * cost


def cost_in_ticks(symbol: str, price: float, overrides: dict[str, Any] | None = None) -> float:
    tick_size, _value, _asset = _meta(symbol)
    if tick_size <= 0:
        return 0.0
    return round_trip_cost_price(symbol, price, overrides) / tick_size


def describe(symbol: str, price: float, overrides: dict[str, Any] | None = None) -> str:
    model = cost_model_for(symbol, overrides)
    cost_p = round_trip_cost_price(symbol, price, overrides)
    if model.pct_round_trip is not None:
        basis = f"{model.pct_round_trip:.3f}% round trip"
    else:
        basis = (f"${model.usd_per_contract_side:.2f}/contract/side + "
                 f"{model.slip_ticks_side:g} tick slippage/side")
    return f"{basis} (~{cost_p:.4g} price units)"

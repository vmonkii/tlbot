"""Margin-aware sizing helpers.

Risk is sized off AVAILABLE margin (free buying power), never total balance, and
the final quantity is capped so notional margin never exceeds what is free.
Available margin already shrinks while a trade is open, so sizing adapts itself.
"""
from __future__ import annotations

import math
from typing import Any

# Conservative intraday margin per contract (USD). Override per account with
# StrategySettings.margin_per_contract_override when your broker differs.
FUTURES_MARGIN_USD = {
    "MES": 100.0, "MNQ": 200.0, "M2K": 80.0, "MYM": 70.0, "MGC": 150.0, "MCL": 150.0,
    "ES": 1000.0, "NQ": 2000.0, "RTY": 800.0, "YM": 700.0, "GC": 1500.0, "CL": 1500.0, "SI": 2000.0,
}
# Assumed leverage for non-futures (margin per unit = notional / leverage).
LEVERAGE = {"crypto": 5.0, "fx": 30.0, "indices": 20.0, "metals": 20.0, "energy": 10.0}
DEFAULT_LEVERAGE = 10.0

AVAILABLE_KEYS = ("availableMargin", "available_margin", "freeMargin", "free_margin",
                  "buyingPower", "availableFunds", "cashAvailableToTrade", "marginAvailable")
USED_KEYS = ("marginUsed", "usedMargin", "used_margin", "initialMargin", "totalMarginUsed",
             "maintenanceMargin", "margin")
EQUITY_KEYS = ("netLiq", "equity", "accountBalance", "balance", "cashBalance", "account_balance")


def _num(raw: Any) -> float | None:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def available_margin_from_account(account: dict[str, Any]) -> float | None:
    """Free margin only. Falls back to equity - used margin, never raw balance."""
    for key in AVAILABLE_KEYS:
        v = _num(account.get(key))
        if v is not None:
            return max(0.0, v)
    equity = next((v for k in EQUITY_KEYS if (v := _num(account.get(k))) is not None), None)
    used = next((v for k in USED_KEYS if (v := _num(account.get(k))) is not None), None)
    if equity is not None and used is not None:
        return max(0.0, equity - used)
    return None


def fetch_available_margin(client: Any, account_id: Any, account_spec: Any) -> float | None:
    """Blocking call: broker's free margin for the selected account, or None."""
    getter = getattr(client, "get_available_margin", None)
    if callable(getter):
        try:
            v = _num(getter(account_id=account_id, account_spec=account_spec))
            if v is not None:
                return max(0.0, v)
        except Exception:
            pass
    try:
        accounts = client.list_accounts()
    except Exception:
        return None
    want_id = str(account_id or "").strip().lower()
    want_name = str(account_spec or "").strip().lower()
    for acc in accounts or []:
        if (want_id and str(acc.get("id", "")).strip().lower() == want_id) or \
           (want_name and str(acc.get("name", "")).strip().lower() == want_name):
            return available_margin_from_account(acc)
    return None


def margin_per_unit(symbol: str, price: float, per_price_unit: float, asset: str,
                    client: Any = None, override: float = 0.0) -> float:
    """Initial margin (USD) needed per contract/unit. Blocking (may call broker)."""
    if override and override > 0:
        return float(override)
    for name in ("get_margin_requirement", "margin_per_contract", "get_initial_margin"):
        fn = getattr(client, name, None)
        if callable(fn):
            try:
                v = _num(fn(symbol))
                if v and v > 0:
                    return v
            except Exception:
                pass
    upper = (symbol or "").upper()
    if asset == "futures":
        for root in sorted(FUTURES_MARGIN_USD, key=len, reverse=True):
            if upper.startswith(root):
                return FUTURES_MARGIN_USD[root]
    notional = float(price) * float(per_price_unit)
    return max(0.0, notional / LEVERAGE.get(asset, DEFAULT_LEVERAGE))


def cap_qty_by_margin(qty: float, available: float | None, mpu: float,
                      buffer: float = 0.85, whole: bool = True) -> float:
    """Largest qty <= requested whose margin fits inside available*buffer."""
    if qty <= 0 or available is None or mpu <= 0:
        return qty
    room = max(0.0, available) * max(0.05, min(1.0, buffer))
    allowed = room / mpu
    out = min(qty, allowed)
    return float(math.floor(out + 1e-9)) if whole else math.floor(out * 100 + 1e-9) / 100

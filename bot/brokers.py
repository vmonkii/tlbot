from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
import requests

from bot.models import TradovateCredentials
from bot.instruments import tradelocker_names
from bot.sizing import floor_to_step, size_for_risk
from bot.tradovate import TradovateApiError, TradovateClient


class BrokerApiError(RuntimeError):
    pass


log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# TradeLocker request gate (shared by every client in this process)
#
# TradeLocker's API sits behind Cloudflare. The gate spaces every request,
# caps the total request rate, and puts ALL callers on one shared cooldown
# when Cloudflare answers 1015 or HTTP 429. Without the shared cooldown one
# blocked thread kept retrying and extended the IP ban for every component.
# ---------------------------------------------------------------------------
_TL_GATE_LOCK = threading.Lock()
_TL_NEXT_SLOT_AT: dict[str, float] = {}
_TL_COOLDOWN_UNTIL = 0.0
_TL_STRIKES = 0
_TL_COOLDOWN_NOTE = ""
_TL_LAST_LIMIT_AT = 0.0
_TL_QUIET_RESET_SECONDS = 600.0   # keep growing backoff for 10 min after a 1015
_TL_GLOBAL_INTERVAL = 1.00         # at most ~1 TradeLocker request per second overall
_TL_QUOTE_INTERVAL = 1.00          # max 1 quote call per second (Cloudflare blocks faster polls)
_TL_BUCKET_INTERVAL = {
    "quotes": _TL_QUOTE_INTERVAL,
    "positions": 3.00,             # position reads are the strictest endpoint
    "accounts": 2.00,
    "orders": 1.00,
    "instruments": 2.00,
    "history": 1.50,
    "session": 1.00,
    "default": 1.00,
}
_TL_POSITIONS_CACHE_TTL = 4.0

# The broker's instrument list is reused for a short time so a scan of many
# markets does not fetch it once per market.
_TL_INSTRUMENT_LIST_TTL = 60.0
# A symbol the broker does not list is remembered this long. Without this a
# missing market (for example SOLUSD on a server that does not offer it) made
# every scan probe every spelling over the network and flooded the broker API.
_TL_SYMBOL_MISS_TTL = 900.0


def _reset_tradelocker_rate_limit_state() -> None:
    """Test helper: clear the shared TradeLocker gate and cooldown state."""
    global _TL_COOLDOWN_UNTIL, _TL_STRIKES, _TL_COOLDOWN_NOTE, _TL_LAST_LIMIT_AT
    with _TL_GATE_LOCK:
        _TL_NEXT_SLOT_AT.clear()
        _TL_COOLDOWN_UNTIL = 0.0
        _TL_STRIKES = 0
        _TL_COOLDOWN_NOTE = ""
        _TL_LAST_LIMIT_AT = 0.0

def _tl_bucket_for(fn_name: str) -> str:
    n = (fn_name or "").lower()
    if not n:
        return "default"
    if "session" in n:
        return "session"
    if any(k in n for k in ("order", "close_position", "close_positions", "modify_position", "update_stop", "cancel_order")):
        return "orders"
    if "position" in n:
        return "positions"
    if any(k in n for k in ("history", "candle")):
        return "history"
    if any(k in n for k in ("quote", "asking_price", "last_price", "latest_price", "price")):
        return "quotes"
    if "instrument" in n:
        return "instruments"
    if "account" in n:
        return "accounts"
    return "default"


def _tl_inspect_error(exc: Exception) -> tuple[int | None, str, Any]:
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else None
    parts = [str(exc) or ""]
    if resp is not None:
        try:
            body = resp.text or ""
        except Exception:  # noqa: BLE001
            body = ""
        if body:
            parts.append(body[:2000])
    return status, " ".join(parts).lower(), resp


def _tl_is_rate_limit_error(exc: Exception) -> bool:
    status, low, _resp = _tl_inspect_error(exc)
    if status == 429 or "status code 429" in low or "429 client error" in low or "429 too many" in low:
        return True
    if any(k in low for k in ("error code: 1015", "error code 1015", "error 1015", "cloudflare-1015")):
        return True
    if "1015" in low and any(k in low for k in ("cloudflare", "rate", "banned", "access", "block")):
        return True
    if any(k in low for k in ("rate limit", "rate-limit", "too many requests", "being rate limited")):
        return True
    if (status == 403 or "403 client error" in low) and any(k in low for k in ("cloudflare", "<html", "<!doctype html", "attention required")):
        return True
    return False


def _tl_disable_sdk_retry(tl: Any) -> None:
    """Stop the SDK's built-in 1s sleep and 4-try loop so our gate controls pacing."""
    try:
        tl._retry_request = lambda method, *args, **kwargs: method(*args, **kwargs)
    except Exception:  # noqa: BLE001
        pass


def _tl_rate_limit_kind(exc: Exception) -> str:
    status, low, _resp = _tl_inspect_error(exc)
    if status == 403 or "403 client error" in low or any(
        k in low for k in ("1015", "cloudflare", "attention required")
    ):
        return "Cloudflare 1015 block"
    return "HTTP 429"


def _tl_retry_after_seconds(exc: Exception) -> float | None:
    """Honor a numeric Retry-After header when TradeLocker/Cloudflare sends one."""
    _status, _low, resp = _tl_inspect_error(exc)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if not headers:
        return None
    raw = None
    try:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, 3600.0)


def _tl_cooldown_remaining(now: float | None = None) -> float:
    """Seconds left on the shared TradeLocker cooldown (0 when open)."""
    now = time.time() if now is None else float(now)
    with _TL_GATE_LOCK:
        return max(0.0, _TL_COOLDOWN_UNTIL - now)


def _tl_note_rate_limit(exc: Exception, fn_name: str = "") -> tuple[float, str]:
    """One 1015/429 pauses every TradeLocker caller with growing backoff."""
    global _TL_COOLDOWN_UNTIL, _TL_STRIKES, _TL_COOLDOWN_NOTE, _TL_LAST_LIMIT_AT
    retry_after = _tl_retry_after_seconds(exc)
    kind = _tl_rate_limit_kind(exc)
    now = time.time()
    with _TL_GATE_LOCK:
        if now < _TL_COOLDOWN_UNTIL:
            return _TL_COOLDOWN_UNTIL - now, _TL_COOLDOWN_NOTE or kind
        _TL_STRIKES += 1
        _TL_LAST_LIMIT_AT = now
        if retry_after:
            delay = min(max(retry_after, 1.0), 3600.0)
        else:
            base = 45.0 * (2 ** min(_TL_STRIKES - 1, 3))   # 45, 90, 180, 300
            delay = min(300.0, max(45.0, base * random.uniform(0.85, 1.15)))
        _TL_COOLDOWN_UNTIL = now + delay
        where = f" on {fn_name}" if fn_name else ""
        _TL_COOLDOWN_NOTE = (f"TradeLocker {kind}{where}; pausing all TradeLocker calls "
                             f"~{int(math.ceil(delay))}s.")
        log.warning("%s", _TL_COOLDOWN_NOTE)
        return delay, _TL_COOLDOWN_NOTE


def _tl_note_success() -> None:
    """Reset the strike count only after 10 quiet minutes, not on one lucky call.

    A different endpoint can work while the rate-limited endpoint still answers
    1015. Resetting on any success made the backoff restart at 45s each time.
    """
    global _TL_STRIKES, _TL_COOLDOWN_NOTE
    now = time.time()
    with _TL_GATE_LOCK:
        if now >= _TL_COOLDOWN_UNTIL and now - _TL_LAST_LIMIT_AT >= _TL_QUIET_RESET_SECONDS:
            _TL_STRIKES = 0
            _TL_COOLDOWN_NOTE = ""


def _tl_wait_for_slot(fn_name: str) -> None:
    """Space TradeLocker calls; fail fast during the shared cooldown."""
    bucket = _tl_bucket_for(fn_name)
    interval = _TL_BUCKET_INTERVAL.get(bucket, _TL_BUCKET_INTERVAL["default"])
    while True:
        with _TL_GATE_LOCK:
            remaining = _TL_COOLDOWN_UNTIL - time.time()
            if remaining > 0:
                raise BrokerApiError(
                    f"TradeLocker rate limit; cooling down ~{int(math.ceil(remaining))}s; retry later."
                )
            now = time.monotonic()
            wait = max(
                _TL_NEXT_SLOT_AT.get("_global", 0.0),
                _TL_NEXT_SLOT_AT.get(bucket, 0.0),
            ) - now
            if wait <= 0:
                _TL_NEXT_SLOT_AT["_global"] = now + _TL_GLOBAL_INTERVAL
                _TL_NEXT_SLOT_AT[bucket] = now + interval
                return
        time.sleep(min(max(wait, 0.05), 0.5))


class BrokerClient(Protocol):
    def list_accounts(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_last_price(self, symbol: str) -> float:
        raise NotImplementedError

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def modify_position_stop_loss(
        self,
        *,
        account_id: str | None,
        symbol: str,
        side: int,
        new_stop_price: float,
    ) -> dict[str, Any]:
        """Optional: push a new stop-loss price to the broker for an
        already-open position on ``symbol``. Brokers that do not support
        server-side SL modification should return ``{"modified": False,
        "reason": "unsupported"}`` and let the engine emulate the trail
        client-side."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def normalize_broker_name(broker: str) -> str:
    b = broker.strip().lower()
    if b in {"tradovate", "tv"}:
        return "tradovate"
    if b in {"tradelocker", "tl", "mt5", "metatrader", "metatrader5", "herofx", "hankotrade", "hankox"}:
        return "tradelocker"
    if b in {"ninjatrader", "ninja", "nt8", "ninjatrader_oif", "oif"}:
        return "ninjatrader"
    if b in {"crypto_paper", "crypto", "paper", "binance_paper", "binance"}:
        return "crypto_paper"
    if b in {"vest", "vestmarkets", "vest_markets", "vestcapital"}:
        return "vest"
    raise BrokerApiError(
        "Unsupported broker. Valid options: tradovate, tradelocker, ninjatrader, crypto_paper, vest."
    )


def create_broker_client(broker: str, credentials: dict[str, Any]) -> BrokerClient:
    normalized = normalize_broker_name(broker)
    if normalized == "tradovate":
        return TradovateBrokerClient(credentials)
    if normalized == "tradelocker":
        return TradeLockerBrokerClient(credentials)
    if normalized == "ninjatrader":
        return NinjaTraderOIFBrokerClient(credentials)
    if normalized == "crypto_paper":
        return CryptoPaperBrokerClient(credentials)
    if normalized == "vest":
        from bot.vest import VestBrokerClient  # lazy: vest.py imports this module
        return VestBrokerClient(credentials)
    raise BrokerApiError("No client available for broker.")


def _records_from_any(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        if "data" in payload and isinstance(payload["data"], list):
            return [row for row in payload["data"] if isinstance(row, dict)]
        return [payload]

    to_dict = getattr(payload, "to_dict", None)
    if callable(to_dict):
        try:
            maybe_records = payload.to_dict(orient="records")
            if isinstance(maybe_records, list):
                return [row for row in maybe_records if isinstance(row, dict)]
        except TypeError:
            maybe_dict = payload.to_dict()
            if isinstance(maybe_dict, dict):
                return [maybe_dict]
    return []


def _first_float(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = record.get(key)
        if value is None:
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        return parsed
    return None


# ---------------------------------------------------------------------------
# Conservative day-trading initial margin per contract (USD).
# These are typical prop-firm / Tradovate day-margin requirements used as a
# fallback when the broker does not report an exact margin number. We
# intentionally pick the higher end so we err on the side of NOT getting
# rejected for insufficient margin.
# ---------------------------------------------------------------------------
_TRADOVATE_DAY_MARGIN_TABLE: dict[str, float] = {
    # Equity index
    "MES": 50.0,   "ES":  500.0,
    "MNQ": 50.0,   "NQ":  500.0,
    "M2K": 50.0,   "RTY": 500.0,
    "MYM": 50.0,   "YM":  500.0,
    # Metals
    "MGC": 50.0,   "GC":  1000.0,
    "SIL": 200.0,  "SI":  2000.0,
    # Energy
    "MCL": 50.0,   "CL":  1000.0,
    "QM":  500.0,  "NG":  1000.0,  "QG": 200.0,
    # FX futures
    "M6E": 50.0,   "6E":  500.0,
    "M6B": 50.0,   "6B":  500.0,
    "M6A": 50.0,   "6A":  500.0,
    "M6J": 50.0,   "6J":  500.0,
    # Rates / bonds
    "ZB":  1200.0, "ZN":  500.0,  "ZF":  500.0, "ZT": 500.0,
    # Ags
    "ZC":  500.0,  "ZS":  1000.0, "ZW":  500.0,
    # Crypto futures
    "MBT": 500.0,  "BTC": 5000.0,
    "MET": 100.0,  "ETH": 1000.0,
}

_FALLBACK_DAY_MARGIN = 1000.0  # used when symbol root is unknown


def _futures_root(symbol: str) -> str:
    """Strip the month/year suffix from a futures symbol.

    Tradovate contract symbols are always <ROOT><MONTHCODE><YEAR_DIGIT(S)>,
    e.g. MNQM6, ESU25, MGCZ5, CLM6, M6EM6. The contract code is exactly:
        * 1 month letter (F G H J K M N Q U V X Z)
        * followed by 1 or 2 digits.
    Anything else is the root.
    """
    import re
    s = str(symbol or "").strip().upper()
    m = re.match(r"^([A-Z0-9]+?)([FGHJKMNQUVXZ]\d{1,2})$", s)
    if m:
        return m.group(1)
    return s


def normalize_tradelocker_symbol(symbol: str) -> str:
    """Map any bot/broker spelling to the symbol TradeLocker lists for it.

    Examples: MES / ESU25 -> SPX500, MNQ -> NAS100, NAS100 -> US100,
    btcusdt -> BTCUSD, EURUSD -> EURUSD.
    """
    from bot.instruments import TRADELOCKER_SYMBOL_ALIASES, find_instrument, symbol_for_broker

    s = str(symbol or "").strip().upper()
    if not s:
        return s
    def _final(name: str) -> str:
        # e.g. the internal Nasdaq alias NAS100 is listed as US100 on TradeLocker.
        return str(TRADELOCKER_SYMBOL_ALIASES.get(name, name)).upper()

    inst = find_instrument(s)
    if inst is not None:
        return _final(str(symbol_for_broker(inst, "tradelocker") or s).upper())
    root = _futures_root(s)
    inst_root = find_instrument(root)
    if inst_root is not None:
        return _final(str(symbol_for_broker(inst_root, "tradelocker") or root).upper())
    if s in TRADELOCKER_SYMBOL_ALIASES:
        return _final(TRADELOCKER_SYMBOL_ALIASES[s])
    if root in TRADELOCKER_SYMBOL_ALIASES:
        return _final(TRADELOCKER_SYMBOL_ALIASES[root])
    return s


def _initial_margin_for_symbol(symbol: str) -> float:
    root = _futures_root(symbol)
    return _TRADOVATE_DAY_MARGIN_TABLE.get(root, _FALLBACK_DAY_MARGIN)


_CME_VALUE_PER_POINT = {
    "MES": 5.0, "ES": 50.0, "MNQ": 2.0, "NQ": 20.0, "M2K": 5.0, "RTY": 50.0,
    "MYM": 0.5, "YM": 5.0, "MGC": 10.0, "GC": 100.0, "MCL": 100.0, "CL": 1000.0,
    "SI": 5000.0,
}


def _cme_spec(symbol: str) -> dict[str, float]:
    root = _futures_root(str(symbol).split(" ")[0])  # "MES 12-26" -> MES
    if root not in _CME_VALUE_PER_POINT:
        raise BrokerApiError(f"No contract value for {symbol}; refusing to size it.")
    return {"value_per_point": _CME_VALUE_PER_POINT[root], "step": 1.0, "min": 1.0, "max": 0.0}


class TradovateBrokerClient:
    def __init__(self, credentials: dict[str, Any]) -> None:
        required = ["name", "password", "app_id", "cid", "sec"]
        missing = [k for k in required if not str(credentials.get(k, "")).strip()]
        if missing:
            raise BrokerApiError(f"Missing Tradovate credential fields: {', '.join(missing)}")

        self._client = TradovateClient(
            TradovateCredentials(
                name=str(credentials["name"]),
                password=str(credentials["password"]),
                app_id=str(credentials["app_id"]),
                cid=str(credentials["cid"]),
                sec=str(credentials["sec"]),
                environment=str(credentials.get("environment", "live")),
                app_version=str(credentials.get("app_version", "1.0.0")),
                device_id=str(credentials.get("device_id", "")),
            )
        )
        self._contract_id_cache: dict[str, int] = {}
        # Cache available-margin snapshot briefly so we don't hammer the API.
        self._margin_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        # Working protective stop orders keyed by (account_id, symbol).
        self._stop_orders: dict[tuple[int, str], dict[str, Any]] = {}
        self._stop_lock = RLock()

    def list_accounts(self) -> list[dict[str, Any]]:
        try:
            return self._client.list_accounts()
        except TradovateApiError as exc:
            raise BrokerApiError(str(exc)) from exc

    # ------------------------------------------------------------------ margin
    def _cash_snapshot(self, account_id: int) -> dict[str, Any]:
        now = time.time()
        cached = self._margin_cache.get(int(account_id))
        if cached is not None and (now - cached[0]) <= 5.0:
            return cached[1]
        snapshot = self._client.get_cash_balance_snapshot(int(account_id))
        self._margin_cache[int(account_id)] = (now, snapshot)
        return snapshot

    @staticmethod
    def _pick_float(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
        for key in keys:
            raw = record.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                return value
        return None

    def get_account_balance(
        self,
        *,
        account_id: str | None = None,
        account_spec: str | None = None,  # noqa: ARG002
    ) -> float | None:
        """Return the available margin / buying power for the account.

        Falls back to cashBalance / totalCashValue if availableMargin is not
        provided. This is what we want to size positions against — not the
        total account balance — so the engine stops oversizing and getting
        "insufficient margin" rejections.
        """
        if account_id is None:
            return None
        try:
            acc_id = int(account_id)
        except (TypeError, ValueError):
            return None
        try:
            snapshot = self._cash_snapshot(acc_id)
        except TradovateApiError:
            return None
        # Preferred: real-time available margin / buying power.
        for keys in (
            ("availableMargin", "available_margin", "buyingPower", "availableFunds"),
            ("totalCashValue", "netLiq", "marginBalance"),
            ("cashBalance", "balance"),
        ):
            value = self._pick_float(snapshot, keys)
            if value is not None and value > 0:
                # Subtract any uncovered open P&L drawdown that's not yet
                # reflected in availableMargin (keeps us conservative).
                open_pnl = self._pick_float(snapshot, ("openPnl", "unrealizedPnl"))
                if open_pnl is not None and open_pnl < 0:
                    value = max(0.0, value + open_pnl)
                return value
        return None

    def get_last_price(self, symbol: str) -> float:
        try:
            return self._client.get_last_price(symbol)
        except TradovateApiError as exc:
            raise BrokerApiError(str(exc)) from exc

    def _resolve_contract_id(self, symbol: str) -> int:
        normalized = str(symbol).strip().upper()
        cached = self._contract_id_cache.get(normalized)
        if cached is not None:
            return cached
        try:
            contract_id = self._client.find_contract_id(normalized)
        except TradovateApiError as exc:
            raise BrokerApiError(str(exc)) from exc
        self._contract_id_cache[normalized] = contract_id
        return contract_id

    @staticmethod
    def _as_float(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _position_net_qty(cls, row: dict[str, Any]) -> float:
        for key in ("netPos", "qty", "positionQty", "quantity"):
            parsed = cls._as_float(row.get(key))
            if parsed is not None:
                return parsed
        return 0.0

    @classmethod
    def _position_avg_price(cls, row: dict[str, Any]) -> float:
        for key in ("netPrice", "avgPrice", "averagePrice", "price"):
            parsed = cls._as_float(row.get(key))
            if parsed is not None:
                return parsed
        return 0.0

    @staticmethod
    def _extract_contract_id(row: dict[str, Any]) -> int | None:
        candidates = [
            row.get("contractId"),
            row.get("contract_id"),
        ]
        contract_info = row.get("contract")
        if isinstance(contract_info, dict):
            candidates.append(contract_info.get("id"))
        for raw_value in candidates:
            if raw_value is None:
                continue
            try:
                return int(raw_value)
            except (TypeError, ValueError):
                continue
        return None

    def get_open_position(
        self,
        *,
        account_id: str | None,
        symbol: str,
    ) -> dict[str, Any] | None:
        if account_id is None:
            raise BrokerApiError("Tradovate account_id is required.")
        try:
            selected_account_id = int(account_id)
        except (TypeError, ValueError) as exc:
            raise BrokerApiError(f"Invalid Tradovate account_id: {account_id}") from exc

        contract_id = self._resolve_contract_id(symbol)
        try:
            positions = self._client.list_positions()
        except TradovateApiError as exc:
            raise BrokerApiError(str(exc)) from exc

        for row in positions:
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("accountId")) != selected_account_id:
                    continue
            except (TypeError, ValueError):
                continue
            row_contract_id = self._extract_contract_id(row)
            if row_contract_id != contract_id:
                continue
            net_qty = self._position_net_qty(row)
            if abs(net_qty) <= 1e-9:
                continue
            return {
                "contract_id": contract_id,
                "qty": abs(net_qty),
                "side": "buy" if net_qty > 0 else "sell",
                "entry_price": self._position_avg_price(row),
            }
        return None

    @staticmethod
    def _snap_stop(symbol: str, price: float) -> float:
        """Snap a stop price to the contract tick so Tradovate accepts it."""
        tick = 0.0
        try:
            from bot.engine import _symbol_meta
            tick, _value = _symbol_meta(symbol)
        except Exception:  # noqa: BLE001
            tick = 0.0
        tick = float(tick or 0.0)
        if tick <= 0:
            return round(float(price), 4)
        return round(round(float(price) / tick) * tick, 8)

    def _cancel_tracked_stop(self, account_id: int, symbol: str) -> None:
        key = (int(account_id), str(symbol).upper())
        with self._stop_lock:
            tracked = self._stop_orders.pop(key, None)
        if not tracked:
            return
        try:
            self._client.cancel_order(int(tracked["order_id"]))
        except Exception:  # noqa: BLE001 - an already-filled/cancelled stop is fine
            pass

    def _place_protective_stop(self, *, account_id: int, account_spec: str, symbol: str,
                               entry_action: str, quantity: int, stop_price: float) -> dict[str, Any]:
        key = (int(account_id), str(symbol).upper())
        self._cancel_tracked_stop(account_id, symbol)
        stop_action = "Sell" if entry_action == "Buy" else "Buy"
        snapped = self._snap_stop(symbol, stop_price)
        data = self._client.place_stop_order(
            account_spec=account_spec, account_id=int(account_id), symbol=symbol,
            action=stop_action, quantity=int(quantity), stop_price=snapped,
        )
        order_id = data.get("orderId") if isinstance(data, dict) else None
        if order_id is None:
            raise BrokerApiError(f"Tradovate stop order did not return an order id: {data}")
        tracked = {"order_id": int(order_id), "stop_price": snapped, "qty": int(quantity),
                   "action": stop_action, "account_spec": account_spec, "symbol": symbol}
        with self._stop_lock:
            self._stop_orders[key] = tracked
        return tracked

    def close_symbol_position(
        self,
        *,
        account_id: str | None,
        symbol: str,
    ) -> dict[str, Any]:
        # Tradovate liquidates the whole position. No `quantity` parameter on
        # purpose: copy partial exits must not pretend to close part of it.
        position = self.get_open_position(account_id=account_id, symbol=symbol)
        if account_id is None:
            raise BrokerApiError("Tradovate account_id is required.")
        try:
            acc_id = int(account_id)
        except (TypeError, ValueError) as exc:
            raise BrokerApiError("Tradovate account_id must be numeric.") from exc
        if not position:
            try:
                self._cancel_tracked_stop(acc_id, symbol)
            except (TypeError, ValueError):
                pass
            return {"closed": False, "already_flat": True}
        key = (acc_id, str(symbol).upper())
        with self._stop_lock:
            tracked = dict(self._stop_orders.get(key) or {})
        # Cancel the protective stop first so it can never fire after the
        # position is gone and open a new reverse trade.
        try:
            self._cancel_tracked_stop(acc_id, symbol)
        except (TypeError, ValueError):
            pass
        try:
            return self._client.liquidate_position(
                account_id=acc_id,
                contract_id=int(position["contract_id"]),
            )
        except Exception as exc:  # noqa: BLE001 - any liquidation failure must re-arm the stop
            # Liquidation failed after the stop was cancelled. Re-arm the stop
            # so the still-open position is never left unprotected.
            if tracked:
                try:
                    stop_action = str(tracked.get("action") or "")
                    entry_action = "Buy" if stop_action.lower() == "sell" else "Sell"
                    self._place_protective_stop(
                        account_id=acc_id,
                        account_spec=str(tracked.get("account_spec") or getattr(self._client, "account_spec", "") or ""),
                        symbol=symbol,
                        entry_action=entry_action,
                        quantity=int(tracked.get("qty") or position.get("qty") or 1),
                        stop_price=float(tracked.get("stop_price") or 0.0),
                    )
                except Exception:  # noqa: BLE001 - original liquidation error is the headline
                    pass
            raise BrokerApiError(str(exc)) from exc

    def modify_position_stop_loss(
        self,
        *,
        account_id: str | None,
        symbol: str,
        side: int,
        new_stop_price: float,
    ) -> dict[str, Any]:
        """Move the protective stop order already working for this position."""
        if account_id is None:
            return {"modified": False, "reason": "no_account"}
        if not new_stop_price or new_stop_price <= 0:
            return {"modified": False, "reason": "invalid_price"}
        try:
            acc_id = int(account_id)
        except (TypeError, ValueError):
            return {"modified": False, "reason": "invalid_account"}
        key = (acc_id, str(symbol).upper())
        with self._stop_lock:
            tracked = dict(self._stop_orders.get(key) or {})
        if not tracked:
            return {"modified": False, "reason": "no_stop_order"}
        snapped = self._snap_stop(symbol, float(new_stop_price))
        old = float(tracked.get("stop_price") or 0.0)
        if side > 0 and snapped <= old:
            return {"modified": False, "reason": "not_tighter", "skipped_worse": True}
        if side < 0 and snapped >= old:
            return {"modified": False, "reason": "not_tighter", "skipped_worse": True}
        try:
            price = float(self.get_last_price(symbol))
        except Exception:  # noqa: BLE001
            price = 0.0
        if price > 0:
            if side > 0 and snapped >= price:
                return {"modified": False, "reason": "stop_above_market_long"}
            if side < 0 and snapped <= price:
                return {"modified": False, "reason": "stop_below_market_short"}
        qty = int(tracked.get("qty") or 0)
        try:
            data = self._client.modify_stop_order(
                order_id=int(tracked["order_id"]), account_spec=str(tracked.get("account_spec") or ""),
                account_id=acc_id, symbol=symbol, action=str(tracked.get("action") or ("Sell" if side > 0 else "Buy")),
                quantity=qty, stop_price=snapped,
            )
        except (TypeError, ValueError, TradovateApiError) as exc:
            raise BrokerApiError(str(exc)) from exc
        new_id = data.get("orderId") if isinstance(data, dict) else None
        if new_id is not None and int(new_id) != int(tracked["order_id"]):
            # A replace endpoint may create a new order id. Cancel the old one.
            try:
                self._client.cancel_order(int(tracked["order_id"]))
            except Exception:  # noqa: BLE001
                pass
            tracked["order_id"] = int(new_id)
        tracked["stop_price"] = snapped
        with self._stop_lock:
            self._stop_orders[key] = tracked
        return {"modified": True, "order_id": tracked["order_id"], "stop_price": snapped,
                "new_stop_price": snapped}

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        # Tradovate brackets: a stop-market order is placed right after the
        # entry fill. Take-profit stays engine-managed for now.
        del take_profit_price
        if account_id is None:
            raise BrokerApiError("Tradovate account_id is required.")
        action = "Buy" if side.lower() == "buy" else "Sell"
        qty = int(quantity + 1e-9)  # round DOWN: never exceed the sized risk
        if qty < 1:
            raise BrokerApiError(f"Size {quantity} is below 1 contract of {symbol}.")

        # ------------------------------------------------------------- safety
        # Hard cap qty by what available margin can actually carry. This is
        # what stops "Insufficient margin" / "Order rejected" loops.
        try:
            acc_id = int(account_id)
        except (TypeError, ValueError):
            acc_id = None
        if acc_id is not None:
            try:
                available_margin = self.get_account_balance(account_id=account_id)
            except Exception:  # noqa: BLE001
                available_margin = None
            if available_margin is not None and available_margin > 0:
                margin_per_contract = _initial_margin_for_symbol(symbol)
                # 80% safety buffer so commissions / slippage / overnight
                # margin bumps don't tip us over the line.
                affordable = int((available_margin * 0.80) / max(margin_per_contract, 1.0))
                if affordable < 1:
                    raise BrokerApiError(
                        f"Insufficient margin: availableMargin=${available_margin:.2f} "
                        f"< required ${margin_per_contract:.0f}/contract for {symbol}."
                    )
                if qty > affordable:
                    qty = affordable

        spec_name = account_spec or self._client.account_spec
        try:
            result = self._client.place_market_order(
                account_spec=spec_name,
                account_id=int(account_id),
                symbol=symbol,
                action=action,
                quantity=qty,
            )
        except (ValueError, TradovateApiError) as exc:
            raise BrokerApiError(str(exc)) from exc
        if stop_loss_price is not None and float(stop_loss_price) > 0 and acc_id is not None:
            try:
                self._place_protective_stop(
                    account_id=acc_id, account_spec=spec_name, symbol=symbol,
                    entry_action=action, quantity=qty, stop_price=float(stop_loss_price),
                )
            except Exception as exc:  # noqa: BLE001
                # Never leave an entry without its stop: flatten immediately.
                try:
                    self._client.liquidate_position(account_id=acc_id, contract_id=self._resolve_contract_id(symbol))
                    tail = "position was flattened"
                except Exception:  # noqa: BLE001
                    tail = "COULD NOT FLATTEN - check this account now"
                raise BrokerApiError(f"Tradovate stop order failed ({exc}); {tail}.") from exc
        if isinstance(result, dict):
            result = dict(result)
            result.setdefault("quantity", qty)
        else:
            result = {"ok": True, "quantity": qty, "raw": result}
        return result

    def contract_spec(self, symbol: str, price: float = 0.0) -> dict[str, float]:
        return _cme_spec(symbol)

    def quantity_for_risk(
        self,
        symbol: str,
        entry_price: float,
        stop_price: float,
        risk_amount: float,
        fallback_quantity: float,  # noqa: ARG002
        *,
        account_id: str | int | None = None,
    ) -> float:
        """Whole contracts that fit the risk budget, capped by free margin."""
        qty = size_for_risk(risk_amount, entry_price, stop_price, _cme_spec(symbol))
        margin = None
        if account_id is not None:
            margin = self.get_account_balance(account_id=str(account_id))
        if margin is not None and margin > 0:
            qty = min(qty, float(int(margin * 0.80 / _initial_margin_for_symbol(symbol))))
        return float(qty)

    def close(self) -> None:
        with self._stop_lock:
            keys = list(self._stop_orders.keys())
        for acc_id, symbol in keys:
            self._cancel_tracked_stop(acc_id, symbol)
        self._client.close()


class TradeLockerBrokerClient:
    handles_margin = True  # margin is checked here with the broker's lot size

    def __init__(self, credentials: dict[str, Any]) -> None:
        try:
            from tradelocker import TLAPI  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise BrokerApiError(
                "tradelocker package is not installed. Run `pip install tradelocker`."
            ) from exc

        email = str(credentials.get("email", "")).strip()
        password = str(credentials.get("password", "")).strip()
        server = str(credentials.get("server", "")).strip()
        selected_environment = str(
            credentials.get("selected_environment")
            or credentials.get("environment", "demo")
        ).strip().lower()
        environment = selected_environment
        if environment in {"both", "all", "any"}:
            environment = "demo"
        if not email or not password or not server:
            raise BrokerApiError("TradeLocker credentials require: email, password, server.")
        base_url = (
            "https://live.tradelocker.com"
            if environment == "live"
            else "https://demo.tradelocker.com"
        )

        self._report_environment = "live" if environment == "live" else "demo"
        tl_kwargs: dict[str, Any] = {}
        try:
            selected_acc_num = int(str(credentials.get("selected_acc_num") or "").strip())
            if selected_acc_num > 0:
                tl_kwargs["acc_num"] = selected_acc_num
        except (TypeError, ValueError):
            pass
        # Never let the SDK log requests at debug level: its request log
        # includes the login email, password and bearer token. Silence the
        # library logger before login too, so it cannot dump error pages.
        logging.getLogger("tradelocker.tradelocker_api").setLevel(logging.CRITICAL)
        logging.getLogger("tradelocker_api").setLevel(logging.CRITICAL)
        try:
            self._tl = TLAPI(
                environment=base_url,
                username=email,
                password=password,
                server=server,
                log_level="error",
                **tl_kwargs,
            )
        except ValueError:
            if not tl_kwargs:
                raise
            # A saved account number that no longer exists must not block login.
            self._tl = TLAPI(
                environment=base_url,
                username=email,
                password=password,
                server=server,
                log_level="error",
            )
        _tl_disable_sdk_retry(self._tl)
        # Never dump Cloudflare HTML pages into the log. The bot logs one clean
        # warning from the shared cooldown instead.
        try:
            tl_log = getattr(self._tl, "log", None)
            if tl_log is not None:
                tl_log.setLevel(logging.CRITICAL)
        except Exception:  # noqa: BLE001 - logging must never block login
            pass
        logging.getLogger("tradelocker.tradelocker_api").setLevel(logging.CRITICAL)
        self._account_acc_num: dict[str, int] = {}
        self._symbol_cache: dict[str, int] = {}
        self._symbol_specs_cache: dict[str, dict[str, Any]] = {}
        self._symbol_fail_until: dict[str, float] = {}
        self._instrument_list_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._positions_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._selected_acc_num = credentials.get("selected_acc_num")
        self._instrument_map_raw = credentials.get("instrument_map_json")

    def _resolve_symbol_cache_overrides(self) -> None:
        if not self._instrument_map_raw:
            return
        if isinstance(self._instrument_map_raw, str):
            try:
                parsed = json.loads(self._instrument_map_raw)
            except ValueError:
                return
        elif isinstance(self._instrument_map_raw, dict):
            parsed = self._instrument_map_raw
        else:
            return

        if not isinstance(parsed, dict):
            return
        for key, value in parsed.items():
            try:
                self._symbol_cache[str(key).upper()] = int(value)
            except (TypeError, ValueError):
                continue

    @staticmethod
    def _is_transient_tl_error(exc: Exception) -> bool:
        if isinstance(exc, requests.exceptions.Timeout):
            return True
        if isinstance(exc, requests.exceptions.ConnectionError):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            response = getattr(exc, "response", None)
            if response is not None and response.status_code in {429, 500, 502, 503, 504}:
                return True
        message = str(exc).lower()
        transient_markers = (
            "timeout",
            "timed out",
            "read timed out",
            "connection aborted",
            "connection reset",
            "connection refused",
            "temporarily unavailable",
            "gateway timeout",
            "internal server error",
            "500 server error",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway",
            "status code 500",
            "status code 502",
            "status code 503",
            "status code 504",
            "internalserver.externalhttprequest.failed.504",
        )
        return any(marker in message for marker in transient_markers)

    def _call_with_retry(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        max_attempts = int(getattr(self, "_call_max_attempts", 3) or 3)
        delay_seconds = float(getattr(self, "_call_retry_delay", 1.0) or 1.0)
        last_error: Exception | None = None
        fn_name = getattr(fn, "__name__", "")
        for attempt in range(1, max_attempts + 1):
            _tl_wait_for_slot(fn_name)
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if _tl_is_rate_limit_error(exc):
                    retry_after = _tl_retry_after_seconds(exc)
                    delay, _note = _tl_note_rate_limit(exc, fn_name)
                    wait_note = (f"; broker asks to wait ~{int(math.ceil(retry_after))}s"
                                 if retry_after else f"; pausing ~{int(math.ceil(delay))}s")
                    err = BrokerApiError(
                        f"TradeLocker {_tl_rate_limit_kind(exc)}; broker-side rate limit"
                        f"{wait_note}; retrying on the next scan."
                    )
                    err.retry_after = retry_after or delay   # type: ignore[attr-defined]
                    raise err from exc
                if attempt >= max_attempts or not self._is_transient_tl_error(exc):
                    raise
                time.sleep(delay_seconds)
                delay_seconds = min(delay_seconds * 2.0, 4.0)
            else:
                _tl_note_success()
                return result
        if last_error:
            raise last_error
        raise BrokerApiError("TradeLocker call failed after retries.")

    def _call_first(self, names: list[str], *args: Any, **kwargs: Any) -> Any:
        for name in names:
            fn = getattr(self._tl, name, None)
            if callable(fn):
                return self._call_with_retry(fn, *args, **kwargs)
        raise BrokerApiError(f"TradeLocker client is missing expected methods: {', '.join(names)}")

    def list_accounts(self) -> list[dict[str, Any]]:
        accounts_payload = self._call_first(["get_all_accounts", "get_accounts"])
        records = _records_from_any(accounts_payload)
        if not records:
            return []

        formatted: list[dict[str, Any]] = []
        for idx, row in enumerate(records, start=1):
            account_id = str(
                row.get("accountId")
                or row.get("id")
                or row.get("account_id")
                or row.get("accNum")
                or idx
            )
            account_name = str(
                row.get("name")
                or row.get("accountName")
                or row.get("account_name")
                or f"TL-{account_id}"
            )
            acc_num_raw = row.get("accNum") or row.get("acc_num") or idx
            account_balance = _first_float(
                row,
                (
                    "accountBalance",
                    "balance",
                    "cashBalance",
                    "equity",
                    "netLiq",
                ),
            )
            try:
                self._account_acc_num[account_id] = int(acc_num_raw)
            except (TypeError, ValueError):
                pass
            formatted.append(
                {
                    "id": account_id,
                    "name": account_name,
                    "active": True,
                    "accNum": self._account_acc_num.get(account_id),
                    "accountBalance": account_balance,
                }
            )
        return formatted

    def get_account_balance(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
    ) -> float | None:
        accounts = self.list_accounts()
        selected_id = str(account_id or "").strip().lower()
        selected_spec = str(account_spec or "").strip().lower()

        for account in accounts:
            account_id_value = str(account.get("id", "")).strip().lower()
            account_name_value = str(account.get("name", "")).strip().lower()
            if selected_id and account_id_value == selected_id:
                return _first_float(account, ("accountBalance", "balance", "equity"))
            if selected_spec and account_name_value == selected_spec:
                return _first_float(account, ("accountBalance", "balance", "equity"))

        if accounts:
            return _first_float(accounts[0], ("accountBalance", "balance", "equity"))
        return None

    def read_account_report(
        self, *, account_id: str | None, include_fills: bool = False,
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]] | None, dict[str, str]]:
        """Read only the explicitly selected account on this SDK's environment."""
        selected = str(account_id or "").strip()
        accounts = _records_from_any(self._call_first(["get_all_accounts", "get_accounts"]))
        account = next((row for row in accounts
                        if str(row.get("accountId") or row.get("id") or row.get("account_id")) == selected), {})
        acc_num = str(account.get("accNum") or account.get("acc_num") or "")
        if not selected.isdecimal() or not acc_num.isdecimal():
            raise BrokerApiError("Selected TradeLocker account not found in this environment.")
        self._account_acc_num[selected] = int(acc_num)
        routed, _ = self._select_account_context(selected)
        if (not routed or getattr(self._tl, "account_id", None) != int(selected)
                or getattr(self._tl, "acc_num", None) != int(acc_num)):
            raise BrokerApiError("Could not verify TradeLocker account routing.")
        state = self._call_first(["get_account_state"])
        if not isinstance(state, dict) or not state:
            raise BrokerApiError("TradeLocker returned no account state.")

        fills, names = None, {}
        if include_fills:
            try:
                payload = self._call_first(["get_all_executions"])
                if isinstance(payload, list) or callable(getattr(payload, "to_dict", None)):
                    fills = _records_from_any(payload)
            except Exception:  # account state is still independently usable
                pass
            if fills:
                try:
                    instruments = _records_from_any(self._call_first(["get_all_instruments"]))
                    names = {str(row["tradableInstrumentId"]): str(row["name"])
                             for row in instruments if row.get("tradableInstrumentId") is not None and row.get("name")}
                except Exception:
                    pass
        return f"{self._report_environment} #{selected}", state, fills, names

    # ------------------------------------------------------------------ margin
    # ---------------------------------------------------------------
    # TradeLocker margin-aware sizing.
    #
    # TradeLocker (and most MT5-style prop firms it fronts) rejects an
    # order when its required margin exceeds the account's free margin.
    # We therefore (a) read the account's free-margin / leverage state
    # and (b) cap quantity to what is actually affordable BEFORE we hit
    # the order endpoint. The cap is applied both inside the public
    # `quantity_for_risk` sizing function *and* as a final guard inside
    # `place_market_order`, so even a manually-supplied quantity gets
    # margin-checked.
    # ---------------------------------------------------------------
    _FREE_MARGIN_KEYS = (
        "freeMargin",
        "free_margin",
        "availableMargin",
        "available_margin",
        "availableFunds",
        "marginAvailable",
        "buyingPower",
        "cashAvailable",
    )
    _LEVERAGE_KEYS = (
        "leverage",
        "accountLeverage",
        "maxLeverage",
        "marginLeverage",
    )
    _MARGIN_RATE_KEYS = (
        "marginRate",
        "initialMarginRate",
        "marginRequirement",
        "marginInitialRate",
        "initialMarginPercent",
    )
    # Conservative leverage fallback when broker reports nothing. Most
    # TradeLocker prop offerings run 1:30..1:100 on FX, 1:10..1:20 on
    # indices, 1:5..1:10 on metals, 1:2..1:5 on crypto. We assume 1:20
    # which is the lower end of FX and the higher end of indices --
    # safer to under-leverage and let the user override than to oversize.
    _DEFAULT_LEVERAGE_FALLBACK = 20.0
    # 60% safety buffer to absorb spread, swap, slippage, opening
    # commissions, overnight rate, and small price drift between sizing
    # and execution. Prop firms reject anything that even *briefly* exceeds
    # 100% margin usage during the open ticket window, so we stay well
    # under the wire. 0.60 = use at most 60% of free margin per trade.
    _MARGIN_SAFETY_BUFFER = 0.60
    # Absolute single-trade margin ceiling -- never tie up more than this
    # fraction of free margin in one position, regardless of risk %.
    _SINGLE_TRADE_MARGIN_CEILING = 0.50

    def _account_record(
        self, *, account_id: str | None, account_spec: str | None
    ) -> dict[str, Any]:
        try:
            accounts = self.list_accounts()
        except Exception:  # noqa: BLE001
            return {}
        selected_id = str(account_id or "").strip().lower()
        selected_spec = str(account_spec or "").strip().lower()
        for account in accounts:
            account_id_value = str(account.get("id", "")).strip().lower()
            account_name_value = str(account.get("name", "")).strip().lower()
            if selected_id and account_id_value == selected_id:
                return account
            if selected_spec and account_name_value == selected_spec:
                return account
        return accounts[0] if accounts else {}

    def _account_state(
        self, *, account_id: str | None, account_spec: str | None = None
    ) -> dict[str, Any]:
        """Try to fetch live account state (balance, free margin, leverage).

        TradeLocker exposes account state under different method names on
        different SDK versions, so we probe several candidates.
        """
        if account_id is not None:
            try:
                self._select_account_context(str(account_id))
            except Exception:  # noqa: BLE001
                pass
        for method_name in (
            "get_account_state",
            "get_account_status",
            "get_account_balance",
            "get_account_info",
            "get_account",
            "get_account_details",
        ):
            fn = getattr(self._tl, method_name, None)
            if not callable(fn):
                continue
            try:
                payload = self._call_with_retry(fn)
            except Exception:  # noqa: BLE001
                continue
            records = _records_from_any(payload)
            if records:
                return records[0]
            if isinstance(payload, dict):
                return payload
        return self._account_record(account_id=account_id, account_spec=account_spec)

    def _free_margin(
        self, *, account_id: str | None, account_spec: str | None = None
    ) -> float | None:
        state = self._account_state(account_id=account_id, account_spec=account_spec)
        free = _first_float(state, self._FREE_MARGIN_KEYS)
        if free is not None and free > 0:
            return free
        # Fall back: equity - usedMargin
        equity = _first_float(
            state, ("equity", "netLiq", "accountValue", "balance", "accountBalance")
        )
        used = _first_float(
            state, ("usedMargin", "marginUsed", "initialMargin", "marginOccupied")
        )
        if equity is not None and used is not None:
            return max(0.0, equity - used)
        if equity is not None and equity > 0:
            # Last resort: assume nothing is used yet.
            return equity
        return None

    def _account_leverage(
        self, *, account_id: str | None, account_spec: str | None = None
    ) -> float:
        state = self._account_state(account_id=account_id, account_spec=account_spec)
        leverage = _first_float(state, self._LEVERAGE_KEYS)
        if leverage is not None and leverage > 0:
            return leverage
        return self._DEFAULT_LEVERAGE_FALLBACK

    @staticmethod
    def _spec_float(spec: dict[str, Any], keys: tuple[str, ...]) -> float | None:
        return _first_float(spec, keys)

    @staticmethod
    def _margin_leverage(spec: dict[str, Any], fallback: float) -> float:
        """Instrument leverage from the broker first, then the account leverage."""
        reported = _first_float(spec, ("leverage", "maxLeverage", "marginLeverage"))
        if reported is not None and reported > 0:
            return reported
        return max(float(fallback or 0.0), 1.0)

    def _quote_to_usd(self, currency: str) -> float | None:
        """USD value of 1 unit of `currency` from the broker's FX quotes (cached 10 min)."""
        currency = str(currency or "").strip().upper()
        if not currency:
            return None
        if currency in {"USD", "USDT"}:
            return 1.0
        cache = self.__dict__.setdefault("_fx_usd_cache", {})
        hit = cache.get(currency)
        if hit and time.time() - hit[1] < 600.0:
            return hit[0]
        rate: float | None = None
        # Try the pair that usually exists first: EURUSD/GBPUSD/AUDUSD/NZDUSD
        # direct; USDJPY/USDCAD/USDCHF inverted. Avoids probing missing symbols.
        if currency in {"EUR", "GBP", "AUD", "NZD"}:
            pairs = ((currency + "USD", False), ("USD" + currency, True))
        else:
            pairs = (("USD" + currency, True), (currency + "USD", False))
        for pair, invert in pairs:
            try:
                px = float(self.get_last_price(pair))
            except Exception:  # noqa: BLE001 - conversion is best effort
                continue
            if math.isfinite(px) and px > 0:
                rate = (1.0 / px) if invert else px
                break
        if rate is not None:
            cache[currency] = (rate, time.time())
        return rate

    def _usd_notional_per_lot(self, spec: dict[str, Any], price: float, contract_size: float) -> float:
        """USD value of 1 lot at `price`; the lot size is in the base currency."""
        price = max(float(price), 0.0)
        lot = max(float(contract_size), 0.0)
        if price <= 0 or lot <= 0:
            return 0.0
        base = str(spec.get("baseCurrency") or "").strip().upper()
        quote = str(
            spec.get("quotingCurrency") or spec.get("quoteCurrency")
            or spec.get("profitCurrency") or ""
        ).strip().upper()
        if quote in {"USD", "USDT"}:
            return price * lot
        if base == "USD":
            return lot          # 1 lot of USDJPY is 100,000 USD, not 100,000 JPY
        if not quote:
            return price * lot
        rate = self._quote_to_usd(quote)
        if rate is not None and rate > 0:
            return price * lot * rate
        return price * lot      # no FX rate yet: keep the old estimate

    def _required_margin_per_unit(
        self,
        *,
        symbol: str,
        price: float,
        leverage: float,
    ) -> float:
        """USD margin needed to open 1 lot/contract/unit at `price`.

        Resolution order (most accurate first):
          (a) Broker-reported `marginPerLot` / `initialMargin` /
              `requiredMargin` -- exact dollars-per-1-lot. Used when
              available so we exactly match the broker's own math.
          (b) Broker-reported `marginRate` / `initialMarginRate` --
              margin = price * contractSize * marginRate.
          (c) Classical leverage formula -- margin = (price * contractSize) / leverage.
        Always returns >= $0.01 so callers never divide-by-zero.
        """
        spec = self._resolve_symbol_spec(symbol)

        # --- (a) Direct dollar margin per 1 lot, if the broker tells us ---
        direct_margin = self._spec_float(
            spec,
            (
                "marginPerLot",
                "margin_per_lot",
                "initialMargin",
                "initialMarginPerLot",
                "requiredMargin",
                "marginRequired",
                "marginPerContract",
                "marginAmount",
            ),
        )
        if direct_margin is not None and direct_margin > 0:
            return max(float(direct_margin), 0.01)

        contract_size = self._spec_float(
            spec,
            (
                "contractSize",
                "tradeContractSize",
                "lotSize",
                "qtyMultiplier",
                "pointValue",
            ),
        )
        if contract_size is None or contract_size <= 0:
            contract_size = 1.0

        notional_per_unit = self._usd_notional_per_lot(spec, float(price), contract_size)
        if notional_per_unit <= 0:
            return 0.01

        # --- (b) Margin RATE (percent or fraction) ---
        margin_rate = self._spec_float(spec, self._MARGIN_RATE_KEYS)
        if margin_rate is not None and margin_rate > 0:
            # Some feeds give a percent (e.g. 3.33), some give a fraction
            # (e.g. 0.0333). Normalize anything > 1 as a percent.
            if margin_rate > 1:
                margin_rate = margin_rate / 100.0
            return max(notional_per_unit * margin_rate, 0.01)

        # --- (c) Leverage: broker instrument leverage first, then account fallback ---
        effective_leverage = self._margin_leverage(spec, leverage)
        return max(notional_per_unit / effective_leverage, 0.01)

    def _normalize_price(self, symbol: str, price: float | None) -> float | None:
        """Round price to the broker's tick size so SL/TP are accepted."""
        if price is None or not math.isfinite(price) or price <= 0:
            return None
        spec = self._resolve_symbol_spec(symbol)
        tick_size = self._spec_float(
            spec,
            ("tickSize", "minPriceIncrement", "priceStep", "pipSize", "point"),
        )
        if tick_size is None or tick_size <= 0:
            # Reasonable defaults per asset family.
            tick_size = 0.00001 if price < 10 else (0.001 if price < 1000 else 0.01)
        snapped = round(price / tick_size) * tick_size
        # Clean up float dust.
        precision = max(0, -int(math.floor(math.log10(tick_size))) + 2) if tick_size < 1 else 2
        return float(round(snapped, precision))

    def _normalize_qty(
        self, *, symbol: str, qty: float
    ) -> float:
        """Round qty DOWN to a broker-legal step and respect minQty.

        Returns 0.0 only when qty is below the broker minimum (signals
        "can't afford even minimum lot"). Otherwise always returns a
        positive multiple of step_qty >= min_qty.
        """
        spec = self._resolve_symbol_spec(symbol)
        min_qty = self._spec_float(
            spec,
            (
                "minQty",
                "minQuantity",
                "minVolume",
                "qtyMin",
                "orderMinQuantity",
                "volumeMin",
                "minLot",
            ),
        )
        step_qty = self._spec_float(
            spec,
            (
                "qtyStep",
                "quantityStep",
                "lotStep",
                "volumeStep",
                "stepVolume",
            ),
        )
        if min_qty is None or min_qty <= 0:
            min_qty = 0.01
        if step_qty is None or step_qty <= 0:
            step_qty = min_qty

        if qty <= 0:
            return 0.0
        # Round DOWN to step.
        steps = math.floor(qty / step_qty + 1e-9)
        normalized = steps * step_qty
        # Decimal-precision cleanup so 0.1 + 0.1 + 0.1 != 0.30000000000004
        # which TradeLocker rejects as off-step.
        precision = max(0, -int(math.floor(math.log10(step_qty))) + 2) if step_qty < 1 else 2
        normalized = round(normalized, precision)
        if normalized + 1e-9 < min_qty:
            return 0.0  # smaller than broker-allowed minimum
        return float(normalized)

    def _affordable_qty(
        self,
        *,
        symbol: str,
        price: float,
        account_id: str | None,
        account_spec: str | None = None,
    ) -> tuple[float, dict[str, Any]]:
        """Return (max_qty_affordable_with_free_margin, debug_info).

        Used both for sizing and as a hard cap before placing orders.
        Applies BOTH the % safety buffer and the absolute single-trade
        ceiling, whichever is more conservative.
        """
        free_margin = self._free_margin(
            account_id=account_id, account_spec=account_spec
        )
        if free_margin is None or free_margin <= 0:
            # Can't size against margin -- be defensive and return min lot.
            return 0.01, {
                "free_margin": free_margin,
                "leverage": None,
                "margin_per_unit": None,
            }
        leverage = self._account_leverage(
            account_id=account_id, account_spec=account_spec
        )
        margin_per_unit = self._required_margin_per_unit(
            symbol=symbol, price=price, leverage=leverage
        )
        effective_leverage = self._margin_leverage(self._resolve_symbol_spec(symbol), leverage)
        if margin_per_unit <= 0:
            return 0.01, {
                "free_margin": free_margin,
                "leverage": effective_leverage,
                "margin_per_unit": margin_per_unit,
            }
        # Take the MORE conservative of the two caps so we never blow past
        # the absolute single-trade margin ceiling even when % buffer says ok.
        budget = min(
            free_margin * self._MARGIN_SAFETY_BUFFER,
            free_margin * self._SINGLE_TRADE_MARGIN_CEILING,
        )
        affordable = budget / margin_per_unit
        return affordable, {
            "free_margin": free_margin,
            "leverage": effective_leverage,
            "margin_per_unit": margin_per_unit,
            "budget": budget,
        }

    def _resolve_account_acc_num(self, account_id: str) -> int | None:
        normalized_account_id = str(account_id).strip()
        if not normalized_account_id:
            return None
        mapped_value = self._account_acc_num.get(normalized_account_id)
        if mapped_value is None:
            try:
                self.list_accounts()
            except Exception:  # noqa: BLE001
                return None
            mapped_value = self._account_acc_num.get(normalized_account_id)
        if mapped_value is None:
            return None
        try:
            return int(mapped_value)
        except (TypeError, ValueError):
            return None

    def _select_account_context(self, account_id: str | None) -> tuple[bool, int | None]:
        selected_account_id = str(account_id).strip() if account_id is not None else ""
        if not selected_account_id:
            return False, None

        mapped_acc_num = self._resolve_account_acc_num(selected_account_id)
        selected_account_id_int: int | None = None
        try:
            selected_account_id_int = int(selected_account_id)
        except (TypeError, ValueError):
            selected_account_id_int = None

        # Already routed to this account: skip the get_all_accounts() round trip.
        if (
            selected_account_id_int is not None
            and mapped_acc_num is not None
            and getattr(self._tl, "account_id", None) == selected_account_id_int
            and getattr(self._tl, "acc_num", None) == mapped_acc_num
        ):
            return True, mapped_acc_num

        if selected_account_id_int is not None and mapped_acc_num is not None:
            for selector_name in ("_set_account_id_and_acc_num", "set_account_id_and_acc_num"):
                selector = getattr(self._tl, selector_name, None)
                if not callable(selector):
                    continue
                try:
                    selector(selected_account_id_int, mapped_acc_num)
                    self._after_account_switch(selected_account_id_int)
                    return True, mapped_acc_num
                except Exception:  # noqa: BLE001
                    continue

        for selector_name in ("set_account_id", "set_account", "select_account"):
            selector = getattr(self._tl, selector_name, None)
            if not callable(selector):
                continue
            try:
                selector(selected_account_id)
                self._after_account_switch(selected_account_id_int)
                return True, mapped_acc_num
            except Exception:  # noqa: BLE001
                continue
        # TLAPI has no public selector: create_order() routes off the SDK's own
        # account_id / acc_num attributes, so set them directly.
        if selected_account_id_int is not None:
            try:
                self._tl.account_id = selected_account_id_int
                if mapped_acc_num is not None:
                    self._tl.acc_num = mapped_acc_num
                self._after_account_switch(selected_account_id_int)
                return True, mapped_acc_num
            except Exception:  # noqa: BLE001
                pass
        return False, mapped_acc_num

    def _after_account_switch(self, account_id: int | None) -> None:
        """Drop caches that belong to the previous TradeLocker account.

        The SDK caches instruments, instrument details and route ids per client,
        and its cache key keeps the account it logged in with. After a switch it
        can still serve the old account's symbols (for example ETHUSD.T where
        the new account lists ETHUSD). Clear our caches and the SDK caches so
        every lookup uses the active account only.
        """
        for name in ("_symbol_cache", "_symbol_specs_cache", "_details_cache", "_fx_usd_cache",
                     "_instrument_names_cache", "_session_cache", "_symbol_fail_until",
                     "_positions_cache"):
            cache = self.__dict__.get(name)
            if isinstance(cache, dict):
                cache.clear()
        self.__dict__["_instrument_list_cache"] = None
        tl = self._tl
        key = str(getattr(tl, "_cache_key", "") or "")
        if account_id is not None and "|" in key:
            try:
                tl._cache_key = f"{key.rsplit('|', 1)[0]}|{int(account_id)}"
            except (TypeError, ValueError):
                pass
        try:
            attrs = list(vars(tl))
        except TypeError:
            attrs = []
        for attr in attrs:
            if attr.startswith("__cached_"):
                try:
                    delattr(tl, attr)
                except Exception:  # noqa: BLE001
                    pass
        for klass in type(tl).__mro__:
            for member in vars(klass).values():
                clear = getattr(member, "cache_clear", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:  # noqa: BLE001
                        pass

    @staticmethod
    def _normalize_position_side(raw_side: Any) -> str:
        if isinstance(raw_side, str):
            lowered = raw_side.strip().lower()
            if lowered in {"buy", "long", "1"}:
                return "buy"
            if lowered in {"sell", "short", "-1"}:
                return "sell"
        if isinstance(raw_side, (int, float)):
            if float(raw_side) > 0:
                return "buy"
            if float(raw_side) < 0:
                return "sell"
        try:
            numeric = float(raw_side)  # numpy numbers and numeric strings
        except (TypeError, ValueError):
            return ""
        if numeric > 0:
            return "buy"
        if numeric < 0:
            return "sell"
        return ""

    _DETAILS_TTL = 20.0     # seconds; details carry the CURRENT session status

    def _resolve_symbol_spec(self, symbol: str) -> dict[str, Any]:
        """Instrument row merged with the broker's details (lotSize, lotStep...).

        The instrument LIST has no lot size; only the details endpoint does.
        Details also carry the CURRENT session status (symbolStatus and
        tradeSessionStatusId), so they expire after a short TTL. A status
        cached during closed hours must not keep the market closed after it
        opens again.
        """
        row = dict(self._lookup_symbol_row(symbol))
        fetch = getattr(self._tl, "get_instrument_details", None)
        if callable(fetch):
            instrument_id = self._resolve_instrument_id(symbol)
            cache = self.__dict__.setdefault("_details_cache", {})
            entry = cache.get(instrument_id)
            payload: dict[str, Any] = {}
            fresh = False
            if isinstance(entry, tuple) and len(entry) == 2:
                ts, cached = entry
                payload = cached if isinstance(cached, dict) else {}
                try:
                    fresh = (time.monotonic() - float(ts)) < float(self._DETAILS_TTL)
                except (TypeError, ValueError):
                    fresh = False
            elif isinstance(entry, dict):
                payload = entry            # legacy/test shape: already fetched
                fresh = True
            if not fresh:
                got = self._call_with_retry(fetch, instrument_id)
                if isinstance(got, dict) and got:
                    payload = got
                    cache[instrument_id] = (time.monotonic(), got)
            row.update(payload)
        else:
            # No details endpoint: a cached list row has no live status.
            row.pop("symbolStatus", None)
            row.pop("tradeSessionStatusId", None)
        bands = row.get("tickSize")
        if isinstance(bands, list) and bands:
            row["tickSize"] = bands[0].get("tickSize")
        return row

    def _session_allows_trading(self, spec: dict[str, Any]) -> bool | None:
        """True/False when the broker's session status is known, else None.

        The broker's live details carry symbolStatus: FULLY_OPEN, CLOSED or
        TRADING_HALT. Use that first. Fall back to the trade session status:
        allowedOperations is ordered [new, modify, cancel], so only the first
        value says whether a new order is allowed.
        """
        symbol_status = str(spec.get("symbolStatus") or "").strip().upper()
        if symbol_status == "FULLY_OPEN":
            return True
        if symbol_status in {"CLOSED", "TRADING_HALT"}:
            return False
        status_id = spec.get("tradeSessionStatusId")
        fetch = getattr(self._tl, "get_session_status_details", None)
        if status_id is None or not callable(fetch):
            return None
        try:
            key = int(status_id)
        except (TypeError, ValueError):
            return None
        cache = self.__dict__.setdefault("_session_cache", {})
        now = time.monotonic()
        cached = cache.get(key)
        if cached and now - cached[0] < 15.0:
            return cached[1]
        try:
            payload = self._call_with_retry(fetch, key)
        except Exception:  # noqa: BLE001 - session lookup must never block an order
            return None
        if not isinstance(payload, dict):
            return None
        result: bool | None = None
        operations = payload.get("allowedOperations")
        if isinstance(operations, (list, tuple)) and operations:
            first = operations[0]          # 1 = new orders allowed
            try:
                result = bool(int(first))
            except (TypeError, ValueError):
                result = bool(first)
        if result is not None:
            cache[key] = (now, result)
        return result

    def market_is_closed(self, symbol: str) -> bool:
        """True only when the broker positively reports the market session is closed."""
        try:
            spec = self._resolve_symbol_spec(symbol)
        except Exception:  # noqa: BLE001
            return False
        return self._session_allows_trading(spec) is False

    def contract_spec(self, symbol: str, price: float = 0.0) -> dict[str, float]:
        """USD value and allowed sizes of 1 lot, as the broker reports them."""
        spec = self._resolve_symbol_spec(symbol)
        lot = _first_float(spec, ("lotSize", "contractSize"))
        step = _first_float(spec, ("lotStep", "qtyStep"))
        if not lot or lot <= 0 or not step or step <= 0:
            raise BrokerApiError(
                f"Broker did not report lot size / lot step for {symbol}; refusing to size it."
            )
        name = str((tradelocker_names(symbol) or (symbol,))[0]).upper().split(".")[0]
        base = str(spec.get("baseCurrency") or "").strip().upper()
        quote = str(
            spec.get("quotingCurrency") or spec.get("quoteCurrency")
            or spec.get("profitCurrency") or ""
        ).strip().upper()
        if len(name) == 6 and name.isalpha():
            base = base or name[:3]
            quote = quote or name[3:]
        if not quote and (tradelocker_names(symbol) or name.endswith(("USD", "USDT"))):
            quote = "USD"
        if quote in {"USD", "USDT"}:
            value = lot
        elif base == "USD" and len(name) == 6 and name == "USD" + quote and price > 0:
            value = lot / price  # USDJPY, USDCAD...
        else:
            # Cross pairs and non-USD quotes (GBPJPY, EURGBP, GER40 ...):
            # P&L per 1.0 price move = lot x (value of 1 quote unit in USD).
            rate = self._quote_to_usd(quote) if quote else None
            if rate is None or not math.isfinite(rate) or rate <= 0:
                raise BrokerApiError(
                    f"{symbol} is priced in {quote or 'an unknown currency'}; "
                    f"no {quote or 'quote'}/USD rate is available, so USD risk "
                    f"cannot be calculated and no order is sent."
                )
            value = lot * rate
        return {
            "value_per_point": value,
            "step": step,
            "min": _first_float(spec, ("minLot", "minOrderSize", "minQty")) or step,
            "max": _first_float(spec, ("maxLot", "maxQty")) or 0.0,
        }

    def _instrument_records(self) -> list[dict[str, Any]]:
        """Broker instrument list, cached briefly so all markets share one call."""
        cached = self.__dict__.get("_instrument_list_cache")
        now = time.monotonic()
        if isinstance(cached, tuple) and len(cached) == 2 and now - cached[0] < _TL_INSTRUMENT_LIST_TTL:
            return cached[1]
        payload = self._call_first(["get_all_instruments"])
        records = _records_from_any(payload)
        if records:
            self.__dict__["_instrument_list_cache"] = (now, records)
        return records

    def _symbol_is_missing(self, normalized: str) -> bool:
        fails = self.__dict__.setdefault("_symbol_fail_until", {})
        until = fails.get(normalized)
        return bool(until and time.monotonic() < until)

    def _lookup_symbol_row(self, symbol: str) -> dict[str, Any]:
        normalized = symbol.upper()
        if normalized in self._symbol_specs_cache:
            return self._symbol_specs_cache[normalized]
        if self._symbol_is_missing(normalized):
            return {}

        records = self._instrument_records()

        # Try every reasonable symbol variant (e.g. SPX500 -> SPX500.pro,
        # US500, US500.pro, SPX500.x). The broker only exposes ONE canonical
        # tradable symbol per market and we don't know which one until we
        # probe. This same variant list drives _resolve_instrument_id below.
        candidate_symbols = [] if tradelocker_names(symbol) else [normalized]
        for v in self._symbol_variants(symbol):
            v_up = v.upper()
            if v_up not in candidate_symbols:
                candidate_symbols.append(v_up)

        for cand in candidate_symbols:
            for row in records:
                row_names = {
                    str(row.get("symbol", "")).upper(),
                    str(row.get("name", "")).upper(),
                    str(row.get("instrument", "")).upper(),
                    str(row.get("tradableInstrumentName", "")).upper(),
                    str(row.get("tradableInstrumentNameShort", "")).upper(),
                }
                if cand in row_names:
                    self._symbol_specs_cache[normalized] = row
                    # also cache under the matched canonical name so future
                    # lookups for the broker symbol (e.g. SPX500.pro) are
                    # short-circuit hits.
                    for n in row_names:
                        if n and n not in self._symbol_specs_cache:
                            self._symbol_specs_cache[n] = row
                    return row

        # Last attempt: try to fetch a single-instrument spec from the SDK
        # once we've resolved the numeric instrument_id (more accurate spec
        # often only available via per-instrument endpoint).
        try:
            instrument_id = self._resolve_instrument_id(symbol)
        except Exception:  # noqa: BLE001
            instrument_id = 0
        if instrument_id:
            for method_name in (
                "get_instrument_details",
                "get_instrument",
                "get_instrument_info",
                "get_trading_conditions",
            ):
                fn = getattr(self._tl, method_name, None)
                if not callable(fn):
                    continue
                try:
                    payload = self._call_with_retry(fn, instrument_id)
                except Exception:  # noqa: BLE001
                    continue
                rec = _records_from_any(payload)
                if rec:
                    self._symbol_specs_cache[normalized] = rec[0]
                    return rec[0]
                if isinstance(payload, dict):
                    self._symbol_specs_cache[normalized] = payload
                    return payload

        return {}

    def quantity_for_risk(
        self,
        symbol: str,
        entry_price: float,
        stop_price: float,
        risk_amount: float,
        fallback_quantity: float,  # noqa: ARG002
        *,
        account_id: str | int | None = None,
        account_spec: str | None = None,
    ) -> float:
        """Lots that fit the risk budget AND free margin; 0.0 if the minimum does not."""
        spec = self.contract_spec(symbol, float(entry_price))
        qty = size_for_risk(risk_amount, entry_price, stop_price, spec)
        if qty <= 0:
            return 0.0
        affordable, _ = self._affordable_qty(
            symbol=symbol,
            price=float(entry_price),
            account_id=str(account_id) if account_id is not None else None,
            account_spec=account_spec,
        )
        qty = floor_to_step(min(qty, affordable), spec["step"])
        return float(qty) if qty + 1e-9 >= spec["min"] else 0.0

    @staticmethod
    def _symbol_variants(symbol: str) -> list[str]:
        """Generate likely TradeLocker symbol variants for a canonical name.

        Different prop firms / TradeLocker servers expose the same market
        under different naming conventions. e.g. BTCUSD might appear as:
           BTCUSD       BTC/USD      BTCUSDT      BTC-USD     BTC.USD
           BTCUSD.P     BTCUSD.x     BTCUSD.r     BTCUSD.std  BTCUSD#
           BTCUSDm      BTCUSDc      BTCUSDb      BTCUSD-ECN  BTCUSD.raw
        We probe all sensible variants so the user doesn't need to know
        which one their broker uses.
        """
        if not symbol:
            return []
        mapped = tradelocker_names(symbol)
        # Mapped markets search ONLY the CFD names. A raw root like "ES"
        # could otherwise match an unrelated stock or index.
        bases = mapped or (symbol.strip().upper(),)
        variants: list[str] = []
        seen: set[str] = set()

        def _add(candidate: str) -> None:
            cand = candidate.upper().strip()
            if cand and cand not in seen:
                seen.add(cand)
                variants.append(cand)

        # 1. Exact names, in preference order
        for base in bases:
            _add(base)

        for base in bases:
            # 2. Common quote-currency swaps (USDT <-> USD)
            if base.endswith("USDT"):
                _add(base[:-1])          # BTCUSDT -> BTCUSD
            elif base.endswith("USD"):
                _add(base + "T")         # BTCUSD  -> BTCUSDT

            # 3. Separator-inserted variants
            for sep in ("/", "-", ".", "_"):
                if base.endswith("USDT") and len(base) > 4:
                    _add(base[:-4] + sep + "USDT")
                    _add(base[:-4] + sep + "USD")
                elif base.endswith("USD") and len(base) > 3:
                    _add(base[:-3] + sep + "USD")
                    _add(base[:-3] + sep + "USDT")
                elif len(base) == 6 and base.isalpha():
                    # FX-style 6-letter pair (EURUSD -> EUR/USD)
                    _add(base[:3] + sep + base[3:])

        # 4. Common prop-firm suffixes (raw, pro, ecn, std, micro, cent)
        suffixes = [".P", ".p", ".x", ".r", ".raw", ".std", ".pro", "-ECN",
                    "-PRO", "-RAW", "#", "m", "c", "b", "+", "_p"]
        # Start from the most-likely base symbols (BTCUSD + BTCUSDT)
        seeds = list(variants)
        for seed in seeds:
            for suffix in suffixes:
                _add(seed + suffix)

        return variants

    def _resolve_instrument_id(self, symbol: str) -> int:
        self._resolve_symbol_cache_overrides()
        normalized = symbol.upper()
        if normalized in self._symbol_cache:
            return self._symbol_cache[normalized]

        fails = self.__dict__.setdefault("_symbol_fail_until", {})
        now = time.monotonic()
        until = fails.get(normalized)
        if until and now < until:
            raise BrokerApiError(
                f"TradeLocker instrument not found for symbol: {symbol}. "
                f"Skipped for {int(until - now)}s to avoid rate limits."
            )

        # One instrument list fetch, then match every spelling locally. Do not
        # call the SDK resolver once per variant: a missing market then turns
        # into 100+ network calls, hits the broker rate limit and freezes the
        # scan for every other market.
        records = self._instrument_records()

        # Build an index: symbol_upper -> id
        symbol_index: dict[str, int] = {}
        for row in records:
            raw_id = (
                row.get("tradableInstrumentId")
                or row.get("instrumentId")
                or row.get("id")
            )
            if raw_id is None:
                continue
            try:
                instr_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            for field in ("symbol", "name", "instrument", "tradableInstrumentName"):
                value = str(row.get(field, "")).strip().upper()
                if value and value not in symbol_index:
                    symbol_index[value] = instr_id

        # 2a. Try every variant against the indexed instruments
        for variant in self._symbol_variants(symbol):
            if variant in symbol_index:
                instrument_id = symbol_index[variant]
                self._symbol_cache[normalized] = instrument_id
                self._symbol_cache[variant] = instrument_id
                return instrument_id

        # 2b. Last-resort fuzzy contains-match (e.g. user wants BTCUSD,
        # broker has "BTCUSD.std" or "BTC/USD (ECN)")
        candidates_to_match = [v.replace("/", "").replace("-", "").replace(".", "").replace("_", "")
                                for v in self._symbol_variants(symbol)]
        for indexed_symbol, indexed_id in symbol_index.items():
            cleaned = indexed_symbol.replace("/", "").replace("-", "").replace(".", "").replace("_", "")
            for cand in candidates_to_match:
                if cand and cleaned.startswith(cand):
                    self._symbol_cache[normalized] = indexed_id
                    self._symbol_cache[indexed_symbol] = indexed_id
                    return indexed_id

        # When the list endpoint gave nothing at all, one direct lookup of the
        # plain names is still allowed (never the whole variant list).
        if not records:
            finder = getattr(self._tl, "get_instrument_id_from_symbol_name", None)
            if callable(finder):
                for variant in self._symbol_variants(symbol)[:2]:
                    try:
                        instrument_id = int(self._call_with_retry(finder, variant))
                    except BrokerApiError as exc:
                        if "rate limit" in str(exc).lower():
                            raise
                        instrument_id = 0
                    except Exception:  # noqa: BLE001
                        instrument_id = 0
                    if instrument_id:
                        self._symbol_cache[normalized] = instrument_id
                        self._symbol_cache[variant] = instrument_id
                        return instrument_id

        # Remember this miss so every later scan skips the symbol without a
        # single broker call until the cooldown ends.
        fails[normalized] = time.monotonic() + _TL_SYMBOL_MISS_TTL

        # ---- Failure: helpful error showing what IS available ----
        # Pull a short list of similar symbols so the user can spot the right one.
        prefix = normalized[:3]   # e.g. "BTC"
        similar = sorted(
            {s for s in symbol_index if prefix and s.startswith(prefix)}
        )[:12]
        hint = ""
        if similar:
            hint = (
                f" Your broker exposes these {prefix}-symbols: "
                f"{', '.join(similar)}. "
                f"Set a manual override with /setcreds tradelocker ... "
                f"or contact support if none look right."
            )
        else:
            # Show first 8 symbols overall so the user sees what naming style
            # their broker uses at all.
            sample = sorted(symbol_index.keys())[:8]
            if sample:
                hint = (
                    f" Sample symbols on your broker: {', '.join(sample)}. "
                    f"Crypto may not be enabled on this server."
                )
        raise BrokerApiError(
            f"TradeLocker instrument not found for symbol: {symbol}.{hint}"
        )

    def get_last_price(self, symbol: str) -> float:
        instrument_id = self._resolve_instrument_id(symbol)
        ask_price = self._call_first(
            ["get_latest_asking_price", "get_latest_price", "get_last_price"],
            instrument_id,
        )
        if isinstance(ask_price, dict):
            for key in ("ask", "price", "last", "lastPrice"):
                value = ask_price.get(key)
                if value is not None:
                    return float(value)
        return float(ask_price)

    def get_bid_price(self, symbol: str) -> float:
        """Live bid for the symbol. Ask minus bid is the real spread right now."""
        instrument_id = self._resolve_instrument_id(symbol)
        bid_price = self._call_first(
            ["get_latest_bid_price", "get_bid_price", "get_last_bid"],
            instrument_id,
        )
        if isinstance(bid_price, dict):
            for key in ("bid", "price", "last", "lastPrice"):
                value = bid_price.get(key)
                if value is not None:
                    return float(value)
        return float(bid_price)

    def get_market_depth(self, symbol: str) -> dict[str, list[list[float]]]:
        """Resting bids and asks from the broker depth route (not traded footprint)."""
        instrument_id = self._resolve_instrument_id(symbol)
        fn = getattr(self._tl, "get_market_depth", None)
        if not callable(fn):
            raise BrokerApiError("TradeLocker market depth is not available in this SDK.")
        raw = self._call_with_retry(fn, instrument_id)
        out: dict[str, list[list[float]]] = {"bids": [], "asks": []}
        if isinstance(raw, dict):
            for side in ("bids", "asks"):
                for row in raw.get(side) or []:
                    try:
                        price = float(row[0])
                        size = float(row[1])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if math.isfinite(price) and math.isfinite(size) and price > 0 and size >= 0:
                        out[side].append([price, size])
        return out

    # ---- broker chart candles (rule entries use the broker's own feed) ----
    _HISTORY_RESOLUTION = {
        "1": ("1m", 60_000), "5": ("5m", 300_000), "15": ("15m", 900_000),
        "30": ("30m", 1_800_000), "60": ("1H", 3_600_000),
        "240": ("4H", 14_400_000), "D": ("1D", 86_400_000),
    }

    @staticmethod
    def _candle_rows(raw: Any) -> list[dict[str, float]]:
        """Turn TradeLocker history output (DataFrame or list) into bot bars."""
        if raw is None:
            return []
        if hasattr(raw, "to_dict") and not isinstance(raw, dict):
            try:
                raw = raw.to_dict("records")
            except Exception:  # noqa: BLE001
                return []
        out: list[dict[str, float]] = []
        for row in raw or []:
            if not isinstance(row, dict):
                continue
            try:
                t = float(row.get("t", row.get("time", 0)))
                o = float(row.get("o", row.get("open")))
                h = float(row.get("h", row.get("high")))
                l = float(row.get("l", row.get("low")))
                c = float(row.get("c", row.get("close")))
                v = float(row.get("v", row.get("volume", 0)) or 0.0)
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(x) for x in (t, o, h, l, c, v)):
                continue
            if t <= 0 or min(o, h, l, c) <= 0 or h < l:
                continue
            if t < 1e11:
                t *= 1000.0                 # seconds -> milliseconds
            out.append({"t": int(t), "o": o, "h": h, "l": l, "c": c, "v": max(v, 0.0)})
        out.sort(key=lambda b: b["t"])
        return out

    def get_candles(self, symbol: str, interval: str = "15", limit: int = 400) -> list[dict[str, float]]:
        """Completed OHLCV bars from the broker's own chart feed.

        Rule entries read these bars, so the bot sees the same candles as the
        broker's chart window. The still-forming bar is never returned: a rule
        can fire only on a closed broker candle. Raises BrokerApiError when the
        broker history cannot be read; callers must not fall back to public data.
        """
        spec = self._HISTORY_RESOLUTION.get(str(interval))
        if spec is None:
            raise BrokerApiError(f"TradeLocker candles: unsupported interval {interval}.")
        resolution, tf_ms = spec
        limit = max(1, int(limit))
        instrument_id = self._resolve_instrument_id(symbol)
        now_ms = int(time.time() * 1000)
        closed_open = (now_ms // tf_ms - 1) * tf_ms
        cache = self.__dict__.setdefault("_candle_cache", {})
        key = (instrument_id, resolution, limit)
        hit = cache.get(key)
        if hit and hit[1] == closed_open and time.time() - hit[0] <= 120.0:
            return [dict(b) for b in hit[2]]
        fetch = getattr(self._tl, "get_price_history", None)
        if not callable(fetch):
            raise BrokerApiError("TradeLocker candles are not available in this SDK.")
        max_rows = 1000
        try:
            getter = getattr(self._tl, "max_price_history_rows", None)
            if callable(getter):
                max_rows = int(getter()) or 1000
        except Exception:  # noqa: BLE001 - use a safe default
            max_rows = 1000
        chunk = max(1, min(2000, max_rows - 2))
        by_t: dict[int, dict[str, float]] = {}
        end = (now_ms // tf_ms) * tf_ms     # open time of the still-forming bar
        # Start with a window twice the requested size so normal weekend and
        # overnight gaps are covered in one broker read. If that is still
        # short, the loop below widens the next window up to max_rows.
        step = max(1, min(chunk, limit * 2))
        # Step back over the requested calendar window. A chunk with no bars
        # (weekend, holiday, daily break) must not stop the read: widen the
        # next window until enough real closed bars are collected.
        for _ in range(40):
            if len(by_t) >= limit:
                break
            take = max(1, min(chunk, step))
            start = end - take * tf_ms
            if start < 0:
                break
            frame = self._call_with_retry(fetch, instrument_id, resolution, "", start, end)
            # The SDK keeps history responses in an unbounded process cache.
            # Clear it so a forming-bar read is never served stale for a bar.
            try:
                cached_fn = getattr(self._tl, "__cached__request_history_cacheable", None)
                clear = getattr(cached_fn, "cache_clear", None)
                if callable(clear):
                    clear()
            except Exception:  # noqa: BLE001
                pass
            rows = self._candle_rows(frame)
            for b in rows:
                if start <= b["t"] < end and b["t"] <= closed_open:
                    by_t[b["t"]] = b
            end = start
            if len(by_t) < limit:
                step = min(chunk, max(step * 2, take * 2))
        bars = [by_t[k] for k in sorted(by_t)][-limit:]
        cache[key] = (time.time(), closed_open, bars)
        if len(cache) > 32:
            for stale in list(cache)[:-32]:
                cache.pop(stale, None)
        return [dict(b) for b in bars]

    # ---- closed-position history (exact exit fills for result cards) -----
    def recent_closed_positions(self, *, account_id: str | None = None) -> list[dict[str, Any]]:
        """Closed positions rebuilt from broker orders, same math as /today.

        Each row has symbol, side ('buy'/'sell'), qty, entry, exit, pnl and ts
        (close time in ms). The bot reads this after a broker-side stop or
        target so the result card and journal use the real exit, never a
        guessed local quote.
        """
        selected = str(account_id).strip() if account_id is not None else ""
        if selected:
            try:
                routed, _num = self._select_account_context(selected)
                if not routed:
                    return []
            except Exception:  # noqa: BLE001 - keep the read best-effort
                return []
        payload: Any = None
        last_exc: Exception | None = None
        for kwargs in ({"history": True, "start_timestamp": 0}, {"history": True}):
            try:
                payload = self._call_first(["get_all_orders"], **kwargs)
                last_exc = None
                break
            except TypeError as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        records = [r for r in _records_from_any(payload) if isinstance(r, dict)]
        if not records:
            return []
        from bot import account_report   # local import avoids a circular module load
        return account_report._rows_from_orders(self, records, {})

    # ---- open positions (read side) --------------------------------------
    def _invalidate_positions_cache(self) -> None:
        """Forget cached position rows after any order, close or stop change."""
        cache = self.__dict__.get("_positions_cache")
        if isinstance(cache, dict):
            cache.clear()

    def _open_position_records(self, account_id: str | None, *,
                               force: bool = False) -> list[dict[str, Any]] | None:
        """Raw open position rows for the selected account; None if the SDK cannot list them.

        Rows are cached briefly so adoption, exit sync and UI reads share one
        position request instead of several calls per second.
        """
        selected_account_id = str(account_id).strip() if account_id is not None else ""
        account_context_selected, _ = self._select_account_context(account_id)
        if selected_account_id and not account_context_selected:
            raise BrokerApiError(
                f"TradeLocker could not select account context for account_id={selected_account_id}."
            )
        getter = getattr(self._tl, "get_all_positions", None)
        if not callable(getter):
            return None
        cache = self.__dict__.setdefault("_positions_cache", {})
        cache_key = selected_account_id or ""
        now = time.monotonic()
        hit = cache.get(cache_key)
        if not force and hit and now - hit[0] <= _TL_POSITIONS_CACHE_TTL:
            return [dict(r) for r in hit[1]]
        rows = [r for r in _records_from_any(self._call_with_retry(getter)) if isinstance(r, dict)]
        cache[cache_key] = (now, [dict(r) for r in rows])
        return rows

    def _instrument_id_names(self) -> dict[int, str]:
        """Instrument id -> broker name map, cached until the account changes."""
        cached = self.__dict__.get("_instrument_names_cache")
        if isinstance(cached, dict) and cached:
            return cached
        names: dict[int, str] = {}
        try:
            payload = self._call_first(["get_all_instruments"])
        except Exception:  # noqa: BLE001 - names are optional; ids still match
            return names
        for row in _records_from_any(payload):
            if not isinstance(row, dict):
                continue
            raw_id = row.get("tradableInstrumentId") or row.get("instrumentId") or row.get("id")
            try:
                instrument_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            name = str(
                row.get("symbol") or row.get("name") or row.get("tradableInstrumentName") or ""
            ).strip()
            if name:
                names[instrument_id] = name
        if names:
            self._instrument_names_cache = names
        return names

    @classmethod
    def _net_open_positions(
        cls, records: list[dict[str, Any]], names: dict[int, str] | None = None
    ) -> list[dict[str, Any]]:
        """One net position per instrument: side, total qty, average entry price."""
        groups: dict[int, dict[str, Any]] = {}
        for row in records:
            if not isinstance(row, dict):
                continue
            raw_id = row.get("tradableInstrumentId")
            if raw_id is None:
                raw_id = row.get("instrumentId", row.get("instrument"))
            try:
                instrument_id = int(raw_id)
            except (TypeError, ValueError):
                instrument_id = 0
            side = cls._normalize_position_side(
                row.get("side", row.get("positionSide", row.get("direction")))
            )
            qty = _first_float(row, ("qty", "quantity", "positionQty", "volume"))
            if side not in {"buy", "sell"} or qty is None or qty <= 0:
                continue
            price = _first_float(
                row, ("avgPrice", "avg_price", "openPrice", "entryPrice", "entry_price")
            )
            group = groups.setdefault(instrument_id, {
                "instrument_id": instrument_id, "net": 0.0,
                "price_qty": 0.0, "priced_qty": 0.0,
                "opened_at": None, "stop_loss": None, "take_profit": None,
            })
            group["net"] += qty if side == "buy" else -qty
            if price is not None and math.isfinite(price) and price > 0:
                group["price_qty"] += price * qty
                group["priced_qty"] += qty
            opened = _first_float(row, ("openDate", "open_date", "openTimestamp", "createdDate"))
            if opened is not None and opened > 0 and (
                group["opened_at"] is None or opened < group["opened_at"]
            ):
                group["opened_at"] = opened
            for key, aliases in (
                ("stop_loss", ("stopLoss", "stop_loss", "sl", "stopLossPrice")),
                ("take_profit", ("takeProfit", "take_profit", "tp", "takeProfitPrice")),
            ):
                level = _first_float(row, aliases)
                if level is not None and level > 0 and group[key] is None:
                    group[key] = float(level)
        positions: list[dict[str, Any]] = []
        for instrument_id, group in groups.items():
            net = group["net"]
            if abs(net) <= 1e-12:
                continue
            entry = (group["price_qty"] / group["priced_qty"]) if group["priced_qty"] > 0 else 0.0
            positions.append({
                "symbol": (names or {}).get(instrument_id, ""),
                "instrument_id": instrument_id,
                "qty": abs(net),
                "side": "buy" if net > 0 else "sell",
                "entry_price": entry,
                "opened_at": group["opened_at"],
                "stop_loss": group["stop_loss"],
                "take_profit": group["take_profit"],
            })
        return positions

    def open_positions_pnl(self, *, account_id: str | None = None) -> tuple[float | None, int | None]:
        """App-style floating P&L: sum of unrealizedPl over the open position rows.

        Returns (None, None) when the SDK cannot list positions and (None, count)
        when the rows carry no P&L field. The TradeLocker app header floating P&L
        matches this sum; account-state openNetPnL can lag behind the app.
        """
        records = self._open_position_records(account_id)
        if records is None:
            return None, None
        total = 0.0
        count = 0
        missing = False
        for row in records:
            if not isinstance(row, dict):
                continue
            qty = _first_float(row, ("qty", "quantity", "positionQty", "volume"))
            if qty is not None and qty <= 0:
                continue
            count += 1
            value = _first_float(row, (
                "unrealizedPl", "unrealizedPL", "unrealizedPnl", "unrealizedPnL",
                "unrealized_pnl", "openPnL", "pnl", "profitLoss", "unrealizedProfit",
            ))
            if value is None:
                missing = True
                continue
            total += value
        if missing:
            return None, count
        return round(total, 2), count

    def list_open_positions(self, *, account_id: str | None = None) -> list[dict[str, Any]]:
        """Every open position on the active account, with its broker symbol name."""
        records = self._open_position_records(account_id)
        if not records:
            return []
        return self._net_open_positions(records, self._instrument_id_names())

    def get_open_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any] | None:
        """The open position on `symbol` for the active account, or None when flat."""
        if not symbol:
            return None
        records = self._open_position_records(account_id)
        if not records:
            return None
        target_id = self._resolve_instrument_id(symbol)
        positions = self._net_open_positions(records)
        for pos in positions:
            if target_id and pos.get("instrument_id") == target_id:
                return pos
        names = self._instrument_id_names()
        wanted = str(symbol).strip().upper()
        for pos in positions:
            name = str(names.get(pos.get("instrument_id", 0), "")).strip().upper()
            if name and name == wanted:
                return pos
        return None

    def close_symbol_position(
        self,
        *,
        account_id: str | None,
        symbol: str,
        quantity: float | None = None,
    ) -> dict[str, Any]:
        """Force-close open positions on `symbol` via TradeLocker's
        native close_position endpoint. Does NOT place an opposite market
        order (that path fails on some prop servers and can leave the
        original leg dangling). We iterate every open row on this
        instrument, regardless of side, and issue close_position for each
        one, retrying quantity-explicit then quantity-less if the wrapper
        signature complains.
        """
        account_context_selected, _ = self._select_account_context(account_id)
        selected_account_id = str(account_id).strip() if account_id is not None else ""
        if selected_account_id and not account_context_selected:
            raise BrokerApiError(
                f"TradeLocker could not select account context for account_id={selected_account_id}."
            )

        get_positions = getattr(self._tl, "get_all_positions", None)
        close_position = getattr(self._tl, "close_position", None)
        if not callable(get_positions) or not callable(close_position):
            raise BrokerApiError(
                "TradeLocker wrapper is missing get_all_positions / close_position; cannot close."
            )

        instrument_id = self._resolve_instrument_id(symbol)
        records = self._open_position_records(account_id, force=True) or []

        closed = 0
        last_error: Exception | None = None
        partial_remaining = float(quantity) if quantity is not None and float(quantity) > 0 else None
        for row in records:
            if partial_remaining is not None and partial_remaining <= 1e-12:
                break
            raw_instrument_id = (
                row.get("tradableInstrumentId")
                or row.get("instrumentId")
                or row.get("instrument")
            )
            row_instrument_id: int | None = None
            if raw_instrument_id is not None:
                try:
                    row_instrument_id = int(raw_instrument_id)
                except (TypeError, ValueError):
                    row_instrument_id = None
            if row_instrument_id is not None and row_instrument_id != instrument_id:
                continue

            raw_position_id = row.get("id") or row.get("positionId")
            if raw_position_id is None:
                continue
            try:
                position_id = int(raw_position_id)
            except (TypeError, ValueError):
                continue

            close_quantity = _first_float(
                row,
                ("qty", "quantity", "positionQty", "volume"),
            )
            if partial_remaining is not None:
                if close_quantity is None or close_quantity <= 0:
                    close_quantity = partial_remaining
                else:
                    close_quantity = min(close_quantity, partial_remaining)

            close_result: Any = False
            try:
                if close_quantity is not None and close_quantity > 0:
                    try:
                        close_result = self._call_with_retry(
                            close_position,
                            position_id=position_id,
                            close_quantity=float(close_quantity),
                        )
                    except TypeError:
                        close_result = self._call_with_retry(
                            close_position, position_id=position_id
                        )
                else:
                    close_result = self._call_with_retry(
                        close_position, position_id=position_id
                    )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue

            if close_result is not False:
                closed += 1
                if partial_remaining is not None:
                    partial_remaining -= float(close_quantity or 0.0)

        self._invalidate_positions_cache()
        if closed == 0 and last_error is not None:
            raise BrokerApiError(
                f"TradeLocker close_position failed for {symbol}: {last_error}"
            ) from last_error

        return {
            "closed": closed > 0,
            "closed_positions": closed,
            "already_flat": closed == 0,
        }

    def close_opposite_positions(
        self,
        *,
        account_id: str | None,
        symbol: str,
        desired_side: str,
    ) -> dict[str, Any]:
        normalized_desired_side = str(desired_side).strip().lower()
        if normalized_desired_side not in {"buy", "sell"}:
            return {"closed_positions": 0}

        account_context_selected, _ = self._select_account_context(account_id)
        selected_account_id = str(account_id).strip() if account_id is not None else ""
        if selected_account_id and not account_context_selected:
            raise BrokerApiError(
                f"TradeLocker could not select account context for account_id={selected_account_id}."
            )

        get_positions = getattr(self._tl, "get_all_positions", None)
        close_position = getattr(self._tl, "close_position", None)
        if not callable(get_positions) or not callable(close_position):
            return {"closed_positions": 0}

        instrument_id = self._resolve_instrument_id(symbol)
        opposite_side = "sell" if normalized_desired_side == "buy" else "buy"
        records = self._open_position_records(account_id, force=True) or []
        closed_positions = 0
        for row in records:
            raw_instrument_id = (
                row.get("tradableInstrumentId")
                or row.get("instrumentId")
                or row.get("instrument")
            )
            row_instrument_id: int | None = None
            if raw_instrument_id is not None:
                try:
                    row_instrument_id = int(raw_instrument_id)
                except (TypeError, ValueError):
                    row_instrument_id = None
            if row_instrument_id is not None and row_instrument_id != instrument_id:
                continue

            row_side = self._normalize_position_side(row.get("side"))
            if row_side != opposite_side:
                continue

            raw_position_id = row.get("id") or row.get("positionId")
            if raw_position_id is None:
                continue
            try:
                position_id = int(raw_position_id)
            except (TypeError, ValueError):
                continue

            close_quantity = _first_float(
                row,
                ("qty", "quantity", "positionQty", "volume"),
            )
            try:
                if close_quantity is not None and close_quantity > 0:
                    close_result = self._call_with_retry(
                        close_position,
                        position_id=position_id,
                        close_quantity=float(close_quantity),
                    )
                else:
                    close_result = self._call_with_retry(close_position, position_id=position_id)
            except TypeError:
                close_result = self._call_with_retry(close_position, position_id=position_id)
            except Exception as exc:  # noqa: BLE001
                raise BrokerApiError(
                    f"TradeLocker failed to close opposite position id={position_id}: {exc}"
                ) from exc
            if close_result is not False:
                closed_positions += 1
        self._invalidate_positions_cache()
        return {"closed_positions": closed_positions}

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        instrument_id = self._resolve_instrument_id(symbol)

        # ---------------------------------------------------------------- market session
        # A closed market (weekend FX, holiday) answers "Trading is not allowed."
        # Read the broker's session status first so the user gets the real reason.
        try:
            session_spec = self._resolve_symbol_spec(symbol)
        except Exception:  # noqa: BLE001 - let the normal path raise its own error
            session_spec = {}
        if self._session_allows_trading(session_spec) is False:
            raise BrokerApiError(
                f"{symbol}: market is closed; trading is not allowed now. "
                f"Try again when the market opens."
            )

        # ----------------------------------------------------------------
        # MARGIN GUARD
        # Even if `quantity` was hand-supplied (e.g. from a manual /buy
        # command or a legacy signal), enforce the free-margin cap here so
        # we never submit an order the account cannot collateralise.
        # ----------------------------------------------------------------
        try:
            current_price = self.get_last_price(symbol)
        except Exception:  # noqa: BLE001
            current_price = 0.0
        if current_price > 0:
            try:
                affordable_qty, margin_info = self._affordable_qty(
                    symbol=symbol,
                    price=current_price,
                    account_id=str(account_id) if account_id is not None else None,
                    account_spec=account_spec,
                )
            except Exception:  # noqa: BLE001
                affordable_qty = float("inf")
                margin_info = {}
            requested_qty = float(quantity)
            if affordable_qty < requested_qty:
                # Snap the affordable cap to the broker's step rules.
                capped = self._normalize_qty(symbol=symbol, qty=affordable_qty)
                if capped <= 0:
                    free_margin = margin_info.get("free_margin")
                    margin_per_unit = margin_info.get("margin_per_unit")
                    leverage = margin_info.get("leverage")
                    detail_parts: list[str] = []
                    if free_margin is not None:
                        detail_parts.append(f"freeMargin=${float(free_margin):.2f}")
                    if margin_per_unit is not None:
                        detail_parts.append(
                            f"marginPerUnit=${float(margin_per_unit):.2f}"
                        )
                    if leverage is not None:
                        detail_parts.append(f"leverage=1:{float(leverage):.0f}")
                    detail = (" " + ", ".join(detail_parts)) if detail_parts else ""
                    raise BrokerApiError(
                        f"TradeLocker insufficient margin for {symbol}: cannot "
                        f"open even the minimum lot.{detail} Reduce risk or "
                        f"deposit additional funds."
                    )
                quantity = capped
            else:
                # Still normalise to broker step so we don't get rejected
                # on a fractional lot.
                normalized = self._normalize_qty(symbol=symbol, qty=requested_qty)
                if normalized > 0:
                    quantity = normalized
                else:
                    raise BrokerApiError(
                        f"TradeLocker: {requested_qty} lot of {symbol} is below the "
                        f"broker minimum; not rounding up past your risk."
                    )

        # Snap SL/TP to broker tick size so the venue accepts them.
        sl_for_order = self._normalize_price(symbol, stop_loss_price) if stop_loss_price else None
        tp_for_order = self._normalize_price(symbol, take_profit_price) if take_profit_price else None

        # Sanity: SL/TP must be on the correct side of the entry price.
        if current_price > 0:
            if side.lower() == "buy":
                if sl_for_order is not None and sl_for_order >= current_price:
                    raise BrokerApiError(f"{symbol}: price is already past the stop; no trade.")
                if tp_for_order is not None and tp_for_order <= current_price:
                    tp_for_order = None
            else:
                if sl_for_order is not None and sl_for_order <= current_price:
                    raise BrokerApiError(f"{symbol}: price is already past the stop; no trade.")
                if tp_for_order is not None and tp_for_order >= current_price:
                    tp_for_order = None

        create_order = getattr(self._tl, "create_order", None)
        if not callable(create_order):
            raise BrokerApiError("TradeLocker wrapper does not expose create_order().")
        selected_account_id = str(account_id).strip() if account_id is not None else ""
        if selected_account_id:
            # create_order() has NO account kwarg: the account is chosen on the
            # SDK object (account_id / acc_num), so switch there, never per call.
            context_ok, _mapped = self._select_account_context(selected_account_id)
            if not context_ok:
                raise BrokerApiError(
                    f"TradeLocker could not switch to account_id={selected_account_id}; "
                    f"order not sent."
                )

        # Attach SL/TP server-side when the SDK supports them.
        sl_tp_kwargs: dict[str, Any] = {}
        if sl_for_order is not None and sl_for_order > 0:
            sl_tp_kwargs["stop_loss"] = float(sl_for_order)
            sl_tp_kwargs["stop_loss_type"] = "absolute"
        if tp_for_order is not None and tp_for_order > 0:
            sl_tp_kwargs["take_profit"] = float(tp_for_order)
            sl_tp_kwargs["take_profit_type"] = "absolute"

        # Try first WITH SL/TP, then WITHOUT (some servers reject native SL/TP
        # on market orders; the engine then emulates the stop/target itself).
        attempts: list[dict[str, Any]] = []
        if sl_tp_kwargs:
            attempts.append(dict(sl_tp_kwargs))
        # If the target is rejected, retry with the stop only - never without it.
        stop_only = {k: v for k, v in sl_tp_kwargs.items() if k.startswith("stop_loss")}
        if stop_only != sl_tp_kwargs or not stop_only:
            attempts.append(stop_only)

        first_error: Exception | None = None     # the REAL broker/API failure
        type_error: Exception | None = None      # signature problems only
        for extra_kwargs in attempts:
            try:
                order_id = self._call_with_retry(
                    create_order,
                    instrument_id,
                    quantity=float(quantity),
                    side=side.lower(),
                    type_="market",
                    **extra_kwargs,
                )
            except TypeError as exc:
                type_error = type_error or exc
                continue
            except Exception as exc:  # noqa: BLE001
                first_error = first_error or exc
                continue
            if order_id is None or order_id is False:
                continue
            self._invalidate_positions_cache()
            return {"order": "placed", "order_id": str(order_id), "quantity": float(quantity)}

        last_error = first_error or type_error
        where = f" for account_id={selected_account_id}" if selected_account_id else ""
        if last_error:
            raise BrokerApiError(
                f"TradeLocker order routing failed{where}: {last_error}"
            ) from last_error
        raise BrokerApiError(f"TradeLocker create_order did not return an order id{where}.")

    def modify_position_stop_loss(
        self,
        *,
        account_id: str | None,
        symbol: str,
        side: int,
        new_stop_price: float,
    ) -> dict[str, Any]:
        """Push a new absolute stop-loss price to TradeLocker for every
        open position on ``symbol``.

        Firing-mishap guards (in order):
          1. Select the correct account context before touching state.
          2. Match positions strictly by resolved instrument id.
          3. Ratchet-only: for longs, the new stop must be **above** the
             existing broker-side stop AND still **below** the current
             market price. For shorts, the mirror image. This prevents
             the trail from ever loosening the stop OR from posting a
             stop on the wrong side of price (which some servers would
             treat as an immediate stop-out).
          4. Snap the price to the broker's tick step.
          5. Try wrapper method aliases (modify_position / modify_order)
             so we work across SDK versions.
        """
        if not new_stop_price or new_stop_price <= 0:
            return {"modified": False, "reason": "invalid_price"}

        selected_account_id = str(account_id).strip() if account_id is not None else ""
        account_context_selected, _ = self._select_account_context(
            selected_account_id or None
        )
        if selected_account_id and not account_context_selected:
            raise BrokerApiError(
                f"TradeLocker could not select account context for account_id={selected_account_id}."
            )

        get_positions = getattr(self._tl, "get_all_positions", None)
        modify_position = getattr(self._tl, "modify_position", None)
        if not callable(get_positions):
            return {"modified": False, "reason": "get_all_positions_unavailable"}
        if not callable(modify_position):
            # Some very old SDK builds expose modify_order only.
            modify_position = getattr(self._tl, "modify_order", None)
            if not callable(modify_position):
                return {"modified": False, "reason": "modify_position_unavailable"}

        instrument_id = self._resolve_instrument_id(symbol)
        snapped = self._normalize_price(symbol, float(new_stop_price))
        if not snapped or snapped <= 0:
            return {"modified": False, "reason": "price_snap_failed"}

        # Current price fence so we NEVER post a stop on the wrong side.
        try:
            current_price = float(self.get_last_price(symbol))
        except Exception:  # noqa: BLE001
            current_price = 0.0
        if current_price > 0:
            if side > 0 and snapped >= current_price:
                return {"modified": False, "reason": "stop_above_market_long"}
            if side < 0 and snapped <= current_price:
                return {"modified": False, "reason": "stop_below_market_short"}

        records = self._open_position_records(account_id, force=False) or []

        modified = 0
        skipped_worse = 0
        last_error: Exception | None = None

        for row in records:
            raw_instrument_id = (
                row.get("tradableInstrumentId")
                or row.get("instrumentId")
                or row.get("instrument")
            )
            row_instrument_id: int | None = None
            if raw_instrument_id is not None:
                try:
                    row_instrument_id = int(raw_instrument_id)
                except (TypeError, ValueError):
                    row_instrument_id = None
            if row_instrument_id is not None and row_instrument_id != instrument_id:
                continue

            raw_position_id = row.get("id") or row.get("positionId")
            if raw_position_id is None:
                continue
            try:
                position_id = int(raw_position_id)
            except (TypeError, ValueError):
                continue

            # Enforce side matches what the engine thinks it's trailing.
            row_side_raw = (
                row.get("side")
                or row.get("positionSide")
                or row.get("direction")
            )
            row_side_norm = self._normalize_position_side(row_side_raw)
            if side > 0 and row_side_norm and row_side_norm != "buy":
                continue
            if side < 0 and row_side_norm and row_side_norm != "sell":
                continue

            # Ratchet guard: never move the stop backwards.
            existing_sl = _first_float(
                row,
                ("stopLoss", "stop_loss", "sl", "stopLossPrice"),
            )
            if existing_sl is not None and existing_sl > 0:
                if side > 0 and snapped <= existing_sl:
                    skipped_worse += 1
                    continue
                if side < 0 and snapped >= existing_sl:
                    skipped_worse += 1
                    continue

            params = {
                "stopLoss": float(snapped),
                "stopLossType": "absolute",
            }
            try:
                result = self._call_with_retry(
                    modify_position, position_id, params
                )
            except TypeError:
                # Older SDKs use keyword form.
                try:
                    result = self._call_with_retry(
                        modify_position,
                        position_id=position_id,
                        modification_params=params,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    continue
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue

            if result is not False and result is not None:
                modified += 1

        if modified > 0:
            self._invalidate_positions_cache()
        if modified == 0 and last_error is not None:
            raise BrokerApiError(
                f"TradeLocker modify_position failed for {symbol}: {last_error}"
            ) from last_error

        return {
            "modified": modified > 0,
            "modified_positions": modified,
            "skipped_worse": skipped_worse,
            "new_stop_price": float(snapped),
        }

    def close(self) -> None:
        return


YAHOO_FUTURES_MAP = {
    "ES": "ES=F",
    "MES": "ES=F",
    "NQ": "NQ=F",
    "MNQ": "NQ=F",
    "RTY": "RTY=F",
    "M2K": "RTY=F",
    "YM": "YM=F",
    "MYM": "YM=F",
    "CL": "CL=F",
    "MCL": "CL=F",
    "GC": "GC=F",
    "MGC": "GC=F",
    "SI": "SI=F",
}


class NinjaTraderOIFBrokerClient:
    # One-way file drop: the client cannot ask NinjaTrader for real positions,
    # so startup checks must treat its state as unknown, not as flat.
    position_feedback = False

    def __init__(self, credentials: dict[str, Any]) -> None:
        account_name = str(credentials.get("account_name", "")).strip()
        incoming_dir_raw = str(credentials.get("incoming_dir", "")).strip()
        if not account_name:
            raise BrokerApiError("NinjaTrader OIF requires account_name in credentials.")
        if not incoming_dir_raw:
            raise BrokerApiError("NinjaTrader OIF requires incoming_dir in credentials.")

        self._account_name = account_name
        self._incoming_dir = Path(incoming_dir_raw).expanduser()
        self._incoming_dir.mkdir(parents=True, exist_ok=True)
        self._symbol_override = str(credentials.get("price_symbol_override", "")).strip()
        # OIF is a one-way file drop (no broker feedback), so the client keeps
        # its own book of the orders it sent. This is what lets a copy be
        # closed or re-stopped while the bot is running.
        self._book_lock = RLock()
        self._positions: dict[str, dict[str, Any]] = {}
        self._stop_orders: dict[str, dict[str, Any]] = {}
        # NinjaTrader OIF has no balance feed. The user can give the account
        # balance in the login so risk sizing works; without it orders are
        # skipped instead of guessing a size.
        raw_balance = credentials.get("account_balance", credentials.get("starting_balance", 0.0))
        try:
            balance = float(raw_balance or 0.0)
        except (TypeError, ValueError):
            balance = 0.0
        self._account_balance = balance if (math.isfinite(balance) and balance > 0) else 0.0

    def list_accounts(self) -> list[dict[str, Any]]:
        row: dict[str, Any] = {"id": self._account_name, "name": self._account_name, "active": True}
        if self._account_balance > 0:
            row["accountBalance"] = self._account_balance
        return [row]

    def get_account_balance(
        self,
        *,
        account_id: str | None = None,  # noqa: ARG002
        account_spec: str | None = None,  # noqa: ARG002
    ) -> float | None:
        return self._account_balance if self._account_balance > 0 else None

    @staticmethod
    def _book_key(account: str, symbol: str) -> str:
        return f"{str(account).strip().lower()}|{str(symbol).strip().upper()}"

    @staticmethod
    def _snap_stop(symbol: str, price: float) -> float:
        tick = 0.0
        try:
            from bot.engine import _symbol_meta
            tick, _value = _symbol_meta(symbol)
        except Exception:  # noqa: BLE001
            tick = 0.0
        tick = float(tick or 0.0)
        if tick <= 0:
            return round(float(price), 4)
        return round(round(float(price) / tick) * tick, 8)

    def _write_oif(self, line: str) -> Path:
        filename = f"oif_{datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')}_{uuid.uuid4().hex[:6]}.txt"
        filepath = self._incoming_dir / filename
        try:
            self._incoming_dir.mkdir(parents=True, exist_ok=True)
            filepath.write_text(line, encoding="utf-8")
        except OSError as exc:
            raise BrokerApiError(
                f"NinjaTrader could not write OIF file to {self._incoming_dir}: {exc}"
            ) from exc
        return filepath

    def get_open_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any] | None:
        if not symbol:
            return None
        account = str(account_id or self._account_name)
        with self._book_lock:
            pos = self._positions.get(self._book_key(account, symbol))
            return dict(pos) if pos and float(pos.get("qty", 0.0)) > 0 else None

    def _cancel_stop_order(self, account: str, symbol: str) -> None:
        key = self._book_key(account, symbol)
        with self._book_lock:
            stop = self._stop_orders.pop(key, None)
        if not stop:
            return
        last_error: Exception | None = None
        for _attempt in range(2):
            try:
                self._write_oif(f"CANCEL;{stop['order_id']};{stop['symbol']}")
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        with self._book_lock:
            self._stop_orders[key] = stop
        raise BrokerApiError(
            f"NinjaTrader could not cancel stop order {stop.get('order_id')}: {last_error}"
        ) from last_error

    def contract_spec(self, symbol: str, price: float = 0.0) -> dict[str, float]:
        return _cme_spec(symbol)

    def quantity_for_risk(self, symbol: str, entry_price: float, stop_price: float,
                          risk_amount: float, fallback_quantity: float) -> float:
        return size_for_risk(risk_amount, entry_price, stop_price, _cme_spec(symbol))

    def _yahoo_symbol_for_instrument(self, instrument: str) -> str:
        if self._symbol_override:
            return self._symbol_override
        # Example NinjaTrader symbols: "NQ 06-26", "MES 09-26", "AAPL"
        root = instrument.split(" ")[0].upper()
        return YAHOO_FUTURES_MAP.get(root, root)

    def get_last_price(self, symbol: str) -> float:
        yahoo_symbol = self._yahoo_symbol_for_instrument(symbol)
        response = requests.get(
            "https://query1.finance.yahoo.com/v7/finance/quote",
            params={"symbols": yahoo_symbol},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        quote_list = data.get("quoteResponse", {}).get("result", [])
        if not quote_list:
            raise BrokerApiError(f"Could not retrieve quote for {yahoo_symbol}.")
        quote = quote_list[0]
        for key in ("regularMarketPrice", "bid", "ask"):
            value = quote.get(key)
            if value is not None:
                return float(value)
        raise BrokerApiError(f"No usable price returned for {yahoo_symbol}.")

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        del take_profit_price
        account = str(account_spec or account_id or self._account_name).strip()
        action = "BUY" if side.lower() == "buy" else "SELL"
        qty = int(quantity + 1e-9)
        if qty < 1:
            raise BrokerApiError(f"Size {quantity} is below 1 contract of {symbol}.")
        order_id = f"OIF_{uuid.uuid4().hex[:12].upper()}"
        oif_line = f"PLACE;{account};{symbol};{action};{qty};MARKET;0;0;DAY;;{order_id};;"
        filepath = self._write_oif(oif_line)
        # Update the local book (one net position per account/symbol).
        key = self._book_key(account, symbol)
        with self._book_lock:
            pos = self._positions.get(key)
            signed = qty if action == "BUY" else -qty
            if pos:
                net = (float(pos.get("qty", 0.0)) if pos.get("side") == "buy" else -float(pos.get("qty", 0.0))) + signed
            else:
                net = signed
            if abs(net) <= 1e-9:
                self._positions.pop(key, None)
            else:
                self._positions[key] = {"qty": abs(net), "side": "buy" if net > 0 else "sell"}
        result: dict[str, Any] = {"order": "queued", "oif_file": str(filepath), "order_id": order_id,
                                 "quantity": qty}
        if stop_loss_price is not None and float(stop_loss_price) > 0:
            try:
                stop = self._place_stop(account=account, symbol=symbol, entry_action=action,
                                        qty=qty, stop_price=float(stop_loss_price))
                result["stop_order_id"] = stop["order_id"]
            except Exception as exc:  # noqa: BLE001
                # No unprotected entry: send an opposite market order at once.
                close_action = "SELL" if action == "BUY" else "BUY"
                close_id = f"OIF_{uuid.uuid4().hex[:12].upper()}"
                try:
                    self._write_oif(f"PLACE;{account};{symbol};{close_action};{qty};MARKET;0;0;DAY;;{close_id};;")
                    with self._book_lock:
                        self._positions.pop(key, None)
                    tail = "position was closed"
                except Exception:  # noqa: BLE001
                    tail = "COULD NOT CLOSE - check this account now"
                raise BrokerApiError(f"NinjaTrader stop order failed ({exc}); {tail}.") from exc
        return result

    def _place_stop(self, *, account: str, symbol: str, entry_action: str, qty: int,
                    stop_price: float) -> dict[str, Any]:
        self._cancel_stop_order(account, symbol)
        stop_action = "SELL" if entry_action == "BUY" else "BUY"
        snapped = self._snap_stop(symbol, stop_price)
        order_id = f"OIF_{uuid.uuid4().hex[:12].upper()}"
        line = f"PLACE;{account};{symbol};{stop_action};{qty};STOPMARKET;0;{snapped:g};DAY;;{order_id};;"
        self._write_oif(line)
        tracked = {"order_id": order_id, "stop_price": snapped, "qty": qty,
                   "action": stop_action, "account": account, "symbol": symbol}
        with self._book_lock:
            self._stop_orders[self._book_key(account, symbol)] = tracked
        return tracked

    def modify_position_stop_loss(
        self,
        *,
        account_id: str | None,
        symbol: str,
        side: int,
        new_stop_price: float,
    ) -> dict[str, Any]:
        """Move the working OIF stop order with a CHANGE command."""
        if not new_stop_price or new_stop_price <= 0:
            return {"modified": False, "reason": "invalid_price"}
        account = str(account_id or self._account_name).strip()
        key = self._book_key(account, symbol)
        with self._book_lock:
            tracked = dict(self._stop_orders.get(key) or {})
        if not tracked:
            return {"modified": False, "reason": "no_stop_order"}
        snapped = self._snap_stop(symbol, float(new_stop_price))
        old = float(tracked.get("stop_price") or 0.0)
        if side > 0 and snapped <= old:
            return {"modified": False, "reason": "not_tighter", "skipped_worse": True}
        if side < 0 and snapped >= old:
            return {"modified": False, "reason": "not_tighter", "skipped_worse": True}
        try:
            price = float(self.get_last_price(symbol))
        except Exception:  # noqa: BLE001
            price = 0.0
        if price > 0:
            if side > 0 and snapped >= price:
                return {"modified": False, "reason": "stop_above_market_long"}
            if side < 0 and snapped <= price:
                return {"modified": False, "reason": "stop_below_market_short"}
        qty = int(tracked.get("qty") or 1)
        # CHANGE;<OrderId>;<Instrument>;<Qty>;<OrderType>;<Limit>;<Stop>;<TIF>;<OCO>;<Strategy>;<Params>
        line = f"CHANGE;{tracked['order_id']};{symbol};{qty};STOPMARKET;0;{snapped:g};DAY;;;"
        filepath = self._write_oif(line)
        tracked["stop_price"] = snapped
        with self._book_lock:
            self._stop_orders[key] = tracked
        return {"modified": True, "order_id": tracked["order_id"], "oif_file": str(filepath),
                "new_stop_price": snapped}

    def close_symbol_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str,
        quantity: float | None = None,
    ) -> dict[str, Any]:
        account = str(account_id or self._account_name).strip()
        with self._book_lock:
            pos = self._positions.get(self._book_key(account, symbol))
            old_stop = dict(self._stop_orders.get(self._book_key(account, symbol)) or {})
        if not pos or float(pos.get("qty", 0.0)) <= 0:
            self._cancel_stop_order(account, symbol)
            return {"closed": False, "already_flat": True}
        qty = int(pos["qty"] + 1e-9)
        if quantity is not None and float(quantity) > 0:
            qty = max(1, min(qty, int(float(quantity) + 1e-9)))
        remaining = float(pos["qty"]) - qty
        key = self._book_key(account, symbol)
        action = "SELL" if pos.get("side") == "buy" else "BUY"
        order_id = f"OIF_{uuid.uuid4().hex[:12].upper()}"
        # Write the close order BEFORE cancelling the stop. If the folder write
        # fails, the original stop is still working and the book is unchanged.
        filepath = self._write_oif(f"PLACE;{account};{symbol};{action};{qty};MARKET;0;0;DAY;;{order_id};;")
        with self._book_lock:
            if remaining <= 1e-9:
                self._positions.pop(key, None)
            else:
                self._positions[key] = {**pos, "qty": remaining}
            has_stop = key in self._stop_orders
        result: dict[str, Any] = {"closed": True, "oif_file": str(filepath), "order_id": order_id, "qty": qty}
        if has_stop:
            try:
                self._cancel_stop_order(account, symbol)
            except Exception as exc:  # noqa: BLE001
                # The close order is already queued. Do not let the engine think
                # the stop cancel succeeded; the next close call retries it.
                raise BrokerApiError(
                    f"NinjaTrader close order was queued but stop cancel failed: {exc}"
                ) from exc
        if remaining > 1e-9 and old_stop.get("stop_price"):
            # Keep the rest of the position protected: re-arm the stop for the smaller size.
            try:
                entry_action = "BUY" if pos.get("side") == "buy" else "SELL"
                stop = self._place_stop(account=account, symbol=symbol, entry_action=entry_action,
                                        qty=int(math.ceil(remaining - 1e-9)), stop_price=float(old_stop["stop_price"]))
                result["stop_order_id"] = stop["order_id"]
            except Exception as exc:  # noqa: BLE001
                result["stop_error"] = str(exc)
        return result

    def close(self) -> None:
        return


# ======================================================================
# Crypto paper broker — 24/7 trading priced via Binance public REST API.
#
# Crypto exchanges trade 24/7, Binance's public market-data endpoints are
# unauthenticated, and many regulated futures brokers cannot execute crypto.
# This client uses real Binance prices and simulates fills locally so the
# bot can run on BTC/ETH/SOL etc. at any time without exchange credentials.
# ======================================================================
from threading import RLock

from bot.instruments import binance_symbol_for, find_instrument


_BINANCE_HOSTS = (
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://data-api.binance.vision",
)


def _binance_last_price(symbol: str) -> float:
    """Hit Binance public ticker (no auth) with host fallback."""
    binance_symbol = binance_symbol_for(symbol) or symbol.upper()
    last_error: Exception | None = None
    for host in _BINANCE_HOSTS:
        try:
            response = requests.get(
                f"{host}/api/v3/ticker/price",
                params={"symbol": binance_symbol},
                timeout=8,
            )
            response.raise_for_status()
            payload = response.json()
            price = payload.get("price")
            if price is not None:
                return float(price)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
    raise BrokerApiError(
        f"Could not retrieve Binance price for {binance_symbol}: {last_error}"
    )


class CryptoPaperBrokerClient:
    """24/7 paper-trading broker for crypto markets.

    Credentials (all optional):
        starting_balance: float, default 10_000.0 USDT
        account_name:     str,   default 'PAPER-CRYPTO'
    """

    _state_lock = RLock()
    # Class-level account state survives short-lived client recreations
    # within a single process.
    _accounts: dict[str, dict[str, Any]] = {}
    _positions: dict[tuple[str, str], dict[str, Any]] = {}

    def __init__(self, credentials: dict[str, Any]) -> None:
        try:
            starting_balance = float(credentials.get("starting_balance", 10_000.0) or 10_000.0)
        except (TypeError, ValueError):
            starting_balance = 10_000.0
        account_name = str(credentials.get("account_name", "PAPER-CRYPTO")).strip() or "PAPER-CRYPTO"
        self._account_name = account_name

        with CryptoPaperBrokerClient._state_lock:
            if account_name not in CryptoPaperBrokerClient._accounts:
                CryptoPaperBrokerClient._accounts[account_name] = {
                    "id": account_name,
                    "name": account_name,
                    "accountBalance": starting_balance,
                    "active": True,
                }

    # ---- discovery -----------------------------------------------------
    def list_accounts(self) -> list[dict[str, Any]]:
        with CryptoPaperBrokerClient._state_lock:
            return [dict(CryptoPaperBrokerClient._accounts[self._account_name])]

    def get_account_balance(
        self,
        *,
        account_id: str | None = None,
        account_spec: str | None = None,
    ) -> float | None:
        with CryptoPaperBrokerClient._state_lock:
            account = CryptoPaperBrokerClient._accounts.get(self._account_name)
            if account is None:
                return None
            return float(account.get("accountBalance", 0.0))

    # ---- pricing -------------------------------------------------------
    def get_last_price(self, symbol: str) -> float:
        return _binance_last_price(symbol)

    def contract_spec(self, symbol: str, price: float = 0.0) -> dict[str, float]:
        return {"value_per_point": 1.0, "step": 0.00001, "min": 0.00001, "max": 0.0}

    def quantity_for_risk(
        self,
        symbol: str,
        last_price: float,
        stop_price: float,
        risk_amount: float,
        base_quantity: float,  # noqa: ARG002
    ) -> float:
        return size_for_risk(risk_amount, last_price, stop_price, self.contract_spec(symbol))

    # ---- positions -----------------------------------------------------
    def _position_key(self, symbol: str) -> tuple[str, str]:
        return (self._account_name, symbol.upper())

    def get_open_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any] | None:
        if symbol is None:
            return None
        with CryptoPaperBrokerClient._state_lock:
            pos = CryptoPaperBrokerClient._positions.get(self._position_key(symbol))
            if not pos:
                return None
            if float(pos.get("qty", 0.0)) <= 0:
                return None
            return dict(pos)

    def close_symbol_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str,
        quantity: float | None = None,
    ) -> dict[str, Any]:
        with CryptoPaperBrokerClient._state_lock:
            key = self._position_key(symbol)
            pos = CryptoPaperBrokerClient._positions.get(key)
            if not pos or float(pos.get("qty", 0.0)) <= 0:
                return {"status": "flat"}
            try:
                last = _binance_last_price(symbol)
            except BrokerApiError:
                last = float(pos.get("entry_price", 0.0))
            side = pos.get("side", "buy")
            qty = float(pos.get("qty", 0.0))
            entry = float(pos.get("entry_price", last))
            close_qty = qty
            if quantity is not None:
                try:
                    req = float(quantity)
                except (TypeError, ValueError):
                    req = 0.0
                if req > 0:
                    close_qty = min(qty, req)
            pnl = (last - entry) * close_qty if side == "buy" else (entry - last) * close_qty
            account = CryptoPaperBrokerClient._accounts.get(self._account_name)
            if account is not None:
                account["accountBalance"] = float(account.get("accountBalance", 0.0)) + pnl
            if close_qty >= qty - 1e-12:
                CryptoPaperBrokerClient._positions.pop(key, None)
                return {"status": "closed", "realized_pnl": pnl, "exit_price": last, "closed_qty": qty}
            pos["qty"] = qty - close_qty
            return {"status": "partial", "realized_pnl": pnl, "exit_price": last,
                    "closed_qty": close_qty, "remaining_qty": qty - close_qty}

    def close_partial_position(
        self,
        *,
        account_id: str | None = None,
        symbol: str,
        quantity: float,
    ) -> dict[str, Any]:
        """Close only part of the crypto paper position (partial profit exits)."""
        return self.close_symbol_position(account_id=account_id, symbol=symbol, quantity=quantity)

    def close_opposite_positions(
        self,
        *,
        account_id: str | None = None,
        symbol: str,
        desired_side: str,
    ) -> None:
        with CryptoPaperBrokerClient._state_lock:
            key = self._position_key(symbol)
            pos = CryptoPaperBrokerClient._positions.get(key)
            if not pos:
                return
            existing_side = str(pos.get("side", "")).lower()
            if existing_side and existing_side != desired_side.lower():
                self.close_symbol_position(account_id=account_id, symbol=symbol)

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        del stop_loss_price, take_profit_price  # paper broker emulates via engine.
        normalized_side = "buy" if side.lower() in {"buy", "long"} else "sell"
        qty = max(0.0, float(quantity))
        if qty <= 0:
            raise BrokerApiError("Quantity must be > 0.")
        last = _binance_last_price(symbol)
        with CryptoPaperBrokerClient._state_lock:
            key = self._position_key(symbol)
            existing = CryptoPaperBrokerClient._positions.get(key)
            if existing and str(existing.get("side", "")).lower() != normalized_side:
                self.close_symbol_position(account_id=account_id, symbol=symbol)
                existing = None
            new_qty = qty if existing is None else float(existing.get("qty", 0.0)) + qty
            new_entry = last if existing is None else float(existing.get("entry_price", last))
            CryptoPaperBrokerClient._positions[key] = {
                "side": normalized_side,
                "qty": new_qty,
                "entry_price": new_entry,
                "symbol": symbol.upper(),
            }
        return {
            "order": "filled",
            "side": normalized_side,
            "qty": qty,
            "fill_price": last,
            "symbol": symbol.upper(),
            "broker": "crypto_paper",
        }

    def close(self) -> None:
        return

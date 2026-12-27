"""Stock & options brokers for the investing feature: Robinhood and Webull.

Robinhood uses the unofficial ``robin-stocks`` library (session login, MFA/TOTP).
Webull uses its official OpenAPI directly over REST with HMAC-SHA256 request signing
(no SDK dependency, so it does not pin cryptography).

Both clients expose the same small interface used by ``bot.stock_invest``:
    account_summary(), buy_stock_amount(), buy_stock_shares(), option_order()

Live credentials are verified before they are saved. ``mode="dry"`` returns a
DryBroker that never logs in and never sends an order.
"""
from __future__ import annotations

import base64
import builtins
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import urllib.parse
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any

import requests

log = logging.getLogger(__name__)

WEBULL_PROD_HOST = "api.webull.com"
WEBULL_SANDBOX_HOST = "api.sandbox.webull.com"
RH_SESSION_DIR = os.getenv("ROBINHOOD_SESSION_DIR", "data/robinhood_sessions")
DEFAULT_DRY_CASH = 10_000.0
_MIN_ORDER_DOLLARS = 1.0

_RH_LOCK = threading.RLock()


class StockBrokerError(Exception):
    """User-facing stock/options broker error."""


# ─────────────────────────────── credential parsing ───────────────────────────────

def canonical_stock_broker(name: str) -> str:
    raw = str(name or "").strip().lower()
    if raw in {"robinhood", "robin_hood", "robin-hood", "rh"}:
        return "robinhood"
    if raw in {"webull", "web_ull", "web-ull", "wb"}:
        return "webull"
    return ""


def _split_flags(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    positional: list[str] = []
    flags: dict[str, str] = {}
    for tok in tokens:
        if "=" in tok and not tok.startswith("="):
            key, _, val = tok.partition("=")
            flags[key.strip().lower()] = val.strip()
        else:
            positional.append(tok)
    return positional, flags


def _mode_from_tokens(positional: list[str], flags: dict[str, str]) -> tuple[str, list[str]]:
    mode = str(flags.get("mode", "")).strip().lower()
    kept: list[str] = []
    for tok in positional:
        if tok.strip().lower() in {"live", "dry", "dryrun", "dry-run", "paper"}:
            mode = "dry" if tok.strip().lower() != "live" else "live"
        else:
            kept.append(tok)
    return (mode or "live"), kept


def parse_stock_creds(broker: str, args: list[str]) -> dict:
    """Parse ``/setcreds robinhood|webull ...`` arguments into a creds dict."""
    b = canonical_stock_broker(broker)
    if not b:
        raise StockBrokerError("Unknown stock broker. Use robinhood or webull.")
    positional, flags = _split_flags([str(a) for a in args])
    mode, positional = _mode_from_tokens(positional, flags)

    if b == "robinhood":
        if mode == "dry" and not positional and not flags.get("username") and not flags.get("email"):
            creds: dict[str, Any] = {"mode": "dry"}
        else:
            username = flags.get("username") or flags.get("email") or (positional[0] if positional else "")
            password = flags.get("password") or (positional[1] if len(positional) > 1 else "")
            if mode == "dry" and (not username or not password):
                # /setcreds robinhood dry [cash=5000]
                creds = {"mode": "dry", "username": username, "password": password}
            else:
                if not username or not password:
                    raise StockBrokerError(
                        "Usage: /setcreds robinhood <email> <password> [mfa_secret|6-digit_code|-] "
                        "[live|dry] [account=...] [cash=...]"
                    )
                third = flags.get("mfa") or flags.get("code") or (positional[2] if len(positional) > 2 else "")
                secret = flags.get("mfa_secret") or ""
                code = flags.get("mfa_code") or ""
                if third and third != "-":
                    clean = third.replace(" ", "")
                    if re.fullmatch(r"\d{6}", clean):
                        code = clean
                    else:
                        secret = clean.upper()
                creds = {
                    "mode": mode,
                    "username": username,
                    "password": password,
                    "mfa_secret": secret,
                    "mfa_code": code,
                }
            account = flags.get("account") or flags.get("account_number") or (positional[3] if len(positional) > 3 else "")
            if account:
                creds["account_number"] = account
        creds["dry_cash"] = _safe_float(flags.get("cash") or flags.get("dry_cash"), DEFAULT_DRY_CASH)
        creds["mode"] = mode
        return creds

    # Webull
    app_key = flags.get("app_key") or flags.get("key") or (positional[0] if positional else "")
    app_secret = flags.get("app_secret") or flags.get("secret") or (positional[1] if len(positional) > 1 else "")
    if mode == "dry" and not app_key and not app_secret:
        creds = {"mode": "dry"}
    else:
        if not app_key or not app_secret:
            raise StockBrokerError(
                "Usage: /setcreds webull <app_key> <app_secret> [access_token|-] [live|dry] "
                "[account=...] [host=...] [cash=...]"
            )
        access_token = flags.get("access_token") or flags.get("token") or ""
        if not access_token and len(positional) > 2:
            access_token = positional[2]
        if access_token == "-":
            access_token = ""
        account = flags.get("account") or flags.get("account_id") or (positional[3] if len(positional) > 3 else "")
        creds = {
            "mode": mode,
            "app_key": app_key,
            "app_secret": app_secret,
            "access_token": access_token,
            "account_id": account,
            "host": flags.get("host") or "",
        }
    creds["dry_cash"] = _safe_float(flags.get("cash") or flags.get("dry_cash"), DEFAULT_DRY_CASH)
    creds["mode"] = mode
    return creds


def stock_creds_hint(broker: str, creds: dict[str, Any] | None) -> str:
    """Short status label for a linked stock account. Never shows passwords or secrets."""
    data = creds if isinstance(creds, dict) else {}
    if str(data.get("mode") or "live").lower() == "dry":
        cash = _safe_float(data.get("dry_cash"), DEFAULT_DRY_CASH)
        return f"DRY RUN · simulated ${cash:,.2f}"
    b = canonical_stock_broker(broker)
    if b == "robinhood":
        user = str(data.get("username") or "").strip()
        if "@" in user:
            local, _, domain = user.partition("@")
            return f"LIVE · {local[:2]}***@{domain}"
        return f"LIVE · {user[:2]}***" if user else "LIVE"
    if b == "webull":
        key = str(data.get("app_key") or "").strip()
        acct = str(data.get("account_id") or "").strip()
        bits = ["LIVE"]
        if key:
            bits.append(f"key {key[:4]}***" if len(key) > 6 else "key linked")
        if acct:
            bits.append(f"account {acct[:4]}***" if len(acct) > 6 else f"account {acct}")
        return " · ".join(bits)
    return "LIVE"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return float(default)
        out = float(str(value).replace(",", "").replace("$", "").strip())
        return out if math.isfinite(out) else float(default)
    except (TypeError, ValueError):
        return float(default)


# ─────────────────────────────── Webull OpenAPI signing ───────────────────────────────

def generate_webull_signature(
    path: str,
    query_params: dict[str, Any] | None,
    body_string: str | None,
    app_key: str,
    app_secret: str,
    host: str,
    timestamp: str,
    nonce: str,
) -> str:
    """Webull OpenAPI v3 signature: base64(HMAC-SHA256(app_secret + '&', urlencode(str3)))."""
    signing_headers = {
        "x-app-key": app_key,
        "x-timestamp": timestamp,
        "x-signature-algorithm": "HMAC-SHA256",
        "x-signature-version": "1.0",
        "x-signature-nonce": nonce,
        "host": host,
    }
    all_params: dict[str, str] = {}
    for key, value in (query_params or {}).items():
        if value is None:
            continue
        all_params[str(key)] = str(value)
    all_params.update(signing_headers)
    str1 = "&".join(f"{k}={all_params[k]}" for k in sorted(all_params.keys()))
    if body_string:
        str2 = hashlib.sha256(body_string.encode("utf-8")).hexdigest().upper()
        str3 = f"{path}&{str1}&{str2}"
    else:
        str3 = f"{path}&{str1}"
    encoded = urllib.parse.quote(str3, safe="")
    key = f"{app_secret}&"
    digest = hmac.new(key.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _order_id(res: Any) -> str:
    if isinstance(res, dict):
        for key in ("order_id", "orderId", "id", "client_order_id", "clientOrderId"):
            val = res.get(key)
            if val:
                return str(val)
    if isinstance(res, list) and res:
        return _order_id(res[0])
    return ""


def _order_status(res: Any) -> str:
    if isinstance(res, dict):
        for key in ("status", "state", "order_status", "orderStatus"):
            val = res.get(key)
            if val:
                return str(val)
        if res.get("dry_run"):
            return "dry_run"
        if res.get("order_id") or res.get("orderId") or res.get("id"):
            return "submitted"
    if isinstance(res, list) and res:
        return _order_status(res[0])
    return "submitted" if res else "unknown"


def _check_broker_error(res: Any, broker: str, action: str) -> Any:
    """Turn broker error payloads into StockBrokerError instead of fake success."""
    if res is None:
        raise StockBrokerError(f"{broker} returned no response for {action}.")
    if isinstance(res, list) and not res:
        raise StockBrokerError(f"{broker} returned an empty response for {action}.")
    if isinstance(res, dict):
        detail = res.get("detail") or res.get("error") or res.get("message")
        has_order = any(res.get(k) for k in ("id", "order_id", "orderId", "client_order_id", "orderIdStr"))
        if detail and not has_order:
            raise StockBrokerError(f"{broker} {action} failed: {str(detail)[:300]}")
        if res.get("errors") and not has_order:
            raise StockBrokerError(f"{broker} {action} failed: {str(res.get('errors'))[:300]}")
    return res


class WebullBroker:
    broker = "webull"
    mode = "live"

    def __init__(self, creds: dict[str, Any], user_id: int | None = None) -> None:
        self.app_key = str(creds.get("app_key") or "").strip()
        self.app_secret = str(creds.get("app_secret") or "").strip()
        self.access_token = str(creds.get("access_token") or "").strip()
        host = str(creds.get("host") or WEBULL_PROD_HOST).strip().lower()
        if host in {"sandbox", "test", "api.sandbox.webull.com"}:
            host = WEBULL_SANDBOX_HOST
        elif host.startswith("https://") or host.startswith("http://"):
            host = urllib.parse.urlparse(host).netloc
        self.host = host or WEBULL_PROD_HOST
        self.base = f"https://{self.host}"
        self.account_id = str(creds.get("account_id") or "").strip()
        self.user_id = user_id

    def _signed_request(self, method: str, path: str, params: dict[str, Any] | None = None,
                        body: dict[str, Any] | None = None) -> Any:
        if not self.app_key or not self.app_secret:
            raise StockBrokerError("Webull app_key and app_secret are required.")
        clean_params = {str(k): str(v) for k, v in (params or {}).items() if v is not None}
        body_str = json.dumps(body, ensure_ascii=False, separators=(",", ":")) if body is not None else None
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        nonce = uuid.uuid4().hex
        signature = generate_webull_signature(
            path, clean_params, body_str, self.app_key, self.app_secret, self.host, timestamp, nonce,
        )
        headers = {
            "Accept": "application/json",
            "x-app-key": self.app_key,
            "x-timestamp": timestamp,
            "x-signature": signature,
            "x-signature-algorithm": "HMAC-SHA256",
            "x-signature-version": "1.0",
            "x-signature-nonce": nonce,
            "x-version": "v3",
        }
        if self.access_token:
            headers["x-access-token"] = self.access_token
        url = f"{self.base}{path}"
        try:
            if method.upper() == "GET":
                resp = requests.get(url, headers=headers, params=clean_params or None, timeout=18)
            else:
                headers["Content-Type"] = "application/json"
                resp = requests.post(url, headers=headers, data=body_str or "{}", timeout=18)
        except requests.RequestException as exc:
            raise StockBrokerError(f"Webull network error: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            msg = ""
            try:
                data = resp.json()
                if isinstance(data, dict):
                    msg = str(data.get("message") or data.get("detail") or data.get("error") or data)[:300]
                else:
                    msg = str(data)[:300]
            except Exception:  # noqa: BLE001
                msg = (resp.text or "")[:300]
            hint = ""
            if resp.status_code in (401, 403):
                hint = " (check app key/secret and x-access-token if 2FA is enabled)"
            raise StockBrokerError(f"Webull HTTP {resp.status_code}{hint}: {msg}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise StockBrokerError("Webull returned a non-JSON response.") from exc
        if isinstance(data, dict):
            code = data.get("code")
            if code not in (None, "", 0, "0", 200, "200") and (data.get("message") or data.get("msg")):
                raise StockBrokerError(f"Webull error {code}: {str(data.get('message') or data.get('msg'))[:300]}")
        return data

    def _ensure_account_id(self) -> str:
        if self.account_id:
            return self.account_id
        data = self._signed_request("GET", "/trading/accounts/list")
        rows: list[dict] = []
        if isinstance(data, list):
            rows = [r for r in data if isinstance(r, dict)]
        elif isinstance(data, dict):
            blob = data.get("accounts") or data.get("data") or data.get("list")
            if isinstance(blob, list):
                rows = [r for r in blob if isinstance(r, dict)]
            elif data.get("account_id"):
                rows = [data]
        if not rows:
            raise StockBrokerError("Webull returned no accounts for these API credentials.")
        pick = next(
            (r for r in rows if "MARGIN" in str(r.get("account_type") or r.get("account_class") or "").upper()
             or r.get("option_level") or r.get("options_level")),
            rows[0],
        )
        acct = str(pick.get("account_id") or pick.get("accountId") or pick.get("id") or "").strip()
        if not acct:
            raise StockBrokerError("Webull account list has no account_id.")
        self.account_id = acct
        return acct

    def _positions(self) -> list[dict[str, Any]]:
        acct = self._ensure_account_id()
        data = self._signed_request("GET", "/trading/assets/positions/list", params={"account_id": acct})
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("positions") or data.get("data") or data.get("list") or []
        else:
            rows = []
        out: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            itype = str(row.get("instrument_type") or "EQUITY").upper()
            legs = row.get("legs") or []
            leg = legs[0] if isinstance(legs, list) and legs and isinstance(legs[0], dict) else {}
            symbol = str(leg.get("symbol") or row.get("symbol") or "").upper()
            if not symbol:
                continue
            qty = _safe_float(row.get("quantity"))
            price = _safe_float(row.get("last_price") or row.get("price"))
            avg = _safe_float(row.get("cost_price") or row.get("average_cost"))
            upl = _safe_float(row.get("unrealized_profit_loss"))
            mult = 100.0 if itype == "OPTION" else 1.0
            pos: dict[str, Any] = {
                "symbol": symbol,
                "quantity": qty,
                "price": price,
                "avg_cost": avg,
                "market_value": qty * price * mult if qty else 0.0,
                "unrealized_pl": upl,
                "instrument_type": "OPTION" if itype == "OPTION" else "EQUITY",
                "name": str(row.get("name") or symbol),
            }
            if itype == "OPTION":
                pos.update({
                    "expiry": str(leg.get("option_expire_date") or ""),
                    "strike": _safe_float(leg.get("option_exercise_price")),
                    "option_type": str(leg.get("option_type") or "").lower(),
                })
            out.append(pos)
        return out

    def account_summary(self) -> dict[str, Any]:
        acct = self._ensure_account_id()
        bal = self._signed_request("GET", "/trading/assets/balances/get", params={"account_id": acct})
        bal = bal if isinstance(bal, dict) else {}
        assets = bal.get("account_currency_assets") or []
        usd: dict[str, Any] = {}
        if isinstance(assets, list):
            for row in assets:
                if isinstance(row, dict) and str(row.get("currency") or "").upper() == "USD":
                    usd = row
                    break
            if not usd and assets and isinstance(assets[0], dict):
                usd = assets[0]
        cash = _safe_float(bal.get("total_cash_balance"))
        if not cash:
            cash = _safe_float(usd.get("cash_balance"))
        buying_power = _safe_float(usd.get("buying_power")) or cash
        option_bp = _safe_float(usd.get("option_buying_power")) or buying_power
        equity = _safe_float(bal.get("total_net_liquidation_value")) or _safe_float(usd.get("net_liquidation_value"))
        positions: list[dict[str, Any]] = []
        positions_error = ""
        try:
            positions = self._positions()
        except Exception as exc:  # noqa: BLE001 - balance should still show
            positions_error = str(exc)
        if not equity:
            equity = cash + sum(_safe_float(p.get("market_value")) for p in positions if p.get("instrument_type") == "EQUITY")
        return {
            "broker": "webull",
            "mode": "live",
            "account_id": acct,
            "cash": cash,
            "buying_power": buying_power,
            "option_buying_power": option_bp,
            "equity": equity,
            "positions": positions,
            "positions_error": positions_error,
        }

    @staticmethod
    def _fmt_qty(qty: float) -> str:
        q = math.floor(float(qty) * 10000 + 1e-9) / 10000
        return f"{q:.4f}".rstrip("0").rstrip(".") or "0"

    def buy_stock_shares(self, symbol: str, quantity: float, price: float | None = None) -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        qty = float(quantity)
        if not sym or qty <= 0:
            raise StockBrokerError("Invalid Webull stock order quantity.")
        acct = self._ensure_account_id()
        order = {
            "client_order_id": uuid.uuid4().hex[:32],
            "combo_type": "NORMAL",
            "symbol": sym,
            "instrument_type": "EQUITY",
            "market": "US",
            "order_type": "MARKET",
            "quantity": self._fmt_qty(qty),
            "side": "BUY",
            "time_in_force": "DAY",
            "support_trading_session": "CORE",
            "entrust_type": "QTY",
        }
        res = self._signed_request("POST", "/trading/orders/place",
                                   body={"account_id": acct, "new_orders": [order]})
        return self._normalize_order(res, sym, qty, price)

    def buy_stock_amount(self, symbol: str, dollars: float, price: float | None = None) -> dict[str, Any]:
        px = float(price) if price else _quote_price(symbol)
        if not (px > 0):
            raise StockBrokerError(f"No live quote for {symbol}.")
        dollars_f = float(dollars)
        qty = math.floor((dollars_f / px) * 10000 + 1e-9) / 10000
        if qty <= 0 or qty * px < _MIN_ORDER_DOLLARS:
            raise StockBrokerError(f"${dollars_f:.2f} is too small for one Webull share fraction of {symbol}.")
        out = self.buy_stock_shares(symbol, qty, price=px)
        out["amount"] = qty * px
        out["estimated_price"] = px
        return out

    def option_order(self, symbol: str, expiry: str, strike: float, option_type: str,
                     quantity: int, limit_price: float, side: str = "buy") -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        opt_type = str(option_type).strip().upper()
        if opt_type not in {"CALL", "PUT"}:
            raise StockBrokerError("Option type must be CALL or PUT.")
        side_u = "BUY" if str(side).lower() == "buy" else "SELL"
        intent = "BUY_TO_OPEN" if side_u == "BUY" else "SELL_TO_CLOSE"
        qty = int(quantity)
        if qty <= 0 or not sym or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(expiry)):
            raise StockBrokerError("Invalid Webull option order.")
        if not (float(limit_price) > 0):
            raise StockBrokerError("Option limit price must be above 0.")
        acct = self._ensure_account_id()
        leg = {
            "side": side_u,
            "quantity": str(qty),
            "symbol": sym,
            "strike_price": f"{float(strike):.2f}",
            "option_expire_date": str(expiry),
            "instrument_type": "OPTION",
            "option_type": opt_type,
            "market": "US",
        }
        order = {
            "client_order_id": uuid.uuid4().hex[:32],
            "combo_type": "NORMAL",
            "order_type": "LIMIT",
            "limit_price": f"{float(limit_price):.2f}",
            "quantity": str(qty),
            "option_strategy": "SINGLE",
            "side": side_u,
            "time_in_force": "DAY",
            "entrust_type": "QTY",
            "instrument_type": "OPTION",
            "market": "US",
            "symbol": sym,
            "position_intent": intent,
            "legs": [leg],
        }
        res = self._signed_request("POST", "/trading/orders/place",
                                   body={"account_id": acct, "new_orders": [order]})
        out = self._normalize_order(res, sym, qty, limit_price)
        out.update({"option_type": opt_type.lower(), "expiry": str(expiry), "strike": float(strike),
                    "side": side_u.lower(), "limit_price": float(limit_price)})
        return out

    @staticmethod
    def _normalize_order(res: Any, symbol: str, qty: float, price: float | None) -> dict[str, Any]:
        res = _check_broker_error(res, "Webull", "order")
        if isinstance(res, dict) and not _order_id(res) and isinstance(res.get("data"), (dict, list)):
            res = res["data"]
        return {
            "order_id": _order_id(res),
            "status": _order_status(res),
            "symbol": symbol,
            "quantity": qty,
            "estimated_price": price,
            "raw": res,
        }


class RobinhoodBroker:
    broker = "robinhood"
    mode = "live"

    def __init__(self, creds: dict[str, Any], user_id: int | None = None) -> None:
        self.username = str(creds.get("username") or "").strip()
        self.password = str(creds.get("password") or "")
        self.mfa_secret = str(creds.get("mfa_secret") or "").replace(" ", "").upper()
        self.mfa_code = str(creds.get("mfa_code") or "").strip()
        self.account_number = str(creds.get("account_number") or "").strip() or None
        self.user_id = user_id
        self._logged_in = False

    def _login(self) -> None:
        if self._logged_in:
            return
        if not self.username or not self.password:
            raise StockBrokerError("Robinhood username and password are required.")
        try:
            import robin_stocks.robinhood as rh
        except ImportError as exc:
            raise StockBrokerError("robin-stocks is not installed on the server (pip install robin-stocks).") from exc
        code = self.mfa_code
        if not code and self.mfa_secret:
            try:
                import pyotp
                code = pyotp.TOTP(self.mfa_secret).now()
            except Exception as exc:  # noqa: BLE001
                raise StockBrokerError("Invalid Robinhood MFA secret (must be a base32 TOTP secret).") from exc
        try:
            os.makedirs(RH_SESSION_DIR, mode=0o700, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        pickle_name = "_" + hashlib.sha256(self.username.encode("utf-8")).hexdigest()[:16]
        orig_input = builtins.input

        def _no_input(prompt: str = "") -> str:
            raise EOFError("interactive verification is not available in Telegram")

        builtins.input = _no_input
        try:
            res = rh.login(
                username=self.username, password=self.password, mfa_code=code or None,
                store_session=True, pickle_path=RH_SESSION_DIR, pickle_name=pickle_name,
            )
        except EOFError as exc:
            raise StockBrokerError(
                "Robinhood wants an SMS/email/device verification code. Get the 6-digit code and set "
                "/setcreds robinhood <email> <password> <6-digit-code> live, or add your TOTP mfa_secret."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise StockBrokerError(f"Robinhood login failed: {type(exc).__name__}: {str(exc)[:200]}") from exc
        finally:
            builtins.input = orig_input
        if not isinstance(res, dict) or not (res.get("access_token") or "logged in" in str(res.get("detail", "")).lower()):
            raise StockBrokerError(
                "Robinhood login failed. Check email/password and the MFA secret or 6-digit code."
            )
        self._logged_in = True

    def _ensure(self) -> Any:
        self._login()
        import robin_stocks.robinhood as rh
        return rh

    def _portfolio_positions(self, rh: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        holdings = rh.account.build_holdings() or {}
        if isinstance(holdings, dict):
            for sym, info in holdings.items():
                if not isinstance(info, dict):
                    continue
                qty = _safe_float(info.get("quantity"))
                if qty == 0:
                    continue
                price = _safe_float(info.get("price"))
                avg = _safe_float(info.get("average_buy_price"))
                equity = _safe_float(info.get("equity")) or qty * price
                out.append({
                    "symbol": str(sym).upper(),
                    "quantity": qty,
                    "price": price,
                    "avg_cost": avg,
                    "market_value": equity,
                    "unrealized_pl": (price - avg) * qty if avg else 0.0,
                    "instrument_type": "EQUITY",
                    "name": str(info.get("name") or sym),
                })
        return out

    def _option_positions(self, rh: Any) -> tuple[list[dict[str, Any]], str]:
        out: list[dict[str, Any]] = []
        try:
            rows = rh.options.get_open_option_positions(account_number=self.account_number) or []
        except Exception as exc:  # noqa: BLE001
            return out, f"Robinhood options positions unavailable: {type(exc).__name__}"
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            qty = _safe_float(row.get("quantity"))
            if qty == 0:
                continue
            side = str(row.get("type") or "long").lower()
            signed_qty = -qty if side == "short" else qty
            legs = row.get("legs") or []
            leg = legs[0] if isinstance(legs, list) and legs and isinstance(legs[0], dict) else {}
            sym = str(row.get("chain_symbol") or row.get("symbol") or leg.get("chain_symbol") or "").upper()
            opt_ref = (row.get("option_id") or row.get("option") or leg.get("option")
                       or leg.get("option_id") or leg.get("instrument") or "")
            opt_ref = str(opt_ref).strip()
            if "/" in opt_ref:
                opt_ref = opt_ref.rstrip("/").rsplit("/", 1)[-1]
            opt_id = opt_ref or None
            expiry = str(row.get("expiration_date") or leg.get("expiration_date") or "")
            strike = _safe_float(row.get("strike_price") or leg.get("strike_price"))
            opt_type = str(row.get("option_type") or leg.get("option_type") or "").lower()
            if opt_id and (not expiry or not strike or not opt_type or not sym):
                try:
                    inst = rh.options.get_option_instrument_data_by_id(opt_id) or {}
                    if isinstance(inst, dict):
                        expiry = expiry or str(inst.get("expiration_date") or "")
                        strike = strike or _safe_float(inst.get("strike_price"))
                        opt_type = opt_type or str(inst.get("type") or "").lower()
                        sym = sym or str(inst.get("chain_symbol") or "").upper()
                except Exception:  # noqa: BLE001
                    pass
            mark = 0.0
            if opt_id:
                try:
                    mkt = rh.options.get_option_market_data_by_id(opt_id) or {}
                    if isinstance(mkt, dict):
                        mark = (_safe_float(mkt.get("adjusted_mark_price")) or _safe_float(mkt.get("mark_price"))
                                or _safe_float(mkt.get("last_trade_price")))
                        if not mark:
                            bid = _safe_float(mkt.get("bid_price"))
                            ask = _safe_float(mkt.get("ask_price"))
                            if bid > 0 and ask > 0:
                                mark = (bid + ask) / 2
                except Exception:  # noqa: BLE001
                    pass
            avg = _safe_float(row.get("average_price"))
            mult = 100.0
            upl = (mark - avg) * 100.0 * signed_qty if mark and avg else 0.0
            out.append({
                "symbol": sym,
                "quantity": signed_qty,
                "price": mark,
                "avg_cost": avg,
                "market_value": mark * abs(signed_qty) * mult if mark else 0.0,
                "unrealized_pl": upl,
                "instrument_type": "OPTION",
                "name": f"{sym} option",
                "expiry": expiry,
                "strike": strike,
                "option_type": opt_type,
            })
        return out, ""

    def account_summary(self) -> dict[str, Any]:
        with _RH_LOCK:
            rh = self._ensure()
            acct: dict[str, Any] = {}
            port: dict[str, Any] = {}
            try:
                acct = rh.account.load_account_profile(account_number=self.account_number) or {}
            except TypeError:
                acct = rh.account.load_account_profile() or {}
            try:
                port = rh.account.load_portfolio_profile(account_number=self.account_number) or {}
            except TypeError:
                port = rh.account.load_portfolio_profile() or {}
            if not isinstance(acct, dict):
                acct = {}
            if not isinstance(port, dict):
                port = {}
            cash = _safe_float(acct.get("cash"))
            buying_power = _safe_float(acct.get("buying_power")) or cash
            equity = _safe_float(port.get("equity")) or _safe_float(port.get("extended_hours_equity"))
            positions: list[dict[str, Any]] = []
            positions_error = ""
            try:
                positions = self._portfolio_positions(rh)
            except Exception as exc:  # noqa: BLE001
                positions_error = f"Robinhood stock positions unavailable: {type(exc).__name__}"
            opt_positions, opt_error = self._option_positions(rh)
            positions.extend(opt_positions)
            if opt_error and not positions_error:
                positions_error = opt_error
            if not equity:
                equity = cash + sum(_safe_float(p.get("market_value")) for p in positions)
            return {
                "broker": "robinhood",
                "mode": "live",
                "account_number": acct.get("account_number") or self.account_number or "",
                "cash": cash,
                "buying_power": buying_power,
                "option_buying_power": buying_power,
                "equity": equity,
                "positions": positions,
                "positions_error": positions_error,
            }

    def buy_stock_amount(self, symbol: str, dollars: float, price: float | None = None) -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        dollars_f = float(dollars)
        if dollars_f < _MIN_ORDER_DOLLARS:
            raise StockBrokerError("Robinhood fractional orders need at least $1.")
        px = float(price) if price else _quote_price(sym)
        with _RH_LOCK:
            rh = self._ensure()
            try:
                res = rh.orders.order_buy_fractional_by_price(
                    sym, round(dollars_f, 2), account_number=self.account_number,
                    timeInForce="gfd", extendedHours=False,
                )
            except Exception as exc:  # noqa: BLE001
                raise StockBrokerError(f"Robinhood order error: {type(exc).__name__}: {str(exc)[:200]}") from exc
        res = _check_broker_error(res, "Robinhood", "stock buy")
        return {
            "order_id": _order_id(res) or (str(res.get("id")) if isinstance(res, dict) and res.get("id") else ""),
            "status": _order_status(res),
            "symbol": sym,
            "amount": dollars_f,
            "quantity": dollars_f / px if px > 0 else 0.0,
            "estimated_price": px,
            "raw": res,
        }

    def buy_stock_shares(self, symbol: str, quantity: float, price: float | None = None) -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        qty = float(quantity)
        if qty <= 0:
            raise StockBrokerError("Share quantity must be above 0.")
        with _RH_LOCK:
            rh = self._ensure()
            try:
                res = rh.orders.order_buy_fractional_by_quantity(
                    sym, qty, account_number=self.account_number, timeInForce="gfd", extendedHours=False,
                )
            except Exception as exc:  # noqa: BLE001
                raise StockBrokerError(f"Robinhood order error: {type(exc).__name__}: {str(exc)[:200]}") from exc
        res = _check_broker_error(res, "Robinhood", "stock buy")
        px = float(price) if price else _quote_price(sym)
        return {
            "order_id": _order_id(res),
            "status": _order_status(res),
            "symbol": sym,
            "quantity": qty,
            "amount": qty * px if px else 0.0,
            "estimated_price": px,
            "raw": res,
        }

    def option_order(self, symbol: str, expiry: str, strike: float, option_type: str,
                     quantity: int, limit_price: float, side: str = "buy") -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        opt_type = str(option_type).strip().lower()
        if opt_type not in {"call", "put"}:
            raise StockBrokerError("Option type must be call or put.")
        qty = int(quantity)
        if qty <= 0 or not sym or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(expiry)):
            raise StockBrokerError("Invalid Robinhood option order.")
        if not (float(limit_price) > 0):
            raise StockBrokerError("Option limit price must be above 0.")
        with _RH_LOCK:
            rh = self._ensure()
            try:
                if str(side).lower() == "buy":
                    res = rh.orders.order_buy_option_limit(
                        "open", "debit", float(limit_price), sym, qty, str(expiry), float(strike),
                        optionType=opt_type, account_number=self.account_number, timeInForce="gfd",
                    )
                else:
                    res = rh.orders.order_sell_option_limit(
                        "close", "credit", float(limit_price), sym, qty, str(expiry), float(strike),
                        optionType=opt_type, account_number=self.account_number, timeInForce="gfd",
                    )
            except Exception as exc:  # noqa: BLE001
                raise StockBrokerError(f"Robinhood option error: {type(exc).__name__}: {str(exc)[:200]}") from exc
        res = _check_broker_error(res, "Robinhood", "option order")
        out = {
            "order_id": _order_id(res),
            "status": _order_status(res),
            "symbol": sym,
            "quantity": qty,
            "estimated_price": float(limit_price),
            "option_type": opt_type,
            "expiry": str(expiry),
            "strike": float(strike),
            "side": "buy" if str(side).lower() == "buy" else "sell",
            "limit_price": float(limit_price),
            "raw": res,
        }
        return out


class DryBroker:
    """Preview-only broker: no login, no real orders, simulated cash."""

    mode = "dry"

    def __init__(self, broker: str, creds: dict[str, Any], user_id: int | None = None) -> None:
        self.broker = broker
        self.dry_cash = max(0.0, _safe_float(creds.get("dry_cash"), DEFAULT_DRY_CASH))
        self.user_id = user_id

    def account_summary(self) -> dict[str, Any]:
        return {
            "broker": self.broker,
            "mode": "dry",
            "cash": self.dry_cash,
            "buying_power": self.dry_cash,
            "option_buying_power": self.dry_cash,
            "equity": self.dry_cash,
            "positions": [],
            "positions_error": "",
        }

    def buy_stock_amount(self, symbol: str, dollars: float, price: float | None = None) -> dict[str, Any]:
        px = float(price) if price else _quote_price(symbol)
        qty = float(dollars) / px if px > 0 else 0.0
        return {"dry_run": True, "order_id": "", "status": "dry_run", "symbol": symbol.upper(),
                "amount": float(dollars), "quantity": qty, "estimated_price": px}

    def buy_stock_shares(self, symbol: str, quantity: float, price: float | None = None) -> dict[str, Any]:
        px = float(price) if price else _quote_price(symbol)
        return {"dry_run": True, "order_id": "", "status": "dry_run", "symbol": symbol.upper(),
                "amount": float(quantity) * px if px > 0 else 0.0, "quantity": float(quantity),
                "estimated_price": px}

    def option_order(self, symbol: str, expiry: str, strike: float, option_type: str,
                     quantity: int, limit_price: float, side: str = "buy") -> dict[str, Any]:
        return {"dry_run": True, "order_id": "", "status": "dry_run", "symbol": symbol.upper(),
                "quantity": int(quantity), "estimated_price": float(limit_price), "limit_price": float(limit_price),
                "option_type": option_type.lower(), "expiry": expiry, "strike": float(strike),
                "side": str(side).lower()}


def get_stock_client(broker: str, creds: dict[str, Any], user_id: int | None = None):
    b = canonical_stock_broker(broker)
    if not b:
        raise StockBrokerError("Unknown stock broker. Use robinhood or webull.")
    if str(creds.get("mode") or "live").lower() == "dry":
        return DryBroker(b, creds, user_id)
    if b == "robinhood":
        return RobinhoodBroker(creds, user_id)
    return WebullBroker(creds, user_id)


# ─────────────────────────────── market data helpers (Yahoo) ───────────────────────────────

_UA = "Mozilla/5.0 (compatible; tlbot/1.0)"
_YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
_QUOTE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_QUOTE_LOCK = threading.Lock()
_QUOTE_TTL = 20.0


def _quote_price(symbol: str) -> float:
    data = lookup_quote(symbol)
    return float(data["price"]) if data else 0.0


def lookup_quote(symbol: str) -> dict[str, Any] | None:
    """Live-ish Yahoo quote for a US stock/ETF. Returns None if not a listed equity/ETF."""
    sym = str(symbol or "").strip().upper().lstrip("$")
    if not sym or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
        return None
    if any(x in sym for x in ("=X", "=F")) or sym.endswith("-USD") or sym.startswith("^"):
        return None
    now = datetime.now().timestamp()
    with _QUOTE_LOCK:
        cached = _QUOTE_CACHE.get(sym)
        if cached and now - cached[0] < _QUOTE_TTL:
            return dict(cached[1])
    ysym = sym.replace(".", "-")   # BRK.B -> BRK-B on Yahoo
    try:
        resp = requests.get(
            _YAHOO_CHART + urllib.parse.quote(ysym, safe=""),
            params={"range": "5d", "interval": "1d"},
            headers={"User-Agent": _UA, "Accept": "application/json"}, timeout=10,
        )
        if resp.status_code != 200:
            return None
        result = ((resp.json().get("chart") or {}).get("result") or [None])[0]
        if not isinstance(result, dict):
            return None
        meta = result.get("meta") or {}
        itype = str(meta.get("instrumentType") or meta.get("quoteType") or "").upper()
        if itype and itype not in {"EQUITY", "ETF"}:
            return None
        price = _safe_float(meta.get("regularMarketPrice"))
        if not (price > 0):
            ts = result.get("timestamp") or []
            q = ((result.get("indicators") or {}).get("quote") or [{}])[0]
            closes = [c for c in (q.get("close") or []) if c is not None]
            if closes:
                price = float(closes[-1])
        if not (price > 0):
            return None
        prev = _safe_float(meta.get("chartPreviousClose")) or _safe_float(meta.get("previousClose")) or price
        out = {
            "symbol": sym,
            "price": price,
            "previous_close": prev,
            "currency": str(meta.get("currency") or "USD"),
            "type": itype or "EQUITY",
            "name": str(meta.get("shortName") or meta.get("longName") or sym),
        }
    except Exception as exc:  # noqa: BLE001
        log.debug("Yahoo quote failed for %s (%s)", sym, type(exc).__name__)
        return None
    with _QUOTE_LOCK:
        _QUOTE_CACHE[sym] = (now, out)
    return dict(out)


def option_expirations(symbol: str) -> list[str]:
    """Listed option expiration dates (YYYY-MM-DD) for a US symbol, via yfinance."""
    try:
        import yfinance as yf
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            opts = yf.Ticker(str(symbol).upper()).options or ()
        return sorted(str(x) for x in opts if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(x)))
    except Exception as exc:  # noqa: BLE001
        raise StockBrokerError(f"Could not load option expirations for {symbol}: {type(exc).__name__}") from exc


def option_chain_rows(symbol: str, expiry: str, option_type: str) -> list[dict[str, Any]]:
    """Option chain rows (calls or puts) for one expiry with numeric fields."""
    typ = str(option_type).lower()
    if typ not in {"call", "put"}:
        raise StockBrokerError("Option type must be call or put.")
    try:
        import yfinance as yf
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            chain = yf.Ticker(str(symbol).upper()).option_chain(str(expiry))
        frame = chain.calls if typ == "call" else chain.puts
        rows = frame.to_dict("records") if frame is not None else []
    except Exception as exc:  # noqa: BLE001
        raise StockBrokerError(
            f"Could not load {symbol} {expiry} option chain: {type(exc).__name__}"
        ) from exc
    out: list[dict[str, Any]] = []
    for row in rows:
        strike = _safe_float(row.get("strike"))
        if not (strike > 0):
            continue
        bid = _safe_float(row.get("bid"))
        ask = _safe_float(row.get("ask"))
        last = _safe_float(row.get("lastPrice") if "lastPrice" in row else row.get("last_price"))
        mid = 0.0
        mid_src = ""
        if bid > 0 and ask > 0 and ask >= bid:
            mid = (bid + ask) / 2.0
            mid_src = "mid"
        elif last > 0:
            mid = last
            mid_src = "last trade"
        out.append({
            "strike": strike,
            "bid": bid,
            "ask": ask,
            "last": last,
            "mid": round(mid, 2) if mid > 0 else 0.0,
            "mid_source": mid_src,
            "volume": _safe_float(row.get("volume")),
            "open_interest": _safe_float(row.get("openInterest") if "openInterest" in row else row.get("open_interest")),
            "implied_volatility": _safe_float(row.get("impliedVolatility") if "impliedVolatility" in row else row.get("implied_volatility")),
        })
    out.sort(key=lambda r: r["strike"])
    if not out:
        raise StockBrokerError(f"No option contracts found for {symbol} {expiry} {typ}s.")
    return out

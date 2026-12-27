from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import requests

from bot.models import TradovateCredentials


class TradovateApiError(RuntimeError):
    pass


class TradovateClient:
    def __init__(self, credentials: TradovateCredentials) -> None:
        self._credentials = credentials
        self._session = requests.Session()
        self._access_token = ""
        self._expiry_ts = 0.0
        self._account_spec_from_auth = credentials.name
        self._contract_id_cache: dict[str, int] = {}

    @property
    def account_spec(self) -> str:
        return self._account_spec_from_auth

    def close(self) -> None:
        self._session.close()

    def _parse_expiration(self, raw_expiration: str | None) -> float:
        if not raw_expiration:
            return time.time() + 85 * 60
        try:
            normalized = raw_expiration.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            return time.time() + 85 * 60

    def _ensure_token(self) -> None:
        if not self._access_token:
            self.authenticate()
            return
        if time.time() >= self._expiry_ts - 120:
            try:
                self.renew_access_token()
            except TradovateApiError:
                self.authenticate()

    def authenticate(self) -> None:
        payload = {
            "name": self._credentials.name,
            "password": self._credentials.password,
            "appId": self._credentials.app_id,
            "appVersion": self._credentials.app_version,
            "deviceId": self._credentials.device_id,
            "cid": self._credentials.cid,
            "sec": self._credentials.sec,
        }
        response = self._session.post(
            f"{self._credentials.base_url}/auth/accesstokenrequest",
            json=payload,
            timeout=15,
        )
        data = self._safe_json(response)
        if response.status_code >= 400 or (isinstance(data, dict) and data.get("errorText")):
            raise TradovateApiError(f"Auth failed: {data}")
        access_token = data.get("accessToken") if isinstance(data, dict) else None
        if not access_token:
            raise TradovateApiError(f"Missing access token in response: {data}")
        self._access_token = str(access_token)
        self._expiry_ts = self._parse_expiration(
            data.get("expirationTime") if isinstance(data, dict) else None
        )
        self._account_spec_from_auth = str(
            data.get("name", self._credentials.name) if isinstance(data, dict) else self._credentials.name
        )

    def renew_access_token(self) -> None:
        response = self._session.get(
            f"{self._credentials.base_url}/auth/renewaccesstoken",
            headers={"Authorization": f"Bearer {self._access_token}"},
            timeout=15,
        )
        data = self._safe_json(response)
        if response.status_code >= 400 or (isinstance(data, dict) and data.get("errorText")):
            raise TradovateApiError(f"Token renew failed: {data}")
        access_token = data.get("accessToken") if isinstance(data, dict) else None
        if not access_token:
            raise TradovateApiError(f"Missing renewed access token: {data}")
        self._access_token = str(access_token)
        self._expiry_ts = self._parse_expiration(
            data.get("expirationTime") if isinstance(data, dict) else None
        )

    def _safe_json(self, response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return {"errorText": "Non-JSON response", "raw": response.text}

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        self._ensure_token()
        response = self._session.request(
            method=method,
            url=f"{self._credentials.base_url}{path}",
            json=json_body,
            params=params,
            headers={"Authorization": f"Bearer {self._access_token}"},
            timeout=15,
        )
        data = self._safe_json(response)
        if response.status_code >= 400:
            if response.status_code == 401:
                self.authenticate()
                response = self._session.request(
                    method=method,
                    url=f"{self._credentials.base_url}{path}",
                    json=json_body,
                    params=params,
                    headers={"Authorization": f"Bearer {self._access_token}"},
                    timeout=15,
                )
                data = self._safe_json(response)
            if response.status_code >= 400:
                raise TradovateApiError(f"API error [{response.status_code}] {path}: {data}")
        if isinstance(data, dict) and data.get("errorText"):
            raise TradovateApiError(f"API error {path}: {data}")
        return data

    def list_accounts(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/account/list")
        if not isinstance(data, list):
            raise TradovateApiError(f"Unexpected account/list response: {data}")
        return [row for row in data if isinstance(row, dict)]

    def get_cash_balance_snapshot(self, account_id: int) -> dict[str, Any]:
        """Fetch live cash / margin snapshot for an account.

        Returns a dict that typically contains: cashBalance, marginBalance,
        availableMargin (a.k.a. buying power), totalCashValue, openPnl, ...
        """
        payload = {"accountId": int(account_id)}
        try:
            data = self._request(
                "POST", "/cashBalance/getCashBalanceSnapshot", json_body=payload
            )
        except TradovateApiError:
            # Some environments expose the data via /cashBalance/list instead.
            data = self._request("GET", "/cashBalance/list")
            if isinstance(data, list):
                for row in data:
                    if isinstance(row, dict) and int(row.get("accountId", -1)) == int(account_id):
                        return row
                return data[0] if data and isinstance(data[0], dict) else {}
            return data if isinstance(data, dict) else {}
        if not isinstance(data, dict):
            raise TradovateApiError(f"Unexpected cashBalance snapshot response: {data}")
        return data

    def list_positions(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/position/list")
        if not isinstance(data, list):
            raise TradovateApiError(f"Unexpected position/list response: {data}")
        return [row for row in data if isinstance(row, dict)]

    def get_contract(self, name: str) -> dict[str, Any]:
        data = self._request("GET", "/contract/find", params={"name": name})
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                if str(row.get("name", "")).upper() == str(name).upper():
                    return row
            for row in data:
                if isinstance(row, dict):
                    return row
        raise TradovateApiError(f"Unexpected contract/find response for {name}: {data}")

    def get_contract_item(self, contract_id: int) -> dict[str, Any]:
        data = self._request("GET", "/contract/item", params={"id": int(contract_id)})
        if not isinstance(data, dict):
            raise TradovateApiError(f"Unexpected contract/item response: {data}")
        return data

    def find_contract_id(self, symbol: str) -> int:
        normalized = str(symbol).strip().upper()
        cached = self._contract_id_cache.get(normalized)
        if cached is not None:
            return cached
        contract = self.get_contract(normalized)
        raw_id = contract.get("id")
        if raw_id is None:
            raise TradovateApiError(f"Missing contract id for symbol {symbol}: {contract}")
        contract_id = int(raw_id)
        self._contract_id_cache[normalized] = contract_id
        return contract_id

    def liquidate_position(
        self,
        *,
        account_id: int,
        contract_id: int,
    ) -> dict[str, Any]:
        payload = {
            "accountId": int(account_id),
            "contractId": int(contract_id),
            "admin": False,
        }
        last_error: Exception | None = None
        for path in ("/order/liquidatePosition", "/order/liquidatePositions"):
            try:
                data = self._request("POST", path, json_body=payload)
            except TradovateApiError as exc:
                last_error = exc
                continue
            if isinstance(data, dict) and (data.get("failureReason") or data.get("failureText")):
                last_error = TradovateApiError(f"Liquidate position failed: {data}")
                continue
            if isinstance(data, dict):
                return data
            return {"result": data}
        if last_error is not None:
            raise TradovateApiError(str(last_error)) from last_error
        raise TradovateApiError("Liquidate position failed for an unknown reason.")

    def place_market_order(
        self,
        *,
        account_spec: str,
        account_id: int,
        symbol: str,
        action: str,
        quantity: int,
    ) -> dict[str, Any]:
        payload = {
            "accountSpec": account_spec,
            "accountId": account_id,
            "action": action,
            "symbol": symbol,
            "orderQty": quantity,
            "orderType": "Market",
            "timeInForce": "Day",
            "isAutomated": True,
        }
        data = self._request("POST", "/order/placeorder", json_body=payload)
        if not isinstance(data, dict):
            raise TradovateApiError(f"Unexpected placeorder response: {data}")
        if data.get("failureReason") or data.get("failureText"):
            raise TradovateApiError(f"Place order failed: {data}")
        return data

    def place_stop_order(
        self,
        *,
        account_spec: str,
        account_id: int,
        symbol: str,
        action: str,
        quantity: int,
        stop_price: float,
    ) -> dict[str, Any]:
        """Place a protective stop-market order (used to bracket a position)."""
        payload = {
            "accountSpec": account_spec,
            "accountId": int(account_id),
            "action": action,
            "symbol": symbol,
            "orderQty": int(quantity),
            "orderType": "Stop",
            "stopPrice": float(stop_price),
            "timeInForce": "Day",
            "isAutomated": True,
        }
        data = self._request("POST", "/order/placeorder", json_body=payload)
        if not isinstance(data, dict):
            raise TradovateApiError(f"Unexpected placeorder response: {data}")
        if data.get("failureReason") or data.get("failureText"):
            raise TradovateApiError(f"Place stop order failed: {data}")
        return data

    def cancel_order(self, order_id: int) -> dict[str, Any]:
        last: Exception | None = None
        for path in ("/order/cancelOrder", "/order/cancel"):
            try:
                data = self._request("POST", path, json_body={"orderId": int(order_id)})
                if isinstance(data, dict) and (data.get("failureReason") or data.get("failureText")):
                    last = TradovateApiError(f"Cancel order failed: {data}")
                    continue
                return data if isinstance(data, dict) else {"result": data}
            except TradovateApiError as exc:
                last = exc
        if last is not None:
            raise last
        raise TradovateApiError(f"Cancel order failed for order id {order_id}.")

    def modify_stop_order(
        self,
        *,
        order_id: int,
        account_spec: str,
        account_id: int,
        symbol: str,
        action: str,
        quantity: int,
        stop_price: float,
    ) -> dict[str, Any]:
        """Move a working stop order. Tries Tradovate's modify/replace endpoints."""
        modify_body = {
            "orderId": int(order_id),
            "orderQty": int(quantity),
            "orderType": "Stop",
            "stopPrice": float(stop_price),
            "timeInForce": "Day",
        }
        replace_body = {
            "orderId": int(order_id),
            "accountSpec": account_spec,
            "accountId": int(account_id),
            "action": action,
            "symbol": symbol,
            "orderQty": int(quantity),
            "orderType": "Stop",
            "stopPrice": float(stop_price),
            "timeInForce": "Day",
            "isAutomated": True,
        }
        last: Exception | None = None
        for path, body in (
            ("/order/modifyOrder", modify_body),
            ("/order/replaceOrder", replace_body),
            ("/order/modify", modify_body),
        ):
            try:
                data = self._request("POST", path, json_body=body)
                if isinstance(data, dict) and (data.get("failureReason") or data.get("failureText")):
                    last = TradovateApiError(f"Modify order failed: {data}")
                    continue
                return data if isinstance(data, dict) else {"result": data}
            except TradovateApiError as exc:
                last = exc
        if last is not None:
            raise last
        raise TradovateApiError(f"Modify order failed for order id {order_id}.")

    def get_last_price(self, symbol: str) -> float:
        data = self._request("GET", f"/market/price/{symbol}")
        if isinstance(data, dict):
            for key in ("price", "lastPrice", "last", "bid"):
                value = data.get(key)
                if value is not None:
                    return float(value)
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict):
                for key in ("price", "lastPrice", "last", "bid"):
                    value = first.get(key)
                    if value is not None:
                        return float(value)
        raise TradovateApiError(f"Could not parse market price response: {data}")

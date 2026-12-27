"""Vest live order/close bookkeeping safety tests."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from bot.brokers import BrokerApiError
from bot.vest import VestBrokerClient


class _FakeBrowser:
    def __init__(self, *, fail_order: bool = False, close_ok: bool = True) -> None:
        self.fail_order = fail_order
        self.close_ok = close_ok
        self.orders: list[tuple] = []
        self.closes: list[str] = []

    def market_order(self, symbol: str, side: str, qty: float) -> None:
        if self.fail_order:
            raise BrokerApiError("browser order failed")
        self.orders.append((symbol, side, qty))

    def close_position(self, symbol: str) -> bool:
        self.closes.append(symbol)
        return self.close_ok


class VestFixTest(unittest.TestCase):
    def setUp(self) -> None:
        self.email = "vestfix@example.com"
        VestBrokerClient._funds.pop(self.email, None)
        VestBrokerClient._orders.pop(self.email, None)

    def _client(self) -> VestBrokerClient:
        return VestBrokerClient({
            "email": self.email, "password": "pw", "mode": "live",
            "starting_balance": 1000.0,
        })

    def _cleanup(self, client: VestBrokerClient) -> None:
        try:
            super(VestBrokerClient, client).close_symbol_position(symbol="BTCUSDT")
        except Exception:  # noqa: BLE001
            pass
        VestBrokerClient._orders.pop(self.email, None)

    def test_live_order_failure_does_not_open_local_position(self) -> None:
        client = self._client()
        fake = _FakeBrowser(fail_order=True)
        client._browser = lambda: fake  # type: ignore[method-assign]
        with patch("bot.vest.MIN_SECONDS_BETWEEN_ORDERS", 0.0), \
             patch("bot.brokers._binance_last_price", return_value=60000.0):
            with self.assertRaises(BrokerApiError):
                client.place_market_order(
                    account_id=None, account_spec=None, symbol="BTCUSDT",
                    side="buy", quantity=0.01, stop_loss_price=59000.0,
                )
            self.assertIsNone(client.get_open_position(symbol="BTCUSDT"))
        self._cleanup(client)

    def test_live_order_success_records_position_and_live_mode(self) -> None:
        client = self._client()
        fake = _FakeBrowser()
        client._browser = lambda: fake  # type: ignore[method-assign]
        with patch("bot.vest.MIN_SECONDS_BETWEEN_ORDERS", 0.0), \
             patch("bot.brokers._binance_last_price", return_value=60000.0):
            result = client.place_market_order(
                account_id=None, account_spec=None, symbol="BTCUSDT",
                side="buy", quantity=0.01, stop_loss_price=59000.0,
            )
            self.assertEqual(result["mode"], "live")
            self.assertEqual(fake.orders, [("BTC-PERP", "buy", 0.01)])
            self.assertIsNotNone(client.get_open_position(symbol="BTCUSDT"))
        self._cleanup(client)

    def test_live_close_failure_keeps_local_position_open(self) -> None:
        client = self._client()
        fake = _FakeBrowser()
        client._browser = lambda: fake  # type: ignore[method-assign]
        with patch("bot.vest.MIN_SECONDS_BETWEEN_ORDERS", 0.0), \
             patch("bot.brokers._binance_last_price", return_value=60000.0):
            client.place_market_order(
                account_id=None, account_spec=None, symbol="BTCUSDT",
                side="buy", quantity=0.01, stop_loss_price=59000.0,
            )
            fake.close_ok = False
            with self.assertRaises(BrokerApiError):
                client.close_symbol_position(symbol="BTCUSDT")
            self.assertIsNotNone(client.get_open_position(symbol="BTCUSDT"))
        self._cleanup(client)

    def test_live_close_success_closes_ui_then_book(self) -> None:
        client = self._client()
        fake = _FakeBrowser()
        client._browser = lambda: fake  # type: ignore[method-assign]
        with patch("bot.vest.MIN_SECONDS_BETWEEN_ORDERS", 0.0), \
             patch("bot.brokers._binance_last_price", return_value=60000.0):
            client.place_market_order(
                account_id=None, account_spec=None, symbol="BTCUSDT",
                side="buy", quantity=0.01, stop_loss_price=59000.0,
            )
            res = client.close_symbol_position(symbol="BTCUSDT")
            self.assertTrue(res["ui_closed"])
            self.assertIsNone(client.get_open_position(symbol="BTCUSDT"))
            self.assertEqual(fake.closes, ["BTC-PERP"])
        self._cleanup(client)

    def test_live_partial_exit_never_flattens_full_position(self) -> None:
        client = self._client()
        fake = _FakeBrowser()
        client._browser = lambda: fake  # type: ignore[method-assign]
        with patch("bot.vest.MIN_SECONDS_BETWEEN_ORDERS", 0.0), \
             patch("bot.brokers._binance_last_price", return_value=60000.0):
            client.place_market_order(
                account_id=None, account_spec=None, symbol="BTCUSDT",
                side="buy", quantity=0.01, stop_loss_price=59000.0,
            )
            with self.assertRaises(BrokerApiError):
                client.close_partial_position(symbol="BTCUSDT", quantity=0.005)
            self.assertIsNotNone(client.get_open_position(symbol="BTCUSDT"))
            self.assertEqual(fake.closes, [])
        self._cleanup(client)


if __name__ == "__main__":
    unittest.main()

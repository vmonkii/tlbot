from __future__ import annotations

import pytest
from bot.brokers import normalize_tradelocker_symbol
from bot.instruments import TRADELOCKER_SYMBOL_ALIASES, find_instrument


def test_tradelocker_symbol_aliases_catalog():
    assert TRADELOCKER_SYMBOL_ALIASES.get("MES") == "SPX500"
    assert TRADELOCKER_SYMBOL_ALIASES.get("ES") == "SPX500"
    assert TRADELOCKER_SYMBOL_ALIASES.get("MNQ") == "NAS100"
    assert TRADELOCKER_SYMBOL_ALIASES.get("BTCUSDT") == "BTCUSD"


def test_normalize_tradelocker_symbol():
    assert normalize_tradelocker_symbol("MES") == "SPX500"
    assert normalize_tradelocker_symbol("ESU25") == "SPX500"
    assert normalize_tradelocker_symbol("btcusdt") == "BTCUSD"
    assert normalize_tradelocker_symbol("EURUSD") == "EURUSD"
    assert normalize_tradelocker_symbol("nas100") == "US100"

from __future__ import annotations

from bot.brokers import normalize_tradelocker_symbol
from bot.instruments import (
    ALL_INSTRUMENTS,
    CATEGORIES,
    INSTRUMENTS_BY_KEY,
    TRADELOCKER_SYMBOL_ALIASES,
    binance_symbol_for,
    find_instrument,
    futures_root,
    symbol_for_broker,
    tradelocker_names,
)


def test_catalog_has_no_duplicate_keys_and_all_fields_valid():
    keys = [i.key for i in ALL_INSTRUMENTS]
    assert len(keys) == len(set(keys)), "duplicate instrument keys"
    assert set(keys) == set(INSTRUMENTS_BY_KEY)
    for inst in ALL_INSTRUMENTS:
        assert inst.key and inst.label
        assert inst.category in CATEGORIES
        assert inst.default_qty > 0
        assert inst.tick_size > 0 and inst.tick_value > 0
        assert inst.default_symbol
    assert len(ALL_INSTRUMENTS) >= 60, f"catalog too small: {len(ALL_INSTRUMENTS)}"


def test_new_crypto_symbols_resolve_and_map():
    for coin in ("ATOM", "NEAR", "INJ", "SUI", "APT", "ARB", "OP", "PEPE", "SHIB",
                 "TON", "TRX", "BCH", "ETC", "FIL", "HBAR", "ICP", "UNI", "AAVE"):
        inst = find_instrument(coin + "USDT")
        assert inst is not None and inst.category == "crypto", coin
        assert find_instrument(coin) is inst, coin
        assert binance_symbol_for(coin) == coin + "USDT", coin
        assert symbol_for_broker(inst, "tradelocker") == coin + "USD", coin
        assert inst.open_24_7 is True


def test_new_fx_crosses_resolve():
    for pair in ("AUDJPY", "NZDJPY", "EURCHF", "GBPCHF"):
        inst = find_instrument(pair)
        assert inst is not None and inst.category == "fx", pair
        assert inst.tick_size > 0 and inst.tick_value > 0


def test_new_indices_metals_and_futures_resolve():
    for symbol, category in (("US2000", "indices"), ("FRA40", "indices"),
                             ("XPTUSD", "metals"), ("COPPER", "metals")):
        inst = find_instrument(symbol)
        assert inst is not None and inst.category == category, symbol

    expected = {
        "MYMM6": ("mym", "US30"), "YMM6": ("ym", "US30"),
        "M2KM6": ("m2k", "US2000"), "RTYM6": ("rty", "US2000"),
        "SIM6": ("si", "XAGUSD"), "NGM6": ("ng", "NATGAS"),
        "CLM6": ("cl", "USOIL"), "MGCM6": ("mgc", "XAUUSD"),
    }
    for symbol, (key, tl_name) in expected.items():
        inst = find_instrument(symbol)
        assert inst is not None and inst.key == key and inst.category == "futures", symbol
        assert futures_root(symbol) == key.upper(), symbol
        assert tradelocker_names(symbol)[0] == tl_name, symbol
        assert normalize_tradelocker_symbol(symbol) == tl_name, symbol

    # futures tick specs stay in sync with the engine tables
    assert find_instrument("MYMM6").tick_size == 1.0
    assert find_instrument("MYMM6").tick_value == 0.5
    assert find_instrument("RTYM6").tick_size == 0.1
    assert find_instrument("RTYM6").tick_value == 5.0
    assert find_instrument("SIM6").tick_size == 0.005
    assert find_instrument("SIM6").tick_value == 25.0


def test_tradelocker_normalization_covers_new_symbols():
    aliases = TRADELOCKER_SYMBOL_ALIASES
    assert aliases.get("MYM") == "US30"
    assert aliases.get("SI") == "XAGUSD"
    assert aliases.get("NG") == "NATGAS"
    assert aliases.get("ATOMUSDT") == "ATOMUSD"
    assert normalize_tradelocker_symbol("mym") == "US30"
    assert normalize_tradelocker_symbol("atomusdt") == "ATOMUSD"
    assert normalize_tradelocker_symbol("US2000") == "US2000"
    assert normalize_tradelocker_symbol("audjpy") == "AUDJPY"

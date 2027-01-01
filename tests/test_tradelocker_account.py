"""TradeLocker account switching, margin sizing and market-session tests."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.brokers import BrokerApiError, TradeLockerBrokerClient
from bot.models import UserConfig


def _client_with_spec(spec: dict) -> TradeLockerBrokerClient:
    client = object.__new__(TradeLockerBrokerClient)
    client._resolve_symbol_spec = lambda symbol: dict(spec)
    client._symbol_cache = {}
    client._symbol_specs_cache = {}
    return client


USDJPY = {
    "name": "USDJPY", "lotSize": 100000, "lotStep": 0.01, "minLot": 0.01,
    "maxLot": 50, "leverage": "100.00", "baseCurrency": "USD", "quotingCurrency": "JPY",
    "tradeSessionStatusId": 21,
}
EURUSD = {
    "name": "EURUSD", "lotSize": 100000, "lotStep": 0.01, "minLot": 0.01,
    "maxLot": 50, "leverage": "100.00", "baseCurrency": "EUR", "quotingCurrency": "USD",
    "tradeSessionStatusId": 21,
}


def test_usdjpy_margin_uses_usd_notional_not_quote_currency():
    client = _client_with_spec(USDJPY)
    # 1 lot of USDJPY is 100,000 USD; at 1:100 that is $1,000 margin, not $785,000.
    margin = client._required_margin_per_unit(symbol="USDJPY", price=157.0, leverage=20.0)
    assert margin == pytest.approx(1000.0)


def test_eurusd_margin_uses_usd_notional_and_broker_leverage():
    client = _client_with_spec(EURUSD)
    # 100,000 EUR x 1.067 USD per EUR = $106,700; broker leverage 1:100 -> $1,067.
    margin = client._required_margin_per_unit(symbol="EURUSD", price=1.067, leverage=20.0)
    assert margin == pytest.approx(1067.0)


def test_margin_falls_back_to_account_leverage_without_spec_leverage():
    spec = {k: v for k, v in EURUSD.items() if k != "leverage"}
    client = _client_with_spec(spec)
    margin = client._required_margin_per_unit(symbol="EURUSD", price=1.067, leverage=20.0)
    assert margin == pytest.approx(5335.0)


def test_usdjpy_quantity_for_risk_is_positive_with_small_balance():
    client = _client_with_spec(USDJPY)
    client._free_margin = lambda **kwargs: 728.85
    client._account_leverage = lambda **kwargs: 20.0
    qty = client.quantity_for_risk(
        "USDJPY", 157.0, 156.5, 20.0, 1.0, account_id="2284270", account_spec="demo"
    )
    assert qty == pytest.approx(0.06)


GBPJPY = {
    "name": "GBPJPY", "lotSize": 100000, "lotStep": 0.01, "minLot": 0.01,
    "maxLot": 50, "leverage": "100.00", "baseCurrency": "GBP", "quotingCurrency": "JPY",
    "tradeSessionStatusId": 21,
}


def test_gbpjpy_contract_spec_converts_jpy_quote_to_usd():
    client = _client_with_spec(GBPJPY)
    client._quote_to_usd = lambda cc: (1.0 / 157.0) if cc == "JPY" else None
    spec = client.contract_spec("GBPJPY", 207.0)
    # 1 lot = 100,000 GBP; a 1.0 price move = 100,000 JPY = $636.94 at USDJPY 157.
    assert spec["value_per_point"] == pytest.approx(100000 / 157.0)


def test_gbpjpy_quantity_for_risk_sizes_in_usd_and_caps_margin():
    client = _client_with_spec(GBPJPY)
    client._quote_to_usd = lambda cc: (1.0 / 157.0) if cc == "JPY" else None
    client._free_margin = lambda **kwargs: 5000.0
    client._account_leverage = lambda **kwargs: 20.0
    # Risk $20 over a 0.5 stop: 0.5 x 100,000 / 157 = $318.47 per lot -> 0.06 lots.
    qty = client.quantity_for_risk(
        "GBPJPY", 207.0, 206.5, 20.0, 1.0, account_id="2284270", account_spec="demo"
    )
    assert qty == pytest.approx(0.06)


def test_gbpjpy_without_usd_rate_refuses_with_clear_reason():
    client = _client_with_spec(GBPJPY)
    client._quote_to_usd = lambda cc: None
    with pytest.raises(BrokerApiError, match="priced in JPY"):
        client.contract_spec("GBPJPY", 207.0)


def test_usdjpy_contract_spec_without_price_uses_usd_jpy_rate():
    client = _client_with_spec(USDJPY)
    client._quote_to_usd = lambda cc: (1.0 / 157.0) if cc == "JPY" else None
    spec = client.contract_spec("USDJPY")
    assert spec["value_per_point"] == pytest.approx(100000 / 157.0)


def test_session_status_detects_closed_and_open_market():
    class TL:
        def __init__(self, ops):
            self.ops = ops

        def get_session_status_details(self, status_id):
            return {"allowedOperations": self.ops, "allowedOrderTypes": [1, 0, 0, 0, 0, 0]}

    client = object.__new__(TradeLockerBrokerClient)
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    client._tl = TL([0, 0, 0])
    assert client._session_allows_trading({"tradeSessionStatusId": 21}) is False
    client._tl = TL([1, 1, 1])
    assert client._session_allows_trading({"tradeSessionStatusId": 20}) is True
    assert client._session_allows_trading({}) is None


def test_session_status_prefers_live_symbol_status_over_stale_session_ops():
    class TL:
        def get_session_status_details(self, status_id):
            return {"allowedOperations": [0, 0, 0]}   # old closed status id

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    assert client._session_allows_trading(
        {"tradeSessionStatusId": 21, "symbolStatus": "FULLY_OPEN"}
    ) is True
    assert client._session_allows_trading({"symbolStatus": "CLOSED"}) is False
    assert client._session_allows_trading({"symbolStatus": "TRADING_HALT"}) is False


def test_session_status_only_checks_new_order_operation():
    client = object.__new__(TradeLockerBrokerClient)
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    client._tl = SimpleNamespace(
        get_session_status_details=lambda sid: {"allowedOperations": [0, 1, 1]}
    )
    assert client._session_allows_trading({"tradeSessionStatusId": 21}) is False
    client._tl = SimpleNamespace(
        get_session_status_details=lambda sid: {"allowedOperations": [1, 0, 0]}
    )
    assert client._session_allows_trading({"tradeSessionStatusId": 22}) is True


def test_symbol_spec_refreshes_session_status_after_ttl():
    state = {"status": "CLOSED", "sid": 21, "calls": 0}

    class TL:
        def get_instrument_details(self, instrument_id):
            state["calls"] += 1
            return {"name": "US100", "symbolStatus": state["status"],
                    "tradeSessionStatusId": state["sid"], "lotSize": 1}

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._details_cache = {}
    client._lookup_symbol_row = lambda symbol: {
        "name": "US100", "symbolStatus": "CLOSED", "tradeSessionStatusId": 21,
    }
    client._resolve_instrument_id = lambda symbol: 42
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    client._DETAILS_TTL = 30.0

    closed = client._resolve_symbol_spec("US100")
    assert client._session_allows_trading(closed) is False
    assert state["calls"] == 1

    state.update(status="FULLY_OPEN", sid=99)
    cached = client._resolve_symbol_spec("US100")
    assert client._session_allows_trading(cached) is False   # still inside TTL
    assert state["calls"] == 1

    client._DETAILS_TTL = 0.0
    opened = client._resolve_symbol_spec("US100")
    assert client._session_allows_trading(opened) is True
    assert state["calls"] == 2
    assert opened["symbolStatus"] == "FULLY_OPEN"


def test_place_market_order_refuses_closed_market_before_order():
    attempts = []

    class TL:
        def get_session_status_details(self, status_id):
            return {"allowedOperations": [0, 0, 0]}

        def create_order(self, *args, **kwargs):
            attempts.append(1)
            return 99

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._resolve_instrument_id = lambda symbol: 4664
    client._resolve_symbol_spec = lambda symbol: {"name": "GBPUSD", "tradeSessionStatusId": 21}
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    with pytest.raises(BrokerApiError, match="market is closed"):
        client.place_market_order(
            account_id="2284270", account_spec="demo", symbol="GBPUSD",
            side="buy", quantity=0.01,
        )
    assert attempts == []


class _PositionsTL:
    account_id = 2284270
    acc_num = 5

    def __init__(self, rows, instruments):
        self.rows = list(rows)
        self.instruments = list(instruments)

    def get_all_positions(self):
        return list(self.rows)

    def get_all_instruments(self):
        return list(self.instruments)


def _positions_client(rows):
    tl = _PositionsTL(rows, [
        {"tradableInstrumentId": 4613, "name": "ETHUSD.T"},
        {"tradableInstrumentId": 4664, "name": "EURUSD.T"},
    ])
    client = object.__new__(TradeLockerBrokerClient)
    client._tl = tl
    client._account_acc_num = {"2284270": 5}
    client._symbol_cache = {}
    client._symbol_specs_cache = {}
    client._instrument_map_raw = None
    return client


def test_list_open_positions_nets_rows_and_names_symbols():
    client = _positions_client([
        {"id": 1, "tradableInstrumentId": 4613, "side": "buy", "qty": 0.5,
         "avgPrice": 2000.0, "openDate": 1766000000000},
        {"id": 2, "tradableInstrumentId": 4613, "side": "buy", "qty": 0.25,
         "avgPrice": 2002.0},
        {"id": 3, "tradableInstrumentId": 4664, "side": "sell", "qty": 1.0,
         "avgPrice": 1.07},
    ])
    rows = client.list_open_positions(account_id="2284270")
    by_symbol = {row["symbol"]: row for row in rows}
    assert set(by_symbol) == {"ETHUSD.T", "EURUSD.T"}
    eth = by_symbol["ETHUSD.T"]
    assert eth["side"] == "buy" and eth["qty"] == pytest.approx(0.75)
    assert eth["entry_price"] == pytest.approx((0.5 * 2000.0 + 0.25 * 2002.0) / 0.75)
    assert eth["instrument_id"] == 4613
    assert eth["opened_at"] == 1766000000000
    eur = by_symbol["EURUSD.T"]
    assert eur["side"] == "sell" and eur["qty"] == pytest.approx(1.0)
    assert eur["entry_price"] == pytest.approx(1.07)


def test_get_open_position_reports_open_and_flat():
    client = _positions_client([
        {"id": 3, "tradableInstrumentId": 4664, "side": "sell", "qty": 1.0, "avgPrice": 1.07},
    ])
    pos = client.get_open_position(account_id="2284270", symbol="EURUSD")
    assert pos is not None
    assert pos["side"] == "sell" and pos["qty"] == pytest.approx(1.0)
    assert pos["entry_price"] == pytest.approx(1.07)
    assert client.get_open_position(account_id="2284270", symbol="ETHUSD") is None
    client._tl.rows = []
    client._invalidate_positions_cache()
    assert client.get_open_position(account_id="2284270", symbol="EURUSD") is None


def test_position_reads_share_one_short_cache():
    client = _positions_client([
        {"id": 3, "tradableInstrumentId": 4664, "side": "sell", "qty": 1.0, "avgPrice": 1.07},
    ])
    calls = []
    original = client._tl.get_all_positions

    def counted():
        calls.append(1)
        return original()

    client._tl.get_all_positions = counted
    assert client.list_open_positions(account_id="2284270")
    assert client.get_open_position(account_id="2284270", symbol="EURUSD")
    assert client.list_open_positions(account_id="2284270")
    assert len(calls) == 1
    client._invalidate_positions_cache()
    assert client.list_open_positions(account_id="2284270")
    assert len(calls) == 2


def test_select_account_context_clears_old_account_caches():
    from functools import lru_cache

    class TL:
        account_id = 2106144
        acc_num = 2
        _cache_key = "user|Herofx|https://demo.tradelocker.com|1.0|2106144"

        def __init__(self):
            self.finder_calls = 0

        @lru_cache
        def get_instrument_id_from_symbol_name(self, symbol_name):
            self.finder_calls += 1
            return 15861

    tl = TL()
    setattr(tl, "__cached_get_all_instruments", object())
    assert tl.get_instrument_id_from_symbol_name("ETHUSD") == 15861
    assert tl.finder_calls == 1
    client = object.__new__(TradeLockerBrokerClient)
    client._tl = tl
    client._account_acc_num = {"2284270": 5}
    client._symbol_cache = {"ETHUSDT": 15861}
    client._symbol_specs_cache = {"ETHUSDT": {"name": "ETHUSD.T"}}
    client._details_cache = {15861: {"lotSize": 1}}

    ok, num = client._select_account_context("2284270")

    assert ok is True and num == 5
    assert tl.account_id == 2284270 and tl.acc_num == 5
    assert tl._cache_key == "user|Herofx|https://demo.tradelocker.com|1.0|2284270"
    assert client._symbol_cache == {}
    assert client._symbol_specs_cache == {}
    assert client._details_cache == {}
    assert not hasattr(tl, "__cached_get_all_instruments")
    assert tl.get_instrument_id_from_symbol_name("ETHUSD") == 15861
    assert tl.finder_calls == 2


# ---------------------------------------------------------------- Telegram glue

class _Manager:
    def __init__(self, mode: str = "demo"):
        self.mode = mode
        self.calls: list[str] = []

    def status(self, user_id):
        return SimpleNamespace(running=True)

    def running_mode(self, user_id):
        return self.mode

    async def stop(self, user_id):
        self.calls.append("stop")
        return "stopped"

    async def restart(self, user_id):
        self.calls.append("restart")
        return "demo_started", False


def _telegram_bot(manager):
    from bot.telegram_app import TelegramTradingBot

    bot = TelegramTradingBot.__new__(TelegramTradingBot)
    bot._store = object()
    bot._manager = manager
    return bot


def _demo_config():
    return UserConfig(
        broker="tradelocker",
        credentials={"environment": "demo", "selected_environment": "demo"},
        account_id="2284270", account_spec="HEROFX#5",
    )


def _fake_brain(monkeypatch):
    brain = SimpleNamespace(settings=lambda uid: {"allout": {"on": True, "exec": "account"}})
    monkeypatch.setattr(
        "bot.telegram_app.Brain", SimpleNamespace(for_store=lambda store: brain)
    )


def test_account_switch_restarts_running_bot(monkeypatch):
    _fake_brain(monkeypatch)
    manager = _Manager("demo")
    bot = _telegram_bot(manager)
    note = asyncio.run(bot._restart_on_account_switch(7, _demo_config(), "2106144"))
    assert "restarted" in note
    assert manager.calls == ["restart"]


def test_account_switch_to_live_restarts_without_confirmation(monkeypatch):
    _fake_brain(monkeypatch)
    manager = _Manager("demo")
    bot = _telegram_bot(manager)
    live = UserConfig(
        broker="tradelocker",
        credentials={"environment": "live", "selected_environment": "live"},
        account_id="999", account_spec="LIVE#1",
    )
    note = asyncio.run(bot._restart_on_account_switch(7, live, "2106144"))
    assert "restarted" in note
    assert manager.calls == ["restart"]


def test_account_switch_same_account_does_nothing(monkeypatch):
    _fake_brain(monkeypatch)
    manager = _Manager("demo")
    bot = _telegram_bot(manager)
    cfg = _demo_config()
    assert asyncio.run(bot._restart_on_account_switch(7, cfg, cfg.account_id)) == ""
    assert manager.calls == []


def test_engine_adopts_existing_broker_position_on_start():
    from bot.engine import UserTradingEngine

    class _Store:
        def get_user_config(self, _uid):
            return None

    class _Client:
        def get_open_position(self, account_id=None, symbol=None):
            return {"side": "sell", "qty": 2.0, "entry_price": 6000.0}

    cfg = UserConfig(broker="tradelocker", credentials={})
    cfg.account_id = "1"
    cfg.account_spec = "demo"
    cfg.strategy.symbol = "MES"
    eng = UserTradingEngine(1, cfg, _Store())
    eng._last_price = 5980.0
    adopted = asyncio.run(eng._adopt_broker_position(_Client()))
    assert adopted is True
    assert eng._state.position_side == -1
    assert eng._state.position_qty == 2.0
    assert eng._state.entry_price == 6000.0
    assert eng._open_trade is not None and eng._open_trade["mode"] == "adopted"
    assert eng.snapshot.position.startswith("short")
    # A tracked position is never adopted twice.
    assert asyncio.run(eng._adopt_broker_position(_Client())) is False

    flat = UserTradingEngine(1, cfg, _Store())
    flat._last_price = 5980.0

    class _FlatClient:
        def get_open_position(self, account_id=None, symbol=None):
            return None

    assert asyncio.run(flat._adopt_broker_position(_FlatClient())) is False
    assert flat._state.position_side == 0


# ---------------------------------------------------------------------------
# Rate-limit gate and market-session checks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_tl_rate_gate():
    from bot import brokers
    brokers._reset_tradelocker_rate_limit_state()
    yield
    brokers._reset_tradelocker_rate_limit_state()


def test_tradelocker_rate_limit_pauses_every_caller():
    import requests
    from bot import brokers

    calls = []

    class TL:
        def get_quotes(self, instrument_id):
            calls.append(instrument_id)
            resp = requests.Response()
            resp.status_code = 429
            resp._content = b"error code: 1015"
            raise requests.HTTPError("429 Too Many Requests", response=resp)

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    with pytest.raises(BrokerApiError, match="Cloudflare 1015"):
        client._call_with_retry(client._tl.get_quotes, 4709)
    # Shared cooldown blocks the next call without touching the broker network.
    with pytest.raises(BrokerApiError, match="cooling down"):
        client._call_with_retry(client._tl.get_quotes, 4690)
    assert calls == [4709]
    brokers._reset_tradelocker_rate_limit_state()
    with pytest.raises(BrokerApiError, match="Cloudflare 1015"):
        client._call_with_retry(client._tl.get_quotes, 4690)
    assert calls == [4709, 4690]


def test_cloudflare_1015_html_page_is_detected_as_rate_limit():
    import requests
    from bot import brokers

    resp = requests.Response()
    resp.status_code = 403
    resp._content = b"<html><title>Attention Required! | Cloudflare</title> error code: 1015</html>"
    exc = requests.HTTPError("403 Forbidden", response=resp)
    assert brokers._tl_is_rate_limit_error(exc) is True


def test_tradelocker_request_buckets_and_quote_spacing():
    import time
    from bot import brokers

    assert brokers._tl_bucket_for("get_quotes") == "quotes"
    assert brokers._tl_bucket_for("get_latest_asking_price") == "quotes"
    assert brokers._tl_bucket_for("get_all_positions") == "positions"
    assert brokers._tl_bucket_for("get_account_state") == "accounts"
    assert brokers._tl_bucket_for("create_order") == "orders"

    client = object.__new__(TradeLockerBrokerClient)
    seen = []

    def get_quotes(instrument_id):
        seen.append(instrument_id)
        return instrument_id

    start = time.monotonic()
    client._call_with_retry(get_quotes, 1)
    client._call_with_retry(get_quotes, 2)
    elapsed = time.monotonic() - start
    assert seen == [1, 2]
    assert elapsed >= 0.14


def test_market_is_closed_uses_session_status_and_caches_it():
    calls = []

    class TL:
        def get_session_status_details(self, status_id):
            calls.append(status_id)
            return {"allowedOperations": [0, 0, 0]}

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._resolve_symbol_spec = lambda symbol: {"tradeSessionStatusId": 21}
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    assert client.market_is_closed("EUR/USD") is True
    assert client.market_is_closed("EUR/USD") is True
    assert calls == [21]


def test_sdk_shaped_429_html_error_without_response_is_rate_limit():
    import requests
    from bot import brokers

    # The SDK raises HTTPError(text) without attaching response.
    exc = requests.HTTPError(
        "Received response: '<html><title>Attention Required! | Cloudflare</title> error code: 1015</html>' "
        "from https://demo.tradelocker.com/backend-api/trade/quotes: "
        "'429 Client Error: Too Many Requests for url'"
    )
    assert brokers._tl_is_rate_limit_error(exc) is True
    html403 = requests.HTTPError(
        "Received response: '<!DOCTYPE html><html><title>Attention Required! | Cloudflare</title></html>' "
        "from https://demo.tradelocker.com/backend-api/trade/quotes: '403 Client Error: Forbidden for url'"
    )
    assert brokers._tl_is_rate_limit_error(html403) is True


def test_repeated_rate_limits_extend_shared_cooldown(monkeypatch):
    import requests
    from bot import brokers

    now = [1_000_000.0]
    monkeypatch.setattr(brokers.time, "time", lambda: now[0])
    monkeypatch.setattr(brokers.random, "uniform", lambda a, b: 1.0)
    resp = requests.Response()
    resp.status_code = 429
    resp._content = b'{"error": "Too Many Requests"}'
    exc = requests.HTTPError("429 Too Many Requests", response=resp)

    delays = []
    for wait in (46, 91, 181, 301):
        delay, note = brokers._tl_note_rate_limit(exc, "get_all_positions")
        delays.append(delay)
        now[0] += wait
        brokers._tl_note_success()   # another endpoint succeeding must not reset strikes
    assert delays == [45.0, 90.0, 180.0, 300.0]
    assert "get_all_positions" in note

    # Ten quiet minutes with no 1015 resets the backoff.
    now[0] += brokers._TL_QUIET_RESET_SECONDS + 1
    brokers._tl_note_success()
    delay, _ = brokers._tl_note_rate_limit(exc, "get_quotes")
    assert delay == 45.0


def test_plain_429_pauses_next_call():
    import requests

    calls = []

    class TL:
        def get_quotes(self, instrument_id):
            calls.append(instrument_id)
            raise requests.HTTPError(
                "Received response: '{}' from https://demo.tradelocker.com/backend-api/trade/quotes: "
                "'429 Client Error: Too Many Requests for url'"
            )

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    with pytest.raises(BrokerApiError, match="HTTP 429"):
        client._call_with_retry(client._tl.get_quotes, 4709)
    with pytest.raises(BrokerApiError, match="cooling down"):
        client._call_with_retry(client._tl.get_quotes, 4690)
    assert calls == [4709]


def test_sdk_builtin_retry_is_disabled_on_client():
    from bot import brokers

    class DummyTL:
        def _retry_request(self, method, *args, **kwargs):
            raise AssertionError("the SDK retry wrapper should be replaced")

    tl = DummyTL()
    brokers._tl_disable_sdk_retry(tl)
    seen = []
    assert tl._retry_request(lambda value: seen.append(value) or value * 2, 21) == 42
    assert seen == [21]


def test_missing_market_is_cached_and_never_probed_variant_by_variant():
    """A market the broker does not list must not flood the API with probes."""
    calls = {"list": 0, "finder": []}

    class TL:
        def get_all_instruments(self):
            calls["list"] += 1
            return [{"tradableInstrumentId": 4663, "symbol": "SPX500"}]

        def get_instrument_id_from_symbol_name(self, name):
            calls["finder"].append(name)
            return 0

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._instrument_map_raw = None
    client._symbol_cache = {}
    client._symbol_specs_cache = {}
    client._symbol_fail_until = {}
    client._instrument_list_cache = None
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    with pytest.raises(BrokerApiError, match="instrument not found"):
        client._resolve_instrument_id("SOLUSD")
    with pytest.raises(BrokerApiError, match="Skipped for"):
        client._resolve_instrument_id("SOLUSD")
    assert calls["list"] == 1
    assert calls["finder"] == []

    # A listed market still resolves and reuses the same cached list.
    assert client._resolve_instrument_id("SPX500") == 4663
    assert calls["list"] == 1


# ------------------------------------------- broker chart candles for rules ---
def test_tradelocker_get_candles_reads_broker_history_and_drops_forming_bar(monkeypatch):
    now = 1_700_000_000.0
    tf_ms = 300_000
    cur_open = int(now * 1000 // tf_ms) * tf_ms
    closed_open = cur_open - tf_ms
    rows = []
    for i in range(5):
        t = closed_open - (4 - i) * tf_ms
        rows.append({"t": t, "o": 100.0 + i, "h": 101.0 + i, "l": 99.0 + i,
                     "c": 100.5 + i, "v": 10.0})
    # The still-forming bar must never reach a rule.
    rows.append({"t": cur_open, "o": 999.0, "h": 999.0, "l": 999.0, "c": 999.0, "v": 1.0})
    calls = []

    class TL:
        def get_price_history(self, instrument_id, resolution, lookback, start, end):
            calls.append({"id": instrument_id, "res": resolution, "start": start, "end": end})
            return [r for r in rows if start <= r["t"] < end]

        def max_price_history_rows(self):
            return 1000

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._symbol_cache = {}
    client._resolve_instrument_id = lambda symbol: 4663
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    monkeypatch.setattr("bot.brokers.time.time", lambda: now)

    bars = client.get_candles("NAS100", "5", 4)
    assert len(bars) == 4
    assert bars[-1]["t"] == closed_open and bars[-1]["c"] == 104.5
    assert all(b["t"] < cur_open for b in bars)
    assert calls and calls[0]["res"] == "5m" and calls[0]["id"] == 4663
    assert calls[0]["end"] == cur_open and calls[0]["start"] == cur_open - 8 * tf_ms
    # Same bar and same window: one broker call only (short cache).
    again = client.get_candles("NAS100", "5", 4)
    assert again == bars and len(calls) == 1
    # Next bar: new broker read, newest closed bar arrives.
    clock = {"t": now + 300.0}

    def tick():
        return clock["t"]

    monkeypatch.setattr("bot.brokers.time.time", tick)
    rows.append({"t": cur_open, "o": 104.5, "h": 105.0, "l": 104.0, "c": 104.8, "v": 3.0})
    bars2 = client.get_candles("NAS100", "5", 4)
    assert len(calls) == 2 and bars2[-1]["t"] == cur_open and bars2[-1]["c"] == 104.8


def test_tradelocker_get_candles_steps_back_over_a_closed_market_gap(monkeypatch):
    now = 1_700_000_000.0
    tf_ms = 60_000
    cur_open = int(now * 1000 // tf_ms) * tf_ms
    # The recent market is closed (no bars). Older bars exist and must be used.
    rows = [{"t": cur_open - (i + 1) * tf_ms, "o": 20.0, "h": 20.5, "l": 19.5,
             "c": 20.2, "v": 2.0} for i in range(180, 200)]
    calls = []

    class TL:
        def get_price_history(self, instrument_id, resolution, lookback, start, end):
            calls.append((start, end))
            return [r for r in rows if start <= r["t"] < end]

        def max_price_history_rows(self):
            return 1000

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._symbol_cache = {}
    client._resolve_instrument_id = lambda symbol: 7
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    monkeypatch.setattr("bot.brokers.time.time", lambda: now)

    bars = client.get_candles("NAS100", "1", 5)
    assert len(bars) == 5
    assert len(calls) >= 2                       # first windows had no data
    assert bars[-1]["t"] == cur_open - 181 * tf_ms
    assert all(b["t"] < cur_open for b in bars)


def test_tradelocker_get_candles_chunks_requests_when_history_is_short(monkeypatch):
    now = 1_700_000_000.0
    tf_ms = 60_000
    cur_open = int(now * 1000 // tf_ms) * tf_ms
    rows = [{"t": cur_open - (i + 1) * tf_ms, "o": 10.0, "h": 10.5, "l": 9.5,
             "c": 10.2, "v": 1.0} for i in range(6)]
    calls = []

    class TL:
        def get_price_history(self, instrument_id, resolution, lookback, start, end):
            calls.append((start, end))
            return [r for r in rows if start <= r["t"] < end]

        def max_price_history_rows(self):
            return 3

    client = object.__new__(TradeLockerBrokerClient)
    client._tl = TL()
    client._symbol_cache = {}
    client._resolve_instrument_id = lambda symbol: 7
    client._call_with_retry = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    monkeypatch.setattr("bot.brokers.time.time", lambda: now)

    bars = client.get_candles("EURUSD", "1", 5)
    assert len(bars) == 5 and len(calls) == 5       # one bar per chunk (max rows 3)
    assert [b["t"] for b in bars] == sorted(b["t"] for b in bars)
    assert bars[-1]["t"] == cur_open - tf_ms
    with pytest.raises(BrokerApiError, match="unsupported interval"):
        client.get_candles("EURUSD", "2", 5)

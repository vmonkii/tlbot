import pytest

import bot.brokers as brokers
from bot import vest
from bot.brokers import BrokerApiError, create_broker_client, normalize_broker_name


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(brokers, "_binance_last_price", lambda symbol: 60000.0)
    brokers.CryptoPaperBrokerClient._accounts.clear()
    brokers.CryptoPaperBrokerClient._positions.clear()
    vest.VestBrokerClient._browsers.clear()
    vest.VestBrokerClient._orders.clear()
    vest.VestBrokerClient._funds.clear()
    monkeypatch.delenv("VEST_SELECTORS_JSON", raising=False)
    monkeypatch.setenv("VEST_SELECTORS_FILE", "/nonexistent.json")


def test_aliases_and_symbol_mapping():
    for name in ("vest", "Vest Markets".replace(" ", "_"), "vestcapital"):
        assert normalize_broker_name(name) == "vest"
    assert vest.vest_symbol("BTCUSDT") == "BTC-PERP"
    assert vest.vest_symbol("eth-usd") == "ETH-PERP"
    assert vest.vest_symbol("SOL-PERP") == "SOL-PERP"


def test_dry_mode_simulates_and_never_opens_a_browser():
    client = create_broker_client("vest", {"email": "k@x.io", "password": "p", "mode": "dry"})
    assert not client.is_live
    out = client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="buy", quantity=0.01)
    assert out["mode"] == "dry" and out["broker"] == "vest"
    assert client.get_open_position(symbol="BTCUSDT")["qty"] == 0.01
    assert client.close_symbol_position(symbol="BTCUSDT")["status"] == "closed"
    assert vest.VestBrokerClient._browsers == {}


def test_live_mode_refuses_without_captured_selectors():
    client = create_broker_client("vest", {"email": "k@x.io", "password": "p", "mode": "live"})
    with pytest.raises(BrokerApiError):
        client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="buy", quantity=0.01)


class FakeBrowser:
    def __init__(self):
        self.calls = []
    def market_order(self, symbol, side, qty):
        self.calls.append((symbol, side, qty))
    def close_position(self, symbol):
        self.calls.append(("close", symbol)); return True


def _live_client(monkeypatch, fake):
    client = create_broker_client("vest", {"email": "k@x.io", "password": "p", "mode": "live"})
    monkeypatch.setattr(client, "_browser", lambda: fake)
    return client


def test_live_caps_and_throttle(monkeypatch):
    fake = FakeBrowser()
    client = _live_client(monkeypatch, fake)
    monkeypatch.setattr(vest, "MIN_SECONDS_BETWEEN_ORDERS", 0.0)
    monkeypatch.setattr(vest, "MAX_ORDERS_PER_MIN", 2)
    place = lambda q=0.01: client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="sell", quantity=q)
    assert place()["mode"] == "live" and fake.calls == [("BTC-PERP", "sell", 0.01)]
    with pytest.raises(BrokerApiError):
        place(vest.MAX_ORDER_QTY * 10)          # over the size cap -> nothing clicked
    assert len(fake.calls) == 1
    place()
    with pytest.raises(BrokerApiError):
        place()                                  # 3rd order inside a minute
    assert len(fake.calls) == 2


ALL_SELECTORS = {k: "x" for k in vest.REQUIRED_SELECTORS + vest.OPTIONAL_SELECTORS}


def test_auto_without_selectors_does_nothing():
    client = create_broker_client("vest", {"email": "k@x.io", "password": "p"})   # default = auto
    assert not client.is_live
    with pytest.raises(BrokerApiError):
        client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="buy", quantity=0.01)
    assert client.get_open_position(symbol="BTCUSDT") is None     # no simulated position either
    assert "NOT trading" in client.list_accounts()[0]["name"]


def _auto_client(monkeypatch, balance):
    fake = FakeBrowser()
    fake.balance = lambda: balance
    monkeypatch.setattr(vest, "load_selectors", lambda: dict(ALL_SELECTORS))
    client = create_broker_client("vest", {"email": "k@x.io", "password": "p"})
    monkeypatch.setattr(client, "_browser", lambda: fake)
    monkeypatch.setattr(vest, "MIN_SECONDS_BETWEEN_ORDERS", 0.0)
    return client, fake


def test_auto_trades_for_real_only_when_funded(monkeypatch):
    client, fake = _auto_client(monkeypatch, 500.0)
    assert client.is_live
    out = client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="buy", quantity=0.01)
    assert out["mode"] == "live" and fake.calls == [("BTC-PERP", "buy", 0.01)]


def test_auto_with_no_funds_never_clicks(monkeypatch):
    client, fake = _auto_client(monkeypatch, 0.0)
    assert not client.is_live
    with pytest.raises(BrokerApiError):
        client.place_market_order(account_id=None, account_spec=None, symbol="BTCUSDT", side="buy", quantity=0.01)
    assert fake.calls == [] and client.get_open_position(symbol="BTCUSDT") is None

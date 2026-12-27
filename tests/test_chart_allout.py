import asyncio
import unittest

from bot.allout import AllOutScanner
from bot.brain import Brain
from bot.models import UserConfig


class _Client:
    def get_last_price(self, symbol):
        return 3760.8


class TestChartSetupsInAllOut(unittest.TestCase):
    def setUp(self):
        self.sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(":memory:") if False else Brain("/tmp/test_chart_allout.db"),
                                {"exec": "paper", "scope": "all"})
        self.sc.running = True

    def test_universal_symbols(self):
        for name, want in (("MGC", "XAUUSD"), ("GC", "XAUUSD"), ("MGCM6", "XAUUSD"), ("GOLD", "XAUUSD"),
                           ("MNQ", "NAS100"), ("MES", "SPX500"), ("BTC", "BTCUSD"), ("MCL", "USOIL")):
            self.assertEqual(self.sc.resolve_market(name), want, name)
        self.assertIsNone(self.sc.resolve_market("NOPE"))

    def test_mgc_short_is_taken_as_xauusd(self):
        self.assertEqual(self.sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC"), "")
        said = []
        self.sc.notify = said.append
        asyncio.run(self.sc._drain_chart_queue(_Client()))
        p = self.sc.positions["XAUUSD"]
        self.assertEqual(p.side, -1)
        self.assertGreater(p.stop, p.entry)
        self.assertLess(p.target, p.entry)
        self.assertTrue(said and "took MGC SHORT as XAUUSD" in said[0])

    def test_second_setup_on_same_market_is_refused(self):
        self.assertEqual(self.sc.request_chart_entry("MGC", -1, 11.39), "")
        asyncio.run(self.sc._drain_chart_queue(_Client()))
        self.assertIn("already", self.sc.request_chart_entry("GOLD", 1, 5.0))


class TestBrokerAwareSymbols(unittest.TestCase):
    def _sc(self, broker):
        return AllOutScanner(1, UserConfig(broker=broker), Brain("/tmp/test_chart_allout.db"), {"exec": "paper", "scope": "all"})

    def test_tradovate_uses_futures_names(self):
        sc = self._sc("tradovate")
        self.assertEqual(sc.resolve_market("MGC"), "MGCM6")
        self.assertEqual(sc.resolve_market("GC"), "GCM6")
        self.assertEqual(sc.resolve_market("XAUUSD"), "MGCM6")
        self.assertEqual(sc.resolve_market("NAS100"), "MNQM6")

    def test_vest_keeps_its_own_names(self):
        sc = self._sc("vest")
        self.assertEqual(sc.resolve_market("BTC"), "BTCUSDT")
        self.assertIsNone(sc.resolve_market("MGC"))


def test_taken_chart_setup_sends_chart_photo(tmp_path, monkeypatch):
    from bot import setup_cards
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "photo.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    said = []
    sc.notify = said.append
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC") == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    p = sc.positions["XAUUSD"]
    assert said and "took MGC SHORT as XAUUSD" in said[0]
    assert len(calls) == 1
    got = calls[0]
    assert got["symbol"] == "XAUUSD" and got["setup_mode"] == "chart_setup"
    assert got["caught"] is True and got["side"] == -1 and got["chat_id"] == 1
    assert got["tf"] == p.tf
    assert got["entry"] == p.entry and got["stop"] == p.stop and got["target"] == p.target
    assert got["qty"] == p.qty and got["label"] == "MGC"
    # A skipped setup (market already has a trade) sends no photo.
    assert sc.request_chart_entry("XAUUSD", 1, 5.0, 2.0, "GOLD") != ""
    asyncio.run(sc._drain_chart_queue(Client()))
    assert len(calls) == 1


def test_reverse_entry_sends_chart_photo(tmp_path, monkeypatch):
    import time

    from bot import setup_cards
    from bot.allout import PaperTrade
    from bot.brain import Brain
    from bot.models import UserConfig

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "rev.db"),
                       {"exec": "paper", "scope": "all"})
    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    now = time.time()
    closed = PaperTrade("XAUUSD", "orb_retest_5m", 300, 1, 3760.0, 3750.0, 3790.0, 0.5, 0.0,
                        100.0, 5.0, 0.5, 1.0, now, 0.8, "note", False,
                        trail=10.0, initial_stop=3750.0)
    asyncio.run(sc._reverse(closed, 3750.0, now))
    p = sc.positions["XAUUSD"]
    assert p.side == -1
    assert len(calls) == 1
    got = calls[0]
    assert got["symbol"] == "XAUUSD" and got["setup_mode"] == "orb_retest_5m"
    assert got["caught"] is True and got["side"] == -1 and got["tf"] == 300
    assert got["entry"] == p.entry and got["stop"] == p.stop and got["qty"] == p.qty


def test_second_taken_trade_in_same_bar_gets_its_own_photo(tmp_path, monkeypatch):
    from bot import setup_cards
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "twice.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC") == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    first = sc.positions.pop("XAUUSD")
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC") == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    second = sc.positions["XAUUSD"]
    assert len(calls) == 2
    assert calls[0]["entry"] == first.entry and calls[1]["entry"] == second.entry
    assert calls[1]["qty"] == second.qty and calls[1]["label"] == "MGC"

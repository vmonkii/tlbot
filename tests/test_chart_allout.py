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

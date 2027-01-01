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


def test_chart_setup_keeps_the_timeframe_it_was_seen_on(tmp_path, monkeypatch):
    import time

    from bot import setup_cards
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "tf.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC", tf=300) == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    trade = sc.positions["XAUUSD"]
    assert trade.tf == 300 and calls[-1]["tf"] == 300
    # An old 6-tuple queue item still works and falls back to 15m.
    sc.positions.clear()
    sc._setup_photo_keys.clear()
    sc.chart_queue.append(("MGC", -1, 11.39, 2.0, "MGC", time.time()))
    asyncio.run(sc._drain_chart_queue(Client()))
    assert sc.positions["XAUUSD"].tf == 900 and calls[-1]["tf"] == 900


def test_chart_signals_and_pictures_use_the_strategy_timeframe(monkeypatch):
    import time
    from types import SimpleNamespace

    from bot import charts, tradingview

    bot = SimpleNamespace(_store=SimpleNamespace(
        get_user_config=lambda uid: SimpleNamespace(strategy=SimpleNamespace(timeframe_seconds=300))))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setitem(charts._state, "bot", bot)
    try:
        seen = {}

        def fake_signal(name, tf_min=15):
            seen["tf_min"] = tf_min
            return {"score": 80, "side": 1, "kind": "setup", "tf": tf_min * 60, "tf_min": tf_min,
                    "tv_symbol": "BTCUSDT", "bucket": 1, "at": int(time.time()),
                    "price": 100.0, "entry": 100.0, "stop": 98.0, "target": 104.0}

        monkeypatch.setattr(tradingview, "signal", fake_signal)
        monkeypatch.setattr(charts, "watchlist", lambda: ["BTC"])
        monkeypatch.setattr(charts, "market_is_open", lambda name: True)
        seen_bars = []
        monkeypatch.setattr(charts, "chart_picture",
                            lambda name, uid, **kw: seen_bars.append(kw.get("bar")) or b"png")
        found = charts.cleanest(limit=1, uid=123)
        assert seen["tf_min"] == 5 and seen_bars == [300]
        caption = found[0][0]
        assert "(TradingView 5m)" in caption and "interval=5" in caption
    finally:
        charts._state["bot"] = None


def test_chart_setup_keeps_its_side_after_reversing_losses(tmp_path, monkeypatch):
    import time

    from bot import discovery

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    now = time.time()
    rows = {}
    for k in range(4):
        rows[str(k)] = {
            "trade_id": k, "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300,
            "side": -1, "r": -1.0, "win": False, "big_loss": True,
            "opposite_side": "LONG", "opposite_r": 1.5, "opposite_mfe_r": 1.8,
            "opposite_hit_1r": True, "opposite_target_hit": True,
            "opposite_stop_hit": False, "opposite_note": "Opposite LONG would hit +1.5R.",
            "closed_at": now - 3 * 86400 - k * 300, "reflected_at": now,
        }
    discovery._write_json(discovery.reflection_path(),
                          {"schema": 1, "users": {"1": {"trades": rows, "updated": now}}})

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "flip.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    said = []
    sc.notify = said.append
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC", tf=300) == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    p = sc.positions["XAUUSD"]
    assert p.side == -1                     # never fade or flip a chart setup
    assert p.stop > p.entry > p.target
    assert p.flip_from_side == 0
    assert "opposite-side flip" not in p.note
    assert said and "took MGC SHORT as XAUUSD" in said[0]


def test_chart_setup_skips_when_daily_plan_blocks_it(tmp_path, monkeypatch):
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "plan.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    said = []
    sc.notify = said.append
    monkeypatch.setattr(sc.brain, "paper_rank",
                        lambda *a, **k: (None, 0.0, "daily plan skips chart_setup (setup)"))
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC", tf=300) == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    assert "XAUUSD" not in sc.positions
    assert said and "daily plan skips chart_setup" in said[-1]


def test_chart_setup_still_trades_small_when_rank_has_no_edge(tmp_path, monkeypatch):
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "weak.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    said = []
    sc.notify = said.append
    monkeypatch.setattr(sc.brain, "paper_rank",
                        lambda *a, **k: (None, 0.0, "weak learned stats: rank last"))
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC", tf=300) == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    assert "XAUUSD" in sc.positions
    assert sc.positions["XAUUSD"].multiplier == 0.25


def test_scaled_percent_risk_sets_the_real_order_size(tmp_path, monkeypatch):
    from bot.brain import Brain
    from bot.models import UserConfig

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    cfg = UserConfig(broker="tradelocker")
    cfg.strategy.risk_mode = "pct"
    cfg.strategy.risk_value = 1.25
    cfg.strategy.min_risk_percent = 1.25
    cfg.strategy.max_risk_percent = 1.25
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "size.db"), {"exec": "paper", "scope": "all"})
    monkeypatch.setattr(sc, "_equity", lambda: 1400.0)
    sc.net = 0.0
    # EURUSD: a 1-pip (0.0001) stop is $10 per lot at value 100000.
    # 0.25x of the 1.25% plan = 0.3125% of $1400 = $4.375 -> 0.44 lots (not 1.75).
    qty, why = sc._size("EURUSD", 1.10, 1.1001, 0.0, 100000.0, 0.3125)
    assert abs(qty - 0.44) < 1e-9 and why == ""
    full, _ = sc._size("EURUSD", 1.10, 1.1001, 0.0, 100000.0, 1.25)
    assert abs(full - 1.75) < 1e-9


def test_scanner_gate_skips_a_setup_losing_on_the_latest_replay(tmp_path, monkeypatch):
    import time

    from bot import live_validation
    from bot.brain import Brain
    from bot.models import UserConfig

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "gate.db"),
                       {"exec": "paper", "scope": "all"})
    now = time.time()
    monkeypatch.setattr(live_validation, "fresh_check",
                        lambda *a, **k: {"n": 30, "exp_r": -0.4, "recent_exp_r": -0.2, "status": "fail"})
    why = asyncio.run(sc._replay_gate("BTCUSD", "volume_breakout_15m", 900, now))
    assert "loses -0.40R over 30 trades" in why
    # Cached for an hour: no second replay.
    monkeypatch.setattr(live_validation, "fresh_check",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not replay")))
    assert asyncio.run(sc._replay_gate("BTCUSD", "volume_breakout_15m", 900, now + 60)) == why
    monkeypatch.setattr(live_validation, "fresh_check",
                        lambda *a, **k: {"n": 30, "exp_r": 0.3, "recent_exp_r": 0.1, "status": "strong"})
    assert asyncio.run(sc._replay_gate("EURUSD", "supertrend_ema200", 3600, now)) == ""
    monkeypatch.setattr(live_validation, "fresh_check", lambda *a, **k: None)
    assert asyncio.run(sc._replay_gate("XAUUSD", "turn_of_month", 86400, now)) == ""


def test_chart_entry_keeps_sub_one_r_target(tmp_path):
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "sub1r.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    assert sc.request_chart_entry("XAUUSD", 1, 10.0, 0.5, "stop hunt") == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    p = sc.positions["XAUUSD"]
    rr = abs(p.target - p.entry) / abs(p.entry - p.stop)
    assert 0.4 < rr < 0.6


def test_chart_setup_with_atr_trail_config_still_gets_a_trail(tmp_path):
    # Live config trails in ATR units. Chart setup alerts carry no ATR: the
    # scanner must fall back to the R trail instead of leaving trail=0.
    from bot.models import StrategySettings

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    cfg = UserConfig(broker="tradelocker")
    cfg.strategy = StrategySettings.from_dict({
        "trailing_mode": "atr", "trailing_value": 1.5,
        "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
        "trailing_lock_mode": "r", "trailing_lock_value": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    })
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "atrchart.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    assert sc.request_chart_entry("MGC", -1, 11.39, 2.0, "MGC") == ""
    asyncio.run(sc._drain_chart_queue(Client()))
    p = sc.positions["XAUUSD"]
    risk = abs(p.entry - p.initial_stop)
    assert risk > 0 and p.trail > 0 and p.activate > 0
    # Normal R trail, never the old tight +0.10R protection that cut winners.
    assert abs(p.trail - 0.8 * risk) < 1e-6
    assert p.activate >= risk - 1e-6
    assert p.lock == 0


def test_unvalidated_strategy_label_never_takes_a_trade(tmp_path):
    from bot.brain import Brain
    from bot.models import UserConfig

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "gate_chart.db"),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    assert sc.request_chart_entry("EURUSD", 1, 0.005, 2.0,
                                  "poi EURUSD ob_edge 15m", tf=900) == ""
    said = []
    sc.notify = said.append
    asyncio.run(sc._drain_chart_queue(_Client()))
    assert not sc.positions
    assert said and "not on the profitable list" in said[0]


def test_chart_pictures_have_no_bot_trade_button():
    import time

    from bot import charts

    s = {"side": 1, "at": int(time.time()), "tf": 900, "kind": "order block zone"}
    assert charts._setup_buttons("BTCUSD", s) is None
    markup = charts._chart_buttons("BTCUSD", s, bar=900)
    texts = [b.get("text", "") for row in markup["inline_keyboard"] for b in row]
    assert all("Trade" not in t and "Confirm" not in t for t in texts)


def test_fresh_alerts_never_auto_trade(monkeypatch):
    import time
    from types import SimpleNamespace

    from bot import charts

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    charts._state["sent"].clear()
    charts._state["bot"] = SimpleNamespace(_store=SimpleNamespace(
        get_user_config=lambda uid: SimpleNamespace(strategy=SimpleNamespace(timeframe_seconds=300))))
    called = []
    monkeypatch.setattr(charts, "active_watchlist", lambda: ["BTC"])
    monkeypatch.setattr(charts, "market_is_open", lambda name: True)
    monkeypatch.setattr(charts, "_safe_signal", lambda name: {
        "name": name, "side": 1, "kind": "trend pullback", "score": 90,
        "tf": 300, "tf_min": 5, "bucket": int(time.time() // 300),
        "at": int(time.time()), "tv_symbol": "BINANCE:BTCUSDT",
        "price": 100.0, "entry": 100.0, "stop": 98.0, "target": 104.0,
        "rating": 0.5, "rsi": 55.0, "atr": 1.0,
    })
    monkeypatch.setattr(charts, "chart_picture", lambda *a, **k: b"png")
    monkeypatch.setattr(charts, "_collect_positions", lambda uid: [])
    monkeypatch.setattr(charts, "_chart_buttons", lambda *a, **k: {"inline_keyboard": []})
    monkeypatch.setattr(charts, "_tv_caption", lambda *a, **k: "caption")
    monkeypatch.setattr(charts, "engine_running", lambda: True)
    monkeypatch.setattr(charts, "_setup_buttons", lambda *a, **k: {"inline_keyboard": [[{"text": "x"}]]})
    monkeypatch.setattr(charts, "auto_enter", lambda *a, **k: called.append(a) or "")
    try:
        found = charts.fresh_alerts()
        assert len(found) == 1
        assert called == []
    finally:
        charts._state["bot"] = None


def test_active_scope_and_charts_use_only_running_allout_selections(monkeypatch):
    from types import SimpleNamespace

    from bot import charts

    class Sc:
        running = True
        markets = {"XAUUSD": "metals", "NAS100": "indices"}
        tfs = [300, 900]
        _picks = True
        modes = ("ema_pb_5m_22_24",)
        positions = {}

    sc = Sc()

    class Mgr:
        def allout_scanner(self, uid):
            return sc

        def status(self, uid):
            return SimpleNamespace(running=True, allout=True, position="flat")

    bot = SimpleNamespace(_manager=Mgr(), _store=SimpleNamespace(get_user_config=lambda uid: None))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    old = charts._state.get("bot")
    charts._state["bot"] = bot
    called = []
    monkeypatch.setattr(charts.tradingview, "chart_image",
                        lambda name, **kw: called.append((name, kw)) or b"png")
    try:
        scope = charts.active_scope()
        assert scope["active"] is True and scope["engine"] == "allout"
        assert scope["markets"] == ["XAUUSD", "NAS100"]
        assert list(scope["setups"]) == ["ema_pb_5m_22_24"]
        assert scope["timeframes"] == [300, 900]
        assert charts.active_watchlist() == ["XAUUSD", "NAS100"]
        assert charts._bar() == 300
        out = charts.active_charts(2)
        assert len(out) == 2
        assert [c[0] for c in called] == ["XAUUSD", "NAS100"]
        assert called[0][1]["interval"] == "5" and called[1][1]["interval"] == "15"
        assert called[0][1]["signal"]["setup"].startswith("Active allout")
        assert "ema_pb_5m_22_24" in out[0][0] and "5m" in out[0][0] and "15m" in out[1][0]
        assert "No generic setup" in out[0][0]
    finally:
        charts._state["bot"] = old

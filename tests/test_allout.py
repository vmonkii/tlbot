import asyncio

import pytest
from bot.allout import AllOutScanner, resolve_execution
from bot.models import UserConfig

def test_allout_import():
    assert AllOutScanner is not None

def test_allout_scanner_init():
    config = UserConfig()
    settings = {'exec': 'paper', 'style': 'all', 'scope': 'all', 'trail': 'on'}
    plan = resolve_execution(config, settings)
    assert plan is not None


def test_allout_rapid_style_runs_tested_timeframes_and_seeds_them(monkeypatch):
    import asyncio

    from bot import tradingview
    from bot.allout import AllOutScanner
    from bot.brain import Brain

    config = UserConfig()
    settings = {'exec': 'paper', 'style': 'rapid', 'scope': 'all', 'legacy_modes': True}
    plan = resolve_execution(config, settings)
    scanner = AllOutScanner(1, config, Brain("/tmp/test_allout_rapid.db"), settings, plan=plan)
    assert scanner.modes == ('false_sweep_reversal', 'ifvg_inversion', 'iob_inversion',
                             'ny_orb_1m_trail', 'rapid_orb_ny', 'rapid_vwap_reversion',
                             'rapid_fx_vwap_fade', 'rapid_rsi2_scalp', 'rapid_zscore_scalp')
    assert scanner.tfs == [60, 300, 900]
    symbol = next(iter(scanner.markets))
    monkeypatch.setattr(tradingview, "history_closes", lambda *a, **k: [100.0] * 120)
    asyncio.run(scanner._seed_public(symbol, 100.0))
    assert scanner._engines[(symbol, 300)].bars_ready() == 120
    assert scanner._engines[(symbol, 900)].bars_ready() == 120


def test_brain_allout_defaults_and_old_settings_upgrade(tmp_path):
    import json

    from bot.brain import (
        ALLOUT_DEFAULTS_VERSION, DEFAULT_ALLOUT_SLOTS, DEFAULT_ALLOUT_SYMBOLS,
        DEFAULT_ALLOUT_TIMEFRAMES, Brain,
    )

    brain = Brain(tmp_path / "brain.db")
    ao = brain.settings(1)["allout"]
    assert ao["on"] is True
    assert ao["slots"] == DEFAULT_ALLOUT_SLOTS == 7
    assert ao["symbols"] == DEFAULT_ALLOUT_SYMBOLS == [
        "NAS100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD", "USDJPY"]
    assert ao["timeframes"] == DEFAULT_ALLOUT_TIMEFRAMES == [60, 300, 900]
    assert ao["legacy_modes"] is False and ao["setups"] == []
    assert ao["defaults_version"] == ALLOUT_DEFAULTS_VERSION == 4

    # Old stored defaults move once to the active plan (7 markets, 7 slots).
    old_default = {"allout": {"on": False, "symbols": [], "timeframes": [5, 15, 30, 60],
                              "slots": 1, "style": "all", "setups": [], "scope": "all",
                              "defaults_version": 3}}
    with brain._conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(user_id, json) VALUES(?, ?)",
                  (2, json.dumps(old_default)))
    got = brain.settings(2)["allout"]
    assert got["symbols"] == DEFAULT_ALLOUT_SYMBOLS
    assert got["timeframes"] == DEFAULT_ALLOUT_TIMEFRAMES
    assert got["slots"] == 7
    assert got["on"] is True
    assert got["legacy_modes"] is False

    # A custom old setup is also moved once to the active plan.
    old_custom = {"allout": {"on": True, "symbols": [], "timeframes": [5, 15, 30, 60],
                             "slots": 1, "style": "rapid", "setups": ["ifvg_inversion"],
                             "scope": "market", "defaults_version": 3}}
    with brain._conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(user_id, json) VALUES(?, ?)",
                  (3, json.dumps(old_custom)))
    kept = brain.settings(3)["allout"]
    assert kept["setups"] == [] and kept["style"] == "all"
    assert kept["scope"] == "all" and kept["slots"] == 7
    assert kept["legacy_modes"] is False


def test_default_allout_routes_symbols_per_broker(tmp_path):
    from bot.brain import Brain, DEFAULT_ALLOUT_SYMBOLS

    defaults = Brain(tmp_path / "brain.db").settings(1)["allout"]
    tl = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "tl.db"),
                       {**defaults, "exec": "paper"})
    assert list(tl.markets) == [
        "US100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD", "USDJPY",
    ]
    assert tl.max_open == 7
    assert tl.modes == ()            # active plan: only the 9 chart/atm rules trade
    assert tl.tfs == [60, 300, 900]
    assert tl.resolve_market("NAS100.PRO") == "US100"
    assert tl.resolve_market("MES1") == "SPX500"
    assert tl.resolve_market("GOLD") == "XAUUSD"

    tv = AllOutScanner(1, UserConfig(broker="tradovate"), Brain(tmp_path / "tv.db"),
                       {**defaults, "exec": "paper"})
    # Tradovate has no JPY future in the catalog, so USDJPY is not listed there.
    assert list(tv.markets) == [
        "MNQM6", "MESM6", "MYMM6", "MGCM6", "M6EM6", "M6BM6",
    ]
    assert tv.resolve_market("SPX500") == "MESM6"
    assert tv.resolve_market("NAS100.PRO") == "MNQM6"
    assert tv.resolve_market("GOLD") == "MGCM6"
    assert tv.resolve_market("MES1") == "MESM6"

    paper = AllOutScanner(1, UserConfig(broker="crypto_paper"), Brain(tmp_path / "cp.db"),
                          {**defaults, "exec": "paper"})
    assert {"BTCUSDT", "ETHUSDT", "SOLUSDT"} <= set(paper.markets)
    assert paper.modes == ()         # no crypto rules in the active plan
    assert len(DEFAULT_ALLOUT_SYMBOLS) == 7


def test_custom_allout_timeframes_keep_each_setup_on_its_tested_bar_size(tmp_path):
    from bot.brain import Brain
    from bot.desk_strategies import MODE_TIMEFRAMES

    cfg = UserConfig(broker="tradelocker")
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "custom.db"),
                       {"exec": "paper", "scope": "all", "style": "all", "legacy_modes": True,
                        "timeframes": [1, 5, 30, 60, 300, 900, 3600],
                        "symbols": ["ETHUSDT"]})
    assert sc.custom_tfs is True
    # 1s/5s/30s have no setup tested on them; they are dropped, never forced onto modes.
    assert sc.tfs == [60, 300, 900, 3600]
    assert sc._modes_for_tf(1) == ()
    assert sc._modes_for_tf(5) == ()
    assert sc._modes_for_tf(30) == ()
    assert sc._modes_for_tf(60) == tuple(
        m for m in sc.modes if MODE_TIMEFRAMES.get(m, 60) == 60)
    assert sc._modes_for_tf(300) == tuple(
        m for m in sc.modes if MODE_TIMEFRAMES.get(m, 300) == 300)
    assert sc._modes_for_tf(900) == tuple(
        m for m in sc.modes if MODE_TIMEFRAMES.get(m, 900) == 900)
    assert set(sc._modes_for_tf(60)) != set(sc.modes)
    for mode in sc._modes_for_tf(60):
        assert MODE_TIMEFRAMES.get(mode, 300) == 60
    snap = sc.snapshot
    assert snap.allout_timeframes == (60, 300, 900, 3600)
    assert snap.allout_slots == len(sc.markets) * sum(
        len(sc._modes_for_tf(tf)) for tf in sc.tfs)

    # A 15m setup must never appear in the 1m scan list.
    if "volume_breakout_15m" in sc.modes:
        assert "volume_breakout_15m" not in sc._modes_for_tf(60)
        assert "volume_breakout_15m" in sc._modes_for_tf(900)

    # The default list keeps each setup on its tested bar size.
    plain = AllOutScanner(1, cfg, Brain(tmp_path / "plain.db"),
                          {"exec": "paper", "scope": "all", "style": "all", "legacy_modes": True,
                           "symbols": ["ETHUSDT"]})
    assert plain.custom_tfs is False
    assert plain.tfs == sorted({MODE_TIMEFRAMES.get(m, 300) for m in plain.modes})
    assert {60, 300, 900} <= set(plain.tfs)
    assert plain._modes_for_tf(1) == ()
    assert plain._modes_for_tf(900) == tuple(
        m for m in plain.modes if MODE_TIMEFRAMES.get(m, 900) == 900)

    # An explicit /allout tf with the default values still counts as custom,
    # but still runs every setup only on its tested bar size.
    forced = AllOutScanner(1, cfg, Brain(tmp_path / "forced.db"),
                           {"exec": "paper", "scope": "all", "style": "all", "legacy_modes": True,
                            "timeframes": [60, 300, 900], "timeframes_custom": True,
                            "symbols": ["ETHUSDT"]})
    assert forced.custom_tfs is True and forced.tfs == [60, 300, 900]
    assert forced._modes_for_tf(60) == tuple(
        m for m in forced.modes if MODE_TIMEFRAMES.get(m, 60) == 60)
    assert forced._modes_for_tf(60) != forced.modes


class _AdoptClient:
    """Broker stub with open positions, quotes and a close endpoint."""

    def __init__(self, rows, prices):
        self.rows = [dict(r) for r in rows]
        self.prices = dict(prices)
        self.closed = []

    def list_open_positions(self, account_id=None):
        return [dict(r) for r in self.rows]

    def get_open_position(self, account_id=None, symbol=None):
        for row in self.rows:
            if row.get("symbol") == symbol:
                return {"qty": row["qty"], "side": row["side"], "entry_price": row["entry_price"]}
        return None

    def get_last_price(self, symbol):
        return self.prices[symbol]

    def _resolve_instrument_id(self, symbol):
        return {"EURUSD": 11, "AUDUSD": 12}[symbol]

    def close_symbol_position(self, account_id=None, symbol=None):
        self.closed.append(symbol)
        self.rows = [r for r in self.rows if r.get("symbol") != symbol]
        return {"closed": True}


def _real_allout_scanner(tmp_path, symbols=("EURUSD",), **settings_overrides):
    from bot.allout import AllOutScanner, ExecPlan
    from bot.brain import Brain

    cfg = UserConfig(
        broker="tradelocker",
        credentials={"environment": "demo", "selected_environment": "demo"},
        account_id="2284270", account_spec="HEROFX#5",
    )
    settings = {"scope": "all", "style": "all", "symbols": list(symbols),
                "timeframes": [60, 300, 900]}
    settings.update(settings_overrides)
    plan = ExecPlan("demo", account_id="2284270", account_spec="HEROFX#5", broker="tradelocker")
    return AllOutScanner(1, cfg, Brain(tmp_path / "adopt.db"), settings, plan=plan)


def test_allout_scan_adopts_open_position_and_trails_it(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path)
    client = _AdoptClient(
        [{"symbol": "EURUSD", "instrument_id": 11, "qty": 0.5, "side": "buy",
          "entry_price": 1.05, "opened_at": None, "stop_loss": None, "take_profit": None}],
        {"EURUSD": 1.10},
    )
    sc._client = client
    asyncio.run(sc._scan(client))

    trade = sc.positions["EURUSD"]
    assert trade.side == 1 and trade.qty == 0.5 and trade.entry == 1.05
    assert trade.mode == "adopted" and trade.tf == 0
    assert trade.flip is False
    assert 0 < trade.stop < 1.10
    assert trade.trail > 0 and trade.activate > 0
    assert trade.sent_stop == 0.0          # protective stop is pushed to the broker
    snap = sc.snapshot
    assert snap.position.startswith("long")
    assert snap.stop_loss_price == trade.stop
    assert snap.active_mode == "adopted" and snap.active_tf == 0
    assert "1 open" not in snap.position

    # A second pass never duplicates or replaces the adopted trade.
    sc._pos_check_at = 0.0
    asyncio.run(sc._adopt_open_positions(client, time.time() + 10))
    assert sc.positions["EURUSD"] is trade


def test_allout_adopted_trade_closes_on_stop_and_books(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path)
    client = _AdoptClient(
        [{"symbol": "EURUSD", "instrument_id": 11, "qty": 0.5, "side": "buy",
          "entry_price": 1.10, "opened_at": None, "stop_loss": None, "take_profit": None}],
        {"EURUSD": 1.10},
    )
    sc._client = client
    now = time.time()
    asyncio.run(sc._adopt_open_positions(client, now))
    trade = sc.positions["EURUSD"]
    # Quote drops below the adopted stop: the scanner closes it on the broker.
    client.prices["EURUSD"] = trade.stop - 0.001
    asyncio.run(sc._tick("EURUSD", client.prices["EURUSD"], now + 1))
    assert "EURUSD" not in sc.positions
    assert client.closed == ["EURUSD"]
    assert sc.last_exit == "stop"


def test_allout_adopts_position_outside_market_list_only_while_open(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path, symbols=("EURUSD",))
    client = _AdoptClient(
        [{"symbol": "AUDUSD", "instrument_id": 12, "qty": 1000.0, "side": "sell",
          "entry_price": 0.66, "stop_loss": 0.67, "take_profit": 0.64, "opened_at": None}],
        {"AUDUSD": 0.65},
    )
    sc._client = client
    now = time.time()
    asyncio.run(sc._adopt_open_positions(client, now))
    trade = sc.positions["AUDUSD"]
    assert trade.side == -1 and trade.stop == 0.67 and trade.sent_stop == 0.67
    assert trade.target == 0.64 and trade.flip is False
    assert "AUDUSD" in sc.markets and "AUDUSD" in sc._manage_only

    # The broker closed the position: the next tick books it and releases the market.
    client.rows.clear()
    asyncio.run(sc._tick("AUDUSD", 0.65, now + 1))
    assert "AUDUSD" not in sc.positions
    sc._release_manage_only()
    assert "AUDUSD" not in sc.markets and "AUDUSD" not in sc._manage_only


def test_allout_pushes_trailing_stop_with_tradelocker_signature(tmp_path):
    import time

    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path)
    calls = []

    class _ModClient:
        def modify_position_stop_loss(self, *, account_id, symbol, side, new_stop_price):
            calls.append((account_id, symbol, side, new_stop_price))
            return {"modified": True, "modified_positions": 1, "new_stop_price": new_stop_price}

    sc._client = _ModClient()
    p = PaperTrade("EURUSD", "adopted", 0, 1, 1.05, 1.04, None, 0.5, 0.0, 100000.0, 0.0, 0.5,
                   1.0, time.time(), 0.0, "test", False, trail=0.005, best=1.05, sent_stop=1.04)
    p.stop = 1.045
    asyncio.run(sc._push_stop(p, time.time() + 10))
    assert calls == [("2284270", "EURUSD", 1, 1.045)]
    assert p.sent_stop == 1.045


def test_one_setup_one_market_option_still_works(tmp_path):
    from bot.brain import Brain, DEFAULT_ALLOUT_SYMBOLS

    cfg = UserConfig(broker="tradelocker")
    cfg.strategy.symbol = "XAUUSD"
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "one.db"),
                       {"exec": "paper", "scope": "market",
                        "setups": ["false_sweep_reversal"],
                        "symbols": list(DEFAULT_ALLOUT_SYMBOLS)})
    assert sc.markets == {"XAUUSD": "metals"}
    assert sc.modes == ("false_sweep_reversal",)
    assert sc.tfs == [300]


def test_default_exits_and_legacy_upgrade(tmp_path):
    from bot.brain import Brain
    from bot.instruments import route_config_symbol
    from bot.models import StrategySettings
    from bot.telegram_app import _allout_exit_text, _allout_symbols_text, _allout_tfs_text

    cfg = UserConfig(broker="tradelocker")
    cfg.strategy.symbol = "XAUUSD"
    assert cfg.strategy.stop_loss_points == 0.0
    assert cfg.strategy.take_profit_points == 0.0
    assert cfg.strategy.timeframe_seconds == 300
    assert cfg.strategy.trailing_mode == "r"
    assert cfg.strategy.trailing_value == 0.8
    assert cfg.strategy.trailing_activation_mode == "r"
    assert cfg.strategy.trailing_activation_value == 1.0
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "exits.db"),
                       {"exec": "paper", "scope": "market", "symbols": ["XAUUSD"]})
    trail, act, lock = sc._trail_rules("XAUUSD", 2000.0, stop_price=1990.0, atr=8.0)
    assert trail == pytest.approx(8.0)
    assert act == pytest.approx(10.0)
    assert lock == 0.0

    legacy = StrategySettings.from_dict({
        "stop_loss_points": 10.0, "take_profit_points": 20.0,
        "timeframe_seconds": 3,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 1.0, "trailing_mode": "points",
        "trailing_value": 0.0, "trailing_activation_mode": "points",
        "trailing_activation_value": 0.0, "trailing_lock_mode": "points",
        "trailing_lock_value": 0.0,
    })
    assert legacy.stop_loss_points == 0.0 and legacy.take_profit_points == 0.0
    assert legacy.trailing_mode == "r" and legacy.trailing_value == 0.8
    assert legacy.timeframe_seconds == 300
    cfg2 = UserConfig(broker="tradelocker")
    cfg2.strategy = legacy
    sc2 = AllOutScanner(1, cfg2, Brain(tmp_path / "legacy.db"),
                        {"exec": "paper", "scope": "market", "symbols": ["XAUUSD"]})
    assert sc2._trail_rules("XAUUSD", 2000.0, stop_price=1990.0, atr=8.0) == pytest.approx((8.0, 10.0, 0.0))
    assert "setup structural stop" in sc2._exit_summary()
    assert "no fixed TP" in sc2._exit_summary()
    assert "trail 0.8R after +1R" in sc2._exit_summary()

    text = _allout_exit_text(cfg, {"trail": True})
    assert "setup structural stop" in text and "no fixed TP" in text
    assert "trail 0.8R after +1R" in text
    assert "US100" in _allout_symbols_text(["SPX500", "NAS100", "XAUUSD"], "tradelocker")
    assert "MESM6" in _allout_symbols_text(["SPX500", "NAS100", "XAUUSD"], "tradovate")
    assert "1m (60s)" in _allout_tfs_text([60, 300, 900])

    # The same broker routing applies to the normal single-strategy settings.
    g = UserConfig(broker="tradelocker")
    g.strategy.symbol = "MESM6"
    assert route_config_symbol(g, "tradelocker") is True
    assert g.strategy.symbol == "SPX500"
    g.strategy.symbol = "GOLD"
    assert route_config_symbol(g, "tradelocker") is True
    assert g.strategy.symbol == "XAUUSD"
    g.strategy.symbol = "NAS100"
    assert route_config_symbol(g, "tradovate") is True
    assert g.strategy.symbol == "MNQM6"


def test_allout_min_pf_drops_unknown_and_below_threshold_setups(tmp_path):
    from bot.brain import Brain
    from bot.desk_strategies import get_strategy
    from bot.models import UserConfig

    cfg = UserConfig(broker="tradelocker")
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "pf.db"),
                       {"exec": "paper", "scope": "all", "style": "all", "legacy_modes": True,
                        "min_pf": 1.2, "symbols": ["ETHUSDT"]})
    assert "ronin_range_choch" not in sc.modes       # no known PF -> dropped by the filter
    assert "orb_retest_5m" not in sc.modes           # PF 0.959 < 1.2
    assert "donchian20_trail" in sc.modes            # PF 2.14
    assert all(float((get_strategy(m).get("metrics") or {}).get("profit_factor") or 0) >= 1.2
               for m in sc.modes)

    # An explicit pick with no known PF is refused instead of silently bypassing min PF.
    with pytest.raises(ValueError):
        AllOutScanner(1, cfg, Brain(tmp_path / "pf2.db"),
                      {"exec": "paper", "scope": "markets", "setups": ["ronin_range_choch"],
                       "min_pf": 1.0, "symbols": ["ETHUSDT"]})
    # A low-PF pick below the threshold is refused too.
    with pytest.raises(ValueError):
        AllOutScanner(1, cfg, Brain(tmp_path / "pf3.db"),
                      {"exec": "paper", "scope": "markets", "setups": ["orb_retest_5m"],
                       "min_pf": 1.2, "symbols": ["ETHUSDT"]})


def test_setup_photos_fire_only_for_the_taken_trade(tmp_path, monkeypatch):
    import time

    from bot import setup_cards
    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path)
    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    now = time.time()

    def mk(mode, tf, side):
        return PaperTrade("EURUSD", mode, tf, side, 1.10, 1.09, 1.12, 0.5, 0.0,
                          100000.0, 0.0, 0.5, 1.0, now, 0.8, "note", False)

    best = mk("orb_retest_5m", 300, 1)
    other = mk("ny_orb_1m_trail", 60, 1)
    # Not taken: no photo for any setup, even the best one.
    sc._notify_setup_photos("EURUSD", [(2.0, best), (1.0, other)], best, caught=False,
                            note="all slots are in use")
    assert calls == []
    # Taken: one photo, for the taken trade only. Seen-only setups stay silent.
    sc._notify_setup_photos("EURUSD", [(2.0, best), (1.0, other)], best, caught=True)
    assert len(calls) == 1
    caught = calls[0]
    assert caught["setup_mode"] == "orb_retest_5m"
    assert caught["caught"] is True and caught["tf"] == 300 and caught["chat_id"] == 1
    # The same trade on the same bar bucket never sends a second photo.
    sc._notify_setup_photos("EURUSD", [(2.0, best), (1.0, other)], best, caught=True)
    assert len(calls) == 1


def test_closed_market_pauses_chart_entry_and_does_not_spam(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path)
    sc.running = True
    said = []
    sc.notify = said.append
    orders = []

    class Client:
        def market_is_closed(self, symbol):
            return True

        def place_market_order(self, **kwargs):
            orders.append(kwargs)
            return {"ok": True}

    sc._client = Client()
    assert sc.request_chart_entry("EURUSD", -1, 0.005, 2.0, "EUR/USD") == ""
    assert sc.request_chart_entry("EURUSD", -1, 0.005, 2.0, "EUR/USD") == ""
    asyncio.run(sc._drain_chart_queue(sc._client))
    assert orders == [] and "EURUSD" not in sc.positions
    assert said == []                       # closed markets pause silently, no Telegram spam
    assert "market is closed" in sc.skip.lower()
    assert time.time() + 30 < sc._closed_until["EURUSD"] <= time.time() + 90
    # A fresh chart setup during the pause is refused at once and not queued.
    msg = sc.request_chart_entry("EURUSD", 1, 0.005, 2.0, "EUR/USD")
    assert "closed" in msg
    assert len(sc.chart_queue) == 0


def test_closed_market_order_rejection_sets_short_retry(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    import bot.margin as margin
    from bot.brokers import BrokerApiError

    sc = _real_allout_scanner(tmp_path)

    class Client:
        handles_margin = False

        def place_market_order(self, **kwargs):
            raise BrokerApiError("EUR/USD: market is closed; trading is not allowed now. Try again when the market opens.")

    sc._client = Client()

    async def fake_position(symbol):
        return True, 0.0, 0, 0.0

    async def fake_refresh(now):
        return None

    sc._broker_position = fake_position
    sc._refresh_balance = fake_refresh
    monkeypatch.setattr(margin, "margin_per_unit", lambda *a, **k: 1.0)
    monkeypatch.setattr(margin, "cap_qty_by_margin", lambda qty, *a, **k: qty)
    trade = SimpleNamespace(symbol="EURUSD", mode="chart_setup", qty=0.01, stop=1.09,
                            target=1.12, risk_money=1.0, side=-1, cost=0.0)
    before = time.time()
    assert asyncio.run(sc._open_real(trade, 1.10, before)) is None
    assert "retry in 5 minutes" not in sc.skip.lower()
    assert "market is closed" in sc.skip.lower()
    assert before + 50 <= sc._closed_until["EURUSD"] <= before + 90
    assert before + 50 <= sc._failed_until["EURUSD"] <= before + 90


def test_rate_limit_error_does_not_drop_market_or_block_scan(tmp_path):
    import time

    from bot.brokers import BrokerApiError

    sc = _real_allout_scanner(tmp_path)
    err = BrokerApiError("TradeLocker Cloudflare 1015 block; retrying on the next scan.")

    class Client:
        def get_last_price(self, symbol):
            raise err

    before = time.time()
    asyncio.run(sc._symbol_failed(Client(), "EURUSD", err, before))
    assert "EURUSD" in sc.markets
    assert sc._misses.get("EURUSD", 0) == 0
    assert sc._failed_until["EURUSD"] <= before + 3.0


def test_scan_runs_a_quote_attempt_even_after_rate_limit(tmp_path):
    sc = _real_allout_scanner(tmp_path)
    calls = []

    class Client:
        def get_last_price(self, symbol):
            calls.append(symbol)
            return 1.10

        def list_open_positions(self, **kwargs):
            return []

        def _call_first(self, *args, **kwargs):
            return []

    sc._seed = _async_noop
    asyncio.run(sc._scan(Client()))
    assert calls, "scan must keep quoting markets instead of pausing"


async def _async_noop(*args, **kwargs):
    return None


# ---------------------------------------------------------------- rate-limit hardening

def test_rate_limit_backoff_grows_with_jitter_and_cap(tmp_path, monkeypatch):
    import time

    import bot.allout as allout

    sc = _real_allout_scanner(tmp_path)
    now = time.time()
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: 1.0)
    delays = [sc._note_rate_limit(now + i * 1000.0) for i in range(6)]
    assert delays == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
    assert sc._rl_count == 6
    assert "Broker-side rate limit (Cloudflare 1015)" in sc.skip
    assert "retry automatically" in sc.skip.lower()
    assert "Cloudflare 1015" in sc.last_error

    # Jitter bounds: +/-20% around the base, never above the 300s cap.
    sc2 = _real_allout_scanner(tmp_path / "lo")
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: lo)
    assert sc2._note_rate_limit(now) == 24.0
    sc3 = _real_allout_scanner(tmp_path / "hi")
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: hi)
    assert sc3._note_rate_limit(now) == 36.0
    for i in range(4):
        last = sc3._note_rate_limit(now + (i + 1) * 1000.0)
    assert 240.0 <= last <= 300.0
    assert sc3._rate_limited_until - (now + 4 * 1000.0) <= 300.0


def test_rate_limit_note_is_suppressed_during_pause(tmp_path, monkeypatch):
    import time

    import bot.allout as allout

    sc = _real_allout_scanner(tmp_path)
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: 1.0)
    base = time.time()
    first = sc._note_rate_limit(base)
    assert first == 30.0
    note = sc.skip
    # Repeated failures during the pause do not grow the counter or change the text.
    assert sc._note_rate_limit(base + 5.0) == 25.0
    assert sc._note_rate_limit(base + 10.0) == 20.0
    assert sc._rl_count == 1
    assert sc.skip == note
    assert sc.last_error == note
    # Time passing alone is NOT a successful broker call: the next failure grows.
    assert sc._note_rate_limit(base + 100.0) == 60.0
    assert sc._rl_count == 2


def test_backoff_resets_only_after_successful_broker_call(tmp_path, monkeypatch):
    import time

    import bot.allout as allout

    sc = _real_allout_scanner(tmp_path)
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: 1.0)
    base = time.time()
    sc._note_rate_limit(base)
    sc._note_rate_limit(base + 100.0)
    assert sc._rl_count == 2
    # Pause elapsed, but no broker succeeded yet.
    assert sc._rate_limited(base + 400.0) is False
    assert sc._rl_count == 2
    sc._note_broker_ok()
    assert sc._rl_count == 0
    assert sc._rate_limited_until == 0.0
    assert sc._rl_note == ""
    assert "Cloudflare 1015" not in sc.skip
    # Next limit starts again at the 30s base.
    assert sc._note_rate_limit(base + 900.0) == 30.0


def test_quote_and_open_and_close_pause_without_looping(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    import bot.allout as allout
    from bot.brokers import BrokerApiError

    sc = _real_allout_scanner(tmp_path)
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: 1.0)
    err = BrokerApiError("TradeLocker Cloudflare 1015 block; broker-side rate limit; retrying on the next scan.")
    calls = []

    class Client:
        def get_last_price(self, symbol):
            calls.append(symbol)
            raise err

        def get_open_position(self, **kwargs):
            calls.append("position")
            raise err

    sc._client = Client()

    async def run():
        with pytest.raises(BrokerApiError):
            await sc._quote(sc._client, "EURUSD")
        assert sc._rate_limited()
        assert calls == ["EURUSD"]
        # While paused no broker call is attempted (no busy loop or spam).
        with pytest.raises(BrokerApiError):
            await sc._quote(sc._client, "EURUSD")
        assert calls == ["EURUSD"]
        assert "Broker-side rate limit" in sc.skip
        assert sc._rl_count == 1

        # Entry path pauses cleanly without sending an order.
        sc._rate_limited_until = 0.0
        sc._rl_count = 0
        trade = SimpleNamespace(symbol="EURUSD", mode="orb15_breakout", qty=0.01, stop=1.09,
                                target=1.12, risk_money=1.0, side=-1, cost=0.0,
                                risk_percent=1.0)
        assert await sc._open_real(trade, 1.10, time.time()) is None
        assert sc._rate_limited()
        assert sc._rl_count == 1
        assert calls[-1] == "position"
        assert "Broker-side rate limit" in sc.skip

        # Close path leaves the position tracked and pauses instead of dropping it.
        sc._rate_limited_until = 0.0
        sc._rl_count = 0
        pos = SimpleNamespace(symbol="EURUSD", mode="orb15_breakout", qty=0.01, side=1,
                              entry=1.10, stop=1.09, target=None, trail=0.0, sent_stop=0.0,
                              best=1.10, activate=0.0, lock=0.0)
        sc.positions["EURUSD"] = pos
        sc._close_retry_at = 0.0
        assert await sc._close(pos, 1.10, time.time(), "stop") is False
        assert sc.positions.get("EURUSD") is pos
        assert sc._rate_limited()

    asyncio.run(run())


def test_rate_limit_call_sites_pause_and_chart_requeues(tmp_path, monkeypatch):
    import time

    import bot.allout as allout
    from bot.brokers import BrokerApiError

    sc = _real_allout_scanner(tmp_path)
    sc.running = True
    said = []
    sc.notify = said.append
    monkeypatch.setattr(allout.random, "uniform", lambda lo, hi: 1.0)
    err = BrokerApiError("TradeLocker Cloudflare 1015 block; broker-side rate limit; retrying on the next scan.")

    class Client:
        def get_last_price(self, symbol):
            raise err

        def list_open_positions(self, **kwargs):
            raise err

        def market_is_closed(self, symbol):
            raise err

    async def run():
        # Adoption and balance refresh pause instead of crashing.
        await sc._adopt_open_positions(Client(), time.time())
        assert sc._rate_limited()
        sc._rate_limited_until = 0.0
        sc._rl_count = 0
        async def _bal_fail():
            raise err
        sc._fetch_balance = lambda: (_ for _ in ()).throw(err)
        sc._balance_ts = 0.0
        await sc._refresh_balance(time.time())
        assert sc._rate_limited()

        # A chart setup stays queued for the automatic retry and sends no Telegram error.
        sc._rate_limited_until = 0.0
        sc._rl_count = 0
        sc._client = Client()
        sc.chart_queue.append(("EURUSD", 1, 0.005, 2.0, "EUR/USD", time.time()))
        await sc._drain_chart_queue(sc._client)
        assert len(sc.chart_queue) == 1
        assert said == []
        assert sc._rate_limited()

        # Scan returns immediately during the pause and never calls the broker.
        sc._rate_limited_until = time.time() + 25
        calls = []
        orig = Client.get_last_price
        Client.get_last_price = lambda self, symbol: calls.append(symbol) or 1.1
        await sc._scan(Client())
        assert calls == []
        assert "Paused ~" in sc.skip and "Cloudflare 1015" in sc.skip

    asyncio.run(run())


def test_chart_queue_does_not_expire_during_rate_limit_pause(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path)
    sc.running = True
    now = time.time()
    sc._rate_limited_until = now + 60
    sc.chart_queue.append(("EURUSD", 1, 0.005, 2.0, "chart EURUSD rsi2_5m_22_24 5m",
                           now - 10, 300, 1.10, None, None, None))
    sc.chart_queue.append(("GBPUSD", -1, 0.005, 2.0, "chart GBPUSD rsi2_5m_22_24 5m",
                           now - 5, 300, 1.27, None, None, None))
    asyncio.run(sc._drain_chart_queue(object()))
    assert len(sc.chart_queue) == 2
    items = list(sc.chart_queue)
    assert all(len(item) == 12 and item[11] is not None for item in items)
    assert items[0][11] <= 11.0 and items[1][11] <= 6.0
    # Still queued after the cooldown even though wall-clock time passed max_age.
    sc._rate_limited_until = now + 120
    asyncio.run(sc._drain_chart_queue(object()))
    assert [item[11] for item in sc.chart_queue] == [item[11] for item in items]


def test_scan_manages_open_trade_during_cooldown_and_flushes_exit_first(tmp_path, monkeypatch):
    import time

    from bot import tradingview
    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path)
    now = time.time()
    trade = PaperTrade("EURUSD", "chart_setup", 300, 1, 1.10, 1.09, 1.12, 0.1, 0.0,
                       100000.0, 10.0, 1.0, 1.0, now - 60, 0.0, "long", False,
                       initial_stop=1.09)
    sc.positions["EURUSD"] = trade
    sc._rate_limited_until = now + 60
    monkeypatch.setattr(tradingview, "snapshot", lambda *a, **k: {"price": 1.085})
    broker_calls = []

    class Client:
        def get_last_price(self, symbol):
            broker_calls.append(symbol)
            return 1.085

    asyncio.run(sc._scan(Client()))
    assert broker_calls == [], "no broker quote during the cooldown"
    assert sc._pending_exit.get("EURUSD") == "stop"
    assert "EURUSD" in sc.positions

    # Cooldown ends: the pending exit is sent before any new entry scan.
    sc._rate_limited_until = 0.0
    sc._close_retry_at = 0.0
    closed = []

    class LiveClient:
        def get_last_price(self, symbol):
            return 1.085

        def get_open_position(self, account_id=None, symbol=None):
            return None if closed else {"qty": 0.1, "side": "buy", "entry_price": 1.10}

        def close_symbol_position(self, account_id=None, symbol=None):
            closed.append(symbol)
            return {"closed": True}

    async def _noop(*args, **kwargs):
        return None

    sc._seed = _noop
    sc._client = LiveClient()
    asyncio.run(sc._scan(LiveClient()))
    assert closed == ["EURUSD"]
    assert "EURUSD" not in sc.positions


def test_tradelocker_rate_limit_mapping_and_retry_after():
    import math

    from types import SimpleNamespace

    from bot import brokers
    from bot.brokers import TradeLockerBrokerClient, BrokerApiError, _tl_is_rate_limit_error, _tl_retry_after_seconds

    brokers._reset_tradelocker_rate_limit_state()

    class Boom(Exception):
        def __init__(self):
            self.response = SimpleNamespace(status_code=403,
                                            headers={"Retry-After": "45"},
                                            text="<html>Attention Required! error code: 1015</html>")

    exc = Boom()
    assert _tl_is_rate_limit_error(exc)
    assert _tl_retry_after_seconds(exc) == 45.0
    dummy = SimpleNamespace(_call_max_attempts=3, _call_retry_delay=0.01,
                            _is_transient_tl_error=lambda e: False)

    def fail():
        raise exc

    with pytest.raises(BrokerApiError) as got:
        TradeLockerBrokerClient._call_with_retry(dummy, fail)
    msg = str(got.value)
    assert "Cloudflare 1015" in msg
    assert "broker-side rate limit" in msg
    assert "wait ~45s" in msg
    assert "retrying on the next scan" in msg
    brokers._reset_tradelocker_rate_limit_state()
    assert got.value.retry_after == 45.0


def test_broker_closed_trade_books_the_real_exit_and_loss(tmp_path, monkeypatch):
    import time

    from bot import result_cards
    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path)
    now = time.time()
    row = {"symbol": "GBPJPY", "side": "buy", "qty": 0.02, "entry": 207.112,
           "exit": 206.949, "pnl": -2.01, "fee": 0.10, "ts": (now + 1) * 1000}

    class Client:
        def get_open_position(self, account_id=None, symbol=None):
            return None

        def recent_closed_positions(self, account_id=None):
            return [dict(row)]

    sc._client = Client()
    cards = []
    monkeypatch.setattr(result_cards, "spawn_result_card", lambda **kw: cards.append(kw) or True)
    trade = PaperTrade("GBPJPY", "adopted", 0, 1, 207.112, 206.949, None, 0.02, 0.10,
                       100000.0, 20.0, 1.0, 1.0, now - 60, 0.0, "adopted", False,
                       initial_stop=206.949)
    sc.positions["GBPJPY"] = trade
    # The local quote bounced above entry when the sync ran; the broker stop was hit.
    asyncio.run(sc._sync_position(trade, 207.224, now + 1))
    assert "GBPJPY" not in sc.positions
    assert sc.last_exit == "broker_stop"
    assert sc.net == pytest.approx(-2.11, abs=0.011)   # -2.01 broker P&L - 0.10 fees
    assert cards and cards[-1]["net"] < 0 and cards[-1]["exit"] == pytest.approx(206.949)
    last = sc.brain.trades(1)[-1]
    assert last["exit"] == pytest.approx(206.949)
    assert last["net"] < 0 and last["exit_reason"] == "broker_stop"


def test_result_card_books_exact_broker_net_not_estimated_cost(tmp_path, monkeypatch):
    import time

    from bot import result_cards
    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path)
    now = time.time()
    # Screenshot trade: XAUUSD sell 0.07, entry 3619.34, exit 3625.25, broker net -41.37.
    row = {"symbol": "XAUUSD", "side": "sell", "qty": 0.07, "entry": 3619.34,
           "exit": 3625.25, "pnl": -41.37, "fee": 0.0, "ts": (now + 1) * 1000}

    class Client:
        def get_open_position(self, account_id=None, symbol=None):
            return None

        def recent_closed_positions(self, account_id=None):
            return [dict(row)]

    sc._client = Client()
    cards = []
    monkeypatch.setattr(result_cards, "spawn_result_card", lambda **kw: cards.append(kw) or True)
    trade = PaperTrade("XAUUSD", "chart_setup", 300, -1, 3619.34, 3625.10, 3609.92, 0.07,
                       5.07, 100.0, 40.38, 1.0, 1.0, now - 60, 0.0, "chart setup XAUUSD", False,
                       initial_stop=3625.10)
    sc.positions["XAUUSD"] = trade
    asyncio.run(sc._sync_position(trade, 3626.0, now + 1))
    assert "XAUUSD" not in sc.positions
    assert sc.net == pytest.approx(-41.37, abs=0.011)   # exact broker net, no extra estimate
    assert sc.fees == pytest.approx(0.0)
    assert cards and cards[-1]["net"] == pytest.approx(-41.37, abs=0.011)
    last = sc.brain.trades(1)[-1]
    assert last["net"] == pytest.approx(-41.37, abs=0.011)
    assert last["fees"] == pytest.approx(0.0)
    assert last["r"] == pytest.approx(-41.37 / 40.38, abs=0.01)   # about -1.02R, not -1.15R


def test_spread_is_measured_from_ask_and_bid(tmp_path):
    sc = _real_allout_scanner(tmp_path)

    class BidOnly:
        def get_bid_price(self, symbol):
            return 1.10000

    class NoBid:
        pass

    class BadBid:
        def get_bid_price(self, symbol):
            raise RuntimeError("no bid feed")

    assert asyncio.run(sc._spread_for(BidOnly(), "EURUSD", 1.10010)) == (True, pytest.approx(0.0001))
    assert asyncio.run(sc._spread_for(NoBid(), "EURUSD", 1.10010)) == (False, 0.0)
    sc._bid_cache.clear()
    assert asyncio.run(sc._spread_for(BadBid(), "EURUSD", 1.10010)) == (True, None)


def test_real_entry_skips_when_spread_is_too_wide_for_the_stop(tmp_path):
    import time

    from bot.allout import PaperTrade

    sc = _real_allout_scanner(tmp_path, symbols=("EURUSD",))
    calls = []

    class Client:
        def get_bid_price(self, symbol):
            return 1.09990          # ask 1.10010 -> spread 2.0 pips

        def place_market_order(self, **kw):
            calls.append(kw)

    sc._client = Client()
    trade = PaperTrade("EURUSD", "orb_retest_5m", 300, 1, 1.10010, 1.10000, 1.1030, 0.1, 0.0,
                       100000.0, 10.0, 1.0, 1.0, time.time(), 0.0, "tight stop", True)
    got = asyncio.run(sc._open_real(trade, 1.10010, time.time()))
    assert got is None
    assert "spread too wide" in sc.skip and "2.0 pips" in sc.skip
    assert calls == []


def test_chart_setup_skips_wide_spread_on_fx(tmp_path):
    import time

    sc = _real_allout_scanner(tmp_path, symbols=("EURUSD",))
    sc.markets["EURUSD"] = "fx"

    class Client:
        def __init__(self, bid):
            self.bid = bid

        def get_last_price(self, symbol):
            return 1.10010

        def get_bid_price(self, symbol):
            return self.bid

    # 25-pip spread: far wider than normal for EURUSD.
    why = asyncio.run(sc._take_chart(Client(1.09760), "EURUSD", 1, 0.0015, 2.0, "EURUSD"))
    assert "spread too wide" in why and "25.0 pips" in why
    # 1-pip spread but a 1.5-pip stop: the spread would hit the stop at entry.
    sc._bid_cache.clear()
    why = asyncio.run(sc._take_chart(Client(1.10000), "EURUSD", 1, 0.00015, 2.0, "EURUSD"))
    assert "spread too wide" in why and "1.0 pips" in why and "stop" in why
    assert not sc.positions


def test_long_stop_checks_the_bid_not_the_ask(tmp_path, monkeypatch):
    import time

    from bot import result_cards
    from bot.allout import AllOutScanner, PaperTrade
    from bot.brain import Brain

    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "bid.db"),
                       {"exec": "paper", "scope": "all"})
    monkeypatch.setattr(result_cards, "spawn_result_card", lambda **kw: True)
    now = time.time()
    trade = PaperTrade("EURUSD", "orb_retest_5m", 300, 1, 1.10000, 1.09900, 1.10400, 0.1, 0.0,
                       100000.0, 10.0, 1.0, 1.0, now - 60, 0.0, "long", True)
    sc.positions["EURUSD"] = trade
    # The ask is still above the stop, but the bid (where a long exits) is below it.
    asyncio.run(sc._tick("EURUSD", 1.10000, now, bid=1.09850))
    assert "EURUSD" not in sc.positions
    assert sc.last_exit == "stop"


def test_adopted_position_gets_r_trail_when_config_uses_atr(tmp_path):
    import time

    from bot.allout import AllOutScanner, ExecPlan
    from bot.brain import Brain
    from bot.models import StrategySettings, UserConfig

    cfg = UserConfig(broker="tradelocker",
                     credentials={"environment": "demo", "selected_environment": "demo"},
                     account_id="2284270", account_spec="HEROFX#5")
    cfg.strategy = StrategySettings.from_dict({
        "trailing_mode": "atr", "trailing_value": 1.5,
        "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
        "trailing_lock_mode": "r", "trailing_lock_value": 0.0,
        "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
        "trailing_lock_in_points": 0.0,
    })
    plan = ExecPlan("demo", account_id="2284270", account_spec="HEROFX#5", broker="tradelocker")
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "adopt_atr.db"),
                       {"scope": "all", "style": "all", "symbols": ["EURUSD"],
                        "timeframes": [60, 300, 900]}, plan=plan)
    client = _AdoptClient(
        [{"symbol": "EURUSD", "instrument_id": 11, "qty": 0.5, "side": "buy",
          "entry_price": 1.05, "opened_at": None, "stop_loss": None, "take_profit": None}],
        {"EURUSD": 1.10},
    )
    sc._client = client
    asyncio.run(sc._adopt_open_positions(client, time.time()))
    trade = sc.positions["EURUSD"]
    risk = abs(trade.entry - trade.initial_stop)
    assert risk > 0
    assert trade.trail == pytest.approx(0.15 * risk, rel=1e-6)
    assert trade.activate == pytest.approx(0.05 * risk, rel=1e-6)
    assert trade.lock == pytest.approx(0.05 * risk, rel=1e-6)
    assert trade.sent_stop == 0.0


def test_chart_entry_refuses_unselected_setup_or_timeframe(tmp_path):
    sc = _real_allout_scanner(tmp_path)
    sc.running = True
    sc.tfs = [300]
    sc._picks = True
    sc.modes = ("ema_pb_5m_22_24",)
    sc.chart_queue.clear()
    sym = next(iter(sc.markets))
    wrong_setup = sc.request_chart_entry(sym, 1, 0.001, 2.0,
                                         label="chart X rsi2_5m_22_24 5m", tf=300)
    assert "not in the active setup selection" in wrong_setup
    wrong_tf = sc.request_chart_entry(sym, 1, 0.001, 2.0,
                                      label="chart X ema_pb_5m_22_24 5m", tf=900)
    assert "timeframe is not active" in wrong_tf
    assert len(sc.chart_queue) == 0
    ok = sc.request_chart_entry(sym, 1, 0.001, 2.0,
                                label="chart X ema_pb_5m_22_24 5m", tf=300)
    assert ok == "" and len(sc.chart_queue) == 1
    assert sc.chart_queue[0][6] == 300


def test_single_strategy_entry_photo_uses_active_setup_and_timeframe(monkeypatch):
    from types import SimpleNamespace

    from bot import engine, setup_cards

    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    strategy = SimpleNamespace(symbol="EURUSD", timeframe_seconds=900,
                               strategy_mode="rsi2_15m_pullback")
    eng = SimpleNamespace(
        _config=SimpleNamespace(strategy=strategy),
        _state=SimpleNamespace(entry_price=1.085, _last_price=1.085),
        _last_price=1.085, _model_tp=1.092, _user_id=7,
        _account_type=lambda: "sim",
    )
    engine.UserTradingEngine._send_entry_photo(
        eng, SimpleNamespace(note="fresh setup"), side=1, stop_price=1.08, quantity=0.3)
    assert len(calls) == 1
    got = calls[0]
    assert got["symbol"] == "EURUSD" and got["setup_mode"] == "rsi2_15m_pullback"
    assert got["tf"] == 900 and got["caught"] is True and got["side"] == 1
    assert got["entry"] == 1.085 and got["stop"] == 1.08 and got["target"] == 1.092
    assert got["qty"] == 0.3 and got["account_mode"] == "PAPER" and got["chat_id"] == 7

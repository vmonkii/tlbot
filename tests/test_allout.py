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
    settings = {'exec': 'paper', 'style': 'rapid', 'scope': 'all'}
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
    assert ao["slots"] == DEFAULT_ALLOUT_SLOTS == 10
    assert ao["symbols"] == DEFAULT_ALLOUT_SYMBOLS
    assert ao["timeframes"] == DEFAULT_ALLOUT_TIMEFRAMES == [60, 300, 900]
    assert ao["defaults_version"] == ALLOUT_DEFAULTS_VERSION

    # Old stored defaults get the new basket/timeframes/slots once.
    old_default = {"allout": {"on": False, "symbols": [], "timeframes": [5, 15, 30, 60],
                              "slots": 1, "style": "all", "setups": [], "scope": "all"}}
    with brain._conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(user_id, json) VALUES(?, ?)",
                  (2, json.dumps(old_default)))
    got = brain.settings(2)["allout"]
    assert got["symbols"] == DEFAULT_ALLOUT_SYMBOLS
    assert got["timeframes"] == DEFAULT_ALLOUT_TIMEFRAMES
    assert got["slots"] == 10
    assert got["on"] is False          # explicit off is kept

    # A custom old setup keeps its own choices (one setup, one market, 1 slot).
    old_custom = {"allout": {"on": True, "symbols": [], "timeframes": [5, 15, 30, 60],
                             "slots": 1, "style": "rapid", "setups": ["ifvg_inversion"],
                             "scope": "market"}}
    with brain._conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(user_id, json) VALUES(?, ?)",
                  (3, json.dumps(old_custom)))
    kept = brain.settings(3)["allout"]
    assert kept["style"] == "rapid" and kept["setups"] == ["ifvg_inversion"]
    assert kept["scope"] == "market" and kept["slots"] == 1


def test_default_allout_routes_symbols_per_broker(tmp_path):
    from bot.brain import Brain, DEFAULT_ALLOUT_SYMBOLS

    defaults = Brain(tmp_path / "brain.db").settings(1)["allout"]
    tl = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / "tl.db"),
                       {**defaults, "exec": "paper"})
    assert list(tl.markets) == [
        "SPX500", "US100", "US30", "BTCUSD", "ETHUSD", "SOLUSD",
        "EURUSD", "GBPUSD", "USDJPY", "XAUUSD",
    ]
    assert tl.max_open == 10 and tl.tfs == [60, 300, 900]
    assert tl.resolve_market("NAS100.PRO") == "US100"
    assert tl.resolve_market("MES1") == "SPX500"
    assert tl.resolve_market("GOLD") == "XAUUSD"

    tv = AllOutScanner(1, UserConfig(broker="tradovate"), Brain(tmp_path / "tv.db"),
                       {**defaults, "exec": "paper"})
    assert list(tv.markets) == [
        "MESM6", "MNQM6", "MYMM6", "MBTM6", "METM6", "M6EM6", "M6BM6", "MGCM6",
    ]
    assert tv.resolve_market("SPX500") == "MESM6"
    assert tv.resolve_market("NAS100.PRO") == "MNQM6"
    assert tv.resolve_market("GOLD") == "MGCM6"
    assert tv.resolve_market("MES1") == "MESM6"

    paper = AllOutScanner(1, UserConfig(broker="crypto_paper"), Brain(tmp_path / "cp.db"),
                          {**defaults, "exec": "paper"})
    assert list(paper.markets) == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert len(DEFAULT_ALLOUT_SYMBOLS) == 10


def test_custom_allout_timeframes_are_scanned_by_every_setup(tmp_path):
    from bot.brain import Brain, DEFAULT_ALLOUT_TIMEFRAMES
    from bot.desk_strategies import MODE_TIMEFRAMES

    cfg = UserConfig(broker="tradelocker")
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "custom.db"),
                       {"exec": "paper", "scope": "all", "style": "all",
                        "timeframes": [1, 5, 30, 60, 300, 900, 3600],
                        "symbols": ["ETHUSDT"]})
    assert sc.custom_tfs is True
    assert sc.tfs == [1, 5, 30, 60, 300, 900, 3600]
    assert sc._modes_for_tf(1) == sc.modes
    assert sc._modes_for_tf(30) == sc.modes
    assert sc._modes_for_tf(3600) == sc.modes
    snap = sc.snapshot
    assert snap.allout_timeframes == (1, 5, 30, 60, 300, 900, 3600)
    assert snap.allout_slots == len(sc.markets) * 7 * len(sc.modes)

    # The default list keeps each setup on its tested bar size.
    plain = AllOutScanner(1, cfg, Brain(tmp_path / "plain.db"),
                          {"exec": "paper", "scope": "all", "style": "all",
                           "symbols": ["ETHUSDT"]})
    assert plain.custom_tfs is False
    assert plain.tfs == list(DEFAULT_ALLOUT_TIMEFRAMES)
    assert plain._modes_for_tf(1) == ()
    assert plain._modes_for_tf(900) == tuple(
        m for m in plain.modes if MODE_TIMEFRAMES.get(m, 900) == 900)

    # An explicit /allout tf with the default values still counts as custom.
    forced = AllOutScanner(1, cfg, Brain(tmp_path / "forced.db"),
                           {"exec": "paper", "scope": "all", "style": "all",
                            "timeframes": [60, 300, 900], "timeframes_custom": True,
                            "symbols": ["ETHUSDT"]})
    assert forced.custom_tfs is True and forced.tfs == [60, 300, 900]
    assert forced._modes_for_tf(60) == forced.modes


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

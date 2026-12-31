"""Only setups verified profitable on real history may take AllOut entries."""
import asyncio
import time

from bot import live_validation, profit_gate


def test_profit_gate_whitelist_matches_verified_backtests():
    assert profit_gate.allowed("EURUSD", "asia_range_sweep", 300)
    assert profit_gate.allowed("NAS100", "rsi2_15m_pullback", 900)
    assert profit_gate.allowed("EURUSD", "turn_of_month", 86400)
    assert profit_gate.allowed("BTCUSD", "turn_of_month", 86400)
    assert profit_gate.allowed("ETHUSD", "turn_of_month", 86400)
    assert profit_gate.allowed("US30", "turn_of_month", 86400)
    # Broker tickers for the same market pass the gate too.
    assert profit_gate.allowed("US100", "rsi2_15m_pullback", 900)
    assert profit_gate.allowed("NAS100.PRO", "rsi2_15m_pullback", 900)
    assert profit_gate.allowed("ETHUSDT", "turn_of_month", 86400)
    # Removed setups and markets with no positive backtest stay blocked.
    assert not profit_gate.allowed("BTCUSD", "volume_breakout_15m", 900)
    assert not profit_gate.allowed("SPX500", "volume_breakout_15m", 900)
    assert not profit_gate.allowed("EURUSD", "supertrend_ema200", 3600)
    assert not profit_gate.allowed("SPX500", "turn_of_month", 86400)
    assert not profit_gate.allowed("EURUSD", "asia_range_sweep", 900)
    assert not profit_gate.allowed("EURUSD", "orb15_breakout", 900)
    assert "not on the profitable list" in profit_gate.block_reason(
        "BTCUSD", "volume_breakout_15m", 900)
    assert "no positive backtest on this market" in profit_gate.block_reason(
        "SPX500", "turn_of_month", 86400)
    assert profit_gate.block_reason("EURUSD", "asia_range_sweep", 300) == ""


def test_chart_strategy_labels_only_pass_for_validated_pairs():
    assert profit_gate.chart_strategy_reason("BTCUSD", "poi BTCUSD ob_edge 15m", 900) == ""
    assert profit_gate.chart_strategy_reason("XAUUSD", "proven XAUUSD squeeze 4h", 14400) == ""
    assert profit_gate.chart_strategy_reason("US30", "ltf US30 rsi_htf 5m", 300) == ""
    assert profit_gate.chart_strategy_reason("BTCUSD", "pa BTCUSD ob_daily 15m", 900) == ""
    assert profit_gate.chart_strategy_reason("SOLUSD", "pa SOLUSD ob_daily 15m", 900) == ""
    assert profit_gate.chart_strategy_reason("BTCUSDT", "poi BTCUSDT ob_edge 5m", 300) == ""
    # A setup that is not on its module's validated list is blocked.
    assert "not on the profitable list" in profit_gate.chart_strategy_reason(
        "EURUSD", "poi EURUSD ob_edge 15m", 900)
    assert "not on the profitable list" in profit_gate.chart_strategy_reason(
        "XAUUSD", "proven XAUUSD momentum 1d", 86400)
    assert "not on the profitable list" in profit_gate.chart_strategy_reason(
        "EURUSD", "poi EURUSD ob_edge 1h", 3600)
    # Right pair with the wrong timeframe is blocked too.
    assert "not on the profitable list" in profit_gate.chart_strategy_reason(
        "BTCUSD", "poi BTCUSD ob_edge 15m", 60)
    # A non-strategy label is a manual chart setup, not an automatic strategy.
    assert profit_gate.chart_strategy_reason("EURUSD", "order block zone", 900) == ""


def test_live_cell_reason_requires_a_profitable_current_replay():
    assert profit_gate.live_cell_reason("EURUSD", "asia_range_sweep", None) == ""
    assert profit_gate.live_cell_reason(
        "EURUSD", "asia_range_sweep", {"n": 0, "exp_r": 0.0, "recent_exp_r": 0.0}) == ""
    assert profit_gate.live_cell_reason(
        "EURUSD", "asia_range_sweep", {"n": 2, "exp_r": 0.27, "recent_exp_r": 0.27}) == ""
    one_loss = profit_gate.live_cell_reason(
        "US30", "turn_of_month", {"n": 1, "exp_r": -1.02, "recent_exp_r": -1.02})
    assert "loses -1.02R over 1 trades" in one_loss
    fading = profit_gate.live_cell_reason(
        "EURUSD", "turn_of_month", {"n": 5, "exp_r": 0.2, "recent_exp_r": -0.1})
    assert "turns negative" in fading and "-0.10R recent" in fading


def _scanner(tmp_path, symbol, mode, tf):
    from bot.allout import AllOutScanner
    from bot.brain import Brain
    from bot.models import UserConfig

    cfg = UserConfig(broker="tradelocker")
    cfg.strategy.symbol = symbol
    cfg.strategy.strategy_mode = mode
    cfg.strategy.asset_class = "metals" if symbol in ("XAUUSD",) else (
        "indices" if symbol in ("NAS100", "SPX500", "US30") else "fx")
    cfg.strategy.take_profit_points = 0.0
    settings = {"exec": "paper", "scope": "market", "setups": [mode], "style": "all"}
    sc = AllOutScanner(1, cfg, Brain(str(tmp_path / "gate.db")), settings)
    return sc, next(iter(sc.markets))


def test_scanner_skips_unprofitable_setup_and_never_opens(tmp_path, monkeypatch):
    from bot.strategy import StrategySignal

    monkeypatch.setattr(live_validation, "fresh_check", lambda *a, **k: None)

    class _FakeEngine:
        def update_settings(self, st):
            pass

        def bars_ready(self):
            return 260

        def update_modes(self, price, modes, event_timestamp=None, once_per_bucket=False, **kw):
            return {"volume_breakout_15m": StrategySignal(
                entry_signal=1, estimated_stop_price=price - 2.0, target_price=None,
                atr=1.0, note="test")}

        def seed(self, closes):
            pass

    sc, sym = _scanner(tmp_path, "BTCUSD", "volume_breakout_15m", 900)
    sc._engines[(sym, 900)] = _FakeEngine()
    sc._client = object()
    asyncio.run(sc._tick(sym, 50000.0, time.time()))
    assert sym not in sc.positions
    assert "not on the profitable list" in sc.skip


def test_scanner_blocks_verified_pair_when_live_replay_loses(tmp_path, monkeypatch):
    from bot.strategy import StrategySignal

    monkeypatch.setattr(live_validation, "fresh_check",
                        lambda *a, **k: {"n": 1, "exp_r": -1.0, "recent_exp_r": -1.0})

    class _FakeEngine:
        def update_settings(self, st):
            pass

        def bars_ready(self):
            return 260

        def update_modes(self, price, modes, event_timestamp=None, once_per_bucket=False, **kw):
            return {"asia_range_sweep": StrategySignal(
                entry_signal=1, estimated_stop_price=price - 0.001, target_price=None,
                atr=0.0005, note="test")}

        def seed(self, closes):
            pass

    sc, sym = _scanner(tmp_path, "EURUSD", "asia_range_sweep", 300)
    sc._engines[(sym, 300)] = _FakeEngine()
    sc._client = object()
    asyncio.run(sc._tick(sym, 1.10, time.time()))
    assert sym not in sc.positions
    assert "latest replay loses" in sc.skip

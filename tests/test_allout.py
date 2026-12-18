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

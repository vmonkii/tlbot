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

import pytest
from bot.allout import flip_levels, bracket

class DummySignal:
    pass

def test_flip_levels_safe():
    sig = DummySignal()
    assert flip_levels(100.0, 1, sig, 1.0, 0.1, object()) is None

def test_bracket_safe():
    sig = DummySignal()
    assert bracket(100.0, 1, sig, 1.0, 0.1, 1.5, 1.0) is None

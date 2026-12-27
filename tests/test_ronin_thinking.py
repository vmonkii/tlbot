import pytest
from bot import ronin_phrases

def test_ronin_thinking_contexts():
    for _ in range(20):
        gen = ronin_phrases.get_ronin_thinking_status("general")
        assert isinstance(gen, str)
        trading_terms = ["order book", "support levels", "trend lines", "price action", "candles", "breakout", "resistance", "liquidity", "tape", "setups"]
        for term in trading_terms:
            assert term not in gen.lower(), f"General phrase '{gen}' contains trading term '{term}'"

    for _ in range(20):
        trad = ronin_phrases.get_ronin_thinking_status("trading")
        assert isinstance(trad, str)

    assert ronin_phrases.get_thinking_status("general")
    assert ronin_phrases.get_thinking_status("trading")
    assert ronin_phrases.get_random_thinking_status("general")
    assert ronin_phrases.get_random_thinking_status("market")

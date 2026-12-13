import pytest
from bot.advisor import (
    RONIN_THINKING_PHRASES,
    get_random_thinking_status,
    get_ronin_thinking_status,
    get_thinking_status,
)


def test_ronin_thinking_status():
    status = get_ronin_thinking_status()
    assert isinstance(status, str)
    assert len(status) > 0
    assert status in RONIN_THINKING_PHRASES


def test_nicknames_in_phrases():
    nicknames = ["Musashi", "Mini Moto", "Sashi", "Miyamoto"]
    for phrase in RONIN_THINKING_PHRASES:
        assert any(nick in phrase for nick in nicknames), f"Phrase '{phrase}' missing ronin nickname"


def test_aliases():
    assert get_thinking_status() in RONIN_THINKING_PHRASES
    assert get_random_thinking_status() in RONIN_THINKING_PHRASES

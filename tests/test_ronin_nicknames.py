from bot.advisor import RONIN_THINKING_PHRASES, get_ronin_thinking_status


def test_ronin_thinking_phrases():
    assert isinstance(RONIN_THINKING_PHRASES, list)
    assert len(RONIN_THINKING_PHRASES) > 0
    status = get_ronin_thinking_status()
    assert status in RONIN_THINKING_PHRASES

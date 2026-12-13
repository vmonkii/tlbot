from bot.ronin_phrases import (
    MUSASHI_NICKNAMES,
    RONIN_NICKNAMES,
    RONIN_THINKING_PHRASES,
    get_musashi_nickname,
    get_random_thinking_status,
    get_ronin_nickname,
    get_ronin_thinking_status,
    get_thinking_status,
)


def test_nicknames_non_empty_and_unique():
    assert len(MUSASHI_NICKNAMES) >= 8
    assert len(RONIN_NICKNAMES) >= 8
    assert len(set(MUSASHI_NICKNAMES)) == len(MUSASHI_NICKNAMES)
    assert len(set(RONIN_NICKNAMES)) == len(RONIN_NICKNAMES)
    assert "Musashi" in MUSASHI_NICKNAMES
    assert "Ronin" in RONIN_NICKNAMES


def test_nickname_getters_return_known_nicknames():
    for _ in range(30):
        assert get_musashi_nickname() in MUSASHI_NICKNAMES
        assert get_ronin_nickname() in RONIN_NICKNAMES


def test_thinking_phrases_include_musashi_and_ronin_nicknames():
    joined = "\n".join(RONIN_THINKING_PHRASES)
    assert any(nick in joined for nick in MUSASHI_NICKNAMES if nick != "Musashi")
    assert any(nick in joined for nick in RONIN_NICKNAMES if nick != "Ronin")
    assert get_ronin_thinking_status() in RONIN_THINKING_PHRASES
    assert get_thinking_status() in RONIN_THINKING_PHRASES
    assert get_random_thinking_status() in RONIN_THINKING_PHRASES

from bot import blocks

BLOCK = """/risk trades 0 /settrailing 8 2 5 / risk 50 /risk daily usd 500 /allout rr 3 change timezone to mst /setcreds tradelocker a@b.com Pw12345! Herofx Both
Timeframes (seconds): [1, 5, 30, 60, 300, 900, 3600, 14400]
Slots: 5
Symbols: NAS100, NAS100.PRO, XAUUSD
Setups: every setup (style all)
Free options feed: off rant rant"""


def test_full_block_in_order():
    b = blocks.parse(BLOCK)
    assert b.cmds[:3] == ["/risk trades 0", "/settrailing 8 2 5", "/risk 50"]
    for c in ("/risk daily usd 500", "/allout rr 3", "/timezone America/Phoenix",
              "/allout tf 1 5 30 60 300 900 3600 14400", "/allout slots 5",
              "/allout symbols NAS100,NAS100.PRO,XAUUSD", "/allout style all", "/allout levels off"):
        assert c in b.cmds
    assert any(c.startswith("/setcreds tradelocker a@b.com Pw12345! Herofx Both") for c in b.cmds)
    assert not blocks.wants_ai(b.rest)


def test_question_is_not_a_command():
    assert blocks.parse("what does /run do").cmds == []
    assert blocks.wants_ai(blocks.parse("/allout rr 3 and why is it slow?").rest)


def test_run_goes_last_and_needs_tap():
    b = blocks.parse("/run\n/risk 50")
    assert b.cmds == ["/risk 50", "/run"] and "run" in blocks.NEEDS_TAP


def test_secrets_redacted():
    assert "Pw12345" not in blocks.redact("/setcreds tradelocker a@b.com Pw12345! Herofx")

import time

from bot import proven


def _bars_with_last(direction: int = 1, breakout: bool = False):
    base = [100.0 + (0.02 if direction > 0 else -0.02) * i for i in range(259)]
    bars = []
    prev = base[0]
    for i, c in enumerate(base):
        o = prev
        bars.append({"t": 1_700_000_000_000 + i * 14_400_000,
                     "o": o, "h": max(o, c) + 0.05, "l": min(o, c) - 0.05,
                     "c": c, "v": 100.0})
        prev = c
    o = base[-1]
    if breakout:
        c = o + (0.5 if direction > 0 else -0.5)
    else:
        c = o + direction * 1.0
    h = max(o, c) + 0.02
    l = min(o, c) - 0.02
    bars.append({"t": 1_700_000_000_000 + 259 * 14_400_000,
                 "o": o, "h": h, "l": l, "c": c, "v": 100.0})
    return bars


def test_momentum_4h_needs_the_trend_and_takes_a_1_5_atr_stop():
    up = proven.evaluate("XAUUSD", "momentum", "4h", _bars_with_last(1), 8.0)
    assert up is not None and up["side"] == 1 and up["rr"] == 8.0
    assert up["risk"] > 0 and up["label"] == "proven XAUUSD momentum 4h"
    down = proven.evaluate("XAUUSD", "momentum", "4h", _bars_with_last(-1), 8.0)
    assert down is not None and down["side"] == -1


def test_daily_momentum_has_no_ema_filter():
    sig = proven.evaluate("ETHUSD", "momentum", "1d", _bars_with_last(-1), 8.0)
    assert sig is not None and sig["side"] == -1 and sig["timeframe"] == "1d"


def test_squeeze_4h_breaks_the_prior_20_bar_range_in_trend_direction():
    sig = proven.evaluate("XAUUSD", "squeeze", "4h", _bars_with_last(1, breakout=True), 10.0)
    assert sig is not None and sig["side"] == 1 and sig["rr"] == 10.0
    assert sig["label"] == "proven XAUUSD squeeze 4h"


def test_short_history_gives_no_signal():
    assert proven.evaluate("BTCUSD", "momentum", "4h", _bars_with_last(1)[-50:], 8.0) is None


def test_poll_queues_a_new_bar_once(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(proven, "_seen", None)
    calls = []

    class Scanner:
        running = True
        positions = {}

        def request_chart_entry(self, market, side, risk, rr, label="", tf=0):
            calls.append((market, side, risk, rr, label, tf))
            return ""

    class Manager:
        def __init__(self):
            self.scanner = Scanner()

        def allout_scanner(self, uid):
            return self.scanner

    class Bot:
        def __init__(self):
            self._manager = Manager()

    pair = (("BTCUSD", "momentum", "4h", 8.0),)
    bars = _bars_with_last(1)
    fresh = 1_700_000_000 + 259 * 14_400 + 14_400 + 5
    first = proven.poll(Bot(), 1, fetch=lambda *a: bars, pairs=pair, now=fresh)
    second = proven.poll(Bot(), 1, fetch=lambda *a: bars, pairs=pair, now=fresh)
    assert len(first) == 1 and second == []
    assert len(calls) == 1
    market, side, risk, rr, label, tf = calls[0]
    assert market == "BTCUSD" and side == 1 and tf == 14400 and rr == 8.0
    assert label == "proven BTCUSD momentum 4h" and risk > 0


def test_poll_checks_every_pair_for_the_same_market(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot3.db"))
    monkeypatch.setattr(proven, "_seen", None)
    calls = []

    class Scanner:
        running = True
        positions = {}

        def request_chart_entry(self, market, side, risk, rr, label="", tf=0):
            calls.append((market, tf, label))
            return ""

    class Manager:
        def allout_scanner(self, uid):
            return Scanner()

    class Bot:
        _manager = Manager()

    flat = [dict(b, o=b["c"], h=b["c"] + 0.05, l=b["c"] - 0.05) for b in _bars_with_last(1)]
    daily = _bars_with_last(1)

    def fetch(market, interval, limit):
        return flat if interval == "240" else daily

    pairs = (("BTCUSD", "momentum", "4h", 8.0), ("BTCUSD", "momentum", "1d", 8.0))
    fresh = 1_700_000_000 + 259 * 14_400 + 86_400 + 5
    got = proven.poll(Bot(), 1, fetch=fetch, pairs=pairs, now=fresh)
    assert got == ["proven BTCUSD momentum 1d"]
    assert calls == [("BTCUSD", 86400, "proven BTCUSD momentum 1d")]

    # The same daily bar is stale when the bot only starts scanning hours later.
    late = proven.poll(Bot(), 1, fetch=fetch, pairs=pairs, now=fresh + 7 * 3600)
    assert late == []


def test_poll_skips_a_market_already_held(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot2.db"))
    monkeypatch.setattr(proven, "_seen", None)
    calls = []

    class Scanner:
        running = True
        positions = {"BTCUSD": object()}

        def request_chart_entry(self, *a, **k):
            calls.append(a)
            return ""

    class Manager:
        def allout_scanner(self, uid):
            return Scanner()

    class Bot:
        _manager = Manager()

    fresh = 1_700_000_000 + 259 * 14_400 + 14_400 + 5
    assert proven.poll(Bot(), 1, fetch=lambda *a: _bars_with_last(1),
                       pairs=(("BTCUSD", "momentum", "4h", 8.0),), now=fresh) == []
    assert calls == []

import pytest

from bot import allout, lowtf


def _bars(kind: str, tf_ms: int = 300_000, n: int = 80, base: float = 100.0,
          step: float = 2.0, bounce: float = 0.02, wick: float = 0.15):
    if kind == "long":
        closes = [base] * (n - 4) + [base - step, base - 2 * step,
                                      base - 3 * step, base - 3 * step + bounce]
    else:
        closes = [base] * (n - 4) + [base + step, base + 2 * step,
                                      base + 3 * step, base + 3 * step - bounce]
    bars = []
    t0 = 1_700_000_000_000
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        h = max(o, c) + wick
        l = min(o, c) - wick
        bars.append({"t": t0 + i * tf_ms, "o": o, "h": h, "l": l, "c": c, "v": 100.0})
        prev = c
    return bars


def _htf(level: float):
    return [{"t": 1_600_000_000_000 + i * 3_600_000, "o": level, "h": level + 0.5,
             "l": level - 0.5, "c": level, "v": 1.0} for i in range(210)]


class _Scanner:
    def __init__(self, positions=None, block=False):
        self.running = True
        self.positions = dict(positions or {})
        self.calls = []
        self.block = block

    def request_chart_entry(self, market, side, risk, rr, label="", tf=0):
        self.calls.append((market, side, risk, rr, label, tf))
        return "already in a trade on it." if self.block else ""


class _Bot:
    def __init__(self, scanner):
        self.scanner = scanner

        class Manager:
            def allout_scanner(inner, uid):
                return scanner

        self._manager = Manager()


def _fresh(bars, tf_s: int, extra: float = 3.0) -> float:
    return bars[-1]["t"] / 1000.0 + tf_s + extra


def test_rsi_htf_long_short_need_htf_alignment_and_3r_stop():
    up = lowtf.evaluate("US30", "rsi_htf", "5m", _bars("long"), _htf(90.0))
    assert up is not None and up["side"] == 1 and up["rr"] == 3.0
    assert up["label"] == "ltf US30 rsi_htf 5m" and up["risk"] > 0
    assert up["risk"] == pytest.approx(0.75 * lowtf._atr(
        [b["h"] for b in _bars("long")], [b["l"] for b in _bars("long")],
        [b["c"] for b in _bars("long")], 14))
    assert lowtf.evaluate("US30", "rsi_htf", "5m", _bars("long"), _htf(200.0)) is None
    assert lowtf.evaluate("US30", "rsi_htf", "5m", _bars("long"), None) is None

    down = lowtf.evaluate("US30", "rsi_htf", "5m", _bars("short"), _htf(110.0))
    assert down is not None and down["side"] == -1
    assert lowtf.evaluate("US30", "rsi_htf", "5m", _bars("short"), _htf(50.0)) is None


def test_rsi_1m_btc_uses_no_htf_filter():
    bars = _bars("long", 60_000, 80, 50_000.0, 2_000.0, 20.0, 100.0)
    sig = lowtf.evaluate("BTCUSD", "rsi_1m", "1m", bars)
    assert sig is not None and sig["side"] == 1 and sig["rr"] == 3.0
    assert sig["label"] == "ltf BTCUSD rsi_1m 1m"
    assert sig["risk"] == pytest.approx(2.5 * lowtf._atr(
        [b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14))
    short = lowtf.evaluate("BTCUSD", "rsi_1m", "1m",
                           _bars("short", 60_000, 80, 50_000.0, 2_000.0, 20.0, 100.0))
    assert short is not None and short["side"] == -1
    assert lowtf.evaluate("ETHUSD", "rsi_htf", "1m", bars) is None


def test_min_risk_filter_and_cost_use_measured_spread(monkeypatch):
    assert lowtf.required_risk("BTCUSD", 50_000.0, 60) == pytest.approx(12 * 0.0001433 * 50_000.0)
    assert lowtf.required_risk("US30", 50_000.0, 300) == pytest.approx(8 * 0.00010 * 50_000.0)
    assert lowtf.required_risk("US30", 50_000.0, 300, spread=10.0) == pytest.approx(80.0)
    assert lowtf.cost_price("BTCUSD", 50_000.0) == pytest.approx(0.0001433 * 50_000.0)

    bars = _bars("long", 60_000, 80, 50_000.0, 2_000.0, 20.0, 100.0)
    wide = dict(lowtf.SPREAD_FRAC, BTCUSD=0.02)
    monkeypatch.setattr(lowtf, "SPREAD_FRAC", wide)
    assert lowtf.evaluate("BTCUSD", "rsi_1m", "1m", bars) is None


def test_poll_queues_1m_btc_signal_once(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(lowtf, "_seen", None)
    monkeypatch.setattr(lowtf, "_checked", {})
    sc = _Scanner()
    bars = _bars("long", 60_000, 80, 50_000.0, 2_000.0, 20.0, 100.0)
    now = _fresh(bars, 60)
    pair = (("BTCUSD", "rsi_1m", "1m"),)
    first = lowtf.poll(_Bot(sc), 1, fetch=lambda *a: bars, pairs=pair, now=now)
    second = lowtf.poll(_Bot(sc), 1, fetch=lambda *a: bars, pairs=pair, now=now)
    assert first == ["ltf BTCUSD rsi_1m 1m"] and second == []
    assert len(sc.calls) == 1
    market, side, risk, rr, label, tf = sc.calls[0]
    assert (market, side, rr, label, tf) == ("BTCUSD", 1, 3.0, "ltf BTCUSD rsi_1m 1m", 60)
    assert risk == pytest.approx(2.5 * lowtf._atr(
        [b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14))


def test_poll_5m_checks_1h_ema_and_uses_300_tf(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(lowtf, "_seen", None)
    monkeypatch.setattr(lowtf, "_checked", {})
    bars = _bars("long", 300_000)
    now = _fresh(bars, 300)
    pair = (("US30", "rsi_htf", "5m"),)

    ok = _Scanner()
    good = lambda market, interval, limit: _htf(90.0) if interval == "60" else bars
    got = lowtf.poll(_Bot(ok), 1, fetch=good, pairs=pair, now=now)
    assert got == ["ltf US30 rsi_htf 5m"] and len(ok.calls) == 1
    assert ok.calls[0][0] == "US30" and ok.calls[0][4] == "ltf US30 rsi_htf 5m"
    assert ok.calls[0][5] == 300 and ok.calls[0][2] > 0 and ok.calls[0][3] == 3.0
    # No extra 1h fetch when there is no raw 5m signal.
    monkeypatch.setattr(lowtf, "_checked", {})
    seen_intervals = []

    def tracking(market, interval, limit):
        seen_intervals.append(interval)
        return bars[:60] + [dict(b, c=100.0, o=100.0, h=100.1, l=99.9) for b in bars[60:]]

    lowtf.poll(_Bot(ok), 1, fetch=tracking, pairs=pair, now=now)
    assert seen_intervals == ["5"]

    bad = _Scanner()
    blocked = lambda market, interval, limit: _htf(200.0) if interval == "60" else bars
    assert lowtf.poll(_Bot(bad), 1, fetch=blocked, pairs=pair, now=now) == []
    assert bad.calls == []


def test_poll_skips_held_stale_and_refused_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(lowtf, "_seen", None)
    monkeypatch.setattr(lowtf, "_checked", {})
    bars = _bars("long", 60_000, 80, 50_000.0, 2_000.0, 20.0, 100.0)
    now = _fresh(bars, 60)
    pair = (("BTCUSD", "rsi_1m", "1m"),)

    held = _Scanner(positions={"BTCUSD": object()})
    assert lowtf.poll(_Bot(held), 1, fetch=lambda *a: bars, pairs=pair, now=now) == []
    assert held.calls == []

    stale = _Scanner()
    late = _fresh(bars, 60, extra=65.0)
    assert lowtf.poll(_Bot(stale), 1, fetch=lambda *a: bars, pairs=pair, now=late) == []
    assert stale.calls == []

    refused = _Scanner(block=True)
    monkeypatch.setattr(lowtf, "_checked", {})
    assert lowtf.poll(_Bot(refused), 1, fetch=lambda *a: bars, pairs=pair, now=now) == []
    assert len(refused.calls) == 1


def test_allout_holds_ltf_trades_for_tested_bar_limits():
    assert allout.PROVEN_HOLD_HOURS[300] == pytest.approx(8.0)
    assert allout.PROVEN_HOLD_HOURS[60] == pytest.approx(24 / 60.0)
    assert allout.PROVEN_HOLD_HOURS[14400] == pytest.approx(336.0)
    assert allout.PROVEN_HOLD_HOURS[900] == pytest.approx(24.0)

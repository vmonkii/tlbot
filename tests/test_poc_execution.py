"""Tests for POC-retest execution and the live POC hit watcher (2027-01-01)."""
import collections

import numpy as np
import pytest
from types import SimpleNamespace

from bot import chart_rules as CR
from bot import footprint as FP
from bot import orderflow as OF
from bot import poc_watch as PW

BASE_MS = (1_700_000_000_000 // 300_000) * 300_000


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    CR.reset_memory()
    PW.reset_memory()
    yield
    CR.reset_memory()
    PW.reset_memory()


def _poc_bars():
    """Bars where bar 4 closes below POC 100 and bar 5 trades back to 100."""
    rows = [
        (100.0, 101.0, 99.0, 100.0),
        (100.0, 101.0, 99.0, 100.0),
        (100.0, 101.0, 99.0, 100.0),
        (100.0, 101.0, 99.0, 100.0),
        (100.0, 100.5, 98.0, 98.5),   # signal bar: close 98.5 < POC 100
        (98.8, 100.2, 98.5, 99.5),    # touch bar: high 100.2 >= POC
        (99.0, 99.5, 97.0, 97.5),
        (99.0, 99.5, 97.0, 97.5),
    ]
    return [{"t": BASE_MS + i * 300_000, "o": o, "h": h, "l": l, "c": c, "v": 10.0}
            for i, (o, h, l, c) in enumerate(rows)]


def _poc_fp(n=8, signal_i=4, poc=100.0):
    keys = ("delta", "delta_ratio", "poc_imb", "poc_delta", "buy_levels", "sell_levels",
            "poc", "vah", "val")
    fp = {k: np.zeros(n, dtype=float) for k in keys}
    fp["has"] = np.zeros(n, dtype=bool)
    fp["has"][signal_i] = True
    fp["poc"][signal_i] = poc
    fp["vah"][signal_i] = poc + 1.0
    fp["val"][signal_i] = poc - 1.0
    fp["delta"][signal_i] = -5.0
    fp["delta_ratio"][signal_i] = -0.30
    fp["poc_imb"][signal_i] = -0.20
    return fp


def _poc_rule(**extra):
    rule = {
        "id": "TEST_FP_POC", "kind": "of_fp_poc", "tf": 300, "fp_lag": 0,
        "fp_ratio": 0.10, "fp_levels": 0, "fp_poc": 0.0, "trend": 0,
        "window": (0, 24), "vol_filter": 0.0, "delta_filter": "none",
        "side_mode": "short", "fp_filter": "none", "stop_atr": 1.0, "rr": 2.0,
        "max_hold": 2, "touch_bars": 1, "entry_mode": "poc_touch", "be": 0.0,
    }
    rule.update(extra)
    return rule


def test_aligned_and_latest_poc_expose_footprint_poc():
    bar = {"t": BASE_MS, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 10.0,
           "buy": 6.0, "sell": 4.0, "delta": 2.0, "delta_ratio": 0.2, "poc_imb": 0.1,
           "poc_delta": 1.0, "buy_imb_levels": 1, "sell_imb_levels": 0,
           "poc": 100.25, "vah": 100.75, "val": 99.5}
    FP.write_state(FP.state_path(), {"updated": 0, "source": "test",
                                     "markets": {"NAS100": {"300": [bar]}}})
    al = FP.aligned("NAS100", 300, [BASE_MS])
    assert al["has"].tolist() == [True]
    assert al["poc"][0] == 100.25 and al["vah"][0] == 100.75 and al["val"][0] == 99.5
    lp = FP.latest_poc("NAS100", 300)
    assert lp is not None and lp["poc"] == 100.25 and lp["t"] == BASE_MS
    assert FP.state_stamp() != (0, 0)
    assert FP.has_bar("NAS100", 300, BASE_MS) is True
    assert FP.has_bar("NAS100", 300, BASE_MS + 300_000) is False
    # A broker bar timestamp a few seconds off still matches its 5m bucket.
    al2 = FP.aligned("NAS100", 300, [BASE_MS + 1500])
    assert al2["has"].tolist() == [True] and al2["poc"][0] == 100.25


def test_poc_touch_signal_arms_at_poc_and_replay_fills_only_on_the_touch(monkeypatch):
    bars = _poc_bars()
    fp = _poc_fp()
    rule = _poc_rule()
    # Live signal on the last completed bar carries the exact POC level.
    monkeypatch.setattr(FP, "aligned", lambda market, tf, ts, path=None: _poc_fp(n=len(ts)))
    sig = OF.signal(rule, "NAS100", bars[:5])
    assert sig is not None and sig["side"] == -1
    assert sig["entry_mode"] == "poc_touch" and sig["poc_level"] == 100.0
    assert sig["touch_bars"] == 1 and sig["risk"] > 0 and sig["rr"] == 2.0
    # Backtest enters at the POC touch in bar 5 (not at the bar 5 open 98.8).
    trades = OF.replay(rule, "NAS100", bars, use_footprint=True, footprint=fp)
    assert len(trades) == 1
    t = trades[0]
    assert t["side"] == -1 and t["poc"] == 100.0 and t["entry"] == pytest.approx(100.0)
    assert t["reason"] == "time" and t["r"] > 0 and t["entry_t"] == bars[5]["t"]
    assert t["bar_t"] == bars[4]["t"] and t["signal_i"] == 4
    # No touch inside the touch window means no trade and no market entry.
    flat = _poc_bars()
    flat[5]["h"] = 99.9
    assert OF.replay(rule, "NAS100", flat, use_footprint=True, footprint=fp) == []


def test_poc_watch_arms_expires_and_detects_hits_long_and_short():
    bar_t = BASE_MS
    now = bar_t / 1000.0 + 300.0 + 1.0
    assert PW.arm("NAS100", rule_id="R1", label="chart NAS100 of_fp_poc_5m_nas100 5m",
                  side=1, level=100.0, risk=5.0, rr=8.0, tf=300, bar_t=bar_t,
                  touch_bars=2, uid=1, now=now) is True
    assert PW.arm("NAS100", rule_id="R1", label="chart NAS100 of_fp_poc_5m_nas100 5m",
                  side=1, level=100.0, risk=5.0, rr=8.0, tf=300, bar_t=bar_t,
                  touch_bars=2, uid=1, now=now) is False
    # Long waits below POC: 101 is not a hit, a quote at 100 is.
    assert PW.check("US100", 101.0, now=now + 1) == []
    hits = PW.check("US100", 100.0, now=now + 2)
    assert len(hits) == 1 and hits[0]["side"] == 1 and hits[0]["level"] == 100.0
    assert hits[0]["price"] == 100.0 and hits[0]["label"].startswith("chart NAS100")
    assert PW.check("US100", 99.0, now=now + 3) == []
    # Short waits above POC: 1.095 is not a hit, 1.1 is.
    bar_t2 = bar_t + 300_000
    now2 = bar_t2 / 1000.0 + 901.0          # 1s after the 15m bar closes
    assert PW.arm("EURUSD", rule_id="R2", label="chart EURUSD of_fp_poc_15m_fx 15m",
                  side=-1, level=1.1, risk=0.01, rr=8.0, tf=900, bar_t=bar_t2,
                  touch_bars=1, now=now2) is True
    assert PW.check("EURUSD", 1.095, now=now2 + 1) == []
    hits = PW.check("EURUSD", 1.1, now=now2 + 2)
    assert len(hits) == 1 and hits[0]["side"] == -1 and hits[0]["level"] == 1.1
    # The level expires when its touch window closes, even with no quote in between.
    bar_t3 = bar_t + 600_000
    now3 = bar_t3 / 1000.0 + 301.0
    assert PW.arm("GBPUSD", rule_id="R3", label="x", side=1, level=1.3, risk=0.01,
                  rr=2.0, tf=300, bar_t=bar_t3, touch_bars=1, now=now3) is True
    assert PW.check("GBPUSD", 1.2, now=now3 + 301) == []
    st = PW.status(now=now3 + 301)
    assert st["armed_count"] == 0 and st["expired_total"] >= 1 and st["hits_total"] == 2


def test_eurusd_15m_poc_rule_is_live_and_uses_safe_lag():
    from bot import profit_gate
    rule = CR.RULE_BY_ID["CHART_OF_FP_POC_15M_FX"]
    assert rule["tf"] == 900 and rule["entry_mode"] == "poc_touch"
    assert rule["markets"] == ("EURUSD",) and rule["side_mode"] == "short"
    assert rule["fp_lag"] == 3 and rule["touch_bars"] == 8
    assert rule["fp_ratio"] == 0.15 and rule["fp_poc"] == 0.0 and rule["fp_levels"] == 0
    assert rule["stop_atr"] == 3.0 and rule["rr"] == 8.0 and rule["max_hold"] == 96
    label = CR.label_for(rule, "EURUSD")
    assert label == "chart EURUSD of_fp_poc_15m_fx 15m"
    assert profit_gate.chart_strategy_reason("EURUSD", label, 900) == ""
    assert "CHART_OF_FP_POC_5M_FX" not in CR.RULE_BY_ID


def test_poc_rule_poll_arms_watch_instead_of_sending_a_market_entry(monkeypatch):
    rule = CR.RULE_BY_ID["CHART_OF_FP_POC_5M_NAS100"]
    expected = int(BASE_MS / 1000)  # bar close aligned to the 5m grid
    bar_t = expected * 1000 - 300_000
    now = bar_t / 1000.0 + 301.0
    bars = [{"t": bar_t, "o": 99.0, "h": 99.5, "l": 98.5, "c": 99.0}]

    def fake_eval(r, market, b, now=None):
        rid = r["id"] if isinstance(r, dict) else r
        if rid != rule["id"] or market != "NAS100":
            return None
        return {"market": market, "side": -1, "risk": 5.0, "rr": 8.0,
                "label": CR.label_for(rule, market), "tf": 300, "bar_t": bar_t,
                "close": 99.0, "stop_level": None, "target_level": None,
                "rule_id": rule["id"], "entry_mode": "poc_touch",
                "poc_level": 100.0, "touch_bars": 8}

    monkeypatch.setattr(CR, "evaluate_chart", fake_eval)
    monkeypatch.setattr(CR, "_footprint_ready", lambda m, tf, t: True)
    sc = _Sc()
    bot = _Bot(sc)
    pairs = (("NAS100", "of_fp_poc_5m_nas100", 300),)
    assert CR.poll(bot, 1, fetch=lambda m, i, l: bars, now=now, pairs=pairs) == []
    assert sc.calls == []
    st = PW.status(now=now)
    assert st["armed_count"] == 1
    w = st["armed"][0]
    assert w["rule_id"] == rule["id"] and w["side"] == -1
    assert w["level"] == 100.0 and w["touch_bars"] == 8 and w["tf"] == 300
    # A second poll on the same bar does not arm the level again.
    CR.poll(bot, 1, fetch=lambda m, i, l: bars, now=now, pairs=pairs)
    assert PW.status(now=now)["armed_count"] == 1
    assert sc.calls == []


class _Sc:
    def __init__(self):
        self.running = True
        self.positions = {}
        self.chart_queue = collections.deque()
        self.calls = []

    def request_chart_entry(self, market, side, risk, rr, label="", tf=0, *, ref_price=None,
                            stop_level=None, zone_bounds=None, target_level=None):
        self.calls.append({"market": market, "side": side, "risk": risk, "rr": rr,
                           "label": label, "tf": tf, "ref_price": ref_price,
                           "stop_level": stop_level, "target_level": target_level})
        return ""


class _Mgr:
    def __init__(self, sc):
        self.sc = sc

    def allout_scanner(self, uid):
        return self.sc


class _Bot:
    def __init__(self, sc):
        self._manager = _Mgr(sc)


def test_allout_poc_hit_queues_entry_at_the_live_quote():
    from bot.allout import AllOutScanner

    bar_t = BASE_MS
    now = bar_t / 1000.0 + 301.0
    assert PW.arm("NAS100", rule_id="R1", label="chart NAS100 of_fp_poc_5m_nas100 5m",
                  side=-1, level=100.0, risk=5.0, rr=8.0, tf=300, bar_t=bar_t,
                  touch_bars=8, uid=1, now=now) is True
    calls = []

    def request(*args, **kw):
        calls.append((args, kw))
        return ""

    scanner = SimpleNamespace(positions={}, chart_queue=collections.deque(),
                              request_chart_entry=request)
    assert AllOutScanner._poc_watch_hits(scanner, "US100", 99.0, now + 1) == []
    assert calls == []
    hits = AllOutScanner._poc_watch_hits(scanner, "US100", 100.25, now + 2)
    assert len(hits) == 1 and hits[0]["level"] == 100.0 and hits[0]["price"] == 100.25
    assert len(calls) == 1
    args, kw = calls[0]
    assert args == ("US100", -1, 5.0, 8.0)
    assert kw["label"].startswith("chart NAS100") and kw["tf"] == 300
    assert kw["ref_price"] == 100.25
    # The hit level is consumed: the next quote does not send a second entry.
    assert AllOutScanner._poc_watch_hits(scanner, "US100", 100.5, now + 3) == []
    assert len(calls) == 1


def test_footprint_rule_waits_for_its_footprint_bar_then_runs_once(monkeypatch):
    now = 1_700_000_101.0                  # 1 second after a 15m bar close
    expected = int(now * 1000 // 900_000 * 900_000) - 900_000
    bars = [{"t": expected, "o": 1.0, "h": 1.1, "l": 0.9, "c": 1.0}]
    ready = iter([False, True, True])
    monkeypatch.setattr(CR, "_footprint_ready", lambda m, tf, t: next(ready, True))
    fetched = []

    def fetch(m, i, l):
        fetched.append((m, i, l))
        return bars

    eval_calls = []

    def fake_eval(r, market, b, now=None):
        eval_calls.append((r["id"], market))
        return {"market": market, "side": -1, "risk": 2.0, "rr": 8.0,
                "label": CR.label_for(r, market), "tf": 900, "bar_t": expected,
                "close": 1.0, "stop_level": None, "target_level": None,
                "rule_id": r["id"]}

    monkeypatch.setattr(CR, "evaluate_chart", fake_eval)
    sc = _Sc()
    pairs = (("NAS100", "of_fp_imb_15m_00_24", 900),)
    # Footprint bar not stored yet: no broker fetch and no evaluation.
    CR.poll(_Bot(sc), 1, fetch=fetch, now=now, pairs=pairs)
    assert fetched == [] and eval_calls == [] and sc.calls == []
    # The footprint bar arrives: the same signal bar is evaluated and queued.
    CR.poll(_Bot(sc), 1, fetch=fetch, now=now, pairs=pairs)
    assert len(fetched) == 1 and len(eval_calls) == 1 and len(sc.calls) == 1
    # Same bar already checked: no more broker fetches or evaluations.
    CR.poll(_Bot(sc), 1, fetch=fetch, now=now, pairs=pairs)
    assert len(fetched) == 1 and len(eval_calls) == 1 and len(sc.calls) == 1

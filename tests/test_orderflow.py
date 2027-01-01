"""Tests for the order-flow views and the flow rules."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from bot import chart_rules as CR
from bot import orderflow as OF

NY = ZoneInfo("America/New_York")


def _wave_bars(end_ny: datetime, n: int = 600, step: int = 300):
    """Deterministic broker-style bars with volume and several New York days."""
    t0 = end_ny - timedelta(seconds=step * (n - 1))
    bars = []
    prev = 100.0
    for i in range(n):
        px = 100.0 + 4.0 * np.sin(i / 18.0) + 0.015 * i
        o = prev
        c = float(px)
        h = max(o, c) + 0.15 + 0.05 * abs(np.sin(i / 5.0))
        l = min(o, c) - 0.15 - 0.05 * abs(np.cos(i / 6.0))
        v = 1000.0 + 600.0 * (0.5 + 0.5 * np.sin(i / 9.0))
        t = int((t0 + timedelta(seconds=step * i)).timestamp() * 1000)
        bars.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v})
        prev = c
    return bars


def test_volume_profile_and_delta_use_broker_bars():
    bars = _wave_bars(datetime(2026, 12, 29, 23, 55, tzinfo=NY), n=800)
    parsed = OF._ordered(bars)
    f = OF.build_features(parsed, profile_days=(1, 2))
    n = f["n"]
    assert n == 800 and len(f["delta"]) == n
    # delta proxy sign matches the bar close location in its high-low range
    for i in (50, 250, 799):
        assert np.sign(f["delta"][i]) == np.sign(f["clv"][i])
    poc, vah, val = OF._profile_arrays(f, 2)
    # day 3 onward has a prior-2-day profile, with POC inside the value area
    last_day = f["dates"][-1]
    day3 = [i for i, d in enumerate(f["dates"]) if d == last_day][0]
    assert np.isfinite(poc[day3]) and np.isfinite(vah[day3]) and np.isfinite(val[day3])
    assert val[day3] <= poc[day3] <= vah[day3]


def test_orderflow_replay_returns_no_overlap_trades():
    bars = _wave_bars(datetime(2026, 12, 29, 23, 55, tzinfo=NY), n=500)
    rule = {"id": "TEST_OF", "kind": "of_ema", "tf": 300, "ema_fast": 10, "ema_slow": 50,
            "touch": 0.2, "trend": 0, "window": (0, 24), "delta_filter": "none",
            "side_mode": "both", "stop_atr": 1.5, "rr": 2.0, "max_hold": 12, "be": 0.0}
    trades = OF.replay(rule, "NAS100", bars)
    assert trades, "the oscillating series must trigger EMA pullbacks"
    last_exit = -1
    for x in trades:
        assert x["entry_t"] >= last_exit
        assert np.isfinite(x["r"]) and x["reason"] in ("stop", "target", "time")
        last_exit = x["exit_t"] + 300_000


def test_flow_rules_use_orderflow_for_signal_and_replay(monkeypatch):
    rule = CR.RULE_BY_ID["CHART_OF_VA_FADE_15M_18_20"]
    end = datetime(2026, 12, 29, 18, 55, tzinfo=NY)   # closes at 19:00, entry hour 19
    bars = _wave_bars(end, n=260, step=900)
    now = end.timestamp() + 900 + 1.0
    sig = {"market": "NAS100", "side": -1, "risk": 5.0, "rr": 1.0, "label": "", "tf": 900,
           "bar_t": int(bars[-1]["t"]), "close": bars[-1]["c"], "stop_level": None,
           "target_level": None, "rule_id": ""}
    monkeypatch.setattr(OF, "signal", lambda r, m, b: dict(sig))
    got = CR.evaluate_chart(rule, "NAS100", bars, now=now)
    assert got is not None
    assert got["label"] == "chart NAS100 of_va_fade_15m_18_20 15m"
    assert got["rule_id"] == rule["id"] and got["side"] == -1
    # too few bars or outside the entry window -> no signal
    assert CR.evaluate_chart(rule, "NAS100", bars[:100], now=now) is None
    end2 = datetime(2026, 12, 29, 12, 55, tzinfo=NY)
    bars2 = _wave_bars(end2, n=260, step=900)
    assert CR.evaluate_chart(rule, "NAS100", bars2, now=end2.timestamp() + 900 + 1.0) is None
    # replay enters orderflow.replay, with broker costs
    monkeypatch.setattr(OF, "replay", lambda r, m, b: [{"rule_id": r["id"], "r": 1.25}])
    assert CR.replay_chart(rule, "NAS100", bars) == [{"rule_id": rule["id"], "r": 1.25}]


def test_flow_rules_are_registered_on_their_markets():
    for rule in CR.FLOW_RULES:
        allowed = tuple(rule["markets"])
        assert rule["prefix"] == "chart" and allowed
        assert rule["window"] in ((0, 24), (9, 11), (18, 20), (8, 10), (22, 24))
        for market in allowed:
            label = CR.label_for(rule, market)
            assert CR.rule_for_label(label)["id"] == rule["id"]
            assert CR.exit_ts(label, 1_800_000_000.0) > 1_800_000_000.0
        for market in [m for m in CR.MARKETS if m not in allowed]:
            assert CR.rule_for_label(CR.label_for(rule, market)) is None

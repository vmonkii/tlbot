from __future__ import annotations

import asyncio
import time

import pytest

from bot import allout, pa_zones
from bot.allout import AllOutScanner
from bot.brain import Brain
from bot.models import UserConfig


def _daily_bull() -> list[dict]:
    t0 = 1_700_000_000_000 - 25 * 86_400_000
    hs = [100, 101, 102, 103, 104, 106, 101, 102, 101, 102, 101, 102, 101, 102, 101, 102,
          101, 102, 104, 108, 112, 114, 116, 118, 120, 122]
    ls = [98, 98, 98, 98, 98, 98, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97,
          97, 97, 97, 97, 97, 97]
    cs = [100, 101, 102, 103, 104, 105, 100, 101, 100, 101, 100, 101, 100, 101, 100, 101,
          100, 101, 104, 108, 111, 113, 115, 117, 119, 121]
    return [{"t": t0 + i * 86_400_000, "o": cs[i] - 0.5, "h": hs[i], "l": ls[i], "c": cs[i],
             "v": 1.0} for i in range(len(cs))]


def _daily_bear() -> list[dict]:
    return [{"t": b["t"], "o": 200 - b["o"], "h": 200 - b["l"], "l": 200 - b["h"],
             "c": 200 - b["c"], "v": 1.0} for b in _daily_bull()]


def _bars_long() -> list[dict]:
    t0 = 1_700_000_000_000
    bars = []
    prev = 100.0
    for i in range(60):
        o = prev
        c = prev + (0.2 if i % 2 == 0 else -0.15)
        bars.append({"t": t0 + i * 900_000, "o": o, "h": max(o, c) + 0.5,
                     "l": min(o, c) - 0.5, "c": c, "v": 1.0})
        prev = c
    bars.append({"t": t0 + 60 * 900_000, "o": 100.2, "h": 100.5, "l": 99.2, "c": 99.6, "v": 1.0})
    bars.append({"t": t0 + 61 * 900_000, "o": 99.6, "h": 102.0, "l": 99.5, "c": 101.8, "v": 1.0})
    prev = 101.8
    for i in range(10):
        o = prev
        c = prev + 0.08
        bars.append({"t": t0 + (62 + i) * 900_000, "o": o, "h": max(o, c) + 0.15,
                     "l": min(o, c) - 0.15, "c": c, "v": 1.0})
        prev = c
    bars.append({"t": t0 + 72 * 900_000, "o": 100.6, "h": 101.5, "l": 100.45, "c": 101.45, "v": 1.0})
    return bars


def _bars_short() -> list[dict]:
    return [{"t": b["t"], "o": 220 - b["o"], "h": 220 - b["l"], "l": 220 - b["h"],
             "c": 220 - b["c"], "v": 1.0} for b in _bars_long()]


def test_pa_long_zone_stop_and_daily_structure_filter():
    bars, daily = _bars_long(), _daily_bull()
    sig = pa_zones.evaluate("BTCUSD", bars, daily)
    assert sig is not None and sig["side"] == 1
    assert sig["label"] == "pa BTCUSD ob_daily 15m"
    assert sig["zone_bounds"] == (99.2, 100.5)
    # The last bearish candle's full wick is the zone; stop sits 0.25 ATR below it.
    assert sig["atr"] == pytest.approx(0.932930575, rel=1e-6)
    assert sig["stop_level"] == pytest.approx(99.2 - 0.25 * sig["atr"], abs=1e-9)
    assert sig["risk"] == pytest.approx(101.45 - sig["stop_level"], abs=1e-9)
    assert sig["rr"] == 4.0 and sig["struct"] == 1
    # Daily bearish structure blocks longs; missing daily bars also block it.
    assert pa_zones.evaluate("BTCUSD", bars, _daily_bear()) is None
    assert pa_zones.evaluate("BTCUSD", bars, None) is None
    assert pa_zones.evaluate("SOLUSD", bars, _daily_bull())["side"] == 1


def test_pa_short_zone_mirrors_long_rules():
    sig = pa_zones.evaluate("SOLUSD", _bars_short(), _daily_bear())
    assert sig is not None and sig["side"] == -1
    assert sig["stop_level"] == pytest.approx(sig["zone_hi"] + 0.25 * sig["atr"], abs=1e-9)
    assert sig["risk"] == pytest.approx(sig["stop_level"] - sig["close"], abs=1e-9)
    assert sig["label"] == "pa SOLUSD ob_daily 15m"
    assert pa_zones.evaluate("SOLUSD", _bars_short(), _daily_bull()) is None


def test_pa_uses_one_signal_per_zone():
    bars = _bars_long()
    assert pa_zones.evaluate("BTCUSD", bars, _daily_bull()) is not None
    # A second rejection from the same zone must not fire again.
    t0 = bars[-1]["t"]
    retest = {"t": t0 + 900_000, "o": 101.0, "h": 101.5, "l": 100.5, "c": 101.4, "v": 1.0}
    assert pa_zones.evaluate("BTCUSD", bars + [retest], _daily_bull()) is None


def test_pa_costs_and_key_levels():
    assert pa_zones.required_risk("BTCUSD", 100.0) == pytest.approx(
        8.0 * pa_zones.SPREAD_FRAC["BTCUSD"] * 100.0)
    assert pa_zones.required_risk("UNKNOWN", 100.0) == 0.0
    assert pa_zones.cost_price("SOLUSD", 50.0) == pytest.approx(
        pa_zones.SPREAD_FRAC["SOLUSD"] * 50.0)
    bars = _bars_long()
    lv = pa_zones.key_levels("BTCUSD", bars, 15, price=101.45, daily_bars=_daily_bull())
    assert lv["support"] is not None and lv["support"]["lo"] <= 101.45
    assert lv["resistance"] is not None and lv["resistance"]["hi"] >= 101.45
    assert lv["pdh"] > lv["pdl"]
    assert all(z["kind"] in {"fvg", "order block", "swing high", "swing low"}
               for z in lv["zones"])


class _Scanner:
    def __init__(self):
        self.running = True
        self.positions: dict = {}
        self.chart_queue: list = []
        self.calls: list[dict] = []

    def request_chart_entry(self, market, side, risk, rr, label="", tf=0, **kwargs):
        self.calls.append({"market": market, "side": side, "risk": risk, "rr": rr,
                           "label": label, "tf": tf, **kwargs})
        return ""


class _Bot:
    def __init__(self, scanner):
        self.scanner = scanner

        class Manager:
            def allout_scanner(inner, uid):
                return scanner

        self._manager = Manager()


def test_poll_queues_zone_metadata_once_per_bar(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "pa.db"))
    monkeypatch.setattr(pa_zones, "_seen", None)
    monkeypatch.setattr(pa_zones, "_checked", {})
    bars, daily = _bars_long(), _daily_bull()
    now = bars[-1]["t"] / 1000.0 + 900 + 5
    calls = []

    def fetch(market, interval, limit):
        calls.append((market, interval, limit))
        return daily if interval == "D" else bars

    sc = _Scanner()
    queued = pa_zones.poll(_Bot(sc), 1, fetch=fetch, pairs=(("BTCUSD", "ob_daily", "15m"),), now=now)
    assert queued == ["pa BTCUSD ob_daily 15m"]
    assert ("BTCUSD", "15", pa_zones.BARS_LIMIT) in calls
    assert ("BTCUSD", "D", 120) in calls
    c = sc.calls[0]
    sig = pa_zones.evaluate("BTCUSD", bars, daily)
    assert c["market"] == "BTCUSD" and c["side"] == 1 and c["tf"] == 900
    assert c["label"] == "pa BTCUSD ob_daily 15m"
    assert c["ref_price"] == pytest.approx(101.45)
    assert c["stop_level"] == pytest.approx(sig["stop_level"])
    assert c["zone_bounds"] == (99.2, 100.5)
    assert c["risk"] == pytest.approx(sig["risk"]) and c["rr"] == 4.0


def test_poll_skips_stale_bar_and_held_market(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "pa2.db"))
    monkeypatch.setattr(pa_zones, "_seen", None)
    monkeypatch.setattr(pa_zones, "_checked", {})
    bars, daily = _bars_long(), _daily_bull()
    late = bars[-1]["t"] / 1000.0 + 900 + 500
    fetch = lambda market, interval, limit: daily if interval == "D" else bars
    sc = _Scanner()
    assert pa_zones.poll(_Bot(sc), 1, fetch=fetch, pairs=(("BTCUSD", "ob_daily", "15m"),),
                         now=late) == []
    assert sc.calls == []
    monkeypatch.setattr(pa_zones, "_checked", {})
    held = _Scanner()
    held.positions = {"BTCUSD": object()}
    fresh = bars[-1]["t"] / 1000.0 + 900 + 5
    assert pa_zones.poll(_Bot(held), 1, fetch=fetch, pairs=(("BTCUSD", "ob_daily", "15m"),),
                         now=fresh) == []
    assert held.calls == []


class _Client:
    def __init__(self, price: float):
        self.price = price

    def get_last_price(self, symbol):
        return self.price


def _scanner(tmp_path, name="pa.db") -> AllOutScanner:
    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / name),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    return sc


def _queue_pa(sc, *, side=1, risk=2.48, ref=101.45, stop=98.97, zone=(99.2, 100.5),
              label="pa BTCUSD ob_daily 15m", tf=900):
    return sc.request_chart_entry("BTCUSD", side, risk, 4.0, label=label, tf=tf,
                                  ref_price=ref, stop_level=stop, zone_bounds=zone)


def test_pa_entry_uses_zone_stop_and_no_trailing(tmp_path):
    sc = _scanner(tmp_path)
    said = []
    sc.notify = said.append
    assert _queue_pa(sc) == ""
    asyncio.run(sc._drain_chart_queue(_Client(101.2)))
    p = sc.positions["BTCUSD"]
    assert p.side == 1 and p.entry == pytest.approx(101.2)
    assert p.stop == pytest.approx(98.5)  # 98.97 exact stop, rounded down to tick
    assert p.stop < 99.2  # below the demand zone, not a moving stop distance
    assert p.target > p.entry and p.trail == 0.0
    assert p.setup_label == "pa BTCUSD ob_daily 15m" and p.tf == 900
    assert said and "took pa BTCUSD ob_daily 15m LONG" in said[0]
    assert allout.PROVEN_HOLD_HOURS[900] == 24.0


def test_pa_entry_rejects_chasing_and_wrong_side_of_stop(tmp_path):
    cases = [
        (102.5, "left the demand zone", {}),
        (98.0, "beyond the setup stop", {}),
        (101.2, "0.48R past the setup entry", {"zone": (99.2, 101.5), "ref": 100.0}),
    ]
    for i, (price, want, extra) in enumerate(cases):
        sc = _scanner(tmp_path, f"pa_guard_{i}.db")
        said = []
        sc.notify = said.append
        kw = {"zone": (99.2, 100.5), "ref": 101.45}
        kw.update(extra)
        assert _queue_pa(sc, **kw) == ""
        asyncio.run(sc._drain_chart_queue(_Client(price)))
        assert sc.positions == {}, (price, said)
        assert any(want in msg for msg in said), (price, said)


def test_ltf_and_proven_entries_share_the_drift_guard(tmp_path):
    sc = _scanner(tmp_path, "pa_ltf.db")
    said = []
    sc.notify = said.append
    assert sc.request_chart_entry("US30", 1, 1.0, 3.0, label="ltf US30 rsi_htf 5m", tf=300,
                                  ref_price=100.0, stop_level=99.0) == ""
    asyncio.run(sc._drain_chart_queue(_Client(100.5)))
    assert sc.positions == {}
    assert any("0.50R past the setup entry" in msg for msg in said)
    sc2 = _scanner(tmp_path, "pa_proven.db")
    said2 = []
    sc2.notify = said2.append
    assert sc2.request_chart_entry("XAUUSD", 1, 1.0, 3.0, label="proven XAUUSD momentum 4h", tf=14400,
                                   ref_price=100.0, stop_level=99.0) == ""
    asyncio.run(sc2._drain_chart_queue(_Client(100.6)))
    assert sc2.positions == {}
    assert any("0.60R past the setup entry" in msg for msg in said2)


def test_caption_shows_poi_levels_not_indicator_score():
    from bot import charts

    s = {"name": "BTCUSD", "side": 1, "kind": "order block zone", "tf_min": 15,
         "entry": 101.45, "stop": 98.97, "target": 108.9, "score": 85,
         "zone_lo": 99.2, "zone_hi": 100.5, "structure": "bullish", "validated": True,
         "support": {"lo": 98.0, "hi": 99.2, "kind": "order block"},
         "resistance": {"lo": 108.0, "hi": 109.0, "kind": "swing high"},
         "pdh": 110.0, "pdl": 96.0, "at": int(time.time())}
    cap = charts._tv_caption("BTCUSD", s, [])
    assert "POI zone 99.2-100.5 | bullish structure" in cap
    assert "support 98-99.2" in cap and "resistance 108-109" in cap
    assert "Prior day high 110 | low 96" in cap
    assert "validated zone" in cap and "Clean score" not in cap

from __future__ import annotations

import asyncio

import pytest

from bot import allout, narrative, pa_zones, poi_limit
from bot.allout import AllOutScanner
from bot.brain import Brain
from bot.models import UserConfig

DAY = (1_700_000_000_000 // 86_400_000) * 86_400_000


def _daily() -> list[dict]:
    hs = [100, 101, 102, 103, 104, 106, 101, 102, 101, 102, 101, 102, 101, 102,
          106, 110, 114, 118, 122, 126]
    ls = [98, 98, 98, 98, 98, 98, 97, 97, 97, 97, 97, 97, 97, 97,
          97, 97, 97, 97, 97, 97]
    cs = [100, 101, 102, 103, 104, 105, 100, 101, 100, 101, 100, 101, 100, 101,
          104, 108, 111, 113, 115, 117]
    return [{"t": DAY - (len(cs) - i) * 86_400_000, "o": cs[i] - 0.5, "h": hs[i],
             "l": ls[i], "c": cs[i], "v": 1.0} for i in range(len(cs))]


def _bars() -> list[dict]:
    bars: list[dict] = []
    prev_day = DAY - 86_400_000
    for i in range(40):
        o = 100 + 0.1 * (i % 3)
        c = o + (0.15 if i % 2 == 0 else -0.15)
        lo = min(o, c) - 0.2
        hi = max(o, c) + 0.2
        if i == 10:
            lo = 98.8          # prior-day low near the new POI -> confluence
        bars.append({"t": prev_day + i * 900_000, "o": o, "h": hi, "l": lo, "c": c, "v": 1.0})
    for i in range(12):
        o = 100.5 + 0.05 * (i % 2)
        c = o + 0.05
        bars.append({"t": DAY + i * 900_000, "o": o, "h": c + 0.2, "l": o - 0.2, "c": c, "v": 1.0})
    # Bearish order block candle (full wick is the demand zone 98.9 - 100.7).
    bars.append({"t": DAY + 12 * 900_000, "o": 100.5, "h": 100.7, "l": 98.9, "c": 99.3, "v": 1.0})
    # Displacement up creates the zone.
    bars.append({"t": DAY + 13 * 900_000, "o": 99.3, "h": 103.2, "l": 99.2, "c": 103.1, "v": 1.0})
    # A bearish pullback bar only touches the far edge; no engulfing/rejection close.
    bars.append({"t": DAY + 14 * 900_000, "o": 100.0, "h": 100.1, "l": 98.9, "c": 99.4, "v": 1.0})
    return bars


def _mirror(rows: list[dict]) -> list[dict]:
    return [{"t": b["t"], "o": 200 - b["o"], "h": 200 - b["l"], "l": 200 - b["h"],
             "c": 200 - b["c"], "v": b.get("v", 1.0)} for b in rows]


def test_poi_limit_fills_without_engulfing_or_rejection_close():
    bars, daily = _bars(), _daily()
    assert bars[-1]["c"] < bars[-1]["o"]          # last bar closes down, not an engulfing up candle
    sig = poi_limit.evaluate("BTCUSD", bars, daily)
    assert sig is not None and sig["side"] == 1
    assert sig["label"] == "poi BTCUSD ob_edge 15m"
    assert sig["entry"] == pytest.approx(98.9)
    assert sig["zone_bounds"] == (98.9, 100.7)
    assert sig["stop_level"] < 98.9 and sig["rr"] == 4.0
    assert sig["risk"] == pytest.approx(98.9 - sig["stop_level"])
    assert sig["target"] == pytest.approx(98.9 + 4.0 * sig["risk"])
    assert poi_limit.evaluate("BTCUSD", bars[:-1], daily) is None   # no fill before the touch


def test_poi_limit_short_mirror_fills_at_supply_poi():
    bars, daily = _mirror(_bars()), _mirror(_daily())
    sig = poi_limit.evaluate("BTCUSD", bars, daily)
    assert sig is not None and sig["side"] == -1
    assert sig["entry"] == pytest.approx(101.1)
    assert sig["stop_level"] > 101.1
    assert sig["rr"] == 4.0


def test_poi_limit_covers_all_asset_classes_and_timeframes():
    markets = {m for m, _s, _t in poi_limit.PAIRS}
    assert {"BTCUSD", "SOLUSD"} <= markets
    assert {"NAS100", "US30", "SPX500"} <= markets
    assert "XAUUSD" in markets
    assert {"EURUSD", "GBPUSD", "USDJPY"} <= markets
    assert {tf for _m, _s, tf in poi_limit.PAIRS} == {"5m", "15m", "1h", "4h", "1d"}
    for market, setup, tf in poi_limit.PAIRS:
        assert setup in poi_limit.SETUPS
        assert tf in poi_limit.TF_SECONDS
        assert poi_limit.SETUPS[setup]["use_conf"] is True
        assert pa_zones.required_risk(market, 100.0) > 0.0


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


def test_poi_limit_poll_queues_limit_metadata_once_per_bar(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "poi.db"))
    monkeypatch.setattr(poi_limit, "_seen", None)
    monkeypatch.setattr(poi_limit, "_checked", {})
    bars, daily = _bars(), _daily()
    now = bars[-1]["t"] / 1000.0 + 900 + 5
    calls = []

    def fetch(market, interval, limit):
        calls.append((market, interval, limit))
        return daily if interval == "D" else bars

    sc = _Scanner()
    queued = poi_limit.poll(_Bot(sc), 1, fetch=fetch,
                            pairs=(("BTCUSD", "ob_edge", "15m"),), now=now)
    assert queued == ["poi BTCUSD ob_edge 15m"]
    assert sc.calls and sc.calls[0]["market"] == "BTCUSD" and sc.calls[0]["side"] == 1
    assert sc.calls[0]["label"] == "poi BTCUSD ob_edge 15m" and sc.calls[0]["tf"] == 900
    assert sc.calls[0]["ref_price"] == pytest.approx(98.9)
    assert sc.calls[0]["zone_bounds"] == (98.9, 100.7)
    assert sc.calls[0]["rr"] == 4.0
    # Same bar is not queued twice.
    assert poi_limit.poll(_Bot(sc), 1, fetch=fetch,
                          pairs=(("BTCUSD", "ob_edge", "15m"),), now=now) == []
    # Stale bar is skipped.
    monkeypatch.setattr(poi_limit, "_checked", {})
    late = now + 400
    sc2 = _Scanner()
    assert poi_limit.poll(_Bot(sc2), 1, fetch=fetch,
                          pairs=(("BTCUSD", "ob_edge", "15m"),), now=late) == []
    assert sc2.calls == []


class _Client:
    def __init__(self, price: float):
        self.price = price

    def get_last_price(self, symbol):
        return self.price


def _scanner(tmp_path, name="poi.db") -> AllOutScanner:
    sc = AllOutScanner(1, UserConfig(broker="tradelocker"), Brain(tmp_path / name),
                       {"exec": "paper", "scope": "all"})
    sc.running = True
    return sc


def test_poi_limit_allout_fixed_stop_no_trail_goal_hold_and_narrative(tmp_path):
    sc = _scanner(tmp_path)
    said = []
    sc.notify = said.append
    sig = poi_limit.evaluate("BTCUSD", _bars(), _daily())
    assert sig is not None
    assert sc.request_chart_entry(
        "BTCUSD", sig["side"], sig["risk"], sig["rr"], label=sig["label"], tf=900,
        ref_price=sig["ref_price"], stop_level=sig["stop_level"],
        zone_bounds=sig["zone_bounds"]) == ""
    asyncio.run(sc._drain_chart_queue(_Client(99.0)))
    p = sc.positions["BTCUSD"]
    assert p.side == 1 and p.entry == pytest.approx(99.0)
    assert p.stop == pytest.approx(98.0)           # exact zone stop, tick-rounded down
    assert p.stop < sig["stop_level"] < 98.9
    assert p.trail == 0.0 and p.setup_label == "poi BTCUSD ob_edge 15m"
    assert allout.POI_HOLD_HOURS[900] == 24.0
    assert said and "took poi BTCUSD ob_edge 15m LONG" in said[0]
    story = p.context.get("narrative") or {}
    assert "POI limit fill" in story.get("why", "")
    assert "no engulfing wait" in story.get("why", "")


def test_narrative_shows_chart_context_for_poi_note():
    story = narrative.attach(
        {"strategy": {"mode": "chart_setup", "setup_label": "poi NAS100 ob_edge 1h",
                      "tf": 3600, "side": 1}, "market": {"asset_class": "indices"}},
        symbol="NAS100", side=1, entry=100.0, stop=99.0, target=104.0,
        source="chart",
        note="chart setup poi NAS100 ob_edge 1h | long POI limit fill with confluence "
             "(no engulfing wait); fixed stop beyond the zone; 4R target")
    assert "POI limit fill with confluence" in story["why"]
    assert "NAS100" in story["why"] and "LONG" in story["text"]

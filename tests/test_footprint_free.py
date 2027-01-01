"""Tests for free footprint sources and footprint entry rules (2027-01-01)."""
import json
import urllib.parse
from datetime import datetime, timezone

import numpy as np
import pytest

from bot import footprint as FP
from bot import orderflow as OF

BASE_MS = (1_700_000_000_000 // 300_000) * 300_000


def test_dukascopy_decodes_bid_ask_volume_and_tick_rule():
    doc = {
        "timestamp": BASE_MS,
        "multiplier": 0.01,
        "bid": 100.0,
        "ask": 100.02,
        "times": [0, 1000, 1000],
        "bids": [0, 2, -4],
        "asks": [0, 2, -4],
        "bidVolumes": [2_000_000, 3_000_000, 3_000_000],
        "askVolumes": [1_000_000, 3_000_000, 3_000_000],
    }
    trades = FP.trades_from_dukascopy(doc)
    assert sum(t["size"] for t in trades if t["side"] == "B") == 7.0
    assert sum(t["size"] for t in trades if t["side"] == "A") == 8.0
    assert trades[0] == {"ts_event": BASE_MS, "price": 100.01, "size": 1.0, "side": "B"}
    # Equal bid/ask volume uses the tick rule: up-tick buys, down-tick sells.
    up = [t for t in trades if t["ts_event"] == BASE_MS + 1000 and t["side"] == "B"]
    down = [t for t in trades if t["ts_event"] == BASE_MS + 2000 and t["side"] == "A"]
    assert up and up[0]["size"] == 6.0 and up[0]["price"] == 100.03
    assert down and down[0]["size"] == 6.0 and round(down[0]["price"], 2) == 99.99
    # Flip swaps aggressor sides (USDJPY CME 6J only; Dukascopy USD-JPY is not flipped).
    flipped = FP.trades_from_dukascopy(doc, flip=True)
    assert sum(t["size"] for t in flipped if t["side"] == "B") == 8.0
    assert sum(t["size"] for t in flipped if t["side"] == "A") == 7.0
    when = datetime(2026, 12, 5, 7, 45, tzinfo=timezone.utc)
    assert FP.dukascopy_url("NAS100", when).endswith("/USATECH.IDX-USD/2026/12/5/7")
    assert FP.DUKASCOPY["USDJPY"]["flip"] is False
    assert set(FP.DUKASCOPY) == set(FP.CME) == set(FP.TICKSTREAM)


def test_dukascopy_constant_placeholder_volumes_use_tick_rule():
    # Indices publish one fixed ask/bid volume per quote (290/220). Do not
    # turn that placeholder into a constant positive delta; follow the price.
    doc = {
        "timestamp": BASE_MS,
        "multiplier": 0.01,
        "bid": 100.0,
        "ask": 100.02,
        "times": [0, 1000, 1000],
        "bids": [0, -1, -1],
        "asks": [0, -1, -1],
        "bidVolumes": [1_000_000, 1_000_000, 1_000_000],
        "askVolumes": [2_000_000, 2_000_000, 2_000_000],
    }
    trades = FP.trades_from_dukascopy(doc)
    assert sum(t["size"] for t in trades if t["side"] == "B") == 3.0
    assert sum(t["size"] for t in trades if t["side"] == "A") == 6.0
    down = [t for t in trades if t["ts_event"] == BASE_MS + 1000]
    assert len(down) == 1 and down[0]["side"] == "A" and down[0]["size"] == 3.0


def test_tickstream_rest_parses_real_cme_ticks(monkeypatch):
    calls = {}

    def fake_http(url, headers=None, timeout=30.0):
        calls["url"] = url
        calls["auth"] = (headers or {}).get("Authorization")
        rows = {
            "ticks": [
                {"tsu": BASE_MS * 1000, "price": 100.25, "size": 3, "side": "buy"},
                {"tsu": (BASE_MS + 1000) * 1000, "price": 100.0, "size": 2, "side": "sell"},
            ]
        }
        return json.dumps(rows).encode("utf-8")

    monkeypatch.setattr(FP, "_http_bytes", fake_http)
    rows = FP.tickstream_ticks("NAS100", BASE_MS, BASE_MS + 3_600_000, key="ts-test")
    assert len(rows) == 2
    assert rows[0]["ts_event"] == BASE_MS and rows[0]["price"] == 100.25
    assert rows[0]["size"] == 3 and rows[0]["side"] == "buy"
    assert rows[1]["ts_event"] == BASE_MS + 1000 and rows[1]["side"] == "sell"
    query = urllib.parse.parse_qs(urllib.parse.urlparse(calls["url"]).query)
    assert query["symbol"] == ["NQ"] and query["order"] == ["asc"]
    assert query["limit"] == ["10000"]
    assert calls["auth"] == "Bearer ts-test"
    assert FP.tickstream_symbol("NAS100") == "NQ" and FP.tickstream_symbol("US30") == "YM"
    assert FP.TICKSTREAM["USDJPY"]["flip"] is True
    monkeypatch.setattr(FP, "tickstream_ticks", lambda *a, **k: rows)
    start = datetime.fromtimestamp(BASE_MS / 1000, tz=timezone.utc)
    end = datetime.fromtimestamp((BASE_MS + 300_000) / 1000, tz=timezone.utc)
    bars = FP.tickstream_bars("NAS100", start, end, tfs=(300,))[300]
    assert len(bars) == 1
    assert bars[0]["buy"] == 3 and bars[0]["sell"] == 2 and bars[0]["delta"] == 1


def test_tickstream_keeps_identical_fills_and_pages_by_last_second(monkeypatch):
    calls = []
    t0, t1, t2 = BASE_MS, BASE_MS + 1000, BASE_MS + 2000
    fill = {"tsu": t1 * 1000, "price": 101.0, "size": 2, "side": "buy"}
    pages = [
        {"ticks": [{"tsu": t0 * 1000, "price": 100.0, "size": 1, "side": "buy"},
                   dict(fill), dict(fill)], "truncated": True, "count": 3},
        {"ticks": [dict(fill), dict(fill),
                   {"tsu": t2 * 1000, "price": 102.0, "size": 1, "side": "sell"}],
         "truncated": False, "count": 3},
    ]

    def fake_http(url, headers=None, timeout=30.0):
        calls.append(url)
        return json.dumps(pages[len(calls) - 1]).encode("utf-8")

    monkeypatch.setattr(FP, "_http_bytes", fake_http)
    rows = FP.tickstream_ticks("NAS100", BASE_MS, BASE_MS + 3_600_000, key="ts-test")
    # The partial last second of page 1 is dropped, then page 2 returns all
    # fills in that second. Identical rows stay as separate fills.
    assert [int(r["ts_event"]) for r in rows] == [t0, t1, t1, t2]
    assert len(calls) == 2
    q2 = urllib.parse.parse_qs(urllib.parse.urlparse(calls[1]).query)
    assert int(q2["start"][0]) == t1 // 1000


def test_tickstream_pagination_never_sends_equal_start_and_end(monkeypatch):
    calls = []
    start_ms = BASE_MS
    stop_ms = BASE_MS + 3_600_000
    stop_sec = stop_ms // 1000
    fill = {"tsu": stop_sec * 1_000_000, "price": 101.0, "size": 2, "side": "buy"}
    pages = [
        {"ticks": [{"tsu": (stop_sec - 5) * 1_000_000, "price": 100.0, "size": 1,
                   "side": "buy"}, dict(fill)], "truncated": True},
        {"ticks": [dict(fill)], "truncated": False},
    ]

    def fake_http(url, headers=None, timeout=30.0):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        a, b = int(q["start"][0]), int(q["end"][0])
        assert a < b, f"bad_range: start={a} end={b}"
        calls.append((a, b))
        return json.dumps(pages[len(calls) - 1]).encode("utf-8")

    monkeypatch.setattr(FP, "_http_bytes", fake_http)
    rows = FP.tickstream_ticks("NAS100", start_ms, stop_ms, key="ts-test")
    assert len(rows) == 2 and int(rows[-1]["ts_event"]) == stop_sec * 1000
    assert calls[1][0] == stop_sec and calls[1][1] == stop_sec + 1


def test_tickstream_http_error_shows_api_code_and_message(monkeypatch):
    import io
    import urllib.error

    def boom(url, headers=None, timeout=30.0):
        raise urllib.error.HTTPError(
            url, 400, "Bad Request", {},
            io.BytesIO(b'{"error":{"code":"bad_request","message":"limit must be 10000 or less","status":400}}'))

    monkeypatch.setattr(FP, "_http_bytes", boom)
    with pytest.raises(RuntimeError) as excinfo:
        FP.tickstream_ticks("NAS100", BASE_MS, BASE_MS + 3_600_000, key="ts-test")
    msg = str(excinfo.value)
    assert "tickstream HTTP 400" in msg
    assert "bad_request" in msg and "limit must be 10000 or less" in msg


def test_tickstream_bad_range_returns_rows_collected_so_far(monkeypatch):
    import io
    import urllib.error

    calls = []

    def fake_http(url, headers=None, timeout=30.0):
        calls.append(url)
        if len(calls) == 1:
            row = {"tsu": BASE_MS * 1000, "price": 100.5, "size": 1, "side": "buy"}
            return json.dumps({"ticks": [row], "truncated": False}).encode("utf-8")
        raise urllib.error.HTTPError(
            url, 400, "Bad Request", {},
            io.BytesIO(b'{"error":{"code":"bad_range","message":"start must be before end","status":400}}'))

    monkeypatch.setattr(FP, "_http_bytes", fake_http)
    # Two hourly windows: first returns one tick, second meets the clamped end.
    rows = FP.tickstream_ticks("NAS100", BASE_MS, BASE_MS + 7_200_000, key="ts-test")
    assert len(rows) == 1 and len(calls) == 2


def test_footprint_imbalance_rule_uses_prior_bar_with_fp_lag():
    n = 7
    t0 = BASE_MS
    bars = [{"t": t0 + i * 900_000, "o": 100.0 + i * 0.1, "h": 101.0 + i * 0.1,
             "l": 99.0 + i * 0.1, "c": 100.5 + i * 0.1, "v": 10.0} for i in range(n)]
    keys = ("delta", "delta_ratio", "poc_imb", "poc_delta", "buy_levels", "sell_levels")
    fp = {k: np.zeros(n, dtype=float) for k in keys}
    fp["has"] = np.zeros(n, dtype=bool)
    fp["has"][5] = True
    fp["sell_levels"][5] = 3.0
    fp["delta"][5] = -5.0
    fp["delta_ratio"][5] = -0.30
    rule = {
        "id": "TEST_FP", "kind": "of_fp_imb", "tf": 900, "fp_levels": 2,
        "fp_ratio": 0.1, "fp_filter": "strong", "fp_min": 0.15, "side_mode": "short",
        "trend": 0, "window": (0, 24), "delta_filter": "none",
    }
    _f, _long, short = OF._signal_indices(bars, rule, use_footprint=True, footprint=fp)
    assert short.tolist() == [5]
    lagged = dict(rule, fp_lag=1)
    f1, _long1, short1 = OF._signal_indices(bars, lagged, use_footprint=True, footprint=fp)
    assert short1.tolist() == [6]
    assert not bool(f1["fp_has"][5]) and bool(f1["fp_has"][6])


def test_source_selection_prefers_free_tickstream_then_dukascopy(monkeypatch):
    for key in ("FOOTPRINT_SOURCE", "DATABENTO_API_KEY", "TICKSTREAM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert FP.select_source() == "dukascopy"
    st = FP.feed_status()
    assert st["source"] == "dukascopy" and st["configured"] is True
    monkeypatch.setenv("TICKSTREAM_API_KEY", "ts-test")
    assert FP.select_source() == "tickstream"
    monkeypatch.setenv("DATABENTO_API_KEY", "db-test")
    assert FP.select_source() == "databento"
    monkeypatch.setenv("FOOTPRINT_SOURCE", "dukascopy")
    assert FP.select_source() == "dukascopy"


def test_replay_chart_uses_footprint_for_footprint_rules(monkeypatch):
    from bot import chart_rules as CR

    seen = {}

    def fake_replay(rule, market, bars, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(OF, "replay", fake_replay)
    bar = [{"t": BASE_MS, "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0}]
    CR.replay_chart(CR.RULE_BY_ID["CHART_OF_FP_IMB_15M_00_24"], "NAS100", bar)
    assert seen.get("use_footprint") is True
    seen.clear()
    CR.replay_chart(CR.RULE_BY_ID["CHART_OF_VWAP_5M_18_20"], "NAS100", bar)
    assert not seen.get("use_footprint")

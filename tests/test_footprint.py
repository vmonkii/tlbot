"""Tests for real footprint data (Databento / Binance trades and broker depth)."""
import time
from types import SimpleNamespace

import numpy as np

from bot import footprint as FP
from bot import orderflow as OF

BASE_MS = (1_700_000_000_000 // 300_000) * 300_000
BASE_NS = BASE_MS * 1_000_000


def test_build_bars_splits_buy_and_sell_at_each_price():
    trades = [
        {"ts_event": BASE_NS + 1_000_000, "price": 100.0, "size": 10, "side": "B"},
        {"ts_event": BASE_NS + 2_000_000, "price": 100.25, "size": 30, "side": b"A"},
        {"ts_event": BASE_NS + 3_000_000, "price": 100.25, "size": 5, "side": "N"},
        {"ts_event": BASE_NS + 300_000_000_000, "price": 101.0, "size": 7, "side": "B"},
    ]
    bars = FP.build_bars(trades, 300)
    assert len(bars) == 2
    b = bars[0]
    assert b["t"] == BASE_MS
    assert (b["o"], b["h"], b["l"], b["c"]) == (100.0, 100.25, 100.0, 100.25)
    assert b["buy"] == 10 and b["sell"] == 30 and b["neutral"] == 5
    assert b["delta"] == -20 and b["trades"] == 3
    assert b["levels"] == [[100.0, 10.0, 0.0, 0.0], [100.25, 0.0, 30.0, 5.0]]
    assert b["poc"] == 100.25 and b["poc_buy"] == 0 and b["poc_sell"] == 30
    assert b["poc_delta"] == -30 and b["poc_imb"] == -1
    assert bars[1]["t"] == BASE_MS + 300_000 and bars[1]["delta"] == 7


def test_usdjpy_flip_and_binance_maker_flag():
    b = FP.build_bars([
        {"ts_event": BASE_MS, "price": 100.0, "size": 10, "side": "B"},
        {"ts_event": BASE_MS, "price": 100.0, "size": 30, "side": "A"},
    ], 300, flip=True)
    assert b[0]["buy"] == 30 and b[0]["sell"] == 10 and b[0]["delta"] == 20
    bb = FP.build_bars([
        {"ts_event": BASE_MS, "price": 100.0, "size": 4, "m": False},
        {"ts_event": BASE_MS, "price": 100.0, "size": 6, "m": True},
    ], 60)
    assert bb[0]["buy"] == 4 and bb[0]["sell"] == 6 and bb[0]["delta"] == -2
    assert FP.CME["USDJPY"]["flip"] is True
    assert FP.cme_symbol("USDJPY") == ("6J.c.0", "continuous")
    assert FP.cme_symbol("NAS100") == ("NQ.c.0", "continuous")


def test_state_roundtrip_and_orderflow_uses_real_footprint_delta(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    trades = [
        {"ts_event": BASE_NS, "price": 100.25, "size": 20, "side": "A"},
        {"ts_event": BASE_NS, "price": 100.0, "size": 5, "side": "B"},
    ]
    bars = FP.build_bars(trades, 300)
    FP.write_state(FP.state_path(), {
        "updated": time.time(), "source": "databento",
        "markets": {"NAS100": {"300": bars}},
    })
    assert FP.load_bars("NAS100", 300)[0]["delta"] == -15
    al2 = FP.aligned("NAS100", 300, [BASE_MS, BASE_MS + 300_000])
    assert al2["has"].tolist() == [True, False]
    assert al2["delta"][0] == -15 and al2["delta"][1] == 0

    # Broker bar closes strong (proxy delta positive), footprint delta is negative.
    parsed = OF._ordered([{"t": BASE_MS, "o": 100.0, "h": 101.0, "l": 99.0,
                           "c": 101.0, "v": 50.0}])
    al = FP.aligned("NAS100", 300, parsed["t"])
    f_no = OF.build_features(parsed)
    assert f_no["delta_proxy"][0] > 0 and not f_no["fp_has"][0]
    f_fp = OF.build_features(parsed, footprint=al)
    assert f_fp["fp_has"][0] and f_fp["delta"][0] == -15
    assert f_fp["delta_proxy"][0] > 0 and f_fp["fp_ratio"][0] == -0.6


def test_signal_uses_footprint_and_replay_does_not(monkeypatch):
    monkeypatch.setattr(FP, "aligned", lambda market, tf, ts, path=None: {
        "has": np.ones(len(ts), dtype=bool), "delta": np.ones(len(ts), dtype=float),
        "delta_ratio": np.ones(len(ts), dtype=float),
        "poc_imb": np.zeros(len(ts), dtype=float), "poc_delta": np.zeros(len(ts), dtype=float),
    })
    bars = [{"t": BASE_MS + i * 300_000, "o": 100.0 + i, "h": 101.0 + i, "l": 99.0 + i,
             "c": 100.5 + i, "v": 10.0} for i in range(4)]
    rule = {"id": "T", "kind": "of_ema", "tf": 300, "ema_fast": 2, "ema_slow": 3, "touch": 0.0,
            "trend": 0, "window": (0, 24), "delta_filter": "none", "side_mode": "both",
            "stop_atr": 1.5, "rr": 1.0, "max_hold": 2}
    f_on, _, _ = OF._signal_indices(bars, rule, market="NAS100", use_footprint=True)
    assert f_on["fp_has"].all() and np.allclose(f_on["delta"], 1.0)
    f_off, _, _ = OF._signal_indices(bars, rule, market="NAS100", use_footprint=False)
    assert not f_off["fp_has"].any()
    # replay() must stay on the broker-bar proxy, not partial live footprint bars
    monkeypatch.setattr(OF, "signal_masks", lambda r, f, tf: (
        np.zeros(f["n"], dtype=bool), np.zeros(f["n"], dtype=bool)))
    called = {}
    orig = OF._signal_indices

    def spy(b, r, **kw):
        called.update(kw)
        return orig(b, r, **kw)

    monkeypatch.setattr(OF, "_signal_indices", spy)
    OF.replay(rule, "NAS100", bars)
    assert called.get("use_footprint") is False


def test_live_feed_ingests_aggressor_trades_into_completed_bars():
    feed = FP.FootprintFeed(markets=["NAS100"], key="test-key", tfs=(300,))
    feed._ingest_record("NAS100", SimpleNamespace(
        ts_event=BASE_NS + 1_000_000, price=int(100.25 * 1e9), size=10, side="B"))
    feed._ingest_record("NAS100", SimpleNamespace(
        ts_event=BASE_NS + 2_000_000, price=int(100.0 * 1e9), size=4, side=b"A"))
    snap = feed.snapshot(now_ms=BASE_MS + 1000, include_forming=True)
    bars = snap["NAS100"]["300"]
    assert len(bars) == 1
    assert bars[0]["t"] == BASE_MS and bars[0]["buy"] == 10 and bars[0]["sell"] == 4
    assert bars[0]["delta"] == 6 and bars[0]["poc"] == 100.25
    done = feed.snapshot(now_ms=BASE_MS + 300_000, include_forming=False)
    assert len(done["NAS100"]["300"]) == 1 and done["NAS100"]["300"][0]["delta"] == 6
    feed._ingest_record("NAS100", SimpleNamespace(
        ts_event=(BASE_MS + 300_000) * 1_000_000, price=int(101.0 * 1e9), size=5, side="A"))
    s2 = feed.snapshot(now_ms=BASE_MS + 300_001, include_forming=True)["NAS100"]["300"]
    assert len(s2) == 2 and s2[1]["t"] == BASE_MS + 300_000 and s2[1]["delta"] == -5
    assert feed._ingest_trade("USDJPY", BASE_MS, 0.0067, 1, "B") is None
    assert "NAS100" in feed.status()["bars"]


def test_databento_fetch_normalizes_side_and_reports_cost(monkeypatch):
    seen = {}

    class FakeMeta:
        def get_cost(self, **kw):
            seen["cost_kw"] = kw
            return 0.42

    class FakeTS:
        def get_range(self, **kw):
            seen["range_kw"] = kw
            return [
                SimpleNamespace(ts_event=BASE_NS, price=100250000000, size=3, side="B"),
                SimpleNamespace(ts_event=BASE_NS, price=100000000000, size=1, side=b"A"),
            ]

    class FakeClient:
        metadata = FakeMeta()
        timeseries = FakeTS()

    monkeypatch.setenv("DATABENTO_API_KEY", "db-test")
    cost, trades = FP.fetch_historical("NAS100", "2026-12-29", "2026-12-30", client=FakeClient())
    assert cost == 0.42 and len(trades) == 2
    assert trades[0]["price"] == 100.25 and trades[0]["side"] == "B"
    rk = seen["range_kw"]
    assert rk["dataset"] == "GLBX.MDP3" and rk["schema"] == "trades"
    assert rk["symbols"] == ["NQ.c.0"] and rk["stype_in"] == "continuous"
    bars = FP.build_bars(trades, 300, tick_size=0.25)
    assert bars[0]["buy"] == 3 and bars[0]["sell"] == 1 and bars[0]["delta"] == 2


def test_tradelocker_market_depth_parses_bids_asks():
    from bot.brokers import TradeLockerBrokerClient

    client = TradeLockerBrokerClient.__new__(TradeLockerBrokerClient)
    client._tl = SimpleNamespace(get_market_depth=lambda iid: {
        "bids": [[27210.18, 30.0], [27209.06, 70.0]],
        "asks": [[27213.43, 70.0]],
    })
    client._resolve_instrument_id = lambda s: 1
    client._call_with_retry = lambda fn, *a, **k: fn(*a, **k)
    depth = client.get_market_depth("NAS100")
    assert depth == {"bids": [[27210.18, 30.0], [27209.06, 70.0]],
                     "asks": [[27213.43, 70.0]]}

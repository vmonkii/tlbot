from __future__ import annotations

import time

from bot import setup_cards
from bot import tradingview as tv


def test_biquote_symbol_mapping_matches_mt5_style_symbols():
    assert tv._biquote_symbol("XAUUSD", "OANDA:XAUUSD") == "XAUUSD"
    assert tv._biquote_symbol("XAU/USD", "OANDA:XAUUSD") == "XAUUSD"
    assert tv._biquote_symbol("GOLD", "OANDA:XAUUSD") == "XAUUSD"
    assert tv._biquote_symbol("US100", "NASDAQ:NDX") == "USTEC"
    assert tv._biquote_symbol("NAS100.PRO", "NASDAQ:NDX") == "USTEC"
    assert tv._biquote_symbol("SPX500", "SP:SPX") == "US500"
    assert tv._biquote_symbol("US30", "DJ:DJI") == "US30"
    assert tv._biquote_symbol("GBPJPY", "FX:GBPJPY") == "GBPJPY"
    assert tv._biquote_symbol("EURUSD", "FX:EURUSD") == "EURUSD"
    assert tv._biquote_symbol("AAPL", "NASDAQ:AAPL") == ""
    assert tv._biquote_symbol("BTC", "BINANCE:BTCUSDT") == ""


def test_biquote_bars_parse_newest_first_response(monkeypatch):
    payload = {"symbol": "XAUUSD", "interval": "15m", "bars": [
        {"openTime": "2026-12-23T16:45:00Z", "open": 3587.5, "high": 3588.2, "low": 3586.9,
         "close": 3587.7, "volume": 0, "tickVolume": 120, "isOpen": True},
        {"openTime": "2026-12-23T16:30:00Z", "open": 3585.0, "high": 3588.0, "low": 3584.5,
         "close": 3587.5, "volume": 0, "tickVolume": 99, "isOpen": False},
        {"openTime": "bad", "open": 1, "high": 1, "low": 1, "close": 1},
    ]}

    class Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured.update({"url": url, "params": params})
        return Resp()

    monkeypatch.setattr(tv.requests, "get", fake_get)
    bars = tv._biquote_bars("XAUUSD", "15", 100)
    assert captured["url"] == "https://biquote.io/api/XAUUSD/ohlc"
    assert captured["params"]["interval"] == "15m"
    assert [b["t"] for b in bars] == sorted(b["t"] for b in bars)
    assert len(bars) == 2
    assert bars[-1]["c"] == 3587.7 and bars[-1]["v"] == 120.0
    # 2026-12-23T16:30:00Z -> 1798043400000 ms
    assert bars[0]["t"] < bars[-1]["t"]


def test_fetch_bars_meta_prefers_mt5_feed_for_gold_and_indices(monkeypatch):
    bars = [{"t": 1_700_000_000_000, "o": 3580.0, "h": 3582.0, "l": 3579.0, "c": 3581.0, "v": 1.0},
            {"t": 1_700_000_900_000, "o": 3581.0, "h": 3583.0, "l": 3580.0, "c": 3582.0, "v": 1.0}]
    monkeypatch.setattr(tv, "_biquote_bars", lambda sym, interval, limit: bars if sym in {"XAUUSD", "USTEC"} else [])
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Yahoo should not be called")))
    got, source = tv._fetch_bars_meta("XAUUSD", "15", 100)
    assert got == bars and source == "MT5 spot feed"
    got, source = tv._fetch_bars_meta("US100", "15", 100)
    assert got == bars and source == "MT5 index CFD feed"
    # Spot gold must never map to Yahoo GC=F futures.
    assert tv._fetch_bars("XAUUSD", "1") == bars


def test_apply_live_price_updates_current_bar_or_appends():
    now = int(time.time())
    bucket = (now // 900) * 900
    bars = [{"t": (bucket - 900) * 1000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 1.0},
            {"t": bucket * 1000, "o": 100.5, "h": 100.8, "l": 100.1, "c": 100.6, "v": 1.0}]
    # Fresh feed (current candle present): never overwrite real OHLC with a signal price.
    out = tv._apply_live_price(bars, 100.9, "15")
    assert out == bars and out[-1]["c"] == 100.6
    # Stale feed (missing current candle): append a live candle ending at the broker price.
    old = [{"t": (bucket - 1800) * 1000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 1.0}]
    out = tv._apply_live_price(old, 101.2, "15")
    assert len(out) == 2
    assert out[-1]["t"] == bucket * 1000 and out[-1]["o"] == 100.5
    assert out[-1]["c"] == 101.2 and out[-1]["h"] == 101.2 and out[-1]["l"] == 100.5
    # Implausible quote must not distort the chart.
    assert tv._apply_live_price(old, 5000.0, "15") == old


def test_flat_feed_renders_close_only_chart():
    base = 1_700_000_000
    bars = [{"t": (base + i * 60) * 1000, "o": 1.275, "h": 1.275, "l": 1.275, "c": 1.275, "v": 0.0}
            for i in range(40)]
    png = tv.render_chart("GBPUSD", "1", bars, signal={
        "entry": 1.275, "stop": 1.274, "target": 1.277, "price": 1.275,
        "setup": "Price + Volume Breakout", "source": "Yahoo Finance",
    })
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_taken_chart_title_uses_trade_label_and_fixed_title():
    import io

    from PIL import Image

    bars = [{"t": 1_700_000_000_000 + i * 900_000, "o": 100.0 + i * 0.1,
             "h": 100.2 + i * 0.1, "l": 99.8 + i * 0.1, "c": 100.1 + i * 0.1}
            for i in range(60)]
    png = tv.render_chart("US100", "15", bars, signal={
        "entry": 100.0, "stop": 98.0, "target": 104.0, "setup": "Chart Setup (MNQ)",
        "price": 100.0, "taken": True, "qty": 0.14,
        "source": "MT5 index CFD feed",
    })
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(io.BytesIO(png)).size[0] > 500


def test_caption_shortens_rate_limit_note():
    cap = setup_cards.build_caption(
        symbol="XAUUSD", side=1, tf=60, setup_mode="ny_orb_1m_trail", entry=3589.97,
        stop=3588.95, target=3593.02, caught=False,
        note="Broker-side rate limit (Cloudflare 1015). Paused ~33s; AllOut will retry automatically. More detail.",
    )
    assert "Why: broker rate limit - AllOut retries automatically" in cap
    assert "Cloudflare 1015" not in cap and "Paused ~33s" not in cap


def test_setup_photo_title_dedupes_tf_and_passes_broker_price(monkeypatch):
    seen = {}

    class Resp:
        status_code = 200

    def fake_chart(symbol, interval=None, signal=None, allow_browser=False):
        seen["chart"] = {"symbol": symbol, "interval": interval, "signal": signal}
        return b"\x89PNG\r\n\x1a\n"

    def fake_post(url, data=None, files=None, timeout=None):
        seen["post"] = {"url": url, "data": data}
        return Resp()

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(tv, "chart_image", fake_chart)
    monkeypatch.setattr(setup_cards.requests, "post", fake_post)
    setup_cards._send_job({
        "chat_id": 123, "symbol": "XAUUSD", "side": 1, "tf": 900,
        "setup_mode": "volume_breakout_15m", "entry": 3589.97, "stop": 3588.95,
        "target": 3593.02, "qty": 0.14, "caught": True,
        "note": "Broker-side rate limit (Cloudflare 1015). Paused ~33s.",
        "account_mode": "demo",
    })
    sig = seen["chart"]["signal"]
    assert seen["chart"]["interval"] == "15"
    assert sig["setup"] == "Price + Volume Breakout" and sig["tf"] == "15m"
    assert sig["price"] == 3589.97 and sig["entry"] == 3589.97
    assert sig["taken"] is True and sig["qty"] == 0.14
    caption = seen["post"]["data"]["caption"]
    assert "Trade taken: Price + Volume Breakout" in caption
    assert "Seen on 15m · taken on 15m" in caption
    assert "Qty 0.14" in caption
    assert "Note: broker rate limit - AllOut retries automatically" in caption
    assert "Cloudflare 1015" not in caption
    # A setup that was not taken sends no photo at all.
    seen.clear()
    setup_cards._send_job({
        "chat_id": 123, "symbol": "XAUUSD", "side": 1, "tf": 900,
        "setup_mode": "volume_breakout_15m", "entry": 3589.97, "stop": 3588.95,
        "caught": False, "note": "not taken",
    })
    assert seen == {}


def test_history_ohlc_filters_bad_rows(monkeypatch):
    now_ms = int(time.time() * 1000)
    raw = [
        {"t": now_ms - 3 * 3600 * 1000, "o": 1.1, "h": 1.2, "l": 1.0, "c": 1.15},
        {"t": now_ms - 2 * 3600 * 1000, "o": 1.1, "h": 1.2, "l": 1.0, "c": float("nan")},
        {"t": now_ms - 1 * 3600 * 1000, "o": 1.1, "h": 1.0, "l": 1.2, "c": 1.15},  # high < low
    ]
    monkeypatch.setattr(tv, "_fetch_bars", lambda name, interval="15", limit=300: raw)
    rows = tv.history_ohlc("TEST", "15", 10)
    assert len(rows) == 1 and rows[0][4] == 1.15


def test_long_bar_request_tops_up_short_spot_feed_from_yahoo(monkeypatch):
    short = [{"t": 1_700_000_000_000, "o": 1.1, "h": 1.2, "l": 1.0, "c": 1.15, "v": 1.0},
             {"t": 1_700_000_900_000, "o": 1.1, "h": 1.2, "l": 1.0, "c": 1.15, "v": 1.0}]

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"chart": {"result": [{
                "timestamp": [1700000000, 1700000900, 1700001800, 1700002700],
                "indicators": {"quote": [{
                    "open": [1.1, 1.1, 1.1, 1.1], "high": [1.2, 1.2, 1.2, 1.2],
                    "low": [1.0, 1.0, 1.0, 1.0], "close": [1.15, 1.15, 1.15, 1.15],
                    "volume": [1, 1, 1, 1]}]}}]}}

    monkeypatch.setattr(tv, "_biquote_bars", lambda sym, interval, limit: short)
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: Resp())
    got, source = tv._fetch_bars_meta("EURUSD", "15", 320)
    assert source == "Yahoo Finance" and len(got) == 4
    # Short chart requests still keep the spot feed without asking Yahoo.
    monkeypatch.setattr(tv.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Yahoo should not be called")))
    got, source = tv._fetch_bars_meta("EURUSD", "15", 180)
    assert source == "MT5 spot feed" and got == short

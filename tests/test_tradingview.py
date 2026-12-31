from __future__ import annotations

import io
import json

from cryptography.fernet import Fernet
from PIL import Image

from bot import charts, tradingview


def test_tv_symbol_mapping():
    assert tradingview.tv_symbol("EURUSD") == "FX:EURUSD"
    assert tradingview.tv_symbol("EUR/USD") == "FX:EURUSD"
    assert tradingview.tv_symbol("MGC") == "OANDA:XAUUSD"
    assert tradingview.tv_symbol("XAU/USD") == "OANDA:XAUUSD"
    assert tradingview.tv_symbol("MES") == "SP:SPX"
    assert tradingview.tv_symbol("MNQ") == "NASDAQ:NDX"
    assert tradingview.tv_symbol("BTC") == "BINANCE:BTCUSDT"
    assert tradingview.tv_symbol("NAS100.PRO") == "NASDAQ:NDX"
    assert tradingview.tv_symbol("CME_MINI:ES1!") == "CME_MINI:ES1!"


def _pa_daily(bull: bool = True):
    t0 = 1_700_000_000_000 - 25 * 86_400_000
    hs = [100, 101, 102, 103, 104, 106, 101, 102, 101, 102, 101, 102, 101, 102, 101, 102,
          101, 102, 104, 108, 112, 114, 116, 118, 120, 122]
    ls = [98, 98, 98, 98, 98, 98, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97, 97,
          97, 97, 97, 97, 97, 97]
    cs = [100, 101, 102, 103, 104, 105, 100, 101, 100, 101, 100, 101, 100, 101, 100, 101,
          100, 101, 104, 108, 111, 113, 115, 117, 119, 121]
    if not bull:
        hs = [200 - x for x in hs]
        ls = [200 - x for x in ls]
        cs = [200 - x for x in cs]
        hs, ls = ls, hs
    return [{"t": t0 + i * 86_400_000, "o": cs[i] - 0.5, "h": hs[i], "l": ls[i], "c": cs[i],
             "v": 1.0} for i in range(len(cs))]


def _pa_bars():
    t0 = 1_700_000_000_000
    bars = []
    prev = 100.0
    for i in range(60):
        o = prev
        c = prev + (0.2 if i % 2 == 0 else -0.15)
        bars.append({"t": t0 + i * 900_000, "o": o, "h": max(o, c) + 0.5,
                     "l": min(o, c) - 0.5, "c": c, "v": 1.0})
        prev = c
    # Bearish candle is the order block; next candle displaces up and closes
    # near its high. Then price pulls back into the zone and rejects.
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


def test_signal_from_price_action_zone_uses_completed_candles(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"close": 101.45, "close|15": 101.45, "change": 0.5}

    monkeypatch.setattr(tradingview.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(tradingview, "history_bars",
                        lambda name, interval="15", limit=300, **k: _pa_daily()
                        if interval == "D" else _pa_bars())
    s = tradingview.signal("BTCUSD", 15)
    assert s is not None and s["side"] == 1
    assert s["zone_lo"] < s["entry"] < s["target"]
    assert s["stop"] < s["entry"] and s["stop"] < s["zone_lo"]
    assert s["kind"] == "order block zone" and s["validated"] is True
    assert s["structure"] == "bullish"
    assert 0 <= s["score"] <= 99
    assert s["rsi"] is None and s["rating"] == 0.0
    # No setup when daily structure is bearish.
    monkeypatch.setattr(tradingview, "history_bars",
                        lambda name, interval="15", limit=300, **k: _pa_daily(False)
                        if interval == "D" else _pa_bars())
    assert tradingview.signal("BTCUSD", 15) is None


def test_auth_is_encrypted_and_chart_url_saved(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    tradingview.save_chart_url("https://www.tradingview.com/chart/abc/")
    raw = (tmp_path / "tradingview_auth.json").read_text(encoding="utf-8")
    assert "tradingview.com/chart/abc" not in raw
    st = tradingview.auth_status()
    assert st["chart_url"].endswith("/chart/abc/")
    assert st["logged_in"] is False
    tradingview.logout()
    assert not (tmp_path / "tradingview_auth.json").exists()


def _bars(n: int = 120) -> list[dict[str, float]]:
    out = []
    for i in range(n):
        base = 100.0 + 0.08 * i + 0.4 * ((i % 7) - 3)
        out.append({"t": 1766000000000 + i * 60000, "o": base, "h": base + 0.6,
                    "l": base - 0.6, "c": base + 0.1, "v": 100 + i})
    return out


def test_chart_url_link_button_and_blank_detection():
    url = tradingview.chart_url("MES", "15")
    assert url.startswith("https://www.tradingview.com/chart/")
    assert "symbol=SP%3ASPX" in url and "interval=15" in url and "theme=light" in url
    buttons = charts._chart_buttons("MES", None)
    flat = [b for row in buttons["inline_keyboard"] for b in row]
    assert any(b.get("url") == url and "TradingView" in b["text"] for b in flat)
    caption = charts._tv_caption("MES", None, [], fallback=True)
    assert "blank" in caption.lower() and "Live chart: " + url in caption
    buf = io.BytesIO()
    Image.new("RGB", (400, 240), (0, 0, 0)).save(buf, "PNG")
    black = buf.getvalue()
    buf = io.BytesIO()
    Image.new("RGB", (400, 240), (255, 255, 255)).save(buf, "PNG")
    white = buf.getvalue()
    assert tradingview.image_is_blank(black) is True
    assert tradingview.image_is_blank(white) is True
    chart = tradingview.render_chart("MES", "15", _bars(),
                                     signal={"entry": 108.0, "stop": 107.0, "target": 110.0})
    assert tradingview.image_is_blank(chart) is False


def test_chart_image_uses_real_bar_fallback_when_tv_is_blank(monkeypatch):
    import sys
    import types

    monkeypatch.setattr(tradingview, "load_auth", lambda: {})
    monkeypatch.setattr(tradingview, "_capture_tv", lambda *a, **k: None)
    monkeypatch.setattr(tradingview, "_fetch_bars", lambda name, interval="15": _bars())
    fake = types.ModuleType("playwright.sync_api")

    class _PW:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake.sync_playwright = lambda: _PW()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)
    meta: dict = {}
    png = tradingview.chart_image("MES", interval="15",
                                  signal={"entry": 108.0, "stop": 107.0, "target": 110.0},
                                  meta=meta)
    assert meta.get("fallback") is True and meta.get("source") == "tlbot"
    assert "tradingview.com" in meta.get("url", "")
    assert tradingview.image_is_blank(png) is False


def test_history_closes_drops_incomplete_bar(monkeypatch):
    import time

    now_ms = int(time.time() * 1000)
    bars = [{"t": now_ms - 2_700_000, "c": 1.0}, {"t": now_ms - 1_800_000, "c": 2.0},
            {"t": now_ms - 900_000, "c": 3.0}, {"t": now_ms - 10_000, "c": 4.0}]
    monkeypatch.setattr(tradingview, "_fetch_bars",
                        lambda name, interval="15", limit=180: bars[-limit:])
    assert tradingview.history_closes("EURUSD", "15", 10) == [1.0, 2.0, 3.0]


def _et_ts(*args):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime(*args, tzinfo=ZoneInfo("America/New_York")).timestamp()


def test_market_hours_only_open_markets_alert():
    from bot.instruments import market_open_now

    sat = _et_ts(2026, 12, 19, 15, 34)
    for closed in ("MES", "SPX500", "SPX500.PRO", "EUR/USD", "EURUSD", "XAUUSD", "USOIL"):
        assert market_open_now(closed, sat) is False, closed
    assert market_open_now("BTC", sat) is True
    assert market_open_now("ETHUSDT", sat) is True

    sun_1730 = _et_ts(2026, 12, 20, 17, 30)      # FX open, futures still shut
    assert market_open_now("EURUSD", sun_1730) is True
    assert market_open_now("MES", sun_1730) is False
    sun_1830 = _et_ts(2026, 12, 20, 18, 30)      # futures open
    assert market_open_now("MES", sun_1830) is True
    assert market_open_now("SPX500.PRO", sun_1830) is True

    mon_1030 = _et_ts(2026, 12, 21, 10, 30)
    assert market_open_now("MES", mon_1030) is True
    mon_break = _et_ts(2026, 12, 21, 17, 30)     # daily CME break
    assert market_open_now("MES", mon_break) is False
    assert market_open_now("EURUSD", mon_break) is True
    assert market_open_now("MES", _et_ts(2026, 12, 21, 18, 30)) is True
    fri_late = _et_ts(2026, 12, 25, 17, 30)
    assert market_open_now("MES", fri_late) is False
    assert market_open_now("EURUSD", fri_late) is False


def test_fresh_alerts_skip_closed_markets(monkeypatch):
    import time as _time

    now = int(_time.time())
    monkeypatch.setattr(charts, "active_watchlist", lambda: ["MES", "SPX500.PRO", "EUR/USD", "BTC"])
    checked = []
    monkeypatch.setattr(charts, "market_is_open", lambda name: checked.append(name) or name == "BTC")
    monkeypatch.setattr(charts, "engine_running", lambda: False)
    monkeypatch.setattr(charts, "_safe_signal", lambda name: {
        "name": name, "tv_symbol": "BINANCE:BTCUSDT", "side": 1, "entry": 100.0,
        "stop": 98.0, "target": 104.0, "score": 80, "kind": "trend pullback",
        "tf": 900, "tf_min": 15, "at": now, "bucket": now // 900,
    })
    monkeypatch.setattr(charts, "chart_picture", lambda *a, **k: b"png")
    monkeypatch.setattr(charts, "_collect_positions", lambda uid: [])
    charts._state["sent"].clear()
    charts._state["min"] = 0
    try:
        alerts = charts.fresh_alerts()
    finally:
        charts._state["sent"].clear()
    assert checked == ["MES", "SPX500.PRO", "EUR/USD", "BTC"]
    assert len(alerts) == 1 and "BTC" in alerts[0][0]


def test_position_strip_is_drawn():
    buf = io.BytesIO()
    Image.new("RGB", (400, 240), (15, 20, 30)).save(buf, "PNG")
    out = tradingview._overlay_positions(
        buf.getvalue(), [{"symbol": "XAU/USD", "side": 1, "qty": 0.1, "entry": 3680.0,
                          "stop": 3670.0, "target": 3700.0, "pnl": 12.5}])
    img = Image.open(io.BytesIO(out))
    assert img.size == (400, 240)
    assert out != buf.getvalue()


def test_chart_signal_target_and_zone_levels_are_price_action(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"close": 101.45, "close|15": 101.45, "change": 0.5}

    monkeypatch.setattr(tradingview.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(tradingview, "history_bars",
                        lambda name, interval="15", limit=300, **k: _pa_daily()
                        if interval == "D" else _pa_bars())
    s = tradingview.signal("BTCUSD", 15)
    assert s is not None and s["side"] == 1
    assert abs(s["target"] - (s["entry"] + 3.0 * s["risk"])) < 1e-6
    assert isinstance(s["support"], dict) and isinstance(s["resistance"], dict)
    assert s["entry"] > s["stop"]
    cap = charts._tv_caption("BTCUSD", s, [])
    assert "POI zone" in cap and "validated zone" in cap
    assert "support" in cap.lower() and "Clean score" not in cap


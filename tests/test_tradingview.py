from __future__ import annotations

import io
import json

from cryptography.fernet import Fernet
from PIL import Image

from bot import tradingview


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


def test_signal_from_tradingview_scanner(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"close": 1.071, "close|15": 1.071, "EMA20|15": 1.0699,
                    "EMA50|15": 1.0691, "RSI|15": 65.0, "ATR|15": 0.0006,
                    "Recommend.All|15": 0.45, "change": 0.25}

    monkeypatch.setattr(tradingview.requests, "get", lambda *a, **k: Resp())
    s = tradingview.signal("EURUSD", 15)
    assert s is not None and s["side"] == 1
    assert s["stop"] < s["entry"] < s["target"]
    assert 0 <= s["score"] <= 99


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


def test_position_strip_is_drawn():
    buf = io.BytesIO()
    Image.new("RGB", (400, 240), (15, 20, 30)).save(buf, "PNG")
    out = tradingview._overlay_positions(
        buf.getvalue(), [{"symbol": "XAU/USD", "side": 1, "qty": 0.1, "entry": 3680.0,
                          "stop": 3670.0, "target": 3700.0, "pnl": 12.5}])
    img = Image.open(io.BytesIO(out))
    assert img.size == (400, 240)
    assert out != buf.getvalue()

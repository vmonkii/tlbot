"""TradingView charts, snapshots and optional account login.

Data comes from TradingView's public scanner endpoint (no login needed).
Charts are real TradingView chart screenshots taken with Playwright (Chromium).
The optional /tvlogin command stores a TradingView session (encrypted) so the
screenshots open the user's own chart. Positions are drawn as a strip on the
screenshot by the caller.

TradingView has no public API for account positions. The bot shows its own open
positions on the chart. If the user's TradingView account is linked to a broker,
the screenshot may also show TradingView's own position lines.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import requests

from bot import memory
from bot.instruments import find_instrument
from bot.security import CredentialCipher

log = logging.getLogger(__name__)

SCANNER_URL = "https://scanner.tradingview.com/symbol"
CHART_URL = "https://www.tradingview.com/chart/"
WIDGET_URL = "https://s.tradingview.com/widgetembed/"
SIGNIN_URL = "https://www.tradingview.com/accounts/signin/"
BINANCE_KLINES = "https://data-api.binance.vision/api/v3/klines"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
BIQUOTE_BASE = "https://biquote.io/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class TradingViewError(RuntimeError):
    """A TradingView request, login or screenshot failed."""


class BrowserBlocked(TradingViewError):
    """A chart browser was not started because free memory is too low."""


_BROWSER_LOCK = threading.Lock()
_browser_block_logged = False


def _warn_browser_blocked(reason: str) -> None:
    global _browser_block_logged
    if not _browser_block_logged:
        _browser_block_logged = True
        log.warning("Browser chart skipped: %s. Using the light chart from real bars.", reason)


@contextmanager
def _browser_session(factory):
    """Run one Playwright browser at a time, and only when memory is enough."""
    reason = memory.browser_block_reason()
    if reason:
        raise BrowserBlocked(reason)
    if not _BROWSER_LOCK.acquire(timeout=30):
        raise TradingViewError("Another chart browser is busy. Try again in a moment.")
    try:
        with factory() as p:
            yield p
    finally:
        _BROWSER_LOCK.release()


# Common bot/broker spellings -> TradingView symbol (exchange:symbol).
_TV_MAP = {
    # metals
    "XAUUSD": "OANDA:XAUUSD", "XAU/USD": "OANDA:XAUUSD", "GOLD": "OANDA:XAUUSD",
    "GC": "OANDA:XAUUSD", "GC=F": "OANDA:XAUUSD", "MGC": "OANDA:XAUUSD",
    "XAGUSD": "OANDA:XAGUSD", "XAG/USD": "OANDA:XAGUSD", "SILVER": "OANDA:XAGUSD",
    "SI": "OANDA:XAGUSD", "SI=F": "OANDA:XAGUSD", "SIL": "OANDA:XAGUSD",
    # indices
    "ES": "SP:SPX", "ES=F": "SP:SPX", "MES": "SP:SPX", "SPX": "SP:SPX",
    "SPX500": "SP:SPX", "US500": "SP:SPX", "SP500": "SP:SPX",
    "NQ": "NASDAQ:NDX", "NQ=F": "NASDAQ:NDX", "MNQ": "NASDAQ:NDX",
    "NAS100": "NASDAQ:NDX", "US100": "NASDAQ:NDX", "USTEC": "NASDAQ:NDX",
    "NDX": "NASDAQ:NDX", "NDX100": "NASDAQ:NDX",
    "YM": "TVC:DJI", "YM=F": "TVC:DJI", "MYM": "TVC:DJI", "US30": "TVC:DJI",
    "WS30": "TVC:DJI", "DJ30": "TVC:DJI", "DOW30": "TVC:DJI", "DJI": "TVC:DJI",
    "RTY": "TVC:RUT", "RTY=F": "TVC:RUT", "M2K": "TVC:RUT", "US2000": "TVC:RUT",
    # energy
    "CL": "TVC:USOIL", "CL=F": "TVC:USOIL", "MCL": "TVC:USOIL", "USOIL": "TVC:USOIL",
    "WTI": "TVC:USOIL", "CRUDOIL": "TVC:USOIL",
    "UKOIL": "TVC:UKOIL", "BRENT": "TVC:UKOIL", "BZ=F": "TVC:UKOIL",
    # crypto
    "BTC": "BINANCE:BTCUSDT", "BTCUSD": "BINANCE:BTCUSDT", "BTCUSDT": "BINANCE:BTCUSDT",
    "BTC-USD": "BINANCE:BTCUSDT", "ETH": "BINANCE:ETHUSDT", "ETHUSD": "BINANCE:ETHUSDT",
    "ETHUSDT": "BINANCE:ETHUSDT", "ETH-USD": "BINANCE:ETHUSDT",
    "SOL": "BINANCE:SOLUSDT", "SOLUSD": "BINANCE:SOLUSDT", "SOLUSDT": "BINANCE:SOLUSDT",
    "SOL-USD": "BINANCE:SOLUSDT",
    # fx yahoo spellings
    "EURUSD=X": "FX:EURUSD", "GBPUSD=X": "FX:GBPUSD", "USDJPY=X": "FX:USDJPY",
    "AUDUSD=X": "FX:AUDUSD", "USDCAD=X": "FX:USDCAD", "USDCHF=X": "FX:USDCHF",
    "NZDUSD=X": "FX:NZDUSD",
}

_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF"}
_CRYPTO_BASES = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "LTC",
                 "MATIC", "DOT", "ATOM", "NEAR", "INJ", "SUI", "APT", "ARB", "OP", "PEPE",
                 "SHIB", "TON", "TRX", "BCH", "ETC", "FIL", "HBAR", "ICP", "UNI", "AAVE"}
_MONTH_SUFFIX = re.compile(r"^([A-Z0-9]+?)[FGHJKMNQUVXZ]\d{1,2}$")


def tv_symbol(name: str) -> str:
    """Map any bot/broker ticker to the symbol TradingView uses."""
    raw = str(name or "").strip().upper()
    if not raw:
        return ""
    if ":" in raw:
        return raw
    base = raw.split()[0]
    for suffix in (".PRO", ".ECN", ".CASH", ".RAW"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    if base in _TV_MAP:
        return _TV_MAP[base]
    if "/" in base:
        flat = base.replace("/", "")
        if flat in _TV_MAP:
            return _TV_MAP[flat]
        if len(flat) == 6 and flat[:3] in _CURRENCIES and flat[3:] in _CURRENCIES:
            return "FX:" + flat
    m = _MONTH_SUFFIX.match(base)
    if m and m.group(1) in _TV_MAP:
        return _TV_MAP[m.group(1)]
    if len(base) == 6 and base[:3] in _CURRENCIES and base[3:] in _CURRENCIES:
        return "FX:" + base
    if base.endswith("USDT") and base[:-4] in _CRYPTO_BASES:
        return "BINANCE:" + base
    if base.endswith("USD") and base[:-3] in _CRYPTO_BASES:
        return "BINANCE:" + base[:-3] + "USDT"
    inst = find_instrument(base)
    if inst is not None and inst.category == "fx" and len(inst.default_symbol) == 6:
        return "FX:" + inst.default_symbol.upper()
    return base


def _as_float(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def snapshot(name: str, tf_min: int | None = 15) -> dict[str, Any]:
    """Current TradingView quote + indicators for one symbol (scanner endpoint)."""
    symbol = tv_symbol(name)
    if not symbol:
        raise TradingViewError("No symbol given.")
    tf = int(tf_min) if tf_min else None
    base_fields = ["close", "open", "high", "low", "EMA20", "EMA50", "RSI", "ATR",
                   "Recommend.All", "change"]
    fields = list(base_fields)
    suffix = f"|{tf}" if tf else ""
    if suffix:
        fields += [f"{f}{suffix}" for f in ("close", "open", "high", "low", "EMA20",
                                            "EMA50", "RSI", "ATR", "Recommend.All")]
    try:
        r = requests.get(SCANNER_URL, params={"symbol": symbol, "fields": ",".join(fields)},
                         headers={"User-Agent": UA}, timeout=12)
    except requests.RequestException as exc:
        raise TradingViewError(f"TradingView request failed: {type(exc).__name__}") from exc
    if r.status_code != 200:
        raise TradingViewError(f"TradingView has no data for {symbol} (HTTP {r.status_code}).")
    try:
        data = r.json()
    except ValueError as exc:
        raise TradingViewError("TradingView returned an invalid response.") from exc
    if not isinstance(data, dict) or data.get("code") == "symbol_not_exists" or not data.get("close"):
        raise TradingViewError(f"TradingView has no data for {symbol}.")

    def pick(field: str, use_tf: bool = True) -> float | None:
        if use_tf and suffix:
            v = _as_float(data.get(field + suffix))
            if v is not None:
                return v
        return _as_float(data.get(field))

    price = pick("close")
    if price is None or price <= 0:
        raise TradingViewError(f"TradingView has no price for {symbol}.")
    used_tf = bool(suffix and _as_float(data.get("close" + suffix)) is not None)
    return {
        "name": str(name).upper(), "tv_symbol": symbol, "price": price,
        "open": pick("open", used_tf), "high": pick("high", used_tf), "low": pick("low", used_tf),
        "ema20": pick("EMA20", used_tf), "ema50": pick("EMA50", used_tf),
        "rsi": pick("RSI", used_tf), "atr": pick("ATR", used_tf),
        "rating": pick("Recommend.All", used_tf), "change": pick("change", False),
        "tf_min": tf if used_tf else None, "at": int(time.time()),
        "source": "TradingView",
    }


def market_summary(name: str) -> str:
    """One-line daily summary for the AI advisor (replaces Yahoo bars)."""
    s = snapshot(name, None)
    parts = [f"{s['name']} ({s['tv_symbol']}, TradingView, may be delayed; broker prices differ): "
             f"last {s['price']:.5g}"]
    for label, key in (("open", "open"), ("day high", "high"), ("day low", "low"),
                       ("EMA20", "ema20"), ("EMA50", "ema50"), ("RSI", "rsi"), ("ATR", "atr")):
        v = s.get(key)
        if v is not None:
            parts.append(f"{label} {v:.5g}")
    if s.get("change") is not None:
        parts.append(f"change {s['change']:+.2f}%")
    return ", ".join(parts)


def signal(name: str, tf_min: int = 15) -> dict[str, Any] | None:
    """A simple trend-following chart setup from TradingView indicators."""
    snap = snapshot(name, tf_min)
    price = snap.get("price") or 0.0
    ema20, ema50 = snap.get("ema20"), snap.get("ema50")
    rsi, atr, rating = snap.get("rsi"), snap.get("atr"), snap.get("rating")
    if not price or not ema20 or not ema50 or rsi is None:
        return None
    if atr is None or atr <= 0:
        atr = price * 0.001
    rating = rating if rating is not None else 0.0
    side = 0
    if ema20 > ema50 and 45 <= rsi <= 75 and rating >= 0.1 and price >= ema50:
        side = 1
    elif ema20 < ema50 and 25 <= rsi <= 55 and rating <= -0.1 and price <= ema50:
        side = -1
    if side == 0:
        return None
    dist = max(atr * 1.25, price * 0.0002)
    score = 55
    score += 15 if abs(ema20 - ema50) / price > 0.0005 else 5
    score += min(15, int(abs(rating) * 30))
    ideal = (45 <= rsi <= 62) if side > 0 else (38 <= rsi <= 55)
    score += 12 if ideal else 4
    score = max(0, min(99, int(round(score))))
    now = int(time.time())
    target = price + side * 2.0 * dist
    # Structural target: the nearest swing level from recent real bars (recent
    # high for longs, recent low for shorts). R:R then follows the chart: under
    # 1R when the level is close, far when price breaks into open space.
    try:
        bars = history_ohlc(name, str(max(1, int(tf_min))), 80)
        if len(bars) >= 10:
            prior = bars[:-1]
            if side > 0:
                level = max(b[2] for b in prior[-60:])
                if level >= price + dist * 0.2:
                    target = level
            else:
                level = min(b[3] for b in prior[-60:])
                if level <= price - dist * 0.2:
                    target = level
    except Exception:  # noqa: BLE001 - keep the alert alive without the level
        pass
    return {
        "name": str(name).upper(), "tv_symbol": snap["tv_symbol"],
        "side": side, "entry": price,
        "stop": price - side * dist, "target": target,
        "score": score, "kind": "trend pullback" if abs(price - ema20) <= 0.6 * atr else "trend breakout",
        "tf": int(tf_min) * 60, "tf_min": int(tf_min), "at": now,
        "bucket": now // max(60, int(tf_min) * 60),
        "rating": rating, "rsi": rsi, "atr": atr,
    }


# ---------------------------------------------------------------- auth storage
def _data_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    base = Path(raw).parent if (raw and Path(raw).suffix) else (Path(raw) if raw else Path("data"))
    base.mkdir(parents=True, exist_ok=True)
    return base


def _auth_path() -> Path:
    return _data_dir() / "tradingview_auth.json"


def _cloud_touch() -> None:
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break saving credentials
        pass


def _cipher() -> CredentialCipher | None:
    key = os.getenv("CREDENTIAL_ENCRYPTION_KEY", "").strip()
    if not key:
        return None
    try:
        return CredentialCipher(key)
    except Exception:
        return None


def load_auth() -> dict[str, Any]:
    path = _auth_path()
    if not path.is_file():
        return {}
    cipher = _cipher()
    if cipher is None:
        return {}
    try:
        data = cipher.decrypt_json(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        log.warning("TradingView session could not be read")
        return {}


def save_auth(auth: dict[str, Any]) -> None:
    cipher = _cipher()
    if cipher is None:
        raise TradingViewError("CREDENTIAL_ENCRYPTION_KEY is not set; cannot save the TradingView login.")
    path = _auth_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(cipher.encrypt_json(auth), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    _cloud_touch()


def logout() -> None:
    path = _auth_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    _cloud_touch()


def _session_cookies(auth: dict[str, Any]) -> dict[str, str]:
    state = auth.get("storage_state") or {}
    out = {}
    for c in state.get("cookies") or []:
        if isinstance(c, dict) and c.get("name") and "tradingview.com" in str(c.get("domain", "")):
            out[str(c["name"])] = str(c.get("value", ""))
    return out


def auth_status() -> dict[str, Any]:
    auth = load_auth()
    cookies = _session_cookies(auth)
    return {
        "logged_in": bool(cookies.get("sessionid")),
        "email": auth.get("email", ""),
        "has_password": bool(auth.get("password")),
        "chart_url": auth.get("chart_url", ""),
    }


def _verify_cookie_header(cookie_text: str) -> bool:
    try:
        r = requests.get(CHART_URL, headers={"User-Agent": UA, "Cookie": cookie_text}, timeout=15)
    except requests.RequestException as exc:
        raise TradingViewError(f"Could not reach TradingView: {type(exc).__name__}") from exc
    if r.status_code != 200:
        return False
    return "is-not-authenticated" not in r.text


def _parse_cookie_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    raw = (text or "").strip().strip('"').strip("'")
    if not raw:
        return out
    if "=" not in raw:
        return {"sessionid": raw}
    for part in re.split(r"[;\s]+", raw):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip().strip('"')
            if k:
                out[k] = v
    return out


def save_cookie(text: str) -> dict[str, Any]:
    """Save a TradingView browser session cookie (sessionid / sessionid_sign)."""
    cookies = _parse_cookie_text(text)
    if not cookies.get("sessionid"):
        raise TradingViewError("That cookie text has no sessionid value.")
    allowed = {k: v for k, v in cookies.items() if k in ("sessionid", "sessionid_sign")}
    if not _verify_cookie_header("; ".join(f"{k}={v}" for k, v in allowed.items())):
        raise TradingViewError("TradingView did not accept that session. Copy the sessionid cookie again after logging in.")
    auth = load_auth()
    auth["storage_state"] = {
        "cookies": [
            {"name": k, "value": v, "domain": ".tradingview.com", "path": "/",
             "expires": int(time.time()) + 30 * 86400, "httpOnly": True, "secure": True, "sameSite": "Lax"}
            for k, v in allowed.items()
        ],
        "origins": [],
    }
    save_auth(auth)
    return auth_status()


def save_chart_url(url: str) -> str:
    """Remember a TradingView chart/layout URL to use when /chart has no symbol."""
    auth = load_auth()
    clean = str(url or "").strip()
    if clean.lower() in ("clear", "off", "none", "reset"):
        auth.pop("chart_url", None)
        save_auth(auth)
        return ""
    if not re.match(r"^https://(www\.)?tradingview\.com/", clean):
        raise TradingViewError("Chart URL must start with https://www.tradingview.com/")
    auth["chart_url"] = clean
    save_auth(auth)
    return clean


def _launch_browser(playwright: Any, headless: bool = True):
    return playwright.chromium.launch(
        headless=headless,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-extensions",
              "--disable-background-networking", "--renderer-process-limit=2",
              "--use-gl=angle", "--use-angle=swiftshader", "--enable-webgl",
              "--ignore-gpu-blocklist", "--disable-blink-features=AutomationControlled"],
    )


def _storage_state(auth: dict[str, Any]) -> dict[str, Any] | None:
    state = auth.get("storage_state")
    if isinstance(state, dict) and (state.get("cookies") or state.get("origins")):
        return state
    return None


def login(email: str, password: str) -> dict[str, Any]:
    """Sign in to TradingView in headless Chromium and save the session (encrypted)."""
    reason = memory.browser_block_reason()
    if reason:
        _warn_browser_blocked(reason)
        raise TradingViewError(
            f"Browser login is off on this server: {reason}. Use /tvcookie <sessionid> instead."
        )
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise TradingViewError("Playwright is not installed on the bot server.") from exc
    with _browser_session(sync_playwright) as p:
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1366, "height": 820},
                                      user_agent=UA, locale="en-US")
        page = context.new_page()
        page.set_default_timeout(20000)
        try:
            page.goto(SIGNIN_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3000)
            for label in ("Accept all", "Accept cookies", "Accept"):
                btn = page.get_by_role("button", name=re.compile(label, re.I))
                if btn.count():
                    try:
                        btn.first.click(timeout=2000)
                        page.wait_for_timeout(600)
                        break
                    except Exception:
                        pass
            user = page.locator(
                'input[name="id_username"], input[id="id_username"], '
                'input[name="username"], input[type="email"]').first
            user.wait_for(state="visible", timeout=25000)
            user.fill(email)
            pw = page.locator('input[name="id_password"], input[id="id_password"], input[type="password"]').first
            if not pw.count() or not pw.is_visible():
                cont = page.get_by_role("button", name=re.compile(r"^(Continue|Next|Sign in)$", re.I))
                if cont.count():
                    cont.first.click()
                    page.wait_for_timeout(2000)
                pw.wait_for(state="visible", timeout=15000)
            pw.fill(password)
            submit = page.locator('button[type="submit"]').first
            if submit.count():
                submit.click()
            else:
                btn = page.get_by_role("button", name=re.compile(r"^(Sign in|Log in|Continue)$", re.I))
                if btn.count():
                    btn.first.click()
            deadline = time.time() + 35
            ok = False
            while time.time() < deadline:
                page.wait_for_timeout(1000)
                cookies = {c.get("name"): c.get("value") for c in context.cookies()}
                if cookies.get("sessionid"):
                    ok = True
                    break
            if not ok:
                body = ""
                try:
                    body = page.inner_text("body")[:500].lower()
                except Exception:
                    pass
                if any(word in body for word in ("verification code", "two-factor", "captcha", "confirm you are human")):
                    raise TradingViewError(
                        "TradingView needs a verification code or CAPTCHA. Log in in your browser, "
                        "then send /tvcookie <sessionid>.")
                raise TradingViewError(
                    "TradingView login did not finish. Check the email/password, or log in in your browser "
                    "and send /tvcookie <sessionid>.")
            state = context.storage_state()
            auth = load_auth()
            auth.update({"email": email, "password": password, "storage_state": state})
            save_auth(auth)
            return auth_status()
        finally:
            try:
                context.close()
            finally:
                browser.close()


def _overlay_positions(png: bytes, positions: list[dict[str, Any]]) -> bytes:
    """Draw a compact positions strip at the bottom of the screenshot."""
    if not positions:
        return png
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return png
    img = Image.open(io.BytesIO(png)).convert("RGB")
    lines = []
    for p in positions[:4]:
        side = "LONG" if int(p.get("side", 0)) > 0 else "SHORT"
        parts = [f"{p.get('symbol', '?')} {side} {float(p.get('qty', 0) or 0):g}"]
        if p.get("entry") is not None:
            parts.append(f"@ {float(p['entry']):.6g}")
        if p.get("stop") is not None:
            parts.append(f"SL {float(p['stop']):.6g}")
        if p.get("target") is not None:
            parts.append(f"TP {float(p['target']):.6g}")
        if p.get("pnl") is not None:
            parts.append(f"PnL {float(p['pnl']):+.2f}")
        lines.append("  ".join(parts))
    if len(positions) > 4:
        lines.append(f"+{len(positions) - 4} more open position(s)")
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None
    line_h = 18
    h = 10 + line_h * len(lines)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rectangle([0, img.height - h, img.width, img.height], fill=(10, 14, 24, 225))
    for i, text in enumerate(lines):
        draw.text((10, img.height - h + 4 + i * line_h), text[:170], fill=(240, 240, 245), font=font)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def chart_url(name: str, interval: str = "15") -> str:
    """Public TradingView chart link for a symbol and timeframe."""
    tv = tv_symbol(name) or str(name or "").strip().upper()
    return (f"{CHART_URL}?symbol={urllib.parse.quote(tv, safe='')}"
            f"&interval={urllib.parse.quote(str(interval), safe='')}&theme=light")


def _widget_url(tv: str, interval: str) -> str:
    query = urllib.parse.urlencode({
        "frameElementId": "tlbot_tv", "symbol": tv, "interval": str(interval),
        "hidesidetoolbar": "0", "symboledit": "1", "saveimage": "0",
        "toolbarbg": "f1f3f6", "studies": "[]", "theme": "light", "style": "1",
        "timezone": "Etc/UTC", "locale": "en", "withdateranges": "1",
        "hide_side_toolbar": "0", "allow_symbol_change": "1",
    })
    return f"{WIDGET_URL}?{query}"


def image_is_blank(png: bytes) -> bool:
    """True when a chart screenshot is a black/empty canvas with no candles."""
    try:
        from PIL import Image, ImageStat
        img = Image.open(io.BytesIO(png)).convert("L")
        w, h = img.size
        crop = img.crop((int(w * 0.08), int(h * 0.12), int(w * 0.70), int(h * 0.90)))
        small = crop.resize((200, 120))
        std = ImageStat.Stat(small).stddev[0]
        mean = ImageStat.Stat(small).mean[0]
        pixels = list(small.tobytes())
        bright = sum(1 for p in pixels if p > 45) / max(1, len(pixels))
        return std < 6.0 or (mean < 10.0 and bright < 0.02)
    except Exception:  # noqa: BLE001
        return False


def _capture_tv(playwright: Any, auth: dict[str, Any], urls: list[str]) -> bytes | None:
    """Try each TradingView URL until one paints a real (non-blank) chart."""
    browser = _launch_browser(playwright)
    try:
        state = _storage_state(auth)
        for url in urls:
            kwargs: dict[str, Any] = {"viewport": {"width": 1366, "height": 820},
                                      "user_agent": UA, "locale": "en-US",
                                      "color_scheme": "light"}
            if state:
                kwargs["storage_state"] = state
            context = browser.new_context(**kwargs)
            try:
                page = context.new_page()
                page.set_default_timeout(20000)
                resp = page.goto(url, wait_until="domcontentloaded", timeout=40000)
                if resp is not None and resp.status >= 400:
                    continue
                for label in ("Accept all", "Accept all cookies", "Accept cookies"):
                    btn = page.get_by_role("button", name=re.compile(label, re.I))
                    if btn.count():
                        try:
                            if btn.first.is_visible():
                                btn.first.click(timeout=1500)
                                page.wait_for_timeout(400)
                                break
                        except Exception:  # noqa: BLE001
                            pass
                try:
                    page.wait_for_selector("canvas", timeout=15000)
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(4000)
                png = b""
                for _ in range(6):
                    try:
                        page.keyboard.press("Escape")
                    except Exception:  # noqa: BLE001
                        pass
                    png = page.screenshot(type="png", full_page=False)
                    if not image_is_blank(png):
                        return png
                    page.wait_for_timeout(2000)
            except Exception as exc:  # noqa: BLE001
                log.warning("TradingView chart attempt failed (%s)", type(exc).__name__)
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        try:
            browser.close()
        except Exception:  # noqa: BLE001
            pass
    return None


_YAHOO_TV = {
    "SP:SPX": "^GSPC", "NASDAQ:NDX": "^NDX", "TVC:DJI": "^DJI", "TVC:RUT": "^RUT",
    "TVC:USOIL": "CL=F", "TVC:UKOIL": "BZ=F", "OANDA:XAUUSD": "GC=F",
    "OANDA:XAGUSD": "SI=F",
}
_YAHOO_ROOTS = {
    "ES": "ES=F", "MES": "ES=F", "ES=F": "ES=F", "NQ": "NQ=F", "MNQ": "NQ=F",
    "NQ=F": "NQ=F", "YM": "YM=F", "MYM": "YM=F", "RTY": "RTY=F", "M2K": "RTY=F",
    "GC": "GC=F", "MGC": "GC=F", "GC=F": "GC=F", "CL": "CL=F", "MCL": "CL=F",
    "CL=F": "CL=F", "SI": "SI=F", "SIL": "SI=F", "XAUUSD": "GC=F", "GOLD": "GC=F",
    "XAGUSD": "SI=F", "SILVER": "SI=F", "EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X", "AUDUSD": "AUDUSD=X", "USDCAD": "USDCAD=X",
    "USDCHF": "USDCHF=X", "EURUSD=X": "EURUSD=X", "GBPUSD=X": "GBPUSD=X",
}


def _yahoo_symbol(name: str, tv: str) -> str:
    raw = str(name or "").strip().upper()
    if raw in _YAHOO_ROOTS:
        return _YAHOO_ROOTS[raw]
    if tv in _YAHOO_TV:
        return _YAHOO_TV[tv]
    if tv.startswith("FX:"):
        return tv.split(":", 1)[1] + "=X"
    if tv.startswith("BINANCE:"):
        return tv.split(":", 1)[1].replace("USDT", "-USD")
    return raw


# Broker-style MT5 quotes/candles for spot metals, FX and index CFDs (no key).
# XAUUSD here is spot gold, not GC=F futures (futures trade at a basis and are delayed).
_BIQUOTE_MAP = {
    "XAUUSD": "XAUUSD", "XAU/USD": "XAUUSD", "GOLD": "XAUUSD", "GC": "XAUUSD",
    "GC=F": "XAUUSD", "MGC": "XAUUSD",
    "XAGUSD": "XAGUSD", "XAG/USD": "XAGUSD", "SILVER": "XAGUSD", "SI=F": "XAGUSD",
    "SIL": "XAGUSD",
    "US100": "USTEC", "NAS100": "USTEC", "NDX": "USTEC", "USTEC": "USTEC",
    "NQ": "USTEC", "NQ=F": "USTEC", "MNQ": "USTEC",
    "SPX500": "US500", "SPX": "US500", "US500": "US500", "ES": "US500", "ES=F": "US500",
    "MES": "US500",
    "US30": "US30", "DJ30": "US30", "DOW30": "US30", "WS30": "US30",
    "YM": "US30", "YM=F": "US30", "MYM": "US30",
}


def _biquote_symbol(name: str, tv: str) -> str:
    raw = str(name or "").strip().upper()
    if raw in _BIQUOTE_MAP:
        return _BIQUOTE_MAP[raw]
    if tv in _BIQUOTE_MAP:
        return _BIQUOTE_MAP[tv]
    if "." in raw:
        base = raw.split(".", 1)[0]
        if base in _BIQUOTE_MAP:
            return _BIQUOTE_MAP[base]
    if tv.startswith("FX:"):
        pair = tv.split(":", 1)[1]
        if len(pair) == 6:
            return pair          # EURUSD, GBPJPY, GBPAUD ...
    return ""


def _biquote_bars(symbol: str, interval: str, limit: int) -> list[dict[str, float]]:
    bint = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h",
            "240": "4h", "D": "1d"}.get(str(interval))
    if not bint:
        return []
    r = requests.get(f"{BIQUOTE_BASE}/{symbol}/ohlc",
                     params={"interval": bint, "limit": max(2, min(int(limit), 1000))},
                     headers={"User-Agent": UA, "Accept": "application/json"}, timeout=10)
    r.raise_for_status()
    data = r.json()
    by_time: dict[int, dict[str, float]] = {}
    for row in data.get("bars") or []:
        try:
            raw_t = str(row.get("openTime") or "")
            dt = _dt.datetime.fromisoformat(raw_t.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            t_ms = int(dt.timestamp() * 1000)
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(x > 0 for x in (o, h, l, c)) or h < l:
            continue
        vol = row.get("volume") or row.get("tickVolume") or 0
        by_time[t_ms] = {"t": t_ms, "o": o, "h": h, "l": l, "c": c, "v": float(vol or 0)}
    out = [by_time[k] for k in sorted(by_time)]
    return out[-int(limit):]


def _resample_bars(bars: list[dict[str, float]], seconds: int) -> list[dict[str, float]]:
    """Group OHLC bars into bigger buckets (e.g. 1h -> 4h) for the chart."""
    step = max(1, int(seconds))
    buckets: dict[int, dict[str, float]] = {}
    order: list[int] = []
    for b in bars:
        try:
            key = int(float(b["t"]) / 1000.0 // step)
            o, h, l, c = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
        except (KeyError, TypeError, ValueError):
            continue
        cur = buckets.get(key)
        if cur is None:
            buckets[key] = {"t": key * step * 1000, "o": o, "h": h, "l": l, "c": c,
                            "v": float(b.get("v") or 0.0)}
            order.append(key)
        else:
            cur["h"] = max(cur["h"], h)
            cur["l"] = min(cur["l"], l)
            cur["c"] = c
            cur["v"] += float(b.get("v") or 0.0)
    return [buckets[k] for k in order]


def _fetch_bars_meta(name: str, interval: str = "15", limit: int = 180, *,
                     prefer_broker: bool = False) -> tuple[list[dict[str, float]], str]:
    """Real OHLC bars for charts/seeding plus the data source label.

    Crypto uses Binance; spot metals, FX and index CFDs use the biquote MT5 feed
    (matches broker XAUUSD spot prices, real candles, live open bar). Yahoo is
    the fallback for stocks/ETFs and anything else.
    """
    tv = tv_symbol(name)
    headers = {"User-Agent": UA}
    if tv.startswith("BINANCE:"):
        sym = tv.split(":", 1)[1]
        bint = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "240": "4h",
                "D": "1d"}.get(str(interval), "15m")
        r = requests.get(BINANCE_KLINES, params={"symbol": sym, "interval": bint, "limit": limit},
                         headers=headers, timeout=12)
        r.raise_for_status()
        return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                 "c": float(k[4]), "v": float(k[5])} for k in r.json()], "Binance"
    bq_bars: list[dict[str, float]] = []
    bq_label = ""
    bq = _biquote_symbol(name, tv)
    if bq:
        try:
            bars = _biquote_bars(bq, interval, limit)
            if len(bars) >= 2:
                bq_bars = bars
                bq_label = "MT5 index CFD feed" if bq in ("USTEC", "US500", "US30") else "MT5 spot feed"
                # Charts (and small requests) keep the spot feed. Long requests
                # (strategy seeding, validation) also ask Yahoo when the spot
                # feed is short, so 15m/1h warm-up gets 220+ bars. Trade reviews
                # pass prefer_broker so they never get Yahoo futures/indices.
                if int(limit) < 220 or prefer_broker:
                    return bars, bq_label
        except Exception as exc:  # noqa: BLE001 - fall back to Yahoo
            log.debug("biquote bars failed for %s (%s)", name, type(exc).__name__)
    ysym = _yahoo_symbol(name, tv)
    if not ysym:
        return (bq_bars, bq_label) if bq_bars else ([], "")
    yint = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h",
            "240": "1h", "D": "1d"}.get(str(interval), "15m")
    rng = {"1m": "1d", "5m": "1mo", "15m": "1mo", "30m": "1mo", "1h": "3mo",
           "1d": "3mo"}.get(yint, "1mo")
    if str(interval) == "240":
        rng = "3mo"                    # 3 months of 1h bars -> resampled to 4h below
    try:
        r = requests.get(YAHOO_CHART + urllib.parse.quote(ysym, safe=""), params={"range": rng, "interval": yint},
                         headers=headers, timeout=12)
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        vols = q.get("volume") or [0] * len(ts)
        out = []
        for t, o, h, l, c, v in zip(ts, q["open"], q["high"], q["low"], q["close"], vols):
            if None in (o, h, l, c):
                continue
            out.append({"t": int(t) * 1000, "o": float(o), "h": float(h), "l": float(l),
                        "c": float(c), "v": float(v or 0)})
        if str(interval) == "240" and out:
            out = _resample_bars(out, 4 * 3600)
    except Exception as exc:  # noqa: BLE001 - keep spot bars when Yahoo fails
        if bq_bars:
            log.debug("yahoo bars failed for %s (%s)", name, type(exc).__name__)
            return bq_bars, bq_label
        raise
    yahoo_bars = out[-limit:]
    if bq_bars and len(bq_bars) >= len(yahoo_bars):
        return bq_bars, bq_label
    return yahoo_bars, "Yahoo Finance"


def _fetch_bars(name: str, interval: str = "15", limit: int = 180, *,
                prefer_broker: bool = False) -> list[dict[str, float]]:
    """Real OHLC bars for the fallback chart (see _fetch_bars_meta)."""
    return _fetch_bars_meta(name, interval, limit, prefer_broker=prefer_broker)[0]


def _apply_live_price(bars: list[dict[str, float]], price: Any, interval: str) -> list[dict[str, float]]:
    """If the feed is missing the current candle, append it using the broker signal price.

    Never overwrites a real current candle from the feed: the chart must show real OHLC,
    and the entry/stop/target lines are drawn separately from the broker signal.
    """
    try:
        px = float(price)
    except (TypeError, ValueError):
        return bars
    if not bars or not (px > 0) or px == float("inf"):
        return bars
    tf = {"1": 60, "5": 300, "15": 900, "30": 1800, "60": 3600, "240": 14400,
          "D": 86400}.get(str(interval), 0)
    if tf <= 0:
        return bars
    last = bars[-1]
    if not (0.5 <= px / float(last["c"]) <= 2.0):
        return bars
    bucket_ms = int(time.time() // tf) * tf * 1000
    if int(last["t"]) >= bucket_ms:
        return bars                    # feed already has the current open candle
    out = [dict(b) for b in bars]
    last = out[-1]
    o = float(last["c"])
    out.append({"t": bucket_ms, "o": o, "h": max(o, px), "l": min(o, px), "c": px, "v": 0.0})
    return out[-160:]


def history_bars(name: str, interval: str = "15", limit: int = 300, *,
                 prefer_broker: bool = False) -> list[dict[str, float]]:
    """Completed real OHLCV bars as dicts: epoch-ms 't', o/h/l/c and volume 'v'."""
    tf_sec = {"1": 60, "5": 300, "15": 900, "30": 1800, "60": 3600, "240": 14400,
              "D": 86400}.get(str(interval), 0)
    if prefer_broker:
        bars = _fetch_bars(name, interval, int(limit) + 1, prefer_broker=True)
    else:
        bars = _fetch_bars(name, interval, int(limit) + 1)
    if not bars:
        return []
    if tf_sec > 0:
        cutoff = (time.time() - tf_sec) * 1000.0
        done = [b for b in bars if float(b.get("t", 0)) <= cutoff]
        if done:
            bars = done
    out: list[dict[str, float]] = []
    for b in bars:
        try:
            t = float(b["t"])
            o, h, l, c = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
            v = float(b.get("v") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (t, o, h, l, c)) or h < l:
            continue
        if not (math.isfinite(v) and v >= 0):
            v = 0.0
        out.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v})
    return out[-int(limit):]


def history_ohlc(name: str, interval: str = "15", limit: int = 300, *,
                 prefer_broker: bool = False) -> list[tuple[float, float, float, float, float]]:
    """Completed real OHLC bars as (epoch_seconds, open, high, low, close)."""
    return [(b["t"] / 1000.0, b["o"], b["h"], b["l"], b["c"])
            for b in history_bars(name, interval, limit, prefer_broker=prefer_broker)]


def history_closes(name: str, interval: str = "15", limit: int = 260) -> list[float]:
    """Completed real bar closes for seeding indicators before live ticks arrive."""
    tf_sec = {"1": 60, "5": 300, "15": 900, "30": 1800, "60": 3600, "240": 14400,
              "D": 86400}.get(str(interval), 0)
    bars = _fetch_bars(name, interval, int(limit) + 1)
    if not bars:
        return []
    if tf_sec > 0:
        cutoff = (time.time() - tf_sec) * 1000.0
        done = [b for b in bars if float(b.get("t", 0)) <= cutoff]
        if done:
            bars = done
    return [float(b["c"]) for b in bars if b.get("c") is not None][-int(limit):]


FINE_MS = 60_000


def fine_history(name: str, start_ms: int, end_ms: int, *, max_minutes: int = 16000,
                 budget_s: float = 25.0) -> list[dict[str, float]]:
    """Real 1-minute bars inside a coarse candle window, from the same feed.

    Crypto comes from Binance klines (paged newest first, up to max_minutes,
    and stops paging after budget_s seconds). FX, spot metals and index CFDs
    come from the MT5 (biquote) 1m feed, which keeps only recent minutes.
    Other markets use Yahoo Finance 1m bars (last 7 days only). Returns
    completed bars inside [start_ms, end_ms); [] when the window is out of
    reach. Raises only when no page could be fetched.
    """
    now_ms = int(time.time() * 1000)
    end_ms = min(int(end_ms), (now_ms // FINE_MS) * FINE_MS)
    start_ms = max(int(start_ms), end_ms - int(max_minutes) * FINE_MS)
    if start_ms >= end_ms:
        return []
    tv = tv_symbol(name)
    headers = {"User-Agent": UA}
    out: list[dict[str, float]] = []
    if tv.startswith("BINANCE:"):
        sym = tv.split(":", 1)[1]
        pages: list[tuple[int, int]] = []
        cur_end = end_ms
        for _ in range(int(max_minutes) // 1000 + 2):
            if cur_end <= start_ms:
                break
            s = max(start_ms, cur_end - 1000 * FINE_MS)
            pages.append((s, cur_end))
            cur_end = s
        deadline = time.time() + max(0.5, float(budget_s))
        for s, e in pages:
            if out and time.time() >= deadline:
                break
            try:
                r = requests.get(BINANCE_KLINES, params={
                    "symbol": sym, "interval": "1m", "startTime": s,
                    "endTime": e - 1, "limit": 1000}, headers=headers, timeout=10)
                r.raise_for_status()
                rows = r.json()
            except Exception as exc:  # noqa: BLE001 - keep pages already fetched
                log.debug("fine bars failed for %s (%s)", name, type(exc).__name__)
                if not out:
                    raise
                break
            if not isinstance(rows, list) or not rows:
                continue
            for k in rows:
                try:
                    t_ms = int(k[0])
                    bar = {"t": t_ms, "o": float(k[1]), "h": float(k[2]),
                           "l": float(k[3]), "c": float(k[4])}
                except (IndexError, TypeError, ValueError):
                    continue
                if start_ms <= t_ms < end_ms and t_ms + FINE_MS <= now_ms:
                    out.append(bar)
        out.sort(key=lambda b: b["t"])
        return out
    bq = _biquote_symbol(name, tv)
    if bq:
        try:
            raw = _biquote_bars(bq, "1", 1000)
        except Exception as exc:  # noqa: BLE001 - caller falls back to coarse bars
            log.debug("fine bars failed for %s (%s)", name, type(exc).__name__)
            return []
        return [b for b in raw if start_ms <= int(b["t"]) < end_ms
                and int(b["t"]) + FINE_MS <= now_ms]
    ysym = _yahoo_symbol(name, tv)
    if not ysym:
        return []
    try:
        r = requests.get(YAHOO_CHART + urllib.parse.quote(ysym, safe=""),
                         params={"range": "7d", "interval": "1m"}, headers=headers, timeout=12)
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        for t, o, h, l, c in zip(ts, q["open"], q["high"], q["low"], q["close"]):
            if None in (o, h, l, c):
                continue
            t_ms = int(t) * 1000
            if start_ms <= t_ms < end_ms and t_ms + FINE_MS <= now_ms:
                out.append({"t": t_ms, "o": float(o), "h": float(h), "l": float(l), "c": float(c)})
    except Exception as exc:  # noqa: BLE001 - caller falls back to coarse bars
        log.debug("fine bars failed for %s (%s)", name, type(exc).__name__)
        return []
    return out


def _ema_series(values: list[float], span: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (span + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append((float(v) - out[-1]) * alpha + out[-1])
    return out


def render_chart(name: str, interval: str, bars: list[dict[str, float]], *,
                 signal: dict[str, Any] | None = None,
                 positions: list[dict[str, Any]] | None = None) -> bytes:
    """Draw a light candlestick chart from real OHLC bars (fallback when TV is blank)."""
    if len(bars) < 2:
        raise TradingViewError("Not enough bars for the fallback chart.")
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle

    bars = bars[-160:]
    closes = [b["c"] for b in bars]
    flat_count = sum(1 for b in bars
                     if abs(float(b["c"]) - float(b["o"])) < 1e-12
                     and abs(float(b["h"]) - float(b["l"])) < 1e-12)
    close_only = len(bars) > 5 and flat_count > len(bars) * 0.6   # quote feed has no intraday OHLC
    x = list(range(len(bars)))
    fig = Figure(figsize=(13.66, 8.2), dpi=100, facecolor="#f5f7fb")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0.055, 0.12, 0.915, 0.76])
    ax.set_facecolor("#ffffff")
    if close_only:
        ax.plot(x, closes, color="#0f766e", linewidth=1.4, label="Close (feed has no OHLC)", zorder=3)
    else:
        for i, b in enumerate(bars):
            up = b["c"] >= b["o"]
            color = "#0a9d6e" if up else "#d9455f"
            ax.vlines(i, b["l"], b["h"], color=color, linewidth=0.9, zorder=2)
            body_b = min(b["o"], b["c"])
            body_h = abs(b["c"] - b["o"])
            if body_h <= 0:
                ax.hlines(b["c"], i - 0.32, i + 0.32, color=color, linewidth=1.0, zorder=3)
            else:
                ax.add_patch(Rectangle((i - 0.32, body_b), 0.64, body_h, facecolor=color,
                                       edgecolor=color, linewidth=0.6, zorder=3))
    if len(closes) >= 20:
        e20 = _ema_series(closes, 20)[-len(bars):]
        ax.plot(x, e20, color="#2563eb", linewidth=1.2, label="EMA20", zorder=4)
    if len(closes) >= 50:
        e50 = _ema_series(closes, 50)[-len(bars):]
        ax.plot(x, e50, color="#f59e0b", linewidth=1.2, label="EMA50", zorder=4)
    last = closes[-1]
    level_vals: list[float] = []
    if signal:
        offsets = {"target": 12, "entry": 0, "stop": -13}
        for key, color, label in (("entry", "#2563eb", "Entry"), ("stop", "#dc2626", "Stop"),
                                  ("target", "#0a9d6e", "Target")):
            val = signal.get(key)
            if val not in (None, "", 0, 0.0):
                try:
                    fval = float(val)
                except (TypeError, ValueError):
                    continue
                if not (fval > 0) or fval == float("inf"):
                    continue
                level_vals.append(fval)
                ax.axhline(fval, color=color, linewidth=1.1, linestyle="--", alpha=0.85, zorder=1)
                ax.annotate(f"{label} {fval:.6g}", xy=(len(bars) - 0.7, fval),
                            xytext=(0, offsets[key]), textcoords="offset points",
                            color=color, fontsize=9, ha="right", va="center", fontweight="bold",
                            bbox=dict(boxstyle="round,pad=0.18", fc="#ffffff", ec=color, lw=0.6, alpha=0.9),
                            annotation_clip=False, zorder=6)
    low, high = min(closes), max(closes)
    if level_vals:
        # Keep nearby signal levels inside the y-window; ignore far-away levels.
        near = [v for v in level_vals if 0.85 * last <= v <= 1.15 * last]
        if near:
            low = min(low, min(near)); high = max(high, max(near))
    pad = max((high - low) * 0.06, abs(last) * 0.0004, 1e-9)
    ax.set_ylim(low - pad, high + pad)
    ax.axhline(last, color="#64748b", linewidth=0.8, linestyle=":", alpha=0.8, zorder=1)
    ax.text(0.2, last, f" {last:.6g}", color="#334155", fontsize=9, va="center", ha="left",
            bbox=dict(boxstyle="round,pad=0.18", fc="#ffffff", ec="none", alpha=0.85), zorder=6)
    if len(bars) <= 8:
        step = 1
    else:
        step = max(1, len(bars) // 7)
    ticks = list(range(0, len(bars), step))
    labels = []
    for i in ticks:
        try:
            labels.append(time.strftime("%m-%d %H:%M", time.gmtime(bars[i]["t"] / 1000.0)))
        except Exception:  # noqa: BLE001
            labels.append(str(i))
    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, fontsize=9)
    ax.tick_params(axis="y", labelsize=9)
    ax.grid(True, color="#e2e8f0", linewidth=0.7, zorder=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    tf_label = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h",
                "240": "4h", "D": "1D"}.get(str(interval), f"{interval}")
    when = time.strftime("%a %H:%M UTC", time.gmtime())
    setup_title = str((signal or {}).get("setup") or "").strip()
    source = str((signal or {}).get("source") or "").strip()
    taken = bool((signal or {}).get("taken"))
    qty_txt = ""
    if taken and (signal or {}).get("qty") not in (None, "", 0, 0.0):
        try:
            qf = float(signal["qty"])
            if qf == qf and 0 < qf < float("inf"):
                qty_txt = f"Qty {qf:.6g}"
        except (TypeError, ValueError):
            qty_txt = ""
    data_txt = "close-only line" if close_only else "candles"
    if taken:
        head = f"Trade taken  ·  {str(name).upper()}  ·  {tf_label}  ·  {when}"
        sub_bits = ["AllOut trade photo"]
        if setup_title:
            sub_bits.append(setup_title)
        if qty_txt:
            sub_bits.append(qty_txt)
        sub_bits.append(f"{tf_label} {data_txt}")
        if source:
            sub_bits.append(source)
        sub = " · ".join(sub_bits)
    elif setup_title:
        head = f"{setup_title}  ·  {str(name).upper()}  ·  {tf_label}  ·  {when}"
        sub = f"AllOut setup photo · {tf_label} {data_txt}" + (f" · {source}" if source else "")
    else:
        head = f"{str(name).upper()}  ·  {tf_label}  ·  {when}"
        sub = f"tlbot fallback chart · {tf_label} {data_txt}" + (f" · {source}" if source else "")
    if len(head) > 86:
        head = head[:83].rstrip() + "..."
    fig.text(0.055, 0.945, head, fontsize=14 if (setup_title or taken) else 15,
             fontweight="bold", color="#0f172a")
    fig.text(0.055, 0.912, sub, fontsize=10, color="#64748b")
    if len(closes) >= 50:
        ax.legend(loc="upper left", fontsize=9, frameon=False)
    buf = io.BytesIO()
    try:
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        png = buf.getvalue()
    finally:
        try:
            fig.clear()
        except Exception:  # noqa: BLE001
            pass
        buf.close()
        del fig
    return _overlay_positions(png, positions or [])


def chart_image(name: str, *, positions: list[dict[str, Any]] | None = None,
                interval: str = "15", use_saved_url: bool = False,
                signal: dict[str, Any] | None = None,
                meta: dict[str, Any] | None = None,
                allow_browser: bool = True) -> bytes:
    """TradingView chart screenshot with a verified real chart and a clean fallback.

    Tries the saved chart URL (if requested), the light TradingView widget and the
    light chart page. A mostly black/empty screenshot is rejected. If TradingView
    never paints, draws a light candlestick chart from real OHLC bars instead and
    marks meta["fallback"] = True so the caller can add the live chart link.
    """
    auth = load_auth()
    tv = tv_symbol(name)
    if not tv:
        raise TradingViewError("No symbol given.")
    urls: list[str] = []
    if use_saved_url and auth.get("chart_url"):
        urls.append(str(auth["chart_url"]))
    urls.append(_widget_url(tv, interval))
    urls.append(chart_url(name, interval))
    link = chart_url(name, interval)
    png: bytes | None = None
    reason = memory.browser_block_reason() if allow_browser else ""
    if allow_browser and not reason:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            sync_playwright = None  # type: ignore[assignment]
            log.warning("Playwright is not installed; using the fallback chart")
        if sync_playwright is not None:
            try:
                with _browser_session(sync_playwright) as p:
                    png = _capture_tv(p, auth, urls)
            except BrowserBlocked as exc:
                reason = str(exc)
                png = None
            except Exception as exc:  # noqa: BLE001
                log.warning("TradingView screenshot failed (%s); using fallback", type(exc).__name__)
                png = None
    if reason:
        _warn_browser_blocked(reason)
    if png is not None:
        if meta is not None:
            meta.update({"source": "tradingview", "fallback": False, "url": link})
        return _overlay_positions(png, positions or [])
    bars: list[dict[str, float]] = []
    source = ""
    try:
        bars, source = _fetch_bars_meta(name, interval)
    except Exception as exc:  # noqa: BLE001
        log.warning("Fallback chart bars failed (%s)", type(exc).__name__)
    if bars:
        try:
            sig = dict(signal or {})
            sig.setdefault("source", source)
            if sig.get("price") not in (None, "", 0, 0.0):
                bars = _apply_live_price(bars, sig.get("price"), interval)
            if not sig.get("source"):
                sig["source"] = source
            png = render_chart(name, interval, bars, signal=sig, positions=positions or [])
            if meta is not None:
                meta.update({"source": "tlbot", "fallback": True, "url": link, "bars_from": source})
            return png
        except Exception as exc:  # noqa: BLE001
            log.warning("Fallback chart render failed (%s)", type(exc).__name__)
    raise TradingViewError("TradingView chart was blank and no fallback data was available.")


# ---------------------------------------------------------------- telegram cmds
_USAGE = (
    "📺 <b>TradingView login</b>\n"
    "<code>/tvlogin &lt;email&gt; &lt;password&gt;</code> - sign in and save the session (encrypted).\n"
    "<code>/tvcookie &lt;sessionid&gt;</code> - use a session from your browser (best if 2FA or CAPTCHA appears).\n"
    "<code>/tvchart &lt;url&gt;</code> - use this chart/layout when /chart has no symbol. <code>/tvchart clear</code> resets it.\n"
    "<code>/tvlogout</code> - forget the TradingView session.\n\n"
    "Charts work without login. Login adds your own TradingView chart/layout to the screenshots."
)


def _authorized(update: Any) -> bool:
    try:
        from bot import file_push
        return bool(file_push.is_authorized(update))
    except Exception:
        return True


def register(app: Any) -> None:
    """Register /tvlogin, /tvcookie, /tvchart and /tvlogout."""
    from telegram.ext import CommandHandler

    async def _delete_secret(update: Any) -> None:
        try:
            await update.message.delete()
        except Exception:
            pass

    async def tvlogin(update, context) -> None:
        import asyncio
        if not _authorized(update):
            return
        args = context.args or []
        if len(args) < 2:
            await update.message.reply_text(_USAGE, parse_mode="HTML")
            return
        email, password = args[0], " ".join(args[1:])
        await _delete_secret(update)
        await update.message.reply_text("🔐 Signing in to TradingView... (can take up to a minute)")
        try:
            await asyncio.to_thread(login, email, password)
        except Exception as exc:
            await update.message.reply_text(f"❌ TradingView login failed: {exc}\n\n{_USAGE}", parse_mode="HTML")
            return
        await update.message.reply_text(
            "✅ TradingView session saved (encrypted). /chart will now use your logged-in TradingView chart.\n"
            "If TradingView asks for verification later, log in in your browser and send /tvcookie <sessionid>.")

    async def tvcookie(update, context) -> None:
        import asyncio
        if not _authorized(update):
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await update.message.reply_text(
                "Send <code>/tvcookie &lt;sessionid&gt;</code> (or <code>sessionid=...; sessionid_sign=...</code>).\n"
                "In your browser: TradingView → DevTools → Application → Cookies → www.tradingview.com → copy sessionid.",
                parse_mode="HTML")
            return
        await _delete_secret(update)
        try:
            await asyncio.to_thread(save_cookie, text)
        except Exception as exc:
            await update.message.reply_text(f"❌ TradingView cookie not saved: {exc}")
            return
        await update.message.reply_text("✅ TradingView session cookie saved (encrypted). /chart will use your chart.")

    async def tvchart(update, context) -> None:
        if not _authorized(update):
            return
        arg = " ".join(context.args or []).strip()
        if not arg:
            st = auth_status()
            if st["chart_url"]:
                await update.message.reply_text(f"Saved TradingView chart: {st['chart_url']}\nUse /tvchart clear to reset.")
            else:
                await update.message.reply_text(
                    "No saved chart URL. Open the chart/layout you want in TradingView, copy its URL "
                    "(https://www.tradingview.com/chart/...), and send /tvchart <url>.")
            return
        try:
            url = save_chart_url(arg)
        except Exception as exc:
            await update.message.reply_text(f"❌ {exc}")
            return
        if url:
            await update.message.reply_text("✅ Saved. /chart with no symbol will show this TradingView chart.")
        else:
            await update.message.reply_text("✅ Saved chart URL cleared.")

    async def tvlogout(update, context) -> None:
        if not _authorized(update):
            return
        logout()
        await update.message.reply_text("✅ TradingView session removed from the bot.")

    app.add_handler(CommandHandler("tvlogin", tvlogin))
    app.add_handler(CommandHandler("tvcookie", tvcookie))
    app.add_handler(CommandHandler("tvchart", tvchart))
    app.add_handler(CommandHandler("tvlogout", tvlogout))

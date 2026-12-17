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

import io
import json
import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests

from bot.instruments import find_instrument
from bot.security import CredentialCipher

log = logging.getLogger(__name__)

SCANNER_URL = "https://scanner.tradingview.com/symbol"
CHART_URL = "https://www.tradingview.com/chart/"
SIGNIN_URL = "https://www.tradingview.com/accounts/signin/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class TradingViewError(RuntimeError):
    """A TradingView request, login or screenshot failed."""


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
    return {
        "name": str(name).upper(), "tv_symbol": snap["tv_symbol"],
        "side": side, "entry": price,
        "stop": price - side * dist, "target": price + side * 2 * dist,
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


def logout() -> None:
    path = _auth_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass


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
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
              "--disable-blink-features=AutomationControlled"],
    )


def _storage_state(auth: dict[str, Any]) -> dict[str, Any] | None:
    state = auth.get("storage_state")
    if isinstance(state, dict) and (state.get("cookies") or state.get("origins")):
        return state
    return None


def login(email: str, password: str) -> dict[str, Any]:
    """Sign in to TradingView in headless Chromium and save the session (encrypted)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise TradingViewError("Playwright is not installed on the bot server.") from exc
    with sync_playwright() as p:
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


def chart_image(name: str, *, positions: list[dict[str, Any]] | None = None,
                interval: str = "15", use_saved_url: bool = False) -> bytes:
    """Screenshot the TradingView chart for `name` (optionally with the user's session)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise TradingViewError("Playwright is not installed on the bot server.") from exc
    auth = load_auth()
    url = ""
    if use_saved_url and auth.get("chart_url"):
        url = str(auth["chart_url"])
    if not url:
        tv = tv_symbol(name)
        if not tv:
            raise TradingViewError("No symbol given.")
        url = (f"{CHART_URL}?symbol={urllib.parse.quote(tv, safe='')}"
               f"&interval={urllib.parse.quote(str(interval), safe='')}&theme=dark")
    with sync_playwright() as p:
        browser = _launch_browser(p)
        kwargs: dict[str, Any] = {"viewport": {"width": 1366, "height": 820},
                                  "user_agent": UA, "locale": "en-US"}
        state = _storage_state(auth)
        if state:
            kwargs["storage_state"] = state
        context = browser.new_context(**kwargs)
        page = context.new_page()
        page.set_default_timeout(20000)
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if resp is not None and resp.status >= 400:
                raise TradingViewError(f"TradingView chart page returned HTTP {resp.status}.")
            try:
                page.wait_for_selector("canvas", timeout=25000)
            except Exception:
                pass
            page.wait_for_timeout(6500)
            for label in ("Accept all", "Accept all cookies", "Accept cookies"):
                btn = page.get_by_role("button", name=re.compile(label, re.I))
                if btn.count():
                    try:
                        if btn.first.is_visible():
                            btn.first.click(timeout=1500)
                            page.wait_for_timeout(500)
                            break
                    except Exception:
                        pass
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            page.wait_for_timeout(1200)
            png = page.screenshot(type="png", full_page=False)
            return _overlay_positions(png, positions or [])
        except TradingViewError:
            raise
        except Exception as exc:
            raise TradingViewError(f"TradingView screenshot failed ({type(exc).__name__}).") from exc
        finally:
            try:
                context.close()
            finally:
                browser.close()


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

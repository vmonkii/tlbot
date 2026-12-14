"""Chart pictures: /chart, /setups, and /alerts. With the engine running, fresh setups auto-trade. No AI calls. Orders only go through the engine's own entry path."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests
from PIL import Image, ImageDraw

from bot import file_push, specialists

log = logging.getLogger(__name__)
BAR = 900  # 15 minute bars
W, H, PAD, SHOWN = 1200, 700, 90, 90
_state = {"on": os.getenv("CHART_ALERTS", "") == "1", "sent": set(), "bot": None, "min": float(os.getenv("CHART_MIN_SCORE", "0") or 0)}


def watchlist() -> list[str]:
    return [s.strip().upper() for s in os.getenv("CHART_WATCHLIST", "MNQ,MES,MGC,MCL,BTC").split(",") if s.strip()]


def _scanner():
    """The running AllOut scanner, or None."""
    bot, uid = _state["bot"], _uid()
    try:
        return bot._manager.allout_scanner(uid) if bot and uid is not None else None
    except Exception:  # noqa: BLE001
        return None


def active_watchlist() -> list[str]:
    """CHART_WATCHLIST, plus every AllOut market that Yahoo can chart while AllOut is running.
    Names that are the same market under another spelling (MGC / XAUUSD) are charted once."""
    names, seen = [], set()
    sc = _scanner()
    for n in watchlist() + (list(sc.markets) if sc else []):
        y = specialists.yahoo_symbol(n)
        key = y or n
        if (sc is None or y) and key not in seen:
            seen.add(key)
            names.append(n)
    return names


def fetch(name: str) -> list[tuple]:
    """Completed (time, open, high, low, close) bars from Yahoo. Empty on failure."""
    symbol = specialists.yahoo_symbol(name) or name
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                         params={"range": "5d", "interval": "15m"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        r.raise_for_status()
        d = r.json()["chart"]["result"][0]
        q = d["indicators"]["quote"][0]
        now = time.time()
        return [b for b in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"])
                if None not in b and b[0] + BAR <= now]
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
        log.warning("chart data failed (%s)", type(exc).__name__)
        return []


def ema(values, n):
    out, k = [values[0]], 2 / (n + 1)
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def setup_at(bars, i, fast, slow):
    """A setup confirmed on the close of bar i, or None. Uses nothing after bar i."""
    if i < 50:
        return None
    _, o, h, l, c = bars[i]
    atr = sum(b[2] - b[3] for b in bars[i - 13:i + 1]) / 14
    if atr <= 0:
        return None
    hi, lo = max(b[2] for b in bars[i - 20:i]), min(b[3] for b in bars[i - 20:i])
    up = fast[i] > slow[i]
    side = kind = None
    if l < lo and c > lo and c > o:
        side, kind = 1, "liquidity sweep"
    elif h > hi and c < hi and c < o:
        side, kind = -1, "liquidity sweep"
    elif up and c > hi:
        side, kind = 1, "breakout"
    elif not up and c < lo:
        side, kind = -1, "breakdown"
    elif up and l <= fast[i] < c and c > o:
        side, kind = 1, "trend pullback"
    elif not up and h >= fast[i] > c and c < o:
        side, kind = -1, "trend pullback"
    if not side:
        return None
    stop = (l - 0.25 * atr) if side > 0 else (h + 0.25 * atr)
    risk = abs(c - stop)
    if not 0.4 * atr <= risk <= 2.5 * atr:
        return None
    # clean = strong candle body, directional price action, trend agreement
    path = sum(abs(bars[j][4] - bars[j - 1][4]) for j in range(i - 19, i + 1)) or 1
    score = (40 * abs(c - o) / max(h - l, 1e-9) + 40 * abs(c - bars[i - 20][4]) / path
             + (20 if up == (side > 0) else 0))
    return {"i": i, "side": side, "kind": kind, "entry": c, "stop": stop,
            "target": c + side * 2 * risk, "score": round(score)}


def outcome(bars, s) -> str:
    for _, _, h, l, _ in bars[s["i"] + 1:]:
        if (l <= s["stop"]) if s["side"] > 0 else (h >= s["stop"]):
            return "stopped out"  # checked first: assume the worst inside one bar
        if (h >= s["target"]) if s["side"] > 0 else (l <= s["target"]):
            return "hit 2R"
    return "still open"


def find(bars):
    if len(bars) < 51:
        return []
    closes = [b[4] for b in bars]
    fast, slow = ema(closes, 20), ema(closes, 50)
    return [s for i in range(50, len(bars)) if (s := setup_at(bars, i, fast, slow))]


def render(name, bars, s=None) -> bytes:
    start = max(0, len(bars) - SHOWN) if s is None else max(0, min(s["i"] - 60, len(bars) - SHOWN))
    view = bars[start:start + SHOWN]
    levels = [s["entry"], s["stop"], s["target"]] if s else []
    top, bottom = max([b[2] for b in view] + levels), min([b[3] for b in view] + levels)
    span = (top - bottom) or 1
    img = Image.new("RGB", (W, H), "#131722")
    d = ImageDraw.Draw(img)
    y = lambda p: 50 + (top - p) / span * (H - 90)
    step = (W - PAD - 20) / SHOWN
    x = lambda k: 10 + k * step + step / 2
    for n in range(5):
        p = bottom + span * n / 4
        d.line([(0, y(p)), (W - PAD, y(p))], fill="#2a2e39")
        d.text((W - PAD + 6, y(p) - 6), f"{p:.6g}", fill="#b2b5be")
    for k, (_, o, h, l, c) in enumerate(view):
        color = "#26a69a" if c >= o else "#ef5350"
        d.line([(x(k), y(h)), (x(k), y(l))], fill=color)
        d.rectangle([x(k) - step * .35, y(max(o, c)), x(k) + step * .35, y(min(o, c)) + 1], fill=color)
    closes = [b[4] for b in bars]
    for n, color in ((20, "#f5c542"), (50, "#5b8def")):
        d.line([(x(k), y(v)) for k, v in enumerate(ema(closes, n)[start:start + SHOWN])], fill=color, width=2)
    title = f"{name}  15m  (Yahoo, may be delayed)  times UTC"
    if s:
        k = s["i"] - start
        for label, key, color in (("ENTRY", "entry", "#ffffff"), ("STOP", "stop", "#ef5350"), ("2R", "target", "#26a69a")):
            d.line([(x(k), y(s[key])), (W - PAD, y(s[key]))], fill=color, width=2)
            d.text((W - PAD + 6, y(s[key]) - 6), f"{label} {s[key]:.6g}", fill=color)
        d.ellipse([x(k) - 8, y(s["entry"]) - 8, x(k) + 8, y(s["entry"]) + 8], outline="#ffffff", width=2)
    d.text((12, 12), title, fill="#ffffff")
    for k in range(0, len(view), 15):
        d.text((x(k) - 14, H - 25), datetime.fromtimestamp(view[k][0], timezone.utc).strftime("%H:%M"), fill="#b2b5be")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def caption(name, bars, s) -> str:
    when = datetime.fromtimestamp(bars[s["i"]][0] + BAR, timezone.utc).strftime("%a %H:%M UTC")
    return (f"{name} {'LONG' if s['side'] > 0 else 'SHORT'} {s['kind']}, {when}\n"
            f"Entry {s['entry']:.6g} | Stop {s['stop']:.6g} | 2R {s['target']:.6g}\n"
            f"Clean score {s['score']}/100 | {outcome(bars, s)}\nPicture only.")


def buttons(name, bars, s, confirm=False):
    """Trade button, only for a setup that is still fresh."""
    if s is None or time.time() - bars[s["i"]][0] > 3 * BAR:
        return None
    side = "LONG" if s["side"] > 0 else "SHORT"
    label = f"✅ Confirm {side} {name}" if confirm else f"⚡ Trade {side} with my bot"
    return {"inline_keyboard": [[{"text": label, "callback_data":
            f"trade:{'ok' if confirm else 'ask'}:{name}:{s['side']}:{bars[s['i']][0]}"}]]}


def cleanest(limit: int = 3) -> list[tuple[str, bytes]]:
    """Best setup per symbol in its last 24h of trading, ranked by score at signal time (not by result)."""
    best = []
    for name in watchlist():
        bars = fetch(name)
        today = [s for s in find(bars) if bars[s["i"]][0] >= bars[-1][0] - 86400]
        if today:
            best.append((max(today, key=lambda s: s["score"]), name, bars))
    best.sort(key=lambda t: t[0]["score"], reverse=True)
    return [(caption(n, b, s), render(n, b, s)) for s, n, b in best[:limit]]


def fresh_alerts() -> list[tuple[str, bytes]]:
    found = []
    for name in active_watchlist():
        bars = fetch(name)
        if not bars or time.time() - bars[-1][0] > 3 * BAR:  # market closed or stale feed
            continue
        market = specialists.yahoo_symbol(name) or name
        for s in find(bars):
            key = (market, bars[s["i"]][0])
            if s["i"] == len(bars) - 1 and s["score"] >= _state["min"] and key not in _state["sent"]:
                _state["sent"].add(key)
                head, tail, markup = "👀 Here's a nice one\n", "", buttons(name, bars, s)
                if markup and engine_running():  # engine / AllOut on = auto-trade on, no tap
                    problem = auto_enter(name, s)
                    head, markup = (("🤖 Auto-taking this one\n" if not problem else "👀 Setup (not taken)\n"), None)
                    tail = "\n" + ("📨 Sent to AllOut/engine (its limits still apply)." if not problem else f"❌ {problem}")
                found.append((head + caption(name, bars, s) + tail, render(name, bars, s), markup))
    return found


def _uid():
    chat = os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
    return int(chat) if chat.lstrip("-").isdigit() else None


def engine_running() -> bool:
    bot, uid = _state["bot"], _uid()
    try:
        return bool(bot and uid is not None and bot._manager.status(uid).running)
    except Exception:  # noqa: BLE001
        return False


def _notify(text: str) -> None:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
    if not (token and chat):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat, "text": text}, timeout=15)
    except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
        log.warning("chart notify failed (%s)", type(exc).__name__)


def auto_enter(name, s) -> str:
    """Hand a fresh setup to AllOut (symbol mapped to its own market) or the running engine.
    `s` is the setup dict. Returns why not, or ""."""
    bot, chat = _state["bot"], os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
    if bot is None or not chat.lstrip("-").isdigit():
        return "Auto-trade has no user/engine to use."
    risk = abs(s["entry"] - s["stop"])
    rr = abs(s["target"] - s["entry"]) / risk if risk else 2.0
    try:
        sc = bot._manager.allout_scanner(int(chat))
        if sc is not None:
            sc.notify = _notify
        return bot._manager.request_entry(int(chat), name, int(s["side"]), risk, rr)
    except Exception as exc:  # noqa: BLE001
        return f"Auto-trade failed ({type(exc).__name__})."


def _loop() -> None:
    while True:
        time.sleep(300)
        token, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
        if not ((_state["on"] or engine_running()) and token and chat):
            continue
        try:
            for text, png, markup in fresh_alerts():
                requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", data={"chat_id": chat, "caption": text, **({"reply_markup": json.dumps(markup)} if markup else {})},
                              files={"photo": ("setup.png", png, "image/png")}, timeout=30).raise_for_status()
        except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
            log.warning("chart alert failed (%s)", type(exc).__name__)


def register(app, bot) -> None:
    from telegram import InlineKeyboardMarkup
    from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler

    _state["bot"] = bot

    def account(user_id) -> str:
        try:
            st = bot._manager.status(user_id)
            if not st.running:
                return "\nBot: engine stopped"
            return (f"\nBroker: {st.symbol} {st.position}, balance {st.account_balance}, "
                    f"today {st.daily_realized_pnl:+.2f}")
        except Exception:  # noqa: BLE001
            return ""

    async def trade(update, context):
        q = update.callback_query
        if not file_push.is_authorized(update):
            await q.answer("Not authorized", show_alert=True)
            raise ApplicationHandlerStop
        await q.answer()
        _, step, name, side, ts = q.data.split(":")
        user_id = update.effective_user.id
        if time.time() - int(ts) > 3 * BAR:
            await q.message.reply_text("⌛ That setup is too old now. Nothing sent.")
        elif step == "ask":
            markup = buttons(name, [(int(ts),)], {"i": 0, "side": int(side)}, confirm=True)
            await q.message.reply_text(
                f"Send {'BUY' if int(side) > 0 else 'SELL'} {name} to your broker? Size, stop and target come "
                "from your bot settings, not the picture." + account(user_id),
                reply_markup=InlineKeyboardMarkup.de_json(markup, context.bot))
        else:
            await q.edit_message_reply_markup(None)  # no double taps
            bars = await asyncio.to_thread(fetch, name)
            hit = next((x for x in find(bars) if bars[x["i"]][0] == int(ts) and x["side"] == int(side)), None)
            if hit is None:
                problem = "Could not rebuild that setup from the chart data."
            else:
                sc = bot._manager.allout_scanner(user_id)
                if sc is not None:
                    sc.notify = _notify
                risk = abs(hit["entry"] - hit["stop"])
                problem = bot._manager.request_entry(user_id, name, int(side), risk, abs(hit["target"] - hit["entry"]) / risk)
            if problem:
                await q.message.reply_text(f"❌ {problem}")
            else:
                await q.message.reply_text("📨 Sent to the engine. Checking...")
                await asyncio.sleep(8)
                st = bot._manager.status(user_id)
                await q.message.reply_text(f"Position: {st.position}. {st.last_error}" + account(user_id))
        raise ApplicationHandlerStop  # keep the menu handler off this button

    app.add_handler(CallbackQueryHandler(trade, pattern=r"^trade:"), group=-2)

    async def chart(update, context):
        name = (context.args[0] if context.args else watchlist()[0]).upper()
        bars = await asyncio.to_thread(fetch, name)
        if len(bars) < 51:
            await update.message.reply_text(f"❌ No chart data for {name} right now.")
            return
        found = find(bars)
        s = found[-1] if found and found[-1]["i"] >= len(bars) - 20 else None
        png = await asyncio.to_thread(render, name, bars, s)
        markup = buttons(name, bars, s)
        await update.message.reply_photo(
            io.BytesIO(png), caption=(caption(name, bars, s) if s else f"{name}: no recent setup.") + account(update.effective_user.id),
            reply_markup=InlineKeyboardMarkup.de_json(markup, context.bot) if markup else None)

    async def setups(update, context):
        await update.message.reply_text("🔎 Scanning...")
        results = await asyncio.to_thread(cleanest)
        if not results:
            await update.message.reply_text("No clean setups found (or no chart data).")
        for text, png in results:
            await update.message.reply_photo(io.BytesIO(png), caption=text)

    async def alerts(update, context):
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        arg = (context.args or [""])[0].lower()
        if arg in ("on", "off"):
            _state["on"] = arg == "on"
        await update.message.reply_text(f"Chart alerts {'ON' if _state['on'] else 'OFF'} for {', '.join(active_watchlist())}. /alerts on|off")

    async def minscore(update, context):
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        try:
            _state["min"] = max(0.0, min(100.0, float((context.args or [""])[0])))
        except ValueError:
            pass
        await update.message.reply_text(f"Min score for auto-trade/alerts: {_state['min']:g} (0 = take every setup). /minscore 0-100. CHART_MIN_SCORE keeps it after restarts.")

    for command, fn in (("chart", chart), ("setups", setups), ("alerts", alerts), ("minscore", minscore)):
        app.add_handler(CommandHandler(command, fn))
    threading.Thread(target=_loop, name="chart-alerts", daemon=True).start()

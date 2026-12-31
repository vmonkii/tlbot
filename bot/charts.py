"""TradingView chart pictures: /chart, /setups, /alerts.

Signals come from TradingView's public scanner data and screenshots are real
TradingView chart pages (Playwright). Fresh 5m chart alerts are pictures only:
the bot never auto-trades them. Tap the button to confirm one trade. Proven
higher-timeframe setups (bot/proven.py) are queued separately.
"""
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

from bot import file_push, tradingview
from bot.instruments import is_crypto_market, market_open_now

log = logging.getLogger(__name__)
BAR = 900  # fallback bar size when no setup timeframe can be read
# Bar sizes the TradingView scanner and chart links understand (seconds).
_TV_BARS = (60, 300, 900, 1800, 3600, 14400)
_TV_INTERVAL = {60: "1", 300: "5", 900: "15", 1800: "30", 3600: "60", 14400: "240"}
_state = {"on": os.getenv("CHART_ALERTS", "") == "1", "sent": set(), "bot": None,
          "min": float(os.getenv("CHART_MIN_SCORE", "0") or 0)}


def _clamp_bar(seconds) -> int:
    """Nearest supported chart bar size, never smaller than the setup bar."""
    try:
        wanted = int(seconds or 0)
    except (TypeError, ValueError):
        wanted = 0
    if wanted <= 0:
        return BAR
    for bar in _TV_BARS:
        if wanted <= bar:
            return bar
    return BAR


def _bar() -> int:
    """Bar size (seconds) of the setup the user is running, never a fixed 15m.

    The active strategy preset sets `strategy.timeframe_seconds` (1m/5m/15m).
    Chart signals, screenshots and chart-setup trades use that same bar size
    so a 5m setup is seen, traded and pictured on 5m bars.
    """
    bot, uid = _state["bot"], _uid()
    if bot is not None and uid is not None:
        try:
            config = bot._store.get_user_config(uid)
            tf = getattr(getattr(config, "strategy", None), "timeframe_seconds", 0)
            if tf:
                return _clamp_bar(tf)
        except Exception:  # noqa: BLE001 - keep the chart usable without a config
            pass
    return BAR


def _interval(bar: int) -> str:
    return _TV_INTERVAL.get(int(bar), "15")


def watchlist() -> list[str]:
    return [s.strip().upper() for s in os.getenv("CHART_WATCHLIST", "MGC,MES,MNQ,MCL,BTC").split(",") if s.strip()]


def _scanner():
    """The running AllOut scanner, or None."""
    bot, uid = _state["bot"], _uid()
    try:
        return bot._manager.allout_scanner(uid) if bot and uid is not None else None
    except Exception:  # noqa: BLE001
        return None


def active_watchlist() -> list[str]:
    """CHART_WATCHLIST plus every AllOut market, one name per TradingView symbol."""
    names, seen = [], set()
    sc = _scanner()
    for n in watchlist() + (list(sc.markets) if sc else []):
        key = tradingview.tv_symbol(n) or n.upper()
        if key and key not in seen:
            seen.add(key)
            names.append(n)
    return names


def _broker_market_closed(name: str) -> bool:
    """True when the active broker reports this market's session closed."""
    if is_crypto_market(name):
        return False                      # crypto is 24/7 and needs no broker probe
    sc = _scanner()
    if sc is None:
        return False
    client = getattr(sc, "_client", None)
    checker = getattr(client, "market_is_closed", None)
    if not callable(checker):
        return False
    try:
        resolved = sc.resolve_market(name)
        if not resolved:
            return False                  # not on the broker list: calendar check only
        paused = getattr(sc, "_closed_until", {}) or {}
        if time.time() < paused.get(resolved, 0.0):
            return True
        return bool(checker(resolved))
    except Exception:  # noqa: BLE001 - a failed check must not block open markets
        return False


def market_is_open(name: str) -> bool:
    """Only open markets send setups: crypto 24/7, FX/futures in session."""
    if not market_open_now(name):
        return False
    return not _broker_market_closed(name)


def _safe_signal(name: str, bar: int | None = None) -> dict | None:
    try:
        return tradingview.signal(name, tf_min=int(bar or _bar()) // 60)
    except Exception as exc:  # noqa: BLE001
        log.warning("TradingView signal failed for %s (%s)", name, type(exc).__name__)
        return None


def _collect_positions(uid: int | None) -> list[dict]:
    """Open AllOut / engine positions for the chart strip and caption."""
    if uid is None:
        return []
    bot = _state["bot"]
    if bot is None:
        return []
    rows: list[dict] = []
    try:
        sc = bot._manager.allout_scanner(uid)
        if sc is not None:
            for p in list(sc.positions.values()):
                mark = sc._marks.get(p.symbol) or p.entry
                pnl = (mark - p.entry) * p.side * p.qty * p.point_value - p.cost
                rows.append({"symbol": p.symbol, "side": p.side, "qty": p.qty,
                             "entry": p.entry, "stop": p.stop, "target": p.target, "pnl": pnl})
    except Exception:  # noqa: BLE001
        pass
    try:
        snap = bot._manager.status(uid)
        if (snap and snap.running and not getattr(snap, "allout", False)
                and snap.position and snap.position != "flat"
                and not any(r.get("symbol") == snap.symbol for r in rows)):
            side = 1 if "long" in str(snap.position).lower() else -1
            rows.append({"symbol": snap.symbol or "trade", "side": side, "qty": 0,
                         "entry": snap.entry_price, "stop": snap.stop_loss_price,
                         "target": snap.take_profit_price, "pnl": snap.unrealized_pnl})
    except Exception:  # noqa: BLE001
        pass
    return rows


def _positions_text(rows: list[dict]) -> str:
    if not rows:
        return "📌 Bot positions: flat"
    lines = [f"📌 Bot positions ({len(rows)}):"]
    for p in rows[:4]:
        side = "LONG" if int(p.get("side", 0)) > 0 else "SHORT"
        bits = [f"{p.get('symbol', '?')} {side}"]
        if p.get("entry"):
            bits.append(f"@ {float(p['entry']):.6g}")
        if p.get("stop"):
            bits.append(f"SL {float(p['stop']):.6g}")
        if p.get("target"):
            bits.append(f"TP {float(p['target']):.6g}")
        if p.get("pnl") is not None:
            bits.append(f"PnL {float(p['pnl']):+.2f}")
        lines.append(" ".join(bits))
    if len(rows) > 4:
        lines.append(f"+{len(rows) - 4} more")
    return "\n".join(lines)


def _tv_caption(name: str, s: dict | None, rows: list[dict], note: str = "",
                fallback: bool = False, bar: int | None = None) -> str:
    when = datetime.now(timezone.utc).strftime("%a %H:%M UTC")
    bar = int(bar or (int(s.get("tf") or 0) if s else 0) or _bar())
    lines = []
    if s:
        lines.append(f"{name} {'LONG' if s['side'] > 0 else 'SHORT'} {s['kind']} "
                     f"(TradingView {s['tf_min']}m), {when}")
        lines.append(f"Entry {s['entry']:.6g} | Stop {s['stop']:.6g} | Target {s['target']:.6g}")
        zlo, zhi = s.get("zone_lo"), s.get("zone_hi")
        if zlo is not None and zhi is not None:
            side_txt = s.get("structure") or "neutral"
            lines.append(f"POI zone {float(zlo):.6g}-{float(zhi):.6g} | {side_txt} structure")
        sup, res = s.get("support"), s.get("resistance")
        lvl = []
        if isinstance(sup, dict):
            lvl.append(f"support {sup['lo']:.6g}-{sup['hi']:.6g}")
        if isinstance(res, dict):
            lvl.append(f"resistance {res['lo']:.6g}-{res['hi']:.6g}")
        if lvl:
            lines.append(" | ".join(lvl))
        if s.get("pdh") is not None and s.get("pdl") is not None:
            lines.append(f"Prior day high {s['pdh']:.6g} | low {s['pdl']:.6g}")
        tag = "validated zone" if s.get("validated") else "zone study (not auto-validated)"
        lines.append(f"Zone quality {s['score']}/100 | {tag} | Picture only.")
    else:
        lines.append(f"📺 {name} · TradingView {bar // 60}m chart · {when}")
        lines.append("No clean setup right now.")
    if fallback:
        lines.append("⚠️ TradingView screenshot was blank. This picture is tlbot's own chart from real bars.")
    lines.append(_positions_text(rows))
    lines.append("📈 Live chart: " + tradingview.chart_url(name, _interval(bar)))
    if note:
        lines.append(note)
    return "\n".join(lines)[:1000]


def _setup_buttons(name: str, s: dict | None, confirm: bool = False,
                   bar: int | None = None) -> dict | None:
    if not s or s["side"] not in (-1, 1):
        return None
    bar = int(bar or (int(s.get("tf") or 0) if s else 0) or _bar())
    if time.time() - int(s.get("at", 0)) > 3 * bar:
        return None
    side = "LONG" if s["side"] > 0 else "SHORT"
    label = f"✅ Confirm {side} {name}" if confirm else f"⚡ Trade {side} with my bot"
    return {"inline_keyboard": [[{"text": label, "callback_data":
            f"trade:{'ok' if confirm else 'ask'}:{name}:{s['side']}:{int(s['at'])}"}]]}


def _chart_buttons(name: str, s: dict | None, confirm: bool = False,
                   bar: int | None = None) -> dict:
    """Setup buttons (or none) plus a button that opens the live TradingView chart."""
    bar = int(bar or (int(s.get("tf") or 0) if s else 0) or _bar())
    base = _setup_buttons(name, s, confirm=confirm, bar=bar) or {"inline_keyboard": []}
    base["inline_keyboard"].append(
        [{"text": "📈 Open live TradingView chart", "url": tradingview.chart_url(name, _interval(bar))}])
    return base


def chart_picture(name: str, uid: int | None, *, use_saved_url: bool = False,
                  signal: dict | None = None, meta: dict | None = None,
                  allow_browser: bool = False, bar: int | None = None) -> bytes:
    """Chart picture for alerts and /setups. Uses the light renderer by default
    so a browser never takes memory from the web service."""
    rows = _collect_positions(uid)
    bar = int(bar or (int(signal.get("tf") or 0) if signal else 0) or _bar())
    return tradingview.chart_image(name, positions=rows, interval=_interval(bar),
                                   use_saved_url=use_saved_url, signal=signal, meta=meta,
                                   allow_browser=allow_browser)


def cleanest(limit: int = 3, uid: int | None = None) -> list[tuple[str, bytes]]:
    """Best TradingView setups across the watchlist, ranked by clean score."""
    found = []
    bar = _bar()
    for name in watchlist():
        if not market_is_open(name):
            continue
        s = _safe_signal(name)
        if not s:
            continue
        meta: dict = {}
        try:
            png = chart_picture(name, uid, signal=s, meta=meta, bar=bar)
        except Exception as exc:  # noqa: BLE001
            log.warning("TradingView chart failed for %s (%s)", name, type(exc).__name__)
            continue
        found.append((s["score"], name, s, png, bool(meta.get("fallback"))))
    found.sort(key=lambda t: t[0], reverse=True)
    return [(_tv_caption(n, s, [], fallback=fb, bar=bar), png) for _, n, s, png, fb in found[:limit]]


def fresh_alerts() -> list[tuple[str, bytes, dict | None]]:
    """One alert per new setup on the setup's own bar. Returns (caption, png, markup)."""
    found = []
    uid = _uid()
    bar = _bar()
    current_bucket = int(time.time() // max(60, bar))
    for key in [k for k in _state["sent"] if int(k[2]) < current_bucket - 8]:
        _state["sent"].discard(key)
    for name in active_watchlist():
        if not market_is_open(name):
            continue
        s = _safe_signal(name)
        if not s or s["score"] < _state["min"]:
            continue
        key = (s["tv_symbol"], s["tf"], s["bucket"])
        if key in _state["sent"]:
            continue
        meta: dict = {}
        try:
            png = chart_picture(name, uid, signal=s, meta=meta, bar=bar)
        except Exception as exc:  # noqa: BLE001
            log.warning("TradingView chart failed for %s (%s)", name, type(exc).__name__)
            continue
        _state["sent"].add(key)
        rows = _collect_positions(uid)
        markup = _chart_buttons(name, s, bar=bar)
        # Never auto-trade a 5m TradingView alert: they lost on every tested
        # slice. The picture keeps its confirm button for a manual entry.
        caption = "👀 Here's a nice one\n" + _tv_caption(name, s, rows, fallback=bool(meta.get("fallback")), bar=bar)
        found.append((caption[:1000], png, markup))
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
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=15)
    except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
        log.warning("chart notify failed (%s)", type(exc).__name__)


def auto_enter(name: str, s: dict) -> str:
    """Hand a fresh setup to AllOut (mapped to its market) or the running engine."""
    bot, chat = _state["bot"], os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
    if bot is None or not chat.lstrip("-").isdigit():
        return "Auto-trade has no user/engine to use."
    risk = abs(s["entry"] - s["stop"])
    rr = abs(s["target"] - s["entry"]) / risk if risk else 2.0
    tf = int(s.get("tf") or 0)
    setup_label = str(s.get("kind") or name or "")
    try:
        sc = bot._manager.allout_scanner(int(chat))
        if sc is not None:
            sc.notify = _notify
        return bot._manager.request_entry(int(chat), name, int(s["side"]), risk, rr, tf=tf,
                                           label=setup_label)
    except Exception as exc:  # noqa: BLE001
        return f"Auto-trade failed ({type(exc).__name__})."


def _lowtf_loop() -> None:
    """Scan validated 5m/1m and 15m price-action setups near each bar close."""
    while True:
        time.sleep(5)
        try:
            if not engine_running():
                continue
            from bot import lowtf
            lowtf.poll(_state["bot"], _uid())
        except Exception as exc:  # noqa: BLE001 - a low-TF scan must not stop the bot
            log.warning("lowtf scan failed (%s)", type(exc).__name__)
        try:
            if not engine_running():
                continue
            from bot import pa_zones
            pa_zones.poll(_state["bot"], _uid())
        except Exception as exc:  # noqa: BLE001 - a PA scan must not stop the bot
            log.warning("pa zone scan failed (%s)", type(exc).__name__)
        try:
            if not engine_running():
                continue
            from bot import poi_limit
            poi_limit.poll(_state["bot"], _uid())
        except Exception as exc:  # noqa: BLE001 - a POI scan must not stop the bot
            log.warning("poi limit scan failed (%s)", type(exc).__name__)


def _loop() -> None:
    while True:
        time.sleep(300)
        token, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0].strip()
        if not ((_state["on"] or engine_running()) and token and chat):
            continue
        try:
            for text, png, markup in fresh_alerts():
                requests.post(f"https://api.telegram.org/bot{token}/sendPhoto",
                              data={"chat_id": chat, "caption": text,
                                    **({"reply_markup": json.dumps(markup)} if markup else {})},
                              files={"photo": ("setup.png", png, "image/png")}, timeout=30).raise_for_status()
        except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
            log.warning("chart alert failed (%s)", type(exc).__name__)
        try:
            from bot import proven
            proven.poll(_state["bot"], _uid())
        except Exception as exc:  # noqa: BLE001 - a proven scan must not stop alerts
            log.warning("proven scan failed (%s)", type(exc).__name__)


def register(app, bot) -> None:
    from telegram import InlineKeyboardMarkup
    from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler

    _state["bot"] = bot
    try:
        tradingview.register(app)
    except Exception:  # noqa: BLE001
        log.exception("TradingView login commands not registered")

    def account(user_id) -> str:
        try:
            st = bot._manager.status(user_id)
            if not st.running:
                return "\nBot: engine stopped"
            return (f"\nBroker: {st.symbol} {st.position}, balance {st.account_balance}, "
                    f"today {st.daily_realized_pnl:+.2f}")
        except Exception:  # noqa: BLE001
            return ""

    async def _current_signal(name: str, bar: int | None = None) -> dict | None:
        return await asyncio.to_thread(_safe_signal, name, bar)

    async def trade(update, context):
        q = update.callback_query
        if not file_push.is_authorized(update):
            await q.answer("Not authorized", show_alert=True)
            raise ApplicationHandlerStop
        try:  # an old button tap must still work
            await q.answer()
        except Exception:  # noqa: BLE001 - Telegram drops answers for old taps only
            pass
        _, step, name, side, ts = q.data.split(":")
        user_id = update.effective_user.id
        bar = _bar()
        if time.time() - int(ts) > 3 * bar:
            await q.message.reply_text("⌛ That setup is too old now. Nothing sent.")
        elif step == "ask":
            s = await _current_signal(name, bar)
            if not s or s["side"] != int(side) or time.time() - int(s["at"]) > 3 * bar:
                await q.message.reply_text(f"⌛ That setup is gone. Check /chart {name} for the current picture.")
            else:
                markup = _setup_buttons(name, s, confirm=True)
                await q.message.reply_text(
                    f"Send {'BUY' if int(side) > 0 else 'SELL'} {name} to your broker? Size, stop and target come "
                    "from your bot settings, not the picture." + account(user_id),
                    reply_markup=InlineKeyboardMarkup.de_json(markup, context.bot))
        else:
            await q.edit_message_reply_markup(None)  # no double taps
            s = await _current_signal(name, bar)
            if not s or s["side"] != int(side) or time.time() - int(s["at"]) > 3 * bar:
                problem = "That setup is gone. Check /chart for a fresh one."
            else:
                sc = bot._manager.allout_scanner(user_id)
                if sc is not None:
                    sc.notify = _notify
                risk = abs(s["entry"] - s["stop"])
                problem = bot._manager.request_entry(
                    user_id, name, int(side), risk,
                    abs(s["target"] - s["entry"]) / risk if risk else 2.0,
                    tf=int(s.get("tf") or bar), label=str(s.get("kind") or name or ""))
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
        name = (context.args[0] if context.args else "").upper()
        uid = update.effective_user.id
        use_saved = not name and bool(tradingview.auth_status().get("chart_url"))
        target = name or watchlist()[0]
        bar = _bar()
        await update.message.reply_text("📈 Loading TradingView chart...")
        s = await _current_signal(target, bar)
        rows = await asyncio.to_thread(_collect_positions, uid)
        meta: dict = {}
        try:
            png = await asyncio.to_thread(tradingview.chart_image, target, positions=rows,
                                          interval=_interval(bar), use_saved_url=use_saved,
                                          signal=s, meta=meta)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(
                _tv_caption(target, s, rows, f"❌ TradingView screenshot failed: {exc}", bar=bar)[:3500])
            return
        markup = _chart_buttons(target, s, bar=bar)
        await update.message.reply_photo(
            io.BytesIO(png),
            caption=_tv_caption(target, s, rows, fallback=bool(meta.get("fallback")), bar=bar),
            reply_markup=InlineKeyboardMarkup.de_json(markup, context.bot) if markup else None)

    async def setups(update, context):
        await update.message.reply_text("🔎 Scanning TradingView...")
        results = await asyncio.to_thread(cleanest, 3, update.effective_user.id)
        if not results:
            await update.message.reply_text("No clean setups found right now.")
        for text, png in results:
            await update.message.reply_photo(io.BytesIO(png), caption=text)

    async def alerts(update, context):
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        arg = (context.args or [""])[0].lower()
        if arg in ("on", "off"):
            _state["on"] = arg == "on"
        await update.message.reply_text(
            f"Chart alerts {'ON' if _state['on'] else 'OFF'} for {', '.join(active_watchlist())}. /alerts on|off")

    async def minscore(update, context):
        if not file_push.is_authorized(update):
            await update.message.reply_text("🚫 Not authorized.")
            return
        try:
            _state["min"] = max(0.0, min(100.0, float((context.args or [""])[0])))
        except ValueError:
            pass
        await update.message.reply_text(
            f"Min score for auto-trade/alerts: {_state['min']:g} (0 = take every setup). "
            "/minscore 0-100. CHART_MIN_SCORE keeps it after restarts.")

    for command, fn in (("chart", chart), ("setups", setups), ("alerts", alerts), ("minscore", minscore)):
        app.add_handler(CommandHandler(command, fn))
    threading.Thread(target=_loop, name="chart-alerts", daemon=True).start()
    threading.Thread(target=_lowtf_loop, name="lowtf-scan", daemon=True).start()

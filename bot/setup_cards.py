"""Setup chart photos: one picture per setup AllOut sees or catches.

The picture is a real OHLC candlestick chart at the setup's own timeframe,
with the setup name and timeframe in the title and entry/stop/target lines.
The Telegram caption shows the setup name, the timeframe it was seen on and
whether AllOut caught it. Jobs run on one background worker, so scanning and
Telegram sending never block each other.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

_QUEUE: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=24)
_WORKER: threading.Thread | None = None
_LOCK = threading.Lock()
_MAX_AGE = 300.0


def tf_text(tf: Any) -> str:
    """Friendly timeframe: 60 -> 1m, 900 -> 15m, 3600 -> 1h."""
    try:
        t = int(tf or 0)
    except (TypeError, ValueError):
        return "n/a"
    if t <= 0:
        return "n/a"
    if t % 86400 == 0:
        return f"{t // 86400}d"
    if t % 3600 == 0:
        return f"{t // 3600}h"
    if t % 60 == 0:
        return f"{t // 60}m"
    return f"{t}s"


def tf_interval(tf: Any) -> str:
    """Bar interval string understood by the chart data and TradingView URLs."""
    try:
        t = int(tf or 0)
    except (TypeError, ValueError):
        t = 60
    if t >= 86400:
        return "D"
    if t >= 14400:
        return "240"
    if t >= 3600:
        return "60"
    if t >= 1800:
        return "30"
    if t >= 900:
        return "15"
    if t >= 300:
        return "5"
    return "1"


def setup_name(mode: Any) -> str:
    """Friendly setup name (with emoji) for captions."""
    raw = str(mode or "").strip()
    if not raw:
        return "Setup"
    try:
        from bot.telegram_app import STRATEGY_MODE_NAMES
        label = STRATEGY_MODE_NAMES.get(raw)
        if label:
            return str(label)
    except Exception:  # noqa: BLE001 - name lookup must never stop a photo
        pass
    try:
        from bot.desk_strategies import get_strategy
        info = get_strategy(raw) or {}
        if info.get("title"):
            return str(info["title"])
    except Exception:  # noqa: BLE001
        pass
    return raw.replace("_", " ").title()


def setup_short(mode: Any) -> str:
    """Plain short setup name for the chart title (no emoji or long notes)."""
    label = setup_name(mode)
    label = label.split(" (")[0].strip()
    plain = "".join(ch for ch in label if ord(ch) < 0x2100).strip()
    plain = " ".join(plain.split())
    return plain or str(mode or "Setup")


def _price(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if v != v or v in (float("inf"), float("-inf")):
        return "n/a"
    return f"{v:.6g}"


def build_caption(*, symbol: str, side: int, tf: Any, setup_mode: str, entry: Any,
                  stop: Any, target: Any = None, qty: Any = None, label: str = "",
                  caught: bool = False, note: str = "", account_mode: str = "") -> str:
    """Telegram caption for a taken trade (or a seen setup that was not taken)."""
    name = setup_name(setup_mode)
    clean = setup_short(setup_mode)
    label_txt = " ".join(str(label or "").split())
    sym = str(symbol or "").upper()
    if label_txt and label_txt.upper() not in clean.upper() and label_txt.upper() != sym:
        clean = f"{clean} ({label_txt})"
    tft = tf_text(tf)
    side_txt = "LONG" if int(side or 0) > 0 else "SHORT"
    if caught:
        lines = [f"🎯 Trade taken: {clean}", f"Seen on {tft} · taken on {tft}"]
    else:
        lines = [f"👀 Setup seen: {clean}", f"Seen on {tft} · not taken"]
    bits = [f"{sym or 'TRADE'} {side_txt}",
            f"Entry {_price(entry)}", f"Stop {_price(stop)}"]
    if target is not None and _price(target) != "n/a":
        bits.append(f"Target {_price(target)}")
    if qty not in (None, "") and _price(qty) != "n/a":
        bits.append(f"Qty {_price(qty)}")
    lines.append(" · ".join(bits))
    text = " ".join(str(note or "").split())
    if text:
        low = text.lower()
        if "rate limit" in low or "cloudflare" in low or "paused ~" in low:
            text = "broker rate limit - AllOut retries automatically"
        else:
            text = text[:260]
    if text:
        prefix = "Note: " if (caught and text == "broker rate limit - AllOut retries automatically") else "Why: "
        lines.append(prefix + text)
    badge = str(account_mode or "").strip().upper()
    if badge:
        lines.append(f"AllOut · {'SIM' if badge == 'SIMULATION' else badge}")
    return "\n".join(lines)[:1024]


def _telegram_target(chat_id: Any = None) -> tuple[str, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    raw_chat = chat_id if chat_id not in (None, "") else os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0]
    chat = str(raw_chat or "").strip()
    if not token or not chat or not chat.lstrip("-").isdigit():
        return "", ""
    return token, chat


def _send_job(job: dict[str, Any]) -> None:
    if not job.get("caught"):
        return          # only trades that were actually taken get a photo
    token, chat = _telegram_target(job.get("chat_id"))
    if not token:
        return
    symbol = str(job.get("symbol") or "").upper()
    tf = int(job.get("tf") or 0)
    target = job.get("target")
    caption = build_caption(
        symbol=symbol, side=int(job.get("side") or 0), tf=tf,
        setup_mode=str(job.get("setup_mode") or ""), entry=job.get("entry"),
        stop=job.get("stop"), target=target, qty=job.get("qty"),
        label=str(job.get("label") or ""), caught=bool(job.get("caught")),
        note=str(job.get("note") or ""), account_mode=str(job.get("account_mode") or ""),
    )
    png = b""
    title = setup_short(job.get("setup_mode"))
    tft = tf_text(tf)
    # Drop a duplicated timeframe suffix from the setup title ("... 15m · 15m").
    import re as _re
    title = _re.sub(r"\s*(?:1m|5m|15m|30m|1h|4h|1d|\d+m)\s*$", "", title, flags=_re.I).strip() or title
    label = " ".join(str(job.get("label") or "").split())
    if label and label.upper() not in title.upper() and label.upper() != symbol:
        title = f"{title} ({label})"
    signal = {
        "entry": job.get("entry"), "stop": job.get("stop"), "target": target,
        "price": job.get("entry"), "setup": title, "tf": tft,
        "taken": True, "qty": job.get("qty"),
    }
    try:
        from bot import tradingview
        png = tradingview.chart_image(symbol, interval=tf_interval(tf), signal=signal,
                                      allow_browser=False)
    except Exception as exc:  # noqa: BLE001 - fall back to a text alert
        log.warning("setup chart failed for %s (%s)", symbol, type(exc).__name__)
    try:
        if png:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": chat, "caption": caption},
                files={"photo": ("setup.png", png, "image/png")},
                timeout=(5, 30),
            )
        else:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat, "text": caption},
                timeout=(5, 30),
            )
        if resp.status_code != 200:
            log.warning("setup photo send failed (HTTP %s)", resp.status_code)
    except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
        log.warning("setup photo send failed (%s)", type(exc).__name__)


def _worker_loop() -> None:
    while True:
        job = _QUEUE.get()
        try:
            if time.time() - float(job.get("queued_at") or 0.0) <= _MAX_AGE:
                _send_job(job)
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            log.warning("setup photo job failed (%s)", type(exc).__name__)
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_worker_loop, name="setup-photos", daemon=True)
        _WORKER.start()


def spawn_setup_photo(*, chat_id: Any, symbol: str, side: int, tf: Any, setup_mode: str,
                      entry: Any, stop: Any, target: Any = None, qty: Any = None,
                      label: str = "", caught: bool = False,
                      note: str = "", account_mode: str = "") -> bool:
    """Queue a photo for a taken trade. Returns False when not taken, queue full or no chat."""
    if not caught:
        return False
    token, _chat = _telegram_target(chat_id)
    if not token:
        return False
    _ensure_worker()
    job = {"chat_id": chat_id, "symbol": symbol, "side": side, "tf": tf,
           "setup_mode": setup_mode, "entry": entry, "stop": stop, "target": target,
           "qty": qty, "label": label, "caught": bool(caught), "note": note,
           "account_mode": account_mode, "queued_at": time.time()}
    try:
        _QUEUE.put_nowait(job)
        return True
    except queue.Full:
        log.warning("setup photo queue full; photo skipped")
        return False

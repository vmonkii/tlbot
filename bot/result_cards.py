"""Win/loss result cards: a random anime character with the trade PnL on it.

Every closed AllOut or engine trade sends one card to the Telegram chat when
the result is not breakeven. The picture comes from the result bucket:

  bigwin  -> good wins (>= +1R): hyped / confident winning characters
  win     -> smaller wins: happy / smiling characters
  bigloss -> big losses (<= -0.75R): defeated / despairing characters
  loss    -> smaller losses: sad / unlucky characters

Assets live in bot/anime_cards/ as <bucket>_<character>.jpg. Every character
lives in exactly one mood bucket, so a smiling face can never show on a loss
and a sad face can never show on a win. The pool holds 104 anime characters
(25 to 29 per bucket); character art comes from AniList.
The PnL figure is drawn on the picture itself with Pillow; the caption carries
the trade details.
"""
from __future__ import annotations

import io
import logging
import math
import os
import random
import threading
from collections import deque
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

log = logging.getLogger(__name__)

ASSET_DIR = Path(__file__).with_name("anime_cards")
CARD_SIZE = 1024
BIG_WIN_R = 1.0          # net >= +1R counts as a good (big) win
BIG_LOSS_R = -0.75       # net <= -0.75R counts as a big loss
BUCKETS = ("bigwin", "win", "bigloss", "loss")

_BUCKET_FALLBACK = {
    "bigwin": ("bigwin", "win"),
    "win": ("win", "bigwin"),
    "bigloss": ("bigloss", "loss"),
    "loss": ("loss", "bigloss"),
}
_BUCKET_LABEL = {"bigwin": "BIG WIN", "win": "WIN", "bigloss": "BIG LOSS", "loss": "LOSS"}
_BUCKET_TITLE = {"bigwin": "🏆 BIG WIN", "win": "✅ WIN",
                 "bigloss": "💀 BIG LOSS", "loss": "📉 LOSS"}
_WIN_COLOR = (124, 255, 142)
_LOSS_COLOR = (255, 92, 92)
_LABEL_COLOR = {"bigwin": (255, 211, 77), "win": (140, 255, 155),
                "bigloss": (255, 122, 107), "loss": (255, 177, 153)}

_RECENT: dict[str, deque[Path]] = {}
_LOCK = threading.Lock()
_FONTS: dict[int, Any] = {}


# --------------------------------------------------------------------------
# Result buckets
# --------------------------------------------------------------------------
def _to_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def result_r(net: Any, risk_money: Any = 0.0) -> float | None:
    """R multiple of a closed trade (net / risk), or None when risk is unknown."""
    n, risk = _to_float(net), _to_float(risk_money)
    if n is None or risk is None or risk <= 0:
        return None
    return n / risk


def classify_result(net: Any, risk_money: Any = 0.0) -> str | None:
    """Pick the card bucket for a result. Breakeven / bad numbers get no card."""
    n = _to_float(net)
    if n is None or abs(n) < 0.005:
        return None
    r = result_r(n, risk_money)
    if n > 0:
        return "bigwin" if r is not None and r >= BIG_WIN_R else "win"
    return "bigloss" if r is not None and r <= BIG_LOSS_R else "loss"


def money_text(net: float) -> str:
    """'+$1,234.50' / '-$45.20' - the PnL shown on the picture."""
    try:
        n = float(net)
    except (TypeError, ValueError):
        n = 0.0
    if not math.isfinite(n):
        n = 0.0
    sign = "+" if n >= 0 else "-"
    return f"{sign}${abs(n):,.2f}"


# --------------------------------------------------------------------------
# Anime picture pool
# --------------------------------------------------------------------------
def assets(bucket: str) -> list[Path]:
    """Pictures for a bucket, with a same-mood fallback when one pool is empty."""
    names = _BUCKET_FALLBACK.get(str(bucket))
    if not names:
        return []
    for name in names:
        found = sorted(ASSET_DIR.glob(f"{name}_*.jpg")) + sorted(ASSET_DIR.glob(f"{name}_*.png"))
        if found:
            return found
    return []


def pick_asset(bucket: str, rng: random.Random | None = None) -> Path | None:
    """Random character for the bucket, never repeating one of the last few picks."""
    pool = assets(bucket)
    if not pool:
        return None
    chooser = rng or random
    with _LOCK:
        keep = max(1, min(3, len(pool) - 1))
        recent = _RECENT.get(bucket)
        if recent is None or recent.maxlen != keep:
            recent = deque(list(recent or [])[-keep:], maxlen=keep)
            _RECENT[bucket] = recent
        fresh = [p for p in pool if p not in recent]
        choice = chooser.choice(fresh or pool)
        recent.append(choice)
        return choice


# --------------------------------------------------------------------------
# Caption and drawing
# --------------------------------------------------------------------------
def _tf_text(tf: Any) -> str:
    try:
        t = int(tf or 0)
    except (TypeError, ValueError):
        return ""
    if t <= 0:
        return ""
    if t >= 3600 and t % 3600 == 0:
        return f"{t // 3600}h"
    if t >= 60 and t % 60 == 0:
        return f"{t // 60}m"
    if t >= 60:
        return f"{t / 60:g}m"
    return f"{t}s"


def _account_badge(account_mode: str) -> str:
    text = str(account_mode or "").strip().upper()
    if text in ("SIMULATION",):
        return "SIM"
    return text


def _detail_bits(symbol: str, side: int, tf: int, account_mode: str) -> list[str]:
    bits = [str(symbol or "").strip().upper() or "TRADE"]
    if int(side or 0) > 0:
        bits.append("LONG")
    elif int(side or 0) < 0:
        bits.append("SHORT")
    tft = _tf_text(tf)
    if tft:
        bits.append(tft)
    badge = _account_badge(account_mode)
    if badge:
        bits.append(badge)
    return bits


def build_caption(*, net: float, risk_money: float = 0.0, symbol: str = "", side: int = 0,
                  tf: int = 0, setup: str = "", account_mode: str = "",
                  exit_reason: str = "", entry: Any = None, exit: Any = None,
                  lesson: str = "") -> str | None:
    bucket = classify_result(net, risk_money)
    if bucket is None:
        return None
    r = result_r(net, risk_money)
    head = f"{_BUCKET_TITLE[bucket]} · {money_text(net)}"
    if r is not None:
        head += f" ({r:+.2f}R)"
    bits = _detail_bits(symbol, side, tf, account_mode)
    if setup:
        bits.insert(2 if len(bits) > 1 and bits[1] in ("LONG", "SHORT") else 1, str(setup))
    lines = [head, " · ".join(bits)]
    en, ex = _to_float(entry), _to_float(exit)
    if en is not None and ex is not None and en > 0 and ex > 0:
        lines.append(f"Entry {en:.6g} → Exit {ex:.6g}")
    reason = str(exit_reason or "").replace("_", " ").strip()
    if reason:
        lines.append(f"Exit: {reason}")
    if bucket in ("loss", "bigloss") and int(side or 0) in (-1, 1) and r is not None:
        opposite = "LONG" if int(side) < 0 else "SHORT"
        lines.append(f"Opposite side: {opposite} from entry would have gained ~{abs(r):.2f}R to exit")
    if lesson:
        lines.append(str(lesson).strip()[:180])
    return "\n".join(lines)[:1024]


def _font_paths() -> list[Path]:
    paths = [ASSET_DIR / "DejaVuSans-Bold.ttf"]
    try:  # matplotlib ships DejaVu fonts and is already in requirements.txt
        import importlib.util
        spec = importlib.util.find_spec("matplotlib")
        for loc in (spec.submodule_search_locations if spec else ()) or ():
            paths.append(Path(loc) / "mpl-data" / "fonts" / "ttf" / "DejaVuSans-Bold.ttf")
    except Exception:  # noqa: BLE001 - font lookup must never fail
        pass
    paths += [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    ]
    return paths


def _font(size: int):
    size = max(10, int(size))
    with _LOCK:
        hit = _FONTS.get(size)
        if hit is not None:
            return hit
    font = None
    for path in _font_paths():
        try:
            if path.is_file():
                font = ImageFont.truetype(str(path), size)
                break
        except Exception:  # noqa: BLE001 - try the next font
            continue
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:                      # Pillow < 10.1
            font = ImageFont.load_default()
    with _LOCK:
        _FONTS[size] = font
    return font


def _text_box(draw: ImageDraw.ImageDraw, text: str, font: Any) -> tuple[int, int]:
    box = draw.textbbox((0, 0), text, font=font)
    return max(1, box[2] - box[0]), max(1, box[3] - box[1])


def _fit_font(draw: ImageDraw.ImageDraw, text: str, max_width: int, start: int, minimum: int):
    size = max(int(minimum), int(start))
    while size > minimum:
        font = _font(size)
        if _text_box(draw, text, font)[0] <= max_width:
            return font
        size -= 4
    return _font(minimum)


def render_card(asset: str | Path, *, net: float, bucket: str, symbol: str = "", side: int = 0,
                tf: int = 0, account_mode: str = "", risk_money: float = 0.0,
                size: int = CARD_SIZE) -> bytes:
    """Draw the label, the big PnL figure and the trade line on the picture."""
    im = Image.open(asset).convert("RGB")
    if im.size != (size, size):
        im = ImageOps.fit(im, (size, size), Image.LANCZOS)
    r = result_r(net, risk_money)
    label = _BUCKET_LABEL.get(bucket, "RESULT")
    if r is not None:
        label = f"{label} · {r:+.2f}R"
    win = bucket in ("bigwin", "win")
    pnl_color = _WIN_COLOR if win else _LOSS_COLOR
    label_color = _LABEL_COLOR.get(bucket, (255, 255, 255))

    overlay = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Dark fading band at the bottom keeps the PnL readable on any art.
    band_top = int(size * 0.64)
    for y in range(band_top, size):
        frac = (y - band_top) / max(1, size - band_top)
        draw.line([(0, y), (size, y)], fill=(0, 0, 0, int(215 * (frac ** 0.65))))

    # Top pill with the result class and R multiple.
    label_font = _fit_font(draw, label, int(size * 0.88), int(size * 0.048), int(size * 0.028))
    lw, lh = _text_box(draw, label, label_font)
    pad_x, pad_y = int(size * 0.035), int(size * 0.016)
    bx0, bx1 = (size - lw) // 2 - pad_x, (size + lw) // 2 + pad_x
    by0 = int(size * 0.045)
    by1 = by0 + lh + 2 * pad_y
    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=(by1 - by0) // 2, fill=(0, 0, 0, 175))
    draw.text((size // 2, (by0 + by1) // 2), label, font=label_font, fill=label_color,
              anchor="mm", stroke_width=2, stroke_fill=(0, 0, 0))

    # The PnL figure, as large as it fits.
    pnl = money_text(net)
    pnl_font = _fit_font(draw, pnl, int(size * 0.86), int(size * 0.17), int(size * 0.07))
    stroke = max(3, int(pnl_font.size / 18))
    draw.text((size // 2, int(size * 0.80)), pnl, font=pnl_font, fill=pnl_color,
              anchor="mm", stroke_width=stroke, stroke_fill=(10, 10, 10))

    # One clean detail line under the PnL.
    detail = " · ".join(_detail_bits(symbol, side, tf, account_mode))
    detail_font = _fit_font(draw, detail, int(size * 0.86), int(size * 0.04), int(size * 0.022))
    draw.text((size // 2, int(size * 0.925)), detail, font=detail_font, fill=(255, 255, 255),
              anchor="mm", stroke_width=max(1, size // 340), stroke_fill=(0, 0, 0))

    out = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=88, optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------
# Telegram delivery
# --------------------------------------------------------------------------
def _telegram_target(chat_id: Any = None) -> tuple[str, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    raw_chat = chat_id if chat_id not in (None, "") else os.getenv("TELEGRAM_CHAT_ID", "").split(",")[0]
    chat = str(raw_chat or "").strip()
    if not token or not chat or not chat.lstrip("-").isdigit():
        return "", ""
    return token, chat


def send_result_card(*, net: float, risk_money: float = 0.0, symbol: str = "", side: int = 0,
                     tf: int = 0, setup: str = "", account_mode: str = "",
                     exit_reason: str = "", entry: Any = None, exit: Any = None,
                     lesson: str = "", chat_id: Any = None) -> bool:
    """Build the card and send it with Telegram sendPhoto. Never raises."""
    bucket = classify_result(net, risk_money)
    if bucket is None:
        return False
    token, chat = _telegram_target(chat_id)
    if not token:
        return False
    asset = pick_asset(bucket)
    if asset is None:
        return False
    caption = build_caption(net=net, risk_money=risk_money, symbol=symbol, side=side, tf=tf,
                            setup=setup, account_mode=account_mode, exit_reason=exit_reason,
                            entry=entry, exit=exit, lesson=lesson) or ""
    try:
        jpeg = render_card(asset, net=net, bucket=bucket, symbol=symbol, side=side, tf=tf,
                           account_mode=account_mode, risk_money=risk_money)
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data={"chat_id": chat, "caption": caption},
            files={"photo": ("result.jpg", jpeg, "image/jpeg")},
            timeout=(5, 30),
        )
        if resp.status_code != 200:
            log.warning("result card send failed (HTTP %s)", resp.status_code)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - never log the URL, it holds the token
        log.warning("result card send failed (%s)", type(exc).__name__)
        return False


def spawn_result_card(**kwargs: Any) -> bool:
    """Send a card on a daemon thread so trading is never blocked."""
    if classify_result(kwargs.get("net"), kwargs.get("risk_money", 0.0)) is None:
        return False
    token, _chat = _telegram_target(kwargs.get("chat_id"))
    if not token:
        return False
    threading.Thread(target=lambda: send_result_card(**kwargs),
                     name="result-card", daemon=True).start()
    return True

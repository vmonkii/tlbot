import asyncio
import base64
import logging
import os
from urllib.parse import quote

import requests
from telegram import Update
from telegram.ext import ContextTypes, MessageHandler, filters

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "gemini-3.5-flash-lite"
_API = "https://generativelanguage.googleapis.com/v1beta/models"
_SYSTEM_PROMPT = (
    "You are Lil Ronin, a sharp, disciplined samurai trading advisor. "
    "Analyze the provided trading chart image, identify key support/resistance levels, "
    "trend structure, and setup potential, and reply with concise samurai wisdom. "
    "Avoid special Markdown characters like unmatched underscores or asterisks "
    "that could break Telegram formatting."
)


def _analyze_photo(photo_bytes, prompt, api_key, primary_model):
    payload = {
        "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [
            {"text": prompt},
            {"inlineData": {
                "mimeType": "image/jpeg",
                "data": base64.b64encode(photo_bytes).decode("ascii"),
            }},
        ]}],
        "generationConfig": {"maxOutputTokens": 700},
    }
    models = [primary_model] if primary_model == _DEFAULT_MODEL else [primary_model, _DEFAULT_MODEL]
    for model in models:
        response = requests.post(
            f"{_API}/{quote(model, safe='')}:generateContent",
            headers={"x-goog-api-key": api_key},
            json=payload,
            timeout=(5, 25),
        )
        if response.status_code == 404 and model != _DEFAULT_MODEL:
            logger.warning("Vision: configured Gemini model not found; trying default model")
            continue
        response.raise_for_status()
        candidates = response.json().get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Download a Telegram photo and ask Gemini to analyze it."""
    message = update.message
    if not message or not message.photo:
        return

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("Vision disabled: GEMINI_API_KEY is missing")
        await message.reply_text("❌ Chart analysis is not configured on this bot.")
        return

    await message.reply_text("🗡️ *Inspecting chart scroll...*", parse_mode="Markdown")
    try:
        tg_file = await context.bot.get_file(message.photo[-1].file_id)
        photo_bytes = await tg_file.download_as_bytearray()
    except Exception as exc:
        # Avoid logging Telegram file URLs, which can contain the bot token.
        logger.warning("Vision Telegram photo download failed (%s)", type(exc).__name__)
        await message.reply_text("❌ Couldn't download the photo from Telegram. Please resend it.")
        return

    model = os.getenv("GEMINI_MODEL", "").strip().removeprefix("models/") or _DEFAULT_MODEL
    prompt = message.caption or "Analyze this chart setup for me, Ronin."
    try:
        analysis = await asyncio.to_thread(_analyze_photo, photo_bytes, prompt, api_key, model)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        logger.warning("Vision Gemini request failed (HTTP %s)", status)
        if status == 404:
            await message.reply_text("❌ Gemini couldn't find the chart-analysis model (HTTP 404).")
        else:
            await message.reply_text("❌ Gemini couldn't analyze the chart right now.")
        return
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Vision Gemini request failed (%s)", type(exc).__name__)
        await message.reply_text("❌ Gemini couldn't analyze the chart right now.")
        return

    if not analysis:
        await message.reply_text("❌ Gemini returned no chart analysis. Try a clearer screenshot.")
        return
    reply = f"🗡️ Lil Ronin Vision Analysis:\n\n{analysis}"
    await message.reply_text(reply if len(reply) <= 3800 else reply[:3799] + "…")


def register_vision_handler(application):
    """Register the Telegram photo handler."""
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))

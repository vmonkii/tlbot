import asyncio
import base64
import logging
import os
import time
from typing import Optional
from urllib.parse import quote

import requests
from bot import file_push, llm
from telegram import Update
from telegram.ext import ContextTypes, MessageHandler, filters

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = llm.GEMINI[0]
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
    models = list(dict.fromkeys([primary_model, *llm.gemini_models()]))
    for model in models:
        response = requests.post(
            f"{_API}/{quote(model, safe='')}:generateContent",
            headers={"x-goog-api-key": api_key},
            json=payload,
            timeout=(5, 25),
        )
        if response.status_code in (404, 429, 500, 503) and model != models[-1]:
            logger.warning("Vision: Gemini model unavailable; trying the next one")
            continue
        response.raise_for_status()
        candidates = response.json().get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


def _analyze_fallback(photo_bytes, prompt):
    """Free OpenAI-style vision models, used when Gemini is missing or out of quota."""
    image = "data:image/jpeg;base64," + base64.b64encode(photo_bytes).decode("ascii")
    for url, env, model in (
        ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY", "mistral-small-latest"),
        ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY", "openrouter/free"),
    ):
        key = os.getenv(env, "").strip()
        if not key:
            continue
        try:
            r = requests.post(url, headers={"Authorization": f"Bearer {key}"}, timeout=(5, 40), json={
                "model": model, "max_tokens": 1200, "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": [{"type": "text", "text": prompt},
                                                 {"type": "image_url", "image_url": {"url": image}}]}]})
            r.raise_for_status()
            text = (r.json()["choices"][0]["message"].get("content") or "").strip()
            if text:
                return text
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            logger.warning("Vision fallback failed (%s)", type(exc).__name__)
    return ""


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Download a Telegram photo and ask Gemini to analyze it."""
    message = update.message
    if not message or not message.photo:
        return

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not any(os.getenv(k, "").strip() for k in ("GEMINI_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY")):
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

    model = llm.gemini_models()[0]
    prompt = message.caption or "Analyze this chart setup for me, Ronin."
    store = context.bot_data.get("ronin_store")
    try:  # read-only trading context so the read matches what the bot is set to trade
        config = store.get_user_config(update.effective_user.id) if store else None
        if config:
            prompt += (f"\n\nMy bot is set to symbol {config.strategy.symbol}, "
                       f"strategy {config.strategy.strategy_mode}. If the chart shows another market, say so.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vision context unavailable (%s)", type(exc).__name__)

    analysis = ""
    if api_key:
        try:
            analysis = await asyncio.to_thread(_analyze_photo, photo_bytes, prompt, api_key, model)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Vision Gemini request failed (%s)", type(exc).__name__)
    if not analysis:
        analysis = await asyncio.to_thread(_analyze_fallback, photo_bytes, prompt)

    if not analysis:
        await message.reply_text("❌ No vision model could read it right now. Try again or send a clearer screenshot.")
        return
    if file_push.is_authorized(update):  # lets /ask follow up on the chart; counts as untrusted data
        context.user_data["ronin_doc"] = {"name": "chart analysis", "text": analysis[:4000], "ts": time.time()}
    reply = f"🗡️ Lil Ronin Vision Analysis:\n\n{analysis}"
    await message.reply_text(reply if len(reply) <= 3800 else reply[:3799] + "…")


def register_vision_handler(application, store=None):
    """Register the Telegram photo handler."""
    application.bot_data["ronin_store"] = store
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))


DEFAULT_CHART_PROMPT = (
    "Analyze this trading chart or image in detail. Identify market structure, trend direction, "
    "key support/resistance levels, liquidity sweeps, order blocks, and actionable trade setups."
)


async def analyze_image_bytes(
    image_bytes: bytes,
    prompt: Optional[str] = None,
    mime_type: str = "image/jpeg",
) -> str:
    b64 = base64.b64encode(image_bytes).decode("utf-8")
    data_url = f"data:{mime_type};base64,{b64}"
    text_prompt = prompt.strip() if prompt and prompt.strip() else DEFAULT_CHART_PROMPT
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text_prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    return await llm.chat_completion(
        messages=messages,
        task="vision",
        temperature=0.2,
        max_tokens=4096,
    )


async def analyze_image_url(image_url: str, prompt: Optional[str] = None) -> str:
    text_prompt = prompt.strip() if prompt and prompt.strip() else DEFAULT_CHART_PROMPT
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text_prompt},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        }
    ]
    return await llm.chat_completion(
        messages=messages,
        task="vision",
        temperature=0.2,
        max_tokens=4096,
    )

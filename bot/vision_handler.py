import os
import base64
import logging
from telegram import Update
from telegram.ext import ContextTypes, MessageHandler, filters
from openai import OpenAI

logger = logging.getLogger(__name__)

# Uses your existing GEMINI_API_KEY via Gemini's OpenAI-compatible endpoint
client = OpenAI(
    api_key=os.environ.get("GEMINI_API_KEY"),
    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Downloads a Telegram photo and sends it to Gemini Vision for chart analysis."""
    if not update.message or not update.message.photo:
        return

    try:
        await update.message.reply_text("🗡️ *Inspecting chart scroll...*", parse_mode="Markdown")

        # Get highest-resolution photo and download bytes natively
        photo = update.message.photo[-1]
        tg_file = await context.bot.get_file(photo.file_id)
        photo_bytes = await tg_file.download_as_bytearray()

        base64_image = base64.b64encode(photo_bytes).decode("utf-8")
        user_prompt = update.message.caption or "Analyze this chart setup for me, Ronin."

        completion = client.chat.completions.create(
            model="gemini-2.5-flash",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are Lil Ronin, a sharp, disciplined samurai trading advisor. "
                        "Analyze the provided trading chart image, identify key support/resistance levels, "
                        "trend structure, and setup potential, and reply with concise samurai wisdom. "
                        "Avoid special Markdown characters like unmatched underscores or asterisks that could break Telegram formatting."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"},
                        },
                    ],
                },
            ],
            max_tokens=700,
        )

        analysis = completion.choices[0].message.content
        await update.message.reply_text(f"🗡️ Lil Ronin Vision Analysis:\n\n{analysis}")

    except Exception as e:
        logger.error(f"Vision handler error: {e}")
        await update.message.reply_text(f"❌ Error processing chart image: {str(e)}")


def register_vision_handler(application):
    """Registers the photo handler to the Telegram application."""
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))

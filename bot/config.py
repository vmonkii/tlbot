from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class AppConfig:
    telegram_bot_token: str
    encryption_key: str
    storage_path: str


def load_config() -> AppConfig:
    load_dotenv()

    telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    encryption_key = os.getenv("CREDENTIAL_ENCRYPTION_KEY", "").strip()
    storage_path = os.getenv("STORAGE_PATH", "./data/bot.db").strip()

    if not telegram_bot_token:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN in environment.")
    if not encryption_key:
        raise ValueError("Missing CREDENTIAL_ENCRYPTION_KEY in environment.")

    return AppConfig(
        telegram_bot_token=telegram_bot_token,
        encryption_key=encryption_key,
        storage_path=storage_path,
    )

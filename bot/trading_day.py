"""Broker trading day: rolls over at 3:00 PM MST (22:00 UTC).

MST is UTC-7 all year (Arizona has no daylight saving), so the TradeLocker day
boundary is a fixed UTC hour. Every "today" figure (closed positions, daily
PnL, trade counters) uses this boundary to match the broker app.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

RESET_UTC_HOUR = 22          # 15:00 MST (UTC-7)
DAY_SECONDS = 86_400
RESET_TEXT = "15:00 MST"


def _timestamp(now: float | int | datetime | None = None) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    return float(now)


def day_index(now: float | int | datetime | None = None) -> int:
    """Trading-day number; changes at 22:00 UTC (3:00 PM MST)."""
    return int((_timestamp(now) - RESET_UTC_HOUR * 3600) // DAY_SECONDS)


def day_start_ts(now: float | int | datetime | None = None) -> float:
    """Epoch seconds of the current trading day's start (22:00 UTC)."""
    return day_index(now) * DAY_SECONDS + RESET_UTC_HOUR * 3600


def day_start_ms(now: float | int | datetime | None = None) -> int:
    """Epoch milliseconds of the current trading day's start (22:00 UTC)."""
    return int(day_start_ts(now) * 1000)


def day_id(now: float | int | datetime | None = None) -> str:
    """Calendar date (UTC) of the current trading day's start."""
    return datetime.fromtimestamp(day_start_ts(now), timezone.utc).strftime("%Y-%m-%d")


def next_reset_ts(now: float | int | datetime | None = None) -> float:
    """Epoch seconds of the next day rollover (22:00 UTC)."""
    return day_start_ts(now) + DAY_SECONDS


def reset_label(zone: Any = None) -> str:
    """Next rollover clock time in `zone`; default is 15:00 MST."""
    if zone is None:
        return RESET_TEXT
    reset = datetime.fromtimestamp(next_reset_ts(), timezone.utc).astimezone(zone)
    return reset.strftime("%H:%M ") + (reset.tzname() or "local")

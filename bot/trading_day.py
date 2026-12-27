"""Broker trading day: rolls over at 5:00 PM New York (the TradeLocker app "Today" reset).

The app resets its Closed Positions "Today" view at 5:00 PM New York time:
22:00 UTC in winter (EST) and 21:00 UTC in summer (EDT). Every "today"
figure (closed positions, daily PnL, trade counters) uses this boundary.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

RESET_HOUR = 17           # 5:00 PM in New York
RESET_MINUTE = 0
DAY_SECONDS = 86_400
RESET_TEXT = "15:00 MST"  # winter label in the host zone (Arizona, UTC-7 all year)

try:
    BROKER_TZ: Any = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - no tz database: fall back to EST
    BROKER_TZ = timezone(timedelta(hours=-5))

try:
    _HOST_TZ: Any = ZoneInfo("America/Phoenix")
except Exception:  # noqa: BLE001
    _HOST_TZ = timezone(timedelta(hours=-7))


def _timestamp(now: float | int | datetime | None = None) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    return float(now)


def _start_for_date(day: datetime.date) -> float:
    local = datetime.combine(day, time(RESET_HOUR, RESET_MINUTE), tzinfo=BROKER_TZ)
    return local.timestamp()


def day_start_ts(now: float | int | datetime | None = None, *, days_back: int = 0) -> float:
    """Epoch seconds of the current trading day's start (5:00 PM New York)."""
    ts = _timestamp(now)
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(BROKER_TZ)
    day = local.date()
    start = _start_for_date(day)
    if start > ts:
        day = day - timedelta(days=1)
        start = _start_for_date(day)
    if days_back:
        start = _start_for_date(day - timedelta(days=int(days_back)))
    return start


def day_index(now: float | int | datetime | None = None) -> int:
    """Trading-day number; changes at 5:00 PM New York."""
    return int(day_start_ts(now) // DAY_SECONDS)


def day_start_ms(now: float | int | datetime | None = None) -> int:
    """Epoch milliseconds of the current trading day's start (5:00 PM New York)."""
    return int(round(day_start_ts(now) * 1000))


def day_id(now: float | int | datetime | None = None) -> str:
    """Calendar date (UTC) of the current trading day's start."""
    return datetime.fromtimestamp(day_start_ts(now), timezone.utc).strftime("%Y-%m-%d")


def next_reset_ts(now: float | int | datetime | None = None) -> float:
    """Epoch seconds of the next day rollover (5:00 PM New York)."""
    start = day_start_ts(now)
    local_day = datetime.fromtimestamp(start, timezone.utc).astimezone(BROKER_TZ).date()
    return _start_for_date(local_day + timedelta(days=1))


def reset_label(zone: Any = None) -> str:
    """Next rollover clock time in `zone`; default is the host (MST) label."""
    if zone is None:
        reset = datetime.fromtimestamp(next_reset_ts(), timezone.utc).astimezone(_HOST_TZ)
        return reset.strftime("%H:%M ") + "MST"
    reset = datetime.fromtimestamp(next_reset_ts(), timezone.utc).astimezone(zone)
    return reset.strftime("%H:%M ") + (reset.tzname() or "local")

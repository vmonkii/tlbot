"""Memory helpers for small web containers (Render/Fly 256-512 MB).

A chart browser (Playwright + Chromium) can use more memory than the bot
itself. Check the free memory before a browser starts so the service stays
below its container limit.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("memory")
_MB = 1024 * 1024
DEFAULT_BROWSER_MIN_FREE_MB = 480.0


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _limit_from_text(raw: str) -> int:
    text = (raw or "").strip()
    if not text or text.lower() == "max":
        return 0
    try:
        value = int(text)
    except ValueError:
        return 0
    if value <= 0 or value >= (1 << 60):
        return 0
    return value


def memory_limit_bytes() -> int:
    """Container memory limit from cgroup (v2 or v1), or 0 when unknown."""
    override = os.getenv("MEMORY_LIMIT_MB", "").strip()
    if override:
        try:
            value = float(override)
            if value > 0:
                return int(value * _MB)
        except ValueError:
            pass
    for path in ("/sys/fs/cgroup/memory.max",
                 "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        value = _limit_from_text(_read_text(path))
        if value:
            return value
    return 0


def rss_bytes() -> int:
    for line in _read_text("/proc/self/status").splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return 0
    return 0


def mem_available_bytes() -> int:
    for line in _read_text("/proc/meminfo").splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return 0
    return 0


def headroom_bytes() -> int:
    """Free memory for this process before the container limit is reached."""
    limit = memory_limit_bytes()
    if limit:
        used = rss_bytes()
        if used <= 0:
            return 0
        return max(0, limit - used)
    return mem_available_bytes()


def browser_min_free_mb() -> float:
    raw = os.getenv("BROWSER_MIN_FREE_MB", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return DEFAULT_BROWSER_MIN_FREE_MB


def browser_block_reason() -> str:
    """Empty text when a browser is safe to start, else the reason it is blocked."""
    if os.getenv("CHART_BROWSER", "").strip().lower() in {"0", "off", "false", "no"}:
        return "browser is off (CHART_BROWSER=0)"
    need = browser_min_free_mb()
    free = headroom_bytes()
    if free <= 0:
        return ""          # unknown platform: keep the normal browser path
    if free >= need * _MB:
        return ""
    return f"only {free / _MB:.0f} MB memory free (need {need:.0f} MB for a browser)"


def browser_allowed() -> bool:
    return not browser_block_reason()


def status_text() -> str:
    parts = [f"RSS {rss_bytes() / _MB:.0f} MB"]
    limit = memory_limit_bytes()
    free = headroom_bytes()
    if limit:
        parts.append(f"limit {limit / _MB:.0f} MB")
    if free:
        parts.append(f"headroom {free / _MB:.0f} MB")
    return ", ".join(parts)


def log_status(tag: str = "memory") -> None:
    log.info("%s: %s", tag, status_text())

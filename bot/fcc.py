"""Free Claude Code (FCC) gateway adapter.

FCC (https://github.com/Alishahryar1/free-claude-code) is a local proxy that
routes coding agents and API clients to many AI providers (NVIDIA NIM,
OpenRouter, Groq, Gemini, Cloudflare, ...) with automatic fallback.

When ``FCC_BASE_URL`` (or ``FREE_CLAUDE_CODE_URL``) is set, tlbot tries the FCC
OpenAI-compatible endpoint first, so the Quant Desk roles, Ultron, Partner and
the code agent all use it. Without it, tlbot falls back to the direct provider
keys (Gemini, NVIDIA, Groq, Cloudflare, OpenRouter, ...).
"""
from __future__ import annotations

import os

DEFAULT_MODEL = "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"


def base_url() -> str:
    """Return the FCC server origin, e.g. ``http://127.0.0.1:8082``."""
    raw = (os.getenv("FCC_BASE_URL") or os.getenv("FREE_CLAUDE_CODE_URL") or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.endswith("/v1"):
        raw = raw[:-3]
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    return raw


def enabled() -> bool:
    return bool(base_url())


def chat_url() -> str:
    """OpenAI-compatible chat completions URL on the FCC server."""
    base = base_url()
    return f"{base}/v1/chat/completions" if base else ""


def api_key() -> str:
    """Optional bearer token when Proxy Authentication is on in FCC Admin."""
    return (os.getenv("FCC_API_KEY") or "").strip()


def models() -> list[str]:
    raw = (os.getenv("FCC_MODELS") or os.getenv("FCC_MODEL") or "").strip()
    chosen = [m.strip() for m in raw.split(",") if m.strip()]
    return list(dict.fromkeys([*chosen, DEFAULT_MODEL]))

"""Nova Prime bridge provider (OpenAI-compatible), like fcc.py.

The built-in Nova AI URL is ``http://127.0.0.1:8790`` (Nova's PC bridge:
``python -m nova.openai_bridge`` in the Nova folder). Override it with an env
variable when the bot runs on a host (Render/Fly) that must reach the PC through
a public tunnel:

    NOVA_AI_URL=https://your-nova-tunnel.example.com        (alias: NOVA_BRIDGE_URL; built-in: http://127.0.0.1:8790)
    NOVA_BRIDGE_TOKEN=<same token as Nova/data/openai_bridge.json>   (optional if the bridge has no auth)
    NOVA_MODEL=nova-prime                                    (optional)

Set NOVA_BRIDGE_URL=off (or none) to turn the Nova bridge off. Every AI call tries
Nova FIRST. Smart/deep calls use `nova-deep` (deep thinking) before `nova-prime`.
If Nova is offline or returns an error, llm.py falls back to Free Claude Code
(FCC), then the cloud provider keys. Nothing breaks when the bridge is offline.
"""
from __future__ import annotations

import os
import time
import urllib.request

DEFAULT_MODELS = ["nova-prime", "nova-deep", "nova-fast"]
DEFAULT_URL = "http://127.0.0.1:8790"
_OFF_VALUES = {"off", "none", "disabled", "0", "false", "no"}


def base_url() -> str:
    """Return the Nova AI bridge origin (built-in: ``http://127.0.0.1:8790``)."""
    env_raw = (os.getenv("NOVA_BRIDGE_URL") or os.getenv("NOVA_AI_URL") or
               os.getenv("NOVA_URL") or os.getenv("NOVA_BASE_URL") or "").strip()
    if env_raw.lower() in _OFF_VALUES:
        return ""
    raw = (env_raw or DEFAULT_URL).rstrip("/")
    if raw.endswith("/v1"):
        raw = raw[:-3]
    if raw.endswith("/chat/completions"):
        raw = raw[: -len("/chat/completions")]
        if raw.endswith("/v1"):
            raw = raw[:-3]
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    return raw


def enabled() -> bool:
    return bool(base_url())


def chat_url() -> str:
    base = base_url()
    return f"{base}/v1/chat/completions" if base else ""


def models_url() -> str:
    base = base_url()
    return f"{base}/v1/models" if base else ""


def api_key() -> str:
    return (os.getenv("NOVA_API_KEY") or os.getenv("NOVA_BRIDGE_TOKEN") or os.getenv("NOVA_AI_KEY") or "").strip()


def models() -> list[str]:
    raw = (os.getenv("NOVA_MODELS") or os.getenv("NOVA_MODEL") or "").strip()
    chosen = [m.strip() for m in raw.split(",") if m.strip()]
    return list(dict.fromkeys([*chosen, *DEFAULT_MODELS]))


def health(timeout: float = 2.0) -> dict:
    """Quick reachability check for status cards. Never raises. Not for every page poll."""
    if not enabled():
        return {"configured": False, "reachable": False, "url": "", "detail": "Nova bridge is off"}
    headers = {"User-Agent": "tlbot-nova"}
    if api_key():
        headers["Authorization"] = "Bearer " + api_key()
    t0 = time.time()
    try:
        req = urllib.request.Request(models_url(), headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(256)
        return {"configured": True, "reachable": True, "url": base_url(),
                "ms": int((time.time() - t0) * 1000), "detail": "Nova bridge online"}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "reachable": False, "url": base_url(), "detail": type(exc).__name__}

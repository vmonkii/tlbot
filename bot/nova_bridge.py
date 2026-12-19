"""Nova Prime bridge provider (OpenAI-compatible), like fcc.py.

Point tlbot at Nova running on your PC (or a tunnel to it) with:

    NOVA_BRIDGE_URL=https://your-nova-tunnel.example.com   (or http://127.0.0.1:8790)
    NOVA_BRIDGE_TOKEN=<same token you set on the Nova bridge>   (optional if no auth)
    NOVA_MODEL=nova-prime                                    (optional)

When NOVA_BRIDGE_URL is set, every AI call tries Nova FIRST. Smart/deep calls use
`nova-deep` (deep thinking) before `nova-prime`. If Nova is offline or returns an
error, llm.py falls back to Free Claude Code (FCC), then the cloud provider keys.
Nothing breaks when the bridge is not configured.
"""
from __future__ import annotations

import os
import time
import urllib.request

DEFAULT_MODELS = ["nova-prime", "nova-deep", "nova-fast"]


def base_url() -> str:
    """Return the Nova bridge origin, e.g. ``http://127.0.0.1:8790``."""
    raw = (os.getenv("NOVA_BRIDGE_URL") or os.getenv("NOVA_URL") or os.getenv("NOVA_BASE_URL") or "").strip().rstrip("/")
    if not raw:
        return ""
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
    return (os.getenv("NOVA_API_KEY") or os.getenv("NOVA_BRIDGE_TOKEN") or "").strip()


def models() -> list[str]:
    raw = (os.getenv("NOVA_MODELS") or os.getenv("NOVA_MODEL") or "").strip()
    chosen = [m.strip() for m in raw.split(",") if m.strip()]
    return list(dict.fromkeys([*chosen, *DEFAULT_MODELS]))


def health(timeout: float = 2.0) -> dict:
    """Quick reachability check for status cards. Never raises. Not for every page poll."""
    if not enabled():
        return {"configured": False, "reachable": False, "detail": "NOVA_BRIDGE_URL not set"}
    headers = {"User-Agent": "tlbot-nova"}
    if api_key():
        headers["Authorization"] = "Bearer " + api_key()
    t0 = time.time()
    try:
        req = urllib.request.Request(models_url(), headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(256)
        return {"configured": True, "reachable": True, "ms": int((time.time() - t0) * 1000), "detail": "Nova bridge online"}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "reachable": False, "detail": type(exc).__name__}

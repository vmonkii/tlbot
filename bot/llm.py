"""One model chain for the whole bot: Gemini → abliterated (Featherless) → NVIDIA → Groq → Cloudflare → OpenRouter → Hugging Face.

A model that fails is rested for a while and the next one is tried. Providers without a key are skipped.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

import httpx

from bot import websearch

log = logging.getLogger(__name__)

GEMINI = ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
PAID_GEMINI = ["gemini-4-argon"]  # no free tier: only used with GEMINI_PAID=1
OPENAI_PROVIDERS = [
    # name, url, key env vars, override env var, default models
    ("featherless", "https://api.featherless.ai/v1/chat/completions", ("FEATHERLESS_API_KEY",), "FEATHERLESS_MODELS",
     ["huihui-ai/Huihui-Qwen3.8-27B-abliterated", "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated"]),
    ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions", ("NVIDIA_API_KEY",), "NVIDIA_MODELS",
     ["z-ai/glm-5.3-flash", "nvidia/nemotron-3-ultra-550b-a55b", "deepseek-ai/deepseek-v4.1-flash"]),
    ("groq", "https://api.groq.com/openai/v1/chat/completions", ("GROQ_API_KEY",), "GROQ_MODELS",
     ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]),
    ("cloudflare", "https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions",
     ("CLOUDFLARE_API_TOKEN",), "CLOUDFLARE_MODELS", ["@cf/openai/gpt-oss-120b", "@cf/qwen/qwen3.8-27b"]),
    ("openrouter", "https://openrouter.ai/api/v1/chat/completions", ("OPENROUTER_API_KEY",), "OPENROUTER_MODEL",
     ["nvidia/nemotron-3-ultra-550b-a55b:free", "qwen/qwen3.8-27b:free", "openrouter/free"]),
    ("mistral", "https://api.mistral.ai/v1/chat/completions", ("MISTRAL_API_KEY",), "MISTRAL_MODELS",
     ["mistral-large-latest", "mistral-small-latest"]),
    ("zai", "https://api.z.ai/api/paas/v4/chat/completions", ("ZAI_API_KEY",), "ZAI_MODELS",
     ["glm-4.7-flash", "glm-4.5-flash"]),
    ("cohere", "https://api.cohere.ai/compatibility/v1/chat/completions", ("COHERE_API_KEY",), "COHERE_MODELS",
     ["command-a-03-2025"]),
    ("huggingface", "https://router.huggingface.co/v1/chat/completions", ("HF_TOKEN", "HUGGINGFACE_API_KEY"), "HF_MODELS",
     ["openai/gpt-oss-120b"]),
    ("deepseek", "https://api.deepseek.com/v1/chat/completions", ("DEEPSEEK_API_KEY",), "DEEPSEEK_MODELS",
     ["deepseek-chat", "deepseek-reasoner"]),
    ("openai", "https://api.openai.com/v1/chat/completions", ("OPENAI_API_KEY",), "OPENAI_MODELS",
     ["gpt-4o-mini", "gpt-4.1-mini"]),
    ("together", "https://api.together.xyz/v1/chat/completions", ("TOGETHER_API_KEY",), "TOGETHER_MODELS",
     ["meta-llama/Llama-3.3-70B-Instruct-Turbo", "Qwen/Qwen2.5-72B-Instruct-Turbo"]),
]
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_DEFAULT = ["claude-sonnet-4-5", "claude-haiku-4-5"]
PROVIDER_KEY_NAMES = (
    "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "GROQ_API_KEY",
    "OPENROUTER_API_KEY", "FEATHERLESS_API_KEY", "NVIDIA_API_KEY", "MISTRAL_API_KEY",
    "TOGETHER_API_KEY", "ZAI_API_KEY", "COHERE_API_KEY", "HF_TOKEN", "HUGGINGFACE_API_KEY",
    "CLOUDFLARE_API_TOKEN", "OLLAMA_BASE_URL",
)
DEADLINE = 150  # seconds for one question, all providers together

_DEAD: dict[str, float] = {}
_COOLDOWNS: dict[str, float] = {}
last_model = ""  # who answered last
last_web = False  # did the last answer use web content


def needs_tap() -> bool:
    """Commands from an abliterated or local model, or from an answer that read the web, ask first."""
    return last_web or "abliterated" in last_model.lower() or last_model.startswith("local:")


def _new_enough(model: str) -> bool:
    m = re.match(r"gemini-(\d+(?:\.\d+)?)", model)
    return bool(m) and float(m.group(1)) >= 3.5


def gemini_models(tier: str = "fast") -> list[str]:
    """Env overrides first, but anything older than 3.5 is ignored (old GEMINI_MODEL values in Render)."""
    names = ("ULTRON_SMART_MODEL",) if tier == "smart" else ()
    env = [os.getenv(n, "").strip().removeprefix("models/") for n in (*names, "ULTRON_MODEL", "GEMINI_MODEL")]
    paid = PAID_GEMINI if tier == "smart" and os.getenv("GEMINI_PAID", "").strip() == "1" else []
    return list(dict.fromkeys([*paid, *(m for m in env if _new_enough(m)), *GEMINI]))


def anthropic_models() -> list[str]:
    env = [m.strip() for m in os.getenv("ANTHROPIC_MODELS", "").split(",") if m.strip()]
    return list(dict.fromkeys([*env, *ANTHROPIC_DEFAULT]))


def ollama_models() -> list[str]:
    env = [m.strip() for m in os.getenv("OLLAMA_MODELS", "").split(",") if m.strip()]
    return list(dict.fromkeys([os.getenv("OLLAMA_MODEL", "").strip() or "llama3.1", *env]))


def provider_status() -> list[dict[str, Any]]:
    """Health of every provider for the Mainframe / /ultron card. Never raises."""
    out: list[dict[str, Any]] = []
    try:
        g_models = gemini_models("fast")
        g_keys = [*g_models, *(f"gemini:{m}" for m in g_models)]
        out.append({
            "name": "gemini", "configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
            "models": g_models,
            "cooldown_until": max([_COOLDOWNS.get(k, 0.0) for k in g_keys] + [0.0]),
            "dead_until": max([_DEAD.get(k, 0.0) for k in g_keys] + [0.0]),
        })
        for name, url, key_envs, override, defaults in OPENAI_PROVIDERS:
            key = next((os.getenv(e, "").strip() for e in key_envs if os.getenv(e, "").strip()), "")
            chosen = [m.strip() for m in os.getenv(override, "").split(",") if m.strip()]
            models = list(dict.fromkeys(chosen + defaults))
            keys = [f"{name}:{m}" for m in models]
            ok = bool(key)
            if "{CLOUDFLARE_ACCOUNT_ID}" in url:
                ok = ok and bool(os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip())
            out.append({"name": name, "configured": ok, "models": models,
                        "cooldown_until": max([_COOLDOWNS.get(k, 0.0) for k in keys] + [0.0]),
                        "dead_until": max([_DEAD.get(k, 0.0) for k in keys] + [0.0])})
        a_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        a_models = anthropic_models()
        a_keys = [f"anthropic:{m}" for m in a_models]
        out.append({"name": "anthropic", "configured": bool(a_key), "models": a_models,
                    "cooldown_until": max([_COOLDOWNS.get(k, 0.0) for k in a_keys] + [0.0]),
                    "dead_until": max([_DEAD.get(k, 0.0) for k in a_keys] + [0.0])})
        o_models = ollama_models()
        o_keys = [f"ollama:{m}" for m in o_models]
        o_ok = bool(os.getenv("OLLAMA_BASE_URL", "").strip() or os.getenv("OLLAMA_MODEL", "").strip())
        out.append({"name": "ollama", "configured": o_ok, "models": o_models,
                    "cooldown_until": max([_COOLDOWNS.get(k, 0.0) for k in o_keys] + [0.0]),
                    "dead_until": max([_DEAD.get(k, 0.0) for k in o_keys] + [0.0])})
    except Exception:  # noqa: BLE001 - status must never crash a caller
        log.debug("provider_status failed", exc_info=True)
    return out


def available_providers() -> list[str]:
    return [p["name"] for p in provider_status() if p.get("configured")]


def is_on_cooldown(key: str) -> bool:
    return _COOLDOWNS.get(key, 0.0) > time.time()


def set_cooldown(key: str, seconds: int) -> None:
    _COOLDOWNS[key] = time.time() + seconds


def get_cascade_tiers(task: str = "chat") -> list[dict[str, Any]]:
    g_models = gemini_models("smart" if task in ("coding", "vision") else "fast")
    return [
        {
            "name": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "env_key": "OPENROUTER_API_KEY",
            "models": ["nvidia/nemotron-3-ultra-550b-a55b:free", "qwen/qwen3.8-27b:free", "openrouter/free"],
        },
        {
            "name": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "env_key": "GEMINI_API_KEY",
            "models": g_models,
        },
        {
            "name": "groq",
            "base_url": "https://api.groq.com/openai/v1",
            "env_key": "GROQ_API_KEY",
            "models": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        },
        {
            "name": "featherless",
            "base_url": "https://api.featherless.ai/v1",
            "env_key": "FEATHERLESS_API_KEY",
            "models": ["huihui-ai/Huihui-Qwen3.8-27B-abliterated", "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated"],
        },
        {
            "name": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "env_key": "NVIDIA_API_KEY",
            "models": ["z-ai/glm-5.3-flash", "nvidia/nemotron-3-ultra-550b-a55b", "deepseek-ai/deepseek-v4.1-flash"],
        },
    ]


async def chat_completion(
    messages: List[Dict[str, Any]],
    task: str = "chat",
    temperature: float = 0.2,
    max_tokens: int = 8192,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> str:
    tiers = get_cascade_tiers(task)
    errors = []
    if not any(os.getenv(t["env_key"], "").strip() for t in tiers):
        raise RuntimeError(
            "No AI provider key is configured. Set one of: " + ", ".join(PROVIDER_KEY_NAMES)
        )
    async with httpx.AsyncClient(timeout=90.0) as client:
        for tier in tiers:
            api_key = os.getenv(tier["env_key"], "").strip()
            if not api_key:
                continue
            url = f"{tier['base_url'].rstrip('/')}/chat/completions"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            if "openrouter.ai" in url:
                headers["HTTP-Referer"] = "https://github.com/vmonkii/tlbot"
                headers["X-Title"] = "tlbot"
            for model in tier["models"]:
                cache_key = f"{tier['name']}:{model}"
                if is_on_cooldown(cache_key):
                    continue
                payload: Dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if tools:
                    payload["tools"] = tools
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code == 200:
                        data = resp.json()
                        if inspect.isawaitable(data):  # supports AsyncMock responses in tests
                            data = await data
                        choice = data.get("choices", [{}])[0]
                        msg = choice.get("message", {})
                        content = msg.get("content") or ""
                        if content.strip():
                            return content.strip()
                    elif resp.status_code == 429:
                        set_cooldown(cache_key, 60)
                        errors.append(f"{cache_key}: 429 rate limit")
                    elif resp.status_code == 404:
                        set_cooldown(cache_key, 600)
                        errors.append(f"{cache_key}: 404 not found")
                    else:
                        set_cooldown(cache_key, 30)
                        errors.append(f"{cache_key}: HTTP {resp.status_code}")
                except Exception as e:
                    set_cooldown(cache_key, 30)
                    errors.append(f"{cache_key}: {e}")
    raise RuntimeError("All LLM providers failed: " + " | ".join(errors))


def _post(url: str, headers: dict, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _gemini(model, key, system, contents, temperature, max_tokens, json_mode, search, tier, timeout):
    gen = {"temperature": temperature, "maxOutputTokens": max(max_tokens, 4096),
           "thinkingConfig": {"thinkingLevel": "high" if tier == "smart" else "low"}}
    if json_mode:
        gen["responseMimeType"] = "application/json"
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents, "generationConfig": gen}
    if search and not json_mode:
        body["tools"] = [{"google_search": {}}]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        data = _post(url, {"x-goog-api-key": key}, body, timeout)
    except urllib.error.HTTPError as he:
        if he.code not in (400, 429) or not ("tools" in body or he.code == 400):
            raise
        body.pop("tools", None)
        gen.pop("thinkingConfig", None)
        data = _post(url, {"x-goog-api-key": key}, body, timeout)
    cand = (data.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
    sources = [(w.get("title") or w["uri"], w["uri"])
               for w in (c.get("web") or {} for c in (cand.get("groundingMetadata") or {}).get("groundingChunks", []))
               if w.get("uri")]
    return text.strip(), sources


def _anthropic(key, model, system, contents, temperature, max_tokens, timeout):
    msgs = []
    for c in contents:
        role = "assistant" if c.get("role") == "model" else "user"
        text = "".join(p.get("text", "") for p in c.get("parts", []))
        if text:
            msgs.append({"role": role, "content": text})
    if not msgs:
        msgs = [{"role": "user", "content": ""}]
    body = {
        "model": model,
        "system": system,
        "messages": msgs,
        "max_tokens": max(256, min(int(max_tokens), 8192)),
        "temperature": max(0.0, min(float(temperature), 1.0)),
    }
    data = _post(ANTHROPIC_URL, {"x-api-key": key, "anthropic-version": "2023-06-01",
                                 "User-Agent": "lil-ronin"}, body, timeout)
    parts = data.get("content") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
    return text.strip(), []


def _openai(url, key, model, system, contents, temperature, max_tokens, timeout):
    msgs = [{"role": "system", "content": system}]
    for c in contents:
        msgs.append({"role": "assistant" if c.get("role") == "model" else "user",
                     "content": "".join(p.get("text", "") for p in c.get("parts", []))})
    data = _post(url, {"Authorization": f"Bearer {key}", "User-Agent": "lil-ronin"},
                 {"model": model, "messages": msgs, "temperature": temperature,
                  "max_tokens": max(max_tokens, 2048)}, timeout)
    text = (data["choices"][0]["message"].get("content") or "")
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip(), []


def _chain(system, contents, temperature, max_tokens, json_mode, search, tier, timeout, with_web):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if key:
        for m in gemini_models(tier):
            yield f"gemini:{m}", lambda t, m=m: _gemini(m, key, system, contents, temperature, max_tokens,
                                                    json_mode, search, tier, t)
    akey = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if akey:
        for m in anthropic_models():
            yield f"anthropic:{m}", lambda t, m=m: _anthropic(akey, m, system, contents, temperature,
                                                               max_tokens, t)
    for name, url, key_envs, override, defaults in OPENAI_PROVIDERS:
        pkey = next((os.getenv(e, "").strip() for e in key_envs if os.getenv(e, "").strip()), "")
        if not pkey:
            continue
        if "{CLOUDFLARE_ACCOUNT_ID}" in url:
            account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
            if not account:
                continue
            url = url.replace("{CLOUDFLARE_ACCOUNT_ID}", account)
        chosen = [m.strip() for m in os.getenv(override, "").split(",") if m.strip()]
        for m in dict.fromkeys(chosen + defaults):
            yield f"{name}:{m}", lambda t, u=url, k=pkey, m=m: _openai(u, k, m, system, with_web(),
                                                                      temperature, max_tokens, t)
    if os.getenv("OLLAMA_BASE_URL", "").strip() or os.getenv("OLLAMA_MODEL", "").strip():
        o_base = (os.getenv("OLLAMA_BASE_URL", "").strip() or "http://localhost:11434/v1").rstrip("/")
        o_url = o_base + "/chat/completions"
        o_key = os.getenv("OLLAMA_API_KEY", "").strip() or "ollama"
        for m in ollama_models():
            yield f"ollama:{m}", lambda t, u=o_url, k=o_key, m=m: _openai(u, k, m, system, with_web(),
                                                                          temperature, max_tokens, t)


def complete(system, contents, *, temperature=0.5, max_tokens=2048, json_mode=False, search=False,
             tier="fast", timeout=45, web_query=""):
    global last_model, last_web
    last_web = False
    if isinstance(contents, str):
        contents = [{"role": "user", "parts": [{"text": contents}]}]
    cache: list = []

    def add_web(query):
        results = websearch.search(query)
        if not results:
            return contents, []
        last = contents[-1]
        extra = {"role": last.get("role", "user"), "parts": [*last["parts"], {"text": websearch.as_context(results)}]}
        return [*contents[:-1], extra], [(t, u) for t, u, _ in results]

    def question():
        text = "".join(p.get("text", "") for p in contents[-1]["parts"])
        return text.rsplit("USER MESSAGE:\n", 1)[-1][:300]

    def with_web():
        global last_web
        if not (search or web_query):
            return contents
        if not cache:
            cache.append(add_web(web_query or question()))
        last_web = bool(cache[0][1])
        return cache[0][0]

    if web_query:
        contents, found = add_web(web_query)
        cache.append((contents, found))
    chain = list(_chain(system, contents, temperature, max_tokens, json_mode, search, tier, timeout, with_web))
    if not chain:
        raise RuntimeError(
            "No AI provider key is configured. Set one of: " + ", ".join(PROVIDER_KEY_NAMES)
        )
    end = time.time() + DEADLINE
    errors: dict[str, str] = {}
    for attempt in (0, 1):
        now = time.time()
        live = chain if attempt else [c for c in chain if _DEAD.get(c[0], 0) <= now]
        for name, call in live or chain:
            left = end - time.time()
            if left < 3:
                break
            last_web = False
            try:
                text, sources = call(min(timeout, left))
                if text:
                    sources = sources or (cache[0][1] if cache else [])
                    last_web = bool(sources)
                    last_model = name
                    _DEAD.pop(name, None)
                    return text, sources
                errors[name] = "empty"
            except urllib.error.HTTPError as he:
                errors[name] = f"HTTP {he.code}"
                _DEAD[name] = time.time() + {401: 3600, 402: 3600, 403: 3600, 404: 3600, 429: 120}.get(he.code, 20)
            except Exception as exc:
                errors[name] = type(exc).__name__
                _DEAD[name] = time.time() + 20
        if attempt == 0 and end - time.time() > 10:
            time.sleep(3)
    log.warning("all models failed: %s", errors)
    raise RuntimeError("; ".join(f"{k}: {v}" for k, v in errors.items()))

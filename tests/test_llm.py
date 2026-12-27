import asyncio
import pytest
from unittest.mock import AsyncMock, patch
from bot import llm
from bot.llm import get_cascade_tiers, chat_completion


def _clear_keys(monkeypatch):
    for name in (*llm.PROVIDER_KEY_NAMES, "FCC_API_KEY", "FCC_MODELS", "FCC_MODEL", "FREE_CLAUDE_CODE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_get_cascade_tiers():
    tiers = get_cascade_tiers("chat")
    assert isinstance(tiers, list)
    assert len(tiers) > 0
    assert any(t["name"] == "openrouter" for t in tiers)


def test_chat_completion_success(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    async def run_test():
        with patch("httpx.AsyncClient.post") as mock_post:
            mock_response = AsyncMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "choices": [{"message": {"content": "Hello from mock LLM"}}]
            }
            mock_post.return_value = mock_response

            res = await chat_completion([{"role": "user", "content": "hi"}], task="chat")
            assert res == "Hello from mock LLM"

    asyncio.run(run_test())


def test_chat_completion_gemini_uses_native_auth(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.test-key")
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen.update(url=url, headers=headers, body=body)
        return {"candidates": [{"content": {"parts": [{"text": "native answer"}]}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    res = asyncio.run(chat_completion([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [
            {"type": "text", "text": "what is this chart?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
    ], task="vision"))
    assert res == "native answer"
    assert seen["headers"]["x-goog-api-key"] == "AQ.test-key"
    assert "Authorization" not in seen["headers"]
    assert ":generateContent" in seen["url"]
    parts = seen["body"]["contents"][0]["parts"]
    assert parts[0]["text"] == "what is this chart?"
    assert parts[1]["inline_data"] == {"mime_type": "image/png", "data": "AAAA"}


def test_chat_completion_routes_through_fcc_without_key(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("FCC_BASE_URL", "http://127.0.0.1:8082")
    monkeypatch.setenv("FCC_MODELS", "groq/llama-3.3-70b-versatile")
    seen = {}

    async def run_test():
        with patch("httpx.AsyncClient.post") as mock_post:
            mock_response = AsyncMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"choices": [{"message": {"content": "fcc says hi"}}]}
            mock_post.return_value = mock_response
            res = await chat_completion([{"role": "user", "content": "hi"}], task="chat")
            assert res == "fcc says hi"
            args, kwargs = mock_post.call_args
            seen["url"] = args[0]
            seen["headers"] = kwargs.get("headers", {})
            seen["json"] = kwargs.get("json", {})

    asyncio.run(run_test())
    assert seen["url"] == "http://127.0.0.1:8082/v1/chat/completions"
    assert "Authorization" not in seen["headers"]
    assert seen["json"]["model"] == "groq/llama-3.3-70b-versatile"

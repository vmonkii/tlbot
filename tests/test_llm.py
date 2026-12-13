import asyncio
import pytest
from unittest.mock import AsyncMock, patch
from bot.llm import get_cascade_tiers, chat_completion

def test_get_cascade_tiers():
    tiers = get_cascade_tiers("chat")
    assert isinstance(tiers, list)
    assert len(tiers) > 0
    assert any(t["name"] == "openrouter" for t in tiers)

def test_chat_completion_success():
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

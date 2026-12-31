"""AI model chain + neural learning tests (no network, no real API keys)."""
from __future__ import annotations

import asyncio
import urllib.error

import pytest

from bot import llm, ultron, websearch
from bot.brain import Brain


def _clear_provider_env(monkeypatch):
    for name in (*llm.PROVIDER_KEY_NAMES, "FCC_API_KEY", "FCC_MODELS", "FCC_MODEL", "FREE_CLAUDE_CODE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("OLLAMA_MODEL", "OLLAMA_MODELS", "OLLAMA_API_KEY", "LOCAL_LLM_URL", "LOCAL_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    # Nova bridge has a built-in localhost default; turn it off explicitly so
    # "no provider" tests really test the direct provider chain.
    monkeypatch.setenv("NOVA_BRIDGE_URL", "off")
    monkeypatch.delenv("NOVA_AI_KEY", raising=False)
    llm._DEAD.clear()
    llm._COOLDOWNS.clear()


def test_complete_without_keys_gives_clear_error(monkeypatch):
    _clear_provider_env(monkeypatch)
    with pytest.raises(RuntimeError) as err:
        llm.complete("system", "hello")
    assert "No AI provider key" in str(err.value)
    assert "GEMINI_API_KEY" in str(err.value)
    assert llm.available_providers() == []


def test_chain_falls_back_after_rate_limit(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls = []

    def fake_gemini(model, *a, **k):
        calls.append(model)
        if len(calls) == 1:
            raise urllib.error.HTTPError("https://x", 429, "rate limited", {}, None)
        return "second model answered", []

    monkeypatch.setattr(llm, "_gemini", fake_gemini)
    text, sources = llm.complete("system", "question")
    assert text == "second model answered"
    assert sources == []
    assert len(calls) == 2
    assert calls[0] == llm.GEMINI[0]
    assert llm.last_model == f"gemini:{calls[1]}"


def test_anthropic_provider_is_in_chain(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen["url"] = url
        seen["body"] = body
        seen["headers"] = headers
        return {"content": [{"type": "text", "text": "claude answered"}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system prompt", "hello")
    assert text == "claude answered"
    assert seen["url"] == llm.ANTHROPIC_URL
    assert seen["headers"]["x-api-key"] == "test-key"
    assert seen["body"]["model"] == llm.ANTHROPIC_DEFAULT[0]
    assert llm.last_model.startswith("anthropic:")


def test_openai_compatible_provider_status(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    status = llm.provider_status()
    assert isinstance(status, list) and len(status) > 5
    for row in status:
        assert {"name", "configured", "models", "cooldown_until", "dead_until"} <= set(row)
    configured = {r["name"] for r in status if r["configured"]}
    assert {"openai", "deepseek"} <= configured
    assert "openai" in llm.available_providers()
    assert "gemini" not in llm.available_providers()


def test_provider_cooldown_and_dead_state(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    llm.set_cooldown("groq:openai/gpt-oss-120b", 60)
    assert llm.is_on_cooldown("groq:openai/gpt-oss-120b")
    row = next(r for r in llm.provider_status() if r["name"] == "groq")
    assert row["cooldown_until"] > 0
    llm._DEAD["groq:openai/gpt-oss-120b"] = 1e12
    row = next(r for r in llm.provider_status() if r["name"] == "groq")
    assert row["dead_until"] == 1e12


def test_ollama_local_only_when_configured(monkeypatch):
    _clear_provider_env(monkeypatch)
    row = next(r for r in llm.provider_status() if r["name"] == "ollama")
    assert row["configured"] is False
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5")
    row = next(r for r in llm.provider_status() if r["name"] == "ollama")
    assert row["configured"] is True and "qwen2.5" in row["models"]
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen["url"] = url
        seen["body"] = body
        return {"choices": [{"message": {"content": "local says hi"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system", "hi")
    assert text == "local says hi"
    assert seen["url"] == "http://localhost:11434/v1/chat/completions"
    assert seen["body"]["model"] == "qwen2.5"


def test_ultron_ask_returns_friendly_error_without_keys(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(llm, "complete", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("No AI provider key is configured")))
    reply, actions = ultron.ask("hello there")
    assert "API wall" in reply and actions == []


def test_cloudflare_env_typo_alias_and_multi_key(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("CLOUDFARE_API_TOKEN", "bad-key, good-key")
    monkeypatch.setenv("CLOUDFARE_ACCOUNT_ID", "acct123")
    row = next(r for r in llm.provider_status() if r["name"] == "cloudflare")
    assert row["configured"] is True
    seen = []

    def fake_post(url, headers, body, timeout):
        seen.append((url, headers, body))
        if headers.get("Authorization") == "Bearer bad-key":
            raise urllib.error.HTTPError(url, 401, "unauthorized", {}, None)
        return {"choices": [{"message": {"content": "cf answered"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system", "hi")
    assert text == "cf answered"
    assert "acct123" in seen[-1][0]
    assert seen[-1][1]["Authorization"] == "Bearer good-key"
    assert llm.last_model.startswith("cloudflare:")


def test_nvidia_nim_alias(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nv-key")
    row = next(r for r in llm.provider_status() if r["name"] == "nvidia")
    assert row["configured"] is True
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen.update(url=url, headers=headers, body=body)
        return {"choices": [{"message": {"content": "nim answered"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system", "hi")
    assert text == "nim answered"
    assert "integrate.api.nvidia.com" in seen["url"]
    assert seen["headers"]["Authorization"] == "Bearer nv-key"


def test_free_claude_code_gateway_is_first_provider(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("FCC_BASE_URL", "http://127.0.0.1:8082/v1")
    monkeypatch.setenv("FCC_API_KEY", "fcc-token")
    monkeypatch.setenv("FCC_MODELS", "open_router/openrouter/free")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    row = next(r for r in llm.provider_status() if r["name"] == "free_claude_code")
    assert row["configured"] is True
    assert "open_router/openrouter/free" in row["models"]
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen.update(url=url, headers=headers, body=body)
        return {"choices": [{"message": {"content": "fcc answered"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system", "hi")
    assert text == "fcc answered"
    assert seen["url"] == "http://127.0.0.1:8082/v1/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer fcc-token"
    assert seen["body"]["model"] == "open_router/openrouter/free"
    assert llm.last_model == "fcc:open_router/openrouter/free"


def test_free_claude_code_without_proxy_auth(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("FCC_BASE_URL", "fcc.local:8082")
    seen = {}

    def fake_post(url, headers, body, timeout):
        seen.update(url=url, headers=headers)
        return {"choices": [{"message": {"content": "open gateway"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    text, _ = llm.complete("system", "hi")
    assert text == "open gateway"
    assert seen["url"] == "http://fcc.local:8082/v1/chat/completions"
    assert "Authorization" not in seen["headers"]


def test_websearch_async_falls_back_without_tavily(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(websearch, "search", lambda q, limit=5: [("Title", "https://x.test", "snippet")])
    out = asyncio.run(websearch.web_search("test query", 3))
    assert out == [{"title": "Title", "url": "https://x.test", "content": "snippet"}]


# ---------------------------- neural network ----------------------------

class _Store:
    def __init__(self, tmp_path):
        self._db_path = str(tmp_path / "bot.db")


def _feat(mode: str, symbol: str) -> dict:
    return {"mode": mode, "symbol": symbol, "tf": "60", "hour": "2", "dow": "1",
            "side": "long", "quality": "high"}


def test_neural_network_is_neutral_then_learns(tmp_path):
    brain = Brain.for_store(_Store(tmp_path))
    uid = 42
    good, bad = _feat("alpha", "AAA"), _feat("beta", "BBB")
    assert brain.neural_score(uid, good) == 0.5
    state0 = brain.neural_state(uid)
    assert state0["samples"] == 0 and state0["ready"] is False

    for _ in range(40):
        brain.neural_learn(uid, good, True)
        brain.neural_learn(uid, bad, False)

    p_good = brain.neural_score(uid, good)
    p_bad = brain.neural_score(uid, bad)
    assert p_good > 0.55, p_good
    assert p_bad < 0.45, p_bad
    assert p_good > p_bad
    state = brain.neural_state(uid)
    assert state["samples"] == 80
    assert state["ready"] is True
    assert state["accuracy"] > 0.7
    assert state["hidden_dim"] == 16 and state["input_dim"] == 48
    assert len(state["recent"]) > 0


def test_neural_learning_persists_and_resets(tmp_path):
    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    feat = _feat("gamma", "CCC")
    for _ in range(10):
        brain.neural_learn(7, feat, True)
    assert brain.neural_state(7)["samples"] == 10

    Brain._instances.clear()  # simulate a restart: reload weights from disk
    brain2 = Brain.for_store(store)
    assert brain2.neural_state(7)["samples"] == 10
    brain2.reset_user(7)
    assert brain2.neural_state(7)["samples"] == 0


def test_record_trade_feeds_neural_net_and_keeps_brain_stats(tmp_path):
    brain = Brain.for_store(_Store(tmp_path))
    uid = 9
    for i in range(12):
        brain.record_trade(
            user_id=uid, opened_at=1_700_000_000 + i * 3600, closed_at=1_700_000_600 + i * 3600,
            symbol="BTCUSDT", mode="alpha", tf=60, side=1, qty=1, entry=100.0, exit=101.0,
            gross=1.0, fees=0.1, net=0.9 if i % 2 == 0 else -0.4, risk_money=1.0,
            r=0.9 if i % 2 == 0 else -0.4, exit_reason="tp", quality=0.8, allout=1,
        )
    assert len(brain.trades(uid)) == 12
    st = brain.neural_state(uid)
    assert st["samples"] == 12 and st["ready"] is True
    assert brain.leaderboard(uid)
    export = brain.export_user(uid)
    assert export["trades_logged"] == 12 and export["neural"]["samples"] == 12


def test_websearch_keyless_and_brain_import_safe():
    assert callable(websearch.search)
    assert callable(Brain.neural_state)

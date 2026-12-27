"""Owner-only /redeploy: latest GitHub version, state backup and clean handoff."""
from __future__ import annotations

import asyncio
import json
import types
import urllib.error
from unittest.mock import AsyncMock

import pytest

from bot import cloud_store, redeploy
from bot.telegram_app import TelegramTradingBot


@pytest.fixture(autouse=True)
def _clean_redeploy_env(monkeypatch):
    for key in ("GITHUB_ACTIONS", "REDEPLOY_HOOK_URL", "RENDER_DEPLOY_HOOK_URL",
                "GITHUB_REPO", "GITHUB_BRANCH", "GITHUB_TOKEN", "GITHUB_SHA"):
        monkeypatch.delenv(key, raising=False)


class _Resp:
    def __init__(self, data: bytes = b"{}", status: int = 200):
        self._data = data
        self.status = status
        self.closed = False

    def read(self):
        return self._data

    def close(self):
        self.closed = True


class _Msg:
    def __init__(self):
        self.sent: list[str] = []
        self.reply_text = AsyncMock(side_effect=lambda text, **kw: self.sent.append(text))


class _Update:
    def __init__(self):
        self.message = _Msg()
        self.effective_user = types.SimpleNamespace(id=7)
        self.effective_chat = types.SimpleNamespace(id=7)


class _Ctx:
    args: list[str] = []


def _bot():
    bot = object.__new__(TelegramTradingBot)
    bot._redeploying = False
    stops: list[float] = []
    bot._schedule_clean_stop = lambda delay=2.5: stops.append(delay)
    return bot, stops


def _sync(**kw):
    out = {"enabled": True, "uploaded": ["bot.db"], "deleted": [], "skipped": [], "error": ""}
    out.update(kw)
    return out


def _run(bot, update, ctx=None):
    asyncio.run(TelegramTradingBot._cmd_redeploy(bot, update, ctx or _Ctx()))


def test_github_latest_reads_commit_with_own_repo_and_token(monkeypatch):
    monkeypatch.setenv("GITHUB_REPO", "owner/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "tok-secret")
    monkeypatch.setenv("GITHUB_BRANCH", "release/v2")
    seen = {}

    def fake_urlopen(req, timeout=0):
        seen["req"] = req
        seen["timeout"] = timeout
        body = {"sha": "abcdef1234567890", "commit": {
            "message": "Add redeploy command\n\nDetails", "committer": {"date": "2026-12-27T20:00:00Z"}}}
        return _Resp(json.dumps(body).encode())

    monkeypatch.setattr(redeploy.urllib.request, "urlopen", fake_urlopen)
    res = redeploy.github_latest()
    assert res["ok"] is True
    assert res["repo"] == "owner/repo" and res["branch"] == "release/v2"
    assert res["sha"] == "abcdef1234567890" and res["short"] == "abcdef1"
    assert res["message"] == "Add redeploy command"
    assert seen["req"].full_url == "https://api.github.com/repos/owner/repo/commits/release%2Fv2"
    assert seen["req"].get_header("Authorization") == "Bearer tok-secret"
    assert seen["req"].get_method() == "GET"


def test_github_latest_missing_repo_is_safe(monkeypatch):
    res = redeploy.github_latest()
    assert res["ok"] is False and "GITHUB_REPO" in res["error"]


def test_trigger_hook_posts_and_hides_secret_url_on_error(monkeypatch):
    seen = {}

    def fake_ok(req, timeout=0):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["data"] = req.data
        return _Resp(b"", status=204)

    monkeypatch.setattr(redeploy.urllib.request, "urlopen", fake_ok)
    url = "https://hooks.example.com/deploy/SUPERSECRET"
    ok, err = redeploy.trigger_hook(url)
    assert ok is True and err == ""
    assert seen["url"] == url and seen["method"] == "POST" and seen["data"] == b""

    def fake_fail(req, timeout=0):
        raise urllib.error.URLError(f"failed POST {url}?token=TOPSECRET")

    monkeypatch.setattr(redeploy.urllib.request, "urlopen", fake_fail)
    ok, err = redeploy.trigger_hook(url)
    assert ok is False
    assert "SUPERSECRET" not in err and "TOPSECRET" not in err
    assert url not in err and ("<deploy hook>" in err or "https://hooks.example.com/..." in err)


def test_mode_actions_hook_unsupported(monkeypatch):
    assert redeploy.mode() == "unsupported"
    monkeypatch.setenv("REDEPLOY_HOOK_URL", "https://hooks.example/abc")
    assert redeploy.mode() == "hook"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert redeploy.mode() == "actions"
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    monkeypatch.delenv("REDEPLOY_HOOK_URL")
    monkeypatch.setenv("RENDER_DEPLOY_HOOK_URL", "https://hooks.example/render")
    assert redeploy.mode() == "hook"


def test_schedule_clean_stop_stops_the_event_loop(monkeypatch):
    calls = []

    class _Loop:
        def call_later(self, delay, fn):
            calls.append((delay, fn))

        def stop(self):
            calls.append("stop")

    loop = _Loop()
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
    bot, _ = _bot()
    TelegramTradingBot._schedule_clean_stop(object.__new__(TelegramTradingBot), 2.5)
    # The method looks up get_running_loop in its module namespace.
    assert calls == [(2.5, loop.stop)]


def test_actions_redeploy_saves_state_and_schedules_clean_stop(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPO", "owner/repo")
    monkeypatch.setenv("GITHUB_SHA", "abcdef1234567890")
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    monkeypatch.setattr(redeploy, "github_latest", lambda: {
        "ok": True, "short": "abcdef1", "message": "Latest change", "sha": "abcdef1234567890"})
    seen = {}

    def fake_sync(path, only_changed=True):
        seen.update(path=path, only_changed=only_changed)
        return _sync()

    monkeypatch.setattr(cloud_store, "sync_now", fake_sync)
    monkeypatch.setenv("STORAGE_PATH", "/tmp/tlbot-test/bot.db")
    bot, stops = _bot()
    upd = _Update()
    _run(bot, upd)
    text = upd.message.sent[0]
    assert stops == [2.5]
    assert seen == {"path": "/tmp/tlbot-test/bot.db", "only_changed": False}
    assert "Redeploy started" in text and "abcdef1" in text and "Latest change" in text
    assert "already uses that version" in text
    assert "State saved to MongoDB" in text and "GitHub Actions" in text


@pytest.mark.parametrize("kwargs,needle", [
    ({"enabled": False}, "MONGODB_URI is not set"),
    ({"error": "MongoNetworkError: down"}, "state backup failed"),
])
def test_actions_redeploy_cancels_when_state_cannot_be_saved(monkeypatch, kwargs, needle):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    monkeypatch.setattr(redeploy, "github_latest", lambda: {"ok": False, "error": "offline"})
    monkeypatch.setattr(cloud_store, "sync_now", lambda path, only_changed=True: _sync(**kwargs))
    bot, stops = _bot()
    upd = _Update()
    _run(bot, upd)
    text = upd.message.sent[0]
    assert not stops
    assert "cancelled" in text and needle in text and "still running" in text
    assert bot._redeploying is False


def test_actions_redeploy_works_without_github_commit_lookup(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    monkeypatch.setattr(redeploy, "github_latest", lambda: {"ok": False, "error": "API offline"})
    monkeypatch.setattr(cloud_store, "sync_now", lambda path, only_changed=True: _sync(uploaded=[]))
    monkeypatch.setenv("GITHUB_SHA", "newsha12")
    bot, stops = _bot()
    upd = _Update()
    _run(bot, upd)
    assert stops == [2.5]
    text = upd.message.sent[0]
    assert "latest main from GitHub" in text and "already up to date in MongoDB" in text


def test_hook_redeploy_triggers_host_and_stops(monkeypatch):
    monkeypatch.setenv("REDEPLOY_HOOK_URL", "https://hooks.example/secret")
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    monkeypatch.setattr(redeploy, "github_latest", lambda: {"ok": True, "short": "1234567", "message": "New"})
    monkeypatch.setattr(cloud_store, "sync_now", lambda path, only_changed=True: _sync(enabled=False, uploaded=[]))
    called = []
    monkeypatch.setattr(redeploy, "trigger_hook", lambda *a, **k: (called.append(True) or (True, "")))
    bot, stops = _bot()
    upd = _Update()
    _run(bot, upd)
    text = upd.message.sent[0]
    assert called == [True] and stops == [2.5]
    assert "Redeploy started" in text and "Deploy hook accepted" in text
    assert "persistent disk" in text


def test_hook_failure_keeps_bot_running(monkeypatch):
    monkeypatch.setenv("REDEPLOY_HOOK_URL", "https://hooks.example/secret")
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    monkeypatch.setattr(redeploy, "github_latest", lambda: {"ok": False, "error": "offline"})
    monkeypatch.setattr(cloud_store, "sync_now", lambda path, only_changed=True: _sync(enabled=True))
    monkeypatch.setattr(redeploy, "trigger_hook", lambda *a, **k: (False, "HTTP Error 500"))
    bot, stops = _bot()
    upd = _Update()
    _run(bot, upd)
    text = upd.message.sent[0]
    assert not stops and bot._redeploying is False
    assert "Redeploy hook failed" in text and "still running" in text


def test_redeploy_unsupported_unauthorized_and_double_call(monkeypatch):
    bot, stops = _bot()
    upd = _Update()
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    _run(bot, upd)
    assert "cannot switch this copy" in upd.message.sent[-1]
    assert "REDEPLOY_HOOK_URL" in upd.message.sent[-1] and not stops

    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: False)
    upd2 = _Update()
    _run(bot, upd2)
    assert upd2.message.sent == ["🚫 Not authorized."] and not stops

    bot._redeploying = True
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: True)
    upd3 = _Update()
    _run(bot, upd3)
    assert "already starting" in upd3.message.sent[-1] and not stops


def test_claimed_owner_can_redeploy_without_env_allowlist(monkeypatch):
    monkeypatch.setattr("bot.file_push.is_authorized", lambda update: False)
    monkeypatch.setattr("bot.file_push._allowed_ids", lambda: [])
    bot, stops = _bot()
    bot._store = types.SimpleNamespace(get_bot_owner=lambda: 7, claim_bot_owner=lambda uid: uid)
    upd = _Update()
    _run(bot, upd)
    # Reaches the host-mode message instead of "Not authorized".
    assert "cannot switch this copy" in upd.message.sent[-1]
    assert not stops


def test_help_mentions_redeploy():
    assert "/redeploy" in TelegramTradingBot._help_text()
    assert "REDEPLOY_HOOK_URL" in TelegramTradingBot._help_text()

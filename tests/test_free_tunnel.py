"""Free Mainframe tunnel on GitHub Actions (Cloudflare quick tunnel)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest


def _clear_url_env(monkeypatch):
    for key in ("PUBLIC_URL", "RENDER_EXTERNAL_URL", "MAINFRAME_TUNNEL", "GITHUB_ACTIONS"):
        monkeypatch.delenv(key, raising=False)


def _reset_tunnel(monkeypatch):
    from bot import mainframe
    monkeypatch.setattr(mainframe, "_tunnel_url", "")
    monkeypatch.setattr(mainframe, "_tunnel_status", "off")
    monkeypatch.setattr(mainframe, "_tunnel_error", "")
    monkeypatch.setattr(mainframe, "_tunnel_thread_started", False)
    return mainframe


def test_tunnel_enabled_only_on_actions_or_when_asked(monkeypatch):
    mainframe = _reset_tunnel(monkeypatch)
    _clear_url_env(monkeypatch)
    assert mainframe.tunnel_enabled() is False
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert mainframe.tunnel_enabled() is True
    assert mainframe.tunnel_enabled() is True
    monkeypatch.setenv("MAINFRAME_TUNNEL", "off")
    assert mainframe.tunnel_enabled() is False
    monkeypatch.setenv("MAINFRAME_TUNNEL", "on")
    assert mainframe.tunnel_enabled() is True
    monkeypatch.setenv("PUBLIC_URL", "https://example.com")
    assert mainframe.tunnel_enabled() is False


def test_public_url_prefers_env_then_tunnel(monkeypatch):
    mainframe = _reset_tunnel(monkeypatch)
    _clear_url_env(monkeypatch)
    assert mainframe.public_url() == ""
    monkeypatch.setattr(mainframe, "_tunnel_url", "https://abc-def.trycloudflare.com/")
    assert mainframe.public_url() == "https://abc-def.trycloudflare.com"
    assert mainframe.login_link(7).startswith("https://abc-def.trycloudflare.com/mf/login?t=")
    monkeypatch.setenv("PUBLIC_URL", "https://tlbot1-sawt.onrender.com/")
    assert mainframe.public_url() == "https://tlbot1-sawt.onrender.com"


def test_tunnel_url_parser_reads_cloudflared_banner():
    from bot import mainframe
    line = "2026-12-27T20:47:49Z INF |  https://somebody-receive-heater-loc.trycloudflare.com   |"
    assert mainframe._tunnel_url_from_line(line) == "https://somebody-receive-heater-loc.trycloudflare.com"
    assert mainframe._tunnel_url_from_line("no link here") == ""
    assert mainframe._tunnel_url_from_line("") == ""


def test_cloudflared_path_uses_installed_binary(monkeypatch, tmp_path):
    from bot import mainframe
    fake = tmp_path / "cloudflared"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setattr(mainframe.shutil, "which", lambda name: str(fake))
    assert mainframe._cloudflared_bin() == fake


def test_start_free_tunnel_starts_once_and_skips_when_public_url(monkeypatch):
    mainframe = _reset_tunnel(monkeypatch)
    _clear_url_env(monkeypatch)
    calls = []
    monkeypatch.setattr(mainframe.threading, "Thread", lambda *a, **k: SimpleNamespace(start=lambda: calls.append(k.get("name"))))
    monkeypatch.setattr(mainframe.atexit, "register", lambda fn: None)
    monkeypatch.setattr(mainframe, "tunnel_enabled", lambda: False)
    assert mainframe.start_free_tunnel(8080) is False
    monkeypatch.setattr(mainframe, "tunnel_enabled", lambda: True)
    assert mainframe.start_free_tunnel(8080) is True
    assert mainframe.start_free_tunnel(8080) is True
    assert calls == ["mainframe-tunnel"]
    assert mainframe.tunnel_state()["enabled"] is True
    assert mainframe.tunnel_state()["status"] == "starting"


def test_web_command_shows_starting_message_then_tunnel_link(monkeypatch):
    from bot import mainframe
    from bot import file_push
    mainframe = _reset_tunnel(monkeypatch)
    _clear_url_env(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    replies = []

    class Msg:
        async def reply_text(self, text, **kwargs):
            replies.append((text, kwargs))

    # Grab the /web handler through a tiny fake app that stores handlers.
    handlers = []

    class CapTG:
        def add_handler(self, h, **kwargs):
            handlers.append(h)

    mainframe.register(CapTG())
    # The command handler is a CommandHandler; run its callback directly.
    from telegram.ext import CommandHandler
    cmd_handler = next(h for h in handlers if isinstance(h, CommandHandler))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=7),
        effective_message=Msg(),
        callback_query=None,
    )
    # Starting state: no link yet.
    mainframe._tunnel_status = "starting"
    asyncio.run(cmd_handler.callback(update, SimpleNamespace()))
    assert "starting" in replies[-1][0].lower()

    # Ready state: shows a link to the tunnel.
    mainframe._tunnel_url = "https://abc-def.trycloudflare.com"
    mainframe._tunnel_status = "ready"
    asyncio.run(cmd_handler.callback(update, SimpleNamespace()))
    text, kwargs = replies[-1]
    assert "Mainframe online" in text and "Free tunnel" in text
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.url.startswith("https://abc-def.trycloudflare.com/mf/login?t=")

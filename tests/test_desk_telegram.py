"""Quant Desk Telegram commands, advisor wiring and role skill (offline)."""
from __future__ import annotations

import asyncio
import os
import tempfile
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot import agent, desk, partner, specialists, telegram_app, ultron
from bot.engine import StatusSnapshot
from bot.telegram_app import TelegramTradingBot


class _Msg:
    def __init__(self):
        self.reply_text = AsyncMock()


class _Update:
    def __init__(self):
        self.effective_user = types.SimpleNamespace(id=111)
        self.effective_chat = types.SimpleNamespace(id=111)
        self.message = _Msg()
        self.effective_message = self.message


class _Ctx:
    def __init__(self, args):
        self.args = list(args)
        self.user_data = {}


def _bot():
    return object.__new__(TelegramTradingBot)


def _run(update, *args):
    ctx = _Ctx(args)
    asyncio.run(TelegramTradingBot._cmd_desk(_bot(), update, ctx))
    calls = update.message.reply_text.await_args_list
    return calls[-1].args[0], calls[-1].kwargs


@pytest.fixture()
def authorized(monkeypatch):
    monkeypatch.setattr(telegram_app.file_push, "is_authorized", lambda update: True)


@pytest.fixture()
def pipe(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("ATH_DESK_PIPELINE", str(tmp_path / "desk" / "pipeline"))
    monkeypatch.setenv("ATH_DESK_SEED_LEADS", "0")
    path = tmp_path / "desk" / "pipeline"
    desk.ensure_layout()
    return path


def test_help_text_has_quant_desk():
    help_text = TelegramTradingBot._help_text()
    assert "/desk" in help_text and "Quant Desk" in help_text
    assert "/desk run" in help_text and "/desk doc" in help_text


def test_handler_registered_on_real_application():
    bot = TelegramTradingBot("123:ABC", MagicMock(), MagicMock())
    commands = set()
    for handlers in bot._app.handlers.values():
        for handler in handlers:
            for cmd in getattr(handler, "commands", None) or ():
                commands.add(str(cmd))
    assert "desk" in commands


def test_status_renders_html(authorized, monkeypatch):
    monkeypatch.setattr(desk, "status_text", lambda: "🗂 <b>Quant Desk</b> board")
    text, kw = _run(_Update())
    assert text == "🗂 <b>Quant Desk</b> board"
    assert kw.get("parse_mode") == "HTML"


def test_unauthorized_is_denied(monkeypatch):
    monkeypatch.setattr(telegram_app.file_push, "is_authorized", lambda update: False)
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("desk must not run for an unauthorized user")

    monkeypatch.setattr(desk, "run_swarm", boom)
    text, _ = _run(_Update(), "run", "all")
    assert "Not authorized" in text
    assert called["n"] == 0


def test_run_all_calls_swarm(authorized, monkeypatch):
    seen = {}

    def fake_swarm(topic=""):
        seen["topic"] = topic
        return {
            "ok": True, "summary": "swarm done", "errors": [],
            "actions": ["Q-0001 → 2-build/ready"],
            "roles": {
                "analyst": {"ok": True, "name": "Analyst", "actions": ["Q-0001 → 2-build/ready"], "error": ""},
                "quant": {"ok": False, "name": "Quant", "actions": [], "error": "AI unavailable"},
            },
        }

    def fail_role(*a, **k):
        raise AssertionError("run_role must not be called for /desk run all")

    monkeypatch.setattr(desk, "run_swarm", fake_swarm)
    monkeypatch.setattr(desk, "run_role", fail_role)
    text, kw = _run(_Update(), "run", "all", "gold", "breakout")
    assert seen["topic"] == "gold breakout"
    assert "analyst" in text and "Q-0001 → 2-build/ready" in text
    assert "quant" in text and "AI unavailable" in text
    assert kw.get("parse_mode") == "HTML"


def test_run_single_role_calls_run_role(authorized, monkeypatch):
    seen = {}

    def fake_role(role, topic=""):
        seen["role"], seen["topic"] = role, topic
        return {"ok": True, "name": "Analyst", "actions": ["Q-0006 → 2-build/ready"], "error": ""}

    monkeypatch.setattr(desk, "run_role", fake_role)
    text, _ = _run(_Update(), "run", "analyst")
    assert seen == {"role": "analyst", "topic": ""}
    assert "Analyst" in text and "Q-0006 → 2-build/ready" in text


def test_idea_adds_lead_to_board(authorized, pipe):
    text, _ = _run(_Update(), "idea", "Turn", "of", "month", "|", "Buy", "the", "last", "day")
    assert "1-research/ready" in text and "<code>Q-" in text
    cid = text.split("<code>")[1].split("</code>")[0]
    card = desk.get_card(cid)
    assert card and card["title"] == "Turn of month" and card["location"] == "1-research/ready"
    assert "Buy the last day" in card["lead"]


def test_card_shows_location_warnings_and_excerpt(authorized, pipe):
    cid = desk.create_lead("Turn of month", "Buy the last day and sell the first.", "owner")["card"]
    text, kw = _run(_Update(), "card", cid.lower())
    assert "Turn of month" in text and "1-research/ready" in text
    assert "Buy the last day" in text
    assert kw.get("parse_mode") == "HTML"
    missing, _ = _run(_Update(), "card", "Q-9999")
    assert "not found" in missing


def test_doc_renders_charter_and_lists_keys(authorized, pipe):
    text, kw = _run(_Update(), "doc", "charter")
    assert "Charter" in text and "platform" in text.lower()
    assert kw.get("parse_mode") == "HTML"
    missing, _ = _run(_Update(), "doc", "not-a-document")
    assert "Available desk documents" in missing and "role/analyst" in missing


def test_library_lists_seeded_strategies(authorized, pipe):
    text, _ = _run(_Update(), "library")
    assert "Quant Desk library" in text and "ronin_fvg_reclaim" in text


def test_unknown_subcommand_shows_usage(authorized):
    text, _ = _run(_Update(), "wizard")
    assert "Unknown /desk subcommand" in text and "/desk run" in text


def test_agent_capabilities_and_approval():
    assert "/desk" in agent.CAPABILITIES and "Quant Desk" in agent.CAPABILITIES
    assert "desk" in agent.ALWAYS_ASK
    assert agent.needs_approval("/desk run all", False)


def test_partner_live_state_includes_quant_desk(monkeypatch):
    monkeypatch.setattr(desk, "brief", lambda: "QUANT DESK: 5 in library (test-state)")

    class _Store:
        _db_path = os.path.join(tempfile.mkdtemp(), "x.db")

        def get_user_config(self, uid):
            return None

    mgr = types.SimpleNamespace(status=lambda uid: StatusSnapshot(running=True, symbol="NAS100"))
    out = partner.live_state(_Store(), mgr, 1)
    assert "[QUANT DESK]" in out and "5 in library (test-state)" in out


def test_ultron_system_mentions_quant_desk():
    assert "QUANT DESK" in ultron.ULTRON_SYSTEM
    assert "/desk run" in ultron.ULTRON_SYSTEM
    assert "builder may write strategy code" in ultron.ULTRON_SYSTEM


def test_specialists_pick_quant_desk_skill():
    block, used_web = specialists.consult("validate this strategy idea with the desk")
    assert "quant desk" in block.lower()
    assert used_web is False

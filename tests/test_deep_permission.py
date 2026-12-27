"""Deep approval system: ask first with a reason, act alone only with permission."""
from __future__ import annotations

import asyncio
import inspect
import time
from types import SimpleNamespace

import pytest


class _Store:
    def __init__(self, tmp_path):
        self._db_path = str(tmp_path / "bot.db")
        self.owner = 7
        self.configs = []

    def get_user_config(self, uid):
        return None

    def save_user_config(self, uid, cfg):
        self.configs.append((uid, cfg))

    def get_bot_owner(self):
        return self.owner

    def list_user_configs(self):
        return [(self.owner, None)]


class _FakeManager:
    def __init__(self):
        self.stopped = []

    async def apply_settings_change(self, uid, change):
        res = change()
        if inspect.isawaitable(res):
            res = await res
        return res, ""

    def status(self, uid):
        return SimpleNamespace(running=False)

    async def stop(self, uid):
        self.stopped.append(uid)


def _save_cell(tmp_path, monkeypatch, uid, symbol, mode, tf, **cell):
    from bot import live_validation as lv
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    data = lv._load()
    cells = data.setdefault("users", {}).setdefault(str(uid), {}).setdefault("cells", {})
    base = {"symbol": symbol, "mode": mode, "tf": int(tf), "checked_at": time.time()}
    base.update(cell)
    cells[lv.cell_key(symbol, mode, tf)] = base
    lv._save(data)


def _losing_trades(brain, uid, n=30, *, allout=False, symbol="AAA", mode="orb", tf=300):
    now = time.time()
    for i in range(n):
        closed = now - i * 60
        brain.record_trade(
            user_id=uid, opened_at=closed - 600, closed_at=closed, symbol=symbol,
            mode=mode, tf=tf, side=1, qty=1.0, entry=100.0, exit=99.0,
            gross=-10.0, fees=0.0, net=-10.0, risk_money=50.0, r=-0.2,
            is_paper=True, allout=allout, executed=False,
        )


def test_live_backtest_asks_first_then_disables_only_after_yes(tmp_path, monkeypatch):
    from bot.brain import Brain
    from bot import live_validation as lv

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    assert brain.deep_permission(7) is False

    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "orb_retest_5m", 300,
               n=30, exp_r=-0.40, recent_exp_r=-0.30, status="fail")
    res = brain.reconcile_validation_approvals(7)
    assert res["asked"] == 1 and res["failed"] == 1
    pending = brain.pending_approvals(7)
    assert len(pending) == 1
    req = pending[0]
    assert req["kind"] == "disable_validation"
    assert req["key"] == "BTCUSD|orb_retest_5m|300"
    assert "Live backtest failed" in req["reason"]
    assert "-0.40R" in req["reason"] and "30 replay trades" in req["reason"]
    # Not disabled while the question is open.
    assert brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300) == (False, "")
    assert brain.settings(7)["val_blocks"] == {}
    # No duplicate question while pending, and no duplicate on entry checks either.
    assert brain.reconcile_validation_approvals(7)["asked"] == 0
    assert brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300) == (False, "")
    assert len(brain.pending_approvals(7)) == 1

    done = brain.resolve_approval(7, req["id"], True)
    assert done["ok"] and done["approved"]
    blocked, why = brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)
    assert blocked is True and why.startswith("live backtest:")
    score, mult, reason = brain.paper_rank(7, "BTCUSD", "orb_retest_5m", 300, 12, True)
    assert score is None and mult == 0.0 and "live backtest:" in reason
    # Double tap is handled safely.
    again = brain.resolve_approval(7, req["id"], True)
    assert again["ok"] is False and "already" in again["error"]

    # Data recovers -> the old disable is cleared; a new failure asks again.
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "orb_retest_5m", 300,
               n=30, exp_r=0.20, recent_exp_r=0.10, status="strong")
    cleared = brain.reconcile_validation_approvals(7)
    assert cleared["cleared"] == 1
    assert brain.settings(7)["val_blocks"] == {}
    blocked, why = brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)
    assert blocked is False and not why.startswith("live backtest: orb_retest_5m on BTCUSD failed")


def test_deep_permission_auto_blocks_and_resolves_pending(tmp_path, monkeypatch):
    from bot.brain import Brain

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "mode_a", 300,
               n=30, exp_r=-0.50, recent_exp_r=-0.40, status="fail")
    brain.set_deep_permission(7, True, store)
    assert brain.deep_permission(7) is True
    res = brain.reconcile_validation_approvals(7)
    assert res["asked"] == 0 and brain.pending_approvals(7) == []
    blocked, why = brain.validation_block(7, "BTCUSD", "mode_a", 300)
    assert blocked is True and why.startswith("live backtest:")

    # Permission OFF -> new failure asks. Saying "you got permission" resolves it and applies it.
    brain.set_deep_permission(7, False, store)
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "mode_a", 300,
               n=30, exp_r=0.20, recent_exp_r=0.10, status="strong")
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "mode_b", 300,
               n=30, exp_r=-0.45, recent_exp_r=-0.35, status="fail")
    res = brain.reconcile_validation_approvals(7)
    assert res["asked"] == 1 and res["failed"] == 1
    assert brain.validation_block(7, "BTCUSD", "mode_b", 300)[0] is False
    turned = brain.set_deep_permission(7, True, store)
    assert turned["on"] is True and len(turned["applied"]) == 1
    assert turned["applied"][0]["kind"] == "disable_validation"
    assert brain.pending_approvals(7) == []
    assert brain.validation_block(7, "BTCUSD", "mode_b", 300)[0] is True


def test_real_trade_gate_asks_first_and_blocks_after_approval(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 7)
    allowed, why = brain.entry_allowed(7, "AAA", "orb", 12)
    assert allowed is True and why == ""
    pending = brain.pending_approvals(7)
    assert len(pending) == 1 and pending[0]["kind"] == "disable_edge"
    assert "Real trades show orb on AAA is losing" in pending[0]["reason"]
    assert "-0.20R" in pending[0]["reason"] and "30 trades" in pending[0]["reason"]
    assert brain.entry_allowed(7, "AAA", "orb", 12) == (True, "")
    assert len(brain.pending_approvals(7)) == 1

    done = brain.resolve_approval(7, pending[0]["id"], True)
    assert done["ok"] and done["approved"]
    allowed, why = brain.entry_allowed(7, "AAA", "orb", 12)
    assert allowed is False and why.startswith("edge gate:")
    assert "AAA" in why and "orb" in why and "-0.20R" in why


def test_real_trade_gate_deny_keeps_trading_and_deep_permission_auto_blocks(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 8)
    assert brain.entry_allowed(8, "AAA", "orb", 12)[0] is True
    req = brain.pending_approvals(8)[0]
    denied = brain.resolve_approval(8, req["id"], False)
    assert denied["ok"] and not denied["approved"]
    assert brain.entry_allowed(8, "AAA", "orb", 12) == (True, "")
    assert brain.pending_approvals(8) == []   # no repeat spam after a no

    _losing_trades(brain, 9)
    brain.set_deep_permission(9, True)
    allowed, why = brain.entry_allowed(9, "AAA", "orb", 12)
    assert allowed is False and why.startswith("edge gate:")
    assert brain.pending_approvals(9) == []


def test_daily_review_auto_asks_with_reason_then_applies(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 7, n=25, allout=True)
    text = brain.daily_review(7, auto=True)
    assert text and "waiting for your approval" in text
    assert brain.daily_review_due(7) is False
    pending = brain.pending_approvals(7)
    assert len(pending) == 1 and pending[0]["kind"] == "daily_plan"
    assert "Daily plan would change" in pending[0]["reason"]
    assert "SKIP" in pending[0]["reason"] or "x ->" in pending[0]["reason"]
    assert brain.settings(7)["daily"]["plan"] == {}   # not applied yet
    assert brain.daily_review(7, auto=True) is None   # no repeat today

    done = brain.resolve_approval(7, pending[0]["id"], True)
    assert done["ok"] and done["approved"]
    plan = brain.settings(7)["daily"]["plan"]
    assert plan and plan.get("w")
    assert brain.pending_approvals(7) == []


def test_daily_review_auto_applies_with_deep_permission_and_manual_run_applies(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 8, n=25, allout=True)
    brain.set_deep_permission(8, True)
    text = brain.daily_review(8, auto=True)
    assert text and "waiting for your approval" not in text
    assert brain.pending_approvals(8) == []
    assert brain.settings(8)["daily"]["plan"]

    brain2 = Brain(tmp_path / "brain2.db")
    _losing_trades(brain2, 9, n=25, allout=True)
    text = brain2.daily_review(9, auto=False)
    assert text and "waiting for your approval" not in text
    assert brain2.pending_approvals(9) == []
    assert brain2.settings(9)["daily"]["plan"]


def test_youpick_auto_asks_then_applies_after_approval(tmp_path, monkeypatch):
    from bot import youpick
    from bot.brain import Brain

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    calls = []
    plan_box = {}

    def fake_build(*args, **kwargs):
        return dict(plan_box)

    def fake_apply(store_arg, brain_arg, uid, plan, **kwargs):
        calls.append((uid, dict(plan)))
        return {"plan": plan}

    monkeypatch.setattr(youpick, "build_update", fake_build)
    monkeypatch.setattr(youpick, "apply_update", fake_apply)
    now = 1_800_086_400
    day = youpick.day_key(now)
    plan_box.update({
        "day": day, "changes": ["risk 1.0% -> 0.5%", "removed orb"],
        "report": "new plan report", "halted": False, "risk_pct": 0.5, "setups": [],
        "symbols": ["AAA"], "timeframes": [300], "slots": 3,
    })

    plan = youpick.run_daily_update(store, brain, 7, auto=True, now=now)
    assert plan.get("pending_approval") is True
    assert calls == []
    assert brain.settings(7)["youpick"]["last_day"] == day
    pending = brain.pending_approvals(7)
    assert len(pending) == 1 and pending[0]["kind"] == "youpick_update"
    assert "You pick daily update would change" in pending[0]["reason"]
    assert "risk 1.0% -> 0.5%" in pending[0]["reason"]
    res = brain.resolve_approval(7, pending[0]["id"], True, store=store)
    assert res["ok"] and res["approved"] and res.get("halted") is False
    assert len(calls) == 1 and calls[0][0] == 7
    assert calls[0][1]["day"] == day

    # Deny keeps current settings and does not invoke apply.
    plan = youpick.run_daily_update(store, brain, 8, auto=True, now=now)
    assert plan.get("pending_approval") is True
    req = brain.pending_approvals(8)[0]
    denied = brain.resolve_approval(8, req["id"], False, store=store)
    assert denied["ok"] and not denied["approved"]
    assert "not applied" in brain.settings(8)["youpick"]["last_report"]
    assert len(calls) == 1

    # Halted plan waits for approval too, and reports halted after approval.
    plan_box["halted"] = True
    plan_box["changes"] = ["Loss budget reached"]
    plan = youpick.run_daily_update(store, brain, 9, auto=True, now=now)
    assert plan.get("pending_approval") is True
    req = brain.pending_approvals(9)[0]
    assert "halted" in req["reason"].lower()
    res = brain.resolve_approval(9, req["id"], True, store=store)
    assert res["ok"] and res.get("halted") is True
    assert len(calls) == 2

    # Deep permission ON applies automatically, with no ask.
    brain.set_deep_permission(10, True)
    plan = youpick.run_daily_update(store, brain, 10, auto=True, now=now)
    assert not plan.get("pending_approval")
    assert brain.pending_approvals(10) == []
    assert len(calls) == 3


def test_permission_phrase_parser_and_ask_first():
    from bot.telegram_app import TelegramTradingBot

    parse = TelegramTradingBot._permission_text_action
    assert parse("you got permission") == ("on", "")
    assert parse("u got permission") == ("on", "")
    assert parse("you got permission. turn off losing setup") == ("on", "turn off losing setup")
    assert parse("permission granted")[0] == "on"
    assert parse("i give you permission")[0] == "on"
    assert parse("do it yourself")[0] == "on"
    assert parse("auto approve")[0] == "on"
    assert parse("ask me first")[0] == "off"
    assert parse("permission off")[0] == "off"
    assert parse("I did not give you permission")[0] == "off"
    assert parse("you don't have permission")[0] == "off"
    assert parse("do you have permission?")[0] == ""
    assert parse("you got permission?")[0] == ""
    assert parse("if i dont say tht have it ask me to do anything deep")[0] == ""


def test_text_permission_on_off_and_command(tmp_path, monkeypatch):
    from bot import file_push
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    replies = []

    async def reply_text(text, **kwargs):
        replies.append(text)

    msg = SimpleNamespace(reply_text=reply_text)
    update = SimpleNamespace(
        message=msg, effective_message=msg,
        effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    monkeypatch.setattr(file_push, "is_authorized", lambda upd: True)
    context = SimpleNamespace(args=[], user_data={})
    brain = Brain.for_store(store)

    asyncio.run(bot._run_text_brain(update, context, "you got permission"))
    assert brain.deep_permission(7) is True
    assert "ON" in replies[-1]

    asyncio.run(bot._run_text_brain(update, context, "ask me first"))
    assert brain.deep_permission(7) is False
    assert "OFF" in replies[-1]

    asyncio.run(bot._cmd_permission(update, SimpleNamespace(args=["on"])))
    assert brain.deep_permission(7) is True
    assert "ON" in replies[-1]
    asyncio.run(bot._cmd_permission(update, SimpleNamespace(args=["status"])))
    assert "ON" in replies[-1]
    asyncio.run(bot._cmd_permission(update, SimpleNamespace(args=["off"])))
    assert brain.deep_permission(7) is False
    assert "OFF" in replies[-1]


def test_notifier_sends_reason_and_buttons_once(tmp_path):
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    aid = brain.request_approval(
        7, "disable_validation", "BTCUSD|orb|300",
        "Live backtest failed for orb on BTCUSD (300s): -0.50R over 30 replay trades; recent -0.40R.",
        title="Disable a setup after live backtest?",
        payload={"symbol": "BTCUSD", "mode": "orb", "tf": 300,
                 "block_reason": "live backtest: orb on BTCUSD failed (-0.50R over 30 trades)"},
    )
    sent = []

    class FakeBot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    app = SimpleNamespace(bot=FakeBot())
    assert asyncio.run(bot._notify_pending_approvals(app)) == 1
    assert len(sent) == 1
    msg = sent[0]
    assert msg["chat_id"] == 7
    assert "Disable a setup after live backtest?" in msg["text"]
    assert "Live backtest failed for orb on BTCUSD" in msg["text"]
    assert "-0.50R" in msg["text"] and "Deep permission is OFF" in msg["text"]
    buttons = [b.callback_data for row in msg["reply_markup"].inline_keyboard for b in row]
    assert f"perm:yes:{aid}" in buttons and f"perm:no:{aid}" in buttons
    assert asyncio.run(bot._notify_pending_approvals(app)) == 0
    assert len(sent) == 1


def test_callback_allows_and_denies_from_buttons(tmp_path, monkeypatch):
    from bot import live_validation as lv
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    brain = Brain.for_store(store)
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    data = lv._load()
    cells = data.setdefault("users", {}).setdefault("7", {}).setdefault("cells", {})
    cells[lv.cell_key("BTCUSD", "orb", 300)] = {
        "symbol": "BTCUSD", "mode": "orb", "tf": 300, "n": 30,
        "exp_r": -0.5, "recent_exp_r": -0.4, "status": "fail", "checked_at": time.time(),
    }
    lv._save(data)
    brain.reconcile_validation_approvals(7)
    aid = brain.pending_approvals(7)[0]["id"]
    edited = []

    async def answer(*args, **kwargs):
        return None

    async def edit(text, **kwargs):
        edited.append((text, kwargs))

    q = SimpleNamespace(data=f"perm:yes:{aid}", answer=answer, edit_message_text=edit)
    update = SimpleNamespace(
        callback_query=q, effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    asyncio.run(bot._on_permission_callback(update, SimpleNamespace()))
    assert edited and "Allowed" in edited[-1][0]
    assert brain.settings(7)["val_blocks"]
    assert brain.pending_approvals(7) == []

    cells[lv.cell_key("BTCUSD", "other", 300)] = {
        "symbol": "BTCUSD", "mode": "other", "tf": 300, "n": 30,
        "exp_r": -0.5, "recent_exp_r": -0.4, "status": "fail", "checked_at": time.time(),
    }
    lv._save(data)
    brain.reconcile_validation_approvals(7)
    aid2 = brain.pending_approvals(7)[0]["id"]
    edited.clear()
    q2 = SimpleNamespace(data=f"perm:no:{aid2}", answer=answer, edit_message_text=edit)
    update2 = SimpleNamespace(
        callback_query=q2, effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    asyncio.run(bot._on_permission_callback(update2, SimpleNamespace()))
    assert edited and "Denied" in edited[-1][0]
    assert "other" not in str(brain.settings(7)["val_blocks"])

"""Simple change log + revert: what changed, why, and a one-tap undo."""
from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest


class _Store:
    def __init__(self, tmp_path, config=None):
        self._db_path = str(tmp_path / "bot.db")
        self.owner = 7
        self.config = config
        self.saved = []

    def get_user_config(self, uid):
        return self.config

    def save_user_config(self, uid, cfg):
        self.saved.append((uid, cfg))

    def get_bot_owner(self):
        return self.owner


class _FakeManager:
    async def apply_settings_change(self, uid, change):
        res = change()
        if hasattr(res, "__await__"):
            res = await res
        return res, ""

    def status(self, uid):
        return SimpleNamespace(running=False)

    async def stop(self, uid):
        return None


def _save_cell(tmp_path, monkeypatch, uid, symbol, mode, tf, **cell):
    from bot import live_validation as lv
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    data = lv._load()
    cells = data.setdefault("users", {}).setdefault(str(uid), {}).setdefault("cells", {})
    base = {"symbol": symbol, "mode": mode, "tf": int(tf), "checked_at": time.time()}
    base.update(cell)
    cells[lv.cell_key(symbol, mode, tf)] = base
    lv._save(data)


def _losing_trades(brain, uid, n=25, *, allout=True, symbol="AAA", mode="orb"):
    now = time.time()
    for i in range(n):
        closed = now - i * 60
        brain.record_trade(
            user_id=uid, opened_at=closed - 600, closed_at=closed, symbol=symbol,
            mode=mode, tf=300, side=1, qty=1.0, entry=100.0, exit=99.0,
            gross=-10.0, fees=0.0, net=-10.0, risk_money=50.0, r=-0.2,
            is_paper=True, allout=allout, executed=False,
        )


def test_backtest_disable_is_logged_and_revert_reenables(tmp_path, monkeypatch):
    from bot.brain import Brain

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "orb_retest_5m", 300,
               n=30, exp_r=-0.40, recent_exp_r=-0.30, status="fail")
    brain.reconcile_validation_approvals(7)
    req = brain.pending_approvals(7)[0]
    res = brain.resolve_approval(7, req["id"], True)
    assert res["ok"] and res["change_id"]
    assert brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)[0] is True

    rows = brain.changes(7)
    assert len(rows) == 1
    ch = rows[0]
    assert ch["id"] == res["change_id"] and ch["kind"] == "val_disable"
    assert ch["reverted"] is False
    assert "orb_retest_5m" in ch["summary"] and "BTCUSD" in ch["summary"]
    assert "live backtest" in ch["summary"]

    undo = brain.revert_change(7, ch["id"])
    assert undo["ok"] and "Enabled" in undo["summary"]
    assert brain.settings(7)["val_blocks"] == {}
    # Reverted setup is not blocked again for the same failing data.
    blocked, why = brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)
    assert blocked is False and why == ""
    assert brain.reconcile_validation_approvals(7)["asked"] == 0
    assert brain.changes(7)[0]["reverted"] is True
    again = brain.revert_change(7, ch["id"])
    assert again["ok"] is False and "already" in again["error"]

    # Data recovers, then fails again: a new ask is allowed.
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "orb_retest_5m", 300,
               n=30, exp_r=0.20, recent_exp_r=0.10, status="strong")
    brain.reconcile_validation_approvals(7)
    assert brain.settings(7)["val_reverted"] == {}
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "orb_retest_5m", 300,
               n=30, exp_r=-0.50, recent_exp_r=-0.40, status="fail")
    assert brain.reconcile_validation_approvals(7)["asked"] == 1


def test_auto_deep_permission_change_is_logged_and_revert_suppresses_again(tmp_path, monkeypatch):
    from bot.brain import Brain

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    brain.set_deep_permission(7, True, store)
    _save_cell(tmp_path, monkeypatch, 7, "BTCUSD", "mode_x", 300,
               n=30, exp_r=-0.50, recent_exp_r=-0.40, status="fail")
    res = brain.reconcile_validation_approvals(7)
    assert res["auto"] == 1
    rows = brain.changes(7)
    assert len(rows) == 1 and rows[0]["kind"] == "val_disable"
    assert "Auto-disabled" in rows[0]["title"]
    assert "mode_x" in rows[0]["summary"] and "-0.50R" in rows[0]["summary"]
    undo = brain.revert_change(7, rows[0]["id"])
    assert undo["ok"]
    assert brain.validation_block(7, "BTCUSD", "mode_x", 300) == (False, "")
    assert brain.reconcile_validation_approvals(7)["auto"] == 0


def test_real_trade_disable_revert_and_auto_log(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 7, n=30, allout=False)
    assert brain.entry_allowed(7, "AAA", "orb", 12)[0] is True
    req = brain.pending_approvals(7)[0]
    res = brain.resolve_approval(7, req["id"], True)
    assert res["ok"] and res["change_id"]
    assert brain.entry_allowed(7, "AAA", "orb", 12)[0] is False
    ch = brain.changes(7)[0]
    assert ch["kind"] == "edge_disable" and "orb on AAA" in ch["summary"]
    undo = brain.revert_change(7, ch["id"])
    assert undo["ok"]
    assert brain.entry_allowed(7, "AAA", "orb", 12) == (True, "")
    assert brain.pending_approvals(7) == []

    # Deep permission auto-block is logged too, and can be reverted.
    _losing_trades(brain, 8, n=30, allout=False)
    brain.set_deep_permission(8, True)
    assert brain.entry_allowed(8, "AAA", "orb", 12)[0] is False
    ch8 = brain.changes(8)[0]
    assert ch8["kind"] == "edge_disable" and "Auto-disabled" in ch8["title"]
    assert brain.revert_change(8, ch8["id"])["ok"]
    assert brain.entry_allowed(8, "AAA", "orb", 12) == (True, "")


def test_daily_plan_change_revert_restores_previous_plan(tmp_path):
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _losing_trades(brain, 7, n=25, allout=True)
    before = copy.deepcopy(brain.settings(7)["daily"])
    brain.daily_review(7, auto=True)
    req = brain.pending_approvals(7)[0]
    res = brain.resolve_approval(7, req["id"], True)
    assert res["ok"] and res["change_id"]
    after = brain.settings(7)["daily"]
    assert after["plan"] and after["plan"] != before["plan"]
    ch = brain.changes(7)[0]
    assert ch["kind"] == "daily_plan"
    assert "SKIP" in ch["summary"] or "x ->" in ch["summary"]
    assert "AAA" in ch["summary"] or "orb" in ch["summary"]

    undo = brain.revert_change(7, ch["id"])
    assert undo["ok"]
    restored = brain.settings(7)["daily"]
    assert restored["plan"] == before["plan"]
    assert restored["champion"] == before["champion"]
    assert restored["last_day"] == brain._day(time.time())
    assert "Reverted change #" in restored["last_report"]
    # No automatic re-run on the same day after a revert.
    assert brain.daily_review_due(7) is False
    assert brain.changes(7)[0]["reverted"] is True


def test_youpick_change_revert_restores_settings_and_strategy_config(tmp_path):
    from bot import youpick
    from bot.brain import Brain

    cfg = SimpleNamespace(strategy=SimpleNamespace(
        risk_mode="fixed", risk_value=1.5, min_risk_percent=1.0, max_risk_percent=2.0,
        daily_loss_mode="pct", daily_loss_value=2.0, daily_target_mode="pct",
        daily_target_value=0.5, max_trades_per_day=0, max_trades_per_session=0,
    ))
    store = _Store(tmp_path, config=cfg)
    brain = Brain.for_store(store)
    brain.update_settings(7, {"allout": {"on": False, "symbols": ["OLD"], "setups": ["old_mode"]}})
    plan = {
        "day": "2026-12-27", "changes": ["risk 1.5% -> 0.5%", "removed old_mode"],
        "report": "plan report", "halted": False, "risk_pct": 0.5,
        "daily_loss_pct": 1.0, "daily_target_pct": 0.3, "trades_per_day": 2,
        "setups": ["orb"], "symbols": ["AAA"], "timeframes": [300], "slots": 3,
        "min_rr": 1.5, "start_ts": time.time(),
    }
    applied = youpick.apply_update(store, brain, 7, plan, config=cfg)
    assert applied.get("change_id")
    assert brain.settings(7)["allout"]["symbols"] == ["AAA"]
    assert cfg.strategy.risk_value == 0.5
    ch = brain.changes(7)[0]
    assert ch["kind"] == "youpick_update" and ch["id"] == applied["change_id"]
    assert "risk 1.5% -> 0.5%" in ch["summary"]

    undo = brain.revert_change(7, ch["id"], store=store)
    assert undo["ok"]
    restored = brain.settings(7)
    assert restored["allout"]["on"] is False
    assert restored["allout"]["symbols"] == ["OLD"]
    assert restored["youpick"].get("halted") in (None, False)
    assert "Reverted change #" in restored["youpick"]["last_report"]
    assert cfg.strategy.risk_mode == "fixed"
    assert cfg.strategy.risk_value == 1.5
    assert cfg.strategy.max_risk_percent == 2.0
    assert cfg.strategy.max_trades_per_day == 0
    assert store.saved


def test_change_note_has_revert_button_and_callback_reverts(tmp_path, monkeypatch):
    from bot import live_validation as lv
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    data = lv._load()
    cells = data.setdefault("users", {}).setdefault("7", {}).setdefault("cells", {})
    cells[lv.cell_key("BTCUSD", "orb", 300)] = {
        "symbol": "BTCUSD", "mode": "orb", "tf": 300, "n": 30,
        "exp_r": -0.5, "recent_exp_r": -0.4, "status": "fail", "checked_at": time.time(),
    }
    lv._save(data)
    brain.reconcile_validation_approvals(7)
    req = brain.pending_approvals(7)[0]
    res = brain.resolve_approval(7, req["id"], True)
    cid = res["change_id"]

    sent = []

    class FakeBot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    app = SimpleNamespace(bot=FakeBot())
    assert asyncio.run(bot._notify_pending_changes(app)) == 1
    note = sent[0]
    assert note["chat_id"] == 7
    assert f"Bot change #{cid}" in note["text"]
    assert "Disabled setup after live backtest" in note["text"]
    assert "orb" in note["text"] and "BTCUSD" in note["text"]
    assert "live backtest" in note["text"]
    buttons = [b.callback_data for row in note["reply_markup"].inline_keyboard for b in row]
    assert f"change:undo:{cid}" in buttons
    # Sent once only.
    assert asyncio.run(bot._notify_pending_changes(app)) == 0

    edited = []

    async def answer(*args, **kwargs):
        return None

    async def edit(text, **kwargs):
        edited.append(text)

    q = SimpleNamespace(data=f"change:undo:{cid}", answer=answer, edit_message_text=edit)
    update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=7),
                             effective_chat=SimpleNamespace(id=7))
    asyncio.run(bot._on_change_callback(update, SimpleNamespace()))
    assert edited and "Reverted change #" in edited[-1]
    assert brain.settings(7)["val_blocks"] == {}
    assert brain.changes(7)[0]["reverted"] is True


def test_changes_and_revert_commands(tmp_path, monkeypatch):
    from bot import file_push
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    replies = []

    async def reply_text(text, **kwargs):
        replies.append((text, kwargs))

    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=reply_text),
        effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    monkeypatch.setattr(file_push, "is_authorized", lambda upd: True)
    asyncio.run(bot._cmd_changes(update, SimpleNamespace(args=[])))
    assert "No bot changes yet" in replies[-1][0]

    aid = brain.request_approval(
        7, "disable_validation", "BTCUSD|orb|300", "Live backtest failed for orb on BTCUSD.",
        title="Disable a setup after live backtest?",
        payload={"symbol": "BTCUSD", "mode": "orb", "tf": 300,
                 "block_reason": "live backtest: orb on BTCUSD failed"},
    )
    res = brain.resolve_approval(7, aid, True)
    cid = res["change_id"]
    asyncio.run(bot._cmd_changes(update, SimpleNamespace(args=[])))
    text, kwargs = replies[-1]
    assert f"#{cid}" in text and "ACTIVE" in text
    assert "Disabled setup after live backtest" in text
    assert "orb on BTCUSD" in text
    assert "live backtest" in text
    assert "/revert" in text
    assert kwargs.get("reply_markup") is not None

    asyncio.run(bot._cmd_revert(update, SimpleNamespace(args=[str(cid)])))
    assert "Reverted change #" in replies[-1][0]
    assert brain.settings(7)["val_blocks"] == {}
    asyncio.run(bot._cmd_changes(update, SimpleNamespace(args=[])))
    assert "REVERTED" in replies[-1][0]
    asyncio.run(bot._cmd_revert(update, SimpleNamespace(args=[])))
    assert "No active changes" in replies[-1][0]


def test_resetchanges_command_reverts_all_changes_at_once(tmp_path, monkeypatch):
    from bot import file_push
    from bot.brain import Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    replies = []

    async def reply_text(text, **kwargs):
        replies.append((text, kwargs))

    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=reply_text),
        effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    monkeypatch.setattr(file_push, "is_authorized", lambda upd: True)

    # Nothing to reset yet.
    asyncio.run(bot._cmd_reset_changes(update, SimpleNamespace(args=[])))
    assert "No active changes" in replies[-1][0]

    # A setup block from a failed live backtest.
    aid = brain.request_approval(
        7, "disable_validation", "BTCUSD|orb|300", "Live backtest failed for orb on BTCUSD.",
        payload={"symbol": "BTCUSD", "mode": "orb", "tf": 300,
                 "block_reason": "live backtest: orb on BTCUSD failed"},
    )
    brain.resolve_approval(7, aid, True)
    assert brain.settings(7)["val_blocks"]

    # A daily-plan change.
    before_daily = copy.deepcopy(brain.settings(7)["daily"])
    brain.record_change(7, "daily_plan", "Daily plan changed", "SKIP orb",
                        before={"daily": before_daily},
                        after={"daily": {"plan": {"w": {"orb": 0}}}})
    changed = copy.deepcopy(before_daily)
    changed["plan"] = {"w": {"orb": 0}}
    brain.update_settings(7, {"daily": changed})
    assert brain.settings(7)["daily"]["plan"] == {"w": {"orb": 0}}

    # Another user's active change must stay untouched.
    aid8 = brain.request_approval(
        8, "disable_validation", "X|y|300", "Live backtest failed.",
        payload={"symbol": "X", "mode": "y", "tf": 300, "block_reason": "failed"},
    )
    brain.resolve_approval(8, aid8, True)

    assert len([c for c in brain.changes(7) if not c["reverted"]]) == 2
    asyncio.run(bot._cmd_reset_changes(update, SimpleNamespace(args=[])))
    text = replies[-1][0]
    assert "Reset 2 changes" in text and "back to how it was before" in text
    assert "Disabled setup after live backtest" in text
    assert brain.settings(7)["val_blocks"] == {}
    assert brain.settings(7)["daily"]["plan"] == before_daily["plan"]
    assert all(c["reverted"] for c in brain.changes(7))
    assert brain.settings(8)["val_blocks"]
    assert len([c for c in brain.changes(8) if not c["reverted"]]) == 1

    # A second reset is a clear no-op.
    asyncio.run(bot._cmd_reset_changes(update, SimpleNamespace(args=[])))
    assert "No active changes" in replies[-1][0]


@pytest.mark.parametrize("version", [0, 1, 3, 4, 99])
def test_resetchanges_works_for_every_saved_settings_version(tmp_path, monkeypatch, version):
    import json
    import sqlite3

    from bot import file_push
    from bot.brain import ALLOUT_DEFAULTS_VERSION, Brain
    from bot.telegram_app import TelegramTradingBot

    store = _Store(tmp_path)
    brain = Brain.for_store(store)
    raw = {"allout": {"defaults_version": version, "symbols": ["OLD"], "timeframes": [900],
                      "slots": 2, "setups": ["old_mode"], "legacy_modes": True}}
    if version == 0:
        raw = {"allout": {"symbols": [], "timeframes": [5, 15, 30, 60], "slots": 1}}
    with sqlite3.connect(tmp_path / "brain.db") as c:
        c.execute("INSERT INTO settings(user_id, json) VALUES(?, ?)", (7, json.dumps(raw)))
    brain._cache.clear()
    before = copy.deepcopy(brain.settings(7)["allout"])
    # Older saved versions move to the current defaults once; a newer saved
    # version is left exactly as it is.
    expected_version = ALLOUT_DEFAULTS_VERSION if version < ALLOUT_DEFAULTS_VERSION else version
    assert before["defaults_version"] == expected_version

    aid = brain.request_approval(
        7, "disable_validation", "BTCUSD|orb|300", "Live backtest failed for orb on BTCUSD.",
        payload={"symbol": "BTCUSD", "mode": "orb", "tf": 300,
                 "block_reason": "live backtest: orb on BTCUSD failed"},
    )
    brain.resolve_approval(7, aid, True)
    assert brain.settings(7)["val_blocks"]

    bot = object.__new__(TelegramTradingBot)
    bot._store = store
    bot._manager = _FakeManager()
    replies = []

    async def reply_text(text, **kwargs):
        replies.append((text, kwargs))

    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=reply_text),
        effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7),
    )
    monkeypatch.setattr(file_push, "is_authorized", lambda upd: True)
    asyncio.run(bot._cmd_reset_changes(update, SimpleNamespace(args=[])))
    assert "Reset 1 change" in replies[-1][0]
    restored = brain.settings(7)
    assert restored["val_blocks"] == {}
    assert restored["allout"]["defaults_version"] == expected_version
    # Resetting a recorded change never rewrites the saved basket by itself.
    for field in ("symbols", "timeframes", "slots", "setups"):
        assert restored["allout"][field] == before[field]
    assert all(c["reverted"] for c in brain.changes(7))


def test_youpick_revert_keeps_old_saved_settings_snapshot(tmp_path):
    from bot.brain import ALLOUT_DEFAULTS_VERSION, Brain

    brain = Brain(tmp_path / "brain.db")
    old_ao = {"defaults_version": 3, "symbols": ["SPX500", "BTCUSD"],
              "timeframes": [300, 900, 3600, 86400], "slots": 4, "setups": ["old_mode"],
              "style": "all", "scope": "all", "on": True}
    brain.record_change(7, "youpick_update", "You pick update", "new plan",
                        before={"allout": old_ao, "youpick": {}},
                        after={"allout": {}, "youpick": {}})
    ch = brain.changes(7)[0]
    res = brain.revert_change(7, ch["id"])
    assert res["ok"]
    ao = brain.settings(7)["allout"]
    assert ao["setups"] == ["old_mode"] and ao["slots"] == 4
    assert ao["timeframes"] == [300, 900, 3600, 86400]
    assert ao["defaults_version"] == ALLOUT_DEFAULTS_VERSION

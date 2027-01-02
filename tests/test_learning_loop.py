"""Brain learning loop: neural gate, background replay validation and Nova agent activity."""
from __future__ import annotations

import os
import random
import time
from types import SimpleNamespace

import pytest


def _bars(n=600, tf=300):
    random.seed(2)
    out, px, t = [], 100.0, 1_700_000_000
    for i in range(n):
        px *= 1 + (0.0004 if i % 2 else -0.0002) + random.uniform(-0.001, 0.001)
        o = px
        c = o * (1 + random.uniform(-0.001, 0.001))
        out.append((t + i * tf, o, max(o, c) * 1.0015, min(o, c) * 0.9985, c))
    return out


class _Store:
    def __init__(self, cfg, db_path):
        self.cfg = cfg
        self._db_path = db_path

    def get_user_config(self, uid):
        return self.cfg


def _store(tmp_path, mode="rapid_rsi2_scalp"):
    from bot.models import StrategySettings

    cfg = SimpleNamespace(strategy=StrategySettings(symbol="BTCUSD", strategy_mode=mode, timeframe_seconds=300))
    return _Store(cfg, str(tmp_path / "bot.db"))


def test_neural_waits_for_30_samples_then_acts_only_with_skill(tmp_path):
    from bot import neural
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    good = neural.features_for_setup(
        mode="alpha", symbol="AAA", tf=60, hour=8, dow=1, side=1, quality=0.8,
        setup_label="trend_pullback", trend="up", volatility="normal", account="sim")
    bad = neural.features_for_setup(
        mode="alpha", symbol="BBB", tf=60, hour=8, dow=1, side=-1, quality=0.2,
        setup_label="range_fade", trend="down", volatility="high", account="sim")
    for i in range(29):
        brain.neural_learn(7, good if i % 2 == 0 else bad, i % 2 == 0)
    st = brain.neural_state(7)
    assert st["samples"] == 29 and st["samples_until_active"] == 1
    assert brain.neural_score(7, good) == 0.5
    assert st["active"] is False and st["confidence"] == 0.0
    assert brain.neural_adjustment(7, "AAA", "alpha", 60, 8, quality=0.8, side=1)["active"] is False

    # Real pattern: trend-pullback longs win, range-fade shorts lose. A single
    # feature with alternating labels must NOT look active anymore.
    for i in range(31):
        brain.neural_learn(7, good if i % 2 == 0 else bad, i % 2 == 0)
    st = brain.neural_state(7)
    assert st["samples"] == 60 and st["active"] is True
    assert st["eval"]["enough"] is True and st["eval"]["skill"] > 0
    assert st["eval_samples"] == st["samples"] and st["eval"]["n"] == 40
    assert st["confidence"] > 0.35
    trace = st["last_trace"]
    assert trace and trace["inputs"] and trace["inputs"][0]["weights"]
    names = {x["name"] for x in trace["inputs"]}
    assert {"mode", "symbol", "hour", "side", "quality", "setup", "trend", "volatility", "account"} <= names
    adj = brain.neural_adjustment(
        7, "AAA", "alpha", 60, 8, quality=0.8, side=1,
        market={"trend": "up", "volatility": "normal"},
        setup_label="trend_pullback", account="sim")
    assert adj["active"] is True and adj["samples"] == 60 and adj["trace"]
    assert adj["p"] > 0.5


def test_live_validation_replays_real_modes_and_brain_uses_it(tmp_path, monkeypatch):
    from bot import live_validation as lv
    from bot.brain import Brain

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    store = _store(tmp_path)
    res = lv.run_once(7, store=store, fetch_fn=lambda s, tf, lim: _bars(), max_groups=1)
    assert res["ok"] is True and res["ran"], res
    assert res["ran"][0]["symbol"] == "BTCUSD" and res["ran"][0]["tf"] == 300
    cell = lv.lookup(7, "BTCUSD", "rapid_rsi2_scalp", 300)
    assert cell is not None and cell["n"] >= 0
    summ = lv.summary(7)
    assert summ["available"] and summ["checked_today"] >= 1 and summ["trades"] > 0
    saved = lv._load()
    traded = [c for c in saved["users"]["7"]["cells"].values() if c.get("n", 0) > 0]
    assert traded and all(len(c.get("qs") or []) == 16 for c in traded)
    assert all(c.get("trade_path") for c in traded)

    brain = Brain.for_store(store)
    data = lv._load()
    cells = data["users"]["7"]["cells"]
    now = time.time()
    cells[lv.cell_key("BTCUSD", "orb_retest_5m", 300)] = {
        "symbol": "BTCUSD", "mode": "orb_retest_5m", "tf": 300, "n": 30,
        "exp_r": -0.40, "recent_exp_r": -0.30, "status": "fail", "checked_at": now}
    cells[lv.cell_key("BTCUSD", "ifvg_inversion", 300)] = {
        "symbol": "BTCUSD", "mode": "ifvg_inversion", "tf": 300, "n": 30,
        "exp_r": 0.20, "recent_exp_r": 0.10, "status": "strong", "checked_at": now}
    cells[lv.cell_key("BTCUSD", "rapid_zscore_scalp", 300)] = {
        "symbol": "BTCUSD", "mode": "rapid_zscore_scalp", "tf": 300, "n": 19,
        "exp_r": -0.30, "recent_exp_r": -0.30, "status": "weak", "checked_at": now}
    lv._save(data)

    # Deep permission is OFF by default: ask first with a reason, do not block yet.
    blocked, why = brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)
    assert blocked is False
    pending = brain.pending_approvals(7)
    assert any(a["kind"] == "disable_validation" and "Live backtest failed" in a["reason"] for a in pending), pending
    score, mult, reason = brain.paper_rank(7, "BTCUSD", "orb_retest_5m", 300, 12, True, quality=0.8, side=1)
    assert score is not None and "live backtest:" not in reason
    # Owner taps Allow -> the setup is disabled with the backtest reason.
    req = next(a for a in pending if a["kind"] == "disable_validation"
               and a["key"] == "BTCUSD|orb_retest_5m|300")
    res = brain.resolve_approval(7, req["id"], True)
    assert res["ok"] and res["approved"]
    blocked, why = brain.validation_block(7, "BTCUSD", "orb_retest_5m", 300)
    assert blocked is True and why.startswith("live backtest:")
    score, mult, reason = brain.paper_rank(7, "BTCUSD", "orb_retest_5m", 300, 12, True, quality=0.8, side=1)
    assert score is None and mult == 0.0 and "live backtest:" in reason
    score, mult, reason = brain.paper_rank(7, "BTCUSD", "rapid_zscore_scalp", 300, 12, True, quality=0.8, side=1)
    # under 20 replay trades: still neutral (base explore size), never blocked
    assert score is not None and mult == 0.5 and "live backtest" not in reason
    score, mult, reason = brain.paper_rank(7, "BTCUSD", "ifvg_inversion", 300, 12, True, quality=0.8, side=1)
    assert score is not None and mult == pytest.approx(0.54) and "live backtest strong" in reason
    assert brain.risk_multiplier(7, "BTCUSD", "ifvg_inversion", 300, 12, quality=0.8, side=1)[0] == pytest.approx(1.08)
    assert brain.risk_multiplier(7, "BTCUSD", "orb_retest_5m", 300, 12, quality=0.8, side=1)[0] <= 0.5
    rep = brain.refinement_report(7)
    assert rep["validation"]["available"] is True
    assert any(c["mode"] == "orb_retest_5m" for c in rep["validation"]["failed"])
    assert brain.decisions(7, 5)


def _record(brain, uid, symbol, mode, tf, hour, r_values, *, allout=True, executed=True):
    """Closed trades opened at a fixed UTC hour on a recent day."""
    day = int(time.time() // 86400) * 86400 - 3 * 86400
    base_open = day + hour * 3600 + 600
    risk = 10.0
    for i, r in enumerate(r_values):
        net = r * risk
        brain.record_trade(
            user_id=uid, opened_at=base_open + i, closed_at=base_open + 300 + i * 60,
            symbol=symbol, mode=mode, tf=tf, side=1, qty=1.0, entry=100.0, exit=101.0,
            gross=net, fees=0.0, net=net, risk_money=risk, r=r,
            is_paper=True, allout=allout, executed=executed,
        )


def test_brain_risks_more_where_it_wins_and_less_where_it_loses(tmp_path):
    from bot.brain import RISK_MAX_MULT, Brain

    brain = Brain(tmp_path / "brain.db")
    _record(brain, 7, "BTCUSD", "alpha", 300, 12, [0.25] * 12)      # 12 small wins at 12 UTC
    _record(brain, 7, "ETHUSD", "alpha", 300, 12, [-0.25] * 12)     # 12 losses at 12 UTC
    win_noon = brain.paper_rank(7, "BTCUSD", "alpha", 300, 12, "real")[1]
    win_night = brain.paper_rank(7, "BTCUSD", "alpha", 300, 0, "real")[1]
    lose_noon = brain.paper_rank(7, "ETHUSD", "alpha", 300, 12, "real")[1]
    lose_night = brain.paper_rank(7, "ETHUSD", "alpha", 300, 0, "real")[1]
    assert win_noon == pytest.approx(RISK_MAX_MULT) and win_noon > 1.5   # winning clock time: full size
    assert win_noon > win_night > 1.0                                    # still more than a losing market
    assert lose_noon < lose_night < 1.0                         # losing clock time: least risk
    # The single-strategy multiplier uses the same goal-based scaling.
    _record(brain, 9, "WIN", "alpha", 300, 12, [0.25] * 12, allout=False, executed=False)
    _record(brain, 9, "LOSE", "alpha", 300, 12, [-0.25] * 12, allout=False, executed=False)
    up, why = brain.risk_multiplier(9, "WIN", "alpha", 300, 12)
    down, _ = brain.risk_multiplier(9, "LOSE", "alpha", 300, 12)
    assert up == pytest.approx(RISK_MAX_MULT) and down == pytest.approx(0.25)
    assert "session" in why and "hour" in why


def test_scaled_risk_uses_max_risk_only_for_a_strong_edge():
    from bot.allout import _scaled_risk_pct

    base = SimpleNamespace(min_risk_percent=1.0, max_risk_percent=5.0)
    assert _scaled_risk_pct(base, 1.0) == pytest.approx(1.0)
    assert _scaled_risk_pct(base, 1.5) == pytest.approx(2.0)
    assert _scaled_risk_pct(base, 2.0) == pytest.approx(3.0)
    assert _scaled_risk_pct(base, 3.0) == pytest.approx(5.0)
    assert _scaled_risk_pct(base, 9.0) == pytest.approx(5.0)     # never above max risk
    assert _scaled_risk_pct(base, 0.5) == pytest.approx(0.5)
    assert _scaled_risk_pct(base, 0.1) == pytest.approx(0.25)
    flat = SimpleNamespace(min_risk_percent=2.0, max_risk_percent=2.0)
    assert _scaled_risk_pct(flat, 3.0) == pytest.approx(2.0)


def test_daily_plan_presses_small_steady_wins_and_skips_clear_losers(tmp_path):
    from bot.brain import GOAL_TEXT, Brain

    brain = Brain(tmp_path / "brain.db")
    _record(brain, 7, "WIN", "alpha", 300, 12, [0.15, 0.15, -0.15] * 8)   # small steady wins
    _record(brain, 8, "BAD", "alpha", 300, 12, [-0.25] * 25)              # clear loser
    text = brain.daily_review(7, force=True)
    assert text and "Goal check" in text and GOAL_TEXT in text
    w = brain.settings(7)["daily"]["plan"]["w"]
    assert w.get("pair:WIN", 0.0) > 1.0 and w.get("setup:alpha", 0.0) > 1.0
    assert "Pressing:" in brain.daily_report(7)
    gr = brain.goal_report(7)
    assert gr["trades"] == 24 and gr["net_r"] > 0 and gr["profit_factor"] > 1 and gr["goal_score"] > 0
    assert gr["goal"] == GOAL_TEXT
    rep = brain.refinement_report(7)
    assert rep["goal"]["trades"] == 24 and rep["goal"]["goal"] == GOAL_TEXT

    brain.daily_review(8, force=True)
    w8 = brain.settings(8)["daily"]["plan"]["w"]
    assert w8.get("pair:BAD", 1.0) == 0.0 and w8.get("setup:alpha", 1.0) == 0.0
    assert "SKIP" in brain.daily_report(8)


def test_freebuff_answer_uses_real_agents_and_records_activity(tmp_path, monkeypatch):
    from bot import freebuff_tasks, nova

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(freebuff_tasks, "chat_available", lambda: True)
    monkeypatch.setattr(freebuff_tasks, "ask_readonly", lambda q, **kw: ("Freebuff answer as Nova", "done"))
    monkeypatch.setattr(nova, "_live_llm_providers", lambda: [])
    res = nova.ask("Review my risk and the latest crypto news", "auto", uid=7)
    assert res["mode"] == "freebuff" and res["ok"] is True
    assert res["count"] == len(res["agents"]) >= 3
    assert "nova_core" in res["agents"] and "risk_manager" in res["agents"]
    assert res["stages"] and any(s["team"] == "risk" for s in res["stages"])
    act = nova.activity_payload(7)
    assert act["runs"] == 1 and act["last_run"]["mode"] == "freebuff"
    assert act["agents"]["risk_manager"]["count"] >= 1
    safe = set(res["agents"])
    assert safe == set(act["last_run"]["agents"])
    nm = nova.neuron_map({"uid": 7})
    lit = {n["id"] for n in nm["nodes"] if n.get("active")}
    assert safe <= lit
    assert any(int(n.get("uses") or 0) >= 1 for n in nm["nodes"] if n["id"] == "risk_manager")
    pp = nova.panel_payload(uid=7)
    assert pp["activity"]["runs"] == 1 and pp["neuron"]["nodes"]


def test_scaled_risk_anchors_on_the_user_percent_when_risk_mode_is_pct():
    from bot.allout import _scaled_risk_pct

    manual = SimpleNamespace(min_risk_percent=1.0, max_risk_percent=5.0, risk_mode="pct", risk_value=1.5)
    assert _scaled_risk_pct(manual, 1.0) == pytest.approx(1.5)
    assert _scaled_risk_pct(manual, 0.5) == pytest.approx(1.0)     # floor: min_risk_percent
    assert _scaled_risk_pct(manual, 2.0) == pytest.approx(3.25)
    assert _scaled_risk_pct(manual, 3.0) == pytest.approx(5.0)
    plan = SimpleNamespace(min_risk_percent=1.25, max_risk_percent=1.25, risk_mode="pct", risk_value=1.25)
    assert _scaled_risk_pct(plan, 0.25) == pytest.approx(0.3125)
    # The plan percent is the anchor; a strong edge can scale to 2x the anchor.
    assert _scaled_risk_pct(plan, 2.0) == pytest.approx(1.875)
    assert _scaled_risk_pct(plan, 3.0) == pytest.approx(2.5)


def test_live_validation_uses_broker_candles_and_live_spread(tmp_path, monkeypatch):
    from bot import live_validation as lv

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    store = _store(tmp_path)
    calls = []

    class _Broker:
        def get_candles(self, symbol, interval="15", limit=400):
            calls.append((symbol, interval, limit))
            if interval == "1":
                return []
            rows = _bars(150, 300)
            return [{"t": b[0] * 1000, "o": b[1], "h": b[2], "l": b[3], "c": b[4], "v": 10.0} for b in rows]

        def get_last_price(self, symbol):
            return 100.02

        def get_bid_price(self, symbol):
            return 100.00

    monkeypatch.setattr(lv, "fetch_bars", lambda *a, **k: (_ for _ in ()).throw(AssertionError("public feed used")))
    res = lv.run_once(7, store=store, max_groups=1, broker_getter=lambda uid: _Broker())
    assert res["ok"] is True and res["ran"], res
    assert calls and calls[0] == ("BTCUSD", "5", 900)
    assert res["ran"][0]["source"] == "broker candles + live broker spread"
    cell = lv.lookup(7, "BTCUSD", "rapid_rsi2_scalp", 300)
    assert cell is not None
    assert cell["data_source"] == "broker candles + live broker spread"
    assert cell["broker_fills"] is True and cell["broker_spread"] == pytest.approx(0.02)


def test_replay_uses_broker_spread_as_cost_floor_and_skips_tight_stops(monkeypatch):
    from bot import live_validation as lv

    monkeypatch.setattr(lv, "_cost_price", lambda symbol, price, overrides=None: 0.01)
    bars = [
        {"t": 0, "o": 100.0, "h": 100.0, "l": 100.0, "c": 100.0},
        {"t": 60, "o": 100.0, "h": 100.2, "l": 99.9, "c": 100.0},
        {"t": 120, "o": 100.0, "h": 104.0, "l": 99.9, "c": 103.0},
        {"t": 180, "o": 103.0, "h": 103.0, "l": 102.9, "c": 103.0},
        {"t": 240, "o": 103.0, "h": 103.0, "l": 102.9, "c": 103.0},
        {"t": 300, "o": 103.0, "h": 103.0, "l": 102.9, "c": 103.0},
    ]

    def run(stop, spread):
        sig = [{"i": 0, "side": 1, "stop": stop, "target": 103.0, "atr": 2.0}]
        return lv._simulate_mode(bars, sig, "rsi2_15m_pullback", "EURUSD", min_rr=1.5,
                                 fee_gate_x=1.5, trail_enabled=True, spread=spread)

    base = run(98.0, 0.0)
    wide = run(98.0, 0.5)
    assert len(base) == 1 and len(wide) == 1
    assert wide[0]["net_r"] < base[0]["net_r"] - 0.2
    assert run(99.8, 0.5) == []      # stop tighter than 2.5x live spread


def test_fresh_check_uses_recent_cell_then_replays_without_writing(tmp_path, monkeypatch):
    import json

    from bot import live_validation as lv

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    now = time.time()
    path = tmp_path / "live_backtest.json"
    stale = {"schema": 1, "users": {"7": {"cells": {
        lv.cell_key("EURUSD", "alpha", 300): {
            "symbol": "EURUSD", "mode": "alpha", "tf": 300, "checked_at": 0.0,
            "n": 5, "exp_r": 0.2, "recent_exp_r": 0.1, "status": "thin", "error": ""}}}}}
    fresh = {"schema": 1, "users": {"7": {"cells": {
        lv.cell_key("EURUSD", "alpha", 300): {
            "symbol": "EURUSD", "mode": "alpha", "tf": 300, "checked_at": now,
            "n": 5, "exp_r": 0.2, "recent_exp_r": 0.1, "status": "thin", "error": ""}}}}}
    path.write_text(json.dumps(fresh), encoding="utf-8")
    cell = lv.fresh_check(7, "EURUSD", "alpha", 300, base_settings=SimpleNamespace())
    assert cell["n"] == 5 and cell["checked_at"] == now
    # A stale cell is replayed now; nothing is written to disk.
    path.write_text(json.dumps(stale), encoding="utf-8")
    monkeypatch.setattr(lv, "fetch_bars", lambda sym, tf, limit=900: _bars(150, tf))
    monkeypatch.setattr(lv, "replay_cell", lambda sym, tf, modes, bars, **kw: {
        "results": {"alpha": {"n": 30, "exp_r": -0.30, "recent_exp_r": -0.20, "recent_n": 10, "status": "fail"}}})
    cell = lv.fresh_check(7, "EURUSD", "alpha", 300, base_settings=SimpleNamespace())
    assert cell["n"] == 30 and cell["exp_r"] == -0.30 and cell["status"] == "fail"
    assert json.loads(path.read_text(encoding="utf-8")) == stale
    # A feed error returns None, never an exception.
    monkeypatch.setattr(lv, "fetch_bars", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert lv.fresh_check(7, "EURUSD", "alpha", 300, base_settings=SimpleNamespace()) is None


def test_replay_keeps_structural_targets_and_blocks_unpayable_ones(monkeypatch):
    from bot import live_validation as lv

    monkeypatch.setattr(lv, "_cost_price", lambda symbol, price, overrides=None: 0.05)
    bars = [
        {"t": 0, "o": 100.0, "h": 100.0, "l": 100.0, "c": 100.0},
        {"t": 60, "o": 100.0, "h": 100.4, "l": 99.8, "c": 100.1},
        {"t": 120, "o": 100.1, "h": 100.4, "l": 99.9, "c": 100.1},
        {"t": 180, "o": 100.1, "h": 102.5, "l": 100.0, "c": 101.0},
        {"t": 240, "o": 101.0, "h": 101.0, "l": 100.9, "c": 101.0},
        {"t": 300, "o": 101.0, "h": 101.0, "l": 100.9, "c": 101.0},
    ]

    def sig(target=None, **extra):
        row = {"i": 0, "side": 1, "stop": 99.0, "target": target, "atr": 1.0}
        row.update(extra)
        return [row]

    # 0.5R target is kept even with min_rr 1.5; the trade exits at 100.5.
    trades = lv._simulate_mode(bars, sig(100.5), "rsi2_15m_pullback", "EURUSD", min_rr=1.5,
                               fee_gate_x=1.5, trail_enabled=True)
    assert len(trades) == 1 and trades[0]["exit"] == 100.5 and trades[0]["reason"] == "target"
    # A target under the fee gate (0.02 < 1.5 x 0.05) does not trade.
    assert lv._simulate_mode(bars, sig(100.02), "rsi2_15m_pullback", "EURUSD", min_rr=1.5,
                             fee_gate_x=1.5, trail_enabled=True) == []
    # No setup target -> synthetic 2R fallback.
    trades = lv._simulate_mode(bars, sig(None), "rsi2_15m_pullback", "EURUSD", min_rr=1.5,
                               fee_gate_x=1.5, trail_enabled=True)
    assert len(trades) == 1 and trades[0]["exit"] == 102.0
    # Trail-only runner: no target; rides the trail and books more than 2R.
    up = bars[:2] + [
        {"t": 120, "o": 100.1, "h": 103.0, "l": 100.1, "c": 102.9},
        {"t": 180, "o": 102.9, "h": 106.0, "l": 102.5, "c": 105.5},
        {"t": 240, "o": 105.5, "h": 105.8, "l": 103.0, "c": 103.5},
        {"t": 300, "o": 103.5, "h": 103.6, "l": 103.0, "c": 103.2},
    ]
    runner = sig(None, trail_only=True, trail_distance=0.8, trail_activation=1.0)
    trades = lv._simulate_mode(up, runner, "volume_breakout_15m", "EURUSD", min_rr=1.5,
                               fee_gate_x=1.5, trail_enabled=True)
    assert len(trades) == 1 and trades[0]["reason"] == "stop" and trades[0]["gross_r"] > 2.0


def test_replay_uses_real_1m_path_inside_a_candle(monkeypatch):
    from bot import live_validation as lv

    monkeypatch.setattr(lv, "_cost_price", lambda symbol, price, overrides=None: 0.0)
    bars = [
        {"t": 0, "o": 100.0, "h": 100.0, "l": 100.0, "c": 100.0},
        {"t": 300, "o": 100.0, "h": 102.0, "l": 98.5, "c": 100.0},   # hits target 101 and stop 99
        {"t": 600, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0},
    ]
    signals = [{"i": 0, "side": 1, "stop": 99.0, "target": 101.0, "atr": 1.0}]
    # Without 1m bars the whole candle is stop-first (the careful guess).
    coarse = lv._simulate_mode(bars, signals, "rsi2_15m_pullback", "EURUSD",
                               fee_gate_x=0.0, trail_enabled=False)
    assert len(coarse) == 1 and coarse[0]["reason"] == "stop" and coarse[0]["fine"] is False
    # With real 1m bars the target is reached before the stop falls.
    fine = [
        {"t": 300, "o": 100.0, "h": 100.4, "l": 99.8, "c": 100.2},
        {"t": 360, "o": 100.2, "h": 101.2, "l": 100.1, "c": 101.0},
        {"t": 420, "o": 101.0, "h": 101.0, "l": 100.6, "c": 100.8},
        {"t": 480, "o": 100.8, "h": 100.9, "l": 98.8, "c": 99.2},
        {"t": 540, "o": 99.2, "h": 100.0, "l": 99.0, "c": 100.0},
    ]
    fmap = lv._fine_map(bars, 300, fine)
    assert list(fmap) == [1]                  # only the fully covered candle (5 slices)
    got = lv._simulate_mode(bars, signals, "rsi2_15m_pullback", "EURUSD", fee_gate_x=0.0,
                            trail_enabled=False, fine_by_bar=fmap)
    assert len(got) == 1 and got[0]["reason"] == "target" and got[0]["exit"] == 101.0
    assert got[0]["fine"] is True
    # A candle missing one minute is not trusted; it stays on the coarse path.
    assert lv._fine_map(bars, 300, fine[:3] + fine[4:]) == {}


def test_fine_history_pages_binance_newest_first(monkeypatch):
    from bot import tradingview as tv

    now = time.time()
    end_ms = (int(now * 1000) // 60000) * 60000
    start_ms = end_ms - 1500 * 60000
    calls = []

    class _Resp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(dict(params))
        rows = []
        for t in range(params["startTime"], params["endTime"] + 1, 60000):
            if t + 60000 <= now * 1000:
                rows.append([t, "1", "2", "0.5", "1.5", "0", 0, "0", 0, "0", "0", "0"])
        assert len(rows) <= 1000
        return _Resp(rows)

    monkeypatch.setattr(tv, "requests", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(tv, "tv_symbol", lambda name: "BINANCE:BTCUSDT")
    got = tv.fine_history("BTCUSD", start_ms, end_ms, budget_s=5.0)
    assert len(got) == 1500 and [b["t"] for b in got] == sorted(b["t"] for b in got)
    assert len(calls) == 2 and calls[0]["startTime"] > calls[1]["startTime"]
    assert got[0]["t"] == start_ms and got[0]["o"] == 1.0 and got[0]["c"] == 1.5


def test_fetch_fine_bars_skips_old_windows_without_network(monkeypatch):
    from bot import live_validation as lv, tradingview

    called = []
    monkeypatch.setattr(tradingview, "fine_history", lambda *a, **k: called.append(1) or [])
    old = [{"t": 1_700_000_000 + i * 900, "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0} for i in range(10)]
    assert lv.fetch_fine_bars("BTCUSD", 900, old) == [] and not called

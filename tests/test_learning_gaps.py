"""Focused tests for the nine self-learning / result-card gaps."""
from __future__ import annotations

import asyncio
import time

import pytest

from bot import discovery


def _now() -> float:
    return 1_800_000_000.0


def _flat_bars(start: float) -> list[dict[str, float]]:
    return [{"t": start - 300 * k, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0}
            for k in range(20, 0, -1)] + [
        {"t": start, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0}]


def _reflect_env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))


def _write_rows(rows: dict) -> None:
    discovery._write_json(discovery.reflection_path(),
                          {"schema": 1, "users": {"1": {"trades": rows, "updated": _now()}}})


# 1. same-bar opposite move: 1m bars see the reversal inside the 5m entry bar
def test_same_bar_reversal_is_seen_with_1m_bars(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    now = _now()
    opened, closed = now + 10, now + 96
    bars = _flat_bars(now)
    opp = [{"t": now, "o": 100.0, "h": 100.1, "l": 98.4, "c": 98.6}]
    trade = {"id": 1, "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300,
             "side": 1, "entry": 100.0, "exit": 99.7, "opened_at": opened,
             "closed_at": closed, "r": -0.3, "net": -3.0, "risk_money": 10.0,
             "stop_price": 99.0, "exit_reason": "stop_loss", "account": "sim",
             "setup_label": "Breakout"}
    ref = discovery.reflect_trade(trade, bars, 300, closed + 100, opp_bars=opp)
    assert ref is not None
    assert ref["opposite_target_hit"] is True
    assert ref["opposite_review_tf"] == 60
    assert "(1m review)" in ref["opposite_note"]


# 2 + 3 + 6. separate account, setup label, session; keep old rows; no 100-trade cap
def test_evidence_separates_account_setup_session_and_keeps_old_rows(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    now = _now()
    rows = {}

    def add(i, account="sim", label="A", closed=None, session="00-04 UTC", hour=1, **kw):
        row = {"trade_id": i, "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300,
               "side": -1, "r": -1.0, "win": False, "big_loss": True,
               "opposite_side": "LONG", "opposite_r": 1.5, "opposite_mfe_r": 1.8,
               "opposite_hit_1r": True, "opposite_target_hit": True,
               "opposite_stop_hit": False, "closed_at": closed or (now - 100 - i),
               "reflected_at": now, "account": account, "setup_label": label,
               "session": session, "hour_utc": hour, "asset_class": "metals"}
        row.update(kw)
        rows[str(i)] = row

    for i in range(4):
        add(i, "sim", "A")
    for i in range(4):
        add(10 + i, "live", "A")
    for i in range(4):
        add(20 + i, "sim", "B")
    for i in range(2):
        add(30 + i, "sim", "A", session="08-12 UTC", hour=9)
    # A 200-day-old trade must not expire.
    add(50, "sim", "A", closed=now - 200 * 86400)
    _write_rows(rows)

    sim_a = discovery.opposite_side_plan(1, "XAUUSD", "chart_setup", -1, 300,
                                         now=now + 3600, hour=1, account="sim",
                                         setup_label="A")
    live_a = discovery.opposite_side_plan(1, "XAUUSD", "chart_setup", -1, 300,
                                          now=now + 3600, hour=1, account="live",
                                          setup_label="A")
    sim_b = discovery.opposite_side_plan(1, "XAUUSD", "chart_setup", -1, 300,
                                         now=now + 3600, hour=1, account="sim",
                                         setup_label="B")
    assert sim_a["n"] == 5 and sim_a["action"] == "flip"
    assert live_a["n"] == 4 and live_a["action"] == "flip"
    assert sim_b["n"] == 4 and sim_b["action"] == "flip"

    # Summary does not drop rows after the first 100.
    for i in range(120):
        add(100 + i, "sim", "A")
    _write_rows(rows)
    summary = discovery.reflection_summary(1, account="sim")
    assert summary["n"] == 131


# 5. flip shadows the skipped side and a failed flip is reverted
def test_flip_tracks_skipped_side_and_reverts_after_failure(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    now = _now()
    bars = _flat_bars(now)
    flipped = {"id": 1, "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300,
               "side": -1, "flip_from_side": 1, "entry": 100.0, "exit": 101.0,
               "opened_at": now, "closed_at": now + 90, "r": -1.0,
               "stop_price": 101.0, "account": "sim", "setup_label": "A",
               "exit_reason": "stop_loss"}
    opp = [{"t": now, "o": 100.0, "h": 102.6, "l": 99.9, "c": 102.4},
           {"t": now + 60, "o": 102.4, "h": 102.8, "l": 102.0, "c": 102.5}]
    ref = discovery.reflect_trade(flipped, bars, 300, now + 200, opp_bars=opp)
    assert ref["flipped"] is True and ref["flip_original_side"] == "LONG"
    assert ref["flip_original_hit"] is True

    rows = {}
    for i in range(2):
        rows[str(i)] = {"symbol": "XAUUSD", "mode": "chart_setup", "tf": 300,
                        "side": -1, "flip_from_side": 1, "r": -0.6, "win": False,
                        "closed_at": now - 10 - i, "account": "sim",
                        "setup_label": "A", "session": "00-04 UTC",
                        "hour_utc": 1, "asset_class": "metals"}
    _write_rows(rows)
    plan = discovery.opposite_side_plan(1, "XAUUSD", "chart_setup", 1, 300,
                                        now=now + 3600, hour=1, account="sim",
                                        setup_label="A")
    assert plan["reverted"] is True and plan["action"] == ""
    assert plan["flip_n"] == 2 and plan["flip_wins"] == 0


# 7. same-day cooldown after one big loss, per account/side
def test_same_day_cooldown_after_one_big_loss():
    now = time.time()
    row = {"symbol": "XAUUSD", "mode": "chart_setup", "tf": 300, "side": -1,
           "r": -1.0, "net": -10.0, "risk_money": 10.0, "win": False,
           "closed_at": now - 60, "account": "sim", "setup_label": "A"}
    active = discovery.same_day_big_loss_plan(
        1, "XAUUSD", "chart_setup", -1, 300, account="sim", setup_label="A",
        now=now, rows=[row])
    assert active["active"] is True and "cooldown" in active["reason"]
    assert not discovery.same_day_big_loss_plan(
        1, "XAUUSD", "chart_setup", 1, 300, account="sim", setup_label="A",
        now=now, rows=[row])["active"]
    assert not discovery.same_day_big_loss_plan(
        1, "XAUUSD", "chart_setup", -1, 300, account="live", setup_label="A",
        now=now, rows=[row])["active"]


# 9. slippage study: pause at bad fills, buffer at mild fills
def test_slippage_study_pauses_or_adds_stop_buffer(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    now = _now()
    rows = [{"symbol": "XAUUSD", "account": "sim", "session": "00-04 UTC",
             "hour_utc": 1, "side": -1, "entry": 100.0, "exit": 101.6,
             "stop_price": 101.0, "r": -1.6, "exit_reason": "stop_loss",
             "is_stop_exit": True, "slippage_r": 0.6} for _ in range(3)]
    pause = discovery.slippage_plan(1, "XAUUSD", "sim", now=now, hour=1, rows=rows)
    assert pause["action"] == "pause"
    buf = discovery.slippage_plan(1, "XAUUSD", "sim", now=now, hour=1, rows=rows[:2])
    assert buf["action"] == "buffer" and buf["buffer_r"] >= 0.25


# 4. engine exact close: broker gross, commission + swap separate
def test_engine_close_books_exact_broker_pnl_fee_and_swap(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    from bot.engine import UserTradingEngine
    from bot.models import StrategySettings, UserConfig

    class Store:
        def __init__(self, cfg):
            self.cfg = cfg

        def get_user_config(self, _uid):
            return self.cfg

    class Client:
        def get_open_position(self, *, account_id=None, symbol=None):
            return None

        def close_symbol_position(self, *, account_id=None, symbol=None, quantity=None):
            return {"ok": True}

        def contract_spec(self, symbol, price=0.0):
            return {"value_per_point": 1.0, "step": 1.0, "min": 1.0, "max": 0.0}

        def recent_closed_positions(self, *, account_id=None):
            return [{"id": 7, "symbol": "MES", "side": "buy", "qty": 2.0,
                     "entry": 6000.0, "exit": 5988.5, "pnl": -23.0,
                     "fee": 1.24, "swap": 0.5, "ts": int(time.time() * 1000)}]

    st = StrategySettings()
    st.symbol = "MES"
    st.asset_class = "futures"
    st.strategy_mode = "ema_cross_sma_filter"
    st.timeframe_seconds = 3
    st.stop_loss_points = 10.0
    st.take_profit_points = 20.0
    st.cooldown_seconds = 0
    st.max_trades_per_session = 0
    st.max_daily_loss = 0.0
    st.daily_loss_mode = "legacy"
    st.daily_loss_value = 0.0
    st.daily_target_mode = "off"
    st.daily_target_value = 0.0
    cfg = UserConfig(broker="tradelocker", credentials={}, strategy=st)
    cfg.account_id = "1"
    cfg.account_spec = "demo"
    eng = UserTradingEngine(1, cfg, Store(cfg))
    eng._last_price = 5985.0
    eng._cached_account_balance = 10000.0
    eng._cached_equity = 10000.0
    eng._reset_daily_if_needed()
    now = time.time()
    eng._state.position_side = 1
    eng._state.position_qty = 2.0
    eng._state.entry_price = 6000.0
    eng._state.entry_timestamp = now - 60
    eng._open_trade = {"opened_at": now - 60, "symbol": "MES", "broker": "tradelocker",
                       "is_paper": False, "mode": "ema_cross_sma_filter", "tf": 3,
                       "side": 1, "qty": 2.0, "base_qty": 2.0, "entry": 6000.0,
                       "risk_money": 20.0, "quality": 0.0, "risk_mult": 1.0,
                       "levels_set": False, "allout": False, "note": "",
                       "executed": True, "setup_label": "", "flip_from_side": 0,
                       "stop_price": 5990.0}
    assert asyncio.run(eng._close_position(Client(), reason="stop_loss")) is True
    assert eng._state.daily_realized_pnl == pytest.approx(-24.74)
    assert eng._state.daily_fees == pytest.approx(1.74)
    trade = eng._brain.trades(1)[-1]
    assert trade["gross"] == pytest.approx(-23.0)
    assert trade["fees"] == pytest.approx(1.74)
    assert trade["net"] == pytest.approx(-24.74)
    assert trade["exit"] == pytest.approx(5988.5)


# 8. loss review text groups accounts and reports lessons
def test_loss_review_text_groups_accounts_and_slippage(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    now = _now()
    rows = {
        "1": {"symbol": "XAUUSD", "mode": "chart_setup", "tf": 300, "side": -1,
              "r": -1.0, "win": False, "big_loss": True, "setup_label": "A",
              "account": "sim", "session": "08-12 UTC", "hour_utc": 8,
              "closed_at": now, "reflected_at": now, "opposite_side": "LONG",
              "opposite_r": 1.5, "opposite_mfe_r": 1.8, "opposite_target_hit": True,
              "opposite_note": "Opposite LONG would hit +1.5R."},
        "2": {"symbol": "XAUUSD", "mode": "chart_setup", "tf": 300, "side": -1,
              "r": -1.5, "win": False, "big_loss": True, "setup_label": "A",
              "account": "live", "session": "08-12 UTC", "hour_utc": 8,
              "closed_at": now, "reflected_at": now, "exit_reason": "stop_loss",
              "is_stop_exit": True, "slippage_r": 0.6},
    }
    _write_rows(rows)
    text = discovery.loss_review_text(1, "xauusd")
    assert "XAUUSD" in text and "SIM" in text and "LIVE" in text
    assert "Slippage XAUUSD" in text
    assert "Opposite LONG" in text


# 9. honest neural scoring: noise cannot look skilled or active
def test_neural_honest_scoring_on_noise(tmp_path):
    from bot import neural
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    feat = neural.features_for_setup(
        mode="alpha", symbol="AAA", tf=60, hour=8, dow=1, side=1, quality=0.8)
    for i in range(60):
        brain.neural_learn(7, feat, i % 2 == 0)
    st = brain.neural_state(7)
    assert st["samples"] == 60 and st["eval_samples"] == 60
    assert st["eval"]["n"] == 40
    assert st["active"] is False and st["eval"]["skill"] <= 0
    assert st["accuracy"] == pytest.approx(st["eval_correct"] / st["eval_samples"])


# 10. every trade stores strategy + market + edge context and the net reads it
def test_trade_context_saved_and_mapped_to_neural_features(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    from bot import neural
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    market = neural.market_tags(100.0, 0.5, asset_class="fx", supertrend_direction=1, spread=0.01)
    assert market["trend"] == "up" and market["volatility"] == "high"
    ctx = brain.entry_context(
        7, "EURUSD", "alpha", 300, 12, side=1, quality=0.8, account="sim",
        setup_label="pullback", market=market, risk_mult=1.1, risk_why="test",
        planned_rr=2.0, note="test entry", source="test", now=_now())
    assert ctx["strategy"]["setup_label"] == "pullback"
    assert ctx["market"]["trend"] == "up" and ctx["market"]["asset_class"] == "fx"
    assert ctx["edge"]["account"] == "sim" and ctx["edge"]["risk_mult"] == 1.1
    tid = brain.record_trade(
        user_id=7, opened_at=_now(), closed_at=_now() + 300, symbol="EURUSD", mode="alpha",
        tf=300, side=1, qty=1.0, entry=100.0, exit=101.0, gross=10.0, fees=0.0,
        net=10.0, r=1.0, risk_money=10.0, is_paper=True, setup_label="pullback",
        context=ctx)
    row = next(r for r in brain.trades(7) if r["id"] == tid)
    assert row["context"]["strategy"]["setup_label"] == "pullback"
    assert row["context"]["market"]["trend"] == "up"
    assert row["context"]["edge"]["account"] == "sim"
    assert row["setup_label"] == "pullback"
    names = {x["name"] for x in brain.neural_state(7)["last_trace"]["inputs"]}
    assert {"mode", "symbol", "setup", "trend", "volatility", "account"} <= names


# 11. path review measures R with the real stop risk, not ATR
def test_reflect_path_uses_stop_risk_not_atr(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    t0 = 1_700_000_000.0
    bars = []
    for i in range(21):
        t = t0 + i * 300.0
        if i < 10:
            o = c = 100.0
            h, l = 100.03, 99.97
        elif i == 10:
            o, h, l, c = 100.0, 101.2, 99.95, 100.8
        elif i == 11:
            o, h, l, c = 100.8, 101.4, 100.7, 101.2
        elif i == 12:
            o, h, l, c = 101.2, 101.5, 101.1, 101.3
        else:
            o, h, l, c = 101.3, 101.7, 101.2, 101.4
        bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    trade = {
        "id": 51, "symbol": "EURUSD", "mode": "alpha", "tf": 300, "side": 1,
        "entry": 100.0, "exit": 101.3, "opened_at": bars[10]["t"],
        "closed_at": bars[12]["t"], "qty": 1.0, "risk_money": 10.0,
        "r": 2.6, "net": 26.0, "win": True, "stop_price": 99.5,
        "exit_reason": "target",
    }
    ref = discovery.reflect_trade(trade, bars, 300, t0 + 9000)
    assert ref is not None and ref["measure_v"] == 2
    assert ref["risk_px"] == pytest.approx(0.5)
    assert ref["mfe_r"] == pytest.approx(3.0, abs=0.1)
    # The old ATR unit gives a much smaller number here (about 1.1), so this
    # proves the review now uses real stop risk, not ATR.
    assert ref["mfe_atr"] < ref["mfe_r"] * 0.5
    assert ref["left_on_table_r"] == pytest.approx(0.8, abs=0.1)
    assert ref["could_risk_more"] is True and ref["gave_back_loss"] is False
    assert ref["context"]["strategy"]["setup_label"] == ""
    assert "session" in ref["context"]["market"]


# 12. risk-fit, protect and hold-winners plans
def test_exit_plan_risk_fit_hold_and_protect():
    more = discovery.build_exit_plan(
        [{"win": True, "r": 1.2, "mfe_r": 1.6, "mae_r": 0.1, "could_risk_more": True}] * 10)
    assert more["risk_action"] == "more" and more["risk_scale"] == pytest.approx(1.2)
    assert "could risk more" in more["reason"]

    less = discovery.build_exit_plan(
        [{"win": False, "r": -1.0, "mfe_r": 0.8, "mae_r": 0.9,
          "needs_less_risk": True, "gave_back_loss": True, "fade": True}] * 10)
    assert less["risk_action"] == "less" and less["risk_scale"] == pytest.approx(0.8)
    assert less["protect"] is True and less["breakeven_at_r"] == 0.5
    assert less["trail_scale"] == pytest.approx(0.8)
    assert "less risk better" in less["reason"] and "protect" in less["reason"]

    hold = discovery.build_exit_plan(
        [{"win": True, "r": 1.5, "mfe_r": 1.8, "mae_r": 0.2,
          "left_on_table_r": 1.0, "continued_after_exit": True}] * 10)
    assert hold["target_scale"] == pytest.approx(1.25)
    assert hold["protect"] is False and hold["trail_scale"] == pytest.approx(1.15)
    assert "hold winners" in hold["reason"]

    adj = discovery.apply_exit_plan(
        {"n": 10, "target_scale": 1.25, "trail_scale": 0.8, "protect": True,
         "breakeven_at_r": 0.5}, side=1, entry=100.0, stop=95.0,
        target=110.0, trail=4.0, activate=0.0, lock=0.0)
    assert adj["target"] == pytest.approx(112.5)
    assert adj["trail"] == pytest.approx(3.2)
    assert adj["activate"] == pytest.approx(2.5)
    assert adj["lock"] == pytest.approx(0.75)
    assert adj["changed"] is True
    same = discovery.apply_exit_plan(
        {"n": 3, "target_scale": 1.25}, side=1, entry=100.0, stop=95.0,
        target=110.0, trail=4.0)
    assert same["target"] == 110.0 and same["trail"] == 4.0 and same["changed"] is False


# 13. plan evidence respects account/setup scope; old rows do not mix with v2
def test_exit_plan_scoped_by_account_setup_and_measure_version(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    rows = {}
    for i in range(10):
        rows[str(i)] = {
            "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300, "account": "sim",
            "setup_label": "A", "win": True, "r": 1.2, "mfe_r": 1.6, "mae_r": 0.1,
            "left_on_table_r": 0.8, "continued_after_exit": True,
            "could_risk_more": True, "measure_v": 2, "closed_at": 10.0 + i,
        }
    _write_rows(rows)
    plan = discovery.exit_plan(1, "XAUUSD", "chart_setup", 300, account="sim",
                               setup_label="A", hour=8)
    assert plan["n"] == 10 and plan["risk_action"] == "more"
    assert plan["target_scale"] == pytest.approx(1.25)
    other = discovery.exit_plan(1, "XAUUSD", "chart_setup", 300, account="live",
                                setup_label="A", hour=8)
    assert other["n"] == 0 and other["risk_scale"] == 1.0
    # Old-format rows are ignored as soon as one true-risk row exists.
    rows["old"] = dict(rows["0"], measure_v=0, account="sim")
    _write_rows(rows)
    plan2 = discovery.exit_plan(1, "XAUUSD", "chart_setup", 300, account="sim",
                                setup_label="A", hour=8)
    assert plan2["basis"] == "risk" and plan2["n"] == 10


# 14. every trade gets a plain-language narrative: setup, trigger, market, edge, risk, rank
def test_trade_narrative_story_rank_and_saved_context(tmp_path, monkeypatch):
    _reflect_env(tmp_path, monkeypatch)
    from bot import narrative, neural
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    market = neural.market_tags(100.0, 0.5, asset_class="fx", supertrend_direction=1)
    ctx = brain.entry_context(
        7, "EURUSD", "orb_retest_5m", 300, 12, side=1, quality=0.8, account="sim",
        setup_label="", market=market, risk_mult=1.2, risk_why="strategy 1.20x",
        planned_rr=2.0, note="sweep-low reclaimed", source="scan", now=_now())
    story = narrative.attach(
        ctx, symbol="EURUSD", side=1, entry=100.0, stop=99.0, target=102.0,
        qty=1.0, account="sim", risk_pct=1.0, rank=1, total=3, score=1.25,
        alternatives=[{"mode": "ny_orb_1m_trail", "tf": 60, "score": 0.4}],
        source="scan")
    assert "Opening-Range Retest" in story["why"]
    assert "sweep-low reclaimed" in story["why"]
    assert "Ranked #1 of 3 setups" in story["why"]
    assert "picked over NY Opening Range Breakout" in story["why"]
    assert "up trend" in story["text"] and "high volatility" in story["text"]
    assert "no closed-trade edge yet" in story["text"]
    assert "risk 1.00% of equity" in story["text"]
    tid = brain.record_trade(
        user_id=7, opened_at=_now(), closed_at=_now() + 300, symbol="EURUSD",
        mode="orb_retest_5m", tf=300, side=1, qty=1.0, entry=100.0, exit=101.0,
        gross=10.0, fees=0.0, net=10.0, r=1.0, risk_money=10.0, is_paper=True,
        note="sweep-low reclaimed", context=ctx)
    row = next(r for r in brain.trades(7) if r["id"] == tid)
    assert row["context"]["narrative"]["why"] == story["why"]
    # Direct/legacy trades without a context still get a narrative when saved.
    tid2 = brain.record_trade(
        user_id=7, opened_at=_now(), closed_at=_now() + 300, symbol="XAUUSD",
        mode="orb_retest_5m", tf=300, side=-1, qty=1.0, entry=2000.0, exit=1990.0,
        gross=10.0, fees=0.0, net=10.0, r=1.0, risk_money=10.0, is_paper=True,
        note="sweep-high reclaimed")
    row2 = next(r for r in brain.trades(7) if r["id"] == tid2)
    assert "sweep-high reclaimed" in row2["context"]["narrative"]["why"]


# 15. the setup photo caption keeps the full narrative instead of cutting it short
def test_setup_caption_shows_narrative_reason():
    from bot import setup_cards as sc

    why = ("NY Opening-Range Retest: sweep-low reclaimed. Ranked #1 of 3 setups "
           "(score +1.25); picked over NY Opening Range Breakout +0.40.")
    cap = sc.build_caption(
        symbol="EURUSD", side=1, tf=300, setup_mode="orb_retest_5m", entry=1.10,
        stop=1.09, target=1.12, caught=True, note=why, account_mode="sim")
    assert "Why: NY Opening-Range Retest: sweep-low reclaimed." in cap
    assert "Ranked #1 of 3 setups" in cap


# 16. a taken trade photo uses the stored narrative when no extra note is passed
def test_trade_photo_uses_stored_narrative(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace
    from bot import setup_cards
    from bot.allout import AllOutScanner, PaperTrade

    calls = []
    monkeypatch.setattr(setup_cards, "spawn_setup_photo", lambda **kw: calls.append(kw) or True)
    now = time.time()
    trade = PaperTrade(
        "EURUSD", "orb_retest_5m", 300, 1, 1.10, 1.09, 1.12, 0.5, 0.0, 100000.0,
        5.0, 0.5, 1.0, now, 0.8, "sweep-low reclaimed", False,
        context={"narrative": {"why": "NY Opening-Range Retest: sweep-low reclaimed."}})
    sm = SimpleNamespace(_setup_photo_keys={}, uid=1, plan=SimpleNamespace(mode="sim"))
    AllOutScanner._send_trade_photo(sm, "EURUSD", trade)
    assert calls and "sweep-low reclaimed" in calls[0]["note"]

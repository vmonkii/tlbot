"""Self-learning market study: price-action setups, skipped-move shadows and win review."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest


def _bars(n_cycles: int = 24) -> list[dict[str, float]]:
    """A repeating range: rise to resistance, rejection, fall, base. Oldest first."""
    bars: list[dict[str, float]] = []
    t = 1_700_000_000.0
    px = 101.5

    def add(o: float, h: float, l: float, c: float) -> None:
        nonlocal t
        bars.append({"t": float(t), "o": o, "h": h, "l": l, "c": c})
        t += 300.0

    for _ in range(n_cycles):
        for k in range(10):                       # base
            o = px
            c = px + (0.05 if k % 2 else -0.05)
            add(o, max(o, c) + 0.12, min(o, c) - 0.12, c)
            px = c
        for _ in range(16):                       # rise to ~105.8
            o = px
            c = px + 0.27
            add(o, max(o, c) + 0.10, min(o, c) - 0.10, c)
            px = c
        add(px, px + 0.5, px - 0.6, px - 0.5)     # rejection bar
        px -= 0.5
        for _ in range(12):                       # fall back to ~101.5
            o = px
            c = px - 0.33
            add(o, max(o, c) + 0.12, min(o, c) - 0.12, c)
            px = c
        for _ in range(6):                        # settle
            o = px
            c = px + (0.05 if px < 101.5 else -0.05)
            add(o, max(o, c) + 0.12, min(o, c) - 0.12, c)
            px = c
    return bars


def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("ATH_DESK_PIPELINE", str(tmp_path / "desk" / "pipeline"))
    monkeypatch.setenv("ATH_DESK_SEED_LEADS", "0")
    return tmp_path


def _record(brain, uid, symbol, mode, tf, hour, r_values, *, allout=True, executed=False):
    day = int(time.time() // 86400) * 86400 - 2 * 86400
    base_open = day + hour * 3600 + 600
    risk = 10.0
    for i, r in enumerate(r_values):
        brain.record_trade(
            user_id=uid, opened_at=base_open + i * 600, closed_at=base_open + i * 600 + 300,
            symbol=symbol, broker="paper", is_paper=True, mode=mode, tf=tf, side=1,
            qty=1.0, entry=100.0, exit=100.0 + r, gross=r * risk, fees=0.0,
            net=r * risk, risk_money=risk, r=r, exit_reason="target" if r > 0 else "stop",
            quality=0.7, risk_mult=1.0, allout=allout, executed=executed,
        )


def test_price_action_templates_detect_patterns_and_simulate_stop_first(tmp_path, monkeypatch):
    from bot import discovery

    bars = _bars()
    ind = discovery.indicators(bars)
    rep = discovery.evaluate_template(
        "resistance_rejection", {"lookback": 20, "rr": 2.0}, "NAS100", 300, bars, ind=ind)
    m = rep["metrics"]
    assert m["n"] >= 12 and m["exp_r"] > 0.2 and m["win_rate"] >= 0.8
    assert m["avg_r"] == pytest.approx(m["exp_r"])
    assert m["avg_rr"] > 1.0
    assert rep["train"]["n"] >= 6 and rep["test"]["n"] >= 4
    assert rep["test"]["exp_r"] > 0.0
    assert discovery._qualifies(m, rep["train"], rep["test"]) is True

    # The signal has a stop beyond the wick and a target at least rr * risk away.
    sig = next(s for s in discovery.scan_signals(
        "resistance_rejection", {"lookback": 20, "rr": 2.0}, bars, ind) if s["side"] == -1)
    i = int(sig["i"])
    assert sig["side"] == -1
    assert sig["stop"] > bars[i]["h"] and sig["target"] < bars[i]["c"]
    assert (bars[i]["c"] - sig["target"]) >= 1.99 * (sig["stop"] - bars[i]["c"]) - 1e-6

    # Same-bar stop and target: the conservative simulator must take the stop.
    flat = [{"t": float(i * 300), "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0} for i in range(5)]
    flat.append({"t": 1500.0, "o": 100.0, "h": 104.0, "l": 96.0, "c": 100.0})
    sigs = [{"i": 4, "side": 1, "stop": 98.5, "target": 103.0, "atr": 0.5}]
    trades = discovery.simulate_signals(sigs, flat, "TEST", min_rr=1.0)
    assert len(trades) == 1 and trades[0]["reason"] == "stop" and trades[0]["net_r"] < 0


def test_market_study_adds_named_setup_to_desk_and_scalp_strategy_trades_it(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import desk, discovery
    from bot.models import SUPPORTED_STRATEGY_MODES, StrategySettings
    from bot.strategy import ScalpStrategy

    bars = _bars()
    res = discovery.learn_cycle(fetch_fn=lambda s, tf, lim: bars, now=1_800_000_000, max_pairs=1)
    assert res["new"], res
    mode = res["new"][0]
    assert mode.startswith("pa_")
    entry = discovery.registry()["strategies"][mode]
    assert entry["title"].startswith("Market Memory:")
    assert entry["status"] in ("library", "learning")
    assert entry["metrics"]["n"] >= 12 and entry["metrics"]["avg_rr"] > 0
    discovery.refresh_registries()
    assert mode in SUPPORTED_STRATEGY_MODES

    rows = desk.library_cards()
    row = next(r for r in rows if r["name"] == mode)
    assert row["learned"] is True and row["title"].startswith("Market Memory:")
    assert row["avg_r"] is not None and row["avg_rr"] >= 1.0
    assert row["family"] == "market memory · learned"
    cards = list((tmp_path / "desk" / "pipeline" / "7-library").glob(f"{row['card_id']}-*"))
    assert cards and "Market Memory:" in (cards[0] / "card.md").read_text(encoding="utf-8")
    assert "Live update" in (cards[0] / "card.md").read_text(encoding="utf-8")

    # The learned mode fires through the normal ScalpStrategy bar path.
    tmpl, params = entry["template"], entry["params"]
    sigs = discovery.scan_signals(tmpl, params, bars)
    assert sigs
    sig = sigs[len(sigs) // 2]
    i = int(sig["i"])
    tf = 300
    st = StrategySettings(symbol=str(entry["symbol"]), strategy_mode=mode, timeframe_seconds=tf)
    strat = ScalpStrategy(st)
    seed_rows = [(b["t"], b["o"], b["h"], b["l"], b["c"]) for b in bars[: i + 1]]
    assert strat.seed_ohlc(seed_rows, now=bars[i]["t"] + tf + 1) >= 60
    nxt = bars[i + 1] if i + 1 < len(bars) else {"t": bars[i]["t"] + tf, "c": bars[i]["c"]}
    out = strat.update_modes(float(nxt["c"]), (mode,), event_timestamp=float(nxt["t"]),
                             once_per_bucket=True, tick_size=0.01)[mode]
    assert out.entry_signal == sig["side"]
    assert out.estimated_stop_price == pytest.approx(sig["stop"])
    assert out.target_price == pytest.approx(sig["target"])
    assert "Market Memory" in out.note

    # The background cycle updates the card and retires a setup that turns negative.
    reg = discovery.registry()
    reg["rotation"] = 0
    discovery._save_registry(reg)
    res2 = discovery.learn_cycle(fetch_fn=lambda s, tf, lim: bars, now=1_800_001_200, max_pairs=1)
    assert mode in res2["updated"] or mode in res2["new"]
    bad = {"n": 25, "exp_r": -0.25, "avg_r": -0.25, "avg_rr": 0.5, "win_rate": 0.2,
           "profit_factor": 0.4, "total_r": -6.2, "max_dd": 7.0, "recent_exp_r": -0.3,
           "recent_n": 8, "signals": 25}
    test_bad = {"n": 8, "exp_r": -0.3, "win_rate": 0.1, "profit_factor": 0.2,
                "total_r": -2.4, "recent_exp_r": -0.3, "recent_n": 8}
    train_bad = {"n": 17, "exp_r": -0.2, "win_rate": 0.25, "profit_factor": 0.5,
                 "total_r": -3.4, "recent_exp_r": -0.2, "recent_n": 5}
    orig = discovery.evaluate_template
    monkeypatch.setattr(discovery, "evaluate_template",
                        lambda *a, **k: {"trades": [], "metrics": bad, "train": train_bad,
                                         "test": test_bad, "signals": 25})
    reg = discovery.registry()
    reg["rotation"] = 0
    discovery._save_registry(reg)
    try:
        res3 = discovery.learn_cycle(fetch_fn=lambda s, tf, lim: bars, now=1_800_002_400, max_pairs=1)
    finally:
        monkeypatch.setattr(discovery, "evaluate_template", orig)
    assert mode in res3["retired"]
    assert discovery.registry()["strategies"][mode]["status"] == "retired"
    discovery.refresh_registries()
    assert mode not in SUPPORTED_STRATEGY_MODES
    assert mode not in desk._active_modes()[0]
    # A retired setup stays visible on the desk card list, marked retired.
    assert any(r["name"] == mode and r["status"] == "retired" for r in desk.library_cards())

    # Retired is not forever: when the setup passes again it comes back by itself.
    reg = discovery.registry()
    reg["rotation"] = 0
    discovery._save_registry(reg)
    res4 = discovery.learn_cycle(fetch_fn=lambda s, tf, lim: bars, now=1_800_003_600, max_pairs=1)
    assert mode in res4["new"] or mode in res4["updated"]
    assert discovery.registry()["strategies"][mode]["status"] in ("library", "learning")
    discovery.refresh_registries()
    assert mode in SUPPORTED_STRATEGY_MODES
    events = [str(h.get("event") or "") for h in discovery.registry()["strategies"][mode]["history"]]
    assert any(ev == "reactivated:library" or ev == "reactivated:learning"
               or ev in ("status:retired->library", "status:retired->learning") for ev in events)
    assert any(r["name"] == mode and r["status"] in ("library", "learning")
               for r in desk.library_cards())


def test_no_cap_on_active_setups_and_every_qualifying_template_is_kept(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import discovery

    now = 1_800_000_000
    reg = discovery.registry()
    for k in range(14):
        mode = f"pa_resistance_rejection_dummy{k}_5m"
        reg["strategies"][mode] = {
            "mode": mode, "title": f"Dummy {k}", "template": "resistance_rejection",
            "symbol": f"DUMMY{k}", "tf": 300, "timeframe": "5m",
            "params": {"lookback": 20, "rr": 2.0}, "status": "library",
            "metrics": {"n": 30, "exp_r": 0.3, "avg_r": 0.3, "avg_rr": 2.0, "win_rate": 0.5,
                        "profit_factor": 1.6, "total_r": 9.0, "max_dd": 1.0,
                        "recent_exp_r": 0.2, "recent_n": 10},
            "train": {"n": 20, "exp_r": 0.25}, "test": {"n": 10, "exp_r": 0.35},
            "created_at": now, "updated_at": now, "card_id": "", "history": [], "warnings": [],
        }
    reg["rotation"] = 0
    discovery._save_registry(reg)
    res = discovery.learn_cycle(fetch_fn=lambda s, tf, lim: _bars(), now=now, max_pairs=1)
    assert res["new"] and not res["retired"]
    active = [m for m, e in discovery.registry()["strategies"].items()
              if e.get("status") in ("library", "learning")]
    assert len(active) > 14
    # More than two templates qualify on this market; all of them are kept.
    assert len(res["new"]) >= 3


def test_shadow_winners_revive_skipped_setup_and_feed_daily_plan(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import discovery
    from bot.brain import Brain

    brain = Brain(tmp_path / "brain.db")
    _record(brain, 7, "BAD", "alpha", 300, 12, [-0.25] * 25, allout=True, executed=False)
    brain.daily_review(7, force=True)
    w = brain.settings(7)["daily"]["plan"]["w"]
    assert w.get("setup:alpha", 1.0) == 0.0 and w.get("pair:BAD", 1.0) == 0.0
    score, mult, reason = brain.paper_rank(7, "BAD", "alpha", 300, 12, True)
    assert score is None and (reason.startswith("daily plan skips")
                              or "negative net paper expectancy" in reason)

    now = time.time()
    for k in range(4):
        discovery.record_skip(7, "BAD", "alpha", 300, 1, 100.0, 98.0, 104.0, 1.0, now + k * 600,
                              "daily plan skips setup alpha")
    assert discovery.shadow_totals(7)["open"] == 4
    discovery.note_price("BAD", 104.5, now + 4 * 600)
    st = discovery.shadow_evidence(7, "BAD", "alpha")
    assert st["n"] == 4 and st["wins"] == 4 and st["avg_r"] > 1.0 and st["recent_r"] > 0

    score, mult, reason = brain.paper_rank(7, "BAD", "alpha", 300, 12, True)
    assert score is not None and "missed winners revive" in reason and mult >= 0.5

    text = brain.daily_review(7, force=True)
    w2 = brain.settings(7)["daily"]["plan"]["w"]
    assert "Missed winners revived" in text
    assert w2.get("setup:alpha", 0.0) > 0.0 and w2.get("pair:BAD", 0.0) > 0.0
    rows = discovery.shadow_rows(7, since=now - 60)
    assert len(rows) == 4 and all(r["shadow"] and r["win"] for r in rows)


def test_win_study_measures_left_on_table_budget_and_widens_target(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import discovery
    from bot.brain import Brain
    from bot import live_validation as lv

    t0 = 1_700_000_000.0
    bars: list[dict[str, float]] = []
    px = 100.0
    for i in range(40):
        o = px
        c = px + 0.5 if i < 26 else px - 0.1
        h = max(o, c) + 0.2
        l = min(o, c) - 0.2
        bars.append({"t": t0 + i * 300.0, "o": o, "h": h, "l": l, "c": c})
        px = c
    trade = {"id": 11, "symbol": "TREND", "mode": "alpha", "tf": 300, "side": 1,
             "entry": bars[10]["o"], "exit": bars[20]["c"], "opened_at": bars[10]["t"],
             "closed_at": bars[20]["t"], "r": 1.0, "net": 10.0, "win": True,
             "exit_reason": "target"}
    ref = discovery.reflect_trade(trade, bars, 300, 1_800_000_000)
    assert ref is not None and ref["win"] is True
    assert ref["mfe_r"] > 1.0 and ref["left_on_table_r"] > 0.25
    assert ref["continued_after_exit"] is True and ref["best_exit_r"] >= ref["r"]

    # End-to-end: review one real Brain trade from bars.
    brain = Brain(tmp_path / "brain.db")
    brain.record_trade(user_id=9, opened_at=bars[10]["t"], closed_at=bars[20]["t"],
                       symbol="TREND", broker="paper", is_paper=True, mode="alpha", tf=300,
                       side=1, qty=1.0, entry=bars[10]["o"], exit=bars[20]["c"], gross=10.0,
                       fees=0.0, net=10.0, risk_money=10.0, r=1.0, exit_reason="target",
                       quality=0.7, risk_mult=1.0, allout=True, executed=False)
    monkeypatch.setattr(lv, "_user_ids", lambda store=None: [9])
    res = discovery.reflect_cycle(store=SimpleNamespace(_db_path=str(tmp_path / "bot.db")),
                                  fetch_fn=lambda s, tf, lim: bars, now=bars[-1]["t"] + 600)
    assert res["reviewed"] >= 1

    # Strong continuation evidence on many wins raises the target scale (capped 1.25x).
    data = {"schema": 1, "users": {"7": {"trades": {}, "updated": 0.0}}}
    for k in range(10):
        data["users"]["7"]["trades"][str(k)] = {
            "trade_id": k, "symbol": "TREND", "mode": "alpha", "tf": 300, "side": 1,
            "entry": 100.0, "exit": 102.0, "opened_at": t0 + k * 100.0,
            "closed_at": t0 + 500.0 + k * 100.0, "r": 1.0, "win": True,
            "mfe_r": 1.8, "mae_r": 0.2, "left_on_table_r": 0.7,
            "continued_after_exit": True, "max_pullback_atr": 0.35,
            "limit_would_fill": True, "reflected_at": 1_800_000_000 + k,
        }
    discovery._write_json(discovery.reflection_path(), data)
    summ = discovery.reflection_summary(7)
    assert summ["n"] == 10 and summ["wins"] == 10
    assert summ["target_scale"] == pytest.approx(1.25)
    assert summ["limit_fill_share"] == pytest.approx(1.0)
    assert summ["avg_left_wins_r"] == pytest.approx(0.7)
    scale, why = discovery.target_scale(7, "TREND", "alpha", 300)
    assert scale == pytest.approx(1.25) and "target widened" in why
    assert discovery.target_scale(7, "OTHER", "beta", 300) == (1.0, "")
    assert "Wins study:" in discovery.reflection_text(7)

    brain7 = Brain(tmp_path / "brain7.db")
    rep = brain7.refinement_report(7)
    assert rep["maximizer"]["n"] == 10 and rep["maximizer"]["target_scale"] == pytest.approx(1.25)
    assert isinstance(rep["learned"], list) and "shadows" in rep
    assert "Wins study:" in brain7.daily_report(7)
    text = discovery.summary_text(7)
    assert "Trade reviews:" in text and "entry chase" in text


def test_live_validation_avg_rr_mode_summary_and_desk_orders_recent_winners(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import desk, discovery
    from bot import live_validation as lv

    now = time.time()
    cells = {}
    for sym in ("NAS100", "US30", "SPX500"):
        cells[lv.cell_key(sym, "pa_resistance_rejection_nas100_5m", 300)] = {
            "symbol": sym, "mode": "pa_resistance_rejection_nas100_5m", "tf": 300,
            "n": 20, "exp_r": 0.42, "avg_r": 0.42, "avg_rr": 2.1, "win_rate": 0.6,
            "profit_factor": 1.8, "recent_exp_r": 0.55, "recent_n": 8,
            "status": "strong", "checked_at": now,
        }
        cells[lv.cell_key(sym, "rapid_rsi2_scalp", 300)] = {
            "symbol": sym, "mode": "rapid_rsi2_scalp", "tf": 300,
            "n": 25, "exp_r": -0.2, "avg_r": -0.2, "avg_rr": 0.8, "win_rate": 0.3,
            "profit_factor": 0.6, "recent_exp_r": -0.25, "recent_n": 8,
            "status": "weak", "checked_at": now,
        }
    lv._save({"schema": lv.SCHEMA, "users": {"7": {"cells": cells, "updated": now}}})

    summ = lv.mode_summary(7)
    pa = summ["pa_resistance_rejection_nas100_5m"]
    assert pa["n"] == 60 and pa["avg_r"] == pytest.approx(0.42)
    assert pa["avg_rr"] == pytest.approx(2.1) and pa["recent_exp_r"] == pytest.approx(0.55)
    assert pa["score"] > summ["rapid_rsi2_scalp"]["score"]

    # Learned entry with a desk card, then the library puts current winners first.
    reg = discovery.registry()
    reg["strategies"]["pa_resistance_rejection_nas100_5m"] = {
        "mode": "pa_resistance_rejection_nas100_5m",
        "title": "Market Memory: NAS100 5m Resistance Rejection",
        "template": "resistance_rejection", "symbol": "NAS100", "tf": 300,
        "timeframe": "5m", "params": {"lookback": 20, "rr": 2.0}, "status": "library",
        "metrics": {"n": 34, "exp_r": 0.3, "avg_r": 0.3, "avg_rr": 1.9, "win_rate": 0.55,
                    "profit_factor": 1.7, "total_r": 10.2, "max_dd": 2.0,
                    "recent_exp_r": 0.4, "recent_n": 10},
        "train": {"n": 24, "exp_r": 0.28}, "test": {"n": 10, "exp_r": 0.35},
        "created_at": now, "updated_at": now, "card_id": "", "history": [], "warnings": [],
    }
    discovery._save_registry(reg)
    discovery.apply_validation_cells()
    assert discovery.registry()["strategies"]["pa_resistance_rejection_nas100_5m"]["live"]["avg_rr"] == pytest.approx(2.1)

    rows = desk.library_cards()
    by_name = {r["name"]: r for r in rows}
    learned = by_name["pa_resistance_rejection_nas100_5m"]
    assert learned["learned"] is True and learned["hot"] is True
    assert learned["live_n"] == 60 and learned["live_avg_r"] == pytest.approx(0.42)
    assert learned["live_avg_rr"] == pytest.approx(2.1)
    # Every row with a rank score must be ahead of the rows without one.
    scores = [r.get("rank_score") for r in rows]
    seen_none = False
    for s in scores:
        if s is None:
            seen_none = True
        else:
            assert not seen_none, "ranked rows must come before unranked rows"
    assert rows[0]["rank_score"] is not None and rows[0]["hot"] is True
    assert by_name["rapid_rsi2_scalp"]["live_score"] < learned["live_score"]
    text = discovery.summary_text(7)
    assert "Learned from price action" in text and "pa_resistance_rejection_nas100_5m" in text


def test_wide_pattern_library_all_configured_and_detects_on_mixed_bars():
    import random

    from bot import discovery

    assert len(discovery.TEMPLATES) >= 24
    for template in discovery.TEMPLATES:
        assert template in discovery.TEMPLATE_TITLES
        assert template in discovery.TEMPLATE_RULES
        assert discovery.PARAM_GRID.get(template)
    assert set(discovery._EXTRA_PATTERNS) == set(discovery.TEMPLATES) - {
        "resistance_rejection", "failed_breakout", "level_breakout",
        "breakout_retest", "momentum_continuation", "range_fade"}

    # Mixed market: trends, gaps, spikes and pullbacks exercise many patterns.
    rnd = random.Random(7)
    t0 = 1_700_000_000.0
    px = 100.0
    bars: list[dict[str, float]] = []
    for k in range(700):
        o = px + rnd.choice([-0.6, 0.0, 0.0, 0.45])
        drift = 0.15 if (k // 60) % 2 == 0 else -0.12
        c = o + drift + rnd.uniform(-0.5, 0.5)
        h = max(o, c) + rnd.uniform(0.05, 0.6)
        l = min(o, c) - rnd.uniform(0.05, 0.6)
        bars.append({"t": t0 + k * 300.0, "o": o, "h": h, "l": l, "c": c})
        px = c
    ind = discovery.indicators(bars)
    fired: set[str] = set()
    for template in discovery.TEMPLATES:
        for params in discovery.PARAM_GRID[template]:
            if discovery.scan_signals(template, params, bars, ind):
                fired.add(template)
                break
    assert len(fired) >= 20
    assert {"double_top_reversal", "head_shoulders_top", "flag_breakout",
            "gap_fill", "rsi_divergence", "volatility_squeeze_breakout"} <= fired


def test_smc_and_ict_models_are_in_library_and_detect():
    import random

    from bot import discovery

    smc = ("order_block", "fair_value_gap", "breaker_block", "mitigation_block",
           "market_structure_shift", "bos_continuation", "equal_highs_sweep",
           "equal_lows_sweep", "premium_discount_ote")
    ict = ("ict_judas_swing", "ict_silver_bullet", "ict_power_of_three",
           "ict_turtle_soup", "ict_2022_model", "ict_new_day_gap")
    assert len(discovery.TEMPLATES) >= 42
    for name in smc + ict:
        assert name in discovery.TEMPLATES
        assert name in discovery._EXTRA_PATTERNS
        assert name in discovery.TEMPLATE_TITLES and name in discovery.TEMPLATE_RULES
        assert discovery.PARAM_GRID.get(name)

    rnd = random.Random(7)
    t0 = 1_700_000_000.0
    px = 100.0
    bars: list[dict[str, float]] = []
    for k in range(900):
        o = px + rnd.choice([-0.6, 0.0, 0.0, 0.45])
        drift = 0.15 if (k // 60) % 2 == 0 else -0.12
        c = o + drift + rnd.uniform(-0.5, 0.5)
        h = max(o, c) + rnd.uniform(0.05, 0.6)
        l = min(o, c) - rnd.uniform(0.05, 0.6)
        bars.append({"t": t0 + k * 300.0, "o": o, "h": h, "l": l, "c": c})
        px = c
    ind = discovery.indicators(bars)
    fired: set[str] = set()
    for name in smc + ict:
        for params in discovery.PARAM_GRID[name]:
            if discovery.scan_signals(name, params, bars, ind):
                fired.add(name)
                break
    assert len(fired) >= 13
    assert {"order_block", "fair_value_gap", "market_structure_shift",
            "premium_discount_ote", "ict_judas_swing", "ict_2022_model"} <= fired

    # ICT power of three needs a tight accumulation, a sweep and a kill-zone close.
    day = int(1_700_000_000 // 86400) * 86400
    ts = day + 6 * 3600 + 40 * 60
    po3 = [{"t": ts + i * 300.0, "o": 100.0, "h": 100.15, "l": 99.85, "c": 100.0}
           for i in range(40)]
    po3[37].update({"o": 100.0, "h": 100.1, "l": 99.0, "c": 99.8})
    po3[39].update({"o": 100.0, "h": 101.5, "l": 99.95, "c": 101.4})
    params = {"start_hour": 7.0, "end_hour": 10.0, "rr": 2.0}
    sig = discovery.template_signal("ict_power_of_three", params, po3, 39, discovery.indicators(po3))
    assert sig is not None and sig["side"] == 1 and sig["stop"] < 100.0
    outside = [{**b, "t": b["t"] + 6 * 3600} for b in po3]
    assert discovery.template_signal("ict_power_of_three", params, outside, 39,
                                     discovery.indicators(outside)) is None


def test_big_loss_opposite_side_review_and_capitalize_plan(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    from bot import discovery
    from bot.brain import Brain

    t0 = 1_700_000_000.0
    bars: list[dict[str, float]] = []
    for i in range(31):
        px = 100.0 + max(0, i - 10) * 0.6
        hi = px + 0.15
        lo = px - 0.15
        if i == 13:
            hi = 103.3
        bars.append({"t": t0 + i * 300.0, "o": px, "h": hi, "l": lo, "c": px})
    # A short from 100 with a 2-point stop exits at 102 for -1R. Price then
    # rallies through 103, so the opposite LONG would have hit +1.5R first.
    trade = {"id": 21, "symbol": "TREND", "mode": "alpha", "tf": 300, "side": -1,
             "entry": 100.0, "exit": 102.0, "opened_at": bars[10]["t"],
             "closed_at": bars[12]["t"], "qty": 1.0, "risk_money": 10.0,
             "net": -10.0, "r": -1.0, "win": False, "exit_reason": "stop"}
    ref = discovery.reflect_trade(trade, bars, 300, t0 + 9000)
    assert ref is not None and ref["big_loss"] is True
    assert ref["opposite_side"] == "LONG"
    assert ref["opposite_target_hit"] is True and ref["opposite_r"] == pytest.approx(1.5)
    assert ref["opposite_mfe_r"] >= 1.5 and ref["opposite_hit_1r"] is True
    assert ref["opposite_note"].startswith("Opposite LONG")

    now = time.time()
    data = {"schema": 1, "users": {"7": {"trades": {"21": ref}, "updated": now}}}
    discovery._write_json(discovery.reflection_path(), data)
    summ = discovery.reflection_summary(7)
    assert summ["big_losses_reviewed"] == 1 and summ["opposite_hits"] == 1
    assert summ["opposite_avg_r"] == pytest.approx(1.5)
    assert summ["opposite_lessons"] and "Opposite LONG" in summ["opposite_lessons"][-1]
    text = discovery.reflection_text(7)
    assert "Big-loss opposite-side study:" in text and "1/1" in text

    # Two matching losses with the other side winning: trim risk, then flip
    # once four big losses keep reversing on that same setup side.
    base = {"symbol": "TREND", "mode": "alpha", "tf": 300, "side": -1,
            "r": -1.0, "win": False, "big_loss": True, "opposite_side": "LONG",
            "opposite_r": 1.5, "opposite_mfe_r": 1.8, "opposite_target_hit": True,
            "opposite_note": "Opposite LONG would hit +1.5R."}
    rows = {}
    for k in range(2):
        rows[str(100 + k)] = {**base, "trade_id": 100 + k, "closed_at": now - 600 - k * 300,
                              "reflected_at": now}
    discovery._write_json(discovery.reflection_path(), {"schema": 1, "users": {"7": {"trades": rows, "updated": now}}})
    plan = discovery.opposite_side_plan(7, "TREND", "alpha", -1, 300)
    assert plan["action"] == "trim" and plan["n"] == 2 and plan["hits"] == 2
    assert discovery.opposite_side_plan(7, "TREND", "alpha", 1, 300)["action"] == ""
    brain = Brain(tmp_path / "trim.db")
    _score, mult, why = brain.paper_rank(7, "TREND", "alpha", 300, 12, True, side=-1)
    assert "opposite side won 2/2 big losses: risk cut" in why and mult < 0.5
    for k in range(2, 4):
        rows[str(100 + k)] = {**base, "trade_id": 100 + k, "closed_at": now - 600 - k * 300,
                              "reflected_at": now}
    discovery._write_json(discovery.reflection_path(), {"schema": 1, "users": {"7": {"trades": rows, "updated": now}}})
    plan = discovery.opposite_side_plan(7, "TREND", "alpha", -1, 300)
    assert plan["action"] == "flip" and plan["flip"] is True and plan["side"] == 1
    assert plan["n"] == 4 and plan["hits"] == 4


def test_inversion_killer_sweeps_shifts_and_takes_the_gap_retest():
    from bot import discovery

    assert "inversion_killer" in discovery.TEMPLATES
    assert "inversion_killer" in discovery._EXTRA_PATTERNS
    assert "inversion_killer" in discovery.TEMPLATE_TITLES
    assert "inversion_killer" in discovery.TEMPLATE_RULES
    assert discovery.PARAM_GRID.get("inversion_killer")

    t0 = 1_700_000_000.0
    pad = [(100.0, 100.2, 99.9, 100.1), (100.1, 100.2, 100.0, 100.1), (100.1, 100.3, 100.0, 100.2),
           (100.2, 100.3, 100.0, 100.1), (100.1, 100.2, 99.9, 100.0), (100.0, 100.1, 99.9, 100.0)]
    spec = pad + [
        (100.0, 100.1, 99.9, 100.0), (100.0, 100.3, 100.0, 100.2), (100.2, 100.5, 100.1, 100.4),
        (100.4, 100.7, 100.3, 100.6), (100.6, 101.0, 100.5, 100.7), (100.7, 100.8, 100.5, 100.6),
        (100.5, 100.6, 100.0, 100.1), (100.1, 100.2, 99.4, 99.5), (99.5, 99.6, 99.0, 99.6),
        (99.6, 99.8, 99.5, 99.7), (99.7, 100.1, 99.6, 100.0), (100.0, 100.2, 99.9, 100.1),
        (100.1, 100.1, 99.8, 99.9), (99.9, 99.9, 99.0, 99.2), (99.2, 99.7, 98.5, 99.4),
        (99.4, 99.9, 99.3, 99.8), (99.8, 101.3, 100.5, 101.2), (100.9, 101.1, 100.3, 101.0),
        (101.0, 101.2, 100.8, 101.1),
    ]
    bars = [{"t": t0 + k * 300.0, "o": o, "h": h, "l": l, "c": c}
            for k, (o, h, l, c) in enumerate(spec)]
    params = {"lookback": 20, "rr": 2.0}
    ind = discovery.indicators(bars)
    sig = discovery.template_signal("inversion_killer", params, bars, 23, ind)
    assert sig is not None and sig["side"] == 1
    assert sig["stop"] < 98.5 and sig["target"] == pytest.approx(bars[23]["c"] + 2.0 * (bars[23]["c"] - sig["stop"]))
    assert "swept 99" in sig["note"] and "gap 99.7-100.5" in sig["note"]

    # The retest must happen: the bar before the gap is touched gives no signal.
    assert discovery.template_signal("inversion_killer", params, bars, 22, ind) is None

    mirror = [(200.0 - o, 200.0 - l, 200.0 - h, 200.0 - c) for (o, h, l, c) in spec]
    bars_s = [{"t": t0 + k * 300.0, "o": o, "h": h, "l": l, "c": c}
              for k, (o, h, l, c) in enumerate(mirror)]
    sig_s = discovery.template_signal("inversion_killer", params, bars_s, 23, discovery.indicators(bars_s))
    assert sig_s is not None and sig_s["side"] == -1
    assert sig_s["stop"] > 101.5 and sig_s["stop"] > bars_s[23]["c"]

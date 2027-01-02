"""You pick: survey, best-settings planner, daily auto-update and Telegram flow (offline)."""
from __future__ import annotations

import asyncio
import inspect
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot import advisor, desk_strategies, youpick
from bot.brain import Brain, DEFAULT_ALLOUT_SYMBOLS
from bot.models import SUPPORTED_STRATEGY_MODES, UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import TelegramTradingBot

from cryptography.fernet import Fernet

CALM = {"level": "calm", "headlines": [], "note": "test"}
HIGH = {"level": "high", "headlines": ["Fed rate decision today"], "note": "test"}

BALANCED = {"style": "balanced", "goal_pct": 10, "max_loss_pct": 10, "trades_per_day": 5, "balance": 5000}
CONSERVATIVE = {"style": "conservative", "goal_pct": 5, "max_loss_pct": 5, "trades_per_day": 2, "balance": 5000}
AGGRESSIVE = {"style": "aggressive", "goal_pct": 20, "max_loss_pct": 20, "trades_per_day": 10, "balance": 5000}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"STORAGE_PATH": os.path.join(self.tmp.name, "bot.db")})
        self.env.start()
        self.brain = Brain(Path(self.tmp.name) / "brain.db")
        self.store = UserConfigStore(str(Path(self.tmp.name) / "bot.db"), CredentialCipher(Fernet.generate_key().decode()))
        self.uid = 42

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _trade(self, mode, net, r, closed_at, uid=None, executed=True):
        return self.brain.record_trade(
            user_id=uid or self.uid, allout=True, executed=executed, is_paper=True, broker="tradelocker",
            opened_at=closed_at - 60, closed_at=closed_at, symbol="EURUSD", mode=mode, tf=300, side=1,
            qty=0.1, entry=1.1, exit=1.1 + net / 1000.0, gross=net, fees=0.0, risk_money=10.0,
            r=r, exit_reason="test",
        )


class TestSurvey(unittest.TestCase):
    def test_answers_parse_and_validate(self):
        self.assertEqual(youpick.parse_answer("style", "🔥 Aggressive"), "aggressive")
        self.assertEqual(youpick.parse_answer("goal_pct", "12%"), 12.0)
        self.assertEqual(youpick.parse_answer("goal_pct", "200%"), 200.0)     # no upper limit on the goal
        self.assertEqual(youpick.parse_answer("goal_pct", "500%"), 500.0)
        self.assertEqual(youpick.parse_answer("max_loss_pct", "7.5%"), 7.5)
        self.assertEqual(youpick.parse_answer("max_loss_pct", "150"), 150.0)  # no upper limit on the loss budget
        self.assertEqual(youpick.parse_answer("trades_per_day", "6"), 6.0)
        self.assertEqual(youpick.parse_answer("balance", "$5,000"), 5000.0)
        self.assertIsNone(youpick.parse_answer("goal_pct", "abc"))
        self.assertIsNone(youpick.parse_answer("goal_pct", "0"))
        self.assertIsNone(youpick.parse_answer("goal_pct", "-5"))
        self.assertIsNone(youpick.parse_answer("max_loss_pct", "0"))
        self.assertIsNone(youpick.parse_answer("trades_per_day", "0"))
        self.assertIsNone(youpick.parse_answer("style", "wild"))
        self.assertEqual(youpick.next_field({}), "style")
        self.assertIsNone(youpick.next_field(BALANCED))
        prof = youpick.normalize_profile(BALANCED)
        self.assertEqual(prof["trades_per_day"], 5)
        self.assertEqual(prof["goal_period"], "month")
        with self.assertRaises(ValueError):
            youpick.normalize_profile({"style": "balanced"})


class TestPlanner(_Base):
    def test_ranks_all_supported_strategies_and_picks_positive_edge(self):
        plan = youpick.build_update(self.brain, self.uid, None, profile=BALANCED, world=CALM, now=1_800_000_000)
        self.assertTrue(plan["setups"])
        self.assertTrue(set(plan["setups"]) <= set(SUPPORTED_STRATEGY_MODES))
        for mode in plan["setups"]:
            info = desk_strategies.get_strategy(mode) or {}
            metrics = info.get("metrics") or {}
            self.assertGreater(float(metrics.get("profit_factor") or 0), 1.0)
            self.assertGreater(float(metrics.get("expectancy") or 0), 0.0)
        expected_tfs = sorted({int(desk_strategies.MODE_TIMEFRAMES[m]) for m in plan["setups"]})
        self.assertEqual(plan["timeframes"], expected_tfs)
        self.assertTrue(plan["symbols"])
        self.assertLessEqual(len(plan["symbols"]), len(DEFAULT_ALLOUT_SYMBOLS) or len(plan["symbols"]))
        # The optimizer looks past the 5 video-style parts: top picks come from
        # the whole researched library, including tuned 5m/15m/1h/1d setups.
        self.assertGreaterEqual(len(plan["setups"]), 2)
        self.assertEqual(plan["profile"]["style"], "balanced")

    def test_styles_change_risk_and_pick_count(self):
        plans = {
            name: youpick.build_update(self.brain, self.uid, None, profile=ans, world=CALM, now=1_800_000_000)
            for name, ans in (("conservative", CONSERVATIVE), ("balanced", BALANCED), ("aggressive", AGGRESSIVE))
        }
        self.assertEqual(len(plans["conservative"]["setups"]), 2)
        # The style pick count is the floor; the pass fit may add good setups
        # when more of them keeps the same goal and cuts the trading days.
        self.assertGreaterEqual(len(plans["balanced"]["setups"]), 3)
        self.assertLessEqual(len(plans["balanced"]["setups"]), youpick.PASS_MAX_PICKS)
        self.assertGreaterEqual(len(plans["aggressive"]["setups"]), 4)
        self.assertLessEqual(len(plans["aggressive"]["setups"]), youpick.PASS_MAX_PICKS)
        self.assertGreater(len(plans["aggressive"]["setups"]), len(plans["conservative"]["setups"]))
        for plan in plans.values():
            self.assertGreater(plan["win_day_pct"], 50.0)
            self.assertGreater(plan["payoff_ratio"], 1.0)
        for plan in plans.values():
            self.assertLessEqual(len(plan["setups"]), youpick.PASS_MAX_PICKS)
            self.assertGreaterEqual(plan["pass_pct"], youpick.PASS_MIN)      # 95% pass gate holds for every style
            self.assertLessEqual(plan["risk_pct"] * 2.0, plan["daily_loss_pct"] + 1e-9)
            self.assertLessEqual(plan["daily_loss_pct"], youpick.DAILY_LOSS_MAX)
        self.assertEqual(plans["balanced"]["trades_per_day"], 5)
        self.assertEqual(plans["balanced"]["slots"], 3)
        # Daily profit stop = a third of the goal (one day stays under 40% of the total).
        self.assertAlmostEqual(plans["balanced"]["daily_target_pct"], round(10 / 3.0, 2), places=2)
        self.assertEqual(plans["balanced"]["daily_loss_pct"], 5.0)     # half of the 10% budget
        self.assertEqual(plans["conservative"]["daily_loss_pct"], 2.5)  # half of the 5% budget
        self.assertGreater(plans["aggressive"]["est_monthly_pct"], plans["conservative"]["est_monthly_pct"])

    def test_tradeify_select_50k_has_95_pass_rate_to_hit_3k_before_2k(self):
        ans = {"style": "aggressive", "goal_pct": 6, "max_loss_pct": 4, "trades_per_day": 10, "balance": 50000}
        plan = youpick.build_update(self.brain, self.uid, None, profile=ans, world=CALM, now=1_800_000_000)
        self.assertEqual(plan["goal_pct"], 6.0)                 # +$3,000 target is kept
        self.assertEqual(plan["goal_requested"], 6.0)
        self.assertGreaterEqual(plan["pass_pct"], 95.0)         # pass gate: at least 95%
        self.assertEqual(plan["daily_loss_pct"], 2.0)           # $1,000 daily loss stop (half the $2,000 budget)
        self.assertEqual(plan["daily_target_pct"], 2.0)         # +$1,000 daily profit stop (<= 40% of +$3,000)
        self.assertLessEqual(plan["risk_pct"] * 2.0, plan["daily_loss_pct"] + 1e-9)
        self.assertIsNotNone(plan["pass_days"])
        self.assertLess(plan["pass_days"], 14.0)                # usually under three weeks
        self.assertGreaterEqual(len(plan["setups"]), 4)
        self.assertLessEqual(len(plan["setups"]), youpick.PASS_MAX_PICKS)
        self.assertEqual(plan["pass_rules"]["consistency_pct"], 40)   # Tradeify Select rule
        self.assertEqual(plan["pass_rules"]["min_days"], 3)
        for mode in plan["setups"]:
            p = youpick.PROP_DATA[mode]
            self.assertGreater(p["expectancy"], 0.0)            # fresh backtest edge must be positive
            self.assertGreaterEqual(p["trades"], youpick.PROP_MIN_TRADES)
        self.assertNotIn("last_half_hour", plan["setups"])      # failed the fresh backtest, not used
        self.assertIn("Pass check", plan["report"])
        self.assertIn(f"{plan['pass_pct']:g}%", plan["report"])
        txt = youpick.format_plan(plan)
        self.assertIn("Prop pass check", txt)
        self.assertIn("$3,000", txt)
        self.assertIn("$2,000", txt)
        self.assertIn("$1,000.00", txt)                         # daily loss stop in dollars

    def test_fresh_live_replay_updates_backtest_lab_and_curve(self):
        import json
        from bot import mainframe

        now = 1_800_000_000.0
        path = Path(self.tmp.name) / "live_backtest.json"
        qs = [-1.0, -0.5, -0.2, -0.1, 0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.7, 0.9, 1.3]
        trades = [{"t": now - 500 + i * 20, "r": qs[i % len(qs)]} for i in range(24)]
        cell = {"symbol": "NAS100", "mode": "asia_range_sweep", "tf": 300,
                "checked_at": now - 60, "n": 40, "exp_r": 0.21, "win_rate": 0.62,
                "profit_factor": 1.9, "avg_win_r": 0.55, "avg_loss_r": -0.31,
                "max_win_r": 1.4, "min_loss_r": -1.0, "window_start": now - 86400,
                "window_end": now - 120, "qs": qs, "trade_path": trades}
        path.write_text(json.dumps({"users": {"42": {"cells": {
            "NAS100|asia_range_sweep|300": cell}}}}), encoding="utf-8")
        fresh = youpick.current_prop_data(now)
        row = fresh["asia_range_sweep"]
        assert row["fresh"] is True and row["trades"] == 40 and row["expectancy"] == 0.21
        assert row["source"] == "live real-bar replay" and row["updated_at"] == now - 60
        r = mainframe.backtest_lab_payload(modes="asia_range_sweep", trials=200)
        assert r["available"] is True
        assert r["selected"][0]["fresh"] is True
        assert r["data"]["fresh_modes"] >= 1 and r["data"]["fresh_trades"] == 40
        assert r["curve_real"] is True and r["curve_source"] == "real-bar replay trades"
        assert len(r["equity_curve"]) == 25 and r["equity_curve"][1]["label"].startswith("20")
        # An old cell outside the fresh window falls back to the historical row.
        stale = youpick.current_prop_data(now + 20 * 86400)
        assert stale["asia_range_sweep"].get("fresh") is not True

    def test_broker_cell_marks_backtest_source(self):
        import json
        from bot import mainframe, youpick

        now = 1_800_000_000.0
        path = Path(self.tmp.name) / "live_backtest.json"
        qs = [-1.0, -0.4, -0.1, 0.05, 0.2, 0.3, 0.5, 0.8, 1.0, 1.2]
        cell = {"symbol": "NAS100", "mode": "asia_range_sweep", "tf": 300,
                "checked_at": now - 30, "n": 35, "exp_r": 0.18, "win_rate": 0.61,
                "profit_factor": 1.8, "window_start": now - 86400, "window_end": now - 60,
                "qs": qs, "data_source": "broker candles + live broker spread",
                "broker_fills": True, "broker_spread": 0.4}
        path.write_text(json.dumps({"users": {"42": {"cells": {
            "NAS100|asia_range_sweep|300": cell}}}}), encoding="utf-8")
        fresh = youpick.fresh_prop_modes(now)
        row = fresh["asia_range_sweep"]
        assert row["source"] == "broker candles + live broker spread"
        assert row["data_sources"] == ["broker candles + live broker spread"]
        r = mainframe.backtest_lab_payload(modes="asia_range_sweep", trials=200)
        assert r["selected"][0]["source"] == "broker candles + live broker spread"
        assert "broker's candles with live spread" in r["note"]

    def test_daily_stats_measures_up_days_and_win_loss_day_size(self):
        st = youpick._daily_stats([0.04, 0.02, -0.02, 0.0, -0.01], 5.0)
        self.assertAlmostEqual(st["win_day_pct"], 40.0, places=1)
        self.assertAlmostEqual(st["flat_day_pct"], 20.0, places=1)
        self.assertAlmostEqual(st["avg_win_day_pct"], 3.0, places=2)
        self.assertAlmostEqual(st["avg_loss_day_pct"], -1.5, places=2)
        self.assertAlmostEqual(st["payoff_ratio"], 2.0, places=3)
        self.assertAlmostEqual(st["day_pf"], 2.0, places=3)
        self.assertAlmostEqual(st["worst_day_pct"], -2.0, places=2)
        self.assertGreater(st["daily_score"], 0.0)
        empty = youpick._daily_stats([], 5.0)
        self.assertEqual(empty["win_day_pct"], 0.0)

    def test_plan_states_daily_goal_and_old_price_evidence(self):
        plan = youpick.build_update(self.brain, self.uid, None, profile=BALANCED, world=CALM, now=1_800_000_000)
        self.assertEqual(plan["goal_statement"], youpick.GOAL_TEXT)
        self.assertIn("up days", plan["goal_statement"])
        self.assertIn("loss days", plan["goal_statement"])
        self.assertEqual(plan["daily_goal"]["win_day_goal_pct"], youpick.DAILY_WIN_DAY_GOAL)
        self.assertGreaterEqual(plan["win_day_pct"], 50.0)
        self.assertGreater(plan["payoff_ratio"], 1.0)
        self.assertGreater(plan["daily_score"], 0.0)
        ev = plan["backtest_evidence"]
        self.assertIn("poi_limit", ev)
        self.assertTrue(ev["poi_limit"]["robust_pairs"])
        self.assertGreater(ev["poi_limit"]["daily"]["win_day_pct"], 0.0)
        self.assertIn("old cached", ev["source"].lower())
        txt = youpick.format_plan(plan)
        self.assertIn("Daily curve check", txt)
        self.assertIn("Old-price POI limit check", txt)
        self.assertIn("Goal: ", txt)

    def test_live_daily_curve_cuts_risk_after_five_weak_days(self):
        self.store.save_user_config(self.uid, UserConfig())
        base = 1_800_000_000
        first = youpick.run_profile_update(self.store, self.brain, self.uid, CONSERVATIVE,
                                           world=CALM, now=base)
        mode = first["setups"][0]
        for d in range(6):
            net = 10.0 if d == 0 else -20.0
            self._trade(mode, net=net, r=net / 10.0, closed_at=base + d * 86400 + 3600)
        nxt = youpick.build_update(self.brain, self.uid, None, world=CALM, now=base + 8 * 86400)
        self.assertIn("Recent daily curve is below the goal", " ".join(nxt["reasons"]))
        self.assertLess(nxt["risk_pct"], first["risk_pct"])
        self.assertAlmostEqual(nxt["risk_pct"], round(max(youpick.MIN_RISK, first["risk_pct"] * 0.8), 2), places=2)
        self.assertEqual(nxt["progress"]["daily"]["days"], 6)

    def test_forex_prop_profile_keeps_95_pass_rate(self):
        ans = {"style": "balanced", "goal_pct": 10, "max_loss_pct": 10, "trades_per_day": 10, "balance": 100000}
        plan = youpick.build_update(self.brain, self.uid, None, profile=ans, world=CALM, now=1_800_000_000)
        self.assertEqual(plan["goal_pct"], 10.0)                # FTMO-style +10% target kept
        self.assertEqual(plan["daily_loss_pct"], 5.0)           # 5% daily stop
        self.assertGreaterEqual(plan["pass_pct"], 95.0)
        self.assertIsNotNone(plan["pass_days"])
        self.assertLess(plan["pass_days"], 21.0)

    def test_goal_200_keeps_95_pass_rate_by_lowering_target(self):
        ans = {"style": "aggressive", "goal_pct": 200, "max_loss_pct": 20, "trades_per_day": 10, "balance": 5000}
        plan = youpick.build_update(self.brain, self.uid, None, profile=ans, world=CALM, now=1_800_000_000)
        self.assertEqual(plan["goal_requested"], 200.0)         # the typed goal is accepted and remembered
        self.assertGreaterEqual(plan["pass_pct"], 95.0)
        self.assertLess(plan["goal_pct"], 200.0)                # no 95% pass chance at +200% with a 20% budget
        self.assertGreater(plan["goal_pct"], 20.0)              # but a much bigger safe target than the old 20%
        self.assertTrue(any("+200%" in r and "95%" in r for r in plan["reasons"]))
        self.assertEqual(plan["daily_loss_pct"], 10.0)          # daily stop = half the 20% budget
        self.assertAlmostEqual(plan["daily_target_pct"], round(plan["goal_pct"] / 3.0, 2), places=2)
        self.assertIsNotNone(plan["pass_days"])
        self.assertLess(plan["pass_days"], 63.0)
        self.assertLessEqual(plan["risk_pct"] * 2.0, plan["daily_loss_pct"] + 1e-9)

    def test_big_loss_budget_is_accepted_and_capped_at_account(self):
        ans = {"style": "aggressive", "goal_pct": 200, "max_loss_pct": 150, "trades_per_day": 10, "balance": 5000}
        self.assertEqual(youpick.normalize_profile(ans)["max_loss_pct"], 150.0)
        plan = youpick.build_update(self.brain, self.uid, None, profile=ans, world=CALM, now=1_800_000_000)
        self.assertEqual(plan["max_loss_pct"], 100.0)        # never more than the whole account
        self.assertTrue(any("100%" in r for r in plan["reasons"]))
        self.assertGreaterEqual(plan["pass_pct"], 95.0)      # still keeps the 95% pass rate
        self.assertEqual(plan["daily_loss_pct"], 10.0)       # daily stop = half the budget, capped at 10%
        self.assertLessEqual(plan["risk_pct"], 5.0)          # half of the 10% daily stop
        self.assertEqual(plan["goal_pct"], 200.0)             # 100% budget + 8 setups makes +200% hold 95%
        self.assertAlmostEqual(plan["daily_target_pct"], round(200.0 / 3.0, 2), places=2)

    def test_high_impact_news_cuts_risk_and_keeps_goal(self):
        calm = youpick.build_update(self.brain, self.uid, None, profile=BALANCED, world=CALM, now=1_800_000_000)
        high = youpick.build_update(self.brain, self.uid, None, profile=BALANCED, world=HIGH, now=1_800_000_000)
        self.assertAlmostEqual(high["risk_pct"], round(calm["risk_pct"] * 0.5, 2), places=2)
        self.assertEqual(high["trades_per_day"], calm["trades_per_day"])   # trade cap stays
        self.assertEqual(high["goal_pct"], calm["goal_pct"])               # goal stays
        self.assertGreaterEqual(high["pass_pct"], 95.0)
        self.assertEqual(high["world"]["level"], "high")
        self.assertTrue(any("High-impact news" in r for r in high["reasons"]))

    def test_world_news_classifier(self):
        self.assertEqual(youpick.classify_world([])["level"], "unknown")
        self.assertEqual(youpick.classify_world(["Gold ticks higher in quiet trade"])["level"], "calm")
        self.assertEqual(youpick.classify_world(["FOMC rate decision today: what to expect"])["level"], "high")
        self.assertEqual(youpick.classify_world(["Stocks plunge as selloff deepens"])["level"], "high")
        # Preview, forecast and opinion headlines are not trade triggers.
        self.assertEqual(youpick.classify_world(["S&P500 Forecast: SPX slips ahead of the FOMC rate decision & Nvidia filing deadline"])["level"], "calm")
        self.assertEqual(youpick.classify_world(["'Every interest-rate decision is live': Macklem on monetary policy in a volatile world"])["level"], "calm")
        self.assertEqual(youpick.classify_world(["CPI report released: inflation 3.1%"])["level"], "high")
        risk = youpick.world_risk(1_800_000_000, fetch=lambda q, limit=8: [{"title": "Fed decision preview"}],
                                  use_cache=False)
        self.assertEqual(risk["level"], "calm")
        live = youpick.world_risk(1_800_000_000, fetch=lambda q, limit=8: [{"title": "Fed decision today: rates held"}],
                                  use_cache=False)
        self.assertEqual(live["level"], "high")
        empty = youpick.world_risk(1_800_000_000, fetch=lambda q, limit=8: [], use_cache=False)
        self.assertEqual(empty["level"], "unknown")


class TestApplyAndDaily(_Base):
    def test_profile_update_applies_settings_risk_and_auto(self):
        self.store.save_user_config(self.uid, UserConfig())
        plan = youpick.run_profile_update(self.store, self.brain, self.uid, BALANCED, world=CALM, now=1_800_000_000)
        s = self.brain.settings(self.uid)
        ao = s["allout"]
        self.assertTrue(ao["on"])
        self.assertEqual(ao["setups"], plan["setups"])
        self.assertEqual(ao["timeframes"], plan["timeframes"])
        self.assertTrue(ao["timeframes_custom"])
        self.assertEqual(ao["min_pf"], 0.0)
        self.assertEqual(ao["scope"], "all")
        self.assertEqual(ao["slots"], plan["slots"])
        cfg = self.store.get_user_config(self.uid)
        self.assertEqual(cfg.strategy.risk_mode, "pct")
        self.assertEqual(cfg.strategy.risk_value, plan["risk_pct"])
        self.assertAlmostEqual(cfg.strategy.min_risk_percent, round(plan["risk_pct"] * 0.25, 2), places=2)
        self.assertAlmostEqual(cfg.strategy.max_risk_percent, min(5.0, round(plan["risk_pct"] * 2.0, 2)), places=2)
        self.assertEqual(cfg.strategy.daily_loss_mode, "pct")
        self.assertEqual(cfg.strategy.daily_loss_value, plan["daily_loss_pct"])
        self.assertEqual(cfg.strategy.daily_target_mode, "pct")
        self.assertEqual(cfg.strategy.daily_target_value, plan["daily_target_pct"])
        self.assertEqual(cfg.strategy.max_trades_per_day, 5)
        self.assertEqual(cfg.strategy.max_trades_per_session, 5)
        yp = s["youpick"]
        self.assertTrue(yp["on"])
        self.assertEqual(yp["profile"]["style"], "balanced")
        self.assertEqual(yp["last_day"], "2027-01-15")
        self.assertEqual(yp["start_ts"], 1_800_000_000)
        self.assertIn("You pick plan 2027-01-15 UTC", yp["last_report"])
        self.assertIn("Vetted: Balanced", yp["last_report"])
        self.assertFalse(yp["halted"])
        self.assertTrue(yp["history"])
        self.assertEqual(self.brain.decisions(self.uid, 1)[0]["kind"], "youpick")

    def test_daily_update_runs_once_a_day(self):
        self.store.save_user_config(self.uid, UserConfig())
        youpick.run_profile_update(self.store, self.brain, self.uid, BALANCED, world=CALM, now=1_800_000_000)
        self.assertFalse(youpick.due(self.brain, self.uid, now=1_800_001_000))      # same day
        self.assertTrue(youpick.due(self.brain, self.uid, now=1_800_086_400))       # next day
        plan = youpick.run_daily_update(self.store, self.brain, self.uid, world=CALM, now=1_800_086_400)
        yp = self.brain.settings(self.uid)["youpick"]
        self.assertEqual(yp["last_day"], "2027-01-16")
        self.assertEqual(yp["plan"]["day"], "2027-01-16")
        self.assertEqual(plan["changes"], [])
        self.assertEqual(yp["start_ts"], 1_800_000_000)                            # progress is kept
        self.assertFalse(youpick.due(self.brain, self.uid, now=1_800_090_000))
        self.assertEqual(len(yp["history"]), 2)

        # Turning it off stops the auto-update.
        youpick.set_auto(self.brain, self.uid, False)
        self.assertFalse(youpick.due(self.brain, self.uid, now=1_800_172_800))

    def test_losing_setup_is_replaced_and_drawdown_cuts_risk(self):
        self.store.save_user_config(self.uid, UserConfig())
        first = youpick.run_profile_update(self.store, self.brain, self.uid, BALANCED, world=CALM, now=1_800_000_000)
        loser = first["setups"][0]
        # 16 real losing trades on one picked setup, plus a 45% loss-budget drawdown.
        budget = BALANCED["balance"] * BALANCED["max_loss_pct"] / 100.0
        for i in range(16):
            self._trade(loser, net=-budget * 0.45 / 16.0, r=-0.2, closed_at=1_800_010_000 + i)
        plan = youpick.run_daily_update(self.store, self.brain, self.uid, world=CALM, now=1_800_086_400)
        self.assertNotIn(loser, plan["setups"])
        self.assertTrue(any("removed " + loser in c for c in plan["changes"]))
        self.assertLess(plan["risk_pct"], first["risk_pct"])     # 45% of budget used -> 0.75x
        self.assertTrue(any("Loss budget is 45% used" in r for r in plan["reasons"]))
        self.assertIn(f"Since the plan started: 16 trades, net $-", plan["report"])

    def test_loss_budget_halts_trading(self):
        self.store.save_user_config(self.uid, UserConfig())
        youpick.run_profile_update(self.store, self.brain, self.uid, BALANCED, world=CALM, now=1_800_000_000)
        self._trade("asia_range_sweep", net=-600.0, r=-3.0, closed_at=1_800_010_000)   # budget is $500
        plan = youpick.run_daily_update(self.store, self.brain, self.uid, world=CALM, now=1_800_086_400)
        self.assertTrue(plan["halted"])
        self.assertEqual(plan["risk_pct"], youpick.MIN_RISK)
        self.assertEqual(plan["trades_per_day"], 1)
        self.assertEqual(plan["slots"], 1)
        self.assertTrue(any("Loss budget reached" in r for r in plan["reasons"]))
        self.assertFalse(youpick.due(self.brain, self.uid, now=1_800_172_800))
        self.assertTrue(self.brain.settings(self.uid)["youpick"]["halted"])

    def test_journal_shows_youpick_auto_changes(self):
        now = time.time()
        youpick.run_profile_update(self.store, self.brain, self.uid, BALANCED, world=CALM, now=now)
        text = advisor.build_daily_reset_review(self.uid)
        self.assertIn("You pick (auto):", text)
        self.assertIn("Vetted: Balanced", text)


# ------------------------------------------------------------------ Telegram ---

class _Query:
    def __init__(self, data):
        self.data = data
        self.message = types.SimpleNamespace(chat_id=111, message_id=1)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _Msg:
    def __init__(self):
        self.reply_text = AsyncMock()


class _Update:
    def __init__(self, data=None):
        self.effective_user = types.SimpleNamespace(id=111)
        self.effective_chat = types.SimpleNamespace(id=111)
        self.message = _Msg()
        self.effective_message = self.message
        self.callback_query = _Query(data) if data else None


class _Ctx:
    def __init__(self, args=None):
        self.args = list(args or [])
        self.user_data = {}


class _Manager:
    def __init__(self):
        self.events = []
        self.running = False
        self.stops = 0

    async def apply_settings_change(self, uid, change):
        self.events.append("off")
        try:
            res = change()
            if inspect.isawaitable(res):
                res = await res
        finally:
            self.events.append("on")
        return res, ""

    def status(self, uid):
        return types.SimpleNamespace(running=self.running)

    async def stop(self, uid):
        self.running = False
        self.stops += 1
        return "stopped"


class TestTelegramFlow(_Base):
    def _bot(self):
        bot = object.__new__(TelegramTradingBot)
        bot._store = self.store
        bot._manager = _Manager()
        bot._live_dashboards = {}
        bot._live_pending = {}
        return bot

    def _cb(self, bot, ctx, data):
        upd = _Update(data)
        asyncio.run(TelegramTradingBot._menu_callback(bot, upd, ctx))
        return upd.callback_query.edit_message_text.await_args_list

    def test_survey_buttons_vet_user_then_apply_with_bot_off_and_on(self):
        bot = self._bot()
        ctx = _Ctx()
        calls = self._cb(bot, ctx, "youpick:start")
        self.assertIn("survey (1/5)", calls[-1].args[0])
        self.assertIn("How do you want me to trade", calls[-1].args[0])
        with patch.object(youpick, "world_risk", return_value=CALM):
            for data in ("youpick:ans:style:balanced", "youpick:ans:goal_pct:10",
                         "youpick:ans:max_loss_pct:10", "youpick:ans:trades_per_day:5",
                         "youpick:ans:balance:5000"):
                calls = self._cb(bot, ctx, data)
        self.assertEqual(bot._manager.events, ["off", "on"])
        final = calls[-1].args[0]
        self.assertIn("You pick — best equity curve", final)
        self.assertIn("Style: Balanced", final)
        self.assertIn("Auto-update: ON", final)
        self.assertIn("Risk per trade:", final)
        s = self.brain.settings(111)
        self.assertTrue(s["youpick"]["on"])
        self.assertEqual(s["youpick"]["profile"]["style"], "balanced")
        self.assertTrue(s["allout"]["setups"])
        self.assertNotIn("youpick_survey", ctx.user_data)

    def test_survey_typed_answer_and_invalid_text(self):
        bot = self._bot()
        ctx = _Ctx()
        self._cb(bot, ctx, "youpick:start")
        self._cb(bot, ctx, "youpick:ans:style:balanced")
        calls = self._cb(bot, ctx, "youpick:type:goal_pct")
        self.assertEqual(calls[-1].args[0], "✏️ What % gain do you want per month?\nType any number from 0.5 up — no upper limit (for example 12 or 200).")
        self.assertEqual(ctx.user_data["youpick_survey"]["step"], "goal_pct")
        upd = _Update()
        handled = asyncio.run(TelegramTradingBot._handle_youpick_text(bot, upd, ctx, "not a number"))
        self.assertTrue(handled)
        self.assertIn("not valid", upd.message.reply_text.await_args_list[-1].args[0])
        upd = _Update()
        handled = asyncio.run(TelegramTradingBot._handle_youpick_text(bot, upd, ctx, "12%"))
        self.assertTrue(handled)
        self.assertEqual(ctx.user_data["youpick_survey"]["answers"]["goal_pct"], 12.0)
        self.assertEqual(ctx.user_data["youpick_survey"]["step"], "")
        self.assertIn("How much of your balance", upd.message.reply_text.await_args_list[-1].args[0])

    def test_daily_tick_updates_youpick_once_and_keeps_bot_flow(self):
        self.store.save_user_config(111, UserConfig())
        youpick.run_profile_update(self.store, self.brain, 111, BALANCED, world=CALM, now=1_800_000_000)
        self.brain.update_settings(111, {"daily": {"on": False}})   # isolate the You pick update
        bot = self._bot()
        bot._manager.running = True
        with patch.object(youpick, "world_risk", return_value=CALM):
            asyncio.run(TelegramTradingBot._daily_plan_tick(bot))
        self.assertEqual(bot._manager.events, ["off", "on"])
        yp = self.brain.settings(111)["youpick"]
        self.assertEqual(yp["last_day"], youpick.day_key())
        self.assertIn("No setting changes today.", yp["last_report"])
        # Second tick the same day does nothing.
        with patch.object(youpick, "world_risk", return_value=CALM):
            asyncio.run(TelegramTradingBot._daily_plan_tick(bot))
        self.assertEqual(bot._manager.events, ["off", "on"])

    def test_daily_tick_stops_bot_when_loss_budget_is_hit(self):
        self.store.save_user_config(111, UserConfig())
        youpick.run_profile_update(self.store, self.brain, 111, BALANCED, world=CALM,
                                   now=time.time() - 16 * 3600)
        self._trade("asia_range_sweep", net=-600.0, r=-3.0, closed_at=time.time() - 3600, uid=111)
        youpick.set_auto(self.brain, 111, True)
        yp = self.brain.settings(111)["youpick"]
        yp["last_day"] = "2000-01-01"
        yp["halted"] = False
        self.brain.update_settings(111, {"youpick": yp, "daily": {"on": False}, "deep_permission": True})
        bot = self._bot()
        bot._manager.running = True
        with patch.object(youpick, "world_risk", return_value=CALM):
            asyncio.run(TelegramTradingBot._daily_plan_tick(bot))
        self.assertEqual(bot._manager.events, ["off", "on"])
        self.assertEqual(bot._manager.stops, 1)
        self.assertTrue(self.brain.settings(111)["youpick"]["halted"])

    def test_daily_tick_asks_before_stopping_bot_when_loss_budget_is_hit(self):
        self.store.save_user_config(111, UserConfig())
        youpick.run_profile_update(self.store, self.brain, 111, BALANCED, world=CALM,
                                   now=time.time() - 16 * 3600)
        self._trade("asia_range_sweep", net=-600.0, r=-3.0, closed_at=time.time() - 3600, uid=111)
        youpick.set_auto(self.brain, 111, True)
        yp = self.brain.settings(111)["youpick"]
        yp["last_day"] = "2000-01-01"
        yp["halted"] = False
        self.brain.update_settings(111, {"youpick": yp, "daily": {"on": False}})
        bot = self._bot()
        bot._manager.running = True
        with patch.object(youpick, "world_risk", return_value=CALM):
            asyncio.run(TelegramTradingBot._daily_plan_tick(bot))
        self.assertEqual(bot._manager.stops, 0)
        self.assertFalse(self.brain.settings(111)["youpick"]["halted"])
        pending = self.brain.pending_approvals(111)
        self.assertEqual(len(pending), 1)
        self.assertIn("You pick daily update would change", pending[0]["reason"])
        self.assertIn("halted", pending[0]["reason"].lower())

    def test_commands_show_and_off(self):
        bot = self._bot()
        upd = _Update()
        asyncio.run(TelegramTradingBot._youpick_command(bot, upd, _Ctx()))
        self.assertIn("survey (1/5)", upd.message.reply_text.await_args_list[-1].args[0])

        self.store.save_user_config(111, UserConfig())
        youpick.run_profile_update(self.store, self.brain, 111, BALANCED, world=CALM, now=1_800_000_000)
        upd = _Update()
        asyncio.run(TelegramTradingBot._youpick_command(bot, upd, _Ctx(["off"])))
        txt = upd.message.reply_text.await_args_list[-1].args[0]
        self.assertIn("Auto-update: OFF", txt)
        self.assertFalse(self.brain.settings(111)["youpick"]["on"])
        upd = _Update()
        asyncio.run(TelegramTradingBot._youpick_command(bot, upd, _Ctx(["show"])))
        self.assertIn("You pick — best equity curve", upd.message.reply_text.await_args_list[-1].args[0])

    def test_handler_is_registered(self):
        bot = TelegramTradingBot("123:ABC", self.store, _Manager())
        commands = set()
        for handlers in bot._app.handlers.values():
            for handler in handlers:
                for cmd in getattr(handler, "commands", None) or ():
                    commands.add(str(cmd))
        self.assertIn("youpick", commands)
        self.assertIn("/youpick", TelegramTradingBot._help_text())


if __name__ == "__main__":
    unittest.main()

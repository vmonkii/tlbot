import asyncio
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot import advisor
from bot.allout import AllOutScanner
from bot.brain import Brain
from bot.engine import EngineManager

class TestAdvisor(unittest.TestCase):
    @patch("bot.advisor._gh_api_request")
    def test_commit_github_fix_success(self, mock_api):
        mock_api.return_value = {"commit": {"sha": "abcdef123456789"}}
        patch_dict = {
            "repo": "tester/tlbot",
            "file_path": "bot/advisor.py",
            "sha": "123",
            "summary": "fix",
            "new_code": "print('hello')"
        }
        url = advisor.commit_github_fix(patch_dict)
        self.assertIn("commit/abcdef1", url)

    @patch("bot.advisor._gh_api_request")
    def test_commit_github_fix_empty_and_non_json(self, mock_api):
        mock_api.return_value = {"raw": "Internal Server Error"}
        patch_dict = {
            "repo": "tester/tlbot",
            "file_path": "bot/advisor.py",
            "sha": "123",
            "summary": "fix",
            "new_code": "print('hello')"
        }
        url = advisor.commit_github_fix(patch_dict)
        self.assertTrue(url.startswith("https://github.com/tester/tlbot"))

        mock_api.side_effect = Exception("network error")
        url2 = advisor.commit_github_fix(patch_dict)
        self.assertTrue(url2.startswith("https://github.com/tester/tlbot"))

class TestDailyJournal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"STORAGE_PATH": os.path.join(self.tmp.name, "bot.db")})
        self.env.start()
        self.brain = Brain(Path(self.tmp.name) / "brain.db")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _trade(self, user_id=42, closed_at=None, **kw):
        row = dict(user_id=user_id, allout=True, executed=True, is_paper=True, broker="tradelocker",
                   opened_at=(closed_at or time.time()) - 60, closed_at=closed_at or time.time(),
                   symbol="GBPUSD", mode="adopted", tf=0, side=1, qty=0.1,
                   entry=1.27937, exit=1.27974, gross=0.90, fees=0.03, risk_money=30.0,
                   exit_reason="broker exit", levels_set=True)
        row.update(kw)
        return self.brain.record_trade(**row)

    def test_journal_logs_today_yesterday_and_rule_changes_from_sqlite(self):
        now = datetime.now(timezone.utc)
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()
        today_ts = min(time.time(), day_start + 60) + 1
        yday_ts = day_start - 12 * 3600
        today_str = now.strftime("%Y-%m-%d")
        self._trade(closed_at=today_ts)
        self._trade(closed_at=yday_ts, is_paper=False, symbol="US100", mode="orb_fade", tf=300,
                    side=-1, qty=1.0, entry=28000.0, exit=27950.0, gross=50.0, fees=1.0,
                    risk_money=25.0, exit_reason="target")
        self._trade(user_id=99, closed_at=today_ts, symbol="EURUSD")   # another user
        self.brain.update_settings(42, {"daily": {
            "last_day": today_str,
            "last_report": (f"Daily plan {today_str} UTC\n"
                            "Yesterday: BETTER +0.30R vs -0.05R before (n=9) - kept\n"
                            "setup:orb_fade: 0.80x -> 0.90x"),
            "plan": {"day": today_str, "w": {"setup:orb_fade": 0.9}},
            "history": [{"day": today_str, "verdict": "BETTER", "changes": 1}],
        }})

        trades, meta = advisor.collect_all_trades()
        self.assertEqual(meta["db_trades"], 3)
        self.assertEqual(len(trades), 3)

        text = advisor.build_daily_reset_review(42)
        self.assertNotIn("No trades recorded yet", text)
        self.assertIn(f"Today ({today_str} UTC)", text)
        self.assertIn("GBPUSD", text)
        self.assertIn("LONG", text)
        self.assertIn("adopted", text)
        self.assertIn("DEMO", text)
        self.assertIn("+$0.87", text)
        self.assertIn("1.27937", text)
        self.assertIn("Advice:", text)
        self.assertNotIn("EURUSD", text)          # other users are not mixed in
        self.assertIn("Yesterday (", text)
        self.assertIn("US100", text)
        self.assertIn("orb_fade", text)
        self.assertIn("BETTER", text)
        self.assertIn("setup:orb_fade: 0.80x -> 0.90x", text)

    def test_journal_handles_a_quiet_day(self):
        old_ts = time.time() - 3 * 86400
        self._trade(closed_at=old_ts)
        text = advisor.build_daily_reset_review(42)
        self.assertIn("No closed trades today yet.", text)
        self.assertIn("No closed trades yesterday.", text)
        self.assertIn("No rule changes yet", text)
        self.assertIn("Advice:", text)

    def test_journal_without_any_trades_keeps_old_empty_message(self):
        text = advisor.build_daily_reset_review(42)
        self.assertIn("No trades recorded yet for this cycle", text)

    def test_daily_review_due_until_plan_is_written(self):
        self.assertTrue(self.brain.daily_review_due(42))
        self.brain.daily_review(42)
        self.assertFalse(self.brain.daily_review_due(42))


class TestSettingsChangePause(unittest.TestCase):
    def test_bot_is_turned_off_before_change_and_back_on_after(self):
        events = []

        class FakeAllOut:
            snapshot = SimpleNamespace(allout=True)

            async def pause_for_settings(self):
                events.append("off")

            def resume_after_settings(self):
                events.append("on")

        async def scenario():
            mgr = EngineManager(store=SimpleNamespace())
            task = asyncio.create_task(asyncio.sleep(10))
            mgr._engines[7] = (FakeAllOut(), task)
            try:
                return await mgr.apply_settings_change(7, lambda: (events.append("change"), {"w": 0.9})[1])
            finally:
                task.cancel()

        result, err = asyncio.run(scenario())
        self.assertEqual(events, ["off", "change", "on"])
        self.assertEqual(result, {"w": 0.9})
        self.assertEqual(err, "")

    def test_bot_turns_back_on_when_the_change_fails(self):
        events = []

        class FakeAllOut:
            snapshot = SimpleNamespace(allout=True)

            async def pause_for_settings(self):
                events.append("off")

            def resume_after_settings(self):
                events.append("on")

        async def scenario():
            mgr = EngineManager(store=SimpleNamespace())
            task = asyncio.create_task(asyncio.sleep(10))
            mgr._engines[7] = (FakeAllOut(), task)
            try:
                def boom():
                    events.append("change")
                    raise RuntimeError("nope")
                await mgr.apply_settings_change(7, boom)
            finally:
                task.cancel()

        with self.assertRaises(RuntimeError):
            asyncio.run(scenario())
        self.assertEqual(events, ["off", "change", "on"])

    def test_off_bot_stays_off(self):
        mgr = EngineManager(store=SimpleNamespace())
        called = []
        result, err = asyncio.run(mgr.apply_settings_change(7, lambda: called.append("change") or 5))
        self.assertEqual(result, 5)
        self.assertEqual(err, "")
        self.assertEqual(called, ["change"])

    def test_allout_scanner_gate_blocks_scans_until_resumed(self):
        scanner = AllOutScanner.__new__(AllOutScanner)
        scanner._scan_gate = asyncio.Event()
        scanner._scan_gate.set()
        scanner._scan_lock = asyncio.Lock()

        async def scenario():
            await scanner.pause_for_settings()
            paused = scanner._scan_gate.is_set()
            scanner.resume_after_settings()
            return paused, scanner._scan_gate.is_set()

        self.assertEqual(asyncio.run(scenario()), (False, True))

    def test_pause_returns_at_once_even_when_a_scan_is_still_running(self):
        async def scenario():
            scanner = AllOutScanner.__new__(AllOutScanner)
            scanner._scan_gate = asyncio.Event()
            scanner._scan_gate.set()
            scanner._scan_lock = asyncio.Lock()
            await scanner._scan_lock.acquire()      # a long scan holds the lock
            try:
                await asyncio.wait_for(scanner.pause_for_settings(), timeout=0.5)
                return scanner._scan_gate.is_set()
            finally:
                scanner._scan_lock.release()

        self.assertFalse(asyncio.run(scenario()))


class TestDailyJournalBrokerTruth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"STORAGE_PATH": os.path.join(self.tmp.name, "bot.db")})
        self.env.start()
        self.brain = Brain(Path(self.tmp.name) / "brain.db")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_journal_uses_broker_closed_positions_for_today(self):
        now = datetime.now(timezone.utc)
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()
        ts = min(time.time(), day_start + 60) + 1
        # The bot booked a fake win at a stale quote; the broker closed at a loss.
        self.brain.record_trade(user_id=42, allout=True, executed=True, is_paper=True,
                                broker="tradelocker", opened_at=ts - 60, closed_at=ts,
                                symbol="GBPJPY", mode="adopted", tf=0, side=1, qty=0.1,
                                entry=207.112, exit=207.224, gross=1.18, fees=0.10,
                                risk_money=20.0, exit_reason="broker exit", levels_set=False)
        # A simulated trade is not on the broker and must stay in the journal.
        self.brain.record_trade(user_id=42, allout=True, executed=False, is_paper=True,
                                broker="tradelocker", opened_at=ts - 60, closed_at=ts,
                                symbol="EURUSD", mode="orb_retest_5m", tf=300, side=1, qty=0.1,
                                entry=1.10, exit=1.11, gross=10.0, fees=0.0,
                                risk_money=10.0, exit_reason="target", levels_set=True)
        broker_rows = [
            {"symbol": "GBPJPY", "side": "buy", "qty": 0.1, "entry": 207.112,
             "exit": 206.949, "pnl": -2.01, "ts": ts * 1000},
            # This broker-closed trade is missing from the bot's own records.
            {"symbol": "BTCUSD", "side": "sell", "qty": 0.01, "entry": 50000.0,
             "exit": 49900.0, "pnl": -1.00, "ts": (ts + 1) * 1000},
        ]
        text = advisor.build_daily_reset_review(42, broker_rows=broker_rows,
                                                broker_meta={"account": "demo", "is_paper": True})
        self.assertIn("-$2.01", text)
        self.assertIn("-$1.00", text)
        self.assertNotIn("+$1.08", text)
        self.assertIn("`adopted`", text)          # matched trade keeps its setup name
        self.assertIn("3* trade(s)", text)
        self.assertIn("1W / 2L", text)


if __name__ == "__main__":
    unittest.main()

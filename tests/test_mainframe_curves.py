"""Mainframe equity/profit curves over time: account vs bot."""
from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import account_report, mainframe
from bot.brain import Brain
from bot.engine import StatusSnapshot


def test_account_equity_points_are_time_based_with_net_profit_and_swap():
    now = 1_800_000_000.0
    rows = [
        {"symbol": "XAUUSD", "pnl": 10.0, "fee": 1.0, "swap": 0.5,
         "ts": int((now - 300) * 1000)},
        {"symbol": "EURUSD", "pnl": -4.0, "fee": 0.5, "swap": 0.0,
         "ts": int((now - 200) * 1000)},
    ]
    pts = account_report.equity_curve_points(rows, balance=105.0, equity=106.0, now=now)
    assert len(pts) == 3
    assert [p["t"] for p in pts] == sorted(p["t"] for p in pts)
    assert pts[0]["profit"] == pytest.approx(8.5) and pts[0]["fees"] == pytest.approx(1.5)
    assert pts[1]["profit"] == pytest.approx(4.0)
    assert pts[-1]["current"] is True and pts[-1]["equity"] == pytest.approx(106.0)
    assert pts[-1]["profit"] == pytest.approx(4.0)
    profit_pts = account_report.profit_curve_points(pts)
    assert [p["profit"] for p in profit_pts] == [p["profit"] for p in pts]


def test_snapshot_keeps_legacy_curve_and_adds_time_curves(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    now = time.time()
    rows = [
        {"symbol": "XAUUSD", "side": "buy", "qty": Decimal("1"), "entry": Decimal("100"),
         "exit": Decimal("101"), "pnl": Decimal("10.0"), "fee": Decimal("1.0"),
         "swap": Decimal("0.5"), "ts": int((now - 300) * 1000)},
        {"symbol": "XAUUSD", "side": "buy", "qty": Decimal("1"), "entry": Decimal("101"),
         "exit": Decimal("100"), "pnl": Decimal("-4.0"), "fee": Decimal("0.5"),
         "swap": Decimal("0.0"), "ts": int((now - 100) * 1000)},
    ]
    state = {"balance": "105.5", "projectedBalance": "106.0"}
    info = {"fills": None, "names": {}, "orders_error": None, "open_pnl": None}
    cfg = SimpleNamespace(credentials={"environment": "demo"}, account_id="200", broker="tradelocker")
    monkeypatch.setattr(account_report, "_read", lambda *a, **k: ("ACC", rows, state, info))
    snap = account_report.account_snapshot(cfg, ttl=0)
    assert snap["equity_curve"][-1] == pytest.approx(6.0)  # legacy gross curve kept
    assert snap["equity_points"] and snap["profit_points"]
    assert snap["equity_points"][-1]["equity"] == pytest.approx(106.0)
    assert snap["equity_curve_points"] == snap["equity_points"]
    assert snap["profit_curve"] == snap["profit_points"]
    assert snap["equity_points"][0]["t"] < snap["equity_points"][-1]["t"]


def _fake_env(tmp_path, monkeypatch, broker="tradelocker"):
    now = time.time()
    brain = Brain(tmp_path / "brain.db")
    for i, (sym, net) in enumerate([("XAUUSD", 10.0), ("EURUSD", -4.0), ("XAUUSD", 6.0)]):
        brain.record_trade(user_id=1, opened_at=now - 1000 + i * 100,
                           closed_at=now - 900 + i * 100, symbol=sym, broker="paper",
                           is_paper=True, mode="chart_setup", tf=300, side=1, qty=1.0,
                           entry=100.0, exit=101.0, gross=net, fees=0.0, net=net,
                           risk_money=10.0, r=net / 10.0, exit_reason="target",
                           allout=True, executed=False)
    cfg = SimpleNamespace(broker=broker, account_id="200",
                          credentials={"environment": "demo"} if broker == "tradelocker" else {},
                          strategy=None)
    store = SimpleNamespace(_db_path=str(tmp_path / "bot.db"),
                            get_user_config=lambda _uid: cfg)
    mgr = SimpleNamespace(status=lambda _uid: StatusSnapshot(
        running=True, symbol="XAUUSD", account_balance=512.0))
    monkeypatch.setattr(mainframe, "_uid", lambda: 1)
    monkeypatch.setattr(mainframe, "_ctx", {"store": store, "manager": mgr})
    return now, cfg


def test_state_has_separate_account_and_bot_curves_on_broker_account(tmp_path, monkeypatch):
    now, _cfg = _fake_env(tmp_path, monkeypatch, broker="tradelocker")
    pts = account_report.equity_curve_points(
        [{"symbol": "XAUUSD", "pnl": 10.0, "fee": 1.0, "swap": 0.0,
          "ts": int((now - 50) * 1000)}],
        balance=505.5, equity=506.0, now=now)
    snap = {
        "account": "#1", "account_mode": "demo", "balance": 505.5, "equity": 506.0,
        "open_net_pnl": 0.5, "today_gross": 10.0, "today_fees": 1.0, "today_net": 9.0,
        "today_count": 1, "today_wins": 1, "today_losses": 0, "week_gross": 10.0,
        "week_count": 1, "month_gross": 10.0, "month_count": 1, "all_time_gross": 10.0,
        "all_time_count": 1, "equity_curve": [10.0], "equity_points": pts,
        "profit_points": account_report.profit_curve_points(pts), "fetched": now,
    }
    monkeypatch.setattr(account_report, "account_snapshot", lambda *a, **k: snap)
    out = mainframe.state()
    assert out["broker_view"] is True
    curves = out["equity_curves"]
    assert set(curves) == {"account", "bot"}
    # Account curve ends at live broker equity; bot curve still exists on broker view.
    assert curves["account"]["points"][-1]["equity"] == pytest.approx(506.0)
    assert curves["account"]["times"][0] < curves["account"]["times"][-1]
    assert curves["bot"]["n"] == 3 and curves["bot"]["last_profit"] == pytest.approx(12.0)
    assert curves["bot"]["times"][0] < curves["bot"]["times"][-1]
    assert out["account_equity_curve"] and out["bot_equity_curve"]
    assert out["account_profit_curve"] and out["bot_profit_curve"]
    assert out["equity"] == [10.0]  # legacy field kept for old clients


def test_state_has_account_and_bot_curves_on_paper_account(tmp_path, monkeypatch):
    _now, _cfg = _fake_env(tmp_path, monkeypatch, broker="paper")
    out = mainframe.state()
    curves = out["equity_curves"]
    assert curves["account"]["last_equity"] == pytest.approx(512.0)
    assert curves["account"]["last_profit"] == pytest.approx(12.0)
    assert curves["bot"]["last_equity"] == pytest.approx(12.0)
    assert curves["bot"]["last_profit"] == pytest.approx(12.0)
    assert out["equity_source_default"] == "account"


def test_page_shell_has_account_bot_and_profit_time_controls():
    html = Path("webui/mainframe.html").read_text(encoding="utf-8")
    for needle in ("Equity Curve", "Profit Over Time", "data-equity-source=\"account\"",
                   "data-equity-source=\"bot\"", "data-equity-metric=\"equity\"",
                   "data-equity-metric=\"profit\"", "eq-account-btn", "eq-bot-btn",
                   "eq-equity-btn", "eq-profit-btn", "equityCurveSource", "signedMoney"):
        assert needle in html, needle

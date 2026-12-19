import os, tempfile, types
from bot import partner, specialists, ultron
from bot.engine import StatusSnapshot


class _Store:
    _db_path = os.path.join(tempfile.mkdtemp(), "x.db")

    def get_user_config(self, uid):
        return None


def test_live_state_has_engine_and_allout():
    mgr = types.SimpleNamespace(status=lambda uid: StatusSnapshot(running=True, symbol="NAS100", equity=10120, skip_reason="fee gate"))
    out = partner.live_state(_Store(), mgr, 1)
    assert "RUNNING" in out and "fee gate" in out and "AllOut" in out


def test_broker_symbols_map_to_data():
    assert specialists.yahoo_symbol("NAS100.PRO") == "NQ=F"
    assert specialists.yahoo_symbol("US30") == "YM=F"


def test_chatter_vs_real_question():
    assert ultron._is_chatter("yo")
    assert not ultron._is_chatter("should i short nas100 here")


def test_live_state_uses_broker_view_for_tradelocker(monkeypatch):
    import tempfile
    from types import SimpleNamespace
    from bot import account_report

    class Store:
        _db_path = os.path.join(tempfile.mkdtemp(), "x.db")

        def get_user_config(self, uid):
            return SimpleNamespace(broker="tradelocker", account_id="200",
                                   credentials={"environment": "demo"}, strategy=None)

    status = StatusSnapshot(running=True, symbol="BTCUSD", account_balance=500.0, equity=490.0,
                            unrealized_pnl=-9.0, daily_realized_pnl=-274.11, total_pnl=-283.5,
                            trade_count=28, daily_fees=271.18)
    mgr = types.SimpleNamespace(status=lambda uid: status)
    snap = {
        "account": "#2284270", "account_mode": "demo", "balance": 609.26, "equity": 604.64,
        "open_net_pnl": -4.62, "today_gross": -24.92, "today_fees": 69.41, "today_net": -94.33,
        "today_count": 32, "today_wins": 9, "today_losses": 23, "today_by_symbol": [],
        "week_gross": -207.23, "week_count": 1387, "month_gross": 1107.81, "month_count": 2566,
        "all_time_gross": 639.11, "all_time_count": 2747,
    }
    monkeypatch.setattr(account_report, "account_snapshot", lambda *a, **k: snap)
    out = partner.live_state(Store(), mgr, 1)
    assert "BROKER ACCOUNT" in out and "closed positions 32" in out
    assert "$-94.33" in out and "$69.41" in out and "$639.11" in out and "$-207.23" in out
    assert "-274.11" not in out and "271.18" not in out

"""Closed-position rebuild must reproduce the TradeLocker app's Closed Positions -> Today numbers."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot import account_report
from bot.brokers import TradeLockerBrokerClient

ZONE = timezone(timedelta(hours=-7))  # Phoenix
INSTRUMENTS = {  # id: (name, lotSize, quote)
    1: ('GBPUSD', 100000, 'USD'), 2: ('BTCUSD', 1, 'USD'), 3: ('EURUSD', 100000, 'USD'),
    4: ('XAGUSD', 5000, 'USD'), 5: ('USDJPY', 100000, 'JPY'), 6: ('EURGBP', 100000, 'GBP'),
}


class StubSDK:
    account_id, acc_num = 100, 1

    def __init__(self, orders, state):
        self.orders, self.state = orders, state

    def get_all_accounts(self):
        return [{'id': 200, 'accNum': 2}]

    def _set_account_id_and_acc_num(self, account_id, acc_num):
        self.account_id, self.acc_num = account_id, acc_num

    def get_account_state(self):
        return dict(self.state)

    def get_all_orders(self, history=False, start_timestamp=0, **_):
        assert history is True
        return [o for o in self.orders if o['lastModified'] >= start_timestamp]

    def get_all_instruments(self):
        return [{'tradableInstrumentId': i, 'name': v[0]} for i, v in INSTRUMENTS.items()]

    def get_instrument_details(self, instrument_id, *_):
        _name, lot, quote = INSTRUMENTS[instrument_id]
        return {'lotSize': lot, 'quotingCurrency': quote}


class Book:
    """Builds orders history the way the broker reports it: entry + exit order per position."""

    def __init__(self):
        self.orders, self.n = [], 0
        self.t0 = account_report.day_start_ms()  # 22:00 UTC = 3pm MST

    def trade(self, inst, side, qty, entry, exit_, minute):
        self.n += 1
        opposite = 'sell' if side == 'buy' else 'buy'
        ts = self.t0 + minute * 60_000
        for oid, s, px, when in ((self.n * 10, side, entry, ts - 5_000), (self.n * 10 + 1, opposite, exit_, ts)):
            self.orders.append({'id': oid, 'tradableInstrumentId': inst, 'side': s, 'filledQty': qty, 'avgPrice': px,
                                'positionId': self.n, 'lastModified': when, 'createdDate': when, 'status': 'Filled'})

    def client(self, **state):
        base = {'balance': '474.32', 'availableFunds': '474.32'}
        client = object.__new__(TradeLockerBrokerClient)
        client._tl = StubSDK(self.orders, {**base, **state})
        client._account_acc_num, client._report_environment = {}, 'demo'
        return client


@pytest.fixture(autouse=True)
def _fresh():
    account_report.reset_clients()
    yield
    account_report.reset_clients()


def cfg():
    return SimpleNamespace(credentials={'environment': 'demo'}, account_id='200', broker='tradelocker')


def run(monkeypatch, book, **state):
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: book.client(**state))
    return account_report.trade_locker_report(cfg(), include_fills=True, tz=ZONE)


def screenshot_book():
    """The rows visible in the app screenshot, oldest first."""
    b = Book()
    b.trade(4, 'buy', 0.02, 43.775, 43.734, 1)     # XAGUSD  -4.10 (stop loss)
    b.trade(1, 'buy', 0.03, 1.29167, 1.29162, 2)   # GBPUSD  -0.15
    b.trade(1, 'sell', 0.03, 1.29161, 1.29170, 3)  # GBPUSD  -0.27
    b.trade(3, 'sell', 0.01, 1.07831, 1.07846, 4)  # EURUSD  -0.15
    b.trade(2, 'buy', 0.09, 47577.66, 47595.74, 5)  # BTCUSD  +1.63
    b.trade(1, 'buy', 0.02, 1.29170, 1.29171, 6)   # GBPUSD  +0.02
    return b


def test_rows_match_the_app_to_the_cent(monkeypatch):
    text = run(monkeypatch, screenshot_book())
    for row in ('GBPUSD BUY 0.02 1.2917 → 1.29171  0.02', 'BTCUSD BUY 0.09 47577.66 → 47595.74  1.63',
                'EURUSD SELL 0.01 1.07831 → 1.07846  -0.15', 'GBPUSD SELL 0.03 1.29161 → 1.2917  -0.27',
                'GBPUSD BUY 0.03 1.29167 → 1.29162  -0.15'):
        assert row in text
    # the sixth row (XAGUSD, -4.10) is older than the five listed; it is still in the total
    assert 'Total P&L: -3.02' in text and 'Amount: 0.20 lots' in text and 'Closed positions: 6' in text


def test_xagusd_row_is_minus_4_10(monkeypatch):
    b = Book()
    b.trade(4, 'buy', 0.02, 43.775, 43.734, 1)
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client())
    summary = account_report.closed_summary(account_report._read(cfg(), zone=ZONE)[1], ZONE)
    assert summary['gross'] == Decimal('-4.10')


def test_yesterday_is_excluded_and_partials_net_out(monkeypatch):
    b = screenshot_book()
    b.trade(1, 'buy', 1.0, 1.30000, 1.20000, -60)  # closed 1h before the 3pm MST rollover: not "today"
    b.orders += [  # one position: open 0.04, close 0.01 then 0.03 (average-cost, two rows)
        {'id': 900, 'tradableInstrumentId': 1, 'side': 'buy', 'filledQty': 0.04, 'avgPrice': 1.20000, 'positionId': 77, 'lastModified': b.t0 + 10_000, 'createdDate': b.t0 + 10_000},
        {'id': 901, 'tradableInstrumentId': 1, 'side': 'sell', 'filledQty': 0.01, 'avgPrice': 1.20100, 'positionId': 77, 'lastModified': b.t0 + 20_000, 'createdDate': b.t0 + 20_000},
        {'id': 902, 'tradableInstrumentId': 1, 'side': 'sell', 'filledQty': 0.03, 'avgPrice': 1.20200, 'positionId': 77, 'lastModified': b.t0 + 30_000, 'createdDate': b.t0 + 30_000}]
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client())
    summary = account_report.closed_summary(account_report._read(cfg(), zone=ZONE)[1], ZONE)
    assert summary['count'] == 8 and summary['gross'] == Decimal('-3.02') + Decimal('1.00') + Decimal('6.00')


def test_usdjpy_converted_and_cross_currency_flagged(monkeypatch):
    b = Book()
    b.trade(5, 'buy', 0.1, 150.00, 150.10, 1)   # 0.10 * 100000/150.10 = 6.66
    b.trade(6, 'buy', 0.1, 0.8500, 0.8510, 2)   # GBP-quoted: can't be priced in USD
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client())
    summary = account_report.closed_summary(account_report._read(cfg(), zone=ZONE)[1], ZONE)
    assert summary['gross'] == Decimal('6.66') and summary['unpriced'] == 1


def test_fee_is_exact_when_broker_session_equals_app_day(monkeypatch):
    text = run(monkeypatch, screenshot_book(), todayGross='-3.02', todayFees='1.25', todayNet='-4.27', todayTradesCount=12)
    assert 'Fee: -1.25' in text and 'Net after fees: -4.27' in text and '~' not in text


def test_broker_today_figures_win_when_rebuilt_rows_differ(monkeypatch):
    # The broker's own day figures are the headline, even if rebuilt rows drift.
    text = run(monkeypatch, screenshot_book(), todayGross='1.50', todayFees='0.60', todayNet='0.90', todayTradesCount=6)
    assert 'Today gross P&L: 1.50' in text and 'Today fees: 0.60' in text and 'Today net P&L: 0.90' in text
    assert 'Total P&L: 1.50' in text and 'Rebuilt rows P&L: -3.02' in text
    assert 'Fee: -0.60' in text and 'Net after fees: 0.90' in text


def test_broker_figures_are_used_without_inventing_anything(monkeypatch):
    text = run(monkeypatch, screenshot_book(), todayGross='-999.00', todayFees='5.00', todayNet='-1004.00', todayTradesCount=3)
    assert 'Total P&L: -999.00' in text and 'Rebuilt rows P&L: -3.02' in text
    assert 'Fee: -5.00' in text and 'Net after fees: -1,004.00' in text


def test_broker_day_resets_at_3pm_mst(monkeypatch):
    before = datetime(2026, 12, 19, 21, 59, tzinfo=timezone.utc)
    at = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc)
    prev = datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)
    assert account_report.day_start_ms(before) == int(prev.timestamp() * 1000)
    assert account_report.day_start_ms(at) == int(at.timestamp() * 1000)
    b = Book()
    b.trade(1, 'buy', 0.03, 1.29167, 1.29162, -1)  # 1 min before the 3pm MST rollover
    b.trade(1, 'buy', 0.03, 1.29167, 1.29162, 1)   # after it
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client())
    summary = account_report.closed_summary(account_report._read(cfg(), zone=ZONE)[1], ZONE)
    assert summary['count'] == 1


def test_order_history_failure_falls_back_to_broker_figures(monkeypatch):
    b = screenshot_book()
    client = b.client(todayGross='809.97', todayFees='-580.83', todayNet='229.14', todayTradesCount=12)
    client._tl.get_all_orders = lambda **_: (_ for _ in ()).throw(ValueError('down'))
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: client)
    text = account_report.trade_locker_report(cfg(), tz=ZONE)
    assert 'Today gross P&L: 809.97' in text and 'Today net P&L: 229.14' in text and 'Total P&L' not in text


def test_snapshot_keeps_last_good_figures_when_a_read_fails(monkeypatch):
    b = screenshot_book()
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client(todayGross='-3.02', todayNet='-4.27'))
    good = account_report.account_snapshot(cfg(), ttl=60)
    assert good['today_gross'] == pytest.approx(-3.02)
    monkeypatch.setattr(account_report, '_read', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('down')))
    assert account_report.account_snapshot(cfg(), ttl=0) == good


def test_pnl_periods_match_broker_history_ranges(monkeypatch):
    b = Book()
    b.trade(2, 'buy', 1.0, 100.0, 101.0, 1)                  # today: +1.00
    b.trade(2, 'buy', 1.0, 100.0, 103.0, -2 * 1440 + 30)     # 2 broker days ago: +3.00
    b.trade(2, 'buy', 1.0, 100.0, 96.0, -10 * 1440 + 30)     # 10 broker days ago: -4.00
    b.trade(2, 'buy', 1.0, 100.0, 110.0, -60 * 1440 + 30)    # 60 broker days ago: +10.00
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client())
    assert account_report.normalize_pnl_period('weekly') == 'week'
    assert account_report.normalize_pnl_period('all-time') == 'all'
    assert account_report.normalize_pnl_period('bogus') is None

    week = account_report.trade_locker_pnl_report(cfg(), 'week', tz=ZONE)
    assert 'Last 7 days' in week and 'Closed positions: 2' in week
    assert 'Amount: 2.00 lots' in week and 'Total P&L: 4.00' in week

    month = account_report.trade_locker_pnl_report(cfg(), 'month', tz=ZONE)
    assert 'Last 30 days' in month and 'Closed positions: 3' in month
    assert 'Total P&L: 0.00' in month

    all_time = account_report.trade_locker_pnl_report(cfg(), 'all', tz=ZONE)
    assert 'All time' in all_time and 'Closed positions: 4' in all_time
    assert 'Total P&L: 10.00' in all_time

    today = account_report.trade_locker_pnl_report(cfg(), 'today', tz=ZONE)
    assert 'Today gross P&L' in today and 'Closed positions today' in today


def test_equity_uses_projected_balance_and_figures_feed_the_mainframe(monkeypatch):
    b = screenshot_book()
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: b.client(projectedBalance='480.00'))
    text = account_report.trade_locker_report(cfg(), tz=ZONE)
    assert 'Equity: 480.00' in text and 'Open net P&L: 5.68' in text
    status = {'account_balance': 500.79, 'daily_realized_pnl': -5508.73, 'total_pnl': -5508.73}
    figures = account_report.overlay_status(cfg(), status, ttl=0)
    assert figures['view'] == 'app' and figures['today_gross'] == pytest.approx(-3.02)
    assert status['account_balance'] == 474.32 and status['daily_realized_pnl'] is None


def test_snapshot_has_broker_stats_and_period_figures(monkeypatch):
    b = screenshot_book()
    b.trade(2, 'buy', 0.5, 100.0, 102.0, -2 * 1440 + 30)   # 2 broker days ago: +1.00
    b.trade(2, 'buy', 1.0, 100.0, 103.0, -12 * 1440 + 30)  # 12 broker days ago: +3.00
    b.trade(2, 'buy', 1.0, 100.0, 90.0, -60 * 1440 + 30)   # 60 broker days ago: -10.00
    monkeypatch.setattr(account_report, 'create_broker_client',
                        lambda *_: b.client(todayGross='-3.02', todayFees='0.50', todayNet='-3.52'))
    snap = account_report.account_snapshot(cfg(), ttl=0)
    assert snap['account_mode'] == 'demo'
    assert snap['today_net'] == pytest.approx(-3.52) and snap['today_fees'] == pytest.approx(0.50)
    assert snap['today_count'] == 6 and snap['today_wins'] == 2 and snap['today_losses'] == 4
    assert snap['today_win_rate'] == pytest.approx(33.3)
    assert snap['today_profit_factor'] == pytest.approx(0.35)
    assert snap['today_best']['symbol'] == 'BTCUSD' and snap['today_best']['net'] == pytest.approx(1.63)
    assert snap['today_worst']['net'] == pytest.approx(-4.10)
    syms = {x['name']: x for x in snap['today_by_symbol']}
    assert syms['BTCUSD']['net'] == pytest.approx(1.63)
    assert syms['GBPUSD']['trades'] == 3 and syms['GBPUSD']['wins'] == 1
    assert snap['all_time_gross'] == pytest.approx(-9.02) and snap['all_time_count'] == 9
    assert snap['week_count'] == 7 and snap['month_count'] == 8
    assert snap['equity_curve'][-1] == pytest.approx(snap['all_time_gross'])


def test_overlay_status_pushes_broker_figures_to_mainframe(monkeypatch):
    b = screenshot_book()
    monkeypatch.setattr(account_report, 'create_broker_client',
                        lambda *_: b.client(todayGross='-3.02', todayFees='0.50', todayNet='-3.52'))
    status = {'account_balance': 500.0, 'total_pnl': -99.0, 'trade_count': 28,
              'daily_realized_pnl': -274.11, 'daily_fees': 271.18, 'unrealized_pnl': -9.0}
    figures = account_report.overlay_status(cfg(), status, ttl=0)
    assert figures['view'] == 'app'
    assert status['account_balance'] == pytest.approx(474.32)
    assert status['daily_realized_pnl'] == pytest.approx(-3.52)
    assert status['daily_fees'] == pytest.approx(0.50)
    assert status['total_pnl'] == pytest.approx(-3.02)
    assert status['trade_count'] == 6


def test_recent_closed_positions_returns_the_real_exit_and_pnl():
    b = Book()
    b.trade(1, 'buy', 0.02, 1.28045, 1.27897, 1)   # GBPUSD stop loss
    rows = b.client().recent_closed_positions(account_id='200')
    assert len(rows) == 1
    row = rows[0]
    assert row['symbol'] == 'GBPUSD' and row['side'] == 'buy'
    assert float(row['entry']) == pytest.approx(1.28045)
    assert float(row['exit']) == pytest.approx(1.27897)
    assert float(row['pnl']) == pytest.approx(-2.96, abs=0.011)
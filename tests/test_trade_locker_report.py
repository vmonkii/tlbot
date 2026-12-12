from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot import account_report
from bot.brokers import BrokerApiError, TradeLockerBrokerClient
from bot.telegram_app import TelegramTradingBot


class StubSDK:
    account_id = 100
    acc_num = 1
    state_calls = 0
    executions_error = False

    def get_all_accounts(self):
        return [{'id': 100, 'accNum': 1}, {'id': 200, 'accNum': 2}, {'id': 300}]

    def _set_account_id_and_acc_num(self, account_id, acc_num):
        self.account_id, self.acc_num = account_id, acc_num

    def get_account_state(self):
        self.state_calls += 1
        assert (self.account_id, self.acc_num) == (200, 2)
        return {'balance': '862.93', 'equity': '900.31', 'availableFunds': '454.79',
                'todayGross': '809.97', 'todayFees': '-580.83', 'todayNet': '229.14',
                'todayTradesCount': 12, 'openNetPnL': '37.38'}

    def get_all_executions(self):
        if self.executions_error:
            raise ValueError('unavailable')
        assert (self.account_id, self.acc_num) == (200, 2)
        fill = {'id': 40, 'side': 'sell', 'qty': 0.01, 'price': 3694.04,
                'tradableInstrumentId': 391, 'createdDate': 20}
        return [fill, fill.copy()]

    def get_all_instruments(self):
        return [{'tradableInstrumentId': 391, 'name': 'XAUUSD'}]


@pytest.fixture(autouse=True)
def _fresh_clients():
    account_report.reset_clients()
    yield
    account_report.reset_clients()


def fake_client():
    client = object.__new__(TradeLockerBrokerClient)
    client._tl = StubSDK()
    client._account_acc_num = {}
    client._report_environment = 'demo'
    return client


def test_selected_account_and_broker_figures(monkeypatch):
    client = fake_client()
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: client)
    cfg = SimpleNamespace(credentials={'environment': 'demo'}, account_id='200')
    text = account_report.trade_locker_report(cfg, include_fills=True)
    for line in ('demo #200', 'Balance: 862.93', 'Equity: 900.31', 'Free margin: 454.79',
                 'Today gross P&L: 809.97', 'Today fees: -580.83', 'Today net P&L: 229.14',
                 'Today trade count (broker): 12'):
        assert line in text
    assert text.count('XAUUSD SELL 0.01 @ 3694.04') == 1
    client._tl.get_account_state = lambda: {'balance': 0, 'todayNet': -3}
    text = account_report.trade_locker_report(cfg)
    assert 'Balance: 0.00' in text and 'Equity: unavailable' in text
    assert 'Today net P&L: -3.00' in text


@pytest.mark.parametrize('unknown_id', [None, '999', '300'])
def test_missing_route_never_reads_sdk_default(unknown_id):
    client = fake_client()
    with pytest.raises(BrokerApiError):
        client.read_account_report(account_id=unknown_id)
    assert client._tl.state_calls == 0
    assert client._tl.account_id == 100


def test_failed_fill_feed_keeps_fresh_account_state(monkeypatch):
    client = fake_client()
    client._tl.executions_error = True
    monkeypatch.setattr(account_report, 'create_broker_client', lambda *_: client)
    cfg = SimpleNamespace(credentials={'environment': 'demo'}, account_id='200')
    text = account_report.trade_locker_report(cfg, include_fills=True)
    assert 'Fill feed unavailable.' in text and 'Today net P&L: 229.14' in text


def test_telegram_marks_fetch_failure_unavailable(monkeypatch):
    import asyncio
    from bot import telegram_app

    bot = object.__new__(TelegramTradingBot)
    bot._store = Mock()
    bot._store.get_user_config.return_value = SimpleNamespace(broker='tradelocker')
    failure = Mock(side_effect=RuntimeError('private SDK error'))
    monkeypatch.setattr(telegram_app, 'trade_locker_report', failure)
    text = asyncio.run(bot._selected_trade_locker_report(7))
    assert 'report unavailable' in text and 'private' not in text
    bot._store.get_user_config.assert_called_once_with(7)

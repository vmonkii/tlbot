"""Read-only, account-scoped TradeLocker reporting for Telegram."""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.brokers import create_broker_client
from bot.models import UserConfig

_log = logging.getLogger(__name__)

# One logged-in SDK client per credential set. The SDK logs in on construction and
# TradeLocker throttles repeated logins, so reuse the session and rebuild it only
# when a read fails (expired token, dropped connection).
_CLIENTS: dict[tuple, Any] = {}
_LOCKS: dict[tuple, threading.Lock] = {}
_GUARD = threading.Lock()
_SAFE_MESSAGES = (
    'Selected TradeLocker account not found',
    'Could not verify TradeLocker account routing',
    'TradeLocker returned no account state',
)


def _key(credentials: dict[str, Any]) -> tuple:
    return tuple(str(credentials.get(k) or '') for k in
                 ('email', 'server', 'selected_environment', 'environment', 'selected_acc_num'))


def _drop(key: tuple) -> None:
    client = _CLIENTS.pop(key, None)
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def reset_clients() -> None:
    with _GUARD:
        for key in list(_CLIENTS):
            _drop(key)


def report_error_hint(exc: BaseException) -> str:
    """Short, credential-safe reason for the Telegram message."""
    message = str(exc)
    if message.startswith(_SAFE_MESSAGES):
        return message
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    if status is None:
        found = re.search(r'status code[: ]+(\d{3})', message, re.I)
        status = found.group(1) if found else None
    return f"{type(exc).__name__}{f' HTTP {status}' if status else ''}"


def _number(row: dict[str, Any], *keys: str) -> Decimal | None:
    for key in keys:
        try:
            value = Decimal(str(row.get(key)))
        except InvalidOperation:
            continue
        if value.is_finite():
            return value
    return None


def _money(value: Decimal | None) -> str:
    return 'unavailable' if value is None else f'{value:,.2f}'


def _fill_line(row: dict[str, Any], names: dict[str, str]) -> str:
    instrument = str(row.get('tradableInstrumentId') or '?')
    qty = _number(row, 'qty')
    price = _number(row, 'price')
    return (f"{names.get(instrument, '#' + instrument)} {str(row.get('side') or '?').upper()} "
            f"{qty:f} @ {price:f}" if qty is not None and price is not None else
            f"{names.get(instrument, '#' + instrument)} — fill #{row['id']}")


def trade_locker_report(config: UserConfig, *, include_fills: bool = False) -> str:
    if not config.credentials or not str(config.account_id or '').strip():
        return 'TradeLocker: select an account before requesting a broker report.'
    key = _key(config.credentials)
    with _GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:  # the SDK keeps per-account routing state, so serialize reads
        result = None
        for attempt in (1, 2):
            client = _CLIENTS.get(key)
            try:
                if client is None:
                    client = _CLIENTS[key] = create_broker_client('tradelocker', config.credentials)
                result = client.read_account_report(account_id=config.account_id, include_fills=include_fills)
                break
            except Exception as exc:  # noqa: BLE001
                _log.warning('TradeLocker report attempt %s failed: %r', attempt, exc)
                _drop(key)  # stale session: log in fresh on the retry
                if attempt == 2:
                    raise
        account, state, fills, names = result
        fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')

    count = _number(state, 'todayTradesCount')
    lines = [f"🏦 TradeLocker · {account} · fetched {fetched}",
             f"Balance: {_money(_number(state, 'balance', 'accountBalance', 'cashBalance'))}",
             f"Equity: {_money(_number(state, 'equity', 'accountEquity', 'netLiquidation', 'netLiq'))}",
             f"Free margin: {_money(_number(state, 'marginAvailable', 'availableMargin', 'freeMargin', 'availableFunds'))}",
             f"Open net P&L: {_money(_number(state, 'openNetPnL'))}",
             f"Today gross P&L: {_money(_number(state, 'todayGross'))}",
             f"Today fees: {_money(_number(state, 'todayFees'))}",
             f"Today net P&L: {_money(_number(state, 'todayNet'))}",
             f"Today trade count (broker): {'unavailable' if count is None else format(count, 'f')}"]
    if include_fills:
        lines += ['', 'Recent broker fills (current session; includes entries and exits):']
        if fills is None:
            lines.append('Fill feed unavailable.')
        else:
            ordered = sorted(fills, key=lambda row: _number(row, 'createdDate') or Decimal(0), reverse=True)
            seen: set[str] = set()
            for row in ordered:
                fill_id = _number(row, 'id')
                if fill_id is None or str(fill_id) in seen:
                    continue
                seen.add(str(fill_id))
                lines.append(_fill_line(row, names))
                if len(seen) == 5:
                    break
            if not seen:
                lines.append('No identified fills returned.')
        lines.append('The REST fill feed does not supply net P&L per closed position.')
    return '\n'.join(lines)

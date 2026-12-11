"""Read-only, account-scoped TradeLocker reporting for Telegram."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.brokers import create_broker_client
from bot.models import UserConfig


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
    client = create_broker_client('tradelocker', config.credentials)
    try:
        read = getattr(client, 'read_account_report')
        account, state, fills, names = read(account_id=config.account_id, include_fills=include_fills)
        fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')
    finally:
        client.close()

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

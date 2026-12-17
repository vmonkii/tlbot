"""Read-only, account-scoped TradeLocker reporting for Telegram and the Mainframe.

Besides the raw broker state it rebuilds the TradeLocker app's
"Closed Positions -> Today" view from the order history:
  * entry + exit fills are paired per position (partial closes net out),
  * P&L is priced in USD (USD quote direct, JPY quote converted at the exit rate;
    crosses in other quote currencies are counted as unpriced, never guessed),
  * fees come from the broker's today session: exact when the session's gross
    matches the app day, scaled by closed lots when the broker's "today" only
    covers the newest closes, and never invented when nothing matches.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from bot.brokers import _records_from_any, create_broker_client
from bot.models import UserConfig

_log = logging.getLogger(__name__)

# One logged-in SDK client per credential set. The SDK logs in on construction and
# TradeLocker throttles repeated logins, so reuse the session and rebuild it only
# when a read fails (expired token, dropped connection).
_CLIENTS: dict[tuple, Any] = {}
_LOCKS: dict[tuple, threading.Lock] = {}
_GUARD = threading.Lock()
_SNAPSHOT_CACHE: dict[tuple, tuple[float, dict[str, Any]]] = {}
_SAFE_MESSAGES = (
    'Selected TradeLocker account not found',
    'Could not verify TradeLocker account routing',
    'TradeLocker returned no account state',
)
_DAY_MS = 86_400_000
_TOL = Decimal('0.02')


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
        _SNAPSHOT_CACHE.clear()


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
        raw = row.get(key)
        if raw is None or raw == '':
            continue
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if value.is_finite():
            return value
    return None


def _dec(value: Any) -> Decimal | None:
    if value is None or value == '':
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _money(value: Decimal | None) -> str:
    return 'unavailable' if value is None else f'{value:,.2f}'


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _fmt_price(value: Decimal | None) -> str:
    if value is None:
        return '?'
    if abs(value) >= 100:
        return f'{value:.2f}'
    return f'{value:.5f}'.rstrip('0').rstrip('.')


def _fmt_qty(value: Decimal | None) -> str:
    if value is None:
        return '0'
    return format(value.normalize(), 'f')


def day_start_ms(zone: Any = None) -> int:
    """Millisecond timestamp of the current day's midnight in `zone` (UTC default)."""
    tz = zone or timezone.utc
    now = datetime.now(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp() * 1000)


def _fill_line(row: dict[str, Any], names: dict[str, str]) -> str:
    instrument = str(row.get('tradableInstrumentId') or '?')
    qty = _number(row, 'qty')
    price = _number(row, 'price')
    return (f"{names.get(instrument, '#' + instrument)} {str(row.get('side') or '?').upper()} "
            f"{qty:f} @ {price:f}" if qty is not None and price is not None else
            f"{names.get(instrument, '#' + instrument)} — fill #{row['id']}")


# ---------------------------------------------------------------- order rebuild
def _prepare_order(rec: dict[str, Any]) -> dict[str, Any] | None:
    status = str(rec.get('status') or '').strip().lower()
    if status and status not in ('filled', 'partiallyfilled', 'partially_filled', 'partial', 'executed'):
        return None
    qty = _number(rec, 'filledQty', 'qty', 'quantity', 'executedQty', 'lot')
    price = _number(rec, 'avgPrice', 'price', 'fillPrice', 'executedPrice')
    if qty is None or qty <= 0 or price is None or price <= 0:
        return None
    side_raw = str(rec.get('side') or rec.get('direction') or '').strip().lower()
    side = 1 if side_raw in ('buy', 'long', 'b') else -1 if side_raw in ('sell', 'short', 's') else 0
    if side == 0:
        return None
    iid = rec.get('tradableInstrumentId') or rec.get('instrumentId') or rec.get('instrument_id')
    ts = _number(rec, 'lastModified', 'createdDate', 'fillTimestamp', 'timestamp', 'updatedDate') or Decimal(0)
    ts_i = int(ts)
    if 0 < ts_i < 10_000_000_000:  # seconds -> milliseconds
        ts_i *= 1000
    pos_raw = rec.get('positionId')
    if pos_raw is None:
        pos_raw = rec.get('position_id', rec.get('position'))
    oid = _number(rec, 'id', 'orderId', 'fillId')
    return {
        'id': int(oid) if oid is not None else 0,
        'iid': str(iid) if iid is not None else '',
        'side': side,
        'qty': qty,
        'price': price,
        'ts': ts_i,
        'pos': str(pos_raw) if pos_raw is not None and str(pos_raw) != '' else '',
    }


def _quote_for(name: str, meta: dict[str, Any]) -> str:
    quote = str(meta.get('quotingCurrency') or meta.get('quoteCurrency') or meta.get('currency') or '').strip().upper()
    if quote:
        return quote
    up = (name or '').upper()
    if up.endswith('USDT') or up.endswith('USD'):
        return 'USD'
    if len(up) == 6 and up.isalpha():
        return up[3:]
    return 'USD'


def _rows_from_orders(client: Any, records: list[dict[str, Any]],
                      fallback_names: dict[str, str]) -> list[dict[str, Any]]:
    tl = getattr(client, '_tl', None)
    retry = getattr(client, '_call_with_retry', None)

    def call(name: str, *args: Any, **kwargs: Any) -> Any:
        fn = getattr(tl, name, None)
        if not callable(fn):
            raise AttributeError(name)
        return retry(fn, *args, **kwargs) if callable(retry) else fn(*args, **kwargs)

    names = {str(k): str(v).upper() for k, v in (fallback_names or {}).items()}
    try:
        for row in _records_from_any(call('get_all_instruments')):
            iid = row.get('tradableInstrumentId') or row.get('instrumentId') or row.get('id')
            nm = row.get('name') or row.get('symbol') or row.get('instrument')
            if iid is not None and nm:
                names[str(iid)] = str(nm).upper()
    except Exception:  # noqa: BLE001 - names are cosmetic; P&L still needs lot/quote below
        pass

    details_cache: dict[str, dict[str, Any]] = {}

    def detail(iid: str) -> dict[str, Any]:
        if iid not in details_cache:
            info: dict[str, Any] = {}
            try:
                arg: Any = int(iid) if iid.isdigit() else iid
                payload = call('get_instrument_details', arg)
                recs = _records_from_any(payload)
                if recs:
                    info = recs[0]
                elif isinstance(payload, dict):
                    info = payload
            except Exception:  # noqa: BLE001
                info = {}
            details_cache[iid] = info
        return details_cache[iid]

    prepped = [p for p in (_prepare_order(r) for r in records) if p]
    prepped.sort(key=lambda p: (p['ts'], p['id']))

    groups: dict[str, list[dict[str, Any]]] = {}
    loose: dict[str, list[dict[str, Any]]] = {}
    for p in prepped:
        if p['pos']:
            groups.setdefault('pos:' + p['pos'], []).append(p)
        else:
            loose.setdefault(p['iid'], []).append(p)

    # Orders without a positionId: pair opposite fills FIFO per instrument.
    for iid, items in loose.items():
        open_items: list[dict[str, Any]] = []
        seq = 0
        for item in items:
            if open_items and open_items[0]['side'] != item['side']:
                entry = open_items.pop(0)
                seq += 1
                groups[f'loose:{iid}:{seq}'] = [entry, item]
            else:
                open_items.append(item)

    rows: list[dict[str, Any]] = []
    for key in sorted(groups, key=lambda k: (groups[k][0]['ts'], groups[k][0]['id'])):
        items = groups[key]
        iid = items[0]['iid']
        meta = detail(iid) if iid else {}
        name = names.get(iid, iid or '?').upper()
        lot = _dec(meta.get('lotSize') or meta.get('contractSize') or meta.get('lot_size')) or Decimal(1)
        quote = _quote_for(name, meta)

        pos_side = 0
        open_qty = Decimal(0)
        avg = Decimal(0)
        for o in items:
            if pos_side == 0:
                pos_side, open_qty, avg = o['side'], o['qty'], o['price']
                continue
            if o['side'] == pos_side:
                new_qty = open_qty + o['qty']
                avg = (avg * open_qty + o['price'] * o['qty']) / new_qty if new_qty > 0 else o['price']
                open_qty = new_qty
                continue
            if open_qty <= 0:
                continue
            close_q = min(o['qty'], open_qty)
            gross_quote = Decimal(pos_side) * (o['price'] - avg) * close_q * lot
            pnl: Decimal | None = None
            if quote == 'USD':
                pnl = _cents(gross_quote)
            elif quote == 'JPY' and o['price'] > 0:
                pnl = _cents(gross_quote / o['price'])
            rows.append({
                'symbol': name,
                'side': 'buy' if pos_side > 0 else 'sell',
                'qty': close_q,
                'entry': avg,
                'exit': o['price'],
                'pnl': pnl,
                'unpriced': pnl is None,
                'quote': quote,
                'ts': o['ts'],
            })
            open_qty -= close_q
            if open_qty <= 0:
                pos_side, open_qty, avg = 0, Decimal(0), Decimal(0)
    return rows


def _read_orders(client: Any, fallback_names: dict[str, str]) -> tuple[list[dict[str, Any]], str | None]:
    tl = getattr(client, '_tl', None)
    if tl is None:
        return [], 'order history unavailable'
    retry = getattr(client, '_call_with_retry', None)

    def fetch(**kwargs: Any) -> Any:
        fn = getattr(tl, 'get_all_orders', None)
        if not callable(fn):
            raise AttributeError('get_all_orders')
        return retry(fn, **kwargs) if callable(retry) else fn(**kwargs)

    payload: Any = None
    last_exc: Exception | None = None
    for kwargs in ({'history': True, 'start_timestamp': 0}, {'history': True}):
        try:
            payload = fetch(**kwargs)
            last_exc = None
            break
        except TypeError as exc:
            last_exc = exc
            continue
        except Exception as exc:  # noqa: BLE001
            return [], report_error_hint(exc)
    if last_exc is not None:
        return [], report_error_hint(last_exc)
    records = payload if isinstance(payload, list) else _records_from_any(payload)
    records = [r for r in records if isinstance(r, dict)]
    try:
        return _rows_from_orders(client, records, fallback_names), None
    except Exception as exc:  # noqa: BLE001
        return [], report_error_hint(exc)


def _read(config: UserConfig, *, zone: Any = None, include_fills: bool = False) -> tuple[str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Fetch state + rebuild closed-position rows from the TradeLocker account."""
    if not config.credentials or not str(config.account_id or '').strip():
        raise ValueError('TradeLocker: select an account before requesting a broker report.')
    key = _key(config.credentials)
    with _GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:  # the SDK keeps per-account routing state, so serialize reads
        client = None
        account = ''
        state: dict[str, Any] = {}
        fills: list[dict[str, Any]] | None = None
        names: dict[str, str] = {}
        for attempt in (1, 2):
            try:
                client = _CLIENTS.get(key)
                if client is None:
                    client = _CLIENTS[key] = create_broker_client('tradelocker', config.credentials)
                account, state, fills, names = client.read_account_report(
                    account_id=config.account_id, include_fills=include_fills)
                break
            except Exception as exc:  # noqa: BLE001
                _log.warning('TradeLocker report attempt %s failed: %r', attempt, exc)
                _drop(key)  # stale session: log in fresh on the retry
                client = None
                if attempt == 2:
                    raise
        rows, orders_error = _read_orders(client, names or {})
    info = {'fills': fills, 'names': names or {}, 'orders_error': orders_error, 'zone': zone}
    return account, rows, state, info


def closed_summary(rows: list[dict[str, Any]], zone: Any = None) -> dict[str, Any]:
    """Aggregate rebuilt rows for the local day in `zone` (UTC default)."""
    start = day_start_ms(zone)
    end = start + _DAY_MS
    today = [r for r in (rows or []) if start <= int(r.get('ts') or 0) < end]
    gross = sum((r['pnl'] for r in today if r.get('pnl') is not None), Decimal('0.00'))
    lots = sum((Decimal(r.get('qty') or 0) for r in today), Decimal('0.00'))
    unpriced = sum(1 for r in today if r.get('pnl') is None)
    return {
        'count': len(today),
        'gross': _cents(gross),
        'lots': lots,
        'unpriced': unpriced,
        'rows': today,
    }


def _fee_info(summary: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    broker_gross = _number(state, 'todayGross')
    broker_fees = _number(state, 'todayFees')
    broker_net = _number(state, 'todayNet')
    broker_count = _number(state, 'todayTradesCount')
    rows = summary.get('rows') or []
    out: dict[str, Any] = {
        'broker_gross': broker_gross, 'broker_fees': broker_fees,
        'broker_net': broker_net, 'broker_count': broker_count,
        'fee': None, 'scaled': False, 'session_closes': 0,
    }
    if broker_gross is None or broker_fees is None:
        return out
    total_gross = summary.get('gross') or Decimal('0.00')
    if abs(broker_gross - total_gross) <= _TOL:
        out['fee'] = _cents(abs(broker_fees))
        return out
    if broker_count is None or not rows:
        return out
    closes = int(broker_count) // 2  # the broker counts entry + exit fills
    if closes <= 0 or closes >= len(rows):
        return out
    newest = sorted(rows, key=lambda r: int(r.get('ts') or 0), reverse=True)[:closes]
    if any(r.get('pnl') is None for r in newest):
        return out
    session_gross = sum((r['pnl'] for r in newest), Decimal('0.00'))
    session_lots = sum((Decimal(r.get('qty') or 0) for r in newest), Decimal('0.00'))
    total_lots = summary.get('lots') or Decimal(0)
    if abs(broker_gross - session_gross) > _TOL or session_lots <= 0 or total_lots <= 0:
        return out
    out['fee'] = _cents(abs(broker_fees) * total_lots / session_lots)
    out['scaled'] = True
    out['session_closes'] = closes
    out['session_gross'] = session_gross
    return out


def _plain(value: Decimal | None) -> str:
    return 'unavailable' if value is None else format(value, 'f')


def trade_locker_report(config: UserConfig, *, include_fills: bool = False, tz: Any = None) -> str:
    account, rows, state, info = _read(config, zone=tz, include_fills=include_fills)
    fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')

    balance = _number(state, 'balance', 'accountBalance', 'cashBalance')
    equity = _number(state, 'projectedBalance', 'equity', 'accountEquity', 'netLiquidation', 'netLiq')
    open_pnl = _number(state, 'openNetPnL')
    if open_pnl is None and equity is not None and balance is not None:
        open_pnl = equity - balance
    count = _number(state, 'todayTradesCount')
    lines = [f"🏦 TradeLocker · {account} · fetched {fetched}",
             f"Balance: {_money(balance)}",
             f"Equity: {_money(equity)}",
             f"Free margin: {_money(_number(state, 'marginAvailable', 'availableMargin', 'freeMargin', 'availableFunds'))}",
             f"Open net P&L: {_money(open_pnl)}",
             f"Today gross P&L: {_money(_number(state, 'todayGross'))}",
             f"Today fees: {_money(_number(state, 'todayFees'))}",
             f"Today net P&L: {_money(_number(state, 'todayNet'))}",
             f"Today trade count (broker): {'unavailable' if count is None else format(count, 'f')}"]

    if info.get('orders_error'):
        lines.append(f"Closed positions: unavailable ({info['orders_error']}).")
    else:
        summary = closed_summary(rows, tz)
        fees = _fee_info(summary, state)
        lines.append('')
        lines.append('Closed positions today (TradeLocker app view):')
        ordered = sorted(summary['rows'], key=lambda r: int(r.get('ts') or 0), reverse=True)
        if ordered:
            for row in ordered[:5]:
                pnl = f"{row['pnl']:.2f}" if row.get('pnl') is not None else 'unpriced'
                lines.append(
                    f"{row['symbol']} {row['side'].upper()} {_fmt_qty(row['qty'])} "
                    f"{_fmt_price(row['entry'])} → {_fmt_price(row['exit'])}  {pnl}")
        else:
            lines.append('No closed positions today.')
        lines.append(f"Amount: {summary['lots']:.2f} lots")
        lines.append(f"Closed positions: {summary['count']}")
        lines.append(f"Total P&L: {summary['gross']:.2f}")
        if summary.get('unpriced'):
            lines.append(f"Unpriced (non-USD quote): {summary['unpriced']}")
        if fees['fee'] is not None:
            if fees['scaled']:
                lines.append(
                    f"Broker session: gross {_plain(fees['broker_gross'])} · "
                    f"fees {_plain(fees['broker_fees'])} · net {_plain(fees['broker_net'])} · "
                    f"fills {_plain(fees['broker_count'])}")
                lines.append(
                    f"Fee: -{fees['fee']:.2f} (~ scaled from broker session ({fees['session_closes']} closes))")
            else:
                lines.append(f"Fee: -{fees['fee']:.2f}")
            lines.append(f"Net after fees: {(summary['gross'] - fees['fee']):.2f}")
        else:
            lines.append('Fee: unavailable')
            lines.append('Net after fees: unavailable')

    if include_fills:
        lines += ['', 'Recent broker fills (current session; includes entries and exits):']
        fills = info.get('fills')
        names = info.get('names') or {}
        if fills is None:
            lines.append('Fill feed unavailable.')
        else:
            ordered_fills = sorted(fills, key=lambda row: _number(row, 'createdDate') or Decimal(0), reverse=True)
            seen: set[str] = set()
            for row in ordered_fills:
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


# ---------------------------------------------------------------- mainframe overlay
def account_snapshot(config: UserConfig, ttl: float = 15.0, zone: Any = None) -> dict[str, Any]:
    """Cached broker-app figures for the Mainframe (empty dict when unavailable)."""
    if not config.credentials or not str(config.account_id or '').strip():
        return {}
    key = (_key(config.credentials), str(config.account_id or ''), str(zone))
    now = time.monotonic()
    if ttl and ttl > 0:
        with _GUARD:
            cached = _SNAPSHOT_CACHE.get(key)
        if cached and now - cached[0] < ttl:
            return cached[1]
    account, rows, state, info = _read(config, zone=zone)
    summary = closed_summary(rows, zone)
    fees = _fee_info(summary, state)
    balance = _number(state, 'balance', 'accountBalance', 'cashBalance')
    equity = _number(state, 'projectedBalance', 'equity', 'accountEquity', 'netLiquidation', 'netLiq')
    open_pnl = _number(state, 'openNetPnL')
    if open_pnl is None and equity is not None and balance is not None:
        open_pnl = equity - balance
    today_gross = _number(state, 'todayGross')
    if today_gross is None:
        today_gross = summary['gross']
    today_net = _number(state, 'todayNet')
    if today_net is None and fees['fee'] is not None:
        today_net = _cents(summary['gross'] - fees['fee'])
    snap: dict[str, Any] = {
        'available': True,
        'view': 'app',
        'account': account,
        'balance': float(balance) if balance is not None else None,
        'equity': float(equity) if equity is not None else None,
        'open_net_pnl': float(open_pnl) if open_pnl is not None else None,
        'today_gross': float(today_gross) if today_gross is not None else None,
        'today_fees': float(fees['fee']) if fees['fee'] is not None else None,
        'today_net': float(today_net) if today_net is not None else None,
        'today_count': int(summary['count']),
        'lots': float(summary['lots']),
        'unpriced': int(summary['unpriced']),
        'orders_error': info.get('orders_error'),
        'fetched': time.time(),
    }
    with _GUARD:
        _SNAPSHOT_CACHE[key] = (now, snap)
    return snap


def overlay_status(config: UserConfig, status: dict[str, Any], ttl: float = 15.0,
                   zone: Any = None) -> dict[str, Any]:
    """Overlay the broker app's figures onto the engine status dict (in place)."""
    try:
        snap = account_snapshot(config, ttl=ttl, zone=zone)
    except Exception as exc:  # noqa: BLE001
        return {'view': 'engine', 'error': report_error_hint(exc)}
    if not snap:
        return {'view': 'engine'}
    figures = {k: snap.get(k) for k in (
        'view', 'account', 'balance', 'equity', 'open_net_pnl', 'today_gross',
        'today_fees', 'today_net', 'today_count', 'lots', 'unpriced', 'orders_error')}
    if isinstance(status, dict):
        if snap.get('balance') is not None:
            status['account_balance'] = snap['balance']
        if snap.get('equity') is not None:
            status['equity'] = snap['equity']
        if snap.get('open_net_pnl') is not None:
            status['unrealized_pnl'] = snap['open_net_pnl']
        status['daily_realized_pnl'] = snap.get('today_net')
        if snap.get('today_gross') is not None:
            status['today_gross_pnl'] = snap['today_gross']
        status['account_view'] = 'app'
    return figures

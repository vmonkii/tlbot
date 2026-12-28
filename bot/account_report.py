"""Read-only, account-scoped TradeLocker reporting for Telegram and the Mainframe.

Besides the raw broker state it rebuilds the TradeLocker app's
"Closed Positions -> Today" view from the order history:
  * entry + exit fills are paired per position (partial closes net out),
  * P&L is priced in USD (USD quote direct, JPY quote converted at the exit rate;
    crosses in other quote currencies are counted as unpriced, never guessed),
  * the day rolls over at 5:00 PM New York (the app's Today reset),
  * rebuilt rows are the headline gross P&L, count and lots for today,
  * open P&L comes from the open positions' unrealizedPl when available
    (app header floating P&L), with account-state fields as fallback,
  * today fees use per-row broker commissions when present, else the broker
    state's fee delta since the app-day reset (boundary sample), else the
    state fee only when its day window matches the rebuilt rows.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from bot import trading_day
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
_SNAPSHOT_REFRESHING: set[tuple] = set()
_SNAPSHOT_RETRY_AT: dict[tuple, float] = {}
_ORDERS_CACHE: dict[tuple, tuple[float, list[dict[str, Any]], str | None]] = {}
_SNAPSHOT_RETRY_SECONDS = 10.0
_SNAPSHOT_ORDERS_TTL = 45.0
_SAFE_MESSAGES = (
    'Selected TradeLocker account not found',
    'Could not verify TradeLocker account routing',
    'TradeLocker returned no account state',
)
_DAY_MS = trading_day.DAY_SECONDS * 1000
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
        _SNAPSHOT_REFRESHING.clear()
        _SNAPSHOT_RETRY_AT.clear()
        _ORDERS_CACHE.clear()


# ------------------------------------------------ app-day state baseline
_BASELINE_FILE = "broker_day_baseline.json"
_BASELINE_LOCK = threading.Lock()


def _baseline_path() -> str:
    storage = (os.getenv("STORAGE_PATH") or "./data/bot.db").strip() or "./data/bot.db"
    path = os.path.abspath(storage)
    base = os.path.dirname(path) if os.path.splitext(path)[1] else path
    return os.path.join(base, _BASELINE_FILE)


def _baseline_key(config: UserConfig) -> str:
    creds = config.credentials if isinstance(config.credentials, dict) else {}
    return "|".join(str(x or "") for x in (
        creds.get("email"), creds.get("server"),
        creds.get("selected_environment") or creds.get("environment"),
        creds.get("selected_acc_num"), config.account_id,
    ))


def _load_baselines() -> dict[str, Any]:
    try:
        with open(_baseline_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001 - missing or unreadable file is normal
        return {}
    return data if isinstance(data, dict) else {}


def _save_baselines(data: dict[str, Any]) -> None:
    path = _baseline_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001 - baseline is best effort
        _log.info("Broker day baseline save skipped: %s", type(exc).__name__)


def state_baseline(config: UserConfig, day: str | None = None) -> dict[str, Any] | None:
    """Broker state totals sampled just after the current app-day reset, if any."""
    wanted = day or trading_day.day_id()
    with _BASELINE_LOCK:
        rec = _load_baselines().get(_baseline_key(config))
    if isinstance(rec, dict) and str(rec.get("day") or "") == wanted:
        return rec
    return None


def capture_state_baseline(config: UserConfig, *, now: Any = None) -> dict[str, Any] | None:
    """Sample broker state right after the 5 PM New York reset (exact app-day fees).

    TradeLocker's account-state today fields follow the broker's own server day,
    which can start before the app's Today window. Subtracting this boundary
    sample from a later state read gives the app-day gross, fees and net.
    """
    ts = time.time() if now is None else trading_day._timestamp(now)
    start = trading_day.day_start_ts(ts)
    if ts - start > 20.0:  # only a sample taken at the rollover is a valid baseline
        return None
    _account, _rows, state, _info = _read(config, orders_ttl=_SNAPSHOT_ORDERS_TTL)
    rec: dict[str, Any] = {"day": trading_day.day_id(ts), "sampled": ts}
    for key in ("todayGross", "todayFees", "todayNet", "balance"):
        value = _number(state, key)
        if value is not None:
            rec[key] = str(value)
    with _BASELINE_LOCK:
        data = _load_baselines()
        data[_baseline_key(config)] = rec
        _save_baselines(data)
    with _GUARD:
        _SNAPSHOT_CACHE.clear()
    return rec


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


def day_start_ms(now: Any = None) -> int:
    """Millisecond timestamp of the current app-day start (5:00 PM New York)."""
    return trading_day.day_start_ms(now)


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
    fee = _number(rec, 'commission', 'fee', 'fees', 'orderCommission', 'brokerCommission', 'commissionAmount')
    swap = _number(rec, 'swap', 'swapFee', 'swap_fee', 'rollover', 'financing', 'funding', 'fundingFee')
    return {
        'id': int(oid) if oid is not None else 0,
        'iid': str(iid) if iid is not None else '',
        'side': side,
        'qty': qty,
        'price': price,
        'ts': ts_i,
        'pos': str(pos_raw) if pos_raw is not None and str(pos_raw) != '' else '',
        'fee': fee,
        'swap': swap,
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
    saved_names = getattr(client, '_report_names_cache', None)
    if isinstance(saved_names, dict) and saved_names:
        for k, v in saved_names.items():
            names.setdefault(str(k), str(v).upper())
    else:
        fetched_names: dict[str, str] = {}
        try:
            for row in _records_from_any(call('get_all_instruments')):
                iid = row.get('tradableInstrumentId') or row.get('instrumentId') or row.get('id')
                nm = row.get('name') or row.get('symbol') or row.get('instrument')
                if iid is not None and nm:
                    fetched_names[str(iid)] = str(nm).upper()
        except Exception:  # noqa: BLE001 - names are cosmetic; P&L still needs lot/quote below
            fetched_names = {}
        if fetched_names:
            names.update(fetched_names)
            try:
                client._report_names_cache = dict(names)
            except Exception:  # noqa: BLE001
                pass

    details_cache = getattr(client, '_report_details_cache', None)
    if not isinstance(details_cache, dict):
        details_cache = {}
    try:
        client._report_details_cache = details_cache
    except Exception:  # noqa: BLE001
        pass

    def detail(iid: str) -> dict[str, Any]:
        if iid in details_cache:
            return details_cache[iid]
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
        if info:
            details_cache[iid] = info
        return info

    prepped = [p for p in (_prepare_order(r) for r in records) if p]
    prepped.sort(key=lambda p: (p['ts'], p['id']))
    fee_seen = any(p.get('fee') is not None for p in prepped)
    swap_seen = any(p.get('swap') is not None for p in prepped)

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
        open_fee = Decimal(0)
        open_swap = Decimal(0)
        for o in items:
            if pos_side == 0:
                pos_side, open_qty, avg = o['side'], o['qty'], o['price']
                open_fee = o.get('fee') or Decimal(0)
                open_swap = o.get('swap') or Decimal(0)
                continue
            if o['side'] == pos_side:
                new_qty = open_qty + o['qty']
                avg = (avg * open_qty + o['price'] * o['qty']) / new_qty if new_qty > 0 else o['price']
                open_qty = new_qty
                if o.get('fee') is not None:
                    open_fee += o['fee']
                if o.get('swap') is not None:
                    open_swap += o['swap']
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
            open_share = open_fee * close_q / open_qty if open_qty > 0 else Decimal(0)
            row_fee: Decimal | None = None
            if fee_seen:
                row_fee = open_share + (o.get('fee') or Decimal(0))
            open_swap_share = open_swap * close_q / open_qty if open_qty > 0 else Decimal(0)
            row_swap: Decimal | None = None
            if swap_seen:
                row_swap = open_swap_share + (o.get('swap') or Decimal(0))
            rows.append({
                'id': int(o.get('id') or 0),
                'symbol': name,
                'side': 'buy' if pos_side > 0 else 'sell',
                'qty': close_q,
                'entry': avg,
                'exit': o['price'],
                'pnl': pnl,
                'unpriced': pnl is None,
                'quote': quote,
                'ts': o['ts'],
                'fee': row_fee,
                'swap': row_swap,
            })
            open_qty -= close_q
            open_fee -= open_share
            open_swap -= open_swap_share
            if open_qty <= 0:
                pos_side, open_qty, avg, open_fee, open_swap = 0, Decimal(0), Decimal(0), Decimal(0), Decimal(0)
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


def _orders_for_read(client: Any, key: tuple, names: dict[str, str], ttl: float) -> tuple[list[dict[str, Any]], str | None]:
    """Read closed rows, reusing a recent rebuild; keep stale rows if a refresh fails."""
    cached = None
    if ttl and ttl > 0:
        with _GUARD:
            cached = _ORDERS_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1], cached[2]
    rows, orders_error = _read_orders(client, names)
    if ttl and ttl > 0:
        if not orders_error:
            with _GUARD:
                _ORDERS_CACHE[key] = (time.monotonic(), rows, None)
        elif cached:
            return cached[1], None
    return rows, orders_error


def _read(config: UserConfig, *, zone: Any = None, include_fills: bool = False,
          orders_ttl: float = 0.0) -> tuple[str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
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
                    try:
                        client._call_max_attempts = 2
                        client._call_retry_delay = 0.5
                    except Exception:  # noqa: BLE001
                        pass
                account, state, fills, names = client.read_account_report(
                    account_id=config.account_id, include_fills=include_fills)
                break
            except Exception as exc:  # noqa: BLE001
                _log.warning('TradeLocker report attempt %s failed: %r', attempt, exc)
                _drop(key)  # stale session: log in fresh on the retry
                client = None
                if attempt == 2:
                    raise
        rows, orders_error = _orders_for_read(client, key, names or {}, orders_ttl)
        open_pnl: float | None = None
        positions_count: int | None = None
        try:
            pnl_fn = getattr(client, 'open_positions_pnl', None)
            if callable(pnl_fn):
                open_pnl, positions_count = pnl_fn(account_id=config.account_id)
        except Exception as exc:  # noqa: BLE001 - open P&L falls back to state
            _log.info('Open position P&L read failed: %s', report_error_hint(exc))
    info = {'fills': fills, 'names': names or {}, 'orders_error': orders_error, 'zone': zone,
            'open_pnl': open_pnl, 'positions_count': positions_count}
    return account, rows, state, info


def closed_range_summary(rows: list[dict[str, Any]], start_ms: int, end_ms: int | None = None) -> dict[str, Any]:
    """Aggregate rebuilt rows closed in [start_ms, end_ms); end_ms None means now/all."""
    picked = [
        r for r in (rows or [])
        if int(r.get('ts') or 0) >= start_ms and (end_ms is None or int(r.get('ts') or 0) < end_ms)
    ]
    gross = sum((r['pnl'] for r in picked if r.get('pnl') is not None), Decimal('0.00'))
    lots = sum((Decimal(r.get('qty') or 0) for r in picked), Decimal('0.00'))
    unpriced = sum(1 for r in picked if r.get('pnl') is None)
    fee_rows = [r for r in picked if r.get('fee') is not None]
    fee = _cents(sum((r['fee'] for r in fee_rows), Decimal('0.00'))) if picked and len(fee_rows) == len(picked) else None
    swap_rows = [r for r in picked if r.get('swap') is not None]
    swap = _cents(sum((r['swap'] for r in swap_rows), Decimal('0.00'))) if swap_rows else Decimal('0.00')
    return {
        'count': len(picked),
        'gross': _cents(gross),
        'lots': lots,
        'unpriced': unpriced,
        'fee': fee,
        'swap': swap,
        'rows': picked,
    }


def closed_summary(rows: list[dict[str, Any]], zone: Any = None) -> dict[str, Any]:
    """Aggregate rebuilt rows for the current app day (rolls at 5:00 PM New York).

    `zone` is kept for callers that pass the display timezone; the day boundary
    is always 5:00 PM New York time.
    """
    start = day_start_ms()
    return closed_range_summary(rows, start, start + _DAY_MS)


_PNL_PERIOD_ALIASES = {
    'today': 'today', 'day': 'today', '1d': 'today',
    'week': 'week', 'weekly': 'week', '7d': 'week', 'w': 'week',
    'month': 'month', 'monthly': 'month', '30d': 'month', 'm': 'month',
    'all': 'all', 'alltime': 'all', 'all-time': 'all', 'all_time': 'all', 'total': 'all',
}
_PNL_PERIOD_DAYS = {'week': 7, 'month': 30}


def normalize_pnl_period(value: Any = None) -> str | None:
    """Map /pnl arguments and aliases to today | week | month | all."""
    return _PNL_PERIOD_ALIASES.get(str(value or 'today').strip().lower())


def period_summary(rows: list[dict[str, Any]], period: str = 'today', now: Any = None) -> dict[str, Any]:
    """Broker-day-aligned closed-position summary for a P&L period.

    week = the last 7 broker days including today; month = the last 30 broker
    days including today; all = every closed row in the broker history.
    """
    key = normalize_pnl_period(period)
    if key is None:
        raise ValueError(f'Unknown P&L period: {period}')
    if key == 'all':
        start_ms, end_ms = 0, None
    else:
        days = _PNL_PERIOD_DAYS.get(key, 1)
        start_ms = int(round(trading_day.day_start_ts(now, days_back=days - 1) * 1000))
        end_ms = int(round(trading_day.next_reset_ts(now) * 1000)) if key == 'today' else None
    summary = closed_range_summary(rows, start_ms, end_ms)
    summary.update({'period': key, 'start_ms': start_ms, 'end_ms': end_ms})
    return summary


def _day_label(ms: int) -> str:
    moment = datetime.fromtimestamp(int(ms) / 1000, timezone(timedelta(hours=-7)))
    return f"{moment.strftime('%b')} {moment.day}, {moment.strftime('%H:%M')} MST"


def _open_and_equity(state: dict[str, Any], info: dict[str, Any]) -> tuple[
        Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """Balance, equity, free margin and open P&L as the app header shows them.

    Open P&L prefers the sum of open-position unrealizedPl (live floating P&L);
    account-state openNetPnL/projectedBalance are only the fallback.
    """
    balance = _number(state, 'balance', 'accountBalance', 'cashBalance')
    state_equity = _number(state, 'projectedBalance', 'equity', 'accountEquity', 'netLiquidation', 'netLiq')
    free_margin = _number(state, 'marginAvailable', 'availableMargin', 'freeMargin', 'availableFunds')
    open_pnl = _dec(info.get('open_pnl'))
    from_positions = open_pnl is not None
    if open_pnl is None:
        open_pnl = _number(state, 'openNetPnL')
    if open_pnl is None and state_equity is not None and balance is not None:
        open_pnl = state_equity - balance
    if from_positions and balance is not None:
        equity = _cents(balance + open_pnl)
    elif state_equity is not None:
        equity = state_equity
    elif balance is not None and open_pnl is not None:
        equity = _cents(balance + open_pnl)
    else:
        equity = None
    return balance, equity, free_margin, open_pnl


def _account_figures(config: UserConfig, state: dict[str, Any], info: dict[str, Any],
                     summary: dict[str, Any] | None) -> dict[str, Any]:
    """Today figures for the app window (5:00 PM New York reset).

    Rebuilt closed rows are the app's Closed Positions view, so their gross P&L
    wins over state `todayGross` (whose day window can start earlier). Fees use
    per-row broker commissions when present, the boundary-sample state delta
    second, and the state fee only when its window matches the rebuilt rows.
    """
    balance, equity, free_margin, open_pnl = _open_and_equity(state, info)
    broker_gross = _number(state, 'todayGross')
    broker_fees = _number(state, 'todayFees')
    broker_net = _number(state, 'todayNet')
    rebuilt = summary is not None
    rebuilt_gross = summary['gross'] if rebuilt else None
    rebuilt_fee = summary.get('fee') if rebuilt else None

    base = state_baseline(config)
    adj_gross: Decimal | None = None
    adj_fee: Decimal | None = None
    adj_net: Decimal | None = None
    if base:
        at_reset = _dec(base.get('todayGross'))
        if broker_gross is not None and at_reset is not None:
            adj_gross = broker_gross - at_reset
        at_reset = _dec(base.get('todayFees'))
        if broker_fees is not None and at_reset is not None:
            adj_fee = broker_fees - at_reset
        at_reset = _dec(base.get('todayNet'))
        if broker_net is not None and at_reset is not None:
            adj_net = broker_net - at_reset

    if rebuilt_gross is not None:
        today_gross = rebuilt_gross
    elif adj_gross is not None:
        today_gross = _cents(adj_gross)
    else:
        today_gross = broker_gross

    today_fee: Decimal | None = None
    fee_source = ''
    if rebuilt and rebuilt_fee is not None:
        today_fee = abs(_cents(rebuilt_fee))
        fee_source = 'rows'
    elif adj_fee is not None:
        today_fee = abs(_cents(adj_fee))
        fee_source = 'baseline'
    elif rebuilt_gross is None:
        if broker_fees is not None:
            today_fee = abs(broker_fees)
            fee_source = 'state'
    elif broker_gross is not None and broker_fees is not None and abs(broker_gross - rebuilt_gross) <= _TOL:
        today_fee = abs(broker_fees)
        fee_source = 'state'

    if today_gross is not None and today_fee is not None:
        today_net = _cents(today_gross - today_fee)
    elif not rebuilt:
        if adj_net is not None:
            today_net = _cents(adj_net)
        else:
            today_net = broker_net
    else:
        today_net = None
    return {'balance': balance, 'equity': equity, 'free_margin': free_margin, 'open_pnl': open_pnl,
            'today_gross': today_gross, 'today_fee': today_fee, 'today_net': today_net,
            'fee_source': fee_source}


def trade_locker_report(config: UserConfig, *, include_fills: bool = False, tz: Any = None) -> str:
    account, rows, state, info = _read(config, zone=tz, include_fills=include_fills)
    fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')

    count = _number(state, 'todayTradesCount')
    summary = None if info.get('orders_error') else closed_summary(rows, tz)
    fig = _account_figures(config, state, info, summary)
    balance, equity, free_margin = fig['balance'], fig['equity'], fig['free_margin']
    open_pnl = fig['open_pnl']
    today_gross, today_fee, today_net = fig['today_gross'], fig['today_fee'], fig['today_net']
    lines = [f"🏦 TradeLocker · {account} · fetched {fetched}",
             f"Balance: {_money(balance)}",
             f"Equity: {_money(equity)}",
             f"Free margin: {_money(free_margin)}",
             f"Open net P&L: {_money(open_pnl)}",
             f"Today gross P&L: {_money(today_gross)}",
             f"Today fees: {_money(today_fee)}",
             f"Today net P&L: {_money(today_net)}",
             f"Today trade count (broker): {'unavailable' if count is None else format(count, 'f')}",
             f"Day resets: {trading_day.RESET_TEXT}"]

    if info.get('orders_error'):
        lines.append(f"Closed positions: unavailable ({info['orders_error']}).")
    else:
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
        lines.append(f"Total P&L: {_money(today_gross)}")
        if summary.get('unpriced'):
            lines.append(f"Unpriced (non-USD quote): {summary['unpriced']}")
        if today_fee is not None:
            lines.append(f"Fee: -{today_fee:.2f}")
            lines.append(f"Net after fees: {_money(today_net)}")
        else:
            lines.append('Fee: unavailable')
            lines.append('Net after fees: unavailable')
            lines.append('Fee syncs at the next 5 PM New York reset.')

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


def snapshot_report(snap: dict[str, Any] | None) -> str | None:
    """Short broker report from a cached account snapshot (no network wait)."""
    if not isinstance(snap, dict) or not snap.get('available'):
        return None

    def money(value: Any) -> str:
        if value is None:
            return 'unavailable'
        try:
            return _money(Decimal(str(value)))
        except (InvalidOperation, ValueError, TypeError):
            return 'unavailable'

    try:
        fetched = datetime.fromtimestamp(
            float(snap.get('fetched') or time.time()), timezone.utc).strftime('%H:%M:%S UTC')
    except (TypeError, ValueError, OSError, OverflowError):
        fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')
    lines = [
        f"🏦 TradeLocker · {snap.get('account') or '?'} · fetched {fetched}",
        f"Balance: {money(snap.get('balance'))}",
        f"Equity: {money(snap.get('equity'))}",
        f"Free margin: {money(snap.get('free_margin'))}",
        f"Open net P&L: {money(snap.get('open_net_pnl'))}",
        f"Today gross P&L: {money(snap.get('today_gross'))}",
        f"Today fees: {money(snap.get('today_fees'))}",
        f"Today net P&L: {money(snap.get('today_net'))}",
    ]
    if snap.get('orders_error'):
        lines.append(f"Closed positions: unavailable ({str(snap['orders_error'])[:120]}).")
    else:
        count = snap.get('today_count')
        lines.append(f"Closed positions: {'unavailable' if count is None else int(count)}")
        lines.append(f"Amount: {float(snap.get('lots') or 0.0):.2f} lots")
        if snap.get('today_wins') is not None and snap.get('today_losses') is not None:
            lines.append(
                f"Wins: {int(snap['today_wins'])} · Losses: {int(snap['today_losses'])} · "
                f"Win rate: {float(snap.get('today_win_rate') or 0.0):.1f}%"
            )
        if snap.get('unpriced'):
            lines.append(f"Unpriced (non-USD quote): {int(snap['unpriced'])}")
    if snap.get('today_fees') is None and not snap.get('orders_error'):
        lines.append('Fees sync at the next 5 PM New York reset.')
    lines.append(f"Day resets: {trading_day.RESET_TEXT}")
    return '\n'.join(lines)


def trade_locker_pnl_report(config: UserConfig, period: str = 'today', *, tz: Any = None) -> str:
    """Broker P&L for today, the last 7/30 broker days, or all broker history."""
    key = normalize_pnl_period(period)
    if key is None:
        raise ValueError(f'Unknown P&L period: {period}')
    if key == 'today':
        return trade_locker_report(config, tz=tz)

    account, rows, state, info = _read(config, zone=tz, include_fills=False)
    fetched = datetime.now(timezone.utc).strftime('%H:%M:%S UTC')
    title = {'week': 'Last 7 days', 'month': 'Last 30 days', 'all': 'All time'}[key]
    if info.get('orders_error'):
        return (
            f"🏦 TradeLocker · {account} · fetched {fetched}\n"
            f"P&L · {title}: unavailable ({info['orders_error']})."
        )

    summary = period_summary(rows, key)
    if key == 'all':
        stamps = [int(r.get('ts') or 0) for r in rows if r.get('ts')]
        range_line = f"Range: {_day_label(min(stamps))} → now" if stamps else 'Range: no closed positions'
    else:
        range_line = f"From: {_day_label(summary['start_ms'])} → now"

    balance, equity, _free_margin, open_pnl = _open_and_equity(state, info)

    lines = [
        f"📊 Broker P&L · {title}",
        f"Account: {account} · fetched {fetched}",
        range_line,
        '',
        f"Closed positions: {summary['count']}",
        f"Amount: {summary['lots']:.2f} lots",
        f"Total P&L: {_money(summary['gross'])}",
    ]
    if summary.get('unpriced'):
        lines.append(f"Unpriced (non-USD quote): {summary['unpriced']}")
    lines += [
        '',
        f"Balance: {_money(balance)}",
        f"Equity: {_money(equity)}",
        f"Open net P&L: {_money(open_pnl)}",
        '',
        'Total P&L is before fees. Broker history has no fee or swap data for past days.',
        "For today's fees and net, use /today.",
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- mainframe overlay
def _trade_ref(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row or row.get('pnl') is None:
        return None
    return {'symbol': str(row.get('symbol') or ''), 'side': str(row.get('side') or ''),
            'mode': '', 'net': float(_cents(row['pnl']))}


def _symbol_groups(rows: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        name = str(r.get('symbol') or 'unknown')
        slot = groups.setdefault(name, {'name': name, 'trades': 0, 'wins': 0, 'net': Decimal('0.00')})
        slot['trades'] += 1
        pnl = r.get('pnl')
        if pnl is not None:
            slot['net'] += pnl
            if pnl > 0:
                slot['wins'] += 1
    out = [{**g, 'net': float(_cents(g['net']))} for g in groups.values()]
    out.sort(key=lambda x: (-x['net'], -x['trades'], x['name']))
    return out[:limit]


def _point_ts(value: Any) -> float:
    """Normalize a broker or Brain timestamp to Unix seconds."""
    try:
        raw = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if raw > 1e11:  # TradeLocker timestamps are milliseconds
        raw /= 1000.0
    return raw if raw > 0 else 0.0


def equity_curve_points(rows: list[dict[str, Any]], *, balance: Any = None,
                        equity: Any = None, now: Any = None) -> list[dict[str, Any]]:
    """Time-based account equity and profit points from closed-position rows.

    Profit is the cumulative net P&L (gross P&L less commission and swap when
    the row carries them). Equity adds that profit to the starting balance,
    derived from the current balance, and ends at the live account equity.
    """
    ordered = sorted((r for r in (rows or []) if isinstance(r, dict) and r.get('pnl') is not None),
                     key=lambda r: int(r.get('ts') or 0))
    if not ordered:
        return []
    nets: list[float] = []
    for r in ordered:
        pnl = float(r.get('pnl') or 0.0)
        fee = float(r.get('fee')) if r.get('fee') is not None else 0.0
        swap = float(r.get('swap')) if r.get('swap') is not None else 0.0
        nets.append(pnl - fee - swap)
    base_equity: float | None = None
    if balance is not None:
        try:
            base_equity = float(balance) - sum(nets)
        except (TypeError, ValueError):
            base_equity = None
    points: list[dict[str, Any]] = []
    run = 0.0
    for row, net in zip(ordered, nets):
        t = _point_ts(row.get('ts'))
        if not t:
            t = points[-1]['t'] if points else 0.0
        run += net
        eq = (base_equity + run) if base_equity is not None else run
        fee = float(row.get('fee')) if row.get('fee') is not None else 0.0
        swap = float(row.get('swap')) if row.get('swap') is not None else 0.0
        points.append({
            'ts': int(t), 't': t,
            'equity': round(eq, 2), 'profit': round(run, 2),
            'value': round(run, 2), 'pnl': round(net, 2),
            'gross': round(float(row.get('pnl') or 0.0), 2),
            'fees': round(fee + swap, 2),
            'symbol': str(row.get('symbol') or ''), 'label': '',
        })
    # End at the live equity (balance + open P&L) so the curve reaches today.
    if balance is not None or equity is not None:
        try:
            cur_raw = float(now if now is not None else time.time())
        except (TypeError, ValueError):
            cur_raw = time.time()
        cur_t = _point_ts(cur_raw)
        last_t = points[-1]['t']
        if cur_t <= last_t:
            cur_t = last_t + 1.0
        if equity is not None:
            cur_eq = float(equity)
        elif balance is not None:
            cur_eq = (base_equity + run) if base_equity is not None else run
        else:
            cur_eq = points[-1]['equity']
        points.append({
            'ts': int(cur_t), 't': cur_t,
            'equity': round(cur_eq, 2), 'profit': round(run, 2),
            'value': round(run, 2), 'pnl': 0.0, 'gross': 0.0, 'fees': 0.0,
            'symbol': '', 'label': '', 'current': True,
        })
    for p in points:
        try:
            p['label'] = datetime.fromtimestamp(float(p['t']), timezone.utc).strftime('%m-%d %H:%M')
        except (TypeError, ValueError, OSError, OverflowError):
            p['label'] = ''
    return points


def profit_curve_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Profit-only view of equity points, with timestamp values for the chart."""
    out: list[dict[str, Any]] = []
    for p in points or []:
        profit = float(p.get('profit') or 0.0)
        out.append({'ts': p.get('ts'), 't': p.get('t'), 'profit': profit, 'value': profit,
                    'label': p.get('label') or '', 'current': bool(p.get('current'))})
    return out


def _snapshot_from_read(config: UserConfig, account: str, rows: list[dict[str, Any]],
                        state: dict[str, Any], info: dict[str, Any], zone: Any = None) -> dict[str, Any]:
    """Build one broker-app snapshot from data returned by `_read`."""
    orders_error = info.get('orders_error')
    summary = closed_summary(rows, zone)
    fig = _account_figures(config, state, info, None if orders_error else summary)
    balance, equity, free_margin = fig['balance'], fig['equity'], fig['free_margin']
    open_pnl = fig['open_pnl']
    today_gross, today_fee, today_net = fig['today_gross'], fig['today_fee'], fig['today_net']
    mode = ''
    try:
        creds = config.credentials if isinstance(config.credentials, dict) else {}
        mode = str(creds.get('selected_environment') or creds.get('environment') or '').strip().lower()
    except Exception:  # noqa: BLE001
        mode = ''
    snap: dict[str, Any] = {
        'available': True,
        'view': 'app',
        'account': account,
        'account_mode': mode,
        'balance': float(balance) if balance is not None else None,
        'equity': float(equity) if equity is not None else None,
        'free_margin': float(free_margin) if free_margin is not None else None,
        'open_net_pnl': float(open_pnl) if open_pnl is not None else None,
        'today_gross': float(today_gross) if today_gross is not None else None,
        'today_fees': float(today_fee) if today_fee is not None else None,
        'today_net': float(today_net) if today_net is not None else None,
        'today_count': None,
        'lots': float(summary['lots']),
        'unpriced': int(summary['unpriced']),
        'orders_error': orders_error,
        'fetched': time.time(),
        'equity_points': [],
        'profit_points': [],
        'equity_timeline': [],
        'profit_timeline': [],
        'equity_curve_points': [],
        'profit_curve': [],
    }
    if orders_error:
        snap.update({
            'today_count': None, 'today_wins': None, 'today_losses': None, 'today_scratch': None,
            'today_win_rate': None, 'today_avg_win': None, 'today_avg_loss': None,
            'today_profit_factor': None, 'today_gross_wins': None, 'today_gross_losses': None,
            'today_best': None, 'today_worst': None, 'today_by_symbol': [],
            'all_time_gross': None, 'all_time_count': None, 'all_time_lots': None, 'all_time_unpriced': None,
            'week_gross': None, 'week_count': None, 'month_gross': None, 'month_count': None,
            'equity_curve': [],
        })
    else:
        day_rows = summary['rows']
        priced = [r for r in day_rows if r.get('pnl') is not None]
        win_rows = [r for r in priced if r['pnl'] > 0]
        loss_rows = [r for r in priced if r['pnl'] < 0]
        gross_win = sum((r['pnl'] for r in win_rows), Decimal('0.00'))
        gross_loss = abs(sum((r['pnl'] for r in loss_rows), Decimal('0.00')))
        best_row = max(priced, key=lambda r: r['pnl']) if priced else None
        worst_row = min(priced, key=lambda r: r['pnl']) if priced else None
        ordered = sorted(rows or [], key=lambda r: int(r.get('ts') or 0))
        all_priced = [r for r in ordered if r.get('pnl') is not None]
        all_gross = _cents(sum((r['pnl'] for r in all_priced), Decimal('0.00')))
        all_lots = sum((Decimal(r.get('qty') or 0) for r in ordered), Decimal('0.00'))
        week = period_summary(rows, 'week')
        month = period_summary(rows, 'month')
        curve: list[float] = []
        run = Decimal('0.00')
        for r in ordered:
            if r.get('pnl') is not None:
                run += r['pnl']
            curve.append(float(_cents(run)))
        eq_points = equity_curve_points(ordered, balance=balance, equity=equity,
                                        now=snap['fetched'])
        p_points = profit_curve_points(eq_points)
        snap.update({
            'today_count': int(summary['count']),
            'today_wins': len(win_rows),
            'today_losses': len(loss_rows),
            'today_scratch': len(priced) - len(win_rows) - len(loss_rows),
            'today_win_rate': round(100.0 * len(win_rows) / len(priced), 1) if priced else 0.0,
            'today_avg_win': round(float(gross_win / len(win_rows)), 2) if win_rows else 0.0,
            'today_avg_loss': round(-float(gross_loss / len(loss_rows)), 2) if loss_rows else 0.0,
            'today_profit_factor': round(float(gross_win / gross_loss), 2) if gross_loss > Decimal('0.00') else None,
            'today_gross_wins': float(_cents(gross_win)),
            'today_gross_losses': float(_cents(gross_loss)),
            'today_best': _trade_ref(best_row),
            'today_worst': _trade_ref(worst_row),
            'today_by_symbol': _symbol_groups(day_rows),
            'all_time_gross': float(all_gross),
            'all_time_count': len(ordered),
            'all_time_lots': float(all_lots),
            'all_time_unpriced': sum(1 for r in ordered if r.get('pnl') is None),
            'week_gross': float(week['gross']),
            'week_count': int(week['count']),
            'month_gross': float(month['gross']),
            'month_count': int(month['count']),
            'equity_curve': curve[-160:],
            'equity_points': eq_points,
            'profit_points': p_points,
            'equity_timeline': eq_points,
            'profit_timeline': p_points,
            'equity_curve_points': eq_points,
            'profit_curve': p_points,
        })
    return snap


def _snapshot_refresh_worker(config: UserConfig, key: tuple, zone: Any) -> None:
    try:
        account, rows, state, info = _read(config, zone=zone, orders_ttl=_SNAPSHOT_ORDERS_TTL)
        snap = _snapshot_from_read(config, account, rows, state, info, zone)
        with _GUARD:
            _SNAPSHOT_CACHE[key] = (time.monotonic(), snap)
            _SNAPSHOT_RETRY_AT.pop(key, None)
    except Exception as exc:  # noqa: BLE001
        _log.info('TradeLocker snapshot refresh failed: %s', report_error_hint(exc))
        with _GUARD:
            _SNAPSHOT_RETRY_AT[key] = time.monotonic() + _SNAPSHOT_RETRY_SECONDS
    finally:
        with _GUARD:
            _SNAPSHOT_REFRESHING.discard(key)


def _start_snapshot_refresh(config: UserConfig, key: tuple, zone: Any) -> None:
    with _GUARD:
        if key in _SNAPSHOT_REFRESHING:
            return
        if time.monotonic() < _SNAPSHOT_RETRY_AT.get(key, 0.0):
            return
        _SNAPSHOT_REFRESHING.add(key)
    threading.Thread(target=_snapshot_refresh_worker, args=(config, key, zone),
                     name='tl-snapshot', daemon=True).start()


def account_snapshot(config: UserConfig, ttl: float = 15.0, zone: Any = None,
                     wait: bool = True) -> dict[str, Any]:
    """Cached broker-app figures for the Mainframe (empty dict when unavailable).

    A cached snapshot is returned at once and refreshed in the background, even
    when it is stale, so pages and commands never wait for the broker. With no
    snapshot yet, wait=True reads once synchronously; wait=False starts the
    background refresh and returns {}.
    """
    if not config.credentials or not str(config.account_id or '').strip():
        return {}
    key = (_key(config.credentials), str(config.account_id or ''), str(zone))
    now = time.monotonic()
    with _GUARD:
        cached = _SNAPSHOT_CACHE.get(key)
    if cached and ttl and ttl > 0 and now - cached[0] < ttl:
        return cached[1]
    if cached:
        _start_snapshot_refresh(config, key, zone)
        return cached[1]
    if not wait:
        _start_snapshot_refresh(config, key, zone)
        return {}
    try:
        account, rows, state, info = _read(config, zone=zone, orders_ttl=_SNAPSHOT_ORDERS_TTL)
    except Exception:
        with _GUARD:
            cached = _SNAPSHOT_CACHE.get(key)
        if cached:
            return cached[1]  # keep the last good broker figures if a read fails
        with _GUARD:
            _SNAPSHOT_RETRY_AT[key] = time.monotonic() + _SNAPSHOT_RETRY_SECONDS
        raise
    snap = _snapshot_from_read(config, account, rows, state, info, zone)
    with _GUARD:
        _SNAPSHOT_CACHE[key] = (time.monotonic(), snap)
    return snap


def apply_snapshot(status: dict[str, Any], snap: dict[str, Any]) -> dict[str, Any]:
    """Put broker-app figures into an engine status dict (in place)."""
    if not isinstance(status, dict) or not snap:
        return status
    if snap.get('balance') is not None:
        status['account_balance'] = snap['balance']
    if snap.get('equity') is not None:
        status['equity'] = snap['equity']
    if snap.get('open_net_pnl') is not None:
        status['unrealized_pnl'] = snap['open_net_pnl']
    status['daily_realized_pnl'] = snap.get('today_net')
    status['daily_fees'] = snap.get('today_fees')
    if snap.get('today_gross') is not None:
        status['today_gross_pnl'] = snap['today_gross']
    if snap.get('all_time_gross') is not None:
        status['total_pnl'] = snap['all_time_gross']
    if snap.get('today_count') is not None:
        status['trade_count'] = snap['today_count']
    status['account_view'] = 'app'
    return status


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
        'view', 'account', 'account_mode', 'balance', 'equity', 'open_net_pnl', 'today_gross',
        'today_fees', 'today_net', 'today_count', 'lots', 'unpriced', 'orders_error',
        'week_gross', 'week_count', 'month_gross', 'month_count', 'all_time_gross', 'all_time_count')}
    apply_snapshot(status, snap)
    return figures

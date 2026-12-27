"""Copy trading: mirror real orders from the active account to linked accounts.

The bot still runs ONE strategy on ONE active account. A ``CopyBrokerClient``
wraps that account's broker client and copies every real order to each linked
account ("copy account"):

  * place market order (entry / add / flip-open)   -> mapped symbol + own risk size
  * close position (full exit)                      -> mapped symbol, follower's own qty
  * trailing stop change                            -> mapped symbol
  * close()                                         -> closes every follower client

Accounts can be on ANY supported broker (Tradovate, TradeLocker, NinjaTrader,
Vest): the login and account are stored per copy account, so several brokers
and several accounts per broker can be linked at the same time.

Size accuracy: the primary trade's risk as a fraction of the primary account's
equity is copied to the follower's equity, then the follower broker's own
``quantity_for_risk`` (contract specs + free margin) turns that risk into lots
or contracts. Symbol mapping goes through ``route_symbol_for_broker`` so a
TradeLocker US100 order becomes MNQ on Tradovate, MES on NinjaTrader, etc.
When a follower cannot take the market safely (no equivalent symbol, unsupported
market, unreadable balance, size below the broker minimum, dry Vest account),
the copy is SKIPPED and the reason is recorded instead of firing a wrong order.
"""

from __future__ import annotations

import functools
import inspect
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from bot.brokers import create_broker_client, normalize_broker_name

_MIRRORED = frozenset({
    "place_market_order",
    "close_symbol_position",
    "close_partial_position",
    "modify_position_stop_loss",
    "update_stop",
    "close",
})
COPY_BROKERS = ("tradovate", "tradelocker", "ninjatrader", "vest")

_MAX_EVENTS = 60
_MAX_RISK_FRACTION = 0.25      # never copy more than 25% of an account per trade

_LOCK = threading.RLock()
_RESULTS: dict[int, dict[str, Any]] = {}
_OPEN: dict[int, dict[str, dict[str, Any]]] = {}     # tracked copies, saved to disk
_EQUITY: dict[int, dict[str, dict[str, Any]]] = {}   # day-start equity per copy account
_MONITORS: dict[int, dict[str, dict[str, Any]]] = {}  # software-stop watchers (runtime)
_LOADED_PATH: str | None = None
_MONITOR_STARTED = False


def _state_path() -> str:
    raw = os.getenv("COPY_STATE_FILE", "").strip()
    return raw or str(Path("data") / "copy_state.json")


def _ensure_loaded() -> None:
    """Load saved copy status and tracked copies once per state file."""
    global _LOADED_PATH
    with _LOCK:
        path = _state_path()
        if _LOADED_PATH == path:
            return
        _LOADED_PATH = path
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 - missing or bad state file: start clean
            return
        if not isinstance(data, dict):
            return
        for uid_raw, rows in (data.get("events") or {}).items():
            try:
                uid = int(uid_raw)
            except (TypeError, ValueError):
                continue
            slot = _RESULTS.setdefault(uid, {"events": [], "accounts": {}})
            if isinstance(rows, list):
                slot["events"] = [dict(r) for r in rows if isinstance(r, dict)][-_MAX_EVENTS:]
        for uid_raw, rows in (data.get("accounts") or {}).items():
            try:
                uid = int(uid_raw)
            except (TypeError, ValueError):
                continue
            slot = _RESULTS.setdefault(uid, {"events": [], "accounts": {}})
            if isinstance(rows, dict):
                slot["accounts"] = {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}
        for uid_raw, rows in (data.get("open") or {}).items():
            try:
                uid = int(uid_raw)
            except (TypeError, ValueError):
                continue
            if isinstance(rows, dict):
                _OPEN[uid] = {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}
        for uid_raw, rows in (data.get("equity") or {}).items():
            try:
                uid = int(uid_raw)
            except (TypeError, ValueError):
                continue
            if isinstance(rows, dict):
                _EQUITY[uid] = {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}


def _save_state() -> None:
    with _LOCK:
        path = _state_path()
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "events": {str(u): s.get("events", []) for u, s in _RESULTS.items()},
                "accounts": {str(u): s.get("accounts", {}) for u, s in _RESULTS.items()},
                "open": {str(u): rows for u, rows in _OPEN.items()},
                "equity": {str(u): rows for u, rows in _EQUITY.items()},
            }
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, path)
            try:
                from bot import cloud_store
                cloud_store.request_sync()
            except Exception:  # noqa: BLE001 - backup must never break a trade
                pass
        except Exception:  # noqa: BLE001 - saving must never break a trade
            pass


def _rec_id(key: str, primary_symbol: str) -> str:
    return f"{key}|{str(primary_symbol).upper()}"


def _open_put(uid: int, rec: dict[str, Any]) -> None:
    with _LOCK:
        _ensure_loaded()
        _OPEN.setdefault(uid, {})[_rec_id(rec["key"], rec["primary_symbol"])] = dict(rec)
        _save_state()


def _open_update(uid: int, key: str, primary_symbol: str, **fields: Any) -> dict[str, Any] | None:
    with _LOCK:
        _ensure_loaded()
        slot = _OPEN.setdefault(uid, {})
        rid = _rec_id(key, primary_symbol)
        if rid not in slot:
            return None
        slot[rid].update(fields)
        _save_state()
        return dict(slot[rid])


def _open_remove(uid: int, key: str, primary_symbol: str) -> None:
    with _LOCK:
        _ensure_loaded()
        slot = _OPEN.get(uid) or {}
        if slot.pop(_rec_id(key, primary_symbol), None) is not None:
            _save_state()


def _open_records(uid: int) -> list[dict[str, Any]]:
    with _LOCK:
        _ensure_loaded()
        return [dict(r) for r in (_OPEN.get(uid) or {}).values()]


# ------------------------------------------------------- software stop watcher ---

def _watch_enabled() -> bool:
    return os.getenv("COPY_SOFTWARE_STOP", "1").strip().lower() not in {"0", "false", "off", "no"}


def _watch_seconds() -> float:
    try:
        v = float(os.getenv("COPY_WATCH_SECONDS", "3") or 3)
    except (TypeError, ValueError):
        v = 3.0
    return min(max(v, 0.2), 60.0)


def _ensure_monitor_thread() -> None:
    global _MONITOR_STARTED
    with _LOCK:
        if _MONITOR_STARTED:
            return
        _MONITOR_STARTED = True
    threading.Thread(target=_monitor_loop, name="copy-software-stop", daemon=True).start()


def _register_monitor(uid: int, rec: dict[str, Any], client: Any, acc: dict[str, Any]) -> None:
    if not _watch_enabled():
        return
    try:
        stop = float(rec.get("stop") or 0.0)
        side = int(rec.get("side") or 0)
    except (TypeError, ValueError):
        return
    if stop <= 0 or side == 0:
        return
    entry = {
        "client": client, "acc": dict(acc), "follower_symbol": str(rec["follower_symbol"]),
        "side": side, "stop": stop, "key": rec["key"], "label": _label(acc),
        "primary_symbol": str(rec["primary_symbol"]),
    }
    with _LOCK:
        _MONITORS.setdefault(uid, {})[_rec_id(rec["key"], rec["primary_symbol"])] = entry
    _ensure_monitor_thread()


def _unregister_monitor(uid: int, key: str, primary_symbol: str) -> None:
    with _LOCK:
        (_MONITORS.get(uid) or {}).pop(_rec_id(key, primary_symbol), None)


def _clear_monitors(uid: int) -> None:
    with _LOCK:
        _MONITORS.pop(uid, None)


def _set_monitor_stop(uid: int, key: str, primary_symbol: str, stop: float) -> None:
    with _LOCK:
        entry = (_MONITORS.get(uid) or {}).get(_rec_id(key, primary_symbol))
        if entry is not None:
            entry["stop"] = float(stop)


def _monitor_pass() -> None:
    """One check of every software-stop copy. Closes any copy whose price crossed its stop."""
    with _LOCK:
        snapshot = [(uid, rid, dict(entry)) for uid, m in _MONITORS.items() for rid, entry in m.items()]
    for uid, _rid, entry in snapshot:
        try:
            price = _price(entry["client"], entry["follower_symbol"])
            if price is None:
                continue
            side, stop = int(entry["side"]), float(entry["stop"])
            hit = (side > 0 and price <= stop) or (side < 0 and price >= stop)
            if not hit:
                continue
            _close_position_on(uid, entry["client"], entry["acc"], entry["follower_symbol"],
                               entry["label"], entry["primary_symbol"])
            _open_remove(uid, entry["key"], entry["primary_symbol"])
            _unregister_monitor(uid, entry["key"], entry["primary_symbol"])
            _event(uid, entry["key"], entry["label"], "stop", entry["primary_symbol"], True,
                   f"software stop hit at ~{price:.6g}; closed {entry['follower_symbol']}")
        except Exception as exc:  # noqa: BLE001
            _event(uid, entry["key"], entry["label"], "stop", entry["primary_symbol"], False,
                   f"software stop close failed: {exc}")


def _monitor_loop() -> None:
    """Watch copies that have NO broker-side stop (Vest) and close them at the stop."""
    while True:
        time.sleep(_watch_seconds())
        _monitor_pass()


# ----------------------------------------------------------------- results ---

def _now() -> float:
    return time.time()


def _event(uid: int, key: str, label: str, action: str, symbol: str,
           ok: bool, detail: str) -> None:
    row = {
        "ts": _now(), "key": key, "label": label, "action": action,
        "symbol": symbol, "ok": bool(ok), "detail": str(detail or "")[:220],
    }
    with _LOCK:
        _ensure_loaded()
        slot = _RESULTS.setdefault(uid, {"events": [], "accounts": {}})
        slot["events"].append(row)
        if len(slot["events"]) > _MAX_EVENTS:
            del slot["events"][:-_MAX_EVENTS]
        slot["accounts"][key] = row
        _save_state()


def account_status(uid: int, acc: dict[str, Any]) -> dict[str, Any] | None:
    """Last copy result for one copy account, or None. Survives restarts."""
    with _LOCK:
        _ensure_loaded()
        slot = _RESULTS.get(uid) or {}
        return dict((slot.get("accounts") or {}).get(copy_key(acc)) or {}) or None


def last_events(uid: int, limit: int = 6) -> list[dict[str, Any]]:
    with _LOCK:
        _ensure_loaded()
        slot = _RESULTS.get(uid) or {}
        return [dict(r) for r in (slot.get("events") or [])[-max(1, limit):]]


def reset_results(uid: int | None = None) -> None:
    global _LOADED_PATH
    with _LOCK:
        if uid is None:
            _RESULTS.clear()
            _OPEN.clear()
            _EQUITY.clear()
            _MONITORS.clear()
        else:
            _RESULTS.pop(uid, None)
            _OPEN.pop(uid, None)
            _EQUITY.pop(uid, None)
            _MONITORS.pop(uid, None)
        _LOADED_PATH = _state_path()      # do not reload the old file after a reset


def reload_state() -> None:
    """Test helper: forget memory and load the saved state file again."""
    global _LOADED_PATH
    with _LOCK:
        _RESULTS.clear()
        _OPEN.clear()
        _EQUITY.clear()
        _MONITORS.clear()
        _LOADED_PATH = None
    _ensure_loaded()


def copy_key(acc: dict[str, Any]) -> str:
    return "|".join((
        str(acc.get("broker") or "").lower(),
        str(acc.get("environment") or "").lower(),
        str(acc.get("account_id") or ""),
    ))


def _label(acc: dict[str, Any]) -> str:
    env = f" {acc.get('environment')}" if acc.get("environment") in {"demo", "live"} else ""
    name = f" ({acc.get('account_spec')})" if acc.get("account_spec") and \
        str(acc.get("account_spec")) != str(acc.get("account_id")) else ""
    return f"{acc.get('broker')}{env} {acc.get('account_id')}{name}"


# ------------------------------------------------------------ config helpers ---

def _config_accounts(config: Any) -> list[dict[str, Any]]:
    raw = getattr(config, "copy_accounts", None) or []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        key = copy_key(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _enabled_accounts(config: Any) -> list[dict[str, Any]]:
    return [a for a in _config_accounts(config) if a.get("enabled", True)]


def _all_copy_accounts(config: Any) -> list[dict[str, Any]]:
    """Every linked copy account, even ones switched OFF.

    OFF only stops NEW copies. A position that is already open still gets the
    close and the stop updates, so switching an account off in Telegram can
    never leave an orphan copy open on the broker.
    """
    return _config_accounts(config)


def _login_for(config: Any, login_id: str) -> dict[str, Any] | None:
    for row in getattr(config, "copy_logins", None) or []:
        if isinstance(row, dict) and str(row.get("id")) == str(login_id):
            return row
    return None


def _same_as_primary(acc: dict[str, Any], config: Any) -> bool:
    """True when a copy account is the active primary account itself."""
    try:
        p_broker = normalize_broker_name(str(getattr(config, "broker", "") or ""))
    except Exception:  # noqa: BLE001
        p_broker = str(getattr(config, "broker", "") or "").lower()
    if str(acc.get("broker") or "").lower() != p_broker:
        return False
    p_id = str(getattr(config, "account_id", "") or "").strip().lower()
    a_id = str(acc.get("account_id") or "").strip().lower()
    if not p_id or a_id != p_id:
        return False
    p_creds = getattr(config, "credentials", None) or {}
    p_env = str(p_creds.get("selected_environment") or p_creds.get("environment") or "").lower()
    a_env = str(acc.get("environment") or "").lower()
    if p_env in {"demo", "live"} and a_env in {"demo", "live"}:
        return p_env == a_env
    return True


# ------------------------------------------------------------ small helpers ---

def _float(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _price(client: Any, symbol: str) -> float | None:
    getter = getattr(client, "get_last_price", None)
    if not callable(getter):
        return None
    try:
        v = _float(getter(symbol))
    except Exception:  # noqa: BLE001
        return None
    return v if v and v > 0 else None


def _equity(client: Any, account_id: Any, account_spec: Any) -> float | None:
    try:
        from bot.margin import fetch_account_funds
        eq, _free = fetch_account_funds(client, account_id, account_spec)
        if eq is not None and eq > 0:
            return float(eq)
    except Exception:  # noqa: BLE001
        pass
    getter = getattr(client, "get_account_balance", None)
    if callable(getter):
        try:
            v = _float(getter(account_id=account_id, account_spec=account_spec))
            if v and v > 0:
                return v
        except Exception:  # noqa: BLE001
            pass
    return None


def _point_value(client: Any, broker: str, symbol: str, price: float | None) -> float | None:
    spec_fn = getattr(client, "contract_spec", None)
    if callable(spec_fn):
        for call in ((symbol, float(price or 0.0)), (symbol,)):
            try:
                spec = spec_fn(*call)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(spec, dict):
                v = _float(spec.get("value_per_point") or spec.get("point_value"))
                if v and v > 0:
                    return v
            break
    try:
        from bot.engine import _symbol_meta
        tick_size, tick_value = _symbol_meta(symbol)
        if tick_size and tick_size > 0 and tick_value and tick_value > 0:
            return float(tick_value) / float(tick_size)
    except Exception:  # noqa: BLE001
        pass
    return None


def _side_int(raw: Any) -> int:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if raw > 0:
            return 1
        if raw < 0:
            return -1
        return 0
    s = str(raw or "").strip().lower()
    if s in {"buy", "long", "b", "1"}:
        return 1
    if s in {"sell", "short", "s", "-1"}:
        return -1
    return 0


def _position_state(client: Any, account_id: Any, symbol: str) -> tuple[str, tuple[int, float] | None]:
    """Return ('open', (side, qty)), ('flat', None) or ('unknown', None).

    'flat' means the broker answered and there is no position. 'unknown' means
    the client cannot report positions, so callers must NOT assume flat.
    """
    getter = getattr(client, "get_open_position", None)
    if not callable(getter):
        return "unknown", None
    try:
        pos = getter(account_id=account_id, symbol=symbol)
    except TypeError:
        try:
            pos = getter(symbol=symbol)
        except Exception:  # noqa: BLE001
            return "unknown", None
    except Exception:  # noqa: BLE001
        return "unknown", None
    if not isinstance(pos, dict):
        return "flat", None
    qty = _float(pos.get("qty") or pos.get("quantity"))
    side = _side_int(pos.get("side"))
    if not qty or qty <= 0 or side == 0:
        return "flat", None
    return "open", (side, qty)


def _open_position(client: Any, account_id: Any, symbol: str) -> tuple[int, float] | None:
    """(side, qty) of the open position, or None when flat or unknown."""
    state, pos = _position_state(client, account_id, symbol)
    return pos if state == "open" else None


def _close_position_on(uid: int, client: Any, acc: dict[str, Any], sym_f: str, label: str, symbol: str) -> None:
    key = copy_key(acc)
    acct = {
        "account_id": str(acc.get("account_id")) if acc.get("account_id") is not None else None,
        "account_spec": str(acc.get("account_spec") or acc.get("account_id") or "") or None,
    }
    closers = getattr(client, "close_symbol_position", None)
    if callable(closers):
        _retry_safe(lambda: closers(account_id=acct["account_id"], symbol=sym_f))
        _event(uid, key, label, "close", symbol, True, f"closed {sym_f}")
        return
    pos = _open_position(client, acct["account_id"], sym_f)
    if pos is None:
        _event(uid, key, label, "close", symbol, True, f"already flat on {sym_f}")
        return
    side, qty = pos
    _bracket_call(client.place_market_order, dict(
        acct, symbol=sym_f, side="sell" if side > 0 else "buy", quantity=float(qty)))
    _event(uid, key, label, "close", symbol, True, f"closed {sym_f} ({qty:g})")


def _day_id() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _daily_limit_money(cfg: Any, equity: float) -> float:
    """The user's daily loss limit, in money, for a copy account of this equity."""
    st = getattr(cfg, "strategy", None)
    mode = str(getattr(st, "daily_loss_mode", "legacy") or "legacy").lower()
    try:
        val = float(getattr(st, "daily_loss_value", 0.0) or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    if mode == "pct" and val > 0:
        return float(equity) * val / 100.0
    if mode == "usd" and val > 0:
        return val
    if mode == "auto":
        return float(equity) * 0.03
    try:
        return float(getattr(st, "max_daily_loss", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _daily_loss_block(uid: int, cfg: Any, key: str, equity: float) -> str | None:
    """Record the copy account's day-start equity and block new copies after its daily loss."""
    day = _day_id()
    with _LOCK:
        _ensure_loaded()
        rows = _EQUITY.setdefault(uid, {})
        rec = rows.get(key)
        if not isinstance(rec, dict) or rec.get("day") != day or not rec.get("start"):
            rows[key] = {"day": day, "start": float(equity)}
            _save_state()
            return None
        start = float(rec.get("start") or equity)
    limit = _daily_limit_money(cfg, start)
    if limit > 0 and float(equity) <= start - limit:
        return (f"daily loss limit hit on this copy account (${start - float(equity):,.0f} down today); "
                "no new copies today")
    return None


def _bracket_call(method: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """Call with stop/target bracket first; drop them when the broker rejects them."""
    try:
        return method(**kwargs)
    except TypeError:
        slim = {k: v for k, v in kwargs.items() if k not in {"stop_loss_price", "take_profit_price"}}
        return method(**slim)


def _retry_safe(fn: Callable[[], Any], attempts: int = 2, pause: float = 0.6) -> Any:
    """Retry an idempotent broker call (a close or a stop change).

    This is never used for a new market order: a timeout there could already
    have filled, so a blind retry could double the copy.
    """
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i + 1 < attempts:
                time.sleep(pause)
    if last is not None:
        raise last
    return None


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _copy_timeout() -> float:
    try:
        value = float(os.getenv("COPY_ORDER_TIMEOUT", "15") or 15)
    except (TypeError, ValueError):
        value = 15.0
    return min(max(value, 2.0), 60.0)


def _round_down_qty(qty: float, step: float) -> float:
    if step <= 0:
        return qty
    units = math.floor(qty / step + 1e-9)
    return round(units * step, 10)


# --------------------------------------------------------- copy broker client ---

class CopyBrokerClient:
    """Broker client proxy that mirrors real orders to linked copy accounts."""

    def __init__(self, primary: Any, *, user_id: int, config_getter: Callable[[], Any] | None,
                 primary_broker: str) -> None:
        self._primary = primary
        self._uid = int(user_id)
        self._config_getter = config_getter or (lambda: None)
        self._broker = normalize_broker_name(primary_broker)
        self._clients: dict[tuple[str, str, str], Any] = {}
        self._lock = threading.RLock()
        self._order_lock = threading.RLock()
        self._reconcile_ready = threading.Event()
        self._reconcile_started = False
        self._reconcile_lock = threading.RLock()

    # -- attribute proxy: keep broker capability checks truthful -----------
    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._primary, name)
        if name in _MIRRORED and callable(attr):
            @functools.wraps(attr)
            def proxied(*args: Any, **kwargs: Any) -> Any:
                return self._mirrored(name, attr, args, kwargs)
            return proxied
        return attr

    def _config(self) -> Any:
        try:
            return self._config_getter()
        except Exception:  # noqa: BLE001
            return None

    def _followers(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        cfg = self._config()
        if cfg is None:
            return []
        source = _all_copy_accounts(cfg) if include_disabled else _enabled_accounts(cfg)
        out = []
        for acc in source:
            if _same_as_primary(acc, cfg):
                continue
            if str(acc.get("broker") or "").lower() not in COPY_BROKERS:
                continue
            out.append(acc)
        return out

    def _fanout(self, followers: list[dict[str, Any]], worker: Callable[[dict[str, Any]], None],
                action: str, symbol: str) -> None:
        """Run one follower copy per thread, in parallel, with a hard time limit.

        A slow or hanging copy broker must never hold up the main account's
        order, exit or stop update. Followers that overrun are reported as
        timed out (the broker may still have filled them, so we say so).
        """
        if not followers:
            return

        def run_one(acc: dict[str, Any]) -> None:
            try:
                worker(acc)
            except Exception as exc:  # noqa: BLE001
                _event(self._uid, copy_key(acc), _label(acc), action, symbol, False,
                       f"{action} failed: {exc}")

        if len(followers) == 1:
            thread = threading.Thread(target=run_one, args=(followers[0],), daemon=True)
            thread.start()
            thread.join(_copy_timeout())
            if thread.is_alive():
                acc = followers[0]
                _event(self._uid, copy_key(acc), _label(acc), action, symbol, False,
                       f"{action} timed out after {_copy_timeout():g}s; check this account")
            return

        threads: list[tuple[threading.Thread, dict[str, Any]]] = []
        for acc in followers:
            thread = threading.Thread(target=run_one, args=(acc,), daemon=True)
            thread.start()
            threads.append((thread, acc))
        deadline = time.time() + _copy_timeout()
        for thread, acc in threads:
            thread.join(max(0.0, deadline - time.time()))
            if thread.is_alive():
                _event(self._uid, copy_key(acc), _label(acc), action, symbol, False,
                       f"{action} timed out after {_copy_timeout():g}s; check this account")

    def _client_for(self, cfg: Any, acc: dict[str, Any], login: dict[str, Any]) -> Any:
        broker = str(acc.get("broker") or login.get("broker") or "").lower()
        broker = normalize_broker_name(broker)
        creds = dict(login.get("credentials") or {})
        env = str(acc.get("environment") or "").lower()
        if broker == "tradelocker" and env in {"demo", "live"}:
            creds["environment"] = env
            creds["selected_environment"] = env
        cache_key = (str(login.get("id")), broker, env if broker == "tradelocker" else "")
        with self._lock:
            client = self._clients.get(cache_key)
            if client is None:
                client = create_broker_client(broker, creds)
                self._clients[cache_key] = client
            return client

    def _account_args(self, acc: dict[str, Any]) -> dict[str, Any]:
        return {
            "account_id": str(acc.get("account_id")) if acc.get("account_id") is not None else None,
            "account_spec": str(acc.get("account_spec") or acc.get("account_id") or "") or None,
        }

    def _close_followers(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    # -- intercepted calls --------------------------------------------------
    def _mirrored(self, name: str, attr: Callable[..., Any], args: tuple[Any, ...],
                  kwargs: dict[str, Any]) -> Any:
        if name == "close":
            try:
                return attr(*args, **kwargs)
            finally:
                _clear_monitors(self._uid)
                self._close_followers()
        with self._order_lock:
            self._wait_reconcile()
            before = self._partial_before(name, kwargs)
            result = attr(*args, **kwargs)      # primary first; it must succeed
            try:
                if name == "place_market_order":
                    self._mirror_place(kwargs)
                elif name == "close_symbol_position":
                    qty_closed = _float(kwargs.get("quantity"))
                    if (before is not None and qty_closed is not None
                            and 0 < qty_closed < float(before) - 1e-12):
                        # A partial close sent through close_symbol_position(quantity=...)
                        # must reduce every copy by the same fraction, never close it all.
                        self._mirror_partial(kwargs, before)
                    else:
                        self._mirror_close(kwargs)
                elif name in {"modify_position_stop_loss", "update_stop"}:
                    self._mirror_stop(kwargs)
                elif name == "close_partial_position":
                    self._mirror_partial(kwargs, before)
            except Exception as exc:  # noqa: BLE001 - copies must never break the primary
                for acc in self._followers(include_disabled=True):
                    _event(self._uid, copy_key(acc), _label(acc), name, str(kwargs.get("symbol") or ""),
                           False, f"copy error: {exc}")
            return result

    def _partial_before(self, name: str, kwargs: dict[str, Any]) -> float | None:
        """Primary position size BEFORE a partial exit, so the copy fraction is known."""
        if name == "close_partial_position":
            pass
        elif name == "close_symbol_position" and _float(kwargs.get("quantity")) is not None:
            pass
        else:
            return None
        cfg = self._config()
        symbol = str(kwargs.get("symbol") or "").strip()
        if cfg is None or not symbol:
            return None
        pos = _open_position(self._primary, getattr(cfg, "account_id", None), symbol)
        return float(pos[1]) if pos else None

    def _guard(self, cfg: Any, symbol: str) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        primary = {
            "broker": self._broker,
            "account_id": getattr(cfg, "account_id", None),
            "account_spec": getattr(cfg, "account_spec", None),
        }
        return cfg, primary, self._followers()

    # -- restart / failed-order repair --------------------------------------
    def start_reconcile(self) -> None:
        """Check saved open copies against the real accounts (runs in a thread)."""
        with self._lock:
            if self._reconcile_started:
                return
            self._reconcile_started = True

        def run() -> None:
            try:
                self.reconcile_open_copies()
            except Exception:  # noqa: BLE001 - repair must never stop the bot
                pass
            finally:
                self._reconcile_ready.set()

        threading.Thread(target=run, name="copy-reconcile", daemon=True).start()

    def _wait_reconcile(self) -> None:
        """Before the first mirrored order, give the startup check a moment."""
        if self._reconcile_ready.is_set():
            return
        self.start_reconcile()
        self._reconcile_ready.wait(3.0)

    def _attach_monitor_from_record(self, client: Any, acc: dict[str, Any], rec: dict[str, Any]) -> None:
        rid = _rec_id(rec["key"], rec["primary_symbol"])
        with _LOCK:
            exists = rid in (_MONITORS.get(self._uid) or {})
        if exists:
            _set_monitor_stop(self._uid, rec["key"], rec["primary_symbol"], float(rec.get("stop") or 0.0))
            return
        if _float(rec.get("stop")) and _float(rec.get("stop")) > 0:
            _register_monitor(self._uid, rec, client, acc)

    def reconcile_open_copies(self) -> None:
        """Compare saved open copies with the real positions and repair drift.

        * Main trade flat, copy still open -> close the copy.
        * Main trade open, copy missing -> warn and stop tracking it.
        * Both open -> keep tracking; re-arm the software stop when needed.
        Unknown position state is never treated as flat.
        """
        # Only one check at a time: the startup thread and a direct call must
        # not both close the same leftover copy.
        with self._reconcile_lock:
            self._reconcile_open_copies_locked()

    def _reconcile_open_copies_locked(self) -> None:
        cfg = self._config()
        if cfg is None:
            return
        records = _open_records(self._uid)
        if not records:
            return
        for rec in records:
            key = str(rec.get("key") or "")
            symbol = str(rec.get("primary_symbol") or "")
            sym_f = str(rec.get("follower_symbol") or "")
            broker = str(rec.get("broker") or "").lower()
            if not symbol or not sym_f or not key:
                continue
            acc = {
                "login_id": str(rec.get("login_id") or ""), "broker": broker,
                "environment": str(rec.get("environment") or ""),
                "account_id": str(rec.get("account_id") or ""),
                "account_spec": str(rec.get("account_spec") or ""),
                "enabled": True, "scale": 1.0,
            }
            label = _label(acc)
            login = _login_for(cfg, str(acc.get("login_id") or ""))
            if login is None:
                _event(self._uid, key, label, "reconcile", symbol, False,
                       "copy login was removed; a copy may still be open on this account")
                continue
            try:
                client = self._client_for(cfg, acc, login)
            except Exception as exc:  # noqa: BLE001
                _event(self._uid, key, label, "reconcile", symbol, False,
                       f"could not log in to check the copy: {exc}")
                continue
            if self._broker == "vest" or getattr(self._primary, "position_feedback", True) is False:
                p_state = "unknown"
            else:
                p_state, _p_pos = _position_state(self._primary, getattr(cfg, "account_id", None), symbol)
            if p_state == "unknown":
                if rec.get("software"):
                    self._attach_monitor_from_record(client, acc, rec)
                elif rec.get("pending") or rec.get("broker_stop"):
                    _event(self._uid, key, label, "reconcile", symbol, False,
                           "main account has no position feed; could not check this saved copy - check this account")
                continue
            acct = self._account_args(acc)
            is_vest = broker == "vest"
            if is_vest or getattr(client, "position_feedback", True) is False:
                f_state = "unknown"
            else:
                f_state, _f_pos = _position_state(client, acct["account_id"], sym_f)
            if f_state == "unknown" and not is_vest:
                _event(self._uid, key, label, "reconcile", symbol, False,
                       f"{broker} has no position feed; could not verify the saved copy {sym_f} - check this account")
                continue
            if p_state == "flat":
                if is_vest or f_state == "open":
                    try:
                        self._close_on(client, acc, sym_f, label, symbol)
                        _event(self._uid, key, label, "reconcile", symbol, True,
                               f"closed leftover copy {sym_f}: the main trade is flat")
                    except Exception as exc:  # noqa: BLE001
                        _event(self._uid, key, label, "reconcile", symbol, False,
                               f"leftover copy close failed: {exc}")
                        continue
                _open_remove(self._uid, key, symbol)
                _unregister_monitor(self._uid, key, symbol)
                continue
            if not is_vest and f_state == "flat":
                _event(self._uid, key, label, "reconcile", symbol, False,
                       f"main trade is open but the copy {sym_f} was not found; stopped tracking it")
                _open_remove(self._uid, key, symbol)
                _unregister_monitor(self._uid, key, symbol)
                continue
            if rec.get("pending"):
                _open_update(self._uid, key, symbol, pending=False)
            if rec.get("software"):
                self._attach_monitor_from_record(client, acc, rec)

    def _mirror_place(self, kwargs: dict[str, Any]) -> None:
        cfg = self._config()
        if cfg is None:
            return
        symbol = str(kwargs.get("symbol") or "").strip()
        side = _side_int(kwargs.get("side"))
        qty_p = _float(kwargs.get("quantity")) or 0.0
        stop_p = _float(kwargs.get("stop_loss_price"))
        take_p = _float(kwargs.get("take_profit_price"))
        if not symbol or side == 0 or qty_p <= 0:
            return
        _cfg, primary, followers = self._guard(cfg, symbol)
        if not followers:
            return

        price_p = _price(self._primary, symbol)
        price_for_risk = price_p
        vpp_p = _point_value(self._primary, self._broker, symbol, price_p)
        equity_p = _equity(self._primary, primary["account_id"], primary["account_spec"])
        risk_frac: float | None = None
        if stop_p is not None and price_for_risk is not None and vpp_p and equity_p:
            risk_money_p = abs(price_for_risk - stop_p) * vpp_p * qty_p
            if risk_money_p > 0:
                risk_frac = risk_money_p / equity_p
        if risk_frac is not None and not (0 < risk_frac <= _MAX_RISK_FRACTION):
            risk_frac = None

        self._fanout(
            followers,
            lambda acc: self._copy_open(cfg, acc, symbol, side, stop_p, take_p, price_p, risk_frac),
            "open", symbol,
        )

    def _copy_open(self, cfg: Any, acc: dict[str, Any], symbol: str, side: int,
                   stop_p: float | None, take_p: float | None, price_p: float | None,
                   risk_frac: float | None) -> None:
        key, label = copy_key(acc), _label(acc)
        broker = str(acc.get("broker") or "").lower()
        login = _login_for(cfg, str(acc.get("login_id") or ""))
        if login is None:
            _event(self._uid, key, label, "open", symbol, False, "login is missing; add it again with /copy add")
            return
        try:
            from bot.instruments import route_symbol_for_broker
            sym_f, category = route_symbol_for_broker(symbol, broker)
        except Exception as exc:  # noqa: BLE001
            _event(self._uid, key, label, "open", symbol, False, f"symbol map failed: {exc}")
            return
        if not sym_f:
            _event(self._uid, key, label, "open", symbol, False, f"no equivalent of {symbol} on {broker}; skipped")
            return
        if broker == "vest" and category != "crypto":
            _event(self._uid, key, label, "open", symbol, False, "Vest supports crypto only; skipped")
            return
        try:
            client = self._client_for(cfg, acc, login)
            acct = self._account_args(acc)
            pos = _open_position(client, acct["account_id"], sym_f)
            if pos is not None and pos[0] == -side:
                # Opposite position on the follower: this order closes it instead of opening.
                self._close_on(client, acc, sym_f, label, symbol)
                _open_remove(self._uid, key, symbol)
                _unregister_monitor(self._uid, key, symbol)
                return
            price_f = _price(client, sym_f) or price_p
            if price_f is None or price_f <= 0:
                _event(self._uid, key, label, "open", symbol, False, "price not readable; skipped")
                return
            equity_f = _equity(client, acct["account_id"], acct["account_spec"])
            if not equity_f:
                if broker == "ninjatrader":
                    _event(self._uid, key, label, "open", symbol, False,
                           "NinjaTrader balance is not set; re-add the login with your balance: "
                           "/copy add ninjatrader <account> <incomingDir> <priceOverride|-> <balance>; skipped")
                else:
                    _event(self._uid, key, label, "open", symbol, False, "balance not readable; skipped")
                return
            daily_reason = _daily_loss_block(self._uid, cfg, key, float(equity_f))
            if daily_reason:
                _event(self._uid, key, label, "open", symbol, False, daily_reason)
                return
            if stop_p is None or risk_frac is None:
                why = "cannot size copy (no stop or primary risk unreadable); skipped"
                if stop_p is not None and self._broker == "ninjatrader":
                    why = ("cannot size copy: primary NinjaTrader balance is not set "
                           "(/setcreds ninjatrader <account> <incomingDir> <override|-> <balance>); skipped")
                _event(self._uid, key, label, "open", symbol, False, why)
                return
            ratio = price_f / price_p if price_p and price_p > 0 else 1.0
            if not math.isfinite(ratio) or not (0.5 <= ratio <= 2.0):
                ratio = 1.0
            dist_p = abs((price_p or price_f) - stop_p)
            if dist_p <= 0:
                _event(self._uid, key, label, "open", symbol, False, "stop equals price; skipped")
                return
            dist_f = dist_p * ratio
            stop_f = price_f - side * dist_f
            take_f = None
            if take_p is not None:
                take_dist = abs(take_p - (price_p or price_f))
                if take_dist > 0:
                    take_f = price_f + side * take_dist * ratio
            if not (math.isfinite(stop_f) and (side > 0 and stop_f < price_f or side < 0 and stop_f > price_f)):
                _event(self._uid, key, label, "open", symbol, False, "mapped stop price is invalid; skipped")
                return
            scale = _float(acc.get("scale")) or 1.0
            scale = min(max(scale, 0.05), 10.0)
            risk_f = risk_frac * equity_f * scale
            qty_f = self._size_follower(client, acct, broker, sym_f, price_f, stop_f, risk_f)
            if not qty_f or qty_f <= 0:
                _event(self._uid, key, label, "open", symbol, False,
                       "risk or free margin cannot cover the minimum size; skipped")
                return
            order_kwargs = dict(acct, symbol=sym_f, side="buy" if side > 0 else "sell",
                                quantity=float(qty_f), stop_loss_price=float(stop_f))
            if take_f is not None:
                order_kwargs["take_profit_price"] = float(take_f)
            broker_stop = broker != "vest" and callable(getattr(client, "modify_position_stop_loss", None))
            rec: dict[str, Any] = {
                "key": key, "login_id": str(acc.get("login_id") or ""), "broker": broker,
                "environment": str(acc.get("environment") or ""),
                "account_id": str(acc.get("account_id") or ""),
                "account_spec": str(acc.get("account_spec") or ""),
                "primary_symbol": symbol, "follower_symbol": sym_f, "side": int(side),
                "qty": float(qty_f), "stop": float(stop_f), "opened_at": time.time(),
                "pending": True, "broker_stop": False, "software": False,
            }
            # Saved BEFORE the order. If the call times out or the bot dies, the
            # open-copy check can still find and close a copy that did fill.
            _open_put(self._uid, rec)
            result = _bracket_call(client.place_market_order, order_kwargs)
            if broker == "vest" and isinstance(result, dict) and result.get("mode") != "live":
                _open_remove(self._uid, key, symbol)
                _event(self._uid, key, label, "open", symbol, False,
                       "Vest did not fire (dry run or account not funded); skipped")
                return
            final = dict(rec, pending=False, broker_stop=broker_stop, software=not broker_stop)
            _open_put(self._uid, final)
            if not broker_stop:
                _register_monitor(self._uid, final, client, acc)
            detail = f"fired {'buy' if side > 0 else 'sell'} {qty_f:g} {sym_f} @ ~{price_f:.6g} stop {stop_f:.6g}"
            if broker == "vest":
                detail += " (Vest has no broker-side stop; a software stop watches it while the bot runs)"
            _event(self._uid, key, label, "open", symbol, True, detail)
        except Exception as exc:  # noqa: BLE001
            _event(self._uid, key, label, "open", symbol, False, f"order failed: {exc}")

    def _size_follower(self, client: Any, acct: dict[str, Any], broker: str, symbol: str,
                       entry: float, stop: float, risk_money: float) -> float:
        sizer = getattr(client, "quantity_for_risk", None)
        if callable(sizer):
            try:
                params = inspect.signature(sizer).parameters
                extra = {k: acct[k] for k in ("account_id", "account_spec") if k in params}
            except (TypeError, ValueError):
                extra = {}
            try:
                qty = _float(sizer(symbol, float(entry), float(stop), float(risk_money), 0.0, **extra))
                if qty is not None:
                    return qty
            except Exception:  # noqa: BLE001 - fall through to the generic sizing
                pass
        spec_fn = getattr(client, "contract_spec", None)
        spec = None
        if callable(spec_fn):
            try:
                spec = spec_fn(symbol, float(entry))
            except Exception:  # noqa: BLE001
                spec = None
        if not isinstance(spec, dict):
            tick_size, tick_value = 0.0, 0.0
            try:
                from bot.engine import _symbol_meta
                tick_size, tick_value = _symbol_meta(symbol)
            except Exception:  # noqa: BLE001
                pass
            step = 1.0 if str(broker) in {"tradovate", "ninjatrader"} else 0.01
            spec = {
                "value_per_point": (tick_value / tick_size) if tick_size else 1.0,
                "step": step, "min": step, "max": 0.0,
            }
        per_unit = abs(float(entry) - float(stop)) * _float(spec.get("value_per_point")) if _float(spec.get("value_per_point")) else 0.0
        if not per_unit or per_unit <= 0:
            return 0.0
        from bot.sizing import size_for_risk
        return float(size_for_risk(float(risk_money), per_unit, 0.0, spec) or 0.0)

    def _close_on(self, client: Any, acc: dict[str, Any], sym_f: str, label: str, symbol: str) -> None:
        _close_position_on(self._uid, client, acc, sym_f, label, symbol)

    def _mirror_close(self, kwargs: dict[str, Any]) -> None:
        cfg = self._config()
        if cfg is None:
            return
        symbol = str(kwargs.get("symbol") or "").strip()
        if not symbol:
            return
        followers = self._followers(include_disabled=True)

        def close_one(acc: dict[str, Any]) -> None:
            key, label = copy_key(acc), _label(acc)
            broker = str(acc.get("broker") or "").lower()
            login = _login_for(cfg, str(acc.get("login_id") or ""))
            if login is None:
                _event(self._uid, key, label, "close", symbol, False,
                       "login is missing; add it again with /copy add")
                return
            from bot.instruments import route_symbol_for_broker
            sym_f, category = route_symbol_for_broker(symbol, broker)
            if not sym_f or (broker == "vest" and category != "crypto"):
                return      # nothing could have been opened there
            client = self._client_for(cfg, acc, login)
            if broker == "vest" and not getattr(client, "is_live", False):
                return
            self._close_on(client, acc, sym_f, label, symbol)
            _open_remove(self._uid, key, symbol)
            _unregister_monitor(self._uid, key, symbol)

        self._fanout(followers, close_one, "close", symbol)

    @staticmethod
    def _map_stop(price_p: float, price_f: float, stop_p: float, side: int) -> float | None:
        """Convert the primary stop price to the follower's price scale.

        The stop DISTANCE as a percent of price is kept the same, then placed
        from the follower's own current price. For example a 0.4% stop on
        US100 becomes a 0.4% stop on MNQ.
        """
        ratio = price_f / price_p if price_p > 0 else 0.0
        if not math.isfinite(ratio) or not (0.2 <= ratio <= 5.0):
            ratio = 1.0
        stop_f = price_f - side * abs(price_p - stop_p) * ratio
        if not math.isfinite(stop_f) or stop_f <= 0:
            return None
        if side > 0 and not (stop_f < price_f):
            return None
        if side < 0 and not (stop_f > price_f):
            return None
        return stop_f

    def _mirror_stop(self, kwargs: dict[str, Any]) -> None:
        cfg = self._config()
        if cfg is None:
            return
        symbol = str(kwargs.get("symbol") or "").strip()
        side = _side_int(kwargs.get("side"))
        new_stop = _float(kwargs.get("new_stop_price") if kwargs.get("new_stop_price") is not None
                          else kwargs.get("stop_loss_price"))
        if not symbol or side == 0 or new_stop is None:
            return
        followers = self._followers(include_disabled=True)
        price_p = _price(self._primary, symbol)

        def stop_one(acc: dict[str, Any]) -> None:
            key, label = copy_key(acc), _label(acc)
            broker = str(acc.get("broker") or "").lower()
            login = _login_for(cfg, str(acc.get("login_id") or ""))
            if login is None:
                return
            from bot.instruments import route_symbol_for_broker
            sym_f, category = route_symbol_for_broker(symbol, broker)
            if not sym_f or (broker == "vest" and category != "crypto"):
                return
            client = self._client_for(cfg, acc, login)
            price_f = _price(client, sym_f)
            if not price_p or price_p <= 0 or not price_f or price_f <= 0:
                _event(self._uid, key, label, "stop", symbol, False,
                       "price not readable; stop not moved on this copy")
                return
            stop_f = self._map_stop(float(price_p), float(price_f), float(new_stop), side)
            if stop_f is None:
                _event(self._uid, key, label, "stop", symbol, False,
                       "converted stop would be on the wrong side of price; stop not moved")
                return
            modifier = getattr(client, "modify_position_stop_loss", None)
            if broker == "vest" or not callable(modifier):
                self._software_stop_fallback(cfg, acc, client, key, label, symbol, sym_f, side, stop_f)
                if broker == "vest":
                    _event(self._uid, key, label, "stop", symbol, True,
                           f"software stop moved to {stop_f:.6g} on {sym_f} (Vest has no broker stop; bot must stay running)")
                else:
                    _event(self._uid, key, label, "stop", symbol, False,
                           f"{broker} has no stop order to move; software stop now tracks {stop_f:.6g} on {sym_f} while the bot runs")
                return
            acct = self._account_args(acc)
            try:
                result = _retry_safe(lambda: modifier(
                    account_id=acct["account_id"], symbol=sym_f, side=int(side),
                    new_stop_price=float(stop_f)))
            except Exception as exc:  # noqa: BLE001
                self._software_stop_fallback(cfg, acc, client, key, label, symbol, sym_f, side, stop_f)
                _event(self._uid, key, label, "stop", symbol, False,
                       f"stop move failed ({exc}); software stop now tracks {stop_f:.6g} while the bot runs")
                return
            if isinstance(result, dict) and result.get("modified") is False:
                reason = str(result.get("reason") or "rejected")
                if result.get("skipped_worse"):
                    _event(self._uid, key, label, "stop", symbol, True,
                           f"stop already at {stop_f:.6g} or tighter on {sym_f}")
                    return
                self._software_stop_fallback(cfg, acc, client, key, label, symbol, sym_f, side, stop_f)
                _event(self._uid, key, label, "stop", symbol, False,
                       f"stop not moved on {sym_f} ({reason}); software stop now tracks {stop_f:.6g} while the bot runs")
                return
            _open_update(self._uid, key, symbol, stop=float(stop_f), broker_stop=True, software=False)
            _unregister_monitor(self._uid, key, symbol)
            _event(self._uid, key, label, "stop", symbol, True,
                   f"stop moved to {stop_f:.6g} on {sym_f}")

        self._fanout(followers, stop_one, "stop", symbol)

    def _software_stop_fallback(self, cfg: Any, acc: dict[str, Any], client: Any, key: str,
                                label: str, symbol: str, sym_f: str, side: int, stop_f: float) -> None:
        """Arm (or move) the bot-side stop for a copy with no broker stop order."""
        rid = _rec_id(key, symbol)
        with _LOCK:
            exists = rid in (_MONITORS.get(self._uid) or {})
        if exists:
            _set_monitor_stop(self._uid, key, symbol, float(stop_f))
            _open_update(self._uid, key, symbol, stop=float(stop_f), software=True, broker_stop=False)
            return
        rec = _open_update(self._uid, key, symbol, stop=float(stop_f), software=True, broker_stop=False)
        if rec is None:
            broker = str(acc.get("broker") or "").lower()
            acct = self._account_args(acc)
            if broker != "vest" and _open_position(client, acct["account_id"], sym_f) is None:
                return      # no open copy on this account; nothing to watch
            rec = {"key": key, "follower_symbol": sym_f, "side": int(side), "stop": float(stop_f),
                   "primary_symbol": symbol}
        _register_monitor(self._uid, rec, client, acc)

    def _mirror_partial(self, kwargs: dict[str, Any], before_qty: float | None) -> None:
        cfg = self._config()
        if cfg is None:
            return
        symbol = str(kwargs.get("symbol") or "").strip()
        qty_closed = _float(kwargs.get("quantity")) or 0.0
        if not symbol or qty_closed <= 0:
            return
        followers = self._followers(include_disabled=True)
        if not before_qty or before_qty <= 0:
            for acc in followers:
                _event(self._uid, copy_key(acc), _label(acc), "partial", symbol, False,
                       "partial exit not copied (primary position size was unreadable); the full exit is copied")
            return
        fraction = qty_closed / float(before_qty)
        if fraction >= 0.999:
            self._mirror_close({"symbol": symbol})
            return
        if fraction <= 0:
            return

        def partial_one(acc: dict[str, Any]) -> None:
            key, label = copy_key(acc), _label(acc)
            broker = str(acc.get("broker") or "").lower()
            login = _login_for(cfg, str(acc.get("login_id") or ""))
            if login is None:
                return
            from bot.instruments import route_symbol_for_broker
            sym_f, category = route_symbol_for_broker(symbol, broker)
            if not sym_f or (broker == "vest" and category != "crypto"):
                return
            client = self._client_for(cfg, acc, login)
            acct = self._account_args(acc)
            pos = _open_position(client, acct["account_id"], sym_f)
            if pos is None:
                _event(self._uid, key, label, "partial", symbol, False,
                       f"no open copy on {sym_f}; nothing to reduce")
                return
            _side, pos_qty = pos
            price_f = _price(client, sym_f) or 0.0
            step = 0.0
            spec_fn = getattr(client, "contract_spec", None)
            if callable(spec_fn):
                try:
                    spec = spec_fn(sym_f, float(price_f))
                    if isinstance(spec, dict):
                        step = _float(spec.get("step")) or 0.0
                except Exception:  # noqa: BLE001
                    step = 0.0
            if step <= 0:
                step = 1.0 if broker in {"tradovate", "ninjatrader"} else 0.01
            qty_f = _round_down_qty(pos_qty * fraction, step)
            if qty_f <= 0:
                _event(self._uid, key, label, "partial", symbol, False,
                       f"partial size is below the {broker} minimum; copy keeps full size until full exit")
                return
            if qty_f >= pos_qty - step * 0.5:
                self._close_on(client, acc, sym_f, label, symbol)
                return
            closer = getattr(client, "close_symbol_position", None)
            partial_fn = getattr(client, "close_partial_position", None)
            if callable(closer) and _accepts_kwarg(closer, "quantity"):
                _retry_safe(lambda: closer(account_id=acct["account_id"], symbol=sym_f,
                                           quantity=float(qty_f)))
            elif callable(partial_fn):
                _retry_safe(lambda: partial_fn(account_id=acct["account_id"], symbol=sym_f,
                                               quantity=float(qty_f)))
            else:
                _event(self._uid, key, label, "partial", symbol, False,
                       f"{broker} cannot close part of a position; copy keeps full size until full exit")
                return
            remaining_f = float(pos_qty) - float(qty_f)
            if remaining_f > 0:
                _open_update(self._uid, key, symbol, qty=remaining_f)
            _event(self._uid, key, label, "partial", symbol, True,
                   f"closed {fraction * 100:.0f}% ({qty_f:g} {sym_f}) to match the main partial exit")

        self._fanout(followers, partial_one, "partial", symbol)


def wrap_client(primary: Any, *, user_id: int, config_getter: Callable[[], Any] | None,
                primary_broker: str) -> Any:
    """Return a CopyBrokerClient around ``primary`` (never double-wraps)."""
    if primary is None or isinstance(primary, CopyBrokerClient):
        return primary
    client = CopyBrokerClient(primary, user_id=user_id, config_getter=config_getter,
                              primary_broker=primary_broker)
    try:
        client.start_reconcile()     # repair saved copies from a restart / failed order
    except Exception:  # noqa: BLE001
        pass
    return client

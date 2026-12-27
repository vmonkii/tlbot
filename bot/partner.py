"""What a real partner would know before opening his mouth: the engine, the account, every setting,
today's trades, what's working, what the brain decided lately. Read-only, never raises.

(The old code called manager.get_status_summary(), which doesn't exist, so the advisor was blind.)
"""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger(__name__)


def _g(obj: Any, name: str, default: Any = None) -> Any:
    try:
        v = getattr(obj, name, default)
        return default if v is None else v
    except Exception:  # noqa: BLE001
        return default


def _safe(fn, default: str = "") -> str:
    try:
        return fn() or default
    except Exception:  # noqa: BLE001
        log.debug("partner section failed", exc_info=True)
        return default


def _money(v: Any) -> str:
    try:
        return f"${float(v):,.2f}"
    except Exception:  # noqa: BLE001
        return "n/a"


def _engine(manager: Any, uid: int, snap: dict[str, Any] | None = None) -> str:
    s = manager.status(uid)
    snap = snap or {}

    def val(name: str, default: Any = None) -> Any:
        if name == 'account_balance' and snap.get('balance') is not None:
            return snap['balance']
        if name == 'equity' and snap.get('equity') is not None:
            return snap['equity']
        if name == 'unrealized_pnl' and snap.get('open_net_pnl') is not None:
            return snap['open_net_pnl']
        if name == 'daily_realized_pnl' and snap.get('today_net') is not None:
            return snap['today_net']
        if name == 'daily_fees' and snap.get('today_fees') is not None:
            return snap['today_fees']
        if name == 'trade_count' and snap.get('today_count') is not None:
            return snap['today_count']
        return _g(s, name, default)

    lines = [f"Engine: {'RUNNING' if _g(s, 'running', False) else 'stopped'}"
             + (f" · mode {s.active_mode} {s.active_tf}s" if _g(s, "active_mode", "") else "")]
    sym = _g(s, "symbol", "")
    if sym:
        lines.append(f"Symbol {sym}, last {_g(s, 'last_price', 'n/a')}, position {_g(s, 'position', 'flat')}"
                     + (f" @ {s.entry_price}" if _g(s, "entry_price") else ""))
    if _g(s, "stop_loss_price") or _g(s, "take_profit_price") or _g(s, "trailing_sl_price"):
        lines.append(f"SL {_g(s, 'stop_loss_price', '-')} · TP {_g(s, 'take_profit_price', '-')} · "
                     f"trail {_g(s, 'trailing_sl_price', '-')} · broker stop {_g(s, 'broker_stop_price', '-')}")
    lines.append(f"Balance {_money(val('account_balance'))} · equity {_money(val('equity'))} · "
                 f"unrealized {_money(val('unrealized_pnl', 0))} · today realized {_money(val('daily_realized_pnl', 0))} · "
                 f"fees today {_money(val('daily_fees', 0))} · trades {val('trade_count', 0)}")
    if _g(s, "last_exit_reason", ""):
        lines.append(f"Last exit: {s.last_exit_reason}")
    if _g(s, "skip_reason", ""):
        lines.append(f"Last skip reason: {s.skip_reason}")
    if _g(s, "fee_blocked", 0):
        lines.append(f"Entries blocked by fees: {s.fee_blocked}")
    if _g(s, "last_error", ""):
        lines.append(f"LAST ERROR: {str(s.last_error)[:300]}")
    return "\n".join(lines)


def _settings(store: Any, brain: Any, uid: int) -> str:
    cfg = store.get_user_config(uid)
    st = brain.settings(uid)
    out = []
    if cfg:
        s = cfg.strategy
        daily = (f"{s.daily_loss_mode} {s.daily_loss_value}" if _g(s, "daily_loss_mode", "legacy") != "legacy"
                 else f"${_g(s, 'max_daily_loss', 0)}")
        out.append(f"Broker {_g(cfg, 'broker', '?')} · account {_g(cfg, 'account_id', 'not selected')} · "
                   f"mode {_g(s, 'strategy_mode', '?')}")
        out.append(f"Risk/trade {_g(s, 'risk_mode', '?')} {_g(s, 'risk_value', '')} · daily loss limit {daily} · "
                   f"max trades {_g(s, 'max_trades_per_session', 0) or 'no limit'} · cooldown {_g(s, 'cooldown_seconds', 0)}s")
        out.append(f"Trailing {_g(s, 'trailing_stop_points', 0)}pts, activation {_g(s, 'trailing_activation_points', 0)}, "
                   f"lock-in {_g(s, 'trailing_lock_in_points', 0)} · SL/TP pts {_g(s, 'stop_loss_points', '?')}/{_g(s, 'take_profit_points', '?')}")
    a = st.get("allout", {})
    broker = str(_g(cfg, "broker", "") or "") if cfg else ""
    try:
        from bot.instruments import route_symbol_for_broker
        picked = list(a.get("symbols") or [])
        src = picked or list(st.get("allout", {}).get("symbols") or [])
        routed = []
        for sym in src:
            mapped, _cat = route_symbol_for_broker(sym, broker)
            if mapped and mapped not in routed:
                routed.append(mapped)
        symbols_txt = ", ".join(routed) or "broker catalog"
    except Exception:  # noqa: BLE001
        symbols_txt = ", ".join(a.get("symbols") or []) or "broker catalog"
    out.append(f"AllOut {'ARMED' if a.get('on') else 'off'} · exec {a.get('exec')} · style {a.get('style')} · min R:R {a.get('min_rr')} · "
               f"trail {a.get('trail')} · slots {a.get('slots')} · tf(s) {a.get('timeframes')} · "
               f"symbols {symbols_txt} · "
               f"setups {', '.join(a.get('setups') or []) or 'every setup'}")
    out.append(f"Free options feed {'on' if st.get('auto_levels') else 'off'} · timezone {st.get('timezone') or 'auto (machine)'} · "
               f"brain adapt {'on' if st.get('adapt', True) else 'off'}")
    return "\n".join(out)


def _brain(brain: Any, uid: int, snap: dict[str, Any] | None = None) -> str:
    out = [] if snap else [brain.today_summary(uid)]
    lb = brain.leaderboard(uid, limit=12)
    if lb:
        top = [f"{r['symbol']} {r['mode']} {r['tf']}s {r['exp_r']:+.2f}R n={r['n']}" for r in lb[:4]]
        bad = [f"{r['symbol']} {r['mode']} {r['tf']}s {r['exp_r']:+.2f}R n={r['n']}" for r in lb[-3:] if r["exp_r"] < 0]
        out.append("Best arms: " + "; ".join(top))
        if bad:
            out.append("Worst arms: " + "; ".join(bad))
    sess = brain.session_report(uid)
    flagged = [f"{r['label']} {r['verdict']} ({r['exp_r']:+.2f}R n={r['n']})" for r in sess if r["verdict"] != "neutral"]
    if flagged:
        out.append("Sessions: " + "; ".join(flagged))
    dec = brain.decisions(uid, limit=6)
    if dec:
        ago = lambda t: f"{int((time.time() - t) / 60)}m ago"  # noqa: E731
        out.append("Recent brain decisions: " + " | ".join(f"{d['kind']}: {str(d['detail'])[:90]} ({ago(d['ts'])})" for d in dec))
    try:
        ns = brain.neural_state(uid)
        if ns.get("samples"):
            out.append(f"Neural net: {ns['samples']} trades learned, hit-rate {ns.get('accuracy', 0) * 100:.0f}%, "
                       f"loss {ns.get('loss', 0):.3f}")
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(out)


def _desk() -> str:
    """Quant Desk board summary for the advisor. Never raises."""
    try:
        from bot import desk
        return desk.brief() or ""
    except Exception:  # noqa: BLE001
        log.debug("desk brief failed", exc_info=True)
        return ""


def _broker_facts(snap: dict[str, Any]) -> str:
    if not snap:
        return ""
    acct = snap.get('account') or '?'
    mode = str(snap.get('account_mode') or '').strip().lower()
    suffix = f" ({mode})" if mode and mode not in str(acct).lower() else ""
    count = snap.get('today_count')
    wins = snap.get('today_wins')
    losses = snap.get('today_losses')
    lines = [
        "BROKER ACCOUNT — TradeLocker app view (authoritative; trust these over the bot's paper ledger):",
        f"Account {acct}{suffix}",
        f"Balance {_money(snap.get('balance'))} · equity {_money(snap.get('equity'))} · open net P&L {_money(snap.get('open_net_pnl'))}",
        f"Today (app day: resets 5:00 PM New York): net {_money(snap.get('today_net'))} · gross {_money(snap.get('today_gross'))} · "
        f"fees {_money(snap.get('today_fees'))} · closed positions {count if count is not None else 'n/a'} · "
        f"wins/losses {wins if wins is not None else 'n/a'}/{losses if losses is not None else 'n/a'}",
    ]
    if snap.get('all_time_gross') is not None:
        lines.append(f"All time broker closed P&L: {_money(snap.get('all_time_gross'))} before fees over {snap.get('all_time_count')} positions")
    if snap.get('week_gross') is not None:
        lines.append(f"Last 7 broker days: {_money(snap.get('week_gross'))} before fees over {snap.get('week_count')} positions")
    if snap.get('month_gross') is not None:
        lines.append(f"Last 30 broker days: {_money(snap.get('month_gross'))} before fees over {snap.get('month_count')} positions")
    lines.append("Broker history P&L is before fees; today's fees and net come from the broker state or broker order commissions. "
                 "Use these broker numbers, not the bot paper ledger, for any P&L, trade-count or fee answer.")
    return "\n".join(lines)


def live_state(store: Any, manager: Any, uid: int) -> str:
    """Compact, factual snapshot injected into every advisor call."""
    from bot.brain import Brain
    brain = Brain.for_store(store)
    snap: dict[str, Any] = {}
    try:
        cfg = store.get_user_config(int(uid)) if hasattr(store, "get_user_config") else None
        if (cfg is not None and str(getattr(cfg, "broker", "") or "").lower() == "tradelocker"
                and getattr(cfg, "credentials", None) and getattr(cfg, "account_id", None)):
            from bot import account_report
            snap = account_report.account_snapshot(cfg, ttl=30, wait=False)
    except Exception:  # noqa: BLE001
        log.debug("partner broker snapshot failed", exc_info=True)
        snap = {}
    parts = [
        ("BROKER ACCOUNT (broker app view)", _safe(lambda: _broker_facts(snap))),
        ("ENGINE & ACCOUNT", _safe(lambda: _engine(manager, uid, snap))),
        ("CURRENT SETTINGS", _safe(lambda: _settings(store, brain, uid))),
        ("BRAIN / PERFORMANCE" if not snap else "BOT LEARNING (not broker P&L)", _safe(lambda: _brain(brain, uid, snap))),
        ("QUANT DESK", _safe(_desk)),
    ]
    body = "\n\n".join(f"[{t}]\n{b}" for t, b in parts if b)
    if not body:
        return ""
    return ("LIVE BOT STATE (facts read just now; trust these over guesses; never invent numbers that are not here):\n" + body)

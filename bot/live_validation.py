"""Background live validation: replay real setups on current market bars.

Every cycle picks one market/timeframe for a user, downloads recent completed
OHLC bars from the existing market-data layer, runs the real ScalpStrategy
signals, and simulates entries/exits conservatively:

  * entry at the next bar's open after a setup signal
  * real 1-minute bars give the order of events inside each candle when the
    feed has them; without them, stop is checked before target (conservative)
  * trailing stop only ratchets after a closed bar or minute (no look-ahead)
  * round-trip costs from bot.costs are always subtracted
  * max hold bars and partial-profit rules mirror the live scanner

Results are stored per (symbol, mode, timeframe) in live_backtest.json and
read by Brain.paper_rank / Brain.risk_multiplier, so an edge that stops
working on current prices loses size or gets skipped. Cells with too few
trades are marked thin/watch and never block anything.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger("live_validation")

SCHEMA = 1
MIN_CELL_TRADES = 12       # below this: thin
JUDGE_TRADES = 20          # fail/weak/strong only at/above this
BARS_LIMIT = 900
SPREAD_STOP_FACTOR = 2.5   # same stop-too-tight guard as live AllOut entries
DEFAULT_INITIAL_DELAY = 25.0
DEFAULT_INTERVAL = 1200.0  # 20 minutes

_lock = threading.RLock()
_started = False
_last_cycle: dict[str, Any] = {"ts": 0.0, "ran": []}

# Canonical live priority setups (tested basket styles). The user's active
# strategy and most-traded arms are added on top of this list at runtime.
_CORE_MODES: tuple[str, ...] = (
    "orb_retest_5m", "orb_retest_momentum_5m", "expansion_thrust_15m",
    "false_sweep_reversal", "ifvg_inversion", "iob_inversion",
    "ny_orb_1m_trail", "rapid_trend_flip", "rapid_fire_sar",
    "rapid_fire_pullback", "rapid_rsi2_scalp", "rapid_zscore_scalp",
    "rapid_orb_ny", "rapid_vwap_reversion", "rapid_fx_vwap_fade",
    "supertrend_flip_sma_filter", "ema_retest_continuation",
    "breakout_sma_momentum", "orb_ma_trend", "hvn_absorption",
)

INTERVAL_FOR_TF = {60: "1", 300: "5", 900: "15", 1800: "30", 3600: "60",
                   14400: "240", 86400: "D"}


# --------------------------------------------------------------------- storage
def _path() -> Path:
    base = Path(os.getenv("STORAGE_PATH", "./data/bot.db")).parent
    base.mkdir(parents=True, exist_ok=True)
    return base / "live_backtest.json"


def _cloud_touch() -> None:
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001
        pass


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("users"), dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"schema": SCHEMA, "users": {}}


def _save(data: dict[str, Any]) -> None:
    p = _path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, p)
    _cloud_touch()


def cell_key(symbol: str, mode: str, tf: int) -> str:
    return f"{str(symbol).upper()}|{mode}|{int(tf or 0)}"


def _canonical_match(a: str, b: str) -> bool:
    """True when two broker spellings point at the same real market."""
    if str(a).upper() == str(b).upper():
        return True
    try:
        from bot import tradingview
        ta, tb = tradingview.tv_symbol(a), tradingview.tv_symbol(b)
        return bool(ta and tb and ta == tb)
    except Exception:  # noqa: BLE001
        return False


def lookup(user_id: Any, symbol: str, mode: str, tf: int) -> dict[str, Any] | None:
    """Latest stored validation cell for a setup+market (alias tolerant)."""
    try:
        if user_id is None:
            return None
        data = _load()
        cells = ((data.get("users") or {}).get(str(int(user_id))) or {}).get("cells") or {}
        exact = cells.get(cell_key(symbol, mode, tf))
        if exact:
            return exact
        for c in cells.values():
            if c.get("mode") == mode and int(c.get("tf") or 0) == int(tf or 0) and _canonical_match(c.get("symbol", ""), symbol):
                return c
    except Exception:  # noqa: BLE001
        return None
    return None


def fresh_check(user_id: Any, symbol: str, mode: str, tf: int, *,
                base_settings: Any, cost_overrides: dict[str, Any] | None = None,
                min_rr: float = 1.5, fee_gate_x: float = 1.5, trail_enabled: bool = True,
                max_age: float = 6 * 3600.0,
                fetch_fn: Callable[..., Any] | None = None) -> dict[str, Any] | None:
    """Verdict for one setup from the latest real bars, without writing state.

    Returns the stored replay cell when it is recent and valid. Otherwise it
    replays the last BARS_LIMIT real bars for this setup now. Returns None when
    no replay can be made, so learning errors can never block an entry.
    """
    now_ts = time.time()
    cur = lookup(user_id, symbol, mode, tf)
    if (isinstance(cur, dict) and not cur.get("error")
            and now_ts - float(cur.get("checked_at") or 0.0) <= max_age):
        return cur
    try:
        bars = _norm_bars((fetch_fn or fetch_bars)(symbol, int(tf), BARS_LIMIT))
    except Exception:  # noqa: BLE001
        return None
    if len(bars) < 120:
        return None
    fine = fetch_fine_bars(symbol, int(tf), bars, budget_s=2.0)
    try:
        rep = replay_cell(symbol, int(tf), [mode], bars, base_settings=base_settings,
                          cost_overrides=cost_overrides, min_rr=min_rr,
                          fee_gate_x=fee_gate_x, trail_enabled=trail_enabled, fine_bars=fine)
    except Exception:  # noqa: BLE001
        return None
    met = (rep.get("results") or {}).get(mode) or {}
    if not met:
        return None
    return {"symbol": symbol, "mode": mode, "tf": int(tf), "checked_at": now_ts,
            "bars": len(bars), "n": int(met.get("n") or 0),
            "exp_r": float(met.get("exp_r") or 0.0),
            "recent_exp_r": float(met.get("recent_exp_r") or 0.0),
            "recent_n": int(met.get("recent_n") or 0),
            "fine_n": int(met.get("fine_n") or 0),
            "path": "1m" if int(met.get("fine_n") or 0) > 0 else "bar",
            "status": met.get("status") or "thin", "error": "", "source": "fresh replay"}


def cells_for_user(user_id: Any) -> list[dict[str, Any]]:
    """All stored background replay cells for one user (safe, never raises)."""
    try:
        if user_id is None:
            return []
        data = _load()
        cells = ((data.get("users") or {}).get(str(int(user_id))) or {}).get("cells") or {}
        return [dict(c) for c in cells.values() if isinstance(c, dict)]
    except Exception:  # noqa: BLE001
        return []


def summary(user_id: Any) -> dict[str, Any]:
    """Compact counts for the Mainframe brain/refinement panel."""
    out: dict[str, Any] = {"available": False, "cells": 0, "failed": [], "weak": [],
                           "strong": [], "thin": [], "watching": [], "updated": 0.0,
                           "trades": 0, "checked_today": 0, "best": []}
    try:
        if user_id is None:
            return out
        data = _load()
        u = (data.get("users") or {}).get(str(int(user_id))) or {}
        cells = list((u.get("cells") or {}).values())
        if not cells:
            return out
        out["available"] = True
        out["cells"] = len(cells)
        out["updated"] = float(u.get("updated") or 0.0)
        day0 = time.time() - 86400
        out["checked_today"] = sum(1 for c in cells if float(c.get("checked_at") or 0.0) >= day0)
        for c in cells:
            row = {"symbol": c.get("symbol"), "mode": c.get("mode"), "tf": int(c.get("tf") or 0),
                   "n": int(c.get("n") or 0), "exp_r": round(float(c.get("exp_r") or 0.0), 3),
                   "recent_exp_r": round(float(c.get("recent_exp_r") or 0.0), 3),
                   "status": c.get("status", "thin"), "error": c.get("error", "")}
            out["trades"] += row["n"]
            st = row["status"]
            if st == "fail" and row["n"] >= JUDGE_TRADES:
                out["failed"].append(row)
            elif st == "weak":
                out["weak"].append(row)
            elif st == "strong":
                out["strong"].append(row)
            elif st in ("thin", "watch"):
                (out["thin"] if st == "thin" else out["watching"]).append(row)
        out["best"] = sorted(out["strong"], key=lambda x: -x["exp_r"])[:6]
        return out
    except Exception:  # noqa: BLE001
        return out


# ------------------------------------------------------------------- bars / data
def _norm_bars(rows: Any) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for row in rows or []:
        try:
            if isinstance(row, dict):
                raw_t = row.get("t", row.get("time", row.get("timestamp", row.get("ts"))))
                t = float(raw_t)
                o, h, l, c = float(row.get("o", row.get("open"))), float(row.get("h", row.get("high"))), \
                    float(row.get("l", row.get("low"))), float(row.get("c", row.get("close")))
            else:
                if len(row) >= 6:
                    t, o, h, l, c = (float(x) for x in row[:5])
                elif len(row) >= 5:
                    t, o, h, l, c = (float(x) for x in row[:5])
                else:
                    continue
            if t > 1e11:
                t /= 1000.0
            if not all(math.isfinite(x) and x > 0 for x in (t, o, h, l, c)):
                continue
            if h < max(o, c) - 1e-9 or l > min(o, c) + 1e-9 or h < l:
                continue
            out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda b: b["t"])
    dedup: list[dict[str, float]] = []
    for b in out:
        if dedup and abs(dedup[-1]["t"] - b["t"]) < 1e-6:
            dedup[-1] = b
        else:
            dedup.append(b)
    return dedup


def fetch_bars(symbol: str, tf: int, limit: int = BARS_LIMIT, *,
               prefer_broker: bool = False) -> list[dict[str, float]]:
    interval = INTERVAL_FOR_TF.get(int(tf or 0))
    if not interval:
        return []
    try:
        from bot import tradingview
        if prefer_broker:
            rows = tradingview.history_ohlc(symbol, interval, limit=int(limit), prefer_broker=True)
        else:
            rows = tradingview.history_ohlc(symbol, interval, limit=int(limit))
        return _norm_bars(rows)[-int(limit):]
    except Exception as exc:  # noqa: BLE001
        log.info("live validation fetch failed %s %s: %s", symbol, tf, type(exc).__name__)
        return []


def _broker_candles(client: Any, symbol: str, tf: int, limit: int) -> list[dict[str, float]]:
    """Completed candles from the broker chart feed used by live orders."""
    interval = INTERVAL_FOR_TF.get(int(tf or 0))
    getter = getattr(client, "get_candles", None)
    if not interval or not callable(getter):
        return []
    try:
        rows = getter(symbol, interval, int(limit))
    except Exception as exc:  # noqa: BLE001 - caller falls back to public bars
        log.info("broker candles failed %s %s: %s", symbol, tf, type(exc).__name__)
        return []
    return _norm_bars(rows)[-int(limit):]


def _broker_fine_bars(client: Any, symbol: str, tf: int,
                      bars: list[dict[str, float]]) -> list[dict[str, float]]:
    """Broker 1-minute candles inside the replay window, when available."""
    getter = getattr(client, "get_candles", None)
    if not callable(getter) or int(tf or 0) < 300 or not bars:
        return []
    try:
        rows = _norm_bars(getter(symbol, "1", 1000))
    except Exception:  # noqa: BLE001 - keep the coarse broker bars
        return []
    start = float(bars[0]["t"])
    end = float(bars[-1]["t"]) + float(tf)
    return [b for b in rows if start <= float(b["t"]) < end]


def _broker_spread(client: Any, symbol: str) -> float:
    """Live broker ask minus bid in price units; 0 when it cannot be read."""
    ask_fn = getattr(client, "get_last_price", None)
    bid_fn = getattr(client, "get_bid_price", None)
    if not callable(ask_fn) or not callable(bid_fn):
        return 0.0
    try:
        ask = float(ask_fn(symbol))
        bid = float(bid_fn(symbol))
    except Exception:  # noqa: BLE001 - replay still runs on broker bars without spread
        return 0.0
    if not all(math.isfinite(x) and x > 0 for x in (ask, bid)):
        return 0.0
    spread = ask - bid
    if spread < 0 or spread > ask * 0.01:
        return 0.0      # crossed, stale or absurd quote: no spread gate
    return float(spread)


def fetch_fine_bars(symbol: str, tf: int, bars: list[dict[str, float]], *,
                    budget_s: float = 25.0) -> list[dict[str, float]]:
    """Real 1-minute bars for the replay window; [] when the feed has none.

    These are the inner path of each coarse candle. Finer data can only make
    the replay more exact, so any failure returns [] and the coarse bars are
    used as before. budget_s caps the download time (the entry gate uses a
    short budget so a decision is never held up by history paging).
    """
    try:
        tf = int(tf or 0)
        if tf < 300 or tf > 14400 or not bars or len(bars) < 2:
            return []
        end_ms = (float(bars[-1]["t"]) + tf) * 1000.0
        if end_ms < time.time() * 1000.0 - 7 * 86400 * 1000.0:
            return []                       # only recent windows have 1m data
        start_ms = float(bars[0]["t"]) * 1000.0
        from bot import tradingview
        rows = tradingview.fine_history(symbol, int(start_ms), int(end_ms), budget_s=budget_s)
        return _norm_bars(rows)[-20000:]
    except Exception as exc:  # noqa: BLE001 - keep the coarse replay working
        log.info("fine bars fetch failed %s %s: %s", symbol, tf, type(exc).__name__)
        return []


def _fine_map(bars: list[dict[str, float]], tf: int,
              fine_bars: list[dict[str, float]] | None) -> dict[int, list[dict[str, float]]]:
    """Coarse bar index -> its 1-minute sub-bars, only when the cover is full."""
    out: dict[int, list[dict[str, float]]] = {}
    if not fine_bars or not bars:
        return out
    tf_f = float(int(tf or 0))
    if tf_f < 120:
        return out
    expected = int(round(tf_f / 60.0))
    fine = sorted(fine_bars, key=lambda b: float(b["t"]))
    k, nf = 0, len(fine)
    for i, bar in enumerate(bars):
        t0 = float(bar["t"])
        t1 = t0 + tf_f
        while k < nf and float(fine[k]["t"]) < t0 - 1e-6:
            k += 1
        j = k
        while j < nf and float(fine[j]["t"]) < t1 - 1e-6:
            j += 1
        if j > k:
            subs = fine[k:j]
            if (len(subs) == expected and abs(float(subs[0]["t"]) - t0) < 1e-6
                    and abs(float(subs[-1]["t"]) - (t1 - 60.0)) < 1e-6):
                out[i] = subs
            k = j
    return out


def _cost_price(symbol: str, price: float, overrides: dict[str, Any] | None = None) -> float:
    try:
        from bot.costs import round_trip_cost_price
        return max(0.0, float(round_trip_cost_price(symbol, price, overrides)))
    except Exception:  # noqa: BLE001
        return 0.0


# --------------------------------------------------------------------- signals
def _maybe_take_partial(pos: dict[str, Any], hi: float, lo: float) -> None:
    """Book the partial-profit slice when a bar or minute reaches its level."""
    pa = float(pos.get("partial_at_r") or 0.0)
    if pa <= 0 or pos["partial_done"] or pos["partial_fraction"] <= 0:
        return
    level = pos["entry"] + pos["side"] * pa * pos["risk"]
    touched = (hi >= level) if pos["side"] > 0 else (lo <= level)
    if touched:
        frac = pos["partial_fraction"]
        pos["partial_r"] += frac * (pa - pos["cost"] / pos["risk"])
        pos["qty_left"] -= frac
        pos["partial_done"] = True


def _ratchet_trail(pos: dict[str, Any], hi: float, lo: float) -> None:
    """Move the trailing stop after a closed bar or minute (closed info only)."""
    if pos["trail"] <= 0:
        return
    if pos["side"] > 0:
        pos["best"] = max(pos["best"], hi)
        if pos["activate"] <= 0 or pos["best"] >= pos["entry"] + pos["activate"]:
            cand = pos["best"] - pos["trail"]
            if cand > pos["stop"]:
                pos["stop"] = cand
    else:
        pos["best"] = min(pos["best"], lo)
        if pos["activate"] <= 0 or pos["best"] <= pos["entry"] - pos["activate"]:
            cand = pos["best"] + pos["trail"]
            if cand < pos["stop"]:
                pos["stop"] = cand


def _simulate_mode(bars: list[dict[str, float]], signals: list[dict[str, Any]], mode: str,
                   symbol: str, *, cost_overrides: dict[str, Any] | None = None,
                   min_rr: float = 1.5, fee_gate_x: float = 1.5,
                   trail_enabled: bool = True, always_in: bool = False,
                   fine_by_bar: dict[int, list[dict[str, float]]] | None = None,
                   spread: float = 0.0) -> list[dict[str, Any]]:
    """Conservative trade simulation for one mode's real signals."""
    if not signals or len(bars) < 2:
        return []
    by_bar: dict[int, dict[str, Any]] = {}
    for s in signals:
        by_bar.setdefault(int(s["i"]), s)
    default_hold = {
        "false_sweep_reversal": 36, "ifvg_inversion": 48, "iob_inversion": 48,
        "ny_orb_1m_trail": 120, "hvn_absorption": 48, "expansion_thrust_15m": 16,
        "orb_retest_5m": 96, "orb_retest_momentum_5m": 96,
    }.get(mode, 0 if always_in else 120)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    n = len(bars)

    def close_pos(exit_price: float, j: int, reason: str) -> None:
        nonlocal pos
        if pos is None:
            return
        side, risk = pos["side"], pos["risk"]
        cost = pos["cost"]
        gross_r = side * (exit_price - pos["entry"]) / risk
        net_full = gross_r - cost / risk
        partial_r = pos.get("partial_r", 0.0)
        qty_left = pos.get("qty_left", 1.0)
        net_r = partial_r + qty_left * net_full
        trades.append({
            "side": side, "entry_i": pos["entry_i"], "exit_i": j,
            "entry": pos["entry"], "exit": exit_price, "risk": risk,
            "gross_r": gross_r, "net_r": net_r, "reason": reason, "mode": mode,
            "bars": j - pos["entry_i"], "entry_t": bars[pos["entry_i"]]["t"], "exit_t": bars[j]["t"],
            "fine": bool(pos.get("fine")),
        })
        pos = None

    for i in range(n):
        bar = bars[i]
        # 1) open a pending signal at this bar's open
        if pending is not None and pos is None:
            sig = pending
            pending = None
            side = int(sig["side"])
            entry = float(bar["o"])
            atr = float(sig.get("atr") or 0.0)
            if not (math.isfinite(atr) and atr > 0):
                atr = max(entry * 0.002, 1e-9)
            # structural stop from the setup, else ATR fallback
            stop_c = sig.get("stop")
            stop = None
            if stop_c is not None and math.isfinite(float(stop_c)):
                cand = float(stop_c)
                if side * (entry - cand) > 0:
                    stop = cand
            if stop is None:
                stop = entry - side * 1.25 * atr
            risk = abs(entry - stop)
            if not (math.isfinite(risk) and risk > 0 and risk < entry * 0.25):
                pass
            else:
                cost = _cost_price(symbol, entry, cost_overrides)
                if spread > cost:
                    cost = float(spread)      # broker spread is a real cost floor
                min_reward = min_rr * (risk + cost) + cost
                gate_reward = fee_gate_x * cost if fee_gate_x > 0 else 0.0
                target = None
                usable = bool(always_in)
                if not always_in:
                    tgt_c = sig.get("target")
                    has_setup_target = (tgt_c is not None and math.isfinite(float(tgt_c))
                                        and side * (float(tgt_c) - entry) > 0)
                    if has_setup_target:
                        # The setup's own structural target, whatever its R:R. It
                        # must clear the fee gate and at least pay the cost.
                        target = float(tgt_c)
                        reward = side * (target - entry)
                        usable = reward + 1e-12 >= gate_reward and reward + 1e-12 > cost
                    elif sig.get("trail_only"):
                        target = None              # runner: trailing stop manages the exit
                        # Same fee check the live bracket applies to its fallback.
                        usable = max(2.0 * risk, min_reward) + 1e-12 >= gate_reward
                    else:
                        # No setup target: synthetic target sized from min_rr.
                        target = entry + side * max(2.0 * risk, min_reward)
                        usable = side * (target - entry) + 1e-12 >= gate_reward
                if spread > 0 and abs(entry - stop) < spread * SPREAD_STOP_FACTOR:
                    usable = False      # same live spread guard: stop too tight
                if usable:
                    trail = 0.0
                    act = 0.0
                    if trail_enabled:
                        if always_in:
                            trail, act = 0.8 * risk, 1.0 * risk
                        elif sig.get("trail_distance") and float(sig.get("trail_distance")) > 0:
                            trail = float(sig["trail_distance"])
                            act = max(0.0, float(sig.get("trail_activation") or 0.0))
                        else:
                            # live default: 0.8R behind price after +1R
                            trail, act = 0.8 * risk, 1.0 * risk
                    pos = {
                        "side": side, "entry": entry, "stop": stop, "target": target,
                        "risk": risk, "atr": atr, "cost": cost, "entry_i": i, "best": entry,
                        "trail": trail, "activate": act,
                        "partial_at_r": float(sig.get("partial_at_r") or 0.0),
                        "partial_fraction": max(0.0, min(0.95, float(sig.get("partial_fraction") or 0.0))),
                        "partial_done": False, "partial_r": 0.0, "qty_left": 1.0,
                        "max_hold": int(sig.get("max_hold") or default_hold),
                        "fine": False,
                    }
        # 2) manage the open position on this bar (stop first = conservative)
        if pos is not None:
            side = pos["side"]
            subs = fine_by_bar.get(i) if fine_by_bar else None
            if subs:
                # Real 1-minute path inside this candle: stop, partial, target
                # and the trailing ratchet happen in true time order. Gaps fill
                # at the minute open; stop stays first when one minute hits both.
                pos["fine"] = True
                for fb in subs:
                    fh, fl, fo = float(fb["h"]), float(fb["l"]), float(fb["o"])
                    hit_stop = (fl <= pos["stop"]) if side > 0 else (fh >= pos["stop"])
                    if hit_stop:
                        fill = pos["stop"]
                        if side > 0 and fo < fill:
                            fill = fo
                        elif side < 0 and fo > fill:
                            fill = fo
                        close_pos(fill, i, "stop")
                        break
                    if i > pos["entry_i"]:
                        _maybe_take_partial(pos, fh, fl)
                    hit_tgt = pos["target"] is not None and (
                        (fh >= pos["target"]) if side > 0 else (fl <= pos["target"]))
                    if hit_tgt:
                        close_pos(pos["target"], i, "target")
                        break
                    _ratchet_trail(pos, fh, fl)   # trail moves only after the minute closes
                if pos is not None:
                    if pos.get("max_hold") and i - pos["entry_i"] >= int(pos["max_hold"]):
                        close_pos(bar["c"], i, "time")
                    elif mode in ("orb_retest_5m", "orb_retest_momentum_5m"):
                        et = datetime.fromtimestamp(float(bar["t"]), ZoneInfo("America/New_York"))
                        if et.weekday() >= 5 or (et.hour * 60 + et.minute) >= 960:
                            close_pos(bar["c"], i, "eod_flat")
            else:
                # No 1m path for this candle: coarse bar, stop before target.
                hit_stop = (bar["l"] <= pos["stop"]) if side > 0 else (bar["h"] >= pos["stop"])
                if hit_stop:
                    fill = pos["stop"]
                    if side > 0 and bar["o"] < fill:
                        fill = bar["o"]
                    elif side < 0 and bar["o"] > fill:
                        fill = bar["o"]
                    close_pos(fill, i, "stop")
                else:
                    hit_tgt = pos["target"] is not None and (
                        (bar["h"] >= pos["target"]) if side > 0 else (bar["l"] <= pos["target"]))
                    # partial profit before full target (after stop check)
                    if i > pos["entry_i"]:
                        _maybe_take_partial(pos, bar["h"], bar["l"])
                    if hit_tgt:
                        close_pos(pos["target"], i, "target")
                    elif pos.get("max_hold") and i - pos["entry_i"] >= int(pos["max_hold"]):
                        close_pos(bar["c"], i, "time")
                    elif mode in ("orb_retest_5m", "orb_retest_momentum_5m"):
                        et = datetime.fromtimestamp(float(bar["t"]), ZoneInfo("America/New_York"))
                        if et.weekday() >= 5 or (et.hour * 60 + et.minute) >= 960:
                            close_pos(bar["c"], i, "eod_flat")
                    else:
                        # ratchet trailing stop AFTER the bar (uses only closed info)
                        _ratchet_trail(pos, bar["h"], bar["l"])
        # 3) signal on this bar's close (enters at next bar's open)
        sig = by_bar.get(i)
        if sig is not None:
            if pos is None:
                pending = sig
            elif always_in and int(sig["side"]) != pos["side"]:
                # stop-and-reverse: close at this close, reverse at next open
                close_pos(bar["c"], i, "flip")
                pending = sig
    if pos is not None:
        close_pos(bars[-1]["c"], n - 1, "end")
    return trades


def _r_quantiles(rs: list[float], bins: int = 16) -> list[float]:
    """Compact distribution of net R outcomes for the pass simulation."""
    vals = sorted(float(r) for r in rs if math.isfinite(float(r)))
    if not vals:
        return []
    out: list[float] = []
    n = len(vals)
    for i in range(max(1, int(bins))):
        lo = int(i * n / bins)
        hi = max(lo + 1, int((i + 1) * n / bins))
        chunk = vals[lo:hi]
        out.append(round(sum(chunk) / len(chunk), 4))
    return out


def _metrics(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "exp_r": 0.0, "avg_r": 0.0, "avg_rr": 0.0, "avg_win_r": 0.0,
                "avg_loss_r": 0.0, "win_rate": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "recent_exp_r": 0.0, "recent_n": 0}
    ordered = sorted(trades, key=lambda t: (t["exit_t"], t["exit_i"]))
    rs = [float(t["net_r"]) for t in ordered]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gross_win, gross_loss = sum(wins), abs(sum(losses))
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    avg_rr = (avg_win / abs(avg_loss)) if avg_loss < -1e-12 else (99.0 if wins else 0.0)
    cum = peak = dd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    tail = ordered[-max(5, len(ordered) // 3):]
    recent = [float(t["net_r"]) for t in tail]
    exp_r = sum(rs) / len(rs)
    return {
        "n": len(rs),
        "exp_r": exp_r,
        "avg_r": exp_r,
        "avg_rr": avg_rr,
        "avg_win_r": avg_win,
        "avg_loss_r": avg_loss,
        "win_rate": len(wins) / len(rs),
        "profit_factor": (gross_win / gross_loss) if gross_loss > 1e-12 else (99.0 if gross_win > 0 else 0.0),
        "total_r": sum(rs),
        "max_dd": dd,
        "recent_exp_r": sum(recent) / len(recent),
        "recent_n": len(recent),
    }


def _status(n: int, exp_r: float, recent_exp_r: float) -> str:
    if n < MIN_CELL_TRADES:
        return "thin"
    if n < JUDGE_TRADES:
        return "watch"
    if exp_r <= -0.15 and recent_exp_r < 0.0:
        return "fail"
    if exp_r <= -0.05 or recent_exp_r <= -0.10:
        return "weak"
    if exp_r >= 0.08 and recent_exp_r >= 0.0:
        return "strong"
    return "ok"


def replay_cell(symbol: str, tf: int, modes: list[str], bars: list[dict[str, float]], *,
                base_settings: Any, cost_overrides: dict[str, Any] | None = None,
                min_rr: float = 1.5, fee_gate_x: float = 1.5, trail_enabled: bool = True,
                fine_bars: list[dict[str, float]] | None = None,
                spread: float = 0.0) -> dict[str, Any]:
    """Replay all requested modes on one symbol/timeframe with the real strategy code."""
    from dataclasses import replace

    from bot.models import ALWAYS_IN_MODES
    from bot.strategy import ScalpStrategy

    if not bars or len(bars) < 120 or not modes:
        return {"symbol": symbol, "tf": tf, "bars": len(bars), "results": {}, "signals": {},
                "fine_bars": 0, "fine_bars_used": 0}
    tick = max(1e-9, float(bars[-1]["c"]) * 1e-6)
    try:
        from bot.engine import _asset_class_for
        ac = _asset_class_for(symbol)
    except Exception:  # noqa: BLE001
        ac = getattr(base_settings, "asset_class", "")
    settings = replace(base_settings, symbol=symbol, timeframe_seconds=int(tf), asset_class=ac)
    modes = [m for m in modes if m]
    try:
        strat = ScalpStrategy(settings)
    except Exception:  # noqa: BLE001
        return {"symbol": symbol, "tf": tf, "bars": len(bars), "results": {}, "signals": {},
                "fine_bars": 0, "fine_bars_used": 0}
    fine_by_bar = _fine_map(bars, tf, fine_bars)
    per_mode: dict[str, list[dict[str, Any]]] = {m: [] for m in modes}
    tuple_modes = tuple(modes)
    for i, bar in enumerate(bars):
        try:
            signals = strat.update_modes(float(bar["c"]), tuple_modes, event_timestamp=float(bar["t"]),
                                         once_per_bucket=True, tick_size=tick)
        except Exception:  # noqa: BLE001
            continue
        for m, sig in (signals or {}).items():
            if getattr(sig, "entry_signal", 0):
                per_mode[m].append({
                    "i": i, "side": int(sig.entry_signal), "stop": sig.estimated_stop_price,
                    "target": sig.target_price, "atr": sig.atr, "quality": sig.quality_score,
                    "trail_distance": sig.trail_distance, "trail_activation": sig.trail_activation,
                    "trail_only": bool(getattr(sig, "trail_only", False)),
                    "partial_at_r": float(getattr(sig, "partial_at_r", 0.0) or 0.0),
                    "partial_fraction": float(getattr(sig, "partial_fraction", 0.0) or 0.0),
                    "max_hold": int(getattr(sig, "max_hold_bars", 0) or 0),
                })
    results: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for m in modes:
        sigs = per_mode.get(m) or []
        counts[m] = len(sigs)
        try:
            trades = _simulate_mode(
                bars, sigs, m, symbol, cost_overrides=cost_overrides, min_rr=min_rr,
                fee_gate_x=fee_gate_x, trail_enabled=trail_enabled, always_in=(m in ALWAYS_IN_MODES),
                fine_by_bar=fine_by_bar, spread=spread,
            )
        except Exception:  # noqa: BLE001 - one mode must not stop the rest
            trades = []
        met = _metrics(trades)
        met["status"] = _status(met["n"], met["exp_r"], met["recent_exp_r"])
        met["signals"] = len(sigs)
        met["fine_n"] = sum(1 for t in trades if t.get("fine"))
        ordered = sorted(trades, key=lambda t: (float(t.get("exit_t") or 0), int(t.get("exit_i") or 0)))
        rs = [float(t["net_r"]) for t in ordered]
        met["qs"] = _r_quantiles(rs)
        met["max_win_r"] = round(max(rs), 4) if rs else 0.0
        met["min_loss_r"] = round(min(rs), 4) if rs else 0.0
        met["trade_path"] = [
            {"t": float(t.get("exit_t") or 0), "r": round(float(t["net_r"]), 4)}
            for t in ordered[-60:]
        ]
        results[m] = met
    return {"symbol": symbol, "tf": tf, "bars": len(bars), "results": results, "signals": counts,
            "fine_bars": len(fine_bars or []), "fine_bars_used": len(fine_by_bar),
            "window_start": bars[0]["t"], "window_end": bars[-1]["t"]}


# ------------------------------------------------------------------- planning
def _user_ids(store: Any = None) -> list[int]:
    if store is None:
        return []
    out: set[int] = set()
    try:
        path = getattr(store, "_db_path", "")
        if path:
            with sqlite3.connect(path) as c:
                for (uid,) in c.execute("SELECT DISTINCT telegram_user_id FROM user_configs").fetchall():
                    try:
                        out.add(int(uid))
                    except (TypeError, ValueError):
                        pass
    except Exception:  # noqa: BLE001
        pass
    return sorted(out)


def _user_plan(uid: int, store: Any) -> dict[str, Any] | None:
    try:
        from bot.brain import Brain, DEFAULT_ALLOUT_SYMBOLS
        ucfg = store.get_user_config(int(uid)) if store is not None else None
        if ucfg is None:
            return None
        brain = Brain.for_store(store)
        settings = brain.settings(int(uid))
        allout = settings.get("allout") or {}
        base = ucfg.strategy
        modes: list[str] = []
        active_mode = str(getattr(base, "strategy_mode", "") or "")
        active_tf = int(getattr(base, "timeframe_seconds", 0) or 0)
        active_symbol = str(getattr(base, "symbol", "") or "").upper()
        if active_mode:
            modes.append(active_mode)
        picks = [str(m) for m in (allout.get("setups") or []) if m]
        if picks:
            modes.extend(picks)
        modes.extend(_CORE_MODES)
        # Every learned setup and every supported setup gets background replay
        # time on the current bars (the group rotates through the full list).
        try:
            from bot import discovery
            discovery.refresh_registries()
            modes.extend(discovery.active_modes())
        except Exception:  # noqa: BLE001
            pass
        try:
            from bot.models import SUPPORTED_STRATEGY_MODES
            modes.extend(sorted(str(m) for m in SUPPORTED_STRATEGY_MODES))
        except Exception:  # noqa: BLE001
            pass
        # recently/most traded arms get validated first
        try:
            for row in brain.leaderboard(int(uid), limit=8):
                if row.get("mode"):
                    modes.append(str(row["mode"]))
        except Exception:  # noqa: BLE001
            pass
        symbols = [str(s).upper() for s in (allout.get("symbols") or DEFAULT_ALLOUT_SYMBOLS)]
        if not symbols:
            symbols = list(DEFAULT_ALLOUT_SYMBOLS)
        if active_symbol:
            symbols = [active_symbol] + [s for s in symbols if s != active_symbol]
        try:
            from bot.desk_strategies import MODE_TIMEFRAMES
            from bot.models import SUPPORTED_STRATEGY_MODES
        except Exception:  # noqa: BLE001
            return None
        supported = set(SUPPORTED_STRATEGY_MODES)
        modes = [m for m in dict.fromkeys(modes) if m in supported]
        groups: dict[tuple[str, int], list[str]] = {}
        for sym in symbols[:12]:
            for m in modes:
                tf = int(MODE_TIMEFRAMES.get(m, 0) or 0)
                if sym == active_symbol and m == active_mode and active_tf in INTERVAL_FOR_TF:
                    tf = active_tf
                if tf not in INTERVAL_FOR_TF:
                    continue  # second-level bars are not available from history
                groups.setdefault((sym, tf), []).append(m)
        if not groups:
            return None
        return {
            "base": base, "settings": settings, "groups": groups,
            "active": (active_symbol, active_tf), "active_mode": active_mode,
            "uid": int(uid),
        }
    except Exception as exc:  # noqa: BLE001
        log.info("live validation plan failed uid=%s: %s", uid, type(exc).__name__)
        return None


MODES_PER_GROUP = 12


def _pick_group(uid: int, data: dict[str, Any], plan: dict[str, Any]) -> tuple[str, int, list[str]] | None:
    users = data.setdefault("users", {})
    cells = (users.get(str(uid)) or {}).setdefault("cells", {})
    groups = plan["groups"]
    active = plan.get("active") or ("", 0)
    active_mode = str(plan.get("active_mode") or "")
    ranked: list[tuple[tuple, tuple[str, int], list[str]]] = []
    for (sym, tf), modes in groups.items():
        checked = [float((cells.get(cell_key(sym, m, tf)) or {}).get("checked_at") or 0.0) for m in modes]
        last = max(checked) if checked else 0.0
        is_active = (sym == active[0] and (tf == active[1] or int(active[1] or 0) == 0))
        def has_qs(mode: str) -> bool:
            return bool((cells.get(cell_key(sym, mode, tf)) or {}).get("qs"))
        missing_qs = any(not has_qs(m) for m in modes)
        # Older cells without R samples go first so fresh replay data replaces
        # the historical file quickly after an upgrade. Then rotate normally.
        rank = (0 if missing_qs else 1, 0 if (is_active and last <= 0) else 1,
                0 if last <= 0 else 1, last, len(ranked))
        # Inside a group, rotate the modes too so all strategies get tested.
        ordered = sorted(
            range(len(modes)),
            key=lambda i: (
                0 if (is_active and modes[i] == active_mode) else 1,
                0 if not has_qs(modes[i]) else 1,
                float((cells.get(cell_key(sym, modes[i], tf)) or {}).get("checked_at") or 0.0),
                i,
            ),
        )
        picked = [modes[i] for i in ordered[:MODES_PER_GROUP]]
        ranked.append((rank, (sym, tf), picked))
    if not ranked:
        return None
    ranked.sort(key=lambda x: x[0])
    _, key, modes = ranked[0]
    return key[0], key[1], modes


# ---------------------------------------------------------------------- runner
def run_once(user_id: int | None = None, *, store: Any = None, fetch_fn: Callable[..., Any] | None = None,
             max_groups: int = 1, save: bool = True, now: float | None = None,
             broker_getter: Callable[[int], Any] | None = None) -> dict[str, Any]:
    """Run up to max_groups background validations for one user (or all users).

    When broker_getter returns a connected broker client, replay uses that
    broker's own completed candles and live ask-bid spread.
    """
    now_ts = float(now if now is not None else time.time())
    try:
        from bot import discovery
        discovery.refresh_registries()
    except Exception:  # noqa: BLE001
        pass
    uids = [int(user_id)] if user_id is not None else _user_ids(store)
    data = _load()
    ran: list[dict[str, Any]] = []
    errors: list[str] = []
    with _lock:
        for uid in uids:
            plan = _user_plan(uid, store)
            if not plan:
                continue
            broker = None
            if broker_getter is not None:
                try:
                    broker = broker_getter(int(uid))
                except Exception:  # noqa: BLE001 - keep public replay working
                    broker = None
            for _ in range(max(0, int(max_groups))):
                picked = _pick_group(uid, data, plan)
                if not picked:
                    break
                sym, tf, modes = picked
                bars: list[dict[str, float]] = []
                fine: list[dict[str, float]] = []
                spread = 0.0
                data_source = "public bars"
                if fetch_fn is not None:
                    try:
                        bars = _norm_bars(fetch_fn(sym, tf, BARS_LIMIT))
                        data_source = "custom replay feed"
                    except Exception as exc:  # noqa: BLE001
                        bars = []
                        errors.append(f"{sym} {tf}: {type(exc).__name__}")
                    if bars:
                        fine = fetch_fine_bars(sym, tf, bars)
                else:
                    if broker is not None:
                        try:
                            b_bars = _broker_candles(broker, sym, tf, BARS_LIMIT)
                        except Exception:  # noqa: BLE001
                            b_bars = []
                        if len(b_bars) >= 120:
                            bars = b_bars
                            data_source = "broker candles"
                            spread = _broker_spread(broker, sym)
                            fine = _broker_fine_bars(broker, sym, tf, bars)
                    if not bars:
                        try:
                            bars = _norm_bars(fetch_bars(sym, tf, BARS_LIMIT))
                            data_source = "public bars"
                        except Exception as exc:  # noqa: BLE001
                            bars = []
                            errors.append(f"{sym} {tf}: {type(exc).__name__}")
                        if bars:
                            fine = fetch_fine_bars(sym, tf, bars)
                cells = data.setdefault("users", {}).setdefault(str(uid), {}).setdefault("cells", {})
                if not bars:
                    for m in modes:
                        cur = cells.setdefault(cell_key(sym, m, tf), {"symbol": sym, "mode": m, "tf": int(tf)})
                        cur["checked_at"] = now_ts
                        cur["error"] = "no recent bars"
                        cur.setdefault("n", 0)
                        cur.setdefault("status", "thin")
                    errors.append(f"{sym} {tf}: no recent bars")
                    ran.append({"symbol": sym, "tf": tf, "modes": modes, "bars": 0, "ok": False})
                    continue
                allout = plan["settings"].get("allout") or {}
                rep = replay_cell(
                    sym, tf, modes, bars, base_settings=plan["base"],
                    cost_overrides=plan["settings"].get("fees") or {},
                    min_rr=float(allout.get("min_rr", 1.5) or 1.5),
                    fee_gate_x=float(plan["settings"].get("fee_gate_x", 1.5) or 1.5),
                    trail_enabled=bool(allout.get("trail", True)),
                    fine_bars=fine, spread=spread,
                )
                source_label = data_source + (" + live broker spread" if spread > 0 else "")
                for m in modes:
                    met = (rep.get("results") or {}).get(m) or {}
                    cur = cells.setdefault(cell_key(sym, m, tf), {"symbol": sym, "mode": m, "tf": int(tf)})
                    cur.update({
                        "symbol": sym, "mode": m, "tf": int(tf), "checked_at": now_ts,
                        "bars": int(rep.get("bars") or 0), "signals": int(met.get("signals") or 0),
                        "n": int(met.get("n") or 0), "exp_r": round(float(met.get("exp_r") or 0.0), 4),
                        "avg_r": round(float(met.get("avg_r") or met.get("exp_r") or 0.0), 4),
                        "avg_rr": round(float(met.get("avg_rr") or 0.0), 3),
                        "recent_exp_r": round(float(met.get("recent_exp_r") or 0.0), 4),
                        "recent_n": int(met.get("recent_n") or 0),
                        "win_rate": round(float(met.get("win_rate") or 0.0), 4),
                        "profit_factor": round(float(met.get("profit_factor") or 0.0), 3),
                        "total_r": round(float(met.get("total_r") or 0.0), 3),
                        "max_dd": round(float(met.get("max_dd") or 0.0), 3),
                        "avg_win_r": round(float(met.get("avg_win_r") or 0.0), 4),
                        "avg_loss_r": round(float(met.get("avg_loss_r") or 0.0), 4),
                        "max_win_r": round(float(met.get("max_win_r") or 0.0), 4),
                        "min_loss_r": round(float(met.get("min_loss_r") or 0.0), 4),
                        "qs": list(met.get("qs") or []),
                        "trade_path": list(met.get("trade_path") or []),
                        "status": met.get("status") or "thin",
                        "error": "", "source": "background replay",
                        "data_source": source_label,
                        "broker_fills": data_source == "broker candles",
                        "broker_spread": round(spread, 8),
                        "path": "1m" if int(met.get("fine_n") or 0) > 0 else "bar",
                        "fine_n": int(met.get("fine_n") or 0),
                        "fine_bars": int(rep.get("fine_bars") or 0),
                        "window_start": rep.get("window_start", 0.0),
                        "window_end": rep.get("window_end", 0.0),
                    })
                data["users"][str(uid)]["updated"] = now_ts
                ran.append({"symbol": sym, "tf": tf, "modes": modes, "bars": int(rep.get("bars") or 0),
                            "fine_bars": len(fine), "source": source_label,
                            "ok": bool(rep.get("bars")), "results": {m: (rep.get("results") or {}).get(m) for m in modes}})
            # log a refinement decision when the picture changed
            try:
                from bot.brain import Brain
                Brain.for_store(store).log_refinement(uid)
            except Exception:  # noqa: BLE001
                pass
        if ran and save:
            try:
                _save(data)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"save: {type(exc).__name__}")
            else:
                try:
                    from bot.brain import Brain
                    brain = Brain.for_store(store)
                    for uid in uids:
                        brain.reconcile_validation_approvals(uid)
                except Exception:  # noqa: BLE001 - approval requests must never stop validation
                    pass
                try:  # update learned strategy cards with the fresh averages
                    from bot import discovery
                    discovery.apply_validation_cells()
                except Exception:  # noqa: BLE001
                    pass
        _last_cycle.update({"ts": now_ts, "ran": [{k: v for k, v in r.items() if k != "results"} for r in ran]})
    return {"ok": bool(ran), "ran": ran, "errors": errors, "ts": now_ts}


def last_cycle() -> dict[str, Any]:
    return dict(_last_cycle)


def mode_summary(user_id: Any = None) -> dict[str, dict[str, Any]]:
    """Aggregate stored validation cells per mode (all markets): avg R, avg RR, recent R."""
    data = _load()
    cells: list[dict[str, Any]] = []
    users = data.get("users") or {}
    if user_id is not None:
        cells = [c for c in ((users.get(str(user_id)) or {}).get("cells") or {}).values()
                 if isinstance(c, dict)]
    else:
        for u in users.values():
            if isinstance(u, dict):
                cells.extend(c for c in (u.get("cells") or {}).values() if isinstance(c, dict))
    agg: dict[str, dict[str, Any]] = {}
    for c in cells:
        mode = str(c.get("mode") or "")
        n = int(c.get("n") or 0)
        if not mode or n <= 0:
            continue
        a = agg.setdefault(mode, {"n": 0, "r_sum": 0.0, "recent_n": 0, "recent_sum": 0.0,
                                  "win_sum": 0.0, "pf_sum": 0.0, "pf_n": 0, "rr_sum": 0.0,
                                  "rr_n": 0, "markets": 0, "updated_at": 0.0})
        a["n"] += n
        a["r_sum"] += float(c.get("exp_r") or 0.0) * n
        rn = int(c.get("recent_n") or 0)
        if rn > 0:
            a["recent_n"] += rn
            a["recent_sum"] += float(c.get("recent_exp_r") or 0.0) * rn
        a["win_sum"] += float(c.get("win_rate") or 0.0) * n
        pf = c.get("profit_factor")
        if pf is not None:
            a["pf_sum"] += float(pf) * n
            a["pf_n"] += n
        rr = c.get("avg_rr")
        if rr is not None:
            a["rr_sum"] += float(rr) * n
            a["rr_n"] += n
        a["markets"] += 1
        a["updated_at"] = max(a["updated_at"], float(c.get("checked_at") or 0.0))
    out: dict[str, dict[str, Any]] = {}
    for mode, a in agg.items():
        n = max(1, a["n"])
        avg_r = a["r_sum"] / n
        recent = (a["recent_sum"] / a["recent_n"]) if a["recent_n"] else 0.0
        out[mode] = {
            "mode": mode, "n": a["n"], "avg_r": avg_r, "exp_r": avg_r,
            "avg_rr": (a["rr_sum"] / a["rr_n"]) if a["rr_n"] else 0.0,
            "win_rate": a["win_sum"] / n,
            "profit_factor": (a["pf_sum"] / a["pf_n"]) if a["pf_n"] else 0.0,
            "recent_exp_r": recent, "recent_r": recent, "recent_n": a["recent_n"],
            "markets": a["markets"], "updated_at": a["updated_at"],
            "score": 0.5 * avg_r + 0.5 * recent,
        }
    return out


def interval_seconds() -> float:
    try:
        raw = float(os.getenv("LIVE_BACKTEST_SECONDS", "") or DEFAULT_INTERVAL)
    except ValueError:
        raw = DEFAULT_INTERVAL
    return max(60.0, min(raw, 6 * 3600.0))


def initial_delay() -> float:
    try:
        raw = float(os.getenv("LIVE_BACKTEST_INITIAL_SECONDS", "") or DEFAULT_INITIAL_DELAY)
    except ValueError:
        raw = DEFAULT_INITIAL_DELAY
    return max(1.0, min(raw, 600.0))


def groups_per_cycle() -> int:
    try:
        raw = int(float(os.getenv("LIVE_BACKTEST_GROUPS", "3") or "3"))
    except ValueError:
        raw = 3
    return max(1, min(raw, 8))


def _loop(store_getter: Callable[[], Any], broker_getter: Callable[[int], Any] | None = None) -> None:
    time.sleep(initial_delay())
    while True:
        try:
            store = store_getter()
            res = run_once(store=store, max_groups=groups_per_cycle(), broker_getter=broker_getter)
            if res.get("ran"):
                log.info("live validation cycle: %s group(s), %s error(s)",
                         len(res["ran"]), len(res.get("errors") or []))
            try:  # market study: review closed wins and learn price-action setups
                from bot import discovery
                study = discovery.background_cycle(store=store)
                if (study.get("learn") or {}).get("new"):
                    log.info("market study added: %s", study["learn"]["new"])
            except Exception as exc:  # noqa: BLE001
                log.info("market study skipped: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - background loop must survive anything
            log.info("live validation cycle skipped: %s", type(exc).__name__)
        time.sleep(interval_seconds())


def start_loop(store_getter: Callable[[], Any],
               broker_getter: Callable[[int], Any] | None = None) -> None:
    """Start the background validation loop once per process."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, args=(store_getter, broker_getter),
                     name="live-validation", daemon=True).start()
    log.info("Live validation background loop started (first run in %.0fs, every %.0fs)",
             initial_delay(), interval_seconds())

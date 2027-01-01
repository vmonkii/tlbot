"""Active trading rules for the bot (overhaul 2026-12-31).

The bot trades ONLY these eighteen rules. Six are universal chart rules (the
same settings on all seven markets), nine are order-flow rules: four NAS100
rules found by a 26.1M-sequence scan of broker bars (tools/sequence_scan.py),
three footprint-imbalance rules for NAS100, US30 and EURUSD/GBPUSD, and two
POC-retest rules for NAS100 and EURUSD, and three are the ATM session rules.
Every rule below was tested with measured spread costs; see
data/daily_consistency.json ->
atm_model_futures_recheck.chart_winlab_2026_12_31, the sequence scan,
footprint_orderflow_2027_01_01 and poc_watch_execution_2027_01_01.

Entry bars come from the ACTIVE BROKER's own candle feed (TradeLocker), the
same price series as the broker chart. If TradeLocker is in a rate-limit
cooldown, the poll reads the public TradingView feed to detect the signal and
queues it; the entry still waits for the broker and rechecks the live price
against the setup entry before sending any order.

Chart rules (completed bars, entry at the next bar open):
  chart <market> rsi2_5m_22_24   5m  RSI(2) < 10 / > 90 with EMA50 trend, 22:00-24:00 ET
  chart <market> ema_pb_5m_22_24 5m  EMA20 pullback in EMA200 trend, 22:00-24:00 ET
  chart <market> ema_pb_5m_00_02 5m  EMA20 pullback, no trend filter, 00:00-02:00 ET
  chart <market> rsi2_15m_08_10  15m RSI(2) with EMA50 trend, 08:00-10:00 ET
  chart <market> rsi2_15m_09_11  15m RSI(2) with EMA50 trend, 09:00-11:00 ET
  chart <market> rsi2_15m_22_24  15m RSI(2) with EMA50 trend, 22:00-24:00 ET
  Markets: NAS100 SPX500 US30 XAUUSD EURUSD GBPUSD USDJPY.

ATM rules (1m bars, New York sessions):
  atm NAS100 nas100_all 1m  all sessions, sweep + pre-sweep MSS, stop at the
                            sweep extreme, target = opposite side of the ATM range
  atm SPX500 spx500_am  1m  AM session, sweep + latest MSS, stop at the swing, target 2R
  atm XAUUSD xauusd_am  1m  AM session, sweep 0.15 ATR + pre-sweep MSS + 0.5 ATR
                            displacement, stop at the sweep extreme + 0.1 ATR,
                            break-even at +0.5R, target 1.5R

The two POC-retest rules do not enter at market on the signal bar close. They
arm the footprint bar POC (the price with the most traded volume) and
bot.poc_watch enters only when the broker quote touches that level. The stop
and target are measured from the real fill with the signal bar ATR.

Fixed exits only: stop and target are set at entry; there is NO trailing stop
and NO partial exit. Break-even is used only where the ATM rule was tested
with it (xauusd_am). Hold time: chart rules exit at the close of the last
tested bar (48 bars on 5m = 4h, 72 bars on 15m = 18h, 48 bars on 15m = 12h);
ATM rules exit at the end of the New York day.

Learning over time: every closed trade is logged per rule, and a fresh replay
on the latest bars runs every 30 minutes for ALL eighteen rules. There are NO
performance guard rails: no rule is paused, no daily loss/target/trade cap, no
loss-streak pause and no same-day cooldown block a rule trade. A losing rule
keeps replaying and reporting its stats. When two rules signal the same market
at the same bar, the rule with the better recent replay expectancy is queued
first. Decisions are written to <storage>/chart_rules_state.json. No other
setup can be switched on by the learning code.
"""
from __future__ import annotations

import bisect
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from bot import tradingview

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900}
INTERVAL = {"1m": "1", "5m": "5", "15m": "15"}
MAX_AGE_MS = {60: 20_000, 300: 45_000, 900: 60_000}

MARKETS = ("NAS100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD", "USDJPY")
ASSET_CLASS = {
    "NAS100": "indices", "SPX500": "indices", "US30": "indices",
    "XAUUSD": "metals",
    "EURUSD": "fx", "GBPUSD": "fx", "USDJPY": "fx",
}
_ROOT_CLASS = {
    "NQ": "indices", "MNQ": "indices", "ES": "indices", "MES": "indices",
    "YM": "indices", "MYM": "indices", "GC": "metals", "MGC": "metals",
    "6E": "fx", "6B": "fx", "6J": "fx",
}
_CANON_EXTRA = {"US500": "SPX500", "SP500": "SPX500", "USTEC": "NAS100", "NDX100": "NAS100"}

# Portfolio settings chosen from the 9-rule cash portfolio (see
# live_state/atm_yh_out/daily_plan.json): 0.5% risk per trade gave the best
# balance of growth and drawdown. Daily loss cap, daily profit lock and a
# trades-per-day cap all lowered total R and the share of green days, so they
# stay OFF.
PORTFOLIO = {
    "risk_pct": 0.5,
    "daily_loss_pct": 0.0,
    "daily_target_pct": 0.0,
    "max_trades_per_day": 0,
    "plan_version": 1,
}

# ATM sessions in New York minutes: (range start, range end, entry start, entry end)
SESSIONS = {
    "am": (7 * 60 + 30, 9 * 60 + 30, 9 * 60 + 30, 11 * 60),
    "pm": (11 * 60 + 30, 13 * 60 + 30, 13 * 60 + 30, 15 * 60),
    "asia": (18 * 60, 20 * 60, 20 * 60, 21 * 60 + 30),
}
_SESSION_LIST = {"am": ("am",), "pm": ("pm",), "asia": ("asia",),
                 "all": ("am", "pm", "asia"), "am+pm": ("am", "pm"),
                 "am+asia": ("am", "asia"), "asia+pm": ("asia", "pm")}


def _chart(rid, setup, timeframe, kind, trend, stop_atr, rr, max_hold, window, **extra):
    return {
        "id": rid, "prefix": "chart", "setup": setup, "timeframe": timeframe,
        "tf": TF_SECONDS[timeframe], "kind": kind, "market": None,
        "trend": trend, "stop_atr": float(stop_atr), "rr": float(rr),
        "max_hold": int(max_hold), "window": tuple(window),
        "hold_hours": round(int(max_hold) * TF_SECONDS[timeframe] / 3600.0, 4),
        "be": 0.0, **extra,
    }


def _atm(rid, market, setup, sessions, mss, stop, buf, target, rr, *, min_sweep_atr=0.0,
         disp=0.0, be=0.0, first="day", min_rr=0.5):
    return {
        "id": rid, "prefix": "atm", "setup": setup, "timeframe": "1m", "tf": 60,
        "kind": "atm", "market": market, "sessions": _SESSION_LIST[sessions],
        "mss": mss, "stop": stop, "buf": float(buf), "target": target, "rr": float(rr),
        "min_rr": float(min_rr), "min_sweep_atr": float(min_sweep_atr),
        "disp": float(disp), "be": float(be), "first": first, "hold": "day",
        "reject": False, "min_rc": 8.0, "max_risk_atr": 99.0, "entry": "open",
    }


# Each chart rule trades only the markets where it made money over full-year
# 2026 cash data (n >= 10 trades, total R > 0). Losing legs were removed:
# USDJPY on five rules, US30 on the two 5m EMA pullback rules, SPX500 on
# EMA 5m 00:00-02:00, EURUSD on two rules, plus legs with under 10 trades.
# Full-year result: +541.7R vs +460.3R, max drawdown 35.6R vs 45.8R, and all
# 12 months positive instead of 10. Futures Dec 2026 agreed on the big cuts.
CHART_RULES = (
    _chart("CHART_RSI2_5m_22_24", "rsi2_5m_22_24", "5m", "rsi2", "e50", 2.0, 5.0, 48, (22, 24),
           lo=10.0, hi=90.0, markets=("NAS100", "XAUUSD")),
    _chart("CHART_EMA_PB_5m_22_24", "ema_pb_5m_22_24", "5m", "ema_pullback", "e200", 1.5, 3.0, 48,
           (22, 24), touch=0.1, markets=("NAS100", "SPX500", "XAUUSD")),
    _chart("CHART_EMA_PB_5m_00_02", "ema_pb_5m_00_02", "5m", "ema_pullback", "none", 1.5, 5.0, 48,
           (0, 2), touch=0.1, markets=("NAS100", "XAUUSD")),
    _chart("CHART_RSI2_15m_08_10", "rsi2_15m_08_10", "15m", "rsi2", "e50", 1.5, 4.0, 72, (8, 10),
           lo=10.0, hi=90.0, markets=("NAS100", "SPX500", "US30", "XAUUSD", "EURUSD")),
    _chart("CHART_RSI2_15m_09_11", "rsi2_15m_09_11", "15m", "rsi2", "e50", 2.0, 4.0, 72, (9, 11),
           lo=10.0, hi=90.0,
           markets=("NAS100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD")),
    _chart("CHART_RSI2_15m_22_24", "rsi2_15m_22_24", "15m", "rsi2", "e50", 1.5, 3.0, 48, (22, 24),
           lo=10.0, hi=90.0, markets=("NAS100", "SPX500", "US30", "XAUUSD")),
)
def _flow(rid, setup, timeframe, kind, trend, stop_atr, rr, max_hold, window, **extra):
    """Order-flow chart rule built from broker OHLCV bars plus footprint data."""
    return {
        "id": rid, "prefix": "chart", "setup": setup, "timeframe": timeframe,
        "tf": TF_SECONDS[timeframe], "kind": kind, "market": None,
        "markets": ("NAS100",), "trend": int(trend), "stop_atr": float(stop_atr),
        "rr": float(rr), "max_hold": int(max_hold), "window": tuple(window),
        "hold_hours": round(int(max_hold) * TF_SECONDS[timeframe] / 3600.0, 4),
        "be": 0.0, "vol_filter": 0.0, "delta_filter": "none", "side_mode": "both", **extra,
    }


FLOW_RULES = (
    # Best profit factor: 5m VWAP pullback in the EMA200 trend, 18:00-20:00 ET.
    _flow("CHART_OF_VWAP_5M_18_20", "of_vwap_5m_18_20", "5m", "of_vwap", 200, 2.0, 4.0, 12,
          (18, 20), vwap_len=100, touch=0.1, delta_filter="strong", side_mode="long"),
    # Best win rate: 15m prior-2-day value-area fade, 18:00-20:00 ET.
    _flow("CHART_OF_VA_FADE_15M_18_20", "of_va_fade_15m_18_20", "15m", "of_va", 0, 2.0, 1.0,
          48, (18, 20), prof_days=2, va_mode="fade", touch=0.1, delta_filter="sign",
          side_mode="both"),
    # Highest daily R and replay PF: 15m prior-day VAH fade short, 08:00-10:00 ET.
    _flow("CHART_OF_VA_FADE_15M_08_10", "of_va_fade_15m_08_10", "15m", "of_va", 0, 2.0, 8.0,
          96, (8, 10), prof_days=1, va_mode="fade", touch=0.1, delta_filter="strong",
          side_mode="short"),
    # Max profit: 5m EMA10/50 pullback in the EMA50 downtrend, 22:00-24:00 ET.
    _flow("CHART_OF_EMA_PB_5M_22_24", "of_ema_pb_5m_22_24", "5m", "of_ema", 50, 1.25, 8.0,
          96, (22, 24), ema_fast=10, ema_slow=50, touch=0.0, delta_filter="sign",
          side_mode="both"),
    # Real CME NQ footprint (Tickstream free preview, Feb-Mar 2025): stacked
    # sell imbalance with strong negative delta. One-bar footprint lag so the
    # free 15-minute delayed feed still has the prior bar when the signal closes.
    _flow("CHART_OF_FP_IMB_15M_00_24", "of_fp_imb_15m_00_24", "15m", "of_fp_imb", 0, 1.0, 8.0,
          72, (0, 24), fp_levels=2, fp_ratio=0.0, fp_filter="strong", fp_min=0.15,
          side_mode="short", fp_lag=1, markets=("NAS100",)),
    # Dukascopy US30 footprint, Dec 2026: stacked imbalance in the 09:00-11:00
    # ET window. Positive in train, validation and test with one-bar lag.
    _flow("CHART_OF_FP_IMB_15M_09_11", "of_fp_imb_15m_09_11", "15m", "of_fp_imb", 0, 1.25, 8.0,
          96, (9, 11), fp_levels=2, fp_ratio=0.0, fp_filter="none", vol_filter=1.2,
          side_mode="both", fp_lag=1, markets=("US30",)),
    # Dukascopy EURUSD and GBPUSD footprint, Dec 2026: strong sell imbalance.
    # Positive in train, validation and test on both pairs with one-bar lag.
    _flow("CHART_OF_FP_IMB_15M_FX", "of_fp_imb_15m_fx", "15m", "of_fp_imb", 0, 3.0, 8.0,
          96, (0, 24), fp_levels=2, fp_ratio=0.1, fp_filter="strong", fp_min=0.15,
          side_mode="short", fp_lag=1, markets=("EURUSD", "GBPUSD")),
    # Real CME NQ footprint preview (Feb-Mar 2025): short POC retest all day.
    # Price closed below the lag-safe footprint POC after strong sell flow and
    # the short fires only when price rallies back to that POC. Three-bar lag
    # (15 minutes on 5m) fits the free delayed tickstream feed. Positive in
    # train, validation and test at 0, 1 and 3 bars of footprint lag.
    _flow("CHART_OF_FP_POC_5M_NAS100", "of_fp_poc_5m_nas100", "5m", "of_fp_poc", 0, 3.0, 8.0,
          96, (0, 24), fp_ratio=0.05, fp_levels=0, fp_poc=0.0, fp_filter="none",
          side_mode="short", fp_lag=3, touch_bars=8, entry_mode="poc_touch",
          markets=("NAS100",)),
    # Dukascopy EURUSD 15m footprint (Oct-Nov 2026 scan, confirmed on Dec 2026):
    # short POC retest after strong sell flow. Oct-Nov n=55 +28.4R (folds
    # +13.5/+10.1/+4.8); Dec n=28 +22.2R (folds +7.4/+4.8/+10.1); positive at
    # 0, 1 and 3 bars of footprint lag. Three 15m bars = 45 minutes of delay.
    # Replaces the 5m EURUSD POC rule that was only +0.1R on Oct-Nov.
    _flow("CHART_OF_FP_POC_15M_FX", "of_fp_poc_15m_fx", "15m", "of_fp_poc", 0, 3.0, 8.0,
          96, (0, 24), fp_ratio=0.15, fp_levels=0, fp_poc=0.0, fp_filter="none",
          side_mode="short", fp_lag=3, touch_bars=8, entry_mode="poc_touch",
          markets=("EURUSD",)),
)
ATM_RULES = (
    _atm("ATM_NAS100_all", "NAS100", "nas100_all", "all", "presweep", "extreme", 0.05, "range", 1.0,
         first="day"),
    _atm("ATM_SPX500_am", "SPX500", "spx500_am", "am", "latest", "swing", 0.05, "rr", 2.0,
         first="session"),
    _atm("ATM_XAUUSD_am", "XAUUSD", "xauusd_am", "am", "presweep", "extreme", 0.10, "rr", 1.5,
         min_sweep_atr=0.15, disp=0.5, be=0.5, first="session"),
)
RULES: tuple[dict[str, Any], ...] = CHART_RULES + FLOW_RULES + ATM_RULES
RULE_BY_ID: dict[str, dict[str, Any]] = {r["id"]: r for r in RULES}

# Validated (market, setup, tf seconds) pairs for the profit gate.
CHART_PAIRS: tuple[tuple[str, str, int], ...] = tuple(
    (m, r["setup"], r["tf"]) for r in CHART_RULES for m in (r.get("markets") or MARKETS))
FLOW_PAIRS: tuple[tuple[str, str, int], ...] = tuple(
    (m, r["setup"], r["tf"]) for r in FLOW_RULES for m in r["markets"])
ATM_PAIRS: tuple[tuple[str, str, int], ...] = tuple(
    (r["market"], r["setup"], r["tf"]) for r in ATM_RULES)
PAIRS: tuple[tuple[str, str, int], ...] = CHART_PAIRS + FLOW_PAIRS + ATM_PAIRS
_INDEX: dict[tuple[str, str, str, int], dict[str, Any]] = {}
for _r in CHART_RULES:
    for _m in (_r.get("markets") or MARKETS):
        _INDEX[("chart", _m, _r["setup"], _r["tf"])] = _r
for _r in FLOW_RULES:
    for _m in _r["markets"]:
        _INDEX[("chart", _m, _r["setup"], _r["tf"])] = _r
for _r in ATM_RULES:
    _INDEX[("atm", _r["market"], _r["setup"], _r["tf"])] = _r


def active_ids() -> list[str]:
    return [r["id"] for r in RULES]


def asset_class(symbol: str) -> str:
    """Asset class used for the portfolio conflict rule (empty = unknown)."""
    try:
        from bot import profit_gate
        canon = profit_gate.canonical_symbol(symbol)
    except Exception:  # noqa: BLE001
        canon = str(symbol or "").strip().upper().split(".")[0].replace("/", "")
    canon = _CANON_EXTRA.get(canon, canon)
    if canon in ASSET_CLASS:
        return ASSET_CLASS[canon]
    try:
        from bot.instruments import futures_root
        return _ROOT_CLASS.get(futures_root(symbol) or "", "")
    except Exception:  # noqa: BLE001
        return ""


def label_for(rule: dict[str, Any], market: str) -> str:
    return f"{rule['prefix']} {market} {rule['setup']} {rule['timeframe']}"


def rule_for_label(label: str) -> dict[str, Any] | None:
    """Rule for a 'chart ...' or 'atm ...' label, or None."""
    parts = str(label or "").strip().split()
    if len(parts) < 4:
        return None
    prefix = parts[0].lower()
    if prefix not in ("chart", "atm"):
        return None
    tf = TF_SECONDS.get(parts[3].lower())
    if tf is None:
        return None
    try:
        from bot import profit_gate
        market = profit_gate.canonical_symbol(parts[1])
    except Exception:  # noqa: BLE001
        market = parts[1].upper()
    return _INDEX.get((prefix, _CANON_EXTRA.get(market, market), parts[2], tf))


def be_for_label(label: str) -> float:
    rule = rule_for_label(label)
    return float(rule.get("be", 0.0)) if rule else 0.0


def min_rr_for_label(label: str) -> float:
    rule = rule_for_label(label)
    return float(rule.get("min_rr", 0.0)) if rule else 0.0


def exit_ts(label: str, opened_at: float) -> float:
    """Epoch seconds when a chart/atm trade must exit at market (0 = none)."""
    rule = rule_for_label(label)
    if rule is None or not opened_at:
        return 0.0
    if rule["kind"] == "atm" and rule.get("hold") == "day":
        try:
            local = datetime.fromtimestamp(float(opened_at), tz=NY)
            nxt = datetime(local.year, local.month, local.day, tzinfo=NY) + timedelta(days=1)
            return nxt.timestamp()
        except Exception:  # noqa: BLE001
            return float(opened_at) + 24 * 3600.0
    return float(opened_at) + float(rule.get("hold_hours", 0.0)) * 3600.0


# ------------------------------------------------------------------ maths ---
def _ema(values: list[float], span: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def _wilder(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    a = 1.0 / float(period)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * a + out[-1] * (1.0 - a))
    return out


def _atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    tr = []
    for i in range(n):
        pc = closes[i - 1] if i > 0 else closes[0]
        tr.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    return [max(v, 1e-12) for v in _wilder(tr, period)]


def _rsi(closes: list[float], period: int) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    up_in: list[float] = []
    dn_in: list[float] = []
    prev = closes[0]
    for c in closes:
        diff = c - prev
        prev = c
        up_in.append(diff if diff > 0 else 0.0)
        dn_in.append(-diff if diff < 0 else 0.0)
    up = _wilder(up_in, period)
    dn = _wilder(dn_in, period)
    return [100.0 - 100.0 / (1.0 + u / max(d, 1e-12)) for u, d in zip(up, dn)]


def _ny_mins_date(ts_ms: float) -> tuple[int, int, int]:
    dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=NY)
    return dt.hour * 60 + dt.minute, dt.year * 10000 + dt.month * 100 + dt.day, dt.hour


def _trade_date(day: int, session: str) -> int:
    if session != "asia":
        return int(day)
    try:
        x = datetime(int(str(day)[:4]), int(str(day)[4:6]), int(str(day)[6:]), tzinfo=NY)
    except Exception:  # noqa: BLE001
        return int(day)
    x += timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x.year * 10000 + x.month * 100 + x.day


# ------------------------------------------------------------------ bars ---
def _ordered(bars: list[dict[str, Any]]) -> tuple[list[float], list[float], list[float], list[float], list[int]] | None:
    try:
        rows = sorted(bars, key=lambda b: float(b["t"]))
        o = [float(b["o"]) for b in rows]
        h = [float(b["h"]) for b in rows]
        l = [float(b["l"]) for b in rows]
        c = [float(b["c"]) for b in rows]
        t = [int(float(b["t"])) for b in rows]
    except (KeyError, TypeError, ValueError):
        return None
    if not c or not all(math.isfinite(x) and x > 0 for x in o + h + l + c):
        return None
    return o, h, l, c, t


def spread_fraction(market: str) -> float:
    """Measured broker spread fraction (zero commission), from bot.lowtf."""
    try:
        from bot import lowtf
        return float(lowtf.spread_fraction(market))
    except Exception:  # noqa: BLE001
        return 0.0002


# ------------------------------------------------------------- chart rules ---
def _chart_sides(rule: dict[str, Any], o: list[float], h: list[float], l: list[float],
                 c: list[float]) -> tuple[list[int], list[float]]:
    """Side per bar (0, +1, -1) and the ATR series, same as the tested code."""
    n = len(c)
    atr = _atr(h, l, c, 14)
    sides = [0] * n
    if n < 2:
        return sides, atr
    trend = rule.get("trend", "none")
    e50 = _ema(c, 50) if rule["kind"] == "rsi2" or trend in ("e50", "e200") or rule["kind"] == "ema_pullback" else None
    if rule["kind"] == "ema_pullback":
        e20 = _ema(c, 20)
        e200 = _ema(c, 200) if trend == "e200" else None
        touch = float(rule.get("touch", 0.1))
        bu = [False] * n
        bd = [False] * n
        for i in range(n):
            up = e20[i] > e50[i]
            dn = e20[i] < e50[i]
            if trend == "e200":
                up = up and c[i] > e200[i]
                dn = dn and c[i] < e200[i]
            elif trend == "e50":
                up = up and c[i] > e50[i]
                dn = dn and c[i] < e50[i]
            bu[i] = bool(up and l[i] <= e20[i] + touch * atr[i] and c[i] > e20[i] and c[i] > o[i])
            bd[i] = bool(dn and h[i] >= e20[i] - touch * atr[i] and c[i] < e20[i] and c[i] < o[i])
    elif rule["kind"] == "rsi2":
        r2 = _rsi(c, 2)
        lo = float(rule.get("lo", 10.0))
        hi = float(rule.get("hi", 90.0))
        bu = [False] * n
        bd = [False] * n
        for i in range(n):
            up_ok = c[i] > e50[i] if trend == "e50" else True
            dn_ok = c[i] < e50[i] if trend == "e50" else True
            bu[i] = bool(r2[i] < lo and up_ok)
            bd[i] = bool(r2[i] > hi and dn_ok)
    else:
        return sides, atr
    for i in range(n):
        first_b = bu[i] and not (i > 0 and bu[i - 1])
        first_d = bd[i] and not (i > 0 and bd[i - 1])
        if first_b and not first_d:
            sides[i] = 1
        elif first_d and not first_b:
            sides[i] = -1
    return sides, atr


def evaluate_chart(rule: str | dict[str, Any], market: str, bars: list[dict[str, Any]],
                   now: float | None = None) -> dict[str, Any] | None:
    """Live signal for the last completed bar, or None."""
    rule = RULE_BY_ID[rule] if isinstance(rule, str) else rule
    parsed = _ordered(bars)
    if parsed is None:
        return None
    o, h, l, c, t = parsed
    n = len(c)
    if n < 210:
        return None
    tf_ms = int(rule["tf"]) * 1000
    now_ms = (time.time() if now is None else float(now)) * 1000.0
    age = now_ms - (t[-1] + tf_ms)
    if age < 0 or age > MAX_AGE_MS[int(rule["tf"])]:
        return None
    _mins, _date, entry_hour = _ny_mins_date(t[-1] + tf_ms)
    h0, h1 = rule["window"]
    if not (int(h0) <= entry_hour < int(h1)):
        return None
    if str(rule.get("kind") or "").startswith("of_"):
        from bot import orderflow
        sig = orderflow.signal(rule, market, bars)
        if sig is None:
            return None
        sig["label"] = label_for(rule, market)
        sig["rule_id"] = rule["id"]
        return sig
    sides, atr = _chart_sides(rule, o, h, l, c)
    side = int(sides[-1])
    if side == 0:
        return None
    risk = float(rule["stop_atr"]) * float(atr[-1])
    if not (math.isfinite(risk) and risk > 0) or risk >= c[-1] * 0.10:
        return None
    return {
        "market": market, "side": side, "risk": float(risk), "rr": float(rule["rr"]),
        "label": label_for(rule, market), "tf": int(rule["tf"]),
        "bar_t": int(t[-1]), "close": float(c[-1]), "stop_level": None,
        "target_level": None, "rule_id": rule["id"],
    }


def replay_chart(rule: dict[str, Any], market: str, bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Backtest the chart rule on fetched bars (cash model: spread-only cost)."""
    if str(rule.get("kind") or "").startswith("of_"):
        from bot import orderflow
        if str(rule.get("kind") or "").startswith("of_fp_"):
            return orderflow.replay(rule, market, bars, use_footprint=True)
        return orderflow.replay(rule, market, bars)
    parsed = _ordered(bars)
    if parsed is None:
        return []
    o, h, l, c, t = parsed
    n = len(c)
    if n < 210:
        return []
    sides, atr = _chart_sides(rule, o, h, l, c)
    cfrac = spread_fraction(market)
    tf_ms = int(rule["tf"]) * 1000
    h0, h1 = rule["window"]
    rr = float(rule["rr"])
    out: list[dict[str, Any]] = []
    pos_until = -1
    for i in range(n - 1):
        s = int(sides[i])
        if s == 0:
            continue
        e = i + 1
        if e >= n or e <= pos_until:
            continue
        _mins, _date, entry_hour = _ny_mins_date(t[e])
        if not (int(h0) <= entry_hour < int(h1)):
            continue
        raw_o = float(o[e])
        A = float(atr[i])
        risk = float(rule["stop_atr"]) * A
        if not (math.isfinite(risk) and risk > 0) or raw_o <= 0:
            continue
        if risk < 8.0 * cfrac * raw_o:
            continue
        entry = raw_o
        stop = entry - s * risk
        tgt = entry + s * rr * risk
        last = min(n - 1, e + int(rule["max_hold"]) - 1)
        exit_i = last
        exit_px = float(c[last])
        reason = "time"
        for j in range(e, last + 1):
            if s > 0:
                if l[j] <= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] < stop else stop), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
            else:
                if h[j] >= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] > stop else stop), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
        r = (s * (exit_px - entry) - cfrac * entry) / risk
        out.append({"rule_id": rule["id"], "market": market, "bar_t": int(t[e]), "side": s,
                    "r": float(r), "reason": reason, "exit_t": int(t[exit_i])})
        pos_until = exit_i
    return out


# --------------------------------------------------------------- ATM rules ---
def _pivots(r0: int, e1: int, h: list[float], l: list[float]) -> tuple[list[int], list[int]]:
    lows: list[int] = []
    highs: list[int] = []
    for i in range(r0 + 1, e1 - 1):
        if l[i] < l[i - 1] and l[i] < l[i + 1]:
            lows.append(i)
        if h[i] > h[i - 1] and h[i] > h[i + 1]:
            highs.append(i)
    return lows, highs


def _atm_setups(rule: dict[str, Any], o: list[float], h: list[float], l: list[float],
                c: list[float], t: list[int], atr: list[float],
                *, allow_last_confirm: bool = False) -> list[dict[str, Any]]:
    """Causal ATM setups, same logic as the tested find_setups3 (sweep only)."""
    n = len(c)
    ny = [_ny_mins_date(x) for x in t]
    mins = [x[0] for x in ny]
    dates = [x[1] for x in ny]
    out: list[dict[str, Any]] = []
    bounds = [0] + [i for i in range(1, n) if dates[i] != dates[i - 1]] + [n]
    for b0, b1 in zip(bounds[:-1], bounds[1:]):
        if b1 - b0 < 6:
            continue
        for sk in rule["sessions"]:
            rs, re_, es, ee = SESSIONS[sk]
            r_idx = [i for i in range(b0, b1) if rs <= mins[i] < re_]
            e_idx = [i for i in range(b0, b1) if es <= mins[i] < ee]
            # Live evaluation only has bars up to now, so the entry window can
            # be short at its start. The full-day guard stays for the replay.
            min_e = 1 if allow_last_confirm else 3
            if len(r_idx) < 3 or len(e_idx) < min_e:
                continue
            atm_high = max(h[i] for i in r_idx)
            atm_low = min(l[i] for i in r_idx)
            if not (atm_high > atm_low):
                continue
            r0, e1 = int(r_idx[0]), int(e_idx[-1]) + 1
            piv_lows, piv_highs = _pivots(r0, e1, h, l)
            if not piv_lows and not piv_highs:
                continue
            win_last = int(e_idx[-1])
            day_last = int(b1 - 1)
            e0 = int(e_idx[0])
            sweep_bear = sweep_bull = None
            used_low: set[int] = set()
            used_high: set[int] = set()
            max_h = -1e18
            min_l = 1e18
            for k in e_idx:
                k = int(k)
                max_h = max(max_h, float(h[k]))
                min_l = min(min_l, float(l[k]))
                if rule.get("reject"):
                    if h[k] > atm_high and c[k] < atm_high and sweep_bear is None:
                        sweep_bear = k
                    if l[k] < atm_low and c[k] > atm_low and sweep_bull is None:
                        sweep_bull = k
                else:
                    if h[k] > atm_high and sweep_bear is None:
                        sweep_bear = k
                    if l[k] < atm_low and sweep_bull is None:
                        sweep_bull = k
                A = float(atr[k])
                if k + 1 >= b1:
                    if not (allow_last_confirm and k == n - 1 and (e1 - 1) >= e0):
                        continue
                if not (atm_low < c[k] < atm_high):
                    continue
                disp = float(rule.get("disp", 0.0) or 0.0)
                if disp > 0 and abs(float(c[k]) - float(o[k])) < disp * A:
                    continue
                ms = float(rule.get("min_sweep_atr", 0.0) or 0.0)
                deep_bear = max_h - atm_high >= ms * A
                deep_bull = atm_low - min_l >= ms * A
                mss = rule.get("mss", "latest")
                # bearish setup
                if sweep_bear is not None:
                    key = sweep_bear if mss == "presweep" else k
                    j = bisect.bisect_left(piv_lows, key) - 1
                    piv_low = piv_lows[j] if j >= 0 else None
                    if (sweep_bear <= k and deep_bear and piv_low is not None
                            and piv_low not in used_low and c[k] < l[piv_low]):
                        used_low.add(piv_low)
                        jh = bisect.bisect_left(piv_highs, k) - 1
                        out.append({
                            "side": -1, "session": sk, "day": int(dates[k]),
                            "confirm_i": k, "entry_i": k + 1, "atm_high": atm_high,
                            "atm_low": atm_low, "ext": max(h[e0:k + 1]),
                            "swing": float(h[piv_highs[jh]]) if jh >= 0 else None,
                            "mss_level": float(l[piv_low]), "atr": A,
                            "win_last": win_last, "day_last": day_last,
                        })
                # bullish setup
                if sweep_bull is not None:
                    key = sweep_bull if mss == "presweep" else k
                    j = bisect.bisect_left(piv_highs, key) - 1
                    piv_high = piv_highs[j] if j >= 0 else None
                    if (sweep_bull <= k and deep_bull and piv_high is not None
                            and piv_high not in used_high and c[k] > h[piv_high]):
                        used_high.add(piv_high)
                        jl = bisect.bisect_left(piv_lows, k) - 1
                        out.append({
                            "side": 1, "session": sk, "day": int(dates[k]),
                            "confirm_i": k, "entry_i": k + 1, "atm_high": atm_high,
                            "atm_low": atm_low, "ext": min(l[e0:k + 1]),
                            "swing": float(l[piv_lows[jl]]) if jl >= 0 else None,
                            "mss_level": float(h[piv_high]), "atr": A,
                            "win_last": win_last, "day_last": day_last,
                        })
    return out


def _first_filter(rule: dict[str, Any], seq: list[dict[str, Any]]) -> list[dict[str, Any]]:
    mode = rule.get("first", "none")
    if mode not in ("session", "day"):
        return list(seq)
    seen: set[Any] = set()
    keep: list[dict[str, Any]] = []
    for st in seq:
        key = ((st["day"], st["session"]) if mode == "session"
               else _trade_date(st["day"], st["session"]))
        if key in seen:
            continue
        seen.add(key)
        keep.append(st)
    return keep


def _atm_levels(rule: dict[str, Any], st: dict[str, Any], entry: float) -> tuple[float, float, float, float] | None:
    """(stop, risk, target, min_rr) for a setup at a given entry, or None."""
    s = int(st["side"])
    A = float(st["atr"])
    ref = st["ext"] if rule["stop"] == "extreme" else st["swing"]
    if ref is None:
        return None
    buf = float(rule["buf"])
    stop = float(ref) - buf * A if s > 0 else float(ref) + buf * A
    risk = (entry - stop) if s > 0 else (stop - entry)
    if not (risk > 0 and entry > 0 and risk <= float(rule.get("max_risk_atr", 99.0)) * A):
        return None
    if rule["target"] == "range":
        tgt = float(st["atm_high"]) if s > 0 else float(st["atm_low"])
        reward = (tgt - entry) if s > 0 else (entry - tgt)
        min_rr = float(rule.get("min_rr", 0.5))
        if reward <= 0 or reward < min_rr * risk:
            return None
        return float(stop), float(risk), float(tgt), min_rr
    tgt = entry + s * float(rule["rr"]) * risk
    return float(stop), float(risk), float(tgt), 0.0


def evaluate_atm(rule: str | dict[str, Any], market: str, bars: list[dict[str, Any]],
                 now: float | None = None) -> dict[str, Any] | None:
    """Live ATM signal whose confirming bar is the last completed 1m bar."""
    rule = RULE_BY_ID[rule] if isinstance(rule, str) else rule
    parsed = _ordered(bars)
    if parsed is None:
        return None
    o, h, l, c, t = parsed
    n = len(c)
    if n < 40:
        return None
    now_ms = (time.time() if now is None else float(now)) * 1000.0
    age = now_ms - (t[-1] + 60_000)
    if age < 0 or age > MAX_AGE_MS[60]:
        return None
    atr = _atr(h, l, c, 14)
    all_setups = _atm_setups(rule, o, h, l, c, t, atr, allow_last_confirm=True)
    last = [st for st in all_setups if st["confirm_i"] == n - 1]
    if not last:
        return None
    seq = _first_filter(rule, sorted(all_setups, key=lambda x: (x["entry_i"], x["side"])))
    kept = {(st["confirm_i"], st["side"]) for st in seq}
    close = float(c[-1])
    for st in last:
        if (st["confirm_i"], st["side"]) not in kept:
            continue
        levels = _atm_levels(rule, st, close)
        if levels is None:
            continue
        stop, risk, tgt, min_rr = levels
        return {
            "market": market, "side": int(st["side"]), "risk": float(risk),
            "rr": float(rule["rr"]) if rule["target"] == "rr" else float(min_rr),
            "label": label_for(rule, market), "tf": 60, "bar_t": int(t[-1]),
            "close": close, "stop_level": float(stop),
            "target_level": float(tgt) if rule["target"] == "range" else None,
            "rule_id": rule["id"], "atm_target": rule["target"],
        }
    return None


def replay_atm(rule: dict[str, Any], market: str, bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Backtest one ATM rule on fetched 1m bars (cash model: spread-only cost)."""
    parsed = _ordered(bars)
    if parsed is None:
        return []
    o, h, l, c, t = parsed
    n = len(c)
    if n < 40:
        return []
    atr = _atr(h, l, c, 14)
    seq = _first_filter(rule, sorted(_atm_setups(rule, o, h, l, c, t, atr),
                                     key=lambda x: (x["entry_i"], x["side"])))
    cfrac = spread_fraction(market)
    out: list[dict[str, Any]] = []
    pos_until = -1
    for st in seq:
        e = int(st["entry_i"])
        s = int(st["side"])
        if e >= n or e <= pos_until:
            continue
        entry = float(o[e])
        levels = _atm_levels(rule, st, entry)
        if levels is None:
            continue
        stop, risk, tgt, _min_rr = levels
        if risk < float(rule.get("min_rc", 8.0)) * cfrac * entry:
            continue
        xmax = min(n - 1, max(e, int(st["day_last"])))
        exit_i = xmax
        exit_px = float(c[xmax])
        reason = "time"
        be_done = False
        be = float(rule.get("be", 0.0) or 0.0)
        for j in range(e, xmax + 1):
            if s < 0:
                if h[j] >= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] > stop else stop), "stop"
                    break
                if l[j] <= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
                if be > 0 and not be_done and l[j] <= entry - be * risk:
                    stop = entry
                    be_done = True
            else:
                if l[j] <= stop:
                    exit_i, exit_px, reason = j, (o[j] if o[j] < stop else stop), "stop"
                    break
                if h[j] >= tgt:
                    exit_i, exit_px, reason = j, tgt, "target"
                    break
                if be > 0 and not be_done and h[j] >= entry + be * risk:
                    stop = entry
                    be_done = True
        r = (s * (exit_px - entry) - cfrac * entry) / risk
        out.append({"rule_id": rule["id"], "market": market, "bar_t": int(t[e]), "side": s,
                    "r": float(r), "reason": reason, "exit_t": int(t[exit_i])})
        pos_until = exit_i
    return out


# -------------------------------------------------------------- state/guard ---
_STATE: dict[str, Any] | None = None
_SEEN: dict[str, float] | None = None
_CHECKED: dict[tuple[str, ...], int] = {}
_MEM = {"last_revalidate": 0.0}

REVALIDATE_SECONDS = 1800.0
GUARD_LIVE_N = 15
GUARD_LIVE_SUM = -4.0
GUARD_REPLAY_N = 10
GUARD_REPLAY_SUM = -4.0
RECENT_N = 20              # recent fresh replay trades used for guard + ranking
RETURN_MIN_N = 5           # recent replay trades needed to bring a paused rule back
_LIVE_KEEP = 40
_REPLAY_KEEP = 60
_RULE_ORDER = {r["id"]: i for i, r in enumerate(RULES)}


def _base_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    return p.parent if p.suffix else p


def _state_path() -> Path:
    return _base_dir() / "chart_rules_state.json"


def _seen_path() -> Path:
    return _base_dir() / "chart_rules_seen.json"


def _load_state() -> dict[str, Any]:
    global _STATE
    if _STATE is not None:
        return _STATE
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
        _STATE = raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - missing/bad state must not stop trading
        _STATE = {}
    _STATE.setdefault("users", {})
    _STATE.setdefault("last_revalidate", 0.0)
    return _STATE


def _save_state() -> None:
    if _STATE is None:
        return
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(_STATE, indent=1, default=str), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        log.debug("chart rules state save failed", exc_info=True)


def reset_memory() -> None:
    """Tests only: forget cached state, seen bars and replay timestamps."""
    global _STATE, _SEEN
    _STATE = None
    _SEEN = None
    _CHECKED.clear()
    _MEM["last_revalidate"] = 0.0


def _load_seen() -> dict[str, float]:
    global _SEEN
    if _SEEN is not None:
        return _SEEN
    try:
        raw = json.loads(_seen_path().read_text(encoding="utf-8"))
        _SEEN = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        _SEEN = {}
    return _SEEN


def _save_seen() -> None:
    if _SEEN is None:
        return
    try:
        path = _seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 14 * 86400
        keep = {k: v for k, v in _SEEN.items() if v >= cutoff}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(list(keep.items())[-1500:])), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        log.debug("chart rules seen save failed", exc_info=True)


def _user_state(uid: Any) -> dict[str, Any]:
    users = _load_state().setdefault("users", {})
    u = users.setdefault(str(uid), {})
    u.setdefault("rules", {})
    u.setdefault("log", [])
    return u


def _rule_state(uid: Any, rule_id: str) -> dict[str, Any]:
    u = _user_state(uid)
    rs = u["rules"].setdefault(rule_id, {})
    rs.setdefault("live", [])
    rs.setdefault("replay", {})
    rs.setdefault("paused", False)
    rs.setdefault("pause_reason", "")
    rs.setdefault("paused_at", 0.0)
    rs.setdefault("resumed_at", 0.0)
    return rs


def paused_reason(uid: Any, label: str) -> str:
    """Guard rails are off: no rule is ever paused or blocked by results."""
    return ""


def _recent_sum(rows: list[dict[str, Any]], n: int) -> tuple[int, float]:
    tail = rows[-n:]
    return len(tail), float(sum(float(x.get("r", 0.0)) for x in tail))


def note_trade(uid: Any, label: str, *, symbol: str = "", net: float = 0.0,
               risk_money: float = 0.0, mode: str = "", now: float | None = None) -> None:
    """Log one closed live/demo/paper trade for its rule (no pause guard)."""
    rule = rule_for_label(label)
    if rule is None:
        return
    try:
        r = float(net) / float(risk_money) if risk_money and risk_money > 0 else 0.0
    except (TypeError, ValueError):
        return
    if not math.isfinite(r):
        return
    now = time.time() if now is None else float(now)
    rs = _rule_state(uid, rule["id"])
    rs["live"] = (list(rs.get("live") or []) + [{"t": now, "r": round(r, 4), "symbol": symbol,
                                                  "mode": mode}])[-_LIVE_KEEP:]
    rs["stats"] = _summ(rs["live"])
    _save_state()


def _summ(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rs = [float(x.get("r", 0.0)) for x in rows]
    n = len(rs)
    gw = sum(r for r in rs if r > 0)
    gl = -sum(r for r in rs if r < 0)
    return {"n": n, "sum_r": round(sum(rs), 3), "exp_r": round(sum(rs) / n, 4) if n else 0.0,
            "pf": round(gw / gl, 3) if gl > 0 else (99.0 if gw > 0 else 0.0),
            "wr": round(100.0 * sum(1 for r in rs if r > 0) / n, 1) if n else 0.0}


def _pause(uid: Any, rule: dict[str, Any], reason: str, now: float, *, by: str) -> None:
    rs = _rule_state(uid, rule["id"])
    already = bool(rs.get("paused"))
    rs["paused"] = True
    rs["pause_reason"] = reason
    rs["paused_at"] = now
    rs["paused_by"] = by
    if not already:
        u = _user_state(uid)
        u["log"] = (list(u.get("log") or []) + [{
            "t": int(now), "rule": rule["id"], "action": "pause", "by": by, "reason": reason}])[-60:]
        log.info("chart rule paused: %s (%s)", rule["id"], reason)


def _resume(uid: Any, rule: dict[str, Any], reason: str, now: float, *, by: str) -> None:
    rs = _rule_state(uid, rule["id"])
    was = bool(rs.get("paused"))
    rs["paused"] = False
    rs["pause_reason"] = ""
    rs["resumed_at"] = now
    if was:
        u = _user_state(uid)
        u["log"] = (list(u.get("log") or []) + [{
            "t": int(now), "rule": rule["id"], "action": "resume", "by": by, "reason": reason}])[-60:]
        log.info("chart rule resumed: %s (%s)", rule["id"], reason)


def _bar_t(key: Any) -> int:
    """Bar time (ms) from a replay key 'MARKET|bar_t'; 0 when unknown."""
    try:
        return int(str(key).rsplit("|", 1)[-1])
    except Exception:  # noqa: BLE001
        return 0


def _replay_rows(parts: dict[str, float]) -> list[dict[str, Any]]:
    """Replay trades in entry-bar time order (newest last)."""
    try:
        items = sorted(parts.items(), key=lambda kv: (_bar_t(kv[0]), str(kv[0])))
        return [{"k": k, "r": float(v)} for k, v in items]
    except Exception:  # noqa: BLE001
        return []


def recent_expectancy(uid: Any, rule_id: str) -> float:
    """Average R of this rule's last RECENT_N fresh replay trades (0.0 when few)."""
    try:
        rs = _rule_state(uid, rule_id)
        st = _summ(_replay_rows(rs.get("replay") or {})[-RECENT_N:])
        if int(st.get("n") or 0) < RETURN_MIN_N:
            return 0.0
        return float(st.get("exp_r") or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def _apply_replay_guard(uid: Any, rule: dict[str, Any], rs: dict[str, Any], now: float) -> None:
    """Guard rails are off: only refresh the replay stats used for ranking."""
    rows = _replay_rows(rs.get("replay") or {})
    rs["replay_stats"] = _summ(rows[-RECENT_N:]) if rows else _summ([])


def revalidate(uid: Any, *, fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
               bot: Any = None, now: float | None = None,
               limit_chart: int = 1200, limit_atm: int = 1000) -> dict[str, Any]:
    """Replay every rule on the latest real bars and refresh its stats."""
    now = time.time() if now is None else float(now)
    if fetch is None and bot is not None:
        fetch = broker_fetch(bot, uid)
    out: dict[str, Any] = {"trades": 0, "paused": [], "resumed": [], "errors": 0}
    # One broker read per (market, interval, limit) per review. Six chart rules
    # share the same 14 market/timeframe series; the flow rules reuse the NAS100
    # series. This cuts broker history calls by about three times, which keeps
    # the review under the broker rate limit.
    got: dict[tuple[str, str, int], list[dict[str, Any]] | None] = {}

    def _load_bars(market: str, interval: str, limit: int) -> list[dict[str, Any]] | None:
        ck = (str(market), str(interval), int(limit))
        if ck in got:
            return got[ck]
        for attempt in (0, 1):
            try:
                if fetch is not None:
                    bars = fetch(market, interval, limit)
                else:
                    bars = tradingview.history_bars(market, interval, limit)
                got[ck] = bars or []
                return got[ck]
            except Exception as exc:  # noqa: BLE001
                low = str(exc).lower()
                rate = any(k in low for k in ("rate limit", "1015", "429", "too many"))
                if attempt == 0 and rate:
                    wait = float(getattr(exc, "retry_after", 0.0) or 0.0) or 1.5
                    time.sleep(min(max(wait, 0.5), 4.0))
                    continue
                got[ck] = None
                raise
        return None

    rate_blocked = False
    for rule in RULES:
        if rate_blocked:
            break
        rs = _rule_state(uid, rule["id"])
        parts: dict[str, float] = dict(rs.get("replay") or {})
        markets = (rule["market"],) if rule.get("market") else tuple(rule.get("markets") or MARKETS)
        for market in markets:
            try:
                bars = _load_bars(market, INTERVAL[rule["timeframe"]],
                                  limit_atm if rule["kind"] == "atm" else limit_chart)
            except Exception as exc:  # noqa: BLE001 - one data error must not stop the review
                out["errors"] += 1
                low = str(exc).lower()
                if any(k in low for k in ("rate limit", "1015", "429", "too many", "cooling down")):
                    # Stop the whole review during a broker cooldown instead of
                    # cycling through every rule and extending the block.
                    rate_blocked = True
                    break
                continue
            if not bars:
                continue
            t_end = max(int(float(b.get("t", 0))) for b in bars)
            tr = (replay_atm(rule, market, bars) if rule["kind"] == "atm"
                  else replay_chart(rule, market, bars))
            for x in tr:
                # A trade whose only exit is the close of the last fetched bar
                # may still be open in the live market: do not count it yet.
                if x.get("reason") == "time" and int(x.get("exit_t") or 0) >= t_end:
                    continue
                parts[f"{market}|{x['bar_t']}"] = round(float(x["r"]), 4)
                out["trades"] += 1
        if len(parts) > _REPLAY_KEEP:
            newest = sorted(parts.items(), key=lambda kv: (_bar_t(kv[0]), str(kv[0])))[-_REPLAY_KEEP:]
            parts = dict(newest)
        rs["replay"] = parts
        was_paused = bool(rs.get("paused"))
        _apply_replay_guard(uid, rule, rs, now)
        if rs.get("paused") and not was_paused:
            out["paused"].append(rule["id"])
        if was_paused and not rs.get("paused"):
            out["resumed"].append(rule["id"])
    state = _load_state()
    state["last_revalidate"] = now
    state["last_revalidate_errors"] = int(out["errors"])
    state["last_revalidate_trades"] = int(out["trades"])
    try:
        from bot import footprint
        state["footprint"] = footprint.feed_status()
    except Exception:  # noqa: BLE001 - status only
        pass
    try:
        from bot import poc_watch
        state["poc_watch"] = poc_watch.status(now=now)
    except Exception:  # noqa: BLE001 - status only
        pass
    _MEM["last_revalidate"] = now
    _user_state(uid)["last_revalidate"] = now
    _save_state()
    out["states"] = rule_report(uid)
    return out


def maybe_revalidate(uid: Any, *, fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
                     bot: Any = None, now: float | None = None, force: bool = False,
                     interval: float = REVALIDATE_SECONDS) -> dict[str, Any] | None:
    """Run revalidate at most once per interval for this user."""
    now = time.time() if now is None else float(now)
    u = _user_state(uid)
    last = max(float(u.get("last_revalidate") or 0.0), float(_MEM.get("last_revalidate") or 0.0))
    if not force and now - last < interval:
        return None
    return revalidate(uid, fetch=fetch, bot=bot, now=now)


def rule_report(uid: Any, fresh: bool = False) -> list[dict[str, Any]]:
    """One row per active rule with live/replay stats and guard state (for the app).

    fresh=True re-reads the state file, so a web process sees the latest guard
    decisions written by the trading process.
    """
    global _STATE
    if fresh:
        _STATE = None
    rows: list[dict[str, Any]] = []
    scores: list[float] = []
    for rule in RULES:
        rs = _rule_state(uid, rule["id"])
        live = _summ(list(rs.get("live") or []))
        replay = _replay_rows(rs.get("replay") or {})[-RECENT_N:]
        recent = _summ(replay)
        scores.append(float(recent.get("exp_r") or 0.0) if int(recent.get("n") or 0) >= RETURN_MIN_N else 0.0)
        rows.append({
            "id": rule["id"], "prefix": rule["prefix"], "setup": rule["setup"],
            "market": rule.get("market") or (",".join(rule["markets"]) if rule.get("markets") else "all"),
            "timeframe": rule["timeframe"],
            "label_rule": rule["setup"], "window": list(rule["window"]) if rule.get("window") else None,
            "sessions": list(rule["sessions"]) if rule.get("sessions") else None,
            "stop_atr": rule.get("stop_atr"), "rr": rule.get("rr"),
            "hold_hours": rule.get("hold_hours"), "be": rule.get("be", 0.0),
            "paused": False, "pause_reason": "",
            "paused_by": "", "resumed_at": rs.get("resumed_at") or 0.0,
            "live": live, "replay": recent, "replay_n": len(rs.get("replay") or {}),
            "rank": 0,
        })
    order = sorted(range(len(rows)), key=lambda i: (-scores[i], i))
    for pos, i in enumerate(order, 1):
        rows[i]["rank"] = pos
    return rows


# -------------------------------------------------------------------- poll ---
def _age_ms(now: float, tf_ms: int) -> float:
    return (float(now) * 1000.0) % tf_ms


def _footprint_ready(market: str, tf_seconds: int, t_ms: int) -> bool:
    """True when the footprint bar this signal bar needs is already stored."""
    try:
        from bot import footprint
        return bool(footprint.has_bar(market, tf_seconds, t_ms))
    except Exception:  # noqa: BLE001 - missing state must not stop other rules
        return False


def _chart_due(rule: dict[str, Any], now: float) -> bool:
    tf_ms = int(rule["tf"]) * 1000
    if _age_ms(now, tf_ms) > MAX_AGE_MS[int(rule["tf"])]:
        return False
    _mins, _date, hour = _ny_mins_date(now * 1000.0)
    h0, h1 = rule["window"]
    return int(h0) <= hour < int(h1)


def _atm_due(rule: dict[str, Any], now: float) -> bool:
    if _age_ms(now, 60_000) > MAX_AGE_MS[60]:
        return False
    mins, _date, _hour = _ny_mins_date(now * 1000.0)
    for sk in rule["sessions"]:
        _rs, _re, es, ee = SESSIONS[sk]
        if es <= mins <= ee:
            return True
    return False


def _broker_fetch(sc: Any) -> Callable[[str, str, int], list[dict[str, Any]]]:
    """Bar fetch from the active broker client (the feed behind its chart)."""
    def fetch(market: str, interval: str, limit: int) -> list[dict[str, Any]]:
        client = getattr(sc, "_client", None)
        getter = getattr(client, "get_candles", None) if client is not None else None
        if not callable(getter):
            raise RuntimeError("broker candles are not available")
        symbol = market
        resolver = getattr(sc, "resolve_market", None)
        if callable(resolver):
            symbol = resolver(market) or market
        return getter(symbol, interval, int(limit)) or []
    return fetch


def broker_fetch(bot: Any, uid: Any) -> Callable[[str, str, int], list[dict[str, Any]]]:
    """Broker bar fetch bound to the user's running AllOut scanner."""
    def fetch(market: str, interval: str, limit: int) -> list[dict[str, Any]]:
        sc = None
        try:
            if bot is not None and uid is not None:
                sc = bot._manager.allout_scanner(int(uid))
        except Exception:  # noqa: BLE001
            sc = None
        if sc is None:
            raise RuntimeError("the trading scanner is not running")
        return _broker_fetch(sc)(market, interval, limit)
    return fetch


def scanner_allows(sc: Any, rule: dict[str, Any], market: str, tf: int) -> bool:
    """True only when this rule matches the running AllOut selections.

    Markets, timeframes and (when the user picked setups) the picked setup
    names are honored. Lightweight test scanners without these fields allow
    every rule, as before.
    """
    markets = getattr(sc, "markets", None)
    if isinstance(markets, dict) and markets and market not in markets:
        return False
    tfs = set()
    for raw in getattr(sc, "tfs", None) or []:
        try:
            tfs.add(int(raw))
        except (TypeError, ValueError):
            pass
    if tfs and int(tf) not in tfs:
        return False
    if getattr(sc, "_picks", False):
        picks = {str(m).strip().lower() for m in (getattr(sc, "modes", ()) or ()) if str(m).strip()}
        if picks:
            names = {str(rule.get("setup") or "").lower(), str(rule.get("id") or "").lower()}
            if not (picks & names):
                return False
    return True


def poll(bot: Any, uid: int, *, fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
         now: float | None = None, pairs: tuple[tuple[str, str, int], ...] | None = None) -> list[str]:
    """Scan the active rules near each bar close and queue new signals once per bar."""
    if bot is None or uid is None:
        return []
    try:
        sc = bot._manager.allout_scanner(int(uid))
    except Exception:  # noqa: BLE001
        return []
    if sc is None or not getattr(sc, "running", False):
        return []
    try:
        from bot import footprint
        footprint.ensure_feed()          # starts once for the best available footprint source
    except Exception:  # noqa: BLE001 - footprint feed must never stop a scan
        pass
    direct_fetch = fetch
    if direct_fetch is None:
        direct_fetch = _broker_fetch(sc)   # broker bars first; public only during cooldown

    def _limited() -> bool:
        try:
            from bot.brokers import _tl_cooldown_remaining
            if _tl_cooldown_remaining() > 0:
                return True
        except Exception:  # noqa: BLE001 - gate helper is optional in tests
            pass
        checker = getattr(sc, "_rate_limited", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:  # noqa: BLE001
                return False
        return False

    def fetch(market: str, interval: str, limit: int) -> list[dict[str, Any]]:
        if _limited():
            return tradingview.history_bars(market, interval, limit)
        try:
            return direct_fetch(market, interval, limit)
        except Exception as exc:  # noqa: BLE001
            low = str(exc).lower()
            if any(k in low for k in ("rate limit", "1015", "429", "too many", "cooling down")):
                log.debug("broker bars rate-limited for %s %s; using public bars", market, interval)
                return tradingview.history_bars(market, interval, limit)
            raise

    now = time.time() if now is None else float(now)
    seen = _load_seen()
    queued: list[str] = []
    blocked = set(getattr(sc, "positions", {}) or {})
    try:
        for item in getattr(sc, "chart_queue", ()) or ():
            if item:
                blocked.add(str(item[0]))
    except Exception:  # noqa: BLE001
        pass
    taken_now: set[str] = set()
    wanted = None
    if pairs is not None:
        wanted = {(m, s, int(t)) for m, s, t in pairs}
    only_tags = os.getenv("CHART_RULES_ONLY", "").strip().upper()
    only = {x.strip() for x in only_tags.split(",") if x.strip()} if only_tags else None

    def _queue(rule: dict[str, Any], market: str, sig: dict[str, Any]) -> None:
        nonlocal queued
        tf = int(sig["tf"])
        key = f"{rule['prefix']}|{market}|{rule['setup']}|{sig['bar_t']}"
        if key in seen:
            return
        taken_now.add(market)
        why = ""
        try:
            try:
                why = sc.request_chart_entry(
                    market, sig["side"], sig["risk"], sig["rr"], label=sig["label"], tf=tf,
                    ref_price=sig["close"], stop_level=sig.get("stop_level"),
                    target_level=sig.get("target_level"))
            except TypeError:  # lightweight test/custom scanner without target_level
                why = sc.request_chart_entry(
                    market, sig["side"], sig["risk"], sig["rr"], label=sig["label"], tf=tf,
                    ref_price=sig["close"], stop_level=sig.get("stop_level"))
        except Exception as exc:  # noqa: BLE001
            log.debug("chart rule queue failed for %s (%s)", market, type(exc).__name__)
            return
        seen[key] = now
        _save_seen()
        if why:
            log.debug("chart rule skipped %s: %s", market, why)
            return
        queued.append(sig["label"])
        log.info("chart rule queued: %s side=%+d risk=%.6g rr=%.2f",
                 sig["label"], sig["side"], sig["risk"], sig["rr"])

    # Most profitable first: the rule with the best recent fresh-replay
    # expectancy gets the market when two active rules signal the same bar.
    ranked = sorted(RULES, key=lambda r: (-recent_expectancy(uid, r["id"]), _RULE_ORDER.get(r["id"], 0)))
    for rule in ranked:
        if only is not None and rule["id"] not in only and rule["setup"].upper() not in only:
            continue
        if rule["kind"] == "atm":
            market = rule["market"]
            if not scanner_allows(sc, rule, market, int(rule["tf"])):
                continue
            if wanted is not None and (market, rule["setup"], 60) not in wanted:
                continue
            if not _atm_due(rule, now) or market in blocked or market in taken_now:
                continue
            expected = int((now * 1000.0) // 60_000 * 60_000) - 60_000
            ck = ("atm", rule["id"], market)
            if _CHECKED.get(ck) == expected:
                continue
            try:
                bars = fetch(market, "1", 1000)
            except Exception as exc:  # noqa: BLE001
                log.debug("atm rule bars failed for %s (%s)", market, type(exc).__name__)
                continue
            if not bars:
                continue
            try:
                _CHECKED[ck] = int(float(sorted(bars, key=lambda b: float(b["t"]))[-1]["t"]))
            except Exception:  # noqa: BLE001
                pass
            sig = evaluate_atm(rule, market, bars, now=now)
            if sig is not None:
                _queue(rule, market, sig)
            continue
        if not _chart_due(rule, now):
            continue
        tfs = int(rule["tf"])
        tf_ms = tfs * 1000
        expected = int((now * 1000.0) // tf_ms * tf_ms) - tf_ms
        fp_rule = str(rule.get("kind") or "").startswith("of_fp_")
        fp_lag = int(rule.get("fp_lag", 0) or 0) if fp_rule else 0
        for market in (rule.get("markets") or MARKETS):
            if not scanner_allows(sc, rule, market, tfs):
                continue
            if wanted is not None and (market, rule["setup"], tfs) not in wanted:
                continue
            if market in blocked or market in taken_now:
                continue
            ck = ("chart", rule["id"], market)
            if _CHECKED.get(ck) == expected:
                continue
            # Wait for the exact footprint bar this rule reads. The poll retries
            # on the next pass when the free feed writes it a few seconds late.
            if fp_rule and not _footprint_ready(market, tfs, expected - fp_lag * tf_ms):
                continue
            try:
                bars = fetch(market, INTERVAL[rule["timeframe"]], 1200)
            except Exception as exc:  # noqa: BLE001
                log.debug("chart rule bars failed for %s %s (%s)", market, rule["timeframe"], type(exc).__name__)
                continue
            if not bars:
                continue
            try:
                _CHECKED[ck] = int(float(sorted(bars, key=lambda b: float(b["t"]))[-1]["t"]))
            except Exception:  # noqa: BLE001
                pass
            sig = evaluate_chart(rule, market, bars, now=now)
            if sig is None:
                continue
            if str(rule.get("entry_mode") or "") == "poc_touch":
                key = f"{rule['prefix']}|{market}|{rule['setup']}|{sig['bar_t']}"
                if key in seen:
                    continue
                try:
                    from bot import poc_watch
                    armed = poc_watch.arm(
                        market, rule_id=rule["id"], label=sig["label"], side=sig["side"],
                        level=float(sig.get("poc_level") or 0.0), risk=float(sig["risk"]),
                        rr=float(sig["rr"]), tf=tfs, bar_t=int(sig["bar_t"]),
                        touch_bars=int(sig.get("touch_bars") or 2), uid=uid, now=now)
                except Exception as exc:  # noqa: BLE001
                    log.debug("poc arm failed for %s (%s)", market, type(exc).__name__)
                    continue
                if not armed:
                    continue
                seen[key] = now
                _save_seen()
                log.info("poc watch armed: %s side=%+d level=%.6g touch_bars=%d",
                         sig["label"], int(sig["side"]), float(sig.get("poc_level") or 0.0),
                         int(sig.get("touch_bars") or 2))
                continue
            _queue(rule, market, sig)
    return queued

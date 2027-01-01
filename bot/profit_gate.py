"""Only setups proven profitable on real history may take AllOut entries.

Every pair below was replayed with bot.live_validation.replay_cell (real
signals, next-bar entry, costs, stops/targets/trailing) on cached real bars on
2026-12-30 and was positive overall, in the older part of the sample and in its
recent third:

  5m  asia_range_sweep    EURUSD  n=24  exp +0.30R  PF 2.06  old +0.27 rec +0.35
  15m rsi2_15m_pullback   NAS100  n=22  exp +0.28R  PF 1.83  old +0.26 rec +0.32
  1d  turn_of_month       EURUSD  n=23  exp +0.35R  PF 1.65  old +0.48 rec +0.05
  1d  turn_of_month       BTCUSD  n=9   exp +1.17R  PF 4.39  old +2.47 rec +0.13
  1d  turn_of_month       ETHUSD  n=9   exp +0.51R  PF 2.51  old +1.08 rec +0.06
  1d  turn_of_month       US30    n=30  exp +0.16R  PF 1.34  old +0.17 rec +0.15

All other requested setup/market pairs failed: volume_breakout_15m was
negative on all 10 markets, supertrend_ema200 had no market positive in both
halves, the 5m/15m opening-range and pre-NY modes had no usable positive
sample, and asia_range_sweep / rsi2_15m_pullback only passed on the markets
above. A live replay cell, when present, must also be non-losing; that veto
is applied in AllOutScanner._replay_gate so a pair pauses as soon as its
current real-bar replay turns negative.
"""
from __future__ import annotations

from typing import Any

# mode -> market -> allowed timeframe seconds
PROFITABLE: dict[str, dict[str, tuple[int, ...]]] = {
    "asia_range_sweep": {"EURUSD": (300,)},
    "rsi2_15m_pullback": {"NAS100": (900,)},
    "turn_of_month": {
        "EURUSD": (86400,),
        "BTCUSD": (86400,),
        "ETHUSD": (86400,),
        "US30": (86400,),
    },
}


# Broker tickers for the same instrument (TradeLocker uses US100 for NAS100,
# US30 aliases, crypto pairs with USDT, and broker-specific suffixes like
# .cash/.ecn/.pro). The gate always checks the canonical market name.
_MARKET_ALIASES = {
    "US100": "NAS100", "USTEC": "NAS100", "NDX100": "NAS100",
    "DJ30": "US30", "WS30": "US30", "DOW30": "US30",
    "US500": "SPX500", "SP500": "SPX500",
    "BTCUSDT": "BTCUSD", "BTC/USD": "BTCUSD", "XBTUSD": "BTCUSD",
    "ETHUSDT": "ETHUSD", "ETH/USD": "ETHUSD",
}


def canonical_symbol(symbol: str) -> str:
    """Map a broker's ticker spelling to the canonical AllOut market name."""
    sym = str(symbol or "").strip().upper()
    if "." in sym:
        sym = sym.split(".", 1)[0]
    if "/" in sym:
        sym = sym.replace("/", "")
    return _MARKET_ALIASES.get(sym, sym)


def allowed(symbol: str, mode: str, tf: int) -> bool:
    """True only for a (mode, market, timeframe) with a verified positive backtest."""
    sym = canonical_symbol(symbol)
    tfs = (PROFITABLE.get(str(mode or "")) or {}).get(sym) or ()
    return int(tf or 0) in tfs


STRATEGY_PREFIXES = ("proven ", "ltf ", "pa ", "poi ", "chart ", "atm ")


def _strategy_pairs(prefix: str) -> list[tuple[str, str, int]]:
    """(market, setup, tf seconds) from each validated strategy module."""
    try:
        if prefix in ("chart ", "atm "):
            from bot import chart_rules as mod
            if prefix == "chart ":
                pairs = tuple(mod.CHART_PAIRS) + tuple(getattr(mod, "FLOW_PAIRS", ()))
            else:
                pairs = mod.ATM_PAIRS
            return [(m, s, int(t)) for m, s, t in pairs]
        if prefix == "proven ":
            from bot import proven as mod
            return [(m, s, int(mod.TF_SECONDS[t])) for m, s, t, _rr in mod.PAIRS]
        if prefix == "ltf ":
            from bot import lowtf as mod
            return [(m, s, int(mod.TF_SECONDS[t])) for m, s, t in mod.PAIRS]
        if prefix == "pa ":
            from bot import pa_zones as mod
            return [(m, s, int(mod.TF_SECONDS[t])) for m, s, t in mod.PAIRS]
        if prefix == "poi ":
            from bot import poi_limit as mod
            return [(m, s, int(mod.TF_SECONDS[t])) for m, s, t in mod.PAIRS]
    except Exception:  # noqa: BLE001 - a broken registry must block, not allow
        return []
    return []


def chart_strategy_reason(symbol: str, label: str, tf: int) -> str:
    """Block an automatic strategy label that is not a validated profitable pair.

    Labels from proven/ltf/pa/poi are automatic entries. They may trade only
    when the exact market, setup and timeframe sit in that module's validated
    PAIRS list. Manual, non-prefixed chart labels return '' (handled elsewhere).
    """
    lab = str(label or "")
    prefix = next((p for p in STRATEGY_PREFIXES if lab.startswith(p)), "")
    if not prefix:
        return ""
    parts = lab.split()
    if len(parts) < 4:
        return f"{lab}: strategy label is incomplete; entry skipped."
    market = canonical_symbol(parts[1])
    setup = parts[2]
    want = (market, setup, int(tf or 0))
    pairs = [(canonical_symbol(m), s, t) for m, s, t in _strategy_pairs(prefix)]
    if want in pairs:
        return ""
    return f"{market} {setup}: not on the profitable list; entry skipped."


def block_reason(symbol: str, mode: str, tf: int) -> str:
    """Empty when the setup may trade; otherwise the plain-English skip reason."""
    if allowed(symbol, mode, tf):
        return ""
    sym = canonical_symbol(symbol)
    if str(mode or "") not in PROFITABLE:
        return f"{mode}: setup is not on the profitable list; entry skipped."
    return f"{sym} {mode}: no positive backtest on this market; entry skipped."


def live_cell_reason(symbol: str, mode: str, cell: Any) -> str:
    """Empty when the current live replay cell is missing or profitable."""
    if not isinstance(cell, dict):
        return ""
    try:
        n = int(cell.get("n") or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return ""
    try:
        exp_r = float(cell.get("exp_r") or 0.0)
        recent = float(cell.get("recent_exp_r") or 0.0)
    except (TypeError, ValueError):
        return ""
    if exp_r <= 0.0:
        return (f"{symbol} {mode}: latest replay loses {exp_r:+.2f}R over {n} trades; "
                "entry skipped until it turns positive.")
    if recent < 0.0:
        return (f"{symbol} {mode}: latest replay turns negative ({recent:+.2f}R recent) "
                f"over {n} trades; entry skipped until it turns positive.")
    return ""

"""Automatic key-level feed: GEX walls, gamma flip and IV expected-move walls.

Free data sources (no API key):
  * Deribit public API  -> BTC / ETH options          (crypto)
  * Cboe delayed quotes -> SPX / NDX / RUT options    (ES/MES, NQ/MNQ, RTY/M2K
                                                       and the CFD equivalents)

How the levels are derived (standard "dealer long calls / short puts" model):
  GEX(strike) = gamma * open_interest * multiplier * spot^2 * 0.01
  call wall   = strike at/above spot with the largest call GEX
  put wall    = strike at/below spot with the largest put GEX
  gamma flip  = spot level where total net GEX crosses zero (re-priced with
                Black-Scholes over a +/-8% price grid)
  IV walls    = anchor +/- anchor * ATM_IV * sqrt(1 day / days_per_year)

Everything is shifted into the *traded instrument's* price space (futures
basis / CFD offset) using the live traded price, so the levels line up with the
chart the bot actually trades.

Caveats (read these): GEX needs an assumption about dealer positioning that is
never directly observable; Cboe/Deribit data is delayed or end-of-day open
interest; and these free endpoints are undocumented/observed surfaces that can
change without notice. Treat the output as a good estimate, not ground truth.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

import requests

# Modes that read user/auto key levels. Any ONE of the listed levels being set
# is enough for the mode to be able to trade. (Single source of truth - the
# Telegram layer and the brain both import this.)
MODE_REQUIRED_LEVELS: dict[str, tuple[str, ...]] = {
    "call_wall_rejection": ("gex_call_wall",),
    "put_wall_bounce": ("gex_put_wall",),
    "gex_wall_breakout": ("gex_call_wall", "gex_put_wall"),
    "gamma_flip_regime": ("gex_flip",),
    "iv_wall_fade": ("iv_upper", "iv_lower"),
    "confluence_master": ("gex_call_wall", "gex_put_wall", "iv_upper", "iv_lower"),
}

_UA = {"User-Agent": "Mozilla/5.0 (compatible; TradingBot-LevelFeed/1.0)"}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    )
}


class LevelError(RuntimeError):
    """Level feed failed (bad data, unsupported symbol, network...)."""


class NeedPrice(LevelError):
    """The symbol trades at a futures/CFD offset and no live price was available."""


@dataclass
class OptionRow:
    kind: str          # "C" or "P"
    strike: float
    expiry_ts: float   # epoch seconds
    iv: float          # decimal, e.g. 0.18
    oi: float          # open interest in contracts


@dataclass(frozen=True)
class SourceSpec:
    kind: str          # "deribit" | "cboe"
    code: str          # currency (BTC/ETH) or Cboe ticker (_SPX ...)
    label: str
    needs_basis: bool  # True when the traded price is offset from the underlying
    days_per_year: float
    multiplier: float


@dataclass
class LevelSnapshot:
    source: str
    underlying_spot: float
    shift: float
    call_wall: float | None
    put_wall: float | None
    gamma_flip: float | None
    iv_upper: float | None
    iv_lower: float | None
    net_gex: float                 # USD per 1% move, at spot
    atm_iv: float                  # decimal
    expected_move: float           # price units, 1 trading day
    anchor: float                  # price the IV walls are centred on (traded space)
    expiry_used: str
    fetched_at: float
    top_call_strikes: list[float] = field(default_factory=list)
    top_put_strikes: list[float] = field(default_factory=list)
    basis_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def regime(self) -> str:
        return "positive" if self.net_gex >= 0 else "negative"


# --------------------------------------------------------------- symbols ---

_INSTRUMENT_KEY_TO_CODE = {
    "btcusdt": ("deribit", "BTC"),
    "ethusdt": ("deribit", "ETH"),
    "mes": ("cboe", "_SPX"),
    "es": ("cboe", "_SPX"),
    "spx500": ("cboe", "_SPX"),
    "mnq": ("cboe", "_NDX"),
    "nq": ("cboe", "_NDX"),
    "nas100": ("cboe", "_NDX"),
}
_FUTURES_RE = re.compile(r"^(MES|ES|MNQ|NQ|M2K|RTY)([FGHJKMNQUVXZ]\d{1,2})?$")
_ROOT_TO_CODE = {
    "MES": "_SPX", "ES": "_SPX",
    "MNQ": "_NDX", "NQ": "_NDX",
    "M2K": "_RUT", "RTY": "_RUT",
}
_CFD_TO_CODE = {
    "SPX": "_SPX", "SPX500": "_SPX", "SP500": "_SPX", "US500": "_SPX", "USA500": "_SPX",
    "NDX": "_NDX", "NAS100": "_NDX", "US100": "_NDX", "USTEC": "_NDX", "NAS100USD": "_NDX",
    "RUT": "_RUT", "US2000": "_RUT", "RUSSELL": "_RUT",
}
_CBOE_LABEL = {"_SPX": "S&P 500 (SPX)", "_NDX": "Nasdaq-100 (NDX)", "_RUT": "Russell 2000 (RUT)"}

SUPPORTED_TEXT = (
    "BTC / ETH (Deribit) and S&P / Nasdaq / Russell - ES, MES, NQ, MNQ, RTY, M2K "
    "and CFDs like SPX500, US500, NAS100, US100"
)


def resolve_source(symbol: str) -> SourceSpec | None:
    """Map a traded symbol to a free options feed, or None if unsupported."""
    raw = (symbol or "").strip().upper()
    if not raw:
        return None
    try:  # instrument catalog (btcusdt, mes, nas100, ...)
        from bot.instruments import find_instrument

        inst = find_instrument(raw)
    except Exception:  # noqa: BLE001
        inst = None
    pair = _INSTRUMENT_KEY_TO_CODE.get(inst.key) if inst is not None else None
    if pair is None:
        fut = _FUTURES_RE.match(raw)
        if fut:
            pair = ("cboe", _ROOT_TO_CODE[fut.group(1)])
        elif raw in _CFD_TO_CODE:
            pair = ("cboe", _CFD_TO_CODE[raw])
        elif re.match(r"^(BTC|XBT)", raw):
            pair = ("deribit", "BTC")
        elif re.match(r"^ETH", raw):
            pair = ("deribit", "ETH")
    if pair is None:
        return None
    kind, code = pair
    if kind == "deribit":
        return SourceSpec("deribit", code, f"Deribit {code}", False, 365.0, 1.0)
    return SourceSpec("cboe", code, f"Cboe {_CBOE_LABEL.get(code, code)}", True, 252.0, 100.0)


# ------------------------------------------------------------- BS gamma ---

def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_gamma(spot: float, strike: float, t_years: float, iv: float) -> float:
    """Black-Scholes gamma (r = q = 0 is fine for gamma-weighting purposes)."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0:
        return 0.0
    sd = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t_years) / sd
    return _norm_pdf(d1) / (spot * sd)


# ---------------------------------------------------------------- HTTP ---

def _http_json(url: str, params: dict[str, Any] | None = None, timeout: float = 25.0) -> Any:
    try:
        response = requests.get(url, params=params, headers=_UA, timeout=timeout)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        raise LevelError(f"Network error fetching {url.split('?')[0]}: {exc}") from exc
    except ValueError as exc:
        raise LevelError(f"Non-JSON response from {url.split('?')[0]}") from exc


# ------------------------------------------------------------- Deribit ---

_DERIBIT_RE = re.compile(r"^[A-Z_]+-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:d\d+)?)-([CP])$")


def parse_deribit_chain(result: list[dict[str, Any]]) -> list[OptionRow]:
    rows: list[OptionRow] = []
    for item in result:
        match = _DERIBIT_RE.match(str(item.get("instrument_name", "")))
        if not match:
            continue
        day, mon, yy, strike_raw, kind = match.groups()
        month = _MONTHS.get(mon)
        if month is None:
            continue
        try:
            expiry = datetime(2000 + int(yy), month, int(day), 8, 0, tzinfo=timezone.utc)
            strike = float(strike_raw.replace("d", "."))
            iv = float(item.get("mark_iv") or 0.0) / 100.0   # Deribit gives percent
            oi = float(item.get("open_interest") or 0.0)
        except (ValueError, TypeError):
            continue
        rows.append(OptionRow(kind, strike, expiry.timestamp(), iv, oi))
    return rows


def fetch_deribit(currency: str) -> tuple[float, list[OptionRow]]:
    base = "https://www.deribit.com/api/v2/public"
    index = _http_json(f"{base}/get_index_price", {"index_name": f"{currency.lower()}_usd"})
    try:
        spot = float(index["result"]["index_price"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LevelError("Deribit index price missing in response.") from exc
    summary = _http_json(
        f"{base}/get_book_summary_by_currency", {"currency": currency, "kind": "option"}
    )
    result = summary.get("result") if isinstance(summary, dict) else None
    if not isinstance(result, list) or not result:
        raise LevelError("Deribit returned no option data.")
    rows = parse_deribit_chain(result)
    if not rows:
        raise LevelError("Could not parse any Deribit option instruments.")
    return spot, rows


# ---------------------------------------------------------------- Cboe ---

_CBOE_OPT_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def parse_cboe_chain(options: list[dict[str, Any]]) -> list[OptionRow]:
    rows: list[OptionRow] = []
    for item in options:
        match = _CBOE_OPT_RE.match(str(item.get("option", "")))
        if not match:
            continue
        _root, ymd, kind, strike_raw = match.groups()
        try:
            expiry = datetime(
                2000 + int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6]), 20, 0, tzinfo=timezone.utc
            )  # ~US close; precise hour is irrelevant for gamma weighting
            strike = int(strike_raw) / 1000.0
            iv = float(item.get("iv") or 0.0)
            if iv > 3.0:   # defensive: percent instead of decimal
                iv /= 100.0
            oi = float(item.get("open_interest") or 0.0)
        except (ValueError, TypeError):
            continue
        rows.append(OptionRow(kind, strike, expiry.timestamp(), iv, oi))
    return rows


def fetch_cboe(ticker: str) -> tuple[float, float | None, list[OptionRow]]:
    payload = _http_json(f"https://cdn.cboe.com/api/global/delayed_quotes/options/{ticker}.json")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise LevelError("Cboe response has no 'data' block (endpoint format may have changed).")
    try:
        spot = float(data.get("current_price") or data.get("close") or 0.0)
    except (TypeError, ValueError):
        spot = 0.0
    if spot <= 0:
        raise LevelError("Cboe response has no spot price.")
    prev_close: float | None = None
    for key in ("prev_day_close", "previous_close"):
        try:
            value = float(data.get(key) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            prev_close = value
            break
    options = data.get("options")
    if not isinstance(options, list) or not options:
        raise LevelError("Cboe returned no option contracts.")
    rows = parse_cboe_chain(options)
    if not rows:
        raise LevelError("Could not parse any Cboe option contracts.")
    return spot, prev_close, rows


# -------------------------------------------------------------- compute ---

def compute_levels(
    rows: list[OptionRow],
    spot: float,
    now_ts: float,
    *,
    multiplier: float,
    days_per_year: float,
    anchor: float | None = None,
    horizon_days: float = 1.0,
    max_dte_days: float = 45.0,
) -> dict[str, Any]:
    """Pure computation of walls / flip / IV bands in the underlying's price space."""
    if spot <= 0:
        raise LevelError("Invalid spot price.")
    floor_t = 1.0 / (365.0 * 24.0)  # 1 hour: avoids infinite gamma on expiring options

    usable: list[tuple[OptionRow, float]] = []
    for row in rows:
        t_years = (row.expiry_ts - now_ts) / (365.0 * 86400.0)
        if t_years <= 0 or t_years * 365.0 > max_dte_days:
            continue
        if row.iv <= 0 or row.oi <= 0 or row.strike <= 0:
            continue
        if abs(row.strike / spot - 1.0) > 0.25:
            continue
        usable.append((row, max(t_years, floor_t)))
    if not usable:
        raise LevelError("No usable option contracts (check expiries / open interest).")

    scale_at = lambda s: multiplier * s * s * 0.01  # noqa: E731

    call_gex: dict[float, float] = {}
    put_gex: dict[float, float] = {}
    for row, t_years in usable:
        g = bs_gamma(spot, row.strike, t_years, row.iv) * row.oi * scale_at(spot)
        bucket = call_gex if row.kind == "C" else put_gex
        bucket[row.strike] = bucket.get(row.strike, 0.0) + g
    net_at_spot = sum(call_gex.values()) - sum(put_gex.values())

    above = {k: v for k, v in call_gex.items() if k >= spot}
    below = {k: v for k, v in put_gex.items() if k <= spot}
    call_pool = above or call_gex
    put_pool = below or put_gex
    call_wall = max(call_pool, key=call_pool.get) if call_pool else None
    put_wall = max(put_pool, key=put_pool.get) if put_pool else None
    top_calls = sorted(call_pool, key=call_pool.get, reverse=True)[:3]
    top_puts = sorted(put_pool, key=put_pool.get, reverse=True)[:3]

    # Gamma flip: re-price net GEX across a price grid and find the zero crossing.
    near = [(r, t) for r, t in usable if abs(r.strike / spot - 1.0) <= 0.12]
    grid_n = 41
    prices = [spot * (0.92 + 0.16 * i / (grid_n - 1)) for i in range(grid_n)]
    nets: list[float] = []
    for price in prices:
        total = 0.0
        scale = scale_at(price)
        for row, t_years in near:
            g = bs_gamma(price, row.strike, t_years, row.iv) * row.oi * scale
            total += g if row.kind == "C" else -g
        nets.append(total)
    flip: float | None = None
    best_dist = float("inf")
    for i in range(len(prices) - 1):
        a, b = nets[i], nets[i + 1]
        if a == 0 or (a < 0) != (b < 0):
            x0, x1 = prices[i], prices[i + 1]
            x = x0 if b == a else x0 + (x1 - x0) * (0 - a) / (b - a)
            if abs(x - spot) < best_dist:
                best_dist, flip = abs(x - spot), x

    # ATM IV and expected move.
    iv_rows = [
        (r, (r.expiry_ts - now_ts) / (365.0 * 86400.0))
        for r in rows
        if r.iv > 0 and r.expiry_ts > now_ts
    ]
    if not iv_rows:
        raise LevelError("No option IV available for expected-move calculation.")
    eligible = [(r, t) for r, t in iv_rows if t * 365.0 >= 0.75]
    pool = eligible or iv_rows
    t_pick = min(t for _, t in pool)
    exp_rows = [r for r, t in pool if abs(t - t_pick) < 1e-9]
    atm_strike = min({r.strike for r in exp_rows}, key=lambda k: abs(k - spot))
    atm_ivs = [r.iv for r in exp_rows if r.strike == atm_strike]
    atm_iv = sum(atm_ivs) / len(atm_ivs)
    centre = anchor if (anchor and anchor > 0) else spot
    move = centre * atm_iv * math.sqrt(horizon_days / days_per_year)
    expiry_label = datetime.fromtimestamp(now_ts + t_pick * 365.0 * 86400.0, timezone.utc).strftime(
        "%Y-%m-%d"
    )
    return {
        "call_wall": call_wall,
        "put_wall": put_wall,
        "gamma_flip": flip,
        "net_gex": net_at_spot,
        "atm_iv": atm_iv,
        "expected_move": move,
        "iv_upper": centre + move,
        "iv_lower": centre - move,
        "anchor": centre,
        "expiry_used": expiry_label,
        "top_call_strikes": top_calls,
        "top_put_strikes": top_puts,
    }


def _round_for(value: float, reference: float) -> float:
    return round(value, 4 if reference < 50 else 2)


def fetch_levels(
    symbol: str,
    *,
    traded_price: float | None,
    anchor_state: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> tuple[LevelSnapshot, dict[str, Any]]:
    """Fetch + compute levels for a traded symbol.

    Returns (snapshot in traded-price space, updated anchor_state to persist).
    anchor_state = {"day": "YYYY-MM-DD", "price": float} keeps the IV walls
    fixed for the day (centred on the session anchor, not the moving price).
    """
    spec = resolve_source(symbol)
    if spec is None:
        raise LevelError(f"No free options feed for '{symbol}'. Supported: {SUPPORTED_TEXT}.")
    now = now_ts if now_ts is not None else time.time()

    prev_close: float | None = None
    if spec.kind == "deribit":
        spot, rows = fetch_deribit(spec.code)
    else:
        spot, prev_close, rows = fetch_cboe(spec.code)

    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    state = dict(anchor_state or {})
    if prev_close:
        anchor = prev_close
    elif state.get("day") == day and float(state.get("price") or 0) > 0:
        anchor = float(state["price"])
    else:
        anchor = spot
    state = {"day": day, "price": anchor}

    raw = compute_levels(
        rows,
        spot,
        now,
        multiplier=spec.multiplier,
        days_per_year=spec.days_per_year,
        anchor=anchor,
    )

    shift = 0.0
    basis_applied = False
    if traded_price is not None and traded_price > 0:
        shift = float(traded_price) - spot
        if abs(shift) / spot > 0.03:
            raise LevelError(
                f"Traded price {traded_price:,.2f} differs from {spec.label} spot {spot:,.2f} "
                "by more than 3% - refusing to align levels (wrong symbol?)."
            )
        basis_applied = True
    elif spec.needs_basis:
        raise NeedPrice(
            f"{symbol} trades at an offset from {spec.label}; a live price is needed to "
            "align the levels. Start the bot (or check broker credentials) and retry."
        )

    def sh(value: float | None) -> float | None:
        return None if value is None else _round_for(value + shift, spot)

    snapshot = LevelSnapshot(
        source=spec.label,
        underlying_spot=_round_for(spot, spot),
        shift=_round_for(shift, spot),
        call_wall=sh(raw["call_wall"]),
        put_wall=sh(raw["put_wall"]),
        gamma_flip=sh(raw["gamma_flip"]),
        iv_upper=sh(raw["iv_upper"]),
        iv_lower=sh(raw["iv_lower"]),
        net_gex=float(raw["net_gex"]),
        atm_iv=float(raw["atm_iv"]),
        expected_move=_round_for(raw["expected_move"], spot),
        anchor=_round_for(raw["anchor"] + shift, spot),
        expiry_used=str(raw["expiry_used"]),
        fetched_at=now,
        top_call_strikes=[_round_for(k + shift, spot) for k in raw["top_call_strikes"]],
        top_put_strikes=[_round_for(k + shift, spot) for k in raw["top_put_strikes"]],
        basis_applied=basis_applied,
    )
    return snapshot, state


def apply_snapshot_to_strategy(strategy: Any, snap: LevelSnapshot) -> None:
    """Write a snapshot onto StrategySettings (None -> 0.0 = unset)."""
    strategy.gex_call_wall = float(snap.call_wall or 0.0)
    strategy.gex_put_wall = float(snap.put_wall or 0.0)
    strategy.gex_flip = float(snap.gamma_flip or 0.0)
    strategy.iv_upper = float(snap.iv_upper or 0.0)
    strategy.iv_lower = float(snap.iv_lower or 0.0)


def describe_snapshot(snap: LevelSnapshot | dict[str, Any]) -> dict[str, Any]:
    """Normalise a snapshot / stored dict for display."""
    return snap.to_dict() if isinstance(snap, LevelSnapshot) else dict(snap)

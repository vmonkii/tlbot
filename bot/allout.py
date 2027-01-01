"""AllOut scanner: scans every strategy x market x timeframe and fires the best setup.

Execution target (chosen by the ACTIVE account, never hard-coded):
  * crypto_paper broker, or /allout exec paper  -> simulated fills, no orders
  * any linked broker account (demo or live)    -> real orders on the selected account
                                                   (no extra confirmation; the bot fires
                                                   on whichever account is selected)
One position at a time. The scanner only ever manages the position it opened itself:
it refuses to enter a symbol that already has a position it does not own.
"""
from __future__ import annotations

import asyncio
import collections
import copy
import dataclasses
import logging
import math
import random
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from bot import trading_day
from bot.sizing import size_for_risk
from bot.brain import (
    ALLOUT_DEFAULTS_VERSION, DEFAULT_ALLOUT_SLOTS, DEFAULT_ALLOUT_SYMBOLS,
    DEFAULT_ALLOUT_TIMEFRAMES, Brain,
)
from bot.brokers import BrokerApiError, create_broker_client, normalize_broker_name
from bot.costs import round_trip_cost_price
from bot.instruments import (
    ALL_INSTRUMENTS, find_instrument, futures_root, route_symbol_for_broker,
    symbol_for_broker,
)
from bot.levels import fetch_levels, resolve_source
from bot.desk_strategies import LEGACY_MODE_ALIASES, MODE_TIMEFRAMES, RAPID_TIMEFRAMES, SMART_EXIT_RULES
from bot.models import ALWAYS_IN_MODES, SUPPORTED_STRATEGY_MODES, UserConfig
from bot.setup_cards import tf_text
from bot.strategy import ScalpStrategy, StrategySignal

SCOPES = {'market', 'strategies', 'markets', 'all'} # allout scopes
MODES = tuple(sorted(SUPPORTED_STRATEGY_MODES))
# "rapid" style: always-in stop-and-reverse first, then the fast setups. The
# scanner used to arm 30 slow modes and almost none of them could fire on a
# live tick stream, which is why AllOut sat idle.
RAPID_MODES = tuple(m for m in (
    'false_sweep_reversal', 'ifvg_inversion', 'iob_inversion', 'ny_orb_1m_trail',
    'rapid_orb_ny', 'rapid_vwap_reversion', 'rapid_fx_vwap_fade', 'rapid_rsi2_scalp',
    'rapid_zscore_scalp',
    'rapid_trend_flip', 'rapid_fire_sar', 'rapid_fire_pullback',
    'supertrend_flip_sma_filter', 'ema_retest_continuation',
    'breakout_sma_momentum', 'orb_ma_trend',
) if m in SUPPORTED_STRATEGY_MODES)
STYLES = {'rapid', 'classic', 'all'}
QUOTE_CONCURRENCY = 2         # symbols quoted in parallel per scan cycle (keeps broker rate limits calm)
SYMBOL_DROP_AFTER = 3         # failed quotes (with every alternate tried) before a market is dropped
MARKET_CLOSED_RETRY_SECONDS = 60    # re-check a closed market after 1 minute
SYMBOL_SUFFIXES = ('.ecn', '.cash', '.raw', '.pro')
# The same instrument is written differently broker to broker. When a quote
# fails we try these before giving up on the market.
SYMBOL_ALIASES = {
    'NAS100': ('US100', 'USTEC', 'NDX100', 'NAS100.CASH', 'US100.CASH', 'US100.ecn'),
    'US100': ('NAS100', 'USTEC', 'NDX100', 'US100.CASH'),
    'USTEC': ('NAS100', 'US100', 'NDX100'),
    'NDX100': ('NAS100', 'US100', 'USTEC'),
    'US30': ('DJ30', 'WS30', 'DOW30', 'US30.CASH'),
    'WS30': ('US30', 'DJ30', 'DOW30'),
    'US500': ('SPX500', 'SP500', 'US500.CASH'),
    'SPX500': ('US500', 'SP500', 'SPX500.CASH'),
    'GER40': ('DE40', 'DAX40', 'GER40.CASH'),
    'DE40': ('GER40', 'DAX40', 'DE40.CASH'),
    'UK100': ('FTSE100', 'UK100.CASH'),
    'USOIL': ('CL', 'WTI', 'CRUDOIL', 'USOIL.CASH'),
    'UKOIL': ('BRENT', 'UKOIL.CASH'),
    'XAUUSD': ('GOLD', 'XAU/USD', 'XAUUSD.ecn'),
    'GOLD': ('XAUUSD', 'XAU/USD'),
    'XAGUSD': ('SILVER', 'XAG/USD'),
    'SILVER': ('XAGUSD',),
    'BTCUSD': ('BTCUSDT', 'BTC/USD', 'XBTUSD'),
    'ETHUSD': ('ETHUSDT', 'ETH/USD'),
    'JP225': ('JPN225', 'NIKKEI', 'JP225.CASH'),
    'AUS200': ('AU200', 'ASX200'),
}
def symbol_candidates(symbol: str) -> list[str]:
    """Other tickers the same instrument might be listed under at the broker."""
    sym = (symbol or '').strip().upper()
    if not sym:
        return []
    seen = {sym}
    out: list[str] = []

    def add(candidate: str) -> None:
        candidate = (candidate or '').strip().upper()
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)

    for alias in SYMBOL_ALIASES.get(sym, ()):
        add(alias)
    base = sym.split('.')[0] if '.' in sym else sym
    if base != sym:
        add(base)
    for suffix in SYMBOL_SUFFIXES:
        add(base + suffix)
        add(base + suffix.upper())
    if '/' in sym:
        add(sym.replace('/', ''))
    elif len(sym) >= 6 and sym.isalpha():
        add(sym[:3] + '/' + sym[3:])
    return out

_INSTRUMENT_ROW_FIELDS = {
    'symbol', 'name', 'instrument', 'tradableinstrumentname',
    'contractsize', 'tradecontractsize', 'lotsize', 'qtymultiplier',
    'quotecurrency', 'profitcurrency', 'countercurrency', 'currency', 'quoteccy',
}


def _trim_instrument_row(row: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields the scanner reads, so a big broker list stays small in RAM."""
    return {k: v for k, v in row.items()
            if isinstance(k, str) and k.lower() in _INSTRUMENT_ROW_FIELDS}


HISTORY_ATTEMPTS = 3          # candle-seed retries before we fall back to ticking
TRAIL_SYNC_SECONDS = 15.0     # how often a real account's trailing stop is pushed
FADE_CHASE_ATR = 0.8          # alert already stretched this far from its prior 5 bars -> fade other side
PROTECT_ACT_R = 0.10          # arm protection once a trade reaches +0.10R
PROTECT_LOCK_R = 0.05         # locked profit floor (in R) after activation
PROTECT_TRAIL_R = 0.25        # trail behind the best price once armed (in R)
PROVEN_HOLD_HOURS = {14400: 336.0, 86400: 1440.0, 300: 8.0, 60: 0.4, 900: 24.0}  # validated setups: fixed max hold
POI_HOLD_HOURS = {300: 24.0, 900: 24.0, 3600: 24.0, 14400: 24.0, 86400: 96.0}  # POI limit strategy max hold
ADOPT_PROTECT_ACT_R = 0.05    # adopted positions: arm protection at +0.05R
ADOPT_PROTECT_LOCK_R = 0.05   # adopted positions: lock +0.05R
ADOPT_PROTECT_TRAIL_R = 0.15  # adopted positions: trail 0.15R behind the best price
LEVEL_MAP = {'gex_call_wall': 'call_wall', 'gex_put_wall': 'put_wall',
             'gex_flip': 'gamma_flip', 'iv_upper': 'iv_upper', 'iv_lower': 'iv_lower'}
QUOTE_INTERVAL = 3.0          # calm polling: fewer broker calls per minute
PUBLIC_QUOTE_TTL = 4.0        # public fallback quote cache during a broker pause
LEVEL_TTL = 900
ERROR_TTL = 90.0      # an error stays visible this long (longer than a dashboard refresh), unless a position is orphaned
RATE_LIMIT_MIN_BACKOFF = 30.0   # first broker rate-limit pause before jitter (seconds)
RATE_LIMIT_MAX_BACKOFF = 300.0  # cap for exponential backoff (seconds)
RATE_LIMIT_JITTER = (0.8, 1.2)  # +/-20% so retries do not line up with the broker's window
RATE_LIMIT_HINTS = ('cloudflare 1015', '1015 block', 'error 1015', '1015', '429', 'too many requests',
                    'rate limit', 'rate-limit', 'ratelimit', 'cooling down')
# Bar sizes a chart setup can come in on (seconds). The trade, its chart
# photo and its stats keep the exact bar size the signal was seen on.
CHART_TIMEFRAMES: tuple[int, ...] = (60, 300, 900, 1800, 3600, 14400, 86400)
# Spread guard for real entries. A stop must sit at least this many live
# spreads away from the entry price, or normal spread would hit it at entry.
SPREAD_STOP_FACTOR = 2.5
# Entry gate from a fresh real-bar replay: a setup that is losing on the latest
# bars does not take another trade until the replay turns (small floor so three
# bad trades on a thin sample cannot switch a setup off by accident).
REPLAY_GATE_MIN_TRADES = 3
REPLAY_GATE_MAX_EXP_R = -0.10
log = logging.getLogger(__name__)


def _spread_text(symbol: str, price: float, spread: float) -> str:
    """Spread in pips for FX, or in price and percent for other markets."""
    from bot.engine import _asset_class_for, _symbol_meta
    if not math.isfinite(spread) or spread <= 0:
        return '0'
    tick, _value = _symbol_meta(symbol)
    if _asset_class_for(symbol) == 'fx' and tick > 0:
        pips = spread / (tick * 10.0)      # 0.0001 on 5-digit FX, 0.01 on JPY pairs
        return f'{pips:.1f} pips' if pips >= 0.1 else f'{pips:.2f} pips'
    pct = (spread / price * 100.0) if price > 0 else 0.0
    return f'{spread:.6g} ({pct:.3f}%)'


def _max_spread_pct(symbol: str) -> float:
    """Widest spread (percent of price) that is still normal for this market."""
    from bot.engine import _asset_class_for
    asset = _asset_class_for(symbol)
    if asset == 'fx':
        return 0.05        # about 6 pips on EURUSD, 10 pips on GBPJPY
    if asset == 'crypto':
        return 0.30
    if asset == 'indices':
        return 0.10
    if asset == 'metals':
        return 0.08
    return 0.15


def _scaled_risk_pct(base: Any, mult: float) -> float:
    """Risk % of equity for a learned multiplier: more risk where it wins.

    mult 1.0 = the plan's percent risk (the anchor). Below 1 it shrinks toward
    the floor (min_risk_percent, or 0.25x the anchor). Above 1 it climbs toward
    max_risk_percent and never passes it; a strong, smooth edge (mult 3.0) can
    use up to 2x the anchor even when an old flat config still says min=max.
    """
    lo = float(getattr(base, 'min_risk_percent', 0.0) or 0.0)
    hi = float(getattr(base, 'max_risk_percent', 0.0) or 0.0)
    if str(getattr(base, 'risk_mode', '') or '').lower() == 'pct':
        # The plan's percent risk is the 1.0x anchor, not a hard ceiling: a
        # flat min=max config still scales up to 2x for proven winners and
        # down toward 0.25x for untested or weak setups.
        rv = float(getattr(base, 'risk_value', 0.0) or 0.0)
        if math.isfinite(rv) and rv > 0:
            anchor = rv
            if not (math.isfinite(lo) and lo > 0 and lo < anchor):
                lo = anchor * 0.25
            if not math.isfinite(hi) or hi <= anchor:
                hi = min(5.0, anchor * 2.0)
            if not math.isfinite(hi) or hi < lo:
                hi = anchor
            m = float(mult or 0.0)
            if not math.isfinite(m) or m <= 0:
                m = 0.25
            m = max(0.25, min(3.0, m))
            if m <= 1.0:
                return max(lo, anchor * m)
            span = max(0.0, hi - anchor)
            return min(hi, anchor + span * min(1.0, (m - 1.0) / 2.0))
    if not math.isfinite(lo) or lo <= 0:
        return 0.0
    if not math.isfinite(hi) or hi < lo:
        hi = lo
    m = float(mult or 0.0)
    if not math.isfinite(m) or m <= 0:
        m = 0.25
    m = max(0.25, min(3.0, m))
    if m <= 1.0:
        return lo * m
    span = max(0.0, hi - lo)
    return min(hi, lo + span * min(1.0, (m - 1.0) / 2.0))


@dataclass(frozen=True)
class ExecPlan:
    mode: str                      # 'sim' | 'demo' | 'live'
    account_id: str | None = None
    account_spec: str | None = None
    broker: str = ''

    @property
    def real(self) -> bool:
        return self.mode != 'sim'

    @property
    def is_paper(self) -> bool:     # demo money is recorded as paper money
        return self.mode != 'live'

    @property
    def account_label(self) -> str:
        if not self.real:
            return 'simulation'
        spec = f' ({self.account_spec})' if self.account_spec and self.account_spec != self.account_id else ''
        return f'{self.account_id}{spec}'


def resolve_execution(config: UserConfig, settings: dict[str, Any]) -> ExecPlan:
    """Decide where AllOut fires, from the ACTIVE account + the /allout exec setting."""
    broker = normalize_broker_name(config.broker)
    if broker == 'crypto_paper' or str(settings.get('exec', 'account')).lower() == 'paper':
        return ExecPlan('sim', broker=broker)
    if broker == 'vest':
        from bot.vest import VestBrokerClient
        try:
            real = VestBrokerClient(config.credentials or {}).is_live   # auto: funded + selectors captured
        except Exception:  # noqa: BLE001
            real = False
        if not real:
            return ExecPlan('sim', broker=broker)   # unfunded / not ready: simulated, no real orders
    creds = config.credentials or {}
    env = str(creds.get('selected_environment') or creds.get('environment') or '').strip().lower()
    # The selected account is the target; demo and live accounts trade the same way.
    return ExecPlan('demo' if env == 'demo' else 'live',
                    None if config.account_id is None else str(config.account_id),
                    config.account_spec, broker)


@dataclass
class PaperTrade:
    symbol: str
    mode: str
    tf: int
    side: int
    entry: float
    stop: float
    target: float | None
    qty: float
    cost: float
    point_value: float
    risk_money: float
    risk_percent: float
    multiplier: float
    opened_at: float
    quality: float
    note: str
    levels_set: bool
    # --- always-in (stop-and-reverse) fields -------------------------------
    trail: float = 0.0            # 0 = static stop; >0 = trailing distance in price
    flip: bool = False            # a stop-out reopens the opposite direction
    best: float = 0.0             # best price seen since entry (trail anchor)
    sent_stop: float = 0.0        # last stop pushed to the broker (real accounts)
    activate: float = 0.0         # trailing arms once price is this far in profit (price units)
    lock: float = 0.0             # once armed, the stop never sits behind entry +/- lock
    # --- smart exits (partial exit + scale-in) -----------------------------
    initial_stop: float = 0.0     # stop at entry, used as the risk unit for R targets
    base_qty: float = 0.0         # original size, used to size scale-ins
    partial_at_r: float = 0.0     # take partial profit at this R multiple (0 = off)
    partial_fraction: float = 0.0 # fraction of original size to close at partial
    partial_done: bool = False
    scale_in_at_r: float = 0.0    # add size at this R multiple (0 = off)
    scale_in_fraction: float = 0.0  # fraction of original size to add
    scale_in_done: bool = False
    realized_gross: float = 0.0   # gross P&L banked from partial exits, booked at final close
    realized_fees: float = 0.0    # fees from partial exits and adds, booked at final close
    setup_label: str = ''         # chart setup label, used to keep review evidence separate
    flip_from_side: int = 0       # original signal side when this trade is an opposite-side flip
    used_close_ids: list[int] = field(default_factory=list)  # broker close rows already booked
    context: dict[str, Any] = field(default_factory=dict)  # strategy + market + edge snapshot
    be_at_r: float = 0.0          # active rules: move stop to entry at this R (0 = off)
    be_done: bool = False


def flip_levels(price: float, side: int, signal: StrategySignal, tick: float,
                cost: float, cfg: object, gate: float = 1.5) -> tuple[float, float] | None:
    """Stop-and-reverse bracket: one trailing stop, no take-profit.

    The stop is the trailing distance behind price. It is widened - never
    beyond the configured maximum - just enough for a round trip to pay for
    itself at the fee gate, so a fast timeframe still trades instead of being
    silently filtered out.
    """
    if side not in (-1, 1) or not all(map(math.isfinite, (price, tick, cost))):
        return None
    if min(price, tick) <= 0 or cost < 0:
        return None
    atr = float(getattr(signal, 'atr', 0.0) or 0.0)
    if not math.isfinite(atr) or atr <= 0:
        return None
    atr_mult = max(0.05, float(getattr(cfg, 'flip_trail_atr', 1.0) or 1.0))
    max_ticks = max(1.0, float(getattr(cfg, 'flip_max_trail_ticks', 40.0) or 40.0))
    trail = min(atr * atr_mult, max_ticks * tick)
    # Fee gate: the trail distance must let one winner clear gate x round-trip cost.
    gate_trail = max(0.0, float(gate)) * max(0.0, float(cost)) if gate and gate > 0 else 0.0
    if gate_trail > 0:
        trail = max(trail, min(gate_trail, max_ticks * tick))
        if trail + 1e-12 < gate_trail:
            return None
    if not math.isfinite(trail) or trail <= 0:
        return None
    raw_stop = price - side * trail
    stop = (math.floor if side > 0 else math.ceil)(raw_stop / tick) * tick
    if stop <= 0 or abs(price - stop) < tick * 0.5:
        return None
    return stop, trail



def bracket(price: float, side: int, signal: StrategySignal, tick: float,
            cost: float, min_rr: float, fee_gate_x: float, *,
            sl_points: float = 0.0, tp_points: float = 0.0,
            symbol: str = "") -> tuple[float, float] | None:
    """Stop/target for a setup. Precedence: user /settargets points (when > 0),
    then the setup's own structural stop/target, then ATR / min-RR fallbacks."""
    if side not in (-1, 1) or not all(map(math.isfinite, (price, tick, cost, min_rr, fee_gate_x))):
        return None
    if min(price, tick, min_rr) <= 0 or min(cost, fee_gate_x) < 0:
        return None
    atr = float(getattr(signal, 'atr', 0.0) or 0)
    est_stop = getattr(signal, 'estimated_stop_price', None)
    tgt_price = getattr(signal, 'target_price', None)
    if any(x is not None and not math.isfinite(x) for x in (est_stop, tgt_price)):
        return None
    from bot.engine import _points_to_price_distance
    risk = 0.0
    if sl_points and sl_points > 0:
        risk = _points_to_price_distance(float(sl_points), symbol=symbol, reference_price=price)
    else:
        risk = side * (price - (est_stop or price))  # the setup's own stop
        if risk <= 0:  # setup gave none: place it off recent movement
            risk = 1.25 * atr
    if not math.isfinite(risk) or risk <= 0:
        return None
    stop = (math.floor if side > 0 else math.ceil)((price - side * risk) / tick) * tick
    risk = abs(price - stop)
    if risk <= 0:
        return None
    total_cost = max(0.0, float(cost))
    # Min R:R AFTER costs: (reward - cost) / (risk + cost) must be >= min_rr.
    min_reward = min_rr * (risk + total_cost) + total_cost
    gate_reward = (float(fee_gate_x) * total_cost) if fee_gate_x > 0 else 0.0
    target = None
    target_source = ""
    if tp_points and tp_points > 0:
        tp_dist = _points_to_price_distance(float(tp_points), symbol=symbol, reference_price=price)
        if tp_dist > 0:
            target = price + side * tp_dist
            target_source = "user"
    if target is None or side * (target - price) <= 0:
        target = tgt_price
        target_source = "setup" if target is not None and side * (target - price) > 0 else ""
    if target is None or side * (target - price) <= 0:
        target_source = "fallback"
        target = price + side * max(2.0 * risk, min_reward)
    target = (math.ceil if side > 0 else math.floor)(target / tick) * tick
    if min(stop, target) <= 0 or risk < tick * 0.5:
        return None
    reward = side * (target - price)
    # Fee gate: every target must clear the fee gate; a setup target must also
    # at least cover the round-trip cost, or the trade loses money at target.
    if reward + 1e-12 < gate_reward:
        return None
    if target_source != "user" and reward + 1e-12 <= total_cost:
        return None
    # min_rr only sizes the fallback target (a setup that gave none). A setup's
    # own structural target is taken as it is: a stop-hunt fade can pay less
    # than 1R, and a runner (trail_only) has no fixed target at all.
    return stop, target


def _markets(config: UserConfig, broker: str, scope: str, requested: list[str]) -> dict[str, str]:
    from bot.engine import _asset_class_for
    base = config.strategy.symbol.upper()
    categories = {'crypto_paper': {'crypto'}, 'vest': {'crypto'}, 'tradovate': {'futures'}, 'ninjatrader': {'futures'}}
    allowed = categories.get(broker, {'crypto', 'fx', 'indices', 'metals', 'energy'})
    result: dict[str, str] = {}
    if scope in {'market', 'strategies'} or requested:
        wanted = [base] if scope in {'market', 'strategies'} else list(requested)
        for symbol in wanted:
            symbol = str(symbol or '').strip().upper()
            if not symbol:
                continue
            mapped, category = route_symbol_for_broker(symbol, broker)
            if category is None:
                inst = find_instrument(symbol)
                category = inst.category if inst else _asset_class_for(symbol)
                mapped = mapped or symbol
            if mapped and category in allowed:
                result[str(mapped).upper()] = category
        return result
    catalog = ALL_INSTRUMENTS.values() if isinstance(ALL_INSTRUMENTS, dict) else ALL_INSTRUMENTS
    for inst in catalog:
        if inst.category in allowed:
            symbol = symbol_for_broker(inst, broker)
            if symbol:
                result[str(symbol).upper()] = inst.category
    if _asset_class_for(base) in allowed:
        result = {base: _asset_class_for(base), **result}
    return result


class AllOutScanner:
    def __init__(self, user_id: int, config: UserConfig, brain: Brain, settings: dict[str, Any],
                 plan: ExecPlan | None = None):
        self.uid, self.config, self.brain = user_id, config, brain
        self.config_source = None         # set by the manager: callable returning the saved UserConfig
        self._cfg_ts = 0.0
        self.risk_note = ''
        self._pv_cache: dict[str, float] = {}
        self._inst_rows: list[dict[str, Any]] = []
        self._pv_retry: dict[str, float] = {}
        self._pv_ccy: dict[str, tuple[str, bool]] = {}
        self._fx_cache: dict[str, tuple[float, float]] = {}
        self._pv_noted: dict[str, float] = {}
        self.broker = normalize_broker_name(config.broker)
        self.plan = plan or resolve_execution(config, settings)
        if self.plan.real:
            if not config.credentials:
                raise ValueError('Link a broker first: /setcreds.')
            if not self.plan.account_id or not self.plan.account_spec:
                raise ValueError('Pick the account AllOut should trade: /accounts, then choose an account.')
        self.scope = settings.get('scope', 'all')
        if self.scope not in SCOPES:
            raise ValueError('Invalid paper scan scope.')
        self.markets = _markets(config, self.broker, self.scope, list(settings.get('symbols') or []))
        if not self.markets and self.broker in {'crypto_paper', 'vest'}:
            # The active plan has no crypto rules; keep crypto-only brokers on
            # their catalog so the scanner can still start and manage trades.
            self.markets = _markets(config, self.broker, 'all', [])
        if not self.markets:
            raise ValueError('No symbols for this broker. Choose a supported instrument or /allout symbols …')
        self.style = str(settings.get('style', 'all')).lower()
        if self.style not in STYLES:
            self.style = 'all'
        self.min_pf = float(settings.get('min_pf', 0.0) or 0.0)
        try:                        # learned setups live on the desk and in the basket
            from bot import discovery as _disc
            _disc.refresh_registries()
            _supported_all = tuple(sorted(SUPPORTED_STRATEGY_MODES))
        except Exception:  # noqa: BLE001
            _supported_all = MODES
        picks = tuple(dict.fromkeys(
            LEGACY_MODE_ALIASES.get(m, m) for m in (settings.get('setups') or [])
            if LEGACY_MODE_ALIASES.get(m, m) in SUPPORTED_STRATEGY_MODES))
        self._picks = bool(picks)
        # Overhaul 2026-12-31: the old scan modes are legacy. By default AllOut
        # trades ONLY the nine validated rules in bot.chart_rules (they arrive
        # through the chart queue). legacy_modes=True restores the old basket.
        self.legacy_modes = bool(settings.get('legacy_modes', False))
        if picks:                   # the user chose setups: scan exactly those, on whichever markets are selected
            self.modes = picks
        elif not self.legacy_modes:
            self.modes = ()
        elif self.scope in {'all', 'strategies'}:
            if self.style == 'rapid':
                self.modes = RAPID_MODES
            elif self.style == 'classic':
                self.modes = _supported_all
            else:       # 'all': every setup including always-in
                self.modes = _supported_all
        else:
            self.modes = (config.strategy.strategy_mode,)
        # Min profit-factor filter: when a min PF is set, only setups with a known
        # Mega Backtest PF at or above it may fire. Setups without a PF (Code of
        # Honor ronin modes) are dropped too; 0 = keep everything.
        if self.min_pf and self.min_pf > 0:
            try:
                from bot.desk_strategies import get_strategy as _gs
                def _pf(m: str):
                    info = _gs(m)
                    if not info:
                        return None
                    try:
                        return float((info.get('metrics') or {}).get('profit_factor'))
                    except (TypeError, ValueError):
                        return None
                filtered = tuple(m for m in self.modes
                                 if (_pf(m) is not None) and (_pf(m) >= self.min_pf))
            except Exception:  # noqa: BLE001 - never break scanning on a filter error
                filtered = self.modes
            if not filtered:
                raise ValueError(
                    f'No selected setup has a Mega Backtest profit factor of {self.min_pf:g} or more. '
                    'Use /allout minpf 0 or pick a setup with PF >= that value.'
                )
            self.modes = filtered
        self.flip_enabled = any(m in ALWAYS_IN_MODES for m in self.modes)
        self.setups = 0               # setups seen on the last scan pass
        self._seeded: set[str] = set()
        self._seed_tries: dict[str, int] = {}
        self._stop_sync_ts = 0.0
        self._fee_blocked_at: dict[str, float] = {}
        self._pos_check_at = 0.0
        self._manage_only: set[str] = set()   # markets watched only to manage an old position
        self._market_ids: dict[str, int] = {}
        user_tfs = {int(x) for x in (settings.get('timeframes') or DEFAULT_ALLOUT_TIMEFRAMES)}
        research_tfs = {MODE_TIMEFRAMES[m] for m in self.modes if m in MODE_TIMEFRAMES}
        # User-picked timeframes (/allout tf) win over the tested defaults.
        # Saved custom lists from before the flag also count as explicit.
        self.custom_tfs = (bool(settings.get('timeframes_custom'))
                           or user_tfs != set(DEFAULT_ALLOUT_TIMEFRAMES))
        if self.custom_tfs:
            # User-picked timeframes keep each setup on its tested bar size only.
            # A 15m setup never runs on 1m bars (that made stops far too tight).
            requested = sorted(user_tfs)
            self.tfs = [tf for tf in requested if self._modes_for_tf(tf)] or requested
        elif research_tfs:
            # Default basket: every mode runs on its tested bar size (1m/5m/15m).
            self.tfs = sorted(research_tfs)
        else:
            self.tfs = sorted(user_tfs)
        if not 1 <= len(self.tfs) <= 10 or not all(1 <= x <= 86400 for x in self.tfs):
            raise ValueError('Choose 1–10 timeframes in the 1-second to 1-day range, or /allout tf all.')
        self.rr = float(settings.get('min_rr', 1.5))
        self.starting_balance = float(settings.get('paper_balance', 10000))
        if not 1 <= self.rr <= 10 or not 0 < self.starting_balance < 1e9:
            raise ValueError('Invalid minimum R:R or paper balance.')
        self._started = time.time()
        self._client: Any = None
        self._balance: float | None = None
        self._equity_live: float | None = None
        self._balance_ts = 0.0
        self._last_sync: dict[str, float] = {}
        self._close_retry_at = 0.0
        self._rate_limited_until = 0.0
        self._rl_count = 0
        self._rl_note = ''
        self._public_quote_cache: dict[str, tuple[float, float]] = {}
        self._pending_exit: dict[str, str] = {}
        self.orphans: list[PaperTrade] = []       # real positions that could not be closed on stop
        self._engines: dict[tuple[str, int], ScalpStrategy] = {}
        self._quote_ts: dict[str, float] = {}
        self._bid_cache: dict[str, tuple[float, float]] = {}   # symbol -> (time, bid)
        self._failed_until: dict[str, float] = {}
        self._closed_until: dict[str, float] = {}  # market closed: pause entries and scans
        self._misses: dict[str, int] = {}          # consecutive failed quotes per market
        self._exit_probe: dict[str, int] = {}      # tries to read a broker close fill
        self._setup_photo_keys: dict[tuple, float] = {}  # dedupe setup photos per bar
        self.dropped: dict[str, str] = {}          # market -> why it left the watchlist
        self._level_cache: dict[str, tuple[Any, dict[str, Any]]] = {}
        self._level_due: dict[str, float] = {}
        self._level_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._entry_lock = asyncio.Lock()
        # Settings changes: hold scans and new entries while the brain updates
        # rules, then resume. Open trades are never flattened for this.
        self._scan_gate = asyncio.Event()
        self._scan_gate.set()
        self._scan_lock = asyncio.Lock()
        # Chart setups (the 👀 pictures) are handed in from another thread and taken here,
        # on the scanner's own loop, through the same sizing / margin / broker path as any entry.
        self.chart_queue: collections.deque = collections.deque()
        self.notify = None                # optional callable(text) -> None, set by the chart alerts
        # AllOut can run several markets at once. slots=1 keeps the old
        # one-trade-at-a-time behaviour.
        self.positions: dict[str, PaperTrade] = {}
        self.max_open = max(1, int(settings.get('slots', DEFAULT_ALLOUT_SLOTS) or DEFAULT_ALLOUT_SLOTS))
        self._marks: dict[str, float] = {}
        self.last_symbol: str | None = None
        self.last_price: float | None = None
        self.position_price: float | None = None
        self.day = -1
        self.net = self.fees = self.total_realized = 0.0
        self.count = self.fee_blocked = 0
        # Consecutive-loss tracking (Code of Honor: loss-streak prevention).
        self._loss_streak = 0
        self._loss_streak_day = -1
        self._loss_pause_until = 0.0
        self.last_error = self.skip = self.last_exit = ''
        self.last_exit_time = 0.0
        self.running = False
        self._reset_day(self._started)

    def _trail_rules(self, symbol: str, price: float, *, stop_price: float | None = None,
                     atr: float | None = None) -> tuple[float, float, float] | None:
        """Resolve /settrailing or preset trailing in points/percent/ATR/R units."""
        base = self.config.strategy
        try:
            from bot.trailing import resolve_trailing
            trail, act, lock = resolve_trailing(
                base, symbol=symbol, entry_price=price, stop_price=stop_price, atr=atr)
        except Exception:  # noqa: BLE001 - keep the exit loop alive
            from bot.engine import _points_to_price_distance as _p2d
            tpts = float(getattr(base, 'trailing_stop_points', 0.0) or 0.0)
            if not (math.isfinite(tpts) and tpts > 0):
                return None
            trail = _p2d(tpts, symbol=symbol, reference_price=price)
            act = _p2d(float(getattr(base, 'trailing_activation_points', 0.0) or 0.0), symbol=symbol, reference_price=price)
            lock = _p2d(float(getattr(base, 'trailing_lock_in_points', 0.0) or 0.0), symbol=symbol, reference_price=price)
        if not (math.isfinite(trail) and trail > 0):
            # Legacy configs saved before R trailing existed have no trailing
            # rule (old default: points 0, lock-in 1). Give them the tested
            # default: trail 0.8R behind price after +1R. An explicit
            # /settrailing 0 / off clears the lock too, so it stays off.
            legacy_unset = (
                str(getattr(base, 'trailing_mode', 'points') or 'points').lower() == 'points'
                and float(getattr(base, 'trailing_value', 0.0) or 0.0) <= 0
                and float(getattr(base, 'trailing_stop_points', 0.0) or 0.0) <= 0
                and float(getattr(base, 'trailing_lock_in_points', 0.0) or 0.0) > 0
            )
            # A saved ATR trail (the live config) cannot resolve when the caller
            # has no ATR: chart setups and adopted positions pass none. Use the
            # same tested R trail instead of silently turning trailing off.
            atr_missing = False
            if (str(getattr(base, 'trailing_mode', 'points') or 'points').lower() == 'atr'
                    and float(getattr(base, 'trailing_value', 0.0) or 0.0) > 0):
                try:
                    atr_ok = atr is not None and math.isfinite(float(atr)) and float(atr) > 0
                except (TypeError, ValueError):
                    atr_ok = False
                atr_missing = not atr_ok
            if not (legacy_unset or atr_missing):
                return None
            risk = 0.0
            if stop_price is not None and math.isfinite(stop_price) and stop_price > 0 and price > 0:
                risk = abs(price - stop_price)
            if risk <= 0 and atr is not None and math.isfinite(atr) and atr > 0:
                risk = 1.25 * float(atr)
            if risk <= 0 and price > 0:
                risk = price * 0.006
            if risk <= 0:
                return None
            want_act = float(act or 0.0) if math.isfinite(float(act or 0.0)) else 0.0
            want_lock = float(lock or 0.0) if math.isfinite(float(lock or 0.0)) else 0.0
            return 0.8 * risk, (want_act if want_act > 0 else risk), max(0.0, want_lock)
        return max(0.0, trail), max(0.0, act), max(0.0, lock)

    async def _public_quote(self, symbol: str, now: float | None = None) -> float:
        """Best-effort public quote used only while the broker is paused.

        It keeps an open trade's trailing stop, stop/target check and time exit
        alive during a cooldown without sending any TradeLocker request. Trades
        are still closed or modified at the broker as soon as the pause ends.
        """
        now = time.time() if now is None else float(now)
        hit = self._public_quote_cache.get(symbol)
        if hit and now - hit[0] <= PUBLIC_QUOTE_TTL and now >= hit[0]:
            return hit[1]

        def _fetch() -> float:
            from bot import tradingview
            snap = tradingview.snapshot(symbol, None)
            try:
                return float(snap.get('price') or 0.0)
            except (TypeError, ValueError):
                return 0.0

        try:
            price = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=4.0)
        except Exception:  # noqa: BLE001 - keep the last public mark if the feed is down
            return hit[1] if hit and now - hit[0] <= 60.0 and now >= hit[0] else 0.0
        if not (math.isfinite(price) and price > 0):
            return hit[1] if hit and now - hit[0] <= 60.0 and now >= hit[0] else 0.0
        old = self._marks.get(symbol) or 0.0
        if old > 0 and not (0.7 <= price / old <= 1.4):
            return old
        self._public_quote_cache[symbol] = (now, price)
        return price

    @property
    def trail_enabled(self) -> bool:
        """Trailing stop on/off, read live from the /trail setting (default: on)."""
        try:
            opts = self.brain._settings_cached(self.uid).get('allout') or {}
            return bool(opts.get('trail', True))
        except Exception:
            return True

    async def _tp_regime(self, symbol: str, tf: int) -> dict[str, Any]:
        """Volume + volatility reading for target sizing. Never blocks an entry."""
        try:
            from bot import tp_sizing
            return await asyncio.wait_for(
                asyncio.to_thread(tp_sizing.regime_for, symbol, int(tf or 0)), timeout=4.0)
        except Exception:  # noqa: BLE001 - keep the setup's own target
            return {}

    @staticmethod
    def _is_rate_limit(exc: object) -> bool:
        text = str(exc or '').lower()
        code = getattr(getattr(exc, 'response', None), 'status_code', None)
        if code == 429:
            return True
        return any(hint in text for hint in RATE_LIMIT_HINTS)

    def _rate_limited(self, now: float | None = None) -> bool:
        return float(now if now is not None else time.time()) < getattr(self, '_rate_limited_until', 0.0)

    @staticmethod
    def _rate_limit_text(seconds: float) -> str:
        """One clean status line; 1015 is a throttle at the broker edge, not an app failure."""
        wait = max(1, int(math.ceil(float(seconds))))
        return (f'Broker-side rate limit (Cloudflare 1015). Paused ~{wait}s; '
                'AllOut will retry automatically.')

    def _note_rate_limit(self, now: float | None = None) -> float:
        """Pause broker calls with jittered exponential backoff; one clean note, no spam."""
        now = float(now if now is not None else time.time())
        if now < self._rate_limited_until:
            return self._rate_limited_until - now
        self._rl_count = int(getattr(self, '_rl_count', 0)) + 1
        base = min(RATE_LIMIT_MAX_BACKOFF,
                   RATE_LIMIT_MIN_BACKOFF * (2 ** min(self._rl_count - 1, 4)))
        jitter = random.uniform(*RATE_LIMIT_JITTER)
        delay = round(min(RATE_LIMIT_MAX_BACKOFF, max(1.0, base * jitter)), 1)
        self._rate_limited_until = max(self._rate_limited_until, now + delay)
        delay = self._rate_limited_until - now
        self._rl_note = self._rate_limit_text(delay)
        if self._is_rate_limit(getattr(self, '_error', '')):
            self._error = ''
        self.skip = self._rl_note
        return delay

    def _note_broker_ok(self) -> None:
        """A real broker call succeeded: reset the backoff counter and clear the rate note."""
        self._rl_count = 0
        self._rate_limited_until = 0.0
        if self._is_rate_limit(getattr(self, '_error', '')):
            self._error = ''
        if getattr(self, '_rl_note', '') and self.skip == self._rl_note:
            self.skip = ''
        self._rl_note = ''

    @property
    def last_error(self) -> str:
        if self._rate_limited() and not getattr(self, 'orphans', None):
            return getattr(self, '_rl_note', '') or self._rate_limit_text(self._rate_limited_until - time.time())
        if self._error and (self.orphans or time.time() - self._error_ts < ERROR_TTL):
            return self._error
        return ''

    @last_error.setter
    def last_error(self, value: str) -> None:
        self._error, self._error_ts = value or '', time.time()

    @property
    def position(self) -> PaperTrade | None:
        """The newest open trade. Use `positions` when you need all of them."""
        if not self.positions:
            return None
        return max(self.positions.values(), key=lambda t: t.opened_at)

    @property
    def orphan(self) -> PaperTrade | None:
        """Backwards-compatible view: the first real position we could not close."""
        return self.orphans[0] if self.orphans else None

    @staticmethod
    def _squash(name: str) -> str:
        """Case/separator-insensitive form: 'nas100.pro' == 'NAS100-PRO' == 'NAS100 PRO'.
        The suffix is KEPT, so NAS100 and NAS100.PRO never squash to the same thing."""
        return ''.join(ch for ch in str(name).upper() if ch.isalnum())

    async def _load_instruments(self, force: bool = False) -> list[dict[str, Any]]:
        if self._inst_rows and not force:
            return self._inst_rows
        rows: list[dict[str, Any]] = []
        caller = getattr(self._client, '_call_first', None)
        if callable(caller):
            try:
                from bot.brokers import _records_from_any
                payload = await asyncio.to_thread(caller, ['get_all_instruments'])
                rows = [_trim_instrument_row(r) for r in _records_from_any(payload)
                        if isinstance(r, dict)]
                self._note_broker_ok()
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                rows = []
        if rows:
            self._inst_rows = rows
        return self._inst_rows or []

    async def _broker_row(self, symbol: str) -> dict[str, Any] | None:
        """Find the broker instrument for this symbol, searching wider each step.

        Every step keeps the suffix, so NAS100 never resolves to NAS100.PRO:
          1 exact name  2 ignoring case/separators  3 same-suffix aliases
            (US100.PRO, USTEC.PRO ...)  4 the broker's own per-symbol lookup,
            accepted only if the row it returns carries one of those names.
        """
        if self._client is None or self._rate_limited():
            return None
        rows = await self._load_instruments()
        if self._rate_limited():
            return None
        fields = ('symbol', 'name', 'instrument', 'tradableInstrumentName')
        key = symbol.upper()
        base, dot, suffix = key.partition('.')
        wanted = [key]
        wanted += [self._squash(key)]
        for alias in SYMBOL_ALIASES.get(base, ()):
            wanted.append((alias.upper() + dot + suffix) if dot else alias.upper())
        root = futures_root(key)
        if root:
            wanted.append(root.upper())
            inst = find_instrument(key)
            if inst is not None:
                for alias in (inst.aliases.get('tradovate'), inst.aliases.get('default'), inst.key.upper()):
                    if alias:
                        wanted.append(str(alias).upper())
            for alias in SYMBOL_ALIASES.get(root.upper(), ()):
                wanted.append(alias.upper())
        squashed = []
        for w in wanted:
            s = self._squash(w)
            if s and s not in squashed:
                squashed.append(s)
        for row in rows:                                   # 1) exact
            if any(str(row.get(f, '')).strip().upper() == key for f in fields):
                return row
        for target in squashed:                            # 2) + 3) normalised names, then aliases
            for row in rows:
                if any(self._squash(row.get(f, '')) == target for f in fields):
                    return row
        if self._rate_limited():
            return None
        spec_fn = getattr(self._client, '_resolve_symbol_spec', None)   # 4) broker lookup, verified
        if callable(spec_fn):
            try:
                spec = await asyncio.to_thread(spec_fn, symbol)
            except Exception:
                spec = None
            if isinstance(spec, dict) and any(self._squash(spec.get(f, '')) in squashed for f in fields):
                return spec
        return None

    _INDEX_CCY = {
        'GER40': 'EUR', 'GER30': 'EUR', 'DE40': 'EUR', 'DE30': 'EUR', 'DAX40': 'EUR', 'DAX': 'EUR', 'FRA40': 'EUR',
        'FR40': 'EUR', 'EU50': 'EUR', 'STOXX50': 'EUR', 'ESP35': 'EUR', 'ITA40': 'EUR', 'NL25': 'EUR',
        'UK100': 'GBP', 'FTSE100': 'GBP', 'JP225': 'JPY', 'JPN225': 'JPY', 'NIKKEI225': 'JPY', 'NI225': 'JPY',
        'HK50': 'HKD', 'HSI': 'HKD', 'AUS200': 'AUD', 'ASX200': 'AUD', 'SWI20': 'CHF', 'CH20': 'CHF',
    }

    def _quote_currency(self, symbol: str, row: dict[str, Any] | None) -> tuple[str, bool]:
        """(currency the price is quoted in, was it actually known?)."""
        if row:
            for f in ('quoteCurrency', 'profitCurrency', 'counterCurrency', 'currency', 'quoteCcy'):
                c = str(row.get(f) or '').strip().upper()
                if len(c) == 3 and c.isalpha():
                    return c, True
        base = symbol.upper().split('.')[0]
        if base in self._INDEX_CCY:
            return self._INDEX_CCY[base], True
        if base.endswith('USDT') or base.endswith('USD'):
            return 'USD', True
        if len(base) == 6 and base.isalpha():
            return base[3:], True
        if base.startswith(('US', 'NAS', 'SPX', 'NDX', 'DJ', 'WS', 'XTI', 'XBR', 'USO', 'UKO')):
            return 'USD', True
        return 'USD', False

    async def _usd_per(self, ccy: str, suffix: str) -> float | None:
        """USD value of 1 unit of ccy, from the broker's own FX quotes (cached 10 min)."""
        if ccy in ('USD', 'USDT'):
            return 1.0
        hit = self._fx_cache.get(ccy)
        if hit and time.time() - hit[1] < 600:
            return hit[0]
        for pair, invert in ((ccy + 'USD', False), ('USD' + ccy, True)):
            for name in dict.fromkeys((pair + suffix, pair)):
                if self._rate_limited():
                    return hit[0] if hit else None
                try:
                    px = await self._quote(self._client, name)
                except Exception:
                    continue
                if math.isfinite(px) and px > 0:
                    rate = (1.0 / px) if invert else px
                    self._fx_cache[ccy] = (rate, time.time())
                    return rate
        return hit[0] if hit else None

    async def _point_value(self, symbol: str, tick: float, tick_value: float) -> float | None:
        """USD per 1.0 of price move per 1 lot, for EVERY market (fx, indices, metals, crypto, energy).

        value = broker contract size x (quote currency -> USD). Trust order, per symbol:
          1 your /setvalue override   2 the broker's own instrument row   3 the catalog.
        On a real account a symbol the broker list does not yet reveal returns None
        (no entry is sized on a guess) and the search repeats every 30 seconds; on a
        paper scan it falls back to the catalog so the simulation never stalls.
        """
        catalog = float(tick_value) / float(tick)
        key = symbol.upper()
        over = self.brain._settings_cached(self.uid).get('point_values') or {}
        try:
            v = float(over.get(key, 0) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            return v
        if self._rate_limited():
            return None
        spec_fn = getattr(self._client, 'contract_spec', None)
        if callable(spec_fn):
            try:
                spec = await asyncio.to_thread(spec_fn, symbol)
                self._note_broker_ok()
                self.__dict__.setdefault('_specs', {})[symbol] = spec
                return float(spec['value_per_point'])
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    return None
                pass  # e.g. USDJPY needs a price: use the conversion path below
        if self._client is None or not callable(getattr(self._client, '_call_first', None)):
            return catalog
        strict = bool(self.plan.real)
        now = time.time()
        suffix = ('.' + key.split('.', 1)[1]) if '.' in key else ''
        ccy_known = True
        contract = self._pv_cache.get(key)
        if not contract:
            if now < self._pv_retry.get(key, 0.0):
                if strict:
                    self.skip = f'{symbol}: still searching the broker list for its contract size.'
                    return None
                return catalog
            row = await self._broker_row(symbol)
            if row is None and self._inst_rows:
                await self._load_instruments(force=True)
                row = await self._broker_row(symbol)
            if row is not None:
                for name in ('contractSize', 'tradeContractSize', 'lotSize', 'qtyMultiplier'):
                    try:
                        num = float(row.get(name))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(num) and num > 0:
                        contract = num
                        break
                if not contract:
                    self._pv_cache[key] = -1.0          # listed, but publishes no size
                    self.risk_note = (f'{symbol}: broker lists it but gives no contract size; using catalog {catalog:g}. '
                                      f'Confirm with /setvalue {symbol} <usd per point per lot>.')
                    return catalog
                self._pv_ccy[key] = self._quote_currency(symbol, row)
                self._pv_cache[key] = contract
            else:
                self._pv_retry[key] = now + 30
                if strict:
                    self.skip = f'{symbol}: not found in the broker list yet - searching again, no trade until it is.'
                    self.risk_note = f'{symbol}: searching the broker list for its contract size (retrying every 30s).'
                    return None
                return catalog
        if contract < 0:
            return catalog
        ccy, ccy_known = self._pv_ccy.get(key, ('USD', True))
        rate = await self._usd_per(ccy, suffix)
        if rate is None:
            if strict:
                self.skip = f'{symbol}: cannot convert {ccy} to USD yet (no {ccy}/USD quote) - no trade until it can.'
                return None
            return catalog
        value = contract * rate
        if abs(value - catalog) / catalog > 0.05 and self._pv_noted.get(key) != round(value, 4):
            self._pv_noted[key] = round(value, 4)
            self.risk_note = (f'{symbol}: broker value {value:g} USD per point per lot '
                              f'(contract {contract:g} x {ccy}->USD {rate:.5g}; catalog said {catalog:g}); sizing uses the broker value.'
                              + ('' if ccy_known else f' Quote currency assumed {ccy}: confirm with /setvalue.'))
        return value

    def _refresh_config(self, now: float) -> None:
        """Pick up /risk, /settrailing etc. while AllOut is running.

        The scanner used to keep the settings it was started with, so changing
        the risk per trade afterwards did nothing until a restart. Strategy
        fields are copied from the saved config at most once a second; the
        account, credentials and execution plan are never touched.
        """
        src = self.config_source
        if src is None or now - self._cfg_ts < 1.0:
            return
        self._cfg_ts = now
        try:
            fresh = src()
        except Exception:
            return
        if fresh is None or getattr(fresh, 'strategy', None) is None:
            return
        cur, new = self.config.strategy, fresh.strategy
        before = (getattr(cur, 'risk_mode', ''), getattr(cur, 'risk_value', 0.0))
        try:
            names = [f.name for f in dataclasses.fields(new)]
        except TypeError:
            names = list(vars(new))
        for name in names:
            try:
                setattr(cur, name, getattr(new, name))
            except Exception:
                pass
        for p in list(self.positions.values()):     # /settrailing applies to trades already open
            rules = self._trail_rules(p.symbol, p.best or p.entry, stop_price=p.stop)
            if rules and self.trail_enabled:
                p.trail, p.activate, p.lock = rules
        after = (getattr(cur, 'risk_mode', ''), getattr(cur, 'risk_value', 0.0))
        if after != before:
            self.risk_note = f'Risk per trade updated: {after[0]} {after[1]:g} (applies to the next entry).'

    def _reset_day(self, now: float) -> None:
        day = trading_day.day_index(now)
        if day != self.day:
            self.net, self.fees, self.count, self.total_realized = self.brain.paper_totals(
                self.uid, trading_day.day_start_ts(now), self.plan.mode)
            self.day = day
            self._loss_streak = 0
            self._loss_streak_day = day
            self._loss_pause_until = 0.0

    def _loss_pause_reason(self, now: float | None = None) -> str:
        """Reason text when the loss-streak pause is active, else empty."""
        now = time.time() if now is None else float(now)
        if self._loss_pause_until > now:
            mins = max(1, int((self._loss_pause_until - now + 59) // 60))
            return f'Loss-streak pause active ({mins}m left).'
        return ''

    def _record_result(self, net: float, now: float | None = None) -> None:
        """Track consecutive losing closes (net of fees) and arm the loss-streak pause.

        `loss_streak_pause` losing trades in a row pause new entries for
        `loss_streak_pause_minutes` (0 = rest of the trading day). A winning
        trade or a new trading day (15:00 MST) clears the streak and the pause.
        Exits are never blocked.
        """
        now = time.time() if now is None else float(now)
        day = trading_day.day_index(now)
        if self._loss_streak_day != day:
            self._loss_streak_day = day
            self._loss_streak = 0
        if net is None or not math.isfinite(float(net)):
            return
        net = float(net)
        base = self.config.strategy
        if net < 0:
            self._loss_streak += 1
            threshold = int(getattr(base, 'loss_streak_pause', 0) or 0)
            if threshold > 0 and self._loss_streak >= threshold:
                minutes = float(getattr(base, 'loss_streak_pause_minutes', 0.0) or 0.0)
                until = now + minutes * 60.0 if minutes > 0 else trading_day.next_reset_ts(now)
                self._loss_pause_until = max(self._loss_pause_until, until)
        elif net > 0:
            self._loss_streak = 0
            self._loss_pause_until = 0.0

    def request_stop(self) -> None:
        self._stop.set()

    async def pause_for_settings(self) -> None:
        """Turn new trading off while settings change; open trades stay open.

        Never waits for a running scan to finish: a scan over all markets can
        take minutes, and waiting froze Telegram replies (approval taps, /start)
        behind the scan lock. The gate stops new scans at once, and each tick
        checks the gate again before any new entry.
        """
        self._scan_gate.clear()

    def resume_after_settings(self) -> None:
        """Turn trading back on after the settings change."""
        self._scan_gate.set()

    def _exit_summary(self) -> str:
        base = self.config.strategy
        sl = float(getattr(base, 'stop_loss_points', 0.0) or 0.0)
        tp = float(getattr(base, 'take_profit_points', 0.0) or 0.0)
        tm = str(getattr(base, 'trailing_mode', 'r') or 'r').lower()
        tv = float(getattr(base, 'trailing_value', 0.8) or 0.0)
        am = str(getattr(base, 'trailing_activation_mode', 'r') or 'r').lower()
        av = float(getattr(base, 'trailing_activation_value', 1.0) or 0.0)
        legacy = (
            sl == 10.0 and tp == 20.0 and tm == 'points' and tv <= 0
            and float(getattr(base, 'trailing_stop_points', 0.0) or 0.0) <= 0
            and float(getattr(base, 'trailing_lock_in_points', 0.0) or 0.0) == 1.0
        )
        if legacy:
            sl = tp = 0.0
        stop_txt = f'fixed stop {sl:g} pts' if sl > 0 else 'setup structural stop'
        tp_txt = f'fixed TP {tp:g} pts' if tp > 0 else 'no fixed TP'
        if not self.trail_enabled:
            trail_txt = 'trailing off'
        elif legacy or (tm == 'r' and abs(tv - 0.8) < 1e-9 and am == 'r' and abs(av - 1.0) < 1e-9):
            trail_txt = 'trail 0.8R after +1R'
        else:
            def _unit(mode: str, val: float, legacy_pts: float) -> str:
                if val <= 0 and mode == 'points':
                    val = float(legacy_pts or 0.0)
                if val <= 0:
                    return 'off'
                suffix = {'r': 'R', 'atr': ' ATR', 'percent': '%'}.get(mode, ' pts')
                return f'{val:g}{suffix}'
            trail_txt = f"trail {_unit(tm, tv, float(getattr(base, 'trailing_stop_points', 0.0) or 0.0))}"
            if av > 0 or (am == 'points' and float(getattr(base, 'trailing_activation_points', 0.0) or 0.0) > 0):
                trail_txt += f" after +{_unit(am, av, float(getattr(base, 'trailing_activation_points', 0.0) or 0.0))}"
        return f'{stop_txt} · {tp_txt} · {trail_txt}'

    @property
    def snapshot(self):
        from bot.engine import StatusSnapshot
        open_trades = list(self.positions.values())
        p = max(open_trades, key=lambda t: t.opened_at) if open_trades else None
        mark = self._marks.get(p.symbol, p.entry) if p else self.last_price
        unrealized = 0.0
        for t in open_trades:
            mark_t = self._marks.get(t.symbol, t.entry)
            unrealized += (((mark_t - t.entry) * t.side * t.point_value * t.qty) - t.cost
                           + (t.realized_gross - t.realized_fees))
        age = time.time() - self._quote_ts.get(p.symbol if p else self.last_symbol or '', self._started)
        return StatusSnapshot(
            running=self.running, allout=True, allout_markets=len(self.markets), allout_quoted=len(self._quote_ts),
            allout_slots=len(self.markets) * sum(len(self._modes_for_tf(tf)) for tf in self.tfs),
            allout_scope=self.scope, allout_timeframes=tuple(self.tfs),
            allout_mode=self.plan.mode, allout_account=self.plan.account_label,
            allout_symbols=tuple(self.markets.keys()), allout_max_open=self.max_open,
            allout_exit_summary=self._exit_summary(),
            symbol=p.symbol if p else self.last_symbol, last_price=mark,
            entry_price=p.entry if p else None,
            position=(f'{"long" if p.side == 1 else "short"} x{p.qty:.8g}'
                      + (f' · {len(open_trades)} open' if len(open_trades) > 1 else '')) if p else 'flat',
            account_balance=self._balance if self.plan.real else self.starting_balance + self.total_realized,
            unrealized_pnl=unrealized,
            daily_realized_pnl=self.net, daily_fees=self.fees, total_pnl=self.net + unrealized,
            trade_count=self.count, fee_blocked=self.fee_blocked, skip_reason=self.skip,
            last_error=self.last_error or (('ℹ ' + self.risk_note) if self.risk_note else '') or ('Position quote is stale.' if p and age > 15 else ''),
            last_exit_reason=self.last_exit, stop_loss_price=p.stop if p else None,
            take_profit_price=p.target if p else None,
            trailing_sl_price=p.stop if p and p.trail > 0 else None,
            active_mode=p.mode if p else '', active_tf=p.tf if p else 0,
            risk_multiplier=p.multiplier if p else 1.0, last_risk_percent=p.risk_percent if p else 0.0,
            last_risk_usd=p.risk_money if p else 0.0,
            last_signal_quality=p.quality if p else 0.0,
        )

    async def _refresh_levels(self, symbol: str, price: float, now: float) -> None:
        self._level_due[symbol] = now + 120
        try:
            old = self._level_cache.get(symbol)
            levels, anchor = await asyncio.to_thread(fetch_levels, symbol, traded_price=price,
                                                     anchor_state=old[1] if old else None)
            self._level_cache[symbol] = levels, anchor
            self._level_due[symbol] = now + 600
        except Exception:
            # Missing or stale feed disables dependent signals instead of fabricating levels.
            pass

    def _modes_for_tf(self, tf: int) -> tuple[str, ...]:
        """Modes to run on a bar size. Every setup runs only on its tested bar size,
        also when the user picks custom timeframes (no 15m setup on 1m bars)."""
        retired: set[str] = set()
        try:
            from bot import discovery
            retired = {m for m in self.modes if discovery.is_retired(m)}
        except Exception:  # noqa: BLE001
            retired = set()
        return tuple(m for m in self.modes
                     if MODE_TIMEFRAMES.get(m, tf) == tf and m not in retired)

    def _refresh_learned_modes(self) -> None:
        """Pick up setups the market study added or retired while the scanner runs."""
        try:
            from bot import discovery
            added, removed = discovery.refresh_registries()
            if removed:
                drop = set(removed)
                self.modes = tuple(m for m in self.modes if m not in drop)
            # Active plan (legacy_modes=False): the market study can never add
            # an old setup back into the scan list. Only the 9 rules trade.
            if (self.legacy_modes and added and not self._picks
                    and self.scope in {'all', 'strategies'} and self.style in ('all', 'classic')):
                for m in added:
                    if m not in self.modes:
                        self.modes = self.modes + (m,)
                    tf = MODE_TIMEFRAMES.get(m)
                    if tf and not self.custom_tfs and tf not in self.tfs:
                        self.tfs = sorted(set(self.tfs) | {tf})
        except Exception:  # noqa: BLE001
            pass

    def _strategy_settings(self, symbol: str, tf: int, now: float):
        base = self.config.strategy
        values = {k: getattr(base, k) if symbol == base.symbol.upper() else 0.0 for k in LEVEL_MAP}
        cached = self._level_cache.get(symbol)
        if cached and now - cached[0].fetched_at <= LEVEL_TTL:
            for key, attr in LEVEL_MAP.items():
                auto = getattr(cached[0], attr)
                if auto is not None and math.isfinite(auto) and auto > 0:
                    values[key] = float(auto)
        return replace(base, symbol=symbol, asset_class=self.markets[symbol], timeframe_seconds=tf, **values)

    # ------------------------------------------------------------ broker I/O
    @staticmethod
    def _why(exc: Exception) -> str:
        """Short, useful broker error text; never paste a full HTML block page."""
        text = str(exc).strip().replace('\n', ' ')[:140]
        resp = getattr(exc, 'response', None)
        code = getattr(resp, 'status_code', None)
        body = ''
        if resp is not None:
            try:
                body = (resp.text or '').strip().replace('\n', ' ')[:200]
            except Exception:
                pass
        low = (text + ' ' + body).lower()
        if '<!doctype html' in low or '<html' in low:
            head = f'{type(exc).__name__} {code}' if code is not None else type(exc).__name__
            return f'{head}: broker returned an HTML block page (temporary rate limit or Cloudflare check)'
        if code is not None:
            return f'{type(exc).__name__} {code}' + (f': {body[:100]}' if body else '')
        return f'{type(exc).__name__}: {text}' if text else type(exc).__name__

    @staticmethod
    def _side_of(raw: Any) -> int:
        from bot.engine import UserTradingEngine
        return UserTradingEngine._normalize_broker_side(raw)

    async def _broker_position(self, symbol: str) -> tuple[bool, float, int, float]:
        """(known, qty, side, entry). Raises on broker errors so an outage is never read as 'flat'."""
        getter = getattr(self._client, 'get_open_position', None)
        if not callable(getter):
            return False, 0.0, 0, 0.0
        pos = await asyncio.to_thread(getter, account_id=self.config.account_id, symbol=symbol)
        if not isinstance(pos, dict):
            return True, 0.0, 0, 0.0
        try:
            qty = float(pos.get('qty', 0.0) or 0.0)
            entry = float(pos.get('entry_price', 0.0) or 0.0)
        except (TypeError, ValueError):
            qty = entry = 0.0
        side = self._side_of(pos.get('side'))
        if not math.isfinite(qty) or qty <= 0 or side == 0:
            return True, 0.0, 0, 0.0
        return True, qty, side, entry if math.isfinite(entry) else 0.0

    # ------------------------------------------------- open-position adoption
    @staticmethod
    def _finite_number(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _open_timestamp(value: Any, now: float) -> float:
        """Broker open time in seconds; now when it is missing or not plausible."""
        try:
            ts = float(value)
        except (TypeError, ValueError):
            return now
        if not math.isfinite(ts) or ts <= 0:
            return now
        if ts > 1e11:            # milliseconds
            ts /= 1000.0
        if ts <= 0 or ts > now + 86400:
            return now
        return ts

    def _adoption_market(self, client: Any, row: dict[str, Any]) -> str | None:
        """Pick the scanner market for an open broker position.

        Positions outside the AllOut list are watched only while they are open,
        so the bot can manage them without adding a new market to scan.
        """
        raw_name = str(row.get('symbol') or '').strip().upper()
        inst_id = row.get('instrument_id')
        resolver = getattr(client, '_resolve_instrument_id', None)
        if inst_id is not None and callable(resolver):
            for symbol in self.markets:
                cached = self._market_ids.get(symbol)
                if cached is None:
                    try:
                        cached = int(resolver(symbol))
                    except Exception:
                        continue
                    self._market_ids[symbol] = cached
                if cached == inst_id:
                    return symbol
        if raw_name:
            for symbol in self.markets:
                if self._squash(symbol) == self._squash(raw_name):
                    return symbol
            mapped = self.resolve_market(raw_name)
            if mapped:
                return mapped
        if raw_name and not raw_name.isdigit():
            from bot.engine import _asset_class_for
            self.markets[raw_name] = _asset_class_for(raw_name)
            self._manage_only.add(raw_name)
            return raw_name
        return None

    @staticmethod
    def _resting_stop(side: int, price: float, dist: float, tick: float) -> float:
        raw = price - side * dist
        if raw <= 0:
            raw = price * 0.5
        if math.isfinite(tick) and tick > 0:
            snapped = (math.floor if side > 0 else math.ceil)(raw / tick) * tick
            if snapped > 0 and side * (price - snapped) > 0:
                return snapped
        return raw

    async def _adopt_open_position(self, client: Any, row: dict[str, Any], now: float) -> PaperTrade | None:
        """Turn one open broker position into a trade this scanner trails and closes."""
        from bot.engine import _symbol_meta
        raw_side = str(row.get('side') or '').strip().lower()
        side = 1 if raw_side in ('buy', 'long', '1') else (-1 if raw_side in ('sell', 'short', '-1') else 0)
        qty = self._finite_number(row.get('qty')) or 0.0
        if side == 0 or qty <= 0:
            return None
        symbol = self._adoption_market(client, row)
        if not symbol or symbol in self.positions:
            return None
        entry = self._finite_number(row.get('entry_price')) or 0.0
        try:
            price = await self._quote(client, symbol)
        except Exception as exc:
            if self._is_rate_limit(exc):
                raise
            price = 0.0
        if not (math.isfinite(price) and price > 0):
            price = entry
        if not (math.isfinite(entry) and entry > 0):
            entry = price
        if entry <= 0 or price <= 0:
            self.last_error = f'{symbol}: an open position was found but its entry price is not readable; not managed.'
            return None
        tick, tick_value = _symbol_meta(symbol)
        tick = tick if math.isfinite(tick) and tick > 0 else 0.0
        value: float | None = None
        if tick > 0 and math.isfinite(tick_value) and tick_value > 0:
            try:
                value = await self._point_value(symbol, tick, tick_value)
            except Exception:
                value = None
            if value is None:
                value = tick_value / tick
        if value is None or not math.isfinite(value) or value <= 0:
            value = 1.0
        default_risk = max(price * 0.006, tick)
        broker_stop = self._finite_number(row.get('stop_loss'))
        valid_stop = (broker_stop if broker_stop and broker_stop > 0
                      and side * (price - broker_stop) > 0 else None)
        rules = (self._trail_rules(symbol, price, stop_price=valid_stop or (price - side * default_risk))
                 if self.trail_enabled else None)
        trail, activate, lock = rules if rules else (0.0, 0.0, 0.0)
        if not (math.isfinite(trail) and trail > 0):
            trail = 0.0
        if not (math.isfinite(activate) and activate > 0):
            activate = 0.0
        if not (math.isfinite(lock) and lock > 0):
            lock = 0.0
        if valid_stop:
            stop = valid_stop
        else:
            dist = activate if activate > 0 else (trail if trail > 0 else default_risk)
            stop = self._resting_stop(side, price, dist, tick)
        target = self._finite_number(row.get('take_profit'))
        if target is None or target <= 0 or side * (target - price) <= 0:
            target = None
        plan: dict[str, Any] = {}
        try:
            # Adopted positions learn too: protect gains once the reviews have data.
            from bot import discovery
            plan = discovery.exit_plan(self.uid, symbol, 'adopted', 0, account=self.plan.mode,
                                       hour=time.gmtime(now).tm_hour)
            if self.trail_enabled and int(plan.get('n') or 0) >= 8:
                adj = discovery.apply_exit_plan(
                    plan, side=side, entry=entry, stop=stop, target=None,
                    trail=trail, activate=activate, lock=lock)
                trail = float(adj.get('trail') or 0.0)
                activate = float(adj.get('activate') or 0.0)
                lock = float(adj.get('lock') or 0.0)
        except Exception:  # noqa: BLE001 - learning must never block adoption
            plan = {}
        try:
            _rpx = abs(entry - stop)
            if self.trail_enabled and _rpx > 0:
                # Bank small gains early on adopted positions: arm at +0.05R,
                # lock +0.05R, trail 0.15R behind the best price.
                trail = ADOPT_PROTECT_TRAIL_R * _rpx
                activate = ADOPT_PROTECT_ACT_R * _rpx
                lock = max(lock, ADOPT_PROTECT_LOCK_R * _rpx)
        except Exception:  # noqa: BLE001 - protection must never block adoption
            pass
        base = self.config.strategy
        risk_pct = min(float(getattr(base, 'max_risk_percent', 0.0) or 0.0),
                       float(getattr(base, 'min_risk_percent', 0.0) or 0.0))
        if not (math.isfinite(risk_pct) and risk_pct > 0):
            risk_pct = 0.0
        try:
            overrides = self.brain._settings_cached(self.uid).get('fees') or {}
        except Exception:
            overrides = {}
        cost_price = round_trip_cost_price(symbol, price, overrides)
        per_unit_risk = (abs(entry - stop) + max(0.0, cost_price)) * value
        market = self._market_ctx(None, symbol, price)
        if stop > 0:
            market['stop_distance'] = round(abs(entry - stop), 8)
        context = self._entry_context(
            symbol=symbol, mode='adopted', tf=0, side=side, quality=0.0,
            setup_label='', market=market, risk_mult=1.0,
            risk_why='adopted open position', planned_rr=None,
            note='adopted open position', source='adopted', now=now, plan=plan,
            entry=entry, stop=stop, target=target, qty=qty, risk_pct=risk_pct)
        trade = PaperTrade(
            symbol, 'adopted', 0, side, entry, stop, target, qty,
            cost_price * value * qty, value, qty * per_unit_risk, risk_pct, 1.0,
            self._open_timestamp(row.get('opened_at'), now), 0.0,
            'adopted open position', False,
            trail=trail, flip=False, best=entry,
            sent_stop=stop if (valid_stop or trail <= 0) else 0.0,
            activate=activate, lock=lock,
            initial_stop=stop, base_qty=qty, context=context,
        )
        log.info('Adopted open %s position on account %s: side=%s qty=%g entry=%g stop=%g trail=%g',
                 symbol, self.plan.account_label, 'long' if side > 0 else 'short', qty, entry, stop, trail)
        return trade

    async def _adopt_open_positions(self, client: Any, now: float) -> None:
        """See real positions already on the active account and manage them.

        Runs at the start of a scan (throttled). Positions left open by a
        restart, an account switch or a manual trade become normal scanner
        trades: they take a slot, get the trailing stop and close on stop,
        target or broker exit. Nothing is opened here.
        """
        if not self.plan.real or now < self._pos_check_at:
            return
        if self._rate_limited(now):
            return
        self._pos_check_at = now + 15.0
        rows: list[dict[str, Any]] | None = None
        lister = getattr(client, 'list_open_positions', None)
        if callable(lister):
            try:
                rows = await asyncio.to_thread(lister, account_id=self.config.account_id)
                self._note_broker_ok()
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit(now)
                    return
                self.last_error = (f'Could not read open positions on account {self.plan.account_label} '
                                   f'({self._why(exc)}); retrying.')
                self._pos_check_at = now + 15.0
                return
        if rows is None:
            rows = []
            for symbol in list(self.markets):
                if symbol in self.positions:
                    continue
                if self._rate_limited():
                    break
                try:
                    known, qty, side, entry = await self._broker_position(symbol)
                    self._note_broker_ok()
                except Exception as exc:
                    if self._is_rate_limit(exc):
                        self._note_rate_limit()
                        break
                    continue
                if known and qty > 0 and side != 0:
                    rows.append({'symbol': symbol, 'qty': qty,
                                 'side': 'buy' if side > 0 else 'sell', 'entry_price': entry})
        for row in rows:
            if not isinstance(row, dict):
                continue
            if self._rate_limited():
                break
            try:
                trade = await self._adopt_open_position(client, row, now)
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    break
                self.last_error = f'Could not manage an open position: {self._why(exc)}'
                continue
            if trade is not None and trade.symbol not in self.positions:
                self.positions[trade.symbol] = trade
                self.position_price = self._marks.get(trade.symbol) or trade.entry
                self.risk_note = (f'Adopted open {trade.symbol} position from account '
                                  f'{self.plan.account_label}: '
                                  f'{"long" if trade.side > 0 else "short"} x{trade.qty:g} @ {trade.entry:.6g}, '
                                  f'stop {trade.stop:.6g}.')

    def _release_manage_only(self) -> None:
        """Stop scanning a market that was added only to manage an old position."""
        for symbol in list(self._manage_only):
            if symbol in self.positions:
                continue
            self._manage_only.discard(symbol)
            self.markets.pop(symbol, None)
            self.dropped.pop(symbol, None)
            for tf in self.tfs:
                self._engines.pop((symbol, tf), None)
            self._quote_ts.pop(symbol, None)
            self._bid_cache.pop(symbol, None)
            self._failed_until.pop(symbol, None)
            self._marks.pop(symbol, None)
            self._market_ids.pop(symbol, None)
            self._pending_exit.pop(symbol, None)
            self._public_quote_cache.pop(symbol, None)

    def _fetch_balance(self) -> float | None:
        from bot.engine import UserTradingEngine
        client, cfg = self._client, self.config
        from bot.margin import fetch_account_funds
        equity, free = fetch_account_funds(client, cfg.account_id, cfg.account_spec)
        if equity is not None:
            self._equity_live = equity      # risk % is sized off equity
        if free is not None:                # qty is capped by free margin
            if equity is None:
                self._equity_live = free
            return free
        getter = getattr(client, 'get_account_balance', None)
        if callable(getter):
            direct = getter(account_id=cfg.account_id, account_spec=cfg.account_spec)
            try:
                value = float(direct) if direct is not None else 0.0
            except (TypeError, ValueError):
                value = 0.0
            if math.isfinite(value) and value > 0:
                return value
        want_id = str(cfg.account_id or '').strip().lower()
        want_name = str(cfg.account_spec or '').strip().lower()
        for account in client.list_accounts():
            if str(account.get('id', '')).strip().lower() == want_id \
                    or str(account.get('name', '')).strip().lower() == want_name:
                return UserTradingEngine._extract_balance_value(account)   # never another account's balance
        return None

    async def _refresh_balance(self, now: float) -> None:
        if not self.plan.real or now - self._balance_ts < 30.0 or self._rate_limited(now):
            return
        self._balance_ts = now
        try:
            value = await asyncio.to_thread(self._fetch_balance)
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit(now)
            return
        self._note_broker_ok()
        if value is not None and math.isfinite(value) and value > 0:
            self._balance = value

    def _equity(self) -> float | None:
        if self.plan.real:
            return self._equity_live if self._equity_live else self._balance
        return self.starting_balance + self.total_realized

    def _place_order(self, symbol: str, side: str, qty: float, stop: float,
                     target: float | None = None) -> Any:
        kwargs = dict(account_spec=self.config.account_spec, account_id=self.config.account_id,
                      symbol=symbol, side=side, quantity=qty)
        bracket_kwargs = dict(kwargs, stop_loss_price=stop)
        if target is not None:            # always-in trades have no take-profit
            bracket_kwargs['take_profit_price'] = target
        try:   # native bracket where the broker supports it (engine-side stop/target stay as a safety net)
            return self._client.place_market_order(**bracket_kwargs)
        except TypeError:
            return self._client.place_market_order(**kwargs)

    async def _broker_flatten(self, symbol: str, side: int, qty: float) -> str:
        """Close the position on the ACTIVE account. Returns 'closed' | 'already_flat' | 'unverified'."""
        known, held, _s, _e = await self._broker_position(symbol)
        if known and held <= 0:
            return 'already_flat'
        closer = getattr(self._client, 'close_symbol_position', None)
        if callable(closer):
            await asyncio.to_thread(closer, account_id=self.config.account_id, symbol=symbol)
        else:
            await asyncio.to_thread(
                self._client.place_market_order, account_spec=self.config.account_spec,
                account_id=self.config.account_id, symbol=symbol,
                side='sell' if side > 0 else 'buy', quantity=held if known and held > 0 else qty)
        if not known:
            return 'closed'          # this broker cannot report positions; nothing to verify against
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _k, left, _s, _e = await self._broker_position(symbol)
            if left <= 0:
                return 'closed'
            await asyncio.sleep(0.15)
        return 'unverified'

    async def _open_real(self, trade: PaperTrade, price: float, now: float, allow_add: bool = False) -> PaperTrade | None:
        """Send the entry to the active account. Returns the trade as actually filled, or None."""
        symbol = trade.symbol
        if self._rate_limited():
            self.skip = self._rl_note or 'Broker rate limit; entry skipped until the pause ends.'
            return None
        # Spread guard: never send an order when the live spread is wide enough
        # to hit the stop at entry. Applies to scanner, chart and reverse entries.
        ask = float(price)
        supported, spread_val = await self._spread_for(self._client, symbol, ask)
        if supported and spread_val is None:
            if self._rate_limited():
                self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                return None
            self.skip = f'{symbol}: spread could not be read (bid quote failed); entry skipped.'
            self._failed_until[symbol] = time.time() + 2.0
            return None
        spread = float(spread_val or 0.0)
        if spread > 0:
            if ask > 0 and spread / ask * 100.0 > _max_spread_pct(symbol):
                self.skip = f'{symbol}: spread too wide ({_spread_text(symbol, ask, spread)}); entry skipped.'
                return None
            stop_dist = abs(ask - float(trade.stop))
            if not math.isfinite(stop_dist) or stop_dist < spread * SPREAD_STOP_FACTOR:
                self.skip = (f'{symbol}: spread too wide ({_spread_text(symbol, ask, spread)}) for a '
                             f'{_spread_text(symbol, ask, stop_dist)} stop; entry skipped.')
                return None
        try:
            _known, held, _s, _e = await self._broker_position(symbol)
            self._note_broker_ok()
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit()
                self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                return None
            self.skip = f'{symbol}: could not read the account position ({self._why(exc)}); entry skipped.'
            self._failed_until[symbol] = time.time() + 10
            return None
        if held > 0 and not allow_add:
            self.skip = f'{symbol}: a position AllOut did not open is already on this account; leaving it alone.'
            self._failed_until[symbol] = time.time() + 60
            return None
        qty = trade.qty
        cap = getattr(self._client, 'quantity_for_risk', None)
        if callable(cap):      # margin-aware brokers: never ask for more than the account can carry
            try:
                import inspect
                params = inspect.signature(cap).parameters
                extra = {k: getattr(self.config, k) for k in ('account_id', 'account_spec') if k in params}
                allowed = float(await asyncio.to_thread(
                    lambda: cap(symbol, float(price), float(trade.stop), float(trade.risk_money), float(qty), **extra)))
            except Exception as exc:  # no broker specs = no order
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                    return None
                self.skip = f'{symbol}: could not size to risk ({self._why(exc)}).'
                self._failed_until[symbol] = time.time() + 60
                return None
            if not math.isfinite(allowed) or allowed <= 0:
                self.skip = f'{symbol}: free margin cannot cover the minimum size.'
                self._failed_until[symbol] = time.time() + 60
                return None
            qty = min(qty, allowed)
        own_margin = getattr(self._client, 'handles_margin', False)
        try:     # final margin guard off a live free-margin read
            from bot.engine import _symbol_meta, _asset_class_for
            from bot.margin import cap_qty_by_margin, margin_per_unit
            self._balance_ts = 0.0
            await self._refresh_balance(time.time())
            if self._rate_limited():
                self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                return None
            ts, tv = _symbol_meta(symbol)
            mpu = await asyncio.to_thread(
                margin_per_unit, symbol, float(price), tv / ts if ts > 0 else 1.0,
                _asset_class_for(symbol), self._client,
                float(getattr(self.config.strategy, 'margin_per_contract_override', 0.0)))
            qty = qty if own_margin else cap_qty_by_margin(qty, self._balance, mpu,
                                    float(getattr(self.config.strategy, 'margin_buffer', 0.95)),
                                    whole=self.markets.get(symbol) == 'futures')
            if qty <= 0:
                self.skip = f'{symbol}: free margin cannot cover the minimum size.'
                self._failed_until[symbol] = time.time() + 30
                return None
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit()
                self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                return None
        if self._rate_limited():
            self.skip = self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
            return None
        whole = self.markets.get(symbol) == 'futures' and not own_margin  # CFD lots are fractional
        qty = float(math.floor(qty)) if whole else math.floor(qty * 100 + 1e-9) / 100
        if qty <= 0:
            self.skip = f'{symbol}: risk budget cannot cover the minimum size.'
            return None
        try:
            await asyncio.to_thread(self._place_order, symbol, 'buy' if trade.side > 0 else 'sell',
                                    qty, trade.stop, trade.target)
        except Exception as exc:
            reason = self._why(exc)
            rate_limited = self._is_rate_limit(exc) or self._is_rate_limit(reason)
            if rate_limited:
                self._note_rate_limit()
                self.skip = self._rl_note or f'{symbol} {trade.mode}: broker rate limit; entry skipped until the pause ends.'
                return None
            self.last_error = f'{symbol}: order rejected ({reason}).'
            low = reason.lower()
            closed = any(w in low for w in ('market closed', 'market is closed', 'outside', 'session', 'not tradable', 'trading hours', 'closed', 'not allowed'))
            if closed:
                until = time.time() + MARKET_CLOSED_RETRY_SECONDS
                self._closed_until[symbol] = max(self._closed_until.get(symbol, 0.0), until)
                self._failed_until[symbol] = max(self._failed_until.get(symbol, 0.0), self._closed_until[symbol])
                hint = ' The market is closed. AllOut will retry in about a minute.'
            else:
                self._failed_until[symbol] = time.time() + 300
                hint = ' AllOut will retry later.' if 'not tradable' in low or 'symbol' in low else ''
            self.skip = f'{symbol} {trade.mode}: order rejected by the broker ({reason}).{hint}'
            return None
        entry, filled = price, qty
        self._note_broker_ok()
        if callable(getattr(self._client, 'get_open_position', None)):
            confirmed: tuple[float, float] | None = None
            confirmation_limited = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and confirmed is None:
                if self._rate_limited():
                    confirmation_limited = True
                    break
                try:
                    _k, got, got_side, got_entry = await self._broker_position(symbol)
                    self._note_broker_ok()
                except Exception as exc:
                    if self._is_rate_limit(exc):
                        self._note_rate_limit()
                        confirmation_limited = True
                        break
                    got = 0.0
                if got > 0 and got_side == trade.side:
                    confirmed = (got, got_entry)
                else:
                    await asyncio.sleep(0.15)
            if confirmation_limited:
                # The order may be filled, but the broker is throttling reads.
                # Never flatten blind or drop the symbol: adoption re-checks the
                # account after the automatic pause ends.
                self.last_error = (f'{symbol}: order sent; fill check delayed by the broker-side rate limit. '
                                   'AllOut will re-check the account automatically after the pause.')
                self._failed_until[symbol] = (self._rate_limited_until or time.time()) + 2.0
                self.skip = self._rl_note or self.last_error
                return None
            if confirmed is None:
                # Order state unknown: never leave an untracked position behind.
                try:
                    await self._broker_flatten(symbol, trade.side, qty)
                except Exception:
                    pass
                self.last_error = f'{symbol}: order sent but no fill was confirmed; flattened to be safe. Check the account.'
                self._failed_until[symbol] = time.time() + 300
                return None
            filled, fill_price = confirmed
            entry = fill_price if fill_price > 0 else price
        scale = filled / trade.qty if trade.qty > 0 else 1.0
        return replace(trade, entry=entry, qty=filled, base_qty=filled, cost=trade.cost * scale,
                       risk_money=trade.risk_money * scale)

    async def _sync_position(self, p: PaperTrade, price: float, now: float) -> None:
        """Reconcile with the account: native stop/target, a manual close or a margin call can end the trade."""
        if p is None or self._rate_limited(now):
            return
        self._last_sync[p.symbol] = now
        try:
            known, qty, side, _entry = await self._broker_position(p.symbol)
            self._note_broker_ok()
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit(now)
                return
            self.last_error = f'{p.symbol}: could not verify the position ({self._why(exc)}).'
            return
        if not known:
            return
        if qty > 0 and side == p.side:
            p.qty = qty
            return
        if qty > 0:     # flipped by someone else: stop trading rather than fight the account owner
            self.last_error = f'{p.symbol}: position on the account no longer matches AllOut. Scanner stopped; check the account.'
            self._stop.set()
        crossed_target = p.target is not None and p.side * (price - p.target) >= 0
        crossed_stop = p.side * (price - p.stop) <= 0
        reason = 'broker_target' if crossed_target else ('broker_stop' if crossed_stop else 'broker_exit')
        # The broker closed the position (stop, target, manual exit). Book the
        # real exit fill from the broker: never report a win on a losing exit.
        row = await self._broker_close_row(p, now)
        if row is not None and await self._book_broker_row(p, row, now, reason):
            return
        has_reader = callable(getattr(self._client, 'recent_closed_positions', None))
        if crossed_stop or crossed_target:
            level = p.target if crossed_target else p.stop
            await self._book(p, level if level is not None else price, now, reason)
            return
        if has_reader:
            if self._rate_limited(now):
                return          # exact fill read retries after the broker pause
            tries = int(self._exit_probe.get(p.symbol, 0)) + 1
            self._exit_probe[p.symbol] = tries
            if tries < 6:
                self.last_error = (f'{p.symbol}: closed on the broker; reading the exact exit fill '
                                   f'(try {tries}/6)...')
                return
        await self._book(p, price, now, reason)

    @staticmethod
    def _risk_unit(p: PaperTrade) -> float:
        stop = p.initial_stop if p.initial_stop > 0 else p.stop
        risk = abs(p.entry - stop)
        if risk <= 0:
            risk = abs(p.entry) * 0.006
        return max(risk, 1e-12)

    def _r_multiple(self, p: PaperTrade, price: float) -> float:
        return p.side * (price - p.entry) / self._risk_unit(p)

    def _market_ctx(self, signal: Any, symbol: str, price: float, spread: float = 0.0) -> dict[str, Any]:
        """Market snapshot (trend, volatility, indicators) saved on every entry."""
        try:
            from bot import neural
            from bot.engine import _asset_class_for
            atr = float(getattr(signal, 'atr', 0.0) or 0.0) if signal is not None else 0.0
            st = int(getattr(signal, 'supertrend_direction', 0) or 0) if signal is not None else 0
            sma = getattr(signal, 'sma_value', None) if signal is not None else None
            ema_fast = getattr(signal, 'ema_fast_value', None) if signal is not None else None
            ema_slow = getattr(signal, 'ema_slow_value', None) if signal is not None else None
            market = neural.market_tags(
                price, atr, asset_class=_asset_class_for(symbol), supertrend_direction=st,
                sma_value=sma, ema_fast=ema_fast, ema_slow=ema_slow,
                spread=spread if spread and spread > 0 else None)
            if signal is not None:
                if getattr(signal, 'supertrend_line', None):
                    market['supertrend'] = round(float(signal.supertrend_line), 8)
                if sma:
                    market['sma'] = round(float(sma), 8)
                if ema_fast:
                    market['ema_fast'] = round(float(ema_fast), 8)
                if ema_slow:
                    market['ema_slow'] = round(float(ema_slow), 8)
                if getattr(signal, 'target_price', None):
                    market['signal_target'] = round(float(signal.target_price), 8)
            return market
        except Exception:  # noqa: BLE001 - context is best effort
            return {'asset_class': 'unknown', 'price': price, 'trend': 'unknown', 'volatility': 'unknown'}

    def _entry_context(self, *, symbol: str, mode: str, tf: int, side: int, quality: float,
                       setup_label: str, market: dict[str, Any], risk_mult: float,
                       risk_why: str, planned_rr: float | None, note: str, source: str,
                       now: float, plan: dict[str, Any] | None = None,
                       entry: float = 0.0, stop: float = 0.0, target: float | None = None,
                       qty: float = 0.0, risk_pct: float = 0.0,
                       rank: Any = None, total: Any = None, score: Any = None,
                       alternatives: Any = None) -> dict[str, Any]:
        ctx: dict[str, Any] = {}
        try:
            ctx = self.brain.entry_context(
                self.uid, symbol, mode, int(tf or 0), time.gmtime(now).tm_hour,
                side=side, quality=quality, account=self.plan.mode,
                setup_label=setup_label, market=market, risk_mult=risk_mult,
                risk_why=risk_why, scan='real' if self.plan.real else True,
                now=now, planned_rr=planned_rr, note=note, source=source)
        except Exception:  # noqa: BLE001 - context must never block an entry
            ctx = {
                'version': 1, 'source': source,
                'strategy': {'mode': mode, 'setup_label': setup_label, 'tf': int(tf or 0),
                             'side': side, 'quality': quality, 'note': note},
                'market': dict(market or {}),
                'edge': {'account': self.plan.mode, 'risk_mult': risk_mult,
                         'reason': risk_why, 'source': 'prior'},
            }
        if isinstance(plan, dict) and plan:
            ctx['plan'] = {k: plan.get(k) for k in (
                'n', 'target_scale', 'protect', 'trail_scale', 'risk_scale',
                'risk_action', 'reason', 'scope')}
        try:
            from bot import narrative
            narrative.attach(
                ctx, symbol=symbol, side=side, entry=entry, stop=stop, target=target,
                qty=qty, account=self.plan.mode, risk_pct=risk_pct, rank=rank,
                total=total, score=score, alternatives=alternatives,
                source=source, note=note)
        except Exception:  # noqa: BLE001 - narrative must never block an entry
            pass
        return ctx

    async def _close_partial(self, p: PaperTrade, price: float, now: float) -> None:
        """Bank a fraction of the position at the partial-profit R multiple."""
        if p.partial_done or p.partial_fraction <= 0 or p.qty <= 0:
            return
        p.partial_done = True
        base = p.base_qty if p.base_qty > 0 else p.qty
        want = base * max(0.0, p.partial_fraction)
        if want <= 0:
            return
        whole = self.markets.get(p.symbol) == 'futures'
        if whole:
            qty = float(math.floor(want + 1e-9))
            keep = 1.0
        else:
            qty = math.floor(want * 100 + 1e-9) / 100.0
            keep = 0.01
        if qty >= p.qty - 1e-9:
            qty = math.floor((p.qty - keep) * (1.0 if whole else 100.0) + 1e-9) / (1.0 if whole else 100.0)
        if qty <= 0:
            return
        broker_row: dict[str, Any] | None = None
        if self.plan.real:
            closer = getattr(self._client, 'close_partial_position', None)
            if not callable(closer):
                self.risk_note = (f'{p.symbol}: partial exits are not supported by this broker; '
                                  'the full position is managed to target/stop.')
                return
            try:
                await asyncio.to_thread(closer, account_id=self.config.account_id,
                                        symbol=p.symbol, quantity=qty)
                self._note_broker_ok()
            except Exception as exc:
                p.partial_done = False
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                else:
                    self.last_error = f'{p.symbol}: partial exit failed ({self._why(exc)}).'
                return
            broker_row = await self._broker_close_row(p, now, qty=qty)
        if broker_row is not None:
            try:
                row_exit = float(broker_row.get('exit') or 0.0)
                if math.isfinite(row_exit) and row_exit > 0:
                    price = row_exit
            except (TypeError, ValueError):
                pass
            row_pnl: float | None = None
            try:
                if broker_row.get('pnl') is not None:
                    parsed = float(broker_row['pnl'])
                    if math.isfinite(parsed):
                        row_pnl = parsed
            except (TypeError, ValueError):
                row_pnl = None
            gross = (row_pnl if row_pnl is not None
                     else (price - p.entry) * p.side * qty * p.point_value)
            fee_val, swap_val = self._broker_row_charges(broker_row)
            fee = fee_val + swap_val
            try:
                row_id = int(broker_row.get('id') or 0)
            except (TypeError, ValueError):
                row_id = 0
            if row_id and row_id not in p.used_close_ids:
                p.used_close_ids.append(row_id)
        else:
            gross = (price - p.entry) * p.side * qty * p.point_value
            fee = p.cost * min(1.0, qty / max(p.qty, 1e-12))
        p.realized_gross += gross
        p.realized_fees += fee
        estimated_share = p.cost * min(1.0, qty / max(p.qty, 1e-12))
        p.cost = max(0.0, p.cost - estimated_share)
        p.qty -= qty
        try:
            await asyncio.to_thread(self.brain.record_trade, user_id=self.uid, allout=True,
                is_paper=self.plan.is_paper, executed=self.plan.real, broker=self.broker,
                opened_at=p.opened_at, closed_at=now, symbol=p.symbol, mode=p.mode, tf=p.tf,
                side=p.side, qty=qty, entry=p.entry, exit=price, gross=gross, fees=fee,
                risk_money=p.risk_money * (qty / max(base, 1e-12)), exit_reason='partial_target',
                quality=p.quality, risk_mult=p.multiplier, note=p.note, levels_set=p.levels_set,
                setup_label=p.setup_label, flip_from_side=p.flip_from_side, stop_price=float(p.stop),
                context=p.context)
        except Exception:
            self.last_error = 'Partial trade could not be saved.'
        self.risk_note = (f'{p.symbol}: took {qty:g} off near {self._r_multiple(p, price):.2f}R; '
                          f'{p.qty:g} left.')

    async def _scale_in(self, p: PaperTrade, price: float, now: float) -> None:
        """Add a fraction of base size once the trade is in profit (paper simulation)."""
        if p.scale_in_done or p.scale_in_fraction <= 0:
            return
        p.scale_in_done = True
        base = p.base_qty if p.base_qty > 0 else p.qty
        want = base * max(0.0, p.scale_in_fraction)
        whole = self.markets.get(p.symbol) == 'futures'
        qty = float(math.floor(want + 1e-9)) if whole else math.floor(want * 100 + 1e-9) / 100.0
        if qty <= 0:
            return
        if self.plan.real:
            self.risk_note = (f'{p.symbol}: scale-in adds are paper-only for now; '
                              'no extra order was sent.')
            return
        old_qty = p.qty
        try:
            overrides = self.brain._settings_cached(self.uid).get('fees') or {}
            cost_price = round_trip_cost_price(p.symbol, price, overrides)
        except Exception:
            cost_price = p.cost / max(old_qty * p.point_value, 1e-12)
        add_cost = cost_price * p.point_value * qty
        if old_qty + qty > 0:
            p.entry = (p.entry * old_qty + price * qty) / (old_qty + qty)
        p.qty = old_qty + qty
        p.cost += add_cost
        p.risk_money += qty * (abs(price - p.stop) + cost_price) * p.point_value
        self.risk_note = f'{p.symbol}: added {qty:g} on the +1R scale-in; now {p.qty:g}.'

    @staticmethod
    def _broker_row_charges(row: dict[str, Any]) -> tuple[float, float]:
        """(commission, swap) from one broker closed-position row. Missing = 0."""
        out: list[float] = []
        for keys in (('fee', 'commission', 'fees'),
                     ('swap', 'swapFee', 'swap_fee', 'rollover', 'financing',
                      'funding', 'fundingFee')):
            val = 0.0
            for key in keys:
                try:
                    if row.get(key) is not None:
                        parsed = float(row[key])
                        if math.isfinite(parsed):
                            val = parsed
                            break
                except (TypeError, ValueError):
                    continue
            out.append(val)
        return out[0], out[1]

    async def _book(self, p: PaperTrade, price: float, now: float, reason: str, *,
                    exit_price: float | None = None, gross_override: float | None = None,
                    fee_override: float | None = None) -> None:
        if p is None or self.positions.get(p.symbol) is not p:
            return
        if exit_price is not None:
            try:
                px = float(exit_price)
                if math.isfinite(px) and px > 0:
                    price = px
            except (TypeError, ValueError):
                pass
        rem_gross = (price - p.entry) * p.side * p.qty * p.point_value
        gross = p.realized_gross + rem_gross
        if gross_override is not None:
            try:
                real_gross = float(gross_override)
                if math.isfinite(real_gross):
                    # Broker closed-position P&L is the truth (same number as the app).
                    gross = p.realized_gross + real_gross
            except (TypeError, ValueError):
                pass
        fees = p.realized_fees + p.cost
        if fee_override is not None:
            try:
                real_fee = float(fee_override)
                if math.isfinite(real_fee):
                    # Broker commission + swap are the truth; never add the
                    # bot's own cost estimate on top of a real broker fill.
                    fees = p.realized_fees + real_fee
            except (TypeError, ValueError):
                pass
        net = gross - fees
        self.positions.pop(p.symbol, None)  # Never book the same close twice.
        self._exit_probe.pop(p.symbol, None)
        self._pending_exit.pop(p.symbol, None)
        self.net += net
        self.fees += fees
        self.total_realized += net
        self.last_exit, self.last_exit_time = reason, now
        try:
            self._record_result(net, now)
        except Exception:
            pass
        if p.qty <= 0:
            return
        try:
            await asyncio.to_thread(self.brain.record_trade, user_id=self.uid, allout=True,
                is_paper=self.plan.is_paper, executed=self.plan.real, broker=self.broker,
                opened_at=p.opened_at, closed_at=now,
                symbol=p.symbol, mode=p.mode, tf=p.tf, side=p.side, qty=p.qty, entry=p.entry,
                exit=price, gross=gross, fees=fees, net=net, risk_money=p.risk_money,
                exit_reason=reason, quality=p.quality, risk_mult=p.multiplier, note=p.note,
                levels_set=p.levels_set, setup_label=p.setup_label,
                flip_from_side=p.flip_from_side, stop_price=float(p.stop), context=p.context)
        except Exception:
            self.last_error = 'Trade could not be saved; new entries paused.'
            self._stop.set()
        try:      # learning guard: log the trade in R for its active rule
            from bot import chart_rules
            chart_rules.note_trade(self.uid, p.setup_label, symbol=p.symbol, net=net,
                                   risk_money=p.risk_money, mode=self.plan.mode, now=now)
        except Exception:  # noqa: BLE001 - learning must never block booking
            pass
        try:      # win/loss card with the PnL on an anime picture (never blocks trading)
            from bot.result_cards import spawn_result_card
            lesson = ''
            if 'opposite-side flip' in str(p.note or '').lower():
                lesson = 'Opposite-side flip trade (big-loss review)'
            elif net < 0:
                try:
                    from bot import discovery
                    _opp = discovery.opposite_side_plan(
                        self.uid, p.symbol, p.mode, p.side, p.tf, now=now,
                        account=self.plan.mode, setup_label=p.setup_label or None)
                    if int(_opp.get('n') or 0) >= 2:
                        lesson = (f"Opposite-side study: {int(_opp.get('hits') or 0)}/"
                                  f"{int(_opp.get('n') or 0)} big losses reversed")
                except Exception:  # noqa: BLE001
                    pass
            try:
                from bot import narrative
                story = narrative.why_of(p.context or {}, p.note)
                if story:
                    lesson = (lesson + ' · ' if lesson else '') + f'Why: {story}'
            except Exception:  # noqa: BLE001
                pass
            spawn_result_card(chat_id=self.uid, net=net, risk_money=p.risk_money,
                              symbol=p.symbol, side=p.side, tf=p.tf,
                              setup=p.setup_label or p.mode,
                              account_mode=self.plan.mode, exit_reason=reason,
                              entry=p.entry, exit=price, lesson=lesson)
        except Exception:
            pass

    # ------------------------------------------------ exact broker exit fills
    @staticmethod
    def _normalize_chart_tf(tf: Any) -> int:
        """Bar size a chart setup was seen on; 15m only when unknown."""
        try:
            want = int(tf or 0)
        except (TypeError, ValueError):
            want = 0
        if want <= 0:
            return 900
        for size in CHART_TIMEFRAMES:
            if want <= size:
                return size
        return CHART_TIMEFRAMES[-1]

    def _match_close_row(self, p: PaperTrade, rows: list[dict[str, Any]], now: float,
                         *, qty: float | None = None) -> dict[str, Any] | None:
        """Pick the broker closed-position row for this trade.

        A partial exit consumes its own close row. The final close can fall
        back to a broker row whose quantity differs from the remaining size.
        """
        want_side = 'buy' if p.side > 0 else 'sell'
        want_sym = self._squash(p.symbol)
        want_qty = float(qty if qty is not None else p.qty)
        base_qty = max(float(p.base_qty or p.qty or want_qty or 0.0), want_qty, 1e-12)
        is_partial_request = qty is not None and abs(want_qty - p.qty) > 1e-9
        after_partial = bool(getattr(p, 'partial_done', False)
                             or (p.base_qty and want_qty < p.base_qty * 0.999))
        allow_loose = after_partial and not is_partial_request
        used = {int(x) for x in getattr(p, 'used_close_ids', []) if str(x).lstrip('-').isdigit()}
        strict: tuple[tuple[float, float, float], dict[str, Any]] | None = None
        loose: tuple[tuple[float, float, float], dict[str, Any]] | None = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get('side') or '').strip().lower() != want_side:
                continue
            if self._squash(row.get('symbol') or '') != want_sym:
                continue
            try:
                row_id = int(row.get('id') or 0)
            except (TypeError, ValueError):
                row_id = 0
            if row_id and row_id in used:
                continue
            try:
                ts = float(row.get('ts') or 0.0) / 1000.0
                entry = float(row.get('entry') or 0.0)
                row_qty = float(row.get('qty') or 0.0)
                exit_px = float(row.get('exit') or 0.0)
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (ts, entry, row_qty, exit_px)):
                continue
            if exit_px <= 0 or entry <= 0 or row_qty <= 0:
                continue
            if ts < p.opened_at - 120.0 or ts > now + 120.0:
                continue
            entry_tol = max(abs(p.entry) * 0.005, 1e-9)
            if abs(entry - p.entry) > entry_tol:
                if not (allow_loose and abs(entry - p.entry) <= max(abs(p.entry) * 0.02, 1e-9)):
                    continue
            qty_tol = max(want_qty * 0.05, 1e-6)
            qty_close = abs(row_qty - want_qty) <= qty_tol
            score = (abs(ts - now), abs(entry - p.entry), abs(row_qty - want_qty))
            if qty_close:
                if strict is None or score < strict[0]:
                    strict = (score, row)
            elif allow_loose and row_qty <= base_qty * 1.05 + 1e-9:
                if loose is None or score < loose[0]:
                    loose = (score, row)
        best = strict or loose
        return best[1] if best else None

    async def _broker_close_row(self, p: PaperTrade, now: float, *,
                                qty: float | None = None) -> dict[str, Any] | None:
        """Read the real broker exit fill for a position that is gone."""
        reader = getattr(self._client, 'recent_closed_positions', None)
        if not callable(reader):
            return None
        try:
            rows = await asyncio.to_thread(reader, account_id=self.config.account_id)
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit(now)
            return None
        self._note_broker_ok()
        return self._match_close_row(p, rows if isinstance(rows, list) else [], now, qty=qty)

    async def _book_broker_row(self, p: PaperTrade, row: dict[str, Any], now: float,
                               reason: str = 'broker_exit') -> bool:
        """Book a close from the broker's own row: real exit price and real P&L."""
        try:
            exit_px = float(row.get('exit') or 0.0)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(exit_px) and exit_px > 0):
            return False
        gross: float | None = None
        try:
            if row.get('pnl') is not None:
                gross = float(row['pnl'])
                if not math.isfinite(gross):
                    gross = None
        except (TypeError, ValueError):
            gross = None
        # Broker commission + swap from the same closed row are the truth.
        # Missing fields mean zero: never add the bot's own estimate on a real fill.
        fee_val, swap_val = self._broker_row_charges(row)
        broker_fee = fee_val + swap_val
        try:
            row_id = int(row.get('id') or 0)
        except (TypeError, ValueError):
            row_id = 0
        if row_id and row_id not in p.used_close_ids:
            p.used_close_ids.append(row_id)
        if reason.startswith('broker'):
            tol = max(abs(exit_px) * 0.0005, 1e-9)
            if p.stop > 0 and abs(exit_px - p.stop) <= max(abs(p.stop) * 0.002, tol) and p.side * (exit_px - p.stop) <= tol:
                reason = 'broker_stop'
            elif p.target is not None and abs(exit_px - p.target) <= max(abs(p.target) * 0.002, tol) and p.side * (exit_px - p.target) >= -tol:
                reason = 'broker_target'
        await self._book(p, exit_px, now, reason, exit_price=exit_px, gross_override=gross,
                         fee_override=broker_fee)
        return True

    async def _close(self, p: PaperTrade, price: float, now: float, reason: str,
                    level: float | None = None) -> bool:
        """Exit one trade. Real mode closes it on the account first; booking
        follows only once flat. Returns True when the position is gone."""
        if p is None or self.positions.get(p.symbol) is not p:
            return False
        if not self.plan.real:
            await self._book(p, level if level is not None else price, now, reason)
            return self.positions.get(p.symbol) is not p
        if now < self._close_retry_at:
            return False
        if self._rate_limited(now):
            self._close_retry_at = now + 1.0
            return False
        try:
            result = await self._broker_flatten(p.symbol, p.side, p.qty)
            self._note_broker_ok()
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit(now)
                self._close_retry_at = now + 1.5
                return False
            self.last_error = f'{p.symbol}: exit failed ({self._why(exc)}); retrying.'
            self._close_retry_at = now + 1.5
            return False
        if result == 'unverified':
            self.last_error = f'{p.symbol}: exit sent but the position is still open; retrying.'
            self._close_retry_at = now + 1.5
            return False
        row = await self._broker_close_row(p, now)
        has_reader = callable(getattr(self._client, 'recent_closed_positions', None))
        fallback_reason = f'broker_{reason}' if result == 'already_flat' else reason
        if row is not None and await self._book_broker_row(p, row, now, fallback_reason):
            return self.positions.get(p.symbol) is not p
        # No broker row yet: wait a moment for the fill to land in the order
        # history instead of booking a guessed local quote, then fall back.
        if has_reader:
            if self._rate_limited(now):
                self._close_retry_at = now + 1.0
                return False
            tries = int(self._exit_probe.get(p.symbol, 0)) + 1
            self._exit_probe[p.symbol] = tries
            if tries < 6:
                self._close_retry_at = now + 1.0
                self.last_error = f'{p.symbol}: exit done; reading the exact exit fill (try {tries}/6)...'
                return False
        if result == 'already_flat':     # the broker-side stop/target got there first
            await self._book(p, level if level is not None else price, now, fallback_reason)
        else:
            await self._book(p, price, now, reason)
        return self.positions.get(p.symbol) is not p

    def _size(self, symbol: str, price: float, stop: float, cost: float, value: float,
              risk_pct: float, fixed_qty: float = 0.0) -> tuple[float, str]:
        """Position size, adaptive on every entry and every flip.

        size = (account balance x risk %) / (stop distance + round-trip cost)

        So a wide stop means a smaller position and a tight stop a bigger one,
        and the risk per trade stays the same in dollars as the account grows
        or shrinks. There is deliberately no fixed-lot default: the old code
        capped every entry at `quantity` contracts, which made "risk sizing"
        behave like a constant 1 lot however big the balance was.
        """
        base = self.config.strategy
        step_futures = self.markets.get(symbol) == 'futures'
        if not math.isfinite(risk_pct) or risk_pct <= 0:
            return 0.0, 'Configured risk percent is not usable.'
        if not math.isfinite(value) or value <= 0:
            return 0.0, 'Missing contract value.'
        per_unit = (abs(price - stop) + max(0.0, cost)) * value
        if not math.isfinite(per_unit) or per_unit <= 0:
            return 0.0, 'Risk budget cannot cover minimum size.'
        if fixed_qty > 0:                       # explicit fixed-lot override only
            qty = fixed_qty
            reason = ''
        else:
            equity = self._equity()
            if equity is not None and not (math.isfinite(equity) and equity > 0):
                return 0.0, 'Account balance is not readable.'
            from bot.margin import resolve_risk_usd, resolve_daily_limit
            lim = resolve_daily_limit(equity, base)
            room = max(0.0, lim + self.net) if lim > 0 else None
            mode = str(getattr(base, 'risk_mode', 'auto') or 'auto').lower()
            if equity is None:
                budget = None
            elif mode == 'usd':
                # Fixed dollars per trade: the user's own setting wins.
                budget = resolve_risk_usd(equity, base, self.net, risk_pct)
            else:
                # Percent risk: risk_pct already carries the learned multiplier
                # (_scaled_risk_pct), so the dollars risked match the trade card.
                budget = equity * risk_pct / 100.0
                if mode == 'auto' and lim > 0 and self.net < 0 and -self.net >= lim / 2:
                    budget *= 0.5
            if budget is None:                  # balance feed down: fall back to the daily-loss budget
                if not room:
                    return 0.0, 'Account balance is not readable, so size cannot be risked safely.'
                budget = room
                # No trustworthy balance: stay at the base size, never scale up.
                qty = min(budget / per_unit, max(1.0, float(base.quantity)))
            else:
                # Daily loss is a stop-trading gate (checked in _tick), never a size cap:
                # a $10 risk setting always risks $10, whatever the daily limit is.
                # What is left after costs and the loss budget IS the ceiling -
                # no arbitrary contract cap, so a tight stop on a bigger balance
                # really does buy more size. Margin is capped by the broker
                # helper in _open_real before the order goes out.
                spec = self.__dict__.get('_specs', {}).get(symbol) or {}
                step = spec.get('step') or (1.0 if step_futures else 0.01)
                qty = size_for_risk(budget, per_unit, 0.0, {
                    'value_per_point': 1.0, 'step': step,
                    'min': spec.get('min') or step, 'max': spec.get('max', 0.0)})
            reason = ''
        if step_futures and symbol not in self.__dict__.get('_specs', {}):
            qty = float(math.floor(qty + 1e-9))
        else:
            qty = math.floor(qty * 100 + 1e-9) / 100
        if not math.isfinite(qty) or qty <= 0:
            return 0.0, 'Risk budget cannot cover minimum size.'
        return qty, reason

    def _trail(self, p: PaperTrade, price: float) -> None:
        """Ratchet the stop behind the best price seen (the video's trailing SL)."""
        if p.trail <= 0:
            return
        if p.side > 0:
            p.best = max(p.best or p.entry, price)
            if p.activate > 0 and p.best < p.entry + p.activate:
                return                      # not armed yet: original stop stands
            candidate = p.best - p.trail
            if p.lock > 0 and p.best >= p.entry + p.lock:
                candidate = max(candidate, p.entry + p.lock)
            if candidate > p.stop + 1e-12:
                p.stop = candidate
        else:
            p.best = min(p.best or p.entry, price) if p.best else price
            if p.activate > 0 and p.best > p.entry - p.activate:
                return
            candidate = p.best + p.trail
            if p.lock > 0 and p.best <= p.entry - p.lock:
                candidate = min(candidate, p.entry - p.lock)
            if candidate < p.stop - 1e-12:
                p.stop = candidate

    async def _push_stop(self, p: PaperTrade, now: float) -> None:
        """Keep the broker's stop in step with our trailing stop (real accounts)."""
        if not (self.plan.real and p.trail > 0):
            return
        if self._rate_limited(now):
            return
        min_step = max(abs(float(p.entry)) * 0.0002, abs(float(p.trail)) * 0.05, 1e-12)
        if now - self._stop_sync_ts < TRAIL_SYNC_SECONDS or abs(p.stop - p.sent_stop) < min_step:
            return
        pusher = getattr(self._client, 'update_stop', None) or getattr(self._client, 'modify_position_stop', None)
        if callable(pusher):
            try:
                await asyncio.to_thread(
                    pusher, account_id=self.config.account_id, account_spec=self.config.account_spec,
                    symbol=p.symbol, side='buy' if p.side > 0 else 'sell',
                    quantity=p.qty, stop_loss_price=p.stop)
                p.sent_stop = p.stop
                self._stop_sync_ts = now
                self._note_broker_ok()
            except Exception as exc:      # the local stop still protects the position
                self._stop_sync_ts = now
                if self._is_rate_limit(exc):
                    self._note_rate_limit(now)
                    return
                self.last_error = f'{p.symbol}: trailing stop not pushed ({self._why(exc)}).'
            return
        modifier = getattr(self._client, 'modify_position_stop_loss', None)
        if not callable(modifier):
            return          # broker cannot modify a stop: the scanner still exits on its own
        self._stop_sync_ts = now
        try:
            result = await asyncio.to_thread(
                modifier, account_id=self.config.account_id, symbol=p.symbol,
                side=int(p.side), new_stop_price=float(p.stop))
            self._note_broker_ok()
            if isinstance(result, dict) and result.get('modified') is False:
                if result.get('skipped_worse'):
                    p.sent_stop = p.stop   # the broker's stop is already as tight or tighter
                return      # e.g. the stop is already beyond the market; retry later
            p.sent_stop = p.stop
        except Exception as exc:      # the local stop still protects the position
            if self._is_rate_limit(exc):
                self._note_rate_limit()
                return
            self.last_error = f'{p.symbol}: trailing stop not pushed ({self._why(exc)}).'

    def _send_trade_photo(self, symbol: str, trade: PaperTrade, *, note: str = '',
                          label: str = '') -> None:
        """Send a chart screenshot for a trade AllOut actually took.

        Used by every entry path: scanner signals, chart setups and
        stop-and-reverse. The photo carries the filled trade itself: its
        symbol, entry, stop, target and quantity, on the taken timeframe.
        One photo per trade: a later trade on the same bar gets its own.
        """
        now = time.time()
        if len(self._setup_photo_keys) > 400:
            self._setup_photo_keys = {k: v for k, v in self._setup_photo_keys.items()
                                      if now - v < 3600}
        key = (symbol, trade.mode, trade.side, round(float(trade.entry), 8),
               round(float(trade.qty), 8), float(trade.opened_at))
        if key in self._setup_photo_keys:
            return
        self._setup_photo_keys[key] = now
        try:
            from bot import narrative
            story = narrative.why_of(trade.context or {}, trade.note)
        except Exception:  # noqa: BLE001
            story = ''
        extra = ' '.join(str(note or '').split())
        if extra and story and extra.lower() not in story.lower():
            why = f'{extra} · {story}'
        else:
            why = story or extra
        try:
            from bot.setup_cards import spawn_setup_photo
            spawn_setup_photo(chat_id=self.uid, symbol=symbol, side=trade.side, tf=trade.tf,
                              setup_mode=trade.mode, entry=trade.entry, stop=trade.stop,
                              target=trade.target, qty=trade.qty, label=label, caught=True,
                              note=why[:320], account_mode=self.plan.mode)
        except Exception:
            pass

    def _notify_setup_photos(self, symbol: str, eligible: list[tuple[float, PaperTrade]],
                             best: PaperTrade | None, *, caught: bool, note: str = '') -> None:
        """Send a chart photo only for the trade AllOut actually took.

        Setups that were only seen (skipped, outranked, no free slot, failed
        fill) send no photo.
        """
        if not caught or best is None:
            return
        self._send_trade_photo(symbol, best, note=note)

    async def _replay_gate(self, symbol: str, mode: str, tf: int, now: float) -> str:
        """Why a scanner setup should wait, from a fresh replay on current bars.

        The daily plan and the brain update slowly; this catches a setup that is
        losing on the latest real bars before it takes another trade. Returns
        "" when the setup may trade (a learning error never blocks an entry).
        """
        cache = self.__dict__.setdefault('_gate_cache', {})
        key = (symbol, mode, int(tf))
        hit = cache.get(key)
        if hit and now - hit[0] < 3600.0:
            return hit[1]
        why = ''
        try:
            from bot import live_validation
            try:
                fees = self.brain._settings_cached(self.uid).get('fees') or {}
            except Exception:  # noqa: BLE001
                fees = {}
            cell = await asyncio.to_thread(
                live_validation.fresh_check, self.uid, symbol, mode, int(tf),
                base_settings=self.config.strategy, cost_overrides=fees,
                min_rr=self.rr, trail_enabled=self.trail_enabled)
            if isinstance(cell, dict):
                from bot import profit_gate
                why = profit_gate.live_cell_reason(symbol, mode, cell)
        except Exception:  # noqa: BLE001 - learning must never block trading on an error
            why = ''
        cache[key] = (now, why)
        return why

    def _poc_watch_hits(self, symbol: str, price: float, now: float) -> list[dict[str, Any]]:
        """Queue POC-retest entries only when the live quote touches the armed POC."""
        try:
            from bot import poc_watch
            hits = poc_watch.check(symbol, price, now)
        except Exception:  # noqa: BLE001 - a level watch must never stop the scan
            return []
        if not hits:
            return []
        taken: set[str] = set()
        try:
            taken.update(str(k) for k in (self.positions or {}))
        except Exception:  # noqa: BLE001
            pass
        try:
            for item in self.chart_queue or ():
                if item:
                    taken.add(str(item[0]))
        except Exception:  # noqa: BLE001
            pass
        done: list[dict[str, Any]] = []
        for hit in hits:
            if symbol in taken:
                continue
            try:
                why = self.request_chart_entry(
                    symbol, int(hit["side"]), float(hit["risk"]), float(hit["rr"]),
                    label=str(hit.get("label") or ""), tf=int(hit.get("tf") or 300),
                    ref_price=float(hit.get("price") or price))
            except Exception as exc:  # noqa: BLE001
                why = f'poc queue failed ({type(exc).__name__})'
            if why:
                hit["note"] = str(why)
                log.debug("poc hit skipped %s: %s", symbol, why)
                continue
            taken.add(symbol)
            done.append(hit)
            log.info("poc hit queued: %s side=%+d level=%.6g quote=%.6g",
                     hit.get("label") or symbol, int(hit.get("side") or 0),
                     float(hit.get("level") or 0.0), price)
        return done

    async def _tick(self, symbol: str, price: float, now: float, bid: float | None = None) -> None:
        from bot.engine import _symbol_meta
        tick_meta, tick_value_meta = _symbol_meta(symbol)
        tick_size = float(tick_meta) if math.isfinite(tick_meta) and tick_meta > 0 else 0.0
        self._refresh_config(now)
        base = self.config.strategy
        self._reset_day(now)
        try:                      # resolve skipped-setup shadows against this tick
            from bot import discovery
            discovery.note_price(symbol, price, now)
        except Exception:  # noqa: BLE001
            pass
        self._quote_ts[symbol] = now
        self.last_symbol, self.last_price = symbol, price
        self._poc_watch_hits(symbol, price, now)
        p = self.positions.get(symbol)
        holding = p is not None
        if not holding:
            self._marks[symbol] = price
        if holding:
            # A long exits on the BID (broker stops/targets trigger on bid);
            # a short exits on the ASK (price). This is the real exit quote.
            exit_px = bid if (bid is not None and math.isfinite(bid) and bid > 0 and p.side > 0) else price
            self.position_price = exit_px
            self._marks[symbol] = exit_px
            self._trail(p, exit_px)
            pending_reason = self._pending_exit.get(symbol)
            if pending_reason and not self._rate_limited(now):
                if await self._close(p, exit_px, now, pending_reason):
                    self._pending_exit.pop(symbol, None)
                    return
            # Smart exits: bank partial profit, add size after +1R, then let the
            # normal stop/target handle the rest.
            if p.partial_at_r > 0 and not p.partial_done and self._r_multiple(p, exit_px) >= p.partial_at_r:
                await self._close_partial(p, exit_px, now)
            if p.scale_in_at_r > 0 and not p.scale_in_done and self._r_multiple(p, exit_px) >= p.scale_in_at_r:
                await self._scale_in(p, exit_px, now)
            # Active rules: move the stop to entry once the trade reaches +be_at_r.
            if p.be_at_r > 0 and not p.be_done and self._r_multiple(p, exit_px) >= p.be_at_r:
                be_stop = p.entry
                if (p.side > 0 and be_stop > p.stop) or (p.side < 0 and be_stop < p.stop):
                    p.stop = be_stop
                    p.be_done = True
                    p.note = (f'{p.note} | stop moved to entry at +{p.be_at_r:g}R').strip(' |')
            stop_hit = p.side * (exit_px - p.stop) <= 0
            target_hit = p.target is not None and p.side * (exit_px - p.target) >= 0
            eod_hit = False
            if p.mode in ('orb_retest_5m', 'orb_retest_momentum_5m'):
                from zoneinfo import ZoneInfo
                et_now = datetime.fromtimestamp(now, ZoneInfo('America/New_York'))
                eod_hit = et_now.weekday() >= 5 or (et_now.hour * 60 + et_now.minute) >= 960
            hold_hit = False
            label0 = str(getattr(p, 'setup_label', '') or '')
            if label0.startswith('poi '):
                limit_h = POI_HOLD_HOURS.get(int(p.tf or 0), 24.0)
                hold_hit = (now - p.opened_at) >= limit_h * 3600.0
            elif label0.startswith(('proven ', 'ltf ', 'pa ')):
                limit_h = PROVEN_HOLD_HOURS.get(int(p.tf or 0), 0.0)
                hold_hit = limit_h > 0 and (now - p.opened_at) >= limit_h * 3600.0
            elif label0.startswith(('chart ', 'atm ')):
                try:
                    from bot import chart_rules
                    exit_at = chart_rules.exit_ts(label0, p.opened_at)
                except Exception:  # noqa: BLE001
                    exit_at = 0.0
                hold_hit = exit_at > 0 and now >= exit_at
            if stop_hit or target_hit or eod_hit or hold_hit:
                reason = ('target' if target_hit else ('stop' if stop_hit
                          else ('time_exit' if hold_hit else 'eod_flat')))
                level = p.target if target_hit else None
                closed = await self._close(p, exit_px, now, reason, level)
                if not closed and self._rate_limited(now):
                    # Keep the exit request alive; retry it before any new entry
                    # when the broker pause ends, even if price moved back.
                    self._pending_exit[symbol] = reason
                if closed and p.flip and reason == 'stop' and not self._stop.is_set():
                    # Stop-and-reverse: the same tick that took the stop opens
                    # the opposite side, exactly like the paired pending order.
                    await self._reverse(p, exit_px, now)
            else:
                await self._push_stop(p, now)
                if self.plan.real and now - self._last_sync.get(symbol, 0.0) >= 10.0:
                    await self._sync_position(p, exit_px, now)
            # Falls through on purpose: the market we are in keeps building its
            # bar series, so the indicators are current the moment we are flat.
        if self._stop.is_set():
            return          # a stop request ends the scan
        if self._rate_limited(now):
            self.skip = self._rl_note or self._rate_limit_text(self._rate_limited_until - now)
            return
        brain_settings = self.brain._settings_cached(self.uid)
        if brain_settings.get('auto_levels') and now >= self._level_due.get(symbol, 0.0):
            if (self._level_task is None or self._level_task.done()) and resolve_source(symbol):
                self._level_task = asyncio.create_task(self._refresh_levels(symbol, price, now))
        found: list[tuple[int, str, StrategySignal, bool]] = []
        arming = ''
        for tf in self.tfs:
            key = (symbol, tf)
            st = self._strategy_settings(symbol, tf, now)
            engine = self._engines.get(key)
            if engine is None:
                engine = self._engines[key] = ScalpStrategy(st)
            else:
                engine.update_settings(st)
            # Default basket: each setup runs on its tested bar size. Custom timeframes run every setup on each one.
            modes_tf = self._modes_for_tf(tf)
            if not modes_tf:
                signals = {}
            else:
                try:
                    signals = engine.update_modes(price, modes_tf, event_timestamp=now,
                                                  once_per_bucket=True, tick_size=tick_size)
                except TypeError:
                    signals = engine.update_modes(price, modes_tf, event_timestamp=now, once_per_bucket=True)
            has_levels = any(getattr(st, k) > 0 for k in LEVEL_MAP)
            if holding:
                if p is not None:
                    for _m, _s in signals.items():
                        if getattr(_s, 'exit_now', False) and (not p.mode or _m == p.mode):
                            await self._close(p, exit_px, now, 'time_exit', None)
                            break
                continue        # bar recorded; nothing can be entered on this market
            hit = [(tf, m, s, has_levels) for m, s in signals.items() if s.entry_signal]
            if hit:
                found.extend(hit)
            elif not arming and engine.bars_ready() < 4 * len(self.tfs) + 12:
                arming = f'{symbol} {tf}s: arming {engine.bars_ready()} bars'
        if holding:
            return
        # These gates decide whether a NEW setup may be taken. They apply even
        # when other markets already hold a position (slots): open trades are
        # managed on their own tick before this point, never blocked here.
        gate = getattr(self, '_scan_gate', None)
        if gate is not None and not gate.is_set():
            self.skip = 'Paused for a settings change; no new entry.'
            return
        if now - self.last_exit_time < max(0, base.cooldown_seconds):
            return
        daily_cap = int(getattr(base, 'max_trades_per_day', 0) or 0)
        if daily_cap > 0 and self.count >= daily_cap:
            self.skip = f'Daily trade limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        if base.max_trades_per_session > 0 and self.count >= base.max_trades_per_session:
            self.skip = f'Session trade limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        pause = self._loss_pause_reason(now)
        if pause:
            self.skip = pause
            return
        from bot.margin import resolve_daily_limit, resolve_daily_target
        _lim = resolve_daily_limit(self._equity(), base)
        if _lim > 0 and self.net <= -abs(_lim):
            self.skip = f'Daily loss limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        _tgt = resolve_daily_target(self._equity(), base)
        if _tgt > 0 and self.net >= _tgt:
            self.skip = f'Daily profit target reached (resets at {trading_day.RESET_TEXT}).'
            return
        if not found:
            if arming and not self.positions:
                self.skip = arming
            return
        tick, tick_value = tick_meta, tick_value_meta
        if not all(math.isfinite(x) and x > 0 for x in (tick, tick_value)):
            self.skip = 'Missing tick size or contract value.'
            return
        value = await self._point_value(symbol, tick, tick_value)
        if value is None:
            return
        overrides = brain_settings.get('fees') or {}
        cost = round_trip_cost_price(symbol, price, overrides)
        # Live spread: read bid vs ask before any real entry. A stop closer than
        # a few spreads gets hit by the spread itself, so such setups are skipped.
        spread = 0.0
        if self.plan.real:
            supported, spread_val = await self._spread_for(self._client, symbol, price)
            if supported and spread_val is None:
                if self._rate_limited(now):
                    self.skip = self._rl_note or self._rate_limit_text(self._rate_limited_until - now)
                    return
                self.skip = f'{symbol}: spread could not be read (bid quote failed); entry skipped.'
                self._failed_until[symbol] = now + 2.0
                return
            spread = float(spread_val or 0.0)
            if spread > 0 and price > 0 and spread / price * 100.0 > _max_spread_pct(symbol):
                self.skip = (f'{symbol}: spread too wide ({_spread_text(symbol, price, spread)}); '
                             'entry skipped.')
                return
            if spread > cost:
                cost = spread      # the real round-trip cost is at least the live spread
        fee_gate = float(brain_settings.get('fee_gate_x', 1.5))
        eligible: list[tuple[float, PaperTrade]] = []
        blocked = 0
        spread_blocked = 0
        sl_points = float(getattr(base, 'stop_loss_points', 0.0) or 0.0)
        tp_points = float(getattr(base, 'take_profit_points', 0.0) or 0.0)
        legacy_targets = (
            sl_points == 10.0 and tp_points == 20.0
            and str(getattr(base, 'trailing_mode', 'points') or 'points').lower() == 'points'
            and float(getattr(base, 'trailing_value', 0.0) or 0.0) <= 0
            and float(getattr(base, 'trailing_stop_points', 0.0) or 0.0) <= 0
            and float(getattr(base, 'trailing_lock_in_points', 0.0) or 0.0) == 1.0
        )
        if legacy_targets:
            sl_points = tp_points = 0.0
        slip: dict[str, Any] = {}
        try:
            from bot import discovery
            brain_rows = self.brain.trades(self.uid)
        except Exception:  # noqa: BLE001
            brain_rows = []
        try:
            from bot import discovery
            slip = discovery.slippage_plan(self.uid, symbol, self.plan.mode, now=now,
                                           hour=time.gmtime(now).tm_hour,
                                           rows=brain_rows or None)
        except Exception:  # noqa: BLE001
            slip = {}
        if slip.get('action') == 'pause':
            self.skip = f"{symbol}: {slip.get('reason')}; no new entry."
            return
        block_reason = ''
        for tf, mode, s, has_levels in found:
            try:
                from bot import profit_gate
                profit_why = profit_gate.block_reason(symbol, mode, tf)
            except Exception:  # noqa: BLE001 - keep the scan alive
                profit_why = ''
            if profit_why:
                blocked += 1
                block_reason = block_reason or profit_why
                self.skip = profit_why
                continue
            gate_why = await self._replay_gate(symbol, mode, tf, now)
            if gate_why:
                blocked += 1
                block_reason = block_reason or gate_why
                self.skip = gate_why
                continue
            always_in = mode in ALWAYS_IN_MODES
            side = int(getattr(s, 'entry_signal', 0) or 0)
            # Validated setups keep their own side (no opposite-side flip or
            # stretch fade): their backtest edge is measured on this side only.
            reverse_flip = False
            reverse_why = ""
            flip_from_side = 0
            fade_note = ""
            fade_regime: dict[str, Any] = {}
            slip_note = ""
            trail = act = lock = 0.0
            tp_regime: dict[str, Any] = {}
            if always_in:
                built = flip_levels(price, side, s, tick, cost, base, fee_gate)
                if built is None:
                    blocked += 1
                    continue
                stop, trail = built
                if not self.trail_enabled:
                    trail = 0.0        # fixed stop at entry: no ratchet, flips still fire
                else:
                    rules = self._trail_rules(symbol, price)
                    if rules:          # /settrailing rules replace the ATR trail
                        trail, act, lock = rules
                        stop = (math.floor if side > 0 else math.ceil)(
                            (price - side * trail) / tick) * tick
                        if stop <= 0 or abs(price - stop) < tick * 0.5:
                            blocked += 1
                            continue
                target = None
                if spread > 0 and abs(price - stop) < spread * SPREAD_STOP_FACTOR:
                    blocked += 1
                    spread_blocked += 1
                    continue
            else:
                levels = bracket(
                    price, side, s, tick, cost, self.rr, fee_gate,
                    sl_points=sl_points, tp_points=tp_points, symbol=symbol,
                )
                if levels is None:
                    blocked += 1
                    continue
                stop, target = levels
                if spread > 0 and abs(price - stop) < spread * SPREAD_STOP_FACTOR:
                    blocked += 1
                    spread_blocked += 1
                    continue
                if getattr(s, 'trail_only', False) and tp_points <= 0:
                    target = None          # trailing-only exit; let the winner run
                elif tp_points <= 0:       # an explicit user target is never resized
                    tp_regime = await self._tp_regime(symbol, tf)
                rules = (self._trail_rules(symbol, price, stop_price=stop, atr=getattr(s, 'atr', None))
                         if self.trail_enabled else None)
                if rules:      # /settrailing or preset trailing rules
                    trail, act, lock = rules
                elif getattr(s, 'trail_distance', None) and float(s.trail_distance) > 0:
                    trail = float(s.trail_distance)
                    act = max(0.0, float(getattr(s, 'trail_activation', 0.0) or 0.0))
                    lock = max(0.0, float(getattr(s, 'trail_lock_in', 0.0) or 0.0))
            if slip.get('action') == 'buffer' and stop is not None:
                _buf = float(slip.get('buffer_r') or 0.0)
                _risk_dist = abs(price - stop)
                if _buf > 0 and _risk_dist > 0:
                    stop = price - side * _risk_dist * (1.0 + _buf)
                    stop = (math.floor if side > 0 else math.ceil)(stop / tick) * tick
                    if target is not None:
                        _reward = side * (target - price)
                        if _reward > 0:
                            target = price + side * _reward * (1.0 + _buf)
                            target = (math.ceil if side > 0 else math.floor)(target / tick) * tick
                    if trail > 0:
                        trail *= (1.0 + _buf)
                    slip_note = f"slippage buffer +{_buf:.2f}R"
            try:
                from bot import discovery
                _cd = discovery.same_day_big_loss_plan(
                    self.uid, symbol, mode, side, tf, account=self.plan.mode, now=now,
                    rows=brain_rows or None)
            except Exception:  # noqa: BLE001
                _cd = {}
            if _cd.get('active'):
                blocked += 1
                block_reason = str(_cd.get('reason') or 'same-day cooldown')
                self.skip = block_reason
                continue
            setup_label = str(getattr(s, 'setup_label', '') or '')[:64]
            market_ctx = self._market_ctx(s, symbol, price, spread=spread)
            try:          # volatility reading for context only; never flips or resizes
                from bot import tp_sizing
                if tp_regime:
                    _chase = tp_sizing.stretch_atr(price, side, tp_regime)
                    if _chase is not None:
                        tp_regime['chase_atr'] = round(_chase, 3)
            except Exception:  # noqa: BLE001
                pass
            try:
                from bot import tp_sizing
                fields = tp_sizing.context_fields(tp_regime)
                if market_ctx.get('atr_pct'):
                    fields.pop('atr_pct', None)
                market_ctx.update(fields)
            except Exception:  # noqa: BLE001 - market detail must never block an entry
                pass
            plan: dict[str, Any] = {}
            tp_mult = 1.0
            tp_note = ''
            # Keep the setup's own bracket and normal trailing: no learned target
            # shrink, no forced tight protection trail (those cut validated winners).
            score, mult, reason = self.brain.paper_rank(
                self.uid, symbol, mode, tf, time.gmtime(now).tm_hour,
                'real' if self.plan.real else True,
                quality=float(getattr(s, 'quality_score', 0.0) or 0.0),
                side=side, account=self.plan.mode, now=now,
                setup_label=setup_label or None, market=market_ctx,
            )
            if score is None and str(reason or '').startswith(('live backtest:', 'daily plan skips')):
                # Current-price replay failed, or the approved daily plan cut this
                # market/session/setup: skip it instead of taking a known-losing edge.
                # Watch what it would have done; missed winners revive it later.
                try:
                    from bot import discovery
                    discovery.record_skip(self.uid, symbol, mode, tf, side,
                                          price, stop, target, getattr(s, 'atr', 0.0), now,
                                          str(reason or ''))
                except Exception:  # noqa: BLE001
                    pass
                blocked += 1
                self.skip = reason
                continue
            if reverse_flip and score is None:
                score, mult, reason = 0.0, 0.5, f"reverse setup: {reverse_why}"
            if score is None:  # weak learned stats: rank last at minimum risk
                score, mult = -1.0, 0.25
            if reverse_flip:
                mult = min(float(mult), 1.0)
            risk_pct = _scaled_risk_pct(base, mult)
            if not math.isfinite(risk_pct) or risk_pct <= 0:
                self.skip = 'Configured risk percent is not usable.'
                continue
            fixed_qty = float(getattr(base, 'flip_fixed_qty', 0.0) or 0.0) if always_in else 0.0
            qty, sizing_why = self._size(symbol, price, stop, cost, value, risk_pct, fixed_qty)
            if qty <= 0:
                self.skip = sizing_why
                continue
            per_unit_risk = (abs(price - stop) + cost) * value
            note_txt = str(getattr(s, 'note', '') or '')
            if reverse_flip:
                note_txt = (f"{note_txt} | {reverse_why}" if note_txt else reverse_why)
            if fade_note:
                note_txt = (f"{note_txt} | {fade_note}" if note_txt else fade_note)
            if slip_note:
                note_txt = (f"{note_txt} | {slip_note}" if note_txt else slip_note)
            if tp_note:
                note_txt = (f"{note_txt} | {tp_note}" if note_txt else tp_note)
            planned_rr = None
            if target is not None and price > 0 and abs(price - stop) > 0:
                planned_rr = abs(float(target) - price) / abs(price - stop)
            ctx = self._entry_context(
                symbol=symbol, mode=mode, tf=tf, side=side,
                quality=float(getattr(s, 'quality_score', 0.0) or 0.0),
                setup_label=setup_label, market=market_ctx, risk_mult=mult,
                risk_why=reason, planned_rr=planned_rr, note=note_txt,
                source='scan', now=now, plan=plan, entry=price, stop=stop,
                target=target, qty=qty, risk_pct=risk_pct)
            trade = PaperTrade(symbol, mode, tf, side, price, stop, target, qty,
                               cost * value * qty, value, qty * per_unit_risk, risk_pct, mult,
                               now, s.quality_score, note_txt, has_levels,
                               trail=trail, flip=always_in, best=price, activate=act, lock=lock,
                               initial_stop=stop, base_qty=qty, flip_from_side=flip_from_side,
                               partial_at_r=float(getattr(s, 'partial_at_r', 0.0) or 0.0),
                               partial_fraction=float(getattr(s, 'partial_fraction', 0.0) or 0.0),
                               scale_in_at_r=float(getattr(s, 'scale_in_at_r', 0.0) or 0.0),
                               scale_in_fraction=float(getattr(s, 'scale_in_fraction', 0.0) or 0.0),
                               setup_label=setup_label, context=ctx)
            eligible.append((score + 0.2 * s.quality_score, trade))
        self.setups += len(eligible)
        if not eligible:
            if blocked:
                # Count once per symbol per minute, not once per scan pass.
                if now - self._fee_blocked_at.get(symbol, 0.0) >= 60:
                    self._fee_blocked_at[symbol] = now
                    self.fee_blocked += 1
                if block_reason:
                    self.skip = block_reason
                elif spread_blocked:
                    self.skip = (f'{symbol}: spread too wide ({_spread_text(symbol, price, spread)}) '
                                 f'for {spread_blocked} setup(s) (stop too tight); skipped.')
                else:
                    self.skip = f'{symbol}: {blocked} setup(s) blocked (stop/target, R:R or fees).'
            return
        ranked = sorted(eligible, key=lambda item: item[0], reverse=True)
        best_score, best = ranked[0]
        try:      # record why this setup beat the other setups seen on this market
            from bot import narrative
            alternatives = [
                {'mode': t.mode, 'tf': t.tf, 'setup_label': t.setup_label,
                 'score': round(float(sc), 3)}
                for sc, t in ranked[1:4]
            ]
            narrative.attach(
                best.context, symbol=best.symbol, side=best.side, entry=best.entry,
                stop=best.initial_stop or best.stop, target=best.target, qty=best.qty,
                account=self.plan.mode, risk_pct=best.risk_percent, rank=1,
                total=len(ranked), score=float(best_score), alternatives=alternatives,
                source='scan')
        except Exception:  # noqa: BLE001 - narrative must never block an entry
            pass
        async with self._entry_lock:      # several markets finish a pass at once
            existing = self.positions.get(symbol)
            flipped = False
            # Opposite side: the higher-timeframe setup wins.
            if existing is not None and best.side != existing.side:
                if best.tf <= existing.tf:
                    self.skip = (f'{symbol}: existing {tf_text(existing.tf)} trade outranks '
                                 f'{tf_text(best.tf)} setup; keeping current side.')
                    self._notify_setup_photos(symbol, eligible, best, caught=False,
                                              note=f'existing {tf_text(existing.tf)} trade outranks it')
                    return
                # New setup is on a higher timeframe: close the current trade first.
                closed_ok = await self._close(existing, price, now, 'higher_tf_flip')
                if not closed_ok:
                    self.skip = f'{symbol}: could not close the current trade to flip; keeping it.'
                    self._notify_setup_photos(symbol, eligible, best, caught=False,
                                              note='could not close the current trade to flip')
                    return
                existing = None
                flipped = True
            # Same side: scale in, only if margin allows (like every other entry).
            if existing is not None and best.side == existing.side:
                # Smartest (tightest) stop among the two setups, then tighten a
                # bit more so the combined risk stays inside the budget.
                if best.side > 0:
                    smart_stop = max(existing.stop, best.stop)
                    tightened = price - 0.9 * (price - smart_stop)
                else:
                    smart_stop = min(existing.stop, best.stop)
                    tightened = price + 0.9 * (smart_stop - price)
                if not math.isfinite(tightened) or tightened <= 0 or tightened == price:
                    tightened = smart_stop
                # Margin check for the extra size (real accounts).
                added_qty = best.qty
                added_risk = best.risk_money
                add_trade = dataclasses.replace(best, stop=tightened, qty=best.qty)
                if self.plan.real:
                    filled = await self._open_real(add_trade, price, now, allow_add=True)
                    if filled is None:
                        self._notify_setup_photos(symbol, eligible, best, caught=False,
                                                  note=self.skip or self.last_error or 'the broker did not fill the add')
                        return
                    add_trade = filled
                    added_qty = float(filled.qty)
                    added_risk = float(filled.risk_money)
                # Farther take-profit.
                if existing.target is not None and best.target is not None:
                    new_target = (max(existing.target, best.target) if best.side > 0
                                  else min(existing.target, best.target))
                else:
                    new_target = existing.target if existing.target is not None else best.target
                existing.qty += added_qty
                existing.stop = tightened
                existing.target = new_target
                existing.risk_money += added_risk
                existing.note = (existing.note + ' + ' + best.mode).strip(' +')
                self.position_price = price
                self.skip = ''
                self._notify_setup_photos(symbol, eligible, add_trade, caught=True,
                                          note='scale-in add on the same side')
                return
            if len(self.positions) >= self.max_open:
                self._notify_setup_photos(symbol, eligible, best, caught=False,
                                          note=f'all {self.max_open} slot(s) are in use')
                return
            if self.plan.real:
                best = await self._open_real(best, price, now)
                if best is None:
                    self._notify_setup_photos(symbol, eligible, None, caught=False,
                                              note=self.skip or self.last_error or 'the broker did not fill it')
                    return
            if best.trail > 0:
                best.best = best.entry
            self.positions[best.symbol] = best
            self.position_price = price
            self.count += 1
            self.skip = ''
            self._notify_setup_photos(symbol, eligible, best, caught=True,
                                      note='higher-timeframe flip' if flipped else '')

    async def _reverse(self, closed: PaperTrade, price: float, now: float) -> None:
        """Open the opposite side after a stop-out, using the distance that just
        stopped us out. This is the pending opposite stop order in the videos."""
        from bot.engine import _symbol_meta
        from bot.margin import resolve_daily_limit, resolve_daily_target
        side = -closed.side
        base = self.config.strategy
        daily_cap = int(getattr(base, 'max_trades_per_day', 0) or 0)
        if daily_cap > 0 and self.count >= daily_cap:
            self.skip = f'Daily trade limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        if base.max_trades_per_session > 0 and self.count >= base.max_trades_per_session:
            self.skip = f'Session trade limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        pause = self._loss_pause_reason(now)
        if pause:
            self.skip = pause
            return
        _lim = resolve_daily_limit(self._equity(), base)
        if _lim > 0 and self.net <= -abs(_lim):
            self.skip = f'Daily loss limit reached (resets at {trading_day.RESET_TEXT}).'
            return
        _tgt = resolve_daily_target(self._equity(), base)
        if _tgt > 0 and self.net >= _tgt:
            self.skip = f'Daily profit target reached (resets at {trading_day.RESET_TEXT}).'
            return
        tick, tick_value = _symbol_meta(closed.symbol)
        if not all(math.isfinite(x) and x > 0 for x in (tick, tick_value)):
            return
        # Use the distance the trade was opened with. A trailed stop has
        # already run far from the entry, and reusing that gap would hand the
        # reversal a much wider stop than the one that just stopped it out.
        trail = closed.trail if closed.trail > 0 else abs(closed.entry - closed.stop)
        if trail <= 0 or not math.isfinite(trail):
            return
        stop = (math.floor if side > 0 else math.ceil)((price - side * trail) / tick) * tick
        if stop <= 0 or abs(price - stop) < tick * 0.5:
            return
        value = await self._point_value(closed.symbol, tick, tick_value)
        if value is None:
            return
        overrides = self.brain._settings_cached(self.uid).get('fees') or {}
        cost = round_trip_cost_price(closed.symbol, price, overrides)
        # Re-size on the reversal: the stop distance changed, so a fixed lot
        # would change the dollars at risk on every flip.
        fixed = float(getattr(self.config.strategy, 'flip_fixed_qty', 0.0) or 0.0)
        qty, why = self._size(closed.symbol, price, stop, cost, value,
                              max(1e-9, closed.risk_percent), fixed)
        if qty <= 0:
            self.skip = why or 'Reversal skipped: size cannot be risked safely.'
            return
        trade = PaperTrade(
            closed.symbol, closed.mode, closed.tf, side, price, stop, None, qty,
            cost * value * qty, value, qty * (abs(price - stop) + cost) * value,
            closed.risk_percent, closed.multiplier, now, closed.quality,
            f'reverse of {closed.note}'.strip(), closed.levels_set,
            trail=trail if self.trail_enabled else 0.0, flip=True, best=price,
            activate=closed.activate if self.trail_enabled else 0.0,
            lock=closed.lock if self.trail_enabled else 0.0,
            initial_stop=stop, base_qty=qty, setup_label=closed.setup_label,
            context=self._entry_context(
                symbol=closed.symbol, mode=closed.mode, tf=closed.tf, side=side,
                quality=closed.quality, setup_label=closed.setup_label,
                market=self._market_ctx(None, closed.symbol, price), risk_mult=closed.multiplier,
                risk_why='stop-and-reverse', planned_rr=None,
                note=f'reverse of {closed.note}'.strip(), source='reverse', now=now, plan={},
                entry=price, stop=stop, target=None, qty=qty, risk_pct=closed.risk_percent))
        async with self._entry_lock:
            if len(self.positions) >= self.max_open:
                return
            if self.plan.real:
                trade = await self._open_real(trade, price, now)
                if trade is None:
                    return
            self.positions[trade.symbol] = trade
            self.position_price = price
            self.count += 1
            self.skip = ''
        self._send_trade_photo(trade.symbol, trade, note='stop-and-reverse')

    async def _quote(self, client: Any, symbol: str) -> float:
        if self._rate_limited():
            raise BrokerApiError(self._rl_note or 'Broker rate limit; paused.')
        last: Exception | None = None
        for attempt in range(3):
            try:
                price = float(await asyncio.to_thread(client.get_last_price, symbol))
                if not math.isfinite(price) or price <= 0:
                    raise ValueError('Invalid quote')
                self._note_broker_ok()
                return price
            except Exception as exc:  # noqa: BLE001
                last = exc
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    break
                code = getattr(getattr(exc, 'response', None), 'status_code', None)
                raw = str(exc).lower()
                transient = (code in {401, 429, 500, 502, 503, 504} or 'Timeout' in type(exc).__name__
                             or 'Connection' in type(exc).__name__ or '<!doctype html' in raw
                             or '<html' in raw)
                if not transient or attempt == 2:
                    break
                await asyncio.sleep(1.0 * (attempt + 1))
        assert last is not None
        raise last

    async def _quote_bid(self, client: Any, symbol: str, *, max_age: float = 0.5) -> float | None:
        """Live bid price, or None when this broker has no bid feed."""
        getter = getattr(client, 'get_bid_price', None)
        if not callable(getter):
            return None
        now = time.time()
        hit = self._bid_cache.get(symbol)
        if hit and now - hit[0] <= max_age:
            return hit[1]
        if self._rate_limited():
            raise BrokerApiError(self._rl_note or 'Broker rate limit; paused.')
        last: Exception | None = None
        for attempt in range(2):
            try:
                bid = float(await asyncio.to_thread(getter, symbol))
                if not math.isfinite(bid) or bid <= 0:
                    raise ValueError('Invalid bid quote')
                self._note_broker_ok()
                bid = min(bid, 1e15)
                self._bid_cache[symbol] = (time.time(), bid)
                return bid
            except Exception as exc:  # noqa: BLE001
                last = exc
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    break
                code = getattr(getattr(exc, 'response', None), 'status_code', None)
                raw = str(exc).lower()
                transient = (code in {401, 429, 500, 502, 503, 504} or 'Timeout' in type(exc).__name__
                             or 'Connection' in type(exc).__name__ or '<!doctype html' in raw
                             or '<html' in raw)
                if not transient or attempt == 1:
                    break
                await asyncio.sleep(0.6)
        assert last is not None
        raise last

    async def _spread_for(self, client: Any, symbol: str, ask: float) -> tuple[bool, float | None]:
        """Return (broker has a bid feed, live spread in price units).

        Spread = ask - bid. A None spread means the bid could not be read.
        Brokers without a bid feed return (False, 0.0): no spread gate.
        """
        if not callable(getattr(client, 'get_bid_price', None)):
            return False, 0.0
        try:
            bid = await self._quote_bid(client, symbol)
        except Exception:  # noqa: BLE001 - callers decide how to treat an unreadable spread
            return True, None
        if bid is None or not math.isfinite(bid) or bid <= 0 or not math.isfinite(ask) or ask <= 0:
            return True, None
        spread = float(ask) - float(bid)
        if spread < 0:
            # Bid above ask: crossed or stale data, not a negative spread.
            if abs(spread) > ask * 0.01:
                return True, None
            spread = 0.0
        return True, spread

    async def _shutdown(self) -> None:
        """Flatten whatever AllOut still holds. Real positions are verified closed, never assumed."""
        client = self._client
        if not self.positions or client is None:
            return
        now = time.time()
        self._reset_day(now)
        for p in list(self.positions.values()):
            if not self.plan.real:
                try:
                    price = await self._quote(client, p.symbol)
                    await self._book(p, price, now, 'scanner_stopped')
                except Exception:
                    self.last_error = 'Stopped; simulated position discarded without a fresh exit quote.'
                    self.positions.pop(p.symbol, None)
                continue
            try:
                price = await self._quote(client, p.symbol)
            except Exception:
                price = self._marks.get(p.symbol) or p.entry
            for _ in range(3):
                self._close_retry_at = 0.0
                await self._close(p, price, time.time(), 'scanner_stopped')
                if self.positions.get(p.symbol) is not p:
                    break
                await asyncio.sleep(0.5)
            else:
                self.orphans.append(p)
                self.last_error = (f'{p.symbol} is still OPEN on account '
                                   f'{self.plan.account_label}. Close it manually.')

    async def _seed(self, client: Any, symbol: str, price: float = 0.0) -> None:
        """Load real bar history into every strategy for this symbol, once.

        Without this the scanner had to sample one price per loop pass, so a
        wide market list could take hours to warm up and nothing ever fired.
        Brokers that cannot serve candles fall back to public bar closes for
        the rapid research modes; otherwise the live sampler still fills bars.
        """
        if symbol in self._seeded or self._seed_tries.get(symbol, 0) >= HISTORY_ATTEMPTS:
            return
        self._seed_tries[symbol] = self._seed_tries.get(symbol, 0) + 1
        getter = None
        for name in ('get_candles', 'get_bars', 'get_ohlc', 'fetch_candles', 'get_historical_bars'):
            candidate = getattr(client, name, None)
            if callable(candidate):
                getter = candidate
                break
        if getter is None:
            await self._seed_public(symbol, price)
            self._seeded.add(symbol)
            return
        want = max(200, self._max_mode_bars())
        series = None
        for call in ((symbol, max(self.tfs), want), (symbol, want), (symbol,)):
            try:
                series = await asyncio.to_thread(getter, *call)
                self._note_broker_ok()
                break
            except TypeError:
                continue
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    return
                await self._seed_public(symbol, price)
                self._seeded.add(symbol)
                return
        if series is None:
            await self._seed_public(symbol, price)
            self._seeded.add(symbol)
            return
        closes: list[float] = []
        ohlc_rows: list[tuple[float, float, float, float, float]] = []
        for row in series or []:
            value = row.get('close') if isinstance(row, dict) else None
            if value is None and isinstance(row, (list, tuple)) and len(row) >= 5:
                value = row[4]
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                closes.append(value)
            try:
                if isinstance(row, dict):
                    raw_ts = row.get('t', row.get('time', row.get('timestamp', row.get('ts'))))
                    o = float(row.get('o', row.get('open')))
                    h = float(row.get('h', row.get('high')))
                    l = float(row.get('l', row.get('low')))
                elif isinstance(row, (list, tuple)) and len(row) >= 6:
                    raw_ts, o, h, l = row[0], float(row[1]), float(row[2]), float(row[3])
                else:
                    continue
                ts = float(raw_ts)
                if ts > 1e11:
                    ts /= 1000.0
                if all(math.isfinite(x) and x > 0 for x in (ts, o, h, l, value)) and h >= l:
                    ohlc_rows.append((ts, o, h, l, value))
            except (TypeError, ValueError):
                continue
        needs_ohlc = (any(m in self.modes for m in ('orb_retest_5m', 'orb_retest_momentum_5m', 'expansion_thrust_15m'))
                      or any(str(m).startswith('pa_') for m in self.modes))
        if len(ohlc_rows) >= 220:
            ohlc_rows.sort(key=lambda x: x[0])
            for tf in self.tfs:
                key = (symbol, tf)
                engine = self._engines.get(key)
                if engine is None:
                    engine = self._engines[key] = ScalpStrategy(self._strategy_settings(symbol, tf, time.time()))
                if engine.bars_ready() < 2:
                    engine.seed_ohlc(ohlc_rows[-max(260, self._max_mode_bars()):], now=time.time())
            self._seeded.add(symbol)
            return
        if len(closes) < 220 or needs_ohlc:
            # Broker candles are short, close-only, or missing: use public bars
            # so every mode is warm on the first scan instead of arming for hours.
            await self._seed_public(symbol, price)
            self._seeded.add(symbol)
            return
        window = closes[-max(200, self._max_mode_bars()):]
        for tf in self.tfs:
            key = (symbol, tf)
            engine = self._engines.get(key)
            if engine is None:
                engine = self._engines[key] = ScalpStrategy(self._strategy_settings(symbol, tf, time.time()))
            if engine.bars_ready() < 2:
                engine.seed(window)
        self._seeded.add(symbol)

    async def _seed_public(self, symbol: str, price: float = 0.0) -> None:
        """Warm every scanned timeframe from real public candles (1m/5m/15m/30m/1h)."""
        intervals = {60: '1', 300: '5', 900: '15', 1800: '30', 3600: '60', 86400: 'D'}
        seed_tfs = sorted(tf for tf in self.tfs if tf in intervals)
        needs_ohlc = (any(m in self.modes for m in ('orb_retest_5m', 'orb_retest_momentum_5m', 'expansion_thrust_15m'))
                      or any(str(m).startswith('pa_') for m in self.modes))
        for tf in seed_tfs:
            engine = self._engines.get((symbol, tf))
            if engine is not None and engine.bars_ready() >= 220:
                continue
            interval = intervals[tf]
            if needs_ohlc:
                rows: list[tuple[float, float, float, float, float]] = []
                try:
                    from bot.tradingview import history_ohlc
                    bars = await asyncio.to_thread(history_ohlc, symbol, interval, 320)
                except Exception:
                    bars = []
                for row in bars or []:
                    try:
                        if isinstance(row, dict):
                            raw_t = row.get('t', row.get('time', row.get('timestamp', row.get('ts'))))
                            ts = float(raw_t)
                            if ts > 1e11:
                                ts /= 1000.0
                            o = float(row.get('o', row.get('open')))
                            h = float(row.get('h', row.get('high')))
                            l = float(row.get('l', row.get('low')))
                            c = float(row.get('c', row.get('close')))
                        else:
                            ts, o, h, l, c = (float(x) for x in row[:5])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if all(math.isfinite(x) and x > 0 for x in (ts, o, h, l, c)) and h >= l:
                        rows.append((ts, o, h, l, c))
                if len(rows) >= 30:
                    rows.sort(key=lambda x: x[0])
                    if price > 0 and 0.5 <= price / rows[-1][4] <= 2.0:
                        factor = price / rows[-1][4]
                        rows = [(ts, o * factor, h * factor, l * factor, c * factor)
                                for ts, o, h, l, c in rows]
                    if engine is None:
                        engine = self._engines[(symbol, tf)] = ScalpStrategy(
                            self._strategy_settings(symbol, tf, time.time()))
                    if engine.seed_ohlc(rows[-max(260, self._max_mode_bars()):], now=time.time()) >= 30:
                        continue
            try:
                from bot.tradingview import history_closes
                closes = await asyncio.to_thread(history_closes, symbol, interval, 320)
            except Exception:
                continue
            closes = [float(c) for c in closes if math.isfinite(float(c)) and float(c) > 0]
            if len(closes) < 30:
                continue
            if price > 0 and 0.5 <= price / closes[-1] <= 2.0:
                closes = [c * (price / closes[-1]) for c in closes]
            if engine is None:
                engine = self._engines[(symbol, tf)] = ScalpStrategy(
                    self._strategy_settings(symbol, tf, time.time()))
            engine.seed(closes)

    def _max_mode_bars(self) -> int:
        st = self._strategy_settings(next(iter(self.markets)), self.tfs[0], time.time())
        try:
            from bot.strategy import ScalpStrategy
            return max(ScalpStrategy._required_history(st), 600)
        except Exception:
            return 600

    def _adopt(self, old: str, new: str) -> None:
        """Relist a market under the ticker this broker actually answers to."""
        category = self.markets.pop(old, None)
        if category is None:
            return
        self.markets[new] = category
        for tf in self.tfs:
            engine = self._engines.pop((old, tf), None)
            if engine is not None:
                self._engines[(new, tf)] = engine     # keeps the bars already built
        self._quote_ts.pop(old, None)
        self._bid_cache.pop(old, None)
        self._failed_until.pop(old, None)
        if old in self._manage_only:
            self._manage_only.discard(old)
            self._manage_only.add(new)
        self._market_ids.pop(old, None)
        self._market_ids.pop(new, None)

    async def _symbol_failed(self, client: Any, symbol: str, exc: Exception, now: float) -> None:
        """A quote failed: try the same instrument under another ticker, then drop it."""
        if symbol not in self.markets:
            return          # already dropped or renamed: nothing to retry
        for candidate in symbol_candidates(symbol):
            if candidate in self.markets or candidate in self.dropped:
                continue
            try:
                price = await self._quote(client, candidate)
            except Exception:  # noqa: BLE001 - try the next spelling
                continue
            self._adopt(symbol, candidate)
            self._misses.pop(symbol, None)
            self.last_error = f'{symbol}: the broker answers to {candidate}; switched to it.'
            await self._tick(candidate, price, now)
            return
        why = self._why(exc).lower()
        if self._is_rate_limit(exc) or any(w in why for w in ('rate limit', 'too many requests', '429', '1015', 'cloudflare')):
            self._note_rate_limit(now)
            self._failed_until[symbol] = now + 2.0
            return          # a broker-wide rate limit is not a bad symbol
        misses = self._misses.get(symbol, 0) + 1
        self._misses[symbol] = misses
        self._failed_until[symbol] = now + 10
        if symbol in self.positions:
            return          # never abandon a market we are holding; keep retrying it
        if misses >= SYMBOL_DROP_AFTER:
            self.markets.pop(symbol, None)
            for tf in self.tfs:
                self._engines.pop((symbol, tf), None)
            self._quote_ts.pop(symbol, None)
            self._bid_cache.pop(symbol, None)
            self._misses.pop(symbol, None)
            self.dropped[symbol] = self._why(exc)
            self.last_error = (f'{symbol} dropped from the watchlist: the broker cannot quote it '
                               f'({self._why(exc)}). Scanning the markets it can.')

    # ------------------------------------------------------------------ chart setups --
    def _family(self, symbol: str) -> str:
        """Yahoo ticker for a market: the broker-independent key (MGC, GC, XAUUSD, GOLD -> GC=F)."""
        from bot.specialists import yahoo_symbol
        inst = find_instrument(symbol)       # same ticker the chart fetch uses, so charts and markets agree
        return str(yahoo_symbol(symbol) or (inst.aliases.get('yahoo') if inst else '') or '')

    def resolve_market(self, name: str) -> str | None:
        """Map ANY spelling of an instrument onto the symbol the ACTIVE broker lists it under.

        TradeLocker: MGC/GC/GOLD -> XAUUSD.  Tradovate: XAUUSD/GOLD -> MGC (micro first) or GC.
        Vest and the rest: whatever that broker calls it. None if AllOut has no such market.
        """
        raw = (name or '').strip().upper()
        if not raw:
            return None
        have = {self._squash(m): m for m in self.markets if m not in self.dropped}
        inst = find_instrument(raw)
        cands: list[str] = []
        routed, _cat = route_symbol_for_broker(raw, self.broker)
        if routed:
            cands.append(str(routed).upper())
        if inst is not None:                    # the broker's own name for it comes first
            cands.append(str(symbol_for_broker(inst, self.broker)).upper())
        cands.append(raw)
        for c in list(cands):
            cands += symbol_candidates(c)
        for c in cands:
            hit = have.get(self._squash(c))
            if hit:
                return hit
        # Same underlying market listed under a different name at this broker
        # (XAUUSD on a futures broker, MGC on a CFD broker): match by chart ticker.
        fam = self._family(raw)
        if not fam:
            return None
        same = [m for m in have.values() if self._family(m) == fam]
        if not same:
            return None
        root = (futures_root(raw) or '').lower()

        def rank(m: str):
            mi = find_instrument(m)
            return (0 if root and mi and mi.key == root else 1, mi.tick_value if mi else 1e9)
        return min(same, key=rank)

    def request_chart_entry(self, name: str, side: int, risk: float, rr: float = 2.0, label: str = '',
                            tf: int = 0, *, ref_price: float | None = None,
                            stop_level: float | None = None,
                            zone_bounds: tuple[float, float] | None = None,
                            target_level: float | None = None) -> str:
        """Queue a chart setup for the scanner. Returns why not, or '' if queued. Thread-safe."""
        if not self.running or self._stop.is_set():
            return 'AllOut is not scanning right now.'
        symbol = self.resolve_market(name)
        if symbol is None:
            return f'{name} is not on the AllOut market list (/allout symbols).'
        if time.time() < self._closed_until.get(symbol, 0.0):
            return f'{symbol}: market is closed. No order sent.'
        active_tfs = set()
        for raw in getattr(self, 'tfs', None) or []:
            try:
                active_tfs.add(int(raw))
            except (TypeError, ValueError):
                pass
        raw_tf = 0
        try:
            raw_tf = int(tf or 0)
        except (TypeError, ValueError):
            raw_tf = 0
        if raw_tf <= 0:
            default_tf = self._normalize_chart_tf(0)
            tf_norm = (default_tf if (not active_tfs or default_tf in active_tfs)
                       else min(active_tfs))
        else:
            tf_norm = self._normalize_chart_tf(raw_tf)
        if active_tfs and tf_norm not in active_tfs:
            shown = ', '.join(f'{x}s' for x in sorted(active_tfs))
            return f'{symbol}: {tf_norm}s timeframe is not active ({shown}).'
        if getattr(self, '_picks', False) and getattr(self, 'modes', ()):
            low = str(label or '').lower()
            if not any(str(m).lower() in low for m in self.modes):
                active_txt = ', '.join(str(m) for m in self.modes)
                return (f'{label or name}: setup is not in the active setup selection '
                        f'({active_txt}).')
        if not (math.isfinite(risk) and risk > 0):
            return 'The setup has no usable stop distance.'
        if symbol in self.positions:
            return f'{symbol}: AllOut is already in a trade on it.'
        if len(self.positions) >= self.max_open:
            return f'All {self.max_open} AllOut slot(s) are in use.'
        self.chart_queue.append((symbol, 1 if side > 0 else -1, float(risk), float(rr), label or name,
                                 time.time(), tf_norm,
                                 None if ref_price is None else float(ref_price),
                                 None if stop_level is None else float(stop_level),
                                 zone_bounds,
                                 None if target_level is None else float(target_level)))
        return ''

    def _say(self, text: str) -> None:
        cb = self.notify
        if callable(cb):
            try:
                cb(text)
            except Exception:
                pass

    def _notify_market_closed(self, symbol: str, label: str) -> None:
        """Closed markets pause silently: never send a setup for a market that is not open."""
        self.last_error = f'{symbol}: market is closed; AllOut paused this market until it opens.'
        self.skip = f'{symbol}: market is closed; no order sent.'

    async def _market_closed_now(self, symbol: str) -> bool:
        """Ask the broker whether the session is closed before sending an order."""
        if not self.plan.real or self._client is None:
            return False
        checker = getattr(self._client, 'market_is_closed', None)
        if not callable(checker):
            return False
        try:
            result = bool(await asyncio.to_thread(checker, symbol))
            self._note_broker_ok()
            return result
        except Exception as exc:
            if self._is_rate_limit(exc):
                self._note_rate_limit()
                raise
            return False

    def _pause_closed_market(self, symbol: str) -> float:
        until = time.time() + MARKET_CLOSED_RETRY_SECONDS
        self._closed_until[symbol] = max(self._closed_until.get(symbol, 0.0), until)
        self._failed_until[symbol] = max(self._failed_until.get(symbol, 0.0), self._closed_until[symbol])
        return self._closed_until[symbol]

    @staticmethod
    def _chart_queue_max_age(label: Any, tf: int) -> float:
        text = str(label or '')
        if text.startswith('chart '):
            return 20 if tf <= 60 else (45 if tf <= 300 else 60)
        if text.startswith('atm '):
            return 20
        if text.startswith('ltf '):
            return 20 if tf <= 60 else (30 if tf <= 300 else 60)
        if text.startswith('pa '):
            return 120
        if text.startswith('poi '):
            return 300
        return 180

    def _freeze_chart_queue(self) -> None:
        """Freeze the age of every queued setup while the broker is paused."""
        if not self.chart_queue:
            return
        now = time.time()
        items = list(self.chart_queue)
        self.chart_queue.clear()
        for item in items:
            if not item:
                continue
            symbol, side, risk, rr, label, queued = item[:6]
            tf = int(item[6]) if len(item) > 6 else 900
            ref_price = item[7] if len(item) > 7 else None
            stop_level = item[8] if len(item) > 8 else None
            zone_bounds = item[9] if len(item) > 9 else None
            target_level = item[10] if len(item) > 10 else None
            frozen = (float(item[11]) if len(item) > 11 and item[11] is not None
                      else max(0.0, now - float(queued)))
            if frozen > self._chart_queue_max_age(label, tf):
                continue
            self.chart_queue.append((symbol, side, risk, rr, label, queued, tf,
                                     ref_price, stop_level, zone_bounds, target_level, frozen))

    async def _drain_chart_queue(self, client: Any) -> None:
        if self._rate_limited():
            self._freeze_chart_queue()
            return
        while self.chart_queue:
            gate = getattr(self, '_scan_gate', None)
            if gate is not None and not gate.is_set():
                return                      # paused for a settings change; keep the queue
            item = self.chart_queue.popleft()
            symbol, side, risk, rr, label, queued = item[:6]
            tf = int(item[6]) if len(item) > 6 else 900
            ref_price = item[7] if len(item) > 7 else None
            stop_level = item[8] if len(item) > 8 else None
            zone_bounds = item[9] if len(item) > 9 else None
            target_level = item[10] if len(item) > 10 else None
            frozen_age = (float(item[11]) if len(item) > 11 and item[11] is not None
                          else None)
            restart = (symbol, side, risk, rr, label, queued, tf,
                       ref_price, stop_level, zone_bounds, target_level, frozen_age)
            max_age = self._chart_queue_max_age(label, tf)
            age = frozen_age if frozen_age is not None else (time.time() - queued)
            if age > max_age:
                continue                      # stale: the bar it fired on is long gone
            if self._rate_limited():
                # A broker pause must not age out a valid setup. Freeze the
                # waiting time at the moment the pause starts; when the pause
                # ends _take_chart still checks the live price against the
                # setup entry and refuses a stale chase.
                if frozen_age is None:
                    frozen_age = max(0.0, age)
                    restart = (symbol, side, risk, rr, label, queued, tf,
                               ref_price, stop_level, zone_bounds, target_level, frozen_age)
                self.chart_queue.appendleft(restart)
                return                        # retry the chart setup after the pause
            word = 'LONG' if side > 0 else 'SHORT'
            # The market list can rename a ticker while the setup waits in the queue
            # (XAU/USD -> XAUUSD ...). Resolve it again so an old spelling never crashes.
            if symbol not in self.markets:
                fresh = self.resolve_market(label) or self.resolve_market(symbol)
                if fresh is None:
                    self._say(f'❌ AllOut skipped {label} {word} ({symbol}): that market is not on the AllOut list.')
                    continue
                symbol = fresh
            if time.time() < self._closed_until.get(symbol, 0.0):
                self._notify_market_closed(symbol, label)
                continue
            try:
                why = await self._take_chart(client, symbol, side, risk, rr, label, tf,
                                             ref_price=ref_price, stop_level=stop_level,
                                             zone_bounds=zone_bounds, target_level=target_level)
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    if frozen_age is None:
                        frozen_age = max(0.0, time.time() - queued)
                        restart = (symbol, side, risk, rr, label, queued, tf,
                                   ref_price, stop_level, zone_bounds, target_level, frozen_age)
                    self.chart_queue.appendleft(restart)
                    return
                why = f'failed ({self._why(exc)})'
            if self._rate_limited() and why:
                # Do not spam Telegram for a broker throttle: keep the setup
                # queued and let the automatic retry take it after the pause.
                if frozen_age is None:
                    frozen_age = max(0.0, time.time() - queued)
                    restart = (symbol, side, risk, rr, label, queued, tf,
                               ref_price, stop_level, zone_bounds, target_level, frozen_age)
                self.chart_queue.appendleft(restart)
                return
            if why:
                low = why.lower()
                if any(w in low for w in ('market is closed', 'market closed', 'trading is not allowed', 'market is probably closed')):
                    if self._closed_until.get(symbol, 0.0) <= time.time():
                        self._pause_closed_market(symbol)
                    self._notify_market_closed(symbol, label)
                else:
                    self._say(f'❌ AllOut skipped {label} {word} ({symbol}): {why}')
            else:
                p = self.positions.get(symbol)
                if p is not None:
                    tgt = f'{p.target:.6g}' if p.target is not None else 'trail'
                    word_taken = 'LONG' if p.side > 0 else 'SHORT'
                    try:
                        from bot import narrative
                        why_line = narrative.why_of(p.context or {}, p.note)
                    except Exception:  # noqa: BLE001
                        why_line = ''
                    self._say(f'🤖 AllOut took {label} {word_taken} as {symbol} on {self.plan.account_label}\n'
                              f'Entry {p.entry:.6g} | Stop {p.stop:.6g} | Target {tgt} | Qty {p.qty:g}'
                              + (f'\n{why_line}' if why_line else ''))
                    self._send_trade_photo(symbol, p, label=label)

    async def _take_chart(self, client: Any, symbol: str, side: int, risk: float, rr: float, label: str,
                          tf: int = 900, *, ref_price: float | None = None,
                          stop_level: float | None = None,
                          zone_bounds: tuple[float, float] | None = None,
                          target_level: float | None = None) -> str:
        from bot.engine import _symbol_meta, _points_to_price_distance as _p2d
        from bot.margin import resolve_daily_limit, resolve_daily_target
        now = time.time()
        base = self.config.strategy
        bar_tf = self._normalize_chart_tf(tf)
        try:
            from bot import profit_gate
            gate_why = profit_gate.chart_strategy_reason(symbol, label, bar_tf)
        except Exception:  # noqa: BLE001
            gate_why = ''
        if gate_why:
            return gate_why
        lab0 = str(label or '')
        chart_like = lab0.startswith(('chart ', 'atm '))
        proven_trade = lab0.startswith(('proven ', 'ltf ', 'pa ', 'poi ', 'chart ', 'atm '))
        is_pa = lab0.startswith(('pa ', 'poi '))
        if symbol not in self.markets:
            return 'that market is no longer on the AllOut list.'
        if symbol in self.positions:
            return 'already in a trade on it.'
        if len(self.positions) >= self.max_open:
            return f'all {self.max_open} slot(s) are in use.'
        if self._rate_limited(now):
            return self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
        closed_until = self._closed_until.get(symbol, 0.0)
        if now < closed_until:
            return 'market is closed; AllOut paused this market until it opens.'
        if await self._market_closed_now(symbol):
            self._pause_closed_market(symbol)
            self.last_error = f'{symbol}: market is closed; AllOut paused this market until it opens.'
            return 'market is closed; no order sent.'
        # No guard rails for validated rule trades: daily loss/target caps,
        # trade-count caps and the loss-streak pause never block a rule.
        if not proven_trade:
            lim = resolve_daily_limit(self._equity(), base)
            if lim > 0 and self.net <= -abs(lim):
                return 'daily loss limit reached.'
            tgt = resolve_daily_target(self._equity(), base)
            if tgt > 0 and self.net >= tgt:
                return 'daily profit target reached.'
            daily_cap = int(getattr(base, 'max_trades_per_day', 0) or 0)
            if daily_cap > 0 and self.count >= daily_cap:
                return 'daily trade limit reached.'
            pause = self._loss_pause_reason(now)
            if pause:
                return pause
            if base.max_trades_per_session > 0 and self.count >= base.max_trades_per_session:
                return 'session trade limit reached.'
        flip_note = ""
        trim_mult = 1.0
        flip_from_side = 0
        slip_note = ""
        try:
            brain_rows = self.brain.trades(self.uid)
        except Exception:  # noqa: BLE001
            brain_rows = []
        # Never flip or trim a chart setup's side. The live books showed those
        # "opposite side" flips bought tops and sold bottoms against the trend.
        if proven_trade:
            _cd = {}
        else:
            try:
                from bot import discovery
                _cd = discovery.same_day_big_loss_plan(
                    self.uid, symbol, 'chart_setup', side, bar_tf, account=self.plan.mode,
                    setup_label=label, now=now, rows=brain_rows or None)
            except Exception:  # noqa: BLE001
                _cd = {}
        if _cd.get('active'):
            return str(_cd.get('reason') or 'same-day cooldown after a big loss on this setup.')
        price = await self._quote(client, symbol)
        tick, tick_value = _symbol_meta(symbol)
        if not all(math.isfinite(x) and x > 0 for x in (tick, tick_value)):
            return 'missing tick size or contract value.'
        value = await self._point_value(symbol, tick, tick_value)
        if value is None:
            return 'no contract value yet.'
        # Volatility reading for context only. Never fade the side of a chart
        # setup: the alert direction must stay aligned with price.
        tp_regime: dict[str, Any] = {} if proven_trade else await self._tp_regime(symbol, bar_tf)
        try:
            if tp_regime:
                from bot import tp_sizing
                _chase = tp_sizing.stretch_atr(price, side, tp_regime)
                if _chase is not None:
                    tp_regime['chase_atr'] = round(_chase, 3)
        except Exception:  # noqa: BLE001 - the volatility read must never block an entry
            pass
        # Accurate entry guards: keep the exact setup stop, stay inside the
        # POI entry area, and never chase a signal far past its trigger close.
        base_risk = abs(float(risk or 0.0))
        fixed_stop = None
        if stop_level is not None and math.isfinite(float(stop_level)) and float(stop_level) > 0:
            fixed_stop = float(stop_level)
            if (side > 0 and price <= fixed_stop) or (side < 0 and price >= fixed_stop):
                return 'price is already beyond the setup stop; no order sent.'
        if zone_bounds is not None:
            try:
                zlo, zhi = float(zone_bounds[0]), float(zone_bounds[1])
            except (TypeError, ValueError, IndexError):
                zlo = zhi = 0.0
            if zlo > 0 and zhi >= zlo and base_risk > 0:
                tol = 0.35 * base_risk
                slack = 0.15 * base_risk
                if side > 0 and not (zlo - slack <= price <= zhi + tol):
                    return 'price left the demand zone entry area; no chase.'
                if side < 0 and not (zlo - tol <= price <= zhi + slack):
                    return 'price left the supply zone entry area; no chase.'
        ref = float(ref_price) if (ref_price is not None and math.isfinite(float(ref_price))
                                   and float(ref_price) > 0) else None
        if ref is not None and base_risk > 0:
            chase = (price - ref) * side
            if chase > 0.35 * base_risk:
                return (f'price moved {chase / base_risk:.2f}R past the setup entry; '
                        'no chase.')
        # Take the setup's stop DISTANCE and R:R, applied to the broker's own live price.
        # When the signal carries a fixed stop level, keep that exact level.
        rnd_stop, rnd_tgt = (math.floor, math.ceil) if side > 0 else (math.ceil, math.floor)
        raw_stop = fixed_stop if fixed_stop is not None else (price - side * risk)
        stop = rnd_stop(raw_stop / tick) * tick
        # Active rules may carry an exact target level (ATM range target).
        tgt_level = None
        if chart_like and target_level is not None:
            try:
                tl = float(target_level)
                if math.isfinite(tl) and tl > 0:
                    tgt_level = tl
            except (TypeError, ValueError):
                tgt_level = None
        # Keep the alert's own R:R: a stop-hunt setup can pay under 1R, and a
        # runner can aim far. Only the fees still have to be covered (checked below).
        if tgt_level is not None:
            target = rnd_tgt(tgt_level / tick) * tick
        else:
            target = rnd_tgt((price + side * abs(price - stop) * max(0.05, rr)) / tick) * tick
        if stop <= 0 or target <= 0 or abs(price - stop) < tick * 0.5:
            return 'stop distance is smaller than one tick.'
        if tgt_level is not None:
            try:
                from bot import chart_rules
                min_rr = chart_rules.min_rr_for_label(lab0) if chart_like else 0.0
            except Exception:  # noqa: BLE001
                min_rr = 0.0
            reward = side * (target - price)
            if reward <= 0 or reward + 1e-12 < max(0.0, min_rr) * abs(price - stop):
                return 'target is too close (below the rule minimum R:R); no order sent.'
        if proven_trade:
            _slip = {}
        else:
            try:
                from bot import discovery
                _slip = discovery.slippage_plan(self.uid, symbol, self.plan.mode, now=now,
                                                hour=time.gmtime(now).tm_hour, rows=brain_rows or None)
            except Exception:  # noqa: BLE001
                _slip = {}
        if _slip.get('action') == 'pause':
            return f"{_slip.get('reason')}; no order sent."
        if _slip.get('action') == 'buffer':
            _buf = float(_slip.get('buffer_r') or 0.0)
            _risk_dist = abs(price - stop)
            if _buf > 0 and _risk_dist > 0:
                stop = price - side * _risk_dist * (1.0 + _buf)
                stop = rnd_stop(stop / tick) * tick
                _reward = side * (target - price)
                if _reward > 0:
                    target = price + side * _reward * (1.0 + _buf)
                    target = rnd_tgt(target / tick) * tick
                slip_note = f"slippage buffer +{_buf:.2f}R"
        spread = 0.0
        if self.plan.real:
            supported, spread_val = await self._spread_for(client, symbol, price)
            if supported and spread_val is None:
                if self._rate_limited():
                    return self._rl_note or self._rate_limit_text(RATE_LIMIT_MIN_BACKOFF)
                return 'spread could not be read (bid quote failed); no order sent.'
            spread = float(spread_val or 0.0)
            if spread > 0 and spread / price * 100.0 > _max_spread_pct(symbol):
                return f'spread too wide ({_spread_text(symbol, price, spread)}); no order sent.'
            if spread > 0 and abs(price - stop) < spread * SPREAD_STOP_FACTOR:
                return (f'spread too wide ({_spread_text(symbol, price, spread)}) for this setup stop; '
                        'no order sent.')
        overrides = (self.brain._settings_cached(self.uid).get('fees') or {})
        cost = round_trip_cost_price(symbol, price, overrides)
        if str(label or '').startswith('ltf '):
            try:
                from bot import lowtf
                need = lowtf.required_risk(symbol, price, bar_tf, spread)
                if abs(price - stop) < need:
                    return f'stop is too tight for {symbol} spread; no order sent.'
                # low-TF setups were validated on measured spread + zero commission
                cost = lowtf.cost_price(symbol, price, spread)
            except Exception:  # noqa: BLE001 - fall back to the standard cost model
                pass
        elif is_pa:
            try:
                from bot import pa_zones
                need = pa_zones.required_risk(symbol, price)
                if abs(price - stop) < need:
                    return f'stop is too tight for {symbol} spread; no order sent.'
                # PA zones were validated on measured spread + zero commission
                cost = pa_zones.cost_price(symbol, price) or cost
            except Exception:  # noqa: BLE001 - fall back to the standard cost model
                pass
        if spread > cost:
            cost = spread
        if chart_like and abs(price - stop) < 8.0 * max(cost, spread, 0.0):
            return f'stop is too tight for {symbol} costs; no order sent.'
        if abs(target - price) + 1e-12 <= cost:
            return 'target is too close to cover the round-trip cost; no order sent.'
        market_ctx = self._market_ctx(None, symbol, price, spread=spread)
        try:
            from bot import neural, tp_sizing
            fields = tp_sizing.context_fields(tp_regime)
            if market_ctx.get('atr_pct'):
                fields.pop('atr_pct', None)
            market_ctx.update(fields)
            if tp_regime.get('atr_pct') and str(market_ctx.get('volatility') or 'unknown') == 'unknown':
                market_ctx['volatility'] = neural.vol_bucket(market_ctx.get('asset_class'),
                                                             tp_regime.get('atr_pct'))
        except Exception:  # noqa: BLE001 - market detail must never block an entry
            pass
        rank_why = ''
        if proven_trade:
            mult = 1.0       # validated pair: use the planned risk, not chart_setup stats
        else:
            try:
                rank_score, rank_mult, rank_why = self.brain.paper_rank(
                    self.uid, symbol, 'chart_setup', bar_tf, time.gmtime(now).tm_hour,
                    'real' if self.plan.real else True, side=side,
                    account=self.plan.mode, apply_opposite=False, setup_label=label, now=now,
                    market=market_ctx)
                if rank_score is None and str(rank_why or '').startswith(('live backtest:', 'daily plan skips')):
                    # A blocked plan or failed live replay skips the entry, the same
                    # way it does for scanner signals. Track it so missed winners can
                    # revive the setup later.
                    try:
                        from bot import discovery
                        discovery.record_skip(self.uid, symbol, 'chart_setup', bar_tf, side,
                                              price, stop, target, 0.0, now, str(rank_why or ''))
                    except Exception:  # noqa: BLE001
                        pass
                    return str(rank_why or 'setup is blocked by the learned plan.')
                mult = float(rank_mult) if rank_score is not None else 0.25
            except Exception:  # noqa: BLE001 - keep the chart setup alive if learning fails
                mult = 1.0
        mult *= trim_mult
        risk_pct = _scaled_risk_pct(base, mult)
        qty, sizing_why = self._size(symbol, price, stop, cost, value, risk_pct)
        if qty <= 0:
            return sizing_why or 'risk budget cannot cover the minimum size.'
        trail = act = lock = 0.0
        if not proven_trade and self.trail_enabled:
            rules = self._trail_rules(symbol, price, stop_price=stop)
            if rules:
                trail, act, lock = rules
        plan: dict[str, Any] = {}
        tp_mult = 1.0
        tp_note = ''
        # Chart setups keep the alert's own R:R: no volatility shrink and no
        # forced tight protection trail. That tight trail cut winners at +0.10R
        # and stopped the setup's own target from ever being reached. Proven
        # trades also skip trailing so they keep their fixed 8R/10R bracket.
        per_unit_risk = (abs(price - stop) + cost) * value
        note_txt = f'chart setup {label}'
        if is_pa:
            side_txt = "long" if side > 0 else "short"
            if str(label or '').startswith('poi '):
                note_txt = (f'chart setup {label} | {side_txt} POI limit fill with confluence '
                            f'(no engulfing wait); fixed stop beyond the zone; {float(rr):g}R target')
            else:
                note_txt = (f'chart setup {label} | {side_txt} price-action order-block zone rejection '
                            f'with the daily structure; fixed stop beyond the zone; {float(rr):g}R target')
        if flip_note:
            note_txt = f'{note_txt} | {flip_note}'
        if slip_note:
            note_txt = f'{note_txt} | {slip_note}'
        if tp_note:
            note_txt = f'{note_txt} | {tp_note}'
        planned_rr = None
        if target is not None and abs(price - stop) > 0:
            planned_rr = abs(float(target) - price) / abs(price - stop)
        ctx = self._entry_context(
            symbol=symbol, mode='chart_setup', tf=bar_tf, side=side, quality=0.0,
            setup_label=label, market=market_ctx, risk_mult=mult, risk_why=rank_why,
            planned_rr=planned_rr, note=note_txt, source='chart', now=now, plan=plan,
            entry=price, stop=stop, target=target, qty=qty, risk_pct=risk_pct)
        be_at = 0.0
        if chart_like:
            try:
                from bot import chart_rules
                be_at = chart_rules.be_for_label(lab0)
            except Exception:  # noqa: BLE001
                be_at = 0.0
        trade = PaperTrade(symbol, 'chart_setup', bar_tf, side, price, stop, target, qty, cost * value * qty, value,
                           qty * per_unit_risk, risk_pct, mult, now, 0.0, note_txt, False,
                           trail=trail, flip=False, best=price, activate=act, lock=lock,
                           initial_stop=stop, base_qty=qty, setup_label=label,
                           flip_from_side=flip_from_side, context=ctx, be_at_r=be_at)
        async with self._entry_lock:
            if symbol in self.positions or len(self.positions) >= self.max_open:
                return 'a slot was taken first.'
            if self.plan.real:
                trade = await self._open_real(trade, price, now)
                if trade is None:
                    return self.skip or self.last_error or 'the broker did not fill it.'
            if trade.trail > 0:
                trade.best = trade.entry
            self.positions[symbol] = trade
            self.position_price = price
            self.count += 1
            self.skip = ''
        return ''

    async def _manage_positions_public(self, now: float) -> None:
        """Manage open trades while TradeLocker is paused, using public prices only."""
        symbols = [s for s in list(self.positions) if s in self.positions]
        if not symbols:
            return
        prices = await asyncio.gather(*(self._public_quote(s, now) for s in symbols))
        for symbol, price in zip(symbols, prices):
            if symbol not in self.positions:
                continue
            p = self.positions[symbol]
            if not (math.isfinite(price) and price > 0):
                price = self._marks.get(symbol) or p.entry
            try:
                await self._tick(symbol, price, time.time())
            except Exception as exc:  # noqa: BLE001 - one symbol must not stop the rest
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    break
                self.last_error = f'{symbol}: paused management failed ({self._why(exc)}).'

    async def _scan(self, client: Any) -> None:
        """Watch open trades first, keep their exits ahead of new entries.

        During a broker rate-limit pause no TradeLocker call is made, but open
        trades are still managed from public quotes and pending chart setups
        keep their place in the queue.
        """
        now = time.time()
        self._refresh_learned_modes()
        if self._rate_limited(now):
            await self._manage_positions_public(now)
            await self._drain_chart_queue(client)
            self.skip = self._rate_limit_text(self._rate_limited_until - now)
            return
        self.setups = 0
        for symbol in list(self.positions):       # open trades are never queued behind the scan
            if self._rate_limited():
                break
            try:
                price = await self._quote(client, symbol)
                held_trade = self.positions.get(symbol)
                bid = None
                if (self.plan.real and held_trade is not None and held_trade.side > 0
                        and callable(getattr(client, 'get_bid_price', None))):
                    try:
                        # Long positions exit on the bid: stop/target/trail use it.
                        bid = await self._quote_bid(client, symbol)
                    except Exception as bid_exc:  # noqa: BLE001 - manage with ask if bid fails
                        if self._is_rate_limit(bid_exc):
                            self._note_rate_limit()
                        bid = None
                await self._tick(symbol, price, time.time(), bid=bid)
            except Exception as exc:
                if self._is_rate_limit(exc):
                    self._note_rate_limit()
                    break
                self.last_error = f'{symbol}: quote failed ({self._why(exc)}).'
                self._failed_until[symbol] = time.time() + 2
        if self._rate_limited():
            await self._drain_chart_queue(client)
            self.skip = self._rate_limit_text(self._rate_limited_until - time.time())
            return
        now = time.time()
        await self._adopt_open_positions(client, now)
        if self._rate_limited(now):
            await self._drain_chart_queue(client)
            self.skip = self._rate_limit_text(self._rate_limited_until - time.time())
            return
        await self._drain_chart_queue(client)
        if self._rate_limited():
            self.skip = self._rate_limit_text(self._rate_limited_until - time.time())
            return
        self._release_manage_only()
        symbols = [s for s in list(self.markets)
                   if s not in self.positions and now >= self._failed_until.get(s, 0.0)]
        limit = asyncio.Semaphore(QUOTE_CONCURRENCY)

        async def one(symbol: str) -> None:
            async with limit:
                try:
                    price = await self._quote(client, symbol)
                except Exception as exc:
                    if self._is_rate_limit(exc):
                        self._note_rate_limit()
                        return
                    await self._symbol_failed(client, symbol, exc, time.time())
                    return
                self._misses.pop(symbol, None)
                try:
                    await self._seed(client, symbol, price)
                    await self._tick(symbol, price, time.time())
                except Exception as exc:
                    if self._is_rate_limit(exc):
                        self._note_rate_limit()
                        return
                    self.last_error = f'{symbol}: scan failed ({self._why(exc)}).'
                    self._failed_until[symbol] = time.time() + 10

        await asyncio.gather(*(one(s) for s in symbols))
        if not self.positions and (not self.skip or self.skip.startswith('Scanning ')):
            self.skip = (f'Scanning {len(self.markets)} market(s) · '
                         f'{self.setups} setup(s) live · nothing to take yet')

    async def run(self) -> None:
        self.running = True
        try:
            raw_client = await asyncio.to_thread(create_broker_client, self.broker, self.config.credentials or {})
            from bot import copy_trade
            self._client = copy_trade.wrap_client(
                raw_client, user_id=self.uid, primary_broker=self.broker,
                config_getter=lambda: (self.config_source() if callable(self.config_source) else None) or self.config)
            client = self._client
            await self._refresh_balance(time.time())
            while not self._stop.is_set():
                await self._refresh_balance(time.time())
                while not self._scan_gate.is_set() and not self._stop.is_set():
                    await asyncio.sleep(0.05)          # paused for a settings change
                if self._stop.is_set():
                    break
                async with self._scan_lock:
                    if not self._scan_gate.is_set() or self._stop.is_set():
                        continue
                    await self._scan(client)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=QUOTE_INTERVAL)
                except asyncio.TimeoutError:
                    pass
        except Exception as exc:
            self.last_error = f'AllOut scanner stopped ({self._why(exc)}).'
        finally:
            try:
                await self._shutdown()
            except Exception:
                if self.plan.real and self.positions:
                    self.orphans.extend(self.positions.values())
                    names = ', '.join(self.positions)
                    self.last_error = f'{names} may still be OPEN on account {self.plan.account_label}. Check it manually.'
            self.running = False
            if self._level_task and not self._level_task.done():
                self._level_task.cancel()
                await asyncio.gather(self._level_task, return_exceptions=True)
            if self._client is not None and callable(getattr(self._client, 'close', None)):
                try:
                    await asyncio.to_thread(self._client.close)
                except Exception:
                    pass

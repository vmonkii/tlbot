from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from bot import trading_day
from bot.indicators import structure_stop
from bot.sizing import size_for_risk
from bot.brain import Brain, is_paper_config
from bot.desk_strategies import MODE_TIMEFRAMES, RAPID_TIMEFRAMES
from bot.brokers import BrokerApiError, BrokerClient, create_broker_client, normalize_broker_name
from bot.costs import round_trip_cost_money, round_trip_cost_price
from bot.instruments import find_instrument
from bot.margin import cap_qty_by_margin, fetch_available_margin, margin_per_unit
from bot.models import RuntimeState, UserConfig
from bot.storage import UserConfigStore
from bot.strategy import ScalpStrategy, StrategySignal


@dataclass
class StatusSnapshot:
    running: bool
    symbol: str | None = None
    last_price: float | None = None
    position: str = "flat"
    entry_price: float | None = None
    account_balance: float | None = None
    equity: float | None = None
    unrealized_pnl: float = 0.0
    total_pnl: float = 0.0
    trade_count: int = 0
    daily_realized_pnl: float = 0.0
    last_signal_quality: float = 0.0
    last_risk_percent: float = 0.0
    last_risk_usd: float = 0.0
    last_exit_reason: str = ""
    last_error: str = ""
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    trailing_sl_price: float | None = None
    # Last stop-loss price we successfully pushed to the broker
    # (server-side). Shown so the user can verify the live trail on
    # TradeLocker matches what the engine believes.
    broker_stop_price: float | None = None
    # Costs / learning visibility.
    daily_fees: float = 0.0
    fee_blocked: int = 0
    skip_reason: str = ""
    risk_multiplier: float = 1.0
    active_mode: str = ""
    active_tf: int = 0
    allout: bool = False
    allout_markets: int = 0
    allout_quoted: int = 0
    allout_slots: int = 0
    allout_scope: str = ""
    allout_timeframes: tuple[int, ...] = ()
    allout_mode: str = ""        # sim | demo | live (where AllOut actually fires)
    allout_account: str = ""
    allout_symbols: tuple[str, ...] = ()
    allout_max_open: int = 0
    allout_exit_summary: str = ""


SYMBOL_META = {
    "MES": {"tick_size": 0.25, "tick_value": 1.25},
    "ES": {"tick_size": 0.25, "tick_value": 12.5},
    "MNQ": {"tick_size": 0.25, "tick_value": 0.5},
    "NQ": {"tick_size": 0.25, "tick_value": 5.0},
    "M2K": {"tick_size": 0.1, "tick_value": 0.5},
    "RTY": {"tick_size": 0.1, "tick_value": 5.0},
    "MYM": {"tick_size": 1.0, "tick_value": 0.5},
    "YM": {"tick_size": 1.0, "tick_value": 5.0},
    "MGC": {"tick_size": 0.1, "tick_value": 1.0},
    "GC": {"tick_size": 0.1, "tick_value": 10.0},
    "CL": {"tick_size": 0.01, "tick_value": 10.0},
    "MCL": {"tick_size": 0.01, "tick_value": 1.0},
    "SI": {"tick_size": 0.005, "tick_value": 25.0},
    "MBT": {"tick_size": 5.0, "tick_value": 0.5},
    "MET": {"tick_size": 0.5, "tick_value": 0.05},
    "M6E": {"tick_size": 0.0001, "tick_value": 1.25},
    "M6B": {"tick_size": 0.0001, "tick_value": 0.625},
    "M6A": {"tick_size": 0.0001, "tick_value": 0.625},
}


# Modes whose trade thesis is trend continuation: they exit when Supertrend
# flips or price crosses the Supertrend line. Mean-reversion / SMC / profile /
# order-flow / trinity setups exit only on their own stop, target or trail.
TREND_EXIT_MODES = frozenset({
    "ema_cross_sma_filter",
    "supertrend_flip_sma_filter",
    "ema_rsi_momentum",
    "ema_retest_continuation",
    "breakout_sma_momentum",
    "macd_trend_pullback",
    "donchian_breakout",
    "orb_ma_trend",
    "rapid_trend_flip",
})

_BROKER_SUFFIX = re.compile(r"(\.(PRO|P|X|R|RAW|STD|ECN|CASH|M|C|B)|-(PRO|RAW|ECN)|_P|#|\+)$", re.IGNORECASE)


def _base_symbol(symbol: str) -> str:
    """NAS100.PRO -> NAS100 (broker suffix removed) - used ONLY to look up the
    asset class / catalog entry when the suffixed name is not in the catalog.
    Contract values are never shared between suffixed and plain symbols."""
    s = (symbol or "").strip().upper()
    for _ in range(2):
        t = _BROKER_SUFFIX.sub("", s)
        if t == s or not t:
            break
        s = t
    return s


def _find_inst(symbol: str):
    inst = find_instrument(symbol)
    if inst is None:
        base = _base_symbol(symbol)
        if base and base != (symbol or "").strip().upper():
            inst = find_instrument(base)
    return inst


def _symbol_meta(symbol: str) -> tuple[float, float]:
    """Resolve (tick_size, tick_value) for any supported instrument.

    Priority:
      1) CME futures prefix match (legacy table above)
      2) Master instrument catalog (covers crypto/fx/indices/metals)
      3) Fallback 0.25 / 1.0
    """
    upper_symbol = (symbol or "").upper()
    for prefix in sorted(SYMBOL_META.keys(), key=len, reverse=True):
        if upper_symbol.startswith(prefix):
            meta = SYMBOL_META[prefix]
            return float(meta["tick_size"]), float(meta["tick_value"])
    inst = _find_inst(symbol)
    if inst is not None:
        return float(inst.tick_size), float(inst.tick_value)
    return 0.25, 1.0


def _asset_class_for(symbol: str) -> str:
    """Detect the asset class from a symbol (used to scale SL/TP/trailing)."""
    upper = (symbol or "").upper()
    if not upper:
        return "futures"
    # Futures prefixes (legacy table)
    for prefix in sorted(SYMBOL_META.keys(), key=len, reverse=True):
        if upper.startswith(prefix):
            return "futures"
    inst = _find_inst(symbol)
    if inst is not None:
        return inst.category
    if upper.endswith("USDT") or upper.endswith("-USD"):
        return "crypto"
    if len(upper) == 6 and upper.isalpha():
        return "fx"
    return "futures"


def _points_to_price_distance(
    points: float,
    *,
    symbol: str,
    reference_price: float | None,
) -> float:
    """Convert user-configured 'points' into a real price distance.

    The bot's UI uses 'points' as the unit, originally calibrated to CME
    futures (1 point = $1 of price move). For crypto / FX / indices we
    interpret 'points' as a percentage scale of price so the same
    presets work across every asset class.

    Rules:
      futures  : 1 point  = 1.0 of price (unchanged)
      crypto   : 1 point  = 0.05% of price  (10pts on BTC@60k  = $300)
      fx       : 1 point  = 1 pip  (auto from tick_size)
      indices  : 1 point  = 1.0 of price (unchanged, matches NAS100 etc.)
      metals   : 1 point  = 0.1 of price  (XAUUSD 10pts = $1.0)
      energy   : 1 point  = 0.01 of price (CL-style)
      default  : 1 point  = 1.0
    """
    if points <= 0:
        return 0.0
    asset_class = _asset_class_for(symbol)
    ref = float(reference_price or 0.0)
    if asset_class == "crypto":
        # Each point ~ 0.05% of price (a 'pip'-equivalent for crypto).
        if ref > 0:
            return points * ref * 0.0005
        return points  # fallback
    if asset_class == "fx":
        # tick_size on FX is one pip (0.00001 / 0.001 for JPY pairs).
        tick_size, _ = _symbol_meta(symbol)
        return points * (tick_size * 10.0 if tick_size > 0 else 0.0001)
    if asset_class == "metals":
        return points * 0.1
    if asset_class == "energy":
        return points * 0.01
    # futures / indices / fallback
    return points


class UserTradingEngine:
    def __init__(
        self,
        user_id: int,
        config: UserConfig,
        store: UserConfigStore,
        *,
        strategy: Any = None,
        config_loader: Callable[[], UserConfig | None] | None = None,
        shared_client: BrokerClient | None = None,
        guard: Any = None,
        allout: bool = False,
    ) -> None:
        self._user_id = user_id
        self._config = config
        self._store = store
        self._state = RuntimeState()
        self._stop = asyncio.Event()
        # `strategy` / `config_loader` / `shared_client` / `guard` are used by the
        # all-markets worker engines; the normal single-symbol engine leaves them None.
        self._strategy = strategy if strategy is not None else ScalpStrategy(config.strategy)
        self._config_loader = config_loader
        self._shared_client = shared_client
        self._guard = guard
        self._allout = allout
        try:
            self._brain: Brain | None = Brain.for_store(store)
        except Exception:  # noqa: BLE001 - learning must never stop trading
            self._brain = None
        self._open_trade: dict[str, Any] | None = None
        self._last_skip_reason: str = ""
        self._last_risk_mult: float = 1.0
        self._last_price: float | None = None
        self._last_signal_quality: float = 0.0
        self._last_risk_percent: float = 0.0
        self._cached_account_balance: float | None = None   # free margin
        self._cached_equity: float | None = None
        self._model_sl: float | None = None
        self._model_tp: float | None = None
        self._cached_account_balance_timestamp: float = 0.0
        self._just_exited: bool = False
        self._partial_done: bool = False
        # Consecutive-loss tracking (Code of Honor: loss-streak prevention).
        self._loss_streak: int = 0
        self._loss_streak_day: str = ""
        self._loss_pause_until: float = 0.0
        self._seed_signature: tuple[Any, ...] | None = None
        self._used_close_ids: list[int] = []
        self._slip_buffer_r: float = 0.0
        # Cooldown-safe management: while the broker is paused, keep trailing
        # and exit decisions alive from public prices and replay them first.
        self._broker_paused: bool = False
        self._pending_exit_reason: str = ""
        self._pending_entry: dict[str, Any] | None = None
        self._public_quote_cache: dict[str, tuple[float, float]] = {}
        self._position_read_failed: bool = False

    @staticmethod
    def _is_rate_limit_error(exc: object) -> bool:
        text = str(exc or "").lower()
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if code == 429:
            return True
        return any(h in text for h in (
            "cloudflare 1015", "1015 block", "error 1015", "1015", "429",
            "too many requests", "rate limit", "rate-limit", "ratelimit", "cooling down",
        ))

    async def _public_quote(self, symbol: str) -> float:
        """Best-effort public quote used only while the broker is paused."""
        now = time.time()
        hit = self._public_quote_cache.get(symbol)
        if hit and 0 <= now - hit[0] <= 4.0:
            return hit[1]

        def _fetch() -> float:
            from bot import tradingview
            snap = tradingview.snapshot(symbol, None)
            try:
                return float(snap.get("price") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        try:
            price = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=4.0)
        except Exception:  # noqa: BLE001 - keep the last public mark if the feed is down
            return hit[1] if hit and 0 <= now - hit[0] <= 60.0 else 0.0
        if not (math.isfinite(price) and price > 0):
            return hit[1] if hit and 0 <= now - hit[0] <= 60.0 else 0.0
        old = float(self._last_price or 0.0)
        if old > 0 and not (0.7 <= price / old <= 1.4):
            return old
        self._public_quote_cache[symbol] = (now, price)
        return price

    def _remember_pending_entry(self, signal: StrategySignal | None) -> None:
        if signal is None or not getattr(signal, "entry_signal", 0):
            return
        if self._pending_entry is None:
            self._pending_entry = {
                "signal": signal, "ts": time.time(),
                "price": float(self._last_price or 0.0),
            }

    async def _reconcile_after_pause(self, client: BrokerClient) -> None:
        """After a broker pause, check a local position against the real account."""
        if self._state.position_side == 0:
            return
        position = await self._get_broker_position(client, symbol=self._config.strategy.symbol)
        if self._position_read_failed:
            return
        if not position:
            self._apply_broker_position({"side": 0, "qty": 0.0})
            return
        side = self._normalize_broker_side(position.get("side"))
        try:
            qty = float(position.get("qty", 0.0) or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        if side != self._state.position_side or qty <= 0:
            self._apply_broker_position(position)
        else:
            self._state.position_qty = qty

    def _take_pending_entry(self) -> StrategySignal | None:
        item = self._pending_entry
        self._pending_entry = None
        if not item:
            return None
        signal = item.get("signal")
        if signal is None or not getattr(signal, "entry_signal", 0):
            return None
        age = time.time() - float(item.get("ts") or 0.0)
        tf = int(getattr(self._config.strategy, "timeframe_seconds", 0) or 300)
        if age > min(180.0, max(45.0, tf * 2.0)):
            return None
        ref = float(item.get("price") or 0.0)
        if ref > 0 and self._last_price:
            side = 1 if signal.entry_signal > 0 else -1
            move = (float(self._last_price) - ref) * side
            atr = float(getattr(signal, "atr", 0.0) or 0.0)
            tol = max(2.0 * atr, ref * 0.0025) if atr > 0 else ref * 0.0025
            if move > tol:
                return None
            stop = getattr(signal, "estimated_stop_price", None)
            if stop and float(stop) > 0 and side * (float(self._last_price) - float(stop)) <= 0:
                return None
        return signal
    def _meta(self, symbol: str) -> tuple[float, float]:
        """Tick size/value, using the broker's own lot value when known."""
        tick_size, tick_value = _symbol_meta(symbol)
        known = getattr(self, "_broker_value", None)
        if known and known[0] == symbol:
            return tick_size, known[1] * tick_size
        return tick_size, tick_value

    async def _load_contract_value(self, client: BrokerClient) -> None:
        fn = getattr(client, "contract_spec", None)
        symbol = self._config.strategy.symbol
        if callable(fn) and self._last_price:
            spec = await asyncio.to_thread(fn, symbol, float(self._last_price))
            self._broker_value = (symbol, float(spec["value_per_point"]))

    def _estimated_unrealized_pnl(self) -> float:
        if (
            self._state.position_side == 0
            or self._state.position_qty <= 0
            or self._state.entry_price <= 0
            or self._last_price is None
        ):
            return 0.0
        tick_size, tick_value = self._meta(self._config.strategy.symbol)
        if tick_size <= 0:
            return 0.0
        ticks_moved = (
            (self._last_price - self._state.entry_price) / tick_size
        ) * self._state.position_side
        return float(ticks_moved * tick_value * self._state.position_qty)

    def _compute_sl_tp_prices(self) -> tuple[float | None, float | None, float | None]:
        """Return (stop_loss_price, take_profit_price, trailing_sl_price)."""
        if self._state.position_side == 0 or self._state.entry_price <= 0:
            return None, None, None
        strategy = self._config.strategy
        side = self._state.position_side
        entry = self._state.entry_price
        symbol = strategy.symbol
        sl_pts_cfg = max(0.0, float(strategy.stop_loss_points))
        tp_pts_cfg = max(0.0, float(strategy.take_profit_points))
        trail_pts_cfg = max(0.0, float(strategy.trailing_stop_points))
        sl_dist = _points_to_price_distance(sl_pts_cfg, symbol=symbol, reference_price=entry)
        tp_dist = _points_to_price_distance(tp_pts_cfg, symbol=symbol, reference_price=entry)
        try:
            from bot.trailing import resolve_trailing
            trail_dist, _act, _lock = resolve_trailing(
                strategy, symbol=symbol, entry_price=entry, stop_price=self._model_sl)
        except Exception:  # noqa: BLE001
            trail_dist = _points_to_price_distance(trail_pts_cfg, symbol=symbol, reference_price=entry)

        # Match the auto-defaults applied in _handle_position so what we display
        # matches what actually triggers exits on crypto/FX/etc.
        asset_class = _asset_class_for(symbol)
        if (
            sl_dist <= 0
            and tp_dist <= 0
            and trail_dist <= 0
            and asset_class in {"crypto", "fx", "indices", "metals", "energy"}
            and entry > 0
        ):
            sl_dist = entry * 0.006
            tp_dist = entry * 0.012

        if side > 0:
            sl_price = (entry - sl_dist) if sl_dist > 0 else None
            tp_price = (entry + tp_dist) if tp_dist > 0 else None
        else:
            sl_price = (entry + sl_dist) if sl_dist > 0 else None
            tp_price = (entry - tp_dist) if tp_dist > 0 else None
        # The bracket computed at entry (user /settargets first, then model
        # structure, then auto-default) is the one that actually triggers.
        if self._model_sl and ((side > 0 and self._model_sl < entry) or (side < 0 and self._model_sl > entry)):
            sl_price = self._model_sl
        if self._model_tp and ((side > 0 and self._model_tp > entry) or (side < 0 and 0 < self._model_tp < entry)):
            tp_price = self._model_tp
        trail_price: float | None = None
        if (
            (trail_pts_cfg > 0 or sl_dist > 0)
            and self._state.trailing_stop_price > 0
        ):
            trail_price = self._state.trailing_stop_price
        return sl_price, tp_price, trail_price

    @property
    def snapshot(self) -> StatusSnapshot:
        position = "flat"
        if self._state.position_side > 0:
            position = f"long x{self._state.position_qty:.4f}"
        elif self._state.position_side < 0:
            position = f"short x{self._state.position_qty:.4f}"
        unrealized_pnl = self._estimated_unrealized_pnl()
        total_pnl = self._state.daily_realized_pnl + unrealized_pnl
        sl_price, tp_price, trail_price = self._compute_sl_tp_prices()
        return StatusSnapshot(
            running=not self._stop.is_set(),
            symbol=self._config.strategy.symbol,
            last_price=self._last_price,
            position=position,
            entry_price=self._state.entry_price if self._state.position_side != 0 else None,
            account_balance=self._cached_account_balance,
            equity=self._cached_equity,
            unrealized_pnl=unrealized_pnl,
            total_pnl=total_pnl,
            trade_count=self._state.trade_count,
            daily_realized_pnl=self._state.daily_realized_pnl,
            last_signal_quality=self._last_signal_quality,
            last_risk_percent=self._last_risk_percent,
            last_exit_reason=self._state.last_exit_reason,
            last_error=self._state.last_error,
            stop_loss_price=sl_price,
            take_profit_price=tp_price,
            trailing_sl_price=trail_price,
            broker_stop_price=(
                float(self._state.broker_stop_price)
                if self._state.broker_stop_price and self._state.position_side != 0
                else None
            ),
            daily_fees=self._state.daily_fees,
            fee_blocked=self._state.fee_blocked,
            skip_reason=self._last_skip_reason,
            risk_multiplier=self._last_risk_mult,
            active_mode=self._config.strategy.strategy_mode,
            active_tf=int(self._config.strategy.timeframe_seconds),
        )

    def request_stop(self) -> None:
        self._stop.set()

    def _reset_daily_if_needed(self) -> None:
        today = trading_day.day_id()
        if self._state.utc_day != today:
            self._state.utc_day = today
            self._state.trade_count = 0
            self._state.daily_realized_pnl = 0.0
            self._state.daily_fees = 0.0
            self._state.fee_blocked = 0
            self._loss_streak = 0
            self._loss_streak_day = today
            self._loss_pause_until = 0.0

    def _loss_pause_reason(self) -> str:
        """Reason text when the loss-streak pause is active, else empty."""
        if self._loss_pause_until and time.time() < self._loss_pause_until:
            until = datetime.fromtimestamp(self._loss_pause_until, timezone.utc).strftime("%H:%M UTC")
            return f"Loss-streak pause active until {until}."
        return ""

    def _record_trade_result(self, net: float) -> None:
        """Update the consecutive-loss counter from one closed trade (net of fees).

        When `loss_streak_pause` consecutive losing trades close, new entries
        are paused for `loss_streak_pause_minutes` (0 = rest of the trading day).
        A winning trade or a new trading day (15:00 MST) clears the streak and
        the pause. Exits are never blocked.
        """
        today = trading_day.day_id()
        if self._loss_streak_day != today:
            self._loss_streak_day = today
            self._loss_streak = 0
        if net is None or not math.isfinite(float(net)):
            return
        net = float(net)
        strategy = self._config.strategy
        if net < 0:
            self._loss_streak += 1
            threshold = int(getattr(strategy, "loss_streak_pause", 0) or 0)
            if threshold > 0 and self._loss_streak >= threshold:
                minutes = float(getattr(strategy, "loss_streak_pause_minutes", 0.0) or 0.0)
                now = time.time()
                if minutes > 0:
                    until = now + minutes * 60.0
                else:
                    until = trading_day.next_reset_ts()
                self._loss_pause_until = max(self._loss_pause_until, until)
        elif net > 0:
            self._loss_streak = 0
            self._loss_pause_until = 0.0

    @staticmethod
    def _extract_balance_value(account: dict[str, object]) -> float | None:
        # Prefer *available margin* / buying power over total balance so that
        # the risk-based sizing reflects what we can actually deploy without
        # getting rejected for insufficient margin.
        for key in (
            "availableMargin",
            "available_margin",
            "buyingPower",
            "availableFunds",
            "cashAvailableToTrade",
            "accountBalance",
            "balance",
            "cashBalance",
            "netLiq",
            "equity",
            "account_balance",
        ):
            raw = account.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return None

    def _fetch_account_balance(self, client: BrokerClient) -> float | None:
        # Free margin first: risk must be based on what can actually be deployed.
        from bot.margin import fetch_account_funds
        equity, free = fetch_account_funds(client, self._config.account_id, self._config.account_spec)
        if equity is not None:
            self._cached_equity = equity
        if free is not None:
            if equity is None:
                self._cached_equity = free
            return free if free > 0 else 0.0
        getter = getattr(client, "get_account_balance", None)
        if callable(getter):
            direct = getter(
                account_id=self._config.account_id,
                account_spec=self._config.account_spec,
            )
            if direct is not None:
                try:
                    direct_float = float(direct)
                except (TypeError, ValueError):
                    direct_float = 0.0
                if direct_float > 0:
                    return direct_float

        accounts = client.list_accounts()
        selected_id = str(self._config.account_id or "").strip().lower()
        selected_spec = str(self._config.account_spec or "").strip().lower()
        for account in accounts:
            account_id = str(account.get("id", "")).strip().lower()
            account_name = str(account.get("name", "")).strip().lower()
            if selected_id and account_id == selected_id:
                return self._extract_balance_value(account)
            if selected_spec and account_name == selected_spec:
                return self._extract_balance_value(account)

        if accounts:
            return self._extract_balance_value(accounts[0])
        return None

    def _broker_client_signature(self) -> str:
        credentials = self._config.credentials or {}
        return json.dumps(
            {
                "broker": normalize_broker_name(self._config.broker),
                "credentials": credentials,
            },
            sort_keys=True,
            default=str,
        )

    def _balance_scope_signature(self) -> str:
        credentials = self._config.credentials or {}
        selected_environment = ""
        if isinstance(credentials, dict):
            selected_environment = str(
                credentials.get("selected_environment")
                or credentials.get("environment", "")
            ).strip().lower()
        return "|".join(
            [
                normalize_broker_name(self._config.broker),
                str(self._config.account_id or ""),
                str(self._config.account_spec or ""),
                selected_environment,
            ]
        )

    async def _get_account_balance(self, client: BrokerClient) -> float | None:
        refresh_seconds = max(
            5.0,
            float(self._config.strategy.account_balance_refresh_seconds),
        )
        now = time.time()
        if (
            self._cached_account_balance is not None
            and (now - self._cached_account_balance_timestamp) <= refresh_seconds
        ):
            return self._cached_account_balance

        fetched = await asyncio.to_thread(self._fetch_account_balance, client)
        if fetched is not None and fetched > 0:
            self._cached_account_balance = fetched
            self._cached_account_balance_timestamp = now
        return self._cached_account_balance

    async def _refresh_account_balance_if_due(self, client: BrokerClient) -> None:
        refresh_seconds = max(
            5.0,
            float(self._config.strategy.account_balance_refresh_seconds),
        )
        now = time.time()
        if (
            self._cached_account_balance is not None
            and (now - self._cached_account_balance_timestamp) <= refresh_seconds
        ):
            return
        try:
            fetched = await asyncio.to_thread(self._fetch_account_balance, client)
        except Exception:  # noqa: BLE001
            return
        if fetched is not None and fetched > 0:
            self._cached_account_balance = fetched
            self._cached_account_balance_timestamp = now

    @staticmethod
    def _clamp_quantity(
        *,
        candidate_quantity: float,
        base_quantity: float,
        max_multiplier: float,
    ) -> float:
        # A legitimate 0 here means "the broker says we cannot afford
        # any qty" -- the order layer needs to see that 0 so it refuses
        # to send a doomed order. Do NOT silently bump back to 0.01.
        if not math.isfinite(candidate_quantity) or candidate_quantity < 0:
            candidate_quantity = base_quantity
        if candidate_quantity == 0:
            return 0.0
        max_qty = max(0.01, base_quantity) * max(1.0, max_multiplier)
        return max(0.0, min(candidate_quantity, max_qty))

    def _call_place_market_order(
        self,
        *,
        client: BrokerClient,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> Any:
        """Adapter that forwards SL/TP only to brokers that accept them.

        All built-in broker clients now accept the extra kwargs (TradeLocker
        forwards them to create_order; Tradovate/NinjaTrader/paper silently
        ignore them). For any *external* client whose signature is the
        legacy 5-kwarg form, fall back automatically by catching TypeError.
        """
        params: dict[str, Any] = {}
        try:
            params = dict(inspect.signature(client.place_market_order).parameters)
        except (TypeError, ValueError):
            params = {}
        accepts_bracket = (
            any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            or "stop_loss_price" in params
        )
        kwargs: dict[str, Any] = dict(
            account_spec=self._config.account_spec,
            account_id=self._config.account_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
        )
        if accepts_bracket:
            kwargs["stop_loss_price"] = stop_loss_price
            kwargs["take_profit_price"] = take_profit_price
        return client.place_market_order(**kwargs)

    def _compute_entry_bracket(
        self,
        *,
        signal: StrategySignal,
        side: int,
        entry_price_estimate: float | None,
    ) -> tuple[float | None, float | None]:
        """Compute (stop_loss_price, take_profit_price) for the order.

        Precedence (so the bot follows the user's commands):
          1) /settargets stop_loss_points / take_profit_points when > 0
             (converted per asset class, used exactly as asked - no scaling)
          2) the setup's own structural stop / target from the strategy signal
          3) auto-defaults (timeframe-scaled % of price or ATR)
        Returns (None, None) when entry price is unavailable.
        """
        if entry_price_estimate is None or entry_price_estimate <= 0:
            return None, None
        strategy = self._config.strategy
        symbol = strategy.symbol
        entry = float(entry_price_estimate)

        sl_pts_cfg = max(0.0, float(strategy.stop_loss_points))
        tp_pts_cfg = max(0.0, float(strategy.take_profit_points))

        # ---------- Timeframe scaler (auto-defaults only) ----------
        tf_seconds = max(1.0, float(getattr(strategy, "timeframe_seconds", 3) or 3))
        try:
            tf_scale = max(0.6, min(4.0, 1.0 + math.log10(tf_seconds / 3.0)))
        except ValueError:
            tf_scale = 1.0
        asset_class = _asset_class_for(symbol)
        sig_stop = getattr(signal, "estimated_stop_price", None)
        sig_tgt = getattr(signal, "target_price", None)
        atr = float(getattr(signal, "atr", 0.0) or 0.0)

        # ---------- Stop loss ----------
        if sl_pts_cfg > 0:
            sl_dist = _points_to_price_distance(sl_pts_cfg, symbol=symbol, reference_price=entry)
        elif sig_stop is not None and sig_stop > 0 and (entry - float(sig_stop)) * side > 0:
            sl_dist = abs(entry - float(sig_stop))
        elif asset_class in {"crypto", "fx", "indices", "metals", "energy"}:
            sl_dist = entry * 0.004 * tf_scale
        else:
            sl_dist = (atr * 1.5) if atr > 0 else entry * 0.002 * tf_scale
        if sl_dist <= 0:
            sl_dist = entry * 0.004 * tf_scale

        # ---------- Take profit ----------
        trail_only = bool(getattr(signal, "trail_only", False)) and tp_pts_cfg <= 0
        if tp_pts_cfg > 0:
            tp_dist = _points_to_price_distance(tp_pts_cfg, symbol=symbol, reference_price=entry)
        elif sig_tgt is not None and sig_tgt > 0 and (float(sig_tgt) - entry) * side > 0:
            tp_dist = abs(float(sig_tgt) - entry)
        elif trail_only:
            tp_dist = 0.0      # trailing-only exit: no fixed 2R target cuts the runner
        else:
            tp_dist = sl_dist * 2.0
        if tp_dist <= 0 and not trail_only:
            tp_dist = sl_dist * 2.0
        # Slippage buffer at bad stop-fill times: widen both sides and keep R:R.
        _buf = max(0.0, min(0.5, float(getattr(self, "_slip_buffer_r", 0.0) or 0.0)))
        if _buf > 0:
            sl_dist *= 1.0 + _buf
            if tp_dist > 0:
                tp_dist *= 1.0 + _buf

        if side > 0:
            sl_price = entry - sl_dist if sl_dist > 0 else None
            tp_price = entry + tp_dist if tp_dist > 0 else None
        else:
            sl_price = entry + sl_dist if sl_dist > 0 else None
            tp_price = entry - tp_dist if tp_dist > 0 else None

        self._model_sl, self._model_tp = sl_price, tp_price   # the in-trade monitor exits on these
        return sl_price, tp_price

    @staticmethod
    def _is_position_conflict_error(raw_error: str) -> bool:
        lowered = str(raw_error).strip().lower()
        if not lowered:
            return False
        markers = (
            "insufficient margin",
            "not enough margin",
            "margin requirement",
            "position conflict",
            "opposite position",
            "hedge",
            "position is being closed",
            "position is closing",
            "close existing position",
            "order rejected",
            "insufficient buying power",
            "buying power",
        )
        return any(marker in lowered for marker in markers)

    async def _determine_entry_quantity(
        self,
        client: BrokerClient,
        signal: StrategySignal,
    ) -> float:
        """Risk-size off FRESH available margin, then cap to what margin can carry."""
        self._cached_account_balance_timestamp = 0.0       # force a live read per entry
        try:
            await self._refresh_account_balance_if_due(client)
        except Exception:
            pass
        qty = await self._risk_quantity(client, signal)
        strategy = self._config.strategy
        free = self._cached_account_balance
        if qty <= 0 or free is None or self._last_price is None or getattr(client, "handles_margin", False):
            return qty
        tick_size, tick_value = self._meta(strategy.symbol)
        per_unit = tick_value / tick_size if tick_size > 0 else 1.0
        asset = _asset_class_for(strategy.symbol)
        mpu = await asyncio.to_thread(
            margin_per_unit, strategy.symbol, float(self._last_price), per_unit, asset,
            client, float(getattr(strategy, "margin_per_contract_override", 0.0)),
        )
        capped = cap_qty_by_margin(
            qty, free, mpu, float(getattr(strategy, "margin_buffer", 0.95)),
            whole=(asset == "futures"),
        )
        if capped < qty:
            self._last_skip_reason = (
                f"Size cut {qty:g}->{capped:g}: free margin ${free:,.0f}, ~${mpu:,.0f}/contract."
            )
        return capped

    async def _risk_quantity(
        self,
        client: BrokerClient,
        signal: StrategySignal,
    ) -> float:
        strategy = self._config.strategy
        base_quantity = max(0.01, float(strategy.quantity))

        min_risk = max(1.0, min(5.0, float(strategy.min_risk_percent)))
        max_risk = max(min_risk, min(5.0, float(strategy.max_risk_percent)))
        quality = max(0.0, min(1.0, float(signal.quality_score)))
        risk_percent = min_risk + ((max_risk - min_risk) * quality)
        # Learned risk scaling per strategy/session (0.4x-1.5x), capped by the
        # user's own max risk % and floored at 0.25%.
        self._last_risk_mult = self._brain_risk_multiplier(signal)
        risk_percent = max(0.25, min(max_risk, risk_percent * self._last_risk_mult))

        self._last_signal_quality = quality
        self._last_risk_percent = risk_percent

        if self._last_price is None:
            return 0.0

        account_balance = self._cached_account_balance
        from bot.margin import resolve_risk_usd
        quantity_for_risk = getattr(client, "quantity_for_risk", None)
        if account_balance is None or account_balance <= 0:
            fixed_usd = float(getattr(strategy, "risk_value", 0.0) or 0.0)
            if getattr(strategy, "risk_mode", "auto") != "usd" or fixed_usd <= 0:
                self._last_skip_reason = "No account balance, so % risk cannot be calculated. No trade."
                return 0.0
            risk_amount = fixed_usd
        else:
            equity = self._cached_equity if self._cached_equity else account_balance
            risk_amount = resolve_risk_usd(
                equity, strategy, self._state.daily_realized_pnl,
                risk_percent if getattr(strategy, "risk_mode", "auto") == "legacy" else 1.0)
        stop_price, _ = self._compute_entry_bracket(
            signal=signal,
            side=1 if signal.entry_signal > 0 else -1,
            entry_price_estimate=self._last_price,
        )
        if stop_price is None:
            self._last_skip_reason = "No stop price, so risk cannot be sized. No trade."
            return 0.0
        stop_distance = abs(self._last_price - stop_price)
        if stop_distance < _symbol_meta(strategy.symbol)[0] * 0.999:
            self._last_skip_reason = "Stop is on the entry price, so there is no real stop. No trade."
            return 0.0
        await self._load_contract_value(client)

        quantity_for_risk = getattr(client, "quantity_for_risk", None)
        if callable(quantity_for_risk):
            # Pass account_id when supported so margin-aware brokers (Tradovate)
            # can size strictly off available margin.
            kwargs: dict[str, Any] = {}
            try:
                import inspect
                sig = inspect.signature(quantity_for_risk)
                if "account_id" in sig.parameters:
                    kwargs["account_id"] = self._config.account_id
                if "account_spec" in sig.parameters:
                    kwargs["account_spec"] = self._config.account_spec
            except (TypeError, ValueError):
                pass
            candidate = await asyncio.to_thread(
                lambda: quantity_for_risk(
                    strategy.symbol,
                    float(self._last_price),
                    float(stop_price if stop_price is not None else self._last_price),
                    float(risk_amount),
                    float(base_quantity),
                    **kwargs,
                )
            )
            if candidate <= 0:
                self._last_skip_reason = (
                    f"Smallest {strategy.symbol} size would risk more than ${risk_amount:,.2f} "
                    f"or exceed free margin. No trade."
                )
            if callable(getattr(client, "contract_spec", None)):
                spec = await asyncio.to_thread(
                    client.contract_spec, strategy.symbol, float(self._last_price))
                wanted = size_for_risk(risk_amount, self._last_price, stop_price, spec)
                actual = candidate * stop_distance * spec["value_per_point"]
                if candidate >= wanted and actual > risk_amount * 1.10:
                    self._last_skip_reason = (
                        f"Smallest size taken: risking ${actual:,.0f} of ${risk_amount:,.0f}."
                    )
                if 0 < candidate < wanted:
                    self._last_skip_reason = (
                        f"Free margin cut size {wanted:g}->{candidate:g}: "
                        f"risking ${actual:,.0f} of ${risk_amount:,.0f}."
                    )
                return float(candidate)  # risk setting decides size; no fixed-lot cap
            return self._clamp_quantity(
                candidate_quantity=float(candidate),
                base_quantity=base_quantity,
                max_multiplier=strategy.max_position_size_multiplier,
            )

        effective_distance = max(stop_distance, max(self._last_price * 0.0005, 1e-6))
        _ts, _tv = _symbol_meta(strategy.symbol)
        candidate = risk_amount / (effective_distance * (_tv / _ts if _ts > 0 else 1.0))
        return self._clamp_quantity(
            candidate_quantity=float(candidate),
            base_quantity=base_quantity,
            max_multiplier=strategy.max_position_size_multiplier,
        )

    async def _seed_rapid_history(self, price: float) -> None:
        """Warm a kept rapid preset with real completed bars, once per config.

        These presets run 5m or 15m bars; sampling live ticks alone would take
        8-51 hours to arm EMA200. Public bar closes (same feed as the chart
        fallback) are seeded and scaled to the live quote so the levels join
        cleanly. Failures are ignored: the live sampler still fills the bars.
        If the configured timeframe does not match the tested bar size, nothing
        is seeded and the preset keeps waiting as usual.
        """
        st = self._config.strategy
        mode = st.strategy_mode
        want_tf = MODE_TIMEFRAMES.get(mode) or RAPID_TIMEFRAMES.get(mode)
        if want_tf is None or int(st.timeframe_seconds) != int(want_tf):
            return
        signature = (st.symbol, mode, int(st.timeframe_seconds))
        if self._seed_signature == signature:
            return
        self._seed_signature = signature
        if self._strategy.bars_ready() >= 30 or not (price > 0):
            return
        interval = {60: "1", 300: "5", 900: "15", 1800: "30", 3600: "60"}.get(int(want_tf))
        if interval is None:
            return
        try:
            from bot.tradingview import history_closes
            closes = await asyncio.to_thread(history_closes, st.symbol, interval, 260)
        except Exception:  # noqa: BLE001 - warm-up data is best effort
            return
        closes = [float(c) for c in closes if math.isfinite(float(c)) and float(c) > 0]
        if len(closes) < 30:
            return
        ratio = float(price) / closes[-1]
        if not (0.5 <= ratio <= 2.0):
            return
        self._strategy.seed([c * ratio for c in closes])

    async def run(self) -> None:
        if not self._config.credentials:
            raise RuntimeError("Missing broker credentials.")
        if self._config.account_id is None or not self._config.account_spec:
            raise RuntimeError("Missing account selection.")

        client: BrokerClient | None = None
        client_signature: str | None = None
        balance_scope_signature: str | None = None
        try:
            while not self._stop.is_set():
                started = time.time()
                self._reset_daily_if_needed()

                refreshed = (
                    self._config_loader()
                    if self._config_loader is not None
                    else self._store.get_user_config(self._user_id)
                )
                if refreshed:
                    self._config = refreshed
                    self._strategy.update_settings(self._config.strategy)

                current_balance_scope = self._balance_scope_signature()
                if current_balance_scope != balance_scope_signature:
                    self._cached_account_balance = None
                    self._cached_account_balance_timestamp = 0.0
                    balance_scope_signature = current_balance_scope

                if self._shared_client is not None:
                    client = self._shared_client
                else:
                    required_signature = self._broker_client_signature()
                    if client is None or required_signature != client_signature:
                        if client is not None:
                            client.close()
                        broker_name = normalize_broker_name(self._config.broker)
                        client = create_broker_client(broker_name, self._config.credentials)
                        from bot import copy_trade
                        client = copy_trade.wrap_client(
                            client, user_id=self._user_id, primary_broker=broker_name,
                            config_getter=lambda: ((self._store.get_user_config(self._user_id)
                                                    if self._store is not None else None) or self._config))
                        client_signature = required_signature

                signal: StrategySignal | None = None
                was_paused = self._broker_paused
                try:
                    self._just_exited = False
                    quote_limited = False
                    try:
                        self._last_price = await asyncio.to_thread(
                            client.get_last_price, self._config.strategy.symbol
                        )
                        self._broker_paused = False
                        if self._is_rate_limit_error(self._state.last_error):
                            self._state.last_error = ""
                    except Exception as exc:  # noqa: BLE001
                        if not self._is_rate_limit_error(exc):
                            raise
                        quote_limited = True
                        self._broker_paused = True
                        self._state.last_error = str(exc)
                        public_px = await self._public_quote(self._config.strategy.symbol)
                        if not (math.isfinite(public_px) and public_px > 0):
                            raise
                        self._last_price = public_px
                    if not quote_limited:
                        try:  # also restores P/L math after a restart
                            await self._load_contract_value(client)
                        except Exception as exc:  # noqa: BLE001
                            self._state.last_error = str(exc)
                    await self._seed_rapid_history(float(self._last_price or 0.0))
                    try:
                        _tick_size, _ = _symbol_meta(self._config.strategy.symbol)
                    except Exception:
                        _tick_size = 0.0
                    try:
                        signal = self._strategy.update_price(
                            self._last_price,
                            event_timestamp=time.time(),
                            tick_size=_tick_size,
                        )
                    except TypeError:
                        signal = self._strategy.update_price(
                            self._last_price,
                            event_timestamp=time.time(),
                        )
                    if quote_limited:
                        # Keep the open trade managed and remember a fresh
                        # entry signal. No broker call is made during the pause.
                        if self._state.position_side != 0:
                            await self._handle_position(client, signal)
                        else:
                            self._remember_pending_entry(signal)
                    else:
                        pending = self._take_pending_entry()
                        if was_paused:
                            await self._reconcile_after_pause(client)
                        await self._adopt_broker_position(client)
                        await self._handle_position(client, signal)
                        manual = getattr(self, "_manual", None)  # chart button: (side, expires)
                        if manual:
                            self._manual = None
                            if time.time() < manual[1] and self._state.position_side == 0:
                                stop = None
                            cfg = self._config.strategy
                            if float(cfg.stop_loss_points or 0) <= 0:  # no manual SL: use the swing
                                stop = structure_stop(
                                    list(self._strategy._prices), manual[0], signal.atr,
                                    max(8, int(getattr(cfg, "swing_lookback", 20))))
                            signal = StrategySignal(entry_signal=manual[0], quality_score=0.0, note="chart button",
                                                    estimated_stop_price=stop, atr=signal.atr)
                        used_pending = False
                        if pending is not None and self._state.position_side == 0:
                            await self._handle_entry(client, pending)
                            used_pending = True
                        if not used_pending:
                            await self._handle_entry(client, signal)
                        await self._refresh_account_balance_if_due(client)
                except Exception as exc:  # noqa: BLE001
                    self._state.last_error = str(exc)
                    if self._is_rate_limit_error(exc):
                        self._broker_paused = True
                        if self._state.position_side == 0:
                            self._remember_pending_entry(signal)

                elapsed = time.time() - started
                pause = max(0.005, self._config.strategy.poll_interval_seconds - elapsed)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=pause)
                except asyncio.TimeoutError:
                    pass
        finally:
            if client is not None and self._shared_client is None:
                client.close()

    @staticmethod
    def _normalize_broker_side(raw_side: object) -> int:
        lowered = str(raw_side).strip().lower()
        if lowered in {"buy", "long", "1"}:
            return 1
        if lowered in {"sell", "short", "-1"}:
            return -1
        try:
            numeric_value = float(raw_side)
        except (TypeError, ValueError):
            return 0
        if numeric_value > 0:
            return 1
        if numeric_value < 0:
            return -1
        return 0

    def _clear_local_position(self, *, reason: str = "", preserve_error: bool = False) -> None:
        self._state.position_side = 0
        self._state.position_qty = 0.0
        self._state.entry_price = 0.0
        self._state.entry_timestamp = 0.0
        self._state.high_water_price = 0.0
        self._state.low_water_price = 0.0
        self._state.trailing_stop_price = 0.0
        self._state.broker_stop_price = 0.0
        self._state.broker_stop_last_push_ts = 0.0
        self._state.last_exit_reason = reason
        self._model_sl = None
        self._model_tp = None
        self._partial_done = False
        self._pending_exit_reason = ""
        if not preserve_error:
            self._state.last_error = ""

    def _apply_broker_position(self, position: dict[str, object]) -> int:
        side = self._normalize_broker_side(position.get("side"))
        try:
            qty = float(position.get("qty", 0.0) or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            entry_price = float(position.get("entry_price", 0.0) or 0.0)
        except (TypeError, ValueError):
            entry_price = 0.0

        if side == 0 or qty <= 0:
            if self._state.position_side != 0 and self._open_trade is not None:
                est_pnl = self._estimated_unrealized_pnl()
                fees = self._round_trip_fees(self._state.entry_price, self._state.position_qty)
                self._state.daily_realized_pnl += est_pnl - fees
                self._state.daily_fees += fees
                self._brain_note_close(
                    gross_pnl=est_pnl, fees=fees, reason=self._state.last_exit_reason or "broker_exit"
                )
            self._used_close_ids = []
            self._clear_local_position(reason=self._state.last_exit_reason, preserve_error=True)
            return 0

        now = time.time()
        if self._state.position_side != side:
            self._partial_done = False
        self._state.position_side = side
        self._state.position_qty = qty
        if entry_price > 0:
            self._state.entry_price = entry_price
        elif self._last_price is not None and self._state.entry_price <= 0:
            self._state.entry_price = self._last_price
        if self._state.entry_timestamp <= 0:
            self._state.entry_timestamp = now
        reference_price = self._last_price if self._last_price is not None else self._state.entry_price
        self._state.high_water_price = reference_price
        self._state.low_water_price = reference_price
        self._state.last_error = ""
        return side

    async def _get_broker_position(
        self,
        client: BrokerClient,
        *,
        symbol: str | None = None,
    ) -> dict[str, object] | None:
        getter = getattr(client, "get_open_position", None)
        if not callable(getter):
            return None
        self._position_read_failed = False
        try:
            position = await asyncio.to_thread(
                getter,
                account_id=self._config.account_id,
                symbol=symbol or self._config.strategy.symbol,
            )
        except BrokerApiError as exc:
            self._position_read_failed = True
            self._state.last_error = str(exc)
            if self._is_rate_limit_error(exc):
                self._broker_paused = True
            return None
        except Exception as exc:  # noqa: BLE001 - a broker read bug must not kill the engine
            self._position_read_failed = True
            self._state.last_error = f"position check failed: {exc}"
            return None
        if isinstance(position, dict):
            return position
        return None

    async def _wait_for_flat(
        self,
        client: BrokerClient,
        *,
        symbol: str,
        timeout: float = 3.0,
        poll_interval: float = 0.1,
    ) -> bool:
        getter = getattr(client, "get_open_position", None)
        if not callable(getter):
            return True

        deadline = time.monotonic() + max(0.2, timeout)
        while time.monotonic() <= deadline:
            position = await self._get_broker_position(client, symbol=symbol)
            if self._position_read_failed:
                return False          # a failed read is not proof that the position is flat
            if not position:
                return True
            try:
                qty = float(position.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                qty = 0.0
            if qty <= 0:
                return True
            await asyncio.sleep(max(0.05, poll_interval))
        return False

    async def _wait_for_position(
        self,
        client: BrokerClient,
        *,
        symbol: str,
        desired_side: int,
        timeout: float = 2.0,
        poll_interval: float = 0.1,
    ) -> dict[str, object] | None:
        getter = getattr(client, "get_open_position", None)
        if not callable(getter):
            return None

        deadline = time.monotonic() + max(0.2, timeout)
        while time.monotonic() <= deadline:
            position = await self._get_broker_position(client, symbol=symbol)
            if position:
                try:
                    qty = float(position.get("qty", 0.0) or 0.0)
                except (TypeError, ValueError):
                    qty = 0.0
                if qty > 0 and self._normalize_broker_side(position.get("side")) == desired_side:
                    return position
            await asyncio.sleep(max(0.05, poll_interval))
        return None

    async def _push_trailing_stop_to_broker(
        self,
        client: BrokerClient,
        *,
        side: int,
        new_stop: float,
        entry_price: float,
    ) -> None:
        """Push a freshly-advanced trailing stop to the broker (TradeLocker).

        Firing-mishap guards:
          * Only ratchet in the profitable direction (never widen the stop).
          * Rate-limit to at most one call per 1.5s per engine tick.
          * Never push a stop closer than 0.05% of price change vs. the
            last pushed value (avoids modify-storms on ticky markets).
          * Never push a stop on the wrong side of entry when we don't
            even have an entry price yet.
          * Any broker error is caught and logged — the engine's own
            client-side trail continues to protect the position.
        """
        if new_stop is None or new_stop <= 0:
            return
        if entry_price is None or entry_price <= 0:
            return
        if getattr(self, "_broker_paused", False):
            return            # retry the same stop right after the broker pause
        modify_fn = getattr(client, "modify_position_stop_loss", None)
        if not callable(modify_fn):
            # Broker doesn't support server-side SL modify — rely on the
            # engine's own trailing exit (already working).
            return

        now = time.time()
        last_ts = float(self._state.broker_stop_last_push_ts or 0.0)
        if now - last_ts < 1.5:
            return

        last_pushed = float(self._state.broker_stop_price or 0.0)
        if last_pushed > 0:
            min_delta = max(abs(entry_price) * 0.0005, 1e-6)
            if side > 0 and new_stop <= last_pushed + min_delta:
                return
            if side < 0 and new_stop >= last_pushed - min_delta:
                return

        symbol = self._config.strategy.symbol
        try:
            result = await asyncio.to_thread(
                modify_fn,
                account_id=self._config.account_id,
                symbol=symbol,
                side=int(side),
                new_stop_price=float(new_stop),
            )
        except Exception as exc:  # noqa: BLE001
            # Never crash the engine on a modify failure — client-side
            # trail is still armed.
            self._state.last_error = f"trailing_modify_failed: {exc}"
            if self._is_rate_limit_error(exc):
                self._broker_paused = True
            else:
                self._state.broker_stop_last_push_ts = now
            return

        self._state.broker_stop_last_push_ts = now
        if isinstance(result, dict) and result.get("modified"):
            pushed_price = float(result.get("new_stop_price", new_stop) or new_stop)
            self._state.broker_stop_price = pushed_price
            if self._state.last_error.startswith("trailing_modify_failed"):
                self._state.last_error = ""
        elif isinstance(result, dict) and result.get("skipped_worse"):
            # The broker already has an equal or tighter stop. Remember the
            # desired level so the engine does not retry it every tick.
            pushed_price = float(result.get("new_stop_price", new_stop) or new_stop)
            self._state.broker_stop_price = pushed_price
            if self._state.last_error.startswith("trailing_modify_failed"):
                self._state.last_error = ""

    # ------------------------------------------------------------------
    # Costs + learning helpers
    # ------------------------------------------------------------------
    def _brain_settings(self) -> dict[str, Any]:
        if self._brain is None:
            return {}
        try:
            return self._brain._settings_cached(self._user_id)
        except Exception:  # noqa: BLE001
            return {}

    def _fee_overrides(self) -> dict[str, Any]:
        return dict(self._brain_settings().get("fees") or {})

    def _round_trip_fees(self, entry_price: float, qty: float) -> float:
        try:
            return float(
                round_trip_cost_money(
                    self._config.strategy.symbol, float(entry_price), float(qty), self._fee_overrides()
                )
            )
        except Exception:  # noqa: BLE001
            return 0.0

    def _account_type(self) -> str:
        """sim | demo | live for this single-strategy engine config."""
        broker = str(getattr(self._config, "broker", "") or "").strip().lower()
        if broker in ("crypto_paper", "paper", "sim", "simulation"):
            return "sim"
        return "demo" if is_paper_config(self._config) else "live"

    @staticmethod
    def _squash_symbol(symbol: Any) -> str:
        return re.sub(r"[^A-Z0-9]", "", str(symbol or "").upper())

    @staticmethod
    def _broker_charge_fields(row: dict[str, Any]) -> tuple[float, float]:
        """(commission, swap) from a closed-position row; missing = 0."""
        vals: list[float] = []
        for keys in (("fee", "commission", "fees"),
                     ("swap", "swapFee", "swap_fee", "rollover", "financing",
                      "funding", "fundingFee")):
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
            vals.append(val)
        return vals[0], vals[1]

    def _match_close_row(self, rows: list[dict[str, Any]], *, symbol: str, side: int,
                         qty: float, entry: float, opened_at: float, now: float,
                         base_qty: float | None = None, partial: bool = False) -> dict[str, Any] | None:
        want_side = "buy" if side > 0 else "sell"
        want_sym = self._squash_symbol(symbol)
        want_qty = float(qty or 0.0)
        base = max(float(base_qty or want_qty or 0.0), want_qty, 1e-12)
        allow_loose = bool(partial)
        used = {int(x) for x in getattr(self, "_used_close_ids", []) if str(x).lstrip("-").isdigit()}
        strict: tuple[tuple[float, float, float], dict[str, Any]] | None = None
        loose: tuple[tuple[float, float, float], dict[str, Any]] | None = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("side") or "").strip().lower() != want_side:
                continue
            if self._squash_symbol(row.get("symbol")) != want_sym:
                continue
            try:
                row_id = int(row.get("id") or 0)
            except (TypeError, ValueError):
                row_id = 0
            if row_id and row_id in used:
                continue
            try:
                ts = float(row.get("ts") or 0.0)
                if ts > 1e11:
                    ts /= 1000.0
                row_entry = float(row.get("entry") or 0.0)
                row_qty = float(row.get("qty") or 0.0)
                exit_px = float(row.get("exit") or 0.0)
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (ts, row_entry, row_qty, exit_px)):
                continue
            if exit_px <= 0 or row_entry <= 0 or row_qty <= 0:
                continue
            if ts > 0 and (ts < opened_at - 300.0 or ts > now + 300.0):
                continue
            entry_tol = max(abs(entry) * 0.005, 1e-9)
            if abs(row_entry - entry) > entry_tol:
                if not (allow_loose and abs(row_entry - entry) <= max(abs(entry) * 0.02, 1e-9)):
                    continue
            qty_tol = max(want_qty * 0.05, 1e-6)
            score = (abs(ts - now), abs(row_entry - entry), abs(row_qty - want_qty))
            if abs(row_qty - want_qty) <= qty_tol:
                if strict is None or score < strict[0]:
                    strict = (score, row)
            elif allow_loose and row_qty <= base * 1.05 + 1e-9:
                if loose is None or score < loose[0]:
                    loose = (score, row)
        best = strict or loose
        return best[1] if best else None

    async def _exact_close_from_broker(self, client: BrokerClient, *, symbol: str, side: int,
                                      qty: float, entry: float, opened_at: float, now: float,
                                      base_qty: float | None = None, partial: bool = False,
                                      attempts: int = 4) -> dict[str, Any] | None:
        """Match the broker closed-position row for this fill (exact PnL, fees, swap)."""
        reader = getattr(client, "recent_closed_positions", None)
        if not callable(reader):
            return None
        for attempt in range(max(1, attempts)):
            try:
                try:
                    rows = await asyncio.to_thread(reader, account_id=self._config.account_id)
                except TypeError:
                    rows = await asyncio.to_thread(reader)
            except Exception:  # noqa: BLE001 - keep the exit estimate as fallback
                return None
            matched = self._match_close_row(
                rows if isinstance(rows, list) else [], symbol=symbol, side=side, qty=qty,
                entry=entry, opened_at=opened_at, now=now, base_qty=base_qty, partial=partial)
            if matched is not None:
                try:
                    exit_px = float(matched.get("exit") or 0.0)
                except (TypeError, ValueError):
                    exit_px = 0.0
                if math.isfinite(exit_px) and exit_px > 0:
                    gross: float | None = None
                    try:
                        if matched.get("pnl") is not None:
                            parsed = float(matched["pnl"])
                            if math.isfinite(parsed):
                                gross = parsed
                    except (TypeError, ValueError):
                        gross = None
                    if gross is None:
                        tick_size, tick_value = self._meta(symbol)
                        gross = (((exit_px - entry) / tick_size) * side * tick_value * qty
                                 if tick_size > 0 else 0.0)
                    fee_val, swap_val = self._broker_charge_fields(matched)
                    fees = fee_val + swap_val
                    try:
                        row_id = int(matched.get("id") or 0)
                    except (TypeError, ValueError):
                        row_id = 0
                    if row_id and row_id not in self._used_close_ids:
                        self._used_close_ids.append(row_id)
                    return {"exit": exit_px, "gross": float(gross), "fees": float(fees),
                            "fee": fee_val, "swap": swap_val, "row": matched}
            if attempt + 1 < max(1, attempts):
                await asyncio.sleep(0.15)
        return None

    def _entry_gate(self, signal: StrategySignal, side: int) -> tuple[bool, str]:
        """Brain / portfolio / fee checks. Returns (allowed, reason)."""
        strategy = self._config.strategy
        self._slip_buffer_r = 0.0
        if self._guard is not None:
            ok, why = self._guard.allow_entry(self)
            if not ok:
                return False, why
        if self._brain is None or self._last_price is None:
            return True, ""
        try:
            hour = datetime.now(timezone.utc).hour
            ok, why = self._brain.entry_allowed(self._user_id, strategy.symbol, strategy.strategy_mode, hour)
            if not ok:
                return False, why
            try:
                from bot import discovery
                now_ts = time.time()
                account = self._account_type()
                rows = self._brain.trades(self._user_id)
                cd = discovery.same_day_big_loss_plan(
                    self._user_id, strategy.symbol, strategy.strategy_mode, side,
                    int(strategy.timeframe_seconds), account=account, now=now_ts, rows=rows or None)
                if cd.get("active"):
                    return False, str(cd.get("reason") or "same-day cooldown after a big loss.")
                slip = discovery.slippage_plan(
                    self._user_id, strategy.symbol, account, now=now_ts, hour=hour, rows=rows or None)
                if slip.get("action") == "pause":
                    return False, f"{slip.get('reason')}; no new entry."
                if slip.get("action") == "buffer":
                    self._slip_buffer_r = max(0.0, min(0.5, float(slip.get("buffer_r") or 0.0)))
            except Exception:  # noqa: BLE001 - learning checks never block trading on a bug
                pass
            vfn = getattr(self._brain, "validation_block", None)
            if callable(vfn):
                vblock, vwhy = vfn(
                    self._user_id, strategy.symbol, strategy.strategy_mode,
                    int(strategy.timeframe_seconds),
                )
                if vblock:
                    return False, vwhy
            gate_x = float(self._brain_settings().get("fee_gate_x", 1.5) or 0.0)
            if gate_x > 0:
                sl_price, tp_price = self._compute_entry_bracket(
                    signal=signal, side=side, entry_price_estimate=self._last_price
                )
                entry = float(self._last_price)
                if tp_price is not None:
                    target = abs(tp_price - entry)
                elif sl_price is not None:
                    target = abs(entry - sl_price) * 1.5   # trailing-only setups: proxy
                else:
                    target = 0.0
                cost = round_trip_cost_price(strategy.symbol, entry, self._fee_overrides())
                if cost > 0 and target < gate_x * cost:
                    self._state.fee_blocked += 1
                    return False, f"fees: target {target:.4g} < {gate_x:g}x cost {cost:.4g}"
        except Exception:  # noqa: BLE001
            return False, "Could not validate learning or fee gate."
        return True, ""

    def _entry_setup_label(self) -> str:
        return str(getattr(self, "_manual_label", "") or "").strip()[:64]

    def _market_context(self, signal: StrategySignal | None, symbol: str) -> dict[str, Any]:
        """Market snapshot (trend, volatility, indicators) saved on every trade."""
        try:
            from bot import neural
            price = float(self._last_price or 0.0)
            atr = float(getattr(signal, "atr", 0.0) or 0.0) if signal is not None else 0.0
            st = int(getattr(signal, "supertrend_direction", 0) or 0) if signal is not None else 0
            sma = getattr(signal, "sma_value", None) if signal is not None else None
            ema_fast = getattr(signal, "ema_fast_value", None) if signal is not None else None
            ema_slow = getattr(signal, "ema_slow_value", None) if signal is not None else None
            market = neural.market_tags(
                price, atr, asset_class=_asset_class_for(symbol), supertrend_direction=st,
                sma_value=sma, ema_fast=ema_fast, ema_slow=ema_slow,
                spread=getattr(signal, "spread", None) if signal is not None else None,
            )
            if signal is not None:
                if getattr(signal, "supertrend_line", None):
                    market["supertrend"] = round(float(signal.supertrend_line), 8)
                if sma:
                    market["sma"] = round(float(sma), 8)
                if ema_fast:
                    market["ema_fast"] = round(float(ema_fast), 8)
                if ema_slow:
                    market["ema_slow"] = round(float(ema_slow), 8)
                if getattr(signal, "target_price", None):
                    market["signal_target"] = round(float(signal.target_price), 8)
            return market
        except Exception:  # noqa: BLE001 - context is best effort
            return {"asset_class": _asset_class_for(symbol), "trend": "unknown", "volatility": "unknown"}

    def _brain_risk_multiplier(self, signal: StrategySignal | None = None) -> float:
        if self._brain is None:
            return 1.0
        try:
            strategy = self._config.strategy
            side = int(getattr(signal, "entry_signal", 0) or 0) if signal is not None else None
            market = self._market_context(signal, strategy.symbol)
            mult, why = self._brain.risk_multiplier(
                self._user_id,
                strategy.symbol,
                strategy.strategy_mode,
                int(strategy.timeframe_seconds),
                datetime.now(timezone.utc).hour,
                quality=float(getattr(signal, "quality_score", 0.0) or 0.0) if signal is not None else None,
                side=side,
                market=market, setup_label=self._entry_setup_label() or None,
                account=self._account_type() if hasattr(self, "_account_type") else None,
            )
            self._last_risk_why = str(why or "")[:180]
            return float(mult)
        except Exception:  # noqa: BLE001
            return 1.0

    def _send_entry_photo(self, signal: StrategySignal, *, side: int,
                          stop_price: float | None, quantity: float) -> None:
        """Send a chart photo for the real single-strategy entry.

        The photo shows only the strategy that actually entered, its configured
        timeframe and its filled entry/stop/target. Seen-only signals and
        generic scans send no photo.
        """
        try:
            from bot.setup_cards import spawn_setup_photo
            strategy = self._config.strategy
            entry = float(self._state.entry_price or self._last_price or 0.0)
            if entry <= 0:
                return
            acct = str(self._account_type() or "sim").lower()
            badge = "PAPER" if acct == "sim" else ("DEMO" if acct == "demo" else acct.upper())
            target = None
            try:
                if self._model_tp is not None and float(self._model_tp) > 0:
                    target = float(self._model_tp)
            except (TypeError, ValueError):
                target = None
            spawn_setup_photo(
                chat_id=self._user_id, symbol=str(strategy.symbol), side=int(side),
                tf=int(getattr(strategy, "timeframe_seconds", 0) or 0),
                setup_mode=str(getattr(strategy, "strategy_mode", "") or "setup"),
                entry=entry, stop=stop_price, target=target, qty=quantity,
                label=str(getattr(signal, "note", "") or "")[:80], caught=True,
                account_mode=badge,
            )
        except Exception:  # noqa: BLE001 - a photo must never stop the entry
            pass

    def _brain_note_entry(self, signal: StrategySignal, *, side: int, sl_price: float | None, quantity: float) -> None:
        # The open-trade context is kept even without a brain so the exact-once
        # close hook can still update the loss-streak counter.
        try:
            strategy = self._config.strategy
            entry = float(self._state.entry_price or self._last_price or 0.0)
            qty = float(self._state.position_qty or quantity)
            tick_size, tick_value = self._meta(strategy.symbol)
            dist = abs(entry - sl_price) if sl_price else entry * 0.006
            risk_money = (dist / tick_size) * tick_value * qty if tick_size > 0 else 0.0
            levels_set = any(
                float(getattr(strategy, k, 0.0) or 0.0) > 0
                for k in ("gex_call_wall", "gex_put_wall", "gex_flip", "iv_upper", "iv_lower")
            )
            setup_label = ""
            if "chart button" in str(getattr(signal, "note", "") or "").lower():
                setup_label = self._entry_setup_label()
                self._manual_label = ""
            account = self._account_type()
            context: dict[str, Any] = {}
            try:
                if self._brain is not None:
                    market = self._market_context(signal, strategy.symbol)
                    planned_rr = None
                    if self._model_tp and dist > 0:
                        planned_rr = abs(float(self._model_tp) - entry) / dist
                    context = self._brain.entry_context(
                        self._user_id, strategy.symbol, strategy.strategy_mode,
                        int(strategy.timeframe_seconds), datetime.now(timezone.utc).hour,
                        side=side, quality=float(signal.quality_score), account=account,
                        setup_label=setup_label, market=market, risk_mult=self._last_risk_mult,
                        risk_why=str(getattr(self, "_last_risk_why", "") or ""), scan=False,
                        planned_rr=planned_rr, note=getattr(signal, "note", "") or "", source="engine",
                    )
            except Exception:  # noqa: BLE001
                context = {}
            try:
                from bot import narrative
                narrative.attach(
                    context, symbol=strategy.symbol, side=side, entry=entry,
                    stop=float(sl_price or 0.0),
                    target=float(self._model_tp) if self._model_tp else None,
                    qty=qty, account=account, risk_pct=float(self._state.last_risk_percent or 0.0),
                    source="engine", note=getattr(signal, "note", "") or "")
            except Exception:  # noqa: BLE001
                pass
            self._open_trade = {
                "opened_at": time.time(), "symbol": strategy.symbol, "broker": self._config.broker,
                "is_paper": is_paper_config(self._config), "mode": strategy.strategy_mode,
                "tf": int(strategy.timeframe_seconds), "side": side, "qty": qty, "entry": entry,
                "base_qty": qty, "risk_money": risk_money, "quality": float(signal.quality_score),
                "risk_mult": self._last_risk_mult, "levels_set": levels_set,
                "allout": self._allout, "note": getattr(signal, "note", "") or "",
                "executed": account != "sim", "account": account,
                "setup_label": setup_label, "flip_from_side": 0,
                "stop_price": float(sl_price or 0.0), "context": context,
            }
            self._used_close_ids = []
        except Exception:  # noqa: BLE001
            self._open_trade = None

    def _brain_note_close(self, *, gross_pnl: float, fees: float, reason: str,
                          exit_price: float | None = None) -> None:
        ctx, self._open_trade = self._open_trade, None
        if ctx is None:
            return
        net = float(gross_pnl or 0.0) - float(fees or 0.0)
        exit_px = float(exit_price or self._last_price or 0.0)
        try:
            self._record_trade_result(net)
        except Exception:  # noqa: BLE001 - risk math must never break a close
            pass
        try:      # win/loss card with the PnL on an anime picture (never blocks trading)
            from bot.result_cards import spawn_result_card
            try:
                from bot import narrative
                story = narrative.why_of(ctx.get("context") or {}, str(ctx.get("note") or ""))
            except Exception:  # noqa: BLE001
                story = ""
            spawn_result_card(chat_id=self._user_id, net=net, risk_money=ctx.get("risk_money") or 0.0,
                              symbol=str(ctx.get("symbol") or ""), side=int(ctx.get("side") or 0),
                              tf=int(ctx.get("tf") or 0), setup=str(ctx.get("mode") or ""),
                              account_mode=("PAPER" if ctx.get("account") == "sim"
                                            else str(ctx.get("account") or "").upper()),
                              exit_reason=reason, entry=ctx.get("entry"), exit=exit_px,
                              lesson=(f"Why: {story}" if story else ""))
        except Exception:  # noqa: BLE001
            pass
        if self._brain is None:
            return
        try:
            self._brain.record_trade(
                user_id=self._user_id, closed_at=time.time(), exit=exit_px,
                gross=gross_pnl, fees=fees, net=net, exit_reason=reason, **ctx,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _close_position(
        self,
        client: BrokerClient,
        *,
        reason: str,
    ) -> bool:
        strategy = self._config.strategy
        if self._broker_paused:
            self._pending_exit_reason = reason
            return False
        if self._state.position_side == 0:
            broker_position = await self._get_broker_position(client, symbol=strategy.symbol)
            if self._position_read_failed:
                if self._broker_paused:
                    self._pending_exit_reason = reason
                return False
            if broker_position:
                self._apply_broker_position(broker_position)
        if self._state.position_side == 0:
            return True

        side = self._state.position_side
        qty = max(0.0, float(self._state.position_qty))
        tick_size, tick_value = self._meta(strategy.symbol)
        pnl = 0.0
        if self._last_price is not None and self._state.entry_price > 0 and tick_size > 0 and qty > 0:
            ticks_moved = ((self._last_price - self._state.entry_price) / tick_size) * side
            pnl = float(ticks_moved * tick_value * qty)

        close_symbol_position = getattr(client, "close_symbol_position", None)
        try:
            if callable(close_symbol_position):
                await asyncio.to_thread(
                    close_symbol_position,
                    account_id=self._config.account_id,
                    symbol=strategy.symbol,
                )
            else:
                if self._last_price is None:
                    return False
                close_side = "sell" if side > 0 else "buy"
                await asyncio.to_thread(
                    client.place_market_order,
                    account_spec=self._config.account_spec,
                    account_id=self._config.account_id,
                    symbol=strategy.symbol,
                    side=close_side,
                    quantity=qty,
                )
        except BrokerApiError as exc:
            self._state.last_error = str(exc)
            if self._is_rate_limit_error(exc):
                self._broker_paused = True
                self._pending_exit_reason = reason
            return False
        except Exception as exc:  # noqa: BLE001 - never kill the loop with a close open
            self._state.last_error = f"close failed: {exc}"
            if self._is_rate_limit_error(exc):
                self._broker_paused = True
                self._pending_exit_reason = reason
            return False

        is_flat = await self._wait_for_flat(
            client,
            symbol=strategy.symbol,
            timeout=3.0,
            poll_interval=0.1,
        )
        if not is_flat:
            broker_position = await self._get_broker_position(client, symbol=strategy.symbol)
            if broker_position:
                self._apply_broker_position(broker_position)
            if self._broker_paused:
                self._pending_exit_reason = reason
            self._state.last_error = f"Exit submitted but {strategy.symbol} is still open at the broker."
            return False

        ctx = self._open_trade or {}
        opened_at = float(ctx.get("opened_at") or self._state.entry_timestamp or 0.0)
        base_qty = float(ctx.get("base_qty") or ctx.get("qty") or qty)
        entry_price = float(self._state.entry_price)
        exact = await self._exact_close_from_broker(
            client, symbol=strategy.symbol, side=side, qty=qty, entry=entry_price,
            opened_at=opened_at, now=time.time(), base_qty=base_qty, partial=qty < base_qty * 0.999)
        exit_px = self._last_price
        if exact is not None:
            pnl = float(exact["gross"])
            fees = float(exact["fees"])
            exit_px = float(exact["exit"])
        else:
            fees = self._round_trip_fees(self._state.entry_price, qty)
        self._state.daily_realized_pnl += pnl - fees
        self._state.daily_fees += fees
        self._brain_note_close(gross_pnl=pnl, fees=fees, reason=reason, exit_price=exit_px)
        self._used_close_ids = []
        self._clear_local_position(reason=reason)
        self._just_exited = True
        return True

    async def _handle_entry(self, client: BrokerClient, signal: StrategySignal) -> None:
        if signal.entry_signal == 0:
            return
        if self._last_price is None:
            return
        if self._broker_paused:
            self._remember_pending_entry(signal)
            return

        strategy = self._config.strategy
        desired_side = 1 if signal.entry_signal > 0 else -1
        bypass_cooldown = self._just_exited

        broker_position = await self._get_broker_position(client, symbol=strategy.symbol)
        if broker_position:
            self._apply_broker_position(broker_position)

        if self._state.position_side != 0:
            if desired_side == self._state.position_side:
                return
            if not await self._close_position(client, reason="entry_flip"):
                return
            bypass_cooldown = True

        # Daily counters always roll over before any gate is checked, even when
        # the caller drives _handle_entry directly (tests, manual entry).
        self._reset_daily_if_needed()
        # 0 means "no limit" for every cap - it used to block every entry,
        # because 0 >= 0 is true and 0 <= -abs(0) is true on a fresh session.
        daily_cap = int(getattr(strategy, "max_trades_per_day", 0) or 0)
        if daily_cap > 0 and self._state.trade_count >= daily_cap:
            self._last_skip_reason = f"Daily trade limit reached (resets at {trading_day.RESET_TEXT})."
            return
        if strategy.max_trades_per_session > 0 and self._state.trade_count >= strategy.max_trades_per_session:
            self._last_skip_reason = f"Session trade limit reached (resets at {trading_day.RESET_TEXT})."
            return
        pause = self._loss_pause_reason()
        if pause:
            self._last_skip_reason = pause
            return
        from bot.margin import resolve_daily_limit, resolve_daily_target
        _lim = resolve_daily_limit(self._cached_equity or self._cached_account_balance, strategy)
        if _lim > 0 and self._state.daily_realized_pnl <= -abs(_lim):
            self._last_skip_reason = f"Daily loss limit reached (resets at {trading_day.RESET_TEXT})."
            return
        _target = resolve_daily_target(self._cached_equity or self._cached_account_balance, strategy)
        if _target > 0 and self._state.daily_realized_pnl >= _target:
            self._last_skip_reason = f"Daily profit target reached (resets at {trading_day.RESET_TEXT})."
            return
        if (
            not bypass_cooldown
            and (time.time() - self._state.last_entry_timestamp) < strategy.cooldown_seconds
        ):
            return

        allowed, skip_why = self._entry_gate(signal, desired_side)
        if not allowed:
            self._last_skip_reason = skip_why
            return
        self._last_skip_reason = ""

        quantity = await self._determine_entry_quantity(client, signal)
        if quantity <= 0:
            # Margin-aware sizing refused -- don't even try to submit.
            self._state.last_error = self._last_skip_reason or (
                f"Skipping entry on {strategy.symbol}: size is below the broker minimum."
            )
            return
        side = "buy" if signal.entry_signal > 0 else "sell"

        # ----------------------------------------------------------------
        # Pre-compute SL / TP price so we can send them as a native bracket
        # to brokers that support it (TradeLocker). Engine-side emulation
        # still runs as a safety net. The distances are timeframe-scaled
        # so a 1m scalp gets a tight SL and a 15m swing gets a wider one.
        # ----------------------------------------------------------------
        sl_price_for_order, tp_price_for_order = self._compute_entry_bracket(
            signal=signal,
            side=1 if side == "buy" else -1,
            entry_price_estimate=self._last_price,
        )

        close_opposite_positions = getattr(client, "close_opposite_positions", None)
        if callable(close_opposite_positions):
            try:
                await asyncio.to_thread(
                    close_opposite_positions,
                    account_id=self._config.account_id,
                    symbol=strategy.symbol,
                    desired_side=side,
                )
            except BrokerApiError as exc:
                self._state.last_error = str(exc)
                if self._is_rate_limit_error(exc):
                    self._broker_paused = True
                    self._remember_pending_entry(signal)
                return
            except Exception as exc:  # noqa: BLE001 - order flow must stay alive
                self._state.last_error = f"opposite-position close failed: {exc}"
                if self._is_rate_limit_error(exc):
                    self._broker_paused = True
                    self._remember_pending_entry(signal)
                return

        max_attempts = 4
        retry_delays = (0.1, 0.25, 0.5, 1.0)
        order_error: BrokerApiError | None = None
        order_result: Any = None
        current_quantity = quantity
        for attempt in range(1, max_attempts + 1):
            try:
                # Pass sl/tp as **kwargs so brokers that don't support them
                # (Tradovate / paper) still accept the call -- their
                # signatures explicitly absorb these kwargs.
                order_result = await asyncio.to_thread(
                    self._call_place_market_order,
                    client=client,
                    symbol=strategy.symbol,
                    side=side,
                    quantity=current_quantity,
                    stop_loss_price=sl_price_for_order,
                    take_profit_price=tp_price_for_order,
                )
                order_error = None
                break
            except BrokerApiError as exc:
                order_error = exc
                err_text = str(exc).lower()
                if (
                    attempt < max_attempts
                    and ("insufficient" in err_text or "margin" in err_text)
                    and current_quantity > 0.01
                ):
                    # Halve qty and retry -- handles spread/slippage that
                    # briefly pushed us past the affordable cap.
                    current_quantity = max(0.01, round(current_quantity * 0.5, 8))
                    await asyncio.sleep(retry_delays[min(attempt - 1, len(retry_delays) - 1)])
                    continue
                if (
                    attempt >= max_attempts
                    or not self._is_position_conflict_error(str(exc))
                ):
                    self._state.last_error = str(exc)
                    if self._is_rate_limit_error(exc):
                        self._broker_paused = True
                        self._remember_pending_entry(signal)
                    return
                await asyncio.sleep(retry_delays[min(attempt - 1, len(retry_delays) - 1)])
            except Exception as exc:  # noqa: BLE001 - a broker/network bug must not kill the loop
                self._state.last_error = f"order failed: {exc}"
                return
        quantity = current_quantity

        if order_error is not None:
            self._state.last_error = str(order_error)
            return

        # Some brokers cap or round the size they actually send. Use the size
        # they report when the position feed is slow or unavailable.
        filled_qty = float(quantity)
        fill_price: float | None = None
        if isinstance(order_result, dict):
            for key in ("filled_qty", "qty", "quantity"):
                try:
                    value = float(order_result.get(key) or 0.0)
                except (TypeError, ValueError):
                    value = 0.0
                if value > 0:
                    filled_qty = value
                    break
            for key in ("fill_price", "price", "entry_price"):
                try:
                    value = float(order_result.get(key) or 0.0)
                except (TypeError, ValueError):
                    value = 0.0
                if value > 0:
                    fill_price = value
                    break
        if filled_qty <= 0:
            filled_qty = float(quantity)

        opened_position = await self._wait_for_position(
            client,
            symbol=strategy.symbol,
            desired_side=desired_side,
            timeout=2.0,
            poll_interval=0.1,
        )
        if opened_position:
            self._apply_broker_position(opened_position)
        else:
            self._state.position_side = desired_side
            self._state.position_qty = filled_qty
            self._state.entry_price = fill_price or self._last_price
            self._state.entry_timestamp = time.time()
            self._state.high_water_price = self._state.entry_price
            self._state.low_water_price = self._state.entry_price

        self._state.last_entry_timestamp = time.time()
        self._state.trailing_stop_price = 0.0
        self._state.broker_stop_price = 0.0
        self._state.broker_stop_last_push_ts = 0.0
        self._partial_done = False
        self._state.trade_count += 1
        self._state.last_exit_reason = ""
        self._state.last_error = ""
        self._brain_note_entry(signal, side=desired_side, sl_price=sl_price_for_order, quantity=filled_qty)
        self._send_entry_photo(signal, side=desired_side, stop_price=sl_price_for_order,
                               quantity=filled_qty)

    async def _adopt_broker_position(self, client: BrokerClient) -> bool:
        """Take over a position that is already open on the active account.

        After a restart the engine has no local state. Without this an old
        position would not get the trailing stop or the exit rules until a new
        signal arrived. The broker entry price and size become the position and
        the normal exit rules manage it from here.
        """
        if self._broker_paused:
            return False
        if self._state.position_side != 0:
            return False
        now = time.time()
        last_check = float(getattr(self, "_adopt_check_ts", 0.0) or 0.0)
        if now - last_check < 5.0:
            return False
        self._adopt_check_ts = now
        position = await self._get_broker_position(client, symbol=self._config.strategy.symbol)
        if not position:
            return False
        side = self._apply_broker_position(position)
        if side == 0:
            return False
        if self._last_price is not None:
            self._state.high_water_price = float(self._last_price)
            self._state.low_water_price = float(self._last_price)
        self._state.trailing_stop_price = 0.0
        self._state.broker_stop_price = 0.0
        self._state.broker_stop_last_push_ts = 0.0
        self._partial_done = False
        try:
            strategy = self._config.strategy
            entry = float(self._state.entry_price or self._last_price or 0.0)
            qty = float(self._state.position_qty or 0.0)
            risk_pct = max(0.0, float(getattr(strategy, "min_risk_percent", 0.0) or 0.0))
            self._open_trade = {
                "opened_at": now, "symbol": strategy.symbol, "broker": self._config.broker,
                "is_paper": is_paper_config(self._config), "mode": "adopted",
                "tf": int(strategy.timeframe_seconds), "side": side, "qty": qty, "entry": entry,
                "base_qty": qty,
                "risk_money": entry * risk_pct / 100.0 if entry > 0 else 0.0,
                "quality": 0.0, "risk_mult": 1.0, "levels_set": False,
                "allout": self._allout, "note": "adopted open position",
                "executed": self._account_type() != "sim", "account": self._account_type(),
                "setup_label": "", "flip_from_side": 0, "stop_price": 0.0,
                "context": {},
            }
            try:
                if self._brain is not None:
                    self._open_trade["context"] = self._brain.entry_context(
                        self._user_id, strategy.symbol, "adopted", int(strategy.timeframe_seconds),
                        datetime.now(timezone.utc).hour, side=side, quality=0.0,
                        account=self._account_type(), setup_label="",
                        market={"asset_class": _asset_class_for(strategy.symbol), "price": entry,
                                "trend": "unknown", "volatility": "unknown", "session": "adopted"},
                        risk_mult=1.0, risk_why="adopted open position", scan=False,
                        note="adopted open position", source="adopted", now=now,
                    )
            except Exception:  # noqa: BLE001
                pass
            self._used_close_ids = []
        except Exception:  # noqa: BLE001 - bookkeeping must never stop adoption
            self._open_trade = None
        self._state.last_error = ""
        return True

    async def _maybe_take_partial(self, client: BrokerClient, signal: StrategySignal, *,
                                 side: int, entry_price: float) -> None:
        """Bank the strategy's partial profit target once, at its R multiple."""
        if (getattr(self, "_broker_paused", False) or self._partial_done
                or self._state.position_side == 0 or self._state.position_qty <= 0):
            return
        at_r = float(getattr(signal, "partial_at_r", 0.0) or 0.0)
        fraction = float(getattr(signal, "partial_fraction", 0.0) or 0.0)
        if at_r <= 0 or fraction <= 0 or self._last_price is None or entry_price <= 0:
            return
        fraction = min(fraction, 0.95)
        risk = 0.0
        if self._model_sl is not None:
            try:
                risk = abs(entry_price - float(self._model_sl))
            except (TypeError, ValueError):
                risk = 0.0
        if not math.isfinite(risk) or risk <= 0:
            risk = abs(entry_price) * 0.006
        if side * (float(self._last_price) - entry_price) < at_r * risk:
            return
        symbol = self._config.strategy.symbol
        step = 0.0
        spec_fn = getattr(client, "contract_spec", None)
        if callable(spec_fn):
            try:
                spec = await asyncio.to_thread(spec_fn, symbol, float(self._last_price))
                if isinstance(spec, dict):
                    step = float(spec.get("step") or spec.get("tick_size") or 0.0)
            except Exception:  # noqa: BLE001
                step = 0.0
        if not math.isfinite(step) or step <= 0:
            step = 1.0 if _asset_class_for(symbol) == "futures" else 0.01
        total = float(self._state.position_qty)
        qty = round(math.floor(total * fraction / step + 1e-9) * step, 10)
        if qty > 0 and total - qty < step - 1e-9:
            qty = round(math.floor((total - step) / step + 1e-9) * step, 10)
        if qty <= 0:
            self._partial_done = True      # too small to split in whole broker steps
            return
        partial_fn = None
        closer = getattr(client, "close_partial_position", None)
        if callable(closer):
            partial_fn = closer
        else:
            raw_closer = getattr(client, "close_symbol_position", None)
            if callable(raw_closer):
                try:
                    params = inspect.signature(raw_closer).parameters
                except (TypeError, ValueError):
                    params = {}
                if "quantity" in params:
                    partial_fn = raw_closer
        if partial_fn is None:
            self._partial_done = True     # no partial support: keep managing full size
            return
        self._partial_done = True          # one attempt per position; failure must not spam orders
        try:
            await asyncio.to_thread(
                partial_fn,
                account_id=self._config.account_id,
                symbol=symbol,
                quantity=float(qty),
            )
        except Exception as exc:  # noqa: BLE001 - stop/target still protect the rest
            self._state.last_error = f"partial exit failed: {exc}"
            if self._is_rate_limit_error(exc):
                self._broker_paused = True
                self._partial_done = False
            return
        new_qty = max(0.0, total - qty)
        try:
            position = await self._get_broker_position(client, symbol=symbol)
        except Exception:  # noqa: BLE001
            position = None
        if isinstance(position, dict):
            try:
                reported = float(position.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                reported = 0.0
            if reported > 0:
                new_qty = reported
        ctx = dict(self._open_trade or {})
        opened_at = float(ctx.get("opened_at") or self._state.entry_timestamp or 0.0)
        base_qty = float(ctx.get("base_qty") or total or qty)
        now = time.time()
        exact = await self._exact_close_from_broker(
            client, symbol=symbol, side=side, qty=qty, entry=entry_price,
            opened_at=opened_at, now=now, base_qty=base_qty, partial=False)
        tick_size, tick_value = self._meta(symbol)
        exit_px = self._last_price
        if exact is not None:
            gross = float(exact["gross"])
            fees = float(exact["fees"])
            exit_px = float(exact["exit"])
        else:
            gross = 0.0
            if tick_size > 0:
                ticks = ((float(self._last_price) - entry_price) / tick_size) * side
                gross = float(ticks * tick_value * qty)
            fees = self._round_trip_fees(entry_price, qty)
        self._state.daily_realized_pnl += gross - fees
        self._state.daily_fees += fees
        if ctx and self._brain is not None:
            try:
                strategy = self._config.strategy
                share = qty / max(base_qty, 1e-12)
                self._brain.record_trade(
                    user_id=self._user_id, opened_at=opened_at, closed_at=now,
                    symbol=symbol, broker=ctx.get("broker") or self._config.broker,
                    is_paper=ctx.get("is_paper"), mode=ctx.get("mode") or strategy.strategy_mode,
                    tf=int(ctx.get("tf") or strategy.timeframe_seconds or 0), side=side,
                    qty=qty, entry=entry_price, exit=exit_px, gross=gross, fees=fees,
                    net=gross - fees, risk_money=float(ctx.get("risk_money") or 0.0) * share,
                    exit_reason="partial_target", quality=ctx.get("quality") or 0.0,
                    risk_mult=ctx.get("risk_mult") or 1.0, note=ctx.get("note") or "",
                    levels_set=ctx.get("levels_set"), allout=ctx.get("allout"),
                    executed=ctx.get("executed"), setup_label=ctx.get("setup_label") or "",
                    flip_from_side=ctx.get("flip_from_side") or 0,
                    stop_price=ctx.get("stop_price") or 0.0,
                    context=ctx.get("context") or {},
                )
            except Exception:  # noqa: BLE001 - partial is banked; study can catch up later
                pass
        if new_qty <= 0:
            self._open_trade = None
            self._used_close_ids = []
            self._clear_local_position(reason="partial_exit")
            self._just_exited = True
            return
        self._state.position_qty = new_qty

    async def _handle_position(self, client: BrokerClient, signal: StrategySignal) -> None:
        if self._state.position_side == 0:
            return
        if self._last_price is None:
            return
        if self._pending_exit_reason:
            if self._broker_paused:
                return
            pending = self._pending_exit_reason
            if await self._close_position(client, reason=pending):
                self._pending_exit_reason = ""
                return
            if self._broker_paused:
                return

        strategy = self._config.strategy
        side = self._state.position_side
        entry_price = float(self._state.entry_price)
        symbol = strategy.symbol

        # Convert configured trailing units (points/percent/atr/r) into price
        # distances for this asset class, then let a setup's own R-based trail
        # override it (used by the all-day models and the 1m NY ORB).
        sl_pts_cfg = max(0.0, float(strategy.stop_loss_points))
        tp_pts_cfg = max(0.0, float(strategy.take_profit_points))
        trail_pts_cfg = max(0.0, float(strategy.trailing_stop_points))
        trail_act_pts_cfg = max(0.0, float(strategy.trailing_activation_points))
        trail_lock_pts_cfg = max(0.0, float(strategy.trailing_lock_in_points))

        sl_pts = _points_to_price_distance(sl_pts_cfg, symbol=symbol, reference_price=entry_price)
        tp_pts = _points_to_price_distance(tp_pts_cfg, symbol=symbol, reference_price=entry_price)
        try:
            from bot.trailing import resolve_trailing
            trail_pts, trail_act_pts, trail_lock_pts = resolve_trailing(
                strategy, symbol=symbol, entry_price=entry_price,
                stop_price=self._model_sl, atr=(getattr(signal, "atr", None) if signal else None))
        except Exception:  # noqa: BLE001
            trail_pts = _points_to_price_distance(trail_pts_cfg, symbol=symbol, reference_price=entry_price)
            trail_act_pts = _points_to_price_distance(trail_act_pts_cfg, symbol=symbol, reference_price=entry_price)
            trail_lock_pts = _points_to_price_distance(trail_lock_pts_cfg, symbol=symbol, reference_price=entry_price)
        sig_trail = getattr(signal, "trail_distance", None) if signal is not None else None
        if sig_trail is not None and float(sig_trail) > 0:
            trail_pts = float(sig_trail)
            sig_act = getattr(signal, "trail_activation", None)
            trail_act_pts = max(0.0, float(sig_act)) if sig_act is not None else 0.0
            sig_lock = getattr(signal, "trail_lock_in", None)
            trail_lock_pts = max(0.0, float(sig_lock)) if sig_lock is not None else 0.0

        # --- Auto-SL/TP/Trail fallback for crypto-style presets where the
        # preset deliberately leaves all 3 at 0 (we add ATR-based defaults
        # so the position still has a hard exit and doesn't run forever).
        asset_class = _asset_class_for(symbol)
        if (
            sl_pts <= 0
            and tp_pts <= 0
            and trail_pts <= 0
            and asset_class in {"crypto", "fx", "indices", "metals", "energy"}
            and entry_price > 0
        ):
            # 0.6% stop, 1.2% target, 0.8% trail — safe defaults on 24/7 instruments.
            sl_pts = entry_price * 0.006
            tp_pts = entry_price * 0.012
            trail_pts = entry_price * 0.008
            trail_act_pts = entry_price * 0.004
            trail_lock_pts = entry_price * 0.002

        # --- Learned exit/risk plan: widen winners, protect giveback, tighten trail ---
        try:
            from bot import discovery
            _ctx_open = self._open_trade if isinstance(self._open_trade, dict) else {}
            _ctx_data = _ctx_open.get("context") if isinstance(_ctx_open.get("context"), dict) else {}
            _setup_label = str((_ctx_data.get("strategy") or {}).get("setup_label") or
                               _ctx_open.get("setup_label") or "")
            _plan = discovery.exit_plan(
                self._user_id, symbol, strategy.strategy_mode, int(strategy.timeframe_seconds),
                account=self._account_type(), setup_label=_setup_label or None,
                hour=datetime.now(timezone.utc).hour,
            )
            if int(_plan.get("n") or 0) >= 8:
                _stop_ref = float(self._model_sl or (entry_price - side * sl_pts if sl_pts > 0 else 0.0))
                _adj = discovery.apply_exit_plan(
                    _plan, side=side, entry=entry_price, stop=_stop_ref, target=None,
                    trail=trail_pts, activate=trail_act_pts, lock=trail_lock_pts,
                )
                trail_pts = float(_adj.get("trail") or 0.0)
                trail_act_pts = float(_adj.get("activate") or 0.0)
                trail_lock_pts = float(_adj.get("lock") or 0.0)
                _tscale = float(_adj.get("target_scale") or 1.0)
                if _tscale > 1.0 and self._account_type() == "sim" and not _ctx_open.get("plan_target_applied"):
                    if side > 0:
                        if tp_pts > 0:
                            tp_pts *= _tscale
                        if self._model_tp and self._model_tp > entry_price:
                            self._model_tp = entry_price + (float(self._model_tp) - entry_price) * _tscale
                    else:
                        if tp_pts > 0:
                            tp_pts *= _tscale
                        if self._model_tp and 0 < self._model_tp < entry_price:
                            self._model_tp = entry_price - (entry_price - float(self._model_tp)) * _tscale
                    if _ctx_open:
                        _ctx_open["plan_target_applied"] = True
                if _ctx_data:
                    _ctx_data["plan"] = {
                        k: _plan.get(k) for k in ("n", "target_scale", "protect", "trail_scale",
                                                  "risk_scale", "risk_action", "reason", "scope")
                    }
                    try:
                        from bot import narrative
                        narrative.attach(
                            _ctx_data, symbol=symbol, side=side, entry=entry_price,
                            stop=_stop_ref, target=self._model_tp, qty=self._state.position_qty,
                            account=self._account_type(),
                            risk_pct=float(self._state.last_risk_percent or 0.0),
                            source=str(_ctx_data.get("source") or "engine"))
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001 - learning must never block position management
            pass

        # --- Activation-based ratcheting trailing stop ---
        trail_push_attempted = False
        if trail_pts > 0 and entry_price > 0:
            if side > 0:
                self._state.high_water_price = max(
                    self._state.high_water_price or self._last_price,
                    self._last_price,
                )
                activation_price = entry_price + trail_act_pts
                if self._state.high_water_price >= activation_price:
                    candidate = self._state.high_water_price - trail_pts
                    lock_price = entry_price + trail_lock_pts
                    if trail_lock_pts > 0 and self._state.high_water_price >= lock_price:
                        candidate = max(candidate, lock_price)
                    if (
                        self._state.trailing_stop_price <= 0
                        or candidate > self._state.trailing_stop_price
                    ):
                        self._state.trailing_stop_price = candidate
                        trail_push_attempted = True
                        await self._push_trailing_stop_to_broker(
                            client,
                            side=+1,
                            new_stop=candidate,
                            entry_price=entry_price,
                        )
            else:
                if self._state.low_water_price <= 0:
                    self._state.low_water_price = self._last_price
                self._state.low_water_price = min(self._state.low_water_price, self._last_price)
                activation_price = entry_price - trail_act_pts
                if self._state.low_water_price <= activation_price:
                    candidate = self._state.low_water_price + trail_pts
                    lock_price = entry_price - trail_lock_pts
                    if trail_lock_pts > 0 and self._state.low_water_price <= lock_price:
                        candidate = min(candidate, lock_price)
                    if (
                        self._state.trailing_stop_price <= 0
                        or candidate < self._state.trailing_stop_price
                    ):
                        self._state.trailing_stop_price = candidate
                        trail_push_attempted = True
                        await self._push_trailing_stop_to_broker(
                            client,
                            side=-1,
                            new_stop=candidate,
                            entry_price=entry_price,
                        )

        # The broker push is debounced (1.5s) and can fail. If it was skipped
        # or failed, retry the SAME trailing level on later ticks until the
        # broker stop actually catches up with the engine trail.
        if (
            trail_pts > 0
            and entry_price > 0
            and self._state.trailing_stop_price > 0
            and not trail_push_attempted
        ):
            pushed = float(self._state.broker_stop_price or 0.0)
            desired = float(self._state.trailing_stop_price)
            min_delta = max(abs(entry_price) * 0.0005, 1e-6)
            lagging = (
                pushed <= 0
                or (desired > pushed + min_delta if side > 0 else desired < pushed - min_delta)
            )
            if lagging:
                await self._push_trailing_stop_to_broker(
                    client,
                    side=side,
                    new_stop=desired,
                    entry_price=entry_price,
                )

        await self._maybe_take_partial(client, signal, side=side, entry_price=entry_price)
        if self._state.position_side == 0:
            return

        should_exit = False
        reason = ""
        if side > 0:
            stop_loss_price = (entry_price - sl_pts) if sl_pts > 0 and entry_price > 0 else None
            take_profit_price = (entry_price + tp_pts) if tp_pts > 0 and entry_price > 0 else None
            if self._model_sl and self._model_sl < entry_price:      # model bracket wins over manual points
                stop_loss_price = self._model_sl
            if self._model_tp and self._model_tp > entry_price:
                take_profit_price = self._model_tp
            if stop_loss_price is not None and self._last_price <= stop_loss_price:
                should_exit = True
                reason = "stop_loss"
            elif (
                trail_pts > 0
                and self._state.trailing_stop_price > 0
                and self._last_price <= self._state.trailing_stop_price
            ):
                should_exit = True
                reason = "trailing_stop"
            elif take_profit_price is not None and self._last_price >= take_profit_price:
                should_exit = True
                reason = "take_profit"
            elif strategy.strategy_mode in TREND_EXIT_MODES and signal.supertrend_direction < 0:
                should_exit = True
                reason = "supertrend_flip"
            elif (
                strategy.strategy_mode in TREND_EXIT_MODES
                and signal.supertrend_line is not None
                and self._last_price <= signal.supertrend_line
            ):
                should_exit = True
                reason = "supertrend_trail"
        else:
            stop_loss_price = (entry_price + sl_pts) if sl_pts > 0 and entry_price > 0 else None
            take_profit_price = (entry_price - tp_pts) if tp_pts > 0 and entry_price > 0 else None
            if self._model_sl and self._model_sl > entry_price:
                stop_loss_price = self._model_sl
            if self._model_tp and 0 < self._model_tp < entry_price:
                take_profit_price = self._model_tp
            if stop_loss_price is not None and self._last_price >= stop_loss_price:
                should_exit = True
                reason = "stop_loss"
            elif (
                trail_pts > 0
                and self._state.trailing_stop_price > 0
                and self._last_price >= self._state.trailing_stop_price
            ):
                should_exit = True
                reason = "trailing_stop"
            elif take_profit_price is not None and self._last_price <= take_profit_price:
                should_exit = True
                reason = "take_profit"
            elif strategy.strategy_mode in TREND_EXIT_MODES and signal.supertrend_direction > 0:
                should_exit = True
                reason = "supertrend_flip"
            elif (
                strategy.strategy_mode in TREND_EXIT_MODES
                and signal.supertrend_line is not None
                and self._last_price >= signal.supertrend_line
            ):
                should_exit = True
                reason = "supertrend_trail"
        if not should_exit:
            max_hold_bars = int(getattr(signal, "max_hold_bars", 0) or 0)
            if max_hold_bars > 0 and self._state.entry_timestamp > 0:
                tf_sec = max(1, int(getattr(strategy, "timeframe_seconds", 0) or 0))
                if time.time() - self._state.entry_timestamp >= max_hold_bars * tf_sec:
                    should_exit = True
                    reason = "time_exit"
        if not should_exit and getattr(signal, "exit_now", False):
            should_exit = True
            reason = "time_exit"
        # Track derived distances for snapshot accuracy on auto-defaults.
        if asset_class in {"crypto", "fx", "indices", "metals", "energy"} and sl_pts > 0:
            # Convert back to 'points' units so /status display is consistent.
            pass

        if not should_exit:
            return
        await self._close_position(client, reason=reason)


class EngineManager:
    def allout_scanner(self, user_id: int):
        """The running AllOut scanner for this user, or None."""
        active = self._engines.get(user_id)
        if active and not active[1].done() and hasattr(active[0], "request_chart_entry"):
            return active[0]
        return None

    def request_entry(self, user_id: int, symbol: str, side: int, risk: float = 0.0, rr: float = 2.0,
                      tf: int = 0, label: str = "") -> str:
        """Queue a one-off entry for the running engine. Returns why not, or "" if queued."""
        from bot.specialists import yahoo_symbol
        scanner = self.allout_scanner(user_id)
        if scanner is not None:      # AllOut: map the symbol (MGC -> XAUUSD ...) and take it on its own markets
            return scanner.request_chart_entry(symbol, side, risk, rr, label=label, tf=tf)
        active = self._engines.get(user_id)
        if not active or active[1].done() or not isinstance(active[0], UserTradingEngine):
            return "Start the engine with /run (or AllOut) first."
        engine = active[0]
        traded = engine._config.strategy.symbol
        if (yahoo_symbol(traded) or traded) != (yahoo_symbol(symbol) or symbol):
            return f"The engine is trading {traded}, not {symbol}. Use /setsymbol first."
        if engine._state.position_side != 0 or getattr(engine, "_manual", None):
            return "A position or request is already open."
        engine._manual = (1 if side > 0 else -1, time.time() + 30)
        engine._manual_label = str(label or "")[:64]
        return ""

    def __init__(self, store: UserConfigStore) -> None:
        self._store = store
        self._engines: dict[int, tuple[Any, asyncio.Task[None]]] = {}
        self._last_paper: dict[int, StatusSnapshot] = {}

    async def start(self, user_id: int, *, confirm_live: bool = False) -> str:
        """Start trading. AllOut fires on the ACTIVE account (demo or live) with no extra prompt.

        confirm_live is kept for older callers; it is not needed and does nothing.
        Returns: already_running | started | paper_started (simulation) | demo_started | live_started
        """
        active = self._engines.get(user_id)
        if active and not active[1].done():
            return "already_running"

        config = self._store.get_user_config(user_id)
        if not config:
            raise RuntimeError("No configuration saved. Use /setcreds first.")
        try:
            from bot.instruments import route_config_symbol
            if route_config_symbol(config, config.broker):
                self._store.save_user_config(user_id, config)
        except Exception:  # noqa: BLE001 - never block starting on routing
            pass
        brain = Brain.for_store(self._store)
        scan = brain.settings(user_id)["allout"]
        if scan.get("on"):
            from bot.allout import AllOutScanner, resolve_execution

            broker = normalize_broker_name(config.broker)
            if broker not in {"crypto_paper", "vest"} and not config.credentials:
                raise RuntimeError("Link a broker first (/setcreds) or select Crypto Paper.")
            plan = resolve_execution(config, scan)
            if broker == "vest" and plan.mode == "sim" and str((config.credentials or {}).get("mode", "auto")).lower() != "dry":
                from bot.vest import VestBrokerClient
                why = VestBrokerClient(config.credentials or {})._why or "no funded account"
                raise RuntimeError(f"Vest: {why}. Nothing will trade.")
            if plan.real and (not plan.account_id or not config.account_spec):
                raise RuntimeError("Pick the account AllOut should trade: /accounts, then choose an account.")
            try:
                scanner = AllOutScanner(user_id, config, brain, scan, plan)
                scanner.config_source = lambda uid=user_id: self._store.get_user_config(uid)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            scanner.running = True
            self._last_paper.pop(user_id, None)
            # Remember that this user was running, including simulation, so a
            # restart can put the bot back on the same account. /stop clears it.
            config.enabled = True
            self._store.save_user_config(user_id, config)
            task = asyncio.create_task(scanner.run(), name=f"allout-{plan.mode}-{user_id}")
            self._engines[user_id] = (scanner, task)
            return {"sim": "paper_started", "demo": "demo_started", "live": "live_started"}[plan.mode]
        self._last_paper.pop(user_id, None)
        if not config.credentials:
            raise RuntimeError("Credentials missing. Use /setcreds.")
        if config.account_id is None or not config.account_spec:
            raise RuntimeError("Trading account not selected. Use /accounts then /setaccount.")

        config.enabled = True
        self._store.save_user_config(user_id, config)

        engine = UserTradingEngine(user_id, config, self._store)
        task = asyncio.create_task(engine.run(), name=f"broker-engine-{user_id}")
        self._engines[user_id] = (engine, task)
        return "started"

    async def resume_running(self, *, attempts: int = 3, delay: float = 5.0) -> list[str]:
        """Start auto trading again for every user who had it running before a restart.

        Saved configs keep the broker and active account, so the bot resumes on
        the same account (demo or live) without asking again. Only /stop (or
        changing credentials or broker) clears the flag.
        """
        log = logging.getLogger("engine")
        try:
            configs = self._store.list_user_configs()
        except Exception as exc:  # noqa: BLE001 - resume must never stop startup
            log.warning("Auto-resume skipped: %s", exc)
            return []
        resumed: list[str] = []
        for user_id, config in configs:
            if not getattr(config, "enabled", False):
                continue
            last_err = ""
            for attempt in range(1, max(1, attempts) + 1):
                try:
                    state = await self.start(user_id, confirm_live=True)
                    log.info("Auto-resume: trading is running again (%s)", state)
                    resumed.append(str(user_id))
                    break
                except Exception as exc:  # noqa: BLE001 - try again on the next attempt
                    last_err = str(exc)
                    if attempt < attempts:
                        log.warning("Auto-resume failed (attempt %d/%d): %s; retrying",
                                    attempt, attempts, last_err)
                        await asyncio.sleep(delay)
            else:
                log.warning("Auto-resume could not start trading: %s. The flag stays set for the next restart.",
                            last_err)
        return resumed

    def running_mode(self, user_id: int) -> str:
        """Execution mode of the running engine: 'sim', 'demo', 'live' or ''."""
        active = self._engines.get(user_id)
        if not active or active[1].done():
            return ""
        return str(getattr(getattr(active[0], "plan", None), "mode", "") or "")

    async def apply_settings_change(self, user_id: int, change: Callable[[], Any]) -> tuple[Any, str]:
        """Turn auto trading off, apply a settings change, then turn it back on.

        A running AllOut scanner is paused (no scans or new entries; open trades
        stay open). A single-strategy engine is stopped and started again; its
        broker position is adopted back. Nothing is started when the bot was off.
        Returns (change_result, restart_error); restart_error is '' when clean.
        """
        active = self._engines.get(user_id)
        engine = active[0] if active and not active[1].done() else None
        paused = False
        stopped_engine = False
        if engine is not None:
            pause = getattr(engine, "pause_for_settings", None)
            if callable(pause):
                await pause()
                paused = True
            else:
                task = active[1]
                engine.request_stop()
                try:
                    await task
                finally:
                    if getattr(getattr(engine, "snapshot", None), "allout", False):
                        self._last_paper[user_id] = engine.snapshot
                    self._engines.pop(user_id, None)
                stopped_engine = True
        result: Any = None
        change_error: BaseException | None = None
        try:
            # Run sync changes off the event loop so slow plan fitting never
            # freezes Telegram replies. Async callbacks still await normally.
            result = await asyncio.to_thread(change)
            if inspect.isawaitable(result):
                result = await result
        except BaseException as exc:  # turn the bot back on even if the change failed
            change_error = exc
        if paused:
            engine.resume_after_settings()
        restart_error = ""
        if stopped_engine:
            try:
                await self.start(user_id, confirm_live=True)
            except Exception as exc:  # noqa: BLE001 - report so the caller can show it
                restart_error = str(exc)
                config = self._store.get_user_config(user_id)
                if config:
                    config.enabled = False
                    self._store.save_user_config(user_id, config)
        if change_error is not None:
            raise change_error
        return result, restart_error

    async def restart(self, user_id: int) -> tuple[str, bool]:
        """Restart a running engine so it uses the saved config.

        Used after the user picks another account (or fresh credentials) while
        trading is on. The saved 'trading is on' flag stays set so a later
        restart resumes on the newly selected account. Returns (state, old_open):
        `old_open` is True when a position from the old engine could not be
        verified closed.
        """
        active = self._engines.get(user_id)
        if not active or active[1].done():
            self._engines.pop(user_id, None)
            return "not_running", False
        engine, task = active
        engine.request_stop()
        try:
            await task
        finally:
            if engine.snapshot.allout:
                self._last_paper[user_id] = engine.snapshot
            self._engines.pop(user_id, None)
        old_open = getattr(engine, "orphan", None) is not None
        try:
            state = await self.start(user_id, confirm_live=True)
        except Exception:
            config = self._store.get_user_config(user_id)
            if config:
                config.enabled = False
                self._store.save_user_config(user_id, config)
            raise
        return state, old_open

    async def stop(self, user_id: int) -> str:
        active = self._engines.get(user_id)
        config = self._store.get_user_config(user_id)
        if config:
            config.enabled = False
            self._store.save_user_config(user_id, config)

        if not active:
            return "not_running"

        engine, task = active
        engine.request_stop()
        try:
            await task
        finally:
            if engine.snapshot.allout:
                self._last_paper[user_id] = engine.snapshot
            self._engines.pop(user_id, None)
        # A real AllOut position that could not be verified closed must never be reported as a clean stop.
        return "stopped_open" if getattr(engine, "orphan", None) is not None else "stopped"

    def status(self, user_id: int) -> StatusSnapshot:
        active = self._engines.get(user_id)
        if not active:
            if user_id in self._last_paper:
                return self._last_paper[user_id]
            config = self._store.get_user_config(user_id)
            if config:
                return StatusSnapshot(running=False, symbol=config.strategy.symbol)
            return StatusSnapshot(running=False)
        snap = active[0].snapshot
        if active[1].done():
            snap.running = False
        return snap

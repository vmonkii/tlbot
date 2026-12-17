from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import time
from datetime import datetime, timezone
from statistics import pstdev
from zoneinfo import ZoneInfo

from bot.indicators import (
    atr_from_closes,
    bollinger_bands,
    donchian_channels,
    ema,
    find_swing_high,
    find_swing_low,
    structure_stop,
    is_bearish_engulfing,
    is_bullish_engulfing,
    macd,
    rolling_vwap,
    rsi,
    sma,
    supertrend_from_closes,
)
from bot.models import StrategySettings

RSI_PERIOD = 14
RAPID_FLIP_MIN_BARS = 12
RSI_BULL_THRESHOLD = 55.0
RSI_BEAR_THRESHOLD = 45.0
BREAKOUT_LOOKBACK = 20

# Code of Honor winners from research.py (11,139 variants, 116 datasets, net of
# fees, train/test validated). All share: NY killzone 06:00-09:00 MST
# (13:00-16:00 UTC), HTF POI + LTF sweep + D-flip, stop beyond the swept leg,
# 3R target, max 2 trades/day, daily loss/target, loss-streak pause.
COH_MODE_PARAMS: dict[str, dict[str, float | int | str]] = {
    "ronin_fvg_reclaim": {"setup": "fvg_reclaim", "swing_n": 5, "htf_n": 100, "buf": 0.5, "rr": 3.0, "trend": 100},
    "ronin_range_choch": {"setup": "range_choch", "swing_n": 8, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_fast": {"setup": "range_choch", "swing_n": 5, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_slow": {"setup": "range_choch", "swing_n": 13, "htf_n": 50, "buf": 0.5, "rr": 3.0, "trend": 50},
    "ronin_range_choch_tight": {"setup": "range_choch", "swing_n": 5, "htf_n": 50, "buf": 0.0, "rr": 3.0, "trend": 50},
}


def _recent_fvg_zone(prices: list[float], lookback: int, atr: float, want: str = "bull") -> tuple[str, float, float] | None:
    """Close-only FVG proxy: a fast 2-bar impulse leaves a gap zone; price back inside it."""
    n = len(prices)
    cur = prices[-1]
    start = max(3, n - lookback)
    for k in range(n - 2, start - 1, -1):
        if want == "bull":
            up = prices[k] - prices[k - 2]
            if up > 0.5 * atr:
                lo, hi = prices[k - 2], prices[k]
                if lo <= cur <= hi:
                    return "bull", lo, hi
        else:
            down = prices[k - 2] - prices[k]
            if down > 0.5 * atr:
                lo, hi = prices[k], prices[k - 2]
                if lo <= cur <= hi:
                    return "bear", lo, hi
    return None


def _coh_close_signal(mode: str, prices: list[float], atr_value: float | None) -> tuple[int, float, float, str] | None:
    """Code of Honor signal on the close stream the live bot receives.

    Returns (side, stop_price, target_price, note) or None. Missing any leg = no trade.
    """
    params = COH_MODE_PARAMS[mode]
    setup = str(params["setup"]); swing_n = int(params["swing_n"]); htf_n = int(params["htf_n"])
    buf = float(params["buf"]); rr = float(params["rr"]); trend_n = int(params["trend"])
    need = max(swing_n + 4, htf_n + 3, trend_n + 3)
    if len(prices) < need:
        return None
    c = prices[-1]; prev = prices[-2]
    atr = float(atr_value) if atr_value and atr_value > 0 else c * 0.0005
    trend_ema = ema(prices, trend_n)
    sw_hist = prices[-(swing_n + 3):-2]
    sw_lo = min(sw_hist); sw_hi = max(sw_hist)
    leg_lo = min(prices[-2:]); leg_hi = max(prices[-2:])
    htf_hist = prices[-(htf_n + 1):-1]
    htf_lo = min(htf_hist); htf_hi = max(htf_hist)
    rng = max(htf_hi - htf_lo, 1e-12)
    uptrend = c > trend_ema
    downtrend = c < trend_ema
    # Close-only sweep + reclaim of the prior swing (wick approximation).
    sweep_low = prev <= sw_lo and c > sw_lo
    sweep_high = prev >= sw_hi and c < sw_hi
    dflip_up = c > max(prices[-4:-1])
    dflip_dn = c < min(prices[-4:-1])
    if setup == "fvg_reclaim":
        long_sig = (sweep_low and c > prev and uptrend
                    and _recent_fvg_zone(prices, htf_n, atr, "bull") is not None)
        short_sig = (sweep_high and c < prev and downtrend
                     and _recent_fvg_zone(prices, htf_n, atr, "bear") is not None)
    else:
        poi_long = leg_lo <= htf_lo + 0.30 * rng
        poi_short = leg_hi >= htf_hi - 0.30 * rng
        long_sig = poi_long and sweep_low and dflip_up and uptrend
        short_sig = poi_short and sweep_high and dflip_dn and downtrend
    if long_sig and not short_sig:
        stop_buf = max(buf, 0.05)  # SL must sit beyond the swept leg, never on it
        stop = leg_lo - stop_buf * atr
        risk = c - stop
        if risk <= 0:
            return None
        return 1, stop, c + rr * risk, f"Code of Honor long ({setup} {swing_n}/{htf_n})"
    if short_sig and not long_sig:
        stop_buf = max(buf, 0.05)
        stop = leg_hi + stop_buf * atr
        risk = stop - c
        if risk <= 0:
            return None
        return -1, stop, c - rr * risk, f"Code of Honor short ({setup} {swing_n}/{htf_n})"
    return None


@dataclass
class StrategySignal:
    entry_signal: int = 0
    supertrend_line: float | None = None
    supertrend_direction: int = 0
    sma_value: float | None = None
    quality_score: float = 0.0
    estimated_stop_price: float | None = None
    ema_fast_value: float | None = None
    ema_slow_value: float | None = None
    timeframe_bucket: int | None = None
    note: str = ""
    atr: float | None = None
    target_price: float | None = None


class ScalpStrategy:
    def __init__(self, settings: StrategySettings) -> None:
        self._settings = settings
        self._prices: deque[float] = deque(maxlen=self._required_history(settings))
        self._current_bucket: int | None = None
        self._opening_range: tuple[object, float, float, int] | None = None
        # Tick-rule order-flow proxy: +1 per up-tick, -1 per down-tick, summed per bar.
        self._last_tick_price: float | None = None
        self._cur_delta: int = 0
        self._delta_hist: deque[int] = deque(maxlen=self._prices.maxlen)

    @staticmethod
    def _required_history(settings: StrategySettings) -> int:
        return max(
            600,
            settings.sma_period * 5,
            settings.supertrend_atr_period * 20,
            max(settings.ema_fast_period, settings.ema_slow_period) * 30,
            RSI_PERIOD + 1,
            BREAKOUT_LOOKBACK + 1,
            getattr(settings, "swing_lookback", 20) * 3 + 5,
            getattr(settings, "bollinger_period", 20) * 4,
            getattr(settings, "macd_slow", 26) + getattr(settings, "macd_signal", 9) + 5,
            getattr(settings, "donchian_period", 20) + 5,
            getattr(settings, "vwap_period", 30) + 5,
            int(getattr(settings, "profile_lookback", 300)) + 5,
            int(getattr(settings, "delta_lookback", 20)) * 3 + 5,
        )

    def _mode_minimum(self, mode: str) -> int:
        """Bars a single mode needs before it can be judged.

        The scanner used to wait for the deepest indicator of ANY mode it was
        asked about, so a light always-in mode sat idle for 100+ bars. Each
        mode now arms on its own requirement.
        """
        st = self._settings
        coh = COH_MODE_PARAMS.get(mode)
        if coh is not None:
            return max(
                int(coh["swing_n"]) + 4,
                int(coh["htf_n"]) + 3,
                int(coh["trend"]) + 3,
                int(st.supertrend_atr_period) + 2,
                RSI_PERIOD + 1,
                int(st.ema_fast_period) + 1,
                int(st.ema_slow_period) + 1,
            )
        if mode == "rapid_trend_flip":
            return max(
                RAPID_FLIP_MIN_BARS,
                int(st.ema_slow_period) + 2,
                int(st.supertrend_atr_period) + 2,
                int(st.ema_fast_period) + 2,
            )
        if mode == "rapid_fire_sar":
            return max(int(getattr(st, "rapid_bars", 4)) + 4, 8)
        if mode == "rapid_fire_pullback":
            # Trend filter is SMA-based, so this one still needs the full SMA.
            return self._legacy_minimum()
        return self._legacy_minimum()

    def _legacy_minimum(self) -> int:
        return max(
            self._settings.sma_period,
            self._settings.supertrend_atr_period + 2,
            self._settings.ema_fast_period + 1,
            self._settings.ema_slow_period + 1,
            RSI_PERIOD + 1,
            BREAKOUT_LOOKBACK + 1,
            getattr(self._settings, "swing_lookback", 20) + 2,
            getattr(self._settings, "bollinger_period", 20) + 1,
            getattr(self._settings, "macd_slow", 26) + getattr(self._settings, "macd_signal", 9) + 2,
            getattr(self._settings, "donchian_period", 20) + 2,
            getattr(self._settings, "vwap_period", 30) + 2,
        )

    def seed(self, closes: list[float]) -> int:
        """Preload bar history (oldest first) so the first signal does not wait
        for the sampler to accumulate it. Returns how many bars were accepted."""
        added = 0
        for close in closes:
            try:
                value = float(close)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            self._prices.append(value)
            added += 1
        return added

    def bars_ready(self) -> int:
        return len(self._prices)

    @staticmethod
    def _last_non_zero(values: list[int]) -> int:
        for value in reversed(values):
            if value != 0:
                return value
        return 0

    @staticmethod
    def _clamp(value: float, minimum: float, maximum: float) -> float:
        return max(minimum, min(maximum, value))

    @staticmethod
    def _safe_timeframe_seconds(raw_value: int) -> int:
        return max(1, min(86400, int(raw_value)))

    def _timeframe_bucket_for(self, event_timestamp: float) -> int:
        timeframe = self._safe_timeframe_seconds(self._settings.timeframe_seconds)
        return int(event_timestamp // timeframe)

    def _quality_score(
        self,
        *,
        current_price: float,
        sma_value: float | None,
        supertrend_line: float | None,
        current_direction: int,
        previous_direction: int,
        atr_value: float | None,
    ) -> float:
        if atr_value is None or atr_value <= 0:
            return 0.5
        if sma_value is None:
            # Light modes arm before the long SMA exists: score on the
            # Supertrend/ATR structure alone rather than refusing to score.
            sma_value = current_price

        regime_distance = abs(current_price - sma_value) / atr_value
        trend_distance_score = self._clamp(regime_distance / 2.0, 0.0, 1.0)

        trail_gap_score = 0.0
        if supertrend_line is not None:
            trail_gap = abs(current_price - supertrend_line) / atr_value
            trail_gap_score = self._clamp(trail_gap / 1.5, 0.0, 1.0)

        direction_alignment = 0.0
        if (current_direction > 0 and current_price > sma_value) or (
            current_direction < 0 and current_price < sma_value
        ):
            direction_alignment = 1.0

        flip_bonus = (
            1.0
            if previous_direction != 0 and current_direction != previous_direction
            else 0.6
        )

        score = (
            0.35 * trend_distance_score
            + 0.35 * trail_gap_score
            + 0.20 * flip_bonus
            + 0.10 * direction_alignment
        )
        return self._clamp(score, 0.0, 1.0)

    @staticmethod
    def _volume_profile(
        prices: list[float], bins: int = 24
    ) -> tuple[float, float, float] | None:
        """Time-at-price profile (no volume feed -> time is the weight).

        Returns (POC, VAL, VAH) with a 70% value area, or None if flat.
        """
        low, high = min(prices), max(prices)
        if high <= low:
            return None
        width = (high - low) / bins
        counts = [0] * bins
        for px in prices:
            counts[min(bins - 1, int((px - low) / width))] += 1
        poc_i = max(range(bins), key=lambda i: counts[i])
        target = 0.7 * sum(counts)
        acc = counts[poc_i]
        lo_i = hi_i = poc_i
        while acc < target and (lo_i > 0 or hi_i < bins - 1):
            up = counts[hi_i + 1] if hi_i < bins - 1 else -1
            dn = counts[lo_i - 1] if lo_i > 0 else -1
            if up >= dn:
                hi_i += 1
                acc += counts[hi_i]
            else:
                lo_i -= 1
                acc += counts[lo_i]
        return low + (poc_i + 0.5) * width, low + lo_i * width, low + (hi_i + 1) * width

    @staticmethod
    def _level_rejection(
        prices: list[float], level: float, tol: float, side: str
    ) -> float | None:
        """Price probed a level and is turning away. Returns a structural stop or None.

        side="short": level is resistance (call wall / IV upper).
        side="long":  level is support (put wall / IV lower).
        """
        if level <= 0 or len(prices) < 8:
            return None
        recent = prices[-6:]
        cur, prev = prices[-1], prices[-2]
        if side == "short":
            probed = max(recent) >= level - tol
            held = max(recent) <= level + 2 * tol
            turning = cur < prev and level - 8 * tol <= cur <= level - 0.25 * tol
            return max(recent) + tol if (probed and held and turning) else None
        probed = min(recent) <= level + tol
        held = min(recent) >= level - 2 * tol
        turning = cur > prev and level + 0.25 * tol <= cur <= level + 8 * tol
        return min(recent) - tol if (probed and held and turning) else None

    def _aligned_deltas(self, prices: list[float]) -> tuple[list[float], list[int]]:
        deltas = list(self._delta_hist) + [self._cur_delta]
        n = min(len(deltas), len(prices))
        return prices[-n:], deltas[-n:]

    def update_settings(self, settings: StrategySettings) -> None:
        if (settings.symbol, settings.timeframe_seconds) != (self._settings.symbol, self._settings.timeframe_seconds):
            self.__init__(settings)
            return
        required_history = self._required_history(settings)
        if required_history > self._prices.maxlen:
            self._prices = deque(self._prices, maxlen=required_history)
            self._delta_hist = deque(self._delta_hist, maxlen=required_history)
        self._settings = settings

    def _orb_range(self, price: float, ts: float) -> tuple[float, float] | None:
        st = self._settings
        custom = int(st.orb_start_utc_min)
        index_session = custom < 0 and st.asset_class in {"futures", "indices"}
        tz = ZoneInfo("America/New_York") if index_session else timezone.utc
        clock = datetime.fromtimestamp(ts, tz)
        if index_session and clock.weekday() >= 5:
            return None
        minute = clock.hour * 60 + clock.minute
        start = min(1439, custom) if custom >= 0 else (570 if index_session else 0)
        end = min(1440, start + max(1, int(st.orb_range_min)))
        if self._opening_range and self._opening_range[0] != clock.date():
            self._opening_range = None
        if start <= minute < end:
            if self._opening_range:
                day, lo, hi, count = self._opening_range
                self._opening_range = day, min(lo, price), max(hi, price), count + 1
            else:
                # First bar inside the opening window starts the range (works for
                # any bar size, not only bars landing on the first minute).
                self._opening_range = clock.date(), price, price, 1
        elif minute >= end and self._opening_range:
            _, lo, hi, count = self._opening_range
            if count >= 3 and hi > lo:
                return lo, hi
        return None

    def update_price(self, price: float, *, event_timestamp: float | None = None) -> StrategySignal:
        mode = self._settings.strategy_mode
        return self.update_modes(price, (mode,), event_timestamp=event_timestamp)[mode]

    def update_modes(self, price: float, modes: tuple[str, ...], *,
                     event_timestamp: float | None = None,
                     once_per_bucket: bool = False) -> dict[str, StrategySignal]:
        now = event_timestamp if event_timestamp is not None else time.time()
        bucket = self._timeframe_bucket_for(now)
        new_bucket = bucket != self._current_bucket
        if not math.isfinite(price) or price <= 0 or (self._current_bucket is not None and bucket < self._current_bucket):
            return {m: StrategySignal() for m in modes}
        if self._current_bucket is None:
            self._current_bucket = bucket
            self._prices.append(float(price))
        elif bucket != self._current_bucket:
            self._current_bucket = bucket
            self._delta_hist.append(self._cur_delta)
            self._cur_delta = 0
            self._prices.append(float(price))
        else:
            self._prices[-1] = float(price)
        tick_px = float(price)
        if self._last_tick_price is not None:
            if tick_px > self._last_tick_price:
                self._cur_delta += 1
            elif tick_px < self._last_tick_price:
                self._cur_delta -= 1
        self._last_tick_price = tick_px
        orb = self._orb_range(tick_px, now) if "orb_ma_trend" in modes else None
        if once_per_bucket and not new_bucket:
            return {}

        warm_modes = tuple(m for m in modes if len(self._prices) >= self._mode_minimum(m))
        if not warm_modes:
            return {m: StrategySignal(timeframe_bucket=bucket) for m in modes}
        # Only the modes that are actually warm drive the indicator set; the rest
        # come back as "still arming" instead of holding the warm ones hostage.
        required = max(self._mode_minimum(m) for m in warm_modes)
        # The shared indicator block below always needs these bars, even when
        # only a light mode (rapid_fire_sar) is warm.
        required = max(
            required,
            self._settings.supertrend_atr_period + 1,
            RSI_PERIOD + 1,
            self._settings.ema_fast_period + 1,
            self._settings.ema_slow_period + 1,
        )
        if len(self._prices) < required:
            return {m: StrategySignal(timeframe_bucket=bucket) for m in modes}

        prices = list(self._prices)
        supertrend_lines, directions = supertrend_from_closes(
            prices,
            self._settings.supertrend_atr_period,
            self._settings.supertrend_multiplier,
            use_wilder=self._settings.supertrend_use_wilder,
        )
        atr_values = atr_from_closes(
            prices,
            self._settings.supertrend_atr_period,
            use_wilder=self._settings.supertrend_use_wilder,
        )
        current_line = supertrend_lines[-1]
        current_direction = directions[-1]
        previous_direction = self._last_non_zero(directions[:-1])
        sma_value = sma(prices, self._settings.sma_period) if len(prices) >= self._settings.sma_period else None
        ema_fast_value = ema(prices, self._settings.ema_fast_period)
        ema_slow_value = ema(prices, self._settings.ema_slow_period)
        previous_ema_fast_value = ema(prices[:-1], self._settings.ema_fast_period)
        previous_ema_slow_value = ema(prices[:-1], self._settings.ema_slow_period)
        current_price = prices[-1]
        previous_price = prices[-2]
        rsi_value = rsi(prices, RSI_PERIOD)
        breakout_reference = prices[-(BREAKOUT_LOOKBACK + 1) : -1]
        recent_high = max(breakout_reference)
        recent_low = min(breakout_reference)
        atr_value = atr_values[-1] if atr_values[-1] is not None else None
        quality_score = self._quality_score(
            current_price=current_price,
            sma_value=sma_value,
            supertrend_line=current_line,
            current_direction=current_direction,
            previous_direction=previous_direction,
            atr_value=atr_value,
        )

        if current_line is None:
            waiting = StrategySignal(
                supertrend_line=current_line,
                supertrend_direction=current_direction,
                sma_value=sma_value,
                quality_score=quality_score,
                estimated_stop_price=current_line,
                ema_fast_value=ema_fast_value,
                ema_slow_value=ema_slow_value,
                timeframe_bucket=bucket,
            )
            return {m: waiting for m in modes}

        bullish_cross = (
            previous_ema_fast_value <= previous_ema_slow_value
            and ema_fast_value > ema_slow_value
        )
        bearish_cross = (
            previous_ema_fast_value >= previous_ema_slow_value
            and ema_fast_value < ema_slow_value
        )
        results: dict[str, StrategySignal] = {}
        for mode in modes:
            if mode not in warm_modes:
                results[mode] = StrategySignal(
                    supertrend_line=current_line,
                    supertrend_direction=current_direction,
                    sma_value=sma_value,
                    quality_score=quality_score,
                    ema_fast_value=ema_fast_value,
                    ema_slow_value=ema_slow_value,
                    timeframe_bucket=bucket,
                    atr=atr_value,
                    note=f"arming ({len(self._prices)}/{self._mode_minimum(mode)})",
                )
                continue
            entry_signal = 0
            note = ""
            # Stop reference defaults to supertrend line; advanced setups override it
            # so risk sizing aligns with their structural invalidation level.
            stop_reference: float | None = current_line
            quality_override: float | None = None
            target: float | None = None


            if mode in COH_MODE_PARAMS:
                # Code of Honor winners from the 11,139-variant research:
                # NY kill hours 6-9 AM MST (13:00-16:00 UTC), HTF POI + LTF
                # sweep + D-flip, stop beyond the swept leg, 3R target.
                clock = datetime.fromtimestamp(now, ZoneInfo("America/Phoenix"))
                if 6 <= clock.hour < 9:
                    coh_sig = _coh_close_signal(mode, prices, atr_value)
                    if coh_sig is not None:
                        entry_signal, stop_reference, target, note = coh_sig

            if mode == "supertrend_flip_sma_filter":
                if current_direction > 0 and current_price > sma_value and previous_direction < 0:
                    entry_signal = 1
                elif current_direction < 0 and current_price < sma_value and previous_direction > 0:
                    entry_signal = -1

            elif mode == "ema_rsi_momentum":
                if bullish_cross and current_price > sma_value and rsi_value >= RSI_BULL_THRESHOLD:
                    entry_signal = 1
                elif bearish_cross and current_price < sma_value and rsi_value <= RSI_BEAR_THRESHOLD:
                    entry_signal = -1

            elif mode == "ema_retest_continuation":
                bullish_retest = (
                    ema_fast_value > ema_slow_value
                    and previous_price <= ema_fast_value
                    and current_price > ema_fast_value
                )
                bearish_retest = (
                    ema_fast_value < ema_slow_value
                    and previous_price >= ema_fast_value
                    and current_price < ema_fast_value
                )
                if bullish_retest and current_price > sma_value:
                    entry_signal = 1
                elif bearish_retest and current_price < sma_value:
                    entry_signal = -1

            elif mode == "breakout_sma_momentum":
                if (
                    current_price > recent_high
                    and current_price > sma_value
                    and ema_fast_value > ema_slow_value
                ):
                    entry_signal = 1
                elif (
                    current_price < recent_low
                    and current_price < sma_value
                    and ema_fast_value < ema_slow_value
                ):
                    entry_signal = -1

            elif mode == "liquidity_sweep_reversal":
                # SMC: Look for a sweep of recent swing high/low followed by an
                # immediate reclaim back inside the prior range. This is the
                # 'stop hunt + reversal' pattern.
                lookback = max(8, int(getattr(self._settings, "swing_lookback", 20)))
                swing_high = find_swing_high(prices, lookback)
                swing_low = find_swing_low(prices, lookback)
                atr_buf = atr_value or (current_price * 0.0005)
                if swing_high is not None and swing_low is not None:
                    bull_sweep = (
                        previous_price > swing_low  # was inside range
                        and min(prices[-3:]) <= swing_low  # swept the low
                        and current_price > swing_low  # reclaimed
                        and rsi_value > 35  # not in capitulation
                    )
                    bear_sweep = (
                        previous_price < swing_high
                        and max(prices[-3:]) >= swing_high
                        and current_price < swing_high
                        and rsi_value < 65
                    )
                    if bull_sweep:
                        entry_signal = 1
                        stop_reference = min(prices[-3:]) - atr_buf * 0.25
                        note = f"sweep-low @ {swing_low:.5f} reclaimed"
                    elif bear_sweep:
                        entry_signal = -1
                        stop_reference = max(prices[-3:]) + atr_buf * 0.25
                        note = f"sweep-high @ {swing_high:.5f} reclaimed"

            elif mode == "order_block_reversal":
                # SMC order block continuation: price returns to the origin of
                # the last impulse (demand/supply zone) and rejects with trend.
                atr_buf = atr_value or (current_price * 0.0005)
                lookback = max(8, int(getattr(self._settings, "swing_lookback", 20)))
                swing_high = find_swing_high(prices, lookback)
                swing_low = find_swing_low(prices, lookback)
                bullish_ob = (
                    ema_fast_value > ema_slow_value
                    and current_price > sma_value
                    and previous_price <= ema_slow_value + atr_buf * 0.35
                    and current_price > ema_slow_value
                    and current_price > previous_price
                )
                bearish_ob = (
                    ema_fast_value < ema_slow_value
                    and current_price < sma_value
                    and previous_price >= ema_slow_value - atr_buf * 0.35
                    and current_price < ema_slow_value
                    and current_price < previous_price
                )
                if bullish_ob:
                    entry_signal = 1
                    stop_reference = min(previous_price, ema_slow_value) - atr_buf * 0.5
                    target = swing_high if swing_high and swing_high > current_price else current_price + atr_buf * 3.0
                    note = "OB long: demand retest in uptrend"
                elif bearish_ob:
                    entry_signal = -1
                    stop_reference = max(previous_price, ema_slow_value) + atr_buf * 0.5
                    target = swing_low if swing_low and swing_low < current_price else current_price - atr_buf * 3.0
                    note = "OB short: supply retest in downtrend"

            elif mode == "ronin_trinity":
                # Code of Honor - Perfect Trinity: HTF POI + LTF liquidity sweep
                # + D-flip (shift in order flow). NY kill hours 6-9 AM MST
                # (America/Phoenix, no DST) = 13:00-16:00 UTC. Missing any leg = no trade.
                st = self._settings
                clock = datetime.fromtimestamp(now, ZoneInfo("America/Phoenix"))
                in_killzone = 6 <= clock.hour < 9
                if not in_killzone:
                    entry_signal = 0
                else:
                    htf_zone = float(getattr(st, "htf_zone", 0.0) or 0.0)
                    gex_call = float(getattr(st, "gex_call_wall", 0.0) or 0.0)
                    gex_put = float(getattr(st, "gex_put_wall", 0.0) or 0.0)
                    iv_hi = float(getattr(st, "iv_upper", 0.0) or 0.0)
                    iv_lo = float(getattr(st, "iv_lower", 0.0) or 0.0)
                    lookback = max(8, int(getattr(st, "swing_lookback", 20)))
                    swing_high = find_swing_high(prices, lookback)
                    swing_low = find_swing_low(prices, lookback)
                    atr_buf = atr_value or (current_price * 0.0005)
                    poi_levels = [lvl for lvl in (htf_zone, gex_call, gex_put, iv_hi, iv_lo) if lvl > 0]
                    if not poi_levels and swing_high is not None and swing_low is not None:
                        # No marked levels: use the HTF swing liquidity pools as POIs.
                        poi_levels = [swing_high, swing_low]
                    if not poi_levels or swing_high is None or swing_low is None:
                        entry_signal = 0
                    else:
                        tol = max(current_price * float(getattr(st, "level_tolerance_pct", 0.05)) / 100.0,
                                  atr_buf * 0.5, 1e-9)
                        near_poi = any(abs(current_price - lvl) <= tol * 3 for lvl in poi_levels)
                        if not near_poi:
                            entry_signal = 0
                        else:
                            swept_bar_low = min(prices[-3:])
                            swept_bar_high = max(prices[-3:])
                            bar_mid = (swept_bar_high + swept_bar_low) / 2.0
                            bull_flip = current_direction > 0 or (
                                ema_fast_value > ema_slow_value and current_price > previous_price)
                            bear_flip = current_direction < 0 or (
                                ema_fast_value < ema_slow_value and current_price < previous_price)
                            bull_sweep = (
                                previous_price > swing_low
                                and swept_bar_low <= swing_low
                                and current_price > bar_mid
                                and bull_flip
                            )
                            bear_sweep = (
                                previous_price < swing_high
                                and swept_bar_high >= swing_high
                                and current_price < bar_mid
                                and bear_flip
                            )
                            if bull_sweep:
                                stop_reference = swept_bar_low - atr_buf * 0.25
                                target = swing_high if swing_high > current_price else current_price + atr_buf * 3.0
                                risk = current_price - stop_reference
                                reward = target - current_price
                                if risk > 0 and (reward / risk) >= 1.0:
                                    entry_signal = 1
                                    note = f"Trinity long: swept low {swing_low:.5f}, reclaimed mid {bar_mid:.5f}"
                            elif bear_sweep:
                                stop_reference = swept_bar_high + atr_buf * 0.25
                                target = swing_low if swing_low < current_price else current_price - atr_buf * 3.0
                                risk = stop_reference - current_price
                                reward = current_price - target
                                if risk > 0 and (reward / risk) >= 1.0:
                                    entry_signal = -1
                                    note = f"Trinity short: swept high {swing_high:.5f}, reclaimed mid {bar_mid:.5f}"

            elif mode == "bollinger_mean_revert":
                bb_period = max(10, int(getattr(self._settings, "bollinger_period", 20)))
                bb_std = float(getattr(self._settings, "bollinger_std", 2.0))
                lower, mid, upper = bollinger_bands(prices, bb_period, bb_std)
                if previous_price < lower and current_price > lower and rsi_value < 40:
                    entry_signal = 1
                    stop_reference = lower - (upper - lower) * 0.1
                    note = f"BB-revert long: closed back above lower {lower:.5f}"
                elif previous_price > upper and current_price < upper and rsi_value > 60:
                    entry_signal = -1
                    stop_reference = upper + (upper - lower) * 0.1
                    note = f"BB-revert short: closed back below upper {upper:.5f}"

            elif mode == "macd_trend_pullback":
                macd_value, signal_value, hist = macd(
                    prices,
                    int(getattr(self._settings, "macd_fast", 12)),
                    int(getattr(self._settings, "macd_slow", 26)),
                    int(getattr(self._settings, "macd_signal", 9)),
                )
                try:
                    prev_macd, prev_signal, _ = macd(
                        prices[:-1],
                        int(getattr(self._settings, "macd_fast", 12)),
                        int(getattr(self._settings, "macd_slow", 26)),
                        int(getattr(self._settings, "macd_signal", 9)),
                    )
                except ValueError:
                    prev_macd, prev_signal = macd_value, signal_value
                bullish_cross_macd = prev_macd <= prev_signal and macd_value > signal_value
                bearish_cross_macd = prev_macd >= prev_signal and macd_value < signal_value
                if bullish_cross_macd and current_price > sma_value:
                    entry_signal = 1
                    note = f"MACD bullish cross hist={hist:.5f}"
                elif bearish_cross_macd and current_price < sma_value:
                    entry_signal = -1
                    note = f"MACD bearish cross hist={hist:.5f}"

            elif mode == "donchian_breakout":
                don_period = max(10, int(getattr(self._settings, "donchian_period", 20)))
                d_low, d_mid, d_high = donchian_channels(prices, don_period)
                if current_price > d_high and ema_fast_value > ema_slow_value:
                    entry_signal = 1
                    stop_reference = d_mid
                    note = f"Donchian break {d_high:.5f}"
                elif current_price < d_low and ema_fast_value < ema_slow_value:
                    entry_signal = -1
                    stop_reference = d_mid
                    note = f"Donchian break {d_low:.5f}"

            elif mode == "vwap_reversion":
                vwap_period = max(10, int(getattr(self._settings, "vwap_period", 30)))
                vwap_value = rolling_vwap(prices, vwap_period)
                atr_buf = atr_value or (current_price * 0.0005)
                stretch = (current_price - vwap_value) / max(atr_buf, 1e-9)
                if stretch < -1.5 and current_price > previous_price:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 1.5
                    note = f"VWAP stretch={stretch:.2f}σ"
                elif stretch > 1.5 and current_price < previous_price:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 1.5
                    note = f"VWAP stretch={stretch:.2f}σ"

            elif mode == "engulfing_reversal":
                atr_buf = atr_value or (current_price * 0.0005)
                if is_bullish_engulfing(prices) and rsi_value < 45:
                    entry_signal = 1
                    stop_reference = min(prices[-3:]) - atr_buf * 0.25
                    note = "Bullish engulfing"
                elif is_bearish_engulfing(prices) and rsi_value > 55:
                    entry_signal = -1
                    stop_reference = max(prices[-3:]) + atr_buf * 0.25
                    note = "Bearish engulfing"

            # ================================================================
            # HIGH-WIN-RATE MEAN-REVERSION FAMILY
            # Public claims for these (Connors/Alvarez RSI(2), Cumulative RSI,
            # Double-7s, Williams %R pullbacks, 3-down-bars) are 65%+ win rate
            # on trend-filtered pullbacks. They trade WITH the SMA trend filter
            # and fade short-term exhaustion. Win rate is only half the story:
            # these tend to have small winners / large losers, so keep the
            # stop reasonably wide and judge by expectancy, not win rate.
            # ================================================================
            elif mode == "rsi2_reversion":
                rsi2 = rsi(prices, 2)
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and rsi2 < 10.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"RSI(2)={rsi2:.1f} oversold in uptrend"
                elif current_price < sma_value and rsi2 > 90.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"RSI(2)={rsi2:.1f} overbought in downtrend"

            elif mode == "cum_rsi2_reversion":
                rsi2_now = rsi(prices, 2)
                rsi2_prev = rsi(prices[:-1], 2)
                cum_rsi = rsi2_now + rsi2_prev
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and cum_rsi < 35.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"CumRSI(2)={cum_rsi:.1f} <35 in uptrend"
                elif current_price < sma_value and cum_rsi > 165.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"CumRSI(2)={cum_rsi:.1f} >165 in downtrend"

            elif mode == "double_seven_reversion":
                # Compare with the six PRIOR closes: including the current bar
                # in the window made the test trivially true.
                prior6 = prices[-7:-1]
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and current_price < min(prior6):
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = "Double-7: 7-bar closing low in uptrend"
                elif current_price < sma_value and current_price > max(prior6):
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = "Double-7: 7-bar closing high in downtrend"

            elif mode == "williams_r_reversion":
                wr_period = 14
                wr_window = prices[-wr_period:]
                prev_wr_window = prices[-(wr_period + 1):-1]
                hi, lo = max(wr_window), min(wr_window)
                p_hi, p_lo = max(prev_wr_window), min(prev_wr_window)
                wr_now = -100.0 * (hi - current_price) / (hi - lo) if hi > lo else -50.0
                wr_prev = -100.0 * (p_hi - previous_price) / (p_hi - p_lo) if p_hi > p_lo else -50.0
                atr_buf = atr_value or (current_price * 0.0005)
                if current_price > sma_value and wr_prev < -80.0 <= wr_now:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = f"Williams %R({wr_period}) exit of oversold {wr_now:.0f}"
                elif current_price < sma_value and wr_prev > -20.0 >= wr_now:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = f"Williams %R({wr_period}) exit of overbought {wr_now:.0f}"

            elif mode == "three_bar_pullback":
                atr_buf = atr_value or (current_price * 0.0005)
                three_down = prices[-4] > prices[-3] > prices[-2] > prices[-1]
                three_up = prices[-4] < prices[-3] < prices[-2] < prices[-1]
                if current_price > sma_value and three_down and rsi(prices, 3) < 30.0:
                    entry_signal = 1
                    stop_reference = current_price - atr_buf * 2.0
                    note = "3 consecutive lower closes in uptrend"
                elif current_price < sma_value and three_up and rsi(prices, 3) > 70.0:
                    entry_signal = -1
                    stop_reference = current_price + atr_buf * 2.0
                    note = "3 consecutive higher closes in downtrend"

            # ================================================================
            # OPTIONS-LEVEL / PROFILE / ORDER-FLOW FAMILY
            # GEX walls, gamma flip and IV walls are NOT derivable from a price
            # stream - set them with /setlevels from your options-data tool.
            # POC / value area use time-at-price (no volume feed). "Order flow"
            # is a tick-rule delta proxy (up-ticks minus down-ticks), not real
            # bid/ask volume. Strategies that need an unset level stay flat.
            # ================================================================
            elif mode in {
                "call_wall_rejection",
                "put_wall_bounce",
                "gex_wall_breakout",
                "gamma_flip_regime",
                "iv_wall_fade",
                "value_area_reentry",
                "poc_magnet",
                "orderflow_delta_divergence",
                "orderflow_stacked_imbalance",
                "confluence_master",
            }:
                st = self._settings
                call_wall = float(getattr(st, "gex_call_wall", 0.0) or 0.0)
                put_wall = float(getattr(st, "gex_put_wall", 0.0) or 0.0)
                flip = float(getattr(st, "gex_flip", 0.0) or 0.0)
                iv_hi = float(getattr(st, "iv_upper", 0.0) or 0.0)
                iv_lo = float(getattr(st, "iv_lower", 0.0) or 0.0)
                tol = current_price * float(getattr(st, "level_tolerance_pct", 0.05)) / 100.0
                tol = max(tol, 1e-9)
                atr_buf = atr_value or (current_price * 0.0005)
                rsi5 = rsi(prices, 5)

                profile = None
                prof_n = max(60, int(getattr(st, "profile_lookback", 300)))
                if len(prices) >= 61:
                    profile = self._volume_profile(prices[-(prof_n + 1):-1])
                d_prices, d_vals = self._aligned_deltas(prices)
                d_len = max(8, int(getattr(st, "delta_lookback", 20)))

                def _delta_divergence() -> int:
                    if len(d_prices) < d_len + 3:
                        return 0
                    w, dw = d_prices[-d_len:], d_vals[-d_len:]
                    cum: list[float] = []
                    running = 0.0
                    for v in dw:
                        running += v
                        cum.append(running)
                    head = w[:-3]
                    i_low = head.index(min(head))
                    i_high = head.index(max(head))
                    if w[-1] < w[i_low] and cum[-1] > cum[i_low] and sum(dw[-3:]) > 0:
                        return 1
                    if w[-1] > w[i_high] and cum[-1] < cum[i_high] and sum(dw[-3:]) < 0:
                        return -1
                    return 0

                if mode == "call_wall_rejection":
                    stop = self._level_rejection(prices, call_wall, tol, "short")
                    if stop is not None:
                        entry_signal, stop_reference = -1, stop
                        note = f"Call wall rejection @ {call_wall:.2f}"

                elif mode == "put_wall_bounce":
                    stop = self._level_rejection(prices, put_wall, tol, "long")
                    if stop is not None:
                        entry_signal, stop_reference = 1, stop
                        note = f"Put wall bounce @ {put_wall:.2f}"

                elif mode == "gex_wall_breakout":
                    if (
                        call_wall > 0
                        and all(px > call_wall + tol for px in prices[-3:])
                        and prices[-4] <= call_wall + tol
                        and ema_fast_value > ema_slow_value
                    ):
                        entry_signal, stop_reference = 1, call_wall - tol
                        note = f"Call wall {call_wall:.2f} broken - gamma squeeze long"
                    elif (
                        put_wall > 0
                        and all(px < put_wall - tol for px in prices[-3:])
                        and prices[-4] >= put_wall - tol
                        and ema_fast_value < ema_slow_value
                    ):
                        entry_signal, stop_reference = -1, put_wall + tol
                        note = f"Put wall {put_wall:.2f} broken - dealer-short-gamma flush"

                elif mode == "gamma_flip_regime":
                    if flip > 0:
                        if current_price > flip + tol and rsi5 < 35 and current_price > previous_price:
                            entry_signal, stop_reference = 1, flip - tol
                            note = f"Above gamma flip {flip:.2f}: dip bought"
                        elif (
                            current_price < flip - tol
                            and rsi5 > 65
                            and current_price < previous_price
                            and ema_fast_value < ema_slow_value
                        ):
                            entry_signal, stop_reference = -1, flip + tol
                            note = f"Below gamma flip {flip:.2f}: rally sold"

                elif mode == "iv_wall_fade":
                    stop_s = self._level_rejection(prices, iv_hi, tol, "short")
                    stop_l = self._level_rejection(prices, iv_lo, tol, "long")
                    if stop_s is not None:
                        entry_signal, stop_reference = -1, stop_s
                        note = f"IV upper wall fade @ {iv_hi:.2f}"
                    elif stop_l is not None:
                        entry_signal, stop_reference = 1, stop_l
                        note = f"IV lower wall fade @ {iv_lo:.2f}"

                elif mode == "value_area_reentry":
                    if profile is not None:
                        poc, val, vah = profile
                        if previous_price < val <= current_price < poc and min(prices[-6:]) < val:
                            entry_signal = 1
                            stop_reference = min(prices[-6:]) - tol
                            note = f"VA re-entry long (VAL {val:.2f} -> POC {poc:.2f})"
                        elif previous_price > vah >= current_price > poc and max(prices[-6:]) > vah:
                            entry_signal = -1
                            stop_reference = max(prices[-6:]) + tol
                            note = f"VA re-entry short (VAH {vah:.2f} -> POC {poc:.2f})"

                elif mode == "poc_magnet":
                    if profile is not None:
                        poc, val, vah = profile
                        if (
                            val < current_price <= poc - 0.5 * (poc - val)
                            and rsi5 < 35
                            and current_price > previous_price
                        ):
                            entry_signal, stop_reference = 1, val - tol
                            target = poc
                            note = f"POC magnet long -> {poc:.2f}"
                        elif (
                            poc + 0.5 * (vah - poc) <= current_price < vah
                            and rsi5 > 65
                            and current_price < previous_price
                        ):
                            entry_signal, stop_reference = -1, vah + tol
                            target = poc
                            note = f"POC magnet short -> {poc:.2f}"

                elif mode == "orderflow_delta_divergence":
                    div = _delta_divergence()
                    if div > 0:
                        entry_signal, stop_reference = 1, min(prices[-3:]) - tol
                        note = "Delta divergence: lower low, buyers absorbing"
                    elif div < 0:
                        entry_signal, stop_reference = -1, max(prices[-3:]) + tol
                        note = "Delta divergence: higher high, sellers absorbing"

                elif mode == "orderflow_stacked_imbalance":
                    if len(d_vals) >= 3:
                        last3 = d_vals[-3:]
                        if (
                            all(v >= 2 for v in last3)
                            and current_price > max(prices[-11:-1])
                            and ema_fast_value > ema_slow_value
                        ):
                            entry_signal, stop_reference = 1, min(prices[-4:]) - tol
                            note = f"Stacked buy imbalance {last3}"
                        elif (
                            all(v <= -2 for v in last3)
                            and current_price < min(prices[-11:-1])
                            and ema_fast_value < ema_slow_value
                        ):
                            entry_signal, stop_reference = -1, max(prices[-4:]) + tol
                            note = f"Stacked sell imbalance {last3}"

                elif mode == "confluence_master":
                    longs: list[str] = []
                    shorts: list[str] = []
                    loc_long = loc_short = False
                    long_stop: float | None = None
                    short_stop: float | None = None
                    for lvl, tag, sd in (
                        (put_wall, "put wall", "long"),
                        (iv_lo, "IV low", "long"),
                        (call_wall, "call wall", "short"),
                        (iv_hi, "IV high", "short"),
                    ):
                        stp = self._level_rejection(prices, lvl, tol, sd)
                        if stp is None:
                            continue
                        if sd == "long":
                            longs.append(tag)
                            loc_long = True
                            long_stop = stp if long_stop is None else min(long_stop, stp)
                        else:
                            shorts.append(tag)
                            loc_short = True
                            short_stop = stp if short_stop is None else max(short_stop, stp)
                    if profile is not None:
                        poc, val, vah = profile
                        if min(prices[-6:]) <= val + tol and val - 2 * tol <= current_price < poc and current_price > previous_price:
                            longs.append("VAL")
                            loc_long = True
                        if max(prices[-6:]) >= vah - tol and poc < current_price <= vah + 2 * tol and current_price < previous_price:
                            shorts.append("VAH")
                            loc_short = True
                    div = _delta_divergence()
                    if div > 0 or (len(d_vals) >= 3 and sum(d_vals[-3:]) > 0 and current_price > previous_price):
                        longs.append("delta")
                    if div < 0 or (len(d_vals) >= 3 and sum(d_vals[-3:]) < 0 and current_price < previous_price):
                        shorts.append("delta")
                    if flip > 0:
                        if current_price > flip:
                            longs.append("above flip")
                        elif current_price < flip:
                            shorts.append("below flip")
                    if rsi5 < 35 and current_price > previous_price:
                        longs.append("RSI turn")
                    if rsi5 > 65 and current_price < previous_price:
                        shorts.append("RSI turn")
                    if loc_long and len(longs) >= 3 and len(longs) >= len(shorts):
                        entry_signal = 1
                        stop_reference = long_stop if long_stop is not None else current_price - atr_buf * 2.0
                        quality_override = min(1.0, 0.35 + 0.15 * len(longs))
                        note = "Confluence long: " + " + ".join(longs)
                    elif loc_short and len(shorts) >= 3:
                        entry_signal = -1
                        stop_reference = short_stop if short_stop is not None else current_price + atr_buf * 2.0
                        quality_override = min(1.0, 0.35 + 0.15 * len(shorts))
                        note = "Confluence short: " + " + ".join(shorts)

            elif mode == "rapid_fire_sar":
                # Stop-and-reverse micro-range, not the Parabolic SAR indicator.
                n = max(2, min(len(prices) - 2, int(self._settings.rapid_bars)))
                window = prices[-(n + 2):-2]
                lo, hi = min(window), max(window)
                buf = max(0.1 * (atr_value or 0.0), current_price * 1e-7)
                if previous_price <= hi + buf < current_price:
                    entry_signal, stop_reference = 1, lo - buf
                elif previous_price >= lo - buf > current_price:
                    entry_signal, stop_reference = -1, hi + buf
                note = "micro-range break"

            elif mode == "rapid_fire_pullback":
                buf = atr_value or current_price * 0.0005
                if ema_fast_value > ema_slow_value and current_price > sma_value and previous_price <= previous_ema_fast_value < current_price and previous_price >= previous_ema_slow_value - buf:
                    entry_signal, stop_reference = 1, min(prices[-4:-1]) - 0.25 * buf
                elif ema_fast_value < ema_slow_value and current_price < sma_value and previous_price >= previous_ema_fast_value > current_price and previous_price <= previous_ema_slow_value + buf:
                    entry_signal, stop_reference = -1, max(prices[-4:-1]) + 0.25 * buf
                note = "trend pullback reclaim"

            elif mode == "vwap_gamma_fade":
                st = self._settings
                n = max(10, int(st.vwap_period))
                prior = prices[-(n + 1):-1]
                mean = rolling_vwap(prior, n)  # close-only proxy, not true volume-weighted price
                width = max(1.0, st.vwap_dev_sigma) * pstdev(prior)
                flip = st.gex_flip
                if mean and width > 0 and flip > 0:
                    if current_price > flip:
                        # Above gamma flip: dealers damp moves -> buy the lower-band reclaim.
                        if previous_price <= mean - width and current_price > mean - width:
                            entry_signal, stop_reference, target = 1, min(prices[-3:]) - 0.2 * width, mean
                    else:
                        # Below gamma flip: rallies get sold -> fade the upper-band rejection.
                        if previous_price >= mean + width and current_price < mean + width:
                            entry_signal, stop_reference, target = -1, max(prices[-3:]) + 0.2 * width, mean
                note = "VWAP proxy stretch vs gamma flip"

            elif mode == "orb_ma_trend":
                if orb is not None:
                    lo, hi = orb
                    if previous_price <= hi < current_price and current_price > sma_value and ema_fast_value > ema_slow_value:
                        entry_signal, stop_reference = 1, lo
                    elif previous_price >= lo > current_price and current_price < sma_value and ema_fast_value < ema_slow_value:
                        entry_signal, stop_reference = -1, hi
                note = "opening-range break with MA trend"

            elif mode == "ema_cross_sma_filter":
                if bullish_cross and current_price > sma_value:
                    entry_signal = 1
                elif bearish_cross and current_price < sma_value:
                    entry_signal = -1

            elif mode == "rapid_trend_flip":
                # Always-in stop-and-reverse, exactly the reference videos:
                # hold a direction with a trailing stop behind the best price,
                # and turn the stop-out into an entry in the new direction.
                # This mode fires on STATE, not on a rare cross event, so the
                # scanner always has a fresh setup to take.
                trail = max(
                    (atr_value or 0.0) * max(0.05, float(getattr(self._settings, "flip_trail_atr", 1.0))),
                    current_price * 1e-6,
                )
                trend = 1 if ema_fast_value >= ema_slow_value else -1
                bias = trend
                if getattr(self._settings, "flip_use_trend_filter", False) and current_direction:
                    bias = trend if current_direction == trend else 0
                if bias and new_bucket:
                    # One attempt per bar: the all-out scanner asks once per
                    # bucket anyway, and the single engine polls 5x a second -
                    # without this it would fire an entry on every poll.
                    entry_signal = bias
                    stop_reference = current_price - bias * trail
                    note = ("always-in " + ("long" if bias > 0 else "short")
                            + (f" · trail {trail:.4g}" if atr_value else ""))

            manual_sl = float(getattr(self._settings, "stop_loss_points", 0.0) or 0.0)
            unusable = stop_reference is None or (current_price - stop_reference) * entry_signal <= 0
            if entry_signal and unusable and manual_sl <= 0:
                stop_reference = structure_stop(
                    prices, entry_signal, atr_value,
                    max(8, int(getattr(self._settings, "swing_lookback", 20))),
                ) or stop_reference

            results[mode] = StrategySignal(
                entry_signal=entry_signal,
                supertrend_line=current_line,
                supertrend_direction=current_direction,
                sma_value=sma_value,
                quality_score=quality_override if quality_override is not None else quality_score,
                estimated_stop_price=stop_reference,
                ema_fast_value=ema_fast_value,
                ema_slow_value=ema_slow_value,
                timeframe_bucket=bucket,
                note=note,
                atr=atr_value,
                target_price=target,
            )
        return results

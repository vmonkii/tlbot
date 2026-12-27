from __future__ import annotations

from collections.abc import Sequence
from typing import cast


def ema(values: Sequence[float], period: int) -> float:
    if period <= 0:
        raise ValueError("EMA period must be > 0.")
    if len(values) < period:
        raise ValueError("Not enough values for EMA.")

    multiplier = 2.0 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = (value - result) * multiplier + result
    return result


def ema_series(values: Sequence[float], period: int) -> list[float | None]:
    """Full EMA series (None until period reached)."""
    if period <= 0:
        raise ValueError("EMA period must be > 0.")
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    multiplier = 2.0 / (period + 1)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, len(values)):
        prev = (values[i] - prev) * multiplier + prev
        out[i] = prev
    return out


def rsi(values: Sequence[float], period: int) -> float:
    if period <= 0:
        raise ValueError("RSI period must be > 0.")
    if len(values) < period + 1:
        raise ValueError("Not enough values for RSI.")

    gains = 0.0
    losses = 0.0

    for i in range(len(values) - period, len(values)):
        delta = values[i] - values[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses += -delta

    avg_gain = gains / period
    avg_loss = losses / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def sma(values: Sequence[float], period: int) -> float:
    if period <= 0:
        raise ValueError("SMA period must be > 0.")
    if len(values) < period:
        raise ValueError("Not enough values for SMA.")
    return sum(values[-period:]) / period


def stddev(values: Sequence[float], period: int) -> float:
    if period <= 1:
        raise ValueError("StdDev period must be > 1.")
    if len(values) < period:
        raise ValueError("Not enough values for StdDev.")
    recent = values[-period:]
    mean = sum(recent) / period
    var = sum((v - mean) ** 2 for v in recent) / period
    return var ** 0.5


def bollinger_bands(
    values: Sequence[float], period: int = 20, num_std: float = 2.0
) -> tuple[float, float, float]:
    """Return (lower, mid, upper) Bollinger Bands for the latest bar."""
    if len(values) < period:
        raise ValueError("Not enough values for Bollinger Bands.")
    mid = sma(values, period)
    sd = stddev(values, period)
    return mid - num_std * sd, mid, mid + num_std * sd


def macd(
    values: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal_period: int = 9,
) -> tuple[float, float, float]:
    """Return latest (macd_line, signal_line, histogram)."""
    if len(values) < slow + signal_period:
        raise ValueError("Not enough values for MACD.")
    fast_series = ema_series(values, fast)
    slow_series = ema_series(values, slow)
    macd_line_series: list[float] = []
    for f, s in zip(fast_series, slow_series):
        if f is None or s is None:
            continue
        macd_line_series.append(f - s)
    if len(macd_line_series) < signal_period:
        raise ValueError("Not enough MACD samples for signal line.")
    signal_value = ema(macd_line_series, signal_period)
    macd_value = macd_line_series[-1]
    return macd_value, signal_value, macd_value - signal_value


def donchian_channels(
    values: Sequence[float], period: int = 20
) -> tuple[float, float, float]:
    """Return (lower, mid, upper) of Donchian channels excluding the latest bar."""
    if len(values) < period + 1:
        raise ValueError("Not enough values for Donchian.")
    window = values[-(period + 1):-1]
    high = max(window)
    low = min(window)
    return low, (high + low) / 2.0, high


def rolling_vwap(values: Sequence[float], period: int = 30) -> float:
    """Rolling VWAP approximation using close-as-typical and unit volume.
    
    The bot only has closes (tick stream), not volume — so this gives the
    rolling mean which serves as a fair-value anchor for mean reversion.
    """
    if len(values) < period:
        raise ValueError("Not enough values for VWAP.")
    return sum(values[-period:]) / period


def find_swing_high(values: Sequence[float], lookback: int = 20) -> float | None:
    """Most-recent local high excluding the last bar."""
    if len(values) < lookback + 1:
        return None
    window = values[-(lookback + 1):-1]
    return max(window) if window else None


def find_swing_low(values: Sequence[float], lookback: int = 20) -> float | None:
    if len(values) < lookback + 1:
        return None
    window = values[-(lookback + 1):-1]
    return min(window) if window else None


def structure_stop(values: Sequence[float], side: int, atr: float | None,
                   lookback: int = 20) -> float | None:
    """Stop just beyond the recent swing low (long) or high (short).

    Padded by 0.25 ATR beyond the level.
    """
    level = (find_swing_low if side > 0 else find_swing_high)(values, lookback)
    if level is None or not values:
        return None
    price = values[-1]
    atr = atr or price * 0.0005
    edge = min(level, price) if side > 0 else max(level, price)
    distance = abs(price - edge) + 0.25 * atr
    return price - side * distance


def is_bullish_engulfing(values: Sequence[float]) -> bool:
    """Bullish engulfing approximated on a close-only stream.
    
    Heuristic: current bar closes above the previous bar's open-ish (the
    previous-previous close), and the previous bar was red.
    """
    if len(values) < 3:
        return False
    c0 = values[-3]   # prev-prev close ~ prev open proxy
    c1 = values[-2]   # prev close (red if c1 < c0)
    c2 = values[-1]   # current close
    return c1 < c0 and c2 > c0 and c2 > c1


def is_bearish_engulfing(values: Sequence[float]) -> bool:
    if len(values) < 3:
        return False
    c0 = values[-3]
    c1 = values[-2]
    c2 = values[-1]
    return c1 > c0 and c2 < c0 and c2 < c1


def atr_from_closes(
    closes: Sequence[float],
    period: int,
    *,
    use_wilder: bool = True,
) -> list[float | None]:
    if period <= 0:
        raise ValueError("ATR period must be > 0.")
    if len(closes) < period + 1:
        raise ValueError("Not enough values for ATR.")

    true_ranges = [0.0] * len(closes)
    for i in range(1, len(closes)):
        current_close = float(closes[i])
        previous_close = float(closes[i - 1])
        true_ranges[i] = abs(current_close - previous_close)

    result: list[float | None] = [None] * len(closes)
    first_atr = sum(true_ranges[1 : period + 1]) / period
    result[period] = first_atr

    for i in range(period + 1, len(closes)):
        if use_wilder:
            prev_atr = cast(float, result[i - 1])
            result[i] = ((prev_atr * (period - 1)) + true_ranges[i]) / period
        else:
            result[i] = sum(true_ranges[i - period + 1 : i + 1]) / period
    return result


def supertrend_from_closes(
    closes: Sequence[float],
    atr_period: int,
    multiplier: float,
    *,
    use_wilder: bool = True,
) -> tuple[list[float | None], list[int]]:
    if multiplier <= 0:
        raise ValueError("Supertrend multiplier must be > 0.")
    atr_values = atr_from_closes(closes, atr_period, use_wilder=use_wilder)

    final_upper: list[float | None] = [None] * len(closes)
    final_lower: list[float | None] = [None] * len(closes)
    supertrend: list[float | None] = [None] * len(closes)
    direction: list[int] = [0] * len(closes)

    for i, close in enumerate(closes):
        atr = atr_values[i]
        if atr is None:
            continue

        hl2 = float(close)
        basic_upper = hl2 + (multiplier * atr)
        basic_lower = hl2 - (multiplier * atr)

        prev_final_upper = final_upper[i - 1] if i > 0 else None
        prev_final_lower = final_lower[i - 1] if i > 0 else None
        prev_close = float(closes[i - 1]) if i > 0 else float(close)

        if prev_final_upper is None or basic_upper < prev_final_upper or prev_close > prev_final_upper:
            final_upper[i] = basic_upper
        else:
            final_upper[i] = prev_final_upper

        if prev_final_lower is None or basic_lower > prev_final_lower or prev_close < prev_final_lower:
            final_lower[i] = basic_lower
        else:
            final_lower[i] = prev_final_lower

        prev_supertrend = supertrend[i - 1] if i > 0 else None
        if prev_supertrend is None:
            supertrend[i] = final_lower[i]
            direction[i] = 1
            continue

        if prev_supertrend == prev_final_upper:
            if float(close) <= cast(float, final_upper[i]):
                supertrend[i] = final_upper[i]
                direction[i] = -1
            else:
                supertrend[i] = final_lower[i]
                direction[i] = 1
        else:
            if float(close) >= cast(float, final_lower[i]):
                supertrend[i] = final_lower[i]
                direction[i] = 1
            else:
                supertrend[i] = final_upper[i]
                direction[i] = -1

    return supertrend, direction

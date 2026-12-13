"""Indicators as pure functions over closes/highs/lows.

All functions return a list aligned to the input: entries before enough data
exists are None, so a caller can never accidentally read a warm-up value.
"""

from __future__ import annotations

from collections.abc import Sequence

from .models import Candle


def ema(values: Sequence[float], period: int) -> list[float | None]:
    if period < 1:
        raise ValueError("period must be >= 1")
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    k = 2.0 / (period + 1.0)
    for i in range(period, len(values)):
        prev = out[i - 1]
        assert prev is not None
        out[i] = values[i] * k + prev * (1.0 - k)
    return out


def atr(candles: Sequence[Candle], period: int) -> list[float | None]:
    """Wilder's ATR. True range uses the previous close."""
    if period < 1:
        raise ValueError("period must be >= 1")
    out: list[float | None] = [None] * len(candles)
    if len(candles) < period + 1:
        return out
    ranges: list[float] = []
    for prev, cur in zip(candles, candles[1:], strict=False):
        ranges.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    seed = sum(ranges[:period]) / period
    out[period] = seed
    for i in range(period + 1, len(candles)):
        prev = out[i - 1]
        assert prev is not None
        out[i] = (prev * (period - 1) + ranges[i - 1]) / period
    return out

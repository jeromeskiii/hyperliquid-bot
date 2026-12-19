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


def adx(candles: Sequence[Candle], period: int) -> float | None:
    """Latest Wilder ADX, using only the supplied closed candles."""
    if period < 2:
        raise ValueError("period must be >= 2")
    if len(candles) < 2 * period:
        return None
    tr, plus, minus = [], [], []
    for prev, cur in zip(candles, candles[1:], strict=False):
        up, down = cur.high - prev.high, prev.low - cur.low
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        tr.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    smooth_tr = sum(tr[:period])
    smooth_plus, smooth_minus = sum(plus[:period]), sum(minus[:period])
    dx = []
    for i in range(period - 1, len(tr)):
        if i >= period:
            smooth_tr += tr[i] - smooth_tr / period
            smooth_plus += plus[i] - smooth_plus / period
            smooth_minus += minus[i] - smooth_minus / period
        if smooth_tr <= 0:
            dx.append(0.0)
        else:
            p, m = 100 * smooth_plus / smooth_tr, 100 * smooth_minus / smooth_tr
            dx.append(100 * abs(p - m) / (p + m) if p + m else 0.0)
    value = sum(dx[:period]) / period
    for value_dx in dx[period:]:
        value = (value * (period - 1) + value_dx) / period
    return value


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


class WilderAtr:
    """Streaming Wilder ATR, value-for-value equal to atr() over one series.

    The engine only ever sees a sliding fetch window, so re-seeding from that
    window on every poll makes a bar's ATR depend on where the window happens
    to start (M2). Keeping the seed and the smoothing across polls gives the
    same value the backtester reads from its continuous history.
    """

    def __init__(self, period: int) -> None:
        if period < 1:
            raise ValueError("period must be >= 1")
        self.period = period
        self.prev_close: float | None = None
        self.ranges: list[float] = []
        self.value: float | None = None
        self.last_ts: int | None = None

    def update(self, candle: Candle) -> float | None:
        if self.prev_close is not None:
            tr = max(candle.high - candle.low,
                     abs(candle.high - self.prev_close),
                     abs(candle.low - self.prev_close))
            if self.value is None:
                self.ranges.append(tr)
                if len(self.ranges) >= self.period:
                    self.value = sum(self.ranges[: self.period]) / self.period
                    self.ranges = self.ranges[: self.period]
            else:
                self.value = (self.value * (self.period - 1) + tr) / self.period
        self.prev_close = candle.close
        self.last_ts = candle.ts
        return self.value

    def to_dict(self) -> dict:
        return {"period": self.period, "prev_close": self.prev_close,
                "ranges": list(self.ranges), "value": self.value,
                "last_ts": self.last_ts}

    @classmethod
    def from_dict(cls, raw: dict) -> "WilderAtr":
        tracker = cls(int(raw["period"]))
        tracker.prev_close = raw.get("prev_close")
        tracker.ranges = [float(r) for r in raw.get("ranges", [])]
        tracker.value = raw.get("value")
        tracker.last_ts = raw.get("last_ts")
        return tracker


def htf_trend(candles: Sequence[Candle], multiple: int, period: int) -> tuple[float, float, float] | None:
    """(htf close, htf EMA, EMA change over the last HTF bar) from base candles.

    Groups of ``multiple`` base bars are anchored on the newest closed candle,
    so every HTF bar is complete and nothing from the future leaks in. Returns
    None until ``period + 1`` HTF bars exist.
    """
    if multiple < 2 or period < 2:
        raise ValueError("multiple and period must be >= 2")
    bars = len(candles) // multiple
    if bars < period + 1:
        return None
    closes = [candles[len(candles) - 1 - (bars - 1 - i) * multiple].close for i in range(bars)]
    line = ema(closes, period)
    now, prev = line[-1], line[-2]
    if now is None or prev is None:
        return None
    return closes[-1], now, now - prev

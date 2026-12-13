"""EMA cross with ATR risk and an optional long-term trend filter.

Signals are evaluated only on closed candles and only on a cross, so the bot
does not re-enter every bar while a trend continues. Sizing and stop prices are
the risk module's job.
"""

from __future__ import annotations

from collections.abc import Sequence

from .config import Config
from .indicators import atr, ema
from .models import Candle, Side, Signal


class EmaAtrStrategy:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def warmup(self) -> int:
        return max(self.cfg.ema_slow, self.cfg.trend_ema if self.cfg.require_trend_filter else 0, self.cfg.atr_period) + 2

    def evaluate(self, candles: Sequence[Candle]) -> Signal:
        """Return the signal for the most recent closed candle."""
        cfg = self.cfg
        if len(candles) < self.warmup():
            return Signal(None, "warmup", 0.0)

        closes = [c.close for c in candles]
        fast = ema(closes, cfg.ema_fast)
        slow = ema(closes, cfg.ema_slow)
        atrs = atr(candles, cfg.atr_period)
        trend = ema(closes, cfg.trend_ema) if cfg.require_trend_filter else None

        i = len(candles) - 1
        f_now, f_prev = fast[i], fast[i - 1]
        s_now, s_prev = slow[i], slow[i - 1]
        a_now = atrs[i]
        if None in (f_now, f_prev, s_now, s_prev, a_now) or not a_now:
            return Signal(None, "warmup", 0.0)

        crossed_up = f_prev <= s_prev and f_now > s_now
        crossed_down = f_prev >= s_prev and f_now < s_now
        if not crossed_up and not crossed_down:
            return Signal(None, "no-cross", a_now)

        close = closes[i]
        if crossed_up:
            if trend is not None and trend[i] is not None and close < trend[i]:
                return Signal(None, "long-against-trend", a_now)
            return Signal(Side.LONG, "ema-cross-up", a_now)
        if not cfg.allow_short:
            return Signal(None, "short-disabled", a_now)
        if trend is not None and trend[i] is not None and close > trend[i]:
            return Signal(None, "short-against-trend", a_now)
        return Signal(Side.SHORT, "ema-cross-down", a_now)

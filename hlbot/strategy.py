"""EMA cross with ATR risk and an optional long-term trend filter.

Signals are evaluated only on closed candles and only on a cross, so the bot
does not re-enter every bar while a trend continues. Sizing and stop prices are
the risk module's job.
"""

from __future__ import annotations

from collections.abc import Sequence

from .config import Config
from .indicators import adx, atr, ema
from .models import Candle, Side, Signal


def paper_entry_gate(cfg: Config, candles: Sequence[Candle], side: Side) -> str | None:
    """Entry-only gate; callers must never use it for exits."""
    if not candles:
        return "paper-gate-warmup"
    if cfg.paper_adx_min:
        strength = adx(candles, cfg.paper_adx_period)
        closes = [c.close for c in candles]
        fast, slow = ema(closes, cfg.ema_fast)[-1], ema(closes, cfg.ema_slow)[-1]
        if strength is None or fast is None or slow is None:
            return "paper-gate-warmup"
        if strength <= cfg.paper_adx_min:
            return "paper-adx"
        if (side is Side.LONG and not (closes[-1] > fast > slow)) or (
                side is Side.SHORT and not (closes[-1] < fast < slow)):
            return "paper-trend"
        if cfg.require_trend_filter:
            dominant = ema(closes, cfg.trend_ema)[-1]
            if dominant is None:
                return "paper-gate-warmup"
            if (side is Side.LONG and closes[-1] <= dominant) or (
                    side is Side.SHORT and closes[-1] >= dominant):
                return "paper-trend"
    if cfg.paper_breakout_bars:
        if len(candles) <= cfg.paper_breakout_bars:
            return "paper-gate-warmup"
        prior = candles[-cfg.paper_breakout_bars - 1:-1]
        close = candles[-1].close
        if side is Side.LONG and close <= max(c.high for c in prior):
            return "paper-breakout"
        if side is Side.SHORT and close >= min(c.low for c in prior):
            return "paper-breakout"
    return None


def paper_regime_block(cfg: Config, candles: Sequence[Candle]) -> str | None:
    """Side-agnostic gate run before paying for an LLM call.

    Blocks only when no side could pass ``paper_entry_gate``, so a model reply
    could never become an entry. Uses the same closed candles, so it cannot
    reject something the post-call gate would have allowed.
    """
    long_block = paper_entry_gate(cfg, candles, Side.LONG)
    if long_block is None:
        return None
    short_block = paper_entry_gate(cfg, candles, Side.SHORT) if cfg.allow_short else long_block
    return None if short_block is None else long_block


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

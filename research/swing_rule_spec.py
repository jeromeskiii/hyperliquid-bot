"""Offline rule classifier for Strategy #3 (Bollinger Band Squeeze + RSI Breakout).

Spec version: swing-bb-rsi-v1.0.0.
Deliberately separate from the hlbot runtime: evaluates synthetic bar snapshots
against explicit predicates and precedence rules without submitting orders or
claiming profitability.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal


SPEC_VERSION = "swing-bb-rsi-v1.0.0"

# Fixed parameter constants (v1.0.0; no post-hoc tuning after fixture freeze).
SMA_TREND_PERIOD = 200
BB_PERIOD = 20
BB_STDDEV = 2.0
SQUEEZE_MAX_WIDTH = 0.04  # (bb_upper - bb_lower) / bb_middle on prior closed bar
RSI_PERIOD = 14
RSI_LONG_THRESHOLD = 60.0
RSI_SHORT_THRESHOLD = 40.0

Side = Literal["LONG", "SHORT"]
Decision = Literal[
    "PENDING",
    "NO_TRADE",
    "ENTER_LONG_NEXT_OPEN",
    "ENTER_SHORT_NEXT_OPEN",
    "HOLD",
    "EXIT_STOP",
    "EXIT_TARGET",
    "EXIT_MIDDLE_BAND",
]


def _check_pos_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")


def _check_rsi(name: str, value: float) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or not (0.0 <= value <= 100.0):
        raise ValueError(f"{name} must be finite in [0, 100]")


@dataclass(frozen=True)
class PositionState:
    side: Side
    stop: float
    target: float | None = None

    def __post_init__(self) -> None:
        if self.side not in ("LONG", "SHORT"):
            raise ValueError(f"unsupported side: {self.side!r}")
        _check_pos_finite("stop", self.stop)
        if self.target is not None:
            _check_pos_finite("target", self.target)
            if self.side == "LONG" and self.target <= self.stop:
                raise ValueError("LONG target must exceed stop")
            if self.side == "SHORT" and self.target >= self.stop:
                raise ValueError("SHORT target must be below stop")


@dataclass(frozen=True)
class BarSnapshot:
    bar_closed: bool
    open: float
    high: float
    low: float
    close: float
    sma200: float
    bb_upper: float
    bb_middle: float
    bb_lower: float
    prev_bb_width: float
    rsi_prev: float
    rsi: float

    def __post_init__(self) -> None:
        if not isinstance(self.bar_closed, bool):
            raise ValueError("bar_closed must be a boolean")
        for field_name in (
            "open", "high", "low", "close", "sma200",
            "bb_upper", "bb_middle", "bb_lower",
        ):
            _check_pos_finite(field_name, getattr(self, field_name))
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("invalid OHLC bounds")
        if not (self.bb_lower <= self.bb_middle <= self.bb_upper):
            raise ValueError("Bollinger bands must satisfy bb_lower <= bb_middle <= bb_upper")
        if isinstance(self.prev_bb_width, bool) or not math.isfinite(self.prev_bb_width) or self.prev_bb_width < 0:
            raise ValueError("prev_bb_width must be finite and non-negative")
        _check_rsi("rsi_prev", self.rsi_prev)
        _check_rsi("rsi", self.rsi)


def classify_bar(bar: BarSnapshot, position: PositionState | None = None) -> Decision:
    """Classify one bar under swing-bb-rsi-v1.0.0.

    Precedence:
      1. Incomplete bar (bar_closed is False) -> PENDING (no entry or exit decided).
      2. Open position (exits precede any new entry; no same-bar flip or pyramiding):
         a. EXIT_STOP        (LONG: low <= stop; SHORT: high >= stop)
         b. EXIT_TARGET      (LONG: high >= target; SHORT: low <= target)
         c. EXIT_MIDDLE_BAND (LONG: close < bb_middle; SHORT: close > bb_middle)
         d. HOLD
      3. Flat position:
         a. ENTER_LONG_NEXT_OPEN  iff close > sma200, prev_bb_width < 0.04,
                                  close > bb_upper, and rsi_prev <= 60 < rsi
         b. ENTER_SHORT_NEXT_OPEN iff close < sma200, prev_bb_width < 0.04,
                                  close < bb_lower, and rsi_prev >= 40 > rsi
         c. NO_TRADE
    """
    if not bar.bar_closed:
        return "PENDING"

    if position is not None:
        if position.side == "LONG":
            if bar.low <= position.stop:
                return "EXIT_STOP"
            if position.target is not None and bar.high >= position.target:
                return "EXIT_TARGET"
            if bar.close < bar.bb_middle:
                return "EXIT_MIDDLE_BAND"
            return "HOLD"
        if bar.high >= position.stop:
            return "EXIT_STOP"
        if position.target is not None and bar.low <= position.target:
            return "EXIT_TARGET"
        if bar.close > bar.bb_middle:
            return "EXIT_MIDDLE_BAND"
        return "HOLD"

    if bar.prev_bb_width >= SQUEEZE_MAX_WIDTH:
        return "NO_TRADE"

    long_ok = (
        bar.close > bar.sma200
        and bar.close > bar.bb_upper
        and bar.rsi_prev <= RSI_LONG_THRESHOLD < bar.rsi
    )
    short_ok = (
        bar.close < bar.sma200
        and bar.close < bar.bb_lower
        and bar.rsi_prev >= RSI_SHORT_THRESHOLD > bar.rsi
    )
    if long_ok and not short_ok:
        return "ENTER_LONG_NEXT_OPEN"
    if short_ok and not long_ok:
        return "ENTER_SHORT_NEXT_OPEN"
    return "NO_TRADE"

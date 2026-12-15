from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


class ExitReason(str, Enum):
    STOP = "stop"
    TAKE_PROFIT = "take_profit"
    SIGNAL = "signal"
    MANUAL = "manual"
    GUARD = "guard"
    SHUTDOWN = "shutdown"


@dataclass(frozen=True)
class Candle:
    ts: int  # open time, milliseconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError(f"invalid candle bounds at {self.ts}")
        if self.low <= 0:
            raise ValueError(f"non-positive low at {self.ts}")


@dataclass
class Signal:
    side: Side | None
    reason: str
    atr: float


@dataclass
class Position:
    side: Side
    size: float
    entry: float
    stop: float
    take_profit: float | None = None
    opened_ts: int = 0
    entry_fee: float = 0.0
    # Journal fields: filled at arm / while open; cleared with the position.
    funding_paid: float = 0.0  # USD paid out of equity (positive = cost)
    risk_distance: float = 0.0  # |entry - stop| used for R
    guard_consec_losses: int = 0
    guard_day_loss_pct: float = 0.0
    guard_cooldown_until: int = 0

    @property
    def notional(self) -> float:
        return self.size * self.entry

    def unrealized(self, mark: float) -> float:
        return (mark - self.entry) * self.size * self.side.sign


@dataclass
class Fill:
    ts: int
    side: Side
    size: float
    price: float
    fee: float
    reason: str
    pnl: float = 0.0


@dataclass
class AccountState:
    equity: float
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    position: Position | None = None
    trades: int = 0
    wins: int = 0
    losses: int = 0
    consecutive_losses: int = 0
    cooldown_until: int = 0
    day: str = ""
    day_start_equity: float = 0.0
    halted_reason: str | None = None
    last_candle_ts: int = 0
    fills: list[Fill] = field(default_factory=list)
    pending_close: dict | None = None
    # Ephemeral handoff from broker.close → journal; not persisted.
    last_close: dict | None = None

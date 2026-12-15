"""Position sizing and portfolio guards.

Sizing is stop-distance based: a stop-out loses approximately
``risk_per_trade_pct`` of equity. Notional is additionally capped by leverage
and by a percentage of equity, and orders below Hyperliquid's minimum are
skipped rather than shrunk into rejection.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime

from .config import Config
from .models import AccountState, Side


class RiskError(ValueError):
    pass


def round_size(size: float, sz_decimals: int) -> float:
    factor = 10**sz_decimals
    return math.floor(size * factor) / factor


def round_price(price: float, sz_decimals: int, is_perp: bool = True) -> float:
    """Hyperliquid: at most 5 significant figures and (6 - szDecimals) decimals.

    The significant-figure count is ``4 - floor(log10(price))`` decimals.
    Integer prices are exempt from the five-significant-figure limit.
    Clamping it at zero kept every price under $1 at four decimals: 0.006623
    became 0.0066, and an entry and its stop could collapse onto the same tick,
    which triggers the stop the moment it rests.
    """
    if price <= 0:
        raise RiskError("price must be positive")
    max_decimals = 6 - sz_decimals if is_perp else 8 - sz_decimals
    decimals = max(0, min(max_decimals, 4 - math.floor(math.log10(price))))
    return round(price, decimals)


def utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class Sizing:
    size: float
    notional: float
    stop: float
    take_profit: float | None


def size_position(cfg: Config, equity: float, side: Side, entry: float, atr_value: float,
                  sz_decimals: int) -> Sizing | None:
    if equity <= 0:
        return None
    stop_distance = atr_value * cfg.stop_atr
    if stop_distance <= 0 or stop_distance >= entry:
        return None
    stop = entry - stop_distance if side is Side.LONG else entry + stop_distance
    risk_usd = equity * cfg.risk_per_trade_pct / 100.0
    raw = risk_usd / stop_distance
    raw = min(raw, equity * cfg.max_leverage / entry, equity * cfg.max_notional_pct / 100.0 / entry)
    size = round_size(raw, sz_decimals)
    if size <= 0:
        return None
    notional = size * entry
    if notional < cfg.min_notional_usd:
        return None
    tp = None
    if cfg.take_profit_r > 0:
        distance = stop_distance * cfg.take_profit_r
        tp = entry + distance if side is Side.LONG else entry - distance
        if tp <= 0:
            tp = None
    return Sizing(size=size, notional=notional, stop=stop, take_profit=tp)


class Guard:
    """Day loss limit, consecutive-loss cooldown and a manual halt flag."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def roll_day(self, state: AccountState, now_ms: int, equity: float | None = None) -> None:
        day = utc_day(now_ms)
        if state.day != day:
            state.day = day
            state.day_start_equity = state.equity if equity is None else equity

    def day_loss_pct(self, state: AccountState, equity: float | None = None) -> float:
        if state.day_start_equity <= 0:
            return 0.0
        current = state.equity if equity is None else equity
        return max(0.0, (state.day_start_equity - current) / state.day_start_equity * 100.0)

    def blocked(self, state: AccountState, now_ms: int, manual_halt: bool = False,
                equity: float | None = None) -> str | None:
        if manual_halt:
            return "manual-halt"
        if state.halted_reason:
            return state.halted_reason
        self.roll_day(state, now_ms, equity)
        if self.day_loss_pct(state, equity) >= self.cfg.daily_loss_limit_pct:
            return "daily-loss-limit"
        if state.cooldown_until and now_ms < state.cooldown_until:
            return "cooldown"
        return None

    def record_close(self, state: AccountState, pnl: float, now_ms: int) -> None:
        if pnl < 0:
            state.losses += 1
            state.consecutive_losses += 1
            if state.consecutive_losses >= self.cfg.max_consecutive_losses:
                state.cooldown_until = now_ms + self.cfg.cooldown_minutes * 60_000
                state.consecutive_losses = 0
        elif pnl > 0:
            state.wins += 1
            state.consecutive_losses = 0

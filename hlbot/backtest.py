"""Deterministic event backtest over historical candles.

Signals use data through candle *i* only and execute at candle *i+1* open, so
there is no lookahead. Stops are checked before take-profits inside a bar.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .broker import PaperBroker
from .config import Config
from .journal import TradeJournal
from .models import AccountState, Candle, ExitReason, Side, Signal
from .risk import Guard, size_position
from .strategy import EmaAtrStrategy


MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120,
           "4h": 240, "8h": 480, "12h": 720, "1d": 1440, "3d": 4320, "1w": 10080,
           "1M": 43200}


@dataclass
class BacktestResult:
    coin: str
    interval: str
    candles: int
    starting_equity: float
    ending_equity: float
    total_return_pct: float
    buy_hold_return_pct: float
    max_drawdown_pct: float
    sharpe: float
    trades: int
    wins: int
    losses: int
    win_rate_pct: float
    profit_factor: float
    expectancy: float
    avg_r: float
    fees_paid: float
    max_consecutive_losses: int
    halted: str | None
    equity_curve: list[float]


def _r_multiple(fill, stop_distance: float) -> float:
    if stop_distance <= 0:
        return 0.0
    return fill.pnl / (stop_distance * fill.size)


class Backtester:
    def __init__(
        self,
        cfg: Config,
        sz_decimals: int,
        funding_bps_hour: float = 0.0,
        funding_per_bar: list[float] | None = None,
        journal: TradeJournal | None = None,
    ) -> None:
        self.cfg = cfg
        self.sz_decimals = sz_decimals
        self.funding_bps_hour = funding_bps_hour
        self.funding_per_bar = funding_per_bar
        self.journal = journal
        # Constant estimate is per hour (as Hyperliquid settles it); a bar pays
        # only its share of the hour, so a 5m bar pays a twelfth of the rate.
        # Prefer ``funding_per_bar`` (historical settlements) when provided.
        self.funding = funding_bps_hour / 10_000 * MINUTES[cfg.interval] / 60
        self.strategy = EmaAtrStrategy(cfg)
        self.guard = Guard(cfg)

    def _funding_for(self, index: int) -> float:
        if self.funding_per_bar is None:
            return self.funding
        return self.funding_per_bar[index]

    def _journal(self, state: AccountState) -> None:
        close = state.last_close
        if self.journal is None or close is None:
            return
        self.journal.append(
            close, coin=self.cfg.coin, mode="backtest", equity_after=state.equity)
        state.last_close = None

    def _stamp_entry(self, state: AccountState, marked: float) -> None:
        pos = state.position
        if pos is None or not pos.stop:
            return
        pos.risk_distance = abs(pos.entry - pos.stop)
        pos.guard_consec_losses = state.consecutive_losses
        pos.guard_day_loss_pct = self.guard.day_loss_pct(state, marked)
        pos.guard_cooldown_until = state.cooldown_until

    def run(self, candles: list[Candle]) -> BacktestResult:
        if len(candles) <= self.strategy.warmup() + 2:
            raise ValueError("not enough candles for the configured warm-up")
        if self.funding_per_bar is not None and len(self.funding_per_bar) != len(candles):
            raise ValueError("funding_per_bar length must match candles")
        state = AccountState(equity=self.cfg.equity_usd, day_start_equity=self.cfg.equity_usd)
        broker = PaperBroker(self.cfg, self.sz_decimals, state)
        equity_curve = [state.equity]
        r_multiples: list[float] = []
        max_streak = 0
        start = candles[0].close
        pending: Signal | None = None

        # A signal on the close of bar j is executed at the open of bar j+1.
        # Intrabar stops are checked after that execution, so nothing reads a
        # price it could not have had.
        for j in range(self.strategy.warmup(), len(candles) - 1):
            candle = candles[j]
            marked = broker.equity(candle.open)
            self.guard.roll_day(state, candle.ts, marked)
            blocked = self.guard.blocked(state, candle.ts, equity=marked)

            if pending is not None:
                side = pending.side
                assert side is not None
                if state.position is not None and side is not state.position.side:
                    stop_distance = abs(state.position.entry - state.position.stop)
                    fill = broker.close(candle.ts, candle.open, ExitReason.SIGNAL.value)
                    r_multiples.append(_r_multiple(fill, stop_distance))
                    self.guard.record_close(state, fill.pnl, candle.ts)
                    self._journal(state)
                elif state.position is None and not blocked and state.equity > 0:
                    sizing = size_position(self.cfg, state.equity, side, candle.open,
                                           pending.atr, self.sz_decimals)
                    if sizing:
                        fill = broker.open(side, sizing.size, candle.ts, candle.open)
                        assert state.position is not None
                        distance = pending.atr * self.cfg.stop_atr
                        state.position.stop = fill.price - distance if side is Side.LONG else fill.price + distance
                        if self.cfg.take_profit_r > 0:
                            state.position.take_profit = (
                                fill.price + distance * self.cfg.take_profit_r if side is Side.LONG
                                else fill.price - distance * self.cfg.take_profit_r)
                        self._stamp_entry(state, marked)
                pending = None

            if state.position is not None:
                stop_distance = abs(state.position.entry - state.position.stop)
                fill = broker.check_candle(candle, self._funding_for(j))
                if fill:
                    r_multiples.append(_r_multiple(fill, stop_distance))
                    self.guard.record_close(state, fill.pnl, candle.ts)
                    self._journal(state)
                    max_streak = max(max_streak, state.consecutive_losses)
                    if state.halted_reason is None and state.equity <= 0:
                        state.halted_reason = "equity-exhausted"

            if state.equity <= 0 and state.halted_reason is None:
                state.halted_reason = "equity-exhausted"

            signal = self.strategy.evaluate(candles[: j + 1])
            pending = signal if signal.side is not None else None

            equity_curve.append(broker.equity(candle.close))

        if state.position is not None:
            last = candles[-1]
            stop_distance = abs(state.position.entry - state.position.stop)
            fill = broker.close(last.ts, last.close, ExitReason.MANUAL.value)
            r_multiples.append(_r_multiple(fill, stop_distance))
            self.guard.record_close(state, fill.pnl, last.ts)
            self._journal(state)
            max_streak = max(max_streak, state.consecutive_losses)
            equity_curve[-1] = state.equity

        return self._metrics(candles, state, equity_curve, r_multiples, max_streak, start)

    def _minutes(self) -> float:
        return MINUTES[self.cfg.interval]

    def _metrics(self, candles, state: AccountState, curve: list[float], r_multiples: list[float],
                 max_streak: int, buy_start: float) -> BacktestResult:
        peak = curve[0]
        max_dd = 0.0
        for value in curve:
            peak = max(peak, value)
            max_dd = max(max_dd, (peak - value) / peak * 100 if peak > 0 else 100)
        returns = [(b - a) / a for a, b in zip(curve, curve[1:], strict=False) if a > 0]
        periods_per_year = 365 * 24 * 60 / self._minutes()
        if len(returns) > 1:
            mean = sum(returns) / len(returns)
            sd = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
            sharpe = mean / sd * math.sqrt(periods_per_year) if sd else 0.0
        else:
            sharpe = 0.0
        gross_win = sum(f.pnl for f in state.fills if f.reason != "entry" and f.pnl > 0)
        gross_loss = -sum(f.pnl for f in state.fills if f.reason != "entry" and f.pnl < 0)
        trades = state.trades
        ending = state.equity
        return BacktestResult(
            coin=self.cfg.coin, interval=self.cfg.interval, candles=len(candles),
            starting_equity=curve[0], ending_equity=ending,
            total_return_pct=(ending - curve[0]) / curve[0] * 100,
            buy_hold_return_pct=(candles[-1].close - buy_start) / buy_start * 100,
            max_drawdown_pct=max_dd, sharpe=sharpe, trades=trades,
            wins=state.wins, losses=state.losses,
            win_rate_pct=(state.wins / trades * 100) if trades else 0.0,
            profit_factor=(gross_win / gross_loss) if gross_loss else (math.inf if gross_win else 0.0),
            expectancy=(sum(r_multiples) / len(r_multiples)) if r_multiples else 0.0,
            avg_r=(sum(r_multiples) / len(r_multiples)) if r_multiples else 0.0,
            fees_paid=state.fees_paid, max_consecutive_losses=max_streak,
            halted=state.halted_reason, equity_curve=curve,
        )


def result_dict(result: BacktestResult) -> dict:
    data = asdict(result)
    if math.isinf(data["profit_factor"]):
        data["profit_factor"] = "inf"
    return data

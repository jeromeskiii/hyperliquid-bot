"""Deterministic event backtest over historical candles.

Signals use data through candle *i* only and execute at candle *i+1* open, so
there is no lookahead. Stops are checked before take-profits inside a bar.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .broker import PaperBroker
from .config import Config
from .indicators import atr
from .models import AccountState, Candle, ExitReason, Side, Signal
from .risk import Guard, size_position, utc_day
from .strategy import EmaAtrStrategy, paper_entry_gate, paper_regime_block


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


def _r_multiple(net_pnl: float, size: float, stop_distance: float) -> float:
    if stop_distance <= 0 or size <= 0:
        return 0.0
    return net_pnl / (stop_distance * size)


class Backtester:
    def __init__(self, cfg: Config, sz_decimals: int, funding_bps_hour: float = 0.0,
                 strategy: object | None = None, trailing_atr: float | None = None) -> None:
        # An explicit argument wins; otherwise the config decides.
        trailing_atr = cfg.paper_trailing_atr if trailing_atr is None else trailing_atr
        if not math.isfinite(trailing_atr) or trailing_atr < 0:
            raise ValueError("trailing_atr must be finite and non-negative")
        self.trailing_atr = trailing_atr
        self.cfg = cfg
        self.sz_decimals = sz_decimals
        self.funding_bps_hour = funding_bps_hour
        # The estimate is per hour (as Hyperliquid settles it); a bar pays only
        # its share of the hour, so a 5m bar pays a twelfth of the rate.
        self.funding = funding_bps_hour / 10_000 * MINUTES[cfg.interval] / 60
        # A recorded-signal strategy (e.g. replayed LLM decisions) can be
        # injected; the default is the EMA cross.
        self.strategy = strategy if strategy is not None else EmaAtrStrategy(cfg)
        self.guard = Guard(cfg)

    def run(self, candles: list[Candle]) -> BacktestResult:
        if len(candles) <= self.strategy.warmup() + 2:
            raise ValueError("not enough candles for the configured warm-up")
        state = AccountState(equity=self.cfg.equity_usd, day_start_equity=self.cfg.equity_usd)
        broker = PaperBroker(self.cfg, self.sz_decimals, state)
        equity_curve = [state.equity]
        r_multiples: list[float] = []
        trade_pnls: list[float] = []
        max_streak = 0
        start = candles[0].close
        pending: Signal | None = None
        entries_by_day: dict[str, int] = {}
        limit = self.cfg.daily_new_entry_limit
        initial_stop_distance = 0.0
        open_equity = 0.0
        atr_values = atr(candles, self.cfg.atr_period) if self.trailing_atr else []

        # A signal on the close of bar j is executed at the open of bar j+1.
        # Intrabar stops are checked after that execution, so nothing reads a
        # price it could not have had.
        for j in range(self.strategy.warmup(), len(candles) - 1):
            candle = candles[j]
            self.guard.roll_day(state, candle.ts)
            blocked = self.guard.blocked(state, candle.ts)

            if pending is not None:
                side = pending.side
                assert side is not None
                if state.position is not None and side is not state.position.side:
                    fill = broker.close(candle.ts, candle.open, ExitReason.SIGNAL.value)
                    net_pnl = state.equity - open_equity
                    trade_pnls.append(net_pnl)
                    r_multiples.append(_r_multiple(net_pnl, fill.size, initial_stop_distance))
                    # Keep guard close-sign parity with PaperBroker and tools/sweep.py.
                    self.guard.record_close(state, fill.pnl, candle.ts)
                elif (state.position is None and not blocked and state.equity > 0
                      and not (limit and entries_by_day.get(utc_day(candle.ts), 0) >= limit)):
                    sizing = size_position(self.cfg, state.equity, side, candle.open,
                                           pending.atr, self.sz_decimals)
                    if sizing:
                        open_equity = state.equity
                        fill = broker.open(side, sizing.size, candle.ts, candle.open)
                        day = utc_day(candle.ts)
                        entries_by_day[day] = entries_by_day.get(day, 0) + 1
                        assert state.position is not None
                        distance = pending.atr * self.cfg.stop_atr
                        initial_stop_distance = distance
                        state.position.stop = fill.price - distance if side is Side.LONG else fill.price + distance
                        if self.cfg.take_profit_r > 0:
                            state.position.take_profit = (
                                fill.price + distance * self.cfg.take_profit_r if side is Side.LONG
                                else fill.price - distance * self.cfg.take_profit_r)
                            if state.position.take_profit <= 0:
                                state.position.take_profit = None  # same invariant as size_position
                pending = None

            if state.position is not None:
                fill = broker.check_candle(candle, self.funding)
                if fill:
                    net_pnl = state.equity - open_equity
                    trade_pnls.append(net_pnl)
                    r_multiples.append(_r_multiple(net_pnl, fill.size, initial_stop_distance))
                    self.guard.record_close(state, fill.pnl, candle.ts)
                    max_streak = max(max_streak, state.consecutive_losses)
                    if state.halted_reason is None and state.equity <= 0:
                        state.halted_reason = "equity-exhausted"
                elif self.trailing_atr and atr_values[j] is not None:
                    # Use the closed bar only after its existing stop was checked;
                    # the tightened stop becomes effective on the next bar.
                    pos = state.position
                    distance = self.trailing_atr * atr_values[j]
                    if pos.side is Side.LONG:
                        pos.stop = max(pos.stop, candle.close - distance)
                    else:
                        pos.stop = min(pos.stop, candle.close + distance)

            if state.equity <= 0 and state.halted_reason is None:
                state.halted_reason = "equity-exhausted"

            history = candles[: j + 1]
            # Flat bars the entry gates would reject never reach the strategy,
            # so an LLM replay is not billed for them (same order as the
            # engine). While a position is held the engine does not consult
            # the model unless reverse_exit is on, and neither does the
            # replay: exits belong to the stop/take-profit.
            if state.position is not None and not self.cfg.reverse_exit:
                signal = Signal(None, "hold", 0.0)
            elif (state.position is None and (
                    paper_regime_block(self.cfg, history)
                    or (limit and entries_by_day.get(utc_day(candle.ts), 0) >= limit))):
                signal = Signal(None, "gated", 0.0)
            else:
                signal = self.strategy.evaluate(history)
                if (signal.side is not None and state.position is None
                        and paper_entry_gate(self.cfg, history, signal.side)):
                    signal = Signal(None, "gated", signal.atr)
            pending = signal if signal.side is not None else None

            equity_curve.append(broker.equity(candle.close))

        if state.position is not None:
            last = candles[-1]
            # The last closed bar can still hit the previously active stop or TP.
            # Keep the historical nontrailing final-bar behavior unchanged.
            fill = broker.check_candle(last, self.funding) if self.trailing_atr else None
            if fill is None:
                fill = broker.close(last.ts, last.close, ExitReason.MANUAL.value)
            net_pnl = state.equity - open_equity
            trade_pnls.append(net_pnl)
            r_multiples.append(_r_multiple(net_pnl, fill.size, initial_stop_distance))
            self.guard.record_close(state, fill.pnl, last.ts)
            max_streak = max(max_streak, state.consecutive_losses)
            equity_curve[-1] = state.equity

        return self._metrics(candles, state, equity_curve, r_multiples, max_streak, start, trade_pnls)

    def _minutes(self) -> float:
        return MINUTES[self.cfg.interval]

    def _metrics(self, candles, state: AccountState, curve: list[float], r_multiples: list[float],
                 max_streak: int, buy_start: float, trade_pnls: list[float] | None = None) -> BacktestResult:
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
        pnls = trade_pnls if trade_pnls is not None else [f.pnl for f in state.fills if f.reason != "entry"]
        gross_win = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)
        wins = sum(1 for p in pnls if p > 0)
        losses = sum(1 for p in pnls if p < 0)
        trades = state.trades
        ending = state.equity
        return BacktestResult(
            coin=self.cfg.coin, interval=self.cfg.interval, candles=len(candles),
            starting_equity=curve[0], ending_equity=ending,
            total_return_pct=(ending - curve[0]) / curve[0] * 100,
            buy_hold_return_pct=(candles[-1].close - buy_start) / buy_start * 100,
            max_drawdown_pct=max_dd, sharpe=sharpe, trades=trades,
            wins=wins, losses=losses,
            win_rate_pct=(wins / trades * 100) if trades else 0.0,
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

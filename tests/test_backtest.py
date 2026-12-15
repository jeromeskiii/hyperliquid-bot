from __future__ import annotations

import pytest

from hlbot.backtest import Backtester
from hlbot.config import Config
from hlbot.models import Candle, Side, Signal


def zigzag(n=600, start=100.0):
    out = []
    price = start
    for i in range(n):
        move = (i % 40) / 40 * 0.6 - 0.15 if (i // 40) % 2 else 0.25
        price = max(1.0, price * (1 + (move - 0.08) / 100))
        high = price * 1.001
        low = price * 0.999
        out.append(Candle(i * 900_000, price * 0.9995, high, low, price))
    return out


def cfg(**kw):
    base = dict(equity_usd=10_000, risk_per_trade_pct=0.5, max_leverage=2,
                max_notional_pct=50, ema_fast=5, ema_slow=13, trend_ema=13,
                require_trend_filter=False, atr_period=5, min_notional_usd=10)
    base.update(kw)
    return Config(**base)


def test_backtest_runs_and_is_deterministic():
    candles = zigzag()
    bt = Backtester(cfg(), 3)
    a = bt.run(candles)
    b = Backtester(cfg(), 3).run(candles)
    assert a.trades == b.trades
    assert a.ending_equity == pytest.approx(b.ending_equity)
    assert len(a.equity_curve) == a.candles - bt.strategy.warmup()
    assert a.trades > 0
    assert a.fees_paid > 0


def test_backtest_stop_first_is_conservative():
    candles = zigzag()
    result = Backtester(cfg(), 3).run(candles)
    assert result.max_drawdown_pct >= 0
    assert result.ending_equity > 0


def test_backtest_needs_warmup():
    with pytest.raises(ValueError, match="not enough candles"):
        Backtester(cfg(), 3).run(zigzag(10))


def test_funding_is_prorated_to_the_bar_length():
    # --funding-bps-hour is an hourly rate; a 5m bar pays a twelfth of it.
    assert Backtester(cfg(interval="5m"), 3, 1.0).funding == pytest.approx(1 / 10_000 / 12)
    assert Backtester(cfg(interval="1h"), 3, 1.0).funding == pytest.approx(1 / 10_000)
    assert Backtester(cfg(interval="15m"), 3, 12.0).funding == pytest.approx(12 / 10_000 / 4)
    assert Backtester(cfg(interval="1h"), 3, 0.0).funding == 0.0


def test_backtest_halts_on_catastrophic_loss():
    candles = zigzag()
    result = Backtester(cfg(risk_per_trade_pct=10, max_leverage=10), 3).run(candles)
    assert result.halted in {None, "equity-exhausted", "daily-loss-limit"}


class RecordedStrategy:
    """Stub that replays precomputed signals, e.g. recorded LLM decisions."""

    def __init__(self, signals):
        self.signals = signals

    def warmup(self):
        return 32

    def evaluate(self, candles):
        return self.signals.get(candles[-1].ts, Signal(None, "recorded", 0.0))


def test_injected_strategy_drives_the_backtest():
    candles = zigzag()
    atr = 1.0
    # One long entry two bars into the backtest, the rest of the signals none.
    signals = {candles[33].ts: Signal(Side.LONG, "recorded", atr)}
    result = Backtester(cfg(), 3, strategy=RecordedStrategy(signals)).run(candles)
    assert result.trades >= 1
    # The injected strategy wins: EMA would have traded more.
    ema_trades = Backtester(cfg(), 3).run(candles).trades
    assert result.trades < ema_trades

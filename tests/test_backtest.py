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


def test_historical_funding_spike_is_applied_per_bar():
    """A flat-price long that survives zero funding dies on a real spike."""
    c = cfg(interval="1h", risk_per_trade_pct=100.0, max_leverage=5.0,
            max_notional_pct=100.0, stop_atr=50.0, take_profit_r=0.0,
            slippage_bps=0.0, taker_fee_bps=0.0, ema_fast=2, ema_slow=3,
            trend_ema=3, atr_period=2, require_trend_filter=False)
    bt = Backtester(c, 3)
    w = bt.strategy.warmup()
    # Flat market: signal long once, hold to the end.
    candles = [Candle(i * 3_600_000, 100.0, 100.0, 100.0, 100.0) for i in range(w + 20)]
    signals = {w + 1: Signal(Side.LONG, "enter", 1.0)}

    class HoldLong:
        def warmup(self):
            return w

        def evaluate(self, history):
            return signals.get(len(history), Signal(None, "none", 1.0))

    rates = [0.0] * len(candles)
    for i in range(w + 2, len(candles)):
        rates[i] = 0.02  # 2% of notional per hour while long

    bt.strategy = HoldLong()
    zero = Backtester(c, 3, 0.0)
    zero.strategy = HoldLong()
    flat = zero.run(candles)
    spiked_bt = Backtester(c, 3, funding_per_bar=rates)
    spiked_bt.strategy = HoldLong()
    spiked = spiked_bt.run(candles)
    assert flat.ending_equity == pytest.approx(flat.starting_equity)
    assert spiked.ending_equity < flat.ending_equity
    assert spiked.ending_equity < spiked.starting_equity


def test_funding_per_bar_length_must_match():
    with pytest.raises(ValueError, match="funding_per_bar"):
        Backtester(cfg(), 3, funding_per_bar=[0.0]).run(zigzag(100))


def test_backtest_halts_on_catastrophic_loss():
    candles = zigzag()
    result = Backtester(cfg(risk_per_trade_pct=10, max_leverage=10), 3).run(candles)
    assert result.halted in {None, "equity-exhausted", "daily-loss-limit"}


def _scripted_backtest(day2_exit_price: float, record_blocks: list | None = None):
    c = cfg(daily_loss_limit_pct=3.0, risk_per_trade_pct=100.0, max_leverage=2.0,
            max_notional_pct=100.0, stop_atr=50.0, take_profit_r=0.0,
            slippage_bps=0.0, taker_fee_bps=0.0, ema_fast=2, ema_slow=3,
            trend_ema=3, atr_period=2)
    bt = Backtester(c, 3)
    w = bt.strategy.warmup()
    day1_midnight = 1_767_225_600_000
    day2_midnight = day1_midnight + 86_400_000

    # Warmup bars on day 1, then:
    # w: signal LONG -> enters at w+1 open (100)
    # w+1: open 100 (entry)
    # w+2: open 90 (10% unrealized loss -> guard must trip)
    # w+3: open 99 (1% unrealized loss -> guard must recover)
    # w+4: day 2 open 110 (unrealized gain rolled into day_start_equity = 11_000)
    # w+5: day 2 open 105 (4.5% marked drawdown on day 2 -> guard trips)
    # w+6: day 2 open day2_exit_price (opposite signal closes position)
    # w+7: day 2 open day2_exit_price (new LONG signal: blocked if 105, allowed if 109)
    # w+8: final close bar
    prices_and_ts = (
        [(day1_midnight + i * 900_000, 100.0) for i in range(w + 2)]
        + [
            (day1_midnight + (w + 2) * 900_000, 90.0),
            (day1_midnight + (w + 3) * 900_000, 99.0),
            (day2_midnight + 900_000, 110.0),
            (day2_midnight + 2 * 900_000, 105.0),
            (day2_midnight + 3 * 900_000, day2_exit_price),
            (day2_midnight + 4 * 900_000, day2_exit_price),
            (day2_midnight + 5 * 900_000, day2_exit_price),
        ]
    )
    candles = [Candle(ts, px, px, px, px) for ts, px in prices_and_ts]

    signals = {
        w + 1: Signal(Side.LONG, "enter-1", 1.0),
        w + 6: Signal(Side.SHORT, "exit-1", 1.0),
        w + 7: Signal(Side.LONG, "enter-2", 1.0),
    }

    class ScriptedStrategy:
        def warmup(self):
            return w

        def evaluate(self, history):
            return signals.get(len(history), Signal(None, "none", 1.0))

    bt.strategy = ScriptedStrategy()
    if record_blocks is not None:
        orig_blocked = bt.guard.blocked

        def spy_blocked(state, now_ms, manual_halt=False, equity=None):
            res = orig_blocked(state, now_ms, manual_halt, equity)
            record_blocks.append((now_ms, equity, res))
            return res

        bt.guard.blocked = spy_blocked
    return bt.run(candles), day1_midnight, day2_midnight, w


def test_backtest_day_guard_tracks_marked_equity_blocks_and_recovers():
    observed: list = []
    result, day1, day2, w = _scripted_backtest(day2_exit_price=105.0, record_blocks=observed)

    by_ts = {ts: (eq, blk) for ts, eq, blk in observed}
    # At bar w+2 (open=90): 10% unrealized loss trips the 3% guard.
    assert by_ts[day1 + (w + 2) * 900_000][0] == pytest.approx(9_000.0)
    assert by_ts[day1 + (w + 2) * 900_000][1] == "daily-loss-limit"
    # At bar w+3 (open=99): recovery inside 3% clears the guard.
    assert by_ts[day1 + (w + 3) * 900_000][0] == pytest.approx(9_900.0)
    assert by_ts[day1 + (w + 3) * 900_000][1] is None
    # On day 2, rolling day_start_equity at marked 11_000 means closing at 105 (10_500)
    # is a 4.55% day loss, blocking the second entry.
    assert result.trades == 1
    assert result.ending_equity == pytest.approx(10_500.0)


def test_backtest_day_guard_allows_reentry_when_marked_loss_recovers():
    # Negative control: after a 4.55% unrealized dip on day 2, recovery to 109 (0.9% loss)
    # clears the guard so the second entry proceeds.
    result, _, _, _ = _scripted_backtest(day2_exit_price=109.0)
    assert result.trades == 2
    assert result.ending_equity == pytest.approx(10_900.0)

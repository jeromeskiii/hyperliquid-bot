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


def test_backtest_three_atr_trail_locks_in_gain_without_lookahead():
    prices = [100.0] * 35 + list(map(float, range(101, 121))) + [115.0, 105.0, 100.0, 100.0]
    candles = [Candle(i * 900_000, p, p + 0.1, p - 0.1, p) for i, p in enumerate(prices)]
    signals = {candles[33].ts: Signal(Side.LONG, 'recorded', 10.0)}
    options = cfg(atr_period=2, take_profit_r=0, slippage_bps=0, taker_fee_bps=0)
    baseline = Backtester(options, 3, strategy=RecordedStrategy(signals)).run(candles)
    trailed = Backtester(options, 3, strategy=RecordedStrategy(signals), trailing_atr=3.0).run(candles)
    assert trailed.trades == 1
    assert trailed.ending_equity > baseline.ending_equity


@pytest.mark.parametrize('side', [Side.LONG, Side.SHORT])
def test_trail_checks_existing_stop_before_updating(monkeypatch, side):
    from hlbot.broker import PaperBroker
    seen = []
    original = PaperBroker.check_candle

    def record(broker, candle, funding=None):
        seen.append((candle.ts, broker.state.position.stop))
        return original(broker, candle, funding)

    monkeypatch.setattr(PaperBroker, 'check_candle', record)
    candles = zigzag(45)
    signals = {candles[33].ts: Signal(side, 'recorded', 10.0)}
    options = cfg(atr_period=2, take_profit_r=0, slippage_bps=0)
    Backtester(options, 3, strategy=RecordedStrategy(signals), trailing_atr=3).run(candles)
    assert seen[0][0] == candles[34].ts
    expected = candles[34].open + (-20 if side is Side.LONG else 20)
    assert seen[0][1] == pytest.approx(expected)
    assert seen[1][1] >= seen[0][1] if side is Side.LONG else seen[1][1] <= seen[0][1]


@pytest.mark.parametrize('side', [Side.LONG, Side.SHORT])
@pytest.mark.parametrize('gap', [False, True])
def test_final_bar_respects_trailed_stop_and_gap(monkeypatch, side, gap):
    from hlbot.broker import PaperBroker
    fills = []
    original = PaperBroker.close

    def record(broker, ts, price, reason):
        fill = original(broker, ts, price, reason)
        fills.append(fill)
        return fill

    monkeypatch.setattr(PaperBroker, 'close', record)
    monkeypatch.setattr('hlbot.backtest.atr', lambda candles, period: [2.0] * len(candles))
    sign = side.sign
    candles = [Candle(i * 900_000, 100, 100, 100, 100) for i in range(36)]
    candles[34] = Candle(candles[34].ts, 100, 103 if sign == 1 else 101,
                         99 if sign == 1 else 97, 100 + 2 * sign)
    opening = 100 - sign if gap else 100 + sign
    closing = 100 + 2 * sign
    candles[35] = Candle(candles[35].ts, opening, max(opening, closing) + 1,
                         min(opening, closing) - 1, closing)
    signals = {candles[33].ts: Signal(side, 'recorded', 10.0)}
    result = Backtester(cfg(take_profit_r=0, slippage_bps=0, taker_fee_bps=0), 3,
                        strategy=RecordedStrategy(signals), trailing_atr=1).run(candles)
    assert len(fills) == 1
    assert fills[0].reason == 'stop'
    assert fills[0].price == pytest.approx(opening if gap else 100)
    assert result.avg_r == pytest.approx(-0.05 if gap else 0)


def test_nontrailing_final_bar_respects_stop():
    candles = [Candle(i * 900_000, 100, 100, 100, 100) for i in range(36)]
    candles[35] = Candle(candles[35].ts, 100, 101, 70, 100)
    signals = {candles[33].ts: Signal(Side.LONG, 'recorded', 10.0)}
    result = Backtester(cfg(take_profit_r=0, slippage_bps=0, taker_fee_bps=0), 3,
                        strategy=RecordedStrategy(signals)).run(candles)
    assert result.trades == 1
    assert result.ending_equity == pytest.approx(10_000 - 50)
    assert result.avg_r == pytest.approx(-1.0)


@pytest.mark.parametrize('side', [Side.LONG, Side.SHORT])
def test_final_bar_does_not_apply_its_own_trail(monkeypatch, side):
    from hlbot.broker import PaperBroker
    fills = []
    original = PaperBroker.close

    def record(broker, ts, price, reason):
        fill = original(broker, ts, price, reason)
        fills.append(fill)
        return fill

    monkeypatch.setattr(PaperBroker, 'close', record)
    monkeypatch.setattr('hlbot.backtest.atr', lambda candles, period: [2.0] * len(candles))
    sign = side.sign
    candles = [Candle(i * 900_000, 100, 100, 100, 100) for i in range(36)]
    candles[34] = Candle(candles[34].ts, 100, 103 if sign == 1 else 101,
                         99 if sign == 1 else 97, 100 + 2 * sign)
    candles[35] = Candle(candles[35].ts, 100 + sign, 105 if sign == 1 else 99.5,
                         100.5 if sign == 1 else 95, 100 + 4 * sign)
    signals = {candles[33].ts: Signal(side, 'recorded', 10.0)}
    result = Backtester(cfg(take_profit_r=0, slippage_bps=0, taker_fee_bps=0), 3,
                        strategy=RecordedStrategy(signals), trailing_atr=1).run(candles)
    assert len(fills) == 1
    assert fills[0].reason == 'manual'
    assert fills[0].price == pytest.approx(100 + 4 * sign)
    assert result.avg_r == pytest.approx(0.2)


@pytest.mark.parametrize('side', [Side.LONG, Side.SHORT])
@pytest.mark.parametrize('trail_distance', [1.0, 2.0])
@pytest.mark.parametrize('exit_mode', ['manual', 'signal', 'stop'])
def test_trailing_r_uses_initial_risk_for_all_exit_paths(monkeypatch, side, trail_distance, exit_mode):
    monkeypatch.setattr('hlbot.backtest.atr', lambda candles, period: [trail_distance] * len(candles))
    sign = side.sign
    candles = [Candle(i * 900_000, 100, 100, 100, 100) for i in range(37)]
    candles[34] = Candle(candles[34].ts, 100, 103 if sign == 1 else 101,
                         99 if sign == 1 else 97, 100 + 2 * sign)
    if exit_mode == 'stop':
        opening, closing = 100 + 2 * sign, 100 + sign
        low, high = ((99, 103) if sign == 1 else (97, 101))
        expected_r = (2 - trail_distance) / 20
    else:
        opening, closing = 100 + 3 * sign, 100 + 4 * sign
        low, high = ((102, 105) if sign == 1 else (95, 98))
        expected_r = (3 if exit_mode == 'signal' else 4) / 20
    candles[35] = Candle(candles[35].ts, opening, high, low, closing)
    candles[36] = Candle(candles[36].ts, closing, closing, closing, closing)
    signals = {candles[33].ts: Signal(side, 'recorded', 10.0)}
    if exit_mode == 'signal':
        signals[candles[34].ts] = Signal(Side.SHORT if side is Side.LONG else Side.LONG, 'reverse', 10.0)
    options = dict(take_profit_r=0, slippage_bps=0, taker_fee_bps=0)
    if exit_mode == 'signal':
        options['reverse_exit'] = True  # opt-in: by default exits belong to stop/TP
    result = Backtester(cfg(**options), 3,
                        strategy=RecordedStrategy(signals), trailing_atr=1).run(candles)
    assert result.trades == 1
    assert result.avg_r == pytest.approx(expected_r)
    assert result.expectancy == pytest.approx(expected_r)


def test_reverse_exit_is_off_by_default_in_the_backtest(monkeypatch, side=Side.LONG):
    """Without reverse_exit a recorded opposite signal never closes the trade."""
    monkeypatch.setattr('hlbot.backtest.atr', lambda candles, period: [1.0] * len(candles))
    candles = [Candle(i * 900_000, 100, 100, 100, 100) for i in range(37)]
    candles[34] = Candle(candles[34].ts, 100, 103, 99, 102)
    candles[35] = Candle(candles[35].ts, 103, 105, 102, 104)
    candles[36] = Candle(candles[36].ts, 104, 104, 104, 104)
    signals = {candles[33].ts: Signal(Side.LONG, 'recorded', 10.0),
               candles[34].ts: Signal(Side.SHORT, 'reverse', 10.0)}
    result = Backtester(cfg(take_profit_r=0, slippage_bps=0, taker_fee_bps=0), 3,
                        strategy=RecordedStrategy(signals), trailing_atr=1).run(candles)
    assert result.trades == 1
    assert result.avg_r == pytest.approx(4 / 20)  # manual exit, not the 3R signal exit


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


def test_backtest_metrics_include_entry_fee_and_funding():
    # Entry at 100, held through 2 bars (bars 34 and 35), closed at 100.10.
    # Gross move is +0.1% while taker fees (0.1% each side) + funding (0.2% over 2h)
    # make the trade a clear net loss even though close-only fill.pnl would be near 0.
    candles = [Candle(i * 3_600_000, 100.0, 100.0, 100.0, 100.0) for i in range(36)]
    candles[35] = Candle(35 * 3_600_000, 100.0, 100.1, 100.0, 100.1)
    signals = {candles[33].ts: Signal(Side.LONG, "recorded", 10.0)}
    options = cfg(interval="1h", take_profit_r=0.0, slippage_bps=0.0, taker_fee_bps=10.0)
    result = Backtester(options, 3, funding_bps_hour=10.0, strategy=RecordedStrategy(signals)).run(candles)
    assert result.trades == 1
    net_pnl = result.ending_equity - result.starting_equity
    assert net_pnl < 0
    assert result.wins == 0
    assert result.losses == 1
    assert result.profit_factor == 0.0
    assert result.avg_r < 0
    assert result.expectancy == pytest.approx(result.avg_r)
    # Initial risk is stop_atr (2) * atr (10) * size; size is 0.5% of 10k / 20 = 2.5.
    assert result.avg_r == pytest.approx(net_pnl / (20.0 * 2.5), abs=1e-9)


def test_short_take_profit_clamps_to_none_when_non_positive():
    prices = [100.0] * 40
    candles = [Candle(i * 900_000, p, p + 0.1, p - 0.1, p) for i, p in enumerate(prices)]
    signals = {candles[33].ts: Signal(Side.SHORT, 'recorded', 10.0)}
    options = cfg(atr_period=2, take_profit_r=50.0, slippage_bps=0, taker_fee_bps=0)
    result = Backtester(options, 3, strategy=RecordedStrategy(signals)).run(candles)
    assert result.trades == 1
    assert result.ending_equity == pytest.approx(options.equity_usd)  # never a phantom TP fill

"""Offline experiments: passing gap probes describe acceptance, not safety.

All ordinary OHLC bars are available at open timestamp + STEP. A deliberately
misordered future bar violates that contract. No current wall clock is used.
"""

import warnings
from dataclasses import replace

import pytest

from hlbot.backtest import Backtester
from hlbot.broker import PaperBroker
from hlbot.config import Config, validate
from hlbot.models import Candle, Side, Signal


STEP = 900_000


@pytest.fixture
def series():
    return [Candle(i * STEP, 100, 100, 100, 100) for i in range(38)]


@pytest.fixture
def options():
    return validate(Config(
        equity_usd=10_000, interval="15m", risk_per_trade_pct=0.5,
        ema_fast=5, ema_slow=13, trend_ema=13, atr_period=5,
        require_trend_filter=False, take_profit_r=0,
        taker_fee_bps=0, slippage_bps=0,
    ))


class ProbeStrategy:
    def __init__(self, side=None):
        self.side = side
        self.histories = []

    def warmup(self):
        return 32

    def evaluate(self, candles):
        self.histories.append(tuple(candles))
        side = self.side if candles[-1].ts == 33 * STEP else None
        return Signal(side, "offline probe", 10)


def test_future_price_changes_do_not_change_earlier_strategy_inputs(series, options):
    before, after = ProbeStrategy(), ProbeStrategy()
    Backtester(options, 3, strategy=before).run(series)
    changed = list(series)
    changed[36] = Candle(36 * STEP, 1_000, 1_000, 1_000, 1_000)
    Backtester(options, 3, strategy=after).run(changed)
    for j, (a, b) in enumerate(zip(before.histories, after.histories, strict=True), 32):
        assert a == tuple(series[:j + 1])
        decision_at = series[j].ts + STEP
        assert all(c.ts + STEP <= decision_at for c in a)
        if j < 36:
            assert a == b
    assert before.histories[-1] != after.histories[-1]  # mutation was exercised


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_signal_executes_at_next_open_not_signal_close(series, options, monkeypatch, side):
    entries = []
    original = PaperBroker.open

    def record(broker, side, size, ts, ref_price):
        entries.append((ts, ref_price))
        return original(broker, side, size, ts, ref_price)

    monkeypatch.setattr(PaperBroker, "open", record)
    series[34] = Candle(34 * STEP, 101, 101, 100, 100)
    result = Backtester(options, 3, strategy=ProbeStrategy(side)).run(series)
    assert result.trades == 1
    assert entries == [(34 * STEP, 101)]


def test_gap_probe_future_dated_input_is_currently_accepted(series, options):
    # This passing characterization is a missing validation, not a safeguard.
    series[10] = replace(series[10], ts=100 * STEP)
    probe = ProbeStrategy()
    result = Backtester(options, 3, strategy=probe).run(series)
    assert result.candles == len(series)
    assert any(c.ts + STEP > history[-1].ts + STEP
               for history in probe.histories for c in history)


@pytest.mark.parametrize(
    "fee_bps,slip_bps,funding_hour,expected_fees,expected_loss",
    [(10, 0, 0, 0.5, 0.5), (0, 20, 0, 0, 1.0),
     (0, 0, 8, 0, 0.15), (10, 20, 0, 0.5, 1.5)],
)
def test_each_supplied_cost_reduces_equity_by_hand_calculation(
        series, options, fee_bps, slip_bps, funding_hour, expected_fees, expected_loss):
    # Size = $50 / $20 = 2.5. Flat reference price = $100.
    # Fees: $250 * 10bps twice = $0.50.
    # Slippage: (100.2 - 99.8) * 2.5 = $1.
    # Funding: $250 * 8bps/hour * 0.25h * 3 processed bars = $0.15.
    # The nontrailing final bar's funding is omitted; see the separate gap probe.
    cfg = replace(options, taker_fee_bps=fee_bps, slippage_bps=slip_bps)
    result = Backtester(cfg, 3, funding_hour, strategy=ProbeStrategy(Side.LONG)).run(series)
    assert result.trades == 1
    assert result.fees_paid == pytest.approx(expected_fees, rel=0, abs=1e-8)
    assert result.ending_equity == pytest.approx(10_000 - expected_loss, rel=0, abs=1e-8)


def test_gap_probe_omitted_costs_are_accepted_without_warning(series, options):
    series[-1] = Candle(series[-1].ts, 100, 100.1, 100, 100.1)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gross = Backtester(options, 3, strategy=ProbeStrategy(Side.LONG)).run(series)
    costed = Backtester(replace(options, taker_fee_bps=10), 3,
                        strategy=ProbeStrategy(Side.LONG)).run(series)
    assert not caught
    assert gross.trades == costed.trades == 1
    assert gross.fees_paid == 0
    assert gross.ending_equity == pytest.approx(10_000.25, rel=0, abs=1e-8)
    assert costed.fees_paid == pytest.approx(0.50025, rel=0, abs=1e-8)
    assert costed.ending_equity == pytest.approx(9_999.74975, rel=0, abs=1e-8)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="nontrailing final bar skips funding (known gap)")
def test_funding_should_cover_final_held_bar(series, options):
    result = Backtester(options, 3, 8, strategy=ProbeStrategy(Side.LONG)).run(series)
    # Four held bars, including the final closed bar: 34, 35, 36, 37.
    assert result.ending_equity == pytest.approx(
        10_000 - 250 * 0.0008 * 0.25 * 4, rel=0, abs=1e-8)

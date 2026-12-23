from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import learn_sma_cross  # noqa: E402
from hlbot.models import Candle, Side  # noqa: E402

STEP = 900_000


def flat(n: int, price: float = 100.0, start: int = 0) -> list[Candle]:
    return [Candle((start + i) * STEP, price, price * 1.001, price * 0.999, price) for i in range(n)]


def ramp(n: int, start_price: float, step: float, start: int) -> list[Candle]:
    out = []
    for i in range(n):
        price = start_price + step * i
        out.append(Candle((start + i) * STEP, price, price * 1.002, price * 0.998, price))
    return out


def test_sma_is_none_until_enough_values():
    assert learn_sma_cross.sma([1.0, 2.0, 3.0, 4.0], 3) == [None, None, 2.0, 3.0]
    with pytest.raises(ValueError):
        learn_sma_cross.sma([1.0], 0)


def test_fast_slow_args_are_validated():
    with pytest.raises(ValueError):
        learn_sma_cross.SmaCrossStrategy(fast=4, slow=4)


def test_warmup_gate_returns_no_signal():
    strategy = learn_sma_cross.SmaCrossStrategy(fast=2, slow=4, atr_period=2)
    signal = strategy.evaluate(flat(strategy.warmup() - 1))
    assert signal.side is None and signal.reason == "warmup"


def test_cross_up_emits_long_once_on_the_cross_bar_only():
    strategy = learn_sma_cross.SmaCrossStrategy(fast=2, slow=4, atr_period=2)
    candles = flat(20) + ramp(5, 101.0, 1.0, start=20)
    signals = [strategy.evaluate(candles[:k + 1]) for k in range(len(candles))]
    sides = [s.side for s in signals]
    assert sides.index(Side.LONG) == 20  # first rising bar is the cross bar
    assert sides.count(Side.LONG) == 1   # no repeat while the uptrend continues
    assert all(s.atr > 0 for s in signals[20:])


def test_cross_down_emits_short_once_on_the_cross_bar_only():
    strategy = learn_sma_cross.SmaCrossStrategy(fast=2, slow=4, atr_period=2)
    candles = flat(20) + ramp(5, 99.0, -1.0, start=20)
    signals = [strategy.evaluate(candles[:k + 1]) for k in range(len(candles))]
    sides = [s.side for s in signals]
    assert sides.index(Side.SHORT) == 20
    assert sides.count(Side.SHORT) == 1

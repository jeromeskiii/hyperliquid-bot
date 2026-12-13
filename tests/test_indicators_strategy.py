from __future__ import annotations

import pytest

from hlbot.config import Config
from hlbot.indicators import atr, ema
from hlbot.models import Candle, Side
from hlbot.strategy import EmaAtrStrategy


def candles_from(closes, spread=1.0):
    return [Candle(i * 60_000, c, c + spread, c - spread, c) for i, c in enumerate(closes)]


def test_ema_matches_hand_calculation():
    out = ema([1, 2, 3, 4, 5, 6], 3)
    assert out[:2] == [None, None]
    assert out[2] == pytest.approx(2.0)
    assert out[3] == pytest.approx(3.0)
    assert out[4] == pytest.approx(4.0)


def test_ema_warmup_is_none():
    assert ema([1, 2], 5) == [None, None]


def test_atr_uses_previous_close_and_wilder():
    cs = [Candle(0, 10, 11, 9, 10), Candle(1, 10, 13, 10, 12), Candle(2, 12, 12, 9, 10)]
    out = atr(cs, 2)
    assert out[0] is None and out[1] is None
    assert out[2] == pytest.approx((3 + 3) / 2)


def test_atr_rejects_bad_period():
    with pytest.raises(ValueError):
        atr(candles_from([1, 2]), 0)


def cfg(**kw):
    base = dict(ema_fast=2, ema_slow=4, trend_ema=4, atr_period=2, require_trend_filter=False, min_notional_usd=10)
    base.update(kw)
    return Config(**base)


def test_no_signal_during_warmup():
    signal = EmaAtrStrategy(cfg()).evaluate(candles_from([100, 100, 100]))
    assert signal.side is None and signal.reason == "warmup"


def test_long_on_cross_up_and_short_on_cross_down():
    strategy = EmaAtrStrategy(cfg())
    closes = [100] * 8 + [101, 103, 106, 110, 115]
    sides = []
    for i in range(5, len(closes) + 1):
        sides.append(strategy.evaluate(candles_from(closes[:i])).side)
    assert Side.LONG in sides
    down = [100] * 8 + [99, 97, 94, 90, 85, 79]
    sides = []
    for i in range(5, len(down) + 1):
        sides.append(strategy.evaluate(candles_from(down[:i])).side)
    assert Side.SHORT in sides


def test_cross_is_required_not_continuation():
    strategy = EmaAtrStrategy(cfg())
    closes = [100] * 8 + [101, 103, 106, 110, 115, 121, 128]
    strategy.evaluate(candles_from(closes[:13]))
    assert strategy.evaluate(candles_from(closes)).side is None


def test_trend_filter_blocks_long_below_trend():
    strategy = EmaAtrStrategy(cfg(require_trend_filter=True, trend_ema=10, ema_fast=2, ema_slow=4))
    closes = list(range(200, 120, -4)) * 2 + [101, 104, 108, 113]
    signal = strategy.evaluate(candles_from(closes))
    assert signal.side is None
    assert signal.reason in {"long-against-trend", "no-cross", "warmup"}


def test_short_can_be_disabled():
    strategy = EmaAtrStrategy(cfg(allow_short=False))
    closes = [115, 112, 108, 103, 97, 90, 82, 74, 66]
    sides = [strategy.evaluate(candles_from(closes[:i])).side for i in range(5, len(closes) + 1)]
    assert Side.LONG not in sides
    assert Side.SHORT not in sides

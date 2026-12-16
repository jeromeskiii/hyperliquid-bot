from __future__ import annotations

import pytest

from hlbot.config import Config, ConfigError, validate
from hlbot.llm import LlmError, LlmStrategy, parse_decision
from hlbot.models import Candle, Side


def candles_from(closes, spread=1.0):
    return [Candle(i * 60_000, c, c + spread, c - spread, c) for i, c in enumerate(closes)]


class FakeClient:
    """Stands in for LlmClient.complete; records the prompts it saw."""

    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


# -- parsing ---------------------------------------------------------------

def test_parse_decision_long():
    side, conf, thesis = parse_decision('{"side": "long", "confidence": 0.8, "thesis": "breakout"}')
    assert side is Side.LONG
    assert conf == 0.8
    assert thesis == "breakout"


def test_parse_decision_tolerates_fences_and_none():
    side, conf, _ = parse_decision('```json\n{"side": "none", "confidence": 0.1}\n```')
    assert side is None
    assert conf == 0.1


@pytest.mark.parametrize("reply", [
    "I think we should go long",          # no JSON
    '{"side": "long", "confidence": 1.4}',  # confidence out of range
    '{"side": "long", "confidence": "x"}',  # non-numeric confidence
])
def test_parse_decision_malformed_raises(reply):
    with pytest.raises(LlmError):
        parse_decision(reply)


# -- strategy behaviour ----------------------------------------------------

def make_strategy(reply, **overrides):
    cfg = validate(Config(strategy="llm", **overrides))
    client = FakeClient(reply)
    return LlmStrategy(cfg, client), client


def test_warmup_returns_none_signal():
    strategy, _ = make_strategy('{"side": "long", "confidence": 0.9}')
    signal = strategy.evaluate(candles_from([100.0] * 10))
    assert signal.side is None
    assert signal.reason == "warmup"


@pytest.mark.parametrize("allow_short", [False, True])
def test_llm_long_proposal_becomes_signal(allow_short):
    strategy, _ = make_strategy('{"side": "long", "confidence": 0.9, "thesis": "edge"}',
                                allow_short=allow_short)
    signal = strategy.evaluate(candles_from([100.0 + i for i in range(40)]))
    assert signal.side is Side.LONG
    assert "edge" in signal.reason


@pytest.mark.parametrize("position,expected", [
    (None, None), (Side.SHORT, None), (Side.LONG, Side.SHORT),
])
def test_short_disabled_blocks_entries_but_allows_long_exit(position, expected):
    strategy, _ = make_strategy('{"side": "short", "confidence": 0.9}', allow_short=False)
    strategy.position_side = position
    assert strategy.evaluate(candles_from([100.0] * 40)).side is expected


def test_short_enabled_still_allows_entry():
    strategy, _ = make_strategy('{"side": "short", "confidence": 0.9}', allow_short=True)
    assert strategy.evaluate(candles_from([100.0] * 40)).side is Side.SHORT


def test_configured_atr_drives_signal_and_prompt():
    from hlbot.indicators import atr

    strategy, client = make_strategy('{"side": "long", "confidence": 0.9}', atr_period=3)
    candles = candles_from([100.0] * 40)
    candles[-1] = Candle(candles[-1].ts, 100.0, 110.0, 90.0, 100.0)
    signal = strategy.evaluate(candles)
    expected = atr(candles, 3)[-1]
    assert signal.atr == pytest.approx(expected)
    assert signal.atr != pytest.approx(atr(candles, 14)[-1])
    assert f"ATR3={expected:.6g}" in client.prompts[0]


def test_large_atr_period_waits_for_enough_history():
    strategy, client = make_strategy('{"side": "long", "confidence": 0.9}', atr_period=50)
    assert strategy.evaluate(candles_from([100.0] * 50)).reason == "warmup"
    assert not client.prompts
    signal = strategy.evaluate(candles_from([100.0] * 51))
    assert signal.side is Side.LONG
    assert signal.atr == pytest.approx(2.0)


def test_low_confidence_is_ignored():
    strategy, _ = make_strategy('{"side": "long", "confidence": 0.3}')
    signal = strategy.evaluate(candles_from([100.0] * 40))
    assert signal.side is None
    assert "0.30" in signal.reason


def test_llm_error_degrades_to_no_trade():
    strategy, _ = make_strategy(LlmError("boom"))
    signal = strategy.evaluate(candles_from([100.0] * 40))
    assert signal.side is None
    assert "llm-error" in signal.reason


def test_reply_is_cached_per_candle():
    strategy, client = make_strategy('{"side": "short", "confidence": 0.9}')
    candles = candles_from([100.0] * 40)
    strategy.evaluate(candles)
    strategy.evaluate(candles)  # same last candle ts: no second request
    assert len(client.prompts) == 1


def test_position_side_changes_invalidate_cache():
    strategy, client = make_strategy('{"side": "none", "confidence": 0.1}')
    candles = candles_from([100.0] * 40)
    strategy.evaluate(candles)
    strategy.position_side = Side.LONG
    strategy._cache.clear()  # engine does this on a position change
    strategy.evaluate(candles)
    assert len(client.prompts) == 2
    assert "holding long" in client.prompts[1]


def test_hold_decisions_are_logged():
    strategy, _ = make_strategy('{"side": "none", "confidence": 0.3, "thesis": "chop"}')
    lines = []
    strategy.log = lines.append
    strategy.evaluate(candles_from([100.0] * 40))
    assert len(lines) == 1
    assert "llm-none" in lines[0] and "chop" in lines[0]


def test_logged_once_per_candle():
    strategy, _ = make_strategy('{"side": "long", "confidence": 0.9}')
    lines = []
    strategy.log = lines.append
    candles = candles_from([100.0] * 40)
    strategy.evaluate(candles)
    strategy.evaluate(candles)
    assert len(lines) == 1


def test_llm_errors_are_logged():
    strategy, _ = make_strategy(LlmError("boom"))
    lines = []
    strategy.log = lines.append
    strategy.evaluate(candles_from([100.0] * 40))
    assert "llm-error" in lines[0]


# -- config validation -----------------------------------------------------

def test_llm_strategy_requires_key_fields():
    with pytest.raises(ConfigError, match="llm_model"):
        validate(Config(strategy="llm", llm_model=" "))


def test_llm_base_url_must_be_http():
    with pytest.raises(ConfigError, match="llm_base_url"):
        validate(Config(strategy="llm", llm_base_url="venice.ai"))


def test_default_strategy_is_ema():
    assert validate(Config()).strategy == "ema"

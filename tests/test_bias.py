from __future__ import annotations

import json

import pytest

from hlbot.api import ApiError
from hlbot.bias import BIAS_SYSTEM_PROMPT, Bias, BiasDesk, parse_bias
from hlbot.config import Config, ConfigError, validate
from hlbot.llm import LlmError, LlmStrategy, LlmUnavailable
from hlbot.models import Candle

H4 = 4 * 3_600_000
DAY = 86_400_000
NOW = 1_800_000_000_000
GOOD = ('{"bias": "bullish", "regime": "trend", "confidence": 0.7, '
        '"catalysts": ["funding crowded long", "1d close above EMA20"]}')


def series(step, count, end, base=100.0):
    return [Candle(end - step * (count - i), base + i * 0.1, base + i * 0.1 + 1,
                   base + i * 0.1 - 1, base + i * 0.1 + 0.2, 10.0) for i in range(count)]


class FakeInfo:
    def __init__(self, fail=False):
        self.fail = fail

    def candles(self, coin, interval, start, end):
        if self.fail:
            raise ApiError("down")
        step = H4 if interval == "4h" else DAY
        return series(step, 60, end)

    def asset_ctxs(self):
        return {"SOL": {"funding": "0.0000125", "openInterest": "1000", "premium": "0.0001"}}

    def funding_history(self, coin, start, end=None):
        return [(start + 1, 0.00001), (start + 2, 0.00003)]


class FakeClient:
    def __init__(self, reply=GOOD):
        self.reply = reply
        self.calls = []
        self.last_usage = {"prompt_tokens": 1000, "completion_tokens": 50}

    def complete(self, prompt, system_prompt=None):
        self.calls.append((prompt, system_prompt))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def cfg(**kw):
    base = dict(strategy="llm", coin="SOL", ema_fast=5, ema_slow=13, trend_ema=13,
                bias_source="builtin", llm_price_in_usd_per_mtok=1.0,
                llm_price_out_usd_per_mtok=1.0)
    base.update(kw)
    return validate(Config(**base))


def desk(tmp_path, client=None, info=None, **kw):
    return BiasDesk(cfg(**kw), tmp_path / "bias.json", info or FakeInfo(),
                    client or FakeClient())


# -- parsing ---------------------------------------------------------------

def test_parse_bias_valid_and_clipped():
    bias = parse_bias('```json\n' + GOOD + '\n```', 5)
    assert (bias.bias, bias.regime, bias.confidence, bias.ts) == ("bullish", "trend", 0.7, 5)
    assert bias.catalysts == ["funding crowded long", "1d close above EMA20"]
    many = parse_bias(json.dumps({"bias": "NEUTRAL", "regime": "range", "confidence": 0.4,
                                  "catalysts": [f"c{i}" for i in range(9)]}), 0)
    assert many.bias == "neutral" and len(many.catalysts) == 5


@pytest.mark.parametrize("reply", [
    "bullish I think",
    '{"bias": "up", "regime": "trend", "confidence": 0.5}',
    '{"bias": "bullish", "regime": "chop", "confidence": 0.5}',
    '{"bias": "bullish", "regime": "trend", "confidence": 1.5}',
    '{"bias": "bullish", "regime": "trend", "confidence": "x"}',
    '{"bias": "bullish", "regime": "trend", "confidence": 0.5, "catalysts": "news"}',
])
def test_parse_bias_rejects_malformed(reply):
    with pytest.raises(ValueError):
        parse_bias(reply, 0)


# -- desk ------------------------------------------------------------------

def test_refresh_writes_read_and_logs_cost(tmp_path):
    d = desk(tmp_path)
    bias = d.refresh(NOW)
    assert bias and bias.bias == "bullish"
    prompt, system = d.client.calls[0]
    assert system == BIAS_SYSTEM_PROMPT
    assert "4h candles" in prompt and "1d candles" in prompt and "avg_funding_72h" in prompt
    assert json.loads((tmp_path / "bias.json").read_text())["ts"] == NOW
    log = json.loads((tmp_path / "bias_log.jsonl").read_text().splitlines()[0])
    assert log["in_tokens"] == 1000 and log["est_usd"] == pytest.approx(0.00105)
    assert d.calls == 1


def test_refresh_respects_interval_and_force(tmp_path):
    d = desk(tmp_path)
    d.refresh(NOW)
    d.refresh(NOW + 60_000)
    assert len(d.client.calls) == 1
    d.refresh(NOW + 241 * 60_000)
    assert len(d.client.calls) == 2
    d.refresh(NOW + 242 * 60_000, force=True)
    assert len(d.client.calls) == 3


def test_failure_keeps_prior_read_and_does_not_storm(tmp_path):
    d = desk(tmp_path)
    d.refresh(NOW)
    d.client.reply = LlmError("boom")
    later = NOW + 241 * 60_000
    kept = d.refresh(later)
    assert kept and kept.ts == NOW
    d.refresh(later + 60_000)
    assert len(d.client.calls) == 2  # one failed attempt, then waits a window


@pytest.mark.parametrize("error", [ApiError("down"), ValueError("x")])
def test_data_or_parse_failure_is_swallowed(tmp_path, error):
    info = FakeInfo(fail=isinstance(error, ApiError))
    client = FakeClient(reply="not json")
    assert desk(tmp_path, client, info).refresh(NOW) is None


def test_llm_unavailable_escapes(tmp_path):
    d = desk(tmp_path, FakeClient(LlmUnavailable("restart")))
    with pytest.raises(LlmUnavailable):
        d.refresh(NOW)


def test_stale_read_is_not_served(tmp_path):
    d = desk(tmp_path)
    d.refresh(NOW)
    assert d.current(NOW + 700 * 60_000) is not None
    assert d.current(NOW + 721 * 60_000) is None


def test_file_source_reads_external_writer_and_never_calls_model(tmp_path):
    path = tmp_path / "bias.json"
    d = BiasDesk(cfg(bias_source="file"), path, None, None)
    assert d.refresh(NOW) is None
    path.write_text(json.dumps({"bias": "bearish", "regime": "volatile",
                                "confidence": 0.6, "catalysts": [], "ts": NOW}))
    assert d.refresh(NOW + 60_000).bias == "bearish"
    path.write_text("{broken")
    assert d.current(NOW + 60_000) is None  # unusable file is ignored


def test_file_source_survives_non_object_json(tmp_path):
    path = tmp_path / "bias.json"
    path.write_text("[1, 2]")
    assert BiasDesk(cfg(bias_source="file"), path, None, None).current(NOW) is None


# -- prompt integration ----------------------------------------------------

def test_prompt_includes_fresh_bias_only(tmp_path):
    strategy = LlmStrategy(cfg(), FakeClient())
    candles = series(900_000, 60, NOW)
    assert "Bias desk" not in strategy._user_prompt(candles)
    strategy.bias_desk = desk(tmp_path)
    assert "Bias desk" not in strategy._user_prompt(candles)  # nothing stored yet
    strategy.bias_desk.refresh(NOW)
    prompt = strategy._user_prompt(candles)
    assert "bias=bullish regime=trend confidence=0.70" in prompt
    assert "context only" in prompt
    stale = series(900_000, 60, NOW + 800 * 60_000)
    assert "Bias desk" not in strategy._user_prompt(stale)


def test_prompt_line_format():
    line = Bias("neutral", "range", 0.5, [], NOW).prompt_line(NOW + 30 * 60_000)
    assert "30m old" in line and "catalysts" not in line


# -- config ----------------------------------------------------------------

@pytest.mark.parametrize("kw", [
    dict(bias_source="maybe"),
    dict(bias_refresh_minutes=5),
    dict(bias_refresh_minutes=240, bias_max_age_minutes=100),
    dict(strategy="ema", bias_source="builtin"),
])
def test_bias_config_rejected(kw):
    with pytest.raises(ConfigError):
        validate(Config(**{"strategy": "llm", **kw}))


def test_bias_default_off():
    assert Config().bias_source == "off"

from __future__ import annotations

import json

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
    options = dict(ema_fast=5, ema_slow=13, trend_ema=13)
    options.update(overrides)
    cfg = validate(Config(strategy="llm", **options))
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


def test_prompt_uses_configured_emas_and_neutral_instructions():
    from hlbot.llm import SYSTEM_PROMPT
    strategy, client = make_strategy('{"side":"none","confidence":0.7}', ema_fast=7, ema_slow=19, trend_ema=19)
    strategy.evaluate(candles_from([100.0] * 40))
    assert 'EMA7=' in client.prompts[0] and 'EMA19=' in client.prompts[0]
    assert 'most of the time' not in SYSTEM_PROMPT
    assert 'stop-loss' not in SYSTEM_PROMPT
    assert '0.6' not in SYSTEM_PROMPT
    assert 'probability that price hits the take-profit' in SYSTEM_PROMPT
    assert 'holding' not in client.prompts[0]
    assert 'P(hit TP before stop)' in client.prompts[0]


def test_paper_swing_context_uses_prior_bars_only():
    strategy, client = make_strategy('{"side":"none","confidence":0.7}', paper_swing_lookback=3)
    candles = candles_from([100.0] * 39 + [120.0])
    strategy.evaluate(candles)
    assert 'Prior 3-bar high=101 low=99' in client.prompts[0]


def test_large_ema_period_waits_for_enough_history():
    strategy, client = make_strategy('{"side":"none","confidence":0.7}', ema_slow=60, trend_ema=60)
    assert strategy.evaluate(candles_from([100.0] * 59)).reason == 'warmup'
    assert not client.prompts
    strategy.evaluate(candles_from([100.0] * 60))
    assert 'EMA60=100' in client.prompts[0]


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


def test_cache_key_is_candle_timestamp_alone():
    strategy, client = make_strategy('{"side": "none", "confidence": 0.1}')
    candles = candles_from([100.0] * 40)
    strategy.evaluate(candles)
    strategy.position_side = Side.LONG  # engine mirrors side; must not re-bill
    strategy.evaluate(candles)
    assert len(client.prompts) == 1
    assert "holding" not in client.prompts[0]


def test_disk_cache_hits_same_coin_and_prompt(tmp_path):
    cache = tmp_path / "replies.jsonl"
    candles = candles_from([100.0] * 40)
    first, client = make_strategy('{"side": "long", "confidence": 0.9, "thesis": "up"}',
                                  coin="SOL")
    first.reply_cache_path = cache
    assert first.evaluate(candles).side is Side.LONG
    assert len(client.prompts) == 1

    second, other = make_strategy('{"side": "short", "confidence": 0.9, "thesis": "down"}',
                                  coin="SOL")
    second.reply_cache_path = cache
    signal = second.evaluate(candles)
    assert signal.side is Side.LONG
    assert "up" in signal.reason
    assert other.prompts == []


def test_disk_cache_misses_when_coin_changes(tmp_path):
    cache = tmp_path / "replies.jsonl"
    candles = candles_from([100.0] * 40)
    first, _ = make_strategy('{"side": "long", "confidence": 0.9, "thesis": "sol"}',
                             coin="SOL")
    first.reply_cache_path = cache
    first.evaluate(candles)

    second, client = make_strategy('{"side": "short", "confidence": 0.9, "thesis": "btc"}',
                                   coin="BTC")
    second.reply_cache_path = cache
    signal = second.evaluate(candles)
    assert signal.side is Side.SHORT
    assert len(client.prompts) == 1
    assert "Coin: BTC" in client.prompts[0]


def test_disk_cache_misses_when_prompt_config_changes(tmp_path):
    cache = tmp_path / "replies.jsonl"
    candles = candles_from([100.0] * 40)
    first, _ = make_strategy('{"side": "long", "confidence": 0.9, "thesis": "two-r"}',
                             coin="SOL", take_profit_r=2.0)
    first.reply_cache_path = cache
    first.evaluate(candles)

    second, client = make_strategy('{"side": "short", "confidence": 0.9, "thesis": "three-r"}',
                                   coin="SOL", take_profit_r=3.0)
    second.reply_cache_path = cache
    signal = second.evaluate(candles)
    assert signal.side is Side.SHORT
    assert len(client.prompts) == 1
    assert "take-profit: 3.0 R" in client.prompts[0]


def test_legacy_disk_cache_without_key_is_ignored(tmp_path):
    cache = tmp_path / "replies.jsonl"
    candles = candles_from([100.0] * 40)
    cache.write_text(json.dumps({
        "candle_ts": candles[-1].ts,
        "reply": '{"side":"long","confidence":0.9,"thesis":"stale"}',
    }) + "\n", encoding="utf-8")
    strategy, client = make_strategy(
        '{"side": "none", "confidence": 0.4, "thesis": "fresh"}', coin="SOL")
    strategy.reply_cache_path = cache
    signal = strategy.evaluate(candles)
    assert signal.side is None
    assert "fresh" in signal.reason
    assert len(client.prompts) == 1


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


def _capture_post(monkeypatch):
    captured = {}

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{\"side\": \"none\"}"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2}}

    def fake_post(url, headers, json, timeout):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return Resp()

    monkeypatch.setattr("httpx.post", fake_post)
    return captured


def test_venice_request_disables_its_prompt_search_and_thinking(monkeypatch):
    from hlbot.llm import LlmClient

    captured = _capture_post(monkeypatch)
    client = LlmClient("https://api.venice.ai/api/v1/", "venice-uncensored-1-2", "k")
    assert client.complete("decide") == '{"side": "none"}'
    assert captured["url"] == "https://api.venice.ai/api/v1/chat/completions"
    params = captured["json"]["venice_parameters"]
    assert params["include_venice_system_prompt"] is False
    assert params["enable_web_search"] == "off"
    assert params["disable_thinking"] is True
    assert params["strip_thinking_response"] is True


def test_martllm_request_has_no_venice_parameters(monkeypatch):
    from hlbot.llm import LlmClient

    captured = _capture_post(monkeypatch)
    LlmClient("https://api.martllm.com/v1", "deepseek/deepseek-v4.1-flash-uncensored", "k").complete("decide")
    assert "venice_parameters" not in captured["json"]


# -- retry -----------------------------------------------------------------
# Retry only failures that are safe to repeat: connection errors before a
# response, and HTTP 429/5xx. Timeouts may already have been billed. A
# missing certifi bundle is not transient: the CA path is fixed when the
# process imports certifi, so every attempt opens the same missing file.
# Only a process restart resolves a moved checkout.

def _flaky_post(monkeypatch, failures, error=None):
    """httpx.post that raises `error` `failures` times, then succeeds."""
    import httpx

    state = {"calls": 0}
    if error is None:
        error = httpx.ConnectError("connection refused")

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": '{"side": "none"}'}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2}}

    def fake_post(url, headers, json, timeout):
        state["calls"] += 1
        if state["calls"] <= failures:
            raise error
        return Resp()

    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    return state


def _status_post(monkeypatch, codes):
    """httpx.post that returns real responses with the given status codes."""
    import httpx

    state = {"calls": 0}

    def fake_post(url, headers, json, timeout):
        state["calls"] += 1
        code = codes[min(state["calls"] - 1, len(codes) - 1)]
        request = httpx.Request("POST", url)
        if code == 200:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"side": "none"}'}}],
                      "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
                request=request,
            )
        return httpx.Response(code, request=request)

    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    return state


def test_transient_failure_is_retried(monkeypatch):
    from hlbot.llm import LlmClient

    state = _flaky_post(monkeypatch, failures=2)
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    assert client.complete("decide") == '{"side": "none"}'
    assert state["calls"] == 3


def test_exhausted_retries_raise_llm_error(monkeypatch):
    from hlbot.llm import LlmClient

    state = _flaky_post(monkeypatch, failures=99)
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    with pytest.raises(LlmError, match="after 3 attempts"):
        client.complete("decide")
    assert state["calls"] == 3


def test_zero_retries_keeps_one_shot_behavior(monkeypatch):
    from hlbot.llm import LlmClient

    state = _flaky_post(monkeypatch, failures=99)
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=0)
    with pytest.raises(LlmError, match="after 1 attempts"):
        client.complete("decide")
    assert state["calls"] == 1


def test_retry_error_is_the_last_one(monkeypatch):
    from hlbot.llm import LlmClient

    _flaky_post(monkeypatch, failures=99)
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=1)
    with pytest.raises(LlmError, match="connection refused"):
        client.complete("decide")


def test_missing_certifi_bundle_is_not_retried(monkeypatch):
    from hlbot.llm import LlmClient, LlmUnavailable

    state = _flaky_post(monkeypatch, failures=99,
                        error=FileNotFoundError(2, "No such file or directory"))
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    with pytest.raises(LlmUnavailable, match="not retried"):
        client.complete("decide")
    assert state["calls"] == 1


def test_stale_certifi_escapes_the_strategy_instead_of_blind_trading():
    """A certifi miss cannot be fixed in-process: it must surface as a fatal
    error so the supervisor restarts, not a cached no-trade."""
    from hlbot.llm import LlmUnavailable

    strategy, _ = make_strategy(LlmUnavailable("certifi's CA path is gone"))
    with pytest.raises(LlmUnavailable):
        strategy.evaluate(candles_from([100.0 + i for i in range(40)]))
    # Nothing was cached: the restart must re-evaluate, not replay a fake hold.
    assert not strategy._cache


@pytest.mark.parametrize("code", [400, 401, 404])
def test_client_error_is_not_retried(monkeypatch, code):
    from hlbot.llm import LlmClient

    state = _status_post(monkeypatch, [code, 200])
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    with pytest.raises(LlmError, match=f"rejected {code}"):
        client.complete("decide")
    assert state["calls"] == 1


@pytest.mark.parametrize("code", [429, 500, 503])
def test_rate_limit_and_server_error_are_retried(monkeypatch, code):
    from hlbot.llm import LlmClient

    state = _status_post(monkeypatch, [code, 200])
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    assert client.complete("decide") == '{"side": "none"}'
    assert state["calls"] == 2


@pytest.mark.parametrize("exc_type", ["ReadTimeout", "ConnectTimeout"])
def test_timeout_is_not_retried(monkeypatch, exc_type):
    import httpx

    from hlbot.llm import LlmClient

    state = _flaky_post(monkeypatch, failures=99, error=getattr(httpx, exc_type)("timed out"))
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    with pytest.raises(LlmError, match="not retried"):
        client.complete("decide")
    assert state["calls"] == 1


def test_read_error_after_connect_is_not_retried(monkeypatch):
    import httpx

    from hlbot.llm import LlmClient

    state = _flaky_post(monkeypatch, failures=99, error=httpx.ReadError("reset"))
    client = LlmClient("https://api.martllm.com/v1", "m", "k", retries=2)
    with pytest.raises(LlmError, match="not retried"):
        client.complete("decide")
    assert state["calls"] == 1


def test_extra_body_is_merged_into_every_request(monkeypatch):
    # Reasoning traces are billed as output tokens; turning them off is a
    # config-level cost decision, so it has to reach the wire.
    from hlbot.llm import LlmClient

    captured = _capture_post(monkeypatch)
    LlmClient("https://api.martllm.com/v1", "m", "k",
              extra_body={"reasoning": {"enabled": False}}).complete("decide")
    assert captured["json"]["reasoning"] == {"enabled": False}


def test_extra_body_does_not_clobber_core_fields(monkeypatch):
    from hlbot.llm import LlmClient, SYSTEM_PROMPT

    captured = _capture_post(monkeypatch)
    LlmClient("https://api.martllm.com/v1", "m", "k",
              extra_body={"messages": [{"role": "user", "content": "wrong"}],
                          "model": "replaced",
                          "temperature": 9,
                          "reasoning": {"enabled": True}}).complete("decide")
    assert captured["json"]["messages"] == [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "decide"},
    ]
    assert captured["json"]["model"] == "m"
    assert captured["json"]["temperature"] == 0.2
    assert captured["json"]["reasoning"] == {"enabled": True}


def test_config_rejects_negative_retries():
    with pytest.raises(ConfigError, match="llm_retries"):
        validate(Config(llm_retries=-1))


def test_config_rejects_non_table_extra_body():
    with pytest.raises(ConfigError, match="llm_extra_body"):
        validate(Config(llm_extra_body="reasoning"))


def test_default_strategy_is_ema():
    assert validate(Config()).strategy == "ema"


# -- cost and confidence instrumentation -----------------------------------

class UsageClient(FakeClient):
    """FakeClient that also reports token usage, like LlmClient.last_usage."""

    def __init__(self, reply, usage=None):
        super().__init__(reply)
        self.last_usage = ({"prompt_tokens": 1200, "completion_tokens": 90}
                           if usage is None else usage)


def make_cost_strategy(reply, tmp_path, **overrides):
    base = dict(llm_price_in_usd_per_mtok=0.2, llm_price_out_usd_per_mtok=0.8,
                ema_fast=5, ema_slow=13, trend_ema=13)
    base.update(overrides)
    cfg = validate(Config(strategy="llm", **base))
    client = UsageClient(reply)
    strategy = LlmStrategy(cfg, client)
    strategy.cost_path = tmp_path / "llm_log.jsonl"
    return strategy, client


def read_log(tmp_path):
    import json as _json
    text = (tmp_path / "llm_log.jsonl").read_text(encoding="utf-8")
    return [_json.loads(line) for line in text.splitlines() if line.strip()]


def test_call_logs_tokens_cost_and_confidence(tmp_path):
    strategy, _ = make_cost_strategy('{"side": "short", "confidence": 0.62, "thesis": "lower"}',
                                     tmp_path)
    strategy.evaluate(candles_from([100.0] * 40))
    records = read_log(tmp_path)
    assert len(records) == 1
    rec = records[0]
    assert rec["side"] == "short"
    assert rec["confidence"] == 0.62
    assert rec["in_tokens"] == 1200 and rec["out_tokens"] == 90
    assert rec["est_usd"] == round((1200 * 0.2 + 90 * 0.8) / 1_000_000, 6)
    assert rec["error"] is None
    assert strategy.cost["calls"] == 1
    assert abs(strategy.cost["est_usd"] - rec["est_usd"]) < 1e-9


def test_cached_candle_is_not_billed_twice(tmp_path):
    strategy, _ = make_cost_strategy('{"side": "long", "confidence": 0.9}', tmp_path)
    candles = candles_from([100.0] * 40)
    strategy.evaluate(candles)
    strategy.evaluate(candles)
    assert len(read_log(tmp_path)) == 1
    assert strategy.cost["calls"] == 1


def test_below_floor_proposal_keeps_raw_confidence(tmp_path):
    strategy, _ = make_cost_strategy('{"side": "long", "confidence": 0.55, "thesis": "weak"}',
                                     tmp_path)
    strategy.evaluate(candles_from([100.0] * 40))
    rec = read_log(tmp_path)[0]
    assert rec["confidence"] == 0.55          # the floor gates trading, not logging


def test_error_call_is_recorded(tmp_path):
    strategy, _ = make_cost_strategy(LlmError("boom"), tmp_path)
    strategy.evaluate(candles_from([100.0] * 40))
    rec = read_log(tmp_path)[0]
    assert rec["error"] and "boom" in rec["error"]
    assert rec["side"] is None and rec["confidence"] is None
    assert strategy.cost["calls"] == 1


def test_unparseable_reply_bills_the_tokens_it_used(tmp_path):
    strategy, client = make_cost_strategy("I think we should go long", tmp_path)
    client.last_usage = {"prompt_tokens": 500, "completion_tokens": 40}
    strategy.evaluate(candles_from([100.0] * 40))
    rec = read_log(tmp_path)[0]
    assert rec["in_tokens"] == 500  # the tokens were spent even though parsing failed


def test_cost_log_failure_never_breaks_the_decision(tmp_path):
    strategy, _ = make_cost_strategy('{"side": "long", "confidence": 0.9}', tmp_path)
    strategy.cost_path = tmp_path / "no" / "such" / "dir" / "llm_log.jsonl"
    signal = strategy.evaluate(candles_from([100.0] * 40))
    assert signal.side is Side.LONG  # logged-but-broken cost path stays non-fatal


def test_client_captures_usage_from_response(monkeypatch):
    import httpx

    from hlbot.llm import LlmClient

    class Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "hi"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7}}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())
    client = LlmClient("https://x.test/v1", "m", "k")
    assert client.complete("p") == "hi"
    assert client.last_usage == {"prompt_tokens": 11, "completion_tokens": 7}


def test_client_usage_missing_stays_none(monkeypatch):
    import httpx

    from hlbot.llm import LlmClient

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "hi"}}]}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())
    client = LlmClient("https://x.test/v1", "m", "k")
    client.complete("p")
    assert client.last_usage == {"prompt_tokens": 0, "completion_tokens": 0}


def test_negative_llm_price_rejected():
    with pytest.raises(ConfigError, match="llm_price_in_usd_per_mtok"):
        validate(Config(strategy="llm", llm_price_in_usd_per_mtok=-1))


def test_daily_spend_cap_blocks_further_calls(tmp_path):
    strategy, client = make_cost_strategy(
        '{"side": "long", "confidence": 0.9}', tmp_path,
        llm_daily_spend_cap_usd=0.0001, llm_price_in_usd_per_mtok=1.0,
        llm_price_out_usd_per_mtok=1.0)
    first = candles_from([100.0] * 40)
    assert strategy.evaluate(first).side is Side.LONG
    assert strategy.spend_blocked(first[-1].ts)
    later = candles_from([100.0] * 39 + [101.0])
    later[-1] = type(later[-1])(later[-1].ts + 60_000, 101, 101, 101, 101)
    signal = strategy.evaluate(later)
    assert signal.side is None and signal.reason == "llm-spend-cap"
    assert len(client.prompts) == 1


def test_daily_spend_cap_rolls_over_at_utc_midnight(tmp_path):
    strategy, client = make_cost_strategy(
        '{"side": "long", "confidence": 0.9}', tmp_path,
        llm_daily_spend_cap_usd=0.0001, llm_price_in_usd_per_mtok=1.0,
        llm_price_out_usd_per_mtok=1.0)
    day = 86_400_000
    assert strategy.evaluate(candles_from([100.0] * 40)).side is Side.LONG
    assert strategy.spend_blocked(0)
    assert strategy.spend_blocked(day - 1)
    assert not strategy.spend_blocked(day)

    next_day = candles_from([100.0] * 39 + [101.0])
    next_day[-1] = type(next_day[-1])(day + 60_000, 101, 101, 101, 101)
    signal = strategy.evaluate(next_day)
    assert signal.reason != "llm-spend-cap"
    assert len(client.prompts) == 2


def test_config_rejects_negative_spend_cap():
    with pytest.raises(ConfigError, match="llm_daily_spend_cap_usd"):
        validate(Config(llm_daily_spend_cap_usd=-1))


def test_trade_history_is_rendered_with_outcomes_and_decisions(tmp_path):
    strategy, client = make_cost_strategy(
        '{"side": "long", "confidence": 0.8, "thesis": "again"}', tmp_path)
    entry_ts = 2_340_000
    (tmp_path / "llm_log.jsonl").write_text(json.dumps({
        "candle_ts": entry_ts, "side": "short", "confidence": 0.61,
        "thesis": "breakdown below range", "error": None}) + "\n", encoding="utf-8")
    strategy.trade_history = [
        {"ts_open": entry_ts, "ts_close": entry_ts + 300_000, "side": "short",
         "entry": 100.0, "exit": 98.0, "reason": "take_profit", "net": 0.45},
        {"ts_open": 1_000, "ts_close": 2_000, "side": "long",
         "entry": 90.0, "exit": 89.0, "reason": "stop", "net": -0.25},
    ]
    strategy.evaluate(candles_from([100.0] * 40))
    prompt = client.prompts[0]
    assert "Recent closed trades" in prompt
    assert ("short entry=100 exit=98 reason=take_profit net=+0.45 USD "
            "conf=0.61 thesis=\"breakdown below range\"") in prompt
    assert "long entry=90 exit=89 reason=stop net=-0.25 USD" in prompt
    assert "Record so far (2 closed): 1W/1L net +0.20 USD" in prompt
    assert "long 0W/1L net -0.25" in prompt
    assert "short 1W/0L net +0.45" in prompt


def test_trade_history_honors_limit_and_can_be_disabled(tmp_path):
    trades = [{"ts_open": i * 60_000, "ts_close": i * 60_000 + 1_000,
               "side": "long", "entry": 100.0 + i, "exit": 100.0 + i + 1,
               "reason": "take_profit", "net": 0.1} for i in range(12)]
    strategy, client = make_cost_strategy(
        '{"side": "none", "confidence": 0.5}', tmp_path, llm_history_trades=2)
    strategy.trade_history = trades
    strategy.evaluate(candles_from([100.0] * 40))
    prompt = client.prompts[0]
    assert "Record so far (12 closed): 12W/0L" in prompt
    assert prompt.count("- 1970-") == 2  # details limited to the newest two

    off, off_client = make_cost_strategy(
        '{"side": "none", "confidence": 0.5}', tmp_path, llm_history_trades=0)
    off.trade_history = trades
    off.evaluate(candles_from([100.0] * 40))
    assert "Recent closed trades" not in off_client.prompts[0]


def test_history_logged_thesis_is_kept(tmp_path):
    strategy, _ = make_cost_strategy(
        '{"side": "short", "confidence": 0.62, "thesis": "lower"}', tmp_path)
    strategy.evaluate(candles_from([100.0] * 40))
    assert read_log(tmp_path)[0]["thesis"] == "lower"


def test_config_rejects_bad_history_limit():
    with pytest.raises(ConfigError, match="llm_history_trades"):
        validate(Config(llm_history_trades=-1))
    with pytest.raises(ConfigError, match="llm_history_trades"):
        validate(Config(llm_history_trades=101))

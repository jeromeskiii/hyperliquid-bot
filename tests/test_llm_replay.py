from __future__ import annotations

import json
from pathlib import Path

from hlbot.config import Config, validate
from hlbot.llm import LlmStrategy
from hlbot.llm_replay import (
    empirical_confidence_floor,
    report_dict,
    run_replay,
    split_non_overlapping,
    walk_forward_folds,
)
from hlbot.models import Candle


def candles(n=120, start=100.0):
    out = []
    price = start
    for i in range(n):
        price = max(1.0, price * (1 + ((i % 7) - 3) * 0.001))
        out.append(Candle(i * 300_000, price, price * 1.001, price * 0.999, price))
    return out


class ScriptedClient:
    def __init__(self, reply='{"side":"none","confidence":0.4,"thesis":"flat"}'):
        self.reply = reply
        self.calls = 0
        self.last_usage = {"prompt_tokens": 10, "completion_tokens": 5}

    def complete(self, prompt):
        self.calls += 1
        return self.reply


def cfg(**kw):
    base = dict(
        strategy="llm", mode="paper", coin="SOL", interval="5m",
        equity_usd=25, risk_per_trade_pct=1.0, max_leverage=3,
        max_notional_pct=300, min_notional_usd=10,
        ema_fast=5, ema_slow=13, trend_ema=13, require_trend_filter=False,
        atr_period=5, stop_atr=2.0, take_profit_r=2.0,
        llm_price_in_usd_per_mtok=1.0, llm_price_out_usd_per_mtok=1.0,
        llm_extra_body={"reasoning": {"enabled": False}},
    )
    base.update(kw)
    return validate(Config(**base))


def test_split_non_overlapping_covers_all():
    c = candles(90)
    parts = split_non_overlapping(c, 3)
    assert len(parts) == 3
    assert sum(len(chunk) for _, chunk in parts) == 90
    assert parts[0][1][-1].ts < parts[1][1][0].ts


def test_walk_forward_folds_are_oos():
    c = candles(200)
    folds = walk_forward_folds(c, train_frac=0.7, n_folds=2)
    assert folds
    for fold in folds:
        assert fold["train"][-1].ts < fold["test"][0].ts


def test_replay_uses_disk_cache_on_rerun(tmp_path):
    client = ScriptedClient('{"side":"long","confidence":0.9,"thesis":"up"}')
    options = cfg()
    series = candles(80)
    report = run_replay(options, series, 2, client, tmp_path / "cache",
                        n_windows=2, walk_forward=False)
    first_live = sum(w.live_calls for w in report.windows)
    assert first_live > 0
    client2 = ScriptedClient('{"side":"short","confidence":0.9,"thesis":"down"}')
    again = run_replay(options, series, 2, client2, tmp_path / "cache",
                       n_windows=2, walk_forward=False)
    assert sum(w.live_calls for w in again.windows) == 0
    assert sum(w.cache_hits for w in again.windows) > 0
    assert again.windows[0].llm_est_usd == 0.0  # cache hits bill zero tokens
    payload = report_dict(again)
    assert payload["model"] == options.llm_model


def test_replay_cache_misses_for_a_different_coin(tmp_path):
    # Candle timestamps sit on a global grid, so SOL and BTC bars share ts.
    # A BTC replay must not reuse SOL's replies just because those stamps match.
    series = candles(80)
    cache = tmp_path / "cache"
    sol = cfg(coin="SOL")
    first = run_replay(sol, series, 2, ScriptedClient(
        '{"side":"long","confidence":0.9,"thesis":"sol"}'), cache,
                       n_windows=2, walk_forward=False)
    assert sum(w.live_calls for w in first.windows) > 0
    btc_client = ScriptedClient('{"side":"short","confidence":0.9,"thesis":"btc"}')
    btc = run_replay(cfg(coin="BTC"), series, 2, btc_client, cache,
                     n_windows=2, walk_forward=False)
    assert sum(w.live_calls for w in btc.windows) > 0
    assert btc_client.calls > 0


def test_replay_cache_misses_when_prompt_config_changes(tmp_path):
    # stop_atr and take_profit_r are written into the prompt. Changing either
    # is a different question to the model, so the old reply must not match.
    series = candles(80)
    cache = tmp_path / "cache"
    first = run_replay(cfg(take_profit_r=2.0, stop_atr=2.0), series, 2,
                       ScriptedClient('{"side":"long","confidence":0.9,"thesis":"up"}'),
                       cache, n_windows=2, walk_forward=False)
    assert sum(w.live_calls for w in first.windows) > 0
    changed = ScriptedClient('{"side":"short","confidence":0.9,"thesis":"down"}')
    again = run_replay(cfg(take_profit_r=3.0, stop_atr=3.0), series, 2,
                       changed, cache, n_windows=2, walk_forward=False)
    assert sum(w.live_calls for w in again.windows) > 0
    assert changed.calls > 0


def test_empirical_floor_keeps_only_when_predictive():
    rows = [{"confidence": 0.7, "won": True} for _ in range(8)]
    rows += [{"confidence": 0.4, "won": False} for _ in range(8)]
    result = empirical_confidence_floor(rows)
    assert result["keep"] is True
    assert result["best"]["floor"] >= 0.5


def test_empirical_floor_drops_when_not_predictive():
    rows = [{"confidence": c, "won": True} for c in [0.4, 0.5, 0.6, 0.7] * 3]
    rows += [{"confidence": c, "won": False} for c in [0.4, 0.5, 0.6, 0.7] * 3]
    result = empirical_confidence_floor(rows)
    assert result["keep"] is False

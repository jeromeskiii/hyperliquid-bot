"""Gates that run before the LLM call, HTF context, and trailing stops."""

import pytest

from hlbot.backtest import Backtester
from hlbot.config import Config, ConfigError, validate
from hlbot.indicators import atr, htf_trend
from hlbot.llm import LlmStrategy
from hlbot.models import Candle, Side, Signal
from hlbot.risk import utc_day
from hlbot.strategy import paper_regime_block
from tests.test_engine import INTERVAL_MS, build, cfg as engine_cfg
from tests.test_backtest import cfg as bt_cfg, zigzag


def ramp(up=True, n=60, step=1.0):
    prices = [100 + i * step if up else 200 - i * step for i in range(n)]
    return [Candle(i * 60_000, p, p + 0.4, p - 0.4, p) for i, p in enumerate(prices)]


def test_htf_trend_groups_are_anchored_on_the_newest_candle():
    candles = ramp(n=61)
    close, line, change = htf_trend(candles, 4, 5)
    assert close == candles[-1].close  # newest bar closes the last group
    assert close > line and change > 0
    assert htf_trend(ramp(False, n=61), 4, 5)[2] < 0
    assert htf_trend(candles[:20], 4, 5) is None


def test_regime_block_only_when_no_side_can_pass():
    cfg = Config(ema_fast=5, ema_slow=13, trend_ema=13, paper_adx_min=25)
    assert paper_regime_block(cfg, ramp()) is None
    assert paper_regime_block(cfg, ramp(False)) is None  # short side passes
    flat = [Candle(i * 60_000, 100, 100.4, 99.6, 100) for i in range(60)]
    assert paper_regime_block(cfg, flat) == "paper-adx"
    longs_only = Config(ema_fast=5, ema_slow=13, trend_ema=13, paper_adx_min=25,
                        allow_short=False)
    assert paper_regime_block(longs_only, ramp(False)) == "paper-trend"


def test_chop_never_reaches_the_strategy_in_the_engine(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, paper_adx_min=25)
    assert engine.step(now) == "flat"
    assert engine.strategy.calls == 0


def test_regime_gate_skips_llm_for_live_brokers_too(tmp_path):
    """The setup gate protects the wallet in live mode, not just paper."""
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, paper_adx_min=25)
    engine.broker = object()  # not a PaperBroker: only the daily-cap branch is paper-only
    flat = [Candle(now - 900_000 * i, 100, 100.4, 99.6, 100) for i in range(60, 0, -1)]
    assert engine._llm_skip_reason(None, flat, now) == "llm-skipped:paper-adx"


def test_daily_cap_skips_strategy_before_the_call(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, daily_new_entry_limit=1)
    engine.state.entry_count_day = utc_day(now)
    engine.state.daily_entry_count = 1
    assert engine.step(now) == "flat"
    assert engine.strategy.calls == 0


def test_trailing_stop_ratchets_after_the_bar_and_never_loosens(tmp_path):
    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now, paper_trailing_atr=1.0, take_profit_r=0)
    assert engine.step(now) == "open:long"
    pos = engine.state.position
    first = pos.stop
    info.last_ts += INTERVAL_MS["15m"]
    engine.step(now + INTERVAL_MS["15m"])
    assert pos.stop > first
    tightened = pos.stop
    engine.cfg = engine_cfg(paper_trailing_atr=50.0, take_profit_r=0)
    info.last_ts += INTERVAL_MS["15m"]
    engine.step(now + 2 * INTERVAL_MS["15m"])
    assert pos.stop == tightened


class SeriesInfo:
    """Serves a growing candle series the way the exchange pages history."""

    def __init__(self, series):
        self.series = series
        self.current = series[0].close

    def candles(self, coin, interval, start, end):
        visible = [c for c in self.series if start <= c.ts < end]
        if visible:
            self.current = visible[-1].close
        return visible

    def mid(self, coin):
        return self.current

    def spread_bps(self, coin):
        return 1.0

    def funding(self, coin):
        return 0.0


def wide_ranges(n=80):
    """Alternating wide/narrow ranges so a window seed drifts off the true ATR."""
    step = INTERVAL_MS["15m"]
    base = 1_800_000_000_000
    series, price = [], 100.0
    for i in range(n):
        wick = 3.0 if i % 7 < 3 else 0.2
        price += 0.5
        series.append(Candle(base + i * step, price, price + wick, price - wick, price))
    return series


class OneShotStrategy:
    """Opens one long with a wide stop, then holds; exits belong to the stop."""

    def __init__(self):
        self.calls = 0

    def warmup(self):
        return 2

    def evaluate(self, candles):
        self.calls += 1
        if self.calls == 1:
            return Signal(Side.LONG, "once", 10.0)
        return Signal(None, "hold", 10.0)


def test_engine_trail_atr_matches_full_history_atr(tmp_path):
    """M2: the paper trail uses the same Wilder ATR as the backtester, not a
    fresh seed recomputed from each sliding fetch window."""
    step = INTERVAL_MS["15m"]
    period = 14
    series = wide_ranges()
    base = series[0].ts
    engine, _, _ = build(tmp_path, base + step, paper_trailing_atr=1.0,
                         take_profit_r=0, atr_period=period)
    engine.info = SeriesInfo(series)
    engine.strategy = OneShotStrategy()
    engine.store.path.parent.mkdir(parents=True, exist_ok=True)
    engine.store.save(engine.state)
    full_atr = atr(series, period)

    stops = {}
    for j, candle in enumerate(series):
        engine.step(candle.ts + step)
        pos = engine.state.position
        if pos is None:
            break
        if not stops:
            stops[candle.ts] = pos.stop
            continue
        expected = stops[series[j - 1].ts]
        if full_atr[j] is not None:
            expected = max(expected, candle.close - 1.0 * full_atr[j])
        assert pos.stop == pytest.approx(expected), f"bar {j}"
        stops[candle.ts] = pos.stop
    assert len(stops) > 40
    assert stops[series[len(stops) - 1].ts] > stops[next(iter(stops))]


def test_engine_trail_atr_survives_restart(tmp_path):
    """A restart must not reseed the trail ATR from the new fetch window."""
    step = INTERVAL_MS["15m"]
    period = 14
    series = wide_ranges()
    base = series[0].ts
    full_atr = atr(series, period)
    engine, _, _ = build(tmp_path, base + step, paper_trailing_atr=1.0,
                         take_profit_r=0, atr_period=period)
    engine.info = SeriesInfo(series)
    engine.strategy = OneShotStrategy()
    engine.store.path.parent.mkdir(parents=True, exist_ok=True)
    engine.store.save(engine.state)
    split = len(series) - 8
    for j in range(split):
        engine.step(series[j].ts + step)
    assert engine.state.position is not None

    restarted, _, _ = build(tmp_path, series[split - 1].ts + step,
                            paper_trailing_atr=1.0, take_profit_r=0,
                            atr_period=period)
    restarted.info = SeriesInfo(series)
    restarted.strategy = OneShotStrategy()
    stopped = restarted.state.position.stop
    for j in range(split, len(series)):
        restarted.step(series[j].ts + step)
        pos = restarted.state.position
        assert pos is not None, f"bar {j}"
        expected = max(stopped, series[j].close - 1.0 * full_atr[j])
        assert pos.stop == pytest.approx(expected), f"bar {j}"
        stopped = pos.stop


class CountingStrategy:
    def __init__(self):
        self.calls = 0

    def warmup(self):
        return 32

    def evaluate(self, candles):
        self.calls += 1
        return Signal(Side.LONG, "always", 1.0)


def test_backtest_does_not_evaluate_gated_bars():
    candles = zigzag()
    ungated, gated = CountingStrategy(), CountingStrategy()
    Backtester(bt_cfg(), 3, strategy=ungated).run(candles)
    result = Backtester(bt_cfg(paper_breakout_bars=1000), 3, strategy=gated).run(candles)
    assert ungated.calls > 0 and gated.calls == 0
    assert result.trades == 0


def test_backtest_daily_cap_limits_entries_per_utc_day():
    candles = zigzag()
    uncapped = Backtester(bt_cfg(), 3, strategy=CountingStrategy()).run(candles)
    capped = Backtester(bt_cfg(daily_new_entry_limit=1), 3, strategy=CountingStrategy()).run(candles)
    days = len({utc_day(c.ts) for c in candles})
    assert capped.trades <= days < uncapped.trades


def test_config_trailing_reaches_the_backtester():
    assert Backtester(bt_cfg(paper_trailing_atr=3.0), 3).trailing_atr == 3.0
    assert Backtester(bt_cfg(paper_trailing_atr=3.0), 3, trailing_atr=0.0).trailing_atr == 0.0


def test_htf_context_reaches_the_llm_prompt_only_when_enabled():
    candles = ramp(n=120)
    on = LlmStrategy(Config(paper_htf_multiple=4, paper_htf_ema=5, ema_fast=5, ema_slow=13),
                     client=None)  # type: ignore[arg-type]
    off = LlmStrategy(Config(ema_fast=5, ema_slow=13), client=None)  # type: ignore[arg-type]
    assert "Higher-timeframe (4x bars)" in on._user_prompt(candles)
    assert "slope up" in on._user_prompt(candles)
    assert "Higher-timeframe" not in off._user_prompt(candles)
    assert on.warmup() >= 4 * 6


@pytest.mark.parametrize("field,value", [("paper_htf_multiple", 1000), ("paper_htf_ema", 1),
                                         ("paper_trailing_atr", -1.0),
                                         ("paper_trailing_atr", float("nan"))])
def test_new_paper_settings_are_validated(field, value):
    with pytest.raises(ConfigError):
        validate(Config(**{field: value}))


def test_new_paper_settings_rejected_in_live():
    # Trailing ratchets local state that live exits do not honour (the
    # exchange owns the trigger), so it stays paper-only. The decision gates
    # (htf/swing/adx/breakout) are allowed in live: they only read candles.
    for kw in ({"paper_trailing_atr": 3.0}, {"daily_new_entry_limit": 2}):
        with pytest.raises(ConfigError, match="paper-only"):
            validate(Config(mode="live", **kw))
    validate(Config(mode="live", paper_htf_multiple=4, paper_adx_min=25,
                    paper_breakout_bars=20, llm_min_confidence=0.0,
                    reverse_exit=False))
    with pytest.raises(ConfigError, match="llm_min_confidence"):
        validate(Config(llm_min_confidence=-0.1))
    with pytest.raises(ConfigError, match="llm_min_confidence"):
        validate(Config(llm_min_confidence=1.5))

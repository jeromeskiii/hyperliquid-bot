from hlbot.config import Config, ConfigError, validate
from hlbot.models import Candle, Side
from hlbot.strategy import paper_entry_gate
import pytest


def trend(up=True, n=50):
    prices = [100 + i if up else 150 - i for i in range(n)]
    return [Candle(i * 60_000, p, p + 0.4, p - 0.4, p) for i, p in enumerate(prices)]


def test_trend_and_breakout_gate_uses_closed_history_and_direction():
    cfg = Config(ema_fast=5, ema_slow=13, trend_ema=13,
                 paper_adx_min=25, paper_breakout_bars=10)
    assert paper_entry_gate(cfg, trend(), Side.LONG) is None
    assert paper_entry_gate(cfg, trend(), Side.SHORT) is not None
    assert paper_entry_gate(cfg, trend(False), Side.SHORT) is None
    assert paper_entry_gate(cfg, trend(False), Side.LONG) is not None
    assert paper_entry_gate(cfg, trend()[:10], Side.LONG) is not None


def test_paper_gate_rejects_short_term_rally_below_dominant_trend():
    prices = [300 - i for i in range(200)] + [100 + i for i in range(20)]
    candles = [Candle(i * 60_000, p, p + 0.4, p - 0.4, p) for i, p in enumerate(prices)]
    cfg = Config(ema_fast=5, ema_slow=13, trend_ema=200,
                 require_trend_filter=True, paper_adx_min=1)
    assert paper_entry_gate(cfg, candles, Side.LONG) == 'paper-trend'


def test_entry_gates_allowed_in_live_but_execution_keys_stay_paper_only():
    """Decision-time gates run on closed candles in either mode; entry-slot
    accounting and local trail ratcheting are paper-execution features."""
    validate(Config(mode='live', paper_adx_min=25, paper_breakout_bars=20,
                    paper_swing_lookback=20, paper_htf_multiple=4))
    for kw in ({"daily_new_entry_limit": 2}, {"paper_trailing_atr": 3.0}):
        with pytest.raises(ConfigError, match='paper-only'):
            validate(Config(mode='live', **kw))

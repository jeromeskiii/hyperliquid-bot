from __future__ import annotations

import json

import pytest

from hlbot.config import Config
from hlbot.engine import INTERVAL_MS, Engine
from hlbot.models import Candle, Side, Signal
from hlbot.risk import Guard, utc_day
from hlbot.broker import PaperBroker
from hlbot.state import StateStore


class FakeInfo:
    def __init__(self, last_ts):
        self.last_ts = last_ts
        self.spread = 1.0
        self.candles_calls = 0

    def candles(self, coin, interval, start, end):
        self.candles_calls += 1
        step = INTERVAL_MS["15m"]
        return [Candle(self.last_ts - step * i, 100, 100.4, 99.6, 100) for i in range(60, -1, -1)]

    def mid(self, coin):
        return 100.0

    def spread_bps(self, coin):
        return self.spread

    def funding(self, coin):
        return 0.0


class FakeStrategy:
    def __init__(self, side=Side.LONG):
        self.side = side
        self.calls = 0

    def warmup(self):
        return 2

    def evaluate(self, candles):
        self.calls += 1
        if self.calls == 1:
            return Signal(self.side, "fake", 1.0)
        return Signal(None, "none", 1.0)


def cfg(**kw):
    base = dict(coin="BTC", interval="15m", equity_usd=10_000, risk_per_trade_pct=1.0,
                max_leverage=2, max_notional_pct=50, min_notional_usd=10,
                ema_fast=2, ema_slow=3, trend_ema=3, require_trend_filter=False,
                atr_period=2, poll_seconds=3)
    base.update(kw)
    return Config(**base)


def build(tmp_path, now_ts, side=Side.LONG, sz_decimals=2, notify=None, **kw):
    c = cfg(**kw)
    info = FakeInfo(now_ts - INTERVAL_MS["15m"])
    store = StateStore(tmp_path / "state.json")
    state = store.load(c.equity_usd)
    broker = PaperBroker(c, sz_decimals, state)
    engine = Engine(c, info, broker, store, FakeStrategy(side), Guard(c), tmp_path,
                    lambda m: None, notify)
    return engine, broker, info


def closed_now(last_ts):
    return last_ts + INTERVAL_MS["15m"]


def test_opens_on_signal(tmp_path):
    now = 1_800_000_000_000
    engine, broker, _ = build(tmp_path, now)
    assert engine.step(now) == "open:long"
    assert engine.state.position is not None
    assert engine.state.position.side is Side.LONG
    pos = engine.state.position
    risk = pos.entry - pos.stop
    assert risk > 0
    assert pos.take_profit - pos.entry == pytest.approx(1.5 * risk)


def test_skips_strategy_when_flat_and_entries_blocked(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now)
    engine.kill_file.write_text("halt\n", encoding="utf-8")
    assert engine.step(now) == "flat"
    assert engine.strategy.calls == 0
    assert engine.state.position is None


def test_interpret_action_matrix():
    class Stub:
        pass
    stub = Stub()
    stub.cfg = cfg()
    stub.state = type("S", (), {"position": None})()
    assert Engine._interpret_action(stub, Side.LONG) == "enter"
    assert Engine._interpret_action(stub, None) == "hold"
    stub.state.position = type("P", (), {"side": Side.LONG})()
    assert Engine._interpret_action(stub, Side.LONG) == "hold"
    assert Engine._interpret_action(stub, Side.SHORT) == "reverse"
    stub.cfg = cfg(allow_short=False)
    assert Engine._interpret_action(stub, Side.SHORT) == "exit"


def test_paper_entry_cap_survives_restart_and_rolls_at_utc_day(tmp_path):
    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now, daily_new_entry_limit=1)
    assert engine.step(now) == 'open:long'
    engine.broker.close(now, 100, 'manual')
    engine.store.save(engine.state)
    restarted, _, next_info = build(tmp_path, now + INTERVAL_MS['15m'], daily_new_entry_limit=1)
    assert restarted.step(now + INTERVAL_MS['15m']) == 'flat'
    assert restarted.state.position is None
    tomorrow = (now // 86_400_000 + 1) * 86_400_000 + INTERVAL_MS['15m']
    next_info.last_ts = tomorrow - INTERVAL_MS['15m']
    restarted.strategy = FakeStrategy()
    assert restarted.step(tomorrow) == 'open:long'


def test_paper_entry_cap_preserves_signal_exit(tmp_path):
    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now, daily_new_entry_limit=1, reverse_exit=True)
    assert engine.step(now) == 'open:long'
    info.last_ts += INTERVAL_MS['15m']
    engine.strategy = FakeStrategy(Side.SHORT)
    assert engine.step(now + INTERVAL_MS['15m']) == 'reverse:signal'


def test_no_reverse_exit_by_default_and_no_llm_while_held(tmp_path):
    """Default policy: exits belong to stop/TP; holding never bills the model."""
    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now)
    assert engine.step(now) == 'open:long'
    assert engine.strategy.calls == 1
    engine.state.position.stop = 1.0  # far away: nothing to exit
    info.last_ts += INTERVAL_MS['15m']
    engine.strategy = FakeStrategy(Side.SHORT)  # would reverse if allowed
    assert engine.step(now + INTERVAL_MS['15m']) == 'hold'
    assert engine.strategy.calls == 0  # not even asked
    assert engine.state.position is not None
    assert engine.state.position.side is Side.LONG


def test_paper_entry_cap_blocks_unknown_legacy_accounting(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, daily_new_entry_limit=1)
    engine.state.entry_count_day = utc_day(now)
    engine.state.daily_entry_count = None
    assert engine.step(now) == 'flat'
    assert engine.state.position is None
    assert json.loads((tmp_path / 'status.json').read_text())['blocked'] == 'entry-accounting-unavailable'


def test_paper_entry_cap_fails_closed_on_state_write_error(tmp_path, monkeypatch):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, daily_new_entry_limit=1)
    def fail(_state):
        raise OSError('disk failure')
    monkeypatch.setattr(engine.store, 'save', fail)
    assert engine.step(now) == 'flat'
    assert engine.state.position is None


def test_paper_gates_block_flat_entry_but_not_opposite_signal_or_stop(tmp_path):
    now = 1_800_000_000_000
    gated = dict(paper_adx_min=25, paper_breakout_bars=10, reverse_exit=True)
    engine, _, info = build(tmp_path, now, **gated)
    assert engine.step(now) == 'flat'
    assert engine.state.position is None
    engine.cfg = cfg(reverse_exit=True)  # establish a position without the entry gates
    info.last_ts += INTERVAL_MS['15m']
    engine.strategy = FakeStrategy()
    assert engine.step(now + INTERVAL_MS['15m']) == 'open:long'
    engine.cfg = cfg(**gated)
    info.last_ts += INTERVAL_MS['15m']
    engine.strategy = FakeStrategy(Side.SHORT)
    assert engine.step(now + 2 * INTERVAL_MS['15m']) == 'reverse:signal'


def test_paper_entry_cap_does_not_prevent_stop(tmp_path):
    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now, daily_new_entry_limit=1, paper_adx_min=25)
    engine.cfg = cfg(daily_new_entry_limit=1)
    assert engine.step(now) == 'open:long'
    engine.cfg = cfg(daily_new_entry_limit=1, paper_adx_min=25)
    engine.state.position.stop = 99.8
    info.last_ts += INTERVAL_MS['15m']
    assert engine.step(now + INTERVAL_MS['15m']) == 'exit:stop'


def test_short_signal(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now, side=Side.SHORT)
    assert engine.step(now) == "open:short"
    assert engine.state.position.side is Side.SHORT


def test_day_guard_alerts_once_per_trip(tmp_path):
    now = 1_800_000_000_000
    sent: list[str] = []
    engine, _, _ = build(tmp_path, now, notify=sent.append)
    engine.state.day = utc_day(now)
    engine.state.day_start_equity = 10_000
    engine.state.equity = 9_000

    assert engine.step(now) == "flat"
    assert len(sent) == 1
    assert "daily-loss-limit" in sent[0] and "BTC" in sent[0]
    engine.step(now)  # same trip, still blocked
    assert len(sent) == 1

    engine.state.equity = 9_950  # back inside the limit
    engine.step(now)
    assert len(sent) == 1  # transition out is not an alert
    engine.state.equity = 9_000
    engine.step(now)
    assert len(sent) == 2  # a fresh trip alerts again


def test_position_mismatch_halt_alerts(tmp_path):
    now = 1_800_000_000_000
    sent: list[str] = []
    engine, _, _ = build(tmp_path, now, notify=sent.append)
    engine.state.halted_reason = "position mismatch: local long 1 vs exchange flat"

    assert engine.step(now) == "flat"
    assert len(sent) == 1 and "position mismatch" in sent[0]


def test_engine_without_notifier_still_steps(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now)
    engine.state.equity = 9_000
    engine.state.day_start_equity = 10_000
    engine.state.day = utc_day(now)
    assert engine.step(now) == "flat"


def test_kill_file_blocks_entry(tmp_path):
    now = 1_800_000_000_000
    (tmp_path / "KILL").write_text("halt")
    engine, _, _ = build(tmp_path, now)
    assert engine.step(now) == "flat"
    assert engine.state.position is None


def test_spread_blocks_entry(tmp_path):
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    info.spread = 99
    assert engine.step(now) == "flat"
    assert engine.state.position is None


def test_day_guard_blocks_entry(tmp_path):
    now = 1_800_000_000_000
    engine, broker, _ = build(tmp_path, now)
    engine.state.equity = 9_000
    engine.state.day_start_equity = 10_000
    engine.state.day = utc_day(now)
    assert engine.step(now) == "flat"
    assert engine.state.position is None


@pytest.mark.parametrize(("equity", "expected", "blocked"), [
    ("9000", "flat", "daily-loss-limit"),
    ("9900", "open:long", None),
])
def test_live_day_guard_uses_refreshed_exchange_equity(tmp_path, monkeypatch,
                                                       equity, expected, blocked):
    from hlbot.broker import LiveBroker

    class Exchange:
        def __init__(self, *args, **kwargs): pass
        def update_leverage(self, *args, **kwargs): pass
        def market_open(self, coin, is_buy, size, price, slippage):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(size), "avgPx": str(price)}}]}}}
        def order(self, coin, is_buy, size, price, order_type, reduce_only=False):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"resting": {"oid": 1}}]}}}

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": equity}}

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Exchange)
    now = 1_800_000_000_000
    c = cfg(daily_loss_limit_pct=3)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "synthetic-address", 5)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    engine.state.day = utc_day(now)
    engine.state.day_start_equity = 10_000

    assert engine.step(now) == expected
    assert engine.state.equity == float(equity) - (
        engine.state.position.entry_fee if engine.state.position else 0
    )
    assert (engine.state.position is None) == (blocked is not None)
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == blocked


def test_engine_uses_broker_size_precision_for_fractional_entry(tmp_path):
    now = 1_800_000_000_000
    engine, broker, _ = build(tmp_path, now, sz_decimals=5, equity_usd=100)

    assert engine.step(now) == "open:long"
    assert engine.sz_decimals == broker.sz_decimals == 5
    assert engine.state.position is not None
    assert engine.state.position.size == 0.5


def test_stop_exit(tmp_path):
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    engine.state.last_candle_ts = info.last_ts
    broker.open(Side.LONG, 10, info.last_ts, 100.0)
    engine.state.position.stop = 99.0
    info.candles = lambda coin, interval, start, end: [
        Candle(info.last_ts - 900_000, 100, 100, 100, 100),
        Candle(info.last_ts, 100, 105, 98, 99),
    ]
    outcome = engine.step(now)
    assert outcome.startswith("exit:stop")
    assert engine.state.position is None
    assert engine.state.losses == 1


def test_status_written(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now)
    engine.step(now)
    assert (tmp_path / "status.json").is_file()


def test_live_first_start_adopts_account_equity(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "543.21"}}

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    monkeypatch.setattr("hlbot.engine.INTERVAL_MS", INTERVAL_MS)
    info = Info(1_800_000_000_000)
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(), Guard(c), tmp_path, lambda m: None)
    engine.reconcile_start()
    assert engine.state.equity == 543.21
    assert engine.state.day_start_equity == 543.21


def test_live_reconcile_uses_exchange_size_precision(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker
    from hlbot.models import Position

    class Ex:
        def __init__(self, *args, **kwargs): pass
        def update_leverage(self, *args, **kwargs): pass

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.10002",
                                                      "entryPx": "100"}}],
                    "marginSummary": {"accountValue": "1000"}}

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    info = Info(1_800_000_000_000)
    broker = LiveBroker(c, info, object(), "synthetic-address", 5)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    engine.state.position = Position(Side.LONG, 0.1, 100, 99)

    engine.reconcile_start()
    assert engine.state.halted_reason is not None
    assert engine.state.halted_reason.startswith("position mismatch:")


def test_live_opposite_signal_closes(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker
    from hlbot.models import Position

    class Ex:
        def __init__(self, *a, **k): self.cancelled = []
        def update_leverage(self, *a, **k): pass
        def cancel(self, *a, **k): self.cancelled.append(a)
        def market_close(self, name, sz=None):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(sz), "avgPx": "100.5", "oid": 2}}]}}}

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [{"position": {"coin": "BTC", "szi": "1", "entryPx": "100"}}],
                    "marginSummary": {"accountValue": "1000"}}

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    now = 1_800_000_000_000
    c = cfg(close_on_exit=True, reverse_exit=True)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(side=Side.SHORT), Guard(c), tmp_path, lambda m: None)
    engine.state.position = Position(Side.LONG, 1, 100.0, 99.0, 102.0, info.last_ts)
    engine.state.last_candle_ts = info.last_ts - INTERVAL_MS["15m"]
    assert engine.step(now) == "reverse:signal"
    assert engine.state.position is None


def test_funding_charged_once_per_candle(tmp_path):
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    broker.open(Side.LONG, 10, info.last_ts, 100.0)
    engine.state.position.stop = 1.0  # far away, no exit
    engine.state.last_candle_ts = info.last_ts - INTERVAL_MS["15m"]
    info.funding = lambda coin: 0.0001
    engine.step(now)
    after_first = engine.state.equity
    engine.step(now)
    assert engine.state.equity == after_first


def test_restart_replays_missed_stop(tmp_path):
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    broker.open(Side.LONG, 10, info.last_ts, 100.0)
    engine.state.position.stop = 99.5
    engine.state.last_candle_ts = info.last_ts - 2 * INTERVAL_MS["15m"]
    missed = info.last_ts - INTERVAL_MS["15m"]
    info.candles = lambda coin, interval, start, end: [
        Candle(info.last_ts - 2 * INTERVAL_MS["15m"], 100, 100, 100, 100),
        Candle(missed, 100, 101, 98, 99),
        Candle(info.last_ts, 99, 100, 99, 99.5),
    ]
    assert engine.step(now).startswith("exit:stop")
    assert engine.state.position is None
    assert engine.state.fills[-1].ts == missed


def test_equity_exhaustion_halts(tmp_path):
    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now)
    engine.state.equity = 0
    engine.state.day_start_equity = 10_000
    assert engine.step(now) == "flat"
    assert engine.state.halted_reason == "equity-exhausted"


def test_funding_applied_on_a_new_candle(tmp_path):
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    broker.open(Side.LONG, 10, info.last_ts, 100.0)
    engine.state.position.stop = 1.0
    engine.state.last_candle_ts = info.last_ts
    info.funding = lambda coin: 0.0001
    before = engine.state.equity
    new_ts = info.last_ts + INTERVAL_MS["15m"]
    info.candles = lambda *a: [Candle(info.last_ts, 100, 100, 100, 100),
                               Candle(new_ts, 100, 100, 100, 100)]
    engine.step(new_ts + INTERVAL_MS["15m"])
    assert engine.state.equity < before


def test_exchange_close_uses_user_fill_pnl(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker
    from hlbot.models import Position

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass

    class Info(FakeInfo):
        def user_abstraction(self, address): return "default"
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "24.5"}}
        def user_fills(self, address):
            return [{"coin": "BTC", "time": 1_800_000_099_000, "dir": "Close Long",
                     "px": "57.40", "sz": "1", "fee": "0.02", "closedPnl": "-0.05"}]

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    now = 1_800_000_100_000
    c = cfg()
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(), Guard(c), tmp_path, lambda m: None)
    engine.state.equity = 24.77
    engine.state.position = Position(Side.LONG, 1, 100.0, 99.0, 102.0, now - 60_000)
    engine.step(now)
    assert engine.state.position is None
    assert engine.state.trades == 1
    fill = engine.state.fills[-1]
    assert fill.pnl == pytest.approx(-0.07)
    assert fill.price == pytest.approx(57.40)
    assert fill.reason == "exchange"


def test_restart_reanchors_day_guard_and_loss_streak(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass
        def order(self, *a, **k): pass

    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "100"}}

        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "125.0"],
                                                     [now, "100.0"]],
                             "pnlHistory": [[midnight - 3_600_000, "0.0"], [now, "-25.0"]]}]]

        def user_fills(self, address):
            return [{"time": now - 60_000, "dir": "Close Long", "closedPnl": "-3.0"},
                    {"time": now - 120_000, "dir": "Close Long", "closedPnl": "-2.0"},
                    {"time": now - 180_000, "dir": "Close Long", "closedPnl": "-1.0"}]

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    # A fresh state directory seeded mid-day: the day looks calm and unstreaked.
    engine.state.day = utc_day(now)
    engine.state.equity = 100.0
    engine.state.day_start_equity = 99.0
    engine.state.consecutive_losses = 0

    engine.reconcile_start(now)

    assert engine.state.day_start_equity == pytest.approx(125.0)
    assert engine.state.consecutive_losses == 0  # three losses already armed a cooldown
    assert engine.state.cooldown_until == pytest.approx((now - 60_000) + 60 * 60_000)
    # 25% of the day gone is well past a 3% limit.
    assert engine.guard.blocked(engine.state, now) == "daily-loss-limit"


@pytest.mark.parametrize("prior_day", ["", "previous-utc-day"])
def test_restart_anchors_guards_without_a_seeded_day(tmp_path, monkeypatch, prior_day):
    """Fresh state (day == "") or a restart across UTC midnight must still anchor."""
    from hlbot.broker import LiveBroker

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass

    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "100"}}

        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "125.0"],
                                                     [now, "100.0"]],
                             "pnlHistory": [[midnight - 3_600_000, "0.0"], [now, "-25.0"]]}]]

        def user_fills(self, address):
            return [{"time": now - 60_000, "dir": "Close Long", "closedPnl": "-3.0"},
                    {"time": now - 120_000, "dir": "Close Long", "closedPnl": "-2.0"},
                    {"time": now - 180_000, "dir": "Close Long", "closedPnl": "-1.0"}]

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    engine.state.day = prior_day  # deliberately not today
    engine.state.equity = 100.0
    engine.state.day_start_equity = 100.0

    engine.reconcile_start(now)

    assert engine.state.day == utc_day(now)
    assert engine.state.day_start_equity == pytest.approx(125.0)
    assert engine.state.cooldown_until == pytest.approx((now - 60_000) + 60 * 60_000)
    assert engine.guard.blocked(engine.state, now) == "daily-loss-limit"


def test_post_fill_short_take_profit_never_goes_non_positive(tmp_path):
    now = 1_800_000_000_000
    # distance (1 ATR * stop_atr) * take_profit_r far exceeds the ~100 fill price.
    engine, _, _ = build(tmp_path, now, Side.SHORT, take_profit_r=500.0)
    assert engine.step(now) == "open:short"
    pos = engine.state.position
    assert pos is not None and pos.take_profit is None


def test_restart_keeps_a_spent_cooldown_spent(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass

    now = 1_800_000_000_000
    long_ago = now - 5 * 60 * 60_000

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "100"}}

        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[1, "100.0"]],
                             "pnlHistory": [[1, "0.0"]]}]]

        def user_fills(self, address):
            return [{"time": long_ago, "dir": "Close Long", "closedPnl": "-1.0"},
                    {"time": long_ago - 1, "dir": "Close Long", "closedPnl": "-1.0"},
                    {"time": long_ago - 2, "dir": "Close Long", "closedPnl": "-1.0"},
                    {"time": long_ago - 3, "dir": "Close Long", "closedPnl": "-1.0"}]

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    info = Info(now)
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    engine.state.day = utc_day(now)
    engine.state.equity = 100.0
    engine.state.day_start_equity = 100.0

    engine.reconcile_start(now)

    assert engine.state.consecutive_losses == 1  # 4 losses, limit 3
    assert engine.state.cooldown_until == 0
    assert engine.guard.blocked(engine.state, now) is None


def test_funding_is_prorated_to_the_bar_length(tmp_path):
    # 15m bars: one hour is four bars, so a 4bps/h rate costs 1bp per bar.
    now = 1_800_000_000_000
    engine, broker, info = build(tmp_path, now)
    broker.open(Side.LONG, 10, info.last_ts, 100.0)
    engine.state.position.stop = 1.0
    engine.state.last_candle_ts = info.last_ts
    info.funding = lambda coin: 0.0004
    before = engine.state.equity
    notional = engine.state.position.notional
    new_ts = info.last_ts + INTERVAL_MS["15m"]
    info.candles = lambda *a: [Candle(info.last_ts, 100, 100, 100, 100),
                               Candle(new_ts, 100, 100, 100, 100)]
    engine.step(new_ts + INTERVAL_MS["15m"])
    assert before - engine.state.equity == pytest.approx(notional * 0.0001)


def test_paper_replay_uses_historical_funding_rates(tmp_path):
    """MED-1: each unseen candle must use its own historical hourly rate."""
    now = 1_800_000_000_000
    step = INTERVAL_MS["15m"]
    engine, broker, info = build(tmp_path, now, slippage_bps=0.0, taker_fee_bps=0.0)
    assert engine.step(now) == "open:long"
    pos = engine.state.position
    assert pos is not None
    pos.stop, pos.take_profit = 1.0, None
    before, notional = engine.state.equity, pos.notional
    hour = now - now % 3_600_000
    older, newer = hour - 3_600_000 + step, hour + step
    engine.state.last_candle_ts = older - step
    warmup = [Candle(older - step * i, 100, 100.1, 99.9, 100) for i in range(61, 0, -1)]
    info.candles = lambda *args: warmup + [
        Candle(older, 100, 100.1, 99.9, 100),
        Candle(newer, 100, 100.1, 99.9, 100),
    ]
    info.funding = lambda coin: 0.0
    info.funding_history = lambda coin, start, end: [(hour - 3_600_000, 0.01), (hour, 0.02)]

    engine.step(newer + step)

    assert engine.state.equity == pytest.approx(before - notional * (0.01 / 4 + 0.02 / 4))


def test_paper_replay_falls_back_to_spot_funding_on_history_error(tmp_path):
    """MED-1: an unavailable history endpoint retains safe paper operation."""
    now = 1_800_000_000_000
    step = INTERVAL_MS["15m"]
    engine, broker, info = build(tmp_path, now, slippage_bps=0.0, taker_fee_bps=0.0)
    assert engine.step(now) == "open:long"
    pos = engine.state.position
    assert pos is not None
    pos.stop, pos.take_profit = 1.0, None
    before, notional = engine.state.equity, pos.notional
    last = info.last_ts + step
    engine.state.last_candle_ts = info.last_ts
    info.candles = lambda *args: [
        Candle(info.last_ts, 100, 100.1, 99.9, 100),
        Candle(last, 100, 100.1, 99.9, 100),
    ]
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise RuntimeError("funding history unavailable")

    info.funding_history = unavailable
    info.funding = lambda coin: 0.04
    engine.step(last + step)

    assert calls
    assert engine.state.equity == pytest.approx(before - notional * 0.01)


def test_open_survives_a_shutdown_during_the_fill(tmp_path):
    now = 1_800_000_000_000
    engine, broker, _ = build(tmp_path, now, close_on_exit=True)
    original = broker.open

    def open_then_stop(*args, **kwargs):
        fill = original(*args, **kwargs)
        engine.shutdown()  # SIGTERM lands between the fill and the stop anchor
        return fill

    broker.open = open_then_stop
    assert engine.step(now) == "open:long:closed"
    assert engine.state.position is None
    assert engine.state.trades == 1


def _live_broker_for_entry(tmp_path, monkeypatch, orders):
    from hlbot.broker import LiveBroker

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass
        def market_open(self, coin, is_buy, size, price, slippage):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(size), "avgPx": str(price)}}]}}}
        def order(self, coin, is_buy, size, price, order_type, reduce_only=False):
            orders.append(order_type)
            return {"status": "ok", "response": {"data": {"statuses": [
                {"resting": {"oid": 7}}]}}}
        def cancel(self, *a, **k): pass
        def market_close(self, coin, sz=None):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(sz), "avgPx": "100"}}]}}}

    class Info(FakeInfo):
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "1000"}}
        def user_abstraction(self, address): return "default"

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    now = 1_800_000_000_000
    c = cfg(close_on_exit=True)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    engine.state.equity = 1000.0
    engine.state.day_start_equity = 1000.0
    return engine, broker, now


def test_shutdown_during_live_entry_places_no_orphan_triggers(tmp_path, monkeypatch):
    orders: list = []
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, orders)
    original = broker.open

    def open_then_stop(*args, **kwargs):
        fill = original(*args, **kwargs)
        engine.shutdown()
        return fill

    broker.open = open_then_stop
    assert engine.step(now) == "open:long:closed"
    assert engine.state.position is None
    assert orders == []  # nothing left resting for a position that is gone


def test_exchange_close_sums_split_fill_chunks(tmp_path, monkeypatch):
    from hlbot.broker import LiveBroker
    from hlbot.models import Position

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass

    now = 1_800_000_100_000

    class Info(FakeInfo):
        def user_abstraction(self, address): return "default"
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "24.45"}}
        def user_fills(self, address):
            return [
                {"coin": "BTC", "time": now - 50_000, "dir": "Close Long",
                 "px": "200", "sz": "1", "fee": "0.09", "closedPnl": "-9.0"},  # older trade
                {"coin": "BTC", "time": now - 2_000, "dir": "Close Long",
                 "px": "57.40", "sz": "0.6", "fee": "0.012", "closedPnl": "-0.03"},
                {"coin": "BTC", "time": now - 1_000, "dir": "Close Long",
                 "px": "57.30", "sz": "0.4", "fee": "0.008", "closedPnl": "-0.02"},
            ]

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg()
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(), Guard(c), tmp_path, lambda m: None)
    engine.state.equity = 24.71
    engine.state.position = Position(Side.LONG, 1, 100.0, 99.0, 102.0, now - 60_000)
    engine.step(now)
    fill = engine.state.fills[-1]
    assert fill.size == pytest.approx(1.0)
    assert fill.price == pytest.approx(57.36)
    assert fill.fee == pytest.approx(0.02)
    assert fill.pnl == pytest.approx(-0.07)
    assert engine.state.realized_pnl == pytest.approx(-0.07)


def test_llm_cost_counters_wired_into_status_and_cost_log(tmp_path):
    c = cfg()
    info = FakeInfo(1_700_000_000_000)
    store = StateStore(tmp_path / "state.json")
    state = store.load(c.equity_usd)
    broker = PaperBroker(c, 2, state)
    strat = FakeStrategy()
    strat.log = None
    strat.cost_path = None
    strat.cost = {"calls": 3, "prompt_tokens": 3600, "completion_tokens": 270,
                  "est_usd": 0.01234}
    engine = Engine(c, info, broker, store, strat, Guard(c), tmp_path, lambda m: None)
    assert strat.cost_path == tmp_path / "llm_log.jsonl"  # engine wires the path
    engine.write_status(None, 100.0)
    payload = json.loads((tmp_path / "status.json").read_text())
    assert payload["llm_calls"] == 3 and payload["llm_est_usd"] == 0.0123


def test_ema_status_has_no_llm_fields(tmp_path):
    engine, _, _ = build(tmp_path, 1_700_000_000_000)
    engine.write_status(None, 100.0)
    payload = json.loads((tmp_path / "status.json").read_text())
    assert "llm_calls" not in payload


def test_engine_syncs_closed_trades_to_llm_strategy(tmp_path):
    class HistoryStrategy(FakeStrategy):
        def __init__(self):
            super().__init__()
            self.trade_history = []
            self.histories = []

        def evaluate(self, candles):
            self.histories.append(list(self.trade_history))
            return super().evaluate(candles)

    now = 1_800_000_000_000
    c = cfg()
    info = FakeInfo(now - INTERVAL_MS["15m"])
    store = StateStore(tmp_path / "state.json")
    state = store.load(c.equity_usd)
    broker = PaperBroker(c, 2, state)
    strat = HistoryStrategy()
    engine = Engine(c, info, broker, store, strat, Guard(c), tmp_path, lambda m: None)
    assert engine.step(now) == "open:long"
    assert strat.histories[-1] == []
    fill = broker.close(now, 100.0, "stop")
    engine._after_close(fill.pnl, now)
    info.last_ts = now  # a fresh closed candle after the trade
    assert engine.step(now + INTERVAL_MS["15m"]) == "flat"
    history = strat.histories[-1]
    assert len(history) == 1
    assert history[0]["side"] == "long"
    assert history[0]["reason"] == "stop"
    assert history[0]["net"] < 0


def test_engine_refreshes_bias_before_paid_call_and_survives_desk_errors(tmp_path):
    class Desk:
        def __init__(self, error=None):
            self.error = error
            self.refreshed = []
            self.calls = 0

        def refresh(self, now_ms):
            self.refreshed.append(now_ms)
            if self.error:
                raise self.error

        def current(self, now_ms):
            return None

    class BiasStrategy(FakeStrategy):
        def __init__(self, desk):
            super().__init__()
            self.bias_desk = desk
            self.order = []

        def evaluate(self, candles):
            self.order.append(("evaluate", len(self.bias_desk.refreshed)))
            return super().evaluate(candles)

    now = 1_800_000_000_000
    for error in (None, RuntimeError("desk down")):
        desk = Desk(error)
        c = cfg()
        store = StateStore(tmp_path / f"state-{bool(error)}.json")
        broker = PaperBroker(c, 2, store.load(c.equity_usd))
        strat = BiasStrategy(desk)
        engine = Engine(c, FakeInfo(now - INTERVAL_MS["15m"]), broker, store, strat,
                        Guard(c), tmp_path, lambda m: None)
        assert engine.step(now) == "open:long"  # a desk failure never blocks the trade
        assert desk.refreshed == [now]
        assert strat.order == [("evaluate", 1)]  # refreshed before the paid call


def test_engine_does_not_refresh_bias_when_entries_are_blocked(tmp_path):
    class Desk:
        refreshed = 0
        calls = 0

        def refresh(self, now_ms):
            Desk.refreshed += 1

        def current(self, now_ms):
            return None

    now = 1_800_000_000_000
    engine, _, _ = build(tmp_path, now)
    engine.strategy.bias_desk = Desk()
    engine.kill_file.write_text("halt\n", encoding="utf-8")
    assert engine.step(now) == "flat"
    assert Desk.refreshed == 0


def test_midnight_straddling_candle_uses_candle_day_for_spend_cap(tmp_path):
    """Spend cap checks must match LlmStrategy's candle-open UTC day at midnight."""
    class Desk:
        def __init__(self):
            self.refreshed = 0
            self.calls = 0

        def refresh(self, now_ms):
            self.refreshed += 1

        def current(self, now_ms):
            return None

    class CappedStrategy(FakeStrategy):
        def __init__(self, capped_day, desk):
            super().__init__()
            self.capped_day = capped_day
            self.bias_desk = desk
            self.seen_spend_ts = []

        def spend_blocked(self, ts=None):
            self.seen_spend_ts.append(ts)
            return ts is not None and utc_day(ts) == self.capped_day

    base = 1_800_000_000_000
    midnight = base - base % 86_400_000
    candle_ts = midnight - INTERVAL_MS["15m"]  # day D 23:45 UTC
    now_ms = midnight + 5_000                   # day D+1 00:00:05 UTC

    # Flat entry path: neither bias desk nor strategy.evaluate should run.
    desk = Desk()
    c = cfg()
    store = StateStore(tmp_path / "flat-state.json")
    broker = PaperBroker(c, 2, store.load(c.equity_usd))
    strat = CappedStrategy(utc_day(candle_ts), desk)
    engine = Engine(c, FakeInfo(candle_ts), broker, store, strat,
                    Guard(c), tmp_path, lambda m: None)
    assert engine.step(now_ms) == "flat"
    assert desk.refreshed == 0
    assert strat.calls == 0
    assert strat.seen_spend_ts == [candle_ts]
    # Direct _refresh_bias check confirms spend_ts overrides wall-clock now_ms.
    engine._refresh_bias(now_ms, spend_ts=candle_ts)
    assert desk.refreshed == 0
    assert strat.seen_spend_ts == [candle_ts, candle_ts]

    # reverse_exit path: held position also skips evaluate using candle_ts.
    desk_rev = Desk()
    c_rev = cfg(reverse_exit=True)
    store_rev = StateStore(tmp_path / "rev-state.json")
    state_rev = store_rev.load(c_rev.equity_usd)
    broker_rev = PaperBroker(c_rev, 2, state_rev)
    broker_rev.open(Side.LONG, 1.0, candle_ts - INTERVAL_MS["15m"], 100.0)
    state_rev.position.stop = 50.0
    store_rev.save(state_rev)
    strat_rev = CappedStrategy(utc_day(candle_ts), desk_rev)
    engine_rev = Engine(c_rev, FakeInfo(candle_ts), broker_rev, store_rev, strat_rev,
                        Guard(c_rev), tmp_path, lambda m: None)
    assert engine_rev.step(now_ms) == "hold"
    assert strat_rev.calls == 0
    assert strat_rev.seen_spend_ts == [candle_ts]


def test_bias_refresh_spend_counts_toward_daily_spend_cap(tmp_path):
    """BiasDesk spend must feed the daily spend cap without inflating llm_calls."""
    from hlbot.llm import LlmStrategy

    class DummyClient:
        last_usage = {"prompt_tokens": 0, "completion_tokens": 0}

        def complete(self, prompt):
            raise AssertionError("entry model should not be called")

    class BillingDesk:
        def __init__(self, cost_per_refresh):
            self.cost_per_refresh = cost_per_refresh
            self.calls = 0
            self.est_usd = 0.0

        def refresh(self, now_ms):
            self.calls += 1
            self.est_usd += self.cost_per_refresh

        def current(self, now_ms):
            return None

    candle_ts = 1_800_000_000_000
    c = cfg(llm_daily_spend_cap_usd=0.01)
    store = StateStore(tmp_path / "bias-cap.json")
    broker = PaperBroker(c, 2, store.load(c.equity_usd))
    strat = LlmStrategy(c, DummyClient())
    desk = BillingDesk(0.01)
    strat.bias_desk = desk
    engine = Engine(c, FakeInfo(candle_ts), broker, store, strat,
                    Guard(c), tmp_path, lambda m: None)

    engine._refresh_bias(candle_ts + 5_000, spend_ts=candle_ts)
    assert desk.calls == 1
    assert strat.cost["day"] == utc_day(candle_ts)
    assert strat.cost["day_est_usd"] == pytest.approx(0.01)
    assert strat.cost["calls"] == 0
    assert strat.spend_blocked(candle_ts) is True

    # Once capped, a second refresh is skipped.
    engine._refresh_bias(candle_ts + 10_000, spend_ts=candle_ts)
    assert desk.calls == 1

    # Older UTC day never clobbers a newer day's spend bucket.
    next_day_ts = candle_ts + 86_400_000
    strat.record_spend(next_day_ts, 0.002)
    assert strat.cost["day"] == utc_day(next_day_ts)
    assert strat.cost["day_est_usd"] == pytest.approx(0.002)
    strat.record_spend(candle_ts, 0.5)
    assert strat.cost["day"] == utc_day(next_day_ts)
    assert strat.cost["day_est_usd"] == pytest.approx(0.002)

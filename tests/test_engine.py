from __future__ import annotations

import json

import pytest

from hlbot.config import Config
from hlbot.engine import INTERVAL_MS, Engine
from hlbot.models import Candle, Side, Signal
from hlbot.risk import Guard, utc_day
from hlbot.broker import BrokerError, PaperBroker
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

    def frontend_open_orders(self, address):
        return []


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
    broker.guard_baseline = lambda ts: {"day_open": 10_000.0, "trailing_losses": 0,
                                        "last_loss_ms": 0}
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
    c = cfg(close_on_exit=True)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(side=Side.SHORT), Guard(c), tmp_path, lambda m: None)
    engine.state.position = Position(Side.LONG, 1, 100.0, 99.0, 102.0, info.last_ts)
    engine.state.last_candle_ts = info.last_ts - INTERVAL_MS["15m"]
    assert engine.step(now) == "exit:signal"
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


def _live_engine_with_day_open(tmp_path, monkeypatch, account_value: str, day_open: str,
                               orders: list | None = None):
    """A LiveBroker over an account worth ``account_value`` whose exchange
    portfolio history opened the UTC day at ``day_open``. Market orders are
    recorded in ``orders`` so a blocking test can assert none were sent.
    """
    from hlbot.broker import LiveBroker

    now = 1_800_000_000_000
    midnight = now - now % 86_400_000
    orders = [] if orders is None else orders

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass
        def market_open(self, coin, is_buy, size, price, slippage):
            orders.append(("open", coin, is_buy, size, price))
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(size), "avgPx": str(price)}}]}}}
        def order(self, coin, is_buy, size, price, order_type, reduce_only=False):
            orders.append(("trigger", order_type["trigger"]["tpsl"]))
            return {"status": "ok", "response": {"data": {"statuses": [
                {"resting": {"oid": 7}}]}}}
        def cancel(self, *a, **k): pass
        def market_close(self, coin, sz=None):
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(sz), "avgPx": "100"}}]}}}

    class Info(FakeInfo):
        def user_abstraction(self, address): return "default"
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": account_value}}
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, day_open],
                                                     [now, account_value]],
                             "pnlHistory": [[midnight - 3_600_000, "0.0"]]}]]
        def user_fills(self, address): return []
        def frontend_open_orders(self, address): return []

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg(daily_loss_limit_pct=3)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    engine = Engine(c, info, broker, StateStore(tmp_path / "state.json"),
                    FakeStrategy(), Guard(c), tmp_path, lambda message: None)
    return engine, now, orders


def test_first_start_anchors_exchange_day_open_and_blocks_entry(tmp_path, monkeypatch):
    # 100 -> 90 against a 3% limit: the exchange says the day opened at 100,
    # so it is already past the limit. Baselining a fresh state at the current
    # equity (the old first-start default) hid the loss and let a fake order
    # through.
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "90", "100.0")
    assert engine.state.day == ""

    engine.reconcile_start(now)
    assert engine.state.day == utc_day(now)
    assert engine.state.day_start_equity == pytest.approx(100.0)
    assert engine.guard.blocked(engine.state, now) == "daily-loss-limit"

    assert engine.step(now) == "flat"
    assert engine.state.position is None
    assert orders == []
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == "daily-loss-limit"


def test_day_rollover_anchors_exchange_day_open_and_blocks_entry(tmp_path, monkeypatch):
    # Running across UTC midnight: yesterday's last equity (90) coincides with
    # today's, but the exchange day opened at 95, so the day is 5.3% down.
    # roll_day alone would re-baseline at 90, read the day as flat and trade.
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "90", "95.0")
    engine.state.day = utc_day(now - 86_400_000)
    engine.state.day_start_equity = 100.0
    engine.state.equity = 90.0

    assert engine.step(now) == "flat"
    assert engine.state.day == utc_day(now)
    assert engine.state.day_start_equity == pytest.approx(95.0)
    assert engine.state.position is None
    assert orders == []
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == "daily-loss-limit"


def test_first_start_under_the_day_limit_still_enters(tmp_path, monkeypatch):
    # Negative control: 100 -> 99 is inside the 3% limit, so anchoring the day
    # from the exchange must not blanket-block entries.
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "99", "100.0")
    engine.reconcile_start(now)
    assert engine.state.day_start_equity == pytest.approx(100.0)

    assert engine.step(now) == "open:long"
    assert engine.state.position is not None
    assert orders and orders[0][0] == "open"


def test_day_rollover_under_the_day_limit_still_enters(tmp_path, monkeypatch):
    # Negative control for the rollover path: a 1% day loss is allowed through.
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "99", "100.0")
    engine.state.day = utc_day(now - 86_400_000)
    engine.state.day_start_equity = 100.0
    engine.state.equity = 100.0

    assert engine.step(now) == "open:long"
    assert engine.state.day == utc_day(now)
    assert engine.state.day_start_equity == pytest.approx(100.0)
    assert orders and orders[0][0] == "open"


@pytest.mark.parametrize("saved_day", ["", "yesterday", "today"])
def test_unavailable_exchange_day_baseline_blocks_until_retry(tmp_path, monkeypatch, saved_day):
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "99", "100.0")
    if saved_day:
        engine.state.day = utc_day(now if saved_day == "today" else now - 86_400_000)
        engine.state.day_start_equity = 99.0
    original_portfolio = engine.info.portfolio
    engine.info.portfolio = lambda address: (_ for _ in ()).throw(OSError("portfolio unavailable"))

    engine.reconcile_start(now)
    assert engine.step(now) == "flat"
    assert engine.state.day == (utc_day(now) if saved_day == "today" else
                                utc_day(now - 86_400_000) if saved_day else "")
    assert engine.state.day_start_equity == pytest.approx(99.0)
    assert engine.state.position is None
    assert orders == []
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == "day-baseline-unavailable"

    # A later poll with portfolio history restored re-anchors before entry.
    engine.info.portfolio = original_portfolio
    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy()
    assert engine.step(now + INTERVAL_MS["15m"]) == "open:long"
    assert engine.state.day == utc_day(now)
    assert engine.state.day_start_equity == pytest.approx(100.0)
    assert orders and orders[0][0] == "open"


def test_unavailable_baseline_does_not_block_an_already_anchored_day(tmp_path, monkeypatch):
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "99", "100.0")
    engine.reconcile_start(now)
    engine.info.portfolio = lambda address: (_ for _ in ()).throw(OSError("portfolio unavailable"))

    assert engine.step(now) == "open:long"
    assert engine.state.day_start_equity == pytest.approx(100.0)
    assert orders and orders[0][0] == "open"


def test_recovered_baseline_still_enforces_day_loss(tmp_path, monkeypatch):
    engine, now, orders = _live_engine_with_day_open(tmp_path, monkeypatch, "90", "100.0")
    portfolio = engine.info.portfolio
    engine.info.portfolio = lambda address: None
    engine.reconcile_start(now)
    assert engine.step(now) == "flat"
    assert orders == []

    engine.info.portfolio = portfolio
    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy()
    assert engine.step(now + INTERVAL_MS["15m"]) == "flat"
    assert engine.state.day_start_equity == pytest.approx(100.0)
    assert orders == []
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == "daily-loss-limit"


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
        def frontend_open_orders(self, address): return []

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    now = 1_800_000_000_000
    c = cfg(close_on_exit=True)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    broker.guard_baseline = lambda ts: {"day_open": 1000.0, "trailing_losses": 0,
                                        "last_loss_ms": 0}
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


def test_requested_shutdown_waits_for_live_entry_triggers(tmp_path, monkeypatch):
    orders: list = []
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, orders)
    original_open = broker.open
    original_step = engine.step
    events = []

    def open_then_request_stop(*args, **kwargs):
        fill = original_open(*args, **kwargs)
        engine.stopping = True  # the CLI signal handler's only mutation
        return fill

    broker.open = open_then_request_stop
    broker.exchange.cancel = lambda *a: {"status": "ok", "response": {"data": {"statuses": ["success"]}}}
    broker.exchange.market_close = lambda *a: (
        events.append("close") or {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": str(a[1]), "avgPx": "100"}}]}}})
    engine.step = lambda: original_step(now)
    engine.run(once=True)
    assert len(orders) == 2  # both triggers were placed before the close
    assert events == ["close"]
    assert engine.state.position is None


def test_filled_stop_does_not_market_close_again(tmp_path, monkeypatch):
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    broker.exchange.order = lambda *a, **k: {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 42, "totalSz": "5", "avgPx": "99"}}]}}}
    broker.exchange.market_close = lambda *a: pytest.fail("must not send another close")
    assert engine.step(now) == "exchange-close"
    assert engine.state.position is None


def test_filled_target_cancels_orphan_stop(tmp_path, monkeypatch):
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    calls = []

    def order(coin, buy, size, price, order_type, reduce_only=False):
        if order_type["trigger"]["tpsl"] == "sl":
            return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 7}}]}}}
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"oid": 8, "totalSz": str(size), "avgPx": str(price)}}]}}}

    broker.exchange.order = order
    broker.exchange.cancel = lambda coin, oid: (
        calls.append(oid) or {"status": "ok", "response": {"data": {"statuses": ["success"]}}})
    engine.info.frontend_open_orders = lambda address: [
        {"coin": "BTC", "oid": 7, "isTrigger": True, "reduceOnly": True}]
    broker.exchange.market_close = lambda *a: pytest.fail("already flat")
    assert engine.step(now) == "exchange-close"
    assert calls == [7]
    assert engine.state.position is None


def test_lost_trigger_response_recovers_order_before_flattening(tmp_path, monkeypatch):
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    cancelled = []

    def user_state(address):
        pos = engine.state.position
        positions = [] if pos is None else [{"position": {
            "coin": "BTC", "szi": str(pos.size), "entryPx": str(pos.entry)}}]
        return {"assetPositions": positions, "marginSummary": {"accountValue": "1000"}}

    def lost_response(*a, **k):
        raise RuntimeError("response lost after stop rested")

    engine.info.user_state = user_state
    engine.info.frontend_open_orders = lambda address: [
        {"coin": "BTC", "oid": 42, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "98", "sz": "5"}]
    broker.exchange.order = lost_response
    broker.exchange.cancel = lambda coin, oid: (
        cancelled.append(oid) or {"status": "ok", "response": {"data": {"statuses": ["success"]}}})
    with pytest.raises(RuntimeError, match="response lost"):
        engine.step(now)
    assert cancelled == [42]
    assert engine.state.position is None


def test_unknown_trigger_orders_halt_without_another_close(tmp_path, monkeypatch):
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    engine.info.user_state = lambda address: {"assetPositions": [
        {"position": {"coin": "BTC", "szi": "5", "entryPx": "100"}}],
        "marginSummary": {"accountValue": "1000"}}
    broker.exchange.order = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("response lost"))
    engine.info.frontend_open_orders = lambda address: (_ for _ in ()).throw(RuntimeError("offline"))
    broker.exchange.market_close = lambda *a: pytest.fail("must not close with unknown triggers")
    with pytest.raises(BrokerError, match="trigger orders uncertain"):
        engine.step(now)
    assert engine.state.position is not None
    assert engine.state.halted_reason and "uncertain" in engine.state.halted_reason
    engine.shutdown()
    assert engine.state.position is not None


def test_lost_entry_response_persists_halt(tmp_path, monkeypatch):
    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    broker.exchange.market_open = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout"))
    original_step = engine.step
    engine.step = lambda: original_step(now)
    engine.run(once=True)
    assert engine.state.position is None
    assert "entry outcome uncertain" in engine.store.load(1000).halted_reason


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


def test_close_fill_matching_rejects_incomplete_or_unrelated_orders(tmp_path, monkeypatch):
    from hlbot.models import Position

    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    pos = Position(Side.LONG, 1, 100, 99, 102, now - 60_000)
    broker.stop_oid = 42
    engine.info.user_fills = lambda address: [
        {"coin": "BTC", "time": now - 2_000, "dir": "Close Long", "oid": 42,
         "sz": "0.4", "px": "99", "fee": "0.01", "closedPnl": "-0.1"},
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": 77,
         "sz": "1", "px": "101", "fee": "0.02", "closedPnl": "1"},
    ]
    assert engine._closed_fill_totals(pos, 100) is None
    engine.info.user_fills = lambda address: [
        {"coin": "BTC", "time": now - 2_000, "dir": "Close Long", "oid": 42,
         "sz": "0.6", "px": "99", "fee": "0.01", "closedPnl": "-0.1"},
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": 42,
         "sz": "0.4", "px": "98", "fee": "0.01", "closedPnl": "-0.2"},
    ]
    assert engine._closed_fill_totals(pos, 100)[0] == pytest.approx(-0.32)


def test_missing_exchange_close_fills_halts_new_entries(tmp_path, monkeypatch):
    from hlbot.models import Position

    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    broker.stop_oid = 42
    engine.state.position = Position(Side.LONG, 1, 100, 99, 102, now - 60_000)
    engine.info.user_fills = lambda address: [
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": 42,
         "sz": "0.4", "px": "99", "fee": "0.01", "closedPnl": "-0.1"}]
    assert engine.step(now) == "exchange-close"
    assert engine.state.position is None
    assert engine.state.halted_reason == "exchange close fills missing or incomplete; inspect"
    assert engine.guard.blocked(engine.state, now) == engine.state.halted_reason
    assert engine.state.trades == 0
    assert engine.state.realized_pnl == 0
    assert engine.state.pending_close is not None
    engine.store.save(engine.state)
    assert engine.store.load(1000).pending_close == engine.state.pending_close
    engine.state = engine.store.load(1000)
    broker.attach(engine.state)
    broker.stop_oid = broker.tp_oid = None

    engine.info.user_fills = lambda address: [
        {"coin": "BTC", "time": now, "dir": "Close Long", "oid": 77,
         "sz": "1", "px": "101", "fee": "0.01", "closedPnl": "1"},
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": 42,
         "sz": "1", "px": "99", "fee": "0.01", "closedPnl": "-1"}]
    assert engine.step(now + 1000) == "exchange-close"
    assert engine.state.pending_close is None
    assert engine.state.realized_pnl == pytest.approx(-1.01)
    assert engine.state.trades == 1
    assert engine.state.halted_reason  # recovery must not automatically resume trading


@pytest.mark.parametrize("oid,direction", [(None, "Close Long"), (42, "Close Short")])
def test_close_fill_requires_known_order_and_matching_side(tmp_path, monkeypatch, oid, direction):
    from hlbot.models import Position

    engine, broker, now = _live_broker_for_entry(tmp_path, monkeypatch, [])
    broker.stop_oid = 42
    engine.info.user_fills = lambda address: [
        {"coin": "BTC", "time": now, "dir": direction, "oid": oid,
         "sz": "1", "px": "99", "fee": "0.01", "closedPnl": "-1"}]
    assert engine._closed_fill_totals(Position(Side.LONG, 1, 100, 99), 100) is None


def _live_engine_with_exchange_position(tmp_path, monkeypatch, triggers,
                                        strategy_side: Side = Side.SHORT):
    from hlbot.broker import LiveBroker

    now = 1_800_000_000_000
    midnight = now - now % 86_400_000
    orders: list = []
    exchange_state = {"open": True, "fills": []}

    class Ex:
        def __init__(self, *a, **k): pass
        def update_leverage(self, *a, **k): pass
        def market_open(self, coin, is_buy, size, price, slippage):
            orders.append(("open", coin, is_buy, size, price))
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(size), "avgPx": str(price)}}]}}}
        def order(self, coin, is_buy, size, price, order_type, reduce_only=False):
            orders.append(("trigger", order_type["trigger"]["tpsl"]))
            return {"status": "ok", "response": {"data": {"statuses": [
                {"resting": {"oid": 99}}]}}}
        def cancel(self, coin, oid):
            orders.append(("cancel", coin, oid))
            return {"status": "ok", "response": {"data": {"statuses": ["success"]}}}
        def market_close(self, coin, sz=None):
            orders.append(("close", coin, sz))
            return {"status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": str(sz), "avgPx": "100"}}]}}}

    class Info(FakeInfo):
        def user_abstraction(self, address): return "default"
        def user_state(self, address):
            positions = ([{"position": {"coin": "BTC", "szi": "1", "entryPx": "100"}}]
                         if exchange_state["open"] else [])
            return {"assetPositions": positions, "marginSummary": {"accountValue": "1000"}}
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "1000.0"],
                                                     [now, "1000.0"]],
                             "pnlHistory": [[midnight - 3_600_000, "0.0"]]}]]
        def user_fills(self, address): return list(exchange_state["fills"])
        def frontend_open_orders(self, address):
            if callable(triggers):
                return triggers()
            return list(triggers)

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    c = cfg(close_on_exit=True)
    info = Info(now - INTERVAL_MS["15m"])
    broker = LiveBroker(c, info, object(), "0xabc", 2)
    store = StateStore(tmp_path / "state.json")
    engine = Engine(c, info, broker, store, FakeStrategy(side=strategy_side),
                    Guard(c), tmp_path, lambda message: None)
    return engine, broker, now, orders, exchange_state


@pytest.mark.parametrize("case,triggers", [
    ("no-triggers", []),
    ("tp-only", [{"coin": "BTC", "oid": 52, "isTrigger": True, "reduceOnly": True, "triggerPx": "105.0"}]),
    ("lookup-error", lambda: (_ for _ in ()).throw(RuntimeError("open orders unavailable"))),
])
def test_adopted_position_without_protective_stop_halts_and_blocks_trading(
        tmp_path, monkeypatch, case, triggers):
    engine, broker, now, orders, exchange_state = _live_engine_with_exchange_position(
        tmp_path, monkeypatch, triggers, strategy_side=Side.SHORT)

    engine.reconcile_start(now)
    assert engine.state.position is not None
    assert engine.state.position.stop == 0.0
    assert broker.stop_oid is None
    assert engine.state.halted_reason is not None
    assert "protective stop" in engine.state.halted_reason
    # Halt persists across reload.
    assert engine.store.load(1000.0).halted_reason == engine.state.halted_reason

    # Opposite strategy signal must not execute a discretionary close while halted.
    assert engine.step(now) == "hold"
    assert engine.state.position is not None
    assert orders == []
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["halted"] == engine.state.halted_reason
    assert status["blocked"] == engine.state.halted_reason

    # Shutdown with close_on_exit=True must not market-close a halted inspection position.
    engine.shutdown()
    assert engine.state.position is not None
    assert orders == []

    # Even after the exchange position closes externally, no new entry is permitted.
    exchange_state["open"] = False
    engine.info.frontend_open_orders = lambda address: []
    exchange_state["fills"] = [
        {"coin": "BTC", "time": now + 1_000, "dir": "Close Long",
         "oid": 52 if case == "tp-only" else 88,
         "sz": "1", "px": "100", "fee": "0.01", "closedPnl": "0.0"}]
    assert engine.step(now + 2_000) == "exchange-close"
    assert engine.state.position is None
    assert engine.state.pending_close is None
    assert engine.state.halted_reason is not None
    assert "protective stop" in engine.state.halted_reason

    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy(side=Side.LONG)
    assert engine.step(now + INTERVAL_MS["15m"]) == "flat"
    assert engine.state.position is None
    assert orders == []


def test_matched_position_without_protective_stop_halts_and_blocks_trading(tmp_path, monkeypatch):
    from hlbot.models import Position

    # Stale local stop exists in state.json, but exchange only has a TP (no stop).
    tp_only = [{"coin": "BTC", "oid": 52, "isTrigger": True, "reduceOnly": True, "triggerPx": "105.0"}]
    engine, broker, now, orders, _ = _live_engine_with_exchange_position(
        tmp_path, monkeypatch, tp_only, strategy_side=Side.SHORT)
    engine.state.position = Position(Side.LONG, 1.0, 100.0, 99.0, 105.0, now - 60_000)

    engine.reconcile_start(now)
    assert broker.stop_oid is None
    assert engine.state.halted_reason is not None
    assert "protective stop" in engine.state.halted_reason
    assert engine.store.load(1000.0).halted_reason == engine.state.halted_reason

    assert engine.step(now) == "hold"
    assert engine.state.position is not None
    assert orders == []


def test_adopted_position_with_verified_stop_continues_trading(tmp_path, monkeypatch):
    # Negative control: an adopted position with a confirmed resting stop
    # trigger must not halt and continues managing exits and subsequent entries.
    triggers = [{"coin": "BTC", "oid": 41, "isTrigger": True, "reduceOnly": True, "triggerPx": "99.0"}]
    engine, broker, now, orders, exchange_state = _live_engine_with_exchange_position(
        tmp_path, monkeypatch, triggers, strategy_side=Side.SHORT)

    engine.reconcile_start(now)
    assert engine.state.halted_reason is None
    assert engine.state.position is not None
    assert engine.state.position.stop == 99.0
    assert broker.stop_oid == 41
    assert engine.store.load(1000.0).halted_reason is None

    # Opposite cross closes normally and cancels the recovered stop.
    assert engine.step(now) == "exit:signal"
    assert engine.state.position is None
    assert ("cancel", "BTC", 41) in orders
    assert ("close", "BTC", 1.0) in orders

    # Once flat, subsequent valid entries are allowed.
    exchange_state["open"] = False
    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy(side=Side.LONG)
    assert engine.step(now + INTERVAL_MS["15m"]) == "open:long"
    assert engine.state.position is not None
    assert any(o[0] == "open" for o in orders)


@pytest.mark.parametrize("filled_leg,filled_oid,filled_px,filled_pnl,orphan_oid,orphan_px", [
    ("stop", 41, "99", "-1.0", 42, "105"),
    ("target", 42, "105", "5.0", 41, "99"),
])
def test_exchange_close_cancels_orphan_opposite_trigger_and_allows_reentry(
        tmp_path, monkeypatch, filled_leg, filled_oid, filled_px, filled_pnl, orphan_oid, orphan_px):
    from hlbot.models import Position

    resting = [
        {"coin": "BTC", "oid": orphan_oid, "isTrigger": True, "reduceOnly": True, "triggerPx": orphan_px},
        {"coin": "ETH", "oid": 999, "isTrigger": True, "reduceOnly": True, "triggerPx": "10"},
    ]
    engine, broker, now, orders, exchange_state = _live_engine_with_exchange_position(
        tmp_path, monkeypatch, lambda: list(resting), strategy_side=Side.LONG)
    original_cancel = broker.exchange.cancel

    def cancel_and_remove(coin, oid):
        resting[:] = [o for o in resting if not (o["coin"] == coin and o["oid"] == oid)]
        return original_cancel(coin, oid)

    broker.exchange.cancel = cancel_and_remove
    engine.reconcile_start(now)
    # Seed the live position with both resting triggers attached.
    engine.state.halted_reason = None
    engine.state.position = Position(Side.LONG, 1.0, 100.0, 99.0, 105.0, now - 60_000)
    broker.stop_oid, broker.tp_oid = 41, 42
    exchange_state["open"] = False
    exchange_state["fills"] = [
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": filled_oid,
         "sz": "1", "px": filled_px, "fee": "0.01", "closedPnl": filled_pnl}]

    assert engine.step(now) == "exchange-close"
    assert ("cancel", "BTC", orphan_oid) in orders
    assert [o for o in resting if o["coin"] == "BTC"] == []
    assert [o for o in resting if o["coin"] == "ETH"] == [
        {"coin": "ETH", "oid": 999, "isTrigger": True, "reduceOnly": True, "triggerPx": "10"}]
    assert engine.state.position is None
    assert (broker.stop_oid, broker.tp_oid) == (None, None)
    assert engine.state.halted_reason is None

    # Clean orphan cancellation allows a subsequent entry on the next candle.
    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy(side=Side.LONG)
    assert engine.step(now + INTERVAL_MS["15m"]) == "open:long"
    assert any(o[0] == "open" for o in orders)


@pytest.mark.parametrize("failure_mode", ["lookup-error", "cancel-rejected", "cancel-error"])
def test_ambiguous_orphan_trigger_cancellation_halts_and_preserves_protection(
        tmp_path, monkeypatch, failure_mode):
    from hlbot.models import Position

    orphan = [{"coin": "BTC", "oid": 42, "isTrigger": True, "reduceOnly": True, "triggerPx": "105"}]
    triggers = (
        (lambda: (_ for _ in ()).throw(RuntimeError("open orders unavailable")))
        if failure_mode == "lookup-error" else orphan
    )
    engine, broker, now, orders, exchange_state = _live_engine_with_exchange_position(
        tmp_path, monkeypatch, triggers, strategy_side=Side.LONG)
    engine.reconcile_start(now)
    engine.state.halted_reason = None
    engine.state.position = Position(Side.LONG, 1.0, 100.0, 99.0, 105.0, now - 60_000)
    broker.stop_oid, broker.tp_oid = 41, 42
    exchange_state["open"] = False
    exchange_state["fills"] = [
        {"coin": "BTC", "time": now - 1_000, "dir": "Close Long", "oid": 41,
         "sz": "1", "px": "99", "fee": "0.01", "closedPnl": "-1.0"}]

    if failure_mode == "cancel-rejected":
        broker.exchange.cancel = lambda coin, oid: {
            "status": "ok", "response": {"data": {"statuses": [{"error": "cancel rejected"}]}}}
    elif failure_mode == "cancel-error":
        broker.exchange.cancel = lambda coin, oid: (_ for _ in ()).throw(RuntimeError("cancel timeout"))

    assert engine.step(now) == "exchange-close"
    assert engine.state.halted_reason is not None
    assert "orphan trigger cleanup uncertain" in engine.state.halted_reason
    assert engine.store.load(1000.0).halted_reason == engine.state.halted_reason
    # Protection state must not be cleared on ambiguous cancellation.
    assert (broker.stop_oid, broker.tp_oid) == (41, 42)
    assert engine.state.position is not None
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["halted"] == engine.state.halted_reason
    assert status["blocked"] == engine.state.halted_reason

    # Subsequent poll must not open any new entry.
    engine.info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy(side=Side.LONG)
    engine.step(now + INTERVAL_MS["15m"])
    assert not any(o[0] == "open" for o in orders)


def test_paper_day_guard_marks_unrealized_loss_and_recovers(tmp_path):
    now = 1_800_000_000_000
    sent: list[str] = []
    engine, broker, info = build(tmp_path, now, notify=sent.append,
                                 daily_loss_limit_pct=3.0, max_notional_pct=100.0)
    engine.state.day = utc_day(now)
    engine.state.day_start_equity = 10_000.0
    broker.open(Side.LONG, 100.0, info.last_ts, 100.0)
    engine.state.position.stop = 1.0  # keep open during mark swings
    engine.state.last_candle_ts = info.last_ts
    realized_before = engine.state.equity

    # 10% unrealized loss trips the 3% guard without altering realized equity.
    info.mid = lambda coin: 90.0
    assert engine.step(now) == "hold"
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["blocked"] == "daily-loss-limit"
    assert status["day_loss_pct"] >= 10.0
    assert engine.state.equity == pytest.approx(realized_before)
    assert engine._blocked(now, False, 90.0) == "daily-loss-limit"
    assert len(sent) == 1 and "daily-loss-limit" in sent[0]

    # Price recovery back inside 3% clears the guard.
    info.mid = lambda coin: 99.0
    assert engine.step(now) == "hold"
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["blocked"] is None
    assert status["day_loss_pct"] < 3.0
    assert engine.state.equity == pytest.approx(realized_before)

    # Crossing UTC midnight with unrealized gain anchors day_start_equity at marked equity;
    # closing after a >3% intraday pullback then blocks a subsequent entry on the new day.
    next_day = now + 86_400_000
    info.last_ts = next_day - INTERVAL_MS["15m"]
    engine.state.last_candle_ts = info.last_ts
    info.mid = lambda coin: 110.0
    assert engine.step(next_day) == "hold"
    assert engine.state.day == utc_day(next_day)
    assert engine.state.day_start_equity == pytest.approx(broker.equity(110.0))

    broker.close(next_day, 105.0, "signal")
    info.mid = lambda coin: 105.0
    info.last_ts += INTERVAL_MS["15m"]
    engine.strategy = FakeStrategy(side=Side.LONG)
    assert engine.step(next_day + INTERVAL_MS["15m"]) == "flat"
    assert engine.state.position is None
    assert json.loads((tmp_path / "status.json").read_text())["blocked"] == "daily-loss-limit"


def test_engine_run_once_returns_false_on_error_and_true_on_success(tmp_path):
    from hlbot.api import ApiError

    now = 1_800_000_000_000
    engine, _, info = build(tmp_path, now)
    original_candles = info.candles
    info.candles = lambda *a: (_ for _ in ()).throw(ApiError("synthetic outage"))

    assert engine.run(once=True) is False
    assert json.loads((tmp_path / "status.json").read_text())["error"] == "synthetic outage"

    info.candles = original_candles
    original_step = engine.step
    engine.step = lambda: original_step(now)
    assert engine.run(once=True) is True
    assert json.loads((tmp_path / "status.json").read_text())["error"] is None


def test_paper_replay_uses_historical_funding_not_spot(tmp_path):
    """MED-1: unseen bars must pay contemporaneous fundingHistory rates."""
    now = 1_800_000_000_000
    step = INTERVAL_MS["15m"]
    engine, broker, info = build(tmp_path, now, slippage_bps=0.0, taker_fee_bps=0.0)
    # Open a long, then pretend we missed two bars while funding spiked.
    assert engine.step(now) == "open:long"
    pos = engine.state.position
    assert pos is not None
    pos.stop = 1.0  # keep the position through the replay
    pos.take_profit = None
    entry_equity = engine.state.equity
    notional = pos.notional
    hour = (now // 3_600_000) * 3_600_000
    info.funding = lambda coin: 0.0  # spot would charge nothing

    def funding_history(coin, start, end=None):
        return [(hour - 3_600_000, 0.01), (hour, 0.02)]

    info.funding_history = funding_history
    # Two unseen bars in different UTC hours so rates differ.
    older = hour - 3_600_000 + step
    newer = hour + step
    engine.state.last_candle_ts = older - step  # both older and newer are unseen
    warmup = [Candle(older - step * (i + 1), 100, 100.1, 99.9, 100) for i in range(60, 0, -1)]
    info.candles = lambda coin, interval, start, end: warmup + [
        Candle(older, 100, 100.1, 99.9, 100), Candle(newer, 100, 100.1, 99.9, 100),
    ]
    engine.step(newer + step)
    # 15m bars: 0.01/4 + 0.02/4 of notional (bar_funding prorates).
    expected = notional * (0.01 / 4 + 0.02 / 4)
    assert engine.state.equity == pytest.approx(entry_equity - expected)
    assert pos.funding_paid == pytest.approx(expected)


def test_paper_funding_falls_back_to_spot_when_history_fails(tmp_path):
    now = 1_800_000_000_000
    step = INTERVAL_MS["15m"]
    engine, broker, info = build(tmp_path, now, slippage_bps=0.0, taker_fee_bps=0.0)
    assert engine.step(now) == "open:long"
    pos = engine.state.position
    pos.stop = 1.0
    pos.take_profit = None
    before = engine.state.equity
    engine.state.last_candle_ts = now - 2 * step
    info.funding = lambda coin: 0.04  # 4% per hour → 1% per 15m bar

    def boom(*a, **k):
        raise RuntimeError("fundingHistory down")

    info.funding_history = boom
    last = now - step
    info.candles = lambda coin, interval, start, end: [
        Candle(last - step * i, 100, 100.1, 99.9, 100) for i in range(60, -1, -1)
    ]
    engine.step(now)
    assert engine.state.equity == pytest.approx(before - pos.notional * 0.01)

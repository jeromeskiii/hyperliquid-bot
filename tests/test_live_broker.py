from __future__ import annotations

import pytest

from hlbot.broker import BrokerError, LiveBroker
from hlbot.config import Config
from hlbot.models import AccountState, Position, Side


class FakeExchange:
    def __init__(self, *args, **kwargs):
        self.orders = []
        self.cancelled = []
        self.leverage = None
        self.closed = []

    def update_leverage(self, lev, coin, is_cross):
        self.leverage = (lev, coin, is_cross)

    def market_open(self, name, is_buy, sz, px=None, slippage=0.05):
        self.orders.append(("open", name, is_buy, sz))
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": str(sz), "avgPx": "100.5", "oid": 1}}]}}}

    def order(self, name, is_buy, sz, px, order_type, reduce_only=False):
        self.orders.append(("trigger", name, is_buy, sz, order_type))
        oid = 100 + len(self.orders)
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": oid}}]}}}

    def cancel(self, name, oid):
        self.cancelled.append(oid)
        return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}

    def market_close(self, name, sz=None):
        self.orders.append(("close", name, sz))
        self.closed.append(sz)
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": str(sz), "avgPx": "101.0", "oid": 2}}]}}}


class FakeInfo:
    def __init__(self, positions=None, equity="10000", triggers=None):
        self.positions = positions or []
        self.equity = equity
        self.triggers = triggers or []

    def user_state(self, address):
        return {"assetPositions": self.positions,
                "marginSummary": {"accountValue": self.equity}}

    def frontend_open_orders(self, address):
        return self.triggers


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr("hyperliquid.exchange.Exchange", FakeExchange)


def cfg(**kw):
    base = dict(coin="BTC", slippage_bps=5, taker_fee_bps=4.5)
    base.update(kw)
    return Config(**base)


def test_open_places_triggers_and_fills(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000, day_start_equity=10_000)
    broker.attach(state)
    fill = broker.open(Side.LONG, 1.25, 1, 100.0)
    assert fill.price == 100.5
    assert state.position is not None
    state.position.stop, state.position.take_profit = 99.0, 102.0
    broker.place_triggers(state.position)
    assert state.position.entry_fee == pytest.approx(100.5 * 1.25 * 0.00045)
    assert state.equity < 10_000
    assert [o[0] for o in broker.exchange.orders] == ["open", "trigger", "trigger"]
    assert broker.exchange.orders[1][2] is False  # long closes with a sell
    assert broker.stop_oid and broker.tp_oid


def test_close_cancels_triggers_and_books_pnl(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000, day_start_equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100.0)
    state.position.stop, state.position.take_profit = 99.0, 102.0
    broker.place_triggers(state.position)
    fill = broker.close(2, 101.0, "signal")
    assert fill.pnl > 0
    assert state.position is None
    assert broker.exchange.closed == [1.0]
    assert len(broker.exchange.cancelled) == 2
    assert broker.exchange.cancelled == [103, 102]  # TP first; stop protects until close
    assert state.wins == 0  # wins are the guard's job, not the broker's


@pytest.mark.parametrize("response", [
    {"status": "err", "response": "not authorized"},
    {"status": "ok", "response": {"data": {"statuses": [{"error": "not cancelled"}]}}},
    {"status": "ok", "response": {"data": {"statuses": []}}},
])
def test_close_refuses_unconfirmed_tp_cancel(patched, response):
    info = FakeInfo(triggers=[{"coin": "BTC", "oid": 103}])
    broker = LiveBroker(cfg(), info, object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)
    broker.exchange.cancel = lambda coin, oid: response

    with pytest.raises(BrokerError, match="take-profit trigger .*not confirmed"):
        broker.close(2, 101, "signal")
    assert broker.exchange.closed == []
    assert broker.stop_oid == 102
    assert state.position is not None


def test_close_refuses_cancel_transport_error(patched):
    broker = LiveBroker(cfg(), FakeInfo(triggers=[{"coin": "BTC", "oid": 103}]),
                        object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)

    def disconnected(coin, oid):
        raise RuntimeError("disconnected")

    broker.exchange.cancel = disconnected
    with pytest.raises(BrokerError, match="take-profit trigger .*not confirmed"):
        broker.close(2, 101, "signal")
    assert broker.exchange.closed == []
    assert broker.stop_oid == 102
    assert state.position is not None


def test_close_refuses_stop_cancel_after_tp_cancelled(patched):
    broker = LiveBroker(cfg(), FakeInfo(triggers=[{"coin": "BTC", "oid": 102}]),
                        object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)
    original_cancel = broker.exchange.cancel

    def cancel(coin, oid):
        if oid == broker.stop_oid:
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "busy"}]}}}
        return original_cancel(coin, oid)

    broker.exchange.cancel = cancel
    with pytest.raises(BrokerError, match="stop trigger .*not confirmed"):
        broker.close(2, 101, "signal")
    assert broker.exchange.cancelled == [103]
    assert broker.exchange.closed == []
    assert broker.tp_oid is None
    assert broker.stop_oid == 102
    assert state.position is not None


def test_rejected_close_restores_triggers_after_confirmed_cancellation(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)
    broker.exchange.market_close = lambda coin, size: {
        "status": "err", "response": "close rejected"}

    with pytest.raises(BrokerError, match="order rejected"):
        broker.close(2, 101, "signal")
    assert state.position is not None
    assert broker.exchange.cancelled == [103, 102]
    assert broker.stop_oid == 104
    assert broker.tp_oid == 105


def test_close_transport_error_when_exchange_flat_does_not_restore_triggers(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)
    before = len(broker.exchange.orders)
    broker.exchange.market_close = lambda *a: (_ for _ in ()).throw(RuntimeError("timeout"))
    with pytest.raises(BrokerError, match="exchange is flat"):
        broker.close(2, 101, "signal")
    assert len(broker.exchange.orders) == before
    assert broker.stop_oid is None and broker.tp_oid is None
    assert state.halted_reason and "uncertain" in state.halted_reason


def test_close_transport_error_restores_only_when_position_is_unchanged(patched):
    info = FakeInfo(positions=[{"position": {"coin": "BTC", "szi": "1", "entryPx": "100.5"}}])
    broker = LiveBroker(cfg(), info, object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.open(Side.LONG, 1, 1, 100)
    state.position.stop, state.position.take_profit = 99, 102
    broker.place_triggers(state.position)
    broker.exchange.market_close = lambda *a: (_ for _ in ()).throw(RuntimeError("timeout"))
    with pytest.raises(RuntimeError, match="timeout"):
        broker.close(2, 101, "signal")
    assert broker.stop_oid == 104 and broker.tp_oid == 105


def test_rejected_entry_raises(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.exchange.market_open = lambda *a, **k: {"status": "ok", "response": {"data": {"statuses": [
        {"error": "Insufficient margin"}]}}}
    with pytest.raises(BrokerError, match="not filled"):
        broker.open(Side.LONG, 1, 1, 100.0)


def test_entry_transport_error_halts_until_reconciled(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000)
    broker.attach(state)
    broker.exchange.market_open = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout"))
    with pytest.raises(BrokerError, match="entry outcome uncertain"):
        broker.open(Side.LONG, 1, 1, 100)
    assert state.position is None
    assert state.halted_reason == "entry outcome uncertain: timeout"


def test_reconcile_detects_foreign_position(patched):
    positions = [
        {"position": {"coin": "BTC", "szi": "1", "entryPx": "100"}},
        {"position": {"coin": "ETH", "szi": "-1", "entryPx": "100"}},
    ]
    broker = LiveBroker(cfg(), FakeInfo(positions), object(), "0xabc", 3)
    with pytest.raises(BrokerError, match="other coins"):
        broker.reconcile()


def test_account_equity(patched):
    broker = LiveBroker(cfg(), FakeInfo(equity="123.45"), object(), "0xabc", 3)
    assert broker.account_equity() == 123.45


def test_live_check_candle_accepts_original_funding_keyword(patched):
    from hlbot.models import Candle

    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    assert broker.check_candle(Candle(1, 100, 100, 100, 100), funding_hour=0.0001) is None


def test_unified_equity_uses_spot_plus_unrealized(patched):
    class Info(FakeInfo):
        def user_abstraction(self, address): return "unifiedAccount"
        def spot_state(self, address): return {"balances": [{"coin": "USDC", "total": "24.77"}]}
        def user_state(self, address):
            return {"assetPositions": [{"position": {"coin": "SOL", "szi": "1", "unrealizedPnl": "0.5"}}],
                    "marginSummary": {"accountValue": "10"}}

    broker = LiveBroker(cfg(), Info(), object(), "0xabc", 3)
    assert broker.account_equity() == pytest.approx(25.27)


def test_isolated_equity_ignores_spot(patched):
    class Info(FakeInfo):
        def user_abstraction(self, address): return "default"
        def spot_state(self, address): return {"balances": [{"coin": "USDC", "total": "24.77"}]}

    broker = LiveBroker(cfg(), Info(equity="10"), object(), "0xabc", 3)
    assert broker.account_equity() == pytest.approx(10)


def test_open_materializes_account_then_retries(patched):
    class WalletRace(FakeExchange):
        def __init__(self, *a, **k):
            super().__init__()
            self.market_opens = 0

        def market_open(self, *a, **k):
            self.market_opens += 1
            if self.market_opens == 1:
                return {"status": "err", "response": "User or API Wallet 0xabc does not exist."}
            return super().market_open(*a, **k)

    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.exchange = WalletRace()
    fill = broker.open(Side.LONG, 0.2, 1, 100.0)
    assert fill.size == 0.2
    assert broker.exchange.market_opens == 2
    assert [o[0] for o in broker.exchange.orders] == ["trigger", "open"]
    assert len(broker.exchange.cancelled) == 1  # the materializing order


def test_open_skips_materialization_when_first_try_fills(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.open(Side.LONG, 0.2, 1, 100.0)
    assert [o[0] for o in broker.exchange.orders] == ["open"]
    assert broker.exchange.cancelled == []


def _rejecting_broker(monkeypatch_orders, cancels):
    class Rejecting(FakeExchange):
        def __init__(self, *a, **k):
            super().__init__()
            self.market_opens = 0

        def market_open(self, *a, **k):
            self.market_opens += 1
            if self.market_opens == 1:
                return {"status": "err", "response": "User or API Wallet 0xabc does not exist."}
            return super().market_open(*a, **k)

        def order(self, *a, **k):
            kind, name, is_buy, sz = a[0], a[1], a[2], a[3]
            self.orders.append(("trigger", name, is_buy, sz, k.get("order_type", a[4] if len(a) > 4 else None)))
            return monkeypatch_orders()

        def cancel(self, name, oid):
            self.cancelled.append(oid)
            return cancels()

    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.exchange = Rejecting()
    return broker


def test_materialize_filled_on_arrival_fails_closed(patched):
    broker = _rejecting_broker(
        lambda: {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": "0.2", "avgPx": "99.0", "oid": 1}}]}}},
        lambda: {"status": "ok", "response": {"data": {"statuses": ["success"]}}})
    with pytest.raises(BrokerError, match="filled before the retry"):
        broker.open(Side.LONG, 0.2, 1, 100.0)
    assert broker.exchange.market_opens == 1
    assert broker.exchange.cancelled == []


def test_materialize_cancel_unconfirmed_and_still_open_fails_closed(patched):
    broker = _rejecting_broker(
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 777}}]}}},
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"error": "oops"}]}}})
    broker.info = FakeInfo(triggers=[{"coin": "BTC", "oid": 777}])
    with pytest.raises(BrokerError, match="still resting"):
        broker.open(Side.LONG, 0.2, 1, 100.0)
    assert broker.exchange.market_opens == 1


def test_materialize_cancel_unconfirmed_and_gone_fails_closed(patched):
    broker = _rejecting_broker(
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 777}}]}}},
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"error": "oops"}]}}})
    with pytest.raises(BrokerError, match="likely filled"):
        broker.open(Side.LONG, 0.2, 1, 100.0)
    assert broker.exchange.market_opens == 1


def test_materialize_cancel_exception_fails_closed(patched):
    def boom():
        raise RuntimeError("network")

    broker = _rejecting_broker(
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 777}}]}}},
        boom)
    with pytest.raises(BrokerError, match="could not cancel materializing order 777"):
        broker.open(Side.LONG, 0.2, 1, 100.0)
    assert broker.exchange.market_opens == 1


def test_materialize_cancel_error_halts_future_entries(patched):
    broker = _rejecting_broker(
        lambda: {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 777}}]}}},
        lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    state = AccountState(equity=100)
    broker.attach(state)
    with pytest.raises(BrokerError, match="could not cancel"):
        broker.open(Side.LONG, 0.2, 1, 100)
    assert state.halted_reason and "cancellation uncertain" in state.halted_reason


def test_recover_triggers_classifies_long_stop_and_tp(patched):
    triggers = [
        {"coin": "BTC", "oid": 11, "isTrigger": True, "reduceOnly": True, "triggerPx": "99.0"},
        {"coin": "BTC", "oid": 12, "isTrigger": True, "reduceOnly": True, "triggerPx": "102.0"},
        {"coin": "ETH", "oid": 13, "isTrigger": True, "reduceOnly": True, "triggerPx": "1.0"},
        {"coin": "BTC", "oid": 14, "isTrigger": False, "reduceOnly": True, "triggerPx": "100.0"},
    ]
    broker = LiveBroker(cfg(), FakeInfo(triggers=triggers), object(), "0xabc", 3)
    pos = Position(Side.LONG, 1.0, 100.5, 0.0, None, 0)
    assert broker.recover_triggers(pos) == 2
    assert (broker.stop_oid, broker.tp_oid) == (11, 12)
    assert (pos.stop, pos.take_profit) == (99.0, 102.0)


def test_recover_triggers_mirrors_for_short(patched):
    triggers = [
        {"coin": "BTC", "oid": 21, "isTrigger": True, "reduceOnly": True, "triggerPx": "101.0"},
        {"coin": "BTC", "oid": 22, "isTrigger": True, "reduceOnly": True, "triggerPx": "98.0"},
    ]
    broker = LiveBroker(cfg(), FakeInfo(triggers=triggers), object(), "0xabc", 3)
    pos = Position(Side.SHORT, 1.0, 100.0, 0.0, None, 0)
    assert broker.recover_triggers(pos) == 2
    assert (broker.stop_oid, broker.tp_oid) == (21, 22)
    assert (pos.stop, pos.take_profit) == (101.0, 98.0)


def test_recover_triggers_survives_info_failure(patched):
    class Info(FakeInfo):
        def frontend_open_orders(self, address): raise RuntimeError("down")

    broker = LiveBroker(cfg(), Info(), object(), "0xabc", 3)
    assert broker.recover_triggers(Position(Side.LONG, 1.0, 100.0, 0.0, None, 0)) == 0


def test_adopted_position_triggers_are_cancelled_on_later_close(patched):
    positions = [{"position": {"coin": "BTC", "szi": "1", "entryPx": "100"}}]
    triggers = [
        {"coin": "BTC", "oid": 31, "isTrigger": True, "reduceOnly": True, "triggerPx": "99.0"},
    ]
    broker = LiveBroker(cfg(), FakeInfo(positions, triggers=triggers), object(), "0xabc", 3)
    state = AccountState(equity=10_000, day_start_equity=10_000)
    broker.attach(state)
    state.position = Position(Side.LONG, 1.0, 100.0, 0.0, None, 0)
    assert broker.recover_triggers(state.position) == 1
    broker.close(2, 101.0, "signal")
    assert 31 in broker.exchange.cancelled


def test_engine_adoption_recovers_resting_triggers(patched, tmp_path):
    from hlbot.engine import Engine
    from hlbot.risk import Guard
    from hlbot.state import StateStore

    positions = [{"position": {"coin": "BTC", "szi": "1", "entryPx": "100"}}]
    triggers = [
        {"coin": "BTC", "oid": 41, "isTrigger": True, "reduceOnly": True, "triggerPx": "99.0"},
        {"coin": "BTC", "oid": 42, "isTrigger": True, "reduceOnly": True, "triggerPx": "102.0"},
    ]
    c = cfg()
    info = FakeInfo(positions, triggers=triggers)
    broker = LiveBroker(c, info, object(), "0xabc", 3)
    store = StateStore(tmp_path / "state.json")
    logs = []
    engine = Engine(c, info, broker, store, None, Guard(c), tmp_path, logs.append)
    engine.reconcile_start()
    assert engine.state.halted_reason is None
    assert engine.state.position is not None
    assert engine.state.position.stop == 99.0
    assert (broker.stop_oid, broker.tp_oid) == (41, 42)
    assert any("recovered exchange triggers" in line for line in logs)


def test_guard_baseline_reads_day_open_and_trailing_losses(patched):
    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def portfolio(self, address):
            # yesterday's last sample is the day's opening value
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "24.0"],
                                                     [midnight + 60_000, "23.1"],
                                                     [now, "22.0"]],
                             "pnlHistory": [[midnight + 60_000, "0.0"], [now, "-2.0"]]}]]

        def user_fills(self, address):
            return [
                {"time": 6, "dir": "Open Long", "closedPnl": "0.0"},
                {"time": 5, "dir": "Close Long", "closedPnl": "-0.30"},
                {"time": 4, "dir": "Close Long", "closedPnl": "-0.20"},
                {"time": 3, "dir": "Close Short", "closedPnl": "0.05"},
                {"time": 2, "dir": "Close Long", "closedPnl": "-0.10"},
            ]

    broker = LiveBroker(cfg(), Info(), object(), "0xabc", 3)
    baseline = broker.guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(24.0)  # not 23.1, nor 22.0
    assert baseline["trailing_losses"] == 2
    assert baseline["last_loss_ms"] == 5


def test_guard_baseline_before_any_sample_uses_the_first_after_midnight(patched):
    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight + 60_000, "24.0"]]}]]

    baseline = LiveBroker(cfg(), Info(), object(), "0xabc", 3).guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(24.0)


def test_guard_baseline_uses_the_last_sample_of_yesterday(patched):
    now = 1_800_000_000_000

    class Info(FakeInfo):
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[now - 10 * 3_600_000, "24.0"]],
                             "pnlHistory": [[now - 10 * 3_600_000, "-1.25"]]}]]

    baseline = LiveBroker(cfg(), Info(), object(), "0xabc", 3).guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(24.0)


def test_guard_baseline_survives_a_missing_portfolio(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    assert broker.guard_baseline(1_800_000_000_000) is None


def test_place_triggers_warns_when_the_stop_is_on_the_wrong_side(patched, capsys):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    state = AccountState(equity=10_000, day_start_equity=10_000)
    broker.attach(state)
    # A long entered at 57.72 whose stop landed above it: the 01:35 case.
    pos = Position(Side.LONG, 0.4, 57.7225, 63.15, 68.89, 0)
    broker.place_triggers(pos)
    out = capsys.readouterr().out
    assert "wrong side of entry 57.7225" in out
    assert "take-profit" not in out
    assert len(broker.exchange.orders) == 2  # still placed, still protected


def test_place_triggers_is_quiet_when_sides_are_right(patched, capsys):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.attach(AccountState(equity=10_000, day_start_equity=10_000))
    broker.place_triggers(Position(Side.SHORT, 0.7, 56.311, 56.656, 55.621, 0))
    assert "warn" not in capsys.readouterr().out


def _refusing_order_broker(monkeypatch, refuse_calls):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.attach(AccountState(equity=10_000, day_start_equity=10_000))
    original = broker.exchange.order
    calls = []

    def order(*args, **kwargs):
        calls.append(1)
        if len(calls) in refuse_calls:
            return {"status": "ok", "response": {"data": {"statuses": [
                {"error": "Reduce only order would increase position"}]}}}
        return original(*args, **kwargs)

    broker.exchange.order = order
    return broker


def test_refused_stop_trigger_raises(patched):
    broker = _refusing_order_broker(patched, {1})
    pos = Position(Side.LONG, 1.0, 100.0, 99.0, 102.0, 0)
    with pytest.raises(BrokerError, match="stop trigger not accepted"):
        broker.place_triggers(pos)
    assert broker.stop_oid is None


def test_filled_trigger_is_not_treated_as_a_resting_stop(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.attach(AccountState(equity=10_000))
    broker.exchange.order = lambda *a, **k: {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 42, "totalSz": "1", "avgPx": "99"}}]}}}
    with pytest.raises(BrokerError, match="stop trigger filled on placement"):
        broker.place_triggers(Position(Side.LONG, 1, 100, 99, 102))
    assert broker.stop_oid is None


def test_partly_filled_trigger_is_not_treated_as_full_protection(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.attach(AccountState(equity=10_000))
    broker.exchange.order = lambda *a, **k: {"status": "ok", "response": {"data": {"statuses": [
        {"resting": {"oid": 42}}, {"filled": {"oid": 43, "totalSz": "0.5", "avgPx": "99"}}]}}}
    with pytest.raises(BrokerError, match="stop trigger filled"):
        broker.place_triggers(Position(Side.LONG, 1, 100, 99, 102))


def test_refused_take_profit_warns_and_keeps_the_stop(patched, capsys):
    broker = _refusing_order_broker(patched, {2})
    pos = Position(Side.LONG, 1.0, 100.0, 99.0, 102.0, 0)
    broker.place_triggers(pos)
    assert broker.stop_oid is not None
    assert broker.tp_oid is None
    assert pos.take_profit is None  # dropped so the close path stops chasing it
    assert "take-profit trigger not accepted" in capsys.readouterr().out


def test_guard_baseline_adjusts_for_midday_deposit(patched):
    """MED-2: a deposit after midnight must raise day_open, not erase losses."""
    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "10000.0"],
                                                     [now, "9800.0"]]}]]

        def user_non_funding_ledger_updates(self, address, start, end=None):
            return [{
                "time": midnight + 3_600_000,
                "delta": {"type": "deposit", "usdcValue": "500", "destination": address},
            }]

        def user_fills(self, address):
            return []

    baseline = LiveBroker(cfg(), Info(), object(), "0xabc", 3).guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(10_500.0)


def test_guard_baseline_adjusts_for_withdrawal(patched):
    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "10000.0"]]}]]

        def user_non_funding_ledger_updates(self, address, start, end=None):
            return [{
                "time": midnight + 60_000,
                "delta": {"type": "withdraw", "usdcValue": "200", "user": address},
            }]

        def user_fills(self, address):
            return []

    baseline = LiveBroker(cfg(), Info(), object(), "0xabc", 3).guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(9_800.0)


def test_guard_baseline_survives_ledger_failure(patched):
    now = 1_800_000_000_000
    midnight = now - now % 86_400_000

    class Info(FakeInfo):
        def portfolio(self, address):
            return [["day", {"accountValueHistory": [[midnight - 3_600_000, "24.0"]]}]]

        def user_non_funding_ledger_updates(self, address, start, end=None):
            raise RuntimeError("ledger down")

        def user_fills(self, address):
            return []

    baseline = LiveBroker(cfg(), Info(), object(), "0xabc", 3).guard_baseline(now)
    assert baseline is not None
    assert baseline["day_open"] == pytest.approx(24.0)


def test_recover_triggers_rejects_undersized_stop(patched):
    """MED-3: a half-size stop must not count as full protection."""
    triggers = [
        {"coin": "BTC", "oid": 11, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "99.0", "sz": "0.5", "isBuy": False},
        {"coin": "BTC", "oid": 12, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "102.0", "sz": "1.0", "isBuy": False},
    ]
    broker = LiveBroker(cfg(), FakeInfo(triggers=triggers), object(), "0xabc", 3)
    pos = Position(Side.LONG, 1.0, 100.0, 0.0, None, 0)
    assert broker.recover_triggers(pos) == 1  # TP only
    assert broker.stop_oid is None
    assert broker.tp_oid == 12
    assert pos.stop == 0.0
    assert pos.take_profit == 102.0


def test_recover_triggers_rejects_wrong_closing_side(patched):
    triggers = [
        # isBuy True would open/add long, not close it
        {"coin": "BTC", "oid": 11, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "99.0", "sz": "1.0", "isBuy": True},
    ]
    broker = LiveBroker(cfg(), FakeInfo(triggers=triggers), object(), "0xabc", 3)
    pos = Position(Side.LONG, 1.0, 100.0, 0.0, None, 0)
    assert broker.recover_triggers(pos) == 0
    assert broker.stop_oid is None


def test_recover_triggers_accepts_full_size_correct_side(patched):
    triggers = [
        {"coin": "BTC", "oid": 11, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "99.0", "sz": "1.0", "isBuy": False},
        {"coin": "BTC", "oid": 12, "isTrigger": True, "reduceOnly": True,
         "triggerPx": "102.0", "sz": "1.0", "isBuy": False},
    ]
    broker = LiveBroker(cfg(), FakeInfo(triggers=triggers), object(), "0xabc", 3)
    pos = Position(Side.LONG, 1.0, 100.0, 0.0, None, 0)
    assert broker.recover_triggers(pos) == 2
    assert (broker.stop_oid, broker.tp_oid) == (11, 12)

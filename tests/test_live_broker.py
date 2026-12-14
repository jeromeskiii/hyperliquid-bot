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
        return {"status": "ok"}

    def market_close(self, name, sz=None):
        self.orders.append(("close", name, sz))
        self.closed.append(sz)
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": str(sz), "avgPx": "101.0", "oid": 2}}]}}}


class FakeInfo:
    def __init__(self, positions=None, equity="10000"):
        self.positions = positions or []
        self.equity = equity

    def user_state(self, address):
        return {"assetPositions": self.positions,
                "marginSummary": {"accountValue": self.equity}}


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
    assert state.wins == 0  # wins are the guard's job, not the broker's


def test_rejected_entry_raises(patched):
    broker = LiveBroker(cfg(), FakeInfo(), object(), "0xabc", 3)
    broker.exchange.market_open = lambda *a, **k: {"status": "ok", "response": {"data": {"statuses": [
        {"error": "Insufficient margin"}]}}}
    with pytest.raises(BrokerError, match="not filled"):
        broker.open(Side.LONG, 1, 1, 100.0)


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

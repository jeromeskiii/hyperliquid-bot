from __future__ import annotations

import pytest

from hlbot.broker import BrokerError, PaperBroker
from hlbot.config import Config
from hlbot.models import AccountState, Candle, ExitReason, Side
from hlbot.state import StateStore, state_from_dict, state_to_dict


def cfg(**kw):
    base = dict(slippage_bps=10, taker_fee_bps=5, close_on_exit=True)
    base.update(kw)
    return Config(**base)


def state(equity=10_000):
    return AccountState(equity=equity, day_start_equity=equity)


def test_entry_applies_slippage_and_fee():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    fill = broker.open(Side.LONG, 10, 1, 100.0)
    assert fill.price == pytest.approx(100.1)
    assert fill.fee == pytest.approx(0.5005)
    assert st.equity == pytest.approx(9_999.4995)
    assert st.position is not None and st.position.stop == 0


def test_short_entry_sells_down():
    broker = PaperBroker(cfg(), 3, state())
    assert broker.open(Side.SHORT, 1, 1, 100.0).price == pytest.approx(99.9)


def test_stop_checked_before_take_profit():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    st.position.stop = 99.0
    st.position.take_profit = 101.0
    candle = Candle(2, 100, 102, 98, 100)
    fill = broker.check_candle(candle)
    assert fill is not None and fill.reason == ExitReason.STOP.value
    assert st.position is None


def test_take_profit_hit():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    st.position.stop = 95.0
    st.position.take_profit = 101.0
    fill = broker.check_candle(Candle(2, 100, 102, 99, 101))
    assert fill is not None and fill.reason == ExitReason.TAKE_PROFIT.value
    assert fill.pnl > 0


def test_short_stop_on_high():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.SHORT, 10, 1, 100.0)
    st.position.stop = 101.0
    fill = broker.check_candle(Candle(2, 100, 102, 99, 100))
    assert fill is not None and fill.pnl < 0


def test_long_stop_gap_fills_at_open_not_the_stop():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    st.position.stop = 99.0
    # opens 1% under the stop: the trigger is market, so the fill is the open
    fill = broker.check_candle(Candle(2, 98.0, 98.2, 96.0, 97.0))
    assert fill is not None and fill.reason == ExitReason.STOP.value
    assert fill.price == pytest.approx(98.0 * (1 - 10 / 10_000))


def test_short_stop_gap_fills_at_open_not_the_stop():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.SHORT, 10, 1, 100.0)
    st.position.stop = 101.0
    fill = broker.check_candle(Candle(2, 103.0, 104.0, 102.5, 103.0))
    assert fill is not None and fill.reason == ExitReason.STOP.value
    assert fill.price == pytest.approx(103.0 * (1 + 10 / 10_000))


def test_long_gap_through_target_fills_at_open():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    st.position.stop = 99.0
    st.position.take_profit = 101.0
    # opens above the target, then trades all the way down through the stop:
    # the marketable limit is gone at the open, so the target wins
    fill = broker.check_candle(Candle(2, 102.5, 103.0, 98.0, 98.5))
    assert fill is not None and fill.reason == ExitReason.TAKE_PROFIT.value
    assert fill.price == pytest.approx(102.5 * (1 - 10 / 10_000))
    assert fill.pnl > 0


def test_short_gap_through_target_fills_at_open():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.SHORT, 10, 1, 100.0)
    st.position.stop = 101.0
    st.position.take_profit = 99.0
    fill = broker.check_candle(Candle(2, 97.5, 102.0, 97.0, 101.5))
    assert fill is not None and fill.reason == ExitReason.TAKE_PROFIT.value
    assert fill.price == pytest.approx(97.5 * (1 + 10 / 10_000))


def test_intrabar_stop_still_fills_at_the_stop():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    st.position.stop = 99.0
    fill = broker.check_candle(Candle(2, 100.0, 100.5, 98.5, 99.5))
    assert fill is not None and fill.price == pytest.approx(99.0 * (1 - 10 / 10_000))


def test_funding_long_pays_positive_rate():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    before = st.equity
    broker.check_candle(Candle(2, 100, 100.5, 99.5, 100), funding_per_bar=0.0001)
    assert st.equity == pytest.approx(before - 10 * 100.1 * 0.0001)


def test_original_funding_hour_keyword_is_supported():
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1, 100.0)
    before = st.equity
    broker.check_candle(Candle(2, 100, 100.5, 99.5, 100), funding_hour=0.0001)
    assert st.equity == pytest.approx(before - 10 * 100.1 * 0.0001)


def test_double_open_rejected():
    broker = PaperBroker(cfg(), 3, state())
    broker.open(Side.LONG, 1, 1, 100)
    with pytest.raises(BrokerError):
        broker.open(Side.LONG, 1, 1, 100)


def test_round_trip_state(tmp_path):
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 1.5, 7, 100.0)
    st.position.stop = 95.0
    store = StateStore(tmp_path / "state.json")
    store.save(st)
    loaded = store.load(1)
    assert loaded.position is not None
    assert loaded.position.side is Side.LONG
    assert loaded.position.stop == 95.0
    assert state_from_dict(state_to_dict(st)).equity == pytest.approx(st.equity)


def test_corrupt_state_raises(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{nope")
    with pytest.raises(RuntimeError, match="unreadable state"):
        StateStore(path).load(1)


def test_fill_pnl_survives_a_round_trip(tmp_path):
    st = state()
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 1, 1, 100.0)
    st.position.stop = 99.0
    fill = broker.close(2, 101.0, "manual")
    store = StateStore(tmp_path / "state.json")
    store.save(st)
    assert store.load(1).fills[-1].pnl == pytest.approx(fill.pnl)

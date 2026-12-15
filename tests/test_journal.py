from __future__ import annotations

import csv

import pytest

from hlbot.broker import PaperBroker
from hlbot.config import Config
from hlbot.journal import TradeJournal, r_multiple
from hlbot.models import AccountState, Candle, Side


def cfg(**kw):
    base = dict(slippage_bps=0, taker_fee_bps=0, close_on_exit=True)
    base.update(kw)
    return Config(**base)


def test_r_multiple():
    assert r_multiple(10.0, 2.0, 5.0) == pytest.approx(1.0)
    assert r_multiple(-5.0, 1.0, 5.0) == pytest.approx(-1.0)
    assert r_multiple(1.0, 0.0, 1.0) == 0.0


def test_journal_records_funding_guard_and_r(tmp_path):
    st = AccountState(equity=10_000, day_start_equity=10_000, consecutive_losses=2)
    broker = PaperBroker(cfg(), 3, st)
    broker.open(Side.LONG, 10, 1_000, 100.0)
    pos = st.position
    assert pos is not None
    pos.stop = 98.0
    pos.risk_distance = 2.0
    pos.guard_consec_losses = 2
    pos.guard_day_loss_pct = 1.25
    pos.guard_cooldown_until = 9_000
    # One bar of funding: long pays 1% of notional.
    broker.check_candle(Candle(2_000, 100.0, 100.5, 99.5, 100.2), funding_per_bar=0.01)
    assert pos.funding_paid == pytest.approx(10.0)  # 1000 notional * 0.01
    assert st.equity == pytest.approx(9_990.0)
    # Exit at entry (flat price PnL); funding already taken from equity.
    fill = broker.close(3_000, 100.0, "signal")
    assert fill.pnl == pytest.approx(0.0)
    assert st.last_close is not None
    assert st.last_close["funding_paid"] == pytest.approx(10.0)
    assert st.last_close["guard_consec_losses"] == 2
    assert st.last_close["guard_day_loss_pct"] == pytest.approx(1.25)

    journal = TradeJournal(tmp_path / "journal.csv")
    row = journal.append(st.last_close, coin="BTC", mode="paper", equity_after=st.equity)
    assert row["r_multiple"] == pytest.approx(0.0)
    assert row["funding_paid"] == pytest.approx(10.0)
    assert float(row["guard_day_loss_pct"]) == pytest.approx(1.25)

    with open(tmp_path / "journal.csv", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["side"] == "long"
    assert rows[0]["exit_reason"] == "signal"

    summary = journal.summary()
    assert summary["trades"] == 1
    assert summary["sum_funding_paid"] == pytest.approx(10.0)


def test_backtest_journal_writes_rows(tmp_path):
    from hlbot.backtest import Backtester

    c = cfg(equity_usd=10_000, risk_per_trade_pct=0.5, max_leverage=2,
            max_notional_pct=50, ema_fast=5, ema_slow=13, trend_ema=13,
            require_trend_filter=False, atr_period=5, min_notional_usd=10,
            interval="15m", stop_atr=2.0, take_profit_r=1.5)
    candles = []
    price = 100.0
    for i in range(200):
        move = 0.4 if (i // 20) % 2 == 0 else -0.35
        price = max(1.0, price * (1 + move / 100))
        candles.append(Candle(i * 900_000, price * 0.999, price * 1.001, price * 0.998, price))
    path = tmp_path / "bt.csv"
    journal = TradeJournal(path)
    result = Backtester(c, 3, funding_bps_hour=1.0, journal=journal).run(candles)
    rows = journal.read()
    assert result.trades == len(rows)
    assert result.trades > 0
    assert all("funding_paid" in r for r in rows)
    assert all("r_multiple" in r for r in rows)
    assert all(r["mode"] == "backtest" for r in rows)

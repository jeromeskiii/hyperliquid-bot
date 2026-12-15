from __future__ import annotations

import pytest

from hlbot.config import Config
from hlbot.models import AccountState, Side
from hlbot.risk import Guard, RiskError, round_price, round_size, size_position


def cfg(**kw):
    base = dict(equity_usd=10_000, risk_per_trade_pct=1.0, max_leverage=3.0,
                max_notional_pct=100.0, min_notional_usd=10.0, stop_atr=2.0,
                take_profit_r=1.5, daily_loss_limit_pct=3.0, max_consecutive_losses=2,
                cooldown_minutes=10)
    base.update(kw)
    return Config(**base)


def test_size_risks_exactly_the_configured_fraction():
    sizing = size_position(cfg(), 10_000, Side.LONG, 100.0, 1.0, 3)
    # stop distance 2.0 -> risk $100 -> 50 units, but 50 * 100 = 5000 <= 3x cap
    assert sizing is not None
    assert sizing.size == pytest.approx(50.0)
    assert sizing.stop == pytest.approx(98.0)
    assert (sizing.size * (100 - sizing.stop)) == pytest.approx(100.0)


def test_short_stop_above_and_tp_below():
    sizing = size_position(cfg(), 10_000, Side.SHORT, 100.0, 1.0, 2)
    assert sizing is not None
    assert sizing.stop == pytest.approx(102.0)
    assert sizing.take_profit == pytest.approx(97.0)


def test_leverage_cap_wins():
    sizing = size_position(cfg(max_notional_pct=1000, risk_per_trade_pct=10), 10_000, Side.LONG, 100.0, 0.5, 2)
    assert sizing is not None
    assert sizing.notional <= 10_000 * 3 + 1e-6


def test_notional_cap_wins():
    sizing = size_position(cfg(max_notional_pct=10), 10_000, Side.LONG, 100.0, 0.1, 2)
    assert sizing is not None
    assert sizing.notional <= 1_000 + 1e-6


def test_below_min_notional_returns_none():
    assert size_position(cfg(min_notional_usd=5_000), 1_000, Side.LONG, 100.0, 0.05, 2) is None


def test_stop_wider_than_price_returns_none():
    assert size_position(cfg(), 10_000, Side.LONG, 5.0, 3.0, 2) is None


def test_rounding():
    assert round_size(1.23456, 3) == 1.234
    assert round_price(123.456789, 2) == 123.46
    assert round_price(0.1234567, 3) == 0.123
    with pytest.raises(RiskError):
        round_price(0, 2)


def test_round_price_keeps_precision_below_one_dollar():
    # A cent-scale szDecimals must not cost significant figures: 0.006623 used
    # to come back as 0.0066, collapsing an entry and its stop onto one tick.
    assert round_price(0.006623, 0) == pytest.approx(0.006623)
    assert round_price(0.006581, 0) == pytest.approx(0.006581)
    assert round_price(0.0012345, 0) == pytest.approx(0.0012345, abs=5e-7)
    assert round_price(0.1234567, 0) == pytest.approx(0.12346)  # capped at five figures


def test_round_price_still_caps_at_six_decimals():
    assert round_price(0.1234567, 2) == pytest.approx(0.1235)  # 6 - szDecimals decides


def test_round_price_rounds_above_ten_thousand_to_five_figures():
    assert round_price(123456.0, 2) == 123456.0
    assert round_price(98765.4, 1) == 98765.0
    assert round_price(123456.4, 2) == 123456.0


def test_day_loss_limit_and_reset():
    guard = Guard(cfg())
    state = AccountState(equity=10_000, day_start_equity=10_000, day="2026-01-01")
    assert guard.blocked(state, 1_767_225_600_000) is None
    state.equity = 9_600
    assert guard.blocked(state, 1_767_225_600_000) == "daily-loss-limit"
    guard.roll_day(state, 1_767_312_000_000)
    assert state.day_start_equity == 9_600
    assert guard.blocked(state, 1_767_312_000_000) is None


def test_consecutive_losses_start_cooldown():
    guard = Guard(cfg(max_consecutive_losses=2, cooldown_minutes=10))
    state = AccountState(equity=1_000, day_start_equity=1_000)
    guard.record_close(state, -1, 1_000)
    assert state.cooldown_until == 0
    guard.record_close(state, -1, 2_000)
    assert state.cooldown_until == 2_000 + 600_000
    assert state.consecutive_losses == 0
    assert guard.blocked(state, 3_000) == "cooldown"
    assert guard.blocked(state, 2_000 + 600_000) is None


def test_win_resets_streak():
    guard = Guard(cfg())
    state = AccountState(equity=1_000, day_start_equity=1_000)
    guard.record_close(state, -1, 1)
    guard.record_close(state, 2, 2)
    assert state.consecutive_losses == 0
    assert state.wins == 1


def test_day_guard_uses_marked_equity_and_recovers():
    guard = Guard(cfg(daily_loss_limit_pct=3.0))
    day1 = 1_767_225_600_000
    day2 = 1_767_312_000_000
    state = AccountState(equity=10_000, day_start_equity=10_000, day="2026-01-01")

    # 10% unrealized loss trips a 3% limit without mutating realized state.equity.
    assert guard.day_loss_pct(state, equity=9_000) == pytest.approx(10.0)
    assert guard.blocked(state, day1, equity=9_000) == "daily-loss-limit"
    assert state.equity == 10_000

    # Recovery back inside the 3% limit clears the guard.
    assert guard.day_loss_pct(state, equity=9_800) == pytest.approx(2.0)
    assert guard.blocked(state, day1, equity=9_800) is None

    # UTC day rollover anchors day_start_equity to marked equity while keeping realized equity.
    guard.roll_day(state, day2, equity=9_000)
    assert state.day_start_equity == 9_000
    assert state.equity == 10_000
    assert guard.blocked(state, day2, equity=9_000) is None

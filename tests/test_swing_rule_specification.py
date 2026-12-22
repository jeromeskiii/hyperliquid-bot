from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from research.swing_rule_spec import (
    SPEC_VERSION,
    SQUEEZE_MAX_WIDTH,
    BarSnapshot,
    PositionState,
    classify_bar,
)


def long_setup(**overrides) -> BarSnapshot:
    base = dict(
        bar_closed=True,
        open=50.0,
        high=54.0,
        low=49.5,
        close=53.0,
        sma200=45.0,
        bb_upper=52.0,
        bb_middle=50.0,
        bb_lower=48.0,
        prev_bb_width=0.03,
        rsi_prev=58.0,
        rsi=62.0,
    )
    base.update(overrides)
    return BarSnapshot(**base)


def short_setup(**overrides) -> BarSnapshot:
    base = dict(
        bar_closed=True,
        open=50.0,
        high=50.5,
        low=46.0,
        close=47.0,
        sma200=55.0,
        bb_upper=52.0,
        bb_middle=50.0,
        bb_lower=48.0,
        prev_bb_width=0.03,
        rsi_prev=42.0,
        rsi=38.0,
    )
    base.update(overrides)
    return BarSnapshot(**base)


def test_spec_version_is_pinned():
    assert SPEC_VERSION == "swing-bb-rsi-v1.0.0"


def test_incomplete_bar_is_always_pending():
    assert classify_bar(long_setup(bar_closed=False)) == "PENDING"
    assert classify_bar(short_setup(bar_closed=False)) == "PENDING"
    pos = PositionState("LONG", stop=55.0, target=60.0)
    assert classify_bar(long_setup(bar_closed=False), pos) == "PENDING"


def test_valid_long_and_short_entries():
    assert classify_bar(long_setup()) == "ENTER_LONG_NEXT_OPEN"
    assert classify_bar(short_setup()) == "ENTER_SHORT_NEXT_OPEN"


@pytest.mark.parametrize("overrides", [
    {"sma200": 53.0},                     # close == sma200 (strict > required)
    {"sma200": 60.0},                     # trend conflict: breakout above BB in downtrend
    {"bb_upper": 53.0},                   # close == bb_upper (strict > required)
    {"close": 51.5, "high": 54.0},        # intrabar wick above upper BB, closed inside
    {"prev_bb_width": SQUEEZE_MAX_WIDTH}, # squeeze boundary (strict < required)
    {"rsi_prev": 60.01, "rsi": 65.0},     # RSI already above 60, not a cross
    {"rsi_prev": 55.0, "rsi": 60.0},      # RSI == 60 (strict > required)
    {"rsi_prev": 45.0, "rsi": 35.0},      # conflicting bearish RSI on bullish breakout
])
def test_long_entry_rejects_boundaries_and_conflicts(overrides):
    assert classify_bar(long_setup(**overrides)) == "NO_TRADE"


@pytest.mark.parametrize("overrides", [
    {"sma200": 47.0},                     # close == sma200 (strict < required)
    {"sma200": 40.0},                     # trend conflict: breakdown below BB in uptrend
    {"bb_lower": 47.0},                   # close == bb_lower (strict < required)
    {"close": 48.5, "low": 46.0},         # intrabar wick below lower BB, closed inside
    {"prev_bb_width": SQUEEZE_MAX_WIDTH}, # squeeze boundary
    {"rsi_prev": 39.99, "rsi": 35.0},     # RSI already below 40, not a cross
    {"rsi_prev": 45.0, "rsi": 40.0},      # RSI == 40 (strict < required)
    {"rsi_prev": 55.0, "rsi": 65.0},      # conflicting bullish RSI on bearish breakdown
])
def test_short_entry_rejects_boundaries_and_conflicts(overrides):
    assert classify_bar(short_setup(**overrides)) == "NO_TRADE"


def test_rsi_exact_crossing_from_threshold_is_eligible():
    assert classify_bar(long_setup(rsi_prev=60.0, rsi=60.01)) == "ENTER_LONG_NEXT_OPEN"
    assert classify_bar(short_setup(rsi_prev=40.0, rsi=39.99)) == "ENTER_SHORT_NEXT_OPEN"


def test_long_simultaneous_exit_precedence():
    pos = PositionState("LONG", stop=48.0, target=55.0)
    # Stop + target + middle-band close all hit -> EXIT_STOP wins.
    all_three = long_setup(open=50.0, high=56.0, low=47.5, close=49.0, bb_middle=50.0)
    assert classify_bar(all_three, pos) == "EXIT_STOP"
    # Target + middle-band close hit (stop untouched) -> EXIT_TARGET wins.
    target_and_mid = replace(all_three, low=48.5)
    assert classify_bar(target_and_mid, pos) == "EXIT_TARGET"
    # Only middle-band close hit -> EXIT_MIDDLE_BAND wins.
    mid_only = replace(target_and_mid, high=54.0)
    assert classify_bar(mid_only, pos) == "EXIT_MIDDLE_BAND"
    # Intrabar dip below middle band, closes at middle band -> HOLD.
    touch_mid = replace(mid_only, low=49.0, close=50.0)
    assert classify_bar(touch_mid, pos) == "HOLD"


def test_short_simultaneous_exit_precedence():
    pos = PositionState("SHORT", stop=52.0, target=45.0)
    # Stop + target + middle-band close all hit -> EXIT_STOP wins.
    all_three = short_setup(open=50.0, high=52.5, low=44.5, close=51.0, bb_middle=50.0)
    assert classify_bar(all_three, pos) == "EXIT_STOP"
    # Target + middle-band close hit (stop untouched) -> EXIT_TARGET wins.
    target_and_mid = replace(all_three, high=51.5)
    assert classify_bar(target_and_mid, pos) == "EXIT_TARGET"
    # Only middle-band close hit -> EXIT_MIDDLE_BAND wins.
    mid_only = replace(target_and_mid, low=46.0)
    assert classify_bar(mid_only, pos) == "EXIT_MIDDLE_BAND"
    # Intrabar spike above middle band, closes at middle band -> HOLD.
    touch_mid = replace(mid_only, high=51.0, close=50.0)
    assert classify_bar(touch_mid, pos) == "HOLD"


def test_open_position_suppresses_pyramiding_and_same_bar_flip():
    # Open LONG on a fresh LONG breakout bar -> HOLD (no pyramiding).
    assert classify_bar(long_setup(), PositionState("LONG", stop=47.0, target=60.0)) == "HOLD"
    # Open LONG on a full SHORT breakout bar -> EXIT_MIDDLE_BAND (no same-bar flip).
    assert classify_bar(short_setup(), PositionState("LONG", stop=40.0, target=60.0)) == "EXIT_MIDDLE_BAND"
    # Open LONG without a target -> stop or middle-band exit still works cleanly.
    assert classify_bar(short_setup(), PositionState("LONG", stop=40.0, target=None)) == "EXIT_MIDDLE_BAND"


@pytest.mark.parametrize("bad_kwargs", [
    {"bar_closed": 1},
    {"close": 0.0},
    {"close": float("nan")},
    {"high": 49.0},                                  # high < open
    {"low": 51.0},                                   # low > open
    {"bb_lower": 51.0, "bb_middle": 50.0},           # band ordering broken
    {"prev_bb_width": -0.01},
    {"rsi": 100.1},
    {"rsi_prev": -0.1},
])
def test_invalid_bar_inputs_are_rejected(bad_kwargs):
    with pytest.raises(ValueError):
        long_setup(**bad_kwargs)


@pytest.mark.parametrize("bad_pos", [
    ("FLAT", 50.0, None),
    ("LONG", 0.0, None),
    ("LONG", 50.0, 50.0),   # target <= stop
    ("SHORT", 50.0, 50.0),  # target >= stop
])
def test_invalid_position_inputs_are_rejected(bad_pos):
    with pytest.raises(ValueError):
        PositionState(*bad_pos)


def test_held_out_redacted_packets_match_frozen_spec():
    path = Path(__file__).resolve().parents[1] / "research/fixtures/swing_rule_packets.json"
    packets = json.loads(path.read_text(encoding="utf-8"))
    expected = {
        "P01": "PENDING",
        "P02": "PENDING",
        "P03": "ENTER_LONG_NEXT_OPEN",
        "P04": "ENTER_SHORT_NEXT_OPEN",
        "P05": "NO_TRADE",
        "P06": "NO_TRADE",
        "P07": "NO_TRADE",
        "P08": "NO_TRADE",
        "P09": "EXIT_STOP",
        "P10": "EXIT_TARGET",
        "P11": "EXIT_MIDDLE_BAND",
        "P12": "HOLD",
    }
    actual = {}
    for pkt in packets:
        pos = PositionState(**pkt["position"]) if pkt["position"] is not None else None
        bar = BarSnapshot(**pkt["bar"])
        actual[pkt["id"]] = classify_bar(bar, pos)
    assert actual == expected

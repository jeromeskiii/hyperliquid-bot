import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from research.daily_boundary import DailyClose, decision_cutoff, label_daily


SESSION = date(2026, 12, 21)
CUTOFF = decision_cutoff(SESSION)


@pytest.fixture
def rows():
    prior = SESSION - timedelta(days=1)
    return [DailyClose(prior, decision_cutoff(prior), 100),
            DailyClose(SESSION, CUTOFF, 101)]


@pytest.mark.parametrize("offset,label", [
    (-5_000_001, "PENDING"),  # one microsecond before bar completion
    (-5_000_000, "PENDING"),  # completion itself
    (-4_999_999, "PENDING"),  # just after completion, not published
    (-1, "PENDING"), (0, "UP"), (1, "UP"),
])
def test_completion_and_publication_are_distinct(rows, offset, label):
    assert label_daily(SESSION, CUTOFF + timedelta(microseconds=offset), rows) == label


@pytest.mark.parametrize("price,label", [(101, "UP"), (99, "DOWN"), (100, "FLAT")])
def test_close_comparison(rows, price, label):
    rows[-1] = replace(rows[-1], close=price)
    assert label_daily(SESSION, CUTOFF, rows) == label


def test_pending_does_not_read_any_price_payload():
    def unavailable():
        raise AssertionError("input consumed before cutoff")
        yield  # make iteration lazy

    assert label_daily(SESSION, CUTOFF - timedelta(microseconds=1), unavailable()) == "PENDING"


def test_late_values_and_later_sessions_cannot_change_frozen_label(rows):
    late = replace(rows[-1], available_at=CUTOFF + timedelta(microseconds=1))
    for price in (1, 1_000_000, float("nan")):
        future_day = SESSION + timedelta(days=1)
        future = DailyClose(future_day, decision_cutoff(future_day), price)
        stream = [rows[0], replace(late, close=price), future]
        assert label_daily(SESSION, CUTOFF, stream) == "MISSING"
        assert label_daily(SESSION, CUTOFF + timedelta(days=7), stream) == "MISSING"
        # Negative control: timely publication is eligible and changes labels.
        if price == price:
            timely = [rows[0], replace(late, available_at=CUTOFF, close=price)]
            assert label_daily(SESSION, CUTOFF, timely) == ("DOWN" if price < 100 else "UP")


@pytest.mark.parametrize("selection", [[], [0], [1]])
def test_missing_required_session(rows, selection):
    assert label_daily(SESSION, CUTOFF, [rows[i] for i in selection]) == "MISSING"


def test_delayed_previous_close_is_also_missing(rows):
    rows[0] = replace(rows[0], available_at=CUTOFF + timedelta(microseconds=1))
    assert label_daily(SESSION, CUTOFF + timedelta(days=1), rows) == "MISSING"


def test_row_order_does_not_change_label(rows):
    assert label_daily(SESSION, CUTOFF, reversed(rows)) == "UP"


def test_duplicate_eligible_session_is_ambiguous(rows):
    with pytest.raises(ValueError, match="duplicate"):
        label_daily(SESSION, CUTOFF, rows + [replace(rows[-1], close=99)])


def test_late_revision_does_not_change_an_available_label(rows):
    revision = replace(rows[-1], available_at=CUTOFF + timedelta(seconds=1), close=1)
    assert label_daily(SESSION, CUTOFF + timedelta(days=1), rows + [revision]) == "UP"


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf")])
def test_invalid_available_price_is_rejected(rows, price):
    with pytest.raises(ValueError, match="finite and positive"):
        label_daily(SESSION, CUTOFF, [rows[0], replace(rows[-1], close=price)])


def test_impossible_early_publication_is_rejected(rows):
    with pytest.raises(ValueError, match="availability boundary"):
        label_daily(SESSION, CUTOFF, [rows[0], replace(
            rows[-1], available_at=CUTOFF - timedelta(microseconds=1))])


def test_naive_decision_and_publication_timestamps_are_rejected(rows):
    with pytest.raises(ValueError, match="time zone"):
        label_daily(SESSION, CUTOFF.replace(tzinfo=None), rows)
    with pytest.raises(ValueError, match="time zone"):
        label_daily(SESSION, CUTOFF, [rows[0], replace(
            rows[-1], available_at=CUTOFF.replace(tzinfo=None))])


@pytest.mark.parametrize("stamp", ["2026-12-22T00:00:05+00:00",
                                  "2026-12-21T19:00:05-05:00",
                                  "2026-12-21T20:00:05-04:00"])
def test_equivalent_offset_representations(rows, stamp):
    instant = datetime.fromisoformat(stamp)
    shifted = [replace(row, available_at=row.available_at.astimezone(instant.tzinfo))
               for row in rows]
    assert label_daily(SESSION, instant, shifted) == "UP"


@pytest.mark.parametrize("session", [date(2026, 3, 8), date(2026, 11, 1),
                                    date(2026, 12, 26), date(2026, 12, 31)])
def test_utc_session_duration_is_always_24_hours(session):
    assert decision_cutoff(session) - decision_cutoff(session - timedelta(days=1)) == timedelta(days=1)


def test_redacted_review_packets_match_frozen_convention():
    path = Path(__file__).resolve().parents[1] / "research/fixtures/daily_boundary_packets.json"
    packets = json.loads(path.read_text())
    expected = dict(A="PENDING", B="PENDING", C="PENDING", D="UP",
                    E="DOWN", F="FLAT", G="MISSING", H="MISSING")
    actual = {}
    for packet in packets:
        at = datetime.fromisoformat(packet["decision_at"])
        rows = [DailyClose(date.fromisoformat(row["session"]),
                           datetime.fromisoformat(row["available_at"]), row["close"])
                for row in packet["visible_rows"]]
        assert all(row.available_at <= at for row in rows)
        actual[packet["id"]] = label_daily(date.fromisoformat(packet["session"]), at, rows)
    assert actual == expected

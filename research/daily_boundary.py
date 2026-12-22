"""Offline daily close labels; deliberately separate from the hlbot runtime.

Synthetic BTC-PERP convention: UTC calendar days, 24/7, no DST, completed
close first available five seconds after midnight. Labels freeze at that
scheduled cutoff; later publications cannot revise them.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal


Label = Literal["PENDING", "MISSING", "UP", "DOWN", "FLAT"]
PUBLICATION_DELAY = timedelta(seconds=5)


@dataclass(frozen=True)
class DailyClose:
    session: date
    available_at: datetime
    close: float


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must include a time zone")
    return value.astimezone(timezone.utc)


def decision_cutoff(session: date) -> datetime:
    """Day D is [D 00:00 UTC, D+1 00:00 UTC); cutoff is end + 5 seconds."""
    end = datetime.combine(session + timedelta(days=1), time(), timezone.utc)
    return end + PUBLICATION_DELAY


def label_daily(session: date, decision_at: datetime,
                rows: Iterable[DailyClose]) -> Label:
    """Compare D close to D-1 close using publications at the fixed cutoff.

    Late rows, other sessions, and their price payloads are ignored. Eligible
    duplicate sessions are ambiguous and rejected rather than choosing a
    revision by input order. Publication metadata is trusted fixture input,
    not proof of vendor point-in-time provenance.
    """
    cutoff = decision_cutoff(session)
    if _utc(decision_at) < cutoff:
        return "PENDING"
    previous = session - timedelta(days=1)
    selected: dict[date, float] = {}
    for row in rows:
        if row.session not in (previous, session):
            continue
        available = _utc(row.available_at)
        if available > cutoff:
            continue
        if available < decision_cutoff(row.session):
            raise ValueError("publication precedes the synthetic availability boundary")
        if row.session in selected:
            raise ValueError("duplicate eligible session")
        if not math.isfinite(row.close) or row.close <= 0:
            raise ValueError("available close must be finite and positive")
        selected[row.session] = row.close
    if len(selected) != 2:
        return "MISSING"
    current, prior = selected[session], selected[previous]
    return "UP" if current > prior else "DOWN" if current < prior else "FLAT"

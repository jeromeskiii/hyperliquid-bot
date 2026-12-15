"""Local market-history cache for honest backtests.

Hyperliquid's info API only keeps the most recent ~5000 candles per interval.
A single request for ``--days 365`` therefore silently truncates on fine
timeframes. This module stores candles and hourly funding in SQLite and only
fetches gaps, so history that has already been pulled stays available after it
falls out of the live window.

Funding is paid from ``fundingHistory`` (hourly settlements), prorated onto
each bar — not a constant ``--funding-bps-hour`` guess.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .api import InfoClient
from .backtest import MINUTES
from .models import Candle

HOUR_MS = 3_600_000
PAGE_LIMIT = 5000  # candleSnapshot hard cap per request / available window
DAY_MS = 86_400_000


class HistoryError(RuntimeError):
    pass


def hour_bucket(ts: int) -> int:
    return ts - (ts % HOUR_MS)


def bar_funding(hourly: dict[int, float], candle_ts: int, interval: str) -> float:
    """Funding rate charged for holding through one bar (decimal, not bps).

    Sub-hour bars pay ``rate * minutes/60`` of the hour they sit in. Multi-hour
    bars sum every hourly settlement that falls inside ``[ts, ts + bar)``.
    Missing hours contribute 0 (no invented rate).
    """
    minutes = MINUTES[interval]
    bar_ms = minutes * 60_000
    if bar_ms >= HOUR_MS:
        total = 0.0
        t = hour_bucket(candle_ts)
        end = candle_ts + bar_ms
        if t < candle_ts:
            t += HOUR_MS
        while t < end:
            total += hourly.get(t, 0.0)
            t += HOUR_MS
        return total
    return hourly.get(hour_bucket(candle_ts), 0.0) * (minutes / 60.0)


def funding_series(hourly: dict[int, float], candles: list[Candle], interval: str) -> list[float]:
    return [bar_funding(hourly, c.ts, interval) for c in candles]


class MarketHistory:
    """SQLite-backed candle + funding store with incremental Hyperliquid sync."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS candles (
                coin TEXT NOT NULL,
                interval TEXT NOT NULL,
                ts INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                PRIMARY KEY (coin, interval, ts)
            );
            CREATE TABLE IF NOT EXISTS funding (
                coin TEXT NOT NULL,
                ts INTEGER NOT NULL,
                rate REAL NOT NULL,
                PRIMARY KEY (coin, ts)
            );
            """
        )
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> MarketHistory:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def candle_range(self, coin: str, interval: str) -> tuple[int | None, int | None]:
        row = self._db.execute(
            "SELECT MIN(ts), MAX(ts) FROM candles WHERE coin=? AND interval=?",
            (coin, interval),
        ).fetchone()
        if not row or row[0] is None:
            return None, None
        return int(row[0]), int(row[1])

    def funding_range(self, coin: str) -> tuple[int | None, int | None]:
        row = self._db.execute("SELECT MIN(ts), MAX(ts) FROM funding WHERE coin=?", (coin,)).fetchone()
        if not row or row[0] is None:
            return None, None
        return int(row[0]), int(row[1])

    def put_candles(self, coin: str, interval: str, candles: list[Candle]) -> None:
        if not candles:
            return
        self._db.executemany(
            "INSERT OR REPLACE INTO candles "
            "(coin, interval, ts, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?,?)",
            [(coin, interval, c.ts, c.open, c.high, c.low, c.close, c.volume) for c in candles],
        )
        self._db.commit()

    def put_funding(self, coin: str, rows: list[tuple[int, float]]) -> None:
        if not rows:
            return
        # Store by hour bucket so ms-offset settlements still join candles cleanly.
        buckets = {hour_bucket(ts): rate for ts, rate in rows}
        self._db.executemany(
            "INSERT OR REPLACE INTO funding (coin, ts, rate) VALUES (?,?,?)",
            [(coin, ts, rate) for ts, rate in buckets.items()],
        )
        self._db.commit()

    def load_candles(self, coin: str, interval: str, start_ms: int, end_ms: int) -> list[Candle]:
        rows = self._db.execute(
            "SELECT ts, open, high, low, close, volume FROM candles "
            "WHERE coin=? AND interval=? AND ts>=? AND ts<=? ORDER BY ts",
            (coin, interval, int(start_ms), int(end_ms)),
        ).fetchall()
        return [Candle(int(ts), o, h, l, c, v) for ts, o, h, l, c, v in rows]

    def load_funding(self, coin: str, start_ms: int, end_ms: int) -> dict[int, float]:
        rows = self._db.execute(
            "SELECT ts, rate FROM funding WHERE coin=? AND ts>=? AND ts<=? ORDER BY ts",
            (coin, int(start_ms), int(end_ms)),
        ).fetchall()
        return {int(ts): float(rate) for ts, rate in rows}

    def _fetch_candle_pages(
        self, info: InfoClient, coin: str, interval: str, start_ms: int, end_ms: int,
    ) -> int:
        """Page candleSnapshot backwards over ``[start_ms, end_ms]``. Returns rows stored."""
        if end_ms < start_ms:
            return 0
        step = MINUTES[interval] * 60_000
        cursor_end = int(end_ms)
        stored = 0
        while cursor_end >= start_ms:
            page_start = max(int(start_ms), cursor_end - PAGE_LIMIT * step)
            rows = info.candles(coin, interval, page_start, cursor_end)
            rows = [c for c in rows if start_ms <= c.ts <= end_ms]
            if not rows:
                break
            self.put_candles(coin, interval, rows)
            stored += len(rows)
            earliest = min(c.ts for c in rows)
            nxt = earliest - 1
            if nxt >= cursor_end:
                break
            cursor_end = nxt
            if earliest <= start_ms:
                break
        return stored

    def sync_candles(
        self,
        info: InfoClient,
        coin: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        *,
        refresh: bool = False,
    ) -> list[Candle]:
        """Ensure ``[start_ms, end_ms]`` is filled from cache + API; return the slice.

        Only the live ~5000-candle window can be pulled from Hyperliquid. Older
        bars survive only if this cache already held them from earlier runs.
        """
        if interval not in MINUTES:
            raise HistoryError(f"unsupported interval: {interval}")
        start_ms, end_ms = int(start_ms), int(end_ms)
        if refresh:
            self._db.execute("DELETE FROM candles WHERE coin=? AND interval=?", (coin, interval))
            self._db.commit()

        cached_min, cached_max = self.candle_range(coin, interval)

        if cached_min is None:
            # Seed the full live ~5000-candle window, not just the requested
            # slice, so later runs can keep history after it ages out of the API.
            self._fetch_candle_pages(info, coin, interval, 0, end_ms)
        else:
            if end_ms > cached_max:
                self._fetch_candle_pages(info, coin, interval, cached_max + 1, end_ms)
            if start_ms < cached_min:
                self._fetch_candle_pages(info, coin, interval, start_ms, cached_min - 1)

        return self.load_candles(coin, interval, start_ms, end_ms)

    def sync_funding(
        self,
        info: InfoClient,
        coin: str,
        start_ms: int,
        end_ms: int,
        *,
        refresh: bool = False,
    ) -> dict[int, float]:
        start_ms, end_ms = hour_bucket(int(start_ms)), int(end_ms)
        if refresh:
            self._db.execute("DELETE FROM funding WHERE coin=?", (coin,))
            self._db.commit()

        cached_min, cached_max = self.funding_range(coin)
        # Pad one hour on each side so bar edges near the window still resolve.
        fetch_start, fetch_end = start_ms - HOUR_MS, end_ms + HOUR_MS

        if cached_min is None:
            self.put_funding(coin, info.funding_history(coin, fetch_start, fetch_end))
        else:
            if fetch_end > cached_max:
                self.put_funding(coin, info.funding_history(coin, cached_max + 1, fetch_end))
            if fetch_start < cached_min:
                self.put_funding(coin, info.funding_history(coin, fetch_start, cached_min - 1))

        return self.load_funding(coin, start_ms - HOUR_MS, end_ms + HOUR_MS)


def require_window(
    candles: list[Candle],
    *,
    start_ms: int,
    end_ms: int,
    days: int,
    interval: str,
    allow_partial: bool,
) -> None:
    """Refuse silent truncation: ``--days N`` must actually cover N days."""
    if not candles:
        raise HistoryError(
            f"no candles available for the requested window "
            f"(info API keeps ~{PAGE_LIMIT} most recent {interval} bars)"
        )
    span_ms = candles[-1].ts - candles[0].ts
    have_days = span_ms / DAY_MS
    # One bar of slack so a just-closed last candle does not fail a full window.
    step = MINUTES[interval] * 60_000
    need_ms = days * DAY_MS - step
    late_start = candles[0].ts - start_ms > step
    short_span = span_ms + step < need_ms
    if not (late_start or short_span):
        return
    first = time.strftime("%Y-%m-%d", time.gmtime(candles[0].ts / 1000))
    last = time.strftime("%Y-%m-%d", time.gmtime(candles[-1].ts / 1000))
    msg = (
        f"requested {days}d of {interval} but only {have_days:.1f}d available "
        f"({len(candles)} candles {first}→{last}). "
        f"The info API exposes ~{PAGE_LIMIT} live candles per interval; "
        f"keep data/history.sqlite across runs to grow older history, "
        f"lower --days, or pass --allow-partial."
    )
    if not allow_partial:
        raise HistoryError(msg)

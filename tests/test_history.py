from __future__ import annotations

import pytest

from hlbot.history import (
    HistoryError,
    MarketHistory,
    bar_funding,
    funding_series,
    hour_bucket,
    require_window,
)
from hlbot.models import Candle


def test_hour_bucket_strips_ms_offset():
    assert hour_bucket(1734300000004) == 1734300000000


def test_bar_funding_prorates_sub_hour_and_sums_multi_hour():
    hour = hour_bucket(1_700_000_000_000)
    hourly = {
        hour: 0.0001,
        hour + 3_600_000: 0.0002,
        hour + 7_200_000: 0.0003,
        hour + 10_800_000: 0.0004,
    }
    assert bar_funding(hourly, hour, "15m") == pytest.approx(0.0001 / 4)
    assert bar_funding(hourly, hour, "1h") == pytest.approx(0.0001)
    assert bar_funding(hourly, hour, "4h") == pytest.approx(0.0010)
    assert bar_funding(hourly, hour + 3_600_000, "1h") == pytest.approx(0.0002)
    assert bar_funding({}, hour, "1h") == 0.0


def test_funding_series_aligns_with_candles():
    hour = hour_bucket(1_700_000_000_000)
    candles = [Candle(hour + i * 3_600_000, 1, 1, 1, 1) for i in range(3)]
    hourly = {hour: 0.01, hour + 3_600_000: -0.02, hour + 7_200_000: 0.03}
    assert funding_series(hourly, candles, "1h") == pytest.approx([0.01, -0.02, 0.03])


def test_require_window_fails_on_silent_truncation():
    step = 3_600_000
    end = 1_800_000_000_000
    start = end - 365 * 86_400_000
    # ~10 days of 1h data for a 365d request.
    candles = [Candle(end - i * step, 1, 1, 1, 1) for i in range(240, -1, -1)]
    with pytest.raises(HistoryError, match="365d"):
        require_window(
            candles, start_ms=start, end_ms=end, days=365,
            interval="1h", allow_partial=False)
    require_window(
        candles, start_ms=start, end_ms=end, days=365,
        interval="1h", allow_partial=True)


def test_require_window_accepts_full_cover():
    step = 3_600_000
    end = 1_800_000_000_000
    days = 10
    start = end - days * 86_400_000
    candles = [Candle(start + i * step, 1, 1, 1, 1)
               for i in range(0, days * 24 + 1)]
    require_window(
        candles, start_ms=start, end_ms=end, days=days,
        interval="1h", allow_partial=False)


def test_market_history_incremental_candle_and_funding_sync(tmp_path):
    store = MarketHistory(tmp_path / "h.sqlite")
    coin = "BTC"
    interval = "1h"
    t0 = hour_bucket(1_700_000_000_000)
    step = 3_600_000
    live = {t0 + i * step: Candle(t0 + i * step, 1, 1, 1, 1, 1) for i in range(6)}

    class Info:
        def __init__(self):
            self.candle_calls = []
            self.funding_calls = []

        def candles(self, coin, interval, start, end):
            self.candle_calls.append((start, end))
            return [c for ts, c in sorted(live.items()) if start <= ts <= end]

        def funding_history(self, coin, start, end=None):
            self.funding_calls.append((start, end))
            rows = []
            for i in range(6):
                ts = t0 + i * step
                if ts >= start and (end is None or ts <= end):
                    rows.append((ts + 4, 0.0001 * (i + 1)))
            return rows

    info = Info()
    # Cold sync pages back from end and seeds the whole live window into SQLite.
    sliced = store.sync_candles(info, coin, interval, t0 + 3 * step, t0 + 5 * step)
    assert [c.ts for c in sliced] == [t0 + 3 * step, t0 + 4 * step, t0 + 5 * step]
    assert len(store.load_candles(coin, interval, t0, t0 + 5 * step)) == 6

    # Newer bars only: append one candle past the cache max.
    live[t0 + 6 * step] = Candle(t0 + 6 * step, 1, 1, 1, 1, 1)
    extended = store.sync_candles(info, coin, interval, t0, t0 + 6 * step)
    assert len(extended) == 7
    assert info.candle_calls[-1][0] == t0 + 5 * step + 1

    hourly = store.sync_funding(info, coin, t0, t0 + 6 * step)
    assert hourly[t0] == pytest.approx(0.0001)
    assert store.sync_funding(info, coin, t0, t0 + 6 * step) == hourly
    store.close()

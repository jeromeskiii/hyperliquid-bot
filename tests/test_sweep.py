from __future__ import annotations

import pytest

from hlbot.config import Config
from hlbot.models import Candle
from hlbot.sweep import (
    GridPoint,
    WindowOutcome,
    build_grid,
    format_table,
    rank_cells,
    run_cell,
    split_time_windows,
    summarize_cell,
)


def candles(n=600, start_ts=1_700_000_000_000, step=3_600_000, px=100.0):
    out = []
    price = px
    for i in range(n):
        # Mild zigzag so the strategy actually trades.
        move = 0.4 if (i // 20) % 2 == 0 else -0.35
        price = max(1.0, price * (1 + move / 100))
        out.append(Candle(start_ts + i * step, price * 0.999, price * 1.001, price * 0.998, price))
    return out


def test_split_time_windows_are_non_overlapping_and_cover():
    data = candles(100)
    parts = split_time_windows(data, 4)
    assert len(parts) == 4
    flat = [c for part in parts for c in part]
    assert [c.ts for c in flat] == [c.ts for c in data]
    edges = [(p[0].ts, p[-1].ts) for p in parts if p]
    for (_, end), (start, _) in zip(edges, edges[1:], strict=False):
        assert end < start


def test_build_grid_product():
    grid = build_grid([1.5, 2.0], [1.0], [0, 200], ["1h", "4h"])
    assert len(grid) == 8
    assert grid[0] == GridPoint(1.5, 1.0, 0, "1h")


def test_rank_cells_ignores_lucky_max_pf():
    """A cell with one spectacular window must not outrank a steadier median."""
    steady = summarize_cell(
        GridPoint(2.0, 1.5, 0, "1h"),
        [
            WindowOutcome(0, "a", "b", 100, 10, 0.90, -1.0, 5.0, -0.1),
            WindowOutcome(1, "a", "b", 100, 10, 0.95, -1.0, 5.0, -0.1),
            WindowOutcome(2, "a", "b", 100, 10, 1.00, 0.0, 5.0, 0.0),
            WindowOutcome(3, "a", "b", 100, 10, 1.05, 1.0, 5.0, 0.1),
        ],
    )
    lucky = summarize_cell(
        GridPoint(3.0, 2.0, 200, "1h"),
        [
            WindowOutcome(0, "a", "b", 100, 10, 0.40, -10.0, 20.0, -0.5),
            WindowOutcome(1, "a", "b", 100, 10, 0.50, -8.0, 20.0, -0.4),
            WindowOutcome(2, "a", "b", 100, 10, 0.55, -7.0, 20.0, -0.3),
            WindowOutcome(3, "a", "b", 100, 10, 2.50, 20.0, 20.0, 0.8),  # best window
        ],
    )
    ranked = rank_cells([lucky, steady])
    assert ranked[0] is steady
    assert ranked[0].pf_median > ranked[1].pf_median
    assert lucky.pf_max > steady.pf_max  # luck is real, just not the rank key
    assert lucky.pf_range > steady.pf_range


def test_format_table_mentions_distribution_not_best():
    cell = summarize_cell(
        GridPoint(2.0, 1.5, 0, "1h"),
        [
            WindowOutcome(0, "a", "b", 50, 5, 0.8, -1.0, 5.0, -0.1),
            WindowOutcome(1, "a", "b", 50, 5, 1.2, 1.0, 5.0, 0.1),
        ],
    )
    text = format_table([cell])
    assert "median PF" in text
    assert "not best window" in text
    assert "Instability" in text  # range 0.4 >= 0.30


def test_run_cell_walk_forward_produces_per_window_pfs():
    base = Config(
        equity_usd=10_000, risk_per_trade_pct=0.5, max_leverage=2,
        max_notional_pct=50, ema_fast=5, ema_slow=13, trend_ema=13,
        require_trend_filter=False, atr_period=5, min_notional_usd=10,
        interval="1h",
    )
    point = GridPoint(stop_atr=2.0, take_profit_r=1.5, trend_ema=0, interval="1h")
    data = candles(400)
    rates = [0.0] * len(data)
    report = run_cell(base, point, data, rates, sz_decimals=3, n_windows=4)
    assert len(report.windows) == 4
    assert all(w.bars > 0 for w in report.windows)
    # Distribution fields are populated even when some windows are quiet.
    assert report.pf_min <= report.pf_median <= report.pf_max

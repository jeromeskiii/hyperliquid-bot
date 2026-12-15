"""Walk-forward parameter sweep: distribution of outcomes, not the best cell.

One backtest is one sample. This module runs a grid (stop × TP × trend_ema ×
timeframe) over non-overlapping calendar windows and summarizes the profit-factor
distribution per cell. Ranking uses median PF and fraction of windows with PF>1 —
never the single best window.
"""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, replace
from itertools import product

from .backtest import Backtester, MINUTES
from .config import Config, validate
from .models import Candle


@dataclass(frozen=True)
class GridPoint:
    stop_atr: float
    take_profit_r: float
    trend_ema: int  # 0 disables the trend filter
    interval: str

    def label(self) -> str:
        trend = "off" if self.trend_ema <= 0 else str(self.trend_ema)
        return (f"stop={self.stop_atr:g} tp={self.take_profit_r:g} "
                f"trend={trend} {self.interval}")


@dataclass(frozen=True)
class WindowOutcome:
    index: int
    from_day: str
    to_day: str
    bars: int
    trades: int
    profit_factor: float
    total_return_pct: float
    max_drawdown_pct: float
    expectancy: float


@dataclass(frozen=True)
class CellReport:
    point: GridPoint
    windows: tuple[WindowOutcome, ...]
    pf_min: float
    pf_p25: float
    pf_median: float
    pf_p75: float
    pf_max: float
    pf_gt1_frac: float
    return_median: float
    trades_median: float
    pf_range: float  # max - min; instability signal


def parse_floats(values: list[str] | list[float]) -> list[float]:
    return [float(v) for v in values]


def parse_ints(values: list[str] | list[int]) -> list[int]:
    return [int(v) for v in values]


def build_grid(
    stop_atr: list[float],
    take_profit_r: list[float],
    trend_ema: list[int],
    intervals: list[str],
) -> list[GridPoint]:
    for interval in intervals:
        if interval not in MINUTES:
            raise ValueError(f"unsupported interval: {interval}")
    return [
        GridPoint(stop, tp, trend, interval)
        for stop, tp, trend, interval in product(stop_atr, take_profit_r, trend_ema, intervals)
    ]


def split_time_windows(candles: list[Candle], n_windows: int) -> list[list[Candle]]:
    """Non-overlapping calendar windows covering ``[first.ts, last.ts]``."""
    if n_windows < 2:
        raise ValueError("need at least 2 windows for walk-forward")
    if len(candles) < n_windows:
        raise ValueError(f"only {len(candles)} candles for {n_windows} windows")
    t0 = candles[0].ts
    t1 = candles[-1].ts + 1
    width = (t1 - t0) / n_windows
    out: list[list[Candle]] = [[] for _ in range(n_windows)]
    for candle in candles:
        idx = min(n_windows - 1, int((candle.ts - t0) / width))
        out[idx].append(candle)
    return out


def _day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts / 1000))


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] * (hi - pos) + sorted_vals[hi] * (pos - lo)


def _finite_pf(value: float) -> float:
    """Map inf PF (no losses) to a large finite number for ranking math."""
    if math.isinf(value):
        return 99.0
    return value


def summarize_cell(point: GridPoint, windows: list[WindowOutcome]) -> CellReport:
    pfs = sorted(_finite_pf(w.profit_factor) for w in windows)
    rets = sorted(w.total_return_pct for w in windows)
    trades = sorted(float(w.trades) for w in windows)
    gt1 = sum(1 for w in windows if _finite_pf(w.profit_factor) > 1.0) / len(windows)
    pf_min, pf_max = pfs[0], pfs[-1]
    return CellReport(
        point=point,
        windows=tuple(windows),
        pf_min=pf_min,
        pf_p25=_percentile(pfs, 0.25),
        pf_median=_percentile(pfs, 0.50),
        pf_p75=_percentile(pfs, 0.75),
        pf_max=pf_max,
        pf_gt1_frac=gt1,
        return_median=_percentile(rets, 0.50),
        trades_median=_percentile(trades, 0.50),
        pf_range=pf_max - pf_min,
    )


def apply_point(base: Config, point: GridPoint) -> Config:
    trend_on = point.trend_ema > 0
    trend_ema = point.trend_ema if trend_on else max(base.trend_ema, base.ema_slow)
    return validate(replace(
        base,
        interval=point.interval,
        stop_atr=point.stop_atr,
        take_profit_r=point.take_profit_r,
        trend_ema=trend_ema,
        require_trend_filter=trend_on,
    ))


def run_cell(
    base: Config,
    point: GridPoint,
    candles: list[Candle],
    funding_per_bar: list[float] | None,
    sz_decimals: int,
    n_windows: int,
) -> CellReport:
    cfg = apply_point(base, point)
    windows = split_time_windows(candles, n_windows)
    outcomes: list[WindowOutcome] = []
    for i, chunk in enumerate(windows):
        if funding_per_bar is None:
            rates = None
            funding_bps = 0.0
        else:
            # funding_per_bar is aligned to the full candle list; map by timestamp.
            by_ts = {c.ts: funding_per_bar[j] for j, c in enumerate(candles)}
            rates = [by_ts[c.ts] for c in chunk]
            funding_bps = 0.0
        try:
            result = Backtester(cfg, sz_decimals, funding_bps, funding_per_bar=rates).run(chunk)
        except ValueError:
            outcomes.append(WindowOutcome(
                index=i, from_day="-", to_day="-", bars=len(chunk), trades=0,
                profit_factor=0.0, total_return_pct=0.0, max_drawdown_pct=0.0, expectancy=0.0,
            ))
            continue
        outcomes.append(WindowOutcome(
            index=i,
            from_day=_day(chunk[0].ts),
            to_day=_day(chunk[-1].ts),
            bars=len(chunk),
            trades=result.trades,
            profit_factor=result.profit_factor,
            total_return_pct=result.total_return_pct,
            max_drawdown_pct=result.max_drawdown_pct,
            expectancy=result.expectancy,
        ))
    return summarize_cell(point, outcomes)


def rank_cells(cells: list[CellReport]) -> list[CellReport]:
    """Stable sort by median PF (desc), then %PF>1, then tighter range.

    Deliberately ignores ``pf_max`` so a lucky window cannot promote a cell.
    """
    return sorted(
        cells,
        key=lambda c: (c.pf_median, c.pf_gt1_frac, -c.pf_range, c.return_median),
        reverse=True,
    )


def format_table(cells: list[CellReport]) -> str:
    ranked = rank_cells(cells)
    header = (
        f"{'stop':>5} {'tp':>4} {'trend':>5} {'iv':>3}  "
        f"{'PFp25':>5} {'PFmed':>5} {'PFp75':>5} {'PFmin':>5} {'PFmax':>5} {'range':>5} "
        f"{'%PF>1':>6} {'medRet':>7} {'medN':>5}"
    )
    lines = [
        "Walk-forward PF distribution (sorted by median PF, not best window)",
        header,
        "-" * len(header),
    ]
    for cell in ranked:
        trend = "off" if cell.point.trend_ema <= 0 else str(cell.point.trend_ema)
        lines.append(
            f"{cell.point.stop_atr:5g} {cell.point.take_profit_r:4g} {trend:>5} {cell.point.interval:>3}  "
            f"{cell.pf_p25:5.2f} {cell.pf_median:5.2f} {cell.pf_p75:5.2f} "
            f"{cell.pf_min:5.2f} {cell.pf_max:5.2f} {cell.pf_range:5.2f} "
            f"{100 * cell.pf_gt1_frac:5.0f}% {cell.return_median:6.1f}% {cell.trades_median:5.0f}"
        )
    fragile = [c for c in ranked if c.pf_range >= 0.3]
    if fragile:
        lines.append("")
        lines.append(
            f"Instability: {len(fragile)}/{len(ranked)} cells have PF range ≥ 0.30 across windows "
            f"(cross-check symptom; do not trust a single PF)."
        )
    return "\n".join(lines)


def cell_dict(cell: CellReport) -> dict:
    data = {
        "stop_atr": cell.point.stop_atr,
        "take_profit_r": cell.point.take_profit_r,
        "trend_ema": cell.point.trend_ema,
        "interval": cell.point.interval,
        "pf_min": cell.pf_min,
        "pf_p25": cell.pf_p25,
        "pf_median": cell.pf_median,
        "pf_p75": cell.pf_p75,
        "pf_max": cell.pf_max,
        "pf_range": cell.pf_range,
        "pf_gt1_frac": cell.pf_gt1_frac,
        "return_median": cell.return_median,
        "trades_median": cell.trades_median,
        "windows": [],
    }
    for window in cell.windows:
        row = asdict(window)
        if math.isinf(row["profit_factor"]):
            row["profit_factor"] = "inf"
        data["windows"].append(row)
    return data

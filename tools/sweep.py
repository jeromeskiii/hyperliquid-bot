#!/usr/bin/env python
"""Parameterized EMA/ATR/gate sweep across coins and non-overlapping windows.

Free, read-only: uses the public Hyperliquid info API for candles and hlbot's
own PaperBroker/Guard/sizing rules. No keys needed.

The info API serves at most ~5000 candles total per interval ending at ``end_ts``,
so older timestamps are fetched by chaining backward. Windows are defined from a
frozen UTC ``--end-ts`` with an optional untouched ``--holdout-days`` tail.

Every trade's net PnL is exact (equity_after - equity_before), which equals
gross_pnl - entry_fee - exit_fee - funding, matching hlbot.backtest.Backtester.

Usage:
  .venv/bin/python tools/sweep.py --coins SOL BTC ETH ARB DOGE \\
      --interval 1h --windows 4 --window-days 34 --holdout-days 60 \\
      --end-ts 2026-12-22T00:00:00Z --out /tmp/sweep-1h
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hlbot.api import InfoClient
from hlbot.backtest import MINUTES
from hlbot.broker import PaperBroker
from hlbot.config import Config, load
from hlbot.indicators import atr, ema
from hlbot.models import AccountState, Candle, ExitReason, Side
from hlbot.risk import Guard, size_position, utc_day

CANDLE_CAP = 5000  # info API cap per request
DAY_MS = 86_400_000


def clean(value: float | str) -> float | str:
    if value is math.inf or value == math.inf:
        return "inf"
    if value is -math.inf or value == -math.inf:
        return "-inf"
    return value


def parse_end_ts(raw: str | None) -> int:
    """Parse UTC ISO-8601 timestamp or epoch ms; default to last whole UTC hour."""
    if not raw:
        now_s = int(time.time())
        return (now_s - now_s % 3600) * 1000
    text = raw.strip()
    if text.isdigit():
        val = int(text)
        return val if val > 10**11 else val * 1000
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


def iso_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_candles(info, coin, interval, start_ms, end_ms):
    """Fetch candles in [start_ms, end_ms] by chaining backward from end_ms."""
    out: dict[int, Candle] = {}
    cursor_end = end_ms
    while cursor_end > start_ms:
        page = info.candles(coin, interval, start_ms, cursor_end)
        if not page:
            break
        added = 0
        for c in page:
            if start_ms <= c.ts <= cursor_end and c.ts not in out:
                out[c.ts] = c
                added += 1
        oldest = min(c.ts for c in page)
        if added == 0 or oldest <= start_ms:
            break
        cursor_end = oldest - 1
        time.sleep(0.15)
    return sorted(out.values(), key=lambda c: c.ts)


def adx_series(candles: list[Candle], period: int) -> list[float | None]:
    """Causal Wilder ADX series matching hlbot.indicators.adx(candles[:j+1], period)."""
    if period < 2:
        raise ValueError("period must be >= 2")
    n = len(candles)
    out: list[float | None] = [None] * n
    if n < 2 * period:
        return out
    tr: list[float] = []
    plus: list[float] = []
    minus: list[float] = []
    for prev, cur in zip(candles, candles[1:], strict=False):
        up, down = cur.high - prev.high, prev.low - cur.low
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        tr.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    smooth_tr = sum(tr[:period])
    smooth_plus = sum(plus[:period])
    smooth_minus = sum(minus[:period])
    dx_sum = 0.0
    value: float | None = None
    for i in range(period - 1, len(tr)):
        if i >= period:
            smooth_tr += tr[i] - smooth_tr / period
            smooth_plus += plus[i] - smooth_plus / period
            smooth_minus += minus[i] - smooth_minus / period
        if smooth_tr <= 0:
            dx = 0.0
        else:
            p = 100.0 * smooth_plus / smooth_tr
            m = 100.0 * smooth_minus / smooth_tr
            dx = 100.0 * abs(p - m) / (p + m) if p + m else 0.0
        dx_idx = i - (period - 1)
        if dx_idx < period:
            dx_sum += dx
            if dx_idx == period - 1:
                value = dx_sum / period
                out[i + 1] = value
        else:
            assert value is not None
            value = (value * (period - 1) + dx) / period
            out[i + 1] = value
    return out


@dataclass(frozen=True)
class IndicatorCache:
    """Precomputed causal indicators for one continuous candle series."""

    candles: list[Candle]
    closes: list[float]
    fast: list[float | None]
    slow: list[float | None]
    trend: list[float | None] | None
    atrs: list[float | None]
    adxs: list[float | None] | None
    prior_highs: dict[int, list[float | None]]
    prior_lows: dict[int, list[float | None]]


def build_cache(
    candles: list[Candle],
    cfg: Config,
    breakout_periods: set[int],
    need_adx: bool,
) -> IndicatorCache:
    closes = [c.close for c in candles]
    fast = ema(closes, cfg.ema_fast)
    slow = ema(closes, cfg.ema_slow)
    trend = ema(closes, cfg.trend_ema) if cfg.require_trend_filter else None
    atrs = atr(candles, cfg.atr_period)
    adxs = adx_series(candles, cfg.paper_adx_period) if need_adx else None
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    prior_highs: dict[int, list[float | None]] = {}
    prior_lows: dict[int, list[float | None]] = {}
    n = len(candles)
    for lb in sorted(p for p in breakout_periods if p > 0):
        ph: list[float | None] = [None] * n
        pl: list[float | None] = [None] * n
        for j in range(lb, n):
            ph[j] = max(highs[j - lb : j])
            pl[j] = min(lows[j - lb : j])
        prior_highs[lb] = ph
        prior_lows[lb] = pl
    return IndicatorCache(
        candles=candles,
        closes=closes,
        fast=fast,
        slow=slow,
        trend=trend,
        atrs=atrs,
        adxs=adxs,
        prior_highs=prior_highs,
        prior_lows=prior_lows,
    )


def warmup_bars(cfg: Config) -> int:
    return max(cfg.ema_slow, cfg.trend_ema if cfg.require_trend_filter else 0, cfg.atr_period) + 2


def _gate_blocks(cfg: Config, cache: IndicatorCache, j: int, side: Side) -> bool:
    close = cache.closes[j]
    if cfg.paper_adx_min:
        assert cache.adxs is not None
        strength = cache.adxs[j]
        f_now = cache.fast[j]
        s_now = cache.slow[j]
        if strength is None or f_now is None or s_now is None:
            return True
        if strength <= cfg.paper_adx_min:
            return True
        if side is Side.LONG and not (close > f_now > s_now):
            return True
        if side is Side.SHORT and not (close < f_now < s_now):
            return True
        if cfg.require_trend_filter:
            assert cache.trend is not None
            dom = cache.trend[j]
            if dom is None:
                return True
            if side is Side.LONG and close <= dom:
                return True
            if side is Side.SHORT and close >= dom:
                return True
    lb = cfg.paper_breakout_bars
    if lb:
        if j < lb:
            return True
        if side is Side.LONG and close <= cache.prior_highs[lb][j]:  # type: ignore[operator]
            return True
        if side is Side.SHORT and close >= cache.prior_lows[lb][j]:  # type: ignore[operator]
            return True
    return False


@dataclass
class TradeRecord:
    side: str
    entry_ts: int
    exit_ts: int
    entry_price: float
    exit_price: float
    size: float
    initial_risk_usd: float
    gross_pnl_usd: float
    entry_fee_usd: float
    exit_fee_usd: float
    funding_usd: float
    net_pnl_usd: float
    r_multiple: float
    exit_reason: str


@dataclass
class RunResult:
    coin: str
    interval: str
    candles_evaluated: int
    starting_equity: float
    ending_equity: float
    total_return_pct: float
    buy_hold_return_pct: float
    max_drawdown_pct: float
    trades: list[TradeRecord]
    fees_paid: float
    funding_paid: float
    halted: str | None

    @property
    def n_trades(self) -> int:
        return len(self.trades)

    @property
    def wins(self) -> int:
        return sum(1 for t in self.trades if t.net_pnl_usd > 0)

    @property
    def losses(self) -> int:
        return sum(1 for t in self.trades if t.net_pnl_usd <= 0)

    @property
    def gross_win(self) -> float:
        return sum(t.net_pnl_usd for t in self.trades if t.net_pnl_usd > 0)

    @property
    def gross_loss(self) -> float:
        return -sum(t.net_pnl_usd for t in self.trades if t.net_pnl_usd < 0)

    @property
    def pf_net(self) -> float:
        if self.gross_loss > 0:
            return self.gross_win / self.gross_loss
        return math.inf if self.gross_win > 0 else 0.0

    @property
    def pf_r(self) -> float:
        rw = sum(t.r_multiple for t in self.trades if t.r_multiple > 0)
        rl = -sum(t.r_multiple for t in self.trades if t.r_multiple < 0)
        if rl > 0:
            return rw / rl
        return math.inf if rw > 0 else 0.0

    @property
    def net_r(self) -> float:
        return sum(t.r_multiple for t in self.trades)

    @property
    def avg_r(self) -> float:
        return self.net_r / len(self.trades) if self.trades else 0.0

    @property
    def net_pnl_usd(self) -> float:
        return sum(t.net_pnl_usd for t in self.trades)

    @property
    def win_rate_pct(self) -> float:
        return (self.wins / len(self.trades) * 100.0) if self.trades else 0.0


def run_cached(
    cfg: Config,
    cache: IndicatorCache,
    sz_decimals: int,
    funding_bps_hour: float = 0.0,
    start_idx: int | None = None,
    end_idx: int | None = None,
) -> RunResult:
    """Run deterministic backtest over [start_idx, end_idx) using precomputed indicators.

    Matches hlbot.backtest.Backtester bar-for-bar (including stop-first intrabar
    checks, gap fills, optional trailing ATR, and final-bar semantics) while
    recording exact per-trade net PnL = equity_after - equity_before (gross PnL
    minus entry fee, exit fee, and accrued funding).
    """
    candles = cache.candles
    warmup = warmup_bars(cfg)
    lo = warmup if start_idx is None else max(warmup, start_idx)
    hi = len(candles) if end_idx is None else min(len(candles), end_idx)
    if hi - lo < 2:
        raise ValueError("not enough candles in window after warm-up")

    trailing_atr = cfg.paper_trailing_atr
    funding_per_bar = funding_bps_hour / 10_000.0 * MINUTES[cfg.interval] / 60.0
    state = AccountState(equity=cfg.equity_usd, day_start_equity=cfg.equity_usd)
    broker = PaperBroker(cfg, sz_decimals, state)
    guard = Guard(cfg)
    limit = cfg.daily_new_entry_limit
    entries_by_day: dict[str, int] = {}

    peak = state.equity
    max_dd = 0.0
    buy_start = candles[lo].close if start_idx is not None else candles[0].close
    pending: tuple[Side, float] | None = None
    trades: list[TradeRecord] = []
    funding_total = 0.0

    # Active trade bookkeeping
    open_equity = 0.0
    open_entry_price = 0.0
    open_entry_fee = 0.0
    open_entry_ts = 0
    open_side: Side | None = None
    open_size = 0.0
    open_stop_dist = 0.0
    open_funding = 0.0

    def record_trade(fill, reason: str) -> None:
        nonlocal open_side
        assert open_side is not None
        net_pnl = state.equity - open_equity
        gross_pnl = (fill.price - open_entry_price) * open_size * open_side.sign
        initial_risk = open_stop_dist * open_size
        r_mult = (net_pnl / initial_risk) if initial_risk > 0 else 0.0
        trades.append(
            TradeRecord(
                side=open_side.value,
                entry_ts=open_entry_ts,
                exit_ts=fill.ts,
                entry_price=open_entry_price,
                exit_price=fill.price,
                size=open_size,
                initial_risk_usd=initial_risk,
                gross_pnl_usd=gross_pnl,
                entry_fee_usd=open_entry_fee,
                exit_fee_usd=fill.fee,
                funding_usd=open_funding,
                net_pnl_usd=net_pnl,
                r_multiple=r_mult,
                exit_reason=reason,
            )
        )
        open_side = None

    def apply_funding_for_bar() -> None:
        nonlocal open_funding, funding_total
        pos = state.position
        if pos is not None and funding_per_bar:
            charge = pos.notional * funding_per_bar * pos.side.sign
            open_funding += charge
            funding_total += charge

    for j in range(lo, hi - 1):
        candle = candles[j]
        guard.roll_day(state, candle.ts)
        blocked = guard.blocked(state, candle.ts)

        if pending is not None:
            side, sig_atr = pending
            if state.position is not None and side is not state.position.side:
                fill = broker.close(candle.ts, candle.open, ExitReason.SIGNAL.value)
                record_trade(fill, fill.reason)
                guard.record_close(state, fill.pnl, candle.ts)
            elif (
                state.position is None
                and not blocked
                and state.equity > 0
                and not (limit and entries_by_day.get(utc_day(candle.ts), 0) >= limit)
            ):
                sizing = size_position(cfg, state.equity, side, candle.open, sig_atr, sz_decimals)
                if sizing:
                    open_equity = state.equity
                    fill = broker.open(side, sizing.size, candle.ts, candle.open)
                    day = utc_day(candle.ts)
                    entries_by_day[day] = entries_by_day.get(day, 0) + 1
                    assert state.position is not None
                    dist = sig_atr * cfg.stop_atr
                    open_entry_price = fill.price
                    open_entry_fee = fill.fee
                    open_entry_ts = fill.ts
                    open_side = side
                    open_size = fill.size
                    open_stop_dist = dist
                    open_funding = 0.0
                    state.position.stop = (
                        fill.price - dist if side is Side.LONG else fill.price + dist
                    )
                    if cfg.take_profit_r > 0:
                        state.position.take_profit = (
                            fill.price + dist * cfg.take_profit_r
                            if side is Side.LONG
                            else fill.price - dist * cfg.take_profit_r
                        )
                        if state.position.take_profit <= 0:
                            state.position.take_profit = None  # same invariant as size_position
            pending = None

        if state.position is not None:
            apply_funding_for_bar()
            fill = broker.check_candle(candle, funding_per_bar)
            if fill is not None:
                record_trade(fill, fill.reason)
                guard.record_close(state, fill.pnl, candle.ts)
                if state.halted_reason is None and state.equity <= 0:
                    state.halted_reason = "equity-exhausted"
            elif trailing_atr and cache.atrs[j] is not None:
                pos = state.position
                dist = trailing_atr * cache.atrs[j]  # type: ignore[operator]
                if pos.side is Side.LONG:
                    pos.stop = max(pos.stop, candle.close - dist)
                else:
                    pos.stop = min(pos.stop, candle.close + dist)

        if state.equity <= 0 and state.halted_reason is None:
            state.halted_reason = "equity-exhausted"

        # Signal evaluation on closed bar j
        if state.position is not None and not cfg.reverse_exit:
            pending = None
        elif state.position is None and (
            (
                _gate_blocks(cfg, cache, j, Side.LONG)
                and (not cfg.allow_short or _gate_blocks(cfg, cache, j, Side.SHORT))
            )
            or (limit and entries_by_day.get(utc_day(candle.ts), 0) >= limit)
        ):
            pending = None
        else:
            f_now, f_prev = cache.fast[j], cache.fast[j - 1]
            s_now, s_prev = cache.slow[j], cache.slow[j - 1]
            a_now = cache.atrs[j]
            sig_side: Side | None = None
            if None not in (f_now, f_prev, s_now, s_prev, a_now) and a_now:
                crossed_up = f_prev <= s_prev and f_now > s_now  # type: ignore[operator]
                crossed_down = f_prev >= s_prev and f_now < s_now  # type: ignore[operator]
                close = cache.closes[j]
                if crossed_up:
                    if not (
                        cfg.require_trend_filter
                        and cache.trend is not None
                        and cache.trend[j] is not None
                        and close < cache.trend[j]  # type: ignore[operator]
                    ):
                        sig_side = Side.LONG
                elif crossed_down and cfg.allow_short:
                    if not (
                        cfg.require_trend_filter
                        and cache.trend is not None
                        and cache.trend[j] is not None
                        and close > cache.trend[j]  # type: ignore[operator]
                    ):
                        sig_side = Side.SHORT
            if (
                sig_side is not None
                and state.position is None
                and _gate_blocks(cfg, cache, j, sig_side)
            ):
                sig_side = None
            pending = (sig_side, a_now) if sig_side is not None and a_now else None

        eq = broker.equity(candle.close)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0 if peak > 0 else 100.0
        if dd > max_dd:
            max_dd = dd

    last = candles[hi - 1]
    if state.position is not None:
        apply_funding_for_bar()
        fill = broker.check_candle(last, funding_per_bar)
        if fill is None:
            fill = broker.close(last.ts, last.close, ExitReason.MANUAL.value)
        record_trade(fill, fill.reason)
        guard.record_close(state, fill.pnl, last.ts)
    eq = state.equity
    if eq > peak:
        peak = eq
    dd = (peak - eq) / peak * 100.0 if peak > 0 else 100.0
    if dd > max_dd:
        max_dd = dd

    buy_hold = (last.close - buy_start) / buy_start * 100.0 if buy_start > 0 else 0.0
    return RunResult(
        coin=cfg.coin,
        interval=cfg.interval,
        candles_evaluated=hi - lo,
        starting_equity=cfg.equity_usd,
        ending_equity=state.equity,
        total_return_pct=(state.equity - cfg.equity_usd) / cfg.equity_usd * 100.0,
        buy_hold_return_pct=buy_hold,
        max_drawdown_pct=max_dd,
        trades=trades,
        fees_paid=state.fees_paid,
        funding_paid=funding_total,
        halted=state.halted_reason,
    )


@dataclass(frozen=True)
class Trial:
    trial_id: str
    interval: str
    ema_fast: int
    ema_slow: int
    trend_ema: int
    require_trend_filter: bool
    adx_min: float
    breakout_bars: int
    stop_atr: float
    take_profit_r: float
    trailing_atr: float

    @property
    def is_control(self) -> bool:
        return self.adx_min == 0.0 and self.breakout_bars == 0


def build_trials(
    interval: str,
    fast: int,
    slow: int,
    trend: int,
    trend_filter: bool,
    adx_mins: list[float],
    breakout_bars: list[int],
    stop_atrs: list[float],
    tp_rs: list[float],
    trailing_atrs: list[float],
) -> list[Trial]:
    trials: list[Trial] = []
    for idx, (adx_v, brk, satr, tpr, trail) in enumerate(
        itertools.product(adx_mins, breakout_bars, stop_atrs, tp_rs, trailing_atrs), start=1
    ):
        tid = (
            f"t{idx:03d}_adx{adx_v:g}_brk{brk}_s{satr:g}_tp{tpr:g}_tr{trail:g}"
        )
        trials.append(
            Trial(
                trial_id=tid,
                interval=interval,
                ema_fast=fast,
                ema_slow=slow,
                trend_ema=trend,
                require_trend_filter=trend_filter,
                adx_min=float(adx_v),
                breakout_bars=int(brk),
                stop_atr=float(satr),
                take_profit_r=float(tpr),
                trailing_atr=float(trail),
            )
        )
    return trials


def pool_results(
    trials: list[Trial],
    rows: list[dict],
    min_trades_per_coin: int,
    min_pos_windows: int,
    min_pos_coins: int,
    min_pf: float,
) -> tuple[list[dict], list[dict]]:
    """Aggregate per-(coin, window, trial) rows into by-coin and overall pooled tables."""
    by_trial_coin: dict[tuple[str, str], list[dict]] = defaultdict(list)
    by_trial: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_trial_coin[(r["trial_id"], r["coin"])].append(r)
        by_trial[r["trial_id"]].append(r)

    trial_map = {t.trial_id: t for t in trials}
    by_coin_out: list[dict] = []
    qual_coins_by_trial: dict[str, list[str]] = defaultdict(list)

    for (tid, coin), grp in sorted(by_trial_coin.items()):
        trades = sum(r["trades"] for r in grp)
        wins = sum(r["wins"] for r in grp)
        losses = sum(r["losses"] for r in grp)
        gw = sum(r["gross_win_usd"] for r in grp)
        gl = sum(r["gross_loss_usd"] for r in grp)
        net_pnl = sum(r["net_pnl_usd"] for r in grp)
        net_r = sum(r["net_r"] for r in grp)
        rw = sum(r["sum_pos_r"] for r in grp)
        rl = sum(r["sum_neg_r"] for r in grp)
        pf_net = (gw / gl) if gl > 0 else (math.inf if gw > 0 else 0.0)
        pf_r = (rw / rl) if rl > 0 else (math.inf if rw > 0 else 0.0)
        pos_win = sum(1 for r in grp if r["net_pnl_usd"] > 0)
        qualifies = trades >= min_trades_per_coin and pos_win >= min_pos_windows and pf_net >= min_pf
        if qualifies:
            qual_coins_by_trial[tid].append(coin)
        t = trial_map[tid]
        by_coin_out.append({
            "trial_id": tid,
            "coin": coin,
            "control": t.is_control,
            "adx_min": t.adx_min,
            "breakout_bars": t.breakout_bars,
            "stop_atr": t.stop_atr,
            "tp_r": t.take_profit_r,
            "trailing_atr": t.trailing_atr,
            "windows_run": len(grp),
            "positive_windows": pos_win,
            "trades": trades,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(wins / trades * 100.0, 2) if trades else 0.0,
            "net_pnl_usd": round(net_pnl, 4),
            "net_r": round(net_r, 4),
            "avg_r": round(net_r / trades, 4) if trades else 0.0,
            "pf_net": clean(round(pf_net, 4) if math.isfinite(pf_net) else pf_net),
            "pf_r": clean(round(pf_r, 4) if math.isfinite(pf_r) else pf_r),
            "fees_usd": round(sum(r["fees_paid"] for r in grp), 4),
            "funding_usd": round(sum(r["funding_paid"] for r in grp), 4),
            "coin_qualifies": qualifies,
        })

    pooled_out: list[dict] = []
    for t in trials:
        grp = by_trial.get(t.trial_id, [])
        if not grp:
            continue
        trades = sum(r["trades"] for r in grp)
        wins = sum(r["wins"] for r in grp)
        losses = sum(r["losses"] for r in grp)
        gw = sum(r["gross_win_usd"] for r in grp)
        gl = sum(r["gross_loss_usd"] for r in grp)
        net_pnl = sum(r["net_pnl_usd"] for r in grp)
        net_r = sum(r["net_r"] for r in grp)
        rw = sum(r["sum_pos_r"] for r in grp)
        rl = sum(r["sum_neg_r"] for r in grp)
        pf_net = (gw / gl) if gl > 0 else (math.inf if gw > 0 else 0.0)
        pf_r = (rw / rl) if rl > 0 else (math.inf if rw > 0 else 0.0)
        pos_win_runs = sum(1 for r in grp if r["net_pnl_usd"] > 0)
        by_win: dict[int, float] = defaultdict(float)
        for r in grp:
            by_win[r["window"]] += r["net_pnl_usd"]
        pos_pooled_windows = sum(1 for v in by_win.values() if v > 0)
        qcoins = sorted(qual_coins_by_trial.get(t.trial_id, []))
        pooled_out.append({
            "trial_id": t.trial_id,
            "control": t.is_control,
            "interval": t.interval,
            "adx_min": t.adx_min,
            "breakout_bars": t.breakout_bars,
            "stop_atr": t.stop_atr,
            "tp_r": t.take_profit_r,
            "trailing_atr": t.trailing_atr,
            "runs": len(grp),
            "pos_runs": pos_win_runs,
            "pos_pooled_windows": pos_pooled_windows,
            "total_windows": len(by_win),
            "trades": trades,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(wins / trades * 100.0, 2) if trades else 0.0,
            "net_pnl_usd": round(net_pnl, 4),
            "net_r": round(net_r, 4),
            "avg_r": round(net_r / trades, 4) if trades else 0.0,
            "pf_net": clean(round(pf_net, 4) if math.isfinite(pf_net) else pf_net),
            "pf_r": clean(round(pf_r, 4) if math.isfinite(pf_r) else pf_r),
            "fees_usd": round(sum(r["fees_paid"] for r in grp), 4),
            "funding_usd": round(sum(r["funding_paid"] for r in grp), 4),
            "qual_coins": ",".join(qcoins),
            "n_qual_coins": len(qcoins),
            "qualified": len(qcoins) >= min_pos_coins,
        })

    pooled_out.sort(key=lambda r: (r["net_r"], r["trades"]), reverse=True)
    return pooled_out, by_coin_out


def _write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _window_slices(candles: list[Candle], start_ms: int, end_ms: int, warmup: int) -> tuple[int, int] | None:
    """Return [lo, hi) indices inside candles for [start_ms, end_ms), or None if too short."""
    lo = None
    hi = 0
    for i, c in enumerate(candles):
        if c.ts < start_ms:
            continue
        if c.ts >= end_ms:
            break
        if lo is None:
            lo = i
        hi = i + 1
    if lo is None or hi - max(lo, warmup) < 2:
        return None
    return max(lo, warmup), hi


def _evaluate_split(
    split_name: str,
    windows: list[tuple[int, int, int]],
    coins: list[str],
    caches: dict[str, IndicatorCache],
    sz_decimals: dict[str, int],
    base_cfg: Config,
    trials: list[Trial],
    funding_bps_hour: float,
    warmup: int,
) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    trade_rows: list[dict] = []
    for coin in coins:
        cache = caches[coin]
        sz = sz_decimals.get(coin, 2)
        for win_num, w_start, w_end in windows:
            bounds = _window_slices(cache.candles, w_start, w_end, warmup)
            if bounds is None:
                print(f"[{split_name}] {coin} w{win_num} ({iso_utc(w_start)}..{iso_utc(w_end)}): insufficient bars, skipped")
                continue
            lo, hi = bounds
            for t in trials:
                cfg = replace(
                    base_cfg,
                    coin=coin,
                    interval=t.interval,
                    ema_fast=t.ema_fast,
                    ema_slow=t.ema_slow,
                    trend_ema=t.trend_ema,
                    require_trend_filter=t.require_trend_filter,
                    paper_adx_min=t.adx_min,
                    paper_breakout_bars=t.breakout_bars,
                    stop_atr=t.stop_atr,
                    take_profit_r=t.take_profit_r,
                    paper_trailing_atr=t.trailing_atr,
                )
                res = run_cached(cfg, cache, sz, funding_bps_hour, start_idx=lo, end_idx=hi)
                sum_pos_r = sum(tr.r_multiple for tr in res.trades if tr.r_multiple > 0)
                sum_neg_r = -sum(tr.r_multiple for tr in res.trades if tr.r_multiple < 0)
                pf_net = res.pf_net
                pf_r = res.pf_r
                rows.append({
                    "split": split_name,
                    "trial_id": t.trial_id,
                    "control": t.is_control,
                    "coin": coin,
                    "window": win_num,
                    "window_start": iso_utc(w_start),
                    "window_end": iso_utc(w_end),
                    "bars": res.candles_evaluated,
                    "adx_min": t.adx_min,
                    "breakout_bars": t.breakout_bars,
                    "stop_atr": t.stop_atr,
                    "tp_r": t.take_profit_r,
                    "trailing_atr": t.trailing_atr,
                    "trades": res.n_trades,
                    "wins": res.wins,
                    "losses": res.losses,
                    "win_rate_pct": round(res.win_rate_pct, 2),
                    "gross_win_usd": round(res.gross_win, 4),
                    "gross_loss_usd": round(res.gross_loss, 4),
                    "net_pnl_usd": round(res.net_pnl_usd, 4),
                    "sum_pos_r": round(sum_pos_r, 6),
                    "sum_neg_r": round(sum_neg_r, 6),
                    "net_r": round(res.net_r, 4),
                    "avg_r": round(res.avg_r, 4),
                    "pf_net": clean(round(pf_net, 4) if math.isfinite(pf_net) else pf_net),
                    "pf_r": clean(round(pf_r, 4) if math.isfinite(pf_r) else pf_r),
                    "total_return_pct": round(res.total_return_pct, 2),
                    "buy_hold_pct": round(res.buy_hold_return_pct, 2),
                    "max_dd_pct": round(res.max_drawdown_pct, 2),
                    "fees_paid": round(res.fees_paid, 4),
                    "funding_paid": round(res.funding_paid, 4),
                    "halted": res.halted or "",
                })
                for tr in res.trades:
                    trade_rows.append({
                        "split": split_name,
                        "trial_id": t.trial_id,
                        "coin": coin,
                        "window": win_num,
                        "side": tr.side,
                        "entry_ts": iso_utc(tr.entry_ts),
                        "exit_ts": iso_utc(tr.exit_ts),
                        "entry_price": round(tr.entry_price, 6),
                        "exit_price": round(tr.exit_price, 6),
                        "size": tr.size,
                        "initial_risk_usd": round(tr.initial_risk_usd, 4),
                        "gross_pnl_usd": round(tr.gross_pnl_usd, 4),
                        "entry_fee_usd": round(tr.entry_fee_usd, 4),
                        "exit_fee_usd": round(tr.exit_fee_usd, 4),
                        "funding_usd": round(tr.funding_usd, 4),
                        "net_pnl_usd": round(tr.net_pnl_usd, 4),
                        "r_multiple": round(tr.r_multiple, 6),
                        "exit_reason": tr.exit_reason,
                    })
    return rows, trade_rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--coins", nargs="+", default=["SOL", "BTC", "ETH", "ARB", "DOGE"])
    ap.add_argument("--interval", default="1h", choices=sorted(MINUTES))
    ap.add_argument("--window-days", type=int, default=34)
    ap.add_argument("--windows", type=int, default=4,
                    help="non-overlapping search windows ending before --holdout-days")
    ap.add_argument("--holdout-days", type=int, default=60,
                    help="untouched trailing confirmation window in days (0 disables)")
    ap.add_argument("--end-ts", default=None,
                    help="frozen UTC end timestamp (ISO-8601 or epoch ms)")
    ap.add_argument("--eval-holdout", action="store_true",
                    help="evaluate --holdout-trials (or top --holdout-top) on the untouched holdout")
    ap.add_argument("--holdout-top", type=int, default=5,
                    help="number of top search trials (+ controls) to check when --eval-holdout")
    ap.add_argument("--fast", type=int, default=12)
    ap.add_argument("--slow", type=int, default=48)
    ap.add_argument("--trend", type=int, default=200)
    ap.add_argument("--no-trend-filter", action="store_true")
    ap.add_argument("--adx-mins", nargs="+", type=float, default=[0.0, 15.0, 25.0])
    ap.add_argument("--breakout-bars", nargs="+", type=int, default=[0, 10, 20, 40])
    ap.add_argument("--stop-atrs", nargs="+", type=float, default=[1.5, 2.0, 3.0])
    ap.add_argument("--tp-rs", nargs="+", type=float, default=[1.0, 2.0, 3.0])
    ap.add_argument("--trailing-atrs", nargs="+", type=float, default=[0.0])
    # Hyperliquid's baseline clamp is 0.01% per 8h = 0.00125%/h = 0.125 bps/h
    # (the earlier 0.0125 value was off by 10x).
    ap.add_argument("--funding-bps-hour", type=float, default=0.125)
    ap.add_argument("--slippage-bps", type=float, default=5.0)
    ap.add_argument("--taker-fee-bps", type=float, default=4.5)
    ap.add_argument("--maker-fee-bps", type=float, default=1.5)
    ap.add_argument("--min-trades-per-coin", type=int, default=40)
    ap.add_argument("--min-pos-windows", type=int, default=3)
    ap.add_argument("--min-pos-coins", type=int, default=2)
    ap.add_argument("--min-pf", type=float, default=1.2)
    ap.add_argument("--config", default="config.example.toml")
    ap.add_argument("--out", default="/tmp/sweep-1h")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    cfg_sha256 = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
    raw_cfg = load(cfg_path)
    base_cfg = replace(
        raw_cfg,
        mode="paper",
        strategy="ema",
        interval=args.interval,
        ema_fast=args.fast,
        ema_slow=args.slow,
        trend_ema=args.trend,
        require_trend_filter=not args.no_trend_filter,
        paper_adx_min=0.0,
        paper_breakout_bars=0,
        paper_trailing_atr=0.0,
        daily_new_entry_limit=0,
        reverse_exit=False,
        allow_short=True,
        slippage_bps=args.slippage_bps,
        taker_fee_bps=args.taker_fee_bps,
        maker_fee_bps=args.maker_fee_bps,
        max_spread_bps=5.0,
        daily_loss_limit_pct=100.0,
        max_consecutive_losses=10**6,
        cooldown_minutes=0,
    )

    trials = build_trials(
        interval=args.interval,
        fast=args.fast,
        slow=args.slow,
        trend=args.trend,
        trend_filter=not args.no_trend_filter,
        adx_mins=args.adx_mins,
        breakout_bars=args.breakout_bars,
        stop_atrs=args.stop_atrs,
        tp_rs=args.tp_rs,
        trailing_atrs=args.trailing_atrs,
    )

    end_ms = parse_end_ts(args.end_ts)
    holdout_ms = args.holdout_days * DAY_MS
    search_end_ms = end_ms - holdout_ms
    window_ms = args.window_days * DAY_MS
    search_windows = [
        (w + 1, search_end_ms - (args.windows - w) * window_ms, search_end_ms - (args.windows - w - 1) * window_ms)
        for w in range(args.windows)
    ]
    holdout_windows = [(1, search_end_ms, end_ms)] if args.holdout_days > 0 else []

    warmup = warmup_bars(base_cfg)
    warmup_ms = warmup * MINUTES[args.interval] * 60_000
    fetch_start_ms = search_windows[0][1] - warmup_ms

    print(
        f"Frozen end={iso_utc(end_ms)} search={iso_utc(search_windows[0][1])}..{iso_utc(search_end_ms)} "
        f"({args.windows}x{args.window_days}d) holdout={iso_utc(search_end_ms)}..{iso_utc(end_ms)} "
        f"({args.holdout_days}d) trials={len(trials)} funding={args.funding_bps_hour}bps/h",
        flush=True,
    )

    info = InfoClient(base_cfg.base_url)
    meta = info.meta()
    sz_decimals = {name: a.sz_decimals for name, a in meta.items()}
    need_adx = any(t.adx_min > 0 for t in trials)
    breakout_set = {t.breakout_bars for t in trials if t.breakout_bars > 0}

    caches: dict[str, IndicatorCache] = {}
    candle_counts: dict[str, dict] = {}
    for coin in args.coins:
        candles = fetch_candles(info, coin, args.interval, fetch_start_ms, end_ms)
        caches[coin] = build_cache(candles, base_cfg, breakout_set, need_adx)
        candle_counts[coin] = {
            "count": len(candles),
            "first": iso_utc(candles[0].ts) if candles else None,
            "last": iso_utc(candles[-1].ts) if candles else None,
        }
        print(f"Fetched {coin}: {len(candles)} candles ({candle_counts[coin]['first']} -> {candle_counts[coin]['last']})", flush=True)
    info.close()

    t0 = time.time()
    search_rows, search_trades = _evaluate_split(
        "search", search_windows, args.coins, caches, sz_decimals,
        base_cfg, trials, args.funding_bps_hour, warmup,
    )
    elapsed = time.time() - t0
    pooled, by_coin = pool_results(
        trials, search_rows,
        min_trades_per_coin=args.min_trades_per_coin,
        min_pos_windows=args.min_pos_windows,
        min_pos_coins=args.min_pos_coins,
        min_pf=args.min_pf,
    )

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "sweep.csv", search_rows)
    _write_csv(out / "trades.csv", search_trades)
    _write_csv(out / "pooled.csv", pooled)
    _write_csv(out / "pooled_by_coin.csv", by_coin)

    holdout_pooled: list[dict] = []
    if args.eval_holdout and holdout_windows:
        selected_ids = {r["trial_id"] for r in pooled[: args.holdout_top]}
        for t in trials:
            if t.is_control:
                selected_ids.add(t.trial_id)
        holdout_trials = [t for t in trials if t.trial_id in selected_ids]
        h_rows, h_trades = _evaluate_split(
            "holdout", holdout_windows, args.coins, caches, sz_decimals,
            base_cfg, holdout_trials, args.funding_bps_hour, warmup,
        )
        holdout_pooled, h_by_coin = pool_results(
            holdout_trials, h_rows,
            min_trades_per_coin=args.min_trades_per_coin,
            min_pos_windows=1,
            min_pos_coins=args.min_pos_coins,
            min_pf=args.min_pf,
        )
        _write_csv(out / "holdout.csv", h_rows)
        _write_csv(out / "holdout_trades.csv", h_trades)
        _write_csv(out / "holdout_pooled.csv", holdout_pooled)
        _write_csv(out / "holdout_by_coin.csv", h_by_coin)

    manifest = {
        "config_path": str(cfg_path),
        "config_sha256": cfg_sha256,
        "end_ts": iso_utc(end_ms),
        "end_ms": end_ms,
        "search_windows": [{"window": w, "start": iso_utc(s), "end": iso_utc(e)} for w, s, e in search_windows],
        "holdout_windows": [{"window": w, "start": iso_utc(s), "end": iso_utc(e)} for w, s, e in holdout_windows],
        "coins": args.coins,
        "candles": candle_counts,
        "interval": args.interval,
        "ema": {"fast": args.fast, "slow": args.slow, "trend": args.trend, "trend_filter": not args.no_trend_filter},
        "grid": {
            "adx_mins": args.adx_mins,
            "breakout_bars": args.breakout_bars,
            "stop_atrs": args.stop_atrs,
            "tp_rs": args.tp_rs,
            "trailing_atrs": args.trailing_atrs,
        },
        "trial_count": len(trials),
        "costs": {
            "funding_bps_hour": args.funding_bps_hour,
            "slippage_bps": args.slippage_bps,
            "taker_fee_bps": args.taker_fee_bps,
            "maker_fee_bps": args.maker_fee_bps,
        },
        "gate": {
            "min_trades_per_coin": args.min_trades_per_coin,
            "min_pos_windows": args.min_pos_windows,
            "min_pos_coins": args.min_pos_coins,
            "min_pf": args.min_pf,
        },
        "equity_usd": base_cfg.equity_usd,
        "risk_per_trade_pct": base_cfg.risk_per_trade_pct,
        "elapsed_seconds": round(elapsed, 2),
        "holdout_evaluated": bool(args.eval_holdout and holdout_windows),
    }
    (out / "meta.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"\nRan {len(search_rows)} coin-window-trial sims ({len(search_trades)} trades) in {elapsed:.2f}s -> {out}")
    print("\n=== Top 15 by pooled net R (search) ===")
    hdr = f"{'trial':34s} {'ctrl':4s} {'trd':>4} {'W/L':>7} {'WR%':>6} {'netR':>8} {'avgR':>7} {'PFnet':>7} {'PFr':>7} {'posW':>5} {'fees':>8} {'fund':>6} {'qual'}"
    print(hdr)
    for r in pooled[:15]:
        pf_s = str(r["pf_net"]) if r["pf_net"] in ("inf", "-inf") else f"{r['pf_net']:.3f}"
        pfr_s = str(r["pf_r"]) if r["pf_r"] in ("inf", "-inf") else f"{r['pf_r']:.3f}"
        wl = f"{r['wins']}/{r['losses']}"
        print(
            f"{r['trial_id']:34s} {'Y' if r['control'] else '-':4s} {r['trades']:4d} {wl:>7} "
            f"{r['win_rate_pct']:6.1f} {r['net_r']:+8.2f} {r['avg_r']:+7.3f} {pf_s:>7} {pfr_s:>7} "
            f"{r['pos_pooled_windows']}/{r['total_windows']:<3d} {r['fees_usd']:8.2f} {r['funding_usd']:6.2f} "
            f"{r['qual_coins'] or '-'}"
        )

    controls = [r for r in pooled if r["control"]]
    print("\n=== Gate-off controls (adx=0, breakout=0) ===")
    print(hdr)
    for r in controls:
        pf_s = str(r["pf_net"]) if r["pf_net"] in ("inf", "-inf") else f"{r['pf_net']:.3f}"
        pfr_s = str(r["pf_r"]) if r["pf_r"] in ("inf", "-inf") else f"{r['pf_r']:.3f}"
        wl = f"{r['wins']}/{r['losses']}"
        print(
            f"{r['trial_id']:34s} {'Y':4s} {r['trades']:4d} {wl:>7} "
            f"{r['win_rate_pct']:6.1f} {r['net_r']:+8.2f} {r['avg_r']:+7.3f} {pf_s:>7} {pfr_s:>7} "
            f"{r['pos_pooled_windows']}/{r['total_windows']:<3d} {r['fees_usd']:8.2f} {r['funding_usd']:6.2f} "
            f"{r['qual_coins'] or '-'}"
        )

    n_qual = sum(1 for r in pooled if r["qualified"])
    print(f"\nQualified trials (search): {n_qual}/{len(pooled)}")
    if holdout_pooled:
        print("\n=== Holdout confirmation ===")
        print(hdr)
        for r in holdout_pooled:
            pf_s = str(r["pf_net"]) if r["pf_net"] in ("inf", "-inf") else f"{r['pf_net']:.3f}"
            pfr_s = str(r["pf_r"]) if r["pf_r"] in ("inf", "-inf") else f"{r['pf_r']:.3f}"
            wl = f"{r['wins']}/{r['losses']}"
            print(
                f"{r['trial_id']:34s} {'Y' if r['control'] else '-':4s} {r['trades']:4d} {wl:>7} "
                f"{r['win_rate_pct']:6.1f} {r['net_r']:+8.2f} {r['avg_r']:+7.3f} {pf_s:>7} {pfr_s:>7} "
                f"{r['pos_pooled_windows']}/{r['total_windows']:<3d} {r['fees_usd']:8.2f} {r['funding_usd']:6.2f} "
                f"{r['qual_coins'] or '-'}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

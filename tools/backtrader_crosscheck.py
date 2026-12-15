#!/usr/bin/env python
"""Cross-check the hlbot backtest against an independent engine (backtrader).

The strategy, sizing, fees, slippage, funding and portfolio guards are ported
one-for-one from hlbot/backtest.py, hlbot/strategy.py and hlbot/risk.py. Both
engines then run the *same candles*: hlbot's own Backtester, and a backtrader
Cerebro fed the identical rows. Agreement means the hlbot backtester is not
lying to itself; disagreement means one of the two is wrong.

    .venv/bin/python tools/backtrader_crosscheck.py --interval 15m --days 90 \
        --backtrader "/Volumes/Extreme SSD/Gitclones/backtrader" --out /tmp/cross

Both engines execute a signal on bar i at the open of bar i+1, check the stop
before the take-profit inside a bar, and anchor stop/TP to the actual fill.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
import sys
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from hlbot.api import InfoClient
from hlbot.backtest import Backtester
from hlbot.config import load
from hlbot.risk import round_size

MINUTES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}


def _preload_backtrader() -> None:
    """--backtrader points at a checkout; import it without installing."""
    if "--backtrader" in sys.argv:
        sys.path.insert(0, sys.argv[sys.argv.index("--backtrader") + 1])


_preload_backtrader()
import backtrader as bt  # noqa: E402


class HlEma(bt.Indicator):
    """hlbot.indicators.ema: SMA seed at bar ``period``, recursed after."""

    lines = ("e",)
    params = (("period", 10),)

    def __init__(self):
        self.addminperiod(self.p.period)

    def next(self):
        period = self.p.period
        if len(self) == period:
            self.lines.e[0] = sum(self.data.get(size=period)) / period
        else:
            k = 2.0 / (period + 1.0)
            self.lines.e[0] = self.data[0] * k + self.lines.e[-1] * (1.0 - k)


class HlAtr(bt.Indicator):
    """hlbot.indicators.atr: Wilder smoothing with an SMA seed over true range."""

    lines = ("a",)
    params = (("period", 14),)

    def __init__(self):
        self.addminperiod(self.p.period + 1)

    def _tr(self, i):
        return max(self.data.high[i] - self.data.low[i],
                   abs(self.data.high[i] - self.data.close[i - 1]),
                   abs(self.data.low[i] - self.data.close[i - 1]))

    def next(self):
        period = self.p.period
        if len(self) == period + 1:
            self.lines.a[0] = sum(self._tr(-i) for i in range(period)) / period
        else:
            self.lines.a[0] = (self.lines.a[-1] * (period - 1) + self._tr(0)) / period


class HlbotPort(bt.Strategy):
    """Ported from hlbot. One position, stop handled by the broker, cross exits."""

    params = (
        ("fast", 5), ("slow", 13), ("trend", 13), ("use_trend", False),
        ("atr_period", 14), ("stop_atr", 2.0), ("tp_r", 2.0),
        ("risk_pct", 1.0), ("max_leverage", 3.0), ("max_notional_pct", 300.0),
        ("min_notional_usd", 11.0), ("sz_decimals", 2),
        ("daily_loss_pct", 3.0), ("max_losses", 3), ("cooldown_minutes", 60),
        ("funding_per_bar", 0.0), ("allow_short", True), ("fixed_size", 0.0),
    )

    def __init__(self):
        self.fast = HlEma(self.data.close, period=self.p.fast)
        self.slow = HlEma(self.data.close, period=self.p.slow)
        self.trend = HlEma(self.data.close, period=self.p.trend)
        self.atr = HlAtr(self.data, period=self.p.atr_period)
        self.closes: list[dict] = []
        self.equity_curve: list[float] = []
        self.day = None
        self.day_start: float | None = None
        self.streak = 0
        self.cooldown_until = 0.0
        self.pending = False
        self.stop_dist = 0.0
        self.entry_size = 0.0
        self.entry_side = 0
        self.realized = None  # hlbot guards and sizes on realized cash, not mark
        self.bracket: list = []
        self.execs: list[tuple[int, str, int]] = []
        self.signals: list[int] = []
        self.submitted = 0
        self.seen_refs: set[int] = set()

    # -- guards ---------------------------------------------------------
    def _blocked(self, when: datetime) -> bool:
        value = self._equity()
        if self.day_start and (self.day_start - value) / self.day_start * 100 >= self.p.daily_loss_pct:
            return True
        return bool(self.cooldown_until and when.timestamp() < self.cooldown_until)

    def _equity(self) -> float:
        return self.realized if self.realized is not None else self.broker.getvalue()

    def _roll_day(self, when: datetime) -> None:
        if when.date() != self.day:
            self.day = when.date()
            self.day_start = self._equity()

    def _record_close(self, pnl: float, when: datetime) -> None:
        if pnl < 0:
            self.streak += 1
            if self.streak >= self.p.max_losses:
                self.cooldown_until = when.timestamp() + self.p.cooldown_minutes * 60
                self.streak = 0
        elif pnl > 0:
            self.streak = 0

    # -- sizing ---------------------------------------------------------
    def _size(self, entry: float, atr: float):
        if self.p.fixed_size:
            return self.p.fixed_size, atr * self.p.stop_atr
        stop_distance = atr * self.p.stop_atr
        if stop_distance <= 0 or stop_distance >= entry:
            return None
        equity = self._equity()
        raw = min(equity * self.p.risk_pct / 100 / stop_distance,
                  equity * self.p.max_leverage / entry,
                  equity * self.p.max_notional_pct / 100 / entry)
        size = round_size(raw, self.p.sz_decimals)
        if size <= 0 or size * entry < self.p.min_notional_usd:
            return None
        return size, stop_distance

    # -- notifications --------------------------------------------------
    def _epoch_ms(self) -> int:
        """UTC epoch of the current bar (a naive datetime's .timestamp() is local)."""
        return calendar.timegm(self.data.datetime.datetime(0).timetuple()) * 1000

    def notify_order(self, order):
        if order.status in (order.Submitted, order.Accepted):
            return
        if order.status == order.Completed:
            self.realized = self._equity() + order.executed.pnl
        if self.bracket and order.ref == self.bracket[0].ref:
            self.pending = False
            if order.status == order.Completed:
                self.seen_refs.add(order.ref)
                self.entry_size = abs(order.executed.size)
                self.execs.append((self._epoch_ms(),
                                   "buy" if order.isbuy() else "sell",
                                   round(order.executed.price, 6)))
                self._place_triggers(order.executed.price)
            else:
                self.bracket = []

    def _place_triggers(self, entry: float) -> None:
        """Anchor stop/TP to the fill, exactly as the engine does."""
        side = self.entry_side
        stop = entry - self.stop_dist if side > 0 else entry + self.stop_dist
        stop_order = self.sell(size=self.entry_size, exectype=bt.Order.Stop, price=stop) if side > 0 else \
            self.buy(size=self.entry_size, exectype=bt.Order.Stop, price=stop)
        self.bracket = [self.bracket[0], stop_order]
        if self.p.tp_r > 0:
            tp = entry + self.stop_dist * self.p.tp_r if side > 0 else entry - self.stop_dist * self.p.tp_r
            # oco= must be set at creation; addinfo() only attaches metadata.
            tp_order = (self.sell(size=self.entry_size, exectype=bt.Order.Limit, price=tp, oco=stop_order)
                        if side > 0 else
                        self.buy(size=self.entry_size, exectype=bt.Order.Limit, price=tp, oco=stop_order))
            self.bracket.append(tp_order)

    def notify_trade(self, trade):
        if not trade.isclosed:
            return
        stop_distance = self.stop_dist
        self.closes.append({"pnl": trade.pnlcomm,
                            "r": (trade.pnlcomm / (stop_distance * self.entry_size)
                                  if stop_distance and self.entry_size else 0.0)})
        self._record_close(trade.pnlcomm, self.data.datetime.datetime(0))

    # -- decisions ------------------------------------------------------
    def next(self):
        when = self.data.datetime.datetime(0)
        self.equity_curve.append(self.broker.getvalue())
        self._roll_day(when)
        if self.position and self.p.funding_per_bar:
            self.broker.add_cash(-self.position.size * self.data.close[0] * self.p.funding_per_bar)

        crossed_up = self.fast[-1] <= self.slow[-1] and self.fast[0] > self.slow[0]
        crossed_down = self.fast[-1] >= self.slow[-1] and self.fast[0] < self.slow[0]
        if not crossed_up and not crossed_down:
            return
        self.signals.append(self._epoch_ms())

        if self.position:
            if (self.position.size > 0) != crossed_up:
                for order in self.bracket:
                    self.cancel(order)
                self.bracket = []
                self.close()
            return

        close = self.data.close[0]
        if self.pending or (self._blocked(when) and not self.p.fixed_size):
            return
        side = 1 if crossed_up else -1
        if side < 0 and not self.p.allow_short:
            return
        if self.p.use_trend and ((side > 0 and close < self.trend[0])
                                 or (side < 0 and close > self.trend[0])):
            return
        sized = self._size(close, self.atr[0])
        if not sized:
            return
        size, stop_distance = sized
        self.stop_dist = stop_distance
        self.entry_side = side
        self.entry_size = size
        self.pending = True
        self.submitted += 1
        entry = (self.buy(size=size, exectype=bt.Order.Market) if side > 0
                 else self.sell(size=size, exectype=bt.Order.Market))
        self.bracket = [entry]

    def stop(self):
        self.equity_curve.append(self.broker.getvalue())


def _suppress_entry_bar_exit():
    """Make hlbot skip the stop/TP check on the bar it entered.

    backtrader cannot evaluate an exchange trigger on the bar before the entry
    fill completes, so this is the closest like-for-like comparison.
    """
    from hlbot.broker import PaperBroker
    original_open, original_check = PaperBroker.open, PaperBroker.check_candle

    def opening(self, *args, **kwargs):
        fill = original_open(self, *args, **kwargs)
        self._entered_this_bar = True
        return fill

    def checking(self, candle, funding=None):
        if getattr(self, "_entered_this_bar", False):
            self._entered_this_bar = False
            position = self.state.position
            if funding is not None and position:
                self.state.equity -= position.notional * funding * position.side.sign
            return None
        return original_check(self, candle, funding)

    PaperBroker.open, PaperBroker.check_candle = opening, checking
    return lambda: setattr(PaperBroker, "open", original_open) or setattr(
        PaperBroker, "check_candle", original_check)


def _run_fixed(candles, cfg, sz_decimals, size, funding):
    """hlbot engine with size_position bypassed, for a pure fill-math comparison."""
    from hlbot import backtest, risk
    original = backtest.size_position
    backtest.size_position = lambda *a, **k: risk.Sizing(size, size * a[3], 0.0, None)
    try:
        runner = Backtester(cfg, sz_decimals, funding)
        runner.last_result = runner.run(candles)
        return runner
    finally:
        backtest.size_position = original


def metrics(closes: list[dict], curve: list[float], start: float) -> dict:
    wins = [c["pnl"] for c in closes if c["pnl"] > 0]
    losses = [-c["pnl"] for c in closes if c["pnl"] < 0]
    peak, dd = (curve[0] if curve else start), 0.0
    for value in curve:
        peak = max(peak, value)
        dd = max(dd, (peak - value) / peak * 100 if peak > 0 else 100)
    end = curve[-1] if curve else start
    return {
        "trades": len(closes),
        "win_rate_pct": (len(wins) / len(closes) * 100) if closes else 0.0,
        "profit_factor": (sum(wins) / sum(losses)) if losses else (math.inf if wins else 0.0),
        "expectancy_r": (sum(c["r"] for c in closes) / len(closes)) if closes else 0.0,
        "total_return_pct": (end - start) / start * 100,
        "max_drawdown_pct": dd,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--coin", default="SOL")
    ap.add_argument("--interval", default="15m", choices=sorted(MINUTES))
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--funding-bps-hour", type=float, default=0.0125)
    ap.add_argument("--no-short", dest="allow_short", action="store_false")
    ap.add_argument("--trend-filter", action="store_true")
    ap.add_argument("--fixed-size", type=float, default=0.0,
                    help="bypass sizing and guards; every signal trades this size")
    ap.add_argument("--no-entry-bar-exit", action="store_true",
                    help="skip hlbot's stop/TP check on the entry bar, as backtrader does")
    ap.add_argument("--backtrader")
    ap.add_argument("--out")
    args = ap.parse_args()

    cfg = replace(load(args.config), coin=args.coin, interval=args.interval,
                  allow_short=args.allow_short)
    if args.trend_filter:
        cfg = replace(cfg, require_trend_filter=True)

    info = InfoClient(cfg.base_url)
    now = int(time.time() * 1000)
    candles = info.candles(args.coin, args.interval, now - args.days * 86_400_000, now)
    sz_decimals = info.meta()[args.coin].sz_decimals
    info.close()
    if len(candles) < 500:
        print(f"only {len(candles)} candles")
        return 1

    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="crosscheck-"))
    out.mkdir(parents=True, exist_ok=True)
    csv_path = out / f"{args.coin}-{args.interval}.csv"
    with csv_path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows([c.ts, c.open, c.high, c.low, c.close, c.volume] for c in candles)

    if args.no_entry_bar_exit:
        restore = _suppress_entry_bar_exit()
    original_metrics = Backtester._metrics

    def capturing(self, candles, state, *rest):
        self.last_state = state
        return original_metrics(self, candles, state, *rest)

    Backtester._metrics = capturing
    ref_cfg = cfg
    if args.fixed_size:
        ref_cfg = replace(cfg, risk_per_trade_pct=0.0, max_leverage=10_000.0,
                          max_notional_pct=1_000_000.0, daily_loss_limit_pct=100.0,
                          max_consecutive_losses=10**6, cooldown_minutes=0)
        ref_size = args.fixed_size
        ref_cfg = replace(ref_cfg, min_notional_usd=0.0)
        runner = _run_fixed(candles, ref_cfg, sz_decimals, ref_size, args.funding_bps_hour)
    else:
        runner = Backtester(cfg, sz_decimals, args.funding_bps_hour)
        runner.last_result = runner.run(candles)
    reference = runner.last_result
    Backtester._metrics = original_metrics
    if args.no_entry_bar_exit:
        restore()

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.broker.setcash(cfg.equity_usd)
    cerebro.broker.setcommission(commission=0.00045, leverage=cfg.max_leverage,
                                 automargin=True, stocklike=True)
    # Slippage on every fill, like hlbot's paper book. Gap behaviour is left at
    # backtrader's default (a stop that gaps fills at the open, not the trigger),
    # which is the pessimistic reading of the two.
    cerebro.broker.set_slippage_perc(perc=0.0005)
    data = bt.feeds.GenericCSVData(
        dataname=str(csv_path),
        dtformat=lambda raw: datetime.fromtimestamp(int(raw) / 1000, UTC).replace(tzinfo=None),
        timeframe=bt.TimeFrame.Minutes, compression=MINUTES[args.interval],
        datetime=0, open=1, high=2, low=3, close=4, volume=5, openinterest=-1)
    cerebro.adddata(data)
    cerebro.addstrategy(
        HlbotPort, fast=cfg.ema_fast, slow=cfg.ema_slow, trend=cfg.trend_ema,
        use_trend=cfg.require_trend_filter, atr_period=cfg.atr_period,
        stop_atr=cfg.stop_atr, tp_r=cfg.take_profit_r, risk_pct=cfg.risk_per_trade_pct,
        max_leverage=cfg.max_leverage, max_notional_pct=cfg.max_notional_pct,
        min_notional_usd=cfg.min_notional_usd, sz_decimals=sz_decimals,
        daily_loss_pct=cfg.daily_loss_limit_pct, max_losses=cfg.max_consecutive_losses,
        cooldown_minutes=cfg.cooldown_minutes, allow_short=args.allow_short,
        funding_per_bar=args.funding_bps_hour / 10_000 * MINUTES[args.interval] / 60,
        fixed_size=args.fixed_size)
    strat = cerebro.run()[0]
    port = metrics(strat.closes, strat.equity_curve, cfg.equity_usd)

    left = {
        "candles": len(candles), "trades": reference.trades,
        "win_rate_pct": reference.win_rate_pct, "profit_factor": reference.profit_factor,
        "expectancy_r": reference.expectancy, "total_return_pct": reference.total_return_pct,
        "max_drawdown_pct": reference.max_drawdown_pct,
    }
    print(f"{'metric':18s} {'hlbot':>12s} {'backtrader':>12s}   {'delta':>10s}")
    for name, value in left.items():
        if name == "candles":
            print(f"{name:18s} {value!s:>12} {'-':>12}   {'-':>10}")
            continue
        right = port[name]
        print(f"{name:18s} {value!s:>12.6} {right!s:>12.6}   {right - value:+10.4f}")
    (out / "result.json").write_text(json.dumps(
        {"hlbot": left, "backtrader": port, "interval": args.interval,
         "coin": args.coin, "funding_bps_hour": args.funding_bps_hour}, indent=2))
    # Entry-timestamp overlap: the strongest cheap evidence that both engines
    # saw the same signal sequence rather than merely the same sign of P&L.
    hl = sorted((f.ts, f.side.value, round(f.price, 6))
                for f in runner.last_state.fills if f.reason == "entry")
    utc = lambda ms: datetime.fromtimestamp(ms / 1000, UTC).strftime("%m-%d %H:%M")
    print("hl sample:", [utc(x[0]) for x in hl[:4]])
    print("bt sample:", [utc(x[0]) for x in sorted(strat.execs)[:4]])
    # Signal parity independent of fills: run hlbot's own strategy over the
    # candle list and compare the cross bars with backtrader's.
    from hlbot.strategy import EmaAtrStrategy
    probe = EmaAtrStrategy(cfg)
    hl_sig = {candles[i].ts for i in range(len(candles))
              if probe.evaluate(candles[:i + 1]).reason in ("ema-cross-up", "ema-cross-down")}
    bt_sig = set(strat.signals)
    print(f"signal bars: hlbot {len(hl_sig)}, backtrader {len(bt_sig)}, "
          f"identical {len(hl_sig & bt_sig)}")
    step = MINUTES[args.interval] * 60_000
    hl_map = {ts: side for ts, side, _ in hl}
    bt_map = {ts: ("long" if side == "buy" else "short") for ts, side, _ in strat.execs}
    exact = set(hl_map) & set(bt_map)
    near = {ts for ts in hl_map if any(ts + d * step in bt_map for d in (-1, 0, 1))}
    same_side = sum(1 for ts in near if hl_map[ts] in
                    [bt_map.get(ts + d * step) for d in (-1, 0, 1)])
    print(f"submitted {strat.submitted}, completed-and-seen {len(strat.seen_refs)}")
    print(f"entry bars: hlbot {len(hl_map)}, backtrader {len(bt_map)}, exact {len(exact)}, "
          f"within 1 bar {len(near)} ({100 * len(near) / len(hl_map) if hl_map else 0:.1f}%), "
          f"same side {same_side}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

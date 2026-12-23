#!/usr/bin/env python3
"""Learning example: a simple fast/slow SMA cross on hlbot's own backtester.

hlbot's built-in strategy (hlbot/strategy.py::EmaAtrStrategy) is an EMA cross
with an optional trend filter and entry gates. This script is the same shape,
kept minimal so it can be read top to bottom:

* ``SmaCrossStrategy`` implements the two methods Backtester calls:
  ``warmup()`` (how many bars of history to skip) and ``evaluate(candles)``
  (a Signal for the most recent closed candle).
* A signal is emitted only on the bar where the cross happens, so the strategy
  never re-requests an entry while a trend continues.
* ``Signal.atr`` is the stop unit: Backtester sizes with
  ``size_position(..., signal.atr, ...)`` and anchors the stop at
  ``fill.price -/+ signal.atr * cfg.stop_atr``.
* With ``reverse_exit = True`` an opposite (pending) signal closes the open
  position at the next open. hlbot's default is stop/take-profit exits only.

It runs offline over the bundled 15m BTC candles in
data/analyzer-hyperliquid/candles/ (the cache ``hlbot analyze`` fills):

    .venv/bin/python tools/learn_sma_cross.py
    .venv/bin/python tools/learn_sma_cross.py --fast 5 --slow 20 --json
    .venv/bin/python tools/learn_sma_cross.py --strategy ema   # hlbot's built-in strategy
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hlbot.backtest import Backtester, result_dict  # noqa: E402
from hlbot.config import load, validate  # noqa: E402
from hlbot.indicators import atr  # noqa: E402
from hlbot.models import Candle, Side, Signal  # noqa: E402

CANDLE_CACHE = ROOT / "data" / "analyzer-hyperliquid" / "candles"


def sma(values: list[float], period: int) -> list[float | None]:
    """Simple moving average aligned to the input; None until enough data."""
    if period < 1:
        raise ValueError("period must be >= 1")
    out: list[float | None] = [None] * len(values)
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= period:
            running -= values[i - period]
        if i >= period - 1:
            out[i] = running / period
    return out


class SmaCrossStrategy:
    """Fast/slow SMA cross. Drop-in for hlbot.strategy.EmaAtrStrategy."""

    def __init__(self, fast: int = 12, slow: int = 48, atr_period: int = 14) -> None:
        if fast < 1 or slow <= fast:
            raise ValueError("need 1 <= fast < slow")
        self.fast = fast
        self.slow = slow
        self.atr_period = atr_period

    def warmup(self) -> int:
        # The cross compares the last two bars, so the slow SMA needs `slow` + 1
        # closed bars; ATR's first value lands on index `atr_period`.
        return max(self.slow, self.atr_period) + 2

    def evaluate(self, candles: list[Candle]) -> Signal:
        """Signal for the most recent closed candle, in candles[:i+1] only."""
        if len(candles) < self.warmup():
            return Signal(None, "warmup", 0.0)
        closes = [c.close for c in candles]
        fast = sma(closes, self.fast)
        slow = sma(closes, self.slow)
        atrs = atr(candles, self.atr_period)
        i = len(candles) - 1
        f_now, f_prev = fast[i], fast[i - 1]
        s_now, s_prev = slow[i], slow[i - 1]
        a_now = atrs[i]
        if None in (f_now, f_prev, s_now, s_prev, a_now) or not a_now:
            return Signal(None, "warmup", 0.0)

        if f_prev <= s_prev and f_now > s_now:
            return Signal(Side.LONG, "sma-cross-up", a_now)
        if f_prev >= s_prev and f_now < s_now:
            return Signal(Side.SHORT, "sma-cross-down", a_now)
        return Signal(None, "no-cross", a_now)


def load_bundled_candles(coin: str, interval: str) -> list[Candle]:
    """Oldest-to-newest candles from the widest bundled cache file."""
    import pandas as pd  # analyzer extra; only needed to read the parquet cache

    files = sorted(CANDLE_CACHE.glob(f"{coin}_{interval}_*.parquet"))
    if not files:
        raise SystemExit(f"no bundled candles for {coin} {interval} in {CANDLE_CACHE}")
    widest = max(files, key=lambda p: int(p.stem.rsplit("_", 1)[1]))
    frame = pd.read_parquet(widest)[["t", "o", "h", "l", "c", "v"]].sort_values("t")
    return [Candle(int(r.t), float(r.o), float(r.h), float(r.l), float(r.c), float(r.v))
            for r in frame.itertuples(index=False)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(ROOT / "config.example.toml"))
    parser.add_argument("--strategy", choices=("sma", "ema"), default="sma",
                        help="sma: the learning strategy below; ema: hlbot's built-in EmaAtrStrategy")
    parser.add_argument("--fast", type=int, default=12)
    parser.add_argument("--slow", type=int, default=48)
    parser.add_argument("--atr-period", type=int, default=None,
                        help="ATR period for --strategy sma (default: cfg.atr_period)")
    parser.add_argument("--funding-bps-hour", type=float, default=0.0)
    parser.add_argument("--sz-decimals", type=int, default=5,
                        help="size decimals for the coin (Hyperliquid BTC: 5)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--csv", help="write the equity curve to this CSV file")
    args = parser.parse_args()

    cfg = validate(load(Path(args.config)))
    candles = load_bundled_candles(cfg.coin, cfg.interval)
    strategy = None
    if args.strategy == "sma":
        # reverse_exit: the opposite cross closes the position at the next open.
        cfg = replace(cfg, reverse_exit=True)
        strategy = SmaCrossStrategy(args.fast, args.slow, args.atr_period or cfg.atr_period)
    result = Backtester(cfg, args.sz_decimals, args.funding_bps_hour, strategy=strategy).run(candles)

    data = result_dict(result)
    curve = data.pop("equity_curve")
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"{cfg.coin} {cfg.interval} {len(candles)} candles | return {data['total_return_pct']:.2f}% "
              f"vs buy&hold {data['buy_hold_return_pct']:.2f}% | maxDD {data['max_drawdown_pct']:.2f}%")
        print(f"trades {data['trades']} win {data['win_rate_pct']:.1f}% PF {data['profit_factor']} "
              f"expectancy {data['expectancy']:.3f}R fees {data['fees_paid']:.2f} sharpe {data['sharpe']:.2f}")
        print(f"ending equity {data['ending_equity']:.2f} from {data['starting_equity']:.2f}; halted={data['halted']}")
    if args.csv:
        Path(args.csv).write_text("i,equity\n" + "".join(f"{i},{value}\n" for i, value in enumerate(curve)),
                                  encoding="utf-8")
        print(f"equity curve: {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


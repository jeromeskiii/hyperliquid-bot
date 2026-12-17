#!/usr/bin/env python3
"""Compare stop/exit geometry and entry gates on the free EMA strategy.

Read-only (public candles, no keys). The EMA strategy is a stand-in: it costs
nothing, so it shows what a gate or exit does to the same entries before any
LLM money is spent on it.

Usage:
  .venv/bin/python tools/geometry_sweep.py --coins SOL BTC --interval 1h --windows 3 --window-days 60
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from hlbot.api import InfoClient  # noqa: E402
from hlbot.backtest import Backtester  # noqa: E402
from hlbot.config import load  # noqa: E402
from sweep import fetch_candles  # noqa: E402

VARIANTS = {
    "base (2ATR, 2R)": dict(stop_atr=2.0, take_profit_r=2.0),
    "3ATR stop, 2R": dict(stop_atr=3.0, take_profit_r=2.0),
    "2ATR, 3R target": dict(stop_atr=2.0, take_profit_r=3.0),
    "3ATR stop, 3R": dict(stop_atr=3.0, take_profit_r=3.0),
    "3ATR stop, no TP, 3ATR trail": dict(stop_atr=3.0, take_profit_r=0.0, paper_trailing_atr=3.0),
    "2ATR, 3R, 3ATR trail": dict(stop_atr=2.0, take_profit_r=3.0, paper_trailing_atr=3.0),
    "gate: ADX>25 + trend": dict(paper_adx_min=25.0),
    "gate: breakout 20": dict(paper_breakout_bars=20),
    "gate: ADX>25 + breakout 20": dict(paper_adx_min=25.0, paper_breakout_bars=20),
    "gate: ADX>25 + breakout, 3ATR, 3R": dict(paper_adx_min=25.0, paper_breakout_bars=20,
                                              stop_atr=3.0, take_profit_r=3.0),
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--coins", nargs="+", default=["SOL", "BTC"])
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--windows", type=int, default=3)
    ap.add_argument("--window-days", type=int, default=60)
    ap.add_argument("--config", default="config.example.toml")
    args = ap.parse_args()

    base = load(args.config)
    base = replace(base, mode="paper", strategy="ema", interval=args.interval,
                   daily_loss_limit_pct=100.0, max_consecutive_losses=10**6,
                   cooldown_minutes=0)
    info = InfoClient(base.base_url)
    sz = {name: a.sz_decimals for name, a in info.meta().items()}
    now = int(time.time() * 1000)
    window_ms = args.window_days * 86_400_000
    totals: dict[str, list] = {name: [] for name in VARIANTS}
    for coin in args.coins:
        for w in range(args.windows):
            end = now - w * window_ms
            candles = fetch_candles(info, coin, args.interval, end - window_ms, end)
            if len(candles) < 300:
                print(f"{coin} w{w + 1}: {len(candles)} candles, skipped")
                continue
            for name, over in VARIANTS.items():
                res = Backtester(replace(base, coin=coin, **over), sz.get(coin, 2)).run(candles)
                totals[name].append(res)
    info.close()
    print(f"{'variant':36s} {'runs':>4} {'trades':>6} {'avgR':>7} {'ret%':>8} {'pf(mean)':>8} {'pos':>5}")
    for name, rows in totals.items():
        if not rows:
            continue
        n = len(rows)
        pfs = [r.profit_factor for r in rows if isinstance(r.profit_factor, float)
               and r.profit_factor != float("inf")]
        print(f"{name:36s} {n:4d} {sum(r.trades for r in rows):6d} "
              f"{sum(r.avg_r for r in rows) / n:+7.3f} "
              f"{sum(r.total_return_pct for r in rows) / n:+8.2f} "
              f"{(sum(pfs) / len(pfs)) if pfs else float('nan'):8.3f} "
              f"{sum(1 for r in rows if r.total_return_pct > 0):2d}/{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

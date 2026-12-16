#!/usr/bin/env python
"""Sweep EMA/ATR configs across coins and non-overlapping windows.

Free, read-only: uses the public Hyperliquid info API for candles and hlbot's
own Backtester. No keys needed.

The info API returns at most 5000 candles ending at ``end_time`` (it ignores
``start_time`` once the cap binds), so older windows are fetched by chaining
backward from the window end.

Usage:
  .venv/bin/python tools/sweep.py --coins SOL BTC ETH ARB DOGE \\
      --windows 4 --window-days 30 --interval 5m --out /tmp/sweep
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hlbot.api import InfoClient
from hlbot.backtest import Backtester
from hlbot.config import load

MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}

CANDLE_CAP = 5000  # info API cap per request


def clean(value):
    if value is math.inf:
        return "inf"
    if value is -math.inf:
        return "-inf"
    return value


def fetch_candles(info, coin, interval, start_ms, end_ms):
    """Fetch candles in [start_ms, end_ms] by chaining backward from end_ms.

    The API returns up to CANDLE_CAP candles ending at end_ts, most recent
    first is not guaranteed but results are sorted by us.
    """
    minute = MINUTES[interval]
    bar_ms = minute * 60_000
    out: dict[int, object] = {}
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


def config_for(fast, slow, trend, trend_filter, stop_atr, tp_r, coin="SOL",
               interval="5m", equity=10000.0, risk=1.0):
    cfg = load("config.toml")
    return replace(cfg, coin=coin, interval=interval, ema_fast=fast, ema_slow=slow,
                   trend_ema=trend, require_trend_filter=trend_filter,
                   stop_atr=stop_atr, take_profit_r=tp_r, equity_usd=equity,
                   risk_per_trade_pct=risk, slippage_bps=5.0, taker_fee_bps=4.5,
                   maker_fee_bps=1.5, max_spread_bps=5.0,
                   daily_loss_limit_pct=100.0, max_consecutive_losses=10**6,
                   cooldown_minutes=0, allow_short=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coins", nargs="+",
                    default=["SOL", "BTC", "ETH", "ARB", "DOGE"])
    ap.add_argument("--interval", default="5m", choices=sorted(MINUTES))
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--windows", type=int, default=4,
                    help="non-overlapping windows back from now")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--out", default="/tmp/sweep")
    args = ap.parse_args()

    base_cfg = load(args.config)
    info = InfoClient(base_cfg.base_url)
    meta = info.meta()
    sz_decimals = {name: a.sz_decimals for name, a in meta.items()}

    configs = {
        "live (5/13, no filter, 2ATR, 2R)": config_for(5, 13, 13, False, 2.0, 2.0),
        "candidate (20/50, trend 200, 1.5ATR, no TP)": config_for(
            20, 50, 200, True, 1.5, 0.0),
    }
    for name in configs:
        configs[name] = replace(configs[name], interval=args.interval,
                                equity_usd=base_cfg.equity_usd,
                                risk_per_trade_pct=base_cfg.risk_per_trade_pct)

    now = int(time.time() * 1000)
    window_ms = args.window_days * 86_400_000

    results = []
    for coin in args.coins:
        sz = sz_decimals.get(coin, 2)
        for w in range(args.windows):
            end_ms = now - w * window_ms
            start_ms = end_ms - window_ms
            candles = fetch_candles(info, coin, args.interval, start_ms, end_ms)
            if len(candles) < 200:
                print(f"{coin} window {w + 1}: only {len(candles)} candles, skipping")
                continue
            for cname, base in configs.items():
                c = replace(base, coin=coin)
                runner = Backtester(c, sz)
                res = runner.run(candles)
                pf = res.profit_factor
                results.append({
                    "coin": coin, "window": w + 1, "config": cname,
                    "fast": c.ema_fast, "slow": c.ema_slow,
                    "trend": c.trend_ema, "filter": c.require_trend_filter,
                    "stop_atr": c.stop_atr, "tp_r": c.take_profit_r,
                    "trades": res.trades, "wins": res.wins, "losses": res.losses,
                    "win_rate_pct": round(res.win_rate_pct, 2),
                    "expectancy": round(res.expectancy, 4),
                    "avg_r": round(res.avg_r, 4),
                    "total_return_pct": round(res.total_return_pct, 2),
                    "buy_hold_pct": round(res.buy_hold_return_pct, 2),
                    "max_dd_pct": round(res.max_drawdown_pct, 2),
                    "profit_factor": clean(pf),
                    "fees_paid": round(res.fees_paid, 2),
                    "halted": res.halted,
                })
                pf_s = f"{pf:.3f}" if pf != math.inf else "inf"
                print(f"{coin} w{w + 1} {cname[:30]:30s} trades={res.trades:3d} "
                      f"wr={res.win_rate_pct:5.1f}% exp={res.expectancy:+.3f}R "
                      f"ret={res.total_return_pct:+6.2f}% dd={res.max_drawdown_pct:5.2f}% "
                      f"pf={pf_s}", flush=True)

    info.close()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    csv_path = out / "sweep.csv"
    if results:
        with csv_path.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(results[0].keys()))
            writer.writeheader()
            writer.writerows(results)
        print(f"\nWrote {len(results)} rows to {csv_path}")

    print("\n=== By config (mean across coins & windows) ===")
    groups = defaultdict(list)
    for r in results:
        groups[r["config"]].append(r)
    for cname, rows in groups.items():
        n = len(rows)
        avg_ret = sum(r["total_return_pct"] for r in rows) / n
        avg_exp = sum(r["expectancy"] for r in rows) / n
        avg_wr = sum(r["win_rate_pct"] for r in rows) / n
        pfs = [r["profit_factor"] for r in rows if isinstance(r["profit_factor"], float)]
        avg_pf = sum(pfs) / len(pfs) if pfs else float("nan")
        pos = sum(1 for r in rows if r["total_return_pct"] > 0)
        print(f"{cname:42s} n={n:2d} ret={avg_ret:+7.2f}% exp={avg_exp:+.3f}R "
              f"wr={avg_wr:5.1f}% pf={avg_pf:.3f} positive={pos}/{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

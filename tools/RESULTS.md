# Backtrader cross-check, 2026-12-14

`tools/backtrader_crosscheck.py` ports the strategy, sizing, fees, slippage,
funding and guards to backtrader and runs both engines over the same candles.
Purpose: find out whether `hlbot/backtest.py` is flattering itself.

## Result

It is not. The verdict is identical in three timeframes and two sizing modes:
no profit factor above ~1.0, negative expectancy in R almost everywhere.

Full config, SOL, 90-day request (5000-candle API cap applies), funding
0.0125 bps/hour:

| interval | trades (hlbot / bt) | PF (hlbot / bt) | expectancy R (hlbot / bt) |
|---|---|---|---|
| 5m  | 131 / 142 | 0.563 / 0.578 | −0.247 / −0.237 |
| 15m | 203 / 209 | 0.745 / 0.828 | −0.124 / −0.074 |
| 1h  | 98 / 94   | 0.847 / 1.006 | −0.063 / +0.017 |

Signal parity was verified directly, not inferred from P&L: hlbot's own
`EmaAtrStrategy` and the ported backtrader indicators produce the **same cross
bars** (369/369 at 5m, 404/404 at 15m, 166/166 at 1h). The first two
implementations of the EMA/ATR seeding also matched exactly, which is why the
port carries `HlEma`/`HlAtr` instead of `bt.ind.EMA`/`bt.ind.ATR`.

The same run with `--trend-filter` is byte-identical to the run without it, in
both engines, confirming the earlier finding: `trend_ema` is 13 and `ema_slow`
is 13, so the filter can never reject a cross.

## Where the engines do disagree

- Trade counts differ by 4–11% and the return by up to 13 points. Paths diverge
  because backtrader can only activate a stop/take-profit on the bar *after* an
  entry fill completes, while `hlbot/backtest.py` checks the entry bar itself.
  With `--no-entry-bar-exit` the hlbot side moves to match.
- Compounding amplifies any early divergence: risk is a percentage of equity,
  so one differing trade resizes everything after it.
- Coarser timeframes converge (1h: 4 trades apart, PF within 0.16 of a value
  near 1.0). Intrabar sequencing is where the two implementations differ.

Treat a cross-engine result as a range, not a number. The range here is
"somewhere between bad and breakeven", which is enough to not treat this
configuration as an edge.

## Reproduce

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python tools/backtrader_crosscheck.py --interval 15m --days 90 \
    --backtrader /path/to/backtrader --out /tmp/cross
```

Needs a backtrader checkout (or install) readable by the venv. No keys, only
the public info API.

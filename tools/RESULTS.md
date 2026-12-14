# Backtrader cross-check, 2026-12-14

`tools/backtrader_crosscheck.py` ports the strategy, sizing, fees, slippage,
funding and guards to backtrader and runs both engines over the same candles.
Purpose: find out whether `hlbot/backtest.py` is flattering itself.

**It is.** Backtrader is consistently worse than hlbot on the same signals, and
the gap is gap fills: hlbot fills a stop that gapped at the stop price (its own
README admits this), backtrader fills it at the open, which is what the exchange
would do. Backtrader is the honest of the two.

## Signal parity first

Signals are identical, checked by running hlbot's own `EmaAtrStrategy` over the
same candle list rather than inferring from P&L: 369/369 bars at 5m, 404/404 at
15m, 166/166 at 1h. The port carries `HlEma`/`HlAtr` (copies of the SMA-seeded
EMA and Wilder ATR) because the stock indicators do not reproduce the engine.

## Result, full config, SOL, 90-day request (5000-candle API cap), funding 0.0125 bps/h

| interval | trades (hlbot / bt) | PF (hlbot / bt) | expectancy R (hlbot / bt) | max DD |
|---|---|---|---|---|
| 5m  | 131 / 120 | 0.563 / **0.290** | −0.247 / −0.469 | 36.2 / 51.1% |
| 15m | 203 / 203 | 0.745 / **0.580** | −0.124 / −0.230 | 36.2 / 42.9% |
| 1h  | 98 / 97   | 0.845 / **0.404** | −0.064 / −0.319 | 19.3 / 31.9% |

Same signals, same trade count at 15m, and backtrader still loses roughly twice
the expectancy hlbot reports. The difference is the fill of the losers, not the
number of them: win rates are within ~1 point at 15m.

Parameter variants, 1h, backtrader PF only (hlbot in brackets):

| variant | bt PF | hlbot PF |
|---|---|---|
| current (stop 2 ATR, TP 2R) | 0.404 | 0.845 |
| stop 1.5 ATR | 0.465 | 0.790 |
| stop 3 ATR | 0.549 | 0.612 |
| TP 1R | 0.507 | 0.814 |
| trend filter with `trend_ema` 200 | 0.325 | 0.846 |
| trend filter 200 + stop 1.5 | 0.465 | 0.790 |
| trend filter 200 + TP 3R | 0.244 | 0.651 |

Nothing clears 1.0. `--trend-filter` with `trend_ema` left at 13 is
bit-identical to no filter in both engines, confirming the dead-config finding.

## Build notes (both were caught and fixed here)

- OCO children: `oco=` must be passed when the order is created; `addinfo()`
  only attaches metadata. Without it both trigger and target stayed live and
  produced phantom reversed trades (trades > entries).
- Timestamps: a naive datetime's `.timestamp()` is local, so keys were 8 hours
  off until switched to `calendar.timegm`.

## Caveats

- One 90-day bear sample. Three timeframes of it is still one sample.
- Both engines assume a bar close fills next-open and neither models queue
  position or partial fills.
- `--no-entry-bar-exit` aligns hlbot with backtrader's inability to arm a
  trigger on the entry bar; at 1h it moves nothing, so it is not the driver here.

## Reproduce

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python tools/backtrader_crosscheck.py --interval 15m --days 90 \
    --backtrader /path/to/backtrader --out /tmp/cross
```

Needs a backtrader checkout (or install) readable by the venv. No keys, only
the public info API.

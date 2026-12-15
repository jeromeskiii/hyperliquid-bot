# Backtrader cross-check, 2026-12-14

`tools/backtrader_crosscheck.py` ports the strategy, sizing, fees, slippage,
funding and guards to backtrader and runs both engines over the same candles.
Purpose: find out whether `hlbot/backtest.py` is flattering itself.

It was, in one place, and that place is now fixed in the engine: a stop that
gapped was filled at the stop price instead of the open. After the fix both
engines agree closely.

## Signal parity first

Signals are identical, checked by running hlbot's own `EmaAtrStrategy` over the
same candle list rather than inferred from P&L: 369/369 bars at 5m, 402/402 at
15m, 166/166 at 1h. The port carries `HlEma`/`HlAtr` (copies of the SMA-seeded
EMA and Wilder ATR) because the stock indicators do not reproduce the engine.

## Result, full config, SOL, 90-day request (5000-candle API cap), funding 0.0125 bps/h

| interval | trades (hlbot / bt) | win % (hlbot / bt) | PF (hlbot / bt) | expectancy R (hlbot / bt) |
|---|---|---|---|---|
| 5m  | 131 / 153 | 24.43 / 23.53 | 0.563 / 0.451 | −0.247 / −0.359 |
| 15m | 203 / 211 | 26.11 / 26.07 | 0.746 / 0.634 | −0.124 / −0.202 |
| 1h  | 98 / 100  | 26.53 / 26.00 | 0.843 / 0.791 | −0.065 / −0.095 |

Win rates agree to within 1.6 points and trade counts to within 15%, so the two
implementations are measuring the same thing. Backtrader stays slightly worse:
it cannot arm a trigger until the bar after a fill, and `--no-entry-bar-exit`
moves the reference to match (15m: PF 0.734 vs 0.634, still a gap).

Parameter variants, 1h, after the fix (bt PF / hlbot PF):

| variant | bt PF | hlbot PF |
|---|---|---|
| current (stop 2 ATR, TP 2R) | 0.791 | 0.843 |
| stop 1.5 ATR | 0.703 | 0.788 |
| stop 3 ATR | **0.915** | 0.610 |
| TP 1R | 0.682 | 0.814 |
| TP 3R | 0.714 | 0.649 |
| trend filter, `trend_ema` 200 | 0.627 | 0.844 |
| trend filter 200 + stop 1.5 | 0.703 | 0.788 |

Nothing clears 1.0. The least bad is a wide 3 ATR stop at PF 0.915 on 88 trades.

## Engine fix that came out of this

`PaperBroker.check_candle` filled a gapped stop at the stop price and only
checked the stop first. It now:

- fills at the open when the bar opens past the stop (both directions),
- fills at the open when the bar opens past the target (a resting limit is
  marketable, so the position is gone before the bar's low can matter),
- keeps the stop-before-target order everywhere else.

Five tests in `tests/test_broker_state.py` cover it, four negative.
`tools/RESULTS.md` before this change reported PF 0.290 / 0.580 / 0.404 for
backtrader against 0.563 / 0.745 / 0.845 for hlbot; most of that gap was the
engine's own optimism, not the port.

## Port bugs found and fixed here

- Entries were always `self.buy()`; shorts were recorded as shorts but opened
  long, so triggers sat on the wrong side. The clearest symptom was trades
  running ±5R.
- OCO needs `oco=` at creation; `addinfo()` is metadata only.
- Sign triggers from the entry side captured at submission, not from
  `position.size` (positive even for shorts in this version).

## Caveats

- One 90-day bear sample. Three timeframes of it is still one sample.
- Neither engine models queue position, partial fills, or a limit fill worse
  than its price.
- These numbers predate the funding fix: funding used to be charged per bar at
  the *hourly* rate, so the 5m rows overcharge it 12-fold and the 15m rows
  4-fold. At 4.5bps taker fees the effect is small, but the 5m cells are the
  most affected.
- The 1h cell has ~100 trades, so its PF is noisy in both engines.

## Post-fix check (2026-12-15 UTC)

The cross-check now passes the selected coin/interval and prorated hourly
funding to **both** engines. Public SOL candles, 0.0125 bps/h funding:

| Window | Bars | Trades (hlbot / bt) | PF (hlbot / bt) | Exact signal bars |
|---|---:|---:|---:|---:|
| 15m, 20 days | 1921 | 80 / 85 | 0.709 / 0.674 | 144 / 144 |
| 5m, 12 days | 3457 | 83 / 111 | 0.561 / 0.562 | 266 / 266 |

The 5m trade-count difference (83 vs 111) is material: this is not execution
parity even when signal bars match. Do not treat either simulated return as a
live edge; investigate order timing and fill assumptions before using the
numbers for sizing.

## Reproduce

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python tools/backtrader_crosscheck.py --interval 15m --days 90 \
    --backtrader /path/to/backtrader --out /tmp/cross
```

Needs a backtrader checkout (or install) readable by the venv. No keys, only
the public info API.

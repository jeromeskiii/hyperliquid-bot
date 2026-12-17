# Hyperliquid Wallet Analyzer

Forensic analyzer for Hyperliquid wallets. Same three questions as the Polymarket analyzer, adapted to perps:

1. **What does it do?** — instruments, sizing, maker/taker, long/short bias, hold time, entry timing vs prior price move
2. **Skill or luck?** — round-trip trade win rate, profit factor, t-test, concentration, fee drag
3. **Does it still work?** — realized PnL, funding, recent decay, BTC vol regime, live exposure

One module (`hlbot/analyzer.py`, CLI: `hlbot analyze`), Markdown + JSON + charts out.

## Quickstart

Install the optional analyzer dependencies once:

```bash
.venv/bin/pip install -e '.[analyzer]'
```

Then analyze any wallet (key not needed):

```bash
.venv/bin/hlbot analyze 0xWALLET_ADDRESS
# or: .venv/bin/python -m hlbot.analyzer 0xWALLET_ADDRESS
```

`hlbot analyze` accepts the wallet as a positional argument, or via `--address`,
or falls back to `account_address` in `config.toml`.

Outputs to `reports/<wallet>/`:

- `report.md` — readable verdict + numbers
- `metrics.json` — machine-readable results
- `charts.png` — equity, vol regime, entry timing, PnL by coin

Caches under `data/analyzer-hyperliquid/` (fills, TWAP fill slices, funding, account state, candles, BTC RV). Use `--refresh` to refetch.

## Useful flags

| Flag | Meaning |
|---|---|
| `--days N` | Only fetch fills from the last N days (default: full history) |
| `--max-trades N` | Keep at most N most recent fills (default 100,000; `0` unlimited) |
| `--fee-bps B` | Hypothetical extra fee in bps on closed-trade volume for sensitivity |
| `--mom-days N` | Recent days of entries used for entry-timing analysis (default 30) |
| `--mom-coins N` | Max coins (by entry count) to fetch candles for (default 8) |
| `--no-momentum` | Skip entry-timing candle analysis |
| `--no-twap` | Exclude TWAP slice fills |
| `--refresh` | Ignore caches and refetch everything |
| `--data-dir DIR` | Cache directory (default: `data/analyzer-hyperliquid`) |
| `--report-dir DIR` | Report output directory (default: `reports`) |

## Data sources

- Hyperliquid public info API: `api.hyperliquid.xyz/info`
  - `userFillsByTime` — regular fills
  - `userTwapSliceFillsByTime` — TWAP slice fills (separate records from regular fills)
  - `userFunding` — funding payments
  - `clearinghouseState`, `spotClearinghouseState`, `openOrders`, `portfolio` — live account state and venue PnL
  - `candleSnapshot` — 15m candles for entry-timing analysis
- Binance.US hourly BTCUSDT klines — BTC realized-volatility regime reference

## What each section measures

**Trade reconstruction.** Per coin, processes fills chronologically in same-timestamp batches, tracks signed position and flips, and builds flat-to-flat round-trip episodes. Handles scaling in/out, flips (`Long > Short`), spot fills, and positions that existed before available fills (marked inferred).

**Entry timing.** For perp entries, compares entry direction (long/short) against the prior price move over 15m / 1h / 4h / 12h / 24h on Hyperliquid 15m candles. High aligned % = momentum/chasing; low = fading/mean reversion.

**Skill vs luck.** Closed trades: win rate, profit factor, payoff, expectancy, t-test of net trade PnL vs zero, coin-flip win-rate test, max streaks, concentration (top 1/3 share, ex-top-3), long/short and per-coin breakdown, hold-time buckets.

**Regime & decay.** Daily net realized PnL = `closedPnl − fees + funding` from fills/funding. Reports gross/fees/funding, fee share of gross, last 30d vs prior 30d, last 90d, win days, worst day, max drawdown, annualized daily Sharpe, days since last fill, and correlation of daily PnL with BTC 7d realized vol / vol terciles. Also shows Hyperliquid portfolio endpoint numbers (may differ due to unrealized/account timing) and live clearinghouse + spot balances + open orders.

## Limitations

- Hyperliquid `userFills` and `userTwapSliceFills` are separate; both are fetched by default (`--no-twap` to skip).
- Trade fees are per-fill `fee`; funding is reported at account level and excluded from per-trade skill PnL.
- Round-trip reconstruction relies on per-fill `startPosition`/size chains; when the API has gaps or transfers (notably HIP-3/spot balances), the analyzer resyncs at timestamp batches and marks entries as inferred. Episode counts can therefore differ slightly from venue/third-party trade counts.
- Entry timing uses 15m candles, so 15m is the finest lookback; it measures momentum vs reversion, not microsecond latency.
- Perp + spot fills are both included in volume/PnL; perp long/short breakdown excludes spot.
- Trade fetch capped at `--max-trades` most recent fills; `--days` narrows the window.

# hlbot

A small, guarded momentum bot for [Hyperliquid](https://hyperliquid.xyz) perpetuals.
Paper trading is the default. Live orders are opt-in, sized from a stop distance,
and wrapped in day-loss, cooldown and notional guards.

This is not financial advice. Perps can be liquidated and a bot can lose money
faster than you expect. Run paper first, then an unfunded/faucet testnet key, then
small mainnet size.

## What it does

- Reads closed candles from the public Hyperliquid info API.
- Enters long on an EMA fast/slow cross above the trend EMA, short on the mirror
  cross below it (shorts can be disabled).
- Sizes each trade so a stop-out loses `risk_per_trade_pct` of equity, capped by
  `max_leverage` and `max_notional_pct`.
- Places an ATR stop and an optional R-multiple take-profit, both anchored to the
  actual fill so slippage cannot shrink the R multiple.
- Exits on stop, take-profit, or an opposite cross. One position per coin.
- Stops taking new entries on the daily loss limit, after a consecutive-loss
  streak, or when a `KILL` file exists. Open positions keep their exchange stops.
- Persists state atomically and reconciles an exchange position on restart.

Paper mode simulates fills with slippage and taker fees and applies current
funding per closed candle. Backtests use the same code path over historical data
with signal-on-close and next-open execution (no lookahead).

## Layout

```
hlbot/config.py      validated TOML config, key loading
hlbot/api.py         read-only info client (retries, rate limit)
hlbot/indicators.py  EMA / Wilder ATR
hlbot/strategy.py    cross signal + trend filter
hlbot/risk.py        stop-based sizing, rounding, day/cooldown guards
hlbot/broker.py      PaperBroker and signed LiveBroker
hlbot/engine.py      loop, exits-first, reconciliation, status file
hlbot/backtest.py    deterministic historical simulation
hlbot/state.py       atomic JSON state
hlbot/cli.py         init / doctor / account / transfer / backtest / run / status / halt / resume
```

## Install

Python 3.11+ is required (3.14 is what this was built and tested on).

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

`config.toml`, `data/`, `keys/` and CSV output are git-ignored.

## Configure

```sh
.venv/bin/hlbot init          # writes config.toml
```

The defaults are deliberately modest: BTC, 15m, 0.5% risk, 3x max leverage, 50%
notional cap, 3% daily loss limit, 3-loss cooldown. Read the comments in
`config.example.toml`; unknown keys and out-of-range values fail startup.

`HL_PRIVATE_KEY` is read from the environment, or pass `--key-file` pointing at a
mode-0600 file. The key is never printed.

`account_address` (or `HL_ACCOUNT_ADDRESS`, or `--address`) selects the account
to read or trade while the key still signs. Leave it empty to use the key's own
address; set it when the signing key is an API wallet for another account. Check
any address without a key:

```sh
.venv/bin/hlbot account --address 0x...
```

USDC on Hyperliquid starts on **spot** and must be moved to **perp** before it is
collateral. The bot warns when perp equity is zero but spot USDC exists:

```sh
.venv/bin/hlbot transfer --amount 25 --to perp --key-file keys/mainnet.key
```

## Paper

```sh
.venv/bin/hlbot doctor
.venv/bin/hlbot run --once          # one decision, then exit
.venv/bin/hlbot run                 # continuous, Ctrl-C to stop
.venv/bin/hlbot status              # last status JSON
```

Paper state lives in `data/<network>/<coin>/`. Paper equity starts at
`equity_usd`; it is only a simulation.

## Backtest

```sh
.venv/bin/hlbot backtest --days 90 --interval 1h
.venv/bin/hlbot backtest --days 30 --interval 15m --funding-bps-hour 0.125 --csv curve.csv
```

Reports return, buy-and-hold comparison, max drawdown, win rate, profit factor,
expectancy in R, fees and an annualized Sharpe. Funding is an optional constant
estimate, not historical funding. Backtests are still optimistic: they assume
your order is filled at the next open and cannot model queue position or gaps
through the stop (a gap fills at the stop price here).

## Testnet

1. Create a **separate** wallet; never reuse a mainnet key.
2. Put the key in a mode-0600 file: `chmod 600 keys/testnet.key`.
3. Set `network = "testnet"`, `mode = "live"`.
4. Get testnet USDC from the Hyperliquid testnet faucet (the faucet needs the
   wallet address and is UI-driven).
5. Move faucet USDC from spot to perp: `hlbot transfer --amount N --to perp --key-file keys/testnet.key`
6. `hlbot doctor --live --key-file keys/testnet.key`
7. `hlbot run --key-file keys/testnet.key --i-understand-live-risk`

Testnet is a separate exchange with thinner books. A testnet pass does not prove
mainnet fills.

## Mainnet

Set `network = "mainnet"`, `mode = "live"` and keep `confirm_mainnet = true`.
Mainnet live additionally requires `--i-understand-live-risk`:

```sh
chmod 600 keys/mainnet.key
hlbot doctor --live --key-file keys/mainnet.key
hlbot run --key-file keys/mainnet.key --i-understand-live-risk
```

Before the first funded run:

- Fund the account, move USDC to perp, and confirm `doctor` shows the expected
  address and perp equity.
- Confirm `max_leverage` is at or below the coin's maximum (startup checks it).
- Confirm the account has no other open positions; the bot halts on foreign coins.
- Consider `use_isolated_margin = true` (the default) so one market cannot drain
  the whole account.
- Run `hlbot backtest` on the same coin/timeframe and read the drawdown, not just
  the return.

## Operations

```sh
hlbot halt      # create data/<network>/<coin>/KILL: no new entries
hlbot resume    # remove it
```

`status.json` is written every loop. A live restart reads the exchange position
and adopts it when it matches state; a mismatch halts instead of guessing. The
exchange-side stop survives a bot crash, and a restart re-learns the resting
stop/take-profit oids before trading resumes (a warning is logged if the position
has none). `close_on_exit = true` market-closes an
open position on SIGINT/SIGTERM (the default leaves it with its stop).

State is in `data/<network>/<coin>/state.json`. Back it up; deleting it loses the
day guard and the bot adopts the exchange position on the next start.

A launchd template lives in `deploy/com.hlbot.plist.template`.

## Safety model and limits

- Signing happens locally through the official `hyperliquid-python-sdk`; no key
  leaves the machine.
- The bot is a taker. Fees and slippage are charged on every fill.
- The daily loss and consecutive-loss guards are evaluated on realized and
  marked equity. A gap can exceed the daily limit before the next poll.
- Exits are checked once per closed candle in paper/backtest. The live path relies
  on exchange trigger orders, which fire intrabar.
- Stops are market triggers: fast moves can fill worse than the trigger.
- One process per state directory. Two live runners on the same account can
  double orders; the state file is not locked across processes.
- Hyperliquid minimum order value is $10; orders below `min_notional_usd` are
  skipped rather than shrunk.
- An API wallet is supported only through `HL_ACCOUNT_ADDRESS`; agent-wallet
  approval itself is done in the Hyperliquid UI.
- No websocket: decisions are polled (`poll_seconds`), so a decision can be up to
  one poll late.
- A fresh process's first live aggressive order can be rejected with "wallet
  does not exist" until collateral has been held for perp (cause unconfirmed).
  The broker then rests and cancels a far limit, verifies both steps, and
  retries once; if that limit fills or cannot be cancelled it fails closed.
- The strategy is a trend follower. In chop it loses to fees; the backtest above
  is one sample, not an edge proof.

## Tests

```sh
.venv/bin/python -m pytest
```

Tests are hermetic: mocked HTTP and a fake exchange, no keys or network.

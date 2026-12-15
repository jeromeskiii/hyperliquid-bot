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
hlbot/state.py       atomic JSON state, directory lock
hlbot/alert.py       webhook alerts for guard trips and a silent loop
hlbot/cli.py         init / doctor / account / transfer / backtest / run / status / halt / resume / heartbeat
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
.venv/bin/hlbot run --once          # one decision, then exit (nonzero on API/broker error; error saved in status.json)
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
estimate, not historical funding; `--funding-bps-hour` is an hourly rate and each
bar pays only its share of the hour. A bar that opens past the stop fills at the
open, not at the stop price, the same way the exchange would. What is still
optimistic: orders are assumed filled, queue position and partial fills are not
modelled, and a limit is filled the moment it is touched.

The info API returns at most 5000 candles per request, so a `--days` window
longer than that truncates from the start: 90 days of 5m is really the last
~17 days. Read the `candles` field before believing a window. One run is one
sample; vary the timeframe and funding and see whether anything survives.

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

Gate to funded mainnet, in order:

1. Clean `pytest` at HEAD and no uncommitted diff in the order path.
2. A week on testnet at the intended timeframe (paper does not prove fills).
3. The same backtest on the live coin, with funding set honestly: profit factor
   and expectancy in R, not return. Near or under 1 means this is an
   edge-probing instrument, so size it like one.
4. `alert_webhook` set and the heartbeat job loaded.
5. Fresh state directory; no foreign positions; `doctor` shows the expected
   address and perp equity.
6. Then leave it alone long enough to collect a real sample.

## Operations

```sh
hlbot halt      # create data/<network>/<coin>/KILL: no new entries
hlbot resume    # remove it, and clear a position-mismatch/equity halt in state
hlbot heartbeat # exit 2 and alert if status.json is stale
```

A position mismatch or exhausted equity is recorded in `state.json` and otherwise
survives every restart; `resume` clears it too. Stop the loop first: a running
loop keeps its own copy of the halt in memory and will rewrite the state file.

`status.json` is written every loop. A live restart reads the exchange position
and adopts it when it matches state; a mismatch halts instead of guessing. The
exchange-side stop survives a bot crash, and a restart re-learns the resting
stop/take-profit oids before trading resumes. If no verified resting protective
stop is found for an adopted or matched exchange position, the bot persists an
inspection halt (`halted_reason`) and stops new entries, discretionary
opposite-signal closes, and `close_on_exit` shutdown closes until inspected and
cleared with `hlbot resume`. `close_on_exit = true` market-closes an unhalted
open position on SIGINT/SIGTERM (the default leaves it with its stop).

Only one process may run per state directory: `run` takes an exclusive lock on
it and refuses to start if another holds it. `status`, `halt` and `resume` do not
need the lock.

### Alerts

Set `alert_webhook` in the config (or `HL_ALERT_WEBHOOK`, which wins) to a
webhook that accepts `POST {"text": "..."}`. The body carries the text as
`text`, `content` and `message` so Slack, Mattermost, Discord and ntfy-style
endpoints render it; an `ntfy.sh` URL is POSTed plain text instead, because ntfy
would otherwise publish the JSON verbatim. The bot posts once per transition
into a blocked state: the daily loss limit, a cooldown after consecutive losses,
a manual `KILL`, and every halt (position mismatch, equity exhausted). It does
not post when the state clears.

The loop dying is invisible from inside, so watch it from outside: the heartbeat
command is meant for a timer (`deploy/com.hlbot.heartbeat.plist.template` runs
every five minutes). It exits 2 and alerts when `status.json` is older than
`--max-age-seconds` (default `max(60, 3 * poll_seconds)`), and re-alerts at most
once per limit. Load it with the bot and unload both together.

State is in `data/<network>/<coin>/state.json`. Back it up; deleting it loses the
day guard and the bot adopts the exchange position on the next start. The UTC
day, opening equity, and trailing loss run are anchored from the exchange
(`portfolio` history and fills) on live start and on every UTC day rollover
before any entry decision, so starting on a fresh state directory or crossing
UTC midnight cannot reset the day limit at current equity. If exchange
portfolio history is unavailable, live entries are blocked
(`day-baseline-unavailable`) until a later poll anchors the day.

A launchd template lives in `deploy/com.hlbot.plist.template`; `run-hlbot.sh`
caffeinates the Mac and waits for the checkout to appear, so a volume that
mounts late does not silently mean "no bot".

Under launchd on an **external volume** two things differ from a terminal run,
both handled by the templates: TCC refuses `/Volumes` to `/bin/sh`, so
`run-hlbot.sh` and the `hlbot` shim fail with `Operation not permitted` and the
plists name the venv interpreter with `-m hlbot.cli` instead (that interpreter is
allowed; the wait-and-caffeinate wrapper is skipped, `KeepAlive` retries every
30s instead); and launchd cannot create files under `/Volumes`, so the logs go
to `~/Library/Logs/hlbot/`, not `data/`. An exFAT disk can also drop mid-run
(`Device not configured`): the loop dies, the restarted process reconciles the
exchange position, and the exchange-side stop keeps working while it is down.

## Safety model and limits

### Remaining risks / known limitations

- **Critical — a running live process keeps its loaded code.** Deploying source
  does not reload it. No live job was restarted: `close_on_exit = true` can
  market-close an open position. Inspect the exchange position, stop/TP and
  state; perform a controlled restart when flat and verify `hlbot status`.
- **High — exchange state can be delayed or unavailable.** The new order
  reconciliation halts when a trigger response is ambiguous, but an API read
  could briefly lag a fill, and a machine crash may interrupt the sequence.
  Confirm fills and resting triggers manually before resuming; test recovery
  against delayed/partial responses on testnet before relying on it in production.
- **High — manual or partial closes remain hard to attribute.** Known trigger
  order IDs are preferred, otherwise only the newest order ID is considered.
  A manual close without a known ID or truncated fill history may halt entries.
  Pending closes now persist their trigger IDs and retry complete fill matching.
  Add paginated exchange history and persistent IDs for all entry/exit orders
  before enabling automatic recovery of arbitrary manual or partial trades.
- **Medium — funding and backtests remain estimates.** Paper applies the
  current hourly funding rate across each bar; historical funding, queueing,
  partial fills and liquidity are not modeled. Recheck the strategy with
  historical funding and exchange-side testnet fills before sizing live.
- **Medium — exchange day-open baseline is approximate.** `guard_baseline`
  reads Hyperliquid's `portfolio` `"day"` bucket (`accountValueHistory`), which
  samples roughly hourly and includes deposits/withdrawals alongside trading
  PnL. Changing `LiveBroker.guard_baseline` was out of scope for this engine
  fix; follow up by reconciling `user_non_funding_ledger_updates` or exact
  midnight snapshots if strict transfer-adjusted day baselines are needed.
- **Medium — recovered stop size and direction are not cross-checked.**
  `LiveBroker.recover_triggers` classifies resting reduce-only trigger orders
  by price side relative to entry without verifying that trigger order size
  covers the full exchange position (or that `side` matches). Changing
  `recover_triggers` was out of scope for the engine halt fix; follow up by
  validating trigger order size and closing side against the exchange position
  and halting on partial-size protection.
- **High — no testnet exchange-fill validation of these live paths.** Tests use
  fake exchange responses, and the cross-check uses public candles only (an
  evidence gap, not a claim that testnet will fail). On a separate, authorized
  testnet wallet, exercise filled, rejected, delayed, partial, restart (with
  and without resting stops, fresh start and UTC day rollover), and
  trigger-cancellation (stop-fill and target-fill orphan cleanup) scenarios
  before considering funded use.

- Signing happens locally through the official `hyperliquid-python-sdk`; no key
  leaves the machine.
- The bot is a taker. Fees and slippage are charged on every fill.
- The daily loss and consecutive-loss guards are evaluated on realized and
  marked equity. A gap can exceed the daily limit before the next poll. In live
  mode both are anchored from the exchange on start and on UTC day rollover
  (blocking entries as `day-baseline-unavailable` until available), though the
  day baseline is a once-an-hour portfolio sample, so it can be up to an hour
  off.
- Exits are checked once per closed candle in paper/backtest. The live path relies
  on exchange trigger orders, which fire intrabar.
- Stops are market triggers: fast moves can fill worse than the trigger.
- A rejected stop trigger is treated as unprotected and the entry is closed
  only after the exchange position and resting orders are checked. A rejected
  take-profit warns and is dropped. When a position closes on the exchange (stop
  or take-profit fill), remaining reduce-only trigger orders for the coin are
  queried and cancelled with exchange confirmation before protection state is
  cleared or new entries resume; if open-order lookup or cancellation is
  ambiguous, the bot halts for inspection and keeps protection state intact.
- Stops and targets are rounded to the exchange's price tick (five significant
  figures except for integer prices, and at most `6 - szDecimals` decimals).
  A tick coarser than the stop distance leaves the stop close to the entry, so
  placement warns when a level lands on the wrong side.
- A close can split into several IOC fills. The bot sums complete close fills,
  preferring the known trigger order ID. If history is incomplete, it halts
  entries and saves `pending_close` in state rather than booking an equity
  delta as trade PnL. Later polls retry matching; a successful match books the
  close once and clears `pending_close`, but leaves the halt for review. The
  saved trigger IDs survive restart. Known IDs and close direction must match.
  Back up the state file before inspection; do not delete a pending close.
- One process per state directory, enforced by a directory lock. The lock is
  advisory and per-host; it cannot see a second host trading the same account.
- Hyperliquid minimum order value is $10; orders below `min_notional_usd` are
  skipped rather than shrunk.
- An API wallet is supported only through `HL_ACCOUNT_ADDRESS`; agent-wallet
  approval itself is done in the Hyperliquid UI.
- No websocket: decisions are polled (`poll_seconds`), so a decision can be up to
  one poll late.
- Alerts are webhook-only and best effort: a dead endpoint or an offline Mac
  loses them, and nothing retries. The heartbeat only proves the process is
  writing status, not that the exchange path works.
- The checkout lives on an external volume; if it unmounts at boot launchd cannot
  exec the helper at all. `run-hlbot.sh` waits for a late mount, but keeping the
  job loaded across an unplugged disk is still manual.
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

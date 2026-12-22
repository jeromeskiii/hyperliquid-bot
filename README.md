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

## LLM mode (abliterated)

Set `strategy = "llm"` and export an API key (`MARTLLM_API_KEY` by default) to
have an open-weight model propose each entry instead of the EMA cross. The
model sees recent candles, EMAs, ATR and your account state, and must answer
with strict JSON `{side, confidence, thesis}`. It only proposes: sizing, stops,
take-profits, day-loss, loss-streak and KILL guards all still apply, and a
timeout, malformed reply or confidence below `llm_min_confidence` is a no-trade
(`0` disables the floor: measured over 235 proposals it never fired and tested
not predictive — the deterministic entry gates do the selecting now). While a
position is held the loop does not consult the model at all; exits belong to
the stop/take-profit unless `reverse_exit = true`.
Requests are cached per closed candle, so cost is bounded by bar count.

Default endpoint is MartLLM (`deepseek/deepseek-v4.1-flash-uncensored`, an
uncensored DeepSeek). Venice is the other wired host: set
`llm_base_url = "https://api.venice.ai/api/v1"`,
`llm_model = "venice-uncensored-1-2"`, and
`llm_api_key_env = "VENICE_API_KEY"` (the live launch helper also reads
`~/.venice/key`). On that host the client turns off Venice's injected system
prompt, web search, and thinking traces so the reply stays the JSON contract.
Any other OpenAI-compatible `/chat/completions` endpoint works via
`llm_base_url`/`llm_model`. Connection errors before a response, and HTTP
429/5xx, retry twice with backoff. Timeouts are not retried (the call may
already have been billed), and neither are other 4xx responses. A missing
certifi CA bundle is not a retry problem: the path is fixed when the process
imports certifi, so the same missing file fails every attempt. That failure is
`LlmUnavailable`: it escapes the strategy, the process exits non-zero, and a
`KeepAlive` supervisor restarts it with a fresh import instead of trading
blind. `llm_extra_body` adds model-specific fields to every
request. `model`, `messages`, and `temperature` win over it, so a stray
`messages` key cannot replace the prompt. `response_format` and
`venice_parameters`, when the client sets them, win the same way. Set
`{ reasoning = { enabled = false } }` to stop paying for reasoning
traces as output tokens, which are ~75% of the bill on the default model.

Read [`docs/break-even.md`](docs/break-even.md) before running LLM mode at small
equity. At $25 the 5m/deepseek config burned ~1.1R/day in tokens, 8x a
round-trip fee, and the model's confidence sat in a narrow band so any useful
floor never fired. The current defaults cut every term: 15m cadence (one third
the calls), the ADX+breakout gate answered before any call is made, no calls
while a position is held, reasoning-off Venice (`~$0.0003/call measured, was
~$0.001`), and the confidence floor disabled in favour of the gates.

The model gets trade feedback: each new prompt shows its last
`llm_history_trades` closed trades (default 10, `0` disables), with entry/exit,
exit reason, net USD, and the entry proposal's confidence and thesis, plus
long/short win-loss stats. `llm_log.jsonl` records the thesis next to each
proposal. It learns in context from its stored fills, not by retraining weights.

**Bias desk** (`bias_source`, default `off`): the entry model only sees ~30 bars
of 15m data, so a slow desk adds higher-timeframe context. `builtin` asks the
same LLM every `bias_refresh_minutes` (default 240) for
`{bias, regime, confidence, catalysts}` from 4h/1d candles plus funding, open
interest and premium (no news feed; catalysts must come from that data). It runs
only right before a paid entry call, so a gated-out or blocked bar costs nothing,
and costs ~$0.0003 per read (`bias_log.jsonl`). The read lands in
`<data-dir>/bias.json` and the prompt as context only: it never gates, sizes or
places anything, and a read older than `bias_max_age_minutes` (default 720) is
omitted. `file` skips the model and only reads `bias.json`, so an external
news or multi-agent desk can write the same schema. `hlbot bias [--refresh]`
shows or regenerates the read; `status.json` carries it too. It is untested as
an edge: run it in paper and compare with `hlbot review` before enabling live.

Paper-test
the LLM mode before live: model signals are slower and less deterministic than
the cross. `hlbot backtest` supports `strategy = "ema"` only and rejects LLM
mode rather than silently testing a different strategy. The Python `Backtester`
accepts an injected strategy for replaying recorded decisions.

LLM stops and sizing use the configured `atr_period`. With `allow_short = false`,
short proposals can close an existing long but cannot open a short position.

### Remaining risks

- **Stale certifi path (was high after a checkout move; now fails loudly).** The CA path is fixed when the process imports certifi, so no in-process retry can repair it. It raises `LlmUnavailable`, which exits the process non-zero so a launchd `KeepAlive` job restarts a fresh interpreter; before this the loop traded blind on no-trade signals (observed: 47% of calls failing for 85 minutes). An unsupervised terminal run still just dies, with the reason in the message.
- **5xx retry may repeat a billed call (medium, cost).** 429 and 5xx are retried because that matches the info client. A 500 can mean the provider already generated tokens. Follow-up: retry 5xx only when the gateway says the attempt was not billed.
- **Timeout or other 4xx skips the candle (low).** Those are not retried, because a timeout may already have been billed and a 4xx is not transient. Follow-up: retry `ConnectTimeout` only after the gateway confirms connect timeouts are free.
- **Unmapped exceptions leave the run loop (low).** `complete` no longer catches every error. A transport error outside the mapped set is not turned into a no-trade, and `Engine.run` only catches info and broker errors, so the process exits. Follow-up: when a new exception shows up as a process death, handle that type explicitly.

## Layout

```
hlbot/config.py      validated TOML config, key loading
hlbot/api.py         read-only info client (retries, rate limit)
hlbot/indicators.py  EMA / Wilder ATR
hlbot/strategy.py    cross signal + trend filter
hlbot/llm.py         LLM signal proposer (strategy = "llm")
hlbot/risk.py        stop-based sizing, rounding, day/cooldown guards
hlbot/broker.py      PaperBroker and signed LiveBroker
hlbot/engine.py      loop, exits-first, reconciliation, status file
hlbot/backtest.py    deterministic historical simulation
hlbot/state.py       atomic JSON state, directory lock
hlbot/alert.py       webhook alerts for guard trips and a silent loop
hlbot/watch.py       read-only stop check, off-host deadman, fill ledger, daily digest
hlbot/analyzer.py    forensic wallet report: behavior, skill vs luck, regime (optional deps)
hlbot/cli.py         init / doctor / account / analyze / transfer / backtest / run / status / halt / resume / heartbeat / watch
```

## Install

Python 3.11+ is required (3.14 is what this was built and tested on).

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,analyzer]'
```

Use `.venv/bin/pip install -e .` if you only want the core trading bot without
optional `hlbot analyze` dependencies (`pandas`, `numpy`, `scipy`, `requests`,
`matplotlib`, `pyarrow`).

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
.venv/bin/hlbot review              # scorecard: trades, fees, funding, LLM cost/confidence
```

Paper state lives in `data/<network>/<coin>/`. Paper equity starts at
`equity_usd`; it is only a simulation.

### Isolated live-matched LLM forward run (15m gated, $25)

The forward experiment must mirror what live actually trades, or it validates
a different strategy. Live is now LLM on 15m with the deterministic entry
gate, confidence floor off, and `reverse_exit = false`, so the paper run is
identical, with `equity_usd = 25` mirroring the funded account (~$24) so
min-notional skips, size rounding, and the ~3-stop daily loss limit surface
here before they cost anything live.

`deploy/run-paper-llm-15m.sh` uses `data/config.paper-llm-15m-gated.toml` and
`data/paper-sol-llm-15m-gated/`. It refuses anything except paper/LLM/SOL/15m
with the gate on and `reverse_exit` off, reads `VENICE_API_KEY` from the
environment or `~/.venice/env`, and supplies no exchange key or live-risk
flag. The active config is git-ignored; copy the tracked
`deploy/config.paper-llm-15m.example.toml` over it and set `alert_webhook` to
page guard trips.

```sh
deploy/run-paper-llm-15m.sh --once
.venv/bin/hlbot status --config data/config.paper-llm-15m-gated.toml --data-dir data/paper-sol-llm-15m-gated
.venv/bin/hlbot review --config data/config.paper-llm-15m-gated.toml --data-dir data/paper-sol-llm-15m-gated
```

For launchd, substitute `__ROOT__` and `__HOME__` in
`deploy/com.hlbot.paper-llm-15m.plist.template`. Logs go to
`~/Library/Logs/hlbot/paper-llm-15m.{out,err}.log`. The job restarts on failure
(and on a stale-certifi `LlmUnavailable`, by design) and runs until unloaded.
The live gate is 100-200 trades net of fees and tokens at profit factor > 1.3
and max drawdown < 10%. The 5m run (`deploy/run-paper-llm.sh`,
`data/paper-sol-llm-5m/`) is retired evidence: 19 trades, PF 0.89, negative
expectancy; its notes are in `data/paper-sol-llm-5m/experiment.md`. The
earlier 15m/$10k run was retired 2026-12-16; its notes are in
`data/paper-sol-llm-15m/experiment.md`.

### Separate 1h paper template

`deploy/config.paper-llm-1h.example.toml` is a separate paper-only template
with an experimental 0.65 confidence threshold, 200-period trend EMA, ADX > 25,
and a close beyond the prior 20 bars as an entry trigger. These are unproven
filters, not evidence of an edge. The trend and breakout use 1h candles, not a
separately fetched higher timeframe. Use a separate configuration and state
directory; the 5m launcher deliberately rejects 1h. No 1h job or launcher is
installed by this template. The LLM prompt uses the configured fast and slow
EMA periods and prior swing range, and does not include the held position.
The reasoning-off option depends on provider support and does not guarantee any
particular cost reduction.

The entry gates themselves (`paper_adx_min`, `paper_breakout_bars`,
`paper_swing_lookback`, `paper_htf_multiple`/`paper_htf_ema`) only read closed
candles, so they are valid in `mode = "live"` too and the live config uses
them. `daily_new_entry_limit` and `paper_trailing_atr` stay paper-only
(rejected in live): the first is entry-slot accounting, the second ratchets a
local stop that live exchange-side triggers do not honour.
`daily_new_entry_limit` defaults to 0 (disabled); when set,
entry slots are persisted before opening, and uncertain accounting blocks new
entries. Reservations may conservatively count failed opens. The limit does
not block existing-position exits. A legacy state without a same-day count
blocks entries until the next UTC day; if its accounting date is also missing,
operator investigation is needed instead of guessing. The paper trailing ATR
is streamed and persisted (`data/<run>/trail_atr.json`), so it matches the
backtester's Wilder ATR and survives restarts without re-seeding.

For offline Python backtest experiments only, `Backtester(..., trailing_atr=3)`
ratchets a stop from each closed candle's close and ATR, effective on the next
bar. Set `take_profit_r=0` separately to compare a trail without a fixed target.
The trail is disabled by default, is not exposed in the CLI, and does not change
paper or live stops. No profitability or out-of-sample result is implied.

## LLM cost and confidence

With `strategy = "llm"`, every real API call appends one JSON line to
`<data-dir>/llm_log.jsonl` (tokens, estimated USD from `llm_price_*`, the
proposed side, and the **raw** confidence before the floor gate), and
`status.json` carries running `llm_calls` / `llm_est_usd` totals. Cached
candles are not re-billed. `hlbot review` prices the run and joins entry
confidence to trade outcomes; `tools/RESULTS.md`-style backtests stay the
place for edge. These figures are estimates, not provider billing limits: missing
usage, timeouts, retries, stale prices, and failed log writes can undercount.
`llm_daily_spend_cap_usd` (0 disables) stops further LLM calls for the UTC day
once the running estimate reaches the cap; stops and take-profits still fire.
While flat and entries are blocked (KILL / daily loss / cooldown), the engine
does not call the LLM at all. Offline validation uses
`hlbot llm-replay` (disk-cached replies, fees + token costs, non-overlapping
windows and walk-forward OOS) and `tools/llm_experiment_ladder.py`. Replay
cache hits require the same coin, interval, model and exact prompt; older
rows keyed only by candle timestamp are ignored and must be paid for again.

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

## Wallet analyzer

Forensic report on any Hyperliquid wallet, key not needed. Installs optional
pandas/numpy/scipy/matplotlib/pyarrow deps:

```sh
.venv/bin/pip install -e '.[analyzer]'
.venv/bin/hlbot analyze 0xWALLET_ADDRESS
```

Answers three questions from public fills, TWAP slices, funding, live account
state and 15m candles: what it trades and how, whether returns are skill or luck
(win rate, profit factor, t-test, concentration), and whether it still works
(realized PnL, fees/funding, recent decay, BTC vol regime, live exposure).
Writes `reports/<wallet>/{report.md,metrics.json,charts.png}` and caches under
`data/analyzer-hyperliquid/`. Use `--refresh` to refetch, `--days N` to narrow
history, `--no-momentum` to skip candles. Full notes:
[docs/analyzer-hyperliquid.md](docs/analyzer-hyperliquid.md).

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

### Live 4h EMA SOL launcher (`FIXED_CTRL_s2_tp2`)

`deploy/run-live-4h-ema.sh` runs the frozen ungated 4h EMA 12/48 SOL strategy on
mainnet with state in `data/live-4h-ema-sol`. The config is gitignored; create it
from the tracked template and set the alert endpoint only in that untracked copy:

```sh
mkdir -p data ~/Library/Logs/hlbot
cp deploy/config.live-4h-ema.example.toml data/config.live-4h-ema-sol.toml
# edit data/config.live-4h-ema-sol.toml: set alert_webhook (never commit it)
chmod 600 keys/mainnet.key
deploy/run-live-4h-ema.sh --once   # preflight + one pass; omit --once under launchd
```

The launcher refuses a missing config or any drift from the tracked example
template except `alert_webhook`, and accepts only an optional `--once`. Stop the
old `com.hlbot` signing job before loading
`deploy/com.hlbot.live-4h-ema.plist.template`, and replace the existing heartbeat
job with `deploy/com.hlbot.heartbeat.plist.template` rendered with
`__DATA_DIR__=data/live-4h-ema-sol`. Risk differs from the paper forward test:
`risk_per_trade_pct = 1.5` (paper uses 0.2) because at ~$37 equity the paper risk
falls below Hyperliquid's $11 minimum order; see `docs/4h-ema-results.md`. To
stop new entries for this deployment: `hlbot halt --data-dir data/live-4h-ema-sol`.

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
stop/take-profit oids before trading resumes (a warning is logged if the position
has none). `close_on_exit = true` market-closes an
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
every five minutes). Render that template with `__PROJECT_DIR__`, `__LOG_DIR__`,
and `__DATA_DIR__` set to the job's state directory (`data/live-4h-ema-sol` for
the live 4h EMA job or `data/live3` for `com.hlbot`); there is only one
`com.hlbot.heartbeat` label, so replace/reload it rather than adding a second
job. It exits 2 and alerts when `status.json` is older than
`--max-age-seconds` (default `max(60, 3 * poll_seconds)`), and re-alerts at most
once per limit. Load it with the bot and unload both together. That check dies
with this Mac. A live loop also posts `hlbot-beacon <network>/<coin>/<mode> <unix>` to
`alert_webhook` at most every five minutes, which is what another machine reads.
A paper loop on the same coin does not satisfy the live check.

### Watch (other machine, no key)

`hlbot watch` is read-only. It does not sign and it does not import the order
path. Point it at the same `config.toml` (it only needs `account_address`,
`network`, `coin`, and the ntfy `alert_webhook`) and cron it somewhere that is
not this checkout:

```sh
hlbot watch                  # one pass; exit 2 if a stop is missing or the beacon is stale
hlbot watch --digest-now     # also print today's pnl / fees / funding / drawdown
hlbot watch --loop           # only if that host has no cron
```

Each pass:

- Reads positions and trigger orders from the public info API and requires a
  reduce-only stop on the losing side of entry, sized to the whole position.
  A take-profit alone does not count. A missing order size fails closed.
- Appends new fills and funding rows to `watch-data/` (not `data/`). Losing
  `state.json` does not lose this ledger.
- Treats the newest `hlbot-beacon` on the ntfy topic, or the mtime of
  `--status-file` when you pass one, as liveness. No beacon for 15 minutes
  (override with `--max-age-seconds`) exits 2. A non-ntfy webhook cannot be
  read back, so the deadman stays unconfigured unless you pass `--status-file`.
- Once per UTC day, posts a digest: realized pnl, fees, funding, drawdown
  versus `daily_loss_limit_pct`, naked positions, and — if you pass `--log-file`
  — LLM decision counts (trade / hold / error).

The beacon only exists after the running bot is restarted onto this code.
Until then `watch` correctly reports that it has not seen one. Unload `watch`
when you pause the bot, or it will page you for the silence.

State is in `data/<network>/<coin>/state.json`. Back it up; deleting it loses the
day guard and the bot adopts the exchange position on the next start. The day's
opening equity and the trailing loss run are also re-read from the exchange on a
live start (`portfolio` history and fills), so starting on a fresh state
directory cannot silently reset the day limit or the cooldown streak.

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

### Rollback

To roll the deploy back to a previous release SHA:

1. `hlbot halt --data-dir data/live-4h-ema-sol` (or `--data-dir data/live3` for
   the old LLM job; creates `KILL`) and wait for the loop to
   stop writing `status.json`; confirm the account is flat and any exchange
   stops are cancelled. Never roll back while a position is open.
2. Load the previous SHA in a detached worktree, or check it out in place:
   `git worktree add --detach /tmp/hlbot-rollback <sha>`.
3. Validate it read-only against the live API from that worktree before
   restarting the job (the venv can come from the main checkout):
   `PYTHONPATH=/tmp/hlbot-rollback .venv/bin/python -m hlbot.cli doctor --live
   --key-file keys/mainnet.key --config data/config.live-4h-ema-sol.toml`.
4. Load the heartbeat job (`com.hlbot.heartbeat.plist`) if it is not already
   running; a silent loop must page someone.
5. Only then remove `KILL` (`hlbot resume`) and let `KeepAlive` restart the loop.
   To roll forward, repeat with the current `main` SHA.

Drill 2026-12-19: started the previous release `b57aa8c` from a detached
worktree and ran `doctor --live` against mainnet; the key loaded, signing was
accepted for the unified account, 37.65 spot USDC collateral, no positions and
no open orders. Nothing was sent to the exchange and `KILL` stayed in place.

## Safety model and limits

- Signing happens locally through the official `hyperliquid-python-sdk`; no key
  leaves the machine.
- The bot is a taker. Fees and slippage are charged on every fill.
- The daily loss and consecutive-loss guards are evaluated on realized and
  marked equity. A gap can exceed the daily limit before the next poll. On a
  live start both are re-seated from the exchange, but the day baseline is a
  once-an-hour portfolio sample, so it can be up to an hour off.
- Exits are checked once per closed candle in paper/backtest. The live path relies
  on exchange trigger orders, which fire intrabar.
- Stops are market triggers: fast moves can fill worse than the trigger.
- A stop trigger the exchange refuses is treated as unprotected: the entry is
  market-closed and the failure surfaced. A refused take-profit only warns and is
  dropped; the stop stays.
- Stops and targets are rounded to the exchange's price tick (five significant
  figures, and at most `6 - szDecimals` decimals). A tick coarser than the stop
  distance leaves the stop close to the entry, so placement warns when a level
  lands on the wrong side.
- A close can split into several IOC fills. Realized PnL and fee are summed over
  every fill that makes up the position, not read from the last one.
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
  writing status, not that the exchange path works. `hlbot watch` on another
  host re-checks exchange stops and a beacon the loop posts; it still cannot
  see a beacon the webhook never accepted.
- If the checkout lives on an external volume and unmounts at boot, launchd
  cannot exec the helper at all. `run-hlbot.sh` waits for a late mount, but
  keeping the job loaded across an unplugged disk is still manual. (This
  checkout runs on internal APFS.)
- A fresh process's first live aggressive order can be rejected with "wallet
  does not exist" until collateral has been held for perp (cause unconfirmed).
  The broker then rests and cancels a far limit, verifies both steps, and
  retries once; if that limit fills or cannot be cancelled it fails closed.
- The strategy is a trend follower. In chop it loses to fees; the backtest above
  is one sample, not an edge proof.
- Historical paper funding uses the exchange history when it is available; missing
  history falls back to the current rate, and missing historical rows contribute
  zero for their bar. Funding, liquidity, partial fills and voids remain modeled
  imperfectly in paper mode.
- The live day baseline adjusts recognized post-midnight USDC flows. Portfolio
  sampling and unrecognized ledger schemas can still make it inexact.
- Restarted trigger recovery validates supplied size and closing side. If the
  exchange omits both fields, recovery can only verify the trigger price.

## Tests

```sh
.venv/bin/python -m pytest
```

Tests are hermetic: mocked HTTP and a fake exchange, no keys or network.

### Medium-finding remediation validation

```sh
# MED-1..3 (funding replay, day baseline, trigger recovery)
.venv/bin/python -m pytest tests/test_api.py tests/test_engine.py tests/test_live_broker.py
# MED-4..9 (LLM skip-when-blocked, spend cap, position-blind prompt, replay, prices)
.venv/bin/python -m pytest \
  tests/test_llm.py tests/test_llm_replay.py tests/test_engine.py \
  tests/test_paper_gates.py tests/test_regime_gates.py \
  tests/test_backtest.py tests/test_cli.py tests/test_config.py
# GAP-001/002/004/006 (analyzer 429 exhaustion & truncation, corrupt parquet cache recovery, CI extra, offline coverage)
.venv/bin/python -m pytest tests/test_analyzer.py tests/test_cli.py
# Full suite (install with `pip install -e '.[dev,analyzer]'`, matching CI)
.venv/bin/python -m pytest
```

See `docs/remediation-report.md` for per-finding root causes, fixes, and
acceptance criteria. On branch `feat/analyzer-hyperliquid` (2026-12-17):

- Analyzer remediation changes: `hl_info()` now raises on exhausted 429/5xx
  retries instead of returning `None`; partial fill fetches mark
  `truncated=True`, skip caching errored snapshots, and surface a truncation
  warning in report verdicts; first-page API failure raises an API error instead
  of "No fills returned"; corrupt parquet caches (`fills`, `funding`, `candles`,
  `btc_rv`) log recovery, unlink, and refetch with atomic `.tmp` writes; CI
  installs `.[dev,analyzer]`; and `tests/test_analyzer.py` now runs 20 hermetic
  offline tests.
- Targeted analyzer/CLI run (`tests/test_analyzer.py tests/test_cli.py`):
  **31 passed / 0 failed / 0 skipped / 0 blocked**.
- Full suite (`.venv/bin/python -m pytest`): **316 passed / 0 failed /
  0 skipped / 0 blocked** (`compileall -q hlbot` exit 0).

### Remaining risks / known limitations and deferred work

- **Live deployment & rollback (`GAP-007` / `OPS-8`):** The local launchd job
  `com.hlbot.live-4h-ema-sol` runs the fixed 4h EMA SOL strategy on funded
  mainnet with state in `data/live-4h-ema-sol`; the old `com.hlbot` job is
  stopped. Funded testnet entry/stop-out validation on the final commit and a
  documented rollback drill remain unperformed; the paper 4h EMA forward test
  continues separately.
- **Remediation 2026-12-22 — live alert topic in local history (high, unresolved):**
  Commit `ca01ff6` still contains the previous ntfy topic in local Git history
  because history was not rewritten. Rotate that topic and remove/squash the old
  commit before pushing to the public remote; only the tracked template was
  scrubbed in the follow-up commit.
- **Remediation 2026-12-22 — required PR/CI gate (medium, unresolved):** The
  follow-up remediation commit is on `main` and unpushed per task instruction,
  so the required branch/PR and GitHub Actions `test (3.11)`/`test (3.13)` checks
  have not been run on it. Follow-up: move to a PR and let CI pass before merge.
- **Remediation 2026-12-22 — live endpoint rotation (medium, unresolved):** The
  untracked `data/config.live-4h-ema-sol.toml` still holds the live webhook used
  by the running job; rotating the topic requires editing that file and a
  controlled restart while flat. The tracked template now ships with an empty
  webhook.
- **Binance.US `get_json` 429/5xx exhaustion (`GAP-003`, closed):**
  `hlbot/analyzer.py:get_json` now tracks `last_status` and raises
  `RuntimeError` after exhausting 429/5xx retries (matching `hl_info`), instead
  of raising `TypeError` on `raise last`. Covered by
  `test_get_json_raises_runtime_error_after_retry_exhaustion`.
- **Analyzer auxiliary partial degradation (residual):** If funding, account, or
  candle fetches fail after retries while fills succeed, the analyzer logs the
  error, skips poisoning those caches, and renders a best-effort report. Mocked
  offline tests assume current Hyperliquid/Binance.US response schemas.
- **LLM cost & strategy risks (prior batch):** Daily spend cap and
  `llm_log.jsonl` estimates use configured `llm_price_*`, not provider invoices
  (missing `usage` undercounts); offline ladder first passes
  spend tokens. Reverse/exit churn is gone by default (`reverse_exit = false`:
  the loop neither bills nor acts on a model call while a position is held),
  and the recommended confidence floor is disabled in favour of deterministic
  gates. Replay cache hits now require the same coin, interval, model and prompt
  (`M1`); unkeyed legacy rows are ignored. Paper trailing-stop ATR continuity
  versus the backtester (`M2`) was closed in `774d6cb` (`trail_atr.json`).
- **Runtime certifi path (`GAP-008`, closed for supervised runs):** Moving a
  checkout under a running process invalidates the cached `certifi` CA path
  until the interpreter restarts. That is now `LlmUnavailable` -> non-zero
  exit -> launchd `KeepAlive` restarts the process.
- **2026-12-22 review fixes & remaining limits:**
  - *Closed:* `Engine` spend-cap pre-checks (`_llm_skip_reason`, `_refresh_bias`,
    and `reverse_exit`) pass candle-open `latest.ts` to match
    `LlmStrategy.evaluate()` / `_log_call()` across UTC midnight.
    `tools/sweep.py:run_cached` clamps post-fill `take_profit <= 0` to `None`,
    matching `hlbot/engine.py`, `hlbot/backtest.py`, and `hlbot/risk.py`.
    `BiasDesk` refresh spend is now added to `LlmStrategy.cost["day_est_usd"]`
    via `LlmStrategy.record_spend()` so bias calls share
    `llm_daily_spend_cap_usd` while keeping `bias_log.jsonl` separate from
    `llm_log.jsonl` and `llm_calls`.
  - *Remaining risk — Live exchange execution (medium, non-blocking):* Remote
    GitHub Actions CI passed on `f2754df` (run `51096326725`) and on the two
    follow-up fixes through `7ba25a4` (PR #30, run `51103651097`) for Python
    `3.11` and `3.13`; `compileall` passed locally on Python `3.11`, `3.13`,
    and `3.14.4`. Live exchange fills were not run in this offline pass.
    Follow-up: complete funded testnet validation (`GAP-007` / `OPS-8`) before
    live mainnet trading.

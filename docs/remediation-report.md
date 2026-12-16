# Remediation report — Medium findings

## MED-1 — Paper funding uses a spot rate during historical replay

- **Severity / affected components:** Medium. `hlbot/engine.py` paper replay path; `hlbot/api.py` funding reads.
- **Impact:** When a paper position spans more than one unseen closed candle, the current implementation applies one current funding rate to every replayed candle. Historical funding changes can therefore make paper equity diverge from the rates that applied during downtime.
- **Root cause:** `Engine.step` calls `InfoClient.funding()` once and reuses the scaled result for all `unseen` candles.
- **Recommended remediation:** Add a paginated `fundingHistory` client method. For paper replay, map historical hourly funding to each replayed bar and retain the existing spot-rate behavior only if history is unavailable.
- **Acceptance criteria:** Two replayed bars with different historical rates charge their corresponding rates; a historical-funding error falls back to the spot rate; normal new-bar funding remains covered by existing tests.
- **Residual risk:** Paper fills, liquidity, and partial fills remain simulated rather than exchange-native.

## MED-2 — Day-loss baseline excludes post-midnight capital flows

- **Severity / affected components:** Medium. `hlbot/broker.py` live `guard_baseline`; `hlbot/api.py` ledger read.
- **Impact:** A deposit after midnight can make a trading drawdown look smaller; a withdrawal can look like a trading loss. Either can make the daily-loss guard make an incorrect entry decision.
- **Root cause:** `LiveBroker.guard_baseline` selects a portfolio value around UTC midnight without incorporating non-funding ledger movements after midnight.
- **Recommended remediation:** Retrieve non-funding ledger updates from UTC midnight and adjust the selected baseline by net USDC inflows/outflows. Preserve the prior baseline if the ledger request fails.
- **Acceptance criteria:** A deposit raises the baseline; a withdrawal lowers it; a ledger failure returns the unadjusted portfolio baseline.
- **Residual risk:** The portfolio history remains sampled, and unrecognized ledger shapes are not adjusted.

## MED-3 — Recovered protective triggers are not verified for size or side

- **Severity / affected components:** Medium. `hlbot/broker.py` `LiveBroker.recover_triggers`; live restart/adoption protection recovery.
- **Impact:** After a restart, a partial-size or wrong-side reduce-only trigger can be treated as full protection. Residual exposure can then be unprotected.
- **Root cause:** `recover_triggers` classifies triggers by trigger price relative to entry, without checking order size or whether the order closes the held side.
- **Recommended remediation:** Recover a trigger only if its price classifies it, its supplied size covers the position within precision tolerance, and its supplied side closes the position. Keep compatibility with exchanges that omit optional side/size fields.
- **Acceptance criteria:** A half-size stop is rejected; a wrong-side long trigger is rejected; a full-size correct-side stop is recovered.
- **Residual risk:** When the exchange omits both size and side, price classification is the only available evidence. Duplicate qualifying triggers remain last-writer-wins.

## Validation results

The following commands were run on this branch after the remediation:

```sh
.venv/bin/python -m pytest tests/test_api.py tests/test_engine.py tests/test_live_broker.py
.venv/bin/python -m pytest
```

- Targeted command: **78 passed, 0 failed, 0 skipped, 0 blocked**.
- Full command: **172 passed, 0 failed, 0 skipped, 0 blocked**.
- MED-1 acceptance criteria passed: distinct replay rates and history-error fallback are covered by `tests/test_engine.py`; funding-history pagination is covered by `tests/test_api.py`.
- MED-2 acceptance criteria passed: deposit, withdrawal, and ledger-error baseline cases are covered by `tests/test_live_broker.py`.
- MED-3 acceptance criteria passed: undersized, wrong-side, and valid recovered triggers are covered by `tests/test_live_broker.py`.

# Operations batch — forward-experiment and tooling findings (2026-12-16)

Source: operator review checklist of 2026-12-16 plus one user decision (5m is
the intended strategy; paper-equity choice delegated). Fixed on branch
`fix/llm-signal-guards`, commits `f478453`–`3460768` (local, unpushed).

## OPS-1 — venv console scripts and editable install dead after repo move

- **Severity / affected components:** Medium. `.venv/bin/*` (hlbot, pip, pytest, httpx, …), editable finder `MAPPING`, `pyvenv.cfg`.
- **Impact:** Every README command (`.venv/bin/hlbot …`) failed; `hlbot` resolved against the nonexistent `/Users/ohmskiii/hlbot`. No documented workflow from the moved checkout was runnable.
- **Root cause:** Repo moved `/Users/ohmskiii/hlbot` → `/Users/ohmskiii/Builds/hlbot`; venv bakes absolute paths into shebangs and the editable-install finder at creation time.
- **Recommended remediation:** Regenerate the venv in place, force-reinstall pip and the editable package, then force-reinstall every script-owning dependency.
- **Acceptance criteria:** No `/Users/ohmskiii/hlbot` reference remains in `.venv/bin`; `.venv/bin/hlbot --version/status/review` work; suite runs through `.venv/bin/python -m pytest`. **Passed** 2026-12-16.
- **Residual risk:** Moving the repo again re-breaks the venv; the README quickstart (recreate `.venv`) is the sanctioned recovery.

## OPS-2 — Paper experiment ran 15m while live trades LLM on 5m

- **Severity / affected components:** Medium. `data/config.paper-llm-15m.toml`, `deploy/run-paper-llm.sh`, plist template, README forward-run section.
- **Impact:** The forward run validated a timeframe that is not traded — all six real mainnet fills were 5m candles — so its results would not transfer to a live restart.
- **Root cause:** The experiment was created with 15m without a live-config comparison; no guard tied experiment identity to the live strategy.
- **Recommended remediation:** Per the user decision (5m intended), retarget the experiment: `data/config.paper-llm-5m.toml`, state `data/paper-sol-llm-5m/`, runner guard now demands paper/llm/SOL/**5m**, plist `com.hlbot.paper-llm-5m`; boot out the 15m job leaving its state final; live `config.toml` deliberately unchanged.
- **Acceptance criteria:** Guard rejects the old 15m config (tuple mismatch, exit non-zero); the launchd job runs and takes 5m-aligned decisions. **Passed**: job PID live since 18:17 UTC, first launchd candle 1797444900000 (5m-aligned).
- **Residual risk:** The Dec-18 Cloudroom review loop still names the 15m path; a SUPERSEDED pointer sits in the old `experiment.md`, but the loop prompt itself was not editable from this desktop.

## OPS-3 — Paper equity $10k vs live $24 masked live-scale failure modes

- **Severity / affected components:** Medium. Paper config `equity_usd`, sizing path (`hlbot/risk.py` interaction with `min_notional_usd`, `sz_decimals`, daily limit).
- **Impact:** At $10k the $11 min-notional floor, size rounding, and a $0.72-scale daily limit (≈3 stops live) could never trigger; the run could not reveal live's real problems.
- **Root cause:** `equity_usd` inherited the example default without scaling to the funded account.
- **Recommended remediation:** Chosen fix (delegated): restart paper state at **$25**, mirroring live's funded ~$24, same risk percentages as live. ~$100 was rejected: the $11 floor would still barely bind and the daily limit would stay 4× looser in absolute terms.
- **Acceptance criteria:** First sizing happens at live scale. **Passed**: 0.67 SOL ≈ $35.5 notional, $0.25 risk, entry fee ≈13% of per-trade risk — a live-only phenomenon now visible; first real close booked at −$0.12 net.
- **Residual risk:** Paper equity drifts from live's changing balance; refresh on restart.

## OPS-4 — LLM cost and confidence uninstrumented

- **Severity / affected components:** Medium. `hlbot/llm.py`, `hlbot/config.py`, `hlbot/engine.py`.
- **Impact:** A 5m loop makes ~288 API calls/day against a ~$9.35 balance with no per-call record; early confidences (0.62, 0.63, 0.64) sat barely above the 0.60 floor with no way to join confidence to outcomes.
- **Root cause:** `LlmClient` discarded the response's `usage`; the strategy logged prose only.
- **Recommended remediation:** Capture `last_usage` in the client; append one `llm_log.jsonl` record per real call (tokens, est USD from new `llm_price_in/out_usd_per_mtok`, proposed side, raw pre-gate confidence, error); cache hits not re-billed; totals in `status.json` (`llm_calls`, `llm_est_usd`); log-write failure never blocks trading.
- **Acceptance criteria:** 9 unit tests covering billing, caching, error records, parse-failure token accounting, and non-fatal log failure. **Passed**; real first record: `est_usd=0.000839, confidence=0.63`; measured ~$0.0008–0.0023/call → ≈$0.25–0.50/day.
- **Residual risk:** Estimates use configured reference prices, not billed invoices; per-process counters reset on restart (the jsonl is the durable ledger).

## OPS-5 — No review scorecard

- **Severity / affected components:** Medium. New `hlbot/review.py`, `hlbot/cli.py`.
- **Impact:** "Two days is just vibes": closed trades, wins/losses, gross vs fees vs funding, expectancy, profit factor and trade count had no aggregation tool.
- **Root cause:** State stored fills but nothing computed them; live net-PnL baseline is unknowable from config alone.
- **Recommended remediation:** `hlbot review` (+`--json`, `--start-equity`): FIFO-safe entry/close pairing (one-position invariant), equity bridge isolating funding/other residual, raw-confidence join per trade via `candle_ts`+side, bridge suppressed when fill history hits the 200-entry cap.
- **Acceptance criteria:** 10 unit/CLI tests; verified against real dirs — live run (6 trades, all net-negative after fees, −$0.018/trade) and paper run (closed trade with entry confidence 0.63). **Passed**.
- **Residual risk:** Expectancy is USD, not R (stop distance is not persisted per fill); live residual includes deposits/transfers.

## OPS-6 — Paper harness not reproducible from a fresh checkout

- **Severity / affected components:** Low-Medium. `deploy/`, `data/` (git-ignored), README.
- **Impact:** Notes cited commit 159814e, but the experiment's only config was git-ignored and no tracked template existed; a new checkout could not rebuild it.
- **Root cause:** Runner/plist/README landed in `b3f9191`/`910d9d9`, yet the ignored config had no tracked counterpart.
- **Recommended remediation:** Add `deploy/config.paper-llm-5m.example.toml` (blank webhook, no secrets) + `tests/test_cli.py::test_paper_llm_example_config_is_the_guard_tuple`; README documents the copy step. (Commit `3460768`.)
- **Acceptance criteria:** Pinned test keeps the example in the runner's guard tuple. **Passed**.
- **Residual risk:** The live paper config differs from the template by its webhook; drift possible.

## OPS-7 — Alert path never exercised end-to-end

- **Severity / affected components:** Medium. `hlbot/alert.py`, ntfy endpoint, heartbeat job.
- **Impact:** A live-scale guard trip might not page anyone — untested before any live restart.
- **Root cause:** The webhook was configured but never sent; heartbeat's separate exit-78 failure (out of scope) reduced trust in the alert chain.
- **Recommended remediation:** One test POST through `hlbot.alert.notify()` — the exact function guard trips call — using live's own config URL.
- **Acceptance criteria:** HTTP 2xx. **Passed** 2026-12-16 18:14 UTC (`delivered: True`); the 5m paper run now shares the topic so future trips rehearse at paper scale.
- **Residual risk:** Endpoint receipt ≠ subscriber receipt — the user must confirm the test message on-device. Heartbeat exit-78 remains unfixed, separate ops issue.

## OPS-8 — Funded testnet pass still missing

- **Severity / affected components:** Low (explicitly deferred). Deployment/keys.
- **Impact:** A key or permission change between now and a live restart is unverified against testnet.
- **Root cause:** Six mainnet fills exercised order/stop paths, so the testnet week was skipped; the user rated it low priority.
- **Recommended remediation:** None this batch; the procedure remains documented in the README.
- **Acceptance criteria (when done):** fresh-key funded testnet entry + stop-out. **Open**.
- **Residual risk:** Prior verification is mainnet-only, current key only.

## Validation results (operations batch, branch `fix/llm-signal-guards` @ 3460768)

All pytest runs use `/Users/ohmskiii/Builds/hlbot/.venv/bin/python -m pytest`;
trees are detached worktrees under /tmp.

| Run | Scope | Result |
|---|---|---|
| Baseline `main` (6cc035e) | full suite | **163 passed, 0 failed, 0 skipped** |
| Pre-session `b3f9191` | `tests/test_llm.py` (this batch's tests copied in) | **10 failed, 25 passed** — the 9 cost-instrumentation tests fail with `TypeError: Config… llm_price_*` / `AttributeError: last_usage` (one extra failure belongs to a concurrent venice test, not this batch) |
| Pre-session `b3f9191` | `tests/test_engine.py` | cost-wiring test **failed**; 30 passed |
| Pre-session `b3f9191` | `tests/test_review.py` | CLI tests **failed** (no `review` subcommand); note: `hlbot.review` was absent at b3f9191 (`git ls-tree`), so non-CLI "passes" were the editable-install finder serving current code — excluded as evidence |
| Ops targeted @3460768 | `tests/test_llm.py tests/test_review.py tests/test_cli.py` | **53 passed** |
| Ops targeted @3460768 | `tests/test_engine.py` | **31 passed** |
| MED re-validation @3460768 | `tests/test_api.py tests/test_engine.py tests/test_live_broker.py` | **80 passed** |
| Full suite @3460768 | `.venv/bin/python -m pytest` | **218 passed, 0 failed, 0 skipped, 0 blocked** |
| Working tree (+concurrent uncommitted venice change) | full suite | **220 passed** — concurrent work coexists without regressions |

Per-criterion live evidence: runner accepts the 5m config and rejects the 15m
tuple; `com.hlbot.paper-llm-5m` alive (PID 97674) and self-closed its first
trade; `hlbot review --config data/config.paper-llm-5m.toml --data-dir
data/paper-sol-llm-5m` renders the scorecard with the confidence join; ntfy
test POST returned 2xx.

## Outstanding work (out of scope)

- Paper/backtest liquidity, queue position, partial-fill, and void modeling.
- Verification against testnet or funded mainnet exchange fills (OPS-8, deferred by priority).
- Portfolio sampling granularity and unrecognized exchange ledger schemas.
- The Dec-18 scheduled review loop (`auto_jxwdqykhdne`) still names `data/paper-sol-llm-15m`; it is not editable from this desktop. Both experiment files carry SUPERSEDED pointers; the loop itself should be re-pointed to the 5m directory by its owner.
- Subscriber-side confirmation that the ntfy test alert actually reached a device (OPS-7).
- Heartbeat launchd job exit 78 remains an open separate ops issue.
- Out-of-scope discovery: concurrent **uncommitted** working-tree changes (venice request handling in `hlbot/llm.py`, +43 lines of tests, README/config-example edits) belong to another session; intentionally left unstaged and uncommitted by this batch.
- Local branch is 5 commits ahead of `origin/fix/llm-signal-guards`; no push was requested.

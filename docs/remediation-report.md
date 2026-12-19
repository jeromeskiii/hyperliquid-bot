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
- **Acceptance criteria (when done):** fresh-key funded testnet entry + stop-out.
  **Passed 2026-12-19** (see "Ops follow-up (2026-12-19)").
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

## Outstanding work (out of scope) — as of ops batch @3460768

- Paper/backtest liquidity, queue position, partial-fill, and void modeling.
- Verification against testnet or funded mainnet exchange fills (OPS-8, deferred by priority).
- Portfolio sampling granularity and unrecognized exchange ledger schemas.
- The Dec-18 scheduled review loop (`auto_jxwdqykhdne`) still names `data/paper-sol-llm-15m`; it is not editable from this desktop. Both experiment files carry SUPERSEDED pointers; the loop itself should be re-pointed to the 5m directory by its owner.
- Subscriber-side confirmation that the ntfy test alert actually reached a device (OPS-7).
- Heartbeat launchd job exit 78 remains an open separate ops issue.

---

# LLM bleed / bias / offline replay batch (2026-12-17)

Branch: `fix/llm-signal-guards`. Live halted (`hlbot halt`); paper/offline until
replay validates. No live strategy stop/TP/risk parameter changes.

## MED-4 — LLM called while entries cannot open

- **Severity:** Medium
- **Affected:** `hlbot/engine.py` (`step`, `_llm_skip_reason`), paper regime helper in `hlbot/strategy.py`
- **Impact:** Under KILL, daily-loss, cooldown, daily entry cap, or a regime that
  blocks every side, the flat loop still paid for a model proposal that could
  never become an entry — burning prepaid LLM balance with zero trading value.
- **Root cause:** `Engine.step` always called `strategy.evaluate` on a new closed
  candle when flat, and only consulted `blocked` after the proposal returned.
- **Recommended remediation:** Before evaluate, when flat, skip the LLM if
  entries are blocked, the daily entry cap is already reached, `paper_regime_block`
  says no side can pass the paper gates, or the daily spend cap is hit. Stops/TP
  and opposite-signal exits while in a position still run.
- **Acceptance criteria:** With a KILL file and a strategy that would otherwise
  open, `step` returns flat and `strategy.calls == 0`
  (`tests/test_engine.py::test_skips_strategy_when_flat_and_entries_blocked`).
  Regime pre-skip covered by `tests/test_regime_gates.py`.
- **Residual risk:** While a position is open, an opposite-signal evaluate can
  still bill a call (needed for reverse/exit). Spend-cap while in a position
  suppresses further LLM exits; exchange/paper stops remain the backstop.

## MED-5 — No soft daily LLM spend cap

- **Severity:** Medium
- **Affected:** `hlbot/config.py` (`llm_daily_spend_cap_usd`), `hlbot/llm.py`
  (`spend_blocked`, day-rolled `day_est_usd`)
- **Impact:** A 5m loop can spend ~$0.27/day of tokens on a $25 account (~37% of
  the daily loss limit) with no automatic stop once instrumentation existed.
- **Root cause:** Cost was logged (OPS-4) but never gated; `llm_price_*` alone
  cannot refuse a call.
- **Recommended remediation:** Add `llm_daily_spend_cap_usd` (0 disables). After
  each billed call, roll UTC-day estimated spend; further evaluates return
  `llm-spend-cap` without hitting the network. Engine also skips evaluate when
  flat and the cap is already reached.
- **Acceptance criteria:** After one call that exhausts a tiny cap, the next
  candle returns `llm-spend-cap` with no second prompt
  (`tests/test_llm.py::test_daily_spend_cap_blocks_further_calls`). Negative cap
  rejected by config validation.
- **Residual risk:** Cap uses configured reference prices, not provider invoices;
  undercounted usage (timeouts, missing `usage`) can delay the trip.

## MED-6 — Position-anchored prompt and decorative confidence floor

- **Severity:** Medium
- **Affected:** `hlbot/llm.py` (system/user prompt, cache key), `hlbot/engine.py`
  (`_interpret_action`, `_sync_strategy`)
- **Impact:** Prompting "holding long/short" made the model ratify the open
  side; the "confidence below 0.6 means guessing" line plus measured 0.61–0.68
  replies made `llm_min_confidence` decorative — the bot almost never stayed
  flat by choice.
- **Root cause:** User prompt included account state; system prompt anchored on
  0.6 and "stop-loss protects / prefer conviction"; cache keyed by
  `(candle_ts, position_side)` so a position change re-billed the same bar.
- **Recommended remediation:** Position-blind prompt; define confidence as
  estimated P(hit TP before stop); remove the 0.6 and stop-loss lines; cache by
  candle timestamp alone; engine maps proposed side → enter/hold/reverse/exit.
  Do not clear the cache on position sync.
- **Acceptance criteria:** Prompt/system tests assert no "holding", no "0.6", no
  "stop-loss", and the TP-before-stop definition
  (`test_prompt_uses_configured_emas_and_neutral_instructions`). Cache does not
  re-bill after a position_side change
  (`test_cache_key_is_candle_timestamp_alone`). Action matrix covered by
  `test_interpret_action_matrix`.
- **Residual risk:** The numeric floor may still need a later empirical raise or
  drop (MED-9 ladder); short-disabled still peeks at mirrored `position_side`
  without putting it in the prompt.

## MED-7 — Fee-only break-even math understated the required win rate

- **Severity:** Medium (operational / documentation)
- **Affected:** `docs/break-even.md`
- **Impact:** Operators using the fee-only table would target **34.7%** win rate
  at TP=2R when absolute-fee EV zero is **37.7%**, understating the hurdle by
  4.4 points versus fee-free 33.3%.
- **Root cause:** Table used `(1+f)/(1+TP+2f)` with `f=fee/R`, which double-counts
  fee on the win side.
- **Recommended remediation:** Publish `wr = (R + fee) / ((TP + 1)·R)` and the
  corrected 1R/1.5R/2R/3R row; fix the "fee tax adds only 1.4 points" claim;
  correct token share of the daily loss limit to 36.7% from measured $0.275/$0.75.
- **Acceptance criteria:** Doc states 2R fee-only break-even as **37.7%** and
  shows the absolute-fee formula (manual review of `docs/break-even.md`).
- **Residual risk:** Token-inclusive tables still depend on measured tokens/call
  and listed $/MTok; provider repricing moves the daily bill.

## MED-8 — No cached offline LLM replay for validation

- **Severity:** Medium
- **Affected:** `hlbot/llm_replay.py`, `hlbot/cli.py` (`llm-replay`),
  `tools/llm_experiment_ladder.py`, reply disk cache on `LlmStrategy`
- **Impact:** Edge and prompt changes could only be judged on live/paper loops
  that spend tokens every candle; reruns were not free; walk-forward OOS was
  absent.
- **Root cause:** `Backtester` accepted an injected strategy, but there was no
  disk-cached LLM path, fee+token net equity, multi-window split, or ladder.
- **Recommended remediation:** Persist raw replies by `candle_ts`; wrap
  Backtester windows; deduct fees (paper book) and estimated token cost; add
  non-overlapping windows + expanding-train walk-forward; CLI `hlbot llm-replay`
  and ladder script with `--max-candles` / `--steps` cost bounds.
- **Acceptance criteria:** Second identical replay reports `live_calls == 0` and
  positive `cache_hits` (`tests/test_llm_replay.py::test_replay_uses_disk_cache_on_rerun`).
  Split/walk-forward helpers covered in the same file.
- **Residual risk:** First pass still spends; cache is local and model/prompt
  specific; empirical floor helper needs joined win labels to keep a floor.

## MED-9 — Reasoning traces and stale reference prices

- **Severity:** Medium
- **Affected:** configs (`llm_extra_body`, `llm_price_*`), `docs/break-even.md`,
  example paper templates
- **Impact:** Reasoning billed as output tokens (~16× daily cost vs reasoning-off
  on measured models). Config prices that understate `/v1/models` make
  `llm_log.jsonl` `est_usd` fiction and delay MED-5's cap.
- **Root cause:** No default `reasoning.enabled=false` in operator templates;
  prices copied from guesses or stale list rows.
- **Recommended remediation:** Set `llm_extra_body = { reasoning = { enabled =
  false } }` on paper/example/live templates; refresh `llm_price_*` from MartLLM
  `/v1/models` `offers_now` (2026-12-17).
- **Acceptance criteria:** Example configs assert reasoning-off and updated
  prices (`tests/test_cli.py` paper 5m/1h template tests). Client merge covered
  by existing `test_extra_body_*`.
- **Residual risk:** Provider may ignore `reasoning` for some models; Venice
  host pricing still proxied via MartLLM list rows when Venice returns empty
  pricing.

## Validation results (LLM bleed batch)

```sh
.venv/bin/python -m pytest \
  tests/test_llm.py tests/test_llm_replay.py tests/test_engine.py \
  tests/test_paper_gates.py tests/test_regime_gates.py \
  tests/test_backtest.py tests/test_cli.py tests/test_config.py
.venv/bin/python -m pytest
```

| Finding | Verification | Result |
|---|---|---|
| MED-4 | `test_skips_strategy_when_flat_and_entries_blocked` | **pass** |
| MED-5 | `test_daily_spend_cap_blocks_further_calls` | **pass** |
| MED-6 | prompt + cache-key tests | **pass** |
| MED-7 | `docs/break-even.md` 37.7% formula | **pass** (doc review) |
| MED-8 | `test_replay_uses_disk_cache_on_rerun` | **pass** |
| MED-9 | paper template CLI tests | **pass** |

- Targeted modules above: **pass** (0 failed).
- Full suite: **296 passed / 0 failed / 0 skipped / 0 blocked**.
- Bounded offline ladder artifacts under `data/llm-experiment-ladder/` (gitignored):
  deepseek reasoning-off often **0 trades** after the unanchored prompt (confidence
  band ~0.48–0.58, all below 0.6); heretic/venice 1h showed sparse activity.

## Outstanding work (this batch)

- Longer cached ladder across 5m/15m/1h with joined confidence→outcome labels
  before changing `llm_min_confidence` or other strategy parameters.
- Empirical floor keep/drop once `hlbot review` joins are fed into
  `empirical_confidence_floor` with real `won` flags (placeholder run correctly
  said not-predictive).
- Live account still showed a stale open position in `status.json` after halt;
  confirm exchange-side stops while the loop is down.
- `tools/geometry_sweep.py` is a free EMA geometry probe — not an LLM edge claim.
- Prior OPS-8 testnet pass and heartbeat exit-78 remain open.

## Workspace cleanup (2026-12-17)

Removed ephemeral `/tmp/hlbot-*.log` validation logs after the PR checks went
green. **Kept** (gitignored under `data/`):

- `data/llm-replay-cache/` — raw model replies keyed by candle; makes ladder
  reruns free and supports future prompt comparisons.
- `data/llm-experiment-ladder/` — bounded ladder JSON reports + `summary.json`
  cited in the validation table above.

Tracked reproducibility tooling stays in-tree: `hlbot/llm_replay.py`,
`tools/llm_experiment_ladder.py`, `tools/geometry_sweep.py`, and the hermetic
tests under `tests/test_llm*.py` / `tests/test_regime_gates.py`.

---

# Analyzer production-readiness batch (2026-12-17)

Source: Production Readiness Review (Protocol v3.0) on branch
`feat/analyzer-hyperliquid` at `4784f76`. Scope: Medium-severity findings
(`GAP-001`, `GAP-002`, `GAP-004`, `GAP-006`, `GAP-007`). Low-severity and
previously documented runtime risks (`GAP-003`, `GAP-005`, `GAP-008`) are
tracked under Outstanding work / Remaining risks (with README validation/count
updates covered in documentation step 5).

## GAP-001 — Silent partial or empty data after 429/5xx retry exhaustion

- **Severity / affected components:** Medium. `hlbot/analyzer.py` (`hl_info`,
  `_fetch_paged_fills`, `load_fills`, `fetch_funding`, `fetch_account`,
  `fetch_candles`, `build_verdicts`, `render_report`, `run`).
- **Impact:** Under Hyperliquid rate limiting (HTTP 429) or transient 5xx
  outages, exhausting retries returns `None` instead of raising. Callers treat
  `None` as end-of-history: `_fetch_paged_fills` returns `(rows, truncated=False)`,
  silently omitting remaining fills or funding and producing understated reports
  without a truncation warning. On page-1 exhaustion, `run()` misreports the
  failure as "No fills returned" instead of an API failure, and failed
  funding/account/candle calls can poison local caches with incomplete data.
- **Root cause:** `hl_info()` falls through `return None` when every retry hits
  HTTP 429 or 5xx (no `RequestException` is raised, so `last` remains `None`).
  `_fetch_paged_fills()` treats `not js` as normal loop termination without
  marking truncation, and `fetch_funding`/`fetch_account`/`fetch_candles` write
  partial or empty results to cache even after an API failure.
- **Recommended remediation:**
  1. Track the last HTTP status in `hl_info()` and raise `RuntimeError` when all
     429/5xx retries are exhausted.
  2. In `_fetch_paged_fills()`, catch `(RuntimeError, requests.RequestException)`
     per page, log a clear incomplete-fetch warning, and return `(rows, True)`
     (and signal API error so `load_fills` does not poison the fills parquet
     cache with an error-truncated snapshot).
  3. In `run()`, if `fills.empty and truncated`, raise a `RuntimeError` stating
     that fill retrieval failed/rate-limited rather than claiming the wallet has
     no history.
  4. In `build_verdicts()` / `render_report()`, emit an explicit truncation
     warning when `summary["truncated"]` is `True`.
  5. Skip writing local caches in `fetch_funding()`, `fetch_account()`, and
     `fetch_candles()` when an API call fails so transient outages do not stick.
- **Acceptance criteria:**
  - `hl_info()` raises `RuntimeError` after exhausting 429/5xx retries.
  - Mid-pagination 429 exhaustion in `_fetch_paged_fills()` / `load_fills()`
    returns `truncated=True`, logs a warning, does not cache the errored partial
    snapshot, and `render_report()` / `build_verdicts()` surfaces a truncation
    warning.
  - First-page 429 exhaustion causes `run()` / CLI `hlbot analyze` to fail with
    a non-zero exit and an API-failure error message.
  - `fetch_funding()` on 429 exhaustion does not overwrite/poison cache with
    empty data.
- **Residual risk:** Hyperliquid public info endpoints remain subject to
  upstream rate limits; if funding or candles fail while fills succeed, the
  report still renders best-effort without those auxiliary datasets (logged to
  stderr and uncached so the next run retries).

## GAP-002 — Corrupt parquet caches abort the analyzer

- **Severity / affected components:** Medium. `hlbot/analyzer.py` (`load_fills`,
  `fetch_btc_daily_rv`, `fetch_funding`, `fetch_candles`).
- **Impact:** A truncated, half-written, or corrupted parquet file under
  `data/analyzer-hyperliquid/` crashes `load_fills()` or `fetch_btc_daily_rv()`
  with an unhandled `pyarrow.lib.ArrowInvalid` (or `OSError`/`KeyError`),
  blocking analysis until the user manually locates and deletes cache files or
  knows to pass `--refresh`.
- **Root cause:** `load_fills()` (line 187) and `fetch_btc_daily_rv()` (line
  408) call `pd.read_parquet(cache)` without exception handling, and parquet
  writes overwrite the target path directly rather than atomically via a temp
  file. `fetch_funding()` and `fetch_candles()` swallow read errors silently
  without unlinking corrupt files or logging recovery.
- **Recommended remediation:**
  1. Wrap `pd.read_parquet(cache)` (and required column validation) in
     `load_fills()`, `fetch_btc_daily_rv()`, `fetch_funding()`, and
     `fetch_candles()` in `try ... except Exception`, log the corrupt cache file,
     unlink it (plus any `.truncated` sidecar for fills), and fall through to
     refetch.
  2. Write parquet caches atomically via a sibling `.tmp` file replaced onto the
     target path so interrupted runs do not leave partial parquet files.
- **Acceptance criteria:**
  - Corrupt bytes in fills, funding, candles, and `btc_rv` parquet caches each
    recover automatically without crashing, log a recovery notice, remove the
    corrupt file, and refetch fresh data.
  - `--refresh` continues to bypass existing caches cleanly.
- **Residual risk:** If the upstream API is simultaneously unreachable while a
  corrupt cache is unlinked, recovery fails with the API error rather than
  serving stale data; disk-full or permission errors during cache write are
  non-fatal for auxiliary caches and still surface on fills cache failure.

## GAP-004 — CI and documented dev install skip functional analyzer tests

- **Severity / affected components:** Medium (G7 testing gate blocker).
  `.github/workflows/ci.yml`, `README.md`, `tests/test_analyzer.py`.
- **Impact:** CI installs `pip install -e '.[dev]'`, omitting the optional
  `[analyzer]` extra. Every functional test in `tests/test_analyzer.py` uses
  `pytest.importorskip(...)`, so CI skips analyzer coverage silently and can
  merge broken analyzer changes while reporting green.
- **Root cause:** `.github/workflows/ci.yml` and the `README.md` install snippet
  were not updated when `[analyzer]` was added as an optional extra in
  `pyproject.toml`.
- **Recommended remediation:**
  1. Update `.github/workflows/ci.yml` to install `pip install -e '.[dev,analyzer]'`
     so CI executes all analyzer tests with 0 skipped while keeping `pip install -e .`
     lightweight (preserving the G2 optional-dependency boundary).
  2. Update `README.md` install and test instructions to specify
     `pip install -e '.[dev,analyzer]'` for running the full test suite (noting
     `pip install -e .` for core trading only).
  3. Add a regression test in `tests/test_analyzer.py` asserting that
     `.github/workflows/ci.yml` installs the `analyzer` extra.
- **Acceptance criteria:**
  - `.github/workflows/ci.yml` installs `.[dev,analyzer]`.
  - Regression test fails before the CI change and passes after.
  - Full test suite runs with **0 skipped** under the documented dev+analyzer
    install.
- **Residual risk:** Core-only installs (`pip install -e .`) still skip
  analyzer tests if someone runs pytest without `[analyzer]`; optional-import
  isolation for `hlbot.cli` is verified by a dedicated unit test that simulates
  missing analyzer deps.

## GAP-006 — Thin automated test coverage for `hlbot/analyzer.py`

- **Severity / affected components:** Medium. `tests/test_analyzer.py` covering
  `hlbot/analyzer.py` (1,656 lines) and `hlbot/cli.py` (`cmd_analyze`).
- **Impact:** With only 3 tests (CLI flag parsing, one 2-fill episode, and
  empty-fills error), regressions in pagination, HTTP retry/error handling,
  funding/account/portfolio parsing, episode flips/resyncs, skill/regime/entry-
  timing math, chart/report generation, corrupt-cache recovery, or CLI error
  handling would ship undetected.
- **Root cause:** Initial analyzer integration ported the standalone script with
  minimal smoke tests.
- **Recommended remediation:** Expand `tests/test_analyzer.py` with hermetic,
  mocked-HTTP offline tests covering:
  - `hl_info` 429/5xx retry-then-succeed and retry exhaustion (`GAP-001`).
  - `_fetch_paged_fills` multi-page boundary, TWAP nested unpacking, `tid`
    deduping, and mid-pagination 429 truncation.
  - `load_fills` regular+TWAP merge, `max_trades` cap, and corrupt-cache
    recovery across fills, funding, candles, and `btc_rv` (`GAP-002`).
  - `fetch_funding`, `fetch_account`, `parse_portfolio`, and `parse_live`.
  - `reconstruct_episodes` flips (`Long > Short`), preexisting inferred entries,
    and open positions.
  - `analyze_skill`, `build_daily`, `analyze_regime` (including BTC RV terciles
    and correlation), and `entry_timing` (candle lookback alignment).
  - Full offline `analyzer.run()` generating `report.md`, `metrics.json`, and
    `charts.png`, including truncation warning verification.
  - `cmd_analyze` / `analyzer.main` CLI failure paths (invalid wallet, missing
    wallet, API failure exit 1, missing optional deps error message).
- **Acceptance criteria:** All new offline tests pass with mocked HTTP and zero
  network access, exercising each listed path in `hlbot/analyzer.py` and
  `hlbot/cli.py`.
- **Residual risk:** Mocked HTTP validates logic and error contracts against
  expected Hyperliquid/Binance.US schemas; upstream API schema drift still
  requires periodic live smoke checks.

## GAP-007 — Target deployment, testnet, and rollback validation externally blocked

- **Severity / affected components:** Medium (G10 deployment/rollback gate —
  **BLOCKED externally**). Operational environment: live `data/live3/KILL`,
  funded testnet wallet (`OPS-8`), `deploy/` launchd jobs, heartbeat plist.
- **Impact:** Live deployment and rollback on the final commit have not been
  exercised end-to-end against Hyperliquid testnet, no `com.hlbot` launchd jobs
  are loaded, and the heartbeat launchd plist is not installed.
- **Root cause:** External operational prerequisite (requires funded testnet
  credentials, live launchd host control, and operator sign-off to unhalt or
  install jobs); cannot be automated safely in a hermetic code remediation pass.
- **Recommended remediation:** Out of scope for code-only remediation. Before
  removing `data/live3/KILL`, operator must run one funded testnet entry +
  stop-out pass on the release SHA, execute and log a rollback drill, and load
  the heartbeat launchd job.
- **Acceptance criteria:** Recorded G10 evidence on the release SHA (funded
  testnet entry/stop-out, rollback drill, loaded heartbeat job). **Blocked
  externally.**
- **Residual risk:** Until G10 is completed, production deployment remains
  unvalidated; live trading stays safely halted (`KILL`) and flat.

## Validation results (Analyzer production-readiness batch)

Branch: `feat/analyzer-hyperliquid` (base `4784f76`).

Commands executed:

```sh
.venv/bin/python -m pytest -o addopts="" -v tests/test_analyzer.py
.venv/bin/python -m pytest tests/test_analyzer.py tests/test_cli.py
.venv/bin/python -m pytest
.venv/bin/python -m compileall -q hlbot
```

- **Pre-fix red check** (`tests/test_analyzer.py` before code/CI edits):
  **10 failed, 10 passed** — all GAP-001 (6), GAP-002 (3), and GAP-004 (1)
  regression tests failed as expected before the fix.
- **Post-fix targeted (`tests/test_analyzer.py`)**: **20 passed / 0 failed /
  0 skipped / 0 blocked** (1.11s).
- **Post-fix targeted (`tests/test_analyzer.py tests/test_cli.py`)**:
  **31 passed / 0 failed / 0 skipped / 0 blocked** (1.86s).
- **Post-fix full suite (`.venv/bin/python -m pytest`)**: **316 passed /
  0 failed / 0 skipped / 0 blocked** (2.97s; +17 tests over 299 baseline on
  `4784f76`, 0 regressions).
- **Bytecode compile (`compileall -q hlbot`)**: exit 0.

| Finding | Verification | Result |
|---|---|---|
| GAP-001 | `test_hl_info_raises_after_429_exhaustion`, `test_fetch_paged_fills_marks_truncated_on_mid_pagination_429`, `test_load_fills_skips_cache_on_api_error_truncation`, `test_run_first_page_429_raises_api_error_not_no_fills`, `test_verdicts_and_report_surface_truncation_warning`, `test_fetch_funding_429_exhaustion_does_not_poison_cache` | **PASS** (all acceptance criteria met) |
| GAP-002 | `test_load_fills_recovers_from_corrupt_parquet_cache`, `test_fetch_btc_daily_rv_recovers_from_corrupt_parquet_cache`, `test_fetch_funding_and_candles_recover_from_corrupt_parquet_cache` | **PASS** (all acceptance criteria met) |
| GAP-004 | `test_ci_workflow_installs_analyzer_extra` + full suite 0 skipped | **PASS** (all acceptance criteria met) |
| GAP-006 | `test_hl_info_retries_on_429_and_5xx_then_succeeds`, `test_load_fills_pagination_twap_merge_dedupe_and_max_trades_cap`, `test_account_and_portfolio_parsing`, `test_reconstruct_episodes_flip_inferred_and_open`, `test_skill_regime_and_entry_timing_math`, `test_run_end_to_end_offline_generates_report_metrics_and_chart`, `test_cli_analyze_error_paths_and_missing_deps` | **PASS** (all acceptance criteria met) |
| GAP-007 | Funded testnet pass (`OPS-8`), rollback drill, heartbeat launchd job | **DONE 2026-12-19** (see Ops follow-up) |

## Outstanding work (out of scope)

- **GAP-003 (Low):** `get_json()` in `hlbot/analyzer.py` (Binance.US klines
  path) still raises `TypeError: exceptions must derive from BaseException` if
  all 429/5xx retries are exhausted with no `RequestException`. Low-severity;
  currently caught and logged by `fetch_btc_daily_rv()`.
- **GAP-007 / OPS-8 (Medium, externally blocked):** Funded testnet entry and
  stop-out validation on the final SHA, documented rollback drill, and loading
  `com.hlbot` / heartbeat launchd jobs before unhalting live (`data/live3/KILL`).
- **GAP-008 (High, documented runtime risk):** Stale `certifi` CA bundle path
  after moving a checkout under a running process; mitigated while live is
  halted, follow-up is exiting non-zero on missing CA bundle so `KeepAlive`
  restarts the interpreter.
- **Analyzer HTTP stack deduplication:** `hlbot/analyzer.py` uses `requests`
  separately from `hlbot/api.py` (`httpx` `InfoClient`) to preserve the optional
  dependency boundary; left unrefactored as out of scope.

## Workspace cleanup & CI confirmation (analyzer batch, 2026-12-17)

- **GitHub Actions CI (PR #13 on `be677da`):**
  - `test (3.11)`: **316 passed** in 3.58s (0 failed, 0 skipped), `compileall` exit 0.
  - `test (3.13)`: **316 passed** in 5.39s (0 failed, 0 skipped), `compileall` exit 0.
- **Removed:** disposable `/tmp/hlbot-*` review artifacts (`/tmp/hlbot-analyze-time.out`,
  `/tmp/hlbot-clean`, `/tmp/hlbot-clean-venv`, `/tmp/hlbot-clean2`,
  `/tmp/hlbot-review-paper`, `/tmp/hlbot-review-reports`,
  `/tmp/hlbot-review-reports2`, `/tmp/hlbot-watch-review`).
- **Kept (gitignored):** `data/analyzer-hyperliquid/` (wallet caches),
  `data/llm-replay-cache/` and `data/llm-experiment-ladder/` (replay
  reproducibility), `data/live3/KILL` (active live halt guard), `reports/`,
  `config.toml`, `keys/`, and `.venv/`.

## Cost & churn remediation (live-readiness batch, 2026-12-17)

Evidence driving this batch: EMA backtests PF 0.56-0.92 at every tested
cadence; paper 5m at live scale 19 trades, PF 0.89, expectancy -$0.018; the
LLM confidence floor never fired on 235 proposals (band 0.61-0.72) and tested
not predictive; deepseek tokens burned ~$0.28/day (~1.1R/day at $25, 8x the
round-trip fee); opposite-signal exits were 4 losers of 5; a stale certifi path
failed 47% of calls while the loop kept trading blind for 85 minutes.

Implemented (1-4 of the agreed plan):

- **Token bleed:** live config and the new forward paper config use
  `venice-uncensored-1-2` with reasoning off (~$0.00026/call measured, was
  ~$0.00096); `llm_daily_spend_cap_usd = 0.05` retained.
- **Blind trading is fatal:** a stale certifi bundle now raises
  `LlmUnavailable`, escapes `LlmStrategy.evaluate` uncached, and exits
  non-zero so launchd `KeepAlive` restarts the interpreter. `GAP-008` closed
  for supervised runs.
- **Selectivity is deterministic:** `llm_min_confidence` accepts 0 (floor
  disabled; the recommended setting). The ADX+EMA+breakout entry gate now runs
  in live mode too (it only reads closed candles): `paper_regime_block` gates
  before the call is paid for, `paper_entry_gate` judges the chosen side.
  `daily_new_entry_limit` and `paper_trailing_atr` remain paper-only.
- **Fee tax:** cadence moved 5m -> 15m (one third the decisions, wider stops;
  round-trip fee share of R drops from ~13.4%); maker/limit entries are the
  deliberate deferred option (needs fill-probability modeling to avoid paper
  optimism).
- **Churn:** `reverse_exit` defaults to false: while a position is held the
  engine never asks the model (no token spend, no fee-paying opposite-signal
  exit); exits belong to the exchange-side stop/take-profit. `Backtester`
  mirrors this so replay evidence matches the engine.
- **Forward gate:** `deploy/config.paper-llm-15m.example.toml` +
  `run-paper-llm-15m.sh` + `com.hlbot.paper-llm-15m.plist.template`; loaded
  into `data/paper-sol-llm-15m-gated/`. Live stays `KILL`ed until 100-200
  forward trades print PF > 1.3, positive expectancy, max DD < 10% net of
  fees and tokens, then a funded testnet pass (`OPS-8`) on the release SHA.

Validation for the rebased code commit `13cd32d` (LOCAL, mocked/fake
integrations; no testnet or funded-mainnet run):

```sh
.venv/bin/python -m pytest tests/test_llm.py tests/test_llm_replay.py tests/test_engine.py tests/test_backtest.py tests/test_regime_gates.py tests/test_paper_gates.py -q
.venv/bin/python -m pytest -q
git diff origin/main...HEAD --check
```

- Targeted: **157 passed / 0 failed**
- Full suite: **326 passed / 0 failed**
- Diff check: exit 0
- GitHub Actions on PR #15, code commit `13cd32d`: `test (3.11)` pass,
  `test (3.13)` pass ([run 50470251490](https://github.com/jeromeskiii/hyperliquid-bot/actions/runs/50470251490)).

New coverage includes `LlmUnavailable` escape/no-cache, the regime gate on
non-paper brokers, no LLM call while held and no reverse by default in engine
and backtest, live-mode gate validation, and confidence floor range including 0.

Not done from the plan: (5) long-bias audit, (6) is the forward gate above;
maker entries deferred as stated.

---

# Replay-cache key follow-up (2026-12-19)

Source: code review after the gated LLM replay. Scope: Medium finding **M1**.
MED-8 above is left as written; at that time replies were stored by
`candle_ts` only.

## M1 — Replay cache key ignores coin and prompt

- **Severity:** Medium
- **Affected:** `hlbot/llm.py` (`LlmStrategy` disk reply cache),
  `hlbot/llm_replay.py`, `hlbot llm-replay`, `tools/llm_experiment_ladder.py`
- **Impact:** A later replay of another coin, or of the same coin after a
  prompt-changing config edit, could reuse the wrong cached reply for a shared
  candle timestamp. Results could look trustworthy and cost nothing while being
  wrong. Live trading is unaffected: `reply_cache_path` is set only by the
  replay tool.
- **Root cause:** The cache file was named `{model}-{interval}.jsonl` and
  lookups matched `candle_ts` alone. Coin, interval, model and prompt were not
  part of the row key. Candle timestamps sit on a global grid, so they collide
  across coins.
- **Recommended remediation:** Key each cached reply by `candle_ts` plus a
  SHA-256 of coin, interval, model and the exact user prompt. Ignore legacy
  rows that have no key. Add tests that a different coin or prompt misses, that
  an identical rerun still hits, and that unkeyed rows are not reused.
- **Acceptance criteria:** `tests/test_llm.py` covers same-prompt hit, coin
  miss, prompt-config miss, and legacy miss.
  `tests/test_llm_replay.py` covers BTC-after-SOL and a changed
  `take_profit_r`/`stop_atr` replay in one cache dir.
- **Residual risk:** First pass still spends. Old local cache files under
  `data/llm-replay-cache*` have no key field, so the next replay of those
  windows pays again. Temperature and other request fields that are not in the
  prompt are not part of the key.

## Validation results (M1, branch `fix/replay-cache-key`)

Commands executed after rebasing the branch onto `origin/main` (`8568a9d`):

```sh
.venv/bin/python -m pytest tests/test_llm.py tests/test_llm_replay.py
.venv/bin/python -m pytest
.venv/bin/python -m compileall -q hlbot
```

- Targeted: **69 passed / 0 failed**
- Full suite: **322 passed / 0 failed**
- compileall: exit 0
- GitHub Actions on PR #14 (`673217b`): `test (3.11)` pass, `test (3.13)` pass

The earlier ADX-only replay (zero trades, cached replies) is unchanged by this
record. Those replies were keyed only by timestamp; this document does not
restate or revise that experiment's numbers.

## Outstanding work

- No open code deferrals. M2 is fixed below; remaining operational items
  are tracked in "Ops follow-up (2026-12-19)".

## Workspace cleanup (M1, 2026-12-19)

- **Removed:** temporary PR body `/tmp/hlbot-m1-pr-body.md` and the throwaway
  cherry-pick branch `tmp-m1-pr-check`.
- **Kept:** `data/llm-replay-cache/`, `data/llm-replay-cache-gated/`,
  `data/llm-experiment-adx-only/`, and the earlier ladder/replay artifacts.
  Those files are experiment evidence. The gated cache rows are now stale
  under the new key and are retained as history, not as reusable replies.

## M2 (paper trailing-stop ATR parity, 2026-12-19)

- **Cause:** `Engine._trail_atrs` called `atr(candles, period)` on each
  fetched window, re-seeding Wilder ATR from wherever that window started.
  A bar's trail ATR therefore changed as the window slid, and did not match
  the `Backtester`, which seeds once over its continuous history.
- **Fix:** `hlbot/indicators.py` gains a streaming `WilderAtr` (same seed and
  smoothing rule as `atr()`, value-for-value equal on one series). The engine
  advances it on every closed bar, flat or held, and persists it to
  `data/<run>/trail_atr.json`, so a restart resumes instead of re-seeding.
  Config still gates the feature (`paper_trailing_atr > 0`); paper only.
- **Tests:** two new tests in `tests/test_regime_gates.py` fail on the old
  code and pass now. One ratchets a held paper position bar by bar and
  asserts the stop equals `max(previous, close - k * atr(full_series, period)[j])`;
  the other restarts the engine mid-position and asserts the same.
- **Effect on running experiments:** none. `data/config.paper-llm-15m-gated.toml`
  does not set `paper_trailing_atr`, so the 15m forward gate is unchanged.
- **Validation:** `.venv/bin/python -m pytest` -> 328 passed / 0 failed;
  `.venv/bin/python -m compileall -q hlbot` -> exit 0.

## Ops follow-up (2026-12-19)

Run after M2 landed (`774d6cb`).

- **Scheduled review loop (done).** The Dec-18 loop (`auto_jxwdqykhdne`) is no
  longer present in any project, so it was recreated as
  `auto_t0rwyhs7g74` ("Gated 15m paper review (daily)", local, 09:00
  America/Los_Angeles, `uncensored/deepseek-v4-1-flash-1214-uncensored`). It
  reviews `data/paper-sol-llm-15m-gated/` with
  `hlbot review --config data/config.paper-llm-15m-gated.toml` and checks the
  `com.hlbot.paper-llm-15m` launchd job; it does not change config or `KILL`.
  First run: next 09:00 local.
- **Heartbeat launchd job (done).** `~/Library/LaunchAgents/com.hlbot.heartbeat.plist`
  installed from `deploy/com.hlbot.heartbeat.plist.template` (direct venv
  interpreter, `hlbot.cli heartbeat --data-dir data/live3`, logs to
  `~/Library/Logs/hlbot/`),
  bootstrapped and enabled. `launchctl kickstart` ran it: `runs = 2`, last exit
  code **0**, log `ok: status 5s old`. The old exit 78 does not reproduce with
  the template's direct-interpreter invocation.
- **Rollback drill (done, read-only).** Previous release `b57aa8c` run from a
  detached worktree: `doctor --live` reached mainnet, key loaded, signing
  accepted for the unified account (`0x714f7FB06D3FC4a3C1f1e624D48B042DfeAD1a95`),
  37.65 spot USDC collateral, no positions, no open orders. Nothing was sent to
  the exchange; `data/live3/KILL` stayed. Procedure documented in `README.md`
  under "Rollback".
- **OPS-8 funded testnet pass (done).** Funded `0x1B95330Cd6F77ad5DC460714bc9C8FfADB555005`
  (`keys/testnet.key`): the Hyperliquid testnet faucet pays the connected
  wallet, so 20 mock USDC were sent from the funded `0x714f...1a95` account via
  the testnet app (MetaMask signed) and 19 moved spot -> perp with
  `hlbot transfer`. Funding history before the send: that account had 0.0 perp
  equity and 0 spot USDC. Pass on release `f03aad2` with a drill-only config
  (`data/config.testnet-drill.toml`, gitignored: 1m, EMA 2/3, no trend filter,
  `stop_atr=0.05`, `take_profit_r=0`, `max_spread_bps=50` because testnet BTC
  spread was ~7bps) so entry and stop-out happened in minutes instead of
  waiting for a 15m EMA 12/48 cross:
  - `2026-12-19T15:41:06Z` opened long 0.00061 BTC @ 46667.00, stop 46664.96
    (reason `ema-cross-up`), entry fee 0.0128.
  - `2026-12-19T15:41:13Z` exchange stop-out filled @ 46625.00, reason `stop`,
    pnl -0.0384, fee 0.0128; engine saw `exchange-close`, equity 18.95.
  - After: `doctor --live` shows no positions, 0 open orders, 18.95 perp equity
    (1.00 USDC left on spot).
  - `data/testnet/` keeps the state. The drill verifies the key, order, stop
    trigger and accounting path on testnet; it is not a strategy result.
- **No formal review / no branch protection.** Private free plan returns 403 for
  protection and ruleset APIs; approvals remain a manual gate.


# Remediation report — Medium findings

Branch: `remediate/medium-findings-med1-med3`  
Scope: the three Medium items under README “Remaining risks / known limitations”.

---

## MED-1 — Paper funding uses spot rate on historical replay

**Severity:** Medium  
**Affected:** `hlbot/engine.py` (paper path in `Engine.step`), related honesty of `PaperBroker.check_candle` funding

**Impact:** After downtime, paper replays every unseen closed candle and applies *today’s* `info.funding()` rate to each of them. A strategy that looks fine under calm current funding can understate (or overstate) costs that actually occurred during a funding spike while the bot was offline. That diverges from live equity and from historical backtests.

**Root cause:** `Engine.step` computed one prorated spot hourly rate and reused it for every candle in `unseen`, including bars hours or days old.

**Recommended remediation:** For paper replay of `unseen` bars, load `fundingHistory` for the replay window and charge each bar its contemporaneous rate (same prorating as backtests). Fall back to spot only when history is unavailable. Keep spot funding for the normal single-bar “fresh” poll.

**Acceptance criteria:**
- Unit test: replaying two unseen bars with distinct historical rates applies those rates (not a single spot rate) to equity.
- Unit test: when `fundingHistory` fails, paper still applies spot without raising.
- Paper single-bar path unchanged when `unseen` is only the latest closed candle.

**Residual risk:** Voiding, partial fills, and liquidity remain unmodeled. Live funding is still exchange-native (not simulated).

---

## MED-2 — Exchange day-open baseline ignores deposits/withdrawals

**Severity:** Medium  
**Affected:** `hlbot/broker.py` (`LiveBroker.guard_baseline`), `hlbot/api.py` (ledger read)

**Impact:** `portfolio` `"day"` `accountValueHistory` mixes trading PnL with capital movements. A mid-day deposit can reset apparent day loss below the limit and allow new entries after a real drawdown; a withdrawal can trip the guard spuriously.

**Root cause:** `guard_baseline` took the last pre-midnight (or first post-midnight) portfolio sample as `day_open` with no adjustment for non-funding ledger flows after that sample.

**Recommended remediation:** Fetch `userNonFundingLedgerUpdates` from midnight and adjust `day_open` by net USDC inflows/outflows that change clearinghouse account value (deposits, withdrawals, account-class / internal transfers, USDC sends). Preserve existing behavior when the ledger call fails (fail open to prior baseline, do not invent zeros that block forever).

**Acceptance criteria:**
- Unit test: deposit after midnight raises adjusted `day_open` by the deposit amount.
- Unit test: withdrawal lowers adjusted `day_open`.
- Unit test: ledger API failure still returns the unadjusted portfolio baseline (or `None` if portfolio missing).

**Residual risk:** Hourly portfolio samples still miss intra-hour price moves before midnight. Exotic ledger types not mapped remain unadjusted. Exact midnight snapshots are still unavailable from the public info API.

---

## MED-3 — Recovered stop size and closing side not validated

**Severity:** Medium  
**Affected:** `hlbot/broker.py` (`LiveBroker.recover_triggers`), engine adoption path that trusts `stop_oid`

**Impact:** After restart, a reduce-only trigger whose size is smaller than the position (or whose side does not close the position) can be treated as a full protective stop. The bot then continues trading while a gap can leave residual size unprotected.

**Root cause:** `recover_triggers` classified triggers only by `triggerPx` vs entry; it ignored order size and closing side.

**Recommended remediation:** Accept a stop/TP only when (1) price side matches the position, (2) closing side is correct (sell for long, buy for short when the field is present), and (3) order size covers the position within size-decimal tolerance. If no qualifying stop remains, return 0 found so existing engine halt (`no verified exchange protective stop`) fires.

**Acceptance criteria:**
- Unit test: stop with `sz` half the position is not adopted; `stop_oid` stays unset / found excludes it.
- Unit test: stop with wrong `isBuy` for a long is rejected.
- Unit test: full-size correct-side stop still recovers as before.

**Residual risk:** Orders missing both size and side fields still rely on price classification alone (logged/skipped only when size is present and insufficient). Multiple duplicate stops are still last-writer-wins.

---

## Outstanding work (out of scope)

- Voiding / partial fills / liquidity modeling.
- Paginated fill history for arbitrary manual closes (High finding).
- Testnet exchange-fill validation scenarios (High finding).
- Forced process reload after deploy (Critical finding).

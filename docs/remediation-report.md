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

## Outstanding work (out of scope)

- Paper/backtest liquidity, queue position, partial-fill, and void modeling.
- Verification against testnet or funded mainnet exchange fills.
- Portfolio sampling granularity and unrecognized exchange ledger schemas.

# Offline backtest integrity investigation

## Scope and plan

Evaluate the next move in user-supplied record
`nid-programming-trading-backtest-data-integrity`, revision 1 (2026-12-22).
This is a local engineering experiment, not adoption of the record's hypothesis
or evidence of profitable trading. The supplied book excerpt was not independently
reviewed in this investigation.

Use synthetic 15-minute bars and a deterministic injected strategy, with no
network, exchange keys, paid models, or runtime state. Bar `ts` is its open time;
its OHLC becomes available at `ts + 900_000`. Enter on the following bar's open.
The single-position fixture risks $50 over a $20 stop distance, hence size 2.5.

1. Check prefix visibility and next-open execution; change future prices as a
   negative control for prefix stability.
2. Put a future-dated candle inside an earlier prefix and observe whether the
   current runner rejects it.
3. Compare zero costs with isolated fees, slippage, and hourly funding. Check
   each equity change against hand arithmetic, then use a small price gain to
   show the consequence of omitted costs.
4. Record observations and unresolved boundaries here. Run the new test file
   and the existing backtest, broker, and replay tests.

Changes are limited to tests and research/context documentation in `hlbot`.
Stop before changes to production behavior, configuration contracts, or new
dependencies. Rollback consists of removing the added files.

## Findings

| Check | Observed result |
| --- | --- |
| Ordered prefix visibility | Strategy receives exactly `candles[:j+1]`; changing bar 36 leaves all earlier strategy inputs identical. This probes the runner boundary, not every indicator or injected strategy. |
| Execution timing | Both long and short signals at bar 33 close execute at bar 34 open ($101), rather than bar 33 close ($100). |
| Future-dated contamination | Moving bar 10's timestamp to bar 100 leaves it inside earlier prefixes. The direct runner accepts it and the probe observes an input whose close time exceeds the decision time. |
| Isolated fees | A flat round trip at 10 bps per fill costs $0.50 on size 2.5. |
| Isolated slippage | A flat round trip at 20 bps per fill loses $1.00 on size 2.5. |
| Combined fees and slippage | The same flat trade loses $1.50. |
| Funding | At 8 bps/hour, three processed 15-minute holding bars deduct $0.15. The final held bar is skipped on the nontrailing path; four bars would cost $0.20 under this same per-bar model. |
| Omitted costs | Zero costs produce ending equity $10,000.25 with no Python warning. Including only 10 bps fees produces $9,999.74975. The same single trade changes from a gain to a loss. |

Commands executed on Python 3.14.4:

```text
.venv/bin/python -m pytest tests/test_backtest_integrity.py -rx
9 passed, 1 xfailed in 0.05s

.venv/bin/python -m pytest tests/test_backtest_integrity.py tests/test_backtest.py tests/test_broker_state.py tests/test_llm_replay.py -rx
60 passed, 1 xfailed in 0.28s
```

Pre-PR review retained the measurements above and tightened monetary assertions
to `rel=0, abs=1e-8`. The expected failure now accepts only `AssertionError`, so
an unrelated runtime exception fails the test. Local validation during PR
preparation on Python 3.14.4:

```text
.venv/bin/python -m pytest -rx
367 passed, 1 xfailed in 16.22s (before the assertion tightening)

.venv/bin/python -m pytest tests/test_backtest_integrity.py tests/test_backtest.py tests/test_broker_state.py tests/test_llm_replay.py -rx
60 passed, 1 xfailed in 0.23s (after the assertion tightening)

.venv/bin/python -m compileall -q hlbot
exit 0
```

The strict expected failure is
`test_funding_should_cover_final_held_bar`: it asserts the desired four-bar
charge. It represents an unresolved accounting gap. An unexpected pass fails
the suite so the marker must be revisited when fixed. Passing gap probes for
future timestamps and zero costs document current acceptance; they do not
certify that acceptance as safe. Replace those observations with rejection or
disclosure assertions if a validation policy is implemented.

The bounded result supports investigating explicit chronology and cost
disclosures. It does not measure a candidate validator's benefit: no production
validator was introduced, no baseline/candidate adoption comparison was run,
and no independent repetitions were performed. Keep the supplied record's
`investigate` posture. Follow-up work should define timestamp/publication-time
contracts, deliberate zero-cost disclosures, and consistent final-bar funding
before implementing changes. Hourly settlement modeling remains a separate
question from the present uniform per-bar approximation.

## Limits and follow-up

The direct Python runner consumes caller-supplied candle order. The normal
`InfoClient.candles` fetch path sorts bars; it does not establish vendor revision
or publication times. `Candle` stores open time, with no independent
`available_at` or data-vintage field. Prefix slicing alone cannot prove that
historical revisions or externally precomputed signals were available then.

Fees and slippage have nonzero config defaults, while hourly funding defaults
to zero. A valid zero-cost control is distinct from a realistic estimate; the
runner cannot infer the user's intent from zero values.

The existing replay tests cover chronological train/test split boundaries.
This investigation does not evaluate strategy selection over repeated held-out
periods, model training contamination, historical instrument universes or
delisted instruments. Single-coin synthetic bars cannot establish absence of
overfitting or survivorship bias. The supplied benefit claim remains unassessed
outside these bounded cases.

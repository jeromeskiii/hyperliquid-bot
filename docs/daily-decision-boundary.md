# Offline daily decision boundary

## Scope and plan

Investigate user-supplied record `nid-trading-end-of-day-decision-boundaries`,
revision 1 (2026-12-22). The source is *Advanced End of Day Trading* by
J.R. Calcaterra, supplied locators 313-317 and 333-339. Those passages were not
independently inspected here; their promotional outcomes are not adopted.

Owner: `hlbot` research, outside the trading runtime. Add one pure offline
labeler, synthetic cases, tests, and reviewer evidence. Validate boundary
instants, withheld-price invariance, publication delays, missing inputs,
equivalent time-zone representations, and independent labels. No dependencies,
venue calendar assumptions, strategy integration, or orders. Stop before a
runtime/configuration contract change. Rollback removes these research files.

## Fixed convention

- Instrument: synthetic BTC-PERP; prices are invented numbers, not quotes.
- Source: hand-authored fixtures in `research/fixtures/daily_boundary_packets.json`
  and `tests/test_daily_decision_boundary.py`.
- Sessions: continuous seven days/week; day D is the half-open interval
  `[D 00:00:00 UTC, D+1 00:00:00 UTC)`. Weekends and holidays are ordinary days.
- Time zone: UTC, with no daylight-saving adjustment. Aware timestamps in other
  offsets represent the same instants; naive timestamps are rejected.
- Availability: a completed daily close cannot be published before session end
  plus five seconds. This delay is synthetic, not measured from an exchange.
- Decision: D is labeled at session end plus five seconds, inclusively. Calls
  earlier than that return `PENDING`. Calls later still use that fixed cutoff.
- Signal: compare D close with D-1 close: greater is `UP`, lower is `DOWN`, equal
  is `FLAT`. These are research labels, with no order-submission meaning.
- If either close was not published by the cutoff, the final label is `MISSING`.
  Late publications do not retroactively revise it. Eligible duplicate sessions
  are rejected. Available prices must be finite and positive.

The input to the labeler is an as-of publication stream, including trusted
availability metadata. Future or irrelevant price payloads must not affect a
label. This does not establish real vendor publication times or data vintages.

## Reviewer protocol

Two independent reviewer agents receive the convention and the same eight
redacted packets, with no expected labels, implementation code, other reviewer
answers, or withheld prices. Each packet uses unrelated synthetic sessions;
there is no later packet exposing an earlier packet's missing close. Reviewers
must use only the supplied packet, without tools or repository access.

The packets contain only rows published by each packet's replay time. G contains
a late publication visible by replay time but after the fixed decision cutoff;
reviewers must exclude it. Automated paired boundary tests separately replay
the same synthetic day before and after completion and publication.

Agreement on this small exercise is not an adoption study or a comparison with
informal chart review. Agents share a model family and are not independent human
reviewers. No claim about profitability, reduced financial risk, safe unattended
operation, or generalized reproducibility follows.

## Results

Both reviewer agents returned the same labels from the redacted packets:

| Packet | Reviewer A | Reviewer B | Labeler |
| --- | --- | --- | --- |
| A | PENDING | PENDING | PENDING |
| B | PENDING | PENDING | PENDING |
| C | PENDING | PENDING | PENDING |
| D | UP | UP | UP |
| E | DOWN | DOWN | DOWN |
| F | FLAT | FLAT | FLAT |
| G | MISSING | MISSING | MISSING |
| H | MISSING | MISSING | MISSING |

Observed reviewer agreement: 8/8 cases. The packet test checks all eight labels
against a separately written expected table. Reviewers were spawned with empty
conversation history and instructed not to use tools; both returned without
tool calls. They did not see the code or expected labels. Their common model
family and the small case set limit the strength of this observation. These
responses are one session's observations, not a guarantee that a reviewer rerun
will produce identical answers.

The first focused run, before adding delayed-prior and revision cases, was:

```text
.venv/bin/python -m pytest tests/test_daily_decision_boundary.py
30 passed in 0.02s
```

After adding delayed-prior and late-revision checks, local validation on
Python 3.14.4 was:

```text
.venv/bin/python -m pytest tests/test_daily_decision_boundary.py
32 passed in 0.02s

.venv/bin/python -m pytest
390 passed in 3.51s

.venv/bin/python -m compileall -q hlbot research
exit 0
```

This branch starts from `main`, independently of PR #23. Its test total does
not include the nine passing cases and expected funding failure proposed in
that earlier PR. The four scoped context maps record ownership, architecture,
tests and risks without modifying that PR's context files.

Preserve the `investigate` posture. No informal-review baseline, independent
repetitions, or adoption review was performed.

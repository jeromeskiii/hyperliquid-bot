# Offline swing strategy rule specification

## Scope and plan

Investigate user-supplied record `nid-trading-swing-strategy-rule-specification`,
revision 1 (2026-12-22). The source is *High Probability Swing Trading Strategy
Playbook* by Robb Teally (local text capture, 4,522 lines, SHA-256
`c8b8e8a7f9d5e1f2225d8e65c4fdacf0a95476dd6c860d1eacc8df5314868cdf`).

The supplied passages (lines 183–188, 524–556, 3921–3937) describe general
rule-based workflow principles. To test specification completeness on a concrete
setup, this investigation selects **Chapter 8, Strategy #3: Bollinger Band
Squeeze + RSI Breakout** (lines 3608–3727). Promotional claims and trading
outcomes from the book are not adopted or backtested.

Owner: `hlbot` research, outside the trading runtime. Deliverables: one
versioned rule table (`swing-bb-rsi-v1.0.0`), one ambiguity log against source
lines, one pure stdlib offline classifier (`research/swing_rule_spec.py`),
separate development unit tests (`tests/test_swing_rule_specification.py`),
twelve held-out redacted packets (`research/fixtures/swing_rule_packets.json`),
and two blinded reviewer classifications. No dependencies, runtime changes,
strategy integration, or orders. Rollback removes only these research files.

## Documented source ambiguities (lines 3608–3727)

| ID | Source lines | Prose in book | Ambiguity | Resolution in `swing-bb-rsi-v1.0.0` |
| --- | --- | --- | --- | --- |
| A1 | 3616–3624, 3706 | "Bollinger Band (Set to default parameters)", "RSI (Set to default settings)" | Periods, standard-deviation multiplier, and smoothing method are omitted (line 3706 later names the middle band "20 SMA"). | Pin `SMA_TREND_PERIOD=200`, `BB_PERIOD=20`, `BB_STDDEV=2.0` (population std), `RSI_PERIOD=14` (Wilder). |
| A2 | 3643–3645 | "characterized by the narrowing of the Bollinger Bands" | No numeric bandwidth definition, threshold, or bar reference (prior bar vs breakout bar). | Require prior completed bar bandwidth `(bb_upper - bb_lower) / bb_middle < 0.04` (`prev_bb_width < 0.04`) so the breakout expansion itself does not invalidate the squeeze. |
| A3 | 3630–3634 | "The price must be above the 200 SMA" / "below the 200 SMA" | Unclear whether "price" means bar close or intrabar tick, how `close == sma200` is classified, or what happens on an incomplete bar. | Evaluate only on `bar_closed=True` (`PENDING` otherwise); use strict close comparisons (`close > sma200` / `close < sma200`). |
| A4 | 3662, 3674, 3680 | "RSI breaks above 60" / "breaks below 40"; "Enter ... on the next candle open" | Unclear whether "breaks above/below" requires a cross on the breakout bar or level-only (`rsi > 60`), or if lagged RSI confirmation counts. | Require a same-bar cross into the zone: `rsi_prev <= 60.0 < rsi` (long) or `rsi_prev >= 40.0 > rsi` (short). |
| A5 | 3628–3680 | Entry conditions listed separately for long and short | No rule for conflicting signals (breakout vs 200 SMA disagreement, opposing RSI, intrabar whipsaw across both bands, or a signal while already in a trade). | While flat, any unsatisfied or conflicting predicate returns `NO_TRADE`. While in a position, exits precede entries; no pyramiding and no same-bar flip. |
| A6 | 3684–3692 | Stop "just below the most recent swing low or a few pips below the entry candle" | Undefined swing-low lookback, buffer size, and gap behavior. | Classifier takes explicit numeric `stop` (and optional `target`) in `PositionState` rather than inferring subjective pivots. |
| A7 | 3696–3723 | Option 1 text says "price crosses below/above the middle Bollinger band", while the example (line 3723) says "candle closes below the middle Bollinger band (20 SMA)" | Internal contradiction between intrabar touch and bar close; no precedence when stop, Option 2 target, and Option 1 middle-band exit all fire on one bar. | Resolve Option 1 to strict bar close (`close < bb_middle` / `close > bb_middle`). Freeze exit precedence: `EXIT_STOP > EXIT_TARGET > EXIT_MIDDLE_BAND > HOLD`. Live resting stops trigger intrabar; this offline bar-level spec defers all labels on incomplete bars (`PENDING`). |

## Versioned rule table (`swing-bb-rsi-v1.0.0`)

Allowed labels: `PENDING`, `NO_TRADE`, `ENTER_LONG_NEXT_OPEN`,
`ENTER_SHORT_NEXT_OPEN`, `HOLD`, `EXIT_STOP`, `EXIT_TARGET`, `EXIT_MIDDLE_BAND`.

Input validation rejects non-boolean `bar_closed`, non-finite or non-positive
prices/bands/stops/targets, invalid OHLC bounds (`high < max(open, close)` or
`low > min(open, close)`), unordered bands (`not bb_lower <= bb_middle <= bb_upper`),
negative `prev_bb_width`, RSI outside `[0, 100]`, or inverted stop/target pairs.

Evaluate strictly top-to-bottom:

| Priority | State / Condition | Predicate | Label |
| --- | --- | --- | --- |
| 1 | Incomplete bar | `bar_closed is False` | `PENDING` |
| 2a | Open position — Stop | `LONG`: `low <= stop`; `SHORT`: `high >= stop` | `EXIT_STOP` |
| 2b | Open position — Target (`target` set) | `LONG`: `high >= target`; `SHORT`: `low <= target` | `EXIT_TARGET` |
| 2c | Open position — Middle band (close) | `LONG`: `close < bb_middle`; `SHORT`: `close > bb_middle` | `EXIT_MIDDLE_BAND` |
| 2d | Open position — Otherwise | None of 2a–2c triggered (suppresses pyramiding / same-bar flip) | `HOLD` |
| 3a | Flat — Squeeze gate | `prev_bb_width >= 0.04` | `NO_TRADE` |
| 3b | Flat — Long entry | `close > sma200` and `close > bb_upper` and `rsi_prev <= 60.0 < rsi` | `ENTER_LONG_NEXT_OPEN` |
| 3c | Flat — Short entry | `close < sma200` and `close < bb_lower` and `rsi_prev >= 40.0 > rsi` | `ENTER_SHORT_NEXT_OPEN` |
| 3d | Flat — Otherwise / Conflict | Anything else | `NO_TRADE` |

### Parameter changelog

- `swing-bb-rsi-v1.0.0` (2026-12-22): Initial freeze. Zero parameter or predicate
  changes after authoring the held-out packets.

## Development vs held-out separation

- **Development suite:** `tests/test_swing_rule_specification.py` tests
  boundaries, conflicts, simultaneous exits, and invalid inputs using synthetic
  bars around price `50.0`.
- **Held-out packets:** `research/fixtures/swing_rule_packets.json` contains 12
  independent redacted packets (`P01`–`P12`) on distinct synthetic price scales
  (`100`–`1260`) exercising incomplete bars (`P01`, `P02`), valid entries (`P03`,
  `P04`), conflicting trend/RSI/whipsaw/squeeze cases (`P05`–`P08`), simultaneous
  exits (`P09`, `P10`), exit-vs-reverse-entry precedence (`P11`), and the
  intrabar-touch vs bar-close middle-band contradiction (`P12`).

## Reviewer protocol and results

Two independent blinded reviewer subagents (`Reviewer A` and `Reviewer B`) were
spawned with empty conversation history and instructed not to call any tools or
read any repository files. Each received only the `swing-bb-rsi-v1.0.0` rule
table and the raw JSON of `P01`–`P12`, with no code, expected labels, or access
to the other reviewer's output. Transcript inspection confirmed zero file, search,
or repository tool calls by either reviewer (only `send_message` to return the
classification).

| Packet | Case | Reviewer A | Reviewer B | Classifier |
| --- | --- | --- | --- | --- |
| P01 | Incomplete bar (flat) | PENDING | PENDING | PENDING |
| P02 | Incomplete bar (open LONG, tentative stop breach) | PENDING | PENDING | PENDING |
| P03 | Clean LONG entry (`rsi_prev == 60.0` boundary) | ENTER_LONG_NEXT_OPEN | ENTER_LONG_NEXT_OPEN | ENTER_LONG_NEXT_OPEN |
| P04 | Clean SHORT entry (`rsi_prev == 40.0` boundary) | ENTER_SHORT_NEXT_OPEN | ENTER_SHORT_NEXT_OPEN | ENTER_SHORT_NEXT_OPEN |
| P05 | Trend vs breakout conflict (`close < sma200`) | NO_TRADE | NO_TRADE | NO_TRADE |
| P06 | RSI already `> 60` (no fresh cross) | NO_TRADE | NO_TRADE | NO_TRADE |
| P07 | Intrabar whipsaw across both bands, close inside | NO_TRADE | NO_TRADE | NO_TRADE |
| P08 | Squeeze boundary (`prev_bb_width == 0.040`) | NO_TRADE | NO_TRADE | NO_TRADE |
| P09 | Open LONG: stop + target + middle band hit | EXIT_STOP | EXIT_STOP | EXIT_STOP |
| P10 | Open SHORT: target + middle band hit | EXIT_TARGET | EXIT_TARGET | EXIT_TARGET |
| P11 | Open LONG: middle-band exit + full SHORT setup | EXIT_MIDDLE_BAND | EXIT_MIDDLE_BAND | EXIT_MIDDLE_BAND |
| P12 | Open SHORT: intrabar high `> bb_middle`, close `== bb_middle` | HOLD | HOLD | HOLD |

Observed reviewer agreement: **12/12** cases across Reviewer A, Reviewer B, and
the classifier.

## Validation

Local validation on Python 3.14.4 (`test/swing-rule-specification`):

```text
.venv/bin/python -m pytest tests/test_swing_rule_specification.py
37 passed

.venv/bin/python -m pytest -q
435 passed

.venv/bin/python -m compileall -q hlbot research
exit 0

git diff --check origin/main...HEAD
exit 0
```

## Limits and posture

- **Posture remains `investigate`.** This exercise shows that converting one
  prose strategy into explicit predicates and precedence rules produces 12/12
  agreement on synthetic edge cases, but it includes no unguided prose baseline
  comparison, no repeated multi-family reviewer trials, and no human reviewers.
- Indicator inputs (`sma200`, Bollinger bands, `prev_bb_width`, `rsi`) and
  `bar_closed` are trusted fixture values; indicator calculation drift and live
  data-feed timing were not tested.
- Several indicators derived from the same price series (200 SMA, 20-period
  Bollinger Bands, 14-period RSI) are correlated rather than independent
  confirmation. No historical backtest, cost analysis, profitability claim, or
  adoption into `hlbot` follows from this specification check.

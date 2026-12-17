# What this bot needs to break even

Measured 2026-12-17 against the funded account (~$24) and the paper run at
`equity_usd = 25`. All figures are computed from real fills, real token counts
in `llm_log.jsonl`, and prices read off the endpoint's own `/v1/models`.

## The account

- Equity **$25**, `risk_per_trade_pct = 1.0` → **R = $0.25** per trade.
- Stop = 2 ATR. SOL 5m ATR ≈ 0.34% of price, so the stop is ~0.67% away and a
  trade carries ~**$37 notional** (≈1.5x on $25).
- Round-trip taker fee at 4.5bps/side = **$0.033**, which is **13.4% of R**.

That last number is the whole problem in one line: **fees eat 13% of every
risk unit before the trade can win.** At $10k equity the same percentages are
invisible; at $25 they are the dominant term.

## Fee-only break-even (TP in R, no token cost)

Zero expected value with an absolute round-trip fee of $0.033 per trade.
Win PnL = `TP·R − fee`, loss PnL = `−R − fee`, so

`wr = (R + fee) / ((TP + 1)·R)`.

| TP    | win rate needed |
|-------|-----------------|
| 1R    | 56.6% |
| 1.5R  | 45.3% |
| 2R    | **37.7%** |
| 3R    | 28.3% |

(Fee-free baselines are 50.0% / 40.0% / 33.3% / 25.0%.) At 2R the fee tax adds
**4.4 points** over a fee-free 33.3% — not 1.4. The earlier 34.7% figure used
`(1 + f)/(1 + TP + 2f)` with `f = fee/R`, which double-counts the fee on the
win side and understates the required win rate.

## The real cost is tokens, not fees

The configured model bills **reasoning traces as output tokens**. Measured on
the real run: ~1068 input / ~715 output tokens per call, and most of that output
is reasoning, not the JSON answer.

- Cost per call at listed price: **$0.00096**
- 288 five-minute candles/day → **$0.275/day**
- On $25 equity that is **1.10% of equity per day**, or **1.10R per day**
- **8.3x the cost of a single round-trip fee, every day, win or lose**
- It consumes **36.7% of the 3% daily loss limit** ($0.275 / $0.75) before a
  single trade loses

Token burn, not the market, is the largest expense this bot has.

### Break-even win rate including tokens

Amortize the daily token bill across `n` trades and solve EV = 0 at TP=2R:

| trades/day | win rate needed at TP=2R |
|------------|--------------------------|
| 1          | 74.7% |
| 3          | 50.0% |
| 6          | 43.9% |
| 10         | 41.5% |

Observed live: **1 win in 6 trades (16.7%)**. Paper: 0 in 2. The current
configuration is not close.

Note the shape of that table. A 1R take-profit can **never** cover the token
bill — EV per trade is negative at any win rate below ~50% once the $0.033 fee
is in. Token cost only pays for itself with an asymmetric payoff and enough
trade frequency.

## Model options, measured (real prompt, 3-4 calls each)

Prices below are MartLLM `/v1/models` `input_usd` / `output_usd` as of
2026-12-17 (`offers_now` basis).

| model | $/call (est.) | $/day @288 | break-even wr @3 trades/day |
|-------|--------|------------|------------------------------|
| deepseek-v4.1-flash-uncensored (current) | 0.00096 | 0.277 | 50.0% |
| glm-5.3-flash-uncensored, reasoning off | ~0.00017 | ~0.049 | ~40.0% |
| venice/uncensored-1.2 | ~0.00010 | ~0.029 | ~39.1% |
| **z-ai/glm-4.7-flash-heretic, reasoning off** | **~0.00006** | **~0.017** | **~38.6%** |

Turning reasoning off is worth more than any other single change: it cuts the
daily bill roughly **16x** and drops break-even from ~50% toward the fee-only
37.7% floor. All four returned parseable JSON on the real prompt; none is a
drop-in quality guarantee.

Reasoning-off is set per model via `llm_extra_body`, e.g.
`llm_extra_body = { reasoning = { enabled = false } }`. Check
`supports_reasoning` and `supported_parameters` on `/v1/models` first — the
current deepseek model reports `supports_reasoning: false` but still emits
`reasoning_content`, so the field is worth setting explicitly either way.

## The bug that made it worse: the confidence floor never fires

`llm_min_confidence = 0.6`, but across 19 successful proposals the model's
confidence ranged **0.61 to 0.68**, mean 0.636. **Zero calls fell below the
floor.** The model answered "trade" on every single candle and never once said
`none`.

So the one guard that was supposed to enforce selectivity is decorative. The bot
was never flat by choice. The prompt no longer anchors on "below 0.6 means
guessing"; confidence is defined as P(hit TP before stop), and any floor must
earn its keep in the offline replay ladder before it is raised again.

A second, smaller effect compounds it: telling the model it is already holding a
position makes it agree with itself. Same candles, `flat` →
`['none','short','short','short']`; `holding long` → `['none','none','none','none']`.
It ratchets toward whatever it already is. The prompt is now position-blind;
the engine interprets enter / hold / reverse / exit from the proposed side.

## What would actually have to change

1. **Stop paying for reasoning.** Large cut in daily bill; break-even falls
   toward the fee-only 37.7% floor.
2. **Make the floor real, or drop it.** An empirical confidence-floor check in
   the offline replay keeps a floor only when it is predictive.
3. **Accept that $25 is a fee-denominated account.** 13.4% of R in fees means
   this is a scale problem, not a signal problem. Either fund it larger or trade
   a cheaper-fee venue/instrument.
4. **Cap daily LLM spend** (`llm_daily_spend_cap_usd`) and skip LLM calls while
   entries are blocked so a halt cannot keep burning tokens.

## Fixed on 2026-12-17

- **launchd paths were stale.** Both agents pointed at
  `/Users/ohmskiii/Builds/hlbot`, which no longer exists; both were exiting
  `78 (EX_CONFIG)` and never running. Repointed to this checkout, backed up
  first, paper job reloaded and confirmed running.
- **LLM calls died with ENOENT.** 17 of 36 calls (47%) failed with
  `[Errno 2] No such file or directory` and the loop traded blind for 85
  minutes. Root cause: certifi's CA path is fixed when the process imports
  it. The checkout moved under the running process, so every later TLS
  handshake opened the same missing file. A retry loop does not fix that;
  only a process restart does. Retries cover connection errors before a
  response and HTTP 429/5xx. Timeouts are not retried, because a timeout
  may already have been billed.
- **Config prices were fiction.** `config.toml` said 0.20/0.90 against a listed
  0.243/0.974 (22% low on input); the paper config said 0.204/0.817. Corrected
  to the endpoint's listed prices so `llm_log.jsonl` est_usd means something.
- **Fee-only 2R break-even was wrong (34.7% → 37.7%).** Absolute-fee EV zero
  is `wr = (R + fee) / ((TP + 1)·R)`.

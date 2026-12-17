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

| TP    | win rate needed |
|-------|-----------------|
| 1R    | 50.0% |
| 1.5R  | 41.0% |
| 2R    | 34.7% |
| 3R    | 26.6% |

At 2R the fee tax adds only 1.4 points over a fee-free 33.3%. Fees alone are
survivable.

## The real cost is tokens, not fees

The configured model bills **reasoning traces as output tokens**. Measured on
the real run: ~1068 input / ~715 output tokens per call, and most of that output
is reasoning, not the JSON answer.

- Cost per call at listed price: **$0.00096**
- 288 five-minute candles/day → **$0.275/day**
- On $25 equity that is **1.10% of equity per day**, or **1.11R per day**
- **8.2x the cost of a single round-trip fee, every day, win or lose**
- It consumes **37% of the 3% daily loss limit** before a single trade loses

Token burn, not the market, is the largest expense this bot has.

### Break-even win rate including tokens

| trades/day | win rate needed at TP=2R |
|------------|--------------------------|
| 1          | 74.7% |
| 3          | 50.1% |
| 6          | 43.9% |
| 10         | 41.5% |

Observed live: **1 win in 6 trades (16.7%)**. Paper: 0 in 2. The current
configuration is not close.

Note the shape of that table. A 1R take-profit can **never** cover the token
bill — EV per trade is negative at any win rate below ~50% once the $0.033 fee
is in. Token cost only pays for itself with an asymmetric payoff and enough
trade frequency.

## Model options, measured (real prompt, 3-4 calls each)

| model | $/call | $/day @288 | break-even wr @3 trades/day |
|-------|--------|------------|------------------------------|
| deepseek-v4.1-flash-uncensored (current) | 0.00096 | 0.277 | 50.1% |
| glm-5.3-flash-uncensored, reasoning off | 0.00017 | 0.049 | 40.0% |
| venice/uncensored-1.2 | 0.00010 | 0.029 | 39.1% |
| **glm-4.7-flash-heretic, reasoning off** | **0.00006** | **0.017** | **38.6%** |

Turning reasoning off is worth more than any other single change: it cuts the
daily bill **16x** and drops break-even from 50.1% to 38.6%. All four returned
parseable JSON on the real prompt; none is a drop-in quality guarantee.

Reasoning-off is set per model via `llm_extra_body`, e.g.
`llm_extra_body = { reasoning = { enabled = false } }`. Check
`supports_reasoning` and `supported_parameters` on `/v1/models` first — the
current deepseek model reports `supports_reasoning: false` but still emits
`reasoning_content`, so the field is worth setting explicitly either way.

## The bug that made it worse: the confidence floor never fires

`llm_min_confidence = 0.6`, but across 19 successful proposals the model's
confidence ranged **0.61 to 0.68**, mean 0.636. **Zero calls fell below the
floor.** The model answered "trade" on every single candle and never once said
`none`, despite the system prompt telling it that `none` is correct most of the
time.

So the one guard that was supposed to enforce selectivity is decorative. The bot
was never flat by choice.

A second, smaller effect compounds it: telling the model it is already holding a
position makes it agree with itself. Same candles, `flat` →
`['none','short','short','short']`; `holding long` → `['none','none','none','none']`.
It ratchets toward whatever it already is.

## What would actually have to change

1. **Stop paying for reasoning.** 16x cheaper, break-even 50.1% → 38.6%.
2. **Make the floor real.** At mean confidence 0.636 with a 0.6 floor, raise the
   floor to ~0.65 or rescale the model's confidence, or the guard does nothing.
3. **Accept that $25 is a fee-denominated account.** 13.4% of R in fees means
   this is a scale problem, not a signal problem. Either fund it larger or trade
   a cheaper-fee venue/instrument.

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

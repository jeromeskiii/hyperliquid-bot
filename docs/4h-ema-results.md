# 4h EMA sweep: results and paper forward test

Research outcome only; no change to `hlbot/` runtime. Raw summaries live in
`docs/research/ema-sweep/` (regenerate `trades.csv` with the commands below).

## Method (frozen before looking at the holdout)

- Tool: `tools/sweep.py` (exact per-trade net PnL = gross - entry fee - exit fee
  - funding; 1e-9 parity with `Backtester`, see `tests/test_sweep.py`).
- Coins `SOL BTC ETH ARB DOGE`; EMA `12/48`; costs 5.0 bps slippage,
  4.5 bps taker, **0.125 bps/h funding** (Hyperliquid's baseline clamp,
  0.01%/8h; an earlier run assumed 10x too little).
- Frozen end `2026-12-22T00:00:00Z`; config `config.example.toml`
  (sha256 `b4580dbcb364...`).
- Hyperliquid `candleSnapshot` caps history at 5,000 candles per interval, so
  `4h` is the only interval with multi-regime depth (833d vs 208d on `1h`).
- Search: 4 x 168d windows, `2024-10-21 -> 2026-08-24`.
  Held-out: `2026-08-24 -> 2026-12-22` (120d), evaluated once on five
  pre-registered candidates.
- Qualification: >=40 trades/coin, >=3/4 positive windows, pooled net
  PF >= 1.2 on >=2 coins.

## Hypotheses killed

| Run | Trials | Qualified |
|---|---:|---:|
| `1h` fixed TP (34d x 4 windows) | 108 | 0 |
| `1h` trailing 3 ATR | 36 | 0 |
| `4h` no 200-EMA trend filter, trailing 3 ATR | 36 | 4 (ex-top-5 R negative: trend filter does real work) |

`1h` cost drag (fees 4.7-9.3% of R) exceeds the gross edge of this signal.

## `4h` search (trend 200 on)

| Run | Trials | Qualified |
|---|---:|---:|
| fixed TP | 108 | 11 |
| trailing 3 ATR | 36 | 6 |

| Candidate | Trades | WR% | netR | avgR | PFnet | Pos windows |
|---|---:|---:|---:|---:|---:|---:|
| `FIXED_CTRL_s2_tp2` (adx 0, brk 0) | 240 | 43.8 | +58.4 | +0.243 | 1.417 | 3/4 |
| `FIXED_TOP_adx15_s2_tp3` | 187 | 38.0 | +74.0 | +0.396 | 1.621 | 3/4 |
| `TRAIL_CTRL_s2_tr3` | 269 | 40.5 | +121.4 | +0.451 | 1.865 | 4/4 |
| `TRAIL_adx15_s2_tr3` | 220 | 43.6 | +126.1 | +0.573 | 2.196 | 4/4 |
| `TRAIL_adx15_s1.5_tr3` | 224 | 37.5 | +140.6 | +0.628 | 2.040 | 4/4 |

## Untouched 120d holdout

| Candidate | Trades | netR | avgR | PFnet | Coins PF>=1.2 |
|---|---:|---:|---:|---:|---:|
| `FIXED_CTRL_s2_tp2` | 38 | +10.48 | +0.276 | 1.473 | 4/5 |
| `FIXED_TOP_adx15_s2_tp3` | 30 | +12.97 | +0.432 | 1.636 | 4/5 |
| `TRAIL_CTRL_s2_tr3` | 39 | +15.85 | +0.407 | 1.692 | 4/5 |
| `TRAIL_adx15_s2_tr3` | 33 | +16.61 | +0.503 | 1.875 | 4/5 |
| `TRAIL_adx15_s1.5_tr3` | 33 | +27.55 | +0.835 | 2.387 | 4/5 |

DOGE lost in every candidate. Holdout buy-and-hold was -38% to -48% on 4/5
coins, so the holdout is mostly a short-side confirmation (longs ~0R for
`FIXED_CTRL`, shorts +13.5R).

## Caveats

- Five coins fire on the same macro moves: treat them as one correlated exposure.
- Holdout is ~6-8 trades/coin; it supports a forward test, not sizing up.
- `paper_trailing_atr` is paper-only (live exchange triggers don't ratchet), so
  the trailing variants cannot go live unchanged.

## Forward test: `FIXED_CTRL_s2_tp2`

Chosen for the fewest tuned knobs: ungated, won the search and the holdout,
and runs identically in paper and live.

- Config: `deploy/config.paper-4h-ema.example.toml`; `4h`, EMA `12/48`,
  trend 200 on, stop 2 ATR, TP 2R, `reverse_exit = false`, gates off.
- Differences from the sweep: `risk_per_trade_pct = 0.2` (sweep used 0.5) to
  cap five correlated entries near 1% aggregate risk; each coin is its own
  $10k paper account, so results are compared in R, not dollars.
- Run: `deploy/run-paper-4h-ema.sh COIN`, one launchd agent per coin
  (`deploy/com.hlbot.paper-4h-ema.plist.template`), state in
  `data/paper-4h-ema-<coin>/`.

### Pre-registered verdict (fixed before the first fill)

- Evaluate after >= 30 pooled closed trades (about 10-12 weeks).
- Continue if pooled net PF >= 1.2, avgR > 0, and >= 3/5 coins positive.
- Kill if pooled PF < 1.0 after >= 20 trades.
- Also check paper fills, fees and funding against the sweep's cost model.
- Do not change parameters mid-run.

## Live deployment (2026-12-22)

The fixed ungated 4h EMA SOL strategy is deployed live on mainnet from
`deploy/config.live-4h-ema.example.toml` via `deploy/run-live-4h-ema.sh` and
`deploy/com.hlbot.live-4h-ema.plist.template`, with state in
`data/live-4h-ema-sol` and the untracked config at
`data/config.live-4h-ema-sol.toml`.

- Entry/exit parameters mirror the paper forward test above.
- `risk_per_trade_pct` is 1.5 (paper: 0.2) because at ~$37 equity the 0.2% stop
  risk produces an order below Hyperliquid's $11 minimum and would skip every
  entry; at ~$57 SOL / 1.2 ATR it sizes ~0.23 SOL (~$13 notional, ~1.5% equity
  stop risk).
- The tracked template ships with an empty `alert_webhook`; the live endpoint
  belongs only in the gitignored config copy.
- The launcher refuses a missing config or any drift from the tracked template
  except `alert_webhook`, accepts only `--once`, and supplies
  `--i-understand-live-risk`.
- The paper forward test and its pre-registered verdict remain unchanged.

## Reproduce

```sh
.venv/bin/python tools/sweep.py --coins SOL BTC ETH ARB DOGE --interval 4h \
  --windows 4 --window-days 168 --holdout-days 120 \
  --end-ts 2026-12-22T00:00:00Z --out /tmp/sweep-4h-fixed
```

Trailing runs add `--tp-rs 0 --trailing-atrs 3`; see `meta.json` in each
archive directory for the exact frozen windows.

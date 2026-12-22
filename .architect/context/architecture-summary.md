# Architecture summary

For this investigation: CLI fetches candles through `InfoClient`, which sorts
timestamps, and passes them into `Backtester`. The runner slices a prefix for
strategy evaluation and executes pending signals at the next bar open.
`PaperBroker` accounts for fills, fees, slippage, and supplied funding.
`Guard` and sizing enforce the configured risk limits. `llm_replay` adds cached
LLM calls, estimated token costs, windows and train/test splits.
The synthetic experiments inject a strategy directly and keep all state in memory.
Other runtime paths have not been fully mapped; live behavior is outside scope.

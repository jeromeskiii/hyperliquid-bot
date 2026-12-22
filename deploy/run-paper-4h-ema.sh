#!/bin/sh
# 4h EMA paper forward test, one process per coin (SOL BTC ETH ARB DOGE).
# Usage: deploy/run-paper-4h-ema.sh COIN [--once]
# Renders deploy/config.paper-4h-ema.example.toml into data/ and runs it with
# state in data/paper-4h-ema-<coin>. Paper-only: no signing key, no live flag.
set -eu
coin="${1:-}"
case "$coin" in
    SOL|BTC|ETH|ARB|DOGE) ;;
    *) echo 'usage: run-paper-4h-ema.sh SOL|BTC|ETH|ARB|DOGE [--once]' >&2; exit 64 ;;
esac
if [ "$#" -gt 2 ] || { [ "$#" -eq 2 ] && [ "$2" != "--once" ]; }; then
    echo 'refusing: only an optional --once is accepted after the coin' >&2
    exit 64
fi
cd "$(dirname "$0")/.."

lower="$(printf '%s' "$coin" | tr '[:upper:]' '[:lower:]')"
config="data/config.paper-4h-ema-$lower.toml"
mkdir -p data
sed "s/__COIN__/$coin/" deploy/config.paper-4h-ema.example.toml > "$config"

.venv/bin/python - "$config" "$coin" <<'PY'
import sys
from hlbot.config import load
cfg = load(sys.argv[1])
expected = ('paper', 'ema', sys.argv[2], '4h')
if (cfg.mode, cfg.strategy, cfg.coin, cfg.interval) != expected:
    raise SystemExit(f'refusing: expected {expected}')
if cfg.paper_adx_min or cfg.paper_breakout_bars or cfg.paper_trailing_atr or cfg.reverse_exit:
    raise SystemExit('refusing: expected gates, trailing and reverse_exit off')
PY

unset HL_PRIVATE_KEY HL_ACCOUNT_ADDRESS HL_ALERT_WEBHOOK
export PYTHONUNBUFFERED=1
shift
exec /usr/bin/caffeinate -i -m -s .venv/bin/python -m hlbot.cli run \
    --config "$config" --data-dir "data/paper-4h-ema-$lower" "$@"

#!/bin/sh
# Gated 15m paper experiment: the forward pass the live gate is measured on.
# Separate from the 5m launcher; paper-only, no exchange signing key.
set -eu
if [ "$#" -ne 0 ] && { [ "$#" -ne 1 ] || [ "$1" != "--once" ]; }; then
    echo 'refusing: only --once is accepted; config and state path are fixed' >&2
    exit 64
fi
cd "$(dirname "$0")/.."

.venv/bin/python - <<'PY'
from hlbot.config import load
cfg = load('data/config.paper-llm-15m-gated.toml')
if (cfg.mode, cfg.strategy, cfg.coin, cfg.interval) != ('paper', 'llm', 'SOL', '15m'):
    raise SystemExit('refusing: expected paper/llm/SOL/15m config')
if cfg.llm_api_key_env != 'VENICE_API_KEY':
    raise SystemExit('refusing: expected VENICE_API_KEY')
if not (cfg.paper_adx_min and cfg.paper_breakout_bars) or cfg.reverse_exit:
    raise SystemExit('refusing: expected the setup gate on and reverse_exit off')
PY

if [ -z "${VENICE_API_KEY:-}" ] && [ -f "$HOME/.venice/env" ]; then
    . "$HOME/.venice/env"
fi
: "${VENICE_API_KEY:?Venice key is missing (env or ~/.venice/env)}"
export VENICE_API_KEY
unset HL_PRIVATE_KEY HL_ACCOUNT_ADDRESS HL_ALERT_WEBHOOK
export PYTHONUNBUFFERED=1
exec /usr/bin/caffeinate -i -m -s .venv/bin/python -m hlbot.cli run \
    --config data/config.paper-llm-15m-gated.toml \
    --data-dir data/paper-sol-llm-15m-gated "$@"

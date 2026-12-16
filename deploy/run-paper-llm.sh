#!/bin/sh
# Separate paper-only LLM experiment, live-matched (5m, $25 equity). No
# exchange signing key or live flag.
set -eu
if [ "$#" -ne 0 ] && { [ "$#" -ne 1 ] || [ "$1" != "--once" ]; }; then
    echo 'refusing: only --once is accepted; config and state path are fixed' >&2
    exit 64
fi
cd "$(dirname "$0")/.."

.venv/bin/python - <<'PY'
from hlbot.config import load
cfg = load('data/config.paper-llm-5m.toml')
if (cfg.mode, cfg.strategy, cfg.coin, cfg.interval) != ('paper', 'llm', 'SOL', '5m'):
    raise SystemExit('refusing: expected paper/llm/SOL/5m config')
if cfg.llm_api_key_env != 'MARTLLM_API_KEY':
    raise SystemExit('refusing: expected MARTLLM_API_KEY')
PY

if [ -z "${MARTLLM_API_KEY:-}" ]; then
    IFS= read -r MARTLLM_API_KEY < "$HOME/.uberllm/key" || [ -n "${MARTLLM_API_KEY:-}" ]
fi
: "${MARTLLM_API_KEY:?MartLLM key is missing}"
export MARTLLM_API_KEY
unset HL_PRIVATE_KEY HL_ACCOUNT_ADDRESS HL_ALERT_WEBHOOK
export PYTHONUNBUFFERED=1
exec /usr/bin/caffeinate -i -m -s .venv/bin/python -m hlbot.cli run \
    --config data/config.paper-llm-5m.toml \
    --data-dir data/paper-sol-llm-5m "$@"

#!/bin/sh
# Live 4h EMA (FIXED_CTRL_s2_tp2) on SOL. State in data/live-4h-ema-sol,
# config in data/config.live-4h-ema-sol.toml (copied from the tracked example).
# Mainnet signing; --i-understand-live-risk is supplied below.
# Usage: deploy/run-live-4h-ema.sh [--once]
set -eu
if [ "$#" -ne 0 ] && { [ "$#" -ne 1 ] || [ "$1" != "--once" ]; }; then
    echo 'refusing: only --once is accepted; config and state path are fixed' >&2
    exit 64
fi
cd "$(dirname "$0")/.."

config=data/config.live-4h-ema-sol.toml
if [ ! -f "$config" ]; then
    echo "refusing: missing $config; copy deploy/config.live-4h-ema.example.toml there and set alert_webhook before starting" >&2
    exit 78
fi

.venv/bin/python - <<'PY'
from dataclasses import fields
from hlbot.config import load

cfg = load('data/config.live-4h-ema-sol.toml')
expected = load('deploy/config.live-4h-ema.example.toml')
# alert_webhook is the only field allowed to differ; the live endpoint lives
# in the untracked data/ copy, never in the tracked template.
drift = [
    f.name for f in fields(cfg)
    if f.name != 'alert_webhook' and getattr(cfg, f.name) != getattr(expected, f.name)
]
if drift:
    raise SystemExit(
        'refusing: config drift from deploy/config.live-4h-ema.example.toml: '
        + ', '.join(drift)
    )
PY

unset HL_PRIVATE_KEY HL_ACCOUNT_ADDRESS HL_ALERT_WEBHOOK
export PYTHONUNBUFFERED=1
exec /usr/bin/caffeinate -i -m -s .venv/bin/python -m hlbot.cli run \
    --config data/config.live-4h-ema-sol.toml \
    --data-dir data/live-4h-ema-sol \
    --key-file keys/mainnet.key \
    --i-understand-live-risk "$@"

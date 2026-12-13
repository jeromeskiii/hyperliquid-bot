#!/bin/sh
# launchd helper: edit the key file and safety flag if you run mainnet.
set -eu
cd "$(dirname "$0")/.."
mkdir -p data
exec .venv/bin/hlbot run --key-file keys/mainnet.key --i-understand-live-risk

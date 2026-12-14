#!/bin/sh
# launchd helper: edit the key file and safety flag if you run mainnet.
# Waits for the volume that holds the checkout, then keeps the Mac awake while
# the loop runs. Exits non-zero so launchd retries (ThrottleInterval) if the
# volume or the venv is missing at boot.
set -eu
cd "$(dirname "$0")/.."

waited=0
while [ ! -x .venv/bin/hlbot ] || [ ! -f config.toml ]; do
  if [ "$waited" -ge 120 ]; then
    echo "$(date -u +%FT%TZ) checkout not ready after ${waited}s: $(pwd)" >&2
    exit 75
  fi
  sleep 15
  waited=$((waited + 15))
done

mkdir -p data
# -i idle sleep, -m disk sleep, -s only while on AC power: the loop dies with
# the machine or the disk otherwise, taking its next poll with it.
exec caffeinate -i -m -s .venv/bin/hlbot run --key-file keys/mainnet.key --data-dir data/live3 --i-understand-live-risk

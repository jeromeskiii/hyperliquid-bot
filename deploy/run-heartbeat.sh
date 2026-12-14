#!/bin/sh
# launchd helper for the heartbeat timer: exits 2 and alerts when status.json
# has gone stale. Reads the same config as the bot (same data directory).
set -eu
cd "$(dirname "$0")/.."
exec .venv/bin/hlbot heartbeat --data-dir data/live3

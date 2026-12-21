#!/usr/bin/env bash
set -uo pipefail

# Resolve checkout root: explicit HLBOT_REPO override, otherwise parent of deploy/.
REPO="${HLBOT_REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
PY="$REPO/.venv/bin/python"
CFG="data/config.paper-llm-15m-gated.toml"
DATA_DIR="data/paper-sol-llm-15m-gated"
KILL_FILE="$REPO/data/live3/KILL"
# Test seam: point status checks at another checkout root (defaults to $REPO).
STATUS_ROOT="${HLBOT_REVIEW_STATUS_ROOT:-$REPO}"
FAIL=0

echo "=== hlbot gated 15m paper review ($(date -u +%Y-%m-%dT%H:%M:%SZ)) ==="

# 1. Review summary from hlbot CLI
if [ ! -x "$PY" ]; then
  echo "ERROR: venv python not found at $PY"
  exit 1
fi

if ! (cd "$REPO" && "$PY" -m hlbot.cli review --config "$CFG" --data-dir "$DATA_DIR" 2>&1); then
  echo "ERROR: hlbot review failed"
  FAIL=1
fi

# 2. Check status.json freshness, health, and trade-gate progress
#    - "blocked" normally holds the entry-gate skip reason (paper-adx,
#      paper-trend, paper-breakout, paper-gate-warmup, daily-entry-limit,
#      llm-spend-cap). Those are healthy no-trade bars, not alerts.
#    - Real blocks are guard states: manual-halt, daily-loss-limit, cooldown,
#      entry-accounting-unavailable, or a halted_reason.
#    - Freshness allows 30 min: this Mac sleeps on battery and launchd jobs
#      only resume on wake, so shorter thresholds fire false alarms.
if ! "$PY" - "$STATUS_ROOT/$DATA_DIR/status.json" "$STATUS_ROOT/data/live3/status.json" <<'PY'
import json, sys
from datetime import datetime, timezone

BENIGN_BLOCK_PREFIXES = ("paper-",)
BENIGN_BLOCK_EXACT = {"daily-entry-limit", "llm-spend-cap"}
STALE_AFTER_S = 1800


def load_status(path, label):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        print(f"ERROR: cannot read {label} {path}: {e}")
        return None


def age_seconds(updated_raw):
    if not updated_raw:
        return None
    try:
        ts = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((datetime.now(timezone.utc) - ts).total_seconds())


def is_real_block(blocked):
    if not blocked:
        return False
    if blocked in BENIGN_BLOCK_EXACT or blocked.startswith(BENIGN_BLOCK_PREFIXES):
        return False
    return True


bad = False

# 2a. Paper experiment status
s = load_status(sys.argv[1], "paper status")
if s is None:
    bad = True
else:
    updated_raw = s.get("updated")
    age_s = age_seconds(updated_raw)
    trades = s.get("trades", 0)
    wins = s.get("wins", 0)
    losses = s.get("losses", 0)
    equity = s.get("equity")
    blocked = s.get("blocked")
    halted = s.get("halted")
    error = s.get("error")

    print(
        f"status: updated={updated_raw} (age={age_s}s) | "
        f"gate={trades}/100-200 ({wins}W/{losses}L) | equity={equity} | "
        f"blocked={blocked} halted={halted} error={error}"
    )

    if age_s is None or age_s > STALE_AFTER_S:
        print(f"ALERT: paper status.json is stale (age={age_s}s)")
        bad = True
    if is_real_block(blocked) or halted or error:
        print(f"ALERT: blocked={blocked!r} halted={halted!r} error={error!r}")
        bad = True
    elif blocked:
        print(f"gate skip: blocked={blocked!r} (normal no-trade bar)")

# 2b. Live bot status the heartbeat watches
live = load_status(sys.argv[2], "live status")
if live is None:
    bad = True
else:
    live_updated = live.get("updated")
    live_age_s = age_seconds(live_updated)
    print(
        f"live status: updated={live_updated} (age={live_age_s}s) | "
        f"blocked={live.get('blocked')} halted={live.get('halted')} "
        f"error={live.get('error')}"
    )
    if live_age_s is None or live_age_s > STALE_AFTER_S:
        print(f"ALERT: live status.json is stale (age={live_age_s}s)")
        bad = True

sys.exit(1 if bad else 0)
PY
then
  FAIL=1
fi

# 3. Check launchd jobs
LC="$(launchctl list 2>&1 || true)"
PAPER_LINE="$(printf '%s\n' "$LC" | awk '$3 == "com.hlbot.paper-llm-15m"')"
HB_LINE="$(printf '%s\n' "$LC" | awk '$3 == "com.hlbot.heartbeat"')"
LIVE_LINE="$(printf '%s\n' "$LC" | awk '$3 == "com.hlbot"')"

if [ -z "$PAPER_LINE" ]; then
  echo "ALERT: com.hlbot.paper-llm-15m is not loaded"
  FAIL=1
else
  PAPER_PID="$(printf '%s\n' "$PAPER_LINE" | awk '{print $1}')"
  PAPER_EXIT="$(printf '%s\n' "$PAPER_LINE" | awk '{print $2}')"
  echo "launchd paper: pid=$PAPER_PID exit=$PAPER_EXIT"
  if [ "$PAPER_PID" = "-" ]; then
    echo "ALERT: com.hlbot.paper-llm-15m is not running (exit=$PAPER_EXIT)"
    FAIL=1
  fi
fi

if [ -z "$HB_LINE" ]; then
  echo "ALERT: com.hlbot.heartbeat is not loaded"
  FAIL=1
else
  # Last exit is sticky for up to 5 min and reads 2 after any sleep-induced
  # stale tick; live status freshness above is the real check.
  HB_EXIT="$(printf '%s\n' "$HB_LINE" | awk '{print $2}')"
  echo "launchd heartbeat: loaded (last exit=$HB_EXIT)"
fi

if [ -z "$LIVE_LINE" ]; then
  echo "launchd live: not loaded"
else
  LIVE_PID="$(printf '%s\n' "$LIVE_LINE" | awk '{print $1}')"
  LIVE_EXIT="$(printf '%s\n' "$LIVE_LINE" | awk '{print $2}')"
  echo "launchd live: pid=$LIVE_PID exit=$LIVE_EXIT"
fi

# 4. Check live KILL guard
if [ -f "$KILL_FILE" ]; then
  echo "kill guard: OK ($KILL_FILE present: $(tr '\n' ' ' < "$KILL_FILE"))"
else
  echo "ALERT: $KILL_FILE is MISSING"
  FAIL=1
fi

if [ "$FAIL" -ne 0 ]; then
  echo "VERDICT: NEEDS ATTENTION"
  exit 1
fi

echo "VERDICT: OK"
exit 0

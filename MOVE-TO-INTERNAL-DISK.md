# Moved: the canonical checkout is here

The live checkout is **`/Users/ohmskiii/Builds/ProjectBuilds/hlbot`** (internal
APFS). Earlier notes pointed at `~/hlbot` and `/Users/ohmskiii/Builds/hlbot`;
neither exists any more. If you are reading this and a path still says
`~/hlbot`, it is stale.

## Why it matters

This checkout has moved three times. Every move silently breaks two things,
and both failures look like unrelated bugs:

1. **launchd agents keep absolute paths.** `~/Library/LaunchAgents/com.hlbot*.plist`
   and `~/Library/Application Support/hlbot/run-live.sh` hardcode the checkout
   path. After a move the jobs exit `78 (EX_CONFIG)` and the bot simply never
   runs again. Nothing alerts on this; the heartbeat job is the only thing that
   would notice, and it was not loaded.
2. **certifi's CA path is fixed when the process imports it.** `where()`
   caches that path for the life of the process. A process that is already
   running when the tree moves keeps working until its next TLS handshake,
   which then dies with `[Errno 2] No such file or directory` — and every
   later call, including a retry, opens the same missing file. Only a
   process restart imports certifi from the new location. This is exactly
   the 17 blind candles in `data/paper-sol-llm-5m/llm_log.jsonl` on
   2026-12-16. It is *not* a network fault and it is not the model.

## After any move

```sh
# 1. repoint every absolute path (back up first)
grep -rl "$OLD" ~/Library/LaunchAgents/com.hlbot*.plist \
  "$HOME/Library/Application Support/hlbot/run-live.sh"
# 2. lint and reload
plutil -lint ~/Library/LaunchAgents/com.hlbot*.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.hlbot.paper-llm-5m.plist
# 3. prove it, do not assume it
./deploy/run-paper-llm.sh --once
```

The old exFAT volume note is obsolete: this tree is on internal APFS
(`/System/Volumes/Data`), so the unmount-under-load problem that prompted the
original move is gone.

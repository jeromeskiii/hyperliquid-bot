# Moved: this checkout is not the live one

As of 2026-12-14 the running bot and its LaunchAgents (`com.hlbot`,
`com.hlbot.heartbeat`) point at `~/hlbot`, on the internal disk. The volume this
directory lives on is exFAT and drops under load — it unmounted again mid-edit
later the same day (`Device not configured`, needed a remount), so the loop was
moved off it.

- Edit and run in `~/hlbot`. Both trees sit at the same commit and are kept in
  sync by fast-forward; this copy is a work/backup copy only.
- `~/hlbot/.venv` was rebuilt in place, so the two venvs are separate.
- State continues in `~/hlbot/data/live3`; the `data/` and `keys/` here are a
  snapshot from the move.

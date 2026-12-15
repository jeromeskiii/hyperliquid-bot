# Moved: this checkout is no longer the live one

As of 2026-12-14 the running bot and its LaunchAgents (`com.hlbot`,
`com.hlbot.heartbeat`) point at `~/hlbot`, on the internal disk. The volume this
directory lives on is exFAT and dropped twice during setup (`Device not
configured`), so the loop was moved off it.

- Edit and run in `~/hlbot`. This copy sits at the same commit (`d742e4d`); the
  diff that was uncommitted during the move is committed there and this tree was
  reset to it, so the two no longer diverge by accident.
- `~/hlbot/.venv` was rebuilt in place, so the two venvs are separate.
- State continues in `~/hlbot/data/live3`; the `data/` and `keys/` here are a
  snapshot from the move.

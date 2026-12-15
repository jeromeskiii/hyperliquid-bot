"""Atomic JSON state so a restart never loses an open position or the day guard."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path

from .models import AccountState, ExitReason, Fill, Position, Side


def _fill_to_dict(fill: Fill) -> dict:
    return {"ts": fill.ts, "side": fill.side.value, "size": fill.size, "price": fill.price,
            "fee": fill.fee, "reason": fill.reason, "pnl": fill.pnl}


def _fill_from_dict(raw: dict) -> Fill:
    return Fill(int(raw["ts"]), Side(raw["side"]), float(raw["size"]), float(raw["price"]),
                float(raw["fee"]), str(raw["reason"]), float(raw.get("pnl", 0.0)))


def state_to_dict(state: AccountState) -> dict:
    pos = None
    if state.position:
        p = state.position
        pos = {
            "side": p.side.value, "size": p.size, "entry": p.entry, "stop": p.stop,
            "take_profit": p.take_profit, "opened_ts": p.opened_ts, "entry_fee": p.entry_fee,
            "funding_paid": p.funding_paid, "risk_distance": p.risk_distance,
            "guard_consec_losses": p.guard_consec_losses,
            "guard_day_loss_pct": p.guard_day_loss_pct,
            "guard_cooldown_until": p.guard_cooldown_until,
        }
    return {
        "equity": state.equity, "realized_pnl": state.realized_pnl, "fees_paid": state.fees_paid,
        "position": pos, "trades": state.trades, "wins": state.wins, "losses": state.losses,
        "consecutive_losses": state.consecutive_losses, "cooldown_until": state.cooldown_until,
        "day": state.day, "day_start_equity": state.day_start_equity,
        "halted_reason": state.halted_reason, "last_candle_ts": state.last_candle_ts,
        "fills": [_fill_to_dict(f) for f in state.fills[-200:]],
        "pending_close": state.pending_close,
    }


def _position_from_dict(p: dict) -> Position:
    return Position(
        Side(p["side"]), float(p["size"]), float(p["entry"]), float(p["stop"]),
        p.get("take_profit"), int(p.get("opened_ts", 0)), float(p.get("entry_fee", 0.0)),
        float(p.get("funding_paid", 0.0)), float(p.get("risk_distance", 0.0)),
        int(p.get("guard_consec_losses", 0)), float(p.get("guard_day_loss_pct", 0.0)),
        int(p.get("guard_cooldown_until", 0)),
    )


def state_from_dict(raw: dict) -> AccountState:
    pos = _position_from_dict(raw["position"]) if raw.get("position") else None
    return AccountState(
        equity=float(raw["equity"]), realized_pnl=float(raw.get("realized_pnl", 0.0)),
        fees_paid=float(raw.get("fees_paid", 0.0)), position=pos,
        trades=int(raw.get("trades", 0)), wins=int(raw.get("wins", 0)), losses=int(raw.get("losses", 0)),
        consecutive_losses=int(raw.get("consecutive_losses", 0)),
        cooldown_until=int(raw.get("cooldown_until", 0)), day=str(raw.get("day", "")),
        day_start_equity=float(raw.get("day_start_equity", 0.0)),
        halted_reason=raw.get("halted_reason"), last_candle_ts=int(raw.get("last_candle_ts", 0)),
        fills=[_fill_from_dict(f) for f in raw.get("fills", [])],
        pending_close=raw.get("pending_close"),
    )


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock_fd: int | None = None

    def lock(self) -> None:
        """Hold an exclusive advisory lock on the state directory for this process.

        Two runners on one state directory interleave writes and double orders.
        The lock is on the directory, not the state file, so it survives the
        atomic replace of state.json. It is released when the process exits.
        """
        if self._lock_fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.parent / ".lock", os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            raise RuntimeError(
                f"state directory {self.path.parent} is locked by another hlbot") from error
        self._lock_fd = fd

    def unlock(self) -> None:
        if self._lock_fd is None:
            return
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        os.close(self._lock_fd)
        self._lock_fd = None

    def load(self, starting_equity: float) -> AccountState:
        if not self.path.exists():
            return AccountState(equity=starting_equity, day_start_equity=starting_equity)
        try:
            return state_from_dict(json.loads(self.path.read_text(encoding="utf-8")))
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError(f"unreadable state {self.path}: {error}") from error

    def save(self, state: AccountState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state_to_dict(state), handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


__all__ = ["StateStore", "ExitReason", "state_to_dict", "state_from_dict"]

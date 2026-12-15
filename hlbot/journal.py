"""Append-only trade journal for paper/live vs backtest drift.

State.json keeps only the last 200 fills and does not record funding or guard
context. The journal is the durable per-trade record: entry/exit, R, guard
state at entry, and funding paid while the position was open.
"""

from __future__ import annotations

import csv
import time
from pathlib import Path
from typing import Any

FIELDS = (
    "closed_at",
    "coin",
    "mode",
    "side",
    "entry_ts",
    "exit_ts",
    "entry_px",
    "exit_px",
    "size",
    "stop",
    "take_profit",
    "risk_distance",
    "exit_reason",
    "pnl",
    "entry_fee",
    "exit_fee",
    "funding_paid",
    "r_multiple",
    "equity_after",
    "guard_consec_losses",
    "guard_day_loss_pct",
    "guard_cooldown_until",
)


def r_multiple(pnl: float, risk_distance: float, size: float) -> float:
    risk = risk_distance * size
    if risk <= 0:
        return 0.0
    return pnl / risk


def row_from_close(
    close: dict[str, Any],
    *,
    coin: str,
    mode: str,
    equity_after: float,
) -> dict[str, Any]:
    size = float(close["size"])
    risk = float(close.get("risk_distance") or 0.0)
    pnl = float(close["pnl"])
    return {
        "closed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "coin": coin,
        "mode": mode,
        "side": close["side"],
        "entry_ts": int(close["entry_ts"]),
        "exit_ts": int(close["exit_ts"]),
        "entry_px": float(close["entry_px"]),
        "exit_px": float(close["exit_px"]),
        "size": size,
        "stop": float(close.get("stop") or 0.0),
        "take_profit": "" if close.get("take_profit") is None else float(close["take_profit"]),
        "risk_distance": risk,
        "exit_reason": close["exit_reason"],
        "pnl": pnl,
        "entry_fee": float(close.get("entry_fee") or 0.0),
        "exit_fee": float(close.get("exit_fee") or 0.0),
        "funding_paid": float(close.get("funding_paid") or 0.0),
        "r_multiple": r_multiple(pnl, risk, size),
        "equity_after": float(equity_after),
        "guard_consec_losses": int(close.get("guard_consec_losses") or 0),
        "guard_day_loss_pct": float(close.get("guard_day_loss_pct") or 0.0),
        "guard_cooldown_until": int(close.get("guard_cooldown_until") or 0),
    }


class TradeJournal:
    def __init__(self, path: Path, *, reset: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if reset or not self.path.exists():
            with open(self.path, "w", newline="", encoding="utf-8") as handle:
                csv.DictWriter(handle, fieldnames=FIELDS).writeheader()

    def append(self, close: dict[str, Any], *, coin: str, mode: str, equity_after: float) -> dict[str, Any]:
        row = row_from_close(close, coin=coin, mode=mode, equity_after=equity_after)
        with open(self.path, "a", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=FIELDS).writerow(row)
            handle.flush()
        return row

    def read(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        with open(self.path, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def summary(self) -> dict[str, Any]:
        rows = self.read()
        if not rows:
            return {"trades": 0, "path": str(self.path)}
        pnls = [float(r["pnl"]) for r in rows]
        rs = [float(r["r_multiple"]) for r in rows]
        funding = [float(r["funding_paid"]) for r in rows]
        wins = sum(1 for p in pnls if p > 0)
        losses = sum(1 for p in pnls if p < 0)
        gross_win = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)
        return {
            "trades": len(rows),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": (wins / len(rows) * 100) if rows else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss else (float("inf") if gross_win else 0.0),
            "sum_pnl": sum(pnls),
            "sum_r": sum(rs),
            "avg_r": sum(rs) / len(rs),
            "sum_funding_paid": sum(funding),
            "path": str(self.path),
        }

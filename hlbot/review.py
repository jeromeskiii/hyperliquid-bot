"""Read-only scorecard over persisted state, for a scheduled review.

Two days of an LLM paper run is vibes unless someone counts: closed trades,
wins/losses, gross vs fees vs funding, expectancy, profit factor, trade
count. On top of the account book this joins ``llm_log.jsonl`` so each trade
carries the model's raw confidence at entry, and the whole LLM section prices
the run (calls, estimated USD) and shows the confidence distribution that
produced it.

Everything here reads files and computes; nothing trades, alerts, or writes.
Fill history is capped at the last 200 entries by the state store, so a long
run reports ``fills_truncated`` rather than silently shrinking the window.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import AccountState

ENTRY_REASON = "entry"


def load_decisions(path: str | Path) -> list[dict]:
    """Read ``llm_log.jsonl``. Missing file or bad lines are skipped."""
    out: list[dict] = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def pair_trades(fills) -> tuple[list[dict], dict | None]:
    """Pair each close fill with the entry that opened it (max one position).

    A close whose entry was lost to the 200-fill cap still counts as a trade,
    with no entry fee attached. The still-open entry, if any, is returned
    separately.
    """
    trades: list[dict] = []
    pending = None
    for f in fills:
        if f.reason == ENTRY_REASON:
            pending = f
            continue
        entry = pending
        pending = None
        trades.append({
            "ts_open": entry.ts if entry else f.ts,
            "ts_close": f.ts,
            "side": f.side.value,
            "size": f.size,
            "entry": entry.price if entry else None,
            "exit": f.price,
            "reason": f.reason,
            "entry_fee": entry.fee if entry else 0.0,
            "close_fee": f.fee,
            "gross": f.pnl + f.fee,          # price PnL, close fee restored
            "net": f.pnl - (entry.fee if entry else 0.0),  # both-side fees out
        })
    return trades, pending


def _match_confidence(decisions: list[dict], candle_ts: int, side: str) -> float | None:
    for d in decisions:
        if d.get("error"):
            continue
        if d.get("candle_ts") == candle_ts and d.get("side") == side:
            conf = d.get("confidence")
            return float(conf) if conf is not None else None
    return None


def scorecard(state: AccountState, decisions: list[dict], start_equity: float,
              mark: float | None = None, llm_min_confidence: float | None = None) -> dict:
    trades, open_entry = pair_trades(state.fills)
    closed = len(trades)
    fees_total = sum(t["entry_fee"] + t["close_fee"] for t in trades) + (
        open_entry.fee if open_entry else 0.0)
    gross_total = sum(t["gross"] for t in trades)
    net_total = sum(t["net"] for t in trades)
    # Whatever equity moved beyond fees and price PnL: funding on paper, and on
    # live also transfers, since equity there is the exchange's number.
    funding_other = (start_equity + gross_total - fees_total) - state.equity

    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] < 0]
    gross_win = sum(t["net"] for t in wins)
    gross_loss = -sum(t["net"] for t in losses)
    if gross_loss > 0:
        profit_factor: float | str = gross_win / gross_loss
    else:
        profit_factor = "inf" if gross_win > 0 else 0.0

    truncated = len(state.fills) >= 200
    if truncated:
        # The equity bridge needs every fill; with history capped away from the
        # window, the residual would silently absorb lost trades.
        funding_other = None

    proposals = [d for d in decisions if not d.get("error")]
    errors = [d for d in decisions if d.get("error")]
    confidences = [float(d["confidence"]) for d in proposals
                   if d.get("side") in ("long", "short") and d.get("confidence") is not None]
    llm: dict[str, Any] = {
        "calls": len(decisions),
        "est_usd": round(sum(float(d.get("est_usd") or 0.0) for d in decisions), 6),
        "in_tokens": sum(int(d.get("in_tokens") or 0) for d in decisions),
        "out_tokens": sum(int(d.get("out_tokens") or 0) for d in decisions),
        "error_calls": len(errors),
        "proposed_side": {
            side: sum(1 for d in proposals if d.get("side") == side)
            for side in ("long", "short", "none")
        },
        "confidences": {
            "n": len(confidences),
            "avg": round(sum(confidences) / len(confidences), 3) if confidences else None,
            "min": min(confidences) if confidences else None,
            "max": max(confidences) if confidences else None,
            "floor": llm_min_confidence,
            "floor_skips": (sum(1 for c in confidences if c < llm_min_confidence)
                            if llm_min_confidence is not None else 0),
        },
    }

    for t in trades:
        t["entry_confidence"] = _match_confidence(decisions, t["ts_open"], t["side"])
        exit_side = "short" if t["side"] == "long" else "long"
        t["exit_confidence"] = _match_confidence(decisions, t["ts_close"], exit_side)

    return {
        "start_equity": round(start_equity, 4),
        "equity": round(state.equity, 4),
        "net_pnl": round(state.equity - start_equity, 4),
        "closed_trades": closed,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / closed * 100, 1) if closed else 0.0,
        "gross_pnl": round(gross_total, 4),
        "fees": round(fees_total, 4),
        "funding_other": None if funding_other is None else round(funding_other, 4),
        "expectancy_usd": round(net_total / closed, 4) if closed else None,
        "profit_factor": profit_factor,
        "avg_win": round(gross_win / len(wins), 4) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 4) if losses else None,
        "open_entry": None if state.position is None else {
            "ts": state.position.opened_ts, "side": state.position.side.value,
            "size": state.position.size, "entry": state.position.entry,
            "fee": round(state.position.entry_fee, 4),
        },
        "unrealized": None if (state.position is None or mark is None) else
        round(state.position.unrealized(mark), 4),
        "state_counters": {"trades": state.trades, "wins": state.wins, "losses": state.losses,
                           "realized_pnl": round(state.realized_pnl, 4),
                           "fees_paid": round(state.fees_paid, 4),
                           "halted": state.halted_reason},
        "fills_truncated": truncated,
        "llm": llm,
        "trades": trades,
    }


__all__ = ["scorecard", "load_decisions", "pair_trades", "ENTRY_REASON"]

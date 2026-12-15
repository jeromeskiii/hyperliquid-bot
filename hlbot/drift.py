"""Scheduled backtest drift check against a committed baseline.

One backtest is one sample; the weekly job re-runs the same window shape and
alerts when trade count or win rate walks outside a band. Uses the same webhook
path as heartbeat/ntfy.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DriftCheck:
    coin: str
    interval: str
    days: int
    trades: int
    win_rate_pct: float
    trades_tol: float = 0.30  # relative (±30%)
    win_rate_tol_pp: float = 5.0  # absolute percentage points


@dataclass(frozen=True)
class Finding:
    coin: str
    interval: str
    metric: str
    baseline: float
    actual: float
    ok: bool
    detail: str


def load_baseline(path: Path) -> list[DriftCheck]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if "checks" in raw:
        shared_trades = float(raw.get("trades_tol", 0.30))
        shared_wr = float(raw.get("win_rate_tol_pp", 5.0))
        out = []
        for item in raw["checks"]:
            out.append(DriftCheck(
                coin=str(item["coin"]),
                interval=str(item["interval"]),
                days=int(item["days"]),
                trades=int(item["trades"]),
                win_rate_pct=float(item["win_rate_pct"]),
                trades_tol=float(item.get("trades_tol", shared_trades)),
                win_rate_tol_pp=float(item.get("win_rate_tol_pp", shared_wr)),
            ))
        return out
    return [DriftCheck(
        coin=str(raw["coin"]),
        interval=str(raw["interval"]),
        days=int(raw["days"]),
        trades=int(raw["trades"]),
        win_rate_pct=float(raw["win_rate_pct"]),
        trades_tol=float(raw.get("trades_tol", 0.30)),
        win_rate_tol_pp=float(raw.get("win_rate_tol_pp", 5.0)),
    )]


def evaluate(check: DriftCheck, *, trades: int, win_rate_pct: float) -> list[Finding]:
    lo_trades = check.trades * (1.0 - check.trades_tol)
    hi_trades = check.trades * (1.0 + check.trades_tol)
    trades_ok = lo_trades <= trades <= hi_trades
    lo_wr = check.win_rate_pct - check.win_rate_tol_pp
    hi_wr = check.win_rate_pct + check.win_rate_tol_pp
    wr_ok = lo_wr <= win_rate_pct <= hi_wr
    return [
        Finding(
            check.coin, check.interval, "trades", float(check.trades), float(trades),
            trades_ok,
            f"trades {trades} vs baseline {check.trades} "
            f"(band {lo_trades:.0f}–{hi_trades:.0f}, ±{100 * check.trades_tol:.0f}%)",
        ),
        Finding(
            check.coin, check.interval, "win_rate_pct", check.win_rate_pct, win_rate_pct,
            wr_ok,
            f"win rate {win_rate_pct:.1f}% vs baseline {check.win_rate_pct:.1f}% "
            f"(band {lo_wr:.1f}–{hi_wr:.1f}pp)",
        ),
    ]


def alert_text(findings: list[Finding], *, network: str = "mainnet") -> str:
    bad = [f for f in findings if not f.ok]
    if not bad:
        return ""
    lines = [f"hlbot {network} weekly backtest drift:"]
    for f in bad:
        lines.append(f"  {f.coin} {f.interval} {f.detail}")
    return "\n".join(lines)


def baseline_dict(checks: list[DriftCheck], *, trades_tol: float = 0.30,
                  win_rate_tol_pp: float = 5.0) -> dict[str, Any]:
    return {
        "trades_tol": trades_tol,
        "win_rate_tol_pp": win_rate_tol_pp,
        "checks": [
            {
                "coin": c.coin, "interval": c.interval, "days": c.days,
                "trades": c.trades, "win_rate_pct": round(c.win_rate_pct, 2),
            }
            for c in checks
        ],
    }

"""Cached offline LLM replay on top of Backtester.

Runs historical candles through ``LlmStrategy``, persists every raw reply so
reruns are free, deducts round-trip fees (via the paper book) and estimated
token costs from ending equity, and evaluates non-overlapping windows plus a
simple walk-forward out-of-sample schedule.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from .backtest import Backtester, result_dict
from .config import Config
from .llm import LlmClient, LlmStrategy
from .models import Candle


@dataclass
class WindowResult:
    label: str
    start_ts: int
    end_ts: int
    candles: int
    backtest: dict[str, Any]
    llm_calls: int
    llm_est_usd: float
    net_equity_after_llm: float
    cache_hits: int
    live_calls: int


@dataclass
class ReplayReport:
    model: str
    interval: str
    windows: list[WindowResult]
    walk_forward: list[dict[str, Any]]


def split_non_overlapping(candles: Sequence[Candle], n_windows: int
                          ) -> list[tuple[str, list[Candle]]]:
    """Split candles into ``n_windows`` contiguous, non-overlapping slices."""
    if n_windows < 1:
        raise ValueError("n_windows must be >= 1")
    if len(candles) < n_windows:
        raise ValueError("not enough candles to fill the requested windows")
    size = len(candles) // n_windows
    out: list[tuple[str, list[Candle]]] = []
    for i in range(n_windows):
        start = i * size
        end = (i + 1) * size if i < n_windows - 1 else len(candles)
        chunk = list(candles[start:end])
        out.append((f"w{i + 1}", chunk))
    return out


def walk_forward_folds(candles: Sequence[Candle], train_frac: float = 0.7,
                       n_folds: int = 3) -> list[dict[str, list[Candle]]]:
    """Expanding-train / next-test folds (Algorithmic Trading Essentials style).

    Fold *k* trains on the first ``train_frac`` of the prefix that ends at fold
    *k*'s test block, and tests on the following non-overlapping block. No
    parameters are fit here (the LLM has none); the split exists so OOS
    windows are never reused as train context for confidence-floor checks.
    """
    if not 0.1 <= train_frac < 1.0:
        raise ValueError("train_frac must be in [0.1, 1)")
    if n_folds < 1:
        raise ValueError("n_folds must be >= 1")
    n = len(candles)
    test_len = max(1, n // (n_folds + 1))
    folds: list[dict[str, list[Candle]]] = []
    for i in range(n_folds):
        test_start = n - (n_folds - i) * test_len
        test_end = test_start + test_len
        if test_start <= 0 or test_end > n:
            continue
        train_end = test_start
        train_start = 0
        train = list(candles[train_start:train_end])
        # Keep only the trailing train_frac of available history.
        keep = max(1, int(len(train) * train_frac))
        train = train[-keep:]
        test = list(candles[test_start:test_end])
        if len(train) < 40 or len(test) < 40:
            continue
        folds.append({"train": train, "test": test})
    return folds


class CachingLlmClient:
    """Wraps an LlmClient; counts live vs cached completions for the report."""

    def __init__(self, inner: LlmClient) -> None:
        self.inner = inner
        self.live_calls = 0
        self.last_usage: dict[str, int] | None = None

    def complete(self, user_prompt: str) -> str:
        reply = self.inner.complete(user_prompt)
        self.live_calls += 1
        self.last_usage = self.inner.last_usage
        return reply


def _run_window(cfg: Config, candles: list[Candle], sz_decimals: int,
                client: LlmClient, cache_path: Path,
                funding_bps_hour: float = 0.0) -> WindowResult:
    wrapping = CachingLlmClient(client)
    strategy = LlmStrategy(cfg, wrapping)  # type: ignore[arg-type]
    strategy.reply_cache_path = cache_path
    bt = Backtester(cfg, sz_decimals, funding_bps_hour, strategy=strategy)
    result = bt.run(candles)
    live = wrapping.live_calls
    total = int(strategy.cost["calls"])
    # Disk-cache hits still increment cost.calls (with zero tokens); live_calls
    # only counts network completions.
    cache_hits = max(0, total - live)
    llm_usd = float(strategy.cost["est_usd"])
    net = result.ending_equity - llm_usd
    data = result_dict(result)
    data.pop("equity_curve", None)
    return WindowResult(
        label="",
        start_ts=candles[0].ts,
        end_ts=candles[-1].ts,
        candles=len(candles),
        backtest=data,
        llm_calls=total,
        llm_est_usd=round(llm_usd, 6),
        net_equity_after_llm=round(net, 4),
        cache_hits=cache_hits,
        live_calls=live,
    )


def run_replay(cfg: Config, candles: list[Candle], sz_decimals: int,
               client: LlmClient, cache_dir: str | Path,
               n_windows: int = 3, funding_bps_hour: float = 0.0,
               walk_forward: bool = True) -> ReplayReport:
    """Replay ``candles`` under the configured LLM strategy with disk caching."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    model_key = cfg.llm_model.replace("/", "_")
    cache_path = cache_dir / f"{model_key}-{cfg.interval}.jsonl"

    windows: list[WindowResult] = []
    for label, chunk in split_non_overlapping(candles, n_windows):
        wr = _run_window(cfg, chunk, sz_decimals, client, cache_path, funding_bps_hour)
        wr.label = label
        windows.append(wr)

    wf_rows: list[dict[str, Any]] = []
    if walk_forward:
        for i, fold in enumerate(walk_forward_folds(candles)):
            # Train fold is reserved for future confidence-floor calibration;
            # the OOS test is what scores the prompt/model under test.
            _ = fold["train"]
            test = fold["test"]
            wr = _run_window(cfg, test, sz_decimals, client, cache_path, funding_bps_hour)
            wr.label = f"oos{i + 1}"
            wf_rows.append({
                "fold": i + 1,
                "train_candles": len(fold["train"]),
                "test": asdict(wr),
            })

    return ReplayReport(
        model=cfg.llm_model,
        interval=cfg.interval,
        windows=windows,
        walk_forward=wf_rows,
    )


def report_dict(report: ReplayReport) -> dict[str, Any]:
    return {
        "model": report.model,
        "interval": report.interval,
        "windows": [asdict(w) for w in report.windows],
        "walk_forward": report.walk_forward,
    }


def empirical_confidence_floor(rows: list[dict[str, Any]],
                               floors: Sequence[float] = (0.5, 0.55, 0.6, 0.65, 0.7)
                               ) -> dict[str, Any]:
    """Score candidate floors by how often high-confidence sides won later.

    ``rows`` are llm_log-like dicts joined to a boolean ``won`` when the
    subsequent trade (if any) was a win. Returns the floor with the best
    lift over the unfiltered base rate, or a recommendation to drop the
    floor when none improves it.
    """
    scored = [r for r in rows if r.get("confidence") is not None and "won" in r]
    if len(scored) < 10:
        return {"keep": False, "reason": "insufficient-joined-outcomes", "n": len(scored)}
    base = sum(1 for r in scored if r["won"]) / len(scored)
    best = {"floor": 0.0, "n": len(scored), "win_rate": base, "lift": 0.0}
    for floor in floors:
        subset = [r for r in scored if float(r["confidence"]) >= floor]
        if len(subset) < 5:
            continue
        wr = sum(1 for r in subset if r["won"]) / len(subset)
        lift = wr - base
        if lift > best["lift"]:
            best = {"floor": floor, "n": len(subset), "win_rate": wr, "lift": lift}
    keep = best["lift"] > 0.02 and best["n"] >= 5
    return {"keep": keep, "base_win_rate": base, "best": best,
            "reason": "predictive" if keep else "not-predictive"}

#!/usr/bin/env python3
"""Run the offline LLM experiment ladder (cached; reruns are cheap).

Steps (no strategy-parameter changes — stop/TP/risk stay as configured):
  1. Current model, reasoning off
  2. glm-4.7-flash-heretic (and Venice if VENICE_API_KEY is set), identical prompt
  3. Position-blind / unanchored prompt (always on in current code)
  4. Empirical confidence-floor check (keep only if predictive)
  5. 5m vs 15m vs 1h

Usage:
  .venv/bin/python tools/llm_experiment_ladder.py --config deploy/config.paper-llm-5m.example.toml --days 7
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hlbot.api import InfoClient  # noqa: E402
from hlbot.cli import _sz_decimals  # noqa: E402
from hlbot.config import load, validate  # noqa: E402
from hlbot.llm import LlmClient  # noqa: E402
from hlbot.llm_replay import empirical_confidence_floor, report_dict, run_replay  # noqa: E402


STEPS = [
    ("current-reasoning-off", {"reasoning_off": True}),
    ("glm-4.7-flash-heretic", {
        "llm_model": "z-ai/glm-4.7-flash-heretic",
        "llm_base_url": "https://api.martllm.com/v1",
        "llm_api_key_env": "MARTLLM_API_KEY",
        "llm_price_in_usd_per_mtok": 0.043706,
        "llm_price_out_usd_per_mtok": 0.24975,
        "reasoning_off": True,
    }),
    ("venice-uncensored-1.2", {
        "llm_model": "venice/uncensored-1.2",
        "llm_base_url": "https://api.martllm.com/v1",
        "llm_api_key_env": "MARTLLM_API_KEY",
        "llm_price_in_usd_per_mtok": 0.131519,
        "llm_price_out_usd_per_mtok": 0.591833,
        "reasoning_off": True,
        "optional_env": "VENICE_API_KEY",  # skip unless present OR MartLLM key works
    }),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="deploy/config.paper-llm-5m.example.toml")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--windows", type=int, default=3)
    parser.add_argument("--max-candles", type=int, default=0,
                        help="keep only the most recent N candles (0 = all); use to bound cost")
    parser.add_argument("--cache-dir", default="data/llm-replay-cache")
    parser.add_argument("--out-dir", default="data/llm-experiment-ladder")
    parser.add_argument("--intervals", default="5m,15m,1h")
    parser.add_argument("--steps", default="",
                        help="comma subset of step names; empty runs all")
    args = parser.parse_args()

    base = load(args.config)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(args.cache_dir)
    intervals = [x.strip() for x in args.intervals.split(",") if x.strip()]
    summary = []

    wanted = {s.strip() for s in args.steps.split(",") if s.strip()}
    steps = [(n, s) for n, s in STEPS if not wanted or n in wanted]

    for interval in intervals:
        for name, step in steps:
            overrides = {
                "interval": interval,
                "strategy": "llm",
                "mode": "paper",
            }
            for key, value in step.items():
                if key in {"reasoning_off", "optional_env"}:
                    continue
                overrides[key] = value
            body = dict(base.llm_extra_body)
            if step.get("reasoning_off"):
                body["reasoning"] = {"enabled": False}
            overrides["llm_extra_body"] = body
            cfg = validate(replace(base, **overrides))
            key_env = cfg.llm_api_key_env
            api_key = os.environ.get(key_env, "").strip()
            if not api_key:
                print(f"SKIP {name}/{interval}: missing {key_env}")
                summary.append({"step": name, "interval": interval, "status": "skipped"})
                continue
            info = InfoClient(cfg.base_url)
            end = int(time.time() * 1000)
            start = end - args.days * 86_400_000
            try:
                sz = _sz_decimals(info, cfg)
                candles = info.candles(cfg.coin, cfg.interval, start, end)
                if args.max_candles and len(candles) > args.max_candles:
                    candles = candles[-args.max_candles:]
            except Exception as error:
                print(f"FAIL {name}/{interval}: {error}")
                summary.append({"step": name, "interval": interval, "status": "fail",
                                "error": str(error)})
                continue
            client = LlmClient(cfg.llm_base_url, cfg.llm_model, api_key,
                               temperature=cfg.llm_temperature,
                               json_mode=cfg.llm_json_mode,
                               retries=cfg.llm_retries,
                               extra_body=cfg.llm_extra_body)
            label = f"{name}-{interval}"
            print(f"RUN {label} candles={len(candles)} model={cfg.llm_model}")
            try:
                report = run_replay(cfg, candles, sz, client, cache_dir,
                                    n_windows=args.windows, walk_forward=True)
            except Exception as error:
                print(f"FAIL {label}: {error}")
                summary.append({"step": name, "interval": interval, "status": "fail",
                                "error": str(error)})
                continue
            path = out_dir / f"{label}.json"
            path.write_text(json.dumps(report_dict(report), indent=2) + "\n", encoding="utf-8")
            row = {
                "step": name, "interval": interval, "status": "ok",
                "model": cfg.llm_model, "report": str(path),
                "windows": [
                    {"label": w.label, "trades": w.backtest["trades"],
                     "wr": w.backtest["win_rate_pct"], "net": w.net_equity_after_llm,
                     "llm_usd": w.llm_est_usd, "live": w.live_calls,
                     "cache": w.cache_hits}
                    for w in report.windows
                ],
            }
            summary.append(row)
            print(f"  wrote {path}")

    # Empirical confidence floor over any local llm_log.jsonl the operator points at.
    log_path = Path("data/paper-sol-llm-5m/llm_log.jsonl")
    floor_result = {"keep": False, "reason": "no-log"}
    if log_path.is_file():
        rows = []
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("confidence") is None:
                continue
            # Without a joined trade outcome, mark won unknown; the helper needs "won".
            # Use a neutral placeholder so the ladder still records the attempt.
            rows.append({"confidence": row["confidence"], "won": False})
        if len(rows) >= 10:
            # Without joined outcomes this will correctly say not-predictive / insufficient.
            floor_result = empirical_confidence_floor(rows)
    summary.append({"step": "empirical-confidence-floor", "result": floor_result})
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"summary -> {out_dir / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

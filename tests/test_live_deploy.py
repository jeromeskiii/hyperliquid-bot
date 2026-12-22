"""Hermetic checks for the live 4h EMA SOL deploy templates and launcher."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hlbot.config import load

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "run-live-4h-ema.sh"
CONFIG_TEMPLATE = ROOT / "deploy" / "config.live-4h-ema.example.toml"
HEARTBEAT_TEMPLATE = ROOT / "deploy" / "com.hlbot.heartbeat.plist.template"
README = ROOT / "README.md"
RESULTS_DOC = ROOT / "docs" / "4h-ema-results.md"


def _preflight_code() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"\.venv/bin/python - <<'PY'\n(.*?)\nPY\n", text, re.S)
    assert match, "preflight heredoc not found"
    return match.group(1)


def _run_preflight(tmp_path: Path, data_config: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "deploy").mkdir(exist_ok=True)
    shutil.copy(CONFIG_TEMPLATE, tmp_path / "deploy" / CONFIG_TEMPLATE.name)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "config.live-4h-ema-sol.toml").write_text(data_config, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-c", _preflight_code()],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_config_templates_ship_without_live_webhook():
    for path in sorted((ROOT / "deploy").glob("config.*.example.toml")):
        cfg = load(path)
        assert cfg.alert_webhook == "", f"{path.name} must not ship a live endpoint"
        assert "ntfy.sh/" not in path.read_text(encoding="utf-8")


def test_live_example_config_matches_frozen_profile():
    cfg = load(CONFIG_TEMPLATE)
    assert (cfg.network, cfg.mode, cfg.coin, cfg.strategy, cfg.interval) == (
        "mainnet", "live", "SOL", "ema", "4h")
    assert (cfg.ema_fast, cfg.ema_slow, cfg.trend_ema, cfg.atr_period) == (12, 48, 200, 14)
    assert (cfg.stop_atr, cfg.take_profit_r) == (2.0, 2.0)
    assert cfg.require_trend_filter and cfg.allow_short and not cfg.reverse_exit
    assert cfg.paper_adx_min == 0.0 and cfg.paper_breakout_bars == 0 and cfg.paper_trailing_atr == 0.0
    assert cfg.risk_per_trade_pct == 1.5
    assert cfg.max_leverage == 3.0 and cfg.max_notional_pct == 50.0
    assert cfg.daily_loss_limit_pct == 3.0 and cfg.max_consecutive_losses == 3
    assert cfg.use_isolated_margin and cfg.confirm_mainnet and not cfg.close_on_exit


def test_live_preflight_accepts_template_with_untracked_webhook(tmp_path):
    data = CONFIG_TEMPLATE.read_text(encoding="utf-8").replace(
        'alert_webhook = ""', 'alert_webhook = "https://ntfy.sh/test-topic"')
    result = _run_preflight(tmp_path, data)
    assert result.returncode == 0, result.stderr


def test_live_preflight_rejects_any_strategy_or_risk_drift(tmp_path):
    base = CONFIG_TEMPLATE.read_text(encoding="utf-8").replace(
        'alert_webhook = ""', 'alert_webhook = "https://ntfy.sh/test-topic"')
    mutations = [
        ("network", 'network = "mainnet"', 'network = "testnet"'),
        ("stop_atr", "stop_atr = 2.0", "stop_atr = 0.5"),
        ("take_profit_r", "take_profit_r = 2.0", "take_profit_r = 9.0"),
        ("atr_period", "atr_period = 14", "atr_period = 5"),
        ("allow_short", "allow_short = true", "allow_short = false"),
        ("use_isolated_margin", "use_isolated_margin = true", "use_isolated_margin = false"),
        ("daily_loss_limit_pct", "daily_loss_limit_pct = 3.0", "daily_loss_limit_pct = 50.0"),
        ("max_notional_pct", "max_notional_pct = 50.0", "max_notional_pct = 1000.0"),
        ("risk_per_trade_pct", "risk_per_trade_pct = 1.5", "risk_per_trade_pct = 2.0"),
        ("confirm_mainnet", "confirm_mainnet = true", "confirm_mainnet = false"),
        ("close_on_exit", "close_on_exit = false", "close_on_exit = true"),
        ("max_leverage", "max_leverage = 3.0", "max_leverage = 2.0"),
        ("cooldown_minutes", "cooldown_minutes = 60", "cooldown_minutes = 0"),
    ]
    for field, old, new in mutations:
        assert old in base, f"template missing {old!r}"
        result = _run_preflight(tmp_path, base.replace(old, new, 1))
        assert result.returncode != 0, f"preflight accepted drifted {field}"
        assert field in result.stderr, result.stderr


def test_live_launcher_missing_config_refuses_before_python(tmp_path):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    shutil.copy(SCRIPT, deploy / SCRIPT.name)
    result = subprocess.run(
        ["/bin/sh", str(deploy / SCRIPT.name), "--once"],
        cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 78, result.stderr
    assert "missing data/config.live-4h-ema-sol.toml" in result.stderr


def test_live_launcher_is_executable_and_refuses_bad_args():
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run(
        [str(SCRIPT), "--bogus"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 64
    assert "only --once is accepted" in result.stderr


def test_heartbeat_template_parameterizes_data_dir():
    text = HEARTBEAT_TEMPLATE.read_text(encoding="utf-8")
    assert "__DATA_DIR__" in text
    assert "<string>data/live3</string>" not in text


def test_live_deploy_docs_cover_provisioning_heartbeat_and_rollback():
    readme = README.read_text(encoding="utf-8")
    assert "cp deploy/config.live-4h-ema.example.toml data/config.live-4h-ema-sol.toml" in readme
    assert "hlbot halt --data-dir data/live-4h-ema-sol" in readme
    assert "__DATA_DIR__" in readme
    assert "Live trading stays halted (`data/live3/KILL`) and flat until completed." not in readme
    results = RESULTS_DOC.read_text(encoding="utf-8")
    assert "Live deployment" in results
    assert "data/live-4h-ema-sol" in results

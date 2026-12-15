from __future__ import annotations

import json

from hlbot.drift import DriftCheck, alert_text, evaluate, load_baseline


def test_evaluate_inside_band():
    check = DriftCheck("BTC", "15m", 90, trades=200, win_rate_pct=25.0)
    findings = evaluate(check, trades=210, win_rate_pct=27.0)
    assert all(f.ok for f in findings)


def test_evaluate_trade_count_drift():
    check = DriftCheck("BTC", "15m", 90, trades=200, win_rate_pct=25.0, trades_tol=0.30)
    findings = evaluate(check, trades=50, win_rate_pct=25.0)
    by = {f.metric: f for f in findings}
    assert by["trades"].ok is False
    assert by["win_rate_pct"].ok is True


def test_evaluate_win_rate_drift():
    check = DriftCheck("ETH", "15m", 90, trades=200, win_rate_pct=25.0, win_rate_tol_pp=5.0)
    findings = evaluate(check, trades=200, win_rate_pct=10.0)
    by = {f.metric: f for f in findings}
    assert by["win_rate_pct"].ok is False
    assert by["trades"].ok is True


def test_alert_text_only_lists_failures():
    check = DriftCheck("SOL", "15m", 90, trades=100, win_rate_pct=30.0)
    findings = evaluate(check, trades=20, win_rate_pct=30.0)
    text = alert_text(findings)
    assert "weekly backtest drift" in text
    assert "SOL" in text
    assert "trades" in text


def test_load_baseline_checks_array(tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({
        "trades_tol": 0.25,
        "win_rate_tol_pp": 4.0,
        "checks": [
            {"coin": "BTC", "interval": "15m", "days": 90, "trades": 100, "win_rate_pct": 20.0},
            {"coin": "ETH", "interval": "15m", "days": 90, "trades": 110, "win_rate_pct": 22.0},
        ],
    }))
    checks = load_baseline(path)
    assert len(checks) == 2
    assert checks[0].trades_tol == 0.25
    assert checks[1].coin == "ETH"

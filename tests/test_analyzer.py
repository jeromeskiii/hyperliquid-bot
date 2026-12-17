from __future__ import annotations

import pytest

from hlbot.cli import build_parser, cmd_analyze


def test_cli_registers_analyze_command():
    args = build_parser().parse_args(["analyze", "0x" + "a" * 40])
    assert args.func is cmd_analyze
    assert args.wallet == "0x" + "a" * 40
    assert args.max_trades == 100_000
    assert args.no_momentum is False
    assert args.no_twap is False
    assert args.refresh is False


def test_episode_reconstruction_closed_long():
    pd = pytest.importorskip("pandas")
    pytest.importorskip("numpy")
    pytest.importorskip("requests")
    from hlbot import analyzer

    fills = pd.DataFrame([
        {
            "coin": "BTC", "side": "B", "sz": 1.0, "startPosition": 0.0,
            "px": 100.0, "time": 1000, "closedPnl": 0.0, "fee": 0.05,
            "notional": 100.0, "is_spot": False,
        },
        {
            "coin": "BTC", "side": "A", "sz": 1.0, "startPosition": 1.0,
            "px": 110.0, "time": 2000, "closedPnl": 10.0, "fee": 0.05,
            "notional": 110.0, "is_spot": False,
        },
    ])

    closed, open_trades, mismatches = analyzer.reconstruct_episodes(fills)

    assert mismatches == 0
    assert len(closed) == 1
    assert open_trades.empty
    trade = closed.iloc[0]
    assert trade["coin"] == "BTC"
    assert trade["side"] == "long"
    assert trade["pnl"] == pytest.approx(10.0)
    assert trade["fees"] == pytest.approx(0.10)
    assert trade["net"] == pytest.approx(9.90)


def test_run_empty_fills_raises_and_honors_dirs(tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("numpy")
    pytest.importorskip("requests")
    from hlbot import analyzer

    args = analyzer.build_parser().parse_args([
        "0x" + "b" * 40,
        "--data-dir", str(tmp_path / "cache"),
        "--report-dir", str(tmp_path / "reports"),
    ])
    monkeypatch.setattr(analyzer, "make_session", lambda: object())
    monkeypatch.setattr(analyzer, "load_fills", lambda *a, **k: (pd.DataFrame(), False))

    with pytest.raises(RuntimeError, match="No fills returned"):
        analyzer.run(args)

    assert analyzer.DATA_DIR == tmp_path / "cache"
    assert analyzer.REPORT_DIR == tmp_path / "reports"

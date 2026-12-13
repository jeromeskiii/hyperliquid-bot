from __future__ import annotations

from pathlib import Path

from hlbot.cli import main


def test_init_writes_config_and_refuses_overwrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    cfg = tmp_path / "config.toml"
    assert cfg.is_file()
    assert "risk_per_trade_pct" in cfg.read_text()
    assert main(["init"]) == 1
    assert main(["init", "--force"]) == 0


def test_halt_resume_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    data = tmp_path / "data"
    assert main(["halt", "--data-dir", str(data)]) == 0
    assert (data / "KILL").is_file()
    assert main(["resume", "--data-dir", str(data)]) == 0
    assert not (data / "KILL").exists()
    assert main(["status", "--data-dir", str(data)]) == 1


def test_missing_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["status"]) == 1


def test_example_config_is_valid():
    from hlbot.config import load

    root = Path(__file__).resolve().parent.parent
    cfg = load(root / "config.example.toml")
    assert cfg.mode == "paper"
    assert cfg.network == "mainnet"

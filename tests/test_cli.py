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


def test_transfer_calls_sdk(tmp_path, monkeypatch):
    from eth_account import Account

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    key = Account.create().key.hex()
    monkeypatch.setenv("HL_PRIVATE_KEY", key)
    calls = {}

    class Ex:
        def __init__(self, wallet, base_url=None, account_address=None):
            calls["address"] = account_address
        def usd_class_transfer(self, amount, to_perp):
            calls["call"] = (amount, to_perp)
            return {"status": "ok"}

    monkeypatch.setattr("hyperliquid.exchange.Exchange", Ex)
    assert main(["transfer", "--amount", "5", "--to", "perp"]) == 0
    assert calls["call"] == (5.0, True)
    assert calls["address"]
    assert main(["transfer", "--amount", "0"]) == 1

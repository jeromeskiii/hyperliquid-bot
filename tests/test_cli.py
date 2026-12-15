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


def test_resume_clears_a_state_halt(tmp_path, monkeypatch):
    from hlbot.state import StateStore

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    data = tmp_path / "data"
    store = StateStore(data / "state.json")
    state = store.load(1_000.0)
    state.halted_reason = "position mismatch: local long 1 vs exchange flat"
    store.save(state)

    assert main(["resume", "--data-dir", str(data)]) == 0
    assert store.load(1_000.0).halted_reason is None


def test_run_accepts_an_address_override():
    from hlbot.cli import build_parser

    args = build_parser().parse_args(["run", "--address", "0x" + "1" * 40])
    assert args.address == "0x" + "1" * 40


def test_missing_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["status"]) == 1


def test_example_config_is_valid():
    from hlbot.config import load

    root = Path(__file__).resolve().parent.parent
    cfg = load(root / "config.example.toml")
    assert cfg.mode == "paper"
    assert cfg.network == "mainnet"


def test_doctor_live_exit_code_tracks_signer_acceptance(tmp_path, monkeypatch):
    from eth_account import Account

    from hlbot.api import Asset

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    (tmp_path / "config.toml").write_text(
        (tmp_path / "config.toml").read_text().replace('mode = "paper"', 'mode = "live"'))
    key = Account.create().key.hex()
    monkeypatch.setenv("HL_PRIVATE_KEY", key)
    owner = "0x" + "1" * 40  # distinct account, so the API-wallet probe runs

    class Info:
        def __init__(self, base_url): pass
        def close(self): pass
        def meta(self): return {"BTC": Asset("BTC", 5, 50)}
        def mid(self, coin): return 100.0
        def spread_bps(self, coin): return 1.0
        def extra_agents(self, address): return []
        def user_state(self, address):
            return {"assetPositions": [], "marginSummary": {"accountValue": "0", "withdrawable": "0"}}
        def spot_state(self, address): return {"balances": []}
        def open_orders(self, address): return []
        def user_abstraction(self, address): return "default"

    attempts = []

    class Exchange:
        def __init__(self, wallet, base_url=None, account_address=None):
            self.address = account_address
        def update_leverage(self, lev, coin, is_cross):
            attempts.append(account_address := self.address)
            if monkeypatch.attr_holder.get("reject"):
                return {"status": "err", "response": "not approved"}
            return {"status": "ok"}

    monkeypatch.attr_holder = {}
    monkeypatch.setattr("hlbot.cli.InfoClient", Info)
    monkeypatch.setattr("hyperliquid.exchange.Exchange", Exchange)
    argv = ["doctor", "--live", "--address", owner]
    assert main(argv) == 0
    assert attempts == [owner]
    monkeypatch.attr_holder["reject"] = True
    assert main(argv) == 1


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


def test_run_once_exit_code_reflects_api_failure_and_success(tmp_path, monkeypatch):
    import json
    import time

    from hlbot.api import ApiError, Asset
    from hlbot.models import Candle

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    data = tmp_path / "data"
    mode = {"behavior": "api-error"}
    now_ms = int(time.time() * 1000)

    class Info:
        def __init__(self, base_url): pass
        def close(self): pass
        def meta(self): return {"BTC": Asset("BTC", 5, 50)}
        def mid(self, coin): return 100.0
        def spread_bps(self, coin): return 1.0
        def funding(self, coin): return 0.0
        def candles(self, coin, interval, start, end):
            if mode["behavior"] == "api-error":
                raise ApiError("synthetic outage")
            if mode["behavior"] == "no-candles":
                return []
            step = 900_000
            last = now_ms - step
            return [Candle(last - step * i, 100.0, 100.4, 99.6, 100.0) for i in range(60, -1, -1)]

    monkeypatch.setattr("hlbot.cli.InfoClient", Info)

    # API outage: exits nonzero and preserves diagnostic error in status.json.
    assert main(["run", "--once", "--data-dir", str(data)]) == 1
    status = json.loads((data / "status.json").read_text())
    assert status["error"] == "synthetic outage"

    # Empty candle response: exits nonzero and preserves diagnostic error.
    mode["behavior"] = "no-candles"
    assert main(["run", "--once", "--data-dir", str(data)]) == 1
    status = json.loads((data / "status.json").read_text())
    assert status["error"] == "no candles"

    # Negative control: normal one-shot decision exits 0 with no error.
    mode["behavior"] = "ok"
    assert main(["run", "--once", "--data-dir", str(data)]) == 0
    status = json.loads((data / "status.json").read_text())
    assert status["error"] is None

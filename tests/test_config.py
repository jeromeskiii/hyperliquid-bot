from __future__ import annotations

import os
import stat

import pytest

from hlbot.config import Config, ConfigError, load, load_private_key, validate


def write(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_defaults_validate():
    assert validate(Config()).coin == "BTC"


def test_active_coins_falls_back_to_coin():
    from hlbot.config import active_coins

    assert active_coins(validate(Config(coin="SOL"))) == ("SOL",)
    assert active_coins(validate(Config(coin="BTC", coins=("BTC", "ETH", "SOL")))) == (
        "BTC", "ETH", "SOL")


def test_coins_list_loads_from_toml(tmp_path):
    path = write(tmp_path, 'coin = "BTC"\ncoins = ["BTC", "ETH"]\n')
    cfg = load(path)
    assert cfg.coins == ("BTC", "ETH")


def test_rejects_unknown_key(tmp_path):
    with pytest.raises(ConfigError, match="unknown config key"):
        load(write(tmp_path, "coin = 'BTC'\nnope = 1\n"))


@pytest.mark.parametrize("line", [
    "ema_fast = 50",
    "max_leverage = 0",
    "interval = '7m'",
    "risk_per_trade_pct = 20",
    "min_notional_usd = 5",
    "poll_seconds = 1",
])
def test_rejects_bad_values(tmp_path, line):
    with pytest.raises(ConfigError):
        load(write(tmp_path, line + "\n"))


def test_network_urls():
    assert validate(Config(network="testnet")).base_url.startswith("https://api.hyperliquid-testnet")
    assert validate(Config(network="mainnet")).base_url == "https://api.hyperliquid.xyz"


def test_key_precedence_env_then_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HL_PRIVATE_KEY", "0x" + "1" * 64)
    assert load_private_key() == "0x" + "1" * 64
    monkeypatch.delenv("HL_PRIVATE_KEY")
    path = tmp_path / "key"
    path.write_text("0x" + "2" * 64 + "\n")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert load_private_key(path).endswith("2" * 64)


def test_key_file_must_be_0600(tmp_path, monkeypatch):
    monkeypatch.delenv("HL_PRIVATE_KEY", raising=False)
    path = tmp_path / "key"
    path.write_text("secret")
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="0600"):
        load_private_key(path)


def test_missing_key(monkeypatch):
    monkeypatch.delenv("HL_PRIVATE_KEY", raising=False)
    with pytest.raises(ConfigError, match="no private key"):
        load_private_key()


def test_account_address_validation(tmp_path):
    good = "0x714f7FB06D3FC4a3C1f1e624D48B042DfeAD1a95"
    assert load(write(tmp_path, f"account_address = '{good}'\n")).account_address == good
    with pytest.raises(ConfigError, match="account_address"):
        load(write(tmp_path, "account_address = '0x1234'\n"))

"""Validated configuration loaded from TOML.

The bot refuses to start on an unknown key or an out-of-range value, so a typo
cannot silently change risk. Secrets never live in the config file; the private
key comes from the environment or a mode-0600 key file.
"""

from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

INTERVALS = {
    "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "8h", "12h", "1d", "3d", "1w", "1M",
}
NETWORKS = {"mainnet", "testnet"}
MODES = {"paper", "live"}
STRATEGIES = {"ema", "llm"}
BIAS_SOURCES = {"off", "builtin", "file"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    network: str = "mainnet"
    mode: str = "paper"
    coin: str = "BTC"
    account_address: str = ""
    interval: str = "15m"
    ema_fast: int = 12
    ema_slow: int = 48
    trend_ema: int = 200
    require_trend_filter: bool = True
    allow_short: bool = True
    # An opposite proposal closes/reverses a held position. Default off: at
    # small size opposite-signal exits were 4 losers of 5 in paper, they pay a
    # second round of fees, and on live they bill LLM calls just to churn.
    # Exits are the exchange-side stop/take-profit unless this is enabled.
    reverse_exit: bool = False
    atr_period: int = 14
    stop_atr: float = 2.0
    take_profit_r: float = 1.5
    equity_usd: float = 10_000.0
    risk_per_trade_pct: float = 0.5
    max_leverage: float = 3.0
    max_notional_pct: float = 50.0
    min_notional_usd: float = 11.0
    daily_loss_limit_pct: float = 3.0
    daily_new_entry_limit: int = 0  # paper only; 0 disables
    paper_adx_min: float = 0.0     # 0 disables ADX and directional EMA gate
    paper_adx_period: int = 14
    paper_breakout_bars: int = 0  # 0 disables prior-high/low breakout gate
    paper_swing_lookback: int = 0  # 0 omits prior high/low prompt context
    paper_htf_multiple: int = 0   # 0 omits higher-timeframe trend; N = N base bars per HTF bar
    paper_htf_ema: int = 20       # EMA period on the aggregated higher-timeframe closes
    paper_trailing_atr: float = 0.0  # 0 disables; ratchets the stop to close -/+ N ATR
    max_consecutive_losses: int = 3
    cooldown_minutes: int = 60
    slippage_bps: float = 5.0
    taker_fee_bps: float = 4.5
    maker_fee_bps: float = 1.5
    max_spread_bps: float = 5.0
    poll_seconds: int = 15
    use_isolated_margin: bool = True
    confirm_mainnet: bool = True
    close_on_exit: bool = False
    alert_webhook: str = ""
    # LLM strategy (strategy = "llm"): the model proposes a side per closed
    # candle; sizing, stops and guards stay with the risk module.
    strategy: str = "ema"
    llm_base_url: str = "https://api.martllm.com/v1"
    llm_model: str = "deepseek/deepseek-v4.1-flash-uncensored"
    llm_api_key_env: str = "MARTLLM_API_KEY"
    llm_temperature: float = 0.2
    llm_json_mode: bool = False   # response_format json_object; off for models that reject it
    # Floor on the model's self-reported confidence. Measured over 235
    # proposals it never fired (confidence sits in a narrow band) and tested
    # not predictive, so 0 (disabled) is the recommended setting; selection is
    # the deterministic entry gate's job. 0 disables.
    llm_min_confidence: float = 0.6
    # Retries for failures that are safe to repeat: connection errors before
    # a response, and HTTP 429/5xx. Timeouts are not retried (the call may
    # already have been billed). A stale certifi path is not retried either;
    # that path is fixed for the life of the process. Set 0 to disable retries.
    llm_retries: int = 2
    # Model-specific fields merged into every request. Core fields (model,
    # messages, temperature) win, so this cannot replace the prompt.
    # llm_extra_body = {reasoning = {enabled = false}} stops paying for
    # reasoning traces as output tokens.
    llm_extra_body: dict = field(default_factory=dict)
    # Reference prices for the per-call cost estimate in llm_log.jsonl,
    # USD per million tokens. The gateway reprices, so these are an
    # accounting aid, not a bill; 0 logs tokens with a zero estimate.
    # Read them off GET /v1/models pricing so the estimate is not fiction.
    llm_price_in_usd_per_mtok: float = 0.0
    llm_price_out_usd_per_mtok: float = 0.0
    # Soft daily cap on estimated LLM spend (UTC day). 0 disables. When the
    # running estimate reaches the cap, the engine skips further LLM calls
    # for that day (stops/TP still fire; no new proposals are bought).
    llm_daily_spend_cap_usd: float = 0.0
    # Number of recent closed trades (with their outcomes, confidence and
    # thesis) shown to the model so it can learn from its own record. 0 omits
    # trade history from the prompt.
    llm_history_trades: int = 10
    # Bias desk: a slow higher-timeframe read (bias/regime/confidence/catalysts)
    # shown to the entry model as context only; it never gates or sizes.
    # "builtin" asks the LLM from 4h/1d candles + funding/OI; "file" only reads
    # <data-dir>/bias.json written by an external process. "off" omits it.
    bias_source: str = "off"
    bias_refresh_minutes: int = 240   # builtin: regenerate when older than this
    bias_max_age_minutes: int = 720   # a read older than this is not shown

    @property
    def base_url(self) -> str:
        if self.network == "testnet":
            return "https://api.hyperliquid-testnet.xyz"
        return "https://api.hyperliquid.xyz"

    @property
    def ws_url(self) -> str:
        if self.network == "testnet":
            return "wss://api.hyperliquid-testnet.xyz/ws"
        return "wss://api.hyperliquid.xyz/ws"


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def validate(cfg: Config) -> Config:
    _check(cfg.network in NETWORKS, f"network must be one of {sorted(NETWORKS)}")
    _check(cfg.mode in MODES, f"mode must be one of {sorted(MODES)}")
    _check(bool(cfg.coin.strip()), "coin is required")
    _check(cfg.interval in INTERVALS, f"interval must be one of {sorted(INTERVALS)}")
    _check(not cfg.account_address or bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", cfg.account_address)),
           "account_address must be 0x followed by 40 hex characters")
    _check(2 <= cfg.ema_fast < cfg.ema_slow <= 1000, "require 2 <= ema_fast < ema_slow <= 1000")
    _check(cfg.trend_ema >= cfg.ema_slow, "trend_ema must be >= ema_slow")
    _check(cfg.atr_period >= 2, "atr_period must be >= 2")
    _check(cfg.stop_atr > 0, "stop_atr must be > 0")
    _check(cfg.take_profit_r >= 0, "take_profit_r must be >= 0")
    _check(cfg.equity_usd > 0, "equity_usd must be > 0")
    _check(0 < cfg.risk_per_trade_pct <= 10, "risk_per_trade_pct must be in (0, 10]")
    _check(0 < cfg.max_leverage <= 50, "max_leverage must be in (0, 50]")
    _check(0 < cfg.max_notional_pct <= 1000, "max_notional_pct must be in (0, 1000]")
    _check(cfg.min_notional_usd >= 10, "min_notional_usd must be >= 10")
    _check(0 < cfg.daily_loss_limit_pct <= 100, "daily_loss_limit_pct must be in (0, 100]")
    _check(type(cfg.daily_new_entry_limit) is int and cfg.daily_new_entry_limit >= 0,
           "daily_new_entry_limit must be a non-negative integer")
    _check(0 <= cfg.paper_adx_min < 100, "paper_adx_min must be in [0, 100)")
    _check(type(cfg.paper_adx_period) is int and 2 <= cfg.paper_adx_period <= 1000,
           "paper_adx_period must be an integer in [2, 1000]")
    _check(type(cfg.paper_breakout_bars) is int and 0 <= cfg.paper_breakout_bars <= 1000,
           "paper_breakout_bars must be an integer in [0, 1000]")
    _check(type(cfg.paper_swing_lookback) is int and 0 <= cfg.paper_swing_lookback <= 1000,
           "paper_swing_lookback must be an integer in [0, 1000]")
    _check(type(cfg.paper_htf_multiple) is int and 0 <= cfg.paper_htf_multiple <= 100,
           "paper_htf_multiple must be an integer in [0, 100]")
    _check(type(cfg.paper_htf_ema) is int and 2 <= cfg.paper_htf_ema <= 500,
           "paper_htf_ema must be an integer in [2, 500]")
    _check(math.isfinite(cfg.paper_trailing_atr) and cfg.paper_trailing_atr >= 0,
           "paper_trailing_atr must be finite and >= 0")
    _check(cfg.mode == "paper" or (cfg.daily_new_entry_limit == 0 and cfg.paper_trailing_atr == 0),
           "daily_new_entry_limit and paper_trailing_atr are paper-only")
    _check(cfg.max_consecutive_losses >= 1, "max_consecutive_losses must be >= 1")
    _check(cfg.cooldown_minutes >= 0, "cooldown_minutes must be >= 0")
    _check(0 <= cfg.slippage_bps <= 200, "slippage_bps must be in [0, 200]")
    _check(0 <= cfg.taker_fee_bps <= 100, "taker_fee_bps must be in [0, 100]")
    _check(0 <= cfg.maker_fee_bps <= 100, "maker_fee_bps must be in [0, 100]")
    _check(0 <= cfg.max_spread_bps <= 500, "max_spread_bps must be in [0, 500]")
    _check(cfg.poll_seconds >= 3, "poll_seconds must be >= 3")
    _check(not cfg.alert_webhook or bool(re.fullmatch(r"https?://\S+", cfg.alert_webhook)),
           "alert_webhook must be an http(s) URL or empty")
    _check(cfg.strategy in STRATEGIES, f"strategy must be one of {sorted(STRATEGIES)}")
    _check(0.0 <= cfg.llm_temperature <= 2.0, "llm_temperature must be in [0, 2]")
    _check(isinstance(cfg.reverse_exit, bool), "reverse_exit must be a boolean")
    _check(0.0 <= cfg.llm_min_confidence <= 1.0,
           "llm_min_confidence must be in [0, 1]; 0 disables the floor")
    _check(cfg.llm_retries >= 0, "llm_retries must be >= 0")
    _check(isinstance(cfg.llm_extra_body, dict), "llm_extra_body must be a TOML table")
    _check(cfg.llm_price_in_usd_per_mtok >= 0, "llm_price_in_usd_per_mtok must be >= 0")
    _check(cfg.llm_price_out_usd_per_mtok >= 0, "llm_price_out_usd_per_mtok must be >= 0")
    _check(cfg.llm_daily_spend_cap_usd >= 0, "llm_daily_spend_cap_usd must be >= 0")
    _check(0 <= cfg.llm_history_trades <= 100, "llm_history_trades must be in [0, 100]")
    _check(cfg.bias_source in BIAS_SOURCES, f"bias_source must be one of {sorted(BIAS_SOURCES)}")
    _check(type(cfg.bias_refresh_minutes) is int and 15 <= cfg.bias_refresh_minutes <= 10_080,
           "bias_refresh_minutes must be an integer in [15, 10080]")
    _check(type(cfg.bias_max_age_minutes) is int
           and cfg.bias_refresh_minutes <= cfg.bias_max_age_minutes <= 20_160,
           "bias_max_age_minutes must be an integer in [bias_refresh_minutes, 20160]")
    _check(cfg.bias_source == "off" or cfg.strategy == "llm",
           "bias_source needs strategy = 'llm'")
    if cfg.strategy == "llm":
        _check(bool(re.fullmatch(r"https?://\S+", cfg.llm_base_url)),
               "llm_base_url must be an http(s) URL")
        _check(bool(cfg.llm_model.strip()), "llm_model is required when strategy = 'llm'")
        _check(bool(cfg.llm_api_key_env.strip()), "llm_api_key_env is required when strategy = 'llm'")
    return cfg


def load(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    known = {f.name for f in fields(Config)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"unknown config key(s): {', '.join(unknown)}")
    return validate(Config(**raw))


def load_private_key(key_file: str | Path | None = None) -> str:
    """Environment first, then an explicit mode-0600 key file."""
    env = os.environ.get("HL_PRIVATE_KEY", "").strip()
    if env:
        return env
    if key_file:
        path = Path(key_file).expanduser()
        _check(path.is_file(), f"key file not found: {path}")
        if path.stat().st_mode & 0o077:
            raise ConfigError(f"key file {path} must be mode 0600 (chmod 600)")
        key = path.read_text(encoding="utf-8").strip()
        if key:
            return key
    raise ConfigError("no private key: set HL_PRIVATE_KEY or pass --key-file (mode 0600)")

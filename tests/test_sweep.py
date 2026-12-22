from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import sweep  # noqa: E402
from hlbot.backtest import Backtester  # noqa: E402
from hlbot.config import Config  # noqa: E402
from hlbot.indicators import adx  # noqa: E402
from hlbot.models import Candle  # noqa: E402


def make_candles(n: int = 500, start: float = 100.0) -> list[Candle]:
    out: list[Candle] = []
    price = start
    for i in range(n):
        phase = (i // 35) % 3
        drift = 0.004 if phase == 0 else (-0.0045 if phase == 1 else 0.001)
        wiggle = ((i * 7) % 11 - 5) * 0.0009
        nxt = max(1.0, price * (1.0 + drift + wiggle))
        hi = max(price, nxt) * 1.003
        lo = min(price, nxt) * 0.997
        out.append(Candle(i * 3_600_000, price, hi, lo, nxt, 100.0))
        price = nxt
    return out


def base_cfg(**kw) -> Config:
    opts = dict(
        coin="SOL",
        interval="1h",
        mode="paper",
        strategy="ema",
        ema_fast=8,
        ema_slow=21,
        trend_ema=50,
        require_trend_filter=True,
        allow_short=True,
        atr_period=14,
        stop_atr=2.0,
        take_profit_r=2.0,
        equity_usd=10_000.0,
        risk_per_trade_pct=1.0,
        max_leverage=3.0,
        max_notional_pct=50.0,
        min_notional_usd=11.0,
        daily_loss_limit_pct=100.0,
        max_consecutive_losses=10**6,
        cooldown_minutes=0,
        slippage_bps=5.0,
        taker_fee_bps=4.5,
        maker_fee_bps=1.5,
    )
    opts.update(kw)
    return Config(**opts)


def test_adx_series_matches_indicators_adx():
    candles = make_candles(120)
    series = sweep.adx_series(candles, 14)
    for j in range(len(candles)):
        expected = adx(candles[: j + 1], 14)
        if expected is None:
            assert series[j] is None
        else:
            assert series[j] == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize(
    "overrides,funding",
    [
        (dict(paper_adx_min=0.0, paper_breakout_bars=0), 0.0),
        (dict(paper_adx_min=0.0, paper_breakout_bars=0), 0.0125),
        (dict(paper_adx_min=15.0, paper_breakout_bars=10), 0.0125),
        (dict(paper_adx_min=0.0, paper_breakout_bars=0, take_profit_r=0.0, paper_trailing_atr=2.5), 0.0125),
        (dict(require_trend_filter=False, paper_adx_min=10.0, paper_breakout_bars=5, stop_atr=1.5, take_profit_r=1.0), 0.02),
    ],
)
def test_run_cached_matches_backtester_and_accounting_is_exact(overrides, funding):
    candles = make_candles(450)
    cfg = base_cfg(**overrides)
    bt_res = Backtester(cfg, sz_decimals=2, funding_bps_hour=funding).run(candles)
    cache = sweep.build_cache(candles, cfg, {cfg.paper_breakout_bars}, need_adx=cfg.paper_adx_min > 0)
    fast_res = sweep.run_cached(cfg, cache, sz_decimals=2, funding_bps_hour=funding)

    assert fast_res.n_trades == bt_res.trades
    assert fast_res.ending_equity == pytest.approx(bt_res.ending_equity, abs=1e-9)
    assert fast_res.fees_paid == pytest.approx(bt_res.fees_paid, abs=1e-9)
    assert fast_res.halted == bt_res.halted
    assert fast_res.avg_r == pytest.approx(bt_res.avg_r, abs=1e-9)
    assert fast_res.avg_r == pytest.approx(bt_res.expectancy, abs=1e-9)
    assert fast_res.pf_net == pytest.approx(bt_res.profit_factor, rel=1e-9, abs=1e-9)
    assert fast_res.wins == bt_res.wins
    assert fast_res.losses == bt_res.losses
    # Exact net PnL accounting: includes entry fee, exit fee, and funding.
    assert sum(t.net_pnl_usd for t in fast_res.trades) == pytest.approx(
        fast_res.ending_equity - fast_res.starting_equity, abs=1e-9
    )
    for t in fast_res.trades:
        reconstructed = t.gross_pnl_usd - t.entry_fee_usd - t.exit_fee_usd - t.funding_usd
        assert t.net_pnl_usd == pytest.approx(reconstructed, abs=1e-9)
        if t.initial_risk_usd > 0:
            assert t.r_multiple == pytest.approx(t.net_pnl_usd / t.initial_risk_usd, abs=1e-9)


def test_pool_results_respects_sample_and_window_gates():
    trials = sweep.build_trials("1h", 12, 48, 200, True, [0.0, 25.0], [0], [2.0], [2.0], [0.0])
    t_ctrl, t_gated = trials[0], trials[1]
    rows = [
        # Control: SOL qualifies (40 trades, 3/4 positive windows, PF 1.5), BTC fails PF
        dict(trial_id=t_ctrl.trial_id, coin="SOL", window=1, trades=10, wins=5, losses=5,
             gross_win_usd=150.0, gross_loss_usd=100.0, net_pnl_usd=50.0,
             sum_pos_r=3.0, sum_neg_r=2.0, net_r=1.0, fees_paid=5.0, funding_paid=1.0),
        dict(trial_id=t_ctrl.trial_id, coin="SOL", window=2, trades=10, wins=5, losses=5,
             gross_win_usd=150.0, gross_loss_usd=100.0, net_pnl_usd=50.0,
             sum_pos_r=3.0, sum_neg_r=2.0, net_r=1.0, fees_paid=5.0, funding_paid=1.0),
        dict(trial_id=t_ctrl.trial_id, coin="SOL", window=3, trades=10, wins=5, losses=5,
             gross_win_usd=150.0, gross_loss_usd=100.0, net_pnl_usd=50.0,
             sum_pos_r=3.0, sum_neg_r=2.0, net_r=1.0, fees_paid=5.0, funding_paid=1.0),
        dict(trial_id=t_ctrl.trial_id, coin="SOL", window=4, trades=10, wins=4, losses=6,
             gross_win_usd=100.0, gross_loss_usd=150.0, net_pnl_usd=-50.0,
             sum_pos_r=2.0, sum_neg_r=3.0, net_r=-1.0, fees_paid=5.0, funding_paid=1.0),
        dict(trial_id=t_ctrl.trial_id, coin="BTC", window=1, trades=40, wins=15, losses=25,
             gross_win_usd=100.0, gross_loss_usd=200.0, net_pnl_usd=-100.0,
             sum_pos_r=2.0, sum_neg_r=4.0, net_r=-2.0, fees_paid=10.0, funding_paid=2.0),
        # Gated: 0 trades everywhere must NOT look better or qualify
        dict(trial_id=t_gated.trial_id, coin="SOL", window=1, trades=0, wins=0, losses=0,
             gross_win_usd=0.0, gross_loss_usd=0.0, net_pnl_usd=0.0,
             sum_pos_r=0.0, sum_neg_r=0.0, net_r=0.0, fees_paid=0.0, funding_paid=0.0),
    ]
    pooled, by_coin = sweep.pool_results(
        trials, rows, min_trades_per_coin=40, min_pos_windows=3, min_pos_coins=2, min_pf=1.2
    )
    by_id = {r["trial_id"]: r for r in pooled}
    assert by_id[t_ctrl.trial_id]["qual_coins"] == "SOL"
    assert by_id[t_ctrl.trial_id]["qualified"] is False
    assert by_id[t_ctrl.trial_id]["pf_net"] == pytest.approx(650.0 / 650.0)
    assert by_id[t_ctrl.trial_id]["net_r"] == pytest.approx(0.0)
    assert by_id[t_gated.trial_id]["trades"] == 0
    assert by_id[t_gated.trial_id]["qualified"] is False
    assert any(r["coin"] == "SOL" and r["coin_qualifies"] for r in by_coin)


def test_run_cached_clamps_non_positive_short_take_profit(monkeypatch):
    """High take_profit_r on a short must clamp TP to None, matching Backtester."""
    seen_tps: list[float | None] = []
    orig_check = sweep.PaperBroker.check_candle

    def spy_check(self, candle, funding_per_bar=None):
        if self.state.position is not None and self.state.position.side.value == "short":
            seen_tps.append(self.state.position.take_profit)
        return orig_check(self, candle, funding_per_bar)

    monkeypatch.setattr(sweep.PaperBroker, "check_candle", spy_check)

    prices = [100.0] * 30 + [102.0, 104.0, 106.0, 103.0, 99.0] + [99.0] * 10
    candles = [Candle(i * 3_600_000, p, p + 0.5, p - 0.5, p, 100.0)
               for i, p in enumerate(prices)]
    cfg = base_cfg(
        ema_fast=2,
        ema_slow=4,
        trend_ema=5,
        require_trend_filter=False,
        allow_short=True,
        atr_period=2,
        stop_atr=2.0,
        take_profit_r=500.0,
        slippage_bps=0.0,
        taker_fee_bps=0.0,
        paper_adx_min=0.0,
        paper_breakout_bars=0,
    )
    bt_res = Backtester(cfg, sz_decimals=2, funding_bps_hour=0.0).run(candles)
    seen_tps.clear()
    cache = sweep.build_cache(candles, cfg, {0}, need_adx=False)
    fast_res = sweep.run_cached(cfg, cache, sz_decimals=2, funding_bps_hour=0.0)

    assert fast_res.n_trades >= 1
    assert any(t.side == "short" for t in fast_res.trades)
    assert seen_tps and all(tp is None for tp in seen_tps)
    assert all(t.exit_reason != "take-profit" for t in fast_res.trades)
    assert fast_res.ending_equity == pytest.approx(bt_res.ending_equity, abs=1e-9)

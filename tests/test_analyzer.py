from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest

from hlbot.cli import build_parser, cmd_analyze, main as cli_main


class _FakeResp:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, post_fn=None, get_fn=None):
        self._post_fn = post_fn
        self._get_fn = get_fn
        self.post_calls: list[dict] = []
        self.get_calls: list[tuple[str, dict | None]] = []

    def post(self, url, json=None, timeout=None):
        self.post_calls.append(json)
        return self._post_fn(json)

    def get(self, url, params=None, timeout=None):
        self.get_calls.append((url, params))
        return self._get_fn(url, params)


def _sample_fill(
    tid: int,
    t_ms: int,
    coin: str = "BTC",
    side: str = "B",
    px: float = 100.0,
    sz: float = 1.0,
    start_pos: float = 0.0,
    closed_pnl: float = 0.0,
    fee: float = 0.05,
    direction: str = "Open Long",
    crossed: bool = True,
) -> dict:
    return {
        "coin": coin,
        "px": str(px),
        "sz": str(sz),
        "side": side,
        "time": t_ms,
        "dir": direction,
        "closedPnl": str(closed_pnl),
        "fee": str(fee),
        "crossed": crossed,
        "startPosition": str(start_pos),
        "tid": tid,
        "oid": tid * 10,
        "hash": f"0x{tid:08x}",
        "feeToken": "USDC",
    }


def _import_analyzer():
    pd = pytest.importorskip("pandas")
    pytest.importorskip("numpy")
    pytest.importorskip("requests")
    from hlbot import analyzer
    return pd, analyzer


def test_cli_registers_analyze_command():
    args = build_parser().parse_args(["analyze", "0x" + "a" * 40])
    assert args.func is cmd_analyze
    assert args.wallet == "0x" + "a" * 40
    assert args.max_trades == 100_000
    assert args.no_momentum is False
    assert args.no_twap is False
    assert args.refresh is False


def test_ci_workflow_installs_analyzer_extra():
    """GAP-004: CI must install analyzer deps so analyzer tests are not skipped."""
    ci_yml = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    text = ci_yml.read_text(encoding="utf-8")
    assert ".[dev,analyzer]" in text


@pytest.mark.parametrize("status_code", [429, 503])
def test_get_json_raises_runtime_error_after_retry_exhaustion(monkeypatch, status_code):
    """GAP-003: exhausted 429/5xx retries must raise RuntimeError, not TypeError."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    session = _FakeSession(get_fn=lambda url, params: _FakeResp(status_code))
    with pytest.raises(RuntimeError, match=rf"failed after 4 retries \(HTTP {status_code}\)"):
        analyzer.get_json(session, "https://example.test/klines", retries=4)
    assert len(session.get_calls) == 4


def test_episode_reconstruction_closed_long():
    pd, analyzer = _import_analyzer()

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
    pd, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer, "DATA_DIR", analyzer.DEFAULT_DATA_DIR)
    monkeypatch.setattr(analyzer, "REPORT_DIR", analyzer.DEFAULT_REPORT_DIR)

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


# ----------------------------------------------------------------------------- GAP-001: 429/5xx retry exhaustion & truncation
def test_hl_info_retries_on_429_and_5xx_then_succeeds(monkeypatch):
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    responses = [_FakeResp(429), _FakeResp(503), _FakeResp(200, [{"ok": True}])]
    session = _FakeSession(post_fn=lambda body: responses.pop(0))

    result = analyzer.hl_info(session, {"type": "userFillsByTime"}, retries=4)

    assert result == [{"ok": True}]
    assert len(session.post_calls) == 3


def test_hl_info_raises_after_429_exhaustion(monkeypatch):
    """GAP-001: exhausted 429/5xx retries must raise RuntimeError instead of returning None."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    session = _FakeSession(post_fn=lambda body: _FakeResp(429))

    with pytest.raises(RuntimeError, match="429"):
        analyzer.hl_info(session, {"type": "userFillsByTime"}, retries=3)
    assert len(session.post_calls) == 3


def test_fetch_paged_fills_marks_truncated_on_mid_pagination_429(monkeypatch, capsys):
    """GAP-001: 429 exhaustion mid-pagination must mark truncated=True and warn."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)

    page1 = [_sample_fill(i, 1_700_000_000_000 + i * 1000) for i in range(2000)]
    calls = {"n": 0}

    def post_fn(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp(200, page1)
        return _FakeResp(429)

    session = _FakeSession(post_fn=post_fn)
    rows, truncated = analyzer._fetch_paged_fills(
        session, "0x" + "1" * 40, "userFillsByTime", 0, 100_000, False
    )

    assert len(rows) == 2000
    assert truncated is True
    assert "incomplete" in capsys.readouterr().err.lower()


def test_load_fills_skips_cache_on_api_error_truncation(tmp_path, monkeypatch):
    """GAP-001: partial fills truncated by 429/5xx must not poison local parquet cache."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    page1 = [_sample_fill(i, 1_700_000_000_000 + i * 1000) for i in range(2000)]
    calls = {"n": 0}

    def post_fn(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp(200, page1)
        return _FakeResp(429)

    wallet = "0x" + "2" * 40
    session = _FakeSession(post_fn=post_fn)
    df, truncated = analyzer.load_fills(session, wallet, 0, 100_000, include_twap=False, refresh=False)

    assert len(df) == 2000
    assert truncated is True
    cache = tmp_path / "fills" / f"{wallet}_notwap_0.parquet"
    assert not cache.exists()


def test_run_first_page_429_raises_api_error_not_no_fills(tmp_path, monkeypatch):
    """GAP-001: first-page 429 exhaustion must surface an API failure, not 'No fills returned'."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", analyzer.DEFAULT_DATA_DIR)
    monkeypatch.setattr(analyzer, "REPORT_DIR", analyzer.DEFAULT_REPORT_DIR)

    session = _FakeSession(post_fn=lambda body: _FakeResp(429))
    monkeypatch.setattr(analyzer, "make_session", lambda: session)
    args = analyzer.build_parser().parse_args([
        "0x" + "3" * 40,
        "--no-twap",
        "--data-dir", str(tmp_path / "cache"),
        "--report-dir", str(tmp_path / "reports"),
    ])

    with pytest.raises(RuntimeError, match="incomplete|rate-limit|failed"):
        analyzer.run(args)


def test_verdicts_and_report_surface_truncation_warning(tmp_path):
    """GAP-001: truncated runs must emit an explicit warning in verdicts and report."""
    _, analyzer = _import_analyzer()
    args = analyzer.build_parser().parse_args(["0x" + "4" * 40])
    summary = {
        "wallet": args.wallet,
        "n_fills": 2,
        "n_regular_fills": 2,
        "n_twap_fills": 0,
        "n_coins": 1,
        "n_perp_coins": 1,
        "n_spot_coins": 0,
        "start": "2026-01-01",
        "end": "2026-01-02",
        "volume_usd": 210.0,
        "perp_volume_usd": 210.0,
        "spot_volume_usd": 0.0,
        "avg_ticket": 105.0,
        "median_ticket": 105.0,
        "maker_pct": 0.0,
        "truncated": True,
    }
    verdicts = analyzer.build_verdicts(summary, {}, {"n_closed_trades": 0}, {})
    assert any("truncated" in v.lower() or "incomplete" in v.lower() for v in verdicts)

    report = analyzer.render_report(
        args.wallet, args, summary, {}, {"n_closed_trades": 0}, {}, {}, None, tmp_path
    )
    text = report.read_text(encoding="utf-8")
    assert "Incomplete history" in text or "truncated" in text.lower()


def test_fetch_funding_429_exhaustion_does_not_poison_cache(tmp_path, monkeypatch):
    """GAP-001: failed funding fetch must not write an empty parquet cache."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    wallet = "0x" + "5" * 40
    session = _FakeSession(post_fn=lambda body: _FakeResp(429))
    df = analyzer.fetch_funding(session, wallet, refresh=False)

    assert df.empty
    assert not (tmp_path / "funding" / f"{wallet}.parquet").exists()


# ----------------------------------------------------------------------------- GAP-002: corrupt parquet cache recovery
def test_load_fills_recovers_from_corrupt_parquet_cache(tmp_path, monkeypatch, capsys):
    """GAP-002: corrupt fills parquet cache must log, unlink, and refetch."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    wallet = "0x" + "6" * 40
    cache = tmp_path / "fills" / f"{wallet}_notwap_0.parquet"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"corrupt-parquet-bytes")
    trunc = cache.with_suffix(".truncated")
    trunc.write_text("1")

    fresh = [_sample_fill(1, 1_700_000_000_000)]
    session = _FakeSession(post_fn=lambda body: _FakeResp(200, fresh))

    df, truncated = analyzer.load_fills(session, wallet, 0, 100_000, include_twap=False, refresh=False)

    assert len(df) == 1
    assert truncated is False
    assert not trunc.exists()
    assert "corrupt" in capsys.readouterr().err.lower()
    # Second call reads the rewritten valid parquet without hitting HTTP again.
    df2, _ = analyzer.load_fills(
        _FakeSession(post_fn=lambda b: (_ for _ in ()).throw(AssertionError("should use cache"))),
        wallet, 0, 100_000, include_twap=False, refresh=False,
    )
    assert len(df2) == 1


def test_fetch_btc_daily_rv_recovers_from_corrupt_parquet_cache(tmp_path, monkeypatch, capsys):
    """GAP-002: corrupt btc_rv parquet cache must log, unlink, and refetch."""
    pd, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    start_date = pd.Timestamp("2026-01-10")
    end_date = pd.Timestamp("2026-01-12")
    cache = tmp_path / "btc_rv" / f"{start_date.date()}_{end_date.date()}.parquet"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"bad-parquet")

    base_ms = int((start_date - pd.Timedelta(days=7)).timestamp() * 1000)
    klines = [
        [base_ms + i * 3_600_000, "100", "101", "99", str(100 + (i % 5)), "10",
         base_ms + (i + 1) * 3_600_000, "1000", 5, "5", "500", "0"]
        for i in range(24 * 10)
    ]
    session = _FakeSession(get_fn=lambda url, params: _FakeResp(200, klines))

    rv = analyzer.fetch_btc_daily_rv(session, start_date, end_date, refresh=False)

    assert not rv.empty
    assert "rv7" in rv.columns
    assert "corrupt" in capsys.readouterr().err.lower()
    # Cache is now readable.
    rv2 = analyzer.fetch_btc_daily_rv(
        _FakeSession(get_fn=lambda u, p: (_ for _ in ()).throw(AssertionError("should use cache"))),
        start_date, end_date, refresh=False,
    )
    assert len(rv2) == len(rv)


def test_fetch_funding_and_candles_recover_from_corrupt_parquet_cache(tmp_path, monkeypatch, capsys):
    """GAP-002: corrupt funding and candle caches log recovery and refetch cleanly."""
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    wallet = "0x" + "7" * 40
    f_cache = tmp_path / "funding" / f"{wallet}.parquet"
    f_cache.parent.mkdir(parents=True, exist_ok=True)
    f_cache.write_bytes(b"corrupt-funding")

    funding_rows = [
        {"time": 1_700_000_000_000, "hash": "0x1", "delta": {"coin": "BTC", "usdc": "-1.25", "szi": "1.0", "fundingRate": "0.0001"}},
    ]
    f_df = analyzer.fetch_funding(
        _FakeSession(post_fn=lambda b: _FakeResp(200, funding_rows)), wallet, refresh=False
    )
    assert len(f_df) == 1
    assert f_df["usdc"].iloc[0] == pytest.approx(-1.25)
    assert "corrupt" in capsys.readouterr().err.lower()

    start_ms = 1_700_000_000_000
    end_ms = start_ms + 3 * 900_000
    c_cache = tmp_path / "candles" / f"BTC_15m_{start_ms // 86_400_000}_{end_ms // 86_400_000}.parquet"
    c_cache.parent.mkdir(parents=True, exist_ok=True)
    c_cache.write_bytes(b"corrupt-candles")

    candle_rows = [
        {"t": start_ms, "o": "100", "h": "102", "l": "99", "c": "101", "v": "50"},
        {"t": start_ms + 900_000, "o": "101", "h": "103", "l": "100", "c": "102", "v": "60"},
    ]
    c_df = analyzer.fetch_candles(
        _FakeSession(post_fn=lambda b: _FakeResp(200, candle_rows)),
        "BTC", "15m", start_ms, end_ms, refresh=False,
    )
    assert len(c_df) == 2
    assert "corrupt" in capsys.readouterr().err.lower()


# ----------------------------------------------------------------------------- GAP-006: pagination, parsing, math, E2E, CLI
def test_load_fills_pagination_twap_merge_dedupe_and_max_trades_cap(tmp_path, monkeypatch):
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    t0 = 1_700_000_000_000
    reg_page1 = [_sample_fill(i, t0 + i * 1000) for i in range(2000)]
    # Page 2 overlaps boundary tid 1999 and adds 2 new fills.
    reg_page2 = [reg_page1[-1], _sample_fill(2000, t0 + 2000 * 1000), _sample_fill(2001, t0 + 2001 * 1000)]
    twap_rows = [
        {"fill": _sample_fill(2001, t0 + 2001 * 1000)},  # duplicate tid skipped
        {"fill": _sample_fill(3000, t0 + 2002 * 1000, coin="ETH")},
    ]

    reg_calls = {"n": 0}

    def post_fn(body):
        if body["type"] == "userFillsByTime":
            reg_calls["n"] += 1
            return _FakeResp(200, reg_page1 if reg_calls["n"] == 1 else reg_page2)
        if body["type"] == "userTwapSliceFillsByTime":
            return _FakeResp(200, twap_rows)
        raise AssertionError(f"unexpected body {body}")

    wallet = "0x" + "8" * 40
    df, truncated = analyzer.load_fills(
        _FakeSession(post_fn=post_fn), wallet, 0, max_trades=50, include_twap=True, refresh=False
    )

    assert len(df) == 50
    assert truncated is True
    assert (df["source"] == "twap").sum() == 1
    assert (tmp_path / "fills" / f"{wallet}_twap_0.truncated").exists()


def test_account_and_portfolio_parsing(tmp_path, monkeypatch):
    _, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    payloads = {
        "clearinghouseState": {
            "marginSummary": {"accountValue": "1250.5", "totalNtlPos": "3000", "totalMarginUsed": "300"},
            "crossMarginSummary": {"accountValue": "1250.5"},
            "withdrawable": "950.5",
            "assetPositions": [
                {
                    "position": {
                        "coin": "SOL", "szi": "-10", "entryPx": "150",
                        "positionValue": "1500", "unrealizedPnl": "45.5",
                        "leverage": {"value": 5, "type": "cross"},
                        "liquidationPx": "200", "marginUsed": "300",
                    }
                }
            ],
        },
        "spotClearinghouseState": {
            "balances": [
                {"coin": "USDC", "total": "250.25"},
                {"coin": "PURR", "total": "100"},
            ]
        },
        "openOrders": [{"coin": "SOL", "sz": "2", "limitPx": "140"}],
        "portfolio": [
            ["allTime", {"pnlHistory": [[1, "10"], [2, "520.5"]], "accountValueHistory": [[2, "1500"]], "vlm": "50000"}],
            ["month", {"pnlHistory": [[2, "120.0"]], "accountValueHistory": [[2, "1500"]], "vlm": "10000"}],
            "malformed-entry",
        ],
    }
    wallet = "0x" + "9" * 40
    account = analyzer.fetch_account(
        _FakeSession(post_fn=lambda b: _FakeResp(200, payloads[b["type"]])), wallet, refresh=False
    )
    assert (tmp_path / "account" / f"{wallet}.json").exists()

    live = analyzer.parse_live(account)
    assert live["account_value_usd"] == pytest.approx(1250.5)
    assert live["spot_usdc"] == pytest.approx(250.25)
    assert live["spot_tokens_non_usdc"] == 1
    assert live["n_positions"] == 1
    assert live["positions"][0]["side"] == "short"
    assert live["positions"][0]["leverage"] == 5
    assert live["open_orders_notional_usd"] == pytest.approx(280.0)
    assert live["unrealized_pnl_usd"] == pytest.approx(45.5)

    port = analyzer.parse_portfolio(account["portfolio"])
    assert port["allTime"]["pnl_usd"] == pytest.approx(520.5)
    assert port["allTime"]["vlm_usd"] == pytest.approx(50000.0)
    assert port["month"]["pnl_usd"] == pytest.approx(120.0)


def test_reconstruct_episodes_flip_inferred_and_open():
    pd, analyzer = _import_analyzer()

    fills = pd.DataFrame([
        # Preexisting long (startPosition=2.0) flips to short -1.0 in one fill of size 3.0.
        {
            "coin": "ETH", "side": "A", "sz": 3.0, "startPosition": 2.0,
            "px": 2000.0, "time": 1000, "closedPnl": 100.0, "fee": 3.0,
            "notional": 6000.0, "is_spot": False,
        },
        # Still open short -1.0 -> remains in open_trades.
    ])

    closed, open_trades, mismatches = analyzer.reconstruct_episodes(fills)
    assert mismatches == 0
    assert len(closed) == 1
    assert len(open_trades) == 1
    assert bool(closed.iloc[0]["entry_known"]) is False
    assert closed.iloc[0]["side"] == "long"
    assert closed.iloc[0]["fees"] == pytest.approx(2.0)  # 2/3 of 3.0 fee allocated to close
    assert open_trades.iloc[0]["side"] == "short"
    assert open_trades.iloc[0]["open_sz"] == pytest.approx(1.0)
    assert open_trades.iloc[0]["fees"] == pytest.approx(1.0)  # 1/3 allocated to new open


def test_skill_regime_and_entry_timing_math(tmp_path, monkeypatch):
    pd, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", tmp_path)

    # 10 days of alternating BTC/ETH round-trip trades (long + short)
    base_dt = pd.Timestamp("2026-01-01", tz="UTC")
    rows = []
    tid = 1
    for d in range(10):
        t_open = int((base_dt + pd.Timedelta(days=d, hours=2)).timestamp() * 1000)
        t_close = int((base_dt + pd.Timedelta(days=d, hours=5)).timestamp() * 1000)
        coin = "BTC" if d % 2 == 0 else "ETH"
        pnl = 25.0 if d % 3 != 0 else -10.0
        if d % 2 == 0:
            rows.append(_sample_fill(tid, t_open, coin=coin, side="B", px=100.0, sz=1.0, start_pos=0.0, fee=0.1, direction="Open Long"))
            tid += 1
            rows.append(_sample_fill(tid, t_close, coin=coin, side="A", px=100.0 + pnl, sz=1.0, start_pos=1.0, closed_pnl=pnl, fee=0.1, direction="Close Long"))
            tid += 1
        else:
            rows.append(_sample_fill(tid, t_open, coin=coin, side="A", px=100.0, sz=1.0, start_pos=0.0, fee=0.1, direction="Open Short"))
            tid += 1
            rows.append(_sample_fill(tid, t_close, coin=coin, side="B", px=100.0 - pnl, sz=1.0, start_pos=-1.0, closed_pnl=pnl, fee=0.1, direction="Close Short"))
            tid += 1

    wallet = "0x" + "c" * 40
    fills, trunc = analyzer.load_fills(
        _FakeSession(post_fn=lambda b: _FakeResp(200, rows)), wallet, 0, 100_000, include_twap=False, refresh=True
    )
    assert trunc is False
    closed, open_trades, mismatches = analyzer.reconstruct_episodes(fills)
    assert mismatches == 0
    assert len(closed) == 10

    skill = analyzer.analyze_skill(closed, open_trades, fee_bps=5.0)
    assert skill["n_closed_trades"] == 10
    assert skill["n_wins"] == 6
    assert skill["n_losses"] == 4
    assert skill["profit_factor"] > 1.0
    assert skill["t_stat"] is not None
    assert skill["hypo_fee_usd"] > 0
    assert set(skill["by_side"].keys()) == {"long", "short"}
    assert len(skill["by_coin"]) == 2

    # Funding + BTC RV regime
    funding = pd.DataFrame([
        {"time": int((base_dt + pd.Timedelta(days=d)).timestamp() * 1000), "coin": "BTC", "usdc": 0.5, "szi": 1.0, "fundingRate": 0.0001}
        for d in range(10)
    ])
    funding["dt"] = pd.to_datetime(funding["time"], unit="ms", utc=True)
    funding["date"] = funding["dt"].dt.tz_localize(None).dt.normalize()

    daily = analyzer.build_daily(fills, funding)
    assert len(daily) == 10
    assert daily["d_funding"].sum() == pytest.approx(5.0)

    # Mock hourly BTCUSDT klines spanning 7 days before start through end.
    k_start = int((pd.Timestamp("2025-12-25", tz="UTC")).timestamp() * 1000)
    klines = []
    px = 50_000.0
    for i in range(24 * 18):
        # Vary hourly volatility across days so RV terciles have distinct bins.
        step = 1.0 + (0.002 + 0.0005 * (i // 24)) * (1 if i % 2 == 0 else -1)
        px = max(1000.0, px * step)
        klines.append([k_start + i * 3_600_000, str(px), str(px), str(px), str(px), "10",
                       k_start + (i + 1) * 3_600_000, "500000", 10, "5", "250000", "0"])

    regime, merged = analyzer.analyze_regime(
        daily, fills, funding, {}, refresh=True,
        session=_FakeSession(get_fn=lambda u, p: _FakeResp(200, klines)),
    )
    assert regime["daily_rows"] == 10
    assert regime["funding_total_usd"] == pytest.approx(5.0)
    assert regime["rv_days_covered"] >= 6
    assert regime["by_vol_tercile"]

    # Entry timing with rising 15m candles (longs aligned, shorts not aligned)
    c_start = int((base_dt - pd.Timedelta(days=2)).timestamp() * 1000)
    candles = [
        {"t": c_start + i * 900_000, "o": str(100 + i * 0.1), "h": str(101 + i * 0.1),
         "l": str(99 + i * 0.1), "c": str(100 + i * 0.1), "v": "10"}
        for i in range(1200)
    ]
    timing = analyzer.entry_timing(
        _FakeSession(post_fn=lambda b: _FakeResp(200, candles)),
        fills, [(15 * 60_000, "15m"), (60 * 60_000, "1h")],
        mom_days=30, max_coins=2, interval="15m", refresh=True,
    )
    assert timing["n_entries"] == 10
    assert timing["by_lookback"]["15m"]["aligned_pct"] == pytest.approx(50.0)


def test_run_end_to_end_offline_generates_report_metrics_and_chart(tmp_path, monkeypatch):
    pd, analyzer = _import_analyzer()
    monkeypatch.setattr(analyzer.time, "sleep", lambda _: None)
    monkeypatch.setattr(analyzer, "DATA_DIR", analyzer.DEFAULT_DATA_DIR)
    monkeypatch.setattr(analyzer, "REPORT_DIR", analyzer.DEFAULT_REPORT_DIR)

    base_dt = pd.Timestamp("2026-01-01", tz="UTC")
    fill_rows = []
    tid = 1
    for d in range(8):
        t_open = int((base_dt + pd.Timedelta(days=d, hours=1)).timestamp() * 1000)
        t_close = int((base_dt + pd.Timedelta(days=d, hours=4)).timestamp() * 1000)
        coin = "BTC" if d % 2 == 0 else "ETH"
        pnl = 15.0 if d != 2 else -5.0
        fill_rows.append(_sample_fill(tid, t_open, coin=coin, side="B", px=100.0, sz=1.0, start_pos=0.0, fee=0.05, direction="Open Long"))
        tid += 1
        fill_rows.append(_sample_fill(tid, t_close, coin=coin, side="A", px=100.0 + pnl, sz=1.0, start_pos=1.0, closed_pnl=pnl, fee=0.05, direction="Close Long"))
        tid += 1

    funding_rows = [
        {"time": int((base_dt + pd.Timedelta(days=d)).timestamp() * 1000), "hash": f"0xf{d}",
         "delta": {"coin": "BTC", "usdc": "0.25", "szi": "1.0", "fundingRate": "0.0001"}}
        for d in range(8)
    ]
    c_start = int((base_dt - pd.Timedelta(days=2)).timestamp() * 1000)
    candle_rows = [
        {"t": c_start + i * 900_000, "o": "100", "h": "101", "l": "99", "c": str(100 + i * 0.05), "v": "10"}
        for i in range(1000)
    ]
    k_start = int((base_dt - pd.Timedelta(days=7)).timestamp() * 1000)
    klines = [
        [k_start + i * 3_600_000, "50000", "50100", "49900", str(50000 + (i % 7) * 100), "10",
         k_start + (i + 1) * 3_600_000, "500000", 5, "5", "250000", "0"]
        for i in range(24 * 16)
    ]

    def post_fn(body):
        typ = body["type"]
        if typ == "userFillsByTime":
            return _FakeResp(200, fill_rows)
        if typ == "userTwapSliceFillsByTime":
            return _FakeResp(200, [])
        if typ == "userFunding":
            return _FakeResp(200, funding_rows)
        if typ == "clearinghouseState":
            return _FakeResp(200, {"marginSummary": {"accountValue": "500"}, "withdrawable": "500", "assetPositions": []})
        if typ == "spotClearinghouseState":
            return _FakeResp(200, {"balances": [{"coin": "USDC", "total": "100"}]})
        if typ == "openOrders":
            return _FakeResp(200, [])
        if typ == "portfolio":
            return _FakeResp(200, [["allTime", {"pnlHistory": [[1, "100"]], "accountValueHistory": [[1, "500"]], "vlm": "5000"}]])
        if typ == "candleSnapshot":
            return _FakeResp(200, candle_rows)
        raise AssertionError(f"unexpected type {typ}")

    session = _FakeSession(post_fn=post_fn, get_fn=lambda u, p: _FakeResp(200, klines))
    monkeypatch.setattr(analyzer, "make_session", lambda: session)

    wallet = "0x" + "d" * 40
    args = analyzer.build_parser().parse_args([
        wallet,
        "--data-dir", str(tmp_path / "cache"),
        "--report-dir", str(tmp_path / "reports"),
    ])
    report_path = analyzer.run(args)

    out_dir = tmp_path / "reports" / wallet
    assert report_path == out_dir / "report.md"
    assert report_path.is_file()
    assert (out_dir / "metrics.json").is_file()
    assert (out_dir / "charts.png").is_file()
    assert (out_dir / "charts.png").stat().st_size > 0

    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["summary"]["n_fills"] == 16
    assert metrics["skill"]["n_closed_trades"] == 8
    assert metrics["regime"]["funding_total_usd"] == pytest.approx(2.0)


def test_cli_analyze_error_paths_and_missing_deps(tmp_path, monkeypatch, capsys):
    _, analyzer = _import_analyzer()

    # 1. Invalid wallet exits 1 cleanly.
    assert analyzer.main(["not-a-wallet"]) == 1
    assert "0x-prefixed" in capsys.readouterr().err

    # 2. Missing wallet and empty account_address in config exits 1 cleanly.
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('mode = "paper"\n', encoding="utf-8")
    assert cli_main(["analyze", "--config", str(cfg_path)]) == 1
    assert "wallet address required" in capsys.readouterr().err

    # 3. RuntimeError from analyzer.run exits 1 cleanly via hlbot CLI.
    monkeypatch.setattr(analyzer, "run", lambda args: (_ for _ in ()).throw(RuntimeError("boom network")))
    assert cli_main(["analyze", "0x" + "e" * 40]) == 1
    assert "boom network" in capsys.readouterr().err

    # 4. Missing optional analyzer dependencies prints friendly install hint.
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "analyzer" and level == 1:
            raise ImportError("No module named 'pandas'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert cli_main(["analyze", "0x" + "e" * 40]) == 1
    err = capsys.readouterr().err
    assert "analyzer deps missing" in err
    assert "pip install -e '.[analyzer]'" in err

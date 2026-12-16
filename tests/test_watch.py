"""Read-only watchdog. No network."""

from __future__ import annotations

import json
import time

from hlbot.config import Config
from hlbot.watch import (
    audit_stops,
    digest_text,
    exit_code,
    latest_beacon,
    llm_counts,
    ntfy_poll_url,
    run_once,
    stop_covers,
)


def _cfg(**kw) -> Config:
    base = dict(coin="SOL", network="mainnet", mode="live", account_address="0x" + "ab" * 20,
                alert_webhook="https://ntfy.sh/example-topic")
    base.update(kw)
    return Config(**base)


def _pos(coin="SOL", szi="1.5", entry="100"):
    return {"coin": coin, "szi": szi, "entryPx": entry}


def _stop(**kw):
    order = {
        "coin": "SOL", "isTrigger": True, "reduceOnly": True, "side": "A",
        "triggerPx": "90", "sz": "1.5", "oid": 1,
    }
    order.update(kw)
    return order


def test_full_stop_covers_long():
    assert stop_covers(_pos(), [_stop()], 2) is None


def test_half_size_stop_does_not_cover():
    problem = stop_covers(_pos(), [_stop(sz="0.5")], 2)
    assert problem and "no full-size" in problem


def test_take_profit_is_not_a_stop():
    tp = _stop(triggerPx="120", side="A")
    assert stop_covers(_pos(), [tp], 2)


def test_short_needs_a_buy_stop_above_entry():
    pos = _pos(szi="-2", entry="100")
    assert stop_covers(pos, [_stop(side="B", triggerPx="110", sz="2")], 2) is None
    assert stop_covers(pos, [_stop(side="A", triggerPx="90", sz="2")], 2)


def test_missing_size_fails_closed():
    order = _stop()
    del order["sz"]
    assert stop_covers(_pos(), [order], 2)


def test_audit_lists_each_naked_coin():
    positions = [_pos(), _pos(coin="BTC", szi="0.1", entry="50")]
    problems = audit_stops(positions, [_stop()], {"SOL": 2, "BTC": 4})
    assert len(problems) == 1 and problems[0].startswith("BTC")


def test_latest_beacon_filters_coin_and_uses_message_time():
    body = "\n".join([
        json.dumps({"message": "hlbot-beacon mainnet/BTC/live 100", "time": 100}),
        json.dumps({"message": "hlbot-beacon mainnet/SOL 200", "time": 150}),
        json.dumps({"message": "guard tripped", "time": 500}),
        json.dumps({"message": "hlbot-beacon mainnet/SOL/live 400", "time": 160}),
    ])
    assert latest_beacon(body, "mainnet", "SOL", "live") == 400


def test_ntfy_poll_url_only_for_ntfy():
    assert ntfy_poll_url("https://ntfy.sh/example-topic", 60) == (
        "https://ntfy.sh/example-topic/json?poll=1&since=60s")
    assert ntfy_poll_url("https://hooks.example/x", 60) is None


def test_llm_counts_split_trade_hold_error():
    text = "\n".join([
        "llm decision candle=1000 llm-none (0.40): wait",
        "llm decision candle=2000 llm (0.80): trend up",
        "llm decision candle=3000 llm-error: timeout",
        "llm decision candle=50 llm (0.90): yesterday",
    ])
    assert llm_counts(text, 500) == {"trade": 1, "hold": 1, "error": 1}


def test_digest_includes_drawdown_against_the_day_limit():
    fills = [{"time": 86_400_000, "closedPnl": "1.5", "fee": "0.2"}]
    funding = [{"time": 86_400_000, "delta": {"usdc": "-0.1"}}]
    text = digest_text(
        _cfg(daily_loss_limit_pct=3), equity=97, day_open=100,
        fills=fills, funding=funding, problems=["SOL naked"],
        decisions={"trade": 2, "hold": 4, "error": 1}, now_ms=90_000_000)
    assert "day pnl 1.50" in text
    assert "fees 0.20" in text
    assert "funding -0.10" in text
    assert "dd 3.00% of 3.00% limit" in text
    assert "unprotected 1" in text
    assert "llm trade 2 hold 4 error 1" in text


class _Info:
    def __init__(self, orders):
        self.orders = orders
        self.fills_calls = []

    def user_state(self, address):
        return {
            "marginSummary": {"accountValue": "100"},
            "assetPositions": [{"position": _pos()}],
        }

    def frontend_open_orders(self, address):
        return self.orders

    def meta(self):
        from hlbot.api import Asset
        return {"SOL": Asset("SOL", 2, 10)}

    def user_fills_by_time(self, address, start_ms, end_ms=None):
        self.fills_calls.append(start_ms)
        return [{"time": 1_700_000_000_000, "tid": 7, "coin": "SOL",
                 "closedPnl": "0", "fee": "0.01", "hash": "0x1"}]

    def user_funding(self, address, start_ms, end_ms=None):
        return []

    def portfolio(self, address):
        return []

    def user_non_funding_ledger_updates(self, address, start_ms, end_ms=None):
        return []


def test_run_once_appends_fill_once_and_flags_a_missing_beacon(tmp_path):
    info = _Info([_stop(sz="0.1")])
    now = 1_700_000_100.0
    body = json.dumps({"message": "hlbot-beacon mainnet/SOL/live 1", "time": 1})
    report = run_once(
        _cfg(), info, "0x" + "ab" * 20, tmp_path, now=now, max_age=60,
        alert=False, fetch=lambda url: body)
    assert report.problems
    assert report.beacon_problem and report.beacon_problem.startswith("beacon stale")
    assert exit_code(report) == 2
    ledger = (tmp_path / "fills.jsonl").read_text(encoding="utf-8")
    assert ledger.count("\n") == 1
    run_once(_cfg(), info, "0x" + "ab" * 20, tmp_path, now=now, max_age=900,
             alert=False, fetch=lambda url: json.dumps(
                 {"message": f"hlbot-beacon mainnet/SOL/live {int(now)}", "time": int(now)}))
    assert (tmp_path / "fills.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_run_once_ok_when_stopped_and_beacon_is_fresh(tmp_path):
    now = 1_700_000_100.0
    body = json.dumps({"message": f"hlbot-beacon mainnet/SOL/live {int(now) - 30}", "time": int(now)})
    report = run_once(
        _cfg(alert_webhook=""), _Info([_stop()]), "0x" + "ab" * 20, tmp_path,
        now=now, alert=False, fetch=lambda url: body, status_file=None)
    # No ntfy webhook and no status file: deadman stays unconfigured, stops pass.
    assert exit_code(report) == 0
    assert any("deadman: not configured" in line for line in report.lines)

    status = tmp_path / "status.json"
    status.write_text("{}")
    report = run_once(
        _cfg(alert_webhook=""), _Info([_stop()]), "0x" + "ab" * 20, tmp_path / "w2",
        now=now, max_age=60, alert=False, status_file=status)
    assert exit_code(report) == 0
    assert any(line.startswith("ok: beacon") for line in report.lines)


def test_unified_equity_is_spot_plus_unrealized(tmp_path):
    class Unified(_Info):
        def user_state(self, address):
            return {"marginSummary": {"accountValue": "0"}, "assetPositions": []}

        def user_abstraction(self, address):
            return "unifiedAccount"

        def spot_state(self, address):
            return {"balances": [{"coin": "USDC", "total": "40"}]}

        def portfolio(self, address):
            midnight = 1_700_000_000_000 - 1_700_000_000_000 % 86_400_000
            return [("day", {"accountValueHistory": [[midnight - 1000, "40"]]})]

    now = 1_700_000_100.0
    report = run_once(
        _cfg(alert_webhook=""), Unified([]), "0x" + "ab" * 20, tmp_path,
        now=now, alert=False, digest_now=True)
    assert any("equity 40.00" in line and "dd 0.00%" in line for line in report.lines)


def test_blind_when_the_exchange_cannot_be_read(tmp_path):
    class Down(_Info):
        def user_state(self, address):
            from hlbot.api import ApiError
            raise ApiError("down")

    report = run_once(_cfg(alert_webhook=""), Down([]), "0x" + "ab" * 20, tmp_path, alert=False)
    assert exit_code(report) == 2
    assert report.blind


def test_cli_watch_needs_an_address(tmp_path, monkeypatch):
    from hlbot.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert main(["watch", "--no-alert"]) == 1


def test_engine_beacon_is_throttled(tmp_path):
    from tests.test_engine import build

    engine, _, _ = build(tmp_path, 1_800_000_000_000)
    sent = []
    engine.notify = sent.append
    engine._beacon()
    engine._beacon()
    assert len(sent) == 1
    assert sent[0].startswith("hlbot-beacon mainnet/BTC/paper ")

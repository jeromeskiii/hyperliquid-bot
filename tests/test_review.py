from __future__ import annotations

import json

from hlbot.cli import main
from hlbot.models import AccountState, Fill, Position, Side
from hlbot.review import load_decisions, scorecard
from hlbot.state import StateStore


def _fills():
    # One won trade, one lost trade, then one open entry; funding of 0.10 was
    # charged straight to equity (it never appears as a fill).
    return [
        Fill(1000, Side.LONG, 1.0, 100.0, 0.05, "entry"),
        Fill(2000, Side.LONG, 1.0, 102.0, 0.05, "signal", 1.95),
        Fill(3000, Side.SHORT, 1.0, 101.0, 0.05, "entry"),
        Fill(4000, Side.SHORT, 1.0, 103.5, 0.05, "stop", -2.55),
        Fill(5000, Side.LONG, 0.5, 102.0, 0.05, "entry"),
    ]


def _state():
    # equity 99.15: start 100, minus 0.25 in fees (both closed trades plus the
    # open entry), minus 0.5 net price loss, minus 0.10 funding charged straight
    # to equity (funding never appears as a fill).
    return AccountState(equity=99.15, realized_pnl=-0.60, fees_paid=0.25,
                        position=Position(Side.LONG, 0.5, 102.0, 100.0, 106.0, 5000, 0.05),
                        trades=2, wins=1, losses=1, fills=_fills())


def _decisions():
    return [
        {"candle_ts": 1000, "side": "long", "confidence": 0.70, "est_usd": 0.0004,
         "in_tokens": 1200, "out_tokens": 90, "error": None},
        {"candle_ts": 2000, "side": "short", "confidence": 0.66, "est_usd": 0.0004,
         "in_tokens": 1200, "out_tokens": 80, "error": None},
        {"candle_ts": 3000, "side": "short", "confidence": 0.62, "est_usd": 0.0004,
         "in_tokens": 1100, "out_tokens": 70, "error": None},
        {"candle_ts": 4000, "side": None, "confidence": None, "est_usd": 0.0001,
         "in_tokens": 100, "out_tokens": 20, "error": "llm request failed: timeout"},
        {"candle_ts": 5000, "side": "long", "confidence": 0.81, "est_usd": 0.0004,
         "in_tokens": 1200, "out_tokens": 95, "error": None},
    ]


def test_scorecard_accounting():
    sc = scorecard(_state(), _decisions(), 100.0, llm_min_confidence=0.6)
    assert sc["closed_trades"] == 2
    assert sc["wins"] == 1 and sc["losses"] == 1
    assert sc["win_rate_pct"] == 50.0
    assert sc["gross_pnl"] == -0.5
    assert sc["fees"] == 0.25                     # 2 closed trades x2 + open entry
    assert sc["funding_other"] == 0.10            # the funding not in any fill
    assert sc["net_pnl"] == -0.85
    assert sc["expectancy_usd"] == -0.35          # (1.90 - 2.60) / 2
    assert abs(sc["profit_factor"] - 1.90 / 2.60) < 1e-9
    assert sc["open_entry"]["side"] == "long" and sc["open_entry"]["fee"] == 0.05


def test_confidence_joins_to_trades():
    sc = scorecard(_state(), _decisions(), 100.0, llm_min_confidence=0.6)
    t1, t2 = sc["trades"]
    assert t1["entry_confidence"] == 0.70          # entry candle + same side
    assert t1["exit_confidence"] == 0.66           # short proposal closed the long
    assert t2["entry_confidence"] == 0.62
    assert t2["exit_confidence"] is None           # the stop fired; no new proposal


def test_llm_section_prices_and_summarises():
    sc = scorecard(_state(), _decisions(), 100.0, llm_min_confidence=0.6)
    llm = sc["llm"]
    assert llm["calls"] == 5 and llm["error_calls"] == 1
    assert llm["proposed_side"] == {"long": 2, "short": 2, "none": 0}
    assert llm["in_tokens"] == 1200 + 1200 + 1100 + 100 + 1200
    assert abs(llm["est_usd"] - 0.0017) < 1e-9
    conf = llm["confidences"]
    assert conf["n"] == 4 and conf["min"] == 0.62 and conf["floor"] == 0.6


def test_profit_factor_inf_when_no_losses():
    fills = [Fill(1, Side.LONG, 1, 100, 0.0, "entry"), Fill(2, Side.LONG, 1, 101, 0.0, "tp", 1.0)]
    state = AccountState(equity=101.0, fills=fills)
    sc = scorecard(state, [], 100.0)
    assert sc["profit_factor"] == "inf"
    assert sc["losses"] == 0 and sc["wins"] == 1


def test_load_decisions_skips_garbage(tmp_path):
    p = tmp_path / "llm_log.jsonl"
    p.write_text('{"candle_ts": 1}\nnot json\n\n{"candle_ts": 2}\n', encoding="utf-8")
    assert [d["candle_ts"] for d in load_decisions(p)] == [1, 2]
    assert load_decisions(tmp_path / "missing.jsonl") == []


def test_close_without_visible_entry_still_counts():
    # Fill history is capped at 200; a close whose entry rolled off must not
    # make the trade invisible.
    fills = [Fill(9, Side.LONG, 1, 100, 0.1, "signal", 1.4)]
    state = AccountState(equity=101.4, fills=fills)
    sc = scorecard(state, [], 100.0)
    assert sc["closed_trades"] == 1 and sc["wins"] == 1
    assert sc["trades"][0]["entry_confidence"] is None


# -- CLI --------------------------------------------------------------------

def _setup_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    data = tmp_path / "data"
    store = StateStore(data / "state.json")
    state = _state()
    state.equity = 9992.0      # start equity in the default config is 10_000
    store.save(state)
    (data / "llm_log.jsonl").write_text(
        json.dumps({"candle_ts": 1000, "side": "long", "confidence": 0.7,
                    "est_usd": 0.0004, "in_tokens": 1200, "out_tokens": 90, "error": None}) + "\n",
        encoding="utf-8")
    return data


def test_review_cli_prints_a_scorecard(tmp_path, monkeypatch, capsys):
    data = _setup_run(tmp_path, monkeypatch)
    assert main(["review", "--data-dir", str(data)]) == 0
    out = capsys.readouterr().out
    assert "closed 2" in out
    assert "llm: 1 calls" in out
    assert "BTC 15m" in out


def test_review_cli_json_mode(tmp_path, monkeypatch, capsys):
    data = _setup_run(tmp_path, monkeypatch)
    capsys.readouterr()  # drop the "wrote config.toml" line from init
    assert main(["review", "--data-dir", str(data), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["closed_trades"] == 2
    assert payload["llm"]["calls"] == 1
    assert payload["coin"] == "BTC"


def test_review_cli_without_state(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert main(["review", "--data-dir", str(tmp_path / "nowhere")]) == 1


def test_truncated_history_suppresses_equity_bridge():
    # 200 fills means the state store may have dropped older ones; the residual
    # would silently absorb them, so the bridge must report nothing instead.
    fills = [Fill(1, Side.LONG, 1, 100, 0.01, "entry"),
             Fill(2, Side.LONG, 1, 101, 0.01, "tp", 0.99)] * 100
    state = AccountState(equity=50.0, fills=fills)
    sc = scorecard(state, [], 100.0)
    assert sc["fills_truncated"] is True
    assert sc["funding_other"] is None

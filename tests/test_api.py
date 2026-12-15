from __future__ import annotations

import json

import httpx
import pytest

from hlbot.api import ApiError, InfoClient


def client(handler, retries=0):
    return InfoClient("https://api.example/", httpx.Client(transport=httpx.MockTransport(handler)), retries=retries)


def payload(request):
    return json.loads(request.content)


def test_candles_parse_and_sort():
    rows = [
        {"t": 2000, "o": "2", "h": "3", "l": "1", "c": "2", "v": "5"},
        {"t": 1000, "o": "1", "h": "2", "l": "0.5", "c": "1", "v": "5"},
    ]

    def handler(request):
        assert payload(request)["type"] == "candleSnapshot"
        assert payload(request)["req"]["coin"] == "BTC"
        return httpx.Response(200, json=rows)

    c = client(handler)
    out = c.candles("BTC", "1h", 0, 9_999_999)
    assert [x.ts for x in out] == [1000, 2000]
    assert out[0].close == 1.0


def test_malformed_candle_rejected():
    def handler(request):
        return httpx.Response(200, json=[{"t": 1, "o": "x", "h": "2", "l": "1", "c": "2"}])

    with pytest.raises(ApiError, match="malformed candle"):
        client(handler).candles("BTC", "1h", 0, 1)


def test_non_json_candle_rejected():
    def handler(request):
        return httpx.Response(200, text="nope")

    with pytest.raises(ApiError, match="non-JSON"):
        client(handler).candles("BTC", "1h", 0, 1)


def test_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(422, text="bad")

    with pytest.raises(ApiError, match="422"):
        client(handler, retries=3).meta()
    assert len(calls) == 1


def test_server_error_is_retried(monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"universe": []})

    monkeypatch.setattr("hlbot.api.time.sleep", lambda _s: None)
    assert client(handler, retries=2).meta() == {}
    assert len(calls) == 2


def test_meta_skips_delisted():
    def handler(request):
        return httpx.Response(200, json={"universe": [
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
            {"name": "OLD", "szDecimals": 1, "maxLeverage": 3, "isDelisted": True},
        ]})

    assets = client(handler).meta()
    assert set(assets) == {"BTC"}
    assert assets["BTC"].sz_decimals == 5


def test_mid_and_spread():
    def handler(request):
        if payload(request)["type"] == "allMids":
            return httpx.Response(200, json={"BTC": "100.0"})
        return httpx.Response(200, json={"levels": [
            [{"px": "99.9", "sz": "1", "n": 1}],
            [{"px": "100.1", "sz": "1", "n": 1}],
        ]})

    c = client(handler)
    assert c.mid("BTC") == 100.0
    assert c.spread_bps("BTC") == pytest.approx(20.0)


def test_empty_book_fails():
    def handler(request):
        return httpx.Response(200, json={"levels": [[], []]})

    with pytest.raises(ApiError, match="empty book"):
        client(handler).spread_bps("BTC")


def test_missing_mid_fails():
    def handler(request):
        return httpx.Response(200, json={})

    with pytest.raises(ApiError, match="no mid"):
        client(handler).mid("BTC")


def test_funding_parse():
    def handler(request):
        return httpx.Response(200, json=[{"universe": [{"name": "BTC"}]}, [{"funding": "0.0001"}]])

    assert client(handler).funding("BTC") == pytest.approx(0.0001)


def test_funding_history_pages_and_stops_at_end():
    # API pages are 500 rows; a short final page ends the walk.
    page1 = [{"coin": "BTC", "fundingRate": str(i * 1e-6), "time": 1000 + i}
             for i in range(500)]
    page2 = [
        {"coin": "BTC", "fundingRate": "0.0003", "time": 2000},
        {"coin": "BTC", "fundingRate": "0.0004", "time": 4000},
    ]
    pages = {1000: page1, 1500: page2, 4001: []}
    calls = []

    def handler(request):
        body = payload(request)
        assert body["type"] == "fundingHistory"
        calls.append(body["startTime"])
        return httpx.Response(200, json=pages.get(body["startTime"], []))

    out = client(handler).funding_history("BTC", 1000, 3500)
    assert out[0] == (1000, 0.0)
    assert out[499] == (1499, 499 * 1e-6)
    assert out[-1] == (2000, 0.0003)  # 4000 is past endTime and dropped
    assert calls == [1000, 1500]


def test_user_non_funding_ledger_updates_posts_type():
    def handler(request):
        body = payload(request)
        assert body["type"] == "userNonFundingLedgerUpdates"
        assert body["user"].startswith("0x")
        assert body["startTime"] == 1000
        return httpx.Response(200, json=[
            {"time": 1001, "delta": {"type": "deposit", "usdcValue": "10"}},
        ])

    rows = client(handler).user_non_funding_ledger_updates("0xabc", 1000)
    assert rows[0]["delta"]["type"] == "deposit"

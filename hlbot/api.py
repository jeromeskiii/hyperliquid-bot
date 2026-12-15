"""Thin Hyperliquid info client over HTTP.

Read-only: everything here is unsigned. Orders go through the SDK in
``broker.LiveBroker``. Retries are bounded and only for transport, 429 and 5xx.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .models import Candle


class ApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class Asset:
    name: str
    sz_decimals: int
    max_leverage: int


class InfoClient:
    def __init__(self, base_url: str, client: httpx.Client | None = None, retries: int = 3) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = retries
        self._client = client or httpx.Client(timeout=15.0, headers={"content-type": "application/json"})
        self._last_call = 0.0
        self._min_gap = 0.12  # ~8 req/s, well under the public info budget

    def close(self) -> None:
        self._client.close()

    def _post(self, payload: dict[str, Any]) -> Any:
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            gap = self._min_gap - (time.monotonic() - self._last_call)
            if gap > 0:
                time.sleep(gap)
            self._last_call = time.monotonic()
            try:
                res = self._client.post(f"{self.base_url}/info", json=payload)
            except httpx.HTTPError as error:
                last = error
            else:
                if res.status_code == 200:
                    try:
                        return res.json()
                    except ValueError as error:
                        raise ApiError(f"non-JSON info response: {error}") from error
                if res.status_code != 429 and res.status_code < 500:
                    raise ApiError(f"info {payload.get('type')} failed {res.status_code}: {res.text[:300]}")
                last = ApiError(f"info {payload.get('type')} failed {res.status_code}")
            if attempt < self.retries:
                time.sleep(min(8.0, 0.5 * 2**attempt) + random.random() * 0.2)
        raise ApiError(str(last))

    def meta(self) -> dict[str, Asset]:
        raw = self._post({"type": "meta"})
        assets: dict[str, Asset] = {}
        for item in raw.get("universe", []):
            if item.get("isDelisted"):
                continue
            assets[item["name"]] = Asset(item["name"], int(item["szDecimals"]), int(item["maxLeverage"]))
        return assets

    def asset_ctxs(self) -> dict[str, dict[str, Any]]:
        raw = self._post({"type": "metaAndAssetCtxs"})
        meta, ctxs = raw
        out: dict[str, dict[str, Any]] = {}
        for item, ctx in zip(meta.get("universe", []), ctxs, strict=False):
            out[item["name"]] = ctx
        return out

    def funding(self, coin: str) -> float | None:
        ctx = self.asset_ctxs().get(coin)
        if not ctx:
            return None
        try:
            return float(ctx["funding"])
        except (KeyError, TypeError, ValueError):
            return None

    def funding_history(self, coin: str, start_ms: int, end_ms: int | None = None) -> list[tuple[int, float]]:
        """Hourly funding settlements in ``[start_ms, end_ms]`` (rate as a decimal).

        The info API returns at most 500 rows per call; this pages forward until
        the window is covered or the exchange has nothing newer.
        """
        cursor = int(start_ms)
        end = int(end_ms) if end_ms is not None else None
        out: list[tuple[int, float]] = []
        while True:
            payload: dict[str, Any] = {"type": "fundingHistory", "coin": coin, "startTime": cursor}
            if end is not None:
                payload["endTime"] = end
            raw = self._post(payload)
            if isinstance(raw, dict):
                raise ApiError(f"fundingHistory returned {raw}")
            if not raw:
                break
            progressed = False
            for row in raw:
                try:
                    ts = int(row["time"])
                    rate = float(row["fundingRate"])
                except (KeyError, TypeError, ValueError) as error:
                    raise ApiError(f"malformed funding row: {row!r}") from error
                if ts < cursor:
                    continue
                if end is not None and ts > end:
                    return out
                out.append((ts, rate))
                progressed = True
            last_ts = int(raw[-1]["time"])
            nxt = last_ts + 1
            if not progressed or nxt <= cursor:
                break
            cursor = nxt
            if end is not None and cursor > end:
                break
            if len(raw) < 500:
                break
        return out

    def candles(self, coin: str, interval: str, start_ms: int, end_ms: int) -> list[Candle]:
        raw = self._post({"type": "candleSnapshot",
                          "req": {"coin": coin, "interval": interval,
                                  "startTime": int(start_ms), "endTime": int(end_ms)}})
        if isinstance(raw, dict):
            raise ApiError(f"candleSnapshot returned {raw}")
        out = []
        for row in raw:
            try:
                out.append(Candle(int(row["t"]), float(row["o"]), float(row["h"]),
                                  float(row["l"]), float(row["c"]), float(row["v"])))
            except (KeyError, TypeError, ValueError) as error:
                raise ApiError(f"malformed candle: {row!r}") from error
        out.sort(key=lambda c: c.ts)
        return out

    def mid(self, coin: str) -> float:
        mids = self._post({"type": "allMids"})
        try:
            return float(mids[coin])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError(f"no mid for {coin}") from error

    def spread_bps(self, coin: str) -> float:
        book = self._post({"type": "l2Book", "coin": coin})
        levels = book.get("levels") or []
        try:
            bid = float(levels[0][0]["px"])
            ask = float(levels[1][0]["px"])
        except (IndexError, KeyError, TypeError, ValueError) as error:
            raise ApiError(f"empty book for {coin}") from error
        mid = (bid + ask) / 2
        return (ask - bid) / mid * 10_000 if mid else float("inf")

    def user_state(self, address: str) -> dict[str, Any]:
        return self._post({"type": "clearinghouseState", "user": address})

    def spot_state(self, address: str) -> dict[str, Any]:
        return self._post({"type": "spotClearinghouseState", "user": address})

    def user_abstraction(self, address: str) -> str:
        state = self._post({"type": "userAbstraction", "user": address})
        return state if isinstance(state, str) else "default"

    def extra_agents(self, address: str) -> list[dict[str, Any]]:
        return self._post({"type": "extraAgents", "user": address})

    def user_fills(self, address: str) -> list[dict[str, Any]]:
        return self._post({"type": "userFills", "user": address})

    def user_non_funding_ledger_updates(
        self, address: str, start_ms: int, end_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Deposits, withdrawals, transfers and other non-funding ledger rows."""
        payload: dict[str, Any] = {
            "type": "userNonFundingLedgerUpdates",
            "user": address,
            "startTime": int(start_ms),
        }
        if end_ms is not None:
            payload["endTime"] = int(end_ms)
        raw = self._post(payload)
        if isinstance(raw, dict):
            raise ApiError(f"userNonFundingLedgerUpdates returned {raw}")
        return list(raw)

    def portfolio(self, address: str) -> list[Any]:
        """Account-value and PnL history buckets (``day``, ``week``, ...)."""
        return self._post({"type": "portfolio", "user": address})

    def open_orders(self, address: str) -> list[dict[str, Any]]:
        return self._post({"type": "openOrders", "user": address})

    def frontend_open_orders(self, address: str) -> list[dict[str, Any]]:
        """Open orders with trigger metadata (``isTrigger``, ``triggerPx``)."""
        return self._post({"type": "frontendOpenOrders", "user": address})

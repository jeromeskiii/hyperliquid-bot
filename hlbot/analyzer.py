#!/usr/bin/env python3
"""
Hyperliquid wallet forensic analyzer.

Three questions, in order:
  1. What does it do?      -> instruments, sizing, maker/taker, direction bias, entry timing
  2. Skill or luck?        -> round-trip trades, win rate, profit factor, t-test, concentration
  3. Does it still work?   -> net realized PnL, fees/funding, recent decay, vol regime, live exposure

Data: Hyperliquid public info API (fills, TWAP slice fills, funding, portfolio,
clearinghouse, spot balances, open orders, candles), Binance.US (BTC hourly RV).

Usage:
  hlbot analyze 0xWALLET [--days 90] [--max-trades 100000] [--refresh]
  python -m hlbot.analyzer 0xWALLET ...

Needs the optional analyzer dependencies: ``pip install -e '.[analyzer]'``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

try:
    from scipy import stats
except ImportError:  # pragma: no cover
    stats = None

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = ROOT / "data" / "analyzer-hyperliquid"
DEFAULT_REPORT_DIR = ROOT / "reports"
DATA_DIR = DEFAULT_DATA_DIR
REPORT_DIR = DEFAULT_REPORT_DIR

HL_INFO = "https://api.hyperliquid.xyz/info"
BINANCE_US = "https://api.binance.us/api/v3"

SPOT_DIRS = {"Buy", "Sell", "Spot Dust Conversion"}
UA = {"User-Agent": "hl-analyzer/1.0"}

CANDLE_LIMIT = 5000
CANDLE_INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}


# ----------------------------------------------------------------------------- utils
def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    return s


def hl_info(session, body: dict, timeout: int = 40, retries: int = 7):
    """POST to Hyperliquid /info with polite retry/backoff on 429/5xx."""
    last = None
    last_status = None
    for attempt in range(retries):
        try:
            r = session.post(HL_INFO, json=body, timeout=timeout)
            if r.status_code == 200:
                time.sleep(0.12)
                return r.json()
            if r.status_code == 429 or r.status_code >= 500:
                last_status = r.status_code
                wait = min(25.0, 1.5 * (2 ** attempt))
                log(f"  hl {body.get('type')} HTTP {r.status_code}, sleeping {wait:.1f}s...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            last = exc
            if attempt == retries - 1:
                raise
            time.sleep(min(15.0, 1.2 * (attempt + 1)))
    if last:
        raise last
    raise RuntimeError(f"hl {body.get('type')} failed after {retries} retries (HTTP {last_status})")


def get_json(session, url, params=None, timeout=30, retries=4):
    last = None
    last_status = None
    for attempt in range(retries):
        try:
            r = session.get(url, params=params, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                last_status = r.status_code
                time.sleep(1.2 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:  # noqa: PERF203
            last = exc
            if attempt == retries - 1:
                raise
            time.sleep(1.0 * (attempt + 1))
    if last:
        raise last
    raise RuntimeError(f"GET {url} failed after {retries} retries (HTTP {last_status})")


def load_json_cache(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return {}
    return {}


def save_json_cache(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def _save_parquet_atomic(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


def safe_float(x, default=0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s))


# ----------------------------------------------------------------------------- fetch fills
def _fetch_paged_fills_with_status(session, wallet: str, typ: str, start_ms: int, max_rows: int, nested: bool):
    """Fetch all fills for a type from start_ms using inclusive timestamp pagination."""
    rows = []
    seen = set()
    start = int(start_ms)
    end = int(time.time() * 1000) + 86_400_000
    pages = 0
    errored = False
    while True:
        body = {"type": typ, "user": wallet, "startTime": start, "endTime": end}
        try:
            js = hl_info(session, body)
        except (RuntimeError, requests.RequestException) as exc:
            log(f"  {typ} fetch incomplete after retries: {exc}")
            errored = True
            break
        if not js or not isinstance(js, list):
            break
        pages += 1
        new = 0
        for item in js:
            f = item.get("fill", item) if nested else item
            tid = f.get("tid")
            if tid in seen:
                continue
            seen.add(tid)
            rows.append(f)
            new += 1
        last = max(int((item.get("fill", item) if nested else item).get("time", 0)) for item in js)
        if len(js) < 2000 or new == 0:
            break
        if last <= start and new < 2000:
            break
        start = last  # inclusive to avoid dropping same-millisecond fills at page boundary
        if pages % 5 == 0:
            log(f"  {typ}: {len(rows):,} fills fetched...")
        if pages >= 100:
            break
    return rows, bool(pages >= 100 or errored), errored


def _fetch_paged_fills(session, wallet: str, typ: str, start_ms: int, max_rows: int, nested: bool):
    rows, truncated, _ = _fetch_paged_fills_with_status(session, wallet, typ, start_ms, max_rows, nested)
    return rows, truncated


def load_fills(session, wallet: str, start_ms: int, max_trades: int, include_twap: bool, refresh: bool):
    flag = "twap" if include_twap else "notwap"
    cache = DATA_DIR / "fills" / f"{wallet.lower()}_{flag}_{start_ms}.parquet"
    trunc_file = cache.with_suffix(".truncated")
    if cache.exists() and not refresh:
        try:
            df = pd.read_parquet(cache)
            if max_trades and len(df) > max_trades:
                df = df.iloc[-max_trades:].reset_index(drop=True)
                return df, True
            return df, trunc_file.exists()
        except Exception as exc:
            log(f"  corrupt fills cache {cache.name} ({exc}); refetching...")
            cache.unlink(missing_ok=True)
            trunc_file.unlink(missing_ok=True)

    log(f"Fetching fills for {wallet}...")
    regular, trunc1, err1 = _fetch_paged_fills_with_status(session, wallet, "userFillsByTime", start_ms, max_trades, False)
    twap, trunc2, err2 = [], False, False
    if include_twap:
        log("Fetching TWAP slice fills...")
        twap, trunc2, err2 = _fetch_paged_fills_with_status(session, wallet, "userTwapSliceFillsByTime", start_ms, max_trades, True)

    rows = []
    seen = set()
    for f in regular:
        tid = f.get("tid")
        if tid in seen:
            continue
        seen.add(tid)
        g = dict(f)
        g["source"] = "fill"
        rows.append(g)
    for f in twap:
        tid = f.get("tid")
        if tid in seen:
            continue
        seen.add(tid)
        g = dict(f)
        g["source"] = "twap"
        rows.append(g)

    if not rows:
        return pd.DataFrame(), bool(trunc1 or trunc2)

    # Preserve API order within the same timestamp; time sorting is stable.
    rows.sort(key=lambda x: int(x.get("time", 0)))
    df = pd.DataFrame(rows)
    keep = ["coin", "px", "sz", "side", "time", "dir", "closedPnl", "fee", "crossed",
            "startPosition", "tid", "oid", "hash", "twapId", "feeToken", "source"]
    for c in keep:
        if c not in df.columns:
            df[c] = np.nan
    df = df[keep].copy()
    df["coin"] = df["coin"].fillna("?").astype(str)
    df["dir"] = df["dir"].fillna("").astype(str)
    for c in ("px", "sz", "time", "closedPnl", "fee", "startPosition"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["time", "px", "sz"]).reset_index(drop=True)
    df["time"] = df["time"].astype("int64")
    df["notional"] = df["px"] * df["sz"]
    df["is_spot"] = df["dir"].isin(SPOT_DIRS) | df["coin"].str.startswith("@") | df["coin"].str.contains("/", regex=False)
    entry_dir = {
        "Open Long": 1, "Short > Long": 1, "Buy": 1,
        "Open Short": -1, "Long > Short": -1,
    }
    df["entry_direction"] = df["dir"].map(entry_dir).fillna(0).astype(int)
    df["crossed"] = df["crossed"].fillna(True).astype(bool)
    df["dt"] = pd.to_datetime(df["time"], unit="ms", utc=True)
    df["date"] = df["dt"].dt.tz_localize(None).dt.normalize()

    truncated = bool(trunc1 or trunc2)
    if max_trades and len(df) > max_trades:
        df = df.iloc[-max_trades:].reset_index(drop=True)
        truncated = True
    if not (err1 or err2):
        _save_parquet_atomic(df, cache)
        if truncated:
            trunc_file.write_text("1")
        elif trunc_file.exists():
            trunc_file.unlink()
    log(f"Fetched {len(df):,} fills" + (" (truncated)" if truncated else ""))
    return df, truncated


# ----------------------------------------------------------------------------- fetch funding
def fetch_funding(session, wallet: str, refresh: bool) -> pd.DataFrame:
    cache = DATA_DIR / "funding" / f"{wallet.lower()}.parquet"
    if cache.exists() and not refresh:
        try:
            return pd.read_parquet(cache)
        except Exception as exc:
            log(f"  corrupt funding cache {cache.name} ({exc}); refetching...")
            cache.unlink(missing_ok=True)
    rows = []
    seen = set()
    start = 0
    end = int(time.time() * 1000) + 86_400_000
    pages = 0
    failed = False
    while True:
        try:
            js = hl_info(session, {"type": "userFunding", "user": wallet, "startTime": start, "endTime": end})
        except Exception as exc:
            log(f"userFunding failed: {exc}")
            failed = True
            break
        if not js or not isinstance(js, list):
            break
        pages += 1
        new = 0
        for item in js:
            d = item.get("delta") or {}
            key = (item.get("time"), item.get("hash"), d.get("coin"), d.get("usdc"))
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "time": int(item.get("time", 0)),
                "coin": str(d.get("coin", "?")),
                "usdc": safe_float(d.get("usdc")),
                "szi": safe_float(d.get("szi")),
                "fundingRate": safe_float(d.get("fundingRate")),
            })
            new += 1
        last = max(int(x.get("time", 0)) for x in js)
        if len(js) < 500 or new == 0:
            break
        if last <= start:
            break
        start = last  # inclusive
        if pages >= 80:
            break
    if not rows:
        df = pd.DataFrame(columns=["time", "coin", "usdc", "szi", "fundingRate"])
    else:
        df = pd.DataFrame(rows).drop_duplicates(subset=["time", "coin", "usdc"]).sort_values("time").reset_index(drop=True)
        df["dt"] = pd.to_datetime(df["time"], unit="ms", utc=True)
        df["date"] = df["dt"].dt.tz_localize(None).dt.normalize()
    if not failed:
        try:
            _save_parquet_atomic(df, cache)
        except Exception:
            pass
    log(f"Fetched {len(df):,} funding rows")
    return df


# ----------------------------------------------------------------------------- fetch account state
def fetch_account(session, wallet: str, refresh: bool) -> dict:
    cache = DATA_DIR / "account" / f"{wallet.lower()}.json"
    if cache.exists() and not refresh:
        data = load_json_cache(cache)
        if data:
            return data
    out = {}
    calls = {
        "clearinghouse": {"type": "clearinghouseState", "user": wallet},
        "spot": {"type": "spotClearinghouseState", "user": wallet},
        "open_orders": {"type": "openOrders", "user": wallet},
        "portfolio": {"type": "portfolio", "user": wallet},
    }
    failed = False
    for key, body in calls.items():
        try:
            out[key] = hl_info(session, body)
        except Exception as exc:
            log(f"{key} failed: {exc}")
            failed = True
            out[key] = [] if key == "open_orders" else {}
    if not failed:
        save_json_cache(cache, out)
    return out


# ----------------------------------------------------------------------------- candles / RV
def fetch_candles(session, coin: str, interval: str, start_ms: int, end_ms: int, refresh: bool = False) -> pd.DataFrame:
    """Fetch Hyperliquid candles. Endpoint returns the most recent <=5000 in a window, so page backwards."""
    ms = CANDLE_INTERVAL_MS.get(interval, 900_000)
    start_day = int(start_ms // 86_400_000)
    end_day = int(end_ms // 86_400_000)
    cache = DATA_DIR / "candles" / f"{safe_name(coin)}_{interval}_{start_day}_{end_day}.parquet"
    if cache.exists() and not refresh:
        try:
            out = pd.read_parquet(cache)
            out["t"] = pd.to_numeric(out["t"], errors="coerce")
            out["c"] = pd.to_numeric(out["c"], errors="coerce")
            return out.dropna(subset=["t", "c"]).sort_values("t").reset_index(drop=True)
        except Exception as exc:
            log(f"  corrupt candles cache {cache.name} ({exc}); refetching...")
            cache.unlink(missing_ok=True)

    rows = []
    cur_end = int(end_ms)
    pages = 0
    failed = False
    while cur_end > start_ms and pages < 25:
        try:
            js = hl_info(session, {
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": interval, "startTime": int(start_ms), "endTime": int(cur_end)},
            })
        except Exception as exc:
            log(f"  candles {coin} {interval} failed: {exc}")
            failed = True
            break
        if not js or not isinstance(js, list):
            break
        pages += 1
        rows.extend(js)
        times = [int(x.get("t", 0)) for x in js if x.get("t") is not None]
        if not times:
            break
        earliest = min(times)
        if len(js) < CANDLE_LIMIT:
            break
        nxt = earliest - 1
        if nxt >= cur_end or nxt < start_ms:
            break
        cur_end = nxt

    if not rows:
        return pd.DataFrame(columns=["t", "c"])
    df = pd.DataFrame(rows)
    for c in ("t", "c", "o", "h", "l", "v"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["t", "c"]).drop_duplicates("t", keep="last").sort_values("t").reset_index(drop=True)
    out = df[[c for c in ("t", "c", "o", "h", "l", "v") if c in df.columns]].copy()
    if not failed:
        try:
            _save_parquet_atomic(out, cache)
        except Exception:
            pass
    return out


def fetch_btc_daily_rv(session, start_date: pd.Timestamp, end_date: pd.Timestamp, refresh: bool = False) -> pd.DataFrame:
    cache = DATA_DIR / "btc_rv" / f"{start_date.date()}_{end_date.date()}.parquet"
    if cache.exists() and not refresh:
        try:
            out = pd.read_parquet(cache)
            out["date"] = pd.to_datetime(out["date"])
            return out
        except Exception as exc:
            log(f"  corrupt btc_rv cache {cache.name} ({exc}); refetching...")
            cache.unlink(missing_ok=True)
    # Pull a week before start so 7d RV exists at the start of the PnL series.
    start_ms = int((start_date - pd.Timedelta(days=7)).timestamp() * 1000)
    end_ms = int((end_date + pd.Timedelta(days=1)).timestamp() * 1000)
    rows = []
    cur = start_ms
    failed = False
    while cur < end_ms:
        try:
            js = get_json(session, f"{BINANCE_US}/klines", params={
                "symbol": "BTCUSDT", "interval": "1h", "startTime": cur, "endTime": end_ms, "limit": 1000
            })
        except Exception as exc:
            log(f"binance.us klines failed: {exc}")
            failed = True
            break
        if not js:
            break
        rows.extend(js)
        last = int(js[-1][0])
        if len(js) < 1000 and last + 3_600_000 >= end_ms:
            break
        cur = last + 3_600_000
    if not rows:
        return pd.DataFrame()
    k = pd.DataFrame(rows, columns=["open_time", "open", "high", "low", "close", "volume",
                                    "close_time", "qvol", "n", "tbb", "tbq", "ignore"])
    k["open_time"] = pd.to_numeric(k["open_time"])
    k["close"] = pd.to_numeric(k["close"])
    k = k.drop_duplicates("open_time").sort_values("open_time")
    k["dt"] = pd.to_datetime(k["open_time"], unit="ms", utc=True)
    k["ret"] = k["close"].pct_change()
    k["date"] = k["dt"].dt.tz_localize(None).dt.normalize()
    rv = k.groupby("date").agg(rv_daily=("ret", lambda r: float(np.sqrt(np.nansum(r ** 2)) * 100))).reset_index()
    rv["rv_ann_pct"] = rv["rv_daily"] * math.sqrt(365)
    rv["rv7"] = rv["rv_daily"].rolling(7, min_periods=3).mean()
    if not failed:
        try:
            _save_parquet_atomic(rv, cache)
        except Exception:
            pass
    return rv


# ----------------------------------------------------------------------------- trade reconstruction
def reconstruct_episodes(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    """Build per-coin round-trip position episodes from fills (regular + TWAP)."""
    if df.empty:
        empty_cols = ["coin", "side", "kind", "start_ms", "end_ms", "hold_hours", "open_sz",
                      "open_notional", "volume", "pnl", "fees", "net", "roi_pct", "n_fills",
                      "entry_known", "status"]
        return pd.DataFrame(columns=empty_cols), pd.DataFrame(columns=empty_cols), 0.0

    eps = []
    open_eps = {}
    coin_spot = df.groupby("coin")["is_spot"].any().to_dict()
    mismatches = 0

    def new_ep(coin, side, t, open_sz, open_notional, fees, entry_known):
        return {
            "coin": coin, "side": side, "kind": "spot" if coin_spot.get(coin) else "perp",
            "start_ms": int(t), "open_sz": float(open_sz), "open_notional": float(open_notional),
            "volume": 0.0, "pnl": 0.0, "fees": float(fees), "n_fills": 0, "entry_known": bool(entry_known),
        }

    # Group by coin then timestamp; preserves chronological order inside each coin.
    for coin, cdf in df.groupby("coin", sort=False):
        is_spot_coin = bool(coin_spot.get(coin, False))
        first_row = cdf.iloc[0]
        pos = safe_float(first_row["startPosition"])
        ep = None
        if abs(pos) > 1e-9:
            px0 = safe_float(first_row["px"])
            ep = new_ep(coin, "long" if pos > 0 else "short", int(first_row["time"]),
                        abs(pos), abs(pos) * px0, 0.0, False)

        for t, grp in cdf.groupby("time", sort=False):
            t = int(t)
            delta = float(((grp["side"] == "B").astype(int) * 2 - 1).mul(grp["sz"]).sum())
            starts = [safe_float(x) for x in grp["startPosition"].tolist()]
            tol_match = max(1e-4, 1e-6 * abs(pos))
            if pos == 0:
                # zero start is common; require actual match within tolerance
                matched = any(abs(s - pos) <= 1e-6 for s in starts)
            else:
                matched = any(abs(s - pos) <= tol_match for s in starts)
            if not matched:
                mismatches += 1
                # Re-sync to the earliest start position in the batch chain.
                newpos = min(starts) if delta >= 0 else max(starts)
                pos = newpos
                if abs(pos) > 1e-9 and ep is None:
                    px0 = safe_float(grp["px"].iloc[0])
                    ep = new_ep(coin, "long" if pos > 0 else "short", t,
                                abs(pos), abs(pos) * px0, 0.0, False)

            before = pos
            after = before + delta
            tol_flat = 1e-8 * max(1.0, abs(before), abs(after))
            if is_spot_coin and after < 0 and abs(after) <= 1e-6 * max(1.0, abs(before)):
                after = 0.0
            if abs(after) <= tol_flat:
                after = 0.0

            tot_sz = float(grp["sz"].sum())
            notional = float(grp["notional"].sum())
            vwap = notional / tot_sz if tot_sz else 0.0
            closed = float(grp["closedPnl"].sum())
            fees = float(grp["fee"].sum())
            n_fills = int(len(grp))

            flip = before * after < -1e-16
            if abs(before) <= tol_flat:
                close_sz, open_sz = 0.0, abs(after)
            elif flip:
                close_sz, open_sz = abs(before), abs(after)
            elif abs(after) <= tol_flat:
                close_sz, open_sz = abs(before), 0.0
            elif abs(after) < abs(before):
                close_sz, open_sz = abs(before) - abs(after), 0.0
            else:
                close_sz, open_sz = 0.0, abs(after) - abs(before)

            denom = close_sz + open_sz
            if denom > 0:
                fee_close = fees * close_sz / denom
                fee_open = fees * open_sz / denom
            else:
                fee_close = fees
                fee_open = 0.0

            # Preexisting position being closed without an episode (should be rare after resync).
            if ep is None and (abs(before) > tol_flat or close_sz > 0 or abs(closed) > 0):
                prev_px = safe_float(grp["px"].iloc[0])
                ep = new_ep(coin, "long" if before > 0 else "short", t,
                            abs(before), abs(before) * prev_px, 0.0, False)

            if ep is None and open_sz > 0:
                ep = new_ep(coin, "long" if after > 0 else "short", t, 0.0, 0.0, 0.0, True)

            if ep is not None:
                ep["n_fills"] += n_fills
                ep["volume"] += notional
                if close_sz > 0 or abs(closed) > 1e-12:
                    ep["pnl"] += closed
                    ep["fees"] += fee_close
                if open_sz > 0 and not flip:
                    ep["open_sz"] += open_sz
                    ep["open_notional"] += open_sz * vwap
                    ep["fees"] += fee_open

                if after == 0.0 or flip:
                    ep["end_ms"] = t
                    eps.append(ep)
                    ep = None
                    if flip and open_sz > 0:
                        ep = new_ep(coin, "long" if after > 0 else "short", t,
                                    open_sz, open_sz * vwap, fee_open, True)
                        ep["n_fills"] = n_fills
                        ep["volume"] = notional
            pos = after

        if ep is not None:
            open_eps[coin] = ep

    rows = list(eps) + list(open_eps.values())
    if not rows:
        return pd.DataFrame(), pd.DataFrame(), 0.0
    out = pd.DataFrame(rows)
    out["net"] = out["pnl"] - out["fees"]
    out["hold_hours"] = np.where(
        out["end_ms"].notna(),
        (out["end_ms"].fillna(out["start_ms"]) - out["start_ms"]) / 3_600_000.0,
        np.nan,
    )
    out["roi_pct"] = np.where(out["open_notional"] > 0, out["net"] / out["open_notional"] * 100.0, np.nan)
    out["status"] = np.where(out["end_ms"].notna(), "closed", "open")
    closed = out[out["status"] == "closed"].copy().reset_index(drop=True)
    opened = out[out["status"] == "open"].copy().reset_index(drop=True)
    return closed, opened, mismatches


# ----------------------------------------------------------------------------- entry timing
def entry_timing(session, fills: pd.DataFrame, lookback_specs, mom_days: int = 30,
                 max_coins: int = 8, interval: str = "15m", refresh: bool = False) -> dict:
    """Compare entry direction against prior price move on Hyperliquid candles."""
    if fills.empty:
        return {"n_entries": 0, "by_lookback": {}}
    entries = fills[(fills["entry_direction"] != 0) & (~fills["is_spot"])].copy()
    if entries.empty:
        return {"n_entries": 0, "by_lookback": {}}
    end_ms = int(entries["time"].max())
    start_ms = end_ms - int(mom_days * 86_400_000)
    win = entries[entries["time"] >= start_ms].copy()
    if win.empty:
        win = entries.copy()
    coins = win["coin"].value_counts().head(max_coins).index.tolist()
    interval_ms = CANDLE_INTERVAL_MS.get(interval, 900_000)
    max_lb_ms = max(ms for ms, _ in lookback_specs)

    acc = {label: {"valid": 0, "aligned": 0, "n_up": 0, "n_down": 0} for _, label in lookback_specs}
    coins_used = []
    coins_skipped = []
    n_entries_considered = 0

    for coin in coins:
        sub = win[win["coin"] == coin].copy()
        if sub.empty:
            continue
        c_start = int(sub["time"].min()) - max_lb_ms - 2 * interval_ms
        c_end = int(sub["time"].max()) + interval_ms
        try:
            candles = fetch_candles(session, coin, interval, c_start, c_end, refresh)
        except Exception as exc:
            log(f"  candles {coin} failed: {exc}")
            candles = pd.DataFrame()
        if candles.empty:
            coins_skipped.append(coin)
            continue
        coins_used.append(coin)
        n_entries_considered += len(sub)
        close = candles["c"].to_numpy(dtype="float64")
        close_ts = (candles["t"].to_numpy(dtype="int64") + interval_ms)
        sub_ts = sub["time"].to_numpy(dtype="int64")
        dirs = sub["entry_direction"].to_numpy(dtype="int64")
        # Only use bars that had closed by entry time.
        idx_now = np.searchsorted(close_ts, sub_ts, side="right") - 1
        for lb_ms, label in lookback_specs:
            idx_past = np.searchsorted(close_ts, sub_ts - lb_ms, side="right") - 1
            valid = (idx_now >= 0) & (idx_past >= 0)
            if not valid.any():
                continue
            pt = close[idx_now[valid]]
            pp = close[idx_past[valid]]
            d = dirs[valid]
            good = np.isfinite(pt) & np.isfinite(pp) & (pp > 0) & (pt > 0)
            if not good.any():
                continue
            ret = pt[good] / pp[good] - 1.0
            d = d[good]
            nz = ret != 0
            ret = ret[nz]
            d = d[nz]
            if len(ret) == 0:
                continue
            aligned = np.sign(ret) == d
            acc[label]["valid"] += int(len(ret))
            acc[label]["aligned"] += int(aligned.sum())
            acc[label]["n_up"] += int((d > 0).sum())
            acc[label]["n_down"] += int((d < 0).sum())

    by_lb = {}
    for label in [lab for _, lab in lookback_specs]:
        a = acc[label]
        n = a["valid"]
        if n == 0:
            continue
        frac = a["aligned"] / n
        z = (frac - 0.5) / math.sqrt(0.25 / n)
        by_lb[label] = {
            "n": n,
            "aligned_pct": frac * 100.0,
            "z_vs_50": z,
            "directional_entries_pct_long": (a["n_up"] / (a["n_up"] + a["n_down"]) * 100.0) if (a["n_up"] + a["n_down"]) else None,
        }
    return {
        "n_entries": int(len(entries)),
        "n_entries_window": int(len(win)),
        "n_entries_considered": int(n_entries_considered),
        "days_window": int(mom_days),
        "interval": interval,
        "coins_used": coins_used,
        "coins_skipped": coins_skipped[:10],
        "by_lookback": by_lb,
    }


# ----------------------------------------------------------------------------- skill
def analyze_skill(closed: pd.DataFrame, open_trades: pd.DataFrame, fee_bps: float) -> dict:
    if closed.empty:
        return {"n_closed_trades": 0}
    t = closed.copy()
    # exclude dust episodes with no real open/close size
    t = t[(t["open_sz"].abs() > 1e-12) | (t["pnl"].abs() > 1e-9) | (t["fees"].abs() > 1e-9)].copy()
    if t.empty:
        return {"n_closed_trades": 0}

    n = len(t)
    wins = t[t["net"] > 0]
    losses = t[t["net"] < 0]
    flats = t[t["net"] == 0]
    n_wins, n_losses = len(wins), len(losses)
    win_rate = n_wins / n
    total_net = float(t["net"].sum())
    gross = float(t["pnl"].sum())
    fees = float(t["fees"].sum())
    volume = float(t["volume"].sum())
    avg_win = float(wins["net"].mean()) if n_wins else 0.0
    avg_loss = float(losses["net"].mean()) if n_losses else 0.0
    gross_profit = float(wins["net"].sum()) if n_wins else 0.0
    gross_loss = float(-losses["net"].sum()) if n_losses else 0.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else (float("inf") if gross_profit > 0 else None)
    payoff = (avg_win / abs(avg_loss)) if n_losses and avg_loss != 0 else None

    vals = t["net"].to_numpy(dtype="float64")
    mean = float(np.mean(vals))
    std = float(np.std(vals, ddof=1)) if n > 1 else 0.0
    t_stat = (mean / (std / math.sqrt(n))) if std > 0 and n > 1 else float("nan")
    if np.isfinite(t_stat) and n > 1:
        if stats is not None:
            p_value = float(2 * stats.t.sf(abs(t_stat), df=n - 1))
        else:
            p_value = float(2 * (1 - 0.5 * (1 + math.erf(abs(t_stat) / math.sqrt(2)))))
    else:
        p_value = None
    z_vs_50 = (win_rate - 0.5) / math.sqrt(0.25 / n) if n > 0 else None
    if z_vs_50 is not None:
        p_vs_50 = float(2 * (1 - 0.5 * (1 + math.erf(abs(z_vs_50) / math.sqrt(2)))))
    else:
        p_vs_50 = None

    # streaks
    max_win_streak = max_loss_streak = cur_w = cur_l = 0
    for v in vals:
        if v > 0:
            cur_w += 1
            cur_l = 0
        elif v < 0:
            cur_l += 1
            cur_w = 0
        else:
            cur_w = cur_l = 0
        max_win_streak = max(max_win_streak, cur_w)
        max_loss_streak = max(max_loss_streak, cur_l)

    # concentration
    by_trade = t.sort_values("net", ascending=False)
    top1 = float(by_trade["net"].iloc[0])
    top3 = float(by_trade["net"].head(3).sum())
    top1_share = (top1 / total_net * 100.0) if total_net > 0 else None
    top3_share = (top3 / total_net * 100.0) if total_net > 0 else None
    net_ex_top3 = total_net - top3

    top_trades = []
    for _, r in by_trade.head(5).iterrows():
        top_trades.append({
            "coin": r["coin"], "side": r["side"], "kind": r["kind"],
            "start": datetime.fromtimestamp(r["start_ms"] / 1000.0, timezone.utc).strftime("%Y-%m-%d"),
            "end": datetime.fromtimestamp(r["end_ms"] / 1000.0, timezone.utc).strftime("%Y-%m-%d"),
            "hold_hours": float(r["hold_hours"]) if pd.notna(r["hold_hours"]) else None,
            "net_usd": float(r["net"]), "pnl_usd": float(r["pnl"]), "fees_usd": float(r["fees"]),
            "open_notional_usd": float(r["open_notional"]),
        })

    # by side (perp closed trades; spot is long-only and kept separately in kind counts)
    by_side = {}
    for side in ("long", "short"):
        sub = t[(t["side"] == side) & (t["kind"] == "perp")]
        if sub.empty:
            continue
        by_side[side] = {
            "n": int(len(sub)),
            "win_rate_pct": float((sub["net"] > 0).mean() * 100),
            "net_pnl_usd": float(sub["net"].sum()),
            "gross_pnl_usd": float(sub["pnl"].sum()),
            "fees_usd": float(sub["fees"].sum()),
            "median_hold_hours": float(sub["hold_hours"].median()) if sub["hold_hours"].notna().any() else None,
        }

    # by coin
    by_coin = []
    for coin, g in t.groupby("coin"):
        by_coin.append({
            "coin": coin,
            "n": int(len(g)),
            "net_pnl_usd": float(g["net"].sum()),
            "gross_pnl_usd": float(g["pnl"].sum()),
            "fees_usd": float(g["fees"].sum()),
            "win_rate_pct": float((g["net"] > 0).mean() * 100),
        })
    by_coin.sort(key=lambda x: abs(x["net_pnl_usd"]), reverse=True)

    # hold buckets
    hold_buckets = []
    if t["hold_hours"].notna().any():
        bins = [0, 1, 24, 24 * 7, 1e12]
        labels = ["<1h", "1-24h", "1-7d", ">7d"]
        t["_hold_bucket"] = pd.cut(t["hold_hours"], bins=bins, labels=labels, right=False)
        for lab in labels:
            sub = t[t["_hold_bucket"] == lab]
            if sub.empty:
                continue
            roi = sub["roi_pct"].dropna()
            hold_buckets.append({
                "bucket": lab,
                "n": int(len(sub)),
                "win_rate_pct": float((sub["net"] > 0).mean() * 100),
                "net_pnl_usd": float(sub["net"].sum()),
                "avg_net_usd": float(sub["net"].mean()),
                "median_hold_hours": float(sub["hold_hours"].median()),
                "avg_roi_pct": float(roi.mean()) if len(roi) else None,
            })

    hypo_fee = volume * fee_bps / 10_000.0
    out = {
        "n_closed_trades": int(n),
        "n_perp_trades": int((t["kind"] == "perp").sum()),
        "n_spot_trades": int((t["kind"] == "spot").sum()),
        "n_open_trades": int(len(open_trades)),
        "n_entry_known": int(t["entry_known"].sum()),
        "n_wins": int(n_wins),
        "n_losses": int(n_losses),
        "n_flat": int(len(flats)),
        "win_rate_pct": float(win_rate * 100),
        "gross_pnl_usd": gross,
        "fees_usd": fees,
        "net_pnl_usd": total_net,
        "volume_usd": volume,
        "avg_trade_net_usd": mean,
        "median_trade_net_usd": float(np.median(vals)),
        "avg_win_usd": avg_win,
        "avg_loss_usd": avg_loss,
        "payoff_ratio": payoff,
        "profit_factor": profit_factor,
        "expectancy_usd": mean,
        "t_stat": float(t_stat) if np.isfinite(t_stat) else None,
        "p_value": p_value,
        "z_vs_coinflip_50": float(z_vs_50) if z_vs_50 is not None else None,
        "p_value_vs_coinflip_50": p_vs_50,
        "best_trade_usd": float(by_trade["net"].iloc[0]),
        "worst_trade_usd": float(by_trade["net"].iloc[-1]),
        "max_win_streak": int(max_win_streak),
        "max_loss_streak": int(max_loss_streak),
        "top1_share_pct": top1_share,
        "top3_share_pct": top3_share,
        "net_ex_top3_usd": float(net_ex_top3),
        "top_trades": top_trades,
        "by_side": by_side,
        "by_coin": by_coin[:12],
        "hold_buckets": hold_buckets,
        "hypo_fee_usd": float(hypo_fee),
        "hypo_net_pnl_usd": float(total_net - hypo_fee),
    }

    # trade-size / notional stats (best effort; scaling episodes inflate open_notional)
    out["median_open_notional_usd"] = float(t["open_notional"].median()) if len(t) else None
    return out


# ----------------------------------------------------------------------------- regime & live state
def parse_portfolio(portfolio) -> dict:
    out = {}
    if not isinstance(portfolio, list):
        return out
    by_name = {}
    for item in portfolio:
        if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
            by_name[item[0]] = item[1]
    for name in ("allTime", "month", "week", "day", "perpAllTime"):
        row = by_name.get(name)
        if not row:
            continue
        pnl_hist = row.get("pnlHistory") or []
        av_hist = row.get("accountValueHistory") or []
        out[name] = {
            "pnl_usd": safe_float(pnl_hist[-1][1]) if pnl_hist else None,
            "account_value_usd": safe_float(av_hist[-1][1]) if av_hist else None,
            "vlm_usd": safe_float(row.get("vlm")) if row.get("vlm") is not None else None,
        }
    return out


def parse_live(account: dict) -> dict:
    ch = account.get("clearinghouse") or {}
    margin = ch.get("marginSummary") or {}
    cross = ch.get("crossMarginSummary") or {}
    positions = []
    for ap in (ch.get("assetPositions") or []):
        p = ap.get("position", ap) if isinstance(ap, dict) else {}
        if not isinstance(p, dict):
            continue
        szi = safe_float(p.get("szi"))
        lev = p.get("leverage") or {}
        positions.append({
            "coin": p.get("coin"),
            "side": "long" if szi > 0 else ("short" if szi < 0 else "flat"),
            "size": abs(szi),
            "signed_size": szi,
            "entry_px": safe_float(p.get("entryPx")),
            "position_value_usd": safe_float(p.get("positionValue")),
            "unrealized_pnl_usd": safe_float(p.get("unrealizedPnl")),
            "leverage": lev.get("value") if isinstance(lev, dict) else None,
            "leverage_type": lev.get("type") if isinstance(lev, dict) else None,
            "liquidation_px": safe_float(p.get("liquidationPx")) if p.get("liquidationPx") is not None else None,
            "margin_used_usd": safe_float(p.get("marginUsed")),
        })
    spot = account.get("spot") or {}
    spot_balances = []
    usdc = 0.0
    for b in (spot.get("balances") or []):
        coin = b.get("coin")
        total = safe_float(b.get("total"))
        if str(coin).upper() == "USDC":
            usdc += total
        if total > 0:
            spot_balances.append({"coin": coin, "total": total})
    open_orders = account.get("open_orders") or []
    if not isinstance(open_orders, list):
        open_orders = []
    open_order_notional = 0.0
    for o in open_orders:
        if isinstance(o, dict):
            open_order_notional += abs(safe_float(o.get("sz")) * safe_float(o.get("limitPx")))
    return {
        "account_value_usd": safe_float(margin.get("accountValue")),
        "cross_account_value_usd": safe_float(cross.get("accountValue")),
        "withdrawable_usd": safe_float(ch.get("withdrawable")),
        "total_notional_usd": safe_float(margin.get("totalNtlPos")),
        "total_margin_used_usd": safe_float(margin.get("totalMarginUsed")),
        "spot_usdc": usdc,
        "spot_tokens_non_usdc": len([b for b in spot_balances if str(b["coin"]).upper() != "USDC"]),
        "spot_other_balances": [b for b in spot_balances if str(b["coin"]).upper() != "USDC"][:8],
        "positions": positions,
        "n_positions": len(positions),
        "open_orders_count": len(open_orders),
        "open_orders_notional_usd": open_order_notional,
        "unrealized_pnl_usd": float(sum(p["unrealized_pnl_usd"] for p in positions)),
    }


def build_daily(fills: pd.DataFrame, funding: pd.DataFrame) -> pd.DataFrame:
    parts = []
    if not fills.empty:
        f = fills[["date", "closedPnl", "fee", "notional"]].copy()
        f["d_closed"] = f["closedPnl"]
        f["d_fees"] = f["fee"]
        f["d_volume"] = f["notional"]
        g = f.groupby("date", as_index=False).agg(
            d_closed=("d_closed", "sum"), d_fees=("d_fees", "sum"), d_volume=("d_volume", "sum"),
            fill_count=("d_closed", "size"),
        )
        parts.append(g)
    if not funding.empty:
        fu = funding[["date", "usdc"]].copy()
        g2 = fu.groupby("date", as_index=False).agg(d_funding=("usdc", "sum"), funding_count=("usdc", "size"))
        parts.append(g2)
    if not parts:
        return pd.DataFrame()
    daily = parts[0]
    for p in parts[1:]:
        daily = daily.merge(p, on="date", how="outer")
    for c in ("d_closed", "d_fees", "d_funding", "d_volume", "fill_count", "funding_count"):
        if c not in daily.columns:
            daily[c] = 0.0
        daily[c] = pd.to_numeric(daily[c], errors="coerce").fillna(0.0)
    start = daily["date"].min()
    end = daily["date"].max()
    idx = pd.date_range(start, end, freq="D")
    daily = daily.set_index("date").reindex(idx).rename_axis("date").reset_index()
    for c in ("d_closed", "d_fees", "d_funding", "d_volume", "fill_count", "funding_count"):
        daily[c] = daily[c].fillna(0.0)
    daily["d_gross"] = daily["d_closed"] - daily["d_fees"]
    daily["d_net"] = daily["d_gross"] + daily["d_funding"]
    daily["cum_net"] = daily["d_net"].cumsum()
    daily["cum_gross"] = daily["d_gross"].cumsum()
    return daily


def analyze_regime(daily: pd.DataFrame, fills: pd.DataFrame, funding: pd.DataFrame,
                   account: dict, refresh: bool, session) -> tuple[dict, pd.DataFrame]:
    live = parse_live(account)
    portfolio = parse_portfolio(account.get("portfolio"))
    out = {
        "daily_rows": int(len(daily)),
        "live": live,
        "portfolio": portfolio,
    }
    if not daily.empty:
        start_date = daily["date"].min()
        end_date = daily["date"].max()
        rv = fetch_btc_daily_rv(session, start_date, end_date, refresh=refresh)
        merged = daily.merge(rv, on="date", how="left") if not rv.empty else daily.copy()
        if "rv7" in merged.columns:
            merged["rv7"] = merged["rv7"].ffill()
        pnl_col = "d_net"
        tail30 = daily[daily["date"] > daily["date"].max() - pd.Timedelta(days=30)]
        prev30 = daily[(daily["date"] <= daily["date"].max() - pd.Timedelta(days=30)) &
                       (daily["date"] > daily["date"].max() - pd.Timedelta(days=60))]
        tail90 = daily[daily["date"] > daily["date"].max() - pd.Timedelta(days=90)]

        gross = float(daily["d_closed"].sum())
        fees = float(daily["d_fees"].sum())
        funding = float(daily["d_funding"].sum())
        net = float(daily["d_net"].sum())
        daily_std = float(daily["d_net"].std(ddof=1)) if len(daily) > 1 else 0.0
        sharpe = (float(daily["d_net"].mean()) / daily_std * math.sqrt(365)) if daily_std > 0 else None
        out.update({
            "start": str(daily["date"].min().date()),
            "end": str(daily["date"].max().date()),
            "gross_closed_pnl_usd": gross,
            "fees_total_usd": fees,
            "funding_total_usd": funding,
            "net_realized_pnl_usd": net,
            "fee_share_of_gross_pct": (fees / gross * 100.0) if gross > 0 else None,
            "fee_bps_of_volume": (fees / float(daily["d_volume"].sum()) * 10_000.0) if daily["d_volume"].sum() > 0 else None,
            "funding_share_of_gross_pct": (funding / gross * 100.0) if gross > 0 else None,
            "last30_net_pnl_usd": float(tail30[pnl_col].sum()),
            "prev30_net_pnl_usd": float(prev30[pnl_col].sum()) if not prev30.empty else None,
            "last90_net_pnl_usd": float(tail90[pnl_col].sum()),
            "last30_win_days_pct": float((tail30[pnl_col] > 0).mean() * 100.0) if len(tail30) else None,
            "positive_days_pct": float((daily[pnl_col] > 0).mean() * 100.0) if len(daily) else None,
            "worst_day_usd": float(daily[pnl_col].min()),
            "best_day_usd": float(daily[pnl_col].max()),
            "max_drawdown_usd": float((daily["cum_net"].cummax() - daily["cum_net"]).max()),
            "sharpe_daily_ann": sharpe,
        })

        if not fills.empty:
            out["days_since_last_trade"] = float((datetime.now(timezone.utc) - fills["dt"].max().to_pydatetime()).total_seconds() / 86400.0)
            out["last_fill_utc"] = fills["dt"].max().strftime("%Y-%m-%d %H:%M UTC")
        else:
            out["days_since_last_trade"] = None
            out["last_fill_utc"] = None

        if "rv7" in merged.columns and merged["rv7"].notna().sum() >= 6:
            m = merged.dropna(subset=[pnl_col, "rv7"]).copy()
            out["corr_daily_pnl_vs_rv"] = (
                float(m[pnl_col].corr(m["rv_daily"]))
                if len(m) >= 5 and m[pnl_col].std() > 0 and m["rv_daily"].std() > 0 else None
            )
            out["corr_daily_pnl_vs_rv7"] = (
                float(m[pnl_col].corr(m["rv7"]))
                if len(m) >= 5 and m[pnl_col].std() > 0 and m["rv7"].std() > 0 else None
            )
            try:
                m["rv_tercile"] = pd.qcut(m["rv7"], 3, labels=["low_vol", "mid_vol", "high_vol"], duplicates="drop")
                out["by_vol_tercile"] = {
                    str(k): {
                        "n": int(len(g)),
                        "mean_daily_pnl": float(g[pnl_col].mean()),
                        "win_days_pct": float((g[pnl_col] > 0).mean() * 100.0),
                    }
                    for k, g in m.groupby("rv_tercile", observed=True)
                }
            except Exception:
                out["by_vol_tercile"] = {}
            out["rv_days_covered"] = int(merged["rv7"].notna().sum())
        return out, merged
    return out, daily


# ----------------------------------------------------------------------------- charts
def make_charts(out_dir: Path, daily: pd.DataFrame, merged: pd.DataFrame,
                timing: dict, skill: dict) -> str | None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return None
    panels = []
    if not daily.empty and "cum_net" in daily.columns:
        panels.append("equity")
        if "rv7" in merged.columns and merged["rv7"].notna().sum() >= 6:
            panels.append("regime")
    if timing.get("by_lookback"):
        panels.append("timing")
    if skill.get("by_coin") and len(skill["by_coin"]) > 1:
        panels.append("coins")
    if not panels:
        return None
    ncols = 2
    nrows = int(math.ceil(len(panels) / ncols))
    fig, axes = plt.subplots(nrows, ncols, figsize=(12, 4 * nrows))
    axes = np.atleast_1d(axes).ravel()
    for ax in axes[len(panels):]:
        ax.axis("off")
    for ax, name in zip(axes, panels):
        if name == "equity":
            ax.plot(daily["date"], daily["cum_net"], label="net realized (closedPnl - fees + funding)", lw=2)
            ax.plot(daily["date"], daily["cum_gross"], label="trading only (closedPnl - fees)", lw=1.2, alpha=0.8)
            ax.set_title("Cumulative realized PnL (USD)")
            ax.legend(fontsize=7)
            ax.grid(alpha=0.25)
            ax.tick_params(axis="x", labelrotation=30, labelsize=7)
        elif name == "regime":
            m = merged.dropna(subset=["d_net", "rv7"])
            ax.scatter(m["rv7"], m["d_net"], s=14, alpha=0.7)
            ax.axhline(0, color="gray", lw=0.8)
            ax.set_xlabel("BTC 7d realized vol (daily %)")
            ax.set_ylabel("Daily net realized PnL (USD)")
            ax.set_title("Daily PnL vs BTC volatility regime")
            ax.grid(alpha=0.25)
        elif name == "timing":
            labels = list(timing["by_lookback"].keys())
            vals = [timing["by_lookback"][k]["aligned_pct"] for k in labels]
            ax.bar(labels, vals)
            ax.axhline(50, color="red", ls="--", lw=1)
            ax.set_ylim(0, 100)
            ax.set_ylabel("% aligned")
            ax.set_title("Entry direction matches prior move (%)")
            ax.grid(alpha=0.25, axis="y")
        elif name == "coins":
            rows = skill["by_coin"][:10]
            names = [r["coin"] for r in rows][::-1]
            vals = [r["net_pnl_usd"] for r in rows][::-1]
            colors = ["#2a9d8f" if v >= 0 else "#e76f51" for v in vals]
            ax.barh(names, vals, color=colors)
            ax.axvline(0, color="gray", lw=0.8)
            ax.set_title("Net PnL by coin (top 10 by |PnL|)")
            ax.tick_params(axis="y", labelsize=8)
            ax.grid(alpha=0.25, axis="x")
    fig.tight_layout()
    out = out_dir / "charts.png"
    fig.savefig(out, dpi=110)
    plt.close(fig)
    return out.name


# ----------------------------------------------------------------------------- summary / report
def fmt(x, nd=2, dollar=False):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return "n/a"
    if dollar:
        return f"${x:,.{nd}f}"
    return f"{x:,.{nd}f}"


def build_summary(fills: pd.DataFrame, truncated: bool, args) -> dict:
    if fills.empty:
        return {"n_fills": 0}
    perp = fills[~fills["is_spot"]]
    spot = fills[fills["is_spot"]]
    dates = fills["dt"]
    top_coin = fills["coin"].value_counts()
    maker = ~fills["crossed"]
    summary = {
        "wallet": args.wallet,
        "n_fills": int(len(fills)),
        "n_regular_fills": int((fills["source"] == "fill").sum()) if "source" in fills else int(len(fills)),
        "n_twap_fills": int((fills["source"] == "twap").sum()) if "source" in fills else 0,
        "n_coins": int(fills["coin"].nunique()),
        "n_perp_coins": int(perp["coin"].nunique()) if not perp.empty else 0,
        "n_spot_coins": int(spot["coin"].nunique()) if not spot.empty else 0,
        "start": dates.min().strftime("%Y-%m-%d"),
        "end": dates.max().strftime("%Y-%m-%d"),
        "volume_usd": float(fills["notional"].sum()),
        "perp_volume_usd": float(perp["notional"].sum()) if not perp.empty else 0.0,
        "spot_volume_usd": float(spot["notional"].sum()) if not spot.empty else 0.0,
        "avg_ticket": float(fills["notional"].mean()),
        "median_ticket": float(fills["notional"].median()),
        "maker_pct": float(maker.mean() * 100),
        "maker_volume_pct": float(fills.loc[maker, "notional"].sum() / fills["notional"].sum() * 100) if fills["notional"].sum() else None,
        "top_coin": str(top_coin.index[0]) if len(top_coin) else None,
        "top_coin_fill_pct": float(top_coin.iloc[0] / len(fills) * 100) if len(top_coin) else None,
        "truncated": bool(truncated),
        "include_twap": not args.no_twap,
    }
    return summary


def build_behavior(summary: dict, closed: pd.DataFrame, open_trades: pd.DataFrame,
                   fills: pd.DataFrame, timing: dict) -> dict:
    out = {"entry_timing": timing}
    if closed.empty:
        return out
    span_days = max(1.0, (pd.Timestamp(summary["end"]) - pd.Timestamp(summary["start"])).days + 1)
    months = span_days / 30.44
    out["trades_per_month"] = float(len(closed) / max(months, 0.1))
    out["median_hold_hours"] = float(closed["hold_hours"].median()) if closed["hold_hours"].notna().any() else None
    out["mean_hold_hours"] = float(closed["hold_hours"].mean()) if closed["hold_hours"].notna().any() else None
    out["median_open_notional_usd"] = float(closed["open_notional"].median())
    out["mean_open_notional_usd"] = float(closed["open_notional"].mean())
    out["max_open_notional_usd"] = float(closed["open_notional"].max())

    # style label
    med_h = out["median_hold_hours"] if out["median_hold_hours"] is not None else 0.0
    n_coins = summary.get("n_perp_coins", summary.get("n_coins", 0))
    if med_h >= 24 * 7:
        base = "position / macro swing"
    elif med_h >= 24:
        base = "swing"
    elif med_h >= 1:
        base = "intraday"
    else:
        base = "high-frequency scalper"
    if summary.get("n_coins", 0) == 1:
        base = f"{summary.get('top_coin', 'single-coin')}-only {base}"
    elif summary.get("n_coins", 0) >= 20:
        base = f"multi-coin ({summary['n_coins']} coins) {base}"
    else:
        base = f"{summary.get('n_coins', 0)}-coin {base}"
    if out["trades_per_month"] >= 50:
        base = "high-turnover " + base
    elif out["trades_per_month"] <= 3:
        base = "low-frequency " + base
    out["style_label"] = base

    # perp long/short breakdown
    perp = closed[closed["kind"] == "perp"]
    long_short = {}
    for side in ("long", "short"):
        sub = perp[perp["side"] == side]
        if sub.empty:
            continue
        long_short[side] = {
            "n": int(len(sub)),
            "win_rate_pct": float((sub["net"] > 0).mean() * 100),
            "net_pnl_usd": float(sub["net"].sum()),
            "gross_pnl_usd": float(sub["pnl"].sum()),
            "median_hold_hours": float(sub["hold_hours"].median()) if sub["hold_hours"].notna().any() else None,
        }
    out["long_short"] = long_short

    # top coins table
    top_coins = []
    for coin, g in fills.groupby("coin"):
        top_coins.append({
            "coin": coin,
            "fills": int(len(g)),
            "fill_share_pct": float(len(g) / len(fills) * 100),
            "volume_usd": float(g["notional"].sum()),
        })
    top_coins.sort(key=lambda x: x["fills"], reverse=True)
    out["top_coins"] = top_coins[:10]

    # hold buckets for behavior
    hold = []
    if closed["hold_hours"].notna().any():
        bins = [0, 1, 24, 24 * 7, 1e12]
        labels = ["<1h", "1-24h", "1-7d", ">7d"]
        c = closed.copy()
        c["_b"] = pd.cut(c["hold_hours"], bins=bins, labels=labels, right=False)
        for lab in labels:
            sub = c[c["_b"] == lab]
            if sub.empty:
                continue
            hold.append({"bucket": lab, "n": int(len(sub)),
                         "win_rate_pct": float((sub["net"] > 0).mean() * 100),
                         "net_pnl_usd": float(sub["net"].sum())})
    out["hold_buckets"] = hold
    out["n_open_episodes"] = int(len(open_trades))
    return out


def build_verdicts(summary, behavior, skill, regime):
    v = []
    if summary.get("n_fills", 0) == 0:
        return v
    if summary.get("truncated"):
        v.append(
            "**Incomplete history (truncated)**: fill history was capped or interrupted by API errors; "
            "totals and metrics may be understated."
        )
    if behavior.get("style_label"):
        sl = behavior["style_label"]
        sl = sl[0].upper() + sl[1:] if sl else sl
        v.append(
            f"**{sl}**: {skill.get('n_closed_trades', 0):,} closed trades, "
            f"median hold {fmt((behavior.get('median_hold_hours') or 0) / 24, 1)}d, "
            f"{fmt(summary.get('maker_pct'), 0)}% maker fills."
        )
    ls = behavior.get("long_short") or {}
    if "long" in ls and "short" in ls and (ls["long"]["n"] >= 3 and ls["short"]["n"] >= 3):
        l_net, s_net = ls["long"]["net_pnl_usd"], ls["short"]["net_pnl_usd"]
        if s_net > l_net:
            bias = "Short-biased"
        elif l_net > s_net:
            bias = "Long-biased"
        else:
            bias = "Balanced"
        v.append(
            f"**{bias}**: shorts net ${fmt(s_net, 0)} ({ls['short']['win_rate_pct']:.0f}% win, n={ls['short']['n']}) "
            f"vs longs net ${fmt(l_net, 0)} ({ls['long']['win_rate_pct']:.0f}% win, n={ls['long']['n']})."
        )
    elif "long" in ls or "short" in ls:
        only = "long" if "long" in ls else "short"
        r = ls[only]
        v.append(f"**{only.capitalize()}-only perp trader**: n={r['n']}, net ${fmt(r['net_pnl_usd'], 0)}, win rate {r['win_rate_pct']:.0f}%.")
    elif summary.get("n_spot_coins", 0) and summary.get("n_perp_coins", 0) == 0:
        v.append("**Spot-only trading**: no perp round-trips closed in the fetched history.")

    if skill.get("n_closed_trades", 0) >= 10:
        tstat = skill.get("t_stat")
        pval = skill.get("p_value")
        pf = skill.get("profit_factor")
        pf_s = fmt(pf, 2) if pf is not None and math.isfinite(pf) else ("∞" if pf == float("inf") else "n/a")
        if tstat is not None and pval is not None and pval < 0.05:
            if tstat > 0:
                v.append(
                    f"**Statistically positive edge**: net ${fmt(skill['net_pnl_usd'], 0)} over {skill['n_closed_trades']} trades, "
                    f"win {skill['win_rate_pct']:.1f}%, PF {pf_s}, t={tstat:.2f} (p={pval:.3f})."
                )
            else:
                v.append(f"**Statistically negative**: t={tstat:.2f} (p={pval:.3f}); net ${fmt(skill['net_pnl_usd'], 0)}.")
        else:
            v.append(
                f"**Skill not statistically proven**: {skill['n_closed_trades']} trades, win {skill['win_rate_pct']:.1f}%, "
                f"PF {pf_s}, t={fmt(tstat, 2)} (p={fmt(pval, 3)})."
            )
    if skill.get("top3_share_pct") is not None and skill["n_closed_trades"] >= 5:
        t3 = skill["top3_share_pct"]
        if t3 >= 40 or t3 <= 0:
            v.append(
                f"**Lumpy PnL**: top trade = {fmt(skill.get('top1_share_pct'), 0)}% and top 3 = {fmt(t3, 0)}% of net; "
                f"net ex-top-3 ${fmt(skill.get('net_ex_top3_usd'), 0)}."
            )
    gross = regime.get("gross_closed_pnl_usd")
    fees = regime.get("fees_total_usd")
    funding = regime.get("funding_total_usd")
    if gross is not None and gross > 0:
        share = regime.get("fee_share_of_gross_pct")
        if share is not None and share >= 25:
            v.append(f"**Fees eat {share:.0f}% of gross trading profit** (gross ${fmt(gross, 0)}, fees ${fmt(fees, 0)}).")
        elif fees is not None and abs(funding or 0) > 0.03 * abs(gross):
            v.append(f"**Costs**: fees ${fmt(fees, 0)} ({fmt(share, 1)}% of gross) and funding ${fmt(funding, 0)}.")
    if regime.get("last30_net_pnl_usd") is not None:
        val = regime["last30_net_pnl_usd"]
        end = regime.get("end", "")
        prev = regime.get("prev30_net_pnl_usd")
        if abs(val) < 1:
            v.append(f"**Flat recently**: last 30d of data (ending {end}) net ${fmt(val, 0)}.")
        elif val < 0:
            v.append(f"**Currently bleeding**: last 30d (ending {end}) net ${fmt(val, 0)} vs prior 30d ${fmt(prev, 0)}.")
        else:
            v.append(f"**Net positive recently**: last 30d (ending {end}) net ${fmt(val, 0)} vs prior 30d ${fmt(prev, 0)}.")
    live = regime.get("live") or {}
    if live:
        if live.get("n_positions", 0) == 0:
            spot_usdc = live.get("spot_usdc", 0.0)
            if spot_usdc > 0:
                v.append(
                    f"**Currently flat perps**: ${fmt(spot_usdc, 0)} in spot USDC "
                    f"(${fmt(live.get('withdrawable_usd'), 0)} perp withdrawable)."
                )
            else:
                v.append(f"**Currently flat**: ${fmt(live.get('withdrawable_usd'), 0)} withdrawable.")
        else:
            lev = (live.get("total_notional_usd", 0.0) / live.get("account_value_usd", 1.0)) if live.get("account_value_usd") else None
            pos_bits = ", ".join(
                f"{p['side']} {p['coin']} (${fmt(p['position_value_usd'], 0)}, uPnL ${fmt(p['unrealized_pnl_usd'], 0)})"
                for p in live.get("positions", [])[:3]
            )
            v.append(
                f"**Live exposure**: ${fmt(live.get('account_value_usd'), 0)} account value, "
                f"${fmt(live.get('total_notional_usd'), 0)} notional across {live['n_positions']} position(s)"
                + (f" (~{lev:.1f}x gross)" if lev else "")
                + f"; {pos_bits}."
            )
    tc = regime.get("by_vol_tercile") or {}
    if "high_vol" in tc and "low_vol" in tc and regime.get("corr_daily_pnl_vs_rv7") is not None:
        v.append(
            f"**Vol regime dependence**: mean daily net PnL high-vol {fmt(tc['high_vol']['mean_daily_pnl'], 1, True)} "
            f"vs low-vol {fmt(tc['low_vol']['mean_daily_pnl'], 1, True)} "
            f"(corr with BTC 7d RV: {fmt(regime.get('corr_daily_pnl_vs_rv7'), 2)})."
        )
    timing = behavior.get("entry_timing") or {}
    by_lb = timing.get("by_lookback") or {}
    if by_lb:
        best_label = max(by_lb, key=lambda k: by_lb[k]["n"])
        r = by_lb[best_label]
        if r["n"] >= 30:
            if r["aligned_pct"] >= 60 and r.get("z_vs_50", 0) > 2:
                v.append(f"**Momentum entry timing**: {r['aligned_pct']:.0f}% of entries followed the prior {best_label} move (n={r['n']:,}, z={r['z_vs_50']:.1f}).")
            elif r["aligned_pct"] <= 40 and r.get("z_vs_50", 0) < -2:
                v.append(f"**Mean-reversion entry timing**: only {r['aligned_pct']:.0f}% of entries followed the prior {best_label} move (n={r['n']:,}, z={r['z_vs_50']:.1f}).")
    return v


def render_report(wallet, args, summary, behavior, skill, regime, timing, chart_name, out_dir: Path):
    lines = []
    w = lines.append
    w(f"# Hyperliquid wallet analysis — `{wallet}`")
    w("")
    w(f"Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · Hyperliquid public API · "
      f"window: {summary.get('start')} → {summary.get('end')}" + (" (capped)" if summary.get("truncated") else ""))
    w("")
    w("## Verdict")
    verdicts = build_verdicts(summary, behavior, skill, regime)
    if verdicts:
        for x in verdicts:
            w(f"- {x}")
    else:
        w("- Not enough data for a verdict.")
    w("")
    w("## 1) What does it do?")
    w("")
    w(f"- Fills: **{summary.get('n_fills', 0):,}** across **{summary.get('n_coins', 0):,}** instruments, "
      f"{summary.get('start')} → {summary.get('end')} "
      f"({summary.get('n_regular_fills', 0):,} regular" +
      (f" + {summary.get('n_twap_fills', 0):,} TWAP slices" if summary.get("n_twap_fills") else "") + ").")
    w(f"- Volume: **${summary.get('volume_usd', 0):,.0f}** (perp ${summary.get('perp_volume_usd', 0):,.0f} / spot ${summary.get('spot_volume_usd', 0):,.0f}) · "
      f"maker {fmt(summary.get('maker_pct'), 1)}% of fills · median ticket ${fmt(summary.get('median_ticket'), 2)} "
      f"(mean ${fmt(summary.get('avg_ticket'), 2)}).")
    w(f"- Closed round-trip trades: **{skill.get('n_closed_trades', 0):,}** "
      f"({skill.get('n_perp_trades', 0):,} perp / {skill.get('n_spot_trades', 0):,} spot), "
      f"{behavior.get('n_open_episodes', 0)} still open in data · "
      f"{fmt(behavior.get('trades_per_month'), 1)} trades/month · "
      f"median hold **{fmt((behavior.get('median_hold_hours') or 0), 1)}h** "
      f"(median entry notional ${fmt(behavior.get('median_open_notional_usd'), 0)}).")
    if behavior.get("top_coins"):
        bits = []
        for r in behavior["top_coins"][:6]:
            bits.append(f"`{r['coin']}` {r['fill_share_pct']:.0f}%")
        w("- Top instruments by fill count: " + ", ".join(bits) + ".")
    ls = behavior.get("long_short") or {}
    if ls:
        bits = []
        for side in ("long", "short"):
            if side in ls:
                r = ls[side]
                bits.append(f"{side}s: {r['n']} trades, {r['win_rate_pct']:.0f}% win, net ${fmt(r['net_pnl_usd'], 0)}")
        w("- Perp direction breakdown: " + "; ".join(bits) + ".")
    if timing.get("by_lookback"):
        w(f"- Entry timing vs prior price move (perp entries, {timing.get('interval')} candles, "
          f"{timing.get('n_entries_considered', 0):,} entries on {len(timing.get('coins_used', []))} coin(s)):")
        w("")
        w("  | Lookback | N | Aligned % | z vs 50% |")
        w("  |---|---|---|---|")
        for k, r in timing["by_lookback"].items():
            w(f"  | {k} | {r['n']:,} | {r['aligned_pct']:.1f}% | {r['z_vs_50']:.1f} |")
        w("")
        w("  *Aligned means the entry direction matched the prior price move (momentum); below 50% means fading.*")
    else:
        w("- Entry timing: no perp entries with candle coverage (or momentum analysis disabled).")
    w("")
    w("## 2) Skill or luck?")
    w("")
    if skill.get("n_closed_trades", 0):
        w(f"- Closed trades: **{skill['n_closed_trades']:,}** ({skill['n_entry_known']:,} with entry data); "
          f"win rate **{skill['win_rate_pct']:.1f}%** ({skill['n_wins']}W/{skill['n_losses']}L/{skill['n_flat']} flat).")
        w(f"- Net trade PnL (closedPnl − fees; funding excluded): **${fmt(skill['net_pnl_usd'], 0)}** "
          f"(gross ${fmt(skill['gross_pnl_usd'], 0)}, fees ${fmt(skill['fees_usd'], 0)}); "
          f"avg win ${fmt(skill['avg_win_usd'], 0)} vs avg loss ${fmt(skill['avg_loss_usd'], 0)}.")
        pf = skill.get("profit_factor")
        pf_s = fmt(pf, 2) if pf is not None and math.isfinite(pf) else ("∞" if pf == float("inf") else "n/a")
        w(f"- Profit factor **{pf_s}** · payoff {fmt(skill.get('payoff_ratio'), 2)} · expectancy ${fmt(skill['expectancy_usd'], 0)}/trade · "
          f"best ${fmt(skill['best_trade_usd'], 0)} / worst ${fmt(skill['worst_trade_usd'], 0)}.")
        w(f"- t-test vs zero (net PnL): t = **{fmt(skill['t_stat'], 2)}**, p = **{fmt(skill['p_value'], 4)}** (n={skill['n_closed_trades']:,}). "
          f"Win-rate vs coin flip 50%: z = {fmt(skill.get('z_vs_coinflip_50'), 2)}, p = {fmt(skill.get('p_value_vs_coinflip_50'), 4)}.")
        w(f"- Concentration: top trade = **{fmt(skill.get('top1_share_pct'), 0)}%**, top 3 = **{fmt(skill.get('top3_share_pct'), 0)}%** of net; "
          f"net ex-top-3 = **${fmt(skill['net_ex_top3_usd'], 0)}** · max streaks {skill['max_win_streak']}W / {skill['max_loss_streak']}L.")
        w(f"- Hypothetical extra fee {args.fee_bps:.0f} bps on closed-trade volume (${fmt(skill['volume_usd'], 0)}) → ${fmt(skill['hypo_fee_usd'], 0)} "
          f"(net ${fmt(skill['hypo_net_pnl_usd'], 0)}).")
        if skill.get("top_trades"):
            w("")
            w("  | Top trades | Side | Entry → Exit | Hold | Net PnL |")
            w("  |---|---|---|---|---|")
            for r in skill["top_trades"]:
                hold = f"{r['hold_hours']:.1f}h" if r.get("hold_hours") is not None else "n/a"
                w(f"  | {r['coin']} | {r['side']} | {r['start']} → {r['end']} | {hold} | ${fmt(r['net_usd'], 0)} |")
            w("")
        if skill.get("by_side"):
            w("  Direction breakdown (perp closed trades):")
            for side in ("long", "short"):
                r = skill["by_side"].get(side)
                if r:
                    w(f"  - {side}: n={r['n']}, win {r['win_rate_pct']:.1f}%, net ${fmt(r['net_pnl_usd'], 0)}, median hold {fmt(r['median_hold_hours'], 1)}h.")
        if skill.get("by_coin"):
            w("")
            w("  Top instruments by |net PnL|:")
            for r in skill["by_coin"][:6]:
                w(f"  - `{r['coin']}`: n={r['n']}, win {r['win_rate_pct']:.0f}%, net ${fmt(r['net_pnl_usd'], 0)}, fees ${fmt(r['fees_usd'], 0)}.")
        if skill.get("hold_buckets"):
            w("")
            w("  | Hold bucket | N | Win rate | Net PnL | Avg net | Avg ROI |")
            w("  |---|---|---|---|---|---|")
            for r in skill["hold_buckets"]:
                w(f"  | {r['bucket']} | {r['n']:,} | {r['win_rate_pct']:.1f}% | ${fmt(r['net_pnl_usd'], 0)} | "
                  f"${fmt(r['avg_net_usd'], 0)} | {fmt(r.get('avg_roi_pct'), 1)}% |")
            w("")
            w("  *Lucky wins look like one or two outliers carrying the total; skill looks like a positive t-stat and PF above 1 without relying on a handful of trades.*")
    else:
        w("- No closed round-trip trades reconstructed.")
    w("")
    w("## 3) Does it still work?")
    w("")
    port = regime.get("portfolio") or {}
    if port.get("allTime"):
        at = port["allTime"]
        bits = [f"venue all-time PnL **${fmt(at.get('pnl_usd'), 0)}**"]
        if port.get("month"):
            bits.append(f"month ${fmt(port['month'].get('pnl_usd'), 0)}")
        if port.get("week"):
            bits.append(f"week ${fmt(port['week'].get('pnl_usd'), 0)}")
        if port.get("day"):
            bits.append(f"day ${fmt(port['day'].get('pnl_usd'), 0)}")
        if at.get("vlm_usd") is not None:
            bits.append(f"all-time volume ${fmt(at.get('vlm_usd'), 0)}")
        w("- Hyperliquid portfolio: " + " · ".join(bits) + ".")
    if regime.get("daily_rows", 0) >= 1:
        w(f"- Fills-derived realized PnL ({regime.get('start')} → {regime.get('end')}): gross **${fmt(regime.get('gross_closed_pnl_usd'), 0)}**, "
          f"fees **${fmt(regime.get('fees_total_usd'), 0)}**, funding **${fmt(regime.get('funding_total_usd'), 0)}**, "
          f"net **${fmt(regime.get('net_realized_pnl_usd'), 0)}**.")
        if regime.get("fee_share_of_gross_pct") is not None:
            w(f"- Fee drag: **{regime['fee_share_of_gross_pct']:.1f}%** of gross trading PnL; "
              f"effective fee {fmt(regime.get('fee_bps_of_volume'), 2)} bps of volume.")
        w(f"- Last 30d net PnL (ending {regime.get('end')}): **${fmt(regime.get('last30_net_pnl_usd'), 0)}** "
          f"(win days {fmt(regime.get('last30_win_days_pct'), 0)}%) vs prior 30d ${fmt(regime.get('prev30_net_pnl_usd'), 0)}; "
          f"last 90d ${fmt(regime.get('last90_net_pnl_usd'), 0)}.")
        w(f"- Worst day {fmt(regime.get('worst_day_usd'), 0, True)} · best day {fmt(regime.get('best_day_usd'), 0, True)} · "
          f"max drawdown {fmt(regime.get('max_drawdown_usd'), 0, True)} · positive days {fmt(regime.get('positive_days_pct'), 0)}% · "
          f"ann. Sharpe {fmt(regime.get('sharpe_daily_ann'), 2)}.")
        if regime.get("last_fill_utc"):
            w(f"- Last fill: {regime['last_fill_utc']} ({fmt(regime.get('days_since_last_trade'), 1)}d ago).")
        tc = regime.get("by_vol_tercile") or {}
        if tc:
            w(f"- BTC volatility regime: corr(daily net PnL, 7d RV) = **{fmt(regime.get('corr_daily_pnl_vs_rv7'), 2)}** "
              f"(RV days covered: {regime.get('rv_days_covered', 0)}).")
            for k in ("low_vol", "mid_vol", "high_vol"):
                if k in tc:
                    w(f"  - {k.replace('_', ' ')}: mean daily PnL {fmt(tc[k]['mean_daily_pnl'], 1, True)}, win days {fmt(tc[k]['win_days_pct'], 0)}% (n={tc[k]['n']}).")
    else:
        w("- No fills/funding history to build a daily PnL series.")
    live = regime.get("live") or {}
    if live:
        w("")
        w("### Live account")
        w("")
        w(f"- Perp account value **${fmt(live.get('account_value_usd'), 0)}** · withdrawable **${fmt(live.get('withdrawable_usd'), 0)}** · "
          f"notional ${fmt(live.get('total_notional_usd'), 0)} · margin used ${fmt(live.get('total_margin_used_usd'), 0)} · "
          f"unrealized PnL ${fmt(live.get('unrealized_pnl_usd'), 0)}.")
        w(f"- Spot USDC **${fmt(live.get('spot_usdc'), 0)}** · non-USDC spot tokens {live.get('spot_tokens_non_usdc', 0)} · "
          f"open orders {live.get('open_orders_count', 0)} (${fmt(live.get('open_orders_notional_usd'), 0)} notional).")
        if live.get("positions"):
            w("")
            w("  | Coin | Side | Size | Entry | Notional | uPnL | Leverage |")
            w("  |---|---|---|---|---|---|---|")
            for p in live["positions"]:
                w(f"  | {p['coin']} | {p['side']} | {fmt(p['size'], 4)} | ${fmt(p['entry_px'], 2)} | "
                  f"${fmt(p['position_value_usd'], 0)} | ${fmt(p['unrealized_pnl_usd'], 0)} | {p.get('leverage', 'n/a')}x {p.get('leverage_type') or ''} |")
    w("")
    if chart_name:
        w(f"![charts]({chart_name})")
        w("")
    w("## Assumptions & limits")
    w("")
    w("- All fills from Hyperliquid public API: `userFillsByTime` plus `userTwapSliceFillsByTime` (TWAP slices are separate from regular fills); deduped by `tid`.")
    w("- Maker/taker is inferred from the per-fill `crossed` flag; fees are the per-fill `fee` amounts. Funding comes from `userFunding`.")
    w("- Round-trip trades are reconstructed per coin from signed position changes (including flips). Entries marked *inferred* mean the position existed before fetched/available fills.")
    w("- Skill PnL is `closedPnl − fees` (funding excluded from per-trade stats); account-level realized PnL includes funding. Venue portfolio PnL may differ due to unrealized/account timing.")
    w("- Entry timing compares perp entry direction against the prior move on Hyperliquid 15m candles over the recent window; it measures momentum vs mean-reversion, not latency.")
    w("- BTC realized vol uses Binance.US hourly BTCUSDT klines as the market regime reference.")
    w(f"- Trade fetch capped at {args.max_trades:,} most recent fills" + (" — **truncated**." if summary.get("truncated") else "."))
    w("")
    path = out_dir / "report.md"
    path.write_text("\n".join(lines))
    return path


# ----------------------------------------------------------------------------- main
def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("wallet", help="Hyperliquid wallet address (0x...)")
    parser.add_argument("--days", type=int, default=None, help="Only fetch fills from the last N days (default: full history)")
    parser.add_argument("--max-trades", type=int, default=100_000, help="Max filled rows to keep (most recent). 0 = unlimited")
    parser.add_argument("--fee-bps", type=float, default=0.0, help="Hypothetical extra fee in bps on closed-trade volume for sensitivity")
    parser.add_argument("--mom-days", type=int, default=30, help="Most recent N days of entries to test for entry timing")
    parser.add_argument("--mom-coins", type=int, default=8, help="Max coins (by entry count) to fetch candles for entry timing")
    parser.add_argument("--no-momentum", action="store_true", help="Skip Hyperliquid candle entry-timing analysis")
    parser.add_argument("--no-twap", action="store_true", help="Exclude TWAP slice fills")
    parser.add_argument("--refresh", action="store_true", help="Ignore caches and refetch everything")
    parser.add_argument("--data-dir", default=None, help="Cache directory (default: data/analyzer-hyperliquid)")
    parser.add_argument("--report-dir", default=None, help="Report output directory (default: reports)")


def run(args) -> Path:
    """Run the analyzer for parsed args and return the report path."""
    global DATA_DIR, REPORT_DIR
    DATA_DIR = Path(args.data_dir).expanduser() if getattr(args, "data_dir", None) else DEFAULT_DATA_DIR
    REPORT_DIR = Path(args.report_dir).expanduser() if getattr(args, "report_dir", None) else DEFAULT_REPORT_DIR

    wallet = (args.wallet or "").strip()
    if not re.match(r"^0x[0-9a-fA-F]{40}$", wallet):
        raise RuntimeError("wallet must be a 0x-prefixed 40-hex address")
    wallet = wallet.lower()
    args.wallet = wallet

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - args.days * 86_400_000 if args.days else 0

    session = make_session()
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    fills, truncated = load_fills(session, wallet, start_ms, args.max_trades, not args.no_twap, args.refresh)
    if fills.empty:
        if truncated:
            raise RuntimeError("Fills fetch incomplete (Hyperliquid API rate-limited or failed); no fills retrieved.")
        raise RuntimeError("No fills returned. Wallet may be wrong or has no Hyperliquid trading history.")

    funding = fetch_funding(session, wallet, args.refresh)
    account = fetch_account(session, wallet, args.refresh)

    summary = build_summary(fills, truncated, args)
    log("Reconstructing round-trip trades...")
    closed, open_trades, mismatches = reconstruct_episodes(fills)

    # 1) behavior
    timing = {"n_entries": 0, "by_lookback": {}}
    if not args.no_momentum:
        log("Entry timing vs Hyperliquid candles...")
        lookback_specs = [
            (15 * 60_000, "15m"),
            (60 * 60_000, "1h"),
            (4 * 60 * 60_000, "4h"),
            (12 * 60 * 60_000, "12h"),
            (24 * 60 * 60_000, "24h"),
        ]
        timing = entry_timing(session, fills, lookback_specs, mom_days=args.mom_days,
                              max_coins=args.mom_coins, interval="15m", refresh=args.refresh)
    behavior = build_behavior(summary, closed, open_trades, fills, timing)

    # 2) skill
    log("Skill vs luck analysis...")
    skill = analyze_skill(closed, open_trades, args.fee_bps)
    skill["episode_mismatch_batches"] = int(mismatches)

    # 3) regime & live
    log("Daily PnL, funding & volatility regime...")
    daily = build_daily(fills, funding)
    regime, merged = analyze_regime(daily, fills, funding, account, args.refresh, session)

    out_dir = REPORT_DIR / wallet
    out_dir.mkdir(parents=True, exist_ok=True)
    chart_name = make_charts(out_dir, daily, merged, timing, skill)
    report_path = render_report(wallet, args, summary, behavior, skill, regime, timing, chart_name, out_dir)

    metrics = {
        "args": vars(args),
        "summary": summary,
        "behavior": behavior,
        "timing": timing,
        "skill": skill,
        "regime": regime,
        "verdicts": build_verdicts(summary, behavior, skill, regime),
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, default=str))
    log(f"\nReport: {report_path}")
    return report_path


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Forensic analyzer for Hyperliquid wallets")
    add_arguments(ap)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report_path = run(args)
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

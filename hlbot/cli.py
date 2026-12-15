"""hlbot command line."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .alert import notifier, notify, webhook_url
from .api import ApiError, InfoClient
from .backtest import MINUTES, Backtester, result_dict
from .broker import BrokerError, LiveBroker, PaperBroker
from .config import Config, ConfigError, active_coins, load, load_private_key, validate
from .drift import alert_text, evaluate, load_baseline
from .engine import Engine
from .history import HistoryError, MarketHistory, funding_series, require_window
from .journal import TradeJournal
from .risk import Guard
from .state import StateStore
from .strategy import EmaAtrStrategy
from .sweep import (
    build_grid,
    cell_dict,
    format_table,
    parse_floats,
    parse_ints,
    rank_cells,
    run_cell,
)

ROOT = Path.cwd()


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", flush=True)


def _cfg(args) -> Config:
    path = Path(args.config)
    if not path.is_file():
        raise ConfigError(f"config not found: {path} (run `hlbot init`)")
    return load(path)


def _coins(args, cfg: Config) -> tuple[str, ...]:
    if getattr(args, "coins", None):
        return tuple(args.coins)
    return active_coins(cfg)


def _data_dir(cfg: Config, override: str | None, coin: str | None = None, *, multi: bool = False) -> Path:
    """State directory for one coin.

    Single-coin with ``--data-dir`` keeps the historical layout (the override
    *is* the state dir). Multi-coin uses ``<override|data/<network>>/<coin>``.
    """
    name = coin or cfg.coin
    if override:
        base = Path(override).expanduser()
        return base / name if multi else base
    return ROOT / "data" / cfg.network / name


def _account(cfg: Config, override: str = "", fallback: str = "") -> str:
    return override or os.environ.get("HL_ACCOUNT_ADDRESS", "").strip() or cfg.account_address or fallback


def _print_account(info: InfoClient, address: str) -> None:
    state = info.user_state(address)
    summary = state.get("marginSummary", {})
    positions = [p["position"] for p in state.get("assetPositions", []) if float(p["position"]["szi"])]
    spot = info.spot_state(address)
    usdc = next((b for b in spot.get("balances", []) if b.get("coin") == "USDC"), None)
    orders = info.open_orders(address)
    unified = info.user_abstraction(address) == "unifiedAccount"
    equity = float(summary.get("accountValue") or 0)
    if unified:
        unrealized = sum(float(p.get("unrealizedPnl", 0)) for p in positions)
        equity = (float(usdc["total"]) if usdc else 0.0) + unrealized
        print(f"address {address} (unified)")
        print(f"equity (spot collateral {usdc['total'] if usdc else '0'} + unrealized)"
              f"={equity:.4f} withdrawable={summary.get('withdrawable')}")
    else:
        print(f"address {address}")
        print(f"perp equity={equity} withdrawable={summary.get('withdrawable')}")
    print(f"spot USDC={usdc['total'] if usdc else '0'}")
    print(f"open positions: {[(p['coin'], p['szi'], p.get('entryPx')) for p in positions] or 'none'}")
    print(f"open orders: {len(orders)}")


def _sz_decimals(info: InfoClient, cfg: Config) -> int:
    assets = info.meta()
    asset = assets.get(cfg.coin)
    if not asset:
        raise ConfigError(f"{cfg.coin} is not a live perp on {cfg.network}")
    if cfg.max_leverage > asset.max_leverage:
        raise ConfigError(f"max_leverage {cfg.max_leverage} exceeds {cfg.coin} max {asset.max_leverage}")
    return asset.sz_decimals


def cmd_init(args) -> int:
    target = Path(args.config)
    if target.exists() and not args.force:
        print(f"{target} exists (use --force to overwrite)")
        return 1
    example = Path(__file__).with_name("config.example.toml")
    if not example.is_file():
        example = Path(__file__).resolve().parent.parent / "config.example.toml"
    shutil.copyfile(example, target)
    print(f"wrote {target}; edit it, then run `hlbot doctor`")
    return 0


def cmd_doctor(args) -> int:
    failed = False
    cfg = _cfg(args)
    info = InfoClient(cfg.base_url)
    try:
        assets = info.meta()
        if cfg.coin not in assets:
            print(f"FAIL: {cfg.coin} not listed on {cfg.network}")
            return 1
        asset = assets[cfg.coin]
        mid = info.mid(cfg.coin)
        spread = info.spread_bps(cfg.coin)
        print(f"ok: {cfg.network} reachable, {cfg.coin} mid={mid:.2f} spread={spread:.1f}bps "
              f"szDecimals={asset.sz_decimals} maxLeverage={asset.max_leverage}")
    except ApiError as error:
        print(f"FAIL: {error}")
        return 1
    print(f"ok: config {args.config} valid; mode={cfg.mode} interval={cfg.interval}")
    address = _account(cfg, args.address or "")
    if cfg.mode == "live" or args.live:
        try:
            key = load_private_key(args.key_file)
        except ConfigError as error:
            if not address:
                print(f"FAIL: {error}")
                return 1
            print(f"warn: {error}; read-only account check")
            key = ""
        if key:
            from eth_account import Account
            derived = Account.from_key(key).address
            print(f"ok: key loaded, signs for {derived} (key not printed)")
            if address and address.lower() != derived.lower():
                agents = info.extra_agents(address)
                approved = [a for a in agents if a.get("address", "").lower() == derived.lower()]
                if approved:
                    print(f"ok: trading account {address} has this signer approved as an API wallet")
                else:
                    # Named API wallets appear in extraAgents; the app's default
                    # agent does not. A signed leverage call proves acceptance.
                    try:
                        from hyperliquid.exchange import Exchange
                        probe = Exchange(Account.from_key(key), base_url=cfg.base_url,
                                         account_address=address).update_leverage(
                            int(cfg.max_leverage), cfg.coin, is_cross=not cfg.use_isolated_margin)
                        if probe.get("status") == "ok":
                            print(f"ok: signing accepted for {address} (default agent)")
                        else:
                            raise RuntimeError(probe.get("response"))
                    except Exception as error:
                        print(f"FAIL: {derived} is not accepted for {address}: {error}; "
                              f"approve it in the Hyperliquid app (More -> API) or use the owner key")
                        failed = True
            address = address or derived
    else:
        print("paper mode: no key needed; pass --live to check credentials too")
    if address:
        try:
            _print_account(info, address)
            state = info.user_state(address)
            spot = info.spot_state(address)
            spot_usdc = sum(float(b["total"]) for b in spot.get("balances", []) if b.get("coin") == "USDC")
            perp = float(state.get("marginSummary", {}).get("accountValue", 0))
            if spot_usdc > 0 and perp == 0:
                if info.user_abstraction(address) == "unifiedAccount":
                    print(f"ok: unified account; {spot_usdc:.2f} spot USDC is perp collateral, no transfer needed")
                else:
                    print(f"warn: {spot_usdc:.2f} USDC sits on spot and perp equity is 0; "
                          f"transfer with `hlbot transfer --amount {spot_usdc:.2f} --to perp`")
        except ApiError as error:
            print(f"warn: could not read account: {error}")
    return 1 if failed else 0


def cmd_backtest(args) -> int:
    base = _cfg(args)
    cfg = validate(replace(base, coin=args.coin or base.coin,
                           interval=args.interval or base.interval))
    end = int(time.time() * 1000)
    start = end - args.days * 86_400_000
    cache_path = Path(args.cache).expanduser() if args.cache else ROOT / "data" / "history.sqlite"
    info = InfoClient(cfg.base_url)
    history = MarketHistory(cache_path)
    try:
        sz_decimals = _sz_decimals(info, cfg)
        candles = history.sync_candles(
            info, cfg.coin, cfg.interval, start, end, refresh=args.refresh)
        require_window(
            candles, start_ms=start, end_ms=end, days=args.days,
            interval=cfg.interval, allow_partial=args.allow_partial)
        per_bar = None
        funding_source = "none"
        # Backtest journals are one-shot samples; reset so re-runs don't stack.
        journal = TradeJournal(Path(args.journal), reset=True) if args.journal else None
        if args.funding_bps_hour is not None:
            funding_source = f"constant:{args.funding_bps_hour:g}bps/h"
            bt = Backtester(cfg, sz_decimals, args.funding_bps_hour, journal=journal)
        else:
            hourly = history.sync_funding(
                info, cfg.coin, candles[0].ts, candles[-1].ts, refresh=args.refresh)
            per_bar = funding_series(hourly, candles, cfg.interval)
            funding_source = "historical"
            bt = Backtester(cfg, sz_decimals, funding_per_bar=per_bar, journal=journal)
        result = bt.run(candles)
    except (ApiError, ConfigError, HistoryError, ValueError) as error:
        print(f"FAIL: {error}")
        return 1
    finally:
        history.close()
        info.close()
    data = result_dict(result)
    curve = data.pop("equity_curve")
    span_days = (candles[-1].ts - candles[0].ts) / 86_400_000
    first = time.strftime("%Y-%m-%d", time.gmtime(candles[0].ts / 1000))
    last = time.strftime("%Y-%m-%d", time.gmtime(candles[-1].ts / 1000))
    data["from"] = first
    data["to"] = last
    data["span_days"] = round(span_days, 2)
    data["requested_days"] = args.days
    data["funding"] = funding_source
    data["cache"] = str(cache_path)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"{cfg.coin} {cfg.interval} {len(candles)} candles {first}→{last} "
              f"({span_days:.1f}d of {args.days}d) funding={funding_source}")
        print(f"return {data['total_return_pct']:.2f}% vs buy&hold {data['buy_hold_return_pct']:.2f}% "
              f"| maxDD {data['max_drawdown_pct']:.2f}%")
        print(f"trades {data['trades']} win {data['win_rate_pct']:.1f}% PF {data['profit_factor']} "
              f"expectancy {data['expectancy']:.3f}R fees {data['fees_paid']:.2f} sharpe {data['sharpe']:.2f}")
        print(f"ending equity {data['ending_equity']:.2f} from {data['starting_equity']:.2f}; "
              f"halted={data['halted']}; cache={cache_path}")
    if args.journal:
        print(f"trade journal: {args.journal}")
    if args.csv:
        with open(args.csv, "w", encoding="utf-8") as handle:
            handle.write("i,equity\n")
            for i, value in enumerate(curve):
                handle.write(f"{i},{value}\n")
        print(f"equity curve: {args.csv}")
    return 0


def cmd_drift(args) -> int:
    """Re-run baseline backtest(s) and alert if trades/win-rate leave the band."""
    base = _cfg(args)
    try:
        checks = load_baseline(Path(args.baseline))
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        print(f"FAIL: baseline: {error}")
        return 1
    end = int(time.time() * 1000)
    cache_path = Path(args.cache).expanduser() if args.cache else ROOT / "data" / "history.sqlite"
    info = InfoClient(base.base_url)
    history = MarketHistory(cache_path)
    findings = []
    try:
        for check in checks:
            cfg = validate(replace(base, coin=check.coin, interval=check.interval))
            start = end - check.days * 86_400_000
            try:
                sz = _sz_decimals(info, cfg)
                candles = history.sync_candles(
                    info, cfg.coin, cfg.interval, start, end, refresh=args.refresh)
                require_window(
                    candles, start_ms=start, end_ms=end, days=check.days,
                    interval=cfg.interval, allow_partial=args.allow_partial)
                if args.funding_bps_hour is not None:
                    bt = Backtester(cfg, sz, args.funding_bps_hour)
                else:
                    hourly = history.sync_funding(
                        info, cfg.coin, candles[0].ts, candles[-1].ts, refresh=args.refresh)
                    rates = funding_series(hourly, candles, cfg.interval)
                    bt = Backtester(cfg, sz, funding_per_bar=rates)
                result = bt.run(candles)
            except (ApiError, ConfigError, HistoryError, ValueError) as error:
                print(f"FAIL: {check.coin} {check.interval}: {error}")
                return 1
            chunk = evaluate(check, trades=result.trades, win_rate_pct=result.win_rate_pct)
            findings.extend(chunk)
            status = "OK" if all(f.ok for f in chunk) else "DRIFT"
            print(f"{status}: {check.coin} {check.interval} {check.days}d | "
                  f"trades {result.trades} (base {check.trades}) | "
                  f"win {result.win_rate_pct:.1f}% (base {check.win_rate_pct:.1f}%) | "
                  f"PF {result.profit_factor if not isinstance(result.profit_factor, float) or not math.isinf(result.profit_factor) else 'inf'}")
    finally:
        history.close()
        info.close()

    bad = [f for f in findings if not f.ok]
    if not bad:
        print(f"ok: {len(checks)} check(s) inside band")
        return 0
    message = alert_text(findings, network=base.network)
    print(message)
    if args.notify:
        url = webhook_url(base)
        if not url:
            print("warn: --notify set but no alert webhook (alert_webhook / HL_ALERT_WEBHOOK)")
        elif not notify(url, message):
            print("warn: alert not delivered")
        else:
            print("alert sent")
    return 2


def cmd_journal(args) -> int:
    cfg = _cfg(args)
    data_dir = _data_dir(cfg, args.data_dir)
    path = Path(args.path).expanduser() if args.path else data_dir / "journal.csv"
    journal = TradeJournal(path)
    summary = journal.summary()
    if summary["trades"] == 0:
        print(f"no trades in {path}")
        return 0
    pf = summary["profit_factor"]
    pf_s = "inf" if math.isinf(pf) else f"{pf:.3f}"
    print(f"{summary['trades']} trades in {path}")
    print(f"win {summary['win_rate_pct']:.1f}% PF {pf_s} "
          f"sumR {summary['sum_r']:.3f} avgR {summary['avg_r']:.3f}")
    print(f"sum pnl {summary['sum_pnl']:.2f} funding paid {summary['sum_funding_paid']:.4f}")
    if args.csv and Path(args.csv).resolve() != path.resolve():
        shutil.copyfile(path, args.csv)
        print(f"copied to {args.csv}")
    return 0


def cmd_sweep(args) -> int:
    """Walk-forward grid: report PF distribution across windows, not the best cell."""
    base = _cfg(args)
    coin = args.coin or base.coin
    try:
        stops = parse_floats(args.stop_atr)
        tps = parse_floats(args.take_profit_r)
        trends = parse_ints(args.trend_ema)
        intervals = list(args.intervals)
        grid = build_grid(stops, tps, trends, intervals)
    except ValueError as error:
        print(f"FAIL: {error}")
        return 1
    if args.windows < 2:
        print("FAIL: --windows must be >= 2")
        return 1

    end = int(time.time() * 1000)
    start = end - args.days * 86_400_000
    cache_path = Path(args.cache).expanduser() if args.cache else ROOT / "data" / "history.sqlite"
    info = InfoClient(base.base_url)
    history = MarketHistory(cache_path)
    cells = []
    funding_source = "none"
    try:
        cfg0 = validate(replace(base, coin=coin))
        sz_decimals = _sz_decimals(info, cfg0)
        # Sync the coarsest need once per interval; reuse historical funding.
        by_interval: dict[str, tuple[list, list | None]] = {}
        for interval in intervals:
            candles = history.sync_candles(
                info, coin, interval, start, end, refresh=args.refresh)
            require_window(
                candles, start_ms=start, end_ms=end, days=args.days,
                interval=interval, allow_partial=args.allow_partial)
            if args.funding_bps_hour is not None:
                funding_source = f"constant:{args.funding_bps_hour:g}bps/h"
                minutes = MINUTES[interval]
                per_bar = args.funding_bps_hour / 10_000 * minutes / 60
                by_interval[interval] = (candles, [per_bar] * len(candles))
            else:
                hourly = history.sync_funding(
                    info, coin, candles[0].ts, candles[-1].ts, refresh=args.refresh)
                by_interval[interval] = (candles, funding_series(hourly, candles, interval))
                funding_source = "historical"

        print(
            f"sweep {coin} {args.days}d × {args.windows} windows | "
            f"{len(grid)} cells | funding={funding_source}",
            flush=True,
        )
        for i, point in enumerate(grid, 1):
            candles, rates = by_interval[point.interval]
            cell = run_cell(cfg0, point, candles, rates, sz_decimals, args.windows)
            cells.append(cell)
            print(f"  [{i}/{len(grid)}] {point.label()}  "
                  f"PFmed={cell.pf_median:.2f} range={cell.pf_range:.2f} "
                  f"%PF>1={100 * cell.pf_gt1_frac:.0f}%", flush=True)
    except (ApiError, ConfigError, HistoryError, ValueError) as error:
        print(f"FAIL: {error}")
        return 1
    finally:
        history.close()
        info.close()

    ranked = rank_cells(cells)
    payload = {
        "coin": coin,
        "days": args.days,
        "windows": args.windows,
        "funding": funding_source,
        "cache": str(cache_path),
        "rank_key": ["pf_median", "pf_gt1_frac", "-pf_range", "return_median"],
        "cells": [cell_dict(c) for c in ranked],
    }
    if args.json:
        path = Path(args.json)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"wrote {path}")
    print()
    print(format_table(cells))
    return 0


def cmd_account(args) -> int:
    cfg = _cfg(args)
    address = _account(cfg, args.address or "")
    if not address:
        print("no address: set account_address in the config, --address, or HL_ACCOUNT_ADDRESS")
        return 1
    info = InfoClient(cfg.base_url)
    try:
        _print_account(info, address)
    except ApiError as error:
        print(f"FAIL: {error}")
        return 1
    return 0


def cmd_transfer(args) -> int:
    if args.amount <= 0:
        print("amount must be > 0")
        return 1
    cfg = _cfg(args)
    try:
        key = load_private_key(args.key_file)
    except ConfigError as error:
        print(f"FAIL: {error}")
        return 1
    from eth_account import Account
    from hyperliquid.exchange import Exchange
    wallet = Account.from_key(key)
    address = _account(cfg, args.address or "", wallet.address)
    exchange = Exchange(wallet, base_url=cfg.base_url, account_address=address)
    result = exchange.usd_class_transfer(args.amount, args.to == "perp")
    status = result.get("status")
    print(f"{'spot -> perp' if args.to == 'perp' else 'perp -> spot'} {args.amount} USDC: {status}")
    if status != "ok":
        print(json.dumps(result))
        return 1
    return 0


def cmd_run(args) -> int:
    cfg = _cfg(args)
    coins = _coins(args, cfg)
    multi = len(coins) > 1
    stores: list[StateStore] = []
    for coin in coins:
        data_dir = _data_dir(cfg, args.data_dir, coin, multi=multi)
        data_dir.mkdir(parents=True, exist_ok=True)
        store = StateStore(data_dir / "state.json")
        try:
            store.lock()  # before any network: a duplicate run should cost nothing
        except RuntimeError as error:
            for held in stores:
                held.unlock()
            print(f"FAIL: {error}")
            return 1
        stores.append(store)
    try:
        return _run_coins(cfg, args, coins, multi, stores)
    finally:
        for store in stores:
            store.unlock()


def _build_engine(cfg: Config, info: InfoClient, data_dir: Path, store: StateStore,
                  wallet=None, address: str = "") -> Engine:
    sz_decimals = _sz_decimals(info, cfg)
    state = store.load(cfg.equity_usd)
    if cfg.mode == "live":
        assert wallet is not None
        broker: Any = LiveBroker(cfg, info, wallet, address, sz_decimals)
        broker.attach(state)
    else:
        broker = PaperBroker(cfg, sz_decimals, state)
    return Engine(cfg, info, broker, store, EmaAtrStrategy(cfg), Guard(cfg), data_dir, log,
                  notifier(webhook_url(cfg)))


def _run_coins(cfg: Config, args, coins: tuple[str, ...], multi: bool, stores: list[StateStore]) -> int:
    info = InfoClient(cfg.base_url)
    engines: list[Engine] = []
    ok = False
    try:
        wallet = None
        address = ""
        if cfg.mode == "live":
            if cfg.network == "mainnet" and cfg.confirm_mainnet and not args.i_understand_live_risk:
                print("refusing live mainnet: re-run with --i-understand-live-risk")
                return 1
            try:
                key = load_private_key(args.key_file)
            except ConfigError as error:
                print(f"FAIL: {error}")
                return 1
            from eth_account import Account
            wallet = Account.from_key(key)
            address = _account(cfg, args.address or "", wallet.address)

        for coin, store in zip(coins, stores, strict=True):
            coin_cfg = validate(replace(cfg, coin=coin))
            data_dir = _data_dir(cfg, args.data_dir, coin, multi=multi)
            try:
                engine = _build_engine(coin_cfg, info, data_dir, store, wallet, address)
            except (ApiError, ConfigError) as error:
                print(f"FAIL: {coin}: {error}")
                return 1
            engines.append(engine)
            mode = "LIVE" if cfg.mode == "live" else "PAPER"
            acct = f" account={address}" if cfg.mode == "live" else ""
            log(f"{mode} {cfg.network} {coin} {cfg.interval} data={data_dir}{acct}")

        stopping = {"flag": False}

        def stop(signum, frame):
            del signum, frame
            log("stopping")
            stopping["flag"] = True
            for engine in engines:
                # Finish the in-flight step (incl. trigger placement) before shutdown closes.
                engine.stopping = True

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)

        ok = True
        for engine in engines:
            engine.reconcile_start()
        while not stopping["flag"]:
            for engine in engines:
                if stopping["flag"]:
                    break
                try:
                    outcome = engine.step()
                    engine.store.save(engine.state)
                    if outcome not in {"hold", "flat"}:
                        log(f"{engine.cfg.coin}: {outcome}")
                    if outcome in {"equity-error", "no-candles"}:
                        ok = False
                except (ApiError, BrokerError) as error:
                    ok = False
                    log(f"{engine.cfg.coin} error: {error}")
                    now = int(time.time() * 1000)
                    engine.write_status(engine._blocked(now, engine.kill_file.exists()),
                                        None, str(error))
                    engine.store.save(engine.state)
            if args.once or stopping["flag"]:
                break
            time.sleep(cfg.poll_seconds)
        if stopping["flag"]:
            for engine in engines:
                engine.shutdown()
    finally:
        for engine in engines:
            engine.store.save(engine.state)
        info.close()
    log("done")
    return 0 if ok else 1


def cmd_status(args) -> int:
    cfg = _cfg(args)
    coins = _coins(args, cfg)
    multi = len(coins) > 1
    found = False
    for coin in coins:
        path = _data_dir(cfg, args.data_dir, coin, multi=multi) / "status.json"
        if not path.is_file():
            print(f"no status at {path}")
            continue
        found = True
        if multi:
            print(f"=== {coin} ===")
        print(path.read_text(encoding="utf-8"))
    return 0 if found else 1


def cmd_halt(args) -> int:
    cfg = _cfg(args)
    coins = _coins(args, cfg)
    multi = len(coins) > 1
    for coin in coins:
        path = _data_dir(cfg, args.data_dir, coin, multi=multi)
        path.mkdir(parents=True, exist_ok=True)
        (path / "KILL").write_text("manual halt\n", encoding="utf-8")
        print(f"halted new entries ({path / 'KILL'}); open position keeps its stop")
    return 0


def cmd_resume(args) -> int:
    cfg = _cfg(args)
    coins = _coins(args, cfg)
    multi = len(coins) > 1
    for coin in coins:
        path = _data_dir(cfg, args.data_dir, coin, multi=multi)
        path.mkdir(parents=True, exist_ok=True)
        kill = path / "KILL"
        if kill.exists():
            kill.unlink()
            print(f"{coin}: resumed")
        else:
            print(f"{coin}: not halted")
        # Position-mismatch and equity halts live only in state; without clearing
        # them here the CLI has no way back short of deleting the state file.
        store = StateStore(path / "state.json")
        if store.path.is_file():
            try:
                state = store.load(cfg.equity_usd)
            except RuntimeError as error:
                print(f"warn: {coin}: {error}; state halt left in place")
                continue
            if state.halted_reason:
                print(f"{coin}: cleared halt: {state.halted_reason}")
                state.halted_reason = None
                store.save(state)
                print("stop the loop before resuming a state halt: a running loop keeps its own copy in memory")
    return 0


def cmd_heartbeat(args) -> int:
    """Exit non-zero and alert when the loop has gone quiet.

    Meant for an external timer (launchd): a running bot refreshes status.json
    every poll, a dead or wedged one does not. Re-alerts at most once per
    ``max_age_seconds`` so an outage does not spam. Multi-coin checks every
    active coin and alerts on the first stale one.
    """
    cfg = _cfg(args)
    coins = _coins(args, cfg)
    multi = len(coins) > 1
    max_age = args.max_age_seconds or max(60, 3 * cfg.poll_seconds)
    now = time.time()
    problems: list[tuple[str, Path, str]] = []
    for coin in coins:
        data_dir = _data_dir(cfg, args.data_dir, coin, multi=multi)
        status = data_dir / "status.json"
        try:
            age = now - status.stat().st_mtime
            if age > max_age:
                problems.append((coin, status, f"loop silent {age / 60:.1f} min (limit {max_age / 60:.1f})"))
        except FileNotFoundError:
            problems.append((coin, status, "no status.json"))
    if not problems:
        print(f"ok: {len(coins)} coin(s) fresh")
        return 0
    # Rate-limit alerts from the first problem's data dir (same as single-coin).
    coin, status, problem = problems[0]
    data_dir = status.parent
    marker = data_dir / ".heartbeat-alert"
    try:
        last = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0.0
    detail = "; ".join(f"{c}: {p}" for c, _, p in problems)
    text = f"hlbot {cfg.network}/{','.join(c for c, _, _ in problems)} {cfg.mode}: {detail}"
    if now - last >= max_age:
        if notify(webhook_url(cfg), text):
            try:
                marker.write_text(f"{now}\n", encoding="utf-8")
            except OSError:
                pass
        else:
            print("warn: alert not delivered")
    for coin, status, problem in problems:
        print(f"STALE: {coin}: {problem} ({status})")
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hlbot", description="Guarded EMA/ATR Hyperliquid perp bot")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--config", default="config.toml")

    p = sub.add_parser("init", help="write config.example.toml to the config path")
    common(p)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("doctor", help="check connectivity, config and credentials")
    common(p)
    p.add_argument("--key-file")
    p.add_argument("--address")
    p.add_argument("--live", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("account", help="show balance, positions and orders for an address")
    common(p)
    p.add_argument("--address")
    p.set_defaults(func=cmd_account)

    p = sub.add_parser("backtest", help="run the strategy over historical candles")
    common(p)
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--coin")
    p.add_argument("--interval", choices=sorted(MINUTES))
    p.add_argument(
        "--funding-bps-hour", type=float, default=None,
        help="constant hourly funding in bps (overrides historical fundingHistory)",
    )
    p.add_argument("--cache", help="SQLite market-history path (default data/history.sqlite)")
    p.add_argument("--refresh", action="store_true", help="refetch candles/funding ignoring cache")
    p.add_argument(
        "--allow-partial", action="store_true",
        help="permit a shorter window than --days when the API/cache cannot cover it",
    )
    p.add_argument("--csv")
    p.add_argument("--journal", help="write per-trade journal CSV (entry/exit/R/guard/funding)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser(
        "sweep",
        help="walk-forward grid: PF distribution across windows (not the best cell)",
    )
    common(p)
    p.add_argument("--days", type=int, default=180)
    p.add_argument("--windows", type=int, default=6, help="non-overlapping calendar windows")
    p.add_argument("--coin")
    p.add_argument("--intervals", nargs="+", default=["15m", "1h", "4h"], choices=sorted(MINUTES))
    p.add_argument("--stop-atr", nargs="+", default=["1.5", "2", "3"])
    p.add_argument("--take-profit-r", nargs="+", default=["1", "1.5", "2", "3"])
    p.add_argument(
        "--trend-ema", nargs="+", default=["0", "200"],
        help="0 disables the trend filter; otherwise period length",
    )
    p.add_argument(
        "--funding-bps-hour", type=float, default=None,
        help="constant hourly funding in bps (overrides historical fundingHistory)",
    )
    p.add_argument("--cache", help="SQLite market-history path (default data/history.sqlite)")
    p.add_argument("--refresh", action="store_true")
    p.add_argument(
        "--allow-partial", action="store_true",
        help="permit a shorter window than --days when the API/cache cannot cover it",
    )
    p.add_argument("--json", help="write full per-window results to this path")
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser("run", help="trade (paper by default); multi-coin round-robins one process")
    common(p)
    p.add_argument("--coins", nargs="+", help="override config coins (one position per coin)")
    p.add_argument("--key-file")
    p.add_argument("--address")
    p.add_argument("--data-dir")
    p.add_argument("--once", action="store_true")
    p.add_argument("--i-understand-live-risk", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("transfer", help="move USDC between spot and perp")
    common(p)
    p.add_argument("--amount", type=float, required=True)
    p.add_argument("--to", choices=["perp", "spot"], default="perp")
    p.add_argument("--key-file")
    p.add_argument("--address")
    p.set_defaults(func=cmd_transfer)

    p = sub.add_parser("status", help="show the last bot status")
    common(p)
    p.add_argument("--coins", nargs="+")
    p.add_argument("--data-dir")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "drift",
        help="re-run baseline backtest(s); exit 2 and alert if trades/win-rate drift",
    )
    common(p)
    p.add_argument("--baseline", default="deploy/drift-baseline.json",
                   help="committed baseline JSON (checks + bands)")
    p.add_argument("--notify", action="store_true",
                   help="POST drift via alert_webhook / HL_ALERT_WEBHOOK")
    p.add_argument(
        "--funding-bps-hour", type=float, default=None,
        help="constant hourly funding in bps (overrides historical fundingHistory)",
    )
    p.add_argument("--cache", help="SQLite market-history path (default data/history.sqlite)")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--allow-partial", action="store_true")
    p.set_defaults(func=cmd_drift)

    p = sub.add_parser("journal", help="summarize the append-only trade journal CSV")
    common(p)
    p.add_argument("--data-dir")
    p.add_argument("--path", help="journal CSV path (default data/<network>/<coin>/journal.csv)")
    p.add_argument("--csv", help="copy the journal to this path")
    p.set_defaults(func=cmd_journal)

    p = sub.add_parser("heartbeat", help="fail and alert when the loop has gone quiet")
    common(p)
    p.add_argument("--coins", nargs="+")
    p.add_argument("--data-dir")
    p.add_argument("--max-age-seconds", type=int, default=0,
                   help="staleness limit (default max(60, 3 * poll_seconds))")
    p.set_defaults(func=cmd_heartbeat)

    p = sub.add_parser("halt", help="block new entries")
    common(p)
    p.add_argument("--coins", nargs="+")
    p.add_argument("--data-dir")
    p.set_defaults(func=cmd_halt)

    p = sub.add_parser("resume", help="clear a halt")
    common(p)
    p.add_argument("--coins", nargs="+")
    p.add_argument("--data-dir")
    p.set_defaults(func=cmd_resume)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 1
    except (ApiError, RuntimeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

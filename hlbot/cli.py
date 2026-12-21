"""hlbot command line."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import __version__
from .alert import notifier, notify, webhook_url
from .api import ApiError, InfoClient
from .backtest import MINUTES, Backtester, result_dict
from .bias import BiasDesk
from .broker import LiveBroker, PaperBroker
from .config import Config, ConfigError, load, load_private_key, validate
from .engine import Engine
from .llm import LlmClient, LlmError, LlmStrategy
from .risk import Guard
from .state import StateStore
from .strategy import EmaAtrStrategy
from .watch import exit_code, run_once

ROOT = Path.cwd()


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", flush=True)


def _cfg(args) -> Config:
    path = Path(args.config)
    if not path.is_file():
        raise ConfigError(f"config not found: {path} (run `hlbot init`)")
    return load(path)


def _data_dir(cfg: Config, override: str | None) -> Path:
    return Path(override).expanduser() if override else ROOT / "data" / cfg.network / cfg.coin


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


def _llm_client(cfg: Config) -> LlmClient:
    api_key = os.environ.get(cfg.llm_api_key_env, "").strip()
    if not api_key:
        raise ConfigError(
            f"strategy = 'llm' needs {cfg.llm_api_key_env} set in the environment")
    return LlmClient(cfg.llm_base_url, cfg.llm_model, api_key,
                     temperature=cfg.llm_temperature,
                     json_mode=cfg.llm_json_mode,
                     retries=cfg.llm_retries,
                     extra_body=cfg.llm_extra_body)


def _strategy(cfg: Config, info: InfoClient | None = None,
              data_dir: Path | None = None, log_fn=None):
    """Build the configured strategy; the LLM one needs its API key."""
    if cfg.strategy == "llm":
        strategy = LlmStrategy(cfg, _llm_client(cfg))
        if cfg.bias_source != "off" and data_dir is not None:
            # A separate client keeps the desk's token usage out of the entry
            # calls' accounting. "file" only reads; it needs no model access.
            desk_client = _llm_client(cfg) if cfg.bias_source == "builtin" else None
            strategy.bias_desk = BiasDesk(cfg, data_dir / "bias.json", info,
                                          desk_client, log_fn)
        return strategy
    return EmaAtrStrategy(cfg)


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
    print(f"ok: config {args.config} valid; mode={cfg.mode} interval={cfg.interval} "
          f"strategy={cfg.strategy}")
    if cfg.strategy == "llm":
        api_key = os.environ.get(cfg.llm_api_key_env, "").strip()
        if api_key:
            print(f"ok: {cfg.llm_api_key_env} set; model {cfg.llm_model} at {cfg.llm_base_url}")
        else:
            print(f"FAIL: strategy = 'llm' but {cfg.llm_api_key_env} is not set")
            return 1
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
    if cfg.strategy != "ema":
        print("FAIL: backtest supports only strategy = 'ema'; "
              "for LLM use `hlbot llm-replay`")
        return 1
    end = int(time.time() * 1000)
    start = end - args.days * 86_400_000
    info = InfoClient(cfg.base_url)
    try:
        sz_decimals = _sz_decimals(info, cfg)
        candles = info.candles(cfg.coin, cfg.interval, start, end)
    except (ApiError, ConfigError) as error:
        print(f"FAIL: {error}")
        return 1
    try:
        result = Backtester(cfg, sz_decimals, args.funding_bps_hour).run(candles)
    except ValueError as error:
        print(f"FAIL: {error}")
        return 1
    data = result_dict(result)
    curve = data.pop("equity_curve")
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"{cfg.coin} {cfg.interval} {len(candles)} candles | return {data['total_return_pct']:.2f}% "
              f"vs buy&hold {data['buy_hold_return_pct']:.2f}% | maxDD {data['max_drawdown_pct']:.2f}%")
        print(f"trades {data['trades']} win {data['win_rate_pct']:.1f}% PF {data['profit_factor']} "
              f"expectancy {data['expectancy']:.3f}R fees {data['fees_paid']:.2f} sharpe {data['sharpe']:.2f}")
        print(f"ending equity {data['ending_equity']:.2f} from {data['starting_equity']:.2f}; halted={data['halted']}")
    if args.csv:
        with open(args.csv, "w", encoding="utf-8") as handle:
            handle.write("i,equity\n")
            for i, value in enumerate(curve):
                handle.write(f"{i},{value}\n")
        print(f"equity curve: {args.csv}")
    return 0


def cmd_llm_replay(args) -> int:
    """Offline cached LLM replay: fees + token costs, multi-window + walk-forward."""
    from .llm_replay import report_dict, run_replay

    base = _cfg(args)
    overrides: dict = {
        "coin": args.coin or base.coin,
        "interval": args.interval or base.interval,
        "strategy": "llm",
        "mode": "paper",
    }
    if args.model:
        overrides["llm_model"] = args.model
    if args.reasoning_off:
        body = dict(base.llm_extra_body)
        body["reasoning"] = {"enabled": False}
        overrides["llm_extra_body"] = body
    cfg = validate(replace(base, **overrides))
    api_key = os.environ.get(cfg.llm_api_key_env, "").strip()
    if not api_key:
        print(f"FAIL: set {cfg.llm_api_key_env} for live LLM calls (cache hits need no key "
              "only when the cache already covers every candle)")
        return 1
    end = int(time.time() * 1000)
    start = end - args.days * 86_400_000
    info = InfoClient(cfg.base_url)
    try:
        sz_decimals = _sz_decimals(info, cfg)
        candles = info.candles(cfg.coin, cfg.interval, start, end)
    except (ApiError, ConfigError) as error:
        print(f"FAIL: {error}")
        return 1
    client = LlmClient(cfg.llm_base_url, cfg.llm_model, api_key,
                       temperature=cfg.llm_temperature,
                       json_mode=cfg.llm_json_mode,
                       retries=cfg.llm_retries,
                       extra_body=cfg.llm_extra_body)
    cache_dir = Path(args.cache_dir).expanduser()
    try:
        report = run_replay(cfg, candles, sz_decimals, client, cache_dir,
                            n_windows=args.windows,
                            funding_bps_hour=args.funding_bps_hour,
                            walk_forward=not args.no_walk_forward)
    except ValueError as error:
        print(f"FAIL: {error}")
        return 1
    data = report_dict(report)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"llm-replay {cfg.coin} {cfg.interval} model={cfg.llm_model} "
              f"candles={len(candles)} windows={args.windows}")
        for window in report.windows:
            bt = window.backtest
            print(f"  {window.label}: trades={bt['trades']} wr={bt['win_rate_pct']:.1f}% "
                  f"fees={bt['fees_paid']:.2f} llm=${window.llm_est_usd:.4f} "
                  f"net={window.net_equity_after_llm:.2f} "
                  f"live_calls={window.live_calls} cache_hits={window.cache_hits}")
        for fold in report.walk_forward:
            test = fold["test"]
            bt = test["backtest"]
            print(f"  oos{fold['fold']}: trades={bt['trades']} wr={bt['win_rate_pct']:.1f}% "
                  f"net={test['net_equity_after_llm']:.2f}")
    if args.out:
        Path(args.out).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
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


def cmd_analyze(args) -> int:
    wallet = (args.wallet or args.address or "").strip()
    if not wallet:
        cfg = _cfg(args)
        wallet = cfg.account_address
    if not wallet:
        print("error: wallet address required (pass one, --address, or set account_address)", file=sys.stderr)
        return 1
    try:
        from .analyzer import run
    except ImportError as error:
        print(f"error: analyzer deps missing ({error}); install with: pip install -e '.[analyzer]'", file=sys.stderr)
        return 1
    args.wallet = wallet
    print(run(args))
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
    data_dir = _data_dir(cfg, args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    store = StateStore(data_dir / "state.json")
    try:
        store.lock()  # before any network: a duplicate run should cost nothing
    except RuntimeError as error:
        print(f"FAIL: {error}")
        return 1
    try:
        return _run(cfg, args, data_dir, store)
    finally:
        store.unlock()


def _run(cfg: Config, args, data_dir: Path, store: StateStore) -> int:
    info = InfoClient(cfg.base_url)
    try:
        sz_decimals = _sz_decimals(info, cfg)
    except (ApiError, ConfigError) as error:
        print(f"FAIL: {error}")
        return 1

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
        broker = LiveBroker(cfg, info, wallet, address, sz_decimals)
        print(f"LIVE {cfg.network} {cfg.coin} {cfg.interval} account={address}")
    else:
        broker = None
        print(f"PAPER {cfg.network} data {cfg.coin} {cfg.interval}")

    state = store.load(cfg.equity_usd)
    if broker is None:
        broker = PaperBroker(cfg, sz_decimals, state)
    else:
        broker.attach(state)
    strategy = _strategy(cfg, info, data_dir, log)
    engine = Engine(cfg, info, broker, store, strategy, Guard(cfg), data_dir, log,
                    notifier(webhook_url(cfg)))

    def stop(signum, frame):
        del signum, frame
        log("stopping")
        engine.shutdown()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    if broker is None:
        log(f"equity={state.equity:.2f} position={state.position}")
    else:
        # Live: state may be the config default until reconcile_start pulls
        # the real balance from the exchange (first start) — label it as such.
        log(f"pre-reconcile state: equity={state.equity:.2f} position={state.position}")
    try:
        engine.run(once=args.once)
    finally:
        store.save(engine.state)
        info.close()
        store.unlock()
    log("done")
    return 0


def cmd_status(args) -> int:
    cfg = _cfg(args)
    path = _data_dir(cfg, args.data_dir) / "status.json"
    if not path.is_file():
        print(f"no status at {path}")
        return 1
    print(path.read_text(encoding="utf-8"))
    return 0


def cmd_bias(args) -> int:
    """Show the bias read; --refresh asks the desk for a new one now."""
    cfg = _cfg(args)
    if cfg.bias_source == "off":
        print("bias_source is 'off' in this config")
        return 1
    data_dir = _data_dir(cfg, args.data_dir)
    info = InfoClient(cfg.base_url)
    try:
        client = _llm_client(cfg) if args.refresh and cfg.bias_source == "builtin" else None
        desk = BiasDesk(cfg, data_dir / "bias.json", info, client)
        now_ms = int(time.time() * 1000)
        bias = desk.refresh(now_ms, force=True) if args.refresh else desk.current(now_ms)
    except (ConfigError, LlmError) as error:
        print(f"FAIL: {error}")
        return 1
    finally:
        info.close()
    if bias is None:
        print(f"no fresh bias at {data_dir / 'bias.json'}"
              + ("" if args.refresh else " (use --refresh to generate one)"))
        return 1
    print(bias.prompt_line(now_ms))
    return 0


def _fmt_money(value) -> str:
    return "-" if value is None else f"{value:+.4f}" if isinstance(value, float) else str(value)


def cmd_review(args) -> int:
    """Scorecard over one data directory: trades, costs, LLM decisions."""
    from .review import load_decisions, scorecard

    cfg = _cfg(args)
    data_dir = _data_dir(cfg, args.data_dir)
    start = args.start_equity if args.start_equity > 0 else cfg.equity_usd
    if cfg.mode == "live" and args.start_equity <= 0:
        print("note: live net is measured against config equity_usd, which is not the "
              "funded amount; pass --start-equity for a meaningful net (residuals then "
              "fold funding + transfers into funding/other)")
    store = StateStore(data_dir / "state.json")
    if not store.path.is_file():
        print(f"no state at {store.path}")
        return 1
    state = store.load(cfg.equity_usd)
    decisions = load_decisions(data_dir / "llm_log.jsonl")

    status_path = data_dir / "status.json"
    status: dict | None = None
    if status_path.is_file():
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            status = loaded if isinstance(loaded, dict) else None
        except json.JSONDecodeError:
            status = None
    unrealized = None
    if status and status.get("position"):
        # The loop's own mark-to-market, from its last poll. review never opens
        # a network connection; a live price read is what backtest/watch are for.
        unrealized = status["position"].get("unrealized")

    sc = scorecard(state, decisions, start,
                   llm_min_confidence=cfg.llm_min_confidence if cfg.strategy == "llm" else None)
    if unrealized is not None and state.position is not None:
        sc["unrealized"] = unrealized
        sc["unrealized_source"] = "status.json"
    sc_head = {"coin": cfg.coin, "interval": cfg.interval, "mode": cfg.mode,
               "strategy": cfg.strategy, "network": cfg.network, "data_dir": str(data_dir)}
    if args.json:
        print(json.dumps({**sc_head, **sc}, indent=2))
        return 0

    print(f"{sc_head['coin']} {sc_head['interval']} {sc_head['mode']} ({sc_head['strategy']}) — {data_dir}")
    pf = sc["profit_factor"]
    print(f"equity {sc['start_equity']:.2f} -> {sc['equity']:.2f} | net {_fmt_money(sc['net_pnl'])} "
          f"| gross {_fmt_money(sc['gross_pnl'])} fees -{sc['fees']:.4f} "
          f"funding/other {_fmt_money(sc['funding_other'])}")
    print(f"closed {sc['closed_trades']} | wins {sc['wins']} losses {sc['losses']} "
          f"| win {sc['win_rate_pct']}% | PF {pf if pf != 'inf' else 'inf'} "
          f"| expectancy {_fmt_money(sc['expectancy_usd'])}/trade")
    if sc["open_entry"]:
        o = sc["open_entry"]
        print(f"open: {o['side']} {o['size']} @ {o['entry']:.6g} (entry fee {o['fee']:.4f})"
              + (f" | unrealized {_fmt_money(sc['unrealized'])}" if sc.get("unrealized") is not None else ""))
    if sc["fills_truncated"]:
        print("note: fill history capped at 200 — older trades are missing")
    if sc["state_counters"]["halted"]:
        print(f"halted: {sc['state_counters']['halted']}")
    llm = sc["llm"]
    if llm["calls"]:
        sides = llm["proposed_side"]
        c = llm["confidences"]
        print(f"llm: {llm['calls']} calls, est ${llm['est_usd']:.4f} "
              f"({llm['in_tokens']} in / {llm['out_tokens']} out tokens), "
              f"errors {llm['error_calls']}")
        print(f"proposals: long {sides['long']} short {sides['short']} none {sides['none']} "
              f"| conf n={c['n']} avg={c['avg']} min={c['min']} max={c['max']} "
              f"| floor {c['floor']} blocked {c['floor_skips']}")
        if sc["trades"]:
            print("closed trades (entry conf -> net after all fees):")
            for i, t in enumerate(sc["trades"], 1):
                ec = f"{t['entry_confidence']:.2f}" if t["entry_confidence"] is not None else " n/a"
                print(f"  {i:2d}. {t['side']:5s} {t['ts_open']} -> {t['ts_close']} "
                      f"{t['reason']:10s} conf {ec} net {_fmt_money(t['net'])}")
    else:
        print("llm: no llm_log.jsonl records (pre-instrumentation run or ema strategy)")
    return 0


def cmd_halt(args) -> int:
    cfg = _cfg(args)
    path = _data_dir(cfg, args.data_dir)
    path.mkdir(parents=True, exist_ok=True)
    (path / "KILL").write_text("manual halt\n", encoding="utf-8")
    print(f"halted new entries ({path / 'KILL'}); open position keeps its stop")
    return 0


def cmd_resume(args) -> int:
    cfg = _cfg(args)
    path = _data_dir(cfg, args.data_dir)
    path.mkdir(parents=True, exist_ok=True)
    kill = path / "KILL"
    if kill.exists():
        kill.unlink()
        print("resumed")
    else:
        print("not halted")
    # Position-mismatch and equity halts live only in state; without clearing
    # them here the CLI has no way back short of deleting the state file.
    store = StateStore(path / "state.json")
    if store.path.is_file():
        try:
            state = store.load(cfg.equity_usd)
        except RuntimeError as error:
            print(f"warn: {error}; state halt left in place")
            return 0
        if state.halted_reason:
            print(f"cleared halt: {state.halted_reason}")
            state.halted_reason = None
            store.save(state)
            print("stop the loop before resuming a state halt: a running loop keeps its own copy in memory")
    return 0


def cmd_watch(args) -> int:
    """Read-only pass: stops, beacon, fill ledger, at most one daily digest.

    No key. Safe to cron on another machine. Exit 2 when a position is naked
    or the bot beacon is stale. ``--loop`` is for a VM without a scheduler.
    """
    cfg = _cfg(args)
    address = _account(cfg, args.address or "")
    if not address:
        print("FAIL: watch needs account_address, HL_ACCOUNT_ADDRESS, or --address")
        return 1
    watch_dir = Path(args.watch_dir).expanduser()
    status = Path(args.status_file).expanduser() if args.status_file else None
    log_file = Path(args.log_file).expanduser() if args.log_file else None
    info = InfoClient(cfg.base_url)

    def once() -> int:
        report = run_once(
            cfg, info, address, watch_dir,
            max_age=args.max_age_seconds, since_days=args.since_days,
            status_file=status, log_file=log_file,
            digest_now=args.digest_now, alert=not args.no_alert)
        for line in report.lines:
            print(line)
        if report.blind or report.beacon_problem or report.problems:
            return exit_code(report)
        return 0

    if args.loop and args.interval < 30:
        print("FAIL: --interval must be >= 30")
        info.close()
        return 1
    try:
        if not args.loop:
            return once()
        # --digest-now is a one-shot override. A loop must not re-send it.
        forced = args.digest_now

        def looped() -> int:
            nonlocal forced
            args.digest_now = forced
            forced = False
            return once()

        while True:
            looped()
            time.sleep(args.interval)
    finally:
        info.close()


def cmd_heartbeat(args) -> int:
    """Exit non-zero and alert when the loop has gone quiet.

    Meant for an external timer (launchd): a running bot refreshes status.json
    every poll, a dead or wedged one does not. Re-alerts at most once per
    ``max_age_seconds`` so an outage does not spam.
    """
    cfg = _cfg(args)
    data_dir = _data_dir(cfg, args.data_dir)
    status = data_dir / "status.json"
    max_age = args.max_age_seconds or max(60, 3 * cfg.poll_seconds)
    now = time.time()
    try:
        age = now - status.stat().st_mtime
        problem = f"loop silent {age / 60:.1f} min (limit {max_age / 60:.1f})" if age > max_age else None
    except FileNotFoundError:
        age, problem = None, "no status.json"
    if problem is None:
        print(f"ok: status {age:.0f}s old")
        return 0
    marker = data_dir / ".heartbeat-alert"
    try:
        last = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0.0
    text = f"hlbot {cfg.network}/{cfg.coin} {cfg.mode}: {problem}"
    if now - last >= max_age:
        if notify(webhook_url(cfg), text):
            try:
                marker.write_text(f"{now}\n", encoding="utf-8")
            except OSError:
                pass
        else:
            print("warn: alert not delivered")
    print(f"STALE: {problem} ({status})")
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

    p = sub.add_parser("analyze", help="forensic wallet report: behavior, skill vs luck, regime")
    common(p)
    p.add_argument("wallet", nargs="?", help="wallet address (default: --address or config account_address)")
    p.add_argument("--address")
    p.add_argument("--days", type=int, default=None,
                   help="only fetch fills from the last N days (default: full history)")
    p.add_argument("--max-trades", type=int, default=100_000,
                   help="keep at most N most recent fills; 0 = unlimited")
    p.add_argument("--fee-bps", type=float, default=0.0,
                   help="hypothetical extra fee in bps on closed-trade volume")
    p.add_argument("--mom-days", type=int, default=30,
                   help="recent days of entries for entry-timing analysis")
    p.add_argument("--mom-coins", type=int, default=8,
                   help="max coins to fetch candles for entry timing")
    p.add_argument("--no-momentum", action="store_true",
                   help="skip entry-timing candle analysis")
    p.add_argument("--no-twap", action="store_true",
                   help="exclude TWAP slice fills")
    p.add_argument("--refresh", action="store_true",
                   help="ignore caches and refetch everything")
    p.add_argument("--data-dir", default=None,
                   help="cache directory (default: data/analyzer-hyperliquid)")
    p.add_argument("--report-dir", default=None,
                   help="report output directory (default: reports)")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("backtest", help="run the strategy over historical candles")
    common(p)
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--coin")
    p.add_argument("--interval", choices=sorted(MINUTES))
    p.add_argument("--funding-bps-hour", type=float, default=0.0)
    p.add_argument("--csv")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser("llm-replay", help="cached offline LLM replay (fees + token costs)")
    common(p)
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--coin")
    p.add_argument("--interval", choices=sorted(MINUTES))
    p.add_argument("--model", help="override llm_model for a ladder step")
    p.add_argument("--reasoning-off", action="store_true",
                   help="force llm_extra_body.reasoning.enabled = false")
    p.add_argument("--windows", type=int, default=3)
    p.add_argument("--no-walk-forward", action="store_true")
    p.add_argument("--funding-bps-hour", type=float, default=0.0)
    p.add_argument("--cache-dir", default="data/llm-replay-cache")
    p.add_argument("--out", help="write the full JSON report to this path")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_llm_replay)

    p = sub.add_parser("run", help="trade (paper by default)")
    common(p)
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
    p.add_argument("--data-dir")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("bias", help="show the higher-timeframe bias read (--refresh to regenerate)")
    common(p)
    p.add_argument("--data-dir")
    p.add_argument("--refresh", action="store_true")
    p.set_defaults(func=cmd_bias)

    p = sub.add_parser("review", help="scorecard over a run's state: trades, fees, LLM cost/confidence")
    common(p)
    p.add_argument("--data-dir")
    p.add_argument("--start-equity", type=float, default=0.0,
                   help="net-PnL baseline; for live this is what the account was funded with")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("watch", help="read-only stop check, deadman, fill ledger, daily digest")
    common(p)
    p.add_argument("--address")
    p.add_argument("--watch-dir", default="watch-data")
    p.add_argument("--max-age-seconds", type=int, default=900,
                   help="beacon staleness limit (default 900)")
    p.add_argument("--since-days", type=int, default=30,
                   help="how far back to backfill the fill ledger on first run")
    p.add_argument("--status-file", default="",
                   help="optional local status.json; its mtime counts as a beacon")
    p.add_argument("--log-file", default="",
                   help="optional bot log; LLM decision counts go in the daily digest")
    p.add_argument("--digest-now", action="store_true",
                   help="print and send today's digest even if one was already sent")
    p.add_argument("--no-alert", action="store_true")
    p.add_argument("--loop", action="store_true",
                   help="repeat forever (use cron unless this host has no scheduler)")
    p.add_argument("--interval", type=int, default=300, help="seconds between --loop passes")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("heartbeat", help="fail and alert when the loop has gone quiet")
    common(p)
    p.add_argument("--data-dir")
    p.add_argument("--max-age-seconds", type=int, default=0,
                   help="staleness limit (default max(60, 3 * poll_seconds))")
    p.set_defaults(func=cmd_heartbeat)

    p = sub.add_parser("halt", help="block new entries")
    common(p)
    p.add_argument("--data-dir")
    p.set_defaults(func=cmd_halt)

    p = sub.add_parser("resume", help="clear a halt")
    common(p)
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

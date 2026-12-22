"""The live/paper loop: closed-candle decisions, exits first, one position max."""

from __future__ import annotations

import json
import os
import time
from datetime import date
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .api import ApiError, InfoClient
from .broker import BrokerError, LiveBroker, PaperBroker
from .config import Config
from .models import Candle, ExitReason, Fill, Position, Side
from .review import pair_trades
from .risk import Guard, size_position, utc_day
from .indicators import WilderAtr
from .llm import LlmUnavailable
from .state import StateStore
from .strategy import EmaAtrStrategy, paper_entry_gate, paper_regime_block

INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000, "3d": 259_200_000, "1w": 604_800_000,
    "1M": 2_592_000_000,
}


class Engine:
    def __init__(self, cfg: Config, info: InfoClient, broker: Any, store: StateStore,
                 strategy: EmaAtrStrategy, guard: Guard, data_dir: str | Path,
                 log: Callable[[str], None] = print,
                 notify: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.info = info
        self.broker = broker
        self.store = store
        self.strategy = strategy
        self.guard = guard
        self.data_dir = Path(data_dir)
        self.log = log
        self.notify = notify or (lambda text: None)
        # Position-aware, log-aware strategies (the LLM one) get wired up here.
        if hasattr(self.strategy, "log") and self.strategy.log is None:
            self.strategy.log = self.log
        if hasattr(self.strategy, "cost_path") and self.strategy.cost_path is None:
            self.strategy.cost_path = self.data_dir / "llm_log.jsonl"
        self._alerted: str | None = None
        self.state = store.load(cfg.equity_usd)
        self.sz_decimals = broker.sz_decimals
        self.stopping = False
        # Both brokers keep the same state object the engine persists.
        broker.state = self.state
        if isinstance(broker, LiveBroker):
            broker.attach(self.state)

    # -- helpers ---------------------------------------------------------
    @property
    def kill_file(self) -> Path:
        return self.data_dir / "KILL"

    def _alert(self, blocked: str | None) -> None:
        """Notify once per transition into a blocked state, not every poll."""
        if blocked == self._alerted:
            return
        self._alerted = blocked
        if blocked is None:
            return
        pos = self.state.position
        held = f"{pos.side.value} {pos.size}" if pos else "flat"
        self.notify(
            f"hlbot {self.cfg.network}/{self.cfg.coin} {self.cfg.mode}: {blocked} | "
            f"equity {self.state.equity:.2f} day_loss {self.guard.day_loss_pct(self.state):.2f}% "
            f"position {held}")

    def write_status(self, blocked: str | None, mark: float | None, error: str | None = None) -> None:
        self._alert(blocked)
        pos = self.state.position
        payload = {
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "network": self.cfg.network, "mode": self.cfg.mode, "coin": self.cfg.coin,
            "equity": round(self.state.equity, 2),
            "position": None if not pos else {
                "side": pos.side.value, "size": pos.size, "entry": pos.entry,
                "stop": pos.stop, "take_profit": pos.take_profit,
                "unrealized": round(pos.unrealized(mark), 2) if mark else None,
            },
            "blocked": blocked, "halted": self.state.halted_reason,
            "day": self.state.day, "day_loss_pct": round(self.guard.day_loss_pct(self.state), 2),
            "trades": self.state.trades, "wins": self.state.wins, "losses": self.state.losses,
            "error": error,
        }
        cost = getattr(self.strategy, "cost", None)
        if isinstance(cost, dict):  # LLM strategy: what the calls have cost so far
            payload["llm_calls"] = int(cost.get("calls", 0))
            payload["llm_est_usd"] = round(float(cost.get("est_usd", 0.0)), 4)
        desk = getattr(self.strategy, "bias_desk", None)
        if desk is not None:
            now = int(time.time() * 1000)
            bias = desk.current(now)
            payload["bias"] = None if bias is None else {
                "bias": bias.bias, "regime": bias.regime,
                "confidence": bias.confidence, "age_min": int(bias.age_minutes(now))}
            payload["bias_calls"] = desk.calls
        path = self.data_dir / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def _reserve_paper_entry(self, now_ms: int) -> str | None:
        """Reserve before opening; uncertainty or a failed durable write blocks entries."""
        day = utc_day(now_ms)
        old_day = self.state.entry_count_day
        count = self.state.daily_entry_count
        try:
            if old_day:
                parsed = date.fromisoformat(old_day)
                if parsed.isoformat() != old_day or old_day > day:
                    return "entry-accounting-unavailable" if self.cfg.daily_new_entry_limit else None
            elif count != 0:
                return "entry-accounting-unavailable" if self.cfg.daily_new_entry_limit else None
        except (ValueError, TypeError):
            return "entry-accounting-unavailable" if self.cfg.daily_new_entry_limit else None
        if old_day != day:
            self.state.entry_count_day = day
            self.state.daily_entry_count = 0
            count = 0
        if type(count) is not int or count < 0:
            return "entry-accounting-unavailable" if self.cfg.daily_new_entry_limit else None
        if self.cfg.daily_new_entry_limit and count >= self.cfg.daily_new_entry_limit:
            return "daily-entry-limit"
        self.state.daily_entry_count = count + 1
        if self.cfg.daily_new_entry_limit:
            try:
                self.store.save(self.state)
                fd = os.open(self.store.path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as error:
                self.log(f"entry accounting failed: {error}")
                return "entry-accounting-unavailable"
        return None

    def _after_close(self, pnl: float, now_ms: int) -> None:
        self.guard.record_close(self.state, pnl, now_ms)
        self.log(f"closed pnl={pnl:.2f} equity={self.state.equity:.2f} "
                 f"consec_losses={self.state.consecutive_losses}")
        self.store.save(self.state)

    def _closed(self, now_ms: int) -> list[Candle]:
        interval_ms = INTERVAL_MS[self.cfg.interval]
        warmup = self.strategy.warmup()
        # The entry gates and prompt context run in paper and live alike, so
        # every broker fetches enough history to evaluate them.
        warmup = max(warmup, self.cfg.paper_breakout_bars + 1,
                     2 * self.cfg.paper_adx_period if self.cfg.paper_adx_min else 0,
                     self.cfg.ema_slow if self.cfg.paper_adx_min else 0,
                     self.cfg.trend_ema if self.cfg.paper_adx_min and self.cfg.require_trend_filter else 0,
                     self.cfg.paper_htf_multiple * (self.cfg.paper_htf_ema + 1),
                     self.cfg.atr_period + 2 if self.cfg.paper_trailing_atr else 0)
        start = now_ms - interval_ms * (warmup + 5)
        candles = self.info.candles(self.cfg.coin, self.cfg.interval, start, now_ms)
        return [c for c in candles if c.ts + interval_ms <= now_ms]

    def _mark(self) -> float:
        try:
            return self.info.mid(self.cfg.coin)
        except ApiError:
            return self.state.position.entry if self.state.position else self.state.equity

    def _sync_strategy(self) -> None:
        """Mirror the held side for short-disabled exit allowances only.

        The LLM prompt is position-blind and caches by candle timestamp alone,
        so a position change must not clear the cache (that would re-bill).
        """
        if hasattr(self.strategy, "position_side"):
            self.strategy.position_side = (
                self.state.position.side if self.state.position else None)
        if hasattr(self.strategy, "trade_history"):
            # Closed round trips from the persisted fills, so the LLM can see
            # what its own recent decisions did and adjust its next proposal.
            self.strategy.trade_history, _ = pair_trades(self.state.fills)

    def _refresh_bias(self, now_ms: int, spend_ts: int | None = None) -> None:
        """Refresh the slow bias read just before paying for an entry call.

        Context only: a desk failure never blocks or alters a trade. Only
        LlmUnavailable escapes, so the supervisor restarts a blind process.
        """
        desk = getattr(self.strategy, "bias_desk", None)
        if desk is None:
            return
        spend = getattr(self.strategy, "spend_blocked", None)
        day_ts = now_ms if spend_ts is None else spend_ts
        if callable(spend) and spend(day_ts):
            return
        prior_usd = getattr(desk, "est_usd", None)
        try:
            desk.refresh(now_ms)
        except LlmUnavailable:
            raise
        except Exception as error:  # noqa: BLE001 - advisory read must not stop trading
            self.log(f"warn: bias desk error: {error}")
        finally:
            after_usd = getattr(desk, "est_usd", None)
            record = getattr(self.strategy, "record_spend", None)
            if (callable(record) and isinstance(prior_usd, (int, float))
                    and isinstance(after_usd, (int, float)) and after_usd > prior_usd):
                record(day_ts, float(after_usd - prior_usd))

    def _daily_cap_reached(self, now_ms: int) -> bool:
        """Read-only twin of the reservation check; uncertain state defers to it."""
        limit = self.cfg.daily_new_entry_limit
        count = self.state.daily_entry_count
        return bool(limit and self.state.entry_count_day == utc_day(now_ms)
                    and type(count) is int and count >= limit)

    def _llm_skip_reason(self, blocked: str | None, candles: list[Candle] | None = None,
                         now_ms: int = 0) -> str | None:
        """When flat, do not buy an LLM proposal that cannot become an entry."""
        if self.state.position is not None:
            return None
        if blocked:
            return f"llm-skipped:{blocked}"
        if isinstance(self.broker, PaperBroker) and self._daily_cap_reached(now_ms):
            return "llm-skipped:daily-entry-limit"
        # Deterministic setup gate first: if no side could pass the entry gate,
        # a model reply could not become an entry, so do not pay to ask.
        regime = paper_regime_block(self.cfg, candles) if candles else None
        if regime:
            return f"llm-skipped:{regime}"
        spend = getattr(self.strategy, "spend_blocked", None)
        spend_ts = candles[-1].ts if candles else (now_ms or None)
        if callable(spend) and spend(spend_ts):
            return "llm-skipped:llm-spend-cap"
        return None

    def _interpret_action(self, proposed: Side | None) -> str:
        """Map a position-blind proposal onto enter / hold / reverse / exit."""
        held = self.state.position.side if self.state.position else None
        if held is None:
            return "enter" if proposed is not None else "hold"
        if proposed is None or proposed is held:
            return "hold"
        return "reverse" if self.cfg.allow_short else "exit"

    # -- live reconciliation --------------------------------------------
    def reconcile_start(self, now_ms: int | None = None) -> None:
        if not isinstance(self.broker, LiveBroker):
            return
        if not self.state.last_candle_ts and not self.state.fills:
            # First live start: the account is the truth, not the paper default.
            equity = self.broker.account_equity()
            self.state.equity = equity
            self.state.day_start_equity = equity
            self.log(f"account equity {equity:.2f}")
        exchange_pos = self.broker.reconcile()
        self._anchor_guards(int(time.time() * 1000) if now_ms is None else int(now_ms))
        local = self.state.position
        if exchange_pos is None and local is None:
            return
        if exchange_pos is None and local is not None:
            self.state.halted_reason = "state has a position the exchange does not; inspect"
            self.log(f"HALT: {self.state.halted_reason}")
            return
        ex = exchange_pos["position"]
        ex_size = abs(float(ex["szi"]))
        ex_side = Side.LONG if float(ex["szi"]) > 0 else Side.SHORT
        if local is None:
            self.state.position = Position(ex_side, ex_size, float(ex["entryPx"]), 0.0, None, 0)
            found = self.broker.recover_triggers(self.state.position)
            if found:
                self.log(f"recovered exchange triggers ({found}) for adopted position")
            else:
                self.log("warn: adopted position has no exchange stop/take-profit resting")
            self.log(f"adopted exchange position {ex_side.value} {ex_size} @ {ex['entryPx']}")
        elif local.side is not ex_side or abs(local.size - ex_size) > 10**-self.sz_decimals:
            self.state.halted_reason = (
                f"position mismatch: local {local.side.value} {local.size} vs exchange {ex_side.value} {ex_size}")
            self.log(f"HALT: {self.state.halted_reason}")
        else:
            found = self.broker.recover_triggers(local)
            if found:
                self.log(f"recovered exchange triggers ({found}); exchange position matches state")
            else:
                self.log("exchange position matches state; warn: no exchange triggers found")
        self.store.save(self.state)

    def _anchor_guards(self, now_ms: int) -> None:
        """Re-seat the day guard and loss streak from the exchange record.

        A restart into a fresh state directory used to re-open the day's risk:
        the day baseline was the *current* equity, not the day's opening one.
        """
        baseline = self.broker.guard_baseline(now_ms)
        if not baseline:
            return
        # A fresh state (day == "") or a restart across UTC midnight: roll to
        # today first so the exchange's day-open anchors it, instead of
        # silently re-baselining to the current (post-loss) equity.
        self.guard.roll_day(self.state, now_ms)
        if abs(self.state.day_start_equity - baseline["day_open"]) > 0.01:
            self.log(f"day baseline re-anchored {self.state.day_start_equity:.2f} "
                     f"-> {baseline['day_open']:.2f}")
        self.state.day_start_equity = baseline["day_open"]
        limit = max(1, self.cfg.max_consecutive_losses)
        losses = int(baseline["trailing_losses"])
        # record_close resets the counter when it arms a cooldown, so a restored
        # run beyond the limit means the cooldown was already spent.
        self.state.consecutive_losses = losses % limit
        if losses >= limit:
            until = int(baseline["last_loss_ms"]) + self.cfg.cooldown_minutes * 60_000
            if until > now_ms:
                self.state.cooldown_until = max(self.state.cooldown_until, until)
                self.log(f"restored loss streak {losses}: cooldown re-armed "
                         f"{(until - now_ms) / 60_000:.0f}m")
            else:
                self.log(f"restored loss streak {losses}: cooldown already spent")
        elif losses:
            self.log(f"restored loss streak {losses}")

    def _closed_fill_totals(self, pos: Position, mark: float) -> tuple[float, float, float, float] | None:
        """Realized PnL, size, average price and fee of the fills that closed ``pos``.

        A market close is IOC and splits into several fills, so the single
        newest close record understates both the PnL and the fee. Walk back from
        the newest close until the position's own size is covered; anything
        older (a previous trade inside the same time window) falls outside that
        size and is ignored. ``None`` when no close fill can be found.
        """
        fills = self.info.user_fills(self.broker.address)
        closed = sorted(
            (f for f in fills
             if f.get("coin") == self.cfg.coin
             and int(f.get("time", 0)) >= pos.opened_ts
             and str(f.get("dir", "")).startswith("Close")),
            key=lambda f: int(f["time"]), reverse=True)
        got = pnl = fee = notional = 0.0
        for fill in closed:
            sz = float(fill.get("sz", 0) or 0)
            got += sz
            pnl += float(fill.get("closedPnl", 0) or 0)
            fee += abs(float(fill.get("fee", 0) or 0))
            notional += sz * float(fill.get("px", 0) or 0)
            if got >= pos.size - 1e-12:
                break
        if got <= 0:
            return None
        size = min(got, pos.size)
        return pnl - fee, size, (notional / got if notional else mark), fee

    def _check_live_closed(self, now_ms: int, mark: float, prior_equity: float) -> bool:
        if not isinstance(self.broker, LiveBroker) or not self.state.position:
            return False
        try:
            exchange_pos = self.broker.reconcile()
        except BrokerError as error:
            self.log(f"warn: reconcile failed: {error}")
            return False
        if exchange_pos is not None:
            return False
        # The exchange-side stop or take-profit fired. Realized PnL is read from
        # the account delta, not guessed from the candle.
        pos = self.state.position
        try:
            equity = self.broker.account_equity()
        except Exception:
            equity = self.state.equity
        pnl = equity - prior_equity
        px, sz, fee = mark, pos.size, 0.0
        # Prefer the exchange fill records: closedPnl and fee are exact and not
        # polluted by deposits or funding.
        try:
            recorded = self._closed_fill_totals(pos, mark)
        except Exception:
            recorded = None
        if recorded is not None:
            pnl, sz, px, fee = recorded
        self.state.equity = equity
        if pos.side is Side.LONG:
            reason = (ExitReason.STOP.value if mark <= pos.stop
                      else ExitReason.TAKE_PROFIT.value if pos.take_profit and mark >= pos.take_profit
                      else "exchange")
        else:
            reason = (ExitReason.STOP.value if mark >= pos.stop
                      else ExitReason.TAKE_PROFIT.value if pos.take_profit and mark <= pos.take_profit
                      else "exchange")
        self.state.trades += 1
        self.state.realized_pnl += pnl
        self.state.fills.append(Fill(now_ms, pos.side, sz, px, fee, reason, pnl))
        self.state.fees_paid += fee
        self.state.position = None
        self.broker.stop_oid = self.broker.tp_oid = None
        self._after_close(pnl, now_ms)
        return True

    # -- one iteration ---------------------------------------------------
    def step(self, now_ms: int | None = None) -> str:
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        self.guard.roll_day(self.state, now_ms)
        self._sync_strategy()
        manual = self.kill_file.exists()
        blocked = self.guard.blocked(self.state, now_ms, manual)
        mark = self._mark()

        if isinstance(self.broker, LiveBroker):
            prior_equity = self.state.equity
            try:
                self.state.equity = self.broker.account_equity()
            except Exception as error:
                self.write_status(blocked, mark, f"equity read: {error}")
                return "equity-error"
            blocked = self.guard.blocked(self.state, now_ms, manual)
            if self._check_live_closed(now_ms, mark, prior_equity):
                blocked = self.guard.blocked(self.state, now_ms, manual)
                self.write_status(blocked, mark)
                return "exchange-close"

        if self.state.equity <= 0 and not self.state.halted_reason:
            self.state.halted_reason = "equity-exhausted"

        interval_ms = INTERVAL_MS[self.cfg.interval]
        candles = self._closed(now_ms)
        if not candles:
            self.write_status(blocked, mark, "no candles")
            return "no-candles"
        # Advance the trail ATR on every closed bar, flat or held, so its seed
        # and Wilder smoothing are continuous like the backtester's history.
        trail = self._trail_atrs(candles) if self.cfg.paper_trailing_atr else {}
        latest = candles[-1]
        previous_last = self.state.last_candle_ts
        is_new = latest.ts > previous_last
        # On a restart, replay every candle the bot did not see so a stop that
        # fired while it was down is not lost. Funding is charged once per bar.
        unseen = [c for c in candles if c.ts > previous_last]
        if is_new:
            self.state.last_candle_ts = latest.ts

        if self.state.position:
            funding_by_ts: dict[int, float] = {}
            if isinstance(self.broker, PaperBroker) and unseen:
                funding_by_ts = self._paper_funding_rates(unseen, interval_ms)
            for candle in (unseen or [latest]):
                fresh = candle.ts > previous_last
                funding = funding_by_ts.get(candle.ts) if fresh else None
                fill = self.broker.check_candle(candle, funding)
                if fill:
                    # The paper book has already applied and cleared the position.
                    self._after_close(fill.pnl, candle.ts)
                    self.write_status(self.guard.blocked(self.state, now_ms, manual), mark)
                    return f"exit:{fill.reason}"
                if fresh and trail.get(candle.ts):
                    # Ratchet only after the old stop was tested on this bar, so
                    # the tighter stop first applies to the next one.
                    pos = self.state.position
                    gap = self.cfg.paper_trailing_atr * trail[candle.ts]
                    pos.stop = (max(pos.stop, candle.close - gap) if pos.side is Side.LONG
                                else min(pos.stop, candle.close + gap))
            if is_new and self.state.position:
                if not self.cfg.reverse_exit:
                    # Exits belong to the resting stop/take-profit (live:
                    # exchange-side triggers; paper: check_candle above). An
                    # opposite proposal is fee-paying churn at small size, and
                    # asking for one bills tokens just to decline it, so while
                    # a position is held this loop does not consult the model.
                    self.write_status(blocked, mark)
                    return "hold"
                # reverse_exit on: an opposite signal is the one exit this
                # loop performs itself. Still skip the LLM when the daily
                # spend cap has already been hit.
                spend = getattr(self.strategy, "spend_blocked", None)
                if callable(spend) and spend(latest.ts):
                    self.write_status("llm-spend-cap", mark)
                    return "hold"
                signal = self.strategy.evaluate(candles)
                action = self._interpret_action(signal.side)
                if action in {"reverse", "exit"} and signal.side is not None:
                    fill = self.broker.close(latest.ts, latest.close, ExitReason.SIGNAL.value)
                    self._after_close(fill.pnl, latest.ts)
                    self.write_status(self.guard.blocked(self.state, now_ms, manual), mark)
                    return f"{action}:{fill.reason}"
        elif is_new:
            skip = self._llm_skip_reason(blocked, candles, now_ms)
            if skip:
                self.write_status(blocked or skip.removeprefix("llm-skipped:"), mark)
                return "flat"
            self._refresh_bias(now_ms, spend_ts=latest.ts)
            signal = self.strategy.evaluate(candles)
            action = self._interpret_action(signal.side)
            if action == "enter" and signal.side and not blocked and self._fresh(latest, now_ms) and self._spread_ok():
                # Deterministic setup gate in both modes: the regime block
                # only pre-checks sides, the chosen side is judged here.
                entry_block = paper_entry_gate(self.cfg, candles, signal.side)
                if entry_block:
                    self.write_status(entry_block, mark)
                    return "flat"
                sizing = size_position(self.cfg, self.state.equity, signal.side, mark,
                                       signal.atr, self.sz_decimals)
                if sizing:
                    if isinstance(self.broker, PaperBroker):
                        entry_block = self._reserve_paper_entry(now_ms)
                        if entry_block:
                            self.write_status(entry_block, mark)
                            return "flat"
                    fill = self.broker.open(signal.side, sizing.size, latest.ts, mark)
                    pos = self.state.position
                    if pos is None:
                        # Shutdown (SIGTERM) flattened the entry before its
                        # stops existed; close_on_exit already booked it.
                        self.write_status(blocked, mark)
                        return f"open:{signal.side.value}:closed"
                    # Anchor the stop/TP to the actual fill, not the pre-trade
                    # reference, so slippage cannot shrink the R multiple.
                    distance = signal.atr * self.cfg.stop_atr
                    pos.stop = fill.price - distance if signal.side is Side.LONG else fill.price + distance
                    pos.take_profit = (None if self.cfg.take_profit_r <= 0 else
                                       fill.price + distance * self.cfg.take_profit_r if signal.side is Side.LONG
                                       else fill.price - distance * self.cfg.take_profit_r)
                    if pos.take_profit is not None and pos.take_profit <= 0:
                        pos.take_profit = None  # same invariant as risk.size_position
                    # A shutdown between the fill and here leaves a detached
                    # position: resting triggers for it would outlive it.
                    if isinstance(self.broker, LiveBroker) and self.state.position is pos:
                        try:
                            self.broker.place_triggers(pos)
                        except Exception:
                            # An unprotected live position is worse than a
                            # flattened one; close before surfacing the failure.
                            closed = self.broker.close(latest.ts, fill.price, ExitReason.GUARD.value)
                            self._after_close(closed.pnl, latest.ts)
                            raise
                    self.log(f"opened {signal.side.value} {fill.size} @ {fill.price:.2f} "
                             f"stop={pos.stop:.2f} tp={pos.take_profit} "
                             f"atr={signal.atr:.5f} candles={len(candles)} "
                             f"span={candles[0].ts}-{latest.ts} reason={signal.reason}")
                    self.store.save(self.state)
                    self.write_status(None, mark)
                    return f"open:{signal.side.value}"
            self.write_status(blocked, mark)
            return "flat" if action != "hold" else "flat"
        self.write_status(blocked, mark)
        return "hold"

    def _trail_atrs(self, candles: list[Candle]) -> dict[int, float]:
        """Trail ATR for bars not yet seen; persisted so restarts keep parity."""
        tracker = self._trail_atr()
        values: dict[int, float] = {}
        fed = False
        for candle in candles:
            if tracker.last_ts is not None and candle.ts <= tracker.last_ts:
                continue
            value = tracker.update(candle)
            fed = True
            if value:
                values[candle.ts] = value
        if fed:
            self._save_trail_atr(tracker)
        return values

    def _trail_atr(self) -> WilderAtr:
        tracker = getattr(self, "_atr_tracker", None)
        if tracker is not None and tracker.period == self.cfg.atr_period:
            return tracker
        tracker = WilderAtr(self.cfg.atr_period)
        try:
            raw = json.loads(self.trail_atr_path.read_text(encoding="utf-8"))
            if raw.get("period") == self.cfg.atr_period:
                tracker = WilderAtr.from_dict(raw)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        self._atr_tracker = tracker
        return tracker

    def _save_trail_atr(self, tracker: WilderAtr) -> None:
        path = self.trail_atr_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(tracker.to_dict()) + "\n", encoding="utf-8")
        tmp.replace(path)

    @property
    def trail_atr_path(self) -> Path:
        return self.data_dir / "trail_atr.json"

    def _paper_funding_rates(self, candles: list[Candle], interval_ms: int) -> dict[int, float]:
        """Map historical hourly funding to each replayed paper candle.

        If the history endpoint is unavailable, retain the previous spot-rate
        fallback rather than preventing paper replay.
        """
        hour_ms = 3_600_000
        try:
            rows = self.info.funding_history(
                self.cfg.coin, candles[0].ts - hour_ms, candles[-1].ts + interval_ms)
            hourly = {ts - ts % hour_ms: rate for ts, rate in rows}
            if hourly:
                rates: dict[int, float] = {}
                for candle in candles:
                    cursor, end, rate = candle.ts, candle.ts + interval_ms, 0.0
                    while cursor < end:
                        hour = cursor - cursor % hour_ms
                        overlap = min(end, hour + hour_ms) - cursor
                        rate += hourly.get(hour, 0.0) * overlap / hour_ms
                        cursor += overlap
                    rates[candle.ts] = rate
                return rates
        except Exception:
            pass
        spot = self.info.funding(self.cfg.coin)
        if spot is None:
            return {}
        rate = spot * interval_ms / hour_ms
        return {candle.ts: rate for candle in candles}

    def _fresh(self, candle: Candle, now_ms: int) -> bool:
        return now_ms - candle.ts <= 2 * INTERVAL_MS[self.cfg.interval]

    def _spread_ok(self) -> bool:
        try:
            spread = self.info.spread_bps(self.cfg.coin)
        except ApiError:
            return False
        if spread > self.cfg.max_spread_bps:
            self.log(f"spread {spread:.1f}bps > {self.cfg.max_spread_bps}")
            return False
        return True

    def _beacon(self) -> None:
        """Tell an off-box watcher this process is still looping.

        The local heartbeat reads ``status.json`` on this machine, so it dies
        with the disk. A remote ``hlbot watch`` only sees this line, posted at
        most every five minutes on the existing alert webhook.
        """
        now = time.monotonic()
        last = getattr(self, "_beacon_mono", None)
        if last is not None and now - last < 300:
            return
        self._beacon_mono = now
        self.notify(
            f"hlbot-beacon {self.cfg.network}/{self.cfg.coin}/{self.cfg.mode} {int(time.time())}")

    def run(self, once: bool = False) -> None:
        self.reconcile_start()
        while not self.stopping:
            self._beacon()
            try:
                outcome = self.step()
                self.store.save(self.state)
                if outcome not in {"hold", "flat"}:
                    self.log(outcome)
            except (ApiError, BrokerError) as error:
                self.log(f"error: {error}")
                now = int(time.time() * 1000)
                self.write_status(self.guard.blocked(self.state, now, self.kill_file.exists()),
                                  None, str(error))
            if once:
                return
            time.sleep(self.cfg.poll_seconds)

    def shutdown(self) -> None:
        self.stopping = True
        if self.cfg.close_on_exit and self.state.position:
            now_ms = int(time.time() * 1000)
            try:
                fill = self.broker.close(now_ms, self._mark(), ExitReason.SHUTDOWN.value)
                self._after_close(fill.pnl, now_ms)
                self.log(f"closed on shutdown at {fill.price:.2f}")
            except Exception as error:
                self.log(f"shutdown close failed, position keeps its stop: {error}")

"""The live/paper loop: closed-candle decisions, exits first, one position max."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .api import ApiError, InfoClient
from .broker import BrokerError, LiveBroker, PaperBroker
from .config import Config
from .journal import TradeJournal
from .models import Candle, ExitReason, Fill, Position, Side
from .risk import Guard, size_position, utc_day
from .state import StateStore
from .strategy import EmaAtrStrategy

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
                 notify: Callable[[str], None] | None = None,
                 journal: TradeJournal | None = None) -> None:
        self.cfg = cfg
        self.info = info
        self.broker = broker
        self.store = store
        self.strategy = strategy
        self.guard = guard
        self.data_dir = Path(data_dir)
        self.log = log
        self.notify = notify or (lambda text: None)
        self.journal = journal or TradeJournal(self.data_dir / "journal.csv")
        self._alerted: str | None = None
        self._anchored_day: str | None = None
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

    def _marked_equity(self, mark: float | None) -> float:
        if isinstance(self.broker, PaperBroker) and mark is not None:
            return self.broker.equity(mark)
        return self.state.equity

    def _alert(self, blocked: str | None, mark: float | None = None) -> None:
        """Notify once per transition into a blocked state, not every poll."""
        if blocked == self._alerted:
            return
        self._alerted = blocked
        if blocked is None:
            return
        pos = self.state.position
        held = f"{pos.side.value} {pos.size}" if pos else "flat"
        marked = self._marked_equity(mark)
        self.notify(
            f"hlbot {self.cfg.network}/{self.cfg.coin} {self.cfg.mode}: {blocked} | "
            f"equity {self.state.equity:.2f} day_loss {self.guard.day_loss_pct(self.state, marked):.2f}% "
            f"position {held}")

    def write_status(self, blocked: str | None, mark: float | None, error: str | None = None) -> None:
        self._alert(blocked, mark)
        pos = self.state.position
        marked = self._marked_equity(mark)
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
            "day": self.state.day, "day_loss_pct": round(self.guard.day_loss_pct(self.state, marked), 2),
            "trades": self.state.trades, "wins": self.state.wins, "losses": self.state.losses,
            "error": error,
        }
        path = self.data_dir / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def _stamp_entry_guard(self, pos: Position, now_ms: int, mark: float | None) -> None:
        """Capture risk distance and guard context at entry for the journal."""
        if pos.stop:
            pos.risk_distance = abs(pos.entry - pos.stop)
        marked = self._marked_equity(mark)
        pos.guard_consec_losses = self.state.consecutive_losses
        pos.guard_day_loss_pct = self.guard.day_loss_pct(self.state, marked)
        pos.guard_cooldown_until = self.state.cooldown_until

    def _after_close(self, pnl: float, now_ms: int) -> None:
        close = self.state.last_close
        self.guard.record_close(self.state, pnl, now_ms)
        if close is not None:
            row = self.journal.append(
                close, coin=self.cfg.coin, mode=self.cfg.mode, equity_after=self.state.equity)
            self.state.last_close = None
            self.log(f"closed pnl={pnl:.2f} R={row['r_multiple']:.3f} "
                     f"funding={row['funding_paid']:.4f} equity={self.state.equity:.2f} "
                     f"consec_losses={self.state.consecutive_losses}")
        else:
            self.log(f"closed pnl={pnl:.2f} equity={self.state.equity:.2f} "
                     f"consec_losses={self.state.consecutive_losses}")
        self.store.save(self.state)

    def _closed(self, now_ms: int) -> list[Candle]:
        interval_ms = INTERVAL_MS[self.cfg.interval]
        start = now_ms - interval_ms * (self.strategy.warmup() + 5)
        candles = self.info.candles(self.cfg.coin, self.cfg.interval, start, now_ms)
        return [c for c in candles if c.ts + interval_ms <= now_ms]

    def _mark(self) -> float:
        try:
            return self.info.mid(self.cfg.coin)
        except ApiError:
            return self.state.position.entry if self.state.position else self.state.equity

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
            self.broker.stop_oid = self.broker.tp_oid = None
            found = self.broker.recover_triggers(self.state.position)
            if self.broker.stop_oid is not None and self.state.position.stop > 0:
                self.log(f"recovered exchange triggers ({found}) for adopted position")
            else:
                self.state.halted_reason = "adopted position has no verified exchange protective stop; inspect"
                self.log(f"HALT: {self.state.halted_reason}")
            self.log(f"adopted exchange position {ex_side.value} {ex_size} @ {ex['entryPx']}")
        elif local.side is not ex_side or abs(local.size - ex_size) > 10**-self.sz_decimals:
            self.state.halted_reason = (
                f"position mismatch: local {local.side.value} {local.size} vs exchange {ex_side.value} {ex_size}")
            self.log(f"HALT: {self.state.halted_reason}")
        else:
            self.broker.stop_oid = self.broker.tp_oid = None
            found = self.broker.recover_triggers(local)
            if self.broker.stop_oid is not None and local.stop > 0:
                self.log(f"recovered exchange triggers ({found}); exchange position matches state")
            else:
                self.state.halted_reason = "exchange position has no verified protective stop; inspect"
                self.log(f"HALT: {self.state.halted_reason}")
        self.store.save(self.state)

    def _anchor_guards(self, now_ms: int) -> None:
        """Re-seat the day guard and loss streak from the exchange record.

        A restart into a fresh state directory used to re-open the day's risk:
        the day baseline was the *current* equity, not the day's opening one.
        The same held at the first step after UTC midnight, where roll_day
        re-baselined at an equity that already included the day's losses. So
        the exchange's day is established here whenever the stored one differs.
        """
        baseline = self.broker.guard_baseline(now_ms)
        if not baseline:
            return
        self.state.day = utc_day(now_ms)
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
        self._anchored_day = self.state.day

    def _blocked(self, now_ms: int, manual: bool, mark: float | None = None) -> str | None:
        # Do not let Guard.blocked roll an unverified live day at current equity.
        if isinstance(self.broker, LiveBroker) and self._anchored_day != utc_day(now_ms):
            return ("manual-halt" if manual else self.state.halted_reason or "day-baseline-unavailable")
        return self.guard.blocked(self.state, now_ms, manual, self._marked_equity(mark))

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
             and f.get("dir") == ("Close Long" if pos.side is Side.LONG else "Close Short")),
            key=lambda f: int(f["time"]), reverse=True)
        pending = self.state.pending_close or {}
        known = {oid for oid in (pending.get("stop_oid", self.broker.stop_oid),
                                 pending.get("tp_oid", self.broker.tp_oid)) if oid is not None}
        if known:
            # A later manual trade on the same coin can be newer than this
            # position's exit. Prefer the known exchange trigger order IDs.
            known_ids = {str(oid) for oid in known}
            closed = [f for f in closed if str(f.get("oid")) in known_ids]
        elif closed and closed[0].get("oid") is not None:
            # Without a known trigger, never mix independent close orders.
            latest_oid = closed[0]["oid"]
            closed = [f for f in closed if f.get("oid") == latest_oid]
        got = pnl = fee = notional = 0.0
        for fill in closed:
            sz = float(fill.get("sz", 0) or 0)
            got += sz
            pnl += float(fill.get("closedPnl", 0) or 0)
            fee += abs(float(fill.get("fee", 0) or 0))
            notional += sz * float(fill.get("px", 0) or 0)
            if got >= pos.size - 1e-12:
                break
        if abs(got - pos.size) > 10**-self.sz_decimals / 2:
            return None
        return pnl - fee, got, (notional / got if notional else mark), fee

    def _cancel_orphan_triggers(self) -> None:
        orders = self.info.frontend_open_orders(self.broker.address)
        for order in orders:
            if (order.get("coin") != self.cfg.coin
                    or not order.get("isTrigger")
                    or not order.get("reduceOnly")):
                continue
            res = self.broker.exchange.cancel(self.cfg.coin, int(order["oid"]))
            if (not isinstance(res, dict)
                    or res.get("status") != "ok"
                    or res.get("response", {}).get("data", {}).get("statuses") != ["success"]):
                raise BrokerError(f"orphan trigger cancellation not confirmed: {res}")

    def _check_live_closed(self, now_ms: int, mark: float, prior_equity: float,
                           cleanup_triggers: bool = True) -> bool:
        if not isinstance(self.broker, LiveBroker) or not (self.state.position or self.state.pending_close):
            return False
        try:
            exchange_pos = self.broker.reconcile()
        except BrokerError as error:
            self.log(f"warn: reconcile failed: {error}")
            return False
        if exchange_pos is not None:
            if self.state.pending_close:
                self.state.halted_reason = "pending close conflicts with exchange position; inspect"
                self.store.save(self.state)
                return True
            return False
        if cleanup_triggers:
            try:
                self._cancel_orphan_triggers()
            except Exception as cleanup_error:
                self.state.halted_reason = f"orphan trigger cleanup uncertain: {cleanup_error}"
                self.log(f"HALT: {self.state.halted_reason}")
                self.store.save(self.state)
                return True
        # Only complete exchange fill records may update realized PnL.
        pos = self.state.position
        if pos is None:
            raw = dict(self.state.pending_close["position"])
            raw["side"] = Side(raw["side"])
            pos = Position(**raw)
        try:
            equity = self.broker.account_equity()
        except Exception:
            equity = self.state.equity
        # Prefer the exchange fill records: closedPnl and fee are exact and not
        # polluted by deposits or funding.
        try:
            recorded = self._closed_fill_totals(pos, mark)
        except Exception:
            recorded = None
        if recorded is not None:
            pnl, sz, px, fee = recorded
        else:
            # An equity delta includes funding/deposits and cannot substitute
            # for a complete set of exchange fills. Do not re-enter automatically.
            self.state.halted_reason = "exchange close fills missing or incomplete; inspect"
            if self.state.pending_close is None:
                self.state.pending_close = {
                    "position": asdict(pos), "stop_oid": self.broker.stop_oid,
                    "tp_oid": self.broker.tp_oid,
                }
            self.state.position = None
            self.state.equity = equity
            self.store.save(self.state)
            return True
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
        self.state.last_close = {
            "side": pos.side.value, "size": sz, "entry_ts": pos.opened_ts,
            "entry_px": pos.entry, "exit_ts": now_ms, "exit_px": px, "stop": pos.stop,
            "take_profit": pos.take_profit, "risk_distance": pos.risk_distance,
            "exit_reason": reason, "pnl": pnl, "entry_fee": pos.entry_fee,
            "exit_fee": fee, "funding_paid": pos.funding_paid,
            "guard_consec_losses": pos.guard_consec_losses,
            "guard_day_loss_pct": pos.guard_day_loss_pct,
            "guard_cooldown_until": pos.guard_cooldown_until,
        }
        self.state.position = None
        self.state.pending_close = None
        self.broker.stop_oid = self.broker.tp_oid = None
        self._after_close(pnl, now_ms)
        return True

    # -- one iteration ---------------------------------------------------
    def step(self, now_ms: int | None = None) -> str:
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        if isinstance(self.broker, LiveBroker) and self._anchored_day != utc_day(now_ms):
            # A fresh or rolled-over day must anchor its opening equity from
            # the exchange before the guard can permit an entry; roll_day
            # alone would re-baseline at the current (already-lost) equity.
            self._anchor_guards(now_ms)
        mark = self._mark()
        if not isinstance(self.broker, LiveBroker):
            self.guard.roll_day(self.state, now_ms, self._marked_equity(mark))
        manual = self.kill_file.exists()
        blocked = self._blocked(now_ms, manual, mark)

        if isinstance(self.broker, LiveBroker):
            prior_equity = self.state.equity
            try:
                self.state.equity = self.broker.account_equity()
            except Exception as error:
                self.write_status(blocked, mark, f"equity read: {error}")
                return "equity-error"
            blocked = self._blocked(now_ms, manual, mark)
            if self._check_live_closed(now_ms, mark, prior_equity):
                blocked = self._blocked(now_ms, manual, mark)
                self.write_status(blocked, mark)
                return "exchange-close"

        if self.state.equity <= 0 and not self.state.halted_reason:
            self.state.halted_reason = "equity-exhausted"

        interval_ms = INTERVAL_MS[self.cfg.interval]
        candles = self._closed(now_ms)
        if not candles:
            self.write_status(blocked, mark, "no candles")
            return "no-candles"
        latest = candles[-1]
        previous_last = self.state.last_candle_ts
        is_new = latest.ts > previous_last
        # On a restart, replay every candle the bot did not see so a stop that
        # fired while it was down is not lost. Funding is charged once per bar.
        unseen = [c for c in candles if c.ts > previous_last]
        if is_new:
            self.state.last_candle_ts = latest.ts

        if self.state.position:
            # Paper: each unseen bar pays its own funding. After downtime a
            # single spot rate would rewrite history; prefer fundingHistory.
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
                    self.write_status(self._blocked(now_ms, manual, mark), mark)
                    return f"exit:{fill.reason}"
            if is_new and self.state.position and not self.state.halted_reason:
                # Live stops are exchange-side, so an opposite cross is the one
                # exit this loop must perform itself.
                signal = self.strategy.evaluate(candles)
                if signal.side is not None and signal.side is not self.state.position.side:
                    fill = self.broker.close(latest.ts, latest.close, ExitReason.SIGNAL.value)
                    self._after_close(fill.pnl, latest.ts)
                    self.write_status(self._blocked(now_ms, manual, mark), mark)
                    return f"exit:{fill.reason}"
        elif is_new:
            signal = self.strategy.evaluate(candles)
            if signal.side and not blocked and self._fresh(latest, now_ms) and self._spread_ok():
                sizing = size_position(self.cfg, self.state.equity, signal.side, mark,
                                       signal.atr, self.sz_decimals)
                if sizing:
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
                    self._stamp_entry_guard(pos, latest.ts, mark)
                    # A shutdown between the fill and here leaves a detached
                    # position: resting triggers for it would outlive it.
                    if isinstance(self.broker, LiveBroker) and self.state.position is pos:
                        try:
                            self.broker.place_triggers(pos)
                        except Exception as error:
                            # A trigger can fill immediately, or the order
                            # response can be lost. Do not send a second close
                            # until the exchange confirms what remains.
                            try:
                                exchange_pos = self.broker.reconcile()
                            except Exception as lookup_error:
                                self.state.halted_reason = f"trigger placement uncertain: {lookup_error}"
                                self.store.save(self.state)
                                raise BrokerError(self.state.halted_reason) from error
                            if exchange_pos is None:
                                try:
                                    self._cancel_orphan_triggers()
                                except Exception as cleanup_error:
                                    self.state.halted_reason = f"trigger cleanup uncertain: {cleanup_error}"
                                    self.store.save(self.state)
                                    raise BrokerError(self.state.halted_reason) from error
                                if self._check_live_closed(now_ms, mark, self.state.equity,
                                                           cleanup_triggers=False):
                                    self.write_status(self._blocked(now_ms, manual), mark)
                                    return "exchange-close"
                                self.state.halted_reason = "trigger placement uncertain: exchange state unreadable"
                                self.store.save(self.state)
                                raise BrokerError(self.state.halted_reason) from error
                            ex = exchange_pos["position"]
                            if ((float(ex["szi"]) > 0) != (pos.side is Side.LONG)
                                    or abs(abs(float(ex["szi"])) - pos.size) > 10**-self.sz_decimals):
                                self.state.halted_reason = "trigger placement uncertain: position changed"
                                self.store.save(self.state)
                                raise BrokerError(self.state.halted_reason) from error
                            try:
                                orders = self.info.frontend_open_orders(self.broker.address)
                            except Exception as lookup_error:
                                self.state.halted_reason = f"trigger orders uncertain: {lookup_error}"
                                self.store.save(self.state)
                                raise BrokerError(self.state.halted_reason) from error
                            triggers = [o for o in orders if o.get("coin") == self.cfg.coin
                                        and o.get("isTrigger") and o.get("reduceOnly")]
                            if len(triggers) > 2 or any(o.get("oid") is None for o in triggers):
                                self.state.halted_reason = "trigger orders uncertain: inspect resting orders"
                                self.store.save(self.state)
                                raise BrokerError(self.state.halted_reason) from error
                            self.broker.recover_triggers(pos, triggers)
                            # A rejected stop with the original position still
                            # open is unprotected; flatten before propagating.
                            closed = self.broker.close(latest.ts, fill.price, ExitReason.GUARD.value)
                            self._after_close(closed.pnl, latest.ts)
                            raise
                    self.log(f"opened {signal.side.value} {fill.size} @ {fill.price:.2f} "
                             f"stop={pos.stop:.2f} tp={pos.take_profit} "
                             f"atr={signal.atr:.5f} candles={len(candles)} "
                             f"span={candles[0].ts}-{latest.ts}")
                    self.store.save(self.state)
                    self.write_status(None, mark)
                    return f"open:{signal.side.value}"
            self.write_status(blocked, mark)
            return "flat"
        self.write_status(self._blocked(now_ms, manual, mark), mark)
        return "hold"

    def _paper_funding_rates(self, candles: list[Candle], interval_ms: int) -> dict[int, float]:
        """Per-bar funding for paper replay; fall back to spot if history fails."""
        from .history import bar_funding, hour_bucket

        scale = interval_ms / 3_600_000
        out: dict[int, float] = {}
        try:
            start = candles[0].ts - 3_600_000
            end = candles[-1].ts + interval_ms
            rows = self.info.funding_history(self.cfg.coin, start, end)
            hourly = {hour_bucket(ts): rate for ts, rate in rows}
            if hourly:
                for candle in candles:
                    out[candle.ts] = bar_funding(hourly, candle.ts, self.cfg.interval)
                return out
        except Exception:
            pass
        spot = self.info.funding(self.cfg.coin)
        if spot is None:
            return out
        rate = spot * scale
        return {c.ts: rate for c in candles}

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

    def run(self, once: bool = False) -> bool:
        ok = True
        try:
            self.reconcile_start()
            while not self.stopping:
                try:
                    outcome = self.step()
                    self.store.save(self.state)
                    if outcome not in {"hold", "flat"}:
                        self.log(outcome)
                    ok = outcome not in {"equity-error", "no-candles"}
                except (ApiError, BrokerError) as error:
                    ok = False
                    self.log(f"error: {error}")
                    now = int(time.time() * 1000)
                    self.write_status(self._blocked(now, self.kill_file.exists()),
                                      None, str(error))
                    self.store.save(self.state)
                if once:
                    return ok
                if not self.stopping:
                    time.sleep(self.cfg.poll_seconds)
        finally:
            if self.stopping:
                self.shutdown()
        return ok

    def shutdown(self) -> None:
        self.stopping = True
        if self.cfg.close_on_exit and self.state.position:
            if self.state.halted_reason:
                self.log(f"shutdown close skipped: halted ({self.state.halted_reason})")
                return
            now_ms = int(time.time() * 1000)
            try:
                fill = self.broker.close(now_ms, self._mark(), ExitReason.SHUTDOWN.value)
                self._after_close(fill.pnl, now_ms)
                self.log(f"closed on shutdown at {fill.price:.2f}")
            except Exception as error:
                self.log(f"shutdown close failed, position keeps its stop: {error}")

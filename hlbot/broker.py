"""Execution backends: a deterministic paper book and the signed live exchange."""

from __future__ import annotations

import math
from typing import Any

from .api import InfoClient
from .config import Config
from .models import AccountState, Candle, ExitReason, Fill, Position, Side
from .risk import round_price, round_size


class BrokerError(RuntimeError):
    pass


# Ledger delta types that change clearinghouse USDC without trading PnL.
_LEDGER_INFLOW = {
    "deposit", "receive", "accountClassTransfer", "internalTransfer",
    "spotTransfer", "send", "withdraw", "liquidation",
}


def ledger_usdc_delta(delta: dict[str, Any], address: str) -> float:
    """Signed USDC impact on this user's account from one non-funding ledger row.

    Positive = capital in (raises the day-open baseline so deposits cannot
    erase a trading drawdown). Best-effort: unknown shapes contribute 0.
    """
    kind = str(delta.get("type") or "")
    try:
        usdc = float(delta.get("usdcValue") or delta.get("amount") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if usdc == 0.0:
        return 0.0
    addr = address.lower()
    dest = str(delta.get("destination") or "").lower()
    user = str(delta.get("user") or "").lower()
    if kind in {"deposit", "receive"}:
        return abs(usdc)
    if kind in {"withdraw"}:
        return -abs(usdc)
    if kind in {"send"}:
        # send: user is sender; destination is recipient
        if user == addr:
            return -abs(usdc)
        if dest == addr:
            return abs(usdc)
        return 0.0
    if kind in {"spotTransfer", "internalTransfer", "accountClassTransfer"}:
        # Destination receives; user/source sends. Spot→perp into this address
        # increases clearinghouse accountValue; the reverse decreases it.
        token = str(delta.get("token") or delta.get("feeToken") or "USDC").upper()
        if token not in {"USDC", "USDC0", ""} and "usdcValue" not in delta:
            return 0.0
        if dest == addr:
            return abs(usdc)
        if user == addr:
            return -abs(usdc)
        return 0.0
    if kind in _LEDGER_INFLOW:
        return 0.0
    return 0.0


def _trigger_size(order: dict[str, Any]) -> float | None:
    for key in ("sz", "origSz", "size"):
        if key in order and order[key] is not None:
            try:
                return float(order[key])
            except (TypeError, ValueError):
                return None
    return None


def _trigger_closes_long(order: dict[str, Any]) -> bool | None:
    """True if the order sells (closes a long). None if side cannot be read."""
    if "isBuy" in order:
        return not bool(order["isBuy"])
    if "b" in order:
        return not bool(order["b"])
    side = str(order.get("side") or "").lower()
    if side in {"a", "ask", "sell", "short"}:
        return True
    if side in {"b", "bid", "buy", "long"}:
        return False
    return None


def _apply_slippage(price: float, side: Side, bps: float, opening: bool) -> float:
    # Opening long or closing short pays up; opening short or closing long sells down.
    direction = side.sign if opening else -side.sign
    return price * (1 + direction * bps / 10_000)


class PaperBroker:
    """Fills at a reference price plus slippage; stops are checked intrabar, stop first."""

    def __init__(self, cfg: Config, sz_decimals: int, state: AccountState) -> None:
        self.cfg = cfg
        self.sz_decimals = sz_decimals
        self.state = state

    def open(self, side: Side, size: float, ts: int, ref_price: float) -> Fill:
        if self.state.position:
            raise BrokerError("paper position already open")
        px = _apply_slippage(ref_price, side, self.cfg.slippage_bps, opening=True)
        size = round_size(size, self.sz_decimals)
        if size <= 0:
            raise BrokerError("size rounds to zero")
        fee = px * size * self.cfg.taker_fee_bps / 10_000
        self.state.equity -= fee
        self.state.fees_paid += fee
        self.state.position = Position(side, size, px, 0.0, None, ts, fee)
        fill = Fill(ts, side, size, px, fee, "entry")
        self.state.fills.append(fill)
        return fill

    def close(self, ts: int, ref_price: float, reason: str) -> Fill:
        pos = self.state.position
        if not pos:
            raise BrokerError("no paper position to close")
        px = _apply_slippage(ref_price, pos.side, self.cfg.slippage_bps, opening=False)
        fee = px * pos.size * self.cfg.taker_fee_bps / 10_000
        pnl = (px - pos.entry) * pos.size * pos.side.sign
        self.state.equity += pnl - fee
        self.state.realized_pnl += pnl - fee
        self.state.fees_paid += fee
        self.state.trades += 1
        fill = Fill(ts, pos.side, pos.size, px, fee, reason, pnl - fee)
        self.state.fills.append(fill)
        self.state.last_close = {
            "side": pos.side.value, "size": pos.size, "entry_ts": pos.opened_ts,
            "entry_px": pos.entry, "exit_ts": ts, "exit_px": px, "stop": pos.stop,
            "take_profit": pos.take_profit, "risk_distance": pos.risk_distance,
            "exit_reason": reason, "pnl": pnl - fee, "entry_fee": pos.entry_fee,
            "exit_fee": fee, "funding_paid": pos.funding_paid,
            "guard_consec_losses": pos.guard_consec_losses,
            "guard_day_loss_pct": pos.guard_day_loss_pct,
            "guard_cooldown_until": pos.guard_cooldown_until,
        }
        self.state.position = None
        return fill

    def check_candle(self, candle: Candle, funding_per_bar: float | None = None, *,
                     funding_hour: float | None = None) -> Fill | None:
        """Apply funding then stop/TP against this candle, stop first.

        ``funding_per_bar`` is the rate actually charged for this bar, not the
        hourly rate: the caller scales an hourly rate by the bar length.
        The legacy ``funding_hour`` keyword also applies its value directly.

        A bar that opens beyond a level fills there, not at the level: the
        exchange trigger becomes a market order the moment it is breached, and
        a gap is the price that order actually gets. Filling a gapped stop at
        the stop price was the backtest's main optimism. A bar opening already
        past the target fills at the open too (a resting limit is marketable),
        and that check comes first: the position is gone before the bar's low
        can matter.
        """
        if funding_hour is not None:
            if funding_per_bar is not None:
                raise TypeError("provide only one funding rate")
            funding_per_bar = funding_hour
        pos = self.state.position
        if funding_per_bar is not None and pos:
            paid = pos.notional * funding_per_bar * pos.side.sign
            self.state.equity -= paid
            pos.funding_paid += paid
        if not pos:
            return None
        tp = pos.take_profit
        if pos.side is Side.LONG:
            if tp is not None and candle.open >= tp:
                return self.close(candle.ts, candle.open, ExitReason.TAKE_PROFIT.value)
            if candle.open <= pos.stop:
                return self.close(candle.ts, candle.open, ExitReason.STOP.value)
            if candle.low <= pos.stop:
                return self.close(candle.ts, pos.stop, ExitReason.STOP.value)
            if tp is not None and candle.high >= tp:
                return self.close(candle.ts, tp, ExitReason.TAKE_PROFIT.value)
        else:
            if tp is not None and candle.open <= tp:
                return self.close(candle.ts, candle.open, ExitReason.TAKE_PROFIT.value)
            if candle.open >= pos.stop:
                return self.close(candle.ts, candle.open, ExitReason.STOP.value)
            if candle.high >= pos.stop:
                return self.close(candle.ts, pos.stop, ExitReason.STOP.value)
            if tp is not None and candle.low <= tp:
                return self.close(candle.ts, tp, ExitReason.TAKE_PROFIT.value)
        return None

    def mark(self) -> float:
        pos = self.state.position
        return pos.entry if pos else self.state.equity

    def equity(self, mark: float) -> float:
        pos = self.state.position
        return self.state.equity + (pos.unrealized(mark) if pos else 0.0)


class LiveBroker:
    """Signed SDK execution. Orders are market (IOC) plus reduce-only triggers."""

    def __init__(self, cfg: Config, info: InfoClient, wallet: Any, address: str,
                 sz_decimals: int) -> None:
        from hyperliquid.exchange import Exchange

        self.cfg = cfg
        self.info = info
        self.address = address
        self.sz_decimals = sz_decimals
        self.exchange = Exchange(wallet, base_url=cfg.base_url, account_address=address)
        self.state: AccountState | None = None
        self.stop_oid: int | None = None
        self.tp_oid: int | None = None
        self.unified = False
        try:
            self.unified = info.user_abstraction(address) == "unifiedAccount"
        except Exception:
            pass
        try:
            self.exchange.update_leverage(int(cfg.max_leverage), cfg.coin,
                                          is_cross=not cfg.use_isolated_margin)
        except Exception as error:  # leverage is not fatal; order will still be guarded
            print(f"warn: could not set leverage: {error}")

    def attach(self, state: AccountState) -> None:
        self.state = state

    def _positions(self) -> list[dict]:
        raw = self.info.user_state(self.address)
        return [p for p in raw.get("assetPositions", []) if float(p["position"]["szi"]) != 0]

    def reconcile(self) -> dict | None:
        """Return the exchange position for this coin, or None. Raise on other coins."""
        positions = self._positions()
        mine = [p for p in positions if p["position"]["coin"] == self.cfg.coin]
        if len(positions) > len(mine):
            others = [p["position"]["coin"] for p in positions if p["position"]["coin"] != self.cfg.coin]
            raise BrokerError(f"unexpected positions on other coins: {others}")
        return mine[0] if mine else None

    def account_equity(self) -> float:
        raw = self.info.user_state(self.address)
        if self.unified:
            # Unified collateral lives in spot; perp accountValue already
            # includes it, so add only unrealized PnL. Spot USDC is the truth.
            spot = self.info.spot_state(self.address)
            usdc = sum(float(b["total"]) for b in spot.get("balances", []) if b.get("coin") == "USDC")
            unrealized = sum(float(p["position"].get("unrealizedPnl", 0))
                             for p in raw.get("assetPositions", []))
            return usdc + unrealized
        return float(raw["marginSummary"]["accountValue"])

    def guard_baseline(self, now_ms: int) -> dict[str, Any] | None:
        """Exchange-side anchors for the day-loss and loss-streak guards.

        Local state alone cannot carry the guards across a restart into a fresh
        state directory: it understates the day's loss and forgets the streak.
        Take the day's opening equity from the portfolio history's last sample
        before UTC midnight (the hourly bucket reaches back a day, so it is
        always in it) and count the trailing run of losing closes, so a restart
        resumes where the account actually is.
        """
        try:
            history = self.info.portfolio(self.address) or []
        except Exception:
            return None
        midnight = now_ms - now_ms % 86_400_000
        day_open = None
        for label, bucket in history:
            if label != "day":
                continue
            values = bucket.get("accountValueHistory") or []
            if not values:
                continue
            before = [v for v in values if int(v[0]) <= midnight]
            after = [v for v in values if int(v[0]) > midnight]
            if before:
                # The last sample of yesterday. It ignores what the price did
                # between that hour and midnight, which errs towards blocking
                # early rather than late.
                day_open = float(max(before, key=lambda v: int(v[0]))[1])
            elif after:
                day_open = float(min(after, key=lambda v: int(v[0]))[1])
            else:  # a bucket entirely before midnight: back out the window PnL
                pnls = dict(bucket.get("pnlHistory") or [])
                day_open = float(values[-1][1]) - float(pnls.get(values[-1][0], 0) or 0)
        if day_open is None or day_open <= 0:
            return None
        # Transfers after the day-open sample must not rewrite trading PnL.
        try:
            ledger = self.info.user_non_funding_ledger_updates(self.address, midnight, now_ms)
            for row in ledger:
                ts = int(row.get("time") or 0)
                if ts <= midnight:
                    continue
                delta = row.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                day_open += ledger_usdc_delta(delta, self.address)
        except Exception:
            pass
        if day_open <= 0:
            return None
        losses, last_loss = 0, 0
        try:
            fills = self.info.user_fills(self.address) or []
        except Exception:
            fills = []
        for fill in sorted(fills, key=lambda f: int(f.get("time", 0)), reverse=True):
            direction = str(fill.get("dir", ""))
            if not (direction.startswith("Close") or ">" in direction):
                continue
            if float(fill.get("closedPnl", 0)) >= 0:
                break
            losses += 1
            if not last_loss:
                last_loss = int(fill.get("time", 0))
        return {"day_open": day_open, "trailing_losses": losses, "last_loss_ms": last_loss}

    def recover_triggers(self, pos: Position, orders: list[dict] | None = None) -> int:
        """Re-learn the resting exchange stop/TP after a restart.

        ``stop_oid``/``tp_oid`` live only in memory, so a restarted process that
        adopts or re-matches a position would otherwise market-close later and
        leave the exchange triggers resting. Match the position's own
        reduce-only trigger orders and classify by which side of entry they sit
        on. A stop is accepted only when size covers the position (within size
        decimals) and, when present, the closing side matches. Returns how many
        qualifying triggers were found (0 = position unprotected).
        """
        if orders is None:
            try:
                orders = self.info.frontend_open_orders(self.address)
            except Exception:
                return 0
        entry = pos.entry
        tol = 10 ** -self.sz_decimals
        found = 0
        self.stop_oid = self.tp_oid = None
        for order in orders:
            if order.get("coin") != self.cfg.coin or not order.get("isTrigger", True):
                continue
            if order.get("reduceOnly") is False:
                continue
            try:
                oid = int(order["oid"])
                px = float(order.get("triggerPx") or order.get("limitPx") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if px <= 0:
                continue
            closes_long = _trigger_closes_long(order)
            if closes_long is not None:
                # Long needs a sell trigger; short needs a buy trigger.
                if (pos.side is Side.LONG) != closes_long:
                    continue
            size = _trigger_size(order)
            if size is not None and size + tol < pos.size:
                # Partial protection is not a stop we can trust.
                continue
            # Long: stop sits below entry, TP above. Short: mirrored.
            below = px <= entry
            if below == (pos.side is Side.LONG):
                pos.stop = px
                self.stop_oid = oid
            else:
                pos.take_profit = px
                self.tp_oid = oid
            found += 1
        return found

    def place_triggers(self, pos: Position) -> None:
        """Rest the protective stop (and optional target) for ``pos``.

        A refused stop is fatal on purpose: the engine flattens instead of
        leaving the entry naked. A refused target only warns — the stop still
        protects, so the target is dropped from state rather than chased.
        """
        close_buy = pos.side is Side.SHORT
        stop_px = round_price(pos.stop, self.sz_decimals)
        self._check_sides(pos, stop_px)
        res = self.exchange.order(self.cfg.coin, close_buy, pos.size, stop_px,
                                  {"trigger": {"triggerPx": stop_px, "isMarket": True, "tpsl": "sl"}},
                                  reduce_only=True)
        if any("filled" in status for status in self._statuses(res)):
            raise BrokerError(f"stop trigger filled on placement: {res}")
        self.stop_oid = self._oid(res)
        if self.stop_oid is None:
            raise BrokerError(f"stop trigger not accepted: {res}")
        if pos.take_profit is not None:
            tp_px = round_price(pos.take_profit, self.sz_decimals)
            res = self.exchange.order(self.cfg.coin, close_buy, pos.size, tp_px,
                                      {"trigger": {"triggerPx": tp_px, "isMarket": True, "tpsl": "tp"}},
                                      reduce_only=True)
            self.tp_oid = self._oid(res)
            if self.tp_oid is None:
                if any("filled" in status for status in self._statuses(res)):
                    raise BrokerError(f"take-profit trigger filled on placement: {res}")
                print(f"warn: take-profit trigger not accepted, stop only: {res}")
                pos.take_profit = None

    @staticmethod
    def _check_sides(pos: Position, stop_px: float) -> None:
        """A trigger on the wrong side of the entry fires at once; say so.

        Not raised: the position is still protected, and the exchange takes the
        stop either way. But a stop above a long (or below a short) means the
        stop distance it was sized from disagrees with the price it was placed
        at, which is worth seeing in the log (happened live: a 37x ATR stop).
        """
        wrong_stop = stop_px > pos.entry if pos.side is Side.LONG else stop_px < pos.entry
        if wrong_stop:
            print(f"warn: {pos.side.value} stop {stop_px} is on the wrong side of entry "
                  f"{pos.entry}; it will trigger immediately")
        tp = pos.take_profit
        if tp is not None:
            wrong_tp = tp < pos.entry if pos.side is Side.LONG else tp > pos.entry
            if wrong_tp:
                print(f"warn: {pos.side.value} take-profit {tp} is on the wrong side of entry {pos.entry}")

    @staticmethod
    def _statuses(res: dict) -> list[dict]:
        if res.get("status") != "ok":
            raise BrokerError(f"order rejected: {res}")
        data = res.get("response", {}).get("data", {})
        return data.get("statuses") or []

    def _oid(self, res: dict) -> int | None:
        for status in self._statuses(res):
            if "resting" in status:
                return int(status["resting"]["oid"])
        return None

    def _open_once(self, side: Side, size: float, ref_price: float) -> dict:
        try:
            return self.exchange.market_open(self.cfg.coin, side is Side.LONG, size, ref_price,
                                             slippage=max(0.005, self.cfg.slippage_bps / 10_000))
        except Exception as error:
            # A lost response might still have opened a position. Never retry
            # on the next signal until a human checks the exchange and state.
            if self.state is not None:
                self.state.halted_reason = f"entry outcome uncertain: {error}"
            raise BrokerError(f"entry outcome uncertain: {error}") from error

    def _materialize(self, side: Side, size: float, ref_price: float) -> None:
        """Rest and cancel a far limit so collateral is held for perp once.

        A fresh process's first aggressive order can be rejected with "User or
        API Wallet ... does not exist"; after a resting limit has held
        collateral, the identical call succeeds (observed live; cause not
        confirmed). The sequence is verified and fails closed: if the limit
        fills on arrival, or cannot be cancelled, no retry is attempted
        because a second entry would silently double the position.
        """
        far = ref_price * (0.95 if side is Side.LONG else 1.05)
        try:
            res = self.exchange.order(self.cfg.coin, side is Side.LONG, size,
                                      round_price(far, self.sz_decimals), {"limit": {"tif": "Gtc"}})
        except Exception as error:
            if self.state is not None:
                self.state.halted_reason = f"materializing order uncertain: {error}"
            raise BrokerError(f"materializing order uncertain: {error}") from error
        statuses = self._statuses(res)
        if any("filled" in status for status in statuses):
            raise BrokerError(f"materializing order filled before the retry: {statuses}")
        resting = next((status["resting"] for status in statuses if "resting" in status), None)
        if resting is None:
            raise BrokerError(f"materializing order not resting: {statuses}")
        oid = int(resting["oid"])
        try:
            cancel = self.exchange.cancel(self.cfg.coin, oid)
        except Exception as error:
            if self.state is not None:
                self.state.halted_reason = f"materializing order {oid} cancellation uncertain: {error}"
            raise BrokerError(f"could not cancel materializing order {oid}: {error}") from error
        cancelled = cancel.get("response", {}).get("data", {}).get("statuses") or []
        if "success" not in cancelled:
            if self.state is not None:
                self.state.halted_reason = f"materializing order {oid} cancellation uncertain"
            still_open = {int(order["oid"]) for order in self.info.frontend_open_orders(self.address)}
            detail = "still resting" if oid in still_open else "gone, likely filled"
            raise BrokerError(f"materializing order {oid} not cancelled ({detail}): {cancel}")

    def open(self, side: Side, size: float, ts: int, ref_price: float) -> Fill:
        size = round_size(size, self.sz_decimals)
        res = self._open_once(side, size, ref_price)
        try:
            statuses = self._statuses(res)
        except BrokerError as error:
            if "does not exist" not in str(error):
                raise
            self._materialize(side, size, ref_price)
            statuses = self._statuses(self._open_once(side, size, ref_price))
        filled = next((s["filled"] for s in statuses if "filled" in s), None)
        if not filled:
            raise BrokerError(f"entry not filled: {statuses}")
        px = float(filled["avgPx"])
        got = float(filled["totalSz"])
        fee = px * got * self.cfg.taker_fee_bps / 10_000
        pos = Position(side, got, px, 0.0, None, ts, fee)
        if self.state:
            self.state.equity -= fee
            self.state.fees_paid += fee
            self.state.position = pos
            self.state.fills.append(Fill(ts, side, got, px, fee, "entry"))
        return Fill(ts, side, got, px, fee, "entry")

    def close(self, ts: int, ref_price: float, reason: str) -> Fill:
        if self.state is None or self.state.position is None:
            raise BrokerError("no live position to close")
        # Cancel TP first so the protective stop stays in place until the
        # market close is imminent. Never close against an unconfirmed cancel:
        # a resting trigger could otherwise affect the next position.
        for label, attr in (("take-profit", "tp_oid"), ("stop", "stop_oid")):
            oid = getattr(self, attr)
            if not oid:
                continue
            try:
                response = self.exchange.cancel(self.cfg.coin, oid)
                statuses = response.get("response", {}).get("data", {}).get("statuses")
                if response.get("status") != "ok" or statuses != ["success"]:
                    raise BrokerError(f"cancel response: {response}")
            except Exception as error:
                try:
                    orders = self.info.frontend_open_orders(self.address)
                    resting = any(order.get("coin") == self.cfg.coin and
                                  str(order.get("oid")) == str(oid) for order in orders)
                    detail = "still resting" if resting else "not in open orders; inspect position"
                except Exception as lookup_error:
                    detail = f"order lookup failed: {lookup_error}; inspect position"
                raise BrokerError(
                    f"{label} trigger {oid} cancellation not confirmed ({detail}): {error}"
                ) from error
            setattr(self, attr, None)
        pos = self.state.position
        try:
            res = self.exchange.market_close(self.cfg.coin, pos.size)
            statuses = self._statuses(res)
            filled = next((s["filled"] for s in statuses if "filled" in s), None)
            if not filled:
                raise BrokerError(f"close not filled: {statuses}")
        except Exception as error:
            # A transport error does not prove whether the close filled. A
            # rejected response does, so only reconcile ambiguous outcomes.
            if not isinstance(error, BrokerError):
                try:
                    exchange_pos = self.reconcile()
                except Exception as lookup_error:
                    self.state.halted_reason = f"close outcome uncertain: {lookup_error}"
                    raise BrokerError(self.state.halted_reason) from error
                if exchange_pos is None:
                    self.state.halted_reason = "close outcome uncertain: exchange is flat; reconcile fills"
                    raise BrokerError(self.state.halted_reason) from error
                ex = exchange_pos["position"]
                if ((float(ex["szi"]) > 0) != (pos.side is Side.LONG)
                        or abs(abs(float(ex["szi"])) - pos.size) > 10**-self.sz_decimals):
                    self.state.halted_reason = "close outcome uncertain: position changed"
                    raise BrokerError(self.state.halted_reason) from error
            # The exchange confirms the original position remains open.
            try:
                self.place_triggers(pos)
            except Exception as protection_error:
                raise BrokerError(
                    f"close failed ({error}); could not restore triggers: {protection_error}"
                ) from error
            raise
        px = float(filled["avgPx"])
        got = float(filled["totalSz"])
        fee = px * got * self.cfg.taker_fee_bps / 10_000
        pnl = (px - pos.entry) * got * pos.side.sign
        if self.state:
            self.state.equity += pnl - fee
            self.state.realized_pnl += pnl - fee
            self.state.fees_paid += fee
            self.state.fills.append(Fill(ts, pos.side, got, px, fee, reason, pnl - fee))
            remaining = round_size(pos.size - got, self.sz_decimals)
            if remaining > 0:
                pos.size = remaining
                self.stop_oid = self.tp_oid = None
                self.place_triggers(pos)
            else:
                self.state.trades += 1
                # Live funding hits exchange equity; paper tracks it on the position.
                self.state.last_close = {
                    "side": pos.side.value, "size": got, "entry_ts": pos.opened_ts,
                    "entry_px": pos.entry, "exit_ts": ts, "exit_px": px, "stop": pos.stop,
                    "take_profit": pos.take_profit, "risk_distance": pos.risk_distance,
                    "exit_reason": reason, "pnl": pnl - fee, "entry_fee": pos.entry_fee,
                    "exit_fee": fee, "funding_paid": pos.funding_paid,
                    "guard_consec_losses": pos.guard_consec_losses,
                    "guard_day_loss_pct": pos.guard_day_loss_pct,
                    "guard_cooldown_until": pos.guard_cooldown_until,
                }
                self.state.position = None
                self.stop_oid = self.tp_oid = None
        return Fill(ts, pos.side, got, px, fee, reason, pnl - fee)

    def check_candle(self, candle: Candle, funding_per_bar: float | None = None, *,
                     funding_hour: float | None = None) -> Fill | None:
        """Local detection only: the exchange owns the actual trigger."""
        return None

    def equity(self, mark: float) -> float:
        return self.account_equity()


def size_is_valid(size: float) -> bool:
    return math.isfinite(size) and size > 0

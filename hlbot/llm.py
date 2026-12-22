"""LLM-driven signal generation for the guarded engine.

The model is a proposer, never an executor. On each closed candle it sees the
recent market summary only (no held-position context), and must answer with
strict JSON:
``{"side": "long"|"short"|"none", "confidence": 0..1, "thesis": "..."}``.
Confidence is the model's estimated probability that price hits the configured
take-profit before the stop. Anything unparseable, low-confidence, or timed out
is a no-trade, because a silent failure must never become an accidental
position. Sizing, stops, enter/hold/reverse/exit interpretation, and the
day/cooldown guards remain the engine and risk module's job; this file only
proposes a side.

Requests are cached per candle timestamp so a poll loop cannot double-spend
tokens, and so a position change cannot re-bill the same bar. A failure that
can only be fixed by restarting the process (a stale certifi CA path from a
moved checkout) is raised as ``LlmUnavailable`` instead of degrading to a
silent no-trade, so the supervisor restarts the bot rather than trading blind.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .indicators import atr, ema, htf_trend
from .models import Candle, Side, Signal
from .risk import utc_day

MARTLLM_BASE_URL = "https://api.martllm.com/v1"

SYSTEM_PROMPT = (
    "You are the signal generator of a disciplined perpetual-futures trading bot. "
    "You do not place orders; you only propose a side for the next decision. "
    "Respond with strict JSON only, no prose, in the shape "
    '{"side": "long"|"short"|"none", "confidence": <float 0..1>, "thesis": "<one sentence>"}. '
    "Assess the evidence objectively and choose long, short, or none. "
    "confidence is your estimated probability that price hits the take-profit "
    "target before the stop if that side were entered now. "
    "Use any recent trade history as evidence: favor setups that worked and "
    "avoid repeating ones that lost, but treat a small sample as weak evidence."
)


class LlmError(RuntimeError):
    pass


class LlmUnavailable(LlmError):
    """A failure no retry inside this process can fix.

    A stale certifi CA path (the checkout moved under the running process)
    fails identically on every attempt until a fresh import. Trading while
    every call is blind is worse than stopping: the engine lets this escape
    so the supervisor (launchd KeepAlive) restarts the process and exits
    non-zero.
    """


def venice_host(base_url: str) -> bool:
    """True when the endpoint is Venice and needs its extra request fields."""
    return (urlparse(base_url).hostname or "").lower() == "api.venice.ai"


class LlmClient:
    """Minimal OpenAI-compatible chat client. Swappable in tests."""

    def __init__(self, base_url: str, model: str, api_key: str,
                 temperature: float = 0.2, timeout_s: float = 30.0,
                 json_mode: bool = True, retries: int = 2,
                 retry_backoff_s: float = 1.0,
                 retry_max_backoff_s: float = 8.0,
                 extra_body: dict[str, Any] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.json_mode = json_mode
        # Retry only failures that are safe to repeat: a connection error
        # before any response, or HTTP 429/5xx. Timeouts are not retried,
        # because the request may already have been billed. A missing certifi
        # bundle is not retried either. certifi's CA path is fixed when this
        # process imports it (`where()` then caches that path), so the same
        # missing file fails every attempt. Only a process restart resolves
        # a checkout that moved underneath a running process.
        self.retries = max(0, retries)
        self.retry_backoff_s = retry_backoff_s
        self.retry_max_backoff_s = retry_max_backoff_s
        # Model-specific request fields (e.g. {"reasoning": {"enabled": False}}).
        # Merged under the core body so a stray messages key cannot replace
        # the prompt. Reasoning traces are billed as output tokens and were
        # ~75% of the cost of the configured model.
        self.extra_body = dict(extra_body or {})
        # Token usage of the most recent call so the strategy can bill it.
        # {"prompt_tokens": int, "completion_tokens": int}, or None when the
        # endpoint never answered.
        self.last_usage: dict[str, int] | None = None

    def complete(self, user_prompt: str, system_prompt: str | None = None) -> str:
        import httpx
        self.last_usage = None
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            **({"response_format": {"type": "json_object"}} if self.json_mode else {}),
            "messages": [
                {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        if venice_host(self.base_url):
            # Venice injects its own system prompt and may browse or think.
            # Either one breaks the strict JSON side contract.
            body["venice_parameters"] = {
                "include_venice_system_prompt": False,
                "enable_web_search": "off",
                "disable_thinking": True,
                "strip_thinking_response": True,
            }
        # Core fields win. extra_body may add model-specific keys such as
        # reasoning; it must not replace model, messages, or temperature.
        body = {**self.extra_body, **body}
        last: Exception | None = None
        attempts = self.retries + 1
        for attempt in range(attempts):
            if attempt:
                delay = min(self.retry_backoff_s * (2 ** (attempt - 1)),
                            self.retry_max_backoff_s)
                time.sleep(delay)
            try:
                resp = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                    timeout=self.timeout_s,
                )
                resp.raise_for_status()
                data = resp.json()
                usage = data.get("usage") or {}
                try:
                    self.last_usage = {
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "completion_tokens": int(usage.get("completion_tokens") or 0),
                    }
                except (TypeError, ValueError):
                    self.last_usage = None
                return data["choices"][0]["message"]["content"]
            except httpx.TimeoutException as error:
                raise LlmError(
                    "llm request timed out (not retried; the call may already "
                    f"be billed): {error}") from error
            except httpx.HTTPStatusError as error:
                code = error.response.status_code
                if code == 429 or code >= 500:
                    last = error
                    continue
                raise LlmError(
                    f"llm request rejected {code} (not retried): {error}") from error
            except httpx.ConnectError as error:
                last = error
            except httpx.HTTPError as error:
                # Read/write/protocol errors: the request may already have
                # reached the server, so repeating it is not free.
                raise LlmError(
                    f"llm request failed (not retried): {error}") from error
            except FileNotFoundError as error:
                # ssl.create_default_context raises this when certifi's cached
                # CA path is gone. Another attempt in this process opens the
                # same path. Restart the process; do not retry, and do not
                # let the engine degrade to a blind no-trade loop.
                raise LlmUnavailable(
                    "llm request failed before a response (not retried). "
                    "certifi's CA path is fixed when this process imports it, "
                    "so a missing bundle fails the same way on every attempt; "
                    f"a restart is the only fix for a moved checkout: {error}"
                ) from error
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise LlmError(
                    f"llm response unusable (not retried): {error}") from error
        raise LlmError(
            f"llm request failed after {attempts} attempts: {last}") from last


def parse_decision(text: str) -> tuple[Side | None, float, str]:
    """Parse the model's answer; anything malformed degrades to no-trade."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise LlmError(f"no JSON object in reply: {text[:120]!r}")
    try:
        data: dict[str, Any] = json.loads(match.group(0))
    except json.JSONDecodeError as error:
        raise LlmError(f"reply is not valid JSON: {error}") from error
    side_raw = str(data.get("side", "none")).strip().lower()
    side = {"long": Side.LONG, "short": Side.SHORT}.get(side_raw)
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError) as error:
        raise LlmError(f"confidence is not a number: {data.get('confidence')!r}") from error
    thesis = str(data.get("thesis", "")).strip()[:200]
    if not 0.0 <= confidence <= 1.0:
        raise LlmError(f"confidence out of range: {confidence}")
    return side, confidence, thesis


def market_summary(candles: Sequence[Candle], atr_period: int = 14,
                   ema_fast: int = 5, ema_slow: int = 13) -> tuple[str, float]:
    """Compact OHLCV description plus the current ATR, for the prompt."""
    window = candles[-30:]
    lines = [f"{c.ts},{c.open:.6g},{c.high:.6g},{c.low:.6g},{c.close:.6g},{c.volume:.6g}"
             for c in window]
    atrs = atr(candles, atr_period)
    current_atr = next((a for a in reversed(atrs) if a is not None), 0.0)
    closes = [c.close for c in candles]
    fast = ema(closes, ema_fast)[-1]
    slow = ema(closes, ema_slow)[-1]
    summary = (
        f"Interval: {len(candles)} candles supplied (showing last {len(window)} as "
        f"ts,open,high,low,close,volume).\n" + "\n".join(lines) +
        f"\nEMA{ema_fast}={fast if fast is not None else 'n/a'} EMA{ema_slow}={slow if slow is not None else 'n/a'} "
        f"ATR{atr_period}={current_atr:.6g}"
    )
    return summary, current_atr


class LlmStrategy:
    """Same interface the engine expects: warmup() and evaluate(candles).

    Position-blind: the prompt never names a held side. The engine compares the
    proposed side to the live position to decide enter / hold / reverse / exit.
    """

    def __init__(self, cfg: Config, client: LlmClient,
                 position_side: Side | None = None) -> None:
        self.cfg = cfg
        self.client = client
        # Candle timestamp alone. A position change must not re-bill the bar.
        self._cache: dict[int, Signal] = {}
        # Engine still mirrors the held side here so short-disabled can allow
        # an opposite proposal to close a long without opening a short. It is
        # never written into the prompt.
        self.position_side = position_side
        # Closed round trips supplied by the engine before each decision; the
        # prompt shows the recent ones as trade feedback.
        self.trade_history: list[dict] = []
        # Optional BiasDesk; its fresh read is added to the prompt as context.
        self.bias_desk = None
        # The engine sets this so every decision (including holds and errors)
        # reaches the run log, not just entries.
        self.log = None
        # The engine points this at ``<data-dir>/llm_log.jsonl``; each real API
        # call appends one record (tokens, est cost, proposed side, raw
        # confidence) so a review can price the run and join confidence to
        # outcomes. Cached candle re-evaluations cost nothing and are not
        # logged twice.
        self.cost_path: Path | None = None
        # Optional disk cache of raw replies for offline replay. Lookups match
        # candle timestamp plus a hash of coin, interval, model and prompt, so
        # a different coin or prompt cannot reuse another run's reply.
        self.reply_cache_path: Path | None = None
        self.cost = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                     "est_usd": 0.0, "day": "", "day_est_usd": 0.0}

    def warmup(self) -> int:
        htf = self.cfg.paper_htf_multiple * (self.cfg.paper_htf_ema + 1)
        return max(32, self.cfg.atr_period + 1, self.cfg.ema_slow,
                   self.cfg.paper_swing_lookback + 1, htf)

    def spend_blocked(self, now_ms: int | None = None) -> bool:
        """True when today's (UTC) estimated LLM spend has hit the configured cap.

        Spend booked on an earlier UTC day does not count: a blocked strategy
        makes no call, so ``_log_call`` could never roll the day itself.
        """
        cap = self.cfg.llm_daily_spend_cap_usd
        if cap <= 0:
            return False
        day = utc_day(int(time.time() * 1000) if now_ms is None else int(now_ms))
        return self.cost["day"] == day and self.cost["day_est_usd"] >= cap

    def record_spend(self, ts_ms: int, est_usd: float) -> None:
        """Add auxiliary (e.g. bias desk) spend to today's UTC cap bucket.

        Leaves ``calls``, token counts, ``est_usd``, and ``llm_log.jsonl``
        untouched so trade review joins and entry-call metrics stay clean.
        """
        if est_usd <= 0:
            return
        day = utc_day(int(ts_ms))
        if self.cost["day"] and day < self.cost["day"]:
            return
        if self.cost["day"] != day:
            self.cost["day"] = day
            self.cost["day_est_usd"] = 0.0
        self.cost["day_est_usd"] += est_usd

    def _user_prompt(self, candles: Sequence[Candle]) -> str:
        summary, _ = market_summary(candles, self.cfg.atr_period,
                                    self.cfg.ema_fast, self.cfg.ema_slow)
        latest = candles[-1]
        lookback = self.cfg.paper_swing_lookback
        if lookback and len(candles) > lookback:
            prior = candles[-lookback - 1:-1]
            summary += (f"\nPrior {lookback}-bar high={max(c.high for c in prior):.6g} "
                        f"low={min(c.low for c in prior):.6g}")
        if self.cfg.paper_htf_multiple:
            htf = htf_trend(candles, self.cfg.paper_htf_multiple, self.cfg.paper_htf_ema)
            if htf is not None:
                close, line, change = htf
                direction = "up" if change > 0 else "down" if change < 0 else "flat"
                summary += (f"\nHigher-timeframe ({self.cfg.paper_htf_multiple}x bars) close={close:.6g} "
                            f"EMA{self.cfg.paper_htf_ema}={line:.6g} "
                            f"({'above' if close > line else 'below'}, slope {direction})")
        tp = self.cfg.take_profit_r
        stop = self.cfg.stop_atr
        history = self._history_section()
        bias = self.bias_desk.current(latest.ts) if self.bias_desk else None
        return (f"Coin: {self.cfg.coin} on {self.cfg.interval} candles.\n"
                f"Market data:\n{summary}\n\n"
                + (f"{bias.prompt_line(latest.ts)}\n\n" if bias else "")
                + (f"{history}\n\n" if history else "")
                + f"Configured stop distance: {stop} ATR; take-profit: {tp} R "
                f"(R = stop distance). Most recent close: {latest.close:.6g}.\n"
                f"Propose long, short, or none. confidence = P(hit TP before stop).")

    def _decision_lookup(self, trades: Sequence[dict]) -> dict[tuple[int, str], dict]:
        """Join closed trades to their entry proposals in llm_log.jsonl."""
        path = getattr(self, "cost_path", None)
        wanted = {(int(t["ts_open"]), t["side"]) for t in trades
                  if t.get("entry") is not None}
        if not path or not wanted:
            return {}
        out: dict[tuple[int, str], dict] = {}
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict) or rec.get("error"):
                continue
            key = (rec.get("candle_ts"), rec.get("side"))
            if key in wanted:
                out[key] = rec
        return out

    def _history_section(self) -> str:
        """Recent closed trades + side stats for the prompt; empty when disabled."""
        trades = list(getattr(self, "trade_history", []) or [])
        limit = self.cfg.llm_history_trades
        if not trades or limit <= 0:
            return ""
        shown = trades[-limit:]
        decisions = self._decision_lookup(shown)

        def stamp(ms: int) -> str:
            return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(int(ms) / 1000))

        lines = ["Recent closed trades (oldest first; net = USD after fees):"]
        for t in shown:
            entry = (f"{t['entry']:.6g}" if t.get("entry") is not None else "n/a")
            row = (f"- {stamp(t['ts_open'])} -> {stamp(t['ts_close'])} {t['side']} "
                   f"entry={entry} exit={t['exit']:.6g} reason={t['reason']} "
                   f"net={t['net']:+.2f} USD")
            rec = decisions.get((int(t.get("ts_open", 0)), t.get("side")))
            if rec:
                conf = rec.get("confidence")
                if isinstance(conf, (int, float)):
                    row += f" conf={float(conf):.2f}"
                thesis = str(rec.get("thesis") or "").replace("\n", " ").strip()[:160]
                if thesis:
                    row += f' thesis="{thesis}"'
            lines.append(row)

        def tally(rows: list[dict]) -> tuple[int, int, float]:
            wins = sum(1 for t in rows if t["net"] > 0)
            losses = sum(1 for t in rows if t["net"] < 0)
            return wins, losses, sum(t["net"] for t in rows)

        wins, losses, net = tally(trades)
        sides = []
        for side in ("long", "short"):
            w, l, n = tally([t for t in trades if t["side"] == side])
            sides.append(f"{side} {w}W/{l}L net {n:+.2f}")
        lines.append(
            f"Record so far ({len(trades)} closed): {wins}W/{losses}L net {net:+.2f} USD | "
            + "; ".join(sides) + ".")
        return "\n".join(lines)

    def evaluate(self, candles: Sequence[Candle]) -> Signal:
        """Return the signal for the most recent closed candle."""
        if len(candles) < self.warmup():
            return Signal(None, "warmup", 0.0)
        latest = candles[-1]
        key = latest.ts
        if key in self._cache:
            return self._cache[key]

        _, current_atr = market_summary(candles, self.cfg.atr_period,
                                        self.cfg.ema_fast, self.cfg.ema_slow)
        if self.spend_blocked(latest.ts):
            signal = Signal(None, "llm-spend-cap", current_atr)
            self._cache[key] = signal
            self._record(latest.ts, signal)
            return signal

        try:
            reply = self._complete(latest.ts, candles)
            side, confidence, thesis = parse_decision(reply)
            self._log_call(latest.ts, side.value if side else None, confidence, None, thesis)
        except LlmUnavailable as error:
            # Every call fails the same way until the process restarts. Do not
            # cache a fake no-trade and keep the loop alive: exit non-zero.
            self._log_call(latest.ts, None, None, f"{error}")
            raise
        except LlmError as error:
            self._log_call(latest.ts, None, None, f"{error}")
            signal = Signal(None, f"llm-error: {error}", current_atr)
            self._cache[key] = signal
            self._record(latest.ts, signal)
            return signal

        if side is Side.SHORT and not self.cfg.allow_short and self.position_side is not Side.LONG:
            # An opposite signal closes a long; it must not open a short.
            signal = Signal(None, "short-disabled", current_atr)
        elif side is None or confidence < self.cfg.llm_min_confidence:
            signal = Signal(None, f"llm-none ({confidence:.2f}): {thesis}", current_atr)
        else:
            signal = Signal(side, f"llm ({confidence:.2f}): {thesis}", current_atr)
        self._cache[key] = signal
        self._record(latest.ts, signal)
        return signal

    def _reply_cache_key(self, prompt: str) -> str:
        """Hash the inputs that make two cached replies interchangeable."""
        material = "\n".join((
            self.cfg.coin,
            self.cfg.interval,
            self.cfg.llm_model,
            prompt,
        ))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _complete(self, candle_ts: int, candles: Sequence[Candle]) -> str:
        """Return a model reply, preferring an on-disk replay cache when set."""
        prompt = self._user_prompt(candles)
        key = self._reply_cache_key(prompt)
        cached = self._read_reply_cache(candle_ts, key)
        if cached is not None:
            self.client.last_usage = {"prompt_tokens": 0, "completion_tokens": 0}
            return cached
        reply = self.client.complete(prompt)
        self._write_reply_cache(candle_ts, key, reply)
        return reply

    def _read_reply_cache(self, candle_ts: int, key: str) -> str | None:
        if not self.reply_cache_path or not self.reply_cache_path.is_file():
            return None
        try:
            with open(self.reply_cache_path, encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if (int(row.get("candle_ts", -1)) == candle_ts
                            and row.get("key") == key
                            and isinstance(row.get("reply"), str)):
                        return row["reply"]
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return None

    def _write_reply_cache(self, candle_ts: int, key: str, reply: str) -> None:
        if not self.reply_cache_path:
            return
        try:
            self.reply_cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.reply_cache_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "candle_ts": candle_ts, "key": key, "reply": reply,
                }) + "\n")
        except OSError as exc:
            if self.log:
                self.log(f"warn: llm reply cache write failed: {exc}")

    def _record(self, candle_ts: int, signal: Signal) -> None:
        """Log every decision, so silence and a broken model are distinguishable."""
        if self.log:
            self.log(f"llm decision candle={candle_ts} {signal.reason}")

    def _log_call(self, candle_ts: int, side: str | None, confidence: float | None,
                  error: str | None, thesis: str | None = None) -> None:
        """Price one API call: tokens, estimated cost, and the raw proposal.

        The proposal is recorded before the confidence floor or the
        short-disabled gate, so a review can compare what the model said
        against what the guards did with it. Failure to write the log must
        never stop trading.
        """
        usage = getattr(self.client, "last_usage", None) or {}
        try:
            pin = int(usage.get("prompt_tokens", 0) or 0)
            pout = int(usage.get("completion_tokens", 0) or 0)
        except (TypeError, ValueError):
            pin = pout = 0
        est = (pin * self.cfg.llm_price_in_usd_per_mtok
               + pout * self.cfg.llm_price_out_usd_per_mtok) / 1_000_000.0
        day = utc_day(candle_ts)
        if self.cost["day"] != day:
            self.cost["day"] = day
            self.cost["day_est_usd"] = 0.0
        self.cost["calls"] += 1
        self.cost["prompt_tokens"] += pin
        self.cost["completion_tokens"] += pout
        self.cost["est_usd"] += est
        self.cost["day_est_usd"] += est
        if not self.cost_path:
            return
        record = {"ts": int(time.time() * 1000), "candle_ts": candle_ts, "side": side,
                  "confidence": confidence, "thesis": thesis,
                  "in_tokens": pin, "out_tokens": pout,
                  "est_usd": round(est, 6), "error": error}
        try:
            with open(self.cost_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError as exc:  # a full disk must not stop trading
            if self.log:
                self.log(f"warn: llm cost log failed: {exc}")

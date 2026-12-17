"""LLM-driven signal generation for the guarded engine.

The model is a proposer, never an executor. On each closed candle it sees the
recent market summary and the account state, and must answer with strict JSON:
``{"side": "long"|"short"|"none", "confidence": 0..1, "thesis": "..."}``.
Anything unparseable, low-confidence, or timed out is a no-trade, because a
silent failure must never become an accidental position. Sizing, stops and the
day/cooldown guards remain the risk module's job; this file only decides the
side.

Requests are cached per candle so a poll loop cannot double-spend tokens.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .indicators import atr, ema
from .models import Candle, Side, Signal

MARTLLM_BASE_URL = "https://api.martllm.com/v1"

SYSTEM_PROMPT = (
    "You are the signal generator of a disciplined perpetual-futures trading bot. "
    "You do not place orders; you only propose a side for the next decision. "
    "Respond with strict JSON only, no prose, in the shape "
    '{"side": "long"|"short"|"none", "confidence": <float 0..1>, "thesis": "<one sentence>"}. '
    "Rules: trade only when the evidence supports an edge; 'none' is the correct "
    "answer most of the time; confidence below 0.6 means you are guessing. "
    "An existing stop-loss protects the position, so prefer conviction over speed."
)


class LlmError(RuntimeError):
    pass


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

    def complete(self, user_prompt: str) -> str:
        import httpx
        self.last_usage = None
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            **({"response_format": {"type": "json_object"}} if self.json_mode else {}),
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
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
                # same path. Restart the process; do not retry.
                raise LlmError(
                    "llm request failed before a response (not retried). "
                    "certifi's CA path is fixed when this process imports it, "
                    "so a missing bundle fails the same way on every attempt; "
                    f"only a process restart resolves a moved checkout: {error}"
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


def market_summary(candles: Sequence[Candle], atr_period: int = 14) -> tuple[str, float]:
    """Compact OHLCV description plus the current ATR, for the prompt."""
    window = candles[-30:]
    lines = [f"{c.ts},{c.open:.6g},{c.high:.6g},{c.low:.6g},{c.close:.6g},{c.volume:.6g}"
             for c in window]
    atrs = atr(candles, atr_period)
    current_atr = next((a for a in reversed(atrs) if a is not None), 0.0)
    closes = [c.close for c in candles]
    fast = ema(closes, 5)[-1]
    slow = ema(closes, 13)[-1]
    summary = (
        f"Interval: {len(candles)} candles supplied (showing last {len(window)} as "
        f"ts,open,high,low,close,volume).\n" + "\n".join(lines) +
        f"\nEMA5={fast if fast is not None else 'n/a'} EMA13={slow if slow is not None else 'n/a'} "
        f"ATR{atr_period}={current_atr:.6g}"
    )
    return summary, current_atr


class LlmStrategy:
    """Same interface the engine expects: warmup() and evaluate(candles)."""

    def __init__(self, cfg: Config, client: LlmClient,
                 position_side: Side | None = None) -> None:
        self.cfg = cfg
        self.client = client
        self._cache: dict[tuple[int, str], Signal] = {}
        self.position_side = position_side
        # The engine sets this so every decision (including holds and errors)
        # reaches the run log, not just entries.
        self.log = None
        # The engine points this at ``<data-dir>/llm_log.jsonl``; each real API
        # call appends one record (tokens, est cost, proposed side, raw
        # confidence) so a review can price the run and join confidence to
        # outcomes. Cached candle re-evaluations cost nothing and are not
        # logged twice.
        self.cost_path: Path | None = None
        self.cost = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "est_usd": 0.0}

    def warmup(self) -> int:
        return max(32, self.cfg.atr_period + 1)

    def _user_prompt(self, candles: Sequence[Candle]) -> str:
        summary, _ = market_summary(candles, self.cfg.atr_period)
        latest = candles[-1]
        pos = ("flat" if self.position_side is None
               else f"holding {self.position_side.value}")
        return (f"Coin: {self.cfg.coin} on {self.cfg.interval} candles.\n"
                f"Account state: {pos}, equity guard active, no new entries when "
                f"day loss limit or loss streak has tripped.\n"
                f"Market data:\n{summary}\n\n"
                f"Decide the side for the next decision. Most recent close: "
                f"{latest.close:.6g}.")

    def evaluate(self, candles: Sequence[Candle]) -> Signal:
        """Return the signal for the most recent closed candle."""
        if len(candles) < self.warmup():
            return Signal(None, "warmup", 0.0)
        latest = candles[-1]
        key = (latest.ts, self.position_side.value if self.position_side else "flat")
        if key in self._cache:
            return self._cache[key]

        _, current_atr = market_summary(candles, self.cfg.atr_period)
        try:
            reply = self.client.complete(self._user_prompt(candles))
            side, confidence, thesis = parse_decision(reply)
            self._log_call(latest.ts, side.value if side else None, confidence, None)
        except LlmError as error:
            self._log_call(latest.ts, None, None, f"{error}")
            signal = Signal(None, f"llm-error: {error}", current_atr)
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

    def _record(self, candle_ts: int, signal: Signal) -> None:
        """Log every decision, so silence and a broken model are distinguishable."""
        if self.log:
            self.log(f"llm decision candle={candle_ts} {signal.reason}")

    def _log_call(self, candle_ts: int, side: str | None, confidence: float | None,
                  error: str | None) -> None:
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
        self.cost["calls"] += 1
        self.cost["prompt_tokens"] += pin
        self.cost["completion_tokens"] += pout
        self.cost["est_usd"] += est
        if not self.cost_path:
            return
        record = {"ts": int(time.time() * 1000), "candle_ts": candle_ts, "side": side,
                  "confidence": confidence, "in_tokens": pin, "out_tokens": pout,
                  "est_usd": round(est, 6), "error": error}
        try:
            with open(self.cost_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError as exc:  # a full disk must not stop trading
            if self.log:
                self.log(f"warn: llm cost log failed: {exc}")

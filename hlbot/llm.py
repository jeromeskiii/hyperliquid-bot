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
from collections.abc import Sequence
from typing import Any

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


class LlmClient:
    """Minimal OpenAI-compatible chat client. Swappable in tests."""

    def __init__(self, base_url: str, model: str, api_key: str,
                 temperature: float = 0.2, timeout_s: float = 30.0,
                 json_mode: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.json_mode = json_mode

    def complete(self, user_prompt: str) -> str:
        import httpx
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "temperature": self.temperature,
                    **({"response_format": {"type": "json_object"}} if self.json_mode else {}),
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=self.timeout_s,
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as error:  # httpx errors, bad JSON, missing key
            raise LlmError(f"llm request failed: {error}") from error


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
        except LlmError as error:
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

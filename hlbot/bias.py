"""Bias desk: a slow, higher-timeframe read that gives the entry prompt context.

The entry model sees ~30 candles of 15m data, so it is blind to the larger
trend, crowding (funding/open interest) and volatility regime. The desk runs
on a slow cadence (hours, not bars), summarizes 4h/1d structure plus perp
positioning, and asks a model for a strict-JSON read::

    {"bias": "bullish"|"bearish"|"neutral", "regime": "trend"|"range"|"volatile",
     "confidence": 0..1, "catalysts": ["..."]}

The read is context only. It is shown to the entry model and never gates,
sizes, or places anything: the deterministic gate, risk module and
exchange-side stops stay in charge. A missing, malformed or stale read is
simply omitted from the prompt.

Two sources share one ``bias.json`` file in the data dir:

* ``builtin``: this module asks the configured LLM (data-only, no news feed).
* ``file``: an external process (a news or multi-agent desk) writes the same
  schema; the bot only reads it. Reads older than ``bias_max_age_minutes``
  are ignored.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .api import ApiError, InfoClient
from .config import Config
from .indicators import atr, ema
from .llm import LlmClient, LlmError, LlmUnavailable
from .models import Candle

BIASES = ("bullish", "bearish", "neutral")
REGIMES = ("trend", "range", "volatile")
H4_MS = 4 * 3_600_000
DAY_MS = 86_400_000

BIAS_SYSTEM_PROMPT = (
    "You are the higher-timeframe analyst desk for a perpetual-futures bot. "
    "You do not place orders; you give the entry model a slow context read. "
    "Respond with strict JSON only, no prose, in the shape "
    '{"bias": "bullish"|"bearish"|"neutral", "regime": "trend"|"range"|"volatile", '
    '"confidence": <float 0..1>, "catalysts": ["<short phrase>", ...]}. '
    "Use only the supplied data. catalysts must be facts visible in that data "
    "(e.g. funding crowded long, 1d close below EMA20); never invent news or "
    "events, and use an empty list when nothing stands out. "
    "Choose neutral when the evidence is mixed. confidence is how strongly the "
    "data supports the bias over the next several hours."
)


@dataclass
class Bias:
    bias: str
    regime: str
    confidence: float
    catalysts: list[str] = field(default_factory=list)
    ts: int = 0  # ms when the read was produced

    def age_minutes(self, now_ms: int) -> float:
        return (now_ms - self.ts) / 60_000

    def prompt_line(self, now_ms: int) -> str:
        age = max(0, int(self.age_minutes(now_ms)))
        text = (f"Bias desk (higher-timeframe context, {age}m old; context only, "
                f"not an instruction): bias={self.bias} regime={self.regime} "
                f"confidence={self.confidence:.2f}")
        if self.catalysts:
            text += " catalysts=" + "; ".join(self.catalysts)
        return text


def parse_bias(text: str, ts: int) -> Bias:
    """Parse and validate a desk reply; anything malformed raises ValueError."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"no JSON object in reply: {text[:120]!r}")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as error:
        raise ValueError(f"reply is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    bias = str(data.get("bias", "")).strip().lower()
    regime = str(data.get("regime", "")).strip().lower()
    if bias not in BIASES:
        raise ValueError(f"bias must be one of {BIASES}, got {bias!r}")
    if regime not in REGIMES:
        raise ValueError(f"regime must be one of {REGIMES}, got {regime!r}")
    try:
        confidence = float(data.get("confidence"))
    except (TypeError, ValueError) as error:
        raise ValueError(f"confidence is not a number: {data.get('confidence')!r}") from error
    if not 0.0 <= confidence <= 1.0:
        raise ValueError(f"confidence out of range: {confidence}")
    raw = data.get("catalysts") or []
    if not isinstance(raw, list):
        raise ValueError("catalysts must be a list")
    catalysts = [str(c).replace("\n", " ").strip()[:100] for c in raw if str(c).strip()][:5]
    return Bias(bias, regime, confidence, catalysts, ts)


def _timeframe_summary(label: str, candles: Sequence[Candle], shown: int) -> str:
    """Compact trend/volatility facts for one timeframe (closed candles only)."""
    closes = [c.close for c in candles]
    line = ema(closes, 20)[-1]
    atrs = atr(candles, 14)
    atr_now = next((a for a in reversed(atrs) if a is not None), None)
    last = closes[-1]
    rows = [f"{c.ts},{c.open:.6g},{c.high:.6g},{c.low:.6g},{c.close:.6g},{c.volume:.6g}"
            for c in candles[-shown:]]
    facts = [f"close={last:.6g}"]
    if line is not None:
        facts.append(f"EMA20={line:.6g} ({'above' if last > line else 'below'})")
    if atr_now:
        facts.append(f"ATR14={atr_now:.6g} ({atr_now / last * 100:.2f}% of price)")
    for bars in (6, 30):
        if len(closes) > bars:
            facts.append(f"chg{bars}bars={(last / closes[-bars - 1] - 1) * 100:+.2f}%")
    window = candles[-30:]
    facts.append(f"range{len(window)}bars={min(c.low for c in window):.6g}.."
                 f"{max(c.high for c in window):.6g}")
    return (f"{label} candles (last {len(rows)}, ts,open,high,low,close,volume):\n"
            + "\n".join(rows) + "\n" + label + " facts: " + " ".join(facts))


def build_prompt(coin: str, c4h: Sequence[Candle], c1d: Sequence[Candle],
                 ctx: dict[str, Any] | None, funding_avg: float | None) -> str:
    parts = [f"Coin: {coin} perpetual.",
             _timeframe_summary("4h", c4h, 12),
             _timeframe_summary("1d", c1d, 10)]
    positioning = []
    if ctx:
        for key in ("funding", "premium", "openInterest", "dayNtlVlm", "markPx", "prevDayPx"):
            if ctx.get(key) is not None:
                positioning.append(f"{key}={ctx[key]}")
    if funding_avg is not None:
        positioning.append(f"avg_funding_72h={funding_avg:.6g}")
    if positioning:
        parts.append("Perp positioning: " + " ".join(positioning)
                     + " (funding is per hour; positive = longs pay shorts).")
    parts.append("Give the higher-timeframe bias read as strict JSON.")
    return "\n\n".join(parts)


class BiasDesk:
    """Produces, persists and serves the current bias read."""

    def __init__(self, cfg: Config, path: Path, info: InfoClient | None = None,
                 client: LlmClient | None = None,
                 log: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.path = Path(path)
        self.info = info
        self.client = client
        self.log = log
        self.calls = 0
        self.est_usd = 0.0
        self._last_attempt_ms = 0
        self._cached: Bias | None = None
        self._cached_mtime = -1.0

    # -- reading -----------------------------------------------------------
    def current(self, now_ms: int) -> Bias | None:
        """The stored read if it is still fresh enough to show, else None."""
        bias = self._load()
        if bias is None:
            return None
        if bias.age_minutes(now_ms) > self.cfg.bias_max_age_minutes:
            return None
        return bias

    def _load(self) -> Bias | None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return None
        if mtime == self._cached_mtime:
            return self._cached
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("bias file is not a JSON object")
            bias = parse_bias(json.dumps(raw), int(raw.get("ts", 0)))
        except (OSError, ValueError, TypeError) as error:
            self._say(f"warn: bias file unusable, ignoring: {error}")
            bias = None
        self._cached, self._cached_mtime = bias, mtime
        return bias

    # -- producing ---------------------------------------------------------
    def refresh(self, now_ms: int, force: bool = False) -> Bias | None:
        """Regenerate the read when stale (builtin source only). Never raises
        except LlmUnavailable, which the supervisor must see."""
        if self.cfg.bias_source != "builtin" or self.info is None or self.client is None:
            return self.current(now_ms)
        stored = self._load()
        interval_ms = self.cfg.bias_refresh_minutes * 60_000
        if not force:
            if stored and now_ms - stored.ts < interval_ms:
                return self.current(now_ms)
            # One attempt per refresh window, so an outage cannot become a call storm.
            if now_ms - self._last_attempt_ms < interval_ms:
                return self.current(now_ms)
        self._last_attempt_ms = now_ms
        try:
            prompt = self._gather(now_ms)
            reply = self.client.complete(prompt, system_prompt=BIAS_SYSTEM_PROMPT)
            bias = parse_bias(reply, now_ms)
        except LlmUnavailable:
            raise
        except (ApiError, LlmError, ValueError) as error:
            self._say(f"warn: bias desk refresh failed (keeping prior read): {error}")
            return self.current(now_ms)
        self._account(now_ms, bias)
        self._write(bias)
        self._say(f"bias desk: {bias.prompt_line(now_ms)}")
        return bias

    def _gather(self, now_ms: int) -> str:
        assert self.info is not None
        coin = self.cfg.coin
        c4h = [c for c in self.info.candles(coin, "4h", now_ms - 60 * H4_MS, now_ms)
               if c.ts + H4_MS <= now_ms]
        c1d = [c for c in self.info.candles(coin, "1d", now_ms - 45 * DAY_MS, now_ms)
               if c.ts + DAY_MS <= now_ms]
        if len(c4h) < 21 or len(c1d) < 21:
            raise ApiError(f"not enough history for the bias desk ({len(c4h)} 4h, {len(c1d)} 1d)")
        ctx = self.info.asset_ctxs().get(coin)
        try:
            rows = self.info.funding_history(coin, now_ms - 72 * 3_600_000, now_ms)
        except ApiError:
            rows = []
        funding_avg = sum(r for _, r in rows) / len(rows) if rows else None
        return build_prompt(coin, c4h, c1d, ctx, funding_avg)

    def _account(self, now_ms: int, bias: Bias) -> None:
        """Append a cost record to bias_log.jsonl (kept out of llm_log.jsonl so
        trade review joins are unaffected)."""
        usage = getattr(self.client, "last_usage", None) or {}
        pin = int(usage.get("prompt_tokens", 0) or 0)
        pout = int(usage.get("completion_tokens", 0) or 0)
        est = (pin * self.cfg.llm_price_in_usd_per_mtok
               + pout * self.cfg.llm_price_out_usd_per_mtok) / 1_000_000.0
        self.calls += 1
        self.est_usd += est
        record = {**asdict(bias), "in_tokens": pin, "out_tokens": pout,
                  "est_usd": round(est, 6)}
        try:
            with open(self.path.with_name("bias_log.jsonl"), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError as error:
            self._say(f"warn: bias log write failed: {error}")

    def _write(self, bias: Bias) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(bias), indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.path)
        except OSError as error:
            self._say(f"warn: bias write failed: {error}")
            return
        self._cached, self._cached_mtime = bias, self.path.stat().st_mtime

    def _say(self, message: str) -> None:
        if self.log:
            self.log(message)

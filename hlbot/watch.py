"""Read-only watchdog. It never signs and never sends an order.

Meant to run somewhere other than the bot host. It re-checks that every open
position still has a full-size reduce-only stop on the losing side (the bot
only does this at startup), appends exchange fills to its own ledger, and
treats a missing ``hlbot-beacon`` as a dead process.
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .alert import notify, webhook_url
from .api import ApiError, InfoClient
from .broker import _ledger_usdc_delta, _trigger_closes_long, _trigger_size
from .config import Config

BEACON_PREFIX = "hlbot-beacon"
FILL_PAGE = 2000
FUNDING_PAGE = 500
_DAY_MS = 86_400_000


def read_equity(info: InfoClient, address: str, state: dict[str, Any]) -> float:
    """Perp account value, or spot USDC plus unrealized on a unified account.

    Unified collateral sits in spot, so ``marginSummary.accountValue`` can be 0
    while the account is funded. Treating that as equity makes the daily
    drawdown look like a total loss.
    """
    try:
        perp = float((state.get("marginSummary") or {}).get("accountValue") or 0)
    except (TypeError, ValueError):
        perp = 0.0
    try:
        unified = info.user_abstraction(address) == "unifiedAccount"
    except (ApiError, AttributeError):
        return perp
    if not unified:
        return perp
    try:
        spot = info.spot_state(address)
    except (ApiError, AttributeError):
        return perp
    usdc = 0.0
    for balance in spot.get("balances") or []:
        if balance.get("coin") != "USDC":
            continue
        try:
            usdc += float(balance.get("total") or 0)
        except (TypeError, ValueError):
            continue
    unrealized = 0.0
    for pos in open_positions(state):
        try:
            unrealized += float(pos.get("unrealizedPnl") or 0)
        except (TypeError, ValueError):
            continue
    return usdc + unrealized


def open_positions(state: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in state.get("assetPositions") or []:
        pos = item.get("position") or {}
        try:
            szi = float(pos.get("szi") or 0)
        except (TypeError, ValueError):
            continue
        if szi != 0:
            rows.append(pos)
    return rows


def stop_covers(pos: dict[str, Any], orders: list[dict[str, Any]], sz_decimals: int) -> str | None:
    """Return a problem string, or None when a full-size stop protects ``pos``.

    Missing size fails closed. A take-profit on the winning side does not count.
    """
    try:
        szi = float(pos["szi"])
        entry = float(pos.get("entryPx") or 0)
    except (KeyError, TypeError, ValueError):
        return "malformed position"
    if entry <= 0:
        return "no entry price"
    size = abs(szi)
    is_long = szi > 0
    coin = pos.get("coin")
    tolerance = 10 ** -max(0, sz_decimals)
    for order in orders:
        if order.get("coin") != coin or order.get("isTrigger") is False:
            continue
        if order.get("reduceOnly") is False:
            continue
        if _trigger_closes_long(order) is not is_long:
            continue
        try:
            px = float(order.get("triggerPx") or 0)
        except (TypeError, ValueError):
            continue
        if px <= 0:
            continue
        # Long stop sits at or below entry; short stop sits at or above it.
        if (px <= entry) != is_long:
            continue
        covered = _trigger_size(order)
        if covered is None or covered + tolerance < size:
            continue
        return None
    return "no full-size reduce-only stop on the losing side"


def audit_stops(
    positions: list[dict[str, Any]], orders: list[dict[str, Any]], decimals: dict[str, int],
) -> list[str]:
    problems = []
    for pos in positions:
        coin = str(pos.get("coin") or "?")
        problem = stop_covers(pos, orders, decimals.get(coin, 8))
        if problem:
            problems.append(f"{coin} {pos.get('szi')} @ {pos.get('entryPx')}: {problem}")
    return problems


def fill_id(row: dict[str, Any]) -> str:
    if row.get("tid") is not None:
        return f"tid:{row['tid']}"
    return f"{row.get('time')}:{row.get('hash')}:{row.get('coin')}"


def funding_id(row: dict[str, Any]) -> str:
    delta = row.get("delta") if isinstance(row.get("delta"), dict) else {}
    return f"{row.get('time')}:{row.get('hash')}:{delta.get('coin')}"


def _known_ids(path: Path, key: str = "id") -> set[str]:
    found: set[str] = set()
    if not path.is_file():
        return found
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get(key):
            found.add(str(row[key]))
    return found


def _newest_time(path: Path) -> int | None:
    newest = None
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            ts = int(row.get("time") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if newest is None or ts > newest:
            newest = ts
    return newest


def load_raw_since(path: Path, start_ms: int) -> list[dict[str, Any]]:
    """Raw exchange rows already on the ledger at or after ``start_ms``."""
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            saved = json.loads(line)
            raw = saved.get("raw") if isinstance(saved.get("raw"), dict) else saved
            ts = int(raw.get("time") or saved.get("time") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if ts >= start_ms:
            rows.append(raw)
    return rows


def append_rows(path: Path, rows: list[dict[str, Any]], identify: Callable[[dict], str]) -> int:
    """Append rows whose id is not already in ``path``. Returns how many were new."""
    known = _known_ids(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with path.open("a", encoding="utf-8") as handle:
        for row in sorted(rows, key=lambda item: int(item.get("time") or 0)):
            ident = identify(row)
            if ident in known:
                continue
            known.add(ident)
            record = {"id": ident, "time": int(row.get("time") or 0), "raw": row}
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            added += 1
    return added


def paginate(
    fetch: Callable[[int], list[dict[str, Any]]], start_ms: int, end_ms: int, cap: int,
) -> list[dict[str, Any]]:
    """Walk time-windowed info pages until a short page or no new timestamp."""
    cursor = int(start_ms)
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for _ in range(40):
        batch = fetch(cursor)
        if not batch:
            break
        added = 0
        max_ts = cursor
        for row in batch:
            try:
                ts = int(row.get("time") or 0)
            except (TypeError, ValueError):
                continue
            key = (ts, row.get("tid"), row.get("hash"), row.get("coin"))
            if key not in seen:
                seen.add(key)
                out.append(row)
                added += 1
            if ts > max_ts:
                max_ts = ts
        if len(batch) < cap or added == 0 or max_ts < cursor:
            break
        cursor = max_ts + 1
        if cursor > end_ms:
            break
    return out


def day_open_equity(portfolio: list[Any], ledger: list[dict[str, Any]], now_ms: int, address: str) -> float | None:
    """Last account value at or before UTC midnight, plus later USDC flows."""
    midnight = now_ms - now_ms % _DAY_MS
    day_open = None
    for label, bucket in portfolio or []:
        if label != "day":
            continue
        values = bucket.get("accountValueHistory") or []
        if not values:
            continue
        before = [v for v in values if int(v[0]) <= midnight]
        after = [v for v in values if int(v[0]) > midnight]
        if before:
            day_open = float(max(before, key=lambda v: int(v[0]))[1])
        elif after:
            day_open = float(min(after, key=lambda v: int(v[0]))[1])
    if day_open is None or day_open <= 0:
        return None
    for row in ledger:
        try:
            ts = int(row.get("time") or 0)
        except (TypeError, ValueError):
            continue
        if ts > midnight and isinstance(row.get("delta"), dict):
            day_open += _ledger_usdc_delta(row["delta"], address)
    return day_open if day_open > 0 else None


def _sum(rows: list[dict[str, Any]], pick: Callable[[dict], float], start_ms: int) -> float:
    total = 0.0
    for row in rows:
        try:
            ts = int(row.get("time") or 0)
        except (TypeError, ValueError):
            continue
        if ts >= start_ms:
            total += pick(row)
    return total


def llm_counts(text: str, day_start_ms: int) -> dict[str, int]:
    """Count logged LLM decisions whose candle time is in this UTC day."""
    counts = {"trade": 0, "hold": 0, "error": 0}
    for line in text.splitlines():
        mark = "llm decision candle="
        at = line.find(mark)
        if at < 0:
            continue
        rest = line[at + len(mark):].strip()
        candle, _, reason = rest.partition(" ")
        try:
            ts = int(candle)
        except ValueError:
            continue
        if ts < day_start_ms:
            continue
        if reason.startswith("llm-error"):
            counts["error"] += 1
        elif reason.startswith("llm ("):
            counts["trade"] += 1
        else:
            counts["hold"] += 1
    return counts


def digest_text(
    cfg: Config, equity: float, day_open: float | None, fills: list[dict[str, Any]],
    funding: list[dict[str, Any]], problems: list[str], decisions: dict[str, int] | None,
    now_ms: int,
) -> str:
    midnight = now_ms - now_ms % _DAY_MS

    def closed_pnl(row: dict) -> float:
        try:
            return float(row.get("closedPnl") or 0)
        except (TypeError, ValueError):
            return 0.0

    def fee(row: dict) -> float:
        try:
            return float(row.get("fee") or 0)
        except (TypeError, ValueError):
            return 0.0

    def funded(row: dict) -> float:
        delta = row.get("delta") if isinstance(row.get("delta"), dict) else {}
        try:
            return float(delta.get("usdc") or 0)
        except (TypeError, ValueError):
            return 0.0

    pnl = _sum(fills, closed_pnl, midnight)
    fees = _sum(fills, fee, midnight)
    paid = _sum(funding, funded, midnight)
    if day_open and day_open > 0:
        drawdown = max(0.0, (day_open - equity) / day_open * 100)
        day = f"dd {drawdown:.2f}% of {cfg.daily_loss_limit_pct:.2f}% limit"
    else:
        day = "dd unknown"
    decisions_text = ""
    if decisions is not None:
        decisions_text = (
            f" llm trade {decisions['trade']} hold {decisions['hold']} error {decisions['error']}"
        )
    return (
        f"hlbot-watch {cfg.network}/{cfg.coin}: day pnl {pnl:.2f} fees {fees:.2f} "
        f"funding {paid:.2f} equity {equity:.2f} {day} "
        f"unprotected {len(problems)}{decisions_text}"
    )


def ntfy_poll_url(webhook: str, since_seconds: int) -> str | None:
    """ntfy is the only webhook we can read back. Others stay write-only."""
    from urllib.parse import urlsplit

    parts = urlsplit(webhook.strip())
    if parts.hostname != "ntfy.sh":
        return None
    topic = parts.path.strip("/")
    if not topic or "/" in topic:
        return None
    return f"{parts.scheme}://{parts.hostname}/{topic}/json?poll=1&since={since_seconds}s"


def latest_beacon(body: str, network: str, coin: str, mode: str) -> int | None:
    """Newest beacon unix time for this bot, from an ntfy JSON poll body.

    Mode is part of the id so a paper loop on the same coin cannot look like
    the live bot.
    """
    want = f"{network}/{coin}/{mode}"
    newest = None
    for line in body.splitlines():
        if BEACON_PREFIX not in line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        text = str(msg.get("message") or "")
        if not text.startswith(BEACON_PREFIX) or want not in text:
            continue
        stamp = None
        try:
            stamp = int(text.split()[-1])
        except (TypeError, ValueError):
            stamp = None
        if stamp is None:
            try:
                stamp = int(msg.get("time") or 0) or None
            except (TypeError, ValueError):
                stamp = None
        if stamp is not None and (newest is None or stamp > newest):
            newest = stamp
    return newest


def fetch_text(url: str, timeout: float = 5.0) -> str:
    request = urllib.request.Request(url)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _mark_alert(path: Path, now: float, window: float, send: Callable[[], bool]) -> None:
    try:
        last = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0.0
    if now - last < window:
        return
    if not send():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{now}\n", encoding="utf-8")
    except OSError:
        pass


def _decimals(info: InfoClient) -> dict[str, int]:
    try:
        return {name: asset.sz_decimals for name, asset in info.meta().items()}
    except ApiError:
        return {}


def _sync(info: InfoClient, address: str, path: Path, identify, fetch_page, cap: int,
          now_ms: int, since_ms: int) -> tuple[list[dict[str, Any]], str | None]:
    start = since_ms
    newest = _newest_time(path)
    if newest is not None:
        start = max(start, newest - 3_600_000)
    try:
        rows = paginate(lambda cursor: fetch_page(cursor), start, now_ms, cap)
    except ApiError as error:
        return [], str(error)
    append_rows(path, rows, identify)
    return rows, None


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.problems: list[str] = []
        self.blind: str | None = None
        self.beacon_problem: str | None = None
        self.digest: str | None = None

    def say(self, line: str) -> None:
        self.lines.append(line)


def run_once(
    cfg: Config, info: InfoClient, address: str, watch_dir: Path, *,
    now: float | None = None, max_age: int = 900, since_days: int = 30,
    status_file: Path | None = None, log_file: Path | None = None,
    digest_now: bool = False, alert: bool = True,
    fetch: Callable[[str], str] = fetch_text,
) -> Report:
    """One pass. Callers turn ``report.problems`` into an exit code."""
    report = Report()
    now = time.time() if now is None else now
    now_ms = int(now * 1000)
    watch_dir.mkdir(parents=True, exist_ok=True)
    try:
        state = info.user_state(address)
        orders = info.frontend_open_orders(address)
    except ApiError as error:
        report.blind = f"exchange unread: {error}"
        report.say(f"BLIND: {report.blind}")
        return report

    positions = open_positions(state)
    equity = read_equity(info, address, state)
    problems = audit_stops(positions, orders, _decimals(info))
    report.problems = problems
    if problems:
        for problem in problems:
            report.say(f"UNPROTECTED: {problem}")
    elif positions:
        report.say(f"ok: {len(positions)} position(s) stopped")
    else:
        report.say("ok: flat")

    since_ms = now_ms - since_days * _DAY_MS
    _, fill_error = _sync(
        info, address, watch_dir / "fills.jsonl", fill_id,
        lambda cursor: info.user_fills_by_time(address, cursor, now_ms),
        FILL_PAGE, now_ms, since_ms)
    _, funding_error = _sync(
        info, address, watch_dir / "funding.jsonl", funding_id,
        lambda cursor: info.user_funding(address, cursor, now_ms),
        FUNDING_PAGE, now_ms, since_ms)
    if fill_error:
        report.say(f"warn: fills not synced: {fill_error}")
    else:
        report.say(f"ok: ledger {watch_dir / 'fills.jsonl'}")
    if funding_error:
        report.say(f"warn: funding not synced: {funding_error}")

    beacon_at = _beacon_age_source(
        cfg, status_file, max_age, now, fetch, report)
    if beacon_at is not None and beacon_at > max_age:
        if beacon_at == float("inf"):
            report.beacon_problem = "no beacon seen"
        else:
            report.beacon_problem = f"beacon stale {beacon_at / 60:.1f} min (limit {max_age / 60:.1f})"
        report.say(f"STALE: {report.beacon_problem}")
    elif beacon_at is not None:
        report.say(f"ok: beacon {beacon_at:.0f}s old")

    _maybe_digest(
        cfg, info, address, watch_dir, equity, problems,
        log_file, now, now_ms, digest_now, report)
    if alert:
        _send_alerts(cfg, watch_dir, report, now, max_age)
    return report


def _beacon_age_source(cfg, status_file, max_age, now, fetch, report) -> float | None:
    """Age in seconds of the freshest configured beacon, or None if none exist."""
    ages: list[float] = []
    configured = False
    if status_file is not None:
        configured = True
        try:
            ages.append(now - status_file.stat().st_mtime)
        except OSError:
            report.say(f"warn: no status file {status_file}")
    url = ntfy_poll_url(webhook_url(cfg), max(max_age * 4, 3600))
    if url:
        configured = True
        try:
            body = fetch(url)
        except Exception as error:
            report.say(f"warn: beacon unread: {error}")
            if not ages:
                report.beacon_problem = f"beacon unread: {error}"
                report.say(f"STALE: {report.beacon_problem}")
                return None
        else:
            stamp = latest_beacon(body, cfg.network, cfg.coin, cfg.mode)
            if stamp is None:
                ages.append(float("inf"))
            else:
                ages.append(max(0.0, now - stamp))
    if not configured:
        report.say("deadman: not configured (set an ntfy alert_webhook or --status-file)")
        return None
    if not ages:
        return None
    return min(ages)


def _maybe_digest(cfg, info, address, watch_dir, equity, problems,
                  log_file, now, now_ms, digest_now, report) -> None:
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    marker = watch_dir / ".digest-day"
    try:
        sent = marker.read_text(encoding="utf-8").strip()
    except OSError:
        sent = ""
    if sent == day and not digest_now:
        return
    midnight = now_ms - now_ms % _DAY_MS
    # The ledger is the source of the day, not this poll's page. A later poll
    # only refetches the tail, which would under-count pnl if we summed that.
    fills = load_raw_since(watch_dir / "fills.jsonl", midnight)
    funding = load_raw_since(watch_dir / "funding.jsonl", midnight)
    decisions = None
    if log_file is not None and log_file.is_file():
        decisions = llm_counts(log_file.read_text(encoding="utf-8", errors="replace"), midnight)
    try:
        portfolio = info.portfolio(address) or []
        ledger = info.user_non_funding_ledger_updates(address, midnight, now_ms)
        opened = day_open_equity(portfolio, ledger, now_ms, address)
    except ApiError:
        opened = None
    text = digest_text(cfg, equity, opened, fills, funding, problems, decisions, now_ms)
    report.digest = text
    report.say(text)
    if sent != day:
        try:
            marker.write_text(day + "\n", encoding="utf-8")
        except OSError:
            pass


def _send_alerts(cfg: Config, watch_dir: Path, report: Report, now: float, max_age: int) -> None:
    url = webhook_url(cfg)
    window = float(max_age)
    if report.blind:
        _mark_alert(watch_dir / ".alert-blind", now, window,
                    lambda: notify(url, f"hlbot-watch {cfg.network}/{cfg.coin}: {report.blind}"))
    if report.problems:
        text = f"hlbot-watch {cfg.network}/{cfg.coin}: UNPROTECTED " + "; ".join(report.problems)
        _mark_alert(watch_dir / ".alert-stops", now, window, lambda: notify(url, text))
    if report.beacon_problem:
        _mark_alert(
            watch_dir / ".alert-beacon", now, window,
            lambda: notify(url, f"hlbot-watch {cfg.network}/{cfg.coin}: {report.beacon_problem}"))
    if report.digest:
        notify(url, report.digest)


def exit_code(report: Report) -> int:
    if report.blind or report.problems or report.beacon_problem:
        return 2
    return 0

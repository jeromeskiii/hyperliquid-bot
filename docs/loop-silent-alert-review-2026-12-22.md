# Loop-silent alert review — 2026-12-22

Sentry-reviewer-style review of the 2026-12-22 live-loop alert. This repository has no Sentry
integration, and no Sentry organization, project, issue or alert link was supplied; the source is
the local hlbot telemetry below. No Sentry data was inspected.

**Decision** — MONITOR
**Impact** — The live mainnet SOL 15m runner (`data/live3`) did not poll or update for 7.0 min
while the host Mac was in clamshell sleep. Position was flat throughout, equity stayed 37.65, and
no fill, halt or error occurred. Not ongoing.
**Urgency** — Low — isolated host-sleep pause with no observed trading impact. The same host
sleep could pause the loop again if a position were open (the exchange-side stop would remain;
loop-managed exits would not run).
**Next action** — No code or config change. Keep the heartbeat alert and re-check over 7 days;
treat 24/7 unattended uptime (always-on host or lid/power policy) as a separate operator decision.

## Scope

- **Review type** — Alert: what triggered the alert, and is the impact ongoing?
- **Source** — local read-only telemetry: the configured alert webhook topic (polled without
  printing its URL), `~/Library/Logs/hlbot/heartbeat.log`, `~/Library/Logs/hlbot/hlbot.out.log`,
  `data/live3/status.json`, `data/live3/state.json`, `data/live3/llm_log.jsonl`, and host
  `pmset -g log`.
- **Project / environment** — `hlbot` `main` `260bb0c`; live mainnet SOL 15m (`data/live3`).
- **Release / build** — checkout `260bb0c`; no deploy or restart correlates with the alert.
- **Observed at** — 2026-12-22T12:00:12Z (checks to 12:01Z UTC).
- **Current state** — alert delivered 2026-12-22T04:12:21Z; loop fresh (`status.json` updated
  12:00:23Z), heartbeat green.

## Evidence

| Metric and unit | Baseline (UTC) | Review window (UTC) | Source and limitations |
|---|---|---|---|
| Live loop staleness (min) | 04:00:05Z status message (equity 37.65, flat) | 7.0 min stale at 04:12:21Z; fresh at 04:15:19Z and 12:00:23Z | alert topic, `heartbeat.log:641-642`, `status.json` |
| Host sleep | 04:05:20Z clamshell sleep entry (420 s) | 20:05:20–00:08:38 PST (04:05–08:08Z): 57 sleep entries, 14,021 s (233.7 min); full wake 08:08:38Z | `pmset -g log`; this host only |
| Live beacon cadence (s) | median 301 s over 68 live beacons | gaps of 26.9, 36.8 and 183.0 min | alert-topic poll; retained messages span 02:36:11Z–12:00:09Z only |
| Trading state | flat, equity 37.65; last fill 2026-12-18T11:38:29Z | flat, equity 37.65, position/error/halted null at 12:00:23Z | `state.json`, `status.json` |
| Alerts in retained topic | — | 1 non-routine message (the loop-silent alert); 132 beacons, 65 status messages | alert-topic poll (198 messages) |

## Finding

### [Low] Live SOL loop paused for 7.0 min during host clamshell sleep

- **Impact** — The live bot did not poll or update from 2026-12-22T04:05:20Z to 04:12:20Z.
  Position was flat throughout, equity stayed at 37.65, and no fill, halt or error was recorded.
  Affected population is the local operator/account only. The alert was delivered once.
- **Evidence** — Alert message `hlbot mainnet/SOL live: loop silent 7.0 min (limit 1.0)` at
  2026-12-22T04:12:21Z; `.heartbeat-alert` marker `1797912740.42` (04:12:20Z); `heartbeat.log`
  line 641 `STALE: loop silent 7.0 min (limit 1.0) (data/live3/status.json)` followed by
  `ok: status 2s old`; no stop/restart/halt lines in `hlbot.out.log` between
  2026-12-21T16:37:56Z and 2026-12-22T05:37:20Z; `pmset` records
  `Entering Sleep state due to 'Clamshell Sleep'` at 20:05:20 -0800 for 420 s and a DarkWake at
  20:12:20 -0800; `status.json` at 12:00:23Z has position/error/halted null.
- **Explanation** — Confirmed: host clamshell sleep suspended the bot loop and the launchd
  heartbeat timer. On the 04:12:20Z DarkWake the heartbeat measured 7.0 min of stale
  `status.json`, above the 60 s limit (`max(60, 3 * poll_seconds)` with `poll_seconds = 5`), and
  delivered the alert. The 420 s clamshell sleep matches the reported 7.0 min exactly; the bot did
  not crash. Likely: the later maintenance sleeps produced only one alert because heartbeat runs
  saw freshly rewritten status; that ordering was not timestamped per run.
- **Counterevidence** — No Sentry issue exists; this is the only non-routine alert in the retained
  topic window. ntfy retention starts at 02:36:11Z, so three earlier `heartbeat.log` STALE entries
  (lines 307, 343, 416) have no retained alert record and no reconstructed timestamps. Earlier log
  errors (Dec 16 certifi path; Dec 19–20 `equity-error`) lie outside this alert window.
- **Next check** — On a future loop-silent alert (especially with `position` non-null), compare the
  alert timestamp with `pmset` sleep entries and `status.json` mtime. No check is needed for this
  event.
- **Resolution criterion** — `status.json` age under 60 s on heartbeat checks for 7 consecutive
  days, with zero loop-silent alerts while a position is open.

## Verification

| Check or sanitized command | Scope | Result | Evidence or reason skipped |
|---|---|---|---|
| `cat data/live3/status.json` | `main` `260bb0c` | PASS | updated 2026-12-22T12:00:23Z; position/error/halted null; equity 37.65 |
| `grep -n STALE ~/Library/Logs/hlbot/heartbeat.log` | local | PASS | 4 STALE lines (307, 343, 416, 641); line 641 matches the alert; tail reads `ok: status Ns old` |
| `pmset -g log` around 20:00–00:30 PST | host | PASS | 420 s clamshell sleep at 04:05:20Z; 57 sleep entries totalling 14,021 s; full wake 08:08:38Z |
| Read-only alert-topic poll (`?poll=1&since=168h`) | retained 02:36:11Z–12:00:09Z | PASS | 198 messages: 132 beacons, 65 status, 1 alert at 04:12:21Z |
| `launchctl list \| grep com.hlbot` | local | PASS | `com.hlbot` running, heartbeat loaded, paper jobs running |
| `hlbot.out.log` scan | 2026-12-21–22 | PASS | no stop/restart/halt around 04:12Z; last `equity-error` 2026-12-20T19:18Z |
| `.venv/bin/python -c "import certifi, os; ..."` | local | PASS | certifi path resolves under current checkout |
| Sentry API/UI inspection | N/A | SKIP | no Sentry integration, target or credentials; Sentry not inspected |
| Test suite | N/A | SKIP | doc-only record; no code change (CI runs on this PR) |

## Follow-up

- **Recovery criteria** — `status.json` age under 60 s at heartbeat checks, beacons every ~5 min,
  and zero loop-silent alerts while a position is open over a 7-day observation window.
- **Recheck or escalation trigger** — Recheck in 7 days or on the next loop-silent alert. Escalate
  (operator action: always-on host or lid/power policy) if the alert occurs with an open position
  or repeats for a non-sleep cause; otherwise no action.
- **Actions performed** — Read-only only: local log/state reads, one read-only alert-topic poll,
  and a `pmset` log read. No repo, config, alert, process or system changes.
- **Unresolved items** —
  - No Sentry organization/project/issue/alert link or export was supplied; Sentry status,
    priority, ownership and native event counts are unknown, and the intended target may differ.
  - The alert topic retains only 02:36:11Z–12:00:09Z; the three earlier heartbeat STALE entries
    cannot be correlated from retained alert history.
  - Whether 24/7 unattended live uptime is required is an operator decision; macOS clamshell
    sleep will pause the local loop again, and the paper wrappers' `caffeinate` did not prevent
    the clamshell sleeps observed here.

## Reproduce

```sh
cat data/live3/status.json
grep -n STALE ~/Library/Logs/hlbot/heartbeat.log
tail -5 ~/Library/Logs/hlbot/heartbeat.log
launchctl list | grep com.hlbot
pmset -g log | grep -E "Clamshell Sleep|DarkWake" | tail -20
```

Read-only alert-topic poll (requires the local, uncommitted `config.toml`; the URL is not
printed):

```sh
.venv/bin/python - <<'PY'
import tomllib, urllib.request, json, datetime
url = tomllib.load(open("config.toml", "rb"))["alert_webhook"].rstrip("/")
raw = urllib.request.urlopen(url + "/json?poll=1&since=168h", timeout=15).read().decode()
for line in raw.splitlines():
    m = json.loads(line)
    t = datetime.datetime.fromtimestamp(m.get("time", 0), datetime.timezone.utc)
    print(t.strftime("%Y-%m-%dT%H:%M:%SZ"), (m.get("message") or "")[:160])
PY
```

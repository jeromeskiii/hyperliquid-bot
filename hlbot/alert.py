"""Fire-and-forget webhook alerts for guard trips and a stale loop.

Nothing here may break trading: a missing URL, a dead endpoint or a slow
response only loses the notification. The body carries the text under ``text``,
``content`` and ``message`` so the common webhooks (Slack, Mattermost, Discord,
ntfy-style endpoints) render it without a translation layer; ntfy only reads
``message`` and would otherwise print the raw JSON.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from collections.abc import Mapping

from .config import Config

TIMEOUT_SECONDS = 5.0


def webhook_url(cfg: Config, environ: Mapping[str, str] | None = None) -> str:
    """Environment wins so the URL stays out of the config file if preferred."""
    env = os.environ if environ is None else environ
    return (env.get("HL_ALERT_WEBHOOK", "") or cfg.alert_webhook).strip()


def _plain(url: str) -> bool:
    """ntfy publishes a JSON body verbatim, so it gets plain text instead."""
    return urllib.parse.urlsplit(url).hostname == "ntfy.sh"


def notify(url: str, text: str, timeout: float = TIMEOUT_SECONDS) -> bool:
    """POST ``text`` as JSON. Return False on any failure; never raise."""
    if not url:
        return False
    plain = _plain(url)
    body = text.encode("utf-8") if plain else json.dumps(
        {"text": text, "content": text, "message": text}).encode("utf-8")
    headers = {"Content-Type": "text/plain; charset=utf-8"} if plain else {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def notifier(url: str):
    """A ``Callable[[str], None]`` for the engine, silent when unconfigured."""
    if not url:
        return lambda text: None

    def send(text: str) -> None:
        notify(url, text)

    return send


__all__ = ["notify", "notifier", "webhook_url"]

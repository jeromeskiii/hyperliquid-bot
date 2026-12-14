from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from hlbot.alert import _plain, notify
from hlbot.config import Config, ConfigError, validate

import pytest


class _Collector(BaseHTTPRequestHandler):
    bodies: list[dict] = []
    code = 200

    def do_POST(self):  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", 0))
        _Collector.bodies.append(json.loads(self.rfile.read(length)))
        self.send_response(_Collector.code)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Collector.bodies = []
    _Collector.code = 200
    httpd = HTTPServer(("127.0.0.1", 0), _Collector)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}/hook"
    httpd.shutdown()
    httpd.server_close()


def test_notify_posts_text_both_keys(server):
    assert notify(server, "hello") is True
    assert _Collector.bodies == [{"text": "hello", "content": "hello", "message": "hello"}]


def test_notify_false_on_error_status(server):
    _Collector.code = 500
    assert notify(server, "hello") is False


def test_notify_false_without_url():
    assert notify("", "hello") is False


def test_notify_false_when_unreachable():
    assert notify("http://127.0.0.1:1/none", "hello", timeout=1.0) is False


def test_ntfy_gets_plain_text():
    assert _plain("https://ntfy.sh/othrys-hlbot") is True
    assert _plain("http://127.0.0.1:8080/hook") is False


def test_alert_webhook_must_be_http():
    assert validate(Config(alert_webhook="https://example.test/x")).alert_webhook
    assert validate(Config(alert_webhook="")).alert_webhook == ""
    with pytest.raises(ConfigError, match="alert_webhook"):
        validate(Config(alert_webhook="example.test/x"))

from __future__ import annotations

import os
import time

from hlbot import cli


def test_heartbeat_ok_on_fresh_status(tmp_path, monkeypatch):
    from hlbot.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    data = tmp_path / "data"
    data.mkdir()
    (data / "status.json").write_text("{}")
    assert main(["heartbeat", "--data-dir", str(data)]) == 0


def test_heartbeat_alerts_once_on_stale_status(tmp_path, monkeypatch):
    from hlbot import cli

    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0
    data = tmp_path / "data"
    data.mkdir()
    status = data / "status.json"
    status.write_text("{}")
    old = time.time() - 600
    os.utime(status, (old, old))
    sent: list[str] = []
    monkeypatch.setattr(cli, "notify", lambda url, text: sent.append(text) or True)
    monkeypatch.setattr(cli, "webhook_url", lambda cfg: "https://example.test/hook")

    assert cli.main(["heartbeat", "--data-dir", str(data), "--max-age-seconds", "60"]) == 2
    assert len(sent) == 1 and "loop silent" in sent[0]
    assert cli.main(["heartbeat", "--data-dir", str(data), "--max-age-seconds", "60"]) == 2
    assert len(sent) == 1  # deduped until max_age elapses


def test_heartbeat_stale_without_delivery_does_not_mark_alerted(tmp_path, monkeypatch):
    from hlbot import cli

    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0
    data = tmp_path / "data"
    data.mkdir()
    status = data / "status.json"
    status.write_text("{}")
    old = time.time() - 600
    os.utime(status, (old, old))
    monkeypatch.setattr(cli, "notify", lambda url, text: False)

    assert cli.main(["heartbeat", "--data-dir", str(data), "--max-age-seconds", "60"]) == 2
    assert not (data / ".heartbeat-alert").exists()


def test_heartbeat_missing_status(tmp_path, monkeypatch):
    from hlbot.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert main(["heartbeat", "--data-dir", str(tmp_path / "nothing")]) == 2

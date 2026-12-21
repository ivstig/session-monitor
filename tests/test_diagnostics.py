import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import github_client, main


def test_log_diagnostics_refresh_and_keep_last_success(tmp_path, monkeypatch):
    clock = Mock(wraps=datetime)
    now = datetime.now(UTC)
    clock.now.return_value = now
    monkeypatch.setattr(main, "datetime", clock)
    which = Mock(side_effect=AssertionError("GitHub is disabled"))
    monkeypatch.setattr(github_client.shutil, "which", which)
    root = tmp_path / "Codex logs"
    app = main.create_app(main.Settings(root, tmp_path / "monitor.db"))

    with TestClient(app) as client:
        page = client.get("/")
        assert f"<code>{root}</code>" in page.text
        assert "Папка журналов отсутствует" in page.text
        assert "Интеграция отключена" in page.text
        assert "ещё не выполнялась" in page.text
        assert 'action="/api/refresh?status=all"' in page.text
        assert "Повторить проверку" in page.text

        nested = root / "2026" / "12"
        nested.mkdir(parents=True)
        log = nested / "session.jsonl"
        log.mkdir()
        empty = client.post("/api/refresh?status=idle", headers={"HX-Request": "true"})
        assert empty.status_code == 200
        assert "В папке нет журналов Codex" in empty.text
        assert "Папка журналов отсутствует" not in empty.text
        assert 'value="idle" selected' in empty.text

        log.rmdir()
        log.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": "test", "title": "Сессия на Windows", "internal": "private-log-content"},
        }), encoding="utf-8")
        success = client.post("/api/refresh", headers={"Accept": "text/html"})
        assert success.status_code == 200
        assert success.history[0].status_code == 303
        assert "Журналы Codex найдены" in success.text
        assert "Сессия на Windows" in success.text
        assert "private-log-content" not in success.text
        last_success = app.state.monitor.last_successful_check
        assert last_success is not None
        assert f'datetime="{last_success.isoformat()}"' in success.text

        log.unlink()
        clock.now.return_value = now + timedelta(seconds=10)
        failed = client.post("/api/refresh", headers={"HX-Request": "true"})
        assert "В папке нет журналов Codex" in failed.text
        assert app.state.monitor.last_checked > last_success
        assert app.state.monitor.last_successful_check == last_success
        assert f'datetime="{last_success.isoformat()}"' in failed.text
    which.assert_not_called()


def test_old_logs_are_distinguished_from_empty_directory(tmp_path):
    log = tmp_path / "old.jsonl"
    log.touch()
    old = (datetime.now(UTC) - timedelta(days=3)).timestamp()
    os.utime(log, (old, old))
    app = main.create_app(main.Settings(tmp_path, tmp_path / "monitor.db"))

    with TestClient(app) as client:
        page = client.get("/")
        assert "Журналы Codex найдены" in page.text
        assert "Сессий за последние 48 часов нет" in page.text


@pytest.mark.parametrize(("failure", "message", "calls"), [
    ("missing", "GitHub CLI (gh) не найден", 0),
    ("auth", "Авторизация GitHub не подтверждена", 1),
    ("api", "Репозиторий недоступен", 2),
])
def test_github_diagnostics_refresh_without_exposing_process_output(tmp_path, monkeypatch, failure, message, calls):
    monkeypatch.setattr(github_client.shutil, "which", lambda _: None if failure == "missing" else "gh")
    secret = "ghp_example_token"
    monkeypatch.setenv("GH_TOKEN", secret)

    def run(command, **kwargs):
        if command[1] == failure:
            raise subprocess.CalledProcessError(1, command, output=secret, stderr=secret)
        return subprocess.CompletedProcess(command, 0, stdout="[]" if command[1] == "issue" else secret)

    command = Mock(side_effect=run)
    monkeypatch.setattr(github_client.subprocess, "run", command)
    (tmp_path / "session.jsonl").touch()
    app = main.create_app(main.Settings(tmp_path, tmp_path / "monitor.db", "acme/demo", github_status_mode="labels"))

    with TestClient(app) as client:
        page = client.get("/")
        assert message in page.text
        assert secret not in page.text
        assert "ещё не выполнялась" in page.text
        assert command.call_count == calls
        command.reset_mock(side_effect=True)
        command.return_value = subprocess.CompletedProcess([], 0, stdout="[]")
        monkeypatch.setattr(github_client.shutil, "which", lambda _: "gh")

        page = client.post("/api/refresh", headers={"HX-Request": "true"})
        assert message not in page.text
        assert secret not in page.text
        assert "Авторизация GitHub подтверждена" in page.text
        assert "Репозиторий доступен" in page.text
        assert "ещё не выполнялась" not in page.text
        assert [call.args[0][1:3] for call in command.call_args_list] == [
            ["auth", "status"], ["api", "repos/acme/demo"], ["issue", "list"],
        ]

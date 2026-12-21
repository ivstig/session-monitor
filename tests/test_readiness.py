import subprocess
import sys
from unittest.mock import Mock

import pytest

from app import coordinator


@pytest.mark.parametrize("mode", ["automated", "diagnostic", "explicit"])
@pytest.mark.parametrize("failure", [
    None, "missing-reviewer", "partial-reviewer", "missing-coordinator", "same-app", "bad-id",
    "Ревьюер", "Координатор", "Нативные статусы", "Codex CLI", "GitHub CLI", "Git origin", "Worktree",
])
def test_readiness_gates_queue(tmp_path, monkeypatch, capsys, mode, failure):
    monkeypatch.setattr(coordinator, "ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "dotenv_values", lambda _: {})
    monkeypatch.setenv("GITHUB_REPO", "acme/demo")
    monkeypatch.setenv("GITHUB_STATUS_MODE", "native")
    monkeypatch.setenv(coordinator.COORDINATOR_APP_ID_ENV, "123" if failure == "same-app" else "456")
    monkeypatch.setenv(coordinator.COORDINATOR_KEY_ENV, "dummy-coordinator-key")
    monkeypatch.setenv(coordinator.APP_ID_ENV, "dummy-secret-id" if failure == "bad-id" else "123")
    monkeypatch.setenv(coordinator.KEY_ENV, "dummy-reviewer-key")
    if failure in {"missing-reviewer", "partial-reviewer"}:
        monkeypatch.delenv(coordinator.KEY_ENV)
    if failure == "missing-reviewer":
        monkeypatch.delenv(coordinator.APP_ID_ENV)
    if failure == "missing-coordinator":
        monkeypatch.delenv(coordinator.COORDINATOR_APP_ID_ENV)
        monkeypatch.delenv(coordinator.COORDINATOR_KEY_ENV)
    for token in coordinator.GH_TOKENS:
        monkeypatch.delenv(token, raising=False)
    flags = {"automated": [], "diagnostic": ["--check-readiness"], "explicit": ["--issue", "11"]}
    args = ["coordinator", *flags[mode]]
    native_reads = []
    monkeypatch.setattr(sys, "argv", args)

    calls = []

    def run(*command, **kwargs):
        assert kwargs["cwd"] == tmp_path
        if command[:2] == ("gh", "api"):
            if failure == "GitHub CLI":
                raise RuntimeError("dummy-gh-error")
            return {
                "user": "User",
                "repos/acme/demo": "true",
            }[command[2]]
        calls.append(command[1:])
        if (failure, command[1:]) in {
            ("Codex CLI", ("login", "status")),
            ("Git origin", ("ls-remote", "--exit-code", "origin", "refs/heads/main")),
        }:
            raise RuntimeError("dummy-command-error")
        if command[0] == "git" and command[1:3] == ("remote", "get-url"):
            return "https://github.com/acme/demo.git"
        return ""

    monkeypatch.setattr(coordinator, "run_command", run)
    worktree = Mock(side_effect=lambda: (tmp_path / ".venv").mkdir())
    if failure == "Worktree":
        worktree.side_effect = PermissionError("dummy-worktree-error")
    monkeypatch.setattr(coordinator.Coordinator, "check_worktree", worktree)
    reviewer = Mock()
    coordinator_app = Mock()
    if failure == "Ревьюер":
        reviewer.side_effect = RuntimeError("dummy-reviewer-key")
    if failure == "Координатор":
        coordinator_app.side_effect = coordinator.GitHubAppAPIError(403, "dummy-coordinator-key")
    monkeypatch.setattr(coordinator.ReviewApp, "check_ready", reviewer)
    monkeypatch.setattr(coordinator.CoordinatorApp, "check_ready", coordinator_app)

    def request(self, path, method="GET", body=None):
        assert self.app_id == "456" and method == "GET" and body is None
        native_reads.append(path.rsplit("/", 1)[-1])
        if failure == "Нативные статусы":
            raise coordinator.GitHubAppAPIError(404, "dummy-status-error")
        if path.endswith("/issues/11"):
            return {
                "number": 11, "title": "Pilot", "body": "", "state": "open", "labels": [],
                "html_url": "https://github.com/acme/demo/issues/11", "status": {"name": "Todo", "id": 2},
            }
        return [
            {"name": name, "id": status_id}
            for name, status_id in {
                "Backlog": 1, "Todo": 2, "In progress": 3, "In review": 4, "Done": 5,
            }.items()
        ] if path.endswith("/planning-statuses") else []

    monkeypatch.setattr(coordinator.CoordinatorApp, "request", request)
    tick = Mock(return_value="Queue checked")
    monkeypatch.setattr(coordinator.Coordinator, "tick", tick)

    ready = failure is None
    assert coordinator.main() == (0 if ready else 1)
    assert tick.call_count == int(ready and mode != "diagnostic")
    if ready and mode == "explicit":
        assert native_reads == ["planning-statuses", "11"]
        tick.assert_called_once_with(11)
    output = capsys.readouterr()
    assert "dummy-" not in output.out + output.err
    if ready:
        assert ("login", "status") in calls
        assert ("ls-remote", "--exit-code", "origin", "refs/heads/main") in calls
        worktree.assert_called_once()
        reviewer.assert_called_once()
        coordinator_app.assert_called_once()
        assert "Нативные статусы — чтение подтверждено" in output.out
        assert "Операции записи подтвердит пилот" in output.out
    else:
        assert output.err
        if failure == "Координатор":
            assert "HTTP 403" in output.err


def test_watch_stops_before_next_tick_after_readiness_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "dotenv_values", lambda _: {})
    monkeypatch.setattr(sys, "argv", ["coordinator", "--watch"])
    monkeypatch.setenv("GITHUB_REPO", "acme/demo")
    monkeypatch.setenv("GITHUB_STATUS_MODE", "native")
    monkeypatch.setenv(coordinator.APP_ID_ENV, "123")
    monkeypatch.setenv(coordinator.KEY_ENV, "dummy-reviewer-key")
    monkeypatch.setenv(coordinator.COORDINATOR_APP_ID_ENV, "456")
    monkeypatch.setenv(coordinator.COORDINATOR_KEY_ENV, "dummy-coordinator-key")
    (tmp_path / ".venv").mkdir()
    readiness = Mock(side_effect=[True, False])
    tick = Mock(return_value="Queue checked")
    monkeypatch.setattr(coordinator.Coordinator, "check_readiness", readiness)
    monkeypatch.setattr(coordinator.Coordinator, "tick", tick)
    monkeypatch.setattr(coordinator.time, "sleep", Mock())

    assert coordinator.main() == 1
    assert readiness.call_count == 2
    tick.assert_called_once_with(None)


def test_worktree_probe_cleans_up_without_creating_branch(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "commit", "--allow-empty", "--no-gpg-sign", "-m", "Initial commit"],
        cwd=root, check=True, capture_output=True,
    )
    instance = coordinator.Coordinator(root, "acme/demo", "codex")
    instance.git("update-ref", "refs/remotes/origin/main", "HEAD")
    before = instance.git("worktree", "list", "--porcelain", capture=True)
    instance.check_worktree()
    assert instance.git("worktree", "list", "--porcelain", capture=True) == before
    assert not list(tmp_path.glob("session-monitor-readiness-*"))
    assert not list(instance.state_dir.iterdir())


def test_app_credentials_stay_out_of_children_logs_and_comments(tmp_path, monkeypatch, capsys):
    key = "-----BEGIN RSA PRIVATE KEY-----\ndummy-secret-key\n-----END RSA PRIVATE KEY-----"
    app_token = "ghs_dummy123"
    monkeypatch.setenv(coordinator.KEY_ENV, key)
    monkeypatch.setenv("GH_TOKEN", app_token)
    monkeypatch.setenv("SESSION_MONITOR_REVIEWER_TOKEN", "dummy-reviewer-token")
    output = f"{key}\n{app_token}\ndummy-reviewer-token\n"
    seen = []

    def run(command, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr=output)

    monkeypatch.setattr(coordinator.subprocess, "run", run)
    for command in ("codex", "gh", "git", sys.executable):
        coordinator.run_command(command, cwd=tmp_path)
    coordinator_app = Mock()
    instance = coordinator.Coordinator(tmp_path, "acme/demo", "codex", coordinator_app=coordinator_app)
    instance.comment(26, output)

    for env in seen:
        assert {coordinator.KEY_ENV, "GH_TOKEN", "SESSION_MONITOR_REVIEWER_TOKEN"}.isdisjoint(env)
    captured = capsys.readouterr()
    for sink in (captured.out, captured.err, coordinator_app.comment.call_args.args[1]):
        assert "dummy-" not in sink and app_token not in sink and "PRIVATE KEY" not in sink

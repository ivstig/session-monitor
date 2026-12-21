import subprocess
import sys
from unittest.mock import Mock

import pytest

from app import coordinator


@pytest.mark.parametrize("diagnostic", [False, True])
@pytest.mark.parametrize("reviewer_state", ["pilot", "partial", "offline", "ready"])
@pytest.mark.parametrize("coordinator_configured", [False, True])
def test_readiness_gates_queue(tmp_path, monkeypatch, capsys, diagnostic, reviewer_state, coordinator_configured):
    monkeypatch.setattr(coordinator, "ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "dotenv_values", lambda _: {})
    monkeypatch.setenv("GITHUB_REPO", "acme/demo")
    if coordinator_configured:
        monkeypatch.setenv(coordinator.COORDINATOR_APP_ID_ENV, "456")
        monkeypatch.setenv(coordinator.COORDINATOR_KEY_ENV, "dummy-coordinator-key")
    else:
        monkeypatch.delenv(coordinator.COORDINATOR_APP_ID_ENV, raising=False)
        monkeypatch.delenv(coordinator.COORDINATOR_KEY_ENV, raising=False)
    monkeypatch.delenv(coordinator.APP_ID_ENV, raising=False)
    monkeypatch.delenv(coordinator.KEY_ENV, raising=False)
    for token in coordinator.GH_TOKENS:
        monkeypatch.delenv(token, raising=False)
    if reviewer_state != "pilot":
        monkeypatch.setenv(coordinator.APP_ID_ENV, "123")
    if reviewer_state in {"offline", "ready"}:
        monkeypatch.setenv(coordinator.KEY_ENV, "dummy-reviewer-key")
    args = ["coordinator", "--check-readiness"] if diagnostic else ["coordinator"]
    monkeypatch.setattr(sys, "argv", args)

    calls = []

    def run(*command, **kwargs):
        if command[:2] == ("gh", "api"):
            assert "POST" not in command and "PATCH" not in command
            return {
                "user": "User",
                "repos/acme/demo": "true",
                "repos/acme/demo/planning-statuses":
                    '[{"name":"Backlog","id":1},{"name":"Todo","id":2},{"name":"In progress","id":3},'
                    '{"name":"In review","id":4},{"name":"Done","id":5}]',
                "repos/acme/demo/issues?state=open&per_page=100": "[[]]",
            }[command[2]]
        calls.append(command[1:])
        if command[0] == "git" and command[1:3] == ("remote", "get-url"):
            return "https://github.com/acme/demo.git"
        return ""

    monkeypatch.setattr(coordinator, "run_command", run)
    worktree = Mock(side_effect=lambda: (tmp_path / ".venv").mkdir())
    monkeypatch.setattr(coordinator.Coordinator, "check_worktree", worktree)
    reviewer = Mock()
    coordinator_app = Mock()
    if reviewer_state == "offline":
        reviewer.side_effect = RuntimeError("dummy-reviewer-key")
    monkeypatch.setattr(coordinator.ReviewApp, "check_ready", reviewer)
    monkeypatch.setattr(coordinator.CoordinatorApp, "check_ready", coordinator_app)
    monkeypatch.setattr(
        coordinator.CoordinatorApp,
        "request",
        lambda self, path, method="GET", body=None: [
            {"name": name, "id": status_id}
            for name, status_id in {
                "Backlog": 1, "Todo": 2, "In progress": 3, "In review": 4, "Done": 5,
            }.items()
        ] if path.endswith("/planning-statuses") else [],
    )
    tick = Mock(return_value="Queue checked")
    monkeypatch.setattr(coordinator.Coordinator, "tick", tick)

    ready = reviewer_state in {"pilot", "ready"} and coordinator_configured
    assert coordinator.main() == (0 if ready else 1)
    assert ("login", "status") in calls
    assert ("ls-remote", "--exit-code", "origin", "refs/heads/main") in calls
    worktree.assert_called_once()
    assert tick.call_count == int(ready and not diagnostic)
    assert reviewer.call_count == int(reviewer_state in {"offline", "ready"})
    assert coordinator_app.call_count == int(coordinator_configured)
    output = capsys.readouterr()
    assert (coordinator.PILOT in output.out) == (reviewer_state == "pilot")
    assert ("Ревьюер — ошибка" in output.err) == (reviewer_state in {"partial", "offline"})
    assert "dummy-reviewer-key" not in output.out + output.err
    assert ("Координатор — ошибка" in output.err) == (not coordinator_configured)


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

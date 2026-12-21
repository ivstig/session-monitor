import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from app.scheduler import CoordinatorScheduler


def test_runs_one_coordinator_pass_and_persists_schedule(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", project, "acme/demo")
    now = datetime.now(UTC)
    scheduler.initialize(now)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="Issue #27 passed", stderr="")

    state = scheduler.tick(now, runner=run)

    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command[1:] == ["-m", "app.coordinator"]
    assert "--watch" not in command
    assert kwargs["cwd"] == project
    assert state.running is False
    assert state.last_started is not None
    assert state.last_finished is not None
    assert state.next_run > state.last_finished
    assert state.next_run <= state.last_finished + timedelta(hours=8, seconds=1)
    assert "Issue #27 passed" in state.last_result
    scheduler.tick(now, runner=run)
    assert len(calls) == 1


def test_pause_and_custom_interval_are_persistent(tmp_path: Path):
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", tmp_path, "acme/demo")
    scheduler.initialize(datetime.now(UTC))
    state = scheduler.configure(interval_hours=1, paused=True)
    calls = []

    state = scheduler.tick(runner=lambda *args, **kwargs: calls.append(args))
    assert state.paused
    assert state.interval_hours == 1
    assert not calls

    restarted = CoordinatorScheduler(tmp_path / "monitor.db", tmp_path, "acme/demo")
    restarted.initialize()
    assert restarted.state().paused
    assert restarted.state().interval_hours == 1


@pytest.mark.parametrize("interval", [0, -1, 169, 1.5])
def test_rejects_invalid_interval(tmp_path: Path, interval):
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", tmp_path, "acme/demo")
    scheduler.initialize()

    with pytest.raises(ValueError):
        scheduler.configure(interval_hours=interval)


def test_no_repository_records_skip_without_launching_coordinator(tmp_path: Path):
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", tmp_path, "")
    scheduler.initialize()
    calls = []

    state = scheduler.tick(runner=lambda *args, **kwargs: calls.append(args))

    assert not calls
    assert state.skip_reason == "GITHUB_REPO не настроен."


def test_active_coordinator_is_not_started_again(tmp_path: Path):
    project = tmp_path / "project"
    state_dir = project / ".venv"
    state_dir.mkdir(parents=True)
    lock_path = state_dir / "coordinator-lock.db"
    locked = sqlite3.connect(lock_path, timeout=1)
    locked.execute("BEGIN EXCLUSIVE")
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", project, "acme/demo")
    scheduler.initialize()
    calls = []
    try:
        state = scheduler.tick(runner=lambda *args, **kwargs: calls.append(args))
    finally:
        locked.rollback()
        locked.close()

    assert not calls
    assert state.skip_reason == "Координатор уже работает; этот запуск пропущен."


def test_second_monitor_scheduler_does_not_start_another_coordinator(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    first = CoordinatorScheduler(tmp_path / "monitor.db", project, "acme/demo")
    first.initialize()
    first.lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(first.lock_path, timeout=1)
    lock.execute("BEGIN EXCLUSIVE")
    second = CoordinatorScheduler(tmp_path / "monitor.db", project, "acme/demo")
    calls = []
    try:
        state = second.tick(runner=lambda *args, **kwargs: calls.append(args))
    finally:
        lock.rollback()
        lock.close()

    assert not calls
    assert "Другой Scheduler" in state.skip_reason


def test_monitor_shutdown_terminates_active_coordinator(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    scheduler = CoordinatorScheduler(tmp_path / "monitor.db", project, "acme/demo")
    scheduler.initialize()

    class Process:
        returncode = None

        def __init__(self):
            self.terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15

        def communicate(self):
            scheduler.stop()
            return "stopped by Monitor", ""

    process = Process()
    with patch("app.scheduler.subprocess.Popen", return_value=process):
        state = scheduler.tick()

    assert process.terminated
    assert state.running is False
    assert state.last_result == "stopped by Monitor"

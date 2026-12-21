"""Persistent single-pass scheduling for the local coordinator."""

import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable

from app.process_secrets import redact

DEFAULT_INTERVAL_HOURS = 8
MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 24 * 7
RETRY_ACTIVE_SECONDS = 60
SCHEDULER_POLL_SECONDS = 5


@dataclass(frozen=True)
class ScheduleState:
    interval_hours: int
    paused: bool
    running: bool
    last_started: datetime | None
    last_finished: datetime | None
    next_run: datetime | None
    last_result: str
    skip_reason: str


class CoordinatorScheduler:
    def __init__(self, database_path: Path, project_dir: Path, repo: str):
        self.database_path = database_path
        self.lock_path = project_dir / ".venv" / "coordinator-scheduler-lock.db"
        self.coordinator_lock_path = project_dir / ".venv" / "coordinator-lock.db"
        self.project_dir = project_dir
        self.repo = repo
        self._process: subprocess.Popen | None = None
        self._process_lock = threading.Lock()
        self._stopping = threading.Event()

    def stop(self) -> None:
        """Stop an active coordinator when the Monitor is shutting down."""
        self._stopping.set()
        with self._process_lock:
            process = self._process
        if process is not None and process.poll() is None:
            process.terminate()

    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        with closing(self._connect()) as database, database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_schedule (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    interval_hours INTEGER NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    running INTEGER NOT NULL DEFAULT 0,
                    last_started TEXT,
                    last_finished TEXT,
                    next_run TEXT,
                    last_result TEXT NOT NULL DEFAULT '',
                    skip_reason TEXT NOT NULL DEFAULT ''
                )
            """)
            database.execute(
                """INSERT OR IGNORE INTO coordinator_schedule
                   (id, interval_hours, paused, running, next_run)
                   VALUES (1, ?, 0, 0, ?)""",
                (DEFAULT_INTERVAL_HOURS, now.isoformat()),
            )

    @staticmethod
    def _datetime(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None

    def state(self) -> ScheduleState:
        with closing(self._connect()) as database:
            row = database.execute(
                "SELECT interval_hours, paused, running, last_started, last_finished, "
                "next_run, last_result, skip_reason FROM coordinator_schedule WHERE id = 1"
            ).fetchone()
        if row is None:
            self.initialize()
            return self.state()
        return ScheduleState(
            interval_hours=row["interval_hours"],
            paused=bool(row["paused"]),
            running=bool(row["running"]),
            last_started=self._datetime(row["last_started"]),
            last_finished=self._datetime(row["last_finished"]),
            next_run=self._datetime(row["next_run"]),
            last_result=row["last_result"],
            skip_reason=row["skip_reason"],
        )

    def configure(
        self,
        *,
        interval_hours: int | None = None,
        paused: bool | None = None,
        now: datetime | None = None,
    ) -> ScheduleState:
        now = now or datetime.now(UTC)
        current = self.state()
        interval = current.interval_hours if interval_hours is None else interval_hours
        if type(interval) is not int or not MIN_INTERVAL_HOURS <= interval <= MAX_INTERVAL_HOURS:
            raise ValueError(f"Интервал должен быть целым числом от {MIN_INTERVAL_HOURS} до {MAX_INTERVAL_HOURS} часов.")
        paused_value = current.paused if paused is None else paused
        next_run = current.next_run
        if interval != current.interval_hours:
            anchor = current.last_finished or now
            next_run = anchor + timedelta(hours=interval)
        if not paused_value and (next_run is None or next_run <= now) and not current.running:
            next_run = now
        with closing(self._connect()) as database, database:
            database.execute(
                "UPDATE coordinator_schedule SET interval_hours = ?, paused = ?, next_run = ?, skip_reason = ? WHERE id = 1",
                (interval, int(paused_value), next_run.isoformat() if next_run else None,
                 "" if not paused_value else current.skip_reason),
            )
        return self.state()

    def _coordinator_is_running(self) -> bool:
        if not self.coordinator_lock_path.exists():
            return False
        try:
            database = sqlite3.connect(self.coordinator_lock_path, timeout=0)
            try:
                database.execute("BEGIN EXCLUSIVE")
                database.rollback()
                return False
            finally:
                database.close()
        except sqlite3.OperationalError:
            return True

    def _set_skip(self, reason: str, now: datetime, retry_seconds: int) -> ScheduleState:
        with closing(self._connect()) as database, database:
            row = database.execute(
                "SELECT interval_hours FROM coordinator_schedule WHERE id = 1"
            ).fetchone()
            if row is None:
                return self.state()
            database.execute(
                "UPDATE coordinator_schedule SET skip_reason = ?, next_run = ? WHERE id = 1 AND running = 0",
                (reason, (now + timedelta(seconds=retry_seconds)).isoformat()),
            )
        return self.state()

    def _claim(self, now: datetime) -> bool:
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT interval_hours, paused, running, next_run FROM coordinator_schedule WHERE id = 1"
            ).fetchone()
            if (row is None or row["paused"] or row["running"] or not row["next_run"]
                    or datetime.fromisoformat(row["next_run"]) > now):
                return False
            next_run = now + timedelta(hours=row["interval_hours"])
            database.execute(
                "UPDATE coordinator_schedule SET running = 1, last_started = ?, next_run = ?, "
                "last_result = '', skip_reason = '' WHERE id = 1",
                (now.isoformat(), next_run.isoformat()),
            )
            return True

    def _recover_interrupted(self, now: datetime) -> None:
        with closing(self._connect()) as database, database:
            database.execute(
                "UPDATE coordinator_schedule SET running = 0, next_run = ?, "
                "skip_reason = 'Предыдущий проход прерван; повторю один проход' WHERE id = 1",
                (now.isoformat(),),
            )

    def _finish(self, now: datetime, result: str, exit_code: int) -> ScheduleState:
        state = self.state()
        result = redact(result.strip())[-2000:]
        reason = result if exit_code else ""
        if exit_code == 0 and result and not ("PR:" in result or "Issue #" in result):
            reason = result
        next_run = now + timedelta(hours=state.interval_hours)
        with closing(self._connect()) as database, database:
            database.execute(
                "UPDATE coordinator_schedule SET running = 0, last_finished = ?, next_run = ?, "
                "last_result = ?, skip_reason = ? WHERE id = 1",
                (now.isoformat(), next_run.isoformat(), result, reason),
            )
        return self.state()

    def tick(self, now: datetime | None = None, runner: Callable | None = None) -> ScheduleState:
        now = now or datetime.now(UTC)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            scheduler_lock = sqlite3.connect(self.lock_path, timeout=0)
        except sqlite3.Error:
            return self.state()
        try:
            try:
                scheduler_lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError:
                return self._set_skip("Другой Scheduler уже запускает Координатор.", now, RETRY_ACTIVE_SECONDS)
            state = self.state()
            if state.paused:
                return state
            if state.running:
                if self._coordinator_is_running():
                    return state
                self._recover_interrupted(now)
                state = self.state()
            if state.next_run is None or state.next_run > now:
                return state
            if not self.repo:
                return self._set_skip("GITHUB_REPO не настроен.", now, state.interval_hours * 3600)
            if self._coordinator_is_running():
                return self._set_skip("Координатор уже работает; этот запуск пропущен.", now, RETRY_ACTIVE_SECONDS)
            if not self._claim(now):
                return self.state()
            command = [sys.executable, "-m", "app.coordinator"]
            try:
                kwargs = {
                    "cwd": self.project_dir,
                    "env": os.environ.copy(),
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "errors": "replace",
                }
                if runner is not None:
                    completed = runner(
                        command, cwd=self.project_dir, env=kwargs["env"],
                        capture_output=True, text=True, errors="replace",
                    )
                    output = "\n".join(
                        part for part in (completed.stdout, completed.stderr) if part
                    )
                    return self._finish(datetime.now(UTC), output, completed.returncode)
                process = subprocess.Popen(command, **kwargs)
                with self._process_lock:
                    self._process = process
                if self._stopping.is_set() and process.poll() is None:
                    process.terminate()
                stdout, stderr = process.communicate()
                output = "\n".join(part for part in (stdout, stderr) if part)
                return self._finish(datetime.now(UTC), output, process.returncode or 0)
            except OSError as error:
                return self._finish(datetime.now(UTC), str(error), 1)
            finally:
                with self._process_lock:
                    self._process = None
        finally:
            scheduler_lock.rollback()
            scheduler_lock.close()


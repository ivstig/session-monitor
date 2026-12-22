"""Durable checkpoints for interrupted coordinator runs."""

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

MAX_RECOVERY_ATTEMPTS = 3
RECOVERY_BACKOFF_SECONDS = (60, 300, 900)
MERGE_PENDING = "merge-pending"
MERGE_CONFIRMED = "merge-confirmed"
MERGE_PHASES = (MERGE_PENDING, MERGE_CONFIRMED)
REVIEW_PUBLICATION_PREFIX = "review-publishing:"
MERGE_CONFIRMATION_TIMEOUT_SECONDS = sum(RECOVERY_BACKOFF_SECONDS[:MAX_RECOVERY_ATTEMPTS - 1])


@dataclass(frozen=True)
class RunCheckpoint:
    issue: int
    stage: str
    phase: str
    attempts: int
    retry_at: float | None
    reason: str
    branch: str
    worktree: str
    pr_url: str
    pending_comment: str
    updated_at: float

    @property
    def review_publication_pending(self) -> bool:
        return self.phase.startswith(REVIEW_PUBLICATION_PREFIX)

    @property
    def merge_confirmation_expired(self) -> bool:
        return self.phase in MERGE_PHASES and time.time() >= self.updated_at + MERGE_CONFIRMATION_TIMEOUT_SECONDS

    @property
    def retry_due(self) -> bool:
        return self.retry_at is not None and self.retry_at <= time.time()

    @property
    def exhausted(self) -> bool:
        return self.attempts >= MAX_RECOVERY_ATTEMPTS


class RunStateStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        database = sqlite3.connect(self.path, timeout=10)
        database.execute("""
            CREATE TABLE IF NOT EXISTS coordinator_runs (
                issue INTEGER PRIMARY KEY,
                stage TEXT NOT NULL,
                phase TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL,
                reason TEXT NOT NULL DEFAULT '',
                branch TEXT NOT NULL,
                worktree TEXT NOT NULL,
                pr_url TEXT NOT NULL DEFAULT '',
                pending_comment TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            )
        """)
        database.execute("""
            CREATE TABLE IF NOT EXISTS coordinator_merges (
                issue INTEGER PRIMARY KEY,
                head TEXT NOT NULL,
                squash_sha TEXT NOT NULL DEFAULT ''
            )
        """)
        database.execute("""
            CREATE TABLE IF NOT EXISTS coordinator_review_rounds (
                issue INTEGER PRIMARY KEY,
                baseline INTEGER NOT NULL
            )
        """)
        database.execute("""
            CREATE TABLE IF NOT EXISTS coordinator_published_review_rounds (
                issue INTEGER NOT NULL,
                review_id INTEGER NOT NULL,
                PRIMARY KEY (issue, review_id)
            )
        """)
        database.execute("""
            CREATE TABLE IF NOT EXISTS coordinator_review_limits (
                issue INTEGER PRIMARY KEY,
                confirmed INTEGER NOT NULL
            )
        """)
        return database

    @contextmanager
    def _session(self):
        database = self._connect()
        try:
            yield database
            database.commit()
        except Exception:
            database.rollback()
            raise
        finally:
            database.close()

    def get(self, issue: int) -> RunCheckpoint | None:
        with self._session() as database:
            row = database.execute(
                "SELECT issue, stage, phase, attempts, retry_at, reason, branch, worktree, pr_url, "
                "pending_comment, updated_at "
                "FROM coordinator_runs WHERE issue = ?", (issue,),
            ).fetchone()
        return RunCheckpoint(*row) if row else None

    def start(self, issue: int, stage: str, branch: str, worktree: Path, *, pr_url: str = "") -> RunCheckpoint:
        now = time.time()
        with self._session() as database:
            database.execute(
                "INSERT OR IGNORE INTO coordinator_runs "
                "(issue, stage, phase, branch, worktree, updated_at) VALUES (?, ?, 'started', ?, ?, ?)",
                (issue, stage, branch, str(worktree), now),
            )
            database.execute(
                "UPDATE coordinator_runs SET stage = ?, updated_at = ?, "
                "pr_url = COALESCE(NULLIF(?, ''), pr_url) WHERE issue = ?",
                (stage, now, pr_url, issue),
            )
        checkpoint = self.get(issue)
        if checkpoint is None:
            raise RuntimeError(f"Не удалось сохранить состояние Issue #{issue}.")
        return checkpoint

    def pending_merges(self) -> list[int]:
        with self._session() as database:
            return [row[0] for row in database.execute(
                "SELECT issue FROM coordinator_runs WHERE phase IN (?, ?) ORDER BY issue", MERGE_PHASES,
            )]

    def save_merge(self, issue: int, head: str, squash_sha: str = "") -> None:
        with self._session() as database:
            database.execute(
                "INSERT OR REPLACE INTO coordinator_merges VALUES (?, ?, ?)", (issue, head, squash_sha),
            )
            database.execute(
                "UPDATE coordinator_runs SET phase = ?, updated_at = ? WHERE issue = ?",
                (MERGE_CONFIRMED if squash_sha else MERGE_PENDING, time.time(), issue),
            )

    def merge_commits(self, issue: int) -> tuple[str, str] | None:
        with self._session() as database:
            return database.execute(
                "SELECT head, squash_sha FROM coordinator_merges WHERE issue = ?", (issue,),
            ).fetchone()

    def record_review_rounds(self, issue: int, review_ids: list[int]) -> int:
        with self._session() as database:
            database.executemany(
                "INSERT OR IGNORE INTO coordinator_published_review_rounds VALUES (?, ?)",
                ((issue, review_id) for review_id in review_ids),
            )
            return database.execute(
                "SELECT COUNT(*) FROM coordinator_published_review_rounds WHERE issue = ?", (issue,),
            ).fetchone()[0]

    def review_round_baseline(self, issue: int) -> int:
        with self._session() as database:
            row = database.execute(
                "SELECT baseline FROM coordinator_review_rounds WHERE issue = ?", (issue,),
            ).fetchone()
        return row[0] if row else 0

    def reset_review_rounds(self, issue: int, baseline: int) -> None:
        with self._session() as database:
            database.execute(
                "INSERT OR REPLACE INTO coordinator_review_rounds VALUES (?, ?)", (issue, baseline),
            )
            database.execute("DELETE FROM coordinator_review_limits WHERE issue = ?", (issue,))

    def review_limit(self, issue: int) -> bool | None:
        with self._session() as database:
            row = database.execute(
                "SELECT confirmed FROM coordinator_review_limits WHERE issue = ?", (issue,),
            ).fetchone()
        return bool(row[0]) if row else None

    def save_review_limit(self, issue: int, *, confirmed: bool) -> None:
        with self._session() as database:
            database.execute(
                "INSERT OR REPLACE INTO coordinator_review_limits VALUES (?, ?)", (issue, confirmed),
            )

    def reject_merge(self, issue: int) -> None:
        with self._session() as database:
            database.execute("DELETE FROM coordinator_merges WHERE issue = ?", (issue,))
            database.execute(
                "UPDATE coordinator_runs SET phase = 'review', updated_at = ? WHERE issue = ?",
                (time.time(), issue),
            )

    def checkpoint(self, issue: int, phase: str, *, pr_url: str | None = None) -> None:
        with self._session() as database:
            if pr_url is None:
                database.execute(
                    "UPDATE coordinator_runs SET phase = ?, updated_at = ? WHERE issue = ?",
                    (phase, time.time(), issue),
                )
            else:
                database.execute(
                    "UPDATE coordinator_runs SET phase = ?, pr_url = ?, updated_at = ? WHERE issue = ?",
                    (phase, pr_url, time.time(), issue),
                )

    def record_failure(self, issue: int, stage: str, reason: str, *, now: float | None = None) -> RunCheckpoint:
        now = time.time() if now is None else now
        with self._session() as database:
            row = database.execute(
                "SELECT attempts, branch, worktree, phase, pr_url FROM coordinator_runs WHERE issue = ?",
                (issue,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Не найдено состояние запуска Issue #{issue}.")
            attempts, branch, worktree, phase, pr_url = row
            attempts += 1
            retry_at = None if attempts >= MAX_RECOVERY_ATTEMPTS else now + RECOVERY_BACKOFF_SECONDS[attempts - 1]
            comment = (
                f"<!-- session-monitor-recovery:{issue}:{attempts} -->\n"
                f"Сбой Координатора на этапе `{stage}`. Попытка {attempts}/{MAX_RECOVERY_ATTEMPTS}.\n\n"
                f"Причина: {reason}\n\n"
                f"Состояние: фаза `{phase}`, worktree `{worktree}`, ветка `{branch}`.\n"
                f"PR: {pr_url or 'ещё не создан'}.\n\n"
                + ("Нужен оператор: лимит повторов исчерпан; проверь сохранённый worktree и возобнови задачу." if retry_at is None
                   else f"Координатор повторит задачу после {datetime.fromtimestamp(retry_at, UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}.")
            )
            database.execute(
                "UPDATE coordinator_runs SET stage = ?, attempts = ?, retry_at = ?, reason = ?, "
                "pending_comment = ?, updated_at = ? WHERE issue = ?",
                (stage, attempts, retry_at, reason, comment, now, issue),
            )
        checkpoint = self.get(issue)
        if checkpoint is None:
            raise RuntimeError(f"Не удалось сохранить ошибку Issue #{issue}.")
        return checkpoint

    def clear_pending_comment(self, issue: int) -> None:
        with self._session() as database:
            database.execute(
                "UPDATE coordinator_runs SET pending_comment = '', updated_at = ? WHERE issue = ?",
                (time.time(), issue),
            )

    def reset_after_operator_action(self, issue: int, stage: str) -> None:
        with self._session() as database:
            database.execute(
                "UPDATE coordinator_runs SET stage = ?, attempts = 0, retry_at = NULL, reason = '', "
                "pending_comment = '', updated_at = ? WHERE issue = ?",
                (stage, time.time(), issue),
            )

    def clear(self, issue: int) -> None:
        with self._session() as database:
            database.execute("DELETE FROM coordinator_runs WHERE issue = ?", (issue,))
            database.execute("DELETE FROM coordinator_merges WHERE issue = ?", (issue,))

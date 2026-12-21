import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.parser import Session

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    cwd TEXT NOT NULL,
    last_activity TEXT NOT NULL,
    what_happened TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('waiting', 'running', 'done', 'idle')),
    input_text TEXT NOT NULL,
    waiting_since TEXT,
    file_mtime_ns INTEGER NOT NULL,
    waiting_request_line INTEGER
);
CREATE TABLE IF NOT EXISTS manual_overrides (
    session_id TEXT PRIMARY KEY,
    overridden_status TEXT NOT NULL CHECK (overridden_status = 'done'),
    file_mtime_at_override INTEGER NOT NULL
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            columns = connection.execute("PRAGMA table_info(sessions)").fetchall()
            if not any(column["name"] == "waiting_request_line" for column in columns):
                connection.execute("ALTER TABLE sessions ADD COLUMN waiting_request_line INTEGER")

    def replace_sessions(self, sessions: list[Session]) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous_waits = {
                (row["session_id"], row["waiting_request_line"], row["input_text"]): row["waiting_since"]
                for row in connection.execute(
                    """
                    SELECT session_id, waiting_request_line, input_text, waiting_since
                    FROM sessions
                    WHERE waiting_request_line IS NOT NULL AND waiting_since IS NOT NULL
                    """
                )
            }
            connection.execute("DELETE FROM sessions")
            connection.executemany(
                """
                INSERT INTO sessions (
                    session_id, title, cwd, last_activity, what_happened, status,
                    input_text, waiting_since, file_mtime_ns, waiting_request_line
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        session.session_id,
                        session.title,
                        session.cwd,
                        session.last_activity.isoformat(),
                        session.what_happened,
                        session.status,
                        session.input_text,
                        previous_waits.get(
                            (session.session_id, session.waiting_request_line, session.input_text),
                            session.waiting_since.isoformat() if session.waiting_since else None,
                        ),
                        session.file_mtime_ns,
                        session.waiting_request_line,
                    )
                    for session in sessions
                ),
            )
            connection.execute(
                """
                DELETE FROM manual_overrides
                WHERE EXISTS (
                    SELECT 1 FROM sessions
                    WHERE sessions.session_id = manual_overrides.session_id
                      AND sessions.file_mtime_ns > manual_overrides.file_mtime_at_override
                )
                """
            )

    def list_sessions(self) -> list[Session]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT s.session_id, s.title, s.cwd, s.last_activity,
                       CASE WHEN o.session_id IS NULL THEN s.what_happened
                            ELSE 'Отмечено: не требует ответа' END AS what_happened,
                       COALESCE(o.overridden_status, s.status) AS status,
                       CASE WHEN o.session_id IS NULL THEN s.input_text ELSE '' END AS input_text,
                       CASE WHEN o.session_id IS NULL THEN s.waiting_since END AS waiting_since,
                       s.file_mtime_ns,
                       CASE WHEN o.session_id IS NULL THEN s.waiting_request_line END
                           AS waiting_request_line
                FROM sessions s
                LEFT JOIN manual_overrides o ON s.session_id = o.session_id
                ORDER BY s.last_activity DESC, s.session_id
                """
            ).fetchall()

        sessions = []
        for row in rows:
            values = dict(row)
            values["last_activity"] = datetime.fromisoformat(values["last_activity"])
            if values["waiting_since"] is not None:
                values["waiting_since"] = datetime.fromisoformat(values["waiting_since"])
            sessions.append(Session(**values))
        return sessions

    def dismiss(self, session_id: str, expected_mtime: int | None = None) -> str:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session = connection.execute(
                "SELECT status, file_mtime_ns FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if session is None:
                return "missing"
            mtime = session["file_mtime_ns"]
            if expected_mtime is not None and mtime != expected_mtime:
                return "changed"
            if session["status"] != "waiting":
                override = connection.execute(
                    "SELECT 1 FROM manual_overrides WHERE session_id = ?", (session_id,)
                ).fetchone()
                return "done" if override is not None else "changed"

            connection.execute(
                """
                INSERT INTO manual_overrides (session_id, overridden_status, file_mtime_at_override)
                VALUES (?, 'done', ?)
                ON CONFLICT(session_id) DO NOTHING
                """,
                (session_id, mtime),
            )
            return "done"

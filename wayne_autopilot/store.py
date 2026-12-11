"""Transactional SQLite store for persistent, recoverable goal schedules."""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .models import Goal

_CADENCES = {"once": None, "daily": timedelta(days=1), "weekly": timedelta(days=7)}
_REDACT_PATTERNS = (
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*([^\s,;]+)"),
)


def _now(value: datetime | str | None = None) -> datetime:
    if value is None:
        parsed = datetime.now(UTC)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("Horário inválido.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime | str | None = None) -> str:
    return _now(value).isoformat(timespec="seconds")


def _redact(value: str, limit: int) -> str:
    text = str(value or "")
    for pattern in _REDACT_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda match: match.group(1) + "=[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    return text.strip()[:limit]


class GoalStore:
    """SQLite persistence with atomic claims and bounded retry behaviour."""

    MAX_TITLE = 160
    MAX_OBJECTIVE = 4000
    MAX_RESULT = 6000
    MAX_ERROR = 1000
    MAX_FAILURES = 3

    def __init__(self, database_path: Path | str) -> None:
        raw_path = str(database_path)
        self._shared_memory = raw_path == ":memory:"
        self._anchor_connection: sqlite3.Connection | None = None
        if self._shared_memory:
            # Each plain ":memory:" connection owns a different database. Use a
            # named shared-cache URI and keep one anchor alive across operations.
            self.database_path = (
                f"file:wayne-autopilot-{uuid.uuid4().hex}?mode=memory&cache=shared"
            )
            self._anchor_connection = sqlite3.connect(
                self.database_path,
                uri=True,
                timeout=10,
                isolation_level=None,
            )
            self._anchor_connection.execute("PRAGMA foreign_keys = ON")
            self._anchor_connection.execute("PRAGMA busy_timeout = 10000")
        else:
            self.database_path = raw_path
            Path(self.database_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.database_path,
            uri=self._shared_memory,
            timeout=10,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS autopilot_goals (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    cadence TEXT NOT NULL CHECK(cadence IN ('once','daily','weekly')),
                    status TEXT NOT NULL CHECK(status IN ('ACTIVE','PAUSED','RUNNING','COMPLETED')),
                    next_run_at TEXT,
                    last_run_at TEXT,
                    lease_until TEXT,
                    active_run_id INTEGER,
                    run_count INTEGER NOT NULL DEFAULT 0,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    last_result TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS autopilot_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal_id TEXT NOT NULL REFERENCES autopilot_goals(id) ON DELETE CASCADE,
                    status TEXT NOT NULL CHECK(status IN ('RUNNING','COMPLETED','FAILED','ABANDONED')),
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    result TEXT,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_autopilot_due
                    ON autopilot_goals(status, next_run_at);
                CREATE INDEX IF NOT EXISTS idx_autopilot_runs_goal
                    ON autopilot_runs(goal_id, started_at DESC);
                """
            )

    @staticmethod
    def _to_goal(row: sqlite3.Row | None) -> Goal | None:
        if row is None:
            return None
        return Goal(
            id=row["id"],
            title=row["title"],
            objective=row["objective"],
            cadence=row["cadence"],
            status=row["status"],
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            run_count=int(row["run_count"]),
            failed_attempts=int(row["failed_attempts"]),
            last_result=row["last_result"],
            last_error=row["last_error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            active_run_id=row["active_run_id"],
        )

    def add_goal(
        self,
        title: str,
        objective: str,
        cadence: str = "daily",
        first_run_at: datetime | str | None = None,
        now: datetime | str | None = None,
    ) -> Goal:
        clean_title = str(title).strip()
        clean_objective = str(objective).strip()
        cadence = str(cadence).strip().lower()
        if not clean_title or len(clean_title) > self.MAX_TITLE:
            raise ValueError("O título precisa ter entre 1 e 160 caracteres.")
        if not clean_objective or len(clean_objective) > self.MAX_OBJECTIVE:
            raise ValueError("O objetivo precisa ter entre 1 e 4.000 caracteres.")
        if cadence not in _CADENCES:
            raise ValueError("Cadência inválida. Use once, daily ou weekly.")
        created = _iso(now)
        next_run = _iso(first_run_at if first_run_at is not None else now)
        goal_id = str(uuid.uuid4())
        with self._transaction() as connection:
            connection.execute(
                """INSERT INTO autopilot_goals
                (id,title,objective,cadence,status,next_run_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (goal_id, clean_title, clean_objective, cadence, "ACTIVE", next_run, created, created),
            )
            row = connection.execute(
                "SELECT * FROM autopilot_goals WHERE id = ?", (goal_id,)
            ).fetchone()
        goal = self._to_goal(row)
        assert goal is not None
        return goal

    def get_goal(self, goal_id: str) -> Goal | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM autopilot_goals WHERE id = ?", (str(goal_id),)
            ).fetchone()
        return self._to_goal(row)

    def list_goals(self, limit: int = 50, include_completed: bool = True) -> list[Goal]:
        safe_limit = max(1, min(int(limit), 100))
        clause = "" if include_completed else "WHERE status != 'COMPLETED'"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM autopilot_goals {clause} ORDER BY updated_at DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        return [goal for row in rows if (goal := self._to_goal(row)) is not None]

    def summary(self) -> dict[str, int]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS total FROM autopilot_goals GROUP BY status"
            ).fetchall()
        result = {"ACTIVE": 0, "PAUSED": 0, "RUNNING": 0, "COMPLETED": 0}
        result.update({row["status"]: int(row["total"]) for row in rows})
        return result

    def pause_goal(self, goal_id: str, now: datetime | str | None = None) -> bool:
        timestamp = _iso(now)
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE autopilot_goals SET status='PAUSED', lease_until=NULL,
                active_run_id=NULL, updated_at=?
                WHERE id=? AND status='ACTIVE'""",
                (timestamp, str(goal_id)),
            )
            return cursor.rowcount == 1

    def resume_goal(self, goal_id: str, now: datetime | str | None = None) -> bool:
        timestamp = _iso(now)
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE autopilot_goals SET status='ACTIVE', next_run_at=?,
                failed_attempts=0, last_error=NULL, updated_at=?
                WHERE id=? AND status='PAUSED'""",
                (timestamp, timestamp, str(goal_id)),
            )
            return cursor.rowcount == 1

    def schedule_now(self, goal_id: str, now: datetime | str | None = None) -> bool:
        timestamp = _iso(now)
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE autopilot_goals SET next_run_at=?, updated_at=?
                WHERE id=? AND status='ACTIVE'""",
                (timestamp, timestamp, str(goal_id)),
            )
            return cursor.rowcount == 1

    def claim_due(
        self,
        now: datetime | str | None = None,
        lease_seconds: int = 300,
    ) -> tuple[Goal, int] | None:
        current = _now(now)
        timestamp = _iso(current)
        lease = _iso(current + timedelta(seconds=max(30, min(int(lease_seconds), 3600))))
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT * FROM autopilot_goals
                WHERE (status='ACTIVE' AND next_run_at IS NOT NULL AND next_run_at <= ?)
                   OR (status='RUNNING' AND lease_until IS NOT NULL AND lease_until <= ?)
                ORDER BY COALESCE(next_run_at, lease_until) ASC LIMIT 1""",
                (timestamp, timestamp),
            ).fetchone()
            if row is None:
                return None

            failed_attempts = int(row["failed_attempts"])
            if row["status"] == "RUNNING":
                failed_attempts += 1
                if row["active_run_id"] is not None:
                    connection.execute(
                        """UPDATE autopilot_runs SET status='ABANDONED', finished_at=?,
                        error='lease_expired' WHERE id=? AND status='RUNNING'""",
                        (timestamp, row["active_run_id"]),
                    )
                if failed_attempts >= self.MAX_FAILURES:
                    connection.execute(
                        """UPDATE autopilot_goals SET status='PAUSED', failed_attempts=?,
                        active_run_id=NULL, lease_until=NULL, last_error='lease_expired',
                        updated_at=? WHERE id=?""",
                        (failed_attempts, timestamp, row["id"]),
                    )
                    return None

            cursor = connection.execute(
                """INSERT INTO autopilot_runs (goal_id,status,started_at)
                VALUES (?,'RUNNING',?)""",
                (row["id"], timestamp),
            )
            run_id = int(cursor.lastrowid)
            connection.execute(
                """UPDATE autopilot_goals SET status='RUNNING', lease_until=?,
                active_run_id=?, failed_attempts=?, updated_at=? WHERE id=?""",
                (lease, run_id, failed_attempts, timestamp, row["id"]),
            )
            claimed = connection.execute(
                "SELECT * FROM autopilot_goals WHERE id=?", (row["id"],)
            ).fetchone()
        goal = self._to_goal(claimed)
        assert goal is not None
        return goal, run_id

    def complete(
        self,
        goal_id: str,
        run_id: int,
        result: str,
        now: datetime | str | None = None,
    ) -> bool:
        timestamp = _iso(now)
        clean_result = _redact(result, self.MAX_RESULT)
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT cadence FROM autopilot_goals
                WHERE id=? AND status='RUNNING' AND active_run_id=?""",
                (str(goal_id), int(run_id)),
            ).fetchone()
            if row is None:
                return False
            interval = _CADENCES[row["cadence"]]
            next_run = _iso(_now(timestamp) + interval) if interval else None
            status = "ACTIVE" if interval else "COMPLETED"
            cursor = connection.execute(
                """UPDATE autopilot_runs SET status='COMPLETED', finished_at=?, result=?
                WHERE id=? AND status='RUNNING'""",
                (timestamp, clean_result, int(run_id)),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """UPDATE autopilot_goals SET status=?, next_run_at=?, last_run_at=?,
                lease_until=NULL, active_run_id=NULL, run_count=run_count+1,
                failed_attempts=0, last_result=?, last_error=NULL, updated_at=?
                WHERE id=? AND status='RUNNING' AND active_run_id=?""",
                (status, next_run, timestamp, clean_result, timestamp, str(goal_id), int(run_id)),
            )
            return True

    def fail(
        self,
        goal_id: str,
        run_id: int,
        error: str,
        now: datetime | str | None = None,
    ) -> bool:
        current = _now(now)
        timestamp = _iso(current)
        clean_error = _redact(error, self.MAX_ERROR) or "autopilot_run_failed"
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT cadence,failed_attempts FROM autopilot_goals
                WHERE id=? AND status='RUNNING' AND active_run_id=?""",
                (str(goal_id), int(run_id)),
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["failed_attempts"]) + 1
            paused = attempts >= self.MAX_FAILURES
            delay = min(300 * (2 ** (attempts - 1)), 3600)
            next_run = _iso(current + timedelta(seconds=delay))
            status = "PAUSED" if paused else "ACTIVE"
            connection.execute(
                """UPDATE autopilot_runs SET status='FAILED', finished_at=?, error=?
                WHERE id=? AND status='RUNNING'""",
                (timestamp, clean_error, int(run_id)),
            )
            connection.execute(
                """UPDATE autopilot_goals SET status=?, next_run_at=?, last_run_at=?,
                lease_until=NULL, active_run_id=NULL, failed_attempts=?, last_error=?, updated_at=?
                WHERE id=? AND status='RUNNING' AND active_run_id=?""",
                (status, next_run, timestamp, attempts, clean_error, timestamp, str(goal_id), int(run_id)),
            )
            return True

    def run_history(self, goal_id: str, limit: int = 10) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT id,status,started_at,finished_at,result,error FROM autopilot_runs
                WHERE goal_id=? ORDER BY id DESC LIMIT ?""",
                (str(goal_id), max(1, min(int(limit), 50))),
            ).fetchall()
        return [dict(row) for row in rows]

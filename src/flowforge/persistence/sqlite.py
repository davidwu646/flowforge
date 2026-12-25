"""Standard-library SQLite adapters for repositories and the outbox."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from ..domain.enums import RunStatus
from ..domain.errors import ValidationError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ._utils import (
    build_outbox_event,
    clone_event,
    clone_run,
    clone_workflow,
    failure_backoff,
    lease_until,
    normalize_status,
    normalize_time_filter,
    validate_expected_version,
    validate_pagination,
    validate_seconds,
)
from .errors import (
    DuplicateRecordError,
    PersistenceError,
    RecordNotFoundError,
    VersionConflictError,
)
from .models import OutboxEvent, ensure_utc, format_utc

_MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """
            CREATE TABLE workflows (
                workflow_id TEXT PRIMARY KEY,
                definition JSON NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                run_json JSON NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_runs_workflow_id ON runs (workflow_id)",
            "CREATE INDEX idx_runs_status ON runs (status)",
            "CREATE INDEX idx_runs_started_at ON runs (started_at)",
            """
            CREATE TABLE outbox_events (
                id TEXT PRIMARY KEY,
                aggregate TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload JSON NOT NULL,
                created_at TEXT NOT NULL,
                published_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                next_attempt_at TEXT
            )
            """,
            """
            CREATE INDEX idx_outbox_pending
            ON outbox_events (published_at, next_attempt_at, created_at)
            """,
        ),
    ),
)


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


class SQLiteDatabase:
    """SQLite connection wrapper with schema migrations and transactions."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = RLock()
        self._depth = 0
        self._closed = False
        self._connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            timeout=30.0,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._migrate()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    @property
    def schema_version(self) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()
            return int(row["version"])

    def _migrate(self) -> None:
        with self.transaction():
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                int(row["version"])
                for row in self._connection.execute(
                    "SELECT version FROM schema_migrations"
                )
            }
            for version, statements in _MIGRATIONS:
                if version in applied:
                    continue
                for statement in statements:
                    self._connection.execute(statement)
                self._connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, format_utc(datetime.now(timezone.utc))),
                )

    @contextmanager
    def transaction(self) -> Iterator[SQLiteDatabase]:
        """Run a block atomically; nested calls join the outer transaction."""

        with self._lock:
            if self._closed:
                raise PersistenceError("SQLite database is closed")
            if self._depth == 0:
                self._connection.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._connection.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if self._depth == 0:
                    try:
                        self._connection.execute("COMMIT")
                    except Exception:
                        self._connection.execute("ROLLBACK")
                        raise

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> SQLiteDatabase:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class SQLiteWorkflowRepository:
    """SQLite implementation of :class:`WorkflowRepository`."""

    def __init__(self, database: SQLiteDatabase | str | Path = ":memory:") -> None:
        self.db = (
            database
            if isinstance(database, SQLiteDatabase)
            else SQLiteDatabase(database)
        )

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT definition FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
        if row is None:
            return None
        return WorkflowDefinition.from_dict(json.loads(row["definition"]))

    def get_version(self, workflow_id: str) -> int | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT version FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
        return int(row["version"]) if row is not None else None

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT definition, version FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
        if row is None:
            return None
        workflow = WorkflowDefinition.from_dict(json.loads(row["definition"]))
        return workflow, int(row["version"])

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_workflow(workflow)
        definition_json = _json_dumps(isolated.to_dict())
        updated_at = format_utc(datetime.now(timezone.utc))
        with self.db.transaction():
            row = self.db._connection.execute(
                "SELECT version FROM workflows WHERE workflow_id = ?",
                (isolated.id,),
            ).fetchone()
            actual = int(row["version"]) if row is not None else 0
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    isolated.id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="workflows",
                )
            new_version = actual + 1
            if row is None:
                self.db._connection.execute(
                    """
                    INSERT INTO workflows
                        (workflow_id, definition, version, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (isolated.id, definition_json, new_version, updated_at),
                )
            else:
                cursor = self.db._connection.execute(
                    """
                    UPDATE workflows
                    SET definition = ?, version = ?, updated_at = ?
                    WHERE workflow_id = ? AND version = ?
                    """,
                    (definition_json, new_version, updated_at, isolated.id, actual),
                )
                if cursor.rowcount != 1:
                    raise VersionConflictError(
                        isolated.id,
                        expected_version=expected if expected is not None else actual,
                        actual_version=actual,
                        repository="workflows",
                    )
            return new_version

    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = validate_expected_version(expected_version)
        with self.db.transaction():
            row = self.db._connection.execute(
                "SELECT version FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if row is None:
                return False
            actual = int(row["version"])
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    workflow_id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="workflows",
                )
            self.db._connection.execute(
                "DELETE FROM workflows WHERE workflow_id = ? AND version = ?",
                (workflow_id, actual),
            )
            return True

    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        with self.db._lock:
            rows = self.db._connection.execute(
                """
                SELECT definition FROM workflows
                ORDER BY workflow_id ASC
                LIMIT ? OFFSET ?
                """,
                (normalized_limit, normalized_offset),
            ).fetchall()
        return [
            WorkflowDefinition.from_dict(json.loads(row["definition"])) for row in rows
        ]

    def count(self) -> int:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT COUNT(*) AS total FROM workflows"
            ).fetchone()
        return int(row["total"])


class SQLiteRunRepository:
    """SQLite implementation of :class:`RunRepository`."""

    def __init__(self, database: SQLiteDatabase | str | Path = ":memory:") -> None:
        self.db = (
            database
            if isinstance(database, SQLiteDatabase)
            else SQLiteDatabase(database)
        )

    def get(self, run_id: str) -> WorkflowRun | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT run_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return WorkflowRun.from_dict(json.loads(row["run_json"]))

    def get_version(self, run_id: str) -> int | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT version FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row["version"]) if row is not None else None

    def get_with_version(self, run_id: str) -> tuple[WorkflowRun, int] | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT run_json, version FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        run = WorkflowRun.from_dict(json.loads(row["run_json"]))
        return run, int(row["version"])

    def _save_in_transaction(
        self,
        run: WorkflowRun,
        expected: int | None,
    ) -> int:
        run_json = _json_dumps(run.to_dict())
        updated_at = format_utc(datetime.now(timezone.utc))
        row = self.db._connection.execute(
            "SELECT version FROM runs WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()
        actual = int(row["version"]) if row is not None else 0
        if expected is not None and expected != actual:
            raise VersionConflictError(
                run.run_id,
                expected_version=expected,
                actual_version=actual,
                repository="runs",
            )
        new_version = actual + 1
        values = (
            run.workflow_id,
            run.status.value,
            format_utc(run.started_at),
            format_utc(run.finished_at),
            run_json,
            new_version,
            updated_at,
        )
        if row is None:
            self.db._connection.execute(
                """
                INSERT INTO runs
                    (workflow_id, status, started_at, finished_at, run_json,
                     version, updated_at, run_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*values, run.run_id),
            )
        else:
            cursor = self.db._connection.execute(
                """
                UPDATE runs
                SET workflow_id = ?, status = ?, started_at = ?,
                    finished_at = ?, run_json = ?, version = ?, updated_at = ?
                WHERE run_id = ? AND version = ?
                """,
                (*values, run.run_id, actual),
            )
            if cursor.rowcount != 1:
                raise VersionConflictError(
                    run.run_id,
                    expected_version=expected if expected is not None else actual,
                    actual_version=actual,
                    repository="runs",
                )
        return new_version

    def save(
        self,
        run: WorkflowRun,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_run(run)
        with self.db.transaction():
            return self._save_in_transaction(isolated, expected)

    def save_run_with_events(
        self,
        run: WorkflowRun,
        events: Sequence[OutboxEvent],
        *,
        expected_version: int | None = None,
    ) -> int:
        """Atomically persist a run and enqueue its outbox events."""

        expected = validate_expected_version(expected_version)
        isolated = clone_run(run)
        prepared: list[OutboxEvent] = []
        for event in events:
            if not isinstance(event, OutboxEvent):
                raise ValidationError(
                    "events must contain OutboxEvent instances",
                    details={"value_type": type(event).__name__},
                )
            prepared.append(clone_event(event))
        with self.db.transaction():
            version = self._save_in_transaction(isolated, expected)
            for event in prepared:
                try:
                    _insert_outbox(self.db._connection, event)
                except sqlite3.IntegrityError as exc:
                    raise DuplicateRecordError(event.id, collection="outbox") from exc
            return version

    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = validate_expected_version(expected_version)
        with self.db.transaction():
            row = self.db._connection.execute(
                "SELECT version FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return False
            actual = int(row["version"])
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    run_id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="runs",
                )
            self.db._connection.execute(
                "DELETE FROM runs WHERE run_id = ? AND version = ?",
                (run_id, actual),
            )
            return True

    def _where(
        self,
        *,
        workflow_id: str | None,
        status: RunStatus | str | None,
        started_after: datetime | None,
        started_before: datetime | None,
        finished_after: datetime | None,
        finished_before: datetime | None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workflow_id is not None:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        normalized_status = normalize_status(status)
        if normalized_status is not None:
            clauses.append("status = ?")
            params.append(normalized_status.value)
        for column, operator, value, field_name in (
            ("started_at", ">=", started_after, "started_after"),
            ("started_at", "<=", started_before, "started_before"),
            ("finished_at", ">=", finished_after, "finished_after"),
            ("finished_at", "<=", finished_before, "finished_before"),
        ):
            normalized_time = normalize_time_filter(value, field_name=field_name)
            if normalized_time is not None:
                clauses.append(f"{column} {operator} ?")
                params.append(format_utc(normalized_time))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def list(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[WorkflowRun]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        where, params = self._where(
            workflow_id=workflow_id,
            status=status,
            started_after=started_after,
            started_before=started_before,
            finished_after=finished_after,
            finished_before=finished_before,
        )
        query = (
            "SELECT run_json FROM runs"
            + where
            + " ORDER BY (started_at IS NULL) ASC, started_at DESC, run_id DESC"
            + " LIMIT ? OFFSET ?"
        )
        with self.db._lock:
            rows = self.db._connection.execute(
                query,
                (*params, normalized_limit, normalized_offset),
            ).fetchall()
        return [WorkflowRun.from_dict(json.loads(row["run_json"])) for row in rows]

    def count(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
    ) -> int:
        where, params = self._where(
            workflow_id=workflow_id,
            status=status,
            started_after=started_after,
            started_before=started_before,
            finished_after=finished_after,
            finished_before=finished_before,
        )
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT COUNT(*) AS total FROM runs" + where,
                params,
            ).fetchone()
        return int(row["total"])


def _insert_outbox(connection: sqlite3.Connection, event: OutboxEvent) -> None:
    data = event.to_dict()
    connection.execute(
        """
        INSERT INTO outbox_events
            (id, aggregate, event_type, payload, created_at, published_at,
             attempts, next_attempt_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event.id,
            event.aggregate,
            event.event_type,
            _json_dumps(data["payload"]),
            data["created_at"],
            data["published_at"],
            event.attempts,
            data["next_attempt_at"],
        ),
    )


def _row_to_event(row: sqlite3.Row) -> OutboxEvent:
    return OutboxEvent.from_dict(
        {
            "id": row["id"],
            "aggregate": row["aggregate"],
            "event_type": row["event_type"],
            "payload": json.loads(row["payload"]),
            "created_at": row["created_at"],
            "published_at": row["published_at"],
            "attempts": int(row["attempts"]),
            "next_attempt_at": row["next_attempt_at"],
        }
    )


class SQLiteOutbox:
    """SQLite implementation of the transactional outbox."""

    def __init__(self, database: SQLiteDatabase | str | Path = ":memory:") -> None:
        self.db = (
            database
            if isinstance(database, SQLiteDatabase)
            else SQLiteDatabase(database)
        )

    def enqueue(
        self,
        event: OutboxEvent | str | None = None,
        event_type: str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        aggregate: str | None = None,
        event_id: str | None = None,
        created_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
    ) -> OutboxEvent:
        built = clone_event(
            build_outbox_event(
                event,
                event_type,
                payload,
                aggregate=aggregate,
                event_id=event_id,
                created_at=created_at,
                next_attempt_at=next_attempt_at,
            )
        )
        with self.db.transaction():
            try:
                _insert_outbox(self.db._connection, built)
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecordError(built.id, collection="outbox") from exc
        return clone_event(built)

    def get(self, event_id: str) -> OutboxEvent | None:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT * FROM outbox_events WHERE id = ?",
                (event_id,),
            ).fetchone()
        return _row_to_event(row) if row is not None else None

    def claim(
        self,
        now: datetime | None = None,
        *,
        limit: int = 10,
        lease_seconds: float = 60.0,
    ) -> list[OutboxEvent]:
        normalized_limit, _ = validate_pagination(limit, 0)
        lease = validate_seconds(lease_seconds, field_name="lease_seconds")
        claimed_at = ensure_utc(
            datetime.now(timezone.utc) if now is None else now,
            field_name="now",
        )
        now_text = format_utc(claimed_at)
        next_attempt_at = lease_until(claimed_at, lease)
        claimed: list[OutboxEvent] = []
        with self.db.transaction():
            rows = self.db._connection.execute(
                """
                SELECT * FROM outbox_events
                WHERE published_at IS NULL
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (now_text, normalized_limit),
            ).fetchall()
            for row in rows:
                event = _row_to_event(row)
                updated = replace(
                    event,
                    attempts=event.attempts + 1,
                    next_attempt_at=next_attempt_at,
                )
                self.db._connection.execute(
                    """
                    UPDATE outbox_events
                    SET attempts = ?, next_attempt_at = ?
                    WHERE id = ? AND published_at IS NULL
                    """,
                    (updated.attempts, format_utc(updated.next_attempt_at), event.id),
                )
                claimed.append(clone_event(updated))
        return claimed

    def mark_published(
        self,
        event_id: str,
        *,
        published_at: datetime | None = None,
    ) -> OutboxEvent:
        timestamp = ensure_utc(
            datetime.now(timezone.utc) if published_at is None else published_at,
            field_name="published_at",
        )
        with self.db.transaction():
            row = self.db._connection.execute(
                "SELECT * FROM outbox_events WHERE id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            event = _row_to_event(row)
            updated = replace(event, published_at=timestamp, next_attempt_at=None)
            self.db._connection.execute(
                """
                UPDATE outbox_events
                SET published_at = ?, next_attempt_at = NULL
                WHERE id = ?
                """,
                (format_utc(timestamp), event_id),
            )
            return clone_event(updated)

    def mark_failed(
        self,
        event_id: str,
        *,
        now: datetime | None = None,
        base_delay: float = 5.0,
        max_delay: float = 3600.0,
    ) -> OutboxEvent:
        failed_at = ensure_utc(
            datetime.now(timezone.utc) if now is None else now,
            field_name="now",
        )
        base = validate_seconds(base_delay, field_name="base_delay")
        maximum = validate_seconds(max_delay, field_name="max_delay")
        with self.db.transaction():
            row = self.db._connection.execute(
                "SELECT * FROM outbox_events WHERE id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            event = _row_to_event(row)
            if event.published_at is not None:
                raise PersistenceError(
                    f"Outbox event {event_id!r} is already published",
                    details={"record_id": event_id},
                )
            delay = failure_backoff(event.attempts, base_delay=base, max_delay=maximum)
            next_attempt = lease_until(failed_at, delay)
            updated = replace(event, next_attempt_at=next_attempt)
            self.db._connection.execute(
                "UPDATE outbox_events SET next_attempt_at = ? WHERE id = ?",
                (format_utc(next_attempt), event_id),
            )
            return clone_event(updated)

    def list(
        self,
        *,
        published: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[OutboxEvent]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        where = ""
        if published is True:
            where = " WHERE published_at IS NOT NULL"
        elif published is False:
            where = " WHERE published_at IS NULL"
        with self.db._lock:
            rows = self.db._connection.execute(
                "SELECT * FROM outbox_events"
                + where
                + " ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
                (normalized_limit, normalized_offset),
            ).fetchall()
        return [_row_to_event(row) for row in rows]

    def count(self) -> int:
        with self.db._lock:
            row = self.db._connection.execute(
                "SELECT COUNT(*) AS total FROM outbox_events"
            ).fetchone()
        return int(row["total"])


SQLiteOutboxStore = SQLiteOutbox


class SQLiteStore:
    """Convenience facade sharing one SQLite connection across adapters."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.database = SQLiteDatabase(path)
        self.workflows = SQLiteWorkflowRepository(self.database)
        self.runs = SQLiteRunRepository(self.database)
        self.outbox = SQLiteOutbox(self.database)

    @property
    def schema_version(self) -> int:
        return self.database.schema_version

    @contextmanager
    def transaction(self) -> Iterator[SQLiteDatabase]:
        with self.database.transaction() as database:
            yield database

    def save_run_with_events(
        self,
        run: WorkflowRun,
        events: Sequence[OutboxEvent],
        *,
        expected_version: int | None = None,
    ) -> int:
        return self.runs.save_run_with_events(
            run,
            events,
            expected_version=expected_version,
        )

    def close(self) -> None:
        self.database.close()

    def __enter__(self) -> SQLiteStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "SQLiteDatabase",
    "SQLiteOutbox",
    "SQLiteOutboxStore",
    "SQLiteRunRepository",
    "SQLiteStore",
    "SQLiteWorkflowRepository",
]

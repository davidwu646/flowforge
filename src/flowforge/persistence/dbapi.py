"""PEP 249 DB-API 2.0 persistence adapters for repositories and the outbox."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import RunStatus
from ..domain.errors import SerializationError, ValidationError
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

SCHEMA_VERSION = 1

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS workflows (
        workflow_id TEXT PRIMARY KEY,
        definition TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        run_json TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runs_workflow_id ON runs (workflow_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_status ON runs (status)",
    "CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs (started_at)",
    "CREATE INDEX IF NOT EXISTS idx_runs_finished_at ON runs (finished_at)",
    """
    CREATE TABLE IF NOT EXISTS outbox_events (
        id TEXT PRIMARY KEY,
        aggregate TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        published_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        next_attempt_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON outbox_events (published_at, next_attempt_at, created_at)
    """,
)

DDL_STATEMENTS = SCHEMA_STATEMENTS


@runtime_checkable
class DBAPICursor(Protocol):
    """Minimal PEP 249 cursor surface used by the adapter."""

    rowcount: int

    def execute(self, operation: str, parameters: Sequence[Any] | None = None) -> Any: ...

    def fetchone(self) -> Any: ...

    def fetchall(self) -> Sequence[Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class DBAPIConnection(Protocol):
    """Minimal PEP 249 connection surface used by the adapter."""

    def cursor(self) -> DBAPICursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DBAPIConnection]

_PARAMSTYLES = {
    "?": "?",
    "qmark": "?",
    "%s": "%s",
    "format": "%s",
}

_OUTBOX_COLUMNS = (
    "id, aggregate, event_type, payload, created_at, published_at, "
    "attempts, next_attempt_at"
)

_INSERT_OUTBOX_SQL = f"""
    INSERT INTO outbox_events ({_OUTBOX_COLUMNS})
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""


class _ConstraintViolationError(PersistenceError):
    """Internal marker for integrity-constraint failures."""

    code = "DATABASE_CONSTRAINT_VIOLATION"


def _normalize_paramstyle(paramstyle: object) -> str:
    if not isinstance(paramstyle, str) or paramstyle not in _PARAMSTYLES:
        raise ValidationError(
            "paramstyle must be '?' or '%s' (or 'qmark'/'format')",
            details={"field": "paramstyle", "value": repr(paramstyle)},
        )
    return _PARAMSTYLES[paramstyle]


def _json_dumps(value: Any, *, field_name: str) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise SerializationError(
            f"{field_name} payload is not JSON-serializable",
            field=field_name,
        ) from exc


def _json_loads(value: Any, *, field_name: str) -> Any:
    try:
        if isinstance(value, (bytes, bytearray, memoryview)):
            value = bytes(value).decode("utf-8")
        return json.loads(value)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise SerializationError(
            f"Stored {field_name} payload is not valid JSON",
            field=field_name,
        ) from exc


def _row_value(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        return row[name]
    return row[index]


def _is_integrity_error(exc: BaseException) -> bool:
    for error_type in type(exc).__mro__:
        if error_type.__name__ == "IntegrityError":
            return True
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(exc, "pgcode", None)
    return isinstance(sqlstate, str) and sqlstate.startswith("23")


def _row_to_event(row: Any) -> OutboxEvent:
    return OutboxEvent.from_dict(
        {
            "id": _row_value(row, 0, "id"),
            "aggregate": _row_value(row, 1, "aggregate"),
            "event_type": _row_value(row, 2, "event_type"),
            "payload": _json_loads(
                _row_value(row, 3, "payload"),
                field_name="outbox",
            ),
            "created_at": _row_value(row, 4, "created_at"),
            "published_at": _row_value(row, 5, "published_at"),
            "attempts": int(_row_value(row, 6, "attempts")),
            "next_attempt_at": _row_value(row, 7, "next_attempt_at"),
        }
    )


class DBAPIDatabase:
    """Connection manager, schema initializer, and transaction boundary."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        paramstyle: str = "?",
        initialize: bool = True,
    ) -> None:
        if not callable(connection_factory):
            raise ValidationError(
                "connection_factory must be callable and return a DB-API connection",
                details={
                    "field": "connection_factory",
                    "value_type": type(connection_factory).__name__,
                },
            )
        if not isinstance(initialize, bool):
            raise ValidationError(
                "initialize must be a boolean",
                details={"field": "initialize", "value_type": type(initialize).__name__},
            )
        self._factory = connection_factory
        self.paramstyle = _normalize_paramstyle(paramstyle)
        self._lock = RLock()
        self._depth = 0
        self._closed = False
        self._schema_ready = False
        self._connection: DBAPIConnection | None = self._create_connection()
        if initialize:
            try:
                self._initialize_schema_locked()
            except BaseException:
                self._close_after_failed_initialization()
                raise

    @property
    def connection(self) -> DBAPIConnection:
        with self._lock:
            connection = self._require_connection_locked()
            if not self._schema_ready:
                self._initialize_schema_locked()
            return connection

    @property
    def schema_version(self) -> int:
        return SCHEMA_VERSION

    def adapt_sql(self, sql: str) -> str:
        """Adapt canonical ``?`` placeholders to the configured paramstyle."""

        if not isinstance(sql, str):
            raise ValidationError(
                "sql must be a string",
                details={"field": "sql", "value_type": type(sql).__name__},
            )
        if self.paramstyle == "?":
            return sql
        return sql.replace("?", self.paramstyle)

    def ensure_schema(self) -> None:
        with self._lock:
            self._require_connection_locked()
            self._initialize_schema_locked()

    def _create_connection(self) -> DBAPIConnection:
        try:
            connection = self._factory()
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError(
                "Unable to create DB-API connection",
                details={"operation": "connect"},
            ) from exc
        if connection is None or not callable(getattr(connection, "cursor", None)):
            raise PersistenceError(
                "DB-API connection factory returned an invalid connection",
                details={"operation": "connect"},
            )
        return connection

    def _close_after_failed_initialization(self) -> None:
        connection = self._connection
        self._connection = None
        self._closed = True
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    def _require_connection_locked(self) -> DBAPIConnection:
        if self._closed or self._connection is None:
            raise PersistenceError("DB-API database is closed")
        return self._connection

    def _initialize_schema_locked(self) -> None:
        if self._schema_ready:
            return
        with self._transaction_locked():
            for statement in SCHEMA_STATEMENTS:
                self._execute_locked(
                    statement,
                    (),
                    operation="schema.initialize",
                )
        self._schema_ready = True

    @contextmanager
    def transaction(self) -> Iterator[DBAPIDatabase]:
        """Run a block atomically; nested calls join the outer transaction."""

        with self._lock:
            self._require_connection_locked()
            if not self._schema_ready:
                self._initialize_schema_locked()
            with self._transaction_locked():
                yield self

    @contextmanager
    def _transaction_locked(self) -> Iterator[DBAPIConnection]:
        connection = self._require_connection_locked()
        if self._depth == 0:
            self._begin_transaction_locked(connection)
        self._depth += 1
        try:
            yield connection
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                try:
                    connection.commit()
                except Exception as exc:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                    raise PersistenceError(
                        "Database commit failed",
                        details={"operation": "commit"},
                    ) from exc

    def _begin_transaction_locked(self, connection: DBAPIConnection) -> None:
        cursor: Any = None
        try:
            control_sql: str | None = None
            if hasattr(connection, "in_transaction"):
                if not bool(getattr(connection, "in_transaction")):
                    control_sql = "BEGIN IMMEDIATE"
            elif getattr(connection, "autocommit", None) is True:
                control_sql = "BEGIN"
            if control_sql is None:
                return
            cursor = connection.cursor()
            cursor.execute(control_sql)
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError(
                "Database transaction begin failed",
                details={"operation": "begin"},
            ) from exc
        finally:
            if cursor is not None:
                self._close_cursor(cursor)

    def _cursor(self, connection: DBAPIConnection, operation: str) -> Any:
        try:
            return connection.cursor()
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError(
                f"Unable to create database cursor for {operation}",
                details={"operation": operation},
            ) from exc

    def _close_cursor(self, cursor: Any) -> None:
        close = getattr(cursor, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _cursor_execute(
        self,
        cursor: Any,
        sql: str,
        params: Sequence[Any],
        *,
        operation: str,
    ) -> int:
        adapted = self.adapt_sql(sql)
        try:
            if params:
                cursor.execute(adapted, tuple(params))
            else:
                cursor.execute(adapted)
        except PersistenceError:
            raise
        except Exception as exc:
            if _is_integrity_error(exc):
                raise _ConstraintViolationError(
                    "Database constraint violation",
                    details={"operation": operation},
                ) from exc
            raise PersistenceError(
                f"DB-API operation failed: {operation}",
                details={"operation": operation},
            ) from exc
        rowcount = getattr(cursor, "rowcount", -1)
        if isinstance(rowcount, bool) or not isinstance(rowcount, int):
            return -1
        return rowcount

    def _execute_locked(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str,
    ) -> int:
        connection = self._require_connection_locked()
        cursor = self._cursor(connection, operation)
        try:
            return self._cursor_execute(cursor, sql, params, operation=operation)
        finally:
            self._close_cursor(cursor)

    def _fetchone_locked(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str,
    ) -> Any:
        connection = self._require_connection_locked()
        cursor = self._cursor(connection, operation)
        try:
            self._cursor_execute(cursor, sql, params, operation=operation)
            try:
                return cursor.fetchone()
            except PersistenceError:
                raise
            except Exception as exc:
                raise PersistenceError(
                    f"DB-API fetch failed: {operation}",
                    details={"operation": operation},
                ) from exc
        finally:
            self._close_cursor(cursor)

    def _fetchall_locked(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str,
    ) -> list[Any]:
        connection = self._require_connection_locked()
        cursor = self._cursor(connection, operation)
        try:
            self._cursor_execute(cursor, sql, params, operation=operation)
            try:
                return list(cursor.fetchall())
            except PersistenceError:
                raise
            except Exception as exc:
                raise PersistenceError(
                    f"DB-API fetch failed: {operation}",
                    details={"operation": operation},
                ) from exc
        finally:
            self._close_cursor(cursor)

    def execute(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str = "execute",
    ) -> int:
        with self._lock:
            self._require_connection_locked()
            return self._execute_locked(sql, params, operation=operation)

    def fetchone(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str = "fetchone",
    ) -> Any:
        with self._lock:
            self._require_connection_locked()
            return self._fetchone_locked(sql, params, operation=operation)

    def fetchall(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        operation: str = "fetchall",
    ) -> list[Any]:
        with self._lock:
            self._require_connection_locked()
            return self._fetchall_locked(sql, params, operation=operation)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            connection = self._connection
            depth = self._depth
            self._connection = None
            self._depth = 0
            self._closed = True
            if connection is None:
                return
            if depth > 0:
                try:
                    connection.rollback()
                except Exception:
                    pass
            try:
                connection.close()
            except Exception as exc:
                raise PersistenceError(
                    "Unable to close DB-API connection",
                    details={"operation": "close"},
                ) from exc

    def __enter__(self) -> DBAPIDatabase:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _coerce_database(
    database: DBAPIDatabase | ConnectionFactory | DBAPIConnection,
    *,
    paramstyle: str,
) -> DBAPIDatabase:
    if isinstance(database, DBAPIDatabase):
        return database
    if callable(database):
        return DBAPIDatabase(database, paramstyle=paramstyle)
    if callable(getattr(database, "cursor", None)):
        return DBAPIDatabase(lambda: database, paramstyle=paramstyle)
    raise ValidationError(
        "database must be a DBAPIDatabase, a callable connection factory, or a DB-API connection",
        details={"field": "database", "value_type": type(database).__name__},
    )


class DBAPIWorkflowRepository:
    """DB-API implementation of :class:`WorkflowRepository`."""

    def __init__(
        self,
        database: DBAPIDatabase | ConnectionFactory | DBAPIConnection,
        *,
        paramstyle: str = "?",
    ) -> None:
        self.db = _coerce_database(database, paramstyle=paramstyle)
        self.db.ensure_schema()

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        row = self.db.fetchone(
            "SELECT definition FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
            operation="workflows.get",
        )
        if row is None:
            return None
        return WorkflowDefinition.from_dict(
            _json_loads(
                _row_value(row, 0, "definition"),
                field_name="workflow",
            )
        )

    def get_version(self, workflow_id: str) -> int | None:
        row = self.db.fetchone(
            "SELECT version FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
            operation="workflows.get_version",
        )
        return int(_row_value(row, 0, "version")) if row is not None else None

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None:
        row = self.db.fetchone(
            "SELECT definition, version FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
            operation="workflows.get_with_version",
        )
        if row is None:
            return None
        workflow = WorkflowDefinition.from_dict(
            _json_loads(
                _row_value(row, 0, "definition"),
                field_name="workflow",
            )
        )
        return workflow, int(_row_value(row, 1, "version"))

    def _read_version_locked(self, workflow_id: str) -> int:
        row = self.db.fetchone(
            "SELECT version FROM workflows WHERE workflow_id = ?",
            (workflow_id,),
            operation="workflows.save.version",
        )
        return int(_row_value(row, 0, "version")) if row is not None else 0

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_workflow(workflow)
        definition_json = _json_dumps(
            isolated.to_dict(),
            field_name="workflow",
        )
        updated_at = format_utc(datetime.now(timezone.utc))
        with self.db.transaction():
            row = self.db.fetchone(
                "SELECT version FROM workflows WHERE workflow_id = ?",
                (isolated.id,),
                operation="workflows.save.version",
            )
            actual = int(_row_value(row, 0, "version")) if row is not None else 0
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    isolated.id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="workflows",
                )
            new_version = actual + 1
            if row is None:
                try:
                    self.db.execute(
                        """
                        INSERT INTO workflows
                            (workflow_id, definition, version, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (isolated.id, definition_json, new_version, updated_at),
                        operation="workflows.save",
                    )
                except _ConstraintViolationError as exc:
                    raise VersionConflictError(
                        isolated.id,
                        expected_version=0 if expected is None else expected,
                        actual_version=1,
                        repository="workflows",
                    ) from exc
            else:
                rowcount = self.db.execute(
                    """
                    UPDATE workflows
                    SET definition = ?, version = ?, updated_at = ?
                    WHERE workflow_id = ? AND version = ?
                    """,
                    (
                        definition_json,
                        new_version,
                        updated_at,
                        isolated.id,
                        actual,
                    ),
                    operation="workflows.save",
                )
                if rowcount != 1:
                    latest = self._read_version_locked(isolated.id)
                    raise VersionConflictError(
                        isolated.id,
                        expected_version=actual if expected is None else expected,
                        actual_version=latest,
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
            row = self.db.fetchone(
                "SELECT version FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
                operation="workflows.delete.version",
            )
            if row is None:
                return False
            actual = int(_row_value(row, 0, "version"))
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    workflow_id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="workflows",
                )
            rowcount = self.db.execute(
                "DELETE FROM workflows WHERE workflow_id = ? AND version = ?",
                (workflow_id, actual),
                operation="workflows.delete",
            )
            if rowcount != 1:
                latest = self._read_version_locked(workflow_id)
                raise VersionConflictError(
                    workflow_id,
                    expected_version=actual if expected is None else expected,
                    actual_version=latest,
                    repository="workflows",
                )
            return True

    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        rows = self.db.fetchall(
            """
            SELECT definition FROM workflows
            ORDER BY workflow_id ASC
            LIMIT ? OFFSET ?
            """,
            (normalized_limit, normalized_offset),
            operation="workflows.list",
        )
        return [
            WorkflowDefinition.from_dict(
                _json_loads(
                    _row_value(row, 0, "definition"),
                    field_name="workflow",
                )
            )
            for row in rows
        ]

    def count(self) -> int:
        row = self.db.fetchone(
            "SELECT COUNT(*) AS total FROM workflows",
            operation="workflows.count",
        )
        return int(_row_value(row, 0, "total"))


class DBAPIRunRepository:
    """DB-API implementation of :class:`RunRepository`."""

    def __init__(
        self,
        database: DBAPIDatabase | ConnectionFactory | DBAPIConnection,
        *,
        paramstyle: str = "?",
    ) -> None:
        self.db = _coerce_database(database, paramstyle=paramstyle)
        self.db.ensure_schema()

    def get(self, run_id: str) -> WorkflowRun | None:
        row = self.db.fetchone(
            "SELECT run_json FROM runs WHERE run_id = ?",
            (run_id,),
            operation="runs.get",
        )
        if row is None:
            return None
        return WorkflowRun.from_dict(
            _json_loads(_row_value(row, 0, "run_json"), field_name="run")
        )

    def get_version(self, run_id: str) -> int | None:
        row = self.db.fetchone(
            "SELECT version FROM runs WHERE run_id = ?",
            (run_id,),
            operation="runs.get_version",
        )
        return int(_row_value(row, 0, "version")) if row is not None else None

    def get_with_version(
        self,
        run_id: str,
    ) -> tuple[WorkflowRun, int] | None:
        row = self.db.fetchone(
            "SELECT run_json, version FROM runs WHERE run_id = ?",
            (run_id,),
            operation="runs.get_with_version",
        )
        if row is None:
            return None
        run = WorkflowRun.from_dict(
            _json_loads(_row_value(row, 0, "run_json"), field_name="run")
        )
        return run, int(_row_value(row, 1, "version"))

    def _read_version_locked(self, run_id: str) -> int:
        row = self.db.fetchone(
            "SELECT version FROM runs WHERE run_id = ?",
            (run_id,),
            operation="runs.save.version",
        )
        return int(_row_value(row, 0, "version")) if row is not None else 0

    def _save_in_transaction(self, run: WorkflowRun, expected: int | None) -> int:
        run_json = _json_dumps(run.to_dict(), field_name="run")
        updated_at = format_utc(datetime.now(timezone.utc))
        row = self.db.fetchone(
            "SELECT version FROM runs WHERE run_id = ?",
            (run.run_id,),
            operation="runs.save.version",
        )
        actual = int(_row_value(row, 0, "version")) if row is not None else 0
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
            try:
                self.db.execute(
                    """
                    INSERT INTO runs
                        (run_id, workflow_id, status, started_at, finished_at,
                         run_json, version, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run.run_id, *values),
                    operation="runs.save",
                )
            except _ConstraintViolationError as exc:
                raise VersionConflictError(
                    run.run_id,
                    expected_version=0 if expected is None else expected,
                    actual_version=1,
                    repository="runs",
                ) from exc
        else:
            rowcount = self.db.execute(
                """
                UPDATE runs
                SET workflow_id = ?, status = ?, started_at = ?,
                    finished_at = ?, run_json = ?, version = ?, updated_at = ?
                WHERE run_id = ? AND version = ?
                """,
                (*values, run.run_id, actual),
                operation="runs.save",
            )
            if rowcount != 1:
                latest = self._read_version_locked(run.run_id)
                raise VersionConflictError(
                    run.run_id,
                    expected_version=actual if expected is None else expected,
                    actual_version=latest,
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
                data = event.to_dict()
                try:
                    self.db.execute(
                        _INSERT_OUTBOX_SQL,
                        (
                            event.id,
                            event.aggregate,
                            event.event_type,
                            _json_dumps(data["payload"], field_name="outbox"),
                            data["created_at"],
                            data["published_at"],
                            event.attempts,
                            data["next_attempt_at"],
                        ),
                        operation="outbox.enqueue",
                    )
                except _ConstraintViolationError as exc:
                    raise DuplicateRecordError(
                        event.id,
                        collection="outbox",
                    ) from exc
            return version

    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = validate_expected_version(expected_version)
        with self.db.transaction():
            row = self.db.fetchone(
                "SELECT version FROM runs WHERE run_id = ?",
                (run_id,),
                operation="runs.delete.version",
            )
            if row is None:
                return False
            actual = int(_row_value(row, 0, "version"))
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    run_id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="runs",
                )
            rowcount = self.db.execute(
                "DELETE FROM runs WHERE run_id = ? AND version = ?",
                (run_id, actual),
                operation="runs.delete",
            )
            if rowcount != 1:
                latest = self._read_version_locked(run_id)
                raise VersionConflictError(
                    run_id,
                    expected_version=actual if expected is None else expected,
                    actual_version=latest,
                    repository="runs",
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
        rows = self.db.fetchall(
            "SELECT run_json FROM runs"
            + where
            + " ORDER BY CASE WHEN started_at IS NULL THEN 1 ELSE 0 END ASC,"
            + " started_at DESC, run_id DESC LIMIT ? OFFSET ?",
            (*params, normalized_limit, normalized_offset),
            operation="runs.list",
        )
        return [
            WorkflowRun.from_dict(
                _json_loads(_row_value(row, 0, "run_json"), field_name="run")
            )
            for row in rows
        ]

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
        row = self.db.fetchone(
            "SELECT COUNT(*) AS total FROM runs" + where,
            params,
            operation="runs.count",
        )
        return int(_row_value(row, 0, "total"))


class DBAPIOutbox:
    """DB-API implementation of the transactional outbox port."""

    def __init__(
        self,
        database: DBAPIDatabase | ConnectionFactory | DBAPIConnection,
        *,
        paramstyle: str = "?",
    ) -> None:
        self.db = _coerce_database(database, paramstyle=paramstyle)
        self.db.ensure_schema()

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
        data = built.to_dict()
        payload_json = _json_dumps(data["payload"], field_name="outbox")
        with self.db.transaction():
            try:
                self.db.execute(
                    _INSERT_OUTBOX_SQL,
                    (
                        built.id,
                        built.aggregate,
                        built.event_type,
                        payload_json,
                        data["created_at"],
                        data["published_at"],
                        built.attempts,
                        data["next_attempt_at"],
                    ),
                    operation="outbox.enqueue",
                )
            except _ConstraintViolationError as exc:
                raise DuplicateRecordError(built.id, collection="outbox") from exc
        return clone_event(built)

    def get(self, event_id: str) -> OutboxEvent | None:
        row = self.db.fetchone(
            f"SELECT {_OUTBOX_COLUMNS} FROM outbox_events WHERE id = ?",
            (event_id,),
            operation="outbox.get",
        )
        return _row_to_event(row) if row is not None else None

    def _get_locked(self, event_id: str) -> OutboxEvent | None:
        row = self.db.fetchone(
            f"SELECT {_OUTBOX_COLUMNS} FROM outbox_events WHERE id = ?",
            (event_id,),
            operation="outbox.get",
        )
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
        claimed: list[OutboxEvent] = []
        with self.db.transaction():
            rows = self.db.fetchall(
                f"""
                SELECT {_OUTBOX_COLUMNS} FROM outbox_events
                WHERE published_at IS NULL
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (now_text, normalized_limit),
                operation="outbox.claim.select",
            )
            for row in rows:
                event = _row_to_event(row)
                claimed_until = lease_until(claimed_at, lease)
                claimed_until_text = format_utc(claimed_until)
                old_next_attempt_at = format_utc(event.next_attempt_at)
                if old_next_attempt_at is None:
                    sql = """
                        UPDATE outbox_events
                        SET attempts = ?, next_attempt_at = ?
                        WHERE id = ?
                          AND published_at IS NULL
                          AND attempts = ?
                          AND next_attempt_at IS NULL
                    """
                    params: tuple[Any, ...] = (
                        event.attempts + 1,
                        claimed_until_text,
                        event.id,
                        event.attempts,
                    )
                else:
                    sql = """
                        UPDATE outbox_events
                        SET attempts = ?, next_attempt_at = ?
                        WHERE id = ?
                          AND published_at IS NULL
                          AND attempts = ?
                          AND next_attempt_at = ?
                    """
                    params = (
                        event.attempts + 1,
                        claimed_until_text,
                        event.id,
                        event.attempts,
                        old_next_attempt_at,
                    )
                rowcount = self.db.execute(
                    sql,
                    params,
                    operation="outbox.claim.update",
                )
                if rowcount != 1:
                    continue
                updated = replace(
                    event,
                    attempts=event.attempts + 1,
                    next_attempt_at=claimed_until,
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
            event = self._get_locked(event_id)
            if event is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            updated = replace(event, published_at=timestamp, next_attempt_at=None)
            self.db.execute(
                """
                UPDATE outbox_events
                SET published_at = ?, next_attempt_at = NULL
                WHERE id = ?
                """,
                (format_utc(timestamp), event_id),
                operation="outbox.mark_published",
            )
            return clone_event(updated)

    def ack(
        self,
        event_id: str,
        *,
        published_at: datetime | None = None,
    ) -> OutboxEvent:
        """Acknowledge delivery by marking an event as published."""

        return self.mark_published(event_id, published_at=published_at)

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
            event = self._get_locked(event_id)
            if event is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            if event.published_at is not None:
                raise PersistenceError(
                    f"Outbox event {event_id!r} is already published",
                    details={"record_id": event_id},
                )
            delay = failure_backoff(event.attempts, base_delay=base, max_delay=maximum)
            next_attempt = lease_until(failed_at, delay)
            updated = replace(event, next_attempt_at=next_attempt)
            self.db.execute(
                "UPDATE outbox_events SET next_attempt_at = ? WHERE id = ?",
                (format_utc(next_attempt), event_id),
                operation="outbox.mark_failed",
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
        rows = self.db.fetchall(
            f"SELECT {_OUTBOX_COLUMNS} FROM outbox_events"
            + where
            + " ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
            (normalized_limit, normalized_offset),
            operation="outbox.list",
        )
        return [_row_to_event(row) for row in rows]

    def count(self) -> int:
        row = self.db.fetchone(
            "SELECT COUNT(*) AS total FROM outbox_events",
            operation="outbox.count",
        )
        return int(_row_value(row, 0, "total"))


DBAPIOutboxStore = DBAPIOutbox


class DBAPIStore:
    """Convenience facade sharing one DB-API connection across adapters."""

    def __init__(
        self,
        database: DBAPIDatabase | ConnectionFactory | DBAPIConnection,
        *,
        paramstyle: str = "?",
    ) -> None:
        self.database = _coerce_database(database, paramstyle=paramstyle)
        self.database.ensure_schema()
        self.workflows = DBAPIWorkflowRepository(self.database)
        self.runs = DBAPIRunRepository(self.database)
        self.outbox = DBAPIOutbox(self.database)

    @property
    def connection(self) -> DBAPIConnection:
        return self.database.connection

    @property
    def paramstyle(self) -> str:
        return self.database.paramstyle

    @property
    def schema_version(self) -> int:
        return self.database.schema_version

    @contextmanager
    def transaction(self) -> Iterator[DBAPIDatabase]:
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

    def __enter__(self) -> DBAPIStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "ConnectionFactory",
    "DBAPIConnection",
    "DBAPICursor",
    "DBAPIDatabase",
    "DBAPIOutbox",
    "DBAPIOutboxStore",
    "DBAPIRunRepository",
    "DBAPIStore",
    "DBAPIWorkflowRepository",
    "DDL_STATEMENTS",
    "SCHEMA_STATEMENTS",
    "SCHEMA_VERSION",
]

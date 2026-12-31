"""PostgreSQL SQL builders and repositories using PEP 249 placeholders."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from ..domain.enums import RunStatus
from ..domain.errors import ValidationError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ..persistence.dbapi import DBAPIConnection
from ..persistence.models import OutboxEvent, ensure_utc, parse_utc
from .errors import (
    AdapterConflictError,
    AdapterConnectionError,
    AdapterNotFoundError,
    AdapterQueryError,
)

_WORKFLOW_COLUMNS = (
    "workflow_id",
    "definition",
    "version",
    "created_at",
    "updated_at",
    "deleted_at",
)
_RUN_COLUMNS = (
    "run_id",
    "workflow_id",
    "status",
    "started_at",
    "finished_at",
    "run_json",
    "version",
    "created_at",
    "updated_at",
    "deleted_at",
)
_RUN_MUTABLE_COLUMNS = (
    "run_id",
    "workflow_id",
    "status",
    "started_at",
    "finished_at",
    "run_json",
    "version",
    "updated_at",
)
_OUTBOX_COLUMNS = (
    "id",
    "aggregate",
    "event_type",
    "payload",
    "created_at",
    "published_at",
    "attempts",
    "next_attempt_at",
)


def _json_dumps(value: Any, *, field_name: str) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"{field_name} payload is not JSON-serializable",
            details={"field": field_name},
        ) from exc


def _json_loads(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str):
        return json.loads(value)
    return value


def _timestamp(value: datetime | str | None, *, field_name: str) -> str:
    if value is None:
        return ensure_utc(datetime.now(timezone.utc), field_name=field_name).isoformat()
    if isinstance(value, str):
        return value
    return ensure_utc(value, field_name=field_name).isoformat()


def _positive_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidationError(
            "limit must be a positive integer",
            details={"field": "limit", "value": repr(limit)},
        )
    return limit


def _optional_after(after: object, *, field_name: str = "after") -> str | None:
    if after is None:
        return None
    if not isinstance(after, str) or not after:
        raise ValidationError(
            f"{field_name} must be a non-empty string or None",
            details={"field": field_name, "value": repr(after)},
        )
    return after


def _expected_version(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(
            "expected_version must be a non-negative integer or None",
            details={"field": "expected_version", "value": repr(value)},
        )
    return value


def _status_value(status: RunStatus | str) -> str:
    try:
        return RunStatus(status).value
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "Unknown run status",
            details={"field": "status", "value": str(status)},
        ) from exc


def _row_value(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    return row[index]


def _row_to_workflow(row: Any) -> WorkflowDefinition:
    definition = _json_loads(_row_value(row, 1, "definition"))
    return WorkflowDefinition.from_dict(definition)


def _row_to_run(row: Any, columns: Sequence[str]) -> WorkflowRun:
    run_json = _row_value(row, columns.index("run_json"), "run_json")
    payload = _json_loads(run_json)
    run = WorkflowRun.from_dict(payload)
    if "run_id" in columns:
        run.run_id = _row_value(row, columns.index("run_id"), "run_id")
    if "workflow_id" in columns:
        run.workflow_id = _row_value(
            row,
            columns.index("workflow_id"),
            "workflow_id",
        )
    if "status" in columns:
        run.status = RunStatus(_row_value(row, columns.index("status"), "status"))
    return run


def _row_to_outbox(row: Any) -> OutboxEvent:
    payload = _json_loads(_row_value(row, 3, "payload"))
    created_at = parse_utc(_row_value(row, 4, "created_at"), field_name="created_at")
    published_at = parse_utc(_row_value(row, 5, "published_at"), field_name="published_at")
    next_attempt_at = parse_utc(
        _row_value(row, 7, "next_attempt_at"),
        field_name="next_attempt_at",
    )
    attempts = _row_value(row, 6, "attempts")
    return OutboxEvent(
        id=_row_value(row, 0, "id"),
        aggregate=_row_value(row, 1, "aggregate"),
        event_type=_row_value(row, 2, "event_type"),
        payload=payload,
        created_at=created_at or datetime.now(timezone.utc),
        published_at=published_at,
        attempts=int(attempts or 0),
        next_attempt_at=next_attempt_at,
    )


def _sqlstate(exc: BaseException) -> str:
    for name in ("sqlstate", "pgcode"):
        value = getattr(exc, name, None)
        if isinstance(value, str) and value:
            return value
    return ""


@contextmanager
def _connection_scope(target: Any):
    acquire = getattr(target, "acquire", None)
    if callable(acquire):
        with acquire() as connection:
            yield connection
    else:
        yield target


def _close_cursor(cursor: Any) -> None:
    close = getattr(cursor, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _query(
    connection: DBAPIConnection,
    sql: str,
    params: Sequence[Any],
    *,
    operation: str,
    fetch: str = "none",
) -> Any:
    cursor: Any = None
    try:
        cursor = connection.cursor()
        if params:
            cursor.execute(sql, tuple(params))
        else:
            cursor.execute(sql)
        if fetch == "one":
            return cursor.fetchone()
        if fetch == "all":
            return list(cursor.fetchall())
        return getattr(cursor, "rowcount", -1)
    except Exception as exc:
        if _sqlstate(exc).startswith("23"):
            raise AdapterConflictError(
                "PostgreSQL constraint violation",
                details={"operation": operation, "sqlstate": _sqlstate(exc)},
            ) from exc
        raise AdapterQueryError(
            "PostgreSQL query failed",
            operation=operation,
            cause_type=type(exc).__name__,
        ) from exc
    finally:
        if cursor is not None:
            _close_cursor(cursor)


def _rollback(connection: DBAPIConnection) -> None:
    try:
        connection.rollback()
    except Exception:
        pass


def _commit(connection: DBAPIConnection, *, operation: str) -> None:
    try:
        connection.commit()
    except Exception as exc:
        raise AdapterConnectionError(
            "PostgreSQL commit failed",
            operation=operation,
            cause_type=type(exc).__name__,
        ) from exc


@contextmanager
def _transaction(target: Any, *, operation: str):
    with _connection_scope(target) as connection:
        try:
            yield connection
        except BaseException:
            _rollback(connection)
            raise
        else:
            _commit(connection, operation=operation)


def _fetch_one(target: Any, sql: str, params: Sequence[Any], *, operation: str) -> Any:
    with _connection_scope(target) as connection:
        return _query(connection, sql, params, operation=operation, fetch="one")


def _fetch_all(target: Any, sql: str, params: Sequence[Any], *, operation: str) -> list[Any]:
    with _connection_scope(target) as connection:
        return _query(connection, sql, params, operation=operation, fetch="all")


def build_upsert_workflow(
    record: WorkflowDefinition,
    *,
    updated_at: datetime | str | None = None,
    expected_version: int | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build an idempotent workflow upsert with optimistic-lock support."""

    if not isinstance(record, WorkflowDefinition):
        raise ValidationError("record must be a WorkflowDefinition")
    expected = _expected_version(expected_version)
    definition = _json_dumps(record.to_dict(), field_name="workflow.definition")
    timestamp = _timestamp(updated_at, field_name="updated_at")
    sql = """
        INSERT INTO workflows
            (workflow_id, definition, version, created_at, updated_at, deleted_at)
        VALUES (%s, %s::jsonb, 1, %s, %s, NULL)
        ON CONFLICT (workflow_id) DO UPDATE
        SET definition = EXCLUDED.definition,
            version = workflows.version + 1,
            updated_at = EXCLUDED.updated_at,
            deleted_at = NULL
    """
    params: list[Any] = [record.id, definition, timestamp, timestamp]
    if expected is not None:
        sql += " WHERE workflows.version = %s"
        params.append(expected)
    sql += " RETURNING version"
    return sql, tuple(params)


def build_get_workflow(workflow_id: str) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(workflow_id, str) or not workflow_id:
        raise ValidationError("workflow_id must be a non-empty string")
    columns = ", ".join(_WORKFLOW_COLUMNS)
    sql = (
        f"SELECT {columns} FROM workflows "
        "WHERE workflow_id = %s AND deleted_at IS NULL"
    )
    return sql, (workflow_id,)


def build_list_workflows(
    *,
    limit: int = 100,
    after: str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build a keyset-paginated active workflow listing."""

    normalized_limit = _positive_limit(limit)
    cursor = _optional_after(after)
    columns = ", ".join(_WORKFLOW_COLUMNS)
    sql = f"SELECT {columns} FROM workflows WHERE deleted_at IS NULL"
    params: list[Any] = []
    if cursor is not None:
        sql += " AND workflow_id > %s"
        params.append(cursor)
    sql += " ORDER BY workflow_id ASC LIMIT %s"
    params.append(normalized_limit)
    return sql, tuple(params)


def build_soft_delete_workflow(
    workflow_id: str,
    *,
    expected_version: int | None = None,
    deleted_at: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(workflow_id, str) or not workflow_id:
        raise ValidationError("workflow_id must be a non-empty string")
    expected = _expected_version(expected_version)
    timestamp = _timestamp(deleted_at, field_name="deleted_at")
    sql = """
        UPDATE workflows
        SET deleted_at = %s,
            updated_at = %s,
            version = version + 1
        WHERE workflow_id = %s AND deleted_at IS NULL
    """
    params: list[Any] = [timestamp, timestamp, workflow_id]
    if expected is not None:
        sql += " AND version = %s"
        params.append(expected)
    sql += " RETURNING version"
    return sql, tuple(params)


def build_insert_run(
    run: WorkflowRun,
    *,
    created_at: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(run, WorkflowRun):
        raise ValidationError("run must be a WorkflowRun")
    timestamp = _timestamp(created_at, field_name="created_at")
    run_json = _json_dumps(run.to_dict(), field_name="run")
    columns = ", ".join(_RUN_MUTABLE_COLUMNS)
    sql = f"""
        INSERT INTO runs ({columns})
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, 1, %s)
        RETURNING version
    """
    started_at = _timestamp(run.started_at, field_name="started_at") if run.started_at else None
    finished_at = (
        _timestamp(run.finished_at, field_name="finished_at") if run.finished_at else None
    )
    params = (
        run.run_id,
        run.workflow_id,
        run.status.value,
        started_at,
        finished_at,
        run_json,
        timestamp,
    )
    return sql, params


def build_get_run(run_id: str) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(run_id, str) or not run_id:
        raise ValidationError("run_id must be a non-empty string")
    columns = ", ".join(_RUN_COLUMNS)
    sql = f"SELECT {columns} FROM runs WHERE run_id = %s AND deleted_at IS NULL"
    return sql, (run_id,)


def build_update_run_status(
    run_id: str,
    status: RunStatus | str,
    *,
    expected_version: int,
    updated_at: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build a version-checked status update using PostgreSQL JSONB helpers."""

    if not isinstance(run_id, str) or not run_id:
        raise ValidationError("run_id must be a non-empty string")
    if isinstance(expected_version, bool) or not isinstance(expected_version, int):
        raise ValidationError("expected_version must be an integer")
    if expected_version < 1:
        raise ValidationError("expected_version must be at least 1")
    status_value = _status_value(status)
    timestamp = _timestamp(updated_at, field_name="updated_at")
    sql = """
        UPDATE runs
        SET status = %s,
            run_json = jsonb_set(run_json, '{status}', to_jsonb(%s::text), false),
            version = version + 1,
            updated_at = %s
        WHERE run_id = %s AND version = %s AND deleted_at IS NULL
        RETURNING version
    """
    params = (status_value, status_value, timestamp, run_id, expected_version)
    return sql, params


def build_list_runs_by_workflow(
    workflow_id: str,
    *,
    limit: int = 100,
    after: str | None = None,
    status: RunStatus | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(workflow_id, str) or not workflow_id:
        raise ValidationError("workflow_id must be a non-empty string")
    normalized_limit = _positive_limit(limit)
    cursor = _optional_after(after)
    columns = ", ".join(_RUN_COLUMNS)
    sql = (
        f"SELECT {columns} FROM runs "
        "WHERE workflow_id = %s AND deleted_at IS NULL"
    )
    params: list[Any] = [workflow_id]
    if status is not None:
        sql += " AND status = %s"
        params.append(_status_value(status))
    if cursor is not None:
        sql += " AND run_id > %s"
        params.append(cursor)
    sql += " ORDER BY run_id ASC LIMIT %s"
    params.append(normalized_limit)
    return sql, tuple(params)


def build_claim_pending(
    *,
    limit: int = 10,
    now: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build an atomic pending-run claim with row-lock skip semantics."""

    normalized_limit = _positive_limit(limit)
    timestamp = _timestamp(now, field_name="now")
    sql = """
        WITH pending AS (
            SELECT run_id
            FROM runs
            WHERE status = 'pending' AND deleted_at IS NULL
            ORDER BY created_at ASC, run_id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE runs AS r
        SET status = 'running',
            run_json = jsonb_set(r.run_json, '{status}', to_jsonb('running'::text), false),
            started_at = COALESCE(r.started_at, %s),
            updated_at = %s,
            version = r.version + 1
        FROM pending
        WHERE r.run_id = pending.run_id
        RETURNING r.run_id, r.workflow_id, r.status, r.run_json, r.version
    """
    return sql, (normalized_limit, timestamp, timestamp)


def build_append_outbox(
    event: OutboxEvent,
    *,
    created_at: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(event, OutboxEvent):
        raise ValidationError("event must be an OutboxEvent")
    columns = ", ".join(_OUTBOX_COLUMNS)
    created = _timestamp(
        event.created_at if created_at is None else created_at,
        field_name="created_at",
    )
    payload = _json_dumps(dict(event.payload), field_name="outbox.payload")
    sql = f"""
        INSERT INTO outbox ({columns})
        VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s)
    """
    params = (
        event.id,
        event.aggregate,
        event.event_type,
        payload,
        created,
        _timestamp(event.published_at, field_name="published_at")
        if event.published_at is not None
        else None,
        event.attempts,
        _timestamp(event.next_attempt_at, field_name="next_attempt_at")
        if event.next_attempt_at is not None
        else None,
    )
    return sql, params


def build_fetch_unpublished(
    *,
    limit: int = 100,
    now: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    normalized_limit = _positive_limit(limit)
    timestamp = _timestamp(now, field_name="now")
    columns = ", ".join(_OUTBOX_COLUMNS)
    sql = f"""
        SELECT {columns}
        FROM outbox
        WHERE published_at IS NULL
          AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
        ORDER BY created_at ASC, id ASC
        LIMIT %s
    """
    return sql, (timestamp, normalized_limit)


def build_mark_published(
    event_ids: Iterable[str],
    *,
    published_at: datetime | str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    ids = list(dict.fromkeys(event_ids))
    if any(not isinstance(event_id, str) or not event_id for event_id in ids):
        raise ValidationError("event_ids must contain non-empty strings")
    timestamp = _timestamp(published_at, field_name="published_at")
    sql = """
        UPDATE outbox
        SET published_at = %s,
            next_attempt_at = NULL
        WHERE id = ANY(%s) AND published_at IS NULL
        RETURNING id
    """
    return sql, (timestamp, ids)


class PostgresWorkflowRepository:
    """PostgreSQL workflow repository accepting a connection or pool."""

    def __init__(self, target: Any) -> None:
        self._target = target

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        sql, params = build_get_workflow(workflow_id)
        row = _fetch_one(self._target, sql, params, operation="workflows.get")
        return _row_to_workflow(row) if row is not None else None

    def get_version(self, workflow_id: str) -> int | None:
        sql = "SELECT version FROM workflows WHERE workflow_id = %s AND deleted_at IS NULL"
        row = _fetch_one(self._target, sql, (workflow_id,), operation="workflows.version")
        return int(_row_value(row, 0, "version")) if row is not None else None

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None:
        sql, params = build_get_workflow(workflow_id)
        row = _fetch_one(self._target, sql, params, operation="workflows.get")
        if row is None:
            return None
        return _row_to_workflow(row), int(_row_value(row, 2, "version"))

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = _expected_version(expected_version)
        operation = "workflows.save"
        with _transaction(self._target, operation=operation) as connection:
            if expected is not None and expected > 0:
                row = _query(
                    connection,
                    "SELECT version FROM workflows WHERE workflow_id = %s",
                    (workflow.id,),
                    operation=operation,
                    fetch="one",
                )
                actual = int(_row_value(row, 0, "version")) if row is not None else 0
                if actual != expected:
                    raise AdapterConflictError(
                        record_id=workflow.id,
                        collection="workflows",
                        expected_version=expected,
                        actual_version=actual,
                    )
            sql, params = build_upsert_workflow(
                workflow,
                expected_version=expected,
            )
            row = _query(
                connection,
                sql,
                params,
                operation=operation,
                fetch="one",
            )
            if row is None:
                latest = _query(
                    connection,
                    "SELECT version FROM workflows WHERE workflow_id = %s",
                    (workflow.id,),
                    operation=operation,
                    fetch="one",
                )
                actual = int(_row_value(latest, 0, "version")) if latest is not None else 0
                raise AdapterConflictError(
                    record_id=workflow.id,
                    collection="workflows",
                    expected_version=0 if expected is None else expected,
                    actual_version=actual,
                )
            return int(_row_value(row, 0, "version"))

    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = _expected_version(expected_version)
        operation = "workflows.delete"
        with _transaction(self._target, operation=operation) as connection:
            row = _query(
                connection,
                "SELECT version FROM workflows WHERE workflow_id = %s AND deleted_at IS NULL",
                (workflow_id,),
                operation=operation,
                fetch="one",
            )
            if row is None:
                return False
            actual = int(_row_value(row, 0, "version"))
            if expected is not None and expected != actual:
                raise AdapterConflictError(
                    record_id=workflow_id,
                    collection="workflows",
                    expected_version=expected,
                    actual_version=actual,
                )
            sql, params = build_soft_delete_workflow(
                workflow_id,
                expected_version=actual,
            )
            updated = _query(
                connection,
                sql,
                params,
                operation=operation,
                fetch="one",
            )
            if updated is None:
                raise AdapterConflictError(
                    record_id=workflow_id,
                    collection="workflows",
                    expected_version=actual,
                    actual_version=actual + 1,
                )
            return True

    def list(self, *, limit: int = 100, after: str | None = None) -> list[WorkflowDefinition]:
        sql, params = build_list_workflows(limit=limit, after=after)
        rows = _fetch_all(self._target, sql, params, operation="workflows.list")
        return [_row_to_workflow(row) for row in rows]

    def list_keyset(
        self,
        *,
        limit: int = 100,
        after: str | None = None,
    ) -> list[WorkflowDefinition]:
        return self.list(limit=limit, after=after)

    def count(self) -> int:
        row = _fetch_one(
            self._target,
            "SELECT COUNT(*) FROM workflows WHERE deleted_at IS NULL",
            (),
            operation="workflows.count",
        )
        return int(_row_value(row, 0, "count")) if row is not None else 0


class PostgresRunRepository:
    """PostgreSQL run repository with optimistic version updates."""

    def __init__(self, target: Any) -> None:
        self._target = target

    def create(self, run: WorkflowRun) -> int:
        sql, params = build_insert_run(run)
        with _transaction(self._target, operation="runs.create") as connection:
            row = _query(
                connection,
                sql,
                params,
                operation="runs.create",
                fetch="one",
            )
        return int(_row_value(row, 0, "version")) if row is not None else 1

    def get(self, run_id: str) -> WorkflowRun | None:
        sql, params = build_get_run(run_id)
        row = _fetch_one(self._target, sql, params, operation="runs.get")
        return _row_to_run(row, _RUN_COLUMNS) if row is not None else None

    def get_with_version(self, run_id: str) -> tuple[WorkflowRun, int] | None:
        sql, params = build_get_run(run_id)
        row = _fetch_one(self._target, sql, params, operation="runs.get")
        if row is None:
            return None
        run = _row_to_run(row, _RUN_COLUMNS)
        return run, int(_row_value(row, 6, "version"))

    def get_version(self, run_id: str) -> int | None:
        row = _fetch_one(
            self._target,
            "SELECT version FROM runs WHERE run_id = %s AND deleted_at IS NULL",
            (run_id,),
            operation="runs.version",
        )
        return int(_row_value(row, 0, "version")) if row is not None else None

    def update_status(
        self,
        run_id: str,
        status: RunStatus | str,
        *,
        expected_version: int,
    ) -> int:
        sql, params = build_update_run_status(
            run_id,
            status,
            expected_version=expected_version,
        )
        operation = "runs.update_status"
        with _transaction(self._target, operation=operation) as connection:
            row = _query(
                connection,
                sql,
                params,
                operation=operation,
                fetch="one",
            )
            if row is not None:
                return int(_row_value(row, 0, "version"))
            current = _query(
                connection,
                "SELECT version FROM runs WHERE run_id = %s AND deleted_at IS NULL",
                (run_id,),
                operation=operation,
                fetch="one",
            )
            if current is None:
                raise AdapterNotFoundError(
                    record_id=run_id,
                    collection="runs",
                )
            actual = int(_row_value(current, 0, "version"))
            raise AdapterConflictError(
                record_id=run_id,
                collection="runs",
                expected_version=expected_version,
                actual_version=actual,
            )

    def list_by_workflow(
        self,
        workflow_id: str,
        *,
        limit: int = 100,
        after: str | None = None,
        status: RunStatus | str | None = None,
    ) -> list[WorkflowRun]:
        sql, params = build_list_runs_by_workflow(
            workflow_id,
            limit=limit,
            after=after,
            status=status,
        )
        rows = _fetch_all(
            self._target,
            sql,
            params,
            operation="runs.list_by_workflow",
        )
        return [_row_to_run(row, _RUN_COLUMNS) for row in rows]

    def claim_pending(
        self,
        *,
        limit: int = 10,
        now: datetime | None = None,
    ) -> list[WorkflowRun]:
        sql, params = build_claim_pending(limit=limit, now=now)
        operation = "runs.claim_pending"
        with _transaction(self._target, operation=operation) as connection:
            rows = _query(
                connection,
                sql,
                params,
                operation=operation,
                fetch="all",
            )
            columns = ("run_id", "workflow_id", "status", "run_json", "version")
            return [_row_to_run(row, columns) for row in rows]


class PostgresOutboxRepository:
    """PostgreSQL outbox repository with batch publish acknowledgement."""

    def __init__(self, target: Any) -> None:
        self._target = target

    def append(self, event: OutboxEvent) -> OutboxEvent:
        sql, params = build_append_outbox(event)
        with _transaction(self._target, operation="outbox.append") as connection:
            _query(
                connection,
                sql,
                params,
                operation="outbox.append",
            )
        return event

    def fetch_unpublished(
        self,
        *,
        limit: int = 100,
        now: datetime | None = None,
    ) -> list[OutboxEvent]:
        sql, params = build_fetch_unpublished(limit=limit, now=now)
        rows = _fetch_all(
            self._target,
            sql,
            params,
            operation="outbox.fetch_unpublished",
        )
        return [_row_to_outbox(row) for row in rows]

    def mark_published(
        self,
        event_ids: Iterable[str],
        *,
        published_at: datetime | None = None,
    ) -> int:
        sql, params = build_mark_published(event_ids, published_at=published_at)
        if not params[1]:
            return 0
        with _transaction(self._target, operation="outbox.mark_published") as connection:
            cursor: Any = None
            try:
                cursor = connection.cursor()
                cursor.execute(sql, params)
                rows = list(cursor.fetchall())
                rowcount = getattr(cursor, "rowcount", -1)
                return len(rows) if rows else max(0, rowcount if isinstance(rowcount, int) else 0)
            except Exception as exc:
                raise AdapterQueryError(
                    "PostgreSQL query failed",
                    operation="outbox.mark_published",
                    cause_type=type(exc).__name__,
                ) from exc
            finally:
                if cursor is not None:
                    _close_cursor(cursor)


__all__ = [
    "PostgresOutboxRepository",
    "PostgresRunRepository",
    "PostgresWorkflowRepository",
    "build_append_outbox",
    "build_claim_pending",
    "build_fetch_unpublished",
    "build_get_run",
    "build_get_workflow",
    "build_insert_run",
    "build_list_runs_by_workflow",
    "build_list_workflows",
    "build_mark_published",
    "build_soft_delete_workflow",
    "build_update_run_status",
    "build_upsert_workflow",
]

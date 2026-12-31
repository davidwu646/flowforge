"""Versioned PostgreSQL DDL and idempotent schema migration runner."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..domain.errors import ValidationError
from ..persistence.models import ensure_utc
from .errors import AdapterMigrationError
from .postgres_repos import _close_cursor, _connection_scope, _row_value


@dataclass(frozen=True, slots=True)
class Migration:
    """One ordered, versioned database migration."""

    version: int
    name: str
    statements: tuple[str, ...]


CORE_SCHEMA_VERSION = 1

MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="core_schema",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS workflows (
                workflow_id TEXT PRIMARY KEY,
                definition JSONB NOT NULL,
                version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_at TIMESTAMPTZ
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_workflows_active
            ON workflows (workflow_id) WHERE deleted_at IS NULL
            """,
            """
            CREATE TABLE IF NOT EXISTS workflow_versions (
                workflow_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                definition JSONB NOT NULL,
                content_sha256 TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (workflow_id, version),
                UNIQUE (workflow_id, content_sha256)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                run_json JSONB NOT NULL,
                version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_at TIMESTAMPTZ
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_runs_workflow_keyset
            ON runs (workflow_id, run_id) WHERE deleted_at IS NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_runs_pending
            ON runs (created_at, run_id) WHERE status = 'pending' AND deleted_at IS NULL
            """,
            """
            CREATE TABLE IF NOT EXISTS node_runs (
                run_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                started_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                duration DOUBLE PRECISION,
                output JSONB,
                error JSONB,
                skip_reason TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (run_id, node_id),
                UNIQUE (idempotency_key, attempts)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_node_runs_run_status
            ON node_runs (run_id, status)
            """,
            """
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY,
                aggregate TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                published_at TIMESTAMPTZ,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                next_attempt_at TIMESTAMPTZ,
                UNIQUE (aggregate, event_type, id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_outbox_pending
            ON outbox (created_at, id) WHERE published_at IS NULL
            """,
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                sequence BIGSERIAL PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                principal_id TEXT,
                action TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id TEXT,
                outcome TEXT NOT NULL,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                prev_hash TEXT,
                hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_audit_log_resource
            ON audit_log (resource_type, resource_id, created_at)
            """,
        ),
    ),
)


def migration_plan(applied: Iterable[int]) -> list[Migration]:
    """Return pending migrations in version order without side effects."""

    if isinstance(applied, (str, bytes, bytearray)):
        raise ValidationError("applied must be an iterable of integer versions")
    try:
        applied_versions = {int(version) for version in applied}
    except (TypeError, ValueError) as exc:
        raise ValidationError("applied must contain integer versions") from exc
    return [migration for migration in MIGRATIONS if migration.version not in applied_versions]


def _execute_migration_statement(connection: Any, sql: str, *, version: int) -> None:
    cursor: Any = None
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
    except Exception as exc:
        raise AdapterMigrationError(
            f"Migration {version} statement failed",
            version=version,
            cause_type=type(exc).__name__,
        ) from exc
    finally:
        if cursor is not None:
            _close_cursor(cursor)


def _execute_migration_params(
    connection: Any,
    sql: str,
    params: tuple[Any, ...],
    *,
    version: int,
) -> None:
    cursor: Any = None
    try:
        cursor = connection.cursor()
        cursor.execute(sql, params)
    except Exception as exc:
        raise AdapterMigrationError(
            f"Migration {version} bookkeeping failed",
            version=version,
            cause_type=type(exc).__name__,
        ) from exc
    finally:
        if cursor is not None:
            _close_cursor(cursor)


def migrate(conn: Any) -> list[int]:
    """Apply pending migrations once and record them in ``schema_migrations``."""

    applied_now: list[int] = []
    try:
        with _connection_scope(conn) as connection:
            try:
                _execute_migration_statement(
                    connection,
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at TIMESTAMPTZ NOT NULL
                    )
                    """,
                    version=0,
                )
                cursor = connection.cursor()
                try:
                    cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
                    rows = list(cursor.fetchall())
                finally:
                    _close_cursor(cursor)
                applied = {int(_row_value(row, 0, "version")) for row in rows}
                pending = migration_plan(applied)
                for migration in pending:
                    for statement in migration.statements:
                        _execute_migration_statement(
                            connection,
                            statement,
                            version=migration.version,
                        )
                    applied_at = ensure_utc(
                        datetime.now(timezone.utc),
                        field_name="applied_at",
                    ).isoformat()
                    _execute_migration_params(
                        connection,
                        """
                        INSERT INTO schema_migrations (version, name, applied_at)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (version) DO NOTHING
                        """,
                        (migration.version, migration.name, applied_at),
                        version=migration.version,
                    )
                    applied_now.append(migration.version)
                commit = getattr(connection, "commit", None)
                if callable(commit):
                    commit()
            except AdapterMigrationError:
                rollback = getattr(connection, "rollback", None)
                if callable(rollback):
                    try:
                        rollback()
                    except Exception:
                        pass
                raise
            except Exception as exc:
                rollback = getattr(connection, "rollback", None)
                if callable(rollback):
                    try:
                        rollback()
                    except Exception:
                        pass
                raise AdapterMigrationError(
                    "PostgreSQL migration failed",
                    cause_type=type(exc).__name__,
                ) from exc
    except AdapterMigrationError:
        raise
    except Exception as exc:
        raise AdapterMigrationError(
            "PostgreSQL migration could not acquire a connection",
            cause_type=type(exc).__name__,
        ) from exc
    return applied_now


__all__ = [
    "CORE_SCHEMA_VERSION",
    "MIGRATIONS",
    "Migration",
    "migrate",
    "migration_plan",
]

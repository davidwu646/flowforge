"""PostgreSQL adapter facade using injected PEP 249 DB-API connections."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .errors import (
    AdapterConflictError,
    AdapterConnectionError,
    AdapterError,
    AdapterMigrationError,
    AdapterNotFoundError,
    AdapterQueryError,
)
from .postgres_config import DEFAULT_ENV_PREFIX, PostgresConfig, VALID_SSLMODES
from .postgres_health import (
    LatencyStats,
    PostgresHealthChecker,
    QueryTimer,
    ReadWriteRouter,
    SlowQuery,
    fingerprint_sql,
)
from .postgres_migrations import (
    CORE_SCHEMA_VERSION,
    MIGRATIONS,
    Migration,
    migrate,
    migration_plan,
)
from .postgres_pool import (
    ConnectionFactory,
    HealthCheck,
    PoolStats,
    PostgresConnectionPool,
)
from .postgres_repos import (
    PostgresOutboxRepository,
    PostgresRunRepository,
    PostgresWorkflowRepository,
    build_append_outbox,
    build_claim_pending,
    build_fetch_unpublished,
    build_get_run,
    build_get_workflow,
    build_insert_run,
    build_list_runs_by_workflow,
    build_list_workflows,
    build_mark_published,
    build_soft_delete_workflow,
    build_update_run_status,
    build_upsert_workflow,
)


def make_connection_factory(config: PostgresConfig) -> Callable[[], Any]:
    """Create a lazy connection factory bound to *config*.

    No PostgreSQL driver is imported by FlowForge. The returned factory resolves
    the optional ``psycopg`` package only when called, passing connection
    options separately from ``config.connection_dsn()``.
    """

    if not isinstance(config, PostgresConfig):
        raise TypeError("config must be a PostgresConfig")

    def factory() -> Any:
        import importlib

        module = importlib.import_module("psycopg")
        connect = getattr(module, "connect")
        return connect(
            config.connection_dsn(),
            options=f"-c statement_timeout={config.statement_timeout_ms}",
        )

    return factory


def make_pool(
    config: PostgresConfig,
    *,
    connection_factory: ConnectionFactory | None = None,
    clock: Callable[[], float] | None = None,
    health_check: HealthCheck | None = None,
) -> PostgresConnectionPool:
    """Build a bounded pool from configuration or an injected factory."""

    if not isinstance(config, PostgresConfig):
        raise TypeError("config must be a PostgresConfig")
    factory = (
        make_connection_factory(config)
        if connection_factory is None
        else connection_factory
    )
    kwargs: dict[str, Any] = {
        "max_size": config.pool_size,
        "acquire_timeout": config.pool_timeout,
    }
    if clock is not None:
        kwargs["clock"] = clock
    if health_check is not None:
        kwargs["health_check"] = health_check
    return PostgresConnectionPool(factory, **kwargs)


__all__ = [
    "AdapterConflictError",
    "AdapterConnectionError",
    "AdapterError",
    "AdapterMigrationError",
    "AdapterNotFoundError",
    "AdapterQueryError",
    "CORE_SCHEMA_VERSION",
    "ConnectionFactory",
    "DEFAULT_ENV_PREFIX",
    "HealthCheck",
    "LatencyStats",
    "MIGRATIONS",
    "Migration",
    "PoolStats",
    "PostgresConfig",
    "PostgresConnectionPool",
    "PostgresHealthChecker",
    "PostgresOutboxRepository",
    "PostgresRunRepository",
    "PostgresWorkflowRepository",
    "QueryTimer",
    "ReadWriteRouter",
    "SlowQuery",
    "VALID_SSLMODES",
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
    "fingerprint_sql",
    "make_connection_factory",
    "make_pool",
    "migrate",
    "migration_plan",
]

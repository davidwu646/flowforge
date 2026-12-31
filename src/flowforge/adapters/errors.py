"""Structured errors raised by external infrastructure adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


def _details_with(
    details: Mapping[str, Any] | None,
    **values: Any,
) -> dict[str, Any]:
    merged = dict(details) if details is not None else {}
    for key, value in values.items():
        if value is not None:
            merged[key] = value
    return merged


class AdapterError(FlowForgeError):
    """Base class for failures in infrastructure adapters."""

    code = "ADAPTER_ERROR"


class AdapterConnectionError(AdapterError):
    """Raised when a connection cannot be created, acquired, or validated."""

    code = "ADAPTER_CONNECTION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        cause_type: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            details=_details_with(
                details,
                operation=operation,
                cause_type=cause_type,
            ),
        )


class AdapterQueryError(AdapterError):
    """Raised when a DB-API statement or fetch fails."""

    code = "ADAPTER_QUERY_ERROR"

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        cause_type: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            details=_details_with(
                details,
                operation=operation,
                cause_type=cause_type,
            ),
        )


class AdapterConflictError(AdapterError):
    """Raised on uniqueness or optimistic-lock version conflicts."""

    code = "ADAPTER_CONFLICT"

    def __init__(
        self,
        message: str | None = None,
        *,
        record_id: str | None = None,
        collection: str | None = None,
        expected_version: int | None = None,
        actual_version: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if message is None:
            target = record_id if record_id is not None else "record"
            if expected_version is not None and actual_version is not None:
                message = (
                    f"Version conflict for {target!r}: expected "
                    f"{expected_version}, actual {actual_version}"
                )
            else:
                message = f"Record conflict for {target!r}"
        super().__init__(
            message,
            details=_details_with(
                details,
                record_id=record_id,
                collection=collection,
                expected_version=expected_version,
                actual_version=actual_version,
            ),
        )


class AdapterNotFoundError(AdapterError):
    """Raised when a required record does not exist or is soft-deleted."""

    code = "ADAPTER_NOT_FOUND"

    def __init__(
        self,
        message: str | None = None,
        *,
        record_id: str | None = None,
        collection: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if message is None:
            target = record_id if record_id is not None else "record"
            message = f"Record {target!r} was not found"
        super().__init__(
            message,
            details=_details_with(
                details,
                record_id=record_id,
                collection=collection,
            ),
        )


class AdapterMigrationError(AdapterError):
    """Raised when applying a schema migration fails."""

    code = "ADAPTER_MIGRATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        version: int | None = None,
        name: str | None = None,
        cause_type: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            details=_details_with(
                details,
                version=version,
                name=name,
                cause_type=cause_type,
            ),
        )


class RedisAdapterError(AdapterError):
    """Base class for failures in the production Redis adapters."""

    code = "REDIS_ADAPTER_ERROR"


class RedisValidationError(RedisAdapterError, ValidationError):
    """Raised when Redis adapter configuration or arguments are invalid."""

    code = "REDIS_VALIDATION_ERROR"


class RedisOperationError(RedisAdapterError):
    """Raised when a Redis command fails unexpectedly."""

    code = "REDIS_OPERATION_ERROR"


class RedisLockError(RedisAdapterError):
    """Base class for distributed-lock failures."""

    code = "REDIS_LOCK_ERROR"


class LockTimeoutError(RedisLockError):
    """Raised when a distributed lock cannot be acquired before its deadline."""

    code = "REDIS_LOCK_TIMEOUT"


class LockLostError(RedisLockError):
    """Raised when a held lock expired or was released by another owner."""

    code = "REDIS_LOCK_LOST"


class RedisCacheError(RedisAdapterError):
    """Raised when cache serialization or storage fails."""

    code = "REDIS_CACHE_ERROR"


class RedisPubSubError(RedisAdapterError):
    """Raised when a publish/subscribe envelope or message is invalid."""

    code = "REDIS_PUBSUB_ERROR"


class RedisRateLimitError(RedisAdapterError):
    """Raised when distributed rate-limit evaluation fails."""

    code = "REDIS_RATE_LIMIT_ERROR"


class RedisIdempotencyError(RedisAdapterError):
    """Raised when a distributed idempotency record is invalid or inaccessible."""

    code = "REDIS_IDEMPOTENCY_ERROR"


__all__ = [
    "AdapterConflictError",
    "AdapterConnectionError",
    "AdapterError",
    "AdapterMigrationError",
    "AdapterNotFoundError",
    "AdapterQueryError",
    "LockLostError",
    "LockTimeoutError",
    "RedisAdapterError",
    "RedisCacheError",
    "RedisIdempotencyError",
    "RedisLockError",
    "RedisOperationError",
    "RedisPubSubError",
    "RedisRateLimitError",
    "RedisValidationError",
]

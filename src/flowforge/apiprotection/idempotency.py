"""Thread-safe idempotency-key state machine for write endpoints."""

from __future__ import annotations

import copy
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any

from ._validation import validate_positive_number, validate_text
from .errors import (
    IdempotencyLeaseError,
    IdempotencyValidationError,
)
from .models import (
    DEFAULT_IDEMPOTENCY_TTL_SECONDS,
    MAX_FINGERPRINT_LENGTH,
    MAX_KEY_LENGTH,
    MAX_LEASE_LENGTH,
    MAX_SCOPE_LENGTH,
    IdempotencyResult,
    IdempotencyState,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class _Record:
    fingerprint: str
    state: IdempotencyState
    lease: str | None
    status: int | None
    body: Any
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


def _lease_matches(expected: str | None, supplied: str) -> bool:
    if expected is None:
        return False
    return hmac.compare_digest(
        expected.encode("utf-8"),
        supplied.encode("utf-8"),
    )


class IdempotencyStore:
    """In-memory idempotency-key state machine with lease ownership and TTL.

    Records are scoped by ``(scope, key)``. The first ``begin`` for a key
    creates an in-progress record and returns a secret lease token. Only the
    lease holder may call ``complete`` or ``fail``/``release``. Releasing a
    record deletes it so a retry with the same key starts fresh. Completed
    responses are deep-copied on storage and replay, and expire after the
    configured TTL measured from completion. In-progress leases expire after
    the TTL measured from ``begin``.
    """

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_IDEMPOTENCY_TTL_SECONDS,
        *,
        ttl: timedelta | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if ttl is not None:
            if ttl_seconds != DEFAULT_IDEMPOTENCY_TTL_SECONDS:
                raise IdempotencyValidationError(
                    "Specify only one of ttl_seconds or ttl",
                    details={"fields": ["ttl_seconds", "ttl"]},
                )
            if not isinstance(ttl, timedelta):
                raise IdempotencyValidationError(
                    "ttl must be a timedelta",
                    details={
                        "field": "ttl",
                        "value_type": type(ttl).__name__,
                    },
                )
            effective_ttl = ttl.total_seconds()
        else:
            effective_ttl = ttl_seconds

        self._ttl_seconds = validate_positive_number(
            effective_ttl,
            field_name="ttl_seconds",
            error_cls=IdempotencyValidationError,
        )
        if clock is not None and not callable(clock):
            raise IdempotencyValidationError(
                "clock must be callable or None",
                details={
                    "field": "clock",
                    "value_type": type(clock).__name__,
                },
            )
        self._clock: Callable[[], datetime] = _utc_now if clock is None else clock
        self._lock = RLock()
        self._records: dict[tuple[str, str], _Record] = {}

    @property
    def ttl_seconds(self) -> float:
        """Retention TTL in seconds."""

        return self._ttl_seconds

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise IdempotencyValidationError(
                "clock must return a timezone-aware datetime",
                details={
                    "field": "clock",
                    "value_type": type(value).__name__,
                },
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise IdempotencyValidationError(
                "clock must return a timezone-aware datetime",
                details={
                    "field": "clock",
                    "value": value.isoformat(),
                },
            )
        return value.astimezone(timezone.utc)

    @staticmethod
    def _validate_scope_and_key(scope: object, key: object) -> tuple[str, str]:
        normalized_scope = validate_text(
            scope,
            field_name="scope",
            max_length=MAX_SCOPE_LENGTH,
            error_cls=IdempotencyValidationError,
        )
        normalized_key = validate_text(
            key,
            field_name="key",
            max_length=MAX_KEY_LENGTH,
            error_cls=IdempotencyValidationError,
        )
        return normalized_scope, normalized_key

    @staticmethod
    def _validate_fingerprint(request_fingerprint: object) -> str:
        return validate_text(
            request_fingerprint,
            field_name="request_fingerprint",
            max_length=MAX_FINGERPRINT_LENGTH,
            error_cls=IdempotencyValidationError,
        )

    @staticmethod
    def _validate_lease(lease: object) -> str:
        return validate_text(
            lease,
            field_name="lease",
            max_length=MAX_LEASE_LENGTH,
            error_cls=IdempotencyValidationError,
        )

    @staticmethod
    def _validate_status(status: object) -> int:
        if isinstance(status, bool) or not isinstance(status, int):
            raise IdempotencyValidationError(
                "status must be an integer HTTP status code",
                details={
                    "field": "status",
                    "value_type": type(status).__name__,
                },
            )
        if not 100 <= status <= 599:
            raise IdempotencyValidationError(
                "status must be between 100 and 599",
                details={"field": "status", "value": status},
            )
        return status

    @staticmethod
    def _deepcopy_body(body: Any) -> Any:
        try:
            return copy.deepcopy(body)
        except Exception as exc:
            raise IdempotencyValidationError(
                "response body must be deep-copyable",
                details={
                    "field": "body",
                    "value_type": type(body).__name__,
                },
            ) from exc

    def begin(
        self,
        scope: str,
        key: str,
        request_fingerprint: str,
    ) -> IdempotencyResult:
        """Begin or resume an idempotent operation for ``(scope, key)``."""

        normalized_scope, normalized_key = self._validate_scope_and_key(scope, key)
        fingerprint = self._validate_fingerprint(request_fingerprint)
        now = self._now()
        storage_key = (normalized_scope, normalized_key)
        completed_body: Any = None
        completed_status: int | None = None
        completed_expires_at: datetime | None = None

        with self._lock:
            record = self._records.get(storage_key)
            if record is not None and now >= record.expires_at:
                del self._records[storage_key]
                record = None

            if record is None:
                lease = secrets.token_urlsafe(32)
                expires_at = now + timedelta(seconds=self._ttl_seconds)
                self._records[storage_key] = _Record(
                    fingerprint=fingerprint,
                    state=IdempotencyState.IN_PROGRESS,
                    lease=lease,
                    status=None,
                    body=None,
                    created_at=now,
                    updated_at=now,
                    expires_at=expires_at,
                )
                return IdempotencyResult(
                    state=IdempotencyState.NEW,
                    lease=lease,
                    expires_at=expires_at,
                )

            if record.fingerprint != fingerprint:
                return IdempotencyResult(state=IdempotencyState.CONFLICT)

            if record.state is IdempotencyState.COMPLETED:
                completed_body = record.body
                completed_status = record.status
                completed_expires_at = record.expires_at
            else:
                retry_after_seconds = max(
                    0.0,
                    (record.expires_at - now).total_seconds(),
                )
                return IdempotencyResult(
                    state=IdempotencyState.IN_PROGRESS,
                    expires_at=record.expires_at,
                    retry_after_seconds=retry_after_seconds,
                )

        return IdempotencyResult(
            state=IdempotencyState.COMPLETED,
            status=completed_status,
            body=self._deepcopy_body(completed_body),
            expires_at=completed_expires_at,
        )

    def complete(
        self,
        scope: str,
        key: str,
        lease: str,
        status: int,
        body: Any = None,
    ) -> IdempotencyResult:
        """Store the final response for the active lease holder."""

        normalized_scope, normalized_key = self._validate_scope_and_key(scope, key)
        normalized_lease = self._validate_lease(lease)
        normalized_status = self._validate_status(status)
        stored_body = self._deepcopy_body(body)
        now = self._now()
        storage_key = (normalized_scope, normalized_key)

        with self._lock:
            record = self._records.get(storage_key)
            if record is None:
                raise IdempotencyLeaseError(
                    "Idempotency record not found or already released",
                    reason="record_not_found",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if now >= record.expires_at:
                del self._records[storage_key]
                raise IdempotencyLeaseError(
                    "Idempotency record has expired",
                    reason="record_expired",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if record.state is not IdempotencyState.IN_PROGRESS:
                raise IdempotencyLeaseError(
                    "Idempotency record is already completed",
                    reason="already_completed",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if not _lease_matches(record.lease, normalized_lease):
                raise IdempotencyLeaseError(
                    "Lease does not match the active idempotency record",
                    reason="lease_mismatch",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )

            expires_at = now + timedelta(seconds=self._ttl_seconds)
            record.state = IdempotencyState.COMPLETED
            record.lease = None
            record.status = normalized_status
            record.body = stored_body
            record.updated_at = now
            record.expires_at = expires_at

        return IdempotencyResult(
            state=IdempotencyState.COMPLETED,
            status=normalized_status,
            body=self._deepcopy_body(stored_body),
            expires_at=expires_at,
        )

    def fail(self, scope: str, key: str, lease: str) -> None:
        """Release an in-progress record so the same key may be retried."""

        self.release(scope, key, lease)

    def release(self, scope: str, key: str, lease: str) -> None:
        """Delete an in-progress record owned by *lease*."""

        normalized_scope, normalized_key = self._validate_scope_and_key(scope, key)
        normalized_lease = self._validate_lease(lease)
        now = self._now()
        storage_key = (normalized_scope, normalized_key)

        with self._lock:
            record = self._records.get(storage_key)
            if record is None:
                raise IdempotencyLeaseError(
                    "Idempotency record not found or already released",
                    reason="record_not_found",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if now >= record.expires_at:
                del self._records[storage_key]
                raise IdempotencyLeaseError(
                    "Idempotency record has expired",
                    reason="record_expired",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if record.state is not IdempotencyState.IN_PROGRESS:
                raise IdempotencyLeaseError(
                    "Idempotency record is already completed",
                    reason="already_completed",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            if not _lease_matches(record.lease, normalized_lease):
                raise IdempotencyLeaseError(
                    "Lease does not match the active idempotency record",
                    reason="lease_mismatch",
                    details={
                        "scope": normalized_scope,
                        "key": normalized_key,
                    },
                )
            del self._records[storage_key]

    def prune(self) -> int:
        """Remove expired records and return the number of evicted entries."""

        now = self._now()
        with self._lock:
            expired_keys = [
                storage_key
                for storage_key, record in self._records.items()
                if now >= record.expires_at
            ]
            for storage_key in expired_keys:
                del self._records[storage_key]
            return len(expired_keys)

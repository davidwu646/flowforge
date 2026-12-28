"""Immutable models and validation helpers for distributed workers."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TypeVar

from ..engine.clock import Clock, SystemClock
from .errors import WorkerValidationError

DEFAULT_LEASE_TTL: float = 30.0
DEFAULT_HEARTBEAT_TIMEOUT: float = 30.0
DEFAULT_SHUTDOWN_TIMEOUT: float = 30.0
MAX_IDENTIFIER_LENGTH: int = 255

Duration = float | int | timedelta
ClockLike = Clock | Callable[[], datetime]
ModelT = TypeVar("ModelT")


def _validate_identifier(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkerValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > MAX_IDENTIFIER_LENGTH:
        raise WorkerValidationError(
            f"{field_name} must not exceed {MAX_IDENTIFIER_LENGTH} characters",
            details={"field": field_name, "length": len(value)},
        )
    return value


def _validate_optional_text(value: object, *, field_name: str) -> str | None:
    return None if value is None else _validate_identifier(value, field_name=field_name)


def _validate_int(value: object, *, field_name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        requirement = "positive" if minimum > 0 else "non-negative"
        raise WorkerValidationError(
            f"{field_name} must be a {requirement} integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _normalize_duration(
    value: object,
    *,
    field_name: str,
    allow_zero: bool = False,
) -> float:
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkerValidationError(
            f"{field_name} must be a finite duration",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    else:
        seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0 or (not allow_zero and seconds == 0):
        requirement = "non-negative" if allow_zero else "positive"
        raise WorkerValidationError(
            f"{field_name} must be a {requirement} finite duration",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise WorkerValidationError(
            f"{field_name} is outside the supported duration range",
            details={"field": field_name},
        ) from exc
    return seconds


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise WorkerValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _add_duration(value: datetime, seconds: float, *, field_name: str) -> datetime:
    try:
        return value + timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise WorkerValidationError(
            f"{field_name} is outside the supported duration range",
            details={"field": field_name},
        ) from exc


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        return SystemClock().now
    now_method = getattr(clock, "now", None)
    if callable(now_method):
        return now_method  # type: ignore[no-any-return]
    if callable(clock):
        return clock
    raise WorkerValidationError(
        "clock must provide now() or be callable",
        details={"field": "clock", "value_type": type(clock).__name__},
    )


def _current_time(clock: Callable[[], datetime]) -> datetime:
    return _normalize_timestamp(clock(), field_name="clock")


def _identifier_tuple(value: object, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise WorkerValidationError(
            f"{field_name} must be a tuple", details={"field": field_name}
        )
    return tuple(_validate_identifier(item, field_name=field_name) for item in value)


def _require_model(value: object, expected: type[ModelT], field_name: str) -> ModelT:
    if not isinstance(value, expected):
        raise WorkerValidationError(
            f"{field_name} must be a {expected.__name__}",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


@dataclass(frozen=True, slots=True)
class WorkerLease:
    """Immutable lease grant carrying a per-resource fencing token."""

    resource: str
    worker_id: str
    fencing_token: int
    acquired_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        acquired = _normalize_timestamp(self.acquired_at, field_name="acquired_at")
        expires = _normalize_timestamp(self.expires_at, field_name="expires_at")
        if expires <= acquired:
            raise WorkerValidationError(
                "expires_at must be later than acquired_at",
                details={"field": "expires_at"},
            )
        object.__setattr__(self, "resource", _validate_identifier(self.resource, field_name="resource"))
        object.__setattr__(self, "worker_id", _validate_identifier(self.worker_id, field_name="worker_id"))
        object.__setattr__(self, "fencing_token", _validate_int(self.fencing_token, field_name="fencing_token", minimum=1))
        object.__setattr__(self, "acquired_at", acquired)
        object.__setattr__(self, "expires_at", expires)

    @property
    def ttl(self) -> timedelta:
        return self.expires_at - self.acquired_at

    def is_expired(self, now: datetime) -> bool:
        """Return whether the lease is expired at *now* (expiry is inclusive)."""
        return _normalize_timestamp(now, field_name="now") >= self.expires_at


@dataclass(frozen=True, slots=True)
class TaskClaim:
    """Immutable binding between a task and an active fenced worker lease."""

    task_id: str
    resource: str
    worker_id: str
    fencing_token: int
    claimed_at: datetime
    lease_expires_at: datetime
    queue_receipt: str | None = None
    claim_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        claimed = _normalize_timestamp(self.claimed_at, field_name="claimed_at")
        expires = _normalize_timestamp(self.lease_expires_at, field_name="lease_expires_at")
        if expires <= claimed:
            raise WorkerValidationError(
                "lease_expires_at must be later than claimed_at",
                details={"field": "lease_expires_at"},
            )
        object.__setattr__(self, "task_id", _validate_identifier(self.task_id, field_name="task_id"))
        object.__setattr__(self, "resource", _validate_identifier(self.resource, field_name="resource"))
        object.__setattr__(self, "worker_id", _validate_identifier(self.worker_id, field_name="worker_id"))
        object.__setattr__(self, "fencing_token", _validate_int(self.fencing_token, field_name="fencing_token", minimum=1))
        object.__setattr__(self, "claimed_at", claimed)
        object.__setattr__(self, "lease_expires_at", expires)
        object.__setattr__(self, "queue_receipt", _validate_optional_text(self.queue_receipt, field_name="queue_receipt"))
        object.__setattr__(self, "claim_id", _validate_identifier(self.claim_id, field_name="claim_id"))


@dataclass(frozen=True, slots=True)
class HeartbeatRecord:
    """Latest heartbeat observed for a worker."""

    worker_id: str
    sequence: int
    last_seen_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        seen = _normalize_timestamp(self.last_seen_at, field_name="last_seen_at")
        expires = _normalize_timestamp(self.expires_at, field_name="expires_at")
        if expires <= seen:
            raise WorkerValidationError(
                "expires_at must be later than last_seen_at",
                details={"field": "expires_at"},
            )
        object.__setattr__(self, "worker_id", _validate_identifier(self.worker_id, field_name="worker_id"))
        object.__setattr__(self, "sequence", _validate_int(self.sequence, field_name="sequence", minimum=1))
        object.__setattr__(self, "last_seen_at", seen)
        object.__setattr__(self, "expires_at", expires)

    def is_expired(self, now: datetime) -> bool:
        """Return whether the heartbeat has timed out at *now*."""
        return _normalize_timestamp(now, field_name="now") >= self.expires_at


@dataclass(frozen=True, slots=True)
class ShutdownReport:
    """Outcome of a graceful worker shutdown attempt."""

    worker_id: str
    released_leases: tuple[str, ...]
    unreleased_leases: tuple[str, ...]
    completed_tasks: int
    abandoned_tasks: tuple[str, ...]
    timed_out: bool
    stopped_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.timed_out, bool):
            raise WorkerValidationError(
                "timed_out must be a boolean",
                details={"field": "timed_out", "value_type": type(self.timed_out).__name__},
            )
        object.__setattr__(self, "worker_id", _validate_identifier(self.worker_id, field_name="worker_id"))
        object.__setattr__(self, "released_leases", _identifier_tuple(self.released_leases, field_name="released_leases"))
        object.__setattr__(self, "unreleased_leases", _identifier_tuple(self.unreleased_leases, field_name="unreleased_leases"))
        object.__setattr__(self, "completed_tasks", _validate_int(self.completed_tasks, field_name="completed_tasks", minimum=0))
        object.__setattr__(self, "abandoned_tasks", _identifier_tuple(self.abandoned_tasks, field_name="abandoned_tasks"))
        object.__setattr__(self, "stopped_at", _normalize_timestamp(self.stopped_at, field_name="stopped_at"))

"""Immutable models and validation helpers for task queues."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..engine.clock import Clock, SystemClock
from .errors import QueueValidationError

DEFAULT_QUEUE_NAME: str = "default"
DEFAULT_MAX_ATTEMPTS: int = 3
DEFAULT_VISIBILITY_TIMEOUT: float = 60.0
DEFAULT_IDEMPOTENCY_WINDOW: float = 300.0
DEFAULT_BASE_BACKOFF: float = 1.0
DEFAULT_MAX_BACKOFF: float = 300.0
DEFAULT_REDIS_STREAM: str = "flowforge:queue"
DEFAULT_CONSUMER_GROUP: str = "flowforge-workers"
MAX_ERROR_LENGTH: int = 512
VISIBILITY_TIMEOUT_ERROR: str = "visibility timeout expired"

Duration = float | int | timedelta
ClockLike = Clock | Callable[[], datetime]


def _validate_non_empty_text(
    value: object,
    *,
    field_name: str,
    owner: str = "queue",
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QueueValidationError(
            f"{owner}.{field_name} must be a non-empty string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise QueueValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_limit_offset(limit: object, offset: object) -> tuple[int, int]:
    normalized_limit = _validate_positive_int(limit, field_name="limit")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise QueueValidationError(
            "offset must be a non-negative integer",
            details={"field": "offset", "value_type": type(offset).__name__},
        )
    return normalized_limit, offset


def _normalize_priority(value: object, *, field_name: str = "priority") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueueValidationError(
            f"{field_name} must be an integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _normalize_duration(
    value: object,
    *,
    field_name: str,
    allow_zero: bool = True,
) -> float:
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QueueValidationError(
            f"{field_name} must be a finite duration",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    else:
        seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0 or (not allow_zero and seconds <= 0):
        requirement = "non-negative" if allow_zero else "positive"
        raise QueueValidationError(
            f"{field_name} must be a {requirement} finite duration",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise QueueValidationError(
            f"{field_name} is outside the supported duration range",
            details={"field": field_name, "value_type": type(value).__name__},
        ) from exc
    return seconds


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise QueueValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise QueueValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value": value.isoformat()},
        )
    return value.astimezone(timezone.utc)


def _add_duration(
    value: datetime,
    seconds: float,
    *,
    field_name: str,
) -> datetime:
    try:
        return value + timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise QueueValidationError(
            f"{field_name} is outside the supported duration range",
            details={"field": field_name, "value_type": "float"},
        ) from exc


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        system_clock = SystemClock()
        return system_clock.now
    now_method = getattr(clock, "now", None)
    if callable(now_method):
        return now_method  # type: ignore[no-any-return]
    if callable(clock):
        return clock
    raise QueueValidationError(
        "clock must provide now() or be callable",
        details={"field": "clock", "value_type": type(clock).__name__},
    )


def _current_time(clock: Callable[[], datetime]) -> datetime:
    return _normalize_timestamp(clock(), field_name="clock")


def _clone_json(value: Any, *, path: str) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise QueueValidationError(
                f"QueueTask.payload at {path} must be a finite JSON number",
                details={"field": "payload", "path": path},
            )
        return value
    if isinstance(value, Mapping):
        cloned: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise QueueValidationError(
                    f"QueueTask.payload keys must be strings (at {path})",
                    details={
                        "field": "payload",
                        "path": path,
                        "key_type": type(key).__name__,
                    },
                )
            cloned[key] = _clone_json(nested, path=f"{path}.{key}")
        return cloned
    if isinstance(value, (list, tuple)):
        return [
            _clone_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    raise QueueValidationError(
        f"QueueTask.payload at {path} is not JSON-compatible: "
        f"{type(value).__name__}",
        details={
            "field": "payload",
            "path": path,
            "value_type": type(value).__name__,
        },
    )


def _normalize_payload(payload: object) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise QueueValidationError(
            "QueueTask.payload must be a mapping",
            details={"field": "payload", "value_type": type(payload).__name__},
        )
    cloned = _clone_json(payload, path="payload")
    if not isinstance(cloned, dict):
        raise QueueValidationError(
            "QueueTask.payload must be a mapping",
            details={"field": "payload", "value_type": type(payload).__name__},
        )
    return cloned


def _normalize_headers(headers: object) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise QueueValidationError(
            "QueueTask.headers must be a mapping",
            details={"field": "headers", "value_type": type(headers).__name__},
        )
    cloned: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not key.strip():
            raise QueueValidationError(
                "QueueTask.headers keys must be non-empty strings",
                details={"field": "headers", "key_type": type(key).__name__},
            )
        if not isinstance(value, str):
            raise QueueValidationError(
                "QueueTask.headers values must be strings",
                details={"field": "headers", "value_type": type(value).__name__},
            )
        cloned[key] = value
    return cloned


def _normalize_error(error: object) -> str | None:
    if error is None:
        return None
    if not isinstance(error, str):
        raise QueueValidationError(
            "error must be a string or None",
            details={"field": "error", "value_type": type(error).__name__},
        )
    if not error.strip():
        return None
    return error[:MAX_ERROR_LENGTH]


def _validate_optional_consumer(consumer: object) -> str | None:
    if consumer is None:
        return None
    return _validate_non_empty_text(consumer, field_name="consumer", owner="queue")


@dataclass(frozen=True, slots=True)
class QueueTask:
    """Immutable task message submitted to a queue.

    ``payload`` is validated as JSON-compatible data and deep-copied so
    later mutations by the caller do not affect the queue. ``max_attempts``
    may be omitted; the queue resolves it to its configured default when the
    task is enqueued and returns the resolved value in result snapshots.
    """

    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    payload: Mapping[str, Any] = field(default_factory=dict)
    priority: int = 0
    max_attempts: int | None = None
    idempotency_key: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        task_id = _validate_non_empty_text(
            self.task_id,
            field_name="task_id",
            owner="QueueTask",
        )
        priority = _normalize_priority(self.priority, field_name="QueueTask.priority")
        max_attempts = (
            None
            if self.max_attempts is None
            else _validate_positive_int(
                self.max_attempts,
                field_name="QueueTask.max_attempts",
            )
        )
        idempotency_key = self.idempotency_key
        if idempotency_key is not None:
            idempotency_key = _validate_non_empty_text(
                idempotency_key,
                field_name="idempotency_key",
                owner="QueueTask",
            )
        payload = _normalize_payload(self.payload)
        headers = _normalize_headers(self.headers)
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "priority", priority)
        object.__setattr__(self, "max_attempts", max_attempts)
        object.__setattr__(self, "idempotency_key", idempotency_key)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "headers", headers)


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    """Result of enqueueing a task, including idempotency duplicate status."""

    task: QueueTask
    duplicate: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.task, QueueTask):
            raise QueueValidationError(
                "EnqueueResult.task must be a QueueTask",
                details={"field": "task", "value_type": type(self.task).__name__},
            )
        if not isinstance(self.duplicate, bool):
            raise QueueValidationError(
                "EnqueueResult.duplicate must be a boolean",
                details={
                    "field": "duplicate",
                    "value_type": type(self.duplicate).__name__,
                },
            )


@dataclass(frozen=True, slots=True)
class ClaimedTask:
    """Task delivery lease returned by ``claim`` or ``dequeue``.

    ``receipt`` is an opaque handle required by ``ack`` and ``nack``. Once a
    claim's visibility timeout expires and another worker reclaims the task,
    the old receipt is no longer accepted.
    """

    task: QueueTask
    receipt: str
    attempt: int
    claimed_at: datetime
    visibility_deadline: datetime
    consumer: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.task, QueueTask):
            raise QueueValidationError(
                "ClaimedTask.task must be a QueueTask",
                details={"field": "task", "value_type": type(self.task).__name__},
            )
        receipt = _validate_non_empty_text(
            self.receipt,
            field_name="receipt",
            owner="ClaimedTask",
        )
        attempt = _validate_positive_int(
            self.attempt,
            field_name="ClaimedTask.attempt",
        )
        claimed_at = _normalize_timestamp(
            self.claimed_at,
            field_name="ClaimedTask.claimed_at",
        )
        visibility_deadline = _normalize_timestamp(
            self.visibility_deadline,
            field_name="ClaimedTask.visibility_deadline",
        )
        if visibility_deadline < claimed_at:
            raise QueueValidationError(
                "ClaimedTask.visibility_deadline must not precede claimed_at",
                details={"field": "visibility_deadline"},
            )
        consumer = _validate_optional_consumer(self.consumer)
        object.__setattr__(self, "receipt", receipt)
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "claimed_at", claimed_at)
        object.__setattr__(self, "visibility_deadline", visibility_deadline)
        object.__setattr__(self, "consumer", consumer)


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """Task that exhausted its retry budget and was moved to dead letters."""

    letter_id: str
    task: QueueTask
    attempts: int
    failed_at: datetime
    last_error: str | None = None

    def __post_init__(self) -> None:
        letter_id = _validate_non_empty_text(
            self.letter_id,
            field_name="letter_id",
            owner="DeadLetter",
        )
        if not isinstance(self.task, QueueTask):
            raise QueueValidationError(
                "DeadLetter.task must be a QueueTask",
                details={"field": "task", "value_type": type(self.task).__name__},
            )
        attempts = _validate_positive_int(
            self.attempts,
            field_name="DeadLetter.attempts",
        )
        failed_at = _normalize_timestamp(
            self.failed_at,
            field_name="DeadLetter.failed_at",
        )
        last_error = _normalize_error(self.last_error)
        object.__setattr__(self, "letter_id", letter_id)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "failed_at", failed_at)
        object.__setattr__(self, "last_error", last_error)


def _clone_task(task: QueueTask) -> QueueTask:
    if not isinstance(task, QueueTask):
        raise QueueValidationError(
            "task must be a QueueTask",
            details={"field": "task", "value_type": type(task).__name__},
        )
    return QueueTask(
        task_id=task.task_id,
        payload=task.payload,
        priority=task.priority,
        max_attempts=task.max_attempts,
        idempotency_key=task.idempotency_key,
        headers=task.headers,
    )


def _resolve_task(task: QueueTask, default_max_attempts: int) -> QueueTask:
    if not isinstance(task, QueueTask):
        raise QueueValidationError(
            "enqueue expects a QueueTask",
            details={"field": "task", "value_type": type(task).__name__},
        )
    return QueueTask(
        task_id=task.task_id,
        payload=task.payload,
        priority=task.priority,
        max_attempts=(
            default_max_attempts
            if task.max_attempts is None
            else task.max_attempts
        ),
        idempotency_key=task.idempotency_key,
        headers=task.headers,
    )


def _receipt_from(target: ClaimedTask | str) -> str:
    if isinstance(target, ClaimedTask):
        receipt = target.receipt
    elif isinstance(target, str):
        receipt = target
    else:
        raise QueueValidationError(
            "receipt must be a ClaimedTask or non-empty string",
            details={"field": "receipt", "value_type": type(target).__name__},
        )
    return _validate_non_empty_text(
        receipt,
        field_name="receipt",
        owner="queue",
    )


__all__ = [
    "ClockLike",
    "DEFAULT_BASE_BACKOFF",
    "DEFAULT_CONSUMER_GROUP",
    "DEFAULT_IDEMPOTENCY_WINDOW",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_BACKOFF",
    "DEFAULT_QUEUE_NAME",
    "DEFAULT_REDIS_STREAM",
    "DEFAULT_VISIBILITY_TIMEOUT",
    "MAX_ERROR_LENGTH",
    "VISIBILITY_TIMEOUT_ERROR",
    "ClaimedTask",
    "DeadLetter",
    "Duration",
    "EnqueueResult",
    "QueueTask",
]

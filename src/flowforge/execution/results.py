"""Task result models and the fenced in-memory result store."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Final, Protocol, runtime_checkable

from .errors import (
    ResultConflictError,
    ResultValidationError,
    StaleFencingTokenError,
)

DEFAULT_RESULT_TTL: Final[float] = 3600.0
MAX_PAGE_LIMIT: Final[int] = 1000
MAX_RESULT_OUTPUT_BYTES: Final[int] = 1024 * 1024
MAX_ERROR_TYPE_LENGTH: Final[int] = 128
MAX_ERROR_MESSAGE_LENGTH: Final[int] = 4096
MAX_IDENTIFIER_LENGTH: Final[int] = 255

Duration = float | int | timedelta


class TaskStatus(StrEnum):
    """Terminal status of one distributed task attempt."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


TaskResultStatus = TaskStatus


@runtime_checkable
class Clock(Protocol):
    """Minimal clock interface accepted by the result store."""

    def now(self) -> datetime:
        """Return the current timezone-aware timestamp."""


ClockLike = Clock | Callable[[], datetime]


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResultValidationError(
            f"{field_name} must be a non-empty string",
            field=field_name,
            reason="invalid_text",
            details={"value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise ResultValidationError(
            f"{field_name} must not exceed {max_length} characters",
            field=field_name,
            reason="too_long",
            details={"length": len(value), "max_length": max_length},
        )
    if "\x00" in value:
        raise ResultValidationError(
            f"{field_name} must not contain NUL characters",
            field=field_name,
            reason="control_character",
        )
    return value


def _validate_optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ResultValidationError(
            f"{field_name} must be a string or None",
            field=field_name,
            reason="invalid_text",
            details={"value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise ResultValidationError(
            f"{field_name} must not exceed {max_length} characters",
            field=field_name,
            reason="too_long",
            details={"length": len(value), "max_length": max_length},
        )
    if "\x00" in value:
        raise ResultValidationError(
            f"{field_name} must not contain NUL characters",
            field=field_name,
            reason="control_character",
        )
    return value


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ResultValidationError(
            f"{field_name} must be a positive integer",
            field=field_name,
            reason="invalid_integer",
            details={"value_type": type(value).__name__},
        )
    return value


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ResultValidationError(
            f"{field_name} must be a timezone-aware datetime",
            field=field_name,
            reason="invalid_datetime",
            details={"value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _clone_json(value: object, *, path: str) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ResultValidationError(
                f"output at {path} must contain only finite numbers",
                field="output",
                reason="non_finite_number",
                details={"path": path},
            )
        return value
    if isinstance(value, Mapping):
        cloned: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ResultValidationError(
                    f"output keys must be strings (at {path})",
                    field="output",
                    reason="non_string_key",
                    details={"path": path, "key_type": type(key).__name__},
                )
            cloned[key] = _clone_json(nested, path=f"{path}.{key}")
        return cloned
    if isinstance(value, (list, tuple)):
        return [
            _clone_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    raise ResultValidationError(
        f"output at {path} is not JSON-compatible: {type(value).__name__}",
        field="output",
        reason="non_json_value",
        details={"path": path, "value_type": type(value).__name__},
    )


def _normalize_output(output: object) -> Any:
    normalized = _clone_json(output, path="output")
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_RESULT_OUTPUT_BYTES:
        raise ResultValidationError(
            f"output exceeds {MAX_RESULT_OUTPUT_BYTES} bytes",
            field="output",
            reason="output_too_large",
            details={"size": len(encoded), "limit": MAX_RESULT_OUTPUT_BYTES},
        )
    return normalized


def _normalize_status(value: object) -> TaskStatus:
    if isinstance(value, TaskStatus):
        return value
    if isinstance(value, str):
        try:
            return TaskStatus(value)
        except ValueError:
            pass
    raise ResultValidationError(
        "status must be a TaskStatus value",
        field="status",
        reason="invalid_status",
        details={"value": repr(value)},
    )


def _normalize_duration(value: object, *, field_name: str) -> float:
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResultValidationError(
            f"{field_name} must be a finite duration",
            field=field_name,
            reason="invalid_duration",
            details={"value_type": type(value).__name__},
        )
    else:
        seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ResultValidationError(
            f"{field_name} must be a positive finite duration",
            field=field_name,
            reason="invalid_duration",
        )
    try:
        timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise ResultValidationError(
            f"{field_name} is outside the supported duration range",
            field=field_name,
            reason="invalid_duration",
        ) from exc
    return seconds


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    now_method = getattr(clock, "now", None)
    if callable(now_method):
        return now_method  # type: ignore[no-any-return]
    if callable(clock):
        return clock
    raise ResultValidationError(
        "clock must provide now() or be callable",
        field="clock",
        reason="invalid_clock",
        details={"value_type": type(clock).__name__},
    )


def _validate_limit_offset(limit: object, offset: object) -> tuple[int, int]:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > MAX_PAGE_LIMIT
    ):
        raise ResultValidationError(
            f"limit must be an integer between 1 and {MAX_PAGE_LIMIT}",
            field="limit",
            reason="invalid_limit",
            details={"value": repr(limit)},
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ResultValidationError(
            "offset must be a non-negative integer",
            field="offset",
            reason="invalid_offset",
            details={"value": repr(offset)},
        )
    return limit, offset


@dataclass(frozen=True, slots=True)
class TaskResult:
    """Immutable, validated outcome of one distributed task attempt."""

    task_id: str
    run_id: str = ""
    status: TaskStatus = TaskStatus.SUCCEEDED
    output: Any = None
    error_type: str | None = None
    error_message: str | None = None
    worker_id: str = ""
    fencing_token: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    attempt: int = 1

    def __post_init__(self) -> None:
        task_id = _validate_text(self.task_id, field_name="task_id")
        run_id = (
            ""
            if self.run_id == ""
            else _validate_text(self.run_id, field_name="run_id")
        )
        status = _normalize_status(self.status)
        output = _normalize_output(self.output)
        error_type = _validate_optional_text(
            self.error_type,
            field_name="error_type",
            max_length=MAX_ERROR_TYPE_LENGTH,
        )
        error_message = _validate_optional_text(
            self.error_message,
            field_name="error_message",
            max_length=MAX_ERROR_MESSAGE_LENGTH,
        )
        worker_id = _validate_text(self.worker_id, field_name="worker_id")
        fencing_token = _validate_positive_int(
            self.fencing_token,
            field_name="fencing_token",
        )
        if self.started_at is None or self.finished_at is None:
            raise ResultValidationError(
                "started_at and finished_at are required",
                field="started_at" if self.started_at is None else "finished_at",
                reason="missing_timestamp",
            )
        started_at = _normalize_timestamp(self.started_at, field_name="started_at")
        finished_at = _normalize_timestamp(self.finished_at, field_name="finished_at")
        if finished_at < started_at:
            raise ResultValidationError(
                "finished_at must not be earlier than started_at",
                field="finished_at",
                reason="invalid_timestamp_order",
                details={
                    "started_at": started_at.isoformat(),
                    "finished_at": finished_at.isoformat(),
                },
            )
        attempt = _validate_positive_int(self.attempt, field_name="attempt")
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "output", output)
        object.__setattr__(self, "error_type", error_type)
        object.__setattr__(self, "error_message", error_message)
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "fencing_token", fencing_token)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "attempt", attempt)

    @property
    def duration_seconds(self) -> float:
        """Return the wall-clock duration between start and finish."""

        assert self.started_at is not None and self.finished_at is not None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def is_success(self) -> bool:
        """Return whether the task completed successfully."""

        return self.status is TaskStatus.SUCCEEDED


def _clone_result(result: TaskResult) -> TaskResult:
    if not isinstance(result, TaskResult):
        raise ResultValidationError(
            "Expected a TaskResult",
            reason="invalid_type",
            details={"value_type": type(result).__name__},
        )
    return TaskResult(
        task_id=result.task_id,
        run_id=result.run_id,
        status=result.status,
        output=result.output,
        error_type=result.error_type,
        error_message=result.error_message,
        worker_id=result.worker_id,
        fencing_token=result.fencing_token,
        started_at=result.started_at,
        finished_at=result.finished_at,
        attempt=result.attempt,
    )


@dataclass(frozen=True, slots=True)
class ResultStoreStats:
    """Immutable snapshot of in-memory result-store counters."""

    puts: int = 0
    idempotent_hits: int = 0
    conflicts: int = 0
    stale_rejections: int = 0
    expired_purged: int = 0
    gets: int = 0
    get_hits: int = 0
    get_misses: int = 0
    size: int = 0

    def as_dict(self) -> dict[str, int]:
        """Return the counters as a plain dictionary."""

        return {
            "puts": self.puts,
            "idempotent_hits": self.idempotent_hits,
            "conflicts": self.conflicts,
            "stale_rejections": self.stale_rejections,
            "expired_purged": self.expired_purged,
            "gets": self.gets,
            "get_hits": self.get_hits,
            "get_misses": self.get_misses,
            "size": self.size,
        }

    def __getitem__(self, key: str) -> int:
        try:
            return self.as_dict()[key]
        except KeyError:
            raise KeyError(key) from None

    def __iter__(self) -> Iterator[str]:
        return iter(self.as_dict())

    def __len__(self) -> int:
        return len(self.as_dict())

    def get(self, key: str, default: int | None = None) -> int | None:
        """Return a counter value with a mapping-style default."""

        return self.as_dict().get(key, default)


@runtime_checkable
class ResultStore(Protocol):
    """Port for persisting and querying fenced task results."""

    def put(self, result: TaskResult) -> TaskResult:
        """Store *result* using fencing-token compare-and-set semantics."""

    def get(self, task_id: str) -> TaskResult | None:
        """Return the live result for *task_id*, or ``None``."""

    def list(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskResult]:
        """Return a page of results belonging to *run_id*."""

    def purge_expired(self) -> int:
        """Remove expired results and return the number purged."""

    def stats(self) -> ResultStoreStats:
        """Return a snapshot of store counters."""


@dataclass(slots=True)
class _StoredResult:
    result: TaskResult
    expires_at: datetime
    sequence: int


class InMemoryResultStore:
    """Thread-safe reference result store with fencing CAS and TTL expiry.

    Results are keyed by ``task_id``. A write with a higher fencing token
    replaces the stored result; a lower token is rejected; an equal token is
    idempotent only when the complete result is identical.
    """

    def __init__(
        self,
        ttl: Duration = DEFAULT_RESULT_TTL,
        *,
        clock: ClockLike | None = None,
    ) -> None:
        self._ttl_seconds = _normalize_duration(ttl, field_name="ttl")
        self._clock = _resolve_clock(clock)
        self._lock = threading.RLock()
        self._entries: dict[str, _StoredResult] = {}
        self._sequence = 0
        self._puts = 0
        self._idempotent_hits = 0
        self._conflicts = 0
        self._stale_rejections = 0
        self._expired_purged = 0
        self._gets = 0
        self._get_hits = 0
        self._get_misses = 0

    @property
    def ttl(self) -> timedelta:
        """Return the configured result retention TTL."""

        return timedelta(seconds=self._ttl_seconds)

    def _now(self) -> datetime:
        return _normalize_timestamp(self._clock(), field_name="clock")

    def _purge_expired_locked(self, now: datetime) -> int:
        expired = [
            task_id
            for task_id, entry in self._entries.items()
            if entry.expires_at <= now
        ]
        for task_id in expired:
            del self._entries[task_id]
        self._expired_purged += len(expired)
        return len(expired)

    def put(self, result: TaskResult) -> TaskResult:
        """Store *result* with fenced compare-and-set semantics.

        Raises:
            StaleFencingTokenError: The supplied token is lower than stored.
            ResultConflictError: The token matches but result content differs.
        """

        candidate = _clone_result(result)
        now = self._now()
        with self._lock:
            self._purge_expired_locked(now)
            existing = self._entries.get(candidate.task_id)
            if existing is None:
                self._sequence += 1
                self._entries[candidate.task_id] = _StoredResult(
                    result=candidate,
                    expires_at=now + timedelta(seconds=self._ttl_seconds),
                    sequence=self._sequence,
                )
                self._puts += 1
                return _clone_result(candidate)
            stored = existing.result
            if candidate.fencing_token < stored.fencing_token:
                self._stale_rejections += 1
                raise StaleFencingTokenError(
                    candidate.task_id,
                    provided=candidate.fencing_token,
                    stored=stored.fencing_token,
                )
            if candidate.fencing_token == stored.fencing_token:
                if candidate == stored:
                    self._idempotent_hits += 1
                    return _clone_result(stored)
                self._conflicts += 1
                raise ResultConflictError(
                    candidate.task_id,
                    fencing_token=candidate.fencing_token,
                )
            self._sequence += 1
            self._entries[candidate.task_id] = _StoredResult(
                result=candidate,
                expires_at=now + timedelta(seconds=self._ttl_seconds),
                sequence=self._sequence,
            )
            self._puts += 1
            return _clone_result(candidate)

    def get(self, task_id: str) -> TaskResult | None:
        """Return the live result for *task_id*, or ``None`` when absent/expired."""

        normalized = _validate_text(task_id, field_name="task_id")
        now = self._now()
        with self._lock:
            self._purge_expired_locked(now)
            self._gets += 1
            entry = self._entries.get(normalized)
            if entry is None:
                self._get_misses += 1
                return None
            self._get_hits += 1
            return _clone_result(entry.result)

    def list(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskResult]:
        """Return a stable page of live results for *run_id*."""

        normalized_run_id = _validate_text(run_id, field_name="run_id")
        normalized_limit, normalized_offset = _validate_limit_offset(limit, offset)
        now = self._now()
        with self._lock:
            self._purge_expired_locked(now)
            matching = [
                entry
                for entry in self._entries.values()
                if entry.result.run_id == normalized_run_id
            ]
            matching.sort(
                key=lambda entry: (
                    entry.result.finished_at,
                    entry.result.task_id,
                    entry.sequence,
                )
            )
            page = matching[normalized_offset : normalized_offset + normalized_limit]
            return [_clone_result(entry.result) for entry in page]

    def list_results(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskResult]:
        """Alias for :meth:`list` for callers avoiding the built-in name."""

        return self.list(run_id, limit=limit, offset=offset)

    def list_by_run(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskResult]:
        """Alias for :meth:`list` keyed by workflow run ID."""

        return self.list(run_id, limit=limit, offset=offset)

    def purge_expired(self) -> int:
        """Remove expired entries and return the count removed."""

        now = self._now()
        with self._lock:
            return self._purge_expired_locked(now)

    def stats(self) -> ResultStoreStats:
        """Return a thread-safe snapshot of counters after pruning expired entries."""

        now = self._now()
        with self._lock:
            self._purge_expired_locked(now)
            return ResultStoreStats(
                puts=self._puts,
                idempotent_hits=self._idempotent_hits,
                conflicts=self._conflicts,
                stale_rejections=self._stale_rejections,
                expired_purged=self._expired_purged,
                gets=self._gets,
                get_hits=self._get_hits,
                get_misses=self._get_misses,
                size=len(self._entries),
            )

    def __len__(self) -> int:
        now = self._now()
        with self._lock:
            self._purge_expired_locked(now)
            return len(self._entries)


__all__ = [
    "Clock",
    "ClockLike",
    "DEFAULT_RESULT_TTL",
    "Duration",
    "InMemoryResultStore",
    "MAX_ERROR_MESSAGE_LENGTH",
    "MAX_ERROR_TYPE_LENGTH",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_PAGE_LIMIT",
    "MAX_RESULT_OUTPUT_BYTES",
    "ResultConflictError",
    "ResultStore",
    "ResultStoreStats",
    "ResultValidationError",
    "StaleFencingTokenError",
    "TaskResult",
    "TaskResultStatus",
    "TaskStatus",
]

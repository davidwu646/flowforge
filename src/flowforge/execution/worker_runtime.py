"""Worker runtime, task source, metrics, and handler registry.

The runtime is transport-agnostic: it consumes a :class:`TaskSource`, executes
handlers from a :class:`HandlerRegistry`, and writes immutable
:class:`~flowforge.execution.results.TaskResult` records to a ``ResultStore``.
The included :class:`InMemoryTaskSource` is a thread-safe reference queue with
visibility timeouts, fencing tokens, delayed retries, priority ordering, and a
dead-letter queue.
"""

from __future__ import annotations

import heapq
import inspect
import math
import random
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Final, Protocol, TypeAlias, runtime_checkable

from .cancellation import (
    CancellationError,
    CancellationRegistry,
    CancellationToken,
)
from .envelope import TaskEnvelope
from .errors import (
    ExecutionError,
    ExecutionValidationError,
    ResultError,
    StaleFencingTokenError,
    describe_error,
)
from .results import (
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_ERROR_TYPE_LENGTH,
    ClockLike,
    InMemoryResultStore,
    ResultStore,
    TaskResult,
    TaskStatus,
)

DEFAULT_DURATION_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
TASK_DEADLINE_REASON: Final[str] = "task deadline exceeded"

Handler: TypeAlias = Callable[..., Any]
LifecycleHook: TypeAlias = Callable[..., None]


class HandlerNotFoundError(ExecutionError):
    """Raised when no handler is registered for an envelope's node type/name."""

    code = "HANDLER_NOT_FOUND"

    def __init__(self, envelope: TaskEnvelope, *, candidates: Iterable[str]) -> None:
        candidate_list = list(candidates)
        self.task_id = envelope.task_id
        self.node_id = envelope.node_id
        self.candidates = candidate_list
        super().__init__(
            f"No handler registered for task {envelope.task_id!r} "
            f"(node {envelope.node_id!r})",
            details={
                "task_id": envelope.task_id,
                "node_id": envelope.node_id,
                "candidates": candidate_list,
            },
        )


class TaskSourceError(ExecutionError):
    """Base class for task-source failures."""

    code = "TASK_SOURCE_ERROR"


class WorkerRuntimeError(ExecutionError):
    """Base class for worker-runtime failures."""

    code = "WORKER_RUNTIME_ERROR"


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    now_method = getattr(clock, "now", None)
    if callable(now_method):
        return now_method  # type: ignore[no-any-return]
    if callable(clock):
        return clock
    raise ExecutionValidationError(
        "clock must provide now() or be callable",
        details={"value_type": type(clock).__name__},
    )


def _resolve_monotonic(
    clock: ClockLike | None,
    monotonic: Callable[[], float] | None,
) -> Callable[[], float]:
    if monotonic is not None:
        if not callable(monotonic):
            raise ExecutionValidationError(
                "monotonic must be callable",
                details={"value_type": type(monotonic).__name__},
            )
        return monotonic
    monotonic_method = getattr(clock, "monotonic", None)
    if callable(monotonic_method):
        return monotonic_method  # type: ignore[no-any-return]
    if clock is not None and not hasattr(clock, "now") and callable(clock):
        return clock  # type: ignore[return-value]
    return time.monotonic


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ExecutionValidationError(
            f"{field_name} must be a datetime",
            details={"value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_text(
    value: object,
    *,
    field_name: str,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ExecutionValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be non-empty",
            details={"field": field_name},
        )
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return value


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 1",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_nonnegative_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 0",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_duration(
    value: object,
    *,
    field_name: str,
    minimum: float = 0.0,
    exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionValidationError(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ExecutionValidationError(
            f"{field_name} must be finite",
            details={"field": field_name},
        )
    if exclusive:
        if seconds <= minimum:
            raise ExecutionValidationError(
                f"{field_name} must be > {minimum}",
                details={"field": field_name, "value": seconds},
            )
    elif seconds < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be >= {minimum}",
            details={"field": field_name, "value": seconds},
        )
    return seconds


def _format_bucket(bound: float) -> str:
    return f"{bound:g}"


def _invoke_handler(
    handler: Handler,
    envelope: TaskEnvelope,
    token: CancellationToken,
) -> Any:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(envelope, token)
    positional = [
        parameter
        for parameter in signature.parameters.values()
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
    ]
    if any(parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in positional):
        return handler(envelope, token)
    if len(positional) >= 2:
        return handler(envelope, token)
    if len(positional) == 1:
        return handler(envelope)
    return handler()


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """Configuration for :class:`WorkerRuntime`."""

    worker_id: str = "worker"
    concurrency: int = 4
    poll_interval: float = 0.1
    visibility_timeout: float = 30.0
    heartbeat_interval: float = 10.0
    graceful_shutdown_timeout: float = 30.0
    max_tasks_per_poll: int = 1
    base_backoff: float = 0.5
    backoff_multiplier: float = 2.0
    max_backoff: float = 30.0
    backoff_jitter: float = 0.2
    backoff_seed: int | None = None
    duration_buckets: tuple[float, ...] = DEFAULT_DURATION_BUCKETS

    def __post_init__(self) -> None:
        worker_id = _validate_text(self.worker_id, field_name="worker_id")
        concurrency = _validate_positive_int(self.concurrency, field_name="concurrency")
        poll_interval = _validate_duration(
            self.poll_interval,
            field_name="poll_interval",
        )
        visibility_timeout = _validate_duration(
            self.visibility_timeout,
            field_name="visibility_timeout",
            exclusive=True,
        )
        heartbeat_interval = _validate_duration(
            self.heartbeat_interval,
            field_name="heartbeat_interval",
        )
        graceful_shutdown_timeout = _validate_duration(
            self.graceful_shutdown_timeout,
            field_name="graceful_shutdown_timeout",
        )
        max_tasks_per_poll = _validate_positive_int(
            self.max_tasks_per_poll,
            field_name="max_tasks_per_poll",
        )
        base_backoff = _validate_duration(
            self.base_backoff,
            field_name="base_backoff",
        )
        backoff_multiplier = _validate_duration(
            self.backoff_multiplier,
            field_name="backoff_multiplier",
            minimum=1.0,
        )
        max_backoff = _validate_duration(
            self.max_backoff,
            field_name="max_backoff",
        )
        backoff_jitter = _validate_duration(
            self.backoff_jitter,
            field_name="backoff_jitter",
        )
        if backoff_jitter > 1.0:
            raise ExecutionValidationError(
                "backoff_jitter must be between 0 and 1",
                details={"backoff_jitter": backoff_jitter},
            )
        if self.backoff_seed is not None and (
            isinstance(self.backoff_seed, bool) or not isinstance(self.backoff_seed, int)
        ):
            raise ExecutionValidationError(
                "backoff_seed must be an integer or None",
                details={"value_type": type(self.backoff_seed).__name__},
            )
        raw_buckets = tuple(self.duration_buckets)
        if not raw_buckets:
            raise ExecutionValidationError("duration_buckets must not be empty")
        buckets: list[float] = []
        previous = -1.0
        for bound in raw_buckets:
            normalized = _validate_duration(
                bound,
                field_name="duration_buckets",
                exclusive=True,
            )
            if normalized <= previous:
                raise ExecutionValidationError(
                    "duration_buckets must be strictly increasing",
                    details={"duration_buckets": raw_buckets},
                )
            buckets.append(normalized)
            previous = normalized
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "concurrency", concurrency)
        object.__setattr__(self, "poll_interval", poll_interval)
        object.__setattr__(self, "visibility_timeout", visibility_timeout)
        object.__setattr__(self, "heartbeat_interval", heartbeat_interval)
        object.__setattr__(
            self,
            "graceful_shutdown_timeout",
            graceful_shutdown_timeout,
        )
        object.__setattr__(self, "max_tasks_per_poll", max_tasks_per_poll)
        object.__setattr__(self, "base_backoff", base_backoff)
        object.__setattr__(self, "backoff_multiplier", backoff_multiplier)
        object.__setattr__(self, "max_backoff", max_backoff)
        object.__setattr__(self, "backoff_jitter", backoff_jitter)
        object.__setattr__(self, "duration_buckets", tuple(buckets))


WorkerRuntimeConfig = WorkerConfig


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    """Structured worker lifecycle event delivered to callback hooks."""

    name: str
    timestamp: datetime
    worker_id: str
    task_id: str | None = None
    run_id: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        normalized_name = _validate_text(self.name, field_name="name")
        timestamp = _normalize_timestamp(self.timestamp, field_name="timestamp")
        worker_id = _validate_text(self.worker_id, field_name="worker_id")
        task_id = (
            None if self.task_id is None else _validate_text(self.task_id, field_name="task_id")
        )
        run_id = (
            None if self.run_id is None else _validate_text(self.run_id, field_name="run_id")
        )
        object.__setattr__(self, "name", normalized_name)
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible event document."""

        return {
            "event": self.name,
            "name": self.name,
            "timestamp": self.timestamp.isoformat().replace("+00:00", "Z"),
            "worker_id": self.worker_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "data": dict(self.data),
        }

    def __getitem__(self, key: str) -> Any:
        document = self.as_dict()
        if key in document:
            return document[key]
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        """Return a top-level or nested data field."""

        try:
            return self[key]
        except KeyError:
            return default


@dataclass(frozen=True, slots=True)
class WorkerMetricsSnapshot:
    """Immutable snapshot of worker counters and duration histogram."""

    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    retried: int = 0
    dead_lettered: int = 0
    cancelled: int = 0
    timed_out: int = 0
    in_flight: int = 0
    duration_count: int = 0
    duration_sum: float = 0.0
    duration_buckets: Mapping[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return counters and histogram data as a plain dictionary."""

        return {
            "claimed": self.claimed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "retried": self.retried,
            "dead_lettered": self.dead_lettered,
            "cancelled": self.cancelled,
            "timed_out": self.timed_out,
            "in_flight": self.in_flight,
            "duration_count": self.duration_count,
            "duration_sum": self.duration_sum,
            "duration_buckets": dict(self.duration_buckets),
        }

    @property
    def histogram(self) -> dict[str, Any]:
        """Return Prometheus-style histogram metadata and bucket counts."""

        return {
            "count": self.duration_count,
            "sum": self.duration_sum,
            "buckets": dict(self.duration_buckets),
        }

    @property
    def handler_duration_buckets(self) -> Mapping[str, int]:
        """Alias for the cumulative handler-duration buckets."""

        return self.duration_buckets

    @property
    def counters(self) -> dict[str, int]:
        """Return only the monotonically increasing counters."""

        return {
            "claimed": self.claimed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "retried": self.retried,
            "dead_lettered": self.dead_lettered,
            "cancelled": self.cancelled,
            "timed_out": self.timed_out,
        }

    def __getitem__(self, key: str) -> Any:
        return self.as_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.as_dict())

    def __len__(self) -> int:
        return len(self.as_dict())

    def get(self, key: str, default: Any = None) -> Any:
        """Return a snapshot field with mapping-style default handling."""

        return self.as_dict().get(key, default)


class WorkerMetrics:
    """Thread-safe worker counters, in-flight gauge, and duration histogram."""

    _COUNTER_NAMES: Final[frozenset[str]] = frozenset(
        {
            "claimed",
            "succeeded",
            "failed",
            "retried",
            "dead_lettered",
            "cancelled",
            "timed_out",
        }
    )

    def __init__(self, buckets: tuple[float, ...] = DEFAULT_DURATION_BUCKETS) -> None:
        normalized = tuple(
            _validate_duration(bound, field_name="buckets", exclusive=True)
            for bound in buckets
        )
        if not normalized:
            raise ExecutionValidationError("buckets must not be empty")
        if any(
            current <= previous
            for previous, current in zip(normalized, normalized[1:], strict=False)
        ):
            raise ExecutionValidationError("buckets must be strictly increasing")
        self._lock = threading.RLock()
        self._counters: dict[str, int] = {name: 0 for name in self._COUNTER_NAMES}
        self._in_flight = 0
        self._buckets = normalized
        self._bucket_counts = [0] * len(normalized)
        self._duration_count = 0
        self._duration_sum = 0.0

    def increment(self, name: str, amount: int = 1) -> int:
        """Increment a named counter and return its new value."""

        if name not in self._COUNTER_NAMES:
            raise ExecutionValidationError(
                f"Unknown metric counter {name!r}",
                details={"counter": name},
            )
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ExecutionValidationError(
                "amount must be a non-negative integer",
                details={"amount": repr(amount)},
            )
        with self._lock:
            self._counters[name] += amount
            return self._counters[name]

    def adjust_in_flight(self, delta: int) -> int:
        """Adjust the in-flight gauge and return its new value."""

        if isinstance(delta, bool) or not isinstance(delta, int):
            raise ExecutionValidationError("delta must be an integer")
        with self._lock:
            next_value = self._in_flight + delta
            if next_value < 0:
                raise ExecutionValidationError("in_flight gauge must not be negative")
            self._in_flight = next_value
            return next_value

    def observe_duration(self, seconds: float) -> None:
        """Record one handler duration in seconds."""

        duration = _validate_duration(seconds, field_name="seconds")
        with self._lock:
            self._duration_count += 1
            self._duration_sum += duration
            for index, bound in enumerate(self._buckets):
                if duration <= bound:
                    self._bucket_counts[index] += 1

    @property
    def claimed(self) -> int:
        with self._lock:
            return self._counters["claimed"]

    @property
    def succeeded(self) -> int:
        with self._lock:
            return self._counters["succeeded"]

    @property
    def failed(self) -> int:
        with self._lock:
            return self._counters["failed"]

    @property
    def retried(self) -> int:
        with self._lock:
            return self._counters["retried"]

    @property
    def dead_lettered(self) -> int:
        with self._lock:
            return self._counters["dead_lettered"]

    @property
    def cancelled(self) -> int:
        with self._lock:
            return self._counters["cancelled"]

    @property
    def timed_out(self) -> int:
        with self._lock:
            return self._counters["timed_out"]

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def duration_count(self) -> int:
        with self._lock:
            return self._duration_count

    @property
    def duration_sum(self) -> float:
        with self._lock:
            return self._duration_sum

    @property
    def duration_buckets(self) -> dict[str, int]:
        """Return cumulative histogram bucket counts, including ``+Inf``."""

        with self._lock:
            buckets = {
                _format_bucket(bound): self._bucket_counts[index]
                for index, bound in enumerate(self._buckets)
            }
            buckets["+Inf"] = self._duration_count
            return buckets

    @property
    def handler_duration_buckets(self) -> dict[str, int]:
        """Alias for :attr:`duration_buckets`."""

        return self.duration_buckets

    @property
    def histogram(self) -> dict[str, Any]:
        """Return count, sum, and cumulative buckets in one dictionary."""

        with self._lock:
            return {
                "count": self._duration_count,
                "sum": self._duration_sum,
                "buckets": {
                    _format_bucket(bound): self._bucket_counts[index]
                    for index, bound in enumerate(self._buckets)
                }
                | {"+Inf": self._duration_count},
            }

    def snapshot(self) -> WorkerMetricsSnapshot:
        """Return an immutable, consistent snapshot of all metrics."""

        with self._lock:
            buckets = {
                _format_bucket(bound): self._bucket_counts[index]
                for index, bound in enumerate(self._buckets)
            }
            buckets["+Inf"] = self._duration_count
            return WorkerMetricsSnapshot(
                claimed=self._counters["claimed"],
                succeeded=self._counters["succeeded"],
                failed=self._counters["failed"],
                retried=self._counters["retried"],
                dead_lettered=self._counters["dead_lettered"],
                cancelled=self._counters["cancelled"],
                timed_out=self._counters["timed_out"],
                in_flight=self._in_flight,
                duration_count=self._duration_count,
                duration_sum=self._duration_sum,
                duration_buckets=buckets,
            )

    def as_dict(self) -> dict[str, Any]:
        """Return a snapshot as a plain dictionary."""

        return self.snapshot().as_dict()

    def reset(self) -> None:
        """Reset all counters and histogram observations."""

        with self._lock:
            self._counters = {name: 0 for name in self._COUNTER_NAMES}
            self._in_flight = 0
            self._bucket_counts = [0] * len(self._buckets)
            self._duration_count = 0
            self._duration_sum = 0.0

    def __getitem__(self, key: str) -> Any:
        return self.snapshot()[key]


class HandlerRegistry:
    """Thread-safe mapping from node type/name to task handlers."""

    def __init__(
        self,
        handlers: Mapping[str, Handler] | None = None,
        *,
        replace: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._handlers: dict[str, Handler] = {}
        if handlers is not None:
            self.register_many(handlers, replace=replace)

    def register(
        self,
        name: str,
        handler: Handler,
        *,
        replace: bool = False,
    ) -> Handler:
        """Register *handler* under *name* and return it."""

        normalized = _validate_text(name, field_name="handler name")
        if not callable(handler):
            raise ExecutionValidationError(
                "handler must be callable",
                details={"name": normalized, "value_type": type(handler).__name__},
            )
        with self._lock:
            if normalized in self._handlers and not replace:
                raise ExecutionValidationError(
                    f"Handler {normalized!r} is already registered",
                    details={"name": normalized},
                )
            self._handlers[normalized] = handler
        return handler

    register_handler = register

    def register_many(
        self,
        handlers: Mapping[str, Handler],
        *,
        replace: bool = False,
    ) -> None:
        """Register every handler in *handlers* atomically."""

        if not isinstance(handlers, Mapping):
            raise ExecutionValidationError("handlers must be a mapping")
        with self._lock:
            for name, handler in handlers.items():
                self.register(name, handler, replace=replace)

    def unregister(self, name: str) -> bool:
        """Remove a handler and return whether it existed."""

        normalized = _validate_text(name, field_name="handler name")
        with self._lock:
            return self._handlers.pop(normalized, None) is not None

    unregister_handler = unregister

    def get(self, name: str) -> Handler | None:
        """Return the handler registered under *name*, or ``None``."""

        with self._lock:
            return self._handlers.get(name)

    def resolve(self, envelope: TaskEnvelope) -> Handler:
        """Resolve the handler for *envelope* using node type/name candidates."""

        candidates: list[str] = []
        for key in ("node_type", "node_name", "handler"):
            header_value = envelope.headers.get(key)
            if isinstance(header_value, str) and header_value:
                candidates.append(header_value)
        for key in ("node_type", "node_name", "handler"):
            payload_value = envelope.payload.get(key)
            if isinstance(payload_value, str) and payload_value:
                candidates.append(payload_value)
        candidates.append(envelope.node_id)
        deduplicated = list(dict.fromkeys(candidates))
        with self._lock:
            for candidate in deduplicated:
                handler = self._handlers.get(candidate)
                if handler is not None:
                    return handler
        raise HandlerNotFoundError(envelope, candidates=deduplicated)

    def lookup(self, envelope: TaskEnvelope) -> Handler | None:
        """Resolve a handler for *envelope*, returning ``None`` when absent."""

        try:
            return self.resolve(envelope)
        except HandlerNotFoundError:
            return None

    def resolve_handler(self, name: str) -> Handler:
        """Return the handler registered under *name* or raise a typed error."""

        handler = self.get(name)
        if handler is not None:
            return handler
        raise ExecutionValidationError(
            f"No handler registered under {name!r}",
            details={"handler": name},
        )

    def names(self) -> tuple[str, ...]:
        """Return registered handler names in sorted order."""

        with self._lock:
            return tuple(sorted(self._handlers))

    def as_dict(self) -> dict[str, Handler]:
        """Return a shallow copy of the handler mapping."""

        with self._lock:
            return dict(self._handlers)

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        with self._lock:
            return name in self._handlers

    def __len__(self) -> int:
        with self._lock:
            return len(self._handlers)

    def __call__(self, envelope: TaskEnvelope) -> Handler:
        """Resolve *envelope* using mapping-style call syntax."""

        return self.resolve(envelope)


@dataclass(frozen=True, slots=True)
class DeadLetterEntry:
    """One task moved to the dead-letter queue after exhausting attempts."""

    envelope: TaskEnvelope
    error: str
    failed_at: datetime
    attempts: int

    @property
    def task_id(self) -> str:
        return self.envelope.task_id

    @property
    def run_id(self) -> str:
        return self.envelope.run_id

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible DLQ entry representation."""

        return {
            "task_id": self.envelope.task_id,
            "run_id": self.envelope.run_id,
            "node_id": self.envelope.node_id,
            "attempts": self.attempts,
            "error": self.error,
            "failed_at": self.failed_at.isoformat().replace("+00:00", "Z"),
            "envelope": self.envelope,
        }

    @property
    def reason(self) -> str:
        """Alias for the stored failure :attr:`error`."""

        return self.error


@dataclass(frozen=True, slots=True)
class TaskSourceStats:
    """Immutable snapshot of in-memory task source counters."""

    enqueued: int = 0
    claimed: int = 0
    acked: int = 0
    nacked: int = 0
    retries_scheduled: int = 0
    dead_lettered: int = 0
    visibility_expired: int = 0
    visibility_extended: int = 0
    requeued_from_dlq: int = 0
    ready: int = 0
    delayed: int = 0
    in_flight: int = 0
    dlq: int = 0
    total: int = 0

    def as_dict(self) -> dict[str, int]:
        """Return all task-source counters as a plain dictionary."""

        return {
            "enqueued": self.enqueued,
            "claimed": self.claimed,
            "acked": self.acked,
            "nacked": self.nacked,
            "retries_scheduled": self.retries_scheduled,
            "dead_lettered": self.dead_lettered,
            "visibility_expired": self.visibility_expired,
            "visibility_extended": self.visibility_extended,
            "requeued_from_dlq": self.requeued_from_dlq,
            "ready": self.ready,
            "delayed": self.delayed,
            "in_flight": self.in_flight,
            "dlq": self.dlq,
            "total": self.total,
        }

    def __getitem__(self, key: str) -> int:
        return self.as_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.as_dict())

    def __len__(self) -> int:
        return len(self.as_dict())

    def get(self, key: str, default: int | None = None) -> int | None:
        """Return a counter with mapping-style default handling."""

        return self.as_dict().get(key, default)

    @property
    def pending(self) -> int:
        """Return ready plus delayed tasks."""

        return self.ready + self.delayed

    @property
    def total_tasks(self) -> int:
        """Alias for :attr:`total`."""

        return self.total


@runtime_checkable
class TaskSource(Protocol):
    """Queue port consumed by :class:`WorkerRuntime`."""

    def claim(
        self,
        worker_id: str,
        max_tasks: int,
        visibility_timeout: float,
    ) -> list[TaskEnvelope]:
        """Lease up to *max_tasks* ready envelopes to *worker_id*."""

    def ack(self, task_id: str, fencing_token: int) -> None:
        """Acknowledge successful completion of a leased task."""

    def nack(
        self,
        task_id: str,
        fencing_token: int,
        delay: float,
        error: str,
    ) -> None:
        """Reject a leased task, scheduling retry or dead-lettering it."""

    def extend_visibility(
        self,
        task_id: str,
        fencing_token: int,
        seconds: float,
    ) -> None:
        """Extend the lease visibility timeout for a long-running task."""


@runtime_checkable
class ClaimableTaskSource(TaskSource, Protocol):
    """Compatibility alias for sources exposing the required lease methods."""


WorkerTaskSource = TaskSource


@dataclass(slots=True)
class _Lease:
    envelope: TaskEnvelope
    visible_at: float
    fencing_token: int


class InMemoryTaskSource:
    """Thread-safe in-memory task source with visibility, retries, and DLQ."""

    def __init__(
        self,
        *,
        clock: ClockLike | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._clock = _resolve_clock(clock)
        self._monotonic = _resolve_monotonic(clock, monotonic)
        self._lock = threading.RLock()
        self._ready: list[tuple[tuple[Any, ...], int, TaskEnvelope]] = []
        self._delayed: list[tuple[float, int, TaskEnvelope]] = []
        self._in_flight: dict[str, _Lease] = {}
        self._dlq: list[DeadLetterEntry] = []
        self._locations: dict[str, str] = {}
        self._last_tokens: dict[str, int] = {}
        self._sequence = 0
        self._enqueued = 0
        self._claimed = 0
        self._acked = 0
        self._nacked = 0
        self._retries_scheduled = 0
        self._dead_lettered = 0
        self._visibility_expired = 0
        self._visibility_extended = 0
        self._requeued_from_dlq = 0

    def _now(self) -> datetime:
        return _normalize_timestamp(self._clock(), field_name="clock")

    def _now_monotonic(self) -> float:
        value = self._monotonic()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ExecutionValidationError(
                "monotonic clock must return a number",
                details={"value_type": type(value).__name__},
            )
        seconds = float(value)
        if not math.isfinite(seconds):
            raise ExecutionValidationError("monotonic clock must be finite")
        return seconds

    def _push_ready_locked(self, envelope: TaskEnvelope) -> None:
        self._sequence += 1
        heapq.heappush(
            self._ready,
            (envelope.ordering_key(), self._sequence, envelope),
        )

    def _push_delayed_locked(self, envelope: TaskEnvelope, available_at: float) -> None:
        self._sequence += 1
        heapq.heappush(
            self._delayed,
            (available_at, self._sequence, envelope),
        )

    def _promote_delayed_locked(self, now: float) -> int:
        promoted = 0
        while self._delayed and self._delayed[0][0] <= now:
            _, _, envelope = heapq.heappop(self._delayed)
            self._locations[envelope.task_id] = "ready"
            self._push_ready_locked(envelope)
            promoted += 1
        return promoted

    def _expire_leases_locked(self, now: float) -> int:
        expired = [
            task_id
            for task_id, lease in self._in_flight.items()
            if lease.visible_at <= now
        ]
        for task_id in expired:
            lease = self._in_flight.pop(task_id)
            self._locations[task_id] = "ready"
            self._push_ready_locked(lease.envelope)
            self._visibility_expired += 1
        return len(expired)

    def enqueue(
        self,
        envelope: TaskEnvelope | None = None,
        *,
        delay: float = 0.0,
        task: TaskEnvelope | None = None,
    ) -> TaskEnvelope:
        """Add *envelope* to the source, optionally after *delay* seconds."""

        if envelope is not None and task is not None:
            raise ExecutionValidationError("pass only one of envelope or task")
        envelope = envelope if envelope is not None else task
        if envelope is None:
            raise ExecutionValidationError("envelope is required")
        if not isinstance(envelope, TaskEnvelope):
            raise ExecutionValidationError(
                "envelope must be a TaskEnvelope",
                details={"value_type": type(envelope).__name__},
            )
        delay_seconds = _validate_duration(delay, field_name="delay")
        with self._lock:
            existing_location = self._locations.get(envelope.task_id)
            if existing_location is not None:
                raise ExecutionValidationError(
                    f"Task {envelope.task_id!r} is already present in {existing_location}",
                    details={
                        "task_id": envelope.task_id,
                        "location": existing_location,
                    },
                )
            if delay_seconds > 0:
                available_at = self._now_monotonic() + delay_seconds
                self._push_delayed_locked(envelope, available_at)
                self._locations[envelope.task_id] = "delayed"
            else:
                self._push_ready_locked(envelope)
                self._locations[envelope.task_id] = "ready"
            self._enqueued += 1
        return envelope

    submit = enqueue
    add = enqueue
    put = enqueue

    def enqueue_many(
        self,
        envelopes: Iterable[TaskEnvelope],
        *,
        delay: float = 0.0,
    ) -> int:
        """Enqueue all *envelopes* and return the number added."""

        count = 0
        for envelope in envelopes:
            self.enqueue(envelope, delay=delay)
            count += 1
        return count

    def claim(
        self,
        worker_id: str,
        max_tasks: int,
        visibility_timeout: float,
    ) -> list[TaskEnvelope]:
        """Lease ready tasks in priority order with incremented fencing tokens."""

        normalized_worker_id = _validate_text(worker_id, field_name="worker_id")
        del normalized_worker_id
        maximum = _validate_positive_int(max_tasks, field_name="max_tasks")
        visibility = _validate_duration(
            visibility_timeout,
            field_name="visibility_timeout",
            exclusive=True,
        )
        claimed: list[TaskEnvelope] = []
        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            self._expire_leases_locked(now)
            while self._ready and len(claimed) < maximum:
                _, _, envelope = heapq.heappop(self._ready)
                token = envelope.fencing_token + 1
                leased = replace(envelope, fencing_token=token, checksum=None)
                self._in_flight[envelope.task_id] = _Lease(
                    envelope=leased,
                    visible_at=now + visibility,
                    fencing_token=token,
                )
                self._locations[envelope.task_id] = "in_flight"
                self._last_tokens[envelope.task_id] = token
                self._claimed += 1
                claimed.append(leased)
        return claimed

    def _require_lease_locked(
        self,
        task_id: str,
        fencing_token: int,
    ) -> _Lease:
        lease = self._in_flight.get(task_id)
        if lease is None:
            stored = self._last_tokens.get(task_id, 0)
            raise StaleFencingTokenError(
                task_id,
                provided=fencing_token,
                stored=stored,
            )
        if lease.fencing_token != fencing_token:
            raise StaleFencingTokenError(
                task_id,
                provided=fencing_token,
                stored=lease.fencing_token,
            )
        return lease

    def ack(self, task_id: str, fencing_token: int) -> None:
        """Acknowledge a task if *fencing_token* still owns its lease."""

        normalized_task_id = _validate_text(task_id, field_name="task_id")
        token = _validate_nonnegative_int(fencing_token, field_name="fencing_token")
        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            self._expire_leases_locked(now)
            self._require_lease_locked(normalized_task_id, token)
            del self._in_flight[normalized_task_id]
            self._locations.pop(normalized_task_id, None)
            self._acked += 1

    def nack(
        self,
        task_id: str,
        fencing_token: int,
        delay: float,
        error: str,
    ) -> None:
        """Reject a task, scheduling a delayed retry or moving it to the DLQ."""

        normalized_task_id = _validate_text(task_id, field_name="task_id")
        token = _validate_nonnegative_int(fencing_token, field_name="fencing_token")
        delay_seconds = _validate_duration(delay, field_name="delay")
        if not isinstance(error, str):
            raise ExecutionValidationError("error must be a string")
        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            self._expire_leases_locked(now)
            lease = self._require_lease_locked(normalized_task_id, token)
            del self._in_flight[normalized_task_id]
            self._nacked += 1
            envelope = lease.envelope
            if envelope.attempt >= envelope.max_attempts:
                entry = DeadLetterEntry(
                    envelope=envelope,
                    error=error,
                    failed_at=self._now(),
                    attempts=envelope.attempt,
                )
                self._dlq.append(entry)
                self._locations[normalized_task_id] = "dlq"
                self._dead_lettered += 1
                return
            next_envelope = replace(
                envelope,
                attempt=envelope.attempt + 1,
                checksum=None,
            )
            if delay_seconds > 0:
                self._push_delayed_locked(next_envelope, now + delay_seconds)
                self._locations[normalized_task_id] = "delayed"
            else:
                self._push_ready_locked(next_envelope)
                self._locations[normalized_task_id] = "ready"
            self._retries_scheduled += 1

    def fail(
        self,
        task_id: str,
        fencing_token: int,
        delay: float = 0.0,
        error: str = "task failed",
    ) -> None:
        """Alias for :meth:`nack` with a default delay and error message."""

        self.nack(task_id, fencing_token, delay, error)

    def extend_visibility(
        self,
        task_id: str,
        fencing_token: int,
        seconds: float,
    ) -> None:
        """Extend a live lease by *seconds* from the current monotonic time."""

        normalized_task_id = _validate_text(task_id, field_name="task_id")
        token = _validate_nonnegative_int(fencing_token, field_name="fencing_token")
        extension = _validate_duration(
            seconds,
            field_name="seconds",
            exclusive=True,
        )
        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            self._expire_leases_locked(now)
            lease = self._require_lease_locked(normalized_task_id, token)
            lease.visible_at = max(lease.visible_at, now + extension)
            self._visibility_extended += 1

    heartbeat = extend_visibility
    renew = extend_visibility

    def expire_leases(self) -> int:
        """Expire leases whose visibility timeout has elapsed."""

        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            return self._expire_leases_locked(now)

    def list_dlq(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[DeadLetterEntry]:
        """Return dead-letter entries in insertion order."""

        normalized_offset = _validate_nonnegative_int(offset, field_name="offset")
        if limit is not None:
            normalized_limit = _validate_positive_int(limit, field_name="limit")
            end = normalized_offset + normalized_limit
        else:
            end = None
        with self._lock:
            return list(self._dlq[normalized_offset:end])

    @property
    def dlq(self) -> list[DeadLetterEntry]:
        """Return a snapshot of the dead-letter queue."""

        return self.list_dlq()

    def dead_letters(self) -> list[DeadLetterEntry]:
        """Alias for :meth:`list_dlq`."""

        return self.list_dlq()

    def requeue_dlq(
        self,
        task_id: str | None = None,
        *,
        reset_attempts: bool = True,
        delay: float = 0.0,
    ) -> int:
        """Move matching DLQ entries back to ready or delayed state."""

        delay_seconds = _validate_duration(delay, field_name="delay")
        normalized_task_id = (
            None
            if task_id is None
            else _validate_text(task_id, field_name="task_id")
        )
        requeued = 0
        with self._lock:
            remaining: list[DeadLetterEntry] = []
            now = self._now_monotonic()
            for entry in self._dlq:
                if normalized_task_id is not None and entry.task_id != normalized_task_id:
                    remaining.append(entry)
                    continue
                envelope = entry.envelope
                if reset_attempts:
                    envelope = replace(envelope, attempt=1, checksum=None)
                if delay_seconds > 0:
                    self._push_delayed_locked(envelope, now + delay_seconds)
                    self._locations[entry.task_id] = "delayed"
                else:
                    self._push_ready_locked(envelope)
                    self._locations[entry.task_id] = "ready"
                self._requeued_from_dlq += 1
                requeued += 1
            self._dlq = remaining
        return requeued

    requeue_dead_letter = requeue_dlq

    def stats(self) -> TaskSourceStats:
        """Return a thread-safe snapshot after promoting and expiring due tasks."""

        with self._lock:
            now = self._now_monotonic()
            self._promote_delayed_locked(now)
            self._expire_leases_locked(now)
            return TaskSourceStats(
                enqueued=self._enqueued,
                claimed=self._claimed,
                acked=self._acked,
                nacked=self._nacked,
                retries_scheduled=self._retries_scheduled,
                dead_lettered=self._dead_lettered,
                visibility_expired=self._visibility_expired,
                visibility_extended=self._visibility_extended,
                requeued_from_dlq=self._requeued_from_dlq,
                ready=len(self._ready),
                delayed=len(self._delayed),
                in_flight=len(self._in_flight),
                dlq=len(self._dlq),
                total=(
                    len(self._ready)
                    + len(self._delayed)
                    + len(self._in_flight)
                    + len(self._dlq)
                ),
            )

    def metrics(self) -> TaskSourceStats:
        """Alias for :meth:`stats`."""

        return self.stats()

    def snapshot(self) -> TaskSourceStats:
        """Alias for :meth:`stats`."""

        return self.stats()

    def __len__(self) -> int:
        return self.stats().total


@dataclass(slots=True)
class _ActiveTask:
    envelope: TaskEnvelope
    token: CancellationToken
    started_at: datetime
    started_monotonic: float = 0.0
    accounted: bool = True
    finalized: bool = False
    done_event: threading.Event = field(default_factory=threading.Event)
    future: Future[Any] | None = None
    heartbeat_thread: threading.Thread | None = None
    deadline_thread: threading.Thread | None = None


class WorkerRuntime:
    """Execute claimed tasks concurrently with retries, heartbeats, and metrics."""

    def __init__(
        self,
        config: WorkerConfig | None = None,
        task_source: TaskSource | None = None,
        result_store: ResultStore | None = None,
        handlers: HandlerRegistry | Mapping[str, Handler] | None = None,
        *,
        source: TaskSource | None = None,
        result_store_port: ResultStore | None = None,
        cancellation_registry: CancellationRegistry | None = None,
        clock: ClockLike | None = None,
        monotonic: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        event_hook: LifecycleHook | None = None,
        event_callback: LifecycleHook | None = None,
        on_event: LifecycleHook | None = None,
        metrics: WorkerMetrics | None = None,
    ) -> None:
        if task_source is not None and source is not None:
            raise ExecutionValidationError(
                "pass only one of task_source or source"
            )
        resolved_source = task_source if task_source is not None else source
        if resolved_source is None:
            raise ExecutionValidationError("task_source is required")
        self.config = config or WorkerConfig()
        self.task_source = resolved_source
        self.source = resolved_source
        self._clock = _resolve_clock(clock)
        self._monotonic = _resolve_monotonic(clock, monotonic)
        if sleeper is not None and not callable(sleeper):
            raise ExecutionValidationError(
                "sleeper must be callable or None",
                details={"value_type": type(sleeper).__name__},
            )
        self._sleeper = sleeper
        if result_store is not None and result_store_port is not None:
            raise ExecutionValidationError(
                "pass only one of result_store or result_store_port"
            )
        resolved_result_store = (
            result_store if result_store is not None else result_store_port
        )
        self.result_store: ResultStore = (
            InMemoryResultStore(clock=clock)
            if resolved_result_store is None
            else resolved_result_store
        )
        self.store = self.result_store
        if isinstance(handlers, HandlerRegistry):
            self.handlers = handlers
        elif handlers is None:
            self.handlers = HandlerRegistry()
        else:
            self.handlers = HandlerRegistry(handlers)
        self.registry = cancellation_registry or CancellationRegistry(
            clock=clock,
            sleeper=sleeper,
        )
        self.cancellation_registry = self.registry
        self._rng = rng if rng is not None else random.Random(self.config.backoff_seed)
        if not isinstance(self._rng, random.Random):
            raise ExecutionValidationError("rng must be a random.Random instance")
        self.metrics = (
            metrics
            if metrics is not None
            else WorkerMetrics(self.config.duration_buckets)
        )
        self._event_hooks: list[LifecycleHook] = []
        for hook in (event_hook, event_callback, on_event):
            if hook is not None:
                self.on_event(hook)
        self._lock = threading.RLock()
        self._active: dict[str, _ActiveTask] = {}
        self._futures: dict[Future[Any], _ActiveTask] = {}
        self._reserved_slots = 0
        self._stop_event = threading.Event()
        self._active_stop_event: Any = None
        self._last_results: list[TaskResult] = []

    @property
    def worker_id(self) -> str:
        """Return the configured worker identifier."""

        return self.config.worker_id

    @property
    def in_flight(self) -> int:
        """Return the current in-flight task gauge."""

        return self.metrics.in_flight

    @property
    def last_results(self) -> list[TaskResult]:
        """Return a copy of results finalized by this runtime."""

        with self._lock:
            return list(self._last_results)

    def _now(self) -> datetime:
        return _normalize_timestamp(self._clock(), field_name="clock")

    def _finish_time(self, started_at: datetime) -> datetime:
        now = self._now()
        return now if now >= started_at else started_at

    def register_handler(
        self,
        name: str,
        handler: Handler,
        *,
        replace: bool = False,
    ) -> Handler:
        """Register a task handler on this runtime."""

        return self.handlers.register(name, handler, replace=replace)

    def unregister_handler(self, name: str) -> bool:
        """Remove a task handler from this runtime."""

        return self.handlers.unregister(name)

    def on_event(self, callback: LifecycleHook) -> LifecycleHook:
        """Add a structured lifecycle event callback and return it."""

        if not callable(callback):
            raise ExecutionValidationError("event callback must be callable")
        with self._lock:
            if callback not in self._event_hooks:
                self._event_hooks.append(callback)
        return callback

    add_event_hook = on_event

    def remove_event_hook(self, callback: LifecycleHook) -> bool:
        """Remove a lifecycle event callback by identity."""

        with self._lock:
            for index, existing in enumerate(self._event_hooks):
                if existing is callback:
                    del self._event_hooks[index]
                    return True
        return False

    def _emit(self, name: str, **data: Any) -> LifecycleEvent:
        event = LifecycleEvent(
            name=name,
            timestamp=self._now(),
            worker_id=self.worker_id,
            task_id=data.get("task_id") if isinstance(data.get("task_id"), str) else None,
            run_id=data.get("run_id") if isinstance(data.get("run_id"), str) else None,
            data=data,
        )
        with self._lock:
            hooks = list(self._event_hooks)
        for hook in hooks:
            try:
                self._invoke_event_hook(hook, event)
            except Exception:
                continue
        return event

    @staticmethod
    def _invoke_event_hook(hook: LifecycleHook, event: LifecycleEvent) -> None:
        try:
            signature = inspect.signature(hook)
        except (TypeError, ValueError):
            hook(event)
            return
        positional = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        has_varargs = any(
            parameter.kind is inspect.Parameter.VAR_POSITIONAL
            for parameter in signature.parameters.values()
        )
        if has_varargs or len(positional) >= 2:
            hook(event.name, dict(event.data))
        else:
            hook(event)

    def compute_backoff(self, attempt: int) -> float:
        """Compute bounded exponential backoff with seeded jitter for *attempt*."""

        normalized_attempt = _validate_positive_int(attempt, field_name="attempt")
        exponent = max(0, normalized_attempt - 1)
        raw = self.config.base_backoff * (self.config.backoff_multiplier ** exponent)
        raw = min(self.config.max_backoff, raw)
        if self.config.backoff_jitter == 0.0 or raw == 0.0:
            return raw
        jitter = self._rng.uniform(
            -self.config.backoff_jitter,
            self.config.backoff_jitter,
        )
        return max(0.0, min(self.config.max_backoff, raw * (1.0 + jitter)))

    backoff_delay = compute_backoff

    def cancel_task(self, task_id: str, reason: str | None = None) -> bool:
        """Cancel one registered task through the cancellation registry."""

        return self.registry.cancel_task(task_id, reason)

    def cancel_run(self, run_id: str, reason: str | None = None) -> int:
        """Cancel every active task in *run_id*."""

        return self.registry.cancel_run(run_id, reason)

    def stop(self) -> None:
        """Request the polling loop to stop gracefully."""

        self._stop_event.set()
        active_stop = self._active_stop_event
        if active_stop is not None:
            active_stop.set()

    request_stop = stop

    def _put_result(self, result: TaskResult) -> TaskResult | None:
        try:
            stored = self.result_store.put(result)
        except Exception as exc:
            error_type, error_message = describe_error(exc)
            self._emit(
                "result_store_error",
                task_id=result.task_id,
                run_id=result.run_id,
                error_type=error_type,
                error_message=error_message,
            )
            return None
        with self._lock:
            self._last_results.append(stored)
        return stored

    def _ack(self, envelope: TaskEnvelope) -> bool:
        try:
            self.task_source.ack(envelope.task_id, envelope.fencing_token)
            return True
        except Exception as exc:
            error_type, error_message = describe_error(exc)
            self._emit(
                "ack_failed",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                fencing_token=envelope.fencing_token,
                error_type=error_type,
                error_message=error_message,
            )
            return False

    def _nack(
        self,
        envelope: TaskEnvelope,
        delay: float,
        error_type: str,
        error_message: str,
    ) -> bool:
        try:
            self.task_source.nack(
                envelope.task_id,
                envelope.fencing_token,
                delay,
                f"{error_type}: {error_message}",
            )
            return True
        except Exception as exc:
            nack_error_type, nack_error_message = describe_error(exc)
            self._emit(
                "nack_failed",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                fencing_token=envelope.fencing_token,
                error_type=nack_error_type,
                error_message=nack_error_message,
            )
            return False

    def _build_result(
        self,
        active: _ActiveTask,
        status: TaskStatus,
        output: Any,
        error: BaseException | None,
        finished_at: datetime,
    ) -> TaskResult:
        error_type: str | None = None
        error_message: str | None = None
        if error is not None:
            if isinstance(error, CancellationError):
                error_type = error.code
                error_message = error.reason
            else:
                error_type, error_message = describe_error(error)
            error_type = error_type[:MAX_ERROR_TYPE_LENGTH]
            error_message = error_message[:MAX_ERROR_MESSAGE_LENGTH]
        envelope = active.envelope
        return TaskResult(
            task_id=envelope.task_id,
            run_id=envelope.run_id,
            status=status,
            output=output if status is TaskStatus.SUCCEEDED else None,
            error_type=error_type,
            error_message=error_message,
            worker_id=self.worker_id,
            fencing_token=max(1, envelope.fencing_token),
            started_at=active.started_at,
            finished_at=finished_at,
            attempt=envelope.attempt,
        )

    def _finalize_expired(self, envelope: TaskEnvelope, now: datetime) -> None:
        result = TaskResult(
            task_id=envelope.task_id,
            run_id=envelope.run_id,
            status=TaskStatus.TIMED_OUT,
            output=None,
            error_type="TimeoutError",
            error_message=TASK_DEADLINE_REASON,
            worker_id=self.worker_id,
            fencing_token=max(1, envelope.fencing_token),
            started_at=now,
            finished_at=now,
            attempt=envelope.attempt,
        )
        self._put_result(result)
        self._ack(envelope)
        self.metrics.increment("timed_out")
        self._emit(
            "task_timed_out",
            task_id=envelope.task_id,
            run_id=envelope.run_id,
            attempt=envelope.attempt,
            fencing_token=envelope.fencing_token,
            expired_before_start=True,
            error_type="TimeoutError",
            error_message=TASK_DEADLINE_REASON,
        )

    def _finalize(
        self,
        active: _ActiveTask,
        result: TaskResult,
        status: TaskStatus,
        *,
        forced: bool = False,
    ) -> None:
        envelope = active.envelope
        with self._lock:
            if active.finalized:
                return
            active.finalized = True
            if active.accounted:
                self.metrics.adjust_in_flight(-1)
                active.accounted = False
            if self._active.get(envelope.task_id) is active:
                del self._active[envelope.task_id]
            if active.future is not None:
                self._futures.pop(active.future, None)
        self._put_result(result)
        self.registry.cleanup(envelope.task_id)
        if status is TaskStatus.SUCCEEDED:
            acked = self._ack(envelope)
            self.metrics.increment("succeeded")
            self._emit(
                "task_succeeded",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                fencing_token=envelope.fencing_token,
                duration_seconds=result.duration_seconds,
                acked=acked,
            )
            return
        if status is TaskStatus.CANCELLED:
            acked = self._ack(envelope)
            self.metrics.increment("cancelled")
            self._emit(
                "task_cancelled",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                fencing_token=envelope.fencing_token,
                forced=forced,
                acked=acked,
            )
            return
        if status is TaskStatus.TIMED_OUT:
            acked = self._ack(envelope)
            self.metrics.increment("timed_out")
            self._emit(
                "task_timed_out",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                fencing_token=envelope.fencing_token,
                expired_before_start=False,
                acked=acked,
                error_type=result.error_type,
                error_message=result.error_message,
            )
            return
        self.metrics.increment("failed")
        exhausted = envelope.attempt >= envelope.max_attempts
        delay = 0.0 if exhausted else self.compute_backoff(envelope.attempt)
        nacked = self._nack(
            envelope,
            delay,
            result.error_type or "Error",
            result.error_message or "task failed",
        )
        self._emit(
            "task_failed",
            task_id=envelope.task_id,
            run_id=envelope.run_id,
            attempt=envelope.attempt,
            fencing_token=envelope.fencing_token,
            error_type=result.error_type,
            error_message=result.error_message,
            retry_delay=delay,
            exhausted=exhausted,
            nacked=nacked,
        )
        if nacked and not exhausted:
            self.metrics.increment("retried")
            self._emit(
                "task_retried",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                next_attempt=envelope.attempt + 1,
                retry_delay=delay,
            )
        elif nacked and exhausted:
            self.metrics.increment("dead_lettered")
            self._emit(
                "task_dead_lettered",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                error_type=result.error_type,
                error_message=result.error_message,
            )

    def _finalize_forced_cancel(self, active: _ActiveTask) -> None:
        if active.finalized:
            return
        active.token.cancel("graceful shutdown timeout")
        self._stop_aux_threads(active)
        finished_at = self._finish_time(active.started_at)
        error = CancellationError("graceful shutdown timeout")
        try:
            result = self._build_result(
                active,
                TaskStatus.CANCELLED,
                None,
                error,
                finished_at,
            )
        except Exception as build_error:
            result = self._build_result(
                active,
                TaskStatus.FAILED,
                None,
                build_error,
                finished_at,
            )
            self._finalize(active, result, TaskStatus.FAILED, forced=True)
            return
        self._finalize(active, result, TaskStatus.CANCELLED, forced=True)

    def _start_heartbeat(self, active: _ActiveTask) -> None:
        interval = self.config.heartbeat_interval
        if interval <= 0:
            return
        envelope = active.envelope

        def heartbeat() -> None:
            while not active.done_event.wait(interval):
                if active.finalized:
                    return
                try:
                    self.task_source.extend_visibility(
                        envelope.task_id,
                        envelope.fencing_token,
                        self.config.visibility_timeout,
                    )
                except Exception as exc:
                    error_type, error_message = describe_error(exc)
                    self._emit(
                        "heartbeat_failed",
                        task_id=envelope.task_id,
                        run_id=envelope.run_id,
                        fencing_token=envelope.fencing_token,
                        error_type=error_type,
                        error_message=error_message,
                    )
                    return
                self._emit(
                    "heartbeat_extended",
                    task_id=envelope.task_id,
                    run_id=envelope.run_id,
                    fencing_token=envelope.fencing_token,
                    seconds=self.config.visibility_timeout,
                )

        thread = threading.Thread(
            target=heartbeat,
            name=f"flowforge-heartbeat-{envelope.task_id}",
            daemon=True,
        )
        active.heartbeat_thread = thread
        thread.start()

    def _start_deadline_watcher(self, active: _ActiveTask) -> None:
        deadline = active.envelope.deadline
        if deadline is None:
            return
        remaining = (deadline - self._now()).total_seconds()
        if remaining <= 0:
            active.token.cancel(TASK_DEADLINE_REASON)
            return

        def watch() -> None:
            if not active.done_event.wait(remaining):
                active.token.cancel(TASK_DEADLINE_REASON)

        thread = threading.Thread(
            target=watch,
            name=f"flowforge-deadline-{active.envelope.task_id}",
            daemon=True,
        )
        active.deadline_thread = thread
        thread.start()

    @staticmethod
    def _stop_aux_threads(active: _ActiveTask) -> None:
        active.done_event.set()
        current = threading.current_thread()
        for thread in (active.heartbeat_thread, active.deadline_thread):
            if thread is not None and thread is not current:
                thread.join(timeout=1.0)

    def _execute_task(self, active: _ActiveTask) -> None:
        envelope = active.envelope
        token = active.token
        self._emit(
            "task_started",
            task_id=envelope.task_id,
            run_id=envelope.run_id,
            attempt=envelope.attempt,
            fencing_token=envelope.fencing_token,
        )
        self._start_heartbeat(active)
        self._start_deadline_watcher(active)
        status = TaskStatus.SUCCEEDED
        output: Any = None
        error: BaseException | None = None
        try:
            if token.is_cancelled:
                if token.reason == TASK_DEADLINE_REASON:
                    status = TaskStatus.TIMED_OUT
                    error = TimeoutError(TASK_DEADLINE_REASON)
                else:
                    status = TaskStatus.CANCELLED
                    error = CancellationError(token.reason)
            elif envelope.is_expired(self._now()):
                status = TaskStatus.TIMED_OUT
                error = TimeoutError(TASK_DEADLINE_REASON)
            else:
                handler = self.handlers.resolve(envelope)
                output = _invoke_handler(handler, envelope, token)
                now = self._now()
                if token.is_cancelled:
                    if token.reason == TASK_DEADLINE_REASON:
                        status = TaskStatus.TIMED_OUT
                        error = TimeoutError(TASK_DEADLINE_REASON)
                    else:
                        status = TaskStatus.CANCELLED
                        error = CancellationError(token.reason)
                elif envelope.is_expired(now):
                    status = TaskStatus.TIMED_OUT
                    error = TimeoutError(TASK_DEADLINE_REASON)
        except CancellationError as exc:
            if exc.reason == TASK_DEADLINE_REASON:
                status = TaskStatus.TIMED_OUT
                error = TimeoutError(exc.reason)
            else:
                status = TaskStatus.CANCELLED
                error = exc
        except TimeoutError as exc:
            status = TaskStatus.TIMED_OUT
            error = exc
        except Exception as exc:
            if token.is_cancelled:
                if token.reason == TASK_DEADLINE_REASON:
                    status = TaskStatus.TIMED_OUT
                    error = TimeoutError(TASK_DEADLINE_REASON)
                else:
                    status = TaskStatus.CANCELLED
                    error = CancellationError(token.reason)
            else:
                status = TaskStatus.FAILED
                error = exc
        finally:
            self._stop_aux_threads(active)
        if status is TaskStatus.SUCCEEDED and token.is_cancelled:
            if token.reason == TASK_DEADLINE_REASON:
                status = TaskStatus.TIMED_OUT
                error = TimeoutError(TASK_DEADLINE_REASON)
            else:
                status = TaskStatus.CANCELLED
                error = CancellationError(token.reason)
        finished_at = self._finish_time(active.started_at)
        duration = max(0.0, self._monotonic() - active.started_monotonic)
        self.metrics.observe_duration(duration)
        try:
            result = self._build_result(active, status, output, error, finished_at)
        except Exception as build_error:
            status = TaskStatus.FAILED
            error = build_error
            result = self._build_result(active, status, None, error, finished_at)
        self._finalize(active, result, status)

    def _reap_futures(self) -> None:
        with self._lock:
            done = [
                (future, active)
                for future, active in self._futures.items()
                if future.done()
            ]
            for future, _ in done:
                self._futures.pop(future, None)
        for future, active in done:
            try:
                future.result()
            except Exception as exc:
                if not active.finalized:
                    self._stop_aux_threads(active)
                    finished_at = self._finish_time(active.started_at)
                    result = self._build_result(
                        active,
                        TaskStatus.FAILED,
                        None,
                        exc,
                        finished_at,
                    )
                    self._finalize(active, result, TaskStatus.FAILED)

    def _claim_and_submit(
        self,
        executor: ThreadPoolExecutor,
        max_tasks: int,
    ) -> int:
        if max_tasks <= 0:
            return 0
        with self._lock:
            available = self.config.concurrency - len(self._active) - self._reserved_slots
            if available <= 0:
                return 0
            reserved_slots = min(max_tasks, available)
            self._reserved_slots += reserved_slots
        try:
            claimed = self.task_source.claim(
                self.worker_id,
                reserved_slots,
                self.config.visibility_timeout,
            )
        except Exception:
            with self._lock:
                self._reserved_slots -= reserved_slots
            raise
        with self._lock:
            self._reserved_slots -= reserved_slots - len(claimed)
        if not claimed:
            return 0
        self.metrics.increment("claimed", len(claimed))
        for envelope in claimed:
            self._emit(
                "task_claimed",
                task_id=envelope.task_id,
                run_id=envelope.run_id,
                attempt=envelope.attempt,
                fencing_token=envelope.fencing_token,
            )
            now = self._now()
            if envelope.is_expired(now):
                self._finalize_expired(envelope, now)
                with self._lock:
                    self._reserved_slots -= 1
                continue
            token = self.registry.register(envelope.task_id, envelope.run_id)
            active = _ActiveTask(
                envelope=envelope,
                token=token,
                started_at=now,
                started_monotonic=self._monotonic(),
            )
            with self._lock:
                self._active[envelope.task_id] = active
                self.metrics.adjust_in_flight(1)
                self._reserved_slots -= 1
            try:
                future = executor.submit(self._execute_task, active)
            except Exception as exc:
                finished_at = self._finish_time(now)
                result = self._build_result(
                    active,
                    TaskStatus.FAILED,
                    None,
                    exc,
                    finished_at,
                )
                self._finalize(active, result, TaskStatus.FAILED)
                continue
            with self._lock:
                active.future = future
                if not active.finalized:
                    self._futures[future] = active
        return len(claimed)

    def _wait_for_poll(self, stop_event: Any) -> None:
        if self._stop_event.is_set() or stop_event.is_set():
            return
        interval = self.config.poll_interval
        if self._sleeper is not None:
            self._sleeper(interval)
            return
        wait_seconds = interval if interval > 0 else 0.001
        stop_event.wait(wait_seconds)

    def run_once(self) -> int:
        """Poll once, execute the claimed batch concurrently, and return its size."""

        self._emit("poll_started", max_tasks=self.config.max_tasks_per_poll)
        executor = ThreadPoolExecutor(
            max_workers=self.config.concurrency,
            thread_name_prefix=f"flowforge-{self.worker_id}",
        )
        try:
            claimed = self._claim_and_submit(
                executor,
                self.config.max_tasks_per_poll,
            )
            with self._lock:
                futures = list(self._futures)
            if futures:
                wait(futures)
            self._reap_futures()
            self._emit("poll_completed", claimed=claimed)
            return claimed
        finally:
            executor.shutdown(wait=True, cancel_futures=False)

    def _drain_in_flight(self) -> None:
        with self._lock:
            futures = list(self._futures)
        if not futures:
            return
        timeout = self.config.graceful_shutdown_timeout
        started_monotonic = self._monotonic()
        started_wall = self._now()
        wall_started = time.monotonic()
        while futures:
            injected_elapsed = max(0.0, self._monotonic() - started_monotonic)
            wall_clock_elapsed = max(
                0.0,
                (self._now() - started_wall).total_seconds(),
            )
            wall_elapsed = max(0.0, time.monotonic() - wall_started)
            elapsed = max(injected_elapsed, wall_clock_elapsed, wall_elapsed)
            remaining = timeout - elapsed
            if remaining <= 0:
                break
            _, not_done = wait(
                futures,
                timeout=remaining,
                return_when=FIRST_COMPLETED,
            )
            self._reap_futures()
            futures = [future for future in not_done if not future.done()]
        self._reap_futures()
        with self._lock:
            remaining_active = [
                active
                for active in self._active.values()
                if not active.finalized
            ]
        if not remaining_active:
            return
        self._emit(
            "shutdown_forced",
            in_flight=len(remaining_active),
            task_ids=[active.envelope.task_id for active in remaining_active],
        )
        for active in remaining_active:
            self._finalize_forced_cancel(active)
        with self._lock:
            for future in list(self._futures):
                future.cancel()
            self._futures.clear()

    def run_forever(self, stop_event: Any | None = None) -> None:
        """Poll and execute until *stop_event* is set, then drain in-flight work."""

        if stop_event is not None and not hasattr(stop_event, "is_set"):
            raise ExecutionValidationError("stop_event must provide is_set()")
        resolved_stop = stop_event if stop_event is not None else self._stop_event
        self._active_stop_event = resolved_stop
        self._emit("worker_started", concurrency=self.config.concurrency)
        executor = ThreadPoolExecutor(
            max_workers=self.config.concurrency,
            thread_name_prefix=f"flowforge-{self.worker_id}",
        )
        try:
            while not resolved_stop.is_set() and not self._stop_event.is_set():
                self._reap_futures()
                claimed = self._claim_and_submit(
                    executor,
                    self.config.max_tasks_per_poll,
                )
                if resolved_stop.is_set() or self._stop_event.is_set():
                    break
                with self._lock:
                    has_capacity = (
                        len(self._active) + self._reserved_slots
                        < self.config.concurrency
                    )
                if claimed == 0 or not has_capacity:
                    self._wait_for_poll(resolved_stop)
            self._emit("shutdown_started")
            self._drain_in_flight()
            self._emit("shutdown_completed")
        finally:
            if self._active:
                for active in list(self._active.values()):
                    self._finalize_forced_cancel(active)
            executor.shutdown(wait=False, cancel_futures=True)
            self._active_stop_event = None
            self._emit("worker_stopped")

    def close(self) -> None:
        """Request a graceful stop and clear active runtime state."""

        self.stop()


__all__ = [
    "DEFAULT_DURATION_BUCKETS",
    "DeadLetterEntry",
    "Handler",
    "HandlerNotFoundError",
    "HandlerRegistry",
    "InMemoryTaskSource",
    "LifecycleEvent",
    "LifecycleHook",
    "TASK_DEADLINE_REASON",
    "TaskSource",
    "TaskSourceError",
    "TaskSourceStats",
    "WorkerConfig",
    "WorkerMetrics",
    "WorkerMetricsSnapshot",
    "WorkerRuntime",
    "WorkerRuntimeConfig",
    "WorkerRuntimeError",
]

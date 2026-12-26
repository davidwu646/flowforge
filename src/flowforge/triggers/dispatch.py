"""Trigger request normalization, in-memory run queue, and dispatcher."""

from __future__ import annotations

import heapq
import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import RLock
from typing import Any, NamedTuple

from ..domain.errors import FlowForgeError, ValidationError
from ..engine.clock import Clock, SystemClock
from ..scheduling.scheduler import TRIGGER_TYPE_SCHEDULE, TriggerEvent
from .webhook import WebhookEvent

TRIGGER_TYPE_WEBHOOK: str = "webhook"
TRIGGER_TYPE_MANUAL: str = "manual"
VALID_TRIGGER_TYPES: frozenset[str] = frozenset(
    {TRIGGER_TYPE_SCHEDULE, TRIGGER_TYPE_WEBHOOK, TRIGGER_TYPE_MANUAL}
)

DEFAULT_QUEUE_CAPACITY: int = 1000
DEFAULT_MAX_ATTEMPTS: int = 3
DEFAULT_IDEMPOTENCY_WINDOW: timedelta = timedelta(minutes=5)

DISPATCH_STATUS_ACKED: str = "acked"
DISPATCH_STATUS_NACKED: str = "nacked"

ClockLike = Clock | Callable[[], datetime]


class QueueFullError(FlowForgeError):
    """Raised when a run queue is at capacity and cannot accept a request."""

    code = "QUEUE_FULL"

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        super().__init__(
            f"Run queue is full (capacity={capacity})",
            details={"capacity": capacity},
        )


class EnqueueResult(NamedTuple):
    """Result of enqueueing a request, including duplicate detection."""

    request: RunRequest
    duplicate: bool


def _require_non_empty_text(
    value: object,
    *,
    field_name: str,
    owner: str = "RunRequest",
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"{owner}.{field_name} must be a non-empty string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value": value.isoformat()},
        )
    return value


def _require_priority(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            "RunRequest.priority must be an integer",
            details={"field": "priority", "value": repr(value)},
        )
    return value


def _normalize_payload(payload: object) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise ValidationError(
            "RunRequest.payload must be a mapping",
            details={"field": "payload", "value_type": type(payload).__name__},
        )
    return dict(payload)


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        system_clock = SystemClock()
        return system_clock.now
    if callable(getattr(clock, "now", None)):
        return clock.now  # type: ignore[union-attr,return-value]
    if callable(clock):
        return clock
    raise ValidationError(
        "clock must provide now() or be callable",
        details={"field": "clock", "value_type": type(clock).__name__},
    )


def _current_time(clock: ClockLike | None) -> datetime:
    now = _resolve_clock(clock)()
    return _require_aware_datetime(now, field_name="clock")


def _normalize_window(value: timedelta | float) -> timedelta:
    if isinstance(value, timedelta):
        window = value
    elif (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    ):
        window = timedelta(seconds=float(value))
    else:
        raise ValidationError(
            "RunQueue.idempotency_window must be a non-negative duration",
            details={"field": "idempotency_window", "value": repr(value)},
        )
    if window < timedelta(0):
        raise ValidationError(
            "RunQueue.idempotency_window must be a non-negative duration",
            details={"field": "idempotency_window", "value": repr(value)},
        )
    return window


@dataclass(frozen=True, slots=True)
class RunRequest:
    """Normalized request to execute a workflow run.

    Higher ``priority`` values are dequeued first. Requests with the same
    priority are dequeued in FIFO order.
    """

    request_id: str
    workflow_id: str
    trigger_type: str
    payload: dict[str, Any]
    idempotency_key: str
    requested_at: datetime
    priority: int = 0

    def __post_init__(self) -> None:
        _require_non_empty_text(self.request_id, field_name="request_id")
        _require_non_empty_text(self.workflow_id, field_name="workflow_id")
        if (
            not isinstance(self.trigger_type, str)
            or self.trigger_type not in VALID_TRIGGER_TYPES
        ):
            raise ValidationError(
                "RunRequest.trigger_type must be schedule, webhook, or manual",
                details={
                    "field": "trigger_type",
                    "value": repr(self.trigger_type),
                    "allowed": sorted(VALID_TRIGGER_TYPES),
                },
            )
        _require_non_empty_text(self.idempotency_key, field_name="idempotency_key")
        requested_at = _require_aware_datetime(
            self.requested_at,
            field_name="requested_at",
        )
        priority = _require_priority(self.priority)
        payload = _normalize_payload(self.payload)
        object.__setattr__(self, "requested_at", requested_at)
        object.__setattr__(self, "priority", priority)
        object.__setattr__(self, "payload", payload)


def from_trigger_event(
    event: TriggerEvent,
    *,
    priority: int = 0,
    request_id: str | None = None,
) -> RunRequest:
    """Convert a scheduler ``TriggerEvent`` into a ``RunRequest``."""

    if not isinstance(event, TriggerEvent):
        raise ValidationError(
            "from_trigger_event expects a TriggerEvent",
            details={"value_type": type(event).__name__},
        )
    return RunRequest(
        request_id=request_id if request_id is not None else uuid.uuid4().hex,
        workflow_id=event.workflow_id,
        trigger_type=TRIGGER_TYPE_SCHEDULE,
        payload=event.to_dict(),
        idempotency_key=event.idempotency_key,
        requested_at=event.fired_at,
        priority=priority,
    )


def from_webhook_event(
    event: WebhookEvent,
    *,
    priority: int = 0,
    request_id: str | None = None,
) -> RunRequest:
    """Convert a ``WebhookEvent`` into a ``RunRequest``.

    Mapping payloads are copied as-is. Non-mapping payloads are wrapped as
    ``{"body": payload}`` so every run request carries a dictionary payload.
    """

    if not isinstance(event, WebhookEvent):
        raise ValidationError(
            "from_webhook_event expects a WebhookEvent",
            details={"value_type": type(event).__name__},
        )
    payload: dict[str, Any]
    if isinstance(event.payload, Mapping):
        payload = dict(event.payload)
    else:
        payload = {"body": event.payload}
    return RunRequest(
        request_id=request_id if request_id is not None else uuid.uuid4().hex,
        workflow_id=event.workflow_id,
        trigger_type=TRIGGER_TYPE_WEBHOOK,
        payload=payload,
        idempotency_key=event.idempotency_key,
        requested_at=event.received_at,
        priority=priority,
    )


def manual_request(
    workflow_id: str,
    payload: Mapping[str, Any] | None,
    actor: str,
    *,
    priority: int = 0,
    request_id: str | None = None,
    requested_at: datetime | None = None,
    idempotency_key: str | None = None,
    clock: ClockLike | None = None,
) -> RunRequest:
    """Build a manual trigger request.

    ``actor`` is validated and included in the generated idempotency key. A
    caller-supplied ``idempotency_key`` overrides that generated key.
    """

    _require_non_empty_text(
        workflow_id,
        field_name="workflow_id",
        owner="manual_request",
    )
    _require_non_empty_text(actor, field_name="actor", owner="manual_request")
    normalized_payload = _normalize_payload(payload)
    resolved_request_id = (
        request_id if request_id is not None else uuid.uuid4().hex
    )
    resolved_requested_at = (
        requested_at if requested_at is not None else _current_time(clock)
    )
    resolved_idempotency_key = (
        idempotency_key
        if idempotency_key is not None
        else f"manual:{actor}:{workflow_id}:{resolved_request_id}"
    )
    return RunRequest(
        request_id=resolved_request_id,
        workflow_id=workflow_id,
        trigger_type=TRIGGER_TYPE_MANUAL,
        payload=normalized_payload,
        idempotency_key=resolved_idempotency_key,
        requested_at=resolved_requested_at,
        priority=priority,
    )


@dataclass(frozen=True, slots=True, order=True)
class _QueueEntry:
    sort_priority: int
    sequence: int
    request: RunRequest


class RunQueue:
    """Thread-safe in-memory priority queue for normalized run requests.

    ``capacity`` bounds only requests waiting in the queue, not requests that
    are currently running. When the queue is full, :meth:`enqueue` raises
    :class:`QueueFullError`. Idempotency is checked before capacity, so a
    duplicate request is returned even when the queue is full.

    Requests with higher ``priority`` values are dequeued first; requests with
    equal priority retain FIFO order. A request is considered a duplicate when
    its ``idempotency_key`` was seen within ``idempotency_window`` according
    to the injected clock.

    ``max_attempts`` is the total number of execution attempts, including the
    initial attempt. Each dequeue counts as one attempt; when a request is
    nacked after its final allowed attempt, it is moved to ``dead_letters``.
    """

    def __init__(
        self,
        capacity: int = DEFAULT_QUEUE_CAPACITY,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        idempotency_window: timedelta | float = DEFAULT_IDEMPOTENCY_WINDOW,
        clock: ClockLike | None = None,
    ) -> None:
        if (
            isinstance(capacity, bool)
            or not isinstance(capacity, int)
            or capacity < 1
        ):
            raise ValidationError(
                "RunQueue.capacity must be a positive integer",
                details={"field": "capacity", "value": repr(capacity)},
            )
        if (
            isinstance(max_attempts, bool)
            or not isinstance(max_attempts, int)
            or max_attempts < 1
        ):
            raise ValidationError(
                "RunQueue.max_attempts must be a positive integer",
                details={"field": "max_attempts", "value": repr(max_attempts)},
            )

        self._capacity = capacity
        self._max_attempts = max_attempts
        self._idempotency_window = _normalize_window(idempotency_window)
        self._clock = _resolve_clock(clock)
        self._lock = RLock()
        self._heap: list[_QueueEntry] = []
        self._sequence = 0
        self._running: dict[str, RunRequest] = {}
        self._attempts: dict[str, int] = {}
        self._dead: list[RunRequest] = []
        self._seen: dict[str, tuple[RunRequest, datetime]] = {}

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def idempotency_window(self) -> timedelta:
        return self._idempotency_window

    @property
    def dead_letters(self) -> list[RunRequest]:
        """Return a snapshot of requests that exhausted their attempts."""

        with self._lock:
            return list(self._dead)

    def enqueue(self, request: RunRequest) -> EnqueueResult:
        """Add a request and return ``(request, duplicate)``.

        If the same idempotency key was accepted within the retention window,
        the existing request is returned with ``duplicate=True`` and nothing
        is added to the queue. Raises :class:`QueueFullError` when the queued
        requests have reached capacity.
        """

        if not isinstance(request, RunRequest):
            raise ValidationError(
                "RunQueue.enqueue expects a RunRequest",
                details={"value_type": type(request).__name__},
            )
        with self._lock:
            now = self._now()
            self._prune_seen(now)
            existing = self._seen.get(request.idempotency_key)
            if existing is not None:
                return EnqueueResult(existing[0], True)
            if len(self._heap) >= self._capacity:
                raise QueueFullError(self._capacity)

            self._seen[request.idempotency_key] = (request, now)
            self._attempts.pop(request.request_id, None)
            self._push(request)
            return EnqueueResult(request, False)

    def dequeue(self) -> RunRequest | None:
        """Move the next queued request to running state and return it."""

        with self._lock:
            if not self._heap:
                return None
            entry = heapq.heappop(self._heap)
            request = entry.request
            self._running[request.request_id] = request
            self._attempts[request.request_id] = (
                self._attempts.get(request.request_id, 0) + 1
            )
            return request

    def ack(self, request_id: str | RunRequest) -> bool:
        """Acknowledge and remove a running request."""

        normalized_id = _request_id_from(request_id)
        with self._lock:
            if self._running.pop(normalized_id, None) is None:
                return False
            self._attempts.pop(normalized_id, None)
            return True

    def nack(self, request_id: str | RunRequest) -> bool:
        """Requeue a running request, or dead-letter it after max attempts.

        Returns ``False`` when the request is not currently running.
        """

        normalized_id = _request_id_from(request_id)
        with self._lock:
            request = self._running.pop(normalized_id, None)
            if request is None:
                return False
            attempts = self._attempts.get(normalized_id, 1)
            self._attempts[normalized_id] = attempts
            if attempts >= self._max_attempts:
                self._dead.append(request)
            else:
                self._push(request)
            return True

    def peek(self) -> RunRequest | None:
        """Return the next request without changing queue state."""

        with self._lock:
            if not self._heap:
                return None
            return self._heap[0].request

    def stats(self) -> dict[str, int]:
        """Return queued, running, and dead-letter counts."""

        with self._lock:
            return {
                "queued": len(self._heap),
                "running": len(self._running),
                "dead": len(self._dead),
            }

    def attempts_for(self, request_id: str | RunRequest) -> int:
        """Return the current attempt count for a request ID."""

        normalized_id = _request_id_from(request_id)
        with self._lock:
            return self._attempts.get(normalized_id, 0)

    def _push(self, request: RunRequest) -> None:
        entry = _QueueEntry(
            sort_priority=-request.priority,
            sequence=self._sequence,
            request=request,
        )
        self._sequence += 1
        heapq.heappush(self._heap, entry)

    def _now(self) -> datetime:
        return _require_aware_datetime(self._clock(), field_name="clock")

    def _prune_seen(self, now: datetime) -> None:
        if self._idempotency_window == timedelta(0):
            self._seen.clear()
            return
        expired = [
            key
            for key, (_, seen_at) in self._seen.items()
            if now - seen_at >= self._idempotency_window
        ]
        for key in expired:
            del self._seen[key]


def _request_id_from(request_id: str | RunRequest) -> str:
    if isinstance(request_id, RunRequest):
        return request_id.request_id
    if not isinstance(request_id, str) or not request_id.strip():
        raise ValidationError(
            "request_id must be a non-empty string",
            details={"field": "request_id", "value_type": type(request_id).__name__},
        )
    return request_id


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Outcome of dispatching one queued run request."""

    request_id: str
    status: str
    error: str | None = None


class Dispatcher:
    """Connect a ``RunQueue`` to a synchronous handler callable."""

    def __init__(
        self,
        queue: RunQueue,
        handler: Callable[[RunRequest], Any],
    ) -> None:
        if not isinstance(queue, RunQueue):
            raise ValidationError(
                "Dispatcher.queue must be a RunQueue",
                details={"value_type": type(queue).__name__},
            )
        if not callable(handler):
            raise ValidationError(
                "Dispatcher.handler must be callable",
                details={"value_type": type(handler).__name__},
            )
        self._queue = queue
        self._handler = handler

    @property
    def queue(self) -> RunQueue:
        return self._queue

    def run_once(self) -> DispatchResult | None:
        """Dequeue and handle one request, then ack or nack it.

        Returns ``None`` when the queue has no waiting request. Handler
        exceptions are not re-raised; they are captured as a short error
        summary in ``DispatchResult.error`` after the request is nacked.
        """

        request = self._queue.dequeue()
        if request is None:
            return None
        try:
            self._handler(request)
        except Exception as exc:
            self._queue.nack(request.request_id)
            message = str(exc)
            error = (
                f"{type(exc).__name__}: {message}"
                if message
                else type(exc).__name__
            )
            return DispatchResult(
                request_id=request.request_id,
                status=DISPATCH_STATUS_NACKED,
                error=error,
            )
        self._queue.ack(request.request_id)
        return DispatchResult(
            request_id=request.request_id,
            status=DISPATCH_STATUS_ACKED,
            error=None,
        )

    def drain(self, limit: int | None = None) -> list[DispatchResult]:
        """Dispatch up to ``limit`` attempts, or all available if omitted."""

        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 0
        ):
            raise ValidationError(
                "Dispatcher.drain limit must be a non-negative integer or None",
                details={"field": "limit", "value": repr(limit)},
            )
        results: list[DispatchResult] = []
        while limit is None or len(results) < limit:
            result = self.run_once()
            if result is None:
                break
            results.append(result)
        return results


__all__ = [
    "ClockLike",
    "DEFAULT_IDEMPOTENCY_WINDOW",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_QUEUE_CAPACITY",
    "DISPATCH_STATUS_ACKED",
    "DISPATCH_STATUS_NACKED",
    "DispatchResult",
    "Dispatcher",
    "EnqueueResult",
    "QueueFullError",
    "RunQueue",
    "RunRequest",
    "TRIGGER_TYPE_MANUAL",
    "TRIGGER_TYPE_WEBHOOK",
    "VALID_TRIGGER_TYPES",
    "from_trigger_event",
    "from_webhook_event",
    "manual_request",
]

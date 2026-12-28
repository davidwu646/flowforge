"""Thread-safe in-memory reference implementation of the task queue port."""

from __future__ import annotations

import heapq
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from threading import RLock

from .errors import DeadLetterNotFoundError, QueueValidationError
from .models import (
    DEFAULT_BASE_BACKOFF,
    DEFAULT_IDEMPOTENCY_WINDOW,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_BACKOFF,
    DEFAULT_QUEUE_NAME,
    DEFAULT_VISIBILITY_TIMEOUT,
    VISIBILITY_TIMEOUT_ERROR,
    ClaimedTask,
    ClockLike,
    DeadLetter,
    Duration,
    EnqueueResult,
    QueueTask,
    _add_duration,
    _clone_task,
    _current_time,
    _normalize_duration,
    _normalize_error,
    _normalize_priority,
    _receipt_from,
    _resolve_clock,
    _resolve_task,
    _validate_limit_offset,
    _validate_non_empty_text,
    _validate_optional_consumer,
    _validate_positive_int,
)


@dataclass(slots=True)
class _TaskRecord:
    task: QueueTask
    attempts: int
    created_at: datetime
    available_at: datetime
    last_error: str | None
    sequence: int


@dataclass(order=True, slots=True)
class _ReadyEntry:
    sort_priority: int
    sequence: int
    record: _TaskRecord = field(compare=False)


@dataclass(order=True, slots=True)
class _DelayedEntry:
    available_at: datetime
    sequence: int
    record: _TaskRecord = field(compare=False)


@dataclass(slots=True)
class _RunningRecord:
    record: _TaskRecord
    receipt: str
    claimed_at: datetime
    visibility_deadline: datetime
    consumer: str | None


class InMemoryQueue:
    """Thread-safe in-memory task queue with full retry and DLQ semantics.

    Tasks with higher ``priority`` values are claimed first; tasks with equal
    priority are claimed in FIFO order. Delayed tasks become claimable once
    the injected clock reaches their ``available_at`` time. A claimed task is
    leased until the visibility timeout expires, after which another claim may
    take it over and the previous receipt is invalidated.

    ``max_attempts`` counts the initial attempt and every retry. A claim
    increments the attempt counter; when a task is nacked (or its visibility
    expires) at the maximum attempt count, it is moved to dead letters. A
    task reclaimed after a visibility timeout consumes another attempt.
    """

    def __init__(
        self,
        name: str = DEFAULT_QUEUE_NAME,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        visibility_timeout: Duration = DEFAULT_VISIBILITY_TIMEOUT,
        idempotency_window: Duration = DEFAULT_IDEMPOTENCY_WINDOW,
        base_backoff: Duration = DEFAULT_BASE_BACKOFF,
        max_backoff: Duration = DEFAULT_MAX_BACKOFF,
        clock: ClockLike | None = None,
    ) -> None:
        self._name = _validate_non_empty_text(
            name,
            field_name="name",
            owner="InMemoryQueue",
        )
        self._max_attempts = _validate_positive_int(
            max_attempts,
            field_name="max_attempts",
        )
        self._visibility_timeout = _normalize_duration(
            visibility_timeout,
            field_name="visibility_timeout",
            allow_zero=False,
        )
        self._idempotency_window = _normalize_duration(
            idempotency_window,
            field_name="idempotency_window",
            allow_zero=True,
        )
        self._base_backoff = _normalize_duration(
            base_backoff,
            field_name="base_backoff",
            allow_zero=True,
        )
        self._max_backoff = _normalize_duration(
            max_backoff,
            field_name="max_backoff",
            allow_zero=True,
        )
        self._clock = _resolve_clock(clock)
        self._lock = RLock()
        self._ready: list[_ReadyEntry] = []
        self._delayed: list[_DelayedEntry] = []
        self._running: dict[str, _RunningRecord] = {}
        self._dead: list[tuple[DeadLetter, int]] = []
        self._seen: dict[str, tuple[QueueTask, datetime]] = {}
        self._sequence = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def visibility_timeout(self) -> timedelta:
        return timedelta(seconds=self._visibility_timeout)

    @property
    def idempotency_window(self) -> timedelta:
        return timedelta(seconds=self._idempotency_window)

    @property
    def base_backoff(self) -> timedelta:
        return timedelta(seconds=self._base_backoff)

    @property
    def max_backoff(self) -> timedelta:
        return timedelta(seconds=self._max_backoff)

    def enqueue(
        self,
        task: QueueTask,
        *,
        delay: Duration = 0.0,
    ) -> EnqueueResult:
        """Add *task* and return ``(task, duplicate)``.

        If the same non-empty ``idempotency_key`` was accepted within the
        retention window, the previously stored task is returned with
        ``duplicate=True`` and no new task is scheduled. A window of zero
        disables deduplication.
        """

        if not isinstance(task, QueueTask):
            raise QueueValidationError(
                "enqueue expects a QueueTask",
                details={"field": "task", "value_type": type(task).__name__},
            )
        delay_seconds = _normalize_duration(
            delay,
            field_name="delay",
            allow_zero=True,
        )
        with self._lock:
            now = self._now()
            resolved = _resolve_task(task, self._max_attempts)
            if resolved.idempotency_key is not None:
                self._prune_seen_locked(now)
                existing = self._seen.get(resolved.idempotency_key)
                if existing is not None:
                    return EnqueueResult(
                        task=_clone_task(existing[0]),
                        duplicate=True,
                    )
                if self._idempotency_window > 0:
                    self._seen[resolved.idempotency_key] = (
                        _clone_task(resolved),
                        now,
                    )
            record = _TaskRecord(
                task=resolved,
                attempts=0,
                created_at=now,
                available_at=_add_duration(
                    now,
                    delay_seconds,
                    field_name="delay",
                ),
                last_error=None,
                sequence=self._next_sequence_locked(),
            )
            self._schedule_locked(record, delay_seconds)
            return EnqueueResult(task=_clone_task(resolved), duplicate=False)

    def claim(
        self,
        *,
        limit: int = 1,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> list[ClaimedTask]:
        """Lease up to *limit* available tasks in priority/FIFO order."""

        normalized_limit = _validate_positive_int(limit, field_name="limit")
        timeout_seconds = (
            self._visibility_timeout
            if visibility_timeout is None
            else _normalize_duration(
                visibility_timeout,
                field_name="visibility_timeout",
                allow_zero=False,
            )
        )
        normalized_consumer = _validate_optional_consumer(consumer)
        with self._lock:
            now = self._now()
            deadline = _add_duration(
                now,
                timeout_seconds,
                field_name="visibility_timeout",
            )
            self._expire_running_locked(now)
            self._promote_delayed_locked(now)
            claimed: list[ClaimedTask] = []
            while len(claimed) < normalized_limit and self._ready:
                entry = heapq.heappop(self._ready)
                record = entry.record
                if record.attempts >= self._effective_max_attempts(record.task):
                    self._dead_letter_locked(
                        record,
                        now,
                        record.last_error or VISIBILITY_TIMEOUT_ERROR,
                    )
                    continue
                record.attempts += 1
                receipt = uuid.uuid4().hex
                self._running[receipt] = _RunningRecord(
                    record=record,
                    receipt=receipt,
                    claimed_at=now,
                    visibility_deadline=deadline,
                    consumer=normalized_consumer,
                )
                claimed.append(
                    ClaimedTask(
                        task=_clone_task(record.task),
                        receipt=receipt,
                        attempt=record.attempts,
                        claimed_at=now,
                        visibility_deadline=deadline,
                        consumer=normalized_consumer,
                    )
                )
            return claimed

    def dequeue(
        self,
        *,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> ClaimedTask | None:
        """Lease the single next available task, or return ``None``."""

        claimed = self.claim(
            limit=1,
            visibility_timeout=visibility_timeout,
            consumer=consumer,
        )
        return claimed[0] if claimed else None

    def ack(self, target: ClaimedTask | str) -> bool:
        """Acknowledge an active claim, returning ``False`` if unknown/stale."""

        receipt = _receipt_from(target)
        with self._lock:
            return self._running.pop(receipt, None) is not None

    def nack(
        self,
        target: ClaimedTask | str,
        *,
        error: str | None = None,
        delay: Duration | None = None,
    ) -> bool:
        """Requeue a claim with backoff or dead-letter it at the limit."""

        receipt = _receipt_from(target)
        error_text = _normalize_error(error)
        explicit_delay = (
            None
            if delay is None
            else _normalize_duration(delay, field_name="delay", allow_zero=True)
        )
        with self._lock:
            now = self._now()
            running = self._running.get(receipt)
            if running is None:
                return False
            record = running.record
            if record.attempts >= self._effective_max_attempts(record.task):
                self._running.pop(receipt, None)
                self._dead_letter_locked(
                    record,
                    now,
                    error_text if error_text is not None else record.last_error,
                )
                return True
            retry_delay = (
                explicit_delay
                if explicit_delay is not None
                else self._backoff_seconds(record.attempts)
            )
            available_at = _add_duration(
                now,
                retry_delay,
                field_name="delay",
            )
            self._running.pop(receipt, None)
            if error_text is not None:
                record.last_error = error_text
            record.available_at = available_at
            record.sequence = self._next_sequence_locked()
            self._schedule_locked(record, retry_delay)
            return True

    def dead_letters(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DeadLetter]:
        """Return isolated dead-letter snapshots ordered by failure time."""

        normalized_limit, normalized_offset = _validate_limit_offset(limit, offset)
        with self._lock:
            ordered = sorted(
                self._dead,
                key=lambda item: (item[0].failed_at, item[1]),
            )
            selected = ordered[
                normalized_offset : normalized_offset + normalized_limit
            ]
            return [
                DeadLetter(
                    letter_id=letter.letter_id,
                    task=_clone_task(letter.task),
                    attempts=letter.attempts,
                    failed_at=letter.failed_at,
                    last_error=letter.last_error,
                )
                for letter, _ in selected
            ]

    def redeliver(
        self,
        letter_id: str,
        *,
        priority: int | None = None,
        delay: Duration = 0.0,
    ) -> QueueTask:
        """Remove a dead letter and enqueue it with a fresh retry budget."""

        normalized_letter_id = _validate_non_empty_text(
            letter_id,
            field_name="letter_id",
            owner="queue",
        )
        normalized_priority = (
            None
            if priority is None
            else _normalize_priority(priority, field_name="priority")
        )
        delay_seconds = _normalize_duration(
            delay,
            field_name="delay",
            allow_zero=True,
        )
        with self._lock:
            now = self._now()
            index = next(
                (
                    position
                    for position, (letter, _) in enumerate(self._dead)
                    if letter.letter_id == normalized_letter_id
                ),
                None,
            )
            if index is None:
                raise DeadLetterNotFoundError(normalized_letter_id)
            letter, _ = self._dead[index]
            new_priority = (
                letter.task.priority
                if normalized_priority is None
                else normalized_priority
            )
            new_task = replace(
                letter.task,
                priority=new_priority,
                max_attempts=self._effective_max_attempts(letter.task),
            )
            available_at = _add_duration(
                now,
                delay_seconds,
                field_name="delay",
            )
            self._dead.pop(index)
            record = _TaskRecord(
                task=new_task,
                attempts=0,
                created_at=now,
                available_at=available_at,
                last_error=None,
                sequence=self._next_sequence_locked(),
            )
            self._schedule_locked(record, delay_seconds)
            return _clone_task(new_task)

    def _now(self) -> datetime:
        return _current_time(self._clock)

    def _next_sequence_locked(self) -> int:
        sequence = self._sequence
        self._sequence += 1
        return sequence

    def _effective_max_attempts(self, task: QueueTask) -> int:
        return task.max_attempts if task.max_attempts is not None else self._max_attempts

    def _backoff_seconds(self, attempts: int) -> float:
        exponent = min(max(0, attempts - 1), 30)
        return min(self._max_backoff, self._base_backoff * (2**exponent))

    def _schedule_locked(self, record: _TaskRecord, delay_seconds: float) -> None:
        if delay_seconds > 0:
            heapq.heappush(
                self._delayed,
                _DelayedEntry(record.available_at, record.sequence, record),
            )
            return
        heapq.heappush(
            self._ready,
            _ReadyEntry(-record.task.priority, record.sequence, record),
        )

    def _promote_delayed_locked(self, now: datetime) -> None:
        while self._delayed and self._delayed[0].available_at <= now:
            entry = heapq.heappop(self._delayed)
            record = entry.record
            heapq.heappush(
                self._ready,
                _ReadyEntry(-record.task.priority, record.sequence, record),
            )

    def _expire_running_locked(self, now: datetime) -> None:
        expired = [
            running
            for running in self._running.values()
            if running.visibility_deadline <= now
        ]
        for running in expired:
            self._running.pop(running.receipt, None)
            record = running.record
            record.last_error = VISIBILITY_TIMEOUT_ERROR
            if record.attempts >= self._effective_max_attempts(record.task):
                self._dead_letter_locked(record, now, record.last_error)
                continue
            record.available_at = now
            record.sequence = self._next_sequence_locked()
            heapq.heappush(
                self._ready,
                _ReadyEntry(-record.task.priority, record.sequence, record),
            )

    def _dead_letter_locked(
        self,
        record: _TaskRecord,
        failed_at: datetime,
        last_error: str | None,
    ) -> None:
        letter = DeadLetter(
            letter_id=uuid.uuid4().hex,
            task=_clone_task(record.task),
            attempts=max(1, record.attempts),
            failed_at=failed_at,
            last_error=last_error,
        )
        self._dead.append((letter, self._next_sequence_locked()))

    def _prune_seen_locked(self, now: datetime) -> None:
        if self._idempotency_window <= 0:
            self._seen.clear()
            return
        window = timedelta(seconds=self._idempotency_window)
        expired = [
            key
            for key, (_, seen_at) in self._seen.items()
            if now - seen_at >= window
        ]
        for key in expired:
            del self._seen[key]


__all__ = ["InMemoryQueue"]

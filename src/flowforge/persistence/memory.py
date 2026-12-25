"""Thread-safe in-memory repository and outbox implementations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any

from ..domain.enums import RunStatus
from ..domain.errors import ValidationError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ._utils import (
    build_outbox_event,
    clone_event,
    clone_run,
    clone_workflow,
    failure_backoff,
    lease_until,
    normalize_status,
    normalize_time_filter,
    run_matches_filters,
    run_sort_key,
    validate_expected_version,
    validate_pagination,
    validate_seconds,
)
from .errors import (
    DuplicateRecordError,
    PersistenceError,
    RecordNotFoundError,
    VersionConflictError,
)
from .models import OutboxEvent, ensure_utc


class InMemoryWorkflowRepository:
    """In-memory implementation of :class:`WorkflowRepository`."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._items: dict[str, tuple[WorkflowDefinition, int]] = {}

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        with self._lock:
            stored = self._items.get(workflow_id)
            return clone_workflow(stored[0]) if stored is not None else None

    def get_version(self, workflow_id: str) -> int | None:
        with self._lock:
            stored = self._items.get(workflow_id)
            return stored[1] if stored is not None else None

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None:
        with self._lock:
            stored = self._items.get(workflow_id)
            if stored is None:
                return None
            return clone_workflow(stored[0]), stored[1]

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_workflow(workflow)
        with self._lock:
            existing = self._items.get(isolated.id)
            actual = existing[1] if existing is not None else 0
            if expected is not None and expected != actual:
                raise VersionConflictError(
                    isolated.id,
                    expected_version=expected,
                    actual_version=actual,
                    repository="workflows",
                )
            new_version = actual + 1
            self._items[isolated.id] = (isolated, new_version)
            return new_version

    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = validate_expected_version(expected_version)
        with self._lock:
            existing = self._items.get(workflow_id)
            if existing is None:
                return False
            if expected is not None and expected != existing[1]:
                raise VersionConflictError(
                    workflow_id,
                    expected_version=expected,
                    actual_version=existing[1],
                    repository="workflows",
                )
            del self._items[workflow_id]
            return True

    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        with self._lock:
            ordered = sorted(self._items.values(), key=lambda item: item[0].id)
            selected = ordered[normalized_offset : normalized_offset + normalized_limit]
            return [clone_workflow(workflow) for workflow, _ in selected]

    def count(self) -> int:
        with self._lock:
            return len(self._items)


class InMemoryOutbox:
    """Thread-safe in-memory transactional outbox."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._items: dict[str, OutboxEvent] = {}

    def enqueue(
        self,
        event: OutboxEvent | str | None = None,
        event_type: str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        aggregate: str | None = None,
        event_id: str | None = None,
        created_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
    ) -> OutboxEvent:
        built = build_outbox_event(
            event,
            event_type,
            payload,
            aggregate=aggregate,
            event_id=event_id,
            created_at=created_at,
            next_attempt_at=next_attempt_at,
        )
        with self._lock:
            return clone_event(self._enqueue_locked(built))

    def _enqueue_locked(self, event: OutboxEvent) -> OutboxEvent:
        if event.id in self._items:
            raise DuplicateRecordError(event.id, collection="outbox")
        isolated = clone_event(event)
        self._items[isolated.id] = isolated
        return isolated

    def get(self, event_id: str) -> OutboxEvent | None:
        with self._lock:
            event = self._items.get(event_id)
            return clone_event(event) if event is not None else None

    def claim(
        self,
        now: datetime | None = None,
        *,
        limit: int = 10,
        lease_seconds: float = 60.0,
    ) -> list[OutboxEvent]:
        normalized_limit, _ = validate_pagination(limit, 0)
        lease = validate_seconds(lease_seconds, field_name="lease_seconds")
        claimed_at = ensure_utc(
            datetime.now(timezone.utc) if now is None else now,
            field_name="now",
        )
        with self._lock:
            eligible = [
                event
                for event in self._items.values()
                if event.published_at is None
                and (event.next_attempt_at is None or event.next_attempt_at <= claimed_at)
            ]
            eligible.sort(key=lambda event: (event.created_at, event.id))
            claimed: list[OutboxEvent] = []
            for event in eligible[:normalized_limit]:
                updated = replace(
                    event,
                    attempts=event.attempts + 1,
                    next_attempt_at=lease_until(claimed_at, lease),
                )
                self._items[event.id] = updated
                claimed.append(clone_event(updated))
            return claimed

    def mark_published(
        self,
        event_id: str,
        *,
        published_at: datetime | None = None,
    ) -> OutboxEvent:
        timestamp = ensure_utc(
            datetime.now(timezone.utc) if published_at is None else published_at,
            field_name="published_at",
        )
        with self._lock:
            event = self._items.get(event_id)
            if event is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            updated = replace(event, published_at=timestamp, next_attempt_at=None)
            self._items[event_id] = updated
            return clone_event(updated)

    def mark_failed(
        self,
        event_id: str,
        *,
        now: datetime | None = None,
        base_delay: float = 5.0,
        max_delay: float = 3600.0,
    ) -> OutboxEvent:
        failed_at = ensure_utc(
            datetime.now(timezone.utc) if now is None else now,
            field_name="now",
        )
        base = validate_seconds(base_delay, field_name="base_delay")
        maximum = validate_seconds(max_delay, field_name="max_delay")
        with self._lock:
            event = self._items.get(event_id)
            if event is None:
                raise RecordNotFoundError(event_id, collection="outbox")
            if event.published_at is not None:
                raise PersistenceError(
                    f"Outbox event {event_id!r} is already published",
                    details={"record_id": event_id},
                )
            delay = failure_backoff(event.attempts, base_delay=base, max_delay=maximum)
            updated = replace(event, next_attempt_at=lease_until(failed_at, delay))
            self._items[event_id] = updated
            return clone_event(updated)

    def list(
        self,
        *,
        published: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[OutboxEvent]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        with self._lock:
            events = list(self._items.values())
            if published is not None:
                events = [
                    event
                    for event in events
                    if (event.published_at is not None) is published
                ]
            events.sort(key=lambda event: (event.created_at, event.id))
            selected = events[normalized_offset : normalized_offset + normalized_limit]
            return [clone_event(event) for event in selected]

    def count(self) -> int:
        with self._lock:
            return len(self._items)


class InMemoryRunRepository:
    """In-memory run repository with optional atomic outbox writes."""

    def __init__(self, outbox: InMemoryOutbox | None = None) -> None:
        self._lock = RLock()
        self._items: dict[str, tuple[WorkflowRun, int]] = {}
        self.outbox = outbox if outbox is not None else InMemoryOutbox()

    def get(self, run_id: str) -> WorkflowRun | None:
        with self._lock:
            stored = self._items.get(run_id)
            return clone_run(stored[0]) if stored is not None else None

    def get_version(self, run_id: str) -> int | None:
        with self._lock:
            stored = self._items.get(run_id)
            return stored[1] if stored is not None else None

    def get_with_version(self, run_id: str) -> tuple[WorkflowRun, int] | None:
        with self._lock:
            stored = self._items.get(run_id)
            if stored is None:
                return None
            return clone_run(stored[0]), stored[1]

    def _save_locked(self, isolated: WorkflowRun, expected: int | None) -> int:
        existing = self._items.get(isolated.run_id)
        actual = existing[1] if existing is not None else 0
        if expected is not None and expected != actual:
            raise VersionConflictError(
                isolated.run_id,
                expected_version=expected,
                actual_version=actual,
                repository="runs",
            )
        new_version = actual + 1
        self._items[isolated.run_id] = (isolated, new_version)
        return new_version

    def save(
        self,
        run: WorkflowRun,
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_run(run)
        with self._lock:
            return self._save_locked(isolated, expected)

    def save_run_with_events(
        self,
        run: WorkflowRun,
        events: Sequence[OutboxEvent],
        *,
        expected_version: int | None = None,
    ) -> int:
        expected = validate_expected_version(expected_version)
        isolated = clone_run(run)
        prepared: list[OutboxEvent] = []
        for event in events:
            if not isinstance(event, OutboxEvent):
                raise ValidationError(
                    "events must contain OutboxEvent instances",
                    details={"value_type": type(event).__name__},
                )
            prepared.append(clone_event(event))
        with self._lock, self.outbox._lock:
            run_snapshot = dict(self._items)
            outbox_snapshot = dict(self.outbox._items)
            try:
                version = self._save_locked(isolated, expected)
                for event in prepared:
                    self.outbox._enqueue_locked(event)
                return version
            except Exception:
                self._items = run_snapshot
                self.outbox._items = outbox_snapshot
                raise

    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        expected = validate_expected_version(expected_version)
        with self._lock:
            existing = self._items.get(run_id)
            if existing is None:
                return False
            if expected is not None and expected != existing[1]:
                raise VersionConflictError(
                    run_id,
                    expected_version=expected,
                    actual_version=existing[1],
                    repository="runs",
                )
            del self._items[run_id]
            return True

    def _filtered(
        self,
        *,
        workflow_id: str | None,
        status: RunStatus | str | None,
        started_after: datetime | None,
        started_before: datetime | None,
        finished_after: datetime | None,
        finished_before: datetime | None,
    ) -> list[WorkflowRun]:
        normalized_status = normalize_status(status)
        start_after = normalize_time_filter(started_after, field_name="started_after")
        start_before = normalize_time_filter(started_before, field_name="started_before")
        finish_after = normalize_time_filter(finished_after, field_name="finished_after")
        finish_before = normalize_time_filter(finished_before, field_name="finished_before")
        return [
            run
            for run, _ in self._items.values()
            if run_matches_filters(
                run,
                workflow_id=workflow_id,
                status=normalized_status,
                started_after=start_after,
                started_before=start_before,
                finished_after=finish_after,
                finished_before=finish_before,
            )
        ]

    def list(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[WorkflowRun]:
        normalized_limit, normalized_offset = validate_pagination(limit, offset)
        with self._lock:
            filtered = self._filtered(
                workflow_id=workflow_id,
                status=status,
                started_after=started_after,
                started_before=started_before,
                finished_after=finished_after,
                finished_before=finished_before,
            )
            filtered.sort(key=run_sort_key, reverse=True)
            selected = filtered[normalized_offset : normalized_offset + normalized_limit]
            return [clone_run(run) for run in selected]

    def count(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
    ) -> int:
        with self._lock:
            return len(
                self._filtered(
                    workflow_id=workflow_id,
                    status=status,
                    started_after=started_after,
                    started_before=started_before,
                    finished_after=finished_after,
                    finished_before=finished_before,
                )
            )


InMemoryOutboxStore = InMemoryOutbox

__all__ = [
    "InMemoryOutbox",
    "InMemoryOutboxStore",
    "InMemoryRunRepository",
    "InMemoryWorkflowRepository",
]

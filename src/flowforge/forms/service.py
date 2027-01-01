"""Thread-safe in-memory form schema and task service."""

from __future__ import annotations

import json
import statistics
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from types import MappingProxyType
from typing import Any, Protocol

from .errors import (
    FormSchemaError,
    FormSchemaNotFoundError,
    FormStateError,
    FormTaskNotFoundError,
)
from .schema import FormSchema
from .tasks import (
    DEFAULT_AT_RISK_RATIO,
    DEFAULT_ESCALATION_THRESHOLD,
    AssigneeType,
    FormTask,
    FormTaskStatus,
    SlaStatus,
    TaskAction,
    TaskHistoryEntry,
    ensure_utc,
    utc_now,
)

STATE_FORMAT = "flowforge.forms"
STATE_SCHEMA_VERSION = 1


class ClockLike(Protocol):
    """Protocol for clocks exposing a ``now`` method."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""


FormClock = Callable[[], datetime] | ClockLike


@dataclass(frozen=True, slots=True)
class FormStats:
    """Aggregate form task counts and completion timings."""

    total: int
    counts_by_status: Mapping[FormTaskStatus, int]
    median_completion_seconds: float | None
    overdue_count: int
    escalated_count: int

    @property
    def median_completion_time(self) -> timedelta | None:
        """Return median completion latency as a timedelta."""

        if self.median_completion_seconds is None:
            return None
        return timedelta(seconds=self.median_completion_seconds)

    def to_dict(self) -> dict[str, Any]:
        """Serialize statistics to JSON-compatible primitives."""

        return {
            "total": self.total,
            "counts_by_status": {
                status.value: self.counts_by_status.get(status, 0)
                for status in FormTaskStatus
            },
            "median_completion_seconds": self.median_completion_seconds,
            "overdue_count": self.overdue_count,
            "escalated_count": self.escalated_count,
        }


def _decode_state(payload: Mapping[str, Any] | str | bytes | bytearray) -> Mapping[str, Any]:
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise FormStateError("form state is not valid JSON", reason="invalid_json") from exc
    elif isinstance(payload, Mapping):
        parsed = payload
    else:
        raise FormStateError("form state must be a mapping or JSON string", reason="invalid_type")
    if not isinstance(parsed, Mapping):
        raise FormStateError("form state root must be an object", reason="invalid_root")
    return parsed


class FormService:
    """In-memory versioned form registry and human-task workflow service."""

    def __init__(self, *, clock: FormClock | None = None) -> None:
        if clock is not None and not callable(clock) and not hasattr(clock, "now"):
            raise TypeError("clock must be callable or expose now()")
        self._clock = clock
        self._lock = RLock()
        self._schemas: dict[str, dict[int, FormSchema]] = {}
        self._tasks: dict[str, FormTask] = {}

    def now(self) -> datetime:
        """Return the current normalized UTC time from the injected clock."""

        raw = self._clock() if callable(self._clock) else (
            self._clock.now() if self._clock is not None else utc_now()
        )
        return ensure_utc(raw, field_name="clock()")

    def _at(self, at: datetime | None) -> datetime:
        return ensure_utc(at, field_name="at") if at is not None else self.now()

    def register_schema(self, schema: FormSchema) -> FormSchema:
        """Register a schema version; duplicate id/version pairs conflict."""

        if not isinstance(schema, FormSchema):
            raise FormSchemaError("schema must be a FormSchema")
        with self._lock:
            versions = self._schemas.setdefault(schema.id, {})
            if schema.version in versions:
                raise FormSchemaError(
                    f"form schema {schema.id!r} version {schema.version} is already registered",
                    field="version",
                    reason="duplicate_version",
                )
            versions[schema.version] = schema
        return schema

    def get_schema(self, schema_id: str, *, version: int | None = None) -> FormSchema:
        """Return a registered schema, defaulting to the latest version."""

        with self._lock:
            versions = self._schemas.get(schema_id)
            if not versions:
                raise FormSchemaNotFoundError(schema_id, version=version)
            if version is None:
                return versions[max(versions)]
            schema = versions.get(version)
            if schema is None:
                raise FormSchemaNotFoundError(schema_id, version=version)
            return schema

    def list_schemas(self, schema_id: str | None = None) -> tuple[FormSchema, ...]:
        """Return registered schemas sorted by id and version."""

        with self._lock:
            if schema_id is not None:
                versions = self._schemas.get(schema_id, {})
                return tuple(versions[number] for number in sorted(versions))
            items = [
                self._schemas[key][number]
                for key in sorted(self._schemas)
                for number in sorted(self._schemas[key])
            ]
        return tuple(items)

    def create_task(
        self,
        schema_id: str,
        assignee: str,
        *,
        assignee_type: AssigneeType | str = AssigneeType.USER,
        schema_version: int | None = None,
        task_id: str | None = None,
        due_at: datetime | None = None,
        escalation_threshold: timedelta = DEFAULT_ESCALATION_THRESHOLD,
        at_risk_ratio: float = DEFAULT_AT_RISK_RATIO,
        actor: str = "system",
        at: datetime | None = None,
    ) -> FormTask:
        """Create a pending task pinned to the selected schema version."""

        schema = self.get_schema(schema_id, version=schema_version)
        timestamp = self._at(at)
        identifier = task_id or f"frm_{uuid.uuid4().hex}"
        entry = TaskHistoryEntry(
            actor=actor,
            at=timestamp,
            action=TaskAction.CREATED,
            note=f"assigned to {assignee_type}",
            from_status=None,
            to_status=FormTaskStatus.PENDING,
        )
        task = FormTask(
            task_id=identifier,
            schema=schema,
            assignee=assignee,
            assignee_type=assignee_type,
            status=FormTaskStatus.PENDING,
            created_at=timestamp,
            updated_at=timestamp,
            due_at=due_at,
            escalation_threshold=escalation_threshold,
            at_risk_ratio=at_risk_ratio,
            history=(entry,),
        )
        with self._lock:
            if task.task_id in self._tasks:
                raise FormSchemaError(f"form task {task.task_id!r} already exists")
            self._tasks[task.task_id] = task
        return task

    def get_task(self, task_id: str, *, now: datetime | None = None) -> FormTask:
        """Return one task, refreshing its escalation flag when due."""

        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise FormTaskNotFoundError(task_id)
            current = ensure_utc(now, field_name="now") if now is not None else self.now()
            updated = task.with_escalation(current)
            if updated is not task:
                self._tasks[task_id] = updated
            return updated

    def _replace_task(self, task: FormTask) -> FormTask:
        with self._lock:
            if task.task_id not in self._tasks:
                raise FormTaskNotFoundError(task.task_id)
            self._tasks[task.task_id] = task
        return task

    def _mutate(
        self,
        task_id: str,
        operation: Callable[[FormTask], FormTask],
    ) -> FormTask:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise FormTaskNotFoundError(task_id)
            updated = operation(task)
            self._tasks[task_id] = updated
            return updated

    def claim(self, task_id: str, actor: str, *, at: datetime | None = None) -> FormTask:
        """Claim a group-assigned task."""

        return self._mutate(task_id, lambda task: task.claim(actor, at=self._at(at)))

    def save_draft(
        self,
        task_id: str,
        values: Mapping[str, Any],
        actor: str,
        *,
        at: datetime | None = None,
    ) -> FormTask:
        """Save a partially validated draft."""

        return self._mutate(
            task_id, lambda task: task.save_draft(values, actor, at=self._at(at))
        )

    def submit(
        self,
        task_id: str,
        values: Mapping[str, Any],
        actor: str,
        *,
        at: datetime | None = None,
    ) -> FormTask:
        """Submit fully validated values."""

        return self._mutate(task_id, lambda task: task.submit(values, actor, at=self._at(at)))

    def approve(
        self,
        task_id: str,
        actor: str,
        *,
        comment: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Approve a submitted task."""

        return self._mutate(
            task_id,
            lambda task: task.approve(actor, comment=comment, at=self._at(at)),
        )

    def reject(
        self,
        task_id: str,
        actor: str,
        *,
        comment: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Reject a submitted task."""

        return self._mutate(
            task_id,
            lambda task: task.reject(actor, comment=comment, at=self._at(at)),
        )

    def cancel(
        self,
        task_id: str,
        actor: str,
        *,
        note: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Cancel a non-terminal task."""

        return self._mutate(
            task_id,
            lambda task: task.cancel(actor, note=note, at=self._at(at)),
        )

    def expire(self, task_id: str, *, at: datetime | None = None) -> FormTask:
        """Expire one non-terminal task."""

        return self._mutate(task_id, lambda task: task.expire(at=self._at(at)))

    def expire_due(self, *, now: datetime | None = None) -> tuple[FormTask, ...]:
        """Expire all non-terminal tasks whose due time has passed."""

        current = ensure_utc(now, field_name="now") if now is not None else self.now()
        expired: list[FormTask] = []
        with self._lock:
            for task_id, task in sorted(self._tasks.items()):
                if task.due_at is None or task.is_terminal or task.due_at > current:
                    continue
                updated = task.expire(at=current)
                self._tasks[task_id] = updated
                expired.append(updated)
        return tuple(expired)

    def delegate(
        self,
        task_id: str,
        to_user: str,
        actor: str,
        *,
        note: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Delegate an open task to another user."""

        return self._mutate(
            task_id,
            lambda task: task.delegate(to_user, actor, note=note, at=self._at(at)),
        )

    def list_tasks(
        self,
        *,
        assignee: str | None = None,
        status: FormTaskStatus | str | Iterable[FormTaskStatus | str] | None = None,
        overdue: bool | None = None,
        schema_id: str | None = None,
        schema_version: int | None = None,
        now: datetime | None = None,
    ) -> tuple[FormTask, ...]:
        """Query tasks by assignee, status, overdue health, or schema pin."""

        current = ensure_utc(now, field_name="now") if now is not None else self.now()
        statuses: set[FormTaskStatus] | None
        if status is None:
            statuses = None
        elif isinstance(status, (FormTaskStatus, str)):
            statuses = {FormTaskStatus(status.strip().lower()) if isinstance(status, str) else status}
        else:
            statuses = {
                FormTaskStatus(item.strip().lower()) if isinstance(item, str) else item
                for item in status
            }
        result: list[FormTask] = []
        with self._lock:
            for task_id, task in sorted(self._tasks.items()):
                updated = task.with_escalation(current)
                if updated is not task:
                    self._tasks[task_id] = updated
                    task = updated
                if assignee is not None and task.assignee != assignee:
                    continue
                if statuses is not None and task.status not in statuses:
                    continue
                if schema_id is not None and task.schema.id != schema_id:
                    continue
                if schema_version is not None and task.schema.version != schema_version:
                    continue
                is_overdue = task.sla_status(current) is SlaStatus.OVERDUE
                if overdue is not None and is_overdue is not overdue:
                    continue
                result.append(task)
        return tuple(result)

    def snapshot(self) -> tuple[FormTask, ...]:
        """Return a deterministically sorted task snapshot."""

        with self._lock:
            return tuple(
                self._tasks[task_id]
                for task_id in sorted(
                    self._tasks,
                    key=lambda key: (self._tasks[key].created_at, key),
                )
            )

    def stats(self, *, now: datetime | None = None) -> FormStats:
        """Return status counts, median completion time, and SLA totals."""

        current = ensure_utc(now, field_name="now") if now is not None else self.now()
        tasks = self.snapshot()
        counts = {status: 0 for status in FormTaskStatus}
        latencies: list[float] = []
        overdue_count = 0
        escalated_count = 0
        for task in tasks:
            counts[task.status] += 1
            if task.sla_status(current) is SlaStatus.OVERDUE:
                overdue_count += 1
            if task.is_escalated(current):
                escalated_count += 1
            if task.submitted_at is not None:
                latencies.append(max(0.0, (task.submitted_at - task.created_at).total_seconds()))
        median = float(statistics.median(latencies)) if latencies else None
        return FormStats(
            total=len(tasks),
            counts_by_status=MappingProxyType(counts),
            median_completion_seconds=median,
            overdue_count=overdue_count,
            escalated_count=escalated_count,
        )

    def export_state(self) -> dict[str, Any]:
        """Export schemas and tasks as JSON-compatible state."""

        with self._lock:
            schemas = [
                self._schemas[schema_id][version].to_dict()
                for schema_id in sorted(self._schemas)
                for version in sorted(self._schemas[schema_id])
            ]
            tasks = [task.to_dict() for task in self.snapshot()]
        return {
            "format": STATE_FORMAT,
            "schema_version": STATE_SCHEMA_VERSION,
            "schemas": schemas,
            "tasks": tasks,
        }

    def export_state_json(self, *, indent: int | None = None) -> str:
        """Serialize exported state to deterministic JSON text."""

        return json.dumps(
            self.export_state(),
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
            indent=indent,
        )

    def import_state(
        self,
        payload: Mapping[str, Any] | str | bytes | bytearray,
        *,
        replace: bool = True,
    ) -> None:
        """Validate and atomically import state produced by :meth:`export_state`."""

        if not isinstance(replace, bool):
            raise FormStateError("replace must be a boolean", reason="invalid_replace")
        parsed = _decode_state(payload)
        allowed = {"format", "schema_version", "schemas", "tasks"}
        unknown = sorted(set(parsed) - allowed)
        if unknown:
            raise FormStateError(f"unknown state field {unknown[0]!r}", reason="unknown_field")
        if parsed.get("format", STATE_FORMAT) != STATE_FORMAT:
            raise FormStateError("unsupported form state format", reason="unsupported_format")
        version = parsed.get("schema_version", STATE_SCHEMA_VERSION)
        if isinstance(version, bool) or version != STATE_SCHEMA_VERSION:
            raise FormStateError("unsupported form state schema version", reason="unsupported_version")
        raw_schemas = parsed.get("schemas")
        raw_tasks = parsed.get("tasks", [])
        if not isinstance(raw_schemas, list) or not isinstance(raw_tasks, list):
            raise FormStateError("schemas and tasks must be lists", reason="invalid_state")
        schemas: dict[tuple[str, int], FormSchema] = {}
        for index, raw in enumerate(raw_schemas):
            try:
                schema = FormSchema.from_dict(raw)
            except (FormSchemaError, TypeError, ValueError) as exc:
                raise FormStateError(
                    f"invalid schema at index {index}: {exc}",
                    reason="invalid_schema",
                ) from exc
            key = (schema.id, schema.version)
            if key in schemas:
                raise FormStateError(
                    f"duplicate schema {schema.id!r} version {schema.version}",
                    reason="duplicate_schema",
                )
            schemas[key] = schema
        tasks: dict[str, FormTask] = {}
        for index, raw in enumerate(raw_tasks):
            if not isinstance(raw, Mapping):
                raise FormStateError(f"invalid task at index {index}", reason="invalid_task")
            key = (raw.get("schema_id"), raw.get("schema_version"))
            schema = schemas.get(key)  # type: ignore[arg-type]
            if schema is None:
                raise FormStateError(
                    f"task at index {index} references an unregistered schema version",
                    reason="unknown_schema",
                )
            try:
                task = FormTask.from_dict(raw, schema)
            except (FormSchemaError, TypeError, ValueError) as exc:
                raise FormStateError(
                    f"invalid task at index {index}: {exc}",
                    reason="invalid_task",
                ) from exc
            if task.task_id in tasks:
                raise FormStateError(
                    f"duplicate task id {task.task_id!r}", reason="duplicate_task"
                )
            tasks[task.task_id] = task
        with self._lock:
            if not replace:
                for schema in schemas.values():
                    if schema.version in self._schemas.get(schema.id, {}):
                        raise FormStateError(
                            f"schema {schema.id!r} version {schema.version} already exists",
                            reason="duplicate_schema",
                        )
                for task_id in tasks:
                    if task_id in self._tasks:
                        raise FormStateError(
                            f"task {task_id!r} already exists", reason="duplicate_task"
                        )
                for schema in schemas.values():
                    self._schemas.setdefault(schema.id, {})[schema.version] = schema
                self._tasks.update(tasks)
                return
            new_schemas: dict[str, dict[int, FormSchema]] = {}
            for schema in schemas.values():
                new_schemas.setdefault(schema.id, {})[schema.version] = schema
            self._schemas = new_schemas
            self._tasks = dict(tasks)

    def __len__(self) -> int:
        """Return the number of stored tasks."""

        with self._lock:
            return len(self._tasks)


__all__ = [
    "STATE_FORMAT",
    "STATE_SCHEMA_VERSION",
    "ClockLike",
    "FormClock",
    "FormService",
    "FormStats",
]

"""Recovery scanning, planning, execution, and heartbeat tracking.

The recovery layer inspects :class:`~flowforge.execution.lifecycle.RunRegistry`
state plus a caller-supplied task-lease view. It turns orphaned lease/task
evidence into a deterministic :class:`RecoveryPlan`, then applies that plan
through injectable callbacks with dry-run support and TTL-backed idempotency.
"""

from __future__ import annotations

import inspect
import json
import math
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol, TypeAlias, runtime_checkable

from .errors import ExecutionError, ExecutionValidationError, describe_error
from .lifecycle import RunRecord, RunRegistry, RunState, VersionConflictError
from .results import ClockLike

Duration: TypeAlias = float | int | timedelta

DEFAULT_STUCK_RUN_THRESHOLD: Final[float] = 300.0
DEFAULT_LEASE_GRACE: Final[float] = 0.0
DEFAULT_MAX_RECOVERY_ATTEMPTS: Final[int] = 3
DEFAULT_MAX_ACTIONS_PER_SCAN: Final[int] = 100
DEFAULT_PER_TENANT_CAP: Final[int] = 50
DEFAULT_APPLIED_TTL: Final[float] = 300.0


class RecoveryError(ExecutionError):
    """Base class for recovery-control failures."""

    code = "RECOVERY_ERROR"


class MissingRecoveryCallbackError(RecoveryError):
    """Raised internally when a plan action needs an absent callback."""

    code = "RECOVERY_CALLBACK_MISSING"

    def __init__(self, action: str, callback_name: str) -> None:
        self.action = action
        self.callback_name = callback_name
        super().__init__(
            f"Action {action!r} requires a {callback_name!r} callback",
            details={"action": action, "callback": callback_name},
        )


class HeartbeatKind(StrEnum):
    """Namespace for a heartbeat record."""

    WORKER = "worker"
    RUN = "run"


class RecoveryAction(StrEnum):
    """Machine-readable recovery action kinds."""

    REQUEUE_TASK = "requeue_task"
    MARK_TIMED_OUT = "mark_timed_out"
    MARK_FAILED = "mark_failed"
    RESUME_RUN = "resume_run"
    COMPENSATE = "compensate"
    NOOP = "noop"


RecoveryActionType = RecoveryAction
RecoveryActionKind = RecoveryAction


class DeadlineHandling(StrEnum):
    """Policy for non-terminal runs whose deadline has elapsed."""

    MARK_TIMED_OUT = "mark_timed_out"
    MARK_FAILED = "mark_failed"
    COMPENSATE = "compensate"
    IGNORE = "ignore"


DeadlinePolicy = DeadlineHandling


class RecoveryOutcomeStatus(StrEnum):
    """Outcome of applying one recovery action."""

    APPLIED = "applied"
    DRY_RUN = "dry_run"
    SKIPPED = "skipped"
    FAILED = "failed"


def _utc_now() -> datetime:
    """Return the current UTC timestamp."""

    return datetime.now(timezone.utc)


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    """Validate and normalize a timezone-aware timestamp to UTC."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ExecutionValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    """Resolve a clock-like object to a normalized timestamp callback."""

    if clock is None:
        return _utc_now
    now_method = getattr(clock, "now", None)
    if callable(now_method):
        raw = now_method
    elif callable(clock):
        raw = clock
    else:
        raise ExecutionValidationError(
            "clock must provide now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read() -> datetime:
        return _normalize_timestamp(raw(), field_name="clock")

    return read


def _coerce_duration_seconds(
    value: object,
    *,
    field_name: str,
    minimum: float = 0.0,
    exclusive: bool = False,
) -> float:
    """Validate a duration and return its seconds as a finite float."""

    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
    else:
        raise ExecutionValidationError(
            f"{field_name} must be a number of seconds or timedelta",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not math.isfinite(seconds):
        raise ExecutionValidationError(
            f"{field_name} must be finite",
            details={"field": field_name},
        )
    if exclusive and seconds <= minimum:
        raise ExecutionValidationError(
            f"{field_name} must be greater than {minimum}",
            details={"field": field_name, "value": seconds},
        )
    if seconds < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be at least {minimum}",
            details={"field": field_name, "value": seconds},
        )
    try:
        timedelta(seconds=seconds)
    except (OverflowError, ValueError) as exc:
        raise ExecutionValidationError(
            f"{field_name} is outside the supported duration range",
            details={"field": field_name, "value": seconds},
        ) from exc
    return seconds


def _validate_text(
    value: object,
    *,
    field_name: str,
    optional: bool = False,
    max_length: int = 255,
) -> str | None:
    """Validate a required or optional non-empty string."""

    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise ExecutionValidationError(
            f"{field_name} must not exceed {max_length} characters",
            details={"field": field_name, "length": len(value)},
        )
    if "\x00" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain NUL characters",
            details={"field": field_name},
        )
    return value


def _validate_bool(value: object, *, field_name: str) -> bool:
    """Validate a boolean policy/configuration field."""

    if not isinstance(value, bool):
        raise ExecutionValidationError(
            f"{field_name} must be a boolean",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_nonnegative_int(value: object, *, field_name: str) -> int:
    """Validate an integer greater than or equal to zero."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 0",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_positive_int(value: object, *, field_name: str) -> int:
    """Validate an integer greater than zero."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 1",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _clone_mapping(value: Mapping[str, Any] | None, *, field_name: str) -> Mapping[str, Any]:
    """Deep-copy and validate JSON-compatible metadata."""

    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ExecutionValidationError(
            f"{field_name} must be a mapping",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        decoded = json.loads(
            json.dumps(
                dict(value),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
            )
        )
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"{field_name} must be JSON-compatible",
            details={"field": field_name},
        ) from exc
    if not isinstance(decoded, dict):
        raise ExecutionValidationError(
            f"{field_name} must encode to a JSON object",
            details={"field": field_name},
        )
    return MappingProxyType(decoded)


def _coerce_heartbeat_kind(value: object) -> HeartbeatKind:
    """Coerce a string or enum into :class:`HeartbeatKind`."""

    if isinstance(value, HeartbeatKind):
        return value
    try:
        return HeartbeatKind(str(value).lower())
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"invalid heartbeat kind {value!r}",
            details={"field": "kind", "value": repr(value)},
        ) from exc


def _coerce_recovery_action(value: object) -> RecoveryAction:
    """Coerce a string or enum into :class:`RecoveryAction`."""

    if isinstance(value, RecoveryAction):
        return value
    try:
        return RecoveryAction(str(value).lower())
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"invalid recovery action {value!r}",
            details={"field": "action", "value": repr(value)},
        ) from exc


def _coerce_deadline_handling(value: object) -> DeadlineHandling:
    """Coerce supported deadline-policy aliases into :class:`DeadlineHandling`."""

    if isinstance(value, DeadlineHandling):
        return value
    normalized = str(value).lower().replace("-", "_")
    aliases = {
        "timeout": DeadlineHandling.MARK_TIMED_OUT,
        "timed_out": DeadlineHandling.MARK_TIMED_OUT,
        "mark_timed_out": DeadlineHandling.MARK_TIMED_OUT,
        "fail": DeadlineHandling.MARK_FAILED,
        "failed": DeadlineHandling.MARK_FAILED,
        "mark_failed": DeadlineHandling.MARK_FAILED,
        "compensate": DeadlineHandling.COMPENSATE,
        "ignore": DeadlineHandling.IGNORE,
        "none": DeadlineHandling.IGNORE,
    }
    try:
        return aliases[normalized]
    except KeyError as exc:
        raise ExecutionValidationError(
            f"invalid deadline handling {value!r}",
            details={"field": "deadline_handling", "value": repr(value)},
        ) from exc


@dataclass(frozen=True, slots=True)
class HeartbeatRecord:
    """Immutable last-seen record for one worker or run heartbeat."""

    identifier: str
    kind: HeartbeatKind
    last_seen: datetime
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        identifier = str(_validate_text(self.identifier, field_name="identifier"))
        kind = _coerce_heartbeat_kind(self.kind)
        last_seen = _normalize_timestamp(self.last_seen, field_name="last_seen")
        metadata = _clone_mapping(self.metadata, field_name="metadata")
        object.__setattr__(self, "identifier", identifier)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "last_seen", last_seen)
        object.__setattr__(self, "metadata", metadata)

    @property
    def seen_at(self) -> datetime:
        """Alias for :attr:`last_seen`."""

        return self.last_seen

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the heartbeat."""

        return {
            "identifier": self.identifier,
            "kind": self.kind.value,
            "last_seen": self.last_seen.isoformat().replace("+00:00", "Z"),
            "metadata": dict(self.metadata),
        }


class HeartbeatTracker:
    """Thread-safe worker and run heartbeat tracker with TTL inspection/pruning."""

    def __init__(self, clock: ClockLike | None = None) -> None:
        self._clock = _resolve_clock(clock)
        self._lock = threading.RLock()
        self._records: dict[tuple[HeartbeatKind, str], HeartbeatRecord] = {}

    def _resolve_timestamp(
        self,
        timestamp: datetime | None,
        at: datetime | None,
    ) -> datetime:
        """Resolve explicit heartbeat timestamp arguments using the clock."""

        if timestamp is not None and at is not None:
            raise ExecutionValidationError(
                "supply either timestamp or at, not both",
                details={"timestamp": timestamp.isoformat(), "at": at.isoformat()},
            )
        value = timestamp if timestamp is not None else at
        return self._clock() if value is None else _normalize_timestamp(value, field_name="timestamp")

    def record(
        self,
        identifier: str,
        kind: HeartbeatKind | str = HeartbeatKind.WORKER,
        *,
        timestamp: datetime | None = None,
        at: datetime | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> HeartbeatRecord:
        """Record a heartbeat and return its immutable snapshot."""

        normalized_identifier = str(_validate_text(identifier, field_name="identifier"))
        normalized_kind = _coerce_heartbeat_kind(kind)
        seen = self._resolve_timestamp(timestamp, at)
        record = HeartbeatRecord(
            identifier=normalized_identifier,
            kind=normalized_kind,
            last_seen=seen,
            metadata={} if metadata is None else metadata,
        )
        with self._lock:
            self._records[(normalized_kind, normalized_identifier)] = record
        return record

    record_heartbeat = record

    def record_worker(
        self,
        worker_id: str,
        *,
        timestamp: datetime | None = None,
        at: datetime | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> HeartbeatRecord:
        """Record a worker heartbeat."""

        return self.record(
            worker_id,
            HeartbeatKind.WORKER,
            timestamp=timestamp,
            at=at,
            metadata=metadata,
        )

    def record_run(
        self,
        run_id: str,
        *,
        timestamp: datetime | None = None,
        at: datetime | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> HeartbeatRecord:
        """Record a run heartbeat."""

        return self.record(
            run_id,
            HeartbeatKind.RUN,
            timestamp=timestamp,
            at=at,
            metadata=metadata,
        )

    def get(
        self,
        identifier: str,
        kind: HeartbeatKind | str | None = None,
    ) -> HeartbeatRecord | None:
        """Return the latest matching heartbeat record, if present."""

        normalized_identifier = str(_validate_text(identifier, field_name="identifier"))
        with self._lock:
            if kind is not None:
                normalized_kind = _coerce_heartbeat_kind(kind)
                return self._records.get((normalized_kind, normalized_identifier))
            records = [
                self._records[(candidate_kind, normalized_identifier)]
                for candidate_kind in HeartbeatKind
                if (candidate_kind, normalized_identifier) in self._records
            ]
        if not records:
            return None
        return max(records, key=lambda record: record.last_seen)

    def last_seen(
        self,
        identifier: str,
        kind: HeartbeatKind | str | None = None,
    ) -> datetime | None:
        """Return the latest timestamp for *identifier*, or ``None``."""

        record = self.get(identifier, kind)
        return None if record is None else record.last_seen

    def is_alive(
        self,
        identifier: str,
        ttl: Duration,
        kind: HeartbeatKind | str | None = None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return whether a heartbeat is strictly newer than ``now - ttl``.

        A heartbeat whose age is exactly equal to *ttl* is considered stale.
        """

        ttl_seconds = _coerce_duration_seconds(ttl, field_name="ttl")
        reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
        normalized_identifier = str(_validate_text(identifier, field_name="identifier"))
        with self._lock:
            if kind is None:
                candidates = [
                    self._records[(candidate_kind, normalized_identifier)]
                    for candidate_kind in HeartbeatKind
                    if (candidate_kind, normalized_identifier) in self._records
                ]
            else:
                normalized_kind = _coerce_heartbeat_kind(kind)
                record = self._records.get((normalized_kind, normalized_identifier))
                candidates = [] if record is None else [record]
        if not candidates:
            return False
        latest = max(record.last_seen for record in candidates)
        return (reference - latest).total_seconds() < ttl_seconds

    def list_stale(
        self,
        ttl: Duration,
        kind: HeartbeatKind | str | None = None,
        *,
        now: datetime | None = None,
    ) -> list[HeartbeatRecord]:
        """Return stale heartbeat records ordered from oldest to newest."""

        ttl_seconds = _coerce_duration_seconds(ttl, field_name="ttl")
        reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
        kind_filter = None if kind is None else _coerce_heartbeat_kind(kind)
        with self._lock:
            records = [
                record
                for record in self._records.values()
                if (kind_filter is None or record.kind is kind_filter)
                and (reference - record.last_seen).total_seconds() >= ttl_seconds
            ]
        records.sort(key=lambda record: (record.last_seen, record.kind.value, record.identifier))
        return records

    def prune(
        self,
        ttl: Duration | datetime | None = None,
        *,
        older_than: Duration | datetime | None = None,
        kind: HeartbeatKind | str | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove heartbeats older than a TTL or absolute cutoff.

        *ttl* may be a relative duration or an absolute cutoff datetime.
        *older_than* is an equivalent keyword-only alias. Exactly one of the
        two is required.
        """

        if ttl is not None and older_than is not None:
            raise ExecutionValidationError(
                "supply either ttl or older_than, not both"
            )
        criterion = ttl if ttl is not None else older_than
        if criterion is None:
            raise ExecutionValidationError("prune requires a ttl or older_than cutoff")
        reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
        if isinstance(criterion, datetime):
            cutoff = _normalize_timestamp(criterion, field_name="older_than")
        else:
            age = _coerce_duration_seconds(criterion, field_name="ttl")
            cutoff = reference - timedelta(seconds=age)
        kind_filter = None if kind is None else _coerce_heartbeat_kind(kind)
        removed = 0
        with self._lock:
            for key in list(self._records):
                record = self._records[key]
                if kind_filter is not None and record.kind is not kind_filter:
                    continue
                if record.last_seen <= cutoff:
                    del self._records[key]
                    removed += 1
        return removed

    def remove(
        self,
        identifier: str,
        kind: HeartbeatKind | str | None = None,
    ) -> int:
        """Remove heartbeat records for *identifier* and return the count removed."""

        normalized_identifier = str(_validate_text(identifier, field_name="identifier"))
        kind_filter = None if kind is None else _coerce_heartbeat_kind(kind)
        removed = 0
        with self._lock:
            for key in list(self._records):
                key_kind, key_identifier = key
                if key_identifier != normalized_identifier:
                    continue
                if kind_filter is not None and key_kind is not kind_filter:
                    continue
                del self._records[key]
                removed += 1
        return removed

    def clear(self) -> None:
        """Remove every tracked heartbeat."""

        with self._lock:
            self._records.clear()

    def snapshot(self) -> tuple[HeartbeatRecord, ...]:
        """Return all heartbeat records ordered by kind and identifier."""

        with self._lock:
            records = list(self._records.values())
        records.sort(key=lambda record: (record.kind.value, record.identifier))
        return tuple(records)

    def __len__(self) -> int:
        """Return the number of tracked worker/run heartbeat records."""

        with self._lock:
            return len(self._records)


@dataclass(frozen=True, slots=True)
class TaskLeaseIssue:
    """Normalized task-lease problem returned by a :class:`TaskLeaseView`."""

    task_id: str
    run_id: str | None = None
    worker_id: str | None = None
    node_id: str | None = None
    tenant_id: str | None = None
    expired_at: datetime | None = None
    deadline: datetime | None = None
    heartbeat_at: datetime | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        task_id = str(_validate_text(self.task_id, field_name="task_id"))
        run_id = _validate_text(self.run_id, field_name="run_id", optional=True)
        worker_id = _validate_text(self.worker_id, field_name="worker_id", optional=True)
        node_id = _validate_text(self.node_id, field_name="node_id", optional=True)
        tenant_id = _validate_text(self.tenant_id, field_name="tenant_id", optional=True)
        expired_at = (
            None
            if self.expired_at is None
            else _normalize_timestamp(self.expired_at, field_name="expired_at")
        )
        deadline = (
            None
            if self.deadline is None
            else _normalize_timestamp(self.deadline, field_name="deadline")
        )
        heartbeat_at = (
            None
            if self.heartbeat_at is None
            else _normalize_timestamp(self.heartbeat_at, field_name="heartbeat_at")
        )
        attempt = (
            None
            if self.attempt is None
            else _validate_positive_int(self.attempt, field_name="attempt")
        )
        max_attempts = (
            None
            if self.max_attempts is None
            else _validate_positive_int(self.max_attempts, field_name="max_attempts")
        )
        metadata = _clone_mapping(self.metadata, field_name="metadata")
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "node_id", node_id)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "expired_at", expired_at)
        object.__setattr__(self, "deadline", deadline)
        object.__setattr__(self, "heartbeat_at", heartbeat_at)
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "max_attempts", max_attempts)
        object.__setattr__(self, "metadata", metadata)


LeaseIssue = TaskLeaseIssue


@runtime_checkable
class TaskLeaseView(Protocol):
    """Read-only task-lease source consumed by :class:`RecoveryScanner`."""

    def list_expired_leases(self, now: datetime) -> Iterable[object]:
        """Return tasks whose execution leases have expired at *now*."""

    def list_orphaned_tasks(self, now: datetime) -> Iterable[object]:
        """Return tasks whose owning worker/process is known to be orphaned."""


@dataclass(frozen=True, slots=True)
class _NormalizedLeaseIssue:
    """Internal representation of a flexible lease/orphan item."""

    task_id: str
    run_id: str | None
    worker_id: str | None
    node_id: str | None
    tenant_id: str | None
    expired_at: datetime | None
    deadline: datetime | None
    heartbeat_at: datetime | None
    attempt: int | None
    max_attempts: int | None
    source: str


def _first_item_value(
    item: object,
    names: tuple[str, ...],
    default: Any = None,
) -> Any:
    """Read the first present field/key from a mapping or object."""

    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            return getattr(item, name)
    return default


def _normalize_lease_issue(item: object, *, source: str) -> _NormalizedLeaseIssue:
    """Normalize a mapping or object supplied by a task-lease view."""

    task_id_value = _first_item_value(item, ("task_id",))
    task_id = str(_validate_text(task_id_value, field_name="task_id"))
    run_id = _validate_text(
        _first_item_value(item, ("run_id",)),
        field_name="run_id",
        optional=True,
    )
    worker_id = _validate_text(
        _first_item_value(item, ("worker_id", "worker")),
        field_name="worker_id",
        optional=True,
    )
    node_id = _validate_text(
        _first_item_value(item, ("node_id", "node")),
        field_name="node_id",
        optional=True,
    )
    tenant_id = _validate_text(
        _first_item_value(item, ("tenant_id", "tenant")),
        field_name="tenant_id",
        optional=True,
    )
    expired_raw = _first_item_value(
        item,
        ("expired_at", "lease_expired_at", "lease_expires_at", "expires_at"),
    )
    deadline_raw = _first_item_value(item, ("deadline",))
    heartbeat_raw = _first_item_value(
        item,
        ("heartbeat_at", "last_seen", "last_heartbeat", "heartbeat"),
    )
    expired_at = (
        None
        if expired_raw is None
        else _normalize_timestamp(expired_raw, field_name="expired_at")
    )
    deadline = (
        None
        if deadline_raw is None
        else _normalize_timestamp(deadline_raw, field_name="deadline")
    )
    heartbeat_at = (
        None
        if heartbeat_raw is None
        else _normalize_timestamp(heartbeat_raw, field_name="heartbeat_at")
    )
    attempt_raw = _first_item_value(item, ("attempt", "attempts"))
    max_attempts_raw = _first_item_value(item, ("max_attempts",))
    attempt = None if attempt_raw is None else _validate_positive_int(attempt_raw, field_name="attempt")
    max_attempts = (
        None
        if max_attempts_raw is None
        else _validate_positive_int(max_attempts_raw, field_name="max_attempts")
    )
    return _NormalizedLeaseIssue(
        task_id=task_id,
        run_id=run_id,
        worker_id=worker_id,
        node_id=node_id,
        tenant_id=tenant_id,
        expired_at=expired_at,
        deadline=deadline,
        heartbeat_at=heartbeat_at,
        attempt=attempt,
        max_attempts=max_attempts,
        source=source,
    )


@dataclass(frozen=True, slots=True)
class RecoveryPolicy:
    """Safety and liveness policy used by :class:`RecoveryScanner`."""

    stuck_run_threshold: Duration = DEFAULT_STUCK_RUN_THRESHOLD
    lease_grace: Duration = DEFAULT_LEASE_GRACE
    max_recovery_attempts: int = DEFAULT_MAX_RECOVERY_ATTEMPTS
    deadline_handling: DeadlineHandling | str = DeadlineHandling.MARK_TIMED_OUT
    exclude_paused: bool = True
    exclude_waiting_approval: bool = True
    max_actions_per_scan: int = DEFAULT_MAX_ACTIONS_PER_SCAN
    per_tenant_cap: int = DEFAULT_PER_TENANT_CAP
    stuck_run_action: RecoveryAction | str = RecoveryAction.MARK_FAILED
    compensating_stuck_action: RecoveryAction | str = RecoveryAction.MARK_FAILED
    requeue_orphaned_tasks: bool = True
    resume_stale_runs: bool = True

    def __post_init__(self) -> None:
        threshold = _coerce_duration_seconds(
            self.stuck_run_threshold,
            field_name="stuck_run_threshold",
        )
        lease_grace = _coerce_duration_seconds(
            self.lease_grace,
            field_name="lease_grace",
        )
        max_attempts = _validate_positive_int(
            self.max_recovery_attempts,
            field_name="max_recovery_attempts",
        )
        deadline_handling = _coerce_deadline_handling(self.deadline_handling)
        exclude_paused = _validate_bool(self.exclude_paused, field_name="exclude_paused")
        exclude_waiting = _validate_bool(
            self.exclude_waiting_approval,
            field_name="exclude_waiting_approval",
        )
        max_actions = _validate_positive_int(
            self.max_actions_per_scan,
            field_name="max_actions_per_scan",
        )
        tenant_cap = _validate_positive_int(
            self.per_tenant_cap,
            field_name="per_tenant_cap",
        )
        stuck_action = _coerce_recovery_action(self.stuck_run_action)
        if stuck_action not in {
            RecoveryAction.MARK_FAILED,
            RecoveryAction.MARK_TIMED_OUT,
            RecoveryAction.COMPENSATE,
        }:
            raise ExecutionValidationError(
                "stuck_run_action must be MARK_FAILED, MARK_TIMED_OUT, or COMPENSATE",
                details={"stuck_run_action": stuck_action.value},
            )
        compensating_action = _coerce_recovery_action(self.compensating_stuck_action)
        if compensating_action not in {
            RecoveryAction.MARK_FAILED,
            RecoveryAction.MARK_TIMED_OUT,
        }:
            raise ExecutionValidationError(
                "compensating_stuck_action must be MARK_FAILED or MARK_TIMED_OUT",
                details={"compensating_stuck_action": compensating_action.value},
            )
        requeue_orphans = _validate_bool(
            self.requeue_orphaned_tasks,
            field_name="requeue_orphaned_tasks",
        )
        resume_stale = _validate_bool(self.resume_stale_runs, field_name="resume_stale_runs")
        object.__setattr__(self, "stuck_run_threshold", threshold)
        object.__setattr__(self, "lease_grace", lease_grace)
        object.__setattr__(self, "max_recovery_attempts", max_attempts)
        object.__setattr__(self, "deadline_handling", deadline_handling)
        object.__setattr__(self, "exclude_paused", exclude_paused)
        object.__setattr__(self, "exclude_waiting_approval", exclude_waiting)
        object.__setattr__(self, "max_actions_per_scan", max_actions)
        object.__setattr__(self, "per_tenant_cap", tenant_cap)
        object.__setattr__(self, "stuck_run_action", stuck_action)
        object.__setattr__(self, "compensating_stuck_action", compensating_action)
        object.__setattr__(self, "requeue_orphaned_tasks", requeue_orphans)
        object.__setattr__(self, "resume_stale_runs", resume_stale)


RecoveryPolicies = RecoveryPolicy


_DEFAULT_TARGET_STATES: Final[Mapping[RecoveryAction, RunState | None]] = MappingProxyType(
    {
        RecoveryAction.REQUEUE_TASK: None,
        RecoveryAction.MARK_TIMED_OUT: RunState.TIMED_OUT,
        RecoveryAction.MARK_FAILED: RunState.FAILED,
        RecoveryAction.RESUME_RUN: RunState.RUNNING,
        RecoveryAction.COMPENSATE: RunState.COMPENSATING,
        RecoveryAction.NOOP: None,
    }
)


@dataclass(frozen=True, slots=True)
class RecoveryActionItem:
    """One prioritized, idempotently keyed recovery action."""

    action: RecoveryAction | str
    run_id: str | None
    task_id: str | None = None
    reason: str = "unspecified"
    priority: int = 0
    tenant_id: str | None = None
    target_state: RunState | str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        action = _coerce_recovery_action(self.action)
        run_id = _validate_text(self.run_id, field_name="run_id", optional=True)
        task_id = _validate_text(self.task_id, field_name="task_id", optional=True)
        reason = str(_validate_text(self.reason, field_name="reason", max_length=4096))
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ExecutionValidationError(
                "priority must be an integer",
                details={"field": "priority", "value_type": type(self.priority).__name__},
            )
        tenant_id = _validate_text(self.tenant_id, field_name="tenant_id", optional=True)
        target_raw = self.target_state
        if target_raw is None:
            target = _DEFAULT_TARGET_STATES[action]
        else:
            try:
                target = RunState(target_raw)
            except (TypeError, ValueError) as exc:
                raise ExecutionValidationError(
                    f"invalid target_state {target_raw!r}",
                    details={"field": "target_state", "value": repr(target_raw)},
                ) from exc
        metadata = _clone_mapping(self.metadata, field_name="metadata")
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "target_state", target)
        object.__setattr__(self, "metadata", metadata)

    @property
    def action_type(self) -> RecoveryAction:
        """Return the enum form of :attr:`action`."""

        return RecoveryAction(self.action)

    @property
    def idempotency_key(self) -> str:
        """Return a stable key used to prevent duplicate application."""

        target = "-" if self.target_state is None else RunState(self.target_state).value
        return ":".join(
            (
                RecoveryAction(self.action).value,
                self.run_id or "-",
                self.task_id or "-",
                target,
            )
        )

    @property
    def key(self) -> str:
        """Alias for :attr:`idempotency_key`."""

        return self.idempotency_key

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the action."""

        return {
            "action": RecoveryAction(self.action).value,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "reason": self.reason,
            "priority": self.priority,
            "tenant_id": self.tenant_id,
            "target_state": (
                None
                if self.target_state is None
                else RunState(self.target_state).value
            ),
            "metadata": dict(self.metadata),
            "idempotency_key": self.idempotency_key,
        }


RecoveryPlanAction = RecoveryActionItem
PlannedRecoveryAction = RecoveryActionItem


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """Immutable, ordered plan produced by one recovery scan."""

    actions: tuple[RecoveryActionItem, ...] = ()
    created_at: datetime = field(default_factory=_utc_now)
    truncated: bool = False
    dropped_count: int = 0
    attempts: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        actions = tuple(self.actions)
        for action in actions:
            if not isinstance(action, RecoveryActionItem):
                raise ExecutionValidationError(
                    "plan actions must contain RecoveryActionItem objects",
                    details={"value_type": type(action).__name__},
                )
        created_at = _normalize_timestamp(self.created_at, field_name="created_at")
        truncated = _validate_bool(self.truncated, field_name="truncated")
        dropped_count = _validate_nonnegative_int(
            self.dropped_count,
            field_name="dropped_count",
        )
        if not isinstance(self.attempts, Mapping):
            raise ExecutionValidationError(
                "attempts must be a mapping",
                details={"value_type": type(self.attempts).__name__},
            )
        attempts: dict[str, int] = {}
        for key, value in self.attempts.items():
            normalized_key = str(_validate_text(key, field_name="attempts key"))
            attempts[normalized_key] = _validate_nonnegative_int(
                value,
                field_name="attempt count",
            )
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "truncated", truncated)
        object.__setattr__(self, "dropped_count", dropped_count)
        object.__setattr__(self, "attempts", MappingProxyType(attempts))

    @property
    def generated_at(self) -> datetime:
        """Alias for :attr:`created_at`."""

        return self.created_at

    @property
    def action_count(self) -> int:
        """Return the number of actions in the plan."""

        return len(self.actions)

    @property
    def actionable_actions(self) -> tuple[RecoveryActionItem, ...]:
        """Return actions other than :attr:`RecoveryAction.NOOP`."""

        return tuple(
            action
            for action in self.actions
            if RecoveryAction(action.action) is not RecoveryAction.NOOP
        )

    @property
    def has_actions(self) -> bool:
        """Return whether at least one non-NOOP action is present."""

        return bool(self.actionable_actions)

    def for_run(self, run_id: str) -> tuple[RecoveryActionItem, ...]:
        """Return all plan actions targeting *run_id*."""

        validated = str(_validate_text(run_id, field_name="run_id"))
        return tuple(action for action in self.actions if action.run_id == validated)

    def actions_of(
        self,
        action: RecoveryAction | str,
    ) -> tuple[RecoveryActionItem, ...]:
        """Return plan actions of one action kind."""

        desired = _coerce_recovery_action(action)
        return tuple(
            item for item in self.actions if RecoveryAction(item.action) is desired
        )

    def counts_by_action(self) -> dict[RecoveryAction, int]:
        """Return action counts for every recovery action kind."""

        counts = {action: 0 for action in RecoveryAction}
        for item in self.actions:
            counts[RecoveryAction(item.action)] += 1
        return counts

    def __len__(self) -> int:
        """Return the number of actions in the plan."""

        return len(self.actions)

    def __iter__(self) -> Iterator[RecoveryActionItem]:
        """Iterate over plan actions in execution order."""

        return iter(self.actions)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the plan."""

        return {
            "created_at": self.created_at.isoformat().replace("+00:00", "Z"),
            "actions": [action.to_dict() for action in self.actions],
            "truncated": self.truncated,
            "dropped_count": self.dropped_count,
            "attempts": dict(self.attempts),
        }


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    """Immutable result of attempting one recovery action."""

    action: RecoveryActionItem
    status: RecoveryOutcomeStatus | str
    started_at: datetime
    finished_at: datetime
    skip_reason: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.action, RecoveryActionItem):
            raise ExecutionValidationError("action must be a RecoveryActionItem")
        try:
            status = RecoveryOutcomeStatus(str(self.status).lower())
        except ValueError as exc:
            raise ExecutionValidationError(
                f"invalid outcome status {self.status!r}",
                details={"field": "status", "value": repr(self.status)},
            ) from exc
        started_at = _normalize_timestamp(self.started_at, field_name="started_at")
        finished_at = _normalize_timestamp(self.finished_at, field_name="finished_at")
        if finished_at < started_at:
            raise ExecutionValidationError(
                "finished_at must not be earlier than started_at"
            )
        skip_reason = _validate_text(
            self.skip_reason,
            field_name="skip_reason",
            optional=True,
            max_length=4096,
        )
        error_type = _validate_text(self.error_type, field_name="error_type", optional=True)
        error_message = _validate_text(
            self.error_message,
            field_name="error_message",
            optional=True,
            max_length=4096,
        )
        error_code = _validate_text(self.error_code, field_name="error_code", optional=True)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "skip_reason", skip_reason)
        object.__setattr__(self, "error_type", error_type)
        object.__setattr__(self, "error_message", error_message)
        object.__setattr__(self, "error_code", error_code)

    @property
    def applied(self) -> bool:
        """Return whether the action was successfully applied."""

        return RecoveryOutcomeStatus(self.status) is RecoveryOutcomeStatus.APPLIED

    @property
    def action_key(self) -> str:
        """Return the action's idempotency key."""

        return self.action.idempotency_key

    @property
    def succeeded(self) -> bool:
        """Return whether the action applied or was validated by dry-run."""

        return RecoveryOutcomeStatus(self.status) in {
            RecoveryOutcomeStatus.APPLIED,
            RecoveryOutcomeStatus.DRY_RUN,
        }

    @property
    def message(self) -> str | None:
        """Return the error message or skip reason, if present."""

        return self.error_message or self.skip_reason

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the outcome."""

        return {
            "action": self.action.to_dict(),
            "status": RecoveryOutcomeStatus(self.status).value,
            "started_at": self.started_at.isoformat().replace("+00:00", "Z"),
            "finished_at": self.finished_at.isoformat().replace("+00:00", "Z"),
            "skip_reason": self.skip_reason,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "error_code": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class RecoveryExecutionReport:
    """Aggregate report for one :meth:`RecoveryExecutor.execute` call."""

    plan: RecoveryPlan
    outcomes: tuple[RecoveryOutcome, ...]
    dry_run: bool = False
    started_at: datetime = field(default_factory=_utc_now)
    finished_at: datetime = field(default_factory=_utc_now)
    stopped_early: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.plan, RecoveryPlan):
            raise ExecutionValidationError("plan must be a RecoveryPlan")
        outcomes = tuple(self.outcomes)
        for outcome in outcomes:
            if not isinstance(outcome, RecoveryOutcome):
                raise ExecutionValidationError(
                    "outcomes must contain RecoveryOutcome objects"
                )
        dry_run = _validate_bool(self.dry_run, field_name="dry_run")
        started_at = _normalize_timestamp(self.started_at, field_name="started_at")
        finished_at = _normalize_timestamp(self.finished_at, field_name="finished_at")
        if finished_at < started_at:
            raise ExecutionValidationError(
                "finished_at must not be earlier than started_at"
            )
        stopped_early = _validate_bool(self.stopped_early, field_name="stopped_early")
        object.__setattr__(self, "outcomes", outcomes)
        object.__setattr__(self, "dry_run", dry_run)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "stopped_early", stopped_early)

    @property
    def total_count(self) -> int:
        """Return the number of action outcomes."""

        return len(self.outcomes)

    @property
    def applied_count(self) -> int:
        """Return the number of successfully applied actions."""

        return sum(
            RecoveryOutcomeStatus(outcome.status) is RecoveryOutcomeStatus.APPLIED
            for outcome in self.outcomes
        )

    @property
    def failed_count(self) -> int:
        """Return the number of failed actions."""

        return sum(
            RecoveryOutcomeStatus(outcome.status) is RecoveryOutcomeStatus.FAILED
            for outcome in self.outcomes
        )

    @property
    def skipped_count(self) -> int:
        """Return the number of skipped actions."""

        return sum(
            RecoveryOutcomeStatus(outcome.status) is RecoveryOutcomeStatus.SKIPPED
            for outcome in self.outcomes
        )

    @property
    def dry_run_count(self) -> int:
        """Return the number of actions that would have been applied."""

        return sum(
            RecoveryOutcomeStatus(outcome.status) is RecoveryOutcomeStatus.DRY_RUN
            for outcome in self.outcomes
        )

    @property
    def duplicate_count(self) -> int:
        """Return the number of actions skipped as already applied."""

        return sum(
            RecoveryOutcomeStatus(outcome.status) is RecoveryOutcomeStatus.SKIPPED
            and outcome.skip_reason == "already_applied"
            for outcome in self.outcomes
        )

    @property
    def partial_failure(self) -> bool:
        """Return whether at least one action failed."""

        return self.failed_count > 0

    @property
    def all_applied(self) -> bool:
        """Return whether every plan action was applied in this execution."""

        return self.applied_count == self.total_count

    @property
    def all_succeeded(self) -> bool:
        """Return whether no action failed or was skipped."""

        return self.failed_count == 0 and self.skipped_count == 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the execution report."""

        return {
            "dry_run": self.dry_run,
            "started_at": self.started_at.isoformat().replace("+00:00", "Z"),
            "finished_at": self.finished_at.isoformat().replace("+00:00", "Z"),
            "stopped_early": self.stopped_early,
            "total_count": self.total_count,
            "applied_count": self.applied_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "dry_run_count": self.dry_run_count,
            "duplicate_count": self.duplicate_count,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "plan": self.plan.to_dict(),
        }


RequeueCallback: TypeAlias = Callable[..., Any]
TransitionCallback: TypeAlias = Callable[..., Any]


def _invoke_requeue_callback(
    callback: RequeueCallback,
    action: RecoveryActionItem,
) -> Any:
    """Invoke a requeue callback using the most specific supported arity."""

    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(action)
    parameters = list(signature.parameters.values())
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in parameters
    )
    count = len(positional)
    if count == 0:
        return callback(action) if has_varargs else callback()
    if count == 1:
        return callback(action)
    if count == 2:
        return callback(action.run_id, action.task_id)
    if count == 3:
        return callback(action.run_id, action.task_id, action.reason)
    return callback(
        action.run_id,
        action.task_id,
        action.reason,
        dict(action.metadata),
    )


def _invoke_transition_callback(
    callback: TransitionCallback,
    action: RecoveryActionItem,
) -> Any:
    """Invoke a state-transition callback using the supported arity."""

    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(action)
    parameters = list(signature.parameters.values())
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in parameters
    )
    count = len(positional)
    if count == 0:
        return callback(action) if has_varargs else callback()
    if count == 1:
        return callback(action)
    if count == 2:
        return callback(action.run_id, action.target_state)
    if count == 3:
        return callback(action.run_id, action.target_state, action.reason)
    return callback(
        action.run_id,
        action.target_state,
        action.reason,
        dict(action.metadata),
    )


class RecoveryExecutor:
    """Apply a recovery plan through callbacks with TTL-backed idempotency."""

    def __init__(
        self,
        requeue: RequeueCallback | None = None,
        transition: TransitionCallback | None = None,
        *,
        clock: ClockLike | None = None,
        applied_ttl: Duration = DEFAULT_APPLIED_TTL,
        idempotency_ttl: Duration | None = None,
        dry_run: bool = False,
        stop_on_error: bool = False,
    ) -> None:
        self._requeue = requeue
        self._transition = transition
        if requeue is not None and not callable(requeue):
            raise ExecutionValidationError("requeue must be callable or None")
        if transition is not None and not callable(transition):
            raise ExecutionValidationError("transition must be callable or None")
        self._clock = _resolve_clock(clock)
        ttl_raw = applied_ttl if idempotency_ttl is None else idempotency_ttl
        self._applied_ttl = _coerce_duration_seconds(
            ttl_raw,
            field_name="applied_ttl",
            exclusive=True,
        )
        self._dry_run = _validate_bool(dry_run, field_name="dry_run")
        self._stop_on_error = _validate_bool(stop_on_error, field_name="stop_on_error")
        self._lock = threading.RLock()
        self._applied: dict[str, datetime] = {}

    @property
    def applied_ttl(self) -> float:
        """Return the idempotency-key TTL in seconds."""

        return self._applied_ttl

    def _purge_expired_unlocked(self, now: datetime) -> int:
        """Remove expired applied keys while holding the idempotency lock."""

        expired = [
            key for key, expires_at in self._applied.items() if expires_at <= now
        ]
        for key in expired:
            del self._applied[key]
        return len(expired)

    def purge_expired(self, now: datetime | None = None) -> int:
        """Purge expired idempotency keys and return the number removed."""

        reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
        with self._lock:
            return self._purge_expired_unlocked(reference)

    @property
    def applied_key_count(self) -> int:
        """Return the number of unexpired applied action keys."""

        with self._lock:
            self._purge_expired_unlocked(self._clock())
            return len(self._applied)

    def reset_idempotency(self) -> None:
        """Clear all applied action keys."""

        with self._lock:
            self._applied.clear()

    def _is_applied(self, key: str, now: datetime) -> bool:
        """Return whether *key* was applied within its TTL."""

        with self._lock:
            self._purge_expired_unlocked(now)
            return key in self._applied

    def _claim(self, key: str, expires_at: datetime, now: datetime) -> bool:
        """Atomically claim an action key before invoking a callback."""

        with self._lock:
            self._purge_expired_unlocked(now)
            if key in self._applied:
                return False
            self._applied[key] = expires_at
            return True

    def _rollback(self, key: str, expires_at: datetime) -> None:
        """Release a reserved key after callback failure."""

        with self._lock:
            if self._applied.get(key) == expires_at:
                del self._applied[key]

    def _perform_callback(
        self,
        action: RecoveryActionItem,
        *,
        requeue: RequeueCallback | None,
        transition: TransitionCallback | None,
    ) -> None:
        """Validate and invoke the callback required by *action*."""

        kind = RecoveryAction(action.action)
        if kind is RecoveryAction.REQUEUE_TASK:
            if requeue is None:
                raise MissingRecoveryCallbackError(kind.value, "requeue")
            if action.task_id is None:
                raise ExecutionValidationError(
                    "REQUEUE_TASK requires task_id",
                    details={"action_key": action.idempotency_key},
                )
            _invoke_requeue_callback(requeue, action)
            return
        if transition is None:
            raise MissingRecoveryCallbackError(kind.value, "transition")
        if action.run_id is None:
            raise ExecutionValidationError(
                f"{kind.value} requires run_id",
                details={"action_key": action.idempotency_key},
            )
        if action.target_state is None:
            raise ExecutionValidationError(
                f"{kind.value} requires target_state",
                details={"action_key": action.idempotency_key},
            )
        _invoke_transition_callback(transition, action)

    def execute(
        self,
        plan: RecoveryPlan,
        dry_run: bool | None = None,
        *,
        requeue: RequeueCallback | None = None,
        transition: TransitionCallback | None = None,
        stop_on_error: bool | None = None,
        now: datetime | None = None,
    ) -> RecoveryExecutionReport:
        """Apply *plan* and return per-action outcomes and aggregate counts.

        Dry-run execution validates actions without invoking callbacks or
        writing idempotency keys. A callback exception produces a ``FAILED``
        outcome and, unless ``stop_on_error`` is set, processing continues.
        """

        if not isinstance(plan, RecoveryPlan):
            raise ExecutionValidationError(
                "plan must be a RecoveryPlan",
                details={"value_type": type(plan).__name__},
            )
        effective_dry_run = self._dry_run if dry_run is None else _validate_bool(
            dry_run,
            field_name="dry_run",
        )
        effective_stop = self._stop_on_error if stop_on_error is None else _validate_bool(
            stop_on_error,
            field_name="stop_on_error",
        )
        requeue_callback = self._requeue if requeue is None else requeue
        transition_callback = self._transition if transition is None else transition
        if requeue_callback is not None and not callable(requeue_callback):
            raise ExecutionValidationError("requeue must be callable or None")
        if transition_callback is not None and not callable(transition_callback):
            raise ExecutionValidationError("transition must be callable or None")
        fixed_now = None if now is None else _normalize_timestamp(now, field_name="now")
        started_at = self._clock() if fixed_now is None else fixed_now
        outcomes: list[RecoveryOutcome] = []
        stopped_early = False

        def read_now() -> datetime:
            """Read a normalized timestamp for outcome recording."""

            return self._clock() if fixed_now is None else fixed_now

        for action in plan.actions:
            action_started = read_now()
            kind = RecoveryAction(action.action)
            if stopped_early:
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.SKIPPED,
                        started_at=action_started,
                        finished_at=read_now(),
                        skip_reason="stopped_after_failure",
                    )
                )
                continue
            if kind is RecoveryAction.NOOP:
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.SKIPPED,
                        started_at=action_started,
                        finished_at=read_now(),
                        skip_reason="noop",
                    )
                )
                continue
            key = action.idempotency_key
            if effective_dry_run:
                if self._is_applied(key, action_started):
                    outcomes.append(
                        RecoveryOutcome(
                            action=action,
                            status=RecoveryOutcomeStatus.SKIPPED,
                            started_at=action_started,
                            finished_at=read_now(),
                            skip_reason="already_applied",
                        )
                    )
                    continue
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.DRY_RUN,
                        started_at=action_started,
                        finished_at=read_now(),
                    )
                )
                continue
            expires_at = action_started + timedelta(seconds=self._applied_ttl)
            if not self._claim(key, expires_at, action_started):
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.SKIPPED,
                        started_at=action_started,
                        finished_at=read_now(),
                        skip_reason="already_applied",
                    )
                )
                continue
            try:
                self._perform_callback(
                    action,
                    requeue=requeue_callback,
                    transition=transition_callback,
                )
            except Exception as exc:
                self._rollback(key, expires_at)
                error_code, error_message = describe_error(exc)
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.FAILED,
                        started_at=action_started,
                        finished_at=read_now(),
                        error_type=type(exc).__name__,
                        error_message=error_message,
                        error_code=error_code,
                    )
                )
                if effective_stop:
                    stopped_early = True
            else:
                outcomes.append(
                    RecoveryOutcome(
                        action=action,
                        status=RecoveryOutcomeStatus.APPLIED,
                        started_at=action_started,
                        finished_at=read_now(),
                    )
                )

        finished_at = read_now()
        return RecoveryExecutionReport(
            plan=plan,
            outcomes=tuple(outcomes),
            dry_run=effective_dry_run,
            started_at=started_at,
            finished_at=finished_at,
            stopped_early=stopped_early,
        )


class RecoveryScanner:
    """Inspect run state, task leases, and heartbeats to build recovery plans."""

    def __init__(
        self,
        registry: RunRegistry,
        lease_view: TaskLeaseView,
        policy: RecoveryPolicy | None = None,
        *,
        policies: RecoveryPolicy | None = None,
        heartbeats: HeartbeatTracker | None = None,
        clock: ClockLike | None = None,
    ) -> None:
        if not isinstance(registry, RunRegistry):
            raise ExecutionValidationError("registry must be a RunRegistry")
        if not callable(getattr(lease_view, "list_expired_leases", None)) or not callable(
            getattr(lease_view, "list_orphaned_tasks", None)
        ):
            raise ExecutionValidationError(
                "lease_view must implement list_expired_leases(now) and list_orphaned_tasks(now)"
            )
        if policy is not None and policies is not None:
            raise ExecutionValidationError("supply either policy or policies, not both")
        selected_policy = policy if policy is not None else policies
        if selected_policy is None:
            selected_policy = RecoveryPolicy()
        if not isinstance(selected_policy, RecoveryPolicy):
            raise ExecutionValidationError("policy must be a RecoveryPolicy")
        if heartbeats is not None and not isinstance(heartbeats, HeartbeatTracker):
            raise ExecutionValidationError("heartbeats must be a HeartbeatTracker or None")
        self._registry = registry
        self._lease_view = lease_view
        self._policy = selected_policy
        self._heartbeats = heartbeats
        self._clock = (
            (lambda: registry.now()) if clock is None else _resolve_clock(clock)
        )
        self._lock = threading.RLock()
        self._attempts: dict[str, int] = {}

    @property
    def policy(self) -> RecoveryPolicy:
        """Return the scanner's recovery policy."""

        return self._policy

    @property
    def attempts(self) -> dict[str, int]:
        """Return a snapshot of tracked recovery-attempt counts."""

        with self._lock:
            return dict(self._attempts)

    def recovery_attempts(self, run_id: str) -> int:
        """Return the tracked recovery-attempt count for *run_id*."""

        validated = str(_validate_text(run_id, field_name="run_id"))
        with self._lock:
            return self._attempts.get(validated, 0)

    def reset_attempts(self, run_id: str | None = None) -> None:
        """Reset one run's attempt count, or every run when omitted."""

        with self._lock:
            if run_id is None:
                self._attempts.clear()
            else:
                validated = str(_validate_text(run_id, field_name="run_id"))
                self._attempts.pop(validated, None)

    def _issue_list(self, method_name: str, now: datetime) -> list[_NormalizedLeaseIssue]:
        """Call one lease-view method and normalize every returned item."""

        method = getattr(self._lease_view, method_name)
        raw_items = method(now)
        if raw_items is None:
            return []
        source = "expired" if method_name == "list_expired_leases" else "orphan"
        return [
            _normalize_lease_issue(item, source=source)
            for item in raw_items
        ]

    def _live_lease_run_ids(self, now: datetime) -> set[str] | None:
        """Return live-lease run IDs when the optional view method exists."""

        live_method = getattr(self._lease_view, "list_live_leases", None)
        if not callable(live_method):
            return None
        raw_items = live_method(now)
        if raw_items is None:
            return set()
        result: set[str] = set()
        for item in raw_items:
            run_id = _validate_text(
                _first_item_value(item, ("run_id",)),
                field_name="run_id",
                optional=True,
            )
            if run_id is not None:
                result.add(run_id)
        return result

    def _action_target(self, action: RecoveryAction) -> RunState | None:
        """Return the canonical target state for a recovery action."""

        if action is RecoveryAction.MARK_TIMED_OUT:
            return RunState.TIMED_OUT
        if action is RecoveryAction.MARK_FAILED:
            return RunState.FAILED
        if action is RecoveryAction.RESUME_RUN:
            return RunState.RUNNING
        if action is RecoveryAction.COMPENSATE:
            return RunState.COMPENSATING
        return None

    def _is_grace_active(self, issue: _NormalizedLeaseIssue, now: datetime) -> bool:
        """Return whether an expired lease is still inside its grace period."""

        if issue.expired_at is None:
            return False
        grace_deadline = issue.expired_at + timedelta(seconds=self._policy.lease_grace)
        return now < grace_deadline

    def _run_is_stuck(
        self,
        run: RunRecord,
        now: datetime,
        *,
        run_issued_expiry: Mapping[str, datetime | None],
        live_run_ids: set[str] | None,
    ) -> bool:
        """Return whether a RUNNING/COMPENSATING run is stale with no live work."""

        updated_at = run.updated_at or run.created_at
        age = (now - updated_at).total_seconds()
        if age < self._policy.stuck_run_threshold:
            return False
        expired_at = run_issued_expiry.get(run.run_id)
        if expired_at is not None:
            grace_deadline = expired_at + timedelta(seconds=self._policy.lease_grace)
            if now < grace_deadline:
                return False
        if live_run_ids is not None and run.run_id in live_run_ids:
            return False
        if self._heartbeats is not None:
            if self._heartbeats.is_alive(
                run.run_id,
                self._policy.stuck_run_threshold,
                HeartbeatKind.RUN,
                now=now,
            ):
                return False
        return True

    def scan(self, *, now: datetime | None = None) -> RecoveryPlan:
        """Run one deterministic recovery scan and return its bounded plan."""

        with self._lock:
            reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
            expired_issues = self._issue_list("list_expired_leases", reference)
            orphan_issues = self._issue_list("list_orphaned_tasks", reference)
            live_run_ids = self._live_lease_run_ids(reference)
            runs = self._registry.all()
            run_map = {run.run_id: run for run in runs}

            excluded_states: set[RunState] = set()
            if self._policy.exclude_paused:
                excluded_states.add(RunState.PAUSED)
            if self._policy.exclude_waiting_approval:
                excluded_states.add(RunState.WAITING_APPROVAL)

            candidates: list[RecoveryActionItem] = []
            handled_runs: set[str] = set()
            runs_with_task_actions: set[str] = set()

            for run in runs:
                if run.is_terminal or run.state in excluded_states:
                    continue
                if run.deadline is None or reference < run.deadline:
                    continue
                handling = DeadlineHandling(self._policy.deadline_handling)
                if handling is DeadlineHandling.IGNORE:
                    continue
                if run.state is RunState.RETRYING:
                    action = RecoveryAction.MARK_TIMED_OUT
                    reason = "retry_deadline_exceeded"
                elif handling is DeadlineHandling.MARK_TIMED_OUT:
                    action = RecoveryAction.MARK_TIMED_OUT
                    reason = "run_deadline_exceeded"
                elif handling is DeadlineHandling.MARK_FAILED:
                    action = RecoveryAction.MARK_FAILED
                    reason = "run_deadline_exceeded"
                else:
                    action = RecoveryAction.COMPENSATE
                    reason = "run_deadline_exceeded"
                candidates.append(
                    RecoveryActionItem(
                        action=action,
                        run_id=run.run_id,
                        reason=reason,
                        priority=100,
                        tenant_id=run.tenant_id,
                        target_state=self._action_target(action),
                        metadata={"deadline": run.deadline.isoformat()},
                    )
                )
                handled_runs.add(run.run_id)

            task_slots: dict[tuple[str | None, str], RecoveryActionItem] = {}

            def add_task_candidate(item: RecoveryActionItem, *, actionable: bool) -> None:
                """Keep the strongest candidate for one task slot."""

                slot = (item.run_id, item.task_id or "")
                existing = task_slots.get(slot)
                if existing is None or item.priority > existing.priority:
                    task_slots[slot] = item
                if actionable and item.run_id is not None:
                    runs_with_task_actions.add(item.run_id)

            for issue in (*expired_issues, *orphan_issues):
                run = None if issue.run_id is None else run_map.get(issue.run_id)
                if issue.run_id is not None and issue.run_id in handled_runs:
                    continue
                if run is not None and run.is_terminal:
                    add_task_candidate(
                        RecoveryActionItem(
                            action=RecoveryAction.NOOP,
                            run_id=issue.run_id,
                            task_id=issue.task_id,
                            reason="task_for_terminal_run",
                            priority=-100,
                            tenant_id=issue.tenant_id or run.tenant_id,
                        ),
                        actionable=False,
                    )
                    continue
                if run is not None and run.state in excluded_states:
                    continue
                if issue.source == "expired" and self._is_grace_active(issue, reference):
                    add_task_candidate(
                        RecoveryActionItem(
                            action=RecoveryAction.NOOP,
                            run_id=issue.run_id,
                            task_id=issue.task_id,
                            reason="lease_grace_active",
                            priority=-50,
                            tenant_id=issue.tenant_id or (None if run is None else run.tenant_id),
                        ),
                        actionable=False,
                    )
                    continue
                if issue.deadline is not None and reference >= issue.deadline and issue.run_id is not None:
                    add_task_candidate(
                        RecoveryActionItem(
                            action=RecoveryAction.MARK_TIMED_OUT,
                            run_id=issue.run_id,
                            task_id=issue.task_id,
                            reason="task_deadline_exceeded",
                            priority=95,
                            tenant_id=issue.tenant_id or (None if run is None else run.tenant_id),
                            target_state=RunState.TIMED_OUT,
                        ),
                        actionable=True,
                    )
                    handled_runs.add(issue.run_id)
                    continue
                if issue.source == "orphan" and not self._policy.requeue_orphaned_tasks:
                    add_task_candidate(
                        RecoveryActionItem(
                            action=RecoveryAction.NOOP,
                            run_id=issue.run_id,
                            task_id=issue.task_id,
                            reason="orphan_requeue_disabled",
                            priority=-40,
                            tenant_id=issue.tenant_id or (None if run is None else run.tenant_id),
                        ),
                        actionable=False,
                    )
                    continue
                exhausted = (
                    issue.attempt is not None
                    and issue.max_attempts is not None
                    and issue.attempt >= issue.max_attempts
                )
                tenant_id = issue.tenant_id or (None if run is None else run.tenant_id)
                if exhausted:
                    action = RecoveryAction.MARK_FAILED
                    reason = (
                        "lease_attempts_exhausted"
                        if issue.source == "expired"
                        else "orphan_attempts_exhausted"
                    )
                    priority = 95 if issue.source == "expired" else 90
                    target = RunState.FAILED
                else:
                    action = RecoveryAction.REQUEUE_TASK
                    reason = "expired_lease" if issue.source == "expired" else "orphaned_task"
                    priority = 80 if issue.source == "expired" else 70
                    target = None
                add_task_candidate(
                    RecoveryActionItem(
                        action=action,
                        run_id=issue.run_id,
                        task_id=issue.task_id,
                        reason=reason,
                        priority=priority,
                        tenant_id=tenant_id,
                        target_state=target,
                        metadata={
                            "worker_id": issue.worker_id,
                            "node_id": issue.node_id,
                            "source": issue.source,
                        },
                    ),
                    actionable=True,
                )

            candidates.extend(task_slots.values())

            run_issued_expiry: dict[str, datetime | None] = {}
            for issue in expired_issues:
                if issue.run_id is None:
                    continue
                existing = run_issued_expiry.get(issue.run_id)
                if issue.expired_at is not None and (
                    existing is None or issue.expired_at > existing
                ):
                    run_issued_expiry[issue.run_id] = issue.expired_at
                else:
                    run_issued_expiry.setdefault(issue.run_id, issue.expired_at)

            for run in runs:
                if (
                    run.is_terminal
                    or run.run_id in handled_runs
                    or run.state in excluded_states
                    or run.run_id in runs_with_task_actions
                ):
                    continue
                updated_at = run.updated_at or run.created_at
                stale = (
                    reference - updated_at
                ).total_seconds() >= self._policy.stuck_run_threshold
                if not stale:
                    continue
                if run.state is RunState.RUNNING:
                    if self._run_is_stuck(
                        run,
                        reference,
                        run_issued_expiry=run_issued_expiry,
                        live_run_ids=live_run_ids,
                    ):
                        action = RecoveryAction(self._policy.stuck_run_action)
                        candidates.append(
                            RecoveryActionItem(
                                action=action,
                                run_id=run.run_id,
                                reason="running_run_stuck",
                                priority=85,
                                tenant_id=run.tenant_id,
                                target_state=self._action_target(action),
                            )
                        )
                    continue
                if run.state is RunState.COMPENSATING:
                    if self._run_is_stuck(
                        run,
                        reference,
                        run_issued_expiry=run_issued_expiry,
                        live_run_ids=live_run_ids,
                    ):
                        action = RecoveryAction(self._policy.compensating_stuck_action)
                        candidates.append(
                            RecoveryActionItem(
                                action=action,
                                run_id=run.run_id,
                                reason="compensating_run_stuck",
                                priority=90,
                                tenant_id=run.tenant_id,
                                target_state=self._action_target(action),
                            )
                        )
                    continue
                if not self._policy.resume_stale_runs:
                    continue
                if run.state in {
                    RunState.PENDING,
                    RunState.QUEUED,
                    RunState.RETRYING,
                    RunState.PAUSED,
                    RunState.WAITING_APPROVAL,
                }:
                    if run.state is RunState.PENDING:
                        target = RunState.QUEUED
                        reason = "stale_pending_run"
                    else:
                        target = RunState.RUNNING
                        reason = f"stale_{run.state.value}_run"
                    candidates.append(
                        RecoveryActionItem(
                            action=RecoveryAction.RESUME_RUN,
                            run_id=run.run_id,
                            reason=reason,
                            priority=60,
                            tenant_id=run.tenant_id,
                            target_state=target,
                        )
                    )

            deduplicated: dict[str, RecoveryActionItem] = {}
            for candidate in candidates:
                key = candidate.idempotency_key
                existing = deduplicated.get(key)
                if existing is None or candidate.priority > existing.priority:
                    deduplicated[key] = candidate
            prepared = list(deduplicated.values())

            actionable_by_run: dict[str, list[RecoveryActionItem]] = {}
            for candidate in prepared:
                if (
                    RecoveryAction(candidate.action) is not RecoveryAction.NOOP
                    and candidate.run_id is not None
                ):
                    actionable_by_run.setdefault(candidate.run_id, []).append(candidate)
            for run_id, actions in actionable_by_run.items():
                if self._attempts.get(run_id, 0) < self._policy.max_recovery_attempts:
                    continue
                tenant_id = actions[0].tenant_id
                first_task = actions[0].task_id if len(actions) == 1 else None
                prepared = [
                    candidate
                    for candidate in prepared
                    if candidate.run_id != run_id
                    or RecoveryAction(candidate.action) is RecoveryAction.NOOP
                ]
                prepared.append(
                    RecoveryActionItem(
                        action=RecoveryAction.MARK_FAILED,
                        run_id=run_id,
                        task_id=first_task,
                        reason="max_recovery_attempts_exceeded",
                        priority=120,
                        tenant_id=tenant_id,
                        target_state=RunState.FAILED,
                        metadata={"max_recovery_attempts": self._policy.max_recovery_attempts},
                    )
                )

            prepared.sort(
                key=lambda item: (
                    -item.priority,
                    RecoveryAction(item.action).value,
                    item.run_id or "",
                    item.task_id or "",
                )
            )
            selected: list[RecoveryActionItem] = []
            tenant_counts: dict[str | None, int] = {}
            dropped = 0
            for candidate in prepared:
                if len(selected) >= self._policy.max_actions_per_scan:
                    dropped += 1
                    continue
                action = RecoveryAction(candidate.action)
                if action is not RecoveryAction.NOOP:
                    tenant_key = candidate.tenant_id
                    if tenant_counts.get(tenant_key, 0) >= self._policy.per_tenant_cap:
                        dropped += 1
                        continue
                    tenant_counts[tenant_key] = tenant_counts.get(tenant_key, 0) + 1
                selected.append(candidate)

            touched_run_ids: set[str] = set()
            for candidate in selected:
                if RecoveryAction(candidate.action) is RecoveryAction.NOOP:
                    continue
                attempt_key = candidate.run_id or f"task:{candidate.task_id or '-'}"
                touched_run_ids.add(attempt_key)
            for attempt_key in touched_run_ids:
                self._attempts[attempt_key] = self._attempts.get(attempt_key, 0) + 1

            return RecoveryPlan(
                actions=tuple(selected),
                created_at=reference,
                truncated=dropped > 0,
                dropped_count=dropped,
                attempts=self._attempts,
            )

    plan = scan
    build_plan = scan


__all__ = [
    "DEFAULT_APPLIED_TTL",
    "DEFAULT_LEASE_GRACE",
    "DEFAULT_MAX_ACTIONS_PER_SCAN",
    "DEFAULT_MAX_RECOVERY_ATTEMPTS",
    "DEFAULT_PER_TENANT_CAP",
    "DEFAULT_STUCK_RUN_THRESHOLD",
    "DeadlineHandling",
    "DeadlinePolicy",
    "HeartbeatKind",
    "HeartbeatRecord",
    "HeartbeatTracker",
    "LeaseIssue",
    "MissingRecoveryCallbackError",
    "PlannedRecoveryAction",
    "RecoveryAction",
    "RecoveryActionItem",
    "RecoveryActionKind",
    "RecoveryActionType",
    "RecoveryError",
    "RecoveryExecutionReport",
    "RecoveryExecutor",
    "RecoveryOutcome",
    "RecoveryOutcomeStatus",
    "RecoveryPlan",
    "RecoveryPlanAction",
    "RecoveryPolicies",
    "RecoveryPolicy",
    "RecoveryScanner",
    "RequeueCallback",
    "TaskLeaseIssue",
    "TaskLeaseView",
    "TransitionCallback",
]

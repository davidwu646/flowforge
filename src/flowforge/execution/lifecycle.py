"""Thread-safe workflow run lifecycle models and in-memory registry.

The module provides explicit run and node state machines, optimistic
concurrency on :class:`RunRecord`, and a listener-aware :class:`RunRegistry`.
All time-dependent operation accepts an injectable clock so callers can test
lifecycle behavior deterministically without sleeping.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Generic, TypeAlias, TypeVar

from .errors import ExecutionError, ExecutionValidationError
from .results import ClockLike

Duration: TypeAlias = float | int | timedelta

DEFAULT_PAGE_LIMIT: Final[int] = 100
MAX_PAGE_LIMIT: Final[int] = 1000
MAX_IDENTIFIER_LENGTH: Final[int] = 255


class InvalidTransitionError(ExecutionError):
    """Raised when a state machine guard rejects a transition."""

    code = "INVALID_STATE_TRANSITION"

    def __init__(
        self,
        from_state: object,
        to_state: object,
        allowed: Iterable[object],
    ) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.from_ = from_state
        self.to = to_state
        self.allowed = frozenset(allowed)
        allowed_values = sorted(_state_value(item) for item in self.allowed)
        from_value = _state_value(from_state)
        to_value = _state_value(to_state)
        suffix = ", ".join(allowed_values) if allowed_values else "none"
        super().__init__(
            f"Invalid transition from {from_value!r} to {to_value!r}; "
            f"allowed: {suffix}",
            details={
                "from": from_value,
                "to": to_value,
                "allowed": allowed_values,
            },
        )


class VersionConflictError(ExecutionError):
    """Raised when a run mutation carries a stale optimistic version."""

    code = "RUN_VERSION_CONFLICT"

    def __init__(self, run_id: str, *, expected_version: int, actual_version: int) -> None:
        self.run_id = run_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Run {run_id!r} version conflict: expected {expected_version}, "
            f"actual {actual_version}",
            details={
                "run_id": run_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


OptimisticConcurrencyError = VersionConflictError


class RunExistsError(ExecutionError):
    """Raised when creating a run whose ID is already registered."""

    code = "RUN_ALREADY_EXISTS"

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(
            f"Run {run_id!r} already exists",
            details={"run_id": run_id},
        )


class RunNotFoundError(ExecutionError):
    """Raised when a registry operation targets an unknown run."""

    code = "RUN_NOT_FOUND"

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(
            f"Run {run_id!r} was not found",
            details={"run_id": run_id},
        )


class RunState(StrEnum):
    """Lifecycle state of a distributed workflow run."""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_APPROVAL = "waiting_approval"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    COMPENSATING = "compensating"
    COMPENSATED = "compensated"

    @property
    def is_terminal(self) -> bool:
        """Return whether this state has no outgoing transitions."""

        return self in RUN_TERMINAL_STATES

    @property
    def allowed_transitions(self) -> frozenset[RunState]:
        """Return the explicit set of states reachable from this state."""

        return RUN_TRANSITIONS[self]


class NodeState(StrEnum):
    """Lifecycle state of one node within a workflow run."""

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    RETRYING = "retrying"

    @property
    def is_terminal(self) -> bool:
        """Return whether this state has no outgoing transitions."""

        return self in NODE_TERMINAL_STATES

    @property
    def allowed_transitions(self) -> frozenset[NodeState]:
        """Return the explicit set of states reachable from this state."""

        return NODE_TRANSITIONS[self]


RUN_TRANSITIONS: Final[Mapping[RunState, frozenset[RunState]]] = MappingProxyType(
    {
        RunState.PENDING: frozenset(
            {RunState.QUEUED, RunState.CANCELLED, RunState.FAILED}
        ),
        RunState.QUEUED: frozenset(
            {RunState.RUNNING, RunState.PAUSED, RunState.CANCELLED, RunState.FAILED}
        ),
        RunState.RUNNING: frozenset(
            {
                RunState.PAUSED,
                RunState.WAITING_APPROVAL,
                RunState.RETRYING,
                RunState.SUCCEEDED,
                RunState.FAILED,
                RunState.CANCELLED,
                RunState.TIMED_OUT,
                RunState.COMPENSATING,
            }
        ),
        RunState.PAUSED: frozenset(
            {RunState.RUNNING, RunState.CANCELLED, RunState.FAILED}
        ),
        RunState.WAITING_APPROVAL: frozenset(
            {
                RunState.RUNNING,
                RunState.PAUSED,
                RunState.FAILED,
                RunState.CANCELLED,
                RunState.TIMED_OUT,
            }
        ),
        RunState.RETRYING: frozenset(
            {RunState.RUNNING, RunState.FAILED, RunState.CANCELLED, RunState.TIMED_OUT}
        ),
        RunState.SUCCEEDED: frozenset(),
        RunState.FAILED: frozenset(),
        RunState.CANCELLED: frozenset(),
        RunState.TIMED_OUT: frozenset(),
        RunState.COMPENSATING: frozenset(
            {RunState.COMPENSATED, RunState.FAILED, RunState.CANCELLED}
        ),
        RunState.COMPENSATED: frozenset(),
    }
)

RUN_TERMINAL_STATES: Final[frozenset[RunState]] = frozenset(
    {
        RunState.SUCCEEDED,
        RunState.FAILED,
        RunState.CANCELLED,
        RunState.TIMED_OUT,
        RunState.COMPENSATED,
    }
)

ALLOWED_RUN_TRANSITIONS = RUN_TRANSITIONS

NODE_TRANSITIONS: Final[Mapping[NodeState, frozenset[NodeState]]] = MappingProxyType(
    {
        NodeState.PENDING: frozenset(
            {NodeState.READY, NodeState.SKIPPED, NodeState.CANCELLED}
        ),
        NodeState.READY: frozenset(
            {NodeState.RUNNING, NodeState.SKIPPED, NodeState.CANCELLED}
        ),
        NodeState.RUNNING: frozenset(
            {
                NodeState.SUCCEEDED,
                NodeState.FAILED,
                NodeState.RETRYING,
                NodeState.CANCELLED,
            }
        ),
        NodeState.RETRYING: frozenset(
            {NodeState.READY, NodeState.RUNNING, NodeState.FAILED, NodeState.CANCELLED}
        ),
        NodeState.SUCCEEDED: frozenset(),
        NodeState.FAILED: frozenset(),
        NodeState.SKIPPED: frozenset(),
        NodeState.CANCELLED: frozenset(),
    }
)

NODE_TERMINAL_STATES: Final[frozenset[NodeState]] = frozenset(
    {
        NodeState.SUCCEEDED,
        NodeState.FAILED,
        NodeState.SKIPPED,
        NodeState.CANCELLED,
    }
)

ALLOWED_NODE_TRANSITIONS = NODE_TRANSITIONS

StateT = TypeVar("StateT", bound=StrEnum)


def _state_value(state: object) -> str:
    """Return a stable display value for an enum or string state."""

    value = getattr(state, "value", state)
    return str(value)


@dataclass(frozen=True, slots=True)
class StateMachine(Generic[StateT]):
    """Generic explicit-transition-table guard.

    ``guard(current, target)`` raises :class:`InvalidTransitionError` with the
    source state, target state, and allowed target set attached to the error.
    """

    transitions: Mapping[StateT, frozenset[StateT]]
    terminal_states: frozenset[StateT] | None = None

    def __post_init__(self) -> None:
        normalized: dict[StateT, frozenset[StateT]] = {}
        for state, targets in self.transitions.items():
            normalized[state] = frozenset(targets)
        terminals = (
            frozenset(state for state, targets in normalized.items() if not targets)
            if self.terminal_states is None
            else frozenset(self.terminal_states)
        )
        for state in terminals:
            if normalized.get(state):
                raise ExecutionValidationError(
                    "terminal states must not have outgoing transitions",
                    details={"state": _state_value(state)},
                )
        object.__setattr__(self, "transitions", MappingProxyType(normalized))
        object.__setattr__(self, "terminal_states", terminals)

    @classmethod
    def for_runs(cls) -> StateMachine[RunState]:
        """Return the canonical run-state guard."""

        return RUN_STATE_MACHINE

    @classmethod
    def for_nodes(cls) -> StateMachine[NodeState]:
        """Return the canonical node-state guard."""

        return NODE_STATE_MACHINE

    def allowed_from(self, state: StateT) -> frozenset[StateT]:
        """Return target states allowed from *state*."""

        return self.transitions.get(state, frozenset())

    def allows(self, current: StateT, target: StateT) -> bool:
        """Return whether ``current -> target`` is explicitly allowed."""

        return target in self.allowed_from(current)

    def guard(self, current: StateT, target: StateT) -> None:
        """Validate a transition or raise :class:`InvalidTransitionError`."""

        allowed = self.allowed_from(current)
        if target not in allowed:
            raise InvalidTransitionError(current, target, allowed)

    validate = guard
    ensure_allowed = guard

    def is_terminal(self, state: StateT) -> bool:
        """Return whether *state* is registered as terminal."""

        terminals = self.terminal_states or frozenset()
        return state in terminals


RUN_STATE_MACHINE: Final[StateMachine[RunState]] = StateMachine(
    RUN_TRANSITIONS,
    RUN_TERMINAL_STATES,
)
NODE_STATE_MACHINE: Final[StateMachine[NodeState]] = StateMachine(
    NODE_TRANSITIONS,
    NODE_TERMINAL_STATES,
)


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
    """Resolve a clock-like object into a UTC timestamp callback."""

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
    """Validate a duration and return its value in seconds."""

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
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str | None:
    """Validate a required or optional identifier-like string."""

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


def _validate_nonnegative_int(value: object, *, field_name: str) -> int:
    """Validate an integer greater than or equal to zero."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 0",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_positive_int(
    value: object,
    *,
    field_name: str,
    maximum: int | None = None,
) -> int:
    """Validate an integer greater than zero with an optional upper bound."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= 1",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if maximum is not None and value > maximum:
        raise ExecutionValidationError(
            f"{field_name} must not exceed {maximum}",
            details={"field": field_name, "value": value, "maximum": maximum},
        )
    return value


def _coerce_run_state(value: object) -> RunState:
    """Coerce an enum or string into a validated :class:`RunState`."""

    if isinstance(value, RunState):
        return value
    try:
        return RunState(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"invalid run state {value!r}",
            details={"field": "state", "value": repr(value)},
        ) from exc


def _coerce_node_state(value: object) -> NodeState:
    """Coerce an enum or string into a validated :class:`NodeState`."""

    if isinstance(value, NodeState):
        return value
    try:
        return NodeState(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"invalid node state {value!r}",
            details={"field": "state", "value": repr(value)},
        ) from exc


def _clone_metadata(value: Mapping[str, Any] | None, *, field_name: str) -> Mapping[str, Any]:
    """Deep-copy and validate JSON-compatible transition metadata."""

    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ExecutionValidationError(
            f"{field_name} must be a mapping",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        encoded = json.dumps(
            dict(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
        decoded = json.loads(encoded)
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


@dataclass(frozen=True, slots=True)
class TransitionRecord:
    """Immutable audit record for one run-state transition."""

    from_state: RunState | None
    to_state: RunState
    timestamp: datetime
    actor: str = "system"
    reason: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    version: int = 1

    def __post_init__(self) -> None:
        from_state = (
            None if self.from_state is None else _coerce_run_state(self.from_state)
        )
        to_state = _coerce_run_state(self.to_state)
        timestamp = _normalize_timestamp(self.timestamp, field_name="timestamp")
        actor = _validate_text(self.actor, field_name="actor")
        reason = _validate_text(
            self.reason,
            field_name="reason",
            optional=True,
            max_length=4096,
        )
        metadata = _clone_metadata(self.metadata, field_name="metadata")
        version = _validate_positive_int(self.version, field_name="version")
        object.__setattr__(self, "from_state", from_state)
        object.__setattr__(self, "to_state", to_state)
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "metadata", metadata)
        object.__setattr__(self, "version", version)

    def clone(self) -> TransitionRecord:
        """Return a defensive copy with independently owned metadata."""

        return TransitionRecord(
            from_state=self.from_state,
            to_state=self.to_state,
            timestamp=self.timestamp,
            actor=self.actor,
            reason=self.reason,
            metadata=self.metadata,
            version=self.version,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the transition."""

        return {
            "from_state": None if self.from_state is None else self.from_state.value,
            "to_state": self.to_state.value,
            "timestamp": self.timestamp.isoformat().replace("+00:00", "Z"),
            "actor": self.actor,
            "reason": self.reason,
            "metadata": dict(self.metadata),
            "version": self.version,
        }


@dataclass(slots=True)
class RunRecord:
    """Mutable lifecycle record for one workflow run.

    Registry callers receive defensive clones. Direct callers may use
    :meth:`transition`, :meth:`pause`, :meth:`resume`, and :meth:`cancel` while
    supplying an explicit timestamp or a fixed clock to the registry.
    """

    run_id: str
    workflow_id: str
    tenant_id: str | None = None
    state: RunState = RunState.PENDING
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    version: int = 0
    history: tuple[TransitionRecord, ...] = ()
    total_nodes: int = 0
    completed_nodes: int = 0
    failed_nodes: int = 0
    skipped_nodes: int = 0
    deadline: datetime | None = None

    def __post_init__(self) -> None:
        self.run_id = str(_validate_text(self.run_id, field_name="run_id"))
        self.workflow_id = str(_validate_text(self.workflow_id, field_name="workflow_id"))
        self.tenant_id = _validate_text(
            self.tenant_id,
            field_name="tenant_id",
            optional=True,
        )
        self.state = _coerce_run_state(self.state)
        self.created_at = _normalize_timestamp(self.created_at, field_name="created_at")
        if self.updated_at is None:
            self.updated_at = self.created_at
        else:
            self.updated_at = _normalize_timestamp(self.updated_at, field_name="updated_at")
        if self.updated_at < self.created_at:
            raise ExecutionValidationError(
                "updated_at must not be earlier than created_at",
                details={"created_at": self.created_at.isoformat()},
            )
        if self.started_at is not None:
            self.started_at = _normalize_timestamp(self.started_at, field_name="started_at")
            if self.started_at < self.created_at:
                raise ExecutionValidationError(
                    "started_at must not be earlier than created_at",
                    details={"created_at": self.created_at.isoformat()},
                )
        if self.finished_at is not None:
            self.finished_at = _normalize_timestamp(
                self.finished_at,
                field_name="finished_at",
            )
            if self.finished_at < self.created_at:
                raise ExecutionValidationError(
                    "finished_at must not be earlier than created_at",
                    details={"created_at": self.created_at.isoformat()},
                )
            if self.started_at is not None and self.finished_at < self.started_at:
                raise ExecutionValidationError(
                    "finished_at must not be earlier than started_at",
                    details={"started_at": self.started_at.isoformat()},
                )
        self.version = _validate_nonnegative_int(self.version, field_name="version")
        normalized_history: list[TransitionRecord] = []
        for item in self.history:
            if not isinstance(item, TransitionRecord):
                raise ExecutionValidationError(
                    "history must contain TransitionRecord objects",
                    details={"value_type": type(item).__name__},
                )
            normalized_history.append(item.clone())
        self.history = tuple(normalized_history)
        self.total_nodes = _validate_nonnegative_int(
            self.total_nodes,
            field_name="total_nodes",
        )
        self.completed_nodes = _validate_nonnegative_int(
            self.completed_nodes,
            field_name="completed_nodes",
        )
        self.failed_nodes = _validate_nonnegative_int(
            self.failed_nodes,
            field_name="failed_nodes",
        )
        self.skipped_nodes = _validate_nonnegative_int(
            self.skipped_nodes,
            field_name="skipped_nodes",
        )
        if self.completed_nodes + self.failed_nodes + self.skipped_nodes > self.total_nodes:
            raise ExecutionValidationError(
                "completed, failed, and skipped node counts must not exceed total_nodes",
                details={
                    "total_nodes": self.total_nodes,
                    "completed_nodes": self.completed_nodes,
                    "failed_nodes": self.failed_nodes,
                    "skipped_nodes": self.skipped_nodes,
                },
            )
        if self.deadline is not None:
            self.deadline = _normalize_timestamp(self.deadline, field_name="deadline")

    @property
    def is_terminal(self) -> bool:
        """Return whether this run is in a terminal state."""

        return self.state.is_terminal

    @property
    def total(self) -> int:
        """Alias for :attr:`total_nodes`."""

        return self.total_nodes

    @property
    def completed(self) -> int:
        """Alias for :attr:`completed_nodes`."""

        return self.completed_nodes

    @property
    def failed(self) -> int:
        """Alias for :attr:`failed_nodes`."""

        return self.failed_nodes

    @property
    def skipped(self) -> int:
        """Alias for :attr:`skipped_nodes`."""

        return self.skipped_nodes

    @property
    def progress_percent(self) -> float:
        """Return terminal node progress as a percentage in ``[0, 100]``."""

        if self.total_nodes == 0:
            return 0.0
        finished = self.completed_nodes + self.failed_nodes + self.skipped_nodes
        return max(0.0, min(100.0, (finished / self.total_nodes) * 100.0))

    @property
    def completion_percent(self) -> float:
        """Return completed-only progress as a percentage in ``[0, 100]``."""

        if self.total_nodes == 0:
            return 0.0
        return max(0.0, min(100.0, (self.completed_nodes / self.total_nodes) * 100.0))

    @property
    def duration_seconds(self) -> float | None:
        """Return elapsed seconds, or ``None`` before the run started."""

        if self.started_at is None:
            return None
        end = self.finished_at or self.updated_at or self.created_at
        return max(0.0, (end - self.started_at).total_seconds())

    @property
    def duration(self) -> float | None:
        """Alias for :attr:`duration_seconds`."""

        return self.duration_seconds

    def duration_at(self, now: datetime) -> float | None:
        """Return elapsed seconds at *now*, or ``None`` before the run started."""

        if self.started_at is None:
            return None
        reference = _normalize_timestamp(now, field_name="now")
        end = self.finished_at or reference
        return max(0.0, (end - self.started_at).total_seconds())

    def clone(self) -> RunRecord:
        """Return a defensive deep copy of this record."""

        return RunRecord(
            run_id=self.run_id,
            workflow_id=self.workflow_id,
            tenant_id=self.tenant_id,
            state=self.state,
            created_at=self.created_at,
            updated_at=self.updated_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            version=self.version,
            history=tuple(item.clone() for item in self.history),
            total_nodes=self.total_nodes,
            completed_nodes=self.completed_nodes,
            failed_nodes=self.failed_nodes,
            skipped_nodes=self.skipped_nodes,
            deadline=self.deadline,
        )

    def transition(
        self,
        target_state: RunState | str,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Transition this run with explicit state and version guards.

        Args:
            target_state: State to enter.
            expected_version: Optional optimistic-concurrency version. When
                supplied it must equal the record's current version.
            actor: Principal responsible for the transition.
            reason: Optional human-readable reason.
            metadata: Optional JSON-compatible transition metadata.
            timestamp: Explicit transition timestamp.
            at: Alias for *timestamp*.

        Returns:
            This mutated record, for convenient chaining.

        Raises:
            VersionConflictError: The expected version is stale.
            InvalidTransitionError: The state table rejects the transition.
        """

        target = _coerce_run_state(target_state)
        if expected_version is not None:
            expected = _validate_nonnegative_int(
                expected_version,
                field_name="expected_version",
            )
            if expected != self.version:
                raise VersionConflictError(
                    self.run_id,
                    expected_version=expected,
                    actual_version=self.version,
                )
        RUN_STATE_MACHINE.guard(self.state, target)
        if timestamp is not None and at is not None:
            raise ExecutionValidationError(
                "supply either timestamp or at, not both",
                details={"timestamp": timestamp.isoformat(), "at": at.isoformat()},
            )
        when = timestamp if timestamp is not None else (at if at is not None else _utc_now())
        when = _normalize_timestamp(when, field_name="timestamp")
        previous = self.state
        new_version = self.version + 1
        record = TransitionRecord(
            from_state=previous,
            to_state=target,
            timestamp=when,
            actor=actor,
            reason=reason,
            metadata=metadata,
            version=new_version,
        )
        self.state = target
        self.version = new_version
        self.updated_at = when
        if target is RunState.RUNNING and self.started_at is None:
            self.started_at = when
        if target.is_terminal:
            self.finished_at = when
        self.history = (*self.history, record)
        return self

    def pause(
        self,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Transition this run to :attr:`RunState.PAUSED`."""

        return self.transition(
            RunState.PAUSED,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )

    def resume(
        self,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Resume a paused run by transitioning to :attr:`RunState.RUNNING`."""

        return self.transition(
            RunState.RUNNING,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )

    def cancel(
        self,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Transition this run to :attr:`RunState.CANCELLED`."""

        return self.transition(
            RunState.CANCELLED,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )


@dataclass(frozen=True, slots=True)
class RunTransitionEvent:
    """Immutable snapshot delivered to run-registry listeners."""

    record: RunRecord
    transition: TransitionRecord

    def __post_init__(self) -> None:
        if not isinstance(self.record, RunRecord):
            raise ExecutionValidationError("record must be a RunRecord")
        if not isinstance(self.transition, TransitionRecord):
            raise ExecutionValidationError("transition must be a TransitionRecord")
        object.__setattr__(self, "record", self.record.clone())
        object.__setattr__(self, "transition", self.transition.clone())

    @property
    def run(self) -> RunRecord:
        """Alias for :attr:`record`."""

        return self.record

    @property
    def run_id(self) -> str:
        """Return the transitioned run ID."""

        return self.record.run_id

    @property
    def previous_state(self) -> RunState | None:
        """Return the state before the transition."""

        return self.transition.from_state

    @property
    def from_state(self) -> RunState | None:
        """Alias for :attr:`previous_state`."""

        return self.transition.from_state

    @property
    def to_state(self) -> RunState:
        """Return the state after the transition."""

        return self.transition.to_state

    @property
    def state(self) -> RunState:
        """Alias for :attr:`to_state`."""

        return self.transition.to_state

    @property
    def version(self) -> int:
        """Return the new run version."""

        return self.transition.version

    @property
    def timestamp(self) -> datetime:
        """Return the transition timestamp."""

        return self.transition.timestamp

    @property
    def actor(self) -> str:
        """Return the transition actor."""

        return self.transition.actor

    @property
    def reason(self) -> str | None:
        """Return the optional transition reason."""

        return self.transition.reason

    @property
    def metadata(self) -> Mapping[str, Any]:
        """Return immutable transition metadata."""

        return self.transition.metadata


RunListener: TypeAlias = Callable[[RunTransitionEvent], None]


def _validate_limit_offset(limit: object, offset: object) -> tuple[int, int]:
    """Validate pagination arguments."""

    bounded_limit = _validate_positive_int(
        limit,
        field_name="limit",
        maximum=MAX_PAGE_LIMIT,
    )
    bounded_offset = _validate_nonnegative_int(offset, field_name="offset")
    return bounded_limit, bounded_offset


def _coerce_state_filter(
    state: RunState | str | Iterable[RunState | str] | None,
) -> frozenset[RunState] | None:
    """Normalize an optional state filter to a set of run states."""

    if state is None:
        return None
    if isinstance(state, (RunState, str)):
        return frozenset({_coerce_run_state(state)})
    try:
        values = list(state)
    except TypeError as exc:
        raise ExecutionValidationError(
            "state filter must be a run state or iterable of run states",
            details={"value_type": type(state).__name__},
        ) from exc
    if not values:
        return frozenset()
    return frozenset(_coerce_run_state(item) for item in values)


class RunRegistry:
    """Thread-safe in-memory run store with compare-and-set transitions."""

    def __init__(self, clock: ClockLike | None = None) -> None:
        self._clock = _resolve_clock(clock)
        self._lock = threading.RLock()
        self._records: dict[str, RunRecord] = {}
        self._listeners: list[RunListener] = []
        self._listener_errors = 0

    @property
    def listener_error_count(self) -> int:
        """Return the number of isolated listener exceptions."""

        with self._lock:
            return self._listener_errors

    def now(self) -> datetime:
        """Return the registry's current normalized timestamp."""

        return self._clock()

    def create(
        self,
        run_id: str | RunRecord,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        *,
        state: RunState | str = RunState.PENDING,
        total_nodes: int = 0,
        deadline: datetime | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> RunRecord:
        """Create and store a new run record.

        A fully built :class:`RunRecord` may be passed as the first argument,
        or the run may be constructed from individual fields.
        """

        if isinstance(run_id, RunRecord):
            if workflow_id is not None:
                raise ExecutionValidationError(
                    "workflow_id must be omitted when creating from RunRecord",
                    details={"workflow_id": workflow_id},
                )
            record = run_id.clone()
        else:
            if workflow_id is None:
                raise ExecutionValidationError(
                    "workflow_id is required when creating a run by ID",
                    details={"run_id": run_id},
                )
            now = self._clock()
            record = RunRecord(
                run_id=run_id,
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                state=state,
                created_at=now if created_at is None else created_at,
                updated_at=(
                    (now if created_at is None else created_at)
                    if updated_at is None
                    else updated_at
                ),
                started_at=started_at,
                finished_at=finished_at,
                total_nodes=total_nodes,
                deadline=deadline,
            )
        with self._lock:
            if record.run_id in self._records:
                raise RunExistsError(record.run_id)
            self._records[record.run_id] = record.clone()
            return record.clone()

    def get(self, run_id: str) -> RunRecord | None:
        """Return a defensive copy of *run_id*, or ``None`` if absent."""

        validated = str(_validate_text(run_id, field_name="run_id"))
        with self._lock:
            record = self._records.get(validated)
            return None if record is None else record.clone()

    def get_version(self, run_id: str) -> int | None:
        """Return the current optimistic version for *run_id*."""

        validated = str(_validate_text(run_id, field_name="run_id"))
        with self._lock:
            record = self._records.get(validated)
            return None if record is None else record.version

    def snapshot(self) -> tuple[RunRecord, ...]:
        """Return defensive copies of every registered run."""

        with self._lock:
            return tuple(record.clone() for record in self._records.values())

    def list(
        self,
        *,
        state: RunState | str | Iterable[RunState | str] | None = None,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[RunRecord]:
        """List runs with state, tenant, workflow, and pagination filters."""

        bounded_limit, bounded_offset = _validate_limit_offset(limit, offset)
        state_filter = _coerce_state_filter(state)
        tenant_filter = _validate_text(tenant_id, field_name="tenant_id", optional=True)
        workflow_filter = _validate_text(
            workflow_id,
            field_name="workflow_id",
            optional=True,
        )
        if not isinstance(oldest_first, bool):
            raise ExecutionValidationError(
                "oldest_first must be a boolean",
                details={"value_type": type(oldest_first).__name__},
            )
        with self._lock:
            records = list(self._records.values())
        selected = [
            record
            for record in records
            if (state_filter is None or record.state in state_filter)
            and (tenant_filter is None or record.tenant_id == tenant_filter)
            and (workflow_filter is None or record.workflow_id == workflow_filter)
        ]
        selected.sort(
            key=lambda record: (
                (record.created_at, record.run_id)
                if oldest_first
                else (-record.created_at.timestamp(), record.run_id)
            )
        )
        return [
            record.clone()
            for record in selected[bounded_offset : bounded_offset + bounded_limit]
        ]

    def all(self) -> list[RunRecord]:
        """Return all runs ordered oldest-first without page truncation."""

        with self._lock:
            records = [record.clone() for record in self._records.values()]
        records.sort(key=lambda record: (record.created_at, record.run_id))
        return records

    def _notify(self, events: list[RunTransitionEvent]) -> None:
        """Notify listeners outside the registry lock, isolating failures."""

        if not events:
            return
        with self._lock:
            listeners = tuple(self._listeners)
        for event in events:
            for listener in listeners:
                try:
                    listener(event)
                except Exception:
                    with self._lock:
                        self._listener_errors += 1

    def _resolve_timestamp(
        self,
        timestamp: datetime | None,
        at: datetime | None,
    ) -> datetime:
        """Resolve transition timestamp arguments using the injected clock."""

        if timestamp is not None and at is not None:
            raise ExecutionValidationError(
                "supply either timestamp or at, not both",
                details={"timestamp": timestamp.isoformat(), "at": at.isoformat()},
            )
        when = timestamp if timestamp is not None else at
        return self._clock() if when is None else _normalize_timestamp(when, field_name="timestamp")

    def transition(
        self,
        run_id: str,
        target_state: RunState | str,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Apply one compare-and-set state transition and notify listeners."""

        validated = str(_validate_text(run_id, field_name="run_id"))
        when = self._resolve_timestamp(timestamp, at)
        with self._lock:
            stored = self._records.get(validated)
            if stored is None:
                raise RunNotFoundError(validated)
            version_to_check = stored.version if expected_version is None else expected_version
            candidate = stored.clone()
            candidate.transition(
                target_state,
                version_to_check,
                actor=actor,
                reason=reason,
                metadata=metadata,
                timestamp=when,
            )
            self._records[validated] = candidate
            event = RunTransitionEvent(candidate, candidate.history[-1])
            result = candidate.clone()
        self._notify([event])
        return result

    def bulk_transition(
        self,
        runs: Iterable[str] | Mapping[str, RunState | str],
        target_state: RunState | str | None = None,
        *,
        expected_versions: Mapping[str, int] | None = None,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> list[RunRecord]:
        """Atomically transition multiple runs and return updated copies.

        *runs* may be an iterable of run IDs using *target_state*, or a mapping
        from run IDs to individual target states.
        """

        when = self._resolve_timestamp(timestamp, at)
        assignments: list[tuple[str, RunState | str]] = []
        if isinstance(runs, Mapping):
            assignments = [(str(run_id), state) for run_id, state in runs.items()]
            if target_state is not None:
                raise ExecutionValidationError(
                    "target_state must be omitted when runs is a mapping",
                )
        else:
            if target_state is None:
                raise ExecutionValidationError(
                    "target_state is required when runs is an iterable of IDs",
                )
            assignments = [(str(run_id), target_state) for run_id in runs]
        if not assignments:
            return []
        versions = {} if expected_versions is None else dict(expected_versions)
        with self._lock:
            candidates: list[tuple[str, RunRecord]] = []
            events: list[RunTransitionEvent] = []
            for run_id, state in assignments:
                validated = str(_validate_text(run_id, field_name="run_id"))
                stored = self._records.get(validated)
                if stored is None:
                    raise RunNotFoundError(validated)
                version_to_check = versions.get(validated, stored.version)
                candidate = stored.clone()
                candidate.transition(
                    state,
                    version_to_check,
                    actor=actor,
                    reason=reason,
                    metadata=metadata,
                    timestamp=when,
                )
                candidates.append((validated, candidate))
            for run_id, candidate in candidates:
                self._records[run_id] = candidate
                events.append(RunTransitionEvent(candidate, candidate.history[-1]))
            results = [candidate.clone() for _, candidate in candidates]
        self._notify(events)
        return results

    def pause(
        self,
        run_id: str,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Pause a run through the registry."""

        return self.transition(
            run_id,
            RunState.PAUSED,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )

    def resume(
        self,
        run_id: str,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Resume a paused run through the registry."""

        return self.transition(
            run_id,
            RunState.RUNNING,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )

    def cancel(
        self,
        run_id: str,
        expected_version: int | None = None,
        *,
        actor: str = "system",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        at: datetime | None = None,
    ) -> RunRecord:
        """Cancel a run through the registry."""

        return self.transition(
            run_id,
            RunState.CANCELLED,
            expected_version,
            actor=actor,
            reason=reason,
            metadata=metadata,
            timestamp=timestamp,
            at=at,
        )

    def counts_by_state(self) -> dict[RunState, int]:
        """Return counts for every run state, including zero-count states."""

        counts = {state: 0 for state in RunState}
        with self._lock:
            for record in self._records.values():
                counts[record.state] += 1
        return counts

    counts = counts_by_state
    state_counts = counts_by_state

    def stale_runs(
        self,
        older_than: datetime | Duration,
        *,
        states: Iterable[RunState | str] | None = None,
        include_terminal: bool = False,
        now: datetime | None = None,
    ) -> list[RunRecord]:
        """Return runs whose last update is at or before a cutoff.

        *older_than* may be an absolute UTC cutoff or a relative duration. By
        default only non-terminal runs are returned.
        """

        reference = self._clock() if now is None else _normalize_timestamp(now, field_name="now")
        if isinstance(older_than, datetime):
            cutoff = _normalize_timestamp(older_than, field_name="older_than")
        else:
            age = _coerce_duration_seconds(older_than, field_name="older_than")
            cutoff = reference - timedelta(seconds=age)
        state_filter = _coerce_state_filter(states)
        if not isinstance(include_terminal, bool):
            raise ExecutionValidationError(
                "include_terminal must be a boolean",
                details={"value_type": type(include_terminal).__name__},
            )
        with self._lock:
            records = [record.clone() for record in self._records.values()]
        selected: list[RunRecord] = []
        for record in records:
            if state_filter is not None:
                if record.state not in state_filter:
                    continue
            elif record.is_terminal and not include_terminal:
                continue
            if record.updated_at is not None and record.updated_at <= cutoff:
                selected.append(record)
        selected.sort(key=lambda record: (record.updated_at or record.created_at, record.run_id))
        return selected

    find_stale_runs = stale_runs
    list_stale = stale_runs

    def add_listener(self, listener: RunListener) -> None:
        """Register a transition listener."""

        if not callable(listener):
            raise ExecutionValidationError(
                "listener must be callable",
                details={"value_type": type(listener).__name__},
            )
        with self._lock:
            if not any(existing is listener for existing in self._listeners):
                self._listeners.append(listener)

    register_listener = add_listener

    def remove_listener(self, listener: RunListener) -> bool:
        """Remove a registered transition listener by identity."""

        with self._lock:
            for index, existing in enumerate(self._listeners):
                if existing is listener:
                    del self._listeners[index]
                    return True
        return False

    def clear_listeners(self) -> None:
        """Remove all transition listeners."""

        with self._lock:
            self._listeners.clear()

    def __len__(self) -> int:
        """Return the number of registered runs."""

        with self._lock:
            return len(self._records)

    def __contains__(self, run_id: object) -> bool:
        """Return whether *run_id* is registered."""

        if not isinstance(run_id, str):
            return False
        with self._lock:
            return run_id in self._records

    def __iter__(self) -> Iterator[RunRecord]:
        """Iterate over defensive copies of registered runs."""

        return iter(self.snapshot())


__all__ = [
    "ALLOWED_NODE_TRANSITIONS",
    "ALLOWED_RUN_TRANSITIONS",
    "DEFAULT_PAGE_LIMIT",
    "InvalidTransitionError",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_PAGE_LIMIT",
    "NODE_STATE_MACHINE",
    "NODE_TERMINAL_STATES",
    "NODE_TRANSITIONS",
    "NodeState",
    "OptimisticConcurrencyError",
    "RUN_STATE_MACHINE",
    "RUN_TERMINAL_STATES",
    "RUN_TRANSITIONS",
    "RunExistsError",
    "RunListener",
    "RunNotFoundError",
    "RunRecord",
    "RunRegistry",
    "RunState",
    "RunTransitionEvent",
    "StateMachine",
    "TransitionRecord",
    "VersionConflictError",
]

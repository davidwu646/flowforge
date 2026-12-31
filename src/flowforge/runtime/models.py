from __future__ import annotations

import inspect
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Callable


class RuntimeExecutionError(Exception):
    """Base error raised by the in-memory execution runtime."""


class ConfigurationError(RuntimeExecutionError, ValueError):
    pass


class DuplicateRunError(RuntimeExecutionError):
    pass


class DuplicateHandlerError(RuntimeExecutionError):
    pass


class RunNotFoundError(RuntimeExecutionError, KeyError):
    pass


class RunNotClaimableError(RuntimeExecutionError):
    pass


class ConcurrencyLimitError(RuntimeExecutionError):
    pass


class LeaseError(RuntimeExecutionError):
    pass


class LeaseExpiredError(LeaseError):
    pass


class LeaseLostError(LeaseError):
    pass


class RunCancelledError(RuntimeExecutionError):
    pass


class NodeExecutionError(RuntimeExecutionError):
    pass


class RetryableError(NodeExecutionError):
    """A transient handler error that may be retried."""


class TransientError(RetryableError):
    pass


class FatalError(NodeExecutionError):
    """A permanent handler error that must not be retried."""


class NodeTimeoutError(RetryableError):
    pass


class NodeCancelledError(RunCancelledError):
    pass


class WorkflowValidationError(RuntimeExecutionError):
    pass


class WorkflowExecutionError(RuntimeExecutionError):
    def __init__(self, result: Any, message: str = "workflow execution failed") -> None:
        super().__init__(message)
        self.result = result


class SnapshotError(RuntimeExecutionError):
    pass


class RecoveryValidationError(SnapshotError):
    pass


class UnsupportedSnapshotVersionError(SnapshotError):
    pass


class ErrorKind(StrEnum):
    RETRYABLE = "retryable"
    FATAL = "fatal"
    CANCELLED = "cancelled"


class FailurePolicy(StrEnum):
    FAIL_FAST = "fail_fast"
    CONTINUE_INDEPENDENT = "continue_independent"


class RunStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}

    @property
    def active(self) -> bool:
        return self in {RunStatus.LEASED, RunStatus.RUNNING}


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class ExecutionStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PARTIAL_FAILURE = "partial_failure"
    CANCELLED = "cancelled"

    @property
    def ok(self) -> bool:
        return self is ExecutionStatus.SUCCEEDED


class RuntimeEventType(StrEnum):
    RUN_SUBMITTED = "run_submitted"
    RUN_STARTED = "run_started"
    RUN_CLAIMED = "run_claimed"
    RUN_RETRY_SCHEDULED = "run_retry_scheduled"
    RUN_FINISHED = "run_finished"
    RUN_CANCELLED = "run_cancelled"
    LEASE_EXPIRED = "lease_expired"
    NODE_STARTED = "node_started"
    NODE_FINISHED = "node_finished"
    NODE_FAILED = "node_failed"
    NODE_SKIPPED = "node_skipped"
    NODE_CANCELLED = "node_cancelled"


class RecoveryNodeState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


def resolve_clock(clock: Any = None) -> Callable[[], float]:
    if clock is None:
        return time.monotonic
    if callable(clock):
        return clock
    for name in ("now", "monotonic", "time"):
        candidate = getattr(clock, name, None)
        if callable(candidate):
            return candidate
    raise TypeError("clock must be callable or expose now()/monotonic()/time()")


def read_clock(clock: Any = None) -> float:
    value = resolve_clock(clock)()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("clock must return a numeric timestamp")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("clock returned a non-finite timestamp")
    return value


def _validate_positive_float(value: object, name: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigurationError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (not allow_zero and number == 0):
        raise ConfigurationError(f"{name} must be {'non-negative' if allow_zero else 'positive'} and finite")
    return number


def _validate_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigurationError(f"{name} must be a positive integer")
    return value


def freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({freeze_value(key): freeze_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_value(item) for item in value)
    return value


def thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {thaw_value(key): thaw_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [thaw_value(item) for item in sorted(value, key=repr)]
    return value


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0
    multiplier: float = 2.0
    max_delay: float = 60.0

    def __post_init__(self) -> None:
        _validate_positive_int(self.max_attempts, "max_attempts")
        _validate_positive_float(self.base_delay, "base_delay", allow_zero=True)
        _validate_positive_float(self.multiplier, "multiplier")
        if self.multiplier < 1:
            raise ConfigurationError("multiplier must be at least 1")
        _validate_positive_float(self.max_delay, "max_delay", allow_zero=True)
        if self.max_delay < self.base_delay:
            raise ConfigurationError("max_delay must be greater than or equal to base_delay")

    def delay_for(self, failed_attempt: int) -> float:
        if isinstance(failed_attempt, bool) or not isinstance(failed_attempt, int) or failed_attempt < 1:
            raise ValueError("failed_attempt must be a positive integer")
        delay = self.base_delay * (self.multiplier ** (failed_attempt - 1))
        return float(min(self.max_delay, delay))

    def should_retry(self, failed_attempt: int, kind: ErrorKind | str) -> bool:
        error_kind = ErrorKind(kind)
        return error_kind is ErrorKind.RETRYABLE and failed_attempt < self.max_attempts

    def next_delay(self, failed_attempt: int, kind: ErrorKind | str) -> float | None:
        if self.should_retry(failed_attempt, kind):
            return self.delay_for(failed_attempt)
        return None


BackoffPolicy = RetryPolicy


def classify_exception(error: BaseException, classifier: Any = None) -> ErrorKind:
    if classifier is not None:
        if isinstance(classifier, Mapping):
            for error_type, kind in classifier.items():
                if isinstance(error, error_type):
                    return ErrorKind(kind)
        else:
            kind = classifier(error)
            if kind is not None:
                return ErrorKind(kind)
    if isinstance(error, RunCancelledError):
        return ErrorKind.CANCELLED
    if isinstance(error, (RetryableError, TimeoutError)):
        return ErrorKind.RETRYABLE
    if isinstance(error, FatalError):
        return ErrorKind.FATAL
    return ErrorKind.FATAL


def error_text(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        detail = str(error)
        return f"{type(error).__name__}: {detail}" if detail else type(error).__name__
    return str(error)


@dataclass(frozen=True)
class RuntimeEvent:
    event_type: RuntimeEventType | str
    run_id: str
    node_id: str | None = None
    timestamp: float = 0.0
    attempt: int = 0
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_type", RuntimeEventType(self.event_type))
        object.__setattr__(self, "data", freeze_value(dict(self.data)))

    @property
    def type(self) -> RuntimeEventType:
        return self.event_type

    @property
    def kind(self) -> str:
        return self.event_type.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type.value,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "timestamp": self.timestamp,
            "attempt": self.attempt,
            "data": thaw_value(self.data),
        }


EventHandler = Callable[[RuntimeEvent], None]


def emit_event(callback: Any, event: RuntimeEvent) -> None:
    if callback is None:
        return
    if callable(callback):
        callback(event)
    elif hasattr(callback, "append"):
        callback.append(event)
    else:
        raise TypeError("event_callback must be callable or expose append()")


def validate_callable(value: object, name: str) -> Callable[..., Any]:
    if not callable(value):
        raise ConfigurationError(f"{name} must be callable")
    return value


def callable_arity(function: Callable[..., Any]) -> int:
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return 1
    parameters = list(signature.parameters.values())
    if any(parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD) for parameter in parameters):
        return -1
    return len([parameter for parameter in parameters if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)])

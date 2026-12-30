"""Cooperative cancellation primitives for distributed task execution.

Cancellation in FlowForge is cooperative: workers expose a thread-safe token to
handlers, and handlers call :func:`raise_if_cancelled` at safe checkpoints.  The
registry tracks tokens by task and workflow run so an API request can cancel an
individual task or every active task in a run.
"""

from __future__ import annotations

import inspect
import math
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Final, Protocol, TypeAlias, runtime_checkable

from .errors import ExecutionError, ExecutionValidationError
from .results import ClockLike

DEFAULT_CANCELLATION_REASON: Final[str] = "cancelled"
DEFAULT_DEADLINE_REASON: Final[str] = "deadline exceeded"

CancellationCallback: TypeAlias = Callable[..., None]


class CancellationError(ExecutionError):
    """Raised at a cooperative checkpoint after cancellation is requested."""

    code = "TASK_CANCELLED"

    def __init__(self, reason: str | None = None) -> None:
        normalized = DEFAULT_CANCELLATION_REASON if reason is None else str(reason)
        self.reason = normalized
        super().__init__(
            f"Task cancelled: {normalized}",
            details={"reason": normalized},
        )


TaskCancellationError = CancellationError
OperationCancelledError = CancellationError
TaskCancelledError = CancellationError
CancelledError = CancellationError


@runtime_checkable
class _EventLike(Protocol):
    def is_set(self) -> bool:
        """Return whether the event is set."""

    def set(self) -> None:
        """Set the event."""

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the event and return whether it was set."""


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


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ExecutionValidationError(
            f"{field_name} must be a datetime",
            details={"value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _invoke_callback(callback: CancellationCallback, token: CancellationToken) -> None:
    """Invoke *callback* with the token, or with no arguments if declared so."""

    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        try:
            callback(token)
        except TypeError:
            callback()
        return
    accepts_argument = any(
        parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for parameter in signature.parameters.values()
    )
    if accepts_argument:
        callback(token)
    else:
        callback()


class CancellationToken:
    """Thread-safe cancellation signal with callbacks and child tokens."""

    def __init__(self, default_reason: str = DEFAULT_CANCELLATION_REASON) -> None:
        self._default_reason = str(default_reason)
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._reason: str | None = None
        self._callbacks: list[CancellationCallback] = []
        self._deadline_thread: threading.Thread | None = None

    @property
    def is_cancelled(self) -> bool:
        """Return whether cancellation has been requested."""

        return self._event.is_set()

    @property
    def cancelled(self) -> bool:
        """Alias for :attr:`is_cancelled`."""

        return self.is_cancelled

    @property
    def is_canceled(self) -> bool:
        """US-spelling alias for :attr:`is_cancelled`."""

        return self.is_cancelled

    @property
    def canceled(self) -> bool:
        """US-spelling alias for :attr:`is_cancelled`."""

        return self.is_cancelled

    @property
    def reason(self) -> str | None:
        """Return the cancellation reason, or ``None`` while active."""

        with self._lock:
            return self._reason

    @property
    def callback_count(self) -> int:
        """Return the number of registered callbacks still awaiting cancellation."""

        with self._lock:
            return len(self._callbacks)

    @property
    def deadline_thread(self) -> threading.Thread | None:
        """Return the background deadline watcher, when one was started."""

        return self._deadline_thread

    def cancel(self, reason: str | None = None) -> bool:
        """Request cancellation and fire callbacks once.

        Returns:
            ``True`` when this call transitioned the token to cancelled;
            ``False`` when it was already cancelled.
        """

        normalized_reason = self._default_reason if reason is None else str(reason)
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = normalized_reason
            self._event.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                _invoke_callback(callback, self)
            except Exception:
                continue
        return True

    def wait(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for cancellation."""

        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ExecutionValidationError(
                    "timeout must be a finite number or None",
                    details={"value_type": type(timeout).__name__},
                )
            timeout_value = float(timeout)
            if not math.isfinite(timeout_value):
                raise ExecutionValidationError(
                    "timeout must be a finite number or None",
                    details={"timeout": repr(timeout)},
                )
            if timeout_value < 0:
                timeout_value = 0.0
        else:
            timeout_value = None
        return self._event.wait(timeout_value)

    def add_callback(self, callback: CancellationCallback) -> None:
        """Register *callback* to fire at most once on cancellation.

        Callbacks may accept either zero arguments or the token itself.  A
        callback registered after cancellation is invoked immediately.
        """

        if not callable(callback):
            raise ExecutionValidationError(
                "callback must be callable",
                details={"value_type": type(callback).__name__},
            )
        invoke_now = False
        with self._lock:
            if self._reason is not None:
                invoke_now = True
            elif not any(existing is callback for existing in self._callbacks):
                self._callbacks.append(callback)
        if invoke_now:
            try:
                _invoke_callback(callback, self)
            except Exception:
                return

    register_callback = add_callback
    on_cancel = add_callback

    def remove_callback(self, callback: CancellationCallback) -> bool:
        """Remove a previously registered callback by identity."""

        with self._lock:
            for index, existing in enumerate(self._callbacks):
                if existing is callback:
                    del self._callbacks[index]
                    return True
        return False

    def child(self, *, reason: str | None = None) -> CancellationToken:
        """Create a child token cancelled when this parent is cancelled.

        Cancelling the child never cancels the parent.  The parent's reason is
        propagated to the child unless the child was cancelled first.
        """

        child = CancellationToken(reason or self._default_reason)

        def propagate(parent: CancellationToken) -> None:
            child.cancel(parent.reason or DEFAULT_CANCELLATION_REASON)

        self.add_callback(propagate)
        return child

    create_child = child

    def link_to(self, parent: CancellationToken) -> CancellationToken:
        """Make this token a child of *parent* and return ``self``."""

        if not isinstance(parent, CancellationToken):
            raise ExecutionValidationError(
                "parent must be a CancellationToken",
                details={"value_type": type(parent).__name__},
            )
        if parent is self:
            raise ExecutionValidationError("a token cannot link to itself")

        def propagate(parent_token: CancellationToken) -> None:
            self.cancel(parent_token.reason or DEFAULT_CANCELLATION_REASON)

        parent.add_callback(propagate)
        return self

    link = link_to

    def cancel_at(
        self,
        deadline: datetime,
        *,
        clock: ClockLike | None = None,
        reason: str | None = None,
        sleeper: Callable[[float], None] | None = None,
        timeout: float | None = None,
    ) -> threading.Thread | None:
        """Schedule cancellation at *deadline* and return the watcher thread."""

        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ExecutionValidationError("timeout must be a finite number")
            timeout_seconds = float(timeout)
            if not math.isfinite(timeout_seconds):
                raise ExecutionValidationError("timeout must be finite")
            now = _normalize_timestamp(_resolve_clock(clock)(), field_name="clock")
            deadline = now + timedelta(seconds=max(0.0, timeout_seconds))
        thread = attach_deadline(
            self,
            deadline,
            clock=clock,
            reason=reason,
            sleeper=sleeper,
        )
        self._deadline_thread = thread
        return thread

    cancel_at_deadline = cancel_at

    def check(self) -> None:
        """Raise :class:`CancellationError` when this token is cancelled."""

        raise_if_cancelled(self)

    @classmethod
    def with_deadline(
        cls,
        deadline: datetime,
        *,
        clock: ClockLike | None = None,
        reason: str | None = None,
        sleeper: Callable[[float], None] | None = None,
        timeout: float | None = None,
    ) -> CancellationToken:
        """Create a token that auto-cancels at *deadline*."""

        token = cls()
        token.cancel_at(
            deadline,
            clock=clock,
            reason=reason,
            sleeper=sleeper,
            timeout=timeout,
        )
        return token

    @classmethod
    def after(
        cls,
        timeout: float,
        *,
        clock: ClockLike | None = None,
        reason: str | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> CancellationToken:
        """Create a token that auto-cancels after *timeout* seconds."""

        resolved_clock = _resolve_clock(clock)
        now = _normalize_timestamp(resolved_clock(), field_name="clock")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ExecutionValidationError("timeout must be a finite number")
        timeout_seconds = float(timeout)
        if not math.isfinite(timeout_seconds):
            raise ExecutionValidationError("timeout must be finite")
        return cls.with_deadline(
            now + timedelta(seconds=max(0.0, timeout_seconds)),
            clock=clock,
            reason=reason,
            sleeper=sleeper,
        )

    from_deadline = with_deadline

    def __bool__(self) -> bool:
        return not self.is_cancelled


def attach_deadline(
    token: CancellationToken,
    deadline: datetime,
    *,
    clock: ClockLike | None = None,
    reason: str | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> threading.Thread | None:
    """Cancel *token* automatically when *deadline* is reached.

    An already-expired deadline cancels synchronously and returns ``None``.  A
    future deadline starts a daemon watcher thread.  Tests may inject both the
    clock and sleeper to avoid real wall-clock delays.
    """

    if not isinstance(token, CancellationToken):
        raise ExecutionValidationError(
            "token must be a CancellationToken",
            details={"value_type": type(token).__name__},
        )
    normalized_deadline = _normalize_timestamp(deadline, field_name="deadline")
    resolved_clock = _resolve_clock(clock)
    cancellation_reason = (
        DEFAULT_DEADLINE_REASON if reason is None else str(reason)
    )
    now = _normalize_timestamp(resolved_clock(), field_name="clock")
    remaining = (normalized_deadline - now).total_seconds()
    if remaining <= 0:
        token.cancel(cancellation_reason)
        return None

    def watch() -> None:
        if sleeper is None:
            if not token.wait(remaining):
                token.cancel(cancellation_reason)
            return
        while not token.is_cancelled:
            current = _normalize_timestamp(resolved_clock(), field_name="clock")
            seconds = (normalized_deadline - current).total_seconds()
            if seconds <= 0:
                token.cancel(cancellation_reason)
                return
            sleeper(seconds)
        return

    thread = threading.Thread(
        target=watch,
        name=f"flowforge-deadline-{id(token):x}",
        daemon=True,
    )
    thread.start()
    return thread


cancel_at_deadline = attach_deadline
deadline_token = CancellationToken.with_deadline
token_with_deadline = CancellationToken.with_deadline


def raise_if_cancelled(
    token: CancellationToken | None,
    *,
    reason: str | None = None,
) -> None:
    """Raise :class:`CancellationError` when *token* has been cancelled."""

    if token is not None and token.is_cancelled:
        raise CancellationError(reason if reason is not None else token.reason)


def checkpoint(
    token: CancellationToken | None,
    *,
    reason: str | None = None,
) -> None:
    """Alias for :func:`raise_if_cancelled` for concise handler checkpoints."""

    raise_if_cancelled(token, reason=reason)


def cancel_after(
    timeout: float,
    *,
    clock: ClockLike | None = None,
    reason: str | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> CancellationToken:
    """Create a token that auto-cancels after *timeout* seconds."""

    return CancellationToken.after(
        timeout,
        clock=clock,
        reason=reason,
        sleeper=sleeper,
    )


@dataclass(frozen=True, slots=True)
class CancellationRegistryStats:
    """Immutable snapshot of cancellation registry counters."""

    registered: int = 0
    active: int = 0
    cancelled: int = 0
    completed: int = 0
    runs: int = 0
    task_cancel_calls: int = 0
    run_cancel_calls: int = 0

    def as_dict(self) -> dict[str, int]:
        """Return counters as a plain dictionary."""

        return {
            "registered": self.registered,
            "active": self.active,
            "cancelled": self.cancelled,
            "completed": self.completed,
            "runs": self.runs,
            "task_cancel_calls": self.task_cancel_calls,
            "run_cancel_calls": self.run_cancel_calls,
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
        """Return a counter with mapping-style default handling."""

        return self.as_dict().get(key, default)

    @property
    def registered_total(self) -> int:
        """Alias for :attr:`registered`."""

        return self.registered

    @property
    def active_tasks(self) -> int:
        """Alias for :attr:`active`."""

        return self.active

    @property
    def cancelled_tasks(self) -> int:
        """Alias for :attr:`cancelled`."""

        return self.cancelled

    @property
    def completed_tasks(self) -> int:
        """Alias for :attr:`completed`."""

        return self.completed


class CancellationRegistry:
    """Thread-safe registry of cancellation tokens keyed by task and run ID."""

    def __init__(
        self,
        *,
        clock: ClockLike | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.RLock()
        self._tokens: dict[str, CancellationToken] = {}
        self._task_runs: dict[str, str] = {}
        self._runs: dict[str, set[str]] = {}
        self._registered_total = 0
        self._cancelled_total = 0
        self._completed_total = 0
        self._task_cancel_calls = 0
        self._run_cancel_calls = 0

    @staticmethod
    def _validate_identifier(value: object, *, field_name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ExecutionValidationError(
                f"{field_name} must be a non-empty string",
                details={"field": field_name, "value_type": type(value).__name__},
            )
        if "\x00" in value or "\r" in value or "\n" in value:
            raise ExecutionValidationError(
                f"{field_name} must not contain control characters",
                details={"field": field_name},
            )
        return value

    def register(
        self,
        task_id: str,
        run_id: str,
        token: CancellationToken | None = None,
        *,
        deadline: datetime | None = None,
    ) -> CancellationToken:
        """Register and return the token for *task_id* in *run_id*.

        Re-registering an active task ID returns the existing token so a
        cancellation request cannot be bypassed by a duplicate registration.
        """

        normalized_task_id = self._validate_identifier(task_id, field_name="task_id")
        normalized_run_id = self._validate_identifier(run_id, field_name="run_id")
        if token is not None and not isinstance(token, CancellationToken):
            raise ExecutionValidationError(
                "token must be a CancellationToken or None",
                details={"value_type": type(token).__name__},
            )
        with self._lock:
            existing = self._tokens.get(normalized_task_id)
            if existing is not None:
                if self._task_runs.get(normalized_task_id) != normalized_run_id:
                    raise ExecutionValidationError(
                        f"task {normalized_task_id!r} is already registered to another run",
                        details={
                            "task_id": normalized_task_id,
                            "run_id": normalized_run_id,
                        },
                    )
                return existing
            resolved_token = token or CancellationToken()
            self._tokens[normalized_task_id] = resolved_token
            self._task_runs[normalized_task_id] = normalized_run_id
            self._runs.setdefault(normalized_run_id, set()).add(normalized_task_id)
            self._registered_total += 1

        def record_cancellation(cancelled_token: CancellationToken) -> None:
            del cancelled_token
            with self._lock:
                self._cancelled_total += 1

        resolved_token.add_callback(record_cancellation)
        if deadline is not None:
            resolved_token.cancel_at(
                deadline,
                clock=self._clock,
                sleeper=self._sleeper,
            )
        return resolved_token

    register_task = register

    def get(self, task_id: str) -> CancellationToken | None:
        """Return the active token for *task_id*, or ``None``."""

        normalized = self._validate_identifier(task_id, field_name="task_id")
        with self._lock:
            return self._tokens.get(normalized)

    def get_or_create(self, task_id: str, run_id: str) -> CancellationToken:
        """Return an active token, registering one when necessary."""

        existing = self.get(task_id)
        if existing is not None:
            return existing
        return self.register(task_id, run_id)

    token_for = get

    def __contains__(self, task_id: object) -> bool:
        if not isinstance(task_id, str):
            return False
        with self._lock:
            return task_id in self._tokens

    def __len__(self) -> int:
        with self._lock:
            return len(self._tokens)

    def tasks_for_run(self, run_id: str) -> list[str]:
        """Return active task IDs registered for *run_id*."""

        normalized = self._validate_identifier(run_id, field_name="run_id")
        with self._lock:
            return sorted(self._runs.get(normalized, set()))

    def is_cancelled(self, task_id: str) -> bool:
        """Return whether the registered token for *task_id* is cancelled."""

        token = self.get(task_id)
        return token is not None and token.is_cancelled

    def cancel_task(self, task_id: str, reason: str | None = None) -> bool:
        """Cancel one active task and return whether cancellation transitioned it."""

        normalized = self._validate_identifier(task_id, field_name="task_id")
        with self._lock:
            self._task_cancel_calls += 1
            token = self._tokens.get(normalized)
        if token is None:
            return False
        return token.cancel(reason)

    def cancel_run(self, run_id: str, reason: str | None = None) -> int:
        """Cancel every active task in *run_id* and return the number cancelled."""

        normalized = self._validate_identifier(run_id, field_name="run_id")
        with self._lock:
            self._run_cancel_calls += 1
            task_ids = list(self._runs.get(normalized, set()))
            tokens = [self._tokens[task_id] for task_id in task_ids if task_id in self._tokens]
        return sum(1 for token in tokens if token.cancel(reason))

    def cancel_all(self, reason: str | None = None) -> int:
        """Cancel every active task in the registry and return the count."""

        with self._lock:
            tokens = list(self._tokens.values())
        return sum(1 for token in tokens if token.cancel(reason))

    def cleanup(self, task_id: str, run_id: str | None = None) -> bool:
        """Remove a completed task from the registry and return whether removed."""

        normalized = self._validate_identifier(task_id, field_name="task_id")
        with self._lock:
            if normalized not in self._tokens:
                return False
            if run_id is not None and self._task_runs.get(normalized) != run_id:
                return False
            del self._tokens[normalized]
            run_id = self._task_runs.pop(normalized)
            run_tasks = self._runs.get(run_id)
            if run_tasks is not None:
                run_tasks.discard(normalized)
                if not run_tasks:
                    del self._runs[run_id]
            self._completed_total += 1
            return True

    cleanup_task = cleanup
    complete = cleanup
    unregister = cleanup

    def cleanup_run(self, run_id: str) -> int:
        """Remove every task belonging to *run_id* and return the count removed."""

        normalized = self._validate_identifier(run_id, field_name="run_id")
        with self._lock:
            task_ids = list(self._runs.get(normalized, set()))
        removed = 0
        for task_id in task_ids:
            if self.cleanup(task_id):
                removed += 1
        return removed

    def stats(self) -> CancellationRegistryStats:
        """Return a thread-safe snapshot of registry counters."""

        with self._lock:
            return CancellationRegistryStats(
                registered=self._registered_total,
                active=len(self._tokens),
                cancelled=self._cancelled_total,
                completed=self._completed_total,
                runs=len(self._runs),
                task_cancel_calls=self._task_cancel_calls,
                run_cancel_calls=self._run_cancel_calls,
            )


__all__ = [
    "CancellationCallback",
    "CancellationError",
    "CancellationRegistry",
    "CancellationRegistryStats",
    "CancellationToken",
    "CancelledError",
    "cancel_after",
    "DEFAULT_CANCELLATION_REASON",
    "DEFAULT_DEADLINE_REASON",
    "OperationCancelledError",
    "TaskCancelledError",
    "TaskCancellationError",
    "attach_deadline",
    "cancel_at_deadline",
    "checkpoint",
    "deadline_token",
    "raise_if_cancelled",
    "token_with_deadline",
]

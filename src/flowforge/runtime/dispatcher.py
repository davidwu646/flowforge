from __future__ import annotations

import itertools
import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable

from .executor import CompiledWorkflow, ExecutionResult
from .models import (
    ConfigurationError,
    ConcurrencyLimitError,
    DuplicateRunError,
    ErrorKind,
    LeaseExpiredError,
    LeaseLostError,
    RetryPolicy,
    RunCancelledError,
    RunNotFoundError,
    RunStatus,
    RuntimeEvent,
    RuntimeEventType,
    callable_arity,
    classify_exception,
    emit_event,
    error_text,
    read_clock,
    resolve_clock,
    validate_callable,
)


@dataclass(frozen=True)
class Lease:
    run_id: str
    owner: str
    token: str
    attempt: int
    claimed_at: float
    expires_at: float
    heartbeat_at: float
    lease_id: str = ""

    def __post_init__(self) -> None:
        if not self.run_id or not self.owner or not self.token:
            raise ValueError("lease run_id, owner, and token must be non-empty")
        if self.expires_at < self.claimed_at:
            raise ValueError("lease expires_at must not precede claimed_at")
        if not self.lease_id:
            object.__setattr__(self, "lease_id", f"{self.run_id}:{self.attempt}:{self.token}")

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at

    def remaining(self, now: float) -> float:
        return max(0.0, self.expires_at - now)

    def matches(self, owner: str | None = None, token: str | None = None) -> bool:
        return (owner is None or self.owner == owner) and (token is None or self.token == token)


@dataclass
class RunRecord:
    run_id: str
    workflow: Any
    inputs: dict[str, Any]
    idempotency_key: str | None
    priority: int
    sequence: int
    submitted_at: float
    available_at: float
    max_attempts: int
    timeout: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    status: RunStatus = RunStatus.QUEUED
    attempts: int = 0
    lease: Lease | None = None
    last_lease: Lease | None = None
    result: Any = None
    error: str | None = None
    error_kind: ErrorKind | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    retry_at: float | None = None
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    cancel_requested: bool = False

    @property
    def id(self) -> str:
        return self.run_id

    @property
    def attempt(self) -> int:
        return self.attempts

    @property
    def workflow_id(self) -> str | None:
        if isinstance(self.workflow, CompiledWorkflow):
            return self.workflow.workflow_id
        if isinstance(self.workflow, Mapping):
            return self.workflow.get("workflow_id", self.workflow.get("id"))
        return getattr(self.workflow, "workflow_id", None)

    @property
    def terminal(self) -> bool:
        return self.status.terminal

    @property
    def queued(self) -> bool:
        return self.status in {RunStatus.QUEUED, RunStatus.RETRY_WAIT}

    @property
    def active(self) -> bool:
        return self.status.active

    @property
    def cancelled(self) -> bool:
        return self.cancel_requested or self.status is RunStatus.CANCELLED

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "workflow_id": self.workflow_id,
            "status": self.status.value,
            "priority": self.priority,
            "idempotency_key": self.idempotency_key,
            "attempts": self.attempts,
            "available_at": self.available_at,
            "retry_at": self.retry_at,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "lease": self.lease.lease_id if self.lease else None,
            "error": self.error,
            "error_kind": self.error_kind.value if self.error_kind else None,
            "cancel_requested": self.cancel_requested,
            "metadata": dict(self.metadata),
        }


class RunContext:
    def __init__(
        self,
        dispatcher: RunDispatcher,
        record: RunRecord,
        lease: Lease,
        now: float,
    ) -> None:
        self._dispatcher = dispatcher
        self.record = record
        self.lease = lease
        self.run_id = record.run_id
        self.workflow = record.workflow
        self.inputs = dict(record.inputs)
        self.attempt = record.attempts
        self.priority = record.priority
        self.metadata = dict(record.metadata)
        self.clock = dispatcher.clock
        self.clock_fn = dispatcher.clock
        self.started_at = now
        self.deadline = now + record.timeout if record.timeout is not None else None
        self.cancel_event = record.cancel_event

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise RunCancelledError(f"run {self.run_id!r} was cancelled")

    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - float(self.clock()))

    def check_timeout(self) -> None:
        if self.deadline is not None and float(self.clock()) >= self.deadline:
            raise TimeoutError(f"run {self.run_id!r} exceeded its execution timeout")

    def checkpoint(self) -> None:
        self.check_cancelled()
        self.check_timeout()
        if float(self.clock()) >= self.lease.expires_at:
            raise LeaseExpiredError(f"lease for run {self.run_id!r} expired")

    def heartbeat(self, ttl: float | None = None) -> Lease:
        self.lease = self._dispatcher.heartbeat(self.lease, ttl=ttl)
        return self.lease


ExecutionCallable = Callable[[RunContext], Any]


class RunDispatcher:
    def __init__(
        self,
        executor: Callable[..., Any],
        *,
        clock: Any = None,
        lease_ttl: float = 30.0,
        max_concurrency: int | None = None,
        semaphore: Any = None,
        retry_policy: RetryPolicy | None = None,
        event_callback: Any = None,
        exception_classifier: Any = None,
    ) -> None:
        self._executor = validate_callable(executor, "executor")
        self._clock = resolve_clock(clock)
        self._lease_ttl = self._positive_float(lease_ttl, "lease_ttl")
        if max_concurrency is not None:
            if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
                raise ConfigurationError("max_concurrency must be a positive integer")
        if semaphore is not None and not all(callable(getattr(semaphore, name, None)) for name in ("acquire", "release")):
            raise ConfigurationError("semaphore must expose acquire() and release()")
        self._max_concurrency = max_concurrency
        self._semaphore = semaphore
        self._retry_policy = retry_policy or RetryPolicy()
        self._event_callback = event_callback
        self._exception_classifier = exception_classifier
        self._lock = threading.RLock()
        self._records: dict[str, RunRecord] = {}
        self._idempotency: dict[str, str] = {}
        self._tokens = itertools.count(1)
        self._sequences = itertools.count(1)
        self._in_flight: set[str] = set()
        self._session_tokens = itertools.count(1)

    @staticmethod
    def _positive_float(value: object, name: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ConfigurationError(f"{name} must be a positive number")
        return float(value)

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    @property
    def lease_ttl(self) -> float:
        return self._lease_ttl

    @property
    def max_concurrency(self) -> int | None:
        return self._max_concurrency

    @property
    def priority_queue(self) -> tuple[RunRecord, ...]:
        now = float(self._clock())
        with self._lock:
            eligible = [record for record in self._records.values() if record.queued and record.available_at <= now]
            return tuple(sorted(eligible, key=lambda record: (-record.priority, record.available_at, record.sequence, record.run_id)))

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._retry_policy

    @property
    def in_flight(self) -> int:
        with self._lock:
            return len(self._in_flight)

    @property
    def available_slots(self) -> int | None:
        if self._max_concurrency is None:
            return None
        with self._lock:
            return max(0, self._max_concurrency - len(self._in_flight))

    def _emit(
        self,
        event_type: RuntimeEventType,
        record: RunRecord,
        *,
        now: float | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        emit_event(
            self._event_callback,
            RuntimeEvent(
                event_type=event_type,
                run_id=record.run_id,
                timestamp=float(self._clock() if now is None else now),
                attempt=record.attempts,
                data=dict(data or {}),
            ),
        )

    def submit(
        self,
        workflow: Any,
        *,
        run_id: str | None = None,
        idempotency_key: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        priority: int = 0,
        max_attempts: int | None = None,
        timeout: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> RunRecord:
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ConfigurationError("priority must be an integer")
        if isinstance(max_attempts, bool) or (max_attempts is not None and (not isinstance(max_attempts, int) or max_attempts < 1)):
            raise ConfigurationError("max_attempts must be a positive integer")
        if timeout is not None:
            timeout = self._positive_float(timeout, "timeout")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise ConfigurationError("idempotency_key must be a non-empty string or None")
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise ConfigurationError("run_id must be a non-empty string or None")
        if inputs is not None and not isinstance(inputs, Mapping):
            raise ConfigurationError("inputs must be a mapping")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ConfigurationError("metadata must be a mapping")
        with self._lock:
            if idempotency_key is not None and idempotency_key in self._idempotency:
                return self._records[self._idempotency[idempotency_key]]
            if run_id is not None and run_id in self._records:
                raise DuplicateRunError(f"run {run_id!r} already exists")
            if run_id is None:
                run_id = f"run-{next(self._tokens)}"
            now = read_clock(self._clock)
            record = RunRecord(
                run_id=run_id,
                workflow=workflow,
                inputs=dict(inputs or {}),
                idempotency_key=idempotency_key,
                priority=priority,
                sequence=next(self._sequences),
                submitted_at=now,
                available_at=now,
                max_attempts=max_attempts or self._retry_policy.max_attempts,
                timeout=timeout,
                metadata=dict(metadata or {}),
                created_at=now,
            )
            self._records[run_id] = record
            if idempotency_key is not None:
                self._idempotency[idempotency_key] = run_id
            self._emit(RuntimeEventType.RUN_SUBMITTED, record, now=now, data={"priority": priority})
            return record

    def get(self, run_id: str) -> RunRecord:
        with self._lock:
            try:
                return self._records[run_id]
            except KeyError as exc:
                raise RunNotFoundError(run_id) from exc

    def find_by_idempotency_key(self, key: str) -> RunRecord | None:
        with self._lock:
            run_id = self._idempotency.get(key)
            return self._records.get(run_id) if run_id is not None else None

    def list_runs(self, *, status: RunStatus | str | None = None) -> tuple[RunRecord, ...]:
        wanted = RunStatus(status) if status is not None else None
        with self._lock:
            return tuple(record for record in self._records.values() if wanted is None or record.status is wanted)

    def queued_count(self) -> int:
        with self._lock:
            return sum(record.queued for record in self._records.values())

    def _next_claimable(self, now: float) -> RunRecord | None:
        eligible = [
            record
            for record in self._records.values()
            if record.queued and not record.cancel_event.is_set() and record.available_at <= now
        ]
        if not eligible:
            return None
        return min(eligible, key=lambda record: (-record.priority, record.available_at, record.sequence, record.run_id))

    def _acquire_slot(self) -> bool:
        with self._lock:
            if self._max_concurrency is not None and len(self._in_flight) >= self._max_concurrency:
                return False
            if self._semaphore is not None:
                try:
                    acquired = self._semaphore.acquire(blocking=False)
                except TypeError:
                    acquired = self._semaphore.acquire(False)
                if not acquired:
                    return False
            return True

    def _release_slot(self) -> None:
        if self._semaphore is not None:
            self._semaphore.release()

    def claim(self, owner: str = "worker", *, now: float | None = None, ttl: float | None = None) -> Lease | None:
        if not isinstance(owner, str) or not owner:
            raise ConfigurationError("owner must be a non-empty string")
        now = float(read_clock(self._clock) if now is None else now)
        ttl = self._lease_ttl if ttl is None else self._positive_float(ttl, "ttl")
        with self._lock:
            record = self._next_claimable(now)
            if record is None:
                return None
            if not self._acquire_slot():
                return None
            record.attempts += 1
            token = f"lease-{next(self._session_tokens)}"
            lease = Lease(
                run_id=record.run_id,
                owner=owner,
                token=token,
                attempt=record.attempts,
                claimed_at=now,
                expires_at=now + ttl,
                heartbeat_at=now,
            )
            record.lease = lease
            record.last_lease = lease
            record.status = RunStatus.LEASED
            record.available_at = now
            record.retry_at = None
            record.started_at = record.started_at if record.started_at is not None else now
            self._in_flight.add(record.run_id)
            self._emit(RuntimeEventType.RUN_CLAIMED, record, now=now, data={"owner": owner, "token": token})
            return lease

    def _validate_lease_locked(self, run_id: str, token: str, owner: str | None, now: float) -> tuple[RunRecord, Lease]:
        try:
            record = self._records[run_id]
        except KeyError as exc:
            raise RunNotFoundError(run_id) from exc
        if record.lease is None or record.lease.token != token:
            raise LeaseLostError(f"lease {token!r} is no longer current for run {run_id!r}")
        if owner is not None and record.lease.owner != owner:
            raise LeaseLostError(f"lease {token!r} is owned by another worker")
        if record.cancel_event.is_set():
            raise RunCancelledError(f"run {run_id!r} was cancelled")
        if record.lease.is_expired(now):
            raise LeaseExpiredError(f"lease {token!r} for run {run_id!r} has expired")
        return record, record.lease

    def heartbeat(self, lease: Lease | str, *, token: str | None = None, owner: str | None = None, now: float | None = None, ttl: float | None = None) -> Lease:
        now = float(read_clock(self._clock) if now is None else now)
        ttl = self._lease_ttl if ttl is None else self._positive_float(ttl, "ttl")
        if isinstance(lease, Lease):
            run_id, token, owner = lease.run_id, lease.token, lease.owner if owner is None else owner
        else:
            run_id = lease
            if token is None:
                raise ConfigurationError("token is required when heartbeat receives a run_id")
        with self._lock:
            record, current = self._validate_lease_locked(run_id, token, owner, now)
            renewed = Lease(
                run_id=current.run_id,
                owner=current.owner,
                token=current.token,
                attempt=current.attempt,
                claimed_at=current.claimed_at,
                expires_at=now + ttl,
                heartbeat_at=now,
                lease_id=current.lease_id,
            )
            record.lease = renewed
            return renewed

    def expire_leases(self, *, now: float | None = None) -> tuple[RunRecord, ...]:
        now = float(read_clock(self._clock) if now is None else now)
        expired: list[RunRecord] = []
        with self._lock:
            for record in self._records.values():
                lease = record.lease
                if lease is None or not lease.is_expired(now):
                    continue
                expired.append(record)
                self._emit(RuntimeEventType.LEASE_EXPIRED, record, now=now, data={"owner": lease.owner, "token": lease.token})
                record.lease = None
                self._release_run_slot_locked(record)
                if record.cancel_event.is_set():
                    self._finish_locked(record, RunStatus.CANCELLED, now, error="run cancelled")
                elif record.attempts < record.max_attempts:
                    record.status = RunStatus.QUEUED
                    record.available_at = now
                    record.retry_at = now
                    record.error = "lease expired"
                    record.error_kind = ErrorKind.RETRYABLE
                    self._emit(RuntimeEventType.RUN_RETRY_SCHEDULED, record, now=now, data={"delay": 0.0, "reason": "lease_expired"})
                else:
                    self._finish_locked(record, RunStatus.FAILED, now, error="lease expired", kind=ErrorKind.RETRYABLE)
        return tuple(expired)

    def _release_run_slot_locked(self, record: RunRecord) -> None:
        if record.run_id in self._in_flight:
            self._in_flight.remove(record.run_id)
            self._release_slot()

    def _finish_locked(
        self,
        record: RunRecord,
        status: RunStatus,
        now: float,
        *,
        result: Any = None,
        error: str | None = None,
        kind: ErrorKind | None = None,
    ) -> None:
        record.status = status
        record.result = result
        record.error = error
        record.error_kind = kind
        record.lease = None
        record.finished_at = now
        self._release_run_slot_locked(record)
        event_type = RuntimeEventType.RUN_CANCELLED if status is RunStatus.CANCELLED else RuntimeEventType.RUN_FINISHED
        self._emit(event_type, record, now=now, data={"status": status.value, "error": error})

    def cancel(self, run_id: str, *, reason: str = "cancelled") -> bool:
        now = read_clock(self._clock)
        with self._lock:
            try:
                record = self._records[run_id]
            except KeyError as exc:
                raise RunNotFoundError(run_id) from exc
            if record.terminal:
                return False
            record.cancel_event.set()
            record.cancel_requested = True
            record.error = reason
            if record.status in {RunStatus.QUEUED, RunStatus.RETRY_WAIT}:
                self._finish_locked(record, RunStatus.CANCELLED, now, error=reason, kind=ErrorKind.CANCELLED)
            return True

    def _schedule_retry_locked(self, record: RunRecord, now: float, kind: ErrorKind, message: str) -> bool:
        if kind is not ErrorKind.RETRYABLE or record.attempts >= record.max_attempts:
            return False
        delay = self._retry_policy.delay_for(record.attempts)
        record.status = RunStatus.RETRY_WAIT
        record.available_at = now + delay
        record.retry_at = now + delay
        record.error = message
        record.error_kind = kind
        record.lease = None
        self._release_run_slot_locked(record)
        self._emit(RuntimeEventType.RUN_RETRY_SCHEDULED, record, now=now, data={"delay": delay, "error": message})
        return True

    def _invoke_executor(self, context: RunContext) -> Any:
        arity = callable_arity(self._executor)
        if arity == 0:
            return self._executor()
        return self._executor(context)

    def execute_claimed(self, lease: Lease, *, now: float | None = None) -> RunRecord:
        now = float(read_clock(self._clock) if now is None else now)
        with self._lock:
            record, current = self._validate_lease_locked(lease.run_id, lease.token, lease.owner, now)
            record.status = RunStatus.RUNNING
            record.lease = lease
            self._emit(RuntimeEventType.RUN_STARTED, record, now=now)
        context = RunContext(self, record, lease, now)
        result: Any = None
        failure: BaseException | None = None
        try:
            context.checkpoint()
            result = self._invoke_executor(context)
            if context.is_cancelled():
                raise RunCancelledError(f"run {record.run_id!r} was cancelled")
            if float(self._clock()) >= context.lease.expires_at:
                raise LeaseExpiredError("lease expired during execution")
        except BaseException as exc:
            failure = exc
        finish = float(self._clock())
        with self._lock:
            if record.lease is None or record.lease.token != lease.token:
                return record
            if failure is not None:
                kind = classify_exception(failure, self._exception_classifier)
                message = error_text(failure)
                if record.cancel_event.is_set() or kind is ErrorKind.CANCELLED:
                    self._finish_locked(record, RunStatus.CANCELLED, finish, error=message, kind=ErrorKind.CANCELLED)
                elif isinstance(failure, LeaseExpiredError):
                    self.expire_leases(now=finish)
                elif not self._schedule_retry_locked(record, finish, kind, message):
                    self._finish_locked(record, RunStatus.FAILED, finish, error=message, kind=kind)
                return record
            if record.cancel_event.is_set():
                self._finish_locked(record, RunStatus.CANCELLED, finish, error="run cancelled", kind=ErrorKind.CANCELLED)
                return record
            if isinstance(result, ExecutionResult) and not result.succeeded:
                kind = ErrorKind.FATAL
                if not self._schedule_retry_locked(record, finish, kind, f"execution finished with status {result.status.value}"):
                    self._finish_locked(record, RunStatus.FAILED, finish, result=result, error=f"execution finished with status {result.status.value}", kind=kind)
                return record
            self._finish_locked(record, RunStatus.SUCCEEDED, finish, result=result)
            return record

    def run_once(self, owner: str = "worker", *, now: float | None = None) -> RunRecord | None:
        now = float(read_clock(self._clock) if now is None else now)
        self.expire_leases(now=now)
        lease = self.claim(owner, now=now)
        if lease is None:
            return None
        return self.execute_claimed(lease, now=now)

    def run_pending(self, *, owner: str = "worker", max_runs: int | None = None, now: float | None = None) -> tuple[RunRecord, ...]:
        if max_runs is not None and (isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1):
            raise ConfigurationError("max_runs must be a positive integer or None")
        processed: list[RunRecord] = []
        while max_runs is None or len(processed) < max_runs:
            record = self.run_once(owner, now=now)
            if record is None:
                break
            processed.append(record)
            if now is not None and record.status in {RunStatus.QUEUED, RunStatus.RETRY_WAIT}:
                break
        return tuple(processed)

    def pending_retry_delay(self, run_id: str, *, now: float | None = None) -> float | None:
        now = float(read_clock(self._clock) if now is None else now)
        record = self.get(run_id)
        if record.retry_at is None:
            return None
        return max(0.0, record.retry_at - now)

    def stats(self) -> dict[str, int]:
        with self._lock:
            counts = {status.value: 0 for status in RunStatus}
            for record in self._records.values():
                counts[record.status.value] += 1
            counts["total"] = len(self._records)
            counts["in_flight"] = len(self._in_flight)
            return counts


def submit_run(dispatcher: RunDispatcher, workflow: Any, **kwargs: Any) -> RunRecord:
    return dispatcher.submit(workflow, **kwargs)


def cancel_run(dispatcher: RunDispatcher, run_id: str, *, reason: str = "cancelled") -> bool:
    return dispatcher.cancel(run_id, reason=reason)

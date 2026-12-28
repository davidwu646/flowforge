"""Heartbeat monitoring and graceful worker lifecycle coordination."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from threading import Condition, RLock
from typing import TypeVar

from .errors import HeartbeatLostError, WorkerError, WorkerStoppingError, WorkerValidationError
from .lease import LeaseManager
from .models import (
    DEFAULT_HEARTBEAT_TIMEOUT,
    DEFAULT_SHUTDOWN_TIMEOUT,
    ClockLike,
    Duration,
    HeartbeatRecord,
    ShutdownReport,
    TaskClaim,
    WorkerLease,
    _add_duration,
    _current_time,
    _normalize_duration,
    _normalize_timestamp,
    _require_model,
    _resolve_clock,
    _validate_identifier,
    _validate_int,
)

T = TypeVar("T")


class HeartbeatMonitor:
    """Thread-safe, clock-injectable worker heartbeat registry."""

    def __init__(
        self,
        *,
        timeout: Duration = DEFAULT_HEARTBEAT_TIMEOUT,
        clock: ClockLike | None = None,
    ) -> None:
        self._timeout = _normalize_duration(timeout, field_name="timeout")
        self._clock = _resolve_clock(clock)
        self._lock = RLock()
        self._records: dict[str, HeartbeatRecord] = {}

    @property
    def timeout(self) -> float:
        return self._timeout

    def beat(self, worker_id: str, *, sequence: int | None = None) -> HeartbeatRecord:
        """Record a heartbeat, rejecting replayed or non-monotonic sequences."""
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        if sequence is not None:
            sequence = _validate_int(sequence, field_name="sequence", minimum=1)
        with self._lock:
            previous = self._records.get(worker_id)
            if sequence is None:
                sequence = 1 if previous is None else previous.sequence + 1
            elif previous is not None and sequence <= previous.sequence:
                raise WorkerValidationError(
                    "heartbeat sequence must increase monotonically",
                    details={
                        "field": "sequence",
                        "worker_id": worker_id,
                        "previous_sequence": previous.sequence,
                    },
                )
            now = self._now()
            record = HeartbeatRecord(
                worker_id=worker_id,
                sequence=sequence,
                last_seen_at=now,
                expires_at=_add_duration(now, self._timeout, field_name="timeout"),
            )
            self._records[worker_id] = record
            return record

    def status(self, worker_id: str) -> HeartbeatRecord | None:
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        with self._lock:
            return self._records.get(worker_id)

    def is_alive(self, worker_id: str, *, now: datetime | None = None) -> bool:
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        current = self._now_or(now)
        with self._lock:
            record = self._records.get(worker_id)
        return record is not None and current < record.expires_at

    def require_alive(self, worker_id: str, *, now: datetime | None = None) -> HeartbeatRecord:
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        current = self._now_or(now)
        with self._lock:
            record = self._records.get(worker_id)
        if record is None or current >= record.expires_at:
            raise HeartbeatLostError(worker_id)
        return record

    def lost_workers(self, *, now: datetime | None = None) -> tuple[str, ...]:
        current = self._now_or(now)
        with self._lock:
            return tuple(
                sorted(
                    worker_id
                    for worker_id, record in self._records.items()
                    if current >= record.expires_at
                )
            )

    def prune_lost(self, *, now: datetime | None = None) -> tuple[str, ...]:
        current = self._now_or(now)
        with self._lock:
            lost = sorted(
                worker_id
                for worker_id, record in self._records.items()
                if current >= record.expires_at
            )
            for worker_id in lost:
                del self._records[worker_id]
            return tuple(lost)

    def forget(self, worker_id: str) -> bool:
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        with self._lock:
            return self._records.pop(worker_id, None) is not None

    def _now(self) -> datetime:
        return _current_time(self._clock)

    def _now_or(self, now: datetime | None) -> datetime:
        return self._now() if now is None else _normalize_timestamp(now, field_name="now")


class WorkerRuntime:
    """Coordinate one worker's leases, fenced tasks, heartbeats and shutdown.

    ``shutdown`` stops new acquisition/claims, waits for in-flight tasks until
    the timeout, then releases task bindings and leases. Renewal/heartbeat is
    still allowed while draining, but not after the runtime has fully stopped.
    """

    def __init__(
        self,
        worker_id: str,
        lease_manager: LeaseManager,
        *,
        heartbeat_monitor: HeartbeatMonitor | None = None,
        clock: ClockLike | None = None,
    ) -> None:
        self._worker_id = _validate_identifier(worker_id, field_name="worker_id")
        if not isinstance(lease_manager, LeaseManager):
            raise WorkerValidationError(
                "lease_manager must implement LeaseManager",
                details={"field": "lease_manager", "value_type": type(lease_manager).__name__},
            )
        if heartbeat_monitor is not None and not callable(
            getattr(heartbeat_monitor, "beat", None)
        ):
            raise WorkerValidationError(
                "heartbeat_monitor must provide beat()",
                details={
                    "field": "heartbeat_monitor",
                    "value_type": type(heartbeat_monitor).__name__,
                },
            )
        self._lease_manager = lease_manager
        self._heartbeat_monitor = heartbeat_monitor
        self._clock = _resolve_clock(clock)
        self._condition = Condition(RLock())
        self._leases: dict[str, WorkerLease] = {}
        self._active_tasks: dict[str, TaskClaim] = {}
        self._completed_tasks = 0
        self._stopping = False
        self._stopped = False
        self._shutdown_started = False
        self._last_report: ShutdownReport | None = None

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def is_stopping(self) -> bool:
        with self._condition:
            return self._stopping

    @property
    def is_stopped(self) -> bool:
        with self._condition:
            return self._stopped

    @property
    def in_flight_count(self) -> int:
        with self._condition:
            return len(self._active_tasks)

    def held_leases(self) -> tuple[WorkerLease, ...]:
        with self._condition:
            return tuple(self._leases.values())

    def acquire_lease(self, resource: str, *, ttl: Duration | None = None) -> WorkerLease:
        with self._condition:
            self._ensure_accepting_locked()
            lease = self._lease_manager.acquire(resource, self._worker_id, ttl=ttl)
            self._validate_returned_lease_locked(lease, resource=resource)
            self._leases[lease.resource] = lease
            return lease

    def renew_lease(self, lease: WorkerLease, *, ttl: Duration | None = None) -> WorkerLease:
        with self._condition:
            return self._renew_locked(lease, ttl=ttl)

    def heartbeat(self, lease: WorkerLease, *, ttl: Duration | None = None) -> WorkerLease:
        """Renew *lease* and record a monitored heartbeat."""
        with self._condition:
            renewed = self._renew_locked(lease, ttl=ttl)
            if self._heartbeat_monitor is not None:
                self._heartbeat_monitor.beat(self._worker_id)
            return renewed

    def release_lease(self, lease: WorkerLease) -> bool:
        candidate = _require_model(lease, WorkerLease, "lease")
        with self._condition:
            self._ensure_own_lease_locked(candidate)
            current = self._leases.get(candidate.resource)
            try:
                return self._lease_manager.release(candidate)
            finally:
                if current is not None and current.fencing_token == candidate.fencing_token:
                    self._leases.pop(candidate.resource, None)

    def begin_task(
        self,
        lease: WorkerLease,
        task_id: str,
        *,
        queue_receipt: str | None = None,
    ) -> TaskClaim:
        candidate = _require_model(lease, WorkerLease, "lease")
        with self._condition:
            self._ensure_accepting_locked()
            self._ensure_own_lease_locked(candidate)
            claim = self._lease_manager.claim_task(
                candidate, task_id, queue_receipt=queue_receipt
            )
            if (
                not isinstance(claim, TaskClaim)
                or claim.worker_id != self._worker_id
                or claim.resource != candidate.resource
                or claim.fencing_token != candidate.fencing_token
            ):
                raise WorkerValidationError(
                    "lease manager returned an invalid task claim",
                    details={"field": "claim"},
                )
            self._active_tasks[claim.task_id] = claim
            return claim

    def finish_task(self, claim: TaskClaim) -> bool:
        candidate = _require_model(claim, TaskClaim, "claim")
        with self._condition:
            current = self._active_tasks.get(candidate.task_id)
            if current is None or current != candidate:
                return False
            try:
                return self._lease_manager.release_task(candidate)
            finally:
                self._active_tasks.pop(candidate.task_id, None)
                self._completed_tasks += 1
                self._condition.notify_all()

    def run_task(
        self,
        lease: WorkerLease,
        task_id: str,
        operation: Callable[[TaskClaim], T],
        *,
        queue_receipt: str | None = None,
    ) -> T:
        """Bind and execute one task, always finishing its claim on exit."""
        if not callable(operation):
            raise WorkerValidationError(
                "operation must be callable",
                details={"field": "operation", "value_type": type(operation).__name__},
            )
        claim = self.begin_task(lease, task_id, queue_receipt=queue_receipt)
        primary_error: BaseException | None = None
        try:
            return operation(claim)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            try:
                self.finish_task(claim)
            except BaseException:
                if primary_error is None:
                    raise

    def shutdown(self, timeout: Duration | None = None) -> ShutdownReport:
        """Stop claiming, drain in-flight tasks, then release all leases."""
        timeout_seconds = _normalize_duration(
            DEFAULT_SHUTDOWN_TIMEOUT if timeout is None else timeout,
            field_name="timeout",
            allow_zero=True,
        )
        with self._condition:
            if self._shutdown_started:
                while not self._stopped:
                    self._condition.wait()
                if self._last_report is not None:
                    return self._last_report
            self._shutdown_started = True
            self._stopping = True
            self._condition.notify_all()
            deadline = time.monotonic() + timeout_seconds
            timed_out = False
            while self._active_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self._condition.wait(remaining)
            active_claims = tuple(self._active_tasks.values())
            leases = tuple(self._leases.values())
            self._active_tasks.clear()
            self._leases.clear()

        abandoned = tuple(claim.task_id for claim in active_claims)
        released: list[str] = []
        unreleased: list[str] = []
        for claim in active_claims:
            try:
                self._lease_manager.release_task(claim)
            except WorkerError:
                pass
        for lease in leases:
            try:
                if self._lease_manager.release(lease):
                    released.append(lease.resource)
                else:
                    unreleased.append(lease.resource)
            except WorkerError:
                unreleased.append(lease.resource)

        with self._condition:
            report = ShutdownReport(
                worker_id=self._worker_id,
                released_leases=tuple(released),
                unreleased_leases=tuple(unreleased),
                completed_tasks=self._completed_tasks,
                abandoned_tasks=abandoned,
                timed_out=timed_out,
                stopped_at=self._now(),
            )
            self._last_report = report
            self._stopped = True
            self._condition.notify_all()
            return report

    def _renew_locked(self, lease: WorkerLease, *, ttl: Duration | None) -> WorkerLease:
        candidate = _require_model(lease, WorkerLease, "lease")
        if self._stopped or (self._stopping and not self._active_tasks):
            raise WorkerStoppingError(self._worker_id)
        self._ensure_own_lease_locked(candidate)
        renewed = self._lease_manager.renew(candidate, ttl=ttl)
        self._validate_returned_lease_locked(
            renewed,
            resource=candidate.resource,
            fencing_token=candidate.fencing_token,
        )
        self._leases[renewed.resource] = renewed
        return renewed

    def _ensure_accepting_locked(self) -> None:
        if self._stopping or self._stopped:
            raise WorkerStoppingError(self._worker_id)

    def _ensure_own_lease_locked(self, lease: WorkerLease) -> None:
        if lease.worker_id != self._worker_id:
            raise WorkerValidationError(
                "lease does not belong to this worker",
                details={"field": "lease.worker_id"},
            )

    def _validate_returned_lease_locked(
        self,
        lease: object,
        *,
        resource: str,
        fencing_token: int | None = None,
    ) -> None:
        if not isinstance(lease, WorkerLease):
            raise WorkerValidationError(
                "lease manager returned an invalid lease",
                details={"field": "lease", "value_type": type(lease).__name__},
            )
        if lease.worker_id != self._worker_id or lease.resource != resource:
            raise WorkerValidationError(
                "lease manager returned a mismatched lease", details={"field": "lease"}
            )
        if fencing_token is not None and lease.fencing_token != fencing_token:
            raise WorkerValidationError(
                "lease renewal changed the fencing token",
                details={"field": "lease.fencing_token"},
            )

    def _now(self) -> datetime:
        return _current_time(self._clock)

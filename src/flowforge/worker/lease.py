"""Lease manager protocol and thread-safe in-memory reference implementation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import RLock
from typing import Protocol, runtime_checkable

from .errors import (
    FencingTokenError,
    LeaseConflictError,
    LeaseExpiredError,
    LeaseNotHeldError,
    TaskAlreadyClaimedError,
    WorkerValidationError,
)
from .models import (
    DEFAULT_LEASE_TTL,
    ClockLike,
    Duration,
    TaskClaim,
    WorkerLease,
    _add_duration,
    _current_time,
    _normalize_duration,
    _require_model,
    _resolve_clock,
    _validate_identifier,
    _validate_optional_text,
)


@runtime_checkable
class LeaseManager(Protocol):
    """Port for fenced worker leases and task-claim bindings."""

    def acquire(self, resource: str, worker_id: str, *, ttl: Duration | None = None) -> WorkerLease:
        """Acquire *resource* for *worker_id* or raise a lease conflict."""

    def renew(self, lease: WorkerLease, *, ttl: Duration | None = None) -> WorkerLease:
        """Extend a live lease after validating its fencing token."""

    def release(self, lease: WorkerLease) -> bool:
        """Release a live lease if its fencing token is still current."""

    def validate(self, lease: WorkerLease) -> WorkerLease:
        """Return the active grant or reject an expired/stale token."""

    def claim_task(
        self, lease: WorkerLease, task_id: str, *, queue_receipt: str | None = None
    ) -> TaskClaim:
        """Bind *task_id* to a live lease after fencing validation."""

    def release_task(self, claim: TaskClaim) -> bool:
        """Release a task binding if its lease is still the active owner."""


@dataclass(slots=True)
class _ResourceState:
    last_token: int
    active: WorkerLease | None
    ttl_seconds: float


class InMemoryLeaseManager:
    """Thread-safe reference manager with per-resource monotonic fencing tokens.

    Re-acquiring an unexpired lease as the same worker is idempotent; another
    worker receives a conflict. Tokens never reset, including across release
    and expiry. Every renew/release/claim operation validates owner and token.
    """

    def __init__(
        self,
        *,
        default_ttl: Duration = DEFAULT_LEASE_TTL,
        clock: ClockLike | None = None,
    ) -> None:
        self._default_ttl = _normalize_duration(default_ttl, field_name="default_ttl")
        self._clock = _resolve_clock(clock)
        self._lock = RLock()
        self._resources: dict[str, _ResourceState] = {}
        self._claims: dict[str, TaskClaim] = {}

    @property
    def default_ttl(self) -> timedelta:
        return timedelta(seconds=self._default_ttl)

    def acquire(
        self, resource: str, worker_id: str, *, ttl: Duration | None = None
    ) -> WorkerLease:
        resource = _validate_identifier(resource, field_name="resource")
        worker_id = _validate_identifier(worker_id, field_name="worker_id")
        ttl_seconds = self._default_ttl if ttl is None else _normalize_duration(ttl, field_name="ttl")
        with self._lock:
            now = self._now()
            state = self._resources.setdefault(
                resource, _ResourceState(0, None, self._default_ttl)
            )
            active = state.active
            if active is not None and now < active.expires_at:
                if active.worker_id == worker_id:
                    return active
                raise LeaseConflictError(resource, worker_id=worker_id)
            if active is not None:
                self._drop_claims_locked(resource, active.fencing_token)
            token = state.last_token + 1
            lease = WorkerLease(
                resource=resource,
                worker_id=worker_id,
                fencing_token=token,
                acquired_at=now,
                expires_at=_add_duration(now, ttl_seconds, field_name="ttl"),
            )
            state.last_token = token
            state.active = lease
            state.ttl_seconds = ttl_seconds
            return lease

    def renew(self, lease: WorkerLease, *, ttl: Duration | None = None) -> WorkerLease:
        candidate = _require_model(lease, WorkerLease, "lease")
        ttl_seconds = None if ttl is None else _normalize_duration(ttl, field_name="ttl")
        with self._lock:
            now = self._now()
            active = self._assert_active_locked(candidate, now)
            state = self._resources[candidate.resource]
            effective_ttl = state.ttl_seconds if ttl_seconds is None else ttl_seconds
            renewed = WorkerLease(
                resource=active.resource,
                worker_id=active.worker_id,
                fencing_token=active.fencing_token,
                acquired_at=active.acquired_at,
                expires_at=_add_duration(now, effective_ttl, field_name="ttl"),
            )
            state.active = renewed
            state.ttl_seconds = effective_ttl
            return renewed

    def release(self, lease: WorkerLease) -> bool:
        candidate = _require_model(lease, WorkerLease, "lease")
        with self._lock:
            now = self._now()
            state = self._resources.get(candidate.resource)
            if state is None or state.active is None:
                return False
            self._assert_token_locked(candidate, state.active, now)
            state.active = None
            self._drop_claims_locked(candidate.resource, candidate.fencing_token)
            return True

    def validate(self, lease: WorkerLease) -> WorkerLease:
        candidate = _require_model(lease, WorkerLease, "lease")
        with self._lock:
            return self._assert_active_locked(candidate, self._now())

    def claim_task(
        self,
        lease: WorkerLease,
        task_id: str,
        *,
        queue_receipt: str | None = None,
    ) -> TaskClaim:
        candidate = _require_model(lease, WorkerLease, "lease")
        task_id = _validate_identifier(task_id, field_name="task_id")
        queue_receipt = _validate_optional_text(queue_receipt, field_name="queue_receipt")
        with self._lock:
            now = self._now()
            active = self._assert_active_locked(candidate, now)
            existing = self._claims.get(task_id)
            if existing is not None and self._claim_is_live_locked(existing, now):
                raise TaskAlreadyClaimedError(task_id)
            claim = TaskClaim(
                task_id=task_id,
                resource=active.resource,
                worker_id=active.worker_id,
                fencing_token=active.fencing_token,
                claimed_at=now,
                lease_expires_at=active.expires_at,
                queue_receipt=queue_receipt,
            )
            self._claims[task_id] = claim
            return claim

    def release_task(self, claim: TaskClaim) -> bool:
        candidate = _require_model(claim, TaskClaim, "claim")
        with self._lock:
            now = self._now()
            state = self._resources.get(candidate.resource)
            if state is None or state.active is None:
                raise LeaseNotHeldError(candidate.resource, worker_id=candidate.worker_id)
            active = state.active
            if active.worker_id != candidate.worker_id or active.fencing_token != candidate.fencing_token:
                raise FencingTokenError(
                    candidate.resource,
                    worker_id=candidate.worker_id,
                    fencing_token=candidate.fencing_token,
                )
            if now >= active.expires_at:
                raise LeaseExpiredError(
                    candidate.resource,
                    worker_id=candidate.worker_id,
                    fencing_token=candidate.fencing_token,
                )
            existing = self._claims.get(candidate.task_id)
            if existing is None:
                return False
            if existing != candidate:
                raise FencingTokenError(
                    candidate.resource,
                    worker_id=candidate.worker_id,
                    fencing_token=candidate.fencing_token,
                )
            del self._claims[candidate.task_id]
            return True

    def lease_for(self, resource: str) -> WorkerLease | None:
        """Return the live lease for *resource*, or ``None`` when absent/expired."""
        resource = _validate_identifier(resource, field_name="resource")
        with self._lock:
            state = self._resources.get(resource)
            if state is None or state.active is None or self._now() >= state.active.expires_at:
                return None
            return state.active

    def _now(self) -> datetime:
        return _current_time(self._clock)

    def _assert_active_locked(self, lease: WorkerLease, now: datetime) -> WorkerLease:
        state = self._resources.get(lease.resource)
        if state is None or state.active is None:
            raise LeaseNotHeldError(lease.resource, worker_id=lease.worker_id)
        self._assert_token_locked(lease, state.active, now)
        return state.active

    @staticmethod
    def _assert_token_locked(candidate: WorkerLease, active: WorkerLease, now: datetime) -> None:
        if active.worker_id != candidate.worker_id or active.fencing_token != candidate.fencing_token:
            raise FencingTokenError(
                candidate.resource,
                worker_id=candidate.worker_id,
                fencing_token=candidate.fencing_token,
            )
        if now >= active.expires_at:
            raise LeaseExpiredError(
                candidate.resource,
                worker_id=candidate.worker_id,
                fencing_token=candidate.fencing_token,
            )

    def _claim_is_live_locked(self, claim: TaskClaim, now: datetime) -> bool:
        state = self._resources.get(claim.resource)
        if state is None or state.active is None:
            return False
        active = state.active
        return (
            active.worker_id == claim.worker_id
            and active.fencing_token == claim.fencing_token
            and now < active.expires_at
        )

    def _drop_claims_locked(self, resource: str, fencing_token: int) -> None:
        stale = [
            task_id
            for task_id, claim in self._claims.items()
            if claim.resource == resource and claim.fencing_token == fencing_token
        ]
        for task_id in stale:
            del self._claims[task_id]

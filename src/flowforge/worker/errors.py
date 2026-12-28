"""Structured errors raised by distributed worker lease components."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class WorkerError(FlowForgeError):
    """Base class for worker lease and heartbeat errors."""
    code = "WORKER_ERROR"


class WorkerValidationError(ValidationError, WorkerError):
    """Raised when worker configuration or operation input is invalid."""
    code = "WORKER_VALIDATION_ERROR"


class LeaseError(WorkerError):
    """Base class for worker lease lifecycle failures."""
    code = "WORKER_LEASE_ERROR"


class LeaseConflictError(LeaseError):
    """Raised when another live worker already owns the requested lease."""
    code = "WORKER_LEASE_CONFLICT"

    def __init__(self, resource: str, *, worker_id: str) -> None:
        self.resource, self.worker_id = resource, worker_id
        super().__init__(
            f"Lease for resource {resource!r} is already held",
            details={"resource": resource, "worker_id": worker_id},
        )


class LeaseNotHeldError(LeaseError):
    """Raised when an operation targets a lease that is not currently held."""
    code = "WORKER_LEASE_NOT_HELD"

    def __init__(self, resource: str, *, worker_id: str) -> None:
        self.resource, self.worker_id = resource, worker_id
        super().__init__(
            f"Lease for resource {resource!r} is not currently held",
            details={"resource": resource, "worker_id": worker_id},
        )


class LeaseExpiredError(LeaseError):
    """Raised when an expired lease holder attempts a fenced write."""
    code = "WORKER_LEASE_EXPIRED"

    def __init__(self, resource: str, *, worker_id: str, fencing_token: int) -> None:
        self.resource, self.worker_id = resource, worker_id
        self.fencing_token = fencing_token
        super().__init__(
            f"Lease for resource {resource!r} has expired",
            details={"resource": resource, "worker_id": worker_id, "fencing_token": fencing_token},
        )


class FencingTokenError(LeaseError):
    """Raised when a stale fencing token is rejected by the lease manager."""
    code = "WORKER_FENCING_TOKEN_REJECTED"

    def __init__(self, resource: str, *, worker_id: str, fencing_token: int) -> None:
        self.resource, self.worker_id = resource, worker_id
        self.fencing_token = fencing_token
        super().__init__(
            f"Fencing token {fencing_token} was rejected for resource {resource!r}",
            details={"resource": resource, "worker_id": worker_id, "fencing_token": fencing_token},
        )


class TaskClaimError(WorkerError):
    """Base class for task-claim binding failures."""
    code = "WORKER_TASK_CLAIM_ERROR"


class TaskAlreadyClaimedError(TaskClaimError):
    """Raised when a task is still actively bound to a live worker lease."""
    code = "WORKER_TASK_ALREADY_CLAIMED"

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(
            f"Task {task_id!r} is already claimed by an active lease",
            details={"task_id": task_id},
        )


class HeartbeatError(WorkerError):
    """Base class for worker heartbeat failures."""
    code = "WORKER_HEARTBEAT_ERROR"


class HeartbeatLostError(HeartbeatError):
    """Raised when a worker has no live heartbeat within the allowed timeout."""
    code = "WORKER_HEARTBEAT_LOST"

    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        super().__init__(
            f"Worker {worker_id!r} heartbeat is missing or expired",
            details={"worker_id": worker_id},
        )


class WorkerStoppingError(WorkerError):
    """Raised when a stopping worker is asked to accept new work."""
    code = "WORKER_STOPPING"

    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        super().__init__(
            f"Worker {worker_id!r} is stopping and cannot accept new work",
            details={"worker_id": worker_id},
        )


__all__ = [
    "FencingTokenError",
    "HeartbeatError",
    "HeartbeatLostError",
    "LeaseConflictError",
    "LeaseError",
    "LeaseExpiredError",
    "LeaseNotHeldError",
    "TaskAlreadyClaimedError",
    "TaskClaimError",
    "WorkerError",
    "WorkerStoppingError",
    "WorkerValidationError",
]

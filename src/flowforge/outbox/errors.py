"""Structured errors for the transactional outbox package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class OutboxError(FlowForgeError):
    """Base class for transactional outbox failures."""

    code = "OUTBOX_ERROR"


class OutboxValidationError(ValidationError, OutboxError):
    """Raised when an outbox model or operation receives invalid input."""

    code = "OUTBOX_VALIDATION_ERROR"


class OutboxSerializationError(OutboxError):
    """Raised when outbox data cannot be serialized or deserialized safely."""

    code = "OUTBOX_SERIALIZATION_ERROR"


class OutboxSnapshotError(OutboxSerializationError):
    """Raised when an outbox JSON snapshot has an invalid envelope."""

    code = "OUTBOX_SNAPSHOT_ERROR"


class OutboxConflictError(OutboxError):
    """Base class for outbox state and uniqueness conflicts."""

    code = "OUTBOX_CONFLICT"


class OutboxDuplicateMessageError(OutboxConflictError):
    """Raised when a message ID already exists with different content."""

    code = "OUTBOX_DUPLICATE_MESSAGE"

    def __init__(self, message_id: str) -> None:
        self.message_id = message_id
        super().__init__(
            f"Outbox message {message_id!r} already exists",
            details={"message_id": message_id},
        )


class OutboxIdempotencyConflictError(OutboxConflictError):
    """Raised when an idempotency key is reused for a different event."""

    code = "OUTBOX_IDEMPOTENCY_CONFLICT"

    def __init__(self, idempotency_key: str, existing_message_id: str) -> None:
        self.idempotency_key = idempotency_key
        self.existing_message_id = existing_message_id
        super().__init__(
            f"Outbox idempotency key {idempotency_key!r} is already bound to "
            f"message {existing_message_id!r}",
            details={
                "idempotency_key": idempotency_key,
                "existing_message_id": existing_message_id,
            },
        )


class OutboxNotFoundError(OutboxError):
    """Raised when an operation targets an unknown outbox message."""

    code = "OUTBOX_NOT_FOUND"

    def __init__(self, message_id: str) -> None:
        self.message_id = message_id
        super().__init__(
            f"Outbox message {message_id!r} was not found",
            details={"message_id": message_id},
        )


class OutboxStateError(OutboxConflictError):
    """Raised when a message state does not allow the requested transition."""

    code = "OUTBOX_INVALID_STATE"

    def __init__(
        self,
        message_id: str,
        state: object,
        operation: str,
    ) -> None:
        self.message_id = message_id
        self.state = str(state)
        self.operation = operation
        super().__init__(
            f"Cannot {operation} outbox message {message_id!r} in state {self.state!r}",
            details={
                "message_id": message_id,
                "state": self.state,
                "operation": operation,
            },
        )


class OutboxFencingError(OutboxConflictError):
    """Raised when a worker presents a stale fencing token or owner identity."""

    code = "OUTBOX_FENCING_ERROR"

    def __init__(
        self,
        message_id: str,
        *,
        expected: int,
        actual: int | None,
        reason: str = "stale_fencing_token",
        worker_id: str | None = None,
    ) -> None:
        self.message_id = message_id
        self.expected = expected
        self.actual = actual
        self.reason = reason
        self.worker_id = worker_id
        super().__init__(
            f"Outbox message {message_id!r} rejected fencing token {actual!r} "
            f"(current token {expected})",
            details={
                "message_id": message_id,
                "expected_fencing_token": expected,
                "actual_fencing_token": actual,
                "reason": reason,
                "worker_id": worker_id,
            },
        )


class OutboxLeaseExpiredError(OutboxConflictError):
    """Raised when a claim lease expired before its result was recorded."""

    code = "OUTBOX_LEASE_EXPIRED"

    def __init__(
        self,
        message_id: str,
        *,
        worker_id: str | None,
        fencing_token: int,
    ) -> None:
        self.message_id = message_id
        self.worker_id = worker_id
        self.fencing_token = fencing_token
        super().__init__(
            f"Outbox claim lease for message {message_id!r} has expired",
            details={
                "message_id": message_id,
                "worker_id": worker_id,
                "fencing_token": fencing_token,
            },
        )


class PublisherError(OutboxError, RuntimeError):
    """Raised by a publisher to report a delivery failure."""

    code = "OUTBOX_PUBLISH_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)


OutboxPublishError = PublisherError
MessageNotFoundError = OutboxNotFoundError
IdempotencyConflictError = OutboxIdempotencyConflictError
OutboxLeaseError = OutboxLeaseExpiredError
StaleFencingTokenError = OutboxFencingError

__all__ = [
    "IdempotencyConflictError",
    "MessageNotFoundError",
    "OutboxConflictError",
    "OutboxDuplicateMessageError",
    "OutboxError",
    "OutboxFencingError",
    "OutboxIdempotencyConflictError",
    "OutboxLeaseError",
    "OutboxLeaseExpiredError",
    "OutboxNotFoundError",
    "OutboxPublishError",
    "OutboxSerializationError",
    "OutboxSnapshotError",
    "OutboxStateError",
    "OutboxValidationError",
    "PublisherError",
    "StaleFencingTokenError",
]

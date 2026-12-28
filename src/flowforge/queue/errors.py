"""Structured errors raised by FlowForge task queue components."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class QueueError(FlowForgeError):
    """Base class for all task queue errors."""

    code = "QUEUE_ERROR"


class QueueValidationError(ValidationError, QueueError):
    """Raised when queue configuration or task input is invalid."""

    code = "QUEUE_VALIDATION_ERROR"


class DeadLetterNotFoundError(QueueError):
    """Raised when a dead-letter operation targets an unknown entry."""

    code = "DEAD_LETTER_NOT_FOUND"

    def __init__(self, letter_id: str) -> None:
        self.letter_id = letter_id
        super().__init__(
            f"Dead letter {letter_id!r} was not found",
            details={"letter_id": letter_id},
        )


class QueueBackendError(QueueError):
    """Raised when an underlying queue backend operation fails.

    Messages and details intentionally include only the operation name and
    exception type. Raw backend exceptions can contain connection URLs,
    credentials, or payload fragments and are never copied into the error.
    """

    code = "QUEUE_BACKEND_ERROR"

    def __init__(self, operation: str, *, error_type: str) -> None:
        self.operation = operation
        self.error_type = error_type
        super().__init__(
            f"Queue backend operation {operation!r} failed ({error_type})",
            details={"operation": operation, "error_type": error_type},
        )


__all__ = [
    "DeadLetterNotFoundError",
    "QueueBackendError",
    "QueueError",
    "QueueValidationError",
]

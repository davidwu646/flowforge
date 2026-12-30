"""Structured errors for FlowForge human-in-the-loop approvals."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class ApprovalError(FlowForgeError):
    """Base class for approval and escalation failures."""

    code = "APPROVAL_ERROR"


class ApprovalValidationError(ValidationError, ApprovalError):
    """Raised when approval models, policies, or filters are invalid."""

    code = "APPROVAL_VALIDATION_ERROR"


class ApprovalNotFoundError(ApprovalError):
    """Raised when an approval request cannot be found."""

    code = "APPROVAL_NOT_FOUND"

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        super().__init__(
            f"Approval request {request_id!r} was not found",
            details={"request_id": request_id},
        )


class ApprovalAuthorizationError(ApprovalError):
    """Raised when an actor is not allowed to act on an approval request."""

    code = "APPROVAL_AUTHORIZATION_DENIED"

    def __init__(
        self,
        message: str,
        *,
        request_id: str | None = None,
        actor: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.request_id = request_id
        self.actor = actor
        payload: dict[str, Any] = {}
        if request_id is not None:
            payload["request_id"] = request_id
        if actor is not None:
            payload["actor"] = actor
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class ApprovalStateError(ApprovalError):
    """Raised when an operation is invalid for the request's current state."""

    code = "APPROVAL_INVALID_STATE"

    def __init__(
        self,
        request_id: str,
        *,
        state: str,
        operation: str,
    ) -> None:
        self.request_id = request_id
        self.state = state
        self.operation = operation
        super().__init__(
            f"Cannot {operation} approval request {request_id!r} in state {state!r}",
            details={
                "request_id": request_id,
                "state": state,
                "operation": operation,
            },
        )


class ApprovalDecisionError(ApprovalError):
    """Base class for rejected approval decisions."""

    code = "APPROVAL_DECISION_ERROR"


class DuplicateDecisionError(ApprovalDecisionError):
    """Raised when change-of-mind is disabled for an existing decision."""

    code = "APPROVAL_DUPLICATE_DECISION"

    def __init__(
        self,
        request_id: str,
        *,
        approver: str,
        existing_verdict: str,
        new_verdict: str,
    ) -> None:
        self.request_id = request_id
        self.approver = approver
        self.existing_verdict = existing_verdict
        self.new_verdict = new_verdict
        super().__init__(
            f"Approver {approver!r} already decided {request_id!r}; "
            "change of mind is disabled",
            details={
                "request_id": request_id,
                "approver": approver,
                "existing_verdict": existing_verdict,
                "new_verdict": new_verdict,
            },
        )


class ApprovalConflictError(ApprovalError):
    """Raised when a request conflicts with an existing record."""

    code = "APPROVAL_CONFLICT"


class ApprovalIdempotencyConflictError(ApprovalConflictError):
    """Raised when an idempotency key is reused with different request data."""

    code = "APPROVAL_IDEMPOTENCY_CONFLICT"

    def __init__(self, idempotency_key: str) -> None:
        self.idempotency_key = idempotency_key
        super().__init__(
            f"Idempotency key {idempotency_key!r} was reused with different data",
            details={"idempotency_key": idempotency_key},
        )


class ApprovalVersionConflictError(ApprovalConflictError):
    """Raised when an optimistic version check fails."""

    code = "APPROVAL_VERSION_CONFLICT"

    def __init__(
        self,
        request_id: str,
        *,
        expected_version: int,
        actual_version: int,
    ) -> None:
        self.request_id = request_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Approval request {request_id!r} changed concurrently",
            details={
                "request_id": request_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


class EscalationError(ApprovalError):
    """Base class for approval escalation failures."""

    code = "APPROVAL_ESCALATION_ERROR"


class EscalationValidationError(ApprovalValidationError, EscalationError):
    """Raised when escalation or delegation configuration is invalid."""

    code = "APPROVAL_ESCALATION_VALIDATION_ERROR"


ApprovalPolicyError = ApprovalValidationError
InvalidApprovalStateError = ApprovalStateError
UnauthorizedApproverError = ApprovalAuthorizationError
RequestNotFoundError = ApprovalNotFoundError


__all__ = [
    "ApprovalAuthorizationError",
    "ApprovalConflictError",
    "ApprovalDecisionError",
    "ApprovalError",
    "ApprovalIdempotencyConflictError",
    "ApprovalNotFoundError",
    "ApprovalPolicyError",
    "ApprovalStateError",
    "ApprovalValidationError",
    "ApprovalVersionConflictError",
    "DuplicateDecisionError",
    "EscalationError",
    "EscalationValidationError",
    "InvalidApprovalStateError",
    "RequestNotFoundError",
    "UnauthorizedApproverError",
]

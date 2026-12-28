"""Structured errors for API protection primitives."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class ApiProtectionError(FlowForgeError):
    """Base class for API rate-limiting and idempotency errors."""

    code = "API_PROTECTION_ERROR"


class ApiProtectionValidationError(ValidationError, ApiProtectionError):
    """Raised when an API protection primitive receives invalid input."""

    code = "API_PROTECTION_VALIDATION_ERROR"


class RateLimitValidationError(ApiProtectionValidationError):
    """Raised when rate-limiter configuration or arguments are invalid."""

    code = "RATE_LIMIT_VALIDATION_ERROR"


class IdempotencyError(ApiProtectionError):
    """Base class for idempotency-key state-machine errors."""

    code = "IDEMPOTENCY_ERROR"


class IdempotencyValidationError(ApiProtectionValidationError, IdempotencyError):
    """Raised when idempotency configuration, keys, or values are invalid."""

    code = "IDEMPOTENCY_VALIDATION_ERROR"


class IdempotencyLeaseError(IdempotencyError):
    """Raised when a lease cannot mutate an idempotency record."""

    code = "IDEMPOTENCY_LEASE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        payload: dict[str, Any] = {"reason": reason}
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)

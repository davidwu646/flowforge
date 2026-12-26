"""Structured application errors mapped to HTTP status codes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class ApplicationError(FlowForgeError):
    """Base class for errors raised by the application service and adapters."""

    code = "APPLICATION_ERROR"
    status_code = 500

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
        status_code: int | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        super().__init__(message, details=details)


class BadRequestError(ApplicationError):
    """Raised when a request is rejected with HTTP 400 and a reason."""

    code = "BAD_REQUEST"
    status_code = 400


class NotFoundError(ApplicationError):
    """Raised when a requested workflow or run does not exist."""

    code = "NOT_FOUND"
    status_code = 404

    def __init__(
        self,
        resource: str,
        resource_id: str | None = None,
        *,
        message: str | None = None,
    ) -> None:
        if resource_id is None:
            resolved_message = message or resource
            resolved_details: dict[str, Any] = {}
        else:
            resolved_message = message or f"{resource} {resource_id!r} was not found"
            resolved_details = {"resource": resource, "id": resource_id}
        super().__init__(
            resolved_message,
            details=resolved_details,
        )


class ConflictError(ApplicationError):
    """Raised when an operation conflicts with existing state or a version."""

    code = "CONFLICT"
    status_code = 409

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class ValidationError(ApplicationError):
    """Raised when a request or workflow fails validation."""

    code = "VALIDATION_ERROR"
    status_code = 422

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


ApplicationValidationError = ValidationError
AppValidationError = ValidationError

__all__ = [
    "ApplicationError",
    "ApplicationValidationError",
    "AppValidationError",
    "BadRequestError",
    "ConflictError",
    "NotFoundError",
    "ValidationError",
]

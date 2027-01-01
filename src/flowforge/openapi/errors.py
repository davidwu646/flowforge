"""Structured errors for the FlowForge OpenAPI 3.1 package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class OpenApiError(FlowForgeError):
    """Base class for OpenAPI builder, schema, and document errors."""

    code = "OPENAPI_ERROR"


class OpenApiValidationError(OpenApiError, ValueError):
    """Raised when OpenAPI input fails validation at a JSON-pointer-like path."""

    code = "OPENAPI_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        path: str = "$",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = path
        payload = dict(details) if details is not None else {}
        payload.setdefault("path", path)
        super().__init__(message, details=payload)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation including the error path."""

        payload = super().to_dict()
        payload["path"] = self.path
        return payload


class InvalidOperationError(OpenApiValidationError):
    """Raised when an operation definition is malformed."""

    code = "INVALID_OPERATION"


class InvalidSchemaError(OpenApiValidationError):
    """Raised when a JSON Schema subset definition is malformed."""

    code = "INVALID_SCHEMA"


class InvalidParameterError(OpenApiValidationError):
    """Raised when a parameter definition or path binding is invalid."""

    code = "INVALID_PARAMETER"


class InvalidSecuritySchemeError(OpenApiValidationError):
    """Raised when a security scheme definition is malformed."""

    code = "INVALID_SECURITY_SCHEME"


class DuplicateOperationIdError(OpenApiError):
    """Raised when two operations share the same operationId."""

    code = "DUPLICATE_OPERATION_ID"

    def __init__(
        self,
        operation_id: str,
        *,
        path: str | None = None,
        method: str | None = None,
        existing_method: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.operation_id = operation_id
        self.path = path
        self.method = method
        payload = dict(details) if details is not None else {}
        payload.setdefault("operation_id", operation_id)
        if path is not None:
            payload.setdefault("path", path)
        if method is not None:
            payload.setdefault("method", method)
        if existing_method is not None:
            payload.setdefault("existing_method", existing_method)
        super().__init__(f"Duplicate operationId {operation_id!r}", details=payload)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        if self.path is not None:
            payload["path"] = self.path
        return payload


class DuplicatePathError(OpenApiError):
    """Raised when a path and HTTP method are registered more than once."""

    code = "DUPLICATE_PATH"

    def __init__(
        self,
        path: str,
        method: str,
        *,
        operation_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = path
        self.method = method
        payload = dict(details) if details is not None else {}
        payload.setdefault("path", path)
        payload.setdefault("method", method)
        if operation_id is not None:
            payload.setdefault("operation_id", operation_id)
        super().__init__(
            f"Duplicate operation for {method.upper()} {path}",
            details=payload,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload["path"] = self.path
        return payload


DuplicateOperationError = DuplicateOperationIdError
DuplicateOperationPathError = DuplicatePathError
ValidationError = OpenApiValidationError


__all__ = [
    "DuplicateOperationError",
    "DuplicateOperationIdError",
    "DuplicateOperationPathError",
    "DuplicatePathError",
    "InvalidOperationError",
    "InvalidParameterError",
    "InvalidSchemaError",
    "InvalidSecuritySchemeError",
    "OpenApiError",
    "OpenApiValidationError",
    "ValidationError",
]

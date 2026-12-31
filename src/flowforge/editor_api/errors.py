"""Structured errors raised by the visual editor HTTP API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class EditorApiError(Exception):
    """Base class for editor API failures with stable HTTP metadata."""

    code = "EDITOR_API_ERROR"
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
        self.message = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


class BadRequest(EditorApiError):
    """Raised for malformed requests such as invalid JSON or headers."""

    code = "BAD_REQUEST"
    status_code = 400


class Forbidden(EditorApiError):
    """Raised when the injected authorizer rejects an action."""

    code = "FORBIDDEN"
    status_code = 403


class NotFound(EditorApiError):
    """Raised when an editor document does not exist."""

    code = "EDITOR_DOCUMENT_NOT_FOUND"
    status_code = 404

    def __init__(self, document_id: str, *, message: str | None = None) -> None:
        self.document_id = document_id
        super().__init__(
            message or f"Editor document {document_id!r} was not found",
            details={"resource": "editor_document", "id": document_id},
        )


class Conflict(EditorApiError):
    """Raised for duplicate resources, version conflicts, or invalid state transitions."""

    code = "CONFLICT"
    status_code = 409


class ValidationError(EditorApiError):
    """Raised when a well-formed request violates editor API semantics."""

    code = "VALIDATION_ERROR"
    status_code = 422


def version_conflict(
    document_id: str,
    expected_version: int,
    actual_version: int,
) -> Conflict:
    """Build a standard optimistic-lock conflict."""

    return Conflict(
        f"Document {document_id!r} is at version {actual_version}, not {expected_version}",
        code="VERSION_CONFLICT",
        details={
            "resource": "editor_document",
            "id": document_id,
            "expected_version": expected_version,
            "actual_version": actual_version,
        },
    )


__all__ = [
    "BadRequest",
    "Conflict",
    "EditorApiError",
    "Forbidden",
    "NotFound",
    "ValidationError",
    "version_conflict",
]

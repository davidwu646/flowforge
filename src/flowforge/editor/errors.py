"""Structured exception hierarchy for the FlowForge editor package."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any


class EditorError(Exception):
    """Base class for all editor document and geometry errors."""

    code = "EDITOR_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.details: Mapping[str, Any] = MappingProxyType(
            dict(details) if details is not None else {}
        )
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this error."""

        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


class EditorValidationError(EditorError, ValueError):
    """Raised when editor data or an editor operation is invalid."""

    code = "EDITOR_VALIDATION_ERROR"


class EditorLayoutError(EditorValidationError):
    """Raised when a document cannot be laid out, for example when it has a cycle."""

    code = "EDITOR_LAYOUT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        cycle_nodes: tuple[str, ...] | list[str] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        normalized = tuple(cycle_nodes)
        payload = dict(details) if details is not None else {}
        if normalized:
            payload.setdefault("cycle_nodes", list(normalized))
        self.cycle_nodes = normalized
        super().__init__(message, details=payload)


class EditorNotFoundError(EditorError, LookupError):
    """Raised when a document update targets a missing entity."""

    code = "EDITOR_NOT_FOUND"

    def __init__(
        self,
        resource: str,
        identifier: object,
        *,
        operation: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.resource = resource
        self.identifier = identifier
        self.operation = operation
        payload: dict[str, Any] = {
            "resource": resource,
            "identifier": identifier if isinstance(identifier, str) else repr(identifier),
        }
        if operation is not None:
            payload["operation"] = operation
        if details:
            payload.update(details)
        suffix = f" during {operation}" if operation else ""
        super().__init__(
            f"{resource} {identifier!r} was not found{suffix}",
            details=payload,
        )


class EditorDuplicateError(EditorValidationError):
    """Raised when an identifier or connection is declared more than once."""

    code = "EDITOR_DUPLICATE"

    def __init__(
        self,
        kind: str,
        identifier: object,
        *,
        first_index: int | None = None,
        duplicate_index: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.kind = kind
        self.identifier = identifier
        self.first_index = first_index
        self.duplicate_index = duplicate_index
        payload: dict[str, Any] = {
            "kind": kind,
            "identifier": identifier if isinstance(identifier, str) else repr(identifier),
        }
        if first_index is not None:
            payload["first_index"] = first_index
        if duplicate_index is not None:
            payload["duplicate_index"] = duplicate_index
        if details:
            payload.update(details)
        indexes = ""
        if first_index is not None and duplicate_index is not None:
            indexes = f" at index {duplicate_index} (first at {first_index})"
        super().__init__(
            f"Duplicate {kind} {identifier!r}{indexes}",
            details=payload,
        )


class EditorSerializationError(EditorValidationError):
    """Raised when an editor payload cannot be serialized or deserialized."""

    code = "EDITOR_SERIALIZATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = path
        payload = dict(details) if details is not None else {}
        rendered = message
        if path is not None:
            payload["path"] = path
            if f"at {path}" not in message:
                rendered = f"{message} at {path}"
        super().__init__(rendered, details=payload)


class EditorOperationError(EditorValidationError):
    """Raised when an editor command, history transition, or patch fails."""

    code = "EDITOR_OPERATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.operation = operation
        payload = dict(details) if details is not None else {}
        if operation is not None:
            payload.setdefault("operation", operation)
        super().__init__(message, details=payload)


class EditorPatchConflictError(EditorOperationError):
    """Raised when a document patch no longer matches the target version."""

    code = "EDITOR_PATCH_CONFLICT"

    def __init__(
        self,
        *,
        expected_version: int,
        actual_version: int,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        payload = dict(details) if details is not None else {}
        payload.update(
            {"expected_version": expected_version, "actual_version": actual_version}
        )
        super().__init__(
            f"Patch expects document version {expected_version}, "
            f"but current version is {actual_version}",
            operation="apply_patch",
            details=payload,
        )


__all__ = [
    "EditorDuplicateError",
    "EditorError",
    "EditorLayoutError",
    "EditorNotFoundError",
    "EditorOperationError",
    "EditorPatchConflictError",
    "EditorSerializationError",
    "EditorValidationError",
]

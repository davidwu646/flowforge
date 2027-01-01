"""Structured errors for FlowForge human-task forms."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


@dataclass(frozen=True, slots=True)
class FieldError:
    """One field-level validation failure."""

    field: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-compatible representation."""

        return {"field": self.field, "code": self.code, "message": self.message}


class FormError(FlowForgeError):
    """Base class for all form, task, and assignment failures."""

    code = "FORM_ERROR"


class FormSchemaError(ValidationError, FormError):
    """Raised when a form field or schema definition is invalid."""

    code = "FORM_SCHEMA_INVALID"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        payload: dict[str, Any] = {}
        if field is not None:
            payload["field"] = field
        if reason is not None:
            payload["reason"] = reason
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class ComputedFieldError(FormError):
    """Raised when a computed field expression cannot be evaluated."""

    code = "FORM_COMPUTED_FIELD_ERROR"

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(message, details={"field": field})


class InvalidFieldError(FormSchemaError):
    """Raised when a single form field declaration is invalid."""

    code = "FORM_FIELD_INVALID"


class FormValidationError(ValidationError, FormError):
    """Base class for submission validation failures."""

    code = "FORM_VALIDATION_FAILED"

    def __init__(
        self,
        message: str,
        errors: Iterable[FieldError] = (),
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.errors: tuple[FieldError, ...] = tuple(errors)
        payload: dict[str, Any] = {
            "errors": [error.to_dict() for error in self.errors]
        }
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)

    @property
    def field_errors(self) -> tuple[FieldError, ...]:
        """Alias for :attr:`errors`."""

        return self.errors

    def errors_for(self, field: str) -> tuple[FieldError, ...]:
        """Return all errors attached to one field."""

        return tuple(error for error in self.errors if error.field == field)


class SubmissionValidationError(FormValidationError):
    """Raised when a complete submission fails validation."""

    code = "FORM_SUBMISSION_INVALID"


class SubmissionStateError(FormError):
    """Raised when a task operation is illegal in its current state."""

    code = "FORM_INVALID_STATE"

    def __init__(
        self,
        task_id: str,
        *,
        state: str,
        operation: str,
        message: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.state = state
        self.operation = operation
        super().__init__(
            message
            or f"Cannot {operation} form task {task_id!r} in state {state!r}",
            details={"task_id": task_id, "state": state, "operation": operation},
        )


class SubmissionImmutableError(SubmissionStateError):
    """Raised when a caller tries to change a submitted task's values."""

    code = "FORM_SUBMISSION_IMMUTABLE"


class AssignmentError(FormError):
    """Base class for task assignment, claim, and delegation failures."""

    code = "FORM_ASSIGNMENT_ERROR"


class AssignmentValidationError(ValidationError, AssignmentError):
    """Raised when an assignee, group, or delegation target is malformed."""

    code = "FORM_ASSIGNMENT_INVALID"


class AssignmentConflictError(AssignmentError):
    """Raised when an assignment cannot be changed or claimed."""

    code = "FORM_ASSIGNMENT_CONFLICT"

    def __init__(
        self,
        task_id: str,
        *,
        actor: str,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.task_id = task_id
        self.actor = actor
        self.reason = reason
        payload: dict[str, Any] = {
            "task_id": task_id,
            "actor": actor,
            "reason": reason,
        }
        if details is not None:
            payload.update(details)
        super().__init__(
            f"Assignment conflict for form task {task_id!r}: {reason}",
            details=payload,
        )


class FormNotFoundError(FormError):
    """Base class for missing schemas and tasks."""

    code = "FORM_NOT_FOUND"


class FormSchemaNotFoundError(FormNotFoundError):
    """Raised when a form schema id or version is not registered."""

    code = "FORM_SCHEMA_NOT_FOUND"

    def __init__(self, schema_id: str, *, version: int | None = None) -> None:
        self.schema_id = schema_id
        self.version = version
        suffix = f" version {version}" if version is not None else ""
        super().__init__(
            f"Form schema {schema_id!r}{suffix} was not found",
            details={"schema_id": schema_id, "version": version},
        )


class FormTaskNotFoundError(FormNotFoundError):
    """Raised when a form task id is not registered."""

    code = "FORM_TASK_NOT_FOUND"

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(
            f"Form task {task_id!r} was not found",
            details={"task_id": task_id},
        )


class FormStateError(FormError):
    """Raised when exported service state is malformed or incompatible."""

    code = "FORM_STATE_INVALID"

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        field: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.field = field
        payload: dict[str, Any] = {}
        if reason is not None:
            payload["reason"] = reason
        if field is not None:
            payload["field"] = field
        if details is not None:
            payload.update(details)
        super().__init__(message, details=MappingProxyType(payload))


__all__ = [
    "AssignmentConflictError",
    "AssignmentError",
    "AssignmentValidationError",
    "ComputedFieldError",
    "FieldError",
    "FormError",
    "FormNotFoundError",
    "FormSchemaError",
    "FormSchemaNotFoundError",
    "FormStateError",
    "FormTaskNotFoundError",
    "FormValidationError",
    "InvalidFieldError",
    "SubmissionImmutableError",
    "SubmissionStateError",
    "SubmissionValidationError",
]

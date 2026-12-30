"""Structured errors raised by workflow template management and instantiation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class TemplateError(FlowForgeError):
    """Base class for template model, registry, and instantiation failures."""

    code = "TEMPLATE_ERROR"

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
        payload: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            payload.setdefault("field", field)
        if reason is not None:
            payload.setdefault("reason", reason)
        super().__init__(message, details=payload)


class TemplateValidationError(ValidationError, TemplateError):
    """Raised when a template definition, parameter, or query is invalid."""

    code = "TEMPLATE_VALIDATION_ERROR"


class TemplatePlaceholderError(TemplateValidationError):
    """Raised for unknown or malformed ``{{param.name}}`` placeholders."""

    code = "TEMPLATE_PLACEHOLDER_ERROR"

    def __init__(
        self,
        placeholder: str,
        *,
        path: str | None = None,
        reason: str = "unknown_placeholder",
    ) -> None:
        self.placeholder = placeholder
        self.path = path
        payload: dict[str, Any] = {"placeholder": placeholder}
        if path is not None:
            payload["path"] = path
        super().__init__(
            f"Invalid template placeholder {placeholder!r}"
            + (f" at {path}" if path is not None else ""),
            field="definition",
            reason=reason,
            details=payload,
        )


class TemplateNotFoundError(TemplateError):
    """Raised when a template ID or requested version does not exist."""

    code = "TEMPLATE_NOT_FOUND"

    def __init__(
        self,
        template_id: str,
        version: str | None = None,
        *,
        reason: str = "not_found",
    ) -> None:
        self.template_id = template_id
        self.version = version
        payload: dict[str, Any] = {"template_id": template_id}
        if version is not None:
            payload["version"] = version
        if version is None:
            message = f"Workflow template {template_id!r} was not found"
        else:
            message = (
                f"Workflow template {template_id!r} version {version!r} was not found"
            )
        super().__init__(message, reason=reason, details=payload)


class TemplateVersionNotFoundError(TemplateNotFoundError):
    """Raised when a specific template version is unavailable."""

    code = "TEMPLATE_VERSION_NOT_FOUND"

    def __init__(
        self,
        template_id: str,
        version: str,
        *,
        reason: str = "version_not_found",
    ) -> None:
        super().__init__(template_id, version, reason=reason)


class TemplateConflictError(TemplateError):
    """Raised when an immutable ID/version is republished with a new definition."""

    code = "TEMPLATE_VERSION_CONFLICT"

    def __init__(
        self,
        template_id: str,
        version: str,
        *,
        existing_checksum: str,
        new_checksum: str,
    ) -> None:
        self.template_id = template_id
        self.version = version
        self.existing_checksum = existing_checksum
        self.new_checksum = new_checksum
        super().__init__(
            f"Workflow template {template_id!r} version {version!r} already exists "
            "with a different definition checksum",
            reason="checksum_conflict",
            details={
                "template_id": template_id,
                "version": version,
                "existing_checksum": existing_checksum,
                "new_checksum": new_checksum,
            },
        )


class TemplateDeletionError(TemplateError):
    """Raised when deletion is attempted for a non-draft template version."""

    code = "TEMPLATE_DELETE_FORBIDDEN"

    def __init__(self, template_id: str, version: str) -> None:
        self.template_id = template_id
        self.version = version
        super().__init__(
            f"Workflow template {template_id!r} version {version!r} is not a draft "
            "and cannot be deleted",
            reason="not_a_draft",
            details={"template_id": template_id, "version": version},
        )


class InstantiationError(TemplateError):
    """Base class for failures while instantiating a workflow template."""

    code = "TEMPLATE_INSTANTIATION_ERROR"


class InstantiationValidationError(InstantiationError, TemplateValidationError):
    """Raised when instantiation inputs, options, or outputs are invalid."""

    code = "TEMPLATE_INSTANTIATION_INVALID"


class ParameterValidationError(InstantiationValidationError):
    """Raised when one template parameter value fails validation."""

    code = "TEMPLATE_PARAMETER_INVALID"

    def __init__(
        self,
        parameter: str,
        message: str,
        *,
        expected_type: str | None = None,
        reason: str = "invalid_value",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.parameter = parameter
        self.expected_type = expected_type
        payload: dict[str, Any] = {"parameter": parameter}
        if expected_type is not None:
            payload["expected_type"] = expected_type
        if details is not None:
            payload.update(details)
        super().__init__(
            message,
            field=parameter,
            reason=reason,
            details=payload,
        )


class MissingParameterError(ParameterValidationError):
    """Raised when a required template parameter has no value or default."""

    code = "TEMPLATE_PARAMETER_MISSING"

    def __init__(self, parameter: str, *, expected_type: str | None = None) -> None:
        super().__init__(
            parameter,
            f"Missing required template parameter {parameter!r}",
            expected_type=expected_type,
            reason="missing_required",
        )


class InstantiationLimitError(InstantiationError):
    """Raised when instantiated input or output exceeds a safety limit."""

    code = "TEMPLATE_INSTANTIATION_LIMIT"

    def __init__(self, limit: str, *, maximum: int, actual: int) -> None:
        self.limit = limit
        self.maximum = maximum
        self.actual = actual
        super().__init__(
            f"Template instantiation exceeded {limit}: {actual} > {maximum}",
            reason="limit_exceeded",
            details={"limit": limit, "maximum": maximum, "actual": actual},
        )


__all__ = [
    "InstantiationError",
    "InstantiationLimitError",
    "InstantiationValidationError",
    "MissingParameterError",
    "ParameterValidationError",
    "TemplateConflictError",
    "TemplateDeletionError",
    "TemplateError",
    "TemplateNotFoundError",
    "TemplatePlaceholderError",
    "TemplateValidationError",
    "TemplateVersionNotFoundError",
]

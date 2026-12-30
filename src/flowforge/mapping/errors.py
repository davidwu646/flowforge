"""Structured errors for FlowForge data mapping and schema validation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class MappingError(FlowForgeError):
    """Base class for all mapping-package errors."""

    code = "MAPPING_ERROR"


class MappingValidationError(MappingError, ValidationError):
    """Raised when mapping configuration or input is invalid."""

    code = "MAPPING_VALIDATION_ERROR"


class PathSyntaxError(MappingValidationError, ValueError):
    """Raised when a JSONPath-lite expression is malformed.

    ``position`` is the zero-based character offset in ``expression`` at which
    the parser detected the problem. ``column`` is the matching one-based
    column for display purposes.
    """

    code = "PATH_SYNTAX_ERROR"

    def __init__(
        self,
        message: str,
        *,
        expression: str,
        position: int,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.expression = expression
        self.position = position
        self.column = position + 1
        payload: dict[str, Any] = {
            "expression": expression,
            "position": position,
            "column": self.column,
        }
        if details is not None:
            payload.update(details)
        super().__init__(
            f"{message} at position {position} in {expression!r}",
            details=payload,
        )


class PathSecurityError(PathSyntaxError):
    """Raised when a path contains a forbidden prototype or dunder key."""

    code = "PATH_SECURITY_ERROR"


class PathLimitError(MappingError):
    """Raised when path parsing or evaluation exceeds a security limit."""

    code = "PATH_LIMIT_ERROR"


class PathEvaluationError(MappingError):
    """Raised when a concrete path cannot be read, written, or deleted."""

    code = "PATH_EVALUATION_ERROR"


class PathNotFoundError(PathEvaluationError):
    """Raised when a concrete path operation requires an absent target."""

    code = "PATH_NOT_FOUND"


class MappingSpecError(MappingValidationError):
    """Raised when a declarative mapping specification is invalid."""

    code = "MAPPING_SPEC_ERROR"

    def __init__(
        self,
        message: str,
        *,
        rule_index: int | None = None,
        target_path: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.rule_index = rule_index
        self.target_path = target_path
        payload: dict[str, Any] = {}
        if rule_index is not None:
            payload["rule_index"] = rule_index
        if target_path is not None:
            payload["target_path"] = target_path
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class MappingExecutionError(MappingError):
    """Raised in strict mode when a mapping rule fails."""

    code = "MAPPING_EXECUTION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        rule_index: int | None = None,
        target_path: str | None = None,
        cause: BaseException | None = None,
        report: Any = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.rule_index = rule_index
        self.target_path = target_path
        self.cause = cause
        self.report = report
        payload: dict[str, Any] = {}
        if rule_index is not None:
            payload["rule_index"] = rule_index
        if target_path is not None:
            payload["target_path"] = target_path
        if cause is not None:
            payload["cause"] = type(cause).__name__
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class MappingLimitError(MappingError):
    """Raised when mapping input, output, or work exceeds configured limits."""

    code = "MAPPING_LIMIT_ERROR"


class TransformError(MappingError, ValueError):
    """Raised when a registered transform cannot be applied to a value."""

    code = "TRANSFORM_ERROR"

    def __init__(
        self,
        message: str,
        *,
        transform: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.transform = transform
        payload: dict[str, Any] = {}
        if transform is not None:
            payload["transform"] = transform
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class UnknownTransformError(MappingSpecError):
    """Raised when a mapping rule names an unregistered transform."""

    code = "UNKNOWN_TRANSFORM"


class SchemaError(MappingError):
    """Base class for schema definition and validation errors."""

    code = "SCHEMA_ERROR"


class SchemaDefinitionError(SchemaError, ValueError):
    """Raised when a schema is malformed or uses unsupported references."""

    code = "SCHEMA_DEFINITION_ERROR"


class SchemaValidationLimitError(SchemaError):
    """Raised when schema validation exceeds depth, size, or issue limits."""

    code = "SCHEMA_VALIDATION_LIMIT"


class SchemaKeywordWarning(UserWarning):
    """Warning emitted for an unknown schema keyword in warn mode."""


__all__ = [
    "MappingError",
    "MappingExecutionError",
    "MappingLimitError",
    "MappingSpecError",
    "MappingValidationError",
    "PathEvaluationError",
    "PathLimitError",
    "PathNotFoundError",
    "PathSecurityError",
    "PathSyntaxError",
    "SchemaDefinitionError",
    "SchemaError",
    "SchemaKeywordWarning",
    "SchemaValidationLimitError",
    "TransformError",
    "UnknownTransformError",
]

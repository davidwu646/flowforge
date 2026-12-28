"""Shared argument validation helpers for API protection primitives."""

from __future__ import annotations

import math

from .errors import ApiProtectionValidationError


def validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    error_cls: type[ApiProtectionValidationError],
) -> str:
    """Return *value* when it is a non-empty, bounded string."""

    if not isinstance(value, str) or not value.strip():
        raise error_cls(
            f"{field_name} must be a non-empty string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    if len(value) > max_length:
        raise error_cls(
            f"{field_name} must be at most {max_length} characters",
            details={
                "field": field_name,
                "length": len(value),
                "max_length": max_length,
            },
        )
    return value


def validate_finite_number(
    value: object,
    *,
    field_name: str,
    error_cls: type[ApiProtectionValidationError],
) -> float:
    """Return *value* as a finite float, rejecting booleans and non-numbers."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise error_cls(
            f"{field_name} must be a finite number",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise error_cls(
            f"{field_name} must be a finite number",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        ) from exc
    if not math.isfinite(number):
        raise error_cls(
            f"{field_name} must be a finite number",
            details={
                "field": field_name,
                "value": repr(value),
            },
        )
    return number


def validate_positive_number(
    value: object,
    *,
    field_name: str,
    error_cls: type[ApiProtectionValidationError],
) -> float:
    """Return *value* as a finite number strictly greater than zero."""

    number = validate_finite_number(
        value,
        field_name=field_name,
        error_cls=error_cls,
    )
    if number <= 0.0:
        raise error_cls(
            f"{field_name} must be greater than zero",
            details={
                "field": field_name,
                "value": number,
            },
        )
    return number

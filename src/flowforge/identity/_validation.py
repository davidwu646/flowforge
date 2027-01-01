"""Shared validation and serialization helpers for identity modules."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .errors import IdentityValidationError

IDENTIFIER_MAX_LENGTH = 128
CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str = "timestamp") -> datetime:
    if not isinstance(value, datetime):
        raise IdentityValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def validate_identifier(
    value: object,
    *,
    field_name: str = "identifier",
    max_length: int = IDENTIFIER_MAX_LENGTH,
) -> str:
    if not isinstance(value, str):
        raise IdentityValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not value or value != value.strip():
        raise IdentityValidationError(
            f"{field_name} must be non-empty without surrounding whitespace",
            details={"field": field_name},
        )
    if len(value) > max_length:
        raise IdentityValidationError(
            f"{field_name} exceeds {max_length} characters",
            details={"field": field_name, "max_length": max_length},
        )
    if any(char in CONTROL_CHARACTERS for char in value):
        raise IdentityValidationError(
            f"{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return value


def optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IdentityValidationError(
            f"{field_name} must be a string or None",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > max_length:
        raise IdentityValidationError(
            f"{field_name} exceeds {max_length} characters",
            details={"field": field_name, "max_length": max_length},
        )
    if any(char in CONTROL_CHARACTERS for char in normalized):
        raise IdentityValidationError(
            f"{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return normalized


def require_mapping(value: object, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise IdentityValidationError(
            f"{field_name} must be a mapping",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def require_key(data: Mapping[str, Any], key: str, *, field_name: str) -> Any:
    if key not in data:
        raise IdentityValidationError(
            f"{field_name}.{key} is required",
            details={"field": f"{field_name}.{key}", "reason": "missing"},
        )
    return data[key]


def datetime_to_iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def datetime_from_iso(
    value: object,
    *,
    field_name: str,
    required: bool = False,
) -> datetime | None:
    if value is None:
        if required:
            raise IdentityValidationError(
                f"{field_name} is required",
                details={"field": field_name, "reason": "missing"},
            )
        return None
    if not isinstance(value, str):
        raise IdentityValidationError(
            f"{field_name} must be an ISO-8601 string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise IdentityValidationError(
            f"{field_name} is not a valid ISO-8601 timestamp",
            details={"field": field_name, "reason": "invalid_datetime"},
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


__all__ = [
    "CONTROL_CHARACTERS",
    "IDENTIFIER_MAX_LENGTH",
    "datetime_from_iso",
    "datetime_to_iso",
    "ensure_utc",
    "optional_text",
    "require_key",
    "require_mapping",
    "utc_now",
    "validate_identifier",
]

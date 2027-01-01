"""Shared validation, time, and canonical JSON helpers for privacy modules."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, TypeVar

from .errors import PrivacySerializationError, PrivacyValidationError

_EnumT = TypeVar("_EnumT", bound=StrEnum)


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC, assuming UTC for naive values."""

    if not isinstance(value, datetime):
        raise PrivacyValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime, *, field_name: str = "timestamp") -> str:
    """Format a datetime as a stable UTC ISO-8601 timestamp."""

    return ensure_utc(value, field_name=field_name).isoformat(timespec="microseconds")


def parse_utc(value: object, *, field_name: str) -> datetime:
    """Parse an ISO-8601 timestamp into timezone-aware UTC."""

    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise PrivacySerializationError(
            f"{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            value=value,
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PrivacySerializationError(
            f"{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            value=value,
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def require_text(value: object, *, field_name: str) -> str:
    """Validate that *value* is a non-empty string."""

    if not isinstance(value, str) or not value.strip():
        raise PrivacyValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def optional_text(value: object, *, field_name: str) -> str | None:
    """Validate that *value* is a string or ``None``."""

    if value is not None and not isinstance(value, str):
        raise PrivacyValidationError(
            f"{field_name} must be a string or None",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def require_int(
    value: object,
    *,
    field_name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Validate an integer bound without accepting booleans."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise PrivacyValidationError(
            f"{field_name} must be an integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if minimum is not None and value < minimum:
        raise PrivacyValidationError(
            f"{field_name} must be >= {minimum}",
            details={"field": field_name, "value": value, "minimum": minimum},
        )
    if maximum is not None and value > maximum:
        raise PrivacyValidationError(
            f"{field_name} must be <= {maximum}",
            details={"field": field_name, "value": value, "maximum": maximum},
        )
    return value


def require_bool(value: object, *, field_name: str) -> bool:
    """Validate a strict boolean flag."""

    if not isinstance(value, bool):
        raise PrivacyValidationError(
            f"{field_name} must be a boolean",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def coerce_enum(
    enum_type: type[_EnumT],
    value: object,
    *,
    field_name: str,
    error_type: type[PrivacyValidationError] = PrivacyValidationError,
) -> _EnumT:
    """Coerce an enum member or its string value, raising a structured error."""

    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        allowed = [member.value for member in enum_type]
        raise error_type(
            f"{field_name} must be one of: {', '.join(allowed)}",
            details={
                "field": field_name,
                "value": value if isinstance(value, str) else repr(value),
                "allowed": allowed,
            },
        ) from exc


def canonical_json(value: Any) -> str:
    """Serialize JSON data deterministically for hashing and state export."""

    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise PrivacySerializationError(
            "Value is not JSON-serializable",
            field="json",
            value=type(value).__name__,
        ) from exc


def thaw_json(value: Any) -> Any:
    """Return a mutable JSON-compatible copy of frozen mapping data."""

    if isinstance(value, Mapping):
        return {key: thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value

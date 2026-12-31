"""Private shared JSON, timestamp, and validation helpers for the editor package."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from .errors import EditorSerializationError, EditorValidationError

MISSING = object()


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def join_path(base: str, key: str | int) -> str:
    """Append a mapping key or sequence index to a dotted path."""

    if isinstance(key, int):
        return f"{base}[{key}]"
    return f"{base}.{key}" if base else key


def coerce_finite_float(value: object, *, field: str, model: str) -> float:
    """Validate and coerce a finite int/float to float."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EditorValidationError(
            f"{model}.{field} must be a finite number",
            details={
                "field": field,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    number = float(value)
    if not math.isfinite(number):
        raise EditorValidationError(
            f"{model}.{field} must be a finite number",
            details={"field": field, "model": model, "value": repr(value)},
        )
    return number


def coerce_non_negative_float(value: object, *, field: str, model: str) -> float:
    """Validate a finite, non-negative numeric field."""

    number = coerce_finite_float(value, field=field, model=model)
    if number < 0:
        raise EditorValidationError(
            f"{model}.{field} must be non-negative",
            details={
                "field": field,
                "model": model,
                "value": number,
                "reason": "negative",
            },
        )
    return number


def coerce_positive_float(value: object, *, field: str, model: str) -> float:
    """Validate a finite, strictly positive numeric field."""

    number = coerce_finite_float(value, field=field, model=model)
    if number <= 0:
        raise EditorValidationError(
            f"{model}.{field} must be greater than zero",
            details={
                "field": field,
                "model": model,
                "value": number,
                "reason": "non_positive",
            },
        )
    return number


def require_string(value: object, *, field: str, model: str) -> str:
    """Validate a string field."""

    if not isinstance(value, str):
        raise EditorValidationError(
            f"{model}.{field} must be a string",
            details={
                "field": field,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    return value


def require_non_empty_string(value: object, *, field: str, model: str) -> str:
    """Validate a string field that must contain non-whitespace text."""

    text = require_string(value, field=field, model=model)
    if not text.strip():
        raise EditorValidationError(
            f"{model}.{field} must not be empty",
            details={"field": field, "model": model, "reason": "empty"},
        )
    return text


def require_bool(value: object, *, field: str, model: str) -> bool:
    """Validate a strict boolean field (integers are rejected)."""

    if not isinstance(value, bool):
        raise EditorValidationError(
            f"{model}.{field} must be a boolean",
            details={
                "field": field,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    return value


def parse_finite_number(
    value: object,
    *,
    path: str,
    positive: bool = False,
    non_negative: bool = False,
) -> float:
    """Parse a JSON number at a serialization path."""

    if value is MISSING:
        raise EditorSerializationError("missing required number", path=path)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EditorSerializationError(
            "expected a finite number",
            path=path,
            details={"value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number):
        raise EditorSerializationError(
            "expected a finite number",
            path=path,
            details={"value": repr(value)},
        )
    if positive and number <= 0:
        raise EditorSerializationError(
            "expected a number greater than zero", path=path
        )
    if non_negative and number < 0:
        raise EditorSerializationError("expected a non-negative number", path=path)
    return number


def freeze_json(value: object, *, path: str) -> Any:
    """Deep-copy and recursively freeze a bounded JSON-compatible value."""

    active: set[int] = set()

    def walk(item: object, current_path: str) -> Any:
        if item is None or isinstance(item, (bool, str)):
            return item
        if isinstance(item, int):
            return item
        if isinstance(item, float):
            if not math.isfinite(item):
                raise EditorValidationError(
                    f"Value at {current_path} must be a finite JSON number",
                    details={"field": path, "path": current_path, "value": repr(item)},
                )
            return item
        if isinstance(item, Mapping):
            marker = id(item)
            if marker in active:
                raise EditorValidationError(
                    f"Value at {current_path} contains a circular reference",
                    details={"field": path, "path": current_path, "reason": "circular"},
                )
            active.add(marker)
            try:
                frozen: dict[str, Any] = {}
                for key, nested in item.items():
                    if not isinstance(key, str):
                        raise EditorValidationError(
                            f"Object keys must be strings at {current_path}",
                            details={
                                "field": path,
                                "path": current_path,
                                "key_type": type(key).__name__,
                            },
                        )
                    child_path = join_path(current_path, key)
                    frozen[key] = walk(nested, child_path)
                return MappingProxyType(frozen)
            finally:
                active.remove(marker)
        if isinstance(item, (list, tuple)):
            marker = id(item)
            if marker in active:
                raise EditorValidationError(
                    f"Value at {current_path} contains a circular reference",
                    details={"field": path, "path": current_path, "reason": "circular"},
                )
            active.add(marker)
            try:
                return tuple(
                    walk(nested, join_path(current_path, index))
                    for index, nested in enumerate(item)
                )
            finally:
                active.remove(marker)
        raise EditorValidationError(
            f"Value at {current_path} is not JSON-compatible: {type(item).__name__}",
            details={
                "field": path,
                "path": current_path,
                "value_type": type(item).__name__,
            },
        )

    return walk(value, path)


def thaw_json(value: Any) -> Any:
    """Convert frozen JSON mappings and tuples back to mutable dicts and lists."""

    if isinstance(value, Mapping):
        return {key: thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value


def hashable_json(value: Any) -> Any:
    """Return an order-independent hashable representation of frozen JSON."""

    if isinstance(value, Mapping):
        return frozenset(
            (key, hashable_json(nested)) for key, nested in value.items()
        )
    if isinstance(value, (list, tuple)):
        return tuple(hashable_json(item) for item in value)
    return value


def normalize_timestamp(value: object, *, field_name: str) -> datetime:
    """Normalize a datetime or ISO-8601 string to timezone-aware UTC."""

    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise EditorValidationError(
                f"EditorDocument.{field_name} must be a valid timestamp",
                details={"field": field_name, "reason": "empty_timestamp"},
            )
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise EditorValidationError(
                f"EditorDocument.{field_name} must be a valid timestamp",
                details={"field": field_name, "value": value},
            ) from exc
        value = parsed
    if not isinstance(value, datetime):
        raise EditorValidationError(
            f"EditorDocument.{field_name} must be a datetime or ISO-8601 string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_timestamp(value: datetime) -> str:
    """Format a normalized UTC timestamp for serialization."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = [
    "MISSING",
    "coerce_finite_float",
    "coerce_non_negative_float",
    "coerce_positive_float",
    "format_timestamp",
    "freeze_json",
    "hashable_json",
    "join_path",
    "normalize_timestamp",
    "parse_finite_number",
    "require_bool",
    "require_non_empty_string",
    "require_string",
    "thaw_json",
    "utc_now",
]

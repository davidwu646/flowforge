"""Safe dotted-path and template-reference helpers for built-in nodes."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError

_SEGMENT_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_INDEX_PATTERN = re.compile(r"^(0|[1-9][0-9]*)$", re.ASCII)


def validate_path(path: object, *, field: str = "path") -> str:
    """Validate a non-empty dotted path with optional non-negative indices."""

    if not isinstance(path, str) or not path:
        raise NodeConfigError(
            f"{field} must be a non-empty dotted path",
            details={"field": field, "value": repr(path)},
        )
    normalized = path[2:] if path.startswith("$.") else path
    if normalized.startswith("$"):
        normalized = normalized[1:]
    if normalized.startswith("."):
        normalized = normalized[1:]
    if not normalized:
        raise NodeConfigError(
            f"{field} must select at least one field",
            details={"field": field, "path": path},
        )
    for segment in normalized.split("."):
        if _SEGMENT_PATTERN.fullmatch(segment) is None and _INDEX_PATTERN.fullmatch(
            segment
        ) is None:
            raise NodeConfigError(
                f"Invalid path segment {segment!r} in {field}",
                details={"field": field, "segment": segment, "path": path},
            )
    return normalized


def get_path(value: Any, path: str, *, default: Any = None, required: bool = False) -> Any:
    """Read a dotted path without evaluating code."""

    normalized = validate_path(path)
    current = value
    for segment in normalized.split("."):
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
            continue
        if isinstance(current, Sequence) and not isinstance(
            current, (str, bytes, bytearray)
        ):
            if _INDEX_PATTERN.fullmatch(segment) is not None:
                index = int(segment)
                if index < len(current):
                    current = current[index]
                    continue
        if required:
            raise NodeExecutionError(
                f"Path {path!r} was not found",
                details={"path": path, "segment": segment},
            )
        return default
    return current


def extract_reference(value: Any, reference: str) -> Any:
    """Resolve a safe reference (``path`` or ``{{path}}``) inside a value."""

    if not isinstance(reference, str):
        raise NodeConfigError(
            "Reference must be a string",
            details={"reference": repr(reference)},
        )
    normalized = reference.strip()
    if normalized.startswith("{{") and normalized.endswith("}}"):
        normalized = normalized[2:-2].strip()
    normalized = validate_path(normalized, field="reference")
    return get_path(value, normalized, required=True)


def resolve_value(
    value: Any,
    context: ExecutionContext,
    *,
    source: Any = None,
    unresolved: str = "error",
) -> Any:
    """Resolve templates and optional source-relative references.

    Strings containing ``{{...}}`` use ``ExecutionContext.resolve``. Exact
    source-relative references have no braces and resolve from ``source``.
    """

    if isinstance(value, str):
        if "{{" in value or "}}" in value:
            return context.resolve(value)
        if source is not None and (
            value.startswith("$.") or value.startswith("input.") or value.startswith("source.")
        ):
            path = value
            if path.startswith("source."):
                path = path[7:]
            elif path.startswith("input."):
                path = path[6:]
            return get_path(
                source,
                path,
                default=None,
                required=unresolved == "error",
            )
        return value
    if isinstance(value, Mapping):
        return {
            key: resolve_value(
                nested,
                context,
                source=source,
                unresolved=unresolved,
            )
            for key, nested in value.items()
        }
    if isinstance(value, tuple):
        return tuple(
            resolve_value(item, context, source=source, unresolved=unresolved)
            for item in value
        )
    if isinstance(value, list):
        return [
            resolve_value(item, context, source=source, unresolved=unresolved)
            for item in value
        ]
    return value


def coerce_bool(value: object, *, field: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise NodeConfigError(
            f"{field} must be a boolean",
            details={"field": field, "value": repr(value)},
        )
    return value

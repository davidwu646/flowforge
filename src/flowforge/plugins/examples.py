"""Runnable, network-free example plugin node functions."""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Callable, Mapping
from typing import Any, TypedDict

ExampleHandler = Callable[..., Any]


class ExampleManifest(TypedDict):
    """Metadata describing one example plugin node."""

    name: str
    version: str
    description: str
    permissions: list[str]


def text_stats(text: str) -> dict[str, int]:
    """Return character, word, and line counts for ``text``.

    Characters are counted with ``len``, words as whitespace-separated tokens,
    and lines with ``str.splitlines``. The empty string has zero characters,
    words, and lines.

    Raises:
        TypeError: If ``text`` is not a string.
    """

    if not isinstance(text, str):
        raise TypeError(f"text must be a string, got {type(text).__name__}")
    return {
        "char_count": len(text),
        "word_count": len(text.split()),
        "line_count": len(text.splitlines()),
    }


def json_pick(
    data: Mapping[str, Any] | list[Any] | str,
    path: str,
) -> Any:
    """Select a value from JSON data using a dotted path.

    ``data`` may be a mapping, a list, or JSON text that decodes to an object
    or array. ``path`` contains dot-separated object keys and non-negative list
    indexes, for example ``"items.0.name"``.

    Raises:
        TypeError: If ``data`` or ``path`` has an unsupported type, or JSON
            text decodes to a scalar value.
        ValueError: If ``path`` is empty or contains an empty segment, or if
            ``data`` is not valid JSON text.
        KeyError: If a path segment is missing, a list index is out of range,
            or traversal encounters a scalar value.
    """

    if not isinstance(path, str):
        raise TypeError(f"path must be a string, got {type(path).__name__}")
    if not path:
        raise ValueError("path must not be empty")
    segments = path.split(".")
    if any(not segment for segment in segments):
        raise ValueError("path must not contain empty segments")

    if isinstance(data, str):
        try:
            current: Any = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ValueError(f"data is not valid JSON: {exc.msg}") from exc
        if not isinstance(current, (Mapping, list)):
            raise TypeError("JSON data must decode to an object or array")
    elif isinstance(data, (Mapping, list)):
        current = data
    else:
        raise TypeError(
            "data must be a mapping, list, or JSON string, "
            f"got {type(data).__name__}"
        )

    for segment in segments:
        if isinstance(current, Mapping):
            if segment not in current:
                raise KeyError(f"missing path segment {segment!r} in {path!r}")
            current = current[segment]
            continue
        if isinstance(current, list):
            if not (segment.isascii() and segment.isdigit()):
                raise KeyError(
                    f"list segment {segment!r} is not a valid index in {path!r}"
                )
            index = int(segment)
            if index >= len(current):
                raise KeyError(f"list index {index} is out of range in {path!r}")
            current = current[index]
            continue
        raise KeyError(
            f"cannot traverse {type(current).__name__} at segment "
            f"{segment!r} in {path!r}"
        )
    return current


def _parse_csv_number(
    raw_value: str,
    *,
    column: str,
    row_number: int,
) -> int | float:
    """Convert one CSV cell to a finite integer or float."""

    token = raw_value.strip()
    if not token:
        raise ValueError(
            f"column {column!r} is empty in data row {row_number}"
        )
    try:
        if token.lstrip("+-").isdigit():
            value: int | float = int(token)
        else:
            value = float(token)
    except ValueError as exc:
        raise ValueError(
            f"column {column!r} contains a non-numeric value {raw_value!r} "
            f"in data row {row_number}"
        ) from exc
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(
            f"column {column!r} contains a non-finite value {raw_value!r} "
            f"in data row {row_number}"
        )
    return value


def csv_sum(csv_text: str, column: str) -> int | float:
    """Parse CSV text and sum the numeric values in ``column``.

    The first non-empty CSV record is treated as a header row. Integer values
    produce an integer total when all parsed values are integers; otherwise a
    float total is returned. A header-only CSV has a sum of zero.

    Raises:
        TypeError: If ``csv_text`` or ``column`` is not a string.
        ValueError: If the CSV is empty or malformed, the header is missing or
            duplicated, ``column`` is blank or absent, or a cell in the target
            column is empty, non-numeric, or non-finite.
    """

    if not isinstance(csv_text, str):
        raise TypeError(
            f"csv_text must be a string, got {type(csv_text).__name__}"
        )
    if not isinstance(column, str):
        raise TypeError(f"column must be a string, got {type(column).__name__}")
    if not column.strip():
        raise ValueError("column must not be empty")
    if not csv_text.strip():
        raise ValueError("csv_text must not be empty")

    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        fieldnames = reader.fieldnames
    except csv.Error as exc:
        raise ValueError(f"invalid CSV text: {exc}") from exc
    if not fieldnames:
        raise ValueError("csv_text must include a header row")
    if len(fieldnames) != len(set(fieldnames)):
        raise ValueError("CSV header contains duplicate column names")
    if column not in fieldnames:
        raise ValueError(f"column {column!r} is not present in CSV header")

    total: int | float = 0
    try:
        for row in reader:
            raw_value = row.get(column)
            if raw_value is None:
                raise ValueError(
                    f"column {column!r} is missing in data row {reader.line_num}"
                )
            total += _parse_csv_number(
                raw_value,
                column=column,
                row_number=reader.line_num,
            )
    except csv.Error as exc:
        raise ValueError(f"invalid CSV text: {exc}") from exc
    return total


EXAMPLE_MANIFESTS: dict[str, ExampleManifest] = {
    "text_stats": {
        "name": "text_stats",
        "version": "1.0.0",
        "description": (
            "Count characters, whitespace-separated words, and lines in text."
        ),
        "permissions": [],
    },
    "json_pick": {
        "name": "json_pick",
        "version": "1.0.0",
        "description": "Select a JSON value by a dotted object/array path.",
        "permissions": [],
    },
    "csv_sum": {
        "name": "csv_sum",
        "version": "1.0.0",
        "description": "Parse CSV text and sum the values in one numeric column.",
        "permissions": [],
    },
}


def register_examples(registry: object | None = None) -> dict[str, ExampleHandler]:
    """Return the example handlers as a name-to-function mapping.

    ``PluginRegistry.register`` requires a full ``PluginManifest``, while these
    examples intentionally provide lightweight ``EXAMPLE_MANIFESTS`` metadata.
    The optional ``registry`` argument is accepted for callers using a shared
    registration signature, but it is not modified.
    """

    _ = registry
    return {
        "text_stats": text_stats,
        "json_pick": json_pick,
        "csv_sum": csv_sum,
    }


__all__ = [
    "EXAMPLE_MANIFESTS",
    "ExampleHandler",
    "ExampleManifest",
    "csv_sum",
    "json_pick",
    "register_examples",
    "text_stats",
]

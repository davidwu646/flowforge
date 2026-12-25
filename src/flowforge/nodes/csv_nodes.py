"""CSV parsing and formatting built-in nodes using the standard library."""

from __future__ import annotations

import copy
import csv
import io
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError
from .paths import resolve_value

_TRUE_VALUES = frozenset({"true", "yes", "y"})
_FALSE_VALUES = frozenset({"false", "no", "n"})


def csv_parse(context: ExecutionContext) -> dict[str, Any]:
    """Parse CSV text into headers and typed row objects."""

    config = context.config
    text_spec = config.get("text", config.get("csv", config.get("data")))
    if text_spec is None:
        if "payload" in context.inputs:
            text_spec = "{{inputs.payload}}"
        else:
            raise NodeConfigError(
                "csv_parse requires 'text' (or 'csv'/'data')",
                details={"kind": "csv_parse", "field": "text"},
            )
    text = resolve_value(
        text_spec,
        context,
        source=context.node_inputs,
    )
    if not isinstance(text, str):
        raise NodeConfigError(
            "csv_parse input text must resolve to a string",
            details={"field": "text", "value_type": type(text).__name__},
        )
    delimiter = config.get("delimiter", ",")
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise NodeConfigError(
            "csv_parse delimiter must be a single character",
            details={"field": "delimiter", "value": repr(delimiter)},
        )
    has_header = config.get("has_header", True)
    if not isinstance(has_header, bool):
        raise NodeConfigError(
            "csv_parse has_header must be a boolean",
            details={"field": "has_header", "value": repr(has_header)},
        )
    infer_types = config.get("infer_types", False)
    if not isinstance(infer_types, bool):
        raise NodeConfigError(
            "csv_parse infer_types must be a boolean",
            details={"field": "infer_types", "value": repr(infer_types)},
        )
    error_mode = config.get("on_error", "raise")
    if error_mode not in {"raise", "skip"}:
        raise NodeConfigError(
            "csv_parse on_error must be 'raise' or 'skip'",
            details={"field": "on_error", "value": repr(error_mode)},
        )

    explicit_headers = config.get("headers")
    if explicit_headers is not None:
        headers = _validate_headers(explicit_headers, field="headers")
        start_line = 1
    else:
        headers = None
        start_line = 1

    reader = csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    all_values: list[list[str]] = []
    try:
        for row in reader:
            all_values.append(row)
    except csv.Error as exc:
        if error_mode == "skip":
            errors.append({"line": reader.line_num, "error": str(exc)})
        else:
            raise NodeExecutionError(
                "CSV parsing failed",
                details={"line": reader.line_num, "reason": str(exc)},
            ) from None

    if not all_values:
        return {"headers": headers or [], "rows": [], "errors": errors}
    if headers is None:
        if has_header:
            headers = all_values[0]
            start_line = 2
            if len(headers) != len(set(headers)) or any(not header for header in headers):
                raise NodeConfigError(
                    "CSV headers must be non-empty and unique",
                    details={"field": "headers", "headers": headers},
                )
        else:
            width = max(len(row) for row in all_values)
            headers = [f"column_{index + 1}" for index in range(width)]

    for offset, row in enumerate(all_values[start_line - 1 :]):
        line_number = start_line + offset
        if not row and len(headers) == 0:
            continue
        if len(row) != len(headers):
            error = {
                "line": line_number,
                "reason": "column_count_mismatch",
                "expected": len(headers),
                "actual": len(row),
            }
            if error_mode == "skip":
                errors.append(error)
                continue
            raise NodeExecutionError(
                f"CSV row {line_number} has {len(row)} columns; expected {len(headers)}",
                details=error,
            )
        row_map = {
            header: _infer_scalar(value) if infer_types else value
            for header, value in zip(headers, row, strict=True)
        }
        rows.append(row_map)
    return {"headers": list(headers), "rows": rows, "errors": errors}


def csv_format(context: ExecutionContext) -> str:
    """Format row objects or row arrays as delimited CSV text."""

    config = context.config
    rows_spec = config.get("rows")
    if rows_spec is None:
        if "rows" in context.inputs:
            rows = copy.deepcopy(context.inputs["rows"])
        else:
            raise NodeConfigError(
                "csv_format requires 'rows'",
                details={"kind": "csv_format", "field": "rows"},
            )
    else:
        rows = resolve_value(rows_spec, context, source=context.node_inputs)
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
        raise NodeConfigError(
            "csv_format rows must be a list",
            details={"field": "rows", "value_type": type(rows).__name__},
        )
    delimiter = config.get("delimiter", ",")
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise NodeConfigError(
            "csv_format delimiter must be a single character",
            details={"field": "delimiter", "value": repr(delimiter)},
        )
    include_header = config.get("include_header", config.get("has_header", True))
    if not isinstance(include_header, bool):
        raise NodeConfigError(
            "csv_format include_header must be a boolean",
            details={"field": "include_header", "value": repr(include_header)},
        )
    explicit_headers = config.get("headers")
    headers = (
        _validate_headers(explicit_headers, field="headers")
        if explicit_headers is not None
        else None
    )

    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=delimiter, lineterminator="\n")
    if not rows:
        if include_header and headers:
            writer.writerow(headers)
        return output.getvalue()

    normalized_rows: list[Mapping[str, Any]] = []
    for index, row in enumerate(rows):
        if isinstance(row, Mapping):
            normalized_rows.append(row)
        elif isinstance(row, Sequence) and not isinstance(row, (str, bytes, bytearray)):
            if headers is None or len(row) != len(headers):
                raise NodeConfigError(
                    "csv_format array rows require matching headers",
                    details={
                        "row_index": index,
                        "expected_headers": headers,
                        "actual_columns": len(row),
                    },
                )
            normalized_rows.append(dict(zip(headers, row, strict=True)))
        else:
            raise NodeConfigError(
                "csv_format rows must contain mappings or arrays",
                details={"row_index": index, "value_type": type(row).__name__},
            )

    if headers is None:
        headers = _collect_headers(normalized_rows)
    if include_header:
        writer.writerow(headers)
    for row in normalized_rows:
        writer.writerow([_format_cell(row.get(header)) for header in headers])
    return output.getvalue()


def _validate_headers(value: object, *, field: str) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise NodeConfigError(
            f"{field} must be a list of strings",
            details={"field": field, "value_type": type(value).__name__},
        )
    headers = list(value)
    if not all(isinstance(header, str) and header for header in headers):
        raise NodeConfigError(
            f"{field} must contain non-empty strings",
            details={"field": field},
        )
    if len(headers) != len(set(headers)):
        raise NodeConfigError(
            f"{field} must not contain duplicates",
            details={"field": field, "headers": headers},
        )
    return headers


def _collect_headers(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    headers: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if isinstance(key, str) and key not in seen:
                seen.add(key)
                headers.append(key)
    return headers


def _infer_scalar(value: str) -> Any:
    stripped = value.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    try:
        return int(stripped)
    except ValueError:
        pass
    try:
        return float(stripped)
    except ValueError:
        return value


def _format_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def register_handlers(registry: Any) -> None:
    registry.register_kind("action", "csv_parse", csv_parse)
    registry.register_kind("action", "csv_format", csv_format)

"""Bounded row filtering, sorting, grouping, and deduplication nodes."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from ..engine.models import _thaw_json
from .condition import _MISSING as _CONDITION_MISSING, compare_values
from .errors import NodeConfigError, NodeExecutionError
from .paths import coerce_bool, get_path, resolve_value, validate_path

MAX_COLLECTION_ROWS = 100_000
_AGGREGATE_OPS = frozenset({"count", "sum", "avg", "min", "max"})


def _load_rows(context: ExecutionContext, kind: str) -> tuple[Mapping[str, Any], list[Any]]:
    config = context.config
    source_spec = config.get("source")
    if source_spec is None:
        raise NodeConfigError(
            f"{kind} requires a 'source' list",
            details={"kind": kind, "field": "source", "value_type": "NoneType"},
        )
    source = _thaw_json(resolve_value(source_spec, context, source=context.node_inputs))
    if not isinstance(source, list):
        raise NodeConfigError(
            f"{kind} source must be a list",
            details={
                "kind": kind,
                "field": "source",
                "value_type": type(source).__name__,
            },
        )
    if len(source) > MAX_COLLECTION_ROWS:
        raise NodeExecutionError(
            f"{kind} received {len(source)} rows; limit is {MAX_COLLECTION_ROWS}",
            details={
                "kind": kind,
                "field": "source",
                "count": len(source),
                "max_rows": MAX_COLLECTION_ROWS,
            },
        )
    return config, copy.deepcopy(source)


def _require_sequence(value: Any, *, field: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise NodeConfigError(
            f"{field} must be a list",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def filter_rows(context: ExecutionContext) -> dict[str, Any]:
    """Filter a bounded row list with whitelisted condition comparisons."""

    config, rows = _load_rows(context, "filter_rows")
    raw_conditions = _require_sequence(config.get("conditions"), field="conditions")
    if not raw_conditions:
        raise NodeConfigError(
            "filter_rows conditions must contain at least one condition",
            details={"field": "conditions"},
        )

    conditions: list[tuple[str, str, Any]] = []
    for index, raw_condition in enumerate(raw_conditions):
        if not isinstance(raw_condition, Mapping):
            raise NodeConfigError(
                "filter_rows conditions must contain objects",
                details={"field": f"conditions[{index}]"},
            )
        raw_field = raw_condition.get("field", raw_condition.get("path"))
        if not isinstance(raw_field, str):
            raise NodeConfigError(
                "filter_rows condition field must be a string",
                details={"field": f"conditions[{index}].field", "value": repr(raw_field)},
            )
        field = validate_path(raw_field, field=f"conditions[{index}].field")
        operator = raw_condition.get("operator", raw_condition.get("op", "eq"))
        compare_values(_CONDITION_MISSING, None, operator)
        if "value" in raw_condition:
            expected = _thaw_json(raw_condition["value"])
        elif "expected" in raw_condition:
            expected = _thaw_json(raw_condition["expected"])
        elif "right" in raw_condition:
            expected = _thaw_json(raw_condition["right"])
        else:
            expected = None
        conditions.append((field, operator, expected))

    match = config.get("match", "all")
    if match not in {"all", "any"}:
        raise NodeConfigError(
            "filter_rows match must be 'all' or 'any'",
            details={"field": "match", "value": repr(match)},
        )

    filtered: list[Any] = []
    for row in rows:
        results = [
            compare_values(
                get_path(row, field, default=_CONDITION_MISSING, required=False),
                expected,
                operator,
            )
            for field, operator, expected in conditions
        ]
        if (all(results) if match == "all" else any(results)):
            filtered.append(row)
    return {"rows": filtered, "count": len(filtered)}


def sort_rows(context: ExecutionContext) -> dict[str, Any]:
    """Stable multi-key sort with explicit null placement and type checks."""

    config, rows = _load_rows(context, "sort_rows")
    raw_keys = _require_sequence(config.get("keys"), field="keys")
    if not raw_keys:
        raise NodeConfigError(
            "sort_rows keys must contain at least one key",
            details={"field": "keys"},
        )

    sort_keys: list[tuple[str, bool]] = []
    for index, raw_key in enumerate(raw_keys):
        if not isinstance(raw_key, Mapping):
            raise NodeConfigError(
                "sort_rows keys must contain objects",
                details={"field": f"keys[{index}]"},
            )
        raw_field = raw_key.get("field")
        if not isinstance(raw_field, str):
            raise NodeConfigError(
                "sort_rows key field must be a string",
                details={"field": f"keys[{index}].field", "value": repr(raw_field)},
            )
        field = validate_path(raw_field, field=f"keys[{index}].field")
        descending = coerce_bool(
            raw_key.get("descending"),
            field=f"keys[{index}].descending",
            default=False,
        )
        sort_keys.append((field, descending))

    nulls = config.get("nulls", "last")
    if nulls not in {"first", "last"}:
        raise NodeConfigError(
            "sort_rows nulls must be 'first' or 'last'",
            details={"field": "nulls", "value": repr(nulls)},
        )

    result = list(rows)
    for field, descending in reversed(sort_keys):
        null_rows: list[Any] = []
        non_null_rows: list[Any] = []
        for row in result:
            value = get_path(row, field, default=None, required=False)
            if value is None:
                null_rows.append(row)
            else:
                non_null_rows.append(row)
        try:
            non_null_rows = sorted(
                non_null_rows,
                key=lambda row, field=field: get_path(
                    row, field, default=None, required=False
                ),
                reverse=descending,
            )
        except TypeError as exc:
            raise NodeExecutionError(
                f"sort_rows values for field {field!r} are not comparable",
                details={
                    "kind": "sort_rows",
                    "field": field,
                    "reason": "incomparable_types",
                    "message": str(exc),
                },
            ) from None
        result = (
            null_rows + non_null_rows
            if nulls == "first"
            else non_null_rows + null_rows
        )
    return {"rows": result, "count": len(result)}


def group_aggregate(context: ExecutionContext) -> dict[str, Any]:
    """Group rows in first-seen order and compute bounded aggregates."""

    config, rows = _load_rows(context, "group_aggregate")
    group_fields = _parse_group_by(config.get("group_by"))
    aggregates = _parse_aggregates(config.get("aggregates"))
    for output_name in aggregates:
        if output_name in group_fields:
            raise NodeConfigError(
                "group_aggregate output name collides with a group_by field",
                details={"field": "aggregates", "name": output_name},
            )

    grouped: dict[Any, tuple[list[Any], list[tuple[int, Any]]]] = {}
    for row_index, row in enumerate(rows):
        key_values = [
            get_path(row, field, default=None, required=False)
            for field in group_fields
        ]
        canonical_key = tuple(
            _canonical_json(value, field=field)
            for field, value in zip(group_fields, key_values)
        )
        if canonical_key not in grouped:
            grouped[canonical_key] = (key_values, [])
        grouped[canonical_key][1].append((row_index, row))

    groups: list[dict[str, Any]] = []
    for key_values, indexed_rows in grouped.values():
        group = {
            field: copy.deepcopy(value)
            for field, value in zip(group_fields, key_values)
        }
        for output_name, (operator, field) in aggregates.items():
            group[output_name] = _compute_aggregate(
                output_name,
                operator,
                field,
                indexed_rows,
            )
        groups.append(group)
    return {"groups": groups, "count": len(groups)}


def dedupe_rows(context: ExecutionContext) -> dict[str, Any]:
    """Remove duplicate rows using normalized JSON keys while preserving order."""

    config, rows = _load_rows(context, "dedupe_rows")
    raw_keys = config.get("keys")
    key_fields: list[str] | None
    if raw_keys is None:
        key_fields = None
    else:
        key_sequence = _require_sequence(raw_keys, field="keys")
        key_fields = []
        for index, raw_field in enumerate(key_sequence):
            if not isinstance(raw_field, str):
                raise NodeConfigError(
                    "dedupe_rows key fields must be strings",
                    details={"field": f"keys[{index}]", "value": repr(raw_field)},
                )
            key_fields.append(validate_path(raw_field, field=f"keys[{index}]"))
        if not key_fields:
            key_fields = None

    keep = config.get("keep", "first")
    if keep not in {"first", "last"}:
        raise NodeConfigError(
            "dedupe_rows keep must be 'first' or 'last'",
            details={"field": "keep", "value": repr(keep)},
        )

    row_keys = [_dedupe_key(row, key_fields) for row in rows]
    kept: list[Any] = []
    if keep == "first":
        seen: set[Any] = set()
        for row, key in zip(rows, row_keys):
            if key in seen:
                continue
            seen.add(key)
            kept.append(row)
    else:
        last_positions = {key: index for index, key in enumerate(row_keys)}
        kept = [
            row
            for index, (row, key) in enumerate(zip(rows, row_keys))
            if last_positions[key] == index
        ]
    return {
        "rows": kept,
        "count": len(kept),
        "removed": len(rows) - len(kept),
    }


def _parse_group_by(spec: Any) -> list[str]:
    if isinstance(spec, str):
        return [validate_path(spec, field="group_by")]
    if not isinstance(spec, Sequence) or isinstance(spec, (str, bytes, bytearray)):
        raise NodeConfigError(
            "group_aggregate group_by must be a field or list of fields",
            details={"field": "group_by", "value_type": type(spec).__name__},
        )
    if not spec:
        raise NodeConfigError(
            "group_aggregate group_by must contain at least one field",
            details={"field": "group_by"},
        )
    fields: list[str] = []
    for index, raw_field in enumerate(spec):
        if not isinstance(raw_field, str):
            raise NodeConfigError(
                "group_aggregate group_by fields must be strings",
                details={"field": f"group_by[{index}]", "value": repr(raw_field)},
            )
        fields.append(validate_path(raw_field, field=f"group_by[{index}]"))
    if len(set(fields)) != len(fields):
        raise NodeConfigError(
            "group_aggregate group_by fields must be unique",
            details={"field": "group_by"},
        )
    return fields


def _parse_aggregates(spec: Any) -> dict[str, tuple[str, str | None]]:
    if not isinstance(spec, Mapping) or not spec:
        raise NodeConfigError(
            "group_aggregate aggregates must be a non-empty object",
            details={"field": "aggregates", "value_type": type(spec).__name__},
        )
    parsed: dict[str, tuple[str, str | None]] = {}
    for output_name, raw_spec in spec.items():
        if not isinstance(output_name, str) or not output_name:
            raise NodeConfigError(
                "group_aggregate output names must be non-empty strings",
                details={"field": "aggregates", "name": repr(output_name)},
            )
        if not isinstance(raw_spec, Mapping):
            raise NodeConfigError(
                "group_aggregate aggregate specs must be objects",
                details={"field": f"aggregates.{output_name}"},
            )
        operator = raw_spec.get("op")
        if not isinstance(operator, str) or operator not in _AGGREGATE_OPS:
            raise NodeConfigError(
                f"Unsupported group_aggregate operator {operator!r}",
                details={
                    "field": f"aggregates.{output_name}.op",
                    "value": repr(operator),
                    "allowed": sorted(_AGGREGATE_OPS),
                },
            )
        raw_field = raw_spec.get("field")
        field: str | None = None
        if raw_field is not None:
            if not isinstance(raw_field, str) or not raw_field:
                raise NodeConfigError(
                    "group_aggregate aggregate field must be a non-empty string",
                    details={
                        "field": f"aggregates.{output_name}.field",
                        "value": repr(raw_field),
                    },
                )
            field = validate_path(
                raw_field,
                field=f"aggregates.{output_name}.field",
            )
        elif operator != "count":
            raise NodeConfigError(
                f"group_aggregate operator {operator!r} requires a field",
                details={"field": f"aggregates.{output_name}.field"},
            )
        parsed[output_name] = (operator, field)
    return parsed


def _compute_aggregate(
    output_name: str,
    operator: str,
    field: str | None,
    indexed_rows: list[tuple[int, Any]],
) -> Any:
    if operator == "count":
        if field is None:
            return len(indexed_rows)
        count = 0
        for _, row in indexed_rows:
            value = get_path(row, field, default=_CONDITION_MISSING, required=False)
            if value is not _CONDITION_MISSING and value is not None:
                count += 1
        return count

    values: list[int | float] = []
    for row_index, row in indexed_rows:
        value = get_path(row, field, default=_CONDITION_MISSING, required=False)
        if value is _CONDITION_MISSING or value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise NodeExecutionError(
                f"group_aggregate field {field!r} must contain numeric values",
                details={
                    "kind": "group_aggregate",
                    "field": field,
                    "aggregate": output_name,
                    "operator": operator,
                    "row_index": row_index,
                    "value_type": type(value).__name__,
                },
            )
        values.append(value)

    if operator == "sum":
        return sum(values) if values else 0
    if not values:
        return None
    if operator == "avg":
        return float(sum(values)) / len(values)
    if operator == "min":
        return min(values)
    return max(values)


def _dedupe_key(row: Any, key_fields: list[str] | None) -> Any:
    if key_fields is None:
        return _canonical_json(row, field="row")
    return tuple(
        _canonical_json(
            get_path(row, field, default=None, required=False),
            field=field,
        )
        for field in key_fields
    )


def _canonical_json(value: Any, *, field: str) -> str:
    try:
        normalized = _normalize_json_key(value)
        return json.dumps(
            normalized,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise NodeExecutionError(
            f"Collection key for field {field!r} must be JSON-serializable",
            details={
                "field": field,
                "reason": str(exc),
                "value_type": type(value).__name__,
            },
        ) from None


def _normalize_json_key(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _normalize_json_key(nested)
            for key, nested in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_json_key(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported value type: {type(value).__name__}")


def register_handlers(registry: Any) -> None:
    registry.register_kind("action", "filter_rows", filter_rows)
    registry.register_kind("action", "sort_rows", sort_rows)
    registry.register_kind("action", "group_aggregate", group_aggregate)
    registry.register_kind("action", "dedupe_rows", dedupe_rows)

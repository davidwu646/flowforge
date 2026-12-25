"""JSON path extraction, filtering, and renaming built-in nodes."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeExecutionError
from .paths import get_path, resolve_value, validate_path


def json_transform(context: ExecutionContext) -> Any:
    """Extract, filter, and rename fields from JSON-like values safely."""

    config = context.config
    node_inputs = context.node_inputs
    source_spec = config.get("source")
    if source_spec is None:
        source: Any = context.inputs
    else:
        source = resolve_value(source_spec, context, source=node_inputs)

    extract_spec = config.get("extract")
    extracted_count = 0
    if extract_spec is None:
        result = copy.deepcopy(source)
    elif isinstance(extract_spec, str):
        result = copy.deepcopy(_extract(source, extract_spec))
        extracted_count = 1
    elif isinstance(extract_spec, Sequence) and not isinstance(
        extract_spec, (str, bytes, bytearray)
    ):
        result = {}
        for item in extract_spec:
            if isinstance(item, str):
                path = validate_path(item, field="extract")
                result[path.split(".")[-1]] = copy.deepcopy(
                    get_path(source, path, required=True)
                )
            elif isinstance(item, Mapping):
                raw_path = item.get("path")
                path = validate_path(raw_path, field="extract.path")
                target = item.get("as", path.split(".")[-1])
                if not isinstance(target, str) or not target:
                    raise NodeExecutionError(
                        "JSON transform output key must be a non-empty string",
                        details={"field": "extract.as", "value": repr(target)},
                    )
                result[target] = copy.deepcopy(get_path(source, path, required=True))
            else:
                raise NodeExecutionError(
                    "JSON transform extract entries must be paths or objects",
                    details={"field": "extract", "value_type": type(item).__name__},
                )
            extracted_count += 1
    else:
        raise NodeExecutionError(
            "JSON transform extract must be a path or list of paths",
            details={"field": "extract", "value_type": type(extract_spec).__name__},
        )

    result = _filter_value(result, config.get("filter"))
    result = _rename_value(result, config.get("rename"))
    output = _apply_output(result, config.get("output"))
    return copy.deepcopy(output)


def _extract(source: Any, path: str) -> Any:
    path = path.strip()
    if path in {"$", ""}:
        return source
    return get_path(source, path, required=True)


def _filter_value(value: Any, filter_spec: Any) -> Any:
    if filter_spec is None:
        return value
    if isinstance(filter_spec, Mapping):
        if not isinstance(value, Mapping):
            raise NodeExecutionError(
                "JSON transform filter object requires object input",
                details={"value_type": type(value).__name__},
            )
        include = filter_spec.get("include")
        exclude = filter_spec.get("exclude")
        if include is not None and exclude is not None:
            raise NodeExecutionError(
                "JSON transform filter cannot combine include and exclude",
                details={"field": "filter"},
            )
        selected = include if include is not None else exclude
        if selected is None:
            return value
        if isinstance(selected, str):
            selected_fields = {selected}
        elif isinstance(selected, Sequence) and not isinstance(
            selected, (str, bytes, bytearray)
        ):
            if not all(isinstance(field, str) for field in selected):
                raise NodeExecutionError(
                    "JSON transform filter field names must be strings",
                    details={"field": "filter"},
                )
            selected_fields = set(selected)
        else:
            raise NodeExecutionError(
                "JSON transform filter fields must be a string or list",
                details={"field": "filter"},
            )
        if include is not None:
            return {
                key: copy.deepcopy(item)
                for key, item in value.items()
                if key in selected_fields
            }
        return {
            key: copy.deepcopy(item)
            for key, item in value.items()
            if key not in selected_fields
        }
    if isinstance(filter_spec, str):
        if not isinstance(value, Mapping):
            raise NodeExecutionError(
                "JSON transform filter key requires object input",
                details={"value_type": type(value).__name__},
            )
        return copy.deepcopy({filter_spec: value[filter_spec]}) if filter_spec in value else {}
    if isinstance(filter_spec, Sequence) and not isinstance(
        filter_spec, (str, bytes, bytearray)
    ):
        if all(isinstance(field, str) for field in filter_spec):
            return _filter_value(value, {"include": list(filter_spec)})
        conditions: list[Mapping[str, Any]] = []
        for condition in filter_spec:
            if not isinstance(condition, Mapping):
                raise NodeExecutionError(
                    "JSON transform filter conditions must be objects",
                    details={"field": "filter"},
                )
            conditions.append(condition)
        return [copy.deepcopy(item) for item in _require_list(value) if _matches(item, conditions)]
    raise NodeExecutionError(
        "Unsupported JSON transform filter configuration",
        details={"field": "filter", "value_type": type(filter_spec).__name__},
    )


def _matches(item: Any, conditions: Sequence[Mapping[str, Any]]) -> bool:
    from .condition import compare_values

    for condition in conditions:
        field = condition.get("field", condition.get("path"))
        if not isinstance(field, str):
            raise NodeExecutionError(
                "JSON filter condition requires a 'field' or 'path'",
                details={"field": "filter"},
            )
        actual = get_path(item, field, default=None, required=False)
        operator = condition.get("op", condition.get("operator", "eq"))
        expected = condition.get("value")
        if not compare_values(actual, expected, operator):
            return False
    return True


def _rename_value(value: Any, rename_spec: Any) -> Any:
    if rename_spec is None:
        return value
    if isinstance(value, list):
        return [_rename_value(item, rename_spec) for item in value]
    if isinstance(rename_spec, Mapping):
        if not isinstance(value, Mapping):
            raise NodeExecutionError(
                "JSON transform rename object requires object input",
                details={"value_type": type(value).__name__},
            )
        if not all(isinstance(key, str) and isinstance(target, str) for key, target in rename_spec.items()):
            raise NodeExecutionError(
                "JSON transform rename keys and values must be strings",
                details={"field": "rename"},
            )
        renamed: dict[str, Any] = {}
        for key, item in value.items():
            target = rename_spec.get(key, key)
            if target in renamed:
                raise NodeExecutionError(
                    f"JSON transform rename collision at {target!r}",
                    details={"field": "rename", "target": target},
                )
            renamed[target] = copy.deepcopy(item)
        return renamed
    if isinstance(rename_spec, Sequence) and not isinstance(
        rename_spec, (str, bytes, bytearray)
    ):
        if not value or not isinstance(value, list):
            return value
        return [_rename_value(item, rename_spec) for item in value]
    raise NodeExecutionError(
        "JSON transform rename must be a mapping or list of mappings",
        details={"field": "rename", "value_type": type(rename_spec).__name__},
    )


def _apply_output(value: Any, output_spec: Any) -> Any:
    if output_spec is None:
        return value
    if not isinstance(output_spec, Mapping):
        raise NodeExecutionError(
            "JSON transform output mapping must be an object",
            details={"field": "output", "value_type": type(output_spec).__name__},
        )
    from ..engine.models import _thaw_json

    return {
        target: copy.deepcopy(
            _thaw_json(get_path(value, validate_path(path, field="output"), required=True))
        )
        for target, path in output_spec.items()
    }


def _require_list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise NodeExecutionError(
            "JSON transform filter conditions require a list input",
            details={"value_type": type(value).__name__},
        )
    return value


def register_handlers(registry: Any) -> None:
    registry.register_kind("action", "json_transform", json_transform)

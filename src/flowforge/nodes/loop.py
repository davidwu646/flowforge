"""Bounded for-each loop with simple per-item field transforms."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError
from .paths import get_path, validate_path

_ITEM_TOKEN = re.compile(r"\{\{\s*item(?:\.([^{}]+?))?\s*\}\}")


def for_each(context: ExecutionContext) -> dict[str, Any]:
    """Apply a safe per-item extraction/mapping transform to a list."""

    config = context.node.config if context.node is not None else {}
    source_spec = config.get("items", config.get("source"))
    if source_spec is None:
        if isinstance(context.inputs.get("items"), (list, tuple)):
            source_spec = context.inputs["items"]
        elif len(context.node_inputs) == 1:
            upstream = next(iter(context.node_inputs.values()))
            if isinstance(upstream, Mapping) and isinstance(
                upstream.get("items"), (list, tuple)
            ):
                source_spec = upstream["items"]
            else:
                source_spec = upstream
        else:
            source_spec = context.inputs.get("items")
    else:
        source_spec = _resolve_context_value(source_spec, context)
    if isinstance(source_spec, tuple):
        source_spec = list(source_spec)
    if not isinstance(source_spec, list):
        raise NodeConfigError(
            "for_each input must be a list",
            details={"field": "items", "value_type": type(source_spec).__name__},
        )
    max_items = config.get("max_items", 1000)
    if (
        isinstance(max_items, bool)
        or not isinstance(max_items, int)
        or max_items <= 0
        or max_items > 10000
    ):
        raise NodeConfigError(
            "for_each max_items must be an integer between 1 and 10000",
            details={"field": "max_items", "value": repr(max_items)},
        )
    if len(source_spec) > max_items:
        raise NodeExecutionError(
            f"for_each received {len(source_spec)} items; limit is {max_items}",
            details={"count": len(source_spec), "max_items": max_items},
        )
    transform_spec = config.get("fields", config.get("mapping", config.get("extract")))
    if transform_spec is not None:
        _validate_transform(transform_spec)
        transform_spec = _resolve_loop_context(transform_spec, context)
    results = [
        _transform_item(item, transform_spec)
        for item in source_spec
    ]
    from ..engine.models import _thaw_json

    return {"results": copy.deepcopy(_thaw_json(results)), "count": len(results)}


def _validate_transform(spec: Any) -> None:
    if isinstance(spec, Mapping):
        if not all(isinstance(key, str) and key for key in spec):
            raise NodeConfigError(
                "for_each mapping keys must be non-empty strings",
                details={"field": "fields"},
            )
        for value in spec.values():
            _validate_field_spec(value)
        return
    if isinstance(spec, Sequence) and not isinstance(spec, (str, bytes, bytearray)):
        if not all(isinstance(path, str) for path in spec):
            raise NodeConfigError(
                "for_each extract paths must be strings",
                details={"field": "extract"},
            )
        for path in spec:
            if path != "$":
                validate_path(path, field="extract")
        return
    if isinstance(spec, str):
        if spec != "$":
            validate_path(spec, field="extract")
        return
    raise NodeConfigError(
        "for_each fields/mapping/extract must be an object, list, or path",
        details={"field": "fields", "value_type": type(spec).__name__},
    )


def _validate_field_spec(spec: Any) -> None:
    if isinstance(spec, Mapping):
        if not any(key in spec for key in ("path", "from", "const", "value", "template", "default")):
            raise NodeConfigError(
                "for_each field object must use path/from/const/value/template/default",
                details={"field": "fields"},
            )
        if "path" in spec or "from" in spec:
            path = spec.get("path", spec.get("from"))
            if path != "$":
                validate_path(path, field="fields.path")
    elif isinstance(spec, str):
        if "{{" not in spec:
            if spec != "$":
                validate_path(spec, field="fields")


def _resolve_context_value(value: Any, context: ExecutionContext) -> Any:
    if isinstance(value, str) and "{{" in value:
        return context.resolve(value)
    return value


def _resolve_loop_context(value: Any, context: ExecutionContext) -> Any:
    """Resolve non-item templates while preserving ``{{item.*}}`` tokens."""

    if isinstance(value, str):
        if "{{" not in value and "}}" not in value:
            return value
        matches = list(re.finditer(r"\{\{\s*([^{}]+?)\s*\}\}", value))
        if not matches:
            return value
        chunks: list[str] = []
        cursor = 0
        for match in matches:
            chunks.append(value[cursor : match.start()])
            reference = match.group(1).strip()
            if reference == "item" or reference.startswith("item."):
                chunks.append(match.group(0))
            else:
                resolved = context.resolve_reference(reference)
                chunks.append(_item_to_text(resolved))
            cursor = match.end()
        chunks.append(value[cursor:])
        return "".join(chunks)
    if isinstance(value, Mapping):
        return {
            key: _resolve_loop_context(nested, context)
            for key, nested in value.items()
        }
    if isinstance(value, list):
        return [_resolve_loop_context(nested, context) for nested in value]
    if isinstance(value, tuple):
        return tuple(_resolve_loop_context(nested, context) for nested in value)
    return value


def _transform_item(item: Any, spec: Any) -> Any:
    if spec is None:
        return _copy_json(item)
    if isinstance(spec, str):
        return _copy_json(_extract_item(item, spec))
    if isinstance(spec, Sequence) and not isinstance(spec, (str, bytes, bytearray)):
        output: dict[str, Any] = {}
        for path in spec:
            if path == "$":
                if not isinstance(item, Mapping):
                    raise NodeExecutionError(
                        "for_each extract '$' requires object items",
                        details={"value_type": type(item).__name__},
                    )
                output.update(_copy_json(item))
            else:
                normalized = validate_path(path, field="extract")
                output[normalized.split(".")[-1]] = _copy_json(
                    get_path(item, normalized, required=True)
                )
        return output
    output = {}
    for target, field_spec in spec.items():
        output[target] = _copy_json(_resolve_item_spec(item, field_spec))
    return output


def _resolve_item_spec(item: Any, spec: Any) -> Any:
    if isinstance(spec, Mapping):
        if "const" in spec:
            return spec["const"]
        if "value" in spec:
            return _render_item_value(spec["value"], item)
        if "template" in spec:
            return _render_item_string(spec["template"], item)
        if "path" in spec or "from" in spec:
            return _extract_item(item, spec.get("path", spec.get("from")))
        if "default" in spec:
            return spec["default"]
    if isinstance(spec, str):
        if "{{" in spec:
            return _render_item_string(spec, item)
        return _extract_item(item, spec)
    return spec


def _extract_item(item: Any, path: str) -> Any:
    if path == "$":
        return item
    normalized = validate_path(path, field="fields.path")
    return get_path(item, normalized, required=True)


def _render_item_value(value: Any, item: Any) -> Any:
    if isinstance(value, str):
        return _render_item_string(value, item)
    if isinstance(value, Mapping):
        return {key: _render_item_value(nested, item) for key, nested in value.items()}
    if isinstance(value, list):
        return [_render_item_value(nested, item) for nested in value]
    return value


def _render_item_string(template: str, item: Any) -> str:
    matches = list(_ITEM_TOKEN.finditer(template))
    if not matches:
        if "{{" in template or "}}" in template:
            raise NodeExecutionError(
                "for_each templates only support safe 'item.<path>' references",
                details={"template": template},
            )
        return template
    if len(matches) == 1 and matches[0].span() == (0, len(template)):
        raw_path = matches[0].group(1)
        if raw_path is None:
            return _copy_json(item)
        raw_path = raw_path.strip()
        if "$" in raw_path or "{{" in raw_path or "}}" in raw_path:
            raise NodeExecutionError(
                "Invalid for_each item reference",
                details={"reference": raw_path},
            )
        return _copy_json(_extract_item(item, raw_path))
    chunks: list[str] = []
    cursor = 0
    for match in matches:
        chunks.append(template[cursor : match.start()])
        raw_path = match.group(1)
        if raw_path is None:
            value = item
        else:
            raw_path = raw_path.strip()
            if "$" in raw_path or "{{" in raw_path or "}}" in raw_path:
                raise NodeExecutionError(
                    "Invalid for_each item reference",
                    details={"reference": raw_path},
                )
            value = _extract_item(item, raw_path)
        chunks.append(_item_to_text(value))
        cursor = match.end()
    tail = template[cursor:]
    if "{{" in tail or "}}" in tail:
        raise NodeExecutionError(
            "Malformed for_each template",
            details={"template": template},
        )
    chunks.append(tail)
    return "".join(chunks)


def _item_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _copy_json(value: Any) -> Any:
    from ..engine.models import _thaw_json

    return copy.deepcopy(_thaw_json(value))


def register_handlers(registry: Any) -> None:
    registry.register_kind("loop", "for_each", for_each, default=True)

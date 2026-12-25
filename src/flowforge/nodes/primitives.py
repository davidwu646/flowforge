"""Manual trigger and field transformation built-in nodes."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError
from .paths import resolve_value

_SET_FIELDS_KINDS = frozenset({"set_fields", "transform"})


def _resolved_config(context: ExecutionContext) -> Mapping[str, Any]:
    return context.config


def manual_trigger(context: ExecutionContext) -> dict[str, Any]:
    """Pass workflow inputs through unchanged as a fresh mutable copy."""

    return copy.deepcopy(dict(context.inputs))


def set_fields(context: ExecutionContext) -> dict[str, Any]:
    """Build an output mapping from mappings, constants, and templates."""

    config = _resolved_config(context)
    fields = config.get("fields", config.get("mapping"))
    if not isinstance(fields, Mapping):
        raise NodeConfigError(
            "set_fields requires a 'fields' or 'mapping' object",
            details={"kind": config.get("kind"), "field": "fields"},
        )
    mode = config.get("mode", "replace")
    if mode not in {"replace", "merge"}:
        raise NodeConfigError(
            "set_fields mode must be 'replace' or 'merge'",
            details={"field": "mode", "value": repr(mode)},
        )
    source_config = config.get("source")
    source = context.node_inputs
    if source_config is None:
        source_value: Any = source
    else:
        source_value = resolve_value(source_config, context, source=source)

    output: dict[str, Any] = {}
    if mode == "merge" and isinstance(source_value, Mapping):
        output.update(_thaw(source_value))

    unresolved = config.get("unresolved", "error")
    if unresolved not in {"error", "null", "keep"}:
        raise NodeConfigError(
            "unresolved must be one of 'error', 'null', or 'keep'",
            details={"field": "unresolved", "value": repr(unresolved)},
        )
    for target, spec in fields.items():
        if not isinstance(target, str) or not target:
            raise NodeConfigError(
                "set_fields target keys must be non-empty strings",
                details={"field": "fields", "key": repr(target)},
            )
        output[target] = _resolve_field_spec(
            spec,
            context,
            source_value,
            unresolved=unresolved,
        )
    return copy.deepcopy(output)


transform = set_fields


def _resolve_field_spec(
    spec: Any,
    context: ExecutionContext,
    source: Any,
    *,
    unresolved: str,
) -> Any:
    if isinstance(spec, Mapping):
        has_default = "default" in spec
        default_value = spec.get("default")
        lookup_unresolved = "error" if has_default else unresolved
        if "value" in spec:
            value = resolve_value(spec["value"], context, source=source)
            return _thaw(value)
        if "const" in spec:
            return _thaw(spec["const"])
        if "constant" in spec:
            return _thaw(spec["constant"])
        if "path" in spec:
            ref = resolve_value(spec["path"], context, source=source)
            try:
                return _lookup_source_or_null(source, ref, lookup_unresolved)
            except NodeExecutionError:
                if has_default:
                    return _thaw(default_value)
                raise
        if "template" in spec:
            template = spec["template"]
            if not isinstance(template, str):
                raise NodeConfigError(
                    "set_fields template must be a string",
                    details={"field": "template", "value": repr(template)},
                )
            return resolve_value(template, context, source=source)
        if has_default:
            return _thaw(default_value)
    if isinstance(spec, str):
        resolved = resolve_value(spec, context, source=source, unresolved=unresolved)
        if unresolved == "keep" and resolved is None and spec:
            return spec
        return _thaw(resolved)
    return _thaw(spec)


def _thaw(value: Any) -> Any:
    from ..engine.models import _thaw_json

    return copy.deepcopy(_thaw_json(value))


def _lookup_source_or_null(source: Any, ref: Any, unresolved: str) -> Any:
    from .paths import get_path

    if not isinstance(ref, str):
        return copy.deepcopy(ref)
    path = ref
    for prefix in ("source.", "input.", "$."):
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    return _thaw(
        get_path(
            source,
            path,
            default=None if unresolved != "keep" else ref,
            required=unresolved == "error",
        )
    )


BUILTIN_KINDS = {
    "manual": manual_trigger,
    "set_fields": set_fields,
    "transform": set_fields,
}


def register_handlers(registry: Any) -> None:
    registry.register_kind("trigger", "manual", manual_trigger, default=True)
    for kind in sorted(_SET_FIELDS_KINDS):
        registry.register_kind("action", kind, set_fields)

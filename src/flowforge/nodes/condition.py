"""Whitelisted comparison operators and the if/condition node."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from ..engine.models import NodeResult
from .errors import NodeConfigError
from .paths import get_path, resolve_value

_MISSING = object()
_OPERATORS = frozenset(
    {
        "eq",
        "ne",
        "gt",
        "gte",
        "lt",
        "lte",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
        "in",
        "not_in",
        "exists",
        "is_null",
        "truthy",
        "falsy",
        "matches",
    }
)


def _validate_operator(operator: object) -> str:
    if not isinstance(operator, str) or operator not in _OPERATORS:
        raise NodeConfigError(
            f"Unsupported condition operator {operator!r}",
            details={
                "field": "operator",
                "value": repr(operator),
                "allowed": sorted(_OPERATORS),
            },
        )
    return operator


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _equal(left: Any, right: Any) -> bool:
    if _numeric(left) and _numeric(right):
        return float(left) == float(right)
    try:
        if type(left) is not type(right):
            return False
        return left == right
    except Exception:
        return False


def compare_values(actual: Any, expected: Any, operator: str = "eq") -> bool:
    """Evaluate one whitelisted comparison without evaluating expressions."""

    normalized = _validate_operator(operator)
    exists = actual is not _MISSING
    value = None if actual is _MISSING else actual

    if normalized == "exists":
        return exists if expected is None else exists is bool(expected)
    if normalized == "is_null":
        should_be_null = True if expected is None else bool(expected)
        return (not exists or value is None) is should_be_null
    if normalized == "eq":
        return _equal(value, expected)
    if normalized == "ne":
        return not _equal(value, expected)
    if normalized == "truthy":
        return bool(value)
    if normalized == "falsy":
        return not bool(value)
    if normalized in {"gt", "gte", "lt", "lte"}:
        if value is None or expected is None:
            return False
        if _numeric(value) and _numeric(expected):
            left, right = float(value), float(expected)
        elif isinstance(value, str) and isinstance(expected, str):
            left, right = value, expected
        else:
            return False
        if normalized == "gt":
            return left > right
        if normalized == "gte":
            return left >= right
        if normalized == "lt":
            return left < right
        return left <= right
    if normalized in {"contains", "not_contains"}:
        if isinstance(value, str) and isinstance(expected, str):
            matched = expected in value
        elif isinstance(value, Mapping):
            matched = expected in value
        elif isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            matched = any(_equal(item, expected) for item in value)
        else:
            matched = False
        return matched if normalized == "contains" else not matched
    if normalized == "starts_with":
        return isinstance(value, str) and isinstance(expected, str) and value.startswith(expected)
    if normalized == "ends_with":
        return isinstance(value, str) and isinstance(expected, str) and value.endswith(expected)
    if normalized in {"in", "not_in"}:
        if isinstance(expected, str):
            matched = isinstance(value, str) and value in expected
        elif isinstance(expected, Mapping):
            matched = value in expected
        elif isinstance(expected, Sequence) and not isinstance(
            expected, (str, bytes, bytearray)
        ):
            matched = any(_equal(item, value) for item in expected)
        else:
            matched = False
        return matched if normalized == "in" else not matched
    if normalized == "matches":
        if not isinstance(value, str) or not isinstance(expected, str):
            return False
        if len(expected) > 512:
            raise NodeConfigError(
                "Condition regex pattern is too long",
                details={"field": "value", "max_length": 512},
            )
        try:
            return re.search(expected, value) is not None
        except re.error as exc:
            raise NodeConfigError(
                "Invalid condition regex pattern",
                details={"field": "value", "reason": str(exc)},
            ) from None
    return False


def _condition_input(context: ExecutionContext, config: Mapping[str, Any]) -> Any:
    if "source" in config:
        return resolve_value(config["source"], context, source=context.node_inputs)
    if len(context.node_inputs) == 1:
        return next(iter(context.node_inputs.values()))
    if "input" in context.inputs:
        return context.inputs["input"]
    return dict(context.inputs)


def _check_operands(
    check: Mapping[str, Any],
    context: ExecutionContext,
    source: Any,
) -> tuple[Any, Any, str, dict[str, Any]]:
    operator = _validate_operator(check.get("operator", check.get("op", "eq")))
    field = check.get("field", check.get("path"))
    if field is not None:
        if not isinstance(field, str):
            raise NodeConfigError(
                "Condition field/path must be a string",
                details={"field": "field", "value": repr(field)},
            )
        if "{{" in field:
            actual = context.resolve(field)
            field = None
        else:
            actual = get_path(source, field, default=_MISSING, required=False)
        if field is not None:
            if not isinstance(field, str):
                raise NodeConfigError(
                    "Condition field/path must be a string",
                    details={"field": "field", "value": repr(field)},
                )
    else:
        actual = resolve_value(
            check.get("left", check.get("actual")),
            context,
            source=source,
        )
    expected = resolve_value(
        check.get("right", check.get("value", check.get("expected"))),
        context,
        source=source,
    )
    return actual, expected, operator, {"field": field, "operator": operator}


def if_condition(context: ExecutionContext) -> NodeResult | dict[str, Any]:
    """Evaluate whitelisted comparisons and emit or skip the false branch.

    By default a true result completes with ``branch='true'`` while a false
    result returns ``NodeResult.skip('condition_false')`` so the runner skips
    all downstream nodes. Set ``skip_on_false=false`` to emit a completed
    ``branch='false'`` result instead.
    """

    config = context.config
    source = _condition_input(context, config)
    checks_spec = config.get("checks", config.get("conditions"))
    if checks_spec is not None:
        if not isinstance(checks_spec, Sequence) or isinstance(
            checks_spec, (str, bytes, bytearray)
        ):
            raise NodeConfigError(
                "checks/conditions must be a list",
                details={"field": "checks", "value_type": type(checks_spec).__name__},
            )
        checks = list(checks_spec)
        if not checks or not all(isinstance(check, Mapping) for check in checks):
            raise NodeConfigError(
                "checks/conditions must contain at least one object",
                details={"field": "checks"},
            )
        combine = config.get("combine", "all")
        if combine not in {"all", "any"}:
            raise NodeConfigError(
                "combine must be 'all' or 'any'",
                details={"field": "combine", "value": repr(combine)},
            )
        results: list[bool] = []
        check_meta: list[dict[str, Any]] = []
        for check in checks:
            actual, expected, operator, meta = _check_operands(check, context, source)
            matched = compare_values(actual, expected, operator)
            results.append(matched)
            check_meta.append({**meta, "matched": matched})
        matched = all(results) if combine == "all" else any(results)
    else:
        actual, expected, operator, meta = _check_operands(config, context, source)
        matched = compare_values(actual, expected, operator)
        results = [matched]
        check_meta = [{**meta, "matched": matched}]

    skip_on_false = config.get("skip_on_false", True)
    if not isinstance(skip_on_false, bool):
        raise NodeConfigError(
            "skip_on_false must be a boolean",
            details={"field": "skip_on_false", "value": repr(skip_on_false)},
        )
    if not matched and skip_on_false:
        return NodeResult.skip(str(config.get("skip_reason", "condition_false")))
    return {
        "branch": "true" if matched else "false",
        "matched": matched,
        "results": results,
        "checks": check_meta,
    }


def register_handlers(registry: Any) -> None:
    registry.register_kind("condition", "if", if_condition, default=True)

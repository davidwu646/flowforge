"""Multi-way switch branching built on whitelisted condition comparisons.

The runner's skip propagation is binary (a skipped node skips its downstream),
so ``switch`` does not try to prune individual downstream paths itself.
Instead it emits a deterministic ``branch`` name plus a deep copy of the
routed data; downstream ``condition/if`` nodes can gate each path with a
check such as ``{"field": "branch", "operator": "eq", "value": "vip"}``,
reusing the existing skip semantics without changing runner behavior.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from ..engine.models import NodeResult, _thaw_json
from .condition import _check_operands, _condition_input, compare_values
from .errors import NodeConfigError

MAX_SWITCH_CASES = 50
MAX_CASE_CONDITIONS = 50
_BRANCH_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def _validate_branch_name(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not _BRANCH_NAME.match(value):
        raise NodeConfigError(
            f"{field} must be a valid branch name",
            details={"field": field, "value": repr(value)},
        )
    return value


def _validate_match(value: Any, *, field: str) -> str:
    if value not in {"all", "any"}:
        raise NodeConfigError(
            f"{field} must be 'all' or 'any'",
            details={"field": field, "value": repr(value)},
        )
    return str(value)


def _parse_cases(
    config: Mapping[str, Any],
) -> list[tuple[str, list[Mapping[str, Any]], str]]:
    raw_cases = config.get("cases")
    if not isinstance(raw_cases, Sequence) or isinstance(
        raw_cases, (str, bytes, bytearray)
    ):
        raise NodeConfigError(
            "switch cases must be a list",
            details={"field": "cases", "value_type": type(raw_cases).__name__},
        )
    if not raw_cases:
        raise NodeConfigError(
            "switch cases must contain at least one case",
            details={"field": "cases"},
        )
    if len(raw_cases) > MAX_SWITCH_CASES:
        raise NodeConfigError(
            f"switch supports at most {MAX_SWITCH_CASES} cases",
            details={"field": "cases", "count": len(raw_cases)},
        )
    default_match = _validate_match(config.get("match", "all"), field="match")
    cases: list[tuple[str, list[Mapping[str, Any]], str]] = []
    seen: set[str] = set()
    for index, raw_case in enumerate(raw_cases):
        if not isinstance(raw_case, Mapping):
            raise NodeConfigError(
                "switch cases must contain objects",
                details={"field": f"cases[{index}]"},
            )
        name = _validate_branch_name(
            raw_case.get("name"), field=f"cases[{index}].name"
        )
        if name in seen:
            raise NodeConfigError(
                f"duplicate switch case name {name!r}",
                details={"field": f"cases[{index}].name", "value": name},
            )
        seen.add(name)
        raw_conditions = raw_case.get(
            "conditions", raw_case.get("checks")
        )
        if not isinstance(raw_conditions, Sequence) or isinstance(
            raw_conditions, (str, bytes, bytearray)
        ):
            raise NodeConfigError(
                "switch case conditions must be a list",
                details={"field": f"cases[{index}].conditions"},
            )
        if not raw_conditions or not all(
            isinstance(condition, Mapping) for condition in raw_conditions
        ):
            raise NodeConfigError(
                "switch case conditions must contain at least one object",
                details={"field": f"cases[{index}].conditions"},
            )
        if len(raw_conditions) > MAX_CASE_CONDITIONS:
            raise NodeConfigError(
                f"switch case supports at most {MAX_CASE_CONDITIONS} conditions",
                details={
                    "field": f"cases[{index}].conditions",
                    "count": len(raw_conditions),
                },
            )
        match = _validate_match(
            raw_case.get("match", default_match),
            field=f"cases[{index}].match",
        )
        cases.append((name, list(raw_conditions), match))
    return cases


def switch(context: ExecutionContext) -> NodeResult | dict[str, Any]:
    """Route to the first matching case, else the optional default branch.

    Config: ``cases`` (non-empty list of ``{name, conditions, match?}``),
    ``match`` (``all`` default or ``any``, overridable per case), ``default``
    (optional branch name), ``source`` (optional input override, same
    semantics as ``condition/if``) and ``skip_on_no_match`` (default false;
    when true and nothing matches and no default is set, the node is skipped
    so the runner skips downstream nodes).

    Output: ``branch`` (matched case name, default name, or ``None``),
    ``matched``, ``case_index`` (``None`` for default/no match), ``checks``
    metadata for the deciding case, and ``data`` — a deep copy of the routed
    input for downstream nodes.
    """

    config = context.config
    cases = _parse_cases(config)
    case_names = {name for name, _, _ in cases}

    default_branch: str | None = None
    if config.get("default") is not None:
        default_branch = _validate_branch_name(
            config["default"], field="default"
        )
        if default_branch in case_names:
            raise NodeConfigError(
                "switch default must not duplicate a case name",
                details={"field": "default", "value": default_branch},
            )

    skip_on_no_match = config.get("skip_on_no_match", False)
    if not isinstance(skip_on_no_match, bool):
        raise NodeConfigError(
            "skip_on_no_match must be a boolean",
            details={"field": "skip_on_no_match", "value": repr(skip_on_no_match)},
        )

    source = _condition_input(context, config)
    for index, (name, conditions, match) in enumerate(cases):
        results: list[bool] = []
        check_meta: list[dict[str, Any]] = []
        for condition in conditions:
            actual, expected, operator, meta = _check_operands(
                condition, context, source
            )
            matched = compare_values(actual, expected, operator)
            results.append(matched)
            check_meta.append({**meta, "matched": matched})
        if all(results) if match == "all" else any(results):
            return {
                "branch": name,
                "matched": True,
                "case_index": index,
                "checks": check_meta,
                "data": copy.deepcopy(_thaw_json(source)),
            }

    if default_branch is not None:
        return {
            "branch": default_branch,
            "matched": False,
            "case_index": None,
            "checks": [],
            "data": copy.deepcopy(_thaw_json(source)),
        }
    if skip_on_no_match:
        return NodeResult.skip(str(config.get("skip_reason", "switch_no_match")))
    return {
        "branch": None,
        "matched": False,
        "case_index": None,
        "checks": [],
        "data": copy.deepcopy(_thaw_json(source)),
    }


def register_handlers(registry: Any) -> None:
    registry.register_kind("condition", "switch", switch)


__all__ = ["MAX_CASE_CONDITIONS", "MAX_SWITCH_CASES", "register_handlers", "switch"]

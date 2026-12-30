"""Declarative field mapping with bounded execution and built-in transforms."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

from .errors import (
    MappingExecutionError,
    MappingLimitError,
    MappingSpecError,
    TransformError,
    UnknownTransformError,
)
from .jsonpath import (
    ParsedPath,
    PathLimits,
    concrete_parts,
    evaluate,
    parse_path,
    set_value,
)

DEFAULT_MAX_RULES = 1_000
DEFAULT_MAX_DEPTH = 64
DEFAULT_MAX_NODES = 100_000
DEFAULT_MAX_STRING_LENGTH = 1_000_000
DEFAULT_MAX_TEMPLATE_LENGTH = 4_096

_MISSING = object()
_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off", ""})
_COLLISION_STRATEGIES = frozenset({"overwrite", "keep_first", "error", "append_list"})
_OUTCOME_STATUSES = frozenset({"applied", "skipped", "defaulted", "error"})

TransformCallable: TypeAlias = Callable[..., Any]
OutcomeStatus: TypeAlias = Literal["applied", "skipped", "defaulted", "error"]


@dataclass(frozen=True, slots=True)
class MappingLimits:
    """Resource limits for mapping specification compilation and execution."""

    max_rules: int = DEFAULT_MAX_RULES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_nodes: int = DEFAULT_MAX_NODES
    max_string_length: int = DEFAULT_MAX_STRING_LENGTH
    path_limits: PathLimits = PathLimits()

    def __post_init__(self) -> None:
        values = {
            "max_rules": self.max_rules,
            "max_depth": self.max_depth,
            "max_nodes": self.max_nodes,
            "max_string_length": self.max_string_length,
        }
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class RuleOutcome:
    """The result of applying one top-level mapping rule."""

    rule_index: int
    target_path: str
    status: OutcomeStatus
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _OUTCOME_STATUSES:
            raise ValueError(f"Unknown mapping outcome status {self.status!r}")
        if self.status == "error" and not self.error:
            raise ValueError("error outcomes require an error message")
        if self.status != "error" and self.error is not None:
            raise ValueError("only error outcomes may include an error message")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "rule_index": self.rule_index,
            "target_path": self.target_path,
            "status": self.status,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class MappingReport:
    """Per-rule outcomes and aggregated errors from one mapping application."""

    outcomes: tuple[RuleOutcome, ...] = ()

    @property
    def errors(self) -> tuple[str, ...]:
        """Return aggregated error messages in rule order."""

        return tuple(outcome.error for outcome in self.outcomes if outcome.error)

    @property
    def ok(self) -> bool:
        """Return whether every rule completed without error."""

        return not self.errors

    @property
    def error_count(self) -> int:
        """Return the number of failed rules."""

        return len(self.errors)

    def counts(self) -> dict[str, int]:
        """Return counts keyed by outcome status."""

        result = {status: 0 for status in ("applied", "skipped", "defaulted", "error")}
        for outcome in self.outcomes:
            result[outcome.status] += 1
        return result

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "ok": self.ok,
            "counts": self.counts(),
            "errors": list(self.errors),
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
        }


def _transform_error(name: str, message: str, value: Any = _MISSING) -> TransformError:
    details: dict[str, Any] = {"value_type": type(value).__name__} if value is not _MISSING else {}
    return TransformError(message, transform=name, details=details)


def _require_string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise _transform_error(name, f"{name} requires a string value", value)
    return value


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise _transform_error(name, f"{name} does not accept boolean values", value)
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError as error:
            raise _transform_error(name, f"{name} requires a finite number", value) from error
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError as error:
            raise _transform_error(name, f"{name} could not parse a number", value) from error
    else:
        raise _transform_error(name, f"{name} requires a number or numeric string", value)
    if not math.isfinite(number):
        raise _transform_error(name, f"{name} requires a finite number", value)
    return number


def _identity(value: Any, *args: Any, **kwargs: Any) -> Any:
    if args or kwargs:
        raise _transform_error("identity", "identity does not accept arguments", value)
    return value


def _upper(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("upper", "upper does not accept arguments", value)
    return _require_string(value, "upper").upper()


def _lower(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("lower", "lower does not accept arguments", value)
    return _require_string(value, "lower").lower()


def _trim(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("trim", "trim does not accept arguments", value)
    return _require_string(value, "trim").strip()


def _to_int(value: Any, *args: Any, **kwargs: Any) -> int:
    if args or kwargs:
        raise _transform_error("to_int", "to_int does not accept arguments", value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _transform_error("to_int", "to_int requires a finite number", value)
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError as error:
            raise _transform_error("to_int", "to_int could not parse an integer", value) from error
    raise _transform_error("to_int", "to_int requires an integer, float, bool, or string", value)


def _to_float(value: Any, *args: Any, **kwargs: Any) -> float:
    if args or kwargs:
        raise _transform_error("to_float", "to_float does not accept arguments", value)
    return _finite_float(value, "to_float")


def _to_str(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("to_str", "to_str does not accept arguments", value)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float)):
        return str(value)
    raise _transform_error("to_str", "to_str accepts only scalar values", value)


def _to_bool(value: Any, *args: Any, **kwargs: Any) -> bool:
    if args or kwargs:
        raise _transform_error("to_bool", "to_bool does not accept arguments", value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
    raise _transform_error("to_bool", "to_bool could not interpret the value as boolean", value)


def _parse_datetime_value(value: Any, name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min, tzinfo=timezone.utc)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            raise _transform_error(name, f"{name} requires a finite epoch value", value)
        try:
            parsed = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as error:
            raise _transform_error(name, f"{name} epoch value is out of range", value) from error
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise _transform_error(name, f"{name} requires a non-empty date string", value)
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as error:
            raise _transform_error(name, f"{name} could not parse an ISO 8601 date", value) from error
    else:
        raise _transform_error(name, f"{name} requires a date, datetime, epoch value, or ISO string", value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_date(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("iso_date", "iso_date does not accept arguments", value)
    return _parse_datetime_value(value, "iso_date").date().isoformat()


def _epoch_ms(value: Any, *args: Any, **kwargs: Any) -> int:
    if args or kwargs:
        raise _transform_error("epoch_ms", "epoch_ms does not accept arguments", value)
    parsed = _parse_datetime_value(value, "epoch_ms")
    return int(round(parsed.timestamp() * 1000.0))


def _split(value: Any, *args: Any, **kwargs: Any) -> list[str]:
    if len(args) > 2 or kwargs:
        raise _transform_error("split", "split accepts at most delimiter and maxsplit arguments", value)
    text = _require_string(value, "split")
    delimiter = args[0] if args else ","
    maxsplit = args[1] if len(args) > 1 else -1
    if not isinstance(delimiter, str) or delimiter == "":
        raise _transform_error("split", "split delimiter must be a non-empty string", value)
    if isinstance(maxsplit, bool) or not isinstance(maxsplit, int):
        raise _transform_error("split", "split maxsplit must be an integer", value)
    return text.split(delimiter, maxsplit)


def _join(value: Any, *args: Any, **kwargs: Any) -> str:
    if len(args) > 1 or kwargs:
        raise _transform_error("join", "join accepts at most one delimiter argument", value)
    if not isinstance(value, (list, tuple)):
        raise _transform_error("join", "join requires a list or tuple", value)
    delimiter = args[0] if args else ","
    if not isinstance(delimiter, str):
        raise _transform_error("join", "join delimiter must be a string", value)
    output: list[str] = []
    for item in value:
        if isinstance(item, (dict, list, tuple, set)):
            raise _transform_error("join", "join items must be scalar values", value)
        output.append("" if item is None else str(item))
    return delimiter.join(output)


def _first(value: Any, *args: Any, **kwargs: Any) -> Any:
    if args or kwargs:
        raise _transform_error("first", "first does not accept arguments", value)
    if not isinstance(value, (list, tuple)):
        raise _transform_error("first", "first requires a list or tuple", value)
    if not value:
        raise _transform_error("first", "first requires a non-empty list", value)
    return value[0]


def _last(value: Any, *args: Any, **kwargs: Any) -> Any:
    if args or kwargs:
        raise _transform_error("last", "last does not accept arguments", value)
    if not isinstance(value, (list, tuple)):
        raise _transform_error("last", "last requires a list or tuple", value)
    if not value:
        raise _transform_error("last", "last requires a non-empty list", value)
    return value[-1]


def _length(value: Any, *args: Any, **kwargs: Any) -> int:
    if args or kwargs:
        raise _transform_error("length", "length does not accept arguments", value)
    if not isinstance(value, (str, list, tuple, dict)):
        raise _transform_error("length", "length requires a string, list, tuple, or dict", value)
    return len(value)


def _round2(value: Any, *args: Any, **kwargs: Any) -> float:
    if args or kwargs:
        raise _transform_error("round2", "round2 does not accept arguments", value)
    number = _finite_float(value, "round2")
    try:
        decimal_value = Decimal(str(number))
        with localcontext() as context:
            context.prec = max(
                28,
                len(decimal_value.as_tuple().digits) + max(0, decimal_value.adjusted()) + 4,
            )
            rounded = decimal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return round(number, 2)
    return float(rounded)


def _redact(value: Any, *args: Any, **kwargs: Any) -> Any:
    if len(args) > 2 or kwargs:
        raise _transform_error("redact", "redact accepts at most mask and visible arguments", value)
    if value is None:
        return None
    mask = args[0] if args else "***"
    visible = args[1] if len(args) > 1 else 0
    if not isinstance(mask, str):
        raise _transform_error("redact", "redact mask must be a string", value)
    if isinstance(visible, bool) or not isinstance(visible, int) or visible < 0:
        raise _transform_error("redact", "redact visible count must be a non-negative integer", value)
    text = value if isinstance(value, str) else str(value)
    if visible == 0:
        return mask
    return mask + text[-visible:]


def _hash_sha256(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("hash_sha256", "hash_sha256 does not accept arguments", value)
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = str(value).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _json_encode(value: Any, *args: Any, **kwargs: Any) -> str:
    if args or kwargs:
        raise _transform_error("json_encode", "json_encode does not accept arguments", value)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise _transform_error("json_encode", "json_encode requires JSON-compatible data", value) from error


def _json_decode(value: Any, *args: Any, **kwargs: Any) -> Any:
    if args or kwargs:
        raise _transform_error("json_decode", "json_decode does not accept arguments", value)
    text = _require_string(value, "json_decode")
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError) as error:
        raise _transform_error("json_decode", "json_decode received invalid JSON", value) from error


DEFAULT_TRANSFORMS: Mapping[str, TransformCallable] = MappingProxyType(
    {
        "identity": _identity,
        "upper": _upper,
        "lower": _lower,
        "trim": _trim,
        "to_int": _to_int,
        "to_float": _to_float,
        "to_str": _to_str,
        "to_bool": _to_bool,
        "iso_date": _iso_date,
        "epoch_ms": _epoch_ms,
        "split": _split,
        "join": _join,
        "first": _first,
        "last": _last,
        "length": _length,
        "round2": _round2,
        "redact": _redact,
        "hash_sha256": _hash_sha256,
        "json_encode": _json_encode,
        "json_decode": _json_decode,
    }
)
TRANSFORMS = DEFAULT_TRANSFORMS


def transform_names() -> tuple[str, ...]:
    """Return the sorted names of all built-in transforms."""

    return tuple(sorted(DEFAULT_TRANSFORMS))


@dataclass(frozen=True, slots=True)
class _TemplateLiteral:
    text: str


@dataclass(frozen=True, slots=True)
class _TemplatePlaceholder:
    path: ParsedPath


_TemplatePart: TypeAlias = _TemplateLiteral | _TemplatePlaceholder


def _parse_template(template: str, limits: MappingLimits) -> tuple[_TemplatePart, ...]:
    if len(template) > DEFAULT_MAX_TEMPLATE_LENGTH:
        raise MappingSpecError(
            f"template exceeds maximum length {DEFAULT_MAX_TEMPLATE_LENGTH}",
            details={"max_template_length": DEFAULT_MAX_TEMPLATE_LENGTH},
        )
    parts: list[_TemplatePart] = []
    literal: list[str] = []
    position = 0
    while position < len(template):
        character = template[position]
        if character == "{":
            if position + 1 < len(template) and template[position + 1] == "{":
                literal.append("{")
                position += 2
                continue
            if literal:
                parts.append(_TemplateLiteral("".join(literal)))
                literal = []
            closing = template.find("}", position + 1)
            if closing < 0:
                raise MappingSpecError(
                    "template has an unterminated placeholder",
                    details={"position": position},
                )
            expression = template[position + 1 : closing].strip()
            if not expression:
                raise MappingSpecError(
                    "template placeholder cannot be empty",
                    details={"position": position},
                )
            if "{" in expression or "}" in expression:
                raise MappingSpecError(
                    "template placeholders cannot be nested",
                    details={"position": position},
                )
            if not expression.startswith("$"):
                expression = "$." + expression
            try:
                parsed = parse_path(expression, limits=limits.path_limits)
            except Exception as error:
                raise MappingSpecError(
                    "template placeholder contains an invalid path",
                    details={"placeholder": expression, "cause": str(error)},
                ) from error
            parts.append(_TemplatePlaceholder(parsed))
            position = closing + 1
            continue
        if character == "}":
            if position + 1 < len(template) and template[position + 1] == "}":
                literal.append("}")
                position += 2
                continue
            raise MappingSpecError(
                "template contains an unmatched '}'",
                details={"position": position},
            )
        literal.append(character)
        position += 1
    if literal:
        parts.append(_TemplateLiteral("".join(literal)))
    return tuple(parts)


def _render_template(parts: tuple[_TemplatePart, ...], source: Any) -> Any:
    output: list[str] = []
    for part in parts:
        if isinstance(part, _TemplateLiteral):
            output.append(part.text)
            continue
        matches = evaluate(source, part.path)
        if not matches:
            return _MISSING
        value = matches[0][1]
        if isinstance(value, (dict, list, tuple)):
            output.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
        elif value is None:
            output.append("")
        else:
            output.append(str(value))
    return "".join(output)


@dataclass(frozen=True, slots=True)
class _Condition:
    path: ParsedPath | None
    check_exists: bool
    expect_exists: bool
    check_equals: bool
    expected: Any


def _compile_condition(
    raw: Any,
    *,
    rule_source: ParsedPath | None,
    rule_index: int,
    path_limits: PathLimits,
) -> _Condition:
    if not isinstance(raw, Mapping):
        raise MappingSpecError("condition must be an object", rule_index=rule_index)
    allowed = {
        "exists",
        "path",
        "source",
        "source_path",
        "equals",
        "operator",
        "op",
        "value",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise MappingSpecError(
            "condition contains unsupported keys",
            rule_index=rule_index,
            details={"keys": sorted(unknown)},
        )
    path_keys = [key for key in ("path", "source", "source_path") if key in raw]
    if len(path_keys) > 1:
        raise MappingSpecError(
            "condition may specify only one of path, source, or source_path",
            rule_index=rule_index,
        )
    path_value = raw[path_keys[0]] if path_keys else None
    exists_value = raw.get("exists")
    check_exists = "exists" in raw
    expect_exists = True
    check_equals = "equals" in raw
    operator = raw.get("operator", raw.get("op"))
    if operator is not None:
        if operator == "exists":
            check_exists = True
        elif operator == "equals":
            check_equals = True
        else:
            raise MappingSpecError(
                "condition operator must be 'exists' or 'equals'",
                rule_index=rule_index,
                details={"operator": operator},
            )
    if "value" in raw and "equals" not in raw and not check_exists:
        check_equals = True
    if "exists" in raw:
        if isinstance(exists_value, str):
            if path_value is not None:
                raise MappingSpecError(
                    "condition may not specify both path and exists path",
                    rule_index=rule_index,
                )
            path_value = exists_value
        elif isinstance(exists_value, bool):
            expect_exists = exists_value
            if not exists_value and check_equals:
                raise MappingSpecError(
                    "condition cannot combine exists=false with equals",
                    rule_index=rule_index,
                )
        else:
            raise MappingSpecError(
                "condition exists must be a path string or boolean",
                rule_index=rule_index,
            )
    if not check_exists and not check_equals:
        raise MappingSpecError(
            "condition must check exists or equals",
            rule_index=rule_index,
        )
    parsed_path: ParsedPath | None
    if path_value is None:
        if check_exists:
            raise MappingSpecError(
                "condition exists requires a path",
                rule_index=rule_index,
            )
        parsed_path = rule_source
        if parsed_path is None:
            raise MappingSpecError(
                "condition equals requires a path when the rule has no source_path",
                rule_index=rule_index,
            )
    else:
        if not isinstance(path_value, str) or not path_value:
            raise MappingSpecError(
                "condition path must be a non-empty string",
                rule_index=rule_index,
            )
        try:
            parsed_path = parse_path(path_value, limits=path_limits)
        except Exception as error:
            raise MappingSpecError(
                "condition path is invalid",
                rule_index=rule_index,
                details={"path": path_value, "cause": str(error)},
            ) from error
    expected = raw.get("equals", raw.get("value")) if check_equals else None
    return _Condition(parsed_path, check_exists, expect_exists, check_equals, expected)


def _condition_passes(condition: _Condition, source: Any) -> bool:
    if condition.path is None:
        return True
    matches = evaluate(source, condition.path)
    exists = bool(matches)
    if condition.check_exists:
        if exists is not condition.expect_exists:
            return False
        if not condition.expect_exists:
            return True
    if condition.check_equals:
        if not exists or not _json_equal(matches[0][1], condition.expected):
            return False
    return True


def _json_equal(left: Any, right: Any) -> bool:
    if (
        isinstance(left, (int, float))
        and not isinstance(left, bool)
        and isinstance(right, (int, float))
        and not isinstance(right, bool)
    ):
        return left == right
    if type(left) is not type(right):
        return False
    try:
        return bool(left == right)
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class _ArraySpec:
    rules: tuple[_CompiledRule, ...]
    element_path: ParsedPath | None


@dataclass(frozen=True, slots=True)
class _CompiledRule:
    index: int
    target_path: str
    target_parts: tuple[str | int, ...]
    source_kind: Literal["path", "constant", "template", "array"]
    source_path: ParsedPath | None
    constant: Any
    template: tuple[_TemplatePart, ...] | None
    transform_name: str | None
    transform: TransformCallable | None
    transform_args: tuple[Any, ...]
    transform_kwargs: dict[str, Any]
    required: bool
    default_present: bool
    default: Any
    condition: _Condition | None
    collision: str
    array: _ArraySpec | None


def _is_plain_ascii_key(value: str) -> bool:
    return (
        bool(value)
        and value.isascii()
        and (value[0].isalpha() or value[0] == "_")
        and all(character.isalnum() or character in "_-" for character in value)
    )


def _format_parts(parts: Sequence[str | int]) -> str:
    output = "$"
    for part in parts:
        if isinstance(part, int):
            output += f"[{part}]"
        elif _is_plain_ascii_key(part):
            output += f".{part}"
        else:
            output += f"[{json.dumps(part, ensure_ascii=False)}]"
    return output


class _Compiler:
    def __init__(
        self,
        transforms: Mapping[str, TransformCallable],
        collision: str,
        limits: MappingLimits,
        *,
        allow_duplicate_targets: bool,
    ) -> None:
        self.transforms = transforms
        self.collision = collision
        self.limits = limits
        self.allow_duplicate_targets = allow_duplicate_targets
        self.rule_count = 0

    def compile_rules(
        self,
        raw_rules: Any,
        *,
        depth: int,
        parent_index: int | None = None,
    ) -> tuple[_CompiledRule, ...]:
        if depth > self.limits.max_depth:
            raise MappingLimitError(
                f"mapping specification exceeds maximum depth {self.limits.max_depth}",
                details={"max_depth": self.limits.max_depth},
            )
        if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes, bytearray)):
            raise MappingSpecError("rules must be a list")
        compiled: list[_CompiledRule] = []
        seen_targets: dict[tuple[str | int, ...], int] = {}
        for local_index, raw_rule in enumerate(raw_rules):
            self.rule_count += 1
            if self.rule_count > self.limits.max_rules:
                raise MappingLimitError(
                    f"mapping specification exceeds rule limit {self.limits.max_rules}",
                    details={"max_rules": self.limits.max_rules},
                )
            rule_index = parent_index if parent_index is not None else local_index
            rule = self._compile_rule(raw_rule, rule_index, depth)
            if rule.target_parts in seen_targets and not self.allow_duplicate_targets:
                first = seen_targets[rule.target_parts]
                raise MappingSpecError(
                    "duplicate target path in mapping specification",
                    rule_index=local_index,
                    target_path=rule.target_path,
                    details={"first_index": first, "duplicate_index": local_index},
                )
            seen_targets[rule.target_parts] = local_index
            compiled.append(rule)
        return tuple(compiled)

    def _compile_rule(self, raw: Any, rule_index: int, depth: int) -> _CompiledRule:
        if not isinstance(raw, Mapping):
            raise MappingSpecError("mapping rule must be an object", rule_index=rule_index)
        if any(not isinstance(key, str) for key in raw):
            raise MappingSpecError("mapping rule keys must be strings", rule_index=rule_index)
        allowed = {
            "target_path",
            "source_path",
            "constant",
            "template",
            "transform",
            "transform_args",
            "transform_kwargs",
            "required",
            "default",
            "condition",
            "on_collision",
            "collision",
            "merge_strategy",
            "array",
            "array_mapping",
        }
        unknown = set(raw) - allowed
        if unknown:
            raise MappingSpecError(
                "mapping rule contains unsupported keys",
                rule_index=rule_index,
                details={"keys": sorted(unknown)},
            )
        target_raw = raw.get("target_path")
        if not isinstance(target_raw, str) or not target_raw:
            raise MappingSpecError(
                "mapping rule requires a non-empty target_path",
                rule_index=rule_index,
            )
        if target_raw.startswith("$"):
            normalized_target = target_raw
        elif target_raw.startswith("["):
            normalized_target = "$" + target_raw
        else:
            normalized_target = "$." + target_raw
        try:
            target_parts = concrete_parts(
                normalized_target,
                for_write=True,
                limits=self.limits.path_limits,
            )
        except Exception as error:
            raise MappingSpecError(
                "mapping target_path must be a concrete, safe path",
                rule_index=rule_index,
                target_path=target_raw,
                details={"cause": str(error)},
            ) from error
        if not target_parts:
            raise MappingSpecError(
                "mapping target_path must select a field or index below the root",
                rule_index=rule_index,
                target_path=target_raw,
            )
        if not isinstance(target_parts[0], str):
            raise MappingSpecError(
                "mapping target_path must begin with a root field",
                rule_index=rule_index,
                target_path=target_raw,
            )
        target_path = _format_parts(target_parts)
        source_keys = [key for key in ("source_path", "constant", "template") if key in raw]
        if "array" in raw and "array_mapping" in raw:
            raise MappingSpecError(
                "mapping rule may specify only one of array or array_mapping",
                rule_index=rule_index,
                target_path=target_path,
            )
        has_array = "array" in raw or "array_mapping" in raw
        if len(source_keys) > 1:
            raise MappingSpecError(
                "mapping rule may specify only one of source_path, constant, or template",
                rule_index=rule_index,
                target_path=target_path,
            )
        if has_array and source_keys != ["source_path"]:
            raise MappingSpecError(
                "array mapping rules require exactly source_path",
                rule_index=rule_index,
                target_path=target_path,
            )
        if not source_keys and not has_array:
            raise MappingSpecError(
                "mapping rule requires source_path, constant, template, or array",
                rule_index=rule_index,
                target_path=target_path,
            )
        source_path: ParsedPath | None = None
        source_kind: Literal["path", "constant", "template", "array"]
        constant: Any = None
        template: tuple[_TemplatePart, ...] | None = None
        array_spec: _ArraySpec | None = None
        if "source_path" in raw:
            source_raw = raw["source_path"]
            if not isinstance(source_raw, str) or not source_raw:
                raise MappingSpecError(
                    "source_path must be a non-empty string",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            try:
                source_path = parse_path(source_raw, limits=self.limits.path_limits)
            except Exception as error:
                raise MappingSpecError(
                    "source_path is invalid",
                    rule_index=rule_index,
                    target_path=target_path,
                    details={"source_path": source_raw, "cause": str(error)},
                ) from error
        if "constant" in raw:
            source_kind = "constant"
            constant = copy.deepcopy(raw["constant"])
            _check_structure(constant, self.limits)
        elif "template" in raw:
            source_kind = "template"
            template_raw = raw["template"]
            if not isinstance(template_raw, str):
                raise MappingSpecError(
                    "template must be a string",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            template = _parse_template(template_raw, self.limits)
        elif has_array:
            source_kind = "array"
            array_raw = raw.get("array", raw.get("array_mapping"))
            if not isinstance(array_raw, Mapping):
                raise MappingSpecError(
                    "array must be an object with rules",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            array_allowed = {"rules", "element_path"}
            array_unknown = set(array_raw) - array_allowed
            if array_unknown:
                raise MappingSpecError(
                    "array mapping contains unsupported keys",
                    rule_index=rule_index,
                    target_path=target_path,
                    details={"keys": sorted(array_unknown)},
                )
            element_path: ParsedPath | None = None
            if "element_path" in array_raw:
                element_raw = array_raw["element_path"]
                if not isinstance(element_raw, str) or not element_raw:
                    raise MappingSpecError(
                        "array element_path must be a non-empty string",
                        rule_index=rule_index,
                        target_path=target_path,
                    )
                try:
                    element_path = parse_path(element_raw, limits=self.limits.path_limits)
                except Exception as error:
                    raise MappingSpecError(
                        "array element_path is invalid",
                        rule_index=rule_index,
                        target_path=target_path,
                        details={"element_path": element_raw, "cause": str(error)},
                    ) from error
            subrules = self.compile_rules(
                array_raw.get("rules"),
                depth=depth + 1,
                parent_index=rule_index,
            )
            array_spec = _ArraySpec(subrules, element_path)
        else:
            source_kind = "path"
        transform_name: str | None = None
        transform: TransformCallable | None = None
        transform_args: tuple[Any, ...] = ()
        transform_kwargs: dict[str, Any] = {}
        if "transform" in raw:
            transform_raw = raw["transform"]
            if not isinstance(transform_raw, str) or not transform_raw:
                raise MappingSpecError(
                    "transform must be a non-empty string",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            if transform_raw not in self.transforms:
                raise UnknownTransformError(
                    f"unknown transform {transform_raw!r}",
                    rule_index=rule_index,
                    target_path=target_path,
                    details={"transform": transform_raw},
                )
            transform_name = transform_raw
            transform = self.transforms[transform_raw]
            args_raw = raw.get("transform_args", [])
            if not isinstance(args_raw, Sequence) or isinstance(args_raw, (str, bytes, bytearray)):
                raise MappingSpecError(
                    "transform_args must be a list",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            transform_args = tuple(copy.deepcopy(args_raw))
            kwargs_raw = raw.get("transform_kwargs", {})
            if not isinstance(kwargs_raw, Mapping) or any(not isinstance(key, str) for key in kwargs_raw):
                raise MappingSpecError(
                    "transform_kwargs must be an object with string keys",
                    rule_index=rule_index,
                    target_path=target_path,
                )
            transform_kwargs = copy.deepcopy(dict(kwargs_raw))
        required = raw.get("required", False)
        if not isinstance(required, bool):
            raise MappingSpecError(
                "required must be a boolean",
                rule_index=rule_index,
                target_path=target_path,
            )
        condition = None
        if "condition" in raw:
            condition = _compile_condition(
                raw["condition"],
                rule_source=source_path,
                rule_index=rule_index,
                path_limits=self.limits.path_limits,
            )
        collision_keys = [
            key for key in ("on_collision", "collision", "merge_strategy") if key in raw
        ]
        if len(collision_keys) > 1:
            raise MappingSpecError(
                "mapping rule may specify only one collision strategy",
                rule_index=rule_index,
                target_path=target_path,
            )
        collision = raw[collision_keys[0]] if collision_keys else self.collision
        if collision not in _COLLISION_STRATEGIES:
            raise MappingSpecError(
                "on_collision must be overwrite, keep_first, error, or append_list",
                rule_index=rule_index,
                target_path=target_path,
                details={"on_collision": collision},
            )
        return _CompiledRule(
            index=rule_index,
            target_path=target_path,
            target_parts=target_parts,
            source_kind=source_kind,
            source_path=source_path,
            constant=constant,
            template=template,
            transform_name=transform_name,
            transform=transform,
            transform_args=transform_args,
            transform_kwargs=transform_kwargs,
            required=required,
            default_present="default" in raw,
            default=copy.deepcopy(raw.get("default")),
            condition=condition,
            collision=collision,
            array=array_spec,
        )


def _check_structure(value: Any, limits: MappingLimits) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if visited > limits.max_nodes:
            raise MappingLimitError(
                f"mapping data exceeds node limit {limits.max_nodes}",
                details={"max_nodes": limits.max_nodes},
            )
        if depth > limits.max_depth:
            raise MappingLimitError(
                f"mapping data exceeds maximum depth {limits.max_depth}",
                details={"max_depth": limits.max_depth},
            )
        if isinstance(current, str):
            if len(current) > limits.max_string_length:
                raise MappingLimitError(
                    f"mapping data exceeds string length limit {limits.max_string_length}",
                    details={"max_string_length": limits.max_string_length},
                )
        elif isinstance(current, Mapping):
            for key, child in current.items():
                if isinstance(key, str) and len(key) > limits.max_string_length:
                    raise MappingLimitError(
                        f"mapping key exceeds string length limit {limits.max_string_length}",
                        details={"max_string_length": limits.max_string_length},
                    )
                stack.append((child, depth + 1))
        elif isinstance(current, (list, tuple)):
            stack.extend((child, depth + 1) for child in current)


def _get_concrete(root: Any, parts: Sequence[str | int]) -> tuple[bool, Any, bool]:
    current = root
    for part in parts:
        if isinstance(part, str):
            if not isinstance(current, dict):
                return False, None, True
            if part not in current:
                return False, None, False
            current = current[part]
        else:
            if not isinstance(current, list):
                return False, None, True
            index = part + len(current) if part < 0 else part
            if not 0 <= index < len(current):
                return False, None, False
            current = current[index]
    return True, current, False


def _write_target(
    result: dict[str, Any],
    rule: _CompiledRule,
    value: Any,
) -> OutcomeStatus:
    exists, existing, blocked = _get_concrete(result, rule.target_parts)
    if rule.collision == "keep_first" and (exists or blocked):
        return "skipped"
    if rule.collision == "error" and (exists or blocked):
        raise MappingExecutionError(
            f"collision at target {rule.target_path}",
            rule_index=rule.index,
            target_path=rule.target_path,
        )
    if rule.collision == "append_list" and (exists or blocked):
        if blocked or not isinstance(existing, list):
            raise MappingExecutionError(
                f"cannot append to non-list target {rule.target_path}",
                rule_index=rule.index,
                target_path=rule.target_path,
            )
        existing.append(copy.deepcopy(value))
        return "applied"
    if rule.collision == "append_list":
        try:
            set_value(result, rule.target_path, [copy.deepcopy(value)], create_missing=True)
        except Exception as error:
            raise MappingExecutionError(
                f"could not write target {rule.target_path}: {error}",
                rule_index=rule.index,
                target_path=rule.target_path,
                cause=error,
            ) from error
        return "applied"
    try:
        set_value(
            result,
            rule.target_path,
            copy.deepcopy(value),
            create_missing=True,
        )
    except Exception as error:
        raise MappingExecutionError(
            f"could not write target {rule.target_path}: {error}",
            rule_index=rule.index,
            target_path=rule.target_path,
            cause=error,
        ) from error
    return "applied"


class MappingEngine:
    """Compile and apply a declarative list of mapping rules.

    ``spec`` may be a list of rule dictionaries or a dictionary containing a
    ``rules`` list plus optional ``collision`` and ``strict`` defaults. The
    specification is validated completely at construction time.
    """

    def __init__(
        self,
        spec: Sequence[Mapping[str, Any]] | Mapping[str, Any],
        *,
        strict: bool | None = None,
        collision: str | None = None,
        merge_strategy: str | None = None,
        transforms: Mapping[str, TransformCallable] | None = None,
        limits: MappingLimits | None = None,
    ) -> None:
        self.limits = limits or MappingLimits()
        spec_collision = "overwrite"
        spec_strict = False
        collision_explicit = collision is not None or merge_strategy is not None
        if collision is not None and merge_strategy is not None and collision != merge_strategy:
            raise MappingSpecError("collision and merge_strategy disagree")
        if isinstance(spec, Mapping):
            allowed_spec_keys = {"rules", "collision", "merge_strategy", "strict"}
            unknown_spec = set(spec) - allowed_spec_keys
            if unknown_spec:
                raise MappingSpecError(
                    "mapping specification contains unsupported keys",
                    details={"keys": sorted(unknown_spec)},
                )
            raw_rules = spec.get("rules")
            spec_collision = spec.get("collision", "overwrite")
            if "merge_strategy" in spec:
                if "collision" in spec and spec["collision"] != spec["merge_strategy"]:
                    raise MappingSpecError("spec collision and merge_strategy disagree")
                spec_collision = spec["merge_strategy"]
                collision_explicit = True
            if "collision" in spec:
                collision_explicit = True
            spec_strict = spec.get("strict", False)
            if not isinstance(spec_strict, bool):
                raise MappingSpecError("spec strict must be a boolean")
        else:
            raw_rules = spec
        resolved_collision = (
            collision
            if collision is not None
            else merge_strategy if merge_strategy is not None else spec_collision
        )
        if resolved_collision not in _COLLISION_STRATEGIES:
            raise MappingSpecError(
                "collision must be overwrite, keep_first, error, or append_list",
                details={"collision": resolved_collision},
            )
        self.collision = resolved_collision
        self.strict = spec_strict if strict is None else strict
        if not isinstance(self.strict, bool):
            raise MappingSpecError("strict must be a boolean")
        registry: dict[str, TransformCallable] = dict(DEFAULT_TRANSFORMS)
        if transforms is not None:
            for name, function in transforms.items():
                if not isinstance(name, str) or not name or not callable(function):
                    raise MappingSpecError(
                        "custom transforms must map non-empty names to callables",
                        details={"name": repr(name)},
                    )
                registry[name] = function
        def rules_have_collision_setting(rules: Any, depth: int = 0) -> bool:
            if depth > self.limits.max_depth or not isinstance(rules, Sequence):
                return False
            if isinstance(rules, (str, bytes, bytearray)):
                return False
            for raw_rule in rules:
                if not isinstance(raw_rule, Mapping):
                    continue
                if any(
                    key in raw_rule
                    for key in ("on_collision", "collision", "merge_strategy")
                ):
                    return True
                nested = raw_rule.get("array", raw_rule.get("array_mapping"))
                if isinstance(nested, Mapping) and rules_have_collision_setting(
                    nested.get("rules"), depth + 1
                ):
                    return True
            return False

        allow_duplicates = collision_explicit or rules_have_collision_setting(raw_rules)
        compiler = _Compiler(
            registry,
            resolved_collision,
            self.limits,
            allow_duplicate_targets=allow_duplicates,
        )
        self._rules = compiler.compile_rules(raw_rules, depth=0)

    @property
    def rules(self) -> tuple[Mapping[str, Any], ...]:
        """Return shallow public descriptions of compiled rules."""

        return tuple(
            {
                "target_path": rule.target_path,
                "source_kind": rule.source_kind,
                "required": rule.required,
                "transform": rule.transform_name,
                "on_collision": rule.collision,
            }
            for rule in self._rules
        )

    def apply(self, source: Any) -> tuple[dict[str, Any], MappingReport]:
        """Apply all mapping rules and return ``(result, report)``.

        Structural or input-limit failures always raise. Rule-level failures
        raise :class:`MappingExecutionError` on the first error in strict mode;
        lenient mode records them in the report and continues.
        """

        _check_structure(source, self.limits)
        result: dict[str, Any] = {}
        outcomes: list[RuleOutcome] = []
        for rule in self._rules:
            try:
                status = self._apply_rule(rule, source, result)
            except MappingExecutionError as error:
                outcome = RuleOutcome(rule.index, rule.target_path, "error", str(error))
                outcomes.append(outcome)
                if self.strict:
                    report = MappingReport(tuple(outcomes))
                    raise MappingExecutionError(
                        f"mapping rule {rule.index} ({rule.target_path}) failed: {error}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                        cause=error,
                        report=report,
                    ) from error
                continue
            outcomes.append(RuleOutcome(rule.index, rule.target_path, status))
        _check_structure(result, self.limits)
        return result, MappingReport(tuple(outcomes))

    def _apply_rule(self, rule: _CompiledRule, source: Any, result: dict[str, Any]) -> OutcomeStatus:
        if rule.condition is not None and not _condition_passes(rule.condition, source):
            return "skipped"
        status: OutcomeStatus
        if rule.source_kind == "constant":
            selected: Any = copy.deepcopy(rule.constant)
            status = "applied"
        elif rule.source_kind == "template":
            assert rule.template is not None
            selected = _render_template(rule.template, source)
            if selected is _MISSING:
                if rule.default_present:
                    selected = copy.deepcopy(rule.default)
                    status = "defaulted"
                elif rule.required:
                    raise MappingExecutionError(
                        f"required template source is missing for {rule.target_path}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                    )
                else:
                    return "skipped"
            else:
                status = "applied"
        elif rule.source_kind == "array":
            assert rule.source_path is not None and rule.array is not None
            matches = evaluate(source, rule.source_path)
            if not matches:
                if rule.default_present:
                    selected = copy.deepcopy(rule.default)
                    status = "defaulted"
                elif rule.required:
                    raise MappingExecutionError(
                        f"required array source is missing for {rule.target_path}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                    )
                else:
                    return "skipped"
            else:
                source_list = matches[0][1]
                if not isinstance(source_list, (list, tuple)):
                    raise MappingExecutionError(
                        f"array source for {rule.target_path} is not a list",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                    )
                selected = self._map_array(rule, list(source_list))
                status = "applied"
        else:
            assert rule.source_path is not None
            matches = evaluate(source, rule.source_path)
            if not matches:
                if rule.default_present:
                    selected = copy.deepcopy(rule.default)
                    status = "defaulted"
                elif rule.required:
                    raise MappingExecutionError(
                        f"required source is missing for {rule.target_path}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                    )
                else:
                    return "skipped"
            else:
                selected = copy.deepcopy(matches[0][1])
                status = "applied"
        if rule.transform is not None:
            assert rule.transform_name is not None
            try:
                selected = rule.transform(
                    selected,
                    *copy.deepcopy(rule.transform_args),
                    **copy.deepcopy(rule.transform_kwargs),
                )
            except TransformError as error:
                raise MappingExecutionError(
                    f"transform {rule.transform_name!r} failed: {error}",
                    rule_index=rule.index,
                    target_path=rule.target_path,
                    cause=error,
                ) from error
            except Exception as error:
                raise MappingExecutionError(
                    f"transform {rule.transform_name!r} raised {type(error).__name__}: {error}",
                    rule_index=rule.index,
                    target_path=rule.target_path,
                    cause=error,
                ) from error
            _check_structure(selected, self.limits)
        written_status = _write_target(result, rule, selected)
        if written_status == "skipped":
            return "skipped"
        return status

    def _map_array(self, rule: _CompiledRule, source_list: list[Any]) -> list[Any]:
        assert rule.array is not None
        mapped: list[Any] = []
        sub_errors: list[MappingExecutionError] = []
        for element_index, element in enumerate(source_list):
            item_source = element
            if rule.array.element_path is not None:
                matches = evaluate(element, rule.array.element_path)
                if not matches:
                    error = MappingExecutionError(
                        f"array element {element_index} is missing element_path for {rule.target_path}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                    )
                    if self.strict:
                        raise error
                    sub_errors.append(error)
                    mapped.append({})
                    continue
                item_source = matches[0][1]
            item_result: dict[str, Any] = {}
            for subrule in rule.array.rules:
                try:
                    self._apply_rule(subrule, item_source, item_result)
                except MappingExecutionError as error:
                    wrapped = MappingExecutionError(
                        f"array element {element_index} rule {subrule.index} "
                        f"({subrule.target_path}) failed: {error}",
                        rule_index=rule.index,
                        target_path=rule.target_path,
                        cause=error,
                    )
                    if self.strict:
                        raise wrapped from error
                    sub_errors.append(wrapped)
            mapped.append(item_result)
        if sub_errors:
            raise sub_errors[0]
        return mapped


def apply_mapping(
    source: Any,
    spec: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    **kwargs: Any,
) -> tuple[dict[str, Any], MappingReport]:
    """Apply a mapping specification in one call."""

    return MappingEngine(spec, **kwargs).apply(source)


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "DEFAULT_MAX_RULES",
    "DEFAULT_MAX_STRING_LENGTH",
    "DEFAULT_MAX_TEMPLATE_LENGTH",
    "DEFAULT_TRANSFORMS",
    "MappingEngine",
    "MappingLimits",
    "MappingReport",
    "OutcomeStatus",
    "RuleOutcome",
    "TransformCallable",
    "TRANSFORMS",
    "apply_mapping",
    "transform_names",
]

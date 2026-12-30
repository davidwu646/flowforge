"""Validated builtin functions and custom-function registry for expressions."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Protocol, TypeAlias

from .errors import (
    EvaluationError,
    ExpressionError,
    FunctionArityError,
    FunctionError,
    FunctionRegistrationError,
    FunctionTypeError,
    ResultSizeError,
    SandboxLimitError,
    SourcePosition,
    TypeEvaluationError,
    UnknownFunctionError,
)

DEFAULT_MAX_STRING_LENGTH = 10_000
DEFAULT_MAX_COLLECTION_ITEMS = 1_000
DEFAULT_MAX_COLLECTION_DEPTH = 64
DEFAULT_MAX_RESULT_BYTES = 100_000
DEFAULT_MAX_INTEGER_BITS = 4_096
DEFAULT_MAX_POWER_EXPONENT = 64
MAX_FUNCTION_NAME_LENGTH = 64
MAX_FORMAT_DECIMALS = 15
MAX_DATE_ADD_DAYS = 1_000_000

_FUNCTION_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_RESERVED_FUNCTION_NAMES = frozenset({"true", "false", "null", "and", "or", "not", "in"})
_INTEGER_TEXT_RE = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_TEXT_RE = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
)


class ExpressionClock(Protocol):
    """Protocol for injectable clocks that provide a ``now`` method."""

    def now(self) -> datetime:
        """Return the current datetime."""


ClockLike: TypeAlias = Callable[[], datetime] | ExpressionClock
Validator: TypeAlias = Callable[[tuple[Any, ...], "FunctionRuntime"], None]
CustomImplementation: TypeAlias = Callable[..., Any]
BuiltinImplementation: TypeAlias = Callable[[tuple[Any, ...], "FunctionRuntime"], Any]


@dataclass(frozen=True, slots=True)
class FunctionLimits:
    """Resource caps enforced while running a registered function."""

    max_string_length: int = DEFAULT_MAX_STRING_LENGTH
    max_collection_items: int = DEFAULT_MAX_COLLECTION_ITEMS
    max_collection_depth: int = DEFAULT_MAX_COLLECTION_DEPTH
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES
    max_integer_bits: int = DEFAULT_MAX_INTEGER_BITS

    def __post_init__(self) -> None:
        """Validate all limits are non-negative and collection depth is positive."""

        if self.max_string_length < 0:
            raise ValueError("max_string_length must be non-negative")
        if self.max_collection_items < 0:
            raise ValueError("max_collection_items must be non-negative")
        if self.max_collection_depth < 1:
            raise ValueError("max_collection_depth must be at least 1")
        if self.max_result_bytes < 0:
            raise ValueError("max_result_bytes must be non-negative")
        if self.max_integer_bits < 1:
            raise ValueError("max_integer_bits must be at least 1")


@dataclass(frozen=True, slots=True)
class FunctionRuntime:
    """Per-call runtime state supplied to builtins and custom validators."""

    position: SourcePosition | None
    limits: FunctionLimits
    clock: ClockLike


@dataclass(frozen=True, slots=True)
class FunctionSpec:
    """Immutable declaration of one registered function."""

    name: str
    min_arity: int
    max_arity: int | None
    implementation: CustomImplementation | BuiltinImplementation
    validator: Validator | None
    description: str
    internal: bool


def type_name(value: Any) -> str:
    """Return a stable expression-language type name without calling user code."""

    if value is None:
        return "null"
    if type(value) is bool:
        return "bool"
    if type(value) is int:
        return "int"
    if type(value) is float:
        return "float"
    if type(value) is str:
        return "str"
    if type(value) is list:
        return "list"
    if type(value) is dict:
        return "dict"
    if type(value) is tuple:
        return "tuple"
    return type(value).__name__


def is_number(value: Any) -> bool:
    """Return whether ``value`` is an exact int or float, excluding bools."""

    return type(value) in (int, float)


def is_finite_number(value: Any) -> bool:
    """Return whether ``value`` is an exact int or finite float."""

    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def values_equal(left: Any, right: Any, *, max_comparisons: int = 10_000) -> bool:
    """Compare expression values structurally without invoking user methods.

    Numeric int/float values compare by magnitude; booleans remain distinct
    from integers. Lists and dictionaries compare recursively with cycle
    protection. Unsupported objects compare by identity only.
    """

    stack: list[tuple[Any, Any]] = [(left, right)]
    seen: set[tuple[int, int]] = set()
    comparisons = 0

    while stack:
        comparisons += 1
        if comparisons > max_comparisons:
            raise SandboxLimitError(
                "Value comparison exceeds its safety budget",
                details={"max_comparisons": max_comparisons},
            )
        current_left, current_right = stack.pop()
        if is_number(current_left) and is_number(current_right):
            if current_left != current_right:
                return False
            continue
        if type(current_left) is not type(current_right):
            return False
        if current_left is None or type(current_left) in (bool, str):
            if current_left != current_right:
                return False
            continue
        if type(current_left) is float:
            if current_left != current_right:
                return False
            continue
        if type(current_left) is int:
            if current_left != current_right:
                return False
            continue
        if type(current_left) in (list, tuple):
            if len(current_left) != len(current_right):
                return False
            pair = (id(current_left), id(current_right))
            if pair in seen:
                continue
            seen.add(pair)
            stack.extend(zip(current_left, current_right, strict=True))
            continue
        if type(current_left) is dict:
            if len(current_left) != len(current_right):
                return False
            pair = (id(current_left), id(current_right))
            if pair in seen:
                continue
            seen.add(pair)
            try:
                left_keys = set(current_left.keys())
                right_keys = set(current_right.keys())
            except TypeError as exc:
                raise TypeEvaluationError(
                    "Dictionary keys must be hashable for comparison"
                ) from exc
            if left_keys != right_keys:
                return False
            for key in current_left:
                stack.append((current_left[key], current_right[key]))
            continue
        if current_left is not current_right:
            return False
    return True


def is_truthy(value: Any) -> bool:
    """Apply documented expression truthiness without invoking user methods."""

    if value is None:
        return False
    if type(value) is bool:
        return value
    if type(value) is int:
        return value != 0
    if type(value) is float:
        if not math.isfinite(value):
            raise TypeEvaluationError("Float values must be finite in boolean context")
        return value != 0.0
    if type(value) in (str, list, dict, tuple):
        return len(value) > 0
    raise TypeEvaluationError(
        f"Type {type_name(value)!r} does not support boolean conversion"
    )


def _raise(
    error_type: type[ExpressionError],
    runtime: FunctionRuntime,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> None:
    raise error_type(message, position=runtime.position, details=details)


def _argument_details(function: str, index: int, expected: str, value: Any) -> dict[str, Any]:
    return {
        "function": function,
        "argument_index": index,
        "expected": expected,
        "actual": type_name(value),
    }


def _require_string(
    runtime: FunctionRuntime,
    function: str,
    index: int,
    value: Any,
) -> str:
    if type(value) is not str:
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be str, got {type_name(value)}",
            details=_argument_details(function, index, "str", value),
        )
    return value


def _require_integer(
    runtime: FunctionRuntime,
    function: str,
    index: int,
    value: Any,
) -> int:
    if type(value) is not int:
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be int, got {type_name(value)}",
            details=_argument_details(function, index, "int", value),
        )
    return value


def _require_number(
    runtime: FunctionRuntime,
    function: str,
    index: int,
    value: Any,
) -> int | float:
    if not is_number(value):
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be a number, got {type_name(value)}",
            details=_argument_details(function, index, "number", value),
        )
    if type(value) is float and not math.isfinite(value):
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be a finite number",
            details=_argument_details(function, index, "finite number", value),
        )
    return value


def _require_list(
    runtime: FunctionRuntime,
    function: str,
    index: int,
    value: Any,
) -> list[Any] | tuple[Any, ...]:
    if type(value) not in (list, tuple):
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be list or tuple, got {type_name(value)}",
            details=_argument_details(function, index, "list", value),
        )
    return value


def _require_dict(
    runtime: FunctionRuntime,
    function: str,
    index: int,
    value: Any,
) -> dict[Any, Any]:
    if type(value) is not dict:
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() argument {index + 1} must be dict, got {type_name(value)}",
            details=_argument_details(function, index, "dict", value),
        )
    return value


def _check_string_output(
    runtime: FunctionRuntime,
    function: str,
    value: str,
) -> str:
    if len(value) > runtime.limits.max_string_length:
        raise ResultSizeError(
            f"{function}() result length {len(value)} exceeds string limit "
            f"{runtime.limits.max_string_length}",
            position=runtime.position,
            details={
                "function": function,
                "length": len(value),
                "limit": runtime.limits.max_string_length,
            },
        )
    return value


def _check_collection_output(
    runtime: FunctionRuntime,
    function: str,
    value: list[Any] | tuple[Any, ...],
) -> list[Any]:
    if len(value) > runtime.limits.max_collection_items:
        raise ResultSizeError(
            f"{function}() result has {len(value)} items, exceeding limit "
            f"{runtime.limits.max_collection_items}",
            position=runtime.position,
            details={
                "function": function,
                "items": len(value),
                "limit": runtime.limits.max_collection_items,
            },
        )
    return list(value)


def _check_integer_bits(runtime: FunctionRuntime, value: int) -> int:
    bits = value.bit_length()
    if bits > runtime.limits.max_integer_bits:
        raise ResultSizeError(
            f"Integer result uses {bits} bits, exceeding limit "
            f"{runtime.limits.max_integer_bits}",
            position=runtime.position,
            details={"bits": bits, "limit": runtime.limits.max_integer_bits},
        )
    return value


def check_value_limits(
    value: Any,
    *,
    limits: FunctionLimits,
    position: SourcePosition | None = None,
    allow_opaque: bool = False,
) -> None:
    """Validate recursive value size, depth, and numeric safety caps.

    Unsupported objects are rejected by default and are never introspected,
    preventing arbitrary attribute or method execution. Cycles are visited
    once. Size is measured in deterministic character/item/byte units rather
    than serializing values.
    """

    total = 0
    seen_containers: set[int] = set()
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if current is None or type(current) is bool:
            total += 1
        elif type(current) is int:
            bits = current.bit_length()
            if bits > limits.max_integer_bits:
                raise ResultSizeError(
                    f"Integer result uses {bits} bits, exceeding limit "
                    f"{limits.max_integer_bits}",
                    position=position,
                    details={"bits": bits, "limit": limits.max_integer_bits},
                )
            total += max(1, (bits + 7) // 8)
        elif type(current) is float:
            if not math.isfinite(current):
                raise TypeEvaluationError(
                    "Expression result cannot contain a non-finite float",
                    position=position,
                )
            total += 8
        elif type(current) is str:
            if len(current) > limits.max_string_length:
                raise ResultSizeError(
                    f"String result length {len(current)} exceeds limit "
                    f"{limits.max_string_length}",
                    position=position,
                    details={"length": len(current), "limit": limits.max_string_length},
                )
            total += len(current)
        elif type(current) in (list, tuple):
            if len(current) > limits.max_collection_items:
                raise ResultSizeError(
                    f"Collection has {len(current)} items, exceeding limit "
                    f"{limits.max_collection_items}",
                    position=position,
                    details={
                        "items": len(current),
                        "limit": limits.max_collection_items,
                    },
                )
            identifier = id(current)
            if identifier in seen_containers:
                continue
            seen_containers.add(identifier)
            if depth > limits.max_collection_depth:
                raise ResultSizeError(
                    f"Collection nesting exceeds limit {limits.max_collection_depth}",
                    position=position,
                    details={"limit": limits.max_collection_depth},
                )
            total += len(current) + 1
            for item in current:
                stack.append((item, depth + 1))
        elif type(current) is dict:
            if len(current) > limits.max_collection_items:
                raise ResultSizeError(
                    f"Dictionary has {len(current)} entries, exceeding limit "
                    f"{limits.max_collection_items}",
                    position=position,
                    details={
                        "items": len(current),
                        "limit": limits.max_collection_items,
                    },
                )
            identifier = id(current)
            if identifier in seen_containers:
                continue
            seen_containers.add(identifier)
            if depth > limits.max_collection_depth:
                raise ResultSizeError(
                    f"Collection nesting exceeds limit {limits.max_collection_depth}",
                    position=position,
                    details={"limit": limits.max_collection_depth},
                )
            total += len(current) * 2 + 1
            for key, item in current.items():
                stack.append((item, depth + 1))
                stack.append((key, depth + 1))
        else:
            if not allow_opaque:
                raise TypeEvaluationError(
                    f"Unsupported expression value type {type_name(current)!r}",
                    position=position,
                    details={"actual": type_name(current)},
                )
            total += 1

        if total > limits.max_result_bytes:
            raise ResultSizeError(
                f"Result size {total} exceeds limit {limits.max_result_bytes}",
                position=position,
                details={"size": total, "limit": limits.max_result_bytes},
            )


def _stringify(value: Any, runtime: FunctionRuntime, function: str) -> str:
    limit = runtime.limits.max_string_length
    max_depth = runtime.limits.max_collection_depth
    active: set[int] = set()

    def reserve(remaining: list[int], amount: int) -> None:
        remaining[0] -= amount
        if remaining[0] < 0:
            _check_string_output(runtime, function, "x" * (limit + 1))

    def encode(current: Any, depth: int, remaining: list[int]) -> str:
        if current is None:
            reserve(remaining, 4)
            return "null"
        if type(current) is bool:
            rendered = "true" if current else "false"
            reserve(remaining, len(rendered))
            return rendered
        if type(current) is int:
            _check_integer_bits(runtime, current)
            rendered = str(current)
            reserve(remaining, len(rendered))
            return rendered
        if type(current) is float:
            if not math.isfinite(current):
                _raise(
                    FunctionTypeError,
                    runtime,
                    f"{function}() cannot convert a non-finite float",
                )
            rendered = repr(current)
            reserve(remaining, len(rendered))
            return rendered
        if type(current) is str:
            if len(current) > limit:
                _check_string_output(runtime, function, current)
            reserve(remaining, len(current))
            return current
        if type(current) in (list, tuple):
            if len(current) > runtime.limits.max_collection_items:
                _check_collection_output(runtime, function, current)
            if depth > max_depth:
                raise ResultSizeError(
                    f"Collection nesting exceeds limit {max_depth}",
                    position=runtime.position,
                )
            identifier = id(current)
            if identifier in active:
                _raise(
                    FunctionTypeError,
                    runtime,
                    f"{function}() cannot convert a cyclic collection",
                )
            active.add(identifier)
            try:
                reserve(remaining, 1)
                parts = ["["]
                for index, item in enumerate(current):
                    if index:
                        reserve(remaining, 1)
                        parts.append(",")
                    parts.append(encode(item, depth + 1, remaining))
                reserve(remaining, 1)
                parts.append("]")
                return "".join(parts)
            finally:
                active.remove(identifier)
        if type(current) is dict:
            if len(current) > runtime.limits.max_collection_items:
                _check_collection_output(runtime, function, tuple(current.keys()))
            if depth > max_depth:
                raise ResultSizeError(
                    f"Collection nesting exceeds limit {max_depth}",
                    position=runtime.position,
                )
            identifier = id(current)
            if identifier in active:
                _raise(
                    FunctionTypeError,
                    runtime,
                    f"{function}() cannot convert a cyclic collection",
                )
            active.add(identifier)
            try:
                reserve(remaining, 1)
                parts = ["{"]
                for index, (key, item) in enumerate(current.items()):
                    if type(key) is not str:
                        _raise(
                            FunctionTypeError,
                            runtime,
                            f"{function}() requires string dictionary keys",
                            details={"function": function, "key_type": type_name(key)},
                        )
                    if index:
                        reserve(remaining, 1)
                        parts.append(",")
                    parts.append(encode(key, depth + 1, remaining))
                    reserve(remaining, 1)
                    parts.append(":")
                    parts.append(encode(item, depth + 1, remaining))
                reserve(remaining, 1)
                parts.append("}")
                return "".join(parts)
            finally:
                active.remove(identifier)
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() cannot convert type {type_name(current)}",
            details={"function": function, "actual": type_name(current)},
        )

    remaining = [limit]
    result = encode(value, 1, remaining)
    return _check_string_output(runtime, function, result)


def _builtin_len(args: tuple[Any, ...], runtime: FunctionRuntime) -> int:
    value = args[0]
    if type(value) not in (str, list, tuple, dict):
        _raise(
            FunctionTypeError,
            runtime,
            f"len() argument 1 must be str, list, or dict, got {type_name(value)}",
            details=_argument_details("len", 0, "str|list|dict", value),
        )
    return len(value)


def _builtin_upper(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "upper", 0, args[0])
    return _check_string_output(runtime, "upper", text.upper())


def _builtin_lower(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "lower", 0, args[0])
    return _check_string_output(runtime, "lower", text.lower())


def _builtin_trim(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "trim", 0, args[0])
    return _check_string_output(runtime, "trim", text.strip())


def _builtin_contains(args: tuple[Any, ...], runtime: FunctionRuntime) -> bool:
    haystack, needle = args
    if type(haystack) is str:
        if type(needle) is not str:
            _raise(
                FunctionTypeError,
                runtime,
                f"contains() string needle must be str, got {type_name(needle)}",
                details=_argument_details("contains", 1, "str", needle),
            )
        return needle in haystack
    if type(haystack) in (list, tuple):
        return any(values_equal(item, needle) for item in haystack)
    if type(haystack) is dict:
        return _mapping_contains(haystack, needle, runtime, "contains")
    _raise(
        FunctionTypeError,
        runtime,
        f"contains() argument 1 must be str, list, or dict, got {type_name(haystack)}",
        details=_argument_details("contains", 0, "str|list|dict", haystack),
    )


def _mapping_contains(
    mapping: dict[Any, Any],
    key: Any,
    runtime: FunctionRuntime,
    function: str,
) -> bool:
    if type(key) in (list, dict):
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() dictionary key must be a scalar value",
            details={"function": function, "actual": type_name(key)},
        )
    if type(key) is float and not math.isfinite(key):
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() dictionary key must be finite",
            details={"function": function, "actual": "float"},
        )
    try:
        return key in mapping
    except TypeError:
        return False


def _builtin_starts_with(args: tuple[Any, ...], runtime: FunctionRuntime) -> bool:
    text = _require_string(runtime, "starts_with", 0, args[0])
    prefix = _require_string(runtime, "starts_with", 1, args[1])
    return text.startswith(prefix)


def _builtin_ends_with(args: tuple[Any, ...], runtime: FunctionRuntime) -> bool:
    text = _require_string(runtime, "ends_with", 0, args[0])
    suffix = _require_string(runtime, "ends_with", 1, args[1])
    return text.endswith(suffix)


def _builtin_replace(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "replace", 0, args[0])
    old = _require_string(runtime, "replace", 1, args[1])
    new = _require_string(runtime, "replace", 2, args[2])
    if old == "":
        estimated = len(text) + (len(text) + 1) * len(new)
    elif old not in text:
        return text
    else:
        occurrences = text.count(old)
        estimated = len(text) + occurrences * (len(new) - len(old))
    if estimated > runtime.limits.max_string_length:
        raise ResultSizeError(
            f"replace() result would exceed string limit {runtime.limits.max_string_length}",
            position=runtime.position,
            details={"estimated_length": estimated},
        )
    return _check_string_output(runtime, "replace", text.replace(old, new))


def _builtin_split(args: tuple[Any, ...], runtime: FunctionRuntime) -> list[str]:
    text = _require_string(runtime, "split", 0, args[0])
    if len(args) == 1 or args[1] is None:
        parts = text.split()
    else:
        separator = _require_string(runtime, "split", 1, args[1])
        if separator == "":
            _raise(
                FunctionError,
                runtime,
                "split() separator cannot be empty",
                details={"function": "split"},
            )
        parts = text.split(separator)
    return _check_collection_output(runtime, "split", parts)


def _builtin_join(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    first, second = args
    if type(first) in (list, tuple) and type(second) is str:
        items = first
        separator = second
    elif type(first) is str and type(second) in (list, tuple):
        items = second
        separator = first
    else:
        _raise(
            FunctionTypeError,
            runtime,
            "join() requires a list and a string separator in either order",
            details={
                "function": "join",
                "first_type": type_name(first),
                "second_type": type_name(second),
            },
        )
    total_length = max(0, len(items) - 1) * len(separator)
    checked_items: list[str] = []
    for index, item in enumerate(items):
        if type(item) is not str:
            _raise(
                FunctionTypeError,
                runtime,
                f"join() item {index + 1} must be str, got {type_name(item)}",
                details={
                    "function": "join",
                    "item_index": index,
                    "actual": type_name(item),
                },
            )
        total_length += len(item)
        if total_length > runtime.limits.max_string_length:
            raise ResultSizeError(
                f"join() result would exceed string limit {runtime.limits.max_string_length}",
                position=runtime.position,
                details={"estimated_length": total_length},
            )
        checked_items.append(item)
    return _check_string_output(runtime, "join", separator.join(checked_items))


def _builtin_substring(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "substring", 0, args[0])
    start = _require_integer(runtime, "substring", 1, args[1])
    end: int | None = None
    if len(args) == 3:
        end = _require_integer(runtime, "substring", 2, args[2])
    result = text[start:end] if end is not None else text[start:]
    return _check_string_output(runtime, "substring", result)


def _builtin_abs(args: tuple[Any, ...], runtime: FunctionRuntime) -> int | float:
    value = _require_number(runtime, "abs", 0, args[0])
    result = abs(value)
    if type(result) is int:
        _check_integer_bits(runtime, result)
    return result


def _min_max(
    args: tuple[Any, ...],
    runtime: FunctionRuntime,
    function: str,
    *,
    use_max: bool,
) -> Any:
    candidates: list[Any] | tuple[Any, ...]
    if len(args) == 1 and type(args[0]) in (list, tuple):
        candidates = args[0]
        if not candidates:
            _raise(
                FunctionError,
                runtime,
                f"{function}() cannot operate on an empty list",
                details={"function": function},
            )
    else:
        candidates = args

    first = candidates[0]
    if is_number(first):
        kind = "number"
    elif type(first) is str:
        kind = "str"
    else:
        _raise(
            FunctionTypeError,
            runtime,
            f"{function}() values must all be numbers or all be strings",
            details={"function": function, "actual": type_name(first)},
        )

    selected = first
    for index, value in enumerate(candidates):
        if kind == "number":
            if not is_number(value):
                _raise(
                    FunctionTypeError,
                    runtime,
                    f"{function}() cannot compare mixed types",
                    details={"function": function, "item_index": index},
                )
            if type(value) is float and not math.isfinite(value):
                _raise(
                    FunctionTypeError,
                    runtime,
                    f"{function}() numbers must be finite",
                    details={"function": function, "item_index": index},
                )
        elif type(value) is not str:
            _raise(
                FunctionTypeError,
                runtime,
                f"{function}() cannot compare mixed types",
                details={"function": function, "item_index": index},
            )
        if (value > selected) if use_max else (value < selected):
            selected = value
    return selected


def _builtin_min(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    return _min_max(args, runtime, "min", use_max=False)


def _builtin_max(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    return _min_max(args, runtime, "max", use_max=True)


def _builtin_round(args: tuple[Any, ...], runtime: FunctionRuntime) -> int | float:
    value = _require_number(runtime, "round", 0, args[0])
    if len(args) == 1:
        result = round(value)
    else:
        digits = _require_integer(runtime, "round", 1, args[1])
        if abs(digits) > MAX_FORMAT_DECIMALS:
            _raise(
                FunctionError,
                runtime,
                f"round() digits must be between -{MAX_FORMAT_DECIMALS} and {MAX_FORMAT_DECIMALS}",
                details={"function": "round", "digits": digits},
            )
        result = round(value, digits)
    if type(result) is int:
        _check_integer_bits(runtime, result)
    elif not math.isfinite(result):
        raise ResultSizeError(
            "round() produced a non-finite result", position=runtime.position
        )
    return result


def _builtin_floor(args: tuple[Any, ...], runtime: FunctionRuntime) -> int:
    value = _require_number(runtime, "floor", 0, args[0])
    result = math.floor(value)
    return _check_integer_bits(runtime, result)


def _builtin_ceil(args: tuple[Any, ...], runtime: FunctionRuntime) -> int:
    value = _require_number(runtime, "ceil", 0, args[0])
    result = math.ceil(value)
    return _check_integer_bits(runtime, result)


def _builtin_int(args: tuple[Any, ...], runtime: FunctionRuntime) -> int:
    value = args[0]
    if type(value) is bool:
        return 1 if value else 0
    if type(value) is int:
        return _check_integer_bits(runtime, value)
    if type(value) is float:
        if not math.isfinite(value):
            _raise(
                FunctionTypeError,
                runtime,
                "int() cannot convert a non-finite float",
                details={"function": "int", "actual": "float"},
            )
        return _check_integer_bits(runtime, int(value))
    if type(value) is str:
        text = value.strip()
        if len(text) > 256 or not _INTEGER_TEXT_RE.fullmatch(text):
            _raise(
                FunctionError,
                runtime,
                "int() string must contain a base-10 integer",
                details={"function": "int"},
            )
        return _check_integer_bits(runtime, int(text))
    _raise(
        FunctionTypeError,
        runtime,
        f"int() cannot convert type {type_name(value)}",
        details={"function": "int", "actual": type_name(value)},
    )


def _builtin_float(args: tuple[Any, ...], runtime: FunctionRuntime) -> float:
    value = args[0]
    if type(value) is bool:
        return 1.0 if value else 0.0
    if type(value) is float:
        if not math.isfinite(value):
            _raise(
                FunctionTypeError,
                runtime,
                "float() input must be finite",
                details={"function": "float", "actual": "float"},
            )
        return value
    if type(value) is int:
        try:
            result = float(value)
        except OverflowError as exc:
            raise ResultSizeError(
                "float() result is out of range", position=runtime.position
            ) from exc
    elif type(value) is str:
        text = value.strip()
        if len(text) > 256 or not _FLOAT_TEXT_RE.fullmatch(text):
            _raise(
                FunctionError,
                runtime,
                "float() string must contain a finite decimal number",
                details={"function": "float"},
            )
        try:
            result = float(text)
        except (OverflowError, ValueError) as exc:
            raise ResultSizeError(
                "float() result is out of range", position=runtime.position
            ) from exc
    else:
        _raise(
            FunctionTypeError,
            runtime,
            f"float() cannot convert type {type_name(value)}",
            details={"function": "float", "actual": type_name(value)},
        )
    if not math.isfinite(result):
        raise ResultSizeError(
            "float() result must be finite", position=runtime.position
        )
    return result


def _builtin_str(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    return _stringify(args[0], runtime, "str")


def _builtin_bool(args: tuple[Any, ...], runtime: FunctionRuntime) -> bool:
    try:
        return is_truthy(args[0])
    except TypeEvaluationError as exc:
        _raise(
            FunctionTypeError,
            runtime,
            str(exc),
            details={"function": "bool", "actual": type_name(args[0])},
        )


def _builtin_coalesce(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    for value in args:
        if value is not None:
            return value
    return None


def _builtin_default(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    return args[1] if args[0] is None else args[0]


def _builtin_keys(args: tuple[Any, ...], runtime: FunctionRuntime) -> list[Any]:
    mapping = _require_dict(runtime, "keys", 0, args[0])
    return _check_collection_output(runtime, "keys", list(mapping.keys()))


def _builtin_values(args: tuple[Any, ...], runtime: FunctionRuntime) -> list[Any]:
    mapping = _require_dict(runtime, "values", 0, args[0])
    return _check_collection_output(runtime, "values", list(mapping.values()))


def _builtin_get(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    mapping = _require_dict(runtime, "get", 0, args[0])
    key = args[1]
    if not _mapping_contains(mapping, key, runtime, "get"):
        return args[2] if len(args) == 3 else None
    return mapping[key]


def _builtin_first(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    value = args[0]
    if type(value) not in (str, list, tuple):
        _raise(
            FunctionTypeError,
            runtime,
            f"first() argument 1 must be str, list, or tuple, got {type_name(value)}",
            details=_argument_details("first", 0, "str|list|tuple", value),
        )
    return value[0] if value else None


def _builtin_last(args: tuple[Any, ...], runtime: FunctionRuntime) -> Any:
    value = args[0]
    if type(value) not in (str, list, tuple):
        _raise(
            FunctionTypeError,
            runtime,
            f"last() argument 1 must be str, list, or tuple, got {type_name(value)}",
            details=_argument_details("last", 0, "str|list|tuple", value),
        )
    return value[-1] if value else None


def _builtin_sum(args: tuple[Any, ...], runtime: FunctionRuntime) -> int | float:
    items = _require_list(runtime, "sum", 0, args[0])
    total: int | float = 0
    for index, item in enumerate(items):
        if not is_number(item):
            _raise(
                FunctionTypeError,
                runtime,
                f"sum() item {index + 1} must be a number, got {type_name(item)}",
                details={"function": "sum", "item_index": index, "actual": type_name(item)},
            )
        if type(item) is float and not math.isfinite(item):
            _raise(
                FunctionTypeError,
                runtime,
                f"sum() item {index + 1} must be finite",
                details={"function": "sum", "item_index": index},
            )
        total += item
        if type(total) is int:
            _check_integer_bits(runtime, total)
        elif not math.isfinite(total):
            raise ResultSizeError(
                "sum() produced a non-finite result", position=runtime.position
            )
    return total


def _builtin_avg(args: tuple[Any, ...], runtime: FunctionRuntime) -> float:
    items = _require_list(runtime, "avg", 0, args[0])
    if not items:
        _raise(
            FunctionError,
            runtime,
            "avg() requires a non-empty list",
            details={"function": "avg"},
        )
    total = _builtin_sum((items,), runtime)
    try:
        result = total / len(items)
    except OverflowError as exc:
        raise ResultSizeError(
            "avg() result is out of range", position=runtime.position
        ) from exc
    if not math.isfinite(result):
        raise ResultSizeError(
            "avg() produced a non-finite result", position=runtime.position
        )
    return float(result)


def _builtin_count(args: tuple[Any, ...], runtime: FunctionRuntime) -> int:
    collection = args[0]
    if len(args) == 1:
        if type(collection) not in (str, list, tuple, dict):
            _raise(
                FunctionTypeError,
                runtime,
                f"count() argument 1 must be str, list, or dict, got {type_name(collection)}",
                details=_argument_details("count", 0, "str|list|dict", collection),
            )
        return len(collection)

    needle = args[1]
    if type(collection) is str:
        if type(needle) is not str:
            _raise(
                FunctionTypeError,
                runtime,
                f"count() string needle must be str, got {type_name(needle)}",
                details=_argument_details("count", 1, "str", needle),
            )
        return collection.count(needle)
    if type(collection) in (list, tuple):
        return sum(1 for item in collection if values_equal(item, needle))
    if type(collection) is dict:
        return sum(1 for item in collection.values() if values_equal(item, needle))
    _raise(
        FunctionTypeError,
        runtime,
        f"count() argument 1 must be str, list, or dict, got {type_name(collection)}",
        details=_argument_details("count", 0, "str|list|dict", collection),
    )


def _read_clock(clock: ClockLike) -> datetime:
    if callable(clock):
        value = clock()
    else:
        now_method = getattr(clock, "now", None)
        if not callable(now_method):
            raise FunctionError("now_iso() clock must be callable or provide now()")
        value = now_method()
    if not isinstance(value, datetime):
        raise FunctionError("now_iso() clock must return a datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _builtin_now_iso(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    value = _read_clock(runtime.clock)
    return _check_string_output(runtime, "now_iso", value.isoformat())


def _builtin_date_add_days(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    text = _require_string(runtime, "date_add_days", 0, args[0])
    days = _require_integer(runtime, "date_add_days", 1, args[1])
    if abs(days) > MAX_DATE_ADD_DAYS:
        _raise(
            FunctionError,
            runtime,
            f"date_add_days() days must be between -{MAX_DATE_ADD_DAYS} and {MAX_DATE_ADD_DAYS}",
            details={"function": "date_add_days", "days": days},
        )
    try:
        if "T" not in text and " " not in text:
            parsed_date = date.fromisoformat(text)
            result = (parsed_date + timedelta(days=days)).isoformat()
        else:
            parsed_datetime = datetime.fromisoformat(text)
            result = (parsed_datetime + timedelta(days=days)).isoformat()
    except (OverflowError, ValueError) as exc:
        _raise(
            FunctionError,
            runtime,
            "date_add_days() requires an ISO 8601 date or datetime",
            details={"function": "date_add_days"},
        )
    return _check_string_output(runtime, "date_add_days", result)


def _builtin_format_number(args: tuple[Any, ...], runtime: FunctionRuntime) -> str:
    value = _require_number(runtime, "format_number", 0, args[0])
    decimals = 0
    if len(args) == 2:
        decimals = _require_integer(runtime, "format_number", 1, args[1])
    if not 0 <= decimals <= MAX_FORMAT_DECIMALS:
        _raise(
            FunctionError,
            runtime,
            f"format_number() decimals must be between 0 and {MAX_FORMAT_DECIMALS}",
            details={"function": "format_number", "decimals": decimals},
        )
    if type(value) is int:
        _check_integer_bits(runtime, value)
    try:
        decimal_value = Decimal(str(value))
    except InvalidOperation as exc:
        raise FunctionError(
            "format_number() could not parse the number",
            position=runtime.position,
        ) from exc
    precision = max(28, abs(decimal_value.adjusted()) + decimals + 10)
    quantum = Decimal(1).scaleb(-decimals)
    try:
        with localcontext() as context:
            context.prec = precision
            rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise FunctionError(
            "format_number() number is too large to format",
            position=runtime.position,
        ) from exc
    if rounded == 0:
        rounded = abs(rounded)
    result = format(rounded, f",.{decimals}f")
    return _check_string_output(runtime, "format_number", result)


def _builtin_clock() -> datetime:
    return datetime.now(timezone.utc)


def _builtin_specs() -> tuple[FunctionSpec, ...]:
    return (
        FunctionSpec("len", 1, 1, _builtin_len, None, "Length of a string, list, or dict.", True),
        FunctionSpec("upper", 1, 1, _builtin_upper, None, "Convert a string to uppercase.", True),
        FunctionSpec("lower", 1, 1, _builtin_lower, None, "Convert a string to lowercase.", True),
        FunctionSpec("trim", 1, 1, _builtin_trim, None, "Strip surrounding whitespace.", True),
        FunctionSpec("contains", 2, 2, _builtin_contains, None, "Test string, list, or dict membership.", True),
        FunctionSpec("starts_with", 2, 2, _builtin_starts_with, None, "Test a string prefix.", True),
        FunctionSpec("ends_with", 2, 2, _builtin_ends_with, None, "Test a string suffix.", True),
        FunctionSpec("replace", 3, 3, _builtin_replace, None, "Replace all occurrences in a string.", True),
        FunctionSpec("split", 1, 2, _builtin_split, None, "Split a string into a list.", True),
        FunctionSpec("join", 2, 2, _builtin_join, None, "Join string items with a separator.", True),
        FunctionSpec("substring", 2, 3, _builtin_substring, None, "Extract a Python-style string slice.", True),
        FunctionSpec("abs", 1, 1, _builtin_abs, None, "Absolute value of a finite number.", True),
        FunctionSpec("min", 1, None, _builtin_min, None, "Minimum of arguments or one non-empty list.", True),
        FunctionSpec("max", 1, None, _builtin_max, None, "Maximum of arguments or one non-empty list.", True),
        FunctionSpec("round", 1, 2, _builtin_round, None, "Round a number with optional decimal digits.", True),
        FunctionSpec("floor", 1, 1, _builtin_floor, None, "Round a number down to an integer.", True),
        FunctionSpec("ceil", 1, 1, _builtin_ceil, None, "Round a number up to an integer.", True),
        FunctionSpec("int", 1, 1, _builtin_int, None, "Convert a value to int.", True),
        FunctionSpec("float", 1, 1, _builtin_float, None, "Convert a value to finite float.", True),
        FunctionSpec("str", 1, 1, _builtin_str, None, "Safely convert a value to string.", True),
        FunctionSpec("bool", 1, 1, _builtin_bool, None, "Convert a value to bool using truthiness rules.", True),
        FunctionSpec("coalesce", 1, None, _builtin_coalesce, None, "Return the first non-null argument.", True),
        FunctionSpec("default", 2, 2, _builtin_default, None, "Return fallback when the first value is null.", True),
        FunctionSpec("keys", 1, 1, _builtin_keys, None, "Return dictionary keys in insertion order.", True),
        FunctionSpec("values", 1, 1, _builtin_values, None, "Return dictionary values in insertion order.", True),
        FunctionSpec("get", 2, 3, _builtin_get, None, "Get a dictionary key with an optional default.", True),
        FunctionSpec("first", 1, 1, _builtin_first, None, "Return the first item or null when empty.", True),
        FunctionSpec("last", 1, 1, _builtin_last, None, "Return the last item or null when empty.", True),
        FunctionSpec("sum", 1, 1, _builtin_sum, None, "Sum a list of finite numbers.", True),
        FunctionSpec("avg", 1, 1, _builtin_avg, None, "Average a non-empty list of finite numbers.", True),
        FunctionSpec("count", 1, 2, _builtin_count, None, "Count items or matching occurrences.", True),
        FunctionSpec("now_iso", 0, 0, _builtin_now_iso, None, "Return the injectable clock time in ISO 8601.", True),
        FunctionSpec("date_add_days", 2, 2, _builtin_date_add_days, None, "Add whole days to an ISO date or datetime.", True),
        FunctionSpec("format_number", 1, 2, _builtin_format_number, None, "Format a finite number with grouping and decimals.", True),
    )


BUILTIN_FUNCTION_NAMES: tuple[str, ...] = tuple(spec.name for spec in _builtin_specs())


class FunctionRegistry:
    """Registry that dispatches calls only to explicitly registered functions."""

    __slots__ = ("_specs", "_clock", "_limits")

    def __init__(
        self,
        *,
        clock: ClockLike | None = None,
        limits: FunctionLimits | None = None,
    ) -> None:
        if limits is not None and not isinstance(limits, FunctionLimits):
            raise TypeError("limits must be a FunctionLimits instance")
        self._specs: dict[str, FunctionSpec] = {}
        self._clock: ClockLike = _builtin_clock if clock is None else clock
        self._limits = FunctionLimits() if limits is None else limits

    def register(
        self,
        name: str,
        function: CustomImplementation,
        *,
        min_arity: int = 0,
        max_arity: int | None = None,
        validator: Validator | None = None,
        description: str = "",
        allow_overwrite: bool = False,
    ) -> FunctionSpec:
        """Register a trusted custom function after validating its declaration."""

        self._validate_name(name)
        if not callable(function):
            raise FunctionRegistrationError("Custom function must be callable")
        if type(min_arity) is not int or min_arity < 0:
            raise FunctionRegistrationError("min_arity must be a non-negative int")
        if max_arity is not None and (
            type(max_arity) is not int or max_arity < min_arity
        ):
            raise FunctionRegistrationError(
                "max_arity must be None or an int greater than or equal to min_arity"
            )
        if validator is not None and not callable(validator):
            raise FunctionRegistrationError("validator must be callable or None")
        if not isinstance(description, str):
            raise FunctionRegistrationError("description must be a string")
        if not isinstance(allow_overwrite, bool):
            raise FunctionRegistrationError("allow_overwrite must be a bool")
        if name in self._specs and not allow_overwrite:
            raise FunctionRegistrationError(
                f"Function {name!r} is already registered; "
                "pass allow_overwrite=True to replace it",
                details={"function": name},
            )
        spec = FunctionSpec(
            name=name,
            min_arity=min_arity,
            max_arity=max_arity,
            implementation=function,
            validator=validator,
            description=description,
            internal=False,
        )
        self._specs[name] = spec
        return spec

    @staticmethod
    def _validate_name(name: str) -> None:
        if not isinstance(name, str):
            raise FunctionRegistrationError("Function name must be a string")
        if len(name) > MAX_FUNCTION_NAME_LENGTH:
            raise FunctionRegistrationError(
                f"Function name exceeds {MAX_FUNCTION_NAME_LENGTH} characters"
            )
        if not _FUNCTION_NAME_RE.fullmatch(name):
            raise FunctionRegistrationError(
                "Function name must start with an ASCII letter and contain only "
                "ASCII letters, digits, and underscores"
            )
        if name in _RESERVED_FUNCTION_NAMES:
            raise FunctionRegistrationError(
                f"Function name {name!r} is a reserved language keyword"
            )

    def unregister(self, name: str) -> None:
        """Remove a registered function, raising when it is unknown."""

        if name not in self._specs:
            raise FunctionRegistrationError(
                f"Function {name!r} is not registered", details={"function": name}
            )
        del self._specs[name]

    def contains(self, name: str) -> bool:
        """Return whether ``name`` is registered."""

        return name in self._specs

    def names(self) -> tuple[str, ...]:
        """Return registered names in sorted order."""

        return tuple(sorted(self._specs))

    def get_spec(self, name: str) -> FunctionSpec | None:
        """Return the immutable spec for ``name``, or ``None`` when absent."""

        return self._specs.get(name)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    def call(
        self,
        name: str,
        arguments: tuple[Any, ...],
        *,
        position: SourcePosition | None = None,
        limits: FunctionLimits | None = None,
    ) -> Any:
        """Validate arity/types and invoke one registered function safely."""

        if limits is not None and not isinstance(limits, FunctionLimits):
            raise TypeError("limits must be a FunctionLimits instance")
        spec = self._specs.get(name)
        if spec is None:
            raise UnknownFunctionError(
                f"Unknown function {name!r}",
                position=position,
                details={"function": name},
            )
        count = len(arguments)
        if count < spec.min_arity or (
            spec.max_arity is not None and count > spec.max_arity
        ):
            expected = self._arity_description(spec)
            raise FunctionArityError(
                f"Function {name!r} expects {expected}, got {count}",
                position=position,
                details={
                    "function": name,
                    "min_arity": spec.min_arity,
                    "max_arity": spec.max_arity,
                    "actual_arity": count,
                },
            )

        runtime = FunctionRuntime(
            position=position,
            limits=self._limits if limits is None else limits,
            clock=self._clock,
        )
        try:
            if spec.validator is not None:
                spec.validator(arguments, runtime)
            if spec.internal:
                implementation = spec.implementation
                assert callable(implementation)
                result = implementation(arguments, runtime)
            else:
                implementation = spec.implementation
                assert callable(implementation)
                result = implementation(*arguments)
        except ExpressionError:
            raise
        except Exception as exc:
            raise FunctionError(
                f"Function {name!r} failed: {exc}",
                position=position,
                details={"function": name, "exception": type(exc).__name__},
            ) from exc

        check_value_limits(result, limits=runtime.limits, position=position)
        return result

    @staticmethod
    def _arity_description(spec: FunctionSpec) -> str:
        if spec.max_arity is None:
            return f"at least {spec.min_arity} argument(s)"
        if spec.min_arity == spec.max_arity:
            return f"exactly {spec.min_arity} argument(s)"
        return f"between {spec.min_arity} and {spec.max_arity} arguments"


def create_builtin_registry(
    *,
    clock: ClockLike | None = None,
    limits: FunctionLimits | None = None,
) -> FunctionRegistry:
    """Return a new registry containing all builtin functions."""

    registry = FunctionRegistry(clock=clock, limits=limits)
    for spec in _builtin_specs():
        registry._specs[spec.name] = spec
    return registry


__all__ = [
    "BUILTIN_FUNCTION_NAMES",
    "ClockLike",
    "DEFAULT_MAX_COLLECTION_DEPTH",
    "DEFAULT_MAX_COLLECTION_ITEMS",
    "DEFAULT_MAX_INTEGER_BITS",
    "DEFAULT_MAX_POWER_EXPONENT",
    "DEFAULT_MAX_RESULT_BYTES",
    "DEFAULT_MAX_STRING_LENGTH",
    "ExpressionClock",
    "FunctionLimits",
    "FunctionRegistry",
    "FunctionRuntime",
    "FunctionSpec",
    "MAX_FUNCTION_NAME_LENGTH",
    "check_value_limits",
    "create_builtin_registry",
    "is_finite_number",
    "is_number",
    "is_truthy",
    "type_name",
    "values_equal",
]

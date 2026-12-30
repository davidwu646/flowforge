"""Internal JSON, parameter-schema, and value-coercion primitives for templates."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from .errors import ParameterValidationError, TemplateValidationError

MAX_DEFINITION_DEPTH: Final = 64
MAX_DEFINITION_NODES: Final = 10_000
MAX_DEFINITION_STRING_LENGTH: Final = 1_000_000
MAX_PATTERN_LENGTH: Final = 256
MAX_CHOICES: Final = 256
_INTEGER_PATTERN: Final = re.compile(r"^[+-]?\d+$")
_TRUE_STRINGS: Final = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS: Final = frozenset({"false", "0", "no", "n", "off"})


class _FrozenDict(dict[str, Any]):
    """A dict subclass that rejects all mutation operations."""

    @staticmethod
    def _immutable(*args: Any, **kwargs: Any) -> None:
        raise TypeError("template definitions are immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    __ior__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable

    def copy(self) -> dict[str, Any]:
        return {key: thaw_value(value) for key, value in self.items()}

    def __copy__(self) -> dict[str, Any]:
        return self.copy()

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        return copy.deepcopy(self.copy(), memo)


class _FrozenList(list[Any]):
    """A list subclass that rejects all mutation operations."""

    @staticmethod
    def _immutable(*args: Any, **kwargs: Any) -> None:
        raise TypeError("template definitions are immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    __iadd__ = _immutable
    __imul__ = _immutable
    append = _immutable
    clear = _immutable
    extend = _immutable
    insert = _immutable
    pop = _immutable
    remove = _immutable
    reverse = _immutable
    sort = _immutable

    def copy(self) -> list[Any]:
        return [thaw_value(value) for value in self]

    def __copy__(self) -> list[Any]:
        return self.copy()

    def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
        return copy.deepcopy(self.copy(), memo)


def clone_json_value(
    value: object,
    *,
    field_name: str,
    max_depth: int = MAX_DEFINITION_DEPTH,
    max_nodes: int = MAX_DEFINITION_NODES,
    max_string_length: int = MAX_DEFINITION_STRING_LENGTH,
) -> Any:
    """Validate and copy a bounded JSON-compatible value."""

    counter = [0]
    active: set[int] = set()

    def visit(item: object, depth: int) -> Any:
        counter[0] += 1
        if counter[0] > max_nodes:
            raise TemplateValidationError(
                f"{field_name} exceeds the maximum of {max_nodes} values",
                field=field_name,
                reason="definition_too_large",
            )
        if depth > max_depth:
            raise TemplateValidationError(
                f"{field_name} exceeds the maximum depth of {max_depth}",
                field=field_name,
                reason="definition_too_deep",
            )
        if item is None or isinstance(item, (bool, int)):
            return item
        if isinstance(item, float):
            if not math.isfinite(item):
                raise TemplateValidationError(
                    f"{field_name} contains a non-finite number",
                    field=field_name,
                    reason="non_finite_number",
                )
            return item
        if isinstance(item, str):
            if len(item) > max_string_length:
                raise TemplateValidationError(
                    f"{field_name} contains an oversized string",
                    field=field_name,
                    reason="string_too_long",
                )
            return item
        if isinstance(item, (Mapping, list, tuple)):
            marker = id(item)
            if marker in active:
                raise TemplateValidationError(
                    f"{field_name} contains a circular reference",
                    field=field_name,
                    reason="circular_value",
                )
            active.add(marker)
            try:
                if isinstance(item, Mapping):
                    result: dict[str, Any] = {}
                    for key, nested in item.items():
                        if not isinstance(key, str):
                            raise TemplateValidationError(
                                f"{field_name} object keys must be strings",
                                field=field_name,
                                reason="invalid_object_key",
                            )
                        if len(key) > max_string_length:
                            raise TemplateValidationError(
                                f"{field_name} contains an oversized key",
                                field=field_name,
                                reason="string_too_long",
                            )
                        result[key] = visit(nested, depth + 1)
                    return result
                return [visit(nested, depth + 1) for nested in item]
            finally:
                active.remove(marker)
        raise TemplateValidationError(
            f"{field_name} must contain only JSON-compatible values",
            field=field_name,
            reason="invalid_json_value",
            details={"value_type": type(item).__name__},
        )

    return visit(value, 0)


def freeze_value(value: Any) -> Any:
    """Recursively freeze the mappings and lists in a JSON-like value."""

    if isinstance(value, dict):
        return _FrozenDict((key, freeze_value(item)) for key, item in value.items())
    if isinstance(value, list):
        return _FrozenList(freeze_value(item) for item in value)
    return value


def thaw_value(value: Any, *, _active: set[int] | None = None) -> Any:
    """Recursively return a mutable plain-dict/list copy of a JSON-like value."""

    if isinstance(value, (Mapping, list, tuple)):
        active = _active if _active is not None else set()
        marker = id(value)
        if marker in active:
            raise TemplateValidationError("value contains a circular reference")
        active.add(marker)
        try:
            if isinstance(value, Mapping):
                return {key: thaw_value(item, _active=active) for key, item in value.items()}
            return [thaw_value(item, _active=active) for item in value]
        finally:
            active.remove(marker)
    return value


def canonical_json(value: object) -> str:
    """Serialize a JSON-compatible value using sorted, compact canonical form."""

    try:
        return json.dumps(
            thaw_value(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TemplateValidationError(
            "Value cannot be serialized as canonical JSON",
            reason="invalid_json_value",
        ) from exc


def definition_checksum(definition: Mapping[str, Any]) -> str:
    """Return the SHA-256 checksum of a canonical workflow definition."""

    if not isinstance(definition, Mapping):
        raise TemplateValidationError(
            "definition must be a mapping", field="definition", reason="invalid_type"
        )
    return hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()


class ParameterType(StrEnum):
    """Supported template parameter types."""

    STRING = "string"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    ENUM = "enum"
    LIST = "list"
    OBJECT = "object"


def coerce_parameter_type(value: object) -> ParameterType:
    """Normalize a string parameter type to :class:`ParameterType`."""

    if isinstance(value, ParameterType):
        return value
    if isinstance(value, str):
        try:
            return ParameterType(value.strip().lower())
        except ValueError:
            pass
    raise TemplateValidationError(
        "parameter type is not supported",
        field="type",
        reason="invalid_parameter_type",
        details={"allowed": [item.value for item in ParameterType]},
    )


def strict_equal(left: Any, right: Any) -> bool:
    """Compare JSON values without treating booleans as integers."""

    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            strict_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(strict_equal(left[key], right[key]) for key in left)
    return type(left) is type(right) and left == right


@dataclass(frozen=True, slots=True)
class ParameterValidation:
    """Validation constraints applied to a template parameter value."""

    pattern: str | None = None
    min: int | float | None = None
    max: int | float | None = None
    choices: tuple[Any, ...] = ()
    item_type: ParameterType | None = None

    def __post_init__(self) -> None:
        if self.pattern is not None:
            if not isinstance(self.pattern, str) or len(self.pattern) > MAX_PATTERN_LENGTH:
                raise TemplateValidationError(
                    f"validation.pattern must be a string of at most {MAX_PATTERN_LENGTH} characters",
                    field="validation.pattern",
                )
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise TemplateValidationError(
                    "validation.pattern is not a valid regular expression",
                    field="validation.pattern",
                    reason="invalid_pattern",
                ) from exc
        for name in ("min", "max"):
            bound = getattr(self, name)
            if bound is None:
                continue
            if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not math.isfinite(bound):
                raise TemplateValidationError(
                    f"validation.{name} must be a finite number", field=f"validation.{name}"
                )
        if self.min is not None and self.max is not None and self.min > self.max:
            raise TemplateValidationError(
                "validation.min must not exceed validation.max",
                field="validation",
                reason="invalid_range",
            )
        raw_choices = self.choices
        if raw_choices is None:
            choices: tuple[Any, ...] = ()
        elif isinstance(raw_choices, (str, bytes, bytearray, Mapping)):
            raise TemplateValidationError(
                "validation.choices must be a collection", field="validation.choices"
            )
        else:
            try:
                choices = tuple(raw_choices)
            except TypeError as exc:
                raise TemplateValidationError(
                    "validation.choices must be a collection", field="validation.choices"
                ) from exc
        if len(choices) > MAX_CHOICES:
            raise TemplateValidationError(
                f"validation.choices must contain at most {MAX_CHOICES} entries",
                field="validation.choices",
            )
        normalized: list[Any] = []
        for choice in choices:
            cloned = clone_json_value(choice, field_name="validation.choices")
            if not any(strict_equal(cloned, existing) for existing in normalized):
                normalized.append(freeze_value(cloned))
        object.__setattr__(self, "choices", tuple(normalized))
        if self.item_type is not None:
            item_type = coerce_parameter_type(self.item_type)
            if item_type is ParameterType.ENUM:
                raise TemplateValidationError(
                    "validation.item_type cannot be enum", field="validation.item_type"
                )
            object.__setattr__(self, "item_type", item_type)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ParameterValidation:
        """Build validation rules from a mapping."""

        data = dict(value)
        allowed = {"pattern", "min", "max", "choices", "item_type"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise TemplateValidationError(
                f"Unknown parameter validation field: {unknown[0]}",
                field="validation",
                reason="unknown_field",
            )
        return cls(
            pattern=data.get("pattern"),
            min=data.get("min"),
            max=data.get("max"),
            choices=data.get("choices", ()),
            item_type=data.get("item_type"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible validation mapping."""

        return {
            "pattern": self.pattern,
            "min": self.min,
            "max": self.max,
            "choices": list(thaw_value(self.choices)),
            "item_type": self.item_type.value if self.item_type is not None else None,
        }


TemplateParameterValidation = ParameterValidation


def matches_type(parameter_type: ParameterType, value: Any) -> bool:
    """Return whether a value directly matches a parameter type without coercion."""

    if parameter_type is ParameterType.STRING:
        return isinstance(value, str)
    if parameter_type is ParameterType.INT:
        return isinstance(value, int) and not isinstance(value, bool)
    if parameter_type is ParameterType.FLOAT:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if parameter_type is ParameterType.BOOL:
        return isinstance(value, bool)
    if parameter_type is ParameterType.LIST:
        return isinstance(value, (list, tuple))
    if parameter_type is ParameterType.OBJECT:
        return isinstance(value, Mapping)
    return False


def _value_error(
    parameter_type: ParameterType,
    parameter_name: str,
    reason: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> ParameterValidationError:
    expected = parameter_type.value
    return ParameterValidationError(
        parameter_name,
        f"Invalid value for template parameter {parameter_name!r} (expected {expected})",
        expected_type=expected,
        reason=reason,
        details=details,
    )


def _json_load(
    value: str,
    *,
    expected: type[Any],
    parameter_type: ParameterType,
    parameter_name: str,
) -> Any:
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, ValueError) as exc:
        raise _value_error(parameter_type, parameter_name, "invalid_json") from exc
    if not isinstance(parsed, expected):
        raise _value_error(parameter_type, parameter_name, "invalid_json_type")
    return parsed


def _choice_parameter_type(choice: Any) -> ParameterType | None:
    if isinstance(choice, bool):
        return ParameterType.BOOL
    if isinstance(choice, int):
        return ParameterType.INT
    if isinstance(choice, float):
        return ParameterType.FLOAT
    if isinstance(choice, str):
        return ParameterType.STRING
    if isinstance(choice, (list, tuple)):
        return ParameterType.LIST
    if isinstance(choice, Mapping):
        return ParameterType.OBJECT
    return None


def coerce_value(
    parameter_type: ParameterType,
    validation: ParameterValidation,
    parameter_name: str,
    value: Any,
    *,
    coerce: bool,
) -> Any:
    """Coerce and validate a value for a concrete parameter schema."""

    if value is None:
        raise _value_error(parameter_type, parameter_name, "null_value")
    if parameter_type is ParameterType.STRING:
        if isinstance(value, str):
            normalized: Any = value
        elif coerce and isinstance(value, (bool, int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                raise _value_error(parameter_type, parameter_name, "non_finite_number")
            normalized = str(value)
        else:
            raise _value_error(parameter_type, parameter_name, "invalid_string")
    elif parameter_type is ParameterType.INT:
        if isinstance(value, bool):
            raise _value_error(parameter_type, parameter_name, "invalid_int")
        if isinstance(value, int):
            normalized = value
        elif coerce and isinstance(value, float) and math.isfinite(value) and value.is_integer():
            normalized = int(value)
        elif (
            coerce
            and isinstance(value, str)
            and len(value.strip()) <= 100
            and _INTEGER_PATTERN.fullmatch(value.strip()) is not None
        ):
            normalized = int(value.strip())
        else:
            raise _value_error(parameter_type, parameter_name, "invalid_int")
    elif parameter_type is ParameterType.FLOAT:
        if isinstance(value, bool):
            raise _value_error(parameter_type, parameter_name, "invalid_float")
        if isinstance(value, (int, float)):
            normalized = float(value)
        elif coerce and isinstance(value, str):
            try:
                normalized = float(value.strip())
            except ValueError as exc:
                raise _value_error(parameter_type, parameter_name, "invalid_float") from exc
        else:
            raise _value_error(parameter_type, parameter_name, "invalid_float")
        if not math.isfinite(normalized):
            raise _value_error(parameter_type, parameter_name, "non_finite_number")
    elif parameter_type is ParameterType.BOOL:
        if isinstance(value, bool):
            normalized = value
        elif coerce and isinstance(value, int) and value in (0, 1):
            normalized = bool(value)
        elif coerce and isinstance(value, str) and value.strip().casefold() in (_TRUE_STRINGS | _FALSE_STRINGS):
            normalized = value.strip().casefold() in _TRUE_STRINGS
        else:
            raise _value_error(parameter_type, parameter_name, "invalid_bool")
    elif parameter_type is ParameterType.ENUM:
        for choice in validation.choices:
            if strict_equal(value, choice):
                return thaw_value(choice)
        if coerce:
            for choice in validation.choices:
                choice_type = _choice_parameter_type(choice)
                if choice_type is None:
                    continue
                try:
                    candidate = coerce_value(
                        choice_type, ParameterValidation(), parameter_name, value, coerce=True
                    )
                except ParameterValidationError:
                    continue
                if strict_equal(candidate, choice):
                    return thaw_value(choice)
        raise _value_error(parameter_type, parameter_name, "invalid_choice")
    elif parameter_type is ParameterType.LIST:
        parsed = value
        if isinstance(value, str):
            if not coerce:
                raise _value_error(parameter_type, parameter_name, "invalid_list")
            parsed = _json_load(
                value,
                expected=list,
                parameter_type=parameter_type,
                parameter_name=parameter_name,
            )
        if not isinstance(parsed, (list, tuple)):
            raise _value_error(parameter_type, parameter_name, "invalid_list")
        try:
            normalized = clone_json_value(parsed, field_name=parameter_name)
        except TemplateValidationError as exc:
            raise _value_error(parameter_type, parameter_name, "invalid_list_item") from exc
        if validation.item_type is not None:
            items: list[Any] = []
            for item in normalized:
                if item is None:
                    raise _value_error(parameter_type, parameter_name, "invalid_list_item")
                try:
                    items.append(
                        coerce_value(
                            validation.item_type,
                            ParameterValidation(),
                            parameter_name,
                            item,
                            coerce=coerce,
                        )
                    )
                except ParameterValidationError as exc:
                    raise _value_error(
                        parameter_type,
                        parameter_name,
                        "invalid_list_item",
                        details={"item_type": validation.item_type.value},
                    ) from exc
            normalized = items
    elif parameter_type is ParameterType.OBJECT:
        parsed = value
        if isinstance(value, str):
            if not coerce:
                raise _value_error(parameter_type, parameter_name, "invalid_object")
            parsed = _json_load(
                value,
                expected=dict,
                parameter_type=parameter_type,
                parameter_name=parameter_name,
            )
        if not isinstance(parsed, Mapping):
            raise _value_error(parameter_type, parameter_name, "invalid_object")
        try:
            normalized = clone_json_value(parsed, field_name=parameter_name)
        except TemplateValidationError as exc:
            raise _value_error(parameter_type, parameter_name, "invalid_object") from exc
    else:
        raise _value_error(parameter_type, parameter_name, "unsupported_type")

    if validation.pattern is not None:
        if not isinstance(normalized, str) or re.search(validation.pattern, normalized) is None:
            raise _value_error(parameter_type, parameter_name, "pattern_mismatch")
    if validation.choices and parameter_type is not ParameterType.ENUM:
        if not any(strict_equal(normalized, choice) for choice in validation.choices):
            raise _value_error(parameter_type, parameter_name, "invalid_choice")
    size: int | float | None = None
    if parameter_type in (ParameterType.INT, ParameterType.FLOAT):
        size = normalized
    elif parameter_type in (ParameterType.STRING, ParameterType.LIST, ParameterType.OBJECT):
        size = len(normalized)
    if size is not None:
        if validation.min is not None and size < validation.min:
            raise _value_error(parameter_type, parameter_name, "below_minimum")
        if validation.max is not None and size > validation.max:
            raise _value_error(parameter_type, parameter_name, "above_maximum")
    return normalized


__all__ = [
    "MAX_CHOICES",
    "MAX_DEFINITION_DEPTH",
    "MAX_DEFINITION_NODES",
    "MAX_DEFINITION_STRING_LENGTH",
    "MAX_PATTERN_LENGTH",
    "ParameterType",
    "ParameterValidation",
    "TemplateParameterValidation",
    "canonical_json",
    "clone_json_value",
    "coerce_parameter_type",
    "coerce_value",
    "definition_checksum",
    "freeze_value",
    "matches_type",
    "strict_equal",
    "thaw_value",
]

"""Filter DSL parsing, in-memory predicates, and safe SQL rendering."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import FilterSyntaxError, FilterValidationError

DEFAULT_MAX_CLAUSES = 32
DEFAULT_MAX_VALUE_LENGTH = 1024
DEFAULT_MAX_IN_VALUES = 100
DEFAULT_MAX_FILTER_LENGTH = 8192
DEFAULT_MAX_DOTTED_DEPTH = 8

_FIELD_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_INT_PATTERN = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_PATTERN = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
)
_DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_PLACEHOLDER_PATTERN = re.compile(
    r"^(?:\?|%s|\$[1-9][0-9]*|:[A-Za-z_][A-Za-z0-9_]*)$"
)
_INVALID = object()


class FieldType(StrEnum):
    """Field value types supported by filter coercion and SQL rendering."""

    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    DATE = "date"
    DATETIME = "datetime"
    ENUM = "enum"


class FilterOperator(StrEnum):
    """Operators accepted by the filter DSL."""

    EQ = "eq"
    NE = "ne"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    IN = "in"
    NIN = "nin"
    CONTAINS = "contains"
    STARTSWITH = "startswith"
    ENDSWITH = "endswith"
    ISNULL = "isnull"
    NOTNULL = "notnull"
    BETWEEN = "between"


_ALL_OPERATORS = frozenset(FilterOperator)
_ORDERING = frozenset(
    {FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE}
)
_EQUALITY = frozenset({FilterOperator.EQ, FilterOperator.NE})
_SET = frozenset({FilterOperator.IN, FilterOperator.NIN})
_TEXT = frozenset(
    {FilterOperator.CONTAINS, FilterOperator.STARTSWITH, FilterOperator.ENDSWITH}
)
_NULL = frozenset({FilterOperator.ISNULL, FilterOperator.NOTNULL})
_BETWEEN = frozenset({FilterOperator.BETWEEN})
_UNARY = _NULL

_OPERATORS_BY_TYPE: dict[FieldType, frozenset[FilterOperator]] = {
    FieldType.STR: _ALL_OPERATORS - _ORDERING - _BETWEEN,
    FieldType.INT: _EQUALITY | _ORDERING | _SET | _NULL | _BETWEEN,
    FieldType.FLOAT: _EQUALITY | _ORDERING | _SET | _NULL | _BETWEEN,
    FieldType.BOOL: _EQUALITY | _SET | _NULL,
    FieldType.DATE: _EQUALITY | _ORDERING | _SET | _NULL | _BETWEEN,
    FieldType.DATETIME: _EQUALITY | _ORDERING | _SET | _NULL | _BETWEEN,
    FieldType.ENUM: _EQUALITY | _SET | _NULL,
}
_SCHEMA_KEYS = frozenset({"type", "values", "enum", "allowed_operators"})


@dataclass(frozen=True, slots=True)
class FilterLimits:
    """Resource limits applied while parsing a filter expression."""

    max_clauses: int = DEFAULT_MAX_CLAUSES
    max_value_length: int = DEFAULT_MAX_VALUE_LENGTH
    max_in_values: int = DEFAULT_MAX_IN_VALUES
    max_filter_length: int = DEFAULT_MAX_FILTER_LENGTH
    max_dotted_depth: int = DEFAULT_MAX_DOTTED_DEPTH

    def __post_init__(self) -> None:
        for name in (
            "max_clauses",
            "max_value_length",
            "max_in_values",
            "max_filter_length",
            "max_dotted_depth",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise FilterValidationError(
                    f"{name} must be a positive integer",
                    details={"field": name, "value": repr(value)},
                )


@dataclass(frozen=True, slots=True)
class FieldSchema:
    """Allowlisted field definition used to validate and coerce filter values."""

    name: str
    type: FieldType | str
    enum_values: tuple[str, ...] = ()
    allowed_operators: frozenset[FilterOperator] | Iterable[FilterOperator | str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _FIELD_PATTERN.fullmatch(self.name):
            raise FilterValidationError(
                f"Invalid field name {self.name!r}",
                details={"field": repr(self.name)},
            )
        try:
            field_type = FieldType(self.type)
        except (TypeError, ValueError) as exc:
            raise FilterValidationError(
                f"Unsupported field type {self.type!r} for {self.name!r}",
                details={"field": self.name, "type": repr(self.type)},
            ) from exc
        object.__setattr__(self, "type", field_type)
        if field_type is FieldType.ENUM:
            values = tuple(self.enum_values)
            if not values or any(not isinstance(value, str) or not value for value in values):
                raise FilterValidationError(
                    f"Enum field {self.name!r} requires non-empty string values",
                    details={"field": self.name},
                )
            if len(set(values)) != len(values):
                raise FilterValidationError(
                    f"Enum field {self.name!r} contains duplicate values",
                    details={"field": self.name},
                )
            object.__setattr__(self, "enum_values", values)
        elif self.enum_values:
            raise FilterValidationError(
                f"Enum values supplied for non-enum field {self.name!r}",
                details={"field": self.name, "type": field_type.value},
            )
        supported = _OPERATORS_BY_TYPE[field_type]
        if self.allowed_operators is None:
            operators = supported
        else:
            try:
                operators = frozenset(FilterOperator(op) for op in self.allowed_operators)
            except (TypeError, ValueError) as exc:
                raise FilterValidationError(
                    f"Unsupported operator in allowlist for field {self.name!r}",
                    details={"field": self.name},
                ) from exc
            if not operators or not operators <= supported:
                raise FilterValidationError(
                    f"Operators for field {self.name!r} must be a non-empty subset "
                    f"of {sorted(op.value for op in supported)}",
                    details={"field": self.name, "type": field_type.value},
                )
        object.__setattr__(self, "allowed_operators", operators)

    @property
    def field_type(self) -> FieldType:
        """Return the normalized field type."""

        return FieldType(self.type)

    @property
    def operators(self) -> frozenset[FilterOperator]:
        """Return the normalized operator allowlist."""

        if self.allowed_operators is None:
            return _OPERATORS_BY_TYPE[self.field_type]
        return frozenset(self.allowed_operators)


@dataclass(frozen=True, slots=True)
class FilterClause:
    """One parsed field/operator/value clause."""

    field: str
    operator: FilterOperator
    value: Any

    def __post_init__(self) -> None:
        try:
            operator = FilterOperator(self.operator)
        except (TypeError, ValueError) as exc:
            raise FilterValidationError(
                f"Unknown filter operator {self.operator!r}",
                details={"field": self.field, "operator": repr(self.operator)},
            ) from exc
        object.__setattr__(self, "operator", operator)


def _validate_dotted_depth(name: str, limits: FilterLimits) -> None:
    if len(name.split(".")) > limits.max_dotted_depth:
        raise FilterValidationError(
            f"Field path {name!r} exceeds maximum depth {limits.max_dotted_depth}",
            details={"field": name, "max_dotted_depth": limits.max_dotted_depth},
        )


def normalize_schema(
    schema: Mapping[str, FieldSchema | str | Mapping[str, Any]],
) -> Mapping[str, FieldSchema]:
    """Validate and normalize a field schema mapping."""

    if not isinstance(schema, Mapping):
        raise FilterValidationError("schema must be a mapping of field definitions")
    normalized: dict[str, FieldSchema] = {}
    for name, definition in schema.items():
        if not isinstance(name, str):
            raise FilterValidationError("schema field names must be strings")
        if isinstance(definition, FieldSchema):
            if definition.name != name:
                raise FilterValidationError(
                    f"Schema key {name!r} does not match FieldSchema name {definition.name!r}",
                    details={"field": name},
                )
            normalized[name] = definition
            continue
        if isinstance(definition, str):
            normalized[name] = FieldSchema(name, definition)
            continue
        if not isinstance(definition, Mapping):
            raise FilterValidationError(
                f"Schema definition for {name!r} must be a type name or mapping",
                details={"field": name, "definition_type": type(definition).__name__},
            )
        unknown = set(definition) - _SCHEMA_KEYS
        if unknown:
            raise FilterValidationError(
                f"Unknown schema keys for {name!r}: {sorted(map(str, unknown))}",
                details={"field": name, "unknown": sorted(map(str, unknown))},
            )
        if "type" not in definition:
            raise FilterValidationError(f"Schema definition for {name!r} requires 'type'")
        values = definition.get("values", definition.get("enum", ()))
        if not isinstance(values, (tuple, list)):
            raise FilterValidationError(f"Enum values for {name!r} must be a sequence")
        allowed = definition.get("allowed_operators")
        if allowed is not None and not isinstance(allowed, (tuple, list, set, frozenset)):
            raise FilterValidationError(
                f"allowed_operators for {name!r} must be a sequence"
            )
        normalized[name] = FieldSchema(
            name,
            definition["type"],
            enum_values=tuple(values),
            allowed_operators=allowed,
        )
    return MappingProxyType(normalized)


def _parse_bool(raw: str, *, field: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in ("true", "1"):
        return True
    if lowered in ("false", "0"):
        return False
    raise FilterValidationError(
        f"Field {field!r} expects bool, got {raw!r}",
        details={"field": field, "type": "bool", "value": raw},
    )


def _parse_datetime(raw: str, *, field: str) -> datetime:
    if len(raw) < 11 or ("T" not in raw and "t" not in raw and " " not in raw):
        raise FilterValidationError(
            f"Field {field!r} expects datetime, got {raw!r}",
            details={"field": field, "type": "datetime", "value": raw},
        )
    text = raw
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FilterValidationError(
            f"Field {field!r} expects datetime, got {raw!r}",
            details={"field": field, "type": "datetime", "value": raw},
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_query_value(field: FieldSchema, raw: str) -> Any:
    field_name = field.name
    field_type = field.field_type
    if field_type is FieldType.STR:
        return raw
    if field_type is FieldType.ENUM:
        if raw not in field.enum_values:
            raise FilterValidationError(
                f"Invalid enum value {raw!r} for field {field_name!r}; "
                f"allowed: {list(field.enum_values)}",
                details={"field": field_name, "value": raw, "allowed": list(field.enum_values)},
            )
        return raw
    if field_type is FieldType.INT:
        if not _INT_PATTERN.fullmatch(raw):
            raise FilterValidationError(
                f"Field {field_name!r} expects int, got {raw!r}",
                details={"field": field_name, "type": "int", "value": raw},
            )
        return int(raw)
    if field_type is FieldType.FLOAT:
        if not _FLOAT_PATTERN.fullmatch(raw):
            raise FilterValidationError(
                f"Field {field_name!r} expects float, got {raw!r}",
                details={"field": field_name, "type": "float", "value": raw},
            )
        value = float(raw)
        if not math.isfinite(value):
            raise FilterValidationError(
                f"Field {field_name!r} expects finite float, got {raw!r}",
                details={"field": field_name, "type": "float", "value": raw},
            )
        return value
    if field_type is FieldType.BOOL:
        return _parse_bool(raw, field=field_name)
    if field_type is FieldType.DATE:
        if not _DATE_PATTERN.fullmatch(raw):
            raise FilterValidationError(
                f"Field {field_name!r} expects date, got {raw!r}",
                details={"field": field_name, "type": "date", "value": raw},
            )
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise FilterValidationError(
                f"Field {field_name!r} expects date, got {raw!r}",
                details={"field": field_name, "type": "date", "value": raw},
            ) from exc
    return _parse_datetime(raw, field=field_name)


def _coerce_record_value(field: FieldSchema, raw: Any) -> Any:
    if raw is None:
        return None
    field_type = field.field_type
    if field_type is FieldType.STR:
        return raw if isinstance(raw, str) else _INVALID
    if field_type is FieldType.ENUM:
        return raw if isinstance(raw, str) and raw in field.enum_values else _INVALID
    if field_type is FieldType.INT:
        if isinstance(raw, bool):
            return _INVALID
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str) and _INT_PATTERN.fullmatch(raw):
            return int(raw)
        return _INVALID
    if field_type is FieldType.FLOAT:
        if isinstance(raw, bool):
            return _INVALID
        if isinstance(raw, (int, float)):
            value = float(raw)
            return value if math.isfinite(value) else _INVALID
        if isinstance(raw, str) and _FLOAT_PATTERN.fullmatch(raw):
            value = float(raw)
            return value if math.isfinite(value) else _INVALID
        return _INVALID
    if field_type is FieldType.BOOL:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0"):
            return raw.strip().lower() in ("true", "1")
        return _INVALID
    if field_type is FieldType.DATE:
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str) and _DATE_PATTERN.fullmatch(raw):
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return _INVALID
        return _INVALID
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if isinstance(raw, str):
        try:
            return _parse_datetime(raw, field=field.name)
        except FilterValidationError:
            return _INVALID
    return _INVALID


def _get_path(record: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    current: Any = record
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _clause_predicate(clause: FilterClause, field: FieldSchema) -> Callable[[Mapping[str, Any]], bool]:
    operator = clause.operator
    expected = clause.value

    def matches(record: Mapping[str, Any]) -> bool:
        exists, raw = _get_path(record, clause.field)
        if operator is FilterOperator.ISNULL:
            return (not exists or raw is None) if expected else (exists and raw is not None)
        if operator is FilterOperator.NOTNULL:
            return (exists and raw is not None) if expected else (not exists or raw is None)
        if not exists:
            return False
        actual = _coerce_record_value(field, raw)
        if actual is _INVALID:
            return False
        if operator is FilterOperator.EQ:
            return actual is not None and actual == expected
        if operator is FilterOperator.NE:
            return actual is not None and actual != expected
        if operator in _ORDERING:
            if actual is None:
                return False
            try:
                if operator is FilterOperator.GT:
                    return actual > expected
                if operator is FilterOperator.GTE:
                    return actual >= expected
                if operator is FilterOperator.LT:
                    return actual < expected
                return actual <= expected
            except TypeError:
                return False
        if operator in _SET:
            if actual is None:
                return False
            return actual in expected if operator is FilterOperator.IN else actual not in expected
        if operator in _TEXT:
            if not isinstance(actual, str):
                return False
            if operator is FilterOperator.CONTAINS:
                return expected in actual
            if operator is FilterOperator.STARTSWITH:
                return actual.startswith(expected)
            return actual.endswith(expected)
        if actual is None:
            return False
        lower, upper = expected
        return lower <= actual <= upper

    return matches


def quote_identifier(identifier: str) -> str:
    """Quote a validated dotted identifier for safe SQL embedding."""

    if not isinstance(identifier, str) or not _FIELD_PATTERN.fullmatch(identifier):
        raise FilterValidationError(f"Invalid SQL identifier {identifier!r}")
    return ".".join(f'"{part}"' for part in identifier.split("."))


def _encode_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_encode_value(item) for item in value]
    return value


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class FilterExpression:
    """Compiled AND-combined filter clauses with predicate and SQL renderers."""

    clauses: tuple[FilterClause, ...]
    schema: Mapping[str, FieldSchema]

    def __post_init__(self) -> None:
        object.__setattr__(self, "clauses", tuple(self.clauses))

    def __call__(self, record: Mapping[str, Any]) -> bool:
        """Return whether *record* satisfies every clause."""

        for clause in self.clauses:
            field = self.schema.get(clause.field)
            if field is None or clause.operator not in field.operators:
                return False
            if not _clause_predicate(clause, field)(record):
                return False
        return True

    def to_sql(
        self,
        *,
        quote: Callable[[str], str] = quote_identifier,
        placeholder: str = "?",
    ) -> tuple[str, tuple[Any, ...]]:
        """Render an AND-combined SQL WHERE fragment and parameter tuple."""

        if not isinstance(placeholder, str) or not _PLACEHOLDER_PATTERN.fullmatch(placeholder):
            raise FilterValidationError(f"Unsafe SQL placeholder {placeholder!r}")
        if not callable(quote):
            raise FilterValidationError("quote must be callable")
        parts: list[str] = []
        params: list[Any] = []
        for clause in self.clauses:
            field = self.schema.get(clause.field)
            if field is None:
                raise FilterValidationError(
                    f"Unknown filter field {clause.field!r}",
                    details={"field": clause.field},
                )
            if clause.operator not in field.operators:
                raise FilterValidationError(
                    f"Operator {clause.operator.value!r} is not allowed for field {field.name!r}",
                    details={"field": field.name, "operator": clause.operator.value},
                )
            column = quote_identifier(clause.field) if quote is quote_identifier else quote(clause.field)
            operator = clause.operator
            if operator in _NULL:
                if not isinstance(clause.value, bool):
                    raise FilterValidationError(
                        f"{operator.value} requires a boolean value",
                        details={"field": field.name, "operator": operator.value},
                    )
                wants_null = clause.value if operator is FilterOperator.ISNULL else not clause.value
                parts.append(f"{column} IS {'NULL' if wants_null else 'NOT NULL'}")
                continue
            if operator in _EQUALITY:
                if clause.value is None:
                    raise FilterValidationError(
                        f"Use isnull/notnull for null comparisons on {field.name!r}"
                    )
                parts.append(f"{column} {'=' if operator is FilterOperator.EQ else '<>'} {placeholder}")
                params.append(clause.value)
                continue
            if operator in _ORDERING:
                symbol = {
                    FilterOperator.GT: ">",
                    FilterOperator.GTE: ">=",
                    FilterOperator.LT: "<",
                    FilterOperator.LTE: "<=",
                }[operator]
                parts.append(f"{column} {symbol} {placeholder}")
                params.append(clause.value)
                continue
            if operator in _SET:
                values = tuple(clause.value)
                if not values:
                    raise FilterValidationError(f"{operator.value} requires at least one value")
                marks = ", ".join(placeholder for _ in values)
                parts.append(f"{column} {'IN' if operator is FilterOperator.IN else 'NOT IN'} ({marks})")
                params.extend(values)
                continue
            if operator in _TEXT:
                if not isinstance(clause.value, str):
                    raise FilterValidationError(f"{operator.value} requires a string value")
                escaped = _escape_like(clause.value)
                if operator is FilterOperator.CONTAINS:
                    pattern = f"%{escaped}%"
                elif operator is FilterOperator.STARTSWITH:
                    pattern = f"{escaped}%"
                else:
                    pattern = f"%{escaped}"
                parts.append(f"{column} LIKE {placeholder} ESCAPE '\\'")
                params.append(pattern)
                continue
            lower, upper = clause.value
            parts.append(f"{column} BETWEEN {placeholder} AND {placeholder}")
            params.extend((lower, upper))
        return " AND ".join(parts), tuple(params)

    def fingerprint(self) -> str:
        """Return a stable SHA-256 fingerprint of the normalized clauses."""

        canonical = [
            [clause.field, clause.operator.value, _encode_value(clause.value)]
            for clause in self.clauses
        ]
        payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_clause_values(
    field: FieldSchema,
    operator: FilterOperator,
    raw_value: str | None,
    limits: FilterLimits,
) -> Any:
    if operator in _UNARY:
        if raw_value is None or raw_value == "":
            return True
        if len(raw_value) > limits.max_value_length:
            raise FilterValidationError(
                f"Filter value for {field.name!r} exceeds {limits.max_value_length} characters"
            )
        return _parse_bool(raw_value, field=field.name)
    if raw_value is None or raw_value == "":
        raise FilterValidationError(
            f"Operator {operator.value!r} requires a value for field {field.name!r}",
            details={"field": field.name, "operator": operator.value},
        )
    if operator is FilterOperator.BETWEEN:
        bounds = raw_value.split(",")
        if len(bounds) != 2 or any(not bound for bound in bounds):
            raise FilterValidationError(
                f"between requires exactly two values for field {field.name!r}",
                details={"field": field.name, "operator": "between"},
            )
        for bound in bounds:
            if len(bound) > limits.max_value_length:
                raise FilterValidationError(
                    f"Filter value for {field.name!r} exceeds {limits.max_value_length} characters"
                )
        lower = _coerce_query_value(field, bounds[0])
        upper = _coerce_query_value(field, bounds[1])
        if lower > upper:
            raise FilterValidationError(
                f"between lower bound must not exceed upper bound for {field.name!r}",
                details={"field": field.name, "lower": bounds[0], "upper": bounds[1]},
            )
        return (lower, upper)
    if operator in _SET:
        items = raw_value.split("|")
        if len(items) > limits.max_in_values:
            raise FilterValidationError(
                f"{operator.value} accepts at most {limits.max_in_values} values",
                details={"field": field.name, "count": len(items), "max": limits.max_in_values},
            )
        if any(not item for item in items):
            raise FilterValidationError(
                f"{operator.value} values must not be empty for field {field.name!r}",
                details={"field": field.name, "operator": operator.value},
            )
        for item in items:
            if len(item) > limits.max_value_length:
                raise FilterValidationError(
                    f"Filter value for {field.name!r} exceeds {limits.max_value_length} characters"
                )
        return tuple(_coerce_query_value(field, item) for item in items)
    if len(raw_value) > limits.max_value_length:
        raise FilterValidationError(
            f"Filter value for {field.name!r} exceeds {limits.max_value_length} characters",
            details={"field": field.name, "max_value_length": limits.max_value_length},
        )
    return _coerce_query_value(field, raw_value)


def parse_filter(
    filter_str: str | None,
    schema: Mapping[str, FieldSchema | str | Mapping[str, Any]],
    *,
    limits: FilterLimits | None = None,
) -> FilterExpression:
    """Parse an AND-combined filter DSL string against an allowlisted schema."""

    active_limits = limits if limits is not None else FilterLimits()
    if not isinstance(active_limits, FilterLimits):
        raise FilterValidationError("limits must be a FilterLimits instance")
    if filter_str is None:
        return FilterExpression((), normalize_schema(schema))
    if not isinstance(filter_str, str):
        raise FilterSyntaxError("filter must be a string")
    if len(filter_str) > active_limits.max_filter_length:
        raise FilterValidationError(
            f"filter exceeds maximum length {active_limits.max_filter_length}",
            details={"length": len(filter_str), "max": active_limits.max_filter_length},
        )
    if "\x00" in filter_str:
        raise FilterSyntaxError("filter must not contain NUL characters")
    fields = normalize_schema(schema)
    raw = filter_str.strip()
    if not raw:
        return FilterExpression((), fields)
    if raw.startswith(",") or raw.endswith(",") or ",," in raw:
        raise FilterSyntaxError("filter contains an empty clause")
    tokens = [token.strip() for token in raw.split(",")]
    clauses: list[FilterClause] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            raise FilterSyntaxError("filter contains an empty clause")
        field_name, field_sep, remainder = token.partition(":")
        if not field_sep or not field_name:
            raise FilterSyntaxError(
                f"Malformed filter clause {token!r}; expected field:operator:value",
                details={"clause": token},
            )
        operator_text, operator_sep, raw_value = remainder.partition(":")
        if not operator_text:
            raise FilterSyntaxError(f"Missing operator in filter clause {token!r}")
        try:
            operator = FilterOperator(operator_text)
        except ValueError as exc:
            raise FilterValidationError(
                f"Unknown filter operator {operator_text!r}",
                details={"field": field_name, "operator": operator_text},
            ) from exc
        field = fields.get(field_name)
        if field is None:
            raise FilterValidationError(
                f"Unknown filter field {field_name!r}",
                details={"field": field_name},
            )
        _validate_dotted_depth(field_name, active_limits)
        if operator not in field.operators:
            raise FilterValidationError(
                f"Operator {operator.value!r} is not allowed for field {field_name!r}",
                details={"field": field_name, "operator": operator.value},
            )
        if not operator_sep:
            if operator not in _UNARY:
                raise FilterSyntaxError(
                    f"Operator {operator.value!r} requires a value in clause {token!r}"
                )
            value = _parse_clause_values(field, operator, None, active_limits)
            index += 1
        elif operator is FilterOperator.BETWEEN:
            bounds = [raw_value]
            index += 1
            while len(bounds) < 2 and index < len(tokens):
                candidate = tokens[index]
                if not candidate:
                    raise FilterSyntaxError("filter contains an empty clause")
                if ":" in candidate:
                    break
                bounds.append(candidate)
                index += 1
            if index < len(tokens) and ":" not in tokens[index]:
                raise FilterValidationError(
                    f"between requires exactly two values for field {field_name!r}"
                )
            if len(bounds) != 2:
                raise FilterValidationError(
                    f"between requires exactly two values for field {field_name!r}"
                )
            value = _parse_clause_values(field, operator, ",".join(bounds), active_limits)
        else:
            value = _parse_clause_values(field, operator, raw_value, active_limits)
            index += 1
        if len(clauses) >= active_limits.max_clauses:
            raise FilterValidationError(
                f"filter exceeds maximum clause count {active_limits.max_clauses}",
                details={"max_clauses": active_limits.max_clauses},
            )
        clauses.append(FilterClause(field_name, operator, value))
    return FilterExpression(tuple(clauses), fields)


def compile_filter(
    filter_str: str | None,
    schema: Mapping[str, FieldSchema | str | Mapping[str, Any]],
    *,
    limits: FilterLimits | None = None,
) -> FilterExpression:
    """Compile a filter DSL string into a reusable record predicate."""

    return parse_filter(filter_str, schema, limits=limits)


def build_where(
    filter_str: str | None,
    schema: Mapping[str, FieldSchema | str | Mapping[str, Any]],
    *,
    limits: FilterLimits | None = None,
    quote: Callable[[str], str] = quote_identifier,
    placeholder: str = "?",
) -> tuple[str, tuple[Any, ...]]:
    """Parse a filter and render a parameterized SQL WHERE fragment."""

    expression = parse_filter(filter_str, schema, limits=limits)
    return expression.to_sql(quote=quote, placeholder=placeholder)


__all__ = [
    "DEFAULT_MAX_CLAUSES",
    "DEFAULT_MAX_DOTTED_DEPTH",
    "DEFAULT_MAX_FILTER_LENGTH",
    "DEFAULT_MAX_IN_VALUES",
    "DEFAULT_MAX_VALUE_LENGTH",
    "FieldSchema",
    "FieldType",
    "FilterClause",
    "FilterExpression",
    "FilterLimits",
    "FilterOperator",
    "build_where",
    "compile_filter",
    "normalize_schema",
    "parse_filter",
    "quote_identifier",
]

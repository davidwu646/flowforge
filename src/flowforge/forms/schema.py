"""Form schema definitions, conditional visibility, and computed fields."""

from __future__ import annotations

import ast
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import ComputedFieldError, FormSchemaError, InvalidFieldError

MAX_FIELD_NAME_LENGTH = 64
MAX_SCHEMA_ID_LENGTH = 128
MAX_LABEL_LENGTH = 200
MAX_TEXT_LENGTH = 2_000
MAX_OPTIONS = 500
MAX_EXPRESSION_LENGTH = 500
MAX_EXPRESSION_NODES = 100
MIN_RATING = 0
MAX_RATING = 5

_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_SCHEMA_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_UNSET = object()
_ALLOWED_VALIDATORS = frozenset(
    {
        "min_length",
        "max_length",
        "min_value",
        "max_value",
        "pattern",
        "min_items",
        "max_items",
    }
)


class FieldType(StrEnum):
    """Supported human-task form field types."""

    TEXT = "text"
    TEXTAREA = "textarea"
    NUMBER = "number"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    SELECT = "select"
    MULTISELECT = "multiselect"
    DATE = "date"
    DATETIME = "datetime"
    EMAIL = "email"
    URL = "url"
    FILE_REF = "file_ref"
    RATING = "rating"
    HIDDEN = "hidden"


class UnknownFieldPolicy(StrEnum):
    """How validation treats keys not declared by the schema."""

    REJECT = "reject"
    IGNORE = "ignore"


def _coerce_field_type(value: object) -> FieldType:
    if isinstance(value, FieldType):
        return value
    if not isinstance(value, str):
        raise InvalidFieldError("field type must be a string or FieldType")
    try:
        return FieldType(value.strip().lower())
    except ValueError as exc:
        raise InvalidFieldError(
            f"unsupported field type {value!r}",
            reason="unsupported_type",
            details={"allowed": tuple(item.value for item in FieldType)},
        ) from exc


def _coerce_unknown_policy(value: object) -> UnknownFieldPolicy:
    if isinstance(value, UnknownFieldPolicy):
        return value
    if not isinstance(value, str):
        raise FormSchemaError("unknown_field_policy must be a string or enum")
    try:
        return UnknownFieldPolicy(value.strip().lower())
    except ValueError as exc:
        raise FormSchemaError(
            "unknown_field_policy must be 'reject' or 'ignore'",
            reason="unsupported_unknown_field_policy",
        ) from exc


def _validate_field_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidFieldError("field name must be a string", reason="invalid_name")
    if not name or len(name) > MAX_FIELD_NAME_LENGTH or not _FIELD_NAME_RE.fullmatch(name):
        raise InvalidFieldError(
            f"invalid field name {name!r}: use lowercase slug characters",
            field=name if isinstance(name, str) else None,
            reason="invalid_name",
        )
    return name


def _is_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


@dataclass(frozen=True, slots=True)
class VisibilityRule:
    """Show a field only when another field equals or belongs to a value set."""

    field: str
    equals: Any = _UNSET
    in_values: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        _validate_field_name(self.field)
        has_equals = self.equals is not _UNSET
        if isinstance(self.in_values, (str, bytes, bytearray)) or not isinstance(
            self.in_values, Iterable
        ):
            raise FormSchemaError("visibility in_values must be an iterable")
        values = tuple(self.in_values)
        if has_equals and values:
            raise FormSchemaError("visibility rule cannot use both equals and in_values")
        if not has_equals and not values:
            raise FormSchemaError("visibility rule requires equals or non-empty in_values")
        for item in values:
            if not isinstance(item, (str, int, float, bool)) and item is not None:
                raise FormSchemaError("visibility values must be JSON scalars")
        object.__setattr__(self, "in_values", values)

    @classmethod
    def when_equals(cls, field: str, value: Any) -> VisibilityRule:
        """Build an equality visibility rule."""

        return cls(field=field, equals=value)

    @classmethod
    def when_in(cls, field: str, values: Iterable[Any]) -> VisibilityRule:
        """Build a membership visibility rule."""

        return cls(field=field, in_values=tuple(values))

    def matches(self, values: Mapping[str, Any]) -> bool:
        """Return whether the referenced field satisfies this rule."""

        current = values.get(self.field)
        if self.equals is not _UNSET:
            return current == self.equals
        if isinstance(current, (list, tuple, set, frozenset)):
            return any(item in self.in_values for item in current)
        return current in self.in_values

    def to_dict(self) -> dict[str, Any]:
        """Serialize the rule to JSON-compatible primitives."""

        if self.equals is not _UNSET:
            return {"field": self.field, "equals": self.equals}
        return {"field": self.field, "in": list(self.in_values)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisibilityRule:
        """Reconstruct a visibility rule from serialized state."""

        if not isinstance(raw, Mapping):
            raise FormSchemaError("visibility rule must be an object")
        unknown = set(raw) - {"field", "equals", "in", "in_values"}
        if unknown:
            raise FormSchemaError("visibility rule contains unknown keys")
        if "field" not in raw:
            raise FormSchemaError("visibility rule requires field")
        if "equals" in raw:
            return cls(field=raw["field"], equals=raw["equals"])
        values = raw.get("in", raw.get("in_values", ()))
        return cls(field=raw["field"], in_values=tuple(values))


def _normalize_validators(field_type: FieldType, raw: object) -> Mapping[str, Any]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise InvalidFieldError("validators must be a mapping")
    unknown = sorted(set(raw) - _ALLOWED_VALIDATORS)
    if unknown:
        raise InvalidFieldError(
            f"unknown validator {unknown[0]!r}", reason="unknown_validator"
        )
    validators: dict[str, Any] = {}
    for key, value in raw.items():
        if key in {"min_length", "max_length", "min_items", "max_items"}:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise InvalidFieldError(f"validator {key} must be a non-negative integer")
            validators[key] = value
        elif key in {"min_value", "max_value"}:
            if not _is_number(value):
                raise InvalidFieldError(f"validator {key} must be a finite number")
            validators[key] = value
        elif key == "pattern":
            if not isinstance(value, str) or not value or len(value) > 500:
                raise InvalidFieldError("validator pattern must be a non-empty string")
            try:
                re.compile(value)
            except re.error as exc:
                raise InvalidFieldError("validator pattern is not a valid regex") from exc
            validators[key] = value
    if "min_length" in validators and "max_length" in validators:
        if validators["min_length"] > validators["max_length"]:
            raise InvalidFieldError("min_length cannot exceed max_length")
    if "min_value" in validators and "max_value" in validators:
        if validators["min_value"] > validators["max_value"]:
            raise InvalidFieldError("min_value cannot exceed max_value")
    if "min_items" in validators and "max_items" in validators:
        if validators["min_items"] > validators["max_items"]:
            raise InvalidFieldError("min_items cannot exceed max_items")
    string_types = {FieldType.TEXT, FieldType.TEXTAREA, FieldType.EMAIL, FieldType.URL}
    for key in ("min_length", "max_length", "pattern"):
        if key in validators and field_type not in string_types:
            raise InvalidFieldError(f"validator {key} is not valid for {field_type.value}")
    for key in ("min_value", "max_value"):
        if key in validators and field_type not in {
            FieldType.NUMBER,
            FieldType.INTEGER,
            FieldType.RATING,
        }:
            raise InvalidFieldError(f"validator {key} is not valid for {field_type.value}")
    for key in ("min_items", "max_items"):
        if key in validators and field_type is not FieldType.MULTISELECT:
            raise InvalidFieldError(f"validator {key} is not valid for {field_type.value}")
    return MappingProxyType(validators)


def _normalize_options(field_type: FieldType, raw: object) -> tuple[str, ...]:
    if raw is None:
        options: tuple[object, ...] = ()
    elif isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Iterable):
        raise InvalidFieldError("options must be an iterable of strings")
    else:
        options = tuple(raw)
    if field_type in {FieldType.SELECT, FieldType.MULTISELECT}:
        if not options:
            raise InvalidFieldError(
                f"{field_type.value} fields require at least one option",
                reason="options_required",
            )
    elif options:
        raise InvalidFieldError(
            f"options are not allowed for {field_type.value} fields",
            reason="options_not_allowed",
        )
    if len(options) > MAX_OPTIONS:
        raise InvalidFieldError("too many field options")
    normalized: list[str] = []
    for option in options:
        if not isinstance(option, str) or not option.strip() or len(option) > MAX_LABEL_LENGTH:
            raise InvalidFieldError("options must be non-empty strings")
        normalized.append(option)
    if len(set(normalized)) != len(normalized):
        raise InvalidFieldError("options must be unique")
    return tuple(normalized)


def _parse_iso_date(value: str) -> date:
    if len(value) != 10:
        raise ValueError("date must use YYYY-MM-DD")
    return date.fromisoformat(value)


def _parse_iso_datetime(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _validate_default(field: FormField) -> Any:
    value = field.default
    if value is None:
        return None
    kind = field.type
    if kind in {FieldType.TEXT, FieldType.TEXTAREA, FieldType.EMAIL, FieldType.URL, FieldType.HIDDEN}:
        if not isinstance(value, str):
            raise InvalidFieldError(f"default for {kind.value} must be a string")
    elif kind in {FieldType.NUMBER, FieldType.INTEGER}:
        if not _is_number(value):
            raise InvalidFieldError(f"default for {kind.value} must be a finite number")
        if kind is FieldType.INTEGER and isinstance(value, float):
            raise InvalidFieldError("default for integer must be an integer")
    elif kind is FieldType.BOOLEAN:
        if not isinstance(value, bool):
            raise InvalidFieldError("default for boolean must be a boolean")
    elif kind is FieldType.SELECT:
        if value not in field.options:
            raise InvalidFieldError("default for select must be one of the options")
    elif kind is FieldType.MULTISELECT:
        if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, (list, tuple)):
            raise InvalidFieldError("default for multiselect must be a list of options")
        normalized = tuple(value)
        if len(set(normalized)) != len(normalized) or any(item not in field.options for item in normalized):
            raise InvalidFieldError("default for multiselect must contain unique options")
        value = normalized
    elif kind is FieldType.DATE:
        if isinstance(value, datetime):
            raise InvalidFieldError("default for date must not include a time")
        if isinstance(value, str):
            try:
                value = _parse_iso_date(value)
            except ValueError as exc:
                raise InvalidFieldError("default for date must be ISO YYYY-MM-DD") from exc
        if not isinstance(value, date):
            raise InvalidFieldError("default for date must be a date or ISO string")
    elif kind is FieldType.DATETIME:
        if isinstance(value, str):
            try:
                value = _parse_iso_datetime(value)
            except ValueError as exc:
                raise InvalidFieldError("default for datetime must be ISO 8601") from exc
        if not isinstance(value, datetime):
            raise InvalidFieldError("default for datetime must be a datetime or ISO string")
    elif kind is FieldType.FILE_REF:
        if not isinstance(value, Mapping):
            raise InvalidFieldError("default for file_ref must be an object")
        file_id = value.get("id")
        if not isinstance(file_id, str) or not file_id.strip():
            raise InvalidFieldError("default file_ref must include a non-empty id")
    elif kind is FieldType.RATING:
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidFieldError("default for rating must be an integer")
        low = field.validators.get("min_value", MIN_RATING)
        high = field.validators.get("max_value", MAX_RATING)
        if not low <= value <= high:
            raise InvalidFieldError("default for rating is out of bounds")
    _validate_default_validators(field, value)
    return value


def _validate_default_validators(field: FormField, value: Any) -> None:
    validators = field.validators
    if isinstance(value, str):
        if len(value) < validators.get("min_length", 0):
            raise InvalidFieldError("default is shorter than min_length")
        if "max_length" in validators and len(value) > validators["max_length"]:
            raise InvalidFieldError("default is longer than max_length")
        if "pattern" in validators and re.search(validators["pattern"], value) is None:
            raise InvalidFieldError("default does not match pattern")
    if _is_number(value):
        if "min_value" in validators and value < validators["min_value"]:
            raise InvalidFieldError("default is below min_value")
        if "max_value" in validators and value > validators["max_value"]:
            raise InvalidFieldError("default is above max_value")
    if isinstance(value, (list, tuple)):
        if len(value) < validators.get("min_items", 0):
            raise InvalidFieldError("default has fewer than min_items")
        if "max_items" in validators and len(value) > validators["max_items"]:
            raise InvalidFieldError("default has more than max_items")


@dataclass(frozen=True, slots=True)
class FormField:
    """One validated field declaration in a form schema."""

    name: str
    label: str
    type: FieldType | str = FieldType.TEXT
    required: bool = False
    default: Any = None
    placeholder: str | None = None
    help_text: str | None = None
    options: tuple[str, ...] = ()
    validators: Mapping[str, Any] = field(default_factory=dict)
    visible_when: VisibilityRule | None = None
    computed: str | None = None

    def __post_init__(self) -> None:
        name = _validate_field_name(self.name)
        field_type = _coerce_field_type(self.type)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "type", field_type)
        if not isinstance(self.label, str) or not self.label.strip() or len(self.label) > MAX_LABEL_LENGTH:
            raise InvalidFieldError("label must be a non-empty string", field=name)
        object.__setattr__(self, "label", self.label.strip())
        if not isinstance(self.required, bool):
            raise InvalidFieldError("required must be a boolean", field=name)
        for attr in ("placeholder", "help_text"):
            text = getattr(self, attr)
            if text is not None and (not isinstance(text, str) or len(text) > MAX_TEXT_LENGTH):
                raise InvalidFieldError(f"{attr} must be a string up to {MAX_TEXT_LENGTH} chars", field=name)
        options = _normalize_options(field_type, self.options)
        object.__setattr__(self, "options", options)
        validators = _normalize_validators(field_type, self.validators)
        object.__setattr__(self, "validators", validators)
        if self.visible_when is not None:
            if isinstance(self.visible_when, Mapping):
                object.__setattr__(self, "visible_when", VisibilityRule.from_dict(self.visible_when))
            elif not isinstance(self.visible_when, VisibilityRule):
                raise InvalidFieldError("visible_when must be a VisibilityRule", field=name)
            if self.visible_when.field == name:
                raise InvalidFieldError("a field cannot depend on itself for visibility", field=name)
        if self.computed is not None:
            if not isinstance(self.computed, str) or not self.computed.strip():
                raise InvalidFieldError("computed must be a non-empty expression", field=name)
            if len(self.computed) > MAX_EXPRESSION_LENGTH:
                raise InvalidFieldError("computed expression is too long", field=name)
            _compile_expression(self.computed, field_name=name)
        object.__setattr__(self, "default", _validate_default(self))

    @property
    def field_type(self) -> FieldType:
        """Alias for :attr:`type`."""

        return self.type

    @property
    def is_computed(self) -> bool:
        """Return whether this field is derived from other values."""

        return self.computed is not None

    def is_visible(self, values: Mapping[str, Any]) -> bool:
        """Return whether this field should be shown for ``values``."""

        if self.visible_when is None:
            return True
        return self.visible_when.matches(values)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the field to JSON-compatible primitives."""

        payload: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "type": self.type.value,
            "required": self.required,
            "default": self.default,
            "placeholder": self.placeholder,
            "help_text": self.help_text,
            "options": list(self.options),
            "validators": dict(self.validators),
            "visible_when": self.visible_when.to_dict() if self.visible_when else None,
            "computed": self.computed,
        }
        if isinstance(self.default, (date, datetime)):
            payload["default"] = self.default.isoformat()
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FormField:
        """Build a field from :meth:`to_dict` output."""

        if not isinstance(raw, Mapping):
            raise FormSchemaError("field definition must be an object")
        return cls(
            name=raw.get("name"),  # type: ignore[arg-type]
            label=raw.get("label"),  # type: ignore[arg-type]
            type=raw.get("type", FieldType.TEXT),
            required=raw.get("required", False),
            default=raw.get("default"),
            placeholder=raw.get("placeholder"),
            help_text=raw.get("help_text"),
            options=tuple(raw.get("options", ())),
            validators=raw.get("validators", {}),
            visible_when=raw.get("visible_when"),
            computed=raw.get("computed"),
        )


_BINARY_OPS = {
    ast.Add: lambda left, right: left + right,
    ast.Sub: lambda left, right: left - right,
    ast.Mult: lambda left, right: left * right,
    ast.Div: lambda left, right: left / right,
    ast.FloorDiv: lambda left, right: left // right,
    ast.Mod: lambda left, right: left % right,
}

_OPERATOR_NODES = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.UAdd, ast.USub)


def _compile_expression(expression: str, *, field_name: str) -> ast.Expression:
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise InvalidFieldError("computed expression is not valid syntax", field=field_name) from exc
    count = 0
    for node in ast.walk(tree):
        count += 1
        if count > MAX_EXPRESSION_NODES:
            raise InvalidFieldError("computed expression is too complex", field=field_name)
        if isinstance(node, (ast.Expression, ast.Name, ast.Load, ast.Constant, *_OPERATOR_NODES)):
            continue
        if isinstance(node, ast.BinOp):
            if type(node.op) not in _BINARY_OPS:
                raise InvalidFieldError("unsupported arithmetic operator", field=field_name)
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            continue
        raise InvalidFieldError(
            f"unsupported expression construct {type(node).__name__}",
            field=field_name,
            reason="unsafe_expression",
        )
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and not isinstance(node.value, (str, int, float, bool, type(None))):
            raise InvalidFieldError("unsupported constant in computed expression", field=field_name)
    return tree


def expression_names(tree: ast.Expression) -> frozenset[str]:
    """Return all field names referenced by a compiled expression."""

    return frozenset(node.id for node in ast.walk(tree) if isinstance(node, ast.Name))


def _evaluate_expression(tree: ast.Expression, values: Mapping[str, Any], *, field_name: str) -> Any:
    def evaluate(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in values:
                raise ComputedFieldError(field_name, f"missing value for {node.id!r}")
            return values[node.id]
        if isinstance(node, ast.UnaryOp):
            operand = evaluate(node.operand)
            if not _is_number(operand):
                raise ComputedFieldError(field_name, "unary operator requires a number")
            return +operand if isinstance(node.op, ast.UAdd) else -operand
        if isinstance(node, ast.BinOp):
            left = evaluate(node.left)
            right = evaluate(node.right)
            operation = type(node.op)
            if operation is ast.Add and isinstance(left, str) and isinstance(right, str):
                return left + right
            if operation in {ast.Mult} and (
                (isinstance(left, str) and isinstance(right, int) and not isinstance(right, bool))
                or (isinstance(right, str) and isinstance(left, int) and not isinstance(left, bool))
            ):
                return left * right
            if not _is_number(left) or not _is_number(right):
                raise ComputedFieldError(field_name, "arithmetic requires numeric operands")
            try:
                return _BINARY_OPS[operation](left, right)
            except (ArithmeticError, ValueError) as exc:
                raise ComputedFieldError(field_name, f"expression evaluation failed: {exc}") from exc
        raise ComputedFieldError(field_name, "unsupported expression node")

    try:
        result = evaluate(tree)
    except ComputedFieldError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise ComputedFieldError(field_name, f"expression evaluation failed: {exc}") from exc
    if isinstance(result, float) and not math.isfinite(result):
        raise ComputedFieldError(field_name, "expression produced a non-finite number")
    return result


@dataclass(frozen=True, slots=True)
class FormSchema:
    """Immutable versioned form definition."""

    id: str
    title: str
    fields: tuple[FormField, ...]
    version: int = 1
    unknown_field_policy: UnknownFieldPolicy | str = UnknownFieldPolicy.REJECT

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or len(self.id) > MAX_SCHEMA_ID_LENGTH or not _SCHEMA_ID_RE.fullmatch(self.id):
            raise FormSchemaError("schema id must be a lowercase slug", field="id")
        if not isinstance(self.title, str) or not self.title.strip() or len(self.title) > MAX_LABEL_LENGTH:
            raise FormSchemaError("schema title must be a non-empty string", field="title")
        object.__setattr__(self, "title", self.title.strip())
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise FormSchemaError("schema version must be a positive integer", field="version")
        object.__setattr__(self, "unknown_field_policy", _coerce_unknown_policy(self.unknown_field_policy))
        if isinstance(self.fields, (str, bytes, bytearray)) or not isinstance(self.fields, Iterable):
            raise FormSchemaError("fields must be an iterable of FormField")
        normalized_fields = tuple(self.fields)
        if not normalized_fields:
            raise FormSchemaError("schema must declare at least one field", field="fields")
        for item in normalized_fields:
            if not isinstance(item, FormField):
                raise FormSchemaError("fields must contain FormField instances", field="fields")
        names = [item.name for item in normalized_fields]
        if len(set(names)) != len(names):
            duplicate = next(name for name in names if names.count(name) > 1)
            raise FormSchemaError(f"duplicate field name {duplicate!r}", field=duplicate)
        object.__setattr__(self, "fields", normalized_fields)
        by_name = {item.name: item for item in normalized_fields}
        for item in normalized_fields:
            if item.visible_when is not None and item.visible_when.field not in by_name:
                raise FormSchemaError(
                    f"field {item.name!r} visibility references unknown field {item.visible_when.field!r}",
                    field=item.name,
                )
            if item.computed is not None:
                tree = _compile_expression(item.computed, field_name=item.name)
                names_used = expression_names(tree)
                missing = sorted(names_used - (set(by_name) - {item.name}))
                if missing:
                    raise FormSchemaError(
                        f"computed field {item.name!r} references unknown field {missing[0]!r}",
                        field=item.name,
                    )
                if item.name in names_used:
                    raise FormSchemaError("computed field cannot reference itself", field=item.name)
        self._validate_dependency_cycles()

    def _validate_dependency_cycles(self) -> None:
        dependencies: dict[str, set[str]] = {}
        for item in self.fields:
            refs: set[str] = set()
            if item.visible_when is not None:
                refs.add(item.visible_when.field)
            if item.computed is not None:
                tree = _compile_expression(item.computed, field_name=item.name)
                refs.update(expression_names(tree))
            dependencies[item.name] = refs
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(name: str) -> None:
            if name in visiting:
                raise FormSchemaError(f"cyclic field dependency involving {name!r}", field=name)
            if name in visited:
                return
            visiting.add(name)
            for dependency in dependencies[name]:
                visit(dependency)
            visiting.remove(name)
            visited.add(name)

        for name in dependencies:
            visit(name)

    @property
    def field_names(self) -> tuple[str, ...]:
        """Return field names in declaration order."""

        return tuple(item.name for item in self.fields)

    def get_field(self, name: str) -> FormField:
        """Return one field by name or raise :class:`FormSchemaError`."""

        for item in self.fields:
            if item.name == name:
                return item
        raise FormSchemaError(f"unknown field {name!r}", field=name)

    def is_visible(self, field_name: str, values: Mapping[str, Any]) -> bool:
        """Return whether ``field_name`` is visible for the supplied values."""

        return self.get_field(field_name).is_visible(values)

    def visibility(self, values: Mapping[str, Any]) -> dict[str, bool]:
        """Return a visibility map for every field in declaration order."""

        return {item.name: item.is_visible(values) for item in self.fields}

    def visible_fields(self, values: Mapping[str, Any]) -> tuple[FormField, ...]:
        """Return fields visible for the supplied values."""

        return tuple(item for item in self.fields if item.is_visible(values))

    def evaluate_computed(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy of values with computed fields evaluated in dependency order."""

        result = dict(values)
        computed = [item for item in self.fields if item.computed is not None]
        remaining = {item.name: item for item in computed}
        while remaining:
            progressed = False
            for name, item in tuple(remaining.items()):
                tree = _compile_expression(item.computed or "", field_name=name)
                refs = expression_names(tree)
                computed_refs = refs & remaining.keys()
                if computed_refs:
                    continue
                result[name] = _evaluate_expression(tree, result, field_name=name)
                del remaining[name]
                progressed = True
            if not progressed:
                raise FormSchemaError("cyclic computed field dependency", field="fields")
        return result

    def to_dict(self) -> dict[str, Any]:
        """Serialize the schema to JSON-compatible primitives."""

        return {
            "id": self.id,
            "title": self.title,
            "version": self.version,
            "fields": [item.to_dict() for item in self.fields],
            "unknown_field_policy": self.unknown_field_policy.value,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FormSchema:
        """Build a schema from :meth:`to_dict` output."""

        if not isinstance(raw, Mapping):
            raise FormSchemaError("schema definition must be an object")
        raw_fields = raw.get("fields")
        if isinstance(raw_fields, (str, bytes, bytearray)) or not isinstance(raw_fields, Iterable):
            raise FormSchemaError("schema fields must be a list", field="fields")
        fields = tuple(FormField.from_dict(item) for item in raw_fields)
        return cls(
            id=raw.get("id"),  # type: ignore[arg-type]
            title=raw.get("title"),  # type: ignore[arg-type]
            fields=fields,
            version=raw.get("version", 1),
            unknown_field_policy=raw.get("unknown_field_policy", UnknownFieldPolicy.REJECT),
        )


__all__ = [
    "MAX_FIELD_NAME_LENGTH",
    "MAX_RATING",
    "MIN_RATING",
    "FieldType",
    "FormField",
    "FormSchema",
    "UnknownFieldPolicy",
    "VisibilityRule",
    "expression_names",
]

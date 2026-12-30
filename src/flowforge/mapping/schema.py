"""A bounded JSON-Schema-lite validator with schema self-validation.

The validator supports the commonly used structural and value constraints,
local ``#/definitions/...`` references, combinators, coercion, and default
injection. Regex patterns are restricted to a conservative, backtracking-safe
subset and always run with explicit pattern and input length caps.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import urlparse

from .errors import (
    SchemaDefinitionError,
    SchemaKeywordWarning,
    SchemaValidationLimitError,
)

DEFAULT_MAX_SCHEMA_DEPTH = 64
DEFAULT_MAX_SCHEMA_NODES = 10_000
DEFAULT_MAX_VALUE_DEPTH = 64
DEFAULT_MAX_VALUE_NODES = 100_000
DEFAULT_MAX_ISSUES = 1_000
DEFAULT_MAX_STRING_LENGTH = 1_000_000
DEFAULT_MAX_PATTERN_LENGTH = 256
DEFAULT_MAX_REGEX_INPUT_LENGTH = 10_000
DEFAULT_MAX_REGEX_STEPS = 5_000_000
DEFAULT_MAX_REF_HOPS = 32

_TYPE_NAMES = frozenset(
    {"string", "number", "integer", "boolean", "object", "array", "null"}
)
_FORMAT_NAMES = frozenset({"email", "uri", "date", "date-time", "uuid", "ipv4"})
_ANNOTATION_KEYWORDS = frozenset({"title", "description", "$schema", "default"})
_SUPPORTED_KEYWORDS = frozenset(
    {
        "type",
        "required",
        "properties",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minItems",
        "maxItems",
        "uniqueItems",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "$ref",
        "definitions",
    }
)
_ALL_SCHEMA_KEYWORDS = _SUPPORTED_KEYWORDS | _ANNOTATION_KEYWORDS
_PLAIN_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DATETIME_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})$"
)
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_INTEGER_STRING_PATTERN = re.compile(r"^[+-]?[0-9]+$")
_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off"})
_QUANTIFIER_BRACE_PATTERN = re.compile(r"\{[0-9]+(?:,[0-9]*)?\}")
_BACKREFERENCE_PATTERN = re.compile(r"\\(?:[1-9]|g<|k<)|\(\?P=")
_UNSAFE_GROUP_PATTERN = re.compile(r"\(\?(?:=|!|<=|<!)")


@dataclass(frozen=True, slots=True)
class ValidationLimits:
    """Security limits applied during schema checking and value validation."""

    max_schema_depth: int = DEFAULT_MAX_SCHEMA_DEPTH
    max_schema_nodes: int = DEFAULT_MAX_SCHEMA_NODES
    max_value_depth: int = DEFAULT_MAX_VALUE_DEPTH
    max_value_nodes: int = DEFAULT_MAX_VALUE_NODES
    max_issues: int = DEFAULT_MAX_ISSUES
    max_string_length: int = DEFAULT_MAX_STRING_LENGTH
    max_pattern_length: int = DEFAULT_MAX_PATTERN_LENGTH
    max_regex_input_length: int = DEFAULT_MAX_REGEX_INPUT_LENGTH
    max_regex_steps: int = DEFAULT_MAX_REGEX_STEPS
    max_ref_hops: int = DEFAULT_MAX_REF_HOPS

    def __post_init__(self) -> None:
        for name in (
            "max_schema_depth",
            "max_schema_nodes",
            "max_value_depth",
            "max_value_nodes",
            "max_issues",
            "max_string_length",
            "max_pattern_length",
            "max_regex_input_length",
            "max_regex_steps",
            "max_ref_hops",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class SchemaOptions:
    """Behavioral options for schema validation."""

    unknown_keywords: Literal["warn", "ignore", "error"] = "warn"
    inject_defaults: bool = False
    coerce: bool = False
    limits: ValidationLimits = field(default_factory=ValidationLimits)

    def __post_init__(self) -> None:
        if self.unknown_keywords not in ("warn", "ignore", "error"):
            raise ValueError("unknown_keywords must be 'warn', 'ignore', or 'error'")


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One schema validation failure at a concrete instance path."""

    path: str
    code: str
    message: str
    keyword: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "path": self.path,
            "code": self.code,
            "message": self.message,
            "keyword": self.keyword,
        }


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """An immutable validation result with convenience accessors."""

    issues: tuple[ValidationIssue, ...] = ()

    @property
    def valid(self) -> bool:
        """Return whether no issues were found."""

        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "valid": self.valid,
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _path_key(path: str, key: str) -> str:
    if _PLAIN_KEY_PATTERN.fullmatch(key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _path_index(path: str, index: int) -> str:
    return f"{path}[{index}]"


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
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    try:
        return bool(left == right)
    except Exception:
        return False


def _canonical_json(value: Any) -> Any:
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, (int, float)):
        try:
            number = Decimal(str(value)).normalize()
            if number == 0:
                number = Decimal(0)
            return ("number", number)
        except InvalidOperation:
            return ("number", repr(value))
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, (list, tuple)):
        return ("array", tuple(_canonical_json(item) for item in value))
    if isinstance(value, Mapping):
        return (
            "object",
            tuple(
                sorted(
                    (str(key), _canonical_json(child))
                    for key, child in value.items()
                )
            ),
        )
    return (type(value).__name__, repr(value))


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value) and value.is_integer()
    if expected == "number":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value)
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, (list, tuple))
    return False


def _type_list(schema_type: Any) -> tuple[str, ...]:
    if isinstance(schema_type, str):
        return (schema_type,)
    return tuple(schema_type)


def _coerce_value(value: Any, allowed_types: tuple[str, ...]) -> Any:
    for expected in allowed_types:
        if expected == "integer":
            if isinstance(value, bool):
                continue
            if isinstance(value, float) and math.isfinite(value) and value.is_integer():
                return int(value)
            if isinstance(value, str) and _INTEGER_STRING_PATTERN.fullmatch(value.strip()):
                try:
                    return int(value.strip(), 10)
                except ValueError:
                    pass
        elif expected == "number":
            if isinstance(value, bool):
                continue
            if isinstance(value, str):
                try:
                    number = float(value.strip())
                except ValueError:
                    continue
                if math.isfinite(number):
                    return number
        elif expected == "boolean":
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in _TRUE_STRINGS:
                    return True
                if normalized in _FALSE_STRINGS:
                    return False
        elif expected == "string":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)
        elif expected == "null":
            if isinstance(value, str) and value.strip().lower() == "null":
                return None
    return value


def _is_safe_regex_pattern(pattern: str) -> bool:
    if _BACKREFERENCE_PATTERN.search(pattern) is not None:
        return False
    if _UNSAFE_GROUP_PATTERN.search(pattern) is not None:
        return False
    group_stack: list[list[bool]] = [[False, False]]
    last_group_had_quantifier = False
    quantifier_count = 0
    index = 0
    length = len(pattern)
    in_class = False
    while index < length:
        character = pattern[index]
        if character == "\\":
            index += 2
            last_group_had_quantifier = False
            continue
        if in_class:
            if character == "]":
                in_class = False
            index += 1
            last_group_had_quantifier = False
            continue
        if character == "[":
            in_class = True
            index += 1
            last_group_had_quantifier = False
            continue
        if character == "(":
            group_stack.append([False, False])
            index += 1
            if index < length and pattern[index] == "?":
                if pattern.startswith("?:", index):
                    index += 2
                elif pattern.startswith("?P<", index):
                    closing = pattern.find(">", index + 3)
                    if closing < 0:
                        return False
                    index = closing + 1
                elif pattern.startswith("?P=", index):
                    return False
                else:
                    return False
            last_group_had_quantifier = False
            continue
        if character == ")":
            if len(group_stack) == 1:
                return False
            closed_had_quantifier, closed_had_alternation = group_stack.pop()
            group_stack[-1][0] = group_stack[-1][0] or closed_had_quantifier
            group_stack[-1][1] = group_stack[-1][1] or closed_had_alternation
            last_group_had_quantifier = closed_had_quantifier
            index += 1
            continue
        if character == "|":
            group_stack[-1][1] = True
            last_group_had_quantifier = False
            index += 1
            continue
        is_quantifier = character in "*+?"
        quantifier_length = 1
        if character == "{":
            match = _QUANTIFIER_BRACE_PATTERN.match(pattern, index)
            if match is not None:
                is_quantifier = True
                quantifier_length = match.end() - index
        if is_quantifier:
            if last_group_had_quantifier:
                return False
            if group_stack[-1][1]:
                return False
            quantifier_count += 1
            if quantifier_count > 16:
                return False
            group_stack[-1][0] = True
            index += quantifier_length
            last_group_had_quantifier = False
            continue
        if character.isspace():
            index += 1
            continue
        last_group_had_quantifier = False
        index += 1
    return len(group_stack) == 1 and not in_class


def _compile_pattern(pattern: str, limits: ValidationLimits) -> re.Pattern[str]:
    if len(pattern) > limits.max_pattern_length:
        raise SchemaDefinitionError(
            f"pattern exceeds maximum length {limits.max_pattern_length}",
            details={
                "pattern_length": len(pattern),
                "max_pattern_length": limits.max_pattern_length,
            },
        )
    if not _is_safe_regex_pattern(pattern):
        raise SchemaDefinitionError(
            "pattern uses a construct that may cause unsafe backtracking",
            details={"pattern": pattern},
        )
    try:
        return re.compile(pattern)
    except re.error as error:
        raise SchemaDefinitionError(
            f"invalid regular expression: {error}",
            details={"pattern": pattern},
        ) from error


def _resolve_ref(schema: Any, reference: str) -> Any:
    if not isinstance(reference, str) or not reference.startswith("#/definitions/"):
        raise SchemaDefinitionError(
            "only local references of the form #/definitions/... are supported",
            details={"ref": reference},
        )
    tokens = reference[2:].split("/")
    if len(tokens) < 2 or any(token == "" for token in tokens):
        raise SchemaDefinitionError(
            "local reference must name a definition",
            details={"ref": reference},
        )
    current = schema
    for raw_token in tokens:
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, Mapping) or token not in current:
            raise SchemaDefinitionError(
                f"unresolved local schema reference {reference!r}",
                details={"ref": reference, "token": token},
            )
        current = current[token]
    if not isinstance(current, Mapping):
        raise SchemaDefinitionError(
            "local schema reference does not point to a schema object",
            details={"ref": reference},
        )
    return current


class _SchemaInspector:
    def __init__(self, schema: Any, options: SchemaOptions) -> None:
        self.schema = schema
        self.options = options
        self.nodes = 0
        self.visited: set[int] = set()

    def run(self) -> None:
        self._visit(self.schema, path="$", depth=0)

    def _visit(self, schema: Any, *, path: str, depth: int) -> None:
        if depth > self.options.limits.max_schema_depth:
            raise SchemaDefinitionError(
                f"schema exceeds maximum depth {self.options.limits.max_schema_depth}",
                details={"path": path, "max_schema_depth": self.options.limits.max_schema_depth},
            )
        self.nodes += 1
        if self.nodes > self.options.limits.max_schema_nodes:
            raise SchemaDefinitionError(
                f"schema exceeds node limit {self.options.limits.max_schema_nodes}",
                details={"path": path, "max_schema_nodes": self.options.limits.max_schema_nodes},
            )
        if not isinstance(schema, Mapping):
            raise SchemaDefinitionError(
                "schema must be an object",
                details={"path": path, "value_type": type(schema).__name__},
            )
        identity = id(schema)
        if identity in self.visited:
            return
        self.visited.add(identity)
        if any(not isinstance(key, str) for key in schema):
            raise SchemaDefinitionError("schema keys must be strings", details={"path": path})
        for keyword in schema:
            if keyword not in _ALL_SCHEMA_KEYWORDS:
                self._handle_unknown(keyword, path=path)
        self._validate_keyword_values(schema, path=path)
        if "$ref" in schema:
            target = _resolve_ref(self.schema, schema["$ref"])
            self._visit(target, path=f"{path}.$ref", depth=depth + 1)
        for child_key in ("properties", "definitions"):
            children = schema.get(child_key)
            if isinstance(children, Mapping):
                for key, child in children.items():
                    self._visit(child, path=_path_key(f"{path}.{child_key}", key), depth=depth + 1)
        for child_key in ("items", "not"):
            child = schema.get(child_key)
            if isinstance(child, Mapping):
                self._visit(child, path=f"{path}.{child_key}", depth=depth + 1)
        additional = schema.get("additionalProperties")
        if isinstance(additional, Mapping):
            self._visit(additional, path=f"{path}.additionalProperties", depth=depth + 1)
        for combinator in ("allOf", "anyOf", "oneOf"):
            branches = schema.get(combinator)
            if isinstance(branches, Sequence) and not isinstance(branches, (str, bytes, bytearray)):
                for index, branch in enumerate(branches):
                    self._visit(branch, path=_path_index(f"{path}.{combinator}", index), depth=depth + 1)

    def _handle_unknown(self, keyword: str, *, path: str) -> None:
        message = f"unknown schema keyword {keyword!r} at {path}"
        if self.options.unknown_keywords == "error":
            raise SchemaDefinitionError(
                message,
                details={"keyword": keyword, "path": path},
            )
        if self.options.unknown_keywords == "warn":
            warnings.warn(message, SchemaKeywordWarning, stacklevel=3)

    def _validate_keyword_values(self, schema: Mapping[str, Any], *, path: str) -> None:
        limits = self.options.limits
        if "type" in schema:
            raw_type = schema["type"]
            if isinstance(raw_type, str):
                types = (raw_type,)
            elif (
                isinstance(raw_type, Sequence)
                and not isinstance(raw_type, (str, bytes, bytearray))
                and raw_type
            ):
                types = tuple(raw_type)
            else:
                raise SchemaDefinitionError(
                    "type must be a type name or non-empty list of type names",
                    details={"path": path},
                )
            if any(not isinstance(item, str) or item not in _TYPE_NAMES for item in types):
                raise SchemaDefinitionError(
                    "schema contains an unsupported type name",
                    details={"path": path, "type": repr(raw_type)},
                )
            if len(set(types)) != len(types):
                raise SchemaDefinitionError(
                    "type union contains duplicate names",
                    details={"path": path, "type": list(types)},
                )
        if "required" in schema:
            required = schema["required"]
            if (
                not isinstance(required, Sequence)
                or isinstance(required, (str, bytes, bytearray))
                or any(not isinstance(item, str) for item in required)
            ):
                raise SchemaDefinitionError(
                    "required must be a list of strings",
                    details={"path": path},
                )
            if len(set(required)) != len(required):
                raise SchemaDefinitionError(
                    "required contains duplicate property names",
                    details={"path": path},
                )
        for key in ("properties", "definitions"):
            if key in schema:
                value = schema[key]
                if not isinstance(value, Mapping) or any(not isinstance(item, str) for item in value):
                    raise SchemaDefinitionError(
                        f"{key} must be an object mapping names to schemas",
                        details={"path": path},
                    )
        if "additionalProperties" in schema:
            additional = schema["additionalProperties"]
            if not isinstance(additional, (bool, Mapping)):
                raise SchemaDefinitionError(
                    "additionalProperties must be a boolean or schema object",
                    details={"path": path},
                )
        if "items" in schema and not isinstance(schema["items"], Mapping):
            raise SchemaDefinitionError(
                "items must be a schema object",
                details={"path": path},
            )
        if "enum" in schema:
            enum = schema["enum"]
            if (
                not isinstance(enum, Sequence)
                or isinstance(enum, (str, bytes, bytearray))
                or not enum
            ):
                raise SchemaDefinitionError(
                    "enum must be a non-empty list",
                    details={"path": path},
                )
        for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if key in schema:
                value = schema[key]
                if key in ("exclusiveMinimum", "exclusiveMaximum") and isinstance(value, bool):
                    if value and key[9:].lower() not in schema:
                        base_key = key[9:].lower()
                        raise SchemaDefinitionError(
                            f"{key}: true requires {base_key}",
                            details={"path": path},
                        )
                    continue
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise SchemaDefinitionError(
                        f"{key} must be a finite number",
                        details={"path": path},
                    )
        for key in ("minLength", "maxLength", "minItems", "maxItems"):
            if key in schema:
                value = schema[key]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise SchemaDefinitionError(
                        f"{key} must be a non-negative integer",
                        details={"path": path},
                    )
        if "minLength" in schema and "maxLength" in schema and schema["minLength"] > schema["maxLength"]:
            raise SchemaDefinitionError(
                "minLength cannot exceed maxLength",
                details={"path": path},
            )
        if "minItems" in schema and "maxItems" in schema and schema["minItems"] > schema["maxItems"]:
            raise SchemaDefinitionError(
                "minItems cannot exceed maxItems",
                details={"path": path},
            )
        if "pattern" in schema:
            pattern = schema["pattern"]
            if not isinstance(pattern, str):
                raise SchemaDefinitionError(
                    "pattern must be a string",
                    details={"path": path},
                )
            _compile_pattern(pattern, limits)
        if "format" in schema:
            schema_format = schema["format"]
            if not isinstance(schema_format, str):
                raise SchemaDefinitionError(
                    "format must be a string",
                    details={"path": path},
                )
        if "uniqueItems" in schema and not isinstance(schema["uniqueItems"], bool):
            raise SchemaDefinitionError(
                "uniqueItems must be a boolean",
                details={"path": path},
            )
        for combinator in ("allOf", "anyOf", "oneOf"):
            if combinator in schema:
                branches = schema[combinator]
                if (
                    not isinstance(branches, Sequence)
                    or isinstance(branches, (str, bytes, bytearray))
                    or not branches
                ):
                    raise SchemaDefinitionError(
                        f"{combinator} must be a non-empty list of schemas",
                        details={"path": path},
                    )
        if "not" in schema and not isinstance(schema["not"], Mapping):
            raise SchemaDefinitionError(
                "not must be a schema object",
                details={"path": path},
            )
        if "$ref" in schema:
            reference = schema["$ref"]
            if not isinstance(reference, str):
                raise SchemaDefinitionError(
                    "$ref must be a string",
                    details={"path": path},
                )
            _resolve_ref(self.schema, reference)


class _Validator:
    def __init__(self, root_schema: Mapping[str, Any], options: SchemaOptions) -> None:
        self.root_schema = root_schema
        self.options = options
        self.limits = options.limits
        self.issues: list[ValidationIssue] = []
        self.schema_visits = 0
        self.value_visits = 0
        self.regex_work = 0
        self.pattern_cache: dict[str, re.Pattern[str]] = {}

    def run(self, value: Any) -> list[ValidationIssue]:
        self._validate(self.root_schema, value, path="$", depth=0, ref_hops=0)
        return list(self.issues)

    def _issue(
        self,
        target: list[ValidationIssue],
        path: str,
        code: str,
        message: str,
        *,
        keyword: str | None = None,
    ) -> None:
        if len(target) >= self.limits.max_issues:
            raise SchemaValidationLimitError(
                f"schema validation exceeds issue limit {self.limits.max_issues}",
                details={"max_issues": self.limits.max_issues, "path": path},
            )
        target.append(ValidationIssue(path, code, message, keyword))

    def _enter_value(self, value: Any, *, depth: int, path: str) -> None:
        if depth > self.limits.max_value_depth:
            raise SchemaValidationLimitError(
                f"value exceeds maximum depth {self.limits.max_value_depth}",
                details={"path": path, "max_value_depth": self.limits.max_value_depth},
            )
        self.value_visits += 1
        if self.value_visits > self.limits.max_value_nodes:
            raise SchemaValidationLimitError(
                f"value exceeds node limit {self.limits.max_value_nodes}",
                details={"path": path, "max_value_nodes": self.limits.max_value_nodes},
            )
        if isinstance(value, str) and len(value) > self.limits.max_string_length:
            raise SchemaValidationLimitError(
                f"value exceeds string length limit {self.limits.max_string_length}",
                details={"path": path, "max_string_length": self.limits.max_string_length},
            )

    def _validate(
        self,
        schema: Mapping[str, Any],
        value: Any,
        *,
        path: str,
        depth: int,
        ref_hops: int,
        target_issues: list[ValidationIssue] | None = None,
    ) -> Any:
        issues = self.issues if target_issues is None else target_issues
        self.schema_visits += 1
        if self.schema_visits > self.limits.max_schema_nodes:
            raise SchemaValidationLimitError(
                f"schema validation exceeds schema node limit {self.limits.max_schema_nodes}",
                details={"path": path, "max_schema_nodes": self.limits.max_schema_nodes},
            )
        self._enter_value(value, depth=depth, path=path)
        if "$ref" in schema:
            if ref_hops >= self.limits.max_ref_hops:
                raise SchemaValidationLimitError(
                    f"schema reference depth exceeds {self.limits.max_ref_hops}",
                    details={"path": path, "max_ref_hops": self.limits.max_ref_hops},
                )
            referenced = _resolve_ref(self.root_schema, schema["$ref"])
            value = self._validate(
                referenced,
                value,
                path=path,
                depth=depth,
                ref_hops=ref_hops + 1,
                target_issues=issues,
            )
        if "type" in schema:
            allowed = _type_list(schema["type"])
            if not any(_matches_type(value, item) for item in allowed):
                if self.options.coerce:
                    coerced = _coerce_value(value, allowed)
                    if any(_matches_type(coerced, item) for item in allowed):
                        value = coerced
                    else:
                        self._issue(
                            issues,
                            path,
                            "type",
                            f"expected type {' or '.join(allowed)}, got {type(value).__name__}",
                            keyword="type",
                        )
                        return value
                else:
                    self._issue(
                        issues,
                        path,
                        "type",
                        f"expected type {' or '.join(allowed)}, got {type(value).__name__}",
                        keyword="type",
                    )
                    return value
        if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
            self._issue(
                issues,
                path,
                "enum",
                f"value {value!r} is not one of the allowed enum values",
                keyword="enum",
            )
        if "const" in schema and not _json_equal(value, schema["const"]):
            self._issue(
                issues,
                path,
                "const",
                f"value {value!r} does not equal the required constant",
                keyword="const",
            )
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._validate_number(schema, value, path, issues)
        if isinstance(value, str):
            self._validate_string(schema, value, path, issues)
        if isinstance(value, Mapping):
            value = self._validate_object(schema, value, path, depth, ref_hops, issues)
        if isinstance(value, (list, tuple)):
            value = self._validate_array(schema, value, path, depth, ref_hops, issues)
        value = self._validate_combinators(schema, value, path, depth, ref_hops, issues)
        return value

    def _validate_number(
        self,
        schema: Mapping[str, Any],
        value: int | float,
        path: str,
        issues: list[ValidationIssue],
    ) -> None:
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        exclusive_min = schema.get("exclusiveMinimum")
        exclusive_max = schema.get("exclusiveMaximum")
        minimum_is_exclusive = isinstance(exclusive_min, bool) and exclusive_min
        maximum_is_exclusive = isinstance(exclusive_max, bool) and exclusive_max
        if isinstance(exclusive_min, bool):
            if exclusive_min and minimum is not None and not value > minimum:
                self._issue(
                    issues,
                    path,
                    "exclusiveMinimum",
                    f"value {value!r} must be greater than {minimum!r}",
                    keyword="exclusiveMinimum",
                )
        elif exclusive_min is not None and not value > exclusive_min:
            self._issue(
                issues,
                path,
                "exclusiveMinimum",
                f"value {value!r} must be greater than {exclusive_min!r}",
                keyword="exclusiveMinimum",
            )
        if isinstance(exclusive_max, bool):
            if exclusive_max and maximum is not None and not value < maximum:
                self._issue(
                    issues,
                    path,
                    "exclusiveMaximum",
                    f"value {value!r} must be less than {maximum!r}",
                    keyword="exclusiveMaximum",
                )
        elif exclusive_max is not None and not value < exclusive_max:
            self._issue(
                issues,
                path,
                "exclusiveMaximum",
                f"value {value!r} must be less than {exclusive_max!r}",
                keyword="exclusiveMaximum",
            )
        if minimum is not None and not minimum_is_exclusive and not value >= minimum:
            self._issue(
                issues,
                path,
                "minimum",
                f"value {value!r} is less than minimum {minimum!r}",
                keyword="minimum",
            )
        if maximum is not None and not maximum_is_exclusive and not value <= maximum:
            self._issue(
                issues,
                path,
                "maximum",
                f"value {value!r} exceeds maximum {maximum!r}",
                keyword="maximum",
            )

    def _validate_string(
        self,
        schema: Mapping[str, Any],
        value: str,
        path: str,
        issues: list[ValidationIssue],
    ) -> None:
        if "minLength" in schema and len(value) < schema["minLength"]:
            self._issue(
                issues,
                path,
                "minLength",
                f"string length {len(value)} is below minimum {schema['minLength']}",
                keyword="minLength",
            )
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            self._issue(
                issues,
                path,
                "maxLength",
                f"string length {len(value)} exceeds maximum {schema['maxLength']}",
                keyword="maxLength",
            )
        if "pattern" in schema:
            pattern = schema["pattern"]
            if len(value) > self.limits.max_regex_input_length:
                self._issue(
                    issues,
                    path,
                    "pattern",
                    f"string exceeds regex safety input limit {self.limits.max_regex_input_length}",
                    keyword="pattern",
                )
            else:
                work = max(1, len(pattern)) * max(1, len(value))
                if self.regex_work + work > self.limits.max_regex_steps:
                    self._issue(
                        issues,
                        path,
                        "pattern",
                        "regex work budget exceeded",
                        keyword="pattern",
                    )
                else:
                    self.regex_work += work
                    compiled = self.pattern_cache.get(pattern)
                    if compiled is None:
                        compiled = _compile_pattern(pattern, self.limits)
                        self.pattern_cache[pattern] = compiled
                    if compiled.search(value) is None:
                        self._issue(
                            issues,
                            path,
                            "pattern",
                            f"string does not match pattern {pattern!r}",
                            keyword="pattern",
                        )
        if "format" in schema and schema["format"] in _FORMAT_NAMES:
            if not self._check_format(schema["format"], value):
                self._issue(
                    issues,
                    path,
                    "format",
                    f"string is not a valid {schema['format']}",
                    keyword="format",
                )

    def _check_format(self, schema_format: str, value: str) -> bool:
        if schema_format == "email":
            return len(value) <= 254 and _EMAIL_PATTERN.fullmatch(value) is not None
        if schema_format == "uri":
            if not value or any(character.isspace() or ord(character) < 0x20 for character in value):
                return False
            try:
                parsed = urlparse(value)
            except ValueError:
                return False
            return bool(parsed.scheme) and bool(parsed.netloc or parsed.path)
        if schema_format == "date":
            if _DATE_PATTERN.fullmatch(value) is None:
                return False
            try:
                date.fromisoformat(value)
            except ValueError:
                return False
            return True
        if schema_format == "date-time":
            if _DATETIME_PATTERN.fullmatch(value) is None:
                return False
            normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            try:
                parsed_datetime = datetime.fromisoformat(normalized)
            except ValueError:
                return False
            return parsed_datetime.tzinfo is not None
        if schema_format == "uuid":
            return _UUID_PATTERN.fullmatch(value) is not None
        if schema_format == "ipv4":
            try:
                ipaddress.IPv4Address(value)
            except ValueError:
                return False
            return True
        return True

    def _validate_object(
        self,
        schema: Mapping[str, Any],
        value: Mapping[str, Any],
        path: str,
        depth: int,
        ref_hops: int,
        issues: list[ValidationIssue],
    ) -> Any:
        properties = schema.get("properties")
        property_map: Mapping[str, Any] = properties if isinstance(properties, Mapping) else {}
        if self.options.inject_defaults and isinstance(value, dict):
            for name, property_schema in property_map.items():
                if (
                    name not in value
                    and isinstance(property_schema, Mapping)
                    and "default" in property_schema
                ):
                    value[name] = copy.deepcopy(property_schema["default"])
        required = schema.get("required", ())
        for name in required:
            if name not in value:
                self._issue(
                    issues,
                    path,
                    "required",
                    f"missing required property {name!r}",
                    keyword="required",
                )
        for name, property_schema in property_map.items():
            child_path = _path_key(path, name)
            if name in value:
                child_value = self._validate(
                    property_schema,
                    value[name],
                    path=child_path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                    target_issues=issues,
                )
                if isinstance(value, dict) and child_value is not value[name]:
                    value[name] = child_value
        additional = schema.get("additionalProperties", True)
        for name, child_value in value.items():
            if name in property_map:
                continue
            child_path = _path_key(path, name)
            if additional is False:
                self._issue(
                    issues,
                    child_path,
                    "additionalProperties",
                    f"additional property {name!r} is not allowed",
                    keyword="additionalProperties",
                )
            elif isinstance(additional, Mapping):
                coerced = self._validate(
                    additional,
                    child_value,
                    path=child_path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                    target_issues=issues,
                )
                if isinstance(value, dict) and coerced is not child_value:
                    value[name] = coerced
        return value

    def _validate_array(
        self,
        schema: Mapping[str, Any],
        value: Sequence[Any],
        path: str,
        depth: int,
        ref_hops: int,
        issues: list[ValidationIssue],
    ) -> Any:
        if "minItems" in schema and len(value) < schema["minItems"]:
            self._issue(
                issues,
                path,
                "minItems",
                f"array length {len(value)} is below minimum {schema['minItems']}",
                keyword="minItems",
            )
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            self._issue(
                issues,
                path,
                "maxItems",
                f"array length {len(value)} exceeds maximum {schema['maxItems']}",
                keyword="maxItems",
            )
        if schema.get("uniqueItems") is True:
            seen: dict[Any, int] = {}
            for index, item in enumerate(value):
                key = _canonical_json(item)
                if key in seen:
                    self._issue(
                        issues,
                        path,
                        "uniqueItems",
                        f"array items at indexes {seen[key]} and {index} are duplicates",
                        keyword="uniqueItems",
                    )
                    break
                seen[key] = index
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            mutable = isinstance(value, list)
            for index, item in enumerate(value):
                child_path = _path_index(path, index)
                coerced = self._validate(
                    items_schema,
                    item,
                    path=child_path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                    target_issues=issues,
                )
                if mutable and coerced is not item:
                    value[index] = coerced
        return value

    def _validate_isolated(
        self,
        schema: Mapping[str, Any],
        value: Any,
        *,
        path: str,
        depth: int,
        ref_hops: int,
    ) -> tuple[Any, list[ValidationIssue]]:
        local_issues: list[ValidationIssue] = []
        candidate = copy.deepcopy(value)
        result = self._validate(
            schema,
            candidate,
            path=path,
            depth=depth,
            ref_hops=ref_hops,
            target_issues=local_issues,
        )
        return result, local_issues

    def _validate_combinators(
        self,
        schema: Mapping[str, Any],
        value: Any,
        path: str,
        depth: int,
        ref_hops: int,
        issues: list[ValidationIssue],
    ) -> Any:
        all_of = schema.get("allOf")
        if isinstance(all_of, Sequence):
            for branch in all_of:
                value = self._validate(
                    branch,
                    value,
                    path=path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                    target_issues=issues,
                )
        any_of = schema.get("anyOf")
        if isinstance(any_of, Sequence):
            matched = False
            for branch in any_of:
                candidate, branch_issues = self._validate_isolated(
                    branch,
                    value,
                    path=path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                )
                if not branch_issues:
                    value = candidate
                    matched = True
                    break
            if not matched:
                self._issue(
                    issues,
                    path,
                    "anyOf",
                    "value does not match any anyOf branch",
                    keyword="anyOf",
                )
        one_of = schema.get("oneOf")
        if isinstance(one_of, Sequence):
            matches: list[Any] = []
            for branch in one_of:
                candidate, branch_issues = self._validate_isolated(
                    branch,
                    value,
                    path=path,
                    depth=depth + 1,
                    ref_hops=ref_hops,
                )
                if not branch_issues:
                    matches.append(candidate)
            if len(matches) != 1:
                self._issue(
                    issues,
                    path,
                    "oneOf",
                    f"value matched {len(matches)} oneOf branches; expected exactly one",
                    keyword="oneOf",
                )
            else:
                value = matches[0]
        not_schema = schema.get("not")
        if isinstance(not_schema, Mapping):
            _, branch_issues = self._validate_isolated(
                not_schema,
                value,
                path=path,
                depth=depth + 1,
                ref_hops=ref_hops,
            )
            if not branch_issues:
                self._issue(
                    issues,
                    path,
                    "not",
                    "value matches the disallowed not schema",
                    keyword="not",
                )
        return value


class SchemaValidator:
    """Compile a JSON-Schema-lite schema and validate values against it."""

    def __init__(
        self,
        schema: Mapping[str, Any],
        *,
        unknown_keywords: Literal["warn", "ignore", "error"] = "warn",
        inject_defaults: bool = False,
        coerce: bool = False,
        limits: ValidationLimits | None = None,
    ) -> None:
        self.options = SchemaOptions(
            unknown_keywords=unknown_keywords,
            inject_defaults=inject_defaults,
            coerce=coerce,
            limits=limits or ValidationLimits(),
        )
        if not isinstance(schema, Mapping):
            raise SchemaDefinitionError("schema must be an object")
        _SchemaInspector(schema, self.options).run()
        self.schema: Mapping[str, Any] = copy.deepcopy(dict(schema))

    def validate(self, value: Any) -> list[ValidationIssue]:
        """Validate a value and return every collected issue."""

        return _Validator(self.schema, self.options).run(value)

    def is_valid(self, value: Any) -> bool:
        """Return whether a value satisfies the schema."""

        return not self.validate(value)


def validate_schema(
    schema: Mapping[str, Any],
    *,
    unknown_keywords: Literal["warn", "ignore", "error"] = "warn",
    limits: ValidationLimits | None = None,
) -> None:
    """Self-validate a schema, raising :class:`SchemaDefinitionError` on failure."""

    options = SchemaOptions(unknown_keywords=unknown_keywords, limits=limits or ValidationLimits())
    if not isinstance(schema, Mapping):
        raise SchemaDefinitionError("schema must be an object")
    _SchemaInspector(schema, options).run()


def validate(
    value: Any,
    schema: Mapping[str, Any],
    *,
    unknown_keywords: Literal["warn", "ignore", "error"] = "warn",
    inject_defaults: bool = False,
    coerce: bool = False,
    limits: ValidationLimits | None = None,
) -> list[ValidationIssue]:
    """Validate ``value`` against ``schema`` and collect all issues."""

    return SchemaValidator(
        schema,
        unknown_keywords=unknown_keywords,
        inject_defaults=inject_defaults,
        coerce=coerce,
        limits=limits,
    ).validate(value)


def is_valid(
    value: Any,
    schema: Mapping[str, Any],
    *,
    unknown_keywords: Literal["warn", "ignore", "error"] = "warn",
    inject_defaults: bool = False,
    coerce: bool = False,
    limits: ValidationLimits | None = None,
) -> bool:
    """Return whether ``value`` satisfies ``schema``."""

    return not validate(
        value,
        schema,
        unknown_keywords=unknown_keywords,
        inject_defaults=inject_defaults,
        coerce=coerce,
        limits=limits,
    )


__all__ = [
    "DEFAULT_MAX_ISSUES",
    "DEFAULT_MAX_PATTERN_LENGTH",
    "DEFAULT_MAX_REF_HOPS",
    "DEFAULT_MAX_REGEX_INPUT_LENGTH",
    "DEFAULT_MAX_REGEX_STEPS",
    "DEFAULT_MAX_SCHEMA_DEPTH",
    "DEFAULT_MAX_SCHEMA_NODES",
    "DEFAULT_MAX_STRING_LENGTH",
    "DEFAULT_MAX_VALUE_DEPTH",
    "DEFAULT_MAX_VALUE_NODES",
    "SchemaOptions",
    "SchemaValidator",
    "ValidationIssue",
    "ValidationLimits",
    "ValidationResult",
    "is_valid",
    "validate",
    "validate_schema",
]

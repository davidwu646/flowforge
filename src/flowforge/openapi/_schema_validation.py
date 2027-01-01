"""JSON Schema subset definition checking and value validation."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ._schema_common import (
    JSON_TYPES,
    _PLAIN_KEY,
    _canonical_json,
    _check_nonnegative_int,
    _check_number,
    _escape_pointer_token,
    _json_equal,
    _normalize_components,
    _resolve_ref,
    _valid_format,
)
from .errors import InvalidSchemaError
from .models import _copy_json


@dataclass(frozen=True, slots=True)
class SchemaViolation:
    """One schema validation failure at a concrete instance path."""

    path: str
    code: str
    message: str
    keyword: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "code": self.code,
            "message": self.message,
            "keyword": self.keyword,
        }

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


ValidationIssue = SchemaViolation
SchemaValidationIssue = SchemaViolation


def _check_schema_node(
    node: Any,
    *,
    path: str,
    root: Mapping[str, Any],
    registry: Mapping[str, Any],
    resolve_refs: bool,
    visited: set[int],
    depth: int,
) -> None:
    if isinstance(node, bool):
        return
    if not isinstance(node, Mapping):
        raise InvalidSchemaError("schema must be an object or boolean", path=path)
    if depth > 64:
        raise InvalidSchemaError("schema exceeds maximum depth 64", path=path)
    marker = id(node)
    if marker in visited:
        return
    visited.add(marker)
    for key in node:
        if not isinstance(key, str):
            raise InvalidSchemaError("schema keys must be strings", path=path)
    if "$ref" in node:
        reference = node["$ref"]
        if not isinstance(reference, str) or not reference.startswith("#"):
            raise InvalidSchemaError(
                f"unsupported schema reference {reference!r}", path=f"{path}/$ref"
            )
        if resolve_refs:
            target = _resolve_ref(reference, root, registry)
            _check_schema_node(
                target, path=f"{path}/$ref", root=root, registry=registry,
                resolve_refs=resolve_refs, visited=visited, depth=depth + 1,
            )
    if "type" in node:
        raw_type = node["type"]
        if isinstance(raw_type, str):
            types = [raw_type]
        elif isinstance(raw_type, (list, tuple)) and raw_type:
            types = list(raw_type)
        else:
            raise InvalidSchemaError("type must be a type name or array of type names", path=f"{path}/type")
        if any(not isinstance(item, str) or item not in JSON_TYPES for item in types):
            raise InvalidSchemaError(f"unsupported schema type in {types!r}", path=f"{path}/type")
        if len(set(types)) != len(types):
            raise InvalidSchemaError("type array must not contain duplicates", path=f"{path}/type")
    if "nullable" in node and not isinstance(node["nullable"], bool):
        raise InvalidSchemaError("nullable must be a boolean", path=f"{path}/nullable")
    if "enum" in node:
        raw_enum = node["enum"]
        if isinstance(raw_enum, (str, bytes, bytearray)) or not isinstance(raw_enum, Sequence) or not raw_enum:
            raise InvalidSchemaError("enum must be a non-empty array", path=f"{path}/enum")
        _copy_json(list(raw_enum), path=f"{path}/enum", error_type=InvalidSchemaError)
    if "required" in node:
        raw_required = node["required"]
        if isinstance(raw_required, (str, bytes, bytearray)) or not isinstance(raw_required, Sequence):
            raise InvalidSchemaError("required must be an array of strings", path=f"{path}/required")
        if any(not isinstance(item, str) for item in raw_required):
            raise InvalidSchemaError("required entries must be strings", path=f"{path}/required")
    for key in ("properties", "$defs", "definitions"):
        if key in node:
            children = node[key]
            if not isinstance(children, Mapping):
                raise InvalidSchemaError(f"{key} must be an object", path=f"{path}/{key}")
            for name, child in children.items():
                if not isinstance(name, str):
                    raise InvalidSchemaError(f"{key} keys must be strings", path=f"{path}/{key}")
                _check_schema_node(
                    child, path=f"{path}/{key}/{_escape_pointer_token(name)}",
                    root=root, registry=registry, resolve_refs=resolve_refs,
                    visited=visited, depth=depth + 1,
                )
    if "additionalProperties" in node:
        additional = node["additionalProperties"]
        if not isinstance(additional, bool):
            _check_schema_node(
                additional, path=f"{path}/additionalProperties", root=root,
                registry=registry, resolve_refs=resolve_refs,
                visited=visited, depth=depth + 1,
            )
    if "items" in node:
        items = node["items"]
        if isinstance(items, (list, tuple)):
            for index, item in enumerate(items):
                _check_schema_node(
                    item, path=f"{path}/items/{index}", root=root, registry=registry,
                    resolve_refs=resolve_refs, visited=visited, depth=depth + 1,
                )
        else:
            _check_schema_node(
                items, path=f"{path}/items", root=root, registry=registry,
                resolve_refs=resolve_refs, visited=visited, depth=depth + 1,
            )
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword in node:
            branches = node[keyword]
            if isinstance(branches, (str, bytes, bytearray)) or not isinstance(branches, Sequence) or not branches:
                raise InvalidSchemaError(f"{keyword} must be a non-empty array", path=f"{path}/{keyword}")
            for index, branch in enumerate(branches):
                _check_schema_node(
                    branch, path=f"{path}/{keyword}/{index}", root=root, registry=registry,
                    resolve_refs=resolve_refs, visited=visited, depth=depth + 1,
                )
    if "not" in node:
        _check_schema_node(
            node["not"], path=f"{path}/not", root=root, registry=registry,
            resolve_refs=resolve_refs, visited=visited, depth=depth + 1,
        )
    if "pattern" in node:
        pattern = node["pattern"]
        if not isinstance(pattern, str):
            raise InvalidSchemaError("pattern must be a string", path=f"{path}/pattern")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise InvalidSchemaError(f"invalid pattern: {exc}", path=f"{path}/pattern") from exc
    if "format" in node and not isinstance(node["format"], str):
        raise InvalidSchemaError("format must be a string", path=f"{path}/format")
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in node:
            value = node[key]
            if key.startswith("exclusive") and isinstance(value, bool):
                continue
            _check_number(value, name=key)
    for key in ("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"):
        if key in node:
            _check_nonnegative_int(node[key], name=key)
    if "uniqueItems" in node and not isinstance(node["uniqueItems"], bool):
        raise InvalidSchemaError("uniqueItems must be a boolean", path=f"{path}/uniqueItems")


def validate_schema_definition(
    schema: Mapping[str, Any] | bool,
    *,
    components: Mapping[str, Any] | None = None,
    resolve_refs: bool = True,
) -> None:
    """Validate the supported JSON Schema subset, raising InvalidSchemaError."""

    registry = _normalize_components(components)
    if not isinstance(schema, (Mapping, bool)):
        raise InvalidSchemaError("schema must be an object or boolean", path="$")
    root = schema if isinstance(schema, Mapping) else {}
    _check_schema_node(
        schema, path="$", root=root, registry=registry, resolve_refs=resolve_refs,
        visited=set(), depth=0,
    )


def _join_key(path: str, key: object) -> str:
    text = key if isinstance(key, str) else str(key)
    if _PLAIN_KEY.fullmatch(text):
        return f"{path}.{text}"
    return f"{path}[{json.dumps(text, ensure_ascii=False)}]"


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
        return isinstance(value, int) or (
            isinstance(value, float) and math.isfinite(value) and value.is_integer()
        )
    if expected == "number":
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "object":
        return isinstance(value, Mapping)
    return False


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return type(value).__name__


class _Validator:
    def __init__(self, schema: Mapping[str, Any] | bool, registry: Mapping[str, Any]) -> None:
        self.root_schema: Mapping[str, Any] = schema if isinstance(schema, Mapping) else {}
        self.schema = schema
        self.registry = registry

    def validate(self, instance: Any) -> list[SchemaViolation]:
        issues: list[SchemaViolation] = []
        self._validate(self.schema, instance, "$", issues, ref_hops=0, depth=0)
        return issues

    @staticmethod
    def _issue(
        issues: list[SchemaViolation], path: str, code: str, message: str,
        keyword: str | None = None,
    ) -> None:
        issues.append(SchemaViolation(path=path, code=code, message=message, keyword=keyword or code))

    def _validate(
        self,
        schema: Mapping[str, Any] | bool,
        value: Any,
        path: str,
        issues: list[SchemaViolation],
        *,
        ref_hops: int,
        depth: int,
    ) -> None:
        if depth > 128:
            raise InvalidSchemaError("instance exceeds maximum validation depth 128", path=path)
        if schema is True:
            return
        if schema is False:
            self._issue(issues, path, "false_schema", "value is disallowed by schema")
            return
        if not isinstance(schema, Mapping):
            raise InvalidSchemaError("schema must be an object or boolean", path=path)
        if "$ref" in schema:
            if ref_hops >= 64:
                raise InvalidSchemaError("schema reference depth exceeds 64", path=path)
            target = _resolve_ref(schema["$ref"], self.root_schema, self.registry)
            self._validate(target, value, path, issues, ref_hops=ref_hops + 1, depth=depth)
            siblings = {key: item for key, item in schema.items() if key != "$ref"}
            if siblings:
                self._validate(siblings, value, path, issues, ref_hops=ref_hops, depth=depth)
            return
        if value is None and schema.get("nullable") is True:
            return
        if "type" in schema:
            raw_type = schema["type"]
            allowed = [raw_type] if isinstance(raw_type, str) else list(raw_type)
            if not any(_matches_type(value, expected) for expected in allowed):
                self._issue(
                    issues, path, "type",
                    f"expected type {' or '.join(allowed)}, got {_type_name(value)}",
                    keyword="type",
                )
                return
        if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
            self._issue(
                issues, path, "enum",
                f"value {value!r} is not one of the allowed enum values", keyword="enum",
            )
        if "const" in schema and not _json_equal(value, schema["const"]):
            self._issue(
                issues, path, "const",
                f"value {value!r} does not equal the required constant", keyword="const",
            )
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._validate_number(schema, value, path, issues)
        elif isinstance(value, str):
            self._validate_string(schema, value, path, issues)
        if isinstance(value, Mapping):
            self._validate_object(schema, value, path, issues, ref_hops=ref_hops, depth=depth)
        elif isinstance(value, (list, tuple)):
            self._validate_array(schema, value, path, issues, ref_hops=ref_hops, depth=depth)
        self._validate_combinators(schema, value, path, issues, ref_hops=ref_hops, depth=depth)

    def _validate_number(
        self, schema: Mapping[str, Any], value: int | float, path: str,
        issues: list[SchemaViolation],
    ) -> None:
        if "minimum" in schema:
            exclusive = schema.get("exclusiveMinimum") is True
            minimum = schema["minimum"]
            if (value <= minimum) if exclusive else (value < minimum):
                code = "exclusiveMinimum" if exclusive else "minimum"
                self._issue(
                    issues, path, code,
                    f"value {value!r} must be {'greater than' if exclusive else 'at least'} {minimum!r}",
                    keyword=code,
                )
        if "exclusiveMinimum" in schema and not isinstance(schema["exclusiveMinimum"], bool):
            bound = schema["exclusiveMinimum"]
            if value <= bound:
                self._issue(
                    issues, path, "exclusiveMinimum",
                    f"value {value!r} must be greater than {bound!r}", keyword="exclusiveMinimum",
                )
        if "maximum" in schema:
            exclusive = schema.get("exclusiveMaximum") is True
            maximum = schema["maximum"]
            if (value >= maximum) if exclusive else (value > maximum):
                code = "exclusiveMaximum" if exclusive else "maximum"
                self._issue(
                    issues, path, code,
                    f"value {value!r} must be {'less than' if exclusive else 'at most'} {maximum!r}",
                    keyword=code,
                )
        if "exclusiveMaximum" in schema and not isinstance(schema["exclusiveMaximum"], bool):
            bound = schema["exclusiveMaximum"]
            if value >= bound:
                self._issue(
                    issues, path, "exclusiveMaximum",
                    f"value {value!r} must be less than {bound!r}", keyword="exclusiveMaximum",
                )

    def _validate_string(
        self, schema: Mapping[str, Any], value: str, path: str,
        issues: list[SchemaViolation],
    ) -> None:
        if "minLength" in schema and len(value) < schema["minLength"]:
            self._issue(
                issues, path, "minLength",
                f"string length {len(value)} is below minimum {schema['minLength']}",
                keyword="minLength",
            )
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            self._issue(
                issues, path, "maxLength",
                f"string length {len(value)} exceeds maximum {schema['maxLength']}",
                keyword="maxLength",
            )
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            self._issue(
                issues, path, "pattern",
                f"string does not match pattern {schema['pattern']!r}", keyword="pattern",
            )
        if "format" in schema and not _valid_format(value, schema["format"]):
            self._issue(
                issues, path, "format",
                f"string does not match format {schema['format']!r}", keyword="format",
            )

    def _validate_object(
        self, schema: Mapping[str, Any], value: Mapping[Any, Any], path: str,
        issues: list[SchemaViolation], *, ref_hops: int, depth: int,
    ) -> None:
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            self._issue(
                issues, path, "minProperties",
                f"object has {len(value)} properties, below minimum {schema['minProperties']}",
                keyword="minProperties",
            )
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            self._issue(
                issues, path, "maxProperties",
                f"object has {len(value)} properties, exceeds maximum {schema['maxProperties']}",
                keyword="maxProperties",
            )
        properties = schema.get("properties")
        property_map: Mapping[str, Any] = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required", ())
        if isinstance(required, Sequence) and not isinstance(required, (str, bytes, bytearray)):
            for name in required:
                if name not in value:
                    self._issue(
                        issues, path, "required", f"missing required property {name!r}",
                        keyword="required",
                    )
        for name, property_schema in property_map.items():
            if name in value:
                self._validate(
                    property_schema, value[name], _join_key(path, name), issues,
                    ref_hops=ref_hops, depth=depth + 1,
                )
        additional = schema.get("additionalProperties", True)
        for name, child in value.items():
            if name in property_map:
                continue
            child_path = _join_key(path, name)
            if additional is False:
                self._issue(
                    issues, child_path, "additionalProperties",
                    f"additional property {name!r} is not allowed",
                    keyword="additionalProperties",
                )
            elif isinstance(additional, Mapping):
                self._validate(
                    additional, child, child_path, issues,
                    ref_hops=ref_hops, depth=depth + 1,
                )

    def _validate_array(
        self, schema: Mapping[str, Any], value: Sequence[Any], path: str,
        issues: list[SchemaViolation], *, ref_hops: int, depth: int,
    ) -> None:
        if "minItems" in schema and len(value) < schema["minItems"]:
            self._issue(
                issues, path, "minItems",
                f"array length {len(value)} is below minimum {schema['minItems']}",
                keyword="minItems",
            )
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            self._issue(
                issues, path, "maxItems",
                f"array length {len(value)} exceeds maximum {schema['maxItems']}",
                keyword="maxItems",
            )
        if schema.get("uniqueItems") is True:
            seen: dict[Any, int] = {}
            for index, item in enumerate(value):
                key = _canonical_json(item)
                if key in seen:
                    self._issue(
                        issues, path, "uniqueItems",
                        f"array items at indexes {seen[key]} and {index} are duplicates",
                        keyword="uniqueItems",
                    )
                    break
                seen[key] = index
        items_schema = schema.get("items")
        if isinstance(items_schema, (Mapping, bool)):
            for index, item in enumerate(value):
                self._validate(
                    items_schema, item, f"{path}[{index}]", issues,
                    ref_hops=ref_hops, depth=depth + 1,
                )
        elif isinstance(items_schema, (list, tuple)):
            for index, item in enumerate(value):
                if index < len(items_schema):
                    self._validate(
                        items_schema[index], item, f"{path}[{index}]", issues,
                        ref_hops=ref_hops, depth=depth + 1,
                    )

    def _isolated(
        self, schema: Mapping[str, Any] | bool, value: Any, path: str,
        *, ref_hops: int, depth: int,
    ) -> list[SchemaViolation]:
        branch_issues: list[SchemaViolation] = []
        self._validate(
            schema, value, path, branch_issues,
            ref_hops=ref_hops, depth=depth + 1,
        )
        return branch_issues

    def _validate_combinators(
        self, schema: Mapping[str, Any], value: Any, path: str,
        issues: list[SchemaViolation], *, ref_hops: int, depth: int,
    ) -> None:
        all_of = schema.get("allOf")
        if isinstance(all_of, (list, tuple)):
            for branch in all_of:
                self._validate(
                    branch, value, path, issues, ref_hops=ref_hops, depth=depth + 1
                )
        any_of = schema.get("anyOf")
        if isinstance(any_of, (list, tuple)):
            matched = any(
                not self._isolated(branch, value, path, ref_hops=ref_hops, depth=depth)
                for branch in any_of
            )
            if not matched:
                self._issue(
                    issues, path, "anyOf", "value does not match any anyOf branch",
                    keyword="anyOf",
                )
        one_of = schema.get("oneOf")
        if isinstance(one_of, (list, tuple)):
            matches = sum(
                1
                for branch in one_of
                if not self._isolated(branch, value, path, ref_hops=ref_hops, depth=depth)
            )
            if matches != 1:
                self._issue(
                    issues, path, "oneOf",
                    f"value matched {matches} oneOf branches; expected exactly one",
                    keyword="oneOf",
                )
        if "not" in schema:
            branch_issues = self._isolated(
                schema["not"], value, path, ref_hops=ref_hops, depth=depth
            )
            if not branch_issues:
                self._issue(
                    issues, path, "not", "value matches the disallowed not schema",
                    keyword="not",
                )


def validate(
    instance: Any,
    schema: Mapping[str, Any] | bool,
    *,
    components: Mapping[str, Any] | None = None,
) -> list[SchemaViolation]:
    """Validate an instance and return every violation with its path."""

    registry = _normalize_components(components)
    validate_schema_definition(schema, components=registry, resolve_refs=True)
    return _Validator(schema, registry).validate(instance)


def is_valid(
    instance: Any,
    schema: Mapping[str, Any] | bool,
    *,
    components: Mapping[str, Any] | None = None,
) -> bool:
    """Return whether an instance satisfies a schema."""

    return not validate(instance, schema, components=components)


__all__ = [
    "SchemaValidationIssue",
    "SchemaViolation",
    "ValidationIssue",
    "is_valid",
    "validate",
    "validate_schema_definition",
]

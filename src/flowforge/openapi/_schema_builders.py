"""JSON Schema subset builder helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ._schema_common import (
    JSON_TYPES,
    _UNSET,
    _check_nonnegative_int,
    _check_number,
    _copy_schema,
    _escape_pointer_token,
    _json_equal,
    _normalize_components,
)
from .errors import InvalidSchemaError
from .models import _copy_json


def _apply_nullable(schema: dict[str, Any], nullable: bool) -> dict[str, Any]:
    if not nullable:
        return schema
    if "type" in schema:
        raw_type = schema["type"]
        if isinstance(raw_type, str):
            if raw_type == "null":
                return schema
            return {"type": [raw_type, "null"], **{k: v for k, v in schema.items() if k != "type"}}
        if isinstance(raw_type, (list, tuple)):
            types = list(raw_type)
            if "null" not in types:
                types.append("null")
            return {"type": types, **{k: v for k, v in schema.items() if k != "type"}}
    if "enum" in schema:
        values = list(schema["enum"])
        if not any(_json_equal(value, None) for value in values):
            values.append(None)
        return {**schema, "enum": values}
    if "anyOf" in schema and isinstance(schema["anyOf"], (list, tuple)):
        branches = list(schema["anyOf"])
        branches.append({"type": "null"})
        return {**schema, "anyOf": branches}
    return {"anyOf": [schema, {"type": "null"}]}


def string(
    format: str | None = None,
    min_length: int | None = None,
    max_length: int | None = None,
    pattern: str | None = None,
    enum: Sequence[Any] | None = None,
    description: str | None = None,
    title: str | None = None,
    default: Any = _UNSET,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema string."""

    result: dict[str, Any] = {"type": "string"}
    if format is not None:
        if not isinstance(format, str) or not format.strip():
            raise InvalidSchemaError("format must be a non-empty string", path="/format")
        result["format"] = format
    if min_length is not None:
        result["minLength"] = _check_nonnegative_int(min_length, name="minLength")
    if max_length is not None:
        result["maxLength"] = _check_nonnegative_int(max_length, name="maxLength")
    if "minLength" in result and "maxLength" in result and result["minLength"] > result["maxLength"]:
        raise InvalidSchemaError("minLength must not exceed maxLength", path="/minLength")
    if pattern is not None:
        if not isinstance(pattern, str):
            raise InvalidSchemaError("pattern must be a string", path="/pattern")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise InvalidSchemaError(f"invalid pattern: {exc}", path="/pattern") from exc
        result["pattern"] = pattern
    if enum is not None:
        if isinstance(enum, (str, bytes, bytearray)) or not isinstance(enum, Sequence):
            raise InvalidSchemaError("enum must be an array", path="/enum")
        if not enum:
            raise InvalidSchemaError("enum must not be empty", path="/enum")
        result["enum"] = _copy_json(list(enum), path="/enum", error_type=InvalidSchemaError)
    if description is not None:
        result["description"] = str(description)
    if title is not None:
        result["title"] = str(title)
    if default is not _UNSET:
        result["default"] = _copy_json(default, path="/default", error_type=InvalidSchemaError)
    return _apply_nullable(result, nullable)


def _numeric_schema(
    type_name: str,
    minimum: int | float | None,
    maximum: int | float | None,
    exclusive_minimum: int | float | None,
    exclusive_maximum: int | float | None,
    enum: Sequence[Any] | None,
    description: str | None,
    title: str | None,
    default: Any,
    nullable: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {"type": type_name}
    if minimum is not None:
        result["minimum"] = _check_number(minimum, name="minimum")
    if maximum is not None:
        result["maximum"] = _check_number(maximum, name="maximum")
    if exclusive_minimum is not None:
        result["exclusiveMinimum"] = _check_number(exclusive_minimum, name="exclusiveMinimum")
    if exclusive_maximum is not None:
        result["exclusiveMaximum"] = _check_number(exclusive_maximum, name="exclusiveMaximum")
    if "minimum" in result and "maximum" in result and result["minimum"] > result["maximum"]:
        raise InvalidSchemaError("minimum must not exceed maximum", path="/minimum")
    if enum is not None:
        if isinstance(enum, (str, bytes, bytearray)) or not isinstance(enum, Sequence):
            raise InvalidSchemaError("enum must be an array", path="/enum")
        if not enum:
            raise InvalidSchemaError("enum must not be empty", path="/enum")
        result["enum"] = _copy_json(list(enum), path="/enum", error_type=InvalidSchemaError)
    if description is not None:
        result["description"] = str(description)
    if title is not None:
        result["title"] = str(title)
    if default is not _UNSET:
        result["default"] = _copy_json(default, path="/default", error_type=InvalidSchemaError)
    return _apply_nullable(result, nullable)


def integer(
    minimum: int | float | None = None,
    maximum: int | float | None = None,
    *,
    exclusive_minimum: int | float | None = None,
    exclusive_maximum: int | float | None = None,
    enum: Sequence[Any] | None = None,
    description: str | None = None,
    title: str | None = None,
    default: Any = _UNSET,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema integer."""

    return _numeric_schema(
        "integer", minimum, maximum, exclusive_minimum, exclusive_maximum,
        enum, description, title, default, nullable,
    )


def number(
    minimum: int | float | None = None,
    maximum: int | float | None = None,
    *,
    exclusive_minimum: int | float | None = None,
    exclusive_maximum: int | float | None = None,
    enum: Sequence[Any] | None = None,
    description: str | None = None,
    title: str | None = None,
    default: Any = _UNSET,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema number."""

    return _numeric_schema(
        "number", minimum, maximum, exclusive_minimum, exclusive_maximum,
        enum, description, title, default, nullable,
    )


def boolean(
    description: str | None = None,
    title: str | None = None,
    default: Any = _UNSET,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema boolean."""

    result: dict[str, Any] = {"type": "boolean"}
    if description is not None:
        result["description"] = str(description)
    if title is not None:
        result["title"] = str(title)
    if default is not _UNSET:
        result["default"] = _copy_json(default, path="/default", error_type=InvalidSchemaError)
    return _apply_nullable(result, nullable)


def array(
    items: Mapping[str, Any] | bool | None = None,
    *,
    min_items: int | None = None,
    max_items: int | None = None,
    unique_items: bool | None = None,
    description: str | None = None,
    title: str | None = None,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema array."""

    result: dict[str, Any] = {"type": "array"}
    if items is not None:
        result["items"] = _copy_schema(items, path="/items")
    if min_items is not None:
        result["minItems"] = _check_nonnegative_int(min_items, name="minItems")
    if max_items is not None:
        result["maxItems"] = _check_nonnegative_int(max_items, name="maxItems")
    if "minItems" in result and "maxItems" in result and result["minItems"] > result["maxItems"]:
        raise InvalidSchemaError("minItems must not exceed maxItems", path="/minItems")
    if unique_items is not None:
        if not isinstance(unique_items, bool):
            raise InvalidSchemaError("unique_items must be a boolean", path="/uniqueItems")
        result["uniqueItems"] = unique_items
    if description is not None:
        result["description"] = str(description)
    if title is not None:
        result["title"] = str(title)
    return _apply_nullable(result, nullable)


def object_schema(
    properties: Mapping[str, Any] | None = None,
    *,
    required: Sequence[str] | None = None,
    additional_properties: bool | Mapping[str, Any] | None = None,
    min_properties: int | None = None,
    max_properties: int | None = None,
    description: str | None = None,
    title: str | None = None,
    nullable: bool = False,
) -> dict[str, Any]:
    """Build a JSON Schema object."""

    result: dict[str, Any] = {"type": "object"}
    if properties is not None:
        if not isinstance(properties, Mapping):
            raise InvalidSchemaError("properties must be an object", path="/properties")
        result["properties"] = {
            str(name): _copy_schema(schema, path=f"/properties/{name}")
            for name, schema in properties.items()
        }
    if required is not None:
        if isinstance(required, (str, bytes, bytearray)) or not isinstance(required, Sequence):
            raise InvalidSchemaError("required must be an array of strings", path="/required")
        names: list[str] = []
        for index, name in enumerate(required):
            if not isinstance(name, str):
                raise InvalidSchemaError(
                    "required entries must be strings", path=f"/required/{index}"
                )
            if name not in names:
                names.append(name)
        result["required"] = names
    if additional_properties is not None:
        if isinstance(additional_properties, bool):
            result["additionalProperties"] = additional_properties
        elif isinstance(additional_properties, Mapping):
            result["additionalProperties"] = _copy_schema(
                additional_properties, path="/additionalProperties"
            )
        else:
            raise InvalidSchemaError(
                "additional_properties must be a boolean or schema",
                path="/additionalProperties",
            )
    if min_properties is not None:
        result["minProperties"] = _check_nonnegative_int(min_properties, name="minProperties")
    if max_properties is not None:
        result["maxProperties"] = _check_nonnegative_int(max_properties, name="maxProperties")
    if description is not None:
        result["description"] = str(description)
    if title is not None:
        result["title"] = str(title)
    return _apply_nullable(result, nullable)


def enum(
    values: Any = None,
    *more: Any,
    type: str | None = None,
    nullable: bool = False,
    description: str | None = None,
) -> dict[str, Any]:
    """Build an enum schema from a sequence or variadic values."""

    if values is None:
        raw: list[Any] = []
    elif more:
        raw = [values, *more]
    elif isinstance(values, (list, tuple, set, frozenset)):
        raw = list(values)
    else:
        raw = [values]
    if not raw:
        raise InvalidSchemaError("enum must contain at least one value", path="/enum")
    copied = _copy_json(raw, path="/enum", error_type=InvalidSchemaError)
    result: dict[str, Any] = {}
    if type is not None:
        if type not in JSON_TYPES:
            raise InvalidSchemaError(f"unsupported enum type {type!r}", path="/type")
        result["type"] = type
    result["enum"] = copied
    if description is not None:
        result["description"] = str(description)
    return _apply_nullable(result, nullable)


def nullable(schema: Mapping[str, Any] | str | bool, is_nullable: bool = True) -> Any:
    """Return a schema that also accepts null using JSON Schema 2020-12 semantics."""

    if isinstance(schema, str):
        if schema not in JSON_TYPES:
            raise InvalidSchemaError(f"unsupported type {schema!r}", path="/type")
        copied: Any = {"type": schema}
    else:
        copied = _copy_schema(schema)
    if not is_nullable or isinstance(copied, bool):
        return copied
    return _apply_nullable(copied, True)


def _combinator(keyword: str, schemas: tuple[Any, ...], description: str | None) -> dict[str, Any]:
    if len(schemas) == 1 and isinstance(schemas[0], (list, tuple)):
        branches = list(schemas[0])
    else:
        branches = list(schemas)
    if not branches:
        raise InvalidSchemaError(f"{keyword} requires at least one schema", path=f"/{keyword}")
    result: dict[str, Any] = {
        keyword: [_copy_schema(branch, path=f"/{keyword}/{index}") for index, branch in enumerate(branches)]
    }
    if description is not None:
        result["description"] = str(description)
    return result


def any_of(*schemas: Any, description: str | None = None) -> dict[str, Any]:
    """Build an anyOf schema."""

    return _combinator("anyOf", schemas, description)


def one_of(*schemas: Any, description: str | None = None) -> dict[str, Any]:
    """Build a oneOf schema."""

    return _combinator("oneOf", schemas, description)


def all_of(*schemas: Any, description: str | None = None) -> dict[str, Any]:
    """Build an allOf schema."""

    return _combinator("allOf", schemas, description)


def ref(name: str, *, components: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Build a local ``$ref`` for a component schema or explicit pointer."""

    if not isinstance(name, str) or not name.strip():
        raise InvalidSchemaError("ref name must be a non-empty string", path="/$ref")
    if name == "#" or name.startswith("#/"):
        reference = name
    elif name.startswith("/"):
        reference = f"#{name}"
    else:
        reference = f"#/components/schemas/{_escape_pointer_token(name)}"
        if components is not None and name not in _normalize_components(components):
            raise InvalidSchemaError(
                f"unresolved schema reference {reference!r}", path="/$ref"
            )
    return {"$ref": reference}


def datetime_schema(description: str | None = None, *, nullable: bool = False) -> dict[str, Any]:
    return string(format="date-time", description=description, nullable=nullable)


def uuid_schema(description: str | None = None, *, nullable: bool = False) -> dict[str, Any]:
    return string(format="uuid", description=description, nullable=nullable)


def email_schema(description: str | None = None, *, nullable: bool = False) -> dict[str, Any]:
    return string(format="email", description=description, nullable=nullable)


def uri_schema(description: str | None = None, *, nullable: bool = False) -> dict[str, Any]:
    return string(format="uri", description=description, nullable=nullable)


__all__ = [
    "all_of",
    "any_of",
    "array",
    "boolean",
    "datetime_schema",
    "email_schema",
    "enum",
    "integer",
    "nullable",
    "number",
    "object_schema",
    "one_of",
    "ref",
    "string",
    "uri_schema",
    "uuid_schema",
]

"""JSON Schema subset builders and value validation for OpenAPI 3.1."""

from __future__ import annotations

from ._schema_builders import (
    all_of,
    any_of,
    array,
    boolean,
    datetime_schema,
    email_schema,
    enum,
    integer,
    nullable,
    number,
    object_schema,
    one_of,
    ref,
    string,
    uri_schema,
    uuid_schema,
)
from ._schema_common import JSON_TYPES
from ._schema_validation import (
    SchemaValidationIssue,
    SchemaViolation,
    ValidationIssue,
    is_valid,
    validate,
    validate_schema_definition,
)

object_ = object_schema
object = object_schema
date_time_schema = datetime_schema
date_time = datetime_schema
uuid = uuid_schema
email = email_schema
uri = uri_schema
check_schema = validate_schema_definition
validate_schema = validate_schema_definition


__all__ = [
    "JSON_TYPES",
    "SchemaValidationIssue",
    "SchemaViolation",
    "ValidationIssue",
    "all_of",
    "any_of",
    "array",
    "boolean",
    "check_schema",
    "date_time",
    "date_time_schema",
    "datetime_schema",
    "email",
    "email_schema",
    "enum",
    "integer",
    "is_valid",
    "nullable",
    "number",
    "object",
    "object_",
    "object_schema",
    "one_of",
    "ref",
    "string",
    "uri",
    "uri_schema",
    "uuid",
    "uuid_schema",
    "validate",
    "validate_schema",
    "validate_schema_definition",
]

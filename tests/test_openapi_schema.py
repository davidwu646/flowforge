"""Tests for the OpenAPI JSON Schema subset."""

from __future__ import annotations

import math
import unittest

from flowforge.openapi import (
    InvalidSchemaError,
    SchemaViolation,
    all_of,
    any_of,
    array,
    boolean,
    datetime_schema,
    email_schema,
    enum,
    integer,
    is_valid,
    nullable,
    number,
    object_schema,
    one_of,
    ref,
    string,
    uri_schema,
    uuid_schema,
    validate,
    validate_schema_definition,
)


def codes(issues: list[SchemaViolation]) -> list[str]:
    return [issue.code for issue in issues]


class SchemaBuilderTests(unittest.TestCase):
    def test_string_schema(self) -> None:
        self.assertEqual(string(), {"type": "string"})

    def test_string_constraints(self) -> None:
        schema = string(format="email", min_length=3, max_length=20, pattern="^a", description="d", title="t")
        self.assertEqual(schema["type"], "string")
        self.assertEqual(schema["format"], "email")
        self.assertEqual(schema["minLength"], 3)
        self.assertEqual(schema["maxLength"], 20)
        self.assertEqual(schema["pattern"], "^a")
        self.assertEqual(schema["description"], "d")
        self.assertEqual(schema["title"], "t")

    def test_integer_schema(self) -> None:
        schema = integer(1, 10, exclusive_minimum=0, exclusive_maximum=11)
        self.assertEqual(schema["type"], "integer")
        self.assertEqual(schema["minimum"], 1)
        self.assertEqual(schema["maximum"], 10)
        self.assertEqual(schema["exclusiveMinimum"], 0)
        self.assertEqual(schema["exclusiveMaximum"], 11)

    def test_number_schema(self) -> None:
        schema = number(0.5, 9.5)
        self.assertEqual(schema["type"], "number")
        self.assertEqual(schema["minimum"], 0.5)

    def test_boolean_schema(self) -> None:
        self.assertEqual(boolean(description="flag"), {"type": "boolean", "description": "flag"})

    def test_array_schema(self) -> None:
        schema = array(integer(), min_items=1, max_items=3, unique_items=True)
        self.assertEqual(schema["items"], {"type": "integer"})
        self.assertEqual(schema["minItems"], 1)
        self.assertEqual(schema["maxItems"], 3)
        self.assertTrue(schema["uniqueItems"])

    def test_object_schema(self) -> None:
        schema = object_schema(
            {"id": integer()}, required=["id"], additional_properties=False,
            min_properties=1, max_properties=5,
        )
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["required"], ["id"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["minProperties"], 1)
        self.assertEqual(schema["maxProperties"], 5)

    def test_enum_schema_sequence(self) -> None:
        self.assertEqual(enum(["red", "blue"]), {"enum": ["red", "blue"]})

    def test_enum_schema_variadic(self) -> None:
        self.assertEqual(enum("red", "blue", type="string"), {"type": "string", "enum": ["red", "blue"]})

    def test_nullable_type_conversion(self) -> None:
        self.assertEqual(nullable(string()), {"type": ["string", "null"]})

    def test_nullable_ref_wraps_any_of(self) -> None:
        schema = nullable(ref("User"))
        self.assertEqual(schema["anyOf"][1], {"type": "null"})

    def test_nullable_enum_appends_null(self) -> None:
        self.assertEqual(enum(["a", "b"], nullable=True)["enum"], ["a", "b", None])

    def test_any_of_schema(self) -> None:
        schema = any_of(string(), integer(), description="either")
        self.assertEqual(len(schema["anyOf"]), 2)
        self.assertEqual(schema["description"], "either")

    def test_one_of_schema_accepts_list(self) -> None:
        schema = one_of([string(), integer()])
        self.assertEqual(len(schema["oneOf"]), 2)

    def test_all_of_schema(self) -> None:
        schema = all_of(integer(), integer(0))
        self.assertEqual(len(schema["allOf"]), 2)

    def test_ref_component(self) -> None:
        self.assertEqual(ref("User"), {"$ref": "#/components/schemas/User"})

    def test_ref_explicit_pointer(self) -> None:
        self.assertEqual(ref("#/components/schemas/User"), {"$ref": "#/components/schemas/User"})

    def test_ref_with_components_checks_target(self) -> None:
        self.assertEqual(ref("User", components={"User": {"type": "object"}}), {"$ref": "#/components/schemas/User"})
        with self.assertRaises(InvalidSchemaError):
            ref("Missing", components={"User": {"type": "object"}})

    def test_format_helpers(self) -> None:
        self.assertEqual(datetime_schema()["format"], "date-time")
        self.assertEqual(uuid_schema()["format"], "uuid")
        self.assertEqual(email_schema()["format"], "email")
        self.assertEqual(uri_schema()["format"], "uri")

    def test_string_builder_rejects_bad_constraints(self) -> None:
        for kwargs in ({"min_length": -1}, {"min_length": 5, "max_length": 2}, {"pattern": "["}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(InvalidSchemaError):
                    string(**kwargs)

    def test_object_builder_rejects_bad_properties(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            object_schema({"id": "bad"})  # type: ignore[dict-item]


class SchemaTypeValidationTests(unittest.TestCase):
    def test_string_validation(self) -> None:
        self.assertEqual(validate("text", string()), [])
        self.assertEqual(codes(validate(1, string())), ["type"])

    def test_string_min_length(self) -> None:
        self.assertEqual(codes(validate("ab", string(min_length=3))), ["minLength"])

    def test_string_max_length(self) -> None:
        self.assertEqual(codes(validate("abcd", string(max_length=3))), ["maxLength"])

    def test_string_pattern(self) -> None:
        self.assertEqual(validate("abc123", string(pattern=r"\d+")), [])
        self.assertEqual(codes(validate("abc", string(pattern=r"\d+"))), ["pattern"])

    def test_integer_accepts_int_and_integral_float(self) -> None:
        self.assertEqual(validate(2, integer()), [])
        self.assertEqual(validate(2.0, integer()), [])

    def test_integer_rejects_bool(self) -> None:
        self.assertEqual(codes(validate(True, integer())), ["type"])
        self.assertEqual(codes(validate(False, integer())), ["type"])

    def test_integer_rejects_fraction_and_string(self) -> None:
        self.assertEqual(codes(validate(2.5, integer())), ["type"])
        self.assertEqual(codes(validate("2", integer())), ["type"])

    def test_number_accepts_int_and_float(self) -> None:
        self.assertEqual(validate(2, number()), [])
        self.assertEqual(validate(2.5, number()), [])

    def test_number_rejects_bool_and_nonfinite(self) -> None:
        for value in (True, False, math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                self.assertEqual(codes(validate(value, number())), ["type"])

    def test_boolean_rejects_int(self) -> None:
        self.assertEqual(validate(True, boolean()), [])
        self.assertEqual(codes(validate(1, boolean())), ["type"])

    def test_array_type(self) -> None:
        schema = array(integer())
        self.assertEqual(validate([1, 2], schema), [])
        self.assertEqual(validate((1, 2), schema), [])
        self.assertEqual(codes(validate({"a": 1}, schema)), ["type"])

    def test_object_type(self) -> None:
        schema = object_schema({"id": integer()})
        self.assertEqual(validate({"id": 1}, schema), [])
        self.assertEqual(codes(validate([], schema)), ["type"])

    def test_null_type(self) -> None:
        self.assertEqual(validate(None, {"type": "null"}), [])
        self.assertEqual(codes(validate(False, {"type": "null"})), ["type"])

    def test_type_union(self) -> None:
        schema = {"type": ["string", "null"]}
        self.assertEqual(validate("x", schema), [])
        self.assertEqual(validate(None, schema), [])
        self.assertEqual(codes(validate(1, schema)), ["type"])

    def test_boolean_is_not_integer_union(self) -> None:
        self.assertEqual(codes(validate(True, {"type": ["integer", "number"]})), ["type"])

    def test_number_minimum(self) -> None:
        self.assertEqual(validate(1, number(1)), [])
        self.assertEqual(codes(validate(0.9, number(1))), ["minimum"])

    def test_number_maximum(self) -> None:
        self.assertEqual(validate(10, number(maximum=10)), [])
        self.assertEqual(codes(validate(10.1, number(maximum=10))), ["maximum"])

    def test_exclusive_bounds(self) -> None:
        schema = number(exclusive_minimum=0, exclusive_maximum=10)
        self.assertEqual(validate(1, schema), [])
        self.assertEqual(codes(validate(0, schema)), ["exclusiveMinimum"])
        self.assertEqual(codes(validate(10, schema)), ["exclusiveMaximum"])

    def test_legacy_boolean_exclusive_bounds(self) -> None:
        schema = {"type": "number", "minimum": 1, "exclusiveMinimum": True}
        self.assertEqual(codes(validate(1, schema)), ["exclusiveMinimum"])


class SchemaObjectArrayValidationTests(unittest.TestCase):
    def test_object_required(self) -> None:
        schema = object_schema(required=["a", "b"])
        issues = validate({}, schema)
        self.assertEqual(codes(issues), ["required", "required"])
        self.assertTrue(all(issue.path == "$" for issue in issues))

    def test_object_nested_property_path(self) -> None:
        schema = object_schema({
            "user": object_schema({"age": integer()}, required=["age"])
        })
        issues = validate({"user": {"age": "old"}}, schema)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.user.age", "type")])

    def test_object_unusual_property_path(self) -> None:
        schema = object_schema({"1st": string()})
        issues = validate({"1st": 1}, schema)
        self.assertEqual(issues[0].path, '$["1st"]')

    def test_object_additional_properties_false(self) -> None:
        schema = object_schema({"id": integer()}, additional_properties=False)
        issues = validate({"id": 1, "extra": 2}, schema)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.extra", "additionalProperties")])

    def test_object_additional_properties_schema(self) -> None:
        schema = object_schema({"id": integer()}, additional_properties=string())
        issues = validate({"id": 1, "name": 2}, schema)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.name", "type")])

    def test_array_items_nested_path(self) -> None:
        schema = array(object_schema({"id": integer()}))
        issues = validate([{"id": 1}, {"id": "x"}], schema)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$[1].id", "type")])

    def test_array_min_items(self) -> None:
        self.assertEqual(codes(validate([], array(integer(), min_items=1))), ["minItems"])

    def test_array_max_items(self) -> None:
        self.assertEqual(codes(validate([1, 2], array(integer(), max_items=1))), ["maxItems"])

    def test_array_unique_items(self) -> None:
        schema = array(integer(), unique_items=True)
        self.assertEqual(validate([1, 2], schema), [])
        self.assertEqual(codes(validate([1, 1], schema)), ["uniqueItems"])

    def test_object_min_max_properties(self) -> None:
        schema = object_schema(min_properties=1, max_properties=1)
        self.assertEqual(codes(validate({}, schema)), ["minProperties"])
        self.assertEqual(codes(validate({"a": 1, "b": 2}, schema)), ["maxProperties"])


class SchemaEnumAndFormatTests(unittest.TestCase):
    def test_enum_validation(self) -> None:
        schema = enum(["red", "blue"])
        self.assertEqual(validate("red", schema), [])
        self.assertEqual(codes(validate("green", schema)), ["enum"])

    def test_enum_bool_not_equal_one(self) -> None:
        schema = enum([1])
        self.assertEqual(validate(1, schema), [])
        self.assertEqual(validate(1.0, schema), [])
        self.assertEqual(codes(validate(True, schema)), ["enum"])

    def test_const_validation(self) -> None:
        schema = {"const": "fixed"}
        self.assertEqual(validate("fixed", schema), [])
        self.assertEqual(codes(validate("other", schema)), ["const"])

    def test_format_datetime_valid(self) -> None:
        schema = datetime_schema()
        for value in ("2024-01-02T03:04:05Z", "2024-01-02T03:04:05+02:00", "2024-01-02T03:04:05.123Z"):
            with self.subTest(value=value):
                self.assertEqual(validate(value, schema), [])

    def test_format_datetime_invalid(self) -> None:
        schema = datetime_schema()
        for value in ("2024-01-02T03:04:05", "2024-02-31T00:00:00Z", "not-a-date"):
            with self.subTest(value=value):
                self.assertEqual(codes(validate(value, schema)), ["format"])

    def test_format_email_valid(self) -> None:
        schema = email_schema()
        for value in ("user@example.com", "first.last+tag@sub.example.org"):
            with self.subTest(value=value):
                self.assertEqual(validate(value, schema), [])

    def test_format_email_invalid(self) -> None:
        schema = email_schema()
        for value in ("user@", "user@localhost", "a b@example.com", "user..name@example.com"):
            with self.subTest(value=value):
                self.assertEqual(codes(validate(value, schema)), ["format"])

    def test_format_uuid_valid(self) -> None:
        self.assertEqual(validate("123e4567-e89b-12d3-a456-426614174000", uuid_schema()), [])

    def test_format_uuid_invalid(self) -> None:
        self.assertEqual(codes(validate("123e4567-e89b-12d3-a456", uuid_schema())), ["format"])

    def test_format_uri_valid(self) -> None:
        schema = uri_schema()
        for value in ("https://example.com/path?x=1", "urn:isbn:9780141036144", "mailto:user@example.com"):
            with self.subTest(value=value):
                self.assertEqual(validate(value, schema), [])

    def test_format_uri_invalid(self) -> None:
        schema = uri_schema()
        for value in ("not-a-uri", "https://", "https://exa mple.com"):
            with self.subTest(value=value):
                self.assertEqual(codes(validate(value, schema)), ["format"])

    def test_unknown_format_ignored(self) -> None:
        self.assertEqual(validate("anything", string(format="custom-format")), [])


class SchemaCombinatorAndRefTests(unittest.TestCase):
    def test_any_of_validation(self) -> None:
        schema = any_of(string(), integer())
        self.assertEqual(validate("x", schema), [])
        self.assertEqual(validate(1, schema), [])
        self.assertEqual(codes(validate(True, schema)), ["anyOf"])

    def test_one_of_exactly_one(self) -> None:
        schema = one_of(integer(), number())
        self.assertEqual(validate(1.5, schema), [])

    def test_one_of_ambiguous_two_matches(self) -> None:
        schema = one_of(integer(), number())
        self.assertEqual(codes(validate(1, schema)), ["oneOf"])

    def test_one_of_zero_matches(self) -> None:
        schema = one_of(integer(), number())
        self.assertEqual(codes(validate("x", schema)), ["oneOf"])

    def test_all_of_requires_all(self) -> None:
        schema = all_of({"type": "integer"}, {"minimum": 5})
        self.assertEqual(validate(5, schema), [])
        self.assertEqual(codes(validate(4, schema)), ["minimum"])
        self.assertEqual(codes(validate("x", schema)), ["type"])

    def test_not_schema(self) -> None:
        schema = {"not": {"type": "string"}}
        self.assertEqual(validate(1, schema), [])
        self.assertEqual(codes(validate("x", schema)), ["not"])

    def test_nullable_validation(self) -> None:
        schema = nullable(string())
        self.assertEqual(validate(None, schema), [])
        self.assertEqual(validate("x", schema), [])
        self.assertEqual(codes(validate(1, schema)), ["type"])

    def test_ref_resolution_components_direct(self) -> None:
        components = {"User": object_schema({"name": string()}, required=["name"])}
        issues = validate({}, {"$ref": "#/components/schemas/User"}, components=components)
        self.assertEqual(codes(issues), ["required"])

    def test_ref_resolution_nested_components(self) -> None:
        components = {
            "Address": object_schema({"city": string()}, required=["city"]),
            "User": object_schema({"address": ref("Address")}, required=["address"]),
        }
        issues = validate(
            {"address": {"city": 1}}, {"$ref": "#/components/schemas/User"}, components=components
        )
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.address.city", "type")])

    def test_ref_resolution_schemas_shape(self) -> None:
        components = {"schemas": {"Name": string()}}
        self.assertEqual(validate("x", {"$ref": "#/components/schemas/Name"}, components=components), [])

    def test_ref_resolution_components_shape(self) -> None:
        components = {"components": {"schemas": {"Name": string()}}}
        self.assertEqual(codes(validate(1, {"$ref": "#/components/schemas/Name"}, components=components)), ["type"])

    def test_ref_resolution_defs(self) -> None:
        schema = {
            "$defs": {"positive": integer(1)},
            "type": "object",
            "properties": {"n": {"$ref": "#/$defs/positive"}},
        }
        self.assertEqual(codes(validate({"n": 0}, schema)), ["minimum"])

    def test_ref_escaped_pointer(self) -> None:
        components = {"a/b": string()}
        schema = {"$ref": "#/components/schemas/a~1b"}
        self.assertEqual(validate("x", schema, components=components), [])
        self.assertEqual(codes(validate(1, schema, components=components)), ["type"])

    def test_ref_siblings_applied(self) -> None:
        components = {"Base": integer()}
        schema = {"$ref": "#/components/schemas/Base", "minimum": 5}
        self.assertEqual(codes(validate(3, schema, components=components)), ["minimum"])
        self.assertEqual(codes(validate("x", schema, components=components)), ["type"])

    def test_unresolved_ref_raises(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate({}, {"$ref": "#/components/schemas/Missing"}, components={})

    def test_external_ref_raises(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate({}, {"$ref": "https://example.com/schema.json"})

    def test_recursive_ref_validates(self) -> None:
        components = {
            "Node": {
                "type": "object",
                "properties": {"value": string(), "next": {"$ref": "#/components/schemas/Node"}},
                "required": ["value"],
            }
        }
        self.assertEqual(
            validate({"value": "a", "next": {"value": "b"}}, {"$ref": "#/components/schemas/Node"}, components=components),
            [],
        )
        issues = validate({"value": "a", "next": {"value": 2}}, {"$ref": "#/components/schemas/Node"}, components=components)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.next.value", "type")])


class SchemaDefinitionAndResultTests(unittest.TestCase):
    def test_validate_schema_valid(self) -> None:
        validate_schema_definition(object_schema({"id": integer()}, required=["id"]))

    def test_validate_schema_invalid_type(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"type": "bogus"})

    def test_validate_schema_duplicate_types(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"type": ["string", "string"]})

    def test_validate_schema_invalid_pattern(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"type": "string", "pattern": "["})

    def test_validate_schema_empty_combinator(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"anyOf": []})

    def test_validate_schema_negative_min_length(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"type": "string", "minLength": -1})

    def test_validate_schema_required_must_be_strings(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            validate_schema_definition({"type": "object", "required": [1]})

    def test_is_valid_helper(self) -> None:
        self.assertTrue(is_valid(1, integer()))
        self.assertFalse(is_valid("1", integer()))

    def test_violation_to_dict_and_getitem(self) -> None:
        issue = validate(1, string())[0]
        self.assertEqual(issue["path"], "$")
        self.assertEqual(issue.to_dict()["code"], "type")
        self.assertEqual(str(issue), "$: expected type string, got integer")

    def test_nested_violation_paths(self) -> None:
        schema = object_schema({"items": array(object_schema({"name": string()}))})
        issues = validate({"items": [{"name": 1}]}, schema)
        self.assertEqual(issues[0].path, "$.items[0].name")


if __name__ == "__main__":
    unittest.main()

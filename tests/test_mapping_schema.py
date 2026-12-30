"""Tests for FlowForge's bounded JSON-Schema-lite validator."""

from __future__ import annotations

import math
import unittest
import warnings

from flowforge.mapping import (
    SchemaDefinitionError,
    SchemaKeywordWarning,
    SchemaOptions,
    SchemaValidationLimitError,
    SchemaValidator,
    ValidationIssue,
    ValidationLimits,
    ValidationResult,
    is_valid,
    validate,
    validate_schema,
)


def _issue_pairs(value: object, schema: dict[str, object], **kwargs: object) -> list[tuple[str, str]]:
    return [(issue.path, issue.code) for issue in SchemaValidator(schema, **kwargs).validate(value)]


class TypeValidationTests(unittest.TestCase):
    def test_string_type(self) -> None:
        validator = SchemaValidator({"type": "string"})
        self.assertEqual(validator.validate("text"), [])
        issues = validator.validate(1)
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in issues], [("$", "type", "type")])
        self.assertIn("expected type string", issues[0].message)

    def test_number_and_integer_types(self) -> None:
        validator = SchemaValidator({"type": ["number", "integer"]})
        for value in (2, 2.5, 10**400):
            with self.subTest(value=value):
                self.assertEqual(validator.validate(value), [])
        integer = SchemaValidator({"type": "integer"})
        self.assertEqual(integer.validate(2), [])
        self.assertEqual(integer.validate(2.0), [])
        self.assertTrue(integer.validate(2.5))
        self.assertTrue(integer.validate(True))

    def test_non_finite_and_boolean_are_not_numbers(self) -> None:
        validator = SchemaValidator({"type": "number"})
        for value in (True, False, "1", math.nan, math.inf, -math.inf, None):
            with self.subTest(value=value):
                self.assertEqual([(issue.path, issue.code) for issue in validator.validate(value)], [("$", "type")])

    def test_boolean_null_object_and_array_types(self) -> None:
        cases = (
            ({"type": "boolean"}, True, 1),
            ({"type": "null"}, None, False),
            ({"type": "object"}, {"a": 1}, []),
            ({"type": "array"}, [1, 2], {"a": 1}),
        )
        for schema, valid, invalid in cases:
            with self.subTest(schema=schema):
                validator = SchemaValidator(schema)
                self.assertEqual(validator.validate(valid), [])
                self.assertEqual([issue.code for issue in validator.validate(invalid)], ["type"])

    def test_array_type_accepts_tuple(self) -> None:
        validator = SchemaValidator({"type": "array", "items": {"type": "integer"}})
        self.assertEqual(validator.validate((1, 2)), [])
        self.assertEqual([(issue.path, issue.code) for issue in validator.validate((1, "x"))], [("$[1]", "type")])

    def test_type_union_valid_and_invalid(self) -> None:
        validator = SchemaValidator({"type": ["string", "null"]})
        self.assertEqual(validator.validate("value"), [])
        self.assertEqual(validator.validate(None), [])
        issue = validator.validate(12)[0]
        self.assertEqual((issue.path, issue.code), ("$", "type"))
        self.assertIn("string or null", issue.message)


class ObjectValidationTests(unittest.TestCase):
    def test_required_collects_every_missing_property_at_parent_path(self) -> None:
        validator = SchemaValidator({"type": "object", "required": ["a", "b"]})
        issues = validator.validate({})
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in issues], [
            ("$", "required", "required"),
            ("$", "required", "required"),
        ])
        self.assertIn("'a'", issues[0].message)
        self.assertIn("'b'", issues[1].message)

    def test_properties_validate_nested_and_unusual_paths(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "user": {
                    "type": "object",
                    "required": ["age"],
                    "properties": {"age": {"type": "integer"}},
                },
                "1st": {"type": "string"},
                "display name": {"type": "string"},
            },
        }
        issues = SchemaValidator(schema).validate(
            {"user": {}, "1st": 1, "display name": 2}
        )
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [
                ("$.user", "required"),
                ('$["1st"]', "type"),
                ('$["display name"]', "type"),
            ],
        )

    def test_additional_properties_default_and_true(self) -> None:
        for schema in (
            {"type": "object", "properties": {"a": {"type": "integer"}}},
            {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": True},
        ):
            with self.subTest(schema=schema):
                self.assertEqual(SchemaValidator(schema).validate({"a": 1, "extra": "ok"}), [])

    def test_additional_properties_false_reports_each_extra(self) -> None:
        schema = {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "additionalProperties": False,
        }
        issues = SchemaValidator(schema).validate({"a": 1, "x": 2, "y": 3})
        self.assertEqual(
            [(issue.path, issue.code, issue.keyword) for issue in issues],
            [
                ("$.x", "additionalProperties", "additionalProperties"),
                ("$.y", "additionalProperties", "additionalProperties"),
            ],
        )

    def test_additional_properties_schema_validates_and_coerces(self) -> None:
        schema = {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "additionalProperties": {"type": "integer"},
        }
        issues = SchemaValidator(schema).validate({"id": 1, "x": "bad", "y": 2})
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$.x", "type")])
        value = {"id": 1, "x": "2"}
        self.assertEqual(SchemaValidator(schema, coerce=True).validate(value), [])
        self.assertEqual(value, {"id": 1, "x": 2})

    def test_object_collects_multiple_independent_errors(self) -> None:
        schema = {
            "type": "object",
            "required": ["req"],
            "properties": {
                "a": {"type": "integer"},
                "nested": {
                    "type": "object",
                    "required": ["c"],
                    "properties": {"c": {"type": "boolean"}},
                },
            },
            "additionalProperties": False,
        }
        issues = SchemaValidator(schema).validate({"a": "bad", "nested": {}, "extra": 1})
        self.assertEqual(
            set((issue.path, issue.code) for issue in issues),
            {
                ("$", "required"),
                ("$.a", "type"),
                ("$.nested", "required"),
                ("$.extra", "additionalProperties"),
            },
        )
        self.assertEqual(len(issues), 4)

    def test_paths_for_hyphenated_unicode_and_dotted_keys(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "a.b": {"type": "integer"},
                "_ok-1": {"type": "boolean"},
                "é": {"type": "string"},
            },
        }
        issues = SchemaValidator(schema).validate({"a.b": "x", "_ok-1": 1, "é": 2})
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [
                ('$["a.b"]', "type"),
                ("$._ok-1", "type"),
                ('$["é"]', "type"),
            ],
        )


class ArrayValidationTests(unittest.TestCase):
    def test_items_validate_every_element(self) -> None:
        schema = {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "integer"}},
            },
        }
        issues = SchemaValidator(schema).validate([{"id": 1}, {}, {"id": "bad"}])
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("$[1]", "required"), ("$[2].id", "type")],
        )

    def test_min_items_and_max_items(self) -> None:
        self.assertEqual(
            [(issue.path, issue.code) for issue in SchemaValidator({"minItems": 2}).validate([1])],
            [("$", "minItems")],
        )
        self.assertEqual(
            [(issue.path, issue.code) for issue in SchemaValidator({"maxItems": 2}).validate([1, 2, 3])],
            [("$", "maxItems")],
        )
        self.assertEqual(SchemaValidator({"minItems": 1, "maxItems": 2}).validate([1, 2]), [])

    def test_unique_items_numeric_and_boolean_equality(self) -> None:
        validator = SchemaValidator({"type": "array", "uniqueItems": True})
        self.assertEqual(validator.validate([1, True, "1", None]), [])
        duplicate = validator.validate([1, 1.0])
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in duplicate], [
            ("$", "uniqueItems", "uniqueItems")
        ])
        self.assertTrue(validator.validate([True, True]))
        self.assertTrue(validator.validate([1, 2, 1]))

    def test_unique_items_ignores_object_key_order(self) -> None:
        validator = SchemaValidator({"type": "array", "uniqueItems": True})
        self.assertEqual(validator.validate([{"a": 1}, {"a": 2}]), [])
        issues = validator.validate([{"a": 1, "b": 2}, {"b": 2, "a": 1}])
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$", "uniqueItems")])
        self.assertTrue(validator.validate([[1, 2], [1.0, 2.0]]))


class EnumConstAndNumericTests(unittest.TestCase):
    def test_enum_accepts_values_using_json_equality(self) -> None:
        schema = {"enum": ["a", 1, None, {"x": 1}]}
        validator = SchemaValidator(schema)
        for value in ("a", 1.0, None, {"x": 1}):
            with self.subTest(value=value):
                self.assertEqual(validator.validate(value), [])
        issues = validator.validate(True)
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in issues], [
            ("$", "enum", "enum")
        ])

    def test_const_uses_deep_json_equality(self) -> None:
        validator = SchemaValidator({"const": {"a": [1, 2], "b": None}})
        self.assertEqual(validator.validate({"b": None, "a": [1, 2]}), [])
        self.assertEqual([issue.code for issue in validator.validate({"a": [1, 3], "b": None})], ["const"])
        self.assertEqual([issue.code for issue in SchemaValidator({"const": 1}).validate(1.0)], [])
        self.assertEqual([issue.code for issue in SchemaValidator({"const": 1}).validate(True)], ["const"])

    def test_minimum_and_maximum_are_inclusive(self) -> None:
        validator = SchemaValidator({"minimum": 1, "maximum": 3})
        self.assertEqual(validator.validate(1), [])
        self.assertEqual(validator.validate(3), [])
        self.assertEqual([(i.path, i.code) for i in validator.validate(0)], [("$", "minimum")])
        self.assertEqual([(i.path, i.code) for i in validator.validate(4)], [("$", "maximum")])

    def test_numeric_exclusive_bounds(self) -> None:
        validator = SchemaValidator({"exclusiveMinimum": 1, "exclusiveMaximum": 3})
        self.assertEqual(validator.validate(2), [])
        self.assertEqual([issue.code for issue in validator.validate(1)], ["exclusiveMinimum"])
        self.assertEqual([issue.code for issue in validator.validate(3)], ["exclusiveMaximum"])

    def test_legacy_boolean_exclusive_bounds(self) -> None:
        validator = SchemaValidator(
            {
                "minimum": 1,
                "exclusiveMinimum": True,
                "maximum": 3,
                "exclusiveMaximum": True,
            }
        )
        self.assertEqual(validator.validate(2), [])
        self.assertEqual([issue.code for issue in validator.validate(1)], ["exclusiveMinimum"])
        self.assertEqual([issue.code for issue in validator.validate(3)], ["exclusiveMaximum"])
        inclusive = SchemaValidator({"minimum": 1, "exclusiveMinimum": False})
        self.assertEqual(inclusive.validate(1), [])
        self.assertEqual([issue.code for issue in inclusive.validate(0)], ["minimum"])


class StringValidationTests(unittest.TestCase):
    def test_min_length_and_max_length(self) -> None:
        validator = SchemaValidator({"minLength": 2, "maxLength": 3})
        self.assertEqual(validator.validate("éé"), [])
        self.assertEqual([issue.code for issue in validator.validate("é")], ["minLength"])
        self.assertEqual([issue.code for issue in validator.validate("abcd")], ["maxLength"])

    def test_pattern_uses_search_semantics(self) -> None:
        validator = SchemaValidator({"type": "string", "pattern": r"^[A-Z]+$"})
        self.assertEqual(validator.validate("ABC"), [])
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in validator.validate("Abc")], [
            ("$", "pattern", "pattern")
        ])
        self.assertEqual(SchemaValidator({"pattern": r"\d{3}"}).validate("x123y"), [])

    def test_string_constraints_collect_all_applicable_issues(self) -> None:
        schema = {
            "type": "string",
            "minLength": 2,
            "maxLength": 10,
            "pattern": "^a",
            "format": "email",
        }
        issues = SchemaValidator(schema).validate("bbbbbbbbbbbb")
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("$", "maxLength"), ("$", "pattern"), ("$", "format")],
        )

    def test_email_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "email"})
        self.assertEqual(validator.validate("ada@example.com"), [])
        for value in ("ada@example", "ada example@mail.com", "@example.com"):
            with self.subTest(value=value):
                self.assertEqual([issue.code for issue in validator.validate(value)], ["format"])

    def test_uri_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "uri"})
        for value in ("https://example.com/a?x=1", "urn:isbn:123"):
            with self.subTest(value=value):
                self.assertEqual(validator.validate(value), [])
        for value in ("not a uri", "/relative", "https://exa mple.com"):
            with self.subTest(value=value):
                self.assertEqual([issue.code for issue in validator.validate(value)], ["format"])

    def test_date_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "date"})
        self.assertEqual(validator.validate("2024-02-29"), [])
        for value in ("2023-02-29", "24-01-01", "2024-1-1"):
            with self.subTest(value=value):
                self.assertEqual([issue.code for issue in validator.validate(value)], ["format"])

    def test_date_time_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "date-time"})
        for value in ("2024-02-29T12:00:00Z", "2024-01-01t00:00:00.123+02:00"):
            with self.subTest(value=value):
                self.assertEqual(validator.validate(value), [])
        for value in ("2024-01-01T00:00:00", "2024-01-01", "2024-13-01T00:00:00Z"):
            with self.subTest(value=value):
                self.assertEqual([issue.code for issue in validator.validate(value)], ["format"])

    def test_uuid_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "uuid"})
        self.assertEqual(validator.validate("123e4567-e89b-12d3-a456-426614174000"), [])
        self.assertEqual(validator.validate("123E4567-E89B-12D3-A456-426614174000"), [])
        self.assertEqual([issue.code for issue in validator.validate("123e4567-e89b-12d3-a456")], ["format"])

    def test_ipv4_format(self) -> None:
        validator = SchemaValidator({"type": "string", "format": "ipv4"})
        self.assertEqual(validator.validate("127.0.0.1"), [])
        for value in ("999.1.1.1", "1.2.3", "::1"):
            with self.subTest(value=value):
                self.assertEqual([issue.code for issue in validator.validate(value)], ["format"])

    def test_unknown_format_is_retained_without_issue(self) -> None:
        self.assertEqual(SchemaValidator({"type": "string", "format": "custom"}).validate("anything"), [])


class CombinatorTests(unittest.TestCase):
    def test_all_of_applies_all_branches_and_collects_issues(self) -> None:
        schema = {
            "allOf": [
                {"type": "object", "required": ["a"]},
                {"properties": {"b": {"type": "integer"}}},
            ]
        }
        issues = SchemaValidator(schema).validate({"b": "bad"})
        self.assertEqual([(issue.path, issue.code) for issue in issues], [
            ("$", "required"),
            ("$.b", "type"),
        ])

    def test_all_of_chains_nested_coercions(self) -> None:
        schema = {
            "allOf": [
                {"type": "object", "properties": {"n": {"type": "integer"}}},
                {"properties": {"m": {"type": "integer"}}},
            ]
        }
        value = {"n": "1", "m": "2"}
        self.assertEqual(SchemaValidator(schema, coerce=True).validate(value), [])
        self.assertEqual(value, {"n": 1, "m": 2})

    def test_any_of_success_and_single_isolated_failure(self) -> None:
        schema = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
        validator = SchemaValidator(schema)
        self.assertEqual(validator.validate(1), [])
        self.assertEqual(validator.validate("x"), [])
        issues = validator.validate(True)
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in issues], [
            ("$", "anyOf", "anyOf")
        ])

    def test_any_of_isolates_inner_all_of_failures(self) -> None:
        schema = {
            "anyOf": [
                {"allOf": [{"type": "integer"}, {"minimum": 10}]},
                {"type": "string"},
            ]
        }
        self.assertEqual(
            [(issue.path, issue.code) for issue in SchemaValidator(schema).validate(5)],
            [("$", "anyOf")],
        )
        self.assertEqual(SchemaValidator(schema).validate(12), [])

    def test_one_of_requires_exactly_one_match(self) -> None:
        schema = {"oneOf": [{"type": "number"}, {"type": "integer"}]}
        validator = SchemaValidator(schema)
        self.assertEqual(validator.validate(1.5), [])
        self.assertEqual([(issue.path, issue.code) for issue in validator.validate("x")], [("$", "oneOf")])
        self.assertEqual([(issue.path, issue.code) for issue in validator.validate(1)], [("$", "oneOf")])

    def test_one_of_isolates_inner_all_of_failures(self) -> None:
        schema = {
            "oneOf": [
                {"allOf": [{"type": "integer"}, {"minimum": 10}]},
                {"type": "string"},
            ]
        }
        issues = SchemaValidator(schema).validate(5)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$", "oneOf")])

    def test_not_rejects_matching_values(self) -> None:
        validator = SchemaValidator({"not": {"type": "string"}})
        self.assertEqual(validator.validate(1), [])
        self.assertEqual([(issue.path, issue.code, issue.keyword) for issue in validator.validate("x")], [
            ("$", "not", "not")
        ])

    def test_not_isolates_inner_all_of_failures(self) -> None:
        schema = {"not": {"allOf": [{"type": "integer"}, {"minimum": 10}]}}
        self.assertEqual(SchemaValidator(schema).validate(5), [])
        self.assertEqual([(issue.path, issue.code) for issue in SchemaValidator(schema).validate(12)], [
            ("$", "not")
        ])


class ReferenceTests(unittest.TestCase):
    def test_local_ref_valid_and_invalid_paths(self) -> None:
        schema = {
            "definitions": {"positive": {"type": "integer", "minimum": 1}},
            "type": "object",
            "properties": {"n": {"$ref": "#/definitions/positive"}},
        }
        validator = SchemaValidator(schema)
        self.assertEqual(validator.validate({"n": 1}), [])
        self.assertEqual([(issue.path, issue.code) for issue in validator.validate({"n": 0})], [
            ("$.n", "minimum")
        ])
        self.assertEqual([(issue.path, issue.code) for issue in validator.validate({"n": "x"})], [
            ("$.n", "type")
        ])

    def test_ref_resolves_escaped_and_nested_tokens(self) -> None:
        schema = {
            "definitions": {
                "a/b": {"type": "string"},
                "nested": {
                    "type": "object",
                    "properties": {"inner": {"type": "integer"}},
                },
            },
            "type": "object",
            "properties": {
                "text": {"$ref": "#/definitions/a~1b"},
                "count": {"$ref": "#/definitions/nested/properties/inner"},
            },
        }
        issues = SchemaValidator(schema).validate({"text": 1, "count": "x"})
        self.assertEqual([(issue.path, issue.code) for issue in issues], [
            ("$.text", "type"),
            ("$.count", "type"),
        ])

    def test_ref_siblings_are_applied(self) -> None:
        schema = {
            "definitions": {"base": {"type": "integer"}},
            "$ref": "#/definitions/base",
            "minimum": 5,
        }
        self.assertEqual([issue.code for issue in SchemaValidator(schema).validate(3)], ["minimum"])
        self.assertEqual([issue.code for issue in SchemaValidator(schema).validate("x")], ["type"])

    def test_invalid_reference_forms_are_definition_errors(self) -> None:
        schemas = (
            {"$ref": "https://example.com/schema.json#/definitions/a"},
            {"$ref": "#/properties/a"},
            {"definitions": {}, "$ref": "#/definitions/missing"},
            {"definitions": {"value": 1}, "$ref": "#/definitions/value"},
            {"definitions": {}, "$ref": 1},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_recursive_ref_respects_hop_limit(self) -> None:
        schema = {
            "definitions": {
                "node": {
                    "type": "object",
                    "properties": {"next": {"$ref": "#/definitions/node"}},
                }
            },
            "$ref": "#/definitions/node",
        }
        value = {"next": {"next": {"next": {}}}}
        with self.assertRaises(SchemaValidationLimitError):
            SchemaValidator(schema, limits=ValidationLimits(max_ref_hops=2)).validate(value)


class DefaultAndCoercionTests(unittest.TestCase):
    def test_default_injection_fills_missing_before_required(self) -> None:
        schema = {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string", "default": "anonymous"}},
        }
        value: dict[str, object] = {}
        self.assertEqual(SchemaValidator(schema, inject_defaults=True).validate(value), [])
        self.assertEqual(value, {"name": "anonymous"})
        self.assertEqual([issue.code for issue in SchemaValidator(schema).validate({})], ["required"])

    def test_nested_default_injection_and_deep_copy(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "settings": {
                    "type": "object",
                    "properties": {"volume": {"type": "integer", "default": 10}},
                },
                "items": {"default": []},
            },
        }
        first: dict[str, object] = {"settings": {}}
        second: dict[str, object] = {"settings": {}}
        validator = SchemaValidator(schema, inject_defaults=True)
        self.assertEqual(validator.validate(first), [])
        self.assertEqual(validator.validate(second), [])
        self.assertEqual(first, {"settings": {"volume": 10}, "items": []})
        first["items"].append("changed")
        self.assertEqual(second["items"], [])

    def test_coerce_scalar_types_and_mutate_object(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "i": {"type": "integer"},
                "n": {"type": "number"},
                "b": {"type": "boolean"},
                "s": {"type": "string"},
                "z": {"type": "null"},
            },
        }
        value: dict[str, object] = {"i": "42", "n": "1.5", "b": " yes ", "s": 7, "z": "null"}
        self.assertEqual(SchemaValidator(schema, coerce=True).validate(value), [])
        self.assertEqual(value, {"i": 42, "n": 1.5, "b": True, "s": "7", "z": None})

    def test_coerce_failures_report_type_issues(self) -> None:
        schema = {
            "type": "object",
            "properties": {"i": {"type": "integer"}, "b": {"type": "boolean"}},
        }
        issues = SchemaValidator(schema, coerce=True).validate({"i": "nope", "b": "maybe"})
        self.assertEqual([(issue.path, issue.code) for issue in issues], [
            ("$.i", "type"),
            ("$.b", "type"),
        ])

    def test_coerce_union_uses_declared_type_order(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "integer_first": {"type": ["integer", "null"]},
                "null_first": {"type": ["null", "integer"]},
            },
        }
        value: dict[str, object] = {"integer_first": "42", "null_first": "-7"}
        self.assertEqual(SchemaValidator(schema, coerce=True).validate(value), [])
        self.assertEqual(value, {"integer_first": 42, "null_first": -7})
        null_value = {"integer_first": "null", "null_first": "null"}
        self.assertEqual(SchemaValidator(schema, coerce=True).validate(null_value), [])
        self.assertIsNone(null_value["integer_first"])
        self.assertIsNone(null_value["null_first"])

    def test_coerce_items_and_additional_properties(self) -> None:
        array_value = ["1", 2]
        self.assertEqual(
            SchemaValidator({"type": "array", "items": {"type": "integer"}}, coerce=True).validate(
                array_value
            ),
            [],
        )
        self.assertEqual(array_value, [1, 2])
        object_value = {"x": "3"}
        self.assertEqual(
            SchemaValidator(
                {"type": "object", "additionalProperties": {"type": "integer"}}, coerce=True
            ).validate(object_value),
            [],
        )
        self.assertEqual(object_value, {"x": 3})

    def test_coercion_rejects_non_integral_float_for_integer(self) -> None:
        validator = SchemaValidator({"type": "integer"}, coerce=True)
        self.assertEqual(validator.validate(2.0), [])
        self.assertEqual([issue.code for issue in validator.validate(2.5)], ["type"])


class RegexSafetyTests(unittest.TestCase):
    def test_unsafe_or_invalid_patterns_are_rejected(self) -> None:
        patterns = ("(a+)+", "(?=a)", "(a)\\1", "[", "(abc", "abc)")
        for pattern in patterns:
            with self.subTest(pattern=pattern):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator({"pattern": pattern})

    def test_pattern_length_limit_is_configurable(self) -> None:
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator({"pattern": "abc"}, limits=ValidationLimits(max_pattern_length=2))

    def test_regex_input_length_and_work_budget_report_pattern_issues(self) -> None:
        input_limited = SchemaValidator(
            {"type": "string", "pattern": "a"},
            limits=ValidationLimits(max_regex_input_length=3),
        )
        self.assertEqual([issue.code for issue in input_limited.validate("aaaa")], ["pattern"])
        work_limited = SchemaValidator(
            {"type": "string", "pattern": "abc"},
            limits=ValidationLimits(max_regex_steps=1),
        )
        issues = work_limited.validate("abcd")
        self.assertEqual([issue.code for issue in issues], ["pattern"])
        self.assertIn("budget", issues[0].message)


class SchemaDefinitionTests(unittest.TestCase):
    def test_schema_must_be_mapping_with_string_keys(self) -> None:
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator([])
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator({1: "type"})

    def test_unknown_keyword_modes(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            SchemaValidator({"custom": True})
        self.assertEqual(len(caught), 1)
        self.assertIs(caught[0].category, SchemaKeywordWarning)
        with warnings.catch_warnings(record=True) as ignored:
            warnings.simplefilter("always")
            SchemaValidator({"custom": True}, unknown_keywords="ignore")
        self.assertEqual(ignored, [])
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator({"custom": True}, unknown_keywords="error")

    def test_type_keyword_definition_errors(self) -> None:
        schemas = (
            {"type": []},
            {"type": ["string", "string"]},
            {"type": "date"},
            {"type": 1},
            {"type": None},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_required_and_properties_definition_errors(self) -> None:
        schemas = (
            {"required": "a"},
            {"required": ["a", "a"]},
            {"required": [1]},
            {"properties": []},
            {"properties": {"a": 1}},
            {"definitions": []},
            {"definitions": {"a": "bad"}},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_additional_properties_and_items_definition_errors(self) -> None:
        schemas = (
            {"additionalProperties": "yes"},
            {"additionalProperties": 1},
            {"items": []},
            {"items": True},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_enum_and_numeric_keyword_definition_errors(self) -> None:
        schemas = (
            {"enum": []},
            {"enum": "abc"},
            {"minimum": True},
            {"maximum": "3"},
            {"minimum": math.inf},
            {"exclusiveMinimum": True},
            {"exclusiveMaximum": True},
            {"exclusiveMinimum": "1"},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_length_item_and_unique_keyword_definition_errors(self) -> None:
        schemas = (
            {"minLength": -1},
            {"maxLength": True},
            {"minLength": 3, "maxLength": 2},
            {"minItems": 1.5},
            {"minItems": 3, "maxItems": 2},
            {"maxItems": "2"},
            {"uniqueItems": 1},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_pattern_and_format_definition_errors(self) -> None:
        schemas = ({"pattern": 1}, {"format": 1}, {"pattern": "["}, {"pattern": "(a+)+"})
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_combinator_definition_errors(self) -> None:
        schemas = (
            {"allOf": []},
            {"allOf": "bad"},
            {"anyOf": []},
            {"oneOf": []},
            {"oneOf": {}},
            {"not": []},
            {"allOf": [1]},
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(SchemaDefinitionError):
                    SchemaValidator(schema)

    def test_schema_depth_and_node_limits(self) -> None:
        nested = {
            "type": "object",
            "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}},
        }
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator(nested, limits=ValidationLimits(max_schema_depth=1))
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator(nested, limits=ValidationLimits(max_schema_nodes=2))

    def test_nested_schema_is_validated(self) -> None:
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator({"properties": {"a": {"required": ["x", "x"]}}})
        with self.assertRaises(SchemaDefinitionError):
            SchemaValidator({"additionalProperties": {"pattern": "["}})


class ValidationLimitTests(unittest.TestCase):
    def test_value_depth_and_node_limits(self) -> None:
        nested_schema = {
            "type": "object",
            "properties": {
                "child": {
                    "type": "object",
                    "properties": {"child": {"type": "object"}},
                }
            },
        }
        with self.assertRaises(SchemaValidationLimitError):
            SchemaValidator(nested_schema, limits=ValidationLimits(max_value_depth=1)).validate(
                {"child": {"child": {}}}
            )
        with self.assertRaises(SchemaValidationLimitError):
            SchemaValidator(
                {"type": "array", "items": {"type": "integer"}},
                limits=ValidationLimits(max_value_nodes=1),
            ).validate([1])

    def test_value_string_length_limit(self) -> None:
        with self.assertRaises(SchemaValidationLimitError):
            SchemaValidator(
                {"type": "string"}, limits=ValidationLimits(max_string_length=2)
            ).validate("abc")

    def test_issue_limit(self) -> None:
        with self.assertRaises(SchemaValidationLimitError):
            SchemaValidator(
                {"type": "object", "required": ["a", "b"]},
                limits=ValidationLimits(max_issues=1),
            ).validate({})

    def test_validation_limits_reject_invalid_values(self) -> None:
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
            for value in (0, -1, True, 1.5):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ValueError):
                        ValidationLimits(**{name: value})


class SchemaApiTests(unittest.TestCase):
    def test_schema_options_validation(self) -> None:
        with self.assertRaises(ValueError):
            SchemaOptions(unknown_keywords="bad")
        options = SchemaOptions()
        self.assertEqual(options.unknown_keywords, "warn")
        self.assertFalse(options.inject_defaults)
        self.assertFalse(options.coerce)

    def test_validation_issue_and_result_helpers(self) -> None:
        issue = ValidationIssue("$.a", "type", "wrong type", "type")
        self.assertEqual(
            issue.to_dict(),
            {"path": "$.a", "code": "type", "message": "wrong type", "keyword": "type"},
        )
        valid = ValidationResult()
        self.assertTrue(valid.valid)
        self.assertEqual(valid.to_dict(), {"valid": True, "issues": []})
        invalid = ValidationResult((issue,))
        self.assertFalse(invalid.valid)
        self.assertEqual(invalid.to_dict()["issues"], [issue.to_dict()])

    def test_schema_validator_exposes_options_and_copies_schema(self) -> None:
        schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
        validator = SchemaValidator(schema, coerce=True)
        self.assertTrue(validator.options.coerce)
        schema["properties"]["a"]["type"] = "string"
        self.assertEqual([issue.code for issue in validator.validate({"a": "x"})], ["type"])
        self.assertFalse(validator.is_valid({"a": "x"}))
        self.assertTrue(validator.is_valid({"a": 1}))

    def test_module_level_validate_is_valid_and_validate_schema(self) -> None:
        schema = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
        self.assertIsNone(validate_schema(schema))
        self.assertEqual(validate({"name": "Ada"}, schema), [])
        self.assertTrue(is_valid({"name": "Ada"}, schema))
        self.assertFalse(is_valid({}, schema))
        issues = validate({}, schema)
        self.assertEqual([(issue.path, issue.code) for issue in issues], [("$", "required")])

    def test_module_level_defaults_and_coercion(self) -> None:
        schema = {
            "type": "object",
            "required": ["count"],
            "properties": {"count": {"type": "integer", "default": 1}},
        }
        value: dict[str, object] = {}
        self.assertEqual(validate(value, schema, inject_defaults=True), [])
        self.assertEqual(value, {"count": 1})
        coercible = {"count": "7"}
        self.assertEqual(validate(coercible, schema, coerce=True), [])
        self.assertEqual(coercible, {"count": 7})

    def test_validate_schema_rejects_invalid_schema(self) -> None:
        with self.assertRaises(SchemaDefinitionError):
            validate_schema({"type": "missing"})


if __name__ == "__main__":
    unittest.main()

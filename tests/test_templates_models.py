"""Tests for template parameters, workflow templates, and version helpers."""

from __future__ import annotations

import copy
import hashlib
import math
import unittest
from datetime import datetime, timezone
from typing import Any

from flowforge.templates import (
    ParameterType,
    ParameterValidation,
    TemplateParameter,
    TemplatePlaceholderError,
    TemplateValidationError,
    WorkflowTemplate,
    canonical_json,
    coerce_parameter_value,
    definition_checksum,
    is_prerelease,
    version_sort_key,
)


def make_template(
    *,
    template_id: str = "invoice",
    version: str = "1.0.0",
    definition: dict[str, Any] | None = None,
    parameters: list[TemplateParameter] | tuple[TemplateParameter, ...] | None = None,
    **kwargs: Any,
) -> WorkflowTemplate:
    resolved_parameters = (
        [TemplateParameter("customer", "string")]
        if parameters is None
        else parameters
    )
    resolved_definition = (
        {"name": "Invoice", "customer": "{{param.customer}}"}
        if definition is None
        else definition
    )
    return WorkflowTemplate(
        template_id=template_id,
        name="Invoice Template",
        version=version,
        definition=resolved_definition,
        parameters=resolved_parameters,
        **kwargs,
    )


class ParameterModelTests(unittest.TestCase):
    def test_parameter_minimal_defaults(self) -> None:
        parameter = TemplateParameter("customer")

        self.assertEqual(parameter.name, "customer")
        self.assertIs(parameter.type, ParameterType.STRING)
        self.assertTrue(parameter.required)
        self.assertIsNone(parameter.default)
        self.assertFalse(parameter.has_default)
        self.assertFalse(parameter.secret)
        self.assertEqual(parameter.validation, ParameterValidation())

    def test_parameter_accepts_string_type_and_validation_mapping(self) -> None:
        parameter = TemplateParameter(
            "replicas",
            "int",
            required=False,
            default=2,
            description="Number of replicas",
            validation={"min": 1, "max": 10},
        )

        self.assertIs(parameter.type, ParameterType.INT)
        self.assertEqual(parameter.validation.min, 1)
        self.assertEqual(parameter.validation.max, 10)
        self.assertTrue(parameter.has_default)
        self.assertEqual(parameter.coerce_and_validate("4"), 4)

    def test_parameter_rejects_invalid_names_and_types(self) -> None:
        for name in ("", "1bad", "has space", "dash-name", "a" * 65, 42):
            with self.subTest(name=name):
                with self.assertRaises(TemplateValidationError):
                    TemplateParameter(name)  # type: ignore[arg-type]
        for parameter_type in ("integer", "", None):
            with self.subTest(parameter_type=parameter_type):
                with self.assertRaises(TemplateValidationError):
                    TemplateParameter("value", parameter_type)  # type: ignore[arg-type]

    def test_parameter_rejects_bad_flags_and_description(self) -> None:
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("value", required=1)  # type: ignore[arg-type]
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("value", secret="yes")  # type: ignore[arg-type]
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("value", description="bad\x00description")
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("value", description="x" * 2001)

    def test_pattern_validation_compiles_and_checks_type(self) -> None:
        parameter = TemplateParameter(
            "slug",
            "string",
            validation=ParameterValidation(pattern=r"^[a-z]+$"),
        )
        self.assertEqual(parameter.coerce_and_validate("orders"), "orders")
        with self.assertRaises(TemplateValidationError):
            TemplateParameter(
                "slug",
                "string",
                validation=ParameterValidation(pattern="["),
            )
        with self.assertRaises(TemplateValidationError):
            TemplateParameter(
                "count",
                "int",
                validation=ParameterValidation(pattern="^[0-9]+$"),
            )

    def test_min_max_validation_by_type(self) -> None:
        self.assertEqual(
            TemplateParameter(
                "name", "string", validation={"min": 2, "max": 4}
            ).coerce_and_validate("abc"),
            "abc",
        )
        self.assertEqual(
            TemplateParameter(
                "items", "list", validation={"min": 1, "max": 2}
            ).coerce_and_validate(["a"]),
            ["a"],
        )
        self.assertEqual(
            TemplateParameter(
                "config", "object", validation={"min": 1, "max": 2}
            ).coerce_and_validate({"a": 1}),
            {"a": 1},
        )
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("name", "string", validation={"min": 4, "max": 2})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("name", "string", validation={"min": -1})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("count", "int", validation={"min": 1.5})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("flag", "bool", validation={"min": 1})
        with self.assertRaises(TemplateValidationError):
            ParameterValidation(min=float("nan"))

    def test_enum_requires_choices_and_choices_are_typed(self) -> None:
        parameter = TemplateParameter(
            "tier", "enum", default="free", validation={"choices": ["free", "pro"]}
        )
        self.assertEqual(parameter.validation.choices, ("free", "pro"))
        self.assertEqual(parameter.coerce_and_validate("pro"), "pro")
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("tier", "enum")
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("tier", "enum", validation={"choices": []})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("tier", "enum", validation={"choices": ["ok", 2]})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter(
                "tier",
                "enum",
                validation={"choices": ["ok", "bad!"], "pattern": r"^[a-z]+$"},
            )

    def test_item_type_is_list_only_and_validated(self) -> None:
        parameter = TemplateParameter(
            "ports", "list", validation={"item_type": "int"}
        )
        self.assertEqual(parameter.coerce_and_validate(["80", 443]), [80, 443])
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("name", "string", validation={"item_type": "int"})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("values", "list", validation={"item_type": "enum"})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("values", "list", validation={"item_type": "bogus"})

    def test_default_is_validated_and_secret_defaults_are_forbidden(self) -> None:
        parameter = TemplateParameter("count", "int", default=3)
        self.assertEqual(parameter.default, 3)
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("count", "int", default="three")
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("count", "int", default=1, validation={"min": 2})
        with self.assertRaises(TemplateValidationError):
            TemplateParameter("api_key", "string", default="secret", secret=True)

    def test_parameter_to_dict_and_from_dict_round_trip(self) -> None:
        parameter = TemplateParameter(
            "regions",
            "list",
            required=False,
            default=["us", "eu"],
            description="Regions",
            validation={"min": 1, "max": 4, "item_type": "string"},
        )
        restored = TemplateParameter.from_dict(parameter.to_dict())
        self.assertEqual(restored, parameter)
        self.assertEqual(restored.default, ["us", "eu"])

    def test_coerce_int_rules(self) -> None:
        parameter = TemplateParameter("count", "int")
        self.assertEqual(coerce_parameter_value(parameter, 7), 7)
        self.assertEqual(coerce_parameter_value(parameter, " 7 "), 7)
        self.assertEqual(coerce_parameter_value(parameter, 7.0), 7)
        for invalid in (True, "7.0", 7.5, "abc", [], None):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TemplateValidationError):
                    coerce_parameter_value(parameter, invalid)

    def test_coerce_float_rules(self) -> None:
        parameter = TemplateParameter("ratio", "float")
        self.assertEqual(coerce_parameter_value(parameter, 2), 2.0)
        self.assertEqual(coerce_parameter_value(parameter, "1.25"), 1.25)
        for invalid in (True, "nan", float("inf"), math.nan, None):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TemplateValidationError):
                    coerce_parameter_value(parameter, invalid)

    def test_coerce_bool_rules(self) -> None:
        parameter = TemplateParameter("enabled", "bool")
        for raw in (True, "true", " YES ", "on", "1", 1):
            with self.subTest(raw=raw):
                self.assertIs(coerce_parameter_value(parameter, raw), True)
        for raw in (False, "false", "NO", "off", "0", 0):
            with self.subTest(raw=raw):
                self.assertIs(coerce_parameter_value(parameter, raw), False)
        for invalid in ("maybe", 2, [], None):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TemplateValidationError):
                    coerce_parameter_value(parameter, invalid)

    def test_coerce_string_and_no_coercion(self) -> None:
        parameter = TemplateParameter("label", "string")
        self.assertEqual(coerce_parameter_value(parameter, 123), "123")
        self.assertEqual(coerce_parameter_value(parameter, True), "True")
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, {"a": 1})
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, 123, coerce=False)

    def test_coerce_list_and_item_types(self) -> None:
        parameter = TemplateParameter(
            "ports", "list", validation={"item_type": "int"}
        )
        self.assertEqual(coerce_parameter_value(parameter, ("80", 443)), [80, 443])
        self.assertEqual(coerce_parameter_value(parameter, "[80, 443]"), [80, 443])
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, "not-json")
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, ["80", "bad"])

    def test_coerce_object_requires_string_keys_and_json_values(self) -> None:
        parameter = TemplateParameter("config", "object")
        self.assertEqual(
            coerce_parameter_value(parameter, '{"a": 1, "b": [true, null]}'),
            {"a": 1, "b": [True, None]},
        )
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, {1: "bad"})
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, {"bad": object()})

    def test_enum_coercion_matches_choice_types(self) -> None:
        parameter = TemplateParameter(
            "priority", "enum", validation={"choices": (1, 2, 3)}, default=2
        )
        self.assertEqual(coerce_parameter_value(parameter, "2"), 2)
        with self.assertRaises(TemplateValidationError):
            coerce_parameter_value(parameter, 4)

    def test_constraints_are_enforced_during_validation(self) -> None:
        parameter = TemplateParameter(
            "code",
            "string",
            validation={"pattern": r"^[A-Z]{2}$", "min": 2, "max": 2},
        )
        self.assertEqual(parameter.coerce_and_validate("US"), "US")
        for invalid in ("usa", "U1", "U"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TemplateValidationError):
                    parameter.coerce_and_validate(invalid)


class WorkflowTemplateModelTests(unittest.TestCase):
    def test_template_normalizes_metadata_and_timestamps(self) -> None:
        created = datetime(2026, 1, 2, 3, 4, 5)
        template = make_template(
            tags=[" Billing ", "billing", "", "API"],
            category=" Finance ",
            author=" Ada ",
            created=created,
            updated="2026-01-03T04:05:06Z",
        )

        self.assertEqual(template.tags, ("billing", "api"))
        self.assertEqual(template.category, "finance")
        self.assertEqual(template.author, "Ada")
        self.assertEqual(template.created, created.replace(tzinfo=timezone.utc))
        self.assertEqual(
            template.updated,
            datetime(2026, 1, 3, 4, 5, 6, tzinfo=timezone.utc),
        )

    def test_template_timestamps_default_and_reject_reversed_order(self) -> None:
        template = make_template()
        self.assertEqual(template.created.tzinfo, timezone.utc)
        self.assertEqual(template.updated, template.created)
        with self.assertRaises(TemplateValidationError):
            make_template(
                created=datetime(2026, 2, 1, tzinfo=timezone.utc),
                updated=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        with self.assertRaises(TemplateValidationError):
            make_template(created="not-a-date")

    def test_template_rejects_invalid_identity_and_versions(self) -> None:
        for template_id in ("", "has space", "../bad", "x" * 129, 4):
            with self.subTest(template_id=template_id):
                with self.assertRaises(TemplateValidationError):
                    make_template(template_id=template_id)  # type: ignore[arg-type]
        for version in ("", "v1.0.0", "1..0", "1.0.0-", "1.0.0+", "latest"):
            with self.subTest(version=version):
                with self.assertRaises(TemplateValidationError):
                    make_template(version=version)

    def test_template_version_helpers_order_semver_ish_versions(self) -> None:
        versions = [
            "1.0.0",
            "1.0.0-rc.1",
            "1.0.0-alpha",
            "1.0.0-beta.2",
            "1.0.0-beta.10",
            "0.9.0",
            "1.0",
            "1.0.0+build.5",
        ]
        ordered = sorted(versions, key=version_sort_key)
        self.assertEqual(
            ordered,
            [
                "0.9.0",
                "1.0.0-alpha",
                "1.0.0-beta.2",
                "1.0.0-beta.10",
                "1.0.0-rc.1",
                "1.0.0",
                "1.0",
                "1.0.0+build.5",
            ],
        )
        self.assertTrue(is_prerelease("2.0.0-rc.1+build"))
        self.assertFalse(is_prerelease("2.0.0+build"))

    def test_template_checksum_is_canonical_and_validated(self) -> None:
        first = make_template(definition={"b": 2, "a": 1})
        second = make_template(definition={"a": 1, "b": 2})
        self.assertEqual(first.checksum, second.checksum)
        expected = hashlib.sha256(
            b'{"a":1,"b":2}'
        ).hexdigest()
        self.assertEqual(first.checksum, expected)
        self.assertEqual(definition_checksum({"b": 2, "a": 1}), expected)
        self.assertEqual(canonical_json({"b": 2, "a": 1}), '{"a":1,"b":2}')
        with self.assertRaises(TemplateValidationError):
            make_template(checksum="0" * 64)
        round_trip = make_template(definition={"b": 2, "a": 1}, checksum=expected)
        self.assertEqual(round_trip.checksum, expected)

    def test_template_definition_must_be_json_like_and_bounded(self) -> None:
        with self.assertRaises(TemplateValidationError):
            make_template(definition=[])  # type: ignore[arg-type]
        with self.assertRaises(TemplateValidationError):
            make_template(definition={"bad": object()})
        with self.assertRaises(TemplateValidationError):
            make_template(definition={"bad": math.nan})
        with self.assertRaises(TemplateValidationError):
            make_template(definition={1: "bad"})  # type: ignore[dict-item]
        deeply_nested: dict[str, Any] = {}
        cursor = deeply_nested
        for _ in range(65):
            cursor["nested"] = {}
            cursor = cursor["nested"]
        with self.assertRaises(TemplateValidationError):
            make_template(definition=deeply_nested, parameters=[])

    def test_template_definition_tuple_and_nested_values_are_frozen(self) -> None:
        template = make_template(definition={"items": ("a", "b"), "config": {"x": [1]}})
        self.assertEqual(template.definition["items"], ["a", "b"])
        self.assertIsInstance(template.definition, dict)
        with self.assertRaises(TypeError):
            template.definition["new"] = 1  # type: ignore[index]
        with self.assertRaises(TypeError):
            template.definition["items"].append("c")  # type: ignore[union-attr]
        with self.assertRaises(TypeError):
            template.definition["config"]["x"].append(2)  # type: ignore[index]
        mutable = copy.deepcopy(template.definition)
        mutable["items"].append("c")
        self.assertEqual(template.definition["items"], ["a", "b"])

    def test_template_parameters_are_normalized_and_unique(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer"),
                TemplateParameter("count", "int", required=False, default=1),
            ],
            definition={"customer": "{{param.customer}}", "count": "{{param.count}}"},
        )
        self.assertEqual([item.name for item in template.parameters], ["customer", "count"])
        self.assertEqual(template.parameter_map["count"].default, 1)
        with self.assertRaises(TemplateValidationError):
            make_template(
                parameters=[TemplateParameter("x"), TemplateParameter("x")],
                definition={"x": "{{param.x}}"},
            )

    def test_template_accepts_parameter_mapping(self) -> None:
        template = make_template(
            parameters={
                "customer": {"type": "string"},
                "count": {"type": "int", "required": False, "default": 2},
            },  # type: ignore[arg-type]
            definition={"customer": "{{param.customer}}", "count": "{{param.count}}"},
        )
        self.assertEqual(template.parameter_map["count"].default, 2)
        with self.assertRaises(TemplateValidationError):
            make_template(
                parameters={"different": TemplateParameter("customer")},  # type: ignore[arg-type]
                definition={"customer": "{{param.customer}}"},
            )

    def test_unknown_and_malformed_placeholders_raise(self) -> None:
        for definition in (
            {"value": "{{param.missing}}"},
            {"nested": [{"value": "prefix {{ param.missing }} suffix"}]},
            {"value": "{{param.bad-name}}"},
            {"value": "{{param.}}"},
            {"value": "{{param.customer"},
        ):
            with self.subTest(definition=definition):
                with self.assertRaises(TemplatePlaceholderError):
                    make_template(definition=definition, parameters=[TemplateParameter("customer")])

    def test_non_parameter_mustache_tokens_are_preserved(self) -> None:
        template = make_template(
            definition={
                "credential": "{{credential:service.api_key}}",
                "expression": "{{ context.value }}",
                "customer": "{{param.customer}}",
            }
        )
        self.assertEqual(template.warnings, ())
        self.assertEqual(template.definition["credential"], "{{credential:service.api_key}}")

    def test_unused_parameters_produce_warnings_in_declaration_order(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer"),
                TemplateParameter("unused"),
                TemplateParameter("another"),
            ],
            definition={"customer": "{{param.customer}}"},
        )
        self.assertEqual(len(template.warnings), 2)
        self.assertIn("unused", template.warnings[0])
        self.assertIn("another", template.warnings[1])
        self.assertEqual(template.validation_warnings, template.warnings)

    def test_name_pattern_parameter_references_count_as_used(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer")],
            definition={"workflow": {"customer": "{{param.customer}}"}},
            name_pattern="{{param.customer}} invoice",
        )
        self.assertEqual(template.warnings, ())
        with self.assertRaises(TemplatePlaceholderError):
            make_template(name_pattern="{{param.missing}}")

    def test_template_to_dict_and_from_dict_round_trip(self) -> None:
        template = make_template(
            tags=["billing"],
            category="finance",
            author="Ada",
            description="Creates invoices",
            deprecated=True,
            draft=True,
            name_pattern="{{param.customer}} invoice",
            parameters=[
                TemplateParameter(
                    "customer",
                    "string",
                    validation={"pattern": r"^[a-z]+$"},
                )
            ],
        )
        data = template.to_dict()
        restored = WorkflowTemplate.from_dict(data)
        self.assertEqual(restored, template)
        self.assertEqual(restored.checksum, template.checksum)
        self.assertEqual(restored.warnings, template.warnings)

    def test_template_is_frozen_and_metadata_validation_rejects_bad_values(self) -> None:
        template = make_template()
        with self.assertRaises(Exception):
            template.name = "Changed"  # type: ignore[misc]
        for kwargs in (
            {"tags": "billing"},
            {"tags": [1]},
            {"category": ""},
            {"author": 1},
            {"deprecated": 1},
            {"draft": "no"},
            {"name_pattern": 3},
            {"description": "bad\x00text"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TemplateValidationError):
                    make_template(**kwargs)

    def test_template_keys_are_stable_with_build_metadata(self) -> None:
        self.assertEqual(
            version_sort_key("1.2.3+build.1"),
            version_sort_key("1.2.3+build.2"),
        )
        self.assertGreater(version_sort_key("2.0.0"), version_sort_key("2.0.0-rc.1"))
        self.assertGreater(version_sort_key("1.0.0-beta.10"), version_sort_key("1.0.0-beta.2"))


if __name__ == "__main__":
    unittest.main()

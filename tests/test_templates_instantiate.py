"""Tests for workflow template instantiation and reporting."""

from __future__ import annotations

import copy
import unittest
from typing import Any

from flowforge.templates import (
    InstantiationError,
    InstantiationLimitError,
    InstantiationOptions,
    InstantiationResult,
    InstantiationValidationError,
    MissingParameterError,
    ParameterValidationError,
    ParameterValidation,
    TemplateParameter,
    TemplatePlaceholderError,
    TemplateValidationError,
    WorkflowTemplate,
    definition_checksum,
    instantiate,
    instantiate_definition,
)


def make_template(
    *,
    parameters: list[TemplateParameter] | None = None,
    definition: dict[str, Any] | None = None,
    name: str = "Invoice Template",
    name_pattern: str | None = None,
    deprecated: bool = False,
    template_id: str = "invoice",
    version: str = "1.0.0",
    tags: list[str] | None = None,
) -> WorkflowTemplate:
    resolved_parameters = (
        [TemplateParameter("customer", "string")] if parameters is None else parameters
    )
    resolved_definition = (
        {"workflow": {"customer": "{{param.customer}}"}}
        if definition is None
        else definition
    )
    return WorkflowTemplate(
        template_id=template_id,
        name=name,
        version=version,
        definition=resolved_definition,
        parameters=resolved_parameters,
        name_pattern=name_pattern,
        deprecated=deprecated,
        tags=["test"] if tags is None else tags,
    )


class InstantiationValueTests(unittest.TestCase):
    def test_missing_required_parameter_raises_typed_error(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={"customer": "{{param.customer}}"},
        )

        with self.assertRaises(MissingParameterError) as caught:
            instantiate(template, {})

        self.assertIsInstance(caught.exception, ParameterValidationError)
        self.assertIsInstance(caught.exception, InstantiationError)
        self.assertEqual(caught.exception.parameter, "customer")
        self.assertEqual(caught.exception.code, "TEMPLATE_PARAMETER_MISSING")

    def test_unknown_value_key_is_rejected(self) -> None:
        template = make_template(parameters=[], definition={"constant": True})
        with self.assertRaises(ParameterValidationError) as caught:
            instantiate(template, {"extra": "unexpected"})
        self.assertEqual(caught.exception.parameter, "extra")
        self.assertEqual(caught.exception.reason, "unknown_parameter")

    def test_values_must_be_a_mapping(self) -> None:
        template = make_template(parameters=[], definition={"constant": True})
        for values in (["customer"], "customer", 42):
            with self.subTest(values=values):
                with self.assertRaises(InstantiationValidationError):
                    instantiate(template, values)  # type: ignore[arg-type]

    def test_defaults_apply_and_optional_missing_parameters_resolve_to_none(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer", "string"),
                TemplateParameter("count", "int", required=False, default=3),
                TemplateParameter("note", "string", required=False),
            ],
            definition={
                "customer": "{{param.customer}}",
                "count": "{{param.count}}",
                "note": "{{param.note}}",
            },
        )

        result = instantiate(template, {"customer": "Acme"})

        self.assertEqual(
            result.definition,
            {"customer": "Acme", "count": 3, "note": None},
        )
        self.assertEqual(
            dict(result.resolved_parameters),
            {"customer": "Acme", "count": 3, "note": None},
        )

    def test_provided_values_override_defaults_and_none_uses_default(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("count", "int", required=False, default=3)],
            definition={"count": "{{param.count}}"},
        )
        self.assertEqual(instantiate(template, {"count": "8"}).definition["count"], 8)
        self.assertEqual(instantiate(template, {"count": None}).definition["count"], 3)

    def test_primitive_coercion_and_validation(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("count", "int", validation={"min": 1, "max": 10}),
                TemplateParameter("ratio", "float"),
                TemplateParameter("enabled", "bool"),
                TemplateParameter("label", "string"),
            ],
            definition={
                "count": "{{param.count}}",
                "ratio": "{{param.ratio}}",
                "enabled": "{{param.enabled}}",
                "label": "{{param.label}}",
            },
        )

        result = instantiate(
            template,
            {"count": "5", "ratio": "2.5", "enabled": "yes", "label": 123},
        )

        self.assertEqual(
            result.definition,
            {"count": 5, "ratio": 2.5, "enabled": True, "label": "123"},
        )

    def test_coercion_can_be_disabled(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("count", "int")],
            definition={"count": "{{param.count}}"},
        )
        with self.assertRaises(ParameterValidationError):
            instantiate(template, {"count": "5"}, InstantiationOptions(coerce=False))
        self.assertEqual(
            instantiate(
                template,
                {"count": 5},
                InstantiationOptions(coerce=False),
            ).definition["count"],
            5,
        )

    def test_nested_parameter_constraints_are_enforced(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("slug", "string", validation={"pattern": r"^[a-z]+$"}),
                TemplateParameter(
                    "ports",
                    "list",
                    validation={"min": 1, "max": 2, "item_type": "int"},
                ),
                TemplateParameter("mode", "enum", validation={"choices": ["fast", "safe"]}),
            ],
            definition={
                "slug": "{{param.slug}}",
                "ports": "{{param.ports}}",
                "mode": "{{param.mode}}",
            },
        )
        result = instantiate(
            template,
            {"slug": "orders", "ports": ["80", 443], "mode": "safe"},
        )
        self.assertEqual(result.definition, {"slug": "orders", "ports": [80, 443], "mode": "safe"})

        for values in (
            {"slug": "Bad Slug", "ports": [80], "mode": "safe"},
            {"slug": "orders", "ports": [], "mode": "safe"},
            {"slug": "orders", "ports": [80], "mode": "turbo"},
        ):
            with self.subTest(values=values):
                with self.assertRaises(ParameterValidationError):
                    instantiate(template, values)

    def test_list_and_object_json_coercion(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("items", "list", validation={"item_type": "int"}),
                TemplateParameter("settings", "object"),
            ],
            definition={"items": "{{param.items}}", "settings": "{{param.settings}}"},
        )
        result = instantiate(
            template,
            {"items": "[1, 2]", "settings": '{"b": 2, "a": 1}'},
        )
        self.assertEqual(result.definition, {"items": [1, 2], "settings": {"b": 2, "a": 1}})

    def test_defaults_and_values_are_isolated_between_instantiations(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("items", "list", required=False, default=["a"])],
            definition={"items": "{{param.items}}"},
        )
        first = instantiate(template, {})
        second = instantiate(template, {})
        first["items"].append("mutated")

        self.assertEqual(first["items"], ["a", "mutated"])
        self.assertEqual(second["items"], ["a"])
        self.assertEqual(template.parameters[0].default, ["a"])

    def test_cyclic_input_value_is_rejected(self) -> None:
        cyclic: list[Any] = []
        cyclic.append(cyclic)
        template = make_template(
            parameters=[TemplateParameter("items", "list")],
            definition={"items": "{{param.items}}"},
        )
        with self.assertRaises(InstantiationError):
            instantiate(template, {"items": cyclic})


class PlaceholderSubstitutionTests(unittest.TestCase):
    def test_whole_string_placeholder_preserves_native_types(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("count", "int"),
                TemplateParameter("flag", "bool"),
                TemplateParameter("items", "list"),
                TemplateParameter("settings", "object"),
                TemplateParameter("missing", "string", required=False),
            ],
            definition={
                "count": "{{param.count}}",
                "flag": "{{ param.flag }}",
                "items": "{{param.items}}",
                "settings": "{{param.settings}}",
                "missing": "{{param.missing}}",
            },
        )
        result = instantiate(
            template,
            {
                "count": "4",
                "flag": "true",
                "items": [1, 2],
                "settings": {"a": 1},
            },
        )
        self.assertEqual(
            result.definition,
            {
                "count": 4,
                "flag": True,
                "items": [1, 2],
                "settings": {"a": 1},
                "missing": None,
            },
        )
        self.assertIsInstance(result.definition["count"], int)
        self.assertIsInstance(result.definition["flag"], bool)
        self.assertIsInstance(result.definition["items"], list)
        self.assertIsInstance(result.definition["settings"], dict)

    def test_embedded_placeholders_stringify_values(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("name", "string"),
                TemplateParameter("count", "int"),
                TemplateParameter("flag", "bool"),
                TemplateParameter("missing", "string", required=False),
                TemplateParameter("settings", "object"),
                TemplateParameter("items", "list"),
            ],
            definition={
                "line": "{{param.name}}={{param.count}} {{param.flag}} {{param.missing}}",
                "settings": "config={{param.settings}}",
                "items": "items={{param.items}}",
            },
        )
        result = instantiate(
            template,
            {
                "name": "Widgets",
                "count": "4",
                "flag": "TRUE",
                "settings": {"b": 2, "a": 1},
                "items": [1, 2],
            },
        )
        self.assertEqual(
            result.definition,
            {
                "line": "Widgets=4 true null",
                "settings": 'config={"a":1,"b":2}',
                "items": "items=[1,2]",
            },
        )

    def test_outer_whitespace_makes_a_placeholder_embedded(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("count", "int")],
            definition={"value": " {{param.count}} "},
        )
        result = instantiate(template, {"count": 5})
        self.assertEqual(result.definition["value"], " 5 ")

    def test_multiple_placeholders_in_one_string(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("first", "string"),
                TemplateParameter("second", "int"),
            ],
            definition={"message": "{{param.first}}-{{param.first}}-{{param.second}}"},
        )
        result = instantiate(template, {"first": "a", "second": 2})
        self.assertEqual(result.definition["message"], "a-a-2")

    def test_nested_dict_and_list_traversal(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer", "string"),
                TemplateParameter("count", "int"),
            ],
            definition={
                "workflow": {
                    "name": "{{param.customer}}",
                    "steps": [
                        {"kind": "create", "count": "{{param.count}}"},
                        {"labels": ["{{param.customer}}", 7]},
                    ],
                }
            },
        )
        result = instantiate(template, {"customer": "Acme", "count": "2"})
        self.assertEqual(
            result.definition,
            {
                "workflow": {
                    "name": "Acme",
                    "steps": [
                        {"kind": "create", "count": 2},
                        {"labels": ["Acme", 7]},
                    ],
                }
            },
        )
        self.assertIsInstance(result.definition["workflow"], dict)
        self.assertIsInstance(result.definition["workflow"]["steps"], list)

    def test_static_credential_and_expression_tokens_are_untouched(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={
                "customer": "{{param.customer}}",
                "credential": "{{credential:service.api_key}}",
                "expression": "{{context.value}}",
            },
        )
        result = instantiate(template, {"customer": "Acme"})
        self.assertEqual(result.definition["credential"], "{{credential:service.api_key}}")
        self.assertEqual(result.definition["expression"], "{{context.value}}")

    def test_whole_placeholder_returns_independent_copies(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("settings", "object")],
            definition={
                "first": "{{param.settings}}",
                "second": "{{param.settings}}",
            },
        )
        result = instantiate(template, {"settings": {"nested": {"value": 1}}})
        result["first"]["nested"]["value"] = 9
        self.assertEqual(result["first"]["nested"]["value"], 9)
        self.assertEqual(result["second"]["nested"]["value"], 1)


class SecretParameterTests(unittest.TestCase):
    def test_raw_secret_is_replaced_with_default_credential_reference(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("api_key", "string", secret=True)],
            definition={"api_key": "{{param.api_key}}"},
        )
        result = instantiate(template, {"api_key": "super-secret-value"})

        expected = "{{credential:flowforge_template_invoice.api_key}}"
        self.assertEqual(result.definition["api_key"], expected)
        self.assertEqual(result.resolved_parameters["api_key"], expected)
        self.assertNotIn("super-secret-value", repr(result))
        self.assertNotIn("super-secret-value", repr(result.report()))
        self.assertNotIn("super-secret-value", repr(result.warnings))

    def test_secret_can_use_a_custom_credential_name(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("token", "string", secret=True)],
            definition={"token": "{{param.token}}"},
        )
        result = instantiate(
            template,
            {"token": "raw-token"},
            InstantiationOptions(secret_credential_name="prod_credentials"),
        )
        self.assertEqual(
            result.definition["token"],
            "{{credential:prod_credentials.token}}",
        )

    def test_existing_credential_reference_is_preserved_and_normalized(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("api_key", "string", secret=True)],
            definition={"api_key": "{{param.api_key}}"},
        )
        result = instantiate(
            template,
            {"api_key": "{{ credential:prod.api_key }}"},
        )
        self.assertEqual(result.definition["api_key"], "{{credential:prod.api_key}}")
        result_short = instantiate(template, {"api_key": "credential:prod.api_key"})
        self.assertEqual(result_short.definition["api_key"], "{{credential:prod.api_key}}")

    def test_secret_embedded_placeholder_only_embeds_reference(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("api_key", "string", secret=True)],
            definition={"header": "Bearer {{param.api_key}}"},
        )
        result = instantiate(template, {"api_key": "do-not-leak"})
        self.assertEqual(
            result.definition["header"],
            "Bearer {{credential:flowforge_template_invoice.api_key}}",
        )
        self.assertNotIn("do-not-leak", repr(result))

    def test_malformed_secret_credential_reference_is_rejected_without_leaking(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("api_key", "string", secret=True)],
            definition={"api_key": "{{param.api_key}}"},
        )
        with self.assertRaises(ParameterValidationError) as caught:
            instantiate(template, {"api_key": "{{credential:missing_field}}"})
        self.assertEqual(caught.exception.parameter, "api_key")
        self.assertNotIn("missing_field", str(caught.exception))
        self.assertNotIn("missing_field", repr(caught.exception.details))

    def test_secret_is_never_present_in_dry_run_report(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("password", "string", secret=True)],
            definition={"password": "{{param.password}}"},
        )
        options = InstantiationOptions(
            dry_run=True,
            secret_credential_name="template_secrets",
        )
        result = instantiate(template, {"password": "hunter2"}, options)
        report = result.report()
        self.assertNotIn("hunter2", repr(report))
        self.assertEqual(
            report["resolved_parameters"]["password"],
            "{{credential:template_secrets.password}}",
        )


class NamePatternTests(unittest.TestCase):
    def test_default_generated_name_uses_template_name(self) -> None:
        template = make_template(parameters=[], definition={"constant": 1})
        self.assertEqual(instantiate(template).name, "Invoice Template")

    def test_template_name_pattern_uses_template_and_parameter_values(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={"customer": "{{param.customer}}"},
            name_pattern="{{template.name}} for {{param.customer}} ({{template.version}})",
        )
        result = instantiate(template, {"customer": "Acme"})
        self.assertEqual(result.name, "Invoice Template for Acme (1.0.0)")

    def test_options_name_pattern_and_explicit_name_override(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={"customer": "{{param.customer}}"},
            name_pattern="Template default {{param.customer}}",
        )
        patterned = instantiate(
            template,
            {"customer": "Acme"},
            InstantiationOptions(name_pattern="{{template.id}}/{{param.customer}}"),
        )
        self.assertEqual(patterned.name, "invoice/Acme")
        explicit = instantiate(
            template,
            {"customer": "Acme"},
            InstantiationOptions(name="Exact workflow name"),
        )
        self.assertEqual(explicit.name, "Exact workflow name")

    def test_invalid_or_blank_generated_names_raise(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={"customer": "{{param.customer}}"},
        )
        with self.assertRaises(InstantiationValidationError):
            instantiate(
                template,
                {"customer": "   "},
                InstantiationOptions(name_pattern="{{param.customer}}"),
            )
        with self.assertRaises(TemplateValidationError):
            InstantiationOptions(name="bad\nname")
        with self.assertRaises(TemplateValidationError):
            InstantiationOptions(name="x" * 201)

    def test_unknown_parameter_in_options_name_pattern_raises(self) -> None:
        template = make_template(parameters=[], definition={"constant": 1})
        with self.assertRaises(TemplatePlaceholderError):
            instantiate(
                template,
                {},
                InstantiationOptions(name_pattern="{{param.unknown}}"),
            )
        with self.assertRaises(TemplatePlaceholderError):
            instantiate(
                template,
                {},
                InstantiationOptions(name_pattern="{{template.unknown}}"),
            )


class ResultReportAndLimitTests(unittest.TestCase):
    def test_result_is_a_dict_with_metadata_and_matching_checksum(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("customer", "string")],
            definition={"customer": "{{param.customer}}", "enabled": True},
        )
        result = instantiate(template, {"customer": "Acme"})

        self.assertIsInstance(result, dict)
        self.assertIsInstance(result, InstantiationResult)
        self.assertEqual(result["customer"], "Acme")
        self.assertEqual(result.name, "Invoice Template")
        self.assertEqual(result.template_id, "invoice")
        self.assertEqual(result.version, "1.0.0")
        self.assertEqual(result.checksum, definition_checksum(result))
        self.assertEqual(result.definition, {"customer": "Acme", "enabled": True})
        self.assertFalse(result.dry_run)

    def test_definition_property_is_an_independent_mutable_copy(self) -> None:
        template = make_template(parameters=[], definition={"nested": {"value": 1}})
        result = instantiate(template)
        copied = result.definition
        copied["nested"]["value"] = 99
        self.assertEqual(result["nested"]["value"], 1)
        result["nested"]["value"] = 7
        self.assertEqual(result.definition["nested"]["value"], 7)

    def test_resolved_parameters_and_warnings_are_read_only(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer", "string"),
                TemplateParameter("unused", "string", required=False),
            ],
            definition={"customer": "{{param.customer}}"},
        )
        result = instantiate(template, {"customer": "Acme"})
        with self.assertRaises(TypeError):
            result.resolved_parameters["customer"] = "Changed"  # type: ignore[index]
        self.assertIsInstance(result.warnings, tuple)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("unused", result.warnings[0])

    def test_deprecated_template_warning_is_included(self) -> None:
        template = make_template(
            parameters=[],
            definition={"constant": 1},
            deprecated=True,
        )
        result = instantiate(template)
        self.assertTrue(any("deprecated" in warning.lower() for warning in result.warnings))

    def test_dry_run_report_contains_all_diagnostic_fields(self) -> None:
        template = make_template(
            parameters=[
                TemplateParameter("customer", "string"),
                TemplateParameter("unused", "string", required=False),
            ],
            definition={"customer": "{{param.customer}}"},
        )
        result = instantiate(template, {"customer": "Acme"}, InstantiationOptions(dry_run=True))
        report = result.report()

        self.assertTrue(result.dry_run)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["template_id"], "invoice")
        self.assertEqual(report["version"], "1.0.0")
        self.assertEqual(report["name"], "Invoice Template")
        self.assertEqual(report["checksum"], result.checksum)
        self.assertEqual(report["resolved_parameters"]["customer"], "Acme")
        self.assertEqual(report["definition"], result.definition)
        self.assertEqual(report["warnings"], list(result.warnings))
        self.assertEqual(report["warnings"][0], result.warnings[0])

    def test_instantiate_definition_returns_a_plain_dict_copy(self) -> None:
        template = make_template(parameters=[], definition={"value": 1})
        result = instantiate(template)
        plain = instantiate_definition(template)
        self.assertIs(type(plain), dict)
        self.assertEqual(plain, {"value": 1})
        self.assertEqual(plain, result.definition)
        plain["value"] = 2
        self.assertEqual(result["value"], 1)

    def test_max_depth_is_enforced_during_substitution(self) -> None:
        template = make_template(
            parameters=[],
            definition={"a": {"b": {"c": 1}}},
        )
        self.assertEqual(
            instantiate(template, options=InstantiationOptions(max_depth=2)).definition,
            {"a": {"b": {"c": 1}}},
        )
        with self.assertRaises(InstantiationLimitError) as caught:
            instantiate(template, options=InstantiationOptions(max_depth=1))
        self.assertEqual(caught.exception.limit, "max_depth")

    def test_max_nodes_is_enforced(self) -> None:
        template = make_template(parameters=[], definition={"items": [1, 2, 3]})
        self.assertEqual(
            len(instantiate(template, options=InstantiationOptions(max_nodes=5))),
            1,
        )
        with self.assertRaises(InstantiationLimitError) as caught:
            instantiate(template, options=InstantiationOptions(max_nodes=4))
        self.assertEqual(caught.exception.limit, "max_nodes")

    def test_max_string_length_and_output_bytes_are_enforced(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("value", "string")],
            definition={"value": "{{param.value}}"},
        )
        with self.assertRaises(InstantiationLimitError) as string_error:
            instantiate(
                template,
                {"value": "x" * 20},
                InstantiationOptions(max_string_length=10),
            )
        self.assertEqual(string_error.exception.limit, "max_string_length")

        with self.assertRaises(InstantiationLimitError) as bytes_error:
            instantiate(
                template,
                {"value": "x" * 20},
                InstantiationOptions(max_output_bytes=10),
            )
        self.assertEqual(bytes_error.exception.limit, "max_output_bytes")

    def test_options_validation_rejects_bad_limits_and_identifiers(self) -> None:
        invalid_options = [
            {"coerce": "yes"},
            {"dry_run": 1},
            {"max_depth": 0},
            {"max_depth": True},
            {"max_depth": 257},
            {"max_nodes": -1},
            {"max_string_length": 0},
            {"max_output_bytes": "100"},
            {"name": ""},
            {"name": "bad\nname"},
            {"name_pattern": ""},
            {"secret_credential_name": "bad name"},
        ]
        for kwargs in invalid_options:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TemplateValidationError):
                    InstantiationOptions(**kwargs)  # type: ignore[arg-type]

    def test_options_accept_a_mapping(self) -> None:
        template = make_template(
            parameters=[TemplateParameter("count", "int")],
            definition={"count": "{{param.count}}"},
        )
        coerced = instantiate(template, {"count": "3"}, {"coerce": True})  # type: ignore[arg-type]
        strict = instantiate(template, {"count": 3}, {"coerce": False})  # type: ignore[arg-type]
        self.assertEqual(coerced["count"], 3)
        self.assertEqual(strict["count"], 3)

    def test_complex_end_to_end_instantiation(self) -> None:
        template = make_template(
            template_id="release.pipeline",
            version="2.1.0-rc.2",
            name="Release Pipeline",
            parameters=[
                TemplateParameter("service", "string", validation={"pattern": r"^[a-z-]+$"}),
                TemplateParameter("replicas", "int", default=2, validation={"min": 1, "max": 5}),
                TemplateParameter("regions", "list", default=["us"], validation={"item_type": "string"}),
                TemplateParameter("dry_run", "bool", required=False, default=False),
                TemplateParameter("token", "string", secret=True),
            ],
            definition={
                "name": "Deploy {{param.service}}",
                "replicas": "{{param.replicas}}",
                "regions": "{{param.regions}}",
                "dry_run": "{{param.dry_run}}",
                "token": "{{param.token}}",
                "metadata": {
                    "summary": "{{param.service}} to {{param.regions}}",
                    "immutable": [1, {"nested": "{{param.replicas}}"}],
                },
            },
            name_pattern="{{template.name}} {{param.service}}",
        )

        result = instantiate(
            template,
            {
                "service": "billing-api",
                "replicas": "3",
                "regions": '["us", "eu"]',
                "dry_run": "false",
                "token": "raw-release-token",
            },
            InstantiationOptions(dry_run=True, secret_credential_name="release_credentials"),
        )

        self.assertEqual(result.name, "Release Pipeline billing-api")
        self.assertEqual(
            result.definition,
            {
                "name": "Deploy billing-api",
                "replicas": 3,
                "regions": ["us", "eu"],
                "dry_run": False,
                "token": "{{credential:release_credentials.token}}",
                "metadata": {
                    "summary": 'billing-api to ["us","eu"]',
                    "immutable": [1, {"nested": 3}],
                },
            },
        )
        self.assertTrue(result.dry_run)
        self.assertNotIn("raw-release-token", repr(result.report()))
        self.assertEqual(result.checksum, definition_checksum(result))


if __name__ == "__main__":
    unittest.main()

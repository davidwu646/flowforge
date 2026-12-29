"""Tests for typed plugin configuration support."""

from __future__ import annotations

import unittest

from flowforge.plugins import (
    CONFIG_FIELD_TYPES,
    SECRET_MASK,
    ConfigField,
    PluginConfigError,
    PluginConfigMissingError,
    PluginConfigSchema,
    PluginConfigSchemaError,
    PluginError,
    ResolvedPluginConfig,
    from_env,
)


class PluginConfigTests(unittest.TestCase):
    def test_valid_configuration_and_defaults(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("port", "integer", default=8080),
                ConfigField("ratio", "number", default=0.5),
                ConfigField("enabled", "boolean", default=True),
                ConfigField("tags", "string_list", default=["default"]),
                ConfigField("note", "string"),
            ]
        )

        resolved = schema.validate(
            {
                "host": "localhost",
                "ratio": 2,
                "enabled": False,
                "tags": ["a", "b"],
            }
        )

        self.assertEqual(resolved.require("host"), "localhost")
        self.assertEqual(resolved.get("port"), 8080)
        self.assertEqual(resolved.get("ratio"), 2)
        self.assertIs(resolved.get("enabled"), False)
        self.assertEqual(resolved.get("tags"), ["a", "b"])
        self.assertNotIn("note", resolved)
        self.assertIsNone(resolved.get("note"))
        self.assertEqual(resolved.get("note", "fallback"), "fallback")
        self.assertEqual(
            resolved.as_dict(),
            {
                "host": "localhost",
                "port": 8080,
                "ratio": 2,
                "enabled": False,
                "tags": ["a", "b"],
            },
        )

    def test_unknown_missing_and_invalid_values_are_aggregated(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("port", "integer"),
            ]
        )

        with self.assertRaises(PluginConfigError) as context:
            schema.validate({"unknown": True, "port": "not-an-integer"})

        error = context.exception
        self.assertIsInstance(error, PluginError)
        self.assertIsInstance(error, ValueError)
        self.assertEqual(
            {field_error.field for field_error in error.errors},
            {"unknown", "host", "port"},
        )
        self.assertIsInstance(error.details["errors"], list)
        self.assertEqual(error.details["errors"][0]["field"], "unknown")
        self.assertEqual(error.errors[0].to_dict()["reason"], "unknown_field")

    def test_integer_and_number_reject_booleans(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("count", "integer"),
                ConfigField("ratio", "number"),
                ConfigField("enabled", "boolean"),
            ]
        )

        with self.assertRaises(PluginConfigError) as context:
            schema.validate(
                {
                    "count": True,
                    "ratio": False,
                    "enabled": 1,
                }
            )

        self.assertEqual(
            {field_error.field for field_error in context.exception.errors},
            {"count", "ratio", "enabled"},
        )
        self.assertTrue(
            all(
                field_error.reason == "invalid_type"
                for field_error in context.exception.errors
            )
        )

    def test_integer_is_accepted_as_number_but_float_is_not_integer(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("count", "integer"),
                ConfigField("ratio", "number"),
            ]
        )

        resolved = schema.validate({"count": 3, "ratio": 9})
        self.assertEqual(resolved.get("count"), 3)
        self.assertEqual(resolved.get("ratio"), 9)
        self.assertIsInstance(resolved.get("ratio"), int)

        float_resolved = schema.validate({"count": 3, "ratio": 2.5})
        self.assertEqual(float_resolved.get("ratio"), 2.5)

        with self.assertRaises(PluginConfigError) as context:
            schema.validate({"count": 3.0, "ratio": 2.5})

        self.assertEqual(
            [field_error.field for field_error in context.exception.errors],
            ["count"],
        )
        self.assertEqual(context.exception.errors[0].reason, "invalid_type")

    def test_string_list_requires_list_of_strings_and_returns_copies(self) -> None:
        schema = PluginConfigSchema([ConfigField("tags", "string_list")])
        resolved = schema.validate({"tags": ["alpha", "beta"]})

        self.assertEqual(resolved.get("tags"), ["alpha", "beta"])
        returned = resolved.get("tags")
        returned.append("mutated")
        self.assertEqual(resolved.get("tags"), ["alpha", "beta"])

        as_dict = resolved.as_dict()
        as_dict["tags"].append("also-mutated")
        self.assertEqual(resolved.get("tags"), ["alpha", "beta"])

        for invalid_value in ("alpha,beta", ["alpha", 2]):
            with self.subTest(invalid_value=invalid_value):
                with self.assertRaises(PluginConfigError) as context:
                    schema.validate({"tags": invalid_value})
                self.assertEqual(context.exception.errors[0].field, "tags")
                self.assertEqual(
                    context.exception.errors[0].reason,
                    "invalid_type",
                )

    def test_numeric_min_and_max_constraints(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("retries", "integer", min=0, max=3),
                ConfigField("ratio", "number", min=0.0, max=1.0),
            ]
        )

        resolved = schema.validate({"retries": 3, "ratio": 0.0})
        self.assertEqual(resolved.get("retries"), 3)
        self.assertEqual(resolved.get("ratio"), 0.0)

        with self.assertRaises(PluginConfigError) as context:
            schema.validate({"retries": -1, "ratio": 1.5})

        self.assertEqual(
            {field_error.reason for field_error in context.exception.errors},
            {"min", "max"},
        )

    def test_string_choices_and_max_length(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("mode", "string", choices=["dev", "prod"]),
                ConfigField("code", "string", max_length=4),
            ]
        )

        resolved = schema.validate({"mode": "prod", "code": "abcd"})
        self.assertEqual(resolved.get("mode"), "prod")
        self.assertEqual(resolved.get("code"), "abcd")

        with self.assertRaises(PluginConfigError) as context:
            schema.validate({"mode": "stage", "code": "abcde"})

        reasons = {
            field_error.field: field_error.reason
            for field_error in context.exception.errors
        }
        self.assertEqual(reasons, {"mode": "choices", "code": "max_length"})

    def test_explicit_none_is_invalid_instead_of_using_default(self) -> None:
        schema = PluginConfigSchema(
            [ConfigField("port", "integer", default=8080)]
        )

        with self.assertRaises(PluginConfigError) as context:
            schema.validate({"port": None})

        self.assertEqual(context.exception.errors[0].field, "port")
        self.assertEqual(context.exception.errors[0].reason, "invalid_type")

    def test_invalid_schema_declarations_raise_on_construction(self) -> None:
        fields = [
            ConfigField("duplicate", "string"),
            ConfigField("duplicate", "integer"),
            ConfigField("bad_default", "integer", default="nope"),
            ConfigField("bad_range", "number", min=5, max=1),
            ConfigField(
                "secret_choices",
                "string",
                secret=True,
                choices=["a", "b"],
            ),
            ConfigField("bad_type", "object"),  # type: ignore[arg-type]
        ]

        with self.assertRaises(PluginConfigSchemaError) as context:
            PluginConfigSchema(fields)

        self.assertIsInstance(context.exception, PluginError)
        reasons = {error.reason for error in context.exception.errors}
        self.assertTrue(
            {
                "duplicate_field",
                "invalid_default",
                "invalid_range",
                "secret_choices_conflict",
                "invalid_type",
            }.issubset(reasons)
        )

    def test_schema_rejects_constraint_and_default_mismatches(self) -> None:
        fields = [
            ConfigField("count", "integer", min="0"),  # type: ignore[arg-type]
            ConfigField("ratio", "number", min=0, max=10, default=20),
            ConfigField("mode", "string", choices=["dev"], default="prod"),
            ConfigField("code", "string", max_length=3, default="long"),
            ConfigField("flag", "boolean", max_length=2),
            ConfigField("required_default", "string", required=True, default="x"),
            ConfigField("negative_length", "string", max_length=-1),
            ConfigField("non_string_choices", "integer", choices=[1, 2]),
        ]

        with self.assertRaises(PluginConfigSchemaError) as context:
            PluginConfigSchema(fields)

        fields_with_errors = {
            error.field for error in context.exception.errors
        }
        self.assertTrue(
            {
                "count",
                "ratio",
                "mode",
                "code",
                "flag",
                "required_default",
                "negative_length",
                "non_string_choices",
            }.issubset(fields_with_errors)
        )

    def test_schema_rejects_non_field_entries(self) -> None:
        with self.assertRaises(PluginConfigSchemaError) as context:
            PluginConfigSchema([{"name": "not-a-field"}])  # type: ignore[list-item]

        self.assertEqual(context.exception.errors[0].field, "fields[0]")
        self.assertEqual(context.exception.errors[0].reason, "invalid_type")

    def test_resolved_config_is_immutable_and_supports_get_and_require(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("port", "integer", default=8080),
            ]
        )
        resolved = schema.validate({"host": "localhost"})

        self.assertEqual(resolved["host"], "localhost")
        self.assertEqual(resolved.get("missing"), None)
        with self.assertRaises(PluginConfigMissingError) as context:
            resolved.require("missing")
        self.assertIsInstance(context.exception, PluginConfigError)
        self.assertIsInstance(context.exception, KeyError)

        with self.assertRaises(AttributeError):
            resolved._values = {}  # type: ignore[misc]
        with self.assertRaises(AttributeError):
            resolved.new_attribute = "value"  # type: ignore[attr-defined]

    def test_secret_fields_are_masked_by_default(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("api_key", "string", required=True, secret=True),
                ConfigField(
                    "password",
                    "string",
                    default="hunter2",
                    secret=True,
                ),
                ConfigField("region", "string", default="us-east"),
                ConfigField("tokens", "string_list", secret=True),
            ]
        )
        resolved = schema.validate(
            {"api_key": "top-secret", "tokens": ["token-one", "token-two"]}
        )

        self.assertEqual(
            resolved.as_dict(),
            {
                "api_key": SECRET_MASK,
                "password": SECRET_MASK,
                "region": "us-east",
                "tokens": SECRET_MASK,
            },
        )
        unmasked = resolved.as_dict(include_secrets=True)
        self.assertEqual(unmasked["api_key"], "top-secret")
        self.assertEqual(unmasked["tokens"], ["token-one", "token-two"])

        rendered = repr(resolved)
        for secret in ("top-secret", "hunter2", "token-one", "token-two"):
            self.assertNotIn(secret, rendered)
        self.assertIn(SECRET_MASK, rendered)

    def test_from_env_parses_all_supported_types(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("endpoint", "string", required=True),
                ConfigField("port", "integer", required=True),
                ConfigField("ratio", "number", required=True),
                ConfigField("debug", "boolean", required=True),
                ConfigField("features", "string_list", required=True),
            ]
        )
        environment = {
            "APP_ENDPOINT": "https://example.test",
            "APP_PORT": "8443",
            "APP_RATIO": "1.25",
            "APP_DEBUG": "Yes",
            "APP_FEATURES": "alpha, beta,gamma",
        }

        resolved = from_env(schema, "APP", environment)

        self.assertEqual(resolved.get("endpoint"), "https://example.test")
        self.assertEqual(resolved.get("port"), 8443)
        self.assertIsInstance(resolved.get("port"), int)
        self.assertEqual(resolved.get("ratio"), 1.25)
        self.assertIs(resolved.get("debug"), True)
        self.assertEqual(resolved.get("features"), ["alpha", "beta", "gamma"])

    def test_from_env_boolean_variants(self) -> None:
        schema = PluginConfigSchema(
            [ConfigField("flag", "boolean", required=True)]
        )

        cases = {
            "true": True,
            "FALSE": False,
            "1": True,
            "0": False,
            "yes": True,
            "No": False,
        }
        for raw_value, expected in cases.items():
            with self.subTest(raw_value=raw_value):
                resolved = from_env(
                    schema,
                    "APP",
                    {"APP_FLAG": raw_value},
                )
                self.assertIs(resolved.get("flag"), expected)

        with self.assertRaises(PluginConfigError) as context:
            from_env(schema, "APP", {"APP_FLAG": "maybe"})
        self.assertEqual(
            context.exception.errors[0].reason,
            "invalid_boolean",
        )

    def test_from_env_aggregates_parse_errors_and_missing_fields(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("port", "integer", required=True),
                ConfigField("ratio", "number", required=True),
                ConfigField("debug", "boolean", required=True),
                ConfigField("host", "string", required=True),
            ]
        )
        environment = {
            "APP_PORT": "abc",
            "APP_RATIO": "not-a-number",
            "APP_DEBUG": "maybe",
        }

        with self.assertRaises(PluginConfigError) as context:
            from_env(schema, "APP", environment)

        reasons = {
            field_error.field: field_error.reason
            for field_error in context.exception.errors
        }
        self.assertEqual(
            reasons,
            {
                "port": "invalid_integer",
                "ratio": "invalid_number",
                "debug": "invalid_boolean",
                "host": "missing",
            },
        )

    def test_from_env_rejects_non_finite_numbers(self) -> None:
        schema = PluginConfigSchema(
            [ConfigField("ratio", "number", required=True)]
        )

        with self.assertRaises(PluginConfigError) as context:
            from_env(schema, "APP", {"APP_RATIO": "nan"})

        self.assertEqual(context.exception.errors[0].reason, "invalid_number")

    def test_explicit_config_overrides_environment_values(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("port", "integer", default=8080),
            ]
        )
        environment = {
            "APP_HOST": "environment-host",
            "APP_PORT": "not-an-integer",
        }

        resolved = from_env(
            schema,
            "APP",
            environment,
            {"host": "explicit-host", "port": 1234},
        )

        self.assertEqual(resolved.get("host"), "explicit-host")
        self.assertEqual(resolved.get("port"), 1234)

    def test_explicit_config_is_merged_with_environment_values(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("port", "integer", default=8080),
            ]
        )
        environment = {
            "APP_HOST": "environment-host",
            "APP_PORT": "9000",
        }

        resolved = from_env(
            schema,
            "APP",
            environment,
            explicit={"port": 1234},
        )

        self.assertEqual(resolved.get("host"), "environment-host")
        self.assertEqual(resolved.get("port"), 1234)

    def test_from_env_applies_field_constraints_to_parsed_values(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("port", "integer", min=1, max=10),
                ConfigField("mode", "string", choices=["dev", "prod"]),
                ConfigField("token", "string", max_length=4),
            ]
        )
        environment = {
            "APP_PORT": "0",
            "APP_MODE": "stage",
            "APP_TOKEN": "12345",
        }

        with self.assertRaises(PluginConfigError) as context:
            from_env(schema, "APP", environment)

        reasons = {
            field_error.field: field_error.reason
            for field_error in context.exception.errors
        }
        self.assertEqual(
            reasons,
            {"port": "min", "mode": "choices", "token": "max_length"},
        )

    def test_from_env_helpers_and_empty_string_list(self) -> None:
        schema = PluginConfigSchema(
            [
                ConfigField("host", "string", required=True),
                ConfigField("tags", "string_list", default=["default"]),
            ]
        )
        environment = {"APP_HOST": "localhost", "APP_TAGS": ""}

        module_resolved = from_env(schema, "APP", environment)
        schema_resolved = schema.from_env("APP", environment)
        class_resolved = ResolvedPluginConfig.from_env(
            schema,
            "APP",
            environment,
        )
        explicit_resolved = from_env(
            schema,
            "APP",
            environment,
            config={"host": "explicit"},
        )

        self.assertEqual(module_resolved, schema_resolved)
        self.assertEqual(module_resolved, class_resolved)
        self.assertEqual(module_resolved.get("tags"), [])
        self.assertEqual(explicit_resolved.get("host"), "explicit")

    def test_exported_field_types_constant(self) -> None:
        self.assertEqual(
            CONFIG_FIELD_TYPES,
            frozenset(
                {"string", "integer", "number", "boolean", "string_list"}
            ),
        )


if __name__ == "__main__":
    unittest.main()

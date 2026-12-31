import dataclasses
import unittest

from flowforge.config import AppSettings, parse_dotenv


class DotenvParsingTests(unittest.TestCase):
    def test_empty_text(self):
        self.assertEqual(parse_dotenv(""), {})

    def test_whitespace_only_text(self):
        self.assertEqual(parse_dotenv("  \n\t\n"), {})

    def test_comment_lines_are_ignored(self):
        self.assertEqual(parse_dotenv("# comment\n   # indented\n"), {})

    def test_basic_key_value(self):
        self.assertEqual(parse_dotenv("PORT=8000"), {"PORT": "8000"})

    def test_multiple_lines(self):
        self.assertEqual(parse_dotenv("A=1\nB=2\n"), {"A": "1", "B": "2"})

    def test_whitespace_around_key_and_value(self):
        self.assertEqual(parse_dotenv("  HOST = localhost  "), {"HOST": "localhost"})

    def test_export_prefix(self):
        self.assertEqual(parse_dotenv("export API_KEY=abc"), {"API_KEY": "abc"})

    def test_export_prefix_with_tabs(self):
        self.assertEqual(parse_dotenv("export\tPORT=9000"), {"PORT": "9000"})

    def test_variable_named_export_is_preserved(self):
        self.assertEqual(parse_dotenv("export=value"), {"export": "value"})

    def test_double_quoted_value_preserves_spaces(self):
        self.assertEqual(parse_dotenv('NAME="hello world"'), {"NAME": "hello world"})

    def test_single_quoted_value_preserves_spaces(self):
        self.assertEqual(parse_dotenv("NAME='hello world'"), {"NAME": "hello world"})

    def test_single_quoted_value_does_not_expand(self):
        self.assertEqual(
            parse_dotenv("A=one\nB='${A}'"), {"A": "one", "B": "${A}"}
        )

    def test_single_quoted_backslash_is_literal(self):
        self.assertEqual(parse_dotenv(r"PATH='a\nb'"), {"PATH": r"a\nb"})

    def test_double_quoted_escape_sequences(self):
        self.assertEqual(
            parse_dotenv(r'MSG="line1\nline2\t\"ok\""'),
            {"MSG": 'line1\nline2\t"ok"'},
        )

    def test_double_quoted_backslash_escape(self):
        self.assertEqual(parse_dotenv(r'PATH="a\\b"'), {"PATH": r"a\b"})

    def test_unknown_double_quoted_escape_is_kept(self):
        self.assertEqual(parse_dotenv(r'MSG="a\qb"'), {"MSG": r"a\qb"})

    def test_inline_comment_after_unquoted_value(self):
        self.assertEqual(parse_dotenv("PORT=8000 # default"), {"PORT": "8000"})

    def test_hash_without_leading_space_is_part_of_value(self):
        self.assertEqual(parse_dotenv("VALUE=abc#def"), {"VALUE": "abc#def"})

    def test_comment_after_quoted_value(self):
        self.assertEqual(parse_dotenv('NAME="value" # note'), {"NAME": "value"})

    def test_empty_unquoted_values(self):
        self.assertEqual(parse_dotenv("A=\nB=   \nC= # note"), {"A": "", "B": "", "C": ""})

    def test_empty_quoted_values(self):
        self.assertEqual(parse_dotenv("A=''\nB=\"\""), {"A": "", "B": ""})

    def test_simple_variable_expansion(self):
        self.assertEqual(
            parse_dotenv("HOST=db\nURL=postgres://${HOST}/app"),
            {"HOST": "db", "URL": "postgres://db/app"},
        )

    def test_multiple_variable_references(self):
        self.assertEqual(
            parse_dotenv("A=1\nB=2\nC=${A}-${B}"), {"A": "1", "B": "2", "C": "1-2"}
        )

    def test_reference_to_undefined_variable_stays_literal(self):
        self.assertEqual(parse_dotenv("URL=${MISSING}/x"), {"URL": "${MISSING}/x"})

    def test_reference_only_expands_configured_variables(self):
        self.assertEqual(parse_dotenv("A=${HOME}"), {"A": "${HOME}"})

    def test_expansion_is_only_one_level(self):
        self.assertEqual(
            parse_dotenv("B=${A}\nC=${B}"), {"B": "${A}", "C": "${A}"}
        )

    def test_double_quoted_variable_expansion(self):
        self.assertEqual(parse_dotenv('A=x\nB="${A}y"'), {"A": "x", "B": "xy"})

    def test_duplicate_key_uses_last_value(self):
        self.assertEqual(parse_dotenv("A=first\nA=second"), {"A": "second"})

    def test_crlf_and_utf8_bom(self):
        self.assertEqual(parse_dotenv("\ufeffA=1\r\nB=2\r\n"), {"A": "1", "B": "2"})

    def test_missing_equals_raises(self):
        with self.assertRaisesRegex(ValueError, "line 1"):
            parse_dotenv("INVALID")

    def test_empty_key_raises(self):
        with self.assertRaisesRegex(ValueError, "invalid variable name"):
            parse_dotenv("=value")

    def test_key_starting_with_digit_raises(self):
        with self.assertRaisesRegex(ValueError, "invalid variable name"):
            parse_dotenv("1PORT=8000")

    def test_unterminated_double_quote_raises(self):
        with self.assertRaisesRegex(ValueError, "unterminated quote"):
            parse_dotenv('A="value')

    def test_unterminated_single_quote_raises(self):
        with self.assertRaisesRegex(ValueError, "unterminated quote"):
            parse_dotenv("A='value")

    def test_trailing_text_after_quote_raises(self):
        with self.assertRaisesRegex(ValueError, "unexpected text"):
            parse_dotenv('A="value" trailing')

    def test_non_string_input_raises(self):
        with self.assertRaises(TypeError):
            parse_dotenv(None)  # type: ignore[arg-type]


class AppSettingsConstructionTests(unittest.TestCase):
    def test_default_construction(self):
        settings = AppSettings()
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 8000)

    def test_custom_construction(self):
        settings = AppSettings(host="0.0.0.0", port=9000, workers=3)
        self.assertEqual((settings.host, settings.port, settings.workers), ("0.0.0.0", 9000, 3))

    def test_feature_flags_mapping_is_copied(self):
        flags = {"a": True}
        settings = AppSettings(feature_flags=flags)
        flags["b"] = False
        self.assertEqual(settings.feature_flags, {"a": True})

    def test_attribute_assignment_is_forbidden(self):
        settings = AppSettings()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            settings.port = 9000  # type: ignore[misc]

    def test_feature_flag_mutation_is_forbidden(self):
        settings = AppSettings()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            settings.feature_flags = {"x": True}  # type: ignore[assignment]

    def test_invalid_feature_flags_type_raises(self):
        with self.assertRaises(TypeError):
            AppSettings(feature_flags=[])  # type: ignore[arg-type]

    def test_environment_alias_supported(self):
        self.assertEqual(AppSettings(environment="prod").profile, "prod")

    def test_env_alias_supported(self):
        self.assertEqual(AppSettings(env="test").profile, "test")

    def test_unknown_keyword_raises(self):
        with self.assertRaises(TypeError):
            AppSettings(unknown=True)  # type: ignore[call-arg]

    def test_dataclass_field_metadata_exists(self):
        names = {item.name for item in dataclasses.fields(AppSettings)}
        self.assertTrue(
            {
                "host", "port", "workers", "log_level", "database_url", "redis_url",
                "secret_key", "feature_flags", "request_timeout", "max_request_body",
            }.issubset(names)
        )


class AppSettingsFromEnvTests(unittest.TestCase):
    def test_default_prefix(self):
        settings = AppSettings.from_env({"FLOWFORGE_PORT": "8100"})
        self.assertEqual(settings.port, 8100)

    def test_non_matching_prefix_is_ignored(self):
        settings = AppSettings.from_env({"OTHER_PORT": "8100", "PORT": "8200"})
        self.assertEqual(settings.port, 8000)

    def test_custom_prefix(self):
        settings = AppSettings.from_env({"APP_PORT": "8100"}, prefix="APP_")
        self.assertEqual(settings.port, 8100)

    def test_empty_prefix(self):
        settings = AppSettings.from_env({"PORT": "8100"}, prefix="")
        self.assertEqual(settings.port, 8100)

    def test_all_env_fields(self):
        settings = AppSettings.from_env(
            {
                "FLOWFORGE_HOST": "0.0.0.0",
                "FLOWFORGE_PORT": "8080",
                "FLOWFORGE_WORKERS": "4",
                "FLOWFORGE_LOG_LEVEL": "warning",
                "FLOWFORGE_DATABASE_URL": "postgresql://u:p@db/app",
                "FLOWFORGE_REDIS_URL": "redis://cache:6379/0",
                "FLOWFORGE_SECRET_KEY": "x" * 40,
                "FLOWFORGE_FEATURE_FLAGS": "new_ui=true,limit=5",
                "FLOWFORGE_REQUEST_TIMEOUT": "12.5",
                "FLOWFORGE_MAX_REQUEST_BODY": "2048",
                "FLOWFORGE_PROFILE": "prod",
            }
        )
        self.assertEqual(settings.host, "0.0.0.0")
        self.assertEqual(settings.workers, 4)
        self.assertEqual(settings.log_level, "warning")
        self.assertEqual(settings.feature_flags, {"new_ui": True, "limit": 5})
        self.assertEqual(settings.request_timeout, 12.5)
        self.assertEqual(settings.max_request_body, 2048)
        self.assertEqual(settings.profile, "prod")

    def test_env_environment_alias(self):
        settings = AppSettings.from_env({"FLOWFORGE_ENVIRONMENT": "prod"})
        self.assertEqual(settings.profile, "prod")

    def test_env_env_alias(self):
        settings = AppSettings.from_env({"FLOWFORGE_ENV": "test"})
        self.assertEqual(settings.profile, "test")

    def test_environment_alias_supported(self):
        settings = AppSettings.from_env({"FLOWFORGE_REQUEST_TIMEOUT_SECONDS": "7"})
        self.assertEqual(settings.request_timeout, 7.0)

    def test_max_body_alias_supported(self):
        settings = AppSettings.from_env({"FLOWFORGE_MAX_BODY_BYTES": "4096"})
        self.assertEqual(settings.max_request_body, 4096)

    def test_case_insensitive_prefix_matching_is_not_used(self):
        settings = AppSettings.from_env({"flowforge_port": "8100"})
        self.assertEqual(settings.port, 8000)

    def test_unknown_flowforge_keys_are_ignored(self):
        settings = AppSettings.from_env({"FLOWFORGE_UNKNOWN": "value"})
        self.assertEqual(settings, AppSettings())

    def test_feature_flags_json_object(self):
        settings = AppSettings.from_env(
            {"FLOWFORGE_FEATURE_FLAGS": '{"beta": true, "ratio": 0.5, "name": "x"}'}
        )
        self.assertEqual(settings.feature_flags, {"beta": True, "ratio": 0.5, "name": "x"})

    def test_feature_flags_csv_boolean_false(self):
        settings = AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "a=false,b=off,c=no"})
        self.assertEqual(settings.feature_flags, {"a": False, "b": False, "c": False})

    def test_feature_flags_csv_quoted_scalar(self):
        settings = AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "a='hello world'"})
        self.assertEqual(settings.feature_flags, {"a": "hello world"})

    def test_feature_flags_empty(self):
        settings = AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "  "})
        self.assertEqual(settings.feature_flags, {})

    def test_invalid_feature_flags_json_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "{bad"})

    def test_feature_flags_missing_equals_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "flag"})

    def test_feature_flags_empty_key_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_env({"FLOWFORGE_FEATURE_FLAGS": "=true"})

    def test_non_integer_port_raises(self):
        with self.assertRaisesRegex(ValueError, "port must be an integer"):
            AppSettings.from_env({"FLOWFORGE_PORT": "80.5"})

    def test_boolean_port_raises(self):
        with self.assertRaisesRegex(ValueError, "port must be an integer"):
            AppSettings.from_env({"FLOWFORGE_PORT": True})

    def test_non_integer_workers_raises(self):
        with self.assertRaisesRegex(ValueError, "workers must be an integer"):
            AppSettings.from_env({"FLOWFORGE_WORKERS": "many"})

    def test_non_numeric_timeout_raises(self):
        with self.assertRaisesRegex(ValueError, "request_timeout must be a number"):
            AppSettings.from_env({"FLOWFORGE_REQUEST_TIMEOUT": "soon"})

    def test_infinite_timeout_raises(self):
        with self.assertRaisesRegex(ValueError, "request_timeout must be finite"):
            AppSettings.from_env({"FLOWFORGE_REQUEST_TIMEOUT": "inf"})

    def test_non_integer_max_body_raises(self):
        with self.assertRaisesRegex(ValueError, "max_request_body must be an integer"):
            AppSettings.from_env({"FLOWFORGE_MAX_REQUEST_BODY": "1.5"})

    def test_non_mapping_env_raises(self):
        with self.assertRaises(TypeError):
            AppSettings.from_env([])  # type: ignore[arg-type]

    def test_non_string_key_is_ignored(self):
        settings = AppSettings.from_env({1: "x", "FLOWFORGE_PORT": "8100"})
        self.assertEqual(settings.port, 8100)


class AppSettingsFromDictTests(unittest.TestCase):
    def test_empty_dict_returns_defaults(self):
        self.assertEqual(AppSettings.from_dict({}), AppSettings())

    def test_none_values_use_defaults(self):
        settings = AppSettings.from_dict({"port": None, "host": None})
        self.assertEqual(settings, AppSettings())

    def test_string_numbers_are_converted(self):
        settings = AppSettings.from_dict(
            {"port": "8100", "workers": "2", "request_timeout": "1.5", "max_request_body": "1024"}
        )
        self.assertEqual((settings.port, settings.workers), (8100, 2))
        self.assertEqual((settings.request_timeout, settings.max_request_body), (1.5, 1024))

    def test_float_integral_values_are_converted(self):
        settings = AppSettings.from_dict({"port": 8100.0, "workers": 2.0})
        self.assertEqual((settings.port, settings.workers), (8100, 2))

    def test_non_integral_float_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_dict({"workers": 2.5})

    def test_boolean_number_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_dict({"max_request_body": False})

    def test_feature_flags_mapping_is_accepted(self):
        settings = AppSettings.from_dict({"feature_flags": {"alpha": True}})
        self.assertEqual(settings.feature_flags, {"alpha": True})

    def test_non_dict_feature_flags_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_dict({"feature_flags": 12})

    def test_json_array_feature_flags_raises(self):
        with self.assertRaises(ValueError):
            AppSettings.from_dict({"feature_flags": "[1, 2]"})

    def test_environment_alias(self):
        self.assertEqual(AppSettings.from_dict({"environment": "prod"}).profile, "prod")

    def test_env_alias(self):
        self.assertEqual(AppSettings.from_dict({"env": "test"}).profile, "test")

    def test_unknown_keys_are_ignored(self):
        settings = AppSettings.from_dict({"unknown": "x", "port": 9000})
        self.assertEqual(settings.port, 9000)

    def test_non_mapping_raises(self):
        with self.assertRaises(TypeError):
            AppSettings.from_dict(None)  # type: ignore[arg-type]


class AppSettingsValidationTests(unittest.TestCase):
    def test_default_settings_are_valid(self):
        self.assertEqual(AppSettings().validate(), ())

    def test_port_zero_is_invalid(self):
        self.assertIn("port must be", AppSettings(port=0).validate()[0])

    def test_port_too_high_is_invalid(self):
        self.assertTrue(any("port" in issue for issue in AppSettings(port=65536).validate()))

    def test_port_lower_bound_is_valid(self):
        self.assertEqual(AppSettings(port=1).validate(), ())

    def test_port_upper_bound_is_valid(self):
        self.assertEqual(AppSettings(port=65535).validate(), ())

    def test_workers_zero_is_invalid(self):
        self.assertTrue(any("workers" in issue for issue in AppSettings(workers=0).validate()))

    def test_negative_workers_is_invalid(self):
        self.assertTrue(any("workers" in issue for issue in AppSettings(workers=-1).validate()))

    def test_workers_positive_is_valid(self):
        self.assertEqual(AppSettings(workers=2).validate(), ())

    def test_debug_log_level_is_valid(self):
        self.assertEqual(AppSettings(log_level="DEBUG").validate(), ())

    def test_log_level_is_case_insensitive(self):
        self.assertEqual(AppSettings(log_level="warning").validate(), ())

    def test_invalid_log_level_is_reported(self):
        self.assertTrue(any("log_level" in issue for issue in AppSettings(log_level="TRACE").validate()))

    def test_prod_requires_non_empty_secret(self):
        issues = AppSettings(profile="prod", secret_key="").validate()
        self.assertTrue(any("secret_key" in issue for issue in issues))

    def test_prod_secret_shorter_than_32_is_invalid(self):
        issues = AppSettings(profile="prod", secret_key="x" * 31).validate()
        self.assertTrue(any("secret_key" in issue for issue in issues))

    def test_prod_secret_exactly_32_is_valid(self):
        settings = AppSettings(profile="prod", secret_key="x" * 32)
        self.assertEqual(settings.validate(), ())

    def test_prod_alias_also_enforces_secret(self):
        issues = AppSettings(profile="production", secret_key="short").validate()
        self.assertTrue(any("secret_key" in issue for issue in issues))

    def test_dev_allows_empty_secret(self):
        self.assertEqual(AppSettings(profile="dev", secret_key="").validate(), ())

    def test_sqlite_database_url_is_valid(self):
        self.assertEqual(AppSettings(database_url="sqlite:///:memory:").validate(), ())

    def test_postgresql_database_url_is_valid(self):
        self.assertEqual(AppSettings(database_url="postgresql://u:p@db/app").validate(), ())

    def test_postgresql_driver_database_url_is_valid(self):
        self.assertEqual(
            AppSettings(database_url="postgresql+psycopg://u:p@db/app").validate(), ()
        )

    def test_mysql_database_url_is_valid(self):
        self.assertEqual(AppSettings(database_url="mysql://u:p@db/app").validate(), ())

    def test_invalid_database_scheme_is_reported(self):
        issues = AppSettings(database_url="mongodb://db/app").validate()
        self.assertTrue(any("database_url" in issue for issue in issues))

    def test_database_url_without_scheme_is_reported(self):
        issues = AppSettings(database_url="not-a-url").validate()
        self.assertTrue(any("database_url" in issue for issue in issues))

    def test_invalid_redis_scheme_is_reported(self):
        issues = AppSettings(redis_url="http://cache:6379").validate()
        self.assertTrue(any("redis_url" in issue for issue in issues))

    def test_rediss_redis_url_is_valid(self):
        self.assertEqual(AppSettings(redis_url="rediss://cache:6379/0").validate(), ())

    def test_empty_redis_url_is_valid(self):
        self.assertEqual(AppSettings(redis_url="").validate(), ())

    def test_non_positive_timeout_is_invalid(self):
        self.assertTrue(any("request_timeout" in issue for issue in AppSettings(request_timeout=0).validate()))

    def test_non_positive_max_body_is_invalid(self):
        self.assertTrue(any("max_request_body" in issue for issue in AppSettings(max_request_body=0).validate()))

    def test_validate_collects_all_problems(self):
        settings = AppSettings(
            port=70000,
            workers=0,
            log_level="NOPE",
            profile="prod",
            secret_key="short",
            database_url="bad",
            redis_url="http://bad",
            request_timeout=-1,
            max_request_body=-5,
        )
        issues = settings.validate()
        self.assertGreaterEqual(len(issues), 8)
        self.assertTrue(any("port" in issue for issue in issues))
        self.assertTrue(any("workers" in issue for issue in issues))
        self.assertTrue(any("database_url" in issue for issue in issues))


class AppSettingsRedactionTests(unittest.TestCase):
    def test_redacted_returns_dict(self):
        self.assertIsInstance(AppSettings().redacted(), dict)

    def test_empty_secret_stays_empty(self):
        self.assertEqual(AppSettings().redacted()["secret_key"], "")

    def test_non_empty_secret_is_masked(self):
        self.assertEqual(AppSettings(secret_key="my-secret").redacted()["secret_key"], "***")

    def test_database_password_is_masked(self):
        result = AppSettings(database_url="postgresql://user:pass@db:5432/app").redacted()
        self.assertEqual(result["database_url"], "postgresql://user:***@db:5432/app")

    def test_redis_password_is_masked(self):
        result = AppSettings(redis_url="redis://:pass@cache:6379/0").redacted()
        self.assertEqual(result["redis_url"], "redis://:***@cache:6379/0")

    def test_rediss_password_is_masked(self):
        result = AppSettings(redis_url="rediss://u:pass@cache:6379/0").redacted()
        self.assertEqual(result["redis_url"], "rediss://u:***@cache:6379/0")

    def test_url_without_password_is_unchanged(self):
        result = AppSettings(database_url="postgresql://user@db/app").redacted()
        self.assertEqual(result["database_url"], "postgresql://user@db/app")

    def test_query_password_is_masked(self):
        result = AppSettings(database_url="postgresql://db/app?password=secret&sslmode=require").redacted()
        self.assertEqual(
            result["database_url"],
            "postgresql://db/app?password=***&sslmode=require",
        )

    def test_redacted_does_not_mutate_original(self):
        settings = AppSettings(secret_key="original")
        settings.redacted()
        self.assertEqual(settings.secret_key, "original")

    def test_feature_flags_are_copied_in_redacted_output(self):
        settings = AppSettings(feature_flags={"alpha": True})
        result = settings.redacted()
        result["feature_flags"]["alpha"] = False  # type: ignore[index]
        self.assertTrue(settings.feature_flags["alpha"])


if __name__ == "__main__":
    unittest.main()

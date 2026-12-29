"""Unit tests for FlowForge plugin manifest authoring helpers."""

from __future__ import annotations

import unittest

from flowforge.plugins.authoring import (
    LintReport,
    format_lint_report,
    lint_manifest,
    scaffold_manifest,
)


def valid_manifest() -> dict[str, object]:
    """Return a minimal valid manifest dictionary for tests."""
    return {
        "name": "csv-cleaner",
        "version": "1.2.3",
        "description": "Clean empty rows from CSV content",
        "entrypoint": "csv_cleaner:plugin",
        "permissions": [],
    }


class LintManifestTests(unittest.TestCase):
    def test_valid_manifest_has_ok_report(self) -> None:
        report = lint_manifest(valid_manifest())

        self.assertTrue(report.ok)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

    def test_non_dict_manifest_is_reported_as_error(self) -> None:
        report = lint_manifest(["not", "a", "dict"])  # type: ignore[arg-type]

        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("dictionary", report.errors[0])

    def test_missing_name_is_error(self) -> None:
        manifest = valid_manifest()
        del manifest["name"]

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("missing required field: name" in error for error in report.errors))

    def test_missing_version_is_error(self) -> None:
        manifest = valid_manifest()
        del manifest["version"]

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("missing required field: version" in error for error in report.errors))

    def test_missing_description_is_error(self) -> None:
        manifest = valid_manifest()
        del manifest["description"]

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(
            any("missing required field: description" in error for error in report.errors)
        )

    def test_missing_all_required_fields_produces_three_errors(self) -> None:
        report = lint_manifest({})

        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 3)

    def test_none_required_value_is_treated_as_missing(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = None

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("missing required field: name" in error for error in report.errors))

    def test_uppercase_name_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = "Csv-Cleaner"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("lowercase" in error and "hyphenated" in error for error in report.errors))

    def test_underscore_name_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = "csv_cleaner"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("name must be" in error for error in report.errors))

    def test_leading_hyphen_name_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = "-csv-cleaner"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("name must be" in error for error in report.errors))

    def test_non_string_name_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = 42

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("name must be" in error for error in report.errors))

    def test_single_character_name_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = "x"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_numeric_name_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["name"] = "plugin-2"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_basic_semver_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = "0.1.0"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_prerelease_and_build_semver_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = "1.2.3-beta.1+build.7"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_two_part_version_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = "1.2"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("SemVer" in error for error in report.errors))

    def test_leading_zero_version_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = "01.2.3"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("SemVer" in error for error in report.errors))

    def test_v_prefixed_version_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = "v1.2.3"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("SemVer" in error for error in report.errors))

    def test_non_string_version_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["version"] = 123

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("semantic version" in error for error in report.errors))

    def test_minimum_description_length_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = "abc"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_short_description_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = "ab"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("at least 3" in error for error in report.errors))

    def test_too_long_description_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = "a" * 281

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("at most 280" in error for error in report.errors))

    def test_blank_description_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = "   "

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("must not be empty" in error for error in report.errors))

    def test_non_string_description_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = ["clean"]

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("description must be a string" in error for error in report.errors))

    def test_maximum_description_length_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["description"] = "a" * 280

        self.assertTrue(lint_manifest(manifest).ok)

    def test_missing_permissions_is_valid(self) -> None:
        manifest = valid_manifest()
        del manifest["permissions"]

        self.assertTrue(lint_manifest(manifest).ok)

    def test_known_permissions_are_valid(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = ["network", "filesystem", "credentials"]

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(report.warnings, [])

    def test_empty_permissions_list_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = []

        self.assertTrue(lint_manifest(manifest).ok)

    def test_non_list_permissions_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = "network"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("permissions must be a list" in error for error in report.errors))

    def test_non_string_permission_item_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = ["network", 3]

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("permissions[1] must be a string" in error for error in report.errors))

    def test_unknown_permission_is_warning_not_error(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = ["telepathy"]

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("telepathy", report.warnings[0])
        self.assertIn("unknown permission", report.warnings[0])

    def test_multiple_unknown_permissions_produce_multiple_warnings(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = ["telepathy", "time-travel"]

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(len(report.warnings), 2)

    def test_mixed_known_and_unknown_permissions_warns_only_unknown(self) -> None:
        manifest = valid_manifest()
        manifest["permissions"] = ["network", "unknown-capability"]

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("unknown-capability", report.warnings[0])

    def test_simple_entrypoint_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["entrypoint"] = "plugin:plugin"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_dotted_entrypoint_is_valid(self) -> None:
        manifest = valid_manifest()
        manifest["entrypoint"] = "flowforge_ext.csv_plugin:main.Plugin"

        self.assertTrue(lint_manifest(manifest).ok)

    def test_entrypoint_missing_colon_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["entrypoint"] = "csv_cleaner.plugin"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("module:attr" in error for error in report.errors))

    def test_entrypoint_invalid_attribute_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["entrypoint"] = "csv_cleaner:1plugin"

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("module:attr" in error for error in report.errors))

    def test_non_string_entrypoint_is_error(self) -> None:
        manifest = valid_manifest()
        manifest["entrypoint"] = 123

        report = lint_manifest(manifest)

        self.assertFalse(report.ok)
        self.assertTrue(any("entrypoint" in error for error in report.errors))

    def test_legacy_entry_point_alias_is_valid(self) -> None:
        manifest = valid_manifest()
        del manifest["entrypoint"]
        manifest["entry_point"] = "csv_cleaner:plugin"

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(report.warnings, [])

    def test_unknown_top_level_field_is_ignored(self) -> None:
        manifest = valid_manifest()
        manifest["future_option"] = True

        report = lint_manifest(manifest)

        self.assertTrue(report.ok)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

    def test_multiple_invalid_fields_are_all_reported(self) -> None:
        report = lint_manifest(
            {
                "name": "Bad_Name",
                "version": "1",
                "description": "x",
                "entrypoint": "broken",
                "permissions": "network",
            }
        )

        self.assertFalse(report.ok)
        self.assertGreaterEqual(len(report.errors), 5)


class LintReportTests(unittest.TestCase):
    def test_report_without_errors_is_ok(self) -> None:
        self.assertTrue(LintReport().ok)

    def test_report_with_warnings_only_is_ok(self) -> None:
        self.assertTrue(LintReport(warnings=["heads up"]).ok)

    def test_report_with_errors_is_not_ok(self) -> None:
        self.assertFalse(LintReport(errors=["bad"]).ok)

    def test_format_clean_report(self) -> None:
        text = format_lint_report(LintReport())

        self.assertIn("PASSED", text)
        self.assertIn("0 error(s), 0 warning(s)", text)
        self.assertIn("No issues found.", text)

    def test_format_warning_report(self) -> None:
        text = format_lint_report(LintReport(warnings=["check this"]))

        self.assertIn("PASSED", text)
        self.assertIn("Warnings:", text)
        self.assertIn("  - check this", text)

    def test_format_failed_report_lists_errors_and_warnings(self) -> None:
        text = format_lint_report(
            LintReport(errors=["bad name"], warnings=["unknown field"])
        )

        self.assertIn("FAILED", text)
        self.assertIn("Errors:", text)
        self.assertIn("  - bad name", text)
        self.assertIn("Warnings:", text)
        self.assertIn("  - unknown field", text)

    def test_format_rejects_non_report_value(self) -> None:
        with self.assertRaises(TypeError):
            format_lint_report({"errors": []})  # type: ignore[arg-type]

    def test_format_does_not_mutate_report(self) -> None:
        report = LintReport(errors=["bad"], warnings=["warn"])

        format_lint_report(report)

        self.assertEqual(report.errors, ["bad"])
        self.assertEqual(report.warnings, ["warn"])


class ScaffoldManifestTests(unittest.TestCase):
    def test_scaffold_contains_expected_keys(self) -> None:
        manifest = scaffold_manifest("csv-cleaner", "Clean CSV rows")

        self.assertEqual(
            set(manifest),
            {"name", "version", "description", "entrypoint", "permissions"},
        )

    def test_scaffold_uses_default_version(self) -> None:
        manifest = scaffold_manifest("csv-cleaner", "Clean CSV rows")

        self.assertEqual(manifest["version"], "0.1.0")

    def test_scaffold_converts_hyphens_to_underscores_in_entrypoint(self) -> None:
        manifest = scaffold_manifest("my-csv-plugin", "Clean CSV rows")

        self.assertEqual(manifest["entrypoint"], "my_csv_plugin:plugin")

    def test_scaffold_uses_empty_permissions(self) -> None:
        manifest = scaffold_manifest("csv-cleaner", "Clean CSV rows")

        self.assertEqual(manifest["permissions"], [])

    def test_scaffold_result_passes_lint(self) -> None:
        manifest = scaffold_manifest("csv-cleaner", "Clean CSV rows")

        self.assertTrue(lint_manifest(manifest).ok)

    def test_scaffold_trims_description(self) -> None:
        manifest = scaffold_manifest("csv-cleaner", "  Clean CSV rows  ")

        self.assertEqual(manifest["description"], "Clean CSV rows")

    def test_scaffold_returns_independent_permission_lists(self) -> None:
        first = scaffold_manifest("csv-cleaner", "Clean CSV rows")
        second = scaffold_manifest("csv-cleaner", "Clean CSV rows")

        first["permissions"].append("network")

        self.assertEqual(second["permissions"], [])

    def test_scaffold_rejects_invalid_name(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("Csv_Cleaner", "Clean CSV rows")

    def test_scaffold_rejects_empty_name(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("", "Clean CSV rows")

    def test_scaffold_rejects_non_string_name(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest(123, "Clean CSV rows")  # type: ignore[arg-type]

    def test_scaffold_rejects_short_description(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("csv-cleaner", "ab")

    def test_scaffold_rejects_whitespace_description(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("csv-cleaner", "   ")

    def test_scaffold_rejects_long_description(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("csv-cleaner", "a" * 281)

    def test_scaffold_rejects_non_string_description(self) -> None:
        with self.assertRaises(ValueError):
            scaffold_manifest("csv-cleaner", 123)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

"""Unit tests for desired-versus-observed drift detection."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge.environments import (
    DriftDetector,
    DriftKind,
    DriftResource,
    DriftSeverity,
    Environment,
    EnvironmentTier,
    EnvironmentValidationError,
    ProtectionLevel,
    VariableStore,
    severity_for_tier,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def desired_document(
    workflows: dict[str, str],
    variables: dict[str, str],
    *,
    tier: str = "prod",
) -> dict[str, object]:
    return {
        "environments": {
            "prod": {
                "tier": tier,
                "workflows": workflows,
                "variables": variables,
            }
        }
    }


class SeverityTests(unittest.TestCase):
    def test_dev_is_info(self) -> None:
        self.assertIs(severity_for_tier("dev"), DriftSeverity.INFO)

    def test_staging_is_warning(self) -> None:
        self.assertIs(severity_for_tier("staging"), DriftSeverity.WARNING)

    def test_prod_is_critical(self) -> None:
        self.assertIs(severity_for_tier("prod"), DriftSeverity.CRITICAL)

    def test_custom_is_warning(self) -> None:
        self.assertIs(severity_for_tier("custom"), DriftSeverity.WARNING)

    def test_enum_input(self) -> None:
        self.assertIs(severity_for_tier(EnvironmentTier.PROD), DriftSeverity.CRITICAL)

    def test_invalid_tier_rejected(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            severity_for_tier("unknown")


class DriftMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.detector = DriftDetector()
        self.hash_a = "a" * 64
        self.hash_b = "b" * 64

    def test_no_drift(self) -> None:
        state = desired_document({"wf-1": self.hash_a}, {"API_URL": "c" * 64})
        report = self.detector.detect(state, state)
        self.assertFalse(report.has_drift)
        self.assertEqual(report.total, 0)

    def test_missing_workflow(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {})
        observed = desired_document({}, {})
        report = self.detector.detect(desired, observed)
        self.assertEqual(report.total, 1)
        item = report.items[0]
        self.assertIs(item.resource_type, DriftResource.WORKFLOW)
        self.assertIs(item.kind, DriftKind.MISSING)
        self.assertEqual(item.path, "workflows.wf-1")

    def test_extra_workflow(self) -> None:
        desired = desired_document({}, {})
        observed = desired_document({"wf-1": self.hash_a}, {})
        report = self.detector.detect(desired, observed)
        self.assertIs(report.items[0].kind, DriftKind.EXTRA)

    def test_changed_workflow(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {})
        observed = desired_document({"wf-1": self.hash_b}, {})
        report = self.detector.detect(desired, observed)
        self.assertIs(report.items[0].kind, DriftKind.CHANGED)

    def test_missing_variable(self) -> None:
        desired = desired_document({}, {"API_URL": self.hash_a})
        observed = desired_document({}, {})
        report = self.detector.detect(desired, observed)
        self.assertIs(report.items[0].resource_type, DriftResource.VARIABLE)
        self.assertIs(report.items[0].kind, DriftKind.MISSING)
        self.assertEqual(report.items[0].path, "variables.API_URL")

    def test_extra_variable(self) -> None:
        desired = desired_document({}, {})
        observed = desired_document({}, {"API_URL": self.hash_a})
        report = self.detector.detect(desired, observed)
        self.assertIs(report.items[0].kind, DriftKind.EXTRA)

    def test_changed_variable(self) -> None:
        desired = desired_document({}, {"API_URL": self.hash_a})
        observed = desired_document({}, {"API_URL": self.hash_b})
        report = self.detector.detect(desired, observed)
        self.assertIs(report.items[0].kind, DriftKind.CHANGED)

    def test_missing_and_extra_workflow(self) -> None:
        desired = desired_document({"wf-a": self.hash_a}, {})
        observed = desired_document({"wf-b": self.hash_b}, {})
        report = self.detector.detect(desired, observed)
        kinds = {item.kind for item in report.items}
        self.assertEqual(kinds, {DriftKind.MISSING, DriftKind.EXTRA})

    def test_changed_workflow_and_variable(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {"API_URL": self.hash_a})
        observed = desired_document({"wf-1": self.hash_b}, {"API_URL": self.hash_b})
        report = self.detector.detect(desired, observed)
        self.assertEqual(report.total, 2)
        self.assertEqual(report.counts_by_kind["changed"], 2)

    def test_multiple_missing(self) -> None:
        desired = desired_document(
            {"wf-1": self.hash_a, "wf-2": self.hash_b},
            {"A_KEY": self.hash_a},
        )
        observed = desired_document({}, {})
        report = self.detector.detect(desired, observed)
        self.assertEqual(report.counts_by_kind["missing"], 3)

    def test_summary_counts(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {"A_KEY": self.hash_a})
        observed = desired_document({"wf-2": self.hash_b}, {})
        report = self.detector.detect(desired, observed)
        summary = report.summary
        self.assertEqual(summary["total"], 3)
        self.assertTrue(summary["has_drift"])
        self.assertEqual(summary["by_kind"]["missing"], 2)
        self.assertEqual(summary["by_kind"]["extra"], 1)
        self.assertEqual(summary["by_severity"]["critical"], 3)

    def test_report_to_dict(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {})
        observed = desired_document({}, {})
        data = self.detector.detect(desired, observed).to_dict()
        self.assertEqual(data["environments"], ["prod"])
        self.assertEqual(len(data["items"]), 1)

    def test_for_environment(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {})
        observed = desired_document({}, {})
        report = self.detector.detect(desired, observed)
        self.assertEqual(len(report.for_environment("prod")), 1)
        self.assertEqual(report.for_environment("dev"), ())

    def test_expected_and_observed_values(self) -> None:
        desired = desired_document({"wf-1": self.hash_a}, {})
        observed = desired_document({}, {})
        item = self.detector.detect(desired, observed).items[0]
        self.assertEqual(item.expected, self.hash_a)
        self.assertIsNone(item.observed)


class DriftTierTests(unittest.TestCase):
    def test_dev_severity(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {}, tier="dev")
        observed = desired_document({}, {}, tier="dev")
        report = detector.detect(desired, observed)
        self.assertIs(report.items[0].severity, DriftSeverity.INFO)

    def test_staging_severity(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {}, tier="staging")
        observed = desired_document({}, {}, tier="staging")
        report = detector.detect(desired, observed)
        self.assertIs(report.items[0].severity, DriftSeverity.WARNING)

    def test_prod_severity(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {}, tier="prod")
        observed = desired_document({}, {}, tier="prod")
        report = detector.detect(desired, observed)
        self.assertIs(report.items[0].severity, DriftSeverity.CRITICAL)

    def test_explicit_tier_override(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {}, tier="dev")
        observed = desired_document({}, {}, tier="dev")
        report = detector.detect(desired, observed, tier="prod")
        self.assertIs(report.items[0].severity, DriftSeverity.CRITICAL)

    def test_custom_tier_default_warning(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {}, tier="custom")
        observed = desired_document({}, {}, tier="custom")
        report = detector.detect(desired, observed)
        self.assertIs(report.items[0].severity, DriftSeverity.WARNING)


class DriftIgnoreAndFormatTests(unittest.TestCase):
    def test_ignore_workflow_prefix(self) -> None:
        detector = DriftDetector(ignore_rules=("workflows.debug",))
        desired = desired_document({"debug.1": "a" * 64, "prod.1": "b" * 64}, {})
        observed = desired_document({}, {})
        report = detector.detect(desired, observed)
        self.assertEqual([item.path for item in report.items], ["workflows.prod.1"])

    def test_ignore_entire_workflow_root(self) -> None:
        detector = DriftDetector(ignore_rules=("workflows",))
        desired = desired_document({"wf-1": "a" * 64}, {})
        observed = desired_document({}, {})
        self.assertEqual(detector.detect(desired, observed).total, 0)

    def test_ignore_variable_prefix(self) -> None:
        detector = DriftDetector(ignore_rules=("variables.DEBUG",))
        desired = desired_document({}, {"DEBUG_MODE": "a" * 64, "API_URL": "b" * 64})
        observed = desired_document({}, {})
        report = detector.detect(desired, observed)
        self.assertEqual([item.path for item in report.items], ["variables.API_URL"])

    def test_ignore_rule_does_not_match_similar_prefix(self) -> None:
        detector = DriftDetector(ignore_rules=("workflows.wf",))
        desired = desired_document({"wf-1": "a" * 64}, {})
        observed = desired_document({}, {})
        self.assertEqual(detector.detect(desired, observed).total, 1)

    def test_per_call_ignore_rules_override(self) -> None:
        detector = DriftDetector(ignore_rules=("workflows",))
        desired = desired_document({"wf-1": "a" * 64}, {})
        observed = desired_document({}, {})
        report = detector.detect(desired, observed, ignore_rules=())
        self.assertEqual(report.total, 1)

    def test_ignore_rules_reject_string(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            DriftDetector(ignore_rules="workflows")  # type: ignore[arg-type]

    def test_per_call_ignore_rules_reject_string(self) -> None:
        detector = DriftDetector()
        with self.assertRaises(EnvironmentValidationError):
            detector.detect({}, {}, ignore_rules="workflows")  # type: ignore[arg-type]

    def test_variable_mapping_with_value_hash(self) -> None:
        detector = DriftDetector()
        desired = desired_document({}, {"API_TOKEN": {"value_hash": "a" * 64}})
        observed = desired_document({}, {"API_TOKEN": {"value_hash": "b" * 64}})
        report = detector.detect(desired, observed)
        self.assertIs(report.items[0].kind, DriftKind.CHANGED)

    def test_variable_plain_string_observed_is_hashed(self) -> None:
        detector = DriftDetector()
        desired = desired_document({}, {"API_URL": "a" * 64})
        observed = desired_document({}, {"API_URL": "https://prod"})
        report = detector.detect(desired, observed)
        self.assertEqual(report.total, 1)

    def test_observed_mapping_values_hashed(self) -> None:
        detector = DriftDetector()
        desired = desired_document({}, {"CONFIG": {"value_hash": "a" * 64}})
        observed = desired_document({}, {"CONFIG": {"nested": 1}})
        report = detector.detect(desired, observed)
        self.assertEqual(report.total, 1)

    def test_top_level_state_without_environments(self) -> None:
        detector = DriftDetector()
        desired = {"workflows": {"wf-1": "a" * 64}, "variables": {}}
        observed = {"workflows": {}, "variables": {}}
        report = detector.detect(desired, observed)
        self.assertEqual(report.total, 1)
        self.assertEqual(report.environments, ("custom",))

    def test_multiple_environments(self) -> None:
        detector = DriftDetector()
        desired = {
            "environments": {
                "dev": {"tier": "dev", "workflows": {"wf-1": "a" * 64}, "variables": {}},
                "prod": {"tier": "prod", "workflows": {}, "variables": {}},
            }
        }
        observed = {
            "environments": {
                "dev": {"tier": "dev", "workflows": {}, "variables": {}},
                "prod": {"tier": "prod", "workflows": {"wf-1": "a" * 64}, "variables": {}},
            }
        }
        report = detector.detect(desired, observed)
        self.assertEqual(report.environments, ("dev", "prod"))
        self.assertEqual(report.total, 2)
        severities = {item.environment: item.severity for item in report.items}
        self.assertIs(severities["dev"], DriftSeverity.INFO)
        self.assertIs(severities["prod"], DriftSeverity.CRITICAL)

    def test_single_environment_filter(self) -> None:
        detector = DriftDetector()
        desired = {
            "environments": {
                "dev": {"tier": "dev", "workflows": {"wf-1": "a" * 64}, "variables": {}},
                "prod": {"tier": "prod", "workflows": {"wf-1": "a" * 64}, "variables": {}},
            }
        }
        observed = {
            "environments": {
                "dev": {"tier": "dev", "workflows": {}, "variables": {}},
                "prod": {"tier": "prod", "workflows": {}, "variables": {}},
            }
        }
        report = detector.detect(desired, observed, environment="prod")
        self.assertEqual(report.total, 1)
        self.assertEqual(report.items[0].environment, "prod")

    def test_detect_rejects_non_mapping(self) -> None:
        detector = DriftDetector()
        with self.assertRaises(EnvironmentValidationError):
            detector.detect([], {})  # type: ignore[arg-type]

    def test_detect_rejects_bad_environment_state(self) -> None:
        detector = DriftDetector()
        with self.assertRaises(EnvironmentValidationError):
            detector.detect({"environments": {"prod": []}}, {})

    def test_detect_rejects_bad_workflows_mapping(self) -> None:
        detector = DriftDetector()
        with self.assertRaises(EnvironmentValidationError):
            detector.detect({"workflows": []}, {})

    def test_detect_rejects_bad_variables_mapping(self) -> None:
        detector = DriftDetector()
        with self.assertRaises(EnvironmentValidationError):
            detector.detect({"variables": []}, {})

    def test_compare_alias(self) -> None:
        detector = DriftDetector()
        desired = desired_document({"wf-1": "a" * 64}, {})
        observed = desired_document({}, {})
        self.assertEqual(detector.compare(desired, observed).total, 1)

    def test_desired_state_builds_variables_from_store(self) -> None:
        store = VariableStore(
            {
                "prod": Environment(
                    "prod",
                    "Production",
                    EnvironmentTier.PROD,
                    ProtectionLevel.STRICT,
                    T0,
                )
            }
        )
        store.set("prod", "API_URL", "https://prod", updated_by="alice")
        detector = DriftDetector(store)
        desired = detector.desired_state(
            {"prod": {"wf-1": "a" * 64}},
            environment_tiers={"prod": "prod"},
        )
        env = desired["environments"]["prod"]
        self.assertEqual(env["tier"], "prod")
        self.assertIn("API_URL", env["variables"])
        self.assertEqual(len(env["variables"]["API_URL"]), 64)

    def test_clock_sets_checked_at(self) -> None:
        detector = DriftDetector(clock=lambda: T0)
        report = detector.detect(desired_document({}, {}), desired_document({}, {}))
        self.assertEqual(report.checked_at, T0)

    def test_ignore_rules_property(self) -> None:
        detector = DriftDetector(ignore_rules=("workflows.x",))
        self.assertEqual(detector.ignore_rules, ("workflows.x",))


if __name__ == "__main__":
    unittest.main()

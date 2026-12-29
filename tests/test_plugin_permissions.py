"""Tests for plugin capability risk classification and permission policies."""

from __future__ import annotations

import json
import unittest
from typing import Any

from flowforge.plugins import (
    CAPABILITY_RISKS,
    CAPABILITY_RISK_LEVELS,
    KNOWN_CAPABILITIES,
    CapabilityRiskLevel,
    ManifestPermissionEvaluation,
    PermissionDecision,
    PermissionPolicy,
    PluginError,
    PluginManifest,
    PluginManifestError,
    PluginPermissionDenied,
    PluginPermissionError,
    evaluate_manifest,
)
from flowforge.plugins.permissions import (
    REASON_DEFAULT_DENY,
    REASON_EXPLICIT_DENY,
    REASON_GLOBAL_GRANT,
    REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
    REASON_PLUGIN_GRANT,
    REASON_UNKNOWN_CAPABILITY,
)


def make_manifest(
    name: str = "demo-plugin",
    capabilities: frozenset[str] | set[str] = frozenset(),
) -> PluginManifest:
    return PluginManifest(
        name=name,
        version="1.2.3",
        api_version="1.0",
        description="Example plugin",
        author="FlowForge",
        entry_point="demo_plugin:manifest",
        capabilities=capabilities,
    )


class CapabilityRiskTests(unittest.TestCase):
    def test_every_known_capability_has_a_valid_risk_classification(self) -> None:
        self.assertEqual(frozenset(CAPABILITY_RISKS), KNOWN_CAPABILITIES)
        self.assertEqual(frozenset(CAPABILITY_RISK_LEVELS), KNOWN_CAPABILITIES)
        for capability, risk in CAPABILITY_RISKS.items():
            with self.subTest(capability=capability):
                self.assertEqual(risk.capability, capability)
                self.assertIn(
                    risk.level,
                    {
                        CapabilityRiskLevel.LOW,
                        CapabilityRiskLevel.MEDIUM,
                        CapabilityRiskLevel.HIGH,
                    },
                )
                self.assertEqual(risk.risk_level, risk.level)
                self.assertTrue(risk.description.strip())
                self.assertEqual(risk.requires_explicit_grant, risk.level.value == "high")
                self.assertEqual(CAPABILITY_RISK_LEVELS[capability], risk.level)

    def test_high_risk_capabilities_require_explicit_per_plugin_grants(self) -> None:
        high_risk = {
            capability
            for capability, risk in CAPABILITY_RISKS.items()
            if risk.level is CapabilityRiskLevel.HIGH
        }
        self.assertEqual(high_risk, {"credentials", "subprocess"})
        self.assertTrue(
            all(CAPABILITY_RISKS[name].requires_explicit_grant for name in high_risk)
        )
        self.assertFalse(
            CAPABILITY_RISKS["network"].requires_explicit_grant
        )


class PermissionPolicyDecisionTests(unittest.TestCase):
    def test_default_policy_denies_known_capabilities(self) -> None:
        policy = PermissionPolicy()

        decision = policy.decide("alpha", "network")

        self.assertIsInstance(decision, PermissionDecision)
        self.assertFalse(decision.allowed)
        self.assertFalse(decision)
        self.assertEqual(decision.plugin, "alpha")
        self.assertEqual(decision.capability, "network")
        self.assertEqual(decision.reason, REASON_DEFAULT_DENY)
        self.assertEqual(decision.reason_code, REASON_DEFAULT_DENY)
        self.assertIn("default deny", decision.message)
        self.assertEqual(decision.to_dict()["reason"], REASON_DEFAULT_DENY)
        self.assertFalse(policy.is_allowed("alpha", "network"))

    def test_explicit_plugin_grant_allows_only_that_plugin_and_capability(self) -> None:
        policy = PermissionPolicy(grants={"alpha": {"network"}})

        allowed = policy.decide("alpha", "network")
        other_capability = policy.decide("alpha", "filesystem")
        other_plugin = policy.decide("beta", "network")

        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.reason, REASON_PLUGIN_GRANT)
        self.assertEqual(allowed.risk, CAPABILITY_RISKS["network"])
        self.assertFalse(other_capability.allowed)
        self.assertFalse(other_plugin.allowed)
        self.assertTrue(policy.is_allowed("alpha", "network"))

    def test_explicit_denial_takes_precedence_over_grant_and_global_grant(self) -> None:
        policy = PermissionPolicy(
            grants={"alpha": {"network", "scheduler"}},
            denials={"alpha": {"network"}},
            global_grants={"network"},
        )

        denied = policy.decide("alpha", "network")
        granted = policy.decide("alpha", "scheduler")

        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, REASON_EXPLICIT_DENY)
        self.assertTrue(granted.allowed)
        self.assertEqual(granted.reason, REASON_PLUGIN_GRANT)

    def test_global_grant_allows_medium_risk_but_not_high_risk_by_default(self) -> None:
        policy = PermissionPolicy(global_grants={"network", "credentials"})

        network = policy.decide("alpha", "network")
        credentials = policy.decide("alpha", "credentials")

        self.assertTrue(network.allowed)
        self.assertEqual(network.reason, REASON_GLOBAL_GRANT)
        self.assertFalse(credentials.allowed)
        self.assertEqual(
            credentials.reason,
            REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
        )
        self.assertIn("explicit per-plugin grant", credentials.message)

    def test_allow_high_risk_globally_enables_high_risk_global_grant(self) -> None:
        denied_policy = PermissionPolicy(global_grants={"subprocess"})
        allowed_policy = PermissionPolicy(
            global_grants={"subprocess"},
            allow_high_risk_globally=True,
        )

        self.assertFalse(denied_policy.is_allowed("alpha", "subprocess"))
        decision = allowed_policy.decide("alpha", "subprocess")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, REASON_GLOBAL_GRANT)

    def test_high_risk_capability_can_still_be_granted_per_plugin(self) -> None:
        policy = PermissionPolicy(
            grants={"alpha": {"credentials"}},
            global_grants={"credentials"},
        )

        alpha = policy.decide("alpha", "credentials")
        beta = policy.decide("beta", "credentials")

        self.assertTrue(alpha.allowed)
        self.assertEqual(alpha.reason, REASON_PLUGIN_GRANT)
        self.assertFalse(beta.allowed)
        self.assertEqual(
            beta.reason,
            REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
        )

    def test_unknown_capability_is_always_denied(self) -> None:
        policy = PermissionPolicy(
            global_grants={"network"},
            allow_high_risk_globally=True,
            default_allow=True,
        )

        decision = policy.decide("alpha", "gpu")
        unknown_high_risk = policy.decide("alpha", "root-shell")

        for result in (decision, unknown_high_risk):
            self.assertFalse(result.allowed)
            self.assertEqual(result.reason, REASON_UNKNOWN_CAPABILITY)
            self.assertIsNone(result.risk)
        self.assertIn("Unknown capability", decision.message)

    def test_default_allow_does_not_bypass_high_risk_protection_or_denials(self) -> None:
        policy = PermissionPolicy(
            denials={"alpha": {"filesystem"}},
            default_allow=True,
        )

        self.assertTrue(policy.decide("alpha", "network").allowed)
        self.assertEqual(policy.decide("alpha", "network").reason, "default_allow")
        self.assertFalse(policy.decide("alpha", "filesystem").allowed)
        self.assertEqual(
            policy.decide("alpha", "filesystem").reason,
            REASON_EXPLICIT_DENY,
        )
        self.assertFalse(policy.decide("alpha", "credentials").allowed)
        self.assertEqual(
            policy.decide("alpha", "credentials").reason,
            REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
        )

    def test_policy_is_immutable_and_fluent_helpers_return_new_policies(self) -> None:
        base = PermissionPolicy()
        granted = base.grant("alpha", "network")
        denied = granted.deny("alpha", "scheduler")
        revoked = denied.revoke("alpha", "scheduler")

        self.assertFalse(base.is_allowed("alpha", "network"))
        self.assertTrue(granted.is_allowed("alpha", "network"))
        self.assertFalse(denied.is_allowed("alpha", "scheduler"))
        self.assertTrue(revoked.is_allowed("alpha", "network"))
        with self.assertRaises(AttributeError):
            base.grants = {}  # type: ignore[misc]
        with self.assertRaises(TypeError):
            base.grants["beta"] = frozenset({"network"})  # type: ignore[index]

    def test_policy_supports_positional_grants_and_keyword_method_calls(self) -> None:
        policy = PermissionPolicy(
            {"alpha": ["network"]},
            {"alpha": ["scheduler"]},
            ["filesystem"],
        )

        self.assertTrue(policy.is_allowed("alpha", "network"))
        self.assertTrue(policy.is_allowed("beta", "filesystem"))
        self.assertFalse(policy.is_allowed("alpha", "scheduler"))
        self.assertEqual(policy.granted_for("alpha"), frozenset({"network"}))
        self.assertEqual(policy.denied_for("alpha"), frozenset({"scheduler"}))
        self.assertEqual(policy.grant("beta", ["network"]).granted_for("beta"), frozenset({"network"}))


class ManifestPermissionEvaluationTests(unittest.TestCase):
    def test_evaluate_manifest_reports_granted_missing_and_denied_capabilities(self) -> None:
        manifest = make_manifest(
            "alpha",
            frozenset({"network", "filesystem", "scheduler"}),
        )
        policy = PermissionPolicy(
            grants={"alpha": {"network", "scheduler"}},
            denials={"alpha": {"scheduler"}},
        )

        report = policy.evaluate_manifest(manifest)

        self.assertIsInstance(report, ManifestPermissionEvaluation)
        self.assertEqual(report.plugin, "alpha")
        self.assertEqual(report.granted, frozenset({"network"}))
        self.assertEqual(report.missing, frozenset({"filesystem"}))
        self.assertEqual(report.denied, frozenset({"scheduler"}))
        self.assertEqual(report.unknown, frozenset())
        self.assertFalse(report.is_fully_granted)
        self.assertEqual(len(report.decisions), 3)
        self.assertEqual(
            [decision.capability for decision in report.decisions],
            ["filesystem", "network", "scheduler"],
        )
        self.assertFalse(report.decision_for("scheduler").allowed)  # type: ignore[union-attr]
        self.assertIsNone(report.decision_for("credentials"))

    def test_evaluate_manifest_requires_all_declared_capabilities_for_full_grant(self) -> None:
        manifest = make_manifest("alpha", frozenset({"network", "scheduler"}))
        policy = PermissionPolicy(grants={"alpha": {"network", "scheduler"}})

        report = policy.evaluate_manifest(manifest)
        empty_report = evaluate_manifest(make_manifest("beta"))

        self.assertTrue(report.is_fully_granted)
        self.assertEqual(report.missing, frozenset())
        self.assertEqual(report.denied, frozenset())
        self.assertTrue(empty_report.is_fully_granted)
        self.assertEqual(empty_report.decisions, ())

    def test_evaluate_manifest_uses_default_deny_policy_and_checks_types(self) -> None:
        manifest = make_manifest("alpha", frozenset({"network"}))

        report = evaluate_manifest(manifest)

        self.assertFalse(report.is_fully_granted)
        self.assertEqual(report.missing, frozenset({"network"}))
        with self.assertRaises(PluginManifestError) as caught:
            evaluate_manifest({"name": "alpha"})  # type: ignore[arg-type]
        self.assertIsInstance(caught.exception, PluginError)
        self.assertEqual(caught.exception.field, "manifest")
        with self.assertRaises(PluginPermissionError):
            evaluate_manifest(manifest, policy={})  # type: ignore[arg-type]

    def test_evaluate_manifest_json_serializable_report(self) -> None:
        manifest = make_manifest("alpha", frozenset({"network", "filesystem"}))
        policy = PermissionPolicy(grants={"alpha": {"network"}})

        payload = policy.evaluate_manifest(manifest).to_dict()

        json.dumps(payload)
        self.assertEqual(payload["plugin"], "alpha")
        self.assertEqual(payload["granted"], ["network"])
        self.assertEqual(payload["missing"], ["filesystem"])
        self.assertFalse(payload["is_fully_granted"])


class PermissionPolicySerializationTests(unittest.TestCase):
    def test_to_dict_and_from_dict_round_trip(self) -> None:
        policy = PermissionPolicy(
            grants={"zeta": {"network", "scheduler"}, "alpha": {"credentials"}},
            denials={"alpha": {"network"}},
            global_grants={"filesystem", "subprocess"},
            allow_high_risk_globally=True,
            default_allow=True,
        )

        payload = policy.to_dict()
        restored = PermissionPolicy.from_dict(payload)

        json.dumps(payload)
        self.assertEqual(payload["grants"]["zeta"], ["network", "scheduler"])
        self.assertEqual(payload["global_grants"], ["filesystem", "subprocess"])
        self.assertEqual(restored, policy)
        self.assertEqual(restored.to_dict(), payload)
        self.assertEqual(restored.decide("zeta", "network"), policy.decide("zeta", "network"))

    def test_minimal_dict_defaults_to_secure_deny_policy(self) -> None:
        policy = PermissionPolicy.from_dict({})

        self.assertEqual(policy, PermissionPolicy())
        self.assertEqual(
            policy.to_dict(),
            {
                "grants": {},
                "denials": {},
                "global_grants": [],
                "allow_high_risk_globally": False,
            },
        )

    def test_from_dict_rejects_invalid_fields_types_and_unknown_capabilities(self) -> None:
        invalid_payloads: list[tuple[str, Any, str]] = [
            ("not_mapping", [], "policy"),
            ("non_string_key", {1: []}, "policy"),
            ("unknown_field", {"default_deny": True}, "default_deny"),
            ("grants_not_mapping", {"grants": []}, "grants"),
            ("grant_not_collection", {"grants": {"alpha": "network"}}, "grants"),
            ("non_string_capability", {"grants": {"alpha": [42]}}, "grants"),
            ("unknown_grant", {"grants": {"alpha": ["gpu"]}}, "grants"),
            ("unknown_global", {"global_grants": ["root-shell"]}, "global_grants"),
            ("global_not_collection", {"global_grants": "network"}, "global_grants"),
            ("high_risk_not_bool", {"allow_high_risk_globally": 1}, "allow_high_risk_globally"),
            ("default_allow_not_bool", {"default_allow": "yes"}, "default_allow"),
            ("duplicate_alias", {"grants": {}, "granted": {}}, "grants"),
        ]
        for label, payload, field_name in invalid_payloads:
            with self.subTest(label=label):
                with self.assertRaises(PluginPermissionError) as caught:
                    PermissionPolicy.from_dict(payload)
                self.assertIsInstance(caught.exception, PluginError)
                self.assertEqual(caught.exception.field, field_name)
                self.assertEqual(caught.exception.details["field"], field_name)

    def test_constructor_rejects_invalid_inputs_with_clear_errors(self) -> None:
        with self.assertRaises(PluginPermissionError) as caught:
            PermissionPolicy(grants={"alpha": {"unknown"}})
        self.assertIn("unknown capability", str(caught.exception))
        with self.assertRaises(PluginPermissionError) as caught:
            PermissionPolicy(global_grants="network")
        self.assertEqual(caught.exception.field, "global_grants")
        with self.assertRaises(PluginPermissionError):
            PermissionPolicy(allow_high_risk_globally="true")  # type: ignore[arg-type]
        with self.assertRaises(PluginPermissionError):
            PermissionPolicy().decide("", "network")
        with self.assertRaises(PluginPermissionError):
            PermissionPolicy().decide("alpha", 123)  # type: ignore[arg-type]


class PluginPermissionRequireTests(unittest.TestCase):
    def test_require_returns_decision_when_allowed(self) -> None:
        policy = PermissionPolicy(grants={"alpha": {"network"}})

        decision = policy.require("alpha", "network")

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, REASON_PLUGIN_GRANT)

    def test_require_raises_plugin_permission_denied_with_decision_details(self) -> None:
        policy = PermissionPolicy(global_grants={"credentials"})

        with self.assertRaises(PluginPermissionDenied) as caught:
            policy.require("alpha", "credentials")

        error = caught.exception
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.code, "PLUGIN_PERMISSION_DENIED")
        self.assertFalse(error.decision.allowed)
        self.assertEqual(error.plugin, "alpha")
        self.assertEqual(error.capability, "credentials")
        self.assertEqual(error.reason, REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT)
        self.assertEqual(error.details["plugin"], "alpha")
        self.assertEqual(error.details["capability"], "credentials")
        self.assertEqual(
            error.details["reason"],
            REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
        )
        self.assertEqual(error.details["decision"], error.decision.to_dict())
        self.assertIn("alpha", str(error))
        self.assertIn("credentials", str(error))
        self.assertIn(REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT, str(error))


if __name__ == "__main__":
    unittest.main()

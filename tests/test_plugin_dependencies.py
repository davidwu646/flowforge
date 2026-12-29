"""Unit tests for plugin dependency constraint parsing and resolution."""

from __future__ import annotations

import unittest

from flowforge.plugins import (
    PluginConstraintError,
    PluginDependency,
    PluginDependencyError,
    PluginDependencyIssue,
    PluginDependencyResolutionError,
    PluginDependencyResult,
    PluginError,
    PluginManifest,
    PluginVersionError,
    SkippedDependency,
    VersionConstraint,
    parse_constraint,
    resolve_plugin_dependencies,
    satisfies,
)


def make_manifest(name: str, version: str = "1.0.0") -> PluginManifest:
    """Build a minimal valid manifest for dependency tests."""

    module_name = f"test_{name.replace('-', '_')}"
    return PluginManifest(
        name=name,
        version=version,
        api_version="1.0",
        description=f"Test plugin {name}",
        author="FlowForge Tests",
        entry_point=f"{module_name}:register",
    )


class ConstraintParsingTests(unittest.TestCase):
    """Tests for semantic-version constraint parsing and matching."""

    def test_exact_version_and_build_metadata(self) -> None:
        self.assertTrue(satisfies("1.2.3", "1.2.3"))
        self.assertTrue(satisfies("1.2.3+ci.7", "1.2.3"))
        self.assertTrue(satisfies("1.2.3", "==1.2.3"))
        self.assertFalse(satisfies("1.2.4", "1.2.3"))
        self.assertFalse(satisfies("1.2.3-alpha.1", "1.2.3"))

    def test_comparison_operators(self) -> None:
        cases = [
            (">=1.2.3", "1.2.3", True),
            (">=1.2.3", "1.2.2", False),
            (">1.2.3", "1.2.4", True),
            (">1.2.3", "1.2.3", False),
            ("<=1.2.3", "1.2.3", True),
            ("<=1.2.3", "1.2.4", False),
            ("<1.2.3", "1.2.2", True),
            ("<1.2.3", "1.2.3", False),
        ]
        for constraint, version, expected in cases:
            with self.subTest(constraint=constraint, version=version):
                self.assertEqual(satisfies(version, constraint), expected)

    def test_compatible_release_constraint(self) -> None:
        self.assertTrue(satisfies("1.2.3", "~=1.2.3"))
        self.assertTrue(satisfies("1.2.99", "~= 1.2.3"))
        self.assertFalse(satisfies("1.2.2", "~=1.2.3"))
        self.assertFalse(satisfies("1.3.0", "~=1.2.3"))
        self.assertTrue(satisfies("0.2.9", "~=0.2.3"))
        self.assertFalse(satisfies("0.3.0", "~=0.2.3"))

    def test_combined_constraints(self) -> None:
        constraint = ">=1.2.0, <2.0.0"
        self.assertTrue(satisfies("1.2.0", constraint))
        self.assertTrue(satisfies("1.9.9", constraint))
        self.assertFalse(satisfies("1.1.9", constraint))
        self.assertFalse(satisfies("2.0.0", constraint))

    def test_wildcard_constraint(self) -> None:
        self.assertTrue(satisfies("0.0.1", "*"))
        self.assertTrue(satisfies("9.8.7-rc.1", "*"))
        self.assertTrue(satisfies("1.5.0", "*, >=1.0.0"))
        self.assertFalse(satisfies("0.9.0", "*, >=1.0.0"))

    def test_parse_constraint_returns_structured_constraint(self) -> None:
        parsed = parse_constraint("  >=1.2.0, <2.0.0  ")
        self.assertIsInstance(parsed, VersionConstraint)
        self.assertEqual(parsed.raw, ">=1.2.0, <2.0.0")
        self.assertEqual([clause.operator for clause in parsed.clauses], [">=", "<"])
        self.assertEqual([clause.version for clause in parsed.clauses], ["1.2.0", "2.0.0"])
        self.assertEqual(str(parsed), ">=1.2.0, <2.0.0")
        self.assertTrue(satisfies("1.5.0", parsed))

    def test_parse_constraint_rejects_invalid_syntax(self) -> None:
        invalid = [
            "",
            "   ",
            ">=1.2",
            "1.2",
            "~1.2.3",
            "^1.2.3",
            "!=1.2.3",
            ">=1.2.3,",
            ",<2.0.0",
            ">=1.2.3 <2.0.0",
            ">=",
            "*.*",
        ]
        for constraint in invalid:
            with self.subTest(constraint=constraint):
                with self.assertRaises(PluginConstraintError) as raised:
                    parse_constraint(constraint)
                self.assertIsInstance(raised.exception, PluginError)
                self.assertIsInstance(raised.exception, ValueError)
                self.assertEqual(raised.exception.issues[0].code, "invalid_constraint")

        with self.assertRaises(PluginConstraintError):
            parse_constraint(None)  # type: ignore[arg-type]

    def test_satisfies_rejects_invalid_version(self) -> None:
        for version in ("1.2", "v1.2.3", "1.2.3-", "not-a-version"):
            with self.subTest(version=version):
                with self.assertRaises(PluginVersionError) as raised:
                    satisfies(version, "*")
                self.assertIsInstance(raised.exception, PluginDependencyError)
                self.assertIsInstance(raised.exception, ValueError)

    def test_prerelease_precedence(self) -> None:
        ordered = [
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
        ]
        for lower, higher in zip(ordered, ordered[1:]):
            with self.subTest(lower=lower, higher=higher):
                self.assertTrue(satisfies(higher, f">{lower}"))
                self.assertFalse(satisfies(lower, f">={higher}"))
        self.assertTrue(satisfies("1.0.0", ">=1.0.0-rc.1"))
        self.assertFalse(satisfies("1.0.0-rc.1", ">=1.0.0"))

    def test_prerelease_range_bounds_follow_semver_order(self) -> None:
        self.assertTrue(satisfies("2.0.0-alpha.1", "<2.0.0"))
        self.assertFalse(satisfies("2.0.0", "<2.0.0"))
        self.assertTrue(satisfies("1.0.0-rc.1", "<1.0.0"))
        self.assertFalse(satisfies("2.0.0-alpha.1", ">=2.0.0, <3.0.0"))


class DependencyDeclarationTests(unittest.TestCase):
    """Tests for PluginDependency values and aliases."""

    def test_plugin_dependency_defaults_aliases_and_validation(self) -> None:
        default = PluginDependency("base")
        self.assertEqual(default.name, "base")
        self.assertEqual(default.plugin, "base")
        self.assertEqual(default.constraint, "*")
        self.assertEqual(default.version_constraint, "*")
        self.assertFalse(default.optional)

        aliased = PluginDependency(
            plugin="core",
            version_constraint=">=1.0.0",
            optional=True,
        )
        self.assertEqual(aliased.name, "core")
        self.assertEqual(aliased.constraint, ">=1.0.0")
        self.assertTrue(aliased.optional)

        with self.assertRaises(PluginDependencyError) as raised:
            PluginDependency("Invalid_Name")
        self.assertIsInstance(raised.exception, PluginError)

        with self.assertRaises(TypeError):
            PluginDependency("core", plugin="other")


class DependencyResolutionTests(unittest.TestCase):
    """Tests for deterministic resolution and aggregated error reporting."""

    def test_topological_resolution_is_deterministic_and_layered(self) -> None:
        manifests = [
            make_manifest("beta"),
            make_manifest("omega"),
            make_manifest("base"),
            make_manifest("alpha"),
        ]
        dependencies = {
            "beta": [PluginDependency("base")],
            "alpha": [PluginDependency("base")],
        }

        result = resolve_plugin_dependencies(manifests, dependencies)
        self.assertIsInstance(result, PluginDependencyResult)
        self.assertEqual(result.layers, (("base", "omega"), ("alpha", "beta")))
        self.assertEqual(result.order, ("base", "omega", "alpha", "beta"))
        self.assertEqual(result.installation_order, result.order)
        self.assertEqual(result.levels, result.layers)
        self.assertEqual(result.skipped, ())

        reversed_result = resolve_plugin_dependencies(
            list(reversed(manifests)),
            {"alpha": dependencies["alpha"], "beta": dependencies["beta"]},
        )
        self.assertEqual(reversed_result, result)

    def test_transitive_dependencies_precede_dependents(self) -> None:
        manifests = [
            make_manifest("core"),
            make_manifest("ui"),
            make_manifest("app"),
        ]
        dependencies = {
            "app": [PluginDependency("ui"), PluginDependency("core")],
            "ui": PluginDependency("core"),
        }

        result = resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual(result.layers, (("core",), ("ui",), ("app",)))
        self.assertEqual(result.order, ("core", "ui", "app"))

    def test_missing_required_dependency_is_reported(self) -> None:
        manifests = [make_manifest("app")]
        dependencies = {
            "app": [PluginDependency("missing-plugin", ">=1.0.0")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        self.assertIsInstance(raised.exception, PluginError)
        self.assertEqual(len(raised.exception.issues), 1)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "missing_dependency")
        self.assertEqual(issue.plugin, "app")
        self.assertEqual(issue.dependency, "missing-plugin")
        self.assertEqual(issue.constraint, ">=1.0.0")
        self.assertIn("missing-plugin", str(raised.exception))

    def test_version_mismatch_reports_requirement_and_actual(self) -> None:
        manifests = [make_manifest("app"), make_manifest("base", "1.5.0")]
        dependencies = {
            "app": [PluginDependency("base", ">=2.0.0,<3.0.0")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "unsatisfied_version")
        self.assertEqual(issue.constraint, ">=2.0.0,<3.0.0")
        self.assertEqual(issue.requirement, ">=2.0.0,<3.0.0")
        self.assertEqual(issue.actual_version, "1.5.0")
        self.assertEqual(issue.actual, "1.5.0")
        self.assertIn(">=2.0.0,<3.0.0", issue.message)
        self.assertIn("1.5.0", issue.message)

    def test_self_dependency_is_reported_even_when_optional(self) -> None:
        manifests = [make_manifest("app")]
        dependencies = {
            "app": [PluginDependency("app", "*", optional=True)],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual([issue.code for issue in raised.exception.issues], ["self_dependency"])
        self.assertEqual(raised.exception.issues[0].plugin, "app")
        self.assertEqual(raised.exception.issues[0].dependency, "app")

    def test_duplicate_plugin_names_are_reported(self) -> None:
        manifests = [
            make_manifest("duplicate", "1.0.0"),
            make_manifest("duplicate", "2.0.0"),
        ]

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, {})
        self.assertEqual(len(raised.exception.issues), 1)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "duplicate_plugin")
        self.assertEqual(issue.plugin, "duplicate")
        self.assertIn("1.0.0", issue.message)
        self.assertIn("2.0.0", issue.message)

    def test_dependency_cycle_reports_canonical_path(self) -> None:
        manifests = [
            make_manifest("a"),
            make_manifest("b"),
            make_manifest("c"),
            make_manifest("independent"),
        ]
        dependencies = {
            "a": [PluginDependency("b")],
            "b": [PluginDependency("c")],
            "c": [PluginDependency("a")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual(len(raised.exception.issues), 1)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "dependency_cycle")
        self.assertEqual(issue.cycle_path, ("a", "b", "c", "a"))
        self.assertEqual(issue.cycle, issue.cycle_path)
        self.assertIn("a -> b -> c -> a", issue.message)

    def test_multiple_disjoint_cycles_are_all_reported(self) -> None:
        manifests = [make_manifest(name) for name in ("a", "b", "c", "d")]
        dependencies = {
            "a": [PluginDependency("b")],
            "b": [PluginDependency("a")],
            "c": [PluginDependency("d")],
            "d": [PluginDependency("c")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        cycles = [issue.cycle_path for issue in raised.exception.issues]
        self.assertEqual(cycles, [("a", "b", "a"), ("c", "d", "c")])

    def test_optional_missing_and_unsatisfied_dependencies_are_skipped(self) -> None:
        manifests = [
            make_manifest("app"),
            make_manifest("base"),
            make_manifest("old-optional", "1.0.0"),
        ]
        dependencies = {
            "app": [
                PluginDependency("base", ">=1.0.0"),
                PluginDependency("missing-optional", "*", optional=True),
                PluginDependency("old-optional", ">=2.0.0", optional=True),
            ]
        }

        result = resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual(result.order, ("base", "old-optional", "app"))
        self.assertEqual(len(result.skipped), 2)
        first, second = result.skipped
        self.assertIsInstance(first, SkippedDependency)
        self.assertEqual(first.owner, "app")
        self.assertEqual(first.plugin, "app")
        self.assertEqual(first.name, "missing-optional")
        self.assertEqual(first.reason, "missing")
        self.assertIsNone(first.actual_version)
        self.assertEqual(second.name, "old-optional")
        self.assertEqual(second.constraint, ">=2.0.0")
        self.assertEqual(second.reason, "unsatisfied_version")
        self.assertEqual(second.actual_version, "1.0.0")
        self.assertEqual(result.skipped_dependencies, result.skipped)

    def test_optional_satisfied_dependency_contributes_graph_edge(self) -> None:
        manifests = [make_manifest("app"), make_manifest("base", "1.5.0")]
        dependencies = {
            "app": [PluginDependency("base", ">=1.0.0", optional=True)],
        }

        result = resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual(result.layers, (("base",), ("app",)))
        self.assertEqual(result.order, ("base", "app"))
        self.assertEqual(result.skipped, ())

    def test_invalid_constraint_is_aggregated_during_resolution(self) -> None:
        manifests = [make_manifest("app"), make_manifest("base")]
        dependencies = {
            "app": [PluginDependency("base", "=1.0.0")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        self.assertEqual(len(raised.exception.issues), 1)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "invalid_constraint")
        self.assertEqual(issue.plugin, "app")
        self.assertEqual(issue.dependency, "base")
        self.assertEqual(issue.constraint, "=1.0.0")

    def test_resolution_aggregates_all_error_categories(self) -> None:
        manifests = [
            make_manifest("app"),
            make_manifest("base", "1.0.0"),
            make_manifest("duplicate", "1.0.0"),
            make_manifest("duplicate", "2.0.0"),
            make_manifest("alpha"),
            make_manifest("beta"),
        ]
        dependencies = {
            "app": [
                PluginDependency("missing-plugin", ">=1.0.0"),
                PluginDependency("base", ">=2.0.0"),
                PluginDependency("base", "not-a-constraint", optional=True),
                PluginDependency("app", "*"),
            ],
            "alpha": [PluginDependency("beta")],
            "beta": [PluginDependency("alpha")],
        }

        with self.assertRaises(PluginDependencyResolutionError) as raised:
            resolve_plugin_dependencies(manifests, dependencies)
        issues = raised.exception.issues
        self.assertEqual(
            {issue.code for issue in issues},
            {
                "duplicate_plugin",
                "missing_dependency",
                "unsatisfied_version",
                "invalid_constraint",
                "self_dependency",
                "dependency_cycle",
            },
        )
        self.assertIn("6 issues", str(raised.exception))
        self.assertTrue(all(isinstance(issue, PluginDependencyIssue) for issue in issues))

    def test_empty_resolution_and_serialization(self) -> None:
        result = resolve_plugin_dependencies([], {})
        self.assertEqual(result.order, ())
        self.assertEqual(result.layers, ())
        self.assertEqual(result.skipped, ())
        self.assertEqual(
            result.to_dict(),
            {"order": [], "layers": [], "skipped": []},
        )


if __name__ == "__main__":
    unittest.main()

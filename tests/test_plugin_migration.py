"""Tests for plugin state migration chains and rollback behavior."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from typing import Any

from flowforge.plugins import (
    MigrationRegistry,
    MigrationResult,
    PluginConflictError,
    PluginError,
    PluginMigration,
    PluginMigrationConflictError,
    PluginMigrationDowngradeError,
    PluginMigrationError,
    PluginMigrationExecutionError,
    PluginMigrationGapError,
    PluginMigrationPathError,
    PluginMigrationResult,
)


def make_step(
    plugin: str = "demo",
    from_version: int = 1,
    *,
    description: str = "",
    key: str = "version",
) -> PluginMigration:
    """Build a migration step that records the resulting version."""

    def migrate(state: dict[str, Any]) -> dict[str, Any]:
        updated = dict(state)
        updated[key] = from_version + 1
        return updated

    return PluginMigration(
        plugin=plugin,
        from_version=from_version,
        to_version=from_version + 1,
        migrate=migrate,
        description=description,
    )


def make_chain(
    plugin: str = "demo",
    start: int = 1,
    end: int = 4,
) -> MigrationRegistry:
    """Build a registry containing every step from ``start`` to ``end``."""

    registry = MigrationRegistry()
    for version in range(start, end):
        registry.register(make_step(plugin, version))
    return registry


class PluginMigrationValidationTests(unittest.TestCase):
    """Tests for migration declaration validation and aliases."""

    def test_plugin_migration_accepts_valid_fields_and_aliases(self) -> None:
        def migrate(state: dict[str, Any]) -> dict[str, Any]:
            return {**state, "migrated": True}

        migration = PluginMigration(
            plugin_name="demo-plugin",
            from_version=0,
            to_version=1,
            function=migrate,
            description="Initial migration",
        )

        self.assertEqual(migration.plugin, "demo-plugin")
        self.assertEqual(migration.plugin_name, "demo-plugin")
        self.assertEqual(migration.from_version, 0)
        self.assertEqual(migration.to_version, 1)
        self.assertIs(migration.migrate, migrate)
        self.assertIs(migration.function, migrate)
        self.assertEqual(migration.description, "Initial migration")
        self.assertEqual(migration.label, "0->1")
        self.assertEqual(
            migration.to_dict(),
            {
                "plugin": "demo-plugin",
                "from_version": 0,
                "to_version": 1,
                "description": "Initial migration",
            },
        )
        with self.assertRaises(FrozenInstanceError):
            migration.from_version = 2  # type: ignore[misc]

    def test_plugin_migration_requires_exactly_one_version_step(self) -> None:
        def migrate(state: dict[str, Any]) -> dict[str, Any]:
            return state

        cases = [
            (1, 3, "non_consecutive_version"),
            (1, 1, "non_consecutive_version"),
            (2, 1, "non_consecutive_version"),
        ]
        for from_version, to_version, reason in cases:
            with self.subTest(from_version=from_version, to_version=to_version):
                with self.assertRaises(PluginMigrationError) as caught:
                    PluginMigration(
                        plugin="demo",
                        from_version=from_version,
                        to_version=to_version,
                        migrate=migrate,
                    )
                error = caught.exception
                self.assertIsInstance(error, PluginError)
                self.assertIsInstance(error, ValueError)
                self.assertEqual(error.field, "to_version")
                self.assertEqual(error.reason, reason)
                self.assertEqual(
                    error.details["expected_to_version"],
                    from_version + 1,
                )

    def test_plugin_migration_validates_field_types(self) -> None:
        def migrate(state: dict[str, Any]) -> dict[str, Any]:
            return state

        cases: list[tuple[dict[str, Any], str, str]] = [
            ({"plugin": "   ", "from_version": 1, "to_version": 2}, "plugin", "empty"),
            ({"plugin": 42, "from_version": 1, "to_version": 2}, "plugin", "invalid_type"),
            ({"plugin": "demo", "from_version": True, "to_version": 2}, "from_version", "invalid_type"),
            ({"plugin": "demo", "from_version": "1", "to_version": 2}, "from_version", "invalid_type"),
            ({"plugin": "demo", "from_version": -1, "to_version": 0}, "from_version", "negative_version"),
            ({"plugin": "demo", "from_version": 1, "to_version": 2, "migrate": 42}, "migrate", "invalid_type"),
            ({"plugin": "demo", "from_version": 1, "to_version": 2, "description": None}, "description", "invalid_type"),
        ]
        for overrides, field, reason in cases:
            with self.subTest(field=field, reason=reason, overrides=overrides):
                values: dict[str, Any] = {
                    "plugin": "demo",
                    "from_version": 1,
                    "to_version": 2,
                    "migrate": migrate,
                }
                values.update(overrides)
                with self.assertRaises(PluginMigrationError) as caught:
                    PluginMigration(**values)
                self.assertEqual(caught.exception.field, field)
                self.assertEqual(caught.exception.reason, reason)

        with self.assertRaises(TypeError):
            PluginMigration("demo", 1, 2, migrate, plugin_name="other")
        with self.assertRaises(TypeError):
            PluginMigration("demo", 1, 2, migrate, function=migrate)
        with self.assertRaises(TypeError):
            PluginMigration()


class MigrationRegistryPlanningTests(unittest.TestCase):
    """Tests for registration, ordering, gaps, and migration plans."""

    def test_register_manages_migrations_per_plugin_in_order(self) -> None:
        registry = MigrationRegistry()
        step_three = make_step("demo", 3)
        step_one = make_step("demo", 1)
        step_two = make_step("demo", 2)
        other = make_step("other", 1)

        for step in (step_three, step_one, step_two, other):
            self.assertIs(registry.register(step), step)

        self.assertEqual(len(registry), 4)
        self.assertEqual(registry.plugins(), ["demo", "other"])
        self.assertEqual(
            registry.migrations("demo"),
            [step_one, step_two, step_three],
        )
        self.assertEqual(registry.migrations("missing"), [])
        self.assertIsInstance(step_one, PluginMigration)

    def test_register_rejects_duplicate_from_version_and_invalid_values(self) -> None:
        registry = MigrationRegistry()
        original = make_step("demo", 1, description="first")
        registry.register(original)

        with self.assertRaises(PluginMigrationConflictError) as caught:
            registry.register(make_step("demo", 1, description="duplicate"))

        error = caught.exception
        self.assertIsInstance(error, PluginError)
        self.assertIsInstance(error, PluginConflictError)
        self.assertIsInstance(error, PluginMigrationError)
        self.assertEqual(error.name, "demo")
        self.assertEqual(error.from_version, 1)
        self.assertEqual(error.details["reason"], "duplicate_migration")
        self.assertEqual(registry.migrations("demo"), [original])

        registry.register(make_step("demo", 2))
        registry.register(make_step("other", 1))
        self.assertEqual(len(registry), 3)

        with self.assertRaises(PluginMigrationError) as invalid:
            registry.register("not-a-migration")  # type: ignore[arg-type]
        self.assertEqual(invalid.exception.field, "migration")
        self.assertEqual(invalid.exception.reason, "invalid_type")

    def test_plan_returns_ordered_steps_for_upgrade_path(self) -> None:
        registry = make_chain("demo", 1, 4)
        registry.register(make_step("demo", 4))

        plan = registry.plan("demo", 1, 4)

        self.assertIsInstance(plan, list)
        self.assertEqual([step.label for step in plan], ["1->2", "2->3", "3->4"])
        self.assertEqual(
            [step.from_version for step in plan],
            [1, 2, 3],
        )
        self.assertEqual(
            registry.plan("demo", 2, 4),
            [plan[1], plan[2]],
        )

    def test_plan_returns_empty_list_when_versions_are_equal(self) -> None:
        registry = make_chain("demo", 1, 3)

        self.assertEqual(registry.plan("demo", 2, 2), [])
        self.assertEqual(registry.plan("unregistered", 7, 7), [])

    def test_plan_rejects_downgrade_with_explanation(self) -> None:
        registry = make_chain("demo", 1, 4)

        with self.assertRaises(PluginMigrationDowngradeError) as caught:
            registry.plan("demo", 3, 1)

        error = caught.exception
        self.assertIsInstance(error, PluginMigrationPathError)
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.current, 3)
        self.assertEqual(error.target, 1)
        self.assertEqual(error.reason, "downgrade_not_supported")
        self.assertEqual(error.details["direction"], "downgrade")
        self.assertIn("only upgrades are supported", str(error))

    def test_plan_reports_every_missing_step(self) -> None:
        registry = MigrationRegistry()
        registry.register(make_step("demo", 1))
        registry.register(make_step("demo", 3))

        with self.assertRaises(PluginMigrationGapError) as caught:
            registry.plan("demo", 1, 5)

        error = caught.exception
        self.assertIsInstance(error, PluginMigrationPathError)
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.current, 1)
        self.assertEqual(error.target, 5)
        self.assertEqual(error.missing_versions, (2, 4))
        self.assertEqual(error.missing_edges, ((2, 3), (4, 5)))
        self.assertEqual(error.missing_steps, ("2->3", "4->5"))
        self.assertEqual(error.details["missing_versions"], [2, 4])
        self.assertEqual(error.details["missing_steps"], ["2->3", "4->5"])
        self.assertEqual(error.reason, "missing_migration_path")
        self.assertIn("2->3", str(error))
        self.assertIn("4->5", str(error))

    def test_detect_gaps_reports_missing_versions(self) -> None:
        registry = MigrationRegistry()
        registry.register(make_step("demo", 1))
        registry.register(make_step("demo", 3))

        self.assertEqual(registry.detect_gaps("demo", 1, 5), [2, 4])
        self.assertEqual(registry.detect_gaps("demo", 1, 1), [])
        self.assertEqual(registry.detect_gaps("unknown", 1, 3), [1, 2])
        with self.assertRaises(PluginMigrationDowngradeError):
            registry.detect_gaps("demo", 3, 1)

    def test_plan_validates_plugin_and_version_inputs(self) -> None:
        registry = make_chain("demo", 1, 3)
        cases = [
            ("", 1, 2, "plugin", "empty"),
            (42, 1, 2, "plugin", "invalid_type"),
            ("demo", True, 2, "current", "invalid_type"),
            ("demo", 1, "2", "target", "invalid_type"),
            ("demo", -1, 2, "current", "negative_version"),
        ]
        for plugin, current, target, field, reason in cases:
            with self.subTest(field=field, reason=reason):
                with self.assertRaises(PluginMigrationError) as caught:
                    registry.plan(plugin, current, target)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, field)
                self.assertEqual(caught.exception.reason, reason)


class MigrationExecutionTests(unittest.TestCase):
    """Tests for applying migrations, isolation, dry runs, and rollback."""

    def test_apply_executes_steps_and_returns_structured_result(self) -> None:
        calls: list[str] = []
        registry = MigrationRegistry()
        for version in range(1, 4):
            def migrate(
                state: dict[str, Any],
                current_version: int = version,
            ) -> dict[str, Any]:
                calls.append(f"{current_version}->{current_version + 1}")
                state.setdefault("log", []).append(current_version)
                state["version"] = current_version + 1
                return state

            registry.register(
                PluginMigration(
                    "demo",
                    version,
                    version + 1,
                    migrate,
                    f"upgrade to {version + 1}",
                )
            )

        original = {"version": 1, "log": [], "meta": {"tags": ["a"]}}
        result = registry.apply("demo", original, 1, 4)

        self.assertIsInstance(result, MigrationResult)
        self.assertIs(MigrationResult, PluginMigrationResult)
        self.assertEqual(result.plugin, "demo")
        self.assertEqual(result.from_version, 1)
        self.assertEqual(result.to_version, 4)
        self.assertEqual(result.steps, registry.plan("demo", 1, 4))
        self.assertEqual(result.executed_steps, result.steps)
        self.assertEqual(result.state, result.final_state)
        self.assertEqual(
            result.state,
            {"version": 4, "log": [1, 2, 3], "meta": {"tags": ["a"]}},
        )
        self.assertFalse(result.dry_run)
        self.assertEqual(calls, ["1->2", "2->3", "3->4"])
        self.assertEqual(original, {"version": 1, "log": [], "meta": {"tags": ["a"]}})
        self.assertIsNot(result.state, original)
        self.assertIsNot(result.state["log"], original["log"])
        self.assertEqual(
            result.to_dict(),
            {
                "plugin": "demo",
                "from_version": 1,
                "to_version": 4,
                "steps": [step.to_dict() for step in result.steps],
                "state": result.state,
                "dry_run": False,
            },
        )

    def test_apply_isolates_each_step_and_the_caller_state(self) -> None:
        received: list[dict[str, Any]] = []
        registry = MigrationRegistry()

        def first(state: dict[str, Any]) -> dict[str, Any]:
            received.append(state)
            state["nested"]["items"].append(2)
            return state

        def second(state: dict[str, Any]) -> dict[str, Any]:
            received.append(state)
            state["nested"]["items"].append(3)
            state["seen"] = list(state["nested"]["items"])
            return state

        registry.register(PluginMigration("demo", 1, 2, first))
        registry.register(PluginMigration("demo", 2, 3, second))
        original = {"nested": {"items": [1]}}

        result = registry.apply("demo", original, 1, 3)

        self.assertEqual(original, {"nested": {"items": [1]}})
        self.assertEqual(len(received), 2)
        self.assertIsNot(received[0], received[1])
        self.assertEqual(received[0]["nested"]["items"], [1, 2])
        self.assertEqual(received[1]["nested"]["items"], [1, 2, 3])
        self.assertEqual(
            result.state,
            {"nested": {"items": [1, 2, 3]}, "seen": [1, 2, 3]},
        )
        self.assertIsNot(result.state["nested"], received[1]["nested"])

    def test_apply_equal_versions_returns_empty_plan_and_state_copy(self) -> None:
        registry = MigrationRegistry()
        original = {"nested": {"items": [1]}}

        result = registry.apply("unknown", original, 5, 5)

        self.assertEqual(result.steps, [])
        self.assertEqual(result.executed_steps, [])
        self.assertEqual(result.state, original)
        self.assertIsNot(result.state, original)
        self.assertIsNot(result.state["nested"], original["nested"])
        self.assertFalse(result.dry_run)

    def test_apply_dry_run_returns_plan_without_calling_migrations(self) -> None:
        calls: list[int] = []
        registry = MigrationRegistry()

        def migrate(state: dict[str, Any]) -> dict[str, Any]:
            calls.append(1)
            raise AssertionError("dry run must not invoke migrations")

        registry.register(PluginMigration("demo", 1, 2, migrate))
        registry.register(PluginMigration("demo", 2, 3, migrate))
        original = {"nested": {"items": [1]}}

        result = registry.apply("demo", original, 1, 3, dry_run=True)

        self.assertTrue(result.dry_run)
        self.assertEqual(calls, [])
        self.assertEqual(result.steps, registry.plan("demo", 1, 3))
        self.assertEqual(result.executed_steps, [])
        self.assertEqual(result.state, original)
        self.assertIsNot(result.state, original)
        self.assertIsNot(result.state["nested"], original["nested"])

    def test_apply_rolls_back_and_reports_failed_and_completed_steps(self) -> None:
        calls: list[int] = []
        registry = MigrationRegistry()

        def first(state: dict[str, Any]) -> dict[str, Any]:
            calls.append(1)
            state["nested"]["count"] += 1
            state["steps"].append(1)
            return state

        def second(state: dict[str, Any]) -> dict[str, Any]:
            calls.append(2)
            state["steps"].append(2)
            raise RuntimeError("broken migration")

        def third(state: dict[str, Any]) -> dict[str, Any]:
            calls.append(3)
            return state

        step_one = registry.register(PluginMigration("demo", 1, 2, first))
        step_two = registry.register(PluginMigration("demo", 2, 3, second))
        registry.register(PluginMigration("demo", 3, 4, third))
        original = {"nested": {"count": 0}, "steps": []}

        with self.assertRaises(PluginMigrationExecutionError) as caught:
            registry.apply("demo", original, 1, 4)

        error = caught.exception
        self.assertIsInstance(error, PluginMigrationError)
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.failed_step, step_two)
        self.assertEqual(error.completed_steps, (step_one,))
        self.assertEqual(error.state, original)
        self.assertEqual(error.rolled_back_state, original)
        self.assertIsNot(error.state, original)
        self.assertIsNot(error.state["nested"], original["nested"])
        self.assertIsInstance(error.__cause__, RuntimeError)
        self.assertEqual(error.error_type, "RuntimeError")
        self.assertEqual(error.reason, "migration_failed")
        self.assertEqual(error.details["failed_step"], "2->3")
        self.assertEqual(error.details["completed_steps"], ["1->2"])
        self.assertEqual(error.details["rolled_back_state"], original)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(original, {"nested": {"count": 0}, "steps": []})

    def test_apply_rejects_non_dict_step_results_and_rolls_back(self) -> None:
        for invalid_result in ([], None, "not-a-dict", 42):
            with self.subTest(invalid_result=invalid_result):
                registry = MigrationRegistry()
                first = registry.register(
                    PluginMigration(
                        "demo",
                        1,
                        2,
                        lambda state: {**state, "one": True},
                    )
                )
                second = registry.register(
                    PluginMigration(
                        "demo",
                        2,
                        3,
                        lambda state, value=invalid_result: value,
                    )
                )
                original = {"value": 1}

                with self.assertRaises(PluginMigrationExecutionError) as caught:
                    registry.apply("demo", original, 1, 3)

                error = caught.exception
                self.assertEqual(error.failed_step, second)
                self.assertEqual(error.completed_steps, (first,))
                self.assertEqual(error.reason, "invalid_return_type")
                self.assertEqual(error.details["output_type"], type(invalid_result).__name__)
                self.assertEqual(error.state, original)
                self.assertEqual(original, {"value": 1})

    def test_apply_validates_state_and_dry_run_arguments(self) -> None:
        registry = make_chain("demo", 1, 2)

        with self.assertRaises(PluginMigrationError) as state_error:
            registry.apply("demo", ["not", "a", "mapping"], 1, 2)  # type: ignore[arg-type]
        self.assertEqual(state_error.exception.field, "state")
        self.assertEqual(state_error.exception.reason, "invalid_type")

        with self.assertRaises(PluginMigrationError) as dry_run_error:
            registry.apply("demo", {}, 1, 2, dry_run="yes")  # type: ignore[arg-type]
        self.assertEqual(dry_run_error.exception.field, "dry_run")
        self.assertEqual(dry_run_error.exception.reason, "invalid_type")

    def test_multiple_plugins_have_independent_migration_chains(self) -> None:
        registry = MigrationRegistry()
        registry.register(make_step("alpha", 1, key="alpha_version"))
        registry.register(make_step("beta", 1, key="beta_version"))
        registry.register(make_step("beta", 2, key="beta_version"))

        alpha = registry.apply("alpha", {"plugin": "alpha"}, 1, 2)
        beta = registry.apply("beta", {"plugin": "beta"}, 1, 3)

        self.assertEqual(alpha.state, {"plugin": "alpha", "alpha_version": 2})
        self.assertEqual(
            beta.state,
            {"plugin": "beta", "beta_version": 3},
        )
        self.assertEqual(len(registry.plan("alpha", 1, 2)), 1)
        self.assertEqual(len(registry.plan("beta", 1, 3)), 2)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for variable inheritance, cycles, secrets, diffs, and requirements."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge.environments import (
    EnvVariable,
    Environment,
    EnvironmentTier,
    ProtectionLevel,
    RequiredVariableError,
    UnknownEnvironmentError,
    VariableCycleError,
    VariableNotFoundError,
    VariableStore,
    VariableValidationError,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def environment(
    identifier: str,
    *,
    tier: EnvironmentTier = EnvironmentTier.CUSTOM,
    parent_id: str | None = None,
) -> Environment:
    return Environment(
        id=identifier,
        name=identifier.title(),
        tier=tier,
        protection_level=ProtectionLevel.STANDARD,
        created_at=T0,
        parent_id=parent_id,
    )


def make_store() -> VariableStore:
    return VariableStore(
        {
            "dev": environment("dev", tier=EnvironmentTier.DEV),
            "staging": environment(
                "staging",
                tier=EnvironmentTier.STAGING,
                parent_id="dev",
            ),
            "prod": environment(
                "prod",
                tier=EnvironmentTier.PROD,
                parent_id="staging",
            ),
        }
    )


class VariableStoreBasicsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = make_store()

    def test_set_and_get_direct_variable(self) -> None:
        variable = self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.assertEqual(variable.value, "http://dev")
        self.assertEqual(self.store.get("dev", "API_URL"), variable)

    def test_get_missing_returns_none(self) -> None:
        self.assertIsNone(self.store.get("dev", "MISSING_KEY"))

    def test_set_updates_existing(self) -> None:
        self.store.set("dev", "API_URL", "one", updated_by="alice")
        updated = self.store.set("dev", "API_URL", "two", updated_by="bob")
        self.assertEqual(updated.value, "two")
        self.assertEqual(self.store.get("dev", "API_URL").value, "two")  # type: ignore[union-attr]

    def test_set_rejects_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.store.set("missing", "API_URL", "x", updated_by="alice")

    def test_get_rejects_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.store.get("missing", "API_URL")

    def test_delete_removes_direct_variable(self) -> None:
        self.store.set("dev", "API_URL", "one", updated_by="alice")
        self.assertTrue(self.store.delete("dev", "API_URL"))
        self.assertIsNone(self.store.get("dev", "API_URL"))

    def test_delete_missing_returns_false(self) -> None:
        self.assertFalse(self.store.delete("dev", "MISSING_KEY"))

    def test_direct_variables_sorted_copy(self) -> None:
        self.store.set("dev", "Z_KEY", "z", updated_by="alice")
        self.store.set("dev", "A_KEY", "a", updated_by="alice")
        direct = self.store.direct_variables("dev")
        self.assertEqual(list(direct), ["A_KEY", "Z_KEY"])

    def test_environments_sorted(self) -> None:
        self.assertEqual(
            [env.id for env in self.store.environments()],
            ["dev", "prod", "staging"],
        )

    def test_register_environment_is_idempotent(self) -> None:
        self.store.register_environment(environment("dev", tier=EnvironmentTier.DEV))
        self.assertEqual(len(self.store.environments()), 3)

    def test_register_rejects_non_environment(self) -> None:
        with self.assertRaises(VariableValidationError):
            self.store.register_environment("dev")  # type: ignore[arg-type]

    def test_unregister_removes_variables(self) -> None:
        self.store.set("dev", "API_URL", "one", updated_by="alice")
        self.store.unregister_environment("dev")
        with self.assertRaises(UnknownEnvironmentError):
            self.store.environment("dev")

    def test_set_variable_accepts_model(self) -> None:
        variable = EnvVariable("API_URL", "one", False, T0, "alice")
        self.assertEqual(self.store.set_variable("dev", variable), variable)

    def test_set_variable_rejects_other_type(self) -> None:
        with self.assertRaises(VariableValidationError):
            self.store.set_variable("dev", "bad")  # type: ignore[arg-type]

    def test_set_uses_injected_clock(self) -> None:
        store = VariableStore({"dev": environment("dev")}, clock=lambda: T0)
        variable = store.set("dev", "API_URL", "one", updated_by="alice")
        self.assertEqual(variable.updated_at, T0)


class InheritanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = make_store()

    def test_chain_order(self) -> None:
        self.assertEqual(self.store.chain("prod"), ("prod", "staging", "dev"))

    def test_resolve_falls_back_to_parent(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.assertEqual(self.store.resolve("API_URL", "prod"), "http://dev")

    def test_resolve_prefers_nearest_environment(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("staging", "API_URL", "http://staging", updated_by="alice")
        self.assertEqual(self.store.resolve("API_URL", "prod"), "http://staging")

    def test_resolve_prefers_local_override(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("prod", "API_URL", "https://prod", updated_by="alice")
        self.assertEqual(self.store.resolve("API_URL", "prod"), "https://prod")

    def test_resolve_missing_raises(self) -> None:
        with self.assertRaises(VariableNotFoundError) as context:
            self.store.resolve("MISSING_KEY", "prod")
        self.assertEqual(context.exception.key, "MISSING_KEY")
        self.assertEqual(context.exception.environment, "prod")

    def test_get_resolve_inherited(self) -> None:
        variable = self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.assertEqual(self.store.get("prod", "API_URL", resolve_inherited=True), variable)

    def test_get_default_does_not_resolve_inherited(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.assertIsNone(self.store.get("prod", "API_URL"))

    def test_resolve_all_marks_source(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("staging", "STAGE_FLAG", "1", updated_by="alice")
        resolved = self.store.resolve_all("prod")
        self.assertEqual(resolved["API_URL"].source_environment, "dev")
        self.assertEqual(resolved["STAGE_FLAG"].source_environment, "staging")

    def test_resolve_all_override_marks_override_source(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("prod", "API_URL", "https://prod", updated_by="alice")
        resolved = self.store.resolve_all("prod")
        self.assertEqual(resolved["API_URL"].source_environment, "prod")

    def test_resolve_all_values(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.assertEqual(self.store.resolve_all_values("prod"), {"API_URL": "http://dev"})

    def test_delete_local_reveals_parent_value(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("prod", "API_URL", "https://prod", updated_by="alice")
        self.store.delete("prod", "API_URL")
        self.assertEqual(self.store.resolve("API_URL", "prod"), "http://dev")

    def test_delete_parent_affects_child(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.delete("dev", "API_URL")
        with self.assertRaises(VariableNotFoundError):
            self.store.resolve("API_URL", "prod")

    def test_set_parent_changes_chain(self) -> None:
        updated = self.store.set_parent("staging", None)
        self.assertIsNone(updated.parent_id)
        self.assertEqual(self.store.chain("prod"), ("prod", "staging"))

    def test_set_parent_rejects_unknown_parent(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.store.set_parent("staging", "missing")

    def test_set_parent_rejects_self(self) -> None:
        with self.assertRaises(VariableCycleError):
            self.store.set_parent("staging", "staging")

    def test_set_parent_rejects_cycle(self) -> None:
        with self.assertRaises(VariableCycleError):
            self.store.set_parent("dev", "prod")

    def test_chain_detects_cycle(self) -> None:
        self.store._environments["dev"] = environment("dev", parent_id="prod")
        with self.assertRaises(VariableCycleError) as context:
            self.store.chain("prod")
        self.assertEqual(context.exception.cycle[0], context.exception.cycle[-1])

    def test_resolve_detects_cycle(self) -> None:
        self.store._environments["dev"] = environment("dev", parent_id="prod")
        with self.assertRaises(VariableCycleError):
            self.store.resolve("API_URL", "prod")

    def test_resolve_all_detects_cycle(self) -> None:
        self.store._environments["dev"] = environment("dev", parent_id="prod")
        with self.assertRaises(VariableCycleError):
            self.store.resolve_all("prod")

    def test_deep_chain_resolution(self) -> None:
        store = VariableStore(
            {
                "a": environment("a"),
                "b": environment("b", parent_id="a"),
                "c": environment("c", parent_id="b"),
                "d": environment("d", parent_id="c"),
            }
        )
        store.set("a", "ROOT_VALUE", "root", updated_by="alice")
        self.assertEqual(store.resolve("ROOT_VALUE", "d"), "root")
        self.assertEqual(store.chain("d"), ("d", "c", "b", "a"))


class SecretHandlingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = make_store()

    def test_secret_resolved_value_available(self) -> None:
        self.store.set("dev", "API_TOKEN", "secret-1", secret=True, updated_by="alice")
        self.assertEqual(self.store.resolve("API_TOKEN", "prod"), "secret-1")

    def test_secret_resolved_repr_masks(self) -> None:
        self.store.set("dev", "API_TOKEN", "secret-1", secret=True, updated_by="alice")
        resolved = self.store.resolve_variable("API_TOKEN", "prod")
        self.assertNotIn("secret-1", repr(resolved))

    def test_secret_export_records_mask(self) -> None:
        self.store.set("dev", "API_TOKEN", "secret-1", secret=True, updated_by="alice")
        records = self.store.export_records("dev")
        self.assertEqual(records[0]["value"], "***")
        self.assertNotIn("secret-1", str(records))

    def test_secret_reentry_variable_not_resolved(self) -> None:
        original = EnvVariable("API_TOKEN", "secret-1", True, T0, "alice")
        masked = EnvVariable(
            "API_TOKEN",
            "",
            True,
            T0,
            "importer",
            needs_reentry=True,
            value_hash=original.value_hash,
        )
        self.store.set_variable("dev", masked)
        with self.assertRaises(VariableNotFoundError):
            self.store.resolve("API_TOKEN", "dev")
        self.assertNotIn("API_TOKEN", self.store.resolve_all("dev"))

    def test_secret_reentry_hidden_in_resolve_all(self) -> None:
        self.store.set("dev", "API_TOKEN", "secret-1", secret=True, updated_by="alice")
        self.store.set("staging", "PLAIN_KEY", "visible", updated_by="alice")
        masked = EnvVariable(
            "API_TOKEN",
            "",
            True,
            T0,
            "importer",
            needs_reentry=True,
            value_hash=self.store.get("dev", "API_TOKEN").value_hash,  # type: ignore[union-attr]
        )
        self.store.set_variable("prod", masked)
        resolved = self.store.resolve_all("prod")
        self.assertNotIn("API_TOKEN", resolved)
        self.assertIn("PLAIN_KEY", resolved)

    def test_resolved_variable_to_dict_masks_secret(self) -> None:
        self.store.set("dev", "API_TOKEN", "secret-1", secret=True, updated_by="alice")
        data = self.store.resolve_variable("API_TOKEN", "dev").to_dict()
        self.assertEqual(data["value"], "***")


class VariableDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = make_store()

    def test_diff_detects_added_key(self) -> None:
        self.store.register_environment(environment("qa"))
        self.store.set("dev", "ONLY_DEV", "x", updated_by="alice")
        diff = self.store.diff("dev", "qa")
        self.assertIn("ONLY_DEV", diff.removed)
        self.assertEqual(list(diff.added), [])

    def test_diff_detects_added_in_right(self) -> None:
        self.store.set("prod", "ONLY_PROD", "x", updated_by="alice")
        diff = self.store.diff("dev", "prod")
        self.assertIn("ONLY_PROD", diff.added)

    def test_diff_detects_changed_value(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("prod", "API_URL", "https://prod", updated_by="alice")
        diff = self.store.diff("dev", "prod")
        self.assertIn("API_URL", diff.changed)
        self.assertTrue(diff.has_changes)

    def test_diff_no_changes(self) -> None:
        self.store.set("dev", "API_URL", "same", updated_by="alice")
        diff = self.store.diff("dev", "prod")
        self.assertFalse(diff.has_changes)

    def test_diff_changed_exposes_hashes_not_values(self) -> None:
        self.store.set("dev", "API_TOKEN", "left-secret", secret=True, updated_by="alice")
        self.store.set("prod", "API_TOKEN", "right-secret", secret=True, updated_by="alice")
        diff = self.store.diff("dev", "prod")
        change = diff.changed["API_TOKEN"]
        self.assertNotEqual(change.left_hash, change.right_hash)
        self.assertNotIn("left-secret", str(diff.to_dict()))
        self.assertNotIn("right-secret", str(diff.to_dict()))

    def test_diff_same_secret_is_unchanged(self) -> None:
        self.store.set("dev", "API_TOKEN", "same-secret", secret=True, updated_by="alice")
        self.store.set("prod", "API_TOKEN", "same-secret", secret=True, updated_by="alice")
        self.assertFalse(self.store.diff("dev", "prod").has_changes)

    def test_diff_inherited_value_matches(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        diff = self.store.diff("dev", "prod")
        self.assertFalse(diff.has_changes)

    def test_diff_to_dict_shape(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set("prod", "API_URL", "https://prod", updated_by="alice")
        data = self.store.diff("dev", "prod").to_dict()
        self.assertEqual(data["left_env"], "dev")
        self.assertEqual(data["right_env"], "prod")
        self.assertIn("API_URL", data["changed"])

    def test_diff_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.store.diff("dev", "missing")

    def test_diff_marks_sources(self) -> None:
        self.store.set("dev", "API_URL", "left", updated_by="alice")
        self.store.set("prod", "API_URL", "right", updated_by="alice")
        change = self.store.diff("dev", "prod").changed["API_URL"]
        self.assertEqual(change.left_source, "dev")
        self.assertEqual(change.right_source, "prod")


class RequiredVariableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = make_store()

    def test_set_required_sorts_and_dedupes(self) -> None:
        required = self.store.set_required("prod", ["B_KEY", "A_KEY", "B_KEY"])
        self.assertEqual(required, ("A_KEY", "B_KEY"))
        self.assertEqual(self.store.required("prod"), ("A_KEY", "B_KEY"))

    def test_set_required_rejects_string(self) -> None:
        with self.assertRaises(VariableValidationError):
            self.store.set_required("prod", "API_URL")  # type: ignore[arg-type]

    def test_set_required_rejects_invalid_key(self) -> None:
        with self.assertRaises(VariableValidationError):
            self.store.set_required("prod", ["bad-key"])

    def test_validate_required_succeeds_inherited(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set_required("prod", ["API_URL"])
        self.assertEqual(self.store.validate_required("prod"), ("API_URL",))

    def test_validate_required_reports_missing(self) -> None:
        self.store.set_required("prod", ["API_URL", "API_TOKEN"])
        with self.assertRaises(RequiredVariableError) as context:
            self.store.validate_required("prod")
        self.assertEqual(context.exception.missing, ("API_TOKEN", "API_URL"))

    def test_validate_required_explicit_keys(self) -> None:
        with self.assertRaises(RequiredVariableError):
            self.store.validate_required("prod", ["MISSING_KEY"])

    def test_validate_required_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.store.validate_required("missing")

    def test_replace_environment_variables(self) -> None:
        self.store.set("dev", "OLD_KEY", "old", updated_by="alice")
        replacement = [EnvVariable("NEW_KEY", "new", False, T0, "alice")]
        self.store.replace_environment_variables("dev", replacement)
        self.assertIsNone(self.store.get("dev", "OLD_KEY"))
        self.assertEqual(self.store.get("dev", "NEW_KEY").value, "new")  # type: ignore[union-attr]

    def test_replace_rejects_non_variable(self) -> None:
        with self.assertRaises(VariableValidationError):
            self.store.replace_environment_variables("dev", ["bad"])  # type: ignore[list-item]

    def test_as_dict_includes_required_and_variables(self) -> None:
        self.store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.store.set_required("dev", ["API_URL"])
        data = self.store.as_dict("dev")
        self.assertEqual(data["environment"], "dev")
        self.assertEqual(data["required"], ["API_URL"])
        self.assertIn("API_URL", data["variables"])


if __name__ == "__main__":
    unittest.main()

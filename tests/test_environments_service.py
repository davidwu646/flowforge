"""Unit tests for the environment service facade, state transfer, and audit."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.environments import (
    AuditEntry,
    EnvironmentAlreadyExistsError,
    EnvironmentInUseError,
    EnvironmentService,
    EnvironmentTier,
    EnvironmentValidationError,
    ProtectionLevel,
    STATE_FORMAT,
    STATE_VERSION,
    StateImportError,
    UnknownEnvironmentError,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, value: datetime = T0) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> datetime:
        self.value += timedelta(**kwargs)
        return self.value


def make_service(*, seed_defaults: bool = False) -> EnvironmentService:
    service = EnvironmentService(clock=FakeClock(), seed_defaults=seed_defaults)
    if not seed_defaults:
        service.create_environment("dev", "Development", tier="dev")
        service.create_environment(
            "staging",
            "Staging",
            tier="staging",
            parent_id="dev",
        )
        service.create_environment(
            "prod",
            "Production",
            tier="prod",
            parent_id="staging",
        )
    return service


def deploy_workflow(
    service: EnvironmentService,
    *,
    workflow_id: str = "wf-1",
    content: dict[str, object] | None = None,
    environments: tuple[str, ...] = ("dev",),
    actor: str = "alice",
) -> str:
    snapshot = service.create_snapshot(
        workflow_id,
        "v1",
        content or {"steps": [{"id": "a"}]},
        actor=actor,
        source_environment=environments[0],
    )
    for environment in environments:
        service.record_deployment(
            environment,
            workflow_id,
            snapshot.content_hash,
            actor=actor,
        )
    return snapshot.content_hash


class EnvironmentCrudTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()

    def test_create_environment_defaults(self) -> None:
        created = self.service.create_environment("qa", "QA", tier="custom")
        self.assertIs(created.tier, EnvironmentTier.CUSTOM)
        self.assertIs(created.protection_level, ProtectionLevel.STANDARD)
        self.assertEqual(created.created_at, T0)

    def test_create_dev_has_no_protection(self) -> None:
        created = self.service.create_environment("sandbox", "Sandbox", tier="dev")
        self.assertIs(created.protection_level, ProtectionLevel.NONE)

    def test_create_prod_has_strict_protection(self) -> None:
        created = self.service.create_environment("prod2", "Prod 2", tier="prod")
        self.assertIs(created.protection_level, ProtectionLevel.STRICT)

    def test_create_explicit_protection_override(self) -> None:
        created = self.service.create_environment(
            "qa2",
            "QA 2",
            tier="custom",
            protection_level="strict",
        )
        self.assertIs(created.protection_level, ProtectionLevel.STRICT)

    def test_create_rejects_duplicate(self) -> None:
        with self.assertRaises(EnvironmentAlreadyExistsError):
            self.service.create_environment("dev", "Again", tier="dev")

    def test_create_rejects_bad_slug(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.create_environment("Bad ID", "Bad", tier="dev")

    def test_create_rejects_blank_name(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.create_environment("qa", "   ", tier="dev")

    def test_create_rejects_unknown_parent(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.create_environment(
                "qa",
                "QA",
                tier="custom",
                parent_id="missing",
            )

    def test_create_rejects_self_parent(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.create_environment(
                "qa",
                "QA",
                tier="custom",
                parent_id="qa",
            )

    def test_create_rejects_bad_actor(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.create_environment("qa", "QA", actor="")

    def test_get_environment(self) -> None:
        self.assertEqual(self.service.get_environment("prod").tier, EnvironmentTier.PROD)

    def test_get_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.get_environment("missing")

    def test_list_environments_sorted(self) -> None:
        self.assertEqual(
            [env.id for env in self.service.list_environments()],
            ["dev", "prod", "staging"],
        )

    def test_list_environments_filter_tier(self) -> None:
        self.assertEqual(
            [env.id for env in self.service.list_environments(tier="prod")],
            ["prod"],
        )

    def test_update_environment_fields(self) -> None:
        updated = self.service.update_environment(
            "staging",
            name="Pre-production",
            description="Updated",
            protection_level="strict",
        )
        self.assertEqual(updated.name, "Pre-production")
        self.assertEqual(updated.description, "Updated")
        self.assertIs(updated.protection_level, ProtectionLevel.STRICT)

    def test_update_environment_parent(self) -> None:
        updated = self.service.update_environment("prod", parent_id="dev")
        self.assertEqual(updated.parent_id, "dev")
        self.assertEqual(self.service.variable_store.chain("prod"), ("prod", "dev"))

    def test_update_environment_clear_parent(self) -> None:
        updated = self.service.update_environment("prod", clear_parent=True)
        self.assertIsNone(updated.parent_id)

    def test_update_environment_cycle_rejected(self) -> None:
        from flowforge.environments import VariableCycleError

        with self.assertRaises(VariableCycleError):
            self.service.update_environment("dev", parent_id="prod")

    def test_update_environment_unknown(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.update_environment("missing", name="X")

    def test_set_parent_helper(self) -> None:
        updated = self.service.set_parent("staging", None)
        self.assertIsNone(updated.parent_id)

    def test_delete_empty_environment(self) -> None:
        self.assertTrue(self.service.delete_environment("prod"))
        with self.assertRaises(UnknownEnvironmentError):
            self.service.get_environment("prod")

    def test_delete_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.delete_environment("missing")

    def test_delete_with_deployments_rejected(self) -> None:
        deploy_workflow(self.service)
        with self.assertRaises(EnvironmentInUseError) as context:
            self.service.delete_environment("dev")
        self.assertIn("deployment", context.exception.reason)

    def test_delete_with_deployments_force(self) -> None:
        deploy_workflow(self.service)
        self.assertTrue(self.service.delete_environment("dev", force=True))
        self.assertEqual(self.service.deployment_history(environment_id="dev"), ())

    def test_delete_with_children_rejected(self) -> None:
        with self.assertRaises(EnvironmentInUseError):
            self.service.delete_environment("dev")

    def test_delete_with_children_force_reparents(self) -> None:
        self.service.delete_environment("dev", force=True)
        self.assertIsNone(self.service.get_environment("staging").parent_id)

    def test_delete_rejects_non_boolean_force(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.delete_environment("dev", force="yes")  # type: ignore[arg-type]

    def test_seed_defaults(self) -> None:
        service = EnvironmentService(clock=FakeClock(), seed_defaults=True)
        self.assertEqual(
            [env.id for env in service.list_environments()],
            ["dev", "prod", "staging"],
        )
        self.assertEqual(service.variable_store.chain("prod"), ("prod", "staging", "dev"))


class VariableDelegationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()

    def test_set_and_resolve_variable(self) -> None:
        variable = self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        self.assertEqual(variable.updated_by, "alice")
        self.assertEqual(self.service.resolve_variable("prod", "API_URL"), "http://dev")

    def test_resolve_variables(self) -> None:
        self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        self.service.set_variable("staging", "STAGE", "yes", actor="alice")
        self.assertEqual(
            self.service.resolve_variables("prod"),
            {"API_URL": "http://dev", "STAGE": "yes"},
        )

    def test_get_and_delete_variable(self) -> None:
        self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        self.assertIsNotNone(self.service.get_variable("dev", "API_URL"))
        self.assertTrue(self.service.delete_variable("dev", "API_URL", actor="alice"))
        self.assertIsNone(self.service.get_variable("dev", "API_URL"))

    def test_secret_variable_masked_in_export(self) -> None:
        self.service.set_variable(
            "dev",
            "API_TOKEN",
            "top-secret",
            secret=True,
            actor="alice",
        )
        exported = self.service.export_state()
        self.assertNotIn("top-secret", json.dumps(exported))
        self.assertEqual(
            exported["variables"]["dev"]["variables"]["API_TOKEN"]["value"],
            "***",
        )

    def test_diff_variables_delegates(self) -> None:
        self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        self.service.set_variable("prod", "API_URL", "https://prod", actor="alice")
        diff = self.service.diff_variables("dev", "prod")
        self.assertIn("API_URL", diff.changed)

    def test_set_required_variables_delegates(self) -> None:
        self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        required = self.service.set_required_variables("prod", ["API_URL"], actor="alice")
        self.assertEqual(required, ("API_URL",))

    def test_set_variable_rejects_bad_actor(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.set_variable("dev", "API_URL", "x", actor="")


class PromotionDelegationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.hash = deploy_workflow(self.service, environments=("dev",))

    def test_request_and_approve_delegates(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1",
            "dev",
            "staging",
            self.hash,
            actor="alice",
            notes="release",
        )
        approved = self.service.approve_promotion(promotion.id, actor="bob")
        self.assertEqual(approved.approved_by, "bob")

    def test_reject_delegates(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.hash, actor="alice"
        )
        rejected = self.service.reject_promotion(promotion.id, actor="bob")
        self.assertEqual(rejected.status.value, "rejected")

    def test_apply_delegates(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.hash, actor="alice"
        )
        self.service.approve_promotion(promotion.id, actor="bob")
        applied = self.service.apply_promotion(promotion.id, actor="bob")
        self.assertEqual(applied.status.value, "applied")
        self.assertEqual(
            self.service.current_deployment("staging", "wf-1").snapshot_hash,  # type: ignore[union-attr]
            self.hash,
        )

    def test_rollback_delegates(self) -> None:
        first = self.hash
        self.service.record_deployment("staging", "wf-1", first, actor="alice")
        second = deploy_workflow(
            self.service,
            content={"steps": [{"id": "b"}]},
            environments=("dev", "staging"),
        )
        record = self.service.rollback_deployment("staging", "wf-1", actor="bob")
        self.assertEqual(record.snapshot_hash, first)
        self.assertNotEqual(record.snapshot_hash, second)

    def test_record_deployment_delegates(self) -> None:
        record = self.service.record_deployment("staging", "wf-1", self.hash, actor="alice")
        self.assertEqual(record.deployed_by, "alice")

    def test_record_deployment_rejects_workflow_mismatch(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.record_deployment("staging", "wf-other", self.hash, actor="alice")

    def test_deployment_history_and_promotion_history(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.hash, actor="alice"
        )
        self.assertEqual(len(self.service.promotion_history(workflow_id="wf-1")), 1)
        self.assertEqual(len(self.service.deployment_history()), 1)
        self.assertEqual(promotion.workflow_id, "wf-1")

    def test_diff_preview_delegates(self) -> None:
        new_snapshot = self.service.create_snapshot(
            "wf-1",
            "v2",
            {"steps": [{"id": "changed"}]},
            actor="alice",
            source_environment="dev",
        )
        new_hash = new_snapshot.content_hash
        self.assertNotEqual(new_hash, self.hash)
        diff = self.service.diff_preview(new_hash, "dev")
        self.assertEqual(diff[0].path, "$.steps[0].id")

    def test_detect_drift_from_service(self) -> None:
        observed = {
            "environments": {
                "dev": {
                    "tier": "dev",
                    "workflows": {"wf-1": self.hash},
                    "variables": {},
                }
            }
        }
        report = self.service.detect_drift(observed)
        self.assertFalse(report.for_environment("dev"))


class AuditTests(unittest.TestCase):
    def test_operations_are_logged(self) -> None:
        events: list[AuditEntry] = []
        service = EnvironmentService(
            clock=FakeClock(),
            audit_listener=events.append,
        )
        service.create_environment("qa", "QA", tier="custom", actor="alice")
        service.set_variable("qa", "API_URL", "http://qa", actor="alice")
        operations = [entry.operation for entry in service.audit_log()]
        self.assertIn("environment.created", operations)
        self.assertIn("variable.set", operations)
        self.assertEqual(len(events), 2)

    def test_audit_sequences_increment(self) -> None:
        service = make_service()
        sequences = [entry.sequence for entry in service.audit_log()]
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))

    def test_audit_filter_by_actor(self) -> None:
        service = make_service()
        service.create_environment("qa", "QA", tier="custom", actor="alice")
        entries = service.audit_log(actor="alice")
        self.assertTrue(entries)
        self.assertTrue(all(entry.actor == "alice" for entry in entries))

    def test_audit_filter_by_operation(self) -> None:
        service = make_service()
        entries = service.audit_log(operation="environment.created")
        self.assertEqual(len(entries), 3)

    def test_audit_filter_by_environment(self) -> None:
        service = make_service()
        entries = service.audit_log(environment="dev")
        self.assertTrue(all(entry.environment == "dev" for entry in entries))

    def test_audit_entry_to_dict(self) -> None:
        service = make_service()
        data = service.audit_log()[0].to_dict()
        self.assertEqual(data["operation"], "environment.created")
        self.assertIsInstance(data["timestamp"], str)

    def test_audit_secret_values_not_logged(self) -> None:
        service = make_service()
        service.set_variable("dev", "API_TOKEN", "super-secret", secret=True, actor="alice")
        self.assertNotIn("super-secret", json.dumps([e.to_dict() for e in service.audit_log()]))

    def test_audit_promotion_operations(self) -> None:
        service = make_service()
        snapshot_hash = deploy_workflow(service, environments=("dev",))
        promotion = service.request_promotion(
            "wf-1", "dev", "staging", snapshot_hash, actor="alice"
        )
        service.approve_promotion(promotion.id, actor="bob")
        service.apply_promotion(promotion.id, actor="bob")
        operations = [entry.operation for entry in service.audit_log()]
        self.assertIn("promotion.requested", operations)
        self.assertIn("promotion.approved", operations)
        self.assertIn("promotion.applied", operations)


class StateExportImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.service.set_variable("dev", "API_URL", "http://dev", actor="alice")
        self.service.set_variable(
            "dev",
            "API_TOKEN",
            "top-secret",
            secret=True,
            actor="alice",
        )
        self.service.set_required_variables("prod", ["API_URL"], actor="alice")
        self.hash = deploy_workflow(self.service, environments=("dev", "staging"))
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.hash, actor="alice"
        )
        self.promotion_id = promotion.id

    def test_export_state_has_expected_sections(self) -> None:
        state = self.service.export_state()
        self.assertEqual(state["format"], STATE_FORMAT)
        self.assertEqual(state["version"], STATE_VERSION)
        for section in (
            "environments",
            "variables",
            "snapshots",
            "deployments",
            "current_deployments",
            "promotions",
        ):
            self.assertIn(section, state)

    def test_export_contains_no_secret_value(self) -> None:
        text = self.service.export_state_json()
        self.assertNotIn("top-secret", text)
        self.assertIn("***", text)

    def test_export_contains_secret_hash(self) -> None:
        state = self.service.export_state()
        variable = state["variables"]["dev"]["variables"]["API_TOKEN"]
        self.assertEqual(len(variable["value_hash"]), 64)

    def test_export_json_deterministic(self) -> None:
        first = self.service.export_state_json()
        second = self.service.export_state_json()
        self.assertEqual(first, second)

    def test_import_roundtrip(self) -> None:
        exported = self.service.export_state_json()
        restored = EnvironmentService(clock=FakeClock())
        result = restored.import_state_json(exported, replace=True, actor="bob")
        self.assertTrue(result.replaced)
        self.assertEqual(result.environments, 3)
        self.assertEqual(result.snapshots, 1)
        self.assertEqual(result.variables, 2)
        self.assertEqual(
            restored.get_environment("prod").parent_id,
            "staging",
        )
        self.assertEqual(restored.resolve_variable("staging", "API_URL"), "http://dev")
        self.assertEqual(
            restored.current_deployment("staging", "wf-1").snapshot_hash,  # type: ignore[union-attr]
            self.hash,
        )
        self.assertEqual(restored.promotion_history()[0].id, self.promotion_id)
        self.assertEqual(restored.deployment_history()[0].snapshot_hash, self.hash)

    def test_import_marks_secret_needing_reentry(self) -> None:
        exported = self.service.export_state()
        restored = EnvironmentService(clock=FakeClock())
        result = restored.import_state(exported)
        self.assertEqual(result.secrets_needing_reentry, ("dev.API_TOKEN",))
        variable = restored.get_variable("dev", "API_TOKEN")
        self.assertIsNotNone(variable)
        self.assertTrue(variable.needs_reentry)  # type: ignore[union-attr]
        self.assertEqual(variable.value, "")  # type: ignore[union-attr]

    def test_import_secret_cannot_be_resolved_until_reentry(self) -> None:
        exported = self.service.export_state_json()
        restored = EnvironmentService(clock=FakeClock())
        restored.import_state_json(exported)
        from flowforge.environments import VariableNotFoundError

        with self.assertRaises(VariableNotFoundError):
            restored.resolve_variable("dev", "API_TOKEN")
        reentered = restored.set_variable_from_reentry(
            "dev",
            "API_TOKEN",
            "new-secret",
            actor="bob",
        )
        self.assertFalse(reentered.needs_reentry)
        self.assertEqual(restored.resolve_variable("dev", "API_TOKEN"), "new-secret")

    def test_import_restores_required_variables(self) -> None:
        exported = self.service.export_state()
        restored = EnvironmentService(clock=FakeClock())
        restored.import_state(exported)
        self.assertEqual(restored.variable_store.required("prod"), ("API_URL",))

    def test_import_merge_keeps_existing(self) -> None:
        target = make_service()
        target.set_variable("dev", "EXISTING", "yes", actor="alice")
        target.import_state(self.service.export_state())
        self.assertEqual(target.resolve_variable("dev", "EXISTING"), "yes")
        self.assertEqual(target.resolve_variable("dev", "API_URL"), "http://dev")

    def test_import_replace_removes_extra_environment(self) -> None:
        target = make_service()
        target.create_environment("extra", "Extra", tier="custom")
        target.import_state(self.service.export_state(), replace=True)
        with self.assertRaises(UnknownEnvironmentError):
            target.get_environment("extra")

    def test_import_rejects_invalid_json(self) -> None:
        with self.assertRaises(StateImportError):
            self.service.import_state("{not json")

    def test_import_rejects_non_mapping(self) -> None:
        with self.assertRaises(StateImportError):
            self.service.import_state([])  # type: ignore[arg-type]

    def test_import_rejects_unknown_format(self) -> None:
        state = self.service.export_state()
        state["format"] = "other"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_unknown_version(self) -> None:
        state = self.service.export_state()
        state["version"] = 99
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_secret_plaintext(self) -> None:
        state = self.service.export_state()
        state["variables"]["dev"]["variables"]["API_TOKEN"]["value"] = "leaked-secret"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_secret_missing_hash(self) -> None:
        state = self.service.export_state()
        state["variables"]["dev"]["variables"]["API_TOKEN"]["value_hash"] = ""
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_bad_replace_flag(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self.service.import_state(self.service.export_state(), replace="yes")  # type: ignore[arg-type]

    def test_import_rejects_bad_environment_entry(self) -> None:
        state = self.service.export_state()
        state["environments"][0] = {"id": "bad id"}
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_bad_snapshot_hash(self) -> None:
        state = self.service.export_state()
        state["snapshots"][0]["content_hash"] = "a" * 64
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_bad_promotion_entry(self) -> None:
        state = self.service.export_state()
        state["promotions"][0]["snapshot_hash"] = "bad"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_logs_audit_event(self) -> None:
        target = EnvironmentService(clock=FakeClock())
        target.import_state(self.service.export_state(), actor="carol")
        entries = target.audit_log(operation="state.imported")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].actor, "carol")

    def test_import_result_to_dict(self) -> None:
        target = EnvironmentService(clock=FakeClock())
        result = target.import_state(self.service.export_state())
        data = result.to_dict()
        self.assertEqual(data["environments"], 3)
        self.assertEqual(data["secrets_needing_reentry"], ["dev.API_TOKEN"])

    def test_import_ignores_orphan_deployments(self) -> None:
        state = self.service.export_state()
        state["deployments"].append(
            {
                "environment": "ghost",
                "workflow_id": "wf-1",
                "snapshot_hash": self.hash,
                "deployed_at": "2026-01-01T12:00:00.000000+00:00",
                "deployed_by": "alice",
            }
        )
        target = EnvironmentService(clock=FakeClock())
        result = target.import_state(state)
        self.assertEqual(result.deployments, len(state["deployments"]))
        with self.assertRaises(UnknownEnvironmentError):
            target.get_environment("ghost")


if __name__ == "__main__":
    unittest.main()

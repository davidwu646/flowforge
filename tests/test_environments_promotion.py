"""Unit tests for promotion rules, apply/rollback, and structural diffing."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.environments import (
    DeployAction,
    DeploymentRecord,
    DiffChange,
    Environment,
    EnvironmentTier,
    EnvironmentValidationError,
    InvalidPromotionError,
    PromotionNotFoundError,
    PromotionService,
    PromotionStatus,
    ProtectionLevel,
    ProtectionRuleError,
    SnapshotNotFoundError,
    SnapshotValidationError,
    UnknownEnvironmentError,
    WorkflowSnapshot,
    structural_diff,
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


def environment(
    identifier: str,
    tier: EnvironmentTier,
    protection: ProtectionLevel,
    parent_id: str | None = None,
) -> Environment:
    return Environment(
        id=identifier,
        name=identifier.title(),
        tier=tier,
        protection_level=protection,
        created_at=T0,
        parent_id=parent_id,
    )


def make_service(*, enforce_tier_order: bool = True) -> PromotionService:
    return PromotionService(
        {
            "dev": environment("dev", EnvironmentTier.DEV, ProtectionLevel.NONE),
            "staging": environment(
                "staging",
                EnvironmentTier.STAGING,
                ProtectionLevel.STANDARD,
                "dev",
            ),
            "prod": environment(
                "prod",
                EnvironmentTier.PROD,
                ProtectionLevel.STRICT,
                "staging",
            ),
        },
        clock=FakeClock(),
        enforce_tier_order=enforce_tier_order,
    )


def seed_deployment(
    service: PromotionService,
    workflow_id: str,
    content: dict[str, object],
    *,
    environments: tuple[str, ...] = ("dev",),
    actor: str = "alice",
) -> WorkflowSnapshot:
    snapshot = service.create_snapshot(
        workflow_id,
        "v1",
        content,
        created_by=actor,
    )
    for env_id in environments:
        current = service.current_deployment(env_id, workflow_id)
        service.record_deployment(
            DeploymentRecord(
                environment=env_id,
                workflow_id=workflow_id,
                snapshot_hash=snapshot.content_hash,
                deployed_at=T0,
                deployed_by=actor,
                previous_hash=current.snapshot_hash if current else None,
            )
        )
    return snapshot


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()

    def test_create_snapshot_computes_hash(self) -> None:
        snapshot = self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        self.assertEqual(len(snapshot.content_hash), 64)
        self.assertEqual(snapshot.created_by, "alice")

    def test_create_snapshot_is_content_addressed(self) -> None:
        first = self.service.create_snapshot("wf-1", "v1", {"a": 1, "b": 2}, created_by="alice")
        second = self.service.create_snapshot("wf-1", "v2", {"b": 2, "a": 1}, created_by="bob")
        self.assertIs(first, second)
        self.assertEqual(first.version, "v1")

    def test_create_snapshot_different_content_different_hash(self) -> None:
        first = self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        second = self.service.create_snapshot("wf-1", "v2", {"a": 2}, created_by="alice")
        self.assertNotEqual(first.content_hash, second.content_hash)

    def test_snapshot_hash_collision_across_workflows_rejected(self) -> None:
        self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        with self.assertRaises(SnapshotValidationError):
            self.service.create_snapshot("wf-2", "v1", {"a": 1}, created_by="alice")

    def test_create_snapshot_rejects_unknown_source_env(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.create_snapshot(
                "wf-1",
                "v1",
                {"a": 1},
                created_by="alice",
                source_environment="missing",
            )

    def test_get_snapshot(self) -> None:
        snapshot = self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        self.assertEqual(self.service.get_snapshot(snapshot.content_hash), snapshot)

    def test_get_missing_snapshot(self) -> None:
        with self.assertRaises(SnapshotNotFoundError):
            self.service.get_snapshot("a" * 64)

    def test_list_snapshots_filters_workflow(self) -> None:
        self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        self.service.create_snapshot("wf-2", "v1", {"a": 2}, created_by="alice")
        self.assertEqual(len(self.service.list_snapshots("wf-1")), 1)
        self.assertEqual(len(self.service.list_snapshots()), 2)

    def test_register_snapshot(self) -> None:
        snapshot = WorkflowSnapshot("wf-1", "v1", {"a": 1}, T0, "alice")
        self.assertEqual(self.service.register_snapshot(snapshot), snapshot)

    def test_register_snapshot_rejects_non_snapshot(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            self.service.register_snapshot("bad")  # type: ignore[arg-type]

    def test_snapshot_content_returns_mutable_copy(self) -> None:
        snapshot = self.service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        content = self.service.snapshot_content(snapshot.content_hash)
        content["a"] = 99
        self.assertEqual(self.service.get_snapshot(snapshot.content_hash).content["a"], 1)


class PromotionRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.snapshot = seed_deployment(self.service, "wf-1", {"a": 1})

    def test_request_promotion_valid(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        self.assertIs(promotion.status, PromotionStatus.PENDING)
        self.assertEqual(promotion.requested_by, "alice")

    def test_request_generates_id(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        self.assertTrue(promotion.id.startswith("prm_"))

    def test_request_rejects_same_environments(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.request_promotion(
                "wf-1", "dev", "dev", self.snapshot.content_hash, "alice"
            )

    def test_request_rejects_unknown_source(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.request_promotion(
                "wf-1", "missing", "staging", self.snapshot.content_hash, "alice"
            )

    def test_request_rejects_unknown_target(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.request_promotion(
                "wf-1", "dev", "missing", self.snapshot.content_hash, "alice"
            )

    def test_request_rejects_unknown_snapshot(self) -> None:
        with self.assertRaises(SnapshotNotFoundError):
            self.service.request_promotion("wf-1", "dev", "staging", "a" * 64, "alice")

    def test_request_rejects_workflow_mismatch(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.request_promotion(
                "wf-2", "dev", "staging", self.snapshot.content_hash, "alice"
            )

    def test_request_rejects_blank_actor(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.request_promotion(
                "wf-1", "dev", "staging", self.snapshot.content_hash, " "
            )

    def test_request_rejects_duplicate_id(self) -> None:
        self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice", promotion_id="p1"
        )
        with self.assertRaises(InvalidPromotionError):
            self.service.request_promotion(
                "wf-1", "dev", "staging", self.snapshot.content_hash, "bob", promotion_id="p1"
            )

    def test_request_rejects_skipped_tier(self) -> None:
        with self.assertRaises(ProtectionRuleError) as context:
            self.service.request_promotion(
                "wf-1", "dev", "prod", self.snapshot.content_hash, "alice"
            )
        self.assertEqual(context.exception.rule, "tier_order")

    def test_request_rejects_reverse_tier(self) -> None:
        with self.assertRaises(ProtectionRuleError):
            self.service.request_promotion(
                "wf-1", "prod", "staging", self.snapshot.content_hash, "alice"
            )

    def test_request_rejects_staging_to_dev(self) -> None:
        with self.assertRaises(ProtectionRuleError):
            self.service.request_promotion(
                "wf-1", "staging", "dev", self.snapshot.content_hash, "alice"
            )

    def test_tier_order_can_be_disabled(self) -> None:
        service = make_service(enforce_tier_order=False)
        snapshot = seed_deployment(service, "wf-1", {"a": 1})
        promotion = service.request_promotion(
            "wf-1", "dev", "prod", snapshot.content_hash, "alice"
        )
        self.assertEqual(promotion.to_env, "prod")

    def test_custom_tier_ranks(self) -> None:
        service = PromotionService(
            {
                "qa": environment("qa", EnvironmentTier.CUSTOM, ProtectionLevel.NONE),
                "prod": environment("prod", EnvironmentTier.PROD, ProtectionLevel.STRICT),
            },
            tier_ranks={"custom": 1, "prod": 2},
        )
        snapshot = seed_deployment(service, "wf-1", {"a": 1}, environments=("qa",))
        promotion = service.request_promotion(
            "wf-1", "qa", "prod", snapshot.content_hash, "alice"
        )
        self.assertEqual(promotion.to_env, "prod")

    def test_request_requires_source_deployment(self) -> None:
        snapshot = self.service.create_snapshot("wf-2", "v1", {"x": 1}, created_by="alice")
        with self.assertRaises(ProtectionRuleError) as context:
            self.service.request_promotion(
                "wf-2", "dev", "staging", snapshot.content_hash, "alice"
            )
        self.assertEqual(context.exception.rule, "source_deployment")

    def test_force_bypasses_source_deployment(self) -> None:
        snapshot = self.service.create_snapshot("wf-2", "v1", {"x": 1}, created_by="alice")
        promotion = self.service.request_promotion(
            "wf-2", "dev", "staging", snapshot.content_hash, "alice", force=True
        )
        self.assertTrue(promotion.force)

    def test_request_checks_required_variables(self) -> None:
        self.service.variable_store.set_required("staging", ["API_URL"])
        with self.assertRaises(ProtectionRuleError) as context:
            self.service.request_promotion(
                "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
            )
        self.assertEqual(context.exception.rule, "required_variables")

    def test_request_passes_with_required_variables(self) -> None:
        self.service.variable_store.set("dev", "API_URL", "http://dev", updated_by="alice")
        self.service.variable_store.set_required("staging", ["API_URL"])
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        self.assertIs(promotion.status, PromotionStatus.PENDING)

    def test_get_promotion(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        self.assertEqual(self.service.get_promotion(promotion.id), promotion)

    def test_get_missing_promotion(self) -> None:
        with self.assertRaises(PromotionNotFoundError):
            self.service.get_promotion("missing")


class ApprovalAndApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.snapshot = seed_deployment(self.service, "wf-1", {"a": 1})

    def _pending(self, from_env: str = "dev", to_env: str = "staging") -> str:
        promotion = self.service.request_promotion(
            "wf-1", from_env, to_env, self.snapshot.content_hash, "alice"
        )
        return promotion.id

    def test_staging_requires_approval(self) -> None:
        self.assertTrue(self.service.requires_approval("staging"))

    def test_dev_does_not_require_approval(self) -> None:
        self.assertFalse(self.service.requires_approval("dev"))

    def test_prod_requires_four_eyes(self) -> None:
        self.assertTrue(self.service.requires_four_eyes("prod"))

    def test_staging_does_not_require_four_eyes(self) -> None:
        self.assertFalse(self.service.requires_four_eyes("staging"))

    def test_approve_pending(self) -> None:
        promotion_id = self._pending()
        approved = self.service.approve(promotion_id, "bob", notes="ok")
        self.assertIs(approved.status, PromotionStatus.APPROVED)
        self.assertEqual(approved.approved_by, "bob")
        self.assertEqual(approved.notes, "ok")

    def test_staging_allows_requester_approval(self) -> None:
        promotion_id = self._pending()
        approved = self.service.approve(promotion_id, "alice")
        self.assertIs(approved.status, PromotionStatus.APPROVED)

    def test_approve_requires_actor(self) -> None:
        promotion_id = self._pending()
        with self.assertRaises(InvalidPromotionError):
            self.service.approve(promotion_id, "")

    def test_approve_missing_promotion(self) -> None:
        with self.assertRaises(PromotionNotFoundError):
            self.service.approve("missing", "bob")

    def test_approve_rejects_non_pending(self) -> None:
        promotion_id = self._pending()
        self.service.approve(promotion_id, "bob")
        with self.assertRaises(InvalidPromotionError):
            self.service.approve(promotion_id, "carol")

    def test_reject_pending(self) -> None:
        promotion_id = self._pending()
        rejected = self.service.reject(promotion_id, "bob", notes="no")
        self.assertIs(rejected.status, PromotionStatus.REJECTED)
        self.assertEqual(rejected.rejected_at, T0)

    def test_reject_rejects_non_pending(self) -> None:
        promotion_id = self._pending()
        self.service.reject(promotion_id, "bob")
        with self.assertRaises(InvalidPromotionError):
            self.service.reject(promotion_id, "carol")

    def test_reject_missing_promotion(self) -> None:
        with self.assertRaises(PromotionNotFoundError):
            self.service.reject("missing", "bob")

    def test_apply_requires_approval_in_staging(self) -> None:
        promotion_id = self._pending()
        with self.assertRaises(ProtectionRuleError) as context:
            self.service.apply(promotion_id, "alice")
        self.assertEqual(context.exception.rule, "approval_required")

    def test_apply_approved_advances_pointer(self) -> None:
        promotion_id = self._pending()
        self.service.approve(promotion_id, "bob")
        applied = self.service.apply(promotion_id, "bob")
        self.assertIs(applied.status, PromotionStatus.APPLIED)
        current = self.service.current_deployment("staging", "wf-1")
        self.assertIsNotNone(current)
        self.assertEqual(current.snapshot_hash, self.snapshot.content_hash)  # type: ignore[union-attr]
        self.assertIsNone(current.previous_hash)  # type: ignore[union-attr]

    def test_apply_records_deployment_history(self) -> None:
        promotion_id = self._pending()
        self.service.approve(promotion_id, "bob")
        self.service.apply(promotion_id, "bob")
        history = self.service.deployment_history(environment_id="staging")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].promotion_id, promotion_id)

    def test_apply_dev_without_approval(self) -> None:
        service = make_service(enforce_tier_order=False)
        service.variable_store.register_environment(
            environment("sandbox", EnvironmentTier.CUSTOM, ProtectionLevel.NONE)
        )
        snapshot = service.create_snapshot("wf-dev", "v1", {"b": 1}, created_by="alice")
        service.record_deployment(
            DeploymentRecord("dev", "wf-dev", snapshot.content_hash, T0, "alice")
        )
        promotion = service.request_promotion(
            "wf-dev", "dev", "sandbox", snapshot.content_hash, "alice"
        )
        applied = service.apply(promotion.id, "alice")
        self.assertIs(applied.status, PromotionStatus.APPLIED)

    def test_apply_rejects_rejected_state(self) -> None:
        promotion_id = self._pending()
        self.service.reject(promotion_id, "bob")
        with self.assertRaises(InvalidPromotionError):
            self.service.apply(promotion_id, "bob")

    def test_apply_rejects_missing_source_deployment(self) -> None:
        snapshot = seed_deployment(self.service, "wf-2", {"b": 1})
        promotion = self.service.request_promotion(
            "wf-2", "dev", "staging", snapshot.content_hash, "alice"
        )
        self.service.approve(promotion.id, "bob")
        self.service.purge_environment("dev")
        with self.assertRaises(ProtectionRuleError):
            self.service.apply(promotion.id, "bob")

    def test_apply_rechecks_required_variables(self) -> None:
        promotion_id = self._pending()
        self.service.approve(promotion_id, "bob")
        self.service.variable_store.set_required("staging", ["API_URL"])
        with self.assertRaises(ProtectionRuleError):
            self.service.apply(promotion_id, "bob")

    def test_prod_self_approval_rejected(self) -> None:
        staging_snapshot = seed_deployment(
            self.service,
            "wf-1",
            {"a": 1},
            environments=("dev", "staging"),
        )
        promotion = self.service.request_promotion(
            "wf-1", "staging", "prod", staging_snapshot.content_hash, "alice"
        )
        with self.assertRaises(ProtectionRuleError) as context:
            self.service.approve(promotion.id, "alice")
        self.assertEqual(context.exception.rule, "four_eyes")

    def test_prod_different_approver_allowed(self) -> None:
        staging_snapshot = seed_deployment(
            self.service,
            "wf-1",
            {"a": 1},
            environments=("dev", "staging"),
        )
        promotion = self.service.request_promotion(
            "wf-1", "staging", "prod", staging_snapshot.content_hash, "alice"
        )
        approved = self.service.approve(promotion.id, "bob")
        self.assertIs(approved.status, PromotionStatus.APPROVED)
        applied = self.service.apply(promotion.id, "carol")
        self.assertIs(applied.status, PromotionStatus.APPLIED)

    def test_apply_prod_requires_approval(self) -> None:
        staging_snapshot = seed_deployment(
            self.service,
            "wf-1",
            {"a": 1},
            environments=("dev", "staging"),
        )
        promotion = self.service.request_promotion(
            "wf-1", "staging", "prod", staging_snapshot.content_hash, "alice"
        )
        with self.assertRaises(ProtectionRuleError):
            self.service.apply(promotion.id, "bob")

    def test_apply_sets_previous_hash_on_redeploy(self) -> None:
        first_id = self._pending()
        self.service.approve(first_id, "bob")
        self.service.apply(first_id, "bob")
        second_snapshot = seed_deployment(
            self.service,
            "wf-1",
            {"a": 2},
            environments=("dev",),
        )
        second = self.service.request_promotion(
            "wf-1", "dev", "staging", second_snapshot.content_hash, "alice"
        )
        self.service.approve(second.id, "bob")
        self.service.apply(second.id, "bob")
        current = self.service.current_deployment("staging", "wf-1")
        self.assertEqual(current.previous_hash, self.snapshot.content_hash)  # type: ignore[union-attr]

    def test_apply_missing_promotion(self) -> None:
        with self.assertRaises(PromotionNotFoundError):
            self.service.apply("missing", "bob")

    def test_register_promotion(self) -> None:
        promotion = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        copy = self.service.register_promotion(promotion)
        self.assertEqual(copy, promotion)


class RollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.first = seed_deployment(self.service, "wf-1", {"a": 1}, environments=("dev", "staging"))
        self.second = seed_deployment(self.service, "wf-1", {"a": 2}, environments=("dev", "staging"))

    def test_rollback_restores_previous_pointer(self) -> None:
        record = self.service.rollback("staging", "wf-1", "bob")
        self.assertIs(record.action, DeployAction.ROLLBACK)
        self.assertEqual(record.snapshot_hash, self.first.content_hash)
        self.assertEqual(record.previous_hash, self.second.content_hash)
        current = self.service.current_deployment("staging", "wf-1")
        self.assertEqual(current.snapshot_hash, self.first.content_hash)  # type: ignore[union-attr]

    def test_rollback_appends_history(self) -> None:
        self.service.rollback("staging", "wf-1", "bob")
        history = self.service.deployment_history(environment_id="staging", workflow_id="wf-1")
        self.assertEqual(len(history), 3)
        self.assertIs(history[-1].action, DeployAction.ROLLBACK)

    def test_rollback_to_explicit_hash(self) -> None:
        record = self.service.rollback(
            "staging", "wf-1", "bob", to_hash=self.first.content_hash
        )
        self.assertEqual(record.snapshot_hash, self.first.content_hash)

    def test_rollback_explicit_current_rejected(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.rollback(
                "staging", "wf-1", "bob", to_hash=self.second.content_hash
            )

    def test_rollback_unknown_target_rejected(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.rollback("staging", "wf-1", "bob", to_hash="c" * 64)

    def test_rollback_without_history(self) -> None:
        with self.assertRaises(Exception):
            self.service.rollback("prod", "wf-1", "bob")

    def test_rollback_single_deployment_unavailable(self) -> None:
        service = make_service()
        snapshot = seed_deployment(service, "wf-2", {"x": 1}, environments=("staging",))
        with self.assertRaises(InvalidPromotionError):
            service.rollback("staging", "wf-2", "bob")
        self.assertIsNotNone(snapshot)

    def test_rollback_marks_applied_promotion_rolled_back(self) -> None:
        promotion_id = "p-roll"
        self.service.request_promotion(
            "wf-1",
            "dev",
            "staging",
            self.second.content_hash,
            "alice",
            promotion_id=promotion_id,
        )
        self.service.approve(promotion_id, "bob")
        self.service.apply(promotion_id, "bob")
        self.service.rollback("staging", "wf-1", "bob")
        self.assertIs(
            self.service.get_promotion(promotion_id).status,
            PromotionStatus.ROLLED_BACK,
        )

    def test_rollback_rejects_bad_actor(self) -> None:
        with self.assertRaises(InvalidPromotionError):
            self.service.rollback("staging", "wf-1", "")

    def test_rollback_rejects_unknown_environment(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.rollback("missing", "wf-1", "bob")


class HistoryAndDeploymentQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.snapshot = seed_deployment(self.service, "wf-1", {"a": 1})

    def test_history_filters_workflow(self) -> None:
        self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        other = self.service.create_snapshot("wf-2", "v1", {"b": 2}, created_by="alice")
        self.service.request_promotion("wf-2", "dev", "staging", other.content_hash, "alice", force=True)
        self.assertEqual(len(self.service.history(workflow_id="wf-1")), 1)

    def test_history_filters_environment_from_or_to(self) -> None:
        self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        self.assertEqual(len(self.service.history(environment="dev")), 1)
        self.assertEqual(len(self.service.history(environment="staging")), 1)
        self.assertEqual(len(self.service.history(environment="prod")), 0)

    def test_history_sorted(self) -> None:
        first = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "alice"
        )
        second = self.service.request_promotion(
            "wf-1", "dev", "staging", self.snapshot.content_hash, "bob"
        )
        self.assertEqual([p.id for p in self.service.history()], [first.id, second.id])

    def test_current_deployment_none(self) -> None:
        self.assertIsNone(self.service.current_deployment("prod", "wf-1"))

    def test_current_deployment_rejects_unknown_env(self) -> None:
        with self.assertRaises(UnknownEnvironmentError):
            self.service.current_deployment("missing", "wf-1")

    def test_deployment_history_filter_workflow(self) -> None:
        seed_deployment(self.service, "wf-2", {"b": 2})
        self.assertEqual(len(self.service.deployment_history(workflow_id="wf-2")), 1)

    def test_record_deployment_updates_pointer(self) -> None:
        second = self.service.create_snapshot("wf-1", "v2", {"a": 2}, created_by="alice")
        self.service.record_deployment(
            DeploymentRecord("dev", "wf-1", second.content_hash, T0 + timedelta(minutes=1), "bob")
        )
        self.assertEqual(
            self.service.current_deployment("dev", "wf-1").snapshot_hash,  # type: ignore[union-attr]
            second.content_hash,
        )

    def test_set_current_deployment(self) -> None:
        pointer = self.service.set_current_deployment(
            "dev", "wf-1", self.snapshot.content_hash
        )
        self.assertEqual(pointer.snapshot_hash, self.snapshot.content_hash)

    def test_purge_environment_removes_deployments(self) -> None:
        removed = self.service.purge_environment("dev")
        self.assertEqual(removed, 1)
        self.assertIsNone(self.service.current_deployment("dev", "wf-1"))

    def test_purge_workflow_removes_all_envs(self) -> None:
        seed_deployment(self.service, "wf-1", {"a": 1}, environments=("dev", "staging"))
        removed = self.service.purge_workflow("wf-1")
        self.assertEqual(removed, 3)


class StructuralDiffTests(unittest.TestCase):
    def test_no_changes(self) -> None:
        self.assertEqual(structural_diff({"a": 1}, {"a": 1}), ())

    def test_added_key(self) -> None:
        diff = structural_diff({"a": 1}, {"a": 1, "b": 2})
        self.assertEqual(len(diff), 1)
        self.assertEqual(diff[0].path, "$.b")
        self.assertIs(diff[0].kind, DiffChange.ADDED)
        self.assertEqual(diff[0].after, "2")

    def test_removed_key(self) -> None:
        diff = structural_diff({"a": 1, "b": 2}, {"a": 1})
        self.assertIs(diff[0].kind, DiffChange.REMOVED)
        self.assertEqual(diff[0].before, "2")

    def test_changed_value(self) -> None:
        diff = structural_diff({"a": 1}, {"a": 2})
        self.assertIs(diff[0].kind, DiffChange.CHANGED)
        self.assertEqual((diff[0].before, diff[0].after), ("1", "2"))

    def test_nested_object_path(self) -> None:
        diff = structural_diff({"a": {"b": {"c": 1}}}, {"a": {"b": {"c": 2}}})
        self.assertEqual(diff[0].path, "$.a.b.c")

    def test_list_changed_path(self) -> None:
        diff = structural_diff({"items": [1, 2]}, {"items": [1, 3]})
        self.assertEqual(diff[0].path, "$.items[1]")

    def test_list_added_path(self) -> None:
        diff = structural_diff({"items": [1]}, {"items": [1, 2]})
        self.assertEqual(diff[0].path, "$.items[1]")
        self.assertIs(diff[0].kind, DiffChange.ADDED)

    def test_list_removed_path(self) -> None:
        diff = structural_diff({"items": [1, 2]}, {"items": [1]})
        self.assertIs(diff[0].kind, DiffChange.REMOVED)

    def test_non_identifier_key_uses_bracket_path(self) -> None:
        diff = structural_diff({}, {"weird key": 1})
        self.assertEqual(diff[0].path, '$["weird key"]')

    def test_value_truncation(self) -> None:
        diff = structural_diff({"a": "x" * 100}, {"a": "y" * 100}, max_value_length=12)
        self.assertEqual(len(diff[0].before or ""), 12)
        self.assertTrue((diff[0].before or "").endswith("..."))

    def test_max_length_validation(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            structural_diff({}, {}, max_value_length=2)
        with self.assertRaises(EnvironmentValidationError):
            structural_diff({}, {}, max_value_length=True)  # type: ignore[arg-type]

    def test_diff_requires_mappings(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            structural_diff([], {})  # type: ignore[arg-type]

    def test_diff_entry_to_dict(self) -> None:
        data = structural_diff({"a": 1}, {"a": 2})[0].to_dict()
        self.assertEqual(data["kind"], "changed")

    def test_diff_preview_without_deployment(self) -> None:
        service = make_service()
        snapshot = service.create_snapshot("wf-1", "v1", {"a": 1, "b": 2}, created_by="alice")
        diff = service.diff_preview(snapshot.content_hash, "dev")
        self.assertEqual([entry.path for entry in diff], ["$.a", "$.b"])
        self.assertTrue(all(entry.kind is DiffChange.ADDED for entry in diff))

    def test_diff_preview_against_current(self) -> None:
        service = make_service()
        first = seed_deployment(service, "wf-1", {"a": 1, "b": 2})
        second = service.create_snapshot("wf-1", "v2", {"a": 1, "b": 3}, created_by="alice")
        diff = service.diff_preview(second.content_hash, "dev")
        self.assertEqual(len(diff), 1)
        self.assertEqual(diff[0].path, "$.b")
        self.assertIs(diff[0].kind, DiffChange.CHANGED)
        self.assertIsNotNone(first)

    def test_diff_preview_same_snapshot_empty(self) -> None:
        service = make_service()
        snapshot = seed_deployment(service, "wf-1", {"a": 1})
        self.assertEqual(service.diff_preview(snapshot.content_hash, "dev"), ())

    def test_diff_preview_unknown_environment(self) -> None:
        service = make_service()
        snapshot = service.create_snapshot("wf-1", "v1", {"a": 1}, created_by="alice")
        with self.assertRaises(UnknownEnvironmentError):
            service.diff_preview(snapshot.content_hash, "missing")


if __name__ == "__main__":
    unittest.main()

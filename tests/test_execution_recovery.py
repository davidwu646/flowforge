"""Standard-library tests for recovery scanning, execution, and heartbeats."""

from __future__ import annotations

import threading
import time
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    DEFAULT_LEASE_GRACE,
    DEFAULT_MAX_RECOVERY_ATTEMPTS,
    DEFAULT_STUCK_RUN_THRESHOLD,
    DeadlineHandling,
    DeadlinePolicy,
    ExecutionValidationError,
    HeartbeatKind,
    HeartbeatRecord,
    HeartbeatTracker,
    LeaseIssue,
    MissingRecoveryCallbackError,
    PlannedRecoveryAction,
    RecoveryAction,
    RecoveryActionItem,
    RecoveryActionKind,
    RecoveryActionType,
    RecoveryExecutionReport,
    RecoveryExecutor,
    RecoveryOutcome,
    RecoveryOutcomeStatus,
    RecoveryPlan,
    RecoveryPlanAction,
    RecoveryPolicies,
    RecoveryPolicy,
    RecoveryScanner,
    RunRegistry,
    RunState,
    TaskLeaseIssue,
    TaskLeaseView,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """Thread-safe deterministic clock for recovery tests."""

    def __init__(self, current: datetime = NOW) -> None:
        self.current = current
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += timedelta(seconds=seconds)


class FakeLeaseView:
    """Configurable in-memory lease view used by scanner tests."""

    def __init__(
        self,
        expired: list[object] | None = None,
        orphaned: list[object] | None = None,
        live: list[object] | None = None,
    ) -> None:
        self.expired = list(expired or [])
        self.orphaned = list(orphaned or [])
        self.live = list(live or [])
        self.calls: list[tuple[str, datetime]] = []

    def list_expired_leases(self, now: datetime) -> list[object]:
        self.calls.append(("expired", now))
        return list(self.expired)

    def list_orphaned_tasks(self, now: datetime) -> list[object]:
        self.calls.append(("orphaned", now))
        return list(self.orphaned)

    def list_live_leases(self, now: datetime) -> list[object]:
        self.calls.append(("live", now))
        return list(self.live)


class MinimalLeaseView:
    """Lease view implementing only the required protocol methods."""

    def list_expired_leases(self, now: datetime) -> list[object]:
        return []

    def list_orphaned_tasks(self, now: datetime) -> list[object]:
        return []


def create_run(
    registry: RunRegistry,
    run_id: str = "run-1",
    state: RunState = RunState.PENDING,
    *,
    tenant_id: str | None = "tenant-a",
    deadline: datetime | None = None,
) -> None:
    """Create a run and advance it through valid transitions to *state*."""

    registry.create(
        run_id,
        "wf-1",
        tenant_id,
        deadline=deadline,
    )
    paths: dict[RunState, tuple[RunState, ...]] = {
        RunState.PENDING: (),
        RunState.QUEUED: (RunState.QUEUED,),
        RunState.RUNNING: (RunState.QUEUED, RunState.RUNNING),
        RunState.PAUSED: (RunState.QUEUED, RunState.RUNNING, RunState.PAUSED),
        RunState.WAITING_APPROVAL: (
            RunState.QUEUED,
            RunState.RUNNING,
            RunState.WAITING_APPROVAL,
        ),
        RunState.RETRYING: (RunState.QUEUED, RunState.RUNNING, RunState.RETRYING),
        RunState.SUCCEEDED: (RunState.QUEUED, RunState.RUNNING, RunState.SUCCEEDED),
        RunState.FAILED: (RunState.FAILED,),
        RunState.CANCELLED: (RunState.CANCELLED,),
        RunState.TIMED_OUT: (RunState.QUEUED, RunState.RUNNING, RunState.TIMED_OUT),
        RunState.COMPENSATING: (
            RunState.QUEUED,
            RunState.RUNNING,
            RunState.COMPENSATING,
        ),
        RunState.COMPENSATED: (
            RunState.QUEUED,
            RunState.RUNNING,
            RunState.COMPENSATING,
            RunState.COMPENSATED,
        ),
    }
    for target in paths[state]:
        registry.transition(run_id, target)


def make_action(
    action: RecoveryAction = RecoveryAction.REQUEUE_TASK,
    *,
    run_id: str | None = "run-1",
    task_id: str | None = "task-1",
    reason: str = "test",
    priority: int = 50,
    tenant_id: str | None = "tenant-a",
    target_state: RunState | None = None,
    metadata: dict[str, Any] | None = None,
) -> RecoveryActionItem:
    """Create a recovery action item for tests."""

    return RecoveryActionItem(
        action=action,
        run_id=run_id,
        task_id=task_id,
        reason=reason,
        priority=priority,
        tenant_id=tenant_id,
        target_state=target_state,
        metadata=metadata or {},
    )


def make_plan(*actions: RecoveryActionItem, created_at: datetime = NOW) -> RecoveryPlan:
    """Create a recovery plan for tests."""

    return RecoveryPlan(actions=tuple(actions), created_at=created_at)


class HeartbeatTrackerTests(unittest.TestCase):
    """Validate heartbeat recording, TTL checks, stale listing, and pruning."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.tracker = HeartbeatTracker(clock=self.clock)

    def test_record_worker_and_last_seen(self) -> None:
        record = self.tracker.record_worker("worker-1")
        self.assertIsInstance(record, HeartbeatRecord)
        self.assertEqual(record.identifier, "worker-1")
        self.assertIs(record.kind, HeartbeatKind.WORKER)
        self.assertEqual(record.last_seen, NOW)
        self.assertEqual(self.tracker.last_seen("worker-1"), NOW)
        self.assertEqual(self.tracker.last_seen("worker-1", HeartbeatKind.WORKER), NOW)

    def test_record_run_and_kind_filtered_lookup(self) -> None:
        self.tracker.record_run("shared-id")
        self.assertEqual(self.tracker.last_seen("shared-id", kind="run"), NOW)
        self.assertIsNone(self.tracker.last_seen("shared-id", kind="worker"))
        self.assertEqual(self.tracker.last_seen("shared-id"), NOW)

    def test_recording_again_updates_last_seen(self) -> None:
        self.tracker.record_worker("worker-1")
        self.clock.advance(5)
        updated = self.tracker.record_worker("worker-1")
        self.assertEqual(updated.last_seen, NOW + timedelta(seconds=5))
        self.assertEqual(self.tracker.last_seen("worker-1"), updated.last_seen)
        self.assertEqual(len(self.tracker), 1)

    def test_is_alive_uses_exclusive_ttl_boundary(self) -> None:
        self.tracker.record_worker("worker-1")
        self.clock.advance(9.999)
        self.assertTrue(self.tracker.is_alive("worker-1", 10))
        self.clock.advance(0.001)
        self.assertFalse(self.tracker.is_alive("worker-1", 10))

    def test_is_alive_unknown_and_without_kind(self) -> None:
        self.assertFalse(self.tracker.is_alive("missing", 10))
        self.tracker.record_run("run-1")
        self.assertTrue(self.tracker.is_alive("run-1", timedelta(seconds=10)))

    def test_is_alive_accepts_explicit_now(self) -> None:
        self.tracker.record_worker("worker-1", timestamp=NOW)
        self.assertTrue(self.tracker.is_alive("worker-1", 10, now=NOW + timedelta(seconds=5)))
        self.assertFalse(self.tracker.is_alive("worker-1", 10, now=NOW + timedelta(seconds=10)))

    def test_list_stale_returns_ordered_records(self) -> None:
        self.tracker.record_worker("w1", timestamp=NOW)
        self.tracker.record_run("r1", timestamp=NOW + timedelta(seconds=2))
        self.tracker.record_worker("w2", timestamp=NOW + timedelta(seconds=8))
        self.clock.advance(12)
        stale = self.tracker.list_stale(10)
        self.assertEqual([record.identifier for record in stale], ["w1", "r1"])
        only_workers = self.tracker.list_stale(10, kind=HeartbeatKind.WORKER)
        self.assertEqual([record.identifier for record in only_workers], ["w1"])

    def test_prune_relative_ttl_removes_at_boundary(self) -> None:
        self.tracker.record_worker("old", timestamp=NOW)
        self.tracker.record_worker("new", timestamp=NOW + timedelta(seconds=5))
        self.clock.advance(10)
        removed = self.tracker.prune(10)
        self.assertEqual(removed, 1)
        self.assertIsNone(self.tracker.last_seen("old"))
        self.assertEqual(self.tracker.last_seen("new"), NOW + timedelta(seconds=5))

    def test_prune_absolute_cutoff_and_kind_filter(self) -> None:
        self.tracker.record_worker("w1", timestamp=NOW)
        self.tracker.record_run("r1", timestamp=NOW)
        removed = self.tracker.prune(older_than=NOW, kind="worker")
        self.assertEqual(removed, 1)
        self.assertIsNone(self.tracker.last_seen("w1"))
        self.assertEqual(self.tracker.last_seen("r1"), NOW)

    def test_prune_validation(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            self.tracker.prune()
        with self.assertRaises(ExecutionValidationError):
            self.tracker.prune(10, older_than=NOW)
        with self.assertRaises(ExecutionValidationError):
            self.tracker.prune(-1)

    def test_remove_by_kind_and_all_kinds(self) -> None:
        self.tracker.record_worker("shared")
        self.tracker.record_run("shared")
        self.assertEqual(self.tracker.remove("shared", kind="worker"), 1)
        self.assertIsNotNone(self.tracker.last_seen("shared"))
        self.assertEqual(self.tracker.remove("shared"), 1)
        self.assertIsNone(self.tracker.last_seen("shared"))

    def test_snapshot_len_and_clear(self) -> None:
        self.tracker.record_worker("w1")
        self.tracker.record_run("r1")
        self.assertEqual(len(self.tracker), 2)
        snapshot = self.tracker.snapshot()
        self.assertEqual([record.identifier for record in snapshot], ["r1", "w1"])
        self.tracker.clear()
        self.assertEqual(len(self.tracker), 0)
        self.assertEqual(self.tracker.snapshot(), ())

    def test_record_validates_inputs(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            self.tracker.record("")
        with self.assertRaises(ExecutionValidationError):
            self.tracker.record("w1", kind="task")
        with self.assertRaises(ExecutionValidationError):
            self.tracker.record_worker("w1", timestamp=datetime(2026, 1, 1))
        with self.assertRaises(ExecutionValidationError):
            HeartbeatTracker(clock=object())  # type: ignore[arg-type]

    def test_heartbeat_metadata_is_defensive_and_record_frozen(self) -> None:
        metadata = {"labels": {"zone": "a"}}
        record = self.tracker.record_worker("w1", metadata=metadata)
        metadata["labels"]["zone"] = "changed"
        self.assertEqual(record.metadata["labels"]["zone"], "a")
        with self.assertRaises(FrozenInstanceError):
            record.identifier = "changed"  # type: ignore[misc]
        document = record.to_dict()
        self.assertEqual(document["kind"], "worker")
        self.assertEqual(document["last_seen"], "2026-01-01T12:00:00Z")

    def test_heartbeat_tracker_is_thread_safe(self) -> None:
        barrier = threading.Barrier(8)

        def worker(index: int) -> None:
            barrier.wait()
            self.tracker.record_worker(f"worker-{index}")

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.tracker), 8)


class RecoveryPolicyAndModelTests(unittest.TestCase):
    """Validate policy normalization, plan/action models, and report models."""

    def test_policy_defaults(self) -> None:
        policy = RecoveryPolicy()
        self.assertEqual(policy.stuck_run_threshold, DEFAULT_STUCK_RUN_THRESHOLD)
        self.assertEqual(policy.lease_grace, DEFAULT_LEASE_GRACE)
        self.assertEqual(policy.max_recovery_attempts, DEFAULT_MAX_RECOVERY_ATTEMPTS)
        self.assertIs(policy.deadline_handling, DeadlineHandling.MARK_TIMED_OUT)
        self.assertTrue(policy.exclude_paused)
        self.assertTrue(policy.exclude_waiting_approval)
        self.assertIs(RecoveryPolicies, RecoveryPolicy)
        self.assertIs(DeadlinePolicy, DeadlineHandling)

    def test_policy_accepts_timedeltas_and_string_aliases(self) -> None:
        policy = RecoveryPolicy(
            stuck_run_threshold=timedelta(minutes=2),
            lease_grace=timedelta(seconds=5),
            deadline_handling="timeout",
            stuck_run_action="compensate",
        )
        self.assertEqual(policy.stuck_run_threshold, 120.0)
        self.assertEqual(policy.lease_grace, 5.0)
        self.assertIs(policy.deadline_handling, DeadlineHandling.MARK_TIMED_OUT)
        self.assertIs(policy.stuck_run_action, RecoveryAction.COMPENSATE)

    def test_policy_rejects_invalid_values(self) -> None:
        cases = [
            {"stuck_run_threshold": -1},
            {"lease_grace": float("nan")},
            {"max_recovery_attempts": 0},
            {"max_actions_per_scan": 0},
            {"per_tenant_cap": 0},
            {"exclude_paused": "yes"},
            {"deadline_handling": "explode"},
            {"stuck_run_action": RecoveryAction.REQUEUE_TASK},
            {"compensating_stuck_action": RecoveryAction.COMPENSATE},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    RecoveryPolicy(**kwargs)  # type: ignore[arg-type]

    def test_task_lease_issue_normalizes_and_is_frozen(self) -> None:
        issue = TaskLeaseIssue(
            task_id="task-1",
            run_id="run-1",
            attempt=2,
            max_attempts=3,
            expired_at=NOW,
        )
        self.assertEqual(issue.expired_at, NOW)
        self.assertIs(LeaseIssue, TaskLeaseIssue)
        with self.assertRaises(FrozenInstanceError):
            issue.task_id = "changed"  # type: ignore[misc]
        with self.assertRaises(ExecutionValidationError):
            TaskLeaseIssue(task_id="")

    def test_recovery_action_aliases(self) -> None:
        self.assertIs(RecoveryActionKind, RecoveryAction)
        self.assertIs(RecoveryActionType, RecoveryAction)
        self.assertIs(RecoveryPlanAction, RecoveryActionItem)
        self.assertIs(PlannedRecoveryAction, RecoveryActionItem)

    def test_action_item_defaults_target_states(self) -> None:
        requeue = make_action(RecoveryAction.REQUEUE_TASK)
        timeout = make_action(RecoveryAction.MARK_TIMED_OUT, task_id=None)
        failed = make_action(RecoveryAction.MARK_FAILED, task_id=None)
        resume = make_action(RecoveryAction.RESUME_RUN, task_id=None)
        compensate = make_action(RecoveryAction.COMPENSATE, task_id=None)
        self.assertIsNone(requeue.target_state)
        self.assertIs(timeout.target_state, RunState.TIMED_OUT)
        self.assertIs(failed.target_state, RunState.FAILED)
        self.assertIs(resume.target_state, RunState.RUNNING)
        self.assertIs(compensate.target_state, RunState.COMPENSATING)

    def test_action_item_key_and_serialization(self) -> None:
        action = make_action(
            RecoveryAction.REQUEUE_TASK,
            metadata={"node": "n1"},
        )
        self.assertEqual(action.key, "requeue_task:run-1:task-1:-")
        self.assertEqual(action.idempotency_key, action.key)
        self.assertIs(action.action_type, RecoveryAction.REQUEUE_TASK)
        self.assertEqual(action.to_dict()["metadata"], {"node": "n1"})

    def test_action_item_metadata_is_immutable_copy(self) -> None:
        metadata = {"nested": [1]}
        action = make_action(metadata=metadata)
        metadata["nested"].append(2)
        self.assertEqual(action.metadata["nested"], [1])
        with self.assertRaises(TypeError):
            action.metadata["x"] = 1  # type: ignore[index]

    def test_action_item_rejects_invalid_fields(self) -> None:
        base: dict[str, Any] = {
            "action": RecoveryAction.REQUEUE_TASK,
            "run_id": "run-1",
            "task_id": "task-1",
            "reason": "reason",
        }
        for overrides in (
            {"priority": True},
            {"priority": "high"},
            {"reason": ""},
            {"target_state": "unknown"},
            {"metadata": {"bad": object()}},
        ):
            kwargs = {**base, **overrides}
            with self.subTest(kwargs=overrides):
                with self.assertRaises(ExecutionValidationError):
                    RecoveryActionItem(**kwargs)

    def test_plan_properties_and_queries(self) -> None:
        first = make_action(RecoveryAction.REQUEUE_TASK, priority=80)
        second = make_action(
            RecoveryAction.MARK_FAILED,
            task_id=None,
            priority=90,
            run_id="run-2",
        )
        noop = make_action(RecoveryAction.NOOP, reason="nothing", priority=-1)
        plan = make_plan(first, second, noop, created_at=NOW)
        self.assertEqual(len(plan), 3)
        self.assertEqual(plan.action_count, 3)
        self.assertEqual(plan.generated_at, NOW)
        self.assertTrue(plan.has_actions)
        self.assertEqual(plan.actionable_actions, (first, second))
        self.assertEqual(plan.for_run("run-1"), (first, noop))
        self.assertEqual(plan.actions_of(RecoveryAction.MARK_FAILED), (second,))
        counts = plan.counts_by_action()
        self.assertEqual(counts[RecoveryAction.REQUEUE_TASK], 1)
        self.assertEqual(counts[RecoveryAction.MARK_FAILED], 1)
        self.assertEqual(counts[RecoveryAction.COMPENSATE], 0)
        self.assertEqual(list(plan), [first, second, noop])

    def test_plan_validation(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            RecoveryPlan(actions=(object(),))  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            RecoveryPlan(created_at=datetime(2026, 1, 1))
        with self.assertRaises(ExecutionValidationError):
            RecoveryPlan(dropped_count=-1)
        with self.assertRaises(ExecutionValidationError):
            RecoveryPlan(attempts={"run-1": -1})

    def test_plan_to_dict(self) -> None:
        plan = make_plan(make_action(), created_at=NOW,)
        plan = RecoveryPlan(
            actions=plan.actions,
            created_at=plan.created_at,
            truncated=True,
            dropped_count=2,
            attempts={"run-1": 1},
        )
        document = plan.to_dict()
        self.assertTrue(document["truncated"])
        self.assertEqual(document["dropped_count"], 2)
        self.assertEqual(document["attempts"], {"run-1": 1})
        self.assertEqual(document["created_at"], "2026-01-01T12:00:00Z")
        self.assertEqual(document["actions"][0]["action"], "requeue_task")

    def test_outcome_properties_and_validation(self) -> None:
        action = make_action()
        outcome = RecoveryOutcome(
            action=action,
            status=RecoveryOutcomeStatus.APPLIED,
            started_at=NOW,
            finished_at=NOW,
        )
        self.assertTrue(outcome.applied)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.action_key, action.key)
        self.assertIsNone(outcome.message)
        skipped = RecoveryOutcome(
            action=action,
            status="skipped",
            started_at=NOW,
            finished_at=NOW,
            skip_reason="duplicate",
        )
        self.assertEqual(skipped.message, "duplicate")
        with self.assertRaises(ExecutionValidationError):
            RecoveryOutcome(
                action=action,
                status="unknown",
                started_at=NOW,
                finished_at=NOW,
            )
        with self.assertRaises(ExecutionValidationError):
            RecoveryOutcome(
                action=action,
                status=RecoveryOutcomeStatus.APPLIED,
                started_at=NOW,
                finished_at=NOW - timedelta(seconds=1),
            )

    def test_execution_report_counts_and_serialization(self) -> None:
        action = make_action()
        plan = make_plan(action)
        outcomes = (
            RecoveryOutcome(
                action=action,
                status=RecoveryOutcomeStatus.APPLIED,
                started_at=NOW,
                finished_at=NOW,
            ),
            RecoveryOutcome(
                action=make_action(task_id="task-2"),
                status=RecoveryOutcomeStatus.SKIPPED,
                started_at=NOW,
                finished_at=NOW,
                skip_reason="already_applied",
            ),
        )
        report = RecoveryExecutionReport(
            plan=plan,
            outcomes=outcomes,
            started_at=NOW,
            finished_at=NOW,
        )
        self.assertEqual(report.total_count, 2)
        self.assertEqual(report.applied_count, 1)
        self.assertEqual(report.skipped_count, 1)
        self.assertEqual(report.duplicate_count, 1)
        self.assertEqual(report.failed_count, 0)
        self.assertFalse(report.partial_failure)
        self.assertFalse(report.all_applied)
        self.assertFalse(report.all_succeeded)
        document = report.to_dict()
        self.assertEqual(document["applied_count"], 1)
        self.assertEqual(len(document["outcomes"]), 2)


class RecoveryScannerTests(unittest.TestCase):
    """Validate scanner decisions for leases, runs, deadlines, and caps."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.registry = RunRegistry(clock=self.clock)

    def scanner(
        self,
        view: TaskLeaseView | None = None,
        policy: RecoveryPolicy | None = None,
        **kwargs: Any,
    ) -> RecoveryScanner:
        return RecoveryScanner(
            self.registry,
            FakeLeaseView() if view is None else view,
            policy,
            clock=self.clock,
            **kwargs,
        )

    def test_lease_view_protocol_is_runtime_checkable(self) -> None:
        self.assertIsInstance(FakeLeaseView(), TaskLeaseView)
        self.assertIsInstance(MinimalLeaseView(), TaskLeaseView)

    def test_scanner_validates_constructor_inputs(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            RecoveryScanner(object(), FakeLeaseView())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            RecoveryScanner(self.registry, object())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            RecoveryScanner(
                self.registry,
                FakeLeaseView(),
                RecoveryPolicy(),
                policies=RecoveryPolicy(),
            )

    def test_empty_scan_returns_empty_plan(self) -> None:
        plan = self.scanner().scan()
        self.assertEqual(plan.actions, ())
        self.assertFalse(plan.truncated)
        self.assertEqual(plan.created_at, NOW)

    def test_expired_lease_produces_requeue_task(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(expired=[issue])).scan()
        self.assertEqual(len(plan), 1)
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.REQUEUE_TASK)
        self.assertEqual(action.run_id, "run-1")
        self.assertEqual(action.task_id, "task-1")
        self.assertEqual(action.reason, "expired_lease")
        self.assertEqual(action.priority, 80)
        self.assertEqual(action.tenant_id, "tenant-a")

    def test_lease_grace_emits_noop_then_requeues(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = TaskLeaseIssue(
            task_id="task-1",
            run_id="run-1",
            expired_at=NOW,
        )
        view = FakeLeaseView(expired=[issue])
        scanner = self.scanner(view, RecoveryPolicy(lease_grace=30))
        first = scanner.scan()
        self.assertEqual(len(first), 1)
        self.assertIs(first.actions[0].action, RecoveryAction.NOOP)
        self.assertEqual(first.actions[0].reason, "lease_grace_active")
        self.clock.advance(30)
        second = scanner.scan()
        self.assertEqual(second.actions[0].action, RecoveryAction.REQUEUE_TASK)

    def test_expired_lease_exhausted_attempts_marks_failed(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = TaskLeaseIssue(
            task_id="task-1",
            run_id="run-1",
            attempt=3,
            max_attempts=3,
        )
        plan = self.scanner(FakeLeaseView(expired=[issue])).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)
        self.assertEqual(action.reason, "lease_attempts_exhausted")
        self.assertIs(action.target_state, RunState.FAILED)

    def test_orphaned_task_produces_requeue(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = {"task_id": "task-9", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(orphaned=[issue])).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.REQUEUE_TASK)
        self.assertEqual(action.reason, "orphaned_task")
        self.assertEqual(action.priority, 70)

    def test_orphaned_task_exhausted_attempts_marks_failed(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = {
            "task_id": "task-9",
            "run_id": "run-1",
            "attempt": 2,
            "max_attempts": 2,
        }
        plan = self.scanner(FakeLeaseView(orphaned=[issue])).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)
        self.assertEqual(action.reason, "orphan_attempts_exhausted")

    def test_task_for_terminal_run_is_noop(self) -> None:
        create_run(self.registry, state=RunState.FAILED)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(orphaned=[issue])).scan()
        self.assertEqual(len(plan), 1)
        self.assertIs(plan.actions[0].action, RecoveryAction.NOOP)
        self.assertEqual(plan.actions[0].reason, "task_for_terminal_run")

    def test_disabled_orphan_requeue_is_noop(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        policy = RecoveryPolicy(requeue_orphaned_tasks=False)
        plan = self.scanner(FakeLeaseView(orphaned=[issue]), policy).scan()
        self.assertIs(plan.actions[0].action, RecoveryAction.NOOP)
        self.assertEqual(plan.actions[0].reason, "orphan_requeue_disabled")

    def test_task_deadline_produces_mark_timed_out(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = TaskLeaseIssue(
            task_id="task-1",
            run_id="run-1",
            deadline=NOW,
        )
        plan = self.scanner(FakeLeaseView(expired=[issue])).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_TIMED_OUT)
        self.assertEqual(action.reason, "task_deadline_exceeded")
        self.assertIs(action.target_state, RunState.TIMED_OUT)

    def test_duplicate_expired_and_orphan_issue_is_deduplicated(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        view = FakeLeaseView(expired=[issue], orphaned=[issue])
        plan = self.scanner(view).scan()
        self.assertEqual(len(plan), 1)
        self.assertIs(plan.actions[0].action, RecoveryAction.REQUEUE_TASK)
        self.assertEqual(plan.actions[0].reason, "expired_lease")

    def test_stuck_running_run_marks_failed(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        plan = self.scanner().scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)
        self.assertEqual(action.reason, "running_run_stuck")
        self.assertEqual(action.priority, 85)

    def test_stuck_running_run_with_recent_heartbeat_is_ignored(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 50)
        heartbeats = HeartbeatTracker(clock=self.clock)
        heartbeats.record_run("run-1")
        plan = self.scanner(heartbeats=heartbeats).scan()
        self.assertEqual(plan.actions, ())

    def test_stuck_running_run_with_live_lease_is_ignored(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        view = FakeLeaseView(live=[{"task_id": "task-1", "run_id": "run-1"}])
        plan = self.scanner(view).scan()
        self.assertEqual(plan.actions, ())

    def test_stuck_running_run_without_optional_live_view_still_detects(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        plan = self.scanner(MinimalLeaseView()).scan()
        self.assertIs(plan.actions[0].action, RecoveryAction.MARK_FAILED)

    def test_fresh_running_run_is_not_stuck(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD - 1)
        plan = self.scanner().scan()
        self.assertEqual(plan.actions, ())

    def test_stuck_running_run_can_compensate_by_policy(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        policy = RecoveryPolicy(stuck_run_action=RecoveryAction.COMPENSATE)
        plan = self.scanner(policy=policy).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.COMPENSATE)
        self.assertIs(action.target_state, RunState.COMPENSATING)

    def test_task_requeue_suppresses_stuck_run_failure(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(orphaned=[issue])).scan()
        self.assertEqual(len(plan), 1)
        self.assertIs(plan.actions[0].action, RecoveryAction.REQUEUE_TASK)

    def test_paused_run_is_excluded_by_default(self) -> None:
        create_run(self.registry, state=RunState.PAUSED)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        self.assertEqual(self.scanner().scan().actions, ())

    def test_waiting_approval_run_is_excluded_by_default(self) -> None:
        create_run(self.registry, state=RunState.WAITING_APPROVAL)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        self.assertEqual(self.scanner().scan().actions, ())

    def test_paused_run_resumes_when_exclusion_disabled(self) -> None:
        create_run(self.registry, state=RunState.PAUSED)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        policy = RecoveryPolicy(exclude_paused=False)
        plan = self.scanner(policy=policy).scan()
        action = plan.actions[0]
        self.assertIs(action.action, RecoveryAction.RESUME_RUN)
        self.assertEqual(action.reason, "stale_paused_run")
        self.assertIs(action.target_state, RunState.RUNNING)

    def test_waiting_run_resumes_when_exclusion_disabled(self) -> None:
        create_run(self.registry, state=RunState.WAITING_APPROVAL)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        policy = RecoveryPolicy(exclude_waiting_approval=False)
        plan = self.scanner(policy=policy).scan()
        self.assertIs(plan.actions[0].action, RecoveryAction.RESUME_RUN)
        self.assertEqual(plan.actions[0].reason, "stale_waiting_approval_run")

    def test_stale_pending_run_resumes_to_queued(self) -> None:
        create_run(self.registry, state=RunState.PENDING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.RESUME_RUN)
        self.assertIs(action.target_state, RunState.QUEUED)

    def test_stale_queued_run_resumes_to_running(self) -> None:
        create_run(self.registry, state=RunState.QUEUED)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.RESUME_RUN)
        self.assertIs(action.target_state, RunState.RUNNING)
        self.assertEqual(action.reason, "stale_queued_run")

    def test_stale_retrying_run_resumes_to_running(self) -> None:
        create_run(self.registry, state=RunState.RETRYING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.RESUME_RUN)
        self.assertIs(action.target_state, RunState.RUNNING)

    def test_stale_resume_can_be_disabled(self) -> None:
        create_run(self.registry, state=RunState.QUEUED)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        plan = self.scanner(policy=RecoveryPolicy(resume_stale_runs=False)).scan()
        self.assertEqual(plan.actions, ())

    def test_retrying_run_past_deadline_marks_timed_out(self) -> None:
        create_run(
            self.registry,
            state=RunState.RETRYING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_TIMED_OUT)
        self.assertEqual(action.reason, "retry_deadline_exceeded")
        self.assertIs(action.target_state, RunState.TIMED_OUT)

    def test_running_run_past_deadline_marks_timed_out(self) -> None:
        create_run(
            self.registry,
            state=RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_TIMED_OUT)
        self.assertEqual(action.reason, "run_deadline_exceeded")

    def test_deadline_policy_mark_failed(self) -> None:
        create_run(
            self.registry,
            state=RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        policy = RecoveryPolicy(deadline_handling=DeadlineHandling.MARK_FAILED)
        action = self.scanner(policy=policy).scan().actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)

    def test_deadline_policy_compensate(self) -> None:
        create_run(
            self.registry,
            state=RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        policy = RecoveryPolicy(deadline_handling=DeadlineHandling.COMPENSATE)
        action = self.scanner(policy=policy).scan().actions[0]
        self.assertIs(action.action, RecoveryAction.COMPENSATE)
        self.assertIs(action.target_state, RunState.COMPENSATING)

    def test_deadline_policy_ignore_skips_deadline_action(self) -> None:
        create_run(
            self.registry,
            state=RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        policy = RecoveryPolicy(
            deadline_handling=DeadlineHandling.IGNORE,
            stuck_run_threshold=1000,
        )
        self.assertEqual(self.scanner(policy=policy).scan().actions, ())

    def test_deadline_dominates_task_requeue(self) -> None:
        create_run(
            self.registry,
            state=RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        self.clock.advance(20)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(expired=[issue])).scan()
        self.assertEqual(len(plan), 1)
        self.assertIs(plan.actions[0].action, RecoveryAction.MARK_TIMED_OUT)

    def test_compensating_stuck_run_escalates_to_failed(self) -> None:
        create_run(self.registry, state=RunState.COMPENSATING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        action = self.scanner().scan().actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)
        self.assertEqual(action.reason, "compensating_run_stuck")
        self.assertEqual(action.priority, 90)

    def test_fresh_compensating_run_is_untouched(self) -> None:
        create_run(self.registry, state=RunState.COMPENSATING)
        self.assertEqual(self.scanner().scan().actions, ())

    def test_max_recovery_attempts_escalates_to_mark_failed(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        scanner = self.scanner(
            FakeLeaseView(expired=[issue]),
            RecoveryPolicy(max_recovery_attempts=1),
        )
        first = scanner.scan()
        self.assertIs(first.actions[0].action, RecoveryAction.REQUEUE_TASK)
        self.assertEqual(scanner.recovery_attempts("run-1"), 1)
        second = scanner.scan()
        action = second.actions[0]
        self.assertIs(action.action, RecoveryAction.MARK_FAILED)
        self.assertEqual(action.reason, "max_recovery_attempts_exceeded")
        self.assertEqual(action.task_id, "task-1")
        self.assertEqual(action.priority, 120)

    def test_reset_attempts_allows_recovery_again(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        scanner = self.scanner(
            FakeLeaseView(expired=[issue]),
            RecoveryPolicy(max_recovery_attempts=1),
        )
        scanner.scan()
        scanner.reset_attempts("run-1")
        self.assertEqual(scanner.recovery_attempts("run-1"), 0)
        self.assertIs(scanner.scan().actions[0].action, RecoveryAction.REQUEUE_TASK)
        scanner.reset_attempts()
        self.assertEqual(scanner.attempts, {})

    def test_max_actions_cap_keeps_highest_priority(self) -> None:
        create_run(
            self.registry,
            "deadline-run",
            RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        create_run(self.registry, "task-run", RunState.RUNNING)
        self.clock.advance(20)
        view = FakeLeaseView(
            expired=[{"task_id": "task-1", "run_id": "task-run"}]
        )
        policy = RecoveryPolicy(max_actions_per_scan=1)
        plan = self.scanner(view, policy).scan()
        self.assertEqual(len(plan), 1)
        self.assertIs(plan.actions[0].action, RecoveryAction.MARK_TIMED_OUT)
        self.assertTrue(plan.truncated)
        self.assertEqual(plan.dropped_count, 1)

    def test_per_tenant_cap_limits_actions(self) -> None:
        create_run(self.registry, state=RunState.RUNNING, tenant_id="tenant-a")
        issues = [
            {"task_id": f"task-{index}", "run_id": "run-1"}
            for index in range(4)
        ]
        policy = RecoveryPolicy(per_tenant_cap=2)
        plan = self.scanner(FakeLeaseView(expired=issues), policy).scan()
        self.assertEqual(len(plan), 2)
        self.assertEqual(plan.dropped_count, 2)
        self.assertTrue(plan.truncated)

    def test_actions_are_sorted_by_priority(self) -> None:
        create_run(
            self.registry,
            "deadline-run",
            RunState.RUNNING,
            deadline=NOW + timedelta(seconds=10),
        )
        create_run(self.registry, "task-run", RunState.RUNNING)
        self.clock.advance(20)
        view = FakeLeaseView(
            expired=[{"task_id": "task-1", "run_id": "task-run"}]
        )
        plan = self.scanner(view).scan()
        self.assertEqual(
            [action.priority for action in plan.actions],
            sorted([action.priority for action in plan.actions], reverse=True),
        )
        self.assertIs(plan.actions[0].action, RecoveryAction.MARK_TIMED_OUT)

    def test_scanner_aliases_and_policies_alias(self) -> None:
        policy = RecoveryPolicy()
        scanner = RecoveryScanner(
            self.registry,
            FakeLeaseView(),
            policies=policy,
            clock=self.clock,
        )
        self.assertIs(scanner.policy, policy)
        self.assertEqual(scanner.plan().actions, ())
        self.assertEqual(scanner.build_plan().actions, ())

    def test_scanner_normalizes_mapping_and_attribute_issues(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        object_issue = TaskLeaseIssue(task_id="task-a", run_id="run-1")
        mapping_issue = {"task_id": "task-b", "run_id": "run-1"}
        view = FakeLeaseView(orphaned=[object_issue, mapping_issue])
        plan = self.scanner(view).scan()
        self.assertEqual({action.task_id for action in plan.actions}, {"task-a", "task-b"})

    def test_scanner_calls_lease_view_with_scan_timestamp(self) -> None:
        view = FakeLeaseView()
        scanner = self.scanner(view)
        explicit = NOW + timedelta(seconds=42)
        scanner.scan(now=explicit)
        self.assertEqual(
            view.calls,
            [("expired", explicit), ("orphaned", explicit), ("live", explicit)],
        )

    def test_scanner_excludes_paused_run_task_issues(self) -> None:
        create_run(self.registry, state=RunState.PAUSED)
        issue = {"task_id": "task-1", "run_id": "run-1"}
        plan = self.scanner(FakeLeaseView(orphaned=[issue])).scan()
        self.assertEqual(plan.actions, ())

    def test_scanner_thread_safe_concurrent_scans(self) -> None:
        create_run(self.registry, state=RunState.RUNNING)
        self.clock.advance(DEFAULT_STUCK_RUN_THRESHOLD + 1)
        scanner = self.scanner()
        results: list[int] = []
        lock = threading.Lock()

        def run_scan() -> None:
            plan = scanner.scan()
            with lock:
                results.append(len(plan))

        threads = [threading.Thread(target=run_scan) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, [1] * 6)


class RecoveryExecutorTests(unittest.TestCase):
    """Validate callback application, dry runs, failures, and idempotency."""

    def setUp(self) -> None:
        self.clock = FakeClock()

    def test_requeue_callback_receives_action_item(self) -> None:
        calls: list[RecoveryActionItem] = []
        action = make_action()
        executor = RecoveryExecutor(calls.append, clock=self.clock)
        report = executor.execute(make_plan(action))
        self.assertEqual(calls, [action])
        self.assertEqual(report.applied_count, 1)
        self.assertTrue(report.all_applied)

    def test_requeue_callback_two_argument_form(self) -> None:
        calls: list[tuple[str | None, str | None]] = []
        action = make_action()
        executor = RecoveryExecutor(
            lambda run_id, task_id: calls.append((run_id, task_id)),
            clock=self.clock,
        )
        executor.execute(make_plan(action))
        self.assertEqual(calls, [("run-1", "task-1")])

    def test_requeue_callback_three_argument_form(self) -> None:
        calls: list[tuple[str | None, str | None, str]] = []
        action = make_action(reason="lease gone")
        executor = RecoveryExecutor(
            lambda run_id, task_id, reason: calls.append((run_id, task_id, reason)),
            clock=self.clock,
        )
        executor.execute(make_plan(action))
        self.assertEqual(calls, [("run-1", "task-1", "lease gone")])

    def test_requeue_callback_four_argument_form(self) -> None:
        calls: list[tuple[str | None, str | None, str, dict[str, Any]]] = []
        action = make_action(metadata={"worker": "w1"})
        executor = RecoveryExecutor(
            lambda run_id, task_id, reason, metadata: calls.append(
                (run_id, task_id, reason, metadata)
            ),
            clock=self.clock,
        )
        executor.execute(make_plan(action))
        self.assertEqual(calls, [("run-1", "task-1", "test", {"worker": "w1"})])

    def test_transition_callback_one_argument_form(self) -> None:
        calls: list[RecoveryActionItem] = []
        action = make_action(RecoveryAction.MARK_FAILED, task_id=None)
        executor = RecoveryExecutor(transition=calls.append, clock=self.clock)
        executor.execute(make_plan(action))
        self.assertEqual(calls, [action])

    def test_transition_callback_two_argument_form(self) -> None:
        calls: list[tuple[str | None, RunState | None]] = []
        action = make_action(RecoveryAction.MARK_TIMED_OUT, task_id=None)
        executor = RecoveryExecutor(
            transition=lambda run_id, state: calls.append((run_id, state)),
            clock=self.clock,
        )
        executor.execute(make_plan(action))
        self.assertEqual(calls, [("run-1", RunState.TIMED_OUT)])

    def test_transition_callback_three_and_four_argument_forms(self) -> None:
        calls: list[tuple[Any, ...]] = []
        action = make_action(
            RecoveryAction.COMPENSATE,
            task_id=None,
            reason="rollback",
            metadata={"step": 1},
        )
        executor = RecoveryExecutor(
            transition=lambda run_id, state, reason, metadata: calls.append(
                (run_id, state, reason, metadata)
            ),
            clock=self.clock,
        )
        executor.execute(make_plan(action))
        self.assertEqual(
            calls,
            [("run-1", RunState.COMPENSATING, "rollback", {"step": 1})],
        )

    def test_dry_run_does_not_call_callbacks_or_record_idempotency(self) -> None:
        calls: list[object] = []
        actions = (
            make_action(),
            make_action(RecoveryAction.MARK_FAILED, task_id=None),
        )
        executor = RecoveryExecutor(
            calls.append,
            calls.append,
            clock=self.clock,
            dry_run=True,
        )
        report = executor.execute(make_plan(*actions))
        self.assertTrue(report.dry_run)
        self.assertEqual(report.dry_run_count, 2)
        self.assertEqual(calls, [])
        self.assertEqual(executor.applied_key_count, 0)
        real_report = executor.execute(make_plan(*actions), dry_run=False)
        self.assertEqual(real_report.applied_count, 2)
        self.assertEqual(len(calls), 2)

    def test_noop_action_is_skipped_without_callback(self) -> None:
        calls: list[object] = []
        action = make_action(RecoveryAction.NOOP, reason="nothing")
        executor = RecoveryExecutor(calls.append, calls.append, clock=self.clock)
        report = executor.execute(make_plan(action))
        self.assertEqual(calls, [])
        self.assertEqual(report.outcomes[0].status, RecoveryOutcomeStatus.SKIPPED)
        self.assertEqual(report.outcomes[0].skip_reason, "noop")

    def test_failed_callback_is_recorded_and_processing_continues(self) -> None:
        calls: list[str] = []

        def requeue(run_id: str | None, task_id: str | None) -> None:
            if task_id == "task-1":
                raise ValueError("boom")
            calls.append(str(task_id))

        actions = (
            make_action(task_id="task-1"),
            make_action(task_id="task-2"),
        )
        executor = RecoveryExecutor(requeue, clock=self.clock)
        report = executor.execute(make_plan(*actions))
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(report.applied_count, 1)
        self.assertTrue(report.partial_failure)
        self.assertEqual(calls, ["task-2"])
        failed = report.outcomes[0]
        self.assertEqual(failed.error_type, "ValueError")
        self.assertEqual(failed.error_message, "boom")
        self.assertEqual(failed.error_code, "ValueError")

    def test_stop_on_error_skips_remaining_actions(self) -> None:
        calls: list[str] = []

        def requeue(run_id: str | None, task_id: str | None) -> None:
            calls.append(str(task_id))
            raise RuntimeError("fail")

        actions = (
            make_action(task_id="task-1"),
            make_action(task_id="task-2"),
        )
        executor = RecoveryExecutor(requeue, clock=self.clock, stop_on_error=True)
        report = executor.execute(make_plan(*actions))
        self.assertTrue(report.stopped_early)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(report.skipped_count, 1)
        self.assertEqual(report.outcomes[1].skip_reason, "stopped_after_failure")
        self.assertEqual(calls, ["task-1"])

    def test_missing_requeue_callback_fails_outcome(self) -> None:
        action = make_action()
        executor = RecoveryExecutor(transition=lambda action: None, clock=self.clock)
        report = executor.execute(make_plan(action))
        outcome = report.outcomes[0]
        self.assertEqual(outcome.status, RecoveryOutcomeStatus.FAILED)
        self.assertEqual(outcome.error_type, "MissingRecoveryCallbackError")
        self.assertEqual(outcome.error_code, MissingRecoveryCallbackError.code)

    def test_missing_transition_callback_fails_outcome(self) -> None:
        action = make_action(RecoveryAction.MARK_FAILED, task_id=None)
        executor = RecoveryExecutor(requeue=lambda action: None, clock=self.clock)
        report = executor.execute(make_plan(action))
        self.assertEqual(report.outcomes[0].error_type, "MissingRecoveryCallbackError")

    def test_invalid_action_shape_fails_outcome(self) -> None:
        action = make_action(RecoveryAction.REQUEUE_TASK, task_id=None)
        calls: list[object] = []
        executor = RecoveryExecutor(lambda action: calls.append(action), clock=self.clock)
        report = executor.execute(make_plan(action))
        self.assertEqual(report.outcomes[0].status, RecoveryOutcomeStatus.FAILED)
        self.assertEqual(report.outcomes[0].error_type, "ExecutionValidationError")
        self.assertEqual(calls, [])

    def test_rerunning_same_plan_is_idempotent(self) -> None:
        calls: list[object] = []
        plan = make_plan(make_action())
        executor = RecoveryExecutor(calls.append, clock=self.clock)
        first = executor.execute(plan)
        second = executor.execute(plan)
        self.assertEqual(first.applied_count, 1)
        self.assertEqual(second.skipped_count, 1)
        self.assertEqual(second.duplicate_count, 1)
        self.assertEqual(second.outcomes[0].skip_reason, "already_applied")
        self.assertEqual(len(calls), 1)
        self.assertEqual(executor.applied_key_count, 1)

    def test_different_plan_same_action_key_is_idempotent(self) -> None:
        calls: list[object] = []
        executor = RecoveryExecutor(calls.append, clock=self.clock)
        first_action = make_action(reason="first")
        second_action = make_action(reason="second")
        executor.execute(make_plan(first_action))
        report = executor.execute(make_plan(second_action))
        self.assertEqual(report.duplicate_count, 1)
        self.assertEqual(len(calls), 1)

    def test_idempotency_expires_after_ttl(self) -> None:
        calls: list[object] = []
        plan = make_plan(make_action())
        executor = RecoveryExecutor(calls.append, clock=self.clock, applied_ttl=10)
        executor.execute(plan)
        self.clock.advance(9)
        self.assertEqual(executor.execute(plan).duplicate_count, 1)
        self.clock.advance(1)
        self.assertEqual(executor.execute(plan).applied_count, 1)
        self.assertEqual(len(calls), 2)

    def test_callback_failure_releases_idempotency_key(self) -> None:
        calls: list[object] = []
        plan = make_plan(make_action())

        def broken(action: RecoveryActionItem) -> None:
            raise RuntimeError("transient")

        executor = RecoveryExecutor(broken, clock=self.clock)
        first = executor.execute(plan)
        self.assertEqual(first.failed_count, 1)
        self.assertEqual(executor.applied_key_count, 0)
        second = executor.execute(plan, requeue=calls.append)
        self.assertEqual(second.applied_count, 1)
        self.assertEqual(len(calls), 1)

    def test_purge_expired_reset_and_count(self) -> None:
        executor = RecoveryExecutor(lambda action: None, clock=self.clock, applied_ttl=10)
        executor.execute(make_plan(make_action()))
        self.assertEqual(executor.applied_key_count, 1)
        self.clock.advance(10)
        self.assertEqual(executor.applied_key_count, 0)
        executor.execute(make_plan(make_action()))
        executor.reset_idempotency()
        self.assertEqual(executor.applied_key_count, 0)

    def test_execute_accepts_callback_overrides(self) -> None:
        calls: list[object] = []
        executor = RecoveryExecutor(clock=self.clock)
        action = make_action(RecoveryAction.MARK_FAILED, task_id=None)
        report = executor.execute(
            make_plan(action),
            transition=lambda run_id, state: calls.append((run_id, state)),
        )
        self.assertEqual(report.applied_count, 1)
        self.assertEqual(calls, [("run-1", RunState.FAILED)])

    def test_execute_validates_plan_and_arguments(self) -> None:
        executor = RecoveryExecutor(lambda action: None, clock=self.clock)
        with self.assertRaises(ExecutionValidationError):
            executor.execute(object())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            executor.execute(make_plan(), dry_run="yes")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            executor.execute(make_plan(), requeue="bad")  # type: ignore[arg-type]

    def test_executor_constructor_validates_inputs(self) -> None:
        for kwargs in (
            {"requeue": "bad"},
            {"transition": 1},
            {"applied_ttl": 0},
            {"applied_ttl": -1},
            {"dry_run": "yes"},
            {"stop_on_error": 1},
            {"clock": object()},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    RecoveryExecutor(**kwargs)  # type: ignore[arg-type]

    def test_executor_report_serialization(self) -> None:
        executor = RecoveryExecutor(lambda action: None, clock=self.clock)
        report = executor.execute(make_plan(make_action()))
        document = report.to_dict()
        self.assertEqual(document["applied_count"], 1)
        self.assertEqual(document["outcomes"][0]["status"], "applied")
        self.assertEqual(document["plan"]["actions"][0]["task_id"], "task-1")

    def test_concurrent_execution_applies_same_plan_once(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls: list[object] = []

        def callback(action: RecoveryActionItem) -> None:
            calls.append(action)
            started.set()
            release.wait(timeout=2.0)

        plan = make_plan(make_action())
        executor = RecoveryExecutor(callback, clock=self.clock)
        reports: list[RecoveryExecutionReport] = []

        first_thread = threading.Thread(target=lambda: reports.append(executor.execute(plan)))
        first_thread.start()
        self.assertTrue(started.wait(timeout=1.0))
        second_report = executor.execute(plan)
        release.set()
        first_thread.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(second_report.duplicate_count, 1)
        self.assertEqual(reports[0].applied_count, 1)

    def test_report_empty_plan(self) -> None:
        executor = RecoveryExecutor(lambda action: None, clock=self.clock)
        report = executor.execute(make_plan())
        self.assertEqual(report.total_count, 0)
        self.assertTrue(report.all_applied)
        self.assertTrue(report.all_succeeded)
        self.assertFalse(report.partial_failure)

    def test_outcome_timestamps_use_injected_clock(self) -> None:
        executor = RecoveryExecutor(lambda action: None, clock=self.clock)
        report = executor.execute(make_plan(make_action()))
        self.assertEqual(report.started_at, NOW)
        self.assertEqual(report.finished_at, NOW)
        self.assertEqual(report.outcomes[0].started_at, NOW)
        self.assertEqual(report.outcomes[0].finished_at, NOW)


if __name__ == "__main__":
    unittest.main()

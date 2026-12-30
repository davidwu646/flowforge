"""Standard-library tests for execution run lifecycle management."""

from __future__ import annotations

import threading
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    ALLOWED_NODE_TRANSITIONS,
    ALLOWED_RUN_TRANSITIONS,
    MAX_PAGE_LIMIT,
    NODE_STATE_MACHINE,
    NODE_TERMINAL_STATES,
    NODE_TRANSITIONS,
    RUN_STATE_MACHINE,
    RUN_TERMINAL_STATES,
    RUN_TRANSITIONS,
    ExecutionValidationError,
    InvalidTransitionError,
    NodeState,
    OptimisticConcurrencyError,
    RunExistsError,
    RunNotFoundError,
    RunRecord,
    RunRegistry,
    RunState,
    RunTransitionEvent,
    StateMachine,
    TransitionRecord,
    VersionConflictError,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """Thread-safe deterministic wall clock used by registry tests."""

    def __init__(self, current: datetime = NOW) -> None:
        self.current = current
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += timedelta(seconds=seconds)


def make_record(**overrides: Any) -> RunRecord:
    """Create a valid pending run record for tests."""

    values: dict[str, Any] = {
        "run_id": "run-1",
        "workflow_id": "wf-1",
        "tenant_id": "tenant-a",
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return RunRecord(**values)


def reachable_states(mapping: Any, start: Any) -> set[Any]:
    """Return every state reachable from *start* through *mapping*."""

    reached: set[Any] = set()
    stack = [start]
    while stack:
        state = stack.pop()
        if state in reached:
            continue
        reached.add(state)
        stack.extend(mapping[state] - reached)
    return reached


class StateDefinitionTests(unittest.TestCase):
    """Validate enum members, explicit transition tables, and reachability."""

    def test_run_state_has_exact_members(self) -> None:
        self.assertEqual(
            set(RunState),
            {
                RunState.PENDING,
                RunState.QUEUED,
                RunState.RUNNING,
                RunState.PAUSED,
                RunState.WAITING_APPROVAL,
                RunState.RETRYING,
                RunState.SUCCEEDED,
                RunState.FAILED,
                RunState.CANCELLED,
                RunState.TIMED_OUT,
                RunState.COMPENSATING,
                RunState.COMPENSATED,
            },
        )

    def test_node_state_has_exact_members(self) -> None:
        self.assertEqual(
            set(NodeState),
            {
                NodeState.PENDING,
                NodeState.READY,
                NodeState.RUNNING,
                NodeState.SUCCEEDED,
                NodeState.FAILED,
                NodeState.SKIPPED,
                NodeState.CANCELLED,
                NodeState.RETRYING,
            },
        )

    def test_run_transition_table_contains_every_state(self) -> None:
        self.assertEqual(set(RUN_TRANSITIONS), set(RunState))
        self.assertIs(ALLOWED_RUN_TRANSITIONS, RUN_TRANSITIONS)

    def test_node_transition_table_contains_every_state(self) -> None:
        self.assertEqual(set(NODE_TRANSITIONS), set(NodeState))
        self.assertIs(ALLOWED_NODE_TRANSITIONS, NODE_TRANSITIONS)

    def test_run_transition_targets_are_valid_states(self) -> None:
        for state, targets in RUN_TRANSITIONS.items():
            with self.subTest(state=state):
                self.assertIsInstance(targets, frozenset)
                self.assertTrue(all(isinstance(target, RunState) for target in targets))

    def test_node_transition_targets_are_valid_states(self) -> None:
        for state, targets in NODE_TRANSITIONS.items():
            with self.subTest(state=state):
                self.assertIsInstance(targets, frozenset)
                self.assertTrue(all(isinstance(target, NodeState) for target in targets))

    def test_every_run_state_is_reachable_from_pending(self) -> None:
        self.assertEqual(reachable_states(RUN_TRANSITIONS, RunState.PENDING), set(RunState))

    def test_every_node_state_is_reachable_from_pending(self) -> None:
        reached = reachable_states(NODE_TRANSITIONS, NodeState.PENDING)
        self.assertEqual(reached, set(NodeState))

    def test_run_terminal_states_are_exact_and_have_no_exits(self) -> None:
        expected = {
            RunState.SUCCEEDED,
            RunState.FAILED,
            RunState.CANCELLED,
            RunState.TIMED_OUT,
            RunState.COMPENSATED,
        }
        self.assertEqual(RUN_TERMINAL_STATES, expected)
        for state in expected:
            with self.subTest(state=state):
                self.assertEqual(RUN_TRANSITIONS[state], frozenset())
                self.assertTrue(state.is_terminal)
        non_terminal = set(RunState) - expected
        self.assertTrue(all(not state.is_terminal for state in non_terminal))

    def test_node_terminal_states_are_exact_and_have_no_exits(self) -> None:
        expected = {
            NodeState.SUCCEEDED,
            NodeState.FAILED,
            NodeState.SKIPPED,
            NodeState.CANCELLED,
        }
        self.assertEqual(NODE_TERMINAL_STATES, expected)
        for state in expected:
            with self.subTest(state=state):
                self.assertEqual(NODE_TRANSITIONS[state], frozenset())
                self.assertTrue(state.is_terminal)
        non_terminal = set(NodeState) - expected
        self.assertTrue(all(not state.is_terminal for state in non_terminal))

    def test_state_enum_exposes_allowed_transition_properties(self) -> None:
        self.assertEqual(
            RunState.RUNNING.allowed_transitions,
            RUN_TRANSITIONS[RunState.RUNNING],
        )
        self.assertEqual(
            NodeState.READY.allowed_transitions,
            NODE_TRANSITIONS[NodeState.READY],
        )

    def test_documented_compensation_transitions(self) -> None:
        self.assertIn(RunState.COMPENSATING, RUN_TRANSITIONS[RunState.RUNNING])
        self.assertEqual(
            RUN_TRANSITIONS[RunState.COMPENSATING],
            frozenset(
                {RunState.COMPENSATED, RunState.FAILED, RunState.CANCELLED}
            ),
        )


class StateMachineTests(unittest.TestCase):
    """Validate the generic transition guard and canonical machines."""

    def test_guard_allows_valid_transition(self) -> None:
        self.assertTrue(RUN_STATE_MACHINE.allows(RunState.PENDING, RunState.QUEUED))
        self.assertIsNone(RUN_STATE_MACHINE.guard(RunState.PENDING, RunState.QUEUED))

    def test_guard_rejects_invalid_transition_with_attributes(self) -> None:
        with self.assertRaises(InvalidTransitionError) as context:
            RUN_STATE_MACHINE.guard(RunState.SUCCEEDED, RunState.RUNNING)
        error = context.exception
        self.assertIs(error.from_state, RunState.SUCCEEDED)
        self.assertIs(error.to_state, RunState.RUNNING)
        self.assertEqual(error.allowed, frozenset())
        self.assertIs(error.from_, RunState.SUCCEEDED)
        self.assertIs(error.to, RunState.RUNNING)
        self.assertEqual(error.details["from"], "succeeded")
        self.assertEqual(error.details["to"], "running")

    def test_validate_and_ensure_allowed_aliases(self) -> None:
        with self.assertRaises(InvalidTransitionError):
            RUN_STATE_MACHINE.validate(RunState.PENDING, RunState.SUCCEEDED)
        with self.assertRaises(InvalidTransitionError):
            NODE_STATE_MACHINE.ensure_allowed(NodeState.SUCCEEDED, NodeState.READY)

    def test_allowed_from_unknown_state_is_empty(self) -> None:
        machine: StateMachine[NodeState] = StateMachine(NODE_TRANSITIONS)
        self.assertEqual(machine.allowed_from("unknown"), frozenset())  # type: ignore[arg-type]

    def test_terminal_state_with_outgoing_edge_is_rejected(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            StateMachine(
                {NodeState.READY: frozenset({NodeState.RUNNING})},
                frozenset({NodeState.READY}),
            )

    def test_canonical_machine_factories_return_singletons(self) -> None:
        self.assertIs(StateMachine.for_runs(), RUN_STATE_MACHINE)
        self.assertIs(StateMachine.for_nodes(), NODE_STATE_MACHINE)
        self.assertTrue(RUN_STATE_MACHINE.is_terminal(RunState.FAILED))
        self.assertFalse(NODE_STATE_MACHINE.is_terminal(NodeState.RUNNING))


class RunRecordTests(unittest.TestCase):
    """Validate run record fields, transitions, helpers, and derived values."""

    def test_default_record_is_pending_and_empty(self) -> None:
        record = make_record()
        self.assertIs(record.state, RunState.PENDING)
        self.assertEqual(record.version, 0)
        self.assertEqual(record.history, ())
        self.assertEqual(record.progress_percent, 0.0)
        self.assertIsNone(record.duration)
        self.assertIsNone(record.started_at)
        self.assertIsNone(record.finished_at)

    def test_transition_updates_state_version_and_history(self) -> None:
        record = make_record()
        transition_time = NOW + timedelta(seconds=1)
        returned = record.transition(
            RunState.QUEUED,
            0,
            actor="scheduler",
            reason="queued",
            metadata={"queue": "default"},
            timestamp=transition_time,
        )
        self.assertIs(returned, record)
        self.assertIs(record.state, RunState.QUEUED)
        self.assertEqual(record.version, 1)
        self.assertEqual(record.updated_at, transition_time)
        self.assertEqual(len(record.history), 1)
        entry = record.history[0]
        self.assertIs(entry.from_state, RunState.PENDING)
        self.assertIs(entry.to_state, RunState.QUEUED)
        self.assertEqual(entry.actor, "scheduler")
        self.assertEqual(entry.reason, "queued")
        self.assertEqual(entry.metadata, {"queue": "default"})
        self.assertEqual(entry.version, 1)

    def test_running_sets_started_and_terminal_sets_finished(self) -> None:
        record = make_record()
        record.transition(RunState.QUEUED, timestamp=NOW + timedelta(seconds=1))
        record.transition(RunState.RUNNING, timestamp=NOW + timedelta(seconds=2))
        self.assertEqual(record.started_at, NOW + timedelta(seconds=2))
        self.assertIsNone(record.finished_at)
        record.transition(RunState.SUCCEEDED, timestamp=NOW + timedelta(seconds=7))
        self.assertEqual(record.finished_at, NOW + timedelta(seconds=7))
        self.assertEqual(record.duration, 5.0)
        self.assertEqual(record.duration_at(NOW + timedelta(seconds=20)), 5.0)

    def test_at_is_supported_as_timestamp_alias(self) -> None:
        record = make_record()
        record.transition(RunState.CANCELLED, at=NOW + timedelta(seconds=3))
        self.assertEqual(record.updated_at, NOW + timedelta(seconds=3))
        self.assertEqual(record.finished_at, NOW + timedelta(seconds=3))

    def test_supplying_both_timestamp_and_at_is_rejected(self) -> None:
        record = make_record()
        with self.assertRaises(ExecutionValidationError):
            record.transition(
                RunState.QUEUED,
                timestamp=NOW,
                at=NOW,
            )

    def test_history_metadata_is_defensively_copied(self) -> None:
        metadata = {"nested": {"value": 1}}
        record = make_record()
        record.transition(RunState.QUEUED, metadata=metadata)
        metadata["nested"]["value"] = 99
        self.assertEqual(record.history[0].metadata["nested"]["value"], 1)
        with self.assertRaises(TypeError):
            record.history[0].metadata["new"] = True  # type: ignore[index]

    def test_transition_rejects_invalid_table_edge(self) -> None:
        record = make_record()
        with self.assertRaises(InvalidTransitionError) as context:
            record.transition(RunState.SUCCEEDED)
        self.assertIs(context.exception.from_state, RunState.PENDING)
        self.assertIs(context.exception.to_state, RunState.SUCCEEDED)

    def test_transition_rejects_self_loop(self) -> None:
        record = make_record()
        record.transition(RunState.QUEUED)
        record.transition(RunState.RUNNING)
        with self.assertRaises(InvalidTransitionError):
            record.transition(RunState.RUNNING)

    def test_terminal_run_cannot_leave_terminal_state(self) -> None:
        record = make_record()
        record.cancel()
        with self.assertRaises(InvalidTransitionError):
            record.transition(RunState.RUNNING)

    def test_stale_expected_version_raises_conflict(self) -> None:
        record = make_record()
        record.transition(RunState.QUEUED, 0)
        with self.assertRaises(VersionConflictError) as context:
            record.transition(RunState.RUNNING, 0)
        self.assertIsInstance(context.exception, OptimisticConcurrencyError)
        self.assertEqual(context.exception.expected_version, 0)
        self.assertEqual(context.exception.actual_version, 1)
        self.assertEqual(record.version, 1)

    def test_invalid_expected_version_type_is_rejected(self) -> None:
        record = make_record()
        for value in (-1, True, "0", 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ExecutionValidationError):
                    record.transition(RunState.QUEUED, value)  # type: ignore[arg-type]

    def test_pause_resume_cancel_helpers(self) -> None:
        record = make_record()
        record.transition(RunState.QUEUED)
        record.transition(RunState.RUNNING)
        record.pause(2, reason="operator")
        self.assertIs(record.state, RunState.PAUSED)
        self.assertEqual(record.version, 3)
        record.resume(3)
        self.assertIs(record.state, RunState.RUNNING)
        record.cancel(4, reason="stop")
        self.assertIs(record.state, RunState.CANCELLED)
        self.assertEqual(record.version, 5)

    def test_invalid_pause_and_resume_are_guarded(self) -> None:
        record = make_record()
        with self.assertRaises(InvalidTransitionError):
            record.pause()
        with self.assertRaises(InvalidTransitionError):
            record.resume()

    def test_progress_percent_counts_all_terminal_node_outcomes(self) -> None:
        record = make_record(
            total_nodes=8,
            completed_nodes=3,
            failed_nodes=1,
            skipped_nodes=2,
        )
        self.assertEqual(record.progress_percent, 75.0)
        self.assertEqual(record.completion_percent, 37.5)
        self.assertEqual(record.total, 8)
        self.assertEqual(record.completed, 3)
        self.assertEqual(record.failed, 1)
        self.assertEqual(record.skipped, 2)

    def test_progress_percent_zero_without_nodes(self) -> None:
        record = make_record()
        self.assertEqual(record.progress_percent, 0.0)
        self.assertEqual(record.completion_percent, 0.0)

    def test_duration_is_none_before_start_and_uses_updated_at_while_running(self) -> None:
        queued = make_record()
        queued.transition(RunState.QUEUED, timestamp=NOW + timedelta(seconds=1))
        self.assertIsNone(queued.duration)
        queued.transition(RunState.RUNNING, timestamp=NOW + timedelta(seconds=2))
        queued.updated_at = NOW + timedelta(seconds=6)
        self.assertEqual(queued.duration, 4.0)
        self.assertEqual(queued.duration_at(NOW + timedelta(seconds=10)), 8.0)

    def test_clone_is_fully_independent(self) -> None:
        record = make_record(total_nodes=2, completed_nodes=1)
        record.transition(RunState.QUEUED, metadata={"k": [1]})
        clone = record.clone()
        clone.transition(RunState.RUNNING)
        self.assertEqual(record.version, 1)
        self.assertEqual(clone.version, 2)
        self.assertEqual(len(record.history), 1)
        self.assertEqual(len(clone.history), 2)

    def test_invalid_identifiers_and_tenant_are_rejected(self) -> None:
        for field in ("run_id", "workflow_id"):
            for value in ("", "  ", None, 1, "bad\x00id", "x" * 256):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ExecutionValidationError):
                        make_record(**{field: value})
        for value in ("", "  ", 1, "bad\x00id"):
            with self.subTest(tenant=value):
                with self.assertRaises(ExecutionValidationError):
                    make_record(tenant_id=value)

    def test_invalid_state_is_rejected(self) -> None:
        for value in ("unknown", "", None, 1):
            with self.subTest(value=value):
                with self.assertRaises(ExecutionValidationError):
                    make_record(state=value)

    def test_invalid_node_progress_counts_are_rejected(self) -> None:
        for overrides in (
            {"total_nodes": -1},
            {"total_nodes": True},
            {"total_nodes": 1, "completed_nodes": 2},
            {"total_nodes": 2, "failed_nodes": 2, "skipped_nodes": 1},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ExecutionValidationError):
                    make_record(**overrides)

    def test_invalid_timestamps_and_ordering_are_rejected(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        for overrides in (
            {"created_at": naive},
            {"updated_at": NOW - timedelta(seconds=1)},
            {"started_at": NOW - timedelta(seconds=1)},
            {"finished_at": NOW - timedelta(seconds=1)},
            {
                "started_at": NOW + timedelta(seconds=2),
                "finished_at": NOW + timedelta(seconds=1),
            },
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ExecutionValidationError):
                    make_record(**overrides)

    def test_timestamps_are_normalized_to_utc(self) -> None:
        plus_two = timezone(timedelta(hours=2))
        local = datetime(2026, 1, 1, 14, 0, tzinfo=plus_two)
        record = make_record(created_at=local, updated_at=local, deadline=local)
        self.assertEqual(record.created_at, NOW)
        self.assertEqual(record.deadline, NOW)
        self.assertEqual(record.created_at.tzinfo, timezone.utc)

    def test_metadata_must_be_json_compatible_mapping(self) -> None:
        record = make_record()
        for metadata in ([("a", 1)], {"bad": object()}, {"bad": float("nan")}):
            with self.subTest(metadata=metadata):
                with self.assertRaises(ExecutionValidationError):
                    record.transition(RunState.CANCELLED, metadata=metadata)  # type: ignore[arg-type]

    def test_transition_record_is_frozen_and_serializable(self) -> None:
        record = make_record()
        record.transition(RunState.QUEUED, reason="go", timestamp=NOW)
        item = record.history[0]
        with self.assertRaises(FrozenInstanceError):
            item.reason = "changed"  # type: ignore[misc]
        document = item.to_dict()
        self.assertEqual(document["from_state"], "pending")
        self.assertEqual(document["to_state"], "queued")
        self.assertEqual(document["reason"], "go")
        self.assertEqual(document["timestamp"], "2026-01-01T12:00:00Z")


class RunRegistryCrudTests(unittest.TestCase):
    """Validate registry creation, retrieval, filters, pagination, and counts."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.registry = RunRegistry(clock=self.clock)

    def test_create_by_fields_and_get(self) -> None:
        created = self.registry.create(
            "run-1",
            "wf-1",
            "tenant-a",
            total_nodes=3,
            deadline=NOW + timedelta(hours=1),
        )
        self.assertEqual(created.run_id, "run-1")
        self.assertEqual(created.version, 0)
        self.assertEqual(created.deadline, NOW + timedelta(hours=1))
        fetched = self.registry.get("run-1")
        self.assertIsNot(fetched, created)
        self.assertEqual(fetched, created)
        self.assertEqual(self.registry.get_version("run-1"), 0)

    def test_create_from_record(self) -> None:
        original = make_record(run_id="run-rec", total_nodes=2)
        self.registry.create(original)
        original.total_nodes = 9
        stored = self.registry.get("run-rec")
        self.assertIsNotNone(stored)
        self.assertEqual(stored.total_nodes, 2)

    def test_duplicate_create_raises(self) -> None:
        self.registry.create("run-1", "wf-1")
        with self.assertRaises(RunExistsError):
            self.registry.create("run-1", "wf-1")

    def test_create_requires_workflow_for_string_id(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            self.registry.create("run-1")
        with self.assertRaises(ExecutionValidationError):
            self.registry.create(make_record(), workflow_id="wf-extra")

    def test_get_unknown_and_validation(self) -> None:
        self.assertIsNone(self.registry.get("missing"))
        self.assertIsNone(self.registry.get_version("missing"))
        with self.assertRaises(ExecutionValidationError):
            self.registry.get("")

    def test_create_supports_historical_timestamps(self) -> None:
        old = NOW - timedelta(hours=2)
        created = self.registry.create(
            "run-1",
            "wf-1",
            created_at=old,
            updated_at=old,
            started_at=old,
        )
        self.assertEqual(created.created_at, old)
        self.assertEqual(created.updated_at, old)
        self.assertEqual(created.started_at, old)

    def test_list_filters_by_state_tenant_and_workflow(self) -> None:
        self.registry.create("r1", "wf-a", "t1", state=RunState.PENDING)
        self.clock.advance(1)
        self.registry.create("r2", "wf-a", "t2", state=RunState.QUEUED)
        self.clock.advance(1)
        self.registry.create("r3", "wf-b", "t1", state=RunState.RUNNING)
        self.assertEqual([r.run_id for r in self.registry.list(state=RunState.PENDING)], ["r1"])
        self.assertEqual([r.run_id for r in self.registry.list(state="queued")], ["r2"])
        self.assertEqual([r.run_id for r in self.registry.list(tenant_id="t1")], ["r3", "r1"])
        self.assertEqual([r.run_id for r in self.registry.list(workflow_id="wf-a")], ["r2", "r1"])

    def test_list_accepts_multiple_states(self) -> None:
        self.registry.create("r1", "wf", state=RunState.PENDING)
        self.registry.create("r2", "wf", state=RunState.FAILED)
        self.registry.create("r3", "wf", state=RunState.RUNNING)
        result = self.registry.list(state=[RunState.PENDING, RunState.FAILED])
        self.assertEqual({r.run_id for r in result}, {"r1", "r2"})
        self.assertEqual(self.registry.list(state=[]), [])

    def test_list_pagination_and_ordering(self) -> None:
        for index in range(5):
            self.clock.advance(1)
            self.registry.create(f"r{index}", "wf")
        newest = self.registry.list(limit=2, offset=1)
        self.assertEqual([r.run_id for r in newest], ["r3", "r2"])
        oldest = self.registry.list(limit=2, offset=1, oldest_first=True)
        self.assertEqual([r.run_id for r in oldest], ["r1", "r2"])

    def test_list_validates_pagination_and_filters(self) -> None:
        for kwargs in (
            {"limit": 0},
            {"limit": MAX_PAGE_LIMIT + 1},
            {"offset": -1},
            {"state": "unknown"},
            {"oldest_first": "yes"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    self.registry.list(**kwargs)  # type: ignore[arg-type]

    def test_counts_by_state_includes_zero_states(self) -> None:
        self.registry.create("r1", "wf", state=RunState.RUNNING)
        self.registry.create("r2", "wf", state=RunState.RUNNING)
        self.registry.create("r3", "wf", state=RunState.FAILED)
        counts = self.registry.counts_by_state()
        self.assertEqual(set(counts), set(RunState))
        self.assertEqual(counts[RunState.RUNNING], 2)
        self.assertEqual(counts[RunState.FAILED], 1)
        self.assertEqual(counts[RunState.PENDING], 0)
        self.assertEqual(self.registry.counts(), counts)
        self.assertEqual(self.registry.state_counts(), counts)

    def test_snapshot_all_iteration_len_and_contains(self) -> None:
        self.registry.create("r1", "wf")
        self.registry.create("r2", "wf")
        self.assertEqual(len(self.registry), 2)
        self.assertIn("r1", self.registry)
        self.assertNotIn("missing", self.registry)
        self.assertNotIn(1, self.registry)
        self.assertEqual([r.run_id for r in self.registry.all()], ["r1", "r2"])
        self.assertEqual([r.run_id for r in self.registry], ["r1", "r2"])
        snapshots = self.registry.snapshot()
        snapshots[0].version = 99
        self.assertEqual(self.registry.get("r1").version, 0)  # type: ignore[union-attr]

    def test_callable_clock_is_accepted(self) -> None:
        registry = RunRegistry(clock=lambda: NOW)
        record = registry.create("r1", "wf")
        self.assertEqual(record.created_at, NOW)
        with self.assertRaises(ExecutionValidationError):
            RunRegistry(clock=object())  # type: ignore[arg-type]


class RunRegistryTransitionTests(unittest.TestCase):
    """Validate CAS transitions, listeners, bulk operations, and stale queries."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.registry = RunRegistry(clock=self.clock)
        self.registry.create("run-1", "wf-1", "tenant-a", total_nodes=2)

    def test_transition_with_expected_version_updates_clock_and_history(self) -> None:
        self.clock.advance(2)
        updated = self.registry.transition(
            "run-1",
            RunState.QUEUED,
            0,
            actor="api",
            reason="accepted",
            metadata={"source": "manual"},
        )
        self.assertEqual(updated.version, 1)
        self.assertIs(updated.state, RunState.QUEUED)
        self.assertEqual(updated.updated_at, NOW + timedelta(seconds=2))
        self.assertEqual(updated.history[-1].actor, "api")
        stored = self.registry.get("run-1")
        self.assertEqual(stored, updated)  # type: ignore[arg-type]

    def test_stale_cas_conflict_leaves_registry_untouched(self) -> None:
        self.registry.transition("run-1", RunState.QUEUED, 0)
        events: list[RunTransitionEvent] = []
        self.registry.add_listener(events.append)
        with self.assertRaises(VersionConflictError) as context:
            self.registry.transition("run-1", RunState.RUNNING, 0)
        self.assertEqual(context.exception.actual_version, 1)
        self.assertEqual(self.registry.get_version("run-1"), 1)
        self.assertEqual(events, [])

    def test_transition_unknown_run_raises(self) -> None:
        with self.assertRaises(RunNotFoundError):
            self.registry.transition("missing", RunState.QUEUED)

    def test_transition_without_expected_version_uses_latest(self) -> None:
        self.registry.transition("run-1", RunState.QUEUED)
        self.registry.transition("run-1", RunState.RUNNING)
        self.assertEqual(self.registry.get_version("run-1"), 2)

    def test_registry_pause_resume_cancel_helpers(self) -> None:
        self.registry.transition("run-1", RunState.QUEUED, 0)
        self.registry.transition("run-1", RunState.RUNNING, 1)
        paused = self.registry.pause("run-1", 2)
        self.assertIs(paused.state, RunState.PAUSED)
        resumed = self.registry.resume("run-1", 3)
        self.assertIs(resumed.state, RunState.RUNNING)
        cancelled = self.registry.cancel("run-1", 4)
        self.assertIs(cancelled.state, RunState.CANCELLED)
        self.assertEqual(self.registry.get_version("run-1"), 5)

    def test_listener_receives_event_snapshot(self) -> None:
        events: list[RunTransitionEvent] = []
        self.registry.add_listener(events.append)
        self.registry.transition("run-1", RunState.QUEUED, 0, actor="worker", reason="start")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.run_id, "run-1")
        self.assertIs(event.from_state, RunState.PENDING)
        self.assertIs(event.to_state, RunState.QUEUED)
        self.assertIs(event.previous_state, RunState.PENDING)
        self.assertIs(event.state, RunState.QUEUED)
        self.assertEqual(event.version, 1)
        self.assertEqual(event.actor, "worker")
        self.assertEqual(event.reason, "start")
        self.assertEqual(event.timestamp, NOW)
        self.assertIs(event.run, event.record)

    def test_listener_mutation_does_not_change_registry(self) -> None:
        def mutate(event: RunTransitionEvent) -> None:
            event.record.version = 99
            event.record.state = RunState.FAILED

        self.registry.add_listener(mutate)
        self.registry.transition("run-1", RunState.QUEUED, 0)
        stored = self.registry.get("run-1")
        self.assertEqual(stored.version, 1)  # type: ignore[union-attr]
        self.assertIs(stored.state, RunState.QUEUED)  # type: ignore[union-attr]

    def test_listener_exceptions_are_isolated(self) -> None:
        called: list[int] = []

        def broken(event: RunTransitionEvent) -> None:
            called.append(1)
            raise RuntimeError("listener failed")

        def healthy(event: RunTransitionEvent) -> None:
            called.append(2)

        self.registry.add_listener(broken)
        self.registry.add_listener(healthy)
        self.registry.transition("run-1", RunState.QUEUED, 0)
        self.assertEqual(called, [1, 2])
        self.assertEqual(self.registry.listener_error_count, 1)

    def test_listener_can_trigger_nested_transition_without_deadlock(self) -> None:
        def chain(event: RunTransitionEvent) -> None:
            if event.to_state is RunState.QUEUED:
                self.registry.transition("run-1", RunState.RUNNING, event.version)

        self.registry.add_listener(chain)
        self.registry.transition("run-1", RunState.QUEUED, 0)
        self.assertIs(self.registry.get("run-1").state, RunState.RUNNING)  # type: ignore[union-attr]
        self.assertEqual(self.registry.get_version("run-1"), 2)

    def test_listener_registration_and_removal(self) -> None:
        calls: list[str] = []

        def listener(event: RunTransitionEvent) -> None:
            calls.append(event.to_state.value)

        self.registry.add_listener(listener)
        self.registry.register_listener(listener)
        self.registry.remove_listener(listener)
        self.assertFalse(self.registry.remove_listener(listener))
        self.registry.transition("run-1", RunState.QUEUED)
        self.assertEqual(calls, [])
        with self.assertRaises(ExecutionValidationError):
            self.registry.add_listener("not-callable")  # type: ignore[arg-type]

    def test_clear_listeners(self) -> None:
        calls: list[int] = []
        self.registry.add_listener(lambda event: calls.append(1))
        self.registry.clear_listeners()
        self.registry.transition("run-1", RunState.QUEUED)
        self.assertEqual(calls, [])

    def test_bulk_transition_same_target(self) -> None:
        self.registry.create("run-2", "wf-1", "tenant-a")
        events: list[RunTransitionEvent] = []
        self.registry.add_listener(events.append)
        updated = self.registry.bulk_transition(
            ["run-1", "run-2"],
            RunState.QUEUED,
            expected_versions={"run-1": 0, "run-2": 0},
        )
        self.assertEqual([record.run_id for record in updated], ["run-1", "run-2"])
        self.assertTrue(all(record.state is RunState.QUEUED for record in updated))
        self.assertEqual(len(events), 2)

    def test_bulk_transition_mapping_targets(self) -> None:
        self.registry.create("run-2", "wf-1")
        updated = self.registry.bulk_transition(
            {"run-1": RunState.CANCELLED, "run-2": RunState.QUEUED}
        )
        self.assertIs(updated[0].state, RunState.CANCELLED)
        self.assertIs(updated[1].state, RunState.QUEUED)

    def test_bulk_transition_is_atomic_on_error(self) -> None:
        self.registry.create("run-2", "wf-1")
        events: list[RunTransitionEvent] = []
        self.registry.add_listener(events.append)
        with self.assertRaises(VersionConflictError):
            self.registry.bulk_transition(
                ["run-1", "run-2"],
                RunState.QUEUED,
                expected_versions={"run-1": 0, "run-2": 99},
            )
        self.assertEqual(self.registry.get_version("run-1"), 0)
        self.assertEqual(self.registry.get_version("run-2"), 0)
        self.assertEqual(events, [])

    def test_bulk_transition_validates_empty_and_arguments(self) -> None:
        self.assertEqual(self.registry.bulk_transition([], RunState.QUEUED), [])
        with self.assertRaises(ExecutionValidationError):
            self.registry.bulk_transition(["run-1"])
        with self.assertRaises(ExecutionValidationError):
            self.registry.bulk_transition({"run-1": RunState.QUEUED}, RunState.CANCELLED)
        with self.assertRaises(RunNotFoundError):
            self.registry.bulk_transition(["run-1", "missing"], RunState.QUEUED)

    def test_stale_runs_relative_duration_excludes_terminal(self) -> None:
        self.clock.advance(1)
        self.registry.transition("run-1", RunState.FAILED, 0)
        self.clock.advance(9)
        self.registry.create("run-2", "wf-1")
        self.clock.advance(110)
        stale = self.registry.stale_runs(60)
        self.assertEqual([record.run_id for record in stale], ["run-2"])

    def test_stale_runs_absolute_cutoff_and_includes_nonterminal(self) -> None:
        self.clock.advance(30)
        self.registry.create("run-2", "wf-1")
        cutoff = NOW + timedelta(seconds=10)
        stale = self.registry.stale_runs(cutoff)
        self.assertEqual([record.run_id for record in stale], ["run-1"])

    def test_stale_runs_state_and_terminal_overrides(self) -> None:
        self.registry.transition("run-1", RunState.FAILED, 0)
        self.clock.advance(30)
        cutoff = NOW + timedelta(seconds=1)
        self.assertEqual(self.registry.stale_runs(cutoff).__len__(), 0)
        self.assertEqual(
            [record.run_id for record in self.registry.stale_runs(cutoff, include_terminal=True)],
            ["run-1"],
        )
        self.assertEqual(
            [
                record.run_id
                for record in self.registry.stale_runs(
                    cutoff,
                    states=[RunState.FAILED],
                )
            ],
            ["run-1"],
        )

    def test_stale_query_aliases_and_validation(self) -> None:
        cutoff = NOW + timedelta(seconds=1)
        self.assertEqual(self.registry.find_stale_runs(cutoff), self.registry.list_stale(cutoff))
        with self.assertRaises(ExecutionValidationError):
            self.registry.stale_runs(-1)
        with self.assertRaises(ExecutionValidationError):
            self.registry.stale_runs(cutoff, include_terminal="yes")  # type: ignore[arg-type]

    def test_concurrent_cas_allows_exactly_one_winner(self) -> None:
        barrier = threading.Barrier(8)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                self.registry.transition("run-1", RunState.CANCELLED, 0, actor="racer")
            except VersionConflictError:
                result = "conflict"
            else:
                result = "won"
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("won"), 1)
        self.assertEqual(outcomes.count("conflict"), 7)
        self.assertEqual(self.registry.get_version("run-1"), 1)

    def test_concurrent_duplicate_create_allows_one(self) -> None:
        barrier = threading.Barrier(6)
        results: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                self.registry.create("race-run", "wf-1")
            except RunExistsError:
                value = "duplicate"
            else:
                value = "created"
            with lock:
                results.append(value)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count("created"), 1)
        self.assertEqual(results.count("duplicate"), 5)


if __name__ == "__main__":
    unittest.main()

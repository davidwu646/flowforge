from __future__ import annotations

import json
import threading
import unittest

from flowforge.runtime import (
    CompiledWorkflow,
    ExecutionResult,
    ExecutionStatus,
    NodeExecutionResult,
    NodeExecutor,
    NodeSnapshot,
    NodeStatus,
    RecoveryNodeState,
    RecoveryPlan,
    RecoveryValidationError,
    RunSnapshot,
    RunStatus,
    RuntimeEventType,
    SNAPSHOT_VERSION,
    SnapshotError,
    UnsupportedSnapshotVersionError,
    deserialize_snapshot,
    dump_snapshot,
    load_snapshot,
    plan_recovery,
    recover_execution,
    serialize_snapshot,
)


def make_snapshot(
    nodes: dict[str, NodeSnapshot] | None = None,
    *,
    status: RunStatus = RunStatus.RUNNING,
    node_order: tuple[str, ...] | None = None,
    attempt: int = 0,
    inputs: dict | None = None,
) -> RunSnapshot:
    nodes = nodes or {}
    return RunSnapshot(
        run_id="r",
        workflow_id="wf",
        nodes=nodes,
        node_order=tuple(node_order) if node_order is not None else tuple(nodes),
        status=status,
        inputs=inputs or {},
        attempt=attempt,
    )


def make_execution(
    node_results: dict[str, NodeExecutionResult],
    *,
    status: ExecutionStatus = ExecutionStatus.SUCCEEDED,
    attempt: int = 1,
) -> ExecutionResult:
    outputs = {node_id: result.output for node_id, result in node_results.items() if result.status is NodeStatus.SUCCEEDED}
    return ExecutionResult(
        workflow_id="wf",
        run_id="r",
        status=status,
        node_results=node_results,
        completed_order=tuple(outputs),
        started_at=10.0,
        finished_at=20.0,
        attempt=attempt,
        outputs=outputs,
    )


class NodeSnapshotTests(unittest.TestCase):
    def test_node_snapshot_defaults_and_status_coercion(self) -> None:
        snapshot = NodeSnapshot("a")
        self.assertEqual(snapshot.status, RecoveryNodeState.PENDING)
        self.assertEqual(snapshot.attempts, 0)
        self.assertFalse(snapshot.idempotent)
        self.assertEqual(dict(snapshot.metadata), {})
        self.assertEqual(NodeSnapshot("b", status="completed").status, RecoveryNodeState.COMPLETED)

    def test_node_snapshot_completed_and_rerunnable_properties(self) -> None:
        self.assertTrue(NodeSnapshot("a", status="completed").completed)
        self.assertFalse(NodeSnapshot("a", status="failed").completed)
        self.assertFalse(NodeSnapshot("a", status="running", idempotent=False).rerunnable)
        self.assertTrue(NodeSnapshot("a", status="running", idempotent=True).rerunnable)
        self.assertTrue(NodeSnapshot("a", status="failed").rerunnable)

    def test_node_snapshot_validates_fields(self) -> None:
        cases = (
            {"node_id": ""},
            {"node_id": "a", "status": "bogus"},
            {"node_id": "a", "attempts": -1},
            {"node_id": "a", "attempts": True},
            {"node_id": "a", "idempotent": 1},
            {"node_id": "a", "idempotency_key": 1},
            {"node_id": "a", "metadata": []},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(RecoveryValidationError):
                    NodeSnapshot(**kwargs)

    def test_node_snapshot_dict_roundtrip(self) -> None:
        snapshot = NodeSnapshot(
            "a",
            status="completed",
            output={"items": [1, 2]},
            attempts=2,
            error=None,
            idempotent=True,
            idempotency_key="key",
            started_at=1.0,
            finished_at=2.0,
            metadata={"nested": {"x": 1}},
        )
        restored = NodeSnapshot.from_dict(snapshot.to_dict())
        self.assertEqual(restored.node_id, "a")
        self.assertEqual(restored.status, RecoveryNodeState.COMPLETED)
        self.assertEqual(restored.output, {"items": [1, 2]})
        self.assertEqual(restored.attempts, 2)
        self.assertTrue(restored.idempotent)
        self.assertEqual(restored.idempotency_key, "key")
        self.assertEqual(dict(restored.metadata), {"nested": {"x": 1}})

    def test_node_snapshot_from_dict_supports_id_alias(self) -> None:
        restored = NodeSnapshot.from_dict({"id": "a", "status": "failed", "error": "boom"})
        self.assertEqual(restored.node_id, "a")
        self.assertEqual(restored.error, "boom")

    def test_node_snapshot_from_dict_rejects_non_mapping(self) -> None:
        with self.assertRaises(RecoveryValidationError):
            NodeSnapshot.from_dict([])


class RunSnapshotSerializationTests(unittest.TestCase):
    def test_run_snapshot_properties_and_node_lookup(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output=1), "b": NodeSnapshot("b")})
        self.assertEqual(snapshot.schema_version, SNAPSHOT_VERSION)
        self.assertEqual(snapshot.completed_nodes, ("a",))
        self.assertEqual(snapshot.completed_outputs, {"a": 1})
        self.assertEqual(snapshot.node("b").status, RecoveryNodeState.PENDING)
        with self.assertRaises(RecoveryValidationError):
            snapshot.node("missing")

    def test_run_snapshot_validates_core_fields(self) -> None:
        base = {"run_id": "r", "workflow_id": "wf", "nodes": {}, "node_order": ()}
        cases = (
            {"run_id": ""},
            {"workflow_id": ""},
            {"status": "bogus"},
            {"attempt": -1},
            {"attempt": True},
            {"nodes": []},
            {"node_order": ("missing",)},
            {"inputs": []},
            {"metadata": []},
        )
        for override in cases:
            values = dict(base)
            values.update(override)
            with self.subTest(override=override):
                with self.assertRaises(RecoveryValidationError):
                    RunSnapshot(**values)

    def test_run_snapshot_rejects_node_key_mismatch(self) -> None:
        with self.assertRaises(RecoveryValidationError):
            RunSnapshot("r", "wf", {"a": NodeSnapshot("b")}, ("a",))

    def test_run_snapshot_rejects_incomplete_or_duplicate_node_order(self) -> None:
        nodes = {"a": NodeSnapshot("a"), "b": NodeSnapshot("b")}
        for order in (("a",), ("a", "a"), ("a", "b", "c")):
            with self.subTest(order=order):
                with self.assertRaises(RecoveryValidationError):
                    RunSnapshot("r", "wf", nodes, order)

    def test_run_snapshot_dict_roundtrip(self) -> None:
        snapshot = make_snapshot(
            {
                "a": NodeSnapshot("a", status="completed", output={"items": [1, 2]}),
                "b": NodeSnapshot("b", status="failed", error="boom"),
            },
            attempt=2,
            inputs={"payload": {"nested": [3]}},
            status=RunStatus.FAILED,
        )
        restored = RunSnapshot.from_dict(snapshot.to_dict())
        self.assertEqual(restored, snapshot)
        self.assertEqual(restored.node_order, ("a", "b"))
        self.assertEqual(restored.inputs["payload"]["nested"], [3])

    def test_run_snapshot_json_roundtrip_compact_and_indented(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output=5)})
        for indent in (None, 0, 2):
            with self.subTest(indent=indent):
                payload = snapshot.to_json(indent=indent)
                restored = RunSnapshot.from_json(payload)
                self.assertEqual(restored, snapshot)
                self.assertIsInstance(payload, str)

    def test_run_snapshot_from_json_accepts_bytes_and_bytearray(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a")})
        payload = snapshot.to_json().encode()
        self.assertEqual(RunSnapshot.from_json(payload), snapshot)
        self.assertEqual(RunSnapshot.from_json(bytearray(payload)), snapshot)

    def test_run_snapshot_from_json_rejects_invalid_json(self) -> None:
        for payload in ("{not json", b"\xff", 123, None):
            with self.subTest(payload=payload):
                with self.assertRaises(SnapshotError):
                    RunSnapshot.from_json(payload)

    def test_unsupported_version_is_rejected_everywhere(self) -> None:
        with self.assertRaises(UnsupportedSnapshotVersionError):
            RunSnapshot("r", "wf", {}, (), version=SNAPSHOT_VERSION + 1)
        data = make_snapshot({"a": NodeSnapshot("a")}).to_dict()
        data["version"] = 99
        with self.assertRaises(UnsupportedSnapshotVersionError):
            RunSnapshot.from_dict(data)
        with self.assertRaises(UnsupportedSnapshotVersionError):
            RunSnapshot.from_json(json.dumps(data))
        with self.assertRaises(UnsupportedSnapshotVersionError):
            deserialize_snapshot(data)

    def test_boolean_or_float_version_is_not_treated_as_supported(self) -> None:
        for version in (True, 1.0):
            with self.subTest(version=version):
                with self.assertRaises(UnsupportedSnapshotVersionError):
                    RunSnapshot("r", "wf", {}, (), version=version)
                data = make_snapshot({"a": NodeSnapshot("a")}).to_dict()
                data["version"] = version
                with self.assertRaises(UnsupportedSnapshotVersionError):
                    RunSnapshot.from_dict(data)

    def test_missing_version_is_rejected_by_from_dict(self) -> None:
        data = make_snapshot({"a": NodeSnapshot("a")}).to_dict()
        data.pop("version")
        with self.assertRaises(UnsupportedSnapshotVersionError):
            RunSnapshot.from_dict(data)

    def test_from_dict_accepts_schema_version_alias(self) -> None:
        data = make_snapshot({"a": NodeSnapshot("a")}).to_dict()
        data["schema_version"] = data.pop("version")
        self.assertEqual(RunSnapshot.from_dict(data).schema_version, SNAPSHOT_VERSION)

    def test_from_dict_rejects_non_mapping_and_invalid_nodes(self) -> None:
        with self.assertRaises(RecoveryValidationError):
            RunSnapshot.from_dict([])
        with self.assertRaises(RecoveryValidationError):
            RunSnapshot.from_dict({"version": 1, "run_id": "r", "workflow_id": "wf", "nodes": []})

    def test_serialize_deserialize_and_aliases_roundtrip(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output=[1, 2])})
        payload = serialize_snapshot(snapshot, indent=2)
        self.assertEqual(deserialize_snapshot(payload), snapshot)
        self.assertEqual(deserialize_snapshot(payload.encode()), snapshot)
        self.assertEqual(deserialize_snapshot(bytearray(payload.encode())), snapshot)
        self.assertEqual(deserialize_snapshot(snapshot.to_dict()), snapshot)
        self.assertEqual(dump_snapshot(snapshot), serialize_snapshot(snapshot))
        self.assertEqual(load_snapshot(payload), snapshot)

    def test_serialize_and_deserialize_validate_argument_types(self) -> None:
        with self.assertRaises(SnapshotError):
            serialize_snapshot({"not": "snapshot"})
        with self.assertRaises(SnapshotError):
            deserialize_snapshot(123)

    def test_from_execution_maps_statuses_outputs_and_order(self) -> None:
        results = {
            "a": NodeExecutionResult("a", NodeStatus.SUCCEEDED, output={"x": 1}, attempt=2, started_at=10.0, finished_at=11.0),
            "b": NodeExecutionResult("b", NodeStatus.FAILED, error="boom", error_kind=None, attempt=2, started_at=11.0, finished_at=12.0),
        }
        execution = make_execution(results, status=ExecutionStatus.FAILED, attempt=2)
        workflow = CompiledWorkflow("wf", ["a", "b", "c"], [("a", "b")])
        snapshot = RunSnapshot.from_execution(
            execution,
            workflow=workflow,
            inputs={"seed": 1},
            idempotent_nodes={"a": True},
            created_at=9.0,
        )
        self.assertEqual(snapshot.run_id, "r")
        self.assertEqual(snapshot.workflow_id, "wf")
        self.assertEqual(snapshot.status, RunStatus.FAILED)
        self.assertEqual(snapshot.attempt, 2)
        self.assertEqual(snapshot.node_order, ("a", "b", "c"))
        self.assertEqual(snapshot.nodes["a"].status, RecoveryNodeState.COMPLETED)
        self.assertTrue(snapshot.nodes["a"].idempotent)
        self.assertEqual(snapshot.nodes["b"].status, RecoveryNodeState.FAILED)
        self.assertEqual(snapshot.nodes["c"].status, RecoveryNodeState.PENDING)
        self.assertEqual(snapshot.created_at, 9.0)
        self.assertEqual(snapshot.updated_at, 20.0)

    def test_from_execution_maps_partial_cancelled_and_idempotent_collection(self) -> None:
        results = {
            "a": NodeExecutionResult("a", NodeStatus.SUCCEEDED, output=1),
            "b": NodeExecutionResult("b", NodeStatus.CANCELLED),
        }
        partial = make_execution(results, status=ExecutionStatus.PARTIAL_FAILURE)
        snapshot = RunSnapshot.from_execution(partial, idempotent_nodes={"a"})
        self.assertEqual(snapshot.status, RunStatus.FAILED)
        self.assertTrue(snapshot.nodes["a"].idempotent)
        self.assertFalse(snapshot.nodes["b"].idempotent)
        cancelled = make_execution(results, status=ExecutionStatus.CANCELLED)
        self.assertEqual(RunSnapshot.from_execution(cancelled).status, RunStatus.CANCELLED)

    def test_from_execution_requires_execution_result(self) -> None:
        with self.assertRaises(RecoveryValidationError):
            RunSnapshot.from_execution(object())


class RecoveryPlanTests(unittest.TestCase):
    def test_completed_nodes_are_skipped_with_outputs(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output={"v": 1})})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ())
        self.assertEqual(plan.skipped_nodes, ("a",))
        self.assertEqual(plan.blocked_nodes, ())
        self.assertEqual(dict(plan.completed_outputs), {"a": {"v": 1}})
        self.assertEqual(plan.reasons["a"], "already_completed")
        self.assertTrue(plan.complete)

    def test_pending_nodes_are_scheduled(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="pending")})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ("a",))
        self.assertEqual(plan.reasons["a"], "pending")
        self.assertTrue(plan.has_work)
        self.assertEqual(plan.pending_nodes, ("a",))
        self.assertEqual(plan.rerun_nodes, ("a",))

    def test_running_non_idempotent_node_is_blocked(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running")})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.blocked_nodes, ("a",))
        self.assertEqual(plan.to_execute, ())
        self.assertEqual(plan.reasons["a"], "running_node_not_idempotent")
        self.assertFalse(plan.complete)

    def test_running_idempotent_node_is_rerun(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running", idempotent=True)})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ("a",))
        self.assertEqual(plan.reasons["a"], "rerun_running_idempotent")

    def test_external_idempotent_markers_override_snapshot(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running", idempotent=True)})
        plan = plan_recovery(snapshot, idempotent_nodes={"a": False})
        self.assertEqual(plan.blocked_nodes, ("a",))
        plan2 = plan_recovery(snapshot, idempotent_nodes={"a"})
        self.assertEqual(plan2.to_execute, ("a",))

    def test_metadata_idempotent_marker_is_honored(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running", metadata={"idempotent": True})})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ("a",))
        self.assertEqual(plan.reasons["a"], "rerun_running_idempotent")

    def test_collection_idempotent_markers_make_running_node_rerunnable(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running")})
        plan = plan_recovery(snapshot, idempotent_nodes={"a"})
        self.assertEqual(plan.to_execute, ("a",))

    def test_failed_node_retry_flag(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="failed", error="boom")})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ("a",))
        self.assertEqual(plan.reasons["a"], "retry_failed")
        blocked = plan_recovery(snapshot, retry_failed=False)
        self.assertEqual(blocked.blocked_nodes, ("a",))
        self.assertEqual(blocked.reasons["a"], "failed_retry_disabled")

    def test_skipped_node_retry_flag(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="skipped")})
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.to_execute, ("a",))
        self.assertEqual(plan.reasons["a"], "retry_skipped")
        blocked = plan_recovery(snapshot, retry_skipped=False)
        self.assertEqual(blocked.blocked_nodes, ("a",))
        self.assertEqual(blocked.reasons["a"], "skipped_retry_disabled")

    def test_cancelled_node_handling_depends_on_run_status(self) -> None:
        cancelled_run = make_snapshot(
            {"a": NodeSnapshot("a", status="cancelled")},
            status=RunStatus.CANCELLED,
        )
        plan = plan_recovery(cancelled_run)
        self.assertEqual(plan.blocked_nodes, ("a",))
        self.assertEqual(plan.reasons["a"], "run_cancelled")
        failed_run = make_snapshot(
            {"a": NodeSnapshot("a", status="cancelled")},
            status=RunStatus.FAILED,
        )
        plan2 = plan_recovery(failed_run)
        self.assertEqual(plan2.to_execute, ("a",))
        self.assertEqual(plan2.reasons["a"], "retry_cancelled_node")

    def test_plan_preserves_snapshot_order_and_completed_outputs(self) -> None:
        nodes = {
            "a": NodeSnapshot("a", status="completed", output=1),
            "b": NodeSnapshot("b", status="pending"),
            "c": NodeSnapshot("c", status="failed"),
        }
        snapshot = make_snapshot(nodes, node_order=("c", "a", "b"))
        plan = plan_recovery(snapshot)
        self.assertEqual(plan.skipped_nodes, ("a",))
        self.assertEqual(plan.to_execute, ("c", "b"))
        self.assertEqual(dict(plan.completed_outputs), {"a": 1})

    def test_plan_accepts_mapping_snapshot(self) -> None:
        data = make_snapshot({"a": NodeSnapshot("a", status="completed", output=1)}).to_dict()
        plan = plan_recovery(data)
        self.assertEqual(plan.skipped_nodes, ("a",))

    def test_plan_validates_snapshot_type(self) -> None:
        with self.assertRaises(RecoveryValidationError):
            plan_recovery(object())

    def test_plan_validates_workflow_identity_and_nodes(self) -> None:
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="pending")})
        with self.assertRaises(RecoveryValidationError):
            plan_recovery(snapshot, workflow=CompiledWorkflow("other", ["a"]))
        with self.assertRaises(RecoveryValidationError):
            plan_recovery(snapshot, workflow=CompiledWorkflow("wf", ["a", "b"]))
        with self.assertRaises(RecoveryValidationError):
            plan_recovery(
                make_snapshot({"a": NodeSnapshot("a"), "b": NodeSnapshot("b")}),
                workflow=CompiledWorkflow("wf", ["a"]),
            )

    def test_plan_with_workflow_uses_topological_order(self) -> None:
        snapshot = make_snapshot(
            {"b": NodeSnapshot("b"), "a": NodeSnapshot("a")},
            node_order=("b", "a"),
        )
        workflow = CompiledWorkflow("wf", ["a", "b"], [("a", "b")])
        plan = plan_recovery(snapshot, workflow=workflow)
        self.assertEqual(plan.to_execute, ("a", "b"))

    def test_recovery_plan_freezes_mappings(self) -> None:
        plan = RecoveryPlan("r", "wf", ("a",), (), (), {"x": {"y": [1]}}, {"a": "pending"})
        with self.assertRaises(TypeError):
            plan.reasons["a"] = "changed"
        self.assertEqual(plan.completed_outputs["x"]["y"], (1,))


class RecoverExecutionTests(unittest.TestCase):
    def test_recover_skips_completed_nodes_and_preserves_outputs(self) -> None:
        called: list[str] = []

        def handler(ctx):
            called.append(ctx.node_id)
            return ctx.upstream("a") + 1

        workflow = CompiledWorkflow("wf", ["a", "b"], [("a", "b")])
        executor = NodeExecutor({"a": handler, "b": handler})
        snapshot = make_snapshot(
            {"a": NodeSnapshot("a", status="completed", output=10), "b": NodeSnapshot("b")},
            attempt=2,
        )
        result = recover_execution(snapshot, workflow, executor)
        self.assertEqual(called, ["b"])
        self.assertEqual(result.attempt, 3)
        self.assertEqual(result.outputs["a"], 10)
        self.assertEqual(result.outputs["b"], 11)
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)

    def test_recover_runs_failed_and_pending_nodes(self) -> None:
        called: list[str] = []

        def handler(ctx):
            called.append(ctx.node_id)
            return ctx.node_id

        workflow = CompiledWorkflow("wf", ["a", "b"])
        executor = NodeExecutor({"a": handler, "b": handler})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="failed"), "b": NodeSnapshot("b")})
        result = recover_execution(snapshot, workflow, executor)
        self.assertEqual(called, ["a", "b"])
        self.assertEqual(result.outputs["a"], "a")
        self.assertEqual(result.outputs["b"], "b")

    def test_recover_blocks_non_idempotent_running_node_by_default(self) -> None:
        called = {"value": False}

        def handler(ctx):
            called["value"] = True
            return "x"

        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": handler})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running", idempotent=False)})
        with self.assertRaises(RecoveryValidationError):
            recover_execution(snapshot, workflow, executor)
        self.assertFalse(called["value"])

    def test_recover_fail_on_blocked_false_skips_blocked_branch(self) -> None:
        called: list[str] = []

        def handler(ctx):
            called.append(ctx.node_id)
            return ctx.node_id

        workflow = CompiledWorkflow("wf", ["a", "b", "c"], [("a", "b")])
        executor = NodeExecutor({"a": handler, "b": handler, "c": handler})
        snapshot = make_snapshot(
            {
                "a": NodeSnapshot("a", status="running", idempotent=False),
                "b": NodeSnapshot("b"),
                "c": NodeSnapshot("c"),
            }
        )
        result = recover_execution(snapshot, workflow, executor, fail_on_blocked=False)
        self.assertEqual(called, ["c"])
        self.assertEqual(result.node_results["a"].status, NodeStatus.SKIPPED)
        self.assertEqual(result.node_results["a"].skipped_reason, "blocked_recovery")
        self.assertEqual(result.node_results["b"].skipped_reason, "upstream_failed")
        self.assertEqual(result.outputs["c"], "c")

    def test_recover_reruns_running_idempotent_node(self) -> None:
        called: list[str] = []
        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": lambda ctx: called.append(ctx.node_id) or "rerun"})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running", idempotent=True)})
        result = recover_execution(snapshot, workflow, executor)
        self.assertEqual(called, ["a"])
        self.assertEqual(result.outputs["a"], "rerun")

    def test_recover_uses_external_idempotent_markers(self) -> None:
        called: list[str] = []
        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": lambda ctx: called.append(ctx.node_id) or "ok"})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="running")})
        recover_execution(snapshot, workflow, executor, idempotent_nodes={"a"})
        self.assertEqual(called, ["a"])

    def test_recover_passes_snapshot_inputs(self) -> None:
        captured = {}

        def handler(ctx):
            captured["inputs"] = ctx.inputs
            return ctx.get_input("seed")

        workflow = CompiledWorkflow("wf", [{"id": "a", "inputs": {"seed": "inputs.seed"}}])
        executor = NodeExecutor({"a": handler})
        snapshot = make_snapshot({"a": NodeSnapshot("a")}, inputs={"seed": 42})
        result = recover_execution(snapshot, workflow, executor)
        self.assertEqual(captured["inputs"]["seed"], 42)
        self.assertEqual(result.outputs["a"], 42)

    def test_recover_emits_events_only_for_executed_nodes(self) -> None:
        events: list = []
        workflow = CompiledWorkflow("wf", ["a", "b"], [("a", "b")])
        executor = NodeExecutor({"a": lambda ctx: 1, "b": lambda ctx: 2})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output=1), "b": NodeSnapshot("b")})
        recover_execution(snapshot, workflow, executor, event_callback=events)
        self.assertEqual(
            [(event.type, event.node_id) for event in events],
            [
                (RuntimeEventType.RUN_STARTED, None),
                (RuntimeEventType.NODE_STARTED, "b"),
                (RuntimeEventType.NODE_FINISHED, "b"),
                (RuntimeEventType.RUN_FINISHED, None),
            ],
        )

    def test_recover_honors_cancellation(self) -> None:
        cancelled = threading.Event()
        cancelled.set()
        called = {"value": False}
        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": lambda ctx: called.update(value=True) or "x"})
        snapshot = make_snapshot({"a": NodeSnapshot("a")})
        result = recover_execution(snapshot, workflow, executor, cancellation=cancelled)
        self.assertFalse(called["value"])
        self.assertEqual(result.status, ExecutionStatus.CANCELLED)

    def test_recover_mapping_snapshot_and_failed_node_succeeds(self) -> None:
        attempts = {"count": 0}

        def handler(ctx):
            attempts["count"] += 1
            return "recovered"

        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": handler})
        data = make_snapshot({"a": NodeSnapshot("a", status="failed")}).to_dict()
        result = recover_execution(data, workflow, executor)
        self.assertEqual(attempts["count"], 1)
        self.assertEqual(result.outputs["a"], "recovered")

    def test_recover_validates_executor_type(self) -> None:
        with self.assertRaises(TypeError):
            recover_execution(make_snapshot(), CompiledWorkflow("wf", ["a"]), object())

    def test_recover_validates_snapshot_and_workflow_compatibility(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1})
        workflow = CompiledWorkflow("wf", ["a"])
        with self.assertRaises(RecoveryValidationError):
            recover_execution(make_snapshot(), CompiledWorkflow("other", ["a"]), executor)
        with self.assertRaises(RecoveryValidationError):
            recover_execution(make_snapshot({"a": NodeSnapshot("a")}), CompiledWorkflow("different", ["a"]), executor)

    def test_recover_all_completed_returns_succeeded_without_handlers(self) -> None:
        called = {"value": False}
        workflow = CompiledWorkflow("wf", ["a"])
        executor = NodeExecutor({"a": lambda ctx: called.update(value=True) or "x"})
        snapshot = make_snapshot({"a": NodeSnapshot("a", status="completed", output=3)})
        result = recover_execution(snapshot, workflow, executor)
        self.assertFalse(called["value"])
        self.assertEqual(result.outputs["a"], 3)
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()

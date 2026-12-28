"""Standard-library tests for FlowForge execution checkpoints."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flowforge import (
    CHECKPOINT_FORMAT,
    CHECKPOINT_VERSION,
    Checkpoint,
    CheckpointedWorkflowRunner,
    CheckpointIntegrityError,
    CheckpointNotFoundError,
    CheckpointPhase,
    CheckpointStoreError,
    CheckpointValidationError,
    CheckpointWorkflowMismatchError,
    EdgeDefinition,
    FileCheckpointStore,
    HandlerRegistry,
    InMemoryCheckpointStore,
    NodeDefinition,
    NodeType,
    WorkflowDefinition,
    WorkflowRunner,
)

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


def make_workflow(
    *,
    workflow_id: str = "checkpoint-workflow",
    version: str = "1",
    node_ids: tuple[str, ...] = ("fetch", "double", "finish"),
) -> WorkflowDefinition:
    nodes = tuple(
        NodeDefinition(
            id=node_id,
            type=NodeType.TRIGGER if index == 0 else NodeType.ACTION,
            name=node_id.title(),
        )
        for index, node_id in enumerate(node_ids)
    )
    edges = tuple(
        EdgeDefinition(source=source, target=target)
        for source, target in zip(node_ids, node_ids[1:])
    )
    return WorkflowDefinition(
        id=workflow_id,
        name="Checkpoint Workflow",
        version=version,
        nodes=nodes,
        edges=edges,
    )


def make_registry() -> HandlerRegistry:
    def action(context: Any) -> dict[str, int]:
        if context.node.id == "double":
            return {"value": context.node_inputs["fetch"]["value"] * 2}
        return {"value": context.node_inputs["double"]["value"] + 1}

    return HandlerRegistry(
        {
            NodeType.TRIGGER: lambda context: {"value": context.inputs["value"]},
            NodeType.ACTION: action,
        }
    )


def make_checkpoint(
    *,
    sequence: int = 1,
    phase: CheckpointPhase = CheckpointPhase.NODE_COMPLETED,
    run_id: str = "run-1",
) -> Checkpoint:
    workflow = make_workflow()
    run = WorkflowRunner(make_registry()).run(
        workflow,
        {"value": 21},
        run_id=run_id,
    )
    return Checkpoint.from_workflow(
        workflow,
        run,
        phase=phase,
        sequence=sequence,
        created_at=T0,
    )


class CheckpointSerializationTests(unittest.TestCase):
    def test_payload_and_round_trip_preserve_checksum_and_run(self) -> None:
        checkpoint = make_checkpoint()
        payload = checkpoint.to_payload()
        envelope = checkpoint.to_dict()

        self.assertEqual(payload["format"], CHECKPOINT_FORMAT)
        self.assertEqual(payload["version"], CHECKPOINT_VERSION)
        self.assertNotIn("checksum", payload)
        self.assertEqual(envelope["checksum"], checkpoint.checksum)
        self.assertEqual(len(checkpoint.checksum), 64)

        restored = Checkpoint.from_dict(envelope)
        self.assertEqual(restored.to_dict(), envelope)
        self.assertEqual(restored.checksum, checkpoint.checksum)
        self.assertEqual(restored.run.to_dict(), checkpoint.run.to_dict())
        self.assertEqual(restored.completed_node_ids, ("fetch", "double", "finish"))

    def test_tampered_payload_or_checksum_is_rejected(self) -> None:
        envelope = make_checkpoint().to_dict()

        bad_checksum = json.loads(json.dumps(envelope))
        bad_checksum["checksum"] = "0" * 64
        with self.assertRaises(CheckpointIntegrityError) as caught_checksum:
            Checkpoint.from_dict(bad_checksum)
        self.assertEqual(caught_checksum.exception.details["reason"], "checksum_mismatch")

        bad_payload = json.loads(json.dumps(envelope))
        bad_payload["payload"]["run"]["status"] = "failed"
        with self.assertRaises(CheckpointIntegrityError) as caught_payload:
            Checkpoint.from_dict(bad_payload)
        self.assertEqual(caught_payload.exception.details["reason"], "checksum_mismatch")

    def test_invalid_construction_inputs_raise_validation_error(self) -> None:
        workflow = make_workflow()
        run = WorkflowRunner(make_registry()).run(workflow, {"value": 1}, run_id="run-1")

        cases: tuple[tuple[str, dict[str, Any]], ...] = (
            ("workflow", {"workflow": object()}),
            ("run", {"run": object()}),
            ("sequence", {"sequence": -1}),
            ("created_at", {"created_at": "2026-12-28T09:00:00+00:00"}),
            ("context_snapshot", {"context_snapshot": []}),
        )
        for field, overrides in cases:
            arguments: dict[str, Any] = {
                "workflow": workflow,
                "run": run,
                "phase": CheckpointPhase.STARTED,
                "sequence": 1,
                "created_at": T0,
            }
            arguments.update(overrides)
            with self.subTest(field=field):
                with self.assertRaises(CheckpointValidationError):
                    Checkpoint.from_workflow(**arguments)

    def test_completed_node_ids_uses_workflow_order(self) -> None:
        checkpoint = make_checkpoint()
        self.assertEqual(
            checkpoint.completed_node_ids,
            ("fetch", "double", "finish"),
        )


class InMemoryCheckpointStoreTests(unittest.TestCase):
    def test_save_load_delete_round_trip(self) -> None:
        store = InMemoryCheckpointStore()
        checkpoint = make_checkpoint()

        saved = store.save(checkpoint)
        self.assertEqual(saved.checksum, checkpoint.checksum)
        self.assertEqual(len(store), 1)
        loaded = store.load("run-1")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.to_dict(), checkpoint.to_dict())

        self.assertTrue(store.delete("run-1"))
        self.assertFalse(store.delete("run-1"))
        self.assertIsNone(store.load("run-1"))
        self.assertEqual(len(store), 0)

    def test_stale_sequence_and_same_sequence_conflict_are_rejected(self) -> None:
        store = InMemoryCheckpointStore()
        store.save(make_checkpoint(sequence=3))

        with self.assertRaises(CheckpointStoreError) as stale:
            store.save(make_checkpoint(sequence=2))
        self.assertEqual(stale.exception.operation, "save")
        self.assertEqual(stale.exception.error_type, "StaleCheckpointSequence")

        with self.assertRaises(CheckpointStoreError) as conflict:
            store.save(make_checkpoint(sequence=3, phase=CheckpointPhase.COMPLETED))
        self.assertEqual(conflict.exception.error_type, "CheckpointConflict")
        self.assertEqual(store.load("run-1").sequence, 3)  # type: ignore[union-attr]

    def test_save_is_idempotent_for_identical_checkpoint_and_rejects_bad_values(self) -> None:
        store = InMemoryCheckpointStore()
        checkpoint = make_checkpoint(sequence=4)
        self.assertEqual(store.save(checkpoint).checksum, checkpoint.checksum)
        self.assertEqual(store.save(checkpoint).checksum, checkpoint.checksum)
        self.assertEqual(len(store), 1)

        with self.assertRaises(CheckpointValidationError):
            store.save("not-a-checkpoint")  # type: ignore[arg-type]
        for invalid_run_id in ("../escape", "", "bad id"):
            with self.subTest(run_id=invalid_run_id):
                with self.assertRaises(CheckpointValidationError):
                    store.load(invalid_run_id)
                with self.assertRaises(CheckpointValidationError):
                    store.delete(invalid_run_id)


class FileCheckpointStoreTests(unittest.TestCase):
    def test_file_store_round_trip_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = FileCheckpointStore(directory)
            checkpoint = make_checkpoint(sequence=2)

            saved = store.save(checkpoint)
            self.assertEqual(saved.checksum, checkpoint.checksum)
            target = Path(directory) / "run-1.json"
            self.assertTrue(target.is_file())
            raw = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(raw["checksum"], checkpoint.checksum)
            self.assertEqual(raw["payload"]["run_id"], "run-1")

            loaded = store.load("run-1")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.to_dict(), checkpoint.to_dict())
            self.assertTrue(store.delete("run-1"))
            self.assertFalse(target.exists())
            self.assertFalse(store.delete("run-1"))

    def test_tampered_and_corrupt_files_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = FileCheckpointStore(directory)
            store.save(make_checkpoint(sequence=1))
            target = Path(directory) / "run-1.json"

            envelope = json.loads(target.read_text(encoding="utf-8"))
            envelope["payload"]["run"]["inputs"]["value"] = 999
            target.write_text(json.dumps(envelope), encoding="utf-8")
            with self.assertRaises(CheckpointIntegrityError) as tampered:
                store.load("run-1")
            self.assertEqual(tampered.exception.details["reason"], "checksum_mismatch")

            target.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(CheckpointIntegrityError) as corrupt:
                store.load("run-1")
            self.assertEqual(corrupt.exception.details["reason"], "corrupt_json")
            self.assertEqual(corrupt.exception.details["run_id"], "run-1")

    def test_atomic_write_preserves_existing_checkpoint_on_replace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = FileCheckpointStore(directory)
            first = make_checkpoint(sequence=1)
            second = make_checkpoint(sequence=2, phase=CheckpointPhase.COMPLETED)
            store.save(first)

            with patch(
                "flowforge.engine.checkpoint.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaises(CheckpointStoreError) as caught:
                    store.save(second)

            self.assertEqual(caught.exception.operation, "save")
            self.assertEqual(caught.exception.error_type, "OSError")
            self.assertEqual(
                sorted(path.name for path in Path(directory).iterdir()),
                ["run-1.json"],
            )
            loaded = store.load("run-1")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.sequence, 1)
            self.assertEqual(loaded.checksum, first.checksum)

    def test_file_store_paths_and_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = FileCheckpointStore(directory)
            self.assertEqual(store.root, Path(directory))
            self.assertIsNone(store.load("missing-run"))
            self.assertFalse(store.delete("missing-run"))

            for run_id in ("../escape", "/absolute", "bad id"):
                with self.subTest(run_id=run_id):
                    with self.assertRaises(CheckpointValidationError):
                        store.load(run_id)
                    with self.assertRaises(CheckpointValidationError):
                        store.delete(run_id)


class CheckpointedWorkflowRunnerTests(unittest.TestCase):
    def test_interrupted_run_resumes_to_same_result_as_uninterrupted(self) -> None:
        workflow = make_workflow()
        baseline = WorkflowRunner(make_registry()).run(
            workflow,
            {"value": 21},
            run_id="baseline-run",
        )

        calls: list[str] = []
        should_fail = {"enabled": True}

        def trigger(context: Any) -> dict[str, Any]:
            calls.append(context.node.id)
            return {"value": context.inputs["value"]}

        def action(context: Any) -> dict[str, Any]:
            calls.append(context.node.id)
            if context.node.id == "double" and should_fail["enabled"]:
                raise RuntimeError("simulated interruption")
            if context.node.id == "double":
                return {"value": context.node_inputs["fetch"]["value"] * 2}
            return {"value": context.node_inputs["double"]["value"] + 1}

        registry = HandlerRegistry(
            {NodeType.TRIGGER: trigger, NodeType.ACTION: action}
        )
        store = InMemoryCheckpointStore()
        checkpointed = CheckpointedWorkflowRunner(WorkflowRunner(registry), store)

        first = checkpointed.run(workflow, {"value": 21}, run_id="resume-run")
        self.assertEqual(first.status.value, "failed")
        self.assertEqual(calls, ["fetch", "double"])
        checkpoint = store.load("resume-run")
        self.assertIsNotNone(checkpoint)
        assert checkpoint is not None
        self.assertEqual(checkpoint.completed_node_ids, ("fetch",))

        should_fail["enabled"] = False
        resumed = checkpointed.resume(workflow, run_id="resume-run")
        self.assertEqual(resumed.status, baseline.status)
        self.assertEqual(resumed.outputs, baseline.outputs)
        self.assertEqual(
            {node_id: node_run.status for node_id, node_run in resumed.node_runs.items()},
            {node_id: node_run.status for node_id, node_run in baseline.node_runs.items()},
        )
        self.assertEqual(calls, ["fetch", "double", "double", "finish"])

        final_checkpoint = store.load("resume-run")
        self.assertIsNotNone(final_checkpoint)
        assert final_checkpoint is not None
        self.assertIs(final_checkpoint.phase, CheckpointPhase.COMPLETED)
        self.assertEqual(final_checkpoint.completed_node_ids, ("fetch", "double", "finish"))
        self.assertEqual(final_checkpoint.run.outputs, baseline.outputs)

    def test_file_store_resume_and_completed_resume_is_idempotent(self) -> None:
        workflow = make_workflow(node_ids=("fetch", "finish"))
        registry = HandlerRegistry(
            {
                NodeType.TRIGGER: lambda context: {"value": context.inputs["value"]},
                NodeType.ACTION: lambda context: {
                    "value": context.node_inputs["fetch"]["value"] + 1
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            store = FileCheckpointStore(directory)
            checkpointed = CheckpointedWorkflowRunner(WorkflowRunner(registry), store)
            first = checkpointed.run(workflow, {"value": 4}, run_id="file-run")
            self.assertEqual(first.status.value, "succeeded")
            self.assertEqual(first.outputs["finish"], {"value": 5})

            resumed = checkpointed.resume(workflow, run_id="file-run")
            self.assertEqual(resumed.to_dict()["status"], first.to_dict()["status"])
            self.assertEqual(resumed.outputs, first.outputs)
            self.assertIs(
                checkpointed.last_checkpoint.phase,  # type: ignore[union-attr]
                CheckpointPhase.COMPLETED,
            )

    def test_workflow_mismatch_and_missing_checkpoint_are_rejected(self) -> None:
        workflow = make_workflow()
        store = InMemoryCheckpointStore()
        checkpointed = CheckpointedWorkflowRunner(WorkflowRunner(make_registry()), store)
        checkpointed.run(workflow, {"value": 1}, run_id="mismatch-run")

        with self.assertRaises(CheckpointWorkflowMismatchError) as version_error:
            checkpointed.resume(make_workflow(version="2"), run_id="mismatch-run")
        self.assertEqual(version_error.exception.details["reason"], "workflow_version")
        self.assertEqual(version_error.exception.details["expected"], "2")

        with self.assertRaises(CheckpointWorkflowMismatchError) as layout_error:
            checkpointed.resume(
                make_workflow(node_ids=("fetch", "double")),
                run_id="mismatch-run",
            )
        self.assertEqual(layout_error.exception.details["reason"], "node_layout")

        with self.assertRaises(CheckpointWorkflowMismatchError) as id_error:
            checkpointed.resume(
                make_workflow(workflow_id="other-workflow"),
                run_id="mismatch-run",
            )
        self.assertEqual(id_error.exception.details["reason"], "workflow_id")

        with self.assertRaises(CheckpointNotFoundError):
            checkpointed.resume(workflow, run_id="missing-run")

    def test_runner_validation_and_error_paths(self) -> None:
        with self.assertRaises(CheckpointValidationError):
            CheckpointedWorkflowRunner(object())
        with self.assertRaises(CheckpointValidationError):
            CheckpointedWorkflowRunner(WorkflowRunner(make_registry()), store=object())  # type: ignore[arg-type]
        with self.assertRaises(CheckpointValidationError):
            CheckpointedWorkflowRunner(WorkflowRunner(make_registry()), clock=object())

        checkpointed = CheckpointedWorkflowRunner(WorkflowRunner(make_registry()))
        with self.assertRaises(CheckpointValidationError):
            checkpointed.run(object())  # type: ignore[arg-type]
        with self.assertRaises(CheckpointValidationError):
            checkpointed.resume(make_workflow())
        with self.assertRaises(CheckpointValidationError):
            checkpointed.resume(make_workflow(), run_id="bad id")

        class FailingStore(InMemoryCheckpointStore):
            def save(self, checkpoint: Checkpoint) -> Checkpoint:
                raise CheckpointStoreError("save", error_type="OSError")

        failing = CheckpointedWorkflowRunner(
            WorkflowRunner(make_registry()),
            FailingStore(),
        )
        with self.assertRaises(CheckpointStoreError) as store_error:
            failing.run(make_workflow(), {"value": 1}, run_id="failing-run")
        self.assertEqual(store_error.exception.operation, "save")
        self.assertEqual(store_error.exception.error_type, "OSError")
        self.assertIsNone(failing.last_checkpoint)

    def test_custom_runner_without_hook_records_completion_checkpoint(self) -> None:
        workflow = make_workflow(node_ids=("fetch", "finish"))
        registry = HandlerRegistry(
            {
                NodeType.TRIGGER: lambda context: {"value": context.inputs["value"]},
                NodeType.ACTION: lambda context: {"done": True},
            }
        )
        real_runner = WorkflowRunner(registry)

        class FakeRunner:
            def run(
                self,
                selected_workflow: WorkflowDefinition,
                inputs: dict[str, Any] | None = None,
                *,
                run_id: str | None = None,
            ) -> Any:
                return real_runner.run(selected_workflow, inputs, run_id=run_id)

        store = InMemoryCheckpointStore()
        checkpointed = CheckpointedWorkflowRunner(FakeRunner(), store)
        result = checkpointed.run(workflow, {"value": 3}, run_id="custom-run")
        self.assertEqual(result.status.value, "succeeded")
        snapshot = store.load("custom-run")
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertIs(snapshot.phase, CheckpointPhase.COMPLETED)
        self.assertEqual(snapshot.completed_node_ids, ("fetch", "finish"))
        self.assertEqual(snapshot.run.outputs, result.outputs)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import threading
import unittest

from flowforge.runtime import (
    CompiledWorkflow,
    DuplicateHandlerError,
    Edge,
    ErrorKind,
    ExecutionStatus,
    FailurePolicy,
    FatalError,
    HandlerRegistry,
    NodeCancelledError,
    NodeContext,
    NodeExecutor,
    NodeSpec,
    NodeStatus,
    NodeTimeoutError,
    RetryableError,
    RunCancelledError,
    RuntimeEventType,
    TransientError,
    WorkflowValidationError,
)


class FakeClock:
    def __init__(self, current: float = 100.0) -> None:
        self.current = float(current)

    def now(self) -> float:
        return self.current

    def advance(self, seconds: float) -> float:
        self.current += seconds
        return self.current


def workflow(nodes, edges=()) -> CompiledWorkflow:
    return CompiledWorkflow("wf", nodes, edges)


def always_raise(error: Exception):
    def handler(context: NodeContext):
        raise error

    return handler


class WorkflowCompilationTests(unittest.TestCase):
    def test_linear_topological_order(self) -> None:
        compiled = workflow(["a", "b", "c"], [("a", "b"), ("b", "c")])
        self.assertEqual(compiled.topological_order, ("a", "b", "c"))
        self.assertEqual(compiled.workflow_id, "wf")
        self.assertEqual(compiled.id, "wf")

    def test_diamond_topological_order_is_deterministic(self) -> None:
        compiled = workflow(["a", "b", "c", "d"], [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])
        self.assertEqual(compiled.topological_order, ("a", "b", "c", "d"))

    def test_multiple_roots_follow_definition_order(self) -> None:
        compiled = workflow(["root2", "root1", "leaf"], [("root2", "leaf"), ("root1", "leaf")])
        self.assertEqual(compiled.topological_order, ("root2", "root1", "leaf"))

    def test_cycle_is_rejected(self) -> None:
        with self.assertRaises(WorkflowValidationError):
            workflow(["a", "b"], [("a", "b"), ("b", "a")])

    def test_duplicate_node_ids_are_rejected(self) -> None:
        with self.assertRaises(WorkflowValidationError):
            workflow(["a", "a"])

    def test_empty_workflow_is_rejected(self) -> None:
        with self.assertRaises(WorkflowValidationError):
            workflow([])

    def test_edges_must_reference_known_distinct_nodes(self) -> None:
        cases = ([("missing", "a")], [("a", "missing")], [("a", "a")])
        for edges in cases:
            with self.subTest(edges=edges):
                with self.assertRaises(WorkflowValidationError):
                    workflow(["a"], edges)

    def test_duplicate_edges_are_deduplicated(self) -> None:
        compiled = workflow(["a", "b"], [("a", "b"), ("a", "b")])
        self.assertEqual(len(compiled.edges), 1)
        self.assertEqual(len(compiled.outgoing["a"]), 1)

    def test_edge_definition_aliases_and_serialization(self) -> None:
        edge = Edge.from_definition({"from": "a", "to": "b", "inputs": {"x": "value"}})
        self.assertEqual(edge.source, "a")
        self.assertEqual(edge.target, "b")
        self.assertEqual(dict(edge.mapping), {"x": "value"})
        self.assertEqual(Edge.from_definition(("a", "b")).mapping, None)
        self.assertEqual(dict(Edge.from_definition(("a", "b", {"x": None})).mapping), {"x": None})

    def test_edge_definition_rejects_unknown_or_invalid_fields(self) -> None:
        for value in ({"source": "a", "target": "b", "extra": 1}, {"source": "a", "target": "b", "mapping": {"": "x"}}, {"source": "a", "target": "b", "mapping": {"x": 1}}):
            with self.subTest(value=value):
                with self.assertRaises(WorkflowValidationError):
                    Edge.from_definition(value)

    def test_node_definition_aliases_and_metadata(self) -> None:
        node = NodeSpec.from_definition(
            {
                "id": "a",
                "handler_name": "echo",
                "inputs": {"x": "inputs.x"},
                "timeout_seconds": 3,
                "failure_policy": "continue_independent",
                "custom": True,
            }
        )
        self.assertEqual(node.node_id, "a")
        self.assertEqual(node.handler_name, "echo")
        self.assertEqual(node.timeout, 3.0)
        self.assertEqual(node.on_failure, FailurePolicy.CONTINUE_INDEPENDENT)
        self.assertEqual(dict(node.metadata), {"custom": True})
        self.assertEqual(NodeSpec.from_definition("plain").handler_name, "plain")

    def test_node_definition_validates_fields(self) -> None:
        cases = (
            {"node_id": ""},
            {"node_id": "a", "handler": ""},
            {"node_id": "a", "inputs": []},
            {"node_id": "a", "timeout": 0},
            {"node_id": "a", "timeout": float("inf")},
            {"node_id": "a", "timeout": float("nan")},
            {"node_id": "a", "on_failure": "unknown"},
            {"node_id": "a", "metadata": []},
        )
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(WorkflowValidationError):
                    NodeSpec.from_definition(value)

    def test_workflow_rejects_non_sequence_nodes_or_edges(self) -> None:
        with self.assertRaises(WorkflowValidationError):
            CompiledWorkflow("wf", {"a": {}}, ())
        with self.assertRaises(WorkflowValidationError):
            CompiledWorkflow("wf", ["a"], {"a": "b"})

    def test_downstream_and_to_dict(self) -> None:
        compiled = workflow(["a", "b", "c"], [("a", "b"), ("b", "c")])
        self.assertEqual(compiled.downstream("a"), {"b", "c"})
        self.assertEqual(compiled.downstream("c"), set())
        with self.assertRaises(WorkflowValidationError):
            compiled.downstream("missing")
        data = compiled.to_dict()
        self.assertEqual(data["workflow_id"], "wf")
        self.assertEqual(len(data["nodes"]), 3)
        self.assertEqual(data["edges"][0]["source"], "a")


class HandlerRegistryTests(unittest.TestCase):
    def test_registry_register_get_contains_and_names(self) -> None:
        handler = lambda ctx: 1
        registry = HandlerRegistry({"echo": handler})
        self.assertIs(registry.get("echo"), handler)
        self.assertIn("echo", registry)
        self.assertEqual(registry.names(), ("echo",))
        self.assertIs(registry.require("echo"), handler)

    def test_registry_validates_name_and_callable(self) -> None:
        registry = HandlerRegistry()
        with self.assertRaises(Exception):
            registry.register("", lambda: None)
        with self.assertRaises(Exception):
            registry.register("bad", object())

    def test_registry_rejects_duplicates_by_default(self) -> None:
        registry = HandlerRegistry()
        registry.register("echo", lambda: 1)
        with self.assertRaises(DuplicateHandlerError):
            registry.register("echo", lambda: 2)

    def test_registry_per_call_overwrite(self) -> None:
        registry = HandlerRegistry()
        first = registry.register("echo", lambda: 1)
        second = registry.register("echo", lambda: 2, overwrite=True)
        self.assertIsNot(first, second)
        self.assertIs(registry.get("echo"), second)

    def test_registry_constructor_overwrite(self) -> None:
        registry = HandlerRegistry({"echo": lambda: 1}, overwrite=True)
        replacement = registry.register("echo", lambda: 2)
        self.assertIs(registry.get("echo"), replacement)

    def test_registry_unregister_and_require_missing(self) -> None:
        registry = HandlerRegistry({"echo": lambda: 1})
        self.assertTrue(registry.unregister("echo"))
        self.assertFalse(registry.unregister("echo"))
        with self.assertRaises(WorkflowValidationError):
            registry.require("echo")

    def test_registry_copy_is_independent(self) -> None:
        registry = HandlerRegistry({"echo": lambda: 1})
        copied = registry.copy()
        copied.register("other", lambda: 2)
        self.assertNotIn("other", registry)
        self.assertIn("echo", copied)

    def test_registry_copy_preserves_overwrite_policy(self) -> None:
        registry = HandlerRegistry(overwrite=True)
        registry.register("echo", lambda: 1)
        copied = registry.copy()
        copied.register("echo", lambda: 2)
        self.assertIn("echo", copied)

    def test_node_executor_copies_supplied_registry(self) -> None:
        registry = HandlerRegistry({"echo": lambda: 1})
        executor = NodeExecutor(registry)
        executor.register("extra", lambda: 2)
        self.assertNotIn("extra", registry)
        self.assertIn("echo", executor.handlers)

    def test_node_executor_handlers_overwrite_flag(self) -> None:
        executor = NodeExecutor({"echo": lambda: 1}, handlers_overwrite=True)
        executor.register("echo", lambda: 2)
        self.assertIsNotNone(executor.handlers.get("echo"))

    def test_node_executor_rejects_unknown_failure_policy(self) -> None:
        with self.assertRaises(ValueError):
            NodeExecutor(failure_policy="nope")


class ExecutionAndContextTests(unittest.TestCase):
    def test_single_node_success_and_result_properties(self) -> None:
        compiled = workflow([NodeSpec("a", handler="echo", inputs={"x": "inputs.x"})])
        executor = NodeExecutor({"echo": lambda ctx: ctx.get_input("x") * 2}, clock=FakeClock())
        result = executor.execute(compiled, run_id="run-1", inputs={"x": 3})
        self.assertTrue(result.succeeded)
        self.assertTrue(result.ok)
        self.assertFalse(result.failed)
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)
        self.assertEqual(result.workflow_id, "wf")
        self.assertEqual(result.run_id, "run-1")
        self.assertEqual(result.outputs["a"], 6)
        self.assertEqual(result.completed_order, ("a",))
        self.assertEqual(result.output("a"), 6)
        self.assertEqual(result.output("missing", "default"), "default")
        self.assertEqual(result.node_results["a"].status, NodeStatus.SUCCEEDED)

    def test_zero_argument_handler_is_supported(self) -> None:
        compiled = workflow(["a"])
        executor = NodeExecutor({"a": lambda: "zero"})
        result = executor.execute(compiled)
        self.assertEqual(result.outputs["a"], "zero")

    def test_context_contains_identity_metadata_and_upstream(self) -> None:
        captured: dict[str, NodeContext] = {}
        compiled = workflow(
            [
                NodeSpec("a", handler="first"),
                NodeSpec("b", handler="second", metadata={"level": 2}),
            ],
            [Edge("a", "b", {"value": "value", "raw": None})],
        )

        def second(ctx: NodeContext):
            captured["ctx"] = ctx
            return ctx.get_input("value") + ctx.upstream("a")["other"]

        executor = NodeExecutor({"first": lambda ctx: {"value": 4, "other": 6}, "second": second}, clock=FakeClock())
        result = executor.execute(compiled, run_id="r", inputs={"seed": 1}, attempt=2)
        ctx = captured["ctx"]
        self.assertEqual(ctx.workflow_id, "wf")
        self.assertEqual(ctx.run_id, "r")
        self.assertEqual(ctx.node_id, "b")
        self.assertEqual(ctx.node, "b")
        self.assertEqual(ctx.attempt, 2)
        self.assertEqual(ctx.started_at, 100.0)
        self.assertEqual(dict(ctx.inputs), {"value": 4, "raw": {"value": 4, "other": 6}})
        self.assertEqual(dict(ctx.upstream_outputs), {"a": {"value": 4, "other": 6}})
        self.assertEqual(dict(ctx.outputs)["a"]["other"], 6)
        self.assertEqual(ctx.output("a")["value"], 4)
        self.assertEqual(ctx.metadata["level"], 2)
        self.assertIs(ctx.config, ctx.metadata)
        self.assertEqual(result.outputs["b"], 10)

    def test_context_freezes_mutable_inputs_and_metadata(self) -> None:
        captured: dict[str, NodeContext] = {}

        def handler(ctx: NodeContext):
            captured["ctx"] = ctx
            with self.assertRaises(TypeError):
                ctx.inputs["x"] = 2
            with self.assertRaises(TypeError):
                ctx.metadata["x"] = 2
            return ctx.inputs["items"]

        compiled = workflow([NodeSpec("a", handler="h", inputs={"items": "inputs.items"}, metadata={"items": [1, 2]})])
        result = NodeExecutor({"h": handler}).execute(compiled, inputs={"items": [3, 4]})
        self.assertIsInstance(captured["ctx"].inputs["items"], tuple)
        self.assertIsInstance(captured["ctx"].metadata["items"], tuple)
        self.assertEqual(result.outputs["a"], (3, 4))

    def test_node_inputs_reference_forms(self) -> None:
        captured: dict[str, NodeContext] = {}
        compiled = workflow(
            [
                NodeSpec("a", handler="source"),
                NodeSpec(
                    "b",
                    handler="sink",
                    inputs={
                        "from_input": "inputs.seed",
                        "from_dot": "a.value",
                        "from_node": "a",
                        "from_mapping": {"node": "a", "field": "value"},
                        "with_default": {"node": "a", "field": "missing", "default": 99},
                        "literal": 7,
                        "from_raw_input": "raw",
                        "missing": "nope",
                    },
                ),
            ],
            [("a", "b")],
        )

        def sink(ctx: NodeContext):
            captured["ctx"] = ctx
            return "ok"

        executor = NodeExecutor({"source": lambda ctx: {"value": 5}, "sink": sink})
        executor.execute(compiled, inputs={"seed": 1, "raw": 2})
        ctx = captured["ctx"]
        self.assertEqual(ctx.inputs["from_input"], 1)
        self.assertEqual(ctx.inputs["from_dot"], 5)
        self.assertEqual(dict(ctx.inputs["from_node"]), {"value": 5})
        self.assertEqual(ctx.inputs["from_mapping"], 5)
        self.assertEqual(ctx.inputs["with_default"], 99)
        self.assertEqual(ctx.inputs["literal"], 7)
        self.assertEqual(ctx.inputs["from_raw_input"], 2)
        self.assertIsNone(ctx.inputs["missing"])

    def test_indirect_upstream_is_available_in_outputs_not_upstream_outputs(self) -> None:
        captured: dict[str, NodeContext] = {}
        compiled = workflow(
            ["a", "b", "c"],
            [("a", "c"), ("b", "c")],
        )

        def sink(ctx: NodeContext):
            captured["ctx"] = ctx
            return ctx.output("a") + ctx.upstream("b")

        executor = NodeExecutor({"a": lambda ctx: 1, "b": lambda ctx: 2, "c": sink})
        result = executor.execute(compiled)
        self.assertEqual(dict(captured["ctx"].upstream_outputs), {"a": 1, "b": 2})
        self.assertEqual(captured["ctx"].output("b"), 2)
        self.assertEqual(result.outputs["c"], 3)

    def test_independent_prior_output_is_visible_but_not_upstream(self) -> None:
        captured: dict[str, NodeContext] = {}
        compiled = workflow(["a", "b", "c"], [("b", "c")])

        def sink(ctx: NodeContext):
            captured["ctx"] = ctx
            return ctx.output("a")

        executor = NodeExecutor({"a": lambda ctx: "alpha", "b": lambda ctx: "beta", "c": sink})
        executor.execute(compiled)
        self.assertEqual(captured["ctx"].output("a"), "alpha")
        self.assertEqual(dict(captured["ctx"].upstream_outputs), {"b": "beta"})

    def test_context_elapsed_and_remaining_use_clock(self) -> None:
        clock = FakeClock()
        captured: dict[str, tuple[float, float]] = {}

        def handler(ctx: NodeContext):
            clock.advance(2.0)
            captured["times"] = (ctx.elapsed(), ctx.remaining())
            return ctx.elapsed()

        compiled = workflow([NodeSpec("a", handler="h", timeout=5.0)])
        result = NodeExecutor({"h": handler}, clock=clock).execute(compiled)
        self.assertEqual(captured["times"], (2.0, 3.0))
        self.assertEqual(result.outputs["a"], 2.0)

    def test_edge_mapping_missing_field_fails_node(self) -> None:
        compiled = workflow(["a", "b"], [Edge("a", "b", {"x": "missing"})])
        executor = NodeExecutor({"a": lambda ctx: {"value": 1}, "b": lambda ctx: "never"})
        result = executor.execute(compiled)
        node = result.node_results["b"]
        self.assertEqual(node.status, NodeStatus.FAILED)
        self.assertEqual(node.error_kind, ErrorKind.FATAL)
        self.assertIn("missing output field", node.error)

    def test_edge_mapping_field_requires_mapping_source_output(self) -> None:
        compiled = workflow(["a", "b"], [Edge("a", "b", {"x": "field"})])
        executor = NodeExecutor({"a": lambda ctx: 5, "b": lambda ctx: "never"})
        result = executor.execute(compiled)
        self.assertEqual(result.node_results["b"].status, NodeStatus.FAILED)
        self.assertEqual(result.node_results["b"].error_kind, ErrorKind.FATAL)

    def test_handler_output_can_be_recorded_and_logged_as_events(self) -> None:
        events: list = []

        def handler(ctx: NodeContext):
            ctx.log("working", step=1)
            ctx.record_output({"partial": True})
            return "done"

        executor = NodeExecutor({"h": handler}, clock=FakeClock())
        result = executor.execute(workflow([NodeSpec("a", handler="h")]), event_callback=events)
        self.assertEqual(result.outputs["a"], "done")
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.NODE_STARTED,
                RuntimeEventType.NODE_STARTED,
                RuntimeEventType.NODE_FINISHED,
                RuntimeEventType.NODE_FINISHED,
                RuntimeEventType.RUN_FINISHED,
            ],
        )
        self.assertEqual(events[2].data["log"], "working")
        self.assertTrue(events[3].data["partial"])

    def test_node_timeout_is_caught_and_classified_retryable(self) -> None:
        clock = FakeClock()

        def slow(ctx: NodeContext):
            clock.advance(4.0)
            return "too late"

        compiled = workflow([NodeSpec("a", handler="slow", timeout=3.0)])
        result = NodeExecutor({"slow": slow}, clock=clock).execute(compiled)
        node = result.node_results["a"]
        self.assertEqual(node.status, NodeStatus.FAILED)
        self.assertEqual(node.error_kind, ErrorKind.RETRYABLE)
        self.assertIn("NodeTimeoutError", node.error)

    def test_pre_cancelled_run_marks_every_node_cancelled(self) -> None:
        cancelled = threading.Event()
        cancelled.set()
        called = {"value": False}

        def handler(ctx: NodeContext):
            called["value"] = True
            return "never"

        executor = NodeExecutor({"a": handler, "b": handler})
        result = executor.execute(workflow(["a", "b"]), cancellation=cancelled)
        self.assertTrue(result.cancelled)
        self.assertFalse(called["value"])
        self.assertEqual(result.node_results["a"].status, NodeStatus.CANCELLED)
        self.assertEqual(result.node_results["b"].error_kind, ErrorKind.CANCELLED)

    def test_handler_checkpoint_observes_cancellation(self) -> None:
        cancelled = threading.Event()

        def handler(ctx: NodeContext):
            cancelled.set()
            ctx.checkpoint()
            return "never"

        executor = NodeExecutor({"h": handler})
        result = executor.execute(workflow([NodeSpec("a", handler="h")]), cancellation=cancelled)
        self.assertEqual(result.status, ExecutionStatus.CANCELLED)
        self.assertEqual(result.node_results["a"].status, NodeStatus.CANCELLED)
        self.assertIn("NodeCancelledError", result.node_results["a"].error)

    def test_cancellation_callable_is_supported(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: "ok"})
        result = executor.execute(workflow(["a"]), cancellation=lambda: True)
        self.assertEqual(result.status, ExecutionStatus.CANCELLED)

    def test_completed_outputs_skip_handler_and_restore_result(self) -> None:
        called = {"a": False}

        def skipped(ctx: NodeContext):
            called["a"] = True
            return "wrong"

        compiled = workflow(["a", "b"], [("a", "b")])
        executor = NodeExecutor({"a": skipped, "b": lambda ctx: ctx.upstream("a") + 1})
        result = executor.execute(compiled, completed_nodes=("a",), completed_outputs={"a": 10})
        self.assertFalse(called["a"])
        self.assertEqual(result.outputs, {"a": 10, "b": 11})
        self.assertEqual(result.outputs["b"], 11)
        self.assertEqual(set(result.completed_order), {"a", "b"})

    def test_completed_node_without_output_raises(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1})
        with self.assertRaises(WorkflowValidationError):
            executor.execute(workflow(["a"]), completed_nodes=("a",), completed_outputs={})

    def test_unknown_completed_node_raises(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1})
        with self.assertRaises(WorkflowValidationError):
            executor.execute(workflow(["a"]), completed_nodes=("missing",), completed_outputs={"missing": 1})

    def test_skip_nodes_sequence_and_mapping(self) -> None:
        called: list[str] = []

        def handler(ctx: NodeContext):
            called.append(ctx.node_id)
            return ctx.node_id

        compiled = workflow(["a", "b", "c"])
        executor = NodeExecutor({"a": handler, "b": handler, "c": handler})
        result = executor.execute(compiled, skip_nodes={"a": "manual", "b": "blocked"})
        self.assertEqual(called, ["c"])
        self.assertEqual(result.node_results["a"].skipped_reason, "manual")
        self.assertEqual(result.node_results["b"].skipped_reason, "blocked")
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)
        result2 = executor.execute(compiled, skip_nodes=("a", "b"))
        self.assertEqual(result2.node_results["a"].skipped_reason, "skipped")

    def test_resume_from_restores_completed_and_skipped_nodes(self) -> None:
        called: list[str] = []

        def handler(ctx: NodeContext):
            called.append(ctx.node_id)
            return ctx.upstream("a") + 1

        compiled = workflow(["a", "b", "c"], [("a", "c")])
        executor = NodeExecutor({"a": handler, "b": handler, "c": handler})
        resume = {
            "workflow_id": "wf",
            "nodes": {
                "a": {"status": "succeeded", "output": 4},
                "b": {"status": "skipped", "skipped_reason": "manual"},
            },
        }
        result = executor.execute(compiled, resume_from=resume)
        self.assertEqual(called, ["c"])
        self.assertEqual(result.outputs["c"], 5)
        self.assertEqual(result.node_results["b"].status, NodeStatus.SKIPPED)

    def test_resume_from_validates_workflow_and_conflicts(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1})
        compiled = workflow(["a"])
        with self.assertRaises(WorkflowValidationError):
            executor.execute(compiled, resume_from={"workflow_id": "other", "nodes": {}})
        with self.assertRaises(ValueError):
            executor.execute(compiled, resume_from={"workflow_id": "wf", "nodes": {}}, completed_outputs={})

    def test_mapping_workflow_definition_is_compiled(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: "ok"})
        result = executor.execute({"workflow_id": "mapped", "nodes": [{"id": "a"}], "edges": []})
        self.assertEqual(result.workflow_id, "mapped")
        self.assertEqual(result.outputs["a"], "ok")

    def test_execute_validates_workflow_inputs_and_run_id(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1})
        compiled = workflow(["a"])
        with self.assertRaises(WorkflowValidationError):
            executor.execute(object())
        with self.assertRaises(TypeError):
            executor.execute(compiled, inputs=[])
        with self.assertRaises(ValueError):
            executor.execute(compiled, run_id="")

    def test_run_and_execute_ready_aliases(self) -> None:
        executor = NodeExecutor({"a": lambda ctx: 1, "b": lambda ctx: 2})
        compiled = workflow(["a", "b"])
        self.assertEqual(executor.run(compiled).outputs["a"], 1)
        result = executor.execute_ready(compiled, completed_outputs={"a": 9}, completed_nodes=("a",))
        self.assertEqual(result.outputs, {"a": 9, "b": 2})

    def test_missing_handler_raises_before_node_started(self) -> None:
        events: list = []
        executor = NodeExecutor()
        with self.assertRaises(WorkflowValidationError):
            executor.execute(workflow(["a"]), event_callback=events)
        self.assertEqual([event.type for event in events], [RuntimeEventType.RUN_STARTED])


class ErrorClassificationTests(unittest.TestCase):
    def test_retryable_errors_are_classified_retryable(self) -> None:
        for error in (RetryableError("r"), TransientError("t"), TimeoutError("t"), NodeTimeoutError("n")):
            with self.subTest(error=type(error).__name__):
                executor = NodeExecutor({"a": always_raise(error)})
                result = executor.execute(workflow(["a"]))
                self.assertEqual(result.node_results["a"].error_kind, ErrorKind.RETRYABLE)

    def test_fatal_errors_are_classified_fatal(self) -> None:
        for error in (FatalError("f"), ValueError("v"), RuntimeError("r")):
            with self.subTest(error=type(error).__name__):
                executor = NodeExecutor({"a": always_raise(error)})
                result = executor.execute(workflow(["a"]))
                self.assertEqual(result.node_results["a"].error_kind, ErrorKind.FATAL)

    def test_cancellation_errors_are_classified_cancelled(self) -> None:
        for error in (RunCancelledError("r"), NodeCancelledError("n")):
            with self.subTest(error=type(error).__name__):
                executor = NodeExecutor({"a": always_raise(error)})
                result = executor.execute(workflow(["a"]))
                self.assertEqual(result.status, ExecutionStatus.CANCELLED)
                self.assertEqual(result.node_results["a"].error_kind, ErrorKind.CANCELLED)

    def test_custom_mapping_classifier_overrides_builtin(self) -> None:
        class CustomError(Exception):
            pass

        executor = NodeExecutor({"a": always_raise(CustomError("x"))}, exception_classifier={CustomError: ErrorKind.RETRYABLE})
        result = executor.execute(workflow(["a"]))
        self.assertEqual(result.node_results["a"].error_kind, ErrorKind.RETRYABLE)

    def test_custom_callable_classifier_is_supported(self) -> None:
        executor = NodeExecutor(
            {"a": always_raise(ValueError("x"))},
            exception_classifier=lambda error: ErrorKind.RETRYABLE if isinstance(error, ValueError) else None,
        )
        result = executor.execute(workflow(["a"]))
        self.assertEqual(result.node_results["a"].error_kind, ErrorKind.RETRYABLE)

    def test_custom_classifier_returning_none_falls_back(self) -> None:
        executor = NodeExecutor({"a": always_raise(FatalError("x"))}, exception_classifier=lambda error: None)
        result = executor.execute(workflow(["a"]))
        self.assertEqual(result.node_results["a"].error_kind, ErrorKind.FATAL)

    def test_error_text_includes_type_and_message(self) -> None:
        executor = NodeExecutor({"a": always_raise(ValueError("bad value"))})
        result = executor.execute(workflow(["a"]))
        self.assertEqual(result.node_results["a"].error, "ValueError: bad value")


class FailurePolicyTests(unittest.TestCase):
    def test_fail_fast_skips_downstream_and_independent_nodes(self) -> None:
        compiled = workflow(["a", "b", "c"], [("a", "b")])
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: "b", "c": lambda ctx: "c"},
            failure_policy=FailurePolicy.FAIL_FAST,
        )
        result = executor.execute(compiled)
        self.assertEqual(result.status, ExecutionStatus.FAILED)
        self.assertEqual(result.failed_nodes, ("a",))
        self.assertEqual(result.skipped_nodes, ("b", "c"))
        self.assertEqual(result.node_results["b"].skipped_reason, "upstream_failed")
        self.assertEqual(result.node_results["c"].skipped_reason, "fail_fast")

    def test_continue_independent_runs_independent_branch(self) -> None:
        compiled = workflow(["a", "b", "c"], [("a", "b")])
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: "b", "c": lambda ctx: "c"},
            failure_policy=FailurePolicy.CONTINUE_INDEPENDENT,
        )
        result = executor.execute(compiled)
        self.assertEqual(result.status, ExecutionStatus.PARTIAL_FAILURE)
        self.assertTrue(result.partial_failure)
        self.assertEqual(result.node_results["b"].status, NodeStatus.SKIPPED)
        self.assertEqual(result.node_results["c"].status, NodeStatus.SUCCEEDED)
        self.assertEqual(result.outputs["c"], "c")

    def test_continue_independent_with_all_failed_returns_failed(self) -> None:
        compiled = workflow(["a", "b"])
        executor = NodeExecutor(
            {"a": always_raise(FatalError("a")), "b": always_raise(FatalError("b"))},
            failure_policy=FailurePolicy.CONTINUE_INDEPENDENT,
        )
        result = executor.execute(compiled)
        self.assertEqual(result.status, ExecutionStatus.FAILED)
        self.assertEqual(result.failed_nodes, ("a", "b"))

    def test_continue_independent_without_failures_succeeds(self) -> None:
        executor = NodeExecutor(
            {"a": lambda ctx: 1, "b": lambda ctx: 2},
            failure_policy=FailurePolicy.CONTINUE_INDEPENDENT,
        )
        result = executor.execute(workflow(["a", "b"]))
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)

    def test_node_level_fail_fast_triggers_fail_fast(self) -> None:
        compiled = workflow(
            [NodeSpec("a", handler="a", on_failure=FailurePolicy.FAIL_FAST), NodeSpec("b", handler="b")],
        )
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: "b"},
            failure_policy=FailurePolicy.CONTINUE_INDEPENDENT,
        )
        result = executor.execute(compiled)
        self.assertEqual(result.node_results["b"].status, NodeStatus.SKIPPED)
        self.assertEqual(result.node_results["b"].skipped_reason, "fail_fast")

    def test_node_level_continue_independent_does_not_override_global_fail_fast(self) -> None:
        compiled = workflow(
            [NodeSpec("a", handler="a", on_failure=FailurePolicy.CONTINUE_INDEPENDENT), NodeSpec("b", handler="b")],
        )
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: "b"},
            failure_policy=FailurePolicy.FAIL_FAST,
        )
        result = executor.execute(compiled)
        self.assertEqual(result.node_results["b"].status, NodeStatus.SKIPPED)


class EventSequenceTests(unittest.TestCase):
    def test_success_event_sequence(self) -> None:
        events: list = []
        executor = NodeExecutor({"a": lambda ctx: 1, "b": lambda ctx: 2}, clock=FakeClock())
        executor.execute(workflow(["a", "b"], [("a", "b")]), run_id="r", event_callback=events)
        self.assertEqual(
            [(event.type, event.node_id) for event in events],
            [
                (RuntimeEventType.RUN_STARTED, None),
                (RuntimeEventType.NODE_STARTED, "a"),
                (RuntimeEventType.NODE_FINISHED, "a"),
                (RuntimeEventType.NODE_STARTED, "b"),
                (RuntimeEventType.NODE_FINISHED, "b"),
                (RuntimeEventType.RUN_FINISHED, None),
            ],
        )

    def test_fail_fast_event_sequence(self) -> None:
        events: list = []
        compiled = workflow(["a", "b", "c"], [("a", "b")])
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: 1, "c": lambda ctx: 2},
            event_callback=events,
        )
        result = executor.execute(compiled, run_id="r")
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.NODE_STARTED,
                RuntimeEventType.NODE_FAILED,
                RuntimeEventType.NODE_SKIPPED,
                RuntimeEventType.NODE_SKIPPED,
                RuntimeEventType.RUN_FINISHED,
            ],
        )
        self.assertEqual(events[-1].data["failed_nodes"], ("a",))
        self.assertEqual(events[-1].data["skipped_nodes"], ("b", "c"))
        self.assertEqual(result.status, ExecutionStatus.FAILED)

    def test_continue_independent_event_sequence(self) -> None:
        events: list = []
        compiled = workflow(["a", "b", "c"], [("a", "b")])
        executor = NodeExecutor(
            {"a": always_raise(FatalError("boom")), "b": lambda ctx: 1, "c": lambda ctx: 2},
            failure_policy=FailurePolicy.CONTINUE_INDEPENDENT,
        )
        executor.execute(compiled, run_id="r", event_callback=events)
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.NODE_STARTED,
                RuntimeEventType.NODE_FAILED,
                RuntimeEventType.NODE_SKIPPED,
                RuntimeEventType.NODE_STARTED,
                RuntimeEventType.NODE_FINISHED,
                RuntimeEventType.RUN_FINISHED,
            ],
        )

    def test_pre_cancelled_event_sequence(self) -> None:
        events: list = []
        executor = NodeExecutor({"a": lambda ctx: 1, "b": lambda ctx: 2})
        executor.execute(workflow(["a", "b"]), run_id="r", cancellation=True, event_callback=events)
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.NODE_CANCELLED,
                RuntimeEventType.NODE_CANCELLED,
                RuntimeEventType.RUN_FINISHED,
            ],
        )

    def test_executor_and_execute_callbacks_both_receive_events(self) -> None:
        first: list = []
        second: list = []
        executor = NodeExecutor({"a": lambda ctx: 1}, event_callback=first)
        executor.execute(workflow(["a"]), run_id="r", event_callback=second)
        self.assertEqual(len(first), len(second))
        self.assertEqual([event.type for event in first], [event.type for event in second])
        self.assertEqual(first[0].data, second[0].data)

    def test_events_include_run_node_attempt_and_timestamp(self) -> None:
        clock = FakeClock()
        events: list = []
        executor = NodeExecutor({"a": lambda ctx: "ok"}, clock=clock)
        executor.execute(workflow(["a"]), run_id="run-9", attempt=3, event_callback=events)
        self.assertTrue(all(event.run_id == "run-9" for event in events))
        self.assertEqual(events[0].attempt, 3)
        self.assertEqual(events[1].node_id, "a")
        self.assertEqual(events[1].attempt, 3)
        self.assertTrue(all(event.timestamp == 100.0 for event in events))


if __name__ == "__main__":
    unittest.main()

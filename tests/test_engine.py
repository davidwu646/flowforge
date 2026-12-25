"""Standard-library tests for the FlowForge execution engine."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge import (
    DuplicateHandlerError,
    EdgeDefinition,
    EventType,
    ExecutionContext,
    ExecutionEvent,
    FailurePolicy,
    HandlerRegistry,
    InvalidNodeTypeError,
    InvalidRunIdError,
    NodeDefinition,
    NodeResult,
    NodeType,
    RetryPolicy,
    RunStatus,
    TemplateResolutionError,
    UnknownNodeHandlerError,
    ValidationError,
    WorkflowDefinition,
    WorkflowRunner,
    make_idempotency_key,
)


def make_node(
    node_id: str,
    node_type: NodeType = NodeType.ACTION,
    **config: object,
) -> NodeDefinition:
    return NodeDefinition(
        id=node_id,
        type=node_type,
        name=node_id.replace("-", " ").title(),
        config=config,
    )


def make_edge(source: str, target: str) -> EdgeDefinition:
    return EdgeDefinition(source=source, target=target)


def make_workflow(
    nodes: list[NodeDefinition],
    edges: list[EdgeDefinition] | None = None,
    *,
    workflow_id: str = "engine-workflow",
) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name="Engine Workflow",
        nodes=tuple(nodes),
        edges=tuple(edges or ()),
    )


def no_sleep(delays: list[float]) -> Any:
    def sleep(seconds: float) -> None:
        delays.append(seconds)

    return sleep


class FakeClock:
    """Manual clock with both wall-clock and monotonic values."""

    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._monotonic = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._monotonic += seconds


class HandlerRegistryTests(unittest.TestCase):
    def test_register_and_get_by_enum_and_string(self) -> None:
        registry = HandlerRegistry()
        handler = lambda context: context.node.id
        registry.register(NodeType.TRIGGER, handler)
        self.assertIs(registry.get(NodeType.TRIGGER), handler)
        self.assertIs(registry.get("trigger"), handler)
        self.assertIn("trigger", registry)
        self.assertEqual(registry.registered_types, (NodeType.TRIGGER,))

    def test_duplicate_registration_has_clear_error(self) -> None:
        registry = HandlerRegistry({NodeType.ACTION: lambda context: None})
        with self.assertRaises(DuplicateHandlerError) as caught:
            registry.register("action", lambda context: None)
        self.assertEqual(caught.exception.code, "DUPLICATE_NODE_HANDLER")
        self.assertEqual(caught.exception.node_type, NodeType.ACTION)
        self.assertEqual(caught.exception.details["node_type"], "action")

    def test_unknown_handler_and_invalid_node_type_errors(self) -> None:
        registry = HandlerRegistry()
        with self.assertRaises(UnknownNodeHandlerError) as unknown:
            registry.get("delay", node_id="wait")
        self.assertEqual(unknown.exception.code, "NODE_HANDLER_NOT_FOUND")
        self.assertEqual(unknown.exception.node_id, "wait")

        with self.assertRaises(InvalidNodeTypeError):
            registry.register("teleport", lambda context: None)
        with self.assertRaises(ValidationError):
            registry.register(NodeType.ACTION, "not-callable")  # type: ignore[arg-type]

    def test_runner_preflights_missing_handler_before_events(self) -> None:
        events: list[ExecutionEvent] = []
        workflow = make_workflow([make_node("start", NodeType.TRIGGER)])
        runner = WorkflowRunner(HandlerRegistry(), observers=[events.append])
        with self.assertRaises(UnknownNodeHandlerError):
            runner.run(workflow)
        self.assertEqual(events, [])


class ContextAndTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = make_workflow(
            [
                make_node("fetch", NodeType.TRIGGER),
                make_node("transform"),
            ],
            [make_edge("fetch", "transform")],
        )
        self.context = ExecutionContext(
            run_id="run-1",
            workflow=self.workflow,
            inputs={"tenant": "acme"},
            node=self.workflow.nodes[1],
            node_inputs={"fetch": {"items": [{"id": 7}]}},
            node_outputs={"fetch": {"items": [{"id": 7}], "count": 2}},
            idempotency_key="engine-workflow:run-1:transform",
        )

    def test_resolves_inputs_node_outputs_and_arrays_safely(self) -> None:
        self.assertEqual(self.context.resolve_template("{{inputs.tenant}}"), "acme")
        self.assertEqual(
            self.context.resolve_template("{{nodes.fetch.output.items.0.id}}"),
            7,
        )
        self.assertEqual(
            self.context.resolve_template("{{node_inputs.fetch.items.0.id}}"),
            7,
        )
        self.assertIs(self.context.get_node_output("fetch"), self.context.node_outputs["fetch"])

    def test_exact_template_preserves_type_and_embedded_template_is_text(self) -> None:
        self.assertEqual(
            self.context.resolve_template("{{nodes.fetch.output}}"),
            {"items": [{"id": 7}], "count": 2},
        )
        self.assertEqual(
            self.context.resolve_template("tenant={{inputs.tenant}} count={{nodes.fetch.output.count}}"),
            "tenant=acme count=2",
        )

    def test_resolves_nested_config_recursively(self) -> None:
        workflow = make_workflow(
            [
                make_node("start", NodeType.TRIGGER),
                make_node(
                    "report",
                    payload={"tenant": "{{inputs.tenant}}", "ids": ["{{nodes.start.output.id}}"]},
                ),
            ],
            [make_edge("start", "report")],
        )
        context = ExecutionContext(
            run_id="run-1",
            workflow=workflow,
            inputs={"tenant": "acme"},
            node=workflow.nodes[1],
            node_outputs={"start": {"id": 9}},
        )
        self.assertEqual(
            context.config,
            {"payload": {"tenant": "acme", "ids": (9,)}},
        )

    def test_missing_or_malformed_references_raise_structured_errors(self) -> None:
        cases = (
            "{{nodes.fetch.output.missing}}",
            "{{nodes.unknown.output.value}}",
            "{{__import__('os').system('echo unsafe')}}",
            "{{nodes.fetch.output.items.10.id}}",
            "prefix {{inputs.tenant",
        )
        for template in cases:
            with self.subTest(template=template):
                with self.assertRaises(TemplateResolutionError) as caught:
                    self.context.resolve_template(template)
                self.assertEqual(caught.exception.code, "TEMPLATE_RESOLUTION_ERROR")

    def test_context_inputs_are_read_only(self) -> None:
        with self.assertRaises(TypeError):
            self.context.inputs["tenant"] = "other"  # type: ignore[index]

    def test_get_node_output_rejects_unavailable_output(self) -> None:
        with self.assertRaises(TemplateResolutionError) as caught:
            self.context.get_node_output("transform")
        self.assertEqual(caught.exception.reason, "node_output_unavailable")

    def test_template_error_is_captured_in_node_run(self) -> None:
        def resolve_unknown(context: ExecutionContext) -> object:
            return context.resolve_template("{{nodes.missing.output.value}}")

        registry = HandlerRegistry({NodeType.ACTION: resolve_unknown})
        run = WorkflowRunner(registry).run(make_workflow([make_node("broken")]))
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.outputs, {})
        node_run = run.node_runs["broken"]
        self.assertIsNotNone(node_run.error)
        assert node_run.error is not None
        self.assertEqual(node_run.error.code, "TEMPLATE_RESOLUTION_ERROR")


class ExecutionFlowTests(unittest.TestCase):
    def test_linear_execution_merges_upstream_outputs_as_inputs(self) -> None:
        seen: list[dict[str, Any]] = []
        registry = HandlerRegistry()
        registry.register(NodeType.TRIGGER, lambda context: {"value": context.inputs["value"]})

        def double(context: ExecutionContext) -> dict[str, int]:
            seen.append(dict(context.node_inputs))
            previous = context.node_inputs["start"]["value"]
            return {"value": previous * 2}

        registry.register(NodeType.ACTION, double)
        workflow = make_workflow(
            [make_node("start", NodeType.TRIGGER), make_node("double")],
            [make_edge("start", "double")],
        )
        run = WorkflowRunner(registry).run(workflow, {"value": 21}, run_id="linear-1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(seen, [{"start": {"value": 21}}])
        self.assertEqual(run.outputs, {"start": {"value": 21}, "double": {"value": 42}})
        self.assertEqual(run.node_runs["double"].inputs, {"start": {"value": 21}})
        self.assertEqual(run.node_runs["double"].attempts, 1)

    def test_branch_merge_receives_all_successful_upstream_outputs(self) -> None:
        registry = HandlerRegistry()
        registry.register(NodeType.TRIGGER, lambda context: {"base": 1})
        registry.register(NodeType.ACTION, lambda context: context.node.id.upper())
        workflow = make_workflow(
            [
                make_node("start", NodeType.TRIGGER),
                make_node("left"),
                make_node("right"),
                make_node("join"),
            ],
            [
                make_edge("start", "left"),
                make_edge("start", "right"),
                make_edge("left", "join"),
                make_edge("right", "join"),
            ],
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(
            run.node_runs["join"].inputs,
            {"left": "LEFT", "right": "RIGHT"},
        )
        self.assertEqual(
            list(run.node_runs),
            ["start", "left", "right", "join"],
        )

    def test_handler_can_return_raw_output_or_node_result(self) -> None:
        registry = HandlerRegistry()
        registry.register(NodeType.TRIGGER, lambda context: 7)
        registry.register(
            NodeType.ACTION,
            lambda context: NodeResult.completed(context.node_inputs["start"] + 1),
        )
        workflow = make_workflow(
            [make_node("start", NodeType.TRIGGER), make_node("next")],
            [make_edge("start", "next")],
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.outputs, {"start": 7, "next": 8})

    def test_handler_skip_propagates_downstream_and_skips_run(self) -> None:
        registry = HandlerRegistry()
        registry.register(NodeType.TRIGGER, lambda context: NodeResult.skip("disabled"))
        registry.register(NodeType.ACTION, lambda context: "unreachable")
        workflow = make_workflow(
            [make_node("start", NodeType.TRIGGER), make_node("next")],
            [make_edge("start", "next")],
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["start"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["start"].skip_reason, "disabled")
        self.assertEqual(run.node_runs["start"].attempts, 1)
        self.assertEqual(run.node_runs["next"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["next"].skip_reason, "upstream_skipped")
        self.assertEqual(run.node_runs["next"].attempts, 0)

    def test_merge_runs_when_one_branch_skipped_and_one_succeeds(self) -> None:
        registry = HandlerRegistry()
        registry.register(NodeType.TRIGGER, lambda context: {"seed": 1})
        registry.register(
            NodeType.ACTION,
            lambda context: (
                NodeResult.skip("inactive") if context.node.id == "skip-branch" else context.node.id
            ),
        )
        workflow = make_workflow(
            [
                make_node("start", NodeType.TRIGGER),
                make_node("active-branch"),
                make_node("skip-branch"),
                make_node("join"),
            ],
            [
                make_edge("start", "active-branch"),
                make_edge("start", "skip-branch"),
                make_edge("active-branch", "join"),
                make_edge("skip-branch", "join"),
            ],
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(
            run.node_runs["join"].inputs,
            {"active-branch": "active-branch"},
        )

    def test_run_id_is_used_in_idempotency_keys(self) -> None:
        registry = HandlerRegistry({NodeType.ACTION: lambda context: context.idempotency_key})
        workflow = make_workflow([make_node("step")], workflow_id="orders")
        run = WorkflowRunner(registry).run(workflow, run_id="run-42")
        self.assertEqual(run.run_id, "run-42")
        self.assertEqual(
            run.node_runs["step"].idempotency_key,
            "orders:run-42:step",
        )
        self.assertEqual(run.outputs["step"], "orders:run-42:step")
        self.assertEqual(
            make_idempotency_key("orders", "run-42", "step"),
            "orders:run-42:step",
        )

    def test_generated_run_id_and_invalid_supplied_run_id(self) -> None:
        registry = HandlerRegistry({NodeType.ACTION: lambda context: context.run_id})
        workflow = make_workflow([make_node("step")])
        first = WorkflowRunner(registry).run(workflow)
        second = WorkflowRunner(registry).run(workflow)
        self.assertTrue(first.run_id)
        self.assertTrue(second.run_id)
        self.assertNotEqual(first.run_id, second.run_id)

        for bad_run_id in ("", "contains space", "../escape", "x" * 129):
            with self.subTest(run_id=bad_run_id):
                with self.assertRaises(InvalidRunIdError):
                    WorkflowRunner(registry).run(workflow, run_id=bad_run_id)


class RetryAndFailurePolicyTests(unittest.TestCase):
    def test_retry_succeeds_after_transient_failures_with_backoff(self) -> None:
        attempts = 0
        delays: list[float] = []

        def flaky(context: ExecutionContext) -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError(f"boom-{attempts}")
            return "ok"

        policy = RetryPolicy(
            max_attempts=3,
            initial_delay=1.0,
            multiplier=2.0,
            max_delay=5.0,
            sleep_fn=no_sleep(delays),
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: flaky}),
            retry_policy=policy,
        ).run(make_workflow([make_node("step")]))
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.node_runs["step"].attempts, 3)
        self.assertEqual(run.node_runs["step"].output, "ok")
        self.assertEqual(delays, [1.0, 2.0])

    def test_retry_exhaustion_records_attempts_error_and_capped_delays(self) -> None:
        delays: list[float] = []
        calls = 0

        def always_fails(context: ExecutionContext) -> None:
            nonlocal calls
            calls += 1
            raise ValueError("bad input")

        policy = RetryPolicy(
            max_attempts=4,
            initial_delay=1.0,
            multiplier=3.0,
            max_delay=2.0,
            sleep_fn=no_sleep(delays),
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: always_fails}),
            retry_policy=policy,
        ).run(make_workflow([make_node("step")]))
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(calls, 4)
        self.assertEqual(delays, [1.0, 2.0, 2.0])
        node_run = run.node_runs["step"]
        self.assertEqual(node_run.status, RunStatus.FAILED)
        self.assertEqual(node_run.attempts, 4)
        self.assertIsNotNone(node_run.error)
        assert node_run.error is not None
        self.assertEqual(node_run.error.code, "NODE_EXECUTION_ERROR")
        self.assertEqual(node_run.error.error_type, "ValueError")
        self.assertEqual(node_run.error.attempt, 4)

    def test_retry_backoff_jitter_and_validation(self) -> None:
        policy = RetryPolicy(
            initial_delay=2.0,
            multiplier=2.0,
            max_delay=10.0,
            jitter=0.5,
            random_fn=lambda: 0.5,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(policy.delay_for(1), 2.5)
        self.assertEqual(policy.delay_for(2), 5.0)
        self.assertEqual(policy.delay_for(5), 10.0)

        invalid_policies = (
            {"max_attempts": 0},
            {"initial_delay": -1.0},
            {"multiplier": 0.5},
            {"jitter": 1.5},
            {"max_delay": float("inf")},
        )
        for arguments in invalid_policies:
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValidationError):
                    RetryPolicy(**arguments)  # type: ignore[arg-type]

    def test_fail_fast_skips_remaining_nodes_after_failure(self) -> None:
        executed: list[str] = []

        def handler(context: ExecutionContext) -> object:
            executed.append(context.node.id if context.node is not None else "")
            if context.node is not None and context.node.id == "bad":
                raise RuntimeError("stop")
            return "ok"

        workflow = make_workflow(
            [make_node("start"), make_node("bad"), make_node("tail")],
            [make_edge("start", "bad"), make_edge("bad", "tail")],
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            failure_policy=FailurePolicy.FAIL_FAST,
        ).run(workflow)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(executed, ["start", "bad"])
        self.assertEqual(run.node_runs["tail"].status, RunStatus.PENDING)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.node_id, "bad")

    def test_continue_on_error_runs_independent_branch_and_skips_dependents(self) -> None:
        executed: list[str] = []

        def handler(context: ExecutionContext) -> object:
            assert context.node is not None
            executed.append(context.node.id)
            if context.node.id == "bad":
                raise RuntimeError("branch failure")
            return context.node.id

        workflow = make_workflow(
            [
                make_node("start"),
                make_node("bad"),
                make_node("good"),
                make_node("after-bad"),
            ],
            [
                make_edge("start", "bad"),
                make_edge("start", "good"),
                make_edge("bad", "after-bad"),
            ],
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            failure_policy="continue-on-error",
        ).run(workflow)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("good", executed)
        self.assertNotIn("after-bad", executed)
        self.assertEqual(run.node_runs["good"].status, RunStatus.SUCCEEDED)
        self.assertEqual(run.node_runs["after-bad"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["after-bad"].skip_reason, "upstream_failed")


class ObservabilityAndTimeoutTests(unittest.TestCase):
    def test_events_follow_run_and_node_lifecycle_order(self) -> None:
        events: list[ExecutionEvent] = []
        registry = HandlerRegistry({NodeType.ACTION: lambda context: "ok"})
        workflow = make_workflow(
            [make_node("start"), make_node("finish")],
            [make_edge("start", "finish")],
        )
        run = WorkflowRunner(registry, observers=[events.append]).run(workflow, run_id="evt-1")
        self.assertEqual(
            [(event.event_type, event.node_id) for event in events],
            [
                (EventType.RUN_STARTED, None),
                (EventType.NODE_STARTED, "start"),
                (EventType.NODE_SUCCEEDED, "start"),
                (EventType.NODE_STARTED, "finish"),
                (EventType.NODE_SUCCEEDED, "finish"),
                (EventType.RUN_SUCCEEDED, None),
            ],
        )
        self.assertTrue(all(event.run_id == "evt-1" for event in events))
        self.assertEqual(events[1].data["idempotency_key"], "engine-workflow:evt-1:start")
        self.assertEqual(json.loads(json.dumps(events[0].to_dict()))["event_type"], "run.started")

    def test_failure_and_skip_events_are_emitted(self) -> None:
        events: list[ExecutionEvent] = []

        def handler(context: ExecutionContext) -> object:
            if context.node is not None and context.node.id == "skip":
                return NodeResult.skip("no-op")
            raise RuntimeError("failed")

        workflow = make_workflow(
            [make_node("skip"), make_node("fail")],
            [],
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            failure_policy="continue-on-error",
            observers=[events.append],
        ).run(workflow)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn(
            (EventType.NODE_SKIPPED, "skip"),
            [(event.event_type, event.node_id) for event in events],
        )
        self.assertIn(
            (EventType.NODE_FAILED, "fail"),
            [(event.event_type, event.node_id) for event in events],
        )
        self.assertEqual(events[-1].event_type, EventType.RUN_FAILED)

    def test_observer_failure_is_logged_and_does_not_abort_execution(self) -> None:
        def broken_observer(event: ExecutionEvent) -> None:
            raise RuntimeError("observer broken")

        with self.assertLogs("flowforge.engine.runner", level="ERROR"):
            run = WorkflowRunner(
                HandlerRegistry({NodeType.ACTION: lambda context: "ok"}),
                observers=[broken_observer],
            ).run(make_workflow([make_node("step")]))
        self.assertEqual(run.status, RunStatus.SUCCEEDED)

    def test_timeout_uses_injected_clock_and_records_duration(self) -> None:
        clock = FakeClock()
        executed: list[str] = []

        def handler(context: ExecutionContext) -> str:
            assert context.node is not None
            executed.append(context.node.id)
            clock.advance(6.0)
            return context.node.id

        workflow = make_workflow(
            [make_node("slow"), make_node("after")],
            [make_edge("slow", "after")],
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            clock=clock,
            timeout=5.0,
        ).run(workflow, run_id="timeout-1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(executed, ["slow"])
        self.assertEqual(run.node_runs["slow"].status, RunStatus.FAILED)
        self.assertEqual(run.node_runs["slow"].duration, 6.0)
        self.assertEqual(run.node_runs["after"].status, RunStatus.PENDING)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "RUN_DEADLINE_EXCEEDED")
        self.assertEqual(run.duration, 6.0)

    def test_retry_does_not_sleep_past_deadline(self) -> None:
        clock = FakeClock()
        delays: list[float] = []
        calls = 0

        def handler(context: ExecutionContext) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("nah")

        def sleep(seconds: float) -> None:
            delays.append(seconds)
            clock.advance(seconds)

        policy = RetryPolicy(
            max_attempts=5,
            initial_delay=2.0,
            multiplier=2.0,
            max_delay=10.0,
            sleep_fn=sleep,
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            retry_policy=policy,
            clock=clock,
            timeout=2.5,
        ).run(make_workflow([make_node("step")]))
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(calls, 2)
        self.assertEqual(delays, [2.0, 0.5])
        self.assertEqual(run.node_runs["step"].attempts, 2)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "RUN_DEADLINE_EXCEEDED")

    def test_run_record_and_nodes_serialize_to_json(self) -> None:
        def handler(context: ExecutionContext) -> dict[str, Any]:
            assert context.node is not None
            if context.node.id == "broken":
                raise ValueError("nope")
            return {"node": context.node.id, "tenant": context.inputs["tenant"]}

        workflow = make_workflow(
            [make_node("ok"), make_node("broken")],
            [],
        )
        run = WorkflowRunner(
            HandlerRegistry({NodeType.ACTION: handler}),
            failure_policy="continue-on-error",
        ).run(workflow, {"tenant": "acme"}, run_id="record-1")
        payload = run.to_dict()
        decoded = json.loads(json.dumps(payload, sort_keys=True))
        self.assertEqual(decoded["run_id"], "record-1")
        self.assertEqual(decoded["status"], "failed")
        self.assertEqual(decoded["inputs"], {"tenant": "acme"})
        self.assertEqual(decoded["node_runs"]["ok"]["output"]["tenant"], "acme")
        self.assertEqual(decoded["error"]["code"], "NODE_EXECUTION_ERROR")
        self.assertEqual(decoded["node_runs"]["broken"]["attempts"], 1)
        self.assertEqual(decoded["node_runs"]["broken"]["error"]["message"], "nope")


if __name__ == "__main__":
    unittest.main()

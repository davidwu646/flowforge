"""Standard-library tests for FlowForge sub-workflow nodes."""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from flowforge import (
    DEFAULT_MAX_SUBWORKFLOW_DEPTH,
    MAX_SUBWORKFLOW_DEPTH,
    EdgeDefinition,
    ExecutionContext,
    HandlerRegistry,
    InMemoryWorkflowResolver,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    RunStatus,
    SubWorkflowNode,
    WorkflowDefinition,
    WorkflowRunner,
    find_node_spec,
    register_builtin_nodes,
    sub_workflow,
)


def make_context(
    config: Mapping[str, Any],
    *,
    workflow_id: str = "parent-flow",
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
    node_outputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="call", type="action", config=dict(config))
    workflow = WorkflowDefinition(id=workflow_id, nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        node_outputs=node_outputs or {},
        idempotency_key=f"{workflow_id}:run-1:call",
    )


def call_workflow(workflow_id: str, target_id: str) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        nodes=(
            NodeDefinition(
                id="call",
                type="action",
                config={"kind": "sub_workflow", "workflow_id": target_id},
            ),
        ),
    )


def echo_workflow(workflow_id: str) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        nodes=(
            NodeDefinition(id="child-start", type="trigger", config={"kind": "manual"}),
        ),
    )


class SubWorkflowResolverAndCatalogTests(unittest.TestCase):
    def test_in_memory_resolver_register_get_and_duplicate(self) -> None:
        workflow = echo_workflow("child")
        resolver = InMemoryWorkflowResolver()
        self.assertIsNone(resolver.get("child"))
        self.assertIs(resolver.register(workflow), workflow)
        self.assertIs(resolver.get("child"), workflow)
        with self.assertRaises(NodeConfigError) as caught:
            resolver.register(workflow)
        self.assertEqual(caught.exception.details["reason"], "duplicate_workflow")
        with self.assertRaises(NodeConfigError):
            resolver.register("not-a-workflow")  # type: ignore[arg-type]

    def test_catalog_and_registration_metadata(self) -> None:
        spec = find_node_spec("action", "sub_workflow")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.to_dict()["key"], "action.sub_workflow")
        self.assertEqual(spec.config_schema["required"], ["workflow_id"])
        props = spec.config_schema["properties"]
        self.assertEqual(props["workflow_id"]["type"], "string")
        self.assertEqual(props["input"]["type"], "object")
        self.assertEqual(props["output_field"]["type"], "string")
        self.assertEqual(DEFAULT_MAX_SUBWORKFLOW_DEPTH, 5)
        self.assertEqual(MAX_SUBWORKFLOW_DEPTH, 20)

        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=InMemoryWorkflowResolver(),
            max_subworkflow_depth=MAX_SUBWORKFLOW_DEPTH,
        )
        self.assertIn("sub_workflow", registry.registered_kinds[NodeType.ACTION])
        with self.assertRaises(NodeConfigError):
            register_builtin_nodes(
                HandlerRegistry(),
                max_subworkflow_depth=MAX_SUBWORKFLOW_DEPTH + 1,
            )
        with self.assertRaises(NodeConfigError):
            register_builtin_nodes(
                HandlerRegistry(),
                subworkflow_resolver=object(),
            )


class SubWorkflowExecutionTests(unittest.TestCase):
    def test_nested_execution_with_input_mapping_and_workflow_id_template(self) -> None:
        child = WorkflowDefinition(
            id="child-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="double",
                    type="action",
                    config={
                        "kind": "set_fields",
                        "fields": {
                            "value": {"path": "start.amount"},
                            "label": {
                                "template": "{{inputs.prefix}}-"
                                "{{node_inputs.start.amount}}"
                            },
                        },
                    },
                ),
            ),
            edges=(EdgeDefinition(source="start", target="double"),),
        )
        parent = WorkflowDefinition(
            id="parent-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="call",
                    type="action",
                    config={
                        "kind": "sub_workflow",
                        "workflow_id": "{{inputs.target}}",
                        "input": {
                            "amount": {"path": "start.order.amount"},
                            "prefix": {"const": "ORD"},
                            "note": {"template": "{{inputs.note}}"},
                        },
                    },
                ),
            ),
            edges=(EdgeDefinition(source="start", target="call"),),
        )
        resolver = InMemoryWorkflowResolver()
        resolver.register(child)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(
            parent,
            {"target": "child-flow", "note": "hi", "order": {"amount": 21}},
        )
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        output = run.outputs["call"]
        self.assertIsInstance(output["child_run_id"], str)
        self.assertTrue(output["child_run_id"])
        self.assertEqual(output["workflow_id"], "child-flow")
        self.assertEqual(output["status"], "succeeded")
        self.assertEqual(
            output["output"],
            {"value": 21, "label": "ORD-21"},
        )

    def test_default_input_passes_parent_node_inputs_whole(self) -> None:
        resolver = InMemoryWorkflowResolver()
        resolver.register(echo_workflow("echo-child"))
        parent = WorkflowDefinition(
            id="parent-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="call",
                    type="action",
                    config={
                        "kind": "sub_workflow",
                        "workflow_id": "echo-child",
                    },
                ),
            ),
            edges=(EdgeDefinition(source="start", target="call"),),
        )
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(parent, {"order": {"id": 7}})
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(
            run.outputs["call"]["output"],
            {"start": {"order": {"id": 7}}},
        )

    def test_output_field_wraps_child_output(self) -> None:
        resolver = InMemoryWorkflowResolver()
        resolver.register(echo_workflow("echo-child"))
        parent = WorkflowDefinition(
            id="parent-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="call",
                    type="action",
                    config={
                        "kind": "sub_workflow",
                        "workflow_id": "echo-child",
                        "output_field": "result",
                    },
                ),
            ),
            edges=(EdgeDefinition(source="start", target="call"),),
        )
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(parent, {"order": {"id": 7}})
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        output = run.outputs["call"]
        self.assertEqual(output["workflow_id"], "echo-child")
        self.assertEqual(output["status"], "succeeded")
        self.assertEqual(output["result"], {"start": {"order": {"id": 7}}})
        self.assertNotIn("output", output)

    def test_missing_resolver_raises_node_config_error(self) -> None:
        context = make_context(
            {"kind": "sub_workflow", "workflow_id": "child"},
        )
        with self.assertRaises(NodeConfigError) as caught:
            sub_workflow(context)
        self.assertEqual(
            caught.exception.details["field"],
            "subworkflow_resolver",
        )
        self.assertEqual(
            caught.exception.details["reason"],
            "missing_subworkflow_resolver",
        )
        registry = register_builtin_nodes(HandlerRegistry())
        node = NodeDefinition(
            id="call",
            type="action",
            config={"kind": "sub_workflow", "workflow_id": "child"},
        )
        with self.assertRaises(NodeConfigError):
            registry.get_for_node(node)(context)

    def test_missing_child_workflow_raises_node_config_error(self) -> None:
        resolver = InMemoryWorkflowResolver()
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        with self.assertRaises(NodeConfigError) as caught:
            SubWorkflowNode(resolver, registry=registry)(
                make_context(
                    {"kind": "sub_workflow", "workflow_id": "missing"},
                )
            )
        self.assertEqual(caught.exception.details["reason"], "workflow_not_found")
        self.assertEqual(caught.exception.details["workflow_id"], "missing")

    def test_invalid_config_is_rejected(self) -> None:
        resolver = InMemoryWorkflowResolver()
        resolver.register(echo_workflow("child"))
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        node = SubWorkflowNode(resolver, registry=registry)
        with self.assertRaises(NodeConfigError) as caught_missing:
            node(make_context({"kind": "sub_workflow"}))
        self.assertEqual(caught_missing.exception.details["field"], "workflow_id")
        with self.assertRaises(NodeConfigError) as caught_input:
            node(
                make_context(
                    {
                        "kind": "sub_workflow",
                        "workflow_id": "child",
                        "input": [],
                    }
                )
            )
        self.assertEqual(caught_input.exception.details["field"], "input")
        with self.assertRaises(NodeConfigError) as caught_empty:
            node(
                make_context(
                    {
                        "kind": "sub_workflow",
                        "workflow_id": "child",
                        "output_field": "",
                    }
                )
            )
        self.assertEqual(caught_empty.exception.details["field"], "output_field")
        with self.assertRaises(NodeConfigError) as caught_reserved:
            node(
                make_context(
                    {
                        "kind": "sub_workflow",
                        "workflow_id": "child",
                        "output_field": "status",
                    }
                )
            )
        self.assertEqual(caught_reserved.exception.details["field"], "output_field")

    def test_direct_self_reference_cycle_reports_call_chain(self) -> None:
        workflow = call_workflow("self-flow", "self-flow")
        resolver = InMemoryWorkflowResolver()
        resolver.register(workflow)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "NODE_CONFIG_ERROR")
        self.assertEqual(run.error.details["reason"], "workflow_cycle")
        self.assertEqual(
            run.error.details["call_chain"],
            ["self-flow", "self-flow"],
        )

    def test_indirect_cycle_reports_full_call_chain(self) -> None:
        flow_a = call_workflow("flow-a", "flow-b")
        flow_b = call_workflow("flow-b", "flow-a")
        resolver = InMemoryWorkflowResolver()
        resolver.register(flow_a)
        resolver.register(flow_b)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(flow_a)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "NODE_CONFIG_ERROR")
        self.assertEqual(run.error.details["reason"], "workflow_cycle")
        self.assertEqual(
            run.error.details["call_chain"],
            ["flow-a", "flow-b", "flow-a"],
        )

    def test_depth_limit_exceeded_reports_structured_error(self) -> None:
        workflows = [
            call_workflow("w0", "w1"),
            call_workflow("w1", "w2"),
            call_workflow("w2", "w3"),
            echo_workflow("w3"),
        ]
        resolver = InMemoryWorkflowResolver()
        for workflow in workflows:
            resolver.register(workflow)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
            max_subworkflow_depth=2,
        )
        run = WorkflowRunner(registry).run(workflows[0])
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "NODE_EXECUTION_ERROR")
        self.assertEqual(
            run.error.details["reason"],
            "subworkflow_depth_exceeded",
        )
        self.assertEqual(run.error.details["depth"], 3)
        self.assertEqual(run.error.details["max_subworkflow_depth"], 2)
        self.assertEqual(
            run.error.details["call_chain"],
            ["w0", "w1", "w2", "w3"],
        )

    def test_default_depth_allows_five_and_blocks_six(self) -> None:
        workflows = [call_workflow(f"w{index}", f"w{index + 1}") for index in range(6)]
        workflows.append(echo_workflow("w6"))
        resolver = InMemoryWorkflowResolver()
        for workflow in workflows:
            resolver.register(workflow)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        run = WorkflowRunner(registry).run(workflows[0])
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(
            run.error.details["reason"],
            "subworkflow_depth_exceeded",
        )
        self.assertEqual(run.error.details["depth"], 6)
        self.assertEqual(run.error.details["max_subworkflow_depth"], 5)
        self.assertEqual(
            run.error.details["call_chain"],
            ["w0", "w1", "w2", "w3", "w4", "w5", "w6"],
        )

    def test_child_failure_propagates_structured_error_without_config_values(self) -> None:
        resolver = InMemoryWorkflowResolver()
        child = WorkflowDefinition(
            id="failing-child",
            nodes=(
                NodeDefinition(
                    id="boom",
                    type="action",
                    config={
                        "kind": "explode",
                        "api_token": "SUPER-SECRET-TOKEN",
                    },
                ),
            ),
        )
        resolver.register(child)
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )

        def explode(context: ExecutionContext) -> Any:
            raise NodeExecutionError(
                "child node exploded",
                details={"reason": "boom"},
            )

        registry.register_kind("action", "explode", explode)
        parent = call_workflow("parent-flow", "failing-child")
        with self.assertRaises(NodeExecutionError) as caught:
            SubWorkflowNode(resolver, registry=registry)(
                make_context(
                    {"kind": "sub_workflow", "workflow_id": "failing-child"},
                )
            )
        details = caught.exception.details
        self.assertEqual(details["reason"], "subworkflow_failed")
        self.assertIsInstance(details["child_run_id"], str)
        self.assertTrue(details["child_run_id"])
        self.assertEqual(details["workflow_id"], "failing-child")
        self.assertEqual(details["status"], "failed")
        self.assertEqual(details["failed_node_id"], "boom")
        self.assertEqual(
            details["error"],
            {
                "code": "NODE_EXECUTION_ERROR",
                "error_type": "NodeExecutionError",
                "message": "child node exploded",
            },
        )
        self.assertNotIn("SUPER-SECRET-TOKEN", str(details))
        self.assertNotIn("SUPER-SECRET-TOKEN", str(caught.exception))

        run = WorkflowRunner(registry).run(parent)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIsNotNone(run.error)
        assert run.error is not None
        self.assertEqual(run.error.code, "NODE_EXECUTION_ERROR")
        self.assertEqual(run.error.details["reason"], "subworkflow_failed")
        self.assertNotIn("SUPER-SECRET-TOKEN", str(run.error.to_dict()))

    def test_child_success_output_is_deep_copied(self) -> None:
        shared = {"nested": {"items": [1]}}
        resolver = InMemoryWorkflowResolver()
        resolver.register(
            WorkflowDefinition(
                id="shared-child",
                nodes=(
                    NodeDefinition(
                        id="emit",
                        type="action",
                        config={"kind": "return_shared"},
                    ),
                ),
            )
        )
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        registry.register_kind("action", "return_shared", lambda context: shared)
        run = WorkflowRunner(registry).run(call_workflow("parent-flow", "shared-child"))
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        output = run.outputs["call"]
        self.assertEqual(output["output"], {"nested": {"items": [1]}})
        self.assertIsNot(output["output"], shared)
        output["output"]["nested"]["items"].append(2)
        self.assertEqual(shared["nested"]["items"], [1])

    def test_child_inputs_are_isolated_from_parent_outputs(self) -> None:
        parent_payload = {"nested": {"items": [1]}}
        resolver = InMemoryWorkflowResolver()
        resolver.register(
            WorkflowDefinition(
                id="mutator-child",
                nodes=(
                    NodeDefinition(
                        id="mutate",
                        type="action",
                        config={"kind": "mutate"},
                    ),
                ),
            )
        )
        registry = register_builtin_nodes(
            HandlerRegistry(),
            subworkflow_resolver=resolver,
        )
        registry.register_kind("action", "emit_parent", lambda context: parent_payload)

        def mutate(context: ExecutionContext) -> Any:
            received = context.inputs["upstream"]
            received["nested"]["items"].append(99)
            return received

        registry.register_kind("action", "mutate", mutate)
        parent = WorkflowDefinition(
            id="parent-flow",
            nodes=(
                NodeDefinition(
                    id="upstream",
                    type="action",
                    config={"kind": "emit_parent"},
                ),
                NodeDefinition(
                    id="call",
                    type="action",
                    config={
                        "kind": "sub_workflow",
                        "workflow_id": "mutator-child",
                    },
                ),
            ),
            edges=(EdgeDefinition(source="upstream", target="call"),),
        )
        run = WorkflowRunner(registry).run(parent)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(parent_payload["nested"]["items"], [1])
        self.assertEqual(
            run.outputs["call"]["output"],
            {"nested": {"items": [1, 99]}},
        )


if __name__ == "__main__":
    unittest.main()

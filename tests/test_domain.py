"""Standard-library tests for FlowForge domain models and DAG operations."""

from __future__ import annotations

import json
import unittest
from dataclasses import FrozenInstanceError

from flowforge import (
    CycleError,
    DuplicateEdgeError,
    DuplicateNodeError,
    EdgeDefinition,
    EdgeReferenceError,
    InvalidIdentifierError,
    InvalidNodeTypeError,
    NodeDefinition,
    NodeNotFoundError,
    NodeType,
    RunStatus,
    SelfLoopError,
    SerializationError,
    ValidationError,
    WorkflowDefinition,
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
    nodes: list[NodeDefinition] | tuple[NodeDefinition, ...],
    edges: list[EdgeDefinition] | tuple[EdgeDefinition, ...] = (),
    *,
    workflow_id: str = "test-workflow",
) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name="Test Workflow",
        nodes=nodes,
        edges=edges,
    )


class IdentifierAndModelValidationTests(unittest.TestCase):
    def test_accepts_valid_identifiers(self) -> None:
        for identifier in ("a", "step_1", "HTTP-call", "Node123", "x" * 64):
            with self.subTest(identifier=identifier):
                node = NodeDefinition(id=identifier, type=NodeType.ACTION)
                edge = EdgeDefinition(source=identifier, target="next")
                workflow = WorkflowDefinition(
                    id=identifier,
                    nodes=(node, NodeDefinition(id="next", type=NodeType.ACTION)),
                    edges=(edge,),
                )
                self.assertEqual(workflow.id, identifier)

    def test_rejects_invalid_identifiers(self) -> None:
        invalid_identifiers: tuple[object, ...] = (
            "",
            "1starts-with-digit",
            "contains space",
            "dot.not.allowed",
            "slash/not/allowed",
            "x" * 65,
            "节点",
            None,
        )
        for identifier in invalid_identifiers:
            with self.subTest(identifier=identifier):
                with self.assertRaises(InvalidIdentifierError) as caught:
                    NodeDefinition(id=identifier, type=NodeType.ACTION)  # type: ignore[arg-type]
                error = caught.exception
                self.assertEqual(error.code, "INVALID_IDENTIFIER")
                self.assertEqual(error.kind, "node")
                self.assertEqual(error.identifier, identifier)
                self.assertIn("pattern", error.details)

    def test_rejects_invalid_workflow_and_edge_identifiers(self) -> None:
        with self.assertRaises(InvalidIdentifierError) as workflow_error:
            WorkflowDefinition(id="bad workflow")
        self.assertEqual(workflow_error.exception.kind, "workflow")

        with self.assertRaises(InvalidIdentifierError) as edge_error:
            EdgeDefinition(source="bad source", target="target")
        self.assertEqual(edge_error.exception.kind, "edge source")

    def test_rejects_duplicate_node_ids(self) -> None:
        nodes = [make_node("first"), make_node("second"), make_node("first")]
        with self.assertRaises(DuplicateNodeError) as caught:
            make_workflow(nodes)
        error = caught.exception
        self.assertEqual(error.node_id, "first")
        self.assertEqual(error.first_index, 0)
        self.assertEqual(error.duplicate_index, 2)
        self.assertEqual(error.details["node_id"], "first")

    def test_rejects_edge_with_missing_source(self) -> None:
        with self.assertRaises(EdgeReferenceError) as caught:
            make_workflow([make_node("target")], [make_edge("missing", "target")])
        error = caught.exception
        self.assertEqual(error.source, "missing")
        self.assertEqual(error.target, "target")
        self.assertEqual(error.missing_node_id, "missing")
        self.assertEqual(error.edge_index, 0)

    def test_rejects_edge_with_missing_target(self) -> None:
        with self.assertRaises(EdgeReferenceError) as caught:
            make_workflow([make_node("source")], [make_edge("source", "missing")])
        error = caught.exception
        self.assertEqual(error.missing_node_id, "missing")
        self.assertEqual(error.source, "source")

    def test_rejects_self_loop(self) -> None:
        with self.assertRaises(SelfLoopError) as caught:
            make_workflow([make_node("loop")], [make_edge("loop", "loop")])
        error = caught.exception
        self.assertEqual(error.node_id, "loop")
        self.assertEqual(error.edge_index, 0)
        self.assertEqual(error.code, "SELF_LOOP")

    def test_rejects_duplicate_edges(self) -> None:
        nodes = [make_node("a"), make_node("b")]
        edges = [make_edge("a", "b"), make_edge("a", "b")]
        with self.assertRaises(DuplicateEdgeError) as caught:
            make_workflow(nodes, edges)
        error = caught.exception
        self.assertEqual((error.source, error.target), ("a", "b"))
        self.assertEqual((error.first_index, error.duplicate_index), (0, 1))

    def test_normalizes_sequences_to_tuples(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b")],
            [make_edge("a", "b")],
        )
        self.assertIsInstance(workflow.nodes, tuple)
        self.assertIsInstance(workflow.edges, tuple)

    def test_models_are_immutable(self) -> None:
        node = make_node("a")
        edge = make_edge("a", "b")
        workflow = make_workflow([node, make_node("b")], [edge])

        with self.assertRaises(FrozenInstanceError):
            node.name = "changed"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            edge.source = "changed"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            workflow.name = "changed"  # type: ignore[misc]

    def test_config_is_deeply_immutable_and_json_compatible(self) -> None:
        node = NodeDefinition(
            id="http",
            type=NodeType.ACTION,
            config={
                "url": "https://example.com",
                "retries": 3,
                "headers": {"accept": "application/json"},
                "tags": ["sync", "v1"],
            },
        )
        self.assertIsInstance(node.config["tags"], tuple)
        with self.assertRaises(TypeError):
            node.config["url"] = "https://evil.example"  # type: ignore[index]
        with self.assertRaises(TypeError):
            node.config["headers"]["accept"] = "text/plain"  # type: ignore[index]

        payload = node.to_dict()
        self.assertEqual(payload["config"]["tags"], ["sync", "v1"])
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        self.assertEqual(NodeDefinition.from_dict(payload), node)

    def test_rejects_non_json_config_values(self) -> None:
        invalid_values: tuple[object, ...] = (
            object(),
            {1, 2},
            float("nan"),
            float("inf"),
            {"nested": object()},
        )
        for value in invalid_values:
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValidationError):
                    NodeDefinition(
                        id="bad-config",
                        type=NodeType.ACTION,
                        config={"value": value},
                    )

    def test_rejects_non_string_config_keys(self) -> None:
        with self.assertRaises(ValidationError) as caught:
            NodeDefinition(
                id="bad-config",
                type=NodeType.ACTION,
                config={1: "value"},
            )
        self.assertEqual(caught.exception.details["field"], "config")

    def test_coerces_node_type_string_and_rejects_unknown_type(self) -> None:
        node = NodeDefinition(id="trigger", type="trigger")  # type: ignore[arg-type]
        self.assertIs(node.type, NodeType.TRIGGER)

        with self.assertRaises(InvalidNodeTypeError) as caught:
            NodeDefinition(id="unknown", type="teleport")  # type: ignore[arg-type]
        self.assertEqual(caught.exception.node_type, "teleport")
        self.assertEqual(caught.exception.node_id, "unknown")

    def test_run_status_terminal_states(self) -> None:
        terminal = (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.SKIPPED,
        )
        for status in terminal:
            self.assertTrue(status.is_terminal)
        for status in (RunStatus.PENDING, RunStatus.RUNNING):
            self.assertFalse(status.is_terminal)


class SerializationTests(unittest.TestCase):
    def test_node_serialization_round_trip(self) -> None:
        node = NodeDefinition(
            id="notify",
            type=NodeType.ACTION,
            name="Send notification",
            config={"channel": "ops", "retries": 2, "enabled": True},
        )
        payload = node.to_dict()
        self.assertEqual(payload["type"], "action")
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        self.assertEqual(NodeDefinition.from_dict(payload), node)

    def test_edge_serialization_round_trip(self) -> None:
        edge = make_edge("start", "finish")
        payload = edge.to_dict()
        self.assertEqual(payload, {"source": "start", "target": "finish"})
        self.assertEqual(EdgeDefinition.from_dict(payload), edge)

    def test_workflow_serialization_round_trip(self) -> None:
        workflow = WorkflowDefinition(
            id="order-sync",
            name="Order Sync",
            version="1.2",
            description="Sync orders to a downstream service",
            nodes=(
                NodeDefinition(id="start", type=NodeType.TRIGGER),
                NodeDefinition(
                    id="transform",
                    type=NodeType.ACTION,
                    config={"mapping": {"id": "order_id"}, "steps": [1, 2]},
                ),
                NodeDefinition(id="finish", type=NodeType.ACTION),
            ),
            edges=(make_edge("start", "transform"), make_edge("transform", "finish")),
        )
        payload = workflow.to_dict()
        encoded = json.dumps(payload, sort_keys=True)
        decoded = json.loads(encoded)
        self.assertEqual(decoded, payload)
        self.assertEqual(WorkflowDefinition.from_dict(decoded), workflow)

    def test_from_dict_rejects_missing_required_fields(self) -> None:
        cases = (
            (NodeDefinition.from_dict, {}, "id"),
            (NodeDefinition.from_dict, {"id": "a"}, "type"),
            (EdgeDefinition.from_dict, {"source": "a"}, "target"),
            (WorkflowDefinition.from_dict, {"nodes": []}, "id"),
        )
        for factory, payload, field in cases:
            with self.subTest(factory=factory, field=field):
                with self.assertRaises(SerializationError) as caught:
                    factory(payload)  # type: ignore[operator]
                self.assertEqual(caught.exception.field, field)

    def test_from_dict_rejects_unknown_fields(self) -> None:
        with self.assertRaises(SerializationError) as node_error:
            NodeDefinition.from_dict(
                {"id": "a", "type": "action", "unexpected": True}
            )
        self.assertEqual(node_error.exception.field, "unexpected")

        with self.assertRaises(SerializationError) as workflow_error:
            WorkflowDefinition.from_dict({"id": "wf", "secret": "x"})
        self.assertEqual(workflow_error.exception.field, "secret")

    def test_from_dict_rejects_invalid_payload_shapes(self) -> None:
        with self.assertRaises(SerializationError):
            NodeDefinition.from_dict([])  # type: ignore[arg-type]
        with self.assertRaises(SerializationError) as config_error:
            NodeDefinition.from_dict({"id": "a", "type": "action", "config": []})
        self.assertEqual(config_error.exception.field, "config")
        with self.assertRaises(SerializationError) as nodes_error:
            WorkflowDefinition.from_dict({"id": "wf", "nodes": "not-a-list"})
        self.assertEqual(nodes_error.exception.field, "nodes")
        with self.assertRaises(SerializationError) as edge_error:
            WorkflowDefinition.from_dict({"id": "wf", "edges": [{"source": "a"}]})
        self.assertEqual(edge_error.exception.field, "target")

    def test_serialization_error_is_structured_and_json_compatible(self) -> None:
        error = SerializationError("Bad node", field="type", value="teleport")
        payload = error.to_dict()
        self.assertEqual(payload["code"], "SERIALIZATION_ERROR")
        self.assertEqual(payload["details"], {"field": "type", "value": "teleport"})
        self.assertEqual(json.loads(json.dumps(payload)), payload)


class DAGTests(unittest.TestCase):
    def test_topological_sort_linear_chain(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b"), make_node("c")],
            [make_edge("a", "b"), make_edge("b", "c")],
        )
        self.assertEqual(workflow.topological_sort(), ("a", "b", "c"))
        self.assertIsNone(workflow.validate_dag())

    def test_topological_sort_branch_and_merge(self) -> None:
        workflow = make_workflow(
            [
                make_node("start"),
                make_node("left"),
                make_node("right"),
                make_node("join"),
                make_node("finish"),
            ],
            [
                make_edge("start", "left"),
                make_edge("start", "right"),
                make_edge("left", "join"),
                make_edge("right", "join"),
                make_edge("join", "finish"),
            ],
        )
        order = workflow.topological_sort()
        self.assertEqual(order, ("start", "left", "right", "join", "finish"))
        positions = {node_id: index for index, node_id in enumerate(order)}
        for edge in workflow.edges:
            self.assertLess(positions[edge.source], positions[edge.target])

    def test_topological_sort_empty_workflow(self) -> None:
        workflow = make_workflow([])
        self.assertEqual(workflow.topological_sort(), ())
        self.assertEqual(workflow.entry_nodes, ())
        self.assertEqual(workflow.exit_nodes, ())

    def test_topological_sort_multiple_roots_is_deterministic(self) -> None:
        workflow = make_workflow(
            [make_node("zeta"), make_node("alpha"), make_node("middle")],
            [make_edge("zeta", "middle"), make_edge("alpha", "middle")],
        )
        self.assertEqual(workflow.topological_sort(), ("alpha", "zeta", "middle"))

    def test_topological_sort_independent_of_edge_declaration_order(self) -> None:
        nodes = [make_node("a"), make_node("b"), make_node("c"), make_node("d")]
        forward = make_workflow(
            nodes,
            [
                make_edge("a", "b"),
                make_edge("a", "c"),
                make_edge("b", "d"),
                make_edge("c", "d"),
            ],
        )
        reversed_edges = make_workflow(
            nodes,
            [
                make_edge("c", "d"),
                make_edge("b", "d"),
                make_edge("a", "c"),
                make_edge("a", "b"),
            ],
        )
        self.assertEqual(forward.topological_sort(), reversed_edges.topological_sort())

    def test_cycle_detection_reports_closed_path(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b"), make_node("c")],
            [make_edge("a", "b"), make_edge("b", "c"), make_edge("c", "a")],
        )
        with self.assertRaises(CycleError) as caught:
            workflow.topological_sort()
        error = caught.exception
        self.assertEqual(error.cycle, ("a", "b", "c", "a"))
        self.assertEqual(error.cycle_path, error.cycle)
        self.assertEqual(error.cycle_length, 3)
        self.assertEqual(error.details["cycle"], ["a", "b", "c", "a"])
        self.assertIn("a -> b -> c -> a", str(error))

    def test_cycle_detection_excludes_acyclic_prefix_and_suffix(self) -> None:
        workflow = make_workflow(
            [make_node("start"), make_node("a"), make_node("b"), make_node("finish")],
            [
                make_edge("start", "a"),
                make_edge("a", "b"),
                make_edge("b", "a"),
                make_edge("b", "finish"),
            ],
        )
        with self.assertRaises(CycleError) as caught:
            workflow.validate_dag()
        self.assertEqual(caught.exception.cycle, ("a", "b", "a"))

    def test_validate_rejects_cycle_and_accepts_dag(self) -> None:
        acyclic = make_workflow(
            [make_node("a"), make_node("b")],
            [make_edge("a", "b")],
        )
        self.assertIsNone(acyclic.validate())

        cyclic = make_workflow(
            [make_node("a"), make_node("b")],
            [make_edge("a", "b"), make_edge("b", "a")],
        )
        with self.assertRaises(CycleError):
            cyclic.validate()

    def test_indegree_and_outdegree(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b"), make_node("c"), make_node("d")],
            [
                make_edge("a", "b"),
                make_edge("a", "c"),
                make_edge("b", "d"),
                make_edge("c", "d"),
            ],
        )
        self.assertEqual(workflow.indegree("a"), 0)
        self.assertEqual(workflow.outdegree("a"), 2)
        self.assertEqual(workflow.indegree("d"), 2)
        self.assertEqual(workflow.outdegree("d"), 0)

    def test_degree_query_rejects_unknown_node(self) -> None:
        workflow = make_workflow([make_node("a")])
        with self.assertRaises(NodeNotFoundError) as caught:
            workflow.indegree("missing")
        self.assertEqual(caught.exception.node_id, "missing")
        self.assertEqual(caught.exception.operation, "indegree")

    def test_upstream_direct_and_transitive(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b"), make_node("c"), make_node("d")],
            [
                make_edge("a", "b"),
                make_edge("b", "c"),
                make_edge("a", "d"),
                make_edge("d", "c"),
            ],
        )
        self.assertEqual(workflow.upstream("c"), ("b", "d"))
        self.assertEqual(workflow.upstream("c", transitive=True), ("a", "b", "d"))
        self.assertEqual(workflow.upstream("a"), ())

    def test_downstream_direct_and_transitive(self) -> None:
        workflow = make_workflow(
            [make_node("a"), make_node("b"), make_node("c"), make_node("d")],
            [
                make_edge("a", "b"),
                make_edge("b", "c"),
                make_edge("a", "d"),
                make_edge("d", "c"),
            ],
        )
        self.assertEqual(workflow.downstream("a"), ("b", "d"))
        self.assertEqual(workflow.downstream("a", transitive=True), ("b", "c", "d"))
        self.assertEqual(workflow.downstream("c"), ())

    def test_upstream_and_downstream_reject_unknown_node(self) -> None:
        workflow = make_workflow([make_node("a")])
        with self.assertRaises(NodeNotFoundError) as upstream_error:
            workflow.upstream("missing")
        self.assertEqual(upstream_error.exception.operation, "upstream")
        with self.assertRaises(NodeNotFoundError) as downstream_error:
            workflow.downstream("missing")
        self.assertEqual(downstream_error.exception.operation, "downstream")

    def test_entry_and_exit_nodes_for_branch_merge(self) -> None:
        workflow = make_workflow(
            [
                make_node("start"),
                make_node("left"),
                make_node("right"),
                make_node("finish"),
            ],
            [
                make_edge("start", "left"),
                make_edge("start", "right"),
                make_edge("left", "finish"),
                make_edge("right", "finish"),
            ],
        )
        self.assertEqual(workflow.entry_nodes, ("start",))
        self.assertEqual(workflow.exit_nodes, ("finish",))

    def test_isolated_node_is_both_entry_and_exit(self) -> None:
        workflow = make_workflow([make_node("solo")])
        self.assertEqual(workflow.entry_nodes, ("solo",))
        self.assertEqual(workflow.exit_nodes, ("solo",))
        self.assertEqual(workflow.indegree("solo"), 0)
        self.assertEqual(workflow.outdegree("solo"), 0)


if __name__ == "__main__":
    unittest.main()

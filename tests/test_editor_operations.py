"""Tests for pure editor operations and their serialization."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from flowforge.editor import (
    DELETE,
    AddEdge,
    AddGroup,
    AddNode,
    BatchOperation,
    CompositeOperation,
    EditorDocument,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorOperationError,
    MoveNodes,
    Operation,
    Point,
    RemoveEdge,
    RemoveGroup,
    RemoveNode,
    RenameNode,
    RestoreNode,
    SetViewport,
    Size,
    UpdateNodeConfig,
    Viewport,
    operation_from_dict,
    operation_to_dict,
)

CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
UPDATED = datetime(2026, 1, 2, 4, 5, 6, tzinfo=timezone.utc)


def make_node(node_id: str = "a", **overrides: Any) -> EditorNode:
    values: dict[str, Any] = {
        "type": "action",
        "label": node_id,
        "position": Point(0, 0),
        "size": Size(200, 80),
        "config": {"enabled": True, "nested": {"items": [1, 2]}},
        "inputs": ("in",),
        "outputs": ("out",),
    }
    values.update(overrides)
    return EditorNode(id=node_id, **values)


def make_edge(
    edge_id: str = "e1", source: str = "a", target: str = "b", **overrides: Any
) -> EditorEdge:
    values: dict[str, Any] = {
        "source_port": "out",
        "target_port": "in",
    }
    values.update(overrides)
    return EditorEdge(id=edge_id, source=source, target=target, **values)


def make_group(
    group_id: str = "g1", node_ids: tuple[str, ...] = ("a", "b", "c"), **overrides: Any
) -> EditorGroup:
    values: dict[str, Any] = {"label": "Group", "node_ids": node_ids}
    values.update(overrides)
    return EditorGroup(id=group_id, **values)


def make_document(
    *,
    nodes: tuple[EditorNode, ...] | None = None,
    edges: tuple[EditorEdge, ...] | None = None,
    groups: tuple[EditorGroup, ...] | None = None,
    **overrides: Any,
) -> EditorDocument:
    if nodes is None:
        nodes = (
            make_node("a", position=Point(0, 0)),
            make_node("b", position=Point(100, 20)),
            make_node("c", position=Point(200, 40)),
        )
    if edges is None:
        edges = (
            make_edge("e1", "a", "b"),
            make_edge("e2", "b", "c"),
            make_edge("e3", "a", "c"),
        )
    if groups is None:
        groups = (make_group("g1", ("a", "b", "c")),)
    values: dict[str, Any] = {
        "id": "doc",
        "name": "Operations",
        "version": 1,
        "nodes": nodes,
        "edges": edges,
        "groups": groups,
        "viewport": Viewport(pan=Point(10, 20), zoom=1.5, width=800, height=600),
        "metadata": {"author": "FlowForge", "tags": ["ops"]},
        "created": CREATED,
        "updated": UPDATED,
    }
    values.update(overrides)
    return EditorDocument(**values)


def graph_state(document: EditorDocument) -> tuple[Any, ...]:
    return (
        document.name,
        tuple(sorted(document.nodes, key=lambda item: item.id)),
        tuple(sorted(document.edges, key=lambda item: item.id)),
        tuple(sorted(document.groups, key=lambda item: item.id)),
        document.viewport,
        dict(document.metadata),
        document.created,
    )


class OperationTestCase(unittest.TestCase):
    def assert_roundtrip(self, operation: Operation, document: EditorDocument) -> EditorDocument:
        before_state = graph_state(document)
        after = operation.apply(document)
        inverse = operation.invert(document)
        self.assertIsInstance(inverse, Operation)
        restored = inverse.apply(after)
        self.assertEqual(graph_state(restored), before_state)
        self.assertEqual(graph_state(document), before_state)
        return restored

    def assert_serialization_roundtrip(self, operation: Operation) -> None:
        payload = operation_to_dict(operation)
        self.assertEqual(operation_from_dict(payload), operation)
        self.assertEqual(type(operation).from_dict(payload), operation)

    def assert_operation_error(self, callable_: Any, operation: str | None = None) -> EditorOperationError:
        with self.assertRaises(EditorOperationError) as caught:
            callable_()
        if operation is not None:
            self.assertEqual(caught.exception.operation, operation)
        return caught.exception


class OperationDispatchTests(OperationTestCase):
    def test_operation_to_dict_rejects_non_operation(self) -> None:
        for value in (None, {}, "add_node"):
            with self.subTest(value=value):
                self.assert_operation_error(lambda value=value: operation_to_dict(value), "operation_to_dict")  # type: ignore[arg-type]

    def test_operation_from_dict_rejects_non_mapping_and_missing_type(self) -> None:
        self.assert_operation_error(lambda: operation_from_dict(None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: operation_from_dict({}))

    def test_operation_from_dict_rejects_invalid_type_field(self) -> None:
        for payload in ({"type": 1}, {"type": ""}, {"type": "unknown"}):
            with self.subTest(payload=payload):
                self.assert_operation_error(lambda payload=payload: operation_from_dict(payload))

    def test_operation_from_dict_normalizes_class_names_and_aliases(self) -> None:
        self.assertIsInstance(
            operation_from_dict({"type": "AddNode", "node": AddNode(make_node("x")).to_dict()["node"]}),
            AddNode,
        )
        batch = BatchOperation((AddNode(make_node("x")),))
        self.assertEqual(operation_from_dict({"type": "BatchOperation", "operations": batch.to_dict()["operations"]}), batch)
        self.assertIsInstance(
            operation_from_dict({"type": "composite_operation", "operations": []}),
            CompositeOperation,
        )

    def test_operation_from_dict_wraps_nested_errors(self) -> None:
        self.assert_operation_error(lambda: operation_from_dict({"type": "add_node", "node": {}}))
        self.assert_operation_error(lambda: operation_from_dict({"type": "add_edge", "edge": {"id": "e"}}))
        self.assert_operation_error(lambda: operation_from_dict({"type": "set_viewport", "viewport": {"zoom": 0}}))

    def test_operation_from_dict_rejects_malformed_collections(self) -> None:
        for payload in (
            {"type": "composite", "operations": None},
            {"type": "composite", "operations": 3},
            {"type": "move_nodes", "node_ids": ["a"], "targets": 3},
            {"type": "update_node_config", "node_id": "a", "patch": {}, "delete_keys": None},
            {"type": "update_node_config", "node_id": "a", "patch": {}, "delete_keys": "a"},
        ):
            with self.subTest(payload=payload):
                self.assert_operation_error(lambda payload=payload: operation_from_dict(payload))

    def test_operation_from_dict_enforces_requested_subclass(self) -> None:
        self.assert_operation_error(lambda: AddNode.from_dict({"type": "remove_node", "node_id": "a"}))


class AddNodeTests(OperationTestCase):
    def test_apply_adds_node_and_bumps_version_once(self) -> None:
        document = make_document()
        operation = AddNode(make_node("d"))
        updated = operation.apply(document)
        self.assertEqual(updated.version, document.version + 1)
        self.assertEqual(tuple(node.id for node in updated.nodes), ("a", "b", "c", "d"))
        self.assertEqual(len(document.nodes), 3)

    def test_invert_returns_remove_node(self) -> None:
        document = make_document()
        operation = AddNode(make_node("d"))
        self.assertEqual(operation.invert(document), RemoveNode("d"))

    def test_apply_invert_roundtrip(self) -> None:
        self.assert_roundtrip(AddNode(make_node("d")), make_document())

    def test_apply_rejects_duplicate_node_id(self) -> None:
        self.assert_operation_error(lambda: AddNode(make_node("a")).apply(make_document()), "add_node")

    def test_constructor_and_document_validation_errors(self) -> None:
        self.assert_operation_error(lambda: AddNode("bad"), "add_node")  # type: ignore[arg-type]
        operation = AddNode(make_node("d"))
        self.assert_operation_error(lambda: operation.apply(object()), "add_node")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: operation.invert(None), "add_node.invert")  # type: ignore[arg-type]

    def test_serialization_and_describe(self) -> None:
        operation = AddNode(make_node("d"))
        self.assert_serialization_roundtrip(operation)
        self.assertEqual(operation.describe(), "Add node d")
        self.assertEqual(operation_to_dict(operation)["type"], "add_node")


class RemoveNodeTests(OperationTestCase):
    def test_apply_removes_node_and_cascades_incident_edges(self) -> None:
        document = make_document()
        updated = RemoveNode("b").apply(document)
        self.assertEqual(tuple(node.id for node in updated.nodes), ("a", "c"))
        self.assertEqual(tuple(edge.id for edge in updated.edges), ("e3",))

    def test_apply_removes_group_membership_and_can_leave_empty_group(self) -> None:
        document = make_document(groups=(make_group("g1", ("a", "b")), make_group("g2", ("b",))))
        updated = RemoveNode("b").apply(document)
        self.assertEqual(updated.groups[0].node_ids, ("a",))
        self.assertEqual(updated.groups[1].node_ids, ())

    def test_apply_missing_node_and_wrong_document_raise(self) -> None:
        self.assert_operation_error(lambda: RemoveNode("missing").apply(make_document()), "remove_node")
        self.assert_operation_error(lambda: RemoveNode("a").apply(None), "remove_node")  # type: ignore[arg-type]

    def test_invert_captures_node_edges_and_groups(self) -> None:
        document = make_document()
        inverse = RemoveNode("b").invert(document)
        self.assertIsInstance(inverse, RestoreNode)
        assert isinstance(inverse, RestoreNode)
        self.assertEqual(inverse.node.id, "b")
        self.assertEqual(tuple(edge.id for edge in inverse.edges), ("e1", "e2"))
        self.assertEqual(inverse.groups, (make_group("g1", ("a", "b", "c")),))

    def test_invert_missing_node_and_wrong_document_raise(self) -> None:
        self.assert_operation_error(lambda: RemoveNode("missing").invert(make_document()), "remove_node.invert")
        self.assert_operation_error(lambda: RemoveNode("a").invert(None), "remove_node.invert")  # type: ignore[arg-type]

    def test_apply_invert_roundtrip_restores_semantic_graph(self) -> None:
        self.assert_roundtrip(RemoveNode("a"), make_document())
        self.assert_roundtrip(RemoveNode("b"), make_document())
        self.assert_roundtrip(RemoveNode("c"), make_document())

    def test_remove_invert_apply_bumps_version_once(self) -> None:
        document = make_document()
        after_remove = RemoveNode("b").apply(document)
        inverse = RemoveNode("b").invert(document)
        restored = inverse.apply(after_remove)
        self.assertEqual(restored.version, after_remove.version + 1)

    def test_restore_apply_restores_node_edges_and_group_members(self) -> None:
        document = make_document()
        after_remove = RemoveNode("b").apply(document)
        restored = RemoveNode("b").invert(document).apply(after_remove)
        self.assertEqual({node.id for node in restored.nodes}, {"a", "b", "c"})
        self.assertEqual({edge.id for edge in restored.edges}, {"e1", "e2", "e3"})
        self.assertEqual(restored.groups, document.groups)

    def test_restore_apply_rejects_duplicates_and_missing_group(self) -> None:
        document = make_document()
        restore = RestoreNode(make_node("b"), (make_edge("e1"),), (make_group("g1"),))
        self.assert_operation_error(lambda: restore.apply(document), "restore_node")
        empty_doc = make_document(nodes=(make_node("a"),), edges=(), groups=())
        self.assert_operation_error(lambda: RestoreNode(make_node("b"), (), (make_group("g1"),)).apply(empty_doc), "restore_node")
        self.assert_operation_error(lambda: restore.apply(None), "restore_node")  # type: ignore[arg-type]

    def test_restore_apply_duplicate_snapshot_edge_rejected(self) -> None:
        document = make_document(nodes=(make_node("a"),), edges=(), groups=())
        restore = RestoreNode(make_node("b"), (make_edge("e1"), make_edge("e1")))
        self.assert_operation_error(lambda: restore.apply(document), "restore_node")

    def test_restore_invert_and_constructor_validation(self) -> None:
        document = make_document()
        restore = RestoreNode(make_node("d"))
        self.assertEqual(restore.invert(document), RemoveNode("d"))
        self.assert_operation_error(lambda: restore.invert(None), "restore_node.invert")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RestoreNode("bad"), "restore_node")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RestoreNode(make_node("d"), edges=None), "restore_node")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RestoreNode(make_node("d"), groups=1), "restore_node")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RestoreNode(make_node("d"), (object(),)), "restore_node")

    def test_remove_and_restore_serialization_and_describe(self) -> None:
        remove = RemoveNode("b")
        restore = RemoveNode("b").invert(make_document())
        self.assert_serialization_roundtrip(remove)
        self.assert_serialization_roundtrip(restore)
        self.assertEqual(remove.describe(), "Remove node b")
        self.assertEqual(restore.describe(), "Restore node b")


class MoveNodesTests(OperationTestCase):
    def test_relative_apply_moves_only_selected_nodes(self) -> None:
        document = make_document()
        updated = MoveNodes.relative(["a", "c"], 15, -5).apply(document)
        positions = {node.id: node.position for node in updated.nodes}
        self.assertEqual(positions["a"], Point(15, -5))
        self.assertEqual(positions["b"], Point(100, 20))
        self.assertEqual(positions["c"], Point(215, 35))

    def test_relative_invert_negates_delta(self) -> None:
        operation = MoveNodes.relative(("a", "b"), 15, -5)
        self.assertEqual(operation.invert(make_document()), MoveNodes.relative(("a", "b"), -15, 5))

    def test_relative_roundtrip(self) -> None:
        self.assert_roundtrip(MoveNodes.relative(["a", "b"], 10, 20), make_document())

    def test_absolute_apply_accepts_mapping_and_iterable(self) -> None:
        document = make_document()
        from_mapping = MoveNodes.absolute({"a": Point(5, 6), "b": Point(7, 8)}).apply(document)
        from_iterable = MoveNodes.absolute([("a", Point(5, 6)), ("b", Point(7, 8))]).apply(document)
        self.assertEqual(from_mapping.nodes, from_iterable.nodes)
        self.assertEqual(from_mapping.nodes[0].position, Point(5, 6))
        self.assertEqual(from_mapping.nodes[1].position, Point(7, 8))

    def test_absolute_invert_captures_original_positions(self) -> None:
        document = make_document()
        inverse = MoveNodes.absolute({"a": Point(5, 6), "b": Point(7, 8)}).invert(document)
        self.assertEqual(inverse, MoveNodes.absolute({"a": Point(0, 0), "b": Point(100, 20)}))

    def test_absolute_roundtrip(self) -> None:
        self.assert_roundtrip(MoveNodes.absolute({"a": Point(30, 40), "c": Point(50, 60)}), make_document())

    def test_absolute_rejects_empty_positions(self) -> None:
        self.assert_operation_error(lambda: MoveNodes.absolute({}), "move_nodes")

    def test_node_ids_are_deduplicated_and_normalized(self) -> None:
        self.assertEqual(MoveNodes.relative(["a", "a", "b"], 1, 2).node_ids, ("a", "b"))
        self.assertEqual(MoveNodes.relative("a", 1, 2).node_ids, ("a",))
        self.assertEqual(MoveNodes.relative(["a"], 1, 2).delta, Point(1, 2))
        self.assertEqual(MoveNodes.absolute({"a": Point(1, 2)}).positions, (("a", Point(1, 2)),))

    def test_apply_and_absolute_invert_reject_missing_nodes(self) -> None:
        document = make_document()
        self.assert_operation_error(lambda: MoveNodes.relative(["a", "missing"], 1, 1).apply(document), "move_nodes")
        self.assert_operation_error(lambda: MoveNodes.absolute({"missing": Point(1, 1)}).invert(document), "move_nodes.invert")

    def test_targets_validation_errors(self) -> None:
        with self.subTest("mismatch"):
            self.assert_operation_error(lambda: MoveNodes.absolute({}), "move_nodes")
        with self.subTest("delta combined"):
            self.assert_operation_error(lambda: MoveNodes(["a"], dx=1, targets=(("a", Point(0, 0)),)), "move_nodes")
        with self.subTest("duplicate target"):
            self.assert_operation_error(lambda: MoveNodes(["a", "b"], targets=(("a", Point(0, 0)), ("a", Point(1, 1)), ("b", Point(2, 2)))), "move_nodes")
        with self.subTest("bad shape"):
            self.assert_operation_error(lambda: MoveNodes(["a"], targets=(("a", (0, 0)),)), "move_nodes")
        with self.subTest("noniterable"):
            self.assert_operation_error(lambda: MoveNodes(["a"], targets=3), "move_nodes")  # type: ignore[arg-type]

    def test_invalid_delta_ids_and_document_type(self) -> None:
        for value in (float("nan"), float("inf"), True, "1"):
            with self.subTest(value=value):
                self.assert_operation_error(lambda value=value: MoveNodes.relative(["a"], value, 0), "move_nodes")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: MoveNodes.relative([], 0, 0))
        self.assert_operation_error(lambda: MoveNodes.relative([""], 0, 0))
        self.assert_operation_error(lambda: MoveNodes.relative(["a"], 1, 1).apply(None), "move_nodes")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: MoveNodes.relative(["a"], 1, 1).invert({}), "move_nodes.invert")  # type: ignore[arg-type]

    def test_serialization_and_describe(self) -> None:
        relative = MoveNodes.relative(["a", "b"], 5, -7)
        absolute = MoveNodes.absolute({"a": Point(1, 2), "b": Point(3, 4)})
        self.assert_serialization_roundtrip(relative)
        self.assert_serialization_roundtrip(absolute)
        self.assertIn("by (5, -7)", relative.describe())
        self.assertIn("absolute positions", absolute.describe())
        self.assertNotIn("targets", operation_to_dict(relative))
        self.assertNotIn("dx", operation_to_dict(absolute))


class UpdateNodeConfigTests(OperationTestCase):
    def test_apply_updates_and_adds_keys(self) -> None:
        updated = UpdateNodeConfig("a", {"enabled": False, "new": [1, {"x": 2}]}).apply(make_document())
        config = updated.nodes[0].config
        self.assertFalse(config["enabled"])
        self.assertEqual(config["nested"]["items"], (1, 2))
        self.assertEqual(config["new"][1]["x"], 2)

    def test_delete_marker_and_explicit_delete_keys_remove_keys(self) -> None:
        operation = UpdateNodeConfig("a", {"enabled": DELETE, "nested": DELETE}, delete_keys=("missing",))
        updated = operation.apply(make_document())
        self.assertEqual(dict(updated.nodes[0].config), {})
        self.assertEqual(operation.delete_keys, ("missing", "enabled", "nested"))
        self.assertEqual(operation.deletes, operation.delete_keys)
        normalized = UpdateNodeConfig("a", {"x": 1, "x": DELETE})
        self.assertEqual(normalized, UpdateNodeConfig("a", {}, ("x",)))
        self.assertEqual(normalized.apply(make_document()).nodes[0].config, make_document().nodes[0].config)

    def test_delete_marker_wins_over_literal_patch_value(self) -> None:
        operation = UpdateNodeConfig("a", {"enabled": DELETE})
        self.assertEqual(operation.patch, {})
        self.assertEqual(operation.delete_keys, ("enabled",))

    def test_invert_restores_previous_config_and_deletes_added_keys(self) -> None:
        document = make_document()
        operation = UpdateNodeConfig("a", {"enabled": False, "added": "new", "nested": DELETE})
        inverse = operation.invert(document)
        self.assertEqual(inverse.delete_keys, ("added",))
        restored = inverse.apply(operation.apply(document))
        self.assertEqual(restored.nodes[0].config, document.nodes[0].config)

    def test_roundtrip_mixed_add_change_delete(self) -> None:
        self.assert_roundtrip(
            UpdateNodeConfig("a", {"enabled": False, "added": {"list": [1, 2]}, "nested": DELETE}),
            make_document(),
        )

    def test_missing_node_and_wrong_document_errors(self) -> None:
        operation = UpdateNodeConfig("missing", {"x": 1})
        self.assert_operation_error(lambda: operation.apply(make_document()), "update_node_config")
        self.assert_operation_error(lambda: operation.invert(make_document()), "update_node_config.invert")
        self.assert_operation_error(lambda: UpdateNodeConfig("a", {}).apply(None), "update_node_config")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: UpdateNodeConfig("a", {}).invert(None), "update_node_config.invert")  # type: ignore[arg-type]

    def test_rejects_invalid_patch_and_delete_keys(self) -> None:
        for patch in (None, ["x"], {1: "value"}, {"bad": object()}, {"bad": float("nan")}):
            with self.subTest(patch=patch):
                self.assert_operation_error(lambda patch=patch: UpdateNodeConfig("a", patch), "update_node_config")  # type: ignore[arg-type]
        for keys in ("x", b"x", {"x": 1}, 1, (1,)):
            with self.subTest(keys=keys):
                self.assert_operation_error(lambda keys=keys: UpdateNodeConfig("a", {}, keys), "update_node_config")  # type: ignore[arg-type]

    def test_serialization_roundtrip_and_description(self) -> None:
        operation = UpdateNodeConfig("a", {"enabled": False, "nested": DELETE}, ("extra", "extra"))
        self.assert_serialization_roundtrip(operation)
        self.assertEqual(operation.describe(), "Update config for node a")
        payload = operation_to_dict(operation)
        self.assertEqual(payload["delete_keys"], ["extra", "nested"])


class RenameNodeTests(OperationTestCase):
    def test_apply_and_invert(self) -> None:
        document = make_document()
        operation = RenameNode("a", "Renamed")
        updated = operation.apply(document)
        self.assertEqual(updated.nodes[0].label, "Renamed")
        self.assertEqual(operation.invert(document), RenameNode("a", "a"))

    def test_roundtrip_serialization_and_describe(self) -> None:
        operation = RenameNode("a", "Renamed")
        self.assert_roundtrip(operation, make_document())
        self.assert_serialization_roundtrip(operation)
        self.assertEqual(operation.describe(), "Rename node a to 'Renamed'")

    def test_missing_node_and_wrong_document_errors(self) -> None:
        self.assert_operation_error(lambda: RenameNode("missing", "x").apply(make_document()), "rename_node")
        self.assert_operation_error(lambda: RenameNode("missing", "x").invert(make_document()), "rename_node.invert")
        self.assert_operation_error(lambda: RenameNode("a", "x").apply(object()), "rename_node")  # type: ignore[arg-type]

    def test_invalid_constructor_fields(self) -> None:
        for args in (("", "x"), ("a", None), ("a", 1)):
            with self.subTest(args=args):
                self.assert_operation_error(lambda args=args: RenameNode(*args), "rename_node")  # type: ignore[arg-type]


class EdgeOperationTests(OperationTestCase):
    def test_add_edge_apply_invert_and_roundtrip(self) -> None:
        document = make_document()
        operation = AddEdge(make_edge("e4", "c", "a"))
        updated = operation.apply(document)
        self.assertEqual(tuple(edge.id for edge in updated.edges), ("e1", "e2", "e3", "e4"))
        self.assertEqual(operation.invert(document), RemoveEdge("e4"))
        self.assert_roundtrip(operation, document)
        self.assert_serialization_roundtrip(operation)

    def test_add_edge_rejects_duplicate_and_invalid_graph(self) -> None:
        document = make_document()
        self.assert_operation_error(lambda: AddEdge(make_edge("e1", "c", "a")).apply(document), "add_edge")
        self.assert_operation_error(lambda: AddEdge(make_edge("e4", "missing", "a")).apply(document), "add_edge")
        self.assert_operation_error(lambda: AddEdge("bad"), "add_edge")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: AddEdge(make_edge()).apply(None), "add_edge")  # type: ignore[arg-type]

    def test_remove_edge_apply_invert_and_roundtrip(self) -> None:
        document = make_document()
        operation = RemoveEdge("e1")
        updated = operation.apply(document)
        self.assertEqual(tuple(edge.id for edge in updated.edges), ("e2", "e3"))
        self.assertEqual(operation.invert(document), AddEdge(make_edge("e1", "a", "b")))
        self.assert_roundtrip(operation, document)
        self.assert_serialization_roundtrip(operation)

    def test_remove_edge_missing_and_wrong_document_errors(self) -> None:
        self.assert_operation_error(lambda: RemoveEdge("missing").apply(make_document()), "remove_edge")
        self.assert_operation_error(lambda: RemoveEdge("missing").invert(make_document()), "remove_edge.invert")
        self.assert_operation_error(lambda: RemoveEdge("e1").apply({}), "remove_edge")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RemoveEdge("e1").invert(None), "remove_edge.invert")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RemoveEdge(""), "remove_edge")

    def test_edge_describe(self) -> None:
        self.assertEqual(AddEdge(make_edge()).describe(), "Add edge e1 (a -> b)")
        self.assertEqual(RemoveEdge("e1").describe(), "Remove edge e1")


class GroupOperationTests(OperationTestCase):
    def test_add_group_apply_invert_and_roundtrip(self) -> None:
        document = make_document()
        operation = AddGroup(make_group("g2", ("a", "c")))
        updated = operation.apply(document)
        self.assertEqual(tuple(group.id for group in updated.groups), ("g1", "g2"))
        self.assertEqual(operation.invert(document), RemoveGroup("g2"))
        self.assert_roundtrip(operation, document)
        self.assert_serialization_roundtrip(operation)

    def test_add_group_rejects_duplicate_invalid_nodes_and_wrong_types(self) -> None:
        document = make_document()
        self.assert_operation_error(lambda: AddGroup(make_group("g1", ("a",))).apply(document), "add_group")
        self.assert_operation_error(lambda: AddGroup(make_group("g2", ("missing",))).apply(document), "add_group")
        self.assert_operation_error(lambda: AddGroup("bad"), "add_group")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: AddGroup(make_group("g2", ())).apply(None), "add_group")  # type: ignore[arg-type]

    def test_remove_group_apply_invert_and_roundtrip(self) -> None:
        document = make_document()
        operation = RemoveGroup("g1")
        updated = operation.apply(document)
        self.assertEqual(updated.groups, ())
        self.assertEqual(operation.invert(document), AddGroup(make_group("g1", ("a", "b", "c"))))
        self.assert_roundtrip(operation, document)
        self.assert_serialization_roundtrip(operation)

    def test_remove_group_missing_and_wrong_document_errors(self) -> None:
        self.assert_operation_error(lambda: RemoveGroup("missing").apply(make_document()), "remove_group")
        self.assert_operation_error(lambda: RemoveGroup("missing").invert(make_document()), "remove_group.invert")
        self.assert_operation_error(lambda: RemoveGroup("g1").apply([]), "remove_group")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RemoveGroup("g1").invert(None), "remove_group.invert")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: RemoveGroup(""), "remove_group")

    def test_group_describe(self) -> None:
        self.assertEqual(AddGroup(make_group("g2", ())).describe(), "Add group g2")
        self.assertEqual(RemoveGroup("g1").describe(), "Remove group g1")


class SetViewportTests(OperationTestCase):
    def test_apply_invert_and_roundtrip(self) -> None:
        document = make_document()
        viewport = Viewport(pan=Point(50, 60), zoom=2.0, width=1024, height=768)
        operation = SetViewport(viewport)
        updated = operation.apply(document)
        self.assertEqual(updated.viewport, viewport)
        self.assertEqual(dict(operation.invert(document).to_dict()["viewport"]), document.viewport.to_dict())
        self.assert_roundtrip(operation, document)

    def test_mapping_constructor_and_invalid_values(self) -> None:
        operation = SetViewport({"pan": {"x": 1, "y": 2}, "zoom": 2, "width": 100, "height": 50})
        self.assertEqual(operation.viewport, Viewport(pan=Point(1, 2), zoom=2, width=100, height=50))
        for value in (None, {"zoom": 0}, {"zoom": float("nan")}):
            with self.subTest(value=value):
                self.assert_operation_error(lambda value=value: SetViewport(value), "set_viewport")  # type: ignore[arg-type]

    def test_serialization_wrong_document_and_describe(self) -> None:
        operation = SetViewport(Viewport(zoom=2, width=100, height=50))
        self.assert_serialization_roundtrip(operation)
        self.assertEqual(operation.describe(), "Set viewport zoom=2")
        self.assert_operation_error(lambda: operation.apply({}), "set_viewport")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: operation.invert(None), "set_viewport.invert")  # type: ignore[arg-type]


class CompositeAndBatchTests(OperationTestCase):
    def test_composite_apply_runs_commands_in_order(self) -> None:
        document = make_document()
        operation = CompositeOperation(
            (
                AddNode(make_node("d")),
                RenameNode("d", "Added"),
                MoveNodes.absolute({"d": Point(40, 50)}),
                UpdateNodeConfig("d", {"enabled": DELETE, "created": True}),
            )
        )
        updated = operation.apply(document)
        node = next(item for item in updated.nodes if item.id == "d")
        self.assertEqual(node.label, "Added")
        self.assertEqual(node.position, Point(40, 50))
        self.assertEqual(dict(node.config), {"nested": {"items": (1, 2)}, "created": True})
        self.assertEqual(len(document.nodes), 3)

    def test_composite_invert_reverses_commands_and_roundtrip(self) -> None:
        document = make_document()
        operation = CompositeOperation((RemoveNode("b"), AddNode(make_node("d")), RenameNode("a", "A")))
        inverse = operation.invert(document)
        self.assertIsInstance(inverse, CompositeOperation)
        self.assert_roundtrip(operation, document)
        assert isinstance(inverse, CompositeOperation)
        self.assertEqual(type(inverse.operations[0]).__name__, "RenameNode")

    def test_empty_composite_is_allowed(self) -> None:
        document = make_document()
        operation = CompositeOperation(())
        self.assertEqual(operation.apply(document), document)
        self.assertEqual(operation.invert(document), CompositeOperation(()))
        self.assertEqual(operation.describe(), "Composite (empty)")
        self.assert_serialization_roundtrip(operation)

    def test_composite_is_atomic_on_failure(self) -> None:
        document = make_document()
        operation = CompositeOperation((AddNode(make_node("d")), AddNode(make_node("a"))))
        before = graph_state(document)
        self.assert_operation_error(lambda: operation.apply(document), "add_node")
        self.assertEqual(graph_state(document), before)

    def test_composite_rejects_invalid_operation_collections(self) -> None:
        for values in (None, 3, "abc", [AddNode(make_node("d")), object()]):
            with self.subTest(values=values):
                self.assert_operation_error(lambda values=values: CompositeOperation(values), "composite")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: CompositeOperation((AddNode(make_node("d")),)).apply(None), "composite")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: CompositeOperation(()).invert(None), "composite.invert")  # type: ignore[arg-type]

    def test_composite_serialization_commands_and_describe(self) -> None:
        operation = CompositeOperation((AddNode(make_node("d")), RenameNode("a", "A")))
        self.assert_serialization_roundtrip(operation)
        self.assertEqual(operation.commands, operation.operations)
        self.assertIn("Composite (2)", operation.describe())
        self.assertEqual(operation_to_dict(operation)["type"], "composite")

    def test_batch_requires_at_least_one_operation(self) -> None:
        self.assert_operation_error(lambda: BatchOperation(()), "batch")
        self.assert_operation_error(lambda: operation_from_dict({"type": "batch", "operations": []}), "batch")

    def test_batch_apply_invert_roundtrip(self) -> None:
        document = make_document()
        operation = BatchOperation((RemoveNode("b"), AddNode(make_node("d")), MoveNodes.relative(["a"], 5, 5)))
        updated = operation.apply(document)
        self.assertEqual({node.id for node in updated.nodes}, {"a", "c", "d"})
        inverse = operation.invert(document)
        self.assertIsInstance(inverse, BatchOperation)
        restored = inverse.apply(updated)
        self.assertEqual(graph_state(restored), graph_state(document))

    def test_batch_is_atomic_and_serialization_preserves_type(self) -> None:
        document = make_document()
        operation = BatchOperation((AddNode(make_node("d")), AddNode(make_node("d"))))
        before = graph_state(document)
        self.assert_operation_error(lambda: operation.apply(document), "add_node")
        self.assertEqual(graph_state(document), before)
        valid = BatchOperation((AddNode(make_node("d")), RenameNode("a", "A")))
        self.assert_serialization_roundtrip(valid)
        self.assertIsInstance(operation_from_dict(operation_to_dict(valid)), BatchOperation)
        self.assertEqual(operation_to_dict(valid)["type"], "batch")
        self.assertIn("Composite (2)", valid.describe())


if __name__ == "__main__":
    unittest.main()

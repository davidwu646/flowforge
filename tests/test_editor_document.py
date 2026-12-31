"""Tests for immutable editor document models, validation, and pure updates."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from typing import Any

from flowforge.editor import (
    EditorDocument,
    EditorDuplicateError,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorNotFoundError,
    EditorPort,
    EditorValidationError,
    Point,
    Size,
    Viewport,
)

CREATED = datetime(2000, 1, 1, tzinfo=timezone.utc)
UPDATED = datetime(2000, 1, 1, 0, 1, tzinfo=timezone.utc)


def make_node(node_id: str = "a", **overrides: Any) -> EditorNode:
    values: dict[str, Any] = {
        "position": Point(10, 20),
        "size": Size(100, 50),
        "inputs": ("in",),
        "outputs": ("out",),
    }
    values.update(overrides)
    return EditorNode(id=node_id, type="action", **values)


def make_edge(
    edge_id: str = "e1", source: str = "a", target: str = "b", **overrides: Any
) -> EditorEdge:
    values: dict[str, Any] = {"source_port": "out", "target_port": "in"}
    values.update(overrides)
    return EditorEdge(id=edge_id, source=source, target=target, **values)


def make_document(
    *,
    nodes: tuple[EditorNode, ...] = (),
    edges: tuple[EditorEdge, ...] = (),
    groups: tuple[EditorGroup, ...] = (),
    **overrides: Any,
) -> EditorDocument:
    values: dict[str, Any] = {
        "id": "doc",
        "name": "Editor Document",
        "version": 1,
        "nodes": nodes,
        "edges": edges,
        "groups": groups,
        "viewport": Viewport(pan=Point(10, 20), zoom=1.5, width=800, height=600),
        "metadata": {"author": "FlowForge", "tags": ["editor", "v1"]},
        "created": CREATED,
        "updated": UPDATED,
    }
    values.update(overrides)
    return EditorDocument(**values)


class PortTests(unittest.TestCase):
    def test_defaults(self) -> None:
        port = EditorPort("in")
        self.assertEqual(port.id, "in")
        self.assertEqual(port.label, "")
        self.assertEqual(port.type, "any")
        self.assertEqual(port.data_type, "any")
        self.assertFalse(port.required)

    def test_full_fields(self) -> None:
        port = EditorPort(id="payload", label="Payload", type="object", required=True)
        self.assertEqual(port.label, "Payload")
        self.assertEqual(port.type, "object")
        self.assertTrue(port.required)

    def test_rejects_empty_id_and_type(self) -> None:
        for kwargs in ({"id": ""}, {"id": "  "}, {"id": "p", "type": ""}, {"id": "p", "type": " "}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorPort(**kwargs)

    def test_rejects_invalid_label_and_required(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorPort("p", label=1)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorPort("p", required=1)  # type: ignore[arg-type]

    def test_is_immutable_and_hashable(self) -> None:
        port = EditorPort("p")
        with self.assertRaises(FrozenInstanceError):
            port.id = "q"  # type: ignore[misc]
        self.assertEqual(len({port, EditorPort("p")}), 1)


class NodeTests(unittest.TestCase):
    def test_minimal_defaults(self) -> None:
        node = EditorNode("start", "trigger")
        self.assertEqual(node.label, "")
        self.assertEqual(node.position, Point(0, 0))
        self.assertEqual(node.size, Size(200, 80))
        self.assertEqual(dict(node.config), {})
        self.assertEqual(node.inputs, ())
        self.assertEqual(node.outputs, ())
        self.assertFalse(node.disabled)
        self.assertEqual(node.notes, "")

    def test_full_fields_and_coercion(self) -> None:
        node = EditorNode(
            id="http",
            type="action/http",
            label="Call API",
            position={"x": 12, "y": 34},  # type: ignore[arg-type]
            size=(160, 64),  # type: ignore[arg-type]
            config={"url": "https://example.com", "retries": 2},
            inputs=(EditorPort("in", "Input"),),
            outputs=(EditorPort("ok", "Success"), EditorPort("error", "Failure")),
            disabled=True,
            notes="retry on 5xx",
        )
        self.assertEqual(node.position, Point(12, 34))
        self.assertEqual(node.size, Size(160, 64))
        self.assertEqual(node.input_ids, ("in",))
        self.assertEqual(node.output_ids, ("ok", "error"))
        self.assertTrue(node.disabled)
        self.assertEqual(node.notes, "retry on 5xx")

    def test_rejects_invalid_id_type_label(self) -> None:
        for kwargs in ({"id": ""}, {"id": "  "}, {"type": ""}, {"type": 1}, {"label": 1}):
            values: dict[str, Any] = {"id": "n", "type": "action"}
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorNode(**values)

    def test_rejects_invalid_position_and_size(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", position=(1,))  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", position={"x": 1})  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", position=Point(float("nan"), 1))
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", size=Size(-1, 10))

    def test_rejects_invalid_disabled_and_notes(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", disabled=1)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", notes=123)  # type: ignore[arg-type]

    def test_config_is_deep_copied_and_frozen(self) -> None:
        source = {"nested": {"items": [1, 2]}, "enabled": True}
        node = EditorNode("n", "action", config=source)
        source["nested"]["items"].append(3)
        source["enabled"] = False
        self.assertEqual(node.config["nested"]["items"], (1, 2))
        self.assertTrue(node.config["enabled"])
        with self.assertRaises(TypeError):
            node.config["enabled"] = False  # type: ignore[index]
        with self.assertRaises(TypeError):
            node.config["nested"]["items"] = ()  # type: ignore[index]

    def test_config_rejects_non_mapping(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", config=["a"])  # type: ignore[arg-type]

    def test_config_rejects_non_json_values(self) -> None:
        for value in (object(), {1, 2}, float("nan"), float("inf"), {"bad": object()}):
            with self.subTest(value=repr(value)):
                with self.assertRaises(EditorValidationError):
                    EditorNode("n", "action", config={"value": value})

    def test_config_rejects_non_string_keys_and_cycles(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", config={1: "value"})  # type: ignore[dict-item]
        cyclic: dict[str, Any] = {}
        cyclic["self"] = cyclic
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", config=cyclic)

    def test_ports_accept_strings_mappings_and_ports(self) -> None:
        node = EditorNode(
            "n",
            "action",
            inputs=("in", {"id": "opt", "label": "Optional", "required": False}),
            outputs=(EditorPort("out"),),
        )
        self.assertEqual(node.inputs, (EditorPort("in"), EditorPort("opt", "Optional")))
        self.assertEqual(node.outputs, (EditorPort("out"),))

    def test_duplicate_input_and_output_ports_rejected(self) -> None:
        with self.assertRaises(EditorDuplicateError) as inputs:
            EditorNode("n", "action", inputs=("in", "in"))
        self.assertEqual(inputs.exception.kind, "port")
        with self.assertRaises(EditorDuplicateError):
            EditorNode("n", "action", outputs=(EditorPort("out"), EditorPort("out")))

    def test_invalid_port_entry_rejected(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", inputs=(42,))  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", inputs=({"label": "missing id"},))
        with self.assertRaises(EditorValidationError):
            EditorNode("n", "action", inputs=("",))

    def test_is_immutable_and_hashable(self) -> None:
        node = make_node()
        with self.assertRaises(FrozenInstanceError):
            node.label = "changed"  # type: ignore[misc]
        self.assertEqual(len({node, make_node()}), 1)

    def test_with_position_returns_new_node(self) -> None:
        node = make_node()
        moved = node.with_position(Point(99, 88))
        self.assertEqual(node.position, Point(10, 20))
        self.assertEqual(moved.position, Point(99, 88))
        self.assertIsNot(moved, node)


class EdgeAndGroupTests(unittest.TestCase):
    def test_edge_defaults_and_full_fields(self) -> None:
        default_edge = EditorEdge("e", "a", "b")
        self.assertEqual((default_edge.source_port, default_edge.target_port), ("out", "in"))
        self.assertEqual(default_edge.label, "")
        self.assertIsNone(default_edge.condition)
        edge = EditorEdge("e", "a", "b", "ok", "payload", "Success", "status == 200")
        self.assertEqual(edge.source_node, "a")
        self.assertEqual(edge.target_node, "b")
        self.assertEqual(edge.connection_key, ("a", "ok", "b", "payload"))
        self.assertEqual(edge.condition, "status == 200")

    def test_edge_rejects_invalid_identifiers_ports(self) -> None:
        for kwargs in (
            {"id": ""},
            {"source": ""},
            {"target": " "},
            {"source_port": ""},
            {"target_port": ""},
        ):
            values: dict[str, Any] = {"id": "e", "source": "a", "target": "b"}
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorEdge(**values)

    def test_edge_rejects_invalid_label_and_condition(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorEdge("e", "a", "b", label=1)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorEdge("e", "a", "b", condition=1)  # type: ignore[arg-type]

    def test_edge_is_immutable_and_hashable(self) -> None:
        edge = make_edge()
        with self.assertRaises(FrozenInstanceError):
            edge.label = "x"  # type: ignore[misc]
        self.assertEqual(len({edge, make_edge()}), 1)

    def test_group_defaults_and_full_fields(self) -> None:
        group = EditorGroup("g")
        self.assertEqual(group.label, "")
        self.assertEqual(group.node_ids, ())
        self.assertEqual(group.color, "#6366f1")
        self.assertFalse(group.collapsed)
        full = EditorGroup("g", "Group", ["a", "b"], "#ff0000", True)  # type: ignore[arg-type]
        self.assertEqual(full.node_ids, ("a", "b"))
        self.assertTrue(full.collapsed)

    def test_group_rejects_invalid_scalar_fields(self) -> None:
        for kwargs in (
            {"id": ""},
            {"label": 1},
            {"color": 1},
            {"collapsed": 1},
        ):
            values: dict[str, Any] = {"id": "g"}
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorGroup(**values)

    def test_group_rejects_invalid_node_ids_and_duplicates(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorGroup("g", node_ids="ab")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorGroup("g", node_ids=("a", ""))
        with self.assertRaises(EditorDuplicateError):
            EditorGroup("g", node_ids=("a", "a"))

    def test_group_is_immutable_and_hashable(self) -> None:
        group = EditorGroup("g", node_ids=("a",))
        with self.assertRaises(FrozenInstanceError):
            group.collapsed = True  # type: ignore[misc]
        self.assertEqual(len({group, EditorGroup("g", node_ids=("a",))}), 1)


class DocumentValidationTests(unittest.TestCase):
    def test_minimal_defaults_and_timestamps(self) -> None:
        document = EditorDocument("doc")
        self.assertEqual(document.name, "")
        self.assertEqual(document.version, 1)
        self.assertEqual(document.nodes, ())
        self.assertEqual(document.edges, ())
        self.assertEqual(document.groups, ())
        self.assertIsInstance(document.created, datetime)
        self.assertIsInstance(document.updated, datetime)
        self.assertEqual(document.created, document.updated)
        self.assertEqual(document.viewport, Viewport())

    def test_timestamps_accept_strings_and_naive_datetime(self) -> None:
        string_doc = EditorDocument(
            "doc",
            created="2026-01-02T03:04:05Z",
            updated="2026-01-02T04:05:06+00:00",
        )
        self.assertEqual(string_doc.created, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        naive_doc = EditorDocument("doc", created=datetime(2026, 1, 2, 3, 4, 5))
        self.assertEqual(naive_doc.created.tzinfo, timezone.utc)

    def test_single_timestamp_mirrors_to_both(self) -> None:
        created_only = EditorDocument("doc", created="2026-01-01T00:00:00Z")
        self.assertEqual(created_only.updated, created_only.created)
        updated_only = EditorDocument("doc", updated="2026-01-01T00:00:00Z")
        self.assertEqual(updated_only.created, updated_only.updated)

    def test_rejects_invalid_timestamps_and_ordering(self) -> None:
        for kwargs in (
            {"created": "not-a-time"},
            {"created": ""},
            {"created": 123},
            {"updated": "2020-01-01T00:00:00Z", "created": "2021-01-01T00:00:00Z"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorDocument("doc", **kwargs)

    def test_rejects_invalid_scalar_document_fields(self) -> None:
        for kwargs in (
            {"id": ""},
            {"id": "  "},
            {"name": 1},
            {"version": 0},
            {"version": True},
            {"version": "1"},
        ):
            values: dict[str, Any] = {"id": "doc"}
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    EditorDocument(**values)

    def test_rejects_invalid_collection_types(self) -> None:
        with self.assertRaises(EditorValidationError):
            EditorDocument("doc", nodes="bad")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorDocument("doc", nodes=[object()])  # type: ignore[list-item]
        with self.assertRaises(EditorValidationError):
            EditorDocument("doc", edges={})  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            EditorDocument("doc", groups=42)  # type: ignore[arg-type]

    def test_metadata_is_deep_copied_and_frozen(self) -> None:
        metadata = {"nested": {"items": [1, 2]}}
        document = make_document(metadata=metadata)
        metadata["nested"]["items"].append(3)
        self.assertEqual(document.metadata["nested"]["items"], (1, 2))
        with self.assertRaises(TypeError):
            document.metadata["x"] = 1  # type: ignore[index]

    def test_metadata_rejects_invalid_values(self) -> None:
        with self.assertRaises(EditorValidationError):
            make_document(metadata={"bad": float("nan")})
        with self.assertRaises(EditorValidationError):
            make_document(metadata={"bad": object()})

    def test_viewport_mapping_is_coerced(self) -> None:
        document = make_document(viewport={"pan": {"x": 1, "y": 2}, "zoom": 2})  # type: ignore[arg-type]
        self.assertEqual(document.viewport, Viewport(pan=Point(1, 2), zoom=2))
        with self.assertRaises(EditorValidationError):
            make_document(viewport={"zoom": 0})  # type: ignore[arg-type]

    def test_rejects_duplicate_node_ids(self) -> None:
        with self.assertRaises(EditorDuplicateError) as caught:
            make_document(nodes=(make_node("a"), make_node("a")))
        self.assertEqual(caught.exception.kind, "node")
        self.assertEqual((caught.exception.first_index, caught.exception.duplicate_index), (0, 1))

    def test_rejects_self_loop(self) -> None:
        with self.assertRaises(EditorValidationError) as caught:
            make_document(nodes=(make_node("a"),), edges=(make_edge("e", "a", "a"),))
        self.assertEqual(caught.exception.details["reason"], "self_loop")

    def test_rejects_missing_source_and_target_nodes(self) -> None:
        with self.assertRaises(EditorValidationError) as source:
            make_document(nodes=(make_node("b"),), edges=(make_edge("e", "a", "b"),))
        self.assertEqual(source.exception.details["reason"], "missing_source_node")
        with self.assertRaises(EditorValidationError) as target:
            make_document(nodes=(make_node("a"),), edges=(make_edge("e", "a", "b"),))
        self.assertEqual(target.exception.details["reason"], "missing_target_node")

    def test_rejects_missing_source_and_target_ports(self) -> None:
        with self.assertRaises(EditorValidationError) as source:
            make_document(
                nodes=(make_node("a", outputs=("other",)), make_node("b")),
                edges=(make_edge(),),
            )
        self.assertEqual(source.exception.details["reason"], "missing_source_port")
        with self.assertRaises(EditorValidationError) as target:
            make_document(
                nodes=(make_node("a"), make_node("b", inputs=("other",))),
                edges=(make_edge(),),
            )
        self.assertEqual(target.exception.details["reason"], "missing_target_port")

    def test_rejects_duplicate_edge_ids_and_connections(self) -> None:
        nodes = (make_node("a"), make_node("b"))
        with self.assertRaises(EditorDuplicateError) as edge_id:
            make_document(nodes=nodes, edges=(make_edge("e1"), make_edge("e1")))
        self.assertEqual(edge_id.exception.kind, "edge")
        with self.assertRaises(EditorDuplicateError) as connection:
            make_document(nodes=nodes, edges=(make_edge("e1"), make_edge("e2")))
        self.assertEqual(connection.exception.kind, "edge connection")

    def test_allows_parallel_edges_on_different_ports(self) -> None:
        nodes = (
            make_node("a", outputs=("out1", "out2")),
            make_node("b", inputs=("in1", "in2")),
        )
        edges = (
            make_edge("e1", "a", "b", source_port="out1", target_port="in1"),
            make_edge("e2", "a", "b", source_port="out2", target_port="in2"),
        )
        document = make_document(nodes=nodes, edges=edges)
        self.assertEqual(len(document.edges), 2)

    def test_rejects_duplicate_group_ids_and_missing_nodes(self) -> None:
        nodes = (make_node("a"),)
        with self.assertRaises(EditorDuplicateError):
            make_document(nodes=nodes, groups=(EditorGroup("g"), EditorGroup("g")))
        with self.assertRaises(EditorValidationError) as caught:
            make_document(nodes=nodes, groups=(EditorGroup("g", node_ids=("missing",)),))
        self.assertEqual(caught.exception.details["reason"], "missing_group_node")

    def test_is_immutable_and_hashable(self) -> None:
        document = make_document(nodes=(make_node(),), edges=(), groups=(EditorGroup("g", node_ids=("a",)),))
        with self.assertRaises(FrozenInstanceError):
            document.name = "changed"  # type: ignore[misc]
        self.assertEqual(len({document, make_document(nodes=(make_node(),), edges=(), groups=(EditorGroup("g", node_ids=("a",)),))}), 1)


class DocumentUpdateTests(unittest.TestCase):
    def test_with_node_adds_and_bumps_version(self) -> None:
        document = make_document(nodes=(make_node("a"),))
        updated = document.with_node(make_node("b"))
        self.assertEqual(updated.version, 2)
        self.assertEqual(tuple(node.id for node in updated.nodes), ("a", "b"))
        self.assertEqual(updated.created, document.created)
        self.assertGreaterEqual(updated.updated, document.updated)
        self.assertEqual(document.version, 1)

    def test_with_node_replaces_existing_in_place(self) -> None:
        document = make_document(nodes=(make_node("a"), make_node("b")))
        replacement = make_node("a", label="Replaced")
        updated = document.with_node(replacement)
        self.assertEqual(tuple(node.id for node in updated.nodes), ("a", "b"))
        self.assertEqual(updated.nodes[0].label, "Replaced")
        self.assertEqual(updated.version, 2)

    def test_with_node_rejects_wrong_type_and_broken_ports(self) -> None:
        document = make_document(nodes=(make_node("a"), make_node("b")), edges=(make_edge(),))
        with self.assertRaises(EditorValidationError):
            document.with_node("not-a-node")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            document.with_node(make_node("a", outputs=("other",)))

    def test_without_node_missing_raises_not_found(self) -> None:
        with self.assertRaises(EditorNotFoundError) as caught:
            make_document().without_node("missing")
        self.assertEqual(caught.exception.resource, "node")
        self.assertEqual(caught.exception.identifier, "missing")

    def test_without_node_cascades_edges_and_group_references(self) -> None:
        nodes = (make_node("a"), make_node("b"), make_node("c"))
        edges = (make_edge("e1", "a", "b"), make_edge("e2", "b", "c"), make_edge("e3", "a", "c"))
        groups = (EditorGroup("g1", node_ids=("a", "b")), EditorGroup("g2", node_ids=("c",)))
        document = make_document(nodes=nodes, edges=edges, groups=groups)
        updated = document.without_node("b")
        self.assertEqual(tuple(node.id for node in updated.nodes), ("a", "c"))
        self.assertEqual(tuple(edge.id for edge in updated.edges), ("e3",))
        self.assertEqual(updated.groups[0].node_ids, ("a",))
        self.assertEqual(updated.groups[1].node_ids, ("c",))
        self.assertEqual(updated.version, 2)
        self.assertEqual(len(document.nodes), 3)

    def test_without_node_can_leave_group_empty(self) -> None:
        document = make_document(nodes=(make_node("a"),), groups=(EditorGroup("g", node_ids=("a",)),))
        updated = document.without_node("a")
        self.assertEqual(updated.groups[0].node_ids, ())
        self.assertEqual(updated.nodes, ())

    def test_move_node_moves_and_bumps_version(self) -> None:
        document = make_document(nodes=(make_node("a"), make_node("b")))
        moved = document.move_node("a", Point(100, 200))
        self.assertEqual(moved.nodes[0].position, Point(100, 200))
        self.assertEqual(moved.nodes[1].position, Point(10, 20))
        self.assertEqual(moved.version, 2)
        self.assertEqual(document.nodes[0].position, Point(10, 20))

    def test_move_node_accepts_tuple_and_rejects_invalid(self) -> None:
        document = make_document(nodes=(make_node("a"),))
        moved = document.move_node("a", (5, 6))  # type: ignore[arg-type]
        self.assertEqual(moved.nodes[0].position, Point(5, 6))
        with self.assertRaises(EditorValidationError):
            document.move_node("a", Point(float("nan"), 0))

    def test_move_node_missing_raises_not_found(self) -> None:
        with self.assertRaises(EditorNotFoundError):
            make_document().move_node("a", Point(0, 0))

    def test_with_edge_add_and_replace(self) -> None:
        document = make_document(nodes=(make_node("a"), make_node("b")))
        added = document.with_edge(make_edge())
        self.assertEqual((added.version, len(added.edges)), (2, 1))
        replaced = added.with_edge(make_edge(label="Renamed"))
        self.assertEqual((replaced.version, len(replaced.edges)), (3, 1))
        self.assertEqual(replaced.edges[0].label, "Renamed")
        with self.assertRaises(EditorValidationError):
            document.with_edge("bad")  # type: ignore[arg-type]

    def test_without_edge_and_missing_error(self) -> None:
        document = make_document(nodes=(make_node("a"), make_node("b")), edges=(make_edge(),))
        removed = document.without_edge("e1")
        self.assertEqual(removed.edges, ())
        self.assertEqual(removed.version, 2)
        with self.assertRaises(EditorNotFoundError):
            document.without_edge("missing")

    def test_with_group_replace_and_without_group(self) -> None:
        document = make_document(nodes=(make_node("a"),))
        added = document.with_group(EditorGroup("g", node_ids=("a",)))
        replaced = added.with_group(EditorGroup("g", label="Renamed", node_ids=("a",)))
        self.assertEqual(len(replaced.groups), 1)
        self.assertEqual(replaced.groups[0].label, "Renamed")
        removed = replaced.without_group("g")
        self.assertEqual(removed.groups, ())
        with self.assertRaises(EditorNotFoundError):
            document.without_group("g")
        with self.assertRaises(EditorValidationError):
            document.with_group("g")  # type: ignore[arg-type]

    def test_with_viewport_name_and_metadata(self) -> None:
        document = make_document()
        spatial = document.with_viewport(Viewport(zoom=2))
        rimmed = spatial.with_name("Renamed")
        rimmed = rimmed.with_metadata({"tags": ["new"]})
        self.assertEqual(spatial.viewport.zoom, 2)
        self.assertEqual(rimmed.name, "Renamed")
        self.assertEqual(rimmed.metadata["tags"], ("new",))
        self.assertEqual(rimmed.version, 4)
        with self.assertRaises(EditorValidationError):
            document.with_viewport({"zoom": 2})  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            document.with_metadata([])  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            document.with_name(1)  # type: ignore[arg-type]

    def test_to_dict_delegates_to_serialization(self) -> None:
        payload = make_document(nodes=(make_node(),)).to_dict()
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["id"], "doc")


if __name__ == "__main__":
    unittest.main()

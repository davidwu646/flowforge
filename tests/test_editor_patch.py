"""Tests for structured editor document patches."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from flowforge.editor import (
    ConfigChange,
    DocumentPatch,
    EdgeChange,
    EditorDocument,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorOperationError,
    EditorPatchConflictError,
    FieldChange,
    GroupChange,
    NodeChange,
    PATCH_SCHEMA_VERSION,
    Point,
    Size,
    Viewport,
    apply_patch,
    diff,
    diff_documents,
    invert_patch,
)

CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
UPDATED = datetime(2026, 1, 2, 4, 5, 6, tzinfo=timezone.utc)
TARGET_UPDATED = datetime(2026, 1, 3, 5, 6, 7, tzinfo=timezone.utc)


def make_node(node_id: str = "a", **overrides: Any) -> EditorNode:
    values: dict[str, Any] = {
        "type": "action",
        "label": node_id,
        "position": Point(0, 0),
        "size": Size(200, 80),
        "config": {"keep": 1, "change": "old", "remove": True},
        "inputs": ("in",),
        "outputs": ("out",),
    }
    values.update(overrides)
    return EditorNode(id=node_id, **values)


def make_edge(
    edge_id: str = "e1", source: str = "a", target: str = "b", **overrides: Any
) -> EditorEdge:
    values: dict[str, Any] = {"source_port": "out", "target_port": "in"}
    values.update(overrides)
    return EditorEdge(id=edge_id, source=source, target=target, **values)


def make_group(
    group_id: str = "g1", node_ids: tuple[str, ...] = ("a", "b"), **overrides: Any
) -> EditorGroup:
    values: dict[str, Any] = {"label": "Group", "node_ids": node_ids}
    values.update(overrides)
    return EditorGroup(id=group_id, **values)


def make_document(
    *,
    version: int = 1,
    nodes: tuple[EditorNode, ...] | None = None,
    edges: tuple[EditorEdge, ...] | None = None,
    groups: tuple[EditorGroup, ...] | None = None,
    **overrides: Any,
) -> EditorDocument:
    if nodes is None:
        nodes = (make_node("a"), make_node("b", position=Point(100, 0)))
    if edges is None:
        edges = (make_edge("e1", "a", "b"),)
    if groups is None:
        groups = (make_group("g1", ("a", "b")),)
    values: dict[str, Any] = {
        "id": "doc",
        "name": "Patch",
        "version": version,
        "nodes": nodes,
        "edges": edges,
        "groups": groups,
        "viewport": Viewport(pan=Point(10, 20), zoom=1.5, width=800, height=600),
        "metadata": {"author": "FlowForge", "remove": True, "change": "old"},
        "created": CREATED,
        "updated": UPDATED,
    }
    values.update(overrides)
    return EditorDocument(**values)


def full_state(document: EditorDocument) -> tuple[Any, ...]:
    return (
        document.id,
        document.name,
        document.version,
        document.nodes,
        document.edges,
        document.groups,
        document.viewport,
        dict(document.metadata),
        document.created,
        document.updated,
    )


def matching_orders(document: EditorDocument) -> dict[str, Any]:
    orders = tuple(node.id for node in document.nodes)
    edge_orders = tuple(edge.id for edge in document.edges)
    group_orders = tuple(group.id for group in document.groups)
    return {
        "node_order": orders,
        "edge_order": edge_orders,
        "group_order": group_orders,
        "base_node_order": orders,
        "base_edge_order": edge_orders,
        "base_group_order": group_orders,
    }


def make_patch(document: EditorDocument, **changes: Any) -> DocumentPatch:
    payload: dict[str, Any] = {
        "document_id": document.id,
        "base_version": document.version,
        "target_version": document.version + 1,
        **matching_orders(document),
    }
    payload.update(changes)
    return DocumentPatch(**payload)


class ChangeModelTestCase(unittest.TestCase):
    def assert_operation_error(self, callable_: Any, operation: str | None = None) -> EditorOperationError:
        with self.assertRaises(EditorOperationError) as caught:
            callable_()
        if operation is not None:
            self.assertEqual(caught.exception.operation, operation)
        return caught.exception


class FieldChangeTests(ChangeModelTestCase):
    def test_defaults_path_and_roundtrip(self) -> None:
        change = FieldChange("label", "old", "new")
        self.assertEqual(change.change_type, "changed")
        self.assertEqual(change.path, "label")
        payload = change.to_dict()
        self.assertEqual(payload, {"field": "label", "change_type": "changed", "before": "old", "after": "new"})
        self.assertEqual(FieldChange.from_dict(payload), change)

    def test_inverted_swaps_values_and_entity_change_type(self) -> None:
        self.assertEqual(
            FieldChange("name", "a", "b", "changed").inverted(),
            FieldChange("name", "b", "a", "changed"),
        )
        self.assertEqual(
            FieldChange("meta", None, 1, "added").inverted(),
            FieldChange("meta", 1, None, "removed"),
        )
        self.assertEqual(
            FieldChange("meta", 1, None, "removed").inverted(),
            FieldChange("meta", None, 1, "added"),
        )

    def test_validation_errors(self) -> None:
        for args in (("", None, None), ("x", None, None, "bogus")):
            with self.subTest(args=args):
                self.assert_operation_error(lambda args=args: FieldChange(*args))

    def test_from_dict_rejects_non_mapping_and_missing_field(self) -> None:
        self.assert_operation_error(lambda: FieldChange.from_dict(None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: FieldChange.from_dict({}))


class ChangeCollectionTests(ChangeModelTestCase):
    def test_config_change_inversion_and_roundtrip(self) -> None:
        added = ConfigChange("key", "added", None, {"value": 1})
        self.assertEqual(added.inverted(), ConfigChange("key", "removed", {"value": 1}, None))
        self.assertEqual(ConfigChange.from_dict(added.to_dict()), added)
        self.assertEqual(ConfigChange("key", "changed", 1, 2).inverted(), ConfigChange("key", "changed", 2, 1))

    def test_config_change_validation(self) -> None:
        for args in (("", "changed"), ("key", "bogus")):
            with self.subTest(args=args):
                self.assert_operation_error(lambda args=args: ConfigChange(*args))
        self.assert_operation_error(lambda: ConfigChange.from_dict({"key": "x"}))

    def test_node_change_position_inversion_and_roundtrip(self) -> None:
        change = NodeChange(
            "a",
            (FieldChange("label", "old", "new"),),
            Point(1, 2),
            Point(3, 4),
            (ConfigChange("config", "changed", 1, 2),),
        )
        self.assertTrue(change.has_position_change)
        self.assertEqual(change.inverted().position_before, Point(3, 4))
        self.assertEqual(change.inverted().position_after, Point(1, 2))
        self.assertEqual(NodeChange.from_dict(change.to_dict()), change)
        self.assertEqual(change.to_dict()["position"], {"before": {"x": 1.0, "y": 2.0}, "after": {"x": 3.0, "y": 4.0}})

    def test_node_change_without_position_roundtrip(self) -> None:
        change = NodeChange("a", (FieldChange("disabled", False, True),))
        payload = change.to_dict()
        self.assertIsNone(payload["position"])
        self.assertFalse(change.has_position_change)
        self.assertEqual(NodeChange.from_dict(payload), change)

    def test_node_change_invalid_payloads(self) -> None:
        self.assert_operation_error(lambda: NodeChange(""))
        self.assert_operation_error(lambda: NodeChange("a", None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: NodeChange("a", (), config_changes=1))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: NodeChange.from_dict({}))
        self.assert_operation_error(lambda: NodeChange.from_dict({"node_id": "a", "fields": None}))
        self.assert_operation_error(lambda: NodeChange.from_dict({"node_id": "a", "config": "bad"}))
        self.assert_operation_error(lambda: NodeChange.from_dict({"node_id": "a", "position": {"before": {"x": 1, "y": 2}}}))
        self.assert_operation_error(lambda: NodeChange.from_dict({"node_id": "a", "position": {"before": {"x": "bad", "y": 2}, "after": {"x": 1, "y": 2}}}))

    def test_edge_change_inversion_roundtrip_and_validation(self) -> None:
        change = EdgeChange("e1", (FieldChange("label", "old", "new"),))
        self.assertEqual(change.inverted(), EdgeChange("e1", (FieldChange("label", "new", "old"),)))
        self.assertEqual(EdgeChange.from_dict(change.to_dict()), change)
        self.assert_operation_error(lambda: EdgeChange(""))
        self.assert_operation_error(lambda: EdgeChange("e1", None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: EdgeChange.from_dict(None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: EdgeChange.from_dict({"edge_id": "e1", "fields": None}))

    def test_group_change_inversion_roundtrip_and_validation(self) -> None:
        change = GroupChange("g1", (FieldChange("collapsed", False, True),))
        self.assertEqual(change.inverted(), GroupChange("g1", (FieldChange("collapsed", True, False),)))
        self.assertEqual(GroupChange.from_dict(change.to_dict()), change)
        self.assert_operation_error(lambda: GroupChange(""))
        self.assert_operation_error(lambda: GroupChange("g1", 1))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: GroupChange.from_dict({}))
        self.assert_operation_error(lambda: GroupChange.from_dict({"group_id": "g1", "fields": "bad"}))


class DocumentPatchModelTests(ChangeModelTestCase):
    def test_versions_aliases_and_empty_state(self) -> None:
        patch = DocumentPatch("doc", 1, 2)
        self.assertEqual(patch.before_version, 1)
        self.assertEqual(patch.after_version, 2)
        self.assertTrue(patch.is_empty)
        self.assertFalse(patch.has_changes)
        self.assertEqual(patch.schema_version, PATCH_SCHEMA_VERSION)

    def test_constructor_validation(self) -> None:
        for args in (("", 1, 2), ("doc", 0, 2), ("doc", 1, 0), ("doc", True, 2), ("doc", 1, "2")):
            with self.subTest(args=args):
                self.assert_operation_error(lambda args=args: DocumentPatch(*args))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: DocumentPatch("doc", 1, 2, added_nodes=None))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: DocumentPatch("doc", 1, 2, metadata_changes=3))  # type: ignore[arg-type]

    def test_constructor_normalizes_iterables_to_tuples(self) -> None:
        patch = DocumentPatch(
            "doc",
            1,
            2,
            added_nodes=[make_node("a")],  # type: ignore[arg-type]
            node_order=["a"],  # type: ignore[arg-type]
        )
        self.assertIsInstance(patch.added_nodes, tuple)
        self.assertIsInstance(patch.node_order, tuple)

    def test_summary_empty_patch(self) -> None:
        summary = DocumentPatch("doc", 1, 1).summary()
        self.assertEqual(
            summary,
            {
                "document_id": "doc",
                "base_version": 1,
                "target_version": 1,
                "has_changes": False,
                "nodes": {"added": 0, "removed": 0, "changed": 0},
                "edges": {"added": 0, "removed": 0, "changed": 0},
                "groups": {"added": 0, "removed": 0, "changed": 0},
                "document_changes": 0,
                "total": 0,
            },
        )

    def test_summary_mixed_counts(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="Patched",
            nodes=(
                make_node("a", label="A", config={"keep": 1, "change": "new"}),
                make_node("c", position=Point(200, 0)),
            ),
            edges=(make_edge("e2", "a", "c"),),
            groups=(make_group("g1", ("a", "c"), label="Changed"), make_group("g2", ("a",))),
            viewport=Viewport(zoom=2, width=1024, height=768),
            metadata={"author": "Updated", "remove": True, "change": "old"},
            updated=TARGET_UPDATED,
        )
        summary = diff_documents(before, after).summary()
        self.assertEqual(summary["nodes"], {"added": 1, "removed": 1, "changed": 1})
        self.assertEqual(summary["edges"], {"added": 1, "removed": 1, "changed": 0})
        self.assertEqual(summary["groups"], {"added": 1, "removed": 0, "changed": 1})
        self.assertEqual(summary["document_changes"], 3)
        self.assertEqual(summary["total"], 10)
        self.assertTrue(summary["has_changes"])

    def test_order_only_patch_is_not_empty(self) -> None:
        before = make_document()
        after = make_document(version=2, nodes=(before.nodes[1], before.nodes[0]))
        patch = diff_documents(before, after)
        self.assertTrue(patch.has_changes)
        self.assertFalse(patch.is_empty)
        self.assertEqual(patch.node_order, ("b", "a"))
        self.assertEqual(patch.base_node_order, ("a", "b"))
        self.assertEqual(patch.summary()["document_changes"], 1)
        self.assertEqual(patch.summary()["total"], 1)

    def test_to_dict_and_from_dict_roundtrip(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="Patched",
            nodes=(
                make_node("a", label="A", position=Point(25, 35), config={"keep": 1, "new": [1, 2]}),
                make_node("c"),
            ),
            edges=(make_edge("e2", "a", "c", label="new"),),
            groups=(make_group("g1", ("a", "c"), collapsed=True),),
            viewport=Viewport(pan=Point(5, 6), zoom=2, width=1024, height=768),
            metadata={"author": "FlowForge", "added": [1, 2]},
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        payload = patch.to_dict()
        self.assertEqual(payload["schema_version"], PATCH_SCHEMA_VERSION)
        self.assertEqual(payload["base_created"], "2026-01-02T03:04:05Z")
        self.assertEqual(payload["target_updated"], "2026-01-03T05:06:07Z")
        self.assertEqual(DocumentPatch.from_dict(payload), patch)

    def test_from_dict_schema_and_required_fields(self) -> None:
        valid = {"document_id": "doc", "base_version": 1, "target_version": 2}
        self.assertEqual(DocumentPatch.from_dict(valid), DocumentPatch("doc", 1, 2))
        for schema in (2, 0, True, "1"):
            with self.subTest(schema=schema):
                self.assert_operation_error(lambda schema=schema: DocumentPatch.from_dict({**valid, "schema_version": schema}))
        for payload in (None, {}, {"document_id": ""}):
            with self.subTest(payload=payload):
                self.assert_operation_error(lambda payload=payload: DocumentPatch.from_dict(payload))  # type: ignore[arg-type]

    def test_from_dict_rejects_malformed_sequences(self) -> None:
        payload = {"document_id": "doc", "base_version": 1, "target_version": 2}
        for field in ("added_nodes", "removed_nodes", "changed_nodes", "added_edges", "changed_edges", "added_groups", "changed_groups", "node_order", "metadata_changes"):
            for value in (None, 3):
                with self.subTest(field=field, value=value):
                    self.assert_operation_error(lambda field=field, value=value: DocumentPatch.from_dict({**payload, field: value}))
            with self.subTest(field=field, value="bad"):
                self.assert_operation_error(lambda field=field: DocumentPatch.from_dict({**payload, field: "bad"}))


class DiffDocumentsTests(ChangeModelTestCase):
    def test_empty_diff_has_no_changes_and_preserves_orders(self) -> None:
        document = make_document()
        patch = diff_documents(document, document)
        self.assertTrue(patch.is_empty)
        self.assertFalse(patch.has_changes)
        self.assertEqual(patch.base_version, document.version)
        self.assertEqual(patch.target_version, document.version)
        self.assertEqual(patch.node_order, ("a", "b"))
        self.assertEqual(patch.edge_order, ("e1",))
        self.assertEqual(patch.group_order, ("g1",))
        self.assertEqual(apply_patch(document, patch), document)

    def test_diff_alias_matches_diff_documents(self) -> None:
        before = make_document()
        after = before.with_node(make_node("a", label="A"))
        self.assertEqual(diff(before, after), diff_documents(before, after))

    def test_diff_rejects_wrong_document_and_id_mismatch(self) -> None:
        before = make_document()
        self.assert_operation_error(lambda: diff_documents(None, before))  # type: ignore[arg-type]
        with self.assertRaises(EditorPatchConflictError) as caught:
            diff_documents(before, EditorDocument("other", version=1))
        self.assertEqual(caught.exception.details["reason"], "document_id_mismatch")

    def test_diff_added_node_edge_group_and_apply_roundtrip(self) -> None:
        before = make_document(nodes=(make_node("a"),), edges=(), groups=())
        after = make_document(
            version=2,
            nodes=(make_node("a"), make_node("b"), make_node("c")),
            edges=(make_edge("e1", "a", "b"), make_edge("e2", "b", "c")),
            groups=(make_group("g1", ("a", "b")), make_group("g2", ("b", "c"))),
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        self.assertEqual(tuple(node.id for node in patch.added_nodes), ("b", "c"))
        self.assertEqual(tuple(edge.id for edge in patch.added_edges), ("e1", "e2"))
        self.assertEqual(tuple(group.id for group in patch.added_groups), ("g1", "g2"))
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_removed_node_cascades_edges_and_group_membership(self) -> None:
        before = make_document()
        after = before.without_node("b")
        patch = diff_documents(before, after)
        self.assertEqual(tuple(node.id for node in patch.removed_nodes), ("b",))
        self.assertEqual(tuple(edge.id for edge in patch.removed_edges), ("e1",))
        self.assertEqual(len(patch.changed_groups), 1)
        self.assertEqual(patch.changed_groups[0].group_id, "g1")
        self.assertEqual(patch.changed_groups[0].changes[0].after, ["a"])
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_node_position_change(self) -> None:
        before = make_document()
        after = before.with_node(make_node("a", position=Point(44, 55)))
        patch = diff_documents(before, after)
        self.assertEqual(len(patch.changed_nodes), 1)
        change = patch.changed_nodes[0]
        self.assertTrue(change.has_position_change)
        self.assertEqual(change.position_before, Point(0, 0))
        self.assertEqual(change.position_after, Point(44, 55))
        self.assertEqual(change.config_changes, ())
        self.assertEqual(change.changes, ())
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_node_config_key_level_changes(self) -> None:
        before = make_document()
        after = before.with_node(
            make_node("a", config={"keep": 1, "change": "new", "added": [1, 2]})
        )
        patch = diff_documents(before, after)
        change = patch.changed_nodes[0]
        changes = {item.key: item for item in change.config_changes}
        self.assertEqual(set(changes), {"change", "remove", "added"})
        self.assertEqual(changes["change"].change_type, "changed")
        self.assertEqual((changes["change"].before, changes["change"].after), ("old", "new"))
        self.assertEqual(changes["remove"].change_type, "removed")
        self.assertEqual(changes["remove"].before, True)
        self.assertEqual(changes["added"].change_type, "added")
        self.assertEqual(changes["added"].after, [1, 2])
        self.assertEqual(change.changes, ())
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_node_scalar_geometry_and_port_fields(self) -> None:
        before = make_document()
        changed = EditorNode(
            "a",
            type="action/http",
            label="Changed",
            position=Point(0, 0),
            size=Size(300, 120),
            config=before.nodes[0].config,
            inputs=("in", {"id": "extra", "label": "Extra", "required": True}),
            outputs=("out", "error"),
            disabled=True,
            notes="note",
        )
        after = before.with_node(changed)
        patch = diff_documents(before, after)
        fields = {item.field for item in patch.changed_nodes[0].changes}
        self.assertEqual(fields, {"type", "label", "size", "inputs", "outputs", "disabled", "notes"})
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_edge_fields(self) -> None:
        before = make_document()
        after = before.with_edge(make_edge("e1", "a", "b", label="Send", condition="ok"))
        patch = diff_documents(before, after)
        self.assertEqual(len(patch.changed_edges), 1)
        fields = {item.field for item in patch.changed_edges[0].changes}
        self.assertEqual(fields, {"label", "condition"})
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_group_fields(self) -> None:
        before = make_document()
        after = before.with_group(
            make_group("g1", ("a",), label="Renamed", color="#ff0000", collapsed=True)
        )
        patch = diff_documents(before, after)
        self.assertEqual(len(patch.changed_groups), 1)
        fields = {item.field for item in patch.changed_groups[0].changes}
        self.assertEqual(fields, {"label", "node_ids", "color", "collapsed"})
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_document_name_viewport_and_metadata(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="Renamed",
            viewport=Viewport(pan=Point(5, 6), zoom=2, width=1024, height=768),
            metadata={"author": "FlowForge", "change": "new", "added": [1]},
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        self.assertIsNotNone(patch.name_change)
        self.assertIsNotNone(patch.viewport_change)
        metadata = {item.field: item for item in patch.metadata_changes}
        self.assertEqual(metadata["change"].change_type, "changed")
        self.assertEqual(metadata["remove"].change_type, "removed")
        self.assertEqual(metadata["added"].change_type, "added")
        self.assertEqual(apply_patch(before, patch), after)

    def test_diff_reordered_nodes_only_applies_roundtrip(self) -> None:
        before = make_document()
        after = make_document(version=2, nodes=(before.nodes[1], before.nodes[0]), updated=TARGET_UPDATED)
        patch = diff_documents(before, after)
        self.assertTrue(patch.has_changes)
        self.assertEqual(patch.added_nodes, ())
        self.assertEqual(patch.changed_nodes, ())
        self.assertEqual(apply_patch(before, patch), after)


class ApplyPatchTests(ChangeModelTestCase):
    def test_apply_mixed_patch_matches_after_exactly(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="Mixed",
            nodes=(
                make_node("a", label="A", position=Point(20, 30), config={"keep": 1, "new": True}),
                make_node("c", position=Point(200, 300)),
            ),
            edges=(make_edge("e2", "a", "c", label="new"),),
            groups=(make_group("g1", ("a", "c"), collapsed=True), make_group("g2", ("a",))),
            viewport=Viewport(pan=Point(1, 2), zoom=2, width=1024, height=768),
            metadata={"author": "FlowForge", "added": {"x": 1}},
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        self.assertEqual(full_state(apply_patch(before, patch)), full_state(after))

    def test_apply_conflicting_version_raises_conflict(self) -> None:
        before = make_document()
        patch = diff_documents(before, before.with_node(make_node("a", label="A")))
        current = before.with_name("Other")
        with self.assertRaises(EditorPatchConflictError) as caught:
            apply_patch(current, patch)
        self.assertEqual(caught.exception.expected_version, 1)
        self.assertEqual(caught.exception.actual_version, current.version)
        self.assertEqual(caught.exception.details["reason"], "document_mismatch")

    def test_apply_conflicting_document_id_raises_conflict(self) -> None:
        before = make_document()
        patch = diff_documents(before, before.with_node(make_node("a", label="A")))
        current = EditorDocument("other", version=1)
        with self.assertRaises(EditorPatchConflictError) as caught:
            apply_patch(current, patch)
        self.assertEqual(caught.exception.details["expected_document_id"], "doc")
        self.assertEqual(caught.exception.details["actual_document_id"], "other")

    def test_apply_rejects_wrong_document_and_patch_types(self) -> None:
        document = make_document()
        patch = diff_documents(document, document)
        self.assert_operation_error(lambda: apply_patch(None, patch))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: apply_patch(document, {}))  # type: ignore[arg-type]

    def test_apply_entity_removal_and_addition_errors(self) -> None:
        document = make_document()
        orders = matching_orders(document)
        cases = (
            make_patch(document, removed_nodes=(make_node("missing"),)),
            make_patch(document, added_nodes=(make_node("a"),)),
            make_patch(document, removed_edges=(make_edge("missing"),)),
            make_patch(document, added_edges=(make_edge("e1"),)),
            make_patch(document, removed_groups=(make_group("missing"),)),
            make_patch(document, added_groups=(make_group("g1"),)),
        )
        for patch in cases:
            with self.subTest(patch=patch.summary()):
                self.assert_operation_error(lambda patch=patch: apply_patch(document, patch), "apply_patch")
        self.assertEqual(orders["node_order"], ("a", "b"))

    def test_apply_missing_change_targets_raise(self) -> None:
        document = make_document()
        cases = (
            make_patch(document, changed_nodes=(NodeChange("missing", (FieldChange("label", "a", "b"),)),)),
            make_patch(document, changed_edges=(EdgeChange("missing", (FieldChange("label", "a", "b"),)),)),
            make_patch(document, changed_groups=(GroupChange("missing", (FieldChange("label", "a", "b"),)),)),
        )
        for patch in cases:
            with self.subTest(patch=patch.summary()):
                self.assert_operation_error(lambda patch=patch: apply_patch(document, patch), "apply_patch")

    def test_apply_unknown_or_invalid_node_fields_raise_operation_error(self) -> None:
        document = make_document()
        patches = (
            make_patch(document, changed_nodes=(NodeChange("a", (FieldChange("bogus", "x", "y"),)),)),
            make_patch(document, changed_nodes=(NodeChange("a", (FieldChange("size", document.nodes[0].size.to_dict(), {"width": "bad", "height": 80}),)),)),
            make_patch(document, changed_nodes=(NodeChange("a", (), config_changes=(ConfigChange("bad", "changed", None, object()),)),)),
        )
        for patch in patches:
            with self.subTest(patch=patch):
                self.assert_operation_error(lambda patch=patch: apply_patch(document, patch), "apply_patch")

    def test_apply_unknown_edge_and_group_fields_raise_operation_error(self) -> None:
        document = make_document()
        patches = (
            make_patch(document, changed_edges=(EdgeChange("e1", (FieldChange("bogus", "x", "y"),)),)),
            make_patch(document, changed_groups=(GroupChange("g1", (FieldChange("bogus", "x", "y"),)),)),
        )
        for patch in patches:
            with self.subTest(patch=patch):
                self.assert_operation_error(lambda patch=patch: apply_patch(document, patch), "apply_patch")

    def test_apply_invalid_viewport_change_is_wrapped(self) -> None:
        document = make_document()
        patch = make_patch(
            document,
            viewport_change=FieldChange("viewport", document.viewport.to_dict(), {"zoom": 0}),
        )
        self.assert_operation_error(lambda: apply_patch(document, patch), "apply_patch")

    def test_apply_order_mismatch_raises(self) -> None:
        document = make_document()
        patch = DocumentPatch(
            "doc",
            1,
            2,
            node_order=("a",),
            edge_order=("e1",),
            group_order=("g1",),
        )
        self.assert_operation_error(lambda: apply_patch(document, patch), "apply_patch")

    def test_apply_invalid_resulting_document_is_wrapped(self) -> None:
        document = make_document()
        patch = DocumentPatch(
            "doc",
            1,
            2,
            added_nodes=(make_node("c"),),
            added_edges=(make_edge("e2", "b", "c", source_port="missing"),),
            node_order=("a", "b", "c"),
            edge_order=("e1", "e2"),
            group_order=("g1",),
        )
        self.assert_operation_error(lambda: apply_patch(document, patch), "apply_patch")


class InvertPatchTests(ChangeModelTestCase):
    def test_invert_swaps_versions_entities_and_fields(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="After",
            nodes=(make_node("a", position=Point(8, 9), config={"keep": 1, "new": True}), make_node("c")),
            edges=(make_edge("e2", "a", "c"),),
            groups=(make_group("g1", ("a", "c")),),
            viewport=Viewport(zoom=2, width=1024, height=768),
            metadata={"author": "FlowForge", "added": 1},
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        inverse = invert_patch(patch)
        self.assertEqual(inverse.base_version, after.version)
        self.assertEqual(inverse.target_version, before.version)
        self.assertEqual(inverse.added_nodes, patch.removed_nodes)
        self.assertEqual(inverse.removed_nodes, patch.added_nodes)
        self.assertEqual(inverse.added_edges, patch.removed_edges)
        self.assertEqual(inverse.removed_edges, patch.added_edges)
        self.assertEqual(inverse.node_order, tuple(node.id for node in before.nodes))
        self.assertEqual(inverse.base_node_order, tuple(node.id for node in after.nodes))

    def test_apply_then_inverse_restores_base_exactly(self) -> None:
        before = make_document()
        after = make_document(
            version=2,
            name="After",
            nodes=(make_node("a", label="A", position=Point(4, 5), config={"new": 2}), make_node("c")),
            edges=(make_edge("e2", "a", "c", label="new"),),
            groups=(make_group("g1", ("a", "c")), make_group("g2", ("a",))),
            viewport=Viewport(pan=Point(7, 8), zoom=2, width=1024, height=768),
            metadata={"author": "FlowForge", "added": 1},
            updated=TARGET_UPDATED,
        )
        patch = diff_documents(before, after)
        patched = apply_patch(before, patch)
        inverse = invert_patch(patch, patched)
        restored = apply_patch(patched, inverse)
        self.assertEqual(full_state(restored), full_state(before))

    def test_invert_of_empty_patch_is_empty(self) -> None:
        document = make_document()
        patch = diff_documents(document, document)
        inverse = invert_patch(patch, document)
        self.assertTrue(inverse.is_empty)
        self.assertEqual(apply_patch(document, inverse), document)

    def test_invert_roundtrip_and_serialization(self) -> None:
        before = make_document()
        after = before.with_node(make_node("a", label="A", position=Point(12, 13), config={"new": 1}))
        after = after.with_edge(make_edge("e1", "a", "b", label="Changed"))
        patch = diff_documents(before, after)
        inverse = invert_patch(patch, after)
        self.assertEqual(DocumentPatch.from_dict(patch.to_dict()), patch)
        self.assertEqual(DocumentPatch.from_dict(inverse.to_dict()), inverse)
        self.assertEqual(invert_patch(inverse), patch)

    def test_invert_with_mismatched_document_raises_conflict(self) -> None:
        before = make_document()
        after = before.with_node(make_node("a", label="A"))
        patch = diff_documents(before, after)
        with self.assertRaises(EditorPatchConflictError) as caught:
            invert_patch(patch, before)
        self.assertEqual(caught.exception.expected_version, after.version)
        self.assertEqual(caught.exception.actual_version, before.version)

    def test_invert_rejects_wrong_patch_and_document_types(self) -> None:
        patch = diff_documents(make_document(), make_document())
        self.assert_operation_error(lambda: invert_patch({}))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: invert_patch(patch, "bad"))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

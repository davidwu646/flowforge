"""Tests for editor document serialization, compatibility, and content hashing."""

from __future__ import annotations

import copy
import json
import re
import unittest
from datetime import datetime, timezone
from typing import Any

from flowforge.editor import (
    SCHEMA_VERSION,
    EditorDocument,
    EditorDuplicateError,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorPort,
    EditorSerializationError,
    Point,
    Size,
    Viewport,
    document_from_dict,
    document_hash,
    document_to_dict,
    dumps,
    loads,
)

CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
UPDATED = datetime(2026, 1, 2, 4, 5, 6, tzinfo=timezone.utc)


def make_document() -> EditorDocument:
    nodes = (
        EditorNode(
            id="start",
            type="trigger/manual",
            label="Start",
            position=Point(10, 20),
            size=Size(180, 72),
            config={"nested": {"items": [1, 2]}, "enabled": True},
            inputs=(),
            outputs=(EditorPort("out", "Output", "object"),),
            notes="manual entry",
        ),
        EditorNode(
            id="notify",
            type="action/notify",
            label="Notify",
            position=Point(300, 120),
            size=Size(200, 80),
            config={"channel": "ops"},
            inputs=(EditorPort("in", "Input", "object", True),),
            outputs=(),
            disabled=True,
        ),
    )
    edge = EditorEdge(
        id="e1",
        source="start",
        source_port="out",
        target="notify",
        target_port="in",
        label="Send",
        condition="status == 'ok'",
    )
    group = EditorGroup(
        id="g1",
        label="Flow",
        node_ids=("start", "notify"),
        color="#123456",
        collapsed=True,
    )
    return EditorDocument(
        id="doc-1",
        name="Serialization Doc",
        version=3,
        nodes=nodes,
        edges=(edge,),
        groups=(group,),
        viewport=Viewport(pan=Point(12, 34), zoom=1.5, width=1280, height=720),
        metadata={"标签": "中文", "tags": ["a", "b"]},
        created=CREATED,
        updated=UPDATED,
    )


def make_payload() -> dict[str, Any]:
    return document_to_dict(make_document())


class DocumentDictTests(unittest.TestCase):
    def test_document_to_dict_top_level(self) -> None:
        payload = make_payload()
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)
        self.assertEqual(payload["id"], "doc-1")
        self.assertEqual(payload["version"], 3)
        self.assertEqual(len(payload["nodes"]), 2)
        self.assertEqual(len(payload["edges"]), 1)
        self.assertEqual(len(payload["groups"]), 1)
        self.assertEqual(payload["created"], "2026-01-02T03:04:05Z")
        self.assertEqual(payload["updated"], "2026-01-02T04:05:06Z")

    def test_document_to_dict_geometry_and_ports(self) -> None:
        payload = make_payload()
        node = payload["nodes"][0]
        self.assertEqual(node["position"], {"x": 10.0, "y": 20.0})
        self.assertEqual(node["size"], {"width": 180.0, "height": 72.0})
        self.assertEqual(
            node["outputs"],
            [{"id": "out", "label": "Output", "type": "object", "required": False}],
        )
        self.assertEqual(
            payload["viewport"],
            {"pan": {"x": 12.0, "y": 34.0}, "zoom": 1.5, "width": 1280.0, "height": 720.0},
        )

    def test_document_to_dict_thaws_config_and_metadata(self) -> None:
        document = make_document()
        payload = document_to_dict(document)
        node = payload["nodes"][0]
        self.assertIsInstance(node["config"], dict)
        self.assertIsInstance(node["config"]["nested"], dict)
        self.assertIsInstance(node["config"]["nested"]["items"], list)
        node["config"]["nested"]["items"].append(99)
        self.assertEqual(document.nodes[0].config["nested"]["items"], (1, 2))

    def test_document_to_dict_rejects_wrong_type(self) -> None:
        for value in (None, {"id": "doc"}, []):
            with self.subTest(value=value):
                with self.assertRaises(EditorSerializationError) as caught:
                    document_to_dict(value)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, "$")


class DocumentFromDictTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        document = make_document()
        self.assertEqual(document_from_dict(document_to_dict(document)), document)

    def test_ignores_unknown_top_level_fields(self) -> None:
        payload = make_payload()
        payload["future_feature"] = {"anything": [1, 2, 3]}
        self.assertEqual(document_from_dict(payload), make_document())

    def test_ignores_unknown_nested_fields(self) -> None:
        payload = make_payload()
        payload["nodes"][0]["future"] = True
        payload["nodes"][0]["position"]["z"] = 0
        payload["nodes"][0]["outputs"][0]["future"] = "ignored"
        payload["edges"][0]["future"] = 1
        payload["groups"][0]["future"] = 2
        payload["viewport"]["future"] = 3
        self.assertEqual(document_from_dict(payload), make_document())

    def test_missing_optional_document_fields(self) -> None:
        document = document_from_dict({"id": "minimal"})
        self.assertEqual(document.name, "")
        self.assertEqual(document.version, 1)
        self.assertEqual(document.nodes, ())
        self.assertEqual(document.edges, ())
        self.assertEqual(document.groups, ())
        self.assertEqual(document.viewport, Viewport())
        self.assertEqual(dict(document.metadata), {})
        self.assertIsInstance(document.created, datetime)
        self.assertEqual(document.created, document.updated)

    def test_missing_optional_node_fields(self) -> None:
        document = document_from_dict({"id": "doc", "nodes": [{"id": "n", "type": "action"}]})
        node = document.nodes[0]
        self.assertEqual(node.label, "")
        self.assertEqual(node.position, Point(0, 0))
        self.assertEqual(node.size, Size(200, 80))
        self.assertEqual(dict(node.config), {})
        self.assertEqual(node.inputs, ())
        self.assertEqual(node.outputs, ())
        self.assertFalse(node.disabled)
        self.assertEqual(node.notes, "")

    def test_missing_optional_edge_fields(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [
                {"id": "a", "type": "action", "outputs": ["out"]},
                {"id": "b", "type": "action", "inputs": ["in"]},
            ],
            "edges": [{"id": "e", "source": "a", "target": "b"}],
        }
        edge = document_from_dict(payload).edges[0]
        self.assertEqual((edge.source_port, edge.target_port), ("out", "in"))
        self.assertEqual(edge.label, "")
        self.assertIsNone(edge.condition)

    def test_missing_optional_group_fields(self) -> None:
        document = document_from_dict({"id": "doc", "groups": [{"id": "g"}]})
        group = document.groups[0]
        self.assertEqual(group.label, "")
        self.assertEqual(group.node_ids, ())
        self.assertEqual(group.color, "#6366f1")
        self.assertFalse(group.collapsed)

    def test_missing_optional_viewport_fields(self) -> None:
        document = document_from_dict({"id": "doc", "viewport": {}})
        self.assertEqual(document.viewport, Viewport())
        partial = document_from_dict({"id": "doc", "viewport": {"zoom": 2}})
        self.assertEqual(partial.viewport, Viewport(zoom=2))

    def test_accepts_string_ports_and_ignores_unknown_port_fields(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [
                {"id": "a", "type": "action", "outputs": ["out"]},
                {
                    "id": "b",
                    "type": "action",
                    "inputs": [{"id": "in", "label": "In", "future": 1}],
                },
            ],
            "edges": [{"id": "e", "source": "a", "target": "b"}],
        }
        document = document_from_dict(payload)
        self.assertEqual(document.nodes[0].outputs, (EditorPort("out"),))
        self.assertEqual(document.nodes[1].inputs, (EditorPort("in", "In"),))

    def test_schema_version_missing_defaults_to_current(self) -> None:
        payload = make_payload()
        del payload["schema_version"]
        self.assertEqual(document_from_dict(payload), make_document())

    def test_schema_version_invalid_or_unsupported(self) -> None:
        for value, path in (("1", "schema_version"), (0, "schema_version"), (2, "schema_version")):
            payload = make_payload()
            payload["schema_version"] = value
            with self.subTest(value=value):
                with self.assertRaises(EditorSerializationError) as caught:
                    document_from_dict(payload)
                self.assertEqual(caught.exception.path, path)

    def test_duplicate_nodes_preserve_duplicate_error(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [
                {"id": "a", "type": "action"},
                {"id": "a", "type": "action"},
            ],
        }
        with self.assertRaises(EditorDuplicateError):
            document_from_dict(payload)


class SerializationPathErrorTests(unittest.TestCase):
    def assert_path_error(self, payload: Any, expected_path: str) -> EditorSerializationError:
        with self.assertRaises(EditorSerializationError) as caught:
            document_from_dict(payload)
        self.assertEqual(caught.exception.path, expected_path)
        self.assertIn(expected_path, str(caught.exception))
        return caught.exception

    def test_root_non_mapping_path(self) -> None:
        for value in ([], "doc", 1):
            with self.subTest(value=value):
                self.assert_path_error(value, "$")

    def test_nodes_wrong_type_path(self) -> None:
        self.assert_path_error({"id": "doc", "nodes": "bad"}, "nodes")

    def test_node_entry_non_mapping_path(self) -> None:
        self.assert_path_error({"id": "doc", "nodes": ["bad"]}, "nodes[0]")

    def test_missing_node_id_and_type_paths(self) -> None:
        self.assert_path_error({"id": "doc", "nodes": [{"type": "action"}]}, "nodes[0].id")
        self.assert_path_error({"id": "doc", "nodes": [{"id": "a"}]}, "nodes[0].type")

    def test_position_non_mapping_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "nodes": [{"id": "a", "type": "action", "position": []}]},
            "nodes[0].position",
        )

    def test_position_x_invalid_type_path(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [
                {"id": "a", "type": "action"},
                {"id": "b", "type": "action"},
                {"id": "c", "type": "action", "position": {"x": "bad", "y": 1}},
            ],
        }
        self.assert_path_error(payload, "nodes[2].position.x")

    def test_position_nonfinite_path(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [{"id": "a", "type": "action", "position": {"x": float("nan"), "y": 0}}],
        }
        self.assert_path_error(payload, "nodes[0].position.x")

    def test_size_negative_path(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [{"id": "a", "type": "action", "size": {"width": -1, "height": 10}}],
        }
        self.assert_path_error(payload, "nodes[0].size.width")

    def test_config_non_mapping_and_nested_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "nodes": [{"id": "a", "type": "action", "config": []}]},
            "nodes[0].config",
        )
        self.assert_path_error(
            {
                "id": "doc",
                "nodes": [
                    {"id": "a", "type": "action", "config": {"retries": object()}}
                ],
            },
            "nodes[0].config.retries",
        )

    def test_config_non_string_key_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "nodes": [{"id": "a", "type": "action", "config": {1: 2}}]},
            "nodes[0].config",
        )

    def test_metadata_invalid_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "metadata": {"tags": ["ok", object()]}},
            "metadata.tags[1]",
        )

    def test_inputs_wrong_type_and_port_id_paths(self) -> None:
        self.assert_path_error(
            {"id": "doc", "nodes": [{"id": "a", "type": "action", "inputs": "in"}]},
            "nodes[0].inputs",
        )
        self.assert_path_error(
            {
                "id": "doc",
                "nodes": [{"id": "a", "type": "action", "inputs": [{"id": 1}]}],
            },
            "nodes[0].inputs[0].id",
        )

    def test_disabled_invalid_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "nodes": [{"id": "a", "type": "action", "disabled": "yes"}]},
            "nodes[0].disabled",
        )

    def test_edge_condition_invalid_path(self) -> None:
        payload = {
            "id": "doc",
            "nodes": [
                {"id": "a", "type": "action", "outputs": ["out"]},
                {"id": "b", "type": "action", "inputs": ["in"]},
            ],
            "edges": [{"id": "e", "source": "a", "target": "b", "condition": 42}],
        }
        self.assert_path_error(payload, "edges[0].condition")

    def test_group_node_ids_invalid_path(self) -> None:
        payload = {"id": "doc", "groups": [{"id": "g", "node_ids": [123]}]}
        self.assert_path_error(payload, "groups[0].node_ids[0]")

    def test_viewport_invalid_zoom_path(self) -> None:
        self.assert_path_error(
            {"id": "doc", "viewport": {"zoom": 0}},
            "viewport.zoom",
        )

    def test_timestamp_invalid_type_and_string_paths(self) -> None:
        self.assert_path_error({"id": "doc", "created": 123}, "created")
        self.assert_path_error({"id": "doc", "updated": "bad-time"}, "updated")

    def test_error_payload_contains_path_and_code(self) -> None:
        error = self.assert_path_error({"id": "doc", "nodes": 1}, "nodes")
        payload = error.to_dict()
        self.assertEqual(payload["code"], "EDITOR_SERIALIZATION_ERROR")
        self.assertEqual(payload["details"]["path"], "nodes")


class JsonTests(unittest.TestCase):
    def test_dumps_sorted_keys_and_unicode(self) -> None:
        document = make_document()
        text = dumps(document)
        self.assertEqual(text, json.dumps(document_to_dict(document), sort_keys=True, ensure_ascii=False))
        self.assertIn("中文", text)
        self.assertNotIn("\\u4e2d", text)
        self.assertLess(text.index('"created"'), text.index('"edges"'))

    def test_dumps_loads_roundtrip(self) -> None:
        document = make_document()
        self.assertEqual(loads(dumps(document)), document)

    def test_loads_accepts_utf8_bytes(self) -> None:
        document = make_document()
        self.assertEqual(loads(dumps(document).encode("utf-8")), document)

    def test_loads_rejects_invalid_utf8(self) -> None:
        with self.assertRaises(EditorSerializationError) as caught:
            loads(b"\xff\xfe")
        self.assertEqual(caught.exception.path, "$")

    def test_loads_rejects_invalid_json(self) -> None:
        with self.assertRaises(EditorSerializationError) as caught:
            loads("{not valid json")
        self.assertEqual(caught.exception.path, "$")
        self.assertIn("lineno", caught.exception.details)

    def test_loads_rejects_non_text(self) -> None:
        with self.assertRaises(EditorSerializationError):
            loads({"id": "doc"})  # type: ignore[arg-type]

    def test_loads_rejects_nan_and_infinity_constants(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                with self.assertRaises(EditorSerializationError):
                    loads('{"id": "doc", "metadata": {"x": ' + constant + "}}")


class HashTests(unittest.TestCase):
    def test_document_hash_format_and_stability(self) -> None:
        document = make_document()
        first = document_hash(document)
        second = document_hash(document)
        self.assertRegex(first, re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(first, second)

    def test_document_hash_stable_across_roundtrip(self) -> None:
        document = make_document()
        restored = loads(dumps(document))
        self.assertEqual(document_hash(restored), document_hash(document))

    def test_document_hash_ignores_mapping_key_order(self) -> None:
        first = make_payload()
        second = copy.deepcopy(first)
        second["metadata"] = {"tags": ["a", "b"], "标签": "中文"}
        first["metadata"] = {"标签": "中文", "tags": ["a", "b"]}
        self.assertEqual(document_hash(first), document_hash(second))

    def test_document_hash_accepts_dict_payload(self) -> None:
        document = make_document()
        self.assertEqual(document_hash(document_to_dict(document)), document_hash(document))

    def test_document_hash_changes_with_content_and_version(self) -> None:
        document = make_document()
        payload = document_to_dict(document)
        payload["metadata"]["tags"] = ["changed"]
        self.assertNotEqual(document_hash(payload), document_hash(document))
        changed = document.with_name("Renamed")
        self.assertNotEqual(document_hash(changed), document_hash(document))

    def test_document_hash_rejects_invalid_inputs(self) -> None:
        for value in (None, [], "doc", 1):
            with self.subTest(value=value):
                with self.assertRaises(EditorSerializationError):
                    document_hash(value)  # type: ignore[arg-type]
        with self.assertRaises(EditorSerializationError):
            document_hash({"value": float("nan")})


if __name__ == "__main__":
    unittest.main()

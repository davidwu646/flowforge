"""Standard-library tests for workflow version history and rollback."""

from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import FrozenInstanceError
from typing import Any

from flowforge import (
    EdgeDefinition,
    InMemoryWorkflowVersionStore,
    NodeDefinition,
    NodeType,
    VersioningError,
    VersionNotFoundError,
    WorkflowDefinition,
    WorkflowVersion,
    WorkflowVersionStore,
    workflow_content_sha256,
)


def node(node_id: str = "node-a", *, config: dict[str, Any] | None = None) -> NodeDefinition:
    return NodeDefinition(
        id=node_id,
        type=NodeType.ACTION,
        name=node_id,
        config={} if config is None else config,
    )


def flow(
    *,
    workflow_id: str = "orders",
    name: str = "Orders",
    version: str = "1",
    nodes: list[NodeDefinition] | None = None,
    edges: list[EdgeDefinition] | None = None,
) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name=name,
        version=version,
        nodes=tuple([node()] if nodes is None else nodes),
        edges=tuple(edges or ()),
    )


class VersioningTests(unittest.TestCase):
    def test_save_generates_version_and_canonical_sha256(self) -> None:
        store = InMemoryWorkflowVersionStore()
        workflow = flow(nodes=[node(config={"z": 2, "a": 1})])
        canonical = json.dumps(
            workflow.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        record = store.save(workflow)

        self.assertIsInstance(record, WorkflowVersion)
        self.assertEqual((record.workflow_id, record.version, record.version_number), ("orders", 1, 1))
        self.assertEqual((record.content_sha256, record.sha256), (expected, expected))
        self.assertEqual(workflow_content_sha256(workflow), expected)
        with self.assertRaises(FrozenInstanceError):
            record.version = 2  # type: ignore[misc]

    def test_sequential_saves_increment_and_hash_ignores_key_order(self) -> None:
        store = InMemoryWorkflowVersionStore()
        first = store.save(flow(nodes=[node(config={"a": 1, "b": 2})]))
        second = store.save(flow(nodes=[node(config={"b": 2, "a": 1})]))
        third = store.save(flow(nodes=[node(config={"a": 1, "b": 3})]))

        self.assertEqual((first.version, second.version, third.version), (1, 2, 3))
        self.assertEqual(first.content_sha256, second.content_sha256)
        self.assertNotEqual(second.content_sha256, third.content_sha256)

    def test_histories_are_isolated_and_returned_as_copies(self) -> None:
        store = InMemoryWorkflowVersionStore()
        first = store.save(flow())
        store.save(flow(workflow_id="billing"))
        second = store.save(flow(name="Orders v2"))

        history = store.history("orders")
        history.clear()

        self.assertEqual(store.history("orders"), [first, second])
        self.assertEqual(store.list_versions("orders"), [first, second])
        self.assertEqual([r.version for r in store.history("billing")], [1])
        self.assertEqual(store.history("missing"), [])

    def test_get_latest_and_get_version_lookup(self) -> None:
        store = InMemoryWorkflowVersionStore()
        first = store.save(flow())
        second = store.save(flow(name="Orders v2"))

        self.assertEqual(store.get("orders", 1), first)
        self.assertEqual(store.get("orders", 2), second)
        self.assertEqual(store.latest("orders"), second)
        self.assertIsNone(store.get("orders", 0))
        self.assertIsNone(store.get("orders", 3))
        self.assertIsNone(store.get("orders", True))
        self.assertIsNone(store.get("missing", 1))
        self.assertIsNone(store.latest("missing"))
        with self.assertRaises(VersionNotFoundError) as caught:
            store.get_version("orders", 9)
        self.assertEqual(caught.exception.code, "VERSION_NOT_FOUND")
        self.assertEqual(
            (caught.exception.workflow_id, caught.exception.version), ("orders", 9)
        )

    def test_rollback_appends_new_version_without_mutating_history(self) -> None:
        store = InMemoryWorkflowVersionStore()
        original = flow(name="Original", nodes=[node(config={"x": 1})])
        v1 = store.save(original)
        v2 = store.save(flow(name="Changed", nodes=[node(config={"x": 2})]))
        v3 = store.save(flow(name="Latest", nodes=[node(config={"x": 3})]))

        restored = store.rollback("orders", 1)

        self.assertEqual(restored.version, 4)
        self.assertEqual(restored.workflow, original)
        self.assertEqual(restored.content_sha256, v1.content_sha256)
        self.assertEqual([r.version for r in store.history("orders")], [1, 2, 3, 4])
        self.assertEqual(
            [store.get("orders", 1), store.get("orders", 2), store.get("orders", 3)],
            [v1, v2, v3],
        )
        self.assertEqual(store.save(flow(name="After rollback")).version, 5)

    def test_rollback_rejects_missing_versions(self) -> None:
        store = InMemoryWorkflowVersionStore()
        store.save(flow())
        for workflow_id, version in (("orders", 0), ("orders", 2), ("missing", 1)):
            with self.subTest(workflow_id=workflow_id, version=version):
                with self.assertRaises(VersionNotFoundError):
                    store.rollback(workflow_id, version)

    def test_diff_links_any_two_versions_in_either_direction(self) -> None:
        store = InMemoryWorkflowVersionStore()
        store.save(flow(name="Orders v1", version="1", nodes=[node("node-a", config={"retries": 1})]))
        store.save(
            flow(
                name="Orders v2",
                version="2",
                nodes=[node("node-a", config={"retries": 2}), node("node-b")],
                edges=[EdgeDefinition("node-a", "node-b")],
            )
        )

        forward = store.diff("orders", 1, 2)
        reverse = store.diff("orders", 2, 1)

        self.assertEqual(forward.metadata_changes[0].after, "Orders v2")
        self.assertEqual([n.id for n in forward.added_nodes], ["node-b"])
        self.assertEqual((forward.added_edges[0].source, forward.added_edges[0].target), ("node-a", "node-b"))
        self.assertEqual(forward.changed_nodes[0].changes[0].path, "config.retries")
        self.assertEqual([n.id for n in reverse.removed_nodes], ["node-b"])
        self.assertEqual(reverse.added_nodes, ())
        self.assertFalse(store.diff("orders", 1, 1).has_changes)

    def test_diff_rejects_missing_versions(self) -> None:
        store = InMemoryWorkflowVersionStore()
        store.save(flow())

        for versions in ((1, 2), (2, 1), (1, 1)):
            with self.subTest(versions=versions):
                with self.assertRaises(VersionNotFoundError):
                    store.diff("missing", *versions)
        with self.assertRaises(VersionNotFoundError):
            store.diff("orders", 1, 2)

    def test_protocol_json_and_invalid_input(self) -> None:
        store = InMemoryWorkflowVersionStore()
        record = store.save(flow(nodes=[node(config={"password": "secret"})]))

        self.assertIsInstance(store, WorkflowVersionStore)
        payload = record.to_dict()
        json.dumps(payload)
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["content_sha256"], record.content_sha256)
        with self.assertRaises(VersioningError) as caught:
            store.save({"id": "orders"})  # type: ignore[arg-type]
        self.assertEqual(caught.exception.code, "VERSIONING_ERROR")
        with self.assertRaises(VersioningError):
            workflow_content_sha256(object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

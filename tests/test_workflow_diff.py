"""Standard-library tests for structured workflow diffs and redaction."""

from __future__ import annotations

import json
import unittest
from dataclasses import FrozenInstanceError
from typing import Any

from flowforge import (
    EdgeDefinition,
    FieldChange,
    NodeChange,
    NodeDefinition,
    NodeDiff,
    NodeType,
    WorkflowDefinition,
    WorkflowDiffError,
    diff_workflow,
    diff_workflows,
    format_workflow_diff,
    is_sensitive_key,
)


def node(
    node_id: str,
    *,
    kind: NodeType = NodeType.ACTION,
    name: str | None = None,
    config: dict[str, Any] | None = None,
) -> NodeDefinition:
    return NodeDefinition(
        id=node_id,
        type=kind,
        name=node_id if name is None else name,
        config={} if config is None else config,
    )


def flow(
    nodes: list[NodeDefinition] | None = None,
    edges: list[EdgeDefinition] | None = None,
    *,
    workflow_id: str = "orders",
    name: str = "Orders",
    version: str = "1",
    description: str = "",
) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name=name,
        nodes=tuple(nodes or ()),
        edges=tuple(edges or ()),
        version=version,
        description=description,
    )


class WorkflowDiffTests(unittest.TestCase):
    def test_identical_workflows_have_no_changes_and_are_frozen(self) -> None:
        workflow = flow([node("node-a", config={"retries": 2})])
        diff = diff_workflows(workflow, workflow)

        self.assertFalse(diff.has_changes)
        self.assertTrue(diff.is_empty)
        self.assertFalse(diff.to_dict()["has_changes"])
        self.assertIn("No changes.", diff.to_text())
        with self.assertRaises(FrozenInstanceError):
            diff.before_id = "changed"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            FieldChange("name", "changed", "a", "b").path = "x"  # type: ignore[misc]

    def test_metadata_and_node_field_changes(self) -> None:
        before = flow(
            [node("a", name="Old", config={"retries": 2, "nested": {"timeout": 5}})],
            name="Old Flow",
            version="1",
        )
        after = flow(
            [
                node(
                    "a",
                    kind=NodeType.CONDITION,
                    name="New",
                    config={"enabled": True, "retries": 2, "nested": {"timeout": 10}},
                )
            ],
            name="New Flow",
            version="2",
        )

        diff = diff_workflows(before, after)
        payload = diff.to_dict()
        json.dumps(payload)

        self.assertEqual([c.path for c in diff.metadata_changes], ["name", "version"])
        self.assertEqual(diff.metadata, diff.metadata_changes)
        self.assertEqual(
            [c.path for c in diff.changed_nodes[0].changes],
            ["type", "name", "config.enabled", "config.nested.timeout"],
        )
        self.assertEqual(diff.changed_nodes[0].changes[0].before, "action")
        self.assertEqual(payload["metadata_changes"][0]["after"], "New Flow")
        self.assertIn("Metadata:", diff.to_text())
        self.assertIn("~ config.nested.timeout: 5 -> 10", diff.to_text())

    def test_added_and_removed_nodes_are_sorted_and_redacted(self) -> None:
        before = flow(
            [node("zeta", config={"password": "removed-secret"}), node("alpha")]
        )
        after = flow(
            [node("delta"), node("beta", config={"api_key": "added-secret"})]
        )

        diff = diff_workflows(before, after)
        rendered = json.dumps(diff.to_dict()) + diff.to_text()

        self.assertEqual([n.id for n in diff.added_nodes], ["beta", "delta"])
        self.assertEqual([n.id for n in diff.removed_nodes], ["alpha", "zeta"])
        self.assertEqual(diff.added_nodes[0].config["api_key"], "***")
        self.assertEqual(diff.removed_nodes[1].config["password"], "***")
        self.assertNotIn("added-secret", rendered)
        self.assertNotIn("removed-secret", rendered)
        self.assertIn("+ beta (action)", diff.to_text())
        self.assertIn("- zeta (action)", diff.to_text())

    def test_nested_list_changes_use_index_paths(self) -> None:
        before = flow([node("a", config={"items": [{"name": "a", "count": 1}, {"name": "b"}]})])
        after = flow(
            [node("a", config={"items": [{"name": "a", "count": 2}, {"name": "b"}, {"name": "c"}]})]
        )
        shorter = flow([node("a", config={"items": [{"name": "a", "count": 2}]})])

        grown = diff_workflows(before, after).changed_nodes[0].changes
        shrunk = diff_workflows(after, shorter).changed_nodes[0].changes

        self.assertEqual(
            [(c.path, c.change_type) for c in grown],
            [("config.items[0].count", "changed"), ("config.items[2].name", "added")],
        )
        self.assertEqual((grown[0].before, grown[0].after), (1, 2))
        self.assertEqual(grown[1].after, "c")
        self.assertEqual(
            [(c.path, c.change_type) for c in shrunk],
            [("config.items[1].name", "removed"), ("config.items[2].name", "removed")],
        )
        self.assertEqual((shrunk[0].before, shrunk[0].after), ("b", None))

    def test_sensitive_values_are_redacted_across_nested_structures(self) -> None:
        def workflow(password: str, key: str, token: str, public: str, refresh: str | None = None) -> WorkflowDefinition:
            config: dict[str, Any] = {
                "transport": {
                    "password": password,
                    "headers": {"X-Api-Key": key},
                    "list": [{"token": token}],
                },
                "public_key": public,
                "monkey": "banana",
            }
            if refresh is not None:
                config["refresh_token"] = refresh
            return flow([node("a", config=config)])

        diff = diff_workflows(
            workflow("old-pass", "old-key", "old-token", "public-old"),
            workflow("new-pass", "new-key", "new-token", "public-new", "new-refresh"),
        )
        changes = {c.path: c for c in diff.changed_nodes[0].changes}
        combined = json.dumps(diff.to_dict()) + diff.to_text()

        for path in (
            "config.transport.password",
            "config.transport.headers.X-Api-Key",
            "config.transport.list[0].token",
            "config.refresh_token",
        ):
            self.assertEqual(changes[path].after, "***")
        self.assertEqual(changes["config.public_key"].after, "public-new")
        self.assertNotIn("config.monkey", changes)
        for secret in ("old-pass", "new-pass", "old-key", "new-key", "old-token", "new-token", "new-refresh"):
            self.assertNotIn(secret, combined)

    def test_sensitive_key_detection_handles_common_variants(self) -> None:
        for key in (
            "password", "db_password", "clientSecret", "x-api-key", "api_key",
            "access_token", "refreshToken", "Authorization", "private_key",
            "credentials", "cookie", "key",
        ):
            with self.subTest(key=key):
                self.assertTrue(is_sensitive_key(key))
        for key in ("monkey", "public_key", "sort_key", "author", "username", "timeout"):
            with self.subTest(key=key):
                self.assertFalse(is_sensitive_key(key))

    def test_added_and_removed_edges_are_sorted(self) -> None:
        nodes = [node(name) for name in ("a", "b", "c", "d")]
        before = flow(nodes, [EdgeDefinition("a", "b"), EdgeDefinition("a", "c"), EdgeDefinition("b", "d")])
        after = flow(
            nodes,
            [EdgeDefinition("a", "b"), EdgeDefinition("b", "c"), EdgeDefinition("b", "d"), EdgeDefinition("c", "d")],
        )

        diff = diff_workflows(before, after)
        payload = diff.to_dict()

        self.assertEqual([(e.source, e.target) for e in diff.added_edges], [("b", "c"), ("c", "d")])
        self.assertEqual([(e.source, e.target) for e in diff.removed_edges], [("a", "c")])
        self.assertEqual(payload["added_edges"][0], {"source": "b", "target": "c"})
        self.assertIn("Edges:", diff.to_text())
        self.assertEqual(str(diff), diff.to_text())
        self.assertEqual(diff.render_text(), diff.to_text())

    def test_redaction_can_be_disabled_and_aliases_are_exported(self) -> None:
        before = flow([node("a", config={"token": "old"})])
        after = flow([node("a", config={"token": "new"})])

        change = diff_workflows(before, after, redact_sensitive=False).changed_nodes[0].changes[0]

        self.assertEqual((change.before, change.after), ("old", "new"))
        self.assertIs(diff_workflow, diff_workflows)
        self.assertIs(NodeDiff, NodeChange)

    def test_invalid_inputs_raise_workflow_diff_error(self) -> None:
        workflow = flow()
        with self.assertRaises(WorkflowDiffError) as caught:
            diff_workflows("invalid", workflow)  # type: ignore[arg-type]
        self.assertEqual(caught.exception.code, "WORKFLOW_DIFF_ERROR")
        self.assertEqual(caught.exception.details["before_type"], "str")
        with self.assertRaises(WorkflowDiffError):
            format_workflow_diff(object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

"""Standard-library tests for the switch multi-way branch node."""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from flowforge import (
    EdgeDefinition,
    ExecutionContext,
    HandlerRegistry,
    NodeConfigError,
    NodeDefinition,
    NodeResult,
    NodeType,
    RunStatus,
    WorkflowDefinition,
    WorkflowRunner,
    find_node_spec,
    register_builtin_nodes,
    switch,
)


def make_context(
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="route", type="condition", config=dict(config))
    workflow = WorkflowDefinition(id="switch-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        idempotency_key="switch-flow:run-1:route",
    )


CASES = [
    {
        "name": "vip",
        "conditions": [{"field": "tier", "operator": "eq", "value": "gold"}],
    },
    {
        "name": "big_order",
        "conditions": [{"field": "amount", "operator": "gte", "value": 1000}],
    },
]


class SwitchNodeTests(unittest.TestCase):
    def test_first_matching_case_wins_and_data_is_copied(self) -> None:
        source = {"tier": "gold", "amount": 5000, "tags": ["a"]}
        result = switch(
            make_context(
                {"kind": "switch", "cases": CASES},
                node_inputs={"start": source},
            )
        )
        assert isinstance(result, dict)
        self.assertEqual(result["branch"], "vip")
        self.assertTrue(result["matched"])
        self.assertEqual(result["case_index"], 0)
        result["data"]["tags"].append("b")
        self.assertEqual(source["tags"], ["a"])

    def test_second_case_default_and_no_match(self) -> None:
        second = switch(
            make_context(
                {"kind": "switch", "cases": CASES},
                node_inputs={"start": {"tier": "silver", "amount": 1500}},
            )
        )
        assert isinstance(second, dict)
        self.assertEqual((second["branch"], second["case_index"]), ("big_order", 1))

        defaulted = switch(
            make_context(
                {"kind": "switch", "cases": CASES, "default": "standard"},
                node_inputs={"start": {"tier": "silver", "amount": 10}},
            )
        )
        assert isinstance(defaulted, dict)
        self.assertEqual(defaulted["branch"], "standard")
        self.assertFalse(defaulted["matched"])
        self.assertIsNone(defaulted["case_index"])

        unmatched = switch(
            make_context(
                {"kind": "switch", "cases": CASES},
                node_inputs={"start": {"tier": "silver", "amount": 10}},
            )
        )
        assert isinstance(unmatched, dict)
        self.assertIsNone(unmatched["branch"])
        self.assertFalse(unmatched["matched"])

    def test_match_any_per_case_and_skip_on_no_match(self) -> None:
        result = switch(
            make_context(
                {
                    "kind": "switch",
                    "cases": [
                        {
                            "name": "either",
                            "match": "any",
                            "conditions": [
                                {"field": "a", "operator": "eq", "value": 1},
                                {"field": "b", "operator": "eq", "value": 2},
                            ],
                        }
                    ],
                },
                node_inputs={"start": {"a": 0, "b": 2}},
            )
        )
        assert isinstance(result, dict)
        self.assertEqual(result["branch"], "either")

        skipped = switch(
            make_context(
                {"kind": "switch", "cases": CASES, "skip_on_no_match": True},
                node_inputs={"start": {"tier": "silver", "amount": 1}},
            )
        )
        self.assertIsInstance(skipped, NodeResult)
        assert isinstance(skipped, NodeResult)
        self.assertTrue(skipped.skipped)
        self.assertEqual(skipped.skip_reason, "switch_no_match")

    def test_invalid_configuration_is_rejected(self) -> None:
        bad_configs = [
            {"kind": "switch", "cases": []},
            {"kind": "switch", "cases": [{"name": "1bad", "conditions": [{}]}]},
            {
                "kind": "switch",
                "cases": [
                    {"name": "dup", "conditions": [{"field": "a"}]},
                    {"name": "dup", "conditions": [{"field": "b"}]},
                ],
            },
            {"kind": "switch", "cases": [{"name": "empty", "conditions": []}]},
            {"kind": "switch", "cases": CASES, "default": "vip"},
            {"kind": "switch", "cases": CASES, "match": "sometimes"},
            {
                "kind": "switch",
                "cases": [
                    {
                        "name": "bad_op",
                        "conditions": [
                            {"field": "a", "operator": "eval", "value": 1}
                        ],
                    }
                ],
            },
        ]
        for config in bad_configs:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    switch(
                        make_context(config, node_inputs={"start": {"a": 1}})
                    )

    def test_registered_in_catalog_and_gates_downstream_via_if(self) -> None:
        registry = register_builtin_nodes(HandlerRegistry())
        self.assertIn("switch", registry.registered_kinds[NodeType.CONDITION])
        spec = find_node_spec("condition", "switch")
        self.assertIsNotNone(spec)

        workflow = WorkflowDefinition(
            id="gated-flow",
            nodes=(
                NodeDefinition(
                    id="start", type="trigger", config={"kind": "manual"}
                ),
                NodeDefinition(
                    id="route",
                    type="condition",
                    config={
                        "kind": "switch",
                        "source": "{{node_inputs.start}}",
                        "cases": CASES,
                        "default": "standard",
                    },
                ),
                NodeDefinition(
                    id="vip_only",
                    type="condition",
                    config={
                        "kind": "if",
                        "source": "{{node_inputs.route}}",
                        "field": "branch",
                        "operator": "eq",
                        "value": "vip",
                    },
                ),
                NodeDefinition(
                    id="after",
                    type="action",
                    config={"kind": "set_fields", "fields": {"done": True}},
                ),
            ),
            edges=(
                EdgeDefinition(source="start", target="route"),
                EdgeDefinition(source="route", target="vip_only"),
                EdgeDefinition(source="vip_only", target="after"),
            ),
        )
        run = WorkflowRunner(registry).run(
            workflow, {"tier": "silver", "amount": 10}
        )
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.outputs["route"]["branch"], "standard")
        self.assertEqual(run.node_runs["vip_only"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["after"].status, RunStatus.SKIPPED)


if __name__ == "__main__":
    unittest.main()

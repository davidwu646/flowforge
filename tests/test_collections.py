"""Standard-library tests for collection transformation nodes."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from typing import Any

from flowforge import (
    MAX_COLLECTION_ROWS,
    ExecutionContext,
    HandlerRegistry,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    WorkflowDefinition,
    dedupe_rows,
    filter_rows,
    find_node_spec,
    group_aggregate,
    node_catalog,
    register_builtin_nodes,
    sort_rows,
)


def make_context(
    kind: str,
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(
        id="node",
        type="action",
        config={"kind": kind, **dict(config)},
    )
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        idempotency_key="test-flow:run-1:node",
    )


class CollectionRegistrationTests(unittest.TestCase):
    def test_collection_nodes_are_registered_and_in_catalog(self) -> None:
        registry = register_builtin_nodes(HandlerRegistry())
        action_kinds = set(registry.registered_kinds[NodeType.ACTION])
        expected = {"filter_rows", "sort_rows", "group_aggregate", "dedupe_rows"}
        self.assertTrue(expected.issubset(action_kinds))

        for kind in expected:
            with self.subTest(kind=kind):
                spec = find_node_spec("action", kind)
                self.assertIsNotNone(spec)
                assert spec is not None
                entry = spec.to_dict()
                self.assertEqual(entry["key"], f"action.{kind}")
                self.assertEqual(entry["node_type"], "action")
                self.assertEqual(entry["config_schema"]["type"], "object")
                self.assertIn("source", entry["config_schema"]["required"])
                json.dumps(entry)

        self.assertGreaterEqual(len(node_catalog()), 14)


class FilterRowsTests(unittest.TestCase):
    def test_filter_rows_all_any_paths_and_missing_fields(self) -> None:
        rows = [
            {
                "id": 1,
                "user": {"age": 30},
                "tags": ["vip", "new"],
                "note": "hello",
            },
            {
                "id": 2,
                "user": {"age": 17},
                "tags": [],
                "note": None,
            },
            {
                "id": 3,
                "user": {"age": 40},
                "note": "world",
            },
        ]
        all_result = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": "{{inputs.rows}}",
                    "conditions": [
                        {"field": "user.age", "operator": "gte", "value": 18},
                        {"field": "tags", "operator": "contains", "value": "vip"},
                        {"field": "note", "operator": "exists"},
                    ],
                },
                inputs={"rows": rows},
            )
        )
        self.assertEqual(all_result["count"], 1)
        self.assertEqual([row["id"] for row in all_result["rows"]], [1])

        any_result = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": rows,
                    "match": "any",
                    "conditions": [
                        {"field": "user.age", "operator": "lt", "value": 18},
                        {"field": "tags", "operator": "exists"},
                    ],
                },
            )
        )
        self.assertEqual([row["id"] for row in any_result["rows"]], [1, 2])

        missing_result = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": rows,
                    "conditions": [
                        {"field": "tags", "operator": "exists"},
                    ],
                },
            )
        )
        self.assertEqual([row["id"] for row in missing_result["rows"]], [1, 2])

        missing_null = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": rows,
                    "conditions": [
                        {"field": "tags", "operator": "is_null"},
                    ],
                },
            )
        )
        self.assertEqual([row["id"] for row in missing_null["rows"]], [3])

        missing_ne = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": rows,
                    "conditions": [
                        {"field": "absent", "operator": "ne", "value": 5},
                    ],
                },
            )
        )
        self.assertEqual(missing_ne["count"], 3)

    def test_filter_rows_reference_empty_validation_and_limit(self) -> None:
        rows = [{"n": 1}, {"n": 2}, {"n": 3}]
        referenced = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": "$.rows",
                    "conditions": [
                        {"field": "n", "operator": "in", "value": [1, 3]},
                    ],
                },
                node_inputs={"rows": rows},
            )
        )
        self.assertEqual(referenced["rows"], [{"n": 1}, {"n": 3}])

        empty = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": [],
                    "conditions": [{"field": "n", "operator": "eq", "value": 1}],
                },
            )
        )
        self.assertEqual(empty, {"rows": [], "count": 0})

        with self.assertRaises(NodeConfigError) as caught_source:
            filter_rows(
                make_context(
                    "filter_rows",
                    {
                        "source": {"not": "a list"},
                        "conditions": [{"field": "n", "operator": "eq", "value": 1}],
                    },
                )
            )
        self.assertEqual(caught_source.exception.details["field"], "source")

        with self.assertRaises(NodeConfigError):
            filter_rows(
                make_context(
                    "filter_rows",
                    {
                        "source": rows,
                        "conditions": [
                            {"field": "n", "operator": "__import__('os')", "value": 1}
                        ],
                    },
                )
            )

        with self.assertRaises(NodeConfigError):
            filter_rows(
                make_context("filter_rows", {"source": rows, "conditions": []})
            )

        with self.assertRaises(NodeExecutionError) as caught_limit:
            filter_rows(
                make_context(
                    "filter_rows",
                    {
                        "source": [None] * (MAX_COLLECTION_ROWS + 1),
                        "conditions": [{"field": "n", "operator": "exists"}],
                    },
                )
            )
        self.assertEqual(
            caught_limit.exception.details["max_rows"], MAX_COLLECTION_ROWS
        )

    def test_filter_rows_output_is_deep_copy_isolated(self) -> None:
        original = [{"id": 1, "meta": {"tags": ["a"]}}]
        output = filter_rows(
            make_context(
                "filter_rows",
                {
                    "source": "$.rows",
                    "conditions": [{"field": "id", "operator": "eq", "value": 1}],
                },
                node_inputs={"rows": original},
            )
        )
        output["rows"][0]["meta"]["tags"].append("b")
        self.assertEqual(original, [{"id": 1, "meta": {"tags": ["a"]}}])


class SortRowsTests(unittest.TestCase):
    def test_sort_rows_multi_key_stability_and_nulls(self) -> None:
        rows = [
            {"id": 1, "dept": "b", "score": 2},
            {"id": 2, "dept": "a", "score": None},
            {"id": 3, "dept": "a", "score": 3},
            {"id": 4, "dept": "a", "score": 3},
            {"id": 5, "dept": "b"},
            {"id": 6, "dept": "a", "score": 1},
        ]
        result = sort_rows(
            make_context(
                "sort_rows",
                {
                    "source": rows,
                    "keys": [
                        {"field": "dept"},
                        {"field": "score", "descending": True},
                    ],
                },
            )
        )
        self.assertEqual(
            [row["id"] for row in result["rows"]],
            [3, 4, 6, 2, 1, 5],
        )
        self.assertEqual(result["count"], 6)

        nulls_first = sort_rows(
            make_context(
                "sort_rows",
                {
                    "source": [
                        {"id": 1, "score": 2},
                        {"id": 2, "score": None},
                        {"id": 3, "score": 1},
                        {"id": 4, "score": 2},
                        {"id": 5},
                    ],
                    "keys": [{"field": "score"}],
                    "nulls": "first",
                },
            )
        )
        self.assertEqual(
            [row["id"] for row in nulls_first["rows"]],
            [2, 5, 3, 1, 4],
        )

    def test_sort_rows_type_errors_config_empty_and_limit(self) -> None:
        with self.assertRaises(NodeExecutionError) as caught:
            sort_rows(
                make_context(
                    "sort_rows",
                    {
                        "source": [{"value": 1}, {"value": "two"}],
                        "keys": [{"field": "value"}],
                    },
                )
            )
        self.assertEqual(caught.exception.details["field"], "value")
        self.assertEqual(caught.exception.details["reason"], "incomparable_types")

        empty = sort_rows(
            make_context(
                "sort_rows",
                {"source": [], "keys": [{"field": "value"}]},
            )
        )
        self.assertEqual(empty, {"rows": [], "count": 0})

        bad_configs = [
            {"source": "not-a-list", "keys": [{"field": "value"}]},
            {"source": [], "keys": []},
            {"source": [], "keys": [{"field": "value", "descending": "yes"}]},
            {"source": [], "keys": [{"field": "value"}], "nulls": "middle"},
        ]
        for config in bad_configs:
            with self.subTest(config=config), self.assertRaises(NodeConfigError):
                sort_rows(make_context("sort_rows", config))

        with self.assertRaises(NodeExecutionError) as caught_limit:
            sort_rows(
                make_context(
                    "sort_rows",
                    {
                        "source": [None] * (MAX_COLLECTION_ROWS + 1),
                        "keys": [{"field": "value"}],
                    },
                )
            )
        self.assertEqual(
            caught_limit.exception.details["max_rows"], MAX_COLLECTION_ROWS
        )

    def test_sort_rows_does_not_modify_input(self) -> None:
        original = [
            {"id": 2, "nested": {"values": [2]}},
            {"id": 1, "nested": {"values": [1]}},
        ]
        result = sort_rows(
            make_context(
                "sort_rows",
                {
                    "source": "$.rows",
                    "keys": [{"field": "id"}],
                },
                node_inputs={"rows": original},
            )
        )
        result["rows"][0]["nested"]["values"].append(99)
        self.assertEqual(
            original,
            [
                {"id": 2, "nested": {"values": [2]}},
                {"id": 1, "nested": {"values": [1]}},
            ],
        )


class GroupAggregateTests(unittest.TestCase):
    def test_group_aggregate_operations_first_seen_order_and_missing_values(self) -> None:
        rows = [
            {"team": "b", "dept": "x", "amount": 10},
            {"team": "a", "dept": "y", "amount": 5},
            {"team": "b", "dept": "x", "amount": 20},
            {"team": "a", "dept": "y", "amount": 7},
            {"team": "a", "dept": "y"},
            {"team": "c", "dept": "z", "amount": None},
        ]
        result = group_aggregate(
            make_context(
                "group_aggregate",
                {
                    "source": rows,
                    "group_by": ["team", "dept"],
                    "aggregates": {
                        "rows": {"op": "count"},
                        "with_amount": {"op": "count", "field": "amount"},
                        "total": {"op": "sum", "field": "amount"},
                        "average": {"op": "avg", "field": "amount"},
                        "minimum": {"op": "min", "field": "amount"},
                        "maximum": {"op": "max", "field": "amount"},
                    },
                },
            )
        )
        self.assertEqual(result["count"], 3)
        self.assertEqual(
            result["groups"],
            [
                {
                    "team": "b",
                    "dept": "x",
                    "rows": 2,
                    "with_amount": 2,
                    "total": 30,
                    "average": 15.0,
                    "minimum": 10,
                    "maximum": 20,
                },
                {
                    "team": "a",
                    "dept": "y",
                    "rows": 3,
                    "with_amount": 2,
                    "total": 12,
                    "average": 6.0,
                    "minimum": 5,
                    "maximum": 7,
                },
                {
                    "team": "c",
                    "dept": "z",
                    "rows": 1,
                    "with_amount": 0,
                    "total": 0,
                    "average": None,
                    "minimum": None,
                    "maximum": None,
                },
            ],
        )

    def test_group_aggregate_single_group_missing_group_empty_and_limit(self) -> None:
        result = group_aggregate(
            make_context(
                "group_aggregate",
                {
                    "source": [
                        {"name": "a"},
                        {"name": "b", "group": "x", "n": 2},
                        {"name": "c", "group": "x", "n": 4},
                    ],
                    "group_by": "group",
                    "aggregates": {
                        "count": {"op": "count"},
                        "sum": {"op": "sum", "field": "n"},
                    },
                },
            )
        )
        self.assertEqual(
            result,
            {
                "groups": [
                    {"group": None, "count": 1, "sum": 0},
                    {"group": "x", "count": 2, "sum": 6},
                ],
                "count": 2,
            },
        )

        empty = group_aggregate(
            make_context(
                "group_aggregate",
                {
                    "source": [],
                    "group_by": "group",
                    "aggregates": {"count": {"op": "count"}},
                },
            )
        )
        self.assertEqual(empty, {"groups": [], "count": 0})

        with self.assertRaises(NodeExecutionError) as caught_limit:
            group_aggregate(
                make_context(
                    "group_aggregate",
                    {
                        "source": [None] * (MAX_COLLECTION_ROWS + 1),
                        "group_by": "group",
                        "aggregates": {"count": {"op": "count"}},
                    },
                )
            )
        self.assertEqual(
            caught_limit.exception.details["max_rows"], MAX_COLLECTION_ROWS
        )

    def test_group_aggregate_numeric_and_config_validation(self) -> None:
        for value in (True, "10"):
            with self.subTest(value=value):
                with self.assertRaises(NodeExecutionError) as caught:
                    group_aggregate(
                        make_context(
                            "group_aggregate",
                            {
                                "source": [{"group": "x", "amount": value}],
                                "group_by": "group",
                                "aggregates": {
                                    "total": {"op": "sum", "field": "amount"}
                                },
                            },
                        )
                    )
                self.assertEqual(caught.exception.details["field"], "amount")

        bad_configs = [
            {"source": "not-a-list", "group_by": "g", "aggregates": {"n": {"op": "count"}}},
            {"source": [], "group_by": [], "aggregates": {"n": {"op": "count"}}},
            {"source": [], "group_by": "g", "aggregates": {}},
            {"source": [], "group_by": "g", "aggregates": {"n": {"op": "median"}}},
            {"source": [], "group_by": "g", "aggregates": {"n": {"op": "sum"}}},
            {
                "source": [],
                "group_by": "g",
                "aggregates": {"g": {"op": "count"}},
            },
        ]
        for config in bad_configs:
            with self.subTest(config=config), self.assertRaises(NodeConfigError):
                group_aggregate(make_context("group_aggregate", config))

    def test_group_aggregate_output_is_deep_copy_isolated(self) -> None:
        original = [
            {"meta": {"region": ["us", "west"]}, "amount": 2},
            {"meta": {"region": ["us", "west"]}, "amount": 4},
        ]
        result = group_aggregate(
            make_context(
                "group_aggregate",
                {
                    "source": "$.rows",
                    "group_by": "meta.region",
                    "aggregates": {"total": {"op": "sum", "field": "amount"}},
                },
                node_inputs={"rows": original},
            )
        )
        result["groups"][0]["meta.region"].append("east")
        self.assertEqual(
            original[0]["meta"]["region"],
            ["us", "west"],
        )


class DedupeRowsTests(unittest.TestCase):
    def test_dedupe_rows_whole_row_json_normalization(self) -> None:
        rows = [
            {"a": 1, "b": {"x": 1, "y": [1, 2]}},
            {"b": {"y": [1, 2], "x": 1}, "a": 1},
            {"a": 2, "b": [{"k": "v", "m": 1}]},
            {"a": 2, "b": [{"m": 1, "k": "v"}]},
        ]
        result = dedupe_rows(make_context("dedupe_rows", {"source": rows}))
        self.assertEqual(
            result,
            {
                "rows": [
                    {"a": 1, "b": {"x": 1, "y": [1, 2]}},
                    {"a": 2, "b": [{"k": "v", "m": 1}]},
                ],
                "count": 2,
                "removed": 2,
            },
        )

    def test_dedupe_rows_keys_first_last_and_missing(self) -> None:
        rows = [
            {"id": 1, "v": "a"},
            {"id": 2, "v": "b"},
            {"id": 1, "v": "c"},
            {"id": 3, "v": "d"},
            {"id": 2, "v": "e"},
        ]
        first = dedupe_rows(
            make_context("dedupe_rows", {"source": rows, "keys": ["id"]})
        )
        self.assertEqual(
            first,
            {
                "rows": [
                    {"id": 1, "v": "a"},
                    {"id": 2, "v": "b"},
                    {"id": 3, "v": "d"},
                ],
                "count": 3,
                "removed": 2,
            },
        )

        last = dedupe_rows(
            make_context(
                "dedupe_rows",
                {"source": rows, "keys": ["id"], "keep": "last"},
            )
        )
        self.assertEqual(
            last,
            {
                "rows": [
                    {"id": 1, "v": "c"},
                    {"id": 3, "v": "d"},
                    {"id": 2, "v": "e"},
                ],
                "count": 3,
                "removed": 2,
            },
        )

        missing = dedupe_rows(
            make_context(
                "dedupe_rows",
                {
                    "source": [{"id": None}, {"other": 1}, {"id": 1}],
                    "keys": ["id"],
                },
            )
        )
        self.assertEqual(
            missing,
            {
                "rows": [{"id": None}, {"id": 1}],
                "count": 2,
                "removed": 1,
            },
        )

    def test_dedupe_rows_empty_validation_isolation_and_limit(self) -> None:
        empty = dedupe_rows(make_context("dedupe_rows", {"source": []}))
        self.assertEqual(empty, {"rows": [], "count": 0, "removed": 0})

        original = [{"id": 1, "meta": {"tags": ["a"]}}, {"id": 1}]
        output = dedupe_rows(
            make_context(
                "dedupe_rows",
                {"source": "$.rows", "keys": ["id"]},
                node_inputs={"rows": original},
            )
        )
        output["rows"][0]["meta"]["tags"].append("b")
        self.assertEqual(
            original,
            [{"id": 1, "meta": {"tags": ["a"]}}, {"id": 1}],
        )

        bad_configs = [
            {"source": "not-a-list"},
            {"source": [], "keys": "id"},
            {"source": [], "keys": [1]},
            {"source": [], "keep": "middle"},
        ]
        for config in bad_configs:
            with self.subTest(config=config), self.assertRaises(NodeConfigError):
                dedupe_rows(make_context("dedupe_rows", config))

        with self.assertRaises(NodeExecutionError) as caught_limit:
            dedupe_rows(
                make_context(
                    "dedupe_rows",
                    {"source": [None] * (MAX_COLLECTION_ROWS + 1)},
                )
            )
        self.assertEqual(
            caught_limit.exception.details["max_rows"], MAX_COLLECTION_ROWS
        )


if __name__ == "__main__":
    unittest.main()

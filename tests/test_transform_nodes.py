"""Standard-library tests for data transformation built-in nodes."""

from __future__ import annotations

import unittest
from typing import Any, Mapping

from flowforge import (
    ExecutionContext,
    HandlerRegistry,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    WorkflowDefinition,
)
from flowforge.nodes.transform import (
    MAX_TRANSFORM_DEPTH,
    aggregate,
    flatten,
    json_extract,
    pivot,
    register_handlers,
    template_render,
    unflatten,
)


def make_context(
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
    node_outputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="node", type="action", config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        node_outputs=node_outputs or {},
        idempotency_key="test-flow:run-1:node",
    )


class TransformNodeTests(unittest.TestCase):
    def test_template_render_resolves_placeholders_and_escapes_html_by_default(self) -> None:
        result = template_render(
            make_context(
                {
                    "kind": "template_render",
                    "template": "Hello {{ inputs.name }}: {{ inputs.html }}",
                },
                inputs={"name": "Ada", "html": "<b>&</b>"},
            )
        )
        self.assertEqual(result, "Hello Ada: &lt;b&gt;&amp;&lt;/b&gt;")

    def test_template_render_supports_data_root_defaults_and_escape_modes(self) -> None:
        from_data = template_render(
            make_context(
                {
                    "kind": "template_render",
                    "template": "{{ user.name }} / {{ items[1] }}",
                    "data": {"user": {"name": "Ada"}, "items": ["x", "y"]},
                    "escape": "none",
                }
            )
        )
        self.assertEqual(from_data, "Ada / y")

        with_default = template_render(
            make_context(
                {
                    "kind": "template_render",
                    "template": '{{ inputs.missing | default: "fallback" }}',
                }
            )
        )
        self.assertEqual(with_default, "fallback")

        non_strict = template_render(
            make_context(
                {
                    "kind": "template_render",
                    "template": "value={{ inputs.missing }}",
                    "strict": False,
                }
            )
        )
        self.assertEqual(non_strict, "value=")

    def test_template_render_strict_mode_and_config_validation_errors(self) -> None:
        with self.assertRaises(NodeConfigError) as missing_path:
            template_render(
                make_context({"kind": "template_render", "template": "{{ inputs.missing }}"})
            )
        self.assertEqual(missing_path.exception.details["field"], "path")

        cases = [
            {"kind": "template_render"},
            {"kind": "template_render", "template": 123},
            {"kind": "template_render", "template": "x", "escape": "raw"},
            {"kind": "template_render", "template": "Hello {{ inputs.name"},
            {"kind": "template_render", "template": "{{ inputs.missing | default: nope }}"},
            {
                "kind": "template_render",
                "template": "{{ inputs.name | default: 'x' | default: 'y' }}",
            },
        ]
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    template_render(make_context(config))

    def test_transform_nodes_reject_injection_attempts(self) -> None:
        for template in (
            "{{ __import__('os').system('id') }}",
            "{{ inputs.name() }}",
        ):
            with self.subTest(template=template):
                with self.assertRaises(NodeConfigError) as caught:
                    template_render(
                        make_context({"kind": "template_render", "template": template})
                    )
                self.assertIn("reason", caught.exception.details)

        for path in (
            "$.items[?(@.id == 1); __import__('os')]",
            "__import__('os')",
            "$.items[?(@.name() == 'x')]",
        ):
            with self.subTest(path=path):
                with self.assertRaises(NodeConfigError):
                    json_extract(
                        make_context(
                            {
                                "kind": "json_extract",
                                "source": {"items": []},
                                "path": path,
                            }
                        )
                    )

    def test_json_extract_nested_fields_indexes_and_quoted_keys(self) -> None:
        source = {
            "user": {"name": "Ada"},
            "items": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
            "meta": {"a-b": "dash"},
        }
        cases = [
            ("$.user.name", {"value": "Ada", "found": True}),
            ("$['user']['name']", {"value": "Ada", "found": True}),
            ("$.items[0].name", {"value": "A", "found": True}),
            ("$.meta['a-b']", {"value": "dash", "found": True}),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                result = json_extract(
                    make_context({"kind": "json_extract", "source": source, "path": path})
                )
                self.assertEqual(result, expected)

    def test_json_extract_wildcards_slices_filters_and_recursive_paths(self) -> None:
        source = {
            "user": {"name": "Ada"},
            "items": [
                {"id": 1, "name": "A"},
                {"id": 2, "name": "B"},
                {"id": 3, "name": "C"},
            ],
        }
        cases = [
            (
                "$.items[*].name",
                {"value": ["A", "B", "C"], "matches": ["A", "B", "C"], "count": 3, "found": True},
            ),
            (
                "$.items[1:3].name",
                {"value": ["B", "C"], "matches": ["B", "C"], "count": 2, "found": True},
            ),
            (
                "$.items[?(@.id >= 2)].name",
                {"value": ["B", "C"], "matches": ["B", "C"], "count": 2, "found": True},
            ),
            (
                "$..name",
                {
                    "value": ["Ada", "A", "B", "C"],
                    "matches": ["Ada", "A", "B", "C"],
                    "count": 4,
                    "found": True,
                },
            ),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                result = json_extract(
                    make_context({"kind": "json_extract", "source": source, "path": path})
                )
                self.assertEqual(result, expected)

    def test_json_extract_missing_defaults_multiple_paths_and_empty_wildcard(self) -> None:
        source = {"user": {"name": "Ada"}, "items": []}
        missing = json_extract(
            make_context({"kind": "json_extract", "source": source, "path": "$.nope"})
        )
        self.assertEqual(missing, {"value": None, "found": False})

        defaulted = json_extract(
            make_context(
                {
                    "kind": "json_extract",
                    "source": source,
                    "path": "$.nope",
                    "default": "fallback",
                }
            )
        )
        self.assertEqual(defaulted, {"value": "fallback", "found": True})

        empty_wildcard = json_extract(
            make_context(
                {"kind": "json_extract", "source": source, "path": "$.items[*].name"}
            )
        )
        self.assertEqual(
            empty_wildcard,
            {"value": [], "matches": [], "count": 0, "found": False},
        )

        multiple = json_extract(
            make_context(
                {
                    "kind": "json_extract",
                    "source": source,
                    "path": ["$.user.name", "$.nope"],
                    "multi": False,
                }
            )
        )
        self.assertEqual(multiple, {"value": ["Ada", None], "found": False, "count": 1})

    def test_json_extract_validation_and_depth_limit(self) -> None:
        base = {"kind": "json_extract", "source": {"a": 1}}
        invalid = [
            base,
            {**base, "path": []},
            {**base, "path": 123},
            {**base, "path": "a.b"},
            {**base, "path": "$.a", "multi": "yes"},
        ]
        for config in invalid:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    json_extract(make_context(config))

        deep: dict[str, Any] = {}
        node = deep
        for _ in range(MAX_TRANSFORM_DEPTH + 5):
            node["x"] = {}
            node = node["x"]
        with self.assertRaises(NodeExecutionError) as caught:
            json_extract(
                make_context(
                    {
                        "kind": "json_extract",
                        "source": "{{ inputs.deep }}",
                        "path": "$",
                    },
                    inputs={"deep": deep},
                )
            )
        self.assertEqual(caught.exception.details["max_depth"], MAX_TRANSFORM_DEPTH)

    def test_aggregate_ungrouped_operations_and_empty_source(self) -> None:
        rows = [{"amount": 10}, {"amount": 20}, {"amount": None}, {}]
        result = aggregate(
            make_context(
                {
                    "kind": "aggregate",
                    "source": rows,
                    "field": "amount",
                }
            )
        )
        self.assertEqual(
            result,
            {"count": 2, "sum": 30, "avg": 15.0, "min": 10, "max": 20, "count_rows": 4},
        )

        explicit = aggregate(
            make_context(
                {
                    "kind": "aggregate",
                    "source": rows,
                    "field": "amount",
                    "op": "sum",
                }
            )
        )
        self.assertEqual(explicit, {"sum": 30})

        empty = aggregate(
            make_context(
                {
                    "kind": "aggregate",
                    "source": [],
                    "field": "amount",
                }
            )
        )
        self.assertEqual(
            empty,
            {"count": 0, "sum": 0, "avg": None, "min": None, "max": None, "count_rows": 0},
        )

        scalars = aggregate(
            make_context({"kind": "aggregate", "source": [1, 2, 3]})
        )
        self.assertEqual(
            scalars,
            {"count": 3, "sum": 6, "avg": 2.0, "min": 1, "max": 3, "count_rows": 3},
        )

    def test_aggregate_group_by_and_missing_group_key(self) -> None:
        rows = [
            {"region": "west", "amount": 10},
            {"region": "east", "amount": 5},
            {"region": "west", "amount": 20},
            {"amount": 7},
        ]
        result = aggregate(
            make_context(
                {
                    "kind": "aggregate",
                    "source": rows,
                    "group_by": "region",
                    "field": "amount",
                    "op": "sum",
                }
            )
        )
        self.assertEqual(
            result,
            {
                "groups": [
                    {"region": "west", "sum": 30},
                    {"region": "east", "sum": 5},
                    {"region": None, "sum": 7},
                ],
                "count": 3,
            },
        )

    def test_aggregate_numeric_and_config_errors(self) -> None:
        error_cases = [
            (
                {"kind": "aggregate", "source": [{"amount": "10"}], "field": "amount", "op": "sum"},
                NodeExecutionError,
            ),
            (
                {"kind": "aggregate", "source": [{"amount": True}], "field": "amount", "op": "sum"},
                NodeExecutionError,
            ),
            (
                {"kind": "aggregate", "source": [1, 2], "op": "median"},
                NodeConfigError,
            ),
            (
                {"kind": "aggregate", "source": [{"a": 1}], "field": "a.b"},
                NodeConfigError,
            ),
            (
                {"kind": "aggregate", "source": [{"a": 1}], "group_by": "a.b"},
                NodeConfigError,
            ),
            ({"kind": "aggregate"}, NodeConfigError),
            ({"kind": "aggregate", "source": "not-a-list"}, NodeConfigError),
        ]
        for config, exc_type in error_cases:
            with self.subTest(config=config):
                with self.assertRaises(exc_type):
                    aggregate(make_context(config))

        with self.assertRaises(NodeExecutionError) as non_finite:
            aggregate(
                make_context(
                    {
                        "kind": "aggregate",
                        "source": "{{ inputs.rows }}",
                        "field": "amount",
                        "op": "sum",
                    },
                    inputs={"rows": [{"amount": float("inf")}]},
                )
            )
        self.assertEqual(non_finite.exception.details["reason"], "non_finite")

    def test_pivot_wide_and_map_modes(self) -> None:
        rows = [
            {"id": 1, "month": "jan", "sales": 10},
            {"id": 1, "month": "feb", "sales": 20},
            {"id": 2, "month": "jan", "sales": 5},
        ]
        base = {
            "kind": "pivot",
            "source": rows,
            "row_key": "id",
            "column_key": "month",
            "value_field": "sales",
        }
        wide = pivot(make_context(base))
        self.assertEqual(
            wide,
            {
                "rows": [
                    {"row_key": 1, "jan": 10, "feb": 20},
                    {"row_key": 2, "jan": 5},
                ],
                "map": {"1": {"jan": 10, "feb": 20}, "2": {"jan": 5}},
                "count": 2,
            },
        )

        mapped = pivot(make_context({**base, "mode": "map"}))
        self.assertEqual(
            mapped,
            {
                "pivoted": {"1": {"jan": 10, "feb": 20}, "2": {"jan": 5}},
                "count": 2,
            },
        )

    def test_pivot_duplicate_strategies(self) -> None:
        rows = [
            {"id": "r", "month": "m", "value": 10},
            {"id": "r", "month": "m", "value": 5},
        ]
        base = {
            "kind": "pivot",
            "source": rows,
            "row_key": "id",
            "column_key": "month",
            "value_field": "value",
            "mode": "map",
        }
        for duplicate, expected_value in (("last", 5), ("first", 10), ("sum", 15)):
            with self.subTest(duplicate=duplicate):
                result = pivot(make_context({**base, "duplicate": duplicate}))
                self.assertEqual(result, {"pivoted": {"r": {"m": expected_value}}, "count": 1})

        with self.assertRaises(NodeExecutionError) as caught:
            pivot(make_context({**base, "duplicate": "error"}))
        self.assertEqual(caught.exception.details["kind"], "pivot")

    def test_pivot_validation_and_row_errors(self) -> None:
        rows = [{"id": "r", "month": "m", "value": 1}]
        invalid = [
            {"kind": "pivot", "source": rows, "column_key": "month", "value_field": "value"},
            {"kind": "pivot", "source": rows, "row_key": "id", "value_field": "value"},
            {"kind": "pivot", "source": rows, "row_key": "id", "column_key": "month"},
            {
                "kind": "pivot",
                "source": rows,
                "row_key": "id",
                "column_key": "month",
                "value_field": "value",
                "mode": "tall",
            },
            {
                "kind": "pivot",
                "source": rows,
                "row_key": "id",
                "column_key": "month",
                "value_field": "value",
                "duplicate": "keep",
            },
        ]
        for config in invalid:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    pivot(make_context(config))

        valid_base = {
            "kind": "pivot",
            "row_key": "id",
            "column_key": "month",
            "value_field": "value",
        }
        runtime_errors = [
            [1],
            [{"id": "r", "month": "m"}],
            [{"id": True, "month": "m", "value": 1}],
            [
                {"id": "r", "month": "m", "value": "a"},
                {"id": "r", "month": "m", "value": "b"},
            ],
        ]
        for source in runtime_errors:
            config = {**valid_base, "source": source}
            if source and isinstance(source[0], dict) and source[0].get("value") == "a":
                config["duplicate"] = "sum"
            with self.subTest(source=source):
                with self.assertRaises(NodeExecutionError):
                    pivot(make_context(config))

    def test_flatten_mapping_rows_and_custom_separator(self) -> None:
        source = {
            "user": {"name": "Ada", "address": {"city": "Paris"}},
            "meta": {},
            "tags": [],
        }
        mapping = flatten(make_context({"kind": "flatten", "source": source}))
        self.assertEqual(
            mapping,
            {
                "data": {
                    "user.name": "Ada",
                    "user.address.city": "Paris",
                    "meta": {},
                    "tags": [],
                },
                "count": None,
            },
        )

        rows = flatten(
            make_context(
                {
                    "kind": "flatten",
                    "source": [{"a": {"b": 1}, "c": {"d": 2}}],
                    "separator": "__",
                }
            )
        )
        self.assertEqual(rows, {"rows": [{"a__b": 1, "c__d": 2}], "count": 1})

        defaulted = flatten(make_context({"kind": "flatten"}, inputs={"a": {"b": 3}}))
        self.assertEqual(defaulted, {"data": {"a.b": 3}, "count": None})

    def test_flatten_validation_and_depth_errors(self) -> None:
        base = {"kind": "flatten", "source": {"a": 1}}
        invalid_configs = [
            {**base, "separator": ""},
            {**base, "separator": " ."},
            {**base, "separator": "123456789"},
            {**base, "max_depth": 0},
            {**base, "max_depth": True},
            {**base, "max_depth": MAX_TRANSFORM_DEPTH + 1},
            {"kind": "flatten", "source": "not-a-list"},
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    flatten(make_context(config))

        self.assertEqual(
            flatten(make_context({"kind": "flatten", "source": {"a": 1}, "max_depth": 1})),
            {"data": {"a": 1}, "count": None},
        )

        runtime_errors = [
            ({"kind": "flatten", "source": [1]}, None),
            ({"kind": "flatten", "source": {"a.b": 1}}, None),
            ({"kind": "flatten", "source": {"a": {"b": 2}}, "max_depth": 1}, 1),
        ]
        for config, expected_max_depth in runtime_errors:
            with self.subTest(config=config):
                with self.assertRaises(NodeExecutionError):
                    flatten(make_context(config))

        with self.assertRaises(NodeExecutionError) as caught:
            flatten(make_context({"kind": "flatten", "source": {"a": {"b": 2}}, "max_depth": 1}))
        self.assertEqual(caught.exception.details["max_depth"], 1)

    def test_unflatten_mapping_rows_and_custom_separator(self) -> None:
        mapping = unflatten(
            make_context(
                {
                    "kind": "unflatten",
                    "source": {"user.name": "Ada", "user.address.city": "Paris"},
                }
            )
        )
        self.assertEqual(
            mapping,
            {"data": {"user": {"name": "Ada", "address": {"city": "Paris"}}}},
        )

        rows = unflatten(
            make_context(
                {
                    "kind": "unflatten",
                    "source": [{"a__b": 1}, {"a__b": 2, "c": 3}],
                    "separator": "__",
                }
            )
        )
        self.assertEqual(
            rows,
            {
                "rows": [{"a": {"b": 1}}, {"a": {"b": 2}, "c": 3}],
                "count": 2,
            },
        )

        defaulted = unflatten(make_context({"kind": "unflatten"}, inputs={"a.b": 4}))
        self.assertEqual(defaulted, {"data": {"a": {"b": 4}}})

    def test_unflatten_collisions_segments_and_errors(self) -> None:
        runtime_errors = [
            {"kind": "unflatten", "source": {"a": 1, "a.b": 2}},
            {"kind": "unflatten", "source": {"a.b": 2, "a": 1}},
            {"kind": "unflatten", "source": {"a..b": 1}},
            {"kind": "unflatten", "source": [1]},
        ]
        for config in runtime_errors:
            with self.subTest(config=config):
                with self.assertRaises(NodeExecutionError):
                    unflatten(make_context(config))

        invalid_configs = [
            {"kind": "unflatten", "source": {"a": 1}, "separator": ""},
            {"kind": "unflatten", "source": {"a": 1}, "separator": " "},
            {"kind": "unflatten", "source": 5},
            {"kind": "unflatten", "source": "not-a-list"},
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    unflatten(make_context(config))

    def test_register_handlers_registers_all_transform_kinds(self) -> None:
        registry = HandlerRegistry()
        register_handlers(registry)
        self.assertEqual(
            set(registry.registered_kinds[NodeType.ACTION]),
            {
                "json_extract",
                "template_render",
                "aggregate",
                "pivot",
                "flatten",
                "unflatten",
            },
        )


if __name__ == "__main__":
    unittest.main()

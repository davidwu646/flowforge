"""Tests for FlowForge's bounded JSONPath-lite implementation."""

from __future__ import annotations

import unittest

from flowforge.mapping import (
    PathEvaluationError,
    PathLimitError,
    PathLimits,
    PathNotFoundError,
    PathSecurityError,
    PathSyntaxError,
    concrete_parts,
    delete_value,
    evaluate,
    find_first,
    is_safe_key,
    parse_path,
    set_value,
)


class BasicSelectionTests(unittest.TestCase):
    def test_root_selection(self) -> None:
        data = {"a": 1}
        self.assertEqual(evaluate(data, "$"), [("$", data)])

    def test_dotted_child_selection(self) -> None:
        self.assertEqual(evaluate({"a": {"b": 2}}, "$.a.b"), [("$.a.b", 2)])

    def test_single_quoted_bracket_key(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$['a']"), [("$.a", 1)])

    def test_double_quoted_bracket_key(self) -> None:
        self.assertEqual(evaluate({"a": 1}, '$["a"]'), [("$.a", 1)])

    def test_quoted_key_with_dot_and_space(self) -> None:
        data = {"a.b c": 7}
        self.assertEqual(evaluate(data, "$['a.b c']"), [('$["a.b c"]', 7)])

    def test_unicode_escaped_key(self) -> None:
        self.assertEqual(evaluate({"a": 3}, "$['\\u0061']"), [("$.a", 3)])

    def test_surrogate_pair_escape(self) -> None:
        data = {"\U0001f600": True}
        self.assertEqual(evaluate(data, "$['\\ud83d\\ude00']"), [('$["😀"]', True)])

    def test_array_index_selection(self) -> None:
        self.assertEqual(evaluate(["a", "b"], "$[1]"), [("$[1]", "b")])

    def test_negative_array_index_selection(self) -> None:
        self.assertEqual(evaluate(["a", "b", "c"], "$[-1]"), [("$[2]", "c")])

    def test_out_of_range_index_returns_no_match(self) -> None:
        self.assertEqual(evaluate(["a"], "$[2]"), [])
        self.assertEqual(evaluate(["a"], "$[-2]"), [])

    def test_missing_child_returns_no_match(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$.b"), [])

    def test_wrong_container_type_returns_no_match(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$[0]"), [])
        self.assertEqual(evaluate([1], "$.a"), [])

    def test_find_first_returns_first_match(self) -> None:
        self.assertEqual(find_first({"a": [4, 5]}, "$.a[*]"), 4)

    def test_find_first_returns_default(self) -> None:
        marker = object()
        self.assertIs(find_first({"a": 1}, "$.missing", marker), marker)

    def test_parsed_path_is_reusable(self) -> None:
        parsed = parse_path("$.a[0]")
        self.assertEqual(evaluate({"a": [9]}, parsed), [("$.a[0]", 9)])
        self.assertEqual(evaluate({"a": [8]}, parsed), [("$.a[0]", 8)])

    def test_multiple_matches_keep_traversal_order(self) -> None:
        data = {"x": {"v": 1}, "y": {"v": 2}}
        self.assertEqual(evaluate(data, "$.*.v"), [("$.x.v", 1), ("$.y.v", 2)])


class WildcardAndRecursiveTests(unittest.TestCase):
    def test_object_wildcard(self) -> None:
        data = {"a": 1, "b": 2}
        self.assertEqual(evaluate(data, "$[*]"), [("$.a", 1), ("$.b", 2)])

    def test_array_wildcard(self) -> None:
        self.assertEqual(evaluate([1, 2], "$[*]"), [("$[0]", 1), ("$[1]", 2)])

    def test_dotted_wildcard(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$.*"), [("$.a", 1)])

    def test_recursive_field_descent(self) -> None:
        data = {"a": {"name": "x", "b": [{"name": "y"}]}}
        self.assertEqual(
            evaluate(data, "$..name"),
            [("$.a.name", "x"), ("$.a.b[0].name", "y")],
        )

    def test_recursive_descent_includes_root(self) -> None:
        data = {"a": {"a": 1}}
        self.assertEqual(evaluate(data, "$..a"), [("$.a", {"a": 1}), ("$.a.a", 1)])

    def test_recursive_descent_through_arrays(self) -> None:
        data = [{"x": 1}, {"y": [{"x": 2}]}]
        self.assertEqual(evaluate(data, "$..x"), [("$[0].x", 1), ("$[1].y[0].x", 2)])

    def test_recursive_bracket_index(self) -> None:
        data = {"a": [10, 20]}
        self.assertEqual(evaluate(data, "$..[0]"), [("$.a[0]", 10)])

    def test_recursive_wildcard(self) -> None:
        data = {"a": [1]}
        self.assertEqual(evaluate(data, "$..[*]"), [("$.a", [1]), ("$.a[0]", 1)])

    def test_recursive_no_match(self) -> None:
        self.assertEqual(evaluate({"a": {"b": 1}}, "$..missing"), [])


class FilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.items = [
            {"id": 1, "name": "alpha", "score": 10, "active": True, "meta": {"rank": 3}},
            {"id": 2, "name": "beta", "score": 20, "active": False, "meta": {"rank": 1}},
            {"id": 3, "name": "gamma", "score": 30},
        ]

    def test_filter_equals_string(self) -> None:
        self.assertEqual(evaluate(self.items, "$[?(@.name == 'beta')]"), [("$[1]", self.items[1])])

    def test_filter_not_equals_number(self) -> None:
        matches = evaluate(self.items, "$[?(@.id != 1)]")
        self.assertEqual([path for path, _ in matches], ["$[1]", "$[2]"])

    def test_filter_less_than(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.score < 20)]")], ["$[0]"])

    def test_filter_less_equal(self) -> None:
        self.assertEqual(
            [p for p, _ in evaluate(self.items, "$[?(@.score <= 20)]")],
            ["$[0]", "$[1]"],
        )

    def test_filter_greater_than(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.score > 20)]")], ["$[2]"])

    def test_filter_greater_equal(self) -> None:
        self.assertEqual(
            [p for p, _ in evaluate(self.items, "$[?(@.score >= 20)]")],
            ["$[1]", "$[2]"],
        )

    def test_filter_boolean_equality(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.active == true)]")], ["$[0]"])

    def test_filter_null_equality(self) -> None:
        items = [{"v": None}, {"v": 0}]
        self.assertEqual([p for p, _ in evaluate(items, "$[?(@.v == null)]")], ["$[0]"])

    def test_filter_exists_implicit(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.active)]")], ["$[0]", "$[1]"])

    def test_filter_exists_operator(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.meta exists)]")], ["$[0]", "$[1]"])

    def test_filter_exists_function(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?exists(@.meta)]")], ["$[0]", "$[1]"])

    def test_filter_nested_field_path(self) -> None:
        self.assertEqual([p for p, _ in evaluate(self.items, "$[?(@.meta.rank == 1)]")], ["$[1]"])

    def test_filter_missing_field_not_equals_is_false(self) -> None:
        self.assertEqual(evaluate(self.items, "$[?(@.missing != 1)]"), [])

    def test_filter_ordering_rejects_mismatched_types(self) -> None:
        self.assertEqual(evaluate(self.items, '$[?(@.name > 5)]'), [])

    def test_filter_ordering_rejects_booleans(self) -> None:
        self.assertEqual(evaluate(self.items, "$[?(@.active > 0)]"), [])

    def test_filter_on_object_values(self) -> None:
        data = {"a": {"x": 1}, "b": {"x": 2}}
        self.assertEqual(evaluate(data, "$[?(@.x == 2)]"), [("$.b", {"x": 2})])

    def test_filter_bracket_key_lookup(self) -> None:
        items = [{"a.b": 4}, {"a.b": 5}]
        self.assertEqual(evaluate(items, "$[?(@['a.b'] == 5)]"), [("$[1]", items[1])])

    def test_filter_after_wildcard(self) -> None:
        groups = [[{"id": 1}], [{"id": 2}, {"id": 1}]]
        matches = evaluate(groups, "$[*][?(@.id == 1)]")
        self.assertEqual([path for path, _ in matches], ["$[0][0]", "$[1][1]"])

    def test_filter_numeric_equality_between_int_and_float(self) -> None:
        self.assertEqual(evaluate([{"v": 1}], "$[?(@.v == 1.0)]"), [("$[0]", {"v": 1})])


class SliceAndUnionTests(unittest.TestCase):
    def test_positive_slice(self) -> None:
        self.assertEqual(
            [v for _, v in evaluate([0, 1, 2, 3, 4], "$[1:4]")],
            [1, 2, 3],
        )

    def test_slice_with_negative_bounds(self) -> None:
        self.assertEqual(
            [v for _, v in evaluate([0, 1, 2, 3, 4], "$[-3:-1]")],
            [2, 3],
        )

    def test_slice_with_step(self) -> None:
        self.assertEqual(
            [v for _, v in evaluate([0, 1, 2, 3, 4, 5], "$[::2]")],
            [0, 2, 4],
        )

    def test_slice_with_negative_step(self) -> None:
        self.assertEqual(
            [v for _, v in evaluate([0, 1, 2, 3, 4], "$[::-1]")],
            [4, 3, 2, 1, 0],
        )

    def test_slice_with_start_stop_step(self) -> None:
        self.assertEqual(
            [v for _, v in evaluate([0, 1, 2, 3, 4, 5], "$[5:1:-2]")],
            [5, 3],
        )

    def test_slice_on_non_array_returns_no_match(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$[0:1]"), [])

    def test_string_union(self) -> None:
        data = {"a": 1, "b": 2, "c": 3}
        self.assertEqual(evaluate(data, "$['a','c']"), [("$.a", 1), ("$.c", 3)])

    def test_index_union(self) -> None:
        self.assertEqual(
            evaluate([10, 20, 30], "$[0,2]"),
            [("$[0]", 10), ("$[2]", 30)],
        )

    def test_union_negative_index_and_deduplication(self) -> None:
        self.assertEqual(evaluate([10, 20, 30], "$[0,-3,2]"), [("$[0]", 10), ("$[2]", 30)])

    def test_union_skips_missing_members(self) -> None:
        self.assertEqual(evaluate({"a": 1}, "$['a','b']"), [("$.a", 1)])

    def test_mixed_union_is_syntax_error(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['a',0]")

    def test_slice_zero_step_is_syntax_error(self) -> None:
        with self.assertRaises(PathSyntaxError) as caught:
            parse_path("$[::0]")
        self.assertEqual(caught.exception.position, 4)


class ParserErrorTests(unittest.TestCase):
    def test_empty_expression(self) -> None:
        with self.assertRaises(PathSyntaxError) as caught:
            parse_path("")
        self.assertEqual(caught.exception.position, 0)

    def test_expression_must_start_with_root(self) -> None:
        with self.assertRaises(PathSyntaxError) as caught:
            parse_path("a.b")
        self.assertEqual(caught.exception.column, 1)

    def test_trailing_dot(self) -> None:
        with self.assertRaises(PathSyntaxError) as caught:
            parse_path("$.a.")
        self.assertEqual(caught.exception.position, 4)

    def test_invalid_dotted_identifier(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$.['a']")

    def test_recursive_descent_requires_selector(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$..")

    def test_unterminated_bracket(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['a'")

    def test_unterminated_quoted_key(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['a]")

    def test_unsupported_string_escape(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['a\\q']")

    def test_unpaired_high_surrogate(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['\\ud83d']")

    def test_unpaired_low_surrogate(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$['\\ude00']")

    def test_missing_filter_operator(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$[?(@.a 1)]")

    def test_missing_filter_literal(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$[?(@.a == )]")

    def test_invalid_filter_literal(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$[?(@.a == nope)]")

    def test_filter_operand_must_use_at(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$[?($.a == 1)]")

    def test_non_string_expression_raises_type_error(self) -> None:
        with self.assertRaises(TypeError):
            parse_path(123)  # type: ignore[arg-type]

    def test_expression_length_limit(self) -> None:
        with self.assertRaises(PathLimitError):
            parse_path("$.a" * 10, limits=PathLimits(max_expression_length=5))

    def test_segment_count_limit(self) -> None:
        with self.assertRaises(PathLimitError):
            parse_path("$.a.b.c.d", limits=PathLimits(max_segments=3))

    def test_negative_index_syntax(self) -> None:
        with self.assertRaises(PathSyntaxError):
            parse_path("$[-]")


class ConcreteMutationTests(unittest.TestCase):
    def test_set_simple_field(self) -> None:
        root = {"a": 1}
        self.assertIs(set_value(root, "$.b", 2), root)
        self.assertEqual(root, {"a": 1, "b": 2})

    def test_set_creates_intermediate_dicts(self) -> None:
        root: dict[str, object] = {}
        set_value(root, "$.a.b.c", 3)
        self.assertEqual(root, {"a": {"b": {"c": 3}}})

    def test_set_creates_intermediate_lists(self) -> None:
        root: dict[str, object] = {}
        set_value(root, "$.items[0].id", 7)
        self.assertEqual(root, {"items": [{"id": 7}]})

    def test_set_extends_array(self) -> None:
        root = {"items": [1]}
        set_value(root, "$.items[2]", 3)
        self.assertEqual(root["items"], [1, None, 3])

    def test_set_negative_array_index(self) -> None:
        root = {"items": [1, 2, 3]}
        set_value(root, "$.items[-1]", 9)
        self.assertEqual(root["items"], [1, 2, 9])

    def test_set_root_replaces_value(self) -> None:
        self.assertEqual(set_value({"a": 1}, "$", {"b": 2}), {"b": 2})

    def test_set_missing_intermediate_refused_when_disabled(self) -> None:
        with self.assertRaises(PathNotFoundError):
            set_value({}, "$.a.b", 1, create_missing=False)

    def test_set_requires_container_root(self) -> None:
        with self.assertRaises(PathEvaluationError):
            set_value("scalar", "$.a", 1)

    def test_set_refuses_non_concrete_selector(self) -> None:
        with self.assertRaises(PathEvaluationError):
            set_value({}, "$.a[*]", 1)

    def test_delete_field(self) -> None:
        root = {"a": 1, "b": 2}
        self.assertIs(delete_value(root, "$.a"), root)
        self.assertEqual(root, {"b": 2})

    def test_delete_array_negative_index(self) -> None:
        root = {"items": [1, 2, 3]}
        delete_value(root, "$.items[-1]")
        self.assertEqual(root["items"], [1, 2])

    def test_delete_missing_ok(self) -> None:
        root = {"a": 1}
        delete_value(root, "$.missing", missing_ok=True)
        self.assertEqual(root, {"a": 1})

    def test_delete_missing_raises(self) -> None:
        with self.assertRaises(PathNotFoundError):
            delete_value({"a": 1}, "$.missing")

    def test_delete_root_is_refused(self) -> None:
        with self.assertRaises(PathEvaluationError):
            delete_value({}, "$")

    def test_pollution_keys_refused_on_set(self) -> None:
        for key in ("__proto__", "constructor", "prototype", "__class__", "__dict__"):
            with self.subTest(key=key):
                with self.assertRaises(PathSecurityError):
                    set_value({}, f"$['{key}'].x", 1)

    def test_pollution_keys_refused_case_insensitively(self) -> None:
        with self.assertRaises(PathSecurityError):
            set_value({}, "$.Constructor.x", 1)

    def test_pollution_keys_refused_on_delete(self) -> None:
        with self.assertRaises(PathSecurityError):
            delete_value({"__proto__": {"x": 1}}, "$.__proto__.x")

    def test_is_safe_key(self) -> None:
        self.assertTrue(is_safe_key("normal_name"))
        self.assertFalse(is_safe_key("__proto__"))
        self.assertFalse(is_safe_key("__dunder__"))

    def test_concrete_parts_returns_fields_and_indexes(self) -> None:
        self.assertEqual(concrete_parts("$.a['b.c'][-1]"), ("a", "b.c", -1))

    def test_reads_pollution_named_keys_without_writing(self) -> None:
        self.assertEqual(evaluate({"__proto__": {"x": 1}}, "$.__proto__.x"), [("$.__proto__.x", 1)])


class LimitTests(unittest.TestCase):
    def test_match_count_limit(self) -> None:
        with self.assertRaises(PathLimitError):
            evaluate([1, 2, 3], "$[*]", limits=PathLimits(max_matches=2))

    def test_recursive_depth_limit(self) -> None:
        data = {"a": {"b": {"c": 1}}}
        with self.assertRaises(PathLimitError):
            evaluate(data, "$..c", limits=PathLimits(max_depth=2))

    def test_node_visit_limit(self) -> None:
        with self.assertRaises(PathLimitError):
            evaluate([[1], [2]], "$[*][*]", limits=PathLimits(max_nodes=1))

    def test_invalid_limit_rejected(self) -> None:
        with self.assertRaises(ValueError):
            PathLimits(max_matches=0)


if __name__ == "__main__":
    unittest.main()

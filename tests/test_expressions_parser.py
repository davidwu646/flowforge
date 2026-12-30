"""Tests for the bounded expression parser, AST, and constant folding."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError

from flowforge.expressions import (
    AttributeAccess,
    BinaryOp,
    Call,
    IndexAccess,
    LexError,
    ListLiteral,
    Literal,
    ParseError,
    ParseLimitError,
    Parser,
    SourcePosition,
    Ternary,
    UnaryOp,
    Variable,
    collect_variable_paths,
    collect_variable_references,
    collect_variable_roots,
    collect_variables,
    fold_constants,
    iter_child_nodes,
    parse,
    to_source,
    tokenize,
    walk,
)


class ParserLiteralAndStructureTests(unittest.TestCase):
    def test_parses_each_literal_type(self) -> None:
        cases = [
            ("42", 42, int),
            ("3.5", 3.5, float),
            ("'hello'", "hello", str),
            ('"world"', "world", str),
            ("true", True, bool),
            ("false", False, bool),
            ("null", None, type(None)),
        ]
        for source, expected, expected_type in cases:
            with self.subTest(source=source):
                node = parse(source)
                self.assertIsInstance(node, Literal)
                assert isinstance(node, Literal)
                self.assertEqual(node.value, expected)
                self.assertIs(type(node.value), expected_type)
                self.assertEqual(node.position, SourcePosition(0, 1, 1))

    def test_literal_nodes_are_immutable(self) -> None:
        node = parse("1")
        self.assertIsInstance(node, Literal)
        with self.assertRaises(FrozenInstanceError):
            node.value = 2  # type: ignore[misc]

    def test_parses_empty_and_nested_list_literals_with_trailing_comma(self) -> None:
        empty = parse("[]")
        self.assertIsInstance(empty, ListLiteral)
        assert isinstance(empty, ListLiteral)
        self.assertEqual(empty.items, ())

        node = parse("[1, 'a', [true, null],]")
        self.assertIsInstance(node, ListLiteral)
        assert isinstance(node, ListLiteral)
        self.assertEqual(len(node.items), 3)
        self.assertIsInstance(node.items[2], ListLiteral)
        nested = node.items[2]
        assert isinstance(nested, ListLiteral)
        self.assertEqual([item.value for item in nested.items], [True, None])  # type: ignore[union-attr]

    def test_parses_calls_with_empty_many_and_trailing_arguments(self) -> None:
        empty = parse("f()")
        self.assertIsInstance(empty, Call)
        assert isinstance(empty, Call)
        self.assertEqual((empty.name, empty.arguments), ("f", ()))

        node = parse("f(1, g(2,), [3,],)")
        self.assertIsInstance(node, Call)
        assert isinstance(node, Call)
        self.assertEqual(node.name, "f")
        self.assertEqual(len(node.arguments), 3)
        self.assertIsInstance(node.arguments[1], Call)

    def test_rejects_method_calls_and_chained_calls(self) -> None:
        for source in ("obj.method()", "(f)()", "f()()"):
            with self.subTest(source=source):
                with self.assertRaises(ParseError):
                    parse(source)

    def test_parses_dotted_and_indexed_postfix_chains(self) -> None:
        node = parse('input.user["name"].items[0].length')
        self.assertIsInstance(node, AttributeAccess)
        assert isinstance(node, AttributeAccess)
        self.assertEqual(node.name, "length")
        self.assertIsInstance(node.target, IndexAccess)
        assert isinstance(node.target, IndexAccess)
        self.assertEqual(node.target.index.value, 0)
        self.assertIsInstance(node.target.target, AttributeAccess)
        assert isinstance(node.target.target, AttributeAccess)
        self.assertEqual(node.target.target.name, "items")
        self.assertIsInstance(node.target.target.target, IndexAccess)
        assert isinstance(node.target.target.target, IndexAccess)
        self.assertEqual(node.target.target.target.index.value, "name")  # type: ignore[union-attr]
        self.assertIsInstance(node.target.target.target.target, AttributeAccess)
        self.assertIsInstance(node.target.target.target.target.target, Variable)  # type: ignore[union-attr]


class ParserPrecedenceTests(unittest.TestCase):
    def test_multiplicative_binds_tighter_than_additive(self) -> None:
        node = parse("1 + 2 * 3 - 4")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertEqual(node.operator, "-")
        self.assertIsInstance(node.left, BinaryOp)
        assert isinstance(node.left, BinaryOp)
        self.assertEqual(node.left.operator, "+")
        self.assertIsInstance(node.left.right, BinaryOp)
        assert isinstance(node.left.right, BinaryOp)
        self.assertEqual(node.left.right.operator, "*")
        self.assertIsInstance(node.right, Literal)

    def test_additive_and_multiplicative_operators_are_left_associative(self) -> None:
        node = parse("8 / 4 / 2")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertEqual(node.operator, "/")
        self.assertIsInstance(node.left, BinaryOp)
        assert isinstance(node.left, BinaryOp)
        self.assertEqual(node.left.operator, "/")
        self.assertEqual(node.left.left.value, 8)  # type: ignore[union-attr]
        self.assertEqual(node.left.right.value, 4)  # type: ignore[union-attr]
        self.assertEqual(node.right.value, 2)  # type: ignore[union-attr]

        subtracted = parse("10 - 3 - 2")
        self.assertIsInstance(subtracted, BinaryOp)
        assert isinstance(subtracted, BinaryOp)
        self.assertIsInstance(subtracted.left, BinaryOp)
        self.assertEqual(subtracted.left.operator, "-")  # type: ignore[union-attr]

    def test_power_is_right_associative(self) -> None:
        node = parse("2 ** 3 ** 2")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertEqual(node.operator, "**")
        self.assertEqual(node.left.value, 2)  # type: ignore[union-attr]
        self.assertIsInstance(node.right, BinaryOp)
        assert isinstance(node.right, BinaryOp)
        self.assertEqual(node.right.operator, "**")
        self.assertEqual(node.right.right.value, 2)  # type: ignore[union-attr]

    def test_unary_minus_binds_looser_than_power(self) -> None:
        node = parse("-2 ** 2")
        self.assertIsInstance(node, UnaryOp)
        assert isinstance(node, UnaryOp)
        self.assertEqual(node.operator, "-")
        self.assertIsInstance(node.operand, BinaryOp)
        self.assertEqual(node.operand.operator, "**")  # type: ignore[union-attr]

        grouped = parse("(-2) ** 2")
        self.assertIsInstance(grouped, BinaryOp)
        assert isinstance(grouped, BinaryOp)
        self.assertIsInstance(grouped.left, UnaryOp)

    def test_power_accepts_unary_right_operand(self) -> None:
        node = parse("2 ** -2")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertIsInstance(node.right, UnaryOp)
        assert isinstance(node.right, UnaryOp)
        self.assertEqual(node.right.operator, "-")

    def test_chained_unary_operators_are_right_associative(self) -> None:
        node = parse("--+2")
        self.assertIsInstance(node, UnaryOp)
        assert isinstance(node, UnaryOp)
        self.assertEqual(node.operator, "-")
        self.assertIsInstance(node.operand, UnaryOp)
        self.assertIsInstance(node.operand.operand, UnaryOp)  # type: ignore[union-attr]
        self.assertEqual(node.operand.operand.operator, "+")  # type: ignore[union-attr]

    def test_logical_precedence_and_binds_tighter_than_or(self) -> None:
        node = parse("a or b and c or d")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertEqual(node.operator, "or")
        self.assertIsInstance(node.left, BinaryOp)
        assert isinstance(node.left, BinaryOp)
        self.assertEqual(node.left.operator, "or")
        self.assertIsInstance(node.left.right, BinaryOp)
        self.assertEqual(node.left.right.operator, "and")  # type: ignore[union-attr]

    def test_not_compares_below_comparison_but_above_and(self) -> None:
        comparison = parse("not a == b")
        self.assertIsInstance(comparison, UnaryOp)
        assert isinstance(comparison, UnaryOp)
        self.assertEqual(comparison.operator, "not")
        self.assertIsInstance(comparison.operand, BinaryOp)
        self.assertEqual(comparison.operand.operator, "==")  # type: ignore[union-attr]

        logical = parse("not a and b")
        self.assertIsInstance(logical, BinaryOp)
        assert isinstance(logical, BinaryOp)
        self.assertEqual(logical.operator, "and")
        self.assertIsInstance(logical.left, UnaryOp)

    def test_comparison_and_membership_operators_parse_left_associatively(self) -> None:
        chained = parse("1 < 2 < 3")
        self.assertIsInstance(chained, BinaryOp)
        assert isinstance(chained, BinaryOp)
        self.assertEqual(chained.operator, "<")
        self.assertIsInstance(chained.left, BinaryOp)
        self.assertEqual(chained.left.operator, "<")  # type: ignore[union-attr]

        membership = parse("a in b")
        self.assertEqual(membership.operator, "in")  # type: ignore[union-attr]
        not_membership = parse("a not in b")
        self.assertIsInstance(not_membership, BinaryOp)
        assert isinstance(not_membership, BinaryOp)
        self.assertEqual(not_membership.operator, "not in")

    def test_coalesce_is_lower_precedence_than_or_and_left_associative(self) -> None:
        node = parse("a or b ?? c or d")
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertEqual(node.operator, "??")
        self.assertIsInstance(node.left, BinaryOp)
        self.assertEqual(node.left.operator, "or")  # type: ignore[union-attr]
        self.assertIsInstance(node.right, BinaryOp)
        self.assertEqual(node.right.operator, "or")  # type: ignore[union-attr]

        chained = parse("a ?? b ?? c")
        self.assertIsInstance(chained, BinaryOp)
        assert isinstance(chained, BinaryOp)
        self.assertEqual(chained.operator, "??")
        self.assertIsInstance(chained.left, BinaryOp)
        self.assertEqual(chained.left.operator, "??")  # type: ignore[union-attr]

    def test_ternary_is_right_associative(self) -> None:
        node = parse("a ? b : c ? d : e")
        self.assertIsInstance(node, Ternary)
        assert isinstance(node, Ternary)
        self.assertEqual(node.condition.name, "a")  # type: ignore[union-attr]
        self.assertEqual(node.when_true.name, "b")  # type: ignore[union-attr]
        self.assertIsInstance(node.when_false, Ternary)
        nested = node.when_false
        assert isinstance(nested, Ternary)
        self.assertEqual(nested.condition.name, "c")  # type: ignore[union-attr]
        self.assertEqual(nested.when_false.name, "e")  # type: ignore[union-attr]

    def test_ternary_true_branch_can_contain_another_ternary(self) -> None:
        node = parse("a ? b ? c : d : e")
        self.assertIsInstance(node, Ternary)
        assert isinstance(node, Ternary)
        self.assertIsInstance(node.when_true, Ternary)
        self.assertEqual(node.when_false.name, "e")  # type: ignore[union-attr]

    def test_ternary_condition_uses_all_higher_precedence_operators(self) -> None:
        for source in ("a and b ? c : d", "a ?? b ? c : d", "a + b ? c : d"):
            with self.subTest(source=source):
                node = parse(source)
                self.assertIsInstance(node, Ternary)
                assert isinstance(node, Ternary)
                self.assertIsInstance(node.condition, BinaryOp)


class ParserErrorAndLimitTests(unittest.TestCase):
    def test_rejects_empty_input(self) -> None:
        with self.assertRaises(ParseError) as caught:
            parse("   ")
        error = caught.exception
        self.assertEqual(error.code, "EXPRESSION_PARSE_ERROR")
        self.assertEqual(error.position, SourcePosition(3, 1, 4))
        self.assertEqual(error.expected, ("expression",))
        self.assertEqual(error.found, "end of input")

    def test_rejects_trailing_tokens_after_expression(self) -> None:
        with self.assertRaises(ParseError) as caught:
            parse("1 2")
        self.assertEqual(caught.exception.position, SourcePosition(2, 1, 3))
        self.assertEqual(caught.exception.expected, ("end of input",))
        self.assertEqual(caught.exception.found, "'2'")

    def test_rejects_missing_delimiters_and_operands(self) -> None:
        sources = [
            "(1",
            "[1",
            "a ? b",
            "a ? b :",
            "a[",
            "f(1",
            "a.",
            "1 +",
        ]
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaises(ParseError):
                    parse(source)

    def test_rejects_malformed_argument_and_index_lists(self) -> None:
        for source in ("f(,)", "[,]", "a[1, 2]"):
            with self.subTest(source=source):
                with self.assertRaises(ParseError):
                    parse(source)

    def test_parser_constructor_validates_tokens_and_limits(self) -> None:
        with self.assertRaises(ValueError):
            Parser(tokenize("1")[:-1])
        tokens = tokenize("1")
        with self.assertRaises(ValueError):
            Parser(tokens, max_depth=0)
        with self.assertRaises(ValueError):
            Parser(tokens, max_nodes=0)

    def test_enforces_parse_nesting_depth(self) -> None:
        with self.assertRaises(ParseLimitError) as caught:
            parse("(" * 4 + "1" + ")" * 4, max_depth=3)
        self.assertEqual(caught.exception.code, "EXPRESSION_PARSE_LIMIT")
        self.assertIn("nesting", str(caught.exception).lower())

    def test_enforces_ast_depth_separately_from_grouping_depth(self) -> None:
        self.assertIsInstance(parse("1", max_depth=1), Literal)
        with self.assertRaises(ParseLimitError) as caught:
            parse("[1]", max_depth=1)
        self.assertIn("AST depth", str(caught.exception))

    def test_enforces_ast_node_limit(self) -> None:
        with self.assertRaises(ParseLimitError) as caught:
            parse("1 + 2", max_nodes=2)
        self.assertIn("node count", str(caught.exception).lower())
        self.assertIsInstance(parse("1 + 2", max_nodes=3), BinaryOp)

    def test_forwards_input_and_token_limits_to_lexer(self) -> None:
        with self.assertRaises(LexError):
            parse("123456", max_input_length=5)
        with self.assertRaises(LexError):
            parse("1 + 2 + 3", max_token_count=3)


class AstTraversalAndRenderingTests(unittest.TestCase):
    def test_iter_child_nodes_yields_children_in_source_order(self) -> None:
        node = parse("a ? f(b, c) : d[e]")
        children = list(iter_child_nodes(node))
        self.assertEqual(len(children), 3)
        self.assertIsInstance(children[0], Variable)
        self.assertIsInstance(children[1], Call)
        self.assertIsInstance(children[2], IndexAccess)
        self.assertEqual(children[0].name, "a")  # type: ignore[union-attr]

    def test_walk_yields_nodes_in_preorder(self) -> None:
        node = parse("1 + 2 * 3")
        visited = list(walk(node))
        self.assertIs(visited[0], node)
        self.assertEqual(len(visited), 5)
        self.assertEqual(visited[1].value, 1)  # type: ignore[union-attr]
        self.assertEqual(visited[2].operator, "*")  # type: ignore[union-attr]
        self.assertEqual(visited[3].value, 2)  # type: ignore[union-attr]
        self.assertEqual(visited[4].value, 3)  # type: ignore[union-attr]

    def test_to_source_preserves_precedence_and_associativity(self) -> None:
        cases = {
            "1 + 2 * 3": "1 + 2 * 3",
            "(1 + 2) * 3": "(1 + 2) * 3",
            "(2 ** 3) ** 2": "(2 ** 3) ** 2",
            "2 ** 3 ** 2": "2 ** 3 ** 2",
            "2 ** (-2)": "2 ** (-2)",
            "-(2 ** 3)": "-2 ** 3",
            "(-2) ** 3": "(-2) ** 3",
            "a ? (b ? c : d) : e": "a ? b ? c : d : e",
            "(a ? b : c) ? d : e": "(a ? b : c) ? d : e",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(to_source(parse(source)), expected)

    def test_to_source_renders_lists_calls_paths_and_strings(self) -> None:
        source = 'f(1, [2, 3], d["a"].b[0], "line\\nbreak")'
        self.assertEqual(to_source(parse(source)), source)
        self.assertEqual(to_source(parse("a['key']")), 'a["key"]')

    def test_to_source_is_idempotent_and_parseable(self) -> None:
        sources = [
            "1 + 2 * 3",
            "(1 + 2) * 3",
            "2 ** 3 ** 2",
            "(2 ** 3) ** 2",
            "-2 ** 2",
            "(-2) ** 2",
            "a and (b or c)",
            "a ? b : c ? d : e",
            "a[1 + 2].b",
            'f([1, 2], d["x"])',
            "not (a == b)",
        ]
        for source in sources:
            with self.subTest(source=source):
                rendered = to_source(parse(source))
                self.assertEqual(to_source(parse(rendered)), rendered)


class VariableCollectionTests(unittest.TestCase):
    def test_collects_maximal_paths_and_index_variables_in_order(self) -> None:
        node = parse("cost * foo.bar[baz].qux + total")
        references = collect_variable_references(node)
        self.assertEqual(
            [(reference.root, reference.path) for reference in references],
            [
                ("cost", "cost"),
                ("foo", "foo.bar[baz].qux"),
                ("baz", "baz"),
                ("total", "total"),
            ],
        )
        self.assertEqual(
            collect_variable_roots(node), frozenset({"cost", "foo", "baz", "total"})
        )
        self.assertEqual(
            collect_variable_paths(node),
            frozenset({"cost", "foo.bar[baz].qux", "baz", "total"}),
        )

    def test_collects_nested_dynamic_index_expressions_left_to_right(self) -> None:
        node = parse('a["key"][b][c[0]]')
        references = collect_variable_references(node)
        self.assertEqual(
            [reference.path for reference in references],
            ['a["key"][b][c[0]]', "b", "c[0]"],
        )

    def test_function_names_are_not_collected_as_variables(self) -> None:
        node = parse("len(items) + upper(name)")
        self.assertEqual(
            [reference.path for reference in collect_variable_references(node)],
            ["items", "name"],
        )
        self.assertEqual(collect_variable_roots(node), frozenset({"items", "name"}))

    def test_collect_variables_is_alias_for_reference_collector(self) -> None:
        self.assertIs(collect_variables, collect_variable_references)


class ConstantFoldingTests(unittest.TestCase):
    def assert_folded_value(self, source: str, expected: object) -> None:
        folded = fold_constants(parse(source))
        self.assertIsInstance(folded, Literal)
        assert isinstance(folded, Literal)
        self.assertEqual(folded.value, expected)
        self.assertIs(type(folded.value), type(expected))

    def test_folds_arithmetic_and_string_operations(self) -> None:
        self.assert_folded_value("1 + 2 * 3", 7)
        self.assert_folded_value("7 // 2", 3)
        self.assert_folded_value("7 % 4", 3)
        self.assert_folded_value("2 ** 8", 256)
        self.assert_folded_value("'left' + 'right'", "leftright")

    def test_folds_unary_and_comparison_operations(self) -> None:
        self.assert_folded_value("not 0", True)
        self.assert_folded_value("-5", -5)
        self.assert_folded_value("+3.5", 3.5)
        self.assert_folded_value("2 < 3", True)
        self.assert_folded_value("true == 1", False)
        self.assert_folded_value("'x' not in 'xyz'", False)

    def test_folds_short_circuit_logical_coalesce_and_ternary(self) -> None:
        self.assert_folded_value("false and missing", False)
        self.assert_folded_value("true and 5", True)
        self.assert_folded_value("true or missing", True)
        self.assert_folded_value("1 ?? missing", 1)
        self.assert_folded_value("null ?? 5", 5)
        self.assert_folded_value("true ? 1 : missing", 1)
        self.assert_folded_value("false ? missing : 2", 2)

        coalesce = fold_constants(parse("null ?? missing"))
        self.assertIsInstance(coalesce, Variable)
        self.assertEqual(coalesce.name, "missing")  # type: ignore[union-attr]

    def test_partially_folds_runtime_dependent_expressions(self) -> None:
        node = fold_constants(parse("x + (1 + 2)"))
        self.assertIsInstance(node, BinaryOp)
        assert isinstance(node, BinaryOp)
        self.assertIsInstance(node.left, Variable)
        self.assertIsInstance(node.right, Literal)
        self.assertEqual(node.right.value, 3)  # type: ignore[union-attr]

    def test_partially_folds_logical_operand_dependencies(self) -> None:
        logical = fold_constants(parse("(1 + 2) and x"))
        self.assertIsInstance(logical, BinaryOp)
        assert isinstance(logical, BinaryOp)
        self.assertEqual(logical.operator, "and")
        self.assertIsInstance(logical.left, Literal)
        self.assertEqual(logical.left.value, 3)  # type: ignore[union-attr]
        self.assertIsInstance(logical.right, Variable)

        disjunction = fold_constants(parse("(1 - 1) or x"))
        self.assertIsInstance(disjunction, BinaryOp)
        assert isinstance(disjunction, BinaryOp)
        self.assertEqual(disjunction.operator, "or")
        self.assertIsInstance(disjunction.left, Literal)
        self.assertEqual(disjunction.left.value, 0)  # type: ignore[union-attr]
        self.assertIsInstance(disjunction.right, Variable)

    def test_does_not_fold_calls_or_unsafe_operations(self) -> None:
        call = fold_constants(parse("len([1 + 2])"))
        self.assertIsInstance(call, Call)
        assert isinstance(call, Call)
        self.assertIsInstance(call.arguments[0], ListLiteral)
        self.assertIsInstance(call.arguments[0].items[0], Literal)  # type: ignore[union-attr]

        sources = ("1 / 0", "'a' + 1", "2 ** 100", "2 ** 65.0", "(-1) ** 0.5")
        for source in sources:
            with self.subTest(source=source):
                folded = fold_constants(parse(source))
                self.assertIsInstance(folded, BinaryOp)

        large_division_source = "9" * 200 + " * " + "9" * 200 + " / 1"
        large_division = fold_constants(parse(large_division_source))
        self.assertIsInstance(large_division, BinaryOp)


if __name__ == "__main__":
    unittest.main()

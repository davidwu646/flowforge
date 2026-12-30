"""Tests for expression evaluation, sandboxing, and template rendering."""

from __future__ import annotations

import unittest

from flowforge.expressions import (
    EvaluationError,
    Evaluator,
    EvaluatorLimits,
    FunctionLimits,
    FunctionRegistry,
    LexError,
    MissingMode,
    MissingVariableError,
    ParseLimitError,
    ResultSizeError,
    SandboxLimitError,
    StepLimitError,
    TemplateError,
    TypeEvaluationError,
    create_builtin_registry,
    evaluate,
    evaluate_ast,
    parse,
    render_template,
)


class EvaluationCoreTests(unittest.TestCase):
    def test_arithmetic_and_numeric_types(self) -> None:
        self.assertEqual(evaluate("1 + 2 * 3"), 7)
        self.assertEqual(evaluate("7 / 2"), 3.5)
        self.assertEqual(evaluate("-7 // 2"), -4)
        self.assertEqual(evaluate("-7 % 2"), 1)
        self.assertEqual(evaluate("2 ** 10"), 1024)
        self.assertEqual(evaluate("2 ** -2"), 0.25)

    def test_unary_operators(self) -> None:
        self.assertEqual(evaluate("-x", {"x": 3}), -3)
        self.assertEqual(evaluate("+x", {"x": 2.5}), 2.5)
        self.assertTrue(evaluate("not ''"))
        self.assertFalse(evaluate("not 1"))

    def test_string_and_list_concatenation(self) -> None:
        self.assertEqual(evaluate("'a' + 'b'"), "ab")
        self.assertEqual(evaluate("[1, 2] + [3]"), [1, 2, 3])
        self.assertEqual(evaluate("items + [3]", {"items": (1, 2)}), [1, 2, 3])

    def test_logical_operators_return_booleans_and_short_circuit(self) -> None:
        registry = create_builtin_registry()
        calls: list[str] = []

        def touch() -> str:
            calls.append("called")
            return "value"

        registry.register("touch", touch)
        self.assertFalse(evaluate("false and touch()", functions=registry))
        self.assertTrue(evaluate("true or touch()", functions=registry))
        self.assertEqual(calls, [])
        self.assertTrue(evaluate("true and touch()", functions=registry))
        self.assertEqual(calls, ["called"])

    def test_logical_truth_table_returns_booleans(self) -> None:
        self.assertFalse(evaluate("0 and 2"))
        self.assertFalse(evaluate("2 and 0"))
        self.assertTrue(evaluate("2 and 3"))
        self.assertTrue(evaluate("0 or 3"))
        self.assertTrue(evaluate("[] or 'x'"))
        self.assertFalse(evaluate("null or false"))

    def test_ternary_selects_only_one_branch(self) -> None:
        self.assertEqual(evaluate("true ? 1 : 2"), 1)
        self.assertEqual(evaluate("false ? 1 : 2"), 2)
        self.assertEqual(evaluate("true ? 1 : missing"), 1)
        self.assertEqual(evaluate("false ? missing : 2"), 2)

    def test_ternary_uses_documented_truthiness(self) -> None:
        false_values = (None, False, 0, 0.0, "", [], {})
        true_values = (True, 1, -1, 0.5, "0", [0], {"a": 1})
        for value in false_values:
            with self.subTest(value=value):
                self.assertEqual(evaluate("flag ? 1 : 2", {"flag": value}), 2)
        for value in true_values:
            with self.subTest(value=value):
                self.assertEqual(evaluate("flag ? 1 : 2", {"flag": value}), 1)

    def test_coalesce_short_circuits_and_treats_null_as_missing(self) -> None:
        registry = create_builtin_registry()
        calls: list[str] = []
        registry.register("touch", lambda: calls.append("x") or "value")
        self.assertEqual(evaluate("null ?? 5"), 5)
        self.assertEqual(evaluate("0 ?? 5"), 0)
        self.assertIs(evaluate("false ?? 5"), False)
        self.assertEqual(evaluate("5 ?? touch()", functions=registry), 5)
        self.assertEqual(calls, [])
        self.assertEqual(
            evaluate("missing ?? 5", missing_mode=MissingMode.LENIENT), 5
        )
        with self.assertRaises(MissingVariableError):
            evaluate("missing ?? 5")

    def test_equality_handles_numeric_coercion_and_structural_values(self) -> None:
        self.assertTrue(evaluate("1 == 1.0"))
        self.assertTrue(evaluate("1 != 2"))
        self.assertFalse(evaluate("true == 1"))
        self.assertTrue(evaluate("true != 1"))
        self.assertTrue(evaluate("a == b", {"a": [1, {"x": 2}], "b": [1, {"x": 2}]}))
        self.assertTrue(evaluate("a == b", {"a": {"x": 1}, "b": {"x": 1.0}}))
        self.assertFalse(evaluate("a == b", {"a": {"x": 1}, "b": {"x": 1, "y": 2}}))
        self.assertFalse(evaluate("a == b", {"a": [1], "b": (1,)}))

    def test_membership_for_strings_lists_and_dicts(self) -> None:
        self.assertTrue(evaluate("'b' in 'abc'"))
        self.assertTrue(evaluate("'z' not in 'abc'"))
        self.assertFalse(evaluate("'a' not in 'abc'"))
        self.assertTrue(evaluate("2 in [1, 2, 3]"))
        self.assertTrue(evaluate("1 not in [2, 3]"))
        self.assertTrue(evaluate("'a' in data", {"data": {"a": 1}}))
        self.assertTrue(evaluate("'b' not in data", {"data": {"a": 1}}))

    def test_order_comparisons_for_numbers_and_strings(self) -> None:
        self.assertTrue(evaluate("1 < 2"))
        self.assertTrue(evaluate("2 <= 2"))
        self.assertTrue(evaluate("3 > 2.5"))
        self.assertTrue(evaluate("'a' < 'b'"))
        self.assertTrue(evaluate("'b' >= 'b'"))

    def test_numeric_type_and_domain_errors(self) -> None:
        for source in ("'a' - 1", "1 + 'a'", "-'a'", "[] + 1"):
            with self.subTest(source=source):
                with self.assertRaises(TypeEvaluationError):
                    evaluate(source)
        for source in ("true < 2", "1 < '2'", "1 in 2", "1 in '123'"):
            with self.subTest(source=source):
                with self.assertRaises(TypeEvaluationError):
                    evaluate(source)

    def test_division_modulo_by_zero_and_complex_power_errors(self) -> None:
        for source in ("1 / 0", "1 // 0", "1 % 0", "0 ** -1"):
            with self.subTest(source=source):
                with self.assertRaises(EvaluationError):
                    evaluate(source)
        with self.assertRaises(TypeEvaluationError):
            evaluate("(-1) ** 0.5")

    def test_large_integer_true_division_overflow_is_typed(self) -> None:
        source = "9" * 200 + " * " + "9" * 200 + " / 1"
        with self.assertRaises(EvaluationError):
            evaluate(source, optimize=True)
        with self.assertRaises(EvaluationError):
            evaluate(source, optimize=False)

    def test_non_finite_context_values_are_rejected(self) -> None:
        with self.assertRaises(TypeEvaluationError):
            evaluate("x + 1", {"x": float("inf")})
        with self.assertRaises(TypeEvaluationError):
            evaluate("x", {"x": float("nan")})

    def test_invalid_truthiness_for_opaque_context_value_is_rejected(self) -> None:
        with self.assertRaises(TypeEvaluationError):
            evaluate("flag ? 1 : 2", {"flag": object()})


class AccessAndMissingTests(unittest.TestCase):
    def test_dotted_dict_and_index_access(self) -> None:
        context = {
            "input": {
                "user": {"name": "Ada", "roles": ["admin", "editor"]},
                "items": ("zero", "one"),
            }
        }
        self.assertEqual(evaluate("input.user.name", context), "Ada")
        self.assertEqual(evaluate("input.user.roles[-1]", context), "editor")
        self.assertEqual(evaluate("input.user.roles[0]", context), "admin")
        self.assertEqual(evaluate("input.items[1]", context), "one")
        self.assertEqual(evaluate("'abc'[1]", context), "b")

    def test_mapping_bracket_lookup_and_tuple_context(self) -> None:
        context = {"data": {"a.b": 3, 2: "two"}, "pair": (4, 5)}
        self.assertEqual(evaluate('data["a.b"]', context), 3)
        self.assertEqual(evaluate("data[2]", context), "two")
        self.assertEqual(evaluate("pair[0]", context), 4)
        self.assertEqual(evaluate("pair.length", context), 2)
        self.assertEqual(evaluate("[1, 2].length"), 2)
        self.assertEqual(evaluate("[].length"), 0)

    def test_missing_variable_strict_and_lenient(self) -> None:
        with self.assertRaises(MissingVariableError) as caught:
            evaluate("missing")
        self.assertEqual(caught.exception.code, "EXPRESSION_MISSING_VARIABLE")
        self.assertEqual(caught.exception.details["variable"], "missing")
        self.assertIsNone(evaluate("missing", missing_mode="lenient"))

    def test_missing_nested_path_reports_rendered_path(self) -> None:
        with self.assertRaises(MissingVariableError) as caught:
            evaluate("data.user.name", {"data": {"user": {}}})
        self.assertEqual(caught.exception.details["path"], "data.user.name")

    def test_missing_dict_key_and_sequence_index_strict_and_lenient(self) -> None:
        with self.assertRaises(MissingVariableError):
            evaluate('data["missing"]', {"data": {}})
        self.assertIsNone(
            evaluate('data["missing"]', {"data": {}}, missing_mode="lenient")
        )
        with self.assertRaises(EvaluationError):
            evaluate("items[5]", {"items": [1]})
        self.assertIsNone(
            evaluate("items[5]", {"items": [1]}, missing_mode="lenient")
        )

    def test_missing_values_propagate_through_access_in_lenient_mode(self) -> None:
        self.assertIsNone(
            evaluate("missing.child[0]", missing_mode="lenient")
        )
        self.assertEqual(
            evaluate('missing.child ?? "fallback"', missing_mode="lenient"),
            "fallback",
        )

    def test_dot_access_never_resolves_python_methods_or_attributes(self) -> None:
        with self.assertRaises(MissingVariableError):
            evaluate("obj.upper", {"obj": {"x": 1}})
        with self.assertRaises(TypeEvaluationError):
            evaluate("'abc'.length")
        with self.assertRaises(TypeEvaluationError):
            evaluate("items.unknown", {"items": [1, 2]})
        with self.assertRaises(TypeEvaluationError):
            evaluate("obj.real", {"obj": 1.5})

    def test_private_and_dunder_variables_are_blocked(self) -> None:
        for name in ("_secret", "__class__", "_"):
            with self.subTest(name=name):
                with self.assertRaises(SandboxLimitError):
                    evaluate(name, {name: "sensitive"})

    def test_private_and_dunder_dictionary_attributes_are_blocked(self) -> None:
        context = {"data": {"__class__": "secret", "_private": "secret"}}
        for source in ("data.__class__", "data._private"):
            with self.subTest(source=source):
                with self.assertRaises(SandboxLimitError):
                    evaluate(source, context)

    def test_private_attribute_is_blocked_even_on_missing_target_in_lenient_mode(self) -> None:
        for source in ("missing.__class__", "missing._private"):
            with self.subTest(source=source):
                with self.assertRaises(SandboxLimitError):
                    evaluate(source, missing_mode="lenient")

    def test_private_attribute_is_rejected_before_target_evaluation(self) -> None:
        calls: list[str] = []
        registry = create_builtin_registry()
        registry.register("touch", lambda: calls.append("called") or {})
        with self.assertRaises(SandboxLimitError):
            evaluate("touch().__class__", functions=registry)
        self.assertEqual(calls, [])

    def test_bracket_lookup_of_dunder_key_is_inert_mapping_data(self) -> None:
        self.assertEqual(
            evaluate('data["__class__"]', {"data": {"__class__": "stored"}}),
            "stored",
        )

    def test_index_type_and_key_errors(self) -> None:
        for source in ("items[1.0]", "items[true]", "items['0']"):
            with self.subTest(source=source):
                with self.assertRaises(TypeEvaluationError):
                    evaluate(source, {"items": [1, 2]})
        with self.assertRaises(TypeEvaluationError):
            evaluate("data[[1]]", {"data": {}})
        with self.assertRaises(TypeEvaluationError):
            evaluate("1[0]", {})

    def test_unhashable_composite_dict_keys_raise_type_error(self) -> None:
        registry = create_builtin_registry()
        registry.register("bad_key", lambda: (1, []))
        for source in ("data[bad_key()]", "bad_key() in data"):
            with self.subTest(source=source):
                with self.assertRaises(TypeEvaluationError):
                    evaluate(source, {"data": {}}, functions=registry)

    def test_evaluator_copies_context_mapping(self) -> None:
        context = {"x": 1}
        evaluator = Evaluator(parse("x"), context=context)
        context["x"] = 2
        self.assertEqual(evaluator.evaluate(), 1)


class SandboxAndLimitTests(unittest.TestCase):
    def test_optimization_changes_step_count(self) -> None:
        unoptimized = Evaluator(parse("1 + 2"), optimize=False)
        self.assertEqual(unoptimized.evaluate(), 3)
        self.assertEqual(unoptimized.steps, 3)

        optimized = Evaluator(parse("1 + 2"), optimize=True)
        self.assertEqual(optimized.evaluate(), 3)
        self.assertEqual(optimized.steps, 1)

    def test_step_limit_raises_with_budget_details(self) -> None:
        ast = parse("1 + 2 + 3")
        evaluator = Evaluator(
            ast,
            limits=EvaluatorLimits(max_steps=2),
            optimize=False,
        )
        with self.assertRaises(StepLimitError) as caught:
            evaluator.evaluate()
        self.assertEqual(caught.exception.code, "EXPRESSION_STEP_LIMIT")
        self.assertEqual(caught.exception.details["limit"], 2)
        self.assertEqual(caught.exception.details["steps"], 3)

    def test_evaluation_depth_limit_applies_to_existing_ast(self) -> None:
        ast = parse("1 + 2")
        with self.assertRaises(SandboxLimitError) as caught:
            evaluate_ast(ast, limits=EvaluatorLimits(max_depth=1))
        self.assertIn("AST depth", str(caught.exception))

    def test_evaluate_applies_parse_input_token_depth_and_node_limits(self) -> None:
        cases = [
            ("1234", EvaluatorLimits(max_input_length=3), LexError),
            ("1 + 2", EvaluatorLimits(max_token_count=2), LexError),
            ("[1]", EvaluatorLimits(max_depth=1), ParseLimitError),
            ("1 + 2", EvaluatorLimits(max_nodes=2), ParseLimitError),
        ]
        for source, limits, error_type in cases:
            with self.subTest(source=source, limits=limits):
                with self.assertRaises(error_type):
                    evaluate(source, limits=limits)

    def test_power_exponent_limit_is_enforced_with_optimization(self) -> None:
        self.assertEqual(evaluate("2 ** 64"), 2**64)
        with self.assertRaises(SandboxLimitError):
            evaluate("2 ** 65")
        with self.assertRaises(SandboxLimitError):
            evaluate("2 ** 65.0")
        with self.assertRaises(SandboxLimitError):
            evaluate(
                "2 ** 3",
                limits=EvaluatorLimits(max_power_exponent=2),
                optimize=True,
            )
        with self.assertRaises(SandboxLimitError):
            evaluate(
                "2 ** 3.0",
                limits=EvaluatorLimits(max_power_exponent=2),
                optimize=True,
            )

    def test_zero_power_limit_allows_only_zero_exponent(self) -> None:
        limits = EvaluatorLimits(max_power_exponent=0)
        self.assertEqual(evaluate("5 ** 0", limits=limits), 1)
        with self.assertRaises(SandboxLimitError):
            evaluate("5 ** 1", limits=limits)

    def test_string_concatenation_limit(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_string_length=3)
        )
        with self.assertRaises(ResultSizeError):
            evaluate("'abcd' + 'ef'", limits=limits)
        self.assertEqual(evaluate("'a' + 'b'", limits=limits), "ab")

    def test_constant_folding_respects_custom_size_limits(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(
                max_string_length=3,
                max_integer_bits=8,
            )
        )
        with self.assertRaises(ResultSizeError):
            evaluate("'aa' + 'bb' == 'aabb'", limits=limits, optimize=True)
        with self.assertRaises(ResultSizeError):
            evaluate("(200 + 100) - 300 == 0", limits=limits, optimize=True)

    def test_list_literal_and_concatenation_item_limits(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_collection_items=2)
        )
        with self.assertRaises(ResultSizeError):
            evaluate("[1, 2, 3]", limits=limits)
        self.assertEqual(evaluate("[1, 2]", limits=limits), [1, 2])

        concat_limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_collection_items=3)
        )
        with self.assertRaises(ResultSizeError):
            evaluate("[1, 2] + [3, 4]", limits=concat_limits)

    def test_integer_bit_limit(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_integer_bits=8)
        )
        with self.assertRaises(ResultSizeError):
            evaluate("200 + 100", limits=limits)
        self.assertEqual(evaluate("100 + 20", limits=limits), 120)

    def test_result_bytes_limit(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_result_bytes=2)
        )
        with self.assertRaises(ResultSizeError):
            evaluate("'abc'", limits=limits)

    def test_collection_nesting_limit(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_collection_depth=1)
        )
        self.assertEqual(evaluate("[1, 2]", limits=limits), [1, 2])
        with self.assertRaises(ResultSizeError):
            evaluate("[[1]]", limits=limits)

    def test_opaque_result_types_are_rejected(self) -> None:
        with self.assertRaises(TypeEvaluationError):
            evaluate("value", {"value": object()})

    def test_cyclic_context_values_finish_within_value_limits(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        result = evaluate("cycle", {"cycle": cycle})
        self.assertIs(result, cycle)


class EvaluatorApiTests(unittest.TestCase):
    def test_evaluator_limits_validation(self) -> None:
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_steps=0)
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_input_length=-1)
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_token_count=-1)
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_depth=0)
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_nodes=0)
        with self.assertRaises(ValueError):
            EvaluatorLimits(max_power_exponent=-1)
        with self.assertRaises(TypeError):
            EvaluatorLimits(function_limits={})  # type: ignore[arg-type]

    def test_evaluator_constructor_validation(self) -> None:
        with self.assertRaises(TypeError):
            Evaluator("1")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            Evaluator(parse("1"), functions=object())  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            Evaluator(parse("1"), limits=object())  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            Evaluator(parse("1"), missing_mode="unknown")
        with self.assertRaises(TypeError):
            Evaluator(parse("1"), optimize=1)  # type: ignore[arg-type]

    def test_missing_mode_accepts_enum_and_string(self) -> None:
        self.assertIsNone(evaluate("missing", missing_mode=MissingMode.LENIENT))
        self.assertIsNone(evaluate("missing", missing_mode="lenient"))
        with self.assertRaises(MissingVariableError):
            evaluate("missing", missing_mode="strict")

    def test_evaluate_ast_matches_evaluate(self) -> None:
        ast = parse("a * 2 + 1")
        self.assertEqual(evaluate_ast(ast, {"a": 4}), 9)
        self.assertEqual(evaluate("a * 2 + 1", {"a": 4}), 9)


class TemplateRenderingTests(unittest.TestCase):
    def test_renders_plain_text_empty_template_and_literal_single_braces(self) -> None:
        self.assertEqual(render_template(""), "")
        self.assertEqual(render_template("plain {text}"), "plain {text}")

    def test_renders_supported_interpolation_types(self) -> None:
        context = {
            "text": "world",
            "number": 3,
            "float": 1.5,
            "flag": True,
            "nothing": None,
            "items": [1, "a"],
            "mapping": {"k": 1},
        }
        template = "{{text}}|{{ number }}|{{float}}|{{flag}}|{{nothing}}|{{items}}|{{mapping}}"
        self.assertEqual(
            render_template(template, context),
            'world|3|1.5|true||[1,"a"]|{"k":1}',
        )

    def test_renders_multiple_placeholders_and_closing_braces_inside_strings(self) -> None:
        self.assertEqual(render_template("{{a}}-{{b}}", {"a": 1, "b": 2}), "1-2")
        self.assertEqual(render_template('{{ "}}" }}'), "}}")

    def test_missing_template_variable_modes(self) -> None:
        with self.assertRaises(MissingVariableError):
            render_template("x={{missing}}")
        self.assertEqual(
            render_template("x={{missing}}", missing_mode="lenient"), "x="
        )

    def test_html_escaping_for_true_and_html_string(self) -> None:
        context = {"value": "<a href=\"x\">'&"}
        expected = "<b>&lt;a href=&quot;x&quot;&gt;&#x27;&amp;</b>"
        self.assertEqual(render_template("<b>{{ value }}</b>", context, escape=True), expected)
        self.assertEqual(render_template("<b>{{ value }}</b>", context, escape="html"), expected)

    def test_literal_template_text_is_never_escaped(self) -> None:
        self.assertEqual(
            render_template("<b>{{ value }}</b>", {"value": "<i>"}, escape="html"),
            "<b>&lt;i&gt;</b>",
        )

    def test_json_escaping_renders_raw_json_values(self) -> None:
        context = {"text": "a", "number": 1, "flag": True, "nothing": None, "items": [1, 2]}
        template = "{{text}}|{{number}}|{{flag}}|{{nothing}}|{{items}}"
        self.assertEqual(
            render_template(template, context, escape="json"),
            '"a"|1|true|null|[1,2]',
        )

    def test_callable_escaping_and_return_type_validation(self) -> None:
        self.assertEqual(
            render_template("{{value}}", {"value": "abc"}, escape=str.upper),
            "ABC",
        )
        with self.assertRaises(TemplateError):
            render_template("{{value}}", {"value": "abc"}, escape=lambda _: 1)  # type: ignore[return-value]

    def test_json_escaping_rejects_non_json_values_with_expression_error(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        with self.assertRaises(TypeEvaluationError):
            render_template("{{value}}", {"value": cycle}, escape="json")
        with self.assertRaises(TypeEvaluationError):
            render_template("{{value}}", {"value": {("a", "b"): 1}}, escape="json")

    def test_template_syntax_errors(self) -> None:
        cases = ["before }} after", "{{value", "{{}}", "{{   }}"]
        for template in cases:
            with self.subTest(template=template):
                with self.assertRaises(TemplateError):
                    render_template(template, {"value": 1})

    def test_unexpected_closing_brace_reports_position(self) -> None:
        with self.assertRaises(TemplateError) as caught:
            render_template("plain }}")
        self.assertEqual(caught.exception.code, "EXPRESSION_TEMPLATE_ERROR")
        self.assertEqual(caught.exception.position.column, 7)

    def test_interpolation_count_limit(self) -> None:
        self.assertEqual(render_template("{{1}}{{2}}", max_interpolations=2), "12")
        with self.assertRaises(TemplateError):
            render_template("{{1}}{{2}}", max_interpolations=1)

    def test_template_input_length_limit(self) -> None:
        limits = EvaluatorLimits(max_input_length=3)
        with self.assertRaises(TemplateError):
            render_template("abcd", limits=limits)
        self.assertEqual(render_template("abc", limits=limits), "abc")

    def test_rendered_output_and_interpolation_value_length_limits(self) -> None:
        limits = EvaluatorLimits(
            function_limits=FunctionLimits(max_string_length=4)
        )
        with self.assertRaises(ResultSizeError):
            render_template("ab{{x}}", {"x": "cde"}, limits=limits)
        with self.assertRaises(ResultSizeError):
            render_template("{{x}}", {"x": "abcde"}, limits=limits)

    def test_render_template_argument_validation(self) -> None:
        with self.assertRaises(TypeError):
            render_template(1)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            render_template("x", escape=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            render_template("x", escape="xml")
        with self.assertRaises(ValueError):
            render_template("x", max_interpolations=-1)
        with self.assertRaises(ValueError):
            render_template("x", max_interpolations=True)
        with self.assertRaises(TypeError):
            render_template("x", limits="invalid")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            render_template("x", functions=object())  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            render_template("x", missing_mode="invalid")
        with self.assertRaises(TypeError):
            render_template("x", optimize=1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

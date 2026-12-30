"""Tests for builtin functions, custom registries, and value helpers."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timezone

from flowforge.expressions import (
    BUILTIN_FUNCTION_NAMES,
    DEFAULT_MAX_COLLECTION_DEPTH,
    DEFAULT_MAX_COLLECTION_ITEMS,
    DEFAULT_MAX_INTEGER_BITS,
    DEFAULT_MAX_POWER_EXPONENT,
    DEFAULT_MAX_RESULT_BYTES,
    DEFAULT_MAX_STRING_LENGTH,
    MAX_FUNCTION_NAME_LENGTH,
    EvaluatorLimits,
    FunctionArityError,
    FunctionError,
    FunctionLimits,
    FunctionRegistrationError,
    FunctionRegistry,
    FunctionSpec,
    FunctionTypeError,
    ResultSizeError,
    SandboxLimitError,
    SourcePosition,
    TypeEvaluationError,
    UnknownFunctionError,
    check_value_limits,
    create_builtin_registry,
    evaluate,
    is_finite_number,
    is_number,
    is_truthy,
    type_name,
    values_equal,
)


class ValueHelperTests(unittest.TestCase):
    def test_type_name_for_builtin_and_custom_values(self) -> None:
        cases = [
            (None, "null"),
            (True, "bool"),
            (False, "bool"),
            (1, "int"),
            (1.0, "float"),
            ("x", "str"),
            ([], "list"),
            ({}, "dict"),
            ((), "tuple"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(type_name(value), expected)

        class Thing:
            pass

        class MyList(list):
            pass

        self.assertEqual(type_name(Thing()), "Thing")
        self.assertEqual(type_name(MyList()), "MyList")

    def test_number_predicates_exclude_booleans_and_non_finite_floats(self) -> None:
        self.assertTrue(is_number(1))
        self.assertTrue(is_number(1.5))
        self.assertFalse(is_number(True))
        self.assertFalse(is_number("1"))
        self.assertTrue(is_finite_number(10**100))
        self.assertTrue(is_finite_number(1.25))
        self.assertFalse(is_finite_number(float("inf")))
        self.assertFalse(is_finite_number(float("nan")))
        self.assertFalse(is_finite_number(True))

    def test_values_equal_numeric_bool_and_structural_semantics(self) -> None:
        self.assertTrue(values_equal(1, 1.0))
        self.assertFalse(values_equal(True, 1))
        self.assertTrue(values_equal("x", "x"))
        self.assertTrue(values_equal([1, {"a": 2}], [1.0, {"a": 2}]))
        self.assertFalse(values_equal([1], (1,)))
        self.assertFalse(values_equal({"a": 1}, {"a": 1.0, "b": 2}))

    def test_values_equal_handles_cycles_and_unsupported_objects(self) -> None:
        left: list[object] = []
        right: list[object] = []
        left.append(left)
        right.append(right)
        self.assertTrue(values_equal(left, right))

        sentinel = object()
        self.assertTrue(values_equal(sentinel, sentinel))
        self.assertFalse(values_equal(sentinel, object()))

    def test_values_equal_enforces_comparison_budget(self) -> None:
        with self.assertRaises(SandboxLimitError):
            values_equal([1], [1], max_comparisons=1)
        self.assertTrue(values_equal([1], [1], max_comparisons=2))

    def test_is_truthy_covers_all_supported_collection_and_scalar_types(self) -> None:
        for value in (None, False, 0, 0.0, "", [], {}, ()):
            with self.subTest(value=value):
                self.assertFalse(is_truthy(value))
        for value in (True, 1, -1, 0.5, "x", [0], {"a": 1}, (0,)):
            with self.subTest(value=value):
                self.assertTrue(is_truthy(value))

    def test_is_truthy_rejects_opaque_and_non_finite_values(self) -> None:
        with self.assertRaises(TypeEvaluationError):
            is_truthy(object())
        with self.assertRaises(TypeEvaluationError):
            is_truthy(float("nan"))

    def test_check_value_limits_accepts_bounded_nested_values(self) -> None:
        check_value_limits(
            {"a": [1, 2.5, "x", True, None]},
            limits=FunctionLimits(),
        )
        check_value_limits(
            object(),
            limits=FunctionLimits(),
            allow_opaque=True,
        )

    def test_check_value_limits_rejects_string_integer_and_byte_overflows(self) -> None:
        limits = FunctionLimits(
            max_string_length=3,
            max_integer_bits=8,
            max_result_bytes=20,
        )
        with self.assertRaises(ResultSizeError):
            check_value_limits("abcd", limits=limits)
        with self.assertRaises(ResultSizeError):
            check_value_limits(300, limits=limits)
        with self.assertRaises(ResultSizeError):
            check_value_limits("x", limits=FunctionLimits(max_result_bytes=0))

    def test_check_value_limits_rejects_collection_items_and_depth(self) -> None:
        item_limits = FunctionLimits(max_collection_items=2)
        with self.assertRaises(ResultSizeError):
            check_value_limits([1, 2, 3], limits=item_limits)
        with self.assertRaises(ResultSizeError):
            check_value_limits({"a": 1, "b": 2, "c": 3}, limits=item_limits)

        depth_limits = FunctionLimits(max_collection_depth=1)
        check_value_limits([1], limits=depth_limits)
        with self.assertRaises(ResultSizeError):
            check_value_limits([[1]], limits=depth_limits)

    def test_check_value_limits_rejects_nonfinite_and_opaque_values(self) -> None:
        with self.assertRaises(TypeEvaluationError):
            check_value_limits(float("inf"), limits=FunctionLimits())
        with self.assertRaises(TypeEvaluationError):
            check_value_limits(object(), limits=FunctionLimits())
        with self.assertRaises(TypeEvaluationError):
            check_value_limits({object(): 1}, limits=FunctionLimits())

    def test_check_value_limits_handles_cycles_once(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        check_value_limits(cycle, limits=FunctionLimits(max_collection_depth=1))

    def test_function_limits_validation(self) -> None:
        self.assertEqual(DEFAULT_MAX_STRING_LENGTH, 10_000)
        self.assertEqual(DEFAULT_MAX_COLLECTION_ITEMS, 1_000)
        self.assertEqual(DEFAULT_MAX_COLLECTION_DEPTH, 64)
        self.assertEqual(DEFAULT_MAX_RESULT_BYTES, 100_000)
        self.assertEqual(DEFAULT_MAX_INTEGER_BITS, 4_096)
        self.assertEqual(DEFAULT_MAX_POWER_EXPONENT, 64)
        with self.assertRaises(ValueError):
            FunctionLimits(max_string_length=-1)
        with self.assertRaises(ValueError):
            FunctionLimits(max_collection_items=-1)
        with self.assertRaises(ValueError):
            FunctionLimits(max_collection_depth=0)
        with self.assertRaises(ValueError):
            FunctionLimits(max_result_bytes=-1)
        with self.assertRaises(ValueError):
            FunctionLimits(max_integer_bits=0)


class FunctionRegistryTests(unittest.TestCase):
    def test_builtin_registry_contains_all_documented_functions(self) -> None:
        expected = {
            "abs",
            "avg",
            "bool",
            "ceil",
            "coalesce",
            "contains",
            "count",
            "date_add_days",
            "default",
            "ends_with",
            "first",
            "float",
            "floor",
            "format_number",
            "get",
            "int",
            "join",
            "keys",
            "last",
            "len",
            "lower",
            "max",
            "min",
            "now_iso",
            "replace",
            "round",
            "split",
            "starts_with",
            "str",
            "substring",
            "sum",
            "trim",
            "upper",
            "values",
        }
        registry = create_builtin_registry()
        self.assertEqual(set(BUILTIN_FUNCTION_NAMES), expected)
        self.assertEqual(len(BUILTIN_FUNCTION_NAMES), 34)
        self.assertEqual(len(registry), 34)
        self.assertEqual(registry.names(), tuple(sorted(expected)))
        self.assertTrue(all(registry.contains(name) for name in expected))
        self.assertIn("len", registry)
        self.assertNotIn("missing", registry)
        self.assertNotIn(1, registry)

    def test_builtin_specs_are_internal_and_immutable(self) -> None:
        registry = create_builtin_registry()
        spec = registry.get_spec("len")
        self.assertIsInstance(spec, FunctionSpec)
        assert spec is not None
        self.assertEqual((spec.name, spec.min_arity, spec.max_arity), ("len", 1, 1))
        self.assertTrue(spec.internal)
        self.assertIsNone(registry.get_spec("missing"))
        with self.assertRaises(FrozenInstanceError):
            spec.description = "changed"  # type: ignore[misc]

    def test_register_call_names_and_spec_metadata(self) -> None:
        registry = FunctionRegistry()

        def increment(value: int) -> int:
            return value + 1

        spec = registry.register(
            "increment",
            increment,
            min_arity=1,
            max_arity=1,
            description="Add one.",
        )
        self.assertFalse(spec.internal)
        self.assertEqual(spec.description, "Add one.")
        self.assertEqual(registry.names(), ("increment",))
        self.assertEqual(len(registry), 1)
        self.assertIn("increment", registry)
        self.assertTrue(registry.contains("increment"))
        self.assertEqual(registry.get_spec("increment"), spec)
        self.assertEqual(registry.call("increment", (4,)), 5)

    def test_duplicate_registration_requires_allow_overwrite(self) -> None:
        registry = FunctionRegistry()
        registry.register("value", lambda: 1)
        with self.assertRaises(FunctionRegistrationError):
            registry.register("value", lambda: 2)
        registry.register("value", lambda: 2, allow_overwrite=True)
        self.assertEqual(registry.call("value", ()), 2)

    def test_register_validates_names_and_declarations(self) -> None:
        invalid_calls = [
            (123, lambda: None, {}),
            ("", lambda: None, {}),
            ("1bad", lambda: None, {}),
            ("bad-name", lambda: None, {}),
            ("x" * (MAX_FUNCTION_NAME_LENGTH + 1), lambda: None, {}),
            ("true", lambda: None, {}),
            ("good", 1, {}),
            ("good", lambda: None, {"min_arity": -1}),
            ("good", lambda: None, {"min_arity": True}),
            ("good", lambda: None, {"max_arity": -1}),
            ("good", lambda: None, {"min_arity": 2, "max_arity": 1}),
            ("good", lambda: None, {"validator": 1}),
            ("good", lambda: None, {"description": 1}),
            ("good", lambda: None, {"allow_overwrite": 1}),
        ]
        for name, function, options in invalid_calls:
            with self.subTest(name=name, options=options):
                registry = FunctionRegistry()
                with self.assertRaises(FunctionRegistrationError):
                    registry.register(name, function, **options)

    def test_unregister_removes_custom_function_and_rejects_unknown(self) -> None:
        registry = FunctionRegistry()
        registry.register("temporary", lambda: 1)
        registry.unregister("temporary")
        self.assertFalse(registry.contains("temporary"))
        self.assertEqual(len(registry), 0)
        with self.assertRaises(FunctionRegistrationError):
            registry.unregister("temporary")

    def test_variadic_and_fixed_arity_errors(self) -> None:
        registry = create_builtin_registry()
        with self.assertRaises(FunctionArityError) as caught:
            registry.call("len", ())
        self.assertEqual(caught.exception.details["actual_arity"], 0)
        self.assertEqual(caught.exception.details["min_arity"], 1)
        with self.assertRaises(FunctionArityError):
            registry.call("len", ("a", "b"))
        with self.assertRaises(FunctionArityError):
            registry.call("coalesce", ())
        with self.assertRaises(FunctionArityError):
            registry.call("round", (1, 2, 3))

    def test_unknown_function_errors(self) -> None:
        registry = FunctionRegistry()
        with self.assertRaises(UnknownFunctionError) as caught:
            registry.call("missing", ())
        self.assertEqual(caught.exception.details["function"], "missing")
        with self.assertRaises(UnknownFunctionError):
            evaluate("missing()")

    def test_validator_receives_arguments_position_and_limits(self) -> None:
        seen: list[tuple[tuple[object, ...], SourcePosition | None, int]] = []
        registry = FunctionRegistry(limits=FunctionLimits(max_string_length=7))

        def validate(arguments: tuple[object, ...], runtime: object) -> None:
            seen.append(
                (
                    arguments,
                    runtime.position,  # type: ignore[attr-defined]
                    runtime.limits.max_string_length,  # type: ignore[attr-defined]
                )
            )

        registry.register(
            "checked",
            lambda value: value,
            min_arity=1,
            max_arity=1,
            validator=validate,
        )
        position = SourcePosition(2, 1, 3)
        self.assertEqual(
            registry.call("checked", ("x",), position=position), "x"
        )
        self.assertEqual(seen, [(("x",), position, 7)])

    def test_custom_exceptions_are_wrapped_but_expression_errors_propagate(self) -> None:
        registry = FunctionRegistry()

        def explode() -> None:
            raise RuntimeError("boom")

        def reject() -> None:
            raise FunctionTypeError("bad argument")

        registry.register("explode", explode)
        registry.register("reject", reject)
        with self.assertRaises(FunctionError) as caught:
            registry.call("explode", ())
        self.assertNotIsInstance(caught.exception, FunctionTypeError)
        self.assertEqual(caught.exception.details["exception"], "RuntimeError")
        with self.assertRaises(FunctionTypeError):
            registry.call("reject", ())

    def test_custom_result_limits_and_per_call_limit_override(self) -> None:
        registry = FunctionRegistry(limits=FunctionLimits(max_string_length=2))
        registry.register("text", lambda: "abc")
        with self.assertRaises(ResultSizeError):
            registry.call("text", ())
        self.assertEqual(
            registry.call(
                "text",
                (),
                limits=FunctionLimits(max_string_length=3),
            ),
            "abc",
        )

        builtins = create_builtin_registry()
        with self.assertRaises(ResultSizeError):
            builtins.call(
                "upper",
                ("abc",),
                limits=FunctionLimits(max_string_length=2),
            )
        self.assertEqual(builtins.call("upper", ("abc",)), "ABC")

    def test_registry_validates_limits_instances(self) -> None:
        with self.assertRaises(TypeError):
            FunctionRegistry(limits="invalid")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            create_builtin_registry(limits="invalid")  # type: ignore[arg-type]
        registry = FunctionRegistry()
        registry.register("value", lambda: 1)
        with self.assertRaises(TypeError):
            registry.call("value", (), limits="invalid")  # type: ignore[arg-type]


class BuiltinRegistryTestCase(unittest.TestCase):
    registry = create_builtin_registry()

    def call(
        self,
        name: str,
        *arguments: object,
        limits: FunctionLimits | None = None,
    ) -> object:
        return self.registry.call(name, arguments, limits=limits)

    def call_clock(
        self,
        name: str,
        *arguments: object,
        clock: object,
    ) -> object:
        registry = create_builtin_registry(clock=clock)  # type: ignore[arg-type]
        return registry.call(name, arguments)


class StringBuiltinTests(BuiltinRegistryTestCase):
    def test_len_happy_paths(self) -> None:
        self.assertEqual(self.call("len", "abc"), 3)
        self.assertEqual(self.call("len", [1, 2]), 2)
        self.assertEqual(self.call("len", (1,)), 1)
        self.assertEqual(self.call("len", {"a": 1}), 1)

    def test_len_error_paths(self) -> None:
        for value in (1, True, None, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(FunctionTypeError):
                    self.call("len", value)

    def test_upper_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("upper", "Ab c"), "AB C")
        with self.assertRaises(FunctionTypeError):
            self.call("upper", 1)
        with self.assertRaises(ResultSizeError):
            self.call(
                "upper",
                "abc",
                limits=FunctionLimits(max_string_length=2),
            )

    def test_lower_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("lower", "Ab C"), "ab c")
        with self.assertRaises(FunctionTypeError):
            self.call("lower", None)

    def test_trim_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("trim", "  x \n"), "x")
        with self.assertRaises(FunctionTypeError):
            self.call("trim", ["x"])

    def test_contains_happy_paths_for_str_list_dict_and_tuple(self) -> None:
        self.assertTrue(self.call("contains", "abc", "b"))
        self.assertFalse(self.call("contains", "abc", "z"))
        self.assertTrue(self.call("contains", [1, {"a": 2}], {"a": 2}))
        self.assertTrue(self.call("contains", (1, 2), 2))
        self.assertTrue(self.call("contains", {"a": 1}, "a"))
        self.assertFalse(self.call("contains", {"a": 1}, 1))

    def test_contains_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("contains", 1, 1)
        with self.assertRaises(FunctionTypeError):
            self.call("contains", "abc", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("contains", {"a": 1}, [])

    def test_starts_with_happy_and_error_paths(self) -> None:
        self.assertTrue(self.call("starts_with", "abc", "ab"))
        self.assertFalse(self.call("starts_with", "abc", "bc"))
        with self.assertRaises(FunctionTypeError):
            self.call("starts_with", "abc", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("starts_with", 1, "a")

    def test_ends_with_happy_and_error_paths(self) -> None:
        self.assertTrue(self.call("ends_with", "abc", "bc"))
        self.assertFalse(self.call("ends_with", "abc", "ab"))
        with self.assertRaises(FunctionTypeError):
            self.call("ends_with", "abc", None)
        with self.assertRaises(FunctionTypeError):
            self.call("ends_with", [], "a")

    def test_replace_happy_paths(self) -> None:
        self.assertEqual(self.call("replace", "banana", "na", "NA"), "baNANA")
        self.assertEqual(self.call("replace", "aba", "", "-"), "-a-b-a-")
        self.assertEqual(self.call("replace", "abc", "z", "x"), "abc")

    def test_replace_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("replace", 1, "a", "b")
        with self.assertRaises(ResultSizeError):
            self.call(
                "replace",
                "aa",
                "a",
                "bbbb",
                limits=FunctionLimits(max_string_length=4),
            )

    def test_split_happy_paths(self) -> None:
        self.assertEqual(self.call("split", "a b\tc"), ["a", "b", "c"])
        self.assertEqual(self.call("split", "a,b,", ","), ["a", "b", ""])
        self.assertEqual(self.call("split", "a,b", None), ["a,b"])

    def test_split_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("split", 1)
        with self.assertRaises(FunctionError):
            self.call("split", "abc", "")
        with self.assertRaises(FunctionTypeError):
            self.call("split", "abc", 1)
        with self.assertRaises(ResultSizeError):
            self.call(
                "split",
                "a,b,c",
                ",",
                limits=FunctionLimits(max_collection_items=2),
            )

    def test_join_happy_paths_in_both_argument_orders(self) -> None:
        self.assertEqual(self.call("join", ["a", "b"], "-"), "a-b")
        self.assertEqual(self.call("join", "-", ("a", "b")), "a-b")
        self.assertEqual(self.call("join", [], ","), "")

    def test_join_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("join", "a", "b")
        with self.assertRaises(FunctionTypeError):
            self.call("join", ["a", 1], "-")
        with self.assertRaises(ResultSizeError):
            self.call(
                "join",
                ["ab", "cd"],
                "-",
                limits=FunctionLimits(max_string_length=4),
            )

    def test_substring_happy_paths(self) -> None:
        self.assertEqual(self.call("substring", "abcdef", 1, 3), "bc")
        self.assertEqual(self.call("substring", "abcdef", -2), "ef")
        self.assertEqual(self.call("substring", "abc", 10), "")

    def test_substring_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("substring", 1, 0)
        with self.assertRaises(FunctionTypeError):
            self.call("substring", "abc", True)
        with self.assertRaises(FunctionTypeError):
            self.call("substring", "abc", 0, None)


class NumericBuiltinTests(BuiltinRegistryTestCase):
    def test_abs_happy_paths(self) -> None:
        self.assertEqual(self.call("abs", -3), 3)
        self.assertEqual(self.call("abs", -2.5), 2.5)
        self.assertIs(type(self.call("abs", -3)), int)

    def test_abs_error_paths(self) -> None:
        for value in (True, "3", None, float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(FunctionTypeError):
                    self.call("abs", value)
        with self.assertRaises(ResultSizeError):
            self.call(
                "abs",
                -300,
                limits=FunctionLimits(max_integer_bits=8),
            )

    def test_min_happy_paths(self) -> None:
        self.assertEqual(self.call("min", 3, 1, 2), 1)
        self.assertEqual(self.call("min", [3, 1, 2]), 1)
        self.assertEqual(self.call("min", ("b", "a")), "a")
        self.assertEqual(self.call("min", 4.5, 2), 2)

    def test_min_error_paths(self) -> None:
        with self.assertRaises(FunctionError):
            self.call("min", [])
        with self.assertRaises(FunctionTypeError):
            self.call("min", 1, "a")
        with self.assertRaises(FunctionTypeError):
            self.call("min", [None])
        with self.assertRaises(FunctionTypeError):
            self.call("min", [float("inf")])

    def test_max_happy_paths(self) -> None:
        self.assertEqual(self.call("max", 3, 1, 2), 3)
        self.assertEqual(self.call("max", [3, 1, 2]), 3)
        self.assertEqual(self.call("max", ("a", "b")), "b")
        self.assertEqual(self.call("max", 4.5, 2), 4.5)

    def test_max_error_paths(self) -> None:
        with self.assertRaises(FunctionError):
            self.call("max", ())
        with self.assertRaises(FunctionTypeError):
            self.call("max", ["a", 1])
        with self.assertRaises(FunctionTypeError):
            self.call("max", 1, None)

    def test_round_happy_paths(self) -> None:
        self.assertEqual(self.call("round", 2.6), 3)
        self.assertEqual(self.call("round", 2.5), 2)
        self.assertEqual(self.call("round", 1.236, 2), 1.24)
        self.assertEqual(self.call("round", 1234, -2), 1200)

    def test_round_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("round", "1")
        with self.assertRaises(FunctionTypeError):
            self.call("round", 1.5, True)
        with self.assertRaises(FunctionError):
            self.call("round", 1.5, 16)
        with self.assertRaises(FunctionError):
            self.call("round", 1.5, -16)

    def test_floor_and_ceil_happy_paths(self) -> None:
        self.assertEqual(self.call("floor", 2.9), 2)
        self.assertEqual(self.call("floor", -2.1), -3)
        self.assertEqual(self.call("ceil", 2.1), 3)
        self.assertEqual(self.call("ceil", -2.9), -2)

    def test_floor_and_ceil_error_paths(self) -> None:
        for name in ("floor", "ceil"):
            with self.subTest(name=name):
                with self.assertRaises(FunctionTypeError):
                    self.call(name, "2.5")
                with self.assertRaises(FunctionTypeError):
                    self.call(name, True)

    def test_int_happy_paths(self) -> None:
        self.assertEqual(self.call("int", True), 1)
        self.assertEqual(self.call("int", False), 0)
        self.assertEqual(self.call("int", 3.9), 3)
        self.assertEqual(self.call("int", -3.9), -3)
        self.assertEqual(self.call("int", "  -42 "), -42)
        self.assertEqual(self.call("int", "+7"), 7)

    def test_int_error_paths(self) -> None:
        for value in ("3.0", "abc", "1_000", "0x10"):
            with self.subTest(value=value):
                with self.assertRaises(FunctionError):
                    self.call("int", value)
        with self.assertRaises(FunctionTypeError):
            self.call("int", None)
        with self.assertRaises(FunctionTypeError):
            self.call("int", float("inf"))
        with self.assertRaises(ResultSizeError):
            self.call("int", 300, limits=FunctionLimits(max_integer_bits=8))

    def test_float_happy_paths(self) -> None:
        self.assertEqual(self.call("float", True), 1.0)
        self.assertEqual(self.call("float", False), 0.0)
        self.assertEqual(self.call("float", 3), 3.0)
        self.assertEqual(self.call("float", " 1.5 "), 1.5)
        self.assertEqual(self.call("float", ".5"), 0.5)
        self.assertEqual(self.call("float", "1."), 1.0)
        self.assertEqual(self.call("float", "1e2"), 100.0)

    def test_float_error_paths(self) -> None:
        for value in ("nan", "inf", "abc"):
            with self.subTest(value=value):
                with self.assertRaises(FunctionError):
                    self.call("float", value)
        with self.assertRaises(ResultSizeError):
            self.call("float", "1e400")
        with self.assertRaises(FunctionTypeError):
            self.call("float", None)
        with self.assertRaises(ResultSizeError):
            self.call("float", 10**400)

    def test_str_happy_paths(self) -> None:
        self.assertEqual(self.call("str", None), "null")
        self.assertEqual(self.call("str", True), "true")
        self.assertEqual(self.call("str", False), "false")
        self.assertEqual(self.call("str", 12), "12")
        self.assertEqual(self.call("str", 1.5), "1.5")
        self.assertEqual(self.call("str", "abc"), "abc")
        self.assertEqual(
            self.call("str", [1, "a", None, True]), "[1,a,null,true]"
        )
        self.assertEqual(self.call("str", {"a": 1, "b": [2]}), "{a:1,b:[2]}")

    def test_str_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("str", object())
        with self.assertRaises(FunctionTypeError):
            self.call("str", {1: "a"})
        cycle: list[object] = []
        cycle.append(cycle)
        with self.assertRaises(FunctionTypeError):
            self.call("str", cycle)
        with self.assertRaises(ResultSizeError):
            self.call(
                "str",
                [[1]],
                limits=FunctionLimits(max_collection_depth=1),
            )

    def test_bool_happy_paths(self) -> None:
        self.assertFalse(self.call("bool", 0))
        self.assertTrue(self.call("bool", 1))
        self.assertFalse(self.call("bool", ""))
        self.assertTrue(self.call("bool", "x"))
        self.assertFalse(self.call("bool", []))
        self.assertFalse(self.call("bool", {}))
        self.assertFalse(self.call("bool", None))
        self.assertTrue(self.call("bool", 0.5))

    def test_bool_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("bool", object())
        with self.assertRaises(FunctionTypeError):
            self.call("bool", float("nan"))

    def test_format_number_happy_paths(self) -> None:
        self.assertEqual(self.call("format_number", 1234567.891, 2), "1,234,567.89")
        self.assertEqual(self.call("format_number", 1234.5, 0), "1,235")
        self.assertEqual(self.call("format_number", -1234.5, 0), "-1,235")
        self.assertEqual(self.call("format_number", 1234), "1,234")
        self.assertEqual(self.call("format_number", -0.0, 2), "0.00")

    def test_format_number_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("format_number", "1")
        with self.assertRaises(FunctionTypeError):
            self.call("format_number", True)
        with self.assertRaises(FunctionTypeError):
            self.call("format_number", 1.5, True)
        with self.assertRaises(FunctionError):
            self.call("format_number", 1.5, -1)
        with self.assertRaises(FunctionError):
            self.call("format_number", 1.5, 16)
        with self.assertRaises(ResultSizeError):
            self.call(
                "format_number",
                300,
                limits=FunctionLimits(max_integer_bits=8),
            )
        with self.assertRaises(ResultSizeError):
            self.call(
                "format_number",
                1234,
                limits=FunctionLimits(max_string_length=3),
            )


class CollectionBuiltinTests(BuiltinRegistryTestCase):
    def test_coalesce_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("coalesce", None, None, 3, 4), 3)
        self.assertIsNone(self.call("coalesce", None, None))
        self.assertIs(self.call("coalesce", False, 1), False)
        with self.assertRaises(FunctionArityError):
            self.call("coalesce")

    def test_default_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("default", None, "fallback"), "fallback")
        self.assertEqual(self.call("default", 0, "fallback"), 0)
        self.assertIs(self.call("default", False, "fallback"), False)
        with self.assertRaises(FunctionArityError):
            self.call("default", None)
        with self.assertRaises(FunctionArityError):
            self.call("default", None, 1, 2)

    def test_keys_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("keys", {"b": 2, "a": 1}), ["b", "a"])
        with self.assertRaises(FunctionTypeError):
            self.call("keys", [])
        with self.assertRaises(FunctionTypeError):
            self.call("keys", None)
        with self.assertRaises(ResultSizeError):
            self.call(
                "keys",
                {"a": 1, "b": 2, "c": 3},
                limits=FunctionLimits(max_collection_items=2),
            )

    def test_values_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("values", {"b": 2, "a": 1}), [2, 1])
        with self.assertRaises(FunctionTypeError):
            self.call("values", "abc")
        with self.assertRaises(ResultSizeError):
            self.call(
                "values",
                {"a": 1, "b": 2, "c": 3},
                limits=FunctionLimits(max_collection_items=2),
            )

    def test_get_happy_and_error_paths(self) -> None:
        mapping = {"a": 1, 2: "two"}
        self.assertEqual(self.call("get", mapping, "a"), 1)
        self.assertEqual(self.call("get", mapping, 2), "two")
        self.assertEqual(self.call("get", mapping, "missing", 5), 5)
        self.assertIsNone(self.call("get", mapping, "missing"))
        with self.assertRaises(FunctionTypeError):
            self.call("get", [], "a")
        with self.assertRaises(FunctionTypeError):
            self.call("get", {}, [])
        with self.assertRaises(FunctionTypeError):
            self.call("get", {}, float("nan"))

    def test_first_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("first", [1, 2]), 1)
        self.assertEqual(self.call("first", "abc"), "a")
        self.assertEqual(self.call("first", (7, 8)), 7)
        self.assertIsNone(self.call("first", []))
        self.assertIsNone(self.call("first", ""))
        with self.assertRaises(FunctionTypeError):
            self.call("first", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("first", {"a": 1})

    def test_last_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("last", [1, 2]), 2)
        self.assertEqual(self.call("last", "abc"), "c")
        self.assertEqual(self.call("last", (7, 8)), 8)
        self.assertIsNone(self.call("last", []))
        self.assertIsNone(self.call("last", ""))
        with self.assertRaises(FunctionTypeError):
            self.call("last", None)
        with self.assertRaises(FunctionTypeError):
            self.call("last", {"a": 1})

    def test_sum_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("sum", [1, 2, 3]), 6)
        self.assertEqual(self.call("sum", [1, 2.5]), 3.5)
        self.assertEqual(self.call("sum", []), 0)
        self.assertEqual(self.call("sum", (1, 2)), 3)
        with self.assertRaises(FunctionTypeError):
            self.call("sum", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("sum", [1, True])
        with self.assertRaises(FunctionTypeError):
            self.call("sum", [float("inf")])
        with self.assertRaises(ResultSizeError):
            self.call(
                "sum",
                [300, 1],
                limits=FunctionLimits(max_integer_bits=8),
            )

    def test_avg_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("avg", [1, 2, 3]), 2.0)
        self.assertIs(type(self.call("avg", [1, 2, 3])), float)
        self.assertEqual(self.call("avg", [1.5, 2.5]), 2.0)
        self.assertEqual(self.call("avg", (2, 4)), 3.0)
        with self.assertRaises(FunctionError):
            self.call("avg", [])
        with self.assertRaises(FunctionTypeError):
            self.call("avg", "123")
        with self.assertRaises(FunctionTypeError):
            self.call("avg", [1, "2"])

    def test_count_happy_and_error_paths(self) -> None:
        self.assertEqual(self.call("count", "abc"), 3)
        self.assertEqual(self.call("count", [1, 2, 2]), 3)
        self.assertEqual(self.call("count", (1, 2)), 2)
        self.assertEqual(self.call("count", {"a": 1}), 1)
        self.assertEqual(self.call("count", "banana", "na"), 2)
        self.assertEqual(self.call("count", [1, 2, 1], 1), 2)
        self.assertEqual(self.call("count", [1, True], 1), 1)
        self.assertEqual(self.call("count", [{"x": 2}], {"x": 2}), 1)
        self.assertEqual(self.call("count", {"a": 1, "b": 1}, 1), 2)
        with self.assertRaises(FunctionTypeError):
            self.call("count", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("count", "abc", 1)
        with self.assertRaises(FunctionTypeError):
            self.call("count", None, 1)


class TemporalBuiltinTests(BuiltinRegistryTestCase):
    def test_now_iso_uses_callable_clock(self) -> None:
        fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(
            self.call_clock("now_iso", clock=lambda: fixed),
            "2026-01-02T03:04:05+00:00",
        )

    def test_now_iso_treats_naive_clock_as_utc_and_supports_clock_object(self) -> None:
        naive = datetime(2026, 1, 2, 3, 4, 5)
        self.assertEqual(
            self.call_clock("now_iso", clock=lambda: naive),
            "2026-01-02T03:04:05+00:00",
        )

        class FixedClock:
            def now(self) -> datetime:
                return naive

        self.assertEqual(
            self.call_clock("now_iso", clock=FixedClock()),
            "2026-01-02T03:04:05+00:00",
        )

    def test_now_iso_error_paths(self) -> None:
        with self.assertRaises(FunctionError):
            self.call_clock("now_iso", clock=lambda: date(2026, 1, 1))
        with self.assertRaises(FunctionError):
            self.call_clock("now_iso", clock=object())
        fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        registry = create_builtin_registry(
            clock=lambda: fixed,
            limits=FunctionLimits(max_string_length=3),
        )
        with self.assertRaises(ResultSizeError):
            registry.call("now_iso", ())

    def test_date_add_days_handles_dates_leap_years_and_datetimes(self) -> None:
        self.assertEqual(self.call("date_add_days", "2024-02-28", 1), "2024-02-29")
        self.assertEqual(self.call("date_add_days", "2023-02-28", 1), "2023-03-01")
        self.assertEqual(
            self.call("date_add_days", "2024-01-01T12:30:00", 2),
            "2024-01-03T12:30:00",
        )
        self.assertEqual(
            self.call("date_add_days", "2024-01-02T12:30:00+00:00", -1),
            "2024-01-01T12:30:00+00:00",
        )

    def test_date_add_days_error_paths(self) -> None:
        with self.assertRaises(FunctionTypeError):
            self.call("date_add_days", 1, 1)
        with self.assertRaises(FunctionTypeError):
            self.call("date_add_days", "2024-01-01", True)
        with self.assertRaises(FunctionError):
            self.call("date_add_days", "2024-01-01", 1_000_001)
        with self.assertRaises(FunctionError):
            self.call("date_add_days", "2024-13-01", 1)
        with self.assertRaises(FunctionError):
            self.call("date_add_days", "9999-12-31", 1)
        with self.assertRaises(ResultSizeError):
            self.call(
                "date_add_days",
                "2024-01-01",
                1,
                limits=FunctionLimits(max_string_length=5),
            )


class BuiltinExpressionIntegrationTests(unittest.TestCase):
    def test_nested_builtin_calls_and_context_access(self) -> None:
        self.assertEqual(
            evaluate("upper(trim(user.name))", {"user": {"name": "  ada  "}}),
            "ADA",
        )
        self.assertEqual(
            evaluate("sum(values(scores))", {"scores": {"a": 1, "b": 2, "c": 3}}),
            6,
        )
        self.assertEqual(
            evaluate("get(user, 'name', 'anonymous')", {"user": {}}),
            "anonymous",
        )
        self.assertEqual(
            evaluate("len(items) == 2 ? 'ok' : 'no'", {"items": ["a", "b"]}),
            "ok",
        )

    def test_builtin_errors_propagate_through_evaluate(self) -> None:
        with self.assertRaises(FunctionArityError):
            evaluate("len()")
        with self.assertRaises(UnknownFunctionError):
            evaluate("not_a_builtin()")
        with self.assertRaises(ResultSizeError):
            evaluate(
                "upper('abc')",
                limits=EvaluatorLimits(
                    function_limits=FunctionLimits(max_string_length=2)
                ),
            )


if __name__ == "__main__":
    unittest.main()


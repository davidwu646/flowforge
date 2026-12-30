"""Tests for FlowForge declarative mapping and built-in transforms."""

from __future__ import annotations

import hashlib
import math
import unittest
from datetime import date, datetime, timezone

from flowforge.mapping import (
    DEFAULT_TRANSFORMS,
    MappingEngine,
    MappingExecutionError,
    MappingLimitError,
    MappingLimits,
    MappingReport,
    MappingSpecError,
    PathLimits,
    RuleOutcome,
    UnknownTransformError,
    apply_mapping,
    transform_names,
)


def _run_transform(
    name: str,
    value: object,
    *,
    args: list[object] | None = None,
    kwargs: dict[str, object] | None = None,
) -> tuple[dict[str, object], MappingReport]:
    rule: dict[str, object] = {
        "target_path": "out",
        "source_path": "$.v",
        "transform": name,
    }
    if args is not None:
        rule["transform_args"] = args
    if kwargs is not None:
        rule["transform_kwargs"] = kwargs
    return apply_mapping({"v": value}, [rule])


class TransformHappyPathTests(unittest.TestCase):
    def assert_transform_value(
        self,
        name: str,
        value: object,
        expected: object,
        *,
        args: list[object] | None = None,
        kwargs: dict[str, object] | None = None,
    ) -> None:
        result, report = _run_transform(name, value, args=args, kwargs=kwargs)
        self.assertEqual(result, {"out": expected})
        self.assertTrue(report.ok)
        self.assertEqual(report.outcomes[0].status, "applied")

    def test_identity_happy_path(self) -> None:
        value = {"nested": [1, 2]}
        result, report = _run_transform("identity", value)
        self.assertEqual(result["out"], value)
        self.assertIsNot(result["out"], value)
        self.assertTrue(report.ok)

    def test_upper_happy_path(self) -> None:
        self.assert_transform_value("upper", "Straße", "STRASSE")

    def test_lower_happy_path(self) -> None:
        self.assert_transform_value("lower", "MiXeD", "mixed")

    def test_trim_happy_path(self) -> None:
        self.assert_transform_value("trim", "  padded \n", "padded")

    def test_to_int_happy_paths(self) -> None:
        for value, expected in ((True, 1), (False, 0), (3, 3), (2.9, 2), (" -42 ", -42)):
            with self.subTest(value=value):
                self.assert_transform_value("to_int", value, expected)

    def test_to_float_happy_paths(self) -> None:
        for value, expected in ((2, 2.0), (" 1.25 ", 1.25), (-3.5, -3.5)):
            with self.subTest(value=value):
                self.assert_transform_value("to_float", value, expected)

    def test_to_str_happy_paths(self) -> None:
        for value, expected in ((None, ""), ("x", "x"), (True, "True"), (12, "12"), (1.5, "1.5")):
            with self.subTest(value=value):
                self.assert_transform_value("to_str", value, expected)

    def test_to_bool_happy_paths(self) -> None:
        cases = (
            (True, True),
            (0, False),
            (1, True),
            ("YES", True),
            (" off ", False),
            ("", False),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assert_transform_value("to_bool", value, expected)

    def test_iso_date_happy_paths(self) -> None:
        cases = (
            (datetime(2024, 1, 2, 3, 4, tzinfo=timezone.utc), "2024-01-02"),
            (date(2024, 1, 2), "2024-01-02"),
            ("2024-01-01T23:30:00-02:00", "2024-01-02"),
            ("2024-01-02T05:00:00Z", "2024-01-02"),
            (1704153600000, "2024-01-02"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assert_transform_value("iso_date", value, expected)

    def test_epoch_ms_happy_paths(self) -> None:
        cases = (
            ("1970-01-01T00:00:01.250Z", 1250),
            (datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc), 1000),
            (1500, 1500),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assert_transform_value("epoch_ms", value, expected)

    def test_split_happy_paths(self) -> None:
        self.assert_transform_value("split", "a,b,c", ["a", "b", "c"])
        self.assert_transform_value("split", "a|b|c", ["a", "b|c"], args=["|", 1])

    def test_join_happy_paths(self) -> None:
        self.assert_transform_value("join", [1, None, "x"], "1,,x")
        self.assert_transform_value("join", ("a", "b"), "a-b", args=["-"])

    def test_first_happy_path(self) -> None:
        self.assert_transform_value("first", [3, 2, 1], 3)

    def test_last_happy_path(self) -> None:
        self.assert_transform_value("last", ("a", "b", "c"), "c")

    def test_length_happy_paths(self) -> None:
        for value, expected in (("hé", 2), ([1, 2, 3], 3), ({"a": 1}, 1)):
            with self.subTest(value=value):
                self.assert_transform_value("length", value, expected)

    def test_round2_happy_paths(self) -> None:
        self.assert_transform_value("round2", 2.675, 2.68)
        self.assert_transform_value("round2", 1.005, 1.01)
        self.assert_transform_value("round2", "1.239", 1.24)

    def test_redact_happy_paths(self) -> None:
        self.assert_transform_value("redact", "secret", "***")
        self.assert_transform_value("redact", "secret", "#et", args=["#", 2])
        self.assert_transform_value("redact", None, None)

    def test_hash_sha256_happy_path(self) -> None:
        expected = hashlib.sha256(b"abc").hexdigest()
        self.assert_transform_value("hash_sha256", "abc", expected)
        self.assert_transform_value("hash_sha256", b"abc", expected)

    def test_json_encode_happy_path(self) -> None:
        self.assert_transform_value("json_encode", {"b": 1, "a": "é"}, '{"a":"é","b":1}')

    def test_json_decode_happy_path(self) -> None:
        self.assert_transform_value("json_decode", '{"a": [1, true]}', {"a": [1, True]})


class TransformErrorTests(unittest.TestCase):
    def assert_transform_error(
        self,
        name: str,
        value: object,
        *,
        args: list[object] | None = None,
        kwargs: dict[str, object] | None = None,
    ) -> None:
        result, report = _run_transform(name, value, args=args, kwargs=kwargs)
        self.assertEqual(result, {})
        self.assertFalse(report.ok)
        self.assertEqual(report.counts()["error"], 1)
        self.assertIn(name, report.errors[0])

    def test_identity_rejects_arguments(self) -> None:
        self.assert_transform_error("identity", "x", args=[1])

    def test_upper_rejects_invalid_values_and_arguments(self) -> None:
        self.assert_transform_error("upper", 12)
        self.assert_transform_error("upper", "x", kwargs={"strict": True})

    def test_lower_rejects_invalid_values(self) -> None:
        self.assert_transform_error("lower", ["x"])

    def test_trim_rejects_invalid_values(self) -> None:
        self.assert_transform_error("trim", None)

    def test_to_int_rejects_invalid_values(self) -> None:
        for value in ("1.5", "abc", {"a": 1}, math.nan):
            with self.subTest(value=value):
                self.assert_transform_error("to_int", value)

    def test_to_float_rejects_invalid_values(self) -> None:
        for value in (True, "abc", {"a": 1}, math.inf):
            with self.subTest(value=value):
                self.assert_transform_error("to_float", value)

    def test_to_str_rejects_containers(self) -> None:
        self.assert_transform_error("to_str", {"a": 1})

    def test_to_bool_rejects_unrecognized_values(self) -> None:
        for value in (2, -1, 1.5, "maybe", None):
            with self.subTest(value=value):
                self.assert_transform_error("to_bool", value)

    def test_iso_date_rejects_invalid_dates(self) -> None:
        for value in ("", "not-a-date", True, None, math.inf):
            with self.subTest(value=value):
                self.assert_transform_error("iso_date", value)

    def test_epoch_ms_rejects_invalid_dates(self) -> None:
        for value in ("", "bad", False, math.inf):
            with self.subTest(value=value):
                self.assert_transform_error("epoch_ms", value)

    def test_split_rejects_invalid_arguments_and_values(self) -> None:
        self.assert_transform_error("split", 12)
        self.assert_transform_error("split", "a,b", args=[""])
        self.assert_transform_error("split", "a,b", args=[",", True])
        self.assert_transform_error("split", "a,b", args=[",", 1, 2])

    def test_join_rejects_invalid_values_and_separators(self) -> None:
        self.assert_transform_error("join", "not-a-list")
        self.assert_transform_error("join", [{"a": 1}])
        self.assert_transform_error("join", ["a"], args=[1])
        self.assert_transform_error("join", ["a"], args=["-", "extra"])

    def test_first_rejects_empty_and_non_lists(self) -> None:
        self.assert_transform_error("first", [])
        self.assert_transform_error("first", "abc")

    def test_last_rejects_empty_and_non_lists(self) -> None:
        self.assert_transform_error("last", [])
        self.assert_transform_error("last", {"a": 1})

    def test_length_rejects_unsupported_values(self) -> None:
        self.assert_transform_error("length", 4)
        self.assert_transform_error("length", None)

    def test_round2_rejects_booleans_and_non_finite_values(self) -> None:
        for value in (True, "not-a-number", math.inf, None):
            with self.subTest(value=value):
                self.assert_transform_error("round2", value)

    def test_redact_rejects_invalid_arguments(self) -> None:
        self.assert_transform_error("redact", "secret", args=[1])
        self.assert_transform_error("redact", "secret", args=["*", -1])
        self.assert_transform_error("redact", "secret", args=["*", True])
        self.assert_transform_error("redact", "secret", args=["*", 1, 2])

    def test_hash_sha256_rejects_arguments(self) -> None:
        self.assert_transform_error("hash_sha256", "abc", args=["salt"])

    def test_json_encode_rejects_non_json_data(self) -> None:
        self.assert_transform_error("json_encode", {1, 2})
        self.assert_transform_error("json_encode", math.nan)

    def test_json_decode_rejects_invalid_json(self) -> None:
        self.assert_transform_error("json_decode", "{not json")
        self.assert_transform_error("json_decode", 12)


class TemplateTests(unittest.TestCase):
    def test_template_placeholders_escapes_and_transform(self) -> None:
        result, report = MappingEngine(
            [
                {
                    "target_path": "message",
                    "template": "User {user.name} likes {{raw braces}}",
                },
                {
                    "target_path": "number",
                    "template": "{count}",
                    "transform": "to_int",
                },
            ]
        ).apply({"user": {"name": "Ada"}, "count": "42"})
        self.assertEqual(result, {"message": "User Ada likes {raw braces}", "number": 42})
        self.assertTrue(report.ok)

    def test_template_serializes_containers_and_none(self) -> None:
        result, _ = MappingEngine(
            [
                {"target_path": "object", "template": "{payload}"},
                {"target_path": "array", "template": "{items}"},
                {"target_path": "none", "template": "x{empty}y"},
            ]
        ).apply({"payload": {"b": 1, "a": 2}, "items": [1, None], "empty": None})
        self.assertEqual(result["object"], '{"a": 2, "b": 1}')
        self.assertEqual(result["array"], "[1, null]")
        self.assertEqual(result["none"], "xy")

    def test_template_missing_source_skips_defaults_or_requires(self) -> None:
        spec = [
            {"target_path": "optional", "template": "value={missing}"},
            {"target_path": "defaulted", "template": "value={missing}", "default": "fallback"},
            {"target_path": "required", "template": "value={missing}", "required": True},
        ]
        result, report = MappingEngine(spec).apply({})
        self.assertNotIn("optional", result)
        self.assertEqual(result["defaulted"], "fallback")
        self.assertNotIn("required", result)
        self.assertEqual(report.outcomes[0].status, "skipped")
        self.assertEqual(report.outcomes[1].status, "defaulted")
        self.assertEqual(report.outcomes[2].status, "error")
        self.assertIn("required template source", report.errors[0])

    def test_template_syntax_errors_are_spec_errors(self) -> None:
        templates = ("{unterminated", "{}", "}extra", "{a{b}}", "{bad path}")
        for template in templates:
            with self.subTest(template=template):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "template": template}])

    def test_template_length_and_type_errors(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine([{"target_path": "x", "template": "a" * 4097}])
        with self.assertRaises(MappingSpecError):
            MappingEngine([{"target_path": "x", "template": 123}])


class ConditionAndSourceTests(unittest.TestCase):
    def test_constants_are_copied_isolated_and_transformed(self) -> None:
        engine = MappingEngine(
            [
                {"target_path": "meta", "constant": {"tags": []}},
                {"target_path": "label", "constant": "ready", "transform": "upper"},
            ]
        )
        first, _ = engine.apply({})
        first["meta"]["tags"].append("changed")
        second, _ = engine.apply({})
        self.assertEqual(first["label"], "READY")
        self.assertEqual(second["meta"], {"tags": []})

    def test_source_path_uses_first_match_and_defaults(self) -> None:
        spec = [
            {"target_path": "first", "source_path": "$.items[*].id"},
            {"target_path": "fallback", "source_path": "$.missing", "default": {"x": 1}},
            {"target_path": "skipped", "source_path": "$.missing"},
        ]
        result, report = MappingEngine(spec).apply({"items": [{"id": 7}, {"id": 8}]})
        self.assertEqual(result, {"first": 7, "fallback": {"x": 1}})
        self.assertEqual([item.status for item in report.outcomes], ["applied", "defaulted", "skipped"])

    def test_required_source_errors_in_lenient_mode(self) -> None:
        result, report = MappingEngine(
            [{"target_path": "required", "source_path": "$.missing", "required": True}]
        ).apply({})
        self.assertEqual(result, {})
        self.assertEqual(report.error_count, 1)
        self.assertIn("required source is missing", report.errors[0])

    def test_condition_exists_absent_and_equals(self) -> None:
        spec = [
            {"target_path": "present", "constant": 1, "condition": {"exists": "$.flag"}},
            {"target_path": "absent_ok", "constant": 2, "condition": {"path": "$.gone", "exists": False}},
            {"target_path": "equal", "constant": 3, "condition": {"path": "$.kind", "equals": "a"}},
            {"target_path": "implicit_source", "source_path": "$.kind", "condition": {"equals": "a"}},
            {"target_path": "operator", "constant": 4, "condition": {"source": "$.kind", "operator": "equals", "value": "a"}},
            {"target_path": "op_exists", "constant": 5, "condition": {"path": "$.flag", "op": "exists"}},
        ]
        result, report = MappingEngine(spec).apply({"flag": None, "kind": "a"})
        self.assertEqual(result, {"present": 1, "absent_ok": 2, "equal": 3, "implicit_source": "a", "operator": 4, "op_exists": 5})
        self.assertTrue(report.ok)

    def test_condition_numeric_equality_and_false_skips_required(self) -> None:
        spec = [
            {"target_path": "numeric", "constant": "yes", "condition": {"path": "$.n", "equals": 1}},
            {"target_path": "bool_not_number", "constant": "no", "condition": {"path": "$.b", "equals": 1}},
            {"target_path": "required_skipped", "source_path": "$.missing", "required": True, "default": "x", "condition": {"path": "$.flag", "equals": True}},
        ]
        result, report = MappingEngine(spec).apply({"n": 1.0, "b": True, "flag": False})
        self.assertEqual(result, {"numeric": "yes"})
        self.assertEqual(report.outcomes[2].status, "skipped")
        self.assertTrue(report.ok)

    def test_nested_target_paths_and_bracket_keys(self) -> None:
        result, _ = MappingEngine(
            [
                {"target_path": "profile.name", "constant": "Ada"},
                {"target_path": "profile['display name']", "constant": "A. Lovelace"},
                {"target_path": "items[1].sku", "constant": "B-2"},
                {"target_path": "matrix[0][1]", "constant": 9},
            ]
        ).apply({})
        self.assertEqual(
            result,
            {
                "profile": {"name": "Ada", "display name": "A. Lovelace"},
                "items": [None, {"sku": "B-2"}],
                "matrix": [[None, 9]],
            },
        )

    def test_target_bracket_root_normalization_and_deep_copy(self) -> None:
        source = {"value": {"items": [1]}}
        result, _ = MappingEngine(
            [
                {"target_path": "$['special.key']", "source_path": "$.value"},
                {"target_path": "copy", "source_path": "$.value"},
            ]
        ).apply(source)
        result["copy"]["items"].append(2)
        self.assertEqual(result["special.key"], {"items": [1]})
        self.assertIsNot(result["copy"], source["value"])


class ArrayMappingTests(unittest.TestCase):
    def test_array_mapping_happy_path_and_element_path(self) -> None:
        spec = [
            {
                "target_path": "people",
                "source_path": "$.records",
                "array": {
                    "element_path": "$.profile",
                    "rules": [
                        {"target_path": "id", "source_path": "$.id", "transform": "to_int"},
                        {"target_path": "name", "source_path": "$.name", "transform": "trim"},
                    ],
                },
            }
        ]
        result, report = MappingEngine(spec).apply(
            {
                "records": [
                    {"profile": {"id": "1", "name": " Ada "}},
                    {"profile": {"id": "2", "name": "Grace"}},
                ]
            }
        )
        self.assertEqual(
            result,
            {"people": [{"id": 1, "name": "Ada"}, {"id": 2, "name": "Grace"}]},
        )
        self.assertTrue(report.ok)

    def test_array_mapping_empty_list_and_missing_source_modes(self) -> None:
        spec = {"rules": [
            {"target_path": "empty", "source_path": "$.items", "array": {"rules": []}},
            {"target_path": "defaulted", "source_path": "$.missing", "default": [1], "array": {"rules": []}},
            {"target_path": "required", "source_path": "$.missing", "required": True, "array": {"rules": []}},
        ]}
        result, report = MappingEngine(spec).apply({"items": []})
        self.assertEqual(result, {"empty": [], "defaulted": [1]})
        self.assertEqual([o.status for o in report.outcomes], ["applied", "defaulted", "error"])

    def test_array_source_must_be_list(self) -> None:
        spec = [{"target_path": "out", "source_path": "$.items", "array": {"rules": []}}]
        result, report = MappingEngine(spec).apply({"items": {"not": "a list"}})
        self.assertEqual(result, {})
        self.assertIn("is not a list", report.errors[0])

    def test_array_lenient_subrule_errors_collapse_to_one_rule_error(self) -> None:
        spec = [
            {
                "target_path": "people",
                "source_path": "$.records",
                "array": {
                    "rules": [{"target_path": "name", "source_path": "$.name", "required": True}]
                },
            }
        ]
        result, report = MappingEngine(spec).apply(
            {"records": [{"name": "Ada"}, {}, {"name": "Grace"}]}
        )
        self.assertEqual(result, {})
        self.assertEqual(report.error_count, 1)
        self.assertIn("array element 1 rule 0", report.errors[0])
        self.assertIn("$.name", report.errors[0])

    def test_array_strict_subrule_error_identifies_element(self) -> None:
        spec = [
            {
                "target_path": "people",
                "source_path": "$.records",
                "array": {"rules": [{"target_path": "name", "source_path": "$.name", "required": True}]},
            }
        ]
        with self.assertRaises(MappingExecutionError) as caught:
            MappingEngine(spec, strict=True).apply({"records": [{"name": "Ada"}, {}]})
        self.assertEqual(caught.exception.rule_index, 0)
        self.assertEqual(caught.exception.target_path, "$.people")
        self.assertIn("array element 1", str(caught.exception))
        self.assertEqual(caught.exception.report.error_count, 1)

    def test_array_missing_element_path_is_rule_error(self) -> None:
        spec = [
            {
                "target_path": "people",
                "source_path": "$.records",
                "array": {
                    "element_path": "$.profile",
                    "rules": [{"target_path": "name", "source_path": "$.name"}],
                },
            }
        ]
        result, report = MappingEngine(spec).apply({"records": [{}, {"profile": {"name": "Ada"}}]})
        self.assertEqual(result, {})
        self.assertIn("missing element_path", report.errors[0])


class CollisionTests(unittest.TestCase):
    def test_overwrite_collision_strategy(self) -> None:
        spec = {
            "collision": "overwrite",
            "rules": [
                {"target_path": "a", "constant": 1},
                {"target_path": "a", "constant": 2},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": 2})
        self.assertEqual([o.status for o in report.outcomes], ["applied", "applied"])

    def test_keep_first_collision_strategy(self) -> None:
        spec = {
            "collision": "keep_first",
            "rules": [
                {"target_path": "a", "constant": 1},
                {"target_path": "a", "constant": 2},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": 1})
        self.assertEqual([o.status for o in report.outcomes], ["applied", "skipped"])

    def test_error_collision_strategy_lenient_and_strict(self) -> None:
        spec = {
            "collision": "error",
            "rules": [
                {"target_path": "a", "constant": 1},
                {"target_path": "a", "constant": 2},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": 1})
        self.assertEqual(report.error_count, 1)
        self.assertIn("collision at target $.a", report.errors[0])
        with self.assertRaises(MappingExecutionError):
            MappingEngine(spec, strict=True).apply({})

    def test_append_list_collision_strategy(self) -> None:
        spec = {
            "collision": "append_list",
            "rules": [
                {"target_path": "a", "constant": 1},
                {"target_path": "a", "constant": [2]},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": [1, [2]]})
        self.assertTrue(report.ok)

    def test_append_list_rejects_existing_non_list(self) -> None:
        spec = {
            "collision": "overwrite",
            "rules": [
                {"target_path": "a", "constant": 1},
                {"target_path": "a", "constant": 2, "on_collision": "append_list"},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": 1})
        self.assertIn("cannot append to non-list", report.errors[0])

    def test_nested_incompatible_target_honors_keep_first(self) -> None:
        spec = {
            "collision": "keep_first",
            "rules": [
                {"target_path": "a", "constant": "scalar"},
                {"target_path": "a.b", "constant": 2},
                {"target_path": "a[0]", "constant": 3},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": "scalar"})
        self.assertEqual([o.status for o in report.outcomes], ["applied", "skipped", "skipped"])

    def test_nested_incompatible_target_honors_error(self) -> None:
        spec = {
            "collision": "error",
            "rules": [
                {"target_path": "a", "constant": "scalar"},
                {"target_path": "a.b", "constant": 2},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": "scalar"})
        self.assertEqual(report.error_count, 1)
        self.assertIn("collision at target $.a.b", report.errors[0])

    def test_nested_incompatible_target_append_list_errors(self) -> None:
        spec = [
            {"target_path": "a", "constant": "scalar", "on_collision": "overwrite"},
            {"target_path": "a.b", "constant": 2, "on_collision": "append_list"},
        ]
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": "scalar"})
        self.assertEqual(report.error_count, 1)

    def test_nested_overwrite_replaces_incompatible_container(self) -> None:
        spec = {
            "collision": "overwrite",
            "rules": [
                {"target_path": "a", "constant": "scalar"},
                {"target_path": "a.b", "constant": 2},
            ],
        }
        result, report = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": {"b": 2}})
        self.assertTrue(report.ok)

    def test_per_rule_collision_aliases_and_constructor_override(self) -> None:
        spec = [
            {"target_path": "a", "constant": 1, "merge_strategy": "keep_first"},
            {"target_path": "a", "constant": 2, "collision": "keep_first"},
            {"target_path": "a", "constant": 3, "on_collision": "error"},
        ]
        engine = MappingEngine(spec, collision="append_list")
        result, report = engine.apply({})
        self.assertEqual(result, {"a": 1})
        self.assertEqual([o.status for o in report.outcomes], ["applied", "skipped", "error"])
        self.assertEqual(engine.rules[0]["on_collision"], "keep_first")


class StrictReportAndApiTests(unittest.TestCase):
    def test_lenient_mode_continues_after_error(self) -> None:
        spec = [
            {"target_path": "bad", "source_path": "$.n", "transform": "to_int"},
            {"target_path": "good", "source_path": "$.name", "transform": "upper"},
        ]
        result, report = MappingEngine(spec).apply({"n": "oops", "name": "ada"})
        self.assertEqual(result, {"good": "ADA"})
        self.assertFalse(report.ok)
        self.assertEqual(report.counts(), {"applied": 1, "skipped": 0, "defaulted": 0, "error": 1})
        self.assertEqual(report.outcomes[0].status, "error")
        self.assertEqual(report.outcomes[1].status, "applied")

    def test_strict_mode_raises_on_first_error_with_partial_report(self) -> None:
        spec = [
            {"target_path": "first", "source_path": "$.a"},
            {"target_path": "bad", "source_path": "$.n", "transform": "to_int"},
            {"target_path": "never", "constant": 1},
        ]
        with self.assertRaises(MappingExecutionError) as caught:
            MappingEngine(spec, strict=True).apply({"a": 1, "n": "x"})
        error = caught.exception
        self.assertEqual(error.rule_index, 1)
        self.assertEqual(error.target_path, "$.bad")
        self.assertIsNotNone(error.report)
        self.assertEqual(len(error.report.outcomes), 2)
        self.assertEqual(error.report.outcomes[0].status, "applied")
        self.assertEqual(error.report.outcomes[1].status, "error")

    def test_custom_transform_receives_args_and_errors_are_contained(self) -> None:
        def decorate(value: object, prefix: str, *, suffix: str = "") -> str:
            if value == "boom":
                raise RuntimeError("exploded")
            return f"{prefix}{value}{suffix}"

        engine = MappingEngine(
            [
                {
                    "target_path": "ok",
                    "source_path": "$.v",
                    "transform": "decorate",
                    "transform_args": ["<"],
                    "transform_kwargs": {"suffix": ">"},
                }
            ],
            transforms={"decorate": decorate},
        )
        result, report = engine.apply({"v": "x"})
        self.assertEqual(result, {"ok": "<x>"})
        self.assertTrue(report.ok)
        failed, failed_report = engine.apply({"v": "boom"})
        self.assertEqual(failed, {})
        self.assertIn("RuntimeError", failed_report.errors[0])

    def test_rule_outcome_validation_and_report_helpers(self) -> None:
        outcomes = (
            RuleOutcome(0, "$.a", "applied"),
            RuleOutcome(1, "$.b", "skipped"),
            RuleOutcome(2, "$.c", "defaulted"),
            RuleOutcome(3, "$.d", "error", "bad"),
        )
        report = MappingReport(outcomes)
        self.assertFalse(report.ok)
        self.assertEqual(report.error_count, 1)
        self.assertEqual(report.errors, ("bad",))
        self.assertEqual(report.counts(), {"applied": 1, "skipped": 1, "defaulted": 1, "error": 1})
        self.assertEqual(report.to_dict()["ok"], False)
        self.assertEqual(len(report.to_dict()["outcomes"]), 4)
        with self.assertRaises(ValueError):
            RuleOutcome(0, "$.a", "unknown")
        with self.assertRaises(ValueError):
            RuleOutcome(0, "$.a", "error")
        with self.assertRaises(ValueError):
            RuleOutcome(0, "$.a", "applied", "unexpected")

    def test_engine_rules_property_and_transform_registry(self) -> None:
        engine = MappingEngine(
            [{"target_path": "name", "source_path": "$.name", "required": True, "transform": "upper", "on_collision": "keep_first"}]
        )
        self.assertEqual(
            engine.rules,
            (
                {
                    "target_path": "$.name",
                    "source_kind": "path",
                    "required": True,
                    "transform": "upper",
                    "on_collision": "keep_first",
                },
            ),
        )
        names = transform_names()
        self.assertEqual(names, tuple(sorted(DEFAULT_TRANSFORMS)))
        self.assertIn("json_decode", names)
        with self.assertRaises(TypeError):
            DEFAULT_TRANSFORMS["new"] = lambda value: value

    def test_mapping_limits_value_validation(self) -> None:
        for kwargs in (
            {"max_rules": 0},
            {"max_depth": -1},
            {"max_nodes": True},
            {"max_string_length": 1.5},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    MappingLimits(**kwargs)


class SpecValidationTests(unittest.TestCase):
    def test_rules_must_be_sequence_and_spec_mapping_keys_valid(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine("not-a-rule-list")
        result, report = MappingEngine({"rules": []}).apply({})
        self.assertEqual(result, {})
        self.assertTrue(report.ok)
        with self.assertRaises(MappingSpecError):
            MappingEngine({"rules": [], "extra": True})
        with self.assertRaises(MappingSpecError):
            MappingEngine({"rules": [], "strict": "yes"})

    def test_rule_shape_and_unknown_keys(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine([1])
        with self.assertRaises(MappingSpecError):
            MappingEngine([{1: "target_path"}])
        with self.assertRaises(MappingSpecError):
            MappingEngine([{"target_path": "x", "constant": 1, "wat": True}])

    def test_target_path_validation_errors(self) -> None:
        bad_targets = (None, "", "$", "$[0]", "$.items[*]", "$.a..b", "$.__proto__.x", "constructor.x")
        for target in bad_targets:
            with self.subTest(target=target):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": target, "constant": 1}])

    def test_source_mode_exclusivity_and_requirements(self) -> None:
        bad_rules = (
            {"target_path": "x"},
            {"target_path": "x", "source_path": "$.a", "constant": 1},
            {"target_path": "x", "template": "{a}", "constant": 1},
            {"target_path": "x", "array": {"rules": []}},
            {"target_path": "x", "constant": 1, "array": {"rules": []}},
            {"target_path": "x", "source_path": "$.a", "array": {"rules": []}, "array_mapping": {"rules": []}},
        )
        for rule in bad_rules:
            with self.subTest(rule=rule):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([rule])

    def test_source_path_errors(self) -> None:
        for source_path in ("", "$[", 12, None):
            with self.subTest(source_path=source_path):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "source_path": source_path}])

    def test_array_shape_and_element_path_errors(self) -> None:
        bad_arrays = (
            [],
            {"rules": "bad"},
            {"rules": [], "extra": True},
            {"rules": [], "element_path": ""},
            {"rules": [], "element_path": "$["},
        )
        for array in bad_arrays:
            with self.subTest(array=array):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "source_path": "$.items", "array": array}])

    def test_transform_name_and_registry_validation(self) -> None:
        with self.assertRaises(UnknownTransformError) as caught:
            MappingEngine([{"target_path": "x", "constant": 1, "transform": "missing"}])
        self.assertEqual(caught.exception.details["transform"], "missing")
        for transform in ("", 12, None):
            with self.subTest(transform=transform):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "constant": 1, "transform": transform}])
        with self.assertRaises(MappingSpecError):
            MappingEngine([], transforms={"bad": 1})
        with self.assertRaises(MappingSpecError):
            MappingEngine([], transforms={"": lambda value: value})

    def test_transform_arguments_validation(self) -> None:
        bad_rules = (
            {"target_path": "x", "constant": 1, "transform": "identity", "transform_args": "bad"},
            {"target_path": "x", "constant": 1, "transform": "identity", "transform_kwargs": []},
            {"target_path": "x", "constant": 1, "transform": "identity", "transform_kwargs": {1: 2}},
        )
        for rule in bad_rules:
            with self.subTest(rule=rule):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([rule])

    def test_required_validation(self) -> None:
        for required in ("yes", 1, None):
            with self.subTest(required=required):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "constant": 1, "required": required}])

    def test_condition_shape_and_key_errors(self) -> None:
        bad_conditions = (
            "exists",
            {"unknown": 1},
            {"path": "$.a", "source": "$.b", "exists": True},
            {"path": "$.a", "operator": "less"},
            {"path": "$.a"},
            {"exists": True},
            {"path": "", "exists": True},
            {"path": "$[", "exists": True},
            {"exists": 1},
            {"path": "$.a", "exists": False, "equals": 1},
        )
        for condition in bad_conditions:
            with self.subTest(condition=condition):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "constant": 1, "condition": condition}])

    def test_condition_equals_requires_source_path(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine([{"target_path": "x", "constant": 1, "condition": {"equals": 1}}])

    def test_collision_key_and_value_validation(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine([{"target_path": "x", "constant": 1, "collision": "overwrite", "merge_strategy": "keep_first"}])
        for collision in ("invalid", None, 1):
            with self.subTest(collision=collision):
                with self.assertRaises(MappingSpecError):
                    MappingEngine([{"target_path": "x", "constant": 1, "on_collision": collision}])
        with self.assertRaises(MappingSpecError):
            MappingEngine({"collision": "invalid", "rules": []})
        with self.assertRaises(MappingSpecError):
            MappingEngine({"collision": "overwrite", "merge_strategy": "error", "rules": []})
        with self.assertRaises(MappingSpecError):
            MappingEngine([], collision="overwrite", merge_strategy="error")

    def test_duplicate_targets_rejected_without_explicit_collision(self) -> None:
        spec = [
            {"target_path": "a", "constant": 1},
            {"target_path": "a", "constant": 2},
        ]
        with self.assertRaises(MappingSpecError):
            MappingEngine(spec)
        result, _ = MappingEngine(spec, collision="overwrite").apply({})
        self.assertEqual(result, {"a": 2})

    def test_duplicate_targets_allowed_by_per_rule_collision(self) -> None:
        spec = [
            {"target_path": "a", "constant": 1, "on_collision": "keep_first"},
            {"target_path": "a", "constant": 2, "on_collision": "keep_first"},
        ]
        result, _ = MappingEngine(spec).apply({})
        self.assertEqual(result, {"a": 1})

    def test_strict_constructor_and_custom_transform_validation(self) -> None:
        with self.assertRaises(MappingSpecError):
            MappingEngine([], strict="yes")
        with self.assertRaises(MappingSpecError):
            MappingEngine([], transforms={"ok": "not-callable"})


class LimitEnforcementTests(unittest.TestCase):
    def test_rule_and_spec_depth_limits(self) -> None:
        with self.assertRaises(MappingLimitError):
            MappingEngine(
                [{"target_path": f"x{i}", "constant": i} for i in range(3)],
                limits=MappingLimits(max_rules=2),
            )
        nested = {
            "target_path": "outer",
            "source_path": "$.items",
            "array": {
                "rules": [
                    {
                        "target_path": "inner",
                        "source_path": "$.items",
                        "array": {"rules": []},
                    }
                ]
            },
        }
        with self.assertRaises(MappingLimitError):
            MappingEngine([nested], limits=MappingLimits(max_depth=1))

    def test_input_structure_limits(self) -> None:
        with self.assertRaises(MappingLimitError):
            MappingEngine([{"target_path": "x", "constant": 1}], limits=MappingLimits(max_depth=1)).apply(
                {"a": {"b": {"c": 1}}}
            )
        with self.assertRaises(MappingLimitError):
            MappingEngine([{"target_path": "x", "constant": 1}], limits=MappingLimits(max_nodes=2)).apply(
                [1, 2, 3]
            )
        with self.assertRaises(MappingLimitError):
            MappingEngine(
                [{"target_path": "x", "constant": 1}], limits=MappingLimits(max_string_length=3)
            ).apply({"text": "long"})

    def test_constant_and_transformed_output_limits(self) -> None:
        with self.assertRaises(MappingLimitError):
            MappingEngine(
                [{"target_path": "x", "constant": {"deep": {"value": 1}}}],
                limits=MappingLimits(max_depth=1),
            )
        with self.assertRaises(MappingLimitError):
            MappingEngine(
                [{"target_path": "x", "source_path": "$.v", "transform": "upper"}],
                limits=MappingLimits(max_string_length=4),
            ).apply({"v": "ßßß"})

    def test_source_and_condition_use_configured_path_limits(self) -> None:
        path_limits = PathLimits(max_expression_length=8)
        limits = MappingLimits(path_limits=path_limits)
        with self.assertRaises(MappingSpecError):
            MappingEngine(
                [{"target_path": "x", "source_path": "$.abcdefgh"}], limits=limits
            )
        with self.assertRaises(MappingSpecError):
            MappingEngine(
                [
                    {
                        "target_path": "x",
                        "constant": 1,
                        "condition": {"path": "$.abcdefghij", "exists": True},
                    }
                ],
                limits=limits,
            )


if __name__ == "__main__":
    unittest.main()

"""Tests for flowforge.plugins.examples."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from flowforge.plugins.examples import (
    EXAMPLE_MANIFESTS,
    csv_sum,
    json_pick,
    register_examples,
    text_stats,
)


class TextStatsTests(unittest.TestCase):
    """Tests for text_stats."""

    def test_counts_characters_words_and_lines(self) -> None:
        result = text_stats("alpha beta\ngamma")
        self.assertEqual(
            result,
            {"char_count": 16, "word_count": 3, "line_count": 2},
        )

    def test_empty_text_has_zero_counts(self) -> None:
        self.assertEqual(
            text_stats(""),
            {"char_count": 0, "word_count": 0, "line_count": 0},
        )

    def test_whitespace_only_text(self) -> None:
        self.assertEqual(
            text_stats("  \t \n"),
            {"char_count": 5, "word_count": 0, "line_count": 1},
        )

    def test_trailing_newline_does_not_add_empty_line(self) -> None:
        self.assertEqual(text_stats("first\nsecond\n")["line_count"], 2)

    def test_unicode_text_counts_code_points_and_words(self) -> None:
        result = text_stats("你好 世界\nflowforge")
        self.assertEqual(
            result,
            {"char_count": 15, "word_count": 3, "line_count": 2},
        )

    def test_single_line_without_newline(self) -> None:
        self.assertEqual(text_stats("hello")["line_count"], 1)

    def test_rejects_non_string(self) -> None:
        with self.assertRaises(TypeError):
            text_stats(123)  # type: ignore[arg-type]


class JsonPickTests(unittest.TestCase):
    """Tests for json_pick."""

    def test_picks_top_level_field(self) -> None:
        self.assertEqual(json_pick({"name": "flowforge"}, "name"), "flowforge")

    def test_picks_nested_fields(self) -> None:
        data = {"user": {"profile": {"city": "Paris"}}}
        self.assertEqual(json_pick(data, "user.profile.city"), "Paris")

    def test_returns_none_when_value_is_none(self) -> None:
        self.assertIsNone(json_pick({"value": None}, "value"))

    def test_picks_list_index(self) -> None:
        self.assertEqual(json_pick({"items": ["a", "b", "c"]}, "items.1"), "b")

    def test_picks_mixed_nested_path(self) -> None:
        data = {"items": [{"tags": ["x", "y"]}, {"tags": ["z"]}]}
        self.assertEqual(json_pick(data, "items.1.tags.0"), "z")

    def test_returns_container_value(self) -> None:
        data = {"items": [{"id": 1}, {"id": 2}]}
        self.assertEqual(json_pick(data, "items"), [{"id": 1}, {"id": 2}])

    def test_accepts_json_string(self) -> None:
        self.assertEqual(json_pick('{"a": {"b": 7}}', "a.b"), 7)

    def test_accepts_json_array_string(self) -> None:
        self.assertEqual(json_pick('[{"id": 4}]', "0.id"), 4)

    def test_missing_top_level_field_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"name": "flowforge"}, "missing")

    def test_missing_nested_field_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"user": {"name": "Ada"}}, "user.age")

    def test_out_of_range_list_index_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"items": [1, 2]}, "items.2")

    def test_non_numeric_list_segment_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"items": [1, 2]}, "items.first")

    def test_negative_list_index_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"items": [1, 2]}, "items.-1")

    def test_traversing_scalar_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            json_pick({"user": "Ada"}, "user.name")

    def test_empty_path_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            json_pick({"name": "flowforge"}, "")

    def test_path_with_empty_segment_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            json_pick({"user": {"name": "Ada"}}, "user..name")

    def test_non_string_path_raises_type_error(self) -> None:
        with self.assertRaises(TypeError):
            json_pick({"name": "flowforge"}, 1)  # type: ignore[arg-type]

    def test_invalid_data_type_raises_type_error(self) -> None:
        with self.assertRaises(TypeError):
            json_pick(123, "name")  # type: ignore[arg-type]

    def test_invalid_json_string_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            json_pick("{not json", "name")

    def test_json_scalar_string_raises_type_error(self) -> None:
        with self.assertRaises(TypeError):
            json_pick("42", "value")


class CsvSumTests(unittest.TestCase):
    """Tests for csv_sum."""

    def test_sums_integer_column(self) -> None:
        result = csv_sum("name,amount\na,2\nb,3\n", "amount")
        self.assertEqual(result, 5)
        self.assertIsInstance(result, int)

    def test_sums_float_column(self) -> None:
        result = csv_sum("amount\n1.5\n2.25\n", "amount")
        self.assertEqual(result, 3.75)
        self.assertIsInstance(result, float)

    def test_sums_mixed_integer_and_float_values(self) -> None:
        result = csv_sum("amount\n2\n0.5\n", "amount")
        self.assertEqual(result, 2.5)

    def test_uses_named_column_and_ignores_others(self) -> None:
        text = "id,amount,label\n1,10,a\n2,15,b\n"
        self.assertEqual(csv_sum(text, "amount"), 25)

    def test_handles_quoted_fields_and_commas(self) -> None:
        text = 'label,amount\n"Widget, large",12\n"Gadget, small",8\n'
        self.assertEqual(csv_sum(text, "amount"), 20)

    def test_header_only_returns_zero(self) -> None:
        self.assertEqual(csv_sum("amount,label\n", "amount"), 0)

    def test_supports_plus_prefixed_and_whitespace_numbers(self) -> None:
        text = "amount\n +2 \n 3.5 \n"
        self.assertEqual(csv_sum(text, "amount"), 5.5)

    def test_missing_column_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("name,amount\na,2\n", "total")

    def test_empty_csv_text_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("   \n", "amount")

    def test_non_numeric_value_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("amount\n2\nnot-a-number\n", "amount")

    def test_empty_cell_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("name,amount\na,2\nb,\n", "amount")

    def test_rejects_nan_and_infinity(self) -> None:
        for value in ("NaN", "inf", "-Infinity"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                csv_sum(f"amount\n{value}\n", "amount")

    def test_rejects_duplicate_header_names(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("amount,amount\n1,2\n", "amount")

    def test_rejects_non_string_csv_text(self) -> None:
        with self.assertRaises(TypeError):
            csv_sum(b"amount\n1\n", "amount")  # type: ignore[arg-type]

    def test_rejects_non_string_column(self) -> None:
        with self.assertRaises(TypeError):
            csv_sum("amount\n1\n", 1)  # type: ignore[arg-type]

    def test_blank_column_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            csv_sum("amount\n1\n", "   ")


class ExampleMetadataTests(unittest.TestCase):
    """Tests for EXAMPLE_MANIFESTS and register_examples."""

    def test_example_manifests_have_required_fields(self) -> None:
        expected_names = {"text_stats", "json_pick", "csv_sum"}
        self.assertEqual(set(EXAMPLE_MANIFESTS), expected_names)
        for key, manifest in EXAMPLE_MANIFESTS.items():
            with self.subTest(name=key):
                self.assertEqual(
                    set(manifest),
                    {"name", "version", "description", "permissions"},
                )
                self.assertEqual(manifest["name"], key)
                self.assertEqual(manifest["version"], "1.0.0")
                self.assertTrue(manifest["description"])

    def test_example_manifests_declare_no_permissions(self) -> None:
        for name, manifest in EXAMPLE_MANIFESTS.items():
            with self.subTest(name=name):
                self.assertEqual(manifest["permissions"], [])

    def test_register_examples_returns_all_handlers(self) -> None:
        handlers = register_examples(object())
        self.assertEqual(
            handlers,
            {
                "text_stats": text_stats,
                "json_pick": json_pick,
                "csv_sum": csv_sum,
            },
        )

    def test_register_examples_accepts_no_registry_argument(self) -> None:
        handlers = register_examples()
        self.assertEqual(set(handlers), set(EXAMPLE_MANIFESTS))

    def test_register_examples_does_not_mutate_registry(self) -> None:
        registry = Mock()
        register_examples(registry)
        registry.register.assert_not_called()

    def test_registered_handlers_are_runnable(self) -> None:
        handlers = register_examples(object())
        self.assertEqual(handlers["text_stats"]("one two")["word_count"], 2)
        self.assertEqual(handlers["json_pick"]({"a": 1}, "a"), 1)
        self.assertEqual(handlers["csv_sum"]("n\n2\n", "n"), 2)


if __name__ == "__main__":
    unittest.main()

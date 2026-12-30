"""Tests for FlowForge query sorting."""

from __future__ import annotations

import unittest

from flowforge.query import (
    SortDirection,
    SortField,
    SortOptions,
    SortSpec,
    SortSyntaxError,
    SortValidationError,
    build_comparator,
    natural_sort_key,
    parse_sort,
    sort_records,
)


SCHEMA = {
    "id": "int",
    "name": "str",
    "created_at": "datetime",
    "rank": "int",
    "customer": {"type": "str"},
    "customer.name": "str",
}


class SortSpecParsingTests(unittest.TestCase):
    def test_empty_spec(self) -> None:
        spec = parse_sort("", SCHEMA)
        self.assertEqual(spec.fields, ())
        self.assertTrue(spec.is_empty)

    def test_single_ascending_field(self) -> None:
        spec = parse_sort("name", SCHEMA)
        self.assertEqual(spec.fields, (SortField("name", SortDirection.ASC),))

    def test_plus_prefix_ascending(self) -> None:
        spec = parse_sort("+name", SCHEMA)
        self.assertEqual(spec.fields[0].direction, SortDirection.ASC)

    def test_minus_prefix_descending(self) -> None:
        spec = parse_sort("-created_at", SCHEMA)
        self.assertEqual(spec.fields[0].direction, SortDirection.DESC)

    def test_multiple_fields(self) -> None:
        spec = parse_sort("-created_at,+name", SCHEMA)
        self.assertEqual(
            spec.fields,
            (
                SortField("created_at", SortDirection.DESC),
                SortField("name", SortDirection.ASC),
            ),
        )

    def test_whitespace_is_ignored(self) -> None:
        spec = parse_sort("  -created_at , +name  ", SCHEMA)
        self.assertEqual(len(spec.fields), 2)

    def test_dotted_field(self) -> None:
        self.assertEqual(parse_sort("-customer.name", SCHEMA).fields[0].field, "customer.name")

    def test_empty_token_rejected(self) -> None:
        for value in (",", "name,", ",name", "name,,rank"):
            with self.subTest(value=value):
                with self.assertRaises(SortSyntaxError):
                    parse_sort(value, SCHEMA)

    def test_bare_sign_rejected(self) -> None:
        for value in ("+", "-", "++name", "--name", "+-name"):
            with self.subTest(value=value):
                with self.assertRaises(SortSyntaxError):
                    parse_sort(value, SCHEMA)

    def test_unknown_field_rejected(self) -> None:
        with self.assertRaises(SortValidationError) as ctx:
            parse_sort("secret", SCHEMA)
        self.assertIn("secret", str(ctx.exception))

    def test_injection_like_field_rejected_as_syntax(self) -> None:
        for value in ("name;DROP TABLE x", "name DESC", "name--", "1name", "name..x"):
            with self.subTest(value=value):
                with self.assertRaises(SortSyntaxError):
                    parse_sort(value, SCHEMA)

    def test_duplicate_field_rejected(self) -> None:
        with self.assertRaises(SortValidationError):
            parse_sort("name,-name", SCHEMA)

    def test_field_count_limit(self) -> None:
        options = SortOptions(max_fields=1)
        with self.assertRaises(SortValidationError):
            parse_sort("name,rank", SCHEMA, options=options)

    def test_spec_text_round_trip(self) -> None:
        spec = parse_sort("-created_at,+name", SCHEMA)
        self.assertEqual(str(spec), "-created_at,+name")
        self.assertEqual(spec.to_string(), "-created_at,+name")

    def test_direct_spec_validation(self) -> None:
        with self.assertRaises(SortValidationError):
            SortSpec((SortField("name", "sideways"),))  # type: ignore[arg-type]
        with self.assertRaises(SortValidationError):
            SortSpec((SortField("name", SortDirection.ASC), SortField("name", SortDirection.DESC)))

    def test_sort_options_validation(self) -> None:
        with self.assertRaises(SortValidationError):
            SortOptions(nulls="middle")  # type: ignore[arg-type]
        with self.assertRaises(SortValidationError):
            SortOptions(max_fields=0)
        with self.assertRaises(SortValidationError):
            SortOptions(case_insensitive=1)  # type: ignore[arg-type]
        with self.assertRaises(SortValidationError):
            SortOptions(natural="yes")  # type: ignore[arg-type]

    def test_non_string_spec_rejected(self) -> None:
        with self.assertRaises(SortSyntaxError):
            parse_sort(123, SCHEMA)  # type: ignore[arg-type]


class StableSortingTests(unittest.TestCase):
    def test_empty_spec_preserves_input_order(self) -> None:
        rows = [{"id": 1}, {"id": 3}, {"id": 2}]
        self.assertEqual(sort_records(rows, "", SCHEMA), rows)

    def test_single_field_ascending(self) -> None:
        rows = [{"id": 1, "rank": 3}, {"id": 2, "rank": 1}, {"id": 3, "rank": 2}]
        self.assertEqual([row["id"] for row in sort_records(rows, "+rank", SCHEMA)], [2, 3, 1])

    def test_single_field_descending(self) -> None:
        rows = [{"id": 1, "rank": 3}, {"id": 2, "rank": 1}, {"id": 3, "rank": 2}]
        self.assertEqual([row["id"] for row in sort_records(rows, "-rank", SCHEMA)], [1, 3, 2])

    def test_multi_key_sort(self) -> None:
        rows = [
            {"id": 1, "rank": 2, "name": "z"},
            {"id": 2, "rank": 1, "name": "b"},
            {"id": 3, "rank": 2, "name": "a"},
            {"id": 4, "rank": 1, "name": "a"},
        ]
        result = sort_records(rows, "+rank,+name", SCHEMA)
        self.assertEqual([row["id"] for row in result], [4, 2, 3, 1])

    def test_mixed_directions(self) -> None:
        rows = [
            {"id": 1, "rank": 1, "name": "a"},
            {"id": 2, "rank": 1, "name": "c"},
            {"id": 3, "rank": 2, "name": "b"},
        ]
        result = sort_records(rows, "-rank,+name", SCHEMA)
        self.assertEqual([row["id"] for row in result], [3, 1, 2])

    def test_duplicate_keys_remain_stable(self) -> None:
        rows = [{"id": index, "rank": 1} for index in range(1, 8)]
        result = sort_records(rows, "+rank", SCHEMA)
        self.assertEqual([row["id"] for row in result], list(range(1, 8)))

    def test_id_is_final_tie_breaker(self) -> None:
        rows = [{"id": 3, "rank": 1}, {"id": 1, "rank": 1}, {"id": 2, "rank": 1}]
        self.assertEqual([row["id"] for row in sort_records(rows, "+rank", SCHEMA)], [1, 2, 3])

    def test_missing_field_uses_null_semantics(self) -> None:
        rows = [{"id": 1, "rank": 2}, {"id": 2}, {"id": 3, "rank": 1}]
        self.assertEqual([row["id"] for row in sort_records(rows, "+rank", SCHEMA)], [3, 1, 2])

    def test_sort_does_not_mutate_input(self) -> None:
        rows = [{"id": 1, "rank": 2}, {"id": 2, "rank": 1}]
        original = [dict(row) for row in rows]
        result = sort_records(rows, "+rank", SCHEMA)
        self.assertEqual(rows, original)
        self.assertIsNot(result, rows)

    def test_sort_accepts_prebuilt_spec(self) -> None:
        spec = parse_sort("-rank", SCHEMA)
        rows = [{"id": 1, "rank": 2}, {"id": 2, "rank": 1}]
        self.assertEqual([row["id"] for row in sort_records(rows, spec, SCHEMA)], [1, 2])

    def test_comparator_builder(self) -> None:
        compare = build_comparator(parse_sort("+rank,-name", SCHEMA))
        self.assertLess(compare({"rank": 1, "name": "z"}, {"rank": 2, "name": "a"}), 0)
        self.assertLess(compare({"rank": 1, "name": "z"}, {"rank": 1, "name": "a"}), 0)
        self.assertEqual(compare({"rank": 1, "name": "a"}, {"rank": 1, "name": "a"}), 0)

    def test_nested_path_sort(self) -> None:
        rows = [
            {"id": 1, "customer": {"name": "beta"}},
            {"id": 2, "customer": {"name": "alpha"}},
            {"id": 3, "customer": {}},
        ]
        result = sort_records(rows, "+customer.name", SCHEMA)
        self.assertEqual([row["id"] for row in result], [2, 1, 3])

    def test_mixed_value_types_do_not_crash(self) -> None:
        rows = [{"id": 1, "rank": "x"}, {"id": 2, "rank": 2}, {"id": 3, "rank": 1}]
        result = sort_records(rows, "+rank", SCHEMA)
        self.assertEqual({row["id"] for row in result}, {1, 2, 3})


class NullOrderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            {"id": 1, "rank": 2},
            {"id": 2, "rank": None},
            {"id": 3, "rank": 1},
            {"id": 4, "rank": None},
        ]

    def test_ascending_nulls_last_by_default(self) -> None:
        result = sort_records(self.rows, "+rank", SCHEMA)
        self.assertEqual([row["id"] for row in result], [3, 1, 2, 4])

    def test_descending_nulls_last_by_default(self) -> None:
        result = sort_records(self.rows, "-rank", SCHEMA)
        self.assertEqual([row["id"] for row in result], [1, 3, 2, 4])

    def test_ascending_nulls_first(self) -> None:
        result = sort_records(
            self.rows,
            "+rank",
            SCHEMA,
            options=SortOptions(nulls="first"),
        )
        self.assertEqual([row["id"] for row in result], [2, 4, 3, 1])

    def test_descending_nulls_first(self) -> None:
        result = sort_records(
            self.rows,
            "-rank",
            SCHEMA,
            options=SortOptions(nulls="first"),
        )
        self.assertEqual([row["id"] for row in result], [2, 4, 1, 3])

    def test_both_none_values_compare_equal(self) -> None:
        compare = build_comparator(
            parse_sort("+rank", SCHEMA),
            options=SortOptions(nulls="first"),
        )
        self.assertEqual(compare({"rank": None}, {"rank": None}), 0)

    def test_missing_and_none_are_equivalent(self) -> None:
        rows = [{"id": 1, "rank": 1}, {"id": 2}, {"id": 3, "rank": None}]
        result = sort_records(
            rows,
            "+rank",
            SCHEMA,
            options=SortOptions(nulls="first"),
        )
        self.assertEqual([row["id"] for row in result], [2, 3, 1])

    def test_nulls_option_per_sort(self) -> None:
        compare_last = build_comparator(parse_sort("+rank", SCHEMA))
        compare_first = build_comparator(
            parse_sort("+rank", SCHEMA),
            options=SortOptions(nulls="first"),
        )
        self.assertGreater(compare_last({"rank": None}, {"rank": 1}), 0)
        self.assertLess(compare_first({"rank": None}, {"rank": 1}), 0)


class CaseInsensitiveSortingTests(unittest.TestCase):
    def test_case_sensitive_by_default(self) -> None:
        rows = [{"id": 1, "name": "alpha"}, {"id": 2, "name": "Beta"}, {"id": 3, "name": "beta"}]
        result = sort_records(rows, "+name", SCHEMA)
        self.assertEqual([row["id"] for row in result], [2, 1, 3])

    def test_case_insensitive_sort(self) -> None:
        rows = [{"id": 1, "name": "beta"}, {"id": 2, "name": "Alpha"}, {"id": 3, "name": "beta"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(case_insensitive=True),
        )
        self.assertEqual([row["id"] for row in result], [2, 1, 3])

    def test_case_insensitive_uses_casefold(self) -> None:
        compare = build_comparator(
            parse_sort("+name", SCHEMA),
            options=SortOptions(case_insensitive=True),
        )
        self.assertEqual(compare({"name": "STRASSE"}, {"name": "straße"}), 0)

    def test_case_insensitive_does_not_alter_non_strings(self) -> None:
        rows = [{"id": 1, "rank": 10}, {"id": 2, "rank": 2}]
        result = sort_records(
            rows,
            "+rank",
            SCHEMA,
            options=SortOptions(case_insensitive=True),
        )
        self.assertEqual([row["id"] for row in result], [2, 1])


class NaturalSortingTests(unittest.TestCase):
    def test_lexical_sort_without_natural_option(self) -> None:
        rows = [{"id": 1, "name": "item10"}, {"id": 2, "name": "item2"}]
        result = sort_records(rows, "+name", SCHEMA)
        self.assertEqual([row["id"] for row in result], [1, 2])

    def test_natural_sort_orders_embedded_numbers(self) -> None:
        rows = [{"id": 1, "name": "item10"}, {"id": 2, "name": "item2"}, {"id": 3, "name": "item1"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(natural=True),
        )
        self.assertEqual([row["id"] for row in result], [3, 2, 1])

    def test_natural_sort_handles_multiple_number_groups(self) -> None:
        rows = [{"id": 1, "name": "a2b10"}, {"id": 2, "name": "a2b2"}, {"id": 3, "name": "a1b99"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(natural=True),
        )
        self.assertEqual([row["id"] for row in result], [3, 2, 1])

    def test_natural_sort_leading_zeros(self) -> None:
        rows = [{"id": 1, "name": "item010"}, {"id": 2, "name": "item2"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(natural=True),
        )
        self.assertEqual([row["id"] for row in result], [2, 1])

    def test_natural_sort_decimals(self) -> None:
        rows = [{"id": 1, "name": "v1.10"}, {"id": 2, "name": "v1.2"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(natural=True),
        )
        self.assertEqual([row["id"] for row in result], [2, 1])

    def test_natural_sort_huge_digit_run_is_bounded(self) -> None:
        huge = "9" * 5000
        key = natural_sort_key(f"x{huge}")
        self.assertEqual(key[0], (1, "x"))
        self.assertEqual(key[1][0], 0)
        self.assertIsInstance(key[1][1], int)

    def test_natural_sort_combined_with_case_insensitive(self) -> None:
        rows = [{"id": 1, "name": "Item10"}, {"id": 2, "name": "item2"}]
        result = sort_records(
            rows,
            "+name",
            SCHEMA,
            options=SortOptions(natural=True, case_insensitive=True),
        )
        self.assertEqual([row["id"] for row in result], [2, 1])

    def test_natural_sort_key_direct(self) -> None:
        self.assertLess(natural_sort_key("a2"), natural_sort_key("a10"))
        self.assertLess(natural_sort_key("2"), natural_sort_key("a"))


if __name__ == "__main__":
    unittest.main()

"""Tests for FlowForge query filtering and SQL rendering."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

from flowforge.query import (
    FieldSchema,
    FilterClause,
    FilterExpression,
    FilterLimits,
    FilterOperator,
    FilterSyntaxError,
    FilterValidationError,
    build_where,
    compile_filter,
    normalize_schema,
    parse_filter,
    quote_identifier,
)


SCHEMA = {
    "id": "int",
    "status": {
        "type": "enum",
        "values": ["running", "succeeded", "failed"],
    },
    "amount": "float",
    "count": "int",
    "active": "bool",
    "name": "str",
    "tag": "str",
    "created": "date",
    "updated_at": "datetime",
    "deleted_at": "datetime",
    "note": "str",
    "code": {"type": "str", "allowed_operators": ["eq"]},
    "customer.age": "int",
}


def record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": 1,
        "status": "running",
        "amount": 10.5,
        "count": 2,
        "active": True,
        "name": "Alpha",
        "tag": "a",
        "created": date(2026, 1, 15),
        "updated_at": datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc),
        "deleted_at": None,
        "note": "hello",
        "code": "X1",
        "customer": {"age": 30},
    }
    base.update(overrides)
    return base


class FilterOperatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.records = [
            record(id=1, status="running", amount=10.5, count=2, active=True, name="Alpha", tag="a"),
            record(id=2, status="succeeded", amount=20.0, count=5, active=False, name="Beta", tag="b"),
            record(id=3, status="failed", amount=30.5, count=8, active=True, name="Gamma", tag="c"),
        ]

    def ids(self, filter_str: str) -> list[int]:
        predicate = compile_filter(filter_str, SCHEMA)
        return [int(item["id"]) for item in self.records if predicate(item)]

    def test_eq_operator(self) -> None:
        self.assertEqual(self.ids("status:eq:running"), [1])

    def test_ne_operator(self) -> None:
        self.assertEqual(self.ids("status:ne:running"), [2, 3])

    def test_gt_operator(self) -> None:
        self.assertEqual(self.ids("amount:gt:20"), [3])

    def test_gte_operator(self) -> None:
        self.assertEqual(self.ids("amount:gte:20"), [2, 3])

    def test_lt_operator(self) -> None:
        self.assertEqual(self.ids("count:lt:5"), [1])

    def test_lte_operator(self) -> None:
        self.assertEqual(self.ids("count:lte:5"), [1, 2])

    def test_in_operator(self) -> None:
        self.assertEqual(self.ids("tag:in:a|c"), [1, 3])

    def test_nin_operator(self) -> None:
        self.assertEqual(self.ids("tag:nin:a|c"), [2])

    def test_contains_operator(self) -> None:
        self.assertEqual(self.ids("name:contains:lph"), [1])

    def test_startswith_operator(self) -> None:
        self.assertEqual(self.ids("name:startswith:Be"), [2])

    def test_endswith_operator(self) -> None:
        self.assertEqual(self.ids("name:endswith:ma"), [3])

    def test_isnull_operator_defaults_to_true(self) -> None:
        self.assertEqual(self.ids("deleted_at:isnull"), [1, 2, 3])
        self.assertEqual(self.ids("deleted_at:isnull:"), [1, 2, 3])

    def test_isnull_false_matches_non_null(self) -> None:
        items = [record(id=1), record(id=2, deleted_at=datetime(2026, 1, 1, tzinfo=timezone.utc))]
        predicate = compile_filter("deleted_at:isnull:false", SCHEMA)
        self.assertEqual([item["id"] for item in items if predicate(item)], [2])

    def test_notnull_operator_defaults_to_true(self) -> None:
        self.assertEqual(self.ids("note:notnull"), [1, 2, 3])

    def test_notnull_false_matches_null(self) -> None:
        items = [record(id=1, note=None), record(id=2, note="x")]
        predicate = compile_filter("note:notnull:false", SCHEMA)
        self.assertEqual([item["id"] for item in items if predicate(item)], [1])

    def test_between_is_inclusive(self) -> None:
        self.assertEqual(self.ids("created:between:2026-01-01,2026-01-15"), [1, 2, 3])
        self.assertEqual(self.ids("amount:between:20,30.5"), [2, 3])

    def test_between_combined_with_following_clause(self) -> None:
        self.assertEqual(
            self.ids("created:between:2026-01-01,2026-02-01,status:eq:failed"),
            [3],
        )

    def test_and_combination(self) -> None:
        self.assertEqual(self.ids("status:eq:running,amount:gte:10,count:lt:3"), [1])

    def test_empty_filter_matches_all(self) -> None:
        self.assertEqual(self.ids(""), [1, 2, 3])
        self.assertEqual(self.ids("   "), [1, 2, 3])

    def test_dotted_path_predicate(self) -> None:
        self.assertEqual(self.ids("customer.age:gte:30"), [1, 2, 3])
        items = [record(id=1, customer={"age": 18}), record(id=2, customer={"age": 40})]
        predicate = compile_filter("customer.age:lt:21", SCHEMA)
        self.assertEqual([item["id"] for item in items if predicate(item)], [1])

    def test_missing_field_semantics(self) -> None:
        items = [{"id": 1}]
        self.assertFalse(compile_filter("name:eq:Alpha", SCHEMA)(items[0]))
        self.assertFalse(compile_filter("name:ne:Alpha", SCHEMA)(items[0]))
        self.assertFalse(compile_filter("name:nin:Alpha", SCHEMA)(items[0]))
        self.assertTrue(compile_filter("name:isnull", SCHEMA)(items[0]))
        self.assertFalse(compile_filter("name:notnull", SCHEMA)(items[0]))

    def test_compile_filter_is_callable_and_reusable(self) -> None:
        predicate = compile_filter("count:gte:5", SCHEMA)
        self.assertTrue(callable(predicate))
        self.assertIsInstance(predicate, FilterExpression)
        self.assertTrue(predicate(record(count=5)))
        self.assertFalse(predicate(record(count=4)))
        self.assertEqual(predicate.fingerprint(), predicate.fingerprint())

    def test_string_value_with_colon_is_preserved(self) -> None:
        items = [record(id=1, name="http://example.test"), record(id=2, name="other")]
        predicate = compile_filter("name:eq:http://example.test", SCHEMA)
        self.assertEqual([item["id"] for item in items if predicate(item)], [1])


class FilterCoercionTests(unittest.TestCase):
    def test_int_coercion(self) -> None:
        predicate = compile_filter("count:eq:5", SCHEMA)
        self.assertTrue(predicate(record(count=5)))
        self.assertTrue(predicate(record(count="5")))

    def test_int_coercion_errors(self) -> None:
        for value in ("abc", "5.0", "1e3", "true"):
            with self.subTest(value=value):
                with self.assertRaises(FilterValidationError) as ctx:
                    compile_filter(f"count:eq:{value}", SCHEMA)
                self.assertIn("int", str(ctx.exception))

    def test_float_coercion(self) -> None:
        predicate = compile_filter("amount:gte:1e2", SCHEMA)
        self.assertTrue(predicate(record(amount=100)))
        self.assertFalse(predicate(record(amount=99.9)))

    def test_float_coercion_errors(self) -> None:
        for value in ("nan", "inf", "-inf", "1_000", "abc"):
            with self.subTest(value=value):
                with self.assertRaises(FilterValidationError):
                    compile_filter(f"amount:eq:{value}", SCHEMA)

    def test_bool_coercion(self) -> None:
        self.assertTrue(compile_filter("active:eq:true", SCHEMA)(record(active=True)))
        self.assertTrue(compile_filter("active:eq:1", SCHEMA)(record(active=True)))
        self.assertTrue(compile_filter("active:eq:false", SCHEMA)(record(active=False)))
        self.assertTrue(compile_filter("active:eq:0", SCHEMA)(record(active=False)))

    def test_bool_coercion_errors(self) -> None:
        for value in ("yes", "maybe", "2"):
            with self.subTest(value=value):
                with self.assertRaises(FilterValidationError):
                    compile_filter(f"active:eq:{value}", SCHEMA)

    def test_date_coercion(self) -> None:
        predicate = compile_filter("created:eq:2026-01-15", SCHEMA)
        self.assertTrue(predicate(record(created=date(2026, 1, 15))))
        self.assertTrue(predicate(record(created="2026-01-15")))

    def test_date_coercion_errors(self) -> None:
        for value in ("2026-1-15", "2026-02-30", "15/01/2026", "2026-01-15T00:00:00Z"):
            with self.subTest(value=value):
                with self.assertRaises(FilterValidationError):
                    compile_filter(f"created:eq:{value}", SCHEMA)

    def test_datetime_coercion_with_z_and_offset(self) -> None:
        predicate = compile_filter("updated_at:eq:2026-01-15T10:00:00Z", SCHEMA)
        self.assertTrue(predicate(record(updated_at="2026-01-15T10:00:00Z")))
        self.assertTrue(predicate(record(updated_at="2026-01-15T12:00:00+02:00")))

    def test_datetime_naive_is_treated_as_utc(self) -> None:
        predicate = compile_filter("updated_at:eq:2026-01-15T10:00:00", SCHEMA)
        self.assertTrue(predicate(record(updated_at="2026-01-15T10:00:00Z")))

    def test_datetime_coercion_errors(self) -> None:
        for value in ("2026-01-15", "not-a-date", "2026-13-01T00:00:00Z"):
            with self.subTest(value=value):
                with self.assertRaises(FilterValidationError):
                    compile_filter(f"updated_at:eq:{value}", SCHEMA)

    def test_enum_coercion(self) -> None:
        predicate = compile_filter("status:eq:running", SCHEMA)
        self.assertTrue(predicate(record(status="running")))
        self.assertFalse(predicate(record(status="succeeded")))

    def test_enum_coercion_errors(self) -> None:
        with self.assertRaises(FilterValidationError) as ctx:
            compile_filter("status:eq:unknown", SCHEMA)
        self.assertIn("running", str(ctx.exception))

    def test_record_type_mismatch_does_not_raise(self) -> None:
        predicate = compile_filter("count:gte:5", SCHEMA)
        self.assertFalse(predicate(record(count="not-an-int")))
        self.assertFalse(predicate(record(count=None)))


class FilterValidationTests(unittest.TestCase):
    def test_unknown_field_rejected(self) -> None:
        with self.assertRaises(FilterValidationError) as ctx:
            compile_filter("password:eq:secret", SCHEMA)
        self.assertIn("password", str(ctx.exception))

    def test_unknown_operator_rejected(self) -> None:
        with self.assertRaises(FilterValidationError):
            compile_filter("name:regex:foo", SCHEMA)

    def test_operator_not_allowed_for_type(self) -> None:
        with self.assertRaises(FilterValidationError):
            compile_filter("count:contains:1", SCHEMA)
        with self.assertRaises(FilterValidationError):
            compile_filter("active:gt:true", SCHEMA)
        with self.assertRaises(FilterValidationError):
            compile_filter("status:contains:run", SCHEMA)

    def test_per_field_operator_allowlist(self) -> None:
        self.assertTrue(compile_filter("code:eq:X1", SCHEMA)(record(code="X1")))
        with self.assertRaises(FilterValidationError):
            compile_filter("code:contains:X", SCHEMA)

    def test_malformed_missing_colon_rejected(self) -> None:
        for filter_str in ("name", "name:eq", "name::x"):
            with self.subTest(filter_str=filter_str):
                with self.assertRaises(FilterSyntaxError):
                    compile_filter(filter_str, SCHEMA)

    def test_empty_clause_rejected(self) -> None:
        for filter_str in (",name:eq:Alpha", "name:eq:Alpha,", "name:eq:Alpha,,count:eq:1"):
            with self.subTest(filter_str=filter_str):
                with self.assertRaises(FilterSyntaxError):
                    compile_filter(filter_str, SCHEMA)

    def test_non_unary_empty_value_rejected(self) -> None:
        for filter_str in ("name:eq:", "count:gte:", "tag:in:", "created:between:"):
            with self.subTest(filter_str=filter_str):
                with self.assertRaises(FilterValidationError):
                    compile_filter(filter_str, SCHEMA)

    def test_between_requires_exactly_two_values(self) -> None:
        for filter_str in ("count:between:1", "count:between:1,2,3"):
            with self.subTest(filter_str=filter_str):
                with self.assertRaises(FilterValidationError):
                    compile_filter(filter_str, SCHEMA)

    def test_in_rejects_empty_items(self) -> None:
        for filter_str in ("tag:in:a||b", "tag:in:|a", "tag:in:a|"):
            with self.subTest(filter_str=filter_str):
                with self.assertRaises(FilterValidationError):
                    compile_filter(filter_str, SCHEMA)

    def test_filter_clause_limit(self) -> None:
        limits = FilterLimits(max_clauses=1)
        with self.assertRaises(FilterValidationError):
            compile_filter("name:eq:Alpha,count:eq:2", SCHEMA, limits=limits)

    def test_filter_value_length_limit(self) -> None:
        limits = FilterLimits(max_value_length=3)
        with self.assertRaises(FilterValidationError):
            compile_filter("name:eq:abcd", SCHEMA, limits=limits)

    def test_filter_string_length_limit(self) -> None:
        limits = FilterLimits(max_filter_length=10)
        with self.assertRaises(FilterValidationError):
            compile_filter("name:eq:Alpha", SCHEMA, limits=limits)

    def test_in_value_count_limit(self) -> None:
        limits = FilterLimits(max_in_values=2)
        with self.assertRaises(FilterValidationError):
            compile_filter("tag:in:a|b|c", SCHEMA, limits=limits)

    def test_nul_character_rejected(self) -> None:
        with self.assertRaises(FilterSyntaxError):
            compile_filter("name:eq:a\x00b", SCHEMA)

    def test_field_allowlist_rejects_injection_like_field(self) -> None:
        with self.assertRaises(FilterValidationError):
            compile_filter("name;DROP:eq:x", SCHEMA)

    def test_schema_validation(self) -> None:
        with self.assertRaises(FilterValidationError):
            FieldSchema("bad field", "str")
        with self.assertRaises(FilterValidationError):
            FieldSchema("name", "bogus")
        with self.assertRaises(FilterValidationError):
            FieldSchema("name", "str", allowed_operators=("gt",))
        with self.assertRaises(FilterValidationError):
            FieldSchema("status", "enum", enum_values=("a", "a"))
        with self.assertRaises(FilterValidationError):
            normalize_schema({"x": {"type": "str", "unknown": True}})
        with self.assertRaises(FilterValidationError):
            normalize_schema({"x": 123})
        with self.assertRaises(FilterValidationError):
            normalize_schema([])  # type: ignore[arg-type]

    def test_filter_limits_validation(self) -> None:
        for kwargs in (
            {"max_clauses": 0},
            {"max_value_length": -1},
            {"max_in_values": True},
            {"max_filter_length": 0},
            {"max_dotted_depth": 0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(FilterValidationError):
                    FilterLimits(**kwargs)  # type: ignore[arg-type]


class FilterSqlTests(unittest.TestCase):
    def test_sql_eq_and_injection_string_stays_param(self) -> None:
        value = "'; DROP TABLE users; --"
        where, params = build_where(f"name:eq:{value}", SCHEMA)
        self.assertEqual(where, '"name" = ?')
        self.assertEqual(params, (value,))
        self.assertNotIn("DROP", where)

    def test_sql_comparison_and_between(self) -> None:
        where, params = build_where("amount:gte:100", SCHEMA)
        self.assertEqual((where, params), ('"amount" >= ?', (100.0,)))

        where, params = build_where("created:between:2026-01-01,2026-02-01", SCHEMA)
        self.assertEqual(where, '"created" BETWEEN ? AND ?')
        self.assertEqual(params, (date(2026, 1, 1), date(2026, 2, 1)))

    def test_sql_in_and_nin(self) -> None:
        where, params = build_where("tag:in:a|b", SCHEMA)
        self.assertEqual(where, '"tag" IN (?, ?)')
        self.assertEqual(params, ("a", "b"))

        where, params = build_where("tag:nin:a|b", SCHEMA)
        self.assertEqual(where, '"tag" NOT IN (?, ?)')
        self.assertEqual(params, ("a", "b"))

    def test_sql_like_escaping(self) -> None:
        where, params = compile_filter("name:contains:50%_x", SCHEMA).to_sql()
        self.assertEqual(where, '"name" LIKE ? ESCAPE \'\\\'')
        self.assertEqual(params, ("%50\\%\\_x%",))

        where, params = compile_filter("name:startswith:a\\b", SCHEMA).to_sql()
        self.assertEqual(where, '"name" LIKE ? ESCAPE \'\\\'')
        self.assertEqual(params, ("a\\\\b%",))

        _, params = compile_filter("name:endswith:z", SCHEMA).to_sql()
        self.assertEqual(params, ("%z",))

    def test_sql_null_clauses_have_no_params(self) -> None:
        self.assertEqual(
            compile_filter("deleted_at:isnull", SCHEMA).to_sql(),
            ('"deleted_at" IS NULL', ()),
        )
        self.assertEqual(
            compile_filter("deleted_at:isnull:false", SCHEMA).to_sql(),
            ('"deleted_at" IS NOT NULL', ()),
        )
        self.assertEqual(
            compile_filter("note:notnull", SCHEMA).to_sql(),
            ('"note" IS NOT NULL', ()),
        )
        self.assertEqual(
            compile_filter("note:notnull:false", SCHEMA).to_sql(),
            ('"note" IS NULL', ()),
        )

    def test_sql_and_combination(self) -> None:
        where, params = build_where("status:eq:running,amount:gte:10", SCHEMA)
        self.assertEqual(where, '"status" = ? AND "amount" >= ?')
        self.assertEqual(params, ("running", 10.0))

    def test_sql_empty_filter_returns_empty_where(self) -> None:
        self.assertEqual(build_where("", SCHEMA), ("", ()))

    def test_sql_identifier_quoting_and_allowlist_recheck(self) -> None:
        self.assertEqual(quote_identifier("customer.age"), '"customer"."age"')
        where, params = build_where("customer.age:gte:30", SCHEMA)
        self.assertEqual((where, params), ('"customer"."age" >= ?', (30,)))

        fields = normalize_schema(SCHEMA)
        expression = FilterExpression(
            (FilterClause("evil", FilterOperator.EQ, "x"),),
            fields,
        )
        with self.assertRaises(FilterValidationError):
            expression.to_sql()

    def test_sql_custom_placeholder_and_quote(self) -> None:
        expression = compile_filter("customer.age:in:20|30", SCHEMA)
        where, params = expression.to_sql(
            quote=lambda part: f"[{part.replace('.', '].[')}]",
            placeholder="%s",
        )
        self.assertEqual(where, '[customer].[age] IN (%s, %s)')
        self.assertEqual(params, (20, 30))

    def test_sql_rejects_unsafe_placeholder(self) -> None:
        expression = compile_filter("name:eq:x", SCHEMA)
        with self.assertRaises(FilterValidationError):
            expression.to_sql(placeholder="?; DROP TABLE users")

    def test_fingerprint_stable_and_sensitive(self) -> None:
        first = parse_filter("status:eq:running,amount:gte:10", SCHEMA)
        spaced = parse_filter(" status:eq:running , amount:gte:10 ", SCHEMA)
        changed = parse_filter("status:eq:succeeded,amount:gte:10", SCHEMA)
        empty = parse_filter("", SCHEMA)
        self.assertEqual(first.fingerprint(), spaced.fingerprint())
        self.assertNotEqual(first.fingerprint(), changed.fingerprint())
        self.assertNotEqual(first.fingerprint(), empty.fingerprint())
        self.assertEqual(len(first.fingerprint()), 64)


if __name__ == "__main__":
    unittest.main()

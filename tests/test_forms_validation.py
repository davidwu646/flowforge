import unittest
from datetime import date, datetime, timezone

from flowforge.forms import (
    FieldError,
    FormField,
    FormSchema,
    SubmissionValidationError,
    UnknownFieldPolicy,
    VisibilityRule,
    collect_field_errors,
    validate_submission,
)


def schema_with(*fields, policy=UnknownFieldPolicy.REJECT):
    return FormSchema(id="test-form", title="Test Form", fields=tuple(fields), unknown_field_policy=policy)


def one_field(field_type, **kwargs):
    policy = kwargs.pop("policy", UnknownFieldPolicy.REJECT)
    return schema_with(FormField(name="value", label="Value", type=field_type, **kwargs), policy=policy)


class FormValidationTests(unittest.TestCase):
    def test_text_textarea_hidden_require_strings(self):
        for kind in ("text", "textarea", "hidden"):
            with self.subTest(kind=kind):
                schema = one_field(kind)
                self.assertEqual(validate_submission(schema, {"value": "ok"})["value"], "ok")
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": 123})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_type")

    def test_number_coercion(self):
        schema = one_field("number")
        self.assertEqual(validate_submission(schema, {"value": 3}), {"value": 3.0})
        self.assertEqual(validate_submission(schema, {"value": " 2.5 "}), {"value": 2.5})
        for bad in (True, "abc", "nan", "inf", []):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertIn(ctx.exception.errors[0].code, {"invalid_type", "invalid_number"})

    def test_integer_coercion(self):
        schema = one_field("integer")
        for raw, expected in ((3, 3), (3.0, 3), (" 42 ", 42), ("+7", 7), ("-2", -2)):
            with self.subTest(raw=raw):
                self.assertEqual(validate_submission(schema, {"value": raw})["value"], expected)
        for bad in (True, 2.5, "2.0", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertIn(ctx.exception.errors[0].code, {"invalid_type", "invalid_integer"})

    def test_boolean_coercion(self):
        schema = one_field("boolean")
        for raw in (True, 1, "true", " YES ", "on"):
            with self.subTest(raw=raw):
                self.assertIs(validate_submission(schema, {"value": raw})["value"], True)
        for raw in (False, 0, "false", " NO ", "off"):
            with self.subTest(raw=raw):
                self.assertIs(validate_submission(schema, {"value": raw})["value"], False)
        for bad in (2, "maybe", []):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_boolean")

    def test_select_coercion(self):
        schema = one_field("select", options=("a", "b"))
        self.assertEqual(validate_submission(schema, {"value": "b"})["value"], "b")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": "c"})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_option")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": 1})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")

    def test_multiselect_coercion(self):
        schema = one_field("multiselect", options=("a", "b", "c"))
        self.assertEqual(validate_submission(schema, {"value": ["b", "a"]})["value"], ["b", "a"])
        self.assertEqual(validate_submission(schema, {"value": ("a",)})["value"], ["a"])
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": ["a", "a"]})
        self.assertEqual(ctx.exception.errors[0].code, "duplicate_option")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": ["z"]})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_option")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": "a"})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")

    def test_date_coercion(self):
        schema = one_field("date")
        self.assertEqual(validate_submission(schema, {"value": date(2024, 1, 2)})["value"], date(2024, 1, 2))
        self.assertEqual(validate_submission(schema, {"value": "2024-02-29"})["value"], date(2024, 2, 29))
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": datetime(2024, 1, 2)})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")
        for bad in ("2024-1-2", "2024-02-30", "not-a-date"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_date")

    def test_datetime_coercion(self):
        schema = one_field("datetime")
        self.assertEqual(
            validate_submission(schema, {"value": "2024-01-02T03:04:05Z"})["value"],
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(
            validate_submission(schema, {"value": "2024-01-02T03:04:05+02:00"})["value"],
            datetime(2024, 1, 2, 1, 4, 5, tzinfo=timezone.utc),
        )
        naive = validate_submission(schema, {"value": "2024-01-02T03:04:05"})["value"]
        self.assertEqual(naive.tzinfo, timezone.utc)
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": date(2024, 1, 2)})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": "bad-time"})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_datetime")

    def test_email_coercion(self):
        schema = one_field("email")
        self.assertEqual(validate_submission(schema, {"value": " user@example.com "})["value"], "user@example.com")
        for bad in ("bad", "a@b", "a b@example.com"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_email")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": 1})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")

    def test_url_coercion(self):
        schema = one_field("url")
        self.assertEqual(
            validate_submission(schema, {"value": " https://example.com/a?b=1 "})["value"],
            "https://example.com/a?b=1",
        )
        for bad in ("ftp://example.com", "http://", "http://exa mple.com", "example.com"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_url")
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"value": 1})
        self.assertEqual(ctx.exception.errors[0].code, "invalid_type")

    def test_file_ref_coercion(self):
        schema = one_field("file_ref")
        value = {"id": " f1 ", "name": "a.txt", "size": 10, "content_type": "text/plain"}
        self.assertEqual(
            validate_submission(schema, {"value": value})["value"],
            {"id": "f1", "name": "a.txt", "size": 10, "content_type": "text/plain"},
        )
        for bad in (
            {"name": "a.txt"},
            {"id": ""},
            {"id": "f1", "extra": 1},
            {"id": "f1", "size": -1},
            {"id": "f1", "size": True},
            {"id": "f1", "name": 5},
            "not-a-mapping",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_file_ref")

    def test_rating_coercion_and_bounds(self):
        schema = one_field("rating")
        for raw, expected in ((0, 0), (5, 5), ("3", 3)):
            with self.subTest(raw=raw):
                self.assertEqual(validate_submission(schema, {"value": raw})["value"], expected)
        for bad in (6, -1, "6"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "out_of_range")
        for bad in (True, 2.5, "two"):
            with self.subTest(bad=bad):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, {"value": bad})
                self.assertEqual(ctx.exception.errors[0].code, "invalid_type")
        custom = one_field("rating", validators={"min_value": 2, "max_value": 4})
        with self.assertRaises(SubmissionValidationError):
            validate_submission(custom, {"value": 1})

    def test_required_missing_blank_and_partial(self):
        schema = one_field("text", required=True)
        for values in ({}, {"value": None}, {"value": "   "}):
            with self.subTest(values=values):
                with self.assertRaises(SubmissionValidationError) as ctx:
                    validate_submission(schema, values)
                self.assertEqual(ctx.exception.errors[0].code, "required")
        self.assertEqual(collect_field_errors(schema, {}, partial=True), ())
        self.assertEqual(validate_submission(schema, {}, partial=True), {})

    def test_defaults_fill_missing_values(self):
        schema = schema_with(
            FormField(name="name", label="Name", default="Anonymous"),
            FormField(name="count", label="Count", type="integer", default=2),
        )
        cleaned = validate_submission(schema, {})
        self.assertEqual(cleaned["name"], "Anonymous")
        self.assertEqual(cleaned["count"], 2)
        self.assertEqual(validate_submission(schema, {"name": "Ada"})["name"], "Ada")

    def test_string_validator_error_codes(self):
        schema = schema_with(
            FormField(name="short", label="Short", validators={"min_length": 3}),
            FormField(name="long", label="Long", validators={"max_length": 3}),
            FormField(name="code", label="Code", validators={"pattern": "^[A-Z]+$"}),
        )
        errors = collect_field_errors(schema, {"short": "ab", "long": "abcd", "code": "abc"})
        self.assertEqual([(e.field, e.code) for e in errors], [
            ("short", "too_short"),
            ("long", "too_long"),
            ("code", "pattern_mismatch"),
        ])

    def test_numeric_validator_error_codes(self):
        schema = schema_with(
            FormField(name="low", label="Low", type="number", validators={"min_value": 1}),
            FormField(name="high", label="High", type="integer", validators={"max_value": 5}),
        )
        errors = collect_field_errors(schema, {"low": 0, "high": 6})
        self.assertEqual([(e.field, e.code) for e in errors], [("low", "too_small"), ("high", "too_large")])

    def test_multiselect_validator_error_codes(self):
        schema = one_field("multiselect", options=("a", "b", "c"), validators={"min_items": 1, "max_items": 2})
        errors = collect_field_errors(schema, {"value": []})
        self.assertEqual(errors[0].code, "too_few")
        errors = collect_field_errors(schema, {"value": ["a", "b", "c"]})
        self.assertEqual(errors[0].code, "too_many")

    def test_multiple_errors_collected_with_codes(self):
        schema = schema_with(
            FormField(name="name", label="Name", required=True),
            FormField(name="email", label="Email", type="email"),
            FormField(name="age", label="Age", type="number"),
            FormField(name="count", label="Count", type="integer"),
        )
        values = {"email": "bad", "age": "x", "count": 1.5, "extra": 1}
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, values)
        pairs = {(error.field, error.code) for error in ctx.exception.errors}
        self.assertEqual(
            pairs,
            {
                ("name", "required"),
                ("email", "invalid_email"),
                ("age", "invalid_number"),
                ("count", "invalid_integer"),
                ("extra", "unknown_field"),
            },
        )
        self.assertEqual(len(ctx.exception.errors_for("email")), 1)
        self.assertEqual(ctx.exception.field_errors, ctx.exception.errors)

    def test_unknown_field_reject_policy(self):
        schema = one_field("text")
        errors = collect_field_errors(schema, {"value": "ok", "extra": "x"})
        self.assertEqual([(e.field, e.code) for e in errors], [("extra", "unknown_field")])
        with self.assertRaises(SubmissionValidationError):
            validate_submission(schema, {"value": "ok", "extra": "x"})

    def test_unknown_field_ignore_policy(self):
        schema = one_field("text", policy=UnknownFieldPolicy.IGNORE)
        self.assertEqual(validate_submission(schema, {"value": "ok", "extra": "x"}), {"value": "ok"})
        errors = collect_field_errors(schema, {"value": "ok", "extra": "x"})
        self.assertEqual(errors, ())

    def test_unknown_field_policy_override(self):
        rejecting = one_field("text")
        self.assertEqual(
            validate_submission(rejecting, {"value": "ok", "extra": 1}, unknown_field_policy="ignore"),
            {"value": "ok"},
        )
        ignoring = one_field("text", policy="ignore")
        errors = collect_field_errors(ignoring, {"value": "ok", "extra": 1}, unknown_field_policy="reject")
        self.assertEqual(errors[0].code, "unknown_field")

    def test_conditionally_hidden_field_not_required(self):
        schema = schema_with(
            FormField(name="kind", label="Kind", type="select", options=("primary", "other"), required=True),
            FormField(name="detail", label="Detail", required=True, visible_when=VisibilityRule.when_equals("kind", "other")),
        )
        self.assertEqual(validate_submission(schema, {"kind": "primary"}), {"kind": "primary"})
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"kind": "other"})
        self.assertEqual([(e.field, e.code) for e in ctx.exception.errors], [("detail", "required")])

    def test_invisible_field_coercion_error_suppressed(self):
        schema = schema_with(
            FormField(name="kind", label="Kind", type="select", options=("primary", "other")),
            FormField(name="detail", label="Detail", type="number", visible_when=VisibilityRule.when_equals("kind", "other")),
        )
        cleaned = validate_submission(schema, {"kind": "primary", "detail": "bad"})
        self.assertEqual(cleaned, {"kind": "primary"})

    def test_draft_partial_validation(self):
        schema = schema_with(
            FormField(name="name", label="Name", required=True),
            FormField(name="email", label="Email", type="email", required=True),
        )
        self.assertEqual(validate_submission(schema, {"name": "Ada"}, partial=True), {"name": "Ada"})
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"email": "bad"}, partial=True)
        self.assertEqual([(e.field, e.code) for e in ctx.exception.errors], [("email", "invalid_email")])
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, {"email": "bad"})
        self.assertEqual({e.field for e in ctx.exception.errors}, {"name", "email"})

    def test_computed_fields_in_cleaned_values(self):
        schema = schema_with(
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
            FormField(name="total", label="Total", type="number", computed="a + b"),
        )
        cleaned = validate_submission(schema, {"a": 2, "b": 3})
        self.assertEqual(cleaned["total"], 5.0)
        self.assertEqual(cleaned["a"], 2.0)

    def test_computed_dependency_order_in_validation(self):
        schema = schema_with(
            FormField(name="doubled", label="Doubled", type="number", computed="total * 2"),
            FormField(name="total", label="Total", type="number", computed="a + b"),
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
        )
        cleaned = validate_submission(schema, {"a": 2, "b": 3})
        self.assertEqual(cleaned["total"], 5.0)
        self.assertEqual(cleaned["doubled"], 10.0)

    def test_computed_string_expression(self):
        schema = schema_with(
            FormField(name="first", label="First", required=True),
            FormField(name="last", label="Last", required=True),
            FormField(name="full", label="Full", computed="first + ' ' + last"),
        )
        self.assertEqual(validate_submission(schema, {"first": "Ada", "last": "Lovelace"})["full"], "Ada Lovelace")

    def test_computed_visibility_and_errors(self):
        hidden = schema_with(
            FormField(name="kind", label="Kind", type="select", options=("primary", "other")),
            FormField(name="a", label="A", type="number"),
            FormField(name="bonus", label="Bonus", type="number", computed="a * 2", visible_when=VisibilityRule.when_equals("kind", "other")),
        )
        self.assertNotIn("bonus", validate_submission(hidden, {"kind": "primary", "a": 2}))
        self.assertEqual(validate_submission(hidden, {"kind": "other", "a": 2})["bonus"], 4.0)
        broken = schema_with(
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
            FormField(name="ratio", label="Ratio", type="number", computed="a / b"),
        )
        errors = collect_field_errors(broken, {"a": 1, "b": 0})
        self.assertEqual([(e.field, e.code) for e in errors], [("ratio", "computed_error")])
        missing = schema_with(
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
            FormField(name="total", label="Total", type="number", computed="a + b"),
        )
        self.assertEqual(validate_submission(missing, {"a": 1}), {"a": 1.0})

    def test_empty_values_are_omitted(self):
        schema = schema_with(
            FormField(name="x", label="X"),
            FormField(name="n", label="N", type="number"),
        )
        self.assertEqual(validate_submission(schema, {"x": "", "n": None}), {})
        self.assertEqual(validate_submission(schema, {"n": 0}), {"n": 0.0})

    def test_invalid_payload_and_type_checks(self):
        schema = one_field("text")
        errors = collect_field_errors(schema, ["not", "mapping"])
        self.assertEqual([(e.field, e.code) for e in errors], [("", "invalid_payload")])
        with self.assertRaises(SubmissionValidationError) as ctx:
            validate_submission(schema, ["not", "mapping"])
        self.assertEqual(ctx.exception.errors[0].code, "invalid_payload")
        with self.assertRaises(TypeError):
            validate_submission(object(), {})
        with self.assertRaises(TypeError):
            validate_submission(schema, {}, partial="yes")
        with self.assertRaises(TypeError):
            collect_field_errors(schema, {}, partial=1)

    def test_collect_errors_does_not_mutate_input(self):
        schema = schema_with(
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
        )
        values = {"a": "2", "b": "bad"}
        before = dict(values)
        collect_field_errors(schema, values)
        self.assertEqual(values, before)

    def test_field_error_to_dict(self):
        error = FieldError("email", "invalid_email", "bad email")
        self.assertEqual(error.to_dict(), {"field": "email", "code": "invalid_email", "message": "bad email"})


if __name__ == "__main__":
    unittest.main()

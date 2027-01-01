import unittest
from datetime import date, datetime, timezone

from flowforge.forms import (
    ComputedFieldError,
    FieldType,
    FormField,
    FormSchema,
    FormSchemaError,
    InvalidFieldError,
    UnknownFieldPolicy,
    VisibilityRule,
)


class FormSchemaTests(unittest.TestCase):
    def test_field_type_enum_coercion(self):
        field = FormField(name="email", label="Email", type=" EMAIL ")
        self.assertIs(field.type, FieldType.EMAIL)
        self.assertIs(field.field_type, FieldType.EMAIL)

    def test_invalid_field_name_variants(self):
        for name in ("", "Upper", "1bad", "has space", "a" * 65, 123):
            with self.subTest(name=name):
                with self.assertRaises(InvalidFieldError) as ctx:
                    FormField(name=name, label="X")
                self.assertEqual(ctx.exception.reason, "invalid_name")

    def test_field_label_required_and_stripped(self):
        self.assertEqual(FormField(name="x", label="  Name  ").label, "Name")
        for label in ("", "   ", "x" * 201, 5):
            with self.subTest(label=label):
                with self.assertRaises(InvalidFieldError):
                    FormField(name="x", label=label)

    def test_field_required_must_be_bool(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", required="yes")

    def test_unsupported_field_type(self):
        with self.assertRaises(InvalidFieldError) as ctx:
            FormField(name="x", label="X", type="bogus")
        self.assertEqual(ctx.exception.reason, "unsupported_type")

    def test_select_requires_options(self):
        with self.assertRaises(InvalidFieldError) as ctx:
            FormField(name="choice", label="Choice", type="select")
        self.assertEqual(ctx.exception.reason, "options_required")

    def test_select_rejects_duplicate_or_invalid_options(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="choice", label="Choice", type="select", options=("a", "a"))
        with self.assertRaises(InvalidFieldError):
            FormField(name="choice", label="Choice", type="select", options=("a", " "))
        with self.assertRaises(InvalidFieldError):
            FormField(name="choice", label="Choice", type="select", options="ab")

    def test_options_not_allowed_for_non_select(self):
        with self.assertRaises(InvalidFieldError) as ctx:
            FormField(name="x", label="X", options=("a",))
        self.assertEqual(ctx.exception.reason, "options_not_allowed")

    def test_multiselect_default_is_normalized_tuple(self):
        field = FormField(
            name="tags",
            label="Tags",
            type="multiselect",
            options=("a", "b"),
            default=["a", "b"],
        )
        self.assertEqual(field.default, ("a", "b"))
        with self.assertRaises(InvalidFieldError):
            FormField(name="tags", label="Tags", type="multiselect", options=("a",), default=["a", "a"])

    def test_validators_reject_unknown_and_non_mapping(self):
        with self.assertRaises(InvalidFieldError) as ctx:
            FormField(name="x", label="X", validators={"nope": 1})
        self.assertEqual(ctx.exception.reason, "unknown_validator")
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators=[("min_length", 1)])

    def test_validator_bounds_and_types(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators={"min_length": 5, "max_length": 2})
        with self.assertRaises(InvalidFieldError):
            FormField(name="n", label="N", type="number", validators={"min_value": 5, "max_value": 2})
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators={"min_length": True})
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators={"pattern": "["})

    def test_validator_applicability(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="n", label="N", type="number", validators={"min_length": 1})
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", type="text", validators={"min_value": 1})
        with self.assertRaises(InvalidFieldError):
            FormField(name="s", label="S", type="select", options=("a",), validators={"min_items": 1})

    def test_default_text_and_number_validation(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", default=5)
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators={"min_length": 3}, default="ab")
        with self.assertRaises(InvalidFieldError):
            FormField(name="n", label="N", type="number", validators={"max_value": 2}, default=3)

    def test_default_integer_rejects_float(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="n", label="N", type="integer", default=1.0)
        self.assertEqual(FormField(name="n", label="N", type="integer", default=2).default, 2)

    def test_default_boolean_and_select_validation(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="b", label="B", type="boolean", default="yes")
        with self.assertRaises(InvalidFieldError):
            FormField(name="s", label="S", type="select", options=("a",), default="b")
        self.assertIs(FormField(name="b", label="B", type="boolean", default=True).default, True)

    def test_default_date_and_datetime_parsing(self):
        date_field = FormField(name="d", label="D", type="date", default="2024-01-02")
        self.assertEqual(date_field.default, date(2024, 1, 2))
        dt_field = FormField(name="t", label="T", type="datetime", default="2024-01-02T03:04:05Z")
        self.assertEqual(dt_field.default, datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        with self.assertRaises(InvalidFieldError):
            FormField(name="d", label="D", type="date", default=datetime(2024, 1, 2))

    def test_default_rating_bounds(self):
        self.assertEqual(FormField(name="r", label="R", type="rating", default=5).default, 5)
        with self.assertRaises(InvalidFieldError):
            FormField(name="r", label="R", type="rating", default=6)
        with self.assertRaises(InvalidFieldError):
            FormField(name="r", label="R", type="rating", validators={"min_value": 1, "max_value": 3}, default=0)

    def test_default_validators_applied(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", validators={"pattern": "^[a-z]+$"}, default="123")
        with self.assertRaises(InvalidFieldError):
            FormField(name="m", label="M", type="multiselect", options=("a", "b"), validators={"min_items": 2}, default=["a"])

    def test_visibility_rule_equals_and_membership(self):
        equals = VisibilityRule.when_equals("kind", "other")
        self.assertTrue(equals.matches({"kind": "other"}))
        self.assertFalse(equals.matches({"kind": "primary"}))
        member = VisibilityRule.when_in("tags", ["a", "b"])
        self.assertTrue(member.matches({"tags": ["b", "c"]}))
        self.assertTrue(member.matches({"tags": "a"}))
        self.assertFalse(member.matches({"tags": ["c"]}))

    def test_visibility_rule_validation(self):
        with self.assertRaises(FormSchemaError):
            VisibilityRule(field="x", equals="a", in_values=("b",))
        with self.assertRaises(FormSchemaError):
            VisibilityRule(field="x")
        with self.assertRaises(FormSchemaError):
            VisibilityRule(field="x", in_values="abc")
        with self.assertRaises(FormSchemaError):
            VisibilityRule(field="x", in_values=({"nested": 1},))

    def test_visibility_rule_serialization(self):
        rule = VisibilityRule.when_in("kind", ["a", "b"])
        self.assertEqual(rule.to_dict(), {"field": "kind", "in": ["a", "b"]})
        self.assertEqual(VisibilityRule.from_dict(rule.to_dict()), rule)
        with self.assertRaises(FormSchemaError):
            VisibilityRule.from_dict({"field": "kind", "extra": 1})
        with self.assertRaises(FormSchemaError):
            VisibilityRule.from_dict({"equals": "x"})

    def test_visibility_field_missing_and_self_dependency(self):
        with self.assertRaises(InvalidFieldError):
            FormField(name="x", label="X", visible_when=VisibilityRule.when_equals("x", "a"))
        with self.assertRaises(FormSchemaError):
            FormSchema(
                id="demo",
                title="Demo",
                fields=(FormField(name="x", label="X", visible_when=VisibilityRule.when_equals("missing", "a")),),
            )

    def test_computed_expression_validation(self):
        field = FormField(name="total", label="Total", type="number", computed="a + b")
        self.assertEqual(field.computed, "a + b")
        with self.assertRaises(InvalidFieldError):
            FormField(name="total", label="Total", type="number", computed="   ")
        with self.assertRaises(InvalidFieldError):
            FormField(name="total", label="Total", type="number", computed="a +")

    def test_computed_rejects_unsafe_syntax(self):
        for expression in ("__import__('os')", "a ** 2", "[a for a in b]", "a if b else c"):
            with self.subTest(expression=expression):
                with self.assertRaises(InvalidFieldError):
                    FormField(name="total", label="Total", type="number", computed=expression)
        with self.assertRaises(InvalidFieldError) as ctx:
            FormField(name="total", label="Total", type="number", computed="__import__('os')")
        self.assertEqual(ctx.exception.reason, "unsafe_expression")

    def test_schema_duplicate_names(self):
        fields = (FormField(name="a", label="A"), FormField(name="a", label="A2"))
        with self.assertRaises(FormSchemaError) as ctx:
            FormSchema(id="demo", title="Demo", fields=fields)
        self.assertEqual(ctx.exception.field, "a")

    def test_schema_empty_fields(self):
        with self.assertRaises(FormSchemaError):
            FormSchema(id="demo", title="Demo", fields=())

    def test_schema_id_title_version_validation(self):
        field = (FormField(name="a", label="A"),)
        for kwargs in (
            {"id": "Bad", "title": "Demo"},
            {"id": "demo", "title": "  "},
            {"id": "demo", "title": "Demo", "version": 0},
            {"id": "demo", "title": "Demo", "version": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(FormSchemaError):
                    FormSchema(fields=field, **kwargs)

    def test_schema_unknown_policy(self):
        schema = FormSchema(
            id="demo",
            title="Demo",
            fields=(FormField(name="a", label="A"),),
            unknown_field_policy="ignore",
        )
        self.assertIs(schema.unknown_field_policy, UnknownFieldPolicy.IGNORE)
        with self.assertRaises(FormSchemaError):
            FormSchema(id="demo", title="Demo", fields=schema.fields, unknown_field_policy="bogus")

    def test_schema_references_unknown_fields(self):
        with self.assertRaises(FormSchemaError):
            FormSchema(
                id="demo",
                title="Demo",
                fields=(FormField(name="a", label="A", computed="missing + 1"),),
            )
        with self.assertRaises(FormSchemaError):
            FormSchema(
                id="demo",
                title="Demo",
                fields=(FormField(name="a", label="A", computed="a + 1"),),
            )

    def test_schema_cycle_detection(self):
        fields = (
            FormField(name="a", label="A", type="number", computed="b + 1"),
            FormField(name="b", label="B", type="number", computed="a + 1"),
        )
        with self.assertRaises(FormSchemaError):
            FormSchema(id="demo", title="Demo", fields=fields)

    def test_schema_evaluate_computed_dependency_order(self):
        schema = FormSchema(
            id="demo",
            title="Demo",
            fields=(
                FormField(name="doubled", label="Doubled", type="number", computed="total * 2"),
                FormField(name="total", label="Total", type="number", computed="a + b"),
                FormField(name="a", label="A", type="number"),
                FormField(name="b", label="B", type="number"),
            ),
        )
        result = schema.evaluate_computed({"a": 2, "b": 3})
        self.assertEqual(result["total"], 5)
        self.assertEqual(result["doubled"], 10)

    def test_computed_evaluation_errors(self):
        schema = FormSchema(
            id="demo",
            title="Demo",
            fields=(
                FormField(name="a", label="A", type="number"),
                FormField(name="b", label="B", type="number"),
                FormField(name="ratio", label="Ratio", type="number", computed="a / b"),
            ),
        )
        with self.assertRaises(ComputedFieldError):
            schema.evaluate_computed({"a": 1, "b": 0})
        with self.assertRaises(ComputedFieldError):
            schema.evaluate_computed({"a": 1})

    def test_schema_visibility_helpers(self):
        schema = FormSchema(
            id="demo",
            title="Demo",
            fields=(
                FormField(name="kind", label="Kind", type="select", options=("primary", "other")),
                FormField(name="detail", label="Detail", visible_when=VisibilityRule.when_equals("kind", "other")),
            ),
        )
        self.assertEqual(schema.field_names, ("kind", "detail"))
        self.assertEqual(schema.get_field("kind").name, "kind")
        self.assertEqual(schema.visibility({"kind": "primary"}), {"kind": True, "detail": False})
        self.assertEqual(schema.visible_fields({"kind": "other"}), schema.fields)
        self.assertTrue(schema.is_visible("detail", {"kind": "other"}))
        with self.assertRaises(FormSchemaError):
            schema.get_field("nope")

    def test_schema_and_field_roundtrip(self):
        schema = FormSchema(
            id="demo.form",
            title="Demo Form",
            version=2,
            unknown_field_policy="ignore",
            fields=(
                FormField(name="kind", label="Kind", type="select", options=("a", "b"), required=True),
                FormField(
                    name="detail",
                    label="Detail",
                    type="text",
                    placeholder="Type",
                    help_text="Help",
                    validators={"min_length": 2},
                    visible_when=VisibilityRule.when_equals("kind", "b"),
                ),
                FormField(name="when", label="When", type="datetime", default="2024-01-02T00:00:00Z"),
                FormField(name="total", label="Total", type="number", computed="1 + 2"),
            ),
        )
        payload = schema.to_dict()
        self.assertEqual(payload["unknown_field_policy"], "ignore")
        self.assertEqual(payload["fields"][2]["default"], "2024-01-02T00:00:00+00:00")
        self.assertEqual(FormSchema.from_dict(payload), schema)
        self.assertEqual(FormField.from_dict(schema.fields[0].to_dict()), schema.fields[0])


if __name__ == "__main__":
    unittest.main()

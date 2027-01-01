import json
import unittest
from datetime import date, datetime, timezone

from flowforge.forms import (
    FieldError,
    FormField,
    FormSchema,
    UnknownFieldPolicy,
    VisibilityRule,
    render_form_html,
    render_submission_summary,
    to_json_schema,
    to_json_schema_text,
)


def make_schema(*fields, policy=UnknownFieldPolicy.REJECT):
    return FormSchema(id="demo", title="Demo Form", fields=tuple(fields), unknown_field_policy=policy)


class FormRenderTests(unittest.TestCase):
    def test_basic_form_structure(self):
        schema = make_schema(FormField(name="name", label="Name"))
        html = render_form_html(schema)
        self.assertIn('<form class="ff-form" id="ff-demo" method="post" action="#" novalidate>', html)
        self.assertIn("<h2>Demo Form</h2>", html)
        self.assertIn('<button type="submit">Submit</button>', html)
        self.assertIn('<div class="ff-field" data-field="name">', html)
        self.assertIn('id="ff-demo-name"', html)
        self.assertIn('name="name"', html)

    def test_css_toggle_and_csrf(self):
        schema = make_schema(FormField(name="name", label="Name"))
        self.assertIn("<style>", render_form_html(schema))
        self.assertNotIn("<style>", render_form_html(schema, include_css=False))
        html = render_form_html(schema, csrf_token='<"token">')
        self.assertIn('name="csrf_token" value="&lt;&quot;token&quot;&gt;"', html)

    def test_method_and_action_escaping(self):
        schema = make_schema(FormField(name="name", label="Name"))
        html = render_form_html(schema, action='https://x.test/?a=1&b="2"', method="GET")
        self.assertIn('method="get"', html)
        self.assertIn('action="https://x.test/?a=1&amp;b=&quot;2&quot;"', html)

    def test_escapes_title_labels_help_placeholder(self):
        schema = FormSchema(
            id="demo",
            title="<Title>",
            fields=(
                FormField(
                    name="name",
                    label="<Name>",
                    help_text="<Help>",
                    placeholder='"><script>',
                ),
            ),
        )
        html = render_form_html(schema)
        self.assertIn("<h2>&lt;Title&gt;</h2>", html)
        self.assertIn("&lt;Name&gt;", html)
        self.assertIn("&lt;Help&gt;", html)
        self.assertIn('placeholder="&quot;&gt;&lt;script&gt;"', html)
        self.assertNotIn("<Title>", html)
        self.assertNotIn("<script>", html)

    def test_escapes_textarea_and_input_values(self):
        schema = make_schema(
            FormField(name="body", label="Body", type="textarea"),
            FormField(name="name", label="Name"),
        )
        html = render_form_html(schema, {"body": "</textarea><script>", "name": '"quoted" & <tag>'})
        self.assertIn("&lt;/textarea&gt;&lt;script&gt;</textarea>", html)
        self.assertIn('value="&quot;quoted&quot; &amp; &lt;tag&gt;"', html)
        self.assertNotIn("<script>", html)

    def test_hidden_field_rendered_without_wrapper(self):
        schema = make_schema(FormField(name="secret", label="Secret", type="hidden"))
        html = render_form_html(schema, {"secret": "abc"})
        self.assertIn('<input type="hidden" id="ff-demo-secret" name="secret" hidden value="abc">', html)
        self.assertNotIn('data-field="secret"', html)

    def test_select_placeholder_rules(self):
        optional = make_schema(FormField(name="choice", label="Choice", type="select", options=("a", "b")))
        required = make_schema(FormField(name="choice", label="Choice", type="select", options=("a", "b"), required=True))
        self.assertIn('<option value="">-- Select --</option>', render_form_html(optional))
        self.assertNotIn('<option value="">-- Select --</option>', render_form_html(required))
        self.assertIn(' required', render_form_html(required))

    def test_select_selected_state_and_escaping(self):
        schema = make_schema(FormField(name="choice", label="Choice", type="select", options=("a", "<b>")))
        html = render_form_html(schema, {"choice": "<b>"})
        self.assertNotIn('<option value="">-- Select --</option>', html)
        self.assertIn('<option value="&lt;b&gt;" selected>&lt;b&gt;</option>', html)
        self.assertIn('<option value="a">a</option>', html)

    def test_multiselect_checked_states(self):
        schema = make_schema(FormField(name="tags", label="Tags", type="multiselect", options=("a", "b", "c")))
        html = render_form_html(schema, {"tags": ["b", "c"]})
        self.assertIn('value="a"> a</label>', html)
        self.assertIn('value="b" checked> b</label>', html)
        self.assertIn('value="c" checked> c</label>', html)
        self.assertIn('<span class="ff-label">Tags ', html)
        self.assertNotIn('<label class="ff-label" for="ff-demo-tags">', html)

    def test_boolean_checked_state(self):
        schema = make_schema(FormField(name="agree", label="Agree", type="boolean"))
        self.assertIn('<input type="checkbox" id="ff-demo-agree" name="agree" value="true" checked>', render_form_html(schema, {"agree": True}))
        self.assertIn('<input type="checkbox" id="ff-demo-agree" name="agree" value="true">', render_form_html(schema, {"agree": False}))

    def test_input_types_and_steps(self):
        schema = make_schema(
            FormField(name="text", label="Text"),
            FormField(name="int", label="Int", type="integer"),
            FormField(name="num", label="Num", type="number"),
            FormField(name="rating", label="Rating", type="rating"),
            FormField(name="file", label="File", type="file_ref"),
            FormField(name="day", label="Day", type="date"),
            FormField(name="when", label="When", type="datetime"),
            FormField(name="email", label="Email", type="email"),
            FormField(name="url", label="URL", type="url"),
        )
        html = render_form_html(schema)
        self.assertIn('<input type="number" id="ff-demo-int" name="int" step="1">', html)
        self.assertIn('<input type="number" id="ff-demo-num" name="num" step="any">', html)
        self.assertIn('id="ff-demo-rating" name="rating" min="0" max="5" step="1"', html)
        self.assertIn('data-field-type="file_ref"', html)
        self.assertIn('type="date"', html)
        self.assertIn('type="datetime-local"', html)
        self.assertIn('type="email"', html)
        self.assertIn('type="url"', html)

    def test_date_and_datetime_values(self):
        schema = make_schema(
            FormField(name="day", label="Day", type="date"),
            FormField(name="when", label="When", type="datetime"),
        )
        html = render_form_html(
            schema,
            {"day": date(2024, 1, 2), "when": datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)},
        )
        self.assertIn('value="2024-01-02"', html)
        self.assertIn('value="2024-01-02T03:04:05+00:00"', html)

    def test_defaults_are_prefilled(self):
        schema = make_schema(
            FormField(name="name", label="Name", default="Ada"),
            FormField(name="count", label="Count", type="integer", default=3),
        )
        html = render_form_html(schema)
        self.assertIn('value="Ada"', html)
        self.assertIn('value="3"', html)

    def test_computed_value_is_rendered(self):
        schema = make_schema(
            FormField(name="a", label="A", type="number"),
            FormField(name="b", label="B", type="number"),
            FormField(name="total", label="Total", type="number", computed="a + b"),
        )
        html = render_form_html(schema, {"a": 2, "b": 3})
        self.assertIn('id="ff-demo-total" name="total" step="any" value="5"', html)

    def test_aria_describedby_with_help_only(self):
        schema = make_schema(FormField(name="name", label="Name", help_text="Enter your name"))
        html = render_form_html(schema)
        self.assertIn('aria-describedby="ff-demo-name-help"', html)
        self.assertIn('<div class="ff-help" id="ff-demo-name-help">Enter your name</div>', html)
        self.assertNotIn('aria-invalid="true"', html)

    def test_aria_errors_and_alert(self):
        schema = make_schema(FormField(name="email", label="Email", help_text="Work email"))
        html = render_form_html(schema, errors=(FieldError("email", "invalid_email", "bad <email>"),))
        self.assertIn('aria-describedby="ff-demo-email-help ff-demo-email-error"', html)
        self.assertIn('aria-invalid="true"', html)
        self.assertIn('id="ff-demo-email-error" role="alert"', html)
        self.assertIn("<li>bad &lt;email&gt;</li>", html)

    def test_error_mapping_input_variants(self):
        schema = make_schema(FormField(name="name", label="Name"))
        html = render_form_html(schema, errors={"name": "one"})
        self.assertIn("<li>one</li>", html)
        html = render_form_html(schema, errors={"name": ["one", "two"]})
        self.assertIn("<li>one</li><li>two</li>", html)

    def test_required_marker_and_attribute(self):
        schema = make_schema(FormField(name="name", label="Name", required=True))
        html = render_form_html(schema)
        self.assertIn('<span class="ff-required" aria-hidden="true">*</span>', html)
        self.assertIn('id="ff-demo-name" name="name" required', html)

    def test_invisible_conditional_field_is_not_rendered(self):
        schema = make_schema(
            FormField(name="kind", label="Kind", type="select", options=("primary", "other")),
            FormField(name="detail", label="Detail", visible_when=VisibilityRule.when_equals("kind", "other")),
        )
        primary = render_form_html(schema, {"kind": "primary"})
        self.assertNotIn('data-field="detail"', primary)
        other = render_form_html(schema, {"kind": "other"})
        self.assertIn('data-field="detail"', other)

    def test_submission_summary_escapes_and_formats(self):
        schema = FormSchema(
            id="demo",
            title="<Form>",
            fields=(
                FormField(name="name", label="<Name>"),
                FormField(name="ok", label="OK", type="boolean"),
                FormField(name="tags", label="Tags", type="multiselect", options=("a", "b")),
                FormField(name="file", label="File", type="file_ref"),
            ),
        )
        html = render_submission_summary(
            schema,
            {"name": "<script>", "ok": True, "tags": ["a", "b"], "file": {"id": "f1", "size": 2}},
        )
        self.assertIn('<table class="ff-table" data-form="demo">', html)
        self.assertIn("<caption>&lt;Form&gt; submission</caption>", html)
        self.assertIn("<td>&lt;script&gt;</td>", html)
        self.assertIn("<td>true</td>", html)
        self.assertIn("<td>a, b</td>", html)
        self.assertIn("<td>id: f1, size: 2</td>", html)
        self.assertNotIn("<script>", html)

    def test_json_schema_top_level(self):
        schema = make_schema(
            FormField(name="name", label="Name", required=True),
            FormField(name="note", label="Note", default="none"),
            FormField(name="total", label="Total", type="number", computed="1 + 1"),
        )
        payload = to_json_schema(schema)
        self.assertEqual(payload["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(payload["$id"], "urn:flowforge:form:demo:v1")
        self.assertEqual(payload["title"], "Demo Form")
        self.assertEqual(payload["type"], "object")
        self.assertEqual(payload["required"], ["name"])
        self.assertIs(payload["additionalProperties"], False)
        self.assertEqual(payload["x-form-id"], "demo")
        self.assertEqual(payload["x-form-version"], 1)
        self.assertTrue(payload["properties"]["total"]["readOnly"])
        self.assertEqual(payload["properties"]["note"]["default"], "none")

    def test_json_schema_field_types(self):
        schema = make_schema(
            FormField(name="email", label="Email", type="email"),
            FormField(name="url", label="URL", type="url"),
            FormField(name="day", label="Day", type="date"),
            FormField(name="when", label="When", type="datetime"),
            FormField(name="choice", label="Choice", type="select", options=("a", "b")),
            FormField(name="tags", label="Tags", type="multiselect", options=("a", "b")),
            FormField(name="flag", label="Flag", type="boolean"),
            FormField(name="count", label="Count", type="integer"),
            FormField(name="score", label="Score", type="number"),
            FormField(name="file", label="File", type="file_ref"),
            FormField(name="secret", label="Secret", type="hidden"),
        )
        props = to_json_schema(schema)["properties"]
        self.assertEqual(props["email"], {"type": "string", "format": "email", "title": "Email"})
        self.assertEqual(props["url"]["format"], "uri")
        self.assertEqual(props["day"]["format"], "date")
        self.assertEqual(props["when"]["format"], "date-time")
        self.assertEqual(props["choice"]["enum"], ["a", "b"])
        self.assertEqual(props["tags"]["items"], {"type": "string", "enum": ["a", "b"]})
        self.assertIs(props["tags"]["uniqueItems"], True)
        self.assertEqual(props["flag"]["type"], "boolean")
        self.assertEqual(props["count"]["type"], "integer")
        self.assertEqual(props["score"]["type"], "number")
        self.assertEqual(props["file"]["type"], "object")
        self.assertEqual(props["file"]["required"], ["id"])
        self.assertEqual(props["secret"]["type"], "string")

    def test_json_schema_rating_is_integer(self):
        schema = make_schema(FormField(name="rating", label="Rating", type="rating"))
        prop = to_json_schema(schema)["properties"]["rating"]
        self.assertEqual(prop["type"], "integer")
        self.assertEqual(prop["minimum"], 0)
        self.assertEqual(prop["maximum"], 5)

    def test_json_schema_validators_and_defaults(self):
        schema = make_schema(
            FormField(
                name="code",
                label="Code",
                validators={"min_length": 2, "max_length": 8, "pattern": "^[A-Z]+$"},
                help_text="Uppercase code",
            ),
            FormField(name="count", label="Count", type="integer", validators={"min_value": 1, "max_value": 9}, default=2),
            FormField(name="tags", label="Tags", type="multiselect", options=("a", "b"), validators={"min_items": 1, "max_items": 2}, default=("a",)),
            FormField(name="when", label="When", type="datetime", default="2024-01-02T03:04:05Z"),
        )
        props = to_json_schema(schema)["properties"]
        self.assertEqual(props["code"]["minLength"], 2)
        self.assertEqual(props["code"]["maxLength"], 8)
        self.assertEqual(props["code"]["pattern"], "^[A-Z]+$")
        self.assertEqual(props["code"]["description"], "Uppercase code")
        self.assertEqual(props["count"]["minimum"], 1)
        self.assertEqual(props["count"]["maximum"], 9)
        self.assertEqual(props["count"]["default"], 2)
        self.assertEqual(props["tags"]["minItems"], 1)
        self.assertEqual(props["tags"]["maxItems"], 2)
        self.assertEqual(props["tags"]["default"], ["a"])
        self.assertEqual(props["when"]["default"], "2024-01-02T03:04:05+00:00")

    def test_json_schema_visibility_and_policy(self):
        schema = make_schema(
            FormField(name="kind", label="Kind", type="select", options=("a", "b")),
            FormField(name="detail", label="Detail", visible_when=VisibilityRule.when_in("kind", ["b"])),
            policy=UnknownFieldPolicy.IGNORE,
        )
        payload = to_json_schema(schema)
        self.assertEqual(payload["properties"]["detail"]["x-visible-when"], {"field": "kind", "in": ["b"]})
        self.assertIs(payload["additionalProperties"], True)

    def test_json_schema_text_roundtrip_and_determinism(self):
        schema = make_schema(
            FormField(name="name", label="Name", required=True),
            FormField(name="day", label="Day", type="date", default=date(2024, 1, 2)),
        )
        text = to_json_schema_text(schema)
        self.assertEqual(json.loads(text), to_json_schema(schema))
        self.assertEqual(text, to_json_schema_text(schema))
        self.assertIn('\n  "$id":', text)
        compact = to_json_schema_text(schema, indent=None)
        self.assertNotIn("\n", compact)

    def test_render_type_errors(self):
        schema = make_schema(FormField(name="name", label="Name"))
        with self.assertRaises(TypeError):
            render_form_html(object())
        with self.assertRaises(TypeError):
            render_submission_summary(object(), {})
        with self.assertRaises(TypeError):
            render_submission_summary(schema, [])
        with self.assertRaises(TypeError):
            to_json_schema(object())


if __name__ == "__main__":
    unittest.main()

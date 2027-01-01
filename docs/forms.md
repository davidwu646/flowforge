# Forms

FlowForge forms are immutable, versioned schemas with validation, accessible HTML rendering,
JSON Schema export, human-task lifecycle management, delegation audit history, and SLA tracking.
All public APIs are exported from `flowforge.forms`.

## Schema

```python
from flowforge.forms import (
    FieldType,
    FormField,
    FormSchema,
    VisibilityRule,
)

schema = FormSchema(
    id="expense-request",
    title="Expense Request",
    version=1,
    fields=(
        FormField(
            name="kind",
            label="Expense kind",
            type=FieldType.SELECT,
            options=("travel", "equipment"),
            required=True,
        ),
        FormField(
            name="amount",
            label="Amount",
            type=FieldType.NUMBER,
            required=True,
            validators={"min_value": 0.01},
        ),
        FormField(
            name="flight_route",
            label="Flight route",
            visible_when=VisibilityRule.when_equals("kind", "travel"),
            required=True,
        ),
        FormField(
            name="double_amount",
            label="Double amount",
            type=FieldType.NUMBER,
            computed="amount * 2",
        ),
    ),
    unknown_field_policy="reject",
)
```

Field names are lowercase slugs (`a-z`, digits, `_`, `-`). Schemas reject duplicate names,
unknown visibility/computed references, dependency cycles, invalid defaults, and unsafe computed
expressions. Computed expressions support field references, numeric literals, string literals,
`+`, `-`, `*`, `/`, `//`, `%`, and unary signs. A field is not required while its
`visible_when` rule is false.

`FormService.register_schema` stores multiple versions per schema id. `get_schema(id)` returns the
latest version; pass `version=` to pin an older definition. Tasks always stay pinned to the schema
version they were created with.

## Validation

`validate_submission(schema, values, partial=False, unknown_field_policy=None)` returns cleaned
values and raises `SubmissionValidationError` with all field errors attached (`error.errors`).
`collect_field_errors(...)` returns the same `FieldError` tuple without raising.

```python
from flowforge.forms import SubmissionValidationError, validate_submission

try:
    cleaned = validate_submission(schema, {"kind": "travel", "amount": "12.50"})
except SubmissionValidationError as exc:
    for error in exc.errors:
        print(error.field, error.code, error.message)
```

Coercion covers every field type: text/textarea/hidden strings, numbers, integers, booleans,
selects, multiselects, ISO dates/datetimes, emails, HTTP(S) URLs, file references, and integer
ratings. Empty values (`None` or blank strings) are omitted. With `unknown_field_policy="reject"`
unknown keys produce `unknown_field`; `"ignore"` drops them. `partial=True` skips required checks
for drafts while still validating supplied values. Computed fields are evaluated in dependency
order and added to cleaned output.

## Rendering and JSON Schema

```python
from flowforge.forms import render_form_html, render_submission_summary, to_json_schema

html = render_form_html(schema, values={"kind": "travel"}, errors=exc.errors)
summary = render_submission_summary(schema, cleaned)
json_schema = to_json_schema(schema)
```

`render_form_html` produces a complete form with inline CSS hooks, escaped labels/values/errors,
`required`, `aria-invalid`, `aria-describedby`, `role="alert"`, selected/checked states, CSRF
support, computed values, and server-side conditional visibility. `render_submission_summary`
renders an escaped read-only table. `to_json_schema` exports JSON Schema draft 2020-12 with
formats, enums, bounds, defaults, `readOnly` computed fields, `x-visible-when`, and
`additionalProperties` reflecting the unknown-field policy.

## Task Lifecycle

Tasks are created with `FormService.create_task(schema_id, assignee, ...)` in `pending` state and
move through immutable transitions that append `TaskHistoryEntry` audit records:

- `pending` / `in_progress`: `save_draft`, `submit`, `delegate`, `cancel`, `expire`; group tasks
  can be claimed with `claim`.
- `submitted`: `approve`, `reject`, `cancel`, `expire`. Submitted values are immutable; draft or
  submit attempts raise `SubmissionImmutableError`.
- `approved`, `rejected`, `expired`, `cancelled`: terminal; further transitions raise
  `SubmissionStateError`.

User-assigned tasks only accept draft/submit operations from the assignee. Group tasks accept a
claim by any valid actor, converting the assignment to that user. Delegation records the previous
assignee and optional note in the history.

## SLA and Service Operations

A task's SLA health is derived from `created_at`, `due_at`, and `at_risk_ratio`:

- `on_track`: before the at-risk threshold (or no due date / terminal task).
- `at_risk`: elapsed time reaches `at_risk_ratio` of the due window.
- `overdue`: `now >= due_at`.

Escalation occurs at `due_at + escalation_threshold` (default 24 hours). `get_task` and
`list_tasks` refresh escalation state and append an `escalated` history entry once. `expire_due`
expires every non-terminal task whose due time has passed.

`FormService.list_tasks` filters by assignee, status(es), overdue health, and pinned schema
version. `stats` reports status counts, median completion time, overdue count, and escalated count.
`export_state` / `export_state_json` and `import_state` support round-trip persistence; malformed
state, duplicate ids, unknown schema references, invalid tasks, and incompatible formats raise
`FormStateError` atomically.

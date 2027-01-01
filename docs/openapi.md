# OpenAPI 3.1 Builder, Validation, and Docs Serving

`flowforge.openapi` builds deterministic OpenAPI 3.1 documents, validates a
practical JSON Schema subset against Python values, checks document structure,
and serves JSON plus self-contained HTML documentation from any WSGI server.
The package uses only the Python 3.12 standard library and frozen dataclasses.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | `OpenApiError` subclasses with JSON-pointer-like paths |
| `models.py` | `Info`, `Server`, `Parameter`, `RequestBody`, `Response`, `Operation`, `PathItem`, `SecurityScheme`, and `Tag` |
| `builder.py` | Fluent `OpenApiBuilder`, deterministic serialization, duplicate checks, and Problem error responses |
| `schema.py` | JSON Schema subset builders and instance validation |
| `validate_doc.py` | Structural checks returning `ValidationIssue` records |
| `wsgi.py` | WSGI app serving `/openapi.json`, `/docs`, and `/health` |
| `__init__.py` | Public exports and `__all__` |

## Building a Document

`OpenApiBuilder` enforces unique `operationId` values and unique path plus HTTP
method pairs. Path placeholders and declared path parameters are checked in
both directions: every `{name}` in the template must have a matching `in:
"path"` parameter, and every declared path parameter must appear in the
template.

```python
from flowforge.openapi import (
    OpenApiBuilder,
    Parameter,
    RequestBody,
    Response,
    SecurityScheme,
    boolean,
    integer,
    object_schema,
    ref,
    string,
    uuid,
)

builder = (
    OpenApiBuilder("Task API", "1.0.0", description="Manage workflow tasks.")
    .add_server("https://api.example.com", description="Production")
    .add_tag("tasks", "Task operations")
    .add_security_scheme("bearerAuth", SecurityScheme.bearer(bearer_format="JWT"))
    .add_schema(
        "Task",
        object_schema(
            {
                "id": uuid(),
                "title": string(min_length=1, max_length=120),
                "priority": integer(1, 5),
                "completed": boolean(),
            },
            required=("id", "title"),
            additional_properties=False,
        ),
    )
)

error_responses = builder.default_error_responses()
task_content = {"application/json": {"schema": ref("Task")}}

builder.add_operation(
    method="post",
    path="/tasks",
    operation_id="createTask",
    summary="Create a task",
    tags=("tasks",),
    request_body=RequestBody(content=task_content, required=True),
    responses={
        "201": Response("201", "Task created", content=task_content),
        **error_responses,
    },
    security=({"bearerAuth": ()},),
)

builder.add_operation(
    method="get",
    path="/tasks/{task_id}",
    operation_id="getTask",
    summary="Fetch a task",
    tags=("tasks",),
    parameters=(
        Parameter("task_id", "path", schema=uuid(), description="Task ID"),
    ),
    responses={
        "200": Response("200", "Task found", content=task_content),
        **builder.default_error_responses((404, 500)),
    },
)

document = builder.build()
assert document["openapi"] == "3.1.0"
json_text = builder.dumps(indent=2)
```

`default_error_responses()` creates RFC 9457 Problem responses for `400`,
`401`, `403`, `404`, and `500` and registers the `Problem` schema component.
Pass explicit statuses such as `(404, 500)` to select a subset. `build()` sorts
paths, methods, component schemas, and security schemes for deterministic
output; `dumps()` additionally serializes object keys in sorted order.

Useful model constructors include:

- `Parameter(name, location, required=None, schema=None, description=None, example=None)`
  where `location` is `path`, `query`, `header`, or `cookie`; path parameters
  always default to `required=True`.
- `RequestBody(content=..., description=None, required=False)` with media type
  entries such as `{"application/json": {"schema": ...}}`.
- `Response(status, description, content=None, headers=None)` for status codes
  from `100` to `599` or `"default"`.
- `SecurityScheme.api_key(...)`, `.bearer(...)`, `.basic()`, and `.oauth2(...)`
  for simplified API key, HTTP bearer/basic, and OAuth2 flow definitions.
- `Operation(method, path, ...)`, `PathItem`, `Server`, `Tag`, and `Info` for
  direct object-based construction.

## JSON Schema Subset

`flowforge.openapi.schema` provides builders for string, integer, number,
boolean, array, object, enum, nullable, `anyOf`, `oneOf`, `allOf`, and local
`$ref` schemas. Format helpers include `datetime_schema()` / `date_time()`,
`uuid_schema()` / `uuid()`, `email_schema()` / `email()`, and `uri_schema()` /
`uri()`.

OpenAPI 3.1 follows JSON Schema 2020-12 nullability, so `nullable(...)` uses
type arrays or `anyOf` rather than a `nullable` keyword.

`validate(instance, schema, components=...)` returns a list of
`SchemaViolation` objects with concrete instance paths:

```python
from flowforge.openapi import email, object_schema, ref, string, validate

components = {
    "User": object_schema(
        {
            "email": email(),
            "name": string(min_length=1),
        },
        required=("email",),
        additional_properties=False,
    )
}
schema = object_schema(
    {"user": ref("User")},
    required=("user",),
    additional_properties=False,
)

violations = validate(
    {"user": {"email": "not-an-email", "extra": True}},
    schema,
    components=components,
)
for violation in violations:
    print(violation.path, violation.code, violation.message)
```

Validation covers type checks (including rejecting booleans as integers or
numbers), `required`, `properties`, `additionalProperties: false`, array
`items`, min/max bounds, `minLength`/`maxLength`, `pattern`, `enum`, `date-time`,
`email`, `uuid`, and `uri` formats, nested local `$ref` resolution, and
`anyOf`/`oneOf`/`allOf` semantics.

## Validating a Document

`validate_openapi_document(document)` performs structural checks without
raising. It verifies required top-level fields, `info` fields, non-empty
`paths`, operation `responses`, valid response status keys, local `$ref`
targets, parameter uniqueness per operation, and security requirement names.
Each `ValidationIssue` carries `severity` (`error` or `warning`), `path`, and
`message`.

```python
from flowforge.openapi import has_errors, validate_openapi_document

issues = validate_openapi_document(document)
for issue in issues:
    print(f"{issue.severity}: {issue.path}: {issue.message}")

if has_errors(issues):
    raise RuntimeError("OpenAPI document has validation errors")
```

## Serving Documentation over WSGI

Create a standalone app from a document or builder:

```python
from flowforge.openapi import make_openapi_app

wsgi_app = make_openapi_app(builder)  # builder.build() or a mapping also works
```

Mount the documentation routes in front of an existing WSGI application:

```python
from flowforge.openapi import mount_openapi

wsgi_app = mount_openapi(existing_wsgi_app, builder)
```

`make_openapi_app`, `create_openapi_app`, and `make_openapi_wsgi_app` are
equivalent factory entry points. `mount_openapi(application, document)` accepts
the document as a mapping or `OpenApiBuilder`; owned routes are intercepted and
all other paths are delegated unchanged to the wrapped WSGI application.

### Routes and Behavior

| Route | Response |
| --- | --- |
| `GET /openapi.json` | Compact deterministic JSON document with `application/json; charset=utf-8` |
| `GET /docs` | Server-rendered, self-contained HTML documentation with `text/html; charset=utf-8` |
| `GET /health` | `{"status":"ok","service":"flowforge","version":...}` JSON |

- Only `GET` and `HEAD` are accepted on owned routes. Other methods return
  `405 Method Not Allowed` with `Allow: GET, HEAD` and a JSON error body.
- `HEAD` returns the same headers and `Content-Length` as `GET`, with an empty
  body.
- `/openapi.json` and `/docs` emit quoted SHA-256-based `ETag` headers and
  honor `If-None-Match` (exact, weak, comma-separated, and wildcard forms) with
  `304 Not Modified`. Both use `Cache-Control: public, max-age=300`.
- `/health` uses `Cache-Control: no-store` and has no `ETag`.
- `/docs` embeds its CSS in one nonce-authorized `<style>` block, loads no
  scripts or external assets, and escapes every document value before HTML
  rendering.
- Every response includes a strict `Content-Security-Policy` with
  `default-src 'none'`, `script-src 'none'`, and a per-instance style nonce,
  plus `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Cross-Origin-Opener-Policy`, `Cross-Origin-Resource-Policy`, and
  `Permissions-Policy` headers.
- Trailing slashes are normalized and owned paths are percent-decoded before
  matching. Unknown paths return JSON `404` in standalone mode and are delegated
  when mounted.

## Verification

Run the OpenAPI test modules with the source layout on `PYTHONPATH`:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_openapi_builder \
  tests.test_openapi_schema \
  tests.test_openapi_validate \
  tests.test_openapi_wsgi -q
```

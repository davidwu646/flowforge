# API Query Support

`flowforge.query` provides dependency-free filtering, sorting, offset pagination,
and authenticated keyset pagination for JSON-like record mappings. All inputs are
bounded and validated against an explicit field schema before use.

## Schema and allowlists

Define the fields that clients may reference. Both filter fields and sort fields
must appear in this mapping:

```python
from flowforge.query import QueryEngine

schema = {
    "id": "int",
    "status": {"type": "enum", "values": ["queued", "running", "failed"]},
    "amount": "float",
    "active": "bool",
    "name": "str",
    "tag": "str",
    "created": "date",
    "updated_at": "datetime",
    "deleted_at": "datetime",
    "customer.age": "int",
}
engine = QueryEngine(schema, secret="replace-with-at-least-16-random-bytes")
```

Supported types are `str`, `int`, `float`, `bool`, `date`, `datetime`, and
`enum`. A field definition may also set `allowed_operators` to narrow the
type's operator set, for example `{"type": "str", "allowed_operators": ["eq"]}`.
Unknown fields and unknown schema keys are rejected.

## Filter syntax

Filters are comma-separated `field:operator:value` clauses combined with logical
AND:

```text
status:eq:running,amount:gte:100,name:contains:foo,tag:in:a|b
created:between:2026-01-01,2026-02-01
```

Supported operators:

| Operator | Meaning | Typical types |
| --- | --- | --- |
| `eq`, `ne` | equality / inequality | all |
| `gt`, `gte`, `lt`, `lte` | ordered comparison | int, float, date, datetime |
| `in`, `nin` | membership in `|`-separated values | all except str |
| `contains`, `startswith`, `endswith` | substring checks | str |
| `isnull`, `notnull` | null tests; optional `true`/`false` | all |
| `between` | inclusive range | int, float, date, datetime |

`isnull` and `notnull` default to `true` when the value is omitted:
`deleted_at:isnull` and `deleted_at:isnull:false` are both valid. String values
may contain `:`; only the first two colons delimit a clause. `between` bounds
are comma-separated and may also be split across adjacent clauses, as in the
date example above. Dotted field paths address nested mappings.

Values are coerced according to the schema before evaluation. Invalid
integers, non-finite floats, malformed dates/datetimes, unknown enum values,
and type-incompatible operators raise `FilterValidationError`; malformed clause
structure raises `FilterSyntaxError`. Missing fields never match ordinary
comparisons and are treated as null for `isnull`/`notnull`.

### SQL rendering

`FilterExpression.to_sql()` and `build_where()` return an AND-combined WHERE
fragment plus a tuple of parameters. Values are always parameters; identifiers
come only from the allowlisted schema and are double-quoted:

```python
where, params = engine.apply.__self__ and build_where(  # standalone helper
    "name:eq:'; DROP TABLE users; --",
    schema,
)
# where == '"name" = ?'
# params == ("'; DROP TABLE users; --",)
```

Use `quote=` for a different identifier quoter and `placeholder=` for a DB-API
placeholder such as `%s`. Placeholders are restricted to safe forms (`?`,
`%s`, `$1`, or `:name`). `LIKE` patterns escape `%`, `_`, and backslash and use
an explicit `ESCAPE` clause.

## Sorting

Sort specs are comma-separated fields with optional `+` (ascending, default) or
`-` (descending):

```text
-created_at,+name
```

Sorting is stable and multi-key. `id` is appended as an ascending final
tie-breaker, which also makes keyset pagination deterministic. Missing fields
and explicit nulls are treated as null. `SortOptions` controls:

- `nulls="first"` or `"last"` (default `"last"`), independent of direction.
- `case_insensitive=True` for Unicode `casefold` string comparisons.
- `natural=True` for embedded decimal numbers (`item2` before `item10`).
- `max_fields`, defaulting to 8.

Null placement is applied before direction, so nulls stay in the requested
position for both ascending and descending fields.

## Pagination

### Offset pagination

`offset_paginate(records, page=1, page_size=25)` validates positive integers and
caps the effective size at `max_page_size` (default and absolute maximum 100).
`Page` exposes `items`, `total`, `pages`, `has_next`, `has_previous`, `page`,
`page_size`, and `offset`. `total` is the count before slicing. An empty result
has zero pages and no previous/next page. `Page.to_dict()` includes the offset
fields and omits cursor fields unless `include_cursors=True`.

`QueryEngine` offset responses also include a signed `next_cursor` when more
filtered and sorted results remain and the schema allowlists `id`. This lets a
client start with page-number metadata and continue with keyset pagination.

### Signed cursor / keyset pagination

`keyset_paginate()` sorts records by `(sort fields, id)` and selects by the
signed sort-key boundary rather than numeric offsets. It supports forward and
backward navigation and remains correct when duplicate sort keys exist because
the unique `id` completes the key. Forward cursors select records strictly after
the boundary; backward cursors include the boundary and take the trailing page,
so round trips preserve boundary records even within duplicate-key groups.

`CursorCodec` encodes an opaque token with this shape:

```text
base64url(canonical JSON payload) + "." + base64url(HMAC-SHA256 signature)
```

The payload contains:

- the sort key values (excluding `id`, which is stored separately),
- the record `id`,
- the traversal direction (`forward` or `backward`),
- the filter fingerprint,
- the sort/options fingerprint,
- `iat` and `exp` Unix timestamps.

The HMAC key is the caller-supplied secret (at least 16 bytes). Tokens are
canonical, deterministic for the same payload and issue time, and versioned
(`v: 1`). Decoding verifies the signature with constant-time comparison before
trusting any payload field. Filters are fingerprinted with SHA-256 over
normalized clauses, and sort specs with SHA-256 over fields, directions, and
options. Tampered tokens raise `CursorTamperError`, expired tokens raise
`CursorExpiredError`, and a token presented with a different filter, sort, or
direction raises `CursorMismatchError`.

## End-to-end engine

`QueryEngine.apply()` applies **filter -> sort -> paginate** and returns a
`Page` whose `total` is counted after filtering but before pagination:

```python
page = engine.apply(
    records,
    filter_str="status:eq:running,amount:gte:100",
    sort_str="-amount,+name",
    page=1,
    page_size=25,
)

next_page = engine.apply(
    records,
    filter_str="status:eq:running,amount:gte:100",
    sort_str="-amount,+name",
    page_size=25,
    cursor=page.next_cursor,
)
```

With no `page`, `pagination`, or `cursor`, `QueryEngine.apply()` uses offset
pagination and returns page metadata plus a signed `next_cursor` when more
results remain. Pass `pagination="cursor"` (or supply a cursor) to use keyset
cursor mode, whose pages leave `page`, `pages`, and `offset` unset and return
`next_cursor` and `previous_cursor` boundaries. A non-empty cursor page always
produces `next_cursor`, including on the final page, so following it can detect
the end with an empty page whose `has_next` is false. `page` and `cursor` cannot
be combined, nor can `page` with cursor pagination or `cursor` with offset
pagination.

## Security limits and failure modes

Default limits are intentionally conservative:

- filter: 32 clauses, 8192 characters total, 1024 characters per value, 100
  values in `in`/`nin`, and 8 dotted path segments;
- sort: 8 fields;
- pagination: 100 items per page, 7 days maximum cursor lifetime, 4096-byte
  cursor tokens, 16 sort key values, and 1024-character string sort values;
- secrets: 16 to 4096 bytes, minimum 16 bytes.

All limits raise structured `QueryError` subclasses: `FilterValidationError`,
`FilterSyntaxError`, `SortValidationError`, `SortSyntaxError`,
`PaginationValidationError`, `CursorValidationError`, `CursorTamperError`,
`CursorExpiredError`, or `CursorMismatchError`. Cursor errors do not reveal
secret material or trusted payload contents.

For SQL-backed APIs, never interpolate filter strings into SQL. Use
`build_where()` and bind the returned parameters with the database driver.
Keep secrets server-side, rotate them by invalidating old cursors, and use
short TTLs for user-facing cursors.

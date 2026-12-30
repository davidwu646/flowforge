# FlowForge Mapping and Schema Validation

`flowforge.mapping` provides dependency-free data mapping, JSONPath-lite
selection, and JSON-Schema-lite validation for FlowForge v0.7. The package is
standard-library only, evaluates no user code, and bounds all parser,
traversal, regular-expression, and output work.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Structured `FlowForgeError` subclasses with stable codes and positions |
| `jsonpath.py` | Bounded JSONPath-lite parser, evaluator, and concrete path mutation |
| `mapper.py` | Declarative rules, built-in transforms, reports, array mapping, collisions |
| `schema.py` | Schema self-validation, value validation, coercion, default injection |
| `__init__.py` | Public exports |

## JSONPath-lite

Expressions always start at the root marker `$`. Supported selectors:

| Syntax | Meaning |
| --- | --- |
| `$` | Root value |
| `$.child` | Mapping child |
| `$['key']`, `$["key"]` | Quoted mapping key, including dots and spaces |
| `$[0]`, `$[-1]` | Array index, with negative indexes counted from the end |
| `$[*]`, `$.*` | Wildcard over mapping values or array elements |
| `$..name`, `$..[0]`, `$..[*]` | Recursive descent, including the current node |
| `$[start:end:step]` | Python-style slice; negative bounds and steps are allowed |
| `$['a','b']`, `$[0,2,-1]` | Union of string keys or integer indexes, without duplicates |
| `$[?(@.field == value)]` | Filter over array elements or mapping values |

Filter comparisons support `==`, `!=`, `<`, `<=`, `>`, and `>=` against
string, finite numeric, boolean, and `null` literals. Nested operands such as
`@.user.age` and quoted bracket lookups are supported. Existence can be
written as `[?(@.field)]`, `[?(@.field exists)]`, or
`[?exists(@.field)]`; `!=` on a missing field is false. Ordering comparisons
only apply to two numbers or two strings, never booleans.

`evaluate(value, expression)` returns `(path_string, value)` pairs in
traversal order. Each path string is concrete and can be reused with
`find_first`, `set_value`, and `delete_value`. `find_first(value, expression,
default=None)` returns the first selected value or the default.

`set_value(root, path, value, create_missing=True)` and
`delete_value(root, path, missing_ok=False)` accept only concrete field/index
paths. Intermediate dictionaries and lists are created for writes when
enabled. Writing to `$` returns the replacement value; writes and deletes on
other paths mutate and return the supplied root container.

### Security and Limits

- Expressions are parsed into immutable selector objects; no `eval`, `exec`,
  attribute access, or arbitrary Python is used.
- Parsing fails with `PathSyntaxError` and a zero-based `position` plus
  one-based `column` for malformed input.
- `PathLimits` caps expression length (512), selector segments (128), data
  depth (64), visited nodes (100,000), and matches (10,000).
- Concrete write/delete paths refuse `__proto__`, `constructor`, `prototype`
  (case-insensitively), and any dunder key such as `__class__`. Non-concrete
  paths are also refused for mutation.

## Declarative Mapping

`MappingEngine(spec)` accepts either a list of rules or an object containing
`rules` plus optional `collision` and `strict` defaults. The full
specification is validated during construction:

- unknown transforms, rule keys, and condition keys are rejected;
- source, template-placeholder, condition, and target paths are parsed;
- target paths must be concrete and begin with a root field;
- duplicate targets are rejected unless an explicit merge strategy or
  per-rule collision strategy is configured.

Each rule supports:

| Field | Meaning |
| --- | --- |
| `target_path` | Concrete output path; `name` and `$.name` are equivalent |
| `source_path` | JSONPath-lite source expression |
| `constant` | Literal value copied into the target |
| `template` | String with `{path}` placeholders; `{{` and `}}` escape braces |
| `transform` | Built-in or registered custom transform name |
| `transform_args` / `transform_kwargs` | Optional transform arguments |
| `required` | Missing source becomes a rule error instead of a skip |
| `default` | Value used when the source is missing |
| `condition` | `{"exists": path}` or `{"path": path, "equals": value}`; `source`/`source_path`, `value`, and `operator`/`op` aliases are accepted |
| `on_collision` | `overwrite`, `keep_first`, `error`, or `append_list` |
| `array` | `{"rules": [...], "element_path": optional}` for list mapping |

Exactly one source mode is required: `source_path`, `constant`, `template`, or
`array`. `array` requires `source_path`, maps every element with its sub-rules,
and returns a list of mapped objects. Sub-rule failures in lenient mode become
one rule error; in strict mode the failing element and sub-rule are identified.

`MappingEngine.apply(source)` returns `(result_dict, MappingReport)`. Every
top-level rule receives an outcome with status `applied`, `skipped`,
`defaulted`, or `error`. `report.errors` aggregates error messages.
Lenient mode continues after a rule error; strict mode raises
`MappingExecutionError` on the first error with the partial report attached.
Transform failures, missing required values, invalid array sources, and
collision errors are rule-level errors. Structural input/output limit failures
always raise `MappingLimitError`.

Collision checks also cover incompatible existing prefixes of nested targets.
For example, mapping `a.b` when `a` already contains a scalar is a collision:
`keep_first` preserves the scalar and skips the rule, `error` fails the rule,
`append_list` rejects the non-list parent, and `overwrite` replaces it.

### Built-in Transforms

`identity`, `upper`, `lower`, `trim`, `to_int`, `to_float`, `to_str`,
`to_bool`, `iso_date`, `epoch_ms`, `split`, `join`, `first`, `last`, `length`,
`round2`, `redact`, `hash_sha256`, `json_encode`, and `json_decode`.

Strings reject non-string inputs where applicable. Numeric conversions reject
booleans for float conversion and non-finite values. `to_bool` accepts common
true/false strings and `0`/`1`. `iso_date` and `epoch_ms` interpret naive ISO
timestamps as UTC and accept `Z` suffixes. `split` defaults to `,`; `join`
defaults to `,`; `redact` defaults to `***`; `round2` uses decimal rounding of
two places with half-up ties; `hash_sha256` returns lowercase hexadecimal.
`json_encode` uses sorted keys and compact separators and rejects non-JSON or
non-finite values.
Custom transforms can be supplied through `MappingEngine(transforms=...)`; any
exception they raise is contained as a rule error.

## JSON-Schema-lite

`SchemaValidator(schema)` self-validates a schema at construction and exposes
`validate(value) -> list[ValidationIssue]` and `is_valid(value) -> bool`.
Module-level `validate(value, schema)`, `is_valid(value, schema)`, and
`validate_schema(schema)` provide the same behavior.

Supported keywords:

- `type`: `string`, `number`, `integer`, `boolean`, `object`, `array`, `null`,
  or a union list such as `["string", "null"]`.
- `required`, `properties`, `additionalProperties` (`false`, `true`, or a
  schema), and `items`.
- `enum`, `const`, `minimum`, `maximum`, `exclusiveMinimum`, and
  `exclusiveMaximum` (numeric or legacy boolean forms).
- `minLength`, `maxLength`, `pattern`, and `format`.
- `minItems`, `maxItems`, and `uniqueItems` (numeric equality is distinct from
  boolean equality and object key order is ignored).
- `allOf`, `anyOf`, `oneOf`, and `not`.
- `$ref` to local `#/definitions/...` entries only.
- `default` annotation, used when `inject_defaults=True` to fill missing
  properties before required checks.

Formats are `email`, `uri`, `date`, `date-time`, `uuid`, and `ipv4`. Unknown
format names are retained without adding an issue. When `coerce=True`, string
numbers, string booleans, numeric strings, and numeric values can be converted
to a declared type; failed coercion reports a normal `type` issue.

Validation collects all applicable issues rather than stopping at the first.
Issue paths use `$` for the root, dotted ASCII identifiers, bracketed JSON
quotes for unusual keys, and numeric brackets for array indexes. Isolated
`anyOf`/`oneOf`/`not` branches report one combinator issue at the current path
instead of leaking branch-internal diagnostics.

### Schema Self-Validation and Limits

Unknown keywords follow `unknown_keywords`:

- `warn` (default) emits `SchemaKeywordWarning`;
- `ignore` silently ignores them;
- `error` raises `SchemaDefinitionError`.

Malformed keyword values, invalid types, duplicate required entries, unsafe or
invalid regexes, non-local `$ref` values, and unresolved references raise
`SchemaDefinitionError`. Patterns are capped at 256 characters and reject
backreferences, lookaround, and ambiguous nested/alternating repetition before
compilation; matching caps input at 10,000 characters and uses a global
length-product work budget.

`ValidationLimits` caps schema depth (64), schema nodes (10,000), value depth
(64), value nodes (100,000), issues (1,000), string length (1,000,000), ref
hops (32), regex input length, and regex work. Exceeding a limit raises
`SchemaValidationLimitError` (or `SchemaDefinitionError` during construction).

All mapping data is also checked against mapping limits: 1,000 rules, depth
64, 100,000 nodes, and 1,000,000-character strings.

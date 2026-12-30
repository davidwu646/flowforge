# Workflow Templates

FlowForge v0.7 includes a dependency-free workflow template package under
`src/flowforge/templates/`. It provides immutable template models, a
thread-safe in-memory registry, and deterministic template instantiation.

The public API is available from `flowforge.templates`:

```python
from flowforge.templates import (
    InstantiationOptions,
    ParameterValidation,
    TemplateParameter,
    TemplateRegistry,
    WorkflowTemplate,
    instantiate,
)
```

## Package Layout

| File | Responsibility |
| --- | --- |
| `models.py` | `TemplateParameter`, `WorkflowTemplate`, placeholder checks, canonical checksums, and version ordering |
| `registry.py` | Thread-safe `TemplateRegistry`, search/pagination, deprecation, draft deletion, and stats |
| `instantiate.py` | Value coercion, placeholder substitution, secret rewriting, limits, names, and reports |
| `errors.py` | Structured exception hierarchy rooted at `TemplateError` |
| `_core.py` | Private shared JSON freezing, canonicalization, schema, and coercion helpers |
| `__init__.py` | Public exports |

Every source module is intentionally kept below the 650-line scope limit.

## Parameters

`TemplateParameter` describes one input to a workflow template:

```python
customer = TemplateParameter(
    name="customer",
    type="string",
    required=True,
    description="Customer slug",
    validation=ParameterValidation(pattern=r"^[a-z0-9-]+$", min=2, max=64),
)
```

Supported `type` values are `string`, `int`, `float`, `bool`, `enum`, `list`,
and `object`. String spellings are normalized to `ParameterType`.

Fields:

- `name`: identifier matching `[A-Za-z_][A-Za-z0-9_]*`, at most 64 characters.
- `type`: one of the supported types above.
- `required`: boolean; defaults to `True`.
- `default`: optional value validated against the parameter schema. A default
  satisfies a required parameter. `None` means no explicit default.
- `description`: optional text, at most 2,000 characters.
- `validation`: `ParameterValidation` or a mapping.
- `secret`: when `True`, supplied values are never inlined (see Secrets below).

### Validation Rules

`ParameterValidation` supports:

- `pattern`: regular expression checked with `re.search` for string and enum
  parameters. Maximum pattern length is 256.
- `min` / `max`:
  - inclusive numeric bounds for `int` and `float`;
  - minimum/maximum length for `string`;
  - minimum/maximum item count for `list`;
  - minimum/maximum key count for `object`.
- `choices`: bounded collection of allowed values. `enum` parameters require
  non-empty choices, and all enum choices must use one consistent value type.
- `item_type`: element type for `list` parameters. `enum` is not a valid item
  type.

`bool` and `enum` parameters reject `min`/`max`. Invalid regexes, inverted
ranges, negative length bounds, incompatible choices, or bad defaults raise
`TemplateValidationError` while the parameter is constructed.

### Coercion

Instantiation coerces values by default (`coerce=True`):

| Target | Accepted directly | Coerced forms |
| --- | --- | --- |
| `string` | `str` | bool/int/finite float via `str()` |
| `int` | non-bool `int` | signed integer strings, integral finite floats |
| `float` | non-bool `int`/float | numeric strings and finite values only |
| `bool` | `bool` | `0`/`1`, `true/false`, `yes/no`, `y/n`, `on/off` (case-insensitive) |
| `enum` | exact typed choice | coercion matching a choice's type |
| `list` | list/tuple | JSON array strings; optional per-item coercion |
| `object` | mapping with string keys | JSON object strings and JSON-compatible nested values |

Booleans are never treated as integers. Non-finite floats are rejected.
Nested values must be JSON-compatible and acyclic. Disable coercion with
`InstantiationOptions(coerce=False)`.

## Workflow Templates

`WorkflowTemplate` combines identity, metadata, parameter definitions, and a
JSON-like workflow definition:

```python
template = WorkflowTemplate(
    template_id="invoice",
    name="Invoice Template",
    version="1.0.0",
    description="Create a customer invoice",
    tags=["Billing", "sales"],
    category="Finance",
    author="FlowForge",
    parameters=[
        TemplateParameter("customer", "string"),
        TemplateParameter("replicas", "int", required=False, default=2),
    ],
    definition={
        "name": "Invoice for {{param.customer}}",
        "replicas": "{{param.replicas}}",
    },
)
```

Normalization and validation:

- `template_id` uses letters, digits, dot, dash, or underscore, starting with an
  alphanumeric character.
- `tags` are trimmed, case-folded, de-duplicated, and ordered.
- `category` is trimmed and case-folded.
- `created` and `updated` accept aware/naive datetimes or ISO-8601 strings and
  normalize to UTC. When omitted, both default to the current UTC time.
  `updated` may not precede `created`.
- Definitions accept mappings, lists, tuples, strings, finite numbers, booleans,
  and `None`. Values are copied and recursively frozen into immutable dict/list
  subclasses. Nested mutation raises `TypeError`.
- Definition traversal is capped at depth 64, 10,000 values, and 1,000,000
  characters per string.

`checksum` is the lowercase SHA-256 digest of the canonical definition:
`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False,
allow_nan=False)`. Metadata changes do not alter the checksum. A caller may
provide a checksum for round-tripping, but it must match the canonical
definition.

### Placeholders

Definition strings use `{{param.name}}` placeholders. Inner whitespace is
allowed:

```json
{"owner": "{{ param.customer }}", "replicas": "{{param.replicas}}"}
```

Rules:

- Unknown `{{param.unknown}}` references raise `TemplatePlaceholderError`.
- Malformed `param.` tokens raise `TemplatePlaceholderError`.
- Non-parameter mustache tokens such as `{{credential:service.api_key}}` and
  `{{context.value}}` are left untouched.
- Parameters never referenced in the definition or `name_pattern` produce
  warning strings in `template.warnings`; they do not prevent construction.
- `name_pattern` may reference `{{param.name}}` and the template variables
  `{{template.id}}`, `{{template.name}}`, and `{{template.version}}`.

`WorkflowTemplate.to_dict()` returns a JSON-compatible representation;
`WorkflowTemplate.from_dict()` rebuilds and revalidates a template.

### Versions

Versions are semver-ish: `MAJOR`, `MAJOR.MINOR`, or `MAJOR.MINOR.PATCH`, with an
optional `-prerelease` suffix and optional `+build` metadata. Leading zeroes,
empty suffixes, and `v` prefixes are rejected.

`version_sort_key()` orders by numeric major/minor/patch, then prerelease
precedence, with stable releases after all prereleases of the same core
version. Build metadata is ignored. `is_prerelease()` detects prerelease
suffixes. A version with only build metadata is stable.

## Registry

`TemplateRegistry` stores immutable `(template_id, version)` records behind an
`RLock`. All reads snapshot under the lock, and no mutation occurs outside it.

```python
registry = TemplateRegistry()
published = registry.publish(template)
latest = registry.get_latest("invoice")
stable = registry.get_latest_stable("invoice")
exact = registry.get_version("invoice", "1.0.0")
```

### Publish Semantics

- Records are immutable per ID and version.
- Republishing the same ID/version with the same definition checksum is
  idempotent and returns the existing record, even if metadata differs.
- Republishing the same ID/version with a different checksum raises
  `TemplateConflictError` with both checksums.
- Concurrent publishes are serialized; exactly one definition can win a race.

`get(template_id, version=None, stable_only=False)` delegates to
`get_version()` or `get_latest()`. `get_latest()` includes prereleases by
default; `get_latest(stable_only=True)` and `get_latest_stable()` exclude them.
If no stable version exists, `TemplateVersionNotFoundError` is raised.

### Listing and Search

`list()` (aliases: `search()`, `list_templates()`) returns a `TemplatePage`:

```python
page = registry.list(
    tag="billing",
    category="finance",
    text="invoice",
    include_deprecated=True,
    include_prerelease=True,
    latest_only=False,
    offset=0,
    limit=50,
)
for template in page:
    print(template.template_id, template.version)
```

Filtering happens before `latest_only` selection. Results sort by `template_id`
ascending, then semantic version descending. `limit` must be between 1 and 200;
`offset` must be non-negative. `TemplatePage` behaves as a read-only sequence
and exposes `total`, `has_more`, `next_offset`, and `to_dict()`.

### Deprecation, Deletion, and Stats

- `deprecate(template_id, version=None)` marks a specific version, or the latest
  version by default, deprecated. It preserves the definition checksum and
  `created` time and returns the existing object when already deprecated.
  Republishing the original definition does not resurrect a deprecated record.
- `delete(template_id, version=None)` (alias: `delete_draft()`) removes only
  versions published with `draft=True`. Non-draft deletion raises
  `TemplateDeletionError`.
- `stats()` returns `TemplateRegistryStats` with version counts, unique IDs,
  stable/prerelease/draft/deprecated counts, and immutable category/tag facet
  mappings.

## Instantiation

```python
result = instantiate(
    template,
    {"customer": "acme"},
    InstantiationOptions(dry_run=True, max_depth=16, max_nodes=500),
)

definition = result.definition       # plain mutable dict copy
name = result.name
checksum = result.checksum
warnings = result.warnings
report = result.report()             # diagnostics for dry runs or audits
```

`instantiate()` returns `InstantiationResult`, a `dict` subclass containing the
instantiated definition while also exposing metadata. It can be serialized as a
workflow definition directly. `instantiate_definition()` returns only a plain
`dict`.

### Resolution Order

1. Reject unknown supplied parameter names.
2. Use a supplied non-`None` value; an explicit `None` is treated as missing.
3. Apply an explicit parameter default.
4. Resolve an optional parameter without a default to `None`.
5. Raise `MissingParameterError` for a required parameter with no value/default.
6. Coerce and validate the resolved value, then rewrite secrets.

Defaults and supplied list/object values are copied per instantiation, so
mutating one result cannot affect another result or the template.

### Substitution

- If a whole string is exactly `{{param.name}}` (optional inner whitespace), the
  resolved value is inserted with its native type: int, float, bool, list,
  object, string, or `None`.
- If a placeholder is embedded in surrounding text, the resolved value is
  stringified. Strings are unchanged; booleans render as `true`/`false`; `None`
  renders as `null`; lists and objects render as compact, sorted-key JSON.
- Nested dicts and lists are traversed recursively. Dict keys are not substituted.
- Whole-placeholder native structures are copied independently at each use.

### Limits

`InstantiationOptions` defaults:

| Option | Default | Meaning |
| --- | --- | --- |
| `coerce` | `True` | Enable input coercion |
| `dry_run` | `False` | Mark result/report as a dry run |
| `max_depth` | `64` | Maximum nested container depth, 1–256 |
| `max_nodes` | `10_000` | Maximum output values, including containers and inserted parameters |
| `max_string_length` | `100_000` | Maximum characters in any output string |
| `max_output_bytes` | `1_000_000` | Maximum canonical UTF-8 output size |

Exceeding a limit raises `InstantiationLimitError` with the limit name, maximum,
and actual count. Limits are enforced during traversal, preventing oversized
intermediate results.

### Secrets

Parameters with `secret=True` are never inlined in results, resolved parameter
maps, warnings, errors, or reports. Inline defaults on secret parameters are
forbidden.

- If a supplied string is already a credential reference (`{{credential:name.field}}`
  or `credential:name.field`), it is validated and normalized to
  `{{credential:name.field}}`.
- Otherwise the validated secret is replaced by
  `{{credential:<credential-name>.<parameter-name>}}`.
- The default credential name is `flowforge_template_<sanitized-template-id>`.
- Set `InstantiationOptions(secret_credential_name="prod_credentials")` to use a
  stable external credential name.
- Malformed credential references raise `ParameterValidationError` without
  echoing the supplied value.

The resulting reference is resolved later by FlowForge's credential service; the
raw secret never enters a workflow definition.

### Name Generation

Name resolution precedence:

1. `InstantiationOptions.name`, if provided.
2. `InstantiationOptions.name_pattern`, if provided.
3. `WorkflowTemplate.name_pattern`, if provided.
4. `{{template.name}}`.

Patterns support `{{param.name}}`, `{{template.id}}`, `{{template.name}}`, and
`{{template.version}}`. Parameter values are stringified using the embedded
placeholder rules. The rendered name is stripped, must be a non-empty
single-line string of at most 200 characters, and has control characters
rejected. Unknown parameter or template variables raise
`TemplatePlaceholderError`.

### Dry Runs, Checksums, and Reports

Template instantiation has no external side effects, so dry runs perform the
same validation, coercion, secret rewriting, substitution, and checksum work.
`options.dry_run` is recorded on the result and report.

`result.checksum` is the SHA-256 checksum of the canonical instantiated
definition. `result.report()` returns:

```python
{
    "dry_run": bool,
    "template_id": str,
    "version": str,
    "name": str,
    "checksum": str,
    "resolved_parameters": dict,
    "warnings": list[str],
    "definition": dict,
}
```

Secret parameters appear in `resolved_parameters` only as credential reference
placeholders.

## Error Hierarchy

All template errors subclass `TemplateError` and `FlowForgeError`; validation
errors also subclass `ValueError`.

| Error | When raised |
| --- | --- |
| `TemplateValidationError` | Invalid models, metadata, options, filters, or pagination |
| `TemplatePlaceholderError` | Unknown or malformed parameter/template placeholder |
| `TemplateNotFoundError` | Unknown template ID |
| `TemplateVersionNotFoundError` | Unknown version or unavailable stable version |
| `TemplateConflictError` | Same ID/version republished with a different checksum |
| `TemplateDeletionError` | Attempt to delete a non-draft version |
| `InstantiationError` | Base class for instantiation failures |
| `InstantiationValidationError` | Invalid instantiation inputs/options/names |
| `ParameterValidationError` | One parameter value fails coercion or validation |
| `MissingParameterError` | Required parameter has no value or default |
| `InstantiationLimitError` | Depth, node, string, or output-byte limit exceeded |

## Testing

The template test suite uses only the standard library and runs with:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_templates_models \
  tests.test_templates_registry \
  tests.test_templates_instantiate
```

It contains 107 tests covering parameter definitions and coercion, immutable
templates and placeholders, canonical checksums, registry conflicts, search,
pagination, deprecation, draft deletion, statistics, concurrency, substitution,
secrets, naming, dry-run reports, and traversal limits.

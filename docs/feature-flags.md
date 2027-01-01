# Feature Flags

`flowforge.feature_flags` provides immutable flag definitions, ordered targeting
rules, deterministic percentage rollouts, safe evaluation, an in-memory
thread-safe service with audit history and evaluation statistics, immutable
snapshots, and JSON state export/import. It uses only the Python 3.12 standard
library and accepts an injectable evaluator and clock for deterministic tests.

## Quick start

```python
from flowforge.feature_flags import (
    FlagService,
    Rollout,
    TargetingRule,
)

service = FlagService(history_cap=1_000)

service.create_variant_flag(
    "checkout.new-ui",
    {"off": False, "on": True},
    default_variant="off",
    description="New checkout experience",
    rules=(
        TargetingRule("user.plan", "in", ("pro", "enterprise"), "on"),
    ),
    rollout=Rollout(20, "on", attribute="user_id", salt="q1"),
    tags=("checkout", "experiment"),
)

result = service.evaluate(
    "checkout.new-ui",
    {"user": {"plan": "free"}, "user_id": "user-42"},
)
print(result.variant, result.value, result.reason)
```

`EvaluationResult` is immutable and reports `flag_key`, `variant`, `value`,
`reason`, optional `rule_index`, and optional `bucket`.

## Flag definitions

`Flag` is a frozen dataclass containing:

- `key`: lowercase identifier such as `checkout.new-ui`, at most 128 characters
- `description`: optional text up to 2,000 characters
- `variants`: one or more named `Variant` values
- `default_variant`: name of an existing variant
- `rules`: ordered `TargetingRule` definitions
- `rollout`: optional `Rollout`
- `enabled`: boolean, default `True`
- `tags`: up to 32 lowercase tags, deduplicated and order-preserving
- `salt`: optional flag-level bucketing salt
- `created_at` and `updated_at`: timezone-aware UTC timestamps

Variant names match `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`. Variant values must be
JSON scalars (`str`, finite `int`/`float`, `bool`, or `None`); objects and lists
are rejected. Flag keys are lowercase and use dot or dash separators, for
example `billing.v2`, `new-checkout`, or `checkout.flag`.

`TargetingRule(attribute, operator, values, variant)` requires an existing
variant name. `Rollout(percentage, variant, attribute="user_id", salt="")`
accepts a percentage in `0..100` and an existing variant name.

## Evaluation precedence

Evaluation is deterministic and follows this order:

1. **Missing flag**: a `None` flag or unknown service key returns
   `reason=flag_not_found`, with `variant=None` and `value=None`.
2. **Disabled flag**: returns the default variant with
   `reason=flag_disabled`. Rules and rollouts are not evaluated.
3. **Targeting rules**: rules are checked in order; the first match serves its
   variant with `reason=rule_match` and zero-based `rule_index`.
4. **Percentage rollout**: if configured and the bucketing attribute exists,
   compute the bucket. If the bucket is inside the rollout, serve the rollout
   variant with `reason=rollout` and `bucket`. If outside, serve the default
   variant with `reason=default` and the computed `bucket`. If the bucketing
   attribute is missing, serve the default variant with `reason=default` and
   `bucket=None`.
5. **Default**: otherwise serve the default variant with `reason=default`.

Reason values are available through `EvaluationReason`/`Reason`:
`default`, `rule_match`, `rollout`, `flag_disabled`, and `flag_not_found`.

## Targeting rules and operators

Rule attributes are simple dotted paths such as `user.plan`, `account.tier`, or
`device.os`. Resolution checks for an exact key in the context attributes first,
then walks nested mappings segment by segment. An `attributes.` prefix is
ignored, and the special paths `user_id` and `tenant_id` fall back to the
corresponding `EvaluationContext` fields when absent from attributes.

| Operator | Arity | Behavior |
| --- | --- | --- |
| `eq` | 1 value | Scalar equality with documented coercion. |
| `neq` | 1 value | Negated scalar equality. |
| `in` | 1+ values | True when the actual value equals any listed value. |
| `not_in` | 1+ values | True when the actual value equals none of the listed values. |
| `contains` | 1 value | Substring for strings; key membership for mappings; item membership for lists/tuples/sets. |
| `gt`, `gte`, `lt`, `lte` | 1 value | Numeric ordering; numeric strings coerce to numbers; two nonnumeric strings compare lexicographically. |
| `exists` | 0 or 1 bool | With no values, true when the attribute exists; with `False`, true when it is missing. |
| `regex` | 1 string | Python regex `search()` on a string subject, subject to the safety guard. |
| `semver_gte` | 1 SemVer string | True when the string actual version is greater than or equal to the expected SemVer 2.0.0 version. |

Missing-attribute behavior:

- `exists` is the only operator that can match a missing attribute.
- Every other operator returns `False` when the attribute is missing, including
  `neq` and `not_in`.
- Wrong types for an operator (for example `regex` on a number, ordering a
  boolean, or `semver_gte` on a non-string) return `False` rather than raising.

### Coercion

Comparison coercion is intentionally strict:

- `None` equals only `None`.
- Booleans equal only booleans; `True` never equals `1` or `"1"`.
- Numbers compare numerically across `int` and `float`.
- A number and a strict decimal string compare numerically, so `2` equals
  `"2"` and `"2.0"` in `eq`/`in` and ordering operators. Accepted numeric text
  allows optional sign, decimal point, and exponent, with surrounding whitespace
  ignored.
- Two strings in `eq`/`neq`/`in`/`not_in` compare exactly; numeric-looking
  strings are not normalized against each other for equality.
- For ordering, two numeric-looking strings compare numerically (`"10" > "2"`);
  otherwise two strings compare lexicographically.
- Non-finite floats and nonnumeric strings do not coerce for numeric ordering.

### Semantic versions

`semver_gte` parses SemVer 2.0.0 strings (an optional leading `v` is accepted):
`major.minor.patch`, optional prerelease identifiers, and optional build
metadata. Build metadata is ignored for ordering. Prerelease versions sort
before their release, numeric prerelease identifiers sort numerically and before
alphanumeric identifiers, and shorter prerelease tuples sort first. Invalid
SemVer values are rejected when constructing the rule, and an invalid actual
version evaluates to `False`.

### Regex safety

`REGEX` patterns are limited to 256 characters and must compile. Validation
rejects heuristic catastrophic-backtracking constructs, including nested
quantifiers, quantified groups/alternations, repeated wildcard quantifiers, and
backreferences. At evaluation time a subject longer than 100,000 characters is
treated as a non-match. Invalid or unsafe patterns raise `InvalidRuleError`
during rule construction.

## Percentage rollouts

Rollouts use deterministic SHA-256 bucketing so the same flag, salt, and value
always produce the same bucket across processes and Python versions.

`BUCKET_COUNT` is 10,000 and `MAX_BUCKET` is 9,999. For a flag key, bucketing
value, and salt:

1. Strings are used as-is. Other values are serialized as canonical compact
   UTF-8 JSON with sorted keys and `ensure_ascii=False`.
2. The hashing payload is the length-prefixed UTF-8 string:

   ```text
   <len(key)>:<key>|<len(salt)>:<salt>|<len(text)>:<text>
   ```

3. Compute SHA-256, take the first 8 digest bytes as a big-endian unsigned
   integer, and take the result modulo 10,000.
4. The rollout threshold is `int(percentage * 100)`. A bucket is in the rollout
   when `bucket < threshold`.

Examples:

- `0%` gives threshold `0`: no bucket is included.
- `100%` gives threshold `10,000`: every bucket `0..9999` is included.
- `50%` gives threshold `5,000`: buckets `0..4999` are included and bucket
  `5000` is the first excluded bucket.

If both a flag-level salt and rollout-level salt are set, `effective_salt()`
combines them as
`<len(flag_salt)>:<flag_salt>|<len(rollout_salt)>:<rollout_salt>`. If only one
is set, it is used directly. The combined salt is limited to 256 characters.

Public helpers include `bucket_for()`, `bucket_in_rollout()`, `in_rollout()`,
`rollout_threshold()`, `validate_percentage()`, `effective_salt()`,
`bucket_distribution()`, `check_distribution()`, and `distribution_sanity()`.

## Evaluation API

`FlagEvaluator.evaluate(flag, context=None, flag_key=None)` accepts a `Flag` or
`None`. `context` may be an `EvaluationContext` or a plain mapping; mappings are
deeply frozen into an `EvaluationContext` with `attributes`, optional
`tenant_id`, and optional `user_id`. `coerce_context()` and
`resolve_attribute()` expose the same normalization and path resolution.

`FlagEvaluator.evaluate_all(flags, context=None)` accepts either an iterable of
`Flag` objects or a mapping of keys to flags (including `None` values). Mapping
inputs are evaluated in sorted key order, and missing/`None` entries produce
`flag_not_found` results. The returned dictionary is keyed by flag key.

## Service, history, and statistics

`FlagService(flags=None, evaluator=None, clock=None, history_cap=1_000)` is
thread-safe and in-memory. `history_cap` must be between 1 and 100,000; when the
cap is exceeded, the oldest history entries are discarded.

Service operations:

- **Create**: `create_flag(flag)` (aliases `create`, `add_flag`) and
  `create_variant_flag(key, variants, *, default_variant=None, description="",
  rules=(), rollout=None, enabled=True, tags=(), salt="")`. Variants may be a
  mapping of name to scalar value or an iterable of `Variant` objects; the
  mapping's first entry is the default unless `default_variant` is supplied.
- **Read**: `get_flag`/`get`, `find_flag`/`find`, `list_flags`/`list` with
  optional `tag` and `enabled` filters, and `list_by_tag(tag)`.
- **Update**: `update_flag(key, ...)` atomically replaces selected fields and
  records an `updated` history entry. Pass `clear_rollout=True` to remove a
  rollout; setting a rollout and clearing it in the same call is rejected.
- **Lifecycle**: `enable_flag`/`enable`, `disable_flag`/`disable`,
  `set_enabled(key, enabled)`, and `archive_flag`/`archive`/`delete_flag`/
  `delete`. Archiving removes the flag and records an `archived` entry.

All mutations record a `ChangeEntry` with timestamp, actor (default
`"system"`), action, flag key, and summary. `history(flag_key=None)` returns an
immutable tuple in insertion order, optionally filtered by key.

Evaluation counters are updated by `service.evaluate()` and by
`service.evaluate_all()` when no snapshot is supplied. Missing flags still
increment counters; their variant bucket uses `__none__`. `stats(flag_key=None)`
returns an immutable `FlagStats` mapping with:

- `evaluations` (alias `total`)
- `by_flag`, `by_variant`, `by_reason` counters
- `flag_count` (alias `flags`)
- `history_entries` (alias `history_size`)

## Snapshots

`service.snapshot()` returns an immutable `MappingProxyType` copy of all current
flag definitions sorted by key. Flag objects are themselves frozen. Use
`service.evaluate_snapshot(snapshot, key, context)` to evaluate without updating
service counters, or `service.evaluate_all(context, snapshot=snapshot)` to
evaluate every flag in a snapshot without counter side effects. A later flag
update does not alter an already captured snapshot.

## Export and import

`service.export_state()` returns a JSON-compatible dictionary with format
`flowforge.feature_flags`, schema version `1`, flags sorted by key, history
entries, and evaluation statistics. `service.export_state_json(indent=None)`
serializes it with sorted keys and non-ASCII text preserved; the default output
is compact (no spaces after separators), while `indent` produces pretty JSON.

```python
text = service.export_state_json(indent=2)

restored = FlagService()
restored.import_state(text, replace=True)

# Merge only new flags; duplicate flag keys are rejected.
additional = FlagService()
additional.import_state(service.export_state(), replace=False)
```

`import_state(payload, *, replace=True)` accepts a mapping, JSON text, `bytes`,
or `bytearray`. It strictly validates the state format, schema version, unknown
fields, flag definitions, history entries, and non-negative integer counters.
Invalid, corrupt, or incompatible input raises `FlagStateError` (also exported
as `StateImportError`).

Import is atomic: parsing and validation complete before the service state is
mutated, so a failed import leaves existing flags, history, and counters
unchanged. With `replace=True`, imported flags replace the current set; with
`replace=False`, flags are merged and any duplicate flag key raises
`FlagStateError`. History is combined for merges and capped to the service's
`history_cap`. Evaluation counters are restored from the imported state's
`stats` section.

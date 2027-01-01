# Environments, Snapshots, and Release Promotion

FlowForge v0.8 provides an isolated deployment model under
`src/flowforge/environments/`. Environments separate configuration from
workflow content, snapshots make releases content-addressed, and promotions
move a snapshot through tiers with explicit approval, ordering, and rollback
guarantees.

The public API is available from `flowforge.environments`:

```python
from flowforge.environments import (
    DriftDetector,
    EnvironmentService,
    EnvironmentTier,
    PromotionService,
    ProtectionLevel,
    VariableStore,
)
```

## Package Layout

| File | Responsibility |
| --- | --- |
| `models.py` | Frozen models (`Environment`, `EnvVariable`, `WorkflowSnapshot`, `Promotion`, `DeploymentRecord`), canonical JSON hashing, and validators |
| `variables.py` | Thread-safe `VariableStore` with parent inheritance, required keys, secret masking, and hash-only diffs |
| `promotion.py` | `PromotionService`, tier ordering, four-eyes approval, apply/rollback, deployment history, and structural diffs |
| `drift.py` | `DriftDetector` comparing desired and observed workflow/variable state |
| `service.py` | `EnvironmentService` facade adding audit logging and state export/import |
| `_state.py` | State document format constants and strict import parsing |
| `errors.py` | Structured error hierarchy rooted at `EnvironmentError` |

## Environments and Tiers

An `Environment` is an isolated deployment target with a lowercase slug `id`
(for example `dev`, `staging`, `prod`, `us-east-1`), a display `name`, a
`tier`, a `protection_level`, and an optional `parent_id` for variable
inheritance. IDs match `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$` and are at most 64
characters.

| Tier | Default rank | Default protection | Drift severity |
| --- | --- | --- | --- |
| `dev` | 0 | `none` | `info` |
| `staging` | 1 | `standard` | `warning` |
| `prod` | 2 | `strict` | `critical` |
| `custom` | unranked | `standard` | `warning` |

Protection levels control release gates:

- `none`: no approval required, unless the tier itself is `staging` or `prod`.
- `standard`: promotion must be approved before it can be applied.
- `strict`: approval is required and must come from a different actor than the
  requester (four-eyes).

Create environments through the service so audit entries and registrations
stay consistent:

```python
service = EnvironmentService(seed_defaults=True)
service.create_environment(
    "qa",
    "QA",
    tier=EnvironmentTier.CUSTOM,
    parent_id="staging",
    actor="alice",
)
```

`seed_defaults=True` creates `dev` -> `staging` -> `prod` with parent links
`staging.parent_id == "dev"` and `prod.parent_id == "staging"`. Deleting an
environment that has deployments, promotions, or child environments raises
`EnvironmentInUseError` unless `force=True`; a forced delete clears those
references and detaches children.

## Variables and Inheritance

Variables are stored per environment in `VariableStore`. Keys must be
uppercase `A-Z0-9_` identifiers (for example `API_URL`, `DB_PASSWORD`), and
values are strings. Every write records `updated_at` and `updated_by`.

Resolution walks the environment's `parent_id` chain from the environment
itself toward the root, and the first definition wins:

```python
service.set_variable("dev", "API_URL", "https://dev.example.com", actor="alice")
service.set_variable("prod", "API_URL", "https://example.com", actor="alice")
service.set_variable("prod", "API_TOKEN", "s3cret", secret=True, actor="alice")

assert service.resolve_variable("prod", "API_URL") == "https://example.com"
assert service.resolve_variables("prod")["API_URL"] == "https://example.com"
```

Key behaviors:

- Direct definitions shadow inherited ones; deleting a direct variable makes
  the parent value visible again without modifying the parent.
- Parent links are validated against self-parenting and cycles, raising
  `VariableCycleError`. `chain(environment_id)` returns the ordered resolution
  path.
- Required keys are declared per environment with `set_required_variables` and
  checked during promotion request and apply. Missing required keys raise
  `RequiredVariableError` (wrapped as `ProtectionRuleError` with rule
  `required_variables` during promotion).
- `diff_variables(left, right)` compares resolved views using SHA-256 value
  hashes, so secrets are never exposed in diffs.

### Secret Handling

Variables marked `secret=True` render as `***` in `repr`, `str`, and
`to_dict()`. A `value_hash` (SHA-256 of the value) is stored for change
detection and drift checks. Secret values are never written to exports; they
are replaced with the placeholder and flagged for re-entry.

## Snapshots

A `WorkflowSnapshot` captures immutable workflow content at a point in time:
`workflow_id`, `version`, frozen JSON `content`, `created_by`,
`created_at`, and optional `source_environment`. Its `content_hash` is the
SHA-256 of canonical JSON (sorted keys, compact separators) of the content.

```python
snapshot = service.create_snapshot(
    "wf-orders",
    "v1.2.0",
    {"nodes": [{"id": "http", "type": "http_request"}]},
    actor="alice",
    source_environment="dev",
)
```

Snapshots are content-addressed and deduplicated: creating a snapshot with
identical content returns the existing record. Reusing the same hash for a
different workflow raises `SnapshotValidationError`. Snapshot content is
deeply frozen (mappings become read-only, lists become tuples) and thawed on
export.

## Promotion

Promotions move a snapshot from a source environment to a target environment.
The lifecycle is `pending` -> `approved` -> `applied`, with `rejected` and
`rolled_back` as terminal alternatives.

```python
promotion = service.request_promotion(
    "wf-orders",
    "dev",
    "staging",
    snapshot.content_hash,
    actor="alice",
    notes="Release v1.2.0",
)
service.approve_promotion(promotion.id, actor="bob")
service.apply_promotion(promotion.id, actor="bob")
```

Request and apply enforce these rules (raising `ProtectionRuleError` with a
machine-readable `rule`):

- **Tier order**: by default `from` and `to` tiers must be adjacent in rank
  order, so `dev -> staging` and `staging -> prod` are allowed while
  `dev -> prod` and `prod -> dev` are rejected. Custom tiers are unranked and
  cannot participate unless `tier_ranks` maps them or `enforce_tier_order=False`
  is set.
- **Source deployment**: the snapshot must be the currently deployed snapshot
  in the source environment, unless `force=True` is passed.
- **Required variables**: the target environment must have all required
  variables resolved (inherited values count).
- **Approval**: targets with protection other than `none`, or tiers `staging`
  and `prod`, require approval before apply. Approval cannot occur from a
  non-`pending` state.
- **Four-eyes**: targets with tier `prod` or protection `strict` require an
  approver distinct from `requested_by`; self-approval raises
  `ProtectionRuleError` with rule `four_eyes`.

Use `diff_preview(snapshot_hash, environment_id)` before applying to inspect
structural JSON differences (`added`, `removed`, `changed`) between the
target's current snapshot and the candidate, with values truncated to
`max_value_length` (default 80).

## Rollback

Rollback appends a new `DeploymentRecord` with `action="rollback"` and
restores a previous snapshot; history is never rewritten.

```python
record = service.rollback_deployment(
    "staging",
    "wf-orders",
    actor="bob",
    to_hash=previous_snapshot.content_hash,  # optional
)
```

Without `to_hash`, FlowForge selects the most recent deployment in that
environment whose snapshot differs from the current one. Explicit targets
must have been deployed previously in that environment. Rollback is rejected
when there is no deployment history, no earlier snapshot exists, or the
target is already current. Applying a rollback also marks the corresponding
applied promotion as `rolled_back`.

## Drift Detection

`DriftDetector` compares desired state (deployed workflow hashes and resolved
variable hashes) with an observed mapping. `detect()` reports `missing`,
`extra`, and `changed` items with paths such as `workflows.wf-1` and
`variables.API_URL`.

```python
detector = DriftDetector(ignore_rules=("variables.DEBUG",))
report = detector.detect(desired_state, observed_state)
assert report.has_drift
for item in report.items:
    print(item.path, item.kind.value, item.severity.value)
```

- Severity follows the environment tier: `dev` -> `info`, `staging`/`custom`
  -> `warning`, `prod` -> `critical`. An explicit `tier=` argument overrides
  tier metadata.
- `ignore_rules` are path prefixes. `workflows.wf` matches `workflows.wf` and
  `workflows.wf.1` but not `workflows.wf-1`, while `variables.DEBUG` matches
  variable keys beginning with `DEBUG` (for example `DEBUG_MODE`). A rule
  naming a root (`workflows`, `variables`) ignores that resource entirely;
  trailing `*` or `/` matches any string prefix.
- Values may be plain strings or mappings containing `value_hash`,
  `snapshot_hash`, `content_hash`, or `hash`; plain strings are hashed before
  comparison.
- `DriftDetector(variable_store)` can build desired state from deployed hashes
  and the live variable store via `desired_state(...)`.
- `EnvironmentService.detect_drift(observed, ignore_rules=...)` builds the
  desired document from current deployments and the variable store.

## Export and Import

`export_state()` produces a versioned JSON-compatible document containing
environments, variables, snapshots, deployments, current pointers, and
promotions. `export_state_json()` serializes it canonically.

Secret placeholders on export:

- Secret variables are exported with `value: "***"`, `secret: true`,
  `needs_reentry: true`, and their `value_hash`. Plaintext secret values never
  appear in the document.
- On `import_state(payload, replace=False, actor=...)`, masked secrets are
  restored as masked variables requiring re-entry and cannot be resolved until
  replaced with `set_variable_from_reentry(environment_id, key, value, actor=...)`.
- `ImportResult.secrets_needing_reentry` lists affected `environment.KEY`
  paths. With `replace=True`, existing environments and variables are cleared
  before import; otherwise records are merged.
- Malformed documents raise `StateImportError` or the specific validation
  error (`EnvironmentValidationError`, `SnapshotValidationError`, and so on).

## Example Flow

```python
from flowforge.environments import EnvironmentService, EnvironmentTier

service = EnvironmentService(seed_defaults=True)
service.set_variable("dev", "API_URL", "https://dev.example.com", actor="alice")
service.set_variable("staging", "API_URL", "https://staging.example.com", actor="alice")
service.set_variable("prod", "API_URL", "https://example.com", actor="alice")
service.set_required_variables("prod", ["API_URL", "API_TOKEN"], actor="alice")
service.set_variable("prod", "API_TOKEN", "prod-secret", secret=True, actor="alice")

snapshot = service.create_snapshot(
    "wf-orders",
    "v1.0.0",
    {"nodes": [{"id": "http", "type": "http_request"}]},
    actor="alice",
    source_environment="dev",
)
service.record_deployment("dev", "wf-orders", snapshot.content_hash, actor="alice")

promotion = service.request_promotion(
    "wf-orders",
    "dev",
    "staging",
    snapshot.content_hash,
    actor="alice",
)
service.approve_promotion(promotion.id, actor="bob")
service.apply_promotion(promotion.id, actor="bob")

exported = service.export_state()
assert exported["variables"]["prod"]["variables"]["API_TOKEN"]["value"] == "***"

restored = EnvironmentService()
result = restored.import_state(exported, replace=True, actor="ops")
assert "prod.API_TOKEN" in result.secrets_needing_reentry
restored.set_variable_from_reentry(
    "prod",
    "API_TOKEN",
    "prod-secret",
    actor="alice",
)
```

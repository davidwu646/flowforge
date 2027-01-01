# RBAC (Role-Based Access Control)

`flowforge.rbac` provides an in-memory, multi-tenant RBAC engine for workspace
authorization. It supports role inheritance, wildcard permissions, explicit
deny overrides, resource-owner checks, scoped assignments, assignment expiry,
decision traces, built-in workspace roles, and JSON state export/import.

The package depends only on the Python 3.12 standard library and uses
immutable frozen dataclasses and an injectable clock for deterministic tests.

## Quick start

```python
from datetime import datetime, timedelta, timezone

from flowforge.rbac import AccessRequest, RbacService

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

service = RbacService(clock=lambda: T0)
service.seed_default_roles()

service.assign_role(
    subject_id="alice",
    role_id="editor",
    tenant_id="tenant-payments",
    workspace_id="ws-invoices",
    granted_by="workspace-owner",
    expires_at=T0 + timedelta(days=90),
)

decision = service.check(
    AccessRequest(
        subject_id="alice",
        permission="workflow:write",
        tenant_id="tenant-payments",
        workspace_id="ws-invoices",
    )
)
assert decision.allowed

for line in decision.matched_rules:
    print(line)
```

For simple call sites, `check` accepts keyword fields directly:

```python
decision = service.check("alice", "workflow:write", "tenant-payments")
assert decision.allowed
```

Notes:

- An assignment with `workspace_id=None` is tenant-wide and applies to every
  workspace in that tenant.
- A workspace-scoped assignment applies only when the request names the same
  workspace.
- Assignments in one tenant are never considered for another tenant's request.
- Revoke access with `service.revoke_role("alice", "editor", "tenant-payments")`
  or the `revoke_assignment` / `revoke` aliases.

## Permission naming conventions

Permissions are `resource:action` strings:

- Resource and action segments are lowercase ASCII and start with a letter.
- Segments may contain letters, digits, `_`, and `-`.
- Empty segments and surrounding whitespace are rejected.
- Wildcards apply per segment: `workflow:*`, `*:read`, and `*:*`.
- The optional third segment `:own` marks an owner-only permission, for
  example `workflow:read:own`.

Allowed examples:

```text
workflow:read
workflow:write
run:execute
workflow:*
*:read
*:*
workflow:read:own
workflow:*:own
```

Invalid examples:

```text
Workflow:read        # uppercase segments
workflow:Read
workflow:            # empty segment
:read
workflow:read:all    # unknown third segment
workflow:read:*
workflow.read:write  # dot is not allowed in permission segments
workflow:1read       # segment starts with a digit
```

Matching rules:

- An exact grant matches only the exact permission.
- `resource:*` matches every action on that resource.
- `*:action` matches that action on every resource.
- `*:*` matches every permission, including owner-only requests.
- `workflow:*` also covers `workflow:read:own`; the owner condition is still
  checked against the request's `resource_owner_id`.
- `workflow:read:own` does **not** cover the general `workflow:read` request.

Invalid permission strings raise `InvalidPermissionError` with structured
attributes (`permission`, `field`, `reason`) and a stable `code`.

## Roles and inheritance

`Role` is frozen and contains:

- `id`, `name`, `permissions` (`frozenset[Permission]`), `parent_role_ids`
- `description` and the `system` protection flag
- `denied_permissions`, an optional explicit deny set

Inheritance is a transitive closure. A child role receives all permissions and
denies from every ancestor. Parent IDs are traversed deterministically in sorted
order, and branching/diamond inheritance is deduplicated.

```python
service.create_role("viewer", "Viewer", ["workflow:read", "run:read"])
service.create_role(
    "editor",
    "Editor",
    ["workflow:write", "run:execute"],
    parent_role_ids=["viewer"],
)
```

Inheritance errors:

- `UnknownRoleError` — a referenced role does not exist.
- `RoleCycleError` — a chain returns to an already-visited role; the error
  exposes `cycle`.
- `RoleDepthExceededError` — inheritance exceeds the engine's `max_depth`
  guard (default 32), preventing unbounded traversal.
- Self-inheritance is rejected by `Role` validation before the graph is built.

Graph updates are atomic: a failed create, update, replace, or import leaves
the previously registered roles unchanged.

## Precedence and denies

Evaluation order is:

1. **Tenant and workspace scope.** Only assignments for the request subject,
   tenant, and compatible workspace are considered.
2. **Assignment activity.** Assignments are inactive at and after their expiry
   instant (`now >= expires_at`).
3. **Role inheritance.** Active assignments expand to their full role closure.
4. **Allow and deny matching.** A matching explicit deny always overrides every
   matching allow. Deny-overrides-allow precedence is global within the active
   assignment set for the request scope.
5. **Owner-only check.** If the requested permission is `:own`, the request
   must set `resource_owner_id` equal to the subject. If an allow-only role
   contains `:own`, a non-owner request is denied; a general grant can cover an
   owner-only request only after the owner check passes.
6. **Default deny.** If no active role grants the permission, access is denied.

Explicit denies can be declared in either form:

```python
service.create_role(
    "workflow-operator",
    "Workflow Operator",
    permissions=["workflow:*", "!workflow:delete"],
    denied_permissions=["workflow:publish"],
)
```

Both `!workflow:delete` in `permissions` and entries in
`denied_permissions` populate `Role.denied_permissions`. Deny matching uses the
same wildcard semantics. For example, denying `workflow:*` blocks every
workflow action; denying `workflow:delete` blocks only that action.

`effective_permissions(subject_id, tenant_id, now=None, workspace_id=None)`
returns the resolved allow set after role inheritance, active assignment
filtering, tenant/workspace scope filtering, and direct deny filtering. Because
wildcard grants and deny intersections can be partial, `check()`/`explain()` is
the authoritative evaluator for any individual request.

## Owner-only permissions

The chosen design uses the explicit `:own` suffix rather than a separate
boolean flag. This keeps every permission self-describing and JSON-serializable
with no extra schema field.

```python
service.create_role("own_reader", "Own Reader", ["workflow:read:own"])
service.assign_role("alice", "own_reader", "tenant-1")

allowed = service.check(
    "alice",
    "workflow:read:own",
    "tenant-1",
    resource_owner_id="alice",
)
denied = service.check(
    "alice",
    "workflow:read:own",
    "tenant-1",
    resource_owner_id="bob",
)
assert allowed.allowed and not denied.allowed
```

Owner semantics:

- `:own` applies only to the final permission segment.
- `workflow:*:own` is owner-only for every workflow action.
- `*:*:own` is owner-only for every resource and action.
- A request for an `:own` permission requires `resource_owner_id` to match the
  subject. Missing ownership context denies.
- A general grant such as `workflow:*` can authorize an owner's `:own`
  request, but a non-owner is still denied.

## Conditions and trace

Before permissions are evaluated, the request context can carry scope hints:

- `context["tenant_id"]` must equal `AccessRequest.tenant_id` if present.
- `context["workspace_id"]` must equal `AccessRequest.workspace_id` when both
  are present.

A scope mismatch returns a denied `AccessDecision` with the mismatch recorded
in the trace.

`explain(request, now=None)` returns an `AccessDecision` containing:

- `allowed`: final boolean result
- `matched_rules`: tuple of trace lines for assignments, roles, permissions,
  conditions, and the final decision
- `reason`: concise machine-friendly explanation
- `evaluated_at`: UTC evaluation instant (the injected clock unless `now` is
  passed explicitly)

The trace is intentionally complete:

- assignments that are active include their scope and `granted_by`
- expired assignments include expiry and evaluation timestamps
- workspace-scope mismatches say why they were skipped
- each role is listed as direct or inherited, with the originating role
- every permission in every considered role is listed as matched,
  non-matching, owner-condition failure, or explicit deny
- the final basis of the decision is appended

Example denied trace:

```text
assignment 'editor' scope=* active granted_by='admin'
role 'editor' considered (direct)
role 'editor' permission 'workflow:write': allow matched
role 'viewer' considered (inherited from 'editor')
role 'viewer' permission 'workflow:read' did not match 'workflow:write'
decision allowed: allowed by role='editor' permission='workflow:write' requested='workflow:write'
```

## Assignment expiry

`RoleAssignment` stores `granted_at` and optional `expires_at` as UTC-normalized
datetimes:

- `is_active(now)` returns `True` strictly before `expires_at`.
- `is_expired(now)` returns `True` at `now >= expires_at`.
- The exact expiry instant is therefore **inactive** (exclusive boundary).
- `expires_at` cannot precede `granted_at`.
- An assignment with no `expires_at` never expires.

`list_assignments(include_expired=False, now=...)` applies the same boundary.
`RbacService` accepts an injectable `clock`; `PolicyEngine.explain` and
`RbacService.check` also accept an explicit `now` for deterministic evaluation.

## Built-in roles

`seed_default_roles()` installs four `system=True` roles idempotently:

| Role | Direct additions | Inherits |
| --- | --- | --- |
| `viewer` | workspace/member/workflow/run/template/schedule/webhook read | — |
| `editor` | workflow write/execute, run execute/cancel, schedule/webhook/template write | `viewer` |
| `admin` | workflow delete, workspace/member write, credential/plugin read/write | `editor` |
| `owner` | workspace delete, plugin install, `*:*` | `admin` |

The owner wildcard ensures new platform permissions are usable by workspace
owners without a seed migration. System roles cannot be deleted; use
`update_role` to adjust non-system policy if required by the application.

Seeding is idempotent when the existing built-in roles are system roles. If a
non-system role has already claimed a built-in ID, seeding raises
`DuplicateRoleError` rather than overwriting it.

## Role lifecycle

`RbacService` exposes:

- `create_role(role_or_id, name=None, permissions=(), *, parent_role_ids=(), description="", system=False, denied_permissions=())`
- `get_role(role_id)` / `find_role(role_id)` / `list_roles()`
- `update_role(role_or_id, name=None, permissions=None, parent_role_ids=None, description=None, denied_permissions=None, system=None)`
- `delete_role(role_id, force=False)`
- `assign_role(subject_id_or_assignment, role_id=None, tenant_id=None, *, workspace_id=None, granted_by="system", granted_at=None, expires_at=None)`
- `revoke_role(...)` / `revoke_assignment(...)` / `revoke(...)`
- `list_assignments(subject_id=None, tenant_id=None, *, workspace_id=None, include_expired=True, now=None)`
- `check(...)`, `effective_permissions(...)`
- `seed_default_roles()`, `export_state()`, `import_state(...)`

Deletion safeguards:

- `SystemRoleError` is raised for any `system=True` role.
- A role still referenced by assignments or child roles raises
  `RoleInUseError` unless `force=True`.
- With `force=True`, assignments to the role are removed and parent links in
  child roles are unlinked atomically.

Duplicate role IDs, duplicate assignments in the same scope, unknown roles, and
missing assignments raise the corresponding structured errors in
`flowforge.rbac.errors`.

## State export and import

`export_state()` returns plain JSON-serializable data:

```python
state = service.export_state()
# {
#   "schema_version": 1,
#   "roles": [...sorted role dicts...],
#   "assignments": [...sorted assignment dicts...],
# }
```

`import_state(state, replace=True)` accepts a mapping, JSON string, or UTF-8
JSON bytes. It validates:

- schema version (currently `1`)
- required role/assignment lists and object entries
- known fields only, rejecting unknown fields
- role IDs, names, permission syntax, parent references, cycles, and depth
- assignment identifiers, timestamps, `expires_at >= granted_at`, and role
  references
- duplicate role IDs and duplicate assignments within the same scope

Validation happens before mutation, so a rejected import leaves existing state
unchanged. `replace=False` merges into existing state and rejects duplicate
roles or assignments instead of overwriting them.

Malformed imports raise `StateImportError` with `reason`, `field`, and
`details`; underlying validation codes are preserved in `details["cause_code"]`
when available.

## Error model

All RBAC errors derive from `RbacError`, which derives from
`FlowForgeError`. Errors expose a stable `code`, `details`, and `to_dict()`.

Key errors:

- `InvalidPermissionError`
- `UnknownRoleError` (`RoleNotFoundError` alias)
- `DuplicateRoleError`
- `RoleCycleError`, `RoleDepthExceededError`
- `DuplicateAssignmentError` (`DuplicateRoleAssignmentError` alias)
- `AssignmentNotFoundError`, `AssignmentExpiredError`
- `PolicyConflictError`
- `SystemRoleError`, `RoleInUseError`
- `StateImportError`

Validation failures use `RbacValidationError`, which also carries `field` and
`reason`.

## Design notes

- **In-memory first.** `InMemoryRbacStore` is thread-safe with an `RLock` and
  keeps roles and assignments immutable; `RbacService` performs compound
  operations under its own lock. Persistence can later wrap the same policy
  surface without changing evaluation semantics.
- **Deterministic ordering.** Roles are sorted by ID, parent closures are
  traversed in sorted order, permissions are emitted in value order in traces,
  and exported state is stable for snapshots and tests.
- **Fail closed.** Unknown roles, malformed permissions, scope mismatch, missing
  ownership, inactive assignments, and absence of grants all deny access.
- **Global deny-overrides-allow.** Within active in-scope assignments an
  explicit deny always wins, regardless of role ordering or inheritance path.
- **Trace-first explainability.** `explain()` records skipped, expired,
  non-matching, allow, deny, and ownership-condition outcomes so authorization
  bugs can be diagnosed without re-running the engine.
- **No third-party dependencies.** RBAC parsing, storage, evaluation, and JSON
  validation use only the Python standard library.

## Tests

Run the RBAC test suites from the repository root:

```bash
PYTHONPATH=src python -m unittest \
  tests.test_rbac_models \
  tests.test_rbac_policy \
  tests.test_rbac_service
```

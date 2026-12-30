# FlowForge Approvals

`flowforge.approvals` provides dependency-free human-in-the-loop approval
primitives for FlowForge v0.7. The package is intentionally transport-agnostic:
models are immutable, state is held by an in-memory service with an injectable
clock, and escalation/delegation engines are deterministic and testable.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Typed `FlowForgeError` subclasses with stable error codes |
| `models.py` | Immutable requests, decisions, policies, audit events, and evaluation helpers |
| `service.py` | Thread-safe in-memory service, inboxes, stats, expiry sweeps, audit hooks |
| `escalation.py` | Pure escalation scans, apply/history recording, delegation, and OOO routing |
| `__init__.py` | Public package exports |

All timestamps are normalized to timezone-aware UTC. Naive datetimes are
interpreted as UTC. Both callable clocks and objects exposing `now()` are
accepted.

## Policy Semantics

An approval request requires at least one user or group approver. The
population size used by policy evaluation is the number of unique user and
group designators on the request. When an approver has multiple recorded
decisions (change-of-mind), the latest decision is the effective one.

| Policy | Approvals needed | Terminal approval rule | Terminal rejection rule | Abstention behavior |
| --- | --- | --- | --- | --- |
| `ANY_ONE` | 1 | First effective `APPROVE` wins | Rejected only when every eligible approver has decided and no approval exists | Does not approve; can contribute to an all-decided rejection |
| `ALL` | Population size | Every eligible approver has approved | **Any effective `REJECT` short-circuits immediately**; all-decided without full approval is also rejected | Does not count as approval and blocks approval; becomes rejected once all approvers have decided |
| `MAJORITY` | `floor(population / 2) + 1` | Affirmative approvals reach the strict-majority threshold | Rejected when `approvals + undecided < threshold` | Never lowers the denominator or threshold; abstentions consume eligible slots |
| `QUORUM(n)` | `n` | Affirmative approvals reach `n` | Without groups, rejected when `approvals + undecided < n` | Never satisfies quorum; abstentions consume eligible slots |

`approvals_needed` exposes the required affirmative count, `evaluate_outcome()`
returns `APPROVED`, `REJECTED`, or `None`, and `is_decided` reports whether the
policy outcome is terminal. `is_terminal` covers `APPROVED`, `REJECTED`,
`EXPIRED`, and `CANCELLED`. `ESCALATED` remains open so escalation recipients
and original approvers can still decide.

Group member counts are not expanded by the model. When a `QUORUM(n)` request
uses groups and `n` exceeds the number of designators, impossibility rejection
is deferred to expiry or explicit cancellation rather than inferred from an
unknown group size.

### Request Validation

- `request_id`, `run_id`, `workflow_id`, `node_id`, `title`, and `requester`
  are required non-empty strings.
- `expires_at` must be strictly later than `created_at`.
- At least one approver user or group is required; duplicates are removed.
- `QUORUM(n)` requires a positive integer threshold. Without groups, the
  threshold cannot exceed the number of named users.
- With `separation_of_duties=True` (the default), the requester cannot be the
  sole named approver. Other approvers or approver groups may be added.
- Decision comments are limited to 1,000 characters; channels and identifiers
  reject control characters.
- Payload summaries are validated as finite JSON-compatible data, limited to
  4 KiB serialized, 64 items, depth 4, 64-character keys, and 512-character
  strings.

## Approval Service

`ApprovalService` stores immutable snapshots behind a re-entrant lock.
Every mutation increments `request.version`; `decide` and `cancel` accept an
optional `expected_version` and raise `ApprovalVersionConflictError` on stale
updates.

### Creation and Idempotency

`create(...)` accepts either an `ApprovalRequest` or field arguments. When an
`idempotency_key` is supplied:

- Repeating the same logical request returns the original request without a
  second `created` audit event.
- Reusing the key with different request data raises
  `ApprovalIdempotencyConflictError`.
- The idempotency fingerprint hashes the redacted payload summary, identifiers,
  approver designators, policy, expiry, and separation-of-duties setting. It is
  not a secret and raw payload data is not retained in the idempotency index.

### Decisions and Authorization

`decide(request_id, approver, verdict, ...)` requires the approver to be one of
the request's named users or a member of one of its approver or escalated
groups. Group membership is checked through the supplied
`membership_resolver` callable. Two forms are accepted:

- `resolver(user_id, group_id) -> bool`
- `resolver(user_id) -> Iterable[group_id]`

No resolver means group membership is denied. If a resolver raises, the check
fails closed and authorization is denied. Direct users are always checked
without a resolver.

Duplicate handling:

- Repeating the same verdict is idempotent and does not increment `version`,
  append a decision, or emit audit events. Replay remains idempotent for
  terminal `APPROVED` and `REJECTED` requests.
- A different verdict with `allow_change_of_mind=False` (default) raises
  `DuplicateDecisionError`.
- With `allow_change_of_mind=True`, the new decision is appended as history and
  the latest verdict is used for policy evaluation.
- New or changed decisions after a terminal state are rejected. An open request
  past `expires_at` is lazily expired by `decide` before rejection.

### Cancellation, Queries, and Statistics

- `cancel` is allowed for the requester or a configured admin (`admin_users` or
  `admin_resolver`). Cancellation is idempotent once cancelled.
- `get` raises `ApprovalNotFoundError`; `list` and `list_page` support filters
  for state (single or multiple), tenant, run, workflow, node, requester,
  approver/pending-for-me, and group, plus offset/limit or page/page-size
  pagination. Results sort by `(created_at, request_id)`.
- Supplying `approver` or `pending_for` without an explicit state restricts
  results to open inbox items. `pending_for_user` and `pending_for_group`
  provide inbox helpers.
- `expire_due(now)` marks open requests with `expires_at <= now` as `EXPIRED`.
- `stats()` returns total and per-state counts plus the median latency in
  seconds from `created_at` to the final human decision for approved/rejected
  requests. Auto-expired requests do not contribute decision latency.

### Audit Hooks and Isolation

Audit listeners receive an immutable, secret-free `ApprovalAuditEvent` with
event types `created`, `decision`, `decided`, `expired`, `escalated`, and
additional operational events `cancelled` and `reminded`.

- Listeners are invoked outside the service lock.
- Listener exceptions are isolated: one failing listener does not block other
  listeners or roll back the approval mutation.
- Listeners may be passed at construction (`audit_hook` / `audit_hooks`) or
  registered with `add_audit_listener`.
- Event details omit payload summaries, comments, and authorization data.

## Escalation and Reminders

`EscalationPolicy` controls timing and terminal expiry behavior:

| Field | Default | Meaning |
| --- | --- | --- |
| `remind_after` | 1 hour | Delay before the first reminder |
| `escalate_after` | 4 hours | Delay before escalation (and between escalation levels) |
| `escalate_to_groups` | empty | Groups added to the request's effective approvers |
| `max_escalations` | 1 | Maximum escalation levels |
| `expiry_action` | `AUTO_REJECT` | `AUTO_REJECT`, `AUTO_APPROVE`, or `LEAVE` |
| `backoff_multiplier` | 2.0 | Reminder interval multiplier (must be `>= 1.0`) |
| `max_reminder_interval` | 24 hours or `remind_after` | Cap for reminder intervals |
| `max_reminders` | 10 | Maximum reminders per request |

Reminder intervals double and are capped. For `remind_after=1h`, multiplier
`2`, and cap `4h`, reminder due times are `+1h`, `+3h`, `+7h`, `+11h`, and
`+15h`, measured from the anchor. The anchor is `created_at` until an
escalation occurs; after escalation, reminders are anchored to the latest
escalation timestamp.

`EscalationEngine.scan(now)` is pure: it never mutates requests. For each open
request it returns at most one action using this priority:

1. `EXPIRE` when `now >= expires_at` and policy is not `LEAVE`.
2. `ESCALATE` when the escalation delay has elapsed, target groups exist, and
   `max_escalations` has not been reached.
3. `REMIND` when the next capped-backoff reminder is due.

Terminal requests are ignored. Expiry actions map to `REJECTED` for
`AUTO_REJECT` and `APPROVED` for `AUTO_APPROVE`; `LEAVE` produces no action.

`EscalationEngine.apply(actions, notifier, now=...)` validates optimistic
versions, updates requests, increments versions, emits `escalated`/`expired`
audit events, and records `reminder_history` or `escalation_history` plus
`escalated_to_groups`. The notifier is invoked once per applied action. A stale
action raises `ApprovalVersionConflictError` rather than overwriting a newer
request.

## Delegation and Out-of-Office

`Delegate(delegator, delegate, starts_at, ends_at, tenant_id, workflow_id,
enabled)` defines an effective-approver replacement. Windows are
start-inclusive and end-exclusive; omitted bounds are open-ended. `tenant_id`
and `workflow_id` are optional scope filters.

`OutOfOffice(user_id, delegate, starts_at, ends_at, tenant_id, workflow_id)`
requires both window bounds and takes precedence over `Delegate` rules for the
same user.

`DelegationResolver` is thread-safe and resolves:

- no active rule to `None`;
- active OOO windows first, then active delegate rules (latest added wins);
- chained delegation to the final distinct approver, terminating safely on
  cycles;
- effective approver lists with order preserved and duplicates removed.

When supplied to `ApprovalService` as `delegation_resolver`, effective direct
approvers are recalculated against the current time and request/tenant/workflow
scope. During an active delegation window the delegate is authorized and the
original approver is not. Delegation applies to named user approvers; group
membership remains governed by `membership_resolver`.

## Security Notes

- **No secret persistence:** payload summaries redact secret-like keys
  (`password`, `secret`, `token`, `api_key`, `authorization`, `cookie`,
  `credential`, private/access keys, session IDs) to `"[REDACTED]"` before
  storage. Audit metadata never includes payloads, comments, or membership
  details.
- **Bounded records:** identifiers, text, comments, channels, payload values,
  collections, nesting depth, serialized payload size, histories, and policy
  counts all have explicit bounds.
- **Fail closed:** missing membership resolvers deny group authorization;
  resolver failures deny authorization; missing delegation data falls back to
  named approvers; no implicit wildcard approvers exist.
- **Separation of duties:** enabled by default and enforced at request
  construction; disabling it must be explicit.
- **Concurrency:** mutable state is lock-protected; immutable snapshots are
  returned; optimistic versions prevent stale updates and stale escalation
  actions.
- **Operational scope:** the service is an in-memory reference implementation.
  Multi-process deployments should persist immutable events and snapshots with
  equivalent transactional/version guarantees and encryption at rest. Raw
  payload data should never be sent to audit or notification sinks unless
  separately authorized and redacted.

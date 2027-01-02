# Alerts

`flowforge.alerts` is a dependency-free, general-purpose alert lifecycle
package. It is intentionally separate from `flowforge.slo` burn-rate alerting:
the SLO package evaluates error budgets and burn-rate rules, while this package
manages alert identity, deduplication, lifecycle transitions, routing,
silences, inhibition, grouping, and notification delivery.

All public models are immutable snapshots, all inputs are validated with
structured errors, and all scheduling decisions are pure computations driven by
an injectable clock or an explicit `now` argument.

```python
from datetime import datetime, timedelta, timezone
from flowforge.alerts import Alert, AlertManager

now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
manager = AlertManager(clock=lambda: now)
alert = manager.receive(
    Alert(
        labels={"alertname": "HighCPU", "service": "checkout", "env": "prod"},
        severity="critical",
        starts_at=now,
        annotations={"summary": "CPU above 95%"},
    )
)
manager.ack(alert.fingerprint, "investigating", actor="alice", now=now)
```

## Modules and Exports

The package is split into focused modules and re-exported from
`flowforge.alerts`:

| Module | Responsibility |
| --- | --- |
| `errors.py` | Structured exception hierarchy with stable `code` values. |
| `models.py` | `Alert`, `Acknowledgement`, enums, fingerprints, clocks, and validation helpers. |
| `manager.py` | `AlertManager` lifecycle store, deduplication, ack/resolve, expiry, and queries. |
| `routing.py` | `LabelMatcher`, `Route`, `Routing`, nested trees, and `continue` semantics. |
| `silences.py` | `Silence`, `SilenceManager`, time windows, creation, expiry, deletion, and suppression. |
| `inhibition.py` | `InhibitionRule` and `Inhibition` source/target matching with equal labels. |
| `grouping.py` | `AlertGroup`, `Grouping`, and pure `group_wait`/`group_interval`/`repeat_interval` scheduling. |
| `notify.py` | `Notifier`, `InMemoryNotifier`, notification dedupe, retry policy, and dispatcher. |

The package root exports all public classes, aliases, and helpers through
`__all__`.

## Alert Model

`Alert` is a frozen dataclass with `MappingProxyType` labels and annotations.
Attempting to mutate the alert or its mappings raises `FrozenInstanceError` or
`TypeError`.

### Fingerprint

The fingerprint is a deterministic SHA-256 hex digest of the canonical,
key-sorted JSON representation of `labels`:

```python
from flowforge.alerts import compute_fingerprint

first = compute_fingerprint({"service": "api", "env": "prod"})
second = compute_fingerprint({"env": "prod", "service": "api"})
assert first == second
```

Label insertion order, Unicode content, and empty label values are all stable.
An explicit `fingerprint` may be passed to `Alert`, but it must equal the value
derived from `labels`; a mismatch raises `AlertValidationError`.

Aliases `fingerprint_from_labels` and `alert_fingerprint` refer to
`compute_fingerprint`.

### Fields and States

- `labels`: required non-empty mapping of label names to string values.
- `severity`: `critical`, `error`, `warning`, `info`, or `debug` (default
  `warning`). `AlertSeverity.rank` orders severities from 4 (`critical`) to 0
  (`debug`).
- `status`: `firing`, `resolved`, or `acknowledged` (default `firing`).
- `starts_at`: timezone-aware UTC timestamp; naive datetimes are interpreted as
  UTC and `None` defaults to the current UTC time.
- `ends_at`: optional UTC timestamp and scheduled resolution/end time; it must
  not precede `starts_at`.
- `annotations`: optional string mapping.
- `generator_url`: optional source URL.
- `acknowledged_at`, `acknowledged_by`, `ack_note`: acknowledgement metadata.

`AlertStatus` is also exported as `AlertState` and `Status`; `AlertSeverity` is
also exported as `Severity`. `Alert.is_active` is true for both firing and
acknowledged alerts, while `Alert.is_firing` is true only for the literal
`firing` state. `is_acknowledged` and `is_resolved` expose the other states.

`Alert.with_status(...)` returns a validated copy with lifecycle fields
replaced. `Alert.to_dict()` / `Alert.from_dict()` and `to_json()` /
`from_json()` round-trip all fields using stable UTC ISO-8601 timestamps.

## AlertManager

`AlertManager` is a thread-safe in-memory lifecycle store keyed by fingerprint.
It accepts `Alert` instances or `to_dict()`-compatible mappings. `receive`,
`ingest`, `process`, `add`, and `upsert` are aliases.

### Deduplication and Merging

Receiving the same fingerprint updates the existing alert instead of creating a
second entry:

- Annotations are merged; incoming keys override existing keys.
- Incoming severity and `generator_url` update the stored values.
- For active duplicates, the earliest `starts_at` is retained.
- Incoming `resolved` transitions the alert to `resolved`, using the supplied
  `ends_at` or the manager's current time.
- A duplicate `firing` alert preserves an existing acknowledgement, note, and
  actor so acknowledgement is not lost while the incident remains active.
- A resolved alert that fires again starts a new episode with the incoming
  `starts_at` and cleared acknowledgement metadata.

### Acknowledge, Resolve, and History

`ack(fingerprint, note=None, *, actor=None, acknowledged_by=None, by=None, now=None)`
moves a firing alert to `acknowledged`, records `acknowledged_at`, and stores
the optional actor and note. Repeating `ack` with new metadata updates the note
or actor while preserving the original acknowledgement timestamp; repeating
with no new metadata is idempotent. Acknowledging a resolved alert raises
`AlertStateError`. Unknown fingerprints raise `AlertNotFoundError`.

`ack_history(fingerprint)` returns immutable `Acknowledgement` records.

`resolve(fingerprint, *, now=None, ends_at=None)` marks an active alert
resolved, preserves acknowledgement metadata, and is idempotent for an already
resolved alert. `ends_at` cannot precede `starts_at`.

### Expiration

An active alert with `ends_at <= now` is automatically transitioned to
`resolved` by `expire()`, `get()`, `query()`, and `receive()`. `expire_due` and
`tick` alias `expire`. The scheduled `ends_at` is preserved as the resolution
timestamp.

`AlertManager` accepts one optional relative expiry policy via `expiry`,
`resolve_after`, `default_ttl`, or `ttl` (numeric values are seconds). When an
active alert without an explicit `ends_at` is received, its end is set to
`starts_at + expiry`. Supplying more than one alias raises
`AlertValidationError`.

### Queries

`query()` and its aliases `list()` / `all()` return `list[Alert]` sorted by
`(starts_at, fingerprint)`; `order` accepts `asc`/`ascending` or
`desc`/`descending`.

Filters:

- `status`, `severity`: a value or iterable of values; strings are coerced.
- `labels`: mapping of exact label values that must all match.
- `matchers`: matcher collection (`LabelMatcher`, tuples, or mappings).
- `fingerprint`: exact fingerprint match.
- `active_only=True`: exclude resolved alerts.
- `include_resolved=False`: exclude resolved alerts unless an explicit status
  filter was supplied.
- `starts_after` / `since`, `starts_before` / `until`: inclusive start bounds.
- `ends_after`, `ends_before`: inclusive end bounds; alerts without `ends_at`
  are excluded when an end bound is supplied.
- `limit`, `offset`: non-negative pagination values.

Convenience helpers are `active()`, `firing()`, `resolved()`,
`acknowledged()`, `get()`, `get_by_labels()`, `find()`, `remove()`, `clear()`,
`stats()`, `__len__`, and `__contains__`.

## Label Matchers

`LabelMatcher(name, value, operator="=")` supports:

| Operator | Meaning |
| --- | --- |
| `=` | Exact equality. |
| `!=` | Inequality. |
| `=~` | Regular-expression match using Python `re.fullmatch`. |
| `!~` | Negated full regular-expression match. |

Aliases such as `eq`, `ne`, `re`, `regex`, `not_regex`, `==`, and `<>` are
accepted. Class helpers are `LabelMatcher.equal`, `not_equal`, `regex`, and
`not_regex`. Invalid regular expressions raise `AlertMatcherError`.

Missing labels are treated as the empty string for matching, matching
Prometheus-style behavior. Because regexes are fully anchored, use patterns
such as `api.*` for prefix matching.

`coerce_matchers()` accepts a single matcher, a mapping (all exact matchers), a
2/3-item tuple, or an iterable of matchers/tuples.

## Routing

`Route(receiver, matchers=(), routes=(), continue_matching=False)` forms an
immutable tree. `continue_` and the `continue` key (through `**{"continue": True}`)
are accepted aliases for `continue_matching`. Routes can be serialized with
`to_dict()` / `from_dict()`.

`Routing(root)` evaluates a tree; `Routing(routes=[...])` evaluates top-level
routes without a synthetic root, and `Routing(receiver="default", routes=[...])`
constructs a root. `Router` is an alias.

Evaluation follows Alertmanager-style precedence:

1. A route matches when all of its matchers match.
2. A matching route descends into matching children. If at least one child
   matches, the child receivers are used and the parent receiver is not.
3. If no child matches, the matched route's own receiver is used.
4. At each sibling level, matching stops after a matched route unless that
   route sets `continue_matching=True`. `continue` controls only siblings at
   that level and is not inherited by children.
5. Duplicate receiver names are removed while preserving first-seen order.

`route()` / `route_alert()` / `receivers()` / `match()` / `__call__()` return
`list[str]`; `match_details()` returns ordered `RouteMatch` objects and
`matched_routes()` returns the selected leaf routes.

## Silences

`Silence(matchers, starts_at, ends_at, *, id=None, created_by=None, comment=None)`
is an immutable label-based silence with a half-open window
`[starts_at, ends_at)`. At least one matcher is required and `ends_at` must be
strictly later than `starts_at`.

`SilenceManager(clock=...)` stores silences in memory:

- `create(matchers, starts_at=None, ends_at=None, *, id=None, silence_id=None,
  created_by=None, comment=None, duration=None, ttl=None, now=None)` creates a
  silence. Supply either `ends_at` or `duration`/`ttl`.
- `add(silence)` registers a pre-built silence; duplicate IDs raise
  `SilenceExistsError`.
- `get(id)` raises `SilenceNotFoundError`; `find(id)` returns `None` when
  absent.
- `delete(id)` / `remove(id)` return whether an entry was removed.
- `expire(now=None)` / `expire_due(now=None)` remove and return expired
  silences.
- `active(now=None)`, `matching(alert_or_labels, now=None)`,
  `is_silenced(...)`, and `suppresses(...)` evaluate active windows only.
- `list(...)` filters pending, active, and expired entries.

`Silence.status_at(now)` returns `pending`, `active`, or `expired`.
`Silences` is an alias for `SilenceManager`. Expired and pending silences never
suppress notifications; no explicit purge is required for correctness.

## Inhibition

`InhibitionRule(source_matchers, target_matchers, equal_labels=())` describes a
suppression rule. A source must be in the literal `firing` state by default;
pass `include_acknowledged=True` to `Inhibition` to treat acknowledged sources
as active firing sources as well.

Both source and target matchers must match, and every equal label present on
the source must have the same value on the target. Equal labels absent from the
source are ignored; a label present on the source but missing on the target
does not match.

`Inhibition` accepts either a rule/iterable of rules or inline
`source_matchers`, `target_matchers`, and `equal_labels`. It provides
`add_rule`, `remove_rule`, `clear`, `matching_rules`, `inhibited_by`,
`is_inhibited`, `suppressed`, and `filter_alerts`. Self-inhibition is excluded
by default (by object identity and fingerprint), and resolved targets are not
reported as inhibited. `InhibitionManager` and `Inhibitor` are aliases.

## Grouping and Scheduling

`Grouping(group_by=("alertname",), group_wait=30s, group_interval=5m,
repeat_interval=4h, *, clock=None)` groups alerts by the values of the selected
labels. Missing labels use the empty string. `group_by` accepts an iterable or
a comma-separated string; duplicate label names are removed. Durations accept
`timedelta` or numeric seconds.

`group_key(alert)` returns a `GroupKey` tuple of label values in `group_by`
order. `group_alerts(alerts)` is a pure partition helper preserving input
order.

Each group tracks:

- `first_seen`, `last_seen`, and its current alerts;
- `last_notified_at` and the alert snapshot sent in the last notification;
- `next_notify_at` and whether a notification is pending.

Scheduling rules:

- Before the first notification, the due time is
  `first_seen + group_wait`.
- After a notification, if any alert was added or changed, the due time is
  `last_notified_at + group_interval`.
- After a notification, if the group is unchanged, the due time is
  `last_notified_at + repeat_interval`.

`ingest()` (aliases `add`, `record`, `observe`, `schedule`) updates a group.
`due_groups()` / `due()` are pure snapshots and do not mutate notification
state. `notify_due(now=...)` returns due groups and marks them notified at
`now`. `mark_notified(key, now=...)` updates one group explicitly. `get`,
`remove_group`, `groups`, `pending_groups`, `next_due`,
`next_notification_at`, `is_due`, and `clear` complete the scheduler API.

`compute_next_notification(...)` / `next_notification_time(...)` exposes the
same schedule math as a standalone pure function without any clock or mutable
state.

## Notifications

`Notification(receiver, alerts, group_key=None, reason="firing",
created_at=None, metadata=None)` is an immutable notification snapshot. Its
`dedupe_key` is a deterministic SHA-256 over receiver, reason, group key, and
the sorted alert fingerprints/status/severity/timestamps/annotations.

`Notifier` is a runtime-checkable protocol with `send(notification) -> None`.
`InMemoryNotifier` is thread-safe and records delivered notifications through
`notifications` / `sent` (lists), `records` (tuple), `last`, `count`,
`by_receiver()`, `clear()`, and iteration.

### Deduplication

`NotificationDeduplicator(window=5m, *, clock=None, max_entries=10000)` tracks
the last send time for each notification key. A notification is a duplicate
while `now - last_sent < window`; at exactly the window boundary it may be sent
again. It provides `is_duplicate`, `should_send`, `mark_sent` / `record`,
`accept`, `prune`, `forget`, and `clear`. `NotificationDeduper` is an alias.

### Retry Backoff

`RetryPolicy(max_attempts=3, base_delay=1s, factor=2.0, max_delay=5m)` computes
exponential, capped delays:

```text
delay(attempt) = min(base_delay * factor ** (attempt - 1), max_delay)
```

`delay_for(attempt)`, `should_retry(attempt)`, and `next_retry_at(attempt, now)`
are pure calculations. The standalone `retry_backoff(...)` /
`compute_backoff(...)` / `backoff_delay(...)` helper exposes the same formula.

### Dispatch

`NotificationDispatcher(notifier, *, deduplicator=None, retry_policy=None,
clock=None, dedupe_window=5m, dedupe=True)` combines both features. `dispatch`
returns a `DispatchResult` containing delivery status, attempt count, computed
retry delays, next retry timestamp on final failure, and the last error.
Retries are attempted immediately without sleeping, so scheduling actual retry
waits remains under the caller's control. Successful deliveries are marked in
the deduplicator; failed deliveries are not, allowing a later dispatch to
retry. `dispatch_many`, `notify(receiver, alerts, ...)`, and `send` provide
convenience entry points.

## Structured Errors

All package errors derive from `AlertsError` (and therefore
`FlowForgeError`) and implement `to_dict()` with `code`, `message`, and
`details`:

- `AlertValidationError`, `AlertMatcherError`, `AlertRoutingError`,
  `AlertSilenceError`, `AlertInhibitionError`, `AlertGroupingError`
- `AlertNotFoundError`, `AlertStateError`, `SilenceNotFoundError`,
  `SilenceExistsError`, `AlertGroupNotFoundError`
- `AlertNotificationError`

Input validation rejects control characters, malformed timestamps, negative or
infinite durations, invalid enum values, mismatched fingerprints, and invalid
matcher regular expressions before any state is mutated.

## In-Memory Scope and Concurrency

`AlertManager`, `SilenceManager`, `InMemoryNotifier`, and
`NotificationDeduplicator` use re-entrant locks for safe concurrent access.
`Routing`, `Inhibition`, and `Grouping` are pure or explicitly stateful
in-memory helpers intended to be composed by the caller. No external storage,
network I/O, or third-party dependency is used; persistence and outbound
delivery are integration concerns supplied by the application.

# FlowForge Transactional Outbox

`flowforge.outbox` is a dependency-free transactional outbox for FlowForge v0.7.
It separates durable event capture from delivery, provides at-least-once lease
publishing, and leaves duplicate suppression to an explicit consumer dedupe
cache. All state is thread-safe and clock/RNG injectable for deterministic
testing.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Typed `FlowForgeError` subclasses with stable error codes |
| `models.py` | `OutboxMessage`, `OutboxState`, JSON/payload validation, clocks, stats |
| `store.py` | `OutboxStore` protocol and thread-safe `InMemoryOutboxStore` |
| `dispatcher.py` | `Publisher`, `InMemoryPublisher`, dispatcher, metrics, consumer dedupe |
| `__init__.py` | Public package exports |

The implementation uses only the Python 3.12 standard library.

## Messages and Validation

`OutboxMessage` is an immutable value object containing:

- Identity: `message_id`, `aggregate_type`, `aggregate_id`, and `event_type`.
- Event data: a JSON-compatible `payload` dict and string `headers` mapping.
- Timing: `created_at` and `available_at`, normalized to timezone-aware UTC.
  Naive datetimes are interpreted as UTC. `available_at` cannot precede
  `created_at`.
- Delivery state: `attempts`, `max_attempts`, `state`, `claimed_by`,
  `claim_expires_at`, `fencing_token`, `last_error`, and `delivered_at`.
- Routing: optional `idempotency_key` and `partition_key`.

Payloads are deep-copied on validation and limited to **64 KiB** of canonical
JSON (`MAX_PAYLOAD_BYTES`), 16 levels of nesting (`MAX_PAYLOAD_DEPTH`), and
finite JSON values with string object keys. Circular references are rejected.
Headers are limited to 64 entries, 2,048 characters per value, and 16 KiB of
serialized data; CR/LF characters are rejected.

Core identifiers are non-empty printable strings up to 255 characters. Error
text is capped at 4,000 characters. `to_dict()` and `from_dict()` provide a
stable JSON representation, while `clone()` returns an independent deep copy.

## State Machine

`OutboxState` has four values:

| State | Meaning |
| --- | --- |
| `pending` | Available for claim once `available_at <= now` |
| `claimed` | Leased to a worker with a non-expired `claim_expires_at` |
| `delivered` | Acknowledged after successful publication |
| `dead` | Exhausted retry budget or expired after its final attempt |

Claiming increments both `attempts` and `fencing_token` and assigns the worker
and lease expiry. Every acknowledgement or failure transition must present the
current fencing token; stale tokens, wrong workers, expired leases, and wrong
states are rejected. An expired lease is reclaimed automatically by the next
`claim_batch()` or explicitly with `reclaim_expired()`. Reclaim moves a message
back to `pending`, or directly to `dead` when its attempt budget is exhausted.
The fencing token advances again on the next claim, fencing out the former
holder.

`mark_delivered()` records `delivered_at` and clears claim fields and
`last_error`. `mark_failed()` records the error and either returns the message
to `pending` with a new availability time or transitions it to `dead` when the
effective attempt limit is reached. The effective limit is the lower of the
message's `max_attempts` and an optional dispatcher-wide `max_attempts` cap.

`reschedule()` updates a pending message or releases a currently fenced claimed
message back to pending at a future time. `requeue()` returns a dead-lettered
message to pending, resets attempts by default, and clears the previous error.
`purge_delivered()` deletes only `delivered` rows strictly older than its cutoff
and releases their idempotency keys.

## In-Memory Store

`InMemoryOutboxStore` implements the `OutboxStore` protocol behind a reentrant
lock. Its constructor accepts:

- `clock`: callable returning `datetime` or object exposing `now()`.
- `ordered_partitions`: default per-partition ordering mode.
- `id_factory`: optional callable used when `append()` omits `message_id`.

Messages can be appended either as an `OutboxMessage` or as
`append(aggregate_type=..., aggregate_id=..., event_type=..., payload=...)`
arguments, in which case `created_at` and `available_at` use the store clock.

### Idempotent Append

When `idempotency_key` is present:

- Repeating the same key with the same logical content returns the original
  stored message, even if the caller generated a different `message_id` or
  timestamp. Logical content covers aggregate, event type, payload, headers,
  and partition key.
- Reusing the key for different content raises
  `OutboxIdempotencyConflictError` without modifying the store.
- Reusing a `message_id` for different content raises
  `OutboxDuplicateMessageError`.

Messages without an idempotency key are not cross-deduplicated.

### Claiming and Ordering

`claim_batch(worker_id, limit, lease_seconds, *, ordered_partitions=None,
max_attempts=None)` first reclaims expired leases, then claims the earliest
available pending messages ordered by `(available_at, created_at, append
order)`. Active claims are skipped. The returned messages are safe clones with
incremented attempts and fencing tokens.

When partition ordering is enabled (on the store, per claim, or through the
dispatcher), messages with the same non-null `partition_key` are considered in
append order. Only the head of each partition—the earliest non-terminal
(`pending` or `claimed`) message—may be claimed. An unavailable or actively
claimed head blocks later messages in that partition. A delivered or dead head
no longer blocks the partition. Unpartitioned messages remain independent.

### Dead Letters, Stats, and Snapshots

`list_dead_letters()` (alias `dead_letters()`) supports `aggregate_type`,
`event_type`, `limit`, and `offset` filters in deterministic creation order.
`stats(now=None)` returns `OutboxStats` with `pending`, `claimed`, `delivered`,
`dead`, `total`, `oldest_pending_at`, and `oldest_pending_age_seconds`, where
pending age is measured from `created_at`.

`export_snapshot()` returns deterministic JSON:

```json
{
  "format": "flowforge.outbox.snapshot",
  "version": 1,
  "messages": []
}
```

Each entry is an `OutboxMessage.to_dict()` record, including claim state and
fencing tokens, in append order. `import_snapshot(data, replace=True)` accepts
JSON text, UTF-8 bytes, or a mapping. It validates the complete envelope,
messages, duplicate IDs, and duplicate idempotency keys before atomically
replacing or merging store state. A failed import leaves the store unchanged.

## Dispatcher and Publisher

`Publisher` is a protocol with one method, `publish(message) -> None`. A
successful return acknowledges publication; an exception signals failure.

`InMemoryPublisher` records deep copies of successful publications and supports
deterministic failure injection:

- `fail_next(count=1)` or constructor `fail_next=count`: fail the next `count`
  publish calls.
- `fail_event_type(*event_types)`, constructor `fail_event_types=[...]`, or the
  mutable `fail_event_types` set: fail matching event types until cleared.
- `clear_failures()` clears both modes; `clear_fail_event_types()` clears only
  event-type failures.
- `error_factory(message)` may provide a custom exception. Otherwise failures
  raise `PublisherError`, a `RuntimeError` subclass.

`OutboxDispatcherConfig` controls:

| Field | Default | Meaning |
| --- | --- | --- |
| `batch_size` | `100` | Maximum claims per `run_once()` |
| `lease_seconds` | `30.0` | Worker claim lease duration |
| `max_attempts` | `5` | Dispatcher-wide attempt cap |
| `backoff_base_seconds` | `1.0` | Initial exponential backoff cap |
| `backoff_max_seconds` | `300.0` | Maximum backoff cap |
| `ordered_partitions` | `False` | Enforce head-of-partition claims |

Short property aliases `lease`, `backoff_base`, and `backoff_max` are available.
`OutboxConfig` aliases the config class. The dispatcher constructor also accepts
individual overrides and the short keyword aliases `lease`, `backoff_base`, and
`backoff_max`.

`OutboxDispatcher.run_once()` performs one complete cycle:

1. Claim a batch with the configured lease, attempt cap, and ordering.
2. Publish each message in claim order.
3. On successful publication, call `mark_delivered()` with the claim's fencing
   token.
4. On publisher failure, compute full-jitter exponential backoff, call
   `mark_failed()`, and let the store either schedule a retry or dead-letter it.
5. Isolate per-message failures so the rest of the batch continues.

For failed attempt number `n`, the exponential cap is
`min(backoff_max, backoff_base * 2 ** (n - 1))` and the delay is drawn uniformly
from `[0, cap]`. The RNG is injectable as an object with `uniform()` or
`random()`, or as a callable returning a fraction in `[0, 1]`.

An acknowledgement can fail after a successful publication—for example because
the clock advanced beyond the lease. The dispatcher records an `ack_failure`,
does not fabricate a failure acknowledgement, and allows lease expiry reclaim to
redeliver the message on a later run. This is the source of at-least-once
semantics.

### Results, Metrics, and Event Callbacks

`run_once()` returns a `DispatchResult` with `claimed`, `published`,
`delivered`, `publish_failures` (alias `failed`), `retried`, `dead_lettered`,
and `ack_failures`. `metrics()` returns an immutable `OutboxMetrics` snapshot
with the same counters plus cumulative `runs` and `callback_errors`.
`reset_metrics()` zeroes cumulative counters.

Callbacks registered via `on_event`/`event_callback` or
`add_event_callback(callback)` receive `(event_name, details_dict)`. Events are:

- `batch_claimed` — claim count
- `delivered` — message successfully published and acknowledged
- `failed` — publish failed and a retry was scheduled
- `dead_lettered` — publish failed and the message became dead
- `ack_failed` — publication or failure acknowledgement could not be recorded

Callback exceptions are caught independently, increment `callback_errors`, and
never interrupt publishing or prevent later callbacks from running. Callbacks
are invoked outside store and callback-registry locks.

## Consumer Deduplication

`ConsumerDedupe(ttl_seconds, clock=None)` provides a thread-safe TTL cache for
at-least-once consumers:

```python
dedupe = ConsumerDedupe(300, clock=clock)
key = ConsumerDedupe.key_for(message)  # idempotency_key or message_id
if dedupe.check_and_mark(key):
    handle(message)  # first occurrence within the TTL
```

`check_and_mark()` returns `True` and records the key when it is absent or
expired, and `False` when the key is still live. It accepts a per-call
`ttl_seconds` override. `contains()` checks without writing, `forget()` removes
one key, `prune()` removes expired keys, and `clear()` empties the cache. The
TTL boundary is exclusive: a mark expiring exactly at `now` is expired.

## Determinism and Concurrency

All store mutations, publisher recordings, dispatcher metrics, callback
registration, and consumer dedupe operations are synchronized. Concurrent
idempotent appends create one record; concurrent claims of the same message
produce one winner; concurrent consumer checks produce one `True` result.

Inject a shared clock into the store, dispatcher, and `ConsumerDedupe` so lease
expiry, availability, pending age, dedupe TTLs, and callback timestamps use one
time domain. Inject a recording RNG into the dispatcher to make retry delays
exact in tests.

## Minimal Example

```python
from datetime import datetime, timedelta, timezone

from flowforge.outbox import (
    InMemoryOutboxStore,
    InMemoryPublisher,
    OutboxDispatcher,
    OutboxDispatcherConfig,
)

now = datetime(2026, 1, 1, tzinfo=timezone.utc)
clock = lambda: now
store = InMemoryOutboxStore(clock=clock)
publisher = InMemoryPublisher()
store.append(
    aggregate_type="order",
    aggregate_id="42",
    event_type="order.created",
    payload={"order_id": 42},
    idempotency_key="order-42-created",
    partition_key="order-42",
    available_at=now + timedelta(seconds=1),
)
dispatcher = OutboxDispatcher(
    store,
    publisher,
    config=OutboxDispatcherConfig(ordered_partitions=True),
    clock=clock,
    worker_id="worker-1",
)
result = dispatcher.run_once()
```

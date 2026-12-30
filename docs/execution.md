# FlowForge Distributed Execution Primitives

FlowForge v0.7 introduces `flowforge.execution`, a dependency-free foundation
for distributing workflow node attempts across workers. The package contains
immutable task envelopes, canonical serialization, and a fenced result store.
It is intentionally transport-agnostic: queues, workers, and databases can use
these primitives without coupling the core domain to a specific broker.

## Design

The package is split into four focused layers:

- **Errors** (`flowforge.execution.errors`) provide typed exceptions with stable
  machine-readable `code` values. Every error inherits from
  `FlowForgeError` so callers can handle execution failures uniformly.
- **Envelopes** (`flowforge.execution.envelope`) describe one task attempt:
  identity, tenant, payload, headers, scheduling priority, retry budget,
  deadline, fencing token, tracing IDs, and schema version. All validation is
  performed in `__post_init__`, so an invalid envelope cannot exist.
- **Serialization** (`flowforge.execution.serialization`) converts envelopes
  to a canonical JSON representation with an embedded SHA-256 checksum and
  optional bounded zlib compression.
- **Results** (`flowforge.execution.results`) defines immutable `TaskResult`
  records and a `ResultStore` protocol with a thread-safe in-memory reference
  implementation using fencing-token compare-and-set writes and TTL expiry.

All public models are frozen dataclasses (or `StrEnum`/`IntEnum` values) and
all collection inputs are deep-copied and validated as JSON-compatible data.
The package uses only the Python 3.12 standard library.

## Envelope Model

A `TaskEnvelope` has the following fields:

| Field | Type | Notes |
| --- | --- | --- |
| `task_id` | `str` | Unique ID for this attempt; non-empty, at most 255 chars |
| `workflow_id` | `str` | Workflow definition ID |
| `run_id` | `str` | Workflow run ID |
| `node_id` | `str` | Node ID within the workflow |
| `tenant_id` | `str \| None` | Optional tenant scope |
| `payload` | `dict` | JSON-compatible mapping, default `{}` |
| `headers` | `dict[str, str]` | Validated header metadata |
| `priority` | `int` / `Priority` | `LOW=0`, `NORMAL=1`, `HIGH=2`, `CRITICAL=3` |
| `attempt` | `int` | 1-based attempt number, `1 <= attempt <= max_attempts` |
| `max_attempts` | `int` | Total attempts allowed, `1..100` |
| `created_at` | `datetime` | Timezone-aware timestamp normalized to UTC |
| `deadline` | `datetime \| None` | Must be strictly later than `created_at` |
| `idempotency_key` | `str` | Deterministic logical task key |
| `fencing_token` | `int` | Monotonic ownership token, `>= 0` |
| `trace_id` / `span_id` | `str \| None` | Optional distributed tracing IDs |
| `schema_version` | `int` | Current version is `1` |
| `checksum` | `str \| None` | Lowercase SHA-256 digest of envelope fields |

### Helpers

- `new_envelope(...)` creates an envelope and derives an idempotency key when
  one is not supplied.
- `make_idempotency_key(workflow_id, run_id, node_id)` hashes the three
  components separated by NUL bytes and returns `task:<sha256>`. The key
  intentionally excludes attempt, task ID, payload, and timestamps, so all
  retries of the same logical node share one key.
- `with_attempt(attempt, task_id=None, created_at=None)` returns a new envelope
  for another attempt. It preserves the idempotency key and recomputes the
  checksum; by default it derives `"<task_id>-attempt-<n>"` when the attempt
  changes. Attempt numbers cannot move backwards or exceed `max_attempts`.
- `next_attempt(base_delay=1.0, multiplier=2.0, max_delay=300.0)` computes an
  exponential backoff hint from `created_at` and returns the next envelope, or
  `None` when `attempt >= max_attempts`.
- `is_expired(now=None)` treats the deadline as inclusive; `remaining_seconds`
  returns a non-negative float or `None` when no deadline exists.
- `ordering_key()` returns `(-priority, deadline_timestamp, created_at,
  task_id)`, so sorting ascending schedules higher priority first, then the
  earliest deadline (no deadline sorts last), then oldest creation time, then
  task ID for deterministic tie-breaking.

## Envelope Wire Format

`serialization.py` uses canonical JSON: object keys are sorted, separators are
compact (`,` and `:`), Unicode is preserved (`ensure_ascii=False`), and
non-finite numbers (`NaN`, `Infinity`, `-Infinity`, and overflowing floats) are
rejected.

The wire object contains every envelope field. Timestamps are emitted as UTC
ISO-8601 strings with a trailing `Z`, for example `2026-01-01T12:00:00Z`.
`deadline`, `tenant_id`, `trace_id`, and `span_id` are present as `null` when
unset. `checksum` is the lowercase SHA-256 hex digest of the canonical JSON of
the document **excluding** the `checksum` field itself.

Encoding and decoding helpers:

- `canonical_json(value)` / `parse_canonical_json(text)`
- `envelope_to_dict(envelope)` / `envelope_from_dict(document)`
- `encode_envelope(envelope)` / `decode_envelope(text)`
- `encode_to_bytes(envelope, compress=False)` / `decode_from_bytes(data)`
- `compute_checksum(envelope)` / `verify_checksum(envelope)`

Decoding rejects duplicate object keys at any nesting depth, rejects non-finite
numbers, validates the checksum with constant-time comparison, enforces the
size limit, and checks `schema_version` before unknown-field validation. A
version greater than the supported version raises
`UnsupportedSchemaVersionError` with `forward=True` to support forward
compatibility diagnostics. Older or non-integer versions raise the same error
with `forward=False`.

### Compression

Compressed byte payloads start with the five-byte magic prefix `FFEZ\x01`,
followed by a zlib stream. Decoding is bounded by both the wire-size limit and
the decompression-size limit. The decompressor consumes at most
`max_decompressed_bytes + 1` bytes at a time and raises
`DecompressionLimitError` as soon as the cap is exceeded, preventing zip-bomb
memory exhaustion. Truncated streams, malformed zlib data, and trailing bytes
after the zlib stream are rejected.

## Fencing and Idempotency Semantics

The result store keys records by `task_id`. Each `TaskResult` carries the
`fencing_token` issued by the worker lease and a `run_id` used for listing.

`InMemoryResultStore.put(result)` implements compare-and-set semantics:

1. Expired records are purged before comparison.
2. If no live record exists, the result is stored with an expiry of
   `now + ttl` and `puts` is incremented.
3. If the supplied token is **lower** than the stored token, the write is
   rejected with `StaleFencingTokenError` and `stale_rejections` increments.
4. If the tokens are **equal** and the complete result is identical, the call
   is idempotent: the stored record is returned, `idempotent_hits` increments,
   and `puts` does not increment.
5. If the tokens are equal but any result field differs, the write is rejected
   with `ResultConflictError` and `conflicts` increments.
6. If the supplied token is **higher**, it replaces the stored record and
   `puts` increments. This fences out an older worker that completed late.

Result equality includes task ID, run ID, status, output, error type/message,
worker ID, fencing token, timestamps, and attempt. The same result written
twice therefore remains idempotent across retries.

TTL expiry is inclusive at `expires_at`. `get`, `list`, `stats`, `len`, and
`purge_expired` remove expired entries before serving data. `purge_expired`
returns the number removed, and `expired_purged` is cumulative. `get` counts
`gets`, `get_hits`, and `get_misses`; `list(run_id, limit=..., offset=...)`
returns live results ordered by `(finished_at, task_id, insertion sequence)`
with stable pagination. `ResultStoreStats.as_dict()` returns an isolated
snapshot of all counters.

## Security Limits and Defaults

The package applies secure defaults at model and codec boundaries:

| Limit | Default |
| --- | --- |
| Identifier / key length | 255 characters |
| Payload size | 1 MiB canonical UTF-8 JSON |
| Header count | 128 |
| Header name length | 128 characters |
| Header value length | 8192 characters |
| Maximum attempts | 100 |
| Maximum envelope wire size | 2 MiB |
| Maximum decompressed envelope size | 2 MiB |
| Result output size | 1 MiB canonical UTF-8 JSON |
| Error type / message length | 128 / 4096 characters |
| Result TTL | 3600 seconds (positive finite duration required) |
| Result pagination limit | 1 to 1000 per page |

Additional hardening:

- IDs, tenant IDs, trace/span IDs, and error fields reject NUL bytes; IDs and
  keys also reject CR/LF.
- Header names must match RFC 7230 token syntax; header values reject CR, LF,
  and NUL to prevent header injection. Header names are unique
  case-insensitively and copied before storage.
- Payloads and outputs are deep-copied, reject non-string mapping keys and
  non-JSON types, and normalize tuples to lists.
- Timestamps must be timezone-aware and are normalized to UTC. Naive timestamps
  are never accepted.
- Checksums use SHA-256 and constant-time comparison; duplicate JSON keys and
  non-finite numbers are rejected before object construction.
- Decompression uses a streaming bounded decoder with both compressed and
  expanded size caps.
- The in-memory store uses an `RLock` around every mutation and read, returns
  cloned snapshots, and validates limits, offsets, IDs, and clock inputs.

## Testing

The v0.7 tests use standard-library `unittest` style and cover validation
edges, checksum tampering, duplicate JSON keys, compression limits and crafted
zip bombs, schema-version handling, fencing CAS, idempotent re-puts, TTL
boundaries, pagination, expiry purging, stats counters, and concurrent writes:

```bash
PYTHONPATH=src python3 -m unittest \
  tests/test_execution_envelope.py \
  tests/test_execution_serialization.py \
  tests/test_execution_results.py
```

## Worker Runtime and Cooperative Cancellation

The worker layer builds on the envelope, result-store, and serialization
primitives without introducing a broker dependency:

- **`flowforge.execution.cancellation`** provides thread-safe cooperative
  cancellation tokens, deadline watchers, child-token propagation, and a
  registry keyed by task and workflow run.
- **`flowforge.execution.worker_runtime`** provides the `TaskSource` protocol,
  an in-memory fenced task source, handler resolution, worker configuration,
  metrics, lifecycle events, and the `WorkerRuntime` execution loop.

### Task Source and Leasing

`TaskSource` is the queue port consumed by workers:

```python
claim(worker_id, max_tasks, visibility_timeout) -> list[TaskEnvelope]
ack(task_id, fencing_token) -> None
nack(task_id, fencing_token, delay, error) -> None
extend_visibility(task_id, fencing_token, seconds) -> None
```

`InMemoryTaskSource` is a thread-safe reference implementation with:

- **Priority ordering**: ready tasks are claimed by `TaskEnvelope.ordering_key()`
  (higher priority first, then earliest deadline, creation time, and task ID).
- **Visibility leases**: a claimed task is invisible until its visibility
  timeout expires. Expired leases return to the ready queue with an incremented
  `fencing_token`, fencing out the previous owner. Acks and nacks with an old
  token raise `StaleFencingTokenError`.
- **Delayed retries**: `nack(..., delay, ...)` schedules the next attempt after
  the delay and increments `attempt`; the delay queue is promoted by the source
  clock, so fake clocks make tests deterministic.
- **Dead-lettering**: when `attempt >= max_attempts`, `nack` moves the task to
  the DLQ. `list_dlq()` returns `DeadLetterEntry` records and
  `requeue_dlq(task_id=None, reset_attempts=True, delay=0.0)` returns matching
  tasks to ready/delayed state.
- **Counters**: `stats()` exposes enqueued, claimed, acked, nacked, scheduled
  retries, dead letters, visibility expirations/extensions, DLQ requeues, and
  ready/delayed/in-flight/DLQ/total sizes.

The source accepts an injectable wall clock and monotonic clock. Its monotonic
clock drives visibility and delayed-task scheduling, so tests can advance time
without sleeping.

### Handler Registry and Worker Configuration

`HandlerRegistry` maps node type/name keys to callables invoked as
`handler(envelope, token) -> output`. One- and zero-argument handlers are also
accepted for convenience. Resolution checks envelope headers (`node_type`,
`node_name`, `handler`), then payload fields with the same names, and finally
`envelope.node_id`. Missing handlers raise `HandlerNotFoundError`.

`WorkerConfig` controls:

| Field | Default | Purpose |
| --- | --- | --- |
| `worker_id` | `"worker"` | Worker identity in results and events |
| `concurrency` | `4` | Maximum in-flight tasks |
| `poll_interval` | `0.1` | Idle poll sleep in seconds |
| `visibility_timeout` | `30.0` | Initial lease duration |
| `heartbeat_interval` | `10.0` | Visibility extension cadence; `0` disables |
| `graceful_shutdown_timeout` | `30.0` | Drain deadline after polling stops |
| `max_tasks_per_poll` | `1` | Maximum tasks claimed per poll |
| `base_backoff`, `backoff_multiplier`, `max_backoff` | `0.5`, `2.0`, `30.0` | Exponential retry backoff |
| `backoff_jitter`, `backoff_seed` | `0.2`, `None` | Bounded multiplicative jitter and seedable RNG |
| `duration_buckets` | `0.005..10.0` | Handler duration histogram bounds |

### Worker Execution Flow

`WorkerRuntime.run_once()` claims up to `max_tasks_per_poll` tasks (bounded by
available concurrency), executes them synchronously to completion on a
`ThreadPoolExecutor`, and returns the number claimed. `run_forever(stop_event)`
repeats polling until the stop event is set, then drains in-flight work for up
to `graceful_shutdown_timeout` before cancelling remaining tasks.

For every claimed envelope the runtime:

1. Skips already-expired envelopes, stores a `TIMED_OUT` result, and acks them.
2. Registers a cancellation token under the envelope's task/run IDs and passes
   it to the handler.
3. Starts a heartbeat thread when `heartbeat_interval > 0`; the thread calls
   `extend_visibility(task_id, fencing_token, visibility_timeout)` until the
   task finishes and is joined cleanly.
4. Resolves and invokes the handler, records its duration, and maps outcomes:
   - success -> store `SUCCEEDED`, ack;
   - cancellation (`CancellationError`, cancelled token, or shutdown timeout) ->
     store `CANCELLED`, ack (no retry);
   - deadline/`TimeoutError` -> store `TIMED_OUT`, ack;
   - failure -> store `FAILED`, nack with bounded exponential backoff and
     seeded jitter (or dead-letter when attempts are exhausted).
5. Removes the task from the cancellation registry and updates metrics.

`WorkerMetrics` is thread-safe and exposes `claimed`, `succeeded`, `failed`,
`retried`, `dead_lettered`, `cancelled`, `timed_out`, the `in_flight` gauge, and
cumulative handler-duration histogram buckets including `+Inf`. `snapshot()`
returns an immutable `WorkerMetricsSnapshot`.

Structured lifecycle events are delivered to hooks registered with
`on_event(...)` or the constructor's `event_hook`. `LifecycleEvent` exposes the
event name, UTC timestamp, worker ID, task/run IDs, and event data. Events
cover worker start/stop, shutdown, claim/start/success/failure/retry/dead-letter,
cancellation, timeout, heartbeat extension/failure, ack/nack failures, and
result-store errors. Hook exceptions are isolated so observability cannot break
task execution.

### Cancellation Semantics

`CancellationToken` is a thread-safe one-way signal:

- `cancel(reason)` transitions once and returns whether this call won; repeated
  cancels are idempotent and preserve the first reason.
- `is_cancelled` / `cancelled`, `reason`, and `wait(timeout)` provide
  non-blocking inspection and event-based waiting.
- `add_callback(callback)` / `register_callback` register callbacks that fire
  at most once, accepting either zero arguments or the token. Registering after
  cancellation invokes the callback immediately.
- `child()` creates a token cancelled when the parent is cancelled, inheriting
  the parent's reason. Cancelling a child never cancels its parent.
- `cancel_at(deadline, clock=..., sleeper=...)` and
  `CancellationToken.with_deadline(...)` schedule automatic cancellation.
  Already-expired deadlines cancel synchronously; future deadlines use a daemon
  watcher. Injecting `clock` and `sleeper` makes this deterministic in tests.
- `raise_if_cancelled(token)` is the cooperative checkpoint helper and raises
  `CancellationError` (`code == "TASK_CANCELLED"`) carrying `reason`.

`CancellationRegistry` tracks active tokens by task ID and run ID. It supports
`register(task_id, run_id, token=None, deadline=None)`, `cancel_task`,
`cancel_run` (all active tasks in a run), `cancel_all`, `cleanup` on completion,
`tasks_for_run`, and `stats()`. The worker runtime registers before dispatch
and cleans up after every terminal outcome.

### Worker Runtime Testing

The worker and cancellation suites use deterministic clocks and injected
events/sleepers, with no long real sleeps:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_execution_worker_runtime \
  tests.test_execution_cancellation
```

## Reliability Controls

`flowforge.execution.reliability` adds retry, budget, circuit-breaker,
bulkhead, and deadline helpers. All stateful controls are thread-safe, and
clocks/RNGs are injectable for deterministic tests.

### RetryPolicy and Backoff

`RetryPolicy` is a frozen dataclass with five strategies:

| Strategy | Delay before the next attempt (1-based `attempt`) |
| --- | --- |
| `FIXED` | `base_delay` |
| `LINEAR` | `base_delay * attempt` |
| `EXPONENTIAL` | `base_delay * multiplier ** (attempt - 1)` |
| `EXPONENTIAL_FULL_JITTER` | uniform random in `[0, exponential_cap]` |
| `DECORRELATED_JITTER` | first retry `base`, later uniform in `[base, min(max_delay, 3 * previous_nominal)]` |

Every strategy is clamped to `max_delay` and, when `max_elapsed` is set, to the
remaining elapsed budget. `next_delay(attempt, elapsed, rng, *, retry_after=...,
now=...)` accepts a seeded `random.Random` and a Retry-After hint. Hints may be
numeric seconds, numeric strings, `timedelta`, or HTTP-date strings parsed
relative to `now`; the hint acts as a floor before caps apply.

`classify_error(error, *, now=...)` classifies failures using:

- exception type names across the exception MRO (`retryable_exception_types`,
  `non_retryable_exception_types`);
- `code` / `error_code` values (`retryable_error_codes`,
  `non_retryable_error_codes`, matched case-insensitively);
- HTTP-like status codes (`status_code`, `status`, `http_status`,
  `response.status_code`, or integer `code`) checked against exact code sets and
  inclusive `(low, high)` ranges such as the defaults `408`, `429`, and
  `500-599`.

The non-retryable denylist always wins over every allowlist. Unknown exceptions
are non-retryable unless `retry_unknown=True`.

`should_retry(attempt, elapsed, error, *, rng=None, now=None)` returns a
`RetryDecision(retry, reason, delay, retry_after, attempt, elapsed,
classification)`. The reason is stable and machine-readable, for example
`max_attempts_exhausted`, `max_elapsed_exceeded`,
`non_retryable_exception_type`, `non_retryable_error_code`,
`non_retryable_status`, `retryable_status`, or `unclassified_error`.

### RetryBudget

`RetryBudget` is a Finagle-style token bucket. It starts with
`min_retries_per_window` tokens, replenishes them continuously over
`window_seconds`, and lets successful calls deposit `percent_can_retry` tokens
each (`deposit()` / `record_success()`). A retry costs one token
(`try_withdraw()` / `try_acquire()` / `withdraw()`). The bucket is bounded by
`max_tokens` (defaulting to twice the minimum allowance) and reports tokens,
withdrawals, denials, successes, and deposit/refill totals through `stats()`.
The clock is injectable; the default is `time.monotonic`.

### CircuitBreaker

`CircuitBreaker` moves between `CLOSED`, `OPEN`, and `HALF_OPEN`:

- In `CLOSED`, outcomes are tracked in a rolling window. The breaker opens when
  failures reach `failure_threshold`, or when `failure_rate_threshold` is met
  with at least `minimum_calls`.
- While `OPEN`, `allow()` and `call()` reject work. `retry_after()` reports the
  remaining reset timeout, and `call()` raises `CircuitOpenError` with
  `retry_after`, `circuit_name`, and `state`.
- After `reset_timeout`, the breaker enters `HALF_OPEN`. Up to
  `half_open_max_calls` probe permits are granted; any failure reopens the
  circuit, while `success_threshold` successes close it and clear the rolling
  window.

`call(func, *args, **kwargs)` records success/failure and re-raises service
exceptions unchanged. An optional `is_failure` predicate decides which
exceptions should trip the breaker; non-failures are recorded as successes.
State-change callbacks are invoked outside the breaker lock and may accept
either `(previous, current)` or a single `CircuitStateChange` event. Callback
exceptions are isolated and counted in the metrics snapshot. `snapshot()`
(aliases `metrics()` / `stats()`) exposes rolling counts, failure rate, lifetime
totals, rejected/ignored counts, probe occupancy, and `retry_after_seconds`.
`trip()` and `reset()` support manual operation.

### Bulkhead

`Bulkhead(capacity, queue_timeout=..., max_queue=..., name=...)` bounds
concurrent work with a condition-variable semaphore:

- `acquire(timeout=...)` returns `False` on queue timeout;
- `try_acquire()` never waits;
- `execute(func, *args, timeout=..., **kwargs)` and the `slot()` context manager
  raise `BulkheadRejectedError` with `reason` (`timeout` or `queue_full`) and
  `retry_after`;
- `release()` raises `BulkheadStateError` if called without a matching acquire.

`stats()` reports current/available slots, waiters, peak occupancy, accepted and
released counts, and separate timeout and queue-full rejection counters.

### TimeoutPolicy

`TimeoutPolicy(per_attempt_timeout=..., overall_timeout=..., safety_margin=...,
min_timeout=..., overall_deadline=..., clock=...)` computes per-attempt
deadlines from an overall deadline:

- `deadline_for_attempt(overall_deadline, *, now=None, ...)` accepts an
  explicit deadline (or uses the configured `overall_deadline`), returns
  `min(now + per_attempt_timeout, overall_deadline)` after applying the safety
  margin, and returns `None` when no viable attempt time remains;
- `attempt_timeout(...)` returns the corresponding seconds or `None`;
- `remaining_seconds(...)` and `is_expired(...)` inspect the overall budget;
- `overall_timeout` can derive the overall deadline from `now` or `started_at`.

Aliases `per_attempt_deadline` and `timeout_for_attempt` are provided.

## Dead-Letter Queue and Replay

`flowforge.execution.deadletter` provides durable-record-oriented models for
failed tasks, poison detection, and safe replay.

### DeadLetterEntry and Failure Records

A `FailureRecord` captures one failed attempt: `attempt`, `error_type`,
`error_message`, `timestamp` (UTC), optional `worker_id` (alias `worker`), and
optional `error_code`. When no fingerprint is supplied, it is derived with
`fingerprint_error()`.

`DeadLetterEntry` contains:

- `entry_id`;
- `envelope`, a deep-copied JSON snapshot dict (passing a `TaskEnvelope` converts
  it with `envelope_to_dict`);
- `failures`, an immutable tuple of `FailureRecord` records (alias
  `failure_history`);
- `first_failed_at` and `last_failed_at`, derived from failure timestamps when
  not supplied;
- `poison_score` in `[0.0, 1.0]`.

Convenience properties expose `task_id`, `workflow_id`, `run_id`, `node_id`,
`tenant_id`, `attempts`, `error_type`, and `error_fingerprint`.
`with_poison_score(score)` returns a validated copy, and `to_dict()` /
`from_dict()` support JSON snapshots.

### Error Fingerprinting

`normalize_error_message(message)` lowercases text, collapses whitespace, and
replaces volatile values with stable placeholders:

- URLs, emails, UUIDs, long hex tokens, and prefixed IDs such as `task-123`,
  `run_42`, or `worker=9f8e7d6c` (`<url>`, `<email>`, `<id>`);
- Unix and Windows filesystem paths (`<path>`);
- decimal and integer numbers (`<n>`).

`fingerprint_error(error_type, error_message)` returns a SHA-256 hex digest of
the normalized type and message. `fingerprint_exception(exc)` applies the same
logic to an exception instance.

### DeadLetterStore

`DeadLetterStore` is a runtime-checkable protocol implemented by thread-safe
`InMemoryDeadLetterStore`:

- `put(entry)` upserts and returns a defensive clone;
- `get(entry_id)` returns a clone or `None`;
- `list(workflow_id=..., tenant_id=..., error_type=..., error_fingerprint=...,
  min_poison_score=..., poison_only=..., limit=..., offset=...,
  oldest_first=...)` filters and paginates newest-first by `last_failed_at` with
  stable entry-ID tie-breaking (`error_type` matches any failure in the entry);
- `delete(entry_id)` returns whether the entry existed;
- `purge_older_than(cutoff)` removes entries whose `last_failed_at` is strictly
  older than a UTC cutoff; `purge(older_than, *, now=...)` also accepts a
  relative duration and uses the store clock when `now` is omitted;
- `stats()` reports totals, total failure records, `by_error_type` and
  `by_fingerprint` (primary/latest error per entry), poison count, oldest/newest
  timestamps, and store counters; `stats_by_error_type()` returns just the
  error-type map.

Filters validate types, pagination is bounded by `MAX_PAGE_LIMIT`, and all
returned entries are clones so callers cannot mutate stored state.

### PoisonDetector

`PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2,
window_seconds=None, clock=None)` assesses entries using normalized error
fingerprints:

- `REPEATED_IDENTICAL` when the same fingerprint repeats at least
  `repeated_failure_threshold` times in one entry;
- `CROSS_TASK` when the same fingerprint appears across at least
  `cross_task_threshold` distinct task IDs in the supplied context;
- `CRASH_LOOP` when both signatures are present;
- `NONE` otherwise.

`assess(entry, context=...)` (aliases `inspect` / `classify`) returns a
`PoisonAssessment` with `poison`, `kind`, normalized `score` (non-poison
entries stay below `0.5`; poison entries are at least `0.75`), counts,
dominant fingerprint, signatures, and a readable reason. `scan(entries)` uses
the whole list as cross-task context; `find_poison(entries)` returns matching
entries; `apply_scores(entries)` returns copies with `poison_score` populated.
When `window_seconds` is set, context entries are limited to that time window
around the injected clock or the entry's timestamp.

### ReplayPlanner

`ReplayPlanner` converts selected entries into an immutable `ReplayPlan` with
safety controls:

- `max_batch_size` caps scheduled entries; extras are recorded as
  `ReplaySkipReason.MAX_BATCH`;
- `rate_limit_per_second` and/or `min_interval_seconds` produce a spaced
  `scheduled_at` schedule (`spacing_seconds = max(min_interval, 1 / rate)`);
- poison entries are skipped by default with `POISON`; `force_poison=True` (at
  planner or `plan()` call time) includes them and marks each item
  `forced_poison`;
- `reset_attempts` resets `attempt` to `1`, and `reset_fencing` resets
  `fencing_token` to `0`; `max_attempts` may override the envelope budget;
- `new_task_ids` assigns deterministic `replay-<entry_id>` task IDs (or uses a
  custom `task_id_generator`), while `preserve_idempotency_key=True` keeps the
  original logical key; setting it to `False` generates a replay-specific key;
- `reset_deadline=True` clears the inherited deadline; when preserving
  deadlines, expired ones cause the entry to be skipped as `INVALID_ENVELOPE`;
- duplicate entry IDs, duplicate task IDs, invalid envelopes, and poison are
  reported in `plan.skipped` with machine-readable reasons.

Replay envelopes are rebuilt as validated `TaskEnvelope` values with a fresh
checksum and `created_at` equal to `scheduled_at`. `plan(..., dry_run=True)` and
`plan.report()` produce a JSON-compatible report with scheduled items,
envelopes, skip details, spacing, and batch settings. `plan_selected(store,
entry_ids)` looks up entries by ID before planning.

### ReplayExecutor

`ReplayExecutor` applies a `ReplayPlan` through a supplied
`enqueue(envelope_dict)` callable:

- every enqueue call receives a deep copy of the validated replay envelope;
- per-item `ReplayOutcome` records status (`ENQUEUED`, `FAILED`, `SKIPPED`, or
  `DRY_RUN`), timestamps, and error type/message/code;
- partial failures continue by default; `stop_on_error=True` marks remaining
  items `SKIPPED` and sets `stopped_early`;
- dry-run plans never invoke the enqueue callable;
- `respect_schedule=True` uses an injectable `sleeper` to honor plan spacing
  deterministically in tests.

`ReplayExecutionReport` exposes counts (`enqueued_count`, `failed_count`,
`not_attempted_count`, `dry_run_count`, `plan_skipped_count`),
`partial_failure`, `all_enqueued`, and `to_dict()`.

### Reliability and Dead-Letter Testing

Both suites use fixed clocks, seeded RNGs, and injected sleepers; they run in
well under a second:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_execution_reliability \
  tests.test_execution_deadletter
```

## Run Lifecycle Management

`flowforge.execution.lifecycle` adds explicit workflow-run and node state
machines, optimistic-concurrency records, and a thread-safe in-memory registry.
All registry timestamps come from an injectable clock, so tests can advance time
without sleeping.

### Run and Node States

`RunState` has the following explicit transition table:

| State | Allowed next states |
| --- | --- |
| `PENDING` | `QUEUED`, `CANCELLED`, `FAILED` |
| `QUEUED` | `RUNNING`, `PAUSED`, `CANCELLED`, `FAILED` |
| `RUNNING` | `PAUSED`, `WAITING_APPROVAL`, `RETRYING`, `SUCCEEDED`, `FAILED`, `CANCELLED`, `TIMED_OUT`, `COMPENSATING` |
| `PAUSED` | `RUNNING`, `CANCELLED`, `FAILED` |
| `WAITING_APPROVAL` | `RUNNING`, `PAUSED`, `FAILED`, `CANCELLED`, `TIMED_OUT` |
| `RETRYING` | `RUNNING`, `FAILED`, `CANCELLED`, `TIMED_OUT` |
| `COMPENSATING` | `COMPENSATED`, `FAILED`, `CANCELLED` |
| `SUCCEEDED`, `FAILED`, `CANCELLED`, `TIMED_OUT`, `COMPENSATED` | none (terminal) |

`NodeState` uses a smaller table: `PENDING -> READY/SKIPPED/CANCELLED`,
`READY -> RUNNING/SKIPPED/CANCELLED`, `RUNNING ->
SUCCEEDED/FAILED/RETRYING/CANCELLED`, and `RETRYING ->
READY/RUNNING/FAILED/CANCELLED`. `SUCCEEDED`, `FAILED`, `SKIPPED`, and
`CANCELLED` are terminal node states with no exits.

Every enum member exposes `is_terminal` and `allowed_transitions`. The tables
are exported as immutable mappings (`RUN_TRANSITIONS` / `NODE_TRANSITIONS`,
with `ALLOWED_RUN_TRANSITIONS` / `ALLOWED_NODE_TRANSITIONS` aliases), and
`RUN_TERMINAL_STATES` / `NODE_TERMINAL_STATES` contain the documented terminal
sets. `StateMachine` is a generic guard over any explicit transition mapping:
`guard(current, target)` raises `InvalidTransitionError` carrying `from_state`,
`to_state`, and `allowed`; `allows()`, `allowed_from()`, and `is_terminal()`
provide non-raising checks. `RUN_STATE_MACHINE` and `NODE_STATE_MACHINE` are
the canonical instances.

### RunRecord and TransitionRecord

`RunRecord` stores `run_id`, `workflow_id`, optional `tenant_id`, `state`,
`created_at`, `updated_at`, `started_at`, `finished_at`, optimistic `version`,
the `history` tuple of `TransitionRecord` values, node counters
(`total_nodes`, `completed_nodes`, `failed_nodes`, `skipped_nodes`), and an
optional `deadline`. Aliases `total`, `completed`, `failed`, and `skipped`
expose the counters directly.

- `transition(target, expected_version=..., actor=..., reason=...,
  metadata=..., timestamp=...)` validates the transition table and optional
  version, increments `version`, appends a `TransitionRecord`, updates
  `updated_at`, sets `started_at` on first entry to `RUNNING`, and sets
  `finished_at` on terminal entry. A stale `expected_version` raises
  `VersionConflictError` (alias `OptimisticConcurrencyError`).
- `pause()`, `resume()`, and `cancel()` are thin guarded helpers.
- `progress_percent` is `(completed + failed + skipped) / total * 100` (or
  `0.0` when there are no nodes); `completion_percent` counts only completed
  nodes. Both are clamped to `[0, 100]`.
- `duration` / `duration_seconds` return elapsed seconds once started (using
  `finished_at` for terminal runs and `updated_at` while active), or `None`
  before start. `duration_at(now)` computes active duration at an explicit
  timestamp.
- `clone()` returns an independent copy. Transition metadata is validated as
  JSON-compatible data and stored as an immutable mapping.

### RunRegistry

`RunRegistry(clock=...)` is a thread-safe in-memory store returning defensive
copies so callers cannot mutate stored records.

- `create(run_id, workflow_id, tenant_id=None, *, state=..., total_nodes=...,
  deadline=...)` creates a run; passing a complete `RunRecord` is also
  supported. Duplicate IDs raise `RunExistsError`.
- `get(run_id)` returns a copy or `None`; `get_version(run_id)` returns the
  current optimistic version. Unknown transitions raise `RunNotFoundError`.
- `list(state=..., tenant_id=..., workflow_id=..., limit=..., offset=...,
  oldest_first=False)` supports single or iterable state filters, bounded
  pagination, and deterministic ordering (newest first by default, with run ID
  tie-breaking).
- `transition(run_id, target, expected_version=..., actor=..., reason=...,
  metadata=..., timestamp=...)` performs compare-and-set under the registry
  lock. Supplying a stale version raises `VersionConflictError` without
  mutation. `bulk_transition(ids_or_mapping, target_state, ...,
  expected_versions=...)` is atomic: every candidate is validated before any
  record is committed.
- `pause()`, `resume()`, and `cancel()` delegate to `transition()`.
- `counts_by_state()` (aliases `counts`, `state_counts`) returns a count for
  every `RunState`, including zeros.
- `stale_runs(older_than, *, states=None, include_terminal=False, now=None)`
  accepts an absolute cutoff datetime or relative duration and returns runs
  whose `updated_at` is at or before the cutoff. Non-terminal runs are selected
  by default; aliases `find_stale_runs` and `list_stale` are provided.
- `add_listener(listener)` / `register_listener` registers callbacks that
  receive an immutable `RunTransitionEvent` with the updated run snapshot,
  previous/next state, version, timestamp, actor, reason, and metadata.
  Listeners run outside the registry lock, may trigger nested transitions, and
  are isolated so one exception does not prevent later listeners from running;
  `listener_error_count` records isolated failures.

## Recovery and Heartbeats

`flowforge.execution.recovery` detects abandoned work and applies safe,
bounded recovery actions.

### Task-Lease View and HeartbeatTracker

A task-lease source implements the runtime-checkable `TaskLeaseView` protocol:

- `list_expired_leases(now)` returns tasks whose leases have expired;
- `list_orphaned_tasks(now)` returns tasks whose worker/process is gone.

Items may be `TaskLeaseIssue` instances or mappings/objects exposing fields such
as `task_id`, `run_id`, `worker_id`, `node_id`, `tenant_id`, `expired_at`,
`deadline`, `heartbeat_at`, `attempt`, and `max_attempts`. A view may
optionally implement `list_live_leases(now)`; when present, the scanner uses it
to avoid declaring a run stuck while it still owns live work.

`HeartbeatTracker(clock=...)` tracks worker and run heartbeats independently:

- `record_worker(id)` / `record_run(id)` (or generic `record(id, kind=...)`)
  store `last_seen`; repeated records update the timestamp;
- `last_seen(id, kind=...)` returns the latest UTC timestamp or `None`;
- `is_alive(id, ttl, kind=..., now=...)` treats the heartbeat as alive only
  while its age is strictly less than `ttl`;
- `list_stale(ttl, kind=..., now=...)` returns stale `HeartbeatRecord` values
  ordered oldest-first;
- `prune(ttl_or_cutoff, kind=..., now=...)` (keyword alias `older_than`)
  removes records at or beyond the TTL/cutoff and returns the removed count.

`remove()`, `clear()`, `snapshot()`, and `len(tracker)` support inspection and
cleanup. Worker and run heartbeats share an identifier space only when no
`kind` filter is supplied; specifying a kind always scopes the lookup.

### RecoveryPolicy, Plan, and Actions

`RecoveryPolicy` (alias `RecoveryPolicies`) controls scanner behavior:

- `stuck_run_threshold` (default `300s`) is the minimum no-update age for a
  run to be considered stuck;
- `lease_grace` (default `0s`) delays action on expired leases until the grace
  window has elapsed;
- `max_recovery_attempts` (default `3`) is tracked per run by the scanner;
  once a run reaches the limit, the next scan escalates it to `MARK_FAILED`
  with reason `max_recovery_attempts_exceeded`;
- `deadline_handling` (`MARK_TIMED_OUT` default, `MARK_FAILED`, `COMPENSATE`,
  or `IGNORE`) controls overdue non-terminal runs; `RETRYING` runs past their
  deadline always produce `MARK_TIMED_OUT` unless handling is `IGNORE`;
- `exclude_paused` and `exclude_waiting_approval` default to `True`, excluding
  those runs from automatic recovery; disabling exclusion allows stale paused
  or waiting runs to receive `RESUME_RUN`;
- `max_actions_per_scan` and `per_tenant_cap` bound plan size and per-tenant
  work; dropped actions are reflected by `plan.truncated` and
  `plan.dropped_count`;
- `stuck_run_action` selects `MARK_FAILED` (default), `MARK_TIMED_OUT`, or
  `COMPENSATE` for stuck `RUNNING` runs; `compensating_stuck_action` selects
  the escalation (`MARK_FAILED` default or `MARK_TIMED_OUT`) for stuck
  `COMPENSATING` runs;
- `requeue_orphaned_tasks` and `resume_stale_runs` can disable those recovery
  paths.

`RecoveryScanner(registry, lease_view, policy=None, *, policies=None,
heartbeats=None, clock=None)` produces a `RecoveryPlan` from `scan()` (aliases
`plan` / `build_plan`). Actions are sorted by descending priority and carry
`action`, `run_id`, optional `task_id`, `reason`, `priority`, `tenant_id`,
`target_state`, metadata, and a stable `idempotency_key`.

The scanner's decision rules are:

- expired leases produce `REQUEUE_TASK` (after `lease_grace`); exhausted
  attempts produce `MARK_FAILED`;
- orphaned tasks produce `REQUEUE_TASK`; exhausted attempts produce
  `MARK_FAILED`; disabled orphan requeue, active lease grace, and tasks for
  terminal runs produce informational `NOOP` actions;
- a stale `RUNNING` run with no live leases and no recent run heartbeat is
  stuck and produces the configured stuck-run action; a recent heartbeat or
  optional live lease suppresses the action;
- a `RETRYING` run past its deadline produces `MARK_TIMED_OUT`; other overdue
  runs follow `deadline_handling`, which takes precedence over task requeues;
- a stuck `COMPENSATING` run escalates according to
  `compensating_stuck_action` instead of looping indefinitely;
- stale `PENDING`, `QUEUED`, and `RETRYING` runs (and explicitly included
  paused/waiting runs) produce `RESUME_RUN` with the appropriate target state.

Each scan records attempt counts in scanner state (`attempts`,
`recovery_attempts(run_id)`); `reset_attempts(run_id=None)` clears one or all
runs. Repeated scans of unchanged state therefore escalate after the configured
attempt budget.

### RecoveryExecutor

`RecoveryExecutor(requeue=None, transition=None, *, clock=None,
applied_ttl=300, idempotency_ttl=None, dry_run=False, stop_on_error=False)`
applies a plan and returns a `RecoveryExecutionReport` containing one
`RecoveryOutcome` per action (`APPLIED`, `DRY_RUN`, `SKIPPED`, or `FAILED`).

- `REQUEUE_TASK` invokes `requeue`; state-changing actions invoke `transition`.
  Callbacks may accept one argument (`RecoveryActionItem`), two arguments
  (`run_id, target_state` or `run_id, task_id`), three arguments (with
  `reason`), or four arguments (with metadata). Callbacks can also be supplied
  per `execute()` call.
- `execute(plan, dry_run=None, *, requeue=None, transition=None,
  stop_on_error=None, now=None)` does not invoke callbacks or write
  idempotency keys in dry-run mode.
- `NOOP` actions are always skipped. A callback exception becomes a `FAILED`
  outcome with error type/message/code; processing continues unless
  `stop_on_error=True`, in which case remaining actions are skipped with
  `stopped_after_failure`.
- Applied action keys are tracked for `applied_ttl` seconds. Re-running the
  same plan (or another plan containing the same action key) skips duplicate
  work as `already_applied`; concurrent executions claim keys atomically.
  Failed callbacks release their key for retry. `applied_key_count`,
  `purge_expired()`, and `reset_idempotency()` inspect or reset this cache.

### Lifecycle and Recovery Testing

Both suites use fixed clocks, injected lease views/callbacks, and no sleeping:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_execution_lifecycle \
  tests.test_execution_recovery
```

## Task Routing and Sharding

`flowforge.execution.hashing` and `flowforge.execution.routing` add
deterministic task placement, constraint-aware worker selection, circuit
breaking, and topology-change rebalance planning. Both modules use only the
Python 3.12 standard library and expose their public models through
`flowforge.execution`.

### Stable Hashing

`hashing.py` never uses Python's process-randomized `hash()`. All digest input
is explicitly UTF-8 encoded and domain separated, so results are stable across
processes and independent of `PYTHONHASHSEED`.

- `sha256_hash64(key, domain=None, seed=0)` and
  `blake2b_hash64(key, domain=None, seed=0)` return unsigned 64-bit integers.
- `stable_hash64(..., algorithm="sha256" | "blake2b")` dispatches by algorithm.
- `derive_hash_key(tenant_id, workflow_id, run_id=None, domain=..., node_id=None)`
  returns a domain-prefixed SHA-256 routing key. `None` identities, domain
  changes, tenants, workflows, runs, and nodes all derive distinct keys.
- `jump_consistent_hash(key, num_buckets)` implements Google jump consistent
  hashing, returning `-1` for zero buckets. Increasing the bucket count moves
  only keys assigned to newly added buckets.
- `rendezvous_score`, `rendezvous_scores`, `rendezvous_nodes`, and
  `rendezvous_hash` implement weighted HRW hashing. Scores are sampled from an
  exponential distribution scaled by node weight; lower scores rank first.
  The winning node is selected with probability proportional to its weight.

`ConsistentHashRing(nodes=None, *, replicas=160, algorithm="sha256", seed=0)`
is a thread-safe consistent hash ring:

- `add_node(node_id, weight=1.0, replicas=None)` assigns
  `max(1, round(replicas * weight))` virtual nodes by default; an explicit
  `replicas` overrides that count. Re-adding a node updates ownership without
  duplicating positions.
- `remove_node(node_id)` returns whether the node existed; `clear()` empties
  the ring.
- `get_node(key)` returns the first physical node clockwise from the key.
  `get_nodes(key, count)` walks clockwise and returns distinct physical nodes,
  capped at the number of registered nodes. Empty-ring lookups raise the typed
  `EmptyRingError` (`EMPTY_HASH_RING`).
- `snapshot()` returns an immutable `RingSnapshot` with sorted virtual nodes,
  positions, weights, ownership estimates, and independent lookup methods.
  Later ring mutations do not affect an existing snapshot.
- `stats()` returns `RingStats` with node/virtual-node counts and estimated
  key-space shares. Shares are computed from virtual-node arc lengths and sum
  to `1.0`; weighted rings converge on the configured weight proportions.

All node identifiers, weights, replica counts, keys, domains, and seeds are
validated. Invalid inputs raise `ExecutionValidationError`.

### Worker Nodes and Constraints

`WorkerNode` is an immutable worker snapshot with `worker_id`, `capacity`,
`labels`, optional `zone`, `version`, `healthy`, `running_tasks`, and
non-negative `cpu_hint` / `mem_hint` load hints. It exposes computed
`available_capacity` and `load` properties. `cpu_hint` and `mem_hint` are
clamped to `1.0` when included in load scores so external estimates cannot
dominate scheduling.

`RoutingConstraints` filters and preferences candidates:

- `required_labels`: every key must exist and match the expected value;
  `"*"` requires presence with any value.
- `forbidden_labels`: a label key can be rejected regardless of value, or only
  when it matches an exact value. A list of label names is accepted as
  wildcard forbiddance.
- `preferred_zone`: candidates in that zone are preferred. If none are
  eligible, routing falls back to other eligible zones unless
  `allow_zone_fallback=False`, in which case a `NoEligibleWorkerError` is
  raised.
- `preferred_labels`: label matches used by `LABEL_AFFINITY` scoring.

Constraints may be passed as `RoutingConstraints` or as a mapping using the
field names or shorthand aliases (`required`, `forbidden`, `zone`,
`affinity_labels`, `zone_fallback`). Required/forbidden labels, health, task
capacity (`running_tasks < capacity`), and circuit state are always enforced
before policy scoring. If no candidate remains, `route()` raises
`NoEligibleWorkerError` with a per-worker exclusion reason map.

### Routing Policies

`RoutingPolicy` provides six strategies:

| Policy | Selection |
| --- | --- |
| `CONSISTENT_HASH` | First eligible worker clockwise on the hash ring |
| `RENDEZVOUS` | Minimum weighted HRW score among eligible workers |
| `LEAST_LOADED` | Minimum running utilization plus failure/hint penalties |
| `ROUND_ROBIN` | Rotates deterministically through eligible workers by ID |
| `POWER_OF_TWO_CHOICES` | Samples two eligible workers deterministically from the key, then picks the lower score |
| `LABEL_AFFINITY` | Maximizes matches against `preferred_labels`, then uses load and deterministic tie-breaking |

The hash policies are sticky. A string key routes directly; a `TaskEnvelope`
passed to `route_task(envelope, constraints)` is keyed by tenant and workflow
(`tenant_id`, `workflow_id`) with the `flowforge.routing.sticky` domain, so
all runs of the same tenant workflow share a stable placement. `Router.route`
also accepts an envelope directly and provides the same derivation.

Load-aware scoring uses:

```text
running_tasks / capacity
  + failure_penalty * recent_failures
  + cpu_memory_weight * (clamp(cpu_hint) + clamp(mem_hint)) / 2
```

Recent failures expire after `recent_failure_window` seconds. Ties are broken
deterministically: lexicographic worker ID for global scoring policies, and a
key-plus-worker hash for power-of-two choices so equal-load selections remain
fair and reproducible.

### Router Lifecycle and Circuit Breakers

`Router(workers=None, *, policy=RoutingPolicy.LEAST_LOADED, ...)` is
thread-safe and accepts an injectable monotonic, datetime, or callable clock.

- `register(node, replace=False)` and `register_many(nodes)` add workers;
  duplicate IDs raise `DuplicateWorkerError`.
- `deregister(worker_id, missing_ok=False)` removes a worker and its ring
  entries; unknown IDs raise `UnknownWorkerError` unless `missing_ok=True`.
- `heartbeat(worker_id, ...)` (aliases `heartbeat_update` and `update_worker`)
  atomically updates health, running tasks, capacity, labels, zone, version,
  and CPU/memory hints while recording the heartbeat timestamp.
- `record_failure(worker_id)` increments consecutive failures, adds a recent
  failure timestamp, and opens the worker circuit once `failure_threshold` is
  reached. `record_success(worker_id)` resets consecutive failures and closes
  the circuit. `reset_circuit(worker_id)` clears all breaker state.

An open circuit excludes its worker until `failure_cooldown` elapses. The
circuit then becomes `HALF_OPEN` and the router admits one probe (controlled by
`half_open_max_probes`). While the probe is in flight the worker is excluded;
probe success closes the circuit, while probe failure reopens it for a fresh
cooldown. After cooldown the next eligible request is routed as the probe, with
`decision.probe=True` and a `half_open_probe` reason qualifier.

### Routing Decisions, Statistics, and Rebalancing

`RoutingDecision` contains the selected `worker` / `worker_id`, `policy`,
`key`, lower-is-better `score`, `reason`, `candidate_scores`,
`candidates` (`CandidateScore` details including eligible/excluded reasons,
load, capacity, label matches, and circuit state), and flags for `sticky`,
`zone_fallback`, `probe`, and `sampled_workers`.

`Router.stats()` returns `RouterStats` with total and rejected route counts,
zone fallbacks, half-open probes, rebalance plans, active/open/half-open
counts, and mappings partitioned by policy (`routes_by_policy`,
`policy_stats`) and worker (`routes_by_worker`, `node_stats`). The
`node_stats(worker_id)` and `policy_stats(policy)` helpers return one typed
partition.

Every join or leave captures an immutable topology baseline. After the change,
`rebalance_plan(keys=None, policy=None)` returns a `RebalancePlan` containing:

- `trigger` (`join`, `leave`, `update`, or `none`), added/removed worker IDs,
  and `moves` (`RebalanceMove(key, previous_worker, new_worker)`);
- actual `keys_moved`, `moved_keys`, `movement_ratio`, and `unchanged_keys`;
- `estimated_movement_ratio`, `estimated_keys_moved`, and a 99% Hoeffding
  `movement_bound` for uniformly distributed keys. Consistent hash estimates
  use the changed virtual-node ownership arcs; rendezvous estimates use the
  changed weight fraction. One-node joins/leaves therefore move about `1/N`
  of keys rather than remapping the whole space.

When `keys` is omitted, the plan evaluates keys routed through the router. For
hash policies, explicit previously unrouted keys are also supported because
the previous ownership is reconstructed from the captured ring snapshot.

### Routing Testing

The routing and hashing suites use fake clocks and deterministic keys with no
sleeping:

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_execution_hashing \
  tests.test_execution_routing
```

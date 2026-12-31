# FlowForge In-Memory Execution Runtime

`flowforge.runtime` provides a dependency-free, thread-safe execution layer for
FlowForge. It combines deterministic DAG execution, leased run dispatch,
retry/backoff, concurrency limiting, cancellation, and snapshot recovery. All
state is in memory; callers provide workflow definitions and node handlers.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `models.py` | Errors, enums, retry policy, runtime events, and exception classification |
| `dispatcher.py` | Run records, leases, priority queue, retries, cancellation, and concurrency |
| `executor.py` | Workflow compilation, handler registry, node contexts, and DAG execution |
| `recovery.py` | JSON snapshots, recovery planning, and resume execution |
| `__init__.py` | Public API exports |

## Dispatch and Leases

`RunDispatcher` accepts an executor callable and optional `lease_ttl`,
`max_concurrency`, semaphore, `RetryPolicy`, clock, event callback, and
exception classifier.

- `submit()` creates a queued `RunRecord`. Reusing an `idempotency_key`
  returns the original record; reusing an explicit `run_id` raises.
- Queue order is highest `priority` first, then earliest `available_at`, then
  submission sequence.
- `claim()` leases the next eligible run and increments its attempt count.
  `heartbeat()` renews the lease only for the current token and owner.
- `expire_leases()` requeues expired work until `max_attempts`, then fails it.
  Leases are fenced: stale tokens and wrong owners raise `LeaseLostError`.
- `cancel()` cancels queued/retry-wait runs immediately and signals active runs
  through a cooperative event checked at `RunContext.checkpoint()`.
- Retryable failures enter `RETRY_WAIT` with exponential backoff capped by
  `RetryPolicy.max_delay`. Fatal failures finish immediately.
- `in_flight`, `available_slots`, and `max_concurrency` bound outstanding work;
  slots and semaphore permits are released on finish, failure, or retry.

## DAG Execution

`CompiledWorkflow` validates nodes and edges, rejects cycles, and computes a
deterministic topological order. `NodeExecutor` resolves handlers from a
`HandlerRegistry` and passes each handler a `NodeContext`.

`NodeContext` exposes immutable inputs, upstream and previous outputs, metadata,
attempt, timing helpers, cancellation, `checkpoint()`, and event helpers. Edge
mappings and `NodeSpec.inputs` resolve `inputs.<name>`, `<node>.<field>`,
node outputs, and explicit mapping references.

Handler exceptions are classified as `retryable`, `fatal`, or `cancelled` via
`classify_exception()` with optional custom classifiers. Under `fail_fast`, a
failure skips downstream and independent nodes; under `continue_independent`,
independent branches still run and a mixed outcome is `partial_failure`.
Runtime events cover run start/finish, node start/finish/failure/skip/cancel,
and dispatcher submission/claim/retry/lease/cancel transitions.

## Snapshots and Recovery

`RunSnapshot` and `NodeSnapshot` capture run status, attempt, inputs, per-node
status, outputs, timing, and idempotency metadata. `serialize_snapshot()` and
`deserialize_snapshot()` provide versioned JSON round-trips; unsupported
versions raise `UnsupportedSnapshotVersionError`.

`plan_recovery()` skips completed nodes, reruns pending/failed/skipped nodes,
and either reruns or blocks interrupted `running` nodes depending on
idempotency. `recover_execution()` restores completed outputs, skips completed
handlers, executes remaining work, and can skip blocked branches when
`fail_on_blocked=False`.

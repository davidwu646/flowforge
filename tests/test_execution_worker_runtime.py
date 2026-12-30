"""Tests for the in-memory task source and worker runtime."""

from __future__ import annotations

import random
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    CancellationRegistry,
    CancellationToken,
    DeadLetterEntry,
    HandlerNotFoundError,
    HandlerRegistry,
    InMemoryResultStore,
    InMemoryTaskSource,
    LifecycleEvent,
    Priority,
    StaleFencingTokenError,
    TaskEnvelope,
    TaskResult,
    TaskSource,
    TaskStatus,
    WorkerConfig,
    WorkerMetrics,
    WorkerRuntime,
    new_envelope,
    raise_if_cancelled,
)
from flowforge.execution.errors import ExecutionValidationError

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """Deterministic wall and monotonic clock for fast tests."""

    def __init__(self, start: datetime = NOW, monotonic_start: float = 0.0) -> None:
        self.current = start
        self.monotonic_value = monotonic_start

    def now(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        return self.monotonic_value

    def advance(self, seconds: float) -> None:
        self.current = self.current + timedelta(seconds=seconds)
        self.monotonic_value += seconds


def make_envelope(
    task_id: str,
    *,
    node_id: str = "node-1",
    run_id: str = "run-1",
    priority: Priority | int = Priority.NORMAL,
    attempt: int = 1,
    max_attempts: int = 3,
    created_at: datetime = NOW,
    deadline: datetime | None = None,
    fencing_token: int = 0,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> TaskEnvelope:
    return new_envelope(
        task_id=task_id,
        workflow_id="wf-1",
        run_id=run_id,
        node_id=node_id,
        priority=priority,
        attempt=attempt,
        max_attempts=max_attempts,
        created_at=created_at,
        deadline=deadline,
        fencing_token=fencing_token,
        payload=payload,
        headers=headers,
    )


class TaskSourceContractTests(unittest.TestCase):
    def test_protocol_is_runtime_checkable_for_in_memory_source(self) -> None:
        self.assertIsInstance(InMemoryTaskSource(), TaskSource)


class InMemoryTaskSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.source = InMemoryTaskSource(clock=self.clock)

    def test_enqueue_and_claim_single_task(self) -> None:
        envelope = make_envelope("task-1")
        returned = self.source.enqueue(envelope)
        self.assertIs(returned, envelope)
        claimed = self.source.claim("worker-1", 1, 10.0)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].task_id, "task-1")
        self.assertEqual(claimed[0].fencing_token, 1)

    def test_enqueue_rejects_wrong_type_and_negative_delay(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            self.source.enqueue(object())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            self.source.enqueue(make_envelope("task-1"), delay=-1)

    def test_duplicate_enqueue_is_rejected(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        with self.assertRaises(ExecutionValidationError):
            self.source.enqueue(make_envelope("task-1"))

    def test_enqueue_many_adds_all_tasks(self) -> None:
        count = self.source.enqueue_many(
            [make_envelope("task-1"), make_envelope("task-2")]
        )
        self.assertEqual(count, 2)
        self.assertEqual(self.source.stats().ready, 2)

    def test_claim_returns_empty_when_no_tasks_ready(self) -> None:
        self.assertEqual(self.source.claim("worker-1", 5, 10.0), [])

    def test_claim_respects_max_tasks(self) -> None:
        for index in range(5):
            self.source.enqueue(make_envelope(f"task-{index}"))
        claimed = self.source.claim("worker-1", 2, 10.0)
        self.assertEqual(len(claimed), 2)
        self.assertEqual(self.source.stats().ready, 3)

    def test_claim_validates_arguments(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        for worker_id, max_tasks, visibility in (
            ("", 1, 10.0),
            ("worker", 0, 10.0),
            ("worker", True, 10.0),
            ("worker", 1, 0.0),
            ("worker", 1, float("inf")),
        ):
            with self.subTest(
                worker_id=worker_id,
                max_tasks=max_tasks,
                visibility=visibility,
            ):
                with self.assertRaises(ExecutionValidationError):
                    self.source.claim(worker_id, max_tasks, visibility)

    def test_claim_orders_priority_high_to_low(self) -> None:
        self.source.enqueue(make_envelope("low", priority=Priority.LOW))
        self.source.enqueue(make_envelope("normal", priority=Priority.NORMAL))
        self.source.enqueue(make_envelope("critical", priority=Priority.CRITICAL))
        self.source.enqueue(make_envelope("high", priority=Priority.HIGH))
        claimed = self.source.claim("worker", 4, 10.0)
        self.assertEqual(
            [envelope.task_id for envelope in claimed],
            ["critical", "high", "normal", "low"],
        )

    def test_claim_tie_breaks_by_earlier_deadline(self) -> None:
        self.source.enqueue(
            make_envelope("late", deadline=NOW + timedelta(minutes=10))
        )
        self.source.enqueue(
            make_envelope("early", deadline=NOW + timedelta(minutes=1))
        )
        self.source.enqueue(make_envelope("no-deadline"))
        claimed = self.source.claim("worker", 3, 10.0)
        self.assertEqual(
            [envelope.task_id for envelope in claimed],
            ["early", "late", "no-deadline"],
        )

    def test_claim_tie_breaks_by_created_at_then_task_id(self) -> None:
        self.source.enqueue(make_envelope("b", created_at=NOW))
        self.source.enqueue(make_envelope("a", created_at=NOW))
        self.source.enqueue(
            make_envelope("older", created_at=NOW - timedelta(seconds=1))
        )
        claimed = self.source.claim("worker", 3, 10.0)
        self.assertEqual(
            [envelope.task_id for envelope in claimed],
            ["older", "a", "b"],
        )

    def test_ack_removes_in_flight_task(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.ack(claimed.task_id, claimed.fencing_token)
        stats = self.source.stats()
        self.assertEqual(stats.acked, 1)
        self.assertEqual(stats.in_flight, 0)
        self.assertEqual(stats.total, 0)

    def test_ack_rejects_wrong_fencing_token(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        with self.assertRaises(StaleFencingTokenError):
            self.source.ack(claimed.task_id, claimed.fencing_token + 1)

    def test_ack_unknown_task_raises_stale_token_error(self) -> None:
        with self.assertRaises(StaleFencingTokenError):
            self.source.ack("missing", 1)

    def test_double_ack_raises_stale_token_error(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.ack(claimed.task_id, claimed.fencing_token)
        with self.assertRaises(StaleFencingTokenError):
            self.source.ack(claimed.task_id, claimed.fencing_token)

    def test_visibility_expiry_redelivers_with_incremented_token(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        first = self.source.claim("worker-1", 1, 5.0)[0]
        self.clock.advance(4.9)
        self.assertEqual(self.source.claim("worker-2", 1, 5.0), [])
        self.clock.advance(0.1)
        second = self.source.claim("worker-2", 1, 5.0)[0]
        self.assertEqual(first.fencing_token, 1)
        self.assertEqual(second.fencing_token, 2)
        self.assertEqual(self.source.stats().visibility_expired, 1)

    def test_old_token_is_fenced_after_redelivery(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        first = self.source.claim("worker-1", 1, 5.0)[0]
        self.clock.advance(6.0)
        second = self.source.claim("worker-2", 1, 5.0)[0]
        with self.assertRaises(StaleFencingTokenError):
            self.source.ack(first.task_id, first.fencing_token)
        self.source.ack(second.task_id, second.fencing_token)

    def test_expire_leases_helper_returns_expired_count(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        self.source.claim("worker", 1, 2.0)
        self.clock.advance(2.0)
        self.assertEqual(self.source.expire_leases(), 1)
        self.assertEqual(self.source.expire_leases(), 0)

    def test_visibility_boundary_is_inclusive(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        self.source.claim("worker", 1, 5.0)
        self.clock.advance(5.0)
        claimed = self.source.claim("worker-2", 1, 5.0)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].fencing_token, 2)

    def test_nack_schedules_delayed_retry_with_incremented_attempt(self) -> None:
        self.source.enqueue(make_envelope("task-1", max_attempts=3))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 5.0, "boom")
        stats = self.source.stats()
        self.assertEqual(stats.nacked, 1)
        self.assertEqual(stats.retries_scheduled, 1)
        self.assertEqual(stats.delayed, 1)
        self.assertEqual(self.source.claim("worker", 1, 10.0), [])
        self.clock.advance(5.0)
        redelivered = self.source.claim("worker", 1, 10.0)[0]
        self.assertEqual(redelivered.attempt, 2)
        self.assertEqual(redelivered.fencing_token, 2)

    def test_zero_delay_nack_returns_task_to_ready_queue(self) -> None:
        self.source.enqueue(make_envelope("task-1", max_attempts=3))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, "boom")
        self.assertEqual(self.source.stats().ready, 1)
        redelivered = self.source.claim("worker", 1, 10.0)[0]
        self.assertEqual(redelivered.attempt, 2)

    def test_nack_with_wrong_token_is_rejected(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        with self.assertRaises(StaleFencingTokenError):
            self.source.nack(claimed.task_id, claimed.fencing_token + 1, 0.0, "bad")

    def test_nack_validates_error_type(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        with self.assertRaises(ExecutionValidationError):
            self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, 123)  # type: ignore[arg-type]

    def test_nack_on_final_attempt_dead_letters_task(self) -> None:
        self.source.enqueue(make_envelope("task-1", max_attempts=1))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, "fatal")
        stats = self.source.stats()
        self.assertEqual(stats.dead_lettered, 1)
        self.assertEqual(stats.dlq, 1)
        self.assertEqual(stats.retries_scheduled, 0)
        entries = self.source.list_dlq()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].error, "fatal")
        self.assertEqual(entries[0].attempts, 1)

    def test_dlq_entry_helpers_and_serialization(self) -> None:
        self.source.enqueue(make_envelope("task-1", max_attempts=1))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, "fatal")
        entry = self.source.list_dlq()[0]
        self.assertEqual(entry.task_id, "task-1")
        self.assertEqual(entry.run_id, "run-1")
        document = entry.as_dict()
        self.assertEqual(document["task_id"], "task-1")
        self.assertEqual(document["attempts"], 1)
        self.assertEqual(document["error"], "fatal")
        self.assertTrue(document["failed_at"].endswith("Z"))

    def test_list_dlq_supports_pagination(self) -> None:
        for index in range(3):
            self.source.enqueue(make_envelope(f"task-{index}", max_attempts=1))
        for envelope in self.source.claim("worker", 3, 10.0):
            self.source.nack(envelope.task_id, envelope.fencing_token, 0.0, "fail")
        page = self.source.list_dlq(limit=1, offset=1)
        self.assertEqual([entry.task_id for entry in page], ["task-1"])

    def test_requeue_dlq_resets_attempts_and_returns_count(self) -> None:
        self.source.enqueue(make_envelope("task-1", max_attempts=1))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, "fail")
        self.assertEqual(self.source.requeue_dlq("task-1"), 1)
        self.assertEqual(self.source.list_dlq(), [])
        requeued = self.source.claim("worker", 1, 10.0)[0]
        self.assertEqual(requeued.attempt, 1)
        self.assertEqual(requeued.fencing_token, 2)
        self.assertEqual(self.source.stats().requeued_from_dlq, 1)

    def test_requeue_dlq_can_preserve_attempts_and_delay(self) -> None:
        self.source.enqueue(make_envelope("task-1", attempt=2, max_attempts=2))
        claimed = self.source.claim("worker", 1, 10.0)[0]
        self.source.nack(claimed.task_id, claimed.fencing_token, 0.0, "fail")
        self.assertEqual(
            self.source.requeue_dlq(reset_attempts=False, delay=3.0),
            1,
        )
        self.assertEqual(self.source.claim("worker", 1, 10.0), [])
        self.clock.advance(3.0)
        requeued = self.source.claim("worker", 1, 10.0)[0]
        self.assertEqual(requeued.attempt, 2)

    def test_requeue_dlq_unknown_task_returns_zero(self) -> None:
        self.assertEqual(self.source.requeue_dlq("missing"), 0)

    def test_stats_reports_all_queue_sections(self) -> None:
        self.source.enqueue(make_envelope("ready"))
        self.source.enqueue(make_envelope("delayed"), delay=5.0)
        self.source.enqueue(make_envelope("leased"))
        self.source.claim("worker", 1, 10.0)
        stats = self.source.stats()
        self.assertEqual(stats.enqueued, 3)
        self.assertEqual(stats.claimed, 1)
        self.assertEqual(stats.in_flight, 1)
        self.assertEqual(stats.delayed, 1)
        self.assertEqual(stats.ready, 1)
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(len(stats), len(stats.as_dict()))
        self.assertEqual(stats.get("dlq"), 0)
        with self.assertRaises(KeyError):
            _ = stats["missing"]

    def test_len_reports_total_tasks(self) -> None:
        self.source.enqueue(make_envelope("task-1"))
        self.assertEqual(len(self.source), 1)

    def test_concurrent_enqueue_and_claim_has_no_duplicates(self) -> None:
        for index in range(60):
            self.source.enqueue(make_envelope(f"task-{index}"))
        claimed_ids: list[str] = []
        lock = threading.Lock()

        def claim_worker() -> None:
            while True:
                batch = self.source.claim("worker", 3, 60.0)
                if not batch:
                    return
                with lock:
                    claimed_ids.extend(envelope.task_id for envelope in batch)

        threads = [threading.Thread(target=claim_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2.0)
        self.assertEqual(len(claimed_ids), 60)
        self.assertEqual(len(set(claimed_ids)), 60)


class HandlerRegistryTests(unittest.TestCase):
    def test_register_and_get_handler(self) -> None:
        registry = HandlerRegistry()
        handler = lambda envelope, token: None
        self.assertIs(registry.register("node-1", handler), handler)
        self.assertIs(registry.get("node-1"), handler)
        self.assertIn("node-1", registry)
        self.assertEqual(len(registry), 1)

    def test_register_many_from_mapping(self) -> None:
        registry = HandlerRegistry({"a": lambda: 1, "b": lambda: 2})
        self.assertEqual(registry.names(), ("a", "b"))

    def test_duplicate_registration_requires_replace(self) -> None:
        registry = HandlerRegistry({"a": lambda: 1})
        with self.assertRaises(ExecutionValidationError):
            registry.register("a", lambda: 2)
        replacement = registry.register("a", lambda: 2, replace=True)
        self.assertIs(registry.get("a"), replacement)

    def test_register_validates_name_and_callable(self) -> None:
        registry = HandlerRegistry()
        with self.assertRaises(ExecutionValidationError):
            registry.register("", lambda: None)
        with self.assertRaises(ExecutionValidationError):
            registry.register("a", "not callable")  # type: ignore[arg-type]

    def test_unregister_removes_handler(self) -> None:
        registry = HandlerRegistry({"a": lambda: 1})
        self.assertTrue(registry.unregister("a"))
        self.assertFalse(registry.unregister("a"))

    def test_resolve_uses_header_node_type_before_node_id(self) -> None:
        registry = HandlerRegistry(
            {"http": lambda: "type", "node-1": lambda: "id"}
        )
        envelope = make_envelope("task-1", headers={"node_type": "http"})
        self.assertEqual(registry.resolve(envelope)(), "type")

    def test_resolve_uses_payload_node_name(self) -> None:
        registry = HandlerRegistry({"transform": lambda: "payload"})
        envelope = make_envelope(
            "task-1",
            payload={"node_name": "transform"},
        )
        self.assertEqual(registry.resolve(envelope)(), "payload")

    def test_resolve_falls_back_to_node_id(self) -> None:
        registry = HandlerRegistry({"node-1": lambda: "id"})
        self.assertEqual(registry.resolve(make_envelope("task-1"))(), "id")

    def test_resolve_missing_handler_raises_typed_error(self) -> None:
        registry = HandlerRegistry()
        with self.assertRaises(HandlerNotFoundError) as context:
            registry.resolve(make_envelope("task-1"))
        self.assertEqual(context.exception.task_id, "task-1")
        self.assertEqual(context.exception.code, "HANDLER_NOT_FOUND")

    def test_as_dict_returns_copy(self) -> None:
        registry = HandlerRegistry({"a": lambda: 1})
        copied = registry.as_dict()
        copied.clear()
        self.assertEqual(len(registry), 1)


class WorkerConfigTests(unittest.TestCase):
    def test_defaults_are_valid(self) -> None:
        config = WorkerConfig()
        self.assertEqual(config.worker_id, "worker")
        self.assertGreater(config.concurrency, 0)
        self.assertGreater(config.visibility_timeout, 0)

    def test_invalid_concurrency_and_interval_are_rejected(self) -> None:
        for kwargs in (
            {"concurrency": 0},
            {"concurrency": True},
            {"poll_interval": -0.1},
            {"visibility_timeout": 0.0},
            {"graceful_shutdown_timeout": float("nan")},
            {"max_tasks_per_poll": 0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    WorkerConfig(**kwargs)  # type: ignore[arg-type]

    def test_invalid_backoff_settings_are_rejected(self) -> None:
        for kwargs in (
            {"backoff_multiplier": 0.5},
            {"backoff_jitter": 1.5},
            {"backoff_seed": True},
            {"duration_buckets": ()},
            {"duration_buckets": (1.0, 0.5)},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    WorkerConfig(**kwargs)  # type: ignore[arg-type]

    def test_config_is_frozen(self) -> None:
        config = WorkerConfig()
        with self.assertRaises(Exception):
            config.concurrency = 2  # type: ignore[misc]


class WorkerMetricsTests(unittest.TestCase):
    def test_increment_updates_named_counters(self) -> None:
        metrics = WorkerMetrics()
        self.assertEqual(metrics.increment("claimed"), 1)
        self.assertEqual(metrics.increment("claimed", 2), 3)
        self.assertEqual(metrics.claimed, 3)

    def test_unknown_counter_is_rejected(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            WorkerMetrics().increment("unknown")

    def test_in_flight_gauge_rejects_negative(self) -> None:
        metrics = WorkerMetrics()
        self.assertEqual(metrics.adjust_in_flight(2), 2)
        self.assertEqual(metrics.adjust_in_flight(-1), 1)
        with self.assertRaises(ExecutionValidationError):
            metrics.adjust_in_flight(-2)

    def test_observe_duration_populates_cumulative_buckets(self) -> None:
        metrics = WorkerMetrics((0.1, 1.0))
        metrics.observe_duration(0.05)
        metrics.observe_duration(0.5)
        metrics.observe_duration(2.0)
        self.assertEqual(metrics.duration_count, 3)
        self.assertAlmostEqual(metrics.duration_sum, 2.55)
        self.assertEqual(
            metrics.duration_buckets,
            {"0.1": 1, "1": 2, "+Inf": 3},
        )

    def test_observe_duration_rejects_negative(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            WorkerMetrics().observe_duration(-0.1)

    def test_snapshot_is_isolated(self) -> None:
        metrics = WorkerMetrics()
        metrics.increment("succeeded")
        snapshot = metrics.snapshot()
        metrics.increment("succeeded")
        self.assertEqual(snapshot.succeeded, 1)
        self.assertEqual(metrics.succeeded, 2)
        copied = snapshot.as_dict()
        copied["duration_buckets"]["0.005"] = 99
        self.assertNotEqual(snapshot.duration_buckets["0.005"], 99)

    def test_reset_clears_all_metrics(self) -> None:
        metrics = WorkerMetrics()
        metrics.increment("failed")
        metrics.adjust_in_flight(1)
        metrics.observe_duration(0.01)
        metrics.reset()
        snapshot = metrics.snapshot()
        self.assertEqual(snapshot.failed, 0)
        self.assertEqual(snapshot.in_flight, 0)
        self.assertEqual(snapshot.duration_count, 0)


class WorkerRuntimeValidationTests(unittest.TestCase):
    def test_requires_task_source(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            WorkerRuntime(WorkerConfig())

    def test_rejects_both_source_aliases(self) -> None:
        source = InMemoryTaskSource()
        with self.assertRaises(ExecutionValidationError):
            WorkerRuntime(source=source, task_source=source)

    def test_register_handler_validates_callable(self) -> None:
        runtime = WorkerRuntime(WorkerConfig(), InMemoryTaskSource())
        with self.assertRaises(ExecutionValidationError):
            runtime.register_handler("a", "bad")  # type: ignore[arg-type]


class WorkerRuntimeExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.source = InMemoryTaskSource(clock=self.clock)
        self.store = InMemoryResultStore(clock=self.clock)

    def make_runtime(
        self,
        *,
        config: WorkerConfig | None = None,
        handlers: dict[str, Any] | None = None,
    ) -> WorkerRuntime:
        runtime = WorkerRuntime(
            config
            or WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.0,
                visibility_timeout=10.0,
            ),
            self.source,
            self.store,
            handlers,
            clock=self.clock,
        )
        return runtime

    def test_run_once_with_no_tasks_returns_zero(self) -> None:
        runtime = self.make_runtime()
        self.assertEqual(runtime.run_once(), 0)
        self.assertEqual(runtime.metrics.claimed, 0)

    def test_run_once_executes_handler_and_stores_success_result(self) -> None:
        runtime = self.make_runtime()
        runtime.register_handler("node-1", lambda env, token: {"value": env.payload["x"]})
        self.source.enqueue(make_envelope("task-1", payload={"x": 7}))
        self.assertEqual(runtime.run_once(), 1)
        result = self.store.get("task-1")
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.output, {"value": 7})
        self.assertEqual(result.worker_id, "worker-1")
        self.assertEqual(result.fencing_token, 1)
        self.assertEqual(result.attempt, 1)
        self.assertEqual(self.source.stats().acked, 1)

    def test_run_once_accepts_handlers_at_construction(self) -> None:
        runtime = self.make_runtime(
            handlers={"node-1": lambda envelope: envelope.task_id}
        )
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.output, "task-1")

    def test_handler_can_be_registered_by_node_type_header(self) -> None:
        runtime = self.make_runtime()
        runtime.register_handler("http", lambda envelope, token: "ok")
        self.source.enqueue(
            make_envelope("task-1", headers={"node_type": "http"})
        )
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)

    def test_zero_argument_handler_is_supported(self) -> None:
        runtime = self.make_runtime()
        runtime.register_handler("node-1", lambda: 42)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.output, 42)

    def test_missing_handler_fails_and_retries(self) -> None:
        runtime = self.make_runtime()
        self.source.enqueue(make_envelope("task-1", max_attempts=2))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(result.error_type, "HANDLER_NOT_FOUND")
        self.assertEqual(self.source.stats().retries_scheduled, 1)

    def test_failure_nacks_with_exponential_backoff(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.0,
                visibility_timeout=10.0,
                backoff_seed=1,
                backoff_jitter=0.0,
                base_backoff=2.0,
                backoff_multiplier=2.0,
                max_backoff=100.0,
            )
        )

        def fail(envelope: TaskEnvelope, token: CancellationToken) -> None:
            raise RuntimeError("boom")

        runtime.register_handler("node-1", fail)
        self.source.enqueue(make_envelope("task-1", max_attempts=3))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(result.error_type, "RuntimeError")
        self.assertEqual(result.error_message, "boom")
        self.assertEqual(self.source.stats().delayed, 1)
        self.clock.advance(1.9)
        self.assertEqual(runtime.run_once(), 0)
        self.clock.advance(0.1)
        self.assertEqual(runtime.run_once(), 1)
        second = self.store.get("task-1")
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertEqual(second.fencing_token, 2)

    def test_retry_success_clears_failure(self) -> None:
        attempts: list[int] = []

        def flaky(envelope: TaskEnvelope, token: CancellationToken) -> str:
            attempts.append(envelope.attempt)
            if envelope.attempt == 1:
                raise ValueError("first fails")
            return "recovered"

        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.0,
                backoff_jitter=0.0,
                backoff_seed=2,
                base_backoff=1.0,
            )
        )
        runtime.register_handler("node-1", flaky)
        self.source.enqueue(make_envelope("task-1", max_attempts=2))
        runtime.run_once()
        self.clock.advance(1.0)
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.output, "recovered")
        self.assertEqual(attempts, [1, 2])
        self.assertEqual(runtime.metrics.failed, 1)
        self.assertEqual(runtime.metrics.retried, 1)
        self.assertEqual(runtime.metrics.succeeded, 1)

    def test_exhausted_retries_dead_letter_task(self) -> None:
        def fail(envelope: TaskEnvelope, token: CancellationToken) -> None:
            raise ValueError("always fails")

        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.0,
                backoff_jitter=0.0,
                base_backoff=1.0,
            )
        )
        runtime.register_handler("node-1", fail)
        self.source.enqueue(make_envelope("task-1", max_attempts=1))
        runtime.run_once()
        self.assertEqual(len(self.source.list_dlq()), 1)
        self.assertEqual(runtime.metrics.failed, 1)
        self.assertEqual(runtime.metrics.dead_lettered, 1)
        self.assertEqual(runtime.metrics.retried, 0)

    def test_compute_backoff_respects_bounds_and_seed(self) -> None:
        config = WorkerConfig(
            base_backoff=1.0,
            backoff_multiplier=2.0,
            max_backoff=5.0,
            backoff_jitter=0.25,
            backoff_seed=99,
        )
        first = WorkerRuntime(config, self.source, self.store, clock=self.clock)
        second = WorkerRuntime(config, self.source, self.store, clock=self.clock)
        values = [first.compute_backoff(attempt) for attempt in range(1, 8)]
        self.assertEqual(values, [second.compute_backoff(attempt) for attempt in range(1, 8)])
        self.assertTrue(all(0.0 <= value <= 5.0 for value in values))
        self.assertGreaterEqual(values[0], 0.75)
        self.assertLessEqual(values[0], 1.25)

    def test_compute_backoff_rejects_non_positive_attempt(self) -> None:
        runtime = self.make_runtime()
        with self.assertRaises(ExecutionValidationError):
            runtime.compute_backoff(0)

    def test_expired_envelope_is_skipped_and_timed_out(self) -> None:
        runtime = self.make_runtime()
        called = False

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            nonlocal called
            called = True

        runtime.register_handler("node-1", handler)
        self.clock.advance(60.0)
        self.source.enqueue(
            make_envelope(
                "task-1",
                created_at=NOW,
                deadline=NOW + timedelta(seconds=30),
            )
        )
        self.assertEqual(runtime.run_once(), 1)
        self.assertFalse(called)
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(result.error_type, "TimeoutError")
        self.assertEqual(runtime.metrics.timed_out, 1)
        self.assertEqual(self.source.stats().acked, 1)

    def test_cancelled_token_before_handler_returns_cancelled_result(self) -> None:
        runtime = self.make_runtime()
        called = False

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            nonlocal called
            called = True

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.registry.register("task-1", "run-1")
        self.assertTrue(runtime.cancel_task("task-1", "pre-cancelled"))
        runtime.run_once()
        self.assertFalse(called)
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertEqual(runtime.metrics.cancelled, 1)

    def test_handler_observes_token_and_checkpoint_cancels_task(self) -> None:
        runtime = self.make_runtime()
        seen_tokens: list[CancellationToken] = []

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            seen_tokens.append(token)
            runtime.cancel_task(envelope.task_id, "operator")
            raise_if_cancelled(token)

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        self.assertEqual(len(seen_tokens), 1)
        self.assertTrue(seen_tokens[0].is_cancelled)
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertEqual(result.error_message, "operator")
        self.assertEqual(self.source.stats().acked, 1)
        self.assertEqual(self.source.stats().nacked, 0)
        self.assertEqual(runtime.metrics.cancelled, 1)
        self.assertEqual(runtime.metrics.failed, 0)
        self.assertEqual(runtime.registry.stats().active, 0)

    def test_cancelled_handler_returning_normally_is_still_cancelled(self) -> None:
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            runtime.cancel_task(envelope.task_id, "stop")
            return "ignored"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertIsNone(result.output)

    def test_cancel_run_cancels_active_handlers(self) -> None:
        started = threading.Event()
        release = threading.Event()
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            started.set()
            release.wait(timeout=2.0)
            raise_if_cancelled(token)

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1", run_id="run-x"))
        thread = threading.Thread(target=runtime.run_once)
        thread.start()
        self.assertTrue(started.wait(timeout=2.0))
        self.assertEqual(runtime.cancel_run("run-x", "run cancelled"), 1)
        release.set()
        thread.join(timeout=2.0)
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertEqual(result.error_message, "run cancelled")

    def test_handler_exception_when_token_cancelled_is_cancelled_not_failed(self) -> None:
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            runtime.cancel_task(envelope.task_id, "cancel")
            raise RuntimeError("interrupted")

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertEqual(runtime.metrics.cancelled, 1)
        self.assertEqual(runtime.metrics.failed, 0)

    def test_handler_timeout_error_maps_to_timed_out(self) -> None:
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> None:
            raise TimeoutError("handler timeout")

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(self.source.stats().acked, 1)
        self.assertEqual(runtime.metrics.timed_out, 1)

    def test_expired_during_handler_maps_to_timed_out(self) -> None:
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            self.clock.advance(60.0)
            return "late"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(
            make_envelope(
                "task-1",
                created_at=NOW,
                deadline=NOW + timedelta(seconds=30),
            )
        )
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(runtime.metrics.timed_out, 1)

    def test_concurrency_limit_is_respected(self) -> None:
        active = 0
        maximum = 0
        lock = threading.Lock()
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                concurrency=2,
                max_tasks_per_poll=5,
                heartbeat_interval=0.0,
            )
        )

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return envelope.task_id

        runtime.register_handler("node-1", handler)
        for index in range(5):
            self.source.enqueue(make_envelope(f"task-{index}"))
        while runtime.run_once():
            pass
        self.assertEqual(maximum, 2)
        self.assertEqual(runtime.metrics.succeeded, 5)
        self.assertEqual(runtime.metrics.in_flight, 0)

    def test_in_flight_gauge_returns_to_zero_after_run_once(self) -> None:
        runtime = self.make_runtime()
        runtime.register_handler("node-1", lambda envelope, token: "ok")
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        self.assertEqual(runtime.in_flight, 0)
        self.assertEqual(runtime.metrics.in_flight, 0)

    def test_handler_duration_is_observed_in_histogram(self) -> None:
        runtime = self.make_runtime()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            self.clock.advance(0.25)
            return "ok"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        self.assertEqual(runtime.metrics.duration_count, 1)
        self.assertAlmostEqual(runtime.metrics.duration_sum, 0.25)
        buckets = runtime.metrics.duration_buckets
        self.assertEqual(buckets["0.1"], 0)
        self.assertEqual(buckets["0.25"], 1)
        self.assertEqual(buckets["+Inf"], 1)

    def test_heartbeat_extends_visibility_during_long_task(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.01,
                visibility_timeout=10.0,
            )
        )
        release = threading.Event()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            release.wait(timeout=2.0)
            return "done"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        thread = threading.Thread(target=runtime.run_once)
        thread.start()
        deadline = time.monotonic() + 2.0
        while self.source.stats().visibility_extended < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        release.set()
        thread.join(timeout=2.0)
        self.assertGreaterEqual(self.source.stats().visibility_extended, 1)
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)

    def test_heartbeat_failure_is_reported_and_task_still_finishes(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                heartbeat_interval=0.01,
                visibility_timeout=10.0,
            )
        )
        events: list[LifecycleEvent] = []
        runtime.on_event(events.append)
        release = threading.Event()

        def extend_visibility(task_id: str, token: int, seconds: float) -> None:
            raise RuntimeError("heartbeat broke")

        self.source.extend_visibility = extend_visibility  # type: ignore[method-assign]

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            release.wait(timeout=2.0)
            return "done"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        thread = threading.Thread(target=runtime.run_once)
        thread.start()
        deadline = time.monotonic() + 2.0
        while (
            not any(event.name == "heartbeat_failed" for event in events)
            and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        release.set()
        thread.join(timeout=2.0)
        self.assertTrue(any(event.name == "heartbeat_failed" for event in events))
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)

    def test_lifecycle_events_cover_task_lifecycle(self) -> None:
        runtime = self.make_runtime()
        events: list[LifecycleEvent] = []
        runtime.on_event(lambda event: events.append(event))
        runtime.register_handler("node-1", lambda envelope, token: "ok")
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        names = [event.name for event in events]
        self.assertIn("task_claimed", names)
        self.assertIn("task_started", names)
        self.assertIn("task_succeeded", names)
        succeeded = next(event for event in events if event.name == "task_succeeded")
        self.assertEqual(succeeded.task_id, "task-1")
        self.assertEqual(succeeded.run_id, "run-1")
        self.assertEqual(succeeded["worker_id"], "worker-1")
        self.assertEqual(succeeded.as_dict()["event"], "task_succeeded")

    def test_event_hook_accepts_two_argument_form(self) -> None:
        runtime = self.make_runtime()
        received: list[tuple[str, dict[str, Any]]] = []
        runtime.on_event(lambda name, data: received.append((name, data)))
        runtime.register_handler("node-1", lambda envelope, token: "ok")
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        self.assertTrue(any(name == "task_succeeded" for name, _ in received))

    def test_event_hook_exception_does_not_break_execution(self) -> None:
        runtime = self.make_runtime()

        def broken(event: LifecycleEvent) -> None:
            raise RuntimeError("hook failed")

        runtime.on_event(broken)
        runtime.register_handler("node-1", lambda envelope, token: "ok")
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)

    def test_remove_event_hook_stops_notifications(self) -> None:
        runtime = self.make_runtime()
        events: list[LifecycleEvent] = []
        hook = events.append
        runtime.on_event(hook)
        self.assertTrue(runtime.remove_event_hook(hook))
        self.assertFalse(runtime.remove_event_hook(hook))
        runtime.register_handler("node-1", lambda envelope, token: "ok")
        self.source.enqueue(make_envelope("task-1"))
        runtime.run_once()
        self.assertEqual(events, [])

    def test_cancel_task_unknown_returns_false(self) -> None:
        runtime = self.make_runtime()
        self.assertFalse(runtime.cancel_task("missing"))

    def test_run_forever_processes_tasks_then_stops(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                poll_interval=0.005,
                heartbeat_interval=0.0,
            )
        )
        runtime.register_handler("node-1", lambda envelope, token: envelope.task_id)
        for index in range(3):
            self.source.enqueue(make_envelope(f"task-{index}"))
        stop_event = threading.Event()
        thread = threading.Thread(target=runtime.run_forever, args=(stop_event,))
        thread.start()
        deadline = time.monotonic() + 2.0
        while len(self.store) < 3 and time.monotonic() < deadline:
            time.sleep(0.005)
        stop_event.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.store), 3)
        self.assertEqual(runtime.metrics.succeeded, 3)

    def test_run_forever_rejects_invalid_stop_event(self) -> None:
        runtime = self.make_runtime()
        with self.assertRaises(ExecutionValidationError):
            runtime.run_forever(object())

    def test_graceful_shutdown_drains_in_flight_task(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                poll_interval=0.005,
                graceful_shutdown_timeout=1.0,
                heartbeat_interval=0.0,
            )
        )
        started = threading.Event()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            started.set()
            time.sleep(0.05)
            return "finished"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        stop_event = threading.Event()
        thread = threading.Thread(target=runtime.run_forever, args=(stop_event,))
        thread.start()
        self.assertTrue(started.wait(timeout=2.0))
        stop_event.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.output, "finished")
        self.assertEqual(runtime.metrics.cancelled, 0)

    def test_graceful_shutdown_forced_cancel_after_timeout(self) -> None:
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                poll_interval=0.005,
                graceful_shutdown_timeout=0.03,
                heartbeat_interval=0.0,
            )
        )
        started = threading.Event()
        release = threading.Event()

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            started.set()
            release.wait(timeout=2.0)
            return "late"

        runtime.register_handler("node-1", handler)
        self.source.enqueue(make_envelope("task-1"))
        stop_event = threading.Event()
        thread = threading.Thread(target=runtime.run_forever, args=(stop_event,))
        thread.start()
        self.assertTrue(started.wait(timeout=2.0))
        stop_event.set()
        thread.join(timeout=2.0)
        release.set()
        self.assertFalse(thread.is_alive())
        result = self.store.get("task-1")
        assert result is not None
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertEqual(runtime.metrics.cancelled, 1)
        self.assertEqual(self.source.stats().acked, 1)

    def test_result_store_failure_is_reported_without_crashing_runtime(self) -> None:
        class BrokenStore:
            def put(self, result: TaskResult) -> TaskResult:
                raise RuntimeError("store unavailable")

            def get(self, task_id: str) -> TaskResult | None:
                return None

            def list(self, run_id: str, *, limit: int = 100, offset: int = 0) -> list[TaskResult]:
                return []

            def purge_expired(self) -> int:
                return 0

            def stats(self) -> Any:
                return None

        runtime = WorkerRuntime(
            WorkerConfig(heartbeat_interval=0.0),
            self.source,
            BrokenStore(),
            {"node-1": lambda envelope, token: "ok"},
            clock=self.clock,
        )
        events: list[LifecycleEvent] = []
        runtime.on_event(events.append)
        self.source.enqueue(make_envelope("task-1"))
        self.assertEqual(runtime.run_once(), 1)
        self.assertTrue(any(event.name == "result_store_error" for event in events))
        self.assertEqual(runtime.metrics.succeeded, 1)

    def test_concurrent_run_once_calls_do_not_exceed_concurrency(self) -> None:
        active = 0
        maximum = 0
        lock = threading.Lock()
        runtime = self.make_runtime(
            config=WorkerConfig(
                worker_id="worker-1",
                concurrency=2,
                max_tasks_per_poll=2,
                heartbeat_interval=0.0,
            )
        )

        def handler(envelope: TaskEnvelope, token: CancellationToken) -> str:
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return "ok"

        runtime.register_handler("node-1", handler)
        for index in range(4):
            self.source.enqueue(make_envelope(f"task-{index}"))
        threads = [threading.Thread(target=runtime.run_once) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2.0)
        while runtime.run_once():
            pass
        self.assertLessEqual(maximum, 2)
        self.assertEqual(runtime.metrics.succeeded, 4)

    def test_metrics_snapshot_has_expected_counter_names(self) -> None:
        runtime = self.make_runtime()
        snapshot = runtime.metrics.snapshot()
        for name in (
            "claimed",
            "succeeded",
            "failed",
            "retried",
            "dead_lettered",
            "cancelled",
            "timed_out",
            "in_flight",
            "duration_count",
            "duration_sum",
            "duration_buckets",
        ):
            self.assertIn(name, snapshot.as_dict())


if __name__ == "__main__":
    unittest.main()

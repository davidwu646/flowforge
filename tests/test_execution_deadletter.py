"""Standard-library tests for dead-letter handling and replay safety."""

from __future__ import annotations

import copy
import json
import threading
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    DEFAULT_POISON_SCORE_THRESHOLD,
    DeadLetterEntry,
    DeadLetterStore,
    DeadLetterStoreStats,
    ExecutionValidationError,
    FailureRecord,
    InMemoryDeadLetterStore,
    PoisonDetector,
    PoisonKind,
    ReplayExecutionReport,
    ReplayExecutor,
    ReplayOutcomeStatus,
    ReplayPlan,
    ReplayPlanner,
    ReplaySkipReason,
    TaskEnvelope,
    envelope_from_dict,
    fingerprint_error,
    fingerprint_exception,
    new_envelope,
    normalize_error_message,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += timedelta(seconds=seconds)


def make_envelope(
    *,
    task_id: str = "task-1",
    workflow_id: str = "wf-1",
    run_id: str = "run-1",
    node_id: str = "node-1",
    tenant_id: str | None = "tenant-a",
    attempt: int = 1,
    max_attempts: int = 3,
    fencing_token: int = 7,
    created_at: datetime = NOW,
    deadline: datetime | None = None,
    payload: dict[str, Any] | None = None,
) -> TaskEnvelope:
    return new_envelope(
        task_id=task_id,
        workflow_id=workflow_id,
        run_id=run_id,
        node_id=node_id,
        tenant_id=tenant_id,
        attempt=attempt,
        max_attempts=max_attempts,
        fencing_token=fencing_token,
        created_at=created_at,
        deadline=deadline,
        payload=payload or {"value": 1},
    )


def make_failure(
    *,
    attempt: int = 1,
    error_type: str = "TimeoutError",
    message: str = "operation timed out",
    timestamp: datetime = NOW,
    worker_id: str | None = "worker-1",
    error_code: str | None = None,
) -> FailureRecord:
    return FailureRecord(
        attempt=attempt,
        error_type=error_type,
        error_message=message,
        timestamp=timestamp,
        worker_id=worker_id,
        error_code=error_code,
    )


def make_entry(
    entry_id: str = "entry-1",
    *,
    task_id: str = "task-1",
    workflow_id: str = "wf-1",
    tenant_id: str | None = "tenant-a",
    attempts: int = 1,
    message: str = "operation timed out",
    error_type: str = "TimeoutError",
    base_time: datetime = NOW,
    poison_score: float = 0.0,
    envelope: dict[str, Any] | TaskEnvelope | None = None,
    failures: list[FailureRecord] | None = None,
) -> DeadLetterEntry:
    if failures is None:
        failures = [
            make_failure(
                attempt=index,
                error_type=error_type,
                message=message,
                timestamp=base_time + timedelta(seconds=index),
                worker_id=f"worker-{index}",
            )
            for index in range(1, attempts + 1)
        ]
    snapshot: dict[str, Any] | TaskEnvelope = (
        make_envelope(
            task_id=task_id,
            workflow_id=workflow_id,
            tenant_id=tenant_id,
            created_at=base_time,
        )
        if envelope is None
        else envelope
    )
    return DeadLetterEntry(
        entry_id=entry_id,
        envelope=snapshot,  # type: ignore[arg-type]
        failures=tuple(failures),
        poison_score=poison_score,
    )


class ErrorFingerprintingTests(unittest.TestCase):
    def test_normalize_strips_uuid_hex_and_prefixed_ids(self) -> None:
        message = (
            "task-123 failed for run_42 uuid "
            "123e4567-e89b-12d3-a456-426614174000 token deadbeef00"
        )
        normalized = normalize_error_message(message)
        self.assertEqual(
            normalized,
            "task-<id> failed for run_<id> uuid <id> token <id>",
        )

    def test_normalize_strips_unix_and_windows_paths(self) -> None:
        message = r"read /var/lib/flowforge/run-42.json and C:\Users\alice\run-42.json failed"
        self.assertEqual(
            normalize_error_message(message),
            "read <path> and <path> failed",
        )

    def test_normalize_strips_urls_emails_numbers_and_whitespace(self) -> None:
        message = "  HTTP 503 at https://api.example/v1/jobs/42 for alice@example.com after 3.5s  "
        self.assertEqual(
            normalize_error_message(message),
            "http <n> at <url> for <email> after <n>s",
        )

    def test_normalize_lowercases_and_collapses_whitespace(self) -> None:
        self.assertEqual(
            normalize_error_message("  TIMEOUT\t\nAfter   5   Retries "),
            "timeout after <n> retries",
        )

    def test_normalize_empty_and_non_string(self) -> None:
        self.assertEqual(normalize_error_message(""), "")
        self.assertEqual(normalize_error_message("   "), "")
        with self.assertRaises(ExecutionValidationError):
            normalize_error_message(None)  # type: ignore[arg-type]

    def test_normalize_preserves_slash_words_not_leading_paths(self) -> None:
        self.assertEqual(
            normalize_error_message("write/read failed with 2 errors"),
            "write/read failed with <n> errors",
        )

    def test_fingerprint_is_stable_and_normalizes_volatile_values(self) -> None:
        first = fingerprint_error("TimeoutError", "Task task-1 failed at /tmp/run-1.log after 3s")
        second = fingerprint_error("TimeoutError", "Task task-9 failed at /tmp/run-9.log after 11s")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        self.assertEqual(
            first,
            fingerprint_error("TimeoutError", "Task task-1 failed at /tmp/run-1.log after 3s"),
        )

    def test_fingerprint_distinguishes_error_type_and_message(self) -> None:
        baseline = fingerprint_error("TimeoutError", "operation timed out")
        self.assertNotEqual(baseline, fingerprint_error("ValueError", "operation timed out"))
        self.assertNotEqual(baseline, fingerprint_error("TimeoutError", "connection reset"))

    def test_fingerprint_normalizes_module_qualified_error_type(self) -> None:
        self.assertEqual(
            fingerprint_error("pkg.mod.TransientError", "boom 1"),
            fingerprint_error("TransientError", "boom 2"),
        )

    def test_fingerprint_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            fingerprint_error("", "message")
        with self.assertRaises(ExecutionValidationError):
            fingerprint_error("ValueError", None)  # type: ignore[arg-type]

    def test_fingerprint_exception_matches_type_and_message(self) -> None:
        error = TimeoutError("task task-1 timed out after 4s")
        self.assertEqual(
            fingerprint_exception(error),
            fingerprint_error("TimeoutError", "task task-1 timed out after 4s"),
        )
        with self.assertRaises(ExecutionValidationError):
            fingerprint_exception("not an exception")  # type: ignore[arg-type]


class FailureRecordTests(unittest.TestCase):
    def test_record_normalizes_timestamp_and_computes_fingerprint(self) -> None:
        timestamp = datetime(2026, 1, 1, 13, 0, tzinfo=timezone(timedelta(hours=1)))
        record = FailureRecord(
            attempt=2,
            error_type="TimeoutError",
            error_message="timed out after 5s",
            timestamp=timestamp,
            worker_id="w1",
        )
        self.assertEqual(record.timestamp, NOW)
        self.assertEqual(record.timestamp.tzinfo, timezone.utc)
        self.assertEqual(record.fingerprint, fingerprint_error("TimeoutError", "timed out after 5s"))

    def test_record_aliases_and_frozen_behavior(self) -> None:
        record = make_failure(worker_id="worker-9")
        self.assertEqual(record.worker, "worker-9")
        self.assertEqual(record.error_fingerprint, record.fingerprint)
        with self.assertRaises(FrozenInstanceError):
            record.attempt = 2  # type: ignore[misc]

    def test_record_from_exception_extracts_code(self) -> None:
        class CodedError(Exception):
            code = "E_TIMEOUT"

        record = FailureRecord.from_exception(
            CodedError("timed out after 9s"),
            attempt=3,
            timestamp=NOW,
            worker_id="worker-a",
        )
        self.assertEqual(record.error_type, "CodedError")
        self.assertEqual(record.error_code, "E_TIMEOUT")
        self.assertEqual(record.attempt, 3)
        self.assertEqual(record.worker_id, "worker-a")

    def test_record_roundtrip_accepts_worker_alias(self) -> None:
        record = make_failure(worker_id="w2", error_code="E1")
        payload = record.to_dict()
        self.assertEqual(payload["worker_id"], "w2")
        payload["worker"] = payload.pop("worker_id")
        restored = FailureRecord.from_dict(payload)
        self.assertEqual(restored, record)

    def test_record_from_dict_requires_fields(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            FailureRecord.from_dict({})
        with self.assertRaises(ExecutionValidationError):
            FailureRecord.from_dict({"attempt": 1, "error_type": "E", "error_message": "m"})
        with self.assertRaises(ExecutionValidationError):
            FailureRecord.from_dict("nope")  # type: ignore[arg-type]

    def test_record_validation_rejects_bad_values(self) -> None:
        cases: list[dict[str, Any]] = [
            {"attempt": 0},
            {"error_type": ""},
            {"error_type": "x" * 129},
            {"error_message": 3},
            {"error_message": "x" * 4097},
            {"timestamp": datetime(2026, 1, 1, 12, 0)},
            {"worker_id": "bad\nworker"},
            {"fingerprint": ""},
        ]
        for overrides in cases:
            values: dict[str, Any] = {
                "attempt": 1,
                "error_type": "TimeoutError",
                "error_message": "message",
                "timestamp": NOW,
            }
            values.update(overrides)
            if overrides.get("fingerprint") == "":
                continue
            with self.subTest(overrides=overrides):
                with self.assertRaises(ExecutionValidationError):
                    FailureRecord(**values)


class DeadLetterEntryTests(unittest.TestCase):
    def test_entry_accepts_dict_and_task_envelope_snapshots(self) -> None:
        envelope = make_envelope(task_id="task-77")
        from_envelope = DeadLetterEntry(
            entry_id="entry-envelope",
            envelope=envelope,  # type: ignore[arg-type]
            failures=(make_failure(),),
        )
        self.assertEqual(from_envelope.envelope["task_id"], "task-77")
        self.assertIn("checksum", from_envelope.envelope)
        from_dict = DeadLetterEntry(
            entry_id="entry-dict",
            envelope={"task_id": "task-88", "workflow_id": "wf"},
            failures=(make_failure(),),
        )
        self.assertEqual(from_dict.task_id, "task-88")

    def test_entry_deep_copies_envelope_and_failure_list(self) -> None:
        envelope = {"task_id": "task-1", "workflow_id": "wf-1", "payload": {"nested": [1, 2]}}
        failures = [make_failure()]
        entry = DeadLetterEntry(entry_id="entry-1", envelope=envelope, failures=failures)
        envelope["payload"]["nested"].append(3)
        failures.append(make_failure(attempt=2))
        self.assertEqual(entry.envelope["payload"]["nested"], [1, 2])
        self.assertEqual(len(entry.failures), 1)
        snapshot = entry.to_dict()
        snapshot["envelope"]["payload"]["nested"].append(99)
        self.assertEqual(entry.envelope["payload"]["nested"], [1, 2])

    def test_entry_derives_first_and_last_failed_at(self) -> None:
        failures = [
            make_failure(attempt=1, timestamp=NOW + timedelta(seconds=5)),
            make_failure(attempt=2, timestamp=NOW + timedelta(seconds=1)),
            make_failure(attempt=3, timestamp=NOW + timedelta(seconds=9)),
        ]
        entry = DeadLetterEntry(entry_id="entry-1", envelope=make_envelope(), failures=failures)
        self.assertEqual(entry.first_failed_at, NOW + timedelta(seconds=1))
        self.assertEqual(entry.last_failed_at, NOW + timedelta(seconds=9))
        self.assertEqual(entry.attempts, 3)
        self.assertEqual(entry.failure_history, entry.failures)
        self.assertEqual(entry.attempt_records, entry.failures)

    def test_entry_allows_explicit_timestamps_and_rejects_inverted(self) -> None:
        entry = DeadLetterEntry(
            entry_id="entry-1",
            envelope=make_envelope(),
            failures=(make_failure(timestamp=NOW + timedelta(seconds=2)),),
            first_failed_at=NOW + timedelta(seconds=1),
            last_failed_at=NOW + timedelta(seconds=3),
            poison_score=0.4,
        )
        self.assertEqual(entry.first_failed_at, NOW + timedelta(seconds=1))
        self.assertEqual(entry.last_failed_at, NOW + timedelta(seconds=3))
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry(
                entry_id="entry-1",
                envelope=make_envelope(),
                failures=(),
                first_failed_at=NOW + timedelta(seconds=5),
                last_failed_at=NOW,
            )

    def test_entry_properties_and_poison_helpers(self) -> None:
        entry = make_entry(
            "entry-2",
            task_id="task-2",
            workflow_id="wf-9",
            tenant_id="tenant-z",
            attempts=2,
            poison_score=0.5,
        )
        self.assertEqual(entry.entry_id, "entry-2")
        self.assertEqual(entry.task_id, "task-2")
        self.assertEqual(entry.workflow_id, "wf-9")
        self.assertEqual(entry.run_id, "run-1")
        self.assertEqual(entry.node_id, "node-1")
        self.assertEqual(entry.tenant_id, "tenant-z")
        self.assertEqual(entry.error_type, "TimeoutError")
        self.assertEqual(entry.error_fingerprint, entry.failures[-1].fingerprint)
        self.assertFalse(entry.is_poison)
        updated = entry.with_poison_score(0.8)
        self.assertTrue(updated.is_poison)
        self.assertFalse(entry.is_poison)

    def test_entry_poison_score_and_text_validation(self) -> None:
        for score in (-0.1, 1.1, float("nan"), True):
            with self.subTest(score=score):
                with self.assertRaises(ExecutionValidationError):
                    make_entry(poison_score=score)  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry(entry_id=" ", envelope=make_envelope())
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry(entry_id="entry-1", envelope=[])  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry(entry_id="entry-1", envelope=make_envelope(), failures=["bad"])  # type: ignore[list-item]

    def test_entry_to_dict_from_dict_roundtrip_and_failure_history_alias(self) -> None:
        entry = make_entry("entry-3", attempts=2, poison_score=0.75)
        payload = entry.to_dict()
        json.dumps(payload)
        self.assertEqual(payload["first_failed_at"], "2026-01-01T12:00:01Z")
        restored = DeadLetterEntry.from_dict(payload)
        self.assertEqual(restored, entry)
        payload["failure_history"] = payload.pop("failures")
        restored_alias = DeadLetterEntry.from_dict(payload)
        self.assertEqual(restored_alias, entry)

    def test_entry_allows_empty_failure_history(self) -> None:
        entry = DeadLetterEntry(entry_id="entry-empty", envelope=make_envelope())
        self.assertEqual(entry.failures, ())
        self.assertEqual(entry.attempts, 0)
        self.assertIsNone(entry.error_type)
        self.assertIsNone(entry.error_fingerprint)
        self.assertIsNone(entry.first_failed_at)
        self.assertIsNone(entry.last_failed_at)
        self.assertEqual(DeadLetterEntry.from_dict(entry.to_dict()), entry)

    def test_entry_from_dict_validation_and_frozen_behavior(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry.from_dict({})
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry.from_dict({"entry_id": "entry-1"})
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry.from_dict(
                {"entry_id": "entry-1", "envelope": make_envelope(), "failures": ["bad"]}
            )
        with self.assertRaises(ExecutionValidationError):
            DeadLetterEntry.from_dict({"entry_id": "entry-1", "envelope": 42})
        entry = make_entry()
        with self.assertRaises(FrozenInstanceError):
            entry.poison_score = 0.9  # type: ignore[misc]


class InMemoryDeadLetterStoreTests(unittest.TestCase):
    def test_protocol_runtime_check(self) -> None:
        store = InMemoryDeadLetterStore()
        self.assertIsInstance(store, DeadLetterStore)

    def test_put_get_roundtrip_and_copy_isolation(self) -> None:
        store = InMemoryDeadLetterStore()
        entry = make_entry("entry-1")
        stored = store.put(entry)
        self.assertEqual(stored, entry)
        fetched = store.get("entry-1")
        self.assertEqual(fetched, entry)
        fetched.envelope["task_id"] = "mutated"  # type: ignore[index]
        self.assertEqual(store.get("entry-1").envelope["task_id"], "task-1")  # type: ignore[union-attr]
        self.assertEqual(store.stats().puts, 1)
        self.assertEqual(store.stats().get_hits, 2)

    def test_get_missing_and_invalid_ids(self) -> None:
        store = InMemoryDeadLetterStore()
        self.assertIsNone(store.get("missing"))
        self.assertEqual(store.stats().get_misses, 1)
        with self.assertRaises(ExecutionValidationError):
            store.get("")
        with self.assertRaises(ExecutionValidationError):
            store.get(None)  # type: ignore[arg-type]

    def test_put_rejects_non_entry(self) -> None:
        store = InMemoryDeadLetterStore()
        with self.assertRaises(ExecutionValidationError):
            store.put({"entry_id": "x"})  # type: ignore[arg-type]

    def test_list_orders_newest_first_and_oldest_first(self) -> None:
        store = InMemoryDeadLetterStore()
        store.put(make_entry("old", base_time=NOW - timedelta(hours=2)))
        store.put(make_entry("new", task_id="task-new", base_time=NOW))
        store.put(make_entry("mid", task_id="task-mid", base_time=NOW - timedelta(hours=1)))
        self.assertEqual([entry.entry_id for entry in store.list()], ["new", "mid", "old"])
        self.assertEqual(
            [entry.entry_id for entry in store.list(oldest_first=True)],
            ["old", "mid", "new"],
        )

    def test_list_ties_break_by_entry_id(self) -> None:
        store = InMemoryDeadLetterStore()
        for entry_id in ("b", "a", "c"):
            store.put(make_entry(entry_id, task_id=f"task-{entry_id}"))
        self.assertEqual([entry.entry_id for entry in store.list()], ["a", "b", "c"])

    def test_list_filters_by_workflow_tenant_and_error_type(self) -> None:
        store = InMemoryDeadLetterStore()
        store.put(make_entry("e1", workflow_id="wf-a", tenant_id="t1", error_type="TimeoutError"))
        store.put(make_entry("e2", workflow_id="wf-b", tenant_id="t1", error_type="ValueError"))
        store.put(make_entry("e3", workflow_id="wf-a", tenant_id="t2", error_type="TimeoutError"))
        self.assertEqual(
            [e.entry_id for e in store.list(workflow_id="wf-a", tenant_id="t1")],
            ["e1"],
        )
        self.assertEqual(
            {e.entry_id for e in store.list(error_type="TimeoutError")},
            {"e1", "e3"},
        )
        self.assertEqual(
            {e.entry_id for e in store.list(workflow_id="wf-a", error_type="TimeoutError")},
            {"e1", "e3"},
        )

    def test_list_filters_by_fingerprint_and_poison(self) -> None:
        store = InMemoryDeadLetterStore()
        entry_a = make_entry("a", message="timeout alpha", poison_score=0.2)
        entry_b = make_entry("b", task_id="task-b", message="timeout beta", poison_score=0.85)
        store.put(entry_a)
        store.put(entry_b)
        self.assertEqual(
            [e.entry_id for e in store.list(error_fingerprint=entry_a.error_fingerprint)],
            ["a"],
        )
        self.assertEqual([e.entry_id for e in store.list(poison_only=True)], ["b"])
        self.assertEqual(
            {e.entry_id for e in store.list(min_poison_score=0.5)},
            {"b"},
        )

    def test_list_pagination_and_aliases(self) -> None:
        store = InMemoryDeadLetterStore()
        for index in range(5):
            store.put(
                make_entry(
                    f"e{index}",
                    task_id=f"task-{index}",
                    message=f"unique reason {chr(97 + index)}",
                    base_time=NOW - timedelta(minutes=index),
                )
            )
        first_page = store.list(limit=2, offset=0)
        second_page = store.list(limit=2, offset=2)
        self.assertEqual([e.entry_id for e in first_page], ["e0", "e1"])
        self.assertEqual([e.entry_id for e in second_page], ["e2", "e3"])
        self.assertEqual(
            [e.entry_id for e in store.list_entries(limit=2, offset=0)],
            ["e0", "e1"],
        )
        self.assertEqual(store.count(), 5)
        self.assertEqual(store.count(workflow_id="wf-1"), 5)

    def test_list_validation_errors(self) -> None:
        store = InMemoryDeadLetterStore()
        for kwargs in (
            {"limit": 0},
            {"limit": 1001},
            {"limit": True},
            {"offset": -1},
            {"workflow_id": ""},
            {"tenant_id": 3},
            {"error_type": ""},
            {"min_poison_score": 1.5},
            {"poison_only": "yes"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    store.list(**kwargs)  # type: ignore[arg-type]

    def test_delete_and_len_clear(self) -> None:
        store = InMemoryDeadLetterStore()
        store.put(make_entry("e1"))
        store.put(make_entry("e2", task_id="task-2"))
        self.assertTrue(store.delete("e1"))
        self.assertFalse(store.delete("e1"))
        self.assertEqual(store.stats().deletes, 1)
        self.assertEqual(len(store), 1)
        self.assertEqual(store.clear(), 1)
        self.assertEqual(len(store), 0)

    def test_purge_older_than_is_strict_and_returns_count(self) -> None:
        store = InMemoryDeadLetterStore()
        store.put(make_entry("old", base_time=NOW - timedelta(hours=2)))
        store.put(make_entry("boundary", task_id="task-b", base_time=NOW - timedelta(hours=1)))
        store.put(make_entry("new", task_id="task-n", base_time=NOW))
        removed = store.purge_older_than(NOW - timedelta(hours=1))
        self.assertEqual(removed, 1)
        self.assertEqual({e.entry_id for e in store.list()}, {"boundary", "new"})
        self.assertEqual(store.stats().purges, 1)
        with self.assertRaises(ExecutionValidationError):
            store.purge_older_than(None)  # type: ignore[arg-type]

    def test_purge_duration_uses_injected_clock(self) -> None:
        clock = FakeClock(NOW + timedelta(hours=1))
        store = InMemoryDeadLetterStore(clock=clock)
        store.put(make_entry("old", base_time=NOW - timedelta(hours=2)))
        store.put(make_entry("fresh", task_id="task-f", base_time=NOW + timedelta(minutes=55)))
        removed = store.purge(timedelta(hours=2))
        self.assertEqual(removed, 1)
        self.assertEqual([e.entry_id for e in store.list()], ["fresh"])
        self.assertEqual(store.purge(600, now=NOW + timedelta(hours=1)), 0)
        with self.assertRaises(ExecutionValidationError):
            store.purge(-1)
        with self.assertRaises(ExecutionValidationError):
            store.purge("bad")  # type: ignore[arg-type]

    def test_stats_by_error_type_fingerprint_and_counters(self) -> None:
        store = InMemoryDeadLetterStore()
        first = make_entry("e1", error_type="TimeoutError", attempts=2, base_time=NOW - timedelta(minutes=5))
        second = make_entry(
            "e2",
            task_id="task-2",
            error_type="ValueError",
            message="bad input",
            attempts=1,
            poison_score=0.9,
            base_time=NOW,
        )
        store.put(first)
        store.put(second)
        store.get("e1")
        store.get("missing")
        stats = store.stats()
        self.assertIsInstance(stats, DeadLetterStoreStats)
        self.assertEqual(stats.total, 2)
        self.assertEqual(stats.total_failures, 3)
        self.assertEqual(stats.by_error_type, {"TimeoutError": 1, "ValueError": 1})
        self.assertEqual(stats.by_fingerprint[first.error_fingerprint], 1)  # type: ignore[index]
        self.assertEqual(stats.poison_entries, 1)
        self.assertEqual(stats.oldest_failed_at, first.last_failed_at)
        self.assertEqual(stats.newest_failed_at, second.last_failed_at)
        self.assertEqual(stats.get_hits, 1)
        self.assertEqual(stats.get_misses, 1)
        self.assertEqual(store.stats_by_error_type(), {"TimeoutError": 1, "ValueError": 1})
        json.dumps(stats.to_dict())

    def test_store_is_thread_safe(self) -> None:
        store = InMemoryDeadLetterStore()

        def writer(index: int) -> None:
            for offset in range(20):
                entry_id = f"entry-{index}-{offset}"
                store.put(
                    make_entry(
                        entry_id,
                        task_id=f"task-{index}-{offset}",
                        message=f"failure alpha {index} {offset}",
                    )
                )

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(store), 100)
        self.assertEqual(store.stats().puts, 100)


class PoisonDetectorTests(unittest.TestCase):
    def test_no_failures_or_single_failure_is_not_poison(self) -> None:
        detector = PoisonDetector()
        empty = DeadLetterEntry(entry_id="empty", envelope=make_envelope())
        assessment = detector.assess(empty)
        self.assertFalse(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.NONE)
        self.assertEqual(assessment.score, 0.0)
        self.assertFalse(detector.is_poison(make_entry("single", attempts=1)))

    def test_repeated_identical_failures_are_detected(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3)
        entry = make_entry("repeated", attempts=3, message="timeout after 5s")
        assessment = detector.assess(entry)
        self.assertTrue(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.REPEATED_IDENTICAL)
        self.assertEqual(assessment.repeated_count, 3)
        self.assertEqual(assessment.distinct_tasks, 1)
        self.assertEqual(assessment.signatures, ("repeated_identical",))
        self.assertGreaterEqual(assessment.score, 0.75)

    def test_repeated_below_threshold_is_not_poison(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3)
        entry = make_entry("below", attempts=2, message="timeout after 5s")
        assessment = detector.assess(entry)
        self.assertFalse(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.NONE)
        self.assertEqual(assessment.repeated_count, 2)
        self.assertLess(assessment.score, 0.5)

    def test_cross_task_same_fingerprint_is_detected(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2)
        first = make_entry("e1", task_id="task-a", attempts=1, message="timeout after 5s")
        second = make_entry("e2", task_id="task-b", attempts=1, message="timeout after 9s")
        assessment = detector.assess(first, context=(first, second))
        self.assertTrue(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.CROSS_TASK)
        self.assertEqual(assessment.distinct_tasks, 2)
        self.assertEqual(assessment.signatures, ("cross_task",))

    def test_crash_loop_requires_attempt_and_cross_task_signatures(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2)
        first = make_entry("e1", task_id="task-a", attempts=3, message="timeout after 5s")
        second = make_entry("e2", task_id="task-b", attempts=1, message="timeout after 9s")
        assessment = detector.assess(first, context=(first, second))
        self.assertTrue(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.CRASH_LOOP)
        self.assertEqual(assessment.signatures, ("repeated_identical", "cross_task"))
        self.assertEqual(assessment.score, 1.0)

    def test_different_fingerprints_do_not_combine(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2)
        failures = [
            make_failure(attempt=1, message="alpha failure", timestamp=NOW),
            make_failure(attempt=2, message="beta failure", timestamp=NOW + timedelta(seconds=1)),
            make_failure(attempt=3, message="gamma failure", timestamp=NOW + timedelta(seconds=2)),
        ]
        entry = make_entry("mixed", failures=failures)
        self.assertFalse(detector.is_poison(entry))
        self.assertEqual(detector.assess(entry).repeated_count, 1)

    def test_normalization_groups_volatile_messages_across_tasks(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=2, cross_task_threshold=2)
        first = make_entry(
            "e1",
            task_id="task-a",
            attempts=2,
            failures=[
                make_failure(attempt=1, message="job task-111 failed at /tmp/run-1.log after 2s", timestamp=NOW),
                make_failure(attempt=2, message="job task-222 failed at /tmp/run-9.log after 8s", timestamp=NOW + timedelta(seconds=1)),
            ],
        )
        second = make_entry(
            "e2",
            task_id="task-b",
            failures=[make_failure(attempt=1, message="job task-333 failed at /tmp/run-5.log after 5s", timestamp=NOW)],
        )
        assessment = detector.assess(first, context=(first, second))
        self.assertTrue(assessment.poison)
        self.assertIs(assessment.kind, PoisonKind.CRASH_LOOP)

    def test_window_filters_old_context_with_injected_clock(self) -> None:
        clock = FakeClock(NOW)
        detector = PoisonDetector(
            repeated_failure_threshold=3,
            cross_task_threshold=2,
            window_seconds=60.0,
            clock=clock,
        )
        recent = make_entry("e1", task_id="task-a", base_time=NOW)
        old = make_entry("e2", task_id="task-b", base_time=NOW - timedelta(hours=1))
        self.assertFalse(detector.assess(recent, context=(recent, old)).poison)
        clock.advance(30.0)
        self.assertFalse(detector.assess(recent, context=(recent, old)).poison)
        recent_again = make_entry("e3", task_id="task-c", base_time=NOW + timedelta(seconds=10))
        self.assertTrue(detector.assess(recent, context=(recent, recent_again)).poison)

    def test_window_uses_entry_timestamp_without_clock(self) -> None:
        detector = PoisonDetector(
            repeated_failure_threshold=3,
            cross_task_threshold=2,
            window_seconds=30.0,
        )
        first = make_entry("e1", task_id="task-a", base_time=NOW)
        nearby = make_entry("e2", task_id="task-b", base_time=NOW + timedelta(seconds=20))
        far = make_entry("e3", task_id="task-c", base_time=NOW + timedelta(seconds=120))
        self.assertTrue(detector.assess(first, context=(first, nearby)).poison)
        self.assertFalse(detector.assess(first, context=(first, far)).poison)

    def test_scan_find_poison_and_apply_scores(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2)
        poison = make_entry("poison", task_id="task-a", attempts=3, message="same failure")
        clean = make_entry("clean", task_id="task-b", attempts=1, message="different failure")
        scan = detector.scan([poison, clean])
        self.assertEqual(set(scan), {"poison", "clean"})
        self.assertEqual(detector.detect([poison, clean]), scan)
        self.assertTrue(scan["poison"].poison)
        self.assertFalse(scan["clean"].poison)
        self.assertEqual([e.entry_id for e in detector.find_poison([poison, clean])], ["poison"])
        scored = detector.apply_scores([poison, clean])
        self.assertEqual(scored[0].poison_score, scan["poison"].score)
        self.assertEqual(scored[1].poison_score, scan["clean"].score)

    def test_aliases_and_assessment_to_dict(self) -> None:
        detector = PoisonDetector()
        entry = make_entry("e1", attempts=3)
        self.assertEqual(detector.inspect(entry), detector.classify(entry))
        self.assertEqual(detector.score(entry), detector.assess(entry).score)
        payload = detector.assess(entry).to_dict()
        self.assertEqual(payload["kind"], "repeated_identical")
        self.assertTrue(payload["poison"])
        self.assertEqual(payload["signatures"], ["repeated_identical"])

    def test_duplicate_context_entries_are_not_double_counted(self) -> None:
        detector = PoisonDetector(repeated_failure_threshold=3, cross_task_threshold=2)
        entry = make_entry("e1", task_id="task-a", attempts=1, message="same")
        assessment = detector.assess(entry, context=(entry, entry, entry))
        self.assertEqual(assessment.repeated_count, 1)
        self.assertEqual(assessment.distinct_tasks, 1)
        self.assertFalse(assessment.poison)

    def test_detector_validation_errors(self) -> None:
        for kwargs in (
            {"repeated_failure_threshold": 0},
            {"cross_task_threshold": 0},
            {"window_seconds": -1.0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    PoisonDetector(**kwargs)
        detector = PoisonDetector()
        with self.assertRaises(ExecutionValidationError):
            detector.assess("bad")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            detector.assess(make_entry(), context=("bad",))  # type: ignore[arg-type]


class ReplayPlannerTests(unittest.TestCase):
    def test_plan_basic_resets_attempt_fencing_and_builds_valid_envelope(self) -> None:
        clock = FakeClock(NOW)
        envelope = make_envelope(task_id="task-orig", attempt=3, max_attempts=3, fencing_token=9)
        entry = DeadLetterEntry(
            entry_id="entry-1",
            envelope=envelope,  # type: ignore[arg-type]
            failures=(make_failure(attempt=3),),
        )
        planner = ReplayPlanner(clock=clock)
        plan = planner.plan([entry], plan_id="plan-1")
        self.assertIsInstance(plan, ReplayPlan)
        self.assertFalse(plan.dry_run)
        self.assertEqual(plan.plan_id, "plan-1")
        self.assertEqual(plan.scheduled_count, 1)
        self.assertEqual(plan.skipped_count, 0)
        item = plan.items[0]
        self.assertEqual(item.entry_id, "entry-1")
        self.assertEqual(item.task_id, "replay-entry-1")
        self.assertEqual(item.original_task_id, "task-orig")
        self.assertEqual(item.attempt, 1)
        self.assertEqual(item.fencing_token, 0)
        self.assertEqual(item.idempotency_key, envelope.idempotency_key)
        self.assertEqual(item.scheduled_at, NOW)
        replay_envelope = envelope_from_dict(item.envelope)
        self.assertEqual(replay_envelope.task_id, "replay-entry-1")
        self.assertEqual(replay_envelope.attempt, 1)
        self.assertEqual(replay_envelope.fencing_token, 0)
        self.assertEqual(replay_envelope.idempotency_key, envelope.idempotency_key)
        self.assertEqual(replay_envelope.created_at, NOW)
        self.assertIsNone(replay_envelope.deadline)

    def test_plan_can_preserve_attempts_fencing_and_override_max_attempts(self) -> None:
        envelope = make_envelope(task_id="task-orig", attempt=2, max_attempts=4, fencing_token=8)
        entry = DeadLetterEntry(
            entry_id="entry-1",
            envelope=envelope,  # type: ignore[arg-type]
            failures=(make_failure(attempt=2),),
        )
        planner = ReplayPlanner(
            reset_attempts=False,
            reset_fencing=False,
            max_attempts=6,
        )
        item = planner.plan([entry]).items[0]
        self.assertEqual(item.attempt, 2)
        self.assertEqual(item.fencing_token, 8)
        self.assertEqual(item.envelope["max_attempts"], 6)

    def test_plan_reuses_task_id_when_new_task_ids_false(self) -> None:
        entry = make_entry("entry-1", task_id="task-orig")
        item = ReplayPlanner(new_task_ids=False).plan([entry]).items[0]
        self.assertEqual(item.task_id, "task-orig")
        self.assertEqual(item.original_task_id, "task-orig")

    def test_plan_generates_new_idempotency_key_when_preserve_false(self) -> None:
        entry = make_entry("entry-1")
        original_key = entry.envelope["idempotency_key"]
        item = ReplayPlanner(preserve_idempotency_key=False).plan([entry]).items[0]
        self.assertNotEqual(item.idempotency_key, original_key)
        self.assertEqual(item.idempotency_key, "replay:entry-1")
        self.assertEqual(item.envelope["idempotency_key"], "replay:entry-1")

    def test_plan_custom_task_id_generator(self) -> None:
        entry = make_entry("entry-1")
        planner = ReplayPlanner(task_id_generator=lambda entry, sequence: f"custom-{entry.entry_id}-{sequence}")
        item = planner.plan([entry]).items[0]
        self.assertEqual(item.task_id, "custom-entry-1-0")

    def test_plan_max_batch_skips_extras(self) -> None:
        entries = [
            make_entry(f"e{index}", task_id=f"task-{index}", message=f"unique failure {chr(97 + index)}")
            for index in range(4)
        ]
        plan = ReplayPlanner(max_batch_size=2).plan(entries)
        self.assertEqual(plan.scheduled_count, 2)
        self.assertEqual(plan.skipped_count, 2)
        self.assertTrue(
            all(skip.reason is ReplaySkipReason.MAX_BATCH for skip in plan.skipped)
        )
        overridden = ReplayPlanner(max_batch_size=1).plan(entries, max_batch_size=3)
        self.assertEqual(overridden.scheduled_count, 3)

    def test_plan_rate_limit_spacing_and_min_interval(self) -> None:
        entries = [
            make_entry(f"e{index}", task_id=f"task-{index}", message=f"unique failure {chr(97 + index)}")
            for index in range(3)
        ]
        plan = ReplayPlanner(rate_limit_per_second=2.0).plan(entries, start_at=NOW)
        self.assertEqual(plan.spacing_seconds, 0.5)
        self.assertEqual(
            [item.scheduled_at for item in plan.items],
            [NOW, NOW + timedelta(seconds=0.5), NOW + timedelta(seconds=1.0)],
        )
        slower = ReplayPlanner(rate_limit_per_second=10.0, min_interval_seconds=0.25).plan(
            entries,
            start_at=NOW,
        )
        self.assertEqual(slower.spacing_seconds, 0.25)
        self.assertEqual(
            [item.scheduled_at for item in slower.items],
            [NOW, NOW + timedelta(seconds=0.25), NOW + timedelta(seconds=0.5)],
        )

    def test_plan_skips_poison_by_default_and_force_poison_overrides(self) -> None:
        poison = make_entry("poison", attempts=3, message="same timeout")
        clean = make_entry("clean", task_id="task-b", message="different failure")
        planner = ReplayPlanner()
        plan = planner.plan([poison, clean])
        self.assertEqual([item.entry_id for item in plan.items], ["clean"])
        self.assertEqual(plan.skipped[0].reason, ReplaySkipReason.POISON)
        self.assertTrue(plan.skipped[0].poison_score >= 0.75)
        forced = planner.plan([poison, clean], force_poison=True)
        self.assertEqual([item.entry_id for item in forced.items], ["poison", "clean"])
        self.assertTrue(forced.items[0].forced_poison)
        self.assertFalse(forced.items[1].forced_poison)
        self.assertTrue(forced.force_poison)

    def test_plan_poison_score_threshold_and_skip_poison_false(self) -> None:
        entry = make_entry("scored", poison_score=0.8)
        plan = ReplayPlanner(poison_score_threshold=0.5).plan([entry])
        self.assertEqual(plan.scheduled_count, 0)
        self.assertEqual(plan.skipped[0].reason, ReplaySkipReason.POISON)
        included = ReplayPlanner(skip_poison=False).plan([entry])
        self.assertEqual([item.entry_id for item in included.items], ["scored"])
        self.assertFalse(included.items[0].forced_poison)

    def test_plan_dry_run_report_is_json_compatible(self) -> None:
        entries = [
            make_entry("e1", message="unique alpha"),
            make_entry("e2", task_id="task-2", message="unique beta"),
        ]
        plan = ReplayPlanner(clock=FakeClock(NOW)).plan(entries, dry_run=True)
        self.assertTrue(plan.dry_run)
        report = plan.report()
        self.assertEqual(report["plan_id"], plan.plan_id)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["scheduled_count"], 2)
        self.assertEqual(report["skipped_count"], 0)
        self.assertEqual(len(report["items"]), 2)
        json.dumps(report)

    def test_plan_duplicate_entries_and_duplicate_task_ids(self) -> None:
        first = make_entry("e1", task_id="same-task", message="unique alpha")
        second = make_entry("e2", task_id="same-task", message="unique beta")
        planner_duplicates = ReplayPlanner(new_task_ids=False)
        plan = planner_duplicates.plan([first, first, second])
        self.assertEqual([item.entry_id for item in plan.items], ["e1"])
        self.assertEqual(
            [skip.reason for skip in plan.skipped],
            [ReplaySkipReason.DUPLICATE, ReplaySkipReason.DUPLICATE_TASK_ID],
        )

    def test_plan_invalid_envelope_is_skipped(self) -> None:
        broken = DeadLetterEntry(
            entry_id="broken",
            envelope={"task_id": "task-1", "workflow_id": "wf-1", "run_id": "run-1"},
            failures=(make_failure(),),
        )
        plan = ReplayPlanner().plan([broken])
        self.assertEqual(plan.scheduled_count, 0)
        self.assertEqual(plan.skipped[0].reason, ReplaySkipReason.INVALID_ENVELOPE)

    def test_plan_resets_expired_deadline_and_preserves_future_deadline(self) -> None:
        expired = make_entry(
            "expired",
            envelope=make_envelope(created_at=NOW - timedelta(hours=2), deadline=NOW - timedelta(hours=1)),
        )
        reset_plan = ReplayPlanner(clock=FakeClock(NOW)).plan([expired])
        self.assertIsNone(reset_plan.items[0].envelope["deadline"])
        future = make_entry(
            "future",
            envelope=make_envelope(created_at=NOW, deadline=NOW + timedelta(hours=1)),
        )
        preserved = ReplayPlanner(reset_deadline=False, clock=FakeClock(NOW)).plan([future])
        self.assertEqual(preserved.items[0].envelope["deadline"], "2026-01-01T13:00:00Z")
        preserved_expired = ReplayPlanner(reset_deadline=False, clock=FakeClock(NOW)).plan([expired])
        self.assertEqual(preserved_expired.scheduled_count, 0)
        self.assertEqual(preserved_expired.skipped[0].reason, ReplaySkipReason.INVALID_ENVELOPE)

    def test_plan_selected_from_store(self) -> None:
        store = InMemoryDeadLetterStore()
        store.put(make_entry("e1", message="unique alpha"))
        store.put(make_entry("e2", task_id="task-2", message="unique beta"))
        planner = ReplayPlanner()
        plan = planner.plan_selected(store, ["e2", "missing", "e1"])
        self.assertEqual([item.entry_id for item in plan.items], ["e2", "e1"])

    def test_plan_clock_plan_id_and_validation(self) -> None:
        first = ReplayPlanner(clock=FakeClock(NOW)).plan([make_entry("e1")])
        self.assertEqual(first.plan_id, "replay-plan-20260101T120000-0001")
        self.assertEqual(first.created_at, NOW)
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(max_batch_size=0)
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(rate_limit_per_second=0.0)
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(min_interval_seconds=-1.0)
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(dry_run="yes")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(poison_score_threshold=2.0)
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner(poison_detector=object())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            ReplayPlanner().plan(["not-entry"])  # type: ignore[list-item]


class ReplayExecutorTests(unittest.TestCase):
    def _plan(self, count: int = 3, **planner_kwargs: Any) -> ReplayPlan:
        entries = [
            make_entry(
                f"e{index}",
                task_id=f"task-{index}",
                message=f"unique failure {chr(97 + index)}",
            )
            for index in range(count)
        ]
        return ReplayPlanner(clock=FakeClock(NOW), **planner_kwargs).plan(entries)

    def test_execute_enqueues_envelopes_and_records_outcomes(self) -> None:
        plan = self._plan(3)
        enqueued: list[dict[str, Any]] = []
        executor = ReplayExecutor(clock=FakeClock(NOW))
        report = executor.execute(plan, enqueued.append)
        self.assertIsInstance(report, ReplayExecutionReport)
        self.assertEqual(len(enqueued), 3)
        self.assertEqual([envelope["task_id"] for envelope in enqueued], ["replay-e0", "replay-e1", "replay-e2"])
        self.assertEqual(report.total, 3)
        self.assertEqual(report.enqueued_count, 3)
        self.assertEqual(report.failed_count, 0)
        self.assertTrue(report.all_enqueued)
        self.assertFalse(report.partial_failure)
        self.assertEqual(
            [outcome.status for outcome in report.outcomes],
            [ReplayOutcomeStatus.ENQUEUED] * 3,
        )
        self.assertTrue(all(outcome.enqueued_at == NOW for outcome in report.outcomes))

    def test_execute_passes_deep_copied_envelope(self) -> None:
        plan = self._plan(1)
        received: list[dict[str, Any]] = []

        def enqueue(envelope: dict[str, Any]) -> None:
            envelope["task_id"] = "mutated"
            envelope["payload"]["value"] = 999
            received.append(envelope)

        ReplayExecutor().execute(plan, enqueue)
        self.assertEqual(received[0]["task_id"], "mutated")
        self.assertEqual(plan.items[0].envelope["task_id"], "replay-e0")
        self.assertEqual(plan.items[0].envelope["payload"]["value"], 1)

    def test_execute_partial_failure_continues(self) -> None:
        plan = self._plan(3)
        calls: list[str] = []

        def flaky(envelope: dict[str, Any]) -> None:
            calls.append(envelope["task_id"])
            if envelope["task_id"] == "replay-e1":
                raise RuntimeError("queue unavailable")

        report = ReplayExecutor().execute(plan, flaky)
        self.assertEqual(calls, ["replay-e0", "replay-e1", "replay-e2"])
        self.assertEqual(report.enqueued_count, 2)
        self.assertEqual(report.failed_count, 1)
        self.assertTrue(report.partial_failure)
        self.assertFalse(report.all_enqueued)
        failed = report.outcomes[1]
        self.assertIs(failed.status, ReplayOutcomeStatus.FAILED)
        self.assertEqual(failed.error_type, "RuntimeError")
        self.assertEqual(failed.error_message, "queue unavailable")
        self.assertIsNone(failed.enqueued_at)

    def test_execute_stop_on_error_skips_remaining(self) -> None:
        plan = self._plan(3)
        calls: list[str] = []

        def failing(envelope: dict[str, Any]) -> None:
            calls.append(envelope["task_id"])
            raise RuntimeError("boom")

        report = ReplayExecutor().execute(plan, failing, stop_on_error=True)
        self.assertEqual(calls, ["replay-e0"])
        self.assertTrue(report.stopped_early)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(report.not_attempted_count, 2)
        self.assertEqual(report.enqueued_count, 0)
        self.assertTrue(report.partial_failure)
        self.assertEqual(
            [outcome.status for outcome in report.outcomes],
            [
                ReplayOutcomeStatus.FAILED,
                ReplayOutcomeStatus.SKIPPED,
                ReplayOutcomeStatus.SKIPPED,
            ],
        )
        self.assertEqual(report.outcomes[1].error_type, "ExecutionStopped")

    def test_execute_dry_run_never_calls_enqueue(self) -> None:
        plan = self._plan(2, dry_run=True)
        calls: list[object] = []
        report = ReplayExecutor(clock=FakeClock(NOW)).execute(plan, calls.append)
        self.assertTrue(plan.dry_run)
        self.assertTrue(report.dry_run)
        self.assertEqual(calls, [])
        self.assertEqual(report.dry_run_count, 2)
        self.assertEqual(report.enqueued_count, 0)
        self.assertFalse(report.all_enqueued)
        self.assertEqual(
            [outcome.status for outcome in report.outcomes],
            [ReplayOutcomeStatus.DRY_RUN, ReplayOutcomeStatus.DRY_RUN],
        )

    def test_execute_respect_schedule_uses_injected_sleeper(self) -> None:
        plan = self._plan(3, rate_limit_per_second=2.0)
        sleeps: list[float] = []
        executor = ReplayExecutor(sleeper=sleeps.append)
        report = executor.execute(plan, lambda envelope: None, respect_schedule=True)
        self.assertEqual(report.enqueued_count, 3)
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_execute_report_to_dict_and_skipped_entries(self) -> None:
        poison = make_entry("poison", attempts=3, message="same poison")
        clean = make_entry("clean", task_id="task-clean", message="unique clean failure")
        plan = ReplayPlanner().plan([poison, clean])
        received: list[dict[str, Any]] = []
        report = ReplayExecutor(clock=FakeClock(NOW)).execute(plan, received.append)
        self.assertEqual(report.plan_skipped_count, 1)
        self.assertEqual(report.skipped_entries[0].entry_id, "poison")
        payload = report.to_dict()
        self.assertEqual(payload["enqueued_count"], 1)
        self.assertEqual(payload["plan_skipped_count"], 1)
        self.assertEqual(len(payload["outcomes"]), 1)
        json.dumps(payload)

    def test_execute_empty_plan_and_error_code_recording(self) -> None:
        plan = self._plan(0)
        report = ReplayExecutor().execute(plan, lambda envelope: None)
        self.assertEqual(report.total, 0)
        self.assertTrue(report.all_enqueued)
        self.assertFalse(report.partial_failure)

        plan = self._plan(1)

        def fail_with_code(envelope: dict[str, Any]) -> None:
            raise ExecutionValidationError("invalid payload")

        failed_report = ReplayExecutor().execute(plan, fail_with_code)
        failed = failed_report.outcomes[0]
        self.assertEqual(failed.error_type, "ExecutionValidationError")
        self.assertEqual(failed.error_code, "EXECUTION_VALIDATION_ERROR")

    def test_execute_validation_errors(self) -> None:
        plan = self._plan(1)
        executor = ReplayExecutor()
        with self.assertRaises(ExecutionValidationError):
            executor.execute(object(), lambda envelope: None)  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            executor.execute(plan, "not-callable")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            executor.execute(plan, lambda envelope: None, stop_on_error="yes")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            ReplayExecutor(sleeper="not-callable")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

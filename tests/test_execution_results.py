"""Standard-library tests for fenced in-memory task result storage."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
from typing import Any

from flowforge.domain.errors import FlowForgeError
from flowforge.execution import (
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_ERROR_TYPE_LENGTH,
    MAX_PAGE_LIMIT,
    MAX_RESULT_OUTPUT_BYTES,
    InMemoryResultStore,
    ResultConflictError,
    ResultStore,
    ResultStoreStats,
    ResultValidationError,
    StaleFencingTokenError,
    TaskResult,
    TaskResultStatus,
    TaskStatus,
    describe_error,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current
        self._lock = Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += timedelta(seconds=seconds)


def make_result(**overrides: Any) -> TaskResult:
    values: dict[str, Any] = {
        "task_id": "task-1",
        "run_id": "run-1",
        "status": TaskStatus.SUCCEEDED,
        "output": {"value": 42},
        "error_type": None,
        "error_message": None,
        "worker_id": "worker-1",
        "fencing_token": 1,
        "started_at": NOW,
        "finished_at": NOW + timedelta(seconds=1),
        "attempt": 1,
    }
    values.update(overrides)
    return TaskResult(**values)


class TaskStatusAndResultValidationTests(unittest.TestCase):
    def test_status_enum_has_exact_terminal_values(self) -> None:
        self.assertEqual(
            {status.value for status in TaskStatus},
            {"succeeded", "failed", "cancelled", "timed_out"},
        )
        self.assertIs(TaskStatus, TaskResultStatus)

    def test_result_accepts_string_status_and_is_frozen(self) -> None:
        result = make_result(status="failed", error_type="Boom", error_message="failed")
        self.assertIs(result.status, TaskStatus.FAILED)
        self.assertFalse(result.is_success)
        with self.assertRaises(FrozenInstanceError):
            result.status = TaskStatus.SUCCEEDED  # type: ignore[misc]

    def test_result_rejects_invalid_status(self) -> None:
        for value in ("unknown", "", 1, None):
            with self.subTest(value=value):
                with self.assertRaises(ResultValidationError):
                    make_result(status=value)

    def test_result_requires_non_empty_task_worker_and_run_ids(self) -> None:
        for field in ("task_id", "worker_id"):
            for value in ("", "  ", None, 1, "bad\x00id"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ResultValidationError):
                        make_result(**{field: value})
        for value in ("  ", None, 1, "bad\x00id"):
            with self.subTest(field="run_id", value=value):
                with self.assertRaises(ResultValidationError):
                    make_result(run_id=value)

    def test_result_allows_empty_run_id_for_unscoped_results(self) -> None:
        result = make_result(run_id="")
        self.assertEqual(result.run_id, "")
        with self.assertRaises(ResultValidationError):
            make_result(run_id="   ")

    def test_result_validates_fencing_token_and_attempt(self) -> None:
        for field in ("fencing_token", "attempt"):
            for value in (0, -1, True, "1", 1.5):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ResultValidationError):
                        make_result(**{field: value})

    def test_result_validates_timestamps_and_order(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        for overrides in (
            {"started_at": None},
            {"finished_at": None},
            {"started_at": naive},
            {"finished_at": naive},
            {"finished_at": NOW - timedelta(seconds=1)},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ResultValidationError):
                    make_result(**overrides)

    def test_result_normalizes_timestamps_to_utc(self) -> None:
        plus_two = timezone(timedelta(hours=2))
        local = datetime(2026, 1, 1, 14, 0, tzinfo=plus_two)
        result = make_result(
            started_at=local,
            finished_at=local + timedelta(seconds=2),
        )
        self.assertEqual(result.started_at, NOW)
        self.assertEqual(result.finished_at, NOW + timedelta(seconds=2))
        self.assertEqual(result.started_at.tzinfo, timezone.utc)

    def test_result_zero_duration_is_allowed(self) -> None:
        result = make_result(started_at=NOW, finished_at=NOW)
        self.assertEqual(result.duration_seconds, 0.0)

    def test_result_output_must_be_json_compatible(self) -> None:
        for output in (object(), {1: "x"}, {"x": float("nan")}, {"x": float("inf")}):
            with self.subTest(output=output):
                with self.assertRaises(ResultValidationError):
                    make_result(output=output)

    def test_result_output_accepts_scalars_lists_and_nested_objects(self) -> None:
        for output in (None, True, 3, 1.5, "text", [1, 2], {"a": {"b": [1]}}):
            with self.subTest(output=output):
                result = make_result(output=output)
                self.assertEqual(result.output, output)

    def test_result_output_is_deep_copied_and_tuples_become_lists(self) -> None:
        source: dict[str, Any] = {"nested": {"items": [1, 2]}, "tuple": (3, 4)}
        result = make_result(output=source)
        source["nested"]["items"].append(3)
        self.assertEqual(result.output["nested"]["items"], [1, 2])
        self.assertEqual(result.output["tuple"], [3, 4])

    def test_result_output_size_limit_is_enforced(self) -> None:
        exact = "x" * (MAX_RESULT_OUTPUT_BYTES - 2)
        accepted = make_result(output=exact)
        self.assertEqual(accepted.output, exact)
        with self.assertRaises(ResultValidationError) as context:
            make_result(output=exact + "x")
        self.assertEqual(context.exception.reason, "output_too_large")

    def test_result_error_fields_validate_type_and_length(self) -> None:
        for field, limit in (
            ("error_type", MAX_ERROR_TYPE_LENGTH),
            ("error_message", MAX_ERROR_MESSAGE_LENGTH),
        ):
            for value in (1, "x" * (limit + 1), "bad\x00text"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ResultValidationError):
                        make_result(**{field: value})
            accepted = make_result(**{field: "x" * limit})
            self.assertEqual(len(getattr(accepted, field)), limit)

    def test_result_duration_and_success_helpers(self) -> None:
        result = make_result(finished_at=NOW + timedelta(seconds=2.5))
        self.assertEqual(result.duration_seconds, 2.5)
        self.assertTrue(result.is_success)


class ResultStoreProtocolAndConfigTests(unittest.TestCase):
    def test_in_memory_store_satisfies_protocol(self) -> None:
        store = InMemoryResultStore()
        self.assertIsInstance(store, ResultStore)

    def test_store_validates_ttl_and_clock(self) -> None:
        for ttl in (0, -1, True, "10", float("inf")):
            with self.subTest(ttl=ttl):
                with self.assertRaises(ResultValidationError):
                    InMemoryResultStore(ttl=ttl)  # type: ignore[arg-type]
        with self.assertRaises(ResultValidationError):
            InMemoryResultStore(clock=object())  # type: ignore[arg-type]

    def test_store_accepts_timedelta_ttl_and_callable_clock(self) -> None:
        store = InMemoryResultStore(ttl=timedelta(seconds=30), clock=lambda: NOW)
        self.assertEqual(store.ttl, timedelta(seconds=30))
        store.put(make_result())
        self.assertIsNotNone(store.get("task-1"))
        positional = InMemoryResultStore(30, clock=lambda: NOW)
        self.assertEqual(positional.ttl, timedelta(seconds=30))


class InMemoryResultStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.store = InMemoryResultStore(ttl=10, clock=self.clock)

    def test_put_and_get_return_isolated_copies(self) -> None:
        result = make_result()
        stored = self.store.put(result)
        fetched = self.store.get("task-1")
        self.assertEqual(stored, result)
        self.assertEqual(fetched, result)
        self.assertIsNot(stored, result)
        self.assertIsNot(fetched, result)
        self.assertIsNot(fetched.output, result.output)  # type: ignore[union-attr]

    def test_put_rejects_wrong_type(self) -> None:
        with self.assertRaises(ResultValidationError):
            self.store.put({})  # type: ignore[arg-type]

    def test_get_rejects_invalid_task_id(self) -> None:
        for task_id in ("", "  ", 1):
            with self.subTest(task_id=task_id):
                with self.assertRaises(ResultValidationError):
                    self.store.get(task_id)  # type: ignore[arg-type]

    def test_get_returns_none_for_unknown_task(self) -> None:
        self.assertIsNone(self.store.get("missing"))

    def test_idempotent_put_of_identical_result(self) -> None:
        result = make_result()
        first = self.store.put(result)
        second = self.store.put(make_result())
        self.assertEqual(first, second)
        stats = self.store.stats()
        self.assertEqual(stats.puts, 1)
        self.assertEqual(stats.idempotent_hits, 1)
        self.assertEqual(stats.conflicts, 0)

    def test_same_fencing_token_with_different_result_raises_conflict(self) -> None:
        self.store.put(make_result())
        with self.assertRaises(ResultConflictError) as context:
            self.store.put(make_result(output={"value": 99}))
        self.assertEqual(context.exception.code, "RESULT_CONFLICT")
        stats = self.store.stats()
        self.assertEqual(stats.conflicts, 1)
        self.assertEqual(stats.puts, 1)
        self.assertEqual(self.store.get("task-1"), make_result())

    def test_same_fencing_token_different_status_or_worker_conflicts(self) -> None:
        self.store.put(make_result())
        for overrides in (
            {"status": TaskStatus.FAILED, "error_type": "Boom"},
            {"worker_id": "worker-2"},
            {"attempt": 2},
            {"finished_at": NOW + timedelta(seconds=2)},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ResultConflictError):
                    self.store.put(make_result(**overrides))

    def test_lower_fencing_token_is_rejected_as_stale(self) -> None:
        self.store.put(make_result(fencing_token=5))
        with self.assertRaises(StaleFencingTokenError) as context:
            self.store.put(make_result(fencing_token=4, output={"stale": True}))
        self.assertEqual(context.exception.provided, 4)
        self.assertEqual(context.exception.stored, 5)
        stats = self.store.stats()
        self.assertEqual(stats.stale_rejections, 1)
        self.assertEqual(self.store.get("task-1"), make_result(fencing_token=5))

    def test_higher_fencing_token_replaces_stored_result(self) -> None:
        first = self.store.put(make_result(fencing_token=1))
        second = self.store.put(
            make_result(fencing_token=2, output={"value": 99}, worker_id="worker-2")
        )
        self.assertEqual(first.fencing_token, 1)
        self.assertEqual(second.fencing_token, 2)
        self.assertEqual(self.store.get("task-1"), second)
        stats = self.store.stats()
        self.assertEqual(stats.puts, 2)
        self.assertEqual(stats.size, 1)

    def test_higher_fencing_token_can_be_idempotently_repeated(self) -> None:
        second = make_result(fencing_token=3, output={"value": 99})
        self.store.put(make_result(fencing_token=2))
        self.store.put(second)
        self.store.put(second)
        stats = self.store.stats()
        self.assertEqual(stats.puts, 2)
        self.assertEqual(stats.idempotent_hits, 1)

    def test_ttl_expiry_boundary_is_inclusive(self) -> None:
        self.store.put(make_result())
        self.clock.advance(9.999)
        self.assertIsNotNone(self.store.get("task-1"))
        self.clock.advance(0.001)
        self.assertIsNone(self.store.get("task-1"))

    def test_expired_result_can_be_replaced_by_any_fencing_token(self) -> None:
        self.store.put(make_result(fencing_token=10))
        self.clock.advance(10)
        replacement = self.store.put(make_result(fencing_token=1, output={"new": True}))
        self.assertEqual(replacement.fencing_token, 1)
        self.assertEqual(self.store.get("task-1"), replacement)

    def test_purge_expired_counts_and_updates_stats(self) -> None:
        self.store.put(make_result(task_id="task-1", run_id="run-1"))
        self.store.put(make_result(task_id="task-2", run_id="run-1"))
        self.clock.advance(10)
        self.assertEqual(self.store.purge_expired(), 2)
        self.assertEqual(self.store.purge_expired(), 0)
        stats = self.store.stats()
        self.assertEqual(stats.expired_purged, 2)
        self.assertEqual(stats.size, 0)

    def test_stats_tracks_gets_hits_and_misses(self) -> None:
        self.store.put(make_result())
        self.store.get("task-1")
        self.store.get("missing")
        stats = self.store.stats()
        self.assertEqual(stats.gets, 2)
        self.assertEqual(stats.get_hits, 1)
        self.assertEqual(stats.get_misses, 1)
        self.assertIsInstance(stats, ResultStoreStats)
        self.assertEqual(stats.as_dict()["size"], 1)
        self.assertEqual(stats["puts"], 1)
        self.assertEqual(stats.get("missing", 0), 0)
        self.assertIn("size", stats)

    def test_stats_are_isolated_snapshots(self) -> None:
        snapshot = self.store.stats()
        self.store.put(make_result())
        self.assertEqual(snapshot.puts, 0)
        self.assertEqual(self.store.stats().puts, 1)

    def test_list_returns_only_matching_run_ordered_by_finish_time(self) -> None:
        self.store.put(
            make_result(
                task_id="task-b",
                run_id="run-1",
                finished_at=NOW + timedelta(seconds=2),
            )
        )
        self.store.put(
            make_result(
                task_id="task-a",
                run_id="run-1",
                finished_at=NOW + timedelta(seconds=1),
            )
        )
        self.store.put(make_result(task_id="task-c", run_id="run-2"))
        results = self.store.list("run-1")
        self.assertEqual([result.task_id for result in results], ["task-a", "task-b"])

    def test_list_supports_limit_and_offset_pagination(self) -> None:
        for index in range(5):
            self.store.put(
                make_result(
                    task_id=f"task-{index}",
                    finished_at=NOW + timedelta(seconds=index),
                )
            )
        self.assertEqual(
            [result.task_id for result in self.store.list("run-1", limit=2, offset=0)],
            ["task-0", "task-1"],
        )
        self.assertEqual(
            [result.task_id for result in self.store.list("run-1", limit=2, offset=2)],
            ["task-2", "task-3"],
        )
        self.assertEqual(
            [result.task_id for result in self.store.list("run-1", limit=2, offset=4)],
            ["task-4"],
        )
        self.assertEqual(self.store.list("run-1", limit=2, offset=10), [])

    def test_list_aliases_are_equivalent(self) -> None:
        self.store.put(make_result())
        expected = self.store.list("run-1")
        self.assertEqual(self.store.list_results("run-1"), expected)
        self.assertEqual(self.store.list_by_run("run-1"), expected)

    def test_list_validates_run_id_limit_and_offset(self) -> None:
        with self.assertRaises(ResultValidationError):
            self.store.list("")
        for limit in (0, -1, MAX_PAGE_LIMIT + 1, True, "1"):
            with self.subTest(limit=limit):
                with self.assertRaises(ResultValidationError):
                    self.store.list("run-1", limit=limit)  # type: ignore[arg-type]
        for offset in (-1, True, "0"):
            with self.subTest(offset=offset):
                with self.assertRaises(ResultValidationError):
                    self.store.list("run-1", offset=offset)  # type: ignore[arg-type]

    def test_list_excludes_expired_results(self) -> None:
        self.store.put(make_result(task_id="task-1"))
        self.clock.advance(10)
        self.assertEqual(self.store.list("run-1"), [])

    def test_list_returns_isolated_copies(self) -> None:
        self.store.put(make_result())
        listed = self.store.list("run-1")
        self.assertIsNot(listed[0], self.store.get("task-1"))

    def test_len_prunes_expired_entries(self) -> None:
        self.store.put(make_result())
        self.assertEqual(len(self.store), 1)
        self.clock.advance(10)
        self.assertEqual(len(self.store), 0)

    def test_concurrent_same_token_writes_have_single_winner(self) -> None:
        workers = 12
        barrier = Barrier(workers)

        def write(index: int) -> Any:
            barrier.wait()
            try:
                return self.store.put(make_result(output={"winner": index}))
            except ResultConflictError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=workers) as executor:
            outcomes = list(executor.map(write, range(workers)))
        winners = [item for item in outcomes if isinstance(item, TaskResult)]
        conflicts = [item for item in outcomes if isinstance(item, ResultConflictError)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), workers - 1)

    def test_concurrent_increasing_tokens_converge_to_highest_token(self) -> None:
        workers = 12
        barrier = Barrier(workers)

        def write(index: int) -> Any:
            barrier.wait()
            try:
                return self.store.put(
                    make_result(
                        fencing_token=index + 1,
                        output={"token": index + 1},
                    )
                )
            except StaleFencingTokenError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=workers) as executor:
            list(executor.map(write, range(workers)))
        final = self.store.get("task-1")
        self.assertIsNotNone(final)
        assert final is not None
        self.assertEqual(final.fencing_token, workers)

    def test_describe_error_handles_typed_and_plain_exceptions(self) -> None:
        code, message = describe_error(
            ResultConflictError("task-1", fencing_token=1)
        )
        self.assertEqual(code, "RESULT_CONFLICT")
        self.assertIn("task-1", message)
        self.assertEqual(describe_error(ValueError("bad")), ("ValueError", "bad"))
        self.assertEqual(describe_error(ValueError()), ("ValueError", "ValueError"))

    def test_typed_errors_are_flowforge_errors(self) -> None:
        for error in (
            ResultConflictError("task-1", fencing_token=1),
            StaleFencingTokenError("task-1", provided=1, stored=2),
            ResultValidationError("bad", field="x"),
        ):
            with self.subTest(error=error):
                self.assertIsInstance(error, FlowForgeError)
                self.assertTrue(error.code.startswith("RESULT_"))


if __name__ == "__main__":
    unittest.main()

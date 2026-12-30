"""Tests for cooperative distributed execution cancellation primitives."""

from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    DEFAULT_CANCELLATION_REASON,
    DEFAULT_DEADLINE_REASON,
    CancellationError,
    CancellationRegistry,
    CancellationToken,
    ExecutionValidationError,
    attach_deadline,
    raise_if_cancelled,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """Deterministic clock and sleeper for deadline tests."""

    def __init__(self, start: datetime) -> None:
        self.current = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current = self.current + timedelta(seconds=seconds)


class CancellationTokenTests(unittest.TestCase):
    def test_token_starts_active(self) -> None:
        token = CancellationToken()
        self.assertFalse(token.is_cancelled)
        self.assertFalse(token.cancelled)
        self.assertIsNone(token.reason)
        self.assertTrue(bool(token))

    def test_cancel_sets_reason_and_transitions_once(self) -> None:
        token = CancellationToken()
        self.assertTrue(token.cancel("stop now"))
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "stop now")
        self.assertFalse(token.cancel("second reason"))
        self.assertEqual(token.reason, "stop now")
        self.assertFalse(bool(token))

    def test_cancel_uses_default_reason(self) -> None:
        token = CancellationToken()
        token.cancel()
        self.assertEqual(token.reason, DEFAULT_CANCELLATION_REASON)

    def test_cancel_coerces_non_string_reason(self) -> None:
        token = CancellationToken()
        token.cancel(42)  # type: ignore[arg-type]
        self.assertEqual(token.reason, "42")

    def test_wait_returns_false_on_timeout(self) -> None:
        token = CancellationToken()
        started = time.monotonic()
        self.assertFalse(token.wait(0.0))
        self.assertLess(time.monotonic() - started, 0.5)

    def test_wait_returns_true_when_already_cancelled(self) -> None:
        token = CancellationToken()
        token.cancel("done")
        self.assertTrue(token.wait(1.0))

    def test_wait_negative_timeout_is_treated_as_zero(self) -> None:
        token = CancellationToken()
        self.assertFalse(token.wait(-5.0))

    def test_wait_rejects_invalid_timeout(self) -> None:
        token = CancellationToken()
        for invalid in (True, "1", float("inf"), float("nan")):
            with self.subTest(timeout=invalid):
                with self.assertRaises(ExecutionValidationError):
                    token.wait(invalid)  # type: ignore[arg-type]

    def test_wait_unblocks_when_cancelled_from_another_thread(self) -> None:
        token = CancellationToken()

        def canceller() -> None:
            time.sleep(0.01)
            token.cancel("remote")

        thread = threading.Thread(target=canceller)
        thread.start()
        self.assertTrue(token.wait(2.0))
        thread.join(timeout=1.0)
        self.assertEqual(token.reason, "remote")

    def test_callback_receives_token_and_fires_once(self) -> None:
        token = CancellationToken()
        calls: list[CancellationToken] = []
        token.add_callback(calls.append)
        token.cancel("first")
        token.cancel("second")
        self.assertEqual(calls, [token])
        self.assertEqual(token.callback_count, 0)

    def test_zero_argument_callback_is_supported(self) -> None:
        token = CancellationToken()
        calls: list[str] = []
        token.on_cancel(lambda: calls.append("called"))
        token.cancel()
        self.assertEqual(calls, ["called"])

    def test_callback_registered_after_cancel_fires_immediately(self) -> None:
        token = CancellationToken()
        token.cancel("late")
        calls: list[str] = []
        token.register_callback(lambda: calls.append("late"))
        self.assertEqual(calls, ["late"])

    def test_duplicate_callback_is_registered_once(self) -> None:
        token = CancellationToken()
        calls: list[int] = []

        def callback() -> None:
            calls.append(1)

        token.add_callback(callback)
        token.add_callback(callback)
        self.assertEqual(token.callback_count, 1)
        token.cancel()
        self.assertEqual(calls, [1])

    def test_remove_callback_prevents_invocation(self) -> None:
        token = CancellationToken()
        calls: list[int] = []
        callback = lambda: calls.append(1)
        token.add_callback(callback)
        self.assertTrue(token.remove_callback(callback))
        self.assertFalse(token.remove_callback(callback))
        token.cancel()
        self.assertEqual(calls, [])

    def test_callback_exception_does_not_block_other_callbacks(self) -> None:
        token = CancellationToken()
        calls: list[str] = []

        def broken() -> None:
            raise RuntimeError("broken")

        token.add_callback(broken)
        token.add_callback(lambda: calls.append("ok"))
        token.cancel()
        self.assertEqual(calls, ["ok"])

    def test_non_callable_callback_is_rejected(self) -> None:
        token = CancellationToken()
        with self.assertRaises(ExecutionValidationError):
            token.add_callback("not callable")  # type: ignore[arg-type]

    def test_concurrent_cancel_only_one_thread_wins(self) -> None:
        token = CancellationToken()
        barrier = threading.Barrier(8)
        results: list[bool] = []
        lock = threading.Lock()

        def cancel() -> None:
            barrier.wait()
            won = token.cancel("race")
            with lock:
                results.append(won)

        threads = [threading.Thread(target=cancel) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1.0)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_concurrent_callbacks_fire_exactly_once(self) -> None:
        token = CancellationToken()
        calls: list[int] = []
        lock = threading.Lock()

        def callback() -> None:
            with lock:
                calls.append(1)

        token.add_callback(callback)
        threads = [threading.Thread(target=lambda: token.cancel()) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1.0)
        self.assertEqual(calls, [1])


class ChildTokenTests(unittest.TestCase):
    def test_parent_cancel_cancels_child_and_inherits_reason(self) -> None:
        parent = CancellationToken()
        child = parent.child()
        parent.cancel("parent stopped")
        self.assertTrue(child.is_cancelled)
        self.assertEqual(child.reason, "parent stopped")

    def test_child_cancel_does_not_cancel_parent(self) -> None:
        parent = CancellationToken()
        child = parent.child()
        child.cancel("child stopped")
        self.assertTrue(child.is_cancelled)
        self.assertFalse(parent.is_cancelled)

    def test_child_created_after_parent_cancel_is_cancelled(self) -> None:
        parent = CancellationToken()
        parent.cancel("already done")
        child = parent.create_child()
        self.assertTrue(child.is_cancelled)
        self.assertEqual(child.reason, "already done")

    def test_multiple_children_receive_parent_cancellation(self) -> None:
        parent = CancellationToken()
        children = [parent.child() for _ in range(4)]
        parent.cancel("fanout")
        self.assertTrue(all(child.is_cancelled for child in children))

    def test_link_to_makes_token_follow_parent(self) -> None:
        parent = CancellationToken()
        follower = CancellationToken()
        returned = follower.link_to(parent)
        self.assertIs(returned, follower)
        parent.cancel("linked")
        self.assertTrue(follower.is_cancelled)
        self.assertEqual(follower.reason, "linked")

    def test_link_to_rejects_self_and_wrong_type(self) -> None:
        token = CancellationToken()
        with self.assertRaises(ExecutionValidationError):
            token.link_to(token)
        with self.assertRaises(ExecutionValidationError):
            token.link_to(object())  # type: ignore[arg-type]

    def test_child_cancelled_earlier_keeps_its_reason(self) -> None:
        parent = CancellationToken()
        child = parent.child()
        child.cancel("child first")
        parent.cancel("parent later")
        self.assertEqual(child.reason, "child first")


class DeadlineCancellationTests(unittest.TestCase):
    def test_already_expired_deadline_cancels_synchronously(self) -> None:
        clock = FakeClock(NOW + timedelta(seconds=10))
        token = CancellationToken()
        thread = attach_deadline(
            token,
            NOW,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertIsNone(thread)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, DEFAULT_DEADLINE_REASON)

    def test_with_deadline_auto_cancels_with_injected_clock_and_sleeper(self) -> None:
        clock = FakeClock(NOW)
        token = CancellationToken.with_deadline(
            NOW + timedelta(seconds=10),
            clock=clock,
            sleeper=clock.sleep,
        )
        thread = token.deadline_thread
        self.assertIsNotNone(thread)
        assert thread is not None
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, DEFAULT_DEADLINE_REASON)
        self.assertEqual(clock.sleeps, [10.0])

    def test_deadline_custom_reason(self) -> None:
        clock = FakeClock(NOW)
        token = CancellationToken()
        thread = token.cancel_at(
            NOW + timedelta(seconds=2),
            clock=clock,
            reason="budget exhausted",
            sleeper=clock.sleep,
        )
        assert thread is not None
        thread.join(timeout=1.0)
        self.assertEqual(token.reason, "budget exhausted")

    def test_attach_deadline_validates_arguments(self) -> None:
        clock = FakeClock(NOW)
        with self.assertRaises(ExecutionValidationError):
            attach_deadline(object(), NOW, clock=clock)  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            attach_deadline(CancellationToken(), "tomorrow", clock=clock)  # type: ignore[arg-type]

    def test_naive_deadline_is_interpreted_as_utc(self) -> None:
        clock = FakeClock(NOW)
        token = CancellationToken.with_deadline(
            datetime(2026, 1, 1, 12, 0, 5),
            clock=clock,
            sleeper=clock.sleep,
        )
        thread = token.deadline_thread
        assert thread is not None
        thread.join(timeout=1.0)
        self.assertTrue(token.is_cancelled)


class CheckpointAndErrorTests(unittest.TestCase):
    def test_raise_if_cancelled_is_noop_for_active_and_none(self) -> None:
        raise_if_cancelled(None)
        raise_if_cancelled(CancellationToken())

    def test_raise_if_cancelled_raises_typed_error_with_reason(self) -> None:
        token = CancellationToken()
        token.cancel("operator requested")
        with self.assertRaises(CancellationError) as context:
            raise_if_cancelled(token)
        error = context.exception
        self.assertEqual(error.reason, "operator requested")
        self.assertEqual(error.code, "TASK_CANCELLED")
        self.assertEqual(error.details["reason"], "operator requested")

    def test_raise_if_cancelled_can_override_reason(self) -> None:
        token = CancellationToken()
        token.cancel("original")
        with self.assertRaises(CancellationError) as context:
            raise_if_cancelled(token, reason="checkpoint override")
        self.assertEqual(context.exception.reason, "checkpoint override")

    def test_cancellation_error_defaults_reason(self) -> None:
        error = CancellationError()
        self.assertEqual(error.reason, DEFAULT_CANCELLATION_REASON)
        self.assertIn(DEFAULT_CANCELLATION_REASON, str(error))


class CancellationRegistryTests(unittest.TestCase):
    def test_register_returns_token_and_exposes_lookup(self) -> None:
        registry = CancellationRegistry()
        token = registry.register("task-1", "run-1")
        self.assertIsInstance(token, CancellationToken)
        self.assertIs(registry.get("task-1"), token)
        self.assertIs(registry.token_for("task-1"), token)
        self.assertIn("task-1", registry)
        self.assertEqual(len(registry), 1)

    def test_register_accepts_supplied_token(self) -> None:
        registry = CancellationRegistry()
        token = CancellationToken()
        returned = registry.register_task("task-1", "run-1", token)
        self.assertIs(returned, token)

    def test_register_duplicate_returns_existing_token(self) -> None:
        registry = CancellationRegistry()
        first = registry.register("task-1", "run-1")
        second = registry.register("task-1", "run-1")
        self.assertIs(first, second)
        self.assertEqual(registry.stats().registered, 1)

    def test_register_same_task_in_different_run_is_rejected(self) -> None:
        registry = CancellationRegistry()
        registry.register("task-1", "run-1")
        with self.assertRaises(ExecutionValidationError):
            registry.register("task-1", "run-2")

    def test_register_validates_identifiers_and_token(self) -> None:
        registry = CancellationRegistry()
        for task_id, run_id in (("", "run"), ("task", ""), ("bad\nid", "run")):
            with self.subTest(task_id=task_id, run_id=run_id):
                with self.assertRaises(ExecutionValidationError):
                    registry.register(task_id, run_id)
        with self.assertRaises(ExecutionValidationError):
            registry.register("task", "run", object())  # type: ignore[arg-type]

    def test_cancel_task_cancels_registered_token(self) -> None:
        registry = CancellationRegistry()
        token = registry.register("task-1", "run-1")
        self.assertTrue(registry.cancel_task("task-1", "manual"))
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "manual")
        self.assertTrue(registry.is_cancelled("task-1"))

    def test_cancel_unknown_or_already_cancelled_task_returns_false(self) -> None:
        registry = CancellationRegistry()
        self.assertFalse(registry.cancel_task("missing"))
        registry.register("task-1", "run-1")
        self.assertTrue(registry.cancel_task("task-1"))
        self.assertFalse(registry.cancel_task("task-1"))

    def test_cancel_run_cancels_every_task_in_run_only(self) -> None:
        registry = CancellationRegistry()
        first = registry.register("task-1", "run-1")
        second = registry.register("task-2", "run-1")
        other = registry.register("task-3", "run-2")
        count = registry.cancel_run("run-1", "run aborted")
        self.assertEqual(count, 2)
        self.assertTrue(first.is_cancelled)
        self.assertTrue(second.is_cancelled)
        self.assertEqual(second.reason, "run aborted")
        self.assertFalse(other.is_cancelled)

    def test_cancel_run_unknown_returns_zero(self) -> None:
        registry = CancellationRegistry()
        self.assertEqual(registry.cancel_run("missing"), 0)

    def test_cancel_all_cancels_active_tasks(self) -> None:
        registry = CancellationRegistry()
        tokens = [registry.register(f"task-{index}", f"run-{index}") for index in range(3)]
        self.assertEqual(registry.cancel_all("shutdown"), 3)
        self.assertTrue(all(token.is_cancelled for token in tokens))

    def test_tasks_for_run_returns_sorted_task_ids(self) -> None:
        registry = CancellationRegistry()
        registry.register("b", "run-1")
        registry.register("a", "run-1")
        self.assertEqual(registry.tasks_for_run("run-1"), ["a", "b"])
        self.assertEqual(registry.tasks_for_run("missing"), [])

    def test_cleanup_removes_task_and_updates_stats(self) -> None:
        registry = CancellationRegistry()
        registry.register("task-1", "run-1")
        self.assertTrue(registry.cleanup("task-1"))
        self.assertFalse(registry.cleanup("task-1"))
        self.assertIsNone(registry.get("task-1"))
        self.assertEqual(registry.tasks_for_run("run-1"), [])
        stats = registry.stats()
        self.assertEqual(stats.registered, 1)
        self.assertEqual(stats.completed, 1)
        self.assertEqual(stats.active, 0)

    def test_cleanup_allows_task_re_registration(self) -> None:
        registry = CancellationRegistry()
        first = registry.register("task-1", "run-1")
        registry.cleanup_task("task-1")
        second = registry.register("task-1", "run-2")
        self.assertIsNot(first, second)
        self.assertFalse(second.is_cancelled)

    def test_cleanup_run_removes_all_tasks(self) -> None:
        registry = CancellationRegistry()
        registry.register("task-1", "run-1")
        registry.register("task-2", "run-1")
        registry.register("task-3", "run-2")
        self.assertEqual(registry.cleanup_run("run-1"), 2)
        self.assertEqual(registry.stats().active, 1)

    def test_stats_track_cancelled_and_call_counts(self) -> None:
        registry = CancellationRegistry()
        registry.register("task-1", "run-1")
        registry.register("task-2", "run-1")
        registry.cancel_task("task-1")
        registry.cancel_run("run-1")
        stats = registry.stats()
        self.assertEqual(stats.registered, 2)
        self.assertEqual(stats.cancelled, 2)
        self.assertEqual(stats.task_cancel_calls, 1)
        self.assertEqual(stats.run_cancel_calls, 1)
        self.assertEqual(stats.runs, 1)
        self.assertEqual(stats["active"], 2)
        self.assertEqual(len(stats), 7)
        self.assertEqual(stats.get("completed"), 0)

    def test_registry_stats_mapping_helpers(self) -> None:
        stats = CancellationRegistry().stats()
        self.assertIn("registered", stats)
        self.assertEqual(list(stats), list(stats.as_dict()))
        self.assertIsNone(stats.get("missing"))
        with self.assertRaises(KeyError):
            _ = stats["missing"]

    def test_registry_deadline_cancels_registered_token(self) -> None:
        clock = FakeClock(NOW)
        registry = CancellationRegistry(clock=clock, sleeper=clock.sleep)
        token = registry.register(
            "task-1",
            "run-1",
            deadline=NOW + timedelta(seconds=3),
        )
        thread = token.deadline_thread
        assert thread is not None
        thread.join(timeout=1.0)
        self.assertTrue(token.is_cancelled)

    def test_concurrent_register_and_cleanup_is_thread_safe(self) -> None:
        registry = CancellationRegistry()
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(worker_index: int) -> None:
            try:
                for iteration in range(25):
                    task_id = f"task-{worker_index}-{iteration}"
                    registry.register(task_id, f"run-{worker_index}")
                    registry.cancel_task(task_id)
                    registry.cleanup(task_id)
            except BaseException as exc:  # pragma: no cover - assertion helper
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2.0)
        self.assertEqual(errors, [])
        stats = registry.stats()
        self.assertEqual(stats.registered, 100)
        self.assertEqual(stats.completed, 100)
        self.assertEqual(stats.active, 0)


if __name__ == "__main__":
    unittest.main()

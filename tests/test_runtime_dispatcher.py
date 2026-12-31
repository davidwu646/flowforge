from __future__ import annotations

import threading
import unittest

from flowforge.runtime import (
    ConfigurationError,
    DuplicateRunError,
    ErrorKind,
    ExecutionResult,
    ExecutionStatus,
    FatalError,
    Lease,
    LeaseExpiredError,
    LeaseLostError,
    RetryPolicy,
    RetryableError,
    RunContext,
    RunDispatcher,
    RunNotFoundError,
    RunStatus,
    RuntimeEventType,
    submit_run,
    cancel_run,
)


class FakeClock:
    def __init__(self, current: float = 100.0) -> None:
        self.current = float(current)

    def now(self) -> float:
        return self.current

    def advance(self, seconds: float) -> float:
        self.current += seconds
        return self.current


class FakeSemaphore:
    def __init__(self, value: int = 1) -> None:
        self.value = value
        self.acquire_calls: list[tuple[bool, ...]] = []
        self.release_calls = 0

    def acquire(self, blocking: bool = True) -> bool:
        self.acquire_calls.append((blocking,))
        if self.value <= 0:
            return False
        self.value -= 1
        return True

    def release(self) -> None:
        self.release_calls += 1
        self.value += 1


class PositionalSemaphore:
    def __init__(self, value: int = 1) -> None:
        self.value = value
        self.release_calls = 0

    def acquire(self, flag: bool) -> bool:
        if self.value <= 0:
            return False
        self.value -= 1
        return True

    def release(self) -> None:
        self.release_calls += 1
        self.value += 1


class LeaseTests(unittest.TestCase):
    def test_lease_generates_identifier_and_matches_credentials(self) -> None:
        lease = Lease("r", "owner", "tok", 1, 10.0, 20.0, 10.0)
        self.assertEqual(lease.lease_id, "r:1:tok")
        self.assertTrue(lease.matches())
        self.assertTrue(lease.matches("owner", "tok"))
        self.assertFalse(lease.matches(owner="other"))
        self.assertFalse(lease.matches(token="other"))

    def test_lease_expiry_and_remaining(self) -> None:
        lease = Lease("r", "owner", "tok", 1, 10.0, 20.0, 10.0)
        self.assertFalse(lease.is_expired(19.99))
        self.assertTrue(lease.is_expired(20.0))
        self.assertEqual(lease.remaining(12.5), 7.5)
        self.assertEqual(lease.remaining(25.0), 0.0)

    def test_lease_rejects_empty_identity_fields(self) -> None:
        for args in (("", "o", "t"), ("r", "", "t"), ("r", "o", "")):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    Lease(*args, 1, 0.0, 1.0, 0.0)

    def test_lease_rejects_expiry_before_claim_time(self) -> None:
        with self.assertRaises(ValueError):
            Lease("r", "o", "t", 1, 10.0, 9.0, 10.0)


class DispatcherConstructionTests(unittest.TestCase):
    def test_dispatcher_rejects_non_callable_executor(self) -> None:
        with self.assertRaises(ConfigurationError):
            RunDispatcher(object())

    def test_dispatcher_rejects_invalid_lease_ttl(self) -> None:
        for value in (0, -1, True, "5", float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError):
                    RunDispatcher(lambda ctx: None, lease_ttl=value)

    def test_dispatcher_rejects_invalid_max_concurrency(self) -> None:
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError):
                    RunDispatcher(lambda ctx: None, max_concurrency=value)

    def test_dispatcher_rejects_invalid_semaphore(self) -> None:
        with self.assertRaises(ConfigurationError):
            RunDispatcher(lambda ctx: None, semaphore=object())

    def test_dispatcher_exposes_configuration_and_initial_stats(self) -> None:
        policy = RetryPolicy(max_attempts=4)
        dispatcher = RunDispatcher(lambda ctx: None, lease_ttl=12, max_concurrency=2, retry_policy=policy)
        self.assertEqual(dispatcher.lease_ttl, 12.0)
        self.assertEqual(dispatcher.max_concurrency, 2)
        self.assertIs(dispatcher.retry_policy, policy)
        self.assertEqual(dispatcher.in_flight, 0)
        self.assertEqual(dispatcher.available_slots, 2)
        self.assertEqual(dispatcher.stats()["total"], 0)


class SubmitAndIdempotencyTests(unittest.TestCase):
    def test_submit_creates_queued_record_with_all_fields(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=clock)
        record = dispatcher.submit(
            {"workflow_id": "wf"},
            inputs={"a": 1},
            priority=3,
            max_attempts=2,
            timeout=5,
            metadata={"source": "test"},
        )
        self.assertEqual(record.status, RunStatus.QUEUED)
        self.assertEqual(record.workflow_id, "wf")
        self.assertEqual(record.inputs, {"a": 1})
        self.assertEqual(record.priority, 3)
        self.assertEqual(record.max_attempts, 2)
        self.assertEqual(record.timeout, 5.0)
        self.assertEqual(record.metadata, {"source": "test"})
        self.assertEqual(record.submitted_at, 100.0)
        self.assertEqual(record.available_at, 100.0)
        self.assertEqual(record.attempt, 0)
        self.assertTrue(record.queued)
        self.assertFalse(record.active)
        self.assertFalse(record.terminal)

    def test_submit_generates_unique_run_ids_and_sequences(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        first = dispatcher.submit("wf")
        second = dispatcher.submit("wf")
        self.assertNotEqual(first.run_id, second.run_id)
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)

    def test_submit_accepts_explicit_run_id(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="custom")
        self.assertEqual(record.run_id, "custom")
        self.assertIs(dispatcher.get("custom"), record)

    def test_submit_duplicate_explicit_run_id_raises(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="duplicate")
        with self.assertRaises(DuplicateRunError):
            dispatcher.submit("wf", run_id="duplicate")

    def test_idempotent_submit_returns_original_record(self) -> None:
        events: list = []
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock(), event_callback=events)
        first = dispatcher.submit("wf-1", idempotency_key="key-1", priority=1)
        second = dispatcher.submit("wf-2", idempotency_key="key-1", priority=9, run_id="ignored")
        self.assertIs(first, second)
        self.assertEqual(second.workflow, "wf-1")
        self.assertEqual(dispatcher.stats()["total"], 1)
        self.assertEqual([event.type for event in events], [RuntimeEventType.RUN_SUBMITTED])

    def test_find_by_idempotency_key(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        self.assertIsNone(dispatcher.find_by_idempotency_key("missing"))
        record = dispatcher.submit("wf", idempotency_key="key")
        self.assertIs(dispatcher.find_by_idempotency_key("key"), record)

    def test_submit_validates_arguments(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        cases = (
            {"priority": True},
            {"max_attempts": 0},
            {"timeout": 0},
            {"idempotency_key": ""},
            {"run_id": ""},
            {"inputs": []},
            {"metadata": []},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ConfigurationError):
                    dispatcher.submit("wf", **kwargs)

    def test_submit_helpers_delegate(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        record = submit_run(dispatcher, {"id": "wf"}, run_id="helper")
        self.assertEqual(record.workflow_id, "wf")
        self.assertTrue(cancel_run(dispatcher, "helper", reason="later"))
        self.assertEqual(record.status, RunStatus.CANCELLED)

    def test_run_record_to_dict_and_properties(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=clock)
        record = dispatcher.submit({"id": "wf"}, run_id="r", metadata={"m": 1})
        lease = dispatcher.claim(owner="worker", now=100.0)
        data = record.to_dict()
        self.assertEqual(data["run_id"], "r")
        self.assertEqual(data["workflow_id"], "wf")
        self.assertEqual(data["status"], "leased")
        self.assertEqual(data["lease"], lease.lease_id)
        self.assertEqual(data["metadata"], {"m": 1})
        self.assertEqual(record.id, "r")

    def test_list_runs_and_queued_count(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        first = dispatcher.submit("wf", run_id="a")
        dispatcher.submit("wf", run_id="b")
        dispatcher.cancel("b")
        self.assertEqual(dispatcher.queued_count(), 1)
        self.assertEqual([record.run_id for record in dispatcher.list_runs()], ["a", "b"])
        self.assertEqual([record.run_id for record in dispatcher.list_runs(status="queued")], ["a"])
        self.assertIs(dispatcher.list_runs(status=RunStatus.QUEUED)[0], first)


class PriorityTests(unittest.TestCase):
    def test_priority_queue_orders_by_priority_then_sequence(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        low = dispatcher.submit("wf", run_id="low", priority=1)
        high_first = dispatcher.submit("wf", run_id="high-1", priority=5)
        high_second = dispatcher.submit("wf", run_id="high-2", priority=5)
        self.assertEqual(
            [record.run_id for record in dispatcher.priority_queue],
            [high_first.run_id, high_second.run_id, low.run_id],
        )

    def test_claim_takes_highest_priority_run(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="low", priority=1)
        dispatcher.submit("wf", run_id="high", priority=10)
        lease = dispatcher.claim(now=100.0)
        self.assertEqual(lease.run_id, "high")

    def test_priority_ties_use_submission_order(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="first", priority=2)
        dispatcher.submit("wf", run_id="second", priority=2)
        self.assertEqual(dispatcher.claim(now=100.0).run_id, "first")

    def test_priority_queue_excludes_future_retry_wait(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: (_ for _ in ()).throw(RetryableError("x")), clock=clock)
        dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(dispatcher.priority_queue, ())
        clock.advance(1.0)
        self.assertEqual([record.run_id for record in dispatcher.priority_queue], ["r"])


class ClaimHeartbeatAndLeaseTests(unittest.TestCase):
    def test_claim_creates_lease_and_marks_run_leased(self) -> None:
        events: list = []
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock(), event_callback=events)
        record = dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(owner="worker-1", now=100.0, ttl=7.0)
        self.assertEqual(lease.run_id, "r")
        self.assertEqual(lease.owner, "worker-1")
        self.assertEqual(lease.attempt, 1)
        self.assertEqual(lease.claimed_at, 100.0)
        self.assertEqual(lease.expires_at, 107.0)
        self.assertEqual(lease.heartbeat_at, 100.0)
        self.assertEqual(record.status, RunStatus.LEASED)
        self.assertEqual(record.attempts, 1)
        self.assertIs(record.lease, lease)
        self.assertEqual(dispatcher.in_flight, 1)
        self.assertEqual([event.type for event in events], [RuntimeEventType.RUN_SUBMITTED, RuntimeEventType.RUN_CLAIMED])

    def test_claim_returns_none_when_empty(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        self.assertIsNone(dispatcher.claim(now=100.0))

    def test_claim_validates_owner_and_ttl(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf")
        with self.assertRaises(ConfigurationError):
            dispatcher.claim(owner="")
        with self.assertRaises(ConfigurationError):
            dispatcher.claim(owner="w", ttl=0)

    def test_heartbeat_with_lease_extends_expiry(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(now=100.0, ttl=10.0)
        renewed = dispatcher.heartbeat(lease, now=105.0, ttl=20.0)
        self.assertEqual(renewed.token, lease.token)
        self.assertEqual(renewed.lease_id, lease.lease_id)
        self.assertEqual(renewed.claimed_at, 100.0)
        self.assertEqual(renewed.heartbeat_at, 105.0)
        self.assertEqual(renewed.expires_at, 125.0)
        self.assertIs(record.lease, renewed)

    def test_heartbeat_with_run_id_and_token(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(now=100.0, ttl=10.0)
        renewed = dispatcher.heartbeat("r", token=lease.token, owner=lease.owner, now=102.0)
        self.assertEqual(renewed.expires_at, 132.0)

    def test_heartbeat_with_run_id_requires_token(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        dispatcher.claim(now=100.0)
        with self.assertRaises(ConfigurationError):
            dispatcher.heartbeat("r", now=101.0)

    def test_heartbeat_rejects_wrong_token(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(now=100.0)
        with self.assertRaises(LeaseLostError):
            dispatcher.heartbeat("r", token="wrong", now=101.0)

    def test_heartbeat_rejects_wrong_owner(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(now=100.0)
        with self.assertRaises(LeaseLostError):
            dispatcher.heartbeat(lease, owner="intruder", now=101.0)

    def test_heartbeat_rejects_expired_lease(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        lease = dispatcher.claim(now=100.0, ttl=10.0)
        with self.assertRaises(LeaseExpiredError):
            dispatcher.heartbeat(lease, now=110.0)

    def test_expire_leases_requeues_run_before_max_attempts(self) -> None:
        events: list = []
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: None, clock=clock, event_callback=events)
        record = dispatcher.submit("wf", run_id="r", max_attempts=2)
        old_lease = dispatcher.claim(now=100.0, ttl=10.0)
        clock.current = 111.0
        expired = dispatcher.expire_leases(now=111.0)
        self.assertEqual(expired, (record,))
        self.assertIsNone(record.lease)
        self.assertEqual(record.status, RunStatus.QUEUED)
        self.assertEqual(record.retry_at, 111.0)
        self.assertEqual(record.error, "lease expired")
        self.assertEqual(record.error_kind, ErrorKind.RETRYABLE)
        self.assertEqual(dispatcher.in_flight, 0)
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_SUBMITTED,
                RuntimeEventType.RUN_CLAIMED,
                RuntimeEventType.LEASE_EXPIRED,
                RuntimeEventType.RUN_RETRY_SCHEDULED,
            ],
        )
        new_lease = dispatcher.claim(now=111.0)
        self.assertEqual(new_lease.attempt, 2)
        self.assertNotEqual(new_lease.token, old_lease.token)

    def test_expire_leases_fails_after_max_attempts(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r", max_attempts=1)
        dispatcher.claim(now=100.0, ttl=5.0)
        expired = dispatcher.expire_leases(now=105.0)
        self.assertEqual(expired, (record,))
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertEqual(record.error, "lease expired")
        self.assertEqual(record.error_kind, ErrorKind.RETRYABLE)
        self.assertTrue(record.terminal)
        self.assertEqual(dispatcher.in_flight, 0)

    def test_expire_leases_returns_empty_tuple_when_none_expired(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf")
        dispatcher.claim(now=100.0, ttl=10.0)
        self.assertEqual(dispatcher.expire_leases(now=109.0), ())

    def test_cancelled_leased_run_finishes_cancelled_on_expiry(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.claim(now=100.0, ttl=5.0)
        dispatcher.cancel("r", reason="stop")
        dispatcher.expire_leases(now=105.0)
        self.assertEqual(record.status, RunStatus.CANCELLED)
        self.assertTrue(record.cancel_requested)
        self.assertEqual(dispatcher.in_flight, 0)

    def test_execute_claimed_rejects_expired_or_stale_lease(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r", max_attempts=2)
        lease = dispatcher.claim(now=100.0, ttl=5.0)
        with self.assertRaises(LeaseExpiredError):
            dispatcher.execute_claimed(lease, now=105.0)
        dispatcher.expire_leases(now=105.0)
        dispatcher.claim(now=105.0)
        with self.assertRaises(LeaseLostError):
            dispatcher.execute_claimed(lease, now=106.0)


class CancelTests(unittest.TestCase):
    def test_cancel_queued_run_immediately(self) -> None:
        events: list = []
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: None, clock=clock, event_callback=events)
        record = dispatcher.submit("wf", run_id="r")
        self.assertTrue(dispatcher.cancel("r", reason="user requested"))
        self.assertEqual(record.status, RunStatus.CANCELLED)
        self.assertTrue(record.cancel_requested)
        self.assertEqual(record.error, "user requested")
        self.assertEqual(record.error_kind, ErrorKind.CANCELLED)
        self.assertEqual(record.finished_at, 100.0)
        self.assertEqual(events[-1].type, RuntimeEventType.RUN_CANCELLED)

    def test_cancel_terminal_run_returns_false(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        dispatcher.submit("wf", run_id="r")
        dispatcher.cancel("r")
        self.assertFalse(dispatcher.cancel("r"))

    def test_cancel_unknown_run_raises(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        with self.assertRaises(RunNotFoundError):
            dispatcher.cancel("missing")

    def test_cancel_retry_wait_run(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: (_ for _ in ()).throw(RetryableError("again")), clock=clock)
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.RETRY_WAIT)
        self.assertTrue(dispatcher.cancel("r"))
        self.assertEqual(record.status, RunStatus.CANCELLED)

    def test_cancel_running_run_observed_by_checkpoint(self) -> None:
        def execute(context: RunContext) -> str:
            dispatcher.cancel(context.run_id, reason="interrupt")
            context.checkpoint()
            return "unreachable"

        dispatcher = RunDispatcher(execute, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r")
        result = dispatcher.run_once(now=100.0)
        self.assertIs(result, record)
        self.assertEqual(record.status, RunStatus.CANCELLED)
        self.assertEqual(record.error_kind, ErrorKind.CANCELLED)

    def test_cancel_running_run_observed_after_handler_returns(self) -> None:
        holder: dict[str, RunDispatcher] = {}

        def execute(context: RunContext) -> str:
            holder["dispatcher"].cancel(context.run_id)
            return "finished"

        dispatcher = RunDispatcher(execute, clock=FakeClock())
        holder["dispatcher"] = dispatcher
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.CANCELLED)
        self.assertIsNone(record.result)


class RetryAndBackoffTests(unittest.TestCase):
    def test_retryable_error_schedules_retry_with_base_delay(self) -> None:
        events: list = []
        clock = FakeClock()
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("temporary")),
            clock=clock,
            retry_policy=RetryPolicy(max_attempts=3, base_delay=2.0, multiplier=2.0, max_delay=10.0),
            event_callback=events,
        )
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.RETRY_WAIT)
        self.assertEqual(record.attempts, 1)
        self.assertEqual(record.retry_at, 102.0)
        self.assertEqual(record.available_at, 102.0)
        self.assertEqual(record.error_kind, ErrorKind.RETRYABLE)
        self.assertIn("RetryableError: temporary", record.error)
        self.assertEqual(dispatcher.in_flight, 0)
        self.assertEqual(events[-1].type, RuntimeEventType.RUN_RETRY_SCHEDULED)
        self.assertEqual(events[-1].data["delay"], 2.0)

    def test_retry_is_not_claimable_before_available_time(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("temporary")),
            clock=clock,
        )
        dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertIsNone(dispatcher.run_once(now=100.5))

    def test_retry_runs_and_succeeds_on_later_attempt(self) -> None:
        attempts = {"count": 0}

        def execute(context: RunContext) -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RetryableError("again")
            return f"ok-{context.attempt}"

        clock = FakeClock()
        dispatcher = RunDispatcher(execute, clock=clock)
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        clock.current = 101.0
        dispatcher.run_once(now=101.0)
        self.assertEqual(record.status, RunStatus.SUCCEEDED)
        self.assertEqual(record.attempts, 2)
        self.assertEqual(record.result, "ok-2")

    def test_exponential_backoff_respects_max_delay(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("again")),
            clock=clock,
            retry_policy=RetryPolicy(max_attempts=4, base_delay=4.0, multiplier=3.0, max_delay=5.0),
        )
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.retry_at, 104.0)
        clock.current = 104.0
        dispatcher.run_once(now=104.0)
        self.assertEqual(record.retry_at, 109.0)

    def test_retry_stops_at_max_attempts_and_fails(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("always")),
            clock=clock,
            retry_policy=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        )
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        dispatcher.run_once(now=100.0)
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertEqual(record.attempts, 3)
        self.assertEqual(record.error_kind, ErrorKind.RETRYABLE)

    def test_submit_max_attempts_overrides_dispatcher_policy(self) -> None:
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("x")),
            clock=FakeClock(),
            retry_policy=RetryPolicy(max_attempts=5),
        )
        record = dispatcher.submit("wf", max_attempts=1)
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertEqual(record.attempts, 1)

    def test_fatal_error_fails_without_retry(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: (_ for _ in ()).throw(FatalError("bad")), clock=FakeClock())
        record = dispatcher.submit("wf")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertEqual(record.error_kind, ErrorKind.FATAL)
        self.assertIn("FatalError: bad", record.error)

    def test_timeout_error_is_retryable(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: (_ for _ in ()).throw(TimeoutError("slow")), clock=FakeClock())
        record = dispatcher.submit("wf")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.RETRY_WAIT)
        self.assertEqual(record.error_kind, ErrorKind.RETRYABLE)

    def test_custom_mapping_classifier_can_make_error_retryable(self) -> None:
        class CustomError(Exception):
            pass

        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(CustomError("x")),
            clock=FakeClock(),
            exception_classifier={CustomError: ErrorKind.RETRYABLE},
        )
        record = dispatcher.submit("wf")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.RETRY_WAIT)

    def test_custom_callable_classifier_overrides_builtin_kind(self) -> None:
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("x")),
            clock=FakeClock(),
            exception_classifier=lambda error: ErrorKind.FATAL,
        )
        record = dispatcher.submit("wf")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertEqual(record.error_kind, ErrorKind.FATAL)

    def test_failed_execution_result_fails_run(self) -> None:
        failed = ExecutionResult("wf", "r", ExecutionStatus.FAILED, {}, (), 100.0, 101.0)
        dispatcher = RunDispatcher(lambda ctx: failed, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.FAILED)
        self.assertIs(record.result, failed)
        self.assertEqual(record.error_kind, ErrorKind.FATAL)

    def test_successful_execution_result_succeeds_run(self) -> None:
        succeeded = ExecutionResult("wf", "r", ExecutionStatus.SUCCEEDED, {}, (), 100.0, 101.0)
        dispatcher = RunDispatcher(lambda ctx: succeeded, clock=FakeClock())
        record = dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.SUCCEEDED)
        self.assertIs(record.result, succeeded)

    def test_pending_retry_delay_and_run_pending(self) -> None:
        clock = FakeClock()
        dispatcher = RunDispatcher(lambda ctx: (_ for _ in ()).throw(RetryableError("x")), clock=clock)
        record = dispatcher.submit("wf", run_id="r")
        self.assertIsNone(dispatcher.pending_retry_delay("r", now=100.0))
        dispatcher.run_once(now=100.0)
        self.assertEqual(dispatcher.pending_retry_delay("r", now=100.25), 0.75)
        processed = dispatcher.run_pending(owner="batch", now=100.0)
        self.assertEqual(processed, ())

    def test_run_pending_processes_ready_runs_and_respects_max_runs(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock())
        for index in range(3):
            dispatcher.submit("wf", run_id=f"r{index}")
        processed = dispatcher.run_pending(owner="batch", max_runs=2, now=100.0)
        self.assertEqual(len(processed), 2)
        self.assertTrue(all(record.status is RunStatus.SUCCEEDED for record in processed))
        self.assertEqual(dispatcher.queued_count(), 1)

    def test_run_pending_validates_max_runs(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock())
        for value in (0, -1, True, 1.2):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError):
                    dispatcher.run_pending(max_runs=value)

    def test_zero_argument_executor_is_supported(self) -> None:
        dispatcher = RunDispatcher(lambda: "zero", clock=FakeClock())
        record = dispatcher.submit("wf")
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.result, "zero")
        self.assertEqual(record.status, RunStatus.SUCCEEDED)


class RunContextTests(unittest.TestCase):
    def test_context_exposes_run_metadata_and_remaining_time(self) -> None:
        captured: dict[str, RunContext] = {}

        def execute(context: RunContext) -> str:
            captured["context"] = context
            return "ok"

        dispatcher = RunDispatcher(execute, clock=FakeClock())
        dispatcher.submit("wf", run_id="r", inputs={"x": 1}, priority=4, timeout=8.0, metadata={"a": 2})
        dispatcher.run_once(now=100.0)
        context = captured["context"]
        self.assertEqual(context.run_id, "r")
        self.assertEqual(context.workflow, "wf")
        self.assertEqual(context.inputs, {"x": 1})
        self.assertEqual(context.metadata, {"a": 2})
        self.assertEqual(context.priority, 4)
        self.assertEqual(context.attempt, 1)
        self.assertEqual(context.started_at, 100.0)
        self.assertEqual(context.deadline, 108.0)
        self.assertEqual(context.remaining(), 8.0)
        self.assertFalse(context.is_cancelled())

    def test_context_heartbeat_updates_local_lease(self) -> None:
        captured: dict[str, Lease] = {}

        def execute(context: RunContext) -> str:
            captured["lease"] = context.heartbeat(ttl=20.0)
            self.assertGreater(context.remaining(), 0)
            return "ok"

        dispatcher = RunDispatcher(execute, clock=FakeClock())
        dispatcher.submit("wf", run_id="r", timeout=30.0)
        dispatcher.run_once(now=100.0)
        self.assertEqual(captured["lease"].expires_at, 120.0)

    def test_context_timeout_error_is_retryable(self) -> None:
        clock = FakeClock()

        def execute(context: RunContext) -> str:
            clock.advance(11.0)
            context.checkpoint()
            return "unreachable"

        dispatcher = RunDispatcher(execute, clock=clock)
        record = dispatcher.submit("wf", run_id="r", timeout=5.0)
        dispatcher.run_once(now=100.0)
        self.assertEqual(record.status, RunStatus.RETRY_WAIT)
        self.assertIn("TimeoutError", record.error)

    def test_context_remaining_clamps_to_zero(self) -> None:
        clock = FakeClock()
        captured: dict[str, float] = {}

        def execute(context: RunContext) -> str:
            clock.advance(20.0)
            captured["remaining"] = context.remaining()
            return "ok"

        dispatcher = RunDispatcher(execute, clock=clock)
        dispatcher.submit("wf", timeout=5.0)
        dispatcher.run_once(now=100.0)
        self.assertEqual(captured["remaining"], 0.0)


class ConcurrencyTests(unittest.TestCase):
    def test_max_concurrency_one_allows_only_one_in_flight(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock(), max_concurrency=1)
        dispatcher.submit("wf", run_id="first")
        dispatcher.submit("wf", run_id="second")
        lease = dispatcher.claim(now=100.0)
        self.assertEqual(lease.run_id, "first")
        self.assertIsNone(dispatcher.claim(now=100.0))
        self.assertEqual(dispatcher.in_flight, 1)
        self.assertEqual(dispatcher.available_slots, 0)
        dispatcher.execute_claimed(lease, now=100.0)
        self.assertEqual(dispatcher.in_flight, 0)
        next_lease = dispatcher.claim(now=100.0)
        self.assertEqual(next_lease.run_id, "second")

    def test_max_concurrency_two_tracks_slots(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock(), max_concurrency=2)
        dispatcher.submit("wf", run_id="a")
        dispatcher.submit("wf", run_id="b")
        dispatcher.submit("wf", run_id="c")
        lease_a = dispatcher.claim(now=100.0)
        lease_b = dispatcher.claim(now=100.0)
        self.assertIsNone(dispatcher.claim(now=100.0))
        self.assertEqual(dispatcher.in_flight, 2)
        dispatcher.execute_claimed(lease_a, now=100.0)
        self.assertEqual(dispatcher.claim(now=100.0).run_id, "c")
        dispatcher.execute_claimed(lease_b, now=100.0)

    def test_semaphore_limits_claims_and_is_released(self) -> None:
        semaphore = FakeSemaphore(1)
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock(), semaphore=semaphore)
        dispatcher.submit("wf", run_id="a")
        dispatcher.submit("wf", run_id="b")
        lease = dispatcher.claim(now=100.0)
        self.assertIsNone(dispatcher.claim(now=100.0))
        self.assertEqual(semaphore.acquire_calls, [(False,), (False,)])
        dispatcher.execute_claimed(lease, now=100.0)
        self.assertEqual(semaphore.release_calls, 1)
        self.assertEqual(dispatcher.claim(now=100.0).run_id, "b")

    def test_semaphore_accepting_only_positional_flag_is_supported(self) -> None:
        semaphore = PositionalSemaphore(1)
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock(), semaphore=semaphore)
        dispatcher.submit("wf", run_id="a")
        dispatcher.submit("wf", run_id="b")
        dispatcher.claim(now=100.0)
        self.assertIsNone(dispatcher.claim(now=100.0))

    def test_semaphore_is_released_when_run_schedules_retry(self) -> None:
        semaphore = FakeSemaphore(1)
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("x")),
            clock=FakeClock(),
            semaphore=semaphore,
        )
        dispatcher.submit("wf", run_id="a")
        dispatcher.run_once(now=100.0)
        self.assertEqual(semaphore.value, 1)
        self.assertEqual(dispatcher.in_flight, 0)

    def test_max_concurrency_is_enforced_across_threads(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock(), max_concurrency=2)
        for index in range(8):
            dispatcher.submit("wf", run_id=f"r{index}")
        barrier = threading.Barrier(8)
        leases: list[Lease | None] = []
        lock = threading.Lock()

        def claim(index: int) -> None:
            barrier.wait()
            lease = dispatcher.claim(owner=f"worker-{index}", now=100.0)
            with lock:
                leases.append(lease)

        threads = [threading.Thread(target=claim, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2.0)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sum(lease is not None for lease in leases), 2)
        self.assertEqual(dispatcher.in_flight, 2)

    def test_failed_execution_releases_concurrency_slot(self) -> None:
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(FatalError("bad")),
            clock=FakeClock(),
            max_concurrency=1,
        )
        dispatcher.submit("wf", run_id="a")
        dispatcher.run_once(now=100.0)
        self.assertEqual(dispatcher.available_slots, 1)
        self.assertEqual(dispatcher.in_flight, 0)

    def test_stats_reports_status_totals(self) -> None:
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock(), max_concurrency=2)
        dispatcher.submit("wf", run_id="done")
        dispatcher.submit("wf", run_id="queued")
        dispatcher.run_once(now=100.0)
        stats = dispatcher.stats()
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats[RunStatus.SUCCEEDED.value], 1)
        self.assertEqual(stats[RunStatus.QUEUED.value], 1)
        self.assertEqual(stats["in_flight"], 0)


class EventSequenceTests(unittest.TestCase):
    def test_successful_run_event_sequence(self) -> None:
        events: list = []
        dispatcher = RunDispatcher(lambda ctx: "ok", clock=FakeClock(), event_callback=events)
        dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_SUBMITTED,
                RuntimeEventType.RUN_CLAIMED,
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.RUN_FINISHED,
            ],
        )
        self.assertEqual([event.attempt for event in events], [0, 1, 1, 1])
        self.assertEqual(events[-1].data["status"], "succeeded")

    def test_retry_event_sequence(self) -> None:
        events: list = []
        dispatcher = RunDispatcher(
            lambda ctx: (_ for _ in ()).throw(RetryableError("x")),
            clock=FakeClock(),
            event_callback=lambda event: events.append(event),
        )
        dispatcher.submit("wf", run_id="r")
        dispatcher.run_once(now=100.0)
        self.assertEqual(
            [event.type for event in events],
            [
                RuntimeEventType.RUN_SUBMITTED,
                RuntimeEventType.RUN_CLAIMED,
                RuntimeEventType.RUN_STARTED,
                RuntimeEventType.RUN_RETRY_SCHEDULED,
            ],
        )

    def test_cancel_queued_event_sequence(self) -> None:
        events: list = []
        dispatcher = RunDispatcher(lambda ctx: None, clock=FakeClock(), event_callback=events)
        dispatcher.submit("wf", run_id="r")
        dispatcher.cancel("r")
        self.assertEqual(
            [event.type for event in events],
            [RuntimeEventType.RUN_SUBMITTED, RuntimeEventType.RUN_CANCELLED],
        )


if __name__ == "__main__":
    unittest.main()

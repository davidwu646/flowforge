"""Standard-library tests for distributed worker leases and heartbeats."""

from __future__ import annotations

import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event, Lock, Thread
from typing import Any

from flowforge import (
    FencingTokenError,
    HeartbeatLostError,
    HeartbeatMonitor,
    HeartbeatRecord,
    InMemoryLeaseManager,
    LeaseConflictError,
    LeaseExpiredError,
    LeaseManager,
    TaskAlreadyClaimedError,
    TaskClaim,
    WorkerLease,
    WorkerRuntime,
    WorkerStoppingError,
    WorkerValidationError,
)
from flowforge.queue import InMemoryQueue, QueueTask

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


class WorkerModelTests(unittest.TestCase):
    def test_models_validate_inputs_and_are_immutable(self) -> None:
        lease = WorkerLease(
            resource="worker:orders",
            worker_id="worker-1",
            fencing_token=1,
            acquired_at=NOW,
            expires_at=NOW + timedelta(seconds=30),
        )
        self.assertEqual(lease.ttl, timedelta(seconds=30))
        with self.assertRaises(FrozenInstanceError):
            lease.fencing_token = 2  # type: ignore[misc]

        invalid_arguments: list[dict[str, Any]] = [
            {"resource": " ", "worker_id": "w", "fencing_token": 1},
            {"resource": "r", "worker_id": "", "fencing_token": 1},
            {"resource": "r", "worker_id": "w", "fencing_token": 0},
            {"resource": "r", "worker_id": "w", "fencing_token": True},
            {"resource": "r", "worker_id": "w", "fencing_token": 1, "naive": True},
            {"resource": "r", "worker_id": "w", "fencing_token": 1, "reverse": True},
        ]
        for arguments in invalid_arguments:
            with self.subTest(arguments=arguments):
                kwargs: dict[str, Any] = {
                    "resource": arguments["resource"],
                    "worker_id": arguments["worker_id"],
                    "fencing_token": arguments["fencing_token"],
                    "acquired_at": NOW,
                    "expires_at": NOW + timedelta(seconds=30),
                }
                if arguments.get("naive"):
                    kwargs["acquired_at"] = datetime(2026, 1, 1, 12, 0)
                if arguments.get("reverse"):
                    kwargs["expires_at"] = NOW
                with self.assertRaises(WorkerValidationError):
                    WorkerLease(**kwargs)

        with self.assertRaises(WorkerValidationError):
            TaskClaim(
                task_id="task-1",
                resource="r",
                worker_id="w",
                fencing_token=1,
                claimed_at=NOW,
                lease_expires_at=NOW,
            )

    def test_worker_lease_expiry_boundary(self) -> None:
        lease = WorkerLease(
            resource="r",
            worker_id="w",
            fencing_token=1,
            acquired_at=NOW,
            expires_at=NOW + timedelta(seconds=10),
        )
        self.assertFalse(lease.is_expired(NOW + timedelta(seconds=9.999)))
        self.assertTrue(lease.is_expired(NOW + timedelta(seconds=10)))


class InMemoryLeaseManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.manager = InMemoryLeaseManager(default_ttl=30, clock=self.clock)

    def test_manager_satisfies_protocol_and_acquire_is_idempotent_for_owner(self) -> None:
        self.assertIsInstance(self.manager, LeaseManager)
        lease = self.manager.acquire("orders", "worker-1")
        again = self.manager.acquire("orders", "worker-1", ttl=99)
        self.assertEqual(lease, again)
        self.assertEqual(lease.fencing_token, 1)
        self.assertEqual(self.manager.validate(lease), lease)
        self.assertEqual(self.manager.lease_for("orders"), lease)

    def test_concurrent_acquire_has_a_single_winner(self) -> None:
        workers = 12
        barrier = Barrier(workers)

        def acquire(index: int) -> Any:
            barrier.wait()
            try:
                return self.manager.acquire("shared", f"worker-{index}")
            except LeaseConflictError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(acquire, range(workers)))
        winners = [result for result in results if isinstance(result, WorkerLease)]
        conflicts = [result for result in results if isinstance(result, LeaseConflictError)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), workers - 1)
        self.assertEqual(winners[0].fencing_token, 1)

    def test_renew_extends_expiry_and_rejects_expired_lease(self) -> None:
        lease = self.manager.acquire("orders", "worker-1", ttl=10)
        self.clock.advance(5)
        renewed = self.manager.renew(lease, ttl=20)
        self.assertEqual(renewed.fencing_token, lease.fencing_token)
        self.assertEqual(renewed.acquired_at, lease.acquired_at)
        self.assertEqual(renewed.expires_at, NOW + timedelta(seconds=25))
        self.clock.advance(20)
        with self.assertRaises(LeaseExpiredError):
            self.manager.renew(renewed)
        with self.assertRaises(LeaseExpiredError):
            self.manager.validate(renewed)
        self.assertIsNone(self.manager.lease_for("orders"))

    def test_release_allows_reacquire_with_next_fencing_token(self) -> None:
        first = self.manager.acquire("orders", "worker-1")
        self.assertTrue(self.manager.release(first))
        self.assertFalse(self.manager.release(first))
        self.second = self.manager.acquire("orders", "worker-2")
        self.assertEqual(self.second.fencing_token, 2)
        with self.assertRaises(FencingTokenError):
            self.manager.renew(first)
        with self.assertRaises(FencingTokenError):
            self.manager.release(first)

    def test_expired_takeover_fences_out_old_holder(self) -> None:
        stale = self.manager.acquire("orders", "worker-1", ttl=10)
        self.clock.advance(10)
        takeover = self.manager.acquire("orders", "worker-2", ttl=10)
        self.assertEqual(takeover.fencing_token, stale.fencing_token + 1)
        with self.assertRaises(FencingTokenError):
            self.manager.renew(stale)
        with self.assertRaises(FencingTokenError):
            self.manager.release(stale)
        with self.assertRaises(FencingTokenError):
            self.manager.claim_task(stale, "task-1")
        self.assertEqual(self.manager.validate(takeover), takeover)

    def test_old_holder_rejected_before_takeover_when_expired(self) -> None:
        lease = self.manager.acquire("orders", "worker-1", ttl=10)
        self.clock.advance(10)
        with self.assertRaises(LeaseExpiredError):
            self.manager.renew(lease)
        with self.assertRaises(LeaseExpiredError):
            self.manager.release(lease)
        with self.assertRaises(LeaseExpiredError):
            self.manager.claim_task(lease, "task-1")

    def test_claim_task_binds_lease_and_rejects_stale_token(self) -> None:
        lease = self.manager.acquire("orders", "worker-1")
        claim = self.manager.claim_task(lease, "task-1", queue_receipt="receipt-1")
        self.assertEqual(claim.fencing_token, lease.fencing_token)
        self.assertEqual(claim.worker_id, "worker-1")
        self.assertEqual(claim.resource, "orders")
        self.assertEqual(claim.queue_receipt, "receipt-1")
        self.clock.advance(30)
        new_lease = self.manager.acquire("orders", "worker-2")
        with self.assertRaises(FencingTokenError):
            self.manager.claim_task(lease, "task-2")
        self.assertEqual(new_lease.fencing_token, 2)

    def test_concurrent_claim_task_has_single_winner(self) -> None:
        lease = self.manager.acquire("orders", "worker-1")
        workers = 16
        barrier = Barrier(workers)

        def claim(_: int) -> Any:
            barrier.wait()
            try:
                return self.manager.claim_task(lease, "task-1")
            except TaskAlreadyClaimedError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(claim, range(workers)))
        winners = [result for result in results if isinstance(result, TaskClaim)]
        conflicts = [
            result for result in results if isinstance(result, TaskAlreadyClaimedError)
        ]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), workers - 1)

    def test_task_takeover_after_lease_expiry_and_stale_release_rejected(self) -> None:
        stale_lease = self.manager.acquire("orders", "worker-1", ttl=10)
        stale_claim = self.manager.claim_task(stale_lease, "task-1")
        self.clock.advance(10)
        new_lease = self.manager.acquire("orders", "worker-2", ttl=10)
        new_claim = self.manager.claim_task(new_lease, "task-1")
        self.assertEqual(new_claim.fencing_token, 2)
        with self.assertRaises(FencingTokenError):
            self.manager.release_task(stale_claim)
        self.assertTrue(self.manager.release_task(new_claim))

    def test_release_task_is_token_bound_and_idempotent(self) -> None:
        lease = self.manager.acquire("orders", "worker-1")
        first = self.manager.claim_task(lease, "task-1")
        self.assertTrue(self.manager.release_task(first))
        self.assertFalse(self.manager.release_task(first))
        second = self.manager.claim_task(lease, "task-1")
        self.assertNotEqual(first.claim_id, second.claim_id)
        with self.assertRaises(FencingTokenError):
            self.manager.release_task(first)
        self.assertTrue(self.manager.release_task(second))

    def test_queue_claimed_task_can_bind_receipt_to_worker_lease(self) -> None:
        queue = InMemoryQueue(clock=self.clock)
        queue.enqueue(QueueTask(task_id="queued-1", payload={"run": 1}))
        queued = queue.dequeue(consumer="worker-1")
        self.assertIsNotNone(queued)
        assert queued is not None
        lease = self.manager.acquire("queue:default", "worker-1")
        bound = self.manager.claim_task(
            lease,
            queued.task.task_id,
            queue_receipt=queued.receipt,
        )
        self.assertEqual(bound.queue_receipt, queued.receipt)
        self.assertTrue(self.manager.release_task(bound))
        self.assertTrue(queue.ack(queued))


class HeartbeatMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.monitor = HeartbeatMonitor(timeout=10, clock=self.clock)

    def test_heartbeat_records_auto_sequence_and_aliveness(self) -> None:
        first = self.monitor.beat("worker-1")
        second = self.monitor.beat("worker-1")
        self.assertIsInstance(first, HeartbeatRecord)
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)
        self.assertTrue(self.monitor.is_alive("worker-1"))
        self.assertEqual(self.monitor.require_alive("worker-1"), second)
        self.assertEqual(self.monitor.status("worker-1"), second)
        self.assertIsNone(self.monitor.status("missing"))

    def test_heartbeat_timeout_boundary_and_lost_workers(self) -> None:
        self.monitor.beat("worker-2")
        self.monitor.beat("worker-1")
        self.clock.advance(9.999)
        self.assertEqual(self.monitor.lost_workers(), ())
        self.clock.advance(0.001)
        self.assertEqual(self.monitor.lost_workers(), ("worker-1", "worker-2"))
        self.assertFalse(self.monitor.is_alive("worker-1"))
        with self.assertRaises(HeartbeatLostError):
            self.monitor.require_alive("worker-1")

    def test_heartbeat_rejects_replayed_or_invalid_sequence(self) -> None:
        self.monitor.beat("worker-1", sequence=5)
        self.assertEqual(self.monitor.beat("worker-1").sequence, 6)
        with self.assertRaises(WorkerValidationError):
            self.monitor.beat("worker-1", sequence=6)
        with self.assertRaises(WorkerValidationError):
            self.monitor.beat("worker-1", sequence=4)
        with self.assertRaises(WorkerValidationError):
            self.monitor.beat("worker-1", sequence=0)

    def test_heartbeat_prune_and_forget(self) -> None:
        self.monitor.beat("worker-1")
        self.clock.advance(5)
        self.monitor.beat("worker-2")
        self.clock.advance(7)
        self.assertEqual(self.monitor.prune_lost(), ("worker-1",))
        self.assertIsNone(self.monitor.status("worker-1"))
        self.assertTrue(self.monitor.is_alive("worker-2"))
        self.assertTrue(self.monitor.forget("worker-2"))
        self.assertFalse(self.monitor.forget("worker-2"))


class WorkerRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.manager = InMemoryLeaseManager(clock=self.clock)

    def test_runtime_heartbeat_renews_lease_and_records_monitor(self) -> None:
        monitor = HeartbeatMonitor(timeout=20, clock=self.clock)
        runtime = WorkerRuntime(
            "worker-1",
            self.manager,
            heartbeat_monitor=monitor,
            clock=self.clock,
        )
        lease = runtime.acquire_lease("work", ttl=10)
        self.clock.advance(5)
        renewed = runtime.heartbeat(lease, ttl=20)
        self.assertEqual(renewed.expires_at, NOW + timedelta(seconds=25))
        self.assertTrue(monitor.is_alive("worker-1"))
        self.assertEqual(monitor.status("worker-1").sequence, 1)  # type: ignore[union-attr]

        self.clock.advance(20)
        self.manager.acquire("work", "worker-2")
        with self.assertRaises(FencingTokenError):
            runtime.heartbeat(renewed)
        self.assertEqual(monitor.status("worker-1").sequence, 1)  # type: ignore[union-attr]

    def test_graceful_shutdown_stops_claims_waits_and_releases(self) -> None:
        runtime = WorkerRuntime("worker-1", self.manager, clock=self.clock)
        lease = runtime.acquire_lease("work", ttl=60)
        started = Event()
        release = Event()

        def operation(claim: TaskClaim) -> str:
            self.assertEqual(claim.task_id, "task-1")
            started.set()
            self.assertTrue(release.wait(timeout=2))
            return "done"

        task_thread = Thread(
            target=runtime.run_task,
            args=(lease, "task-1", operation),
        )
        task_thread.start()
        self.assertTrue(started.wait(timeout=2))

        reports: list[Any] = []
        shutdown_thread = Thread(
            target=lambda: reports.append(runtime.shutdown(timeout=2)),
        )
        shutdown_thread.start()
        deadline = time.monotonic() + 2
        while not runtime.is_stopping and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(runtime.is_stopping)
        with self.assertRaises(WorkerStoppingError):
            runtime.begin_task(lease, "task-2")
        with self.assertRaises(WorkerStoppingError):
            runtime.acquire_lease("other")

        release.set()
        task_thread.join(timeout=2)
        shutdown_thread.join(timeout=2)
        self.assertFalse(task_thread.is_alive())
        self.assertFalse(shutdown_thread.is_alive())
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertFalse(report.timed_out)
        self.assertEqual(report.completed_tasks, 1)
        self.assertEqual(report.abandoned_tasks, ())
        self.assertEqual(report.released_leases, ("work",))
        self.assertIsNone(self.manager.lease_for("work"))
        self.assertEqual(runtime.shutdown(), report)

    def test_graceful_shutdown_timeout_abandons_tasks_and_releases(self) -> None:
        runtime = WorkerRuntime("worker-1", self.manager, clock=self.clock)
        lease = runtime.acquire_lease("work", ttl=10)
        claim = runtime.begin_task(lease, "task-1")
        report = runtime.shutdown(timeout=0)
        self.assertTrue(report.timed_out)
        self.assertEqual(report.abandoned_tasks, ("task-1",))
        self.assertEqual(report.released_leases, ("work",))
        self.assertIsNone(self.manager.lease_for("work"))
        self.assertFalse(runtime.finish_task(claim))
        with self.assertRaises(WorkerStoppingError):
            runtime.heartbeat(lease)
        takeover = self.manager.acquire("work", "worker-2")
        self.assertEqual(takeover.fencing_token, lease.fencing_token + 1)


if __name__ == "__main__":
    unittest.main()

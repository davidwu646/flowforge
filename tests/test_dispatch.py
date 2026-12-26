"""Standard-library tests for trigger dispatch and run queueing."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge import ValidationError
from flowforge.scheduling import TriggerEvent
from flowforge.triggers import (
    DISPATCH_STATUS_ACKED,
    DISPATCH_STATUS_NACKED,
    DispatchResult,
    Dispatcher,
    QueueFullError,
    RunQueue,
    RunRequest,
    WebhookEvent,
    from_trigger_event,
    from_webhook_event,
    manual_request,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def make_request(
    request_id: str = "req-1",
    *,
    workflow_id: str = "workflow-1",
    trigger_type: str = "manual",
    payload: dict[str, object] | None = None,
    idempotency_key: str | None = None,
    requested_at: datetime = NOW,
    priority: int = 0,
) -> RunRequest:
    return RunRequest(
        request_id=request_id,
        workflow_id=workflow_id,
        trigger_type=trigger_type,
        payload={} if payload is None else payload,
        idempotency_key=(
            f"key:{request_id}" if idempotency_key is None else idempotency_key
        ),
        requested_at=requested_at,
        priority=priority,
    )


class RunRequestTests(unittest.TestCase):
    def test_request_is_frozen_and_copies_payload(self) -> None:
        source_payload = {"value": 1}
        request = make_request(payload=source_payload)
        source_payload["value"] = 2

        self.assertEqual(request.payload, {"value": 1})
        with self.assertRaises(FrozenInstanceError):
            request.priority = 10  # type: ignore[misc]

    def test_request_validates_trigger_type_and_priority(self) -> None:
        with self.assertRaises(ValidationError):
            make_request(trigger_type="unknown")
        with self.assertRaises(ValidationError):
            make_request(priority=True)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            make_request(requested_at=datetime(2026, 1, 1, 12, 0))


class RunQueueOrderingAndBackpressureTests(unittest.TestCase):
    def test_priority_order_and_fifo_within_same_priority(self) -> None:
        queue = RunQueue(capacity=8)
        queue.enqueue(make_request("low-1", priority=1))
        queue.enqueue(make_request("high-1", priority=10))
        queue.enqueue(make_request("low-2", priority=1))
        queue.enqueue(make_request("high-2", priority=10))

        self.assertEqual(queue.peek().request_id, "high-1")  # type: ignore[union-attr]
        self.assertEqual(queue.stats(), {"queued": 4, "running": 0, "dead": 0})

        first = queue.dequeue()
        self.assertEqual(first.request_id, "high-1")  # type: ignore[union-attr]
        self.assertEqual(queue.stats(), {"queued": 3, "running": 1, "dead": 0})
        self.assertEqual(queue.peek().request_id, "high-2")  # type: ignore[union-attr]
        self.assertTrue(queue.ack(first))

        remaining = [queue.dequeue() for _ in range(3)]
        self.assertEqual(
            [request.request_id for request in remaining if request is not None],
            ["high-2", "low-1", "low-2"],
        )

    def test_capacity_raises_queue_full_and_duplicate_wins_over_full(self) -> None:
        queue = RunQueue(capacity=2)
        first = make_request("req-1", idempotency_key="shared-key")
        queue.enqueue(first)
        queue.enqueue(make_request("req-2"))

        with self.assertRaises(QueueFullError) as caught:
            queue.enqueue(make_request("req-3"))
        self.assertEqual(caught.exception.code, "QUEUE_FULL")
        self.assertEqual(caught.exception.capacity, 2)
        self.assertEqual(queue.stats()["queued"], 2)

        duplicate = queue.enqueue(
            make_request("req-4", idempotency_key="shared-key")
        )
        self.assertTrue(duplicate.duplicate)
        self.assertIs(duplicate.request, first)
        self.assertEqual(queue.stats()["queued"], 2)

        dequeued = queue.dequeue()
        self.assertIsNotNone(dequeued)
        queue.enqueue(make_request("req-3"))
        self.assertEqual(queue.stats()["queued"], 2)


class RunQueueIdempotencyTests(unittest.TestCase):
    def test_duplicate_returns_existing_request_without_requeueing(self) -> None:
        clock = FixedClock()
        queue = RunQueue(
            capacity=5,
            idempotency_window=timedelta(seconds=30),
            clock=clock,
        )
        first = make_request("req-1", idempotency_key="same-key")
        duplicate_request = make_request("req-2", idempotency_key="same-key")

        first_result = queue.enqueue(first)
        second_result = queue.enqueue(duplicate_request)

        self.assertFalse(first_result.duplicate)
        self.assertIs(first_result.request, first)
        self.assertTrue(second_result.duplicate)
        self.assertIs(second_result.request, first)
        self.assertEqual(queue.stats()["queued"], 1)

        dequeued = queue.dequeue()
        self.assertIs(dequeued, first)
        self.assertTrue(queue.ack(first))

        still_duplicate = queue.enqueue(
            make_request("req-3", idempotency_key="same-key")
        )
        self.assertTrue(still_duplicate.duplicate)
        self.assertIs(still_duplicate.request, first)
        self.assertEqual(queue.stats()["queued"], 0)

    def test_idempotency_key_can_be_reused_after_retention_window(self) -> None:
        clock = FixedClock()
        queue = RunQueue(
            capacity=5,
            idempotency_window=timedelta(seconds=30),
            clock=clock,
        )
        first = make_request("req-1", idempotency_key="same-key")
        queue.enqueue(first)
        self.assertTrue(
            queue.enqueue(make_request("req-2", idempotency_key="same-key")).duplicate
        )

        clock.advance(30)
        later = make_request("req-3", idempotency_key="same-key")
        result = queue.enqueue(later)

        self.assertFalse(result.duplicate)
        self.assertIs(result.request, later)
        self.assertEqual(queue.stats()["queued"], 2)

    def test_concurrent_duplicate_enqueues_only_queue_once(self) -> None:
        queue = RunQueue(capacity=32)

        def enqueue_one(index: int) -> bool:
            result = queue.enqueue(
                make_request(
                    f"req-{index}",
                    idempotency_key="shared-key",
                )
            )
            return result.duplicate

        with ThreadPoolExecutor(max_workers=8) as executor:
            duplicates = list(executor.map(enqueue_one, range(32)))

        self.assertEqual(sum(duplicates), 31)
        self.assertEqual(queue.stats()["queued"], 1)


class RunQueueAckNackTests(unittest.TestCase):
    def test_ack_and_nack_dead_letter_after_max_attempts(self) -> None:
        queue = RunQueue(capacity=5, max_attempts=2)
        self.assertFalse(queue.ack("missing"))
        self.assertFalse(queue.nack("missing"))

        acknowledged = make_request("ack-me")
        queue.enqueue(acknowledged)
        self.assertIs(queue.dequeue(), acknowledged)
        self.assertEqual(queue.attempts_for(acknowledged), 1)
        self.assertTrue(queue.ack(acknowledged))
        self.assertEqual(queue.attempts_for(acknowledged), 0)
        self.assertFalse(queue.ack(acknowledged))

        retried = make_request("retry-me")
        queue.enqueue(retried)
        self.assertIs(queue.dequeue(), retried)
        self.assertTrue(queue.nack(retried))
        self.assertEqual(queue.attempts_for(retried), 1)
        self.assertEqual(queue.stats(), {"queued": 1, "running": 0, "dead": 0})
        self.assertEqual(queue.peek(), retried)

        self.assertIs(queue.dequeue(), retried)
        self.assertTrue(queue.nack(retried))
        self.assertEqual(queue.attempts_for(retried), 2)
        self.assertEqual(queue.stats(), {"queued": 0, "running": 0, "dead": 1})
        self.assertEqual(queue.dead_letters, [retried])
        self.assertIsNone(queue.peek())


class DispatcherTests(unittest.TestCase):
    def test_run_once_acks_success_and_returns_none_when_empty(self) -> None:
        queue = RunQueue()
        request = make_request("req-1")
        queue.enqueue(request)
        seen: list[str] = []
        dispatcher = Dispatcher(queue, lambda item: seen.append(item.request_id))

        result = dispatcher.run_once()

        self.assertEqual(
            result,
            DispatchResult(
                request_id="req-1",
                status=DISPATCH_STATUS_ACKED,
                error=None,
            ),
        )
        self.assertEqual(seen, ["req-1"])
        self.assertEqual(queue.stats(), {"queued": 0, "running": 0, "dead": 0})
        self.assertIsNone(dispatcher.run_once())

    def test_handler_exception_is_recorded_and_request_is_nacked(self) -> None:
        queue = RunQueue(capacity=5, max_attempts=2)
        queue.enqueue(make_request("req-fail"))
        attempts: list[str] = []

        def handler(request: RunRequest) -> None:
            attempts.append(request.request_id)
            raise ValueError("boom")

        dispatcher = Dispatcher(queue, handler)
        first = dispatcher.run_once()

        self.assertIsNotNone(first)
        self.assertEqual(first.request_id, "req-fail")  # type: ignore[union-attr]
        self.assertEqual(first.status, DISPATCH_STATUS_NACKED)  # type: ignore[union-attr]
        self.assertIn("ValueError: boom", first.error)  # type: ignore[union-attr]
        self.assertEqual(queue.stats(), {"queued": 1, "running": 0, "dead": 0})

        second = dispatcher.run_once()
        self.assertEqual(second.status, DISPATCH_STATUS_NACKED)  # type: ignore[union-attr]
        self.assertEqual(queue.stats(), {"queued": 0, "running": 0, "dead": 1})
        self.assertEqual(attempts, ["req-fail", "req-fail"])
        self.assertIsNone(dispatcher.run_once())

    def test_drain_processes_priority_batch_and_continues_after_failure(self) -> None:
        queue = RunQueue(capacity=5, max_attempts=1)
        queue.enqueue(make_request("low-1", priority=1))
        queue.enqueue(make_request("high", priority=10))
        queue.enqueue(make_request("low-2", priority=1))
        calls: list[str] = []

        def handler(request: RunRequest) -> None:
            calls.append(request.request_id)
            if request.request_id == "high":
                raise RuntimeError("nope")

        dispatcher = Dispatcher(queue, handler)
        first_batch = dispatcher.drain(2)

        self.assertEqual([item.request_id for item in first_batch], ["high", "low-1"])
        self.assertEqual(
            [item.status for item in first_batch],
            [DISPATCH_STATUS_NACKED, DISPATCH_STATUS_ACKED],
        )
        self.assertEqual(queue.stats(), {"queued": 1, "running": 0, "dead": 1})

        second_batch = dispatcher.drain(5)
        self.assertEqual(len(second_batch), 1)
        self.assertEqual(second_batch[0].request_id, "low-2")
        self.assertEqual(calls, ["high", "low-1", "low-2"])
        self.assertEqual(dispatcher.drain(0), [])


class TriggerConversionTests(unittest.TestCase):
    def test_from_trigger_event_preserves_schedule_metadata(self) -> None:
        scheduled_for = NOW - timedelta(minutes=1)
        event = TriggerEvent(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            scheduled_for=scheduled_for,
            fired_at=NOW,
        )

        request = from_trigger_event(event, priority=7, request_id="req-schedule")

        self.assertEqual(request.request_id, "req-schedule")
        self.assertEqual(request.workflow_id, "workflow-1")
        self.assertEqual(request.trigger_type, "schedule")
        self.assertEqual(request.payload, event.to_dict())
        self.assertEqual(request.idempotency_key, event.idempotency_key)
        self.assertEqual(request.requested_at, NOW)
        self.assertEqual(request.priority, 7)

    def test_from_webhook_event_handles_mapping_and_non_mapping_payloads(self) -> None:
        event = WebhookEvent(
            endpoint_id="orders-hook",
            workflow_id="orders-workflow",
            received_at=NOW,
            payload={"order_id": "ord-1"},
            content_type="application/json",
            idempotency_key="webhook-key-1",
        )
        request = from_webhook_event(event, priority=3)

        self.assertEqual(request.workflow_id, "orders-workflow")
        self.assertEqual(request.trigger_type, "webhook")
        self.assertEqual(request.payload, {"order_id": "ord-1"})
        self.assertEqual(request.idempotency_key, "webhook-key-1")
        self.assertEqual(request.requested_at, NOW)
        self.assertEqual(request.priority, 3)

        text_event = WebhookEvent(
            endpoint_id="text-hook",
            workflow_id="text-workflow",
            received_at=NOW,
            payload="hello",
            content_type="text/plain",
            idempotency_key="webhook-key-2",
        )
        text_request = from_webhook_event(text_event)
        self.assertEqual(text_request.payload, {"body": "hello"})

    def test_manual_request_builds_manual_trigger_with_actor_key(self) -> None:
        clock = FixedClock()
        request = manual_request(
            "workflow-manual",
            {"approved": True},
            "alice",
            priority=2,
            clock=clock,
        )

        self.assertEqual(request.workflow_id, "workflow-manual")
        self.assertEqual(request.trigger_type, "manual")
        self.assertEqual(request.payload, {"approved": True})
        self.assertEqual(request.requested_at, NOW)
        self.assertEqual(request.priority, 2)
        self.assertTrue(
            request.idempotency_key.startswith("manual:alice:workflow-manual:")
        )


if __name__ == "__main__":
    unittest.main()

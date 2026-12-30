from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.outbox import (
    ConsumerDedupe,
    InMemoryOutboxStore,
    InMemoryPublisher,
    OutboxConfig,
    OutboxDispatcher,
    OutboxDispatcherConfig,
    OutboxMessage,
    OutboxState,
    OutboxValidationError,
    Publisher,
    PublisherError,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class FractionRng:
    def __init__(self, fraction: float) -> None:
        self.fraction = fraction
        self.calls: list[tuple[float, float]] = []

    def uniform(self, low: float, high: float) -> float:
        self.calls.append((low, high))
        return low + (high - low) * self.fraction


class SequenceRng:
    def __init__(self, values: list[float]) -> None:
        self.values = iter(values)

    def random(self) -> float:
        return next(self.values)


class AdvancingPublisher(InMemoryPublisher):
    def __init__(self, clock: FakeClock, advance_once: float, fail: bool = False) -> None:
        super().__init__()
        self.clock = clock
        self.advance_once = advance_once
        self.fail = fail

    def publish(self, message: OutboxMessage) -> None:
        if self.advance_once:
            self.clock.advance(self.advance_once)
            self.advance_once = 0.0
        if self.fail:
            raise RuntimeError("late publish failure")
        super().publish(message)


def make_message(
    clock: FakeClock,
    message_id: str = "msg-1",
    **overrides: Any,
) -> OutboxMessage:
    fields: dict[str, Any] = {
        "message_id": message_id,
        "aggregate_type": "order",
        "aggregate_id": "order-1",
        "event_type": "order.created",
        "payload": {"order_id": 1},
        "created_at": clock.now(),
        "available_at": clock.now(),
    }
    fields.update(overrides)
    return OutboxMessage(**fields)


def fast_config(**overrides: Any) -> OutboxDispatcherConfig:
    fields: dict[str, Any] = {
        "batch_size": 100,
        "lease_seconds": 30.0,
        "max_attempts": 5,
        "backoff_base_seconds": 0.0,
        "backoff_max_seconds": 0.0,
        "ordered_partitions": False,
    }
    fields.update(overrides)
    return OutboxDispatcherConfig(**fields)


class PublisherAndConfigTests(unittest.TestCase):
    def test_config_defaults_and_aliases(self) -> None:
        config = OutboxDispatcherConfig()
        self.assertEqual(config.batch_size, 100)
        self.assertEqual(config.lease, config.lease_seconds)
        self.assertEqual(config.backoff_base, config.backoff_base_seconds)
        self.assertEqual(config.backoff_max, config.backoff_max_seconds)
        self.assertIs(OutboxConfig, OutboxDispatcherConfig)

    def test_config_validates_all_ranges(self) -> None:
        invalid = (
            {"batch_size": 0},
            {"max_attempts": 0},
            {"lease_seconds": 0},
            {"lease_seconds": float("inf")},
            {"backoff_base_seconds": -1},
            {"backoff_max_seconds": 1, "backoff_base_seconds": 2},
            {"ordered_partitions": 1},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(OutboxValidationError):
                    fast_config(**overrides)

    def test_publisher_records_safe_clones_and_counts(self) -> None:
        clock = FakeClock()
        publisher = InMemoryPublisher()
        message = make_message(clock, payload={"items": [1]})
        publisher.publish(message)
        message.payload["items"].append(2)
        self.assertEqual(publisher.attempts, 1)
        self.assertEqual(publisher.failures, 0)
        self.assertEqual(publisher.published[0].payload, {"items": [1]})
        self.assertEqual(publisher.published_messages[0].message_id, "msg-1")

    def test_publisher_fail_next_then_recover(self) -> None:
        clock = FakeClock()
        publisher = InMemoryPublisher()
        publisher.fail_next(2)
        self.assertEqual(publisher.remaining_failures, 2)
        for _ in range(2):
            with self.assertRaises(PublisherError):
                publisher.publish(make_message(clock))
        publisher.publish(make_message(clock))
        self.assertEqual(publisher.attempts, 3)
        self.assertEqual(publisher.failures, 2)
        self.assertEqual(len(publisher.published), 1)

    def test_publisher_fail_event_types_until_cleared(self) -> None:
        clock = FakeClock()
        publisher = InMemoryPublisher(fail_event_types=["order.created"])
        publisher.fail_event_type("order.refunded")
        for event_type in ("order.created", "order.refunded"):
            with self.assertRaises(PublisherError):
                publisher.publish(make_message(clock, event_type=event_type))
        publisher.clear_fail_event_types()
        publisher.publish(make_message(clock))
        self.assertEqual(publisher.failures, 2)
        self.assertEqual(len(publisher.published), 1)

    def test_publisher_clear_failures_resets_both_modes(self) -> None:
        publisher = InMemoryPublisher(fail_next=3, fail_event_types=["x"])
        publisher.clear_failures()
        self.assertEqual(publisher.remaining_failures, 0)
        self.assertEqual(publisher.fail_event_types, set())
        publisher.publish(make_message(FakeClock(), event_type="x"))
        self.assertEqual(len(publisher.published), 1)

    def test_publisher_custom_error_factory(self) -> None:
        publisher = InMemoryPublisher(
            fail_next=1,
            error_factory=lambda message: ValueError(f"bad {message.message_id}"),
        )
        with self.assertRaisesRegex(ValueError, "bad msg-1"):
            publisher.publish(make_message(FakeClock()))

    def test_publisher_rejects_invalid_injection_inputs(self) -> None:
        with self.assertRaises(OutboxValidationError):
            InMemoryPublisher(fail_next=-1)
        with self.assertRaises(OutboxValidationError):
            InMemoryPublisher(fail_event_types=[""])
        with self.assertRaises(OutboxValidationError):
            InMemoryPublisher(error_factory="not-callable")
        publisher = InMemoryPublisher()
        with self.assertRaises(OutboxValidationError):
            publisher.fail_next(True)
        with self.assertRaises(OutboxValidationError):
            publisher.fail_event_type()
        with self.assertRaises(OutboxValidationError):
            publisher.publish("not-a-message")

    def test_publisher_protocol_runtime_check(self) -> None:
        self.assertIsInstance(InMemoryPublisher(), Publisher)
        self.assertNotIsInstance(object(), Publisher)

    def test_full_jitter_uses_injected_rng_and_caps(self) -> None:
        rng = FractionRng(0.5)
        dispatcher = OutboxDispatcher(
            InMemoryOutboxStore(clock=FakeClock()),
            InMemoryPublisher(),
            config=fast_config(backoff_base_seconds=2, backoff_max_seconds=10),
            rng=rng,
        )
        self.assertEqual(dispatcher.backoff_delay(1), 1.0)
        self.assertEqual(dispatcher.backoff_delay(2), 2.0)
        self.assertEqual(dispatcher.backoff_delay(3), 4.0)
        self.assertEqual(dispatcher.backoff_delay(4), 5.0)
        self.assertEqual(dispatcher.backoff_delay(100), 5.0)
        self.assertEqual(rng.calls[0], (0.0, 2.0))

    def test_random_callable_rng_clamps_samples(self) -> None:
        rng = SequenceRng([-1.0, 2.0, float("nan")])
        dispatcher = OutboxDispatcher(
            InMemoryOutboxStore(clock=FakeClock()),
            InMemoryPublisher(),
            config=fast_config(backoff_base_seconds=5, backoff_max_seconds=10),
            rng=rng,
        )
        self.assertEqual(dispatcher.backoff_delay(1), 0.0)
        self.assertEqual(dispatcher.backoff_delay(1), 5.0)
        self.assertEqual(dispatcher.backoff_delay(1), 0.0)

    def test_backoff_zero_and_invalid_attempt(self) -> None:
        dispatcher = OutboxDispatcher(
            InMemoryOutboxStore(clock=FakeClock()),
            InMemoryPublisher(),
            config=fast_config(backoff_base_seconds=0, backoff_max_seconds=0),
        )
        self.assertEqual(dispatcher.backoff_delay(1), 0.0)
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(OutboxValidationError):
                    dispatcher.backoff_delay(value)

    def test_dispatcher_accepts_config_overrides_and_short_aliases(self) -> None:
        dispatcher = OutboxDispatcher(
            InMemoryOutboxStore(clock=FakeClock()),
            InMemoryPublisher(),
            config=fast_config(),
            batch_size=2,
            lease=12,
            max_attempts=3,
            backoff_base=1,
            backoff_max=8,
            ordered_partitions=True,
        )
        self.assertEqual(dispatcher.config.batch_size, 2)
        self.assertEqual(dispatcher.config.lease_seconds, 12.0)
        self.assertEqual(dispatcher.config.max_attempts, 3)
        self.assertEqual(dispatcher.config.backoff_base_seconds, 1.0)
        self.assertEqual(dispatcher.config.backoff_max_seconds, 8.0)
        self.assertTrue(dispatcher.config.ordered_partitions)

    def test_dispatcher_rejects_bad_dependencies_and_conflicting_arguments(self) -> None:
        store = InMemoryOutboxStore(clock=FakeClock())
        publisher = InMemoryPublisher()
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(object(), publisher)  # type: ignore[arg-type]
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, object())  # type: ignore[arg-type]
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, lease=1, lease_seconds=1)
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, backoff_base=1, backoff_base_seconds=1)
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, backoff_max=1, backoff_max_seconds=1)
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, worker_id="")
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, rng=42)
        with self.assertRaises(OutboxValidationError):
            OutboxDispatcher(store, publisher, on_event=lambda *_: None, event_callback=lambda *_: None)


class DispatcherTestCases(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = InMemoryOutboxStore(clock=self.clock)
        self.publisher = InMemoryPublisher()

    def dispatcher(self, **kwargs: Any) -> OutboxDispatcher:
        kwargs.setdefault("config", fast_config())
        kwargs.setdefault("clock", self.clock)
        kwargs.setdefault("worker_id", "worker-1")
        return OutboxDispatcher(self.store, self.publisher, **kwargs)

    def test_run_once_delivers_batch_and_updates_metrics(self) -> None:
        for index in range(3):
            self.store.append(make_message(self.clock, f"m{index}"))
        dispatcher = self.dispatcher(config=fast_config(batch_size=2))
        first = dispatcher.run_once()
        self.assertEqual(first.claimed, 2)
        self.assertEqual(first.published, 2)
        self.assertEqual(first.delivered, 2)
        self.assertEqual(first.failed, 0)
        second = dispatcher.run_once()
        self.assertEqual(second.delivered, 1)
        self.assertEqual(dispatcher.metrics().delivered, 3)
        self.assertEqual(dispatcher.metrics().runs, 2)
        self.assertEqual(self.store.stats().delivered, 3)

    def test_run_once_respects_available_at(self) -> None:
        self.store.append(
            make_message(self.clock, available_at=NOW + timedelta(seconds=5))
        )
        dispatcher = self.dispatcher()
        self.assertEqual(dispatcher.run_once().claimed, 0)
        self.clock.advance(5)
        self.assertEqual(dispatcher.run_once().delivered, 1)

    def test_run_once_retries_failed_publish_with_full_jitter(self) -> None:
        self.store.append(make_message(self.clock))
        self.publisher.fail_next(1)
        dispatcher = self.dispatcher(
            config=fast_config(max_attempts=3, backoff_base_seconds=2, backoff_max_seconds=16),
            rng=FractionRng(0.5),
        )
        first = dispatcher.run_once()
        self.assertEqual(first.publish_failures, 1)
        self.assertEqual(first.retried, 1)
        self.assertEqual(first.delivered, 0)
        pending = self.store.get("msg-1")
        self.assertIs(pending.state, OutboxState.PENDING)
        self.assertEqual(pending.available_at, NOW + timedelta(seconds=1))
        self.assertEqual(dispatcher.run_once().claimed, 0)
        self.clock.advance(1)
        second = dispatcher.run_once()
        self.assertEqual(second.delivered, 1)
        self.assertEqual(self.store.get("msg-1").attempts, 2)
        metrics = dispatcher.metrics()
        self.assertEqual(metrics.publish_failures, 1)
        self.assertEqual(metrics.retried, 1)
        self.assertEqual(metrics.delivered, 1)

    def test_run_once_dead_letters_poison_after_config_max_attempts(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=5))
        self.publisher.fail_next(10)
        dispatcher = self.dispatcher(config=fast_config(max_attempts=2))
        first = dispatcher.run_once()
        self.assertEqual(first.retried, 1)
        second = dispatcher.run_once()
        self.assertEqual(second.dead_lettered, 1)
        self.assertEqual(second.retried, 0)
        message = self.store.get("msg-1")
        self.assertIs(message.state, OutboxState.DEAD)
        self.assertEqual(message.attempts, 2)
        self.assertEqual(dispatcher.run_once().claimed, 0)
        self.assertEqual(dispatcher.metrics().dead_lettered, 1)

    def test_run_once_respects_per_message_max_attempts(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=2))
        self.publisher.fail_next(10)
        dispatcher = self.dispatcher(config=fast_config(max_attempts=10))
        dispatcher.run_once()
        result = dispatcher.run_once()
        self.assertEqual(result.dead_lettered, 1)
        self.assertIs(self.store.get("msg-1").state, OutboxState.DEAD)

    def test_run_once_continues_batch_after_one_publish_failure(self) -> None:
        self.store.append(make_message(self.clock, message_id="m1"))
        self.store.append(make_message(self.clock, message_id="m2"))
        self.publisher.fail_next(1)
        result = self.dispatcher(config=fast_config(batch_size=2)).run_once()
        self.assertEqual(result.claimed, 2)
        self.assertEqual(result.publish_failures, 1)
        self.assertEqual(result.delivered, 1)
        self.assertIs(self.store.get("m1").state, OutboxState.PENDING)
        self.assertIs(self.store.get("m2").state, OutboxState.DELIVERED)

    def test_run_once_ordered_partitions_delivers_one_head_per_run(self) -> None:
        self.store.append(make_message(self.clock, message_id="one", partition_key="p"))
        self.store.append(make_message(self.clock, message_id="two", partition_key="p"))
        dispatcher = self.dispatcher(config=fast_config(ordered_partitions=True))
        self.assertEqual(dispatcher.run_once().delivered, 1)
        self.assertEqual(self.publisher.published[0].message_id, "one")
        self.assertEqual(dispatcher.run_once().delivered, 1)
        self.assertEqual(self.publisher.published[1].message_id, "two")

    def test_run_once_ordered_partition_blocks_behind_retrying_head(self) -> None:
        self.store.append(make_message(self.clock, message_id="head", partition_key="p"))
        self.store.append(make_message(self.clock, message_id="tail", partition_key="p"))
        self.publisher.fail_event_type("order.created")
        dispatcher = self.dispatcher(
            config=fast_config(
                ordered_partitions=True,
                backoff_base_seconds=5,
                backoff_max_seconds=5,
            ),
            rng=FractionRng(1.0),
        )
        self.assertEqual(dispatcher.run_once().retried, 1)
        self.assertEqual(dispatcher.run_once().claimed, 0)
        self.publisher.clear_failures()
        self.clock.advance(5)
        self.assertEqual(dispatcher.run_once().delivered, 1)
        self.assertEqual(self.publisher.published[-1].message_id, "head")
        self.assertEqual(dispatcher.run_once().delivered, 1)
        self.assertEqual(self.publisher.published[-1].message_id, "tail")

    def test_run_once_ack_failure_is_isolated_and_redelivery_occurs(self) -> None:
        self.store.append(make_message(self.clock))
        publisher = AdvancingPublisher(self.clock, advance_once=10)
        dispatcher = OutboxDispatcher(
            self.store,
            publisher,
            config=fast_config(lease_seconds=10, max_attempts=3),
            clock=self.clock,
            worker_id="worker-1",
        )
        first = dispatcher.run_once()
        self.assertEqual(first.published, 1)
        self.assertEqual(first.delivered, 0)
        self.assertEqual(first.ack_failures, 1)
        self.assertIs(self.store.get("msg-1").state, OutboxState.CLAIMED)
        second = dispatcher.run_once()
        self.assertEqual(second.delivered, 1)
        self.assertEqual(self.store.get("msg-1").fencing_token, 2)
        self.assertEqual(dispatcher.metrics().ack_failures, 1)
        self.assertEqual(len(publisher.published), 2)

    def test_run_once_publish_failure_after_lease_expiry_counts_ack_failure(self) -> None:
        self.store.append(make_message(self.clock))
        publisher = AdvancingPublisher(self.clock, advance_once=11, fail=True)
        dispatcher = OutboxDispatcher(
            self.store,
            publisher,
            config=fast_config(lease_seconds=10, max_attempts=2),
            clock=self.clock,
            worker_id="worker-1",
        )
        first = dispatcher.run_once()
        self.assertEqual(first.publish_failures, 1)
        self.assertEqual(first.ack_failures, 1)
        self.assertEqual(first.retried, 0)
        second = dispatcher.run_once()
        self.assertEqual(second.dead_lettered, 1)
        self.assertIs(self.store.get("msg-1").state, OutboxState.DEAD)

    def test_run_once_metrics_snapshot_reset_and_result_dict(self) -> None:
        self.store.append(make_message(self.clock))
        dispatcher = self.dispatcher()
        result = dispatcher.run_once()
        self.assertEqual(result.to_dict()["delivered"], 1)
        metrics = dispatcher.metrics()
        self.assertEqual(metrics.to_dict()["delivered"], 1)
        self.assertEqual(metrics.failed, 0)
        dispatcher.reset_metrics()
        self.assertEqual(dispatcher.metrics(), type(metrics)())

    def test_event_callbacks_receive_delivery_events(self) -> None:
        events: list[tuple[str, dict[str, Any]]] = []
        dispatcher = self.dispatcher(on_event=lambda name, details: events.append((name, details)))
        self.store.append(make_message(self.clock))
        dispatcher.run_once()
        self.assertEqual([name for name, _ in events], ["batch_claimed", "delivered"])
        delivered = events[1][1]
        self.assertEqual(delivered["message_id"], "msg-1")
        self.assertEqual(delivered["worker_id"], "worker-1")
        self.assertEqual(delivered["attempt"], 1)
        self.assertIn("occurred_at", delivered)

    def test_event_callbacks_receive_retry_and_dead_events(self) -> None:
        events: list[str] = []
        self.store.append(make_message(self.clock, max_attempts=2))
        self.publisher.fail_next(10)
        dispatcher = self.dispatcher(
            config=fast_config(max_attempts=5),
            event_callback=lambda name, _: events.append(name),
        )
        dispatcher.run_once()
        dispatcher.run_once()
        self.assertEqual(events, ["batch_claimed", "failed", "batch_claimed", "dead_lettered"])

    def test_event_callback_errors_are_isolated(self) -> None:
        seen: list[str] = []
        dispatcher = self.dispatcher(on_event=lambda *_: (_ for _ in ()).throw(RuntimeError("bad callback")))
        dispatcher.add_event_callback(lambda name, _: seen.append(name))
        self.store.append(make_message(self.clock))
        result = dispatcher.run_once()
        self.assertEqual(result.delivered, 1)
        self.assertEqual(seen, ["batch_claimed", "delivered"])
        self.assertEqual(dispatcher.metrics().callback_errors, 2)

    def test_event_callback_management(self) -> None:
        dispatcher = self.dispatcher()
        callback = lambda *_: None
        dispatcher.add_event_callback(callback)
        dispatcher.add_event_callback(callback)
        self.assertEqual(len(dispatcher._callbacks), 1)  # type: ignore[attr-defined]
        dispatcher.clear_event_callbacks()
        self.assertEqual(len(dispatcher._callbacks), 0)  # type: ignore[attr-defined]
        with self.assertRaises(OutboxValidationError):
            dispatcher.add_event_callback("bad")  # type: ignore[arg-type]

    def test_run_once_is_thread_safe(self) -> None:
        for index in range(20):
            self.store.append(make_message(self.clock, f"m{index}"))
        dispatcher = self.dispatcher(config=fast_config(batch_size=5))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: dispatcher.run_once(), range(4)))
        self.assertEqual(sum(result.delivered for result in results), 20)
        ids = [message.message_id for message in self.publisher.published]
        self.assertEqual(len(ids), 20)
        self.assertEqual(len(set(ids)), 20)
        self.assertEqual(dispatcher.metrics().claimed, 20)
        self.assertEqual(dispatcher.metrics().delivered, 20)


class ConsumerDedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()

    def test_check_and_mark_within_ttl(self) -> None:
        dedupe = ConsumerDedupe(10, clock=self.clock)
        self.assertTrue(dedupe.check_and_mark("event-1"))
        self.assertFalse(dedupe.check_and_mark("event-1"))
        self.assertTrue(dedupe.check_and_mark("event-2"))
        self.clock.advance(10)
        self.assertTrue(dedupe.check_and_mark("event-1"))

    def test_per_call_ttl_override(self) -> None:
        dedupe = ConsumerDedupe(100, clock=self.clock)
        self.assertTrue(dedupe.check_and_mark("event-1", ttl_seconds=5))
        self.clock.advance(4)
        self.assertFalse(dedupe.check_and_mark("event-1"))
        self.clock.advance(1)
        self.assertTrue(dedupe.check_and_mark("event-1"))

    def test_key_for_prefers_idempotency_key(self) -> None:
        message = make_message(self.clock, message_id="m1", idempotency_key="idem-1")
        self.assertEqual(ConsumerDedupe.key_for(message), "idem-1")
        without_key = make_message(self.clock, message_id="m2")
        self.assertEqual(ConsumerDedupe.key_for(without_key), "m2")

    def test_contains_forget_prune_clear_and_length(self) -> None:
        dedupe = ConsumerDedupe(10, clock=self.clock)
        dedupe.check_and_mark("a")
        dedupe.check_and_mark("b")
        self.assertTrue(dedupe.contains("a"))
        self.assertTrue(dedupe.forget("a"))
        self.assertFalse(dedupe.forget("a"))
        self.assertEqual(len(dedupe), 1)
        self.clock.advance(10)
        self.assertFalse(dedupe.contains("b"))
        dedupe.check_and_mark("c")
        self.clock.advance(11)
        self.assertEqual(dedupe.prune(), 1)
        dedupe.check_and_mark("d")
        dedupe.clear()
        self.assertEqual(len(dedupe), 0)

    def test_consumer_dedupe_concurrent_check_has_single_winner(self) -> None:
        dedupe = ConsumerDedupe(60, clock=self.clock)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: dedupe.check_and_mark("shared"), range(40)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 39)

    def test_consumer_dedupe_validates_configuration(self) -> None:
        for ttl in (0, -1, float("nan"), float("inf"), True, "1"):
            with self.subTest(ttl=ttl):
                with self.assertRaises(OutboxValidationError):
                    ConsumerDedupe(ttl, clock=self.clock)  # type: ignore[arg-type]
        dedupe = ConsumerDedupe(10, clock=self.clock)
        for key in ("", "  ", "bad\nkey", "x" * 256):
            with self.subTest(key=key):
                with self.assertRaises(OutboxValidationError):
                    dedupe.check_and_mark(key)
        with self.assertRaises(OutboxValidationError):
            dedupe.contains("")
        with self.assertRaises(OutboxValidationError):
            ConsumerDedupe(10, clock=object())


if __name__ == "__main__":
    unittest.main()

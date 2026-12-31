"""Tests for streaming run events and EventHub."""

from __future__ import annotations

import math
import queue
import threading
import time
import unittest
from types import MappingProxyType

from flowforge.streaming import (
    EVENT_TYPES,
    HEARTBEAT,
    NODE_STARTED,
    RUN_FINISHED,
    RUN_STARTED,
    EventHub,
    EventValidationError,
    HubClosedError,
    RunEvent,
    RunEventType,
    SlowConsumerPolicy,
    SubscriptionClosed,
    freeze_payload,
    thaw_payload,
)


class FakeClock:
    def __init__(self, now: float = 10.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def event(run_id: str = "run-1", seq: int = 1, **kwargs) -> RunEvent:
    kwargs.setdefault("type", NODE_STARTED)
    kwargs.setdefault("ts", 1.25)
    return RunEvent(run_id=run_id, seq=seq, **kwargs)


class RunEventModelTests(unittest.TestCase):
    def test_default_payload_is_immutable_mapping(self) -> None:
        item = event()
        self.assertIsInstance(item.payload, MappingProxyType)
        with self.assertRaises(TypeError):
            item.payload["x"] = 1  # type: ignore[index]

    def test_nested_payload_is_deeply_frozen(self) -> None:
        source = {"a": {"b": [1, {"c": 2}]}, "tags": {"x", "y"}}
        item = event(payload=source)
        self.assertIsInstance(item.payload["a"], MappingProxyType)
        self.assertIsInstance(item.payload["a"]["b"], tuple)
        self.assertIsInstance(item.payload["a"]["b"][1], MappingProxyType)
        self.assertIsInstance(item.payload["tags"], frozenset)

    def test_source_payload_mutation_does_not_affect_event(self) -> None:
        source = {"nested": {"value": 1}, "items": [1, 2]}
        item = event(payload=source)
        source["nested"]["value"] = 99
        source["items"].append(3)
        self.assertEqual(item.to_dict()["payload"], {"nested": {"value": 1}, "items": [1, 2]})

    def test_to_dict_and_from_dict_roundtrip(self) -> None:
        item = event(
            run_id="run-9",
            seq=4,
            type=NODE_STARTED,
            ts=12.5,
            node_id="node-a",
            payload={"output": {"ok": True}, "tags": ["x"]},
        )
        restored = RunEvent.from_dict(item.to_dict())
        self.assertEqual(restored, item)

    def test_from_dict_applies_optional_defaults(self) -> None:
        restored = RunEvent.from_dict({"run_id": "r", "seq": 2, "type": "node_finished"})
        self.assertEqual(restored.ts, 0.0)
        self.assertIsNone(restored.node_id)
        self.assertEqual(dict(restored.payload), {})

    def test_from_dict_treats_none_payload_as_empty(self) -> None:
        restored = RunEvent.from_dict(
            {"run_id": "r", "seq": 1, "type": "heartbeat", "payload": None}
        )
        self.assertEqual(restored.payload, {})

    def test_from_dict_rejects_missing_and_unknown_fields(self) -> None:
        for bad in (
            {"run_id": "r", "seq": 1},
            {"run_id": "r", "seq": 1, "type": "heartbeat", "extra": 1},
            [],
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(EventValidationError):
                    RunEvent.from_dict(bad)  # type: ignore[arg-type]

    def test_event_type_constants_are_exported_and_valid(self) -> None:
        self.assertIn("heartbeat", EVENT_TYPES)
        self.assertIs(RUN_STARTED, RunEventType.RUN_STARTED)
        self.assertIs(RUN_FINISHED, RunEventType.RUN_FINISHED)
        self.assertIs(HEARTBEAT, RunEventType.HEARTBEAT)
        self.assertEqual(event(type="node_started").event, "node_started")

    def test_event_type_accepts_enum_and_rejects_unknown(self) -> None:
        self.assertIs(event(type=RunEventType.RUN_CANCELLED).type, RunEventType.RUN_CANCELLED)
        with self.assertRaises(EventValidationError):
            event(type="not_an_event")
        with self.assertRaises(EventValidationError):
            event(type=123)

    def test_run_id_validation(self) -> None:
        for bad in ("", None, 1, "bad\x00id"):
            with self.subTest(bad=bad):
                with self.assertRaises(EventValidationError):
                    RunEvent(run_id=bad, seq=1, type=HEARTBEAT)  # type: ignore[arg-type]

    def test_node_id_validation(self) -> None:
        for bad in ("", 5, "bad\x00node"):
            with self.subTest(bad=bad):
                with self.assertRaises(EventValidationError):
                    event(node_id=bad)  # type: ignore[arg-type]

    def test_seq_validation(self) -> None:
        for bad in (0, -1, True, 1.5, "1"):
            with self.subTest(bad=bad):
                with self.assertRaises(EventValidationError):
                    RunEvent(run_id="r", seq=bad, type=HEARTBEAT)  # type: ignore[arg-type]

    def test_timestamp_validation(self) -> None:
        for bad in (-1.0, math.nan, math.inf, True, "1", None):
            with self.subTest(bad=bad):
                with self.assertRaises(EventValidationError):
                    event(ts=bad)

    def test_payload_validation_rejects_non_json_values(self) -> None:
        for bad in (b"bytes", object(), 1 + 2j, math.nan, math.inf):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(EventValidationError):
                    event(payload={"v": bad})

    def test_payload_validation_rejects_non_string_keys(self) -> None:
        with self.assertRaises(EventValidationError):
            event(payload={1: "one"})
        with self.assertRaises(EventValidationError):
            event(payload={"bad\x00key": 1})

    def test_payload_validation_rejects_circular_references(self) -> None:
        source: dict[str, object] = {}
        source["self"] = source
        with self.assertRaises(EventValidationError):
            event(payload=source)

    def test_payload_must_be_mapping(self) -> None:
        with self.assertRaises(EventValidationError):
            event(payload=[1, 2])  # type: ignore[arg-type]

    def test_freeze_and_thaw_helpers_cover_supported_containers(self) -> None:
        frozen = freeze_payload({"tuple": (1, 2), "set": {3, 4}, "map": {"x": None}})
        self.assertIsInstance(frozen, MappingProxyType)
        thawed = thaw_payload(frozen)
        self.assertEqual(thawed, {"tuple": [1, 2], "set": [3, 4], "map": {"x": None}})


class EventHubConstructionTests(unittest.TestCase):
    def test_defaults_and_clock_exposure(self) -> None:
        clock = FakeClock(5.0)
        hub = EventHub(clock=clock)
        self.assertIs(hub.clock, clock)
        self.assertEqual(hub.history_size, 64)
        self.assertEqual(hub.max_queue_size, 32)
        self.assertIs(hub.policy, SlowConsumerPolicy.DROP_OLDEST)
        self.assertFalse(hub.closed)

    def test_invalid_configuration_is_rejected(self) -> None:
        calls = (
            {"history_size": -1},
            {"history_size": True},
            {"max_queue_size": 0},
            {"slow_consumer_policy": "bogus"},
            {"block_timeout": -0.1},
            {"heartbeat_interval": 0},
        )
        for kwargs in calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EventValidationError):
                    EventHub(**kwargs)  # type: ignore[arg-type]

    def test_clock_can_be_object_or_invalid(self) -> None:
        class ClockObject:
            def now(self) -> float:
                return 3.0

        self.assertEqual(EventHub(clock=ClockObject()).clock(), 3.0)
        with self.assertRaises(TypeError):
            EventHub(clock=object())

    def test_policy_string_aliases_are_normalized(self) -> None:
        self.assertIs(EventHub(slow_consumer_policy="drop").policy, SlowConsumerPolicy.DROP_OLDEST)
        self.assertIs(EventHub(slow_consumer_policy="disconnect").policy, SlowConsumerPolicy.DISCONNECT)
        self.assertIs(EventHub(slow_consumer_policy="block").policy, SlowConsumerPolicy.BLOCK_TIMEOUT)


class EventHubPublishTests(unittest.TestCase):
    def test_emit_assigns_monotonic_seq_and_injected_timestamp(self) -> None:
        clock = FakeClock(42.0)
        hub = EventHub(clock=clock)
        first = hub.emit("r1", RUN_STARTED, {"n": 1})
        clock.advance(2.0)
        second = hub.emit("r1", NODE_STARTED, {"n": 2}, node_id="a")
        self.assertEqual((first.seq, first.ts), (1, 42.0))
        self.assertEqual((second.seq, second.ts, second.node_id), (2, 44.0, "a"))

    def test_publish_accepts_mapping_and_run_event(self) -> None:
        hub = EventHub()
        by_mapping = hub.publish(
            {"run_id": "r", "seq": 1, "type": "run_started", "ts": 1.0}
        )
        by_event = hub.publish(event(run_id="r", seq=2))
        self.assertEqual((by_mapping.seq, by_event.seq), (1, 2))

    def test_explicit_seq_must_strictly_increase(self) -> None:
        hub = EventHub()
        hub.publish(event(run_id="r", seq=5))
        with self.assertRaises(EventValidationError):
            hub.publish(event(run_id="r", seq=5))
        with self.assertRaises(EventValidationError):
            hub.publish(event(run_id="r", seq=3))

    def test_emit_with_explicit_seq_validates(self) -> None:
        hub = EventHub(clock=FakeClock(1.0))
        emitted = hub.emit("r", NODE_STARTED, seq=10)
        self.assertEqual(emitted.seq, 10)
        self.assertEqual(hub.next_seq("r"), 11)

    def test_publish_validation_for_bad_arguments(self) -> None:
        hub = EventHub()
        with self.assertRaises(EventValidationError):
            hub.publish("r")
        with self.assertRaises(EventValidationError):
            hub.publish(123)  # type: ignore[arg-type]
        with self.assertRaises(EventValidationError):
            hub.next_seq("")

    def test_publish_after_close_raises(self) -> None:
        hub = EventHub()
        hub.close()
        with self.assertRaises(HubClosedError):
            hub.emit("r", RUN_STARTED)
        self.assertTrue(hub.closed)
        hub.close()

    def test_run_subscription_only_receives_matching_run(self) -> None:
        hub = EventHub()
        run_sub = hub.subscribe("r1")
        global_sub = hub.subscribe()
        hub.emit("r1", RUN_STARTED)
        hub.emit("r2", RUN_STARTED)
        self.assertEqual([item.run_id for item in list_ready(run_sub)], ["r1"])
        self.assertEqual([item.run_id for item in list_ready(global_sub)], ["r1", "r2"])

    def test_star_alias_subscribes_globally(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("*")
        self.assertIsNone(sub.run_id)
        hub.emit("x", RUN_STARTED)
        self.assertEqual(sub.get(timeout=0.05).run_id, "x")

    def test_invalid_subscription_arguments(self) -> None:
        hub = EventHub()
        for run_id in ("", 1):
            with self.subTest(run_id=run_id):
                with self.assertRaises(EventValidationError):
                    hub.subscribe(run_id)  # type: ignore[arg-type]
        for from_seq in (-1, True, 1.2):
            with self.subTest(from_seq=from_seq):
                with self.assertRaises(EventValidationError):
                    hub.subscribe("r", from_seq=from_seq)  # type: ignore[arg-type]

    def test_subscribe_after_close_raises(self) -> None:
        hub = EventHub()
        hub.close()
        with self.assertRaises(HubClosedError):
            hub.subscribe("r")


class EventHubReplayTests(unittest.TestCase):
    def test_subscribe_from_seq_replays_then_live_without_gaps_or_duplicates(self) -> None:
        hub = EventHub(history_size=10)
        for seq in range(1, 4):
            hub.emit("r", NODE_STARTED, {"seq": seq})
        sub = hub.subscribe("r", from_seq=2)
        hub.emit("r", NODE_STARTED, {"seq": 4})
        hub.emit("r", NODE_STARTED, {"seq": 5})
        received = [sub.get(timeout=0.05).seq for _ in range(4)]
        self.assertEqual(received, [2, 3, 4, 5])
        self.assertIsNone(sub.next_event(0.01))

    def test_replay_without_from_seq_skips_history(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        sub = hub.subscribe("r")
        self.assertIsNone(sub.next_event(0.01))
        hub.emit("r", NODE_STARTED)
        self.assertEqual(sub.get(timeout=0.05).seq, 2)

    def test_replay_before_first_event_is_all_history(self) -> None:
        hub = EventHub()
        for seq in range(1, 5):
            hub.emit("r", NODE_STARTED)
        sub = hub.subscribe("r", from_seq=0)
        self.assertEqual([sub.get(timeout=0.05).seq for _ in range(4)], [1, 2, 3, 4])

    def test_replay_from_seq_beyond_head_yields_only_new(self) -> None:
        hub = EventHub()
        hub.emit("r", NODE_STARTED)
        sub = hub.subscribe("r", from_seq=10)
        hub.emit("r", NODE_STARTED)
        self.assertEqual(sub.get(timeout=0.05).seq, 2)

    def test_history_ring_keeps_only_last_n_per_run(self) -> None:
        hub = EventHub(history_size=3)
        for _ in range(6):
            hub.emit("r1", NODE_STARTED)
        for _ in range(2):
            hub.emit("r2", NODE_STARTED)
        self.assertEqual([item.seq for item in hub.history("r1")], [4, 5, 6])
        self.assertEqual([item.seq for item in hub.history("r2")], [1, 2])
        self.assertEqual(hub.history("missing"), ())

    def test_history_ring_from_seq_returns_available_suffix(self) -> None:
        hub = EventHub(history_size=2)
        for _ in range(5):
            hub.emit("r", NODE_STARTED)
        sub = hub.subscribe("r", from_seq=1)
        self.assertEqual([sub.get(timeout=0.05).seq for _ in range(2)], [4, 5])

    def test_zero_history_size_disables_replay(self) -> None:
        hub = EventHub(history_size=0)
        for _ in range(3):
            hub.emit("r", NODE_STARTED)
        self.assertEqual(hub.history("r"), ())
        sub = hub.subscribe("r", from_seq=1)
        self.assertIsNone(sub.next_event(0.01))

    def test_global_replay_merges_runs_in_publish_order(self) -> None:
        hub = EventHub(history_size=5)
        hub.emit("a", NODE_STARTED)
        hub.emit("b", NODE_STARTED)
        hub.emit("a", NODE_STARTED)
        hub.emit("b", NODE_STARTED)
        sub = hub.subscribe(None, from_seq=0)
        got = [sub.get(timeout=0.05).run_id for _ in range(4)]
        self.assertEqual(got, ["a", "b", "a", "b"])
        hub.emit("c", NODE_STARTED)
        self.assertEqual(sub.get(timeout=0.05).run_id, "c")

    def test_history_returns_tuple_snapshot(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        snapshot = hub.history("r")
        self.assertIsInstance(snapshot, tuple)
        hub.emit("r", NODE_STARTED)
        self.assertEqual(len(snapshot), 1)

    def test_subscribe_replay_and_live_transition_is_atomic_under_lock(self) -> None:
        hub = EventHub(history_size=100)
        for _ in range(20):
            hub.emit("r", NODE_STARTED)
        sub = hub.subscribe("r", from_seq=0, max_queue_size=100)
        publisher = threading.Thread(target=publish_sequences, args=(hub, 21, 80))
        publisher.start()
        publisher.join(timeout=2)
        self.assertFalse(publisher.is_alive())
        received = [sub.get(timeout=0.05).seq for _ in range(80)]
        self.assertEqual(received, list(range(1, 81)))


class EventHubSubscriptionTests(unittest.TestCase):
    def test_unsubscribe_is_idempotent_and_marks_inactive(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r")
        self.assertTrue(sub.active)
        sub.unsubscribe()
        sub.unsubscribe()
        self.assertFalse(sub.active)
        self.assertTrue(sub.closed)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_context_manager_unsubscribes(self) -> None:
        hub = EventHub()
        with hub.subscribe("r") as sub:
            self.assertEqual(hub.stats()["active_subscriptions"], 1)
            self.assertIs(sub.run_id, "r")
        self.assertFalse(sub.active)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_closed_subscription_get_raises(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r")
        sub.unsubscribe()
        with self.assertRaises(SubscriptionClosed):
            sub.get(timeout=0.01)
        self.assertIsNone(sub.next_event(0.01))

    def test_get_timeout_raises_queue_empty(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r")
        with self.assertRaises(queue.Empty):
            sub.get(timeout=0.01)
        self.assertIsNone(sub.next_event(0.01))

    def test_subscription_iterator_yields_until_unsubscribed(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r")
        hub.emit("r", RUN_STARTED)
        hub.emit("r", NODE_STARTED)
        iterator = iter(sub)
        self.assertEqual(next(iterator).seq, 1)
        self.assertEqual(next(iterator).seq, 2)
        sub.unsubscribe()
        self.assertEqual(list(iterator), [])

    def test_closing_hub_disconnects_all_subscriptions(self) -> None:
        hub = EventHub()
        first = hub.subscribe("a")
        second = hub.subscribe()
        hub.close()
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)
        self.assertIsNone(first.next_event(0.01))

    def test_hub_context_manager_closes(self) -> None:
        with EventHub() as hub:
            sub = hub.subscribe("r")
        self.assertTrue(hub.closed)
        self.assertTrue(sub.closed)


class EventHubBackpressureTests(unittest.TestCase):
    def test_drop_oldest_keeps_newest_events_and_counts_drops(self) -> None:
        hub = EventHub(slow_consumer_policy="drop_oldest")
        sub = hub.subscribe("r", max_queue_size=3)
        for _ in range(5):
            hub.emit("r", NODE_STARTED)
        self.assertEqual([sub.get(timeout=0.05).seq for _ in range(3)], [3, 4, 5])
        self.assertEqual(sub.dropped, 2)
        self.assertEqual(hub.dropped, 2)

    def test_drop_oldest_works_through_replay_overflow(self) -> None:
        hub = EventHub(history_size=10, max_queue_size=2)
        for _ in range(5):
            hub.emit("r", NODE_STARTED)
        sub = hub.subscribe("r", from_seq=1)
        self.assertEqual([sub.get(timeout=0.05).seq for _ in range(2)], [4, 5])
        self.assertEqual(sub.dropped, 3)

    def test_disconnect_policy_closes_subscription_on_overflow(self) -> None:
        hub = EventHub(slow_consumer_policy="disconnect")
        sub = hub.subscribe("r", max_queue_size=2)
        hub.emit("r", NODE_STARTED)
        hub.emit("r", NODE_STARTED)
        self.assertTrue(sub.active)
        hub.emit("r", NODE_STARTED)
        self.assertTrue(sub.disconnected)
        self.assertTrue(sub.closed)
        self.assertEqual(sub.dropped, 1)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)
        self.assertIsNone(sub.next_event(0.01))

    def test_block_timeout_drops_when_consumer_stalls(self) -> None:
        hub = EventHub(slow_consumer_policy="block_timeout", block_timeout=0.01)
        sub = hub.subscribe("r", max_queue_size=1)
        hub.emit("r", NODE_STARTED)
        started = time.monotonic()
        hub.emit("r", NODE_STARTED)
        elapsed = time.monotonic() - started
        self.assertEqual(sub.dropped, 1)
        self.assertTrue(sub.active)
        self.assertGreaterEqual(elapsed, 0.005)
        self.assertEqual(sub.get(timeout=0.05).seq, 1)

    def test_block_timeout_delivers_when_space_frees_during_timeout(self) -> None:
        hub = EventHub(slow_consumer_policy="block_timeout", block_timeout=0.2)
        sub = hub.subscribe("r", max_queue_size=1)
        hub.emit("r", NODE_STARTED)
        thread = threading.Thread(target=hub.emit, args=("r", NODE_STARTED))
        thread.start()
        time.sleep(0.01)
        self.assertEqual(sub.get(timeout=0.05).seq, 1)
        thread.join(timeout=1)
        self.assertEqual(sub.get(timeout=0.05).seq, 2)
        self.assertEqual(sub.dropped, 0)

    def test_per_subscription_policy_and_queue_size_override_defaults(self) -> None:
        hub = EventHub(slow_consumer_policy="disconnect")
        sub = hub.subscribe("r", max_queue_size=2, slow_consumer_policy="drop_oldest")
        self.assertIs(sub.policy, SlowConsumerPolicy.DROP_OLDEST)
        self.assertEqual(sub.max_queue_size, 2)
        for _ in range(4):
            hub.emit("r", NODE_STARTED)
        self.assertEqual([sub.get(timeout=0.05).seq for _ in range(2)], [3, 4])
        self.assertTrue(sub.active)

    def test_backpressure_stats_and_hub_stats(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r", max_queue_size=1)
        hub.emit("r", NODE_STARTED)
        hub.emit("r", NODE_STARTED)
        stats = hub.stats()
        self.assertEqual(stats["published"], 2)
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(stats["active_subscriptions"], 1)
        self.assertEqual(stats["history_runs"], 1)
        bp = hub.backpressure_stats()
        self.assertEqual(bp["pending"], 1)
        self.assertEqual(bp["dropped"], 1)
        self.assertEqual(sub.delivered, 0)

    def test_delivered_counter_tracks_successful_offers(self) -> None:
        hub = EventHub()
        sub = hub.subscribe("r")
        hub.emit("r", NODE_STARTED)
        hub.emit("r", NODE_STARTED)
        self.assertEqual(hub.stats()["delivered"], 2)
        self.assertEqual(sub.delivered, 0)
        sub.get(timeout=0.05)
        self.assertEqual(sub.delivered, 1)


class EventHubHeartbeatTests(unittest.TestCase):
    def test_manual_heartbeat_uses_next_seq_and_injected_clock(self) -> None:
        clock = FakeClock(9.0)
        hub = EventHub(clock=clock)
        hub.emit("r", RUN_STARTED)
        beat = hub.heartbeat("r")
        self.assertIs(beat.type, HEARTBEAT)
        self.assertEqual((beat.seq, beat.ts), (2, 9.0))
        self.assertEqual(hub.stats()["heartbeats"], 1)

    def test_manual_heartbeat_can_override_timestamp_and_validates(self) -> None:
        hub = EventHub(clock=FakeClock(9.0))
        self.assertEqual(hub.heartbeat("r", now=3.5).ts, 3.5)
        with self.assertRaises(EventValidationError):
            hub.heartbeat("")
        with self.assertRaises(EventValidationError):
            hub.heartbeat("r", now=-1)

    def test_tick_disabled_without_interval(self) -> None:
        clock = FakeClock(0.0)
        hub = EventHub(clock=clock)
        hub.emit("r", RUN_STARTED)
        clock.advance(100)
        self.assertEqual(hub.tick(), [])

    def test_tick_generates_heartbeat_after_interval(self) -> None:
        clock = FakeClock(0.0)
        hub = EventHub(clock=clock, heartbeat_interval=5.0)
        hub.emit("r", RUN_STARTED)
        clock.advance(4.9)
        self.assertEqual(hub.tick(), [])
        clock.advance(0.1)
        beats = hub.tick()
        self.assertEqual(len(beats), 1)
        self.assertIs(beats[0].type, HEARTBEAT)
        self.assertEqual((beats[0].seq, beats[0].ts), (2, 5.0))
        self.assertEqual(hub.tick(), [])
        clock.advance(5.0)
        self.assertEqual(hub.tick()[0].seq, 3)

    def test_tick_can_target_specific_runs(self) -> None:
        clock = FakeClock(0.0)
        hub = EventHub(clock=clock, heartbeat_interval=1.0)
        hub.emit("a", RUN_STARTED)
        hub.emit("b", RUN_STARTED)
        clock.advance(2.0)
        beats = hub.tick(run_ids=("b", "b"))
        self.assertEqual([item.run_id for item in beats], ["b"])

    def test_tick_and_heartbeat_after_close_raise(self) -> None:
        hub = EventHub(heartbeat_interval=1.0)
        hub.close()
        with self.assertRaises(HubClosedError):
            hub.heartbeat("r")
        with self.assertRaises(HubClosedError):
            hub.tick()

    def test_heartbeat_is_broadcast_and_preserved_in_history(self) -> None:
        clock = FakeClock(0.0)
        hub = EventHub(clock=clock, heartbeat_interval=1.0)
        hub.emit("r", RUN_STARTED)
        sub = hub.subscribe("r")
        clock.advance(1.0)
        hub.tick()
        received = sub.get(timeout=0.05)
        self.assertIs(received.type, HEARTBEAT)
        self.assertEqual(hub.history("r")[-1], received)

    def test_invalid_clock_result_is_reported(self) -> None:
        hub = EventHub(clock=lambda: "bad")
        with self.assertRaises(EventValidationError):
            hub.emit("r", RUN_STARTED)


def list_ready(subscription) -> list:
    items = []
    while True:
        item = subscription.next_event(0.005)
        if item is None:
            return items
        items.append(item)


def publish_sequences(hub: EventHub, start: int, stop: int) -> None:
    for _ in range(start, stop + 1):
        hub.emit("r", NODE_STARTED)


if __name__ == "__main__":
    unittest.main()

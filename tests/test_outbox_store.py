from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.outbox import (
    SNAPSHOT_FORMAT,
    SNAPSHOT_VERSION,
    InMemoryOutboxStore,
    MAX_PAYLOAD_BYTES,
    OutboxDuplicateMessageError,
    OutboxFencingError,
    OutboxIdempotencyConflictError,
    OutboxLeaseExpiredError,
    OutboxMessage,
    OutboxNotFoundError,
    OutboxSnapshotError,
    OutboxState,
    OutboxStateError,
    OutboxStore,
    OutboxValidationError,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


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


class OutboxModelTests(unittest.TestCase):
    def test_requires_non_empty_core_strings(self) -> None:
        for field_name in (
            "message_id",
            "aggregate_type",
            "aggregate_id",
            "event_type",
        ):
            with self.subTest(field=field_name):
                kwargs = {
                    "message_id": "m1",
                    "aggregate_type": "order",
                    "aggregate_id": "1",
                    "event_type": "created",
                }
                kwargs[field_name] = "  "
                with self.assertRaises(OutboxValidationError):
                    OutboxMessage(**kwargs)

    def test_normalizes_naive_and_offset_timestamps_to_utc(self) -> None:
        offset = timezone(timedelta(hours=2))
        message = OutboxMessage(
            message_id="m1",
            aggregate_type="order",
            aggregate_id="1",
            event_type="created",
            created_at=datetime(2026, 1, 1, 14, 0, tzinfo=offset),
            available_at=datetime(2026, 1, 1, 12, 0),
        )
        self.assertEqual(message.created_at, NOW)
        self.assertEqual(message.available_at, NOW)
        self.assertEqual(message.created_at.tzinfo, timezone.utc)

    def test_rejects_available_at_before_created_at(self) -> None:
        with self.assertRaises(OutboxValidationError):
            make_message(
                FakeClock(),
                available_at=NOW - timedelta(seconds=1),
            )

    def test_validates_attempt_bounds(self) -> None:
        bad = (
            {"attempts": -1},
            {"attempts": True},
            {"max_attempts": 0},
            {"max_attempts": False},
            {"attempts": 3, "max_attempts": 2},
        )
        for overrides in bad:
            with self.subTest(overrides=overrides):
                with self.assertRaises(OutboxValidationError):
                    make_message(FakeClock(), **overrides)

    def test_validates_state_specific_fields(self) -> None:
        claim_owner = "worker-1"
        expiry = NOW + timedelta(seconds=30)
        bad = (
            {"state": "pending", "claimed_by": claim_owner},
            {"state": "pending", "claim_expires_at": expiry},
            {"state": "claimed", "claimed_by": None, "claim_expires_at": expiry, "fencing_token": 1},
            {"state": "claimed", "claimed_by": claim_owner, "claim_expires_at": expiry, "fencing_token": 0},
            {"state": "delivered", "delivered_at": None},
            {"state": "dead", "delivered_at": NOW},
            {"state": "dead", "claimed_by": claim_owner},
        )
        for overrides in bad:
            with self.subTest(overrides=overrides):
                with self.assertRaises(OutboxValidationError):
                    make_message(FakeClock(), **overrides)

    def test_validates_payload_as_finite_json_mapping(self) -> None:
        bad_payloads: tuple[Any, ...] = (
            [],
            {1: "value"},
            {"x": float("nan")},
            {"x": float("inf")},
            {"x": object()},
            {"x": 10**5000},
        )
        for index, payload in enumerate(bad_payloads):
            with self.subTest(case=index):
                with self.assertRaises(OutboxValidationError):
                    make_message(FakeClock(), payload=payload)

    def test_rejects_circular_payload(self) -> None:
        payload: dict[str, Any] = {}
        payload["self"] = payload
        with self.assertRaises(OutboxValidationError):
            make_message(FakeClock(), payload=payload)

    def test_enforces_payload_size_and_depth(self) -> None:
        with self.assertRaises(OutboxValidationError):
            make_message(FakeClock(), payload={"data": "x" * MAX_PAYLOAD_BYTES})
        nested: dict[str, Any] = {}
        cursor = nested
        for _ in range(18):
            cursor["next"] = {}
            cursor = cursor["next"]
        with self.assertRaises(OutboxValidationError):
            make_message(FakeClock(), payload=nested)

    def test_normalizes_and_validates_headers(self) -> None:
        message = make_message(FakeClock(), headers={"trace": "abc"})
        self.assertEqual(message.headers, {"trace": "abc"})
        for headers in (
            {"x": 1},
            {"x": "bad\nvalue"},
            {"": "value"},
            {"x": "v" * 2049},
        ):
            with self.subTest(headers=headers):
                with self.assertRaises(OutboxValidationError):
                    make_message(FakeClock(), headers=headers)

    def test_clone_deep_copies_payload_and_headers(self) -> None:
        message = make_message(FakeClock(), payload={"nested": {"x": 1}}, headers={"a": "b"})
        clone = message.clone()
        clone.payload["nested"]["x"] = 2
        clone.headers["a"] = "changed"
        self.assertEqual(message.payload, {"nested": {"x": 1}})
        self.assertEqual(message.headers, {"a": "b"})

    def test_to_dict_and_from_dict_round_trip(self) -> None:
        message = make_message(
            FakeClock(),
            message_id="m1",
            payload={"items": [1, True, None]},
            headers={"trace": "t"},
            idempotency_key="idem-1",
            partition_key="customer-1",
        )
        restored = OutboxMessage.from_dict(message.to_dict())
        self.assertEqual(restored, message)
        self.assertIsInstance(restored.payload, dict)

    def test_from_dict_rejects_unknown_missing_and_bad_timestamp(self) -> None:
        data = make_message(FakeClock()).to_dict()
        cases = [
            {**data, "unknown": 1},
            {key: value for key, value in data.items() if key != "event_type"},
            {**data, "created_at": "not-a-time"},
        ]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                with self.assertRaises(Exception):
                    OutboxMessage.from_dict(candidate)

    def test_state_coercion_and_terminal_property(self) -> None:
        pending = make_message(FakeClock(), state="pending")
        self.assertIs(pending.state, OutboxState.PENDING)
        self.assertFalse(pending.is_terminal)
        dead = make_message(FakeClock(), state="dead")
        delivered = make_message(
            FakeClock(),
            state="delivered",
            delivered_at=NOW,
        )
        self.assertTrue(dead.is_terminal)
        self.assertTrue(delivered.is_terminal)


class OutboxStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = InMemoryOutboxStore(clock=self.clock)

    def test_in_memory_store_satisfies_protocol(self) -> None:
        self.assertIsInstance(self.store, OutboxStore)

    def test_append_message_persists_and_returns_safe_clone(self) -> None:
        original = make_message(self.clock, payload={"items": [1]})
        appended = self.store.append(original)
        self.assertEqual(appended, original)
        appended.payload["items"].append(2)
        stored = self.store.get("msg-1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored.payload, {"items": [1]})
        self.assertEqual(len(self.store), 1)

    def test_append_fields_uses_injected_clock_and_id_factory(self) -> None:
        store = InMemoryOutboxStore(clock=self.clock, id_factory=lambda: "generated-1")
        appended = store.append(
            aggregate_type="order",
            aggregate_id="42",
            event_type="order.paid",
            payload={"ok": True},
            idempotency_key="pay-42",
        )
        self.assertEqual(appended.message_id, "generated-1")
        self.assertEqual(appended.created_at, NOW)
        self.assertEqual(appended.available_at, NOW)
        self.assertIs(appended.state, OutboxState.PENDING)

    def test_append_is_idempotent_for_same_key_and_logical_event(self) -> None:
        first = self.store.append(
            make_message(self.clock, message_id="first", idempotency_key="idem-1")
        )
        self.clock.advance(10)
        second = self.store.append(
            make_message(self.clock, message_id="second", idempotency_key="idem-1")
        )
        self.assertEqual(second.message_id, "first")
        self.assertEqual(second.created_at, first.created_at)
        self.assertEqual(len(self.store), 1)

    def test_append_same_message_instance_is_idempotent(self) -> None:
        message = make_message(self.clock, idempotency_key="idem-1")
        self.assertEqual(self.store.append(message), self.store.append(message))
        self.assertEqual(len(self.store), 1)

    def test_append_conflicting_idempotency_content_raises(self) -> None:
        self.store.append(make_message(self.clock, idempotency_key="idem-1"))
        with self.assertRaises(OutboxIdempotencyConflictError):
            self.store.append(
                make_message(
                    self.clock,
                    message_id="msg-2",
                    idempotency_key="idem-1",
                    payload={"changed": True},
                )
            )
        self.assertEqual(len(self.store), 1)

    def test_append_duplicate_message_id_without_same_event_raises(self) -> None:
        self.store.append(make_message(self.clock))
        with self.assertRaises(OutboxDuplicateMessageError):
            self.store.append(make_message(self.clock, payload={"different": True}))
        with self.assertRaises(OutboxDuplicateMessageError):
            self.store.append(make_message(self.clock, idempotency_key="new-key"))

    def test_append_without_key_allows_distinct_messages_with_same_content(self) -> None:
        self.store.append(make_message(self.clock, message_id="m1"))
        self.store.append(make_message(self.clock, message_id="m2"))
        self.assertEqual(len(self.store), 2)

    def test_append_rejects_mixed_message_and_field_arguments(self) -> None:
        with self.assertRaises(OutboxValidationError):
            self.store.append(make_message(self.clock), aggregate_type="other")

    def test_get_returns_none_when_missing(self) -> None:
        self.assertIsNone(self.store.get("does-not-exist"))

    def test_claim_respects_limit_availability_and_order(self) -> None:
        self.store.append(make_message(self.clock, message_id="late", available_at=NOW + timedelta(seconds=10)))
        self.store.append(make_message(self.clock, message_id="second"))
        self.store.append(make_message(self.clock, message_id="third"))
        claimed = self.store.claim_batch("worker", 2, 30)
        self.assertEqual([message.message_id for message in claimed], ["second", "third"])
        self.clock.advance(10)
        remaining = self.store.claim_batch("worker", 2, 30)
        self.assertEqual([message.message_id for message in remaining], ["late"])

    def test_claim_increments_attempts_and_fencing_token(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        self.assertIs(claimed.state, OutboxState.CLAIMED)
        self.assertEqual(claimed.attempts, 1)
        self.assertEqual(claimed.fencing_token, 1)
        self.assertEqual(claimed.claimed_by, "worker-1")
        self.assertEqual(claimed.claim_expires_at, NOW + timedelta(seconds=30))

    def test_claim_skips_active_lease(self) -> None:
        self.store.append(make_message(self.clock))
        self.assertEqual(len(self.store.claim_batch("worker-1", 5, 30)), 1)
        self.clock.advance(29)
        self.assertEqual(self.store.claim_batch("worker-2", 5, 30), [])

    def test_claim_reclaims_expired_lease_and_fences_old_holder(self) -> None:
        self.store.append(make_message(self.clock))
        old = self.store.claim_batch("worker-1", 1, 30)[0]
        self.clock.advance(30)
        new = self.store.claim_batch("worker-2", 1, 30)[0]
        self.assertEqual(new.attempts, 2)
        self.assertEqual(new.fencing_token, old.fencing_token + 1)
        self.assertEqual(new.claimed_by, "worker-2")
        with self.assertRaises(OutboxFencingError):
            self.store.mark_delivered(old.message_id, old.fencing_token, worker_id="worker-1")

    def test_explicit_reclaim_expired_returns_pending(self) -> None:
        self.store.append(make_message(self.clock))
        self.store.claim_batch("worker-1", 1, 10)
        self.clock.advance(10)
        self.assertEqual(self.store.reclaim_expired(), 1)
        message = self.store.get("msg-1")
        self.assertIs(message.state, OutboxState.PENDING)
        self.assertIsNone(message.claimed_by)
        self.assertEqual(self.store.reclaim_expired(), 0)

    def test_reclaim_exhausted_lease_dead_letters(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=1))
        self.store.claim_batch("worker-1", 1, 10)
        self.clock.advance(10)
        self.assertEqual(self.store.reclaim_expired(), 1)
        message = self.store.get("msg-1")
        self.assertIs(message.state, OutboxState.DEAD)
        self.assertIn("expired", message.last_error)

    def test_mark_delivered_sets_timestamp_and_clears_claim(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        self.clock.advance(5)
        delivered = self.store.mark_delivered(
            claimed.message_id,
            claimed.fencing_token,
            worker_id="worker-1",
        )
        self.assertIs(delivered.state, OutboxState.DELIVERED)
        self.assertEqual(delivered.delivered_at, NOW + timedelta(seconds=5))
        self.assertIsNone(delivered.claimed_by)
        self.assertIsNone(delivered.claim_expires_at)
        self.assertIsNone(delivered.last_error)

    def test_mark_delivered_rejects_stale_fencing_token(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        with self.assertRaises(OutboxFencingError):
            self.store.mark_delivered(claimed.message_id, claimed.fencing_token + 1)
        self.assertIs(self.store.get("msg-1").state, OutboxState.CLAIMED)

    def test_mark_delivered_rejects_wrong_worker(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        with self.assertRaises(OutboxFencingError):
            self.store.mark_delivered(claimed.message_id, claimed.fencing_token, worker_id="worker-2")

    def test_mark_delivered_rejects_expired_lease_before_reclaim(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 10)[0]
        self.clock.advance(10)
        with self.assertRaises(OutboxLeaseExpiredError):
            self.store.mark_delivered(claimed.message_id, claimed.fencing_token)

    def test_mark_delivered_rejects_non_claimed_and_missing(self) -> None:
        self.store.append(make_message(self.clock))
        with self.assertRaises(OutboxStateError):
            self.store.mark_delivered("msg-1", 0)
        with self.assertRaises(OutboxNotFoundError):
            self.store.mark_delivered("missing", 1)

    def test_mark_failed_requeues_pending_with_error(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        self.clock.advance(2)
        failed = self.store.mark_failed(
            claimed.message_id,
            RuntimeError("broker down"),
            claimed.fencing_token,
            worker_id="worker-1",
        )
        self.assertIs(failed.state, OutboxState.PENDING)
        self.assertEqual(failed.attempts, 1)
        self.assertEqual(failed.last_error, "RuntimeError: broker down")
        self.assertEqual(failed.available_at, NOW + timedelta(seconds=2))
        self.assertIsNone(failed.claimed_by)

    def test_mark_failed_delay_sets_available_at(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker-1", 1, 30)[0]
        failed = self.store.mark_failed(
            claimed.message_id,
            "temporary",
            claimed.fencing_token,
            delay_seconds=12.5,
        )
        self.assertEqual(failed.available_at, NOW + timedelta(seconds=12.5))
        self.assertEqual(failed.last_error, "temporary")

    def test_mark_failed_dead_letters_after_max_attempts(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=2))
        first = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_failed(first.message_id, "one", first.fencing_token)
        second = self.store.claim_batch("worker", 1, 30)[0]
        self.assertEqual(second.attempts, 2)
        dead = self.store.mark_failed(second.message_id, "two", second.fencing_token)
        self.assertIs(dead.state, OutboxState.DEAD)
        self.assertEqual(dead.last_error, "two")
        self.assertEqual(self.store.claim_batch("worker", 1, 30), [])

    def test_mark_failed_respects_dispatcher_attempt_cap(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=5))
        first = self.store.claim_batch("worker", 1, 30, max_attempts=1)[0]
        dead = self.store.mark_failed(
            first.message_id,
            "capped",
            first.fencing_token,
            max_attempts=1,
        )
        self.assertIs(dead.state, OutboxState.DEAD)

    def test_mark_failed_rejects_stale_token_and_missing(self) -> None:
        self.store.append(make_message(self.clock))
        claimed = self.store.claim_batch("worker", 1, 30)[0]
        with self.assertRaises(OutboxFencingError):
            self.store.mark_failed(claimed.message_id, "x", claimed.fencing_token + 1)
        with self.assertRaises(OutboxNotFoundError):
            self.store.mark_failed("missing", "x", 1)

    def test_reschedule_pending_and_claimed_messages(self) -> None:
        self.store.append(make_message(self.clock, message_id="pending"))
        self.store.append(make_message(self.clock, message_id="claimed"))
        claimed = self.store.claim_batch("worker", 1, 30, ordered_partitions=False)[0]
        self.assertEqual(claimed.message_id, "pending")
        pending = self.store.reschedule("claimed", 5)
        self.assertEqual(pending.available_at, NOW + timedelta(seconds=5))
        released = self.store.reschedule(
            "pending",
            8,
            fencing_token=claimed.fencing_token,
        )
        self.assertIs(released.state, OutboxState.PENDING)
        self.assertIsNone(released.claimed_by)
        self.assertEqual(released.available_at, NOW + timedelta(seconds=8))

    def test_reschedule_requires_fence_and_rejects_terminal(self) -> None:
        self.store.append(make_message(self.clock, message_id="m1"))
        self.store.append(make_message(self.clock, message_id="m2"))
        claimed = self.store.claim_batch("worker", 1, 30)[0]
        if claimed.message_id != "m1":
            claimed = self.store.claim_batch("worker", 1, 30)[0]
        with self.assertRaises(OutboxValidationError):
            self.store.reschedule(claimed.message_id, 5)
        delivered = self.store.mark_delivered(claimed.message_id, claimed.fencing_token)
        with self.assertRaises(OutboxStateError):
            self.store.reschedule(delivered.message_id, 5)

    def test_dead_letters_are_filtered_ordered_and_paginated(self) -> None:
        self.store.append(
            make_message(
                self.clock,
                message_id="a",
                event_type="a.failed",
                aggregate_type="a",
                max_attempts=1,
            )
        )
        self.clock.advance(1)
        self.store.append(
            make_message(
                self.clock,
                message_id="b",
                event_type="b.failed",
                aggregate_type="b",
                max_attempts=1,
            )
        )
        for message_id in ("a", "b"):
            claimed = self.store.claim_batch("worker", 1, 30)[0]
            self.store.mark_failed(claimed.message_id, "boom", claimed.fencing_token)
        dead = self.store.list_dead_letters()
        self.assertEqual([item.message_id for item in dead], ["a", "b"])
        self.assertEqual([item.message_id for item in self.store.dead_letters(limit=1, offset=1)], ["b"])
        self.assertEqual([item.message_id for item in self.store.list_dead_letters(aggregate_type="a")], ["a"])
        self.assertEqual([item.message_id for item in self.store.list_dead_letters(event_type="b.failed")], ["b"])

    def test_requeue_dead_message_resets_attempts_and_error(self) -> None:
        self.store.append(make_message(self.clock, max_attempts=1))
        claimed = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_failed(claimed.message_id, "boom", claimed.fencing_token)
        self.clock.advance(5)
        requeued = self.store.requeue("msg-1")
        self.assertIs(requeued.state, OutboxState.PENDING)
        self.assertEqual(requeued.attempts, 0)
        self.assertIsNone(requeued.last_error)
        self.assertEqual(requeued.available_at, NOW + timedelta(seconds=5))
        self.assertEqual(requeued.fencing_token, 1)
        self.assertEqual(self.store.claim_batch("worker", 1, 30)[0].fencing_token, 2)

    def test_requeue_rejects_non_dead_and_missing(self) -> None:
        self.store.append(make_message(self.clock))
        with self.assertRaises(OutboxStateError):
            self.store.requeue("msg-1")
        with self.assertRaises(OutboxNotFoundError):
            self.store.requeue("missing")

    def test_purge_delivered_by_cutoff_and_relative_age(self) -> None:
        self.store.append(make_message(self.clock, message_id="old"))
        old = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_delivered(old.message_id, old.fencing_token)
        self.clock.advance(20)
        self.store.append(make_message(self.clock, message_id="new"))
        new = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_delivered(new.message_id, new.fencing_token)
        self.assertEqual(self.store.purge_delivered(older_than=10), 1)
        self.assertIsNone(self.store.get("old"))
        self.assertIsNotNone(self.store.get("new"))
        self.assertEqual(self.store.purge_delivered(cutoff=NOW + timedelta(seconds=30)), 1)

    def test_purge_delivered_releases_idempotency_key(self) -> None:
        self.store.append(
            make_message(self.clock, message_id="m1", idempotency_key="idem", max_attempts=1)
        )
        claimed = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_delivered(claimed.message_id, claimed.fencing_token)
        self.clock.advance(10)
        self.assertEqual(self.store.purge_delivered(older_than=0), 1)
        reappended = self.store.append(
            make_message(
                self.clock,
                message_id="m2",
                idempotency_key="idem",
                payload={"new": True},
            )
        )
        self.assertEqual(reappended.message_id, "m2")

    def test_stats_reports_counts_and_oldest_pending_age(self) -> None:
        self.store.append(make_message(self.clock, message_id="d1"))
        self.store.append(make_message(self.clock, message_id="p1"))
        delivered = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_delivered(delivered.message_id, delivered.fencing_token)
        self.clock.advance(5)
        self.store.append(make_message(self.clock, message_id="p2"))
        self.clock.advance(2)
        stats = self.store.stats()
        self.assertEqual(stats.pending, 2)
        self.assertEqual(stats.claimed, 0)
        self.assertEqual(stats.delivered, 1)
        self.assertEqual(stats.dead, 0)
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats.oldest_pending_at, NOW)
        self.assertEqual(stats.oldest_pending_age_seconds, 7.0)
        self.assertEqual(stats.to_dict()["pending"], 2)

    def test_ordered_partitions_block_unavailable_head(self) -> None:
        store = InMemoryOutboxStore(clock=self.clock, ordered_partitions=True)
        store.append(
            make_message(
                self.clock,
                message_id="head",
                partition_key="customer-1",
                available_at=NOW + timedelta(seconds=10),
            )
        )
        store.append(make_message(self.clock, message_id="tail", partition_key="customer-1"))
        self.assertEqual(store.claim_batch("worker", 10, 30), [])
        self.clock.advance(10)
        claimed = store.claim_batch("worker", 10, 30)
        self.assertEqual([message.message_id for message in claimed], ["head"])

    def test_ordered_partitions_wait_for_claimed_head_then_advance(self) -> None:
        store = InMemoryOutboxStore(clock=self.clock, ordered_partitions=True)
        store.append(make_message(self.clock, message_id="one", partition_key="p"))
        store.append(make_message(self.clock, message_id="two", partition_key="p"))
        first = store.claim_batch("worker", 10, 30)[0]
        self.assertEqual(first.message_id, "one")
        self.assertEqual(store.claim_batch("worker", 10, 30), [])
        store.mark_delivered(first.message_id, first.fencing_token)
        second = store.claim_batch("worker", 10, 30)[0]
        self.assertEqual(second.message_id, "two")

    def test_ordered_partitions_do_not_block_unpartitioned_messages(self) -> None:
        store = InMemoryOutboxStore(clock=self.clock, ordered_partitions=True)
        store.append(
            make_message(
                self.clock,
                message_id="blocked-head",
                partition_key="p",
                available_at=NOW + timedelta(seconds=10),
            )
        )
        store.append(make_message(self.clock, message_id="blocked-tail", partition_key="p"))
        store.append(make_message(self.clock, message_id="free-1"))
        store.append(make_message(self.clock, message_id="free-2"))
        claimed = store.claim_batch("worker", 10, 30, ordered_partitions=True)
        self.assertEqual([message.message_id for message in claimed], ["free-1", "free-2"])

    def test_snapshot_round_trip_preserves_order_and_state(self) -> None:
        self.store.append(make_message(self.clock, message_id="m1"))
        first = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_delivered(first.message_id, first.fencing_token)
        self.store.append(make_message(self.clock, message_id="m2", max_attempts=1))
        second = self.store.claim_batch("worker", 1, 30)[0]
        self.store.mark_failed(second.message_id, "boom", second.fencing_token)
        self.store.append(make_message(self.clock, message_id="m3"))
        third = self.store.claim_batch("worker", 1, 30)[0]
        self.store.append(make_message(self.clock, message_id="m4", idempotency_key="idem-4"))
        snapshot = self.store.export_snapshot()
        imported = InMemoryOutboxStore(clock=self.clock)
        self.assertEqual(imported.import_snapshot(snapshot), 4)
        self.assertEqual(imported.export_snapshot(), snapshot)
        self.assertIs(imported.get("m1").state, OutboxState.DELIVERED)
        self.assertIs(imported.get("m2").state, OutboxState.DEAD)
        self.assertEqual(imported.get("m3").fencing_token, third.fencing_token)
        self.assertIs(imported.get("m4").state, OutboxState.PENDING)

    def test_snapshot_merge_is_atomic_on_conflict(self) -> None:
        self.store.append(make_message(self.clock, message_id="existing"))
        other = InMemoryOutboxStore(clock=self.clock)
        other.append(make_message(self.clock, message_id="new"))
        snapshot = other.export_snapshot()
        self.assertEqual(self.store.import_snapshot(snapshot, replace=False), 1)
        self.assertEqual(len(self.store), 2)
        before = self.store.export_snapshot()
        with self.assertRaises(OutboxSnapshotError):
            self.store.import_snapshot(snapshot, replace=False)
        self.assertEqual(self.store.export_snapshot(), before)

    def test_snapshot_rejects_invalid_envelopes_and_duplicates(self) -> None:
        message = make_message(self.clock, idempotency_key="dupe-key").to_dict()
        invalid = [
            "{",
            json.dumps({"format": "wrong", "version": SNAPSHOT_VERSION, "messages": []}),
            json.dumps({"format": SNAPSHOT_FORMAT, "version": 99, "messages": []}),
            json.dumps({"format": SNAPSHOT_FORMAT, "version": 1.0, "messages": []}),
            json.dumps({"format": SNAPSHOT_FORMAT, "version": SNAPSHOT_VERSION, "messages": [message, message]}),
            json.dumps(
                {
                    "format": SNAPSHOT_FORMAT,
                    "version": SNAPSHOT_VERSION,
                    "messages": [
                        message,
                        {**message, "message_id": "m2"},
                    ],
                }
            ),
        ]
        for payload in invalid:
            with self.subTest(payload=payload[:30]):
                with self.assertRaises(OutboxSnapshotError):
                    self.store.import_snapshot(payload)
        self.assertEqual(len(self.store), 0)

    def test_concurrent_idempotent_append_creates_one_message(self) -> None:
        workers = 12
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(
                    lambda index: self.store.append(
                        aggregate_type="order",
                        aggregate_id="1",
                        event_type="created",
                        payload={"value": 1},
                        idempotency_key="shared-key",
                    ),
                    range(workers),
                )
            )
        self.assertEqual({message.message_id for message in results}, {results[0].message_id})
        self.assertEqual(len(self.store), 1)

    def test_concurrent_claim_has_single_winner(self) -> None:
        self.store.append(make_message(self.clock))
        workers = 12
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(
                    lambda index: self.store.claim_batch(f"worker-{index}", 1, 30),
                    range(workers),
                )
            )
        winners = [batch[0] for batch in results if batch]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].fencing_token, 1)

    def test_invalid_store_arguments_raise_validation_errors(self) -> None:
        self.store.append(make_message(self.clock))
        cases = [
            lambda: self.store.claim_batch("", 1, 30),
            lambda: self.store.claim_batch("worker", 0, 30),
            lambda: self.store.claim_batch("worker", 1, 0),
            lambda: self.store.claim_batch("worker", 1, float("nan")),
            lambda: self.store.stats(now="bad"),
            lambda: self.store.purge_delivered(),
            lambda: self.store.reschedule("msg-1"),
        ]
        for call in cases:
            with self.subTest(call=call):
                with self.assertRaises(OutboxValidationError):
                    call()


if __name__ == "__main__":
    unittest.main()

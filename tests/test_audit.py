"""Standard-library tests for the FlowForge audit log."""

from __future__ import annotations

import copy
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone

from flowforge.audit import (
    GENESIS_HASH,
    AuditChainError,
    AuditEvent,
    AuditOutcome,
    AuditSerializationError,
    AuditValidationError,
    InMemoryAuditLog,
    compute_event_hash,
)

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


class AuditLogTests(unittest.TestCase):
    def test_append_assigns_sequences_hashes_and_links_chain(self) -> None:
        log = InMemoryAuditLog()
        self.assertEqual(len(log), 0)
        self.assertEqual(log.latest_hash(), GENESIS_HASH)

        first = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            AuditOutcome.SUCCESS,
            request_id="req-1",
            metadata={"duration_ms": 12, "tags": ["sync", "v1"]},
            occurred_at=T0,
        )
        second = log.append(
            "bob",
            "secret.read",
            "secret",
            "s-1",
            "denied",
            occurred_at=T0 + timedelta(seconds=1),
        )

        self.assertEqual([first.sequence, second.sequence], [1, 2])
        self.assertEqual(first.previous_hash, GENESIS_HASH)
        self.assertEqual(second.previous_hash, first.event_hash)
        self.assertEqual(log.latest_hash(), second.event_hash)
        self.assertTrue(first.event_id)
        self.assertNotEqual(first.event_id, second.event_id)
        self.assertEqual(first.outcome, AuditOutcome.SUCCESS)
        self.assertEqual(
            first.event_hash,
            compute_event_hash(
                sequence=1,
                event_id=first.event_id,
                occurred_at=T0,
                actor_id="alice",
                action="workflow.run",
                resource_type="workflow",
                resource_id="wf-1",
                outcome=AuditOutcome.SUCCESS,
                request_id="req-1",
                metadata={"duration_ms": 12, "tags": ["sync", "v1"]},
                previous_hash=GENESIS_HASH,
            ),
        )
        log.verify_chain()
        self.assertEqual(log.count(), 2)

    def test_detects_content_tampering_at_exact_sequence(self) -> None:
        log = InMemoryAuditLog()
        for index in range(3):
            log.append(
                "alice",
                "workflow.update",
                "workflow",
                f"wf-{index}",
                "success",
                occurred_at=T0 + timedelta(seconds=index),
            )
        events = log.list()
        tampered = list(events)
        tampered[1] = replace(tampered[1], action="workflow.delete")

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain(tampered)
        error = caught.exception
        self.assertEqual(error.code, "AUDIT_CHAIN_BROKEN")
        self.assertEqual(error.reason, "event_hash_mismatch")
        self.assertEqual(error.sequence, 2)
        self.assertEqual(error.index, 1)
        self.assertEqual(error.event_id, events[1].event_id)

    def test_detects_hash_field_tampering(self) -> None:
        log = InMemoryAuditLog()
        first = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            "success",
            occurred_at=T0,
        )
        tampered = replace(first, event_hash="f" * 64)

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain([tampered])
        self.assertEqual(caught.exception.reason, "event_hash_mismatch")
        self.assertEqual(caught.exception.sequence, 1)

    def test_detects_broken_previous_hash_link(self) -> None:
        log = InMemoryAuditLog()
        first = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            "success",
            occurred_at=T0,
        )
        second = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-2",
            "success",
            occurred_at=T0 + timedelta(seconds=1),
        )
        broken_previous = "1" * 64
        broken_hash = compute_event_hash(
            sequence=second.sequence,
            event_id=second.event_id,
            occurred_at=second.occurred_at,
            actor_id=second.actor_id,
            action=second.action,
            resource_type=second.resource_type,
            resource_id=second.resource_id,
            outcome=second.outcome,
            request_id=second.request_id,
            metadata=second.metadata,
            previous_hash=broken_previous,
        )
        second_with_broken_link = replace(
            second,
            previous_hash=broken_previous,
            event_hash=broken_hash,
        )

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain([first, second_with_broken_link])
        error = caught.exception
        self.assertEqual(error.reason, "previous_hash_mismatch")
        self.assertEqual(error.sequence, 2)
        self.assertEqual(error.expected, first.event_hash)
        self.assertEqual(error.actual, broken_previous)

    def test_detects_deleted_middle_event(self) -> None:
        log = InMemoryAuditLog()
        for index in range(3):
            log.append(
                "alice",
                "workflow.run",
                "workflow",
                f"wf-{index}",
                "success",
                occurred_at=T0 + timedelta(seconds=index),
            )
        events = log.list()
        shortened = [events[0], events[2]]

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain(shortened)
        error = caught.exception
        self.assertEqual(error.reason, "sequence_mismatch")
        self.assertEqual(error.sequence, 3)
        self.assertEqual(error.expected_sequence, 2)
        self.assertEqual(error.index, 1)

    def test_detects_reordered_events(self) -> None:
        log = InMemoryAuditLog()
        for index in range(3):
            log.append(
                "alice",
                "workflow.run",
                "workflow",
                f"wf-{index}",
                "success",
                occurred_at=T0 + timedelta(seconds=index),
            )
        events = log.list()

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain([events[1], events[0], events[2]])
        error = caught.exception
        self.assertEqual(error.reason, "sequence_mismatch")
        self.assertEqual(error.sequence, 2)
        self.assertEqual(error.expected_sequence, 1)
        self.assertEqual(error.index, 0)

    def test_empty_chain_verifies(self) -> None:
        log = InMemoryAuditLog()
        self.assertIsNone(log.verify_chain())
        self.assertIsNone(log.verify_chain([]))

    def test_redacts_sensitive_metadata_recursively_without_mutation(self) -> None:
        metadata = {
            "user": "alice",
            "password": "hunter2",
            "Authorization": "Bearer top-secret",
            "nested": {
                "access_token": "tok-123",
                "client_secret": "shh",
                "api_key_name": "primary",
                "safe": {"value": 7},
            },
            "headers": [
                {"X-Api_Key": "key-1", "accept": "application/json"},
                ["ordinary", {"refreshToken": "refresh-1"}],
            ],
            "secret_bool": True,
            "empty_token": None,
        }
        original = copy.deepcopy(metadata)
        log = InMemoryAuditLog()

        event = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            "success",
            metadata=metadata,
            occurred_at=T0,
        )

        self.assertEqual(metadata, original)
        self.assertEqual(event.metadata["password"], "***")
        self.assertEqual(event.metadata["Authorization"], "***")
        self.assertEqual(event.metadata["nested"]["access_token"], "***")
        self.assertEqual(event.metadata["nested"]["client_secret"], "***")
        self.assertEqual(event.metadata["nested"]["api_key_name"], "***")
        self.assertEqual(event.metadata["nested"]["safe"]["value"], 7)
        self.assertEqual(
            event.metadata["headers"][0],
            {"X-Api_Key": "***", "accept": "application/json"},
        )
        self.assertEqual(event.metadata["headers"][1][0], "ordinary")
        self.assertEqual(event.metadata["headers"][1][1]["refreshToken"], "***")
        self.assertEqual(event.metadata["secret_bool"], "***")
        self.assertEqual(event.metadata["empty_token"], "***")
        self.assertNotIn("hunter2", event.event_hash)

        # The redacted metadata is what was hashed.
        expected_hash = compute_event_hash(
            sequence=event.sequence,
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            actor_id=event.actor_id,
            action=event.action,
            resource_type=event.resource_type,
            resource_id=event.resource_id,
            outcome=event.outcome,
            request_id=event.request_id,
            metadata=event.metadata,
            previous_hash=event.previous_hash,
        )
        self.assertEqual(event.event_hash, expected_hash)
        log.verify_chain()

    def test_returned_events_and_metadata_are_immutable(self) -> None:
        log = InMemoryAuditLog()
        metadata = {"nested": {"items": [1, 2]}, "actor_note": "ok"}
        event = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            "success",
            metadata=metadata,
            occurred_at=T0,
        )
        metadata["nested"]["items"].append(3)

        with self.assertRaises(FrozenInstanceError):
            event.action = "changed"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            event.metadata["actor_note"] = "changed"  # type: ignore[index]
        self.assertIsInstance(event.metadata["nested"]["items"], tuple)
        with self.assertRaises(TypeError):
            event.metadata["nested"]["items"][0] = 3  # type: ignore[index]
        self.assertEqual(event.metadata["nested"]["items"], (1, 2))

        listed = log.list()
        self.assertIsNot(metadata, listed[0].metadata)
        self.assertEqual(listed[0].metadata["nested"]["items"], (1, 2))

    def test_filters_count_and_pagination(self) -> None:
        log = InMemoryAuditLog()
        fixtures = [
            ("alice", "run", "workflow", "wf-1", "success", T0),
            ("bob", "run", "workflow", "wf-2", "failure", T0 + timedelta(minutes=1)),
            ("alice", "delete", "workflow", "wf-1", "success", T0 + timedelta(minutes=2)),
            ("alice", "run", "workflow", "wf-1", "denied", T0 + timedelta(minutes=3)),
            ("alice", "run", "schedule", "sched-1", "success", T0 + timedelta(minutes=4)),
        ]
        for index, (actor, action, resource_type, resource_id, outcome, at) in enumerate(
            fixtures
        ):
            log.append(
                actor,
                action,
                resource_type,
                resource_id,
                outcome,
                metadata={"index": index},
                occurred_at=at,
            )

        self.assertEqual(log.count(), 5)
        self.assertEqual(
            [event.sequence for event in log.list(actor_id="alice")],
            [1, 3, 4, 5],
        )
        self.assertEqual([event.sequence for event in log.list(action="run")], [1, 2, 4, 5])
        self.assertEqual(
            [event.sequence for event in log.list(resource_type="schedule")],
            [5],
        )
        self.assertEqual(
            [event.sequence for event in log.list(resource_id="wf-1")],
            [1, 3, 4],
        )
        self.assertEqual(
            [event.sequence for event in log.list(outcome="denied")],
            [4],
        )
        self.assertEqual(
            [
                event.sequence
                for event in log.list(
                    occurred_after=T0 + timedelta(minutes=1),
                    occurred_before=T0 + timedelta(minutes=3),
                )
            ],
            [2, 3, 4],
        )
        self.assertEqual(
            [
                event.sequence
                for event in log.list(
                    actor_id="alice",
                    action="run",
                    resource_type="workflow",
                    resource_id="wf-1",
                    outcome="success",
                )
            ],
            [1],
        )
        self.assertEqual(
            [event.sequence for event in log.query(limit=2, offset=1)],
            [2, 3],
        )
        self.assertEqual(log.count(actor_id="alice", action="run"), 3)
        self.assertEqual(
            log.count(
                occurred_after=T0 + timedelta(minutes=1),
                occurred_before=T0 + timedelta(minutes=4),
            ),
            4,
        )

        page = log.list(limit=2, offset=0)
        self.assertEqual([event.sequence for event in page], [1, 2])
        self.assertEqual([event.sequence for event in log.list(limit=2, offset=2)], [3, 4])
        self.assertEqual([event.sequence for event in log.list(limit=2, offset=4)], [5])
        self.assertEqual(log.list(limit=10, offset=99), [])
        self.assertEqual(log.list(actor_id="nobody"), [])

    def test_concurrent_appends_keep_chain_valid(self) -> None:
        log = InMemoryAuditLog()
        total = 64

        def append_one(index: int) -> AuditEvent:
            return log.append(
                f"actor-{index % 4}",
                "workflow.run",
                "workflow",
                f"wf-{index}",
                "success" if index % 2 == 0 else "failure",
                metadata={"index": index, "token": f"secret-{index}"},
                occurred_at=T0 + timedelta(microseconds=index),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            appended = list(pool.map(append_one, range(total)))

        self.assertEqual(len(log), total)
        self.assertEqual(len(log), log.count())
        self.assertEqual(
            sorted(event.sequence for event in appended),
            list(range(1, total + 1)),
        )
        events = log.list(limit=total)
        self.assertEqual([event.sequence for event in events], list(range(1, total + 1)))
        self.assertEqual(len({event.event_id for event in events}), total)
        self.assertEqual(events[0].previous_hash, GENESIS_HASH)
        for previous, current in zip(events, events[1:]):
            self.assertEqual(current.previous_hash, previous.event_hash)
        self.assertEqual(log.latest_hash(), events[-1].event_hash)
        log.verify_chain()

    def test_to_dict_from_dict_round_trip(self) -> None:
        log = InMemoryAuditLog()
        event = log.append(
            "alice",
            "workflow.run",
            "workflow",
            "wf-1",
            "success",
            request_id="req-1",
            metadata={"api_token": "secret", "count": 3, "nested": {"ok": True}},
            occurred_at=T0,
        )
        payload = event.to_dict()
        restored = AuditEvent.from_dict(payload)

        self.assertEqual(restored, event)
        self.assertEqual(restored.to_dict(), payload)
        self.assertEqual(restored.metadata["api_token"], "***")
        self.assertEqual(restored.calculate_hash(), restored.event_hash)
        log.verify_chain([restored])

        payload["action"] = "tampered"
        with self.assertRaises(AuditChainError):
            log.verify_chain([AuditEvent.from_dict(payload)])

        invalid = event.to_dict()
        invalid["extra"] = "field"
        with self.assertRaises(AuditSerializationError):
            AuditEvent.from_dict(invalid)

    def test_validates_append_query_and_pagination_arguments(self) -> None:
        log = InMemoryAuditLog()
        with self.assertRaises(AuditValidationError):
            log.append("", "run", "workflow", "wf-1", "success")
        with self.assertRaises(AuditValidationError):
            log.append("alice", "run", "workflow", "wf-1", "unknown")
        with self.assertRaises(AuditValidationError):
            log.append(
                "alice",
                "run",
                "workflow",
                "wf-1",
                "success",
                request_id=123,  # type: ignore[arg-type]
            )
        with self.assertRaises(AuditValidationError):
            log.append(
                "alice",
                "run",
                "workflow",
                "wf-1",
                "success",
                metadata=["not", "a", "mapping"],  # type: ignore[arg-type]
            )
        with self.assertRaises(AuditValidationError):
            log.append(
                "alice",
                "run",
                "workflow",
                "wf-1",
                "success",
                occurred_at="2026-12-28",  # type: ignore[arg-type]
            )
        for limit in (0, -1, True, 1.5):
            with self.subTest(limit=limit):
                with self.assertRaises(AuditValidationError):
                    log.list(limit=limit)  # type: ignore[arg-type]
        for offset in (-1, False, 1.5):
            with self.subTest(offset=offset):
                with self.assertRaises(AuditValidationError):
                    log.list(offset=offset)  # type: ignore[arg-type]
        with self.assertRaises(AuditValidationError):
            log.query(outcome="invalid")
        with self.assertRaises(AuditValidationError):
            log.count(outcome="invalid")
        with self.assertRaises(AuditValidationError):
            log.list(occurred_after="2026-12-28")  # type: ignore[arg-type]
        with self.assertRaises(AuditValidationError):
            log.get(0)
        self.assertIsNone(log.get(1))

        with self.assertRaises(AuditChainError) as caught:
            log.verify_chain(["not-an-event"])  # type: ignore[list-item]
        self.assertEqual(caught.exception.reason, "invalid_event")


if __name__ == "__main__":
    unittest.main()

"""Standard-library tests for distributed execution task envelopes."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    MAX_ATTEMPTS_LIMIT,
    MAX_HEADERS,
    MAX_HEADER_NAME_LENGTH,
    MAX_HEADER_VALUE_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    MAX_PAYLOAD_BYTES,
    EnvelopeValidationError,
    Priority,
    TaskEnvelope,
    make_idempotency_key,
    new_envelope,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class PriorityTests(unittest.TestCase):
    def test_priority_values_are_ordered_low_to_critical(self) -> None:
        self.assertLess(Priority.LOW, Priority.NORMAL)
        self.assertLess(Priority.NORMAL, Priority.HIGH)
        self.assertLess(Priority.HIGH, Priority.CRITICAL)
        self.assertIsInstance(Priority.NORMAL, int)

    def test_envelope_accepts_priority_enum_and_integer(self) -> None:
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf-1",
            run_id="run-1",
            node_id="node-1",
            priority=Priority.HIGH,
            created_at=NOW,
        )
        self.assertEqual(envelope.priority, int(Priority.HIGH))

    def test_priority_rejects_bool_string_and_float(self) -> None:
        for invalid in (True, "high", 1.5, None):
            with self.subTest(priority=invalid):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        priority=invalid,  # type: ignore[arg-type]
                        created_at=NOW,
                    )


class TaskEnvelopeValidationTests(unittest.TestCase):
    def test_valid_envelope_populates_all_fields_and_is_frozen(self) -> None:
        deadline = NOW + timedelta(minutes=5)
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf-1",
            run_id="run-1",
            node_id="node-1",
            tenant_id="tenant-1",
            payload={"a": 1, "nested": {"items": [True, None, "x"]}},
            headers={"Content-Type": "application/json"},
            priority=Priority.HIGH,
            attempt=2,
            max_attempts=4,
            created_at=NOW,
            deadline=deadline,
            fencing_token=7,
            trace_id="trace-1",
            span_id="span-1",
        )
        self.assertEqual(envelope.task_id, "task-1")
        self.assertEqual(envelope.tenant_id, "tenant-1")
        self.assertEqual(envelope.attempt, 2)
        self.assertEqual(envelope.max_attempts, 4)
        self.assertEqual(envelope.fencing_token, 7)
        self.assertEqual(envelope.deadline, deadline)
        self.assertEqual(envelope.priority, int(Priority.HIGH))
        self.assertIsNotNone(envelope.checksum)
        with self.assertRaises(FrozenInstanceError):
            envelope.attempt = 3  # type: ignore[misc]

    def test_ids_reject_empty_whitespace_wrong_type_and_newlines(self) -> None:
        for field in ("task_id", "workflow_id", "run_id", "node_id"):
            for value in ("", "   ", None, 123, "bad\nid", "bad\rid"):
                with self.subTest(field=field, value=value):
                    kwargs: dict[str, Any] = {
                        "task_id": "task-1",
                        "workflow_id": "wf-1",
                        "run_id": "run-1",
                        "node_id": "node-1",
                        "created_at": NOW,
                    }
                    kwargs[field] = value
                    with self.assertRaises(EnvelopeValidationError):
                        TaskEnvelope(**kwargs)

    def test_ids_reject_values_over_max_length(self) -> None:
        for field in ("task_id", "workflow_id", "run_id", "node_id"):
            with self.subTest(field=field):
                kwargs: dict[str, Any] = {
                    "task_id": "task-1",
                    "workflow_id": "wf-1",
                    "run_id": "run-1",
                    "node_id": "node-1",
                    "created_at": NOW,
                }
                kwargs[field] = "x" * (MAX_IDENTIFIER_LENGTH + 1)
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(**kwargs)

    def test_optional_tenant_trace_and_span_validation(self) -> None:
        for field in ("tenant_id", "trace_id", "span_id"):
            for value in ("", "  ", "a\nb", "x" * 300, 42):
                with self.subTest(field=field, value=value):
                    kwargs: dict[str, Any] = {
                        "task_id": "t",
                        "workflow_id": "w",
                        "run_id": "r",
                        "node_id": "n",
                        "created_at": NOW,
                    }
                    kwargs[field] = value
                    with self.assertRaises(EnvelopeValidationError):
                        TaskEnvelope(**kwargs)

    def test_payload_must_be_mapping_and_json_compatible(self) -> None:
        for invalid in (None, [], "text", 1, True):
            with self.subTest(payload=invalid):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        payload=invalid,  # type: ignore[arg-type]
                        created_at=NOW,
                    )

    def test_payload_rejects_non_string_keys_and_non_json_values(self) -> None:
        invalid_payloads: list[dict[Any, Any]] = [
            {1: "value"},
            {"bad": object()},
            {"bad": float("nan")},
            {"bad": float("inf")},
            {"bad": float("-inf")},
            {"bad": {"deep": {1, 2}}},
            {"bad": (1, object())},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        payload=payload,
                        created_at=NOW,
                    )

    def test_payload_is_deep_copied_and_tuples_become_lists(self) -> None:
        source: dict[str, Any] = {"list": [1, 2], "nested": {"a": 1}, "tuple": (1, 2)}
        envelope = TaskEnvelope(
            task_id="t",
            workflow_id="w",
            run_id="r",
            node_id="n",
            payload=source,
            created_at=NOW,
        )
        source["list"].append(3)
        source["nested"]["a"] = 2
        self.assertEqual(envelope.payload["list"], [1, 2])
        self.assertEqual(envelope.payload["nested"], {"a": 1})
        self.assertEqual(envelope.payload["tuple"], [1, 2])

    def test_payload_size_limit_is_enforced(self) -> None:
        exact = "x" * (MAX_PAYLOAD_BYTES - len('{"data":""}'))
        accepted = TaskEnvelope(
            task_id="t",
            workflow_id="w",
            run_id="r",
            node_id="n",
            payload={"data": exact},
            created_at=NOW,
        )
        self.assertEqual(len(accepted.payload["data"]), len(exact))
        with self.assertRaises(EnvelopeValidationError) as context:
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                payload={"data": exact + "x"},
                created_at=NOW,
            )
        self.assertEqual(context.exception.reason, "payload_too_large")

    def test_headers_accept_valid_names_and_values(self) -> None:
        envelope = TaskEnvelope(
            task_id="t",
            workflow_id="w",
            run_id="r",
            node_id="n",
            headers={
                "X-Trace-ID": "abc",
                "Content-Type": "application/json",
                "X_Empty": "",
                "X-Symbols!#$%&'*+.^_`|~": "value",
            },
            created_at=NOW,
        )
        self.assertEqual(envelope.headers["X-Trace-ID"], "abc")
        self.assertEqual(envelope.headers["X_Empty"], "")

    def test_headers_reject_invalid_names(self) -> None:
        invalid_names = ["", " ", "Bad Header", "X:Name", "X\nName", "X\rName", 123]
        for name in invalid_names:
            with self.subTest(name=name):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        headers={name: "value"},  # type: ignore[dict-item]
                        created_at=NOW,
                    )

    def test_headers_reject_oversized_name_and_value(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                headers={"X" * (MAX_HEADER_NAME_LENGTH + 1): "v"},
                created_at=NOW,
            )
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                headers={"X-Test": "v" * (MAX_HEADER_VALUE_LENGTH + 1)},
                created_at=NOW,
            )

    def test_headers_reject_crlf_nul_and_non_string_values(self) -> None:
        for value in ("bad\r\nvalue", "bad\nvalue", "bad\rvalue", "bad\x00value", 1):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        headers={"X-Test": value},  # type: ignore[dict-item]
                        created_at=NOW,
                    )

    def test_headers_reject_case_insensitive_duplicates_and_too_many(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                headers={"X-Test": "1", "x-test": "2"},
                created_at=NOW,
            )
        too_many = {f"X-{index}": "v" for index in range(MAX_HEADERS + 1)}
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                headers=too_many,
                created_at=NOW,
            )

    def test_headers_must_be_mapping_and_are_copied(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                headers=[("X", "v")],  # type: ignore[arg-type]
                created_at=NOW,
            )
        source = {"X-Test": "v"}
        envelope = TaskEnvelope(
            task_id="t",
            workflow_id="w",
            run_id="r",
            node_id="n",
            headers=source,
            created_at=NOW,
        )
        source["X-Test"] = "changed"
        self.assertEqual(envelope.headers, {"X-Test": "v"})

    def test_deadline_must_be_after_created_at(self) -> None:
        for deadline in (NOW, NOW - timedelta(seconds=1)):
            with self.subTest(deadline=deadline):
                with self.assertRaises(EnvelopeValidationError) as context:
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        created_at=NOW,
                        deadline=deadline,
                    )
                self.assertEqual(context.exception.reason, "deadline_not_after_created_at")

    def test_timestamps_must_be_timezone_aware(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                created_at=naive,
            )
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="t",
                workflow_id="w",
                run_id="r",
                node_id="n",
                created_at=NOW,
                deadline=naive,
            )

    def test_timestamps_are_normalized_to_utc(self) -> None:
        plus_two = timezone(timedelta(hours=2))
        local = datetime(2026, 1, 1, 14, 0, tzinfo=plus_two)
        envelope = TaskEnvelope(
            task_id="t",
            workflow_id="w",
            run_id="r",
            node_id="n",
            created_at=local,
            deadline=local + timedelta(seconds=30),
        )
        self.assertEqual(envelope.created_at, NOW)
        self.assertEqual(envelope.created_at.tzinfo, timezone.utc)
        self.assertEqual(envelope.deadline, NOW + timedelta(seconds=30))

    def test_attempt_and_max_attempts_bounds(self) -> None:
        invalid_combinations = [
            (0, 1),
            (-1, 1),
            (True, 2),
            (1, 0),
            (1, -1),
            (1, True),
            (2, 1),
            (1, MAX_ATTEMPTS_LIMIT + 1),
            (MAX_ATTEMPTS_LIMIT + 1, MAX_ATTEMPTS_LIMIT + 1),
        ]
        for attempt, max_attempts in invalid_combinations:
            with self.subTest(attempt=attempt, max_attempts=max_attempts):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        attempt=attempt,
                        max_attempts=max_attempts,
                        created_at=NOW,
                    )

    def test_fencing_token_and_schema_version_validation(self) -> None:
        for value in (-1, True, "1"):
            with self.subTest(fencing_token=value):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        fencing_token=value,  # type: ignore[arg-type]
                        created_at=NOW,
                    )
        for version in (0, -1, True, "1"):
            with self.subTest(schema_version=version):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        schema_version=version,  # type: ignore[arg-type]
                        created_at=NOW,
                    )

    def test_invalid_supplied_checksum_is_rejected(self) -> None:
        for checksum in ("not-a-digest", "A" * 64, "0" * 63):
            with self.subTest(checksum=checksum):
                with self.assertRaises(EnvelopeValidationError):
                    TaskEnvelope(
                        task_id="t",
                        workflow_id="w",
                        run_id="r",
                        node_id="n",
                        created_at=NOW,
                        checksum=checksum,
                    )


class EnvelopeHelperTests(unittest.TestCase):
    def test_idempotency_key_is_deterministic_and_attempt_independent(self) -> None:
        first = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            attempt=1,
            max_attempts=3,
            created_at=NOW,
        )
        retry = first.with_attempt(2, created_at=NOW + timedelta(seconds=1))
        self.assertEqual(first.idempotency_key, retry.idempotency_key)
        self.assertEqual(
            first.idempotency_key,
            make_idempotency_key("wf", "run", "node"),
        )
        self.assertNotEqual(first.idempotency_key, retry.task_id)
        self.assertEqual(first.idempotency_key, first.idempotency_key.lower())

    def test_idempotency_key_avoids_concatenation_collisions(self) -> None:
        left = make_idempotency_key("a:b", "c", "d")
        right = make_idempotency_key("a", "b:c", "d")
        self.assertNotEqual(left, right)

    def test_idempotency_key_changes_with_each_identity_component(self) -> None:
        base = make_idempotency_key("wf", "run", "node")
        self.assertNotEqual(base, make_idempotency_key("wf2", "run", "node"))
        self.assertNotEqual(base, make_idempotency_key("wf", "run2", "node"))
        self.assertNotEqual(base, make_idempotency_key("wf", "run", "node2"))

    def test_idempotency_key_validation(self) -> None:
        for args in (("", "r", "n"), ("w", " ", "n"), ("w", "r", 3)):
            with self.subTest(args=args):
                with self.assertRaises(EnvelopeValidationError):
                    make_idempotency_key(*args)  # type: ignore[arg-type]

    def test_custom_idempotency_key_is_preserved(self) -> None:
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            idempotency_key="custom-key",
            created_at=NOW,
        )
        self.assertEqual(envelope.idempotency_key, "custom-key")

    def test_with_attempt_updates_attempt_task_id_and_checksum(self) -> None:
        first = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        second = first.with_attempt(2)
        self.assertEqual(second.attempt, 2)
        self.assertEqual(second.task_id, "task-1-attempt-2")
        self.assertEqual(second.idempotency_key, first.idempotency_key)
        self.assertNotEqual(second.checksum, first.checksum)
        self.assertEqual(first.attempt, 1)

    def test_with_attempt_allows_explicit_task_id_and_timestamp(self) -> None:
        first = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        later = NOW + timedelta(seconds=5)
        second = first.with_attempt(2, task_id="task-custom", created_at=later)
        self.assertEqual(second.task_id, "task-custom")
        self.assertEqual(second.created_at, later)

    def test_with_attempt_same_attempt_keeps_task_id(self) -> None:
        first = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        same = first.with_attempt(1)
        self.assertEqual(same, first)

    def test_with_attempt_rejects_regression_and_excess(self) -> None:
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            attempt=2,
            max_attempts=3,
            created_at=NOW,
        )
        for attempt in (1, 4, 0, True):
            with self.subTest(attempt=attempt):
                with self.assertRaises(EnvelopeValidationError):
                    envelope.with_attempt(attempt)

    def test_next_attempt_uses_exponential_backoff_and_stops_at_limit(self) -> None:
        first = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            max_attempts=4,
            created_at=NOW,
        )
        second = first.next_attempt(base_delay=2, multiplier=3, max_delay=10)
        third = second.next_attempt(base_delay=2, multiplier=3, max_delay=10)  # type: ignore[union-attr]
        fourth = third.next_attempt(base_delay=2, multiplier=3, max_delay=10)  # type: ignore[union-attr]
        self.assertIsNotNone(second)
        self.assertIsNotNone(third)
        self.assertIsNotNone(fourth)
        assert second is not None and third is not None and fourth is not None
        self.assertEqual((second.attempt, third.attempt, fourth.attempt), (2, 3, 4))
        self.assertEqual(second.created_at, NOW + timedelta(seconds=2))
        self.assertEqual(third.created_at, NOW + timedelta(seconds=8))
        self.assertEqual(fourth.created_at, NOW + timedelta(seconds=18))
        self.assertIsNone(fourth.next_attempt())

    def test_next_attempt_rejects_invalid_backoff(self) -> None:
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        invalid = [
            {"base_delay": -1},
            {"base_delay": float("inf")},
            {"base_delay": True},
            {"multiplier": 0.5},
            {"max_delay": -1},
            {"max_delay": float("nan")},
        ]
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EnvelopeValidationError):
                    envelope.next_attempt(**kwargs)  # type: ignore[arg-type]

    def test_expiry_helpers_cover_deadline_and_no_deadline(self) -> None:
        without_deadline = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        self.assertFalse(without_deadline.is_expired(NOW))
        self.assertIsNone(without_deadline.remaining_seconds(NOW))
        with_deadline = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
            deadline=NOW + timedelta(seconds=10),
        )
        self.assertFalse(with_deadline.is_expired(NOW))
        self.assertAlmostEqual(with_deadline.remaining_seconds(NOW) or 0.0, 10.0)
        self.assertFalse(with_deadline.is_expired(NOW + timedelta(seconds=9.999)))
        self.assertTrue(with_deadline.is_expired(NOW + timedelta(seconds=10)))
        self.assertEqual(with_deadline.remaining_seconds(NOW + timedelta(seconds=20)), 0.0)

    def test_expiry_helpers_reject_naive_now(self) -> None:
        envelope = new_envelope(
            task_id="task-1",
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
            deadline=NOW + timedelta(seconds=5),
        )
        naive = datetime(2026, 1, 1, 12, 0)
        with self.assertRaises(EnvelopeValidationError):
            envelope.is_expired(naive)
        with self.assertRaises(EnvelopeValidationError):
            envelope.remaining_seconds(naive)

    def test_ordering_key_prefers_priority_then_earliest_deadline(self) -> None:
        base = dict(
            workflow_id="wf",
            run_id="run",
            node_id="node",
            created_at=NOW,
        )
        low = TaskEnvelope(task_id="a", priority=Priority.LOW, **base)
        normal = TaskEnvelope(task_id="b", priority=Priority.NORMAL, **base)
        high_late = TaskEnvelope(
            task_id="c",
            priority=Priority.HIGH,
            deadline=NOW + timedelta(seconds=20),
            **base,
        )
        high_early = TaskEnvelope(
            task_id="d",
            priority=Priority.HIGH,
            deadline=NOW + timedelta(seconds=5),
            **base,
        )
        self.assertLess(high_early.ordering_key(), high_late.ordering_key())
        self.assertLess(high_late.ordering_key(), normal.ordering_key())
        self.assertLess(normal.ordering_key(), low.ordering_key())

    def test_ordering_key_breaks_created_at_and_task_id_ties(self) -> None:
        base = dict(workflow_id="wf", run_id="run", node_id="node")
        first = TaskEnvelope(task_id="a", created_at=NOW, **base)
        second = TaskEnvelope(task_id="b", created_at=NOW, **base)
        earlier = TaskEnvelope(
            task_id="z",
            created_at=NOW - timedelta(seconds=1),
            **base,
        )
        self.assertLess(earlier.ordering_key(), first.ordering_key())
        self.assertLess(first.ordering_key(), second.ordering_key())


if __name__ == "__main__":
    unittest.main()

"""Tests for notification models, notifiers, deduplication, and retry backoff."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.alerts import (
    Alert,
    AlertNotificationError,
    AlertStatus,
    AlertValidationError,
    DispatchResult,
    InMemoryNotifier,
    Notification,
    NotificationDeduplicator,
    NotificationDeduper,
    NotificationDispatcher,
    Notifier,
    RetryPolicy,
    backoff_delay,
    compute_backoff,
    notification_dedupe_key,
    retry_backoff,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, current: datetime = T0) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def make_alert(**overrides: object) -> Alert:
    values: dict[str, object] = {
        "labels": {"alertname": "HighCPU", "service": "api"},
        "starts_at": T0,
    }
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


def make_notification(**overrides: object) -> Notification:
    values: dict[str, object] = {"receiver": "team-a", "alerts": (make_alert(),)}
    values.update(overrides)
    return Notification(**values)  # type: ignore[arg-type]


class FlakyNotifier:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("boom")
        self.sent.append(notification)


class NotificationModelTests(unittest.TestCase):
    def test_notification_normalizes_single_alert_and_mapping(self) -> None:
        single = Notification(receiver="team", alerts=make_alert())
        self.assertEqual(len(single.alerts), 1)
        self.assertIsInstance(single.metadata, type(single.metadata))
        with self.assertRaises(TypeError):
            single.metadata["x"] = "y"  # type: ignore[index]

    def test_notification_dedupe_key_is_deterministic(self) -> None:
        first = make_notification(alerts=[make_alert()])
        second = make_notification(alerts=[make_alert()])
        self.assertEqual(first.dedupe_key, second.dedupe_key)
        self.assertEqual(notification_dedupe_key(first), first.dedupe_key)

    def test_notification_dedupe_key_changes_by_receiver_status_and_annotations(self) -> None:
        base = make_notification()
        other_receiver = make_notification(receiver="team-b")
        resolved = make_notification(
            alerts=(make_alert(status=AlertStatus.RESOLVED, ends_at=T0 + timedelta(minutes=1)),)
        )
        annotated = make_notification(alerts=(make_alert(annotations={"summary": "hot"}),))
        self.assertNotEqual(base.dedupe_key, other_receiver.dedupe_key)
        self.assertNotEqual(base.dedupe_key, resolved.dedupe_key)
        self.assertNotEqual(base.dedupe_key, annotated.dedupe_key)

    def test_notification_dedupe_key_helper_accepts_receiver_and_alerts(self) -> None:
        key = notification_dedupe_key("team-a", [make_alert()])
        self.assertEqual(key, make_notification().dedupe_key)
        with self.assertRaises(AlertNotificationError):
            notification_dedupe_key("team-a")

    def test_notification_rejects_invalid_fields(self) -> None:
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="", alerts=make_alert())
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="team", alerts=[])
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="team", alerts=["bad"])  # type: ignore[list-item]
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="team", alerts=make_alert(), group_key="bad")
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="team", alerts=make_alert(), reason="")
        with self.assertRaises(AlertNotificationError):
            Notification(receiver="team", alerts=make_alert(), metadata={"k": 1})  # type: ignore[dict-item]

    def test_notification_created_at_and_group_key_normalization(self) -> None:
        notification = Notification(
            receiver="team",
            alerts=make_alert(),
            group_key=["api", "prod"],
            created_at=datetime(2026, 1, 1, 12, 0),
            metadata={"trace": "abc"},
        )
        self.assertEqual(notification.group_key, ("api", "prod"))
        self.assertEqual(notification.created_at.tzinfo, UTC)

    def test_notification_with_created_at_and_to_dict(self) -> None:
        notification = make_notification()
        updated = notification.with_created_at(T0)
        self.assertEqual(updated.created_at, T0)
        payload = updated.to_dict()
        self.assertEqual(payload["receiver"], "team-a")
        self.assertEqual(payload["dedupe_key"], updated.dedupe_key)
        self.assertEqual(payload["group_key"], None)

    def test_notification_fingerprints(self) -> None:
        alert = make_alert()
        self.assertEqual(make_notification(alerts=alert).fingerprints, (alert.fingerprint,))


class NotifierTests(unittest.TestCase):
    def test_notifier_protocol_runtime_check(self) -> None:
        self.assertIsInstance(InMemoryNotifier(), Notifier)
        self.assertNotIsInstance(object(), Notifier)

    def test_in_memory_notifier_records_and_properties(self) -> None:
        notifier = InMemoryNotifier()
        first = make_notification()
        second = make_notification(receiver="team-b")
        notifier.send(first)
        notifier.send(second)
        self.assertEqual(notifier.notifications, [first, second])
        self.assertEqual(notifier.sent, [first, second])
        self.assertEqual(notifier.records, (first, second))
        self.assertEqual(notifier.count, 2)
        self.assertEqual(notifier.last, second)
        self.assertEqual(notifier.by_receiver(), {"team-a": 1, "team-b": 1})
        self.assertEqual(list(notifier), [first, second])

    def test_in_memory_notifier_clear_and_len(self) -> None:
        notifier = InMemoryNotifier()
        notifier.send(make_notification())
        self.assertEqual(len(notifier), 1)
        self.assertEqual(notifier.clear(), 1)
        self.assertEqual(len(notifier), 0)
        self.assertIsNone(notifier.last)

    def test_in_memory_notifier_rejects_non_notification(self) -> None:
        with self.assertRaises(AlertNotificationError):
            InMemoryNotifier().send("bad")  # type: ignore[arg-type]


class RetryPolicyTests(unittest.TestCase):
    def test_default_retry_policy(self) -> None:
        policy = RetryPolicy()
        self.assertEqual(policy.max_attempts, 3)
        self.assertEqual(policy.delay_for(1), timedelta(seconds=1))
        self.assertEqual(policy.delay_for(2), timedelta(seconds=2))
        self.assertEqual(policy.delay_for(3), timedelta(seconds=4))

    def test_retry_policy_caps_delay(self) -> None:
        policy = RetryPolicy(max_attempts=5, base_delay=1, factor=3, max_delay=5)
        self.assertEqual(policy.delay_for(1), timedelta(seconds=1))
        self.assertEqual(policy.delay_for(2), timedelta(seconds=3))
        self.assertEqual(policy.delay_for(3), timedelta(seconds=5))
        self.assertEqual(policy.delay_for(10), timedelta(seconds=5))

    def test_retry_policy_should_retry_and_next_retry_at(self) -> None:
        policy = RetryPolicy(max_attempts=3, base_delay=2)
        self.assertTrue(policy.should_retry(1))
        self.assertTrue(policy.should_retry(2))
        self.assertFalse(policy.should_retry(3))
        self.assertEqual(policy.next_retry_at(1, T0), T0 + timedelta(seconds=2))
        self.assertIsNone(policy.next_retry_at(3, T0))

    def test_retry_policy_to_dict(self) -> None:
        payload = RetryPolicy(max_attempts=2, base_delay=2, factor=3, max_delay=10).to_dict()
        self.assertEqual(payload["max_attempts"], 2)
        self.assertEqual(payload["base_delay_seconds"], 2.0)
        self.assertEqual(payload["factor"], 3.0)

    def test_retry_policy_validation(self) -> None:
        with self.assertRaises(AlertNotificationError):
            RetryPolicy(max_attempts=0)
        with self.assertRaises(AlertNotificationError):
            RetryPolicy(max_attempts=True)  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            RetryPolicy(base_delay=0)
        with self.assertRaises(AlertNotificationError):
            RetryPolicy(base_delay=10, max_delay=5)
        with self.assertRaises(AlertNotificationError):
            RetryPolicy(factor=0.5)
        with self.assertRaises(AlertNotificationError):
            RetryPolicy(factor=float("inf"))
        with self.assertRaises(AlertNotificationError):
            RetryPolicy().delay_for(0)
        with self.assertRaises(AlertNotificationError):
            RetryPolicy().should_retry(0)

    def test_retry_backoff_and_aliases(self) -> None:
        self.assertEqual(retry_backoff(1), timedelta(seconds=1))
        self.assertEqual(retry_backoff(3), timedelta(seconds=4))
        self.assertEqual(retry_backoff(10, base_delay=2, factor=2, max_delay=10), timedelta(seconds=10))
        self.assertIs(compute_backoff, retry_backoff)
        self.assertIs(backoff_delay, retry_backoff)
        with self.assertRaises(AlertNotificationError):
            retry_backoff(0)


class DeduplicatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.deduper = NotificationDeduplicator(timedelta(minutes=5), clock=self.clock)
        self.notification = make_notification()

    def test_duplicate_within_window(self) -> None:
        self.assertFalse(self.deduper.is_duplicate(self.notification))
        self.deduper.mark_sent(self.notification)
        self.assertTrue(self.deduper.is_duplicate(self.notification))
        self.assertFalse(self.deduper.should_send(self.notification))
        self.assertEqual(len(self.deduper), 1)

    def test_not_duplicate_after_window_expires(self) -> None:
        self.deduper.mark_sent(self.notification, now=T0)
        self.assertTrue(self.deduper.is_duplicate(self.notification, now=T0 + timedelta(minutes=4)))
        self.assertFalse(self.deduper.is_duplicate(self.notification, now=T0 + timedelta(minutes=5)))
        self.assertEqual(len(self.deduper), 0)

    def test_accept_marks_first_and_rejects_second(self) -> None:
        self.assertTrue(self.deduper.accept(self.notification, now=T0))
        self.assertFalse(self.deduper.accept(self.notification, now=T0 + timedelta(seconds=1)))

    def test_record_alias_and_prune(self) -> None:
        self.deduper.record(self.notification, now=T0)
        self.assertEqual(self.deduper.prune(now=T0 + timedelta(minutes=4)), 0)
        self.assertEqual(self.deduper.prune(now=T0 + timedelta(minutes=5)), 1)

    def test_forget_and_clear(self) -> None:
        self.deduper.mark_sent(self.notification)
        self.assertTrue(self.deduper.forget(self.notification))
        self.assertFalse(self.deduper.forget(self.notification))
        self.deduper.mark_sent(self.notification)
        self.assertEqual(self.deduper.clear(), 1)

    def test_key_accepts_string_and_rejects_invalid(self) -> None:
        self.deduper.mark_sent("manual-key")
        self.assertTrue(self.deduper.is_duplicate("manual-key"))
        with self.assertRaises(AlertNotificationError):
            self.deduper.is_duplicate("")
        with self.assertRaises(AlertNotificationError):
            self.deduper.is_duplicate(123)  # type: ignore[arg-type]

    def test_max_entries_evicts_oldest(self) -> None:
        deduper = NotificationDeduplicator(60, clock=self.clock, max_entries=2)
        deduper.mark_sent("a", now=T0)
        deduper.mark_sent("b", now=T0 + timedelta(seconds=1))
        deduper.mark_sent("c", now=T0 + timedelta(seconds=2))
        self.assertEqual(len(deduper), 2)
        self.assertFalse(deduper.is_duplicate("a", now=T0 + timedelta(seconds=3)))

    def test_deduplicator_validation_and_alias(self) -> None:
        self.assertIs(NotificationDeduper, NotificationDeduplicator)
        with self.assertRaises(AlertValidationError):
            NotificationDeduplicator(-1)
        with self.assertRaises(AlertNotificationError):
            NotificationDeduplicator(max_entries=0)


class DispatcherTests(unittest.TestCase):
    def test_dispatch_delivers_once(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        result = dispatcher.dispatch(make_notification())
        self.assertTrue(result.delivered)
        self.assertFalse(result.deduplicated)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(notifier.count, 1)
        self.assertEqual(result.notification.created_at, T0)

    def test_dispatch_deduplicates_repeated_notification(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        first = dispatcher.dispatch(make_notification(), now=T0)
        second = dispatcher.dispatch(make_notification(), now=T0 + timedelta(minutes=1))
        self.assertTrue(first.delivered)
        self.assertTrue(second.deduplicated)
        self.assertFalse(second.delivered)
        self.assertEqual(second.attempts, 0)
        self.assertEqual(notifier.count, 1)

    def test_dispatch_allows_after_dedupe_window(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0, dedupe_window=60)
        dispatcher.dispatch(make_notification(), now=T0)
        result = dispatcher.dispatch(make_notification(), now=T0 + timedelta(seconds=60))
        self.assertTrue(result.delivered)
        self.assertEqual(notifier.count, 2)

    def test_dispatch_can_disable_dedupe(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, dedupe=False)
        dispatcher.dispatch(make_notification())
        dispatcher.dispatch(make_notification())
        self.assertEqual(notifier.count, 2)

    def test_dispatch_retries_then_succeeds(self) -> None:
        notifier = FlakyNotifier(failures=1)
        policy = RetryPolicy(max_attempts=3, base_delay=1, factor=2, max_delay=10)
        dispatcher = NotificationDispatcher(notifier, retry_policy=policy, clock=lambda: T0)
        result = dispatcher.dispatch(make_notification())
        self.assertTrue(result.delivered)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.retry_delays, (timedelta(seconds=1),))
        self.assertIsNone(result.error)
        self.assertEqual(len(notifier.sent), 1)

    def test_dispatch_reports_failure_and_next_retry(self) -> None:
        notifier = FlakyNotifier(failures=5)
        policy = RetryPolicy(max_attempts=3, base_delay=1, factor=2, max_delay=10)
        dispatcher = NotificationDispatcher(notifier, retry_policy=policy, clock=lambda: T0)
        result = dispatcher.dispatch(make_notification())
        self.assertFalse(result.delivered)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(result.retry_delays, (timedelta(seconds=1), timedelta(seconds=2)))
        self.assertEqual(result.next_retry_at, T0 + timedelta(seconds=4))
        self.assertEqual(result.error, "boom")
        self.assertFalse(result.success)

    def test_failed_dispatch_is_not_deduplicated(self) -> None:
        notifier = FlakyNotifier(failures=5)
        policy = RetryPolicy(max_attempts=1, base_delay=1)
        dispatcher = NotificationDispatcher(notifier, retry_policy=policy, clock=lambda: T0)
        dispatcher.dispatch(make_notification())
        second = dispatcher.dispatch(make_notification(), now=T0)
        self.assertFalse(second.deduplicated)
        self.assertEqual(second.attempts, 1)

    def test_callable_notifier_is_supported(self) -> None:
        received: list[Notification] = []
        dispatcher = NotificationDispatcher(received.append, clock=lambda: T0)
        result = dispatcher.dispatch(make_notification())
        self.assertTrue(result.delivered)
        self.assertEqual(len(received), 1)

    def test_notify_convenience_builds_notification(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        result = dispatcher.notify(
            "team-a",
            make_alert(),
            group_key=("api",),
            reason="firing",
            metadata={"trace": "t1"},
            now=T0,
        )
        self.assertTrue(result.delivered)
        notification = notifier.last
        self.assertIsNotNone(notification)
        self.assertEqual(notification.group_key, ("api",))  # type: ignore[union-attr]
        self.assertEqual(notification.metadata, {"trace": "t1"})  # type: ignore[union-attr]

    def test_dispatch_many_and_send_alias(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        results = dispatcher.dispatch_many([make_notification(), make_notification(receiver="team-b")])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(item.delivered for item in results))
        self.assertTrue(dispatcher.send(make_notification(receiver="team-c")).delivered)

    def test_dispatch_result_properties(self) -> None:
        result = DispatchResult(make_notification(), delivered=False, deduplicated=True)
        self.assertFalse(result.success)
        self.assertTrue(result.deduped)

    def test_dispatcher_validation(self) -> None:
        with self.assertRaises(AlertNotificationError):
            NotificationDispatcher("bad")  # type: ignore[arg-type]
        dispatcher = NotificationDispatcher(InMemoryNotifier())
        with self.assertRaises(AlertNotificationError):
            dispatcher.dispatch("bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertNotificationError):
            NotificationDispatcher(InMemoryNotifier(), retry_policy="bad")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

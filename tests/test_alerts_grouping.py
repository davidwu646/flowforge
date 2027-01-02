"""Tests for alert grouping and pure notification schedule computation."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.alerts import (
    Alert,
    AlertGroup,
    AlertGroupNotFoundError,
    AlertGroupingError,
    AlertSeverity,
    AlertStatus,
    Grouping,
    GroupingScheduler,
    compute_next_notification,
    compute_next_notification_at,
    group_alerts,
    group_key_for,
    next_notification_time,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, current: datetime = T0) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def make_alert(service: str = "api", env: str = "prod", name: str = "HighCPU", **overrides: object) -> Alert:
    values: dict[str, object] = {
        "labels": {"alertname": name, "service": service, "env": env},
        "severity": AlertSeverity.WARNING,
        "starts_at": T0,
    }
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


class PureGroupingTests(unittest.TestCase):
    def test_group_key_for_values_and_missing_label(self) -> None:
        alert = make_alert()
        self.assertEqual(group_key_for(alert, ["env", "service"]), ("prod", "api"))
        self.assertEqual(group_key_for(alert, ["env", "missing"]), ("prod", ""))

    def test_group_key_for_empty_group_by(self) -> None:
        self.assertEqual(group_key_for(make_alert(), []), ())

    def test_group_key_for_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(AlertGroupingError):
            group_key_for("bad", ["service"])  # type: ignore[arg-type]
        with self.assertRaises(AlertGroupingError):
            group_key_for(make_alert(), [""])

    def test_group_alerts_partitions_and_preserves_order(self) -> None:
        first = make_alert(service="api")
        second = make_alert(service="worker", name="Other")
        third = make_alert(service="api", name="Third")
        grouped = group_alerts([first, second, third], ["service"])
        self.assertEqual(list(grouped), [("api",), ("worker",)])
        self.assertEqual(grouped[("api",)], [first, third])
        self.assertEqual(grouped[("worker",)], [second])

    def test_group_alerts_rejects_non_alert(self) -> None:
        with self.assertRaises(AlertGroupingError):
            group_alerts(["bad"], ["service"])  # type: ignore[list-item]

    def test_compute_next_notification_initial_wait(self) -> None:
        result = compute_next_notification(
            T0,
            group_wait=timedelta(seconds=30),
            group_interval=timedelta(minutes=5),
            repeat_interval=timedelta(hours=1),
        )
        self.assertEqual(result, T0 + timedelta(seconds=30))

    def test_compute_next_notification_changed_uses_group_interval(self) -> None:
        result = compute_next_notification(
            T0,
            last_notified_at=T0 + timedelta(minutes=1),
            changed=True,
            group_interval=timedelta(minutes=5),
            repeat_interval=timedelta(hours=1),
        )
        self.assertEqual(result, T0 + timedelta(minutes=6))

    def test_compute_next_notification_unchanged_uses_repeat_interval(self) -> None:
        result = compute_next_notification(
            T0,
            last_notified_at=T0 + timedelta(minutes=1),
            changed=False,
            group_interval=timedelta(minutes=5),
            repeat_interval=timedelta(hours=1),
        )
        self.assertEqual(result, T0 + timedelta(hours=1, minutes=1))

    def test_compute_next_notification_accepts_numeric_seconds(self) -> None:
        result = compute_next_notification(T0, group_wait=10, group_interval=20, repeat_interval=60)
        self.assertEqual(result, T0 + timedelta(seconds=10))

    def test_compute_next_notification_aliases(self) -> None:
        self.assertIs(next_notification_time, compute_next_notification)
        self.assertIs(compute_next_notification_at, compute_next_notification)

    def test_compute_next_notification_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(AlertGroupingError):
            compute_next_notification("bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertGroupingError):
            compute_next_notification(T0, group_wait=-1)


class GroupingConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        grouping = Grouping()
        self.assertEqual(grouping.group_by, ("alertname",))
        self.assertEqual(grouping.group_wait, timedelta(seconds=30))
        self.assertEqual(grouping.group_interval, timedelta(minutes=5))
        self.assertEqual(grouping.repeat_interval, timedelta(hours=4))

    def test_string_group_by_and_comma_separated_group_by(self) -> None:
        self.assertEqual(Grouping(group_by="service").group_by, ("service",))
        self.assertEqual(Grouping(group_by="service, env").group_by, ("service", "env"))

    def test_duplicate_group_by_labels_are_removed(self) -> None:
        self.assertEqual(Grouping(group_by=["service", "service", "env"]).group_by, ("service", "env"))

    def test_numeric_durations_are_coerced(self) -> None:
        grouping = Grouping(group_wait=10, group_interval=20, repeat_interval=30)
        self.assertEqual(grouping.group_wait, timedelta(seconds=10))
        self.assertEqual(grouping.group_interval, timedelta(seconds=20))
        self.assertEqual(grouping.repeat_interval, timedelta(seconds=30))

    def test_invalid_configuration_is_rejected(self) -> None:
        with self.assertRaises(AlertGroupingError):
            Grouping(group_by=123)  # type: ignore[arg-type]
        with self.assertRaises(AlertGroupingError):
            Grouping(group_by=[""])
        with self.assertRaises(AlertGroupingError):
            Grouping(group_wait=-1)
        with self.assertRaises(AlertGroupingError):
            Grouping(group_interval=float("inf"))

    def test_grouping_scheduler_alias(self) -> None:
        self.assertIs(GroupingScheduler, Grouping)

    def test_instance_group_helpers(self) -> None:
        grouping = Grouping(group_by=["service"])
        alert = make_alert()
        self.assertEqual(grouping.group_key(alert), ("api",))
        self.assertEqual(dict(grouping.group_labels(alert)), {"service": "api"})
        self.assertEqual(len(grouping.group_alerts([alert])), 1)
        with self.assertRaises(AlertGroupingError):
            grouping.group_key("bad")  # type: ignore[arg-type]


class GroupingScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.grouping = Grouping(
            group_by=["service"],
            group_wait=timedelta(seconds=30),
            group_interval=timedelta(minutes=5),
            repeat_interval=timedelta(hours=1),
            clock=self.clock,
        )

    def test_ingest_new_group_schedules_group_wait(self) -> None:
        group = self.grouping.ingest(make_alert())
        self.assertEqual(group.key, ("api",))
        self.assertEqual(group.next_notify_at, T0 + timedelta(seconds=30))
        self.assertTrue(group.pending)
        self.assertIsNone(group.last_notified_at)

    def test_ingest_multiple_alerts_into_same_group(self) -> None:
        first = self.grouping.ingest(make_alert(name="A"))
        second = self.grouping.ingest(make_alert(name="B"), now=T0 + timedelta(seconds=5))
        self.assertEqual(len(self.grouping), 1)
        self.assertEqual(len(second.alerts), 2)
        self.assertEqual(second.first_seen, T0)
        self.assertEqual(second.last_seen, T0 + timedelta(seconds=5))
        self.assertEqual(second.next_notify_at, first.next_notify_at)

    def test_ingest_multiple_groups(self) -> None:
        self.grouping.ingest(make_alert(service="api"))
        self.grouping.ingest(make_alert(service="worker"))
        self.assertEqual(len(self.grouping), 2)
        self.assertEqual({group.key for group in self.grouping.groups()}, {("api",), ("worker",)})

    def test_empty_group_by_groups_all_alerts_together(self) -> None:
        grouping = Grouping(group_by=[], clock=lambda: T0)
        grouping.ingest(make_alert(service="api"))
        grouping.ingest(make_alert(service="worker"))
        self.assertEqual(len(grouping), 1)
        self.assertEqual(len(grouping.groups()[0].alerts), 2)

    def test_ingest_accepts_mapping_payload(self) -> None:
        group = self.grouping.ingest(make_alert().to_dict())
        self.assertEqual(group.key, ("api",))

    def test_due_groups_is_pure_before_and_at_due(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertEqual(self.grouping.due_groups(now=T0 + timedelta(seconds=29)), ())
        due = self.grouping.due_groups(now=T0 + timedelta(seconds=30))
        self.assertEqual(len(due), 1)
        self.assertIsNone(self.grouping.get(("api",)).last_notified_at)
        self.assertEqual(len(self.grouping.due_groups(now=T0 + timedelta(seconds=30))), 1)

    def test_due_alias(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertEqual(len(self.grouping.due(now=T0 + timedelta(seconds=30))), 1)

    def test_notify_due_marks_notified_and_schedules_repeat(self) -> None:
        self.grouping.ingest(make_alert())
        notified = self.grouping.notify_due(now=T0 + timedelta(seconds=30))
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0].last_notified_at, T0 + timedelta(seconds=30))
        self.assertFalse(notified[0].pending)
        self.assertEqual(notified[0].next_notify_at, T0 + timedelta(hours=1, seconds=30))

    def test_repeat_interval_schedules_unchanged_group(self) -> None:
        self.grouping.ingest(make_alert())
        self.grouping.notify_due(now=T0 + timedelta(seconds=30))
        self.assertEqual(self.grouping.due_groups(now=T0 + timedelta(minutes=30)), ())
        self.assertEqual(len(self.grouping.due_groups(now=T0 + timedelta(hours=1, seconds=30))), 1)

    def test_ingesting_identical_alert_after_notify_does_not_mark_changed(self) -> None:
        alert = make_alert()
        self.grouping.ingest(alert)
        self.grouping.notify_due(now=T0 + timedelta(seconds=30))
        group = self.grouping.ingest(alert, now=T0 + timedelta(seconds=40))
        self.assertFalse(group.pending)
        self.assertEqual(group.next_notify_at, T0 + timedelta(hours=1, seconds=30))

    def test_changed_alert_uses_group_interval_after_notify(self) -> None:
        self.grouping.ingest(make_alert(annotations={"summary": "old"}))
        self.grouping.notify_due(now=T0 + timedelta(seconds=30))
        changed = self.grouping.ingest(
            make_alert(annotations={"summary": "new"}),
            now=T0 + timedelta(seconds=40),
        )
        self.assertTrue(changed.pending)
        self.assertEqual(changed.next_notify_at, T0 + timedelta(minutes=5, seconds=30))

    def test_resolved_update_marks_group_changed(self) -> None:
        self.grouping.ingest(make_alert())
        self.grouping.notify_due(now=T0 + timedelta(seconds=30))
        resolved = make_alert(status=AlertStatus.RESOLVED, ends_at=T0 + timedelta(seconds=45))
        group = self.grouping.ingest(resolved, now=T0 + timedelta(seconds=45))
        self.assertTrue(group.pending)
        self.assertEqual(group.next_notify_at, T0 + timedelta(minutes=5, seconds=30))

    def test_mark_notified_explicitly(self) -> None:
        self.grouping.ingest(make_alert())
        group = self.grouping.mark_notified(("api",), now=T0 + timedelta(seconds=10))
        self.assertEqual(group.last_notified_at, T0 + timedelta(seconds=10))
        self.assertFalse(group.pending)

    def test_next_notification_at_known_and_missing(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertEqual(self.grouping.next_notification_at(("api",)), T0 + timedelta(seconds=30))
        self.assertIsNone(self.grouping.next_notification_at(("missing",)))
        self.assertEqual(self.grouping.next_notification_at(make_alert()), T0 + timedelta(seconds=30))

    def test_is_due_known_missing_and_boundaries(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertFalse(self.grouping.is_due(("api",), now=T0 + timedelta(seconds=29)))
        self.assertTrue(self.grouping.is_due(("api",), now=T0 + timedelta(seconds=30)))
        self.assertFalse(self.grouping.is_due(("missing",), now=T0 + timedelta(hours=1)))

    def test_pending_groups_and_groups_order(self) -> None:
        self.grouping.ingest(make_alert(service="worker"), now=T0 + timedelta(seconds=1))
        self.grouping.ingest(make_alert(service="api"), now=T0)
        self.assertEqual([group.key for group in self.grouping.groups()], [("api",), ("worker",)])
        self.assertEqual(len(self.grouping.pending_groups()), 2)
        self.grouping.notify_due(now=T0 + timedelta(seconds=31))
        self.assertEqual(self.grouping.pending_groups(), ())

    def test_next_due_entries(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertEqual(self.grouping.next_due(), ((("api",), T0 + timedelta(seconds=30)),))

    def test_get_remove_clear_and_len(self) -> None:
        self.grouping.ingest(make_alert())
        self.assertEqual(self.grouping.get(("api",)).key, ("api",))
        self.assertEqual(len(self.grouping), 1)
        self.assertTrue(self.grouping.remove_group(("api",)))
        self.assertFalse(self.grouping.remove_group(("api",)))
        self.grouping.ingest(make_alert())
        self.grouping.clear()
        self.assertEqual(len(self.grouping), 0)

    def test_get_missing_and_invalid_key(self) -> None:
        with self.assertRaises(AlertGroupNotFoundError):
            self.grouping.get(("missing",))
        with self.assertRaises(AlertGroupingError):
            self.grouping.get(("a", "b"))
        with self.assertRaises(AlertGroupingError):
            self.grouping.get(123)  # type: ignore[arg-type]

    def test_clock_is_used_when_now_omitted(self) -> None:
        self.clock.current = T0 + timedelta(minutes=2)
        group = self.grouping.ingest(make_alert())
        self.assertEqual(group.first_seen, T0 + timedelta(minutes=2))
        self.assertEqual(self.grouping.due_groups(), ())
        self.clock.current = T0 + timedelta(minutes=2, seconds=30)
        self.assertEqual(len(self.grouping.due_groups()), 1)

    def test_zero_group_wait_is_due_immediately(self) -> None:
        grouping = Grouping(group_by=["service"], group_wait=0, clock=lambda: T0)
        grouping.ingest(make_alert())
        self.assertEqual(len(grouping.due_groups()), 1)

    def test_schedule_alias_ingests(self) -> None:
        group = self.grouping.schedule(make_alert())
        self.assertEqual(group.key, ("api",))

    def test_alert_group_properties_and_serialization(self) -> None:
        group = self.grouping.ingest(make_alert())
        self.assertEqual(group.fingerprints, (group.alerts[0].fingerprint,))
        self.assertEqual(group.next_due_at, group.next_notify_at)
        self.assertTrue(group.is_due(T0 + timedelta(seconds=30)))
        payload = group.to_dict()
        self.assertEqual(payload["key"], ["api"])
        self.assertEqual(payload["fingerprints"], list(group.fingerprints))


if __name__ == "__main__":
    unittest.main()

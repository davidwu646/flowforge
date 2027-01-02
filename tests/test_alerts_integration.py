"""End-to-end tests for the FlowForge alerts package."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import flowforge.alerts as alerts
from flowforge.alerts import (
    Alert,
    AlertManager,
    AlertNotFoundError,
    AlertSeverity,
    AlertStateError,
    AlertStatus,
    Grouping,
    InMemoryNotifier,
    Inhibition,
    LabelMatcher,
    NotificationDispatcher,
    Route,
    Routing,
    SilenceManager,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_alert(name: str, service: str, **overrides: object) -> Alert:
    values: dict[str, object] = {
        "labels": {"alertname": name, "service": service},
        "severity": AlertSeverity.WARNING,
        "starts_at": T0,
    }
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


class AlertsIntegrationTests(unittest.TestCase):
    def test_full_pipeline_route_group_notify(self) -> None:
        routing = Routing(
            Route("default", routes=[Route("api-team", [LabelMatcher("service", "api")])])
        )
        grouping = Grouping(group_by=["service"], group_wait=30, clock=lambda: T0)
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        manager = AlertManager(clock=lambda: T0, routing=routing, grouping=grouping)
        stored = manager.receive(make_alert("HighCPU", "api"))
        receivers = manager.route_alert(stored)
        grouping.ingest(stored)
        due = grouping.notify_due(now=T0 + timedelta(seconds=30))
        for group in due:
            for receiver in receivers:
                dispatcher.notify(receiver, group.alerts, group_key=group.key, now=T0 + timedelta(seconds=30))
        self.assertEqual(receivers, ["api-team"])
        self.assertEqual(notifier.count, 1)
        self.assertEqual(notifier.last.receiver, "api-team")  # type: ignore[union-attr]

    def test_silenced_alert_skips_notification(self) -> None:
        silences = SilenceManager(clock=lambda: T0)
        silences.create([("service", "api")], duration=60, id="maint")
        manager = AlertManager(clock=lambda: T0, silences=silences)
        alert = manager.receive(make_alert("HighCPU", "api"))
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        if not manager.suppressed(alert):
            dispatcher.notify("api-team", alert)
        self.assertEqual(notifier.count, 0)
        self.assertTrue(manager.suppressed(alert))

    def test_inhibited_target_skips_notification_until_source_resolves(self) -> None:
        inhibition = Inhibition(
            source_matchers=[("alertname", "Down")],
            target_matchers=[("alertname", "HighCPU")],
            equal_labels=["service"],
        )
        manager = AlertManager(clock=lambda: T0, inhibition=inhibition)
        source = manager.receive(make_alert("Down", "api"))
        target = manager.receive(make_alert("HighCPU", "api"))
        self.assertTrue(manager.suppressed(target))
        manager.resolve(source.fingerprint, now=T0 + timedelta(minutes=1))
        self.assertFalse(manager.suppressed(target, now=T0 + timedelta(minutes=1)))

    def test_ack_survives_duplicate_and_expiry_resolves(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert("HighCPU", "api", ends_at=T0 + timedelta(minutes=5)))
        manager.ack(stored.fingerprint, "on it", actor="alice")
        duplicate = manager.receive(make_alert("HighCPU", "api", ends_at=T0 + timedelta(minutes=5)), now=T0 + timedelta(minutes=1))
        self.assertIs(duplicate.status, AlertStatus.ACKNOWLEDGED)
        self.assertEqual(duplicate.ack_note, "on it")
        resolved = manager.get(stored.fingerprint, now=T0 + timedelta(minutes=5))
        self.assertIs(resolved.status, AlertStatus.RESOLVED)
        self.assertEqual(resolved.acknowledged_by, "alice")

    def test_continue_routes_dispatch_to_multiple_receivers(self) -> None:
        routing = Routing(
            Route(
                "default",
                routes=[
                    Route("api-team", [("service", "api")], continue_matching=True),
                    Route("critical", [("severity", "critical")]),
                ],
            )
        )
        alert = Alert(
            labels={"alertname": "HighCPU", "service": "api", "severity": "critical"},
            severity=AlertSeverity.CRITICAL,
            starts_at=T0,
        )
        receivers = routing.route(alert)
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        for receiver in receivers:
            dispatcher.notify(receiver, alert, now=T0)
        self.assertEqual(receivers, ["api-team", "critical"])
        self.assertEqual(notifier.by_receiver(), {"api-team": 1, "critical": 1})

    def test_grouping_dispatches_only_due_groups(self) -> None:
        grouping = Grouping(group_by=["service"], group_wait=10, repeat_interval=60, clock=lambda: T0)
        grouping.ingest(make_alert("A", "api"), now=T0)
        grouping.ingest(make_alert("B", "worker"), now=T0 + timedelta(seconds=5))
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        due = grouping.notify_due(now=T0 + timedelta(seconds=10))
        for group in due:
            dispatcher.notify("team", group.alerts, group_key=group.key, now=T0 + timedelta(seconds=10))
        self.assertEqual(len(due), 1)
        self.assertEqual(notifier.count, 1)

    def test_notification_dedup_prevents_duplicate_delivery(self) -> None:
        notifier = InMemoryNotifier()
        dispatcher = NotificationDispatcher(notifier, clock=lambda: T0)
        alert = make_alert("HighCPU", "api")
        first = dispatcher.notify("api-team", alert, now=T0)
        second = dispatcher.notify("api-team", alert, now=T0 + timedelta(seconds=30))
        self.assertTrue(first.delivered)
        self.assertTrue(second.deduplicated)
        self.assertEqual(notifier.count, 1)

    def test_silence_boundary_end_to_end(self) -> None:
        silences = SilenceManager(clock=lambda: T0)
        silences.create([("service", "api")], duration=30, id="short")
        alert = make_alert("HighCPU", "api")
        self.assertTrue(silences.is_silenced(alert, now=T0 + timedelta(seconds=29)))
        self.assertFalse(silences.is_silenced(alert, now=T0 + timedelta(seconds=30)))

    def test_alert_json_roundtrip_through_manager(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert("HighCPU", "api", annotations={"summary": "hot"}))
        restored = Alert.from_json(stored.to_json())
        self.assertEqual(restored, stored)
        self.assertEqual(manager.get_by_labels(dict(restored.labels)), stored)

    def test_alerts_package_is_separate_from_slo_alert(self) -> None:
        from flowforge.slo import Alert as SloAlert

        self.assertIsNot(Alert, SloAlert)
        self.assertTrue(issubclass(alerts.AlertValidationError, ValueError))
        self.assertNotEqual(alerts.AlertValidationError.code, "SLO_VALIDATION_ERROR")

    def test_structured_errors_serialize(self) -> None:
        errors = [
            AlertNotFoundError("missing"),
            AlertStateError("bad state", details={"status": "resolved"}),
            alerts.AlertGroupingError("bad grouping"),
            alerts.AlertInhibitionError("bad inhibition"),
            alerts.AlertRoutingError("bad route"),
            alerts.AlertSilenceError("bad silence"),
            alerts.AlertNotificationError("bad notification"),
        ]
        for error in errors:
            payload = error.to_dict()
            self.assertIn("code", payload)
            self.assertIn("message", payload)
            self.assertIsInstance(payload["details"], dict)

    def test_package_exports_are_unique_and_complete(self) -> None:
        self.assertEqual(len(alerts.__all__), len(set(alerts.__all__)))
        for name in (
            "Alert",
            "AlertManager",
            "Routing",
            "SilenceManager",
            "Inhibition",
            "Grouping",
            "NotificationDispatcher",
            "InMemoryNotifier",
            "AlertsError",
        ):
            self.assertTrue(hasattr(alerts, name))
            self.assertIn(name, alerts.__all__)


if __name__ == "__main__":
    unittest.main()

"""Tests for AlertManager ingestion, dedupe, transitions, expiry, and queries."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.alerts import (
    Alert,
    AlertManager,
    AlertNotFoundError,
    AlertSeverity,
    AlertStateError,
    AlertStatus,
    AlertValidationError,
    Inhibition,
    LabelMatcher,
    Route,
    Routing,
    SilenceManager,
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
        "severity": AlertSeverity.WARNING,
        "starts_at": T0,
    }
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


class AlertManagerLifecycleTests(unittest.TestCase):
    def test_receive_stores_new_alert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        self.assertEqual(len(manager), 1)
        self.assertEqual(manager.get(stored.fingerprint), stored)

    def test_receive_deduplicates_same_fingerprint(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        first = make_alert()
        second = make_alert(annotations={"summary": "updated"})
        manager.receive(first)
        manager.receive(second)
        self.assertEqual(len(manager), 1)

    def test_receive_merges_annotations_severity_generator_and_starts(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        manager.receive(make_alert(annotations={"summary": "hot"}))
        merged = manager.receive(
            make_alert(
                severity=AlertSeverity.CRITICAL,
                starts_at=T0 + timedelta(seconds=5),
                annotations={"description": "cpu high"},
                generator_url="https://example.test/alert",
            ),
            now=T0 + timedelta(seconds=5),
        )
        self.assertEqual(merged.annotations, {"summary": "hot", "description": "cpu high"})
        self.assertIs(merged.severity, AlertSeverity.CRITICAL)
        self.assertEqual(merged.generator_url, "https://example.test/alert")
        self.assertEqual(merged.starts_at, T0)

    def test_duplicate_firing_preserves_acknowledgement(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        manager.ack(stored.fingerprint, "looking", actor="alice")
        updated = manager.receive(make_alert(), now=T0 + timedelta(minutes=1))
        self.assertIs(updated.status, AlertStatus.ACKNOWLEDGED)
        self.assertEqual(updated.ack_note, "looking")
        self.assertEqual(updated.acknowledged_by, "alice")

    def test_incoming_resolved_transitions_alert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        resolved = manager.receive(
            make_alert(status=AlertStatus.RESOLVED, ends_at=T0 + timedelta(minutes=2)),
            now=T0 + timedelta(minutes=2),
        )
        self.assertIs(resolved.status, AlertStatus.RESOLVED)
        self.assertEqual(resolved.ends_at, T0 + timedelta(minutes=2))
        self.assertEqual(resolved.fingerprint, stored.fingerprint)

    def test_incoming_resolved_without_end_uses_now(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        manager.receive(make_alert())
        resolved = manager.receive(
            make_alert(status=AlertStatus.RESOLVED),
            now=T0 + timedelta(minutes=3),
        )
        self.assertEqual(resolved.ends_at, T0 + timedelta(minutes=3))

    def test_resolved_alert_can_refire_as_new_episode(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        manager.ack(stored.fingerprint, "old")
        manager.resolve(stored.fingerprint, now=T0 + timedelta(minutes=1))
        refired = manager.receive(
            make_alert(starts_at=T0 + timedelta(minutes=5), annotations={"summary": "again"}),
            now=T0 + timedelta(minutes=5),
        )
        self.assertIs(refired.status, AlertStatus.FIRING)
        self.assertEqual(refired.starts_at, T0 + timedelta(minutes=5))
        self.assertIsNone(refired.ack_note)
        self.assertIsNone(refired.ends_at)

    def test_duplicate_resolved_keeps_earliest_start_and_latest_end(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        manager.resolve(stored.fingerprint, ends_at=T0 + timedelta(minutes=1))
        again = manager.receive(
            make_alert(
                status=AlertStatus.RESOLVED,
                starts_at=T0 + timedelta(seconds=30),
                ends_at=T0 + timedelta(minutes=2),
            ),
            now=T0 + timedelta(minutes=2),
        )
        self.assertEqual(again.starts_at, T0)
        self.assertEqual(again.ends_at, T0 + timedelta(minutes=2))

    def test_mapping_payload_is_accepted(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        payload = make_alert().to_dict()
        stored = manager.receive(payload)
        self.assertEqual(stored.fingerprint, payload["fingerprint"])

    def test_aliases_ingest_process_add_upsert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        alert = make_alert()
        self.assertEqual(manager.ingest(alert), alert)
        self.assertEqual(manager.process(alert), alert)
        self.assertEqual(manager.add(alert), alert)
        self.assertEqual(manager.upsert(alert), alert)

    def test_ack_sets_fields_and_records_history(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        acked = manager.ack(stored.fingerprint, "investigating", actor="alice", now=T0 + timedelta(seconds=5))
        self.assertIs(acked.status, AlertStatus.ACKNOWLEDGED)
        self.assertEqual(acked.ack_note, "investigating")
        self.assertEqual(acked.acknowledged_by, "alice")
        self.assertEqual(acked.acknowledged_at, T0 + timedelta(seconds=5))
        history = manager.ack_history(stored.fingerprint)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].note, "investigating")

    def test_ack_actor_aliases(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        first = manager.receive(make_alert(labels={"service": "a"}))
        second = manager.receive(make_alert(labels={"service": "b"}))
        third = manager.receive(make_alert(labels={"service": "c"}))
        self.assertEqual(manager.ack(first.fingerprint, actor="alice").acknowledged_by, "alice")
        self.assertEqual(
            manager.ack(second.fingerprint, acknowledged_by="bob").acknowledged_by,
            "bob",
        )
        self.assertEqual(manager.ack(third.fingerprint, by="carol").acknowledged_by, "carol")

    def test_ack_updates_note_on_acknowledged_alert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        manager.ack(stored.fingerprint, "first", actor="alice")
        updated = manager.ack(stored.fingerprint, "second", now=T0 + timedelta(minutes=1))
        self.assertEqual(updated.ack_note, "second")
        self.assertEqual(updated.acknowledged_at, T0)
        self.assertEqual(len(manager.ack_history(stored.fingerprint)), 2)

    def test_ack_is_idempotent_without_new_metadata(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        first = manager.ack(stored.fingerprint, "note", actor="alice")
        second = manager.ack(stored.fingerprint)
        self.assertEqual(first, second)
        self.assertEqual(len(manager.ack_history(stored.fingerprint)), 1)

    def test_ack_conflicting_actor_aliases_is_rejected(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        with self.assertRaises(AlertValidationError):
            manager.ack(stored.fingerprint, actor="alice", by="bob")

    def test_ack_resolved_alert_raises_state_error(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert(status=AlertStatus.RESOLVED))
        with self.assertRaises(AlertStateError):
            manager.ack(stored.fingerprint)

    def test_ack_unknown_alert_raises_not_found(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        with self.assertRaises(AlertNotFoundError):
            manager.ack("missing")

    def test_resolve_sets_end_and_is_idempotent(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        resolved = manager.resolve(stored.fingerprint, now=T0 + timedelta(minutes=2))
        self.assertIs(resolved.status, AlertStatus.RESOLVED)
        self.assertEqual(resolved.ends_at, T0 + timedelta(minutes=2))
        self.assertEqual(manager.resolve(stored.fingerprint, now=T0 + timedelta(minutes=9)), resolved)

    def test_resolve_with_explicit_end_and_ack_preservation(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        manager.ack(stored.fingerprint, "checked", actor="alice")
        resolved = manager.resolve(
            stored.fingerprint,
            ends_at=T0 + timedelta(seconds=30),
            now=T0 + timedelta(minutes=1),
        )
        self.assertEqual(resolved.ends_at, T0 + timedelta(seconds=30))
        self.assertEqual(resolved.ack_note, "checked")

    def test_resolve_rejects_end_before_start(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert())
        with self.assertRaises(AlertValidationError):
            manager.resolve(stored.fingerprint, ends_at=T0 - timedelta(seconds=1))

    def test_resolve_unknown_alert_raises(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        with self.assertRaises(AlertNotFoundError):
            manager.resolve("missing")

    def test_get_unknown_alert_raises(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        with self.assertRaises(AlertNotFoundError):
            manager.get("missing")

    def test_expire_returns_due_alerts_and_keeps_future(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        due = manager.receive(make_alert(labels={"service": "due"}, ends_at=T0 + timedelta(seconds=10)))
        future = manager.receive(
            make_alert(labels={"service": "future"}, ends_at=T0 + timedelta(seconds=30))
        )
        expired = manager.expire(now=T0 + timedelta(seconds=10))
        self.assertEqual([item.fingerprint for item in expired], [due.fingerprint])
        self.assertIs(manager.get(due.fingerprint).status, AlertStatus.RESOLVED)
        self.assertIs(manager.get(future.fingerprint).status, AlertStatus.FIRING)

    def test_expire_preserves_acknowledgement(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert(ends_at=T0 + timedelta(seconds=10)))
        manager.ack(stored.fingerprint, "known", actor="alice")
        manager.expire(now=T0 + timedelta(seconds=10))
        resolved = manager.get(stored.fingerprint)
        self.assertIs(resolved.status, AlertStatus.RESOLVED)
        self.assertEqual(resolved.ack_note, "known")

    def test_get_auto_expires_due_alert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert(ends_at=T0 + timedelta(seconds=5)))
        self.assertIs(manager.get(stored.fingerprint, now=T0 + timedelta(seconds=5)).status, AlertStatus.RESOLVED)

    def test_query_auto_expires_due_alert(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        manager.receive(make_alert(ends_at=T0 + timedelta(seconds=5)))
        self.assertEqual(manager.query(status=AlertStatus.FIRING, now=T0 + timedelta(seconds=5)), [])
        self.assertEqual(len(manager.query(status=AlertStatus.RESOLVED, now=T0 + timedelta(seconds=5))), 1)

    def test_default_expiry_from_starts_at(self) -> None:
        manager = AlertManager(clock=lambda: T0, expiry=timedelta(seconds=10))
        stored = manager.receive(make_alert())
        self.assertEqual(stored.ends_at, T0 + timedelta(seconds=10))
        self.assertIs(manager.get(stored.fingerprint, now=T0 + timedelta(seconds=10)).status, AlertStatus.RESOLVED)

    def test_resolve_after_alias(self) -> None:
        manager = AlertManager(resolve_after=5)
        stored = manager.receive(make_alert())
        self.assertEqual(stored.ends_at, T0 + timedelta(seconds=5))

    def test_default_ttl_alias(self) -> None:
        manager = AlertManager(default_ttl=timedelta(seconds=7))
        stored = manager.receive(make_alert())
        self.assertEqual(stored.ends_at, T0 + timedelta(seconds=7))

    def test_ttl_alias(self) -> None:
        manager = AlertManager(ttl=timedelta(seconds=3))
        stored = manager.receive(make_alert())
        self.assertEqual(stored.ends_at, T0 + timedelta(seconds=3))

    def test_receive_auto_expires_existing_before_merge(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        stored = manager.receive(make_alert(ends_at=T0 + timedelta(seconds=5)))
        refired = manager.receive(
            make_alert(starts_at=T0 + timedelta(seconds=10)),
            now=T0 + timedelta(seconds=10),
        )
        self.assertIs(refired.status, AlertStatus.FIRING)
        self.assertEqual(refired.starts_at, T0 + timedelta(seconds=10))
        self.assertEqual(refired.fingerprint, stored.fingerprint)


class AlertManagerQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = AlertManager(clock=lambda: T0)
        self.critical = self.manager.receive(
            make_alert(
                labels={"alertname": "HighCPU", "service": "api", "env": "prod"},
                severity=AlertSeverity.CRITICAL,
                starts_at=T0,
            )
        )
        self.warning = self.manager.receive(
            make_alert(
                labels={"alertname": "HighLatency", "service": "api", "env": "dev"},
                severity=AlertSeverity.WARNING,
                starts_at=T0 + timedelta(minutes=1),
            )
        )
        self.info = self.manager.receive(
            make_alert(
                labels={"alertname": "Deploy", "service": "worker", "env": "prod"},
                severity=AlertSeverity.INFO,
                starts_at=T0 + timedelta(minutes=2),
            )
        )
        self.manager.resolve(self.warning.fingerprint, now=T0 + timedelta(minutes=3))

    def test_query_by_status_and_status_iterable(self) -> None:
        self.assertEqual([item.fingerprint for item in self.manager.query(status="firing")], [self.critical.fingerprint, self.info.fingerprint])
        self.assertEqual(len(self.manager.query(status=[AlertStatus.RESOLVED, AlertStatus.FIRING])), 3)

    def test_query_by_severity(self) -> None:
        results = self.manager.query(severity="critical")
        self.assertEqual([item.fingerprint for item in results], [self.critical.fingerprint])
        self.assertEqual(len(self.manager.query(severity=[AlertSeverity.INFO, AlertSeverity.WARNING])), 2)

    def test_query_by_labels_subset(self) -> None:
        results = self.manager.query(labels={"service": "api"})
        self.assertEqual(len(results), 2)

    def test_query_by_matchers(self) -> None:
        results = self.manager.query(matchers=[LabelMatcher.regex("env", "prod")])
        self.assertEqual(len(results), 2)

    def test_query_active_only_and_include_resolved(self) -> None:
        self.assertEqual(len(self.manager.query(active_only=True)), 2)
        self.assertEqual(len(self.manager.query(include_resolved=False)), 2)

    def test_query_by_fingerprint(self) -> None:
        results = self.manager.query(fingerprint=self.warning.fingerprint)
        self.assertEqual(results, [self.manager.get(self.warning.fingerprint)])

    def test_query_time_window_filters(self) -> None:
        results = self.manager.query(
            since=T0 + timedelta(seconds=30),
            until=T0 + timedelta(minutes=1, seconds=30),
        )
        self.assertEqual([item.fingerprint for item in results], [self.warning.fingerprint])

    def test_query_end_time_filters(self) -> None:
        self.assertEqual(len(self.manager.query(ends_after=T0 + timedelta(minutes=2))), 1)
        self.assertEqual(len(self.manager.query(ends_before=T0 + timedelta(minutes=4))), 1)

    def test_query_order_limit_and_offset(self) -> None:
        asc = self.manager.query(order="asc")
        desc = self.manager.query(order="desc")
        self.assertEqual(asc[0], self.critical)
        self.assertEqual(desc[0], self.info)
        self.assertEqual(
            self.manager.query(limit=1, offset=1),
            [self.manager.get(self.warning.fingerprint)],
        )

    def test_query_invalid_filters_raise_structured_errors(self) -> None:
        with self.assertRaises(AlertValidationError):
            self.manager.query(status="bad")
        with self.assertRaises(AlertValidationError):
            self.manager.query(severity="bad")
        with self.assertRaises(AlertValidationError):
            self.manager.query(labels=["service", "api"])  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            self.manager.query(limit=-1)
        with self.assertRaises(AlertValidationError):
            self.manager.query(offset=-1)
        with self.assertRaises(AlertValidationError):
            self.manager.query(order="sideways")
        with self.assertRaises(AlertValidationError):
            self.manager.query(since=T0, starts_after=T0)

    def test_get_by_labels_find_contains_len(self) -> None:
        labels = {"env": "prod", "service": "api", "alertname": "HighCPU"}
        self.assertEqual(self.manager.get_by_labels(labels), self.critical)
        self.assertEqual(self.manager.find(self.critical.fingerprint), self.critical)
        self.assertIsNone(self.manager.find("missing"))
        self.assertIn(self.critical.fingerprint, self.manager)
        self.assertIn(self.critical, self.manager)
        self.assertNotIn(42, self.manager)
        self.assertEqual(len(self.manager), 3)

    def test_remove_clear_and_stats(self) -> None:
        self.assertTrue(self.manager.remove(self.info.fingerprint))
        self.assertFalse(self.manager.remove(self.info.fingerprint))
        stats = self.manager.stats()
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["by_status"]["resolved"], 1)
        self.assertEqual(stats["by_severity"]["critical"], 1)
        self.assertEqual(self.manager.clear(), 2)
        self.assertEqual(len(self.manager), 0)

    def test_constructor_rejects_multiple_expiry_aliases(self) -> None:
        with self.assertRaises(AlertValidationError):
            AlertManager(expiry=1, ttl=2)

    def test_constructor_rejects_wrong_component_types(self) -> None:
        with self.assertRaises(AlertValidationError):
            AlertManager(routing="bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            AlertManager(silences="bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            AlertManager(inhibition="bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            AlertManager(grouping="bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            AlertManager(dispatcher="bad")  # type: ignore[arg-type]


class AlertManagerIntegrationTests(unittest.TestCase):
    def test_route_alert_uses_routing(self) -> None:
        routing = Routing(
            Route(
                "default",
                routes=[Route("api-team", [LabelMatcher("service", "api")])],
            )
        )
        manager = AlertManager(clock=lambda: T0, routing=routing)
        self.assertEqual(manager.route_alert(make_alert()), ["api-team"])

    def test_is_silenced_uses_silence_manager(self) -> None:
        silences = SilenceManager(clock=lambda: T0)
        silences.create([("service", "api")], duration=60, id="s1")
        manager = AlertManager(clock=lambda: T0, silences=silences)
        self.assertTrue(manager.is_silenced(make_alert()))
        self.assertFalse(manager.is_silenced(make_alert(labels={"service": "worker"})))

    def test_is_inhibited_uses_active_alerts(self) -> None:
        inhibition = Inhibition(
            source_matchers=[("alertname", "Down")],
            target_matchers=[("alertname", "HighCPU")],
            equal_labels=["service"],
        )
        manager = AlertManager(clock=lambda: T0, inhibition=inhibition)
        source = manager.receive(make_alert(labels={"alertname": "Down", "service": "api"}))
        target = manager.receive(make_alert())
        self.assertTrue(manager.is_inhibited(target))
        manager.resolve(source.fingerprint)
        self.assertFalse(manager.is_inhibited(target))

    def test_suppressed_combines_silence_and_inhibition(self) -> None:
        silences = SilenceManager(clock=lambda: T0)
        silences.create([("service", "api")], duration=60, id="s1")
        manager = AlertManager(clock=lambda: T0, silences=silences)
        alert = manager.receive(make_alert())
        self.assertTrue(manager.suppressed(alert))

    def test_unconfigured_integrations_are_safe(self) -> None:
        manager = AlertManager(clock=lambda: T0)
        alert = manager.receive(make_alert())
        self.assertEqual(manager.route_alert(alert), [])
        self.assertFalse(manager.is_silenced(alert))
        self.assertFalse(manager.is_inhibited(alert))
        self.assertFalse(manager.suppressed(alert))


if __name__ == "__main__":
    unittest.main()

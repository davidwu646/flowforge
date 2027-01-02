"""Tests for alert models, deterministic fingerprints, matchers, and helpers."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.alerts import (
    UTC,
    Acknowledgement,
    Alert,
    AlertSeverity,
    AlertState,
    AlertStatus,
    AlertValidationError,
    AlertMatcherError,
    Clock,
    LabelMatcher,
    MatcherOperator,
    Severity,
    Status,
    alert_fingerprint,
    alert_from_payload,
    coerce_duration,
    coerce_matcher,
    coerce_matchers,
    coerce_timestamp,
    compute_fingerprint,
    copy_alert,
    fingerprint_from_labels,
    format_timestamp,
    matchers_match,
    parse_timestamp,
    resolve_clock,
    utc_now,
    validate_text,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_alert(**overrides: object) -> Alert:
    values: dict[str, object] = {
        "labels": {"alertname": "HighCPU", "service": "api"},
        "severity": AlertSeverity.WARNING,
        "starts_at": T0,
    }
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


class AlertModelTests(unittest.TestCase):
    def test_fingerprint_is_deterministic_across_insertion_order(self) -> None:
        left = make_alert(labels={"service": "api", "alertname": "HighCPU"})
        right = make_alert(labels={"alertname": "HighCPU", "service": "api"})
        self.assertEqual(left.fingerprint, right.fingerprint)
        self.assertEqual(len(left.fingerprint), 64)

    def test_fingerprint_changes_when_labels_change(self) -> None:
        left = make_alert(labels={"service": "api"})
        right = make_alert(labels={"service": "worker"})
        self.assertNotEqual(left.fingerprint, right.fingerprint)

    def test_fingerprint_helpers_match(self) -> None:
        labels = {"service": "api", "env": "prod"}
        expected = compute_fingerprint(labels)
        self.assertEqual(fingerprint_from_labels(labels), expected)
        self.assertEqual(alert_fingerprint(labels), expected)

    def test_fingerprint_supports_unicode_and_empty_values(self) -> None:
        first = compute_fingerprint({"service": "支付", "region": ""})
        second = compute_fingerprint({"region": "", "service": "支付"})
        self.assertEqual(first, second)

    def test_explicit_matching_fingerprint_is_accepted(self) -> None:
        labels = {"service": "api"}
        alert = make_alert(labels=labels, fingerprint=compute_fingerprint(labels))
        self.assertEqual(alert.fingerprint, compute_fingerprint(labels))

    def test_explicit_mismatched_fingerprint_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(fingerprint="0" * 64)

    def test_labels_are_immutable(self) -> None:
        alert = make_alert()
        with self.assertRaises(TypeError):
            alert.labels["service"] = "other"  # type: ignore[index]

    def test_annotations_are_immutable(self) -> None:
        alert = make_alert(annotations={"summary": "hot"})
        with self.assertRaises(TypeError):
            alert.annotations["summary"] = "cold"  # type: ignore[index]

    def test_alert_is_frozen(self) -> None:
        alert = make_alert()
        with self.assertRaises(FrozenInstanceError):
            alert.severity = AlertSeverity.CRITICAL  # type: ignore[misc]

    def test_severity_coerces_case_insensitive_strings(self) -> None:
        alert = make_alert(severity="CRITICAL")
        self.assertIs(alert.severity, AlertSeverity.CRITICAL)

    def test_severity_rank_order(self) -> None:
        self.assertGreater(AlertSeverity.CRITICAL.rank, AlertSeverity.ERROR.rank)
        self.assertGreater(AlertSeverity.ERROR.rank, AlertSeverity.WARNING.rank)
        self.assertGreater(AlertSeverity.WARNING.rank, AlertSeverity.INFO.rank)
        self.assertGreater(AlertSeverity.INFO.rank, AlertSeverity.DEBUG.rank)

    def test_invalid_severity_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(severity="fatal")

    def test_status_coerces_strings(self) -> None:
        alert = make_alert(status="ACKNOWLEDGED")
        self.assertIs(alert.status, AlertStatus.ACKNOWLEDGED)

    def test_invalid_status_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(status="suppressed")

    def test_aliases_point_to_alert_enums(self) -> None:
        self.assertIs(AlertState, AlertStatus)
        self.assertIs(Severity, AlertSeverity)
        self.assertIs(Status, AlertStatus)

    def test_naive_starts_at_is_normalized_to_utc(self) -> None:
        alert = make_alert(starts_at=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(alert.starts_at.tzinfo, timezone.utc)

    def test_missing_starts_at_defaults_to_now(self) -> None:
        alert = Alert(labels={"service": "api"})
        self.assertIsNotNone(alert.starts_at)
        self.assertIsNotNone(alert.starts_at.tzinfo)

    def test_ends_at_before_starts_at_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(ends_at=T0 - timedelta(seconds=1))

    def test_ends_at_equal_starts_at_is_allowed(self) -> None:
        alert = make_alert(status=AlertStatus.RESOLVED, ends_at=T0)
        self.assertEqual(alert.ends_at, T0)

    def test_invalid_labels_mapping_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(labels=["service", "api"])

    def test_empty_labels_are_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(labels={})

    def test_empty_label_name_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(labels={"": "api"})

    def test_non_string_label_value_is_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(labels={"service": 42})

    def test_invalid_annotations_are_rejected(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(annotations={"summary": 1})

    def test_generator_url_validation(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(generator_url=123)
        alert = make_alert(generator_url="https://example.test/alert")
        self.assertEqual(alert.generator_url, "https://example.test/alert")

    def test_ack_note_rejects_control_characters(self) -> None:
        with self.assertRaises(AlertValidationError):
            make_alert(ack_note="bad\x00note")

    def test_lifecycle_properties(self) -> None:
        firing = make_alert()
        acked = make_alert(status=AlertStatus.ACKNOWLEDGED)
        resolved = make_alert(status=AlertStatus.RESOLVED, ends_at=T0 + timedelta(minutes=1))
        self.assertTrue(firing.is_active and firing.is_firing)
        self.assertTrue(acked.is_active and acked.is_acknowledged)
        self.assertFalse(acked.is_firing)
        self.assertTrue(resolved.is_resolved)
        self.assertFalse(resolved.is_active)

    def test_label_helper_and_note_alias(self) -> None:
        alert = make_alert(ack_note="investigating")
        self.assertEqual(alert.label("service"), "api")
        self.assertEqual(alert.label("missing", "fallback"), "fallback")
        self.assertEqual(alert.note, "investigating")

    def test_with_status_preserves_unspecified_fields(self) -> None:
        alert = make_alert(annotations={"summary": "hot"})
        resolved = alert.with_status(AlertStatus.RESOLVED, ends_at=T0 + timedelta(minutes=5))
        self.assertEqual(resolved.status, AlertStatus.RESOLVED)
        self.assertEqual(resolved.annotations, alert.annotations)
        self.assertEqual(resolved.ends_at, T0 + timedelta(minutes=5))

    def test_with_status_replaces_ack_fields(self) -> None:
        alert = make_alert(status=AlertStatus.ACKNOWLEDGED, ack_note="old")
        updated = alert.with_status(AlertStatus.FIRING, ack_note="new")
        self.assertEqual(updated.ack_note, "new")

    def test_to_dict_and_from_dict_roundtrip(self) -> None:
        alert = make_alert(
            severity=AlertSeverity.CRITICAL,
            status=AlertStatus.ACKNOWLEDGED,
            ends_at=T0 + timedelta(minutes=10),
            annotations={"summary": "hot"},
            generator_url="https://example.test/alert",
            acknowledged_at=T0 + timedelta(minutes=1),
            acknowledged_by="alice",
            ack_note="looking",
        )
        restored = Alert.from_dict(alert.to_dict())
        self.assertEqual(restored, alert)

    def test_to_json_and_from_json_roundtrip(self) -> None:
        alert = make_alert(annotations={"summary": "hot"})
        restored = Alert.from_json(alert.to_json())
        self.assertEqual(restored, alert)

    def test_from_dict_rejects_non_mapping_and_missing_labels(self) -> None:
        with self.assertRaises(AlertValidationError):
            Alert.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]
        with self.assertRaises(AlertValidationError):
            Alert.from_dict({"severity": "critical"})

    def test_from_json_rejects_invalid_json(self) -> None:
        with self.assertRaises(AlertValidationError):
            Alert.from_json("{bad json")

    def test_from_dict_accepts_note_alias(self) -> None:
        payload = make_alert().to_dict()
        payload.pop("ack_note")
        payload["note"] = "from alias"
        self.assertEqual(Alert.from_dict(payload).ack_note, "from alias")

    def test_acknowledgement_model_roundtrip(self) -> None:
        record = Acknowledgement("abc", T0, actor="alice", note="checking")
        self.assertEqual(record.to_dict()["actor"], "alice")
        with self.assertRaises(AlertValidationError):
            Acknowledgement("", T0)

    def test_copy_alert_and_unknown_field_validation(self) -> None:
        alert = make_alert()
        copied = copy_alert(alert, severity=AlertSeverity.CRITICAL)
        self.assertIs(copied.severity, AlertSeverity.CRITICAL)
        with self.assertRaises(AlertValidationError):
            copy_alert(alert, unknown="value")

    def test_alert_from_payload_coerces_mapping(self) -> None:
        alert = make_alert()
        self.assertEqual(alert_from_payload(alert), alert)
        self.assertEqual(alert_from_payload(alert.to_dict()), alert)
        with self.assertRaises(AlertValidationError):
            alert_from_payload("nope")  # type: ignore[arg-type]


class MatcherTests(unittest.TestCase):
    def test_equal_matcher(self) -> None:
        matcher = LabelMatcher("service", "api", "=")
        self.assertTrue(matcher.matches({"service": "api"}))
        self.assertFalse(matcher.matches({"service": "worker"}))

    def test_not_equal_matcher_and_missing_label(self) -> None:
        matcher = LabelMatcher.not_equal("service", "api")
        self.assertFalse(matcher.matches({"service": "api"}))
        self.assertTrue(matcher.matches({}))

    def test_regex_matcher_uses_fullmatch(self) -> None:
        matcher = LabelMatcher.regex("service", "api.*")
        self.assertTrue(matcher.matches({"service": "api-v2"}))
        self.assertFalse(matcher.matches({"service": "web-api"}))

    def test_not_regex_matcher_and_missing_label(self) -> None:
        matcher = LabelMatcher.not_regex("service", "api.*")
        self.assertTrue(matcher.matches({"service": "worker"}))
        self.assertTrue(matcher.matches({}))
        self.assertFalse(matcher.matches({"service": "api"}))

    def test_operator_aliases_and_swapped_constructor_order(self) -> None:
        self.assertEqual(LabelMatcher("service", "api", "eq").operator, MatcherOperator.EQUAL)
        self.assertEqual(LabelMatcher("service", "=~", "api.*").value, "api.*")
        self.assertEqual(LabelMatcher("service", "api", "=~").value, "api")
        self.assertEqual(LabelMatcher("service", "api", op="!=").operator, MatcherOperator.NOT_EQUAL)

    def test_matcher_matches_alert(self) -> None:
        self.assertTrue(LabelMatcher.equal("service", "api").matches_alert(make_alert()))

    def test_matcher_serialization_and_string(self) -> None:
        matcher = LabelMatcher("service", "api.*", "=~")
        self.assertEqual(LabelMatcher.from_dict(matcher.to_dict()), matcher)
        self.assertIn("=~", str(matcher))

    def test_matcher_rejects_invalid_regex(self) -> None:
        with self.assertRaises(AlertMatcherError):
            LabelMatcher("service", "[", "=~")

    def test_matcher_rejects_invalid_operator_name_and_labels(self) -> None:
        with self.assertRaises(AlertMatcherError):
            LabelMatcher("service", "api", "~=")
        with self.assertRaises(AlertValidationError):
            LabelMatcher("", "api")
        with self.assertRaises(AlertMatcherError):
            LabelMatcher("service", "api").matches(["service", "api"])  # type: ignore[arg-type]

    def test_matcher_from_dict_validation(self) -> None:
        with self.assertRaises(AlertMatcherError):
            LabelMatcher.from_dict({})
        with self.assertRaises(AlertMatcherError):
            LabelMatcher.from_dict("bad")  # type: ignore[arg-type]

    def test_coerce_matcher_variants(self) -> None:
        self.assertEqual(coerce_matcher(("service", "api")).operator, MatcherOperator.EQUAL)
        self.assertEqual(coerce_matcher(("service", "=~", "api.*")).operator, MatcherOperator.REGEX)
        self.assertEqual(coerce_matcher({"service": "api"}).value, "api")
        self.assertEqual(coerce_matcher(("service", "api", "!=")).operator, MatcherOperator.NOT_EQUAL)
        with self.assertRaises(AlertMatcherError):
            coerce_matcher({"a": "b", "c": "d"})
        with self.assertRaises(AlertMatcherError):
            coerce_matcher(42)

    def test_coerce_matchers_variants(self) -> None:
        self.assertEqual(coerce_matchers(None), ())
        self.assertEqual(len(coerce_matchers({"a": "1", "b": "2"})), 2)
        self.assertEqual(len(coerce_matchers(("a", "1"))), 1)
        self.assertEqual(len(coerce_matchers([("a", "=", "1"), ("b", "!=", "2")])), 2)
        with self.assertRaises(AlertMatcherError):
            coerce_matchers("a=1")
        with self.assertRaises(AlertMatcherError):
            coerce_matchers(123)

    def test_matchers_match_all_required(self) -> None:
        matchers = [LabelMatcher("service", "api"), LabelMatcher("env", "prod")]
        self.assertTrue(matchers_match(matchers, {"service": "api", "env": "prod"}))
        self.assertFalse(matchers_match(matchers, {"service": "api", "env": "dev"}))


class HelperTests(unittest.TestCase):
    def test_coerce_timestamp_variants(self) -> None:
        self.assertEqual(coerce_timestamp(0), datetime(1970, 1, 1, tzinfo=UTC))
        self.assertEqual(coerce_timestamp(datetime(2026, 1, 1)).tzinfo, UTC)
        with self.assertRaises(AlertValidationError):
            coerce_timestamp("2026-01-01")
        with self.assertRaises(AlertValidationError):
            coerce_timestamp(float("nan"))

    def test_parse_and_format_timestamp(self) -> None:
        parsed = parse_timestamp("2026-01-01T00:00:00Z")
        self.assertEqual(parsed, datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(parse_timestamp(format_timestamp(parsed)), parsed)
        with self.assertRaises(AlertValidationError):
            parse_timestamp("not-a-date")

    def test_resolve_clock_callable_object_and_invalid(self) -> None:
        class ClockObject:
            def now(self) -> datetime:
                return T0

        self.assertEqual(resolve_clock(lambda: T0)(), T0)
        self.assertEqual(resolve_clock(ClockObject())(), T0)
        self.assertIs(resolve_clock(None), utc_now)
        with self.assertRaises(AlertValidationError):
            resolve_clock("clock")  # type: ignore[arg-type]

    def test_coerce_duration_variants(self) -> None:
        self.assertEqual(coerce_duration(5, field_name="d"), timedelta(seconds=5))
        self.assertEqual(coerce_duration(timedelta(seconds=2), field_name="d"), timedelta(seconds=2))
        self.assertEqual(
            coerce_duration(timedelta(0), field_name="d", allow_zero=True),
            timedelta(0),
        )
        with self.assertRaises(AlertValidationError):
            coerce_duration(timedelta(0), field_name="d")
        with self.assertRaises(AlertValidationError):
            coerce_duration(float("inf"), field_name="d")

    def test_validate_text_rules(self) -> None:
        self.assertEqual(validate_text("ok", field_name="x"), "ok")
        with self.assertRaises(AlertValidationError):
            validate_text("", field_name="x", allow_empty=False)
        with self.assertRaises(AlertValidationError):
            validate_text("bad\nline", field_name="x")
        with self.assertRaises(AlertValidationError):
            validate_text(1, field_name="x")


if __name__ == "__main__":
    unittest.main()

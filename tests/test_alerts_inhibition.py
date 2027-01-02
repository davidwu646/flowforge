"""Tests for alert inhibition rules, equal labels, and firing source checks."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge.alerts import (
    Alert,
    AlertInhibitionError,
    AlertStatus,
    AlertValidationError,
    Inhibition,
    InhibitionManager,
    InhibitionRule,
    Inhibitor,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def make_alert(labels: dict[str, str], **overrides: object) -> Alert:
    values: dict[str, object] = {"labels": labels, "starts_at": T0}
    values.update(overrides)
    return Alert(**values)  # type: ignore[arg-type]


def source_alert(service: str = "api", status: AlertStatus = AlertStatus.FIRING) -> Alert:
    return make_alert({"alertname": "Down", "service": service}, status=status)


def target_alert(service: str = "api", status: AlertStatus = AlertStatus.FIRING) -> Alert:
    return make_alert({"alertname": "HighLatency", "service": service}, status=status)


class InhibitionRuleTests(unittest.TestCase):
    def test_rule_matches_firing_source_and_target(self) -> None:
        rule = InhibitionRule(
            source_matchers=[("alertname", "Down")],
            target_matchers=[("alertname", "HighLatency")],
            equal_labels=["service"],
        )
        self.assertTrue(rule.matches(source_alert(), target_alert()))

    def test_resolved_source_does_not_match(self) -> None:
        rule = InhibitionRule([("alertname", "Down")], [("alertname", "HighLatency")])
        self.assertFalse(rule.matches(source_alert(status=AlertStatus.RESOLVED), target_alert()))

    def test_acknowledged_source_is_excluded_by_default(self) -> None:
        rule = InhibitionRule([("alertname", "Down")], [("alertname", "HighLatency")])
        acked = source_alert(status=AlertStatus.ACKNOWLEDGED)
        self.assertFalse(rule.matches(acked, target_alert()))
        self.assertTrue(rule.matches(acked, target_alert(), include_acknowledged=True))

    def test_source_matcher_mismatch_does_not_match(self) -> None:
        rule = InhibitionRule([("alertname", "Other")], [("alertname", "HighLatency")])
        self.assertFalse(rule.matches(source_alert(), target_alert()))

    def test_target_matcher_mismatch_does_not_match(self) -> None:
        rule = InhibitionRule([("alertname", "Down")], [("alertname", "Other")])
        self.assertFalse(rule.matches(source_alert(), target_alert()))

    def test_regex_matchers_supported(self) -> None:
        rule = InhibitionRule(
            source_matchers=[("alertname", "=~", "Down.*")],
            target_matchers=[("alertname", "=~", "High.*")],
        )
        self.assertTrue(rule.matches(source_alert(), target_alert()))

    def test_equal_label_mismatch_does_not_match(self) -> None:
        rule = InhibitionRule(
            [("alertname", "Down")],
            [("alertname", "HighLatency")],
            equal_labels=["service"],
        )
        self.assertFalse(rule.matches(source_alert("api"), target_alert("worker")))

    def test_equal_label_missing_on_target_does_not_match(self) -> None:
        rule = InhibitionRule(
            [("alertname", "Down")],
            [("alertname", "HighLatency")],
            equal_labels=["service"],
        )
        target = make_alert({"alertname": "HighLatency"})
        self.assertFalse(rule.matches(source_alert(), target))

    def test_equal_label_missing_on_source_is_ignored(self) -> None:
        rule = InhibitionRule(
            [("alertname", "Down")],
            [("alertname", "HighLatency")],
            equal_labels=["service"],
        )
        source = make_alert({"alertname": "Down"})
        self.assertTrue(rule.matches(source, target_alert("worker")))

    def test_equal_labels_are_deduplicated(self) -> None:
        rule = InhibitionRule(
            [("alertname", "Down")],
            [("alertname", "HighLatency")],
            equal_labels=["service", "service"],
        )
        self.assertEqual(rule.equal_labels, ("service",))

    def test_invalid_equal_labels_type_is_rejected(self) -> None:
        with self.assertRaises(AlertInhibitionError):
            InhibitionRule([], [], equal_labels="service")  # type: ignore[arg-type]
        with self.assertRaises(AlertInhibitionError):
            InhibitionRule([], [], equal_labels=[""])

    def test_rule_requires_alert_instances(self) -> None:
        rule = InhibitionRule([], [])
        with self.assertRaises(AlertInhibitionError):
            rule.matches({"alertname": "Down"}, target_alert())  # type: ignore[arg-type]

    def test_rule_serialization_roundtrip(self) -> None:
        rule = InhibitionRule(
            source_matchers=[("alertname", "=~", "Down.*")],
            target_matchers=[("service", "!=", "worker")],
            equal_labels=["service", "env"],
        )
        self.assertEqual(InhibitionRule.from_dict(rule.to_dict()), rule)

    def test_rule_from_dict_validation(self) -> None:
        with self.assertRaises(AlertInhibitionError):
            InhibitionRule.from_dict("bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertInhibitionError):
            InhibitionRule.from_dict({"source_matchers": "bad"})


class InhibitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inhibition = Inhibition(
            source_matchers=[("alertname", "Down")],
            target_matchers=[("alertname", "HighLatency")],
            equal_labels=["service"],
        )

    def test_inline_rule_inhibits_matching_target(self) -> None:
        self.assertTrue(self.inhibition.is_inhibited(target_alert(), [source_alert()]))

    def test_suppressed_alias(self) -> None:
        self.assertTrue(self.inhibition.suppressed(target_alert(), [source_alert()]))

    def test_non_matching_source_does_not_inhibit(self) -> None:
        other = make_alert({"alertname": "Other", "service": "api"})
        self.assertFalse(self.inhibition.is_inhibited(target_alert(), [other]))

    def test_resolved_target_is_not_inhibited(self) -> None:
        target = target_alert(status=AlertStatus.RESOLVED)
        self.assertFalse(self.inhibition.is_inhibited(target, [source_alert()]))

    def test_resolved_source_does_not_inhibit(self) -> None:
        source = source_alert(status=AlertStatus.RESOLVED)
        self.assertFalse(self.inhibition.is_inhibited(target_alert(), [source]))

    def test_acknowledged_source_with_opt_in(self) -> None:
        inhibition = Inhibition(
            source_matchers=[("alertname", "Down")],
            target_matchers=[("alertname", "HighLatency")],
            include_acknowledged=True,
        )
        acked = source_alert(status=AlertStatus.ACKNOWLEDGED)
        self.assertTrue(inhibition.is_inhibited(target_alert(), [acked]))

    def test_self_exclusion_default(self) -> None:
        rule = Inhibition(source_matchers=[], target_matchers=[])
        source = source_alert()
        self.assertFalse(rule.is_inhibited(source, [source]))
        self.assertFalse(rule.is_inhibited(source, [make_alert(dict(source.labels))]))

    def test_self_exclusion_can_be_disabled(self) -> None:
        rule = Inhibition(source_matchers=[], target_matchers=[])
        source = source_alert()
        self.assertTrue(rule.is_inhibited(source, [source], exclude_self=False))

    def test_inhibited_by_returns_matching_sources(self) -> None:
        first = source_alert("api")
        second = source_alert("worker")
        self.assertEqual(self.inhibition.inhibited_by(target_alert("api"), [first, second]), (first,))

    def test_matching_rules_returns_rules(self) -> None:
        rules = self.inhibition.matching_rules(source_alert(), target_alert())
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].equal_labels, ("service",))

    def test_rules_constructor_accepts_single_and_iterable(self) -> None:
        rule = InhibitionRule([("a", "1")], [("b", "2")])
        self.assertEqual(Inhibition(rule).rules, (rule,))
        self.assertEqual(Inhibition([rule]).rules, (rule,))
        self.assertEqual(Inhibition().rules, ())

    def test_add_remove_and_clear_rules(self) -> None:
        manager = Inhibition()
        rule = InhibitionRule([("a", "1")], [("b", "2")])
        manager.add_rule(rule)
        self.assertEqual(manager.rules, (rule,))
        self.assertTrue(manager.remove_rule(rule))
        self.assertFalse(manager.remove_rule(rule))
        manager.add_rule(rule)
        manager.clear()
        self.assertEqual(manager.rules, ())

    def test_invalid_rule_operations_are_rejected(self) -> None:
        with self.assertRaises(AlertInhibitionError):
            Inhibition("bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertInhibitionError):
            Inhibition([InhibitionRule([], [])], source_matchers=[])
        with self.assertRaises(AlertInhibitionError):
            Inhibition().add_rule("bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertInhibitionError):
            Inhibition().is_inhibited("bad", [])  # type: ignore[arg-type]
        with self.assertRaises(AlertInhibitionError):
            Inhibition().is_inhibited(target_alert(), "bad")  # type: ignore[arg-type]

    def test_filter_alerts_removes_inhibited_target(self) -> None:
        source = source_alert("api")
        target = target_alert("api")
        unrelated = target_alert("worker")
        filtered = self.inhibition.filter_alerts([source, target, unrelated])
        self.assertEqual(filtered, (source, unrelated))

    def test_aliases(self) -> None:
        self.assertIs(InhibitionManager, Inhibition)
        self.assertIs(Inhibitor, Inhibition)

    def test_empty_matchers_can_inhibit_all_active_alerts(self) -> None:
        rule = Inhibition(source_matchers=[], target_matchers=[])
        source = make_alert({"alertname": "Source"})
        target = make_alert({"alertname": "Target"})
        self.assertTrue(rule.is_inhibited(target, [source]))

    def test_clock_argument_is_accepted(self) -> None:
        inhibition = Inhibition(source_matchers=[], target_matchers=[], clock=lambda: T0)
        self.assertTrue(inhibition.is_inhibited(target_alert(), [source_alert()]))

    def test_invalid_matcher_raises_validation_error(self) -> None:
        with self.assertRaises(AlertValidationError):
            Inhibition(source_matchers=[("service", "[", "=~")], target_matchers=[])


if __name__ == "__main__":
    unittest.main()

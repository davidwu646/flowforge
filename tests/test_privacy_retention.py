"""Standard-library tests for privacy retention policies and evaluation."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.privacy import (
    InvalidPolicyError,
    PrivacyValidationError,
    RetentionAction,
    RetentionDecision,
    RetentionEngine,
    RetentionPolicy,
    RetentionRecord,
    UnknownCategoryError,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def policy(
    category: str = "email",
    max_age_days: int = 30,
    action: RetentionAction = RetentionAction.DELETE,
    *,
    legal_hold: bool = False,
    grace_period_days: int = 0,
    review_interval_days: int = 30,
) -> RetentionPolicy:
    return RetentionPolicy(
        category=category,
        max_age_days=max_age_days,
        action=action,
        legal_hold=legal_hold,
        grace_period_days=grace_period_days,
        review_interval_days=review_interval_days,
    )


class RetentionPolicyValidationTests(unittest.TestCase):
    def test_policy_defaults_and_attributes(self) -> None:
        item = policy()
        self.assertEqual(item.category, "email")
        self.assertEqual(item.max_age_days, 30)
        self.assertIs(item.action, RetentionAction.DELETE)
        self.assertFalse(item.legal_hold)
        self.assertEqual(item.grace_period_days, 0)
        self.assertEqual(item.review_interval_days, 30)

    def test_policy_coerces_action_string(self) -> None:
        item = RetentionPolicy("email", 30, "anonymize")  # type: ignore[arg-type]
        self.assertIs(item.action, RetentionAction.ANONYMIZE)

    def test_policy_rejects_negative_max_age(self) -> None:
        with self.assertRaises(InvalidPolicyError) as captured:
            policy(max_age_days=-1)
        self.assertEqual(captured.exception.field, "max_age_days")

    def test_policy_rejects_negative_grace_period(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(grace_period_days=-1)

    def test_policy_rejects_non_positive_review_interval(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(review_interval_days=0)
        with self.assertRaises(InvalidPolicyError):
            policy(review_interval_days=-5)

    def test_policy_rejects_empty_category(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(category="")
        with self.assertRaises(InvalidPolicyError):
            policy(category="   ")

    def test_policy_rejects_invalid_action(self) -> None:
        with self.assertRaises(InvalidPolicyError) as captured:
            RetentionPolicy("email", 30, "destroy")  # type: ignore[arg-type]
        self.assertEqual(captured.exception.field, "action")

    def test_policy_rejects_non_bool_legal_hold(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(legal_hold="yes")  # type: ignore[arg-type]

    def test_policy_rejects_bool_as_age(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(max_age_days=True)  # type: ignore[arg-type]

    def test_policy_rejects_non_int_age(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            policy(max_age_days="30")  # type: ignore[arg-type]

    def test_policy_expiry_and_grace_helpers(self) -> None:
        item = policy(max_age_days=10, grace_period_days=2)
        self.assertEqual(item.expires_at(T0), T0 + timedelta(days=10))
        self.assertEqual(item.grace_until(T0), T0 + timedelta(days=12))

    def test_policy_next_review_at_helper(self) -> None:
        item = policy(review_interval_days=7)
        self.assertEqual(item.next_review_at(T0), T0 + timedelta(days=7))

    def test_policy_to_dict_roundtrip(self) -> None:
        item = policy(
            "logs",
            7,
            RetentionAction.ARCHIVE,
            legal_hold=True,
            grace_period_days=3,
            review_interval_days=14,
        )
        restored = RetentionPolicy.from_dict(item.to_dict())
        self.assertEqual(restored, item)

    def test_policy_from_dict_missing_field(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            RetentionPolicy.from_dict({"category": "email", "max_age_days": 30})

    def test_policy_from_dict_not_mapping(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            RetentionPolicy.from_dict(["email", 30, "delete"])  # type: ignore[arg-type]

    def test_policy_from_dict_defaults_optional_fields(self) -> None:
        restored = RetentionPolicy.from_dict(
            {"category": "email", "max_age_days": 30, "action": "delete"}
        )
        self.assertFalse(restored.legal_hold)
        self.assertEqual(restored.grace_period_days, 0)
        self.assertEqual(restored.review_interval_days, 30)


class RetentionEngineRegistrationTests(unittest.TestCase):
    def test_engine_accepts_iterable(self) -> None:
        engine = RetentionEngine([policy("email"), policy("logs", 7, RetentionAction.ARCHIVE)])
        self.assertEqual(engine.categories, ("email", "logs"))
        self.assertEqual(len(engine.policies), 2)

    def test_engine_accepts_mapping(self) -> None:
        engine = RetentionEngine({"email": policy("email")})
        self.assertEqual(engine.get_policy("email").max_age_days, 30)

    def test_engine_accepts_single_policy(self) -> None:
        engine = RetentionEngine(policy("email"))
        self.assertEqual(engine.categories, ("email",))

    def test_engine_rejects_mismatched_mapping_key(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            RetentionEngine({"other": policy("email")})

    def test_engine_rejects_duplicate_policy(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            RetentionEngine([policy("email"), policy("email", 10)])

    def test_engine_rejects_non_policy_item(self) -> None:
        with self.assertRaises(InvalidPolicyError):
            RetentionEngine(["email"])  # type: ignore[list-item]

    def test_engine_rejects_non_callable_clock(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            RetentionEngine(clock="clock")  # type: ignore[arg-type]

    def test_engine_add_policy_and_get_policy(self) -> None:
        engine = RetentionEngine()
        added = engine.add_policy(policy("logs", 7, RetentionAction.ARCHIVE))
        self.assertIs(engine.get_policy("logs"), added)
        self.assertIs(engine.policy_for("logs"), added)

    def test_engine_add_duplicate_policy_raises(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(InvalidPolicyError):
            engine.add_policy(policy("email", 10))

    def test_engine_get_unknown_category_raises(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(UnknownCategoryError) as captured:
            engine.get_policy("logs")
        self.assertEqual(captured.exception.category, "logs")
        self.assertEqual(captured.exception.details["known_categories"], ["email"])

    def test_engine_replace_policies_atomic(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(InvalidPolicyError):
            engine.replace_policies([policy("logs"), policy("logs", 1)])
        self.assertEqual(engine.categories, ("email",))
        engine.replace_policies([policy("logs")])
        self.assertEqual(engine.categories, ("logs",))


class RetentionEvaluationTests(unittest.TestCase):
    def test_evaluate_within_retention(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        decisions = engine.evaluate([("r1", "email", T0, "subject-1")], T0 + timedelta(days=10))
        decision = decisions[0]
        self.assertFalse(decision.due)
        self.assertIsNone(decision.action)
        self.assertEqual(decision.reason, "within_retention")
        self.assertEqual(decision.next_review_at, T0 + timedelta(days=30))

    def test_evaluate_exactly_max_age_is_due(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        decision = engine.evaluate([("r1", "email", T0, "subject-1")], T0 + timedelta(days=30))[0]
        self.assertTrue(decision.due)
        self.assertTrue(decision.should_apply)
        self.assertIs(decision.action, RetentionAction.DELETE)
        self.assertEqual(decision.reason, "retention_expired")
        self.assertIsNone(decision.next_review_at)

    def test_evaluate_one_microsecond_before_max_age_not_due(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        now = T0 + timedelta(days=30) - timedelta(microseconds=1)
        decision = engine.evaluate([("r1", "email", T0, "subject-1")], now)[0]
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "within_retention")

    def test_evaluate_in_grace_period_not_due(self) -> None:
        engine = RetentionEngine([policy("logs", 7, RetentionAction.ARCHIVE, grace_period_days=3)])
        now = T0 + timedelta(days=8)
        decision = engine.evaluate([("r1", "logs", T0, "subject-1")], now)[0]
        self.assertFalse(decision.due)
        self.assertIsNone(decision.action)
        self.assertEqual(decision.reason, "in_grace_period")
        self.assertEqual(decision.next_review_at, T0 + timedelta(days=10))
        self.assertEqual(decision.grace_until, T0 + timedelta(days=10))

    def test_evaluate_exactly_grace_end_is_due(self) -> None:
        engine = RetentionEngine([policy("logs", 7, RetentionAction.ARCHIVE, grace_period_days=3)])
        decision = engine.evaluate([("r1", "logs", T0, "subject-1")], T0 + timedelta(days=10))[0]
        self.assertTrue(decision.due)
        self.assertIs(decision.action, RetentionAction.ARCHIVE)
        self.assertEqual(decision.reason, "retention_expired")

    def test_evaluate_one_microsecond_before_grace_end_not_due(self) -> None:
        engine = RetentionEngine([policy("logs", 7, RetentionAction.ARCHIVE, grace_period_days=3)])
        now = T0 + timedelta(days=10) - timedelta(microseconds=1)
        decision = engine.evaluate([("r1", "logs", T0, "subject-1")], now)[0]
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "in_grace_period")

    def test_evaluate_zero_grace_due_at_expiry(self) -> None:
        engine = RetentionEngine([policy("email", 5, grace_period_days=0)])
        decision = engine.evaluate([("r1", "email", T0, "subject-1")], T0 + timedelta(days=5))[0]
        self.assertTrue(decision.due)
        self.assertEqual(decision.reason, "retention_expired")

    def test_evaluate_zero_max_age_due_immediately(self) -> None:
        engine = RetentionEngine([policy("ephemeral", 0)])
        decision = engine.evaluate([("r1", "ephemeral", T0, "subject-1")], T0)[0]
        self.assertTrue(decision.due)
        self.assertEqual(decision.reason, "retention_expired")

    def test_evaluate_legal_hold_overrides_expiry(self) -> None:
        engine = RetentionEngine([policy("legal", 1, RetentionAction.DELETE, legal_hold=True)])
        now = T0 + timedelta(days=365)
        decision = engine.evaluate([("r1", "legal", T0, "subject-1")], now)[0]
        self.assertFalse(decision.due)
        self.assertIsNone(decision.action)
        self.assertTrue(decision.legal_hold)
        self.assertEqual(decision.reason, "legal_hold")
        self.assertEqual(decision.policy_action, RetentionAction.DELETE)

    def test_evaluate_legal_hold_review_time(self) -> None:
        engine = RetentionEngine([policy("legal", 1, legal_hold=True, review_interval_days=14)])
        now = T0 + timedelta(days=100)
        decision = engine.evaluate([("r1", "legal", T0, "subject-1")], now)[0]
        self.assertEqual(decision.next_review_at, now + timedelta(days=14))

    def test_evaluate_actions_are_mapped_from_policy(self) -> None:
        engine = RetentionEngine(
            [
                policy("a", 1, RetentionAction.DELETE),
                policy("b", 1, RetentionAction.ANONYMIZE),
                policy("c", 1, RetentionAction.ARCHIVE),
            ]
        )
        now = T0 + timedelta(days=2)
        decisions = engine.evaluate(
            [
                ("r1", "a", T0, "s1"),
                ("r2", "b", T0, "s2"),
                ("r3", "c", T0, "s3"),
            ],
            now,
        )
        self.assertEqual(
            [decision.action for decision in decisions],
            [RetentionAction.DELETE, RetentionAction.ANONYMIZE, RetentionAction.ARCHIVE],
        )

    def test_evaluate_multiple_records_preserves_order(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        decisions = engine.evaluate(
            [
                ("r2", "email", T0, "subject-2"),
                ("r1", "email", T0, "subject-1"),
            ],
            T0,
        )
        self.assertEqual([decision.record_id for decision in decisions], ["r2", "r1"])

    def test_evaluate_accepts_retention_record_instances(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        record = RetentionRecord("r1", "email", T0, "subject-1")
        decision = engine.evaluate([record], T0)[0]
        self.assertEqual(decision.record_id, "r1")
        self.assertEqual(decision.subject_id, "subject-1")

    def test_evaluate_accepts_mixed_tuple_and_record(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        decisions = engine.evaluate(
            [
                ("r1", "email", T0, "subject-1"),
                RetentionRecord("r2", "email", T0, "subject-2"),
            ],
            T0,
        )
        self.assertEqual([decision.record_id for decision in decisions], ["r1", "r2"])

    def test_evaluate_unknown_category_raises(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(UnknownCategoryError) as captured:
            engine.evaluate([("r1", "logs", T0, "subject-1")], T0)
        self.assertEqual(captured.exception.category, "logs")
        self.assertEqual(captured.exception.record_id, "r1")

    def test_evaluate_rejects_wrong_tuple_length(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([("r1", "email", T0)], T0)

    def test_evaluate_rejects_non_record_item(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([object()], T0)

    def test_evaluate_rejects_non_iterable_records(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate(None, T0)  # type: ignore[arg-type]

    def test_evaluate_empty_records(self) -> None:
        engine = RetentionEngine([policy("email")])
        self.assertEqual(engine.evaluate([], T0), [])

    def test_evaluate_uses_injected_clock_when_now_omitted(self) -> None:
        clock = FakeClock(T0 + timedelta(days=30))
        engine = RetentionEngine([policy("email", 30)], clock=clock)
        decision = engine.evaluate([("r1", "email", T0, "subject-1")])[0]
        self.assertTrue(decision.due)

    def test_evaluate_explicit_now_overrides_clock(self) -> None:
        clock = FakeClock(T0 + timedelta(days=30))
        engine = RetentionEngine([policy("email", 30)], clock=clock)
        decision = engine.evaluate([("r1", "email", T0, "subject-1")], T0)[0]
        self.assertFalse(decision.due)

    def test_evaluate_validates_now_type(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([], "now")  # type: ignore[arg-type]

    def test_evaluate_naive_created_at_and_now_assumed_utc(self) -> None:
        engine = RetentionEngine([policy("email", 30)])
        naive_created = T0.replace(tzinfo=None)
        naive_now = (T0 + timedelta(days=30)).replace(tzinfo=None)
        decision = engine.evaluate([("r1", "email", naive_created, "subject-1")], naive_now)[0]
        self.assertEqual(decision.created_at.tzinfo, UTC)
        self.assertTrue(decision.due)

    def test_evaluate_validates_record_fields(self) -> None:
        engine = RetentionEngine([policy("email")])
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([("", "email", T0, "subject-1")], T0)
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([("r1", "email", "not-a-date", "subject-1")], T0)
        with self.assertRaises(PrivacyValidationError):
            engine.evaluate([("r1", "email", T0, "")], T0)

    def test_retention_record_normalizes_created_at(self) -> None:
        record = RetentionRecord("r1", "email", T0.replace(tzinfo=None), "subject-1")
        self.assertEqual(record.created_at.tzinfo, UTC)

    def test_decision_to_dict_and_properties(self) -> None:
        engine = RetentionEngine([policy("logs", 7, RetentionAction.ARCHIVE, grace_period_days=3)])
        decision = engine.evaluate([("r1", "logs", T0, "subject-1")], T0 + timedelta(days=10))[0]
        self.assertIsInstance(decision, RetentionDecision)
        self.assertTrue(decision.is_due)
        payload = decision.to_dict()
        self.assertEqual(payload["action"], "archive")
        self.assertEqual(payload["policy_action"], "archive")
        self.assertTrue(payload["due"])
        self.assertEqual(payload["reason"], "retention_expired")
        self.assertIsNone(payload["next_review_at"])
        self.assertEqual(payload["created_at"], "2026-01-01T12:00:00.000000+00:00")


if __name__ == "__main__":
    unittest.main()

"""Unittest coverage for feature flag evaluation semantics and safety."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge.feature_flags import (
    EvaluationContext,
    EvaluationError,
    EvaluationReason,
    Flag,
    FlagEvaluator,
    InvalidRuleError,
    Rollout,
    RuleOperator,
    TargetingRule,
    Variant,
    bucket_for,
    coerce_context,
    effective_salt,
    resolve_attribute,
)

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
KEY = "checkout.flag"


def make_flag(**overrides: object) -> Flag:
    values: dict[str, object] = {
        "key": KEY,
        "variants": (Variant("off", False), Variant("on", True)),
        "default_variant": "off",
        "rules": (),
        "rollout": None,
        "enabled": True,
        "created_at": T0,
        "updated_at": T0,
    }
    values.update(overrides)
    return Flag(**values)  # type: ignore[arg-type]


def make_rule(
    attribute: str,
    operator: RuleOperator | str,
    values: object = (),
    variant: str = "on",
) -> TargetingRule:
    if isinstance(values, (str, bytes, bytearray)):
        raise TypeError("values must be a tuple")
    return TargetingRule(attribute, operator, tuple(values), variant)  # type: ignore[arg-type]


def evaluate_rule(
    rule: TargetingRule,
    attributes: dict[str, object] | None = None,
    *,
    flag: Flag | None = None,
) -> object:
    active = flag if flag is not None else make_flag(rules=(rule,))
    return FlagEvaluator().evaluate(
        active,
        EvaluationContext(attributes or {}),
    )


class PrecedenceAndReasonTests(unittest.TestCase):
    def test_missing_flag_returns_not_found_reason(self) -> None:
        result = FlagEvaluator().evaluate(None, flag_key="checkout.missing")
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)
        self.assertEqual(result.flag_key, "checkout.missing")
        self.assertIsNone(result.variant)
        self.assertIsNone(result.value)

    def test_missing_flag_without_key_uses_unknown(self) -> None:
        result = FlagEvaluator().evaluate(None)
        self.assertEqual(result.flag_key, "unknown")
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)

    def test_missing_flag_with_invalid_key_raises_evaluation_error(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            FlagEvaluator().evaluate(None, flag_key="Bad Key")
        self.assertEqual(caught.exception.reason, "invalid_missing_flag_key")

    def test_disabled_flag_returns_default_and_flag_disabled_reason(self) -> None:
        flag = make_flag(enabled=False)
        result = FlagEvaluator().evaluate(flag, {"user_id": "u1"})
        self.assertIs(result.reason, EvaluationReason.FLAG_DISABLED)
        self.assertEqual(result.variant, "off")
        self.assertEqual(result.value, False)
        self.assertIsNone(result.rule_index)

    def test_disabled_flag_ignores_matching_rules(self) -> None:
        flag = make_flag(
            enabled=False,
            rules=(make_rule("user.plan", "eq", ("pro",)),),
        )
        result = FlagEvaluator().evaluate(flag, {"user": {"plan": "pro"}})
        self.assertIs(result.reason, EvaluationReason.FLAG_DISABLED)
        self.assertEqual(result.variant, "off")

    def test_disabled_flag_ignores_rollout(self) -> None:
        flag = make_flag(enabled=False, rollout=Rollout(100, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "u1"})
        self.assertIs(result.reason, EvaluationReason.FLAG_DISABLED)
        self.assertIsNone(result.bucket)

    def test_disabled_flag_uses_custom_default_variant(self) -> None:
        flag = make_flag(
            enabled=False,
            variants=(Variant("off", False), Variant("on", True), Variant("canary", "c")),
            default_variant="canary",
        )
        result = FlagEvaluator().evaluate(flag, {})
        self.assertEqual(result.variant, "canary")
        self.assertEqual(result.value, "c")

    def test_rule_match_returns_variant_index_and_reason(self) -> None:
        flag = make_flag(
            rules=(
                make_rule("user.plan", "eq", ("pro",)),
                make_rule("user.plan", "eq", ("pro",)),
            )
        )
        result = FlagEvaluator().evaluate(flag, {"user": {"plan": "pro"}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)
        self.assertEqual(result.rule_index, 0)
        self.assertEqual(result.variant, "on")
        self.assertIs(result.value, True)
        self.assertIsNone(result.bucket)

    def test_first_matching_rule_wins(self) -> None:
        flag = make_flag(
            variants=(Variant("off", False), Variant("first", 1), Variant("second", 2)),
            default_variant="off",
            rules=(
                make_rule("user.plan", "eq", ("pro",), "first"),
                make_rule("user.country", "eq", ("US",), "second"),
            ),
        )
        result = FlagEvaluator().evaluate(flag, {"user": {"plan": "pro", "country": "US"}})
        self.assertEqual(result.variant, "first")
        self.assertEqual(result.rule_index, 0)

    def test_later_rule_matches_when_earlier_does_not(self) -> None:
        flag = make_flag(
            variants=(Variant("off", False), Variant("first", 1), Variant("second", 2)),
            default_variant="off",
            rules=(
                make_rule("user.plan", "eq", ("pro",), "first"),
                make_rule("user.country", "eq", ("US",), "second"),
            ),
        )
        result = FlagEvaluator().evaluate(flag, {"user": {"plan": "free", "country": "US"}})
        self.assertEqual(result.variant, "second")
        self.assertEqual(result.rule_index, 1)

    def test_no_rule_or_rollout_returns_default_reason(self) -> None:
        result = FlagEvaluator().evaluate(make_flag(), {"user_id": "u1"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        self.assertEqual(result.variant, "off")
        self.assertIsNone(result.rule_index)
        self.assertIsNone(result.bucket)

    def test_rule_match_takes_precedence_over_rollout(self) -> None:
        flag = make_flag(
            variants=(Variant("off", False), Variant("rule", "r"), Variant("rolled", "x")),
            default_variant="off",
            rules=(make_rule("user.plan", "eq", ("pro",), "rule"),),
            rollout=Rollout(100, "rolled"),
        )
        result = FlagEvaluator().evaluate(flag, {"user": {"plan": "pro"}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)
        self.assertEqual(result.variant, "rule")

    def test_evaluate_rejects_non_flag_object(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            FlagEvaluator().evaluate("not-a-flag")  # type: ignore[arg-type]
        self.assertEqual(caught.exception.reason, "invalid_flag")

    def test_default_variant_value_can_be_null(self) -> None:
        flag = make_flag(
            variants=(Variant("off", None), Variant("on", True)),
            default_variant="off",
        )
        result = FlagEvaluator().evaluate(flag, {})
        self.assertIsNone(result.value)
        self.assertEqual(result.variant, "off")


class EqualityOperatorTests(unittest.TestCase):
    def test_eq_matches_string(self) -> None:
        result = evaluate_rule(make_rule("plan", "eq", ("pro",)), {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_matches_number(self) -> None:
        result = evaluate_rule(make_rule("age", "eq", (42,)), {"age": 42})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_matches_float_and_int(self) -> None:
        result = evaluate_rule(make_rule("score", "eq", (1.0,)), {"score": 1})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_matches_numeric_string_to_number(self) -> None:
        result = evaluate_rule(make_rule("age", "eq", ("42",)), {"age": 42})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_matches_number_to_numeric_string(self) -> None:
        result = evaluate_rule(make_rule("age", "eq", (42,)), {"age": "42"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_matches_none(self) -> None:
        result = evaluate_rule(make_rule("deleted_at", "eq", (None,)), {"deleted_at": None})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_eq_rejects_different_string(self) -> None:
        result = evaluate_rule(make_rule("plan", "eq", ("pro",)), {"plan": "free"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_eq_rejects_bool_vs_int(self) -> None:
        result = evaluate_rule(make_rule("flag", "eq", (1,)), {"flag": True})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_eq_rejects_none_vs_false(self) -> None:
        result = evaluate_rule(make_rule("flag", "eq", (None,)), {"flag": False})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_eq_missing_attribute_does_not_match(self) -> None:
        result = evaluate_rule(make_rule("plan", "eq", ("pro",)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_eq_non_numeric_string_not_coerced(self) -> None:
        result = evaluate_rule(make_rule("age", "eq", (42,)), {"age": "forty-two"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_neq_matches_different_value(self) -> None:
        result = evaluate_rule(make_rule("plan", "neq", ("pro",)), {"plan": "free"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_neq_rejects_equal_value(self) -> None:
        result = evaluate_rule(make_rule("plan", "neq", ("pro",)), {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_neq_matches_bool_vs_int(self) -> None:
        result = evaluate_rule(make_rule("flag", "neq", (1,)), {"flag": True})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_neq_missing_attribute_does_not_match(self) -> None:
        result = evaluate_rule(make_rule("plan", "neq", ("pro",)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_neq_numeric_string_coercion_compares_equal(self) -> None:
        result = evaluate_rule(make_rule("age", "neq", (42,)), {"age": "42.0"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class MembershipOperatorTests(unittest.TestCase):
    def test_in_matches_string_member(self) -> None:
        result = evaluate_rule(make_rule("country", "in", ("US", "CA")), {"country": "CA"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_in_matches_numeric_coercion(self) -> None:
        result = evaluate_rule(make_rule("tier", "in", ("1", "2")), {"tier": 2})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_in_rejects_non_member(self) -> None:
        result = evaluate_rule(make_rule("country", "in", ("US", "CA")), {"country": "DE"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_in_missing_attribute_does_not_match(self) -> None:
        result = evaluate_rule(make_rule("country", "in", ("US", "CA")), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_not_in_matches_absent_member(self) -> None:
        result = evaluate_rule(make_rule("country", "not_in", ("US", "CA")), {"country": "DE"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_not_in_rejects_present_member(self) -> None:
        result = evaluate_rule(make_rule("country", "not_in", ("US", "CA")), {"country": "US"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_not_in_missing_attribute_does_not_match(self) -> None:
        result = evaluate_rule(make_rule("country", "not_in", ("US", "CA")), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_not_in_bool_vs_int_is_not_equal(self) -> None:
        result = evaluate_rule(make_rule("flag", "not_in", (1, 2)), {"flag": True})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)


class ContainsOperatorTests(unittest.TestCase):
    def test_contains_string_substring(self) -> None:
        result = evaluate_rule(make_rule("email", "contains", ("@example.com",)), {"email": "a@example.com"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_contains_string_non_substring(self) -> None:
        result = evaluate_rule(make_rule("email", "contains", ("@example.com",)), {"email": "a@other.org"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_contains_string_requires_string_needle(self) -> None:
        result = evaluate_rule(make_rule("email", "contains", (42,)), {"email": "user42@example.com"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_contains_mapping_key(self) -> None:
        result = evaluate_rule(make_rule("profile", "contains", ("beta",)), {"profile": {"beta": True}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_contains_mapping_missing_key(self) -> None:
        result = evaluate_rule(make_rule("profile", "contains", ("beta",)), {"profile": {"alpha": True}})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_contains_list_item(self) -> None:
        result = evaluate_rule(make_rule("roles", "contains", ("admin",)), {"roles": ["user", "admin"]})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_contains_list_numeric_coercion(self) -> None:
        result = evaluate_rule(make_rule("ids", "contains", (2,)), {"ids": ["1", "2"]})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_contains_list_missing_item(self) -> None:
        result = evaluate_rule(make_rule("roles", "contains", ("admin",)), {"roles": ["user"]})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_contains_frozenset_item(self) -> None:
        result = evaluate_rule(make_rule("roles", "contains", ("admin",)), {"roles": {"admin", "user"}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_contains_scalar_actual_returns_false(self) -> None:
        result = evaluate_rule(make_rule("count", "contains", (1,)), {"count": 123})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_contains_missing_attribute_returns_false(self) -> None:
        result = evaluate_rule(make_rule("roles", "contains", ("admin",)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class OrderingOperatorTests(unittest.TestCase):
    def test_gt_numbers(self) -> None:
        self.assertIs(evaluate_rule(make_rule("age", "gt", (18,)), {"age": 21}).reason, EvaluationReason.RULE_MATCH)
        self.assertIs(evaluate_rule(make_rule("age", "gt", (18,)), {"age": 18}).reason, EvaluationReason.DEFAULT)

    def test_gte_numbers(self) -> None:
        self.assertIs(evaluate_rule(make_rule("age", "gte", (18,)), {"age": 18}).reason, EvaluationReason.RULE_MATCH)
        self.assertIs(evaluate_rule(make_rule("age", "gte", (18,)), {"age": 17}).reason, EvaluationReason.DEFAULT)

    def test_lt_numbers(self) -> None:
        self.assertIs(evaluate_rule(make_rule("age", "lt", (18,)), {"age": 17}).reason, EvaluationReason.RULE_MATCH)
        self.assertIs(evaluate_rule(make_rule("age", "lt", (18,)), {"age": 18}).reason, EvaluationReason.DEFAULT)

    def test_lte_numbers(self) -> None:
        self.assertIs(evaluate_rule(make_rule("age", "lte", (18,)), {"age": 18}).reason, EvaluationReason.RULE_MATCH)
        self.assertIs(evaluate_rule(make_rule("age", "lte", (18,)), {"age": 19}).reason, EvaluationReason.DEFAULT)

    def test_gt_numeric_strings_compare_numerically(self) -> None:
        result = evaluate_rule(make_rule("version", "gt", ("9",)), {"version": "10"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_lt_numeric_strings_compare_numerically(self) -> None:
        result = evaluate_rule(make_rule("version", "lt", ("10",)), {"version": "9"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_gte_mixed_number_and_string(self) -> None:
        result = evaluate_rule(make_rule("score", "gte", ("10",)), {"score": 10})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_lte_string_actual_and_number_expected(self) -> None:
        result = evaluate_rule(make_rule("score", "lte", (10,)), {"score": "9.5"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_ordering_non_numeric_strings_is_lexicographic(self) -> None:
        self.assertIs(evaluate_rule(make_rule("name", "gt", ("b",)), {"name": "c"}).reason, EvaluationReason.RULE_MATCH)
        self.assertIs(evaluate_rule(make_rule("name", "lt", ("b",)), {"name": "a"}).reason, EvaluationReason.RULE_MATCH)

    def test_ordering_bool_is_not_comparable(self) -> None:
        result = evaluate_rule(make_rule("flag", "gt", (0,)), {"flag": True})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_ordering_none_is_not_comparable(self) -> None:
        result = evaluate_rule(make_rule("age", "gte", (0,)), {"age": None})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_ordering_missing_attribute_is_false(self) -> None:
        result = evaluate_rule(make_rule("age", "gt", (0,)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_ordering_non_numeric_string_vs_number_is_false(self) -> None:
        result = evaluate_rule(make_rule("age", "gt", (0,)), {"age": "many"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class ExistsOperatorTests(unittest.TestCase):
    def test_exists_true_matches_present_attribute(self) -> None:
        result = evaluate_rule(make_rule("user.plan", "exists", ()), {"user": {"plan": "pro"}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_exists_true_matches_present_none_value(self) -> None:
        result = evaluate_rule(make_rule("user.plan", "exists", ()), {"user": {"plan": None}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_exists_true_rejects_missing_attribute(self) -> None:
        result = evaluate_rule(make_rule("user.plan", "exists", ()), {"user": {}})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_exists_false_matches_missing_attribute(self) -> None:
        result = evaluate_rule(make_rule("user.plan", "exists", (False,)), {"user": {}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_exists_false_rejects_present_attribute(self) -> None:
        result = evaluate_rule(make_rule("user.plan", "exists", (False,)), {"user": {"plan": "pro"}})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class RegexOperatorTests(unittest.TestCase):
    def test_regex_search_matches_substring(self) -> None:
        result = evaluate_rule(make_rule("email", "regex", (r"@example\.com$",)), {"email": "a@example.com"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_regex_no_match(self) -> None:
        result = evaluate_rule(make_rule("email", "regex", (r"@example\.com$",)), {"email": "a@other.org"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_regex_non_string_subject_returns_false(self) -> None:
        result = evaluate_rule(make_rule("email", "regex", (r"123",)), {"email": 123})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_regex_missing_subject_returns_false(self) -> None:
        result = evaluate_rule(make_rule("email", "regex", (r"123",)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_regex_anchored_vs_search(self) -> None:
        anchored = make_rule("code", "regex", (r"^AB[0-9]+$",))
        self.assertIs(evaluate_rule(anchored, {"code": "xAB12"}).reason, EvaluationReason.DEFAULT)
        self.assertIs(evaluate_rule(anchored, {"code": "AB12"}).reason, EvaluationReason.RULE_MATCH)

    def test_regex_long_subject_is_rejected_safely(self) -> None:
        result = evaluate_rule(make_rule("text", "regex", (r"a+",)), {"text": "a" * 100_001})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_regex_pattern_length_validation(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "regex", ("a" * 257,))
        self.assertEqual(caught.exception.reason, "regex_too_long")

    def test_regex_catastrophic_nested_quantifier_rejected(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "regex", ("(a+)+",))
        self.assertEqual(caught.exception.reason, "unsafe_regex")

    def test_regex_catastrophic_alternation_rejected(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "regex", ("(a|aa)+",))
        self.assertEqual(caught.exception.reason, "unsafe_regex")

    def test_regex_backreference_rejected(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "regex", (r"(a)\1",))
        self.assertEqual(caught.exception.reason, "unsafe_regex")

    def test_regex_invalid_syntax_rejected(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "regex", ("[",))
        self.assertEqual(caught.exception.reason, "invalid_regex")


class SemverOperatorTests(unittest.TestCase):
    def test_semver_gte_greater_version_matches(self) -> None:
        result = evaluate_rule(make_rule("app.version", "semver_gte", ("1.2.0",)), {"app": {"version": "1.3.0"}})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_semver_gte_equal_version_matches(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.2.3",)), {"version": "1.2.3"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_semver_gte_lower_version_does_not_match(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.2.3",)), {"version": "1.2.2"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_release_beats_prerelease(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.2.3-rc.1",)), {"version": "1.2.3"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_semver_gte_prerelease_below_release(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.2.3",)), {"version": "1.2.3-rc.1"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_numeric_prerelease_order(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0-beta.10",)), {"version": "1.0.0-beta.2"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_alpha_prerelease_order(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0-beta",)), {"version": "1.0.0-alpha"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_shorter_prerelease_is_lower(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0-alpha.1",)), {"version": "1.0.0-alpha"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_ignores_build_metadata(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.2.3+abc",)), {"version": "1.2.3+xyz"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_semver_gte_accepts_v_prefix(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("v1.2.3",)), {"version": "v1.2.4"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_semver_gte_invalid_actual_returns_false(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0",)), {"version": "not-a-version"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_non_string_actual_returns_false(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0",)), {"version": 123})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_gte_missing_actual_returns_false(self) -> None:
        result = evaluate_rule(make_rule("version", "semver_gte", ("1.0.0",)), {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_semver_rule_rejects_invalid_target(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("version", "semver_gte", ("1.2",))
        self.assertEqual(caught.exception.reason, "invalid_semver")


class AttributeResolutionTests(unittest.TestCase):
    def test_nested_dot_path_resolves_mapping(self) -> None:
        context = EvaluationContext({"user": {"profile": {"country": "US"}}})
        self.assertEqual(resolve_attribute(context, "user.profile.country"), "US")

    def test_exact_key_with_dots_takes_precedence(self) -> None:
        context = EvaluationContext({"user.country": "US", "user": {"country": "DE"}})
        self.assertEqual(resolve_attribute(context, "user.country"), "US")

    def test_attributes_prefix_is_stripped(self) -> None:
        context = EvaluationContext({"user": {"country": "CA"}})
        self.assertEqual(resolve_attribute(context, "attributes.user.country"), "CA")

    def test_user_id_fallback(self) -> None:
        context = EvaluationContext({}, user_id="u-1")
        self.assertEqual(resolve_attribute(context, "user_id"), "u-1")

    def test_tenant_id_fallback(self) -> None:
        context = EvaluationContext({}, tenant_id="t-1")
        self.assertEqual(resolve_attribute(context, "tenant_id"), "t-1")

    def test_explicit_attribute_overrides_user_id_fallback(self) -> None:
        context = EvaluationContext({"user_id": "explicit"}, user_id="fallback")
        self.assertEqual(resolve_attribute(context, "user_id"), "explicit")

    def test_nested_path_with_missing_intermediate_does_not_match_rule(self) -> None:
        result = evaluate_rule(
            make_rule("user.profile.country", "eq", ("US",)),
            {"user": {}},
        )
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_nested_non_mapping_intermediate_does_not_match_rule(self) -> None:
        result = evaluate_rule(
            make_rule("user.profile.country", "eq", ("US",)),
            {"user": "not-a-mapping"},
        )
        self.assertIs(result.reason, EvaluationReason.DEFAULT)

    def test_nested_list_is_not_traversed_by_dot_path(self) -> None:
        result = evaluate_rule(
            make_rule("items.length", "eq", (1,)),
            {"items": ["a"]},
        )
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class ContextCoercionTests(unittest.TestCase):
    def test_coerce_none_returns_empty_context(self) -> None:
        context = coerce_context(None)
        self.assertIsInstance(context, EvaluationContext)
        self.assertEqual(dict(context.attributes), {})

    def test_coerce_mapping_returns_context_with_attributes(self) -> None:
        context = coerce_context({"plan": "pro"})
        self.assertIsInstance(context, EvaluationContext)
        self.assertEqual(context.attributes["plan"], "pro")

    def test_coerce_existing_context_is_returned(self) -> None:
        original = EvaluationContext({"plan": "pro"})
        self.assertIs(coerce_context(original), original)

    def test_coerce_invalid_context_raises_evaluation_error(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            coerce_context(["not", "a", "mapping"])
        self.assertEqual(caught.exception.reason, "invalid_context")

    def test_evaluate_accepts_plain_mapping_context(self) -> None:
        flag = make_flag(rules=(make_rule("plan", "eq", ("pro",)),))
        result = FlagEvaluator().evaluate(flag, {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)

    def test_evaluate_accepts_none_context(self) -> None:
        result = FlagEvaluator().evaluate(make_flag(), None)
        self.assertIs(result.reason, EvaluationReason.DEFAULT)


class RolloutEvaluationTests(unittest.TestCase):
    def _user_with_bucket(self, *, below: int, above: int) -> tuple[str, int, str, int]:
        lower = upper = None
        for index in range(20_000):
            value = f"user-{index}"
            bucket = bucket_for(KEY, value)
            if lower is None and bucket < below:
                lower = (value, bucket)
            if upper is None and bucket >= above:
                upper = (value, bucket)
            if lower and upper:
                return lower[0], lower[1], upper[0], upper[1]
        raise AssertionError("could not find buckets")

    def test_zero_percent_returns_default_with_bucket(self) -> None:
        flag = make_flag(rollout=Rollout(0, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "user-1"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        self.assertEqual(result.variant, "off")
        self.assertEqual(result.bucket, bucket_for(KEY, "user-1"))

    def test_hundred_percent_returns_rollout_variant(self) -> None:
        flag = make_flag(rollout=Rollout(100, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "user-1"})
        self.assertIs(result.reason, EvaluationReason.ROLLOUT)
        self.assertEqual(result.variant, "on")
        self.assertIs(result.value, True)

    def test_fifty_percent_boundary_below_threshold(self) -> None:
        low_user, low_bucket, _, _ = self._user_with_bucket(below=5000, above=5000)
        flag = make_flag(rollout=Rollout(50, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": low_user})
        self.assertEqual(result.bucket, low_bucket)
        self.assertIs(result.reason, EvaluationReason.ROLLOUT)

    def test_fifty_percent_boundary_at_or_above_threshold(self) -> None:
        _, _, high_user, high_bucket = self._user_with_bucket(below=5000, above=5000)
        flag = make_flag(rollout=Rollout(50, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": high_user})
        self.assertEqual(result.bucket, high_bucket)
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        self.assertEqual(result.variant, "off")

    def test_rollout_missing_bucketing_attribute_returns_default_without_bucket(self) -> None:
        flag = make_flag(rollout=Rollout(100, "on", attribute="account.id"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "u1"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        self.assertIsNone(result.bucket)

    def test_rollout_uses_configured_bucketing_attribute(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on", attribute="account.id"))
        context = {"account": {"id": "acct-1"}}
        result = FlagEvaluator().evaluate(flag, context)
        expected = bucket_for(KEY, "acct-1")
        self.assertEqual(result.bucket, expected)
        self.assertIs(
            result.reason,
            EvaluationReason.ROLLOUT if expected < 5000 else EvaluationReason.DEFAULT,
        )

    def test_rollout_uses_user_id_context_fallback(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on"))
        result = FlagEvaluator().evaluate(flag, EvaluationContext(user_id="u-42"))
        self.assertEqual(result.bucket, bucket_for(KEY, "u-42"))

    def test_rollout_uses_flag_and_rollout_salt_combination(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on", salt="rollout-salt"), salt="flag-salt")
        result = FlagEvaluator().evaluate(flag, {"user_id": "u-1"})
        salt = effective_salt("flag-salt", "rollout-salt")
        self.assertEqual(result.bucket, bucket_for(KEY, "u-1", salt=salt))

    def test_rollout_uses_rollout_salt_only(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on", salt="rollout-salt"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "u-1"})
        self.assertEqual(result.bucket, bucket_for(KEY, "u-1", salt="rollout-salt"))

    def test_rollout_bucket_deterministic_across_calls(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on"))
        evaluator = FlagEvaluator()
        first = evaluator.evaluate(flag, {"user_id": "stable-user"})
        second = evaluator.evaluate(flag, {"user_id": "stable-user"})
        self.assertEqual(first.bucket, second.bucket)
        self.assertIs(first.reason, second.reason)

    def test_rollout_percentage_monotonic_for_single_subject(self) -> None:
        evaluator = FlagEvaluator()
        subject = "monotonic-user"
        seen_rollout = False
        for percentage in range(0, 101):
            flag = make_flag(rollout=Rollout(percentage, "on"))
            result = evaluator.evaluate(flag, {"user_id": subject})
            if result.reason is EvaluationReason.ROLLOUT:
                seen_rollout = True
            else:
                self.assertFalse(seen_rollout, f"left rollout at {percentage}%")
        self.assertTrue(seen_rollout)

    def test_rollout_uses_rollout_variant_value(self) -> None:
        flag = make_flag(
            variants=(Variant("off", "default"), Variant("rolled", "special")),
            default_variant="off",
            rollout=Rollout(100, "rolled"),
        )
        result = FlagEvaluator().evaluate(flag, {"user_id": "u1"})
        self.assertEqual(result.variant, "rolled")
        self.assertEqual(result.value, "special")

    def test_rollout_bucket_in_valid_range(self) -> None:
        flag = make_flag(rollout=Rollout(50, "on"))
        for index in range(50):
            result = FlagEvaluator().evaluate(flag, {"user_id": f"u{index}"})
            self.assertIsNotNone(result.bucket)
            self.assertGreaterEqual(result.bucket, 0)  # type: ignore[arg-type]
            self.assertLessEqual(result.bucket, 9999)  # type: ignore[arg-type]

    def test_rollout_default_reason_keeps_bucket(self) -> None:
        flag = make_flag(rollout=Rollout(0, "on"))
        result = FlagEvaluator().evaluate(flag, {"user_id": "bucket-user"})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        self.assertIsNotNone(result.bucket)


class EvaluateAllTests(unittest.TestCase):
    def test_evaluate_all_iterable_returns_results_by_key(self) -> None:
        flags = [make_flag(key="a.flag"), make_flag(key="b.flag")]
        results = FlagEvaluator().evaluate_all(flags, {})
        self.assertEqual(set(results), {"a.flag", "b.flag"})
        self.assertEqual(results["a.flag"].variant, "off")

    def test_evaluate_all_mapping_returns_results_by_key(self) -> None:
        flags = {"b.flag": make_flag(key="b.flag"), "a.flag": make_flag(key="a.flag")}
        results = FlagEvaluator().evaluate_all(flags, {})
        self.assertEqual(list(results), ["a.flag", "b.flag"])

    def test_evaluate_all_mapping_with_none_returns_not_found(self) -> None:
        results = FlagEvaluator().evaluate_all({"missing.flag": None}, {})
        self.assertIs(results["missing.flag"].reason, EvaluationReason.FLAG_NOT_FOUND)

    def test_evaluate_all_empty_iterable(self) -> None:
        self.assertEqual(FlagEvaluator().evaluate_all([], {}), {})

    def test_evaluate_all_empty_mapping(self) -> None:
        self.assertEqual(FlagEvaluator().evaluate_all({}, {}), {})

    def test_evaluate_all_applies_per_flag_precedence(self) -> None:
        flags = [
            make_flag(key="a.flag", enabled=False),
            make_flag(key="b.flag", rules=(make_rule("plan", "eq", ("pro",)),)),
            make_flag(key="c.flag"),
        ]
        results = FlagEvaluator().evaluate_all(flags, {"plan": "pro"})
        self.assertIs(results["a.flag"].reason, EvaluationReason.FLAG_DISABLED)
        self.assertIs(results["b.flag"].reason, EvaluationReason.RULE_MATCH)
        self.assertIs(results["c.flag"].reason, EvaluationReason.DEFAULT)

    def test_evaluate_all_accepts_plain_mapping_context(self) -> None:
        flags = [make_flag(rules=(make_rule("plan", "eq", ("pro",)),))]
        results = FlagEvaluator().evaluate_all(flags, {"plan": "pro"})
        self.assertIs(results[KEY].reason, EvaluationReason.RULE_MATCH)

    def test_evaluate_all_rejects_non_iterable(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            FlagEvaluator().evaluate_all(42, {})  # type: ignore[arg-type]
        self.assertEqual(caught.exception.reason, "invalid_flags")

    def test_evaluate_all_rejects_non_flag_item(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            FlagEvaluator().evaluate_all(["not-a-flag"], {})  # type: ignore[list-item]
        self.assertEqual(caught.exception.reason, "invalid_flag")

    def test_evaluate_all_rejects_invalid_mapping_key_for_missing_flag(self) -> None:
        with self.assertRaises(EvaluationError) as caught:
            FlagEvaluator().evaluate_all({"Bad Key": None}, {})
        self.assertEqual(caught.exception.reason, "invalid_missing_flag_key")


class EvaluationErrorHandlingTests(unittest.TestCase):
    def test_regex_evaluation_error_includes_rule_index(self) -> None:
        rule = make_rule("text", "regex", (r"^[a-z]+$",))
        flag = make_flag(rules=(rule,))
        evaluator = FlagEvaluator()
        import re
        from flowforge.feature_flags import evaluator as evaluator_module

        original_compile = evaluator_module.re.compile

        def raising_compile(*args: object, **kwargs: object) -> object:
            raise re.error("boom")

        evaluator_module.re.compile = raising_compile  # type: ignore[assignment]
        try:
            with self.assertRaises(EvaluationError) as caught:
                evaluator.evaluate(flag, {"text": "abc"})
        finally:
            evaluator_module.re.compile = original_compile  # type: ignore[assignment]
        self.assertEqual(caught.exception.reason, "invalid_regex")
        self.assertEqual(caught.exception.details["rule_index"], 0)

    def test_unknown_operator_is_rejected_at_rule_construction(self) -> None:
        with self.assertRaises(InvalidRuleError) as caught:
            make_rule("text", "unsupported", ("x",))
        self.assertEqual(caught.exception.reason, "invalid_operator")


if __name__ == "__main__":
    unittest.main()

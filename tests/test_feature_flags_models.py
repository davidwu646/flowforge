"""Unittest coverage for feature flag validation and immutable models."""

from __future__ import annotations

import math
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from types import MappingProxyType

from flowforge.feature_flags import (
    EvaluationContext,
    EvaluationReason,
    EvaluationResult,
    Flag,
    FlagKey,
    FlagValidationError,
    InvalidFlagKeyError,
    InvalidRolloutError,
    InvalidRuleError,
    InvalidVariantError,
    Rollout,
    RuleOperator,
    TargetingRule,
    Variant,
    validate_flag_key,
    validate_regex_pattern,
)

UTC = timezone.utc
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def make_flag(**overrides: object) -> Flag:
    values: dict[str, object] = {
        "key": "checkout.new-flow",
        "description": "New checkout",
        "variants": (Variant("off", False), Variant("on", True)),
        "default_variant": "off",
        "rules": (),
        "rollout": None,
        "enabled": True,
        "created_at": T0,
        "updated_at": T0,
        "tags": ("checkout", "beta"),
    }
    values.update(overrides)
    return Flag(**values)  # type: ignore[arg-type]


class FlagKeyTests(unittest.TestCase):
    def test_valid_keys(self) -> None:
        for raw in (
            "a",
            "new-checkout",
            "checkout.new-flow",
            "flag.v2",
            "flag-v2",
            "a1.b2-c3",
            "x" * 128,
        ):
            with self.subTest(raw=raw):
                self.assertEqual(validate_flag_key(raw), raw)
                self.assertEqual(FlagKey.parse(raw).value, raw)
                self.assertEqual(str(FlagKey(raw)), raw)

    def test_invalid_key_types(self) -> None:
        for raw in (None, 1, True, b"flag", [], {}):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidFlagKeyError) as ctx:
                    validate_flag_key(raw)
                self.assertEqual(ctx.exception.reason, "not_a_string")
                self.assertEqual(ctx.exception.field, "key")
                self.assertEqual(ctx.exception.code, "INVALID_FLAG_KEY")

    def test_rejects_empty_and_whitespace(self) -> None:
        for raw, reason in (("", "empty"), (" flag", "whitespace"), ("flag ", "whitespace")):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidFlagKeyError) as ctx:
                    FlagKey.parse(raw)
                self.assertEqual(ctx.exception.reason, reason)

    def test_rejects_uppercase(self) -> None:
        for raw in ("Flag", "flag.Name", "FLAG"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidFlagKeyError) as ctx:
                    FlagKey.parse(raw)
                self.assertEqual(ctx.exception.reason, "must_be_lowercase")

    def test_rejects_bad_formats(self) -> None:
        for raw in (
            "1flag", "-flag", ".flag", "flag-", "flag.", "flag--x", "flag..x",
            "flag_x", "flag/x", "flag x", "flag@x", "flag\u00e9",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidFlagKeyError) as ctx:
                    FlagKey.parse(raw)
                self.assertEqual(ctx.exception.reason, "invalid_format")

    def test_rejects_overlong_key(self) -> None:
        with self.assertRaises(InvalidFlagKeyError) as ctx:
            FlagKey.parse("a" * 129)
        self.assertEqual(ctx.exception.reason, "too_long")

    def test_flag_key_truthiness_and_hash(self) -> None:
        self.assertEqual(len({FlagKey("a.b"), FlagKey("a.b")}), 1)
        self.assertEqual(FlagKey("a.b"), FlagKey("a.b"))
        self.assertNotEqual(FlagKey("a.b"), FlagKey("a-b"))


class VariantTests(unittest.TestCase):
    def test_accepts_all_json_scalars(self) -> None:
        for value in ("text", "", 0, 42, -1.5, True, False, None):
            with self.subTest(value=value):
                variant = Variant("v", value)
                self.assertEqual(variant.value, value)
                self.assertEqual(Variant.from_dict(variant.to_dict()), variant)

    def test_rejects_non_scalar_values(self) -> None:
        for value in ([], {}, (1,), {1}, object()):
            with self.subTest(value=value):
                with self.assertRaises(InvalidVariantError) as ctx:
                    Variant("v", value)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, "non_scalar_value")

    def test_rejects_non_finite_floats(self) -> None:
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(InvalidVariantError):
                    Variant("v", value)

    def test_rejects_invalid_names(self) -> None:
        for name in ("", "bad name", "_v", "-v", "v/1", "v" * 65, 12, None):
            with self.subTest(name=name):
                with self.assertRaises(InvalidVariantError):
                    Variant(name, 1)  # type: ignore[arg-type]

    def test_accepts_reasonable_names(self) -> None:
        for name in ("on", "control", "v2-beta", "v2.beta", "A_1"):
            with self.subTest(name=name):
                self.assertEqual(Variant(name, 1).name, name)

    def test_from_dict_validation(self) -> None:
        with self.assertRaises(InvalidVariantError):
            Variant.from_dict({"name": "on"})  # type: ignore[arg-type]
        with self.assertRaises(InvalidVariantError):
            Variant.from_dict({"name": "on", "value": 1, "extra": 2})  # type: ignore[arg-type]

    def test_frozen(self) -> None:
        variant = Variant("on", 1)
        with self.assertRaises(FrozenInstanceError):
            variant.name = "off"  # type: ignore[misc]


class TargetingRuleTests(unittest.TestCase):
    def test_operator_coercion(self) -> None:
        for raw, expected in (
            ("eq", RuleOperator.EQ),
            ("NEQ", RuleOperator.NEQ),
            ("not-in", RuleOperator.NOT_IN),
            ("in", RuleOperator.IN),
            ("contains", RuleOperator.CONTAINS),
            ("gt", RuleOperator.GT),
            ("gte", RuleOperator.GTE),
            ("lt", RuleOperator.LT),
            ("lte", RuleOperator.LTE),
            ("exists", RuleOperator.EXISTS),
            ("regex", RuleOperator.REGEX),
            ("SEMVER_GTE", RuleOperator.SEMVER_GTE),
        ):
            with self.subTest(raw=raw):
                rule = TargetingRule(
                    "user.country",
                    raw,
                    (
                        ()
                        if expected is RuleOperator.EXISTS
                        else ("1.2.3",)
                        if expected is RuleOperator.SEMVER_GTE
                        else ("US",)
                    ),
                    "on",
                )
                self.assertEqual(rule.operator, expected)

    def test_rejects_unknown_operator(self) -> None:
        for operator in ("like", "", 1, None):
            with self.subTest(operator=operator):
                with self.assertRaises(InvalidRuleError) as ctx:
                    TargetingRule("user.id", operator, ("x",), "on")  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, "invalid_operator")

    def test_arity_rules(self) -> None:
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.EQ, (), "on")
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.EQ, (1, 2), "on")
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.IN, (), "on")
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.NOT_IN, (), "on")
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.EXISTS, ("yes",), "on")
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.EXISTS, (True, False), "on")

    def test_exists_accepts_boolean_or_no_value(self) -> None:
        self.assertEqual(TargetingRule("a", RuleOperator.EXISTS, (), "on").values, ())
        self.assertEqual(TargetingRule("a", RuleOperator.EXISTS, (False,), "on").values, (False,))

    def test_attribute_validation(self) -> None:
        for attribute in ("", "bad path", "a..b", ".a", "a.", "a/b", "1a", 1, None):
            with self.subTest(attribute=attribute):
                with self.assertRaises(FlagValidationError):
                    TargetingRule(attribute, RuleOperator.EQ, (1,), "on")  # type: ignore[arg-type]

    def test_values_must_be_iterable_and_scalar(self) -> None:
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.IN, "US", "on")  # type: ignore[arg-type]
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.IN, (["US"],), "on")  # type: ignore[arg-type]
        with self.assertRaises(InvalidRuleError):
            TargetingRule("a", RuleOperator.IN, (1, 2, math.nan), "on")

    def test_variant_required(self) -> None:
        with self.assertRaises(InvalidVariantError):
            TargetingRule("a", RuleOperator.EQ, (1,), "")

    def test_semver_target_validated(self) -> None:
        for value in ("1.2", "1.2.3.4", "v1", "01.2.3", "1.2.3-", "1.2.3+", 123):
            with self.subTest(value=value):
                with self.assertRaises(InvalidRuleError) as ctx:
                    TargetingRule("version", RuleOperator.SEMVER_GTE, (value,), "on")
                self.assertEqual(ctx.exception.reason, "invalid_semver")

    def test_semver_valid_targets(self) -> None:
        for value in ("1.2.3", "v1.2.3", "1.2.3-beta.1", "1.2.3+build.5", "1.2.3-rc.1+abc"):
            with self.subTest(value=value):
                rule = TargetingRule("version", RuleOperator.SEMVER_GTE, (value,), "on")
                self.assertEqual(rule.values, (value,))

    def test_regex_safety(self) -> None:
        for pattern in (
            "(a+)+",
            "([a-z]+)*",
            "(a|aa)+",
            ".*.*.*",
            r"(a)\1",
            "[" ,
            "",
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaises(InvalidRuleError) as ctx:
                    TargetingRule("email", RuleOperator.REGEX, (pattern,), "on")
                self.assertIn(ctx.exception.reason, {"unsafe_regex", "invalid_regex"})

    def test_regex_length_limit(self) -> None:
        with self.assertRaises(InvalidRuleError) as ctx:
            validate_regex_pattern("a" * 257)
        self.assertEqual(ctx.exception.reason, "regex_too_long")

    def test_safe_regex_accepted(self) -> None:
        for pattern in (r"^[a-z]+@[a-z]+\.[a-z]{2,}$", r"^user-\d{3}$", r"foo|bar"):
            with self.subTest(pattern=pattern):
                self.assertEqual(validate_regex_pattern(pattern), pattern)

    def test_rule_round_trip(self) -> None:
        rule = TargetingRule("user.plan", RuleOperator.IN, ("pro", "enterprise"), "on")
        self.assertEqual(TargetingRule.from_dict(rule.to_dict()), rule)
        with self.assertRaises(InvalidRuleError):
            TargetingRule.from_dict({"attribute": "a", "operator": "eq", "value": 1, "variant": "on"})  # type: ignore[arg-type]


class RolloutTests(unittest.TestCase):
    def test_percentage_bounds_and_coercion(self) -> None:
        for value in (0, 0.0, 12.5, 50, 100, 100.0):
            with self.subTest(value=value):
                rollout = Rollout(value, "on")
                self.assertEqual(rollout.percentage, float(value))
                self.assertEqual(rollout.attribute, "user_id")
                self.assertEqual(rollout.salt, "")

    def test_invalid_percentage(self) -> None:
        for value in (-0.1, 100.1, True, False, math.nan, math.inf, "50", None):
            with self.subTest(value=value):
                with self.assertRaises(InvalidRolloutError) as ctx:
                    Rollout(value, "on")  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, "percentage_out_of_bounds")

    def test_invalid_variant_and_attribute(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            Rollout(10, "bad name")
        with self.assertRaises(FlagValidationError):
            Rollout(10, "on", attribute="bad path")
        with self.assertRaises(InvalidRolloutError):
            Rollout(10, "on", salt=12)  # type: ignore[arg-type]

    def test_bucketing_attribute_alias_and_round_trip(self) -> None:
        rollout = Rollout(25, "on", attribute="account.id", salt="salt-1")
        self.assertEqual(rollout.bucketing_attribute, "account.id")
        self.assertEqual(Rollout.from_dict(rollout.to_dict()), rollout)
        restored = Rollout.from_dict({"percentage": 10, "variant": "on", "bucketing_attribute": "org.id"})
        self.assertEqual(restored.attribute, "org.id")

    def test_from_dict_rejects_unknown(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            Rollout.from_dict({"percentage": 10, "variant": "on", "extra": 1})  # type: ignore[arg-type]
        with self.assertRaises(InvalidRolloutError):
            Rollout.from_dict([])  # type: ignore[arg-type]


class FlagModelTests(unittest.TestCase):
    def test_valid_flag_and_round_trip(self) -> None:
        flag = make_flag(
            rules=(TargetingRule("user.plan", RuleOperator.EQ, ("pro",), "on"),),
            rollout=Rollout(25, "on", attribute="user.id", salt="r"),
        )
        self.assertEqual(flag.key, "checkout.new-flow")
        self.assertEqual(flag.default, Variant("off", False))
        self.assertEqual(flag.variant("on"), Variant("on", True))
        self.assertEqual(Flag.from_dict(flag.to_dict()), flag)

    def test_requires_variants_and_known_default(self) -> None:
        with self.assertRaises(InvalidVariantError):
            make_flag(variants=())
        with self.assertRaises(InvalidVariantError):
            make_flag(default_variant="missing")
        with self.assertRaises(InvalidVariantError):
            make_flag(variants=(Variant("on", 1), Variant("on", 2)), default_variant="on")
        with self.assertRaises(InvalidVariantError):
            make_flag(variants=("not-a-variant",), default_variant="not-a-variant")

    def test_rule_and_rollout_variants_must_exist(self) -> None:
        with self.assertRaises(InvalidRuleError):
            make_flag(rules=(TargetingRule("a", RuleOperator.EQ, (1,), "missing"),))
        with self.assertRaises(InvalidRolloutError):
            make_flag(rollout=Rollout(10, "missing"))
        with self.assertRaises(InvalidRuleError):
            make_flag(rules=("bad-rule",), default_variant="off")

    def test_enabled_must_be_bool(self) -> None:
        with self.assertRaises(FlagValidationError):
            make_flag(enabled=1)
        with self.assertRaises(FlagValidationError):
            make_flag(enabled="no")

    def test_tags_validation_and_dedupe(self) -> None:
        flag = make_flag(tags=("beta", "checkout", "beta"))
        self.assertEqual(flag.tags, ("beta", "checkout"))
        for tags in (("Bad Tag",), ("UPPER",), ("",), (12,), tuple(f"t{i}" for i in range(33))):
            with self.subTest(tags=tags):
                with self.assertRaises(FlagValidationError):
                    make_flag(tags=tags)

    def test_description_and_salt_bounds(self) -> None:
        with self.assertRaises(FlagValidationError):
            make_flag(description="x" * 2001)
        with self.assertRaises(FlagValidationError):
            make_flag(description="bad\x00value")
        with self.assertRaises(FlagValidationError):
            make_flag(salt="x" * 257)
        self.assertEqual(make_flag(description="", salt="").description, "")

    def test_datetime_normalization(self) -> None:
        naive = datetime(2027, 1, 1, 12, 0)
        flag = make_flag(created_at=naive, updated_at=naive)
        self.assertEqual(flag.created_at.tzinfo, UTC)
        self.assertEqual(flag.created_at, T0)

    def test_unknown_variant_lookup(self) -> None:
        with self.assertRaises(InvalidVariantError):
            make_flag().variant("missing")

    def test_flag_frozen(self) -> None:
        flag = make_flag()
        with self.assertRaises(FrozenInstanceError):
            flag.enabled = False  # type: ignore[misc]

    def test_from_dict_errors(self) -> None:
        with self.assertRaises(FlagValidationError):
            Flag.from_dict({"key": "a", "variants": [], "default_variant": "x", "created_at": "bad", "updated_at": "bad"})  # type: ignore[arg-type]
        with self.assertRaises(FlagValidationError):
            Flag.from_dict({"key": "a", "variants": [], "default_variant": "x", "unknown": 1, "created_at": T0.isoformat(), "updated_at": T0.isoformat()})  # type: ignore[arg-type]
        with self.assertRaises(FlagValidationError):
            Flag.from_dict({"key": "a", "variants": [], "default_variant": "x", "rollout": [], "created_at": T0.isoformat(), "updated_at": T0.isoformat()})  # type: ignore[arg-type]


class ContextAndResultTests(unittest.TestCase):
    def test_context_freezes_nested_attributes(self) -> None:
        context = EvaluationContext(
            {"user": {"groups": ["admin", "beta"]}, "n": 1},
            tenant_id="t1",
            user_id="u1",
        )
        self.assertIsInstance(context.attributes, MappingProxyType)
        self.assertEqual(context.attributes["user"]["groups"], ("admin", "beta"))  # type: ignore[index]
        self.assertEqual(context.to_dict()["attributes"], {"user": {"groups": ["admin", "beta"]}, "n": 1})
        with self.assertRaises(TypeError):
            context.attributes["x"] = 1  # type: ignore[index]

    def test_context_rejects_bad_types(self) -> None:
        with self.assertRaises(FlagValidationError):
            EvaluationContext(attributes=[])  # type: ignore[arg-type]
        with self.assertRaises(FlagValidationError):
            EvaluationContext({1: "x"})  # type: ignore[dict-item]
        with self.assertRaises(FlagValidationError):
            EvaluationContext(user_id=123)  # type: ignore[arg-type]

    def test_result_reason_values(self) -> None:
        self.assertEqual(EvaluationReason.DEFAULT.value, "default")
        self.assertEqual(EvaluationReason.RULE_MATCH.value, "rule_match")
        self.assertEqual(EvaluationReason.ROLLOUT.value, "rollout")
        self.assertEqual(EvaluationReason.FLAG_DISABLED.value, "flag_disabled")
        self.assertEqual(EvaluationReason.FLAG_NOT_FOUND.value, "flag_not_found")
        result = EvaluationResult("a", "on", True, "rule_match", 2, 5000)  # type: ignore[arg-type]
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)
        self.assertEqual(result.to_dict()["rule_index"], 2)

    def test_result_validation(self) -> None:
        with self.assertRaises(FlagValidationError):
            EvaluationResult("bad key", "on", 1, EvaluationReason.DEFAULT)
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", 1, "bogus")  # type: ignore[arg-type]
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", [1], EvaluationReason.DEFAULT)  # type: ignore[arg-type]
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", 1, EvaluationReason.DEFAULT, rule_index=-1)
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", 1, EvaluationReason.DEFAULT, rule_index=True)
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", 1, EvaluationReason.DEFAULT, bucket=10000)
        with self.assertRaises(FlagValidationError):
            EvaluationResult("a", "on", 1, EvaluationReason.DEFAULT, bucket=True)

    def test_not_found_result(self) -> None:
        result = EvaluationResult.not_found("missing.flag")
        self.assertIsNone(result.variant)
        self.assertIsNone(result.value)
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)


if __name__ == "__main__":
    unittest.main()

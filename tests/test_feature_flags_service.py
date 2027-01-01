"""Unittest coverage for FlagService CRUD, stats, history, and portability."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from flowforge.feature_flags import (
    DEFAULT_HISTORY_CAP,
    MAX_HISTORY_CAP,
    STATE_FORMAT,
    STATE_SCHEMA_VERSION,
    DuplicateFlagError,
    EvaluationReason,
    Flag,
    FlagService,
    FlagStateError,
    FlagStats,
    FlagValidationError,
    InvalidFlagKeyError,
    InvalidRolloutError,
    InvalidRuleError,
    InvalidVariantError,
    Rollout,
    RuleOperator,
    TargetingRule,
    UnknownFlagError,
    Variant,
)

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, current: datetime = T0) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current += timedelta(seconds=seconds)
        return self.current


def make_flag(key: str = "checkout.flag", **overrides: object) -> Flag:
    values: dict[str, object] = {
        "key": key,
        "description": "Checkout flag",
        "variants": (Variant("off", False), Variant("on", True)),
        "default_variant": "off",
        "rules": (),
        "rollout": None,
        "enabled": True,
        "created_at": T0,
        "updated_at": T0,
        "tags": ("checkout",),
    }
    values.update(overrides)
    return Flag(**values)  # type: ignore[arg-type]


def make_service(**kwargs: object) -> tuple[FlagService, FakeClock]:
    clock = kwargs.pop("clock", FakeClock())
    service = FlagService(clock=clock, **kwargs)  # type: ignore[arg-type]
    return service, clock  # type: ignore[return-value]


def add_flag(service: FlagService, key: str = "checkout.flag", **overrides: object) -> Flag:
    return service.create_flag(make_flag(key, **overrides))


class ConstructorTests(unittest.TestCase):
    def test_empty_service_defaults(self) -> None:
        service = FlagService()
        self.assertEqual(service.list_flags(), ())
        self.assertEqual(service.history(), ())
        self.assertEqual(service.snapshot(), {})
        self.assertEqual(service.history_cap, DEFAULT_HISTORY_CAP)
        self.assertIsInstance(service.evaluator, type(service.evaluator))

    def test_initial_flags_from_iterable(self) -> None:
        service = FlagService([make_flag("b.flag"), make_flag("a.flag")])
        self.assertEqual([flag.key for flag in service.list_flags()], ["a.flag", "b.flag"])

    def test_initial_flags_from_mapping(self) -> None:
        service = FlagService({"b.flag": make_flag("b.flag"), "a.flag": make_flag("a.flag")})
        self.assertEqual([flag.key for flag in service.list_flags()], ["a.flag", "b.flag"])

    def test_initial_flags_duplicate_key_raises(self) -> None:
        with self.assertRaises(DuplicateFlagError):
            FlagService([make_flag("a.flag"), make_flag("a.flag")])

    def test_initial_flags_rejects_non_iterable(self) -> None:
        with self.assertRaises(FlagValidationError):
            FlagService(42)  # type: ignore[arg-type]

    def test_initial_flags_rejects_non_flag_item(self) -> None:
        with self.assertRaises(FlagValidationError):
            FlagService(["not-a-flag"])  # type: ignore[list-item]

    def test_invalid_evaluator_rejected(self) -> None:
        with self.assertRaises(FlagValidationError):
            FlagService(evaluator=object())  # type: ignore[arg-type]

    def test_invalid_clock_rejected(self) -> None:
        with self.assertRaises(FlagValidationError):
            FlagService(clock="not-callable")  # type: ignore[arg-type]

    def test_invalid_history_cap_rejected(self) -> None:
        for cap in (0, -1, MAX_HISTORY_CAP + 1, True, "10"):
            with self.subTest(cap=cap):
                with self.assertRaises(FlagValidationError):
                    FlagService(history_cap=cap)  # type: ignore[arg-type]

    def test_clock_naive_datetime_normalized_to_utc(self) -> None:
        service = FlagService(clock=lambda: datetime(2027, 1, 1, 12, 0))
        self.assertEqual(service.now(), T0)
        self.assertEqual(service.now().tzinfo, timezone.utc)

    def test_clock_invalid_return_rejected(self) -> None:
        service = FlagService(clock=lambda: "bad")  # type: ignore[arg-type,return-value]
        with self.assertRaises(FlagValidationError):
            service.now()

    def test_custom_history_cap_property(self) -> None:
        self.assertEqual(FlagService(history_cap=10).history_cap, 10)


class CreateAndLookupTests(unittest.TestCase):
    def test_create_flag_returns_stored_flag(self) -> None:
        service, _ = make_service()
        flag = add_flag(service)
        self.assertEqual(service.get_flag("checkout.flag"), flag)
        self.assertEqual(service.get("checkout.flag"), flag)

    def test_create_flag_records_history(self) -> None:
        service, _ = make_service()
        add_flag(service)
        entries = service.history()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].action, "created")
        self.assertEqual(entries[0].flag_key, "checkout.flag")
        self.assertEqual(entries[0].actor, "system")
        self.assertEqual(entries[0].timestamp, T0)

    def test_create_flag_rejects_non_flag(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.create_flag("not-a-flag")  # type: ignore[arg-type]

    def test_create_flag_duplicate_raises(self) -> None:
        service, _ = make_service()
        add_flag(service)
        with self.assertRaises(DuplicateFlagError):
            add_flag(service)

    def test_get_unknown_flag_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(UnknownFlagError) as caught:
            service.get_flag("missing.flag")
        self.assertEqual(caught.exception.flag_key, "missing.flag")

    def test_find_unknown_flag_returns_none(self) -> None:
        service, _ = make_service()
        self.assertIsNone(service.find_flag("missing.flag"))

    def test_find_invalid_key_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidFlagKeyError):
            service.find_flag("Bad Key")

    def test_create_variant_flag_from_mapping_uses_first_default(self) -> None:
        service, _ = make_service()
        flag = service.create_variant_flag("mapped.flag", {"off": False, "on": True})
        self.assertEqual(flag.default_variant, "off")
        self.assertEqual(flag.variants, (Variant("off", False), Variant("on", True)))

    def test_create_variant_flag_from_sequence_with_explicit_default(self) -> None:
        service, _ = make_service()
        flag = service.create_variant_flag(
            "seq.flag",
            (Variant("a", 1), Variant("b", 2)),
            default_variant="b",
        )
        self.assertEqual(flag.default_variant, "b")

    def test_create_variant_flag_empty_mapping_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.create_variant_flag("empty.flag", {})

    def test_create_variant_flag_empty_sequence_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.create_variant_flag("empty.flag", [])

    def test_create_variant_flag_non_iterable_variants_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.create_variant_flag("bad.flag", 42)  # type: ignore[arg-type]

    def test_create_variant_flag_accepts_rules_rollout_tags_salt(self) -> None:
        service, _ = make_service()
        rule = TargetingRule("user.plan", RuleOperator.EQ, ("pro",), "on")
        rollout = Rollout(25, "on")
        flag = service.create_variant_flag(
            "rich.flag",
            {"off": False, "on": True},
            rules=(rule,),
            rollout=rollout,
            tags=("beta",),
            salt="salt",
        )
        self.assertEqual(flag.rules, (rule,))
        self.assertEqual(flag.rollout, rollout)
        self.assertEqual(flag.tags, ("beta",))
        self.assertEqual(flag.salt, "salt")

    def test_create_variant_flag_rejects_unknown_rule_variant(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidRuleError):
            service.create_variant_flag(
                "bad.flag",
                {"off": False},
                rules=(TargetingRule("a", "eq", (1,), "missing"),),
            )

    def test_create_variant_flag_rejects_unknown_rollout_variant(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidRolloutError):
            service.create_variant_flag("bad.flag", {"off": False}, rollout=Rollout(10, "missing"))

    def test_create_variant_flag_rejects_invalid_percentage(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidRolloutError):
            service.create_variant_flag("bad.flag", {"off": False}, rollout=Rollout(101, "off"))

    def test_create_variant_flag_rejects_invalid_regex(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidRuleError):
            service.create_variant_flag(
                "bad.flag",
                {"off": False},
                rules=(TargetingRule("text", "regex", ("(a+)+",), "off"),),
            )

    def test_create_variant_flag_rejects_tags_as_string(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.create_variant_flag("bad.flag", {"off": False}, tags="beta")

    def test_create_variant_flag_rejects_duplicate_variants(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidVariantError):
            service.create_variant_flag(
                "bad.flag",
                [Variant("on", 1), Variant("on", 2)],
            )


class ListAndFilterTests(unittest.TestCase):
    def test_list_flags_sorted_by_key(self) -> None:
        service, _ = make_service()
        add_flag(service, "z.flag")
        add_flag(service, "a.flag")
        add_flag(service, "m.flag")
        self.assertEqual([flag.key for flag in service.list_flags()], ["a.flag", "m.flag", "z.flag"])

    def test_list_flags_by_tag(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag", tags=("beta",))
        add_flag(service, "b.flag", tags=("beta", "paid"))
        add_flag(service, "c.flag", tags=("internal",))
        self.assertEqual([flag.key for flag in service.list_flags(tag="beta")], ["a.flag", "b.flag"])

    def test_list_by_tag_alias(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag", tags=("beta",))
        add_flag(service, "b.flag", tags=("internal",))
        self.assertEqual([flag.key for flag in service.list_by_tag("beta")], ["a.flag"])

    def test_list_flags_unknown_tag_empty(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag", tags=("beta",))
        self.assertEqual(service.list_flags(tag="missing"), ())

    def test_list_flags_by_enabled(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        add_flag(service, "b.flag", enabled=False)
        self.assertEqual([flag.key for flag in service.list_flags(enabled=True)], ["a.flag"])
        self.assertEqual([flag.key for flag in service.list_flags(enabled=False)], ["b.flag"])

    def test_list_flags_combined_filters(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag", tags=("beta",), enabled=True)
        add_flag(service, "b.flag", tags=("beta",), enabled=False)
        add_flag(service, "c.flag", tags=("other",), enabled=True)
        self.assertEqual(
            [flag.key for flag in service.list_flags(tag="beta", enabled=True)],
            ["a.flag"],
        )

    def test_list_flags_invalid_tag_type(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.list_flags(tag=123)  # type: ignore[arg-type]

    def test_list_flags_invalid_enabled_type(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.list_flags(enabled="yes")  # type: ignore[arg-type]


class UpdateFlagTests(unittest.TestCase):
    def test_update_description_and_timestamps(self) -> None:
        service, clock = make_service()
        original = add_flag(service)
        clock.advance(10)
        updated = service.update_flag("checkout.flag", description="Updated")
        self.assertEqual(updated.description, "Updated")
        self.assertEqual(updated.created_at, original.created_at)
        self.assertEqual(updated.updated_at, T0 + timedelta(seconds=10))

    def test_update_variants_and_default_variant(self) -> None:
        service, _ = make_service()
        add_flag(service)
        updated = service.update_flag(
            "checkout.flag",
            variants=(Variant("off", 0), Variant("on", 1), Variant("canary", 2)),
            default_variant="canary",
        )
        self.assertEqual(updated.default_variant, "canary")
        self.assertEqual(len(updated.variants), 3)

    def test_update_rules_and_rollout(self) -> None:
        service, _ = make_service()
        add_flag(service)
        rule = TargetingRule("plan", "eq", ("pro",), "on")
        rollout = Rollout(30, "on")
        updated = service.update_flag("checkout.flag", rules=(rule,), rollout=rollout)
        self.assertEqual(updated.rules, (rule,))
        self.assertEqual(updated.rollout, rollout)

    def test_update_clear_rollout(self) -> None:
        service, _ = make_service()
        add_flag(service, rollout=Rollout(50, "on"))
        updated = service.update_flag("checkout.flag", clear_rollout=True)
        self.assertIsNone(updated.rollout)

    def test_update_clear_rollout_conflict_with_rollout(self) -> None:
        service, _ = make_service()
        add_flag(service)
        with self.assertRaises(FlagValidationError):
            service.update_flag("checkout.flag", rollout=Rollout(50, "on"), clear_rollout=True)

    def test_update_clear_rollout_must_be_bool(self) -> None:
        service, _ = make_service()
        add_flag(service, rollout=Rollout(50, "on"))
        with self.assertRaises(FlagValidationError):
            service.update_flag("checkout.flag", clear_rollout="yes")  # type: ignore[arg-type]

    def test_update_tags_and_salt(self) -> None:
        service, _ = make_service()
        add_flag(service)
        updated = service.update_flag("checkout.flag", tags=("new", "beta"), salt="s1")
        self.assertEqual(updated.tags, ("new", "beta"))
        self.assertEqual(updated.salt, "s1")

    def test_update_tags_as_string_rejected(self) -> None:
        service, _ = make_service()
        add_flag(service)
        with self.assertRaises(FlagValidationError):
            service.update_flag("checkout.flag", tags="beta")

    def test_update_unknown_flag_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(UnknownFlagError):
            service.update_flag("missing.flag", description="x")

    def test_update_records_changed_field_names(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.update_flag("checkout.flag", description="new", tags=("x",))
        summary = service.history()[-1].summary
        self.assertIn("description", summary)
        self.assertIn("tags", summary)

    def test_update_noop_records_metadata_summary(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.update_flag("checkout.flag")
        self.assertEqual(service.history()[-1].summary, "Updated metadata")

    def test_update_records_actor(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.update_flag("checkout.flag", description="x", actor="alice")
        self.assertEqual(service.history()[-1].actor, "alice")

    def test_update_invalid_default_variant_is_atomic(self) -> None:
        service, _ = make_service()
        original = add_flag(service)
        with self.assertRaises(InvalidVariantError):
            service.update_flag("checkout.flag", default_variant="missing")
        self.assertEqual(service.get_flag("checkout.flag"), original)

    def test_update_rule_referencing_unknown_variant_is_atomic(self) -> None:
        service, _ = make_service()
        original = add_flag(service)
        with self.assertRaises(InvalidRuleError):
            service.update_flag(
                "checkout.flag",
                rules=(TargetingRule("a", "eq", (1,), "missing"),),
            )
        self.assertEqual(service.get_flag("checkout.flag"), original)

    def test_update_invalid_rollout_is_atomic(self) -> None:
        service, _ = make_service()
        original = add_flag(service)
        with self.assertRaises(InvalidRolloutError):
            service.update_flag("checkout.flag", rollout=Rollout(101, "on"))
        self.assertEqual(service.get_flag("checkout.flag"), original)

    def test_update_removing_referenced_variant_is_atomic(self) -> None:
        service, _ = make_service()
        original = add_flag(service, rules=(TargetingRule("a", "eq", (1,), "on"),))
        with self.assertRaises(InvalidRuleError):
            service.update_flag("checkout.flag", variants=(Variant("off", False),))
        self.assertEqual(service.get_flag("checkout.flag"), original)


class EnableDisableArchiveTests(unittest.TestCase):
    def test_disable_flag_returns_disabled_copy(self) -> None:
        service, _ = make_service()
        add_flag(service)
        disabled = service.disable_flag("checkout.flag")
        self.assertFalse(disabled.enabled)
        self.assertFalse(service.get_flag("checkout.flag").enabled)

    def test_disable_flag_records_history(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.disable_flag("checkout.flag", actor="alice")
        entry = service.history()[-1]
        self.assertEqual(entry.action, "disabled")
        self.assertEqual(entry.actor, "alice")

    def test_disable_flag_idempotent_no_history(self) -> None:
        service, _ = make_service()
        add_flag(service, enabled=False)
        before = len(service.history())
        result = service.disable_flag("checkout.flag")
        self.assertFalse(result.enabled)
        self.assertEqual(len(service.history()), before)

    def test_enable_flag_records_history(self) -> None:
        service, _ = make_service()
        add_flag(service, enabled=False)
        enabled = service.enable_flag("checkout.flag")
        self.assertTrue(enabled.enabled)
        self.assertEqual(service.history()[-1].action, "enabled")

    def test_enable_flag_idempotent_no_history(self) -> None:
        service, _ = make_service()
        add_flag(service)
        before = len(service.history())
        result = service.enable_flag("checkout.flag")
        self.assertTrue(result.enabled)
        self.assertEqual(len(service.history()), before)

    def test_set_enabled_invalid_type(self) -> None:
        service, _ = make_service()
        add_flag(service)
        with self.assertRaises(FlagValidationError):
            service.set_enabled("checkout.flag", 1)  # type: ignore[arg-type]

    def test_disable_unknown_flag_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(UnknownFlagError):
            service.disable_flag("missing.flag")

    def test_disabled_flag_evaluation_returns_flag_disabled(self) -> None:
        service, _ = make_service()
        add_flag(service, rules=(TargetingRule("plan", "eq", ("pro",), "on"),), enabled=False)
        result = service.evaluate("checkout.flag", {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.FLAG_DISABLED)
        self.assertEqual(result.variant, "off")

    def test_enabled_flag_evaluation_applies_rule(self) -> None:
        service, _ = make_service()
        add_flag(service, rules=(TargetingRule("plan", "eq", ("pro",), "on"),), enabled=False)
        service.enable_flag("checkout.flag")
        result = service.evaluate("checkout.flag", {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)
        self.assertEqual(result.variant, "on")

    def test_archive_flag_removes_and_records(self) -> None:
        service, _ = make_service()
        add_flag(service)
        self.assertTrue(service.archive_flag("checkout.flag", actor="bob"))
        self.assertIsNone(service.find_flag("checkout.flag"))
        entry = service.history()[-1]
        self.assertEqual(entry.action, "archived")
        self.assertEqual(entry.actor, "bob")

    def test_archive_unknown_flag_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(UnknownFlagError):
            service.archive_flag("missing.flag")

    def test_delete_flag_is_archive_alias(self) -> None:
        service, _ = make_service()
        add_flag(service)
        self.assertTrue(service.delete_flag("checkout.flag"))
        self.assertEqual(service.list_flags(), ())

    def test_archived_flag_evaluates_as_not_found(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.archive_flag("checkout.flag")
        result = service.evaluate("checkout.flag", {})
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)

    def test_recreate_after_archive_allowed(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.archive_flag("checkout.flag")
        recreated = add_flag(service, description="second")
        self.assertEqual(recreated.description, "second")


class EvaluationAndStatsTests(unittest.TestCase):
    def test_evaluate_default_counts(self) -> None:
        service, _ = make_service()
        add_flag(service)
        result = service.evaluate("checkout.flag", {})
        self.assertIs(result.reason, EvaluationReason.DEFAULT)
        stats = service.stats()
        self.assertEqual(stats.evaluations, 1)
        self.assertEqual(stats.by_flag["checkout.flag"], 1)
        self.assertEqual(stats.by_variant["off"], 1)
        self.assertEqual(stats.by_reason["default"], 1)

    def test_evaluate_rule_match_counts(self) -> None:
        service, _ = make_service()
        add_flag(service, rules=(TargetingRule("plan", "eq", ("pro",), "on"),))
        result = service.evaluate("checkout.flag", {"plan": "pro"})
        self.assertIs(result.reason, EvaluationReason.RULE_MATCH)
        stats = service.stats()
        self.assertEqual(stats.by_variant["on"], 1)
        self.assertEqual(stats.by_reason["rule_match"], 1)

    def test_evaluate_disabled_counts_reason(self) -> None:
        service, _ = make_service()
        add_flag(service, enabled=False)
        service.evaluate("checkout.flag", {})
        stats = service.stats()
        self.assertEqual(stats.by_reason["flag_disabled"], 1)
        self.assertEqual(stats.by_variant["off"], 1)

    def test_evaluate_missing_flag_counts_none_variant(self) -> None:
        service, _ = make_service()
        result = service.evaluate("missing.flag", {})
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)
        stats = service.stats()
        self.assertEqual(stats.by_flag["missing.flag"], 1)
        self.assertEqual(stats.by_variant["__none__"], 1)
        self.assertEqual(stats.by_reason["flag_not_found"], 1)

    def test_evaluate_invalid_key_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidFlagKeyError):
            service.evaluate("Bad Key", {})

    def test_evaluate_invalid_context_does_not_count(self) -> None:
        service, _ = make_service()
        add_flag(service)
        with self.assertRaises(Exception):
            service.evaluate("checkout.flag", ["bad"])  # type: ignore[arg-type]
        self.assertEqual(service.stats().evaluations, 0)

    def test_evaluate_accepts_mapping_context(self) -> None:
        service, _ = make_service()
        add_flag(service, rules=(TargetingRule("plan", "eq", ("pro",), "on"),))
        result = service.evaluate("checkout.flag", {"plan": "pro"})
        self.assertEqual(result.variant, "on")

    def test_evaluate_all_counts_each_flag(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        add_flag(service, "b.flag")
        results = service.evaluate_all({})
        self.assertEqual(set(results), {"a.flag", "b.flag"})
        stats = service.stats()
        self.assertEqual(stats.evaluations, 2)
        self.assertEqual(stats.by_flag["a.flag"], 1)
        self.assertEqual(stats.by_flag["b.flag"], 1)

    def test_evaluate_all_empty_service(self) -> None:
        service, _ = make_service()
        self.assertEqual(service.evaluate_all({}), {})
        self.assertEqual(service.stats().evaluations, 0)

    def test_evaluate_all_with_snapshot_does_not_count(self) -> None:
        service, _ = make_service()
        add_flag(service)
        snapshot = service.snapshot()
        results = service.evaluate_all({}, snapshot=snapshot)
        self.assertEqual(results["checkout.flag"].variant, "off")
        self.assertEqual(service.stats().evaluations, 0)

    def test_evaluate_snapshot_does_not_count(self) -> None:
        service, _ = make_service()
        add_flag(service)
        snapshot = service.snapshot()
        result = service.evaluate_snapshot(snapshot, "checkout.flag", {})
        self.assertEqual(result.variant, "off")
        self.assertEqual(service.stats().evaluations, 0)

    def test_evaluate_snapshot_missing_returns_not_found(self) -> None:
        service, _ = make_service()
        snapshot = service.snapshot()
        result = service.evaluate_snapshot(snapshot, "missing.flag", {})
        self.assertIs(result.reason, EvaluationReason.FLAG_NOT_FOUND)
        self.assertEqual(service.stats().evaluations, 0)

    def test_stats_counts_flags_and_history(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        add_flag(service, "b.flag")
        self.assertEqual(service.stats().flag_count, 2)
        self.assertEqual(service.stats().flags, 2)
        self.assertEqual(service.stats().history_entries, 2)
        self.assertEqual(service.stats().history_size, 2)

    def test_stats_for_single_flag_filters_by_flag(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        add_flag(service, "b.flag")
        service.evaluate("a.flag", {})
        service.evaluate("a.flag", {})
        service.evaluate("b.flag", {})
        stats = service.stats("a.flag")
        self.assertEqual(stats.evaluations, 2)
        self.assertEqual(dict(stats.by_flag), {"a.flag": 2})
        self.assertEqual(stats.flag_count, 1)

    def test_stats_for_unknown_flag_is_zero(self) -> None:
        service, _ = make_service()
        stats = service.stats("missing.flag")
        self.assertEqual(stats.evaluations, 0)
        self.assertEqual(stats.flag_count, 0)
        self.assertEqual(dict(stats.by_flag), {})

    def test_stats_is_immutable(self) -> None:
        service, _ = make_service()
        add_flag(service)
        stats = service.stats()
        with self.assertRaises(AttributeError):
            stats.evaluations = 99  # type: ignore[misc]
        with self.assertRaises(TypeError):
            stats.by_flag["checkout.flag"] = 99  # type: ignore[index]

    def test_stats_mapping_interface_and_aliases(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.evaluate("checkout.flag", {})
        stats = service.stats()
        self.assertIsInstance(stats, FlagStats)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["evaluations"], 1)
        self.assertEqual(stats.total, 1)
        self.assertEqual(stats.to_dict()["evaluations"], 1)
        self.assertEqual(stats.to_dict()["history_size"], stats.history_entries)

    def test_evaluate_all_counts_disabled_and_missing(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag", enabled=False)
        results = service.evaluate_all({})
        self.assertEqual(results["a.flag"].reason, EvaluationReason.FLAG_DISABLED)
        self.assertEqual(service.stats().by_reason["flag_disabled"], 1)


class HistoryTests(unittest.TestCase):
    def test_history_records_actions_in_order(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.update_flag("checkout.flag", description="x")
        service.disable_flag("checkout.flag")
        service.enable_flag("checkout.flag")
        actions = [entry.action for entry in service.history()]
        self.assertEqual(actions, ["created", "updated", "disabled", "enabled"])

    def test_history_filter_by_flag_key(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        add_flag(service, "b.flag")
        service.update_flag("a.flag", description="x")
        entries = service.history("a.flag")
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(entry.flag_key == "a.flag" for entry in entries))

    def test_history_filter_invalid_key_raises(self) -> None:
        service, _ = make_service()
        with self.assertRaises(InvalidFlagKeyError):
            service.history("Bad Key")

    def test_history_cap_truncates_oldest(self) -> None:
        service, _ = make_service(history_cap=3)
        add_flag(service)
        service.update_flag("checkout.flag", description="one")
        service.disable_flag("checkout.flag")
        service.enable_flag("checkout.flag")
        entries = service.history()
        self.assertEqual(len(entries), 3)
        self.assertEqual([entry.action for entry in entries], ["updated", "disabled", "enabled"])

    def test_history_cap_applies_per_append(self) -> None:
        service, _ = make_service(history_cap=2)
        add_flag(service, "a.flag")
        add_flag(service, "b.flag")
        add_flag(service, "c.flag")
        self.assertEqual(len(service.history()), 2)
        self.assertEqual([entry.flag_key for entry in service.history()], ["b.flag", "c.flag"])

    def test_history_timestamps_follow_clock(self) -> None:
        service, clock = make_service()
        add_flag(service)
        clock.advance(5)
        service.update_flag("checkout.flag", description="x")
        entries = service.history()
        self.assertEqual(entries[0].timestamp, T0)
        self.assertEqual(entries[1].timestamp, T0 + timedelta(seconds=5))

    def test_history_actor_defaults_to_system_for_empty(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.update_flag("checkout.flag", description="x", actor="")
        self.assertEqual(service.history()[-1].actor, "system")

    def test_history_entries_are_immutable(self) -> None:
        service, _ = make_service()
        add_flag(service)
        entry = service.history()[0]
        with self.assertRaises(AttributeError):
            entry.actor = "other"  # type: ignore[misc]

    def test_history_reflects_archive(self) -> None:
        service, _ = make_service()
        add_flag(service)
        service.archive_flag("checkout.flag")
        self.assertEqual(service.history("checkout.flag")[-1].action, "archived")


class SnapshotTests(unittest.TestCase):
    def test_snapshot_keys_sorted_and_mapping_immutable(self) -> None:
        service, _ = make_service()
        add_flag(service, "b.flag")
        add_flag(service, "a.flag")
        snapshot = service.snapshot()
        self.assertEqual(list(snapshot), ["a.flag", "b.flag"])
        self.assertIsInstance(snapshot, MappingProxyType)
        with self.assertRaises(TypeError):
            snapshot["c.flag"] = make_flag("c.flag")  # type: ignore[index]

    def test_snapshot_is_not_affected_by_later_updates(self) -> None:
        service, _ = make_service()
        add_flag(service, description="original")
        snapshot = service.snapshot()
        service.update_flag("checkout.flag", description="changed")
        service.disable_flag("checkout.flag")
        self.assertEqual(snapshot["checkout.flag"].description, "original")
        self.assertTrue(snapshot["checkout.flag"].enabled)
        self.assertEqual(service.get_flag("checkout.flag").description, "changed")

    def test_snapshot_is_not_affected_by_archive(self) -> None:
        service, _ = make_service()
        add_flag(service)
        snapshot = service.snapshot()
        service.archive_flag("checkout.flag")
        self.assertIn("checkout.flag", snapshot)
        self.assertNotIn("checkout.flag", service.snapshot())

    def test_snapshot_evaluation_uses_snapshot_definition(self) -> None:
        service, _ = make_service()
        add_flag(service, rules=(TargetingRule("plan", "eq", ("pro",), "on"),))
        snapshot = service.snapshot()
        service.update_flag("checkout.flag", rules=())
        old_result = service.evaluate_snapshot(snapshot, "checkout.flag", {"plan": "pro"})
        new_result = service.evaluate_snapshot(service.snapshot(), "checkout.flag", {"plan": "pro"})
        self.assertIs(old_result.reason, EvaluationReason.RULE_MATCH)
        self.assertIs(new_result.reason, EvaluationReason.DEFAULT)

    def test_snapshot_returned_is_independent_mapping(self) -> None:
        service, _ = make_service()
        add_flag(service)
        first = service.snapshot()
        second = service.snapshot()
        self.assertIsNot(first, second)
        self.assertEqual(dict(first), dict(second))


class ExportImportTests(unittest.TestCase):
    def _rich_service(self) -> FlagService:
        service, _ = make_service()
        flag = make_flag(
            key="rich.flag",
            description="Rich flag",
            variants=(Variant("off", False), Variant("on", True), Variant("beta", "b")),
            default_variant="off",
            rules=(
                TargetingRule("user.plan", RuleOperator.EQ, ("pro",), "beta"),
                TargetingRule("version", RuleOperator.SEMVER_GTE, ("2.0.0",), "on"),
            ),
            rollout=Rollout(37.5, "on", attribute="account.id", salt="rollout-salt"),
            tags=("beta", "checkout"),
            salt="flag-salt",
        )
        service.create_flag(flag)
        service.evaluate("rich.flag", {"user": {"plan": "pro"}})
        service.evaluate("rich.flag", {"version": "1.0.0"})
        service.update_flag("rich.flag", description="Updated rich flag", actor="alice")
        return service

    def test_export_state_metadata(self) -> None:
        service = self._rich_service()
        state = service.export_state()
        self.assertEqual(state["format"], STATE_FORMAT)
        self.assertEqual(state["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(len(state["flags"]), 1)
        self.assertEqual(state["flags"][0]["key"], "rich.flag")

    def test_export_state_json_matches_state(self) -> None:
        service = self._rich_service()
        state = service.export_state()
        text = service.export_state_json()
        self.assertEqual(json.loads(text), state)
        pretty = service.export_state_json(indent=2)
        self.assertEqual(json.loads(pretty), state)
        self.assertIn("\n", pretty)

    def test_export_state_json_non_ascii_and_compact(self) -> None:
        service, _ = make_service()
        add_flag(service, description="caf\u00e9")
        text = service.export_state_json()
        self.assertIn("caf\u00e9", text)
        self.assertNotIn(": ", text)

    def test_export_import_round_trip_replace(self) -> None:
        source = self._rich_service()
        state = source.export_state()
        target, _ = make_service()
        target.import_state(state)
        self.assertEqual(target.get_flag("rich.flag"), source.get_flag("rich.flag"))
        self.assertEqual(target.history(), source.history())
        self.assertEqual(target.export_state(), state)
        self.assertEqual(target.stats().by_flag, source.stats().by_flag)
        self.assertEqual(target.stats().by_variant, source.stats().by_variant)
        self.assertEqual(target.stats().by_reason, source.stats().by_reason)

    def test_export_import_round_trip_preserves_evaluation(self) -> None:
        source = self._rich_service()
        context = {"user": {"plan": "pro"}}
        expected = source.evaluate_snapshot(source.snapshot(), "rich.flag", context)
        target, _ = make_service()
        target.import_state(source.export_state_json())
        actual = target.evaluate_snapshot(target.snapshot(), "rich.flag", context)
        self.assertEqual(actual, expected)

    def test_import_accepts_json_text_bytes_and_bytearray(self) -> None:
        source = self._rich_service()
        text = source.export_state_json()
        for payload in (text, text.encode("utf-8"), bytearray(text.encode("utf-8"))):
            with self.subTest(payload_type=type(payload).__name__):
                target, _ = make_service()
                target.import_state(payload)
                self.assertEqual(target.get_flag("rich.flag"), source.get_flag("rich.flag"))

    def test_import_replace_removes_existing_flags(self) -> None:
        source = self._rich_service()
        target, _ = make_service()
        add_flag(target, "old.flag")
        target.import_state(source.export_state(), replace=True)
        self.assertIsNone(target.find_flag("old.flag"))
        self.assertIsNotNone(target.find_flag("rich.flag"))

    def test_import_replace_replaces_history_and_stats(self) -> None:
        source = self._rich_service()
        target, _ = make_service()
        add_flag(target, "old.flag")
        target.evaluate("old.flag", {})
        target.import_state(source.export_state())
        self.assertEqual(target.history(), source.history())
        self.assertEqual(target.stats().by_flag, source.stats().by_flag)
        self.assertEqual(target.stats().evaluations, source.stats().evaluations)

    def test_import_merge_adds_flags_and_history(self) -> None:
        source = self._rich_service()
        target, _ = make_service()
        add_flag(target, "existing.flag")
        target.import_state(source.export_state(), replace=False)
        self.assertEqual(
            {flag.key for flag in target.list_flags()},
            {"existing.flag", "rich.flag"},
        )
        self.assertIn("rich.flag", {entry.flag_key for entry in target.history()})

    def test_import_merge_duplicate_flag_raises_atomically(self) -> None:
        service, _ = make_service()
        add_flag(service)
        add_flag(service, "other.flag")
        before_state = service.export_state()
        payload = service.export_state()
        with self.assertRaises(FlagStateError):
            service.import_state(payload, replace=False)
        self.assertEqual(service.export_state(), before_state)

    def test_import_merge_duplicate_rolls_back_history_and_stats(self) -> None:
        service, _ = make_service()
        add_flag(service, "a.flag")
        before_history = service.history()
        before_stats = service.stats()
        payload = service.export_state()
        payload["flags"].append(make_flag("b.flag").to_dict())
        payload["flags"].append(make_flag("a.flag").to_dict())
        with self.assertRaises(FlagStateError):
            service.import_state(payload, replace=False)
        self.assertEqual(service.history(), before_history)
        self.assertEqual(service.stats().by_flag, before_stats.by_flag)

    def test_import_history_respects_history_cap(self) -> None:
        source = self._rich_service()
        payload = source.export_state()
        for index in range(5):
            payload["history"].append(
                {
                    "timestamp": T0.isoformat(),
                    "actor": "alice",
                    "action": "updated",
                    "flag_key": "rich.flag",
                    "summary": f"entry-{index}",
                }
            )
        target, _ = make_service(history_cap=3)
        target.import_state(payload)
        self.assertEqual(len(target.history()), 3)
        self.assertEqual([entry.summary for entry in target.history()], ["entry-2", "entry-3", "entry-4"])

    def test_import_invalid_replace_type(self) -> None:
        service, _ = make_service()
        with self.assertRaises(FlagValidationError):
            service.import_state(service.export_state(), replace="yes")  # type: ignore[arg-type]

    def test_import_invalid_json_is_atomic(self) -> None:
        service = self._rich_service()
        before = service.export_state()
        with self.assertRaises(FlagStateError):
            service.import_state("{not-json")
        self.assertEqual(service.export_state(), before)

    def test_import_non_object_root_is_atomic(self) -> None:
        service = self._rich_service()
        before = service.export_state()
        for payload in ("[]", "null", "42"):
            with self.subTest(payload=payload):
                with self.assertRaises(FlagStateError):
                    service.import_state(payload)
        self.assertEqual(service.export_state(), before)

    def test_import_non_mapping_type_is_atomic(self) -> None:
        service = self._rich_service()
        before = service.export_state()
        with self.assertRaises(FlagStateError):
            service.import_state(42)  # type: ignore[arg-type]
        self.assertEqual(service.export_state(), before)

    def test_import_invalid_utf8_bytes_is_atomic(self) -> None:
        service = self._rich_service()
        before = service.export_state()
        with self.assertRaises(FlagStateError):
            service.import_state(b"\xff\xfe")
        self.assertEqual(service.export_state(), before)

    def test_import_unknown_top_level_field_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["extra"] = True
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_wrong_format_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["format"] = "wrong.format"
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_wrong_schema_version_rejected(self) -> None:
        service = self._rich_service()
        for version in (2, 0, True, "1"):
            payload = service.export_state()
            payload["schema_version"] = version
            with self.subTest(version=version):
                with self.assertRaises(FlagStateError):
                    service.import_state(payload)

    def test_import_missing_flags_list_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        del payload["flags"]
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_flags_not_list_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"] = {}
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_duplicate_flag_entries_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"].append(dict(payload["flags"][0]))
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_flag_definition_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"][0]["default_variant"] = "missing"
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_unknown_flag_field_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"][0]["extra"] = True
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_rule_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"][0]["rules"][0]["operator"] = "like"
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_rollout_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["flags"][0]["rollout"]["percentage"] = 101
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_history_container_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["history"] = {}
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_history_entry_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["history"][0]["action"] = "Bad Action"
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_history_invalid_flag_key_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["history"][0]["flag_key"] = "Bad Key"
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_invalid_stats_container_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["stats"] = []
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_negative_stats_counter_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["stats"]["by_flag"]["rich.flag"] = -1
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_bool_stats_counter_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["stats"]["by_reason"]["default"] = True
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_unknown_stats_field_rejected(self) -> None:
        service = self._rich_service()
        payload = service.export_state()
        payload["stats"]["extra"] = 1
        with self.assertRaises(FlagStateError):
            service.import_state(payload)

    def test_import_corruption_leaves_all_state_unchanged(self) -> None:
        service = self._rich_service()
        snapshot_before = service.snapshot()
        state_before = service.export_state()
        history_before = service.history()
        payload = service.export_state()
        payload["flags"][0]["variants"] = []
        with self.assertRaises(FlagStateError):
            service.import_state(payload)
        self.assertEqual(dict(service.snapshot()), dict(snapshot_before))
        self.assertEqual(service.export_state(), state_before)
        self.assertEqual(service.history(), history_before)


if __name__ == "__main__":
    unittest.main()

"""Tests for Redis fixed/sliding-window and multi-key rate limiting."""

from __future__ import annotations

import unittest

from flowforge.adapters import (
    FIXED_WINDOW_SCRIPT,
    MULTI_FIXED_WINDOW_SCRIPT,
    MULTI_SLIDING_WINDOW_SCRIPT,
    SLIDING_WINDOW_SCRIPT,
    MultiRateLimitResult,
    RateLimitResult,
    RateLimitRule,
    RedisRateLimitError,
    RedisRateLimiter,
    RedisValidationError,
)
from tests.fake_redis import FakeRedis


class RateLimiterSetupMixin:
    def setUp(self):
        self.redis = FakeRedis(now=1000.0)
        self.limiter = RedisRateLimiter(
            self.redis,
            namespace="ff",
            clock=lambda: self.redis._now(),
        )


class FixedWindowTests(RateLimiterSetupMixin, unittest.TestCase):
    def test_first_request_allows_and_sets_expiry(self):
        result = self.limiter.check_fixed("api", 3, window_seconds=10)
        self.assertIsInstance(result, RateLimitResult)
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, 2)
        self.assertEqual(result.reset_after, 10.0)
        self.assertEqual(result.limit, 3)
        self.assertEqual(self.redis.get("ff:ratelimit:api"), "1")
        self.assertEqual(self.redis.pttl("ff:ratelimit:api"), 10000)

    def test_requests_consume_until_limit(self):
        results = [self.limiter.check_fixed("api", 2, window_seconds=5) for _ in range(3)]
        self.assertEqual([r.allowed for r in results], [True, True, False])
        self.assertEqual([r.remaining for r in results], [1, 0, 0])

    def test_denied_request_does_not_increment(self):
        for _ in range(2):
            self.limiter.check_fixed("api", 2)
        self.assertFalse(self.limiter.check_fixed("api", 2).allowed)
        self.assertEqual(self.redis.get("ff:ratelimit:api"), "2")

    def test_window_expiry_resets_counter(self):
        self.limiter.check_fixed("api", 1, window_seconds=2)
        denied = self.limiter.check_fixed("api", 1, window_seconds=2)
        self.assertFalse(denied.allowed)
        self.redis.now += 2.1
        allowed = self.limiter.check_fixed("api", 1, window_seconds=2)
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.remaining, 0)

    def test_reset_after_tracks_remaining_ttl(self):
        self.limiter.check_fixed("api", 5, window_seconds=10)
        self.redis.now += 3
        result = self.limiter.check_fixed("api", 5, window_seconds=10)
        self.assertEqual(result.reset_after, 7.0)

    def test_cost_consumes_multiple_units(self):
        result = self.limiter.check_fixed("api", 5, cost=3)
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, 2)
        self.assertEqual(self.redis.get("ff:ratelimit:api"), "3")

    def test_cost_denied_when_insufficient(self):
        self.limiter.check_fixed("api", 5, cost=4)
        result = self.limiter.check_fixed("api", 5, cost=2)
        self.assertFalse(result.allowed)
        self.assertEqual(result.remaining, 0)

    def test_cost_exceeding_limit_rejected_as_validation(self):
        with self.assertRaises(RedisValidationError):
            self.limiter.check_fixed("api", 2, cost=3)

    def test_strategy_dispatch_fixed(self):
        result = self.limiter.check("api", 2, strategy="fixed")
        self.assertTrue(result.allowed)
        self.assertEqual(self.redis.scripts[-1][0], FIXED_WINDOW_SCRIPT)

    def test_allow_alias(self):
        result = self.limiter.allow("api", 2)
        self.assertTrue(result.allowed)

    def test_keys_are_isolated(self):
        self.limiter.check_fixed("a", 1)
        self.assertTrue(self.limiter.check_fixed("b", 1).allowed)
        self.assertFalse(self.limiter.check_fixed("a", 1).allowed)

    def test_validation_of_arguments(self):
        with self.assertRaises(RedisValidationError):
            self.limiter.check_fixed("api", 0)
        with self.assertRaises(RedisValidationError):
            self.limiter.check_fixed("api", 1, window_seconds=0)
        with self.assertRaises(RedisValidationError):
            self.limiter.check_fixed("api", 1, cost=0)
        with self.assertRaises(RedisValidationError):
            self.limiter.check("api", 1, strategy="token")
        with self.assertRaises(RedisValidationError):
            self.limiter.check("bad:key", 1)

    def test_validation_of_constructor_and_clock(self):
        with self.assertRaises(RedisValidationError):
            RedisRateLimiter(None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            RedisRateLimiter(FakeRedis(), namespace="bad namespace")
        with self.assertRaises(RedisValidationError):
            RedisRateLimiter(FakeRedis(), clock="bad")  # type: ignore[arg-type]
        bad = RedisRateLimiter(FakeRedis(), clock=lambda: float("nan"))
        with self.assertRaises(RedisValidationError):
            bad.now_ms()

    def test_unexpected_script_result_raises(self):
        class BadRedis(FakeRedis):
            def eval(self, script, numkeys, *keys_and_args):
                return ["not-an-int"]

        limiter = RedisRateLimiter(BadRedis())
        with self.assertRaises(RedisRateLimitError):
            limiter.check_fixed("api", 1)


class SlidingWindowTests(RateLimiterSetupMixin, unittest.TestCase):
    def test_first_request_allows_and_records_member(self):
        result = self.limiter.check_sliding("api", 2, window_seconds=10)
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, 1)
        self.assertEqual(result.reset_after, 10.0)
        self.assertEqual(len(self.redis.zsets["ff:ratelimit:api"]), 1)

    def test_second_request_and_denial(self):
        self.limiter.check_sliding("api", 2)
        second = self.limiter.check_sliding("api", 2)
        third = self.limiter.check_sliding("api", 2)
        self.assertEqual(second.remaining, 0)
        self.assertFalse(third.allowed)
        self.assertEqual(len(self.redis.zsets["ff:ratelimit:api"]), 2)

    def test_old_entries_expire_sliding_window(self):
        self.limiter.check_sliding("api", 1, window_seconds=5)
        self.assertFalse(self.limiter.check_sliding("api", 1, window_seconds=5).allowed)
        self.redis.now += 5.01
        self.assertTrue(self.limiter.check_sliding("api", 1, window_seconds=5).allowed)

    def test_reset_after_uses_oldest_entry(self):
        self.limiter.check_sliding("api", 2, window_seconds=10)
        self.redis.now += 2
        result = self.limiter.check_sliding("api", 2, window_seconds=10)
        self.assertEqual(result.reset_after, 8.0)

    def test_denied_reset_after_uses_oldest_entry(self):
        self.limiter.check_sliding("api", 1, window_seconds=10)
        self.redis.now += 4
        result = self.limiter.check_sliding("api", 1, window_seconds=10)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reset_after, 6.0)

    def test_cost_records_multiple_members(self):
        result = self.limiter.check_sliding("api", 5, cost=3)
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, 2)
        self.assertEqual(len(self.redis.zsets["ff:ratelimit:api"]), 3)

    def test_sliding_uses_script_constant(self):
        self.limiter.check_sliding("api", 2)
        script, numkeys, args = self.redis.scripts[-1]
        self.assertEqual(script, SLIDING_WINDOW_SCRIPT)
        self.assertEqual(numkeys, 1)
        self.assertEqual(args[:4], ("ff:ratelimit:api", 2, 60000, 1))
        self.assertEqual(args[4], 1000000)
        self.assertIsInstance(args[5], str)

    def test_dispatch_sliding_and_invalid_strategy(self):
        self.assertTrue(self.limiter.check("api", 2, strategy="SLIDING").allowed)
        with self.assertRaises(RedisValidationError):
            self.limiter.check("api", 2, strategy="window")

    def test_sliding_validation(self):
        with self.assertRaises(RedisValidationError):
            self.limiter.check_sliding("api", 1, cost=2)
        with self.assertRaises(RedisValidationError):
            self.limiter.check_sliding("api", 1, window_seconds=-1)

    def test_equal_timestamp_expires_at_window_boundary(self):
        self.limiter.check_sliding("api", 2, window_seconds=1)
        self.redis.now += 1.0
        result = self.limiter.check_sliding("api", 2, window_seconds=1)
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, 1)


class MultiKeyRateLimitTests(RateLimiterSetupMixin, unittest.TestCase):
    def test_mapping_rules_allow_all_dimensions(self):
        rules = {"global": 100, "user-alice": 10, "workflow-1": 20}
        result = self.limiter.check_many(rules, window_seconds=60)
        self.assertIsInstance(result, MultiRateLimitResult)
        self.assertTrue(result.allowed)
        self.assertIsNone(result.failed_key)
        self.assertEqual(set(result.results), set(rules))
        for key, limit in rules.items():
            self.assertEqual(result.results[key].remaining, limit - 1)
            self.assertTrue(result.results[key].allowed)
        self.assertEqual(self.redis.get("ff:ratelimit:global"), "1")
        self.assertEqual(self.redis.get("ff:ratelimit:user-alice"), "1")
        self.assertEqual(self.redis.get("ff:ratelimit:workflow-1"), "1")

    def test_mapping_rules_deny_when_one_dimension_exhausted(self):
        self.limiter.check_many({"global": 10, "user-a": 1})
        result = self.limiter.check_many({"global": 10, "user-a": 1})
        self.assertFalse(result.allowed)
        self.assertEqual(result.failed_key, "user-a")
        self.assertFalse(result.results["user-a"].allowed)
        self.assertTrue(result.results["global"].allowed)

    def test_failed_check_is_atomic_and_leaves_other_counters_untouched(self):
        self.limiter.check_many({"global": 10, "user-a": 1})
        before_global = self.redis.get("ff:ratelimit:global")
        result = self.limiter.check_many({"global": 10, "user-a": 1})
        self.assertFalse(result.allowed)
        self.assertEqual(self.redis.get("ff:ratelimit:global"), before_global)

    def test_rule_sequence_with_custom_windows(self):
        rules = [
            RateLimitRule("global", 100, 60),
            RateLimitRule("user-a", 10, 60),
            RateLimitRule("workflow-1", 20, 60),
        ]
        result = self.limiter.check_many(rules)
        self.assertTrue(result.allowed)
        self.assertEqual(tuple(result.results), ("global", "user-a", "workflow-1"))

    def test_rule_sequence_uses_default_window_when_none(self):
        rules = [RateLimitRule("global", 10), RateLimitRule("user-a", 5)]
        result = self.limiter.check_many(rules, window_seconds=30)
        self.assertEqual(result.results["global"].window_seconds, 30.0)

    def test_cost_applied_to_all_dimensions(self):
        result = self.limiter.check_many({"global": 10, "user-a": 5}, cost=3)
        self.assertTrue(result.allowed)
        self.assertEqual(self.redis.get("ff:ratelimit:global"), "3")
        self.assertEqual(self.redis.get("ff:ratelimit:user-a"), "3")
        self.assertEqual(result.results["global"].remaining, 7)

    def test_denied_result_reports_first_failing_rule_index(self):
        self.redis.set("ff:ratelimit:global", "2", px=60000)
        result = self.limiter.check_many({"global": 3, "user-a": 5}, cost=2)
        self.assertFalse(result.allowed)
        self.assertEqual(result.failed_key, "global")
        self.assertEqual(result.results["global"].remaining, 0)

    def test_fixed_multi_script_is_used(self):
        self.limiter.check_many({"global": 2, "user-a": 2})
        script, numkeys, args = self.redis.scripts[-1]
        self.assertEqual(script, MULTI_FIXED_WINDOW_SCRIPT)
        self.assertEqual(numkeys, 2)
        self.assertEqual(args[:4], ("ff:ratelimit:global", "ff:ratelimit:user-a", 1, 60000))

    def test_sliding_multi_allows_and_counts(self):
        result = self.limiter.check_many(
            {"global": 3, "user-a": 2},
            strategy="sliding",
            window_seconds=10,
        )
        self.assertTrue(result.allowed)
        self.assertEqual(result.results["user-a"].remaining, 1)
        self.assertEqual(len(self.redis.zsets["ff:ratelimit:global"]), 1)
        self.assertEqual(self.redis.scripts[-1][0], MULTI_SLIDING_WINDOW_SCRIPT)

    def test_sliding_multi_denies_and_rolls_back(self):
        self.limiter.check_many({"global": 2, "user-a": 1}, strategy="sliding")
        result = self.limiter.check_many({"global": 2, "user-a": 1}, strategy="sliding")
        self.assertFalse(result.allowed)
        self.assertEqual(result.failed_key, "user-a")
        self.assertTrue(result.results["global"].allowed)
        self.assertEqual(len(self.redis.zsets["ff:ratelimit:global"]), 1)

    def test_sliding_multi_cost(self):
        result = self.limiter.check_many(
            {"global": 4, "workflow": 3},
            strategy="sliding",
            cost=2,
        )
        self.assertTrue(result.allowed)
        self.assertEqual(result.results["global"].remaining, 2)
        self.assertEqual(result.results["workflow"].remaining, 1)

    def test_multi_validation(self):
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many({})
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many({"a": 1, "b": 1}, cost=2)
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many({"bad:key": 1})
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many("rules")  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many({"a": 1, "": 2})

    def test_multi_duplicate_rule_keys_rejected(self):
        rules = [RateLimitRule("a", 1), RateLimitRule("a", 2)]
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many(rules)

    def test_multi_rejects_mixed_windows(self):
        rules = [RateLimitRule("a", 1, 10), RateLimitRule("b", 2, 20)]
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many(rules)

    def test_multi_rejects_bad_rule_types(self):
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many([RateLimitRule("a", 1), "b"])  # type: ignore[list-item]
        with self.assertRaises(RedisValidationError):
            self.limiter.check_many({"a": 1}, strategy="bad")

    def test_rate_limit_rule_validation(self):
        with self.assertRaises(RedisValidationError):
            RateLimitRule("bad:key", 1)
        with self.assertRaises(RedisValidationError):
            RateLimitRule("a", 0)
        with self.assertRaises(RedisValidationError):
            RateLimitRule("a", 1, 0)

    def test_result_aliases_and_key_property(self):
        result = self.limiter.check_fixed("api", 2, window_seconds=3)
        self.assertEqual(result.reset_after_seconds, result.reset_after)
        self.assertEqual(result.key, "ff:ratelimit:api")

    def test_multi_sliding_denied_reports_reset_after(self):
        self.limiter.check_many({"global": 2, "user": 1}, strategy="sliding", window_seconds=10)
        self.redis.now += 4
        result = self.limiter.check_many(
            {"global": 2, "user": 1}, strategy="sliding", window_seconds=10
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.results["user"].reset_after, 6.0)
        self.assertEqual(result.results["global"].reset_after, 6.0)


if __name__ == "__main__":
    unittest.main()

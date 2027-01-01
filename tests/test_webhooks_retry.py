"""Tests for retry backoff bounds, jitter determinism, and Retry-After parsing."""

from __future__ import annotations

import random
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.webhooks import (
    DEFAULT_RETRYABLE_STATUS_CODES,
    RetryPolicy,
    WebhookValidationError,
    is_retryable_status,
    parse_retry_after,
    retry_after_seconds,
)

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class RetryPolicyValidationTests(unittest.TestCase):
    def test_defaults(self) -> None:
        policy = RetryPolicy()
        self.assertEqual(policy.base_delay_seconds, 1.0)
        self.assertEqual(policy.max_delay_seconds, 300.0)
        self.assertEqual(policy.max_attempts, 5)
        self.assertEqual(policy.base, 1.0)
        self.assertEqual(policy.cap, 300.0)
        self.assertEqual(policy.retryable_status_codes, DEFAULT_RETRYABLE_STATUS_CODES)
        self.assertIn(408, policy.retryable_status_codes)
        self.assertIn(429, policy.retryable_status_codes)
        for status in range(500, 600):
            self.assertIn(status, policy.retryable_status_codes)

    def test_invalid_configuration_matrix(self) -> None:
        cases = (
            {"base_delay_seconds": 0},
            {"base_delay_seconds": -1},
            {"base_delay_seconds": True},
            {"base_delay_seconds": float("nan")},
            {"max_delay_seconds": 0},
            {"max_delay_seconds": 0.5, "base_delay_seconds": 1},
            {"max_delay_seconds": float("inf")},
            {"max_attempts": 0},
            {"max_attempts": 21},
            {"max_attempts": True},
            {"retryable_status_codes": "500"},
            {"retryable_status_codes": [99]},
            {"retryable_status_codes": [600]},
            {"retryable_status_codes": [True]},
            {"retryable_status_codes": ["500"]},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    RetryPolicy(**kwargs)  # type: ignore[arg-type]

    def test_custom_status_codes_round_trip(self) -> None:
        policy = RetryPolicy(retryable_status_codes=frozenset({408, 425, 503}))
        restored = RetryPolicy.from_dict(policy.to_dict())
        self.assertEqual(restored, policy)
        self.assertTrue(restored.is_retryable_status(425))
        self.assertFalse(is_retryable_status(429, restored))
        raw = policy.to_dict()
        raw["unknown"] = 1
        with self.assertRaises(WebhookValidationError):
            RetryPolicy.from_dict(raw)
        with self.assertRaises(WebhookValidationError):
            RetryPolicy.from_dict({"retryable_status_codes": "500"})  # type: ignore[dict-item]


class RetryStatusClassificationTests(unittest.TestCase):
    RETRYABLE = (408, 429, 500, 501, 502, 503, 504, 599)
    PERMANENT = (400, 401, 403, 404, 405, 409, 410, 418, 422, 451)

    def test_retryable_statuses(self) -> None:
        for status in self.RETRYABLE:
            with self.subTest(status=status):
                self.assertTrue(is_retryable_status(status))

    def test_permanent_statuses(self) -> None:
        for status in self.PERMANENT:
            with self.subTest(status=status):
                self.assertFalse(is_retryable_status(status))

    def test_success_and_redirect_statuses_are_not_retryable(self) -> None:
        for status in (200, 201, 204, 301, 302, 304):
            with self.subTest(status=status):
                self.assertFalse(is_retryable_status(status))

    def test_full_range_matches_set(self) -> None:
        for status in range(100, 600):
            expected = status == 408 or status == 429 or 500 <= status < 600
            self.assertEqual(is_retryable_status(status), expected)

    def test_invalid_status_code(self) -> None:
        for status in (True, "500", 500.0, None):
            with self.subTest(status=status):
                with self.assertRaises(WebhookValidationError):
                    is_retryable_status(status)  # type: ignore[arg-type]


class BackoffTests(unittest.TestCase):
    def test_exponential_caps_and_bound(self) -> None:
        policy = RetryPolicy(base_delay_seconds=2, max_delay_seconds=30, max_attempts=8)
        expected = (2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0)
        for attempt, cap in enumerate(expected, start=1):
            with self.subTest(attempt=attempt):
                self.assertEqual(policy.backoff_cap(attempt), cap)
                for _ in range(100):
                    delay = policy.delay_seconds(attempt, rng=random.Random(attempt * 1000 + _))
                    self.assertGreaterEqual(delay, 0.0)
                    self.assertLessEqual(delay, cap)

    def test_small_base_and_large_attempt_overflow_guard(self) -> None:
        policy = RetryPolicy(base_delay_seconds=0.01, max_delay_seconds=10)
        self.assertEqual(policy.backoff_cap(1), 0.01)
        self.assertEqual(policy.backoff_cap(11), 10.0)
        self.assertEqual(policy.backoff_cap(10_000), 10.0)

    def test_invalid_attempts_raise(self) -> None:
        policy = RetryPolicy()
        for attempt in (0, -1, True, "1"):
            with self.subTest(attempt=attempt):
                with self.assertRaises(WebhookValidationError):
                    policy.backoff_cap(attempt)  # type: ignore[arg-type]
                with self.assertRaises(WebhookValidationError):
                    policy.delay_seconds(attempt)  # type: ignore[arg-type]

    def test_deterministic_jitter_with_seeded_random(self) -> None:
        policy = RetryPolicy(base_delay_seconds=10, max_delay_seconds=100)
        first = RetryPolicy().delay_seconds  # exercise different policy
        values_a = [policy.delay_seconds(3, rng=random.Random(42)) for _ in range(1)]
        values_b = [policy.delay_seconds(3, rng=random.Random(42)) for _ in range(1)]
        self.assertEqual(values_a, values_b)
        rng_a = random.Random("seed")
        rng_b = random.Random("seed")
        self.assertEqual(
            [policy.delay_seconds(i, rng=rng_a) for i in range(1, 11)],
            [policy.delay_seconds(i, rng=rng_b) for i in range(1, 11)],
        )
        self.assertIsNotNone(first)

    def test_deterministic_jitter_with_integer_seed(self) -> None:
        policy = RetryPolicy(base_delay_seconds=5, max_delay_seconds=100)
        self.assertEqual(
            policy.delay_seconds(4, rng=123),
            policy.delay_seconds(4, rng=123),
        )

    def test_callable_rng_is_clamped(self) -> None:
        policy = RetryPolicy(base_delay_seconds=10, max_delay_seconds=100)
        self.assertEqual(policy.delay_seconds(1, rng=lambda: 0.0), 0.0)
        self.assertEqual(policy.delay_seconds(1, rng=lambda: 1.0), 10.0)
        self.assertEqual(policy.delay_seconds(1, rng=lambda: -5.0), 0.0)
        self.assertEqual(policy.delay_seconds(1, rng=lambda: 5.0), 10.0)
        self.assertEqual(policy.delay_seconds(1, rng=lambda: 0.25), 2.5)

    def test_object_rng_variants(self) -> None:
        policy = RetryPolicy(base_delay_seconds=8, max_delay_seconds=100)

        class UniformRng:
            def uniform(self, low: float, high: float) -> float:
                return (low + high) / 2

        class RandomRng:
            def random(self) -> float:
                return 0.5

        self.assertEqual(policy.delay_seconds(1, rng=UniformRng()), 4.0)
        self.assertEqual(policy.delay_seconds(1, rng=RandomRng()), 4.0)

    def test_invalid_rng_rejected(self) -> None:
        policy = RetryPolicy()
        for rng in (object(), lambda: float("nan"), lambda: "0.5"):
            with self.subTest(rng=rng):
                with self.assertRaises(WebhookValidationError):
                    policy.delay_seconds(1, rng=rng)

    def test_should_retry(self) -> None:
        policy = RetryPolicy(max_attempts=3)
        self.assertTrue(policy.should_retry(0))
        self.assertTrue(policy.should_retry(2))
        self.assertFalse(policy.should_retry(3))
        self.assertFalse(policy.should_retry(1, retryable=False))
        with self.assertRaises(WebhookValidationError):
            policy.should_retry(-1)


class RetryAfterParsingTests(unittest.TestCase):
    def test_numeric_seconds(self) -> None:
        cases = (("0", 0.0), ("5", 5.0), ("12.5", 12.5), (" 30 ", 30.0), (10, 10.0), (2.5, 2.5), (b"7", 7.0))
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value, now=NOW), expected)
                self.assertEqual(parse_retry_after(value, now=NOW), expected)

    def test_http_date_future_and_past(self) -> None:
        future = NOW + timedelta(seconds=90)
        value = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(retry_after_seconds(value, now=NOW), 90.0)
        past = (NOW - timedelta(seconds=90)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(retry_after_seconds(past, now=NOW), 0.0)

    def test_http_date_with_other_weekday_case_and_whitespace(self) -> None:
        value = "  Fri, 01 Jan 2027 12:05:00 GMT  "
        self.assertEqual(retry_after_seconds(value, now=NOW), 300.0)
        value = "Fri, 01 Jan 2027 12:05:00 +0000"
        self.assertEqual(retry_after_seconds(value, now=NOW), 300.0)

    def test_missing_and_invalid_values_return_none(self) -> None:
        for value in (
            None,
            "",
            "   ",
            "-1",
            "not-a-date",
            "NaN",
            "inf",
            True,
            float("nan"),
            -5,
            b"\xff",
            object(),
        ):
            with self.subTest(value=value):
                self.assertIsNone(retry_after_seconds(value, now=NOW))

    def test_next_delay_honors_retry_after_over_jitter(self) -> None:
        policy = RetryPolicy(base_delay_seconds=1, max_delay_seconds=10)
        delay = policy.next_delay(
            1,
            rng=lambda: 1.0,
            retry_after="7",
            now=NOW,
        )
        self.assertEqual(delay, 7.0)
        delay = policy.next_delay(
            1,
            rng=lambda: 0.5,
            retry_after="bad",
            now=NOW,
        )
        self.assertEqual(delay, 0.5)

    def test_next_delay_http_date_retry_after(self) -> None:
        policy = RetryPolicy()
        value = (NOW + timedelta(seconds=42)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(policy.next_delay(1, rng=lambda: 1.0, retry_after=value, now=NOW), 42.0)


if __name__ == "__main__":
    unittest.main()

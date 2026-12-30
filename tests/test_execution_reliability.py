"""Standard-library tests for execution reliability primitives."""

from __future__ import annotations

import math
import random
import threading
import time
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.domain.errors import FlowForgeError
from flowforge.execution import (
    BackoffStrategy,
    Bulkhead,
    BulkheadRejectedError,
    BulkheadStateError,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    CircuitStateChange,
    ErrorClassification,
    ExecutionValidationError,
    RetryBudget,
    RetryDecision,
    RetryPolicy,
    RetryStrategy,
    TimeoutPolicy,
    extract_retry_after,
    parse_retry_after,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeMonotonicClock:
    def __init__(self, start: float = 0.0) -> None:
        self.current = start
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += seconds


class FakeDatetimeClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += timedelta(seconds=seconds)


class TransientError(Exception):
    def __init__(
        self,
        message: str = "temporary failure",
        *,
        code: object = None,
        status_code: object = None,
        retry_after: object = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after


class DenyError(TransientError):
    pass


class HttpLikeError(Exception):
    def __init__(self, status_code: int, message: str = "http failure") -> None:
        super().__init__(message)
        self.status_code = status_code


class ResponseStub:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


class ResponseError(Exception):
    def __init__(self, response: ResponseStub) -> None:
        super().__init__("response error")
        self.response = response


class RandomOnlyStub:
    def __init__(self, values: list[float]) -> None:
        self._values = iter(values)

    def random(self) -> float:
        return next(self._values)


class RetryPolicyValidationTests(unittest.TestCase):
    def test_strategy_accepts_enum_strings_and_aliases(self) -> None:
        policy = RetryPolicy(strategy="fixed", base_delay=2, max_delay=5)
        self.assertIs(policy.strategy, RetryStrategy.FIXED)
        self.assertIs(BackoffStrategy, RetryStrategy)
        self.assertEqual(
            RetryPolicy(strategy="EXPONENTIAL_FULL_JITTER").strategy,
            RetryStrategy.EXPONENTIAL_FULL_JITTER,
        )
        with self.assertRaises(FrozenInstanceError):
            policy.base_delay = 1.0  # type: ignore[misc]

    def test_rejects_invalid_delay_multiplier_attempts_and_elapsed(self) -> None:
        cases = [
            {"base_delay": -1.0},
            {"base_delay": math.inf},
            {"max_delay": -1.0},
            {"max_delay": math.nan},
            {"multiplier": 0.9},
            {"max_attempts": 0},
            {"max_attempts": True},
            {"max_elapsed": -1.0},
            {"max_elapsed": math.inf},
            {"strategy": "unknown-strategy"},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    RetryPolicy(**kwargs)

    def test_rejects_invalid_classification_configuration(self) -> None:
        cases: list[dict[str, Any]] = [
            {"retryable_exception_types": "TimeoutError"},
            {"retryable_exception_types": ["", "OK"]},
            {"non_retryable_error_codes": [1]},
            {"retryable_status_codes": [99]},
            {"retryable_status_codes": [600]},
            {"retryable_status_ranges": [(599, 500)]},
            {"non_retryable_status_ranges": [(200, 999)]},
            {"retry_unknown": "yes"},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    RetryPolicy(**kwargs)


class RetryBackoffTests(unittest.TestCase):
    def test_fixed_strategy_returns_capped_base_delay(self) -> None:
        policy = RetryPolicy(strategy=RetryStrategy.FIXED, base_delay=2.5, max_delay=2.0)
        self.assertEqual(policy.next_delay(1), 2.0)
        self.assertEqual(policy.next_delay(20), 2.0)
        policy = RetryPolicy(strategy=RetryStrategy.FIXED, base_delay=2.5, max_delay=10.0)
        self.assertEqual(policy.next_delay(1), 2.5)

    def test_linear_strategy_grows_linearly_and_caps(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.LINEAR,
            base_delay=1.5,
            max_delay=5.0,
            multiplier=9.0,
        )
        self.assertEqual(
            [policy.next_delay(attempt) for attempt in (1, 2, 3, 4, 10)],
            [1.5, 3.0, 4.5, 5.0, 5.0],
        )

    def test_exponential_strategy_grows_and_caps(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.EXPONENTIAL,
            base_delay=0.5,
            multiplier=3.0,
            max_delay=10.0,
        )
        self.assertEqual(
            [policy.next_delay(attempt) for attempt in range(1, 6)],
            [0.5, 1.5, 4.5, 10.0, 10.0],
        )

    def test_full_jitter_is_bounded_and_seed_deterministic(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.EXPONENTIAL_FULL_JITTER,
            base_delay=1.0,
            multiplier=2.0,
            max_delay=20.0,
        )
        rng_a = random.Random(1234)
        rng_b = random.Random(1234)
        values_a = [policy.next_delay(attempt, rng=rng_a) for attempt in range(1, 25)]
        values_b = [policy.next_delay(attempt, rng=rng_b) for attempt in range(1, 25)]
        self.assertEqual(values_a, values_b)
        for attempt, value in enumerate(values_a, start=1):
            cap = min(20.0, 2.0 ** (attempt - 1))
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, cap)

    def test_full_jitter_cap_honors_max_delay(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.EXPONENTIAL_FULL_JITTER,
            base_delay=10.0,
            max_delay=3.0,
        )
        rng = random.Random(7)
        for _ in range(20):
            self.assertLessEqual(policy.next_delay(5, rng=rng), 3.0)

    def test_decorrelated_jitter_first_delay_is_base_and_then_bounded(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.DECORRELATED_JITTER,
            base_delay=1.0,
            multiplier=2.0,
            max_delay=12.0,
        )
        self.assertEqual(policy.next_delay(1, rng=random.Random(1)), 1.0)
        rng_a = random.Random(99)
        rng_b = random.Random(99)
        values_a = [policy.next_delay(attempt, rng=rng_a) for attempt in range(2, 12)]
        values_b = [policy.next_delay(attempt, rng=rng_b) for attempt in range(2, 12)]
        self.assertEqual(values_a, values_b)
        for value in values_a:
            self.assertGreaterEqual(value, 1.0)
            self.assertLessEqual(value, 12.0)

    def test_decorrelated_jitter_caps_when_base_exceeds_max(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.DECORRELATED_JITTER,
            base_delay=50.0,
            max_delay=2.0,
        )
        for attempt in range(1, 6):
            self.assertEqual(policy.next_delay(attempt, rng=random.Random(3)), 2.0)

    def test_zero_base_or_zero_max_yields_zero(self) -> None:
        for strategy in RetryStrategy:
            with self.subTest(strategy=strategy):
                policy = RetryPolicy(
                    strategy=strategy,
                    base_delay=0.0,
                    max_delay=10.0,
                    multiplier=2.0,
                )
                self.assertEqual(policy.next_delay(3, rng=random.Random(1)), 0.0)
                capped = RetryPolicy(
                    strategy=strategy,
                    base_delay=5.0,
                    max_delay=0.0,
                )
                self.assertEqual(capped.next_delay(3, rng=random.Random(1)), 0.0)

    def test_next_delay_validates_attempt_and_elapsed(self) -> None:
        policy = RetryPolicy()
        for attempt in (0, -1, True, 1.5):
            with self.subTest(attempt=attempt):
                with self.assertRaises(ExecutionValidationError):
                    policy.next_delay(attempt)  # type: ignore[arg-type]
        for elapsed in (-0.1, math.nan, True):
            with self.subTest(elapsed=elapsed):
                with self.assertRaises(ExecutionValidationError):
                    policy.next_delay(1, elapsed)  # type: ignore[arg-type]

    def test_next_delay_respects_max_elapsed_remaining_budget(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.FIXED,
            base_delay=5.0,
            max_delay=10.0,
            max_elapsed=8.0,
        )
        self.assertEqual(policy.next_delay(1, 0.0), 5.0)
        self.assertEqual(policy.next_delay(1, 5.5), 2.5)
        self.assertEqual(policy.next_delay(1, 8.0), 0.0)
        self.assertEqual(policy.next_delay(1, 100.0), 0.0)

    def test_rng_with_only_random_method_is_supported(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.EXPONENTIAL_FULL_JITTER,
            base_delay=4.0,
            max_delay=4.0,
        )
        value = policy.next_delay(1, rng=RandomOnlyStub([0.25]))
        self.assertEqual(value, 1.0)

    def test_invalid_rng_is_rejected(self) -> None:
        policy = RetryPolicy(strategy=RetryStrategy.EXPONENTIAL_FULL_JITTER)
        with self.assertRaises(ExecutionValidationError):
            policy.next_delay(1, rng=object())  # type: ignore[arg-type]


class RetryAfterTests(unittest.TestCase):
    def test_parse_numeric_seconds_strings_and_timedelta(self) -> None:
        self.assertEqual(parse_retry_after(3), 3.0)
        self.assertEqual(parse_retry_after(1.5), 1.5)
        self.assertEqual(parse_retry_after(" 7 "), 7.0)
        self.assertEqual(parse_retry_after("0.25"), 0.25)
        self.assertEqual(parse_retry_after(timedelta(seconds=4)), 4.0)

    def test_parse_negative_values_clamp_to_zero(self) -> None:
        self.assertEqual(parse_retry_after(-5), 0.0)
        self.assertEqual(parse_retry_after("-2.5"), 0.0)
        self.assertEqual(parse_retry_after(timedelta(seconds=-1)), 0.0)

    def test_parse_http_date_relative_to_now(self) -> None:
        self.assertEqual(
            parse_retry_after("Thu, 01 Jan 2026 12:00:05 GMT", now=NOW),
            5.0,
        )
        self.assertEqual(
            parse_retry_after("Thu, 01 Jan 2026 11:59:55 GMT", now=NOW),
            0.0,
        )

    def test_parse_malformed_values_return_none(self) -> None:
        for value in (None, True, "", "   ", "not-a-date", math.nan, math.inf, object()):
            with self.subTest(value=value):
                self.assertIsNone(parse_retry_after(value))

    def test_extract_retry_after_from_exception_attributes_and_headers(self) -> None:
        self.assertEqual(extract_retry_after(TransientError(retry_after=4.5)), 4.5)
        headers_error = TransientError()
        headers_error.headers = {"Retry-After": "6"}  # type: ignore[attr-defined]
        self.assertEqual(extract_retry_after(headers_error), 6.0)
        response_error = ResponseError(ResponseStub(503, {"retry-after": "2"}))
        self.assertEqual(extract_retry_after(response_error), 2.0)

    def test_extract_retry_after_from_mapping_and_details(self) -> None:
        self.assertEqual(extract_retry_after({"retry_after": "3"}), 3.0)
        self.assertEqual(extract_retry_after({"headers": {"Retry-After": "5"}}), 5.0)
        self.assertEqual(
            extract_retry_after({"details": {"retry_after_seconds": 7}}),
            7.0,
        )
        self.assertEqual(
            extract_retry_after({"details": {"headers": {"RETRY-AFTER": "9"}}}),
            9.0,
        )

    def test_next_delay_uses_retry_after_as_floor_and_honors_cap(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.FIXED,
            base_delay=1.0,
            max_delay=5.0,
        )
        self.assertEqual(policy.next_delay(1, retry_after=3.0), 3.0)
        self.assertEqual(policy.next_delay(1, retry_after=12.0), 5.0)
        self.assertEqual(policy.next_delay(1, retry_after=0.25), 1.0)

    def test_next_delay_parses_http_date_hint_with_now(self) -> None:
        policy = RetryPolicy(strategy=RetryStrategy.FIXED, base_delay=1.0, max_delay=30.0)
        delay = policy.next_delay(
            1,
            retry_after="Thu, 01 Jan 2026 12:00:04 GMT",
            now=NOW,
        )
        self.assertEqual(delay, 4.0)

    def test_next_delay_accepts_mapping_hint(self) -> None:
        policy = RetryPolicy(strategy=RetryStrategy.FIXED, base_delay=1.0, max_delay=30.0)
        self.assertEqual(policy.next_delay(1, retry_after={"headers": {"Retry-After": "5"}}), 5.0)

    def test_should_retry_uses_retry_after_hint(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.FIXED,
            base_delay=1.0,
            max_delay=10.0,
            max_attempts=4,
        )
        decision = policy.should_retry(1, 0.0, TransientError(retry_after=6.0))
        self.assertTrue(decision.retry)
        self.assertEqual(decision.delay, 6.0)
        self.assertEqual(decision.retry_after, 6.0)


class RetryClassificationTests(unittest.TestCase):
    def test_default_retryable_exception_types_include_timeouts_and_connections(self) -> None:
        policy = RetryPolicy()
        for error in (TimeoutError("slow"), ConnectionError("reset"), ConnectionResetError()):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(policy.is_retryable(error))

    def test_exception_subclass_matches_mro_type_name(self) -> None:
        class CustomTimeout(TimeoutError):
            pass

        policy = RetryPolicy()
        classification = policy.classify_error(CustomTimeout("late"))
        self.assertTrue(classification.retryable)
        self.assertEqual(classification.reason, "retryable_exception_type")
        self.assertEqual(classification.error_type, "CustomTimeout")

    def test_default_non_retryable_types_and_custom_allowlist(self) -> None:
        policy = RetryPolicy()
        self.assertFalse(policy.is_retryable(ValueError("bad input")))
        allow = RetryPolicy(
            retryable_exception_types=frozenset({"CustomOops"}),
            non_retryable_exception_types=frozenset(),
        )
        self.assertTrue(allow.classify_error(type("CustomOops", (Exception,), {})()).retryable)

    def test_non_retryable_type_denylist_wins_over_allowlist(self) -> None:
        policy = RetryPolicy(
            retryable_exception_types=frozenset({"HybridError", "TimeoutError"}),
            non_retryable_exception_types=frozenset({"HybridError"}),
        )
        error = type("HybridError", (TimeoutError,), {})()
        classification = policy.classify_error(error)
        self.assertFalse(classification.retryable)
        self.assertEqual(classification.reason, "non_retryable_exception_type")

    def test_error_code_allowlist_and_case_insensitive_matching(self) -> None:
        policy = RetryPolicy(
            retryable_exception_types=frozenset(),
            retryable_error_codes=frozenset({"transient_code"}),
            non_retryable_exception_types=frozenset(),
        )
        classification = policy.classify_error(TransientError(code="TRANSIENT_CODE"))
        self.assertTrue(classification.retryable)
        self.assertEqual(classification.error_code, "TRANSIENT_CODE")
        self.assertEqual(classification.reason, "retryable_error_code")

    def test_non_retryable_error_code_denylist_wins(self) -> None:
        policy = RetryPolicy(
            retryable_exception_types=frozenset({"TimeoutError"}),
            retryable_error_codes=frozenset({"PERMANENT"}),
            non_retryable_error_codes=frozenset({"PERMANENT"}),
            non_retryable_exception_types=frozenset(),
        )
        classification = policy.classify_error(TransientError(code="PERMANENT"))
        self.assertFalse(classification.retryable)
        self.assertEqual(classification.reason, "non_retryable_error_code")

    def test_http_status_ranges_and_default_non_retryable_codes(self) -> None:
        policy = RetryPolicy()
        for status in (408, 429, 500, 503, 599):
            with self.subTest(status=status):
                self.assertTrue(policy.is_retryable(HttpLikeError(status)))
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                self.assertFalse(policy.is_retryable(HttpLikeError(status)))
        self.assertEqual(
            policy.classify_error(HttpLikeError(503)).reason,
            "retryable_status",
        )

    def test_status_extracted_from_response_mapping_and_integer_code(self) -> None:
        policy = RetryPolicy()
        self.assertTrue(policy.is_retryable(ResponseError(ResponseStub(502))))
        self.assertTrue(policy.is_retryable({"status_code": 429}))
        self.assertFalse(policy.is_retryable({"status": "404"}))

        class IntCodeError(Exception):
            code = 503

        classification = policy.classify_error(IntCodeError())
        self.assertTrue(classification.retryable)
        self.assertEqual(classification.status_code, 503)

    def test_non_retryable_status_denylist_wins_over_retryable_range(self) -> None:
        policy = RetryPolicy(
            retryable_status_ranges=((500, 599),),
            non_retryable_status_ranges=((500, 550),),
        )
        self.assertFalse(policy.is_retryable(HttpLikeError(503)))
        self.assertTrue(policy.is_retryable(HttpLikeError(551)))

    def test_unknown_error_uses_retry_unknown_switch(self) -> None:
        class MysteriousError(Exception):
            pass

        self.assertFalse(RetryPolicy().is_retryable(MysteriousError("?")))
        policy = RetryPolicy(retry_unknown=True)
        classification = policy.classify_error(MysteriousError("?"))
        self.assertTrue(classification.retryable)
        self.assertEqual(classification.reason, "retry_unknown")

    def test_should_retry_exhausts_attempts_and_elapsed_budgets(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.FIXED,
            base_delay=2.0,
            max_attempts=3,
            max_elapsed=5.0,
        )
        exhausted_attempts = policy.should_retry(3, 0.0, TimeoutError())
        self.assertFalse(exhausted_attempts.retry)
        self.assertFalse(exhausted_attempts.should_retry)
        self.assertEqual(exhausted_attempts.reason, "max_attempts_exhausted")

        exhausted_elapsed = policy.should_retry(1, 5.0, TimeoutError())
        self.assertFalse(exhausted_elapsed.retry)
        self.assertEqual(exhausted_elapsed.reason, "max_elapsed_exceeded")

        too_long = policy.should_retry(1, 4.0, TimeoutError())
        self.assertFalse(too_long.retry)
        self.assertEqual(too_long.reason, "max_elapsed_exceeded")

    def test_should_retry_rejects_non_retryable_error_with_classification_reason(self) -> None:
        policy = RetryPolicy()
        decision = policy.should_retry(1, 0.0, ValueError("bad"))
        self.assertIsInstance(decision, RetryDecision)
        self.assertFalse(decision.retry)
        self.assertEqual(decision.reason, "non_retryable_exception_type")
        self.assertIsNotNone(decision.classification)

    def test_should_retry_returns_delay_and_metadata_for_retryable_error(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.EXPONENTIAL,
            base_delay=1.0,
            multiplier=2.0,
            max_delay=8.0,
            max_attempts=5,
            max_elapsed=20.0,
        )
        decision = policy.should_retry(2, 3.0, TimeoutError("late"))
        self.assertTrue(decision.retry)
        self.assertEqual(decision.reason, "retryable_exception_type")
        self.assertEqual(decision.delay, 2.0)
        self.assertEqual(decision.attempt, 2)
        self.assertEqual(decision.elapsed, 3.0)
        self.assertEqual(decision.classification.error_type, "TimeoutError")
        self.assertTrue(decision.to_dict()["retry"])

    def test_should_retry_elapsed_rejects_delay_that_reaches_deadline(self) -> None:
        policy = RetryPolicy(
            strategy=RetryStrategy.FIXED,
            base_delay=1.0,
            max_attempts=5,
            max_elapsed=4.0,
        )
        self.assertTrue(policy.should_retry(1, 2.0, TimeoutError()).retry)
        decision = policy.should_retry(1, 3.0, TimeoutError())
        self.assertFalse(decision.retry)
        self.assertEqual(decision.reason, "max_elapsed_exceeded")

    def test_should_retry_validates_arguments(self) -> None:
        policy = RetryPolicy()
        with self.assertRaises(ExecutionValidationError):
            policy.should_retry(0, 0.0, TimeoutError())
        with self.assertRaises(ExecutionValidationError):
            policy.should_retry(1, -1.0, TimeoutError())


class RetryBudgetTests(unittest.TestCase):
    def test_initial_tokens_withdrawals_and_denials(self) -> None:
        clock = FakeMonotonicClock(100.0)
        budget = RetryBudget(
            min_retries_per_window=2.0,
            window_seconds=10.0,
            percent_can_retry=0.2,
            clock=clock,
        )
        self.assertTrue(budget.try_withdraw())
        self.assertTrue(budget.try_acquire())
        self.assertFalse(budget.withdraw())
        stats = budget.stats()
        self.assertEqual(stats.withdrawals, 2)
        self.assertEqual(stats.denials, 1)
        self.assertAlmostEqual(stats.tokens, 0.0)

    def test_tokens_refill_over_window_and_cap_at_capacity(self) -> None:
        clock = FakeMonotonicClock(0.0)
        budget = RetryBudget(
            min_retries_per_window=4.0,
            window_seconds=8.0,
            percent_can_retry=0.0,
            max_tokens=5.0,
            clock=clock,
        )
        for _ in range(4):
            self.assertTrue(budget.try_withdraw())
        self.assertFalse(budget.try_withdraw())
        clock.advance(4.0)
        self.assertAlmostEqual(budget.tokens, 2.0)
        clock.advance(100.0)
        stats = budget.stats()
        self.assertAlmostEqual(stats.tokens, 5.0)
        self.assertGreater(stats.refilled_tokens, 0.0)

    def test_successes_deposit_percent_tokens(self) -> None:
        clock = FakeMonotonicClock(0.0)
        budget = RetryBudget(
            min_retries_per_window=0.0,
            window_seconds=10.0,
            percent_can_retry=0.1,
            max_tokens=2.0,
            clock=clock,
        )
        self.assertAlmostEqual(budget.deposit(10), 1.0)
        self.assertTrue(budget.try_withdraw())
        self.assertFalse(budget.try_withdraw())
        stats = budget.stats()
        self.assertEqual(stats.successes, 10)
        self.assertAlmostEqual(stats.deposited_tokens, 1.0)

    def test_success_deposits_are_capped_by_capacity(self) -> None:
        clock = FakeMonotonicClock(0.0)
        budget = RetryBudget(
            min_retries_per_window=2.0,
            window_seconds=10.0,
            percent_can_retry=0.5,
            max_tokens=3.0,
            clock=clock,
        )
        added = budget.deposit(100)
        self.assertAlmostEqual(added, 1.0)
        self.assertAlmostEqual(budget.tokens, 3.0)

    def test_record_success_alias_and_reset(self) -> None:
        clock = FakeMonotonicClock(10.0)
        budget = RetryBudget(1.0, 10.0, 0.5, clock=clock)
        self.assertAlmostEqual(budget.record_success(2), 1.0)
        self.assertTrue(budget.try_withdraw())
        budget.reset()
        stats = budget.stats()
        self.assertAlmostEqual(stats.tokens, 1.0)
        self.assertEqual(stats.withdrawals, 0)
        self.assertEqual(stats.successes, 0)
        self.assertEqual(stats.denials, 0)

    def test_stats_snapshot_to_dict_and_aliases(self) -> None:
        budget = RetryBudget(
            min_retries_per_window=5.0,
            window_seconds=20.0,
            percent_can_retry=0.25,
            name="retry-budget",
        )
        stats = budget.stats()
        self.assertEqual(stats.name, "retry-budget")
        self.assertEqual(stats.available_tokens, stats.tokens)
        payload = stats.to_dict()
        self.assertEqual(payload["min_retries_per_window"], 5.0)
        self.assertEqual(payload["window_seconds"], 20.0)
        self.assertEqual(payload["percent_can_retry"], 0.25)

    def test_invalid_configuration_and_operations_are_rejected(self) -> None:
        cases = [
            {"window_seconds": 0.0},
            {"min_retries_per_window": -1.0},
            {"percent_can_retry": 1.5},
            {"max_tokens": 1.0, "min_retries_per_window": 5.0},
            {"name": "   "},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    RetryBudget(**kwargs)
        budget = RetryBudget()
        with self.assertRaises(ExecutionValidationError):
            budget.deposit(-1)
        with self.assertRaises(ExecutionValidationError):
            budget.deposit(True)
        with self.assertRaises(ExecutionValidationError):
            budget.try_withdraw(0.0)
        with self.assertRaises(ExecutionValidationError):
            RetryBudget(clock=object())  # type: ignore[arg-type]

    def test_budget_is_thread_safe_under_concurrent_deposits_and_withdrawals(self) -> None:
        clock = FakeMonotonicClock(0.0)
        budget = RetryBudget(
            min_retries_per_window=0.0,
            window_seconds=10.0,
            percent_can_retry=0.5,
            max_tokens=10.0,
            clock=clock,
        )
        budget.deposit(20)
        results: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            outcomes = [budget.try_withdraw() for _ in range(20)]
            with lock:
                results.extend(outcomes)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 80)
        self.assertEqual(sum(results), 10)
        stats = budget.stats()
        self.assertEqual(stats.withdrawals, 10)
        self.assertEqual(stats.denials, 70)
        self.assertAlmostEqual(stats.tokens, 0.0)


class CircuitBreakerTests(unittest.TestCase):
    def test_closed_breaker_allows_calls_and_records_success(self) -> None:
        clock = FakeMonotonicClock()
        breaker = CircuitBreaker("svc", failure_threshold=3, clock=clock)
        self.assertIs(breaker.state, CircuitState.CLOSED)
        self.assertTrue(breaker.allow())
        self.assertEqual(breaker.call(lambda x: x + 1, 4), 5)
        metrics = breaker.snapshot()
        self.assertEqual(metrics.total_successes, 1)
        self.assertEqual(metrics.successes_in_window, 1)
        self.assertEqual(metrics.failures_in_window, 0)

    def test_failures_open_breaker_and_expose_retry_after(self) -> None:
        clock = FakeMonotonicClock(10.0)
        breaker = CircuitBreaker(
            "svc",
            failure_threshold=2,
            rolling_window=60.0,
            reset_timeout=5.0,
            clock=clock,
        )
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.CLOSED)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertFalse(breaker.allow())
        self.assertAlmostEqual(breaker.retry_after(), 5.0)
        metrics = breaker.snapshot()
        self.assertEqual(metrics.failures_in_window, 2)
        self.assertEqual(metrics.failure_rate, 1.0)
        self.assertEqual(metrics.total_rejected, 1)
        self.assertEqual(metrics.state_changes, 1)
        self.assertEqual(metrics.retry_after_seconds, 5.0)
        self.assertEqual(metrics.to_dict()["state"], "open")

    def test_rolling_window_prunes_old_failures(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(
            failure_threshold=2,
            rolling_window=10.0,
            reset_timeout=5.0,
            clock=clock,
        )
        breaker.record_failure()
        clock.advance(11.0)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.CLOSED)
        self.assertEqual(breaker.snapshot().failures_in_window, 1)

    def test_failure_rate_threshold_requires_minimum_calls(self) -> None:
        clock = FakeMonotonicClock()
        breaker = CircuitBreaker(
            failure_threshold=10,
            failure_rate_threshold=0.5,
            minimum_calls=4,
            rolling_window=60.0,
            clock=clock,
        )
        breaker.record_success()
        breaker.record_success()
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.CLOSED)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertEqual(breaker.snapshot().failure_rate, 0.5)

    def test_open_transitions_to_half_open_after_reset_timeout(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(
            failure_threshold=1,
            reset_timeout=5.0,
            clock=clock,
        )
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        clock.advance(4.9)
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertFalse(breaker.allow())
        clock.advance(0.1)
        self.assertIs(breaker.state, CircuitState.HALF_OPEN)
        self.assertTrue(breaker.is_half_open)
        self.assertTrue(breaker.allow())

    def test_half_open_probe_permits_are_limited(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(
            failure_threshold=1,
            reset_timeout=1.0,
            half_open_max_calls=2,
            success_threshold=2,
            clock=clock,
        )
        breaker.record_failure()
        clock.advance(1.0)
        self.assertTrue(breaker.allow())
        self.assertTrue(breaker.allow())
        self.assertFalse(breaker.allow())
        metrics = breaker.snapshot()
        self.assertEqual(metrics.half_open_in_flight, 2)
        self.assertEqual(metrics.total_rejected, 1)

    def test_half_open_failure_reopens_and_restarts_timer(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(
            failure_threshold=1,
            reset_timeout=5.0,
            clock=clock,
        )
        breaker.record_failure()
        clock.advance(5.0)
        self.assertTrue(breaker.allow())
        self.assertIs(breaker.state, CircuitState.HALF_OPEN)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertAlmostEqual(breaker.retry_after(), 5.0)
        clock.advance(4.0)
        self.assertFalse(breaker.allow())

    def test_half_open_success_threshold_closes_circuit(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(
            failure_threshold=1,
            reset_timeout=2.0,
            half_open_max_calls=2,
            success_threshold=2,
            clock=clock,
        )
        breaker.record_failure()
        clock.advance(2.0)
        self.assertTrue(breaker.allow())
        breaker.record_success()
        self.assertIs(breaker.state, CircuitState.HALF_OPEN)
        self.assertTrue(breaker.allow())
        breaker.record_success()
        self.assertIs(breaker.state, CircuitState.CLOSED)
        metrics = breaker.snapshot()
        self.assertEqual(metrics.failures_in_window, 0)
        self.assertEqual(metrics.half_open_in_flight, 0)

    def test_call_wrapper_re_raises_and_records_failures(self) -> None:
        breaker = CircuitBreaker(failure_threshold=3)

        def boom() -> None:
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            breaker.call(boom)
        metrics = breaker.snapshot()
        self.assertEqual(metrics.total_failures, 1)
        self.assertEqual(metrics.failures_in_window, 1)

    def test_call_uses_is_failure_predicate(self) -> None:
        clock = FakeMonotonicClock()
        breaker = CircuitBreaker(
            failure_threshold=1,
            clock=clock,
            is_failure=lambda exc: isinstance(exc, TimeoutError),
        )

        def bad_request() -> None:
            raise ValueError("client input")

        with self.assertRaises(ValueError):
            breaker.call(bad_request)
        self.assertIs(breaker.state, CircuitState.CLOSED)
        with self.assertRaises(TimeoutError):
            breaker.call(lambda: (_ for _ in ()).throw(TimeoutError("slow")))
        self.assertIs(breaker.state, CircuitState.OPEN)

    def test_call_on_open_circuit_raises_circuit_open_error_with_retry_after(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker("primary", failure_threshold=1, reset_timeout=7.0, clock=clock)
        breaker.record_failure()
        with self.assertRaises(CircuitOpenError) as ctx:
            breaker.call(lambda: "never")
        error = ctx.exception
        self.assertIsInstance(error, FlowForgeError)
        self.assertEqual(error.code, "CIRCUIT_OPEN")
        self.assertEqual(error.circuit_name, "primary")
        self.assertIs(error.state, CircuitState.OPEN)
        self.assertAlmostEqual(error.retry_after, 7.0)
        self.assertEqual(error.retry_after_seconds, error.retry_after)
        self.assertTrue(error.to_dict()["code"] == "CIRCUIT_OPEN")

    def test_callbacks_receive_two_arg_and_single_event_signatures(self) -> None:
        clock = FakeMonotonicClock(0.0)
        pairs: list[tuple[CircuitState, CircuitState]] = []
        events: list[CircuitStateChange] = []
        breaker = CircuitBreaker(
            failure_threshold=1,
            reset_timeout=1.0,
            clock=clock,
        )
        breaker.add_state_change_callback(lambda old, new: pairs.append((old, new)))
        breaker.add_state_change_callback(lambda change: events.append(change))
        breaker.record_failure()
        clock.advance(1.0)
        self.assertIs(breaker.state, CircuitState.HALF_OPEN)
        breaker.record_success()
        self.assertEqual(
            pairs,
            [
                (CircuitState.CLOSED, CircuitState.OPEN),
                (CircuitState.OPEN, CircuitState.HALF_OPEN),
                (CircuitState.HALF_OPEN, CircuitState.CLOSED),
            ],
        )
        self.assertEqual([event.current for event in events], [CircuitState.OPEN, CircuitState.HALF_OPEN, CircuitState.CLOSED])
        self.assertEqual(events[0].reason, "failure_threshold")
        self.assertEqual(events[1].reason, "reset_timeout_elapsed")

    def test_callback_registration_removal_and_exception_isolation(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, clock=FakeMonotonicClock())

        def bad_callback(old: CircuitState, new: CircuitState) -> None:
            raise RuntimeError("observer failure")

        breaker.add_state_change_callback(bad_callback)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertEqual(breaker.snapshot().callback_errors, 1)
        self.assertTrue(breaker.remove_state_change_callback(bad_callback))
        self.assertFalse(breaker.remove_state_change_callback(bad_callback))
        breaker.clear_state_change_callbacks()
        with self.assertRaises(ExecutionValidationError):
            breaker.add_state_change_callback("not-callable")  # type: ignore[arg-type]

    def test_open_state_ignores_stale_outcomes_and_records_ignored(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, clock=FakeMonotonicClock())
        breaker.record_failure()
        breaker.record_success()
        breaker.record_failure()
        metrics = breaker.snapshot()
        self.assertIs(metrics.state, CircuitState.OPEN)
        self.assertEqual(metrics.total_ignored, 2)
        self.assertEqual(metrics.total_successes, 0)
        self.assertEqual(metrics.total_failures, 1)

    def test_trip_and_reset_manual_controls(self) -> None:
        clock = FakeMonotonicClock()
        breaker = CircuitBreaker("manual", clock=clock)
        breaker.trip("operator")
        self.assertIs(breaker.state, CircuitState.OPEN)
        self.assertEqual(breaker.snapshot().last_transition_at, 0.0)
        breaker.reset()
        self.assertIs(breaker.state, CircuitState.CLOSED)
        self.assertTrue(breaker.allow())

    def test_metrics_aliases_and_snapshot_refreshes_half_open(self) -> None:
        clock = FakeMonotonicClock(0.0)
        breaker = CircuitBreaker(failure_threshold=1, reset_timeout=1.0, clock=clock)
        breaker.record_failure()
        clock.advance(1.0)
        metrics = breaker.metrics()
        self.assertIs(metrics.state, CircuitState.HALF_OPEN)
        self.assertIs(breaker.stats().state, CircuitState.HALF_OPEN)
        self.assertEqual(metrics.total_failures, 1)
        self.assertEqual(metrics.calls_in_window, 1)

    def test_datetime_clock_object_is_supported(self) -> None:
        clock = FakeDatetimeClock()
        breaker = CircuitBreaker(failure_threshold=1, reset_timeout=5.0, clock=clock)
        breaker.record_failure()
        self.assertIs(breaker.state, CircuitState.OPEN)
        clock.advance(5.0)
        self.assertIs(breaker.state, CircuitState.HALF_OPEN)

    def test_validation_rejects_invalid_configuration(self) -> None:
        cases: list[dict[str, Any]] = [
            {"failure_threshold": 0},
            {"rolling_window": 0.0},
            {"reset_timeout": -1.0},
            {"half_open_max_calls": 0},
            {"success_threshold": 0},
            {"failure_rate_threshold": 0.0},
            {"failure_rate_threshold": 1.1},
            {"minimum_calls": 0},
            {"name": " "},
            {"is_failure": "nope"},
            {"state_change_callbacks": ["nope"]},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    CircuitBreaker(**kwargs)

    def test_breaker_is_thread_safe(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1000, clock=FakeMonotonicClock())

        def worker(index: int) -> None:
            for _ in range(25):
                if index % 2:
                    breaker.record_success()
                else:
                    breaker.record_failure()

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        metrics = breaker.snapshot()
        self.assertEqual(metrics.total_successes, 100)
        self.assertEqual(metrics.total_failures, 100)
        self.assertIs(metrics.state, CircuitState.CLOSED)


class BulkheadTests(unittest.TestCase):
    def test_acquire_release_and_try_acquire(self) -> None:
        bulkhead = Bulkhead(2, queue_timeout=0.0)
        self.assertTrue(bulkhead.acquire())
        self.assertTrue(bulkhead.try_acquire())
        self.assertFalse(bulkhead.try_acquire())
        stats = bulkhead.stats()
        self.assertEqual(stats.in_use, 2)
        self.assertEqual(stats.available, 0)
        self.assertEqual(stats.rejected_timeout, 1)
        self.assertEqual(stats.peak_in_use, 2)
        bulkhead.release()
        bulkhead.release()
        stats = bulkhead.stats()
        self.assertEqual(stats.released, 2)
        self.assertEqual(stats.in_use, 0)
        self.assertEqual(stats.available, 2)

    def test_waiter_acquires_after_slot_release(self) -> None:
        bulkhead = Bulkhead(1, queue_timeout=1.0)
        self.assertTrue(bulkhead.acquire())
        acquired: list[bool] = []

        def waiter() -> None:
            acquired.append(bulkhead.acquire(timeout=1.0))

        thread = threading.Thread(target=waiter)
        thread.start()
        deadline = time.monotonic() + 0.5
        while bulkhead.stats().waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(bulkhead.stats().waiters, 1)
        bulkhead.release()
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(acquired, [True])
        stats = bulkhead.stats()
        self.assertEqual(stats.in_use, 1)
        self.assertEqual(stats.waiters, 0)
        bulkhead.release()

    def test_queue_timeout_rejects_and_records_timeout_stat(self) -> None:
        bulkhead = Bulkhead(1, queue_timeout=0.01)
        self.assertTrue(bulkhead.acquire())
        self.assertFalse(bulkhead.acquire())
        stats = bulkhead.stats()
        self.assertEqual(stats.rejected, 1)
        self.assertEqual(stats.rejected_timeout, 1)
        self.assertEqual(stats.rejected_queue_full, 0)
        bulkhead.release()

    def test_max_queue_rejects_immediately_with_queue_full(self) -> None:
        bulkhead = Bulkhead(1, max_queue=1, queue_timeout=0.05)
        self.assertTrue(bulkhead.acquire())
        acquired: list[bool] = []
        waiter = threading.Thread(target=lambda: acquired.append(bulkhead.acquire(timeout=1.0)))
        waiter.start()
        deadline = time.monotonic() + 0.5
        while bulkhead.stats().waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertFalse(bulkhead.acquire(timeout=1.0))
        self.assertEqual(bulkhead.stats().rejected_queue_full, 1)
        bulkhead.release()
        waiter.join(timeout=1.0)
        self.assertEqual(acquired, [True])
        bulkhead.release()

    def test_max_queue_zero_rejects_when_full(self) -> None:
        bulkhead = Bulkhead(1, max_queue=0)
        self.assertTrue(bulkhead.acquire())
        self.assertFalse(bulkhead.acquire())
        self.assertEqual(bulkhead.stats().rejected_queue_full, 1)

    def test_execute_runs_function_and_releases_on_failure(self) -> None:
        bulkhead = Bulkhead(1, queue_timeout=0.0)
        self.assertEqual(bulkhead.execute(lambda x: x * 2, 21), 42)
        self.assertEqual(bulkhead.stats().in_use, 0)

        def boom() -> None:
            raise ValueError("boom")

        with self.assertRaises(ValueError):
            bulkhead.execute(boom)
        self.assertEqual(bulkhead.stats().in_use, 0)

    def test_execute_and_slot_raise_bulkhead_rejected_error_when_full(self) -> None:
        bulkhead = Bulkhead(1, queue_timeout=0.0, name="bounded")
        self.assertTrue(bulkhead.acquire())
        with self.assertRaises(BulkheadRejectedError) as ctx:
            bulkhead.execute(lambda: None)
        error = ctx.exception
        self.assertEqual(error.code, "BULKHEAD_REJECTED")
        self.assertEqual(error.bulkhead_name, "bounded")
        self.assertEqual(error.reason, "timeout")
        self.assertEqual(error.retry_after, 0.0)
        with self.assertRaises(BulkheadRejectedError):
            with bulkhead.slot(timeout=0.0):
                pass
        bulkhead.release()

    def test_slot_context_manager_and_enter_exit(self) -> None:
        bulkhead = Bulkhead(1, queue_timeout=0.0)
        with bulkhead.slot():
            self.assertEqual(bulkhead.in_use, 1)
        self.assertEqual(bulkhead.in_use, 0)
        with bulkhead:
            self.assertEqual(bulkhead.available, 0)
        self.assertEqual(bulkhead.available, 1)

    def test_release_without_acquire_raises_state_error(self) -> None:
        bulkhead = Bulkhead(1)
        with self.assertRaises(BulkheadStateError):
            bulkhead.release()

    def test_validation_rejects_invalid_configuration(self) -> None:
        for kwargs in (
            {"capacity": 0},
            {"capacity": True},
            {"queue_timeout": -1.0},
            {"max_queue": -1},
            {"max_queue": True},
            {"name": " "},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    Bulkhead(**kwargs)
        bulkhead = Bulkhead(1)
        with self.assertRaises(ExecutionValidationError):
            bulkhead.acquire(timeout=-1.0)

    def test_concurrency_limit_is_never_exceeded(self) -> None:
        bulkhead = Bulkhead(3, queue_timeout=2.0)
        active = 0
        peak = 0
        lock = threading.Lock()

        def worker() -> None:
            nonlocal active, peak
            with bulkhead.slot():
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.002)
                with lock:
                    active -= 1

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        stats = bulkhead.stats()
        self.assertLessEqual(peak, 3)
        self.assertEqual(stats.peak_in_use, peak)
        self.assertEqual(stats.accepted, 12)
        self.assertEqual(stats.released, 12)
        self.assertEqual(stats.in_use, 0)
        self.assertEqual(stats.to_dict()["capacity"], 3)


class TimeoutPolicyTests(unittest.TestCase):
    def test_deadline_is_min_of_attempt_timeout_and_overall_deadline(self) -> None:
        overall = NOW + timedelta(seconds=10)
        policy = TimeoutPolicy(per_attempt_timeout=3.0)
        self.assertEqual(
            policy.deadline_for_attempt(overall, now=NOW),
            NOW + timedelta(seconds=3),
        )
        self.assertEqual(policy.attempt_timeout(overall, now=NOW), 3.0)
        self.assertEqual(policy.timeout_for_attempt(overall, now=NOW), 3.0)
        self.assertEqual(policy.per_attempt_deadline(overall, now=NOW), NOW + timedelta(seconds=3))

    def test_attempt_timeout_larger_than_overall_returns_overall_deadline(self) -> None:
        overall = NOW + timedelta(seconds=4)
        policy = TimeoutPolicy(per_attempt_timeout=30.0)
        self.assertEqual(policy.deadline_for_attempt(overall, now=NOW), overall)
        self.assertEqual(policy.attempt_timeout(overall, now=NOW), 4.0)

    def test_no_per_attempt_uses_overall_and_no_overall_uses_attempt(self) -> None:
        overall = NOW + timedelta(seconds=9)
        self.assertEqual(
            TimeoutPolicy().deadline_for_attempt(overall, now=NOW),
            overall,
        )
        self.assertEqual(
            TimeoutPolicy(per_attempt_timeout=2.0).deadline_for_attempt(None, now=NOW),
            NOW + timedelta(seconds=2),
        )
        self.assertIsNone(TimeoutPolicy().deadline_for_attempt(None, now=NOW))
        self.assertIsNone(TimeoutPolicy().attempt_timeout(None, now=NOW))

    def test_expired_overall_deadline_yields_no_attempt(self) -> None:
        expired = NOW - timedelta(seconds=1)
        policy = TimeoutPolicy(per_attempt_timeout=5.0)
        self.assertIsNone(policy.deadline_for_attempt(expired, now=NOW))
        self.assertIsNone(policy.attempt_timeout(expired, now=NOW))
        self.assertEqual(policy.remaining_seconds(expired, now=NOW), 0.0)
        self.assertTrue(policy.is_expired(expired, now=NOW))
        self.assertFalse(policy.is_expired(NOW + timedelta(seconds=1), now=NOW))

    def test_overall_timeout_relative_to_started_at(self) -> None:
        overall = NOW + timedelta(seconds=7)
        policy = TimeoutPolicy(per_attempt_timeout=20.0, overall_timeout=12.0)
        self.assertEqual(
            policy.deadline_for_attempt(
                now=NOW,
                started_at=NOW - timedelta(seconds=5),
            ),
            overall,
        )
        self.assertEqual(
            policy.resolve_overall_deadline(now=NOW),
            NOW + timedelta(seconds=12),
        )

    def test_overall_deadline_can_be_configured_on_policy(self) -> None:
        overall = NOW + timedelta(seconds=10)
        policy = TimeoutPolicy(per_attempt_timeout=4.0, overall_deadline=overall)
        self.assertEqual(policy.resolve_overall_deadline(now=NOW), overall)
        self.assertEqual(
            policy.deadline_for_attempt(now=NOW),
            NOW + timedelta(seconds=4),
        )

    def test_safety_margin_and_min_timeout(self) -> None:
        overall = NOW + timedelta(seconds=10)
        policy = TimeoutPolicy(per_attempt_timeout=10.0, safety_margin=1.0)
        self.assertEqual(
            policy.deadline_for_attempt(overall, now=NOW),
            NOW + timedelta(seconds=9),
        )
        self.assertEqual(policy.attempt_timeout(overall, now=NOW), 9.0)
        no_room = TimeoutPolicy(safety_margin=10.0)
        self.assertIsNone(no_room.deadline_for_attempt(overall, now=NOW))
        min_policy = TimeoutPolicy(min_timeout=2.0)
        self.assertTrue(min_policy.is_expired(NOW + timedelta(seconds=2), now=NOW))
        self.assertIsNone(
            min_policy.deadline_for_attempt(NOW + timedelta(seconds=2), now=NOW)
        )

    def test_injected_datetime_clock_and_dataclass_is_frozen(self) -> None:
        clock = FakeDatetimeClock(NOW)
        policy = TimeoutPolicy(per_attempt_timeout=timedelta(seconds=5), clock=clock)
        self.assertEqual(
            policy.deadline_for_attempt(NOW + timedelta(seconds=30)),
            NOW + timedelta(seconds=5),
        )
        with self.assertRaises(FrozenInstanceError):
            policy.min_timeout = 1.0  # type: ignore[misc]

    def test_validation_rejects_invalid_values_and_naive_datetimes(self) -> None:
        for kwargs in (
            {"per_attempt_timeout": -1},
            {"overall_timeout": -1},
            {"safety_margin": -0.1},
            {"min_timeout": -0.1},
            {"per_attempt_timeout": math.inf},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    TimeoutPolicy(**kwargs)
        policy = TimeoutPolicy(per_attempt_timeout=1.0)
        with self.assertRaises(ExecutionValidationError):
            policy.deadline_for_attempt(datetime(2026, 1, 1, 12, 0))
        with self.assertRaises(ExecutionValidationError):
            TimeoutPolicy(clock="bad")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

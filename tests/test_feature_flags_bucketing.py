"""Unittest coverage for deterministic rollout bucketing."""

from __future__ import annotations

import hashlib
import math
import unittest

from flowforge.feature_flags import (
    BUCKET_COUNT,
    MAX_BUCKET,
    InvalidRolloutError,
    bucket_distribution,
    bucket_for,
    bucket_in_rollout,
    check_distribution,
    distribution_sanity,
    effective_salt,
    in_rollout,
    rollout_threshold,
    validate_percentage,
)


class BucketComputationTests(unittest.TestCase):
    def test_bucket_in_range_for_many_values(self) -> None:
        for index in range(1000):
            bucket = bucket_for("checkout.flag", f"user-{index}")
            self.assertGreaterEqual(bucket, 0)
            self.assertLessEqual(bucket, MAX_BUCKET)

    def test_deterministic_repeated_calls(self) -> None:
        first = bucket_for("checkout.flag", "user-42", salt="alpha")
        for _ in range(20):
            self.assertEqual(bucket_for("checkout.flag", "user-42", salt="alpha"), first)

    def test_matches_documented_sha256_payload(self) -> None:
        expected_payload = b"13:checkout.flag|5:alpha|7:user-42"
        digest = hashlib.sha256(expected_payload).digest()
        expected = int.from_bytes(digest[:8], "big") % BUCKET_COUNT
        self.assertEqual(bucket_for("checkout.flag", "user-42", salt="alpha"), expected)

    def test_matches_sha256_without_salt(self) -> None:
        payload = b"5:flags|0:|6:user-1"
        expected = int.from_bytes(hashlib.sha256(payload).digest()[:8], "big") % BUCKET_COUNT
        self.assertEqual(bucket_for("flags", "user-1"), expected)

    def test_numeric_and_string_values_canonicalize_identically(self) -> None:
        self.assertEqual(bucket_for("flags", 42), bucket_for("flags", "42"))

    def test_json_composite_value_supported(self) -> None:
        first = bucket_for("flags", {"tenant": "t1", "user": 42})
        second = bucket_for("flags", {"user": 42, "tenant": "t1"})
        self.assertEqual(first, second)

    def test_non_serializable_value_rejected(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            bucket_for("flags", {"bad": object()})

    def test_nan_value_rejected(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            bucket_for("flags", math.nan)

    def test_invalid_flag_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            bucket_for("Bad Key", "user-1")

    def test_invalid_salt_type_rejected(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            bucket_for("flags", "user-1", salt=12)  # type: ignore[arg-type]

    def test_overlong_salt_rejected(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            bucket_for("flags", "user-1", salt="x" * 257)

    def test_salt_changes_assignment_for_some_users(self) -> None:
        changed = sum(
            bucket_for("flags", f"u{i}", salt="a") != bucket_for("flags", f"u{i}", salt="b")
            for i in range(50)
        )
        self.assertGreater(changed, 10)

    def test_flag_key_changes_assignment_for_some_users(self) -> None:
        changed = sum(
            bucket_for("flag-a", f"u{i}") != bucket_for("flag-b", f"u{i}")
            for i in range(50)
        )
        self.assertGreater(changed, 10)

    def test_effective_salt_combinations(self) -> None:
        self.assertEqual(effective_salt("", "r"), "r")
        self.assertEqual(effective_salt("f", ""), "f")
        self.assertEqual(effective_salt("", ""), "")
        self.assertEqual(effective_salt("f", "r"), "1:f|1:r")

    def test_effective_salt_rejects_overlong_combination(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            effective_salt("f" * 200, "r" * 200)

    def test_effective_salt_rejects_bad_type(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            effective_salt(1, "r")  # type: ignore[arg-type]

    def test_effective_salt_isolates_components(self) -> None:
        self.assertNotEqual(effective_salt("ab", "c"), effective_salt("a", "bc"))


class RolloutBoundaryTests(unittest.TestCase):
    def test_zero_percent_never_in_rollout(self) -> None:
        for bucket in (0, 1, 5000, MAX_BUCKET):
            self.assertFalse(bucket_in_rollout(bucket, 0))

    def test_hundred_percent_always_in_rollout(self) -> None:
        for bucket in (0, 1, 5000, MAX_BUCKET):
            self.assertTrue(bucket_in_rollout(bucket, 100))

    def test_hundred_percent_in_rollout_function(self) -> None:
        for index in range(1000):
            self.assertTrue(in_rollout(100, flag_key="flags", value=f"u{index}"))

    def test_zero_percent_in_rollout_function(self) -> None:
        for index in range(1000):
            self.assertFalse(in_rollout(0, flag_key="flags", value=f"u{index}"))

    def test_fifty_percent_exact_threshold(self) -> None:
        self.assertTrue(bucket_in_rollout(4999, 50))
        self.assertFalse(bucket_in_rollout(5000, 50))
        self.assertFalse(bucket_in_rollout(5001, 50))

    def test_exact_threshold_25_percent(self) -> None:
        self.assertTrue(bucket_in_rollout(2499, 25))
        self.assertFalse(bucket_in_rollout(2500, 25))

    def test_exact_threshold_12_5_percent(self) -> None:
        self.assertTrue(bucket_in_rollout(1249, 12.5))
        self.assertFalse(bucket_in_rollout(1250, 12.5))

    def test_exact_threshold_99_99_percent(self) -> None:
        self.assertTrue(bucket_in_rollout(9998, 99.99))
        self.assertFalse(bucket_in_rollout(9999, 99.99))

    def test_fractional_threshold_rounding(self) -> None:
        self.assertEqual(rollout_threshold(33.33), 3333)
        self.assertEqual(rollout_threshold(0.005), 0)
        self.assertEqual(rollout_threshold(99.995), 9999)

    def test_rollout_threshold_monotonic(self) -> None:
        previous = -1
        for percentage in range(101):
            current = rollout_threshold(percentage)
            self.assertGreaterEqual(current, previous)
            previous = current

    def test_threshold_endpoints(self) -> None:
        self.assertEqual(rollout_threshold(0), 0)
        self.assertEqual(rollout_threshold(100), BUCKET_COUNT)

    def test_invalid_bucket_rejected(self) -> None:
        for bucket in (-1, 10000, True, "10", None):
            with self.subTest(bucket=bucket):
                with self.assertRaises(InvalidRolloutError):
                    bucket_in_rollout(bucket, 50)  # type: ignore[arg-type]

    def test_invalid_percentage_rejected(self) -> None:
        for percentage in (-1, 101, True, math.nan, math.inf, "50", None):
            with self.subTest(percentage=percentage):
                with self.assertRaises(InvalidRolloutError):
                    bucket_in_rollout(10, percentage)  # type: ignore[arg-type]

    def test_validate_percentage_returns_float(self) -> None:
        value = validate_percentage(50)
        self.assertIsInstance(value, float)
        self.assertEqual(value, 50.0)

    def test_bucket_monotonic_in_percentage(self) -> None:
        bucket = bucket_for("flags", "user-7")
        in_flags = [bucket_in_rollout(bucket, percentage) for percentage in range(101)]
        first_true = in_flags.index(True)
        self.assertTrue(all(in_flags[first_true:]))
        self.assertFalse(any(in_flags[:first_true]))


class DistributionTests(unittest.TestCase):
    def test_distribution_parts(self) -> None:
        counts = bucket_distribution("flags", [f"u{i}" for i in range(10000)])
        self.assertEqual(len(counts), 10)
        self.assertEqual(sum(counts), 10000)

    def test_distribution_10000_ids_within_tolerance(self) -> None:
        counts = bucket_distribution("checkout.flag", (f"user-{i}" for i in range(10000)))
        expected = 1000
        for count in counts:
            self.assertLess(abs(count - expected), expected * 0.2)

    def test_distribution_sanity_10000_ids(self) -> None:
        report = distribution_sanity("checkout.flag", (f"user-{i}" for i in range(10000)))
        self.assertTrue(report["within_tolerance"])
        self.assertEqual(report["parts"], 10)
        self.assertEqual(sum(report["counts"]), 10000)

    def test_check_distribution_true(self) -> None:
        self.assertTrue(
            check_distribution("checkout.flag", (f"user-{i}" for i in range(10000)))
        )

    def test_check_distribution_false_for_skewed_values(self) -> None:
        values = ["same"] * 1000
        self.assertFalse(check_distribution("flags", values, tolerance=0.01))

    def test_distribution_with_salt(self) -> None:
        report = distribution_sanity(
            "flags", (f"u{i}" for i in range(2000)), salt="salt-2"
        )
        self.assertTrue(report["within_tolerance"])
        self.assertEqual(report["salt"], "salt-2")

    def test_distribution_custom_parts(self) -> None:
        counts = bucket_distribution("flags", (f"u{i}" for i in range(1000)), parts=4)
        self.assertEqual(len(counts), 4)
        self.assertEqual(sum(counts), 1000)

    def test_invalid_parts_rejected(self) -> None:
        for parts in (0, 3, 10001, True, "10"):
            with self.subTest(parts=parts):
                with self.assertRaises(InvalidRolloutError):
                    bucket_distribution("flags", [], parts=parts)  # type: ignore[arg-type]

    def test_non_iterable_values_rejected(self) -> None:
        with self.assertRaises(InvalidRolloutError):
            bucket_distribution("flags", 12)  # type: ignore[arg-type]

    def test_empty_distribution(self) -> None:
        self.assertEqual(bucket_distribution("flags", []), (0,) * 10)
        self.assertTrue(check_distribution("flags", []))

    def test_invalid_tolerance_rejected(self) -> None:
        for tolerance in (-0.1, True, math.nan, "0.1"):
            with self.subTest(tolerance=tolerance):
                with self.assertRaises(InvalidRolloutError):
                    check_distribution("flags", [], tolerance=tolerance)  # type: ignore[arg-type]

    def test_zero_tolerance_requires_exact(self) -> None:
        self.assertTrue(check_distribution("flags", [], tolerance=0))
        self.assertFalse(
            check_distribution("flags", ["same"] * 2, tolerance=0)
        )


if __name__ == "__main__":
    unittest.main()

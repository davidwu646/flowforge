"""Tests for SLO time windows, counter buckets, histograms, and reset handling."""

from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.slo import (
    BucketSeries,
    BucketSeriesError,
    BucketSize,
    Histogram,
    HistogramBuckets,
    HistogramError,
    MonotonicCounterSeries,
    PartialBucketPolicy,
    SloValidationError,
    TimeWindow,
    TimeWindowError,
    calculate_counter_increase,
    coerce_bucket_size,
    merge_series,
    rolling_windows,
)


UTC = timezone.utc
BASE = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def at(minutes: int = 0, seconds: int = 0) -> datetime:
    """Return a timestamp relative to the test base time."""

    return BASE + timedelta(minutes=minutes, seconds=seconds)


class FakeClock:
    """Mutable deterministic clock used by the window and SLO tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        """Return the current fake time."""

        return self.current

    def advance(self, delta: timedelta) -> datetime:
        """Advance and return the fake time."""

        self.current += delta
        return self.current


class TimeWindowTests(unittest.TestCase):
    def test_time_window_normalizes_bounds_and_duration(self) -> None:
        offset = timezone(timedelta(hours=2))
        window = TimeWindow(datetime(2026, 1, 1, 2, tzinfo=offset), BASE + timedelta(hours=2))
        self.assertEqual(window.start, BASE)
        self.assertEqual(window.duration, timedelta(hours=2))
        self.assertEqual(window.duration_seconds, 7200.0)

    def test_time_window_contains_is_half_open(self) -> None:
        window = TimeWindow(BASE, BASE + timedelta(minutes=5))
        self.assertIn(BASE, window)
        self.assertIn(BASE + timedelta(minutes=4, seconds=59), window)
        self.assertNotIn(BASE + timedelta(minutes=5), window)
        self.assertNotIn(BASE - timedelta(seconds=1), window)
        self.assertNotIn("not-a-time", window)

    def test_time_window_overlaps_and_intersection(self) -> None:
        left = TimeWindow(BASE, BASE + timedelta(minutes=10))
        right = TimeWindow(BASE + timedelta(minutes=5), BASE + timedelta(minutes=15))
        disjoint = TimeWindow(BASE + timedelta(minutes=10), BASE + timedelta(minutes=20))
        self.assertTrue(left.overlaps(right))
        self.assertFalse(left.overlaps(disjoint))
        overlap = left.intersection(right)
        self.assertIsNotNone(overlap)
        assert overlap is not None
        self.assertEqual(overlap.start, BASE + timedelta(minutes=5))
        self.assertEqual(overlap.end, BASE + timedelta(minutes=10))
        self.assertIsNone(left.intersection(disjoint))

    def test_time_window_rejects_invalid_bounds(self) -> None:
        for start, end in (
            (BASE, BASE),
            (BASE + timedelta(seconds=1), BASE),
            ("bad", BASE),
        ):
            with self.subTest(start=start, end=end):
                with self.assertRaises(TimeWindowError):
                    TimeWindow(start, end)  # type: ignore[arg-type]

    def test_rolling_windows_contiguous_oldest_to_newest(self) -> None:
        windows = rolling_windows(
            timedelta(hours=1),
            3,
            end=BASE + timedelta(hours=4),
        )
        self.assertEqual(len(windows), 3)
        self.assertEqual([item.start for item in windows], [BASE + timedelta(hours=i) for i in (1, 2, 3)])
        self.assertEqual(windows[-1].end, BASE + timedelta(hours=4))

    def test_rolling_windows_supports_overlapping_step(self) -> None:
        windows = rolling_windows(
            timedelta(hours=1),
            3,
            end=BASE + timedelta(hours=4),
            step=timedelta(minutes=30),
        )
        self.assertEqual(
            [(item.start, item.end) for item in windows],
            [
                (BASE + timedelta(hours=2), BASE + timedelta(hours=3)),
                (BASE + timedelta(hours=2, minutes=30), BASE + timedelta(hours=3, minutes=30)),
                (BASE + timedelta(hours=3), BASE + timedelta(hours=4)),
            ],
        )

    def test_rolling_windows_uses_injected_clock(self) -> None:
        clock = FakeClock(BASE + timedelta(hours=2))
        windows = rolling_windows(timedelta(hours=1), 3, clock=clock)
        self.assertEqual(TimeWindow.rolling(timedelta(hours=1), 3, clock=clock), windows)
        self.assertEqual(windows[-1].end, clock.now())

    def test_time_window_latest_uses_injected_clock(self) -> None:
        clock = FakeClock(BASE + timedelta(minutes=30))
        window = TimeWindow.latest(timedelta(minutes=15), clock=clock)
        self.assertEqual(window.start, BASE + timedelta(minutes=15))
        self.assertEqual(window.end, BASE + timedelta(minutes=30))

    def test_rolling_windows_validates_arguments(self) -> None:
        for window, count, step in (
            (timedelta(0), 3, None),
            (timedelta(minutes=1), 0, None),
            (timedelta(minutes=1), True, None),
            (timedelta(minutes=1), 2, timedelta(0)),
        ):
            with self.subTest(window=window, count=count, step=step):
                with self.assertRaises(SloValidationError):
                    rolling_windows(window, count, end=BASE, step=step)


class BucketRecordTests(unittest.TestCase):
    def test_bucket_size_aliases_and_string_forms(self) -> None:
        self.assertEqual(BucketSize("1m"), BucketSize.ONE_MINUTE)
        self.assertEqual(BucketSize("5m"), BucketSize.FIVE_MINUTES)
        self.assertEqual(BucketSize("1h"), BucketSize.ONE_HOUR)
        self.assertEqual(coerce_bucket_size(timedelta(minutes=5)), BucketSize.FIVE_MINUTES)
        self.assertEqual(str(BucketSize.ONE_HOUR), "1h")

    def test_bucket_size_rejects_unsupported_values(self) -> None:
        for value in ("30m", timedelta(seconds=30), 90, None):
            with self.subTest(value=value):
                with self.assertRaises(BucketSeriesError):
                    coerce_bucket_size(value)  # type: ignore[arg-type]

    def test_record_aligns_to_epoch_bucket_and_accumulates(self) -> None:
        series = BucketSeries("1m")
        series.record(at(seconds=90), good=8, bad=2)
        series.record(at(seconds=110), good=1)
        self.assertEqual(len(series), 1)
        bucket = series.get_bucket_at(at(seconds=90))
        self.assertIsNotNone(bucket)
        assert bucket is not None
        self.assertEqual(bucket.start, at(minutes=1))
        self.assertEqual(bucket.end, at(minutes=2))
        self.assertEqual(bucket.good, 9.0)
        self.assertEqual(bucket.bad, 2.0)
        self.assertEqual(bucket.total, 11.0)

    def test_record_accepts_value_shorthand(self) -> None:
        series = BucketSeries(BucketSize.ONE_MINUTE)
        series.record(BASE, value=7)
        stats = series.query(BASE, at(minutes=1))
        self.assertEqual(stats.good, 7.0)
        self.assertEqual(stats.bad, 0.0)

    def test_record_rejects_mixing_value_and_good_or_bad(self) -> None:
        series = BucketSeries("1m")
        with self.assertRaises(BucketSeriesError):
            series.record(BASE, good=1, value=2)
        with self.assertRaises(BucketSeriesError):
            series.record(BASE, bad=1, value=2)

    def test_record_rejects_negative_and_non_finite_counts(self) -> None:
        series = BucketSeries("1m")
        for kwargs in ({"good": -1}, {"bad": -1}, {"value": math.nan}, {"good": math.inf}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BucketSeriesError):
                    series.record(BASE, **kwargs)

    def test_record_uses_injected_clock_when_timestamp_omitted(self) -> None:
        clock = FakeClock(at(minutes=2, seconds=15))
        series = BucketSeries("1m", clock=clock)
        series.record(good=3, bad=1)
        stats = series.query(at(minutes=2), at(minutes=3))
        self.assertEqual(stats.total, 4.0)
        self.assertEqual(series.get_bucket_at(at(minutes=2)).start, at(minutes=2))  # type: ignore[union-attr]

    def test_record_accepts_numeric_epoch_timestamp(self) -> None:
        series = BucketSeries("1m")
        series.record(BASE.timestamp() + 30, good=2)
        self.assertEqual(series.sum(BASE, at(minutes=1)), 2.0)

    def test_series_exposes_bucket_snapshot(self) -> None:
        series = BucketSeries("5m")
        series.record(at(minutes=3), good=2)
        snapshot = series.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0].start, at(0))
        self.assertEqual(snapshot[0].end, at(5))


class BucketQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.series = BucketSeries("1m")
        self.series.record(at(seconds=30), good=6, bad=0)
        self.series.record(at(minutes=1, seconds=30), good=10, bad=2)
        self.series.record(at(minutes=2, seconds=30), good=18, bad=2)

    def test_query_full_buckets_exact(self) -> None:
        stats = self.series.query(at(0), at(3))
        self.assertEqual(stats.good, 34.0)
        self.assertEqual(stats.bad, 4.0)
        self.assertEqual(stats.total, 38.0)
        self.assertAlmostEqual(stats.error_ratio, 4 / 38)
        self.assertAlmostEqual(stats.rate, 38 / 180)

    def test_query_partial_prorates_both_edges(self) -> None:
        stats = self.series.query(at(seconds=30), at(minutes=1, seconds=30))
        self.assertAlmostEqual(stats.good, 3.0 + 5.0)
        self.assertAlmostEqual(stats.bad, 0.0 + 1.0)
        self.assertEqual(stats.partial_buckets, PartialBucketPolicy.PRORATE)

    def test_query_partial_include_policy(self) -> None:
        stats = self.series.query(at(seconds=30), at(minutes=1, seconds=30), partial="include")
        self.assertEqual(stats.good, 16.0)
        self.assertEqual(stats.bad, 2.0)

    def test_query_partial_exclude_policy(self) -> None:
        stats = self.series.query(at(seconds=30), at(minutes=1, seconds=30), partial="exclude")
        self.assertEqual(stats.total, 0.0)
        full = self.series.query(at(0), at(3), partial=PartialBucketPolicy.EXCLUDE)
        self.assertEqual(full.total, 38.0)

    def test_query_accepts_time_window_object(self) -> None:
        window = TimeWindow(at(seconds=30), at(minutes=1, seconds=30))
        stats = self.series.query(window)
        self.assertAlmostEqual(stats.total, 9.0)

    def test_rate_and_error_ratio_helpers(self) -> None:
        self.assertAlmostEqual(self.series.rate(at(0), at(3)), 38 / 180)
        self.assertAlmostEqual(self.series.error_ratio(at(0), at(3)), 4 / 38)
        self.assertEqual(self.series.sum(at(0), at(3)), 38.0)

    def test_good_and_bad_sum_helpers(self) -> None:
        self.assertEqual(self.series.good_sum(at(0), at(3)), 34.0)
        self.assertEqual(self.series.bad_sum(at(0), at(3)), 4.0)

    def test_empty_query_returns_zeroes(self) -> None:
        stats = self.series.query(at(10), at(20))
        self.assertEqual(stats.total, 0.0)
        self.assertEqual(stats.error_ratio, 0.0)
        self.assertEqual(stats.rate, 0.0)

    def test_query_rejects_invalid_bounds(self) -> None:
        with self.assertRaises(TimeWindowError):
            self.series.query(at(3), at(3))
        with self.assertRaises(TimeWindowError):
            self.series.query(at(4), at(3))

    def test_query_rejects_unknown_partial_policy(self) -> None:
        with self.assertRaises(BucketSeriesError):
            self.series.query(at(0), at(1), partial="nearest")  # type: ignore[arg-type]


class BucketPruningTests(unittest.TestCase):
    def test_prune_with_retention_uses_explicit_now(self) -> None:
        series = BucketSeries("1m", retention=timedelta(hours=1))
        series.record(at(0), good=1)
        series.record(at(minutes=30), good=1)
        series.record(at(minutes=150), good=1)
        removed = series.prune(now=at(minutes=180))
        self.assertEqual(removed, 2)
        self.assertEqual(len(series), 1)
        self.assertIsNotNone(series.get_bucket_at(at(minutes=150)))

    def test_prune_uses_injected_clock(self) -> None:
        clock = FakeClock(at(minutes=80))
        series = BucketSeries("1m", retention=timedelta(minutes=30), clock=clock)
        series.record(at(0), good=1)
        series.record(at(minutes=60), good=1)
        self.assertEqual(series.prune(), 1)
        self.assertIsNotNone(series.get_bucket_at(at(minutes=60)))

    def test_prune_before_explicit_cutoff(self) -> None:
        series = BucketSeries("1m")
        series.record(at(0), good=1)
        series.record(at(minutes=10), good=1)
        self.assertEqual(series.prune(before=at(minutes=5)), 1)
        self.assertEqual(len(series), 1)

    def test_prune_keeps_bucket_that_overlaps_cutoff(self) -> None:
        series = BucketSeries("1m")
        series.record(at(minutes=29), good=1)
        series.record(at(minutes=30), good=1)
        self.assertEqual(series.prune(before=at(minutes=30)), 1)
        self.assertIsNotNone(series.get_bucket_at(at(minutes=30)))

    def test_prune_requires_retention_or_before(self) -> None:
        series = BucketSeries("1m")
        with self.assertRaises(BucketSeriesError):
            series.prune()
        with self.assertRaises(BucketSeriesError):
            series.prune(now=at(10), before=at(5))

    def test_record_auto_prunes_expired_buckets(self) -> None:
        series = BucketSeries("1m", retention=timedelta(hours=1), auto_prune=True)
        series.record(at(0), good=1)
        series.record(at(minutes=180), good=2)
        self.assertEqual(len(series), 1)
        self.assertEqual(series.get_bucket_at(at(0)), None)
        self.assertEqual(series.get_bucket_at(at(minutes=180)).total, 2.0)  # type: ignore[union-attr]


class BucketMergeTests(unittest.TestCase):
    def test_merge_adds_aligned_buckets(self) -> None:
        left = BucketSeries("1m")
        right = BucketSeries("1m")
        left.record(at(seconds=10), good=8, bad=2)
        right.record(at(seconds=20), good=1, bad=1)
        merged = left.merge(right)
        stats = merged.query(at(0), at(1))
        self.assertEqual(stats.good, 9.0)
        self.assertEqual(stats.bad, 3.0)

    def test_merge_does_not_mutate_sources(self) -> None:
        left = BucketSeries("1m")
        right = BucketSeries("1m")
        left.record(at(0), good=2)
        right.record(at(0), good=3)
        left.merge(right)
        self.assertEqual(left.sum(at(0), at(1)), 2.0)
        self.assertEqual(right.sum(at(0), at(1)), 3.0)

    def test_merge_in_place_updates_receiver(self) -> None:
        left = BucketSeries("1m")
        right = BucketSeries("1m")
        left.record(at(0), good=2)
        right.record(at(0), good=3)
        result = left.merge(right, in_place=True)
        self.assertIs(result, left)
        self.assertEqual(left.sum(at(0), at(1)), 5.0)

    def test_merge_rejects_bucket_size_mismatch(self) -> None:
        with self.assertRaises(BucketSeriesError):
            BucketSeries("1m").merge(BucketSeries("5m"))

    def test_merge_series_helper_preserves_longest_retention(self) -> None:
        left = BucketSeries("1m", retention=timedelta(hours=1))
        right = BucketSeries("1m", retention=timedelta(hours=2))
        merged = merge_series(left, right)
        self.assertEqual(merged.retention, timedelta(hours=2))
        self.assertEqual(left.retention, timedelta(hours=1))


class HistogramTests(unittest.TestCase):
    def make_histogram(self) -> HistogramBuckets:
        histogram = Histogram(bounds=(0.1, 0.5, 1.0, 5.0))
        histogram.observe(0.05, count=10)
        histogram.observe(0.3, count=20)
        histogram.observe(0.7, count=30)
        histogram.observe(2.0, count=20)
        histogram.observe(10.0, count=20)
        return histogram

    def test_histogram_accumulates_cumulative_counts(self) -> None:
        histogram = self.make_histogram()
        self.assertEqual(histogram.bounds, (0.1, 0.5, 1.0, 5.0))
        self.assertEqual(histogram.counts, (10, 30, 60, 80))
        self.assertEqual(histogram.total_count, 100)
        self.assertAlmostEqual(histogram.total_sum, 10 * 0.05 + 20 * 0.3 + 30 * 0.7 + 20 * 2 + 20 * 10)

    def test_histogram_percentiles_interpolate_within_buckets(self) -> None:
        histogram = self.make_histogram()
        self.assertAlmostEqual(histogram.percentile(0.50), 0.5 + 0.5 * (20 / 30))
        self.assertAlmostEqual(histogram.percentile(0.90), 5.0 + 4.0 * (10 / 20))
        self.assertAlmostEqual(histogram.percentile(0.95), 5.0 + 4.0 * (15 / 20))
        self.assertAlmostEqual(histogram.percentile(0.99), 5.0 + 4.0 * (19 / 20))

    def test_histogram_pXX_helpers_and_summary(self) -> None:
        histogram = self.make_histogram()
        values = histogram.percentiles()
        self.assertEqual(set(values), {"p50", "p90", "p95", "p99"})
        self.assertAlmostEqual(histogram.p50(), values["p50"])
        self.assertAlmostEqual(histogram.p90(), values["p90"])
        self.assertAlmostEqual(histogram.p95(), values["p95"])
        self.assertAlmostEqual(histogram.p99(), values["p99"])

    def test_histogram_boundaries_and_zero_quantile(self) -> None:
        histogram = Histogram(bounds=(1.0, 2.0))
        histogram.observe(0.5)
        histogram.observe(1.0)
        histogram.observe(2.0)
        self.assertEqual(histogram.counts, (2, 3))
        self.assertEqual(histogram.percentile(0.0), 0.0)
        self.assertAlmostEqual(histogram.percentile(1.0), 2.0)

    def test_empty_histogram_returns_none_percentiles(self) -> None:
        histogram = Histogram(bounds=(1.0, 2.0))
        self.assertIsNone(histogram.percentile(0.95))
        self.assertIsNone(histogram.p99())
        self.assertEqual(histogram.counts, (0, 0))

    def test_histogram_rejects_invalid_quantiles(self) -> None:
        histogram = self.make_histogram()
        for quantile in (-0.1, 1.1, math.nan, math.inf):
            with self.subTest(quantile=quantile):
                with self.assertRaises(HistogramError):
                    histogram.percentile(quantile)

    def test_histogram_rejects_invalid_bounds(self) -> None:
        for bounds in ((), (0.5, 0.5), (1.0, 0.5), (-1.0, 1.0), (1.0, math.inf)):
            with self.subTest(bounds=bounds):
                with self.assertRaises(HistogramError):
                    Histogram(bounds)

    def test_histogram_rejects_invalid_observations(self) -> None:
        histogram = Histogram(bounds=(1.0, 2.0))
        for value, count in ((-1.0, 1), (math.nan, 1), (1.0, 0), (1.0, 1.5), (1.0, True)):
            with self.subTest(value=value, count=count):
                with self.assertRaises(HistogramError):
                    histogram.observe(value, count=count)  # type: ignore[arg-type]

    def test_histogram_merge_and_mismatch(self) -> None:
        left = Histogram((1.0, 2.0))
        right = Histogram((1.0, 2.0))
        left.observe(0.5, count=2)
        right.observe(1.5, count=2)
        merged = left.merge(right)
        self.assertEqual(merged.counts, (2, 4))
        self.assertEqual(left.counts, (2, 2))
        with self.assertRaises(HistogramError):
            left.merge(Histogram((2.0, 4.0)))

    def test_histogram_reset_clears_counts_and_sum(self) -> None:
        histogram = self.make_histogram()
        histogram.reset()
        self.assertEqual(histogram.total_count, 0)
        self.assertEqual(histogram.total_sum, 0.0)
        self.assertEqual(histogram.counts, (0, 0, 0, 0))


class MonotonicCounterTests(unittest.TestCase):
    def test_counter_increase_without_resets(self) -> None:
        counter = MonotonicCounterSeries()
        counter.record(at(0), 100)
        counter.record(at(1), 110)
        counter.record(at(2), 115)
        self.assertEqual(counter.increase(at(0), at(3)), 15.0)
        self.assertAlmostEqual(counter.rate(at(0), at(3)), 15 / 180)

    def test_counter_increase_handles_one_reset(self) -> None:
        counter = MonotonicCounterSeries()
        counter.record(at(0), 100)
        counter.record(at(1), 110)
        counter.record(at(2), 5)
        counter.record(at(3), 15)
        self.assertEqual(counter.increase(at(0), at(3)), 25.0)

    def test_counter_increase_handles_multiple_resets(self) -> None:
        counter = MonotonicCounterSeries()
        for minute, value in ((0, 100), (1, 10), (2, 20), (3, 3), (4, 8)):
            counter.record(at(minute), value)
        self.assertEqual(counter.increase(at(0), at(5)), 28.0)
        self.assertEqual(calculate_counter_increase([100, 10, 20, 3, 8]), 28.0)

    def test_counter_rate_uses_query_duration_and_handles_reset(self) -> None:
        counter = MonotonicCounterSeries()
        counter.record(at(0), 50)
        counter.record(at(1), 60)
        counter.record(at(2), 4)
        self.assertAlmostEqual(counter.rate(at(0), at(2)), 14 / 120)

    def test_counter_uses_baseline_before_query_start(self) -> None:
        counter = MonotonicCounterSeries()
        counter.record(at(0), 100)
        counter.record(at(2), 120)
        self.assertEqual(counter.increase(at(1), at(3)), 20.0)
        self.assertAlmostEqual(counter.rate(at(1), at(3)), 20 / 120)

    def test_counter_returns_zero_with_insufficient_samples(self) -> None:
        counter = MonotonicCounterSeries()
        self.assertEqual(counter.increase(at(0), at(10)), 0.0)
        counter.record(at(0), 5)
        self.assertEqual(counter.increase(at(0), at(10)), 0.0)
        self.assertEqual(counter.rate(at(0), at(10)), 0.0)

    def test_counter_sorts_out_of_order_samples(self) -> None:
        counter = MonotonicCounterSeries()
        counter.record(at(2), 130)
        counter.record(at(0), 100)
        counter.record(at(1), 110)
        self.assertEqual(counter.increase(at(0), at(3)), 30.0)
        self.assertEqual([stamp for stamp, _ in counter.samples], [at(0), at(1), at(2)])

    def test_counter_uses_clock_and_validates_values(self) -> None:
        clock = FakeClock(at(5))
        counter = MonotonicCounterSeries(clock=clock)
        counter.record(value=10)
        self.assertEqual(counter.samples[0][0], at(5))
        for value in (-1, math.nan, math.inf):
            with self.subTest(value=value):
                with self.assertRaises(BucketSeriesError):
                    counter.record(at(6), value)

    def test_counter_prune_removes_old_samples(self) -> None:
        counter = MonotonicCounterSeries(retention=timedelta(minutes=5))
        counter.record(at(0), 10)
        counter.record(at(3), 20)
        counter.record(at(10), 30)
        self.assertEqual(counter.prune(now=at(10)), 2)
        self.assertEqual(counter.samples, ((at(10), 30.0),))

    def test_counter_increase_rejects_invalid_query(self) -> None:
        counter = MonotonicCounterSeries()
        with self.assertRaises(TimeWindowError):
            counter.increase(at(2), at(1))
        with self.assertRaises(BucketSeriesError):
            calculate_counter_increase([10, -1])


if __name__ == "__main__":
    unittest.main()

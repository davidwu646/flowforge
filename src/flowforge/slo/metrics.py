"""Histogram percentile estimation and reset-aware monotonic counters."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Sequence
from datetime import datetime, timedelta
from numbers import Real

from ._support import (
    ClockLike,
    coerce_nonnegative,
    coerce_timestamp,
    resolve_clock,
    validate_duration,
)
from .errors import BucketSeriesError, HistogramError, TimeWindowError


class HistogramBuckets:
    """Cumulative histogram with linear interpolation inside buckets."""

    def __init__(self, bounds: Sequence[float]) -> None:
        if isinstance(bounds, (str, bytes)) or not isinstance(bounds, Sequence) or not bounds:
            raise HistogramError("histogram bounds must be a non-empty sequence")
        parsed: list[float] = []
        for bound in bounds:
            if isinstance(bound, bool) or not isinstance(bound, Real):
                raise HistogramError("histogram bounds must be finite non-negative numbers")
            number = float(bound)
            if not math.isfinite(number) or number < 0:
                raise HistogramError("histogram bounds must be finite non-negative numbers")
            if parsed and number <= parsed[-1]:
                raise HistogramError("histogram bounds must be strictly increasing")
            parsed.append(number)
        self._bounds = tuple(parsed)
        self._counts = [0] * len(parsed)
        self._total_count = 0
        self._total_sum = 0.0

    @property
    def bounds(self) -> tuple[float, ...]:
        """Return configured inclusive upper bounds."""
        return self._bounds

    @property
    def counts(self) -> tuple[int, ...]:
        """Return cumulative counts for each finite bound."""
        return tuple(self._counts)

    @property
    def total_count(self) -> int:
        """Return the number of observations."""
        return self._total_count

    @property
    def total_sum(self) -> float:
        """Return the sum of observed values."""
        return self._total_sum

    @property
    def mean(self) -> float | None:
        """Return the arithmetic mean, or ``None`` when empty."""
        return self._total_sum / self._total_count if self._total_count else None

    def observe(self, value: float, count: int = 1) -> None:
        """Add ``count`` observations of ``value``."""

        if isinstance(value, bool) or not isinstance(value, Real):
            raise HistogramError("histogram value must be a finite non-negative number")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise HistogramError("histogram value must be a finite non-negative number")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise HistogramError("histogram observation count must be a positive integer")
        index = bisect_left(self._bounds, number)
        for position in range(index, len(self._counts)):
            self._counts[position] += count
        self._total_count += count
        self._total_sum += number * count

    def percentile(self, quantile: float) -> float | None:
        """Estimate a quantile in [0, 1] by linear interpolation; ``None`` if empty."""

        if isinstance(quantile, bool) or not isinstance(quantile, Real):
            raise HistogramError("quantile must be a finite number in [0, 1]")
        q = float(quantile)
        if not math.isfinite(q) or q < 0 or q > 1:
            raise HistogramError("quantile must be a finite number in [0, 1]")
        if self._total_count == 0:
            return None
        if q == 0:
            return 0.0
        target = q * self._total_count
        index = bisect_left(self._counts, target)
        previous_count = self._counts[index - 1] if index > 0 else 0
        previous_bound = self._bounds[index - 1] if index > 0 else 0.0
        if index < len(self._bounds):
            bucket_count = self._counts[index] - previous_count
            if bucket_count <= 0:
                return self._bounds[index]
            fraction = min(1.0, max(0.0, (target - previous_count) / bucket_count))
            return previous_bound + (self._bounds[index] - previous_bound) * fraction
        above_count = self._total_count - self._counts[-1]
        if above_count <= 0:
            return self._bounds[-1]
        width = self._bounds[-1] - self._bounds[-2] if len(self._bounds) > 1 else self._bounds[-1]
        fraction = (target - self._counts[-1]) / above_count
        return self._bounds[-1] + width * fraction

    def buckets(self, *, include_inf: bool = False) -> tuple[tuple[float, int], ...]:
        """Return finite cumulative buckets, optionally followed by ``+Inf``."""

        items = tuple(zip(self._bounds, self._counts, strict=True))
        return items + ((math.inf, self._total_count),) if include_inf else items

    def quantile(self, quantile: float) -> float | None:
        """Alias for :meth:`percentile`."""
        return self.percentile(quantile)

    def p50(self) -> float | None:
        """Estimate the 50th percentile."""
        return self.percentile(0.50)

    def p90(self) -> float | None:
        """Estimate the 90th percentile."""
        return self.percentile(0.90)

    def p95(self) -> float | None:
        """Estimate the 95th percentile."""
        return self.percentile(0.95)

    def p99(self) -> float | None:
        """Estimate the 99th percentile."""
        return self.percentile(0.99)

    def percentiles(self) -> dict[str, float | None]:
        """Return p50, p90, p95, and p99 estimates."""
        return {"p50": self.p50(), "p90": self.p90(), "p95": self.p95(), "p99": self.p99()}

    def merge(self, other: HistogramBuckets) -> HistogramBuckets:
        """Return a new histogram combining observations with identical bounds."""

        if not isinstance(other, HistogramBuckets) or other.bounds != self.bounds:
            raise HistogramError("histograms must have identical bounds to merge")
        merged = HistogramBuckets(self.bounds)
        merged._counts = [left + right for left, right in zip(self._counts, other._counts, strict=True)]
        merged._total_count = self._total_count + other._total_count
        merged._total_sum = self._total_sum + other._total_sum
        return merged

    def reset(self) -> None:
        """Clear all observations."""
        self._counts = [0] * len(self._bounds)
        self._total_count = 0
        self._total_sum = 0.0


Histogram = HistogramBuckets


def calculate_counter_increase(values: Sequence[float]) -> float:
    """Compute reset-aware increase for ordered monotonic counter values."""

    parsed = [
        coerce_nonnegative(value, field_name="counter value", error_type=BucketSeriesError)
        for value in values
    ]
    total = 0.0
    for previous, current in zip(parsed, parsed[1:]):
        total += current - previous if current >= previous else current
    return total


def _query_bounds(start: datetime | float | int, end: datetime | float | int) -> tuple[datetime, datetime]:
    start_time = coerce_timestamp(start, field_name="start")
    end_time = coerce_timestamp(end, field_name="end")
    if end_time <= start_time:
        raise TimeWindowError(
            "time window end must be later than start",
            details={"start": start_time.isoformat(), "end": end_time.isoformat()},
        )
    return start_time, end_time


class MonotonicCounterSeries:
    """Timestamped monotonic counter samples with reset-aware rate queries."""

    def __init__(
        self,
        *,
        clock: ClockLike | None = None,
        retention: timedelta | None = None,
        auto_prune: bool = False,
    ) -> None:
        if not isinstance(auto_prune, bool):
            raise BucketSeriesError("auto_prune must be a boolean")
        self._clock = resolve_clock(clock)
        self._retention = validate_duration(retention, field_name="retention", allow_none=True)
        self._auto_prune = auto_prune
        self._samples: dict[datetime, float] = {}

    @property
    def retention(self) -> timedelta | None:
        """Return the configured retention period, if any."""
        return self._retention

    @property
    def samples(self) -> tuple[tuple[datetime, float], ...]:
        """Return samples ordered by timestamp."""
        return tuple((stamp, self._samples[stamp]) for stamp in sorted(self._samples))

    def record(
        self,
        timestamp: datetime | float | int | None = None,
        value: float | None = None,
    ) -> None:
        """Record an absolute monotonic counter value at a timestamp."""

        if value is None:
            raise BucketSeriesError("counter value is required")
        stamp = self._clock() if timestamp is None else coerce_timestamp(timestamp)
        number = coerce_nonnegative(value, field_name="value", error_type=BucketSeriesError)
        self._samples[stamp] = number
        if self._auto_prune and self._retention is not None:
            self.prune(now=stamp)

    def prune(
        self,
        now: datetime | float | int | None = None,
        *,
        before: datetime | float | int | None = None,
    ) -> int:
        """Drop samples before the cutoff; return the removed count."""

        if now is not None and before is not None:
            raise BucketSeriesError("specify either now or before, not both")
        if before is not None:
            cutoff = coerce_timestamp(before, field_name="before")
        else:
            if self._retention is None:
                raise BucketSeriesError("prune requires retention or an explicit before cutoff")
            base = self._clock() if now is None else coerce_timestamp(now)
            cutoff = base - self._retention
        expired = [stamp for stamp in self._samples if stamp < cutoff]
        for stamp in expired:
            del self._samples[stamp]
        return len(expired)

    def _points(
        self,
        start: datetime,
        end: datetime,
        *,
        inclusive_end: bool,
    ) -> list[tuple[datetime, float]]:
        ordered = list(self.samples)
        baseline = [point for point in ordered if point[0] <= start]
        end_ok = (lambda stamp: stamp <= end) if inclusive_end else (lambda stamp: stamp < end)
        if baseline:
            return [baseline[-1]] + [point for point in ordered if start < point[0] and end_ok(point[0])]
        return [point for point in ordered if start <= point[0] and end_ok(point[0])]

    def increase(
        self,
        start: datetime | float | int,
        end: datetime | float | int,
        *,
        inclusive_end: bool = True,
    ) -> float:
        """Return reset-aware increase over the query window."""

        start_time, end_time = _query_bounds(start, end)
        points = self._points(start_time, end_time, inclusive_end=inclusive_end)
        return calculate_counter_increase([value for _, value in points])

    def rate(self, start: datetime | float | int, end: datetime | float | int) -> float:
        """Return reset-aware counter increase divided by query duration."""

        start_time, end_time = _query_bounds(start, end)
        points = self._points(start_time, end_time, inclusive_end=True)
        duration = (end_time - start_time).total_seconds()
        return calculate_counter_increase([value for _, value in points]) / duration


MonotonicCounter = MonotonicCounterSeries
CounterSeries = MonotonicCounterSeries


__all__ = [
    "CounterSeries",
    "Histogram",
    "HistogramBuckets",
    "MonotonicCounter",
    "MonotonicCounterSeries",
    "calculate_counter_increase",
]

"""Time windows, bucketed counter series, and public metric re-exports."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, IntEnum
from numbers import Real

from ._support import (
    EPOCH,
    Clock,
    ClockLike,
    coerce_nonnegative,
    coerce_timestamp,
    resolve_clock,
    utc_now,
    validate_duration,
)
from .errors import BucketSeriesError, SloValidationError, TimeWindowError
from .metrics import (
    CounterSeries,
    Histogram,
    HistogramBuckets,
    MonotonicCounter,
    MonotonicCounterSeries,
    calculate_counter_increase,
)


def _coerce_duration(value: timedelta, *, field_name: str, allow_none: bool = False) -> timedelta | None:
    return validate_duration(value, field_name=field_name, allow_none=allow_none)


class BucketSize(IntEnum):
    """Supported SLO aggregation bucket sizes, expressed in seconds."""

    ONE_MINUTE = 60
    MINUTE = 60
    FIVE_MINUTES = 300
    FIVE_MINUTE = 300
    ONE_HOUR = 3600
    HOUR = 3600

    def __str__(self) -> str:
        return {60: "1m", 300: "5m", 3600: "1h"}[int(self)]

    @classmethod
    def _missing_(cls, value: object) -> BucketSize | None:
        if not isinstance(value, str):
            return None
        aliases = {
            "1m": 60,
            "1min": 60,
            "1minute": 60,
            "60s": 60,
            "60": 60,
            "5m": 300,
            "5min": 300,
            "5minute": 300,
            "300s": 300,
            "300": 300,
            "1h": 3600,
            "1hr": 3600,
            "1hour": 3600,
            "60m": 3600,
            "3600s": 3600,
            "3600": 3600,
        }
        normalized = value.strip().lower().replace(" ", "")
        seconds = aliases.get(normalized)
        return cls(seconds) if seconds is not None else None


def coerce_bucket_size(value: BucketSize | str | int | float | timedelta) -> BucketSize:
    """Coerce a supported bucket size into :class:`BucketSize`."""

    if isinstance(value, BucketSize):
        return value
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
        if seconds.is_integer() and int(seconds) in (60, 300, 3600):
            return BucketSize(int(seconds))
    elif isinstance(value, str):
        try:
            return BucketSize(value)
        except ValueError:
            pass
    elif isinstance(value, Real) and not isinstance(value, bool):
        seconds = float(value)
        if seconds.is_integer() and int(seconds) in (60, 300, 3600):
            return BucketSize(int(seconds))
    raise BucketSeriesError(
        "bucket size must be 1m, 5m, or 1h",
        details={"value": repr(value)},
    )


class PartialBucketPolicy(str, Enum):
    """How queries handle buckets only partially covered by [start, end)."""

    PRORATE = "prorate"
    INCLUDE = "include"
    EXCLUDE = "exclude"


def _coerce_partial(value: PartialBucketPolicy | str) -> PartialBucketPolicy:
    if isinstance(value, PartialBucketPolicy):
        return value
    if isinstance(value, str):
        try:
            return PartialBucketPolicy(value.strip().lower())
        except ValueError:
            pass
    raise BucketSeriesError(
        "partial bucket policy must be prorate, include, or exclude",
        details={"value": repr(value)},
    )


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """A half-open UTC time interval ``[start, end)``."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start = coerce_timestamp(self.start, field_name="start")
        end = coerce_timestamp(self.end, field_name="end")
        if end <= start:
            raise TimeWindowError(
                "time window end must be later than start",
                details={"start": start.isoformat(), "end": end.isoformat()},
            )
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @property
    def duration(self) -> timedelta:
        """Return the window duration."""

        return self.end - self.start

    @property
    def duration_seconds(self) -> float:
        """Return the window duration in seconds."""

        return self.duration.total_seconds()

    def __contains__(self, timestamp: object) -> bool:
        try:
            stamp = coerce_timestamp(timestamp)
        except TimeWindowError:
            return False
        return self.start <= stamp < self.end

    def overlaps(self, other: TimeWindow) -> bool:
        """Return whether two half-open windows overlap."""

        return self.start < other.end and other.start < self.end

    def intersection(self, other: TimeWindow) -> TimeWindow | None:
        """Return the overlap with ``other``, or ``None`` when disjoint."""

        start = max(self.start, other.start)
        end = min(self.end, other.end)
        return TimeWindow(start, end) if end > start else None

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-compatible representation."""

        return {"start": self.start.isoformat(), "end": self.end.isoformat()}

    @classmethod
    def latest(
        cls,
        window: timedelta,
        *,
        end: datetime | float | int | None = None,
        clock: ClockLike | None = None,
    ) -> TimeWindow:
        """Return the most recent window ending at ``end`` or the clock time."""
        _coerce_duration(window, field_name="window")
        resolved_end = coerce_timestamp(end, field_name="end") if end is not None else resolve_clock(clock)()
        return cls(resolved_end - window, resolved_end)

    @classmethod
    def rolling(
        cls,
        window: timedelta,
        count: int,
        *,
        end: datetime | float | int | None = None,
        step: timedelta | None = None,
        clock: ClockLike | None = None,
    ) -> list[TimeWindow]:
        """Return chronological rolling windows, oldest first."""
        return rolling_windows(window, count, end=end, step=step, clock=clock)


def rolling_windows(
    window: timedelta,
    count: int,
    *,
    end: datetime | float | int | None = None,
    step: timedelta | None = None,
    clock: ClockLike | None = None,
) -> list[TimeWindow]:
    """Return ``count`` windows ending at/before ``end``, oldest first."""

    _coerce_duration(window, field_name="window")
    stride = _coerce_duration(step, field_name="step") if step is not None else window
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise SloValidationError(
            "count must be a positive integer",
            details={"field": "count", "value": repr(count)},
        )
    resolved_end = coerce_timestamp(end, field_name="end") if end is not None else resolve_clock(clock)()
    newest_first = [
        TimeWindow(
            resolved_end - window - stride * index,
            resolved_end - stride * index,
        )
        for index in range(count)
    ]
    return list(reversed(newest_first))


@dataclass(frozen=True, slots=True)
class BucketCounts:
    """Counts accumulated in one immutable epoch-aligned bucket."""

    start: datetime
    end: datetime
    good: float
    bad: float

    @property
    def total(self) -> float:
        """Return good plus bad counts."""

        return self.good + self.bad

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""

        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "good": self.good,
            "bad": self.bad,
        }


@dataclass(frozen=True, slots=True)
class WindowStats:
    """Aggregated counts, rate, and error ratio for a queried window."""

    start: datetime
    end: datetime
    good: float
    bad: float
    partial_buckets: PartialBucketPolicy = PartialBucketPolicy.PRORATE

    @property
    def total(self) -> float:
        """Return good plus bad counts."""

        return self.good + self.bad

    @property
    def rate(self) -> float:
        """Return total events per second over the requested window."""

        return self.total / (self.end - self.start).total_seconds()

    @property
    def error_ratio(self) -> float:
        """Return bad divided by total, or zero when there are no events."""

        return self.bad / self.total if self.total > 0 else 0.0

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""

        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "good": self.good,
            "bad": self.bad,
            "total": self.total,
            "rate": self.rate,
            "error_ratio": self.error_ratio,
            "partial_buckets": self.partial_buckets.value,
        }


class BucketSeries:
    """Epoch-aligned good/bad counters with optional retention pruning.

    ``record(timestamp, value=...)`` is shorthand for recording ``value`` good
    events. Partial edge buckets are prorated by default, because only bucket
    totals are retained; callers may choose inclusion or exclusion instead.
    """

    def __init__(
        self,
        bucket_size: BucketSize | str | int | float | timedelta,
        *,
        clock: ClockLike | None = None,
        retention: timedelta | None = None,
        auto_prune: bool = False,
    ) -> None:
        if not isinstance(auto_prune, bool):
            raise BucketSeriesError("auto_prune must be a boolean")
        self._bucket_size = coerce_bucket_size(bucket_size)
        self._clock = resolve_clock(clock)
        self._retention = _coerce_duration(retention, field_name="retention", allow_none=True)
        self._auto_prune = auto_prune
        self._buckets: dict[datetime, BucketCounts] = {}

    @property
    def bucket_size(self) -> BucketSize:
        """Return the configured bucket size."""

        return self._bucket_size

    @property
    def retention(self) -> timedelta | None:
        """Return the configured retention period, if any."""

        return self._retention

    def __len__(self) -> int:
        return len(self._buckets)

    def clear(self) -> None:
        """Remove all buckets."""

        self._buckets.clear()

    def _floor(self, timestamp: datetime) -> datetime:
        seconds = int(self._bucket_size)
        index = math.floor((timestamp - EPOCH).total_seconds() / seconds)
        return EPOCH + timedelta(seconds=index * seconds)

    def _bucket_end(self, start: datetime) -> datetime:
        return start + timedelta(seconds=int(self._bucket_size))

    def record(
        self,
        timestamp: datetime | float | int | None = None,
        good: float = 0.0,
        bad: float = 0.0,
        *,
        value: float | None = None,
    ) -> None:
        """Record good/bad counts, or a generic value as a good increment."""

        stamp = self._clock() if timestamp is None else coerce_timestamp(timestamp)
        good_count = coerce_nonnegative(good, field_name="good", error_type=BucketSeriesError)
        bad_count = coerce_nonnegative(bad, field_name="bad", error_type=BucketSeriesError)
        if value is not None:
            if good_count or bad_count:
                raise BucketSeriesError("value cannot be combined with good or bad counts")
            good_count = coerce_nonnegative(value, field_name="value", error_type=BucketSeriesError)
        start = self._floor(stamp)
        existing = self._buckets.get(start)
        if existing is None:
            current = BucketCounts(start, self._bucket_end(start), good_count, bad_count)
        else:
            current = BucketCounts(start, existing.end, existing.good + good_count, existing.bad + bad_count)
        self._buckets[start] = current
        if self._auto_prune and self._retention is not None:
            self.prune(now=stamp)

    def snapshot(self) -> tuple[BucketCounts, ...]:
        """Return immutable bucket snapshots in chronological order."""

        return tuple(self._buckets[key] for key in sorted(self._buckets))

    def get_bucket_at(self, timestamp: datetime | float | int) -> BucketCounts | None:
        """Return the bucket containing ``timestamp``, if present."""

        return self._buckets.get(self._floor(coerce_timestamp(timestamp)))

    def prune(
        self,
        now: datetime | float | int | None = None,
        *,
        before: datetime | float | int | None = None,
    ) -> int:
        """Drop buckets ending at or before the cutoff; return the removed count."""

        if now is not None and before is not None:
            raise BucketSeriesError("specify either now or before, not both")
        if before is not None:
            cutoff = coerce_timestamp(before, field_name="before")
        else:
            if self._retention is None:
                raise BucketSeriesError("prune requires retention or an explicit before cutoff")
            base = self._clock() if now is None else coerce_timestamp(now)
            cutoff = base - self._retention
        expired = [key for key, bucket in self._buckets.items() if bucket.end <= cutoff]
        for key in expired:
            del self._buckets[key]
        return len(expired)

    def prune_expired(self, now: datetime | float | int | None = None) -> int:
        """Alias for :meth:`prune` using configured retention."""
        return self.prune(now=now)

    def _query_window(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None,
    ) -> TimeWindow:
        if isinstance(start, TimeWindow):
            if end is not None:
                raise TimeWindowError("end must be omitted when start is a TimeWindow")
            return start
        if end is None:
            raise TimeWindowError("end is required when start is not a TimeWindow")
        return TimeWindow(coerce_timestamp(start), coerce_timestamp(end))

    def _aggregate(self, window: TimeWindow, policy: PartialBucketPolicy) -> tuple[float, float]:
        good_total = 0.0
        bad_total = 0.0
        bucket_seconds = float(int(self._bucket_size))
        for bucket in self._buckets.values():
            if bucket.end <= window.start or bucket.start >= window.end:
                continue
            if policy is PartialBucketPolicy.EXCLUDE and not (
                bucket.start >= window.start and bucket.end <= window.end
            ):
                continue
            overlap_start = max(bucket.start, window.start)
            overlap_end = min(bucket.end, window.end)
            overlap_seconds = (overlap_end - overlap_start).total_seconds()
            if overlap_seconds <= 0:
                continue
            factor = 1.0 if policy is PartialBucketPolicy.INCLUDE else overlap_seconds / bucket_seconds
            good_total += bucket.good * factor
            bad_total += bucket.bad * factor
        return good_total, bad_total

    def query(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> WindowStats:
        """Aggregate counts over ``[start, end)`` with the chosen partial policy."""

        window = self._query_window(start, end)
        policy = _coerce_partial(partial)
        good_total, bad_total = self._aggregate(window, policy)
        return WindowStats(window.start, window.end, good_total, bad_total, policy)

    def sum(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> float:
        """Return total good plus bad counts over a window."""
        return self.query(start, end, partial=partial).total

    def good_sum(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> float:
        """Return good counts over a window."""
        return self.query(start, end, partial=partial).good

    def bad_sum(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> float:
        """Return bad counts over a window."""
        return self.query(start, end, partial=partial).bad

    def rate(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> float:
        """Return total events per second over a window."""
        return self.query(start, end, partial=partial).rate

    def error_ratio(
        self,
        start: datetime | float | int | TimeWindow,
        end: datetime | float | int | None = None,
        *,
        partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
    ) -> float:
        """Return bad divided by total over a window."""
        return self.query(start, end, partial=partial).error_ratio

    def merge(self, other: BucketSeries, *, in_place: bool = False) -> BucketSeries:
        """Combine two same-resolution series without mutating sources by default."""

        if not isinstance(other, BucketSeries):
            raise BucketSeriesError("can only merge another BucketSeries")
        if self._bucket_size != other._bucket_size:
            raise BucketSeriesError(
                "cannot merge series with different bucket sizes",
                details={"left": str(self._bucket_size), "right": str(other._bucket_size)},
            )
        if self._retention is None or other._retention is None:
            retention = None
        else:
            retention = max(self._retention, other._retention)
        merged = BucketSeries(self._bucket_size, clock=self._clock, retention=retention)
        for key, bucket in self._buckets.items():
            merged._buckets[key] = bucket
        for key, bucket in other._buckets.items():
            existing = merged._buckets.get(key)
            if existing is None:
                merged._buckets[key] = bucket
            else:
                merged._buckets[key] = BucketCounts(
                    key,
                    existing.end,
                    existing.good + bucket.good,
                    existing.bad + bucket.bad,
                )
        if in_place:
            self._buckets = merged._buckets
            self._retention = retention
            return self
        return merged


def merge_series(left: BucketSeries, right: BucketSeries) -> BucketSeries:
    """Return a new series containing the sum of ``left`` and ``right``."""
    return left.merge(right)


__all__ = [
    "BucketCounts",
    "BucketSeries",
    "BucketSize",
    "Clock",
    "ClockLike",
    "CounterSeries",
    "Histogram",
    "HistogramBuckets",
    "MonotonicCounter",
    "MonotonicCounterSeries",
    "PartialBucketPolicy",
    "TimeWindow",
    "WindowStats",
    "calculate_counter_increase",
    "coerce_bucket_size",
    "coerce_timestamp",
    "merge_series",
    "resolve_clock",
    "rolling_windows",
    "utc_now",
]

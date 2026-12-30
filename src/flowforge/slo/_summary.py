"""Daily records, weekly rollups, error contributors, and anomaly detection."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from numbers import Real
from statistics import fmean, pstdev
from types import MappingProxyType

from .errors import SloValidationError


UTC = timezone.utc


def _coerce_day(value: object) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC).date()
        return value.astimezone(UTC).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise SloValidationError(
        "day must be a date, datetime, or ISO date string",
        details={"value": repr(value)},
    )


def _coerce_nonnegative(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise SloValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise SloValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return number


def _coerce_label(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\r\n\x00"):
        raise SloValidationError(
            "error label must be a non-empty single-line string",
            details={"value": repr(value)},
        )
    return value.strip()


def format_duration(value: timedelta) -> str:
    """Format a duration using compact SLO labels such as ``1h`` or ``30m``."""
    seconds = int(value.total_seconds())
    if seconds > 0 and seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds > 0 and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds > 0 and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


@dataclass(frozen=True, slots=True)
class DailyRecord:
    """One day of good/bad outcomes and optional error-label counts."""

    day: date
    good: float
    bad: float
    error_labels: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        day = _coerce_day(self.day)
        good = _coerce_nonnegative(self.good, field_name="good")
        bad = _coerce_nonnegative(self.bad, field_name="bad")
        if not isinstance(self.error_labels, Mapping):
            raise SloValidationError("error_labels must be a mapping")
        labels = {
            _coerce_label(label): _coerce_nonnegative(count, field_name="error label count")
            for label, count in self.error_labels.items()
        }
        object.__setattr__(self, "day", day)
        object.__setattr__(self, "good", good)
        object.__setattr__(self, "bad", bad)
        object.__setattr__(self, "error_labels", MappingProxyType(labels))

    @property
    def total(self) -> float:
        """Return good plus bad events."""
        return self.good + self.bad

    @property
    def observed(self) -> float:
        """Return good divided by total, or one when there is no traffic."""
        return self.good / self.total if self.total > 0 else 1.0

    @property
    def error_ratio(self) -> float:
        """Return bad divided by total, or zero when there is no traffic."""
        return self.bad / self.total if self.total > 0 else 0.0

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible daily record."""
        return {
            "day": self.day.isoformat(),
            "good": self.good,
            "bad": self.bad,
            "error_labels": dict(self.error_labels),
        }


@dataclass(frozen=True, slots=True)
class WeeklySummary:
    """Aggregated weekly SLO counts using Monday-Sunday ISO weeks."""

    week_start: date
    week_end: date
    good: float
    bad: float
    days: int

    @property
    def total(self) -> float:
        """Return good plus bad events."""
        return self.good + self.bad

    @property
    def observed(self) -> float:
        """Return good divided by total, or one when there is no traffic."""
        return self.good / self.total if self.total > 0 else 1.0

    @property
    def error_ratio(self) -> float:
        """Return bad divided by total, or zero when there is no traffic."""
        return self.bad / self.total if self.total > 0 else 0.0

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible weekly summary."""
        return {
            "week_start": self.week_start.isoformat(),
            "week_end": self.week_end.isoformat(),
            "good": self.good,
            "bad": self.bad,
            "total": self.total,
            "observed": self.observed,
            "error_ratio": self.error_ratio,
            "days": self.days,
        }


def aggregate_weekly(records: Iterable[DailyRecord]) -> list[WeeklySummary]:
    """Aggregate daily records into sorted Monday-Sunday weekly summaries."""
    buckets: dict[date, tuple[float, float, set[date]]] = {}
    for record in records:
        if not isinstance(record, DailyRecord):
            raise SloValidationError("weekly aggregation requires DailyRecord instances")
        week_start = record.day - timedelta(days=record.day.weekday())
        good, bad, days = buckets.get(week_start, (0.0, 0.0, set()))
        days.add(record.day)
        buckets[week_start] = (good + record.good, bad + record.bad, days)
    return [
        WeeklySummary(
            week_start=week_start,
            week_end=week_start + timedelta(days=6),
            good=good,
            bad=bad,
            days=len(days),
        )
        for week_start, (good, bad, days) in sorted(buckets.items())
    ]


weekly_summary = aggregate_weekly
weekly_summaries = aggregate_weekly
summarize_weekly = aggregate_weekly


@dataclass(frozen=True, slots=True)
class LabeledError:
    """A weighted error count associated with a single label."""

    label: str
    count: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "label", _coerce_label(self.label))
        object.__setattr__(self, "count", _coerce_nonnegative(self.count, field_name="count"))


@dataclass(frozen=True, slots=True)
class ErrorContributor:
    """A grouped error contributor and its share of total errors."""

    label: str
    count: float
    share: float

    @property
    def share_percent(self) -> float:
        """Return the contributor share as a percentage."""
        return self.share * 100.0

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible contributor."""
        return {
            "label": self.label,
            "count": self.count,
            "share": self.share,
            "share_percent": self.share_percent,
        }


def _iter_contributor_pairs(item: object) -> Iterable[tuple[object, object]]:
    if isinstance(item, DailyRecord):
        return item.error_labels.items()
    if isinstance(item, LabeledError):
        return ((item.label, item.count),)
    if isinstance(item, Mapping):
        if "label" in item:
            count = item.get("count", item.get("errors", item.get("value", 1.0)))
            return ((item["label"], count),)
        return item.items()
    if isinstance(item, (tuple, list)) and len(item) == 2:
        return ((item[0], item[1]),)
    raise SloValidationError(
        "error contributors accept DailyRecord, LabeledError, (label, count), or mapping entries"
    )


def top_error_contributors(
    records: Iterable[object] | Mapping[str, object],
    *,
    limit: int | None = None,
) -> list[ErrorContributor]:
    """Group error counts by label and return descending contributors and shares."""
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
    ):
        raise SloValidationError("limit must be a positive integer")
    if isinstance(records, Mapping):
        items: Iterable[object] = (records,) if "label" in records else tuple(records.items())
    else:
        items = records
    totals: dict[str, float] = {}
    for item in items:
        for label_value, count_value in _iter_contributor_pairs(item):
            label = _coerce_label(label_value)
            count = _coerce_nonnegative(count_value, field_name="error count")
            totals[label] = totals.get(label, 0.0) + count
    overall = sum(totals.values())
    if overall <= 0:
        return []
    ordered = sorted(
        ((label, count) for label, count in totals.items() if count > 0),
        key=lambda pair: (-pair[1], pair[0]),
    )
    if limit is not None:
        ordered = ordered[:limit]
    return [ErrorContributor(label, count, count / overall) for label, count in ordered]


group_error_contributors = top_error_contributors
top_errors = top_error_contributors


@dataclass(frozen=True, slots=True)
class AnomalyResult:
    """Z-score anomaly assessment for one daily error ratio."""

    day: date
    error_ratio: float
    trailing_mean: float | None
    trailing_std: float | None
    z_score: float | None
    is_anomaly: bool
    sample_count: int

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible anomaly result."""
        return {
            "day": self.day.isoformat(),
            "error_ratio": self.error_ratio,
            "trailing_mean": self.trailing_mean,
            "trailing_std": self.trailing_std,
            "z_score": self.z_score,
            "is_anomaly": self.is_anomaly,
            "sample_count": self.sample_count,
        }


def detect_anomalies(
    records: Iterable[DailyRecord],
    *,
    lookback: int = 7,
    threshold: float = 3.0,
    min_periods: int = 2,
) -> list[AnomalyResult]:
    """Flag daily error-ratio spikes using trailing population z-scores."""
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback <= 0:
        raise SloValidationError("lookback must be a positive integer")
    if isinstance(min_periods, bool) or not isinstance(min_periods, int) or min_periods <= 0:
        raise SloValidationError("min_periods must be a positive integer")
    if isinstance(threshold, bool) or not isinstance(threshold, Real):
        raise SloValidationError("threshold must be a positive finite number")
    limit = float(threshold)
    if not math.isfinite(limit) or limit <= 0:
        raise SloValidationError("threshold must be a positive finite number")
    daily: dict[date, list[float]] = {}
    for record in records:
        if not isinstance(record, DailyRecord):
            raise SloValidationError("anomaly detection requires DailyRecord instances")
        values = daily.setdefault(record.day, [0.0, 0.0])
        values[0] += record.good
        values[1] += record.bad
    ordered_days = sorted(daily)
    ratios = [
        bad / (good + bad) if good + bad > 0 else 0.0
        for good, bad in (daily[day] for day in ordered_days)
    ]
    results: list[AnomalyResult] = []
    for index, day in enumerate(ordered_days):
        trailing = ratios[max(0, index - lookback):index]
        current = ratios[index]
        if len(trailing) < min_periods:
            results.append(AnomalyResult(day, current, None, None, None, False, len(trailing)))
            continue
        mean = fmean(trailing)
        std = pstdev(trailing)
        if std == 0:
            z_score = 0.0 if current == mean else math.copysign(math.inf, current - mean)
        else:
            z_score = (current - mean) / std
        results.append(
            AnomalyResult(
                day=day,
                error_ratio=current,
                trailing_mean=mean,
                trailing_std=std,
                z_score=z_score,
                is_anomaly=z_score >= limit,
                sample_count=len(trailing),
            )
        )
    return results


def anomaly_days(
    records: Iterable[DailyRecord],
    *,
    lookback: int = 7,
    threshold: float = 3.0,
    min_periods: int = 2,
) -> list[date]:
    """Return only dates flagged as error-ratio anomalies."""
    return [
        result.day
        for result in detect_anomalies(
            records,
            lookback=lookback,
            threshold=threshold,
            min_periods=min_periods,
        )
        if result.is_anomaly
    ]


__all__ = [
    "AnomalyResult",
    "DailyRecord",
    "ErrorContributor",
    "LabeledError",
    "WeeklySummary",
    "aggregate_weekly",
    "anomaly_days",
    "detect_anomalies",
    "format_duration",
    "group_error_contributors",
    "summarize_weekly",
    "top_error_contributors",
    "top_errors",
    "weekly_summaries",
    "weekly_summary",
]

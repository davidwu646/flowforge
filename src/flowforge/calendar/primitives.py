"""Validation helpers, time ranges, and range algebra shared by calendars."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from types import MappingProxyType

from flowforge.calendar.errors import CalendarValidationError


def _validate_calendar_name(value: object, *, field: str = "name") -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise CalendarValidationError(
            f"{field} must be a non-empty single-line string",
            details={"field": field, "value": repr(value)},
        )
    return value


def validate_aware_datetime(value: object, *, field: str = "datetime") -> datetime:
    """Validate and return a timezone-aware :class:`datetime`."""

    if not isinstance(value, datetime) or value.tzinfo is None:
        raise CalendarValidationError(
            f"{field} must be a timezone-aware datetime",
            details={"field": field, "value": repr(value)},
        )
    try:
        offset = value.utcoffset()
    except Exception as exc:  # pragma: no cover - defensive against custom tzinfo
        raise CalendarValidationError(
            f"{field} has an invalid timezone offset",
            details={"field": field},
        ) from exc
    if offset is None:
        raise CalendarValidationError(
            f"{field} must have a concrete UTC offset",
            details={"field": field, "value": repr(value)},
        )
    return value


def validate_date(value: object, *, field: str = "date") -> date:
    """Validate and return a plain :class:`date` (rejecting ``datetime``)."""

    if type(value) is not date:
        raise CalendarValidationError(
            f"{field} must be a datetime.date value",
            details={"field": field, "value": repr(value)},
        )
    return value


def _validate_year_month(year: object, month: object) -> tuple[int, int]:
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        raise CalendarValidationError(
            "year must be an integer between 1 and 9999",
            details={"field": "year", "value": repr(year)},
        )
    if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
        raise CalendarValidationError(
            "month must be an integer between 1 and 12",
            details={"field": "month", "value": repr(month)},
        )
    return year, month


def _days_in_month(year: int, month: int) -> int:
    """Return the number of days in a Gregorian calendar month."""

    if month == 2:
        is_leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        return 29 if is_leap else 28
    if month in (4, 6, 9, 11):
        return 30
    return 31


@dataclass(frozen=True, slots=True)
class TimeRange:
    """A half-open local wall-clock working interval ``[start, end)``."""

    start: time
    end: time

    def __post_init__(self) -> None:
        if type(self.start) is not time or type(self.end) is not time:
            raise CalendarValidationError(
                "TimeRange bounds must be datetime.time values",
                details={"start": repr(self.start), "end": repr(self.end)},
            )
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise CalendarValidationError(
                "TimeRange bounds must be naive wall-clock times",
                details={"start": repr(self.start), "end": repr(self.end)},
            )
        if self.start >= self.end:
            raise CalendarValidationError(
                "TimeRange end must be after start",
                details={"start": self.start.isoformat(), "end": self.end.isoformat()},
            )


_EMPTY_WEEK: tuple[tuple[TimeRange, ...], ...] = tuple(() for _ in range(7))


def _normalize_ranges(value: object, *, field: str) -> tuple[TimeRange, ...]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise CalendarValidationError(
            f"{field} must be an iterable of TimeRange values",
            details={"field": field, "value": repr(value)},
        )
    items = tuple(value)
    for item in items:
        if not isinstance(item, TimeRange):
            raise CalendarValidationError(
                f"{field} must contain only TimeRange values",
                details={"field": field, "value": repr(item)},
            )
    ordered = tuple(sorted(items, key=lambda item: (item.start, item.end)))
    for previous, current in zip(ordered, ordered[1:]):
        if current.start < previous.end:
            raise CalendarValidationError(
                f"{field} contains overlapping working ranges",
                details={
                    "field": field,
                    "previous": (previous.start.isoformat(), previous.end.isoformat()),
                    "current": (current.start.isoformat(), current.end.isoformat()),
                },
            )
    return ordered


def _merge_ranges(*collections: Sequence[TimeRange]) -> tuple[TimeRange, ...]:
    flat = sorted(
        (item for collection in collections for item in collection),
        key=lambda item: (item.start, item.end),
    )
    if not flat:
        return ()
    merged: list[TimeRange] = [flat[0]]
    for current in flat[1:]:
        previous = merged[-1]
        if current.start <= previous.end:
            if current.end > previous.end:
                merged[-1] = TimeRange(previous.start, current.end)
        else:
            merged.append(current)
    return tuple(merged)


def _intersect_ranges(
    left: Sequence[TimeRange], right: Sequence[TimeRange]
) -> tuple[TimeRange, ...]:
    intersections: list[TimeRange] = []
    left_index = 0
    right_index = 0
    while left_index < len(left) and right_index < len(right):
        left_range = left[left_index]
        right_range = right[right_index]
        start = max(left_range.start, right_range.start)
        end = min(left_range.end, right_range.end)
        if start < end:
            intersections.append(TimeRange(start, end))
        if left_range.end <= right_range.end:
            left_index += 1
        else:
            right_index += 1
    return _merge_ranges(intersections)


def _normalize_holidays(value: object) -> frozenset[date]:
    if value is None:
        return frozenset()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise CalendarValidationError(
            "holidays must be an iterable of datetime.date values",
            details={"field": "holidays", "value": repr(value)},
        )
    holidays: set[date] = set()
    for item in value:
        holidays.add(validate_date(item, field="holidays item"))
    return frozenset(holidays)


def _normalize_date_range_map(
    value: object, *, field: str
) -> MappingProxyType[date, tuple[TimeRange, ...]]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise CalendarValidationError(
            f"{field} must be a mapping of dates to TimeRange sequences",
            details={"field": field, "value": repr(value)},
        )
    normalized: dict[date, tuple[TimeRange, ...]] = {}
    for key, ranges in value.items():
        day = validate_date(key, field=f"{field} key")
        normalized[day] = _normalize_ranges(ranges, field=f"{field}[{day.isoformat()}]")
    return MappingProxyType(normalized)


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


__all__ = ["TimeRange", "validate_aware_datetime", "validate_date"]

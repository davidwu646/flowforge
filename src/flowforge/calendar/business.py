"""Immutable business calendars with timezone-aware working-time arithmetic."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flowforge.calendar.errors import (
    CalendarConflictError,
    CalendarValidationError,
)
from flowforge.calendar.primitives import (
    TimeRange,
    _EMPTY_WEEK,
    _days_in_month,
    _intersect_ranges,
    _merge_ranges,
    _normalize_date_range_map,
    _normalize_holidays,
    _normalize_ranges,
    _utc,
    _validate_calendar_name,
    _validate_year_month,
    validate_aware_datetime,
    validate_date,
)


class BusinessCalendar:
    """An immutable local-time business calendar with DST-aware arithmetic."""

    __slots__ = (
        "_name",
        "_timezone_name",
        "_timezone",
        "_weekday_hours",
        "_holidays",
        "_exceptional_working_days",
        "_half_days",
    )

    def __init__(
        self,
        name: str,
        timezone_name: str,
        *,
        weekday_hours: Sequence[Sequence[TimeRange]] | None = None,
        holidays: Iterable[date] | None = None,
        exceptional_working_days: Mapping[date, Sequence[TimeRange]] | None = None,
        half_days: Mapping[date, Sequence[TimeRange]] | None = None,
    ) -> None:
        validated_name = _validate_calendar_name(name, field="calendar name")
        if not isinstance(timezone_name, str) or not timezone_name.strip():
            raise CalendarValidationError(
                "timezone_name must be a non-empty IANA timezone name",
                details={"field": "timezone_name", "value": repr(timezone_name)},
            )
        try:
            zone = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise CalendarValidationError(
                f"Unknown timezone {timezone_name!r}",
                details={"field": "timezone_name", "value": timezone_name},
            ) from exc

        if weekday_hours is None:
            normalized_week = _EMPTY_WEEK
        else:
            if isinstance(weekday_hours, (str, bytes, Mapping)) or not isinstance(
                weekday_hours, Iterable
            ):
                raise CalendarValidationError(
                    "weekday_hours must contain seven daily TimeRange sequences",
                    details={"field": "weekday_hours", "value": repr(weekday_hours)},
                )
            daily_hours = tuple(weekday_hours)
            if len(daily_hours) != 7:
                raise CalendarValidationError(
                    "weekday_hours must contain exactly seven entries",
                    details={"field": "weekday_hours", "count": len(daily_hours)},
                )
            normalized_week = tuple(
                _normalize_ranges(day_ranges, field=f"weekday_hours[{index}]")
                for index, day_ranges in enumerate(daily_hours)
            )

        normalized_holidays = _normalize_holidays(holidays)
        normalized_exceptions = _normalize_date_range_map(
            exceptional_working_days, field="exceptional_working_days"
        )
        normalized_half_days = _normalize_date_range_map(half_days, field="half_days")

        object.__setattr__(self, "_name", validated_name)
        object.__setattr__(self, "_timezone_name", timezone_name)
        object.__setattr__(self, "_timezone", zone)
        object.__setattr__(self, "_weekday_hours", normalized_week)
        object.__setattr__(self, "_holidays", normalized_holidays)
        object.__setattr__(self, "_exceptional_working_days", normalized_exceptions)
        object.__setattr__(self, "_half_days", normalized_half_days)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __repr__(self) -> str:
        return (
            f"BusinessCalendar(name={self._name!r}, timezone_name={self._timezone_name!r})"
        )

    @property
    def name(self) -> str:
        """Return the calendar name."""

        return self._name

    @property
    def timezone_name(self) -> str:
        """Return the IANA timezone name used by the calendar."""

        return self._timezone_name

    @property
    def timezone(self) -> ZoneInfo:
        """Return the resolved :class:`ZoneInfo` instance."""

        return self._timezone

    @property
    def weekday_hours(self) -> tuple[tuple[TimeRange, ...], ...]:
        """Return immutable Monday-through-Sunday working ranges."""

        return self._weekday_hours

    @property
    def holidays(self) -> frozenset[date]:
        """Return the immutable holiday set."""

        return self._holidays

    @property
    def exceptional_working_days(self) -> MappingProxyType[date, tuple[TimeRange, ...]]:
        """Return immutable working-hour overrides keyed by date."""

        return self._exceptional_working_days

    @property
    def half_days(self) -> MappingProxyType[date, tuple[TimeRange, ...]]:
        """Return immutable half-day hour overrides keyed by date."""

        return self._half_days

    def _ranges_for_date(self, day: date) -> tuple[TimeRange, ...]:
        if day in self._exceptional_working_days:
            base = self._exceptional_working_days[day]
        elif day in self._holidays:
            return ()
        else:
            base = self._weekday_hours[day.weekday()]
        half_day = self._half_days.get(day)
        if half_day:
            return _intersect_ranges(base, half_day)
        return base

    def _has_any_business_hours(self) -> bool:
        return any(self._weekday_hours) or any(
            bool(ranges) for ranges in self._exceptional_working_days.values()
        )

    def _utc_bounds_for_range(self, day: date, item: TimeRange) -> tuple[datetime, datetime]:
        start_local = datetime.combine(day, item.start, tzinfo=self._timezone)
        end_local = datetime.combine(day, item.end, tzinfo=self._timezone)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)
        if end_utc < start_utc:
            end_utc = start_utc
        return start_utc, end_utc

    def is_business_time(self, instant: datetime) -> bool:
        """Return whether an aware instant falls inside local business hours."""

        validated = validate_aware_datetime(instant, field="instant")
        local = validated.astimezone(self._timezone)
        local_clock = local.time()
        return any(
            item.start <= local_clock < item.end
            for item in self._ranges_for_date(local.date())
        )

    def is_working_day(self, day: date) -> bool:
        """Return whether a local date has at least one working period."""

        validated = validate_date(day, field="day")
        return bool(self._ranges_for_date(validated))

    def next_business_start(self, instant: datetime) -> datetime | None:
        """Return the first business-time instant at or after ``instant``."""

        validated = validate_aware_datetime(instant, field="instant")
        if self.is_business_time(validated):
            return validated
        if not self._has_any_business_hours():
            return None

        instant_utc = _utc(validated)
        day = validated.astimezone(self._timezone).date()
        if any(self._weekday_hours):
            limit = 370
            last_exception: date | None = None
        else:
            exception_dates = [
                key for key, values in self._exceptional_working_days.items() if values
            ]
            if not exception_dates:
                return None
            last_exception = max(exception_dates)
            limit = None

        scanned = 0
        while day <= date.max:
            if limit is not None and scanned >= limit:
                break
            if last_exception is not None and day > last_exception:
                break
            for item in self._ranges_for_date(day):
                open_utc, _ = self._utc_bounds_for_range(day, item)
                if open_utc >= instant_utc:
                    return open_utc.astimezone(validated.tzinfo)
            try:
                day += timedelta(days=1)
            except OverflowError:
                break
            scanned += 1
        return None

    def business_time_between(self, start: datetime, end: datetime) -> timedelta:
        """Return signed business elapsed time between two aware instants."""

        start_dt = validate_aware_datetime(start, field="start")
        end_dt = validate_aware_datetime(end, field="end")
        start_utc = _utc(start_dt)
        end_utc = _utc(end_dt)
        if start_utc == end_utc:
            return timedelta()
        sign = 1
        if start_utc > end_utc:
            start_utc, end_utc = end_utc, start_utc
            sign = -1
        if not self._has_any_business_hours():
            return timedelta()

        first_day = start_utc.astimezone(self._timezone).date()
        last_day = end_utc.astimezone(self._timezone).date()
        total = timedelta()
        day = first_day
        while day <= last_day:
            for item in self._ranges_for_date(day):
                interval_start, interval_end = self._utc_bounds_for_range(day, item)
                overlap_start = max(interval_start, start_utc)
                overlap_end = min(interval_end, end_utc)
                if overlap_end > overlap_start:
                    total += overlap_end - overlap_start
            try:
                day += timedelta(days=1)
            except OverflowError:
                break
        return total if sign > 0 else -total

    def add_business_time(self, instant: datetime, duration: timedelta) -> datetime:
        """Advance an aware instant by a non-negative amount of business time."""

        validated = validate_aware_datetime(instant, field="instant")
        if not isinstance(duration, timedelta):
            raise CalendarValidationError(
                "duration must be a datetime.timedelta value",
                details={"field": "duration", "value": repr(duration)},
            )
        if duration < timedelta(0):
            raise CalendarValidationError(
                "duration must be non-negative",
                details={"field": "duration", "value": str(duration)},
            )
        if duration == timedelta(0):
            return validated
        if not self._has_any_business_hours():
            return validated

        target_tz = validated.tzinfo
        cursor_utc = _utc(validated)
        remaining = duration
        day = validated.astimezone(self._timezone).date()
        recursive_weekdays = any(self._weekday_hours)
        last_exception = max(
            (key for key, values in self._exceptional_working_days.items() if values),
            default=None,
        )

        while day <= date.max:
            if not recursive_weekdays and last_exception is not None and day > last_exception:
                return cursor_utc.astimezone(target_tz)  # type: ignore[arg-type]
            for item in self._ranges_for_date(day):
                interval_start, interval_end = self._utc_bounds_for_range(day, item)
                if cursor_utc >= interval_end:
                    continue
                if cursor_utc < interval_start:
                    cursor_utc = interval_start
                available = interval_end - cursor_utc
                if remaining <= available:
                    target_utc = cursor_utc + remaining
                    return target_utc.astimezone(target_tz)  # type: ignore[arg-type]
                remaining -= available
                cursor_utc = interval_end
            try:
                day += timedelta(days=1)
            except OverflowError:
                break
        return cursor_utc.astimezone(target_tz)  # type: ignore[arg-type]

    def add_business_days(self, instant: datetime, days: int) -> datetime:
        """Add a non-negative number of working days to an aware instant."""

        validated = validate_aware_datetime(instant, field="instant")
        if isinstance(days, bool) or not isinstance(days, int):
            raise CalendarValidationError(
                "days must be a non-negative integer",
                details={"field": "days", "value": repr(days)},
            )
        if days < 0:
            raise CalendarValidationError(
                "days must be non-negative",
                details={"field": "days", "value": days},
            )
        if days == 0:
            return validated
        if not self._has_any_business_hours():
            return validated

        original_tz = validated.tzinfo
        remaining = days
        current = validated
        if not self.is_business_time(current):
            next_open = self.next_business_start(current)
            if next_open is None:
                return validated
            current = next_open
            remaining -= 1
            if remaining == 0:
                return current.astimezone(original_tz)  # type: ignore[arg-type]

        local = current.astimezone(self._timezone)
        wall_time = local.time().replace(tzinfo=None)
        day = local.date()
        added = 0
        while added < remaining:
            try:
                day += timedelta(days=1)
            except OverflowError:
                return current.astimezone(original_tz)  # type: ignore[arg-type]
            if self.is_working_day(day):
                added += 1
        target_local = datetime.combine(day, wall_time, tzinfo=self._timezone)
        return target_local.astimezone(original_tz)  # type: ignore[arg-type]

    def business_days_between(self, start: datetime, end: datetime) -> int:
        """Return signed count of business-day openings in ``[start, end)``."""

        start_dt = validate_aware_datetime(start, field="start")
        end_dt = validate_aware_datetime(end, field="end")
        start_utc = _utc(start_dt)
        end_utc = _utc(end_dt)
        if start_utc == end_utc:
            return 0
        if start_utc > end_utc:
            return -self.business_days_between(end_dt, start_dt)
        if not self._has_any_business_hours():
            return 0

        day = start_utc.astimezone(self._timezone).date()
        last_day = end_utc.astimezone(self._timezone).date()
        count = 0
        while day <= last_day:
            ranges = self._ranges_for_date(day)
            if ranges:
                opening_utc, _ = self._utc_bounds_for_range(day, ranges[0])
                if start_utc <= opening_utc < end_utc:
                    count += 1
            try:
                day += timedelta(days=1)
            except OverflowError:
                break
        return count

    def nth_business_day_of_month(self, year: int, month: int, n: int) -> date | None:
        """Return the ``n``-th working day of a month, or ``None`` if absent."""

        validated_year, validated_month = _validate_year_month(year, month)
        if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
            raise CalendarValidationError(
                "n must be a positive integer",
                details={"field": "n", "value": repr(n)},
            )
        last_day = _days_in_month(validated_year, validated_month)
        found = 0
        for day_number in range(1, last_day + 1):
            candidate = date(validated_year, validated_month, day_number)
            if self.is_working_day(candidate):
                found += 1
                if found == n:
                    return candidate
        return None

    def last_business_day_of_month(self, year: int, month: int) -> date | None:
        """Return the last working day of a month, or ``None`` if absent."""

        validated_year, validated_month = _validate_year_month(year, month)
        last_day = _days_in_month(validated_year, validated_month)
        for day_number in range(last_day, 0, -1):
            candidate = date(validated_year, validated_month, day_number)
            if self.is_working_day(candidate):
                return candidate
        return None

    def working_days_in_month(self, year: int, month: int) -> tuple[date, ...]:
        """Return all working dates in a month in ascending order."""

        validated_year, validated_month = _validate_year_month(year, month)
        last_day = _days_in_month(validated_year, validated_month)
        working_days: list[date] = []
        for day_number in range(1, last_day + 1):
            candidate = date(validated_year, validated_month, day_number)
            if self.is_working_day(candidate):
                working_days.append(candidate)
        return tuple(working_days)

    def _require_compatible(self, other: object) -> BusinessCalendar:
        if not isinstance(other, BusinessCalendar):
            raise TypeError("other must be a BusinessCalendar")
        if self._timezone_name != other._timezone_name:
            raise CalendarConflictError(
                f"Cannot combine calendars from {self._timezone_name!r} and "
                f"{other._timezone_name!r}",
                name=other.name,
            )
        return other

    @staticmethod
    def _combined_name(left: str, right: str, operation: str, name: str | None) -> str:
        return name if name is not None else f"{left}.{operation}.{right}"

    def merge(self, other: BusinessCalendar, *, name: str | None = None) -> BusinessCalendar:
        """Return the union of two calendars with matching timezones."""

        compatible = self._require_compatible(other)
        weekday_hours = tuple(
            _merge_ranges(self._weekday_hours[index], compatible._weekday_hours[index])
            for index in range(7)
        )
        holidays = self._holidays | compatible._holidays
        exception_dates = set(self._exceptional_working_days) | set(
            compatible._exceptional_working_days
        )
        exceptional = {
            day: _merge_ranges(
                self._exceptional_working_days.get(day, ()),
                compatible._exceptional_working_days.get(day, ()),
            )
            for day in exception_dates
        }
        half_day_dates = set(self._half_days) | set(compatible._half_days)
        half_days = {
            day: _merge_ranges(
                self._half_days.get(day, ()), compatible._half_days.get(day, ())
            )
            for day in half_day_dates
        }
        return BusinessCalendar(
            self._combined_name(self._name, compatible.name, "union", name),
            self._timezone_name,
            weekday_hours=weekday_hours,
            holidays=holidays,
            exceptional_working_days=exceptional,
            half_days=half_days,
        )

    def union(self, other: BusinessCalendar, *, name: str | None = None) -> BusinessCalendar:
        """Alias for :meth:`merge`."""

        return self.merge(other, name=name)

    def intersection(
        self, other: BusinessCalendar, *, name: str | None = None
    ) -> BusinessCalendar:
        """Return the overlap of two calendars with matching timezones."""

        compatible = self._require_compatible(other)
        weekday_hours = tuple(
            _intersect_ranges(
                self._weekday_hours[index], compatible._weekday_hours[index]
            )
            for index in range(7)
        )
        holidays = self._holidays | compatible._holidays
        special_dates = (
            set(self._exceptional_working_days)
            | set(compatible._exceptional_working_days)
            | set(self._half_days)
            | set(compatible._half_days)
        )
        exceptional: dict[date, tuple[TimeRange, ...]] = {}
        for day in special_dates:
            effective = _intersect_ranges(
                self._ranges_for_date(day), compatible._ranges_for_date(day)
            )
            normal = () if day in holidays else weekday_hours[day.weekday()]
            if effective != normal:
                exceptional[day] = effective
        return BusinessCalendar(
            self._combined_name(self._name, compatible.name, "intersection", name),
            self._timezone_name,
            weekday_hours=weekday_hours,
            holidays=holidays,
            exceptional_working_days=exceptional,
        )


__all__ = ["BusinessCalendar"]

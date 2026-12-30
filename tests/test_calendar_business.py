"""Tests for business calendars, working-time arithmetic, and calendar algebra."""

from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from flowforge.calendar import (
    BusinessCalendar,
    CalendarConflictError,
    CalendarNotFoundError,
    CalendarRegistry,
    CalendarValidationError,
    TimeRange,
    add_business_days,
    month_bounds,
    month_end,
    month_start,
    next_month_end,
    previous_month_end,
)


UTC = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def week(
    *ranges: TimeRange,
    days: int = 5,
) -> list[tuple[TimeRange, ...]]:
    """Build seven-day weekday hours, defaulting to Monday-Friday."""

    return [tuple(ranges) for _ in range(days)] + [() for _ in range(7 - days)]


def standard_week() -> list[tuple[TimeRange, ...]]:
    """Return Monday-Friday 09:00-17:00 weekday hours."""

    return week(TimeRange(time(9), time(17)))


def every_day() -> list[tuple[TimeRange, ...]]:
    """Return seven-day 09:00-17:00 weekday hours."""

    return week(TimeRange(time(9), time(17)), days=7)


def monday_calendar(
    *,
    timezone_name: str = "UTC",
    hours: list[tuple[TimeRange, ...]] | None = None,
    holidays: set[date] | None = None,
    exceptional_working_days: dict[date, list[TimeRange]] | None = None,
    half_days: dict[date, list[TimeRange]] | None = None,
) -> BusinessCalendar:
    """Create a Monday-Friday 09:00-17:00 calendar for compact tests."""

    return BusinessCalendar(
        "standard",
        timezone_name,
        weekday_hours=hours if hours is not None else standard_week(),
        holidays=holidays or set(),
        exceptional_working_days=exceptional_working_days or {},
        half_days=half_days or {},
    )


def at(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    *,
    tz=UTC,
) -> datetime:
    """Build a timezone-aware datetime."""

    return datetime(year, month, day, hour, minute, second, tzinfo=tz)


class ValidationAndConstructionTests(unittest.TestCase):
    def test_default_weekdays_are_empty_and_closed(self) -> None:
        cal = BusinessCalendar("empty", "UTC")
        saturday = at(2026, 1, 3, 12)
        self.assertEqual(cal.weekday_hours, ((), (), (), (), (), (), ()))
        self.assertFalse(cal.is_business_time(saturday))
        self.assertIsNone(cal.next_business_start(saturday))
        self.assertEqual(cal.business_time_between(saturday, saturday + timedelta(days=3)), timedelta())
        self.assertEqual(cal.add_business_time(saturday, timedelta(hours=2)), saturday)

    def test_rejects_unknown_timezone(self) -> None:
        with self.assertRaises(CalendarValidationError) as ctx:
            BusinessCalendar("bad", "Not/A_Zone")
        self.assertEqual(ctx.exception.code, "CALENDAR_VALIDATION_ERROR")

    def test_rejects_naive_or_empty_clock_timezone(self) -> None:
        for value in ("", "  ", None, 12):
            with self.subTest(value=value):
                with self.assertRaises(CalendarValidationError):
                    BusinessCalendar("bad", value)  # type: ignore[arg-type]

    def test_rejects_wrong_weekday_count(self) -> None:
        for hours in (
            [],
            [(TimeRange(time(9), time(17)),)] * 6,
            week(TimeRange(time(9), time(17)), days=7) + [()],
        ):
            with self.subTest(count=len(hours)):
                with self.assertRaises(CalendarValidationError):
                    BusinessCalendar("bad", "UTC", weekday_hours=hours)

    def test_rejects_end_not_after_start(self) -> None:
        for start, end in ((time(9), time(9)), (time(17), time(9))):
            with self.subTest(start=start, end=end):
                with self.assertRaises(CalendarValidationError):
                    TimeRange(start, end)

    def test_rejects_overlapping_ranges(self) -> None:
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar(
                "overlap",
                "UTC",
                weekday_hours=week(TimeRange(time(9), time(13)), TimeRange(time(12), time(17))),
            )

    def test_rejects_duplicate_adjacent_range_start(self) -> None:
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar(
                "duplicate",
                "UTC",
                weekday_hours=week(TimeRange(time(9), time(12)), TimeRange(time(9), time(10))),
            )

    def test_rejects_overnight_ranges(self) -> None:
        with self.assertRaises(CalendarValidationError):
            TimeRange(time(22), time(6))

    def test_rejects_time_not_time(self) -> None:
        with self.assertRaises(CalendarValidationError):
            TimeRange(datetime(2026, 1, 1, 9), time(17))  # type: ignore[arg-type]
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar("bad", "UTC", weekday_hours=["9-17"])  # type: ignore[list-item]

    def test_sorts_split_shift_ranges_and_rejects_overlap_after_sort(self) -> None:
        cal = BusinessCalendar(
            "split",
            "UTC",
            weekday_hours=week(TimeRange(time(13), time(17)), TimeRange(time(8), time(12))),
        )
        self.assertEqual(cal.weekday_hours[0], (TimeRange(time(8), time(12)), TimeRange(time(13), time(17))))
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar(
                "overlap",
                "UTC",
                weekday_hours=week(
                    TimeRange(time(13), time(17)),
                    TimeRange(time(8), time(12)),
                    TimeRange(time(11, 30), time(13, 30)),
                ),
            )

    def test_rejects_bad_holiday_collection_and_values(self) -> None:
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar("bad", "UTC", holidays={datetime(2026, 1, 1)})
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar("bad", "UTC", holidays={date(2026, 1, 1): "not-a-date"})  # type: ignore[dict-item]

    def test_rejects_bad_exception_values(self) -> None:
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar(
                "bad",
                "UTC",
                exceptional_working_days={date(2026, 1, 3): [TimeRange(time(10), time(14)), TimeRange(time(13), time(15))]},
            )
        with self.assertRaises(CalendarValidationError):
            BusinessCalendar(
                "bad",
                "UTC",
                half_days={date(2026, 1, 3): [TimeRange(time(9), time(12)), TimeRange(time(11), time(13))]},
            )

    def test_weekday_hours_property_is_immutable(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(AttributeError):
            cal.weekday_hours = ()  # type: ignore[misc]
        with self.assertRaises(TypeError):
            cal.weekday_hours[0] = ()  # type: ignore[index]

    def test_holidays_and_exception_views_are_immutable(self) -> None:
        cal = monday_calendar(
            holidays={date(2026, 1, 1)},
            exceptional_working_days={date(2026, 1, 3): [TimeRange(time(10), time(14))]},
        )
        self.assertIsInstance(cal.holidays, frozenset)
        with self.assertRaises(TypeError):
            cal.exceptional_working_days[date(2026, 1, 2)] = ()  # type: ignore[index]

    def test_duplicate_name_rejected_by_registry(self) -> None:
        registry = CalendarRegistry()
        registry.register(monday_calendar())
        with self.assertRaises(CalendarConflictError):
            registry.register(monday_calendar())

    def test_registry_rejects_non_calendar(self) -> None:
        registry = CalendarRegistry()
        with self.assertRaises(TypeError):
            registry.register("not-a-calendar")  # type: ignore[arg-type]

    def test_registry_rejects_bad_name(self) -> None:
        registry = CalendarRegistry()
        for name in ("", "  ", None, 1):
            with self.subTest(name=name):
                with self.assertRaises(CalendarValidationError):
                    registry.register(monday_calendar(), name=name)  # type: ignore[arg-type]

    def test_registry_missing_calendar_raises(self) -> None:
        registry = CalendarRegistry()
        with self.assertRaises(CalendarNotFoundError) as ctx:
            registry.get("missing")
        self.assertEqual(ctx.exception.name, "missing")


class BusinessTimeTests(unittest.TestCase):
    def test_is_business_time_inside_outside_and_boundaries(self) -> None:
        cal = monday_calendar()
        self.assertFalse(cal.is_business_time(at(2026, 1, 5, 8, 59)))
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 9, 0)))
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 12, 0)))
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 16, 59)))
        self.assertFalse(cal.is_business_time(at(2026, 1, 5, 17, 0)))
        self.assertFalse(cal.is_business_time(at(2026, 1, 10, 12, 0)))

    def test_is_business_time_supports_other_timezone_instants(self) -> None:
        cal = monday_calendar()
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 10, 0, tz=NEW_YORK)))
        self.assertFalse(cal.is_business_time(at(2026, 1, 5, 22, 0, tz=NEW_YORK)))

    def test_naive_datetime_rejected(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(CalendarValidationError):
            cal.is_business_time(datetime(2026, 1, 5, 10))

    def test_non_datetime_rejected(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(CalendarValidationError):
            cal.is_business_time("2026-01-05")  # type: ignore[arg-type]

    def test_split_shift_business_time_and_lunch_gap(self) -> None:
        cal = monday_calendar(
            hours=week(TimeRange(time(8), time(12)), TimeRange(time(13), time(17)))
        )
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 8)))
        self.assertFalse(cal.is_business_time(at(2026, 1, 5, 12, 30)))
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 13)))
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 8), at(2026, 1, 5, 17)),
            timedelta(hours=8),
        )

    def test_split_shift_add_across_lunch(self) -> None:
        cal = monday_calendar(
            hours=week(TimeRange(time(8), time(12)), TimeRange(time(13), time(17)))
        )
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 5, 11), timedelta(hours=2)),
            at(2026, 1, 5, 14),
        )
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 5, 12, 30), timedelta(hours=1)),
            at(2026, 1, 5, 14),
        )

    def test_holiday_skips_workday(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 6)})
        self.assertFalse(cal.is_business_time(at(2026, 1, 6, 10)))
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 5, 16), timedelta(hours=2)),
            at(2026, 1, 7, 10),
        )

    def test_exceptional_working_day_overrides_weekend(self) -> None:
        cal = monday_calendar(
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(10), time(14))]}
        )
        self.assertTrue(cal.is_business_time(at(2026, 1, 10, 11)))
        self.assertFalse(cal.is_business_time(at(2026, 1, 10, 9)))
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 9, 15), timedelta(hours=3)),
            at(2026, 1, 10, 11),
        )

    def test_exceptional_working_day_overrides_holiday(self) -> None:
        cal = monday_calendar(
            holidays={date(2026, 1, 5)},
            exceptional_working_days={date(2026, 1, 5): [TimeRange(time(10), time(12))]},
        )
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 11)))
        self.assertEqual(cal.business_time_between(at(2026, 1, 5, 0), at(2026, 1, 5, 23)), timedelta(hours=2))

    def test_half_day_shortens_working_day(self) -> None:
        cal = monday_calendar(half_days={date(2026, 1, 5): [TimeRange(time(9), time(13))]})
        self.assertFalse(cal.is_business_time(at(2026, 1, 5, 14)))
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 0), at(2026, 1, 5, 23, 59)),
            timedelta(hours=4),
        )

    def test_half_day_without_override_uses_weekday_hours(self) -> None:
        cal = monday_calendar(half_days={date(2026, 1, 5): []})
        self.assertEqual(cal.business_time_between(at(2026, 1, 5, 0), at(2026, 1, 6, 0)), timedelta(hours=8))

    def test_half_day_for_closed_day_creates_no_work(self) -> None:
        cal = monday_calendar(half_days={date(2026, 1, 10): [TimeRange(time(9), time(12))]})
        self.assertFalse(cal.is_business_time(at(2026, 1, 10, 10)))

    def test_next_business_start_from_before_open(self) -> None:
        cal = monday_calendar()
        self.assertEqual(cal.next_business_start(at(2026, 1, 5, 7)), at(2026, 1, 5, 9))

    def test_next_business_start_from_inside_returns_same_instant(self) -> None:
        cal = monday_calendar()
        instant = at(2026, 1, 5, 10)
        self.assertEqual(cal.next_business_start(instant), instant)

    def test_next_business_start_after_close_moves_to_next_day(self) -> None:
        cal = monday_calendar()
        self.assertEqual(cal.next_business_start(at(2026, 1, 5, 17)), at(2026, 1, 6, 9))

    def test_next_business_start_skips_weekend_and_holiday(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 5)})
        self.assertEqual(cal.next_business_start(at(2026, 1, 2, 18)), at(2026, 1, 6, 9))

    def test_next_business_start_between_split_ranges(self) -> None:
        cal = monday_calendar(
            hours=week(TimeRange(time(8), time(12)), TimeRange(time(13), time(17)))
        )
        self.assertEqual(cal.next_business_start(at(2026, 1, 5, 12, 30)), at(2026, 1, 5, 13))

    def test_add_zero_is_identity_outside_business_time(self) -> None:
        cal = monday_calendar()
        saturday = at(2026, 1, 10, 12)
        self.assertEqual(cal.add_business_time(saturday, timedelta()), saturday)

    def test_add_zero_inside_business_time_is_identity(self) -> None:
        cal = monday_calendar()
        instant = at(2026, 1, 5, 11)
        self.assertEqual(cal.add_business_time(instant, timedelta()), instant)

    def test_add_negative_duration_rejected(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(CalendarValidationError):
            cal.add_business_time(at(2026, 1, 5, 10), timedelta(seconds=-1))

    def test_add_rejects_non_timedelta(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(CalendarValidationError):
            cal.add_business_time(at(2026, 1, 5, 10), 60)  # type: ignore[arg-type]

    def test_add_across_weekend(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 9, 15), timedelta(hours=5)),
            at(2026, 1, 12, 12),
        )

    def test_add_lands_on_exact_close_boundary(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 5, 9), timedelta(hours=8)),
            at(2026, 1, 5, 17),
        )

    def test_add_zero_duration_on_exact_close_stays_at_close(self) -> None:
        cal = monday_calendar()
        close = at(2026, 1, 5, 17)
        self.assertEqual(cal.add_business_time(close, timedelta()), close)

    def test_add_preserves_minutes_and_seconds(self) -> None:
        cal = monday_calendar()
        result = cal.add_business_time(at(2026, 1, 5, 9, 30), timedelta(minutes=45, seconds=15))
        self.assertEqual(result, at(2026, 1, 5, 10, 15, 15))

    def test_add_microseconds(self) -> None:
        cal = monday_calendar()
        result = cal.add_business_time(at(2026, 1, 5, 9), timedelta(microseconds=1))
        self.assertEqual(result, at(2026, 1, 5, 9).replace(microsecond=1))

    def test_between_reversed_bounds_is_negative(self) -> None:
        cal = monday_calendar()
        a = at(2026, 1, 5, 10)
        b = at(2026, 1, 5, 12)
        self.assertEqual(cal.business_time_between(a, b), timedelta(hours=2))
        self.assertEqual(cal.business_time_between(b, a), -timedelta(hours=2))

    def test_between_equal_bounds_is_zero(self) -> None:
        cal = monday_calendar()
        instant = at(2026, 1, 5, 10)
        self.assertEqual(cal.business_time_between(instant, instant), timedelta())

    def test_between_inside_same_range(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 9), at(2026, 1, 5, 17)),
            timedelta(hours=8),
        )

    def test_between_clips_start_and_end_to_working_hours(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 7), at(2026, 1, 5, 18)),
            timedelta(hours=8),
        )

    def test_between_across_weekend_excludes_closed_time(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 9, 16), at(2026, 1, 12, 10)),
            timedelta(hours=2),
        )

    def test_between_across_multiple_days_and_holiday(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 7)})
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 12), at(2026, 1, 8, 12)),
            timedelta(hours=16),
        )

    def test_between_split_shift_across_multiple_days(self) -> None:
        cal = monday_calendar(
            hours=week(TimeRange(time(8), time(12)), TimeRange(time(13), time(17)))
        )
        self.assertEqual(
            cal.business_time_between(at(2026, 1, 5, 11), at(2026, 1, 6, 14)),
            timedelta(hours=10),
        )

    def test_add_then_between_inverse_property_same_day(self) -> None:
        cal = monday_calendar()
        start = at(2026, 1, 5, 9)
        duration = timedelta(hours=6, minutes=20)
        end = cal.add_business_time(start, duration)
        self.assertEqual(cal.business_time_between(start, end), duration)

    def test_add_then_between_inverse_property_weekend(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 6)})
        start = at(2026, 1, 5, 15)
        duration = timedelta(hours=10, minutes=5)
        end = cal.add_business_time(start, duration)
        self.assertEqual(cal.business_time_between(start, end), duration)

    def test_between_then_add_inverse_property(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 6)})
        start = at(2026, 1, 5, 9, 10)
        end = at(2026, 1, 7, 14, 35)
        duration = cal.business_time_between(start, end)
        self.assertEqual(cal.add_business_time(start, duration), end)

    def test_inverse_property_with_exception_and_half_day(self) -> None:
        cal = monday_calendar(
            holidays={date(2026, 1, 6)},
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(10), time(13))]},
            half_days={date(2026, 1, 5): [TimeRange(time(9), time(12))]},
        )
        start = at(2026, 1, 5, 8)
        duration = timedelta(hours=7, minutes=30)
        end = cal.add_business_time(start, duration)
        self.assertEqual(cal.business_time_between(start, end), duration)

    def test_inverse_property_with_microseconds(self) -> None:
        cal = monday_calendar()
        start = at(2026, 1, 5, 16, 59)
        duration = timedelta(seconds=3, microseconds=123456)
        end = cal.add_business_time(start, duration)
        self.assertEqual(cal.business_time_between(start, end), duration)

    def test_add_days_and_days_between(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.add_business_days(at(2026, 1, 9, 10), 2),
            at(2026, 1, 13, 10),
        )
        self.assertEqual(cal.business_days_between(at(2026, 1, 5, 9), at(2026, 1, 9, 17)), 5)

    def test_add_days_from_closed_time_opens_next_business_day(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            cal.add_business_days(at(2026, 1, 10, 12), 1),
            at(2026, 1, 12, 9),
        )

    def test_add_days_zero_is_identity(self) -> None:
        cal = monday_calendar()
        saturday = at(2026, 1, 10, 12)
        self.assertEqual(cal.add_business_days(saturday, 0), saturday)

    def test_add_days_negative_is_rejected(self) -> None:
        cal = monday_calendar()
        with self.assertRaises(CalendarValidationError):
            cal.add_business_days(at(2026, 1, 5, 10), -1)

    def test_add_days_rejects_bool_and_non_int(self) -> None:
        cal = monday_calendar()
        for value in (True, 1.5, "2"):
            with self.subTest(value=value):
                with self.assertRaises(CalendarValidationError):
                    cal.add_business_days(at(2026, 1, 5, 10), value)  # type: ignore[arg-type]

    def test_business_days_between_partial_first_and_last_days(self) -> None:
        cal = monday_calendar()
        self.assertEqual(cal.business_days_between(at(2026, 1, 5, 17), at(2026, 1, 6, 9)), 0)
        self.assertEqual(cal.business_days_between(at(2026, 1, 5, 17), at(2026, 1, 5, 18)), 0)
        self.assertEqual(cal.business_days_between(at(2026, 1, 9, 17), at(2026, 1, 12, 12)), 1)

    def test_business_days_between_reversed_is_negative(self) -> None:
        cal = monday_calendar()
        a = at(2026, 1, 5, 9)
        b = at(2026, 1, 9, 17)
        self.assertEqual(cal.business_days_between(b, a), -5)

    def test_business_days_between_counts_exceptional_day(self) -> None:
        cal = monday_calendar(
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(10), time(12))]}
        )
        self.assertEqual(cal.business_days_between(at(2026, 1, 9, 17), at(2026, 1, 12, 9)), 1)
        self.assertEqual(cal.business_days_between(at(2026, 1, 9, 17), at(2026, 1, 12, 12)), 2)


class MonthHelperTests(unittest.TestCase):
    def test_month_start_and_end(self) -> None:
        self.assertEqual(month_start(date(2026, 2, 14)), date(2026, 2, 1))
        self.assertEqual(month_end(date(2026, 2, 14)), date(2026, 2, 28))

    def test_leap_year_month_end(self) -> None:
        self.assertEqual(month_end(date(2024, 2, 10)), date(2024, 2, 29))

    def test_month_bounds(self) -> None:
        self.assertEqual(month_bounds(date(2026, 12, 31)), (date(2026, 12, 1), date(2026, 12, 31)))

    def test_previous_and_next_month_end_across_year(self) -> None:
        self.assertEqual(previous_month_end(date(2026, 1, 15)), date(2025, 12, 31))
        self.assertEqual(next_month_end(date(2026, 12, 15)), date(2027, 1, 31))

    def test_month_end_with_non_date_rejected(self) -> None:
        for value in (datetime(2026, 1, 1), "2026-01-01", None):
            with self.subTest(value=value):
                with self.assertRaises(CalendarValidationError):
                    month_end(value)  # type: ignore[arg-type]

    def test_nth_business_day_basic(self) -> None:
        cal = monday_calendar()
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 1), date(2026, 1, 1))
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 2), date(2026, 1, 2))
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 3), date(2026, 1, 5))

    def test_nth_business_day_skips_holiday_and_exception(self) -> None:
        cal = monday_calendar(
            holidays={date(2026, 1, 1)},
            exceptional_working_days={date(2026, 1, 3): [TimeRange(time(9), time(12))]},
        )
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 1), date(2026, 1, 2))
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 2), date(2026, 1, 3))
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 3), date(2026, 1, 5))

    def test_nth_business_day_counts_half_day_as_business_day(self) -> None:
        cal = monday_calendar(half_days={date(2026, 1, 2): [TimeRange(time(9), time(12))]})
        self.assertEqual(cal.nth_business_day_of_month(2026, 1, 2), date(2026, 1, 2))

    def test_nth_business_day_returns_none_when_insufficient(self) -> None:
        cal = monday_calendar()
        self.assertIsNone(cal.nth_business_day_of_month(2026, 1, 23))
        self.assertIsNone(cal.nth_business_day_of_month(2026, 1, 100))

    def test_nth_business_day_validates_month_and_n(self) -> None:
        cal = monday_calendar()
        for month in (0, 13, True, "1"):
            with self.subTest(month=month):
                with self.assertRaises(CalendarValidationError):
                    cal.nth_business_day_of_month(2026, month, 1)  # type: ignore[arg-type]
        for n in (0, -1, True, 1.2):
            with self.subTest(n=n):
                with self.assertRaises(CalendarValidationError):
                    cal.nth_business_day_of_month(2026, 1, n)  # type: ignore[arg-type]

    def test_last_business_day_of_month(self) -> None:
        cal = monday_calendar()
        self.assertEqual(cal.last_business_day_of_month(2026, 1), date(2026, 1, 30))
        self.assertEqual(cal.last_business_day_of_month(2026, 5), date(2026, 5, 29))

    def test_last_business_day_respects_holiday(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 30)})
        self.assertEqual(cal.last_business_day_of_month(2026, 1), date(2026, 1, 29))

    def test_working_day_helpers(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 1)})
        self.assertFalse(cal.is_working_day(date(2026, 1, 1)))
        self.assertTrue(cal.is_working_day(date(2026, 1, 2)))
        self.assertFalse(cal.is_working_day(date(2026, 1, 3)))

    def test_working_days_in_month(self) -> None:
        cal = monday_calendar(holidays={date(2026, 1, 1)})
        days = cal.working_days_in_month(2026, 1)
        self.assertEqual(days[0], date(2026, 1, 2))
        self.assertEqual(days[-1], date(2026, 1, 30))
        self.assertEqual(len(days), 21)


class DstTests(unittest.TestCase):
    def test_new_york_spring_forward_business_day_is_eight_hours(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York", hours=every_day())
        start = at(2026, 3, 8, 9, tz=NEW_YORK)
        end = at(2026, 3, 8, 17, tz=NEW_YORK)
        self.assertEqual(cal.business_time_between(start, end), timedelta(hours=8))
        self.assertEqual(cal.add_business_time(start, timedelta(hours=8)), end)

    def test_new_york_spring_forward_elapsed_matches_business_hours(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York", hours=every_day())
        start = at(2026, 3, 8, 9, tz=NEW_YORK)
        end = at(2026, 3, 8, 17, tz=NEW_YORK)
        self.assertEqual(end.astimezone(UTC) - start.astimezone(UTC), timedelta(hours=8))

    def test_new_york_fall_back_business_day_is_eight_hours(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York", hours=every_day())
        start = at(2026, 11, 1, 9, tz=NEW_YORK)
        end = at(2026, 11, 1, 17, tz=NEW_YORK)
        self.assertEqual(cal.business_time_between(start, end), timedelta(hours=8))
        self.assertEqual(cal.add_business_time(start, timedelta(hours=8)), end)
        self.assertEqual(end.astimezone(UTC) - start.astimezone(UTC), timedelta(hours=8))

    def test_new_york_spring_forward_across_overnight_gap(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York")
        saturday = at(2026, 3, 7, 16, tz=NEW_YORK)
        result = cal.add_business_time(saturday, timedelta(hours=2))
        self.assertEqual(result, at(2026, 3, 9, 11, tz=NEW_YORK))

    def test_new_york_fall_back_across_overnight_gap(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York")
        saturday = at(2026, 10, 31, 16, tz=NEW_YORK)
        result = cal.add_business_time(saturday, timedelta(hours=2))
        self.assertEqual(result, at(2026, 11, 2, 11, tz=NEW_YORK))

    def test_new_york_utc_equivalent_instant(self) -> None:
        cal = monday_calendar(timezone_name="America/New_York")
        self.assertTrue(cal.is_business_time(at(2026, 1, 5, 14, tz=UTC)))
        self.assertEqual(
            cal.add_business_time(at(2026, 1, 5, 14, tz=UTC), timedelta(hours=2)),
            at(2026, 1, 5, 16, tz=UTC),
        )

    def test_shanghai_has_no_dst_and_remains_eight_hours(self) -> None:
        cal = monday_calendar(timezone_name="Asia/Shanghai", hours=every_day())
        spring = at(2026, 3, 8, 9, tz=SHANGHAI)
        autumn = at(2026, 11, 1, 9, tz=SHANGHAI)
        self.assertEqual(cal.business_time_between(spring, at(2026, 3, 8, 17, tz=SHANGHAI)), timedelta(hours=8))
        self.assertEqual(cal.business_time_between(autumn, at(2026, 11, 1, 17, tz=SHANGHAI)), timedelta(hours=8))
        self.assertEqual(
            at(2026, 3, 8, 17, tz=SHANGHAI) - spring,
            timedelta(hours=8),
        )

    def test_shanghai_matches_utc_offset(self) -> None:
        cal = monday_calendar(timezone_name="Asia/Shanghai", hours=every_day())
        self.assertTrue(cal.is_business_time(at(2026, 3, 8, 2, tz=UTC)))
        self.assertFalse(cal.is_business_time(at(2026, 3, 8, 10, tz=UTC)))


class CalendarAlgebraTests(unittest.TestCase):
    def test_merge_combines_hours_and_holidays(self) -> None:
        left = monday_calendar(
            hours=week(TimeRange(time(9), time(12)), days=7),
            holidays={date(2026, 1, 1)},
        )
        right = monday_calendar(
            hours=week(TimeRange(time(13), time(17)), days=7),
            holidays={date(2026, 1, 2)},
        )
        merged = left.merge(right, name="combined")
        self.assertEqual(merged.name, "combined")
        self.assertEqual(
            merged.weekday_hours[0],
            (TimeRange(time(9), time(12)), TimeRange(time(13), time(17))),
        )
        self.assertEqual(merged.holidays, {date(2026, 1, 1), date(2026, 1, 2)})

    def test_merge_overlapping_hours_is_allowed(self) -> None:
        left = monday_calendar(hours=week(TimeRange(time(9), time(13))))
        right = monday_calendar(hours=week(TimeRange(time(12), time(17))))
        merged = left.merge(right, name="merged")
        self.assertEqual(merged.weekday_hours[0], (TimeRange(time(9), time(17)),))

    def test_merge_requires_matching_timezone(self) -> None:
        left = monday_calendar(timezone_name="UTC")
        right = monday_calendar(timezone_name="Asia/Shanghai")
        with self.assertRaises(CalendarConflictError):
            left.merge(right, name="bad")

    def test_merge_exception_overrides_weekday_union(self) -> None:
        left = monday_calendar(
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(8), time(12))]}
        )
        right = monday_calendar(
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(13), time(17))]}
        )
        merged = left.merge(right, name="merged")
        self.assertEqual(
            merged.exceptional_working_days[date(2026, 1, 10)],
            (TimeRange(time(8), time(12)), TimeRange(time(13), time(17))),
        )

    def test_merge_requires_calendar(self) -> None:
        with self.assertRaises(TypeError):
            monday_calendar().merge("other")  # type: ignore[arg-type]

    def test_union_takes_combined_working_hours(self) -> None:
        left = monday_calendar(
            hours=week(TimeRange(time(9), time(12)), days=7),
        )
        right = monday_calendar(
            hours=week(TimeRange(time(13), time(17)), days=7),
        )
        union = left.union(right, name="union")
        self.assertEqual(
            union.weekday_hours[0],
            (TimeRange(time(9), time(12)), TimeRange(time(13), time(17))),
        )

    def test_union_exception_supports_one_or_both_calendars(self) -> None:
        left = monday_calendar(
            exceptional_working_days={date(2026, 1, 10): [TimeRange(time(9), time(12))]},
        )
        right = monday_calendar()
        union = left.union(right, name="union")
        self.assertEqual(
            union.exceptional_working_days[date(2026, 1, 10)],
            (TimeRange(time(9), time(12)),),
        )

    def test_intersection_takes_overlap(self) -> None:
        left = monday_calendar(hours=week(TimeRange(time(9), time(15))))
        right = monday_calendar(hours=week(TimeRange(time(11), time(17))))
        intersection = left.intersection(right, name="intersection")
        self.assertEqual(intersection.weekday_hours[0], (TimeRange(time(11), time(15)),))

    def test_intersection_can_be_empty(self) -> None:
        left = monday_calendar(hours=week(TimeRange(time(8), time(10))))
        right = monday_calendar(hours=week(TimeRange(time(11), time(13))))
        intersection = left.intersection(right, name="none")
        self.assertEqual(intersection.weekday_hours[0], ())
        self.assertEqual(intersection.business_time_between(at(2026, 1, 5, 0), at(2026, 1, 6, 0)), timedelta())

    def test_intersection_respects_holidays(self) -> None:
        left = monday_calendar(holidays={date(2026, 1, 5)})
        right = monday_calendar()
        intersection = left.intersection(right, name="intersection")
        self.assertFalse(intersection.is_business_time(at(2026, 1, 5, 10)))

    def test_intersection_requires_matching_timezone(self) -> None:
        with self.assertRaises(CalendarConflictError):
            monday_calendar().intersection(monday_calendar(timezone_name="Asia/Shanghai"))

    def test_union_and_intersection_aliases(self) -> None:
        left = monday_calendar()
        right = monday_calendar()
        self.assertEqual(left.union(right).weekday_hours, left.weekday_hours)
        self.assertEqual(left.intersection(right).weekday_hours, left.weekday_hours)


class RegistryTests(unittest.TestCase):
    def test_register_get_list_and_contains(self) -> None:
        registry = CalendarRegistry()
        cal = monday_calendar()
        self.assertIs(registry.register(cal), cal)
        self.assertIs(registry.get("standard"), cal)
        self.assertIn("standard", registry)
        self.assertEqual(registry.names(), ("standard",))
        self.assertEqual(registry.calendars(), {"standard": cal})

    def test_registry_replacement_is_explicit(self) -> None:
        registry = CalendarRegistry()
        first = monday_calendar()
        second = monday_calendar(holidays={date(2026, 1, 1)})
        registry.register(first)
        registry.register(second, replace=True)
        self.assertIs(registry.get("standard"), second)

    def test_registry_merge_named(self) -> None:
        registry = CalendarRegistry()
        registry.register(monday_calendar(), name="east")
        registry.register(monday_calendar(timezone_name="UTC"), name="west")
        merged = registry.merge("east", "west", name="both")
        self.assertEqual(registry.get("both"), merged)

    def test_registry_union_named(self) -> None:
        registry = CalendarRegistry()
        registry.register(monday_calendar(hours=week(TimeRange(time(8), time(12)))), name="morning")
        registry.register(monday_calendar(hours=week(TimeRange(time(13), time(17)))), name="afternoon")
        union = registry.union("morning", "afternoon", name="all-day")
        self.assertEqual(union.weekday_hours[0], (TimeRange(time(8), time(12)), TimeRange(time(13), time(17))))

    def test_registry_intersection_named(self) -> None:
        registry = CalendarRegistry()
        registry.register(monday_calendar(hours=week(TimeRange(time(9), time(15)))), name="a")
        registry.register(monday_calendar(hours=week(TimeRange(time(11), time(17)))), name="b")
        intersection = registry.intersection("a", "b", name="overlap")
        self.assertEqual(intersection.weekday_hours[0], (TimeRange(time(11), time(15)),))

    def test_registry_union_unknown_name(self) -> None:
        registry = CalendarRegistry()
        registry.register(monday_calendar(), name="a")
        with self.assertRaises(CalendarNotFoundError):
            registry.union("a", "missing", name="out")

    def test_global_default_registry_operations(self) -> None:
        from flowforge.calendar import (
            get_default_calendar,
            get_default_registry,
            register_default_calendar,
        )

        registry = get_default_registry()
        calendar = monday_calendar()
        register_default_calendar(calendar, name="calendar-default-test")
        try:
            self.assertIs(get_default_calendar("calendar-default-test"), calendar)
        finally:
            registry.remove("calendar-default-test")
        with self.assertRaises(CalendarNotFoundError):
            get_default_calendar("calendar-default-test")


class ModuleFunctionTests(unittest.TestCase):
    def test_module_month_helpers_accept_dates(self) -> None:
        self.assertEqual(month_start(date(2026, 4, 17)), date(2026, 4, 1))
        self.assertEqual(month_end(date(2026, 4, 17)), date(2026, 4, 30))

    def test_module_add_business_days_uses_calendar(self) -> None:
        cal = monday_calendar()
        self.assertEqual(
            add_business_days(at(2026, 1, 9, 12), 1, calendar=cal),
            at(2026, 1, 12, 12),
        )

    def test_module_add_business_days_requires_calendar(self) -> None:
        with self.assertRaises(TypeError):
            add_business_days(at(2026, 1, 9, 12), 1, calendar="bad")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

"""Standard-library tests for cron expressions and schedules."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge import ValidationError
from flowforge.scheduling import (
    MAX_SEARCH_YEARS,
    CronExpression,
    CronParseError,
    MisfirePolicy,
    Schedule,
    SchedulingError,
)


class CronParsingTests(unittest.TestCase):
    def test_parse_wildcard_expands_each_field(self) -> None:
        expression = CronExpression.parse("* * * * *")

        self.assertEqual(expression.expression, "* * * * *")
        self.assertEqual(str(expression), "* * * * *")
        self.assertEqual(expression.minute, frozenset(range(60)))
        self.assertEqual(expression.hour, frozenset(range(24)))
        self.assertEqual(expression.day_of_month, frozenset(range(1, 32)))
        self.assertEqual(expression.month, frozenset(range(1, 13)))
        self.assertEqual(expression.day_of_week, frozenset(range(7)))
        self.assertFalse(expression.day_of_month_restricted)
        self.assertFalse(expression.day_of_week_restricted)

    def test_parse_lists_ranges_and_steps(self) -> None:
        expression = CronExpression.parse("*/15 1-10/2 1,15 * *")

        self.assertEqual(expression.minute, frozenset({0, 15, 30, 45}))
        self.assertEqual(expression.hour, frozenset({1, 3, 5, 7, 9}))
        self.assertEqual(expression.day_of_month, frozenset({1, 15}))
        self.assertTrue(expression.day_of_month_restricted)
        self.assertFalse(expression.day_of_week_restricted)

        stepped_single = CronExpression.parse("5/15 * * * *")
        self.assertEqual(stepped_single.minute, frozenset({5, 20, 35, 50}))

    def test_parse_names_case_insensitively_and_sunday_seven(self) -> None:
        expression = CronExpression.parse("0 9 * jan-mar MON-FRI")

        self.assertEqual(expression.month, frozenset({1, 2, 3}))
        self.assertEqual(expression.day_of_week, frozenset({1, 2, 3, 4, 5}))

        sunday_zero = CronExpression.parse("0 0 * * 0")
        sunday_seven = CronExpression.parse("0 0 * * 7")
        sunday_list = CronExpression.parse("0 0 * * 0,7")
        friday_through_sunday = CronExpression.parse("0 0 * * 5-7")

        self.assertEqual(sunday_zero.day_of_week, frozenset({0}))
        self.assertEqual(sunday_seven.day_of_week, frozenset({0}))
        self.assertEqual(sunday_list.day_of_week, frozenset({0}))
        self.assertEqual(
            friday_through_sunday.day_of_week,
            frozenset({0, 5, 6}),
        )

    def test_parsed_expression_is_frozen(self) -> None:
        expression = CronExpression.parse("0 12 * * *")
        with self.assertRaises(FrozenInstanceError):
            expression.expression = "1 12 * * *"  # type: ignore[misc]


class CronValidationTests(unittest.TestCase):
    def test_rejects_non_string_and_wrong_field_count(self) -> None:
        cases: tuple[tuple[object, str], ...] = (
            (None, "must be a string"),
            ("", "expected 5 fields, got 0"),
            ("* * * *", "expected 5 fields, got 4"),
            ("* * * * * *", "expected 5 fields, got 6"),
        )
        for raw, expected_reason in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(CronParseError) as caught:
                    CronExpression.parse(raw)  # type: ignore[arg-type]
                error = caught.exception
                self.assertEqual(error.field_name, "expression")
                self.assertEqual(error.field, "expression")
                self.assertIn(expected_reason, error.reason)
                self.assertIn("expression", str(error))

    def test_rejects_out_of_range_values_with_field_and_reason(self) -> None:
        cases: tuple[tuple[str, str, str], ...] = (
            ("60 * * * *", "minute", "outside 0-59"),
            ("0 24 * * *", "hour", "outside 0-23"),
            ("0 0 0 * *", "day_of_month", "outside 1-31"),
            ("0 0 32 * *", "day_of_month", "outside 1-31"),
            ("0 0 * 0 *", "month", "outside 1-12"),
            ("0 0 * 13 *", "month", "outside 1-12"),
            ("0 0 * * 8", "day_of_week", "outside 0-7"),
        )
        for raw, field_name, expected_reason in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(CronParseError) as caught:
                    CronExpression.parse(raw)
                error = caught.exception
                self.assertEqual(error.field_name, field_name)
                self.assertEqual(error.field, field_name)
                self.assertIn(field_name, str(error))
                self.assertIn(expected_reason, error.reason)

    def test_rejects_invalid_steps_ranges_and_list_items(self) -> None:
        cases: tuple[tuple[str, str, str], ...] = (
            ("*/0 * * * *", "minute", "step must be a positive integer"),
            ("1-10/0 * * * *", "minute", "step must be a positive integer"),
            ("*/x * * * *", "minute", "step must be a positive integer"),
            ("1/2/3 * * * *", "minute", "invalid step syntax"),
            ("/2 * * * *", "minute", "invalid step syntax"),
            ("10-1 * * * *", "minute", "range start 10 is greater than end 1"),
            ("1- * * * *", "minute", "invalid range"),
            (",1 * * * *", "minute", "empty list item"),
        )
        for raw, field_name, expected_reason in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(CronParseError) as caught:
                    CronExpression.parse(raw)
                error = caught.exception
                self.assertEqual(error.field_name, field_name)
                self.assertIn(expected_reason, error.reason)

    def test_rejects_unknown_names_and_unsupported_syntax(self) -> None:
        month_error = None
        try:
            CronExpression.parse("0 0 * FOO *")
        except CronParseError as exc:
            month_error = exc
        self.assertIsNotNone(month_error)
        assert month_error is not None
        self.assertEqual(month_error.field_name, "month")
        self.assertIn("unknown name", month_error.reason)

        dow_error = None
        try:
            CronExpression.parse("0 0 * * FUNDAY")
        except CronParseError as exc:
            dow_error = exc
        self.assertIsNotNone(dow_error)
        assert dow_error is not None
        self.assertEqual(dow_error.field_name, "day_of_week")
        self.assertIn("unknown name", dow_error.reason)

        with self.assertRaises(CronParseError) as caught:
            CronExpression.parse("0 0 ? * *")
        self.assertEqual(caught.exception.field_name, "day_of_month")
        self.assertIn("invalid value", caught.exception.reason)

    def test_error_has_structured_code_and_details(self) -> None:
        with self.assertRaises(CronParseError) as caught:
            CronExpression.parse("60 * * * *")
        error = caught.exception

        self.assertIsInstance(error, ValueError)
        self.assertIsInstance(error, SchedulingError)
        self.assertEqual(error.code, "CRON_PARSE_ERROR")
        self.assertEqual(error.details["field"], "minute")
        self.assertIn("outside 0-59", error.details["reason"])
        self.assertEqual(error.to_dict()["code"], "CRON_PARSE_ERROR")


class CronMatchesTests(unittest.TestCase):
    def test_matches_exact_minute_and_ignores_seconds(self) -> None:
        expression = CronExpression.parse("30 14 * * *")

        self.assertTrue(expression.matches(datetime(2026, 1, 1, 14, 30)))
        self.assertTrue(expression.matches(datetime(2026, 1, 1, 14, 30, 59, 999999)))
        self.assertFalse(expression.matches(datetime(2026, 1, 1, 14, 31)))

    def test_matches_steps_lists_ranges_and_names(self) -> None:
        expression = CronExpression.parse("*/15 9-10 1,15 jan-mar MON-FRI")

        self.assertTrue(expression.matches(datetime(2026, 1, 1, 9, 45)))
        self.assertTrue(expression.matches(datetime(2026, 3, 2, 10, 0)))
        self.assertFalse(expression.matches(datetime(2026, 1, 1, 9, 10)))
        self.assertFalse(expression.matches(datetime(2026, 1, 1, 8, 45)))
        self.assertFalse(expression.matches(datetime(2026, 1, 3, 9, 45)))
        self.assertFalse(expression.matches(datetime(2026, 4, 1, 9, 45)))

    def test_matches_sunday_as_zero_and_seven(self) -> None:
        sunday_zero = CronExpression.parse("0 12 * * 0")
        sunday_seven = CronExpression.parse("0 12 * * 7")
        sunday = datetime(2026, 1, 4, 12, 0)
        monday = datetime(2026, 1, 5, 12, 0)

        self.assertTrue(sunday_zero.matches(sunday))
        self.assertTrue(sunday_seven.matches(sunday))
        self.assertFalse(sunday_zero.matches(monday))
        self.assertFalse(sunday_seven.matches(monday))

    def test_matches_dom_dow_or_when_both_restricted(self) -> None:
        expression = CronExpression.parse("0 0 1 * MON")

        self.assertTrue(expression.matches(datetime(2026, 2, 1, 0, 0)))
        self.assertTrue(expression.matches(datetime(2026, 2, 2, 0, 0)))
        self.assertFalse(expression.matches(datetime(2026, 2, 3, 0, 0)))

    def test_matches_dom_dow_and_when_one_is_wildcard(self) -> None:
        first_of_month = CronExpression.parse("0 0 1 * *")
        mondays = CronExpression.parse("0 0 * * MON")

        self.assertTrue(first_of_month.matches(datetime(2026, 2, 1, 0, 0)))
        self.assertFalse(first_of_month.matches(datetime(2026, 2, 2, 0, 0)))
        self.assertFalse(mondays.matches(datetime(2026, 2, 1, 0, 0)))
        self.assertTrue(mondays.matches(datetime(2026, 2, 2, 0, 0)))

    def test_matches_aware_and_naive_datetimes_by_local_wall_clock(self) -> None:
        expression = CronExpression.parse("0 9 * * *")
        plus_eight = timezone(timedelta(hours=8))

        self.assertTrue(expression.matches(datetime(2026, 1, 1, 9, 0)))
        self.assertTrue(
            expression.matches(datetime(2026, 1, 1, 9, 0, tzinfo=plus_eight))
        )
        self.assertFalse(
            expression.matches(datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))
        )


class CronNextAfterTests(unittest.TestCase):
    def test_next_after_is_strictly_greater_with_minute_precision(self) -> None:
        expression = CronExpression.parse("* * * * *")

        self.assertEqual(
            expression.next_after(datetime(2026, 1, 1, 9, 0, 0)),
            datetime(2026, 1, 1, 9, 1),
        )
        self.assertEqual(
            expression.next_after(datetime(2026, 1, 1, 9, 0, 30, 123)),
            datetime(2026, 1, 1, 9, 1),
        )

    def test_next_after_handles_steps_hours_and_day_rollover(self) -> None:
        expression = CronExpression.parse("*/15 9-10 * * *")

        self.assertEqual(
            expression.next_after(datetime(2026, 1, 1, 9, 50, 30)),
            datetime(2026, 1, 1, 10, 0),
        )
        self.assertEqual(
            expression.next_after(datetime(2026, 1, 1, 10, 45)),
            datetime(2026, 1, 2, 9, 0),
        )

    def test_next_after_handles_month_end_and_missing_dates(self) -> None:
        thirty_first = CronExpression.parse("0 0 31 * *")
        daily = CronExpression.parse("0 0 * * *")

        self.assertEqual(
            thirty_first.next_after(datetime(2026, 1, 31, 0, 0)),
            datetime(2026, 3, 31, 0, 0),
        )
        self.assertEqual(
            daily.next_after(datetime(2026, 1, 31, 23, 59, 59)),
            datetime(2026, 2, 1, 0, 0),
        )

    def test_next_after_handles_leap_day_and_search_limit(self) -> None:
        leap_day = CronExpression.parse("0 0 29 2 *")

        self.assertEqual(
            leap_day.next_after(datetime(2024, 2, 28, 23, 59)),
            datetime(2024, 2, 29, 0, 0),
        )
        self.assertEqual(
            leap_day.next_after(datetime(2024, 2, 29, 0, 0)),
            datetime(2028, 2, 29, 0, 0),
        )
        self.assertIsNone(
            leap_day.next_after(datetime(2024, 2, 29, 0, 0), max_years=1)
        )
        self.assertEqual(MAX_SEARCH_YEARS, 5)

    def test_next_after_handles_dom_dow_or_semantics(self) -> None:
        expression = CronExpression.parse("0 0 1 * MON")

        self.assertEqual(
            expression.next_after(datetime(2026, 2, 1, 0, 0)),
            datetime(2026, 2, 2, 0, 0),
        )
        self.assertEqual(
            expression.next_after(datetime(2026, 2, 2, 0, 0)),
            datetime(2026, 2, 9, 0, 0),
        )

    def test_next_after_crosses_year_and_supports_abbreviations(self) -> None:
        new_year = CronExpression.parse("0 0 1 JAN *")
        weekday_morning = CronExpression.parse("0 8 * JAN-MAR MON-FRI")

        self.assertEqual(
            new_year.next_after(datetime(2025, 12, 31, 23, 59, 59)),
            datetime(2026, 1, 1, 0, 0),
        )
        self.assertEqual(
            weekday_morning.next_after(datetime(2026, 1, 2, 8, 0)),
            datetime(2026, 1, 5, 8, 0),
        )

    def test_next_after_supports_sunday_seven(self) -> None:
        expression = CronExpression.parse("0 9 * * 7")

        self.assertEqual(
            expression.next_after(datetime(2026, 1, 3, 9, 0)),
            datetime(2026, 1, 4, 9, 0),
        )

    def test_next_after_returns_none_for_impossible_date(self) -> None:
        expression = CronExpression.parse("0 0 31 2 *")

        self.assertIsNone(expression.next_after(datetime(2026, 1, 1, 0, 0)))

    def test_next_after_preserves_timezone_without_conversion(self) -> None:
        expression = CronExpression.parse("0 9 * * *")
        plus_eight = timezone(timedelta(hours=8))
        start = datetime(2026, 1, 1, 8, 59, 30, tzinfo=plus_eight)

        result = expression.next_after(start)

        self.assertEqual(result, datetime(2026, 1, 1, 9, 0, tzinfo=plus_eight))
        assert result is not None
        self.assertIs(result.tzinfo, plus_eight)


class ScheduleTests(unittest.TestCase):
    def test_schedule_defaults_and_string_cron_coercion(self) -> None:
        schedule = Schedule(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            cron="*/5 * * * *",
        )

        self.assertIsInstance(schedule.cron, CronExpression)
        self.assertEqual(schedule.cron.expression, "*/5 * * * *")
        self.assertIs(schedule.cron_expression, schedule.cron)
        self.assertEqual(schedule.timezone, "UTC")
        self.assertIsInstance(schedule.timezone, str)
        self.assertTrue(schedule.enabled)
        self.assertIs(schedule.misfire_policy, MisfirePolicy.SKIP)
        self.assertEqual(schedule.max_concurrent, 1)

    def test_schedule_accepts_parsed_expression_and_policy_string(self) -> None:
        expression = CronExpression.parse("0 9 * * MON-FRI")
        schedule = Schedule(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            cron=expression,
            timezone="Asia/Shanghai",
            enabled=False,
            misfire_policy="fire_once",  # type: ignore[arg-type]
            max_concurrent=3,
        )

        self.assertIs(schedule.cron, expression)
        self.assertEqual(schedule.timezone, "Asia/Shanghai")
        self.assertFalse(schedule.enabled)
        self.assertIs(schedule.misfire_policy, MisfirePolicy.FIRE_ONCE)
        self.assertEqual(schedule.max_concurrent, 3)

    def test_schedule_rejects_invalid_max_concurrent(self) -> None:
        expression = CronExpression.parse("* * * * *")
        for value in (0, -1, True, 1.5, "2"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError) as caught:
                    Schedule(
                        schedule_id="schedule-1",
                        workflow_id="workflow-1",
                        cron=expression,
                        max_concurrent=value,  # type: ignore[arg-type]
                    )
                self.assertEqual(caught.exception.details["field"], "max_concurrent")

    def test_schedule_rejects_invalid_fields_and_misfire_policy(self) -> None:
        expression = CronExpression.parse("* * * * *")
        invalid_kwargs: tuple[dict[str, object], ...] = (
            {"schedule_id": ""},
            {"schedule_id": "   "},
            {"workflow_id": ""},
            {"timezone": ""},
            {"enabled": 1},
            {"misfire_policy": "retry"},
            {"misfire_policy": 2},
        )
        for overrides in invalid_kwargs:
            with self.subTest(overrides=overrides):
                kwargs: dict[str, object] = {
                    "schedule_id": "schedule-1",
                    "workflow_id": "workflow-1",
                    "cron": expression,
                }
                kwargs.update(overrides)
                with self.assertRaises(ValidationError):
                    Schedule(**kwargs)  # type: ignore[arg-type]

    def test_schedule_propagates_cron_parse_error(self) -> None:
        with self.assertRaises(CronParseError):
            Schedule(
                schedule_id="schedule-1",
                workflow_id="workflow-1",
                cron="not a cron expression",  # type: ignore[arg-type]
            )

        with self.assertRaises(ValidationError):
            Schedule(
                schedule_id="schedule-1",
                workflow_id="workflow-1",
                cron=123,  # type: ignore[arg-type]
            )

    def test_schedule_is_frozen(self) -> None:
        schedule = Schedule(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            cron="* * * * *",  # type: ignore[arg-type]
        )
        with self.assertRaises(FrozenInstanceError):
            schedule.enabled = False  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()

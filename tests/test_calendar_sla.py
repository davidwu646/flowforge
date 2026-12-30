"""Tests for SLA policies, tracker accounting, events, and service statistics."""

from __future__ import annotations

import math
import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flowforge.calendar import (
    BusinessCalendar,
    SlaConflictError,
    SlaEvent,
    SlaEventType,
    SlaNotFoundError,
    SlaPolicy,
    SlaService,
    SlaStateError,
    SlaStateEntry,
    SlaStatus,
    SlaTarget,
    SlaTracker,
    SlaValidationError,
    TimeRange,
)


UTC = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def weekday_hours(
    start: time = time(9, 0),
    end: time = time(17, 0),
) -> list[tuple[TimeRange, ...]]:
    """Build Monday-Friday hours and closed weekends."""

    return [(TimeRange(start, end),) for _ in range(5)] + [(), ()]


def standard_calendar(
    *,
    timezone_name: str = "UTC",
    holidays: set[date] | None = None,
    hours: list[tuple[TimeRange, ...]] | None = None,
) -> BusinessCalendar:
    """Create a Monday-Friday 09:00-17:00 business calendar."""

    return BusinessCalendar(
        "standard",
        timezone_name,
        weekday_hours=hours if hours is not None else weekday_hours(),
        holidays=holidays or set(),
    )


def policy(
    *,
    response: timedelta = timedelta(hours=2),
    resolution: timedelta = timedelta(hours=8),
    thresholds: tuple[float, ...] = (0.5, 0.8, 1.0),
    pause_on: frozenset[str] | set[str] | tuple[str, ...] = (
        "WAITING_APPROVAL",
        "PAUSED",
    ),
) -> SlaPolicy:
    """Create an SLA policy with common test defaults."""

    return SlaPolicy(
        "standard-sla",
        response,
        resolution,
        pause_on=pause_on,
        escalation_thresholds=thresholds,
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


class FakeClock:
    """Mutable clock for deterministic tracker and service tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        """Return the current fake time."""

        return self.current

    def advance(self, delta: timedelta) -> datetime:
        """Advance and return the fake time."""

        self.current += delta
        return self.current


class PolicyValidationTests(unittest.TestCase):
    def test_policy_defaults_and_normalization(self) -> None:
        item = SlaPolicy(
            "support",
            timedelta(hours=1),
            timedelta(hours=4),
            escalation_thresholds=(1.0, 0.5, 0.8, 0.5),
        )
        self.assertEqual(item.name, "support")
        self.assertEqual(item.escalation_thresholds, (0.5, 0.8, 1.0))
        self.assertEqual(item.pause_on, frozenset({"WAITING_APPROVAL", "PAUSED"}))
        self.assertEqual(item.response_target, timedelta(hours=1))
        self.assertEqual(item.resolution_target, timedelta(hours=4))

    def test_policy_is_immutable(self) -> None:
        item = policy()
        with self.assertRaises(AttributeError):
            item.name = "changed"  # type: ignore[misc]

    def test_rejects_invalid_name(self) -> None:
        for name in ("", "  ", None, 1, "bad\nname"):
            with self.subTest(name=name):
                with self.assertRaises(SlaValidationError):
                    SlaPolicy(name, timedelta(hours=1), timedelta(hours=2))  # type: ignore[arg-type]

    def test_rejects_invalid_targets(self) -> None:
        for response, resolution in (
            (timedelta(0), timedelta(hours=1)),
            (timedelta(hours=-1), timedelta(hours=1)),
            (timedelta(hours=1), timedelta(0)),
            (timedelta(hours=1), timedelta(hours=-1)),
            (60, timedelta(hours=1)),
            (timedelta(hours=1), 60),
        ):
            with self.subTest(response=response, resolution=resolution):
                with self.assertRaises(SlaValidationError):
                    SlaPolicy("bad", response, resolution)  # type: ignore[arg-type]

    def test_rejects_response_target_after_resolution_target(self) -> None:
        with self.assertRaises(SlaValidationError):
            SlaPolicy("bad", timedelta(hours=8), timedelta(hours=2))

    def test_allows_equal_targets(self) -> None:
        item = SlaPolicy("equal", timedelta(hours=2), timedelta(hours=2))
        self.assertEqual(item.response_target, item.resolution_target)

    def test_rejects_invalid_thresholds(self) -> None:
        for threshold in (0.0, -0.1, 1.1, math.nan, math.inf, True, "0.5"):
            with self.subTest(threshold=threshold):
                with self.assertRaises(SlaValidationError):
                    SlaPolicy(
                        "bad",
                        timedelta(hours=1),
                        timedelta(hours=2),
                        escalation_thresholds=(threshold,),  # type: ignore[arg-type]
                    )

    def test_rejects_non_iterable_thresholds(self) -> None:
        with self.assertRaises(SlaValidationError):
            SlaPolicy("bad", timedelta(hours=1), timedelta(hours=2), escalation_thresholds=0.5)  # type: ignore[arg-type]

    def test_rejects_string_as_threshold_collection(self) -> None:
        with self.assertRaises(SlaValidationError):
            SlaPolicy("bad", timedelta(hours=1), timedelta(hours=2), escalation_thresholds="0.5")  # type: ignore[arg-type]

    def test_allows_empty_thresholds(self) -> None:
        item = policy(thresholds=())
        self.assertEqual(item.escalation_thresholds, ())
        self.assertEqual(item.risk_threshold, 0.8)

    def test_rejects_invalid_pause_on(self) -> None:
        for pause_on in ("PAUSED", [""], [1], ["bad\nstate"], 1):
            with self.subTest(pause_on=pause_on):
                with self.assertRaises(SlaValidationError):
                    SlaPolicy(
                        "bad",
                        timedelta(hours=1),
                        timedelta(hours=2),
                        pause_on=pause_on,  # type: ignore[arg-type]
                    )

    def test_pause_on_is_immutable_frozenset(self) -> None:
        item = policy(pause_on=["PAUSED"])
        self.assertIsInstance(item.pause_on, frozenset)
        self.assertEqual(item.pause_on, frozenset({"PAUSED"}))

    def test_threshold_duration_helper(self) -> None:
        item = policy(resolution=timedelta(hours=10))
        self.assertEqual(item.threshold_duration(0.5), timedelta(hours=5))
        self.assertEqual(item.threshold_duration(0.8), timedelta(hours=8))
        with self.assertRaises(SlaValidationError):
            item.threshold_duration(1.5)

    def test_risk_threshold_uses_highest_below_one(self) -> None:
        self.assertEqual(policy(thresholds=(0.4, 0.7, 1.0)).risk_threshold, 0.7)
        self.assertEqual(policy(thresholds=(1.0,)).risk_threshold, 0.8)


class TrackerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calendar = standard_calendar()
        self.policy = policy()
        self.start = at(2026, 1, 5, 9)

    def test_start_initializes_tracker_and_history(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar)
        returned = tracker.start(self.start)
        self.assertIs(returned, tracker)
        self.assertEqual(tracker.ticket_id, "T-1")
        self.assertEqual(tracker.started_at, self.start)
        self.assertEqual(tracker.current_state, "OPEN")
        self.assertFalse(tracker.is_paused)
        self.assertEqual(
            tracker.state_history,
            (SlaStateEntry("OPEN", self.start, False),),
        )

    def test_started_at_constructor_starts_immediately(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar, started_at=self.start)
        self.assertTrue(tracker.is_started)
        self.assertEqual(tracker.started_at, self.start)

    def test_start_twice_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar)
        tracker.start(self.start)
        with self.assertRaises(SlaStateError):
            tracker.start(self.start + timedelta(minutes=1))

    def test_operations_before_start_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar)
        with self.assertRaises(SlaStateError):
            tracker.elapsed_business_time(self.start)
        with self.assertRaises(SlaStateError):
            tracker.pause(self.start)

    def test_pause_and_resume_freeze_business_clock(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.pause(at(2026, 1, 5, 11))
        self.assertTrue(tracker.is_paused)
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 12)), timedelta(hours=2))
        tracker.resume(at(2026, 1, 5, 13))
        self.assertFalse(tracker.is_paused)
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 15)), timedelta(hours=4))

    def test_pause_twice_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.pause(at(2026, 1, 5, 10))
        with self.assertRaises(SlaStateError):
            tracker.pause(at(2026, 1, 5, 11))

    def test_resume_when_not_paused_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        with self.assertRaises(SlaStateError):
            tracker.resume(at(2026, 1, 5, 10))

    def test_pause_resume_history(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.pause(at(2026, 1, 5, 10), reason="waiting")
        tracker.resume(at(2026, 1, 5, 11), state="IN_PROGRESS")
        self.assertEqual(len(tracker.state_history), 3)
        self.assertEqual(tracker.state_history[1].state, "PAUSED")
        self.assertTrue(tracker.state_history[1].paused)
        self.assertEqual(tracker.state_history[1].reason, "waiting")
        self.assertEqual(tracker.state_history[2].state, "IN_PROGRESS")
        self.assertFalse(tracker.state_history[2].paused)
        self.assertEqual(tracker.current_state, "IN_PROGRESS")

    def test_transition_into_pause_state_pauses(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.transition("WAITING_APPROVAL", at(2026, 1, 5, 10))
        self.assertTrue(tracker.is_paused)
        self.assertEqual(tracker.current_state, "WAITING_APPROVAL")
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 15)), timedelta(hours=1))

    def test_transition_out_of_pause_state_resumes(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.transition("WAITING_APPROVAL", at(2026, 1, 5, 10))
        tracker.transition("IN_PROGRESS", at(2026, 1, 5, 12))
        self.assertFalse(tracker.is_paused)
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 13)), timedelta(hours=2))

    def test_transition_between_two_pause_states_keeps_paused(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.transition("WAITING_APPROVAL", at(2026, 1, 5, 10))
        tracker.transition("PAUSED", at(2026, 1, 5, 11))
        self.assertTrue(tracker.is_paused)
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 14)), timedelta(hours=1))
        self.assertEqual(len(tracker.state_history), 3)

    def test_transition_validates_state(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        for state in ("", "  ", "bad\nstate", 1):
            with self.subTest(state=state):
                with self.assertRaises(SlaValidationError):
                    tracker.transition(state, at(2026, 1, 5, 10))  # type: ignore[arg-type]

    def test_non_monotonic_operation_times_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.pause(at(2026, 1, 5, 10))
        with self.assertRaises(SlaStateError):
            tracker.resume(at(2026, 1, 5, 9, 59))
        with self.assertRaises(SlaStateError):
            tracker.elapsed_business_time(at(2026, 1, 5, 9, 59))

    def test_pause_across_non_business_time_does_not_add_business_elapsed(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(at(2026, 1, 5, 16))
        tracker.pause(at(2026, 1, 5, 16, 30))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 6, 12)), timedelta(minutes=30))
        tracker.resume(at(2026, 1, 6, 12))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 6, 13)), timedelta(hours=1, minutes=30))

    def test_elapsed_wall_time_includes_pauses_and_closed_hours(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(at(2026, 1, 5, 16))
        tracker.pause(at(2026, 1, 5, 17))
        tracker.resume(at(2026, 1, 6, 10))
        self.assertEqual(tracker.elapsed_wall_time(at(2026, 1, 6, 12)), timedelta(hours=20))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 6, 12)), timedelta(hours=3))

    def test_elapsed_wall_time_for_unpaused_weekend(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(at(2026, 1, 9, 17))
        self.assertEqual(tracker.elapsed_wall_time(at(2026, 1, 12, 9)), timedelta(hours=64))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 12, 9)), timedelta())

    def test_record_response_freezes_response_elapsed(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.record_response(at(2026, 1, 5, 10))
        self.assertEqual(tracker.response_at, at(2026, 1, 5, 10))
        self.assertEqual(tracker.response_elapsed(at(2026, 1, 5, 15)), timedelta(hours=1))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 5, 15)), timedelta(hours=6))

    def test_record_response_twice_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.record_response(at(2026, 1, 5, 10))
        with self.assertRaises(SlaStateError):
            tracker.record_response(at(2026, 1, 5, 11))

    def test_resolve_auto_records_missing_response(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.resolve(at(2026, 1, 5, 14))
        self.assertEqual(tracker.response_at, at(2026, 1, 5, 14))
        self.assertEqual(tracker.response_elapsed(), timedelta(hours=5))
        self.assertTrue(tracker.is_resolved)

    def test_resolve_twice_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.resolve(at(2026, 1, 5, 14))
        with self.assertRaises(SlaStateError):
            tracker.resolve(at(2026, 1, 5, 15))

    def test_resolve_while_paused_keeps_elapsed_frozen(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.pause(at(2026, 1, 5, 11))
        tracker.resolve(at(2026, 1, 5, 14))
        self.assertEqual(tracker.elapsed_business_time(at(2026, 1, 6, 14)), timedelta(hours=2))
        self.assertEqual(tracker.resolved_at, at(2026, 1, 5, 14))

    def test_pause_and_resume_after_resolve_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)
        tracker.resolve(at(2026, 1, 5, 12))
        with self.assertRaises(SlaStateError):
            tracker.pause(at(2026, 1, 5, 13))
        with self.assertRaises(SlaStateError):
            tracker.transition("PAUSED", at(2026, 1, 5, 13))

    def test_naive_datetimes_rejected(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar)
        with self.assertRaises(SlaValidationError):
            tracker.start(datetime(2026, 1, 5, 9))

    def test_constructor_validates_dependencies(self) -> None:
        with self.assertRaises(TypeError):
            SlaTracker("T-1", "policy", self.calendar)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SlaTracker("T-1", self.policy, "calendar")  # type: ignore[arg-type]
        with self.assertRaises(SlaValidationError):
            SlaTracker("", self.policy, self.calendar)


class StatusAndPredictionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calendar = standard_calendar()
        self.policy = policy()
        self.start = at(2026, 1, 5, 9)
        self.tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)

    def test_remaining_clamps_at_zero(self) -> None:
        self.assertEqual(self.tracker.remaining(at(2026, 1, 5, 12)), timedelta(hours=5))
        self.assertEqual(self.tracker.remaining(at(2026, 1, 6, 12)), timedelta())

    def test_status_on_track(self) -> None:
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 12)), SlaStatus.ON_TRACK)

    def test_status_at_risk_at_threshold(self) -> None:
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 15, 24)), SlaStatus.AT_RISK)

    def test_status_at_risk_before_deadline(self) -> None:
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 16)), SlaStatus.AT_RISK)

    def test_status_breached_at_deadline(self) -> None:
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 17)), SlaStatus.BREACHED)

    def test_status_met_when_resolved_within_both_targets(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 5, 15))
        self.assertEqual(self.tracker.status(), SlaStatus.MET)

    def test_status_breached_when_resolved_late(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 6, 10))
        self.assertEqual(self.tracker.status(), SlaStatus.BREACHED)

    def test_status_breached_when_response_missed_even_if_resolution_fast(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 12))
        self.tracker.resolve(at(2026, 1, 5, 14))
        self.assertEqual(self.tracker.status(), SlaStatus.BREACHED)

    def test_response_remaining_and_status(self) -> None:
        self.assertEqual(self.tracker.response_remaining(at(2026, 1, 5, 10)), timedelta(hours=1))
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 11, 30)), SlaStatus.ON_TRACK)
        self.assertEqual(self.tracker.status(at(2026, 1, 5, 12)), SlaStatus.ON_TRACK)

    def test_breach_prediction_same_day(self) -> None:
        self.assertEqual(
            self.tracker.breach_prediction(at(2026, 1, 5, 12)),
            at(2026, 1, 5, 17),
        )

    def test_breach_prediction_across_weekend(self) -> None:
        tracker = SlaTracker("T-1", self.policy, self.calendar).start(at(2026, 1, 9, 14))
        self.assertEqual(tracker.breach_prediction(at(2026, 1, 9, 14)), at(2026, 1, 12, 14))

    def test_breach_prediction_skips_holiday(self) -> None:
        calendar = standard_calendar(holidays={date(2026, 1, 6)})
        tracker = SlaTracker("T-1", self.policy, calendar).start(at(2026, 1, 5, 15))
        self.assertEqual(tracker.breach_prediction(at(2026, 1, 5, 15)), at(2026, 1, 7, 15))

    def test_breach_prediction_returns_none_when_paused(self) -> None:
        self.tracker.pause(at(2026, 1, 5, 10))
        self.assertIsNone(self.tracker.breach_prediction(at(2026, 1, 5, 11)))

    def test_breach_prediction_returns_breach_time_when_already_breached(self) -> None:
        self.assertEqual(
            self.tracker.breach_prediction(at(2026, 1, 6, 12)),
            at(2026, 1, 5, 17),
        )

    def test_breach_prediction_returns_none_when_resolved(self) -> None:
        self.tracker.resolve(at(2026, 1, 5, 12))
        self.assertIsNone(self.tracker.breach_prediction(at(2026, 1, 6, 12)))

    def test_response_breach_prediction(self) -> None:
        self.assertEqual(
            self.tracker.breach_prediction(at(2026, 1, 5, 9), target=SlaTarget.RESPONSE),
            at(2026, 1, 5, 11),
        )
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.assertIsNone(
            self.tracker.breach_prediction(at(2026, 1, 5, 10), target=SlaTarget.RESPONSE)
        )

    def test_breach_prediction_after_pause_uses_new_active_anchor(self) -> None:
        self.tracker.pause(at(2026, 1, 5, 10))
        self.tracker.resume(at(2026, 1, 5, 14))
        self.assertEqual(
            self.tracker.breach_prediction(at(2026, 1, 5, 15)),
            at(2026, 1, 6, 13),
        )

    def test_breach_prediction_new_york_dst_spring_forward(self) -> None:
        calendar = standard_calendar(
            timezone_name="America/New_York",
            hours=weekday_hours(),
        )
        # 2026-03-08 is a Sunday in this calendar, so use Monday 2026-03-09.
        tracker = SlaTracker("T-1", self.policy, calendar).start(at(2026, 3, 9, 9, tz=NEW_YORK))
        self.assertEqual(
            tracker.breach_prediction(at(2026, 3, 9, 9, tz=NEW_YORK)),
            at(2026, 3, 9, 17, tz=NEW_YORK),
        )

    def test_breach_prediction_new_york_across_dst_weekend(self) -> None:
        calendar = standard_calendar(
            timezone_name="America/New_York",
            hours=weekday_hours(),
        )
        tracker = SlaTracker("T-1", self.policy, calendar).start(at(2026, 3, 6, 15, tz=NEW_YORK))
        # Friday 2 business hours remain, then 6 hours Monday, ending 15:00.
        self.assertEqual(
            tracker.breach_prediction(at(2026, 3, 6, 15, tz=NEW_YORK)),
            at(2026, 3, 9, 15, tz=NEW_YORK),
        )

    def test_breach_prediction_shanghai_has_no_dst_shift(self) -> None:
        calendar = standard_calendar(
            timezone_name="Asia/Shanghai",
            hours=weekday_hours(),
        )
        tracker = SlaTracker("T-1", self.policy, calendar).start(at(2026, 3, 9, 9, tz=SHANGHAI))
        self.assertEqual(
            tracker.breach_prediction(at(2026, 3, 9, 9, tz=SHANGHAI)),
            at(2026, 3, 9, 17, tz=SHANGHAI),
        )


class EventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calendar = standard_calendar()
        self.policy = policy()
        self.start = at(2026, 1, 5, 9)
        self.tracker = SlaTracker("T-1", self.policy, self.calendar).start(self.start)

    def test_escalation_thresholds_are_due_at_expected_times(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 17))
        escalations = [event for event in events if event.event_type is SlaEventType.ESCALATION]
        self.assertEqual([event.threshold for event in escalations], [0.5, 0.8, 1.0])
        self.assertEqual(
            [event.due_at for event in escalations],
            [at(2026, 1, 5, 13), at(2026, 1, 5, 15, 24), at(2026, 1, 5, 17)],
        )
        self.assertTrue(all(event.target is SlaTarget.RESOLUTION for event in escalations))

    def test_escalation_events_fire_once(self) -> None:
        first = self.tracker.due_events(at(2026, 1, 5, 13))
        first_escalations = [
            event for event in first if event.event_type is SlaEventType.ESCALATION
        ]
        self.assertEqual([event.threshold for event in first_escalations], [0.5])
        second = self.tracker.due_events(at(2026, 1, 5, 14))
        self.assertEqual(second, ())
        third = self.tracker.due_events(at(2026, 1, 5, 16))
        third_escalations = [
            event for event in third if event.event_type is SlaEventType.ESCALATION
        ]
        self.assertEqual([event.threshold for event in third_escalations], [0.8])

    def test_breach_event_fires_once_at_deadline(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 17))
        breaches = [
            event
            for event in events
            if event.event_type is SlaEventType.BREACH
            and event.target is SlaTarget.RESOLUTION
        ]
        self.assertEqual(len(breaches), 1)
        self.assertEqual(breaches[0].target, SlaTarget.RESOLUTION)
        self.assertEqual(breaches[0].due_at, at(2026, 1, 5, 17))
        self.assertIsNone(breaches[0].threshold)
        self.assertEqual(self.tracker.due_events(at(2026, 1, 5, 17)), ())

    def test_threshold_one_escalation_precedes_breach_event(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 17))
        tail = [event for event in events if event.due_at == at(2026, 1, 5, 17)]
        self.assertEqual(
            [(event.event_type, event.threshold) for event in tail],
            [(SlaEventType.ESCALATION, 1.0), (SlaEventType.BREACH, None)],
        )

    def test_response_breach_event_is_separate_from_resolution(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 12))
        response_breaches = [
            event
            for event in events
            if event.event_type is SlaEventType.BREACH and event.target is SlaTarget.RESPONSE
        ]
        self.assertEqual(len(response_breaches), 1)
        self.assertEqual(response_breaches[0].due_at, at(2026, 1, 5, 11))

    def test_met_response_suppresses_response_breach(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        events = self.tracker.due_events(at(2026, 1, 5, 12))
        self.assertFalse(
            any(
                event.event_type is SlaEventType.BREACH and event.target is SlaTarget.RESPONSE
                for event in events
            )
        )

    def test_resolved_before_thresholds_has_no_future_events(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 5, 12))
        self.assertEqual(self.tracker.due_events(at(2026, 1, 6, 12)), ())

    def test_resolved_after_crossed_thresholds_emits_missed_escalations(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 5, 15))
        events = self.tracker.due_events(at(2026, 1, 6, 12))
        escalations = [event for event in events if event.event_type is SlaEventType.ESCALATION]
        self.assertEqual([event.threshold for event in escalations], [0.5])

    def test_resolved_late_emits_breach_event(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 6, 10))
        events = self.tracker.due_events(at(2026, 1, 6, 12))
        resolution_breaches = [
            event
            for event in events
            if event.event_type is SlaEventType.BREACH and event.target is SlaTarget.RESOLUTION
        ]
        self.assertEqual(len(resolution_breaches), 1)
        self.assertEqual(resolution_breaches[0].due_at, at(2026, 1, 5, 17))

    def test_paused_tracker_does_not_schedule_new_future_events(self) -> None:
        self.tracker.pause(at(2026, 1, 5, 10))
        self.assertEqual(self.tracker.due_events(at(2026, 1, 6, 12)), ())

    def test_threshold_crossed_before_pause_is_still_emitted(self) -> None:
        self.tracker.pause(at(2026, 1, 5, 13, 30))
        events = self.tracker.due_events(at(2026, 1, 6, 12))
        escalations = [
            event for event in events if event.event_type is SlaEventType.ESCALATION
        ]
        self.assertEqual([event.threshold for event in escalations], [0.5])
        self.assertEqual(escalations[0].due_at, at(2026, 1, 5, 13))

    def test_event_ordering_by_due_time_and_type(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 18))
        self.assertEqual(
            [event.due_at for event in events],
            [
                at(2026, 1, 5, 11),
                at(2026, 1, 5, 13),
                at(2026, 1, 5, 15, 24),
                at(2026, 1, 5, 17),
                at(2026, 1, 5, 17),
            ],
        )

    def test_due_events_returns_immutable_tuple_of_events(self) -> None:
        events = self.tracker.due_events(at(2026, 1, 5, 13))
        self.assertIsInstance(events, tuple)
        self.assertIsInstance(events[0], SlaEvent)
        with self.assertRaises(AttributeError):
            events[0].threshold = 0.9  # type: ignore[misc]

    def test_scan_after_breach_does_not_duplicate_events(self) -> None:
        first = self.tracker.due_events(at(2026, 1, 6, 12))
        self.assertTrue(any(event.event_type is SlaEventType.BREACH for event in first))
        self.assertEqual(self.tracker.due_events(at(2026, 1, 7, 12)), ())

    def test_resolved_at_deadline_is_met_without_breach_event(self) -> None:
        self.tracker.record_response(at(2026, 1, 5, 10))
        self.tracker.resolve(at(2026, 1, 5, 17))
        events = self.tracker.due_events(at(2026, 1, 6, 12))
        self.assertFalse(any(event.event_type is SlaEventType.BREACH for event in events))
        self.assertEqual(self.tracker.status(), SlaStatus.MET)


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calendar = standard_calendar()
        self.policy = policy()
        self.clock = FakeClock(at(2026, 1, 5, 9))
        self.service = SlaService(self.calendar, clock=self.clock)

    def test_service_constructor_validates_arguments(self) -> None:
        with self.assertRaises(TypeError):
            SlaService("calendar")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SlaService(self.calendar, clock="clock")  # type: ignore[arg-type]

    def test_start_ticket_uses_injected_clock(self) -> None:
        tracker = self.service.start_ticket("T-1", self.policy)
        self.assertIsInstance(tracker, SlaTracker)
        self.assertEqual(tracker.started_at, at(2026, 1, 5, 9))
        self.assertIs(self.service.get("T-1"), tracker)

    def test_start_ticket_duplicate_rejected(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        with self.assertRaises(SlaConflictError):
            self.service.start_ticket("T-1", self.policy)

    def test_start_ticket_validates_ticket_id_and_policy(self) -> None:
        with self.assertRaises(SlaValidationError):
            self.service.start_ticket("", self.policy)
        with self.assertRaises(TypeError):
            self.service.start_ticket("T-1", "policy")  # type: ignore[arg-type]

    def test_get_missing_ticket_raises(self) -> None:
        with self.assertRaises(SlaNotFoundError) as ctx:
            self.service.get("missing")
        self.assertEqual(ctx.exception.ticket_id, "missing")

    def test_service_convenience_lifecycle_methods(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        self.clock.current = at(2026, 1, 5, 10)
        self.service.pause("T-1")
        self.assertTrue(self.service.get("T-1").is_paused)
        self.clock.current = at(2026, 1, 5, 11)
        self.service.resume("T-1")
        self.clock.current = at(2026, 1, 5, 12)
        self.service.record_response("T-1")
        self.clock.current = at(2026, 1, 5, 13)
        self.service.resolve("T-1")
        tracker = self.service.get("T-1")
        self.assertEqual(tracker.elapsed_business_time(), timedelta(hours=3))
        self.assertEqual(tracker.status(), SlaStatus.MET)

    def test_service_transition_uses_pause_policy(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        self.clock.current = at(2026, 1, 5, 10)
        self.service.transition("T-1", "WAITING_APPROVAL")
        self.assertTrue(self.service.get("T-1").is_paused)
        self.clock.current = at(2026, 1, 5, 12)
        self.service.transition("T-1", "IN_PROGRESS")
        self.assertFalse(self.service.get("T-1").is_paused)

    def test_service_snapshot_is_sorted_and_immutable(self) -> None:
        self.service.start_ticket("T-2", self.policy)
        self.service.start_ticket("T-1", self.policy)
        snapshot = self.service.snapshot()
        self.assertEqual([tracker.ticket_id for tracker in snapshot], ["T-1", "T-2"])
        self.assertIsInstance(snapshot, tuple)

    def test_scan_due_orders_by_due_time_then_ticket_id(self) -> None:
        self.service.start_ticket("T-B", self.policy, now=at(2026, 1, 5, 9))
        self.service.start_ticket("T-A", self.policy, now=at(2026, 1, 5, 9, 30))
        events = self.service.scan_due(at(2026, 1, 5, 14))
        self.assertEqual(
            [(event.ticket_id, event.due_at, event.event_type) for event in events],
            [
                ("T-B", at(2026, 1, 5, 11), SlaEventType.BREACH),
                ("T-A", at(2026, 1, 5, 11, 30), SlaEventType.BREACH),
                ("T-B", at(2026, 1, 5, 13), SlaEventType.ESCALATION),
                ("T-A", at(2026, 1, 5, 13, 30), SlaEventType.ESCALATION),
            ],
        )

    def test_scan_due_is_incremental_and_once_only(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        first = self.service.scan_due(at(2026, 1, 5, 13))
        self.assertEqual([event.event_type for event in first], [SlaEventType.BREACH, SlaEventType.ESCALATION])
        second = self.service.scan_due(at(2026, 1, 5, 14))
        self.assertEqual(second, ())
        third = self.service.scan_due(at(2026, 1, 5, 16))
        self.assertEqual([event.threshold for event in third], [0.8])

    def test_scan_due_uses_service_clock(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        self.clock.current = at(2026, 1, 5, 13)
        events = self.service.scan_due()
        self.assertEqual([event.event_type for event in events], [SlaEventType.BREACH, SlaEventType.ESCALATION])

    def test_scan_due_handles_multiple_thresholds_same_ticket(self) -> None:
        fast_policy = policy(thresholds=(0.5, 0.8, 1.0))
        self.service.start_ticket("T-1", fast_policy, now=at(2026, 1, 5, 9))
        events = self.service.scan_due(at(2026, 1, 5, 17))
        self.assertEqual(
            [(event.event_type, event.threshold) for event in events],
            [
                (SlaEventType.BREACH, None),
                (SlaEventType.ESCALATION, 0.5),
                (SlaEventType.ESCALATION, 0.8),
                (SlaEventType.ESCALATION, 1.0),
                (SlaEventType.BREACH, None),
            ],
        )

    def test_scan_due_does_not_duplicate_response_and_resolution_breaches(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        events = self.service.scan_due(at(2026, 1, 5, 12))
        response_breaches = [
            event
            for event in events
            if event.event_type is SlaEventType.BREACH and event.target is SlaTarget.RESPONSE
        ]
        self.assertEqual(len(response_breaches), 1)
        self.assertEqual(self.service.scan_due(at(2026, 1, 5, 12)), ())

    def test_scan_due_includes_resolved_late_breach(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        self.service.record_response("T-1", at(2026, 1, 5, 10))
        self.service.resolve("T-1", at(2026, 1, 6, 10))
        events = self.service.scan_due(at(2026, 1, 6, 12))
        self.assertTrue(
            any(
                event.event_type is SlaEventType.BREACH and event.target is SlaTarget.RESOLUTION
                for event in events
            )
        )

    def test_stats_empty_service(self) -> None:
        stats = self.service.stats()
        self.assertEqual(stats.total, 0)
        self.assertEqual(stats.open, 0)
        self.assertEqual(stats.resolved, 0)
        self.assertEqual(stats.breach_rate, 0.0)
        self.assertIsNone(stats.median_resolution_business_time)

    def test_stats_counts_statuses_and_breach_rate(self) -> None:
        self.service.start_ticket("T-1", self.policy, now=at(2026, 1, 5, 9))
        self.service.start_ticket("T-2", self.policy, now=at(2026, 1, 5, 9))
        self.service.start_ticket("T-3", self.policy, now=at(2026, 1, 5, 9))
        self.service.record_response("T-1", at(2026, 1, 5, 10))
        self.service.resolve("T-1", at(2026, 1, 5, 12))
        self.service.record_response("T-2", at(2026, 1, 5, 10))
        self.service.resolve("T-2", at(2026, 1, 6, 12))
        stats = self.service.stats(now=at(2026, 1, 5, 12))
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats.resolved, 2)
        self.assertEqual(stats.met, 1)
        self.assertEqual(stats.breached, 2)
        self.assertEqual(stats.open, 1)
        self.assertAlmostEqual(stats.breach_rate, 2 / 3)
        self.assertEqual(stats.median_resolution_business_time, timedelta(hours=5))

    def test_stats_median_average_for_even_sample(self) -> None:
        self.service.start_ticket("T-1", self.policy, now=at(2026, 1, 5, 9))
        self.service.start_ticket("T-2", self.policy, now=at(2026, 1, 5, 9))
        self.service.record_response("T-1", at(2026, 1, 5, 10))
        self.service.resolve("T-1", at(2026, 1, 5, 11))
        self.service.record_response("T-2", at(2026, 1, 5, 10))
        self.service.resolve("T-2", at(2026, 1, 5, 13))
        stats = self.service.stats(now=at(2026, 1, 5, 14))
        self.assertEqual(stats.median_resolution_business_time, timedelta(hours=2))

    def test_stats_counts_paused_open_tracker(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        self.service.pause("T-1", at(2026, 1, 5, 10))
        stats = self.service.stats(now=at(2026, 1, 5, 11))
        self.assertEqual(stats.paused, 1)
        self.assertEqual(stats.on_track, 1)
        self.assertEqual(stats.breached, 0)

    def test_service_remove_tracker(self) -> None:
        self.service.start_ticket("T-1", self.policy)
        removed = self.service.remove("T-1")
        self.assertEqual(removed.ticket_id, "T-1")
        with self.assertRaises(SlaNotFoundError):
            self.service.get("T-1")

    def test_service_remove_missing_raises(self) -> None:
        with self.assertRaises(SlaNotFoundError):
            self.service.remove("missing")

    def test_scan_ordering_tie_break_is_ticket_then_type(self) -> None:
        self.service.start_ticket("T-Z", self.policy)
        self.service.start_ticket("T-A", self.policy)
        events = self.service.scan_due(at(2026, 1, 5, 17))
        at_deadline = [event for event in events if event.due_at == at(2026, 1, 5, 17)]
        self.assertEqual(
            [(event.ticket_id, event.event_type) for event in at_deadline],
            [
                ("T-A", SlaEventType.ESCALATION),
                ("T-A", SlaEventType.BREACH),
                ("T-Z", SlaEventType.ESCALATION),
                ("T-Z", SlaEventType.BREACH),
            ],
        )


if __name__ == "__main__":
    unittest.main()

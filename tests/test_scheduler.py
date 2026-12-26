"""Standard-library tests for the FlowForge scheduler service."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge import ValidationError
from flowforge.scheduling import (
    ConcurrencyGuard,
    CronExpression,
    DuplicateScheduleError,
    InMemoryScheduleStore,
    InvalidTimezoneError,
    MisfirePolicy,
    Schedule,
    ScheduleNotFoundError,
    ScheduleStore,
    Scheduler,
    TriggerEvent,
    make_trigger_idempotency_key,
)


def make_schedule(
    schedule_id: str = "schedule-1",
    *,
    workflow_id: str = "workflow-1",
    cron: str = "* * * * *",
    timezone_name: str = "UTC",
    enabled: bool = True,
    misfire_policy: MisfirePolicy = MisfirePolicy.SKIP,
    max_concurrent: int = 1,
) -> Schedule:
    return Schedule(
        schedule_id=schedule_id,
        workflow_id=workflow_id,
        cron=CronExpression.parse(cron),
        timezone=timezone_name,
        enabled=enabled,
        misfire_policy=misfire_policy,
        max_concurrent=max_concurrent,
    )


class InMemoryScheduleStoreTests(unittest.TestCase):
    def test_store_crud_enabled_listing_and_duplicate_ids(self) -> None:
        store = InMemoryScheduleStore()
        self.assertIsInstance(store, ScheduleStore)

        enabled = make_schedule("b-enabled")
        disabled = make_schedule("a-disabled", enabled=False)
        store.add(enabled)
        store.add(disabled)

        self.assertIs(store.get("b-enabled"), enabled)
        self.assertIsNone(store.get("missing"))
        self.assertEqual([item.schedule_id for item in store.list()], ["a-disabled", "b-enabled"])
        self.assertEqual([item.schedule_id for item in store.list_enabled()], ["b-enabled"])

        with self.assertRaises(DuplicateScheduleError) as caught:
            store.add(make_schedule("b-enabled"))
        self.assertEqual(caught.exception.code, "DUPLICATE_SCHEDULE")

        self.assertTrue(store.remove("b-enabled"))
        self.assertFalse(store.remove("b-enabled"))
        self.assertIsNone(store.get("b-enabled"))

    def test_store_rejects_duplicate_adds_under_concurrency(self) -> None:
        store = InMemoryScheduleStore()

        def add_once(_: int) -> bool:
            try:
                store.add(make_schedule("same-id"))
            except DuplicateScheduleError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(add_once, range(32)))

        self.assertEqual(sum(results), 1)
        self.assertEqual(len(store.list()), 1)


class SchedulerRegistrationTests(unittest.TestCase):
    def test_register_enable_disable_and_unregister(self) -> None:
        scheduler = Scheduler()
        schedule = make_schedule("schedule-1")

        self.assertIs(scheduler.register(schedule), schedule)
        self.assertEqual(scheduler.list_schedules(), [schedule])
        with self.assertRaises(DuplicateScheduleError):
            scheduler.register(schedule)

        disabled = scheduler.disable("schedule-1")
        self.assertFalse(disabled.enabled)
        self.assertTrue(scheduler.get("schedule-1") is not None)
        self.assertFalse(scheduler.get("schedule-1").enabled)  # type: ignore[union-attr]
        self.assertEqual(scheduler.list_schedules(enabled_only=True), [])

        enabled = scheduler.enable("schedule-1")
        self.assertTrue(enabled.enabled)
        self.assertEqual(scheduler.list_schedules(enabled_only=True), [enabled])

        self.assertTrue(scheduler.unregister("schedule-1"))
        self.assertFalse(scheduler.unregister("schedule-1"))
        with self.assertRaises(ScheduleNotFoundError):
            scheduler.enable("schedule-1")

    def test_disabled_schedule_is_excluded_from_queries(self) -> None:
        scheduler = Scheduler()
        scheduler.register(make_schedule("disabled", enabled=False))
        now = datetime(2026, 1, 1, 10, 5, tzinfo=timezone.utc)

        self.assertEqual(scheduler.next_fire_times(now), {})
        self.assertEqual(
            scheduler.due_schedules(now, now - timedelta(minutes=10)),
            [],
        )


class SchedulerDueTests(unittest.TestCase):
    def test_due_window_is_half_open_and_returns_trigger_events(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule(
                "every-minute",
                workflow_id="workflow-1",
                misfire_policy=MisfirePolicy.FIRE_ALL,
            )
        )
        last_tick = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        now = datetime(2026, 1, 1, 10, 2, tzinfo=timezone.utc)

        events = scheduler.due_schedules(now, last_tick)

        self.assertEqual(
            [event.scheduled_for for event in events],
            [
                datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 1, 10, 2, tzinfo=timezone.utc),
            ],
        )
        for event in events:
            self.assertIsInstance(event, TriggerEvent)
            self.assertEqual(event.schedule_id, "every-minute")
            self.assertEqual(event.workflow_id, "workflow-1")
            self.assertEqual(event.fired_at, now)
            self.assertEqual(event.trigger_type, "schedule")

        self.assertEqual(scheduler.due_schedules(last_tick, last_tick), [])
        self.assertEqual(
            scheduler.due_schedules(
                datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
                last_tick,
            )[0].scheduled_for,
            datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
        )

    def test_skip_only_fires_when_no_multiple_occurrences_were_missed(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule(
                "skip",
                misfire_policy=MisfirePolicy.SKIP,
            )
        )
        last_tick = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)

        single = scheduler.due_schedules(
            datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
            last_tick,
        )
        self.assertEqual(len(single), 1)
        self.assertEqual(
            single[0].scheduled_for,
            datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
        )

        missed = scheduler.due_schedules(
            datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc),
            last_tick,
        )
        self.assertEqual(missed, [])

    def test_fire_once_backfills_only_the_latest_missed_occurrence(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule(
                "once",
                misfire_policy=MisfirePolicy.FIRE_ONCE,
            )
        )

        events = scheduler.due_schedules(
            datetime(2026, 1, 1, 10, 3, 30, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].scheduled_for,
            datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc),
        )

    def test_fire_all_backfills_each_occurrence_up_to_cap(self) -> None:
        scheduler = Scheduler(max_misfires=3)
        scheduler.register(
            make_schedule(
                "all",
                misfire_policy=MisfirePolicy.FIRE_ALL,
            )
        )
        last_tick = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        now = datetime(2026, 1, 1, 10, 10, tzinfo=timezone.utc)

        events = scheduler.due_schedules(now, last_tick)

        self.assertEqual(len(events), 3)
        self.assertEqual(
            [event.scheduled_for for event in events],
            [
                datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 1, 10, 2, tzinfo=timezone.utc),
                datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc),
            ],
        )

    def test_due_events_are_sorted_by_time_then_schedule_id(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule(
                "z-schedule",
                misfire_policy=MisfirePolicy.FIRE_ALL,
            )
        )
        scheduler.register(
            make_schedule(
                "a-schedule",
                misfire_policy=MisfirePolicy.FIRE_ALL,
            )
        )
        events = scheduler.due_schedules(
            datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            [(event.scheduled_for.minute, event.schedule_id) for event in events],
            [(1, "a-schedule"), (1, "z-schedule")],
        )


class SchedulerTimezoneTests(unittest.TestCase):
    def test_same_cron_uses_schedule_wall_clock_timezone(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule("utc-nine", cron="0 9 * * *", timezone_name="UTC")
        )
        scheduler.register(
            make_schedule(
                "shanghai-nine",
                cron="0 9 * * *",
                timezone_name="Asia/Shanghai",
            )
        )
        now = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)

        next_times = scheduler.next_fire_times(now)

        self.assertEqual(
            next_times["utc-nine"],
            datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            next_times["shanghai-nine"],
            datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc),
        )
        self.assertNotEqual(next_times["utc-nine"], next_times["shanghai-nine"])

        events = scheduler.due_schedules(
            datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc),
            now,
        )
        self.assertEqual(
            [(event.schedule_id, event.scheduled_for) for event in events],
            [
                (
                    "shanghai-nine",
                    datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc),
                )
            ],
        )

    def test_invalid_timezone_name_raises_structured_error(self) -> None:
        scheduler = Scheduler()
        scheduler.register(
            make_schedule("bad-zone", timezone_name="Mars/Olympus_Mons")
        )
        now = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)

        with self.assertRaises(InvalidTimezoneError) as caught:
            scheduler.next_fire_times(now)
        self.assertEqual(caught.exception.code, "INVALID_TIMEZONE")

        with self.assertRaises(InvalidTimezoneError):
            scheduler.due_schedules(now, now - timedelta(minutes=1))

    def test_naive_now_and_last_tick_are_rejected(self) -> None:
        scheduler = Scheduler()
        scheduler.register(make_schedule())
        naive = datetime(2026, 1, 1, 10, 0)

        with self.assertRaises(ValidationError):
            scheduler.next_fire_times(naive)
        with self.assertRaises(ValidationError):
            scheduler.due_schedules(naive, datetime(2026, 1, 1, 9, 0))


class TriggerEventTests(unittest.TestCase):
    def test_idempotency_key_is_deterministic_across_timezone_representations(self) -> None:
        scheduled_utc = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        scheduled_shanghai = scheduled_utc.astimezone(
            timezone(timedelta(hours=8))
        )
        fired = datetime(2026, 1, 1, 9, 1, tzinfo=timezone.utc)

        first = TriggerEvent(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            scheduled_for=scheduled_utc,
            fired_at=fired,
        )
        second = TriggerEvent(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            scheduled_for=scheduled_shanghai,
            fired_at=fired + timedelta(minutes=5),
        )

        self.assertEqual(first.idempotency_key, second.idempotency_key)
        self.assertEqual(
            first.idempotency_key,
            "schedule:schedule-1:2026-01-01T09:00:00+00:00",
        )
        self.assertEqual(
            first.idempotency_key,
            make_trigger_idempotency_key("schedule-1", scheduled_shanghai),
        )
        self.assertNotEqual(
            first.idempotency_key,
            make_trigger_idempotency_key(
                "schedule-1",
                scheduled_utc + timedelta(minutes=1),
            ),
        )
        self.assertNotEqual(
            first.idempotency_key,
            make_trigger_idempotency_key(
                "schedule-1",
                scheduled_utc + timedelta(seconds=1),
            ),
        )

    def test_trigger_event_is_frozen_and_serializes_to_utc(self) -> None:
        event = TriggerEvent(
            schedule_id="schedule-1",
            workflow_id="workflow-1",
            scheduled_for=datetime(2026, 1, 1, 17, 0, tzinfo=timezone(timedelta(hours=8))),
            fired_at=datetime(2026, 1, 1, 9, 0, 30, tzinfo=timezone.utc),
        )

        with self.assertRaises(FrozenInstanceError):
            event.workflow_id = "other"  # type: ignore[misc]
        self.assertEqual(
            event.to_dict(),
            {
                "schedule_id": "schedule-1",
                "workflow_id": "workflow-1",
                "scheduled_for": "2026-01-01T09:00:00+00:00",
                "fired_at": "2026-01-01T09:00:30+00:00",
                "trigger_type": "schedule",
                "idempotency_key": "schedule:schedule-1:2026-01-01T09:00:00+00:00",
            },
        )


class ConcurrencyGuardTests(unittest.TestCase):
    def test_acquire_and_release_enforce_max_concurrent(self) -> None:
        guard = ConcurrencyGuard()
        schedule = make_schedule("limited", max_concurrent=2)

        self.assertTrue(guard.acquire(schedule))
        self.assertTrue(guard.acquire(schedule))
        self.assertFalse(guard.acquire(schedule))
        self.assertEqual(guard.active("limited"), 2)
        self.assertFalse(guard.available(schedule))

        self.assertTrue(guard.release(schedule))
        self.assertTrue(guard.acquire(schedule))
        self.assertEqual(guard.active(schedule), 2)
        self.assertTrue(guard.release("limited"))
        self.assertTrue(guard.release("limited"))
        self.assertFalse(guard.release("limited"))
        self.assertEqual(guard.active(schedule), 0)

    def test_context_manager_releases_slot_even_on_exception(self) -> None:
        guard = ConcurrencyGuard()
        schedule = make_schedule("context", max_concurrent=1)

        with guard.acquire_slot(schedule) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(guard.active(schedule), 1)
            with guard.acquire_slot(schedule) as nested_acquired:
                self.assertFalse(nested_acquired)
            with self.assertRaises(RuntimeError):
                with guard.acquire_slot(schedule) as failing_acquired:
                    self.assertFalse(failing_acquired)
                    raise RuntimeError("body failure")

        self.assertEqual(guard.active(schedule), 0)

        with self.assertRaises(RuntimeError):
            with guard.acquire_slot(schedule) as acquired:
                self.assertTrue(acquired)
                raise RuntimeError("body failure")
        self.assertEqual(guard.active(schedule), 0)

    def test_limits_are_independent_per_schedule(self) -> None:
        guard = ConcurrencyGuard()
        first = make_schedule("first", max_concurrent=1)
        second = make_schedule("second", max_concurrent=1)

        self.assertTrue(guard.acquire(first))
        self.assertFalse(guard.acquire(first))
        self.assertTrue(guard.acquire(second))
        guard.release(first)
        guard.release(second)


class SchedulerClockTests(unittest.TestCase):
    def test_injected_clock_drives_default_now(self) -> None:
        current = [datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc)]
        scheduler = Scheduler(clock=lambda: current[0])
        scheduler.register(
            make_schedule(
                "clocked",
                misfire_policy=MisfirePolicy.FIRE_ONCE,
            )
        )

        events = scheduler.due_schedules(
            last_tick=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].fired_at, current[0])
        self.assertEqual(
            scheduler.next_fire_times()["clocked"],
            datetime(2026, 1, 1, 10, 4, tzinfo=timezone.utc),
        )

    def test_scheduler_concurrency_helpers_resolve_schedule_ids(self) -> None:
        scheduler = Scheduler()
        scheduler.register(make_schedule("limited", max_concurrent=1))

        with scheduler.acquire_slot("limited") as acquired:
            self.assertTrue(acquired)
            self.assertFalse(scheduler.acquire("limited"))
        self.assertTrue(scheduler.acquire("limited"))
        self.assertTrue(scheduler.release("limited"))

        with self.assertRaises(ScheduleNotFoundError):
            scheduler.acquire("missing")


if __name__ == "__main__":
    unittest.main()

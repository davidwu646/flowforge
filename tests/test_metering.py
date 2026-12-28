"""Standard-library tests for FlowForge usage metering and quotas."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.metering import (
    InMemoryUsageStore,
    MeteringService,
    MeteringStoreError,
    MeteringValidationError,
    QuotaDefinition,
    QuotaExceededError,
    UsageEvent,
    UsageEventConflictError,
    UsageMetric,
    WindowType,
    resolve_window_bounds,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


class FakeDatetimeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class BrokenStore:
    def record(self, event: UsageEvent) -> tuple[UsageEvent, bool]:
        raise RuntimeError("database password leaked here")

    def check_and_append(self, event: UsageEvent, evaluator: object) -> object:
        raise RuntimeError("database password leaked here")

    def query_events(self, *args: object, **kwargs: object) -> tuple[UsageEvent, ...]:
        raise RuntimeError("database password leaked here")


class MeteringModelTests(unittest.TestCase):
    def test_usage_event_is_immutable_validates_and_redacts_errors(self) -> None:
        event = UsageEvent(
            event_id="evt-1",
            principal_id="user-1",
            api_key_id="key-1",
            occurred_at=T0,
            requests=2,
            runs=1,
            node_executions=3,
        )
        self.assertEqual(event.count_for(UsageMetric.REQUESTS), 2)
        self.assertEqual(event.count_for(UsageMetric.RUNS), 1)
        self.assertEqual(event.count_for(UsageMetric.NODE_EXECUTIONS), 3)
        with self.assertRaises(FrozenInstanceError):
            event.requests = 5  # type: ignore[misc]

        with self.assertRaises(MeteringValidationError) as captured:
            UsageEvent(
                event_id="evt with spaces",
                principal_id="user-1",
                api_key_id=None,
                occurred_at=T0,
                requests=1,
            )
        self.assertNotIn("evt with spaces", str(captured.exception))
        self.assertEqual(captured.exception.details["field"], "event_id")

        with self.assertRaises(MeteringValidationError):
            UsageEvent(
                event_id="evt-2",
                principal_id="user-1",
                api_key_id=None,
                occurred_at=T0,
            )

    def test_quota_definition_validation_and_soft_warning_defaults(self) -> None:
        soft = QuotaDefinition(
            quota_id="requests-soft",
            metric=UsageMetric.REQUESTS,
            window=WindowType.DAILY,
            limit=100,
            soft_limit=80,
            hard_limit=False,
        )
        self.assertEqual(soft.warning_threshold, 80)
        self.assertFalse(soft.hard_limit)

        hard_soft = QuotaDefinition(
            quota_id="runs-hard-soft",
            metric="runs",
            window="sliding",
            limit=10,
            soft_limit=7,
            window_seconds=60,
        )
        self.assertEqual(hard_soft.warning_threshold, 7)
        self.assertTrue(hard_soft.hard_limit)
        self.assertTrue(hard_soft.applies_to("any", "any-key"))

        scoped = QuotaDefinition(
            quota_id="key-quota",
            metric=UsageMetric.NODE_EXECUTIONS,
            window=WindowType.MONTHLY,
            limit=20,
            api_key_id="key-1",
        )
        self.assertTrue(scoped.applies_to("user-1", "key-1"))
        self.assertFalse(scoped.applies_to("user-1", "key-2"))

        for quota in (
            lambda: QuotaDefinition("q", UsageMetric.RUNS, WindowType.DAILY, 0),
            lambda: QuotaDefinition(
                "q",
                UsageMetric.RUNS,
                WindowType.DAILY,
                10,
                soft_limit=11,
            ),
            lambda: QuotaDefinition(
                "q",
                UsageMetric.RUNS,
                WindowType.DAILY,
                10,
                window_seconds=60,
            ),
            lambda: QuotaDefinition(
                "q",
                "unknown",  # type: ignore[arg-type]
                WindowType.DAILY,
                10,
            ),
        ):
            with self.subTest(quota=quota):
                with self.assertRaises(MeteringValidationError):
                    quota()

    def test_window_boundaries_for_sliding_daily_and_monthly(self) -> None:
        now = datetime(2026, 12, 28, 10, 30, 15, 123456, tzinfo=UTC)

        sliding = resolve_window_bounds(
            WindowType.SLIDING,
            now=now,
            window_seconds=300,
        )
        self.assertEqual(sliding.start, now - timedelta(seconds=300))
        self.assertEqual(sliding.end, now)
        self.assertFalse(sliding.start_inclusive)
        self.assertTrue(sliding.end_inclusive)
        self.assertFalse(sliding.contains(sliding.start))
        self.assertTrue(sliding.contains(sliding.start + timedelta(microseconds=1)))
        self.assertTrue(sliding.contains(sliding.end))
        self.assertFalse(sliding.contains(sliding.start - timedelta(microseconds=1)))

        daily = resolve_window_bounds(WindowType.DAILY, now=now)
        self.assertEqual(daily.start, datetime(2026, 12, 28, tzinfo=UTC))
        self.assertEqual(daily.end, now)
        self.assertFalse(daily.contains(datetime(2026, 12, 27, 23, 59, 59, 999999, tzinfo=UTC)))
        self.assertTrue(daily.contains(datetime(2026, 12, 28, 0, 0, 0, tzinfo=UTC)))

        monthly = resolve_window_bounds(WindowType.MONTHLY, now=now)
        self.assertEqual(monthly.start, datetime(2026, 12, 1, tzinfo=UTC))
        self.assertFalse(monthly.contains(datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)))
        self.assertTrue(monthly.contains(datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)))

        with self.assertRaises(MeteringValidationError):
            resolve_window_bounds(WindowType.DAILY, now=now, window_seconds=60)
        with self.assertRaises(MeteringValidationError):
            resolve_window_bounds(WindowType.SLIDING, now=now, window_seconds=0)


class MeteringServiceTests(unittest.TestCase):
    def test_record_idempotency_and_conflict(self) -> None:
        store = InMemoryUsageStore()
        service = MeteringService(store, clock=FakeDatetimeClock())

        first = service.record_usage(
            principal_id="user-1",
            api_key_id="key-1",
            requests=1,
            event_id="evt-1",
        )
        replay = service.record_usage(
            principal_id="user-1",
            api_key_id="key-1",
            requests=1,
            event_id="evt-1",
        )
        self.assertEqual(first, replay)
        self.assertEqual(len(store), 1)

        with self.assertRaises(UsageEventConflictError):
            service.record_usage(
                principal_id="user-1",
                api_key_id="key-1",
                requests=2,
                event_id="evt-1",
            )
        self.assertEqual(len(store), 1)

    def test_aggregation_is_exact_across_day_and_key_views(self) -> None:
        clock = FakeDatetimeClock(T0)
        service = MeteringService(clock=clock)
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=2,
            runs=1,
            node_executions=4,
        )
        clock.advance(hours=2)
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=3,
            runs=2,
            node_executions=7,
        )
        service.record_usage(
            principal_id="bob",
            api_key_id="key-b",
            requests=1,
            node_executions=1,
        )
        clock.advance(days=1)
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=5,
            runs=1,
        )

        report = service.report(T0, clock.now + timedelta(seconds=1))
        self.assertEqual(report.total.requests, 11)
        self.assertEqual(report.total.runs, 4)
        self.assertEqual(report.total.node_executions, 12)
        self.assertEqual(report.total.events, 4)
        self.assertEqual(len(report.by_day), 2)
        self.assertEqual(report.by_day[0].day.isoformat(), "2026-12-28")
        self.assertEqual(report.by_day[0].usage.requests, 6)
        self.assertEqual(report.by_day[1].usage.requests, 5)
        self.assertEqual(len(report.by_key), 2)
        self.assertEqual(report.by_key[0].principal_id, "alice")
        self.assertEqual(report.by_key[0].usage.node_executions, 11)
        self.assertEqual(report.by_key[1].principal_id, "bob")
        self.assertEqual(report.by_key[1].usage.requests, 1)

    def test_report_respects_half_open_boundaries_and_filters(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock(T0))
        before = T0 - timedelta(microseconds=1)
        end = T0 + timedelta(hours=1)
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=10,
            occurred_at=before,
        )
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=2,
            occurred_at=T0,
        )
        service.record_usage(
            principal_id="alice",
            api_key_id="key-a",
            requests=3,
            occurred_at=end,
        )
        service.record_usage(
            principal_id="bob",
            api_key_id="key-b",
            requests=4,
            occurred_at=T0,
        )

        report = service.report(T0, end, principal_id="alice")
        self.assertEqual(report.total.requests, 2)
        self.assertEqual(report.total.events, 1)

        all_report = service.report(T0, end)
        self.assertEqual(all_report.total.requests, 6)
        with self.assertRaises(MeteringValidationError):
            service.report(end, T0)

    def test_daily_monthly_and_sliding_windows_at_boundaries(self) -> None:
        clock = FakeDatetimeClock(datetime(2026, 12, 1, 0, 0, tzinfo=UTC))
        service = MeteringService(clock=clock)
        service.record_usage(principal_id="alice", requests=1, occurred_at=clock.now)
        service.record_usage(
            principal_id="alice",
            requests=2,
            occurred_at=datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=UTC),
        )
        service.record_usage(
            principal_id="alice",
            requests=4,
            occurred_at=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
        )

        daily = service.usage_for_window(
            WindowType.DAILY,
            now=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
        )
        self.assertEqual(daily.usage.requests, 4)
        self.assertEqual(daily.start, datetime(2026, 12, 28, tzinfo=UTC))

        monthly = service.usage_for_window(
            WindowType.MONTHLY,
            now=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
        )
        self.assertEqual(monthly.usage.requests, 5)
        self.assertEqual(monthly.start, datetime(2026, 12, 1, tzinfo=UTC))

        sliding = service.usage_for_window(
            WindowType.SLIDING,
            now=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
            window_seconds=3600,
        )
        self.assertEqual(sliding.usage.requests, 4)

    def test_sliding_quota_expires_old_usage_after_window_advances(self) -> None:
        clock = FakeDatetimeClock()
        service = MeteringService(clock=clock)
        service.set_quota(
            QuotaDefinition(
                quota_id="req-per-minute",
                metric=UsageMetric.REQUESTS,
                window=WindowType.SLIDING,
                limit=2,
                window_seconds=60,
            )
        )
        service.check_and_record(principal_id="alice", requests=2)
        with self.assertRaises(QuotaExceededError):
            service.check_and_record(principal_id="alice", requests=1)

        clock.advance(seconds=60)
        decision = service.check_and_record(principal_id="alice", requests=1)
        self.assertTrue(decision.recorded)

    def test_hard_quota_rejects_atomically_without_recording(self) -> None:
        store = InMemoryUsageStore()
        service = MeteringService(store, clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="daily-req",
                metric=UsageMetric.REQUESTS,
                window=WindowType.DAILY,
                limit=2,
            )
        )
        service.check_and_record(principal_id="alice", requests=1)
        service.check_and_record(principal_id="alice", requests=1)
        self.assertEqual(len(store), 2)

        with self.assertRaises(QuotaExceededError) as captured:
            service.check_and_record(
                principal_id="alice",
                requests=2,
                event_id="evt-denied",
            )
        error = captured.exception
        self.assertEqual(error.quota_id, "daily-req")
        self.assertEqual(error.current, 2)
        self.assertEqual(error.requested, 2)
        self.assertEqual(error.projected, 4)
        self.assertNotIn("alice", str(error))
        self.assertEqual(len(store), 2)

    def test_quota_is_scoped_to_api_key_and_ignores_disabled_when_recording(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="key-a-limit",
                metric=UsageMetric.RUNS,
                window=WindowType.MONTHLY,
                limit=1,
                api_key_id="key-a",
            )
        )
        service.set_quota(
            QuotaDefinition(
                quota_id="disabled",
                metric=UsageMetric.RUNS,
                window=WindowType.MONTHLY,
                limit=1,
                principal_id="alice",
                enabled=False,
            )
        )
        service.check_and_record(principal_id="alice", api_key_id="key-a", runs=1)
        with self.assertRaises(QuotaExceededError):
            service.check_and_record(principal_id="alice", api_key_id="key-a", runs=1)
        allowed = service.check_and_record(
            principal_id="alice",
            api_key_id="key-b",
            runs=1,
        )
        self.assertTrue(allowed.recorded)
        self.assertTrue(service.remove_quota("key-a-limit"))
        self.assertFalse(service.remove_quota("key-a-limit"))

    def test_soft_limit_warns_without_rejecting(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="soft-runs",
                metric=UsageMetric.RUNS,
                window=WindowType.DAILY,
                limit=10,
                soft_limit=2,
                hard_limit=False,
            )
        )
        quiet = service.check_and_record(principal_id="alice", runs=1)
        self.assertEqual(quiet.warnings, ())
        warned = service.check_and_record(principal_id="alice", runs=1)
        self.assertEqual(len(warned.warnings), 1)
        self.assertEqual(warned.warnings[0].threshold, 2)
        self.assertEqual(warned.warnings[0].used, 1)
        self.assertEqual(warned.warnings[0].projected, 2)
        beyond = service.check_and_record(principal_id="alice", runs=10)
        self.assertTrue(beyond.recorded)
        self.assertEqual(beyond.quotas[0].remaining, 0)

    def test_check_quota_and_status_are_read_only(self) -> None:
        store = InMemoryUsageStore()
        service = MeteringService(store, clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="run-quota",
                metric=UsageMetric.RUNS,
                window=WindowType.DAILY,
                limit=3,
                soft_limit=2,
            )
        )
        service.record_usage(principal_id="alice", runs=1)
        check = service.check_quota(principal_id="alice", runs=3)
        self.assertFalse(check.allowed)
        self.assertEqual(len(check.violations), 1)
        self.assertEqual(len(store), 1)

        service.record_usage(principal_id="alice", runs=1)
        status = service.quota_status(principal_id="alice")
        self.assertEqual(status[0].used, 2)
        self.assertTrue(status[0].warned)
        self.assertFalse(status[0].at_limit)
        self.assertEqual(status[0].remaining, 1)
        self.assertEqual(service.quota_status(principal_id="bob")[0].used, 2)

    def test_check_and_record_replay_is_idempotent_even_at_limit(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="one-request",
                metric=UsageMetric.REQUESTS,
                window=WindowType.DAILY,
                limit=1,
            )
        )
        first = service.check_and_record(
            principal_id="alice",
            requests=1,
            event_id="evt-replay",
        )
        replay = service.check_and_record(
            principal_id="alice",
            requests=1,
            event_id="evt-replay",
        )
        self.assertTrue(first.recorded)
        self.assertFalse(replay.recorded)
        self.assertTrue(replay.duplicate)
        self.assertEqual(replay.event, first.event)

    def test_concurrent_check_and_record_never_exceeds_hard_quota(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())
        service.set_quota(
            QuotaDefinition(
                quota_id="concurrent",
                metric=UsageMetric.REQUESTS,
                window=WindowType.DAILY,
                limit=25,
            )
        )

        def attempt(index: int) -> bool:
            try:
                service.check_and_record(
                    principal_id="shared",
                    requests=1,
                    event_id=f"evt-{index}",
                )
                return True
            except QuotaExceededError:
                return False

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = tuple(pool.map(attempt, range(100)))

        self.assertEqual(sum(results), 25)
        report = service.report(
            datetime(2026, 12, 28, tzinfo=UTC),
            datetime(2026, 12, 29, tzinfo=UTC),
            principal_id="shared",
        )
        self.assertEqual(report.total.requests, 25)
        self.assertEqual(report.total.events, 25)

    def test_concurrent_duplicate_event_id_is_recorded_once(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())

        def attempt(_: int) -> bool:
            decision = service.check_and_record(
                principal_id="alice",
                requests=2,
                event_id="same-event",
            )
            return decision.recorded

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = tuple(pool.map(attempt, range(50)))

        self.assertEqual(sum(results), 1)
        self.assertEqual(
            service.usage_for_window(WindowType.DAILY).usage.requests,
            2,
        )

    def test_record_run_hook_and_store_failure_sanitization(self) -> None:
        service = MeteringService(clock=FakeDatetimeClock())
        decision = service.record_run(
            principal_id="alice",
            api_key_id="key-a",
            node_executions=3,
        )
        self.assertTrue(decision.recorded)
        self.assertEqual(decision.event.runs, 1)
        self.assertEqual(decision.event.node_executions, 3)

        event = service.record_run(
            principal_id="alice",
            node_executions=2,
            enforce_quotas=False,
        )
        self.assertIsInstance(event, UsageEvent)
        self.assertEqual(event.runs, 1)

        broken = MeteringService(BrokenStore(), clock=FakeDatetimeClock())
        with self.assertRaises(MeteringStoreError) as captured:
            broken.record_usage(principal_id="alice", requests=1)
        self.assertNotIn("database password", str(captured.exception))
        self.assertEqual(captured.exception.details["operation"], "record")

    def test_service_and_store_validation(self) -> None:
        with self.assertRaises(MeteringValidationError):
            MeteringService(object())  # type: ignore[arg-type]
        with self.assertRaises(MeteringValidationError):
            MeteringService(clock="not-callable")  # type: ignore[arg-type]

        service = MeteringService(clock=FakeDatetimeClock())
        with self.assertRaises(MeteringValidationError):
            service.record_usage(principal_id="alice", requests=-1)
        with self.assertRaises(MeteringValidationError):
            service.record_usage(principal_id="alice", requests=True)  # type: ignore[arg-type]
        with self.assertRaises(MeteringValidationError):
            service.record_usage(principal_id="alice")
        with self.assertRaises(MeteringValidationError):
            service.set_quota("not-a-quota")  # type: ignore[arg-type]
        with self.assertRaises(MeteringValidationError):
            service.quota_status(principal_id="bad id")


if __name__ == "__main__":
    unittest.main()

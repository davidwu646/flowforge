"""Scheduler service, schedule store, trigger events, and concurrency guard."""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from threading import Lock, RLock
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..domain.errors import ValidationError
from .cron import MAX_SEARCH_YEARS, CronExpression
from .errors import SchedulingError
from .models import MisfirePolicy, Schedule

DEFAULT_MAX_MISFIRES: int = 100
TRIGGER_TYPE_SCHEDULE: str = "schedule"


class DuplicateScheduleError(SchedulingError):
    """Raised when a schedule ID is already registered."""

    code = "DUPLICATE_SCHEDULE"

    def __init__(self, schedule_id: str) -> None:
        self.schedule_id = schedule_id
        super().__init__(
            f"Schedule {schedule_id!r} is already registered",
            details={"schedule_id": schedule_id},
        )


class ScheduleNotFoundError(SchedulingError):
    """Raised when an operation targets an unregistered schedule ID."""

    code = "SCHEDULE_NOT_FOUND"

    def __init__(self, schedule_id: str) -> None:
        self.schedule_id = schedule_id
        super().__init__(
            f"Schedule {schedule_id!r} was not found",
            details={"schedule_id": schedule_id},
        )


class InvalidTimezoneError(SchedulingError, ValueError):
    """Raised when a schedule names an unknown or invalid IANA timezone."""

    code = "INVALID_TIMEZONE"

    def __init__(self, timezone_name: object) -> None:
        self.timezone_name = timezone_name
        rendered = repr(timezone_name)
        super().__init__(
            f"Invalid schedule timezone {rendered}",
            details={"timezone": rendered},
        )


@dataclass(frozen=True, slots=True)
class TriggerEvent:
    """Immutable event representing one scheduled workflow trigger."""

    schedule_id: str
    workflow_id: str
    scheduled_for: datetime
    fired_at: datetime
    trigger_type: str = TRIGGER_TYPE_SCHEDULE
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.schedule_id, str) or not self.schedule_id.strip():
            raise ValidationError(
                "TriggerEvent.schedule_id must be a non-empty string",
                details={"field": "schedule_id"},
            )
        if not isinstance(self.workflow_id, str) or not self.workflow_id.strip():
            raise ValidationError(
                "TriggerEvent.workflow_id must be a non-empty string",
                details={"field": "workflow_id"},
            )
        if self.trigger_type != TRIGGER_TYPE_SCHEDULE:
            raise ValidationError(
                "TriggerEvent.trigger_type must be 'schedule'",
                details={"field": "trigger_type", "value": self.trigger_type},
            )
        scheduled_for = _require_aware_datetime(
            self.scheduled_for,
            field_name="scheduled_for",
        )
        fired_at = _require_aware_datetime(self.fired_at, field_name="fired_at")
        if fired_at < scheduled_for:
            raise ValidationError(
                "TriggerEvent.fired_at cannot precede scheduled_for",
                details={
                    "field": "fired_at",
                    "scheduled_for": scheduled_for.isoformat(),
                    "fired_at": fired_at.isoformat(),
                },
            )
        object.__setattr__(self, "scheduled_for", scheduled_for)
        object.__setattr__(self, "fired_at", fired_at)

        expected_key = make_trigger_idempotency_key(
            self.schedule_id,
            scheduled_for,
        )
        if not self.idempotency_key:
            object.__setattr__(self, "idempotency_key", expected_key)
        elif self.idempotency_key != expected_key:
            raise ValidationError(
                "TriggerEvent.idempotency_key does not match schedule_id and scheduled_for",
                details={
                    "field": "idempotency_key",
                    "expected": expected_key,
                    "actual": self.idempotency_key,
                },
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the trigger event to JSON-compatible primitives."""

        return {
            "schedule_id": self.schedule_id,
            "workflow_id": self.workflow_id,
            "scheduled_for": self.scheduled_for.astimezone(timezone.utc).isoformat(),
            "fired_at": self.fired_at.astimezone(timezone.utc).isoformat(),
            "trigger_type": self.trigger_type,
            "idempotency_key": self.idempotency_key,
        }


def make_trigger_idempotency_key(
    schedule_id: str,
    scheduled_for: datetime,
) -> str:
    """Build a deterministic key for a schedule occurrence.

    ``scheduled_for`` is normalized to UTC before formatting so equal instants
    represented in different timezones produce the same key.
    """

    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ValidationError(
            "schedule_id must be a non-empty string",
            details={"field": "schedule_id"},
        )
    normalized = _require_aware_datetime(
        scheduled_for,
        field_name="scheduled_for",
    )
    timestamp = normalized.astimezone(timezone.utc).isoformat()
    return f"schedule:{schedule_id}:{timestamp}"


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value": value.isoformat()},
        )
    return value


def _resolve_timezone(schedule: Schedule) -> ZoneInfo:
    try:
        return ZoneInfo(schedule.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidTimezoneError(schedule.timezone) from exc


def _matches_day(expression: CronExpression, value: datetime) -> bool:
    dom_match = value.day in expression.day_of_month
    day_of_week = (value.weekday() + 1) % 7
    dow_match = day_of_week in expression.day_of_week
    if expression.day_of_month_restricted and expression.day_of_week_restricted:
        return dom_match or dow_match
    return dom_match and dow_match


def _subtract_years(value: datetime, years: int) -> datetime:
    target_year = value.year - years
    if target_year < datetime.min.year:
        return datetime.min.replace(tzinfo=value.tzinfo)
    target_day = min(value.day, monthrange(target_year, value.month)[1])
    return value.replace(year=target_year, day=target_day)


def _previous_at_or_before(
    schedule: Schedule,
    value: datetime,
) -> datetime | None:
    expression = schedule.cron
    candidate = value.replace(second=0, microsecond=0)
    lower_bound = _subtract_years(value, MAX_SEARCH_YEARS)
    sorted_hours = sorted(expression.hour)
    sorted_minutes = sorted(expression.minute)

    while candidate >= lower_bound:
        if candidate.month not in expression.month or not _matches_day(
            expression,
            candidate,
        ):
            candidate = datetime.combine(
                candidate.date() - timedelta(days=1),
                time(23, 59),
                tzinfo=candidate.tzinfo,
            )
            continue

        if candidate.hour not in expression.hour:
            previous_hour = next(
                (hour for hour in reversed(sorted_hours) if hour < candidate.hour),
                None,
            )
            if previous_hour is None:
                candidate = datetime.combine(
                    candidate.date() - timedelta(days=1),
                    time(23, 59),
                    tzinfo=candidate.tzinfo,
                )
            else:
                candidate = candidate.replace(
                    hour=previous_hour,
                    minute=sorted_minutes[-1],
                    second=0,
                    microsecond=0,
                )
            continue

        previous_minute = next(
            (
                minute
                for minute in reversed(sorted_minutes)
                if minute <= candidate.minute
            ),
            None,
        )
        if previous_minute is None:
            previous_hour = next(
                (hour for hour in reversed(sorted_hours) if hour < candidate.hour),
                None,
            )
            if previous_hour is None:
                candidate = datetime.combine(
                    candidate.date() - timedelta(days=1),
                    time(23, 59),
                    tzinfo=candidate.tzinfo,
                )
            else:
                candidate = candidate.replace(
                    hour=previous_hour,
                    minute=sorted_minutes[-1],
                    second=0,
                    microsecond=0,
                )
            continue

        matched = candidate.replace(
            minute=previous_minute,
            second=0,
            microsecond=0,
        )
        return matched if matched >= lower_bound else None

    return None


def _iter_scheduled_fire_times(
    schedule: Schedule,
    *,
    last_tick: datetime,
    now: datetime,
) -> Iterator[datetime]:
    zone = _resolve_timezone(schedule)
    start = last_tick.astimezone(zone)
    end = now.astimezone(zone)
    cursor = schedule.cron.next_after(start)
    while cursor is not None and cursor <= end:
        yield cursor.astimezone(timezone.utc)
        cursor = schedule.cron.next_after(cursor)


@runtime_checkable
class ScheduleStore(Protocol):
    """Storage port for immutable schedule definitions."""

    def add(self, schedule: Schedule) -> None: ...

    def get(self, schedule_id: str) -> Schedule | None: ...

    def remove(self, schedule_id: str) -> bool: ...

    def list(self) -> list[Schedule]: ...

    def list_enabled(self) -> list[Schedule]: ...


class InMemoryScheduleStore:
    """Thread-safe in-memory implementation of :class:`ScheduleStore`."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._items: dict[str, Schedule] = {}

    def add(self, schedule: Schedule) -> None:
        if not isinstance(schedule, Schedule):
            raise ValidationError(
                "InMemoryScheduleStore.add expects a Schedule",
                details={"value_type": type(schedule).__name__},
            )
        with self._lock:
            if schedule.schedule_id in self._items:
                raise DuplicateScheduleError(schedule.schedule_id)
            self._items[schedule.schedule_id] = schedule

    def get(self, schedule_id: str) -> Schedule | None:
        with self._lock:
            return self._items.get(schedule_id)

    def remove(self, schedule_id: str) -> bool:
        with self._lock:
            return self._items.pop(schedule_id, None) is not None

    def list(self) -> list[Schedule]:
        with self._lock:
            return sorted(
                self._items.values(),
                key=lambda schedule: schedule.schedule_id,
            )

    def list_enabled(self) -> list[Schedule]:
        with self._lock:
            enabled = [
                schedule for schedule in self._items.values() if schedule.enabled
            ]
        return sorted(enabled, key=lambda schedule: schedule.schedule_id)


class ConcurrencyGuard:
    """Per-schedule concurrency limiter.

    ``acquire`` is non-blocking: it returns ``True`` when a slot was acquired
    and ``False`` when the schedule is already at its ``max_concurrent`` limit.
    ``with guard.acquire_slot(...) as acquired`` (or ``guard.slot(...)``) yields
    the same boolean result and releases the slot on exit when ``acquired`` is
    true. Callers that need to skip work must branch on ``acquired``.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._active: dict[str, int] = {}

    def acquire(self, schedule: Schedule | str, max_concurrent: int | None = None) -> bool:
        """Try to acquire one slot for a schedule without blocking."""

        if isinstance(schedule, Schedule):
            schedule_id = schedule.schedule_id
            limit = schedule.max_concurrent if max_concurrent is None else max_concurrent
        elif isinstance(schedule, str) and schedule.strip():
            schedule_id = schedule
            if max_concurrent is None:
                raise ValidationError(
                    "max_concurrent is required when acquiring by schedule_id",
                    details={"field": "max_concurrent"},
                )
            limit = max_concurrent
        else:
            raise ValidationError(
                "acquire expects a Schedule or non-empty schedule_id",
                details={"value_type": type(schedule).__name__},
            )

        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError(
                "max_concurrent must be a positive integer",
                details={"field": "max_concurrent", "value": repr(limit)},
            )

        with self._lock:
            active = self._active.get(schedule_id, 0)
            if active >= limit:
                return False
            self._active[schedule_id] = active + 1
            return True

    def release(self, schedule: Schedule | str) -> bool:
        """Release one slot for a schedule and return whether a slot existed."""

        schedule_id = _schedule_id(schedule)
        with self._lock:
            active = self._active.get(schedule_id, 0)
            if active <= 0:
                return False
            if active == 1:
                del self._active[schedule_id]
            else:
                self._active[schedule_id] = active - 1
            return True

    def active(self, schedule: Schedule | str) -> int:
        """Return the number of currently acquired slots for a schedule."""

        schedule_id = _schedule_id(schedule)
        with self._lock:
            return self._active.get(schedule_id, 0)

    def available(self, schedule: Schedule | str, max_concurrent: int | None = None) -> bool:
        """Return whether at least one slot can currently be acquired."""

        if isinstance(schedule, Schedule):
            schedule_id = schedule.schedule_id
            limit = schedule.max_concurrent if max_concurrent is None else max_concurrent
        else:
            schedule_id = _schedule_id(schedule)
            if max_concurrent is None:
                raise ValidationError(
                    "max_concurrent is required when checking by schedule_id",
                    details={"field": "max_concurrent"},
                )
            limit = max_concurrent
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError(
                "max_concurrent must be a positive integer",
                details={"field": "max_concurrent", "value": repr(limit)},
            )
        with self._lock:
            return self._active.get(schedule_id, 0) < limit

    @contextmanager
    def acquire_slot(
        self,
        schedule: Schedule | str,
        max_concurrent: int | None = None,
    ) -> Iterator[bool]:
        """Yield whether a slot was acquired and release it on exit."""

        acquired = self.acquire(schedule, max_concurrent)
        try:
            yield acquired
        finally:
            if acquired:
                self.release(schedule)

    def slot(
        self,
        schedule: Schedule | str,
        max_concurrent: int | None = None,
    ) -> AbstractContextManager[bool]:
        """Alias for :meth:`acquire_slot`."""

        return self.acquire_slot(schedule, max_concurrent)


def _schedule_id(schedule: Schedule | str) -> str:
    if isinstance(schedule, Schedule):
        return schedule.schedule_id
    if isinstance(schedule, str) and schedule.strip():
        return schedule
    raise ValidationError(
        "Expected a Schedule or non-empty schedule_id",
        details={"value_type": type(schedule).__name__},
    )


class Scheduler:
    """Cron scheduler that computes due trigger events with misfire handling."""

    def __init__(
        self,
        store: ScheduleStore | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        concurrency_guard: ConcurrencyGuard | None = None,
        max_misfires: int = DEFAULT_MAX_MISFIRES,
    ) -> None:
        if store is not None and not isinstance(store, ScheduleStore):
            if not all(
                callable(getattr(store, method, None))
                for method in ("add", "get", "remove", "list", "list_enabled")
            ):
                raise ValidationError(
                    "Scheduler.store must implement ScheduleStore",
                    details={"value_type": type(store).__name__},
                )
        if clock is not None and not callable(clock):
            raise ValidationError(
                "Scheduler.clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        if (
            isinstance(max_misfires, bool)
            or not isinstance(max_misfires, int)
            or max_misfires < 1
        ):
            raise ValidationError(
                "Scheduler.max_misfires must be a positive integer",
                details={"field": "max_misfires", "value": repr(max_misfires)},
            )
        if concurrency_guard is not None and not isinstance(
            concurrency_guard,
            ConcurrencyGuard,
        ):
            raise ValidationError(
                "Scheduler.concurrency_guard must be a ConcurrencyGuard",
                details={"value_type": type(concurrency_guard).__name__},
            )

        self._store: ScheduleStore = (
            store if store is not None else InMemoryScheduleStore()
        )
        self._lock = RLock()
        self._clock: Callable[[], datetime] = (
            clock if clock is not None else _system_now
        )
        self.concurrency = (
            concurrency_guard
            if concurrency_guard is not None
            else ConcurrencyGuard()
        )
        self.max_misfires = max_misfires

    @property
    def store(self) -> ScheduleStore:
        """Return the underlying schedule store."""

        return self._store

    @property
    def concurrency_guard(self) -> ConcurrencyGuard:
        """Return the concurrency guard used by this scheduler."""

        return self.concurrency

    def register(self, schedule: Schedule) -> Schedule:
        """Register a schedule, rejecting duplicate IDs."""

        if not isinstance(schedule, Schedule):
            raise ValidationError(
                "Scheduler.register expects a Schedule",
                details={"value_type": type(schedule).__name__},
            )
        with self._lock:
            self._store.add(schedule)
        return schedule

    def unregister(self, schedule_id: str) -> bool:
        """Remove a schedule by ID and return whether it existed."""

        with self._lock:
            return self._store.remove(schedule_id)

    def get(self, schedule_id: str) -> Schedule | None:
        """Return a registered schedule by ID, if present."""

        return self._store.get(schedule_id)

    def list_schedules(self, *, enabled_only: bool = False) -> list[Schedule]:
        """Return registered schedules ordered by schedule ID."""

        if enabled_only:
            return self._store.list_enabled()
        return self._store.list()

    def enable(self, schedule_id: str) -> Schedule:
        """Enable a registered schedule."""

        return self._set_enabled(schedule_id, True)

    def disable(self, schedule_id: str) -> Schedule:
        """Disable a registered schedule."""

        return self._set_enabled(schedule_id, False)

    def _set_enabled(self, schedule_id: str, enabled: bool) -> Schedule:
        with self._lock:
            schedule = self._store.get(schedule_id)
            if schedule is None:
                raise ScheduleNotFoundError(schedule_id)
            if schedule.enabled is enabled:
                return schedule
            updated = Schedule(
                schedule_id=schedule.schedule_id,
                workflow_id=schedule.workflow_id,
                cron=schedule.cron,
                timezone=schedule.timezone,
                enabled=enabled,
                misfire_policy=schedule.misfire_policy,
                max_concurrent=schedule.max_concurrent,
            )
            self._replace(schedule_id, updated)
            return updated

    def _replace(self, schedule_id: str, schedule: Schedule) -> None:
        remove = getattr(self._store, "remove", None)
        add = getattr(self._store, "add", None)
        if callable(remove) and callable(add):
            with self._store_lock():
                remove(schedule_id)
                add(schedule)
            return
        raise SchedulingError(
            "ScheduleStore must support atomic enable/disable replacement",
            details={"schedule_id": schedule_id},
        )

    @contextmanager
    def _store_lock(self) -> Iterator[None]:
        lock = getattr(self._store, "_lock", None)
        if lock is None:
            yield
            return
        with lock:
            yield

    def next_fire_times(
        self,
        now: datetime | None = None,
    ) -> dict[str, datetime | None]:
        """Return the next fire time for every enabled schedule.

        Cron expressions are evaluated in each schedule's ``timezone``. The
        returned timestamps are normalized to UTC. If ``now`` is omitted, the
        injected clock is used.
        """

        current = self._now(now)
        result: dict[str, datetime | None] = {}
        for schedule in self._store.list_enabled():
            zone = _resolve_timezone(schedule)
            next_fire = schedule.cron.next_after(current.astimezone(zone))
            result[schedule.schedule_id] = (
                next_fire.astimezone(timezone.utc)
                if next_fire is not None
                else None
            )
        return result

    def due_schedules(
        self,
        now: datetime | None = None,
        last_tick: datetime | None = None,
    ) -> list[TriggerEvent]:
        """Return trigger events due in ``(last_tick, now]``.

        The window is half-open: an occurrence exactly at ``last_tick`` is not
        returned, while an occurrence exactly at ``now`` is. Misfire policies
        are applied when more than one occurrence falls in the window:

        * ``skip``: emit nothing when more than one occurrence was missed.
        * ``fire_once``: emit only the most recent missed occurrence.
        * ``fire_all``: emit missed occurrences in chronological order, capped
          at ``max_misfires`` starting from the oldest missed occurrence.

        Events are ordered by scheduled time, then schedule ID.
        """

        current = self._now(now)
        if last_tick is None:
            window_start = current - timedelta(minutes=1)
        else:
            window_start = _require_aware_datetime(
                last_tick,
                field_name="last_tick",
            )
            if window_start >= current:
                return []

        events: list[TriggerEvent] = []
        for schedule in self._store.list_enabled():
            zone = _resolve_timezone(schedule)
            start = window_start.astimezone(zone)
            end = current.astimezone(zone)
            first = schedule.cron.next_after(start)
            if first is None or first > end:
                continue

            policy = schedule.misfire_policy
            if policy is MisfirePolicy.SKIP:
                second = schedule.cron.next_after(first)
                if second is not None and second <= end:
                    continue
                selected = [first.astimezone(timezone.utc)]
            elif policy is MisfirePolicy.FIRE_ONCE:
                last = _previous_at_or_before(schedule, end)
                if last is None or last <= start:
                    continue
                selected = [last.astimezone(timezone.utc)]
            else:
                selected = []
                for fire_time in _iter_scheduled_fire_times(
                    schedule,
                    last_tick=window_start,
                    now=current,
                ):
                    selected.append(fire_time)
                    if len(selected) >= self.max_misfires:
                        break

            for scheduled_for in selected:
                events.append(
                    TriggerEvent(
                        schedule_id=schedule.schedule_id,
                        workflow_id=schedule.workflow_id,
                        scheduled_for=scheduled_for,
                        fired_at=current,
                        trigger_type=TRIGGER_TYPE_SCHEDULE,
                        idempotency_key=make_trigger_idempotency_key(
                            schedule.schedule_id,
                            scheduled_for,
                        ),
                    )
                )

        events.sort(key=lambda event: (event.scheduled_for, event.schedule_id))
        return events

    def acquire(self, schedule: Schedule | str, max_concurrent: int | None = None) -> bool:
        """Try to acquire a concurrency slot for a schedule."""

        if isinstance(schedule, str) and max_concurrent is None:
            stored = self._store.get(schedule)
            if stored is None:
                raise ScheduleNotFoundError(schedule)
            return self.concurrency.acquire(stored)
        return self.concurrency.acquire(schedule, max_concurrent)

    def release(self, schedule: Schedule | str) -> bool:
        """Release a concurrency slot for a schedule."""

        return self.concurrency.release(schedule)

    def acquire_slot(
        self,
        schedule: Schedule | str,
        max_concurrent: int | None = None,
    ) -> AbstractContextManager[bool]:
        """Return a context manager that acquires and releases a slot."""

        if isinstance(schedule, str) and max_concurrent is None:
            stored = self._store.get(schedule)
            if stored is None:
                raise ScheduleNotFoundError(schedule)
            schedule = stored
        return self.concurrency.acquire_slot(schedule, max_concurrent)

    def _now(self, now: datetime | None) -> datetime:
        value = self._clock() if now is None else now
        return _require_aware_datetime(value, field_name="now")


def _system_now() -> datetime:
    return datetime.now(timezone.utc)


__all__ = [
    "ConcurrencyGuard",
    "DEFAULT_MAX_MISFIRES",
    "DuplicateScheduleError",
    "InMemoryScheduleStore",
    "InvalidTimezoneError",
    "ScheduleNotFoundError",
    "ScheduleStore",
    "Scheduler",
    "TRIGGER_TYPE_SCHEDULE",
    "TriggerEvent",
    "make_trigger_idempotency_key",
]

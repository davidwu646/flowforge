# FlowForge Business Calendars and SLA Tracking

`flowforge.calendar` is the dependency-free business-calendar and SLA package for
FlowForge v0.7. It provides immutable calendars with timezone-aware working-time
arithmetic, a named calendar registry, SLA policies and trackers, incremental
escalation/breach events, and aggregate service statistics. All public symbols
can be imported directly from `flowforge.calendar`.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `primitives.py` | `TimeRange` and shared validation helpers |
| `business.py` | Immutable `BusinessCalendar`, working-time arithmetic, and calendar algebra |
| `registry.py` | `CalendarRegistry`, default registry helpers, and month utilities |
| `sla_models.py` | SLA enums, `SlaPolicy`, state history, and event models |
| `sla.py` | Stateful `SlaTracker` accounting and due-event generation |
| `sla_service.py` | Clock-injected `SlaService` orchestration and `SlaStats` |
| `errors.py` | Calendar/SLA exception hierarchy |
| `__init__.py` | Stable public package exports |

## Building a Business Calendar

`BusinessCalendar(name, timezone_name, *, weekday_hours=None, holidays=None,
exceptional_working_days=None, half_days=None)` is immutable after construction.
`timezone_name` must be a valid IANA timezone such as `"UTC"` or
`"America/New_York"`.

`weekday_hours` contains exactly seven sequences ordered Monday through Sunday.
Each entry is a sequence of naive local `TimeRange(start, end)` values. An empty
sequence closes that weekday; omitted `weekday_hours` closes every day. Ranges are
half-open `[start, end)`, must have `end > start`, and cannot overlap. Overnight
ranges crossing midnight are rejected; use separate entries on consecutive days.

`holidays` is an iterable of `date` values. `exceptional_working_days` and
`half_days` map a date to a sequence of `TimeRange` values. Effective local hours
for a date are resolved in this order:

1. `exceptional_working_days[day]`, when present, overrides both holidays and
   weekday hours.
2. Otherwise a date in `holidays` has no working hours.
3. Otherwise the weekday's configured ranges apply.
4. A non-empty `half_days[day]` entry intersects the effective ranges. An empty
   entry leaves the effective ranges unchanged.

```python
from datetime import date, time
from flowforge.calendar import BusinessCalendar, TimeRange

support = BusinessCalendar(
    "support",
    "America/New_York",
    weekday_hours=[
        (TimeRange(time(9), time(12)), TimeRange(time(13), time(17))),
    ] * 5 + [(), ()],
    holidays={date(2026, 1, 1)},
    exceptional_working_days={date(2026, 1, 3): (TimeRange(time(10), time(14)),)},
    half_days={date(2026, 11, 25): (TimeRange(time(9), time(12)),)},
)
```

All instants accepted by the API must be timezone-aware `datetime` values; naive
datetimes are rejected. Local wall-clock ranges are converted to UTC for each
date, so arithmetic across DST transitions preserves the configured local hours.

## Working-Time Arithmetic

`BusinessCalendar` exposes the following operations:

| Method | Behavior |
| --- | --- |
| `is_business_time(instant)` | Whether the local instant falls in an active half-open range |
| `is_working_day(day)` | Whether a local date has at least one working range |
| `next_business_start(instant)` | First active instant at or after `instant`, or `None` |
| `business_time_between(start, end)` | Signed active business duration between two instants |
| `add_business_time(instant, duration)` | Advance by a non-negative duration of business time |
| `add_business_days(instant, days)` | Advance by a non-negative number of working-day openings |
| `business_days_between(start, end)` | Signed count of business-day openings in `[start, end)` |
| `nth_business_day_of_month(year, month, n)` | `n`-th working date in a month, or `None` |
| `last_business_day_of_month(year, month)` | Last working date in a month, or `None` |
| `working_days_in_month(year, month)` | Immutable tuple of all working dates in a month |
| `merge(other)` / `union(other)` | Union of two calendars with the same timezone |
| `intersection(other)` | Overlapping working time of two same-timezone calendars |

`business_time_between()` returns a negative duration when `end < start`.
`add_business_time()` and `add_business_days()` reject negative amounts; adding
zero returns the original instant unchanged, even outside business hours. Adding
business time from a closed instant begins at the next business start. Adding
business days from a closed instant opens the next working day.

Calendar algebra requires matching timezone names and raises
`CalendarConflictError` otherwise. Merge combines weekday ranges, holidays,
exceptions, and half-days; intersection computes their overlapping effective
hours.

## Registry and Month Helpers

`CalendarRegistry` stores immutable calendars by name. `register(calendar, *,
name=None, replace=False)` uses `calendar.name` when `name` is omitted, rejects
duplicates unless `replace=True`, and returns the calendar. `get(name)` returns a
calendar or raises `CalendarNotFoundError`; `remove(name)` removes and returns
one. `names()` returns sorted names, and `calendars()` returns a shallow copy of
the mapping. `merge()`, `union()`, and `intersection()` combine two registered
calendars by name and register the result.

The process-wide default registry is available through `get_default_registry()`,
`register_default_calendar()`, and `get_default_calendar(name="standard")`.
`add_business_days(instant, days, *, calendar)` is a convenience wrapper around
`calendar.add_business_days()`.

Month utilities accept a `date` and return plain dates:

- `month_start(value)` and `month_end(value)` return the first and last calendar
  day of the month.
- `month_bounds(value)` returns `(month_start(value), month_end(value))`.
- `previous_month_end(value)` and `next_month_end(value)` return the last day of
  the adjacent month.

## SLA Policies

`SlaPolicy(name, response_target, resolution_target, pause_on=...,
escalation_thresholds=...)` is immutable. Targets must be positive
`timedelta` values, and `response_target` cannot exceed `resolution_target`.

Defaults are:

- `DEFAULT_PAUSE_ON = frozenset({"WAITING_APPROVAL", "PAUSED"})`
- `DEFAULT_ESCALATION_THRESHOLDS = (0.5, 0.8, 1.0)`
- `DEFAULT_RISK_THRESHOLD = 0.8`

Escalation thresholds must be finite numbers in `(0, 1]`; they are deduplicated
and sorted. `threshold_duration(threshold)` multiplies `resolution_target` by a
threshold. `risk_threshold` is the highest configured threshold below `1.0`, or
`0.8` when none exists.

## SLA Trackers

`SlaTracker(ticket_id, policy, calendar, *, started_at=None)` tracks one ticket.
Supply `started_at` to start immediately, or call `start(at)` once. Lifecycle
operations require monotonically non-decreasing aware timestamps and raise
`SlaStateError` for invalid transitions or repeated starts, responses, pauses,
resumes, or resolutions.

- `pause(at, reason=None)` freezes active business time.
- `resume(at, state="IN_PROGRESS", reason=None)` restarts active time.
- `transition(state, at, reason=None)` pauses when `state` is in
  `policy.pause_on`, resumes when leaving a pause state, and records every state
  change in `state_history` as `SlaStateEntry` values.
- `record_response(at)` freezes the first-response timestamp once.
- `resolve(at)` closes the ticket and automatically records a missing response at
  the resolution timestamp.

Accounting methods are:

- `elapsed_business_time(now)` / `elapsed_wall_time(now)` return active business
  time and absolute wall time, respectively.
- `response_elapsed(now)` / `response_remaining(now)` measure the response target.
- `remaining(now)` returns remaining resolution business time, clamped at zero.
- `status(now)` returns `SlaStatus.ON_TRACK`, `AT_RISK`, `BREACHED`, or `MET`.
  Open tickets are at risk at the policy's `risk_threshold`; resolved tickets are
  `MET` only when both response and resolution targets were met.
- `breach_prediction(now, target=SlaTarget.RESOLUTION)` predicts the breach time,
  or returns `None` when the ticket is paused, resolved, or the response has
  already been recorded for a response target.
- `resolution_business_time()` returns response-to-resolution active business
  time, capped at the resolution target.

`due_events(now)` returns a tuple of newly due `SlaEvent` values and remembers
them so each escalation threshold and breach is emitted only once. Events include
response breaches, resolution escalation milestones, and resolution breaches.
Events are ordered by due time, event type, target, and threshold.

## SLA Service and Statistics

`SlaService(calendar, *, clock=None)` manages named trackers with a shared
calendar and optional clock (`now()` or callable). `start_ticket(ticket_id,
policy, now=None)` creates and starts a tracker, rejecting duplicate IDs with
`SlaConflictError`. The service provides `get()`, `remove()`, `snapshot()`,
`pause()`, `resume()`, `transition()`, `record_response()`, and `resolve()`.
Methods accepting `at` or `now` use the injected clock when omitted.

`scan_due(now=None)` scans all tickets and returns newly due events in
deterministic order without duplicating previously emitted events.
`stats(now=None)` returns `SlaStats` with total, open, resolved, paused, met,
at-risk, on-track, and breached counts, `breach_rate`, and the median
response-to-resolution business time (or `None` when no tickets are resolved).

## Complete Example

```python
from datetime import datetime, time, timedelta, timezone
from flowforge.calendar import (
    BusinessCalendar,
    SlaEventType,
    SlaPolicy,
    SlaService,
    TimeRange,
)

calendar = BusinessCalendar(
    "support",
    "UTC",
    weekday_hours=[(TimeRange(time(9), time(17)),)] * 5 + [(), ()],
)
service = SlaService(calendar)
policy = SlaPolicy(
    "support-sla",
    response_target=timedelta(hours=1),
    resolution_target=timedelta(hours=4),
)

service.start_ticket(
    "T-1",
    policy,
    now=datetime(2026, 1, 5, 10, tzinfo=timezone.utc),
)
service.transition(
    "T-1", "WAITING_APPROVAL", datetime(2026, 1, 5, 10, 30, tzinfo=timezone.utc)
)
service.resume("T-1", datetime(2026, 1, 5, 11, 0, tzinfo=timezone.utc))
service.record_response("T-1", datetime(2026, 1, 5, 11, 30, tzinfo=timezone.utc))

events = service.scan_due(datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc))
assert any(event.event_type is SlaEventType.BREACH for event in events)
print(service.stats(datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)))
```

## Errors

Calendar errors inherit from `FlowForgeError`: `CalendarError`,
`CalendarValidationError`, `CalendarConflictError`, and `CalendarNotFoundError`.
SLA errors inherit from `FlowForgeError` separately: `SlaError`,
`SlaValidationError`, `SlaConflictError`, `SlaStateError`, and `SlaNotFoundError`.

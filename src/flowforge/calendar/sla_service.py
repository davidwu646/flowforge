"""SLA service orchestration, due-event scanning, and aggregate statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from flowforge.calendar.business import BusinessCalendar
from flowforge.calendar.errors import (
    SlaConflictError,
    SlaNotFoundError,
    SlaStateError,
)
from flowforge.calendar.sla import SlaTracker
from flowforge.calendar.sla_models import (
    SlaEvent,
    SlaPolicy,
    SlaStatus,
    _utc,
    _validate_aware_datetime,
    _validate_name,
    event_type_rank,
    target_rank,
)


@dataclass(frozen=True, slots=True)
class SlaStats:
    """Immutable aggregate statistics for a collection of SLA trackers."""

    total: int
    open: int
    resolved: int
    paused: int
    met: int
    at_risk: int
    on_track: int
    breached: int
    breach_rate: float
    median_resolution_business_time: timedelta | None


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class SlaService:
    """Manage SLA trackers keyed by ticket identifier."""

    def __init__(
        self,
        calendar: BusinessCalendar,
        *,
        clock: object | None = None,
    ) -> None:
        if not isinstance(calendar, BusinessCalendar):
            raise TypeError("calendar must be a BusinessCalendar")
        if clock is None:
            resolved_clock: object = _SystemClock()
        else:
            if not callable(getattr(clock, "now", None)):
                raise TypeError("clock must provide a callable now() method")
            resolved_clock = clock
        self._calendar = calendar
        self._clock = resolved_clock
        self._trackers: dict[str, SlaTracker] = {}

    @property
    def calendar(self) -> BusinessCalendar:
        """Return the calendar used for newly started trackers."""

        return self._calendar

    def _now(self) -> datetime:
        value = self._clock.now()  # type: ignore[attr-defined]
        return _validate_aware_datetime(value, field="clock.now()")

    def _resolve_now(self, now: datetime | None) -> datetime:
        if now is None:
            return self._now()
        return _validate_aware_datetime(now, field="now")

    def start_ticket(
        self,
        ticket_id: str,
        policy: SlaPolicy,
        *,
        now: datetime | None = None,
    ) -> SlaTracker:
        """Create and start a tracker for ``ticket_id``."""

        if not isinstance(policy, SlaPolicy):
            raise TypeError("policy must be an SlaPolicy")
        validated_ticket = _validate_name(ticket_id, kind="ticket id")
        if validated_ticket in self._trackers:
            raise SlaConflictError(
                f"SLA ticket {validated_ticket!r} already exists",
                ticket_id=validated_ticket,
            )
        start_at = self._resolve_now(now)
        tracker = SlaTracker(
            validated_ticket,
            policy,
            self._calendar,
            started_at=start_at,
        )
        self._trackers[validated_ticket] = tracker
        return tracker

    def get(self, ticket_id: str) -> SlaTracker:
        """Return a tracked ticket or raise :class:`SlaNotFoundError`."""

        validated_ticket = _validate_name(ticket_id, kind="ticket id")
        try:
            return self._trackers[validated_ticket]
        except KeyError as exc:
            raise SlaNotFoundError(validated_ticket) from exc

    def remove(self, ticket_id: str) -> SlaTracker:
        """Remove and return a tracked ticket."""

        validated_ticket = _validate_name(ticket_id, kind="ticket id")
        try:
            return self._trackers.pop(validated_ticket)
        except KeyError as exc:
            raise SlaNotFoundError(validated_ticket) from exc

    def snapshot(self) -> tuple[SlaTracker, ...]:
        """Return trackers sorted by ticket identifier as an immutable tuple."""

        return tuple(self._trackers[key] for key in sorted(self._trackers))

    def pause(
        self,
        ticket_id: str,
        at: datetime | None = None,
        *,
        reason: str | None = None,
    ) -> SlaTracker:
        """Pause a ticket using ``at`` or the injected clock."""

        return self.get(ticket_id).pause(
            self._resolve_now(at), reason=reason
        )

    def resume(
        self,
        ticket_id: str,
        at: datetime | None = None,
        *,
        state: str = "IN_PROGRESS",
        reason: str | None = None,
    ) -> SlaTracker:
        """Resume a paused ticket using ``at`` or the injected clock."""

        return self.get(ticket_id).resume(
            self._resolve_now(at), state=state, reason=reason
        )

    def transition(
        self,
        ticket_id: str,
        state: str,
        at: datetime | None = None,
        *,
        reason: str | None = None,
    ) -> SlaTracker:
        """Transition a ticket state using ``at`` or the injected clock."""

        return self.get(ticket_id).transition(
            state, self._resolve_now(at), reason=reason
        )

    def record_response(
        self,
        ticket_id: str,
        at: datetime | None = None,
    ) -> SlaTracker:
        """Record a ticket's first response using ``at`` or the clock."""

        return self.get(ticket_id).record_response(self._resolve_now(at))

    def resolve(
        self,
        ticket_id: str,
        at: datetime | None = None,
    ) -> SlaTracker:
        """Resolve a ticket using ``at`` or the injected clock."""

        return self.get(ticket_id).resolve(self._resolve_now(at))

    def scan_due(self, now: datetime | None = None) -> tuple[SlaEvent, ...]:
        """Scan every tracker and return newly due events in deterministic order."""

        scan_time = self._resolve_now(now)
        events: list[SlaEvent] = []
        for tracker in self.snapshot():
            events.extend(tracker.due_events(scan_time))
        events.sort(
            key=lambda event: (
                _utc(event.due_at),
                event.ticket_id,
                event_type_rank(event.event_type),
                target_rank(event.target),
                event.threshold if event.threshold is not None else 0.0,
            )
        )
        return tuple(events)

    def stats(self, now: datetime | None = None) -> SlaStats:
        """Return aggregate counts, breach rate, and median resolution time."""

        stats_now = self._resolve_now(now)
        total = len(self._trackers)
        open_count = 0
        resolved_count = 0
        paused_count = 0
        met_count = 0
        at_risk_count = 0
        on_track_count = 0
        breached_count = 0
        resolution_times: list[timedelta] = []

        for tracker in self.snapshot():
            resolved = tracker.is_resolved
            if resolved:
                resolved_count += 1
                resolution_times.append(tracker.resolution_business_time())
                overall_status = tracker.status()
                response_missed = (
                    tracker.response_elapsed() > tracker.policy.response_target
                )
            else:
                open_count += 1
                try:
                    overall_status = tracker.status(stats_now)
                except SlaStateError:
                    overall_status = tracker.status()
                try:
                    response_missed = tracker._response_breached(stats_now)
                except SlaStateError:
                    response_missed = tracker._response_breached()
            if tracker.is_paused:
                paused_count += 1

            if overall_status is SlaStatus.MET:
                met_count += 1
            elif overall_status is SlaStatus.BREACHED or response_missed:
                breached_count += 1
            elif overall_status is SlaStatus.AT_RISK:
                at_risk_count += 1
            else:
                on_track_count += 1

        breach_rate = breached_count / total if total else 0.0
        median_resolution: timedelta | None
        if not resolution_times:
            median_resolution = None
        else:
            ordered = sorted(resolution_times)
            midpoint = len(ordered) // 2
            if len(ordered) % 2:
                median_resolution = ordered[midpoint]
            else:
                median_resolution = (ordered[midpoint - 1] + ordered[midpoint]) / 2

        return SlaStats(
            total=total,
            open=open_count,
            resolved=resolved_count,
            paused=paused_count,
            met=met_count,
            at_risk=at_risk_count,
            on_track=on_track_count,
            breached=breached_count,
            breach_rate=breach_rate,
            median_resolution_business_time=median_resolution,
        )


__all__ = ["SlaService", "SlaStats"]

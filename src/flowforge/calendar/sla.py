"""SLA tracker accounting, predictions, and due-event emission."""

from __future__ import annotations

from datetime import datetime, timedelta

from flowforge.calendar.business import BusinessCalendar
from flowforge.calendar.errors import SlaStateError, SlaValidationError
from flowforge.calendar.sla_models import (
    DEFAULT_ESCALATION_THRESHOLDS,
    DEFAULT_PAUSE_ON,
    DEFAULT_RISK_THRESHOLD,
    SlaEvent,
    SlaEventType,
    SlaPolicy,
    SlaStateEntry,
    SlaStatus,
    SlaTarget,
    _utc,
    _validate_aware_datetime,
    _validate_name,
    event_type_rank,
    target_rank,
)


class SlaTracker:
    """Track business-time SLA clocks for one ticket."""

    def __init__(
        self,
        ticket_id: str,
        policy: SlaPolicy,
        calendar: BusinessCalendar,
        *,
        started_at: datetime | None = None,
    ) -> None:
        if not isinstance(policy, SlaPolicy):
            raise TypeError("policy must be an SlaPolicy")
        if not isinstance(calendar, BusinessCalendar):
            raise TypeError("calendar must be a BusinessCalendar")
        self._ticket_id = _validate_name(ticket_id, kind="ticket id")
        self._policy = policy
        self._calendar = calendar
        self._started_at: datetime | None = None
        self._response_at: datetime | None = None
        self._resolved_at: datetime | None = None
        self._current_state: str | None = None
        self._paused = False
        self._paused_at: datetime | None = None
        self._active_segments: list[tuple[datetime, datetime | None]] = []
        self._state_history: list[SlaStateEntry] = []
        self._last_time: datetime | None = None
        self._emitted_events: set[tuple[SlaEventType, SlaTarget, float | None]] = set()
        if started_at is not None:
            self.start(started_at)

    @property
    def ticket_id(self) -> str:
        """Return the tracked ticket identifier."""

        return self._ticket_id

    @property
    def policy(self) -> SlaPolicy:
        """Return the immutable SLA policy."""

        return self._policy

    @property
    def calendar(self) -> BusinessCalendar:
        """Return the business calendar used by this tracker."""

        return self._calendar

    @property
    def started_at(self) -> datetime | None:
        """Return the start instant, or ``None`` before :meth:`start`."""

        return self._started_at

    @property
    def response_at(self) -> datetime | None:
        """Return the first-response instant, if recorded."""

        return self._response_at

    @property
    def resolved_at(self) -> datetime | None:
        """Return the resolution instant, if resolved."""

        return self._resolved_at

    @property
    def is_started(self) -> bool:
        """Return whether the tracker has been started."""

        return self._started_at is not None

    @property
    def is_paused(self) -> bool:
        """Return whether the active SLA clock is paused."""

        return self._paused

    @property
    def is_resolved(self) -> bool:
        """Return whether the ticket has been resolved."""

        return self._resolved_at is not None

    @property
    def current_state(self) -> str | None:
        """Return the current lifecycle state label."""

        return self._current_state

    @property
    def state_history(self) -> tuple[SlaStateEntry, ...]:
        """Return immutable state transition history."""

        return tuple(self._state_history)

    def _require_started(self) -> datetime:
        if self._started_at is None:
            raise SlaStateError("SLA tracker has not been started")
        return self._started_at

    def _check_monotonic(self, instant: datetime, *, operation: str) -> None:
        if self._last_time is not None and _utc(instant) < _utc(self._last_time):
            raise SlaStateError(
                f"Cannot {operation} at a time before the previous operation",
                details={
                    "operation": operation,
                    "instant": instant.isoformat(),
                    "last_time": self._last_time.isoformat(),
                },
            )

    def _resolve_query_time(self, now: datetime | None) -> datetime:
        self._require_started()
        if now is None:
            if self._resolved_at is not None:
                return self._resolved_at
            if self._paused and self._paused_at is not None:
                return self._paused_at
            assert self._last_time is not None
            return self._last_time
        validated = _validate_aware_datetime(now, field="now")
        self._check_monotonic(validated, operation="query")
        return validated

    def _close_active_segment(self, at: datetime) -> None:
        if self._active_segments and self._active_segments[-1][1] is None:
            start, _ = self._active_segments[-1]
            if _utc(at) >= _utc(start):
                self._active_segments[-1] = (start, at)

    def _elapsed_business_to(self, target: datetime) -> timedelta:
        target_utc = _utc(target)
        total = timedelta()
        for segment_start, segment_end in self._active_segments:
            if target_utc <= _utc(segment_start):
                continue
            if segment_end is None or target_utc < _utc(segment_end):
                end = target
            else:
                end = segment_end
            if _utc(end) > _utc(segment_start):
                total += self._calendar.business_time_between(segment_start, end)
        return total

    def _time_when_elapsed_reached(
        self, needed: timedelta, horizon: datetime
    ) -> datetime | None:
        if needed <= timedelta(0):
            return self._started_at
        remaining = needed
        horizon_utc = _utc(horizon)
        for segment_start, segment_end in self._active_segments:
            start_utc = _utc(segment_start)
            if start_utc >= horizon_utc:
                break
            if segment_end is None or _utc(segment_end) > horizon_utc:
                end = horizon
            else:
                end = segment_end
            if _utc(end) <= start_utc:
                continue
            segment_elapsed = self._calendar.business_time_between(segment_start, end)
            if segment_elapsed >= remaining:
                return self._calendar.add_business_time(segment_start, remaining)
            remaining -= segment_elapsed
        return None

    def start(self, at: datetime) -> SlaTracker:
        """Start the ticket clock at an aware instant."""

        if self._started_at is not None:
            raise SlaStateError("SLA tracker has already been started")
        instant = _validate_aware_datetime(at, field="at")
        self._started_at = instant
        self._last_time = instant
        self._active_segments = [(instant, None)]
        self._current_state = "OPEN"
        self._paused = False
        self._paused_at = None
        self._state_history = [SlaStateEntry("OPEN", instant, False)]
        return self

    def pause(self, at: datetime, *, reason: str | None = None) -> SlaTracker:
        """Pause active SLA time from ``at`` onward."""

        self._require_started()
        if self._resolved_at is not None:
            raise SlaStateError("Cannot pause a resolved SLA tracker")
        if self._paused:
            raise SlaStateError("SLA tracker is already paused")
        instant = _validate_aware_datetime(at, field="at")
        self._check_monotonic(instant, operation="pause")
        self._close_active_segment(instant)
        self._paused = True
        self._paused_at = instant
        self._current_state = "PAUSED"
        self._state_history.append(SlaStateEntry("PAUSED", instant, True, reason))
        self._last_time = instant
        return self

    def resume(
        self,
        at: datetime,
        *,
        state: str = "IN_PROGRESS",
        reason: str | None = None,
    ) -> SlaTracker:
        """Resume active SLA time at ``at``."""

        self._require_started()
        if self._resolved_at is not None:
            raise SlaStateError("Cannot resume a resolved SLA tracker")
        validated_state = _validate_name(state, kind="state")
        if not self._paused:
            raise SlaStateError("SLA tracker is not paused")
        instant = _validate_aware_datetime(at, field="at")
        self._check_monotonic(instant, operation="resume")
        self._active_segments.append((instant, None))
        self._paused = False
        self._paused_at = None
        self._current_state = validated_state
        self._state_history.append(
            SlaStateEntry(validated_state, instant, False, reason)
        )
        self._last_time = instant
        return self

    def transition(
        self,
        state: str,
        at: datetime,
        *,
        reason: str | None = None,
    ) -> SlaTracker:
        """Transition state, pausing or resuming according to the policy."""

        self._require_started()
        validated_state = _validate_name(state, kind="state")
        if self._resolved_at is not None:
            raise SlaStateError("Cannot transition a resolved SLA tracker")
        instant = _validate_aware_datetime(at, field="at")
        self._check_monotonic(instant, operation="transition")
        should_pause = validated_state in self._policy.pause_on
        if should_pause and not self._paused:
            self._close_active_segment(instant)
            self._paused = True
            self._paused_at = instant
        elif not should_pause and self._paused:
            self._active_segments.append((instant, None))
            self._paused = False
            self._paused_at = None
        self._current_state = validated_state
        self._state_history.append(
            SlaStateEntry(validated_state, instant, should_pause, reason)
        )
        self._last_time = instant
        return self

    def record_response(self, at: datetime) -> SlaTracker:
        """Freeze first-response elapsed business time at ``at``."""

        self._require_started()
        if self._resolved_at is not None:
            raise SlaStateError("Cannot record a response for a resolved tracker")
        if self._response_at is not None:
            raise SlaStateError("SLA response has already been recorded")
        instant = _validate_aware_datetime(at, field="at")
        self._check_monotonic(instant, operation="record_response")
        self._response_at = instant
        self._last_time = instant
        return self

    def resolve(self, at: datetime) -> SlaTracker:
        """Resolve the ticket, auto-recording a missing response at ``at``."""

        self._require_started()
        if self._resolved_at is not None:
            raise SlaStateError("SLA tracker is already resolved")
        instant = _validate_aware_datetime(at, field="at")
        self._check_monotonic(instant, operation="resolve")
        if self._response_at is None:
            self._response_at = instant
        self._close_active_segment(instant)
        self._resolved_at = instant
        self._paused = False
        self._paused_at = None
        self._last_time = instant
        return self

    def elapsed_business_time(self, now: datetime | None = None) -> timedelta:
        """Return accumulated active business time up to ``now``."""

        target = self._resolve_query_time(now)
        return self._elapsed_business_to(target)

    def elapsed_wall_time(self, now: datetime | None = None) -> timedelta:
        """Return elapsed absolute wall time including pauses and closed hours."""

        self._require_started()
        target = self._resolve_query_time(now)
        if self._resolved_at is not None and _utc(target) > _utc(self._resolved_at):
            target = self._resolved_at
        assert self._started_at is not None
        return _utc(target) - _utc(self._started_at)

    def response_elapsed(self, now: datetime | None = None) -> timedelta:
        """Return active business time to first response (or to ``now``)."""

        self._require_started()
        if self._response_at is not None:
            return self._elapsed_business_to(self._response_at)
        target = self._resolve_query_time(now)
        return self._elapsed_business_to(target)

    def response_remaining(self, now: datetime | None = None) -> timedelta:
        """Return remaining response time, clamped at zero."""

        remaining = self._policy.response_target - self.response_elapsed(now)
        return remaining if remaining > timedelta(0) else timedelta(0)

    def remaining(self, now: datetime | None = None) -> timedelta:
        """Return remaining resolution time, clamped at zero."""

        remaining = self._policy.resolution_target - self.elapsed_business_time(now)
        return remaining if remaining > timedelta(0) else timedelta(0)

    def _response_breached(self, now: datetime | None = None) -> bool:
        self._require_started()
        if self._response_at is not None:
            return self._elapsed_business_to(self._response_at) > self._policy.response_target
        target = self._resolve_query_time(now)
        return (
            self._elapsed_business_to(target) >= self._policy.response_target
        )

    def status(self, now: datetime | None = None) -> SlaStatus:
        """Return overall SLA health at ``now``."""

        self._require_started()
        if self._resolved_at is not None:
            response_elapsed = self._elapsed_business_to(
                self._response_at or self._resolved_at
            )
            resolution_elapsed = self._elapsed_business_to(self._resolved_at)
            if (
                response_elapsed <= self._policy.response_target
                and resolution_elapsed <= self._policy.resolution_target
            ):
                return SlaStatus.MET
            return SlaStatus.BREACHED
        elapsed = self.elapsed_business_time(now)
        if elapsed >= self._policy.resolution_target:
            return SlaStatus.BREACHED
        risk_boundary = self._policy.resolution_target * self._policy.risk_threshold
        if elapsed >= risk_boundary:
            return SlaStatus.AT_RISK
        return SlaStatus.ON_TRACK

    def breach_prediction(
        self,
        now: datetime | None = None,
        *,
        target: SlaTarget = SlaTarget.RESOLUTION,
    ) -> datetime | None:
        """Predict when a response or resolution target will be breached."""

        self._require_started()
        if not isinstance(target, SlaTarget):
            raise SlaValidationError(
                "target must be an SlaTarget",
                details={"field": "target", "value": repr(target)},
            )
        if self._resolved_at is not None or self._paused:
            return None
        query_time = self._resolve_query_time(now)
        if target is SlaTarget.RESPONSE:
            if self._response_at is not None:
                return None
            duration = self._policy.response_target
        else:
            duration = self._policy.resolution_target
        elapsed = self._elapsed_business_to(query_time)
        if elapsed >= duration:
            breach_time = self._time_when_elapsed_reached(duration, query_time)
            return (
                breach_time.astimezone(query_time.tzinfo)
                if breach_time is not None
                else None
            )
        predicted = self._calendar.add_business_time(query_time, duration - elapsed)
        return predicted.astimezone(query_time.tzinfo)

    def due_events(self, now: datetime | None = None) -> tuple[SlaEvent, ...]:
        """Return newly due events once, ordered by due time and type."""

        self._require_started()
        scan_time = self._resolve_query_time(now)
        assert self._started_at is not None
        candidates: list[SlaEvent] = []

        def add_event(
            event_type: SlaEventType,
            target: SlaTarget,
            due_at: datetime | None,
            threshold: float | None = None,
        ) -> None:
            if due_at is None:
                return
            key = (event_type, target, threshold)
            if key in self._emitted_events:
                return
            normalized_due = due_at.astimezone(self._started_at.tzinfo)  # type: ignore[union-attr]
            candidates.append(
                SlaEvent(
                    ticket_id=self._ticket_id,
                    event_type=event_type,
                    target=target,
                    due_at=normalized_due,
                    threshold=threshold,
                )
            )

        if self._response_breached(scan_time):
            response_due = self._time_when_elapsed_reached(
                self._policy.response_target, scan_time
            )
            add_event(SlaEventType.BREACH, SlaTarget.RESPONSE, response_due)

        for threshold in self._policy.escalation_thresholds:
            needed = self._policy.threshold_duration(threshold)
            escalation_due = self._time_when_elapsed_reached(needed, scan_time)
            add_event(
                SlaEventType.ESCALATION,
                SlaTarget.RESOLUTION,
                escalation_due,
                threshold,
            )

        resolution_due = self._time_when_elapsed_reached(
            self._policy.resolution_target, scan_time
        )
        if resolution_due is not None:
            if self._resolved_at is None:
                include_resolution_breach = True
            else:
                include_resolution_breach = _utc(self._resolved_at) > _utc(
                    resolution_due
                )
            if include_resolution_breach:
                add_event(
                    SlaEventType.BREACH,
                    SlaTarget.RESOLUTION,
                    resolution_due,
                )

        candidates.sort(
            key=lambda event: (
                _utc(event.due_at),
                event_type_rank(event.event_type),
                target_rank(event.target),
                event.threshold if event.threshold is not None else 0.0,
            )
        )
        for event in candidates:
            self._emitted_events.add(
                (event.event_type, event.target, event.threshold)
            )
        return tuple(candidates)

    def resolution_business_time(self) -> timedelta:
        """Return response-to-resolution business time bounded by the target."""

        self._require_started()
        if self._resolved_at is None or self._response_at is None:
            return timedelta(0)
        window_start = _utc(self._response_at)
        window_end = _utc(self._resolved_at)
        total = timedelta()
        for segment_start, segment_end in self._active_segments:
            if segment_end is None:
                continue
            overlap_start = max(_utc(segment_start), window_start)
            overlap_end = min(_utc(segment_end), window_end)
            if overlap_end > overlap_start:
                total += self._calendar.business_time_between(
                    overlap_start, overlap_end
                )
        if total > self._policy.resolution_target:
            return self._policy.resolution_target
        return total


__all__ = [
    "DEFAULT_ESCALATION_THRESHOLDS",
    "DEFAULT_PAUSE_ON",
    "DEFAULT_RISK_THRESHOLD",
    "SlaEvent",
    "SlaEventType",
    "SlaPolicy",
    "SlaStateEntry",
    "SlaStatus",
    "SlaTarget",
    "SlaTracker",
    "event_type_rank",
    "target_rank",
]

"""SLA policy models, enums, events, and validation helpers."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from numbers import Real

from flowforge.calendar.errors import SlaValidationError


DEFAULT_PAUSE_ON: frozenset[str] = frozenset({"WAITING_APPROVAL", "PAUSED"})
DEFAULT_ESCALATION_THRESHOLDS: tuple[float, ...] = (0.5, 0.8, 1.0)
DEFAULT_RISK_THRESHOLD: float = 0.8


class SlaStatus(StrEnum):
    """Overall SLA health for a tracked ticket."""

    ON_TRACK = "ON_TRACK"
    AT_RISK = "AT_RISK"
    BREACHED = "BREACHED"
    MET = "MET"


class SlaTarget(StrEnum):
    """SLA commitment targeted by a prediction or event."""

    RESPONSE = "RESPONSE"
    RESOLUTION = "RESOLUTION"


class SlaEventType(StrEnum):
    """Kind of due SLA event emitted by a tracker."""

    ESCALATION = "ESCALATION"
    BREACH = "BREACH"


def event_type_rank(event_type: SlaEventType) -> int:
    """Return deterministic ordering rank for event types at equal due time."""

    return 0 if event_type is SlaEventType.ESCALATION else 1


def target_rank(target: SlaTarget) -> int:
    """Return deterministic ordering rank for response and resolution targets."""

    return 0 if target is SlaTarget.RESPONSE else 1


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _validate_name(value: object, *, kind: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise SlaValidationError(
            f"{kind} must be a non-empty single-line string",
            details={"field": kind, "value": repr(value)},
        )
    return value


def _validate_aware_datetime(value: object, *, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise SlaValidationError(
            f"{field} must be a timezone-aware datetime",
            details={"field": field, "value": repr(value)},
        )
    try:
        offset = value.utcoffset()
    except Exception as exc:  # pragma: no cover - defensive against custom tzinfo
        raise SlaValidationError(
            f"{field} has an invalid timezone offset",
            details={"field": field},
        ) from exc
    if offset is None:
        raise SlaValidationError(
            f"{field} must have a concrete UTC offset",
            details={"field": field, "value": repr(value)},
        )
    return value


def _validate_duration(value: object, *, field: str) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SlaValidationError(
            f"{field} must be a positive timedelta",
            details={"field": field, "value": repr(value)},
        )
    return value


def _validate_threshold_value(value: object, *, field: str = "threshold") -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise SlaValidationError(
            f"{field} must be a finite number in (0, 1]",
            details={"field": field, "value": repr(value)},
        )
    converted = float(value)
    if not math.isfinite(converted) or not (0.0 < converted <= 1.0):
        raise SlaValidationError(
            f"{field} must be a finite number in (0, 1]",
            details={"field": field, "value": repr(value)},
        )
    return converted


def _validate_thresholds(value: object) -> tuple[float, ...]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise SlaValidationError(
            "escalation_thresholds must be an iterable of numbers in (0, 1]",
            details={"field": "escalation_thresholds", "value": repr(value)},
        )
    normalized = {
        _validate_threshold_value(item, field="escalation threshold")
        for item in value
    }
    return tuple(sorted(normalized))


def _validate_pause_states(value: object) -> frozenset[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise SlaValidationError(
            "pause_on must be an iterable of state names",
            details={"field": "pause_on", "value": repr(value)},
        )
    states: set[str] = set()
    for item in value:
        states.add(_validate_name(item, kind="pause state"))
    return frozenset(states)


@dataclass(frozen=True, slots=True)
class SlaPolicy:
    """Immutable response/resolution targets, pause states, and escalations."""

    name: str
    response_target: timedelta
    resolution_target: timedelta
    pause_on: frozenset[str] = DEFAULT_PAUSE_ON
    escalation_thresholds: tuple[float, ...] = DEFAULT_ESCALATION_THRESHOLDS

    def __post_init__(self) -> None:
        _validate_name(self.name, kind="policy name")
        response_target = _validate_duration(
            self.response_target, field="response_target"
        )
        resolution_target = _validate_duration(
            self.resolution_target, field="resolution_target"
        )
        if response_target > resolution_target:
            raise SlaValidationError(
                "response_target cannot exceed resolution_target",
                details={
                    "response_target": str(response_target),
                    "resolution_target": str(resolution_target),
                },
            )
        object.__setattr__(self, "pause_on", _validate_pause_states(self.pause_on))
        object.__setattr__(
            self,
            "escalation_thresholds",
            _validate_thresholds(self.escalation_thresholds),
        )

    def threshold_duration(self, threshold: float) -> timedelta:
        """Return the resolution duration corresponding to ``threshold``."""

        validated = _validate_threshold_value(threshold)
        return self.resolution_target * validated

    @property
    def risk_threshold(self) -> float:
        """Return the highest escalation threshold below 1.0, or 0.8."""

        candidates = [item for item in self.escalation_thresholds if item < 1.0]
        return max(candidates) if candidates else DEFAULT_RISK_THRESHOLD


@dataclass(frozen=True, slots=True)
class SlaStateEntry:
    """Immutable snapshot of a state transition or pause/resume operation."""

    state: str
    at: datetime
    paused: bool
    reason: str | None = None

    @property
    def timestamp(self) -> datetime:
        """Alias for :attr:`at`."""

        return self.at


@dataclass(frozen=True, slots=True)
class SlaEvent:
    """Immutable event emitted once when an SLA milestone becomes due."""

    ticket_id: str
    event_type: SlaEventType
    target: SlaTarget
    due_at: datetime
    threshold: float | None = None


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
    "_utc",
    "_validate_aware_datetime",
    "_validate_duration",
    "_validate_name",
    "_validate_pause_states",
    "_validate_threshold_value",
    "_validate_thresholds",
    "event_type_rank",
    "target_rank",
]

"""Structured errors for FlowForge business calendars and SLA tracking."""

from __future__ import annotations

from flowforge.domain.errors import FlowForgeError, ValidationError


class CalendarError(FlowForgeError):
    """Base class for business calendar and calendar registry failures."""

    code = "CALENDAR_ERROR"


class CalendarValidationError(ValidationError, CalendarError):
    """Raised when a calendar definition, helper input, or datetime is invalid."""

    code = "CALENDAR_VALIDATION_ERROR"


class CalendarConflictError(CalendarError):
    """Raised when calendar names, timezones, or definitions conflict."""

    code = "CALENDAR_CONFLICT"

    def __init__(self, message: str, *, name: str | None = None) -> None:
        self.name = name
        details = {"name": name} if name is not None else None
        super().__init__(message, details=details)


class CalendarNotFoundError(CalendarError):
    """Raised when a named calendar is not present in a registry."""

    code = "CALENDAR_NOT_FOUND"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(
            f"Calendar {name!r} was not found",
            details={"name": name},
        )


class SlaError(FlowForgeError):
    """Base class for SLA policy, tracker, and service failures."""

    code = "SLA_ERROR"


class SlaValidationError(ValidationError, SlaError):
    """Raised when an SLA policy, tracker input, or operation value is invalid."""

    code = "SLA_VALIDATION_ERROR"


class SlaConflictError(SlaError):
    """Raised when an SLA ticket conflicts with an existing tracker."""

    code = "SLA_CONFLICT"

    def __init__(self, message: str, *, ticket_id: str | None = None) -> None:
        self.ticket_id = ticket_id
        details = {"ticket_id": ticket_id} if ticket_id is not None else None
        super().__init__(message, details=details)


class SlaStateError(SlaError):
    """Raised when an SLA tracker operation is invalid for its current state."""

    code = "SLA_INVALID_STATE"


class SlaNotFoundError(SlaError):
    """Raised when an SLA tracker cannot be found."""

    code = "SLA_NOT_FOUND"

    def __init__(self, ticket_id: str) -> None:
        self.ticket_id = ticket_id
        super().__init__(
            f"SLA ticket {ticket_id!r} was not found",
            details={"ticket_id": ticket_id},
        )


__all__ = [
    "CalendarConflictError",
    "CalendarError",
    "CalendarNotFoundError",
    "CalendarValidationError",
    "SlaConflictError",
    "SlaError",
    "SlaNotFoundError",
    "SlaStateError",
    "SlaValidationError",
]

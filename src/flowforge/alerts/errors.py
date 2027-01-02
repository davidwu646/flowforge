"""Structured errors for FlowForge alert lifecycle management."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class AlertsError(FlowForgeError):
    """Base class for all alerting package failures."""

    code = "ALERTS_ERROR"


class AlertValidationError(ValidationError, AlertsError):
    """Raised when an alert, matcher, route, or schedule input is invalid."""

    code = "ALERT_VALIDATION_ERROR"


class AlertNotFoundError(AlertsError):
    """Raised when an alert fingerprint is not stored by the manager."""

    code = "ALERT_NOT_FOUND"

    def __init__(self, fingerprint: str) -> None:
        self.fingerprint = fingerprint
        super().__init__(
            f"Alert {fingerprint!r} was not found",
            details={"fingerprint": fingerprint},
        )


class AlertStateError(AlertsError):
    """Raised when an alert lifecycle transition is not allowed."""

    code = "ALERT_STATE_ERROR"


class AlertMatcherError(AlertValidationError):
    """Raised for malformed label matchers or regular expressions."""

    code = "ALERT_MATCHER_ERROR"


class AlertRoutingError(AlertValidationError):
    """Raised when a routing tree or route definition is invalid."""

    code = "ALERT_ROUTING_ERROR"


class AlertSilenceError(AlertValidationError):
    """Raised for invalid silence definitions or operations."""

    code = "ALERT_SILENCE_ERROR"


class SilenceNotFoundError(AlertsError):
    """Raised when a silence identifier is unknown."""

    code = "SILENCE_NOT_FOUND"

    def __init__(self, silence_id: str) -> None:
        self.silence_id = silence_id
        super().__init__(
            f"Silence {silence_id!r} was not found",
            details={"silence_id": silence_id},
        )


class SilenceExistsError(AlertSilenceError):
    """Raised when creating a silence with an already used identifier."""

    code = "SILENCE_EXISTS"


class AlertInhibitionError(AlertValidationError):
    """Raised for invalid inhibition rules or evaluations."""

    code = "ALERT_INHIBITION_ERROR"


class AlertGroupingError(AlertValidationError):
    """Raised for invalid grouping configuration or schedule operations."""

    code = "ALERT_GROUPING_ERROR"


class AlertGroupNotFoundError(AlertsError):
    """Raised when a grouping key is unknown."""

    code = "ALERT_GROUP_NOT_FOUND"

    def __init__(self, group_key: object) -> None:
        self.group_key = group_key
        super().__init__(
            "Alert group was not found",
            details={"group_key": repr(group_key)},
        )


class AlertNotificationError(AlertsError):
    """Raised for notification validation, delivery, or retry failures."""

    code = "ALERT_NOTIFICATION_ERROR"


__all__ = [
    "AlertGroupNotFoundError",
    "AlertGroupingError",
    "AlertInhibitionError",
    "AlertMatcherError",
    "AlertNotFoundError",
    "AlertNotificationError",
    "AlertRoutingError",
    "AlertSilenceError",
    "AlertStateError",
    "AlertValidationError",
    "AlertsError",
    "SilenceExistsError",
    "SilenceNotFoundError",
]

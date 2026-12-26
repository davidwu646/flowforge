"""Structured errors raised by FlowForge scheduling components."""

from __future__ import annotations

from typing import Any

from ..domain.errors import FlowForgeError

_MISSING = object()


class SchedulingError(FlowForgeError):
    """Base class for errors raised by scheduling operations."""

    code = "SCHEDULING_ERROR"


class CronParseError(SchedulingError, ValueError):
    """Raised when a cron expression or one of its fields is invalid."""

    code = "CRON_PARSE_ERROR"

    def __init__(
        self,
        *,
        field_name: str,
        reason: str,
        value: object = _MISSING,
    ) -> None:
        self.field_name = field_name
        self.field = field_name
        self.reason = reason
        self.value = None if value is _MISSING else value

        if field_name == "expression":
            message = f"Invalid cron expression: {reason}"
        else:
            message = f"Invalid cron {field_name!r} field: {reason}"
        if value is not _MISSING:
            message = f"{message} (got {value!r})"

        details: dict[str, Any] = {
            "field": field_name,
            "reason": reason,
        }
        if value is not _MISSING:
            details["value"] = (
                value if isinstance(value, (str, int, float, bool)) else repr(value)
            )
        super().__init__(message, details=details)

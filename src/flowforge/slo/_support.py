"""Shared clock, timestamp, and numeric validation helpers for SLO modules."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from numbers import Real
from typing import Protocol, TypeAlias

from .errors import SloValidationError, TimeWindowError


UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Clock(Protocol):
    """Clock interface accepted by SLO components."""

    def now(self) -> datetime:
        """Return the current timestamp."""


ClockLike: TypeAlias = Clock | Callable[[], datetime]


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def coerce_timestamp(value: object, *, field_name: str = "timestamp") -> datetime:
    """Normalize a datetime or Unix epoch timestamp to timezone-aware UTC."""

    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TimeWindowError(
            f"{field_name} must be a datetime or finite Unix timestamp",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    seconds = float(value)
    if not math.isfinite(seconds):
        raise TimeWindowError(
            f"{field_name} must be finite",
            details={"field": field_name, "value": repr(value)},
        )
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise TimeWindowError(
            f"{field_name} is outside the supported datetime range",
            details={"field": field_name, "value": repr(value)},
        ) from exc


def resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    """Resolve a callable or ``now()`` clock into a UTC callable."""

    if clock is None:
        return utc_now
    source: object = clock
    now_reader = getattr(source, "now", None)
    if callable(now_reader):
        reader = now_reader
    elif callable(source):
        reader = source
    else:
        raise SloValidationError(
            "clock must be callable or expose now()",
            details={"value_type": type(clock).__name__},
        )

    def read_now() -> datetime:
        return coerce_timestamp(reader(), field_name="clock()")

    return read_now


def validate_duration(
    value: object,
    *,
    field_name: str,
    allow_none: bool = False,
) -> timedelta | None:
    """Validate an optional or required positive timedelta."""

    if value is None and allow_none:
        return None
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SloValidationError(
            f"{field_name} must be a positive timedelta",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def coerce_nonnegative(
    value: object,
    *,
    field_name: str,
    error_type: type[SloValidationError],
) -> float:
    """Coerce a finite non-negative numeric value or raise ``error_type``."""

    if isinstance(value, bool) or not isinstance(value, Real):
        raise error_type(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise error_type(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


__all__ = [
    "Clock",
    "ClockLike",
    "EPOCH",
    "UTC",
    "coerce_nonnegative",
    "coerce_timestamp",
    "resolve_clock",
    "utc_now",
    "validate_duration",
]

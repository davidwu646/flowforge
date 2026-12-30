"""Calendar registry, default registry helpers, and month utilities."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from flowforge.calendar.business import BusinessCalendar
from flowforge.calendar.errors import CalendarConflictError, CalendarNotFoundError
from flowforge.calendar.primitives import (
    _days_in_month,
    _validate_calendar_name,
    validate_date,
)


_UNSET = object()


class CalendarRegistry:
    """A mutable registry of named immutable business calendars."""

    def __init__(self) -> None:
        self._calendars: dict[str, BusinessCalendar] = {}

    def register(
        self,
        calendar: BusinessCalendar,
        *,
        name: object = _UNSET,
        replace: bool = False,
    ) -> BusinessCalendar:
        """Register a calendar and return it."""

        if not isinstance(calendar, BusinessCalendar):
            raise TypeError("calendar must be a BusinessCalendar")
        resolved_name = calendar.name if name is _UNSET else name
        validated_name = _validate_calendar_name(resolved_name, field="registry name")
        if validated_name in self._calendars and not replace:
            raise CalendarConflictError(
                f"Calendar {validated_name!r} is already registered",
                name=validated_name,
            )
        self._calendars[validated_name] = calendar
        return calendar

    def get(self, name: str) -> BusinessCalendar:
        """Return a registered calendar, raising if it is absent."""

        validated_name = _validate_calendar_name(name, field="registry name")
        try:
            return self._calendars[validated_name]
        except KeyError as exc:
            raise CalendarNotFoundError(validated_name) from exc

    def remove(self, name: str) -> BusinessCalendar:
        """Remove and return a registered calendar."""

        validated_name = _validate_calendar_name(name, field="registry name")
        try:
            return self._calendars.pop(validated_name)
        except KeyError as exc:
            raise CalendarNotFoundError(validated_name) from exc

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._calendars

    def names(self) -> tuple[str, ...]:
        """Return all registered names in sorted order."""

        return tuple(sorted(self._calendars))

    def calendars(self) -> dict[str, BusinessCalendar]:
        """Return a shallow copy of the name-to-calendar mapping."""

        return dict(self._calendars)

    def merge(
        self, left: str, right: str, *, name: str | None = None
    ) -> BusinessCalendar:
        """Merge two registered calendars and register the result."""

        result = self.get(left).merge(self.get(right), name=name)
        return self.register(result)

    def union(
        self, left: str, right: str, *, name: str | None = None
    ) -> BusinessCalendar:
        """Union two registered calendars and register the result."""

        result = self.get(left).union(self.get(right), name=name)
        return self.register(result)

    def intersection(
        self, left: str, right: str, *, name: str | None = None
    ) -> BusinessCalendar:
        """Intersect two registered calendars and register the result."""

        result = self.get(left).intersection(self.get(right), name=name)
        return self.register(result)


_DEFAULT_REGISTRY = CalendarRegistry()


def get_default_registry() -> CalendarRegistry:
    """Return the process-wide default calendar registry."""

    return _DEFAULT_REGISTRY


def register_default_calendar(
    calendar: BusinessCalendar,
    *,
    name: object = _UNSET,
    replace: bool = False,
) -> BusinessCalendar:
    """Register a calendar in the process-wide default registry."""

    return _DEFAULT_REGISTRY.register(calendar, name=name, replace=replace)


def get_default_calendar(name: str = "standard") -> BusinessCalendar:
    """Return a calendar from the process-wide default registry."""

    return _DEFAULT_REGISTRY.get(name)


def add_business_days(
    instant: datetime,
    days: int,
    *,
    calendar: BusinessCalendar,
) -> datetime:
    """Add business days using an explicitly supplied calendar."""

    if not isinstance(calendar, BusinessCalendar):
        raise TypeError("calendar must be a BusinessCalendar")
    return calendar.add_business_days(instant, days)


def month_start(value: date) -> date:
    """Return the first calendar day of the value's month."""

    validated = validate_date(value, field="value")
    return date(validated.year, validated.month, 1)


def month_end(value: date) -> date:
    """Return the last calendar day of the value's month."""

    validated = validate_date(value, field="value")
    last_day = _days_in_month(validated.year, validated.month)
    return date(validated.year, validated.month, last_day)


def month_bounds(value: date) -> tuple[date, date]:
    """Return ``(month_start, month_end)`` for the value's month."""

    validated = validate_date(value, field="value")
    return month_start(validated), month_end(validated)


def previous_month_end(value: date) -> date:
    """Return the last calendar day of the month before the value's month."""

    validated = validate_date(value, field="value")
    first_of_month = date(validated.year, validated.month, 1)
    return first_of_month - timedelta(days=1)


def next_month_end(value: date) -> date:
    """Return the last calendar day of the month after the value's month."""

    validated = validate_date(value, field="value")
    if validated.month == 12:
        first_of_next = date(validated.year + 1, 1, 1)
    else:
        first_of_next = date(validated.year, validated.month + 1, 1)
    last_day = _days_in_month(first_of_next.year, first_of_next.month)
    return date(first_of_next.year, first_of_next.month, last_day)


__all__ = [
    "CalendarRegistry",
    "add_business_days",
    "get_default_calendar",
    "get_default_registry",
    "month_bounds",
    "month_end",
    "month_start",
    "next_month_end",
    "previous_month_end",
    "register_default_calendar",
]

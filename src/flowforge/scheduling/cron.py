"""Standard five-field cron parsing, matching, and next-run calculation.

Cron fields are evaluated against the datetime's local wall-clock values. Aware
datetimes are never converted to another timezone, and naive datetimes are
treated as local wall-clock values without attaching a timezone. Seconds and
microseconds are ignored by :meth:`CronExpression.matches`.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Final

from .errors import CronParseError

MAX_SEARCH_YEARS: Final[int] = 5

_MONTH_NAMES: Final[dict[str, int]] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_WEEKDAY_NAMES: Final[dict[str, int]] = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}


def _normalize_values(
    values: Iterable[int],
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> frozenset[int]:
    if isinstance(values, (str, bytes)):
        raise CronParseError(
            field_name=field_name,
            reason="must be an iterable of integers",
            value=values,
        )
    try:
        raw_values = frozenset(values)
    except TypeError as exc:
        raise CronParseError(
            field_name=field_name,
            reason="must be an iterable of integers",
            value=values,
        ) from exc
    if not raw_values:
        raise CronParseError(
            field_name=field_name,
            reason="must contain at least one value",
        )

    normalized: set[int] = set()
    for value in raw_values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise CronParseError(
                field_name=field_name,
                reason="values must be integers",
                value=value,
            )
        if value < minimum or value > maximum:
            raise CronParseError(
                field_name=field_name,
                reason=f"value {value} is outside {minimum}-{maximum}",
                value=value,
            )
        if field_name == "day_of_week" and value == 7:
            value = 0
        normalized.add(value)
    return frozenset(normalized)


def _parse_positive_step(raw_step: str, *, field_name: str, value: str) -> int:
    if not raw_step.isascii() or not raw_step.isdigit():
        raise CronParseError(
            field_name=field_name,
            reason="step must be a positive integer",
            value=value,
        )
    step = int(raw_step)
    if step < 1:
        raise CronParseError(
            field_name=field_name,
            reason="step must be a positive integer",
            value=value,
        )
    return step


def _parse_field_value(
    token: str,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None,
    raw_field: str,
) -> int:
    if names is not None:
        named_value = names.get(token.upper())
        if named_value is not None:
            return named_value
    if not token.isascii() or not token.isdigit():
        reason = f"invalid value {token!r}"
        if names is not None:
            reason = f"unknown name or invalid value {token!r}"
        raise CronParseError(
            field_name=field_name,
            reason=reason,
            value=raw_field,
        )
    value = int(token)
    if value < minimum or value > maximum:
        raise CronParseError(
            field_name=field_name,
            reason=f"value {value} is outside {minimum}-{maximum}",
            value=raw_field,
        )
    return value


def _parse_base_range(
    base: str,
    *,
    has_step: bool,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None,
    raw_field: str,
) -> tuple[int, int]:
    if base == "*":
        return minimum, maximum
    if "-" in base:
        parts = base.split("-")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise CronParseError(
                field_name=field_name,
                reason=f"invalid range {base!r}",
                value=raw_field,
            )
        start = _parse_field_value(
            parts[0],
            field_name=field_name,
            minimum=minimum,
            maximum=maximum,
            names=names,
            raw_field=raw_field,
        )
        end = _parse_field_value(
            parts[1],
            field_name=field_name,
            minimum=minimum,
            maximum=maximum,
            names=names,
            raw_field=raw_field,
        )
        if start > end:
            raise CronParseError(
                field_name=field_name,
                reason=f"range start {start} is greater than end {end}",
                value=raw_field,
            )
        return start, end

    value = _parse_field_value(
        base,
        field_name=field_name,
        minimum=minimum,
        maximum=maximum,
        names=names,
        raw_field=raw_field,
    )
    return value, maximum if has_step else value


def _parse_field(
    raw_field: str,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None = None,
) -> frozenset[int]:
    if not raw_field:
        raise CronParseError(
            field_name=field_name,
            reason="must not be empty",
            value=raw_field,
        )

    values: set[int] = set()
    for item in raw_field.split(","):
        if not item:
            raise CronParseError(
                field_name=field_name,
                reason="contains an empty list item",
                value=raw_field,
            )
        if item.count("/") > 1:
            raise CronParseError(
                field_name=field_name,
                reason=f"invalid step syntax {item!r}",
                value=raw_field,
            )

        has_step = "/" in item
        if has_step:
            base, raw_step = item.split("/", 1)
            if not base or not raw_step:
                raise CronParseError(
                    field_name=field_name,
                    reason=f"invalid step syntax {item!r}",
                    value=raw_field,
                )
            step = _parse_positive_step(
                raw_step,
                field_name=field_name,
                value=raw_field,
            )
        else:
            base = item
            step = 1

        start, end = _parse_base_range(
            base,
            has_step=has_step,
            field_name=field_name,
            minimum=minimum,
            maximum=maximum,
            names=names,
            raw_field=raw_field,
        )
        for value in range(start, end + 1, step):
            if field_name == "day_of_week" and value == 7:
                value = 0
            values.add(value)

    return frozenset(values)


def _add_years(value: datetime, years: int) -> datetime:
    target_year = value.year + years
    if target_year > datetime.max.year:
        return datetime.max.replace(tzinfo=value.tzinfo)
    target_day = min(value.day, monthrange(target_year, value.month)[1])
    try:
        return value.replace(year=target_year, day=target_day)
    except (OverflowError, ValueError):
        return datetime.max.replace(tzinfo=value.tzinfo)


def _start_of_next_day(value: datetime) -> datetime:
    next_date = value.date() + timedelta(days=1)
    return datetime.combine(next_date, time.min, tzinfo=value.tzinfo)


@dataclass(frozen=True, slots=True)
class CronExpression:
    """Immutable parsed representation of a standard five-field cron expression.

    The fields are minute, hour, day of month, month, and day of week. When
    both day-of-month and day-of-week fields are restricted (not ``*``), either
    matching triggers a match, following standard cron OR semantics.

    Timezone handling: cron fields always match the supplied datetime's local
    wall-clock values. Aware datetimes retain their timezone and are not
    converted; naive datetimes are explicitly treated as local wall-clock
    values without attaching a timezone.
    """

    expression: str
    minute: frozenset[int]
    hour: frozenset[int]
    day_of_month: frozenset[int]
    month: frozenset[int]
    day_of_week: frozenset[int]
    day_of_month_restricted: bool = True
    day_of_week_restricted: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.expression, str) or not self.expression.strip():
            raise CronParseError(
                field_name="expression",
                reason="must be a non-empty string",
                value=self.expression,
            )
        object.__setattr__(
            self,
            "minute",
            _normalize_values(
                self.minute,
                field_name="minute",
                minimum=0,
                maximum=59,
            ),
        )
        object.__setattr__(
            self,
            "hour",
            _normalize_values(self.hour, field_name="hour", minimum=0, maximum=23),
        )
        object.__setattr__(
            self,
            "day_of_month",
            _normalize_values(
                self.day_of_month,
                field_name="day_of_month",
                minimum=1,
                maximum=31,
            ),
        )
        object.__setattr__(
            self,
            "month",
            _normalize_values(self.month, field_name="month", minimum=1, maximum=12),
        )
        object.__setattr__(
            self,
            "day_of_week",
            _normalize_values(
                self.day_of_week,
                field_name="day_of_week",
                minimum=0,
                maximum=7,
            ),
        )
        for flag_name in ("day_of_month_restricted", "day_of_week_restricted"):
            if not isinstance(getattr(self, flag_name), bool):
                raise CronParseError(
                    field_name="expression",
                    reason=f"{flag_name} must be a boolean",
                    value=getattr(self, flag_name),
                )

    @property
    def minutes(self) -> frozenset[int]:
        """Alias for the parsed minute values."""

        return self.minute

    @property
    def hours(self) -> frozenset[int]:
        """Alias for the parsed hour values."""

        return self.hour

    @property
    def days_of_month(self) -> frozenset[int]:
        """Alias for the parsed day-of-month values."""

        return self.day_of_month

    @property
    def months(self) -> frozenset[int]:
        """Alias for the parsed month values."""

        return self.month

    @property
    def days_of_week(self) -> frozenset[int]:
        """Alias for the parsed day-of-week values (Sunday is 0)."""

        return self.day_of_week

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        """Parse and validate a standard five-field cron expression."""

        if not isinstance(expression, str):
            raise CronParseError(
                field_name="expression",
                reason="must be a string",
                value=expression,
            )

        fields = expression.split()
        if len(fields) != 5:
            raise CronParseError(
                field_name="expression",
                reason=f"expected 5 fields, got {len(fields)}",
                value=expression,
            )
        minute_field, hour_field, dom_field, month_field, dow_field = fields

        return cls(
            expression=" ".join(fields),
            minute=_parse_field(
                minute_field,
                field_name="minute",
                minimum=0,
                maximum=59,
            ),
            hour=_parse_field(
                hour_field,
                field_name="hour",
                minimum=0,
                maximum=23,
            ),
            day_of_month=_parse_field(
                dom_field,
                field_name="day_of_month",
                minimum=1,
                maximum=31,
            ),
            month=_parse_field(
                month_field,
                field_name="month",
                minimum=1,
                maximum=12,
                names=_MONTH_NAMES,
            ),
            day_of_week=_parse_field(
                dow_field,
                field_name="day_of_week",
                minimum=0,
                maximum=7,
                names=_WEEKDAY_NAMES,
            ),
            day_of_month_restricted=dom_field != "*",
            day_of_week_restricted=dow_field != "*",
        )

    def matches(self, value: datetime) -> bool:
        """Return whether ``value`` falls on a matching cron minute.

        Seconds and microseconds are ignored. Aware datetimes are matched using
        their own local wall-clock fields and are not converted. Naive
        datetimes are treated as local wall-clock values.
        """

        if not isinstance(value, datetime):
            raise TypeError(
                f"CronExpression.matches() expected datetime, got {type(value).__name__}"
            )
        if value.month not in self.month:
            return False
        if not self._matches_day(value):
            return False
        return value.hour in self.hour and value.minute in self.minute

    def next_after(
        self,
        value: datetime,
        *,
        max_years: int = MAX_SEARCH_YEARS,
    ) -> datetime | None:
        """Return the first matching minute strictly after ``value``.

        The result has minute precision and preserves the input datetime's
        ``tzinfo`` (or lack thereof). Aware datetimes are evaluated by their
        local wall-clock fields without timezone conversion; naive datetimes are
        treated as local wall-clock values.

        Search stops after ``max_years`` calendar years and returns ``None`` if
        no matching minute exists in that window, including impossible dates
        such as February 31.
        """

        if not isinstance(value, datetime):
            raise TypeError(
                f"CronExpression.next_after() expected datetime, got {type(value).__name__}"
            )
        if isinstance(max_years, bool) or not isinstance(max_years, int) or max_years < 1:
            raise ValueError("max_years must be a positive integer")

        try:
            candidate = value.replace(second=0, microsecond=0) + timedelta(minutes=1)
        except OverflowError:
            return None
        limit = _add_years(value, max_years)
        sorted_hours = sorted(self.hour)
        sorted_minutes = sorted(self.minute)

        while candidate <= limit:
            if candidate.month not in self.month or not self._matches_day(candidate):
                candidate = _start_of_next_day(candidate)
                continue

            if candidate.hour not in self.hour:
                next_hour = next(
                    (hour for hour in sorted_hours if hour > candidate.hour),
                    None,
                )
                if next_hour is None:
                    candidate = _start_of_next_day(candidate)
                else:
                    candidate = candidate.replace(
                        hour=next_hour,
                        minute=sorted_minutes[0],
                        second=0,
                        microsecond=0,
                    )
                continue

            next_minute = next(
                (minute for minute in sorted_minutes if minute >= candidate.minute),
                None,
            )
            if next_minute is None:
                next_hour = next(
                    (hour for hour in sorted_hours if hour > candidate.hour),
                    None,
                )
                if next_hour is None:
                    candidate = _start_of_next_day(candidate)
                else:
                    candidate = candidate.replace(
                        hour=next_hour,
                        minute=sorted_minutes[0],
                        second=0,
                        microsecond=0,
                    )
                continue

            matched = candidate.replace(
                minute=next_minute,
                second=0,
                microsecond=0,
            )
            return matched if matched <= limit else None

        return None

    def _matches_day(self, value: datetime) -> bool:
        dom_match = value.day in self.day_of_month
        day_of_week = (value.weekday() + 1) % 7
        dow_match = day_of_week in self.day_of_week
        if self.day_of_month_restricted and self.day_of_week_restricted:
            return dom_match or dow_match
        return dom_match and dow_match

    def __str__(self) -> str:
        return self.expression

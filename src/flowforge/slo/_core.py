"""Core SLO definitions, budgets, burn rates, compliance, and forecasts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from numbers import Real

from .errors import SloValidationError
from .windows import BucketSeries, ClockLike, TimeWindow, coerce_timestamp, resolve_clock


class IndicatorType(str, Enum):
    """Supported SLO indicator families."""

    AVAILABILITY = "availability"
    LATENCY = "latency"


class AlertSeverity(str, Enum):
    """Alert routing severity."""

    PAGE = "PAGE"
    TICKET = "TICKET"


class AlertState(str, Enum):
    """Current lifecycle state of a rule evaluation."""

    FIRING = "FIRING"
    RESOLVED = "RESOLVED"


class SloStatus(str, Enum):
    """Summary health classification used in reports."""

    HEALTHY = "HEALTHY"
    AT_RISK = "AT_RISK"
    BREACHED = "BREACHED"


def _coerce_enum(value: object, enum_type: type[Enum], *, field_name: str) -> object:
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        for member in enum_type:
            if member.value.lower() == normalized or member.name.lower() == normalized:
                return member
    allowed = ", ".join(str(member.value) for member in enum_type)
    raise SloValidationError(
        f"{field_name} must be one of: {allowed}",
        details={"field": field_name, "value": repr(value), "allowed": allowed},
    )


def _coerce_finite(value: object, *, field_name: str, error_type: type[SloValidationError]) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise error_type(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number):
        raise error_type(f"{field_name} must be finite", details={"field": field_name, "value": repr(value)})
    return number


def _coerce_count(value: object, *, field_name: str) -> float:
    number = _coerce_finite(value, field_name=field_name, error_type=SloValidationError)
    if number < 0:
        raise SloValidationError(
            f"{field_name} must be non-negative",
            details={"field": field_name, "value": number},
        )
    return number


def _coerce_duration(value: object, *, field_name: str) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SloValidationError(
            f"{field_name} must be a positive timedelta",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _coerce_identifier(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\r\n\x00"):
        raise SloValidationError(
            f"{field_name} must be a non-empty single-line string",
            details={"field": field_name, "value": repr(value)},
        )
    return value.strip()


def _resolve_now(now: datetime | float | int | None, clock: ClockLike | None) -> datetime:
    return resolve_clock(clock)() if now is None else coerce_timestamp(now, field_name="now")


@dataclass(frozen=True, slots=True)
class SloDefinition:
    """An SLO target, compliance window, and indicator family."""

    name: str
    target: float
    window: timedelta = timedelta(days=30)
    indicator_type: IndicatorType = IndicatorType.AVAILABILITY
    description: str | None = None

    def __post_init__(self) -> None:
        name = _coerce_identifier(self.name, field_name="name")
        if isinstance(self.target, bool) or not isinstance(self.target, Real):
            raise SloValidationError("target must be a number strictly between 0 and 1")
        target = float(self.target)
        if not math.isfinite(target) or not 0.0 < target < 1.0:
            raise SloValidationError(
                "target must be strictly between 0 and 1",
                details={"field": "target", "value": repr(self.target)},
            )
        window = _coerce_duration(self.window, field_name="window")
        indicator = _coerce_enum(self.indicator_type, IndicatorType, field_name="indicator_type")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "window", window)
        object.__setattr__(self, "indicator_type", indicator)

    @property
    def allowed_error_ratio(self) -> float:
        """Return the fraction of events that may fail: ``1 - target``."""
        return float(Decimal("1") - Decimal(str(self.target)))

    def error_budget(self, good: float, bad: float) -> ErrorBudget:
        """Calculate error budget remaining for raw counts."""
        return error_budget_remaining(self, good, bad)

    def burn_rate(self, good: float, bad: float) -> float:
        """Calculate burn rate for raw counts."""
        return burn_rate(self, good, bad)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible definition."""
        return {
            "name": self.name,
            "target": self.target,
            "window_seconds": self.window.total_seconds(),
            "indicator_type": self.indicator_type.value,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ErrorBudget:
    """Remaining error budget in fractions and event counts."""

    allowed_error_ratio: float
    observed_error_ratio: float
    fraction_remaining: float
    absolute_remaining: float
    allowed_errors: float
    observed_errors: float
    total_events: float

    @property
    def remaining_percent(self) -> float:
        """Return remaining budget as a percentage."""
        return self.fraction_remaining * 100.0

    @property
    def consumed_fraction(self) -> float:
        """Return the fraction of the budget consumed."""
        return 1.0 - self.fraction_remaining

    @property
    def exhausted(self) -> bool:
        """Return whether traffic has consumed the entire budget."""
        return self.total_events > 0 and self.fraction_remaining <= 0.0

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible budget snapshot."""
        return {
            "fraction_remaining": self.fraction_remaining,
            "absolute_remaining": self.absolute_remaining,
            "allowed_errors": self.allowed_errors,
            "observed_errors": self.observed_errors,
            "total_events": self.total_events,
            "exhausted": self.exhausted,
        }


def _error_budget_from_counts(slo: SloDefinition, good: float, bad: float) -> ErrorBudget:
    good_count = _coerce_count(good, field_name="good")
    bad_count = _coerce_count(bad, field_name="bad")
    total = good_count + bad_count
    allowed_errors = total * slo.allowed_error_ratio
    observed_error_ratio = bad_count / total if total > 0 else 0.0
    fraction_remaining = (
        1.0 - (observed_error_ratio / slo.allowed_error_ratio) if total > 0 else 1.0
    )
    return ErrorBudget(
        allowed_error_ratio=slo.allowed_error_ratio,
        observed_error_ratio=observed_error_ratio,
        fraction_remaining=fraction_remaining,
        absolute_remaining=allowed_errors - bad_count,
        allowed_errors=allowed_errors,
        observed_errors=bad_count,
        total_events=total,
    )


def error_budget_remaining(
    slo: SloDefinition,
    source: float | BucketSeries,
    bad: float | None = None,
    *,
    window: timedelta | None = None,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
) -> ErrorBudget:
    """Calculate remaining budget from counts or a series window."""
    if isinstance(source, BucketSeries):
        if bad is not None:
            raise SloValidationError("bad must be omitted when source is a BucketSeries")
        span = _coerce_duration(window if window is not None else slo.window, field_name="window")
        end = _resolve_now(now, clock)
        stats = source.query(end - span, end)
        return _error_budget_from_counts(slo, stats.good, stats.bad)
    if bad is None:
        raise SloValidationError("bad count is required when source is numeric")
    return _error_budget_from_counts(slo, source, bad)


calculate_error_budget = error_budget_remaining


@dataclass(frozen=True, slots=True)
class BurnRateSample:
    """Burn-rate calculation details for one queried window."""

    slo_name: str
    window: timedelta
    start: datetime
    end: datetime
    good: float
    bad: float
    target: float
    observed: float
    burn_rate: float

    @property
    def total(self) -> float:
        """Return good plus bad events."""
        return self.good + self.bad

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible sample."""
        return {
            "slo_name": self.slo_name,
            "window_seconds": self.window.total_seconds(),
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "good": self.good,
            "bad": self.bad,
            "observed": self.observed,
            "burn_rate": self.burn_rate,
        }


def _raw_burn_rate(slo: SloDefinition, good: float, bad: float) -> float:
    good_count = _coerce_count(good, field_name="good")
    bad_count = _coerce_count(bad, field_name="bad")
    total = good_count + bad_count
    if total == 0:
        return 0.0
    return (bad_count / total) / slo.allowed_error_ratio


def burn_rate_sample(
    slo: SloDefinition,
    series: BucketSeries,
    *,
    window: timedelta | None = None,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
) -> BurnRateSample:
    """Calculate burn rate and supporting counts over a series window."""
    if not isinstance(series, BucketSeries):
        raise SloValidationError("series must be a BucketSeries")
    span = _coerce_duration(window if window is not None else slo.window, field_name="window")
    end = _resolve_now(now, clock)
    start = end - span
    stats = series.query(start, end)
    total = stats.total
    observed = stats.good / total if total > 0 else 1.0
    rate = (stats.bad / total) / slo.allowed_error_ratio if total > 0 else 0.0
    return BurnRateSample(
        slo_name=slo.name,
        window=span,
        start=start,
        end=end,
        good=stats.good,
        bad=stats.bad,
        target=slo.target,
        observed=observed,
        burn_rate=rate,
    )


def burn_rate(
    slo: SloDefinition,
    source: float | BucketSeries,
    bad: float | None = None,
    *,
    window: timedelta | None = None,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
) -> float:
    """Calculate burn rate from counts or a series window."""
    if isinstance(source, BucketSeries):
        if bad is not None:
            raise SloValidationError("bad must be omitted when source is a BucketSeries")
        return burn_rate_sample(slo, source, window=window, now=now, clock=clock).burn_rate
    if bad is None:
        raise SloValidationError("bad count is required when source is numeric")
    return _raw_burn_rate(slo, source, bad)


@dataclass(frozen=True, slots=True)
class ComplianceResult:
    """Observed compliance and budget status for one SLO window."""

    slo_name: str
    start: datetime | None
    end: datetime | None
    target: float
    good: float
    bad: float
    observed: float
    compliant: bool
    error_budget: ErrorBudget
    burn_rate: float

    @property
    def total(self) -> float:
        """Return good plus bad events."""
        return self.good + self.bad

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible compliance result."""
        return {
            "slo_name": self.slo_name,
            "start": self.start.isoformat() if self.start is not None else None,
            "end": self.end.isoformat() if self.end is not None else None,
            "target": self.target,
            "observed": self.observed,
            "good": self.good,
            "bad": self.bad,
            "compliant": self.compliant,
            "budget_remaining": self.error_budget.fraction_remaining,
            "burn_rate": self.burn_rate,
        }


def compliance(
    slo: SloDefinition,
    source: float | BucketSeries,
    bad: float | None = None,
    *,
    start: datetime | float | int | None = None,
    end: datetime | float | int | None = None,
    now: datetime | float | int | None = None,
    window: timedelta | None = None,
    clock: ClockLike | None = None,
) -> ComplianceResult:
    """Calculate observed compliance, budget, and burn rate over a window."""
    if isinstance(source, BucketSeries):
        if bad is not None:
            raise SloValidationError("bad must be omitted when source is a BucketSeries")
        if (start is None) != (end is None):
            raise SloValidationError("start and end must be supplied together")
        if start is not None and end is not None:
            time_window = TimeWindow(coerce_timestamp(start), coerce_timestamp(end))
        else:
            resolved_end = _resolve_now(now, clock)
            span = _coerce_duration(window if window is not None else slo.window, field_name="window")
            time_window = TimeWindow(resolved_end - span, resolved_end)
        stats = source.query(time_window)
        good_count, bad_count = stats.good, stats.bad
        start_time: datetime | None = time_window.start
        end_time: datetime | None = time_window.end
    else:
        if bad is None:
            raise SloValidationError("bad count is required when source is numeric")
        good_count = _coerce_count(source, field_name="good")
        bad_count = _coerce_count(bad, field_name="bad")
        if (start is None) != (end is None):
            raise SloValidationError("start and end must be supplied together")
        if start is not None and end is not None:
            time_window = TimeWindow(coerce_timestamp(start), coerce_timestamp(end))
            start_time, end_time = time_window.start, time_window.end
        else:
            resolved_end = _resolve_now(now, clock)
            span = _coerce_duration(window if window is not None else slo.window, field_name="window")
            start_time, end_time = resolved_end - span, resolved_end
    total = good_count + bad_count
    observed = good_count / total if total > 0 else 1.0
    budget = _error_budget_from_counts(slo, good_count, bad_count)
    rate = _raw_burn_rate(slo, good_count, bad_count)
    return ComplianceResult(
        slo_name=slo.name,
        start=start_time,
        end=end_time,
        target=slo.target,
        good=good_count,
        bad=bad_count,
        observed=observed,
        compliant=observed >= slo.target,
        error_budget=budget,
        burn_rate=rate,
    )


evaluate_compliance = compliance


@dataclass(frozen=True, slots=True)
class BudgetForecast:
    """Linear projection of error budget exhaustion at the current burn rate."""

    slo_name: str
    calculated_at: datetime
    remaining_fraction: float
    burn_rate: float
    time_to_exhaustion: timedelta | None
    exhausted_at: datetime | None
    already_exhausted: bool

    @property
    def projected_date(self) -> date | None:
        """Return the projected exhaustion date."""
        return self.exhausted_at.date() if self.exhausted_at is not None else None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible forecast."""
        return {
            "slo_name": self.slo_name,
            "calculated_at": self.calculated_at.isoformat(),
            "remaining_fraction": self.remaining_fraction,
            "burn_rate": self.burn_rate,
            "time_to_exhaustion_seconds": (
                self.time_to_exhaustion.total_seconds() if self.time_to_exhaustion is not None else None
            ),
            "exhausted_at": self.exhausted_at.isoformat() if self.exhausted_at is not None else None,
            "already_exhausted": self.already_exhausted,
        }


def _forecast_values(
    slo: SloDefinition,
    remaining_fraction: float,
    current_burn_rate: float,
    *,
    now: datetime,
) -> BudgetForecast:
    remaining = _coerce_finite(
        remaining_fraction,
        field_name="remaining_fraction",
        error_type=SloValidationError,
    )
    rate = _coerce_finite(current_burn_rate, field_name="burn_rate", error_type=SloValidationError)
    if rate < 0:
        raise SloValidationError("burn_rate must be non-negative")
    if remaining <= 0:
        return BudgetForecast(slo.name, now, remaining, rate, timedelta(0), now, True)
    if rate == 0:
        return BudgetForecast(slo.name, now, remaining, rate, None, None, False)
    seconds = (remaining / rate) * slo.window.total_seconds()
    tte = timedelta(seconds=seconds)
    return BudgetForecast(slo.name, now, remaining, rate, tte, now + tte, False)


def forecast_exhaustion(
    slo: SloDefinition,
    source: float | BucketSeries,
    burn_rate_value: float | None = None,
    *,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
    burn_window: timedelta | None = None,
    window: timedelta | None = None,
) -> BudgetForecast:
    """Project budget exhaustion from a series or raw remaining fraction and burn."""
    resolved_now = _resolve_now(now, clock)
    if isinstance(source, BucketSeries):
        if burn_rate_value is not None:
            raise SloValidationError("burn_rate must be omitted when source is a BucketSeries")
        budget = error_budget_remaining(
            slo,
            source,
            window=window if window is not None else slo.window,
            now=resolved_now,
        )
        rate_span = _coerce_duration(
            burn_window if burn_window is not None else timedelta(hours=1),
            field_name="burn_window",
        )
        current_rate = burn_rate(slo, source, window=rate_span, now=resolved_now)
        return _forecast_values(slo, budget.fraction_remaining, current_rate, now=resolved_now)
    if burn_rate_value is None:
        raise SloValidationError("burn_rate is required when source is numeric")
    return _forecast_values(slo, source, burn_rate_value, now=resolved_now)


forecast_budget_exhaustion = forecast_exhaustion
project_budget_exhaustion = forecast_exhaustion


__all__ = [
    "AlertSeverity",
    "AlertState",
    "BudgetForecast",
    "BurnRateSample",
    "ComplianceResult",
    "ErrorBudget",
    "IndicatorType",
    "SloDefinition",
    "SloStatus",
    "burn_rate",
    "burn_rate_sample",
    "calculate_error_budget",
    "compliance",
    "error_budget_remaining",
    "evaluate_compliance",
    "forecast_budget_exhaustion",
    "forecast_exhaustion",
    "project_budget_exhaustion",
]

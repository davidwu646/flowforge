"""Multi-window, multi-burn-rate SLO alerting and public core re-exports."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ._core import (
    AlertSeverity,
    AlertState,
    BudgetForecast,
    BurnRateSample,
    ComplianceResult,
    ErrorBudget,
    IndicatorType,
    SloDefinition,
    SloStatus,
    _coerce_duration,
    _coerce_enum,
    _coerce_finite,
    _coerce_identifier,
    _resolve_now,
    burn_rate,
    burn_rate_sample,
    calculate_error_budget,
    compliance,
    error_budget_remaining,
    evaluate_compliance,
    forecast_budget_exhaustion,
    forecast_exhaustion,
    project_budget_exhaustion,
)
from .errors import AlertConfigurationError
from .windows import BucketSeries, ClockLike, resolve_clock


@dataclass(frozen=True, slots=True)
class AlertRule:
    """A multiwindow, multi-burn-rate alert rule."""

    name: str
    severity: AlertSeverity
    threshold: float
    long_window: timedelta
    short_window: timedelta
    resolve_evaluations: int = 3
    description: str | None = None

    def __post_init__(self) -> None:
        name = _coerce_identifier(self.name, field_name="name")
        severity = _coerce_enum(self.severity, AlertSeverity, field_name="severity")
        threshold = _coerce_finite(
            self.threshold,
            field_name="threshold",
            error_type=AlertConfigurationError,
        )
        if threshold <= 0:
            raise AlertConfigurationError("threshold must be positive")
        long_window = _coerce_duration(self.long_window, field_name="long_window")
        short_window = _coerce_duration(self.short_window, field_name="short_window")
        if short_window > long_window:
            raise AlertConfigurationError("short_window must not exceed long_window")
        if (
            isinstance(self.resolve_evaluations, bool)
            or not isinstance(self.resolve_evaluations, int)
            or self.resolve_evaluations < 1
        ):
            raise AlertConfigurationError("resolve_evaluations must be a positive integer")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "threshold", threshold)
        object.__setattr__(self, "long_window", long_window)
        object.__setattr__(self, "short_window", short_window)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible rule definition."""
        return {
            "name": self.name,
            "severity": self.severity.value,
            "threshold": self.threshold,
            "long_window_seconds": self.long_window.total_seconds(),
            "short_window_seconds": self.short_window.total_seconds(),
            "resolve_evaluations": self.resolve_evaluations,
        }


BurnRateRule = AlertRule

PAGE_FAST_BURN_RATE = 14.4
PAGE_FAST_LONG_WINDOW = timedelta(hours=1)
PAGE_FAST_SHORT_WINDOW = timedelta(minutes=5)
TICKET_MEDIUM_BURN_RATE = 6.0
TICKET_MEDIUM_LONG_WINDOW = timedelta(hours=6)
TICKET_MEDIUM_SHORT_WINDOW = timedelta(minutes=30)
TICKET_SLOW_BURN_RATE = 1.0
TICKET_SLOW_LONG_WINDOW = timedelta(days=3)
TICKET_SLOW_SHORT_WINDOW = timedelta(hours=6)

DEFAULT_ALERT_RULES: tuple[AlertRule, ...] = (
    AlertRule(
        "page-fast-burn",
        AlertSeverity.PAGE,
        PAGE_FAST_BURN_RATE,
        PAGE_FAST_LONG_WINDOW,
        PAGE_FAST_SHORT_WINDOW,
    ),
    AlertRule(
        "ticket-medium-burn",
        AlertSeverity.TICKET,
        TICKET_MEDIUM_BURN_RATE,
        TICKET_MEDIUM_LONG_WINDOW,
        TICKET_MEDIUM_SHORT_WINDOW,
    ),
    AlertRule(
        "ticket-slow-burn",
        AlertSeverity.TICKET,
        TICKET_SLOW_BURN_RATE,
        TICKET_SLOW_LONG_WINDOW,
        TICKET_SLOW_SHORT_WINDOW,
    ),
)


def default_alert_rules() -> tuple[AlertRule, ...]:
    """Return the default workbook-inspired multi-burn-rate rules."""
    return DEFAULT_ALERT_RULES


@dataclass(frozen=True, slots=True)
class Alert:
    """Result of evaluating one alert rule at a timestamp."""

    slo_name: str
    rule_name: str
    severity: AlertSeverity
    state: AlertState
    threshold: float
    long_window: timedelta
    short_window: timedelta
    long_burn_rate: float
    short_burn_rate: float
    evaluated_at: datetime
    fired_at: datetime | None = None
    resolved_at: datetime | None = None
    consecutive_below_threshold: int = 0

    @property
    def firing(self) -> bool:
        """Return whether the alert is currently firing."""
        return self.state is AlertState.FIRING

    @property
    def resolved(self) -> bool:
        """Return whether the alert is resolved."""
        return self.state is AlertState.RESOLVED

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible alert result."""
        return {
            "slo_name": self.slo_name,
            "rule_name": self.rule_name,
            "severity": self.severity.value,
            "state": self.state.value,
            "threshold": self.threshold,
            "long_burn_rate": self.long_burn_rate,
            "short_burn_rate": self.short_burn_rate,
            "evaluated_at": self.evaluated_at.isoformat(),
            "fired_at": self.fired_at.isoformat() if self.fired_at is not None else None,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at is not None else None,
            "consecutive_below_threshold": self.consecutive_below_threshold,
        }


@dataclass(slots=True)
class _RuleRuntime:
    rule: AlertRule
    resolve_after: int
    firing: bool = False
    below_count: int = 0
    fired_at: datetime | None = None
    resolved_at: datetime | None = None


class AlertEvaluator:
    """Evaluate multiwindow rules with firing/resolution hysteresis."""

    def __init__(
        self,
        slo: SloDefinition,
        series: BucketSeries,
        rules: Sequence[AlertRule] | None = None,
        *,
        clock: ClockLike | None = None,
        resolve_evaluations: int | None = None,
    ) -> None:
        if not isinstance(slo, SloDefinition):
            raise AlertConfigurationError("slo must be an SloDefinition")
        if not isinstance(series, BucketSeries):
            raise AlertConfigurationError("series must be a BucketSeries")
        if resolve_evaluations is not None and (
            isinstance(resolve_evaluations, bool)
            or not isinstance(resolve_evaluations, int)
            or resolve_evaluations < 1
        ):
            raise AlertConfigurationError("resolve_evaluations must be a positive integer")
        configured = tuple(DEFAULT_ALERT_RULES if rules is None else rules)
        self._slo = slo
        self._series = series
        self._clock = resolve_clock(clock)
        self._rules: list[AlertRule] = []
        self._runtimes: dict[str, _RuleRuntime] = {}
        for rule in configured:
            if not isinstance(rule, AlertRule):
                raise AlertConfigurationError("all rules must be AlertRule instances")
            if rule.name in self._runtimes:
                raise AlertConfigurationError(
                    f"duplicate alert rule name {rule.name!r}",
                    details={"rule": rule.name},
                )
            resolve_after = resolve_evaluations if resolve_evaluations is not None else rule.resolve_evaluations
            self._rules.append(rule)
            self._runtimes[rule.name] = _RuleRuntime(rule, resolve_after)

    @property
    def rules(self) -> tuple[AlertRule, ...]:
        """Return configured rules in evaluation order."""
        return tuple(self._rules)

    def reset(self) -> None:
        """Clear all firing and hysteresis state."""
        for runtime in self._runtimes.values():
            runtime.firing = False
            runtime.below_count = 0
            runtime.fired_at = None
            runtime.resolved_at = None

    def evaluate(
        self,
        now: datetime | float | int | None = None,
        *,
        clock: ClockLike | None = None,
    ) -> list[Alert]:
        """Evaluate all rules at ``now`` (or the injected clock time)."""
        evaluated_at = _resolve_now(now, clock if clock is not None else self._clock)
        alerts: list[Alert] = []
        for rule in self._rules:
            runtime = self._runtimes[rule.name]
            long_rate = burn_rate(self._slo, self._series, window=rule.long_window, now=evaluated_at)
            short_rate = burn_rate(self._slo, self._series, window=rule.short_window, now=evaluated_at)
            tolerance = 1e-12
            triggered = (
                long_rate >= rule.threshold - tolerance
                and short_rate >= rule.threshold - tolerance
            )
            if triggered:
                if not runtime.firing:
                    runtime.firing = True
                    runtime.fired_at = evaluated_at
                    runtime.resolved_at = None
                runtime.below_count = 0
            elif runtime.firing:
                runtime.below_count += 1
                if runtime.below_count >= runtime.resolve_after:
                    runtime.firing = False
                    runtime.resolved_at = evaluated_at
            else:
                runtime.below_count = 0
            state = AlertState.FIRING if runtime.firing else AlertState.RESOLVED
            alerts.append(
                Alert(
                    slo_name=self._slo.name,
                    rule_name=rule.name,
                    severity=rule.severity,
                    state=state,
                    threshold=rule.threshold,
                    long_window=rule.long_window,
                    short_window=rule.short_window,
                    long_burn_rate=long_rate,
                    short_burn_rate=short_rate,
                    evaluated_at=evaluated_at,
                    fired_at=runtime.fired_at,
                    resolved_at=runtime.resolved_at if state is AlertState.RESOLVED else None,
                    consecutive_below_threshold=runtime.below_count,
                )
            )
        return alerts

    def firing_alerts(
        self,
        now: datetime | float | int | None = None,
        *,
        clock: ClockLike | None = None,
    ) -> list[Alert]:
        """Evaluate and return only firing alerts."""
        return [alert for alert in self.evaluate(now, clock=clock) if alert.firing]


__all__ = [
    "Alert",
    "AlertConfigurationError",
    "AlertEvaluator",
    "AlertRule",
    "AlertSeverity",
    "AlertState",
    "BudgetForecast",
    "BurnRateRule",
    "BurnRateSample",
    "ComplianceResult",
    "DEFAULT_ALERT_RULES",
    "ErrorBudget",
    "IndicatorType",
    "PAGE_FAST_BURN_RATE",
    "PAGE_FAST_LONG_WINDOW",
    "PAGE_FAST_SHORT_WINDOW",
    "SloDefinition",
    "SloStatus",
    "TICKET_MEDIUM_BURN_RATE",
    "TICKET_MEDIUM_LONG_WINDOW",
    "TICKET_MEDIUM_SHORT_WINDOW",
    "TICKET_SLOW_BURN_RATE",
    "TICKET_SLOW_LONG_WINDOW",
    "TICKET_SLOW_SHORT_WINDOW",
    "burn_rate",
    "burn_rate_sample",
    "calculate_error_budget",
    "compliance",
    "default_alert_rules",
    "error_budget_remaining",
    "evaluate_compliance",
    "forecast_budget_exhaustion",
    "forecast_exhaustion",
    "project_budget_exhaustion",
]

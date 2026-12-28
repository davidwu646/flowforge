"""Structured errors raised by FlowForge observability components."""

from __future__ import annotations

from collections.abc import Mapping

from ..domain import FlowForgeError


class ObservabilityError(FlowForgeError):
    """Base class for observability errors."""

    code = "OBSERVABILITY_ERROR"


class MetricsError(ObservabilityError):
    """Base class for metrics registry errors."""

    code = "METRICS_ERROR"


class MetricsValidationError(MetricsError, ValueError):
    """Raised when a metric definition, label, or value is invalid."""

    code = "METRICS_VALIDATION_ERROR"


class DuplicateMetricError(MetricsValidationError):
    """Raised when a metric name is registered more than once."""

    code = "DUPLICATE_METRIC"

    def __init__(self, metric_name: str) -> None:
        self.metric_name = metric_name
        super().__init__(
            f"Metric {metric_name!r} is already registered",
            details={"metric_name": metric_name},
        )


class CardinalityLimitError(MetricsValidationError):
    """Raised when a new label combination would exceed the series limit."""

    code = "METRIC_CARDINALITY_LIMIT"

    def __init__(
        self,
        metric_name: str,
        *,
        limit: int,
        labels: Mapping[str, str],
    ) -> None:
        self.metric_name = metric_name
        self.limit = limit
        self.labels = dict(labels)
        super().__init__(
            f"Metric {metric_name!r} reached its limit of {limit} series; "
            "refusing a new label combination",
            details={
                "metric_name": metric_name,
                "limit": limit,
                "labels": dict(labels),
            },
        )


class HealthCheckError(ObservabilityError):
    """Base class for health-check registry errors."""

    code = "HEALTH_CHECK_ERROR"


class HealthCheckValidationError(HealthCheckError, ValueError):
    """Raised when a health-check definition or result is invalid."""

    code = "HEALTH_CHECK_VALIDATION_ERROR"


class DuplicateHealthCheckError(HealthCheckError, ValueError):
    """Raised when a health-check name is registered more than once."""

    code = "DUPLICATE_HEALTH_CHECK"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(
            f"Health check {name!r} is already registered",
            details={"name": name},
        )


__all__ = [
    "CardinalityLimitError",
    "DuplicateHealthCheckError",
    "DuplicateMetricError",
    "HealthCheckError",
    "HealthCheckValidationError",
    "MetricsError",
    "MetricsValidationError",
    "ObservabilityError",
]

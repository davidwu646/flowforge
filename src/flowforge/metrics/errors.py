"""Structured errors raised by FlowForge Prometheus metrics and health checks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class MetricsError(FlowForgeError):
    """Base class for metric registry, exposition, and health errors."""

    code = "METRICS_ERROR"


class MetricValidationError(MetricsError, ValueError):
    """Raised when a metric definition, label, or value is invalid."""

    code = "METRIC_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)


class DuplicateMetricError(MetricValidationError):
    """Raised when a metric name is registered more than once."""

    code = "DUPLICATE_METRIC"

    def __init__(self, metric_name: str) -> None:
        self.metric_name = metric_name
        super().__init__(
            f"Metric {metric_name!r} is already registered",
            details={"metric_name": metric_name},
        )


class CardinalityLimitError(MetricValidationError):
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
            f"Metric {metric_name!r} reached its limit of {limit} series",
            details={
                "metric_name": metric_name,
                "limit": limit,
                "labels": dict(labels),
            },
        )


class MetricNotFoundError(MetricsError, KeyError):
    """Raised when a metric or health check is not registered."""

    code = "METRIC_NOT_FOUND"

    def __init__(self, metric_name: str) -> None:
        self.metric_name = metric_name
        super().__init__(
            f"Metric {metric_name!r} is not registered",
            details={"metric_name": metric_name},
        )


class ExpositionParseError(MetricsError, ValueError):
    """Raised when Prometheus text exposition cannot be parsed."""

    code = "EXPOSITION_PARSE_ERROR"

    def __init__(self, message: str, *, line_number: int) -> None:
        self.line_number = line_number
        super().__init__(
            f"Line {line_number}: {message}",
            details={"line_number": line_number},
        )


class HealthError(MetricsError):
    """Base class for health registry failures."""

    code = "HEALTH_ERROR"


class HealthValidationError(HealthError, ValueError):
    """Raised when a health check definition or result is invalid."""

    code = "HEALTH_VALIDATION_ERROR"


class DuplicateHealthCheckError(HealthError, ValueError):
    """Raised when a health check name is registered more than once."""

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
    "ExpositionParseError",
    "HealthError",
    "HealthValidationError",
    "MetricNotFoundError",
    "MetricValidationError",
    "MetricsError",
]

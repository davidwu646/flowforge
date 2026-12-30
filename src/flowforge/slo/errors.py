"""Structured errors for FlowForge SLO aggregation and alerting."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class SloError(FlowForgeError):
    """Base class for SLO calculation and reporting failures."""

    code = "SLO_ERROR"


class SloValidationError(ValidationError, SloError):
    """Raised when SLO definitions, metrics, or report inputs are invalid."""

    code = "SLO_VALIDATION_ERROR"


class TimeWindowError(SloValidationError):
    """Raised when a time window or timestamp is malformed."""

    code = "SLO_TIME_WINDOW_ERROR"


class BucketSeriesError(SloValidationError):
    """Raised for invalid bucket series operations or counter samples."""

    code = "SLO_BUCKET_SERIES_ERROR"


class HistogramError(SloValidationError):
    """Raised for invalid histograms, observations, or quantiles."""

    code = "SLO_HISTOGRAM_ERROR"


class AlertConfigurationError(SloValidationError):
    """Raised when alert rules are invalid or ambiguous."""

    code = "SLO_ALERT_CONFIGURATION_ERROR"


class SloNotFoundError(SloError):
    """Raised when a requested SLO or alert rule cannot be found."""

    code = "SLO_NOT_FOUND"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"SLO or rule {name!r} was not found", details={"name": name})

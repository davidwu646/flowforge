"""Prometheus-compatible metrics and health checks for FlowForge."""

from ._quantiles import (
    estimate_histogram_quantile,
    estimate_summary_quantile,
    histogram_quantile,
    summary_quantile,
)
from ._utils import (
    DEFAULT_HISTOGRAM_BUCKETS,
    DEFAULT_MAX_SERIES_PER_METRIC,
    DEFAULT_SUMMARY_QUANTILES,
    Clock,
    MetricLabels,
)
from .errors import (
    CardinalityLimitError,
    DuplicateHealthCheckError,
    DuplicateMetricError,
    ExpositionParseError,
    HealthError,
    HealthValidationError,
    MetricNotFoundError,
    MetricValidationError,
    MetricsError,
)
from .exposition import Sample, parse_exposition, render_exposition
from .health import HealthRegistry
from .registry import Counter, Enum, Gauge, Histogram, Info, MetricRegistry, Summary

__all__ = [
    "CardinalityLimitError",
    "Clock",
    "Counter",
    "DEFAULT_HISTOGRAM_BUCKETS",
    "DEFAULT_MAX_SERIES_PER_METRIC",
    "DEFAULT_SUMMARY_QUANTILES",
    "DuplicateHealthCheckError",
    "DuplicateMetricError",
    "Enum",
    "ExpositionParseError",
    "Gauge",
    "HealthError",
    "HealthRegistry",
    "HealthValidationError",
    "Histogram",
    "Info",
    "MetricLabels",
    "MetricNotFoundError",
    "MetricRegistry",
    "MetricValidationError",
    "MetricsError",
    "Sample",
    "Summary",
    "estimate_histogram_quantile",
    "estimate_summary_quantile",
    "histogram_quantile",
    "parse_exposition",
    "render_exposition",
    "summary_quantile",
]

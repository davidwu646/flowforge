"""Thread-safe counters, gauges, histograms, and Prometheus rendering."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from threading import RLock
from typing import Any, TypeAlias

from .errors import (
    CardinalityLimitError,
    DuplicateMetricError,
    MetricsValidationError,
)

MetricLabels: TypeAlias = Mapping[str, str]
LabelPair: TypeAlias = tuple[str, str]
SeriesKey: TypeAlias = tuple[LabelPair, ...]

_METRIC_NAME_PATTERN = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]*$")
_LABEL_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

DEFAULT_MAX_SERIES_PER_METRIC = 1000
DEFAULT_HISTOGRAM_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


def _validate_metric_name(name: object) -> str:
    if not isinstance(name, str) or _METRIC_NAME_PATTERN.fullmatch(name) is None:
        raise MetricsValidationError(
            "Metric name must match [A-Za-z_:][A-Za-z0-9_:]*",
            details={"field": "name", "value": repr(name)},
        )
    return name


def _validate_help_text(help_text: object) -> str:
    if not isinstance(help_text, str):
        raise MetricsValidationError(
            "Metric help text must be a string",
            details={"field": "help_text", "value_type": type(help_text).__name__},
        )
    return help_text


def _validate_label_name(name: object) -> str:
    if not isinstance(name, str) or _LABEL_NAME_PATTERN.fullmatch(name) is None:
        raise MetricsValidationError(
            "Label name must match [A-Za-z_][A-Za-z0-9_]*",
            details={"field": "label_name", "value": repr(name)},
        )
    if name.startswith("__"):
        raise MetricsValidationError(
            "Label names starting with '__' are reserved by Prometheus",
            details={"field": "label_name", "value": name},
        )
    return name


def _validate_label_names(
    label_names: Iterable[str] | None,
    *,
    metric_name: str,
    histogram: bool,
) -> tuple[str, ...] | None:
    if label_names is None:
        return None
    if isinstance(label_names, (str, bytes)) or not isinstance(label_names, Iterable):
        raise MetricsValidationError(
            "label_names must be an iterable of strings or None",
            details={
                "field": "label_names",
                "value_type": type(label_names).__name__,
            },
        )
    validated: list[str] = []
    seen: set[str] = set()
    for raw_name in label_names:
        name = _validate_label_name(raw_name)
        if histogram and name == "le":
            raise MetricsValidationError(
                "Histogram label_names must not include reserved label 'le'",
                details={"metric_name": metric_name, "label_name": name},
            )
        if name in seen:
            raise MetricsValidationError(
                f"Duplicate label name {name!r} in metric definition",
                details={"metric_name": metric_name, "label_name": name},
            )
        seen.add(name)
        validated.append(name)
    return tuple(validated)


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MetricsValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _coerce_number(
    value: object,
    *,
    field_name: str,
    nonnegative: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MetricsValidationError(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value": repr(value)},
        )
    normalized = float(value)
    if not math.isfinite(normalized):
        raise MetricsValidationError(
            f"{field_name} must be finite",
            details={"field": field_name, "value": repr(value)},
        )
    if nonnegative and normalized < 0.0:
        raise MetricsValidationError(
            f"{field_name} must be non-negative",
            details={"field": field_name, "value": normalized},
        )
    return normalized


def _collect_labels(labels: object, *, metric_name: str) -> dict[str, str]:
    if labels is None:
        return {}
    if not isinstance(labels, Mapping):
        raise MetricsValidationError(
            "labels must be a mapping of strings or None",
            details={
                "metric_name": metric_name,
                "value_type": type(labels).__name__,
            },
        )
    collected: dict[str, str] = {}
    for raw_key, raw_value in labels.items():
        key = _validate_label_name(raw_key)
        if not isinstance(raw_value, str):
            raise MetricsValidationError(
                f"Label {key!r} value must be a string",
                details={
                    "metric_name": metric_name,
                    "label_name": key,
                    "value_type": type(raw_value).__name__,
                },
            )
        collected[key] = raw_value
    return collected


def _validate_buckets(buckets: Iterable[float] | None) -> tuple[float, ...]:
    source: object = DEFAULT_HISTOGRAM_BUCKETS if buckets is None else buckets
    if isinstance(source, (str, bytes)) or not isinstance(source, Iterable):
        raise MetricsValidationError(
            "Histogram buckets must be an iterable of finite numbers",
            details={"field": "buckets", "value_type": type(source).__name__},
        )
    validated: list[float] = []
    for raw_bucket in source:
        bucket = _coerce_number(raw_bucket, field_name="bucket")
        if validated and bucket <= validated[-1]:
            raise MetricsValidationError(
                "Histogram buckets must be strictly increasing",
                details={"field": "buckets", "previous": validated[-1], "value": bucket},
            )
        validated.append(bucket)
    if not validated:
        raise MetricsValidationError(
            "Histogram buckets must contain at least one bound",
            details={"field": "buckets"},
        )
    return tuple(validated)


def _format_number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0.0 else "-Inf"
    return repr(float(value))


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


def _render_labels(
    pairs: SeriesKey,
    *,
    extra: LabelPair | None = None,
) -> str:
    rendered = list(pairs)
    if extra is not None:
        rendered.append(extra)
    if not rendered:
        return ""
    parts = [
        f'{name}="{_escape_label_value(value)}"'
        for name, value in rendered
    ]
    return "{" + ",".join(parts) + "}"


class _MetricBase:
    """Shared label-schema and cardinality handling for one metric family."""

    kind: str = "untyped"

    def __init__(
        self,
        *,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] | None,
        max_series_per_metric: int,
        lock: RLock,
    ) -> None:
        self._name = name
        self._help_text = help_text
        self._configured_label_names = label_names
        self._resolved_label_names: tuple[str, ...] | None = (
            () if label_names == () else label_names
        )
        self._max_series_per_metric = max_series_per_metric
        self._lock = lock

    @property
    def name(self) -> str:
        """Registered Prometheus metric name."""

        return self._name

    @property
    def help_text(self) -> str:
        """Human-readable metric description."""

        return self._help_text

    @property
    def label_names(self) -> tuple[str, ...]:
        """Declared or first-observed label schema."""

        with self._lock:
            return self._resolved_label_names or ()

    @property
    def max_series_per_metric(self) -> int:
        """Maximum number of distinct label combinations for this metric."""

        return self._max_series_per_metric

    def _prepare_series_key_locked(self, labels: object) -> SeriesKey:
        raw_labels = _collect_labels(labels, metric_name=self._name)

        if self._configured_label_names is not None:
            expected = set(self._configured_label_names)
            actual = set(raw_labels)
            if actual != expected:
                self._raise_label_schema_error(expected, actual, raw_labels)
            return tuple(
                (label_name, raw_labels[label_name])
                for label_name in self._configured_label_names
            )

        if self._resolved_label_names is None:
            resolved_label_names = tuple(sorted(raw_labels))
            self._resolved_label_names = resolved_label_names
        else:
            resolved_label_names = self._resolved_label_names
            expected = set(resolved_label_names)
            actual = set(raw_labels)
            if actual != expected:
                self._raise_label_schema_error(expected, actual, raw_labels)
        return tuple(
            (label_name, raw_labels[label_name])
            for label_name in resolved_label_names
        )

    def _raise_label_schema_error(
        self,
        expected: set[str],
        actual: set[str],
        raw_labels: Mapping[str, str],
    ) -> None:
        raise MetricsValidationError(
            f"Labels for metric {self._name!r} do not match its label schema",
            details={
                "metric_name": self._name,
                "expected": sorted(expected),
                "actual": sorted(actual),
                "missing": sorted(expected - actual),
                "unexpected": sorted(actual - expected),
                "labels": dict(raw_labels),
            },
        )

    def _ensure_cardinality_locked(
        self,
        series: Mapping[SeriesKey, object],
        key: SeriesKey,
    ) -> None:
        if key not in series and len(series) >= self._max_series_per_metric:
            raise CardinalityLimitError(
                self._name,
                limit=self._max_series_per_metric,
                labels=dict(key),
            )


class Counter(_MetricBase):
    """Monotonically increasing metric with optional labels."""

    kind: str = "counter"

    def __init__(
        self,
        *,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] | None,
        max_series_per_metric: int,
        lock: RLock,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            lock=lock,
        )
        self._values: dict[SeriesKey, float] = {}

    def inc(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
    ) -> float:
        """Increment the selected series by a non-negative finite amount."""

        increment = _coerce_number(amount, field_name="amount", nonnegative=True)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) + increment
            self._values[key] = value
            return value

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "help": self._help_text,
            "label_names": list(self._resolved_label_names or ()),
            "series": [
                {"labels": dict(key), "value": value}
                for key, value in sorted(self._values.items())
            ],
        }


class Gauge(_MetricBase):
    """Metric that can be set, incremented, or decremented."""

    kind: str = "gauge"

    def __init__(
        self,
        *,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] | None,
        max_series_per_metric: int,
        lock: RLock,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            lock=lock,
        )
        self._values: dict[SeriesKey, float] = {}

    def set(self, value: float, labels: MetricLabels | None = None) -> float:
        """Set the selected series to a finite value."""

        normalized = _coerce_number(value, field_name="value")
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = normalized
            return normalized

    def inc(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
    ) -> float:
        """Increase the selected series by a non-negative finite amount."""

        increment = _coerce_number(amount, field_name="amount", nonnegative=True)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) + increment
            self._values[key] = value
            return value

    def dec(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
    ) -> float:
        """Decrease the selected series by a non-negative finite amount."""

        decrement = _coerce_number(amount, field_name="amount", nonnegative=True)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) - decrement
            self._values[key] = value
            return value

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "help": self._help_text,
            "label_names": list(self._resolved_label_names or ()),
            "series": [
                {"labels": dict(key), "value": value}
                for key, value in sorted(self._values.items())
            ],
        }


@dataclass(slots=True)
class _HistogramSeries:
    bucket_counts: list[int]
    count: int = 0
    total: float = 0.0


class Histogram(_MetricBase):
    """Histogram with fixed, strictly increasing bucket bounds."""

    kind: str = "histogram"

    def __init__(
        self,
        *,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] | None,
        buckets: tuple[float, ...],
        max_series_per_metric: int,
        lock: RLock,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            lock=lock,
        )
        self._buckets = buckets
        self._series: dict[SeriesKey, _HistogramSeries] = {}

    @property
    def buckets(self) -> tuple[float, ...]:
        """Configured finite histogram bounds in ascending order."""

        return self._buckets

    def observe(self, value: float, labels: MetricLabels | None = None) -> None:
        """Record one observation and update cumulative bucket counts."""

        observation = _coerce_number(value, field_name="value")
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._series, key)
            series = self._series.get(key)
            if series is None:
                series = _HistogramSeries(bucket_counts=[0] * len(self._buckets))
                self._series[key] = series
            series.count += 1
            series.total += observation
            for index, upper_bound in enumerate(self._buckets):
                if observation <= upper_bound:
                    series.bucket_counts[index] += 1

    def _snapshot_locked(self) -> dict[str, Any]:
        samples: list[dict[str, Any]] = []
        for key, series in sorted(self._series.items()):
            buckets: list[dict[str, Any]] = [
                {"upper_bound": upper_bound, "count": count}
                for upper_bound, count in zip(self._buckets, series.bucket_counts)
            ]
            buckets.append({"upper_bound": "+Inf", "count": series.count})
            samples.append(
                {
                    "labels": dict(key),
                    "count": series.count,
                    "sum": series.total,
                    "buckets": buckets,
                }
            )
        return {
            "help": self._help_text,
            "label_names": list(self._resolved_label_names or ()),
            "buckets": list(self._buckets),
            "series": samples,
        }


class MetricsRegistry:
    """Thread-safe registry for counters, gauges, and histograms.

    Cardinality is capped per metric family. Existing label combinations remain
    writable at the cap, while a new combination raises
    :class:`CardinalityLimitError` rather than being silently dropped.
    """

    def __init__(
        self,
        *,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
    ) -> None:
        self._max_series_per_metric = _validate_positive_int(
            max_series_per_metric,
            field_name="max_series_per_metric",
        )
        self._lock = RLock()
        self._counters: dict[str, Counter] = {}
        self._gauges: dict[str, Gauge] = {}
        self._histograms: dict[str, Histogram] = {}

    @property
    def max_series_per_metric(self) -> int:
        """Maximum number of label combinations allowed per metric family."""

        return self._max_series_per_metric

    def counter(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Counter:
        """Register and return a counter metric."""

        validated_name = _validate_metric_name(name)
        validated_help = _validate_help_text(help_text)
        validated_labels = _validate_label_names(
            label_names,
            metric_name=validated_name,
            histogram=False,
        )
        metric = Counter(
            name=validated_name,
            help_text=validated_help,
            label_names=validated_labels,
            max_series_per_metric=self._max_series_per_metric,
            lock=self._lock,
        )
        self._register(validated_name, metric)
        return metric

    def gauge(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Gauge:
        """Register and return a gauge metric."""

        validated_name = _validate_metric_name(name)
        validated_help = _validate_help_text(help_text)
        validated_labels = _validate_label_names(
            label_names,
            metric_name=validated_name,
            histogram=False,
        )
        metric = Gauge(
            name=validated_name,
            help_text=validated_help,
            label_names=validated_labels,
            max_series_per_metric=self._max_series_per_metric,
            lock=self._lock,
        )
        self._register(validated_name, metric)
        return metric

    def histogram(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        buckets: Iterable[float] | None = None,
    ) -> Histogram:
        """Register and return a histogram metric with fixed buckets."""

        validated_name = _validate_metric_name(name)
        validated_help = _validate_help_text(help_text)
        validated_labels = _validate_label_names(
            label_names,
            metric_name=validated_name,
            histogram=True,
        )
        validated_buckets = _validate_buckets(buckets)
        metric = Histogram(
            name=validated_name,
            help_text=validated_help,
            label_names=validated_labels,
            buckets=validated_buckets,
            max_series_per_metric=self._max_series_per_metric,
            lock=self._lock,
        )
        self._register(validated_name, metric)
        return metric

    def _register(self, name: str, metric: _MetricBase) -> None:
        with self._lock:
            if (
                name in self._counters
                or name in self._gauges
                or name in self._histograms
            ):
                raise DuplicateMetricError(name)
            if isinstance(metric, Counter):
                self._counters[name] = metric
            elif isinstance(metric, Gauge):
                self._gauges[name] = metric
            elif isinstance(metric, Histogram):
                self._histograms[name] = metric

    def snapshot(self) -> dict[str, Any]:
        """Return an isolated, JSON-compatible snapshot of all metric families."""

        with self._lock:
            return {
                "counters": {
                    name: metric._snapshot_locked()
                    for name, metric in sorted(self._counters.items())
                },
                "gauges": {
                    name: metric._snapshot_locked()
                    for name, metric in sorted(self._gauges.items())
                },
                "histograms": {
                    name: metric._snapshot_locked()
                    for name, metric in sorted(self._histograms.items())
                },
            }

    def render_prometheus(self) -> str:
        """Render all metrics in Prometheus text exposition format."""

        with self._lock:
            lines: list[str] = []
            for name, counter in sorted(self._counters.items()):
                lines.extend(self._render_header(name, counter.help_text, "counter"))
                for key, value in sorted(counter._values.items()):
                    lines.append(
                        f"{name}{_render_labels(key)} {_format_number(value)}"
                    )

            for name, gauge in sorted(self._gauges.items()):
                lines.extend(self._render_header(name, gauge.help_text, "gauge"))
                for key, value in sorted(gauge._values.items()):
                    lines.append(
                        f"{name}{_render_labels(key)} {_format_number(value)}"
                    )

            for name, histogram in sorted(self._histograms.items()):
                lines.extend(self._render_header(name, histogram.help_text, "histogram"))
                for key, series in sorted(histogram._series.items()):
                    for upper_bound, count in zip(
                        histogram._buckets,
                        series.bucket_counts,
                    ):
                        labels = _render_labels(
                            key,
                            extra=("le", _format_number(upper_bound)),
                        )
                        lines.append(f"{name}_bucket{labels} {count}")
                    labels = _render_labels(key, extra=("le", "+Inf"))
                    lines.append(f"{name}_bucket{labels} {series.count}")
                    base_labels = _render_labels(key)
                    lines.append(
                        f"{name}_sum{base_labels} {_format_number(series.total)}"
                    )
                    lines.append(f"{name}_count{base_labels} {series.count}")

            return "\n".join(lines) + ("\n" if lines else "")

    @staticmethod
    def _render_header(name: str, help_text: str, metric_type: str) -> tuple[str, str]:
        help_line = f"# HELP {name}"
        if help_text:
            help_line = f"{help_line} {_escape_help_text(help_text)}"
        return help_line, f"# TYPE {name} {metric_type}"


__all__ = [
    "DEFAULT_HISTOGRAM_BUCKETS",
    "DEFAULT_MAX_SERIES_PER_METRIC",
    "Counter",
    "Gauge",
    "Histogram",
    "MetricsRegistry",
]

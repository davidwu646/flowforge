"""Thread-safe Prometheus-compatible metric registry and metric types."""

from __future__ import annotations

import math
import random
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, TypeAlias

from ._utils import (
    DEFAULT_HISTOGRAM_BUCKETS,
    DEFAULT_MAX_SERIES_PER_METRIC,
    DEFAULT_SUMMARY_QUANTILES,
    Clock,
    MetricLabels,
    SeriesKey,
    clock_now,
    collect_labels,
    format_number,
    validate_clock,
    validate_finite_number,
    validate_help_text,
    validate_label_names,
    validate_metric_name,
    validate_nonnegative_number,
    validate_positive_int,
)
from .errors import (
    CardinalityLimitError,
    DuplicateMetricError,
    MetricNotFoundError,
    MetricValidationError,
)
from ._quantiles import (
    estimate_histogram_quantile,
    estimate_summary_quantile,
    histogram_quantile,
    summary_quantile,
)
from .series import (
    _LabeledCounter,
    _LabeledEnum,
    _LabeledGauge,
    _LabeledHistogram,
    _LabeledInfo,
    _LabeledMetric,
    _LabeledSummary,
    _SummarySeries,
)

RandomSource: TypeAlias = Callable[[], float]
ExposedSample: TypeAlias = tuple[str, dict[str, str], float, float | None]


def _validate_quantiles(quantiles: Iterable[float] | None) -> tuple[float, ...]:
    source: object = DEFAULT_SUMMARY_QUANTILES if quantiles is None else quantiles
    if isinstance(source, (str, bytes)) or not isinstance(source, Iterable):
        raise MetricValidationError(
            "Summary quantiles must be an iterable of numbers in [0, 1]",
            details={"field": "quantiles", "value_type": type(source).__name__},
        )
    result: list[float] = []
    for raw in source:
        quantile = validate_finite_number(raw, field_name="quantile")
        if not 0.0 <= quantile <= 1.0:
            raise MetricValidationError(
                "Summary quantile must be in [0, 1]",
                details={"field": "quantiles", "value": quantile},
            )
        if result and quantile <= result[-1]:
            raise MetricValidationError(
                "Summary quantiles must be strictly increasing",
                details={"field": "quantiles", "previous": result[-1], "value": quantile},
            )
        result.append(quantile)
    return tuple(result)


def _validate_buckets(buckets: Iterable[float] | None) -> tuple[float, ...]:
    source: object = DEFAULT_HISTOGRAM_BUCKETS if buckets is None else buckets
    if isinstance(source, (str, bytes)) or not isinstance(source, Iterable):
        raise MetricValidationError(
            "Histogram buckets must be an iterable of numbers",
            details={"field": "buckets", "value_type": type(source).__name__},
        )
    result: list[float] = []
    for raw in source:
        bound = validate_finite_number(raw, field_name="bucket")
        if result and bound <= result[-1]:
            raise MetricValidationError(
                "Histogram bucket bounds must be strictly increasing",
                details={"field": "buckets", "previous": result[-1], "value": bound},
            )
        result.append(bound)
    return tuple(result)


def _validate_window_seconds(value: object) -> float | None:
    if value is None:
        return None
    normalized = validate_finite_number(value, field_name="window_seconds")
    if normalized <= 0.0:
        raise MetricValidationError(
            "window_seconds must be positive or None",
            details={"field": "window_seconds", "value": normalized},
        )
    return normalized


def _validate_random_source(value: object) -> RandomSource:
    if value is None:
        return random.random
    if not callable(value):
        raise MetricValidationError(
            "random_source must be callable or None",
            details={"field": "random_source", "value_type": type(value).__name__},
        )
    return value  # type: ignore[return-value]


def _validate_optional_timestamp(value: object) -> float | None:
    if value is None:
        return None
    return validate_finite_number(value, field_name="timestamp")


def _validate_states(states: Iterable[str]) -> tuple[str, ...]:
    if isinstance(states, (str, bytes)) or not isinstance(states, Iterable):
        raise MetricValidationError(
            "Enum states must be a non-empty iterable of strings",
            details={"field": "states", "value_type": type(states).__name__},
        )
    result: list[str] = []
    seen: set[str] = set()
    for raw in states:
        if not isinstance(raw, str) or not raw:
            raise MetricValidationError(
                "Enum state must be a non-empty string",
                details={"field": "states", "value": repr(raw)},
            )
        if raw in seen:
            raise MetricValidationError(
                f"Duplicate Enum state {raw!r}",
                details={"field": "states", "state": raw},
            )
        seen.add(raw)
        result.append(raw)
    if not result:
        raise MetricValidationError(
            "Enum states must not be empty",
            details={"field": "states"},
        )
    return tuple(result)


class _MetricBase:
    """Shared label schema, child cache, cardinality, and locking."""

    type_name = "untyped"

    def __init__(
        self,
        *,
        name: str,
        help_text: str,
        label_names: Iterable[str] | None,
        max_series_per_metric: int,
        clock: Clock | None,
    ) -> None:
        self._name = validate_metric_name(name)
        self._help_text = validate_help_text(help_text)
        self._configured_label_names = validate_label_names(
            label_names,
            reserved=self._reserved_labels(),
        )
        self._resolved_label_names: tuple[str, ...] | None = (
            () if self._configured_label_names == () else self._configured_label_names
        )
        self._max_series_per_metric = validate_positive_int(
            max_series_per_metric,
            field_name="max_series_per_metric",
        )
        self._clock = validate_clock(clock)
        self._lock = Lock()
        self._children: dict[SeriesKey, _LabeledMetric] = {}

    @classmethod
    def _reserved_labels(cls) -> tuple[str, ...]:
        return ()

    @property
    def name(self) -> str:
        return self._name

    @property
    def help_text(self) -> str:
        return self._help_text

    @property
    def type(self) -> str:
        return self.type_name

    @property
    def max_series_per_metric(self) -> int:
        return self._max_series_per_metric

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def label_names(self) -> tuple[str, ...]:
        with self._lock:
            return self._resolved_label_names or ()

    def _prepare_series_key_locked(self, labels: object) -> SeriesKey:
        raw = collect_labels(labels, metric_name=self._name)
        reserved = set(self._reserved_labels())
        for label_name in raw:
            if label_name in reserved:
                raise MetricValidationError(
                    f"Label name {label_name!r} is reserved for {self.type_name} metrics",
                    details={"metric_name": self._name, "label_name": label_name},
                )
        if self._configured_label_names is not None:
            expected = set(self._configured_label_names)
            actual = set(raw)
            if actual != expected:
                self._raise_schema_error_locked(expected, actual, raw)
            return tuple((name, raw[name]) for name in self._configured_label_names)
        if self._resolved_label_names is None:
            self._resolved_label_names = tuple(sorted(raw))
        else:
            expected = set(self._resolved_label_names)
            actual = set(raw)
            if actual != expected:
                self._raise_schema_error_locked(expected, actual, raw)
        return tuple((name, raw[name]) for name in (self._resolved_label_names or ()))

    def _raise_schema_error_locked(
        self,
        expected: set[str],
        actual: set[str],
        raw: Mapping[str, str],
    ) -> None:
        raise MetricValidationError(
            f"Labels for metric {self._name!r} do not match its label schema",
            details={
                "metric_name": self._name,
                "expected": sorted(expected),
                "actual": sorted(actual),
                "missing": sorted(expected - actual),
                "unexpected": sorted(actual - expected),
                "labels": dict(raw),
            },
        )

    def _ensure_cardinality_locked(self, series: Mapping[SeriesKey, object], key: SeriesKey) -> None:
        if key not in series and len(series) >= self._max_series_per_metric:
            raise CardinalityLimitError(
                self._name,
                limit=self._max_series_per_metric,
                labels=dict(key),
            )

    def _merge_label_arguments(
        self,
        labels: MetricLabels | None,
        kwargs: Mapping[str, str],
    ) -> dict[str, str]:
        merged = collect_labels(labels, metric_name=self._name)
        for key, value in kwargs.items():
            if key in merged:
                raise MetricValidationError(
                    f"Duplicate label {key!r}",
                    details={"metric_name": self._name, "label_name": key},
                )
            if not isinstance(value, str):
                raise MetricValidationError(
                    f"Label {key!r} value must be a string",
                    details={
                        "metric_name": self._name,
                        "label_name": key,
                        "value_type": type(value).__name__,
                    },
                )
            merged[key] = value
        return merged

    def labels(self, labels: MetricLabels | None = None, /, **kwargs: str) -> _LabeledMetric:
        """Return a cached child bound to one label combination."""

        raw = self._merge_label_arguments(labels, kwargs)
        with self._lock:
            key = self._prepare_series_key_locked(raw)
            child = self._children.get(key)
            if child is None:
                child = self._new_child(key)
                self._children[key] = child
            return child

    def _new_child(self, key: SeriesKey) -> _LabeledMetric:
        return _LabeledMetric(self, key)

    def clear(self) -> None:
        """Remove all series data while keeping cached child objects valid."""

        with self._lock:
            self._clear_locked()

    reset = clear

    def _clear_locked(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:  # pragma: no cover
        raise NotImplementedError

    def snapshot(self) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError


class Counter(_MetricBase):
    """Monotonically increasing metric with cached labeled children."""

    type_name = "counter"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._values: dict[SeriesKey, float] = {}
        self._timestamps: dict[SeriesKey, float | None] = {}

    def _new_child(self, key: SeriesKey) -> _LabeledCounter:
        return _LabeledCounter(self, key)

    def _inc_key(self, key: SeriesKey, amount: object = 1.0, timestamp: object = None) -> float:
        increment = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) + increment
            self._values[key] = value
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return value

    def inc(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> float:
        """Increment a series by a non-negative finite amount."""

        increment = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) + increment
            self._values[key] = value
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return value

    def value(self, labels: MetricLabels | None = None) -> float:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return self._values.get(key, 0.0)

    def _clear_locked(self) -> None:
        self._values.clear()
        self._timestamps.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        with self._lock:
            items = sorted(self._values.items())
            timestamps = dict(self._timestamps)
        return [
            (self._name, dict(key), value, timestamps.get(key) if include_timestamps else None)
            for key, value in items
        ]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self._name,
                "help": self._help_text,
                "type": self.type_name,
                "label_names": list(self._resolved_label_names or ()),
                "series": [
                    {"labels": dict(key), "value": value}
                    for key, value in sorted(self._values.items())
                ],
            }


class Gauge(_MetricBase):
    """Metric that can be set, incremented, decremented, or set to clock time."""

    type_name = "gauge"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._values: dict[SeriesKey, float] = {}
        self._timestamps: dict[SeriesKey, float | None] = {}

    def _new_child(self, key: SeriesKey) -> _LabeledGauge:
        return _LabeledGauge(self, key)

    def _set_key(self, key: SeriesKey, value: object, timestamp: object = None) -> float:
        number = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = number
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return number

    def set(
        self,
        value: float,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> float:
        number = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = number
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return number

    def inc(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> float:
        increment = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) + increment
            self._values[key] = value
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return value

    def dec(
        self,
        amount: float = 1.0,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> float:
        decrement = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            value = self._values.get(key, 0.0) - decrement
            self._values[key] = value
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return value

    def set_to_current_time(self, labels: MetricLabels | None = None) -> float:
        """Set a series to the current epoch time from the injected clock."""

        now = clock_now(self._clock)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = now
            self._timestamps.setdefault(key, None)
            return now

    def _set_to_current_time_key(self, key: SeriesKey) -> float:
        now = clock_now(self._clock)
        with self._lock:
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = now
            self._timestamps.setdefault(key, None)
            return now

    def value(self, labels: MetricLabels | None = None) -> float:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return self._values.get(key, 0.0)

    def _clear_locked(self) -> None:
        self._values.clear()
        self._timestamps.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        with self._lock:
            items = sorted(self._values.items())
            timestamps = dict(self._timestamps)
        return [
            (self._name, dict(key), value, timestamps.get(key) if include_timestamps else None)
            for key, value in items
        ]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self._name,
                "help": self._help_text,
                "type": self.type_name,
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
    timestamp: float | None = None


class Histogram(_MetricBase):
    """Cumulative histogram with fixed, strictly increasing bucket bounds."""

    type_name = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        buckets: Iterable[float] | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._buckets = _validate_buckets(buckets)
        self._series: dict[SeriesKey, _HistogramSeries] = {}

    @classmethod
    def _reserved_labels(cls) -> tuple[str, ...]:
        return ("le",)

    @property
    def buckets(self) -> tuple[float, ...]:
        return self._buckets

    def _new_child(self, key: SeriesKey) -> _LabeledHistogram:
        return _LabeledHistogram(self, key)

    def _observe_key(
        self,
        key: SeriesKey,
        value: object,
        timestamp: object = None,
    ) -> None:
        observation = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            self._ensure_cardinality_locked(self._series, key)
            series = self._series.get(key)
            if series is None:
                series = _HistogramSeries([0] * len(self._buckets))
                self._series[key] = series
            self._observe_series_locked(series, observation, stamp)

    def _observe_series_locked(
        self,
        series: _HistogramSeries,
        observation: float,
        stamp: float | None,
    ) -> None:
        series.count += 1
        series.total += observation
        start = bisect_left(self._buckets, observation)
        for index in range(start, len(series.bucket_counts)):
            series.bucket_counts[index] += 1
        if stamp is not None:
            series.timestamp = stamp

    def observe(
        self,
        value: float,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> None:
        observation = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._series, key)
            series = self._series.get(key)
            if series is None:
                series = _HistogramSeries([0] * len(self._buckets))
                self._series[key] = series
            self._observe_series_locked(series, observation, stamp)

    def _series_for_key_locked(self, key: SeriesKey) -> _HistogramSeries | None:
        return self._series.get(key)

    def count(self, labels: MetricLabels | None = None) -> int:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            series = self._series.get(key)
            return series.count if series is not None else 0

    def sum(self, labels: MetricLabels | None = None) -> float:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            series = self._series.get(key)
            return series.total if series is not None else 0.0

    def _distributions_for_key_locked(
        self,
        key: SeriesKey,
    ) -> list[tuple[float, int]]:
        series = self._series.get(key)
        if series is None:
            return [(bound, 0) for bound in self._buckets] + [(math.inf, 0)]
        return list(zip(self._buckets, series.bucket_counts, strict=True)) + [
            (math.inf, series.count)
        ]

    def bucket_counts(self, labels: MetricLabels | None = None) -> tuple[tuple[float, int], ...]:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return tuple(self._distributions_for_key_locked(key))

    def quantile(self, quantile: float, labels: MetricLabels | None = None) -> float | None:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            distributions = self._distributions_for_key_locked(key)
        return estimate_histogram_quantile(quantile, distributions)

    def p50(self, labels: MetricLabels | None = None) -> float | None:
        return self.quantile(0.50, labels)

    def p90(self, labels: MetricLabels | None = None) -> float | None:
        return self.quantile(0.90, labels)

    def p95(self, labels: MetricLabels | None = None) -> float | None:
        return self.quantile(0.95, labels)

    def p99(self, labels: MetricLabels | None = None) -> float | None:
        return self.quantile(0.99, labels)

    def percentiles(self, labels: MetricLabels | None = None) -> dict[str, float | None]:
        return {name: self.quantile(q, labels) for name, q in (("p50", 0.50), ("p90", 0.90), ("p95", 0.95), ("p99", 0.99))}

    def _clear_locked(self) -> None:
        self._series.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        with self._lock:
            items = sorted(self._series.items())
            buckets = self._buckets
        samples: list[ExposedSample] = []
        for key, series in items:
            stamp = series.timestamp if include_timestamps else None
            for bound, cumulative in zip(buckets, series.bucket_counts, strict=True):
                labels = dict(key)
                labels["le"] = format_number(bound)
                samples.append((f"{self._name}_bucket", labels, float(cumulative), stamp))
            inf_labels = dict(key)
            inf_labels["le"] = "+Inf"
            samples.append((f"{self._name}_bucket", inf_labels, float(series.count), stamp))
            samples.append((f"{self._name}_sum", dict(key), series.total, stamp))
            samples.append((f"{self._name}_count", dict(key), float(series.count), stamp))
        return samples

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            series_items = sorted(self._series.items())
            buckets = self._buckets
        rendered: list[dict[str, Any]] = []
        for key, series in series_items:
            bucket_rows: list[dict[str, Any]] = [
                {"upper_bound": bound, "count": count}
                for bound, count in zip(buckets, series.bucket_counts, strict=True)
            ]
            bucket_rows.append({"upper_bound": "+Inf", "count": series.count})
            rendered.append(
                {
                    "labels": dict(key),
                    "count": series.count,
                    "sum": series.total,
                    "buckets": bucket_rows,
                }
            )
        return {
            "name": self._name,
            "help": self._help_text,
            "type": self.type_name,
            "label_names": list(self._resolved_label_names or ()),
            "buckets": list(buckets),
            "series": rendered,
        }


@dataclass(slots=True)
class _SummarySeries:
    count: int = 0
    total: float = 0.0
    samples: list[tuple[float, float]] = field(default_factory=list)
    seen: int = 0
    timestamp: float | None = None


class Summary(_MetricBase):
    """Windowed summary with reservoir-sampled approximate quantiles."""

    type_name = "summary"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        quantiles: Iterable[float] | None = None,
        window_seconds: float | None = 600.0,
        max_samples: int = 256,
        random_source: RandomSource | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._quantiles = _validate_quantiles(quantiles)
        self._window_seconds = _validate_window_seconds(window_seconds)
        self._max_samples = validate_positive_int(max_samples, field_name="max_samples")
        self._random_source = _validate_random_source(random_source)
        self._series: dict[SeriesKey, _SummarySeries] = {}

    @classmethod
    def _reserved_labels(cls) -> tuple[str, ...]:
        return ("quantile",)

    @property
    def quantiles_declared(self) -> tuple[float, ...]:
        return self._quantiles

    @property
    def window_seconds(self) -> float | None:
        return self._window_seconds

    @property
    def max_samples(self) -> int:
        return self._max_samples

    def _new_child(self, key: SeriesKey) -> _LabeledSummary:
        return _LabeledSummary(self, key)

    def _observe_series_locked(
        self,
        series: _SummarySeries,
        observation: float,
        stamp: float,
    ) -> None:
        series.count += 1
        series.total += observation
        if self._window_seconds is not None:
            cutoff = stamp - self._window_seconds
            series.samples = [item for item in series.samples if item[0] > cutoff]
        if len(series.samples) < self._max_samples:
            series.samples.append((stamp, observation))
        else:
            series.seen += 1
            draw = self._random_source()
            if (
                isinstance(draw, bool)
                or not isinstance(draw, (int, float))
                or not math.isfinite(float(draw))
                or not 0.0 <= float(draw) < 1.0
            ):
                raise MetricValidationError(
                    "random_source must return a finite number in [0, 1)",
                    details={"field": "random_source", "value": repr(draw)},
                )
            index = int(float(draw) * series.seen)
            if index < self._max_samples:
                series.samples[index] = (stamp, observation)
        series.timestamp = stamp

    def _observe_key(self, key: SeriesKey, value: object, timestamp: object = None) -> None:
        observation = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        now = clock_now(self._clock) if stamp is None else stamp
        with self._lock:
            self._ensure_cardinality_locked(self._series, key)
            series = self._series.get(key)
            if series is None:
                series = _SummarySeries()
                self._series[key] = series
            self._observe_series_locked(series, observation, now)

    def observe(
        self,
        value: float,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> None:
        observation = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        now = clock_now(self._clock) if stamp is None else stamp
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._series, key)
            series = self._series.get(key)
            if series is None:
                series = _SummarySeries()
                self._series[key] = series
            self._observe_series_locked(series, observation, now)

    def _active_values_locked(self, series: _SummarySeries | None, now: float) -> list[float]:
        if series is None:
            return []
        if self._window_seconds is None:
            return [value for _, value in series.samples]
        cutoff = now - self._window_seconds
        return [value for stamp, value in series.samples if stamp > cutoff]

    def count(self, labels: MetricLabels | None = None) -> int:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            series = self._series.get(key)
            return series.count if series is not None else 0

    def sum(self, labels: MetricLabels | None = None) -> float:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            series = self._series.get(key)
            return series.total if series is not None else 0.0

    def active_sample_count(self, labels: MetricLabels | None = None) -> int:
        now = clock_now(self._clock)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return len(self._active_values_locked(self._series.get(key), now))

    def quantile(self, quantile: float, labels: MetricLabels | None = None) -> float | None:
        q = validate_finite_number(quantile, field_name="quantile")
        now = clock_now(self._clock)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            values = self._active_values_locked(self._series.get(key), now)
        return estimate_summary_quantile(q, values)

    def quantiles(self, labels: MetricLabels | None = None) -> dict[str, float | None]:
        now = clock_now(self._clock)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            values = self._active_values_locked(self._series.get(key), now)
        return {
            format_number(q): estimate_summary_quantile(q, values)
            for q in self._quantiles
        }

    def _clear_locked(self) -> None:
        self._series.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        now = clock_now(self._clock)
        with self._lock:
            items = sorted(self._series.items())
            quantile_items = []
            for key, series in items:
                values = self._active_values_locked(series, now)
                quantile_items.append(
                    (key, series, [estimate_summary_quantile(q, values) for q in self._quantiles])
                )
        samples: list[ExposedSample] = []
        for key, series, estimates in quantile_items:
            stamp = series.timestamp if include_timestamps else None
            for quantile, estimate in zip(self._quantiles, estimates, strict=True):
                labels = dict(key)
                labels["quantile"] = format_number(quantile)
                samples.append(
                    (self._name, labels, math.nan if estimate is None else estimate, stamp)
                )
            samples.append((f"{self._name}_sum", dict(key), series.total, stamp))
            samples.append((f"{self._name}_count", dict(key), float(series.count), stamp))
        return samples

    def snapshot(self) -> dict[str, Any]:
        now = clock_now(self._clock)
        with self._lock:
            items = sorted(self._series.items())
            rows = []
            for key, series in items:
                values = self._active_values_locked(series, now)
                rows.append(
                    {
                        "labels": dict(key),
                        "count": series.count,
                        "sum": series.total,
                        "active_samples": len(values),
                        "quantiles": {
                            format_number(q): estimate_summary_quantile(q, values)
                            for q in self._quantiles
                        },
                    }
                )
        return {
            "name": self._name,
            "help": self._help_text,
            "type": self.type_name,
            "label_names": list(self._resolved_label_names or ()),
            "quantiles": [format_number(q) for q in self._quantiles],
            "window_seconds": self._window_seconds,
            "series": rows,
        }


class Info(_MetricBase):
    """Info-style metric carrying descriptive labels (usually with value 1)."""

    type_name = "info"

    def __init__(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._values: dict[SeriesKey, float] = {}
        self._timestamps: dict[SeriesKey, float | None] = {}

    def _new_child(self, key: SeriesKey) -> _LabeledInfo:
        return _LabeledInfo(self, key)

    def _set_key(self, key: SeriesKey, value: object, timestamp: object = None) -> float:
        number = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = number
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return number

    def set(
        self,
        labels: MetricLabels | None = None,
        *,
        value: float = 1.0,
        timestamp: float | None = None,
    ) -> float:
        number = validate_finite_number(value, field_name="value")
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = number
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return number

    def value(self, labels: MetricLabels | None = None) -> float:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return self._values.get(key, 0.0)

    def _clear_locked(self) -> None:
        self._values.clear()
        self._timestamps.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        with self._lock:
            items = sorted(self._values.items())
            timestamps = dict(self._timestamps)
        return [
            (self._name, dict(key), value, timestamps.get(key) if include_timestamps else None)
            for key, value in items
        ]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self._name,
                "help": self._help_text,
                "type": self.type_name,
                "label_names": list(self._resolved_label_names or ()),
                "series": [
                    {"labels": dict(key), "value": value}
                    for key, value in sorted(self._values.items())
                ],
            }


class Enum(_MetricBase):
    """Stateset-style metric whose active state is exposed as 1 and others as 0."""

    type_name = "stateset"

    def __init__(
        self,
        name: str,
        states: Iterable[str],
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            name=name,
            help_text=help_text,
            label_names=label_names,
            max_series_per_metric=max_series_per_metric,
            clock=clock,
        )
        self._states = _validate_states(states)
        self._values: dict[SeriesKey, str] = {}
        self._timestamps: dict[SeriesKey, float | None] = {}

    @classmethod
    def _reserved_labels(cls) -> tuple[str, ...]:
        return ("state",)

    @property
    def states(self) -> tuple[str, ...]:
        return self._states

    def _new_child(self, key: SeriesKey) -> _LabeledEnum:
        return _LabeledEnum(self, key)

    def _validate_state(self, state: object) -> str:
        if not isinstance(state, str) or state not in self._states:
            raise MetricValidationError(
                f"Unknown Enum state {state!r}; expected one of {list(self._states)}",
                details={"field": "state", "value": repr(state), "states": list(self._states)},
            )
        return state

    def _set_key(self, key: SeriesKey, state: object, timestamp: object = None) -> str:
        validated = self._validate_state(state)
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = validated
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return validated

    def set(
        self,
        state: str,
        labels: MetricLabels | None = None,
        *,
        timestamp: float | None = None,
    ) -> str:
        validated = self._validate_state(state)
        stamp = _validate_optional_timestamp(timestamp)
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            self._ensure_cardinality_locked(self._values, key)
            self._values[key] = validated
            if stamp is not None or key not in self._timestamps:
                self._timestamps[key] = stamp
            return validated

    def state(self, labels: MetricLabels | None = None) -> str | None:
        with self._lock:
            key = self._prepare_series_key_locked(labels)
            return self._values.get(key)

    def _clear_locked(self) -> None:
        self._values.clear()
        self._timestamps.clear()

    def _expose_samples(self, *, include_timestamps: bool) -> list[ExposedSample]:
        with self._lock:
            items = sorted(self._values.items())
            timestamps = dict(self._timestamps)
        samples: list[ExposedSample] = []
        for key, active in items:
            stamp = timestamps.get(key) if include_timestamps else None
            for state in self._states:
                labels = dict(key)
                labels["state"] = state
                samples.append(
                    (self._name, labels, 1.0 if state == active else 0.0, stamp)
                )
        return samples

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self._name,
                "help": self._help_text,
                "type": self.type_name,
                "label_names": list(self._resolved_label_names or ()),
                "states": list(self._states),
                "series": [
                    {"labels": dict(key), "state": state}
                    for key, state in sorted(self._values.items())
                ],
            }


class _LabeledMetric:
    """Cached child metric bound to an immutable label combination."""

    def __init__(self, parent: _MetricBase, key: SeriesKey) -> None:
        self._parent = parent
        self._key = key

    @property
    def parent(self) -> _MetricBase:
        return self._parent

    @property
    def labels(self) -> dict[str, str]:
        return dict(self._key)

    @property
    def name(self) -> str:
        return self._parent.name


class _LabeledCounter(_LabeledMetric):
    _parent: Counter

    def __init__(self, parent: Counter, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def inc(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        return self._parent._inc_key(self._key, amount, timestamp)

    def value(self) -> float:
        with self._parent._lock:
            return self._parent._values.get(self._key, 0.0)


class _LabeledGauge(_LabeledMetric):
    _parent: Gauge

    def __init__(self, parent: Gauge, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def set(self, value: float, *, timestamp: float | None = None) -> float:
        return self._parent._set_key(self._key, value, timestamp)

    def inc(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        increment = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        parent = self._parent
        with parent._lock:
            parent._ensure_cardinality_locked(parent._values, self._key)
            value = parent._values.get(self._key, 0.0) + increment
            parent._values[self._key] = value
            if stamp is not None or self._key not in parent._timestamps:
                parent._timestamps[self._key] = stamp
            return value

    def dec(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        decrement = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_optional_timestamp(timestamp)
        parent = self._parent
        with parent._lock:
            parent._ensure_cardinality_locked(parent._values, self._key)
            value = parent._values.get(self._key, 0.0) - decrement
            parent._values[self._key] = value
            if stamp is not None or self._key not in parent._timestamps:
                parent._timestamps[self._key] = stamp
            return value

    def set_to_current_time(self) -> float:
        return self._parent._set_to_current_time_key(self._key)

    def value(self) -> float:
        with self._parent._lock:
            return self._parent._values.get(self._key, 0.0)


class _LabeledHistogram(_LabeledMetric):
    _parent: Histogram

    def __init__(self, parent: Histogram, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def observe(self, value: float, *, timestamp: float | None = None) -> None:
        self._parent._observe_key(self._key, value, timestamp)

    def count(self) -> int:
        with self._parent._lock:
            series = self._parent._series_for_key_locked(self._key)
            return series.count if series is not None else 0

    def sum(self) -> float:
        with self._parent._lock:
            series = self._parent._series_for_key_locked(self._key)
            return series.total if series is not None else 0.0

    def bucket_counts(self) -> tuple[tuple[float, int], ...]:
        with self._parent._lock:
            return tuple(self._parent._distributions_for_key_locked(self._key))

    def quantile(self, quantile: float) -> float | None:
        with self._parent._lock:
            distributions = self._parent._distributions_for_key_locked(self._key)
        return estimate_histogram_quantile(quantile, distributions)


class _LabeledSummary(_LabeledMetric):
    _parent: Summary

    def __init__(self, parent: Summary, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def observe(self, value: float, *, timestamp: float | None = None) -> None:
        self._parent._observe_key(self._key, value, timestamp)

    def _active_values(self) -> list[float]:
        now = clock_now(self._parent._clock)
        with self._parent._lock:
            return self._parent._active_values_locked(
                self._parent._series.get(self._key), now
            )

    def count(self) -> int:
        with self._parent._lock:
            series = self._parent._series.get(self._key)
            return series.count if series is not None else 0

    def sum(self) -> float:
        with self._parent._lock:
            series = self._parent._series.get(self._key)
            return series.total if series is not None else 0.0

    def active_sample_count(self) -> int:
        return len(self._active_values())

    def quantile(self, quantile: float) -> float | None:
        return estimate_summary_quantile(quantile, self._active_values())

    def quantiles(self) -> dict[str, float | None]:
        values = self._active_values()
        return {
            format_number(q): estimate_summary_quantile(q, values)
            for q in self._parent._quantiles
        }


class _LabeledInfo(_LabeledMetric):
    _parent: Info

    def __init__(self, parent: Info, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def set(self, *, value: float = 1.0, timestamp: float | None = None) -> float:
        return self._parent._set_key(self._key, value, timestamp)

    def value(self) -> float:
        with self._parent._lock:
            return self._parent._values.get(self._key, 0.0)


class _LabeledEnum(_LabeledMetric):
    _parent: Enum

    def __init__(self, parent: Enum, key: SeriesKey) -> None:
        super().__init__(parent, key)

    def set(self, state: str, *, timestamp: float | None = None) -> str:
        return self._parent._set_key(self._key, state, timestamp)

    def state(self) -> str | None:
        with self._parent._lock:
            return self._parent._values.get(self._key)


class MetricRegistry:
    """Thread-safe registry for Prometheus-compatible metric families."""

    def __init__(
        self,
        *,
        max_series_per_metric: int = DEFAULT_MAX_SERIES_PER_METRIC,
        clock: Clock | None = None,
    ) -> None:
        self._max_series_per_metric = validate_positive_int(
            max_series_per_metric,
            field_name="max_series_per_metric",
        )
        self._clock = validate_clock(clock)
        self._lock = Lock()
        self._metrics: dict[str, _MetricBase] = {}

    @property
    def max_series_per_metric(self) -> int:
        return self._max_series_per_metric

    @property
    def clock(self) -> Clock:
        return self._clock

    def register(self, metric: _MetricBase) -> _MetricBase:
        if not isinstance(metric, _MetricBase):
            raise MetricValidationError(
                "metric must be a metric instance",
                details={"value_type": type(metric).__name__},
            )
        with self._lock:
            if metric.name in self._metrics:
                raise DuplicateMetricError(metric.name)
            self._metrics[metric.name] = metric
        return metric

    def unregister(self, name: str) -> bool:
        validated = validate_metric_name(name)
        with self._lock:
            return self._metrics.pop(validated, None) is not None

    def get(self, name: str) -> _MetricBase:
        validated = validate_metric_name(name)
        with self._lock:
            metric = self._metrics.get(validated)
        if metric is None:
            raise MetricNotFoundError(validated)
        return metric

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._metrics))

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._metrics

    def __len__(self) -> int:
        with self._lock:
            return len(self._metrics)

    def clear(self) -> None:
        with self._lock:
            self._metrics.clear()

    def counter(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Counter:
        return self.register(
            Counter(
                name,
                help_text,
                label_names=label_names,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def gauge(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Gauge:
        return self.register(
            Gauge(
                name,
                help_text,
                label_names=label_names,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def histogram(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        buckets: Iterable[float] | None = None,
    ) -> Histogram:
        return self.register(
            Histogram(
                name,
                help_text,
                label_names=label_names,
                buckets=buckets,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def summary(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
        quantiles: Iterable[float] | None = None,
        window_seconds: float | None = 600.0,
        max_samples: int = 256,
        random_source: RandomSource | None = None,
    ) -> Summary:
        return self.register(
            Summary(
                name,
                help_text,
                label_names=label_names,
                quantiles=quantiles,
                window_seconds=window_seconds,
                max_samples=max_samples,
                random_source=random_source,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def info(
        self,
        name: str,
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Info:
        return self.register(
            Info(
                name,
                help_text,
                label_names=label_names,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def enum(
        self,
        name: str,
        states: Iterable[str],
        help_text: str = "",
        *,
        label_names: Iterable[str] | None = None,
    ) -> Enum:
        return self.register(
            Enum(
                name,
                states,
                help_text,
                label_names=label_names,
                max_series_per_metric=self._max_series_per_metric,
                clock=self._clock,
            )
        )  # type: ignore[return-value]

    def metric_items(self) -> tuple[tuple[str, _MetricBase], ...]:
        with self._lock:
            return tuple(sorted(self._metrics.items()))

    def snapshot(self) -> dict[str, Any]:
        return {
            "metrics": {
                name: metric.snapshot() for name, metric in self.metric_items()
            }
        }

    def render_prometheus(
        self,
        *,
        openmetrics: bool = False,
        include_timestamps: bool = False,
    ) -> str:
        from .exposition import render_exposition

        return render_exposition(
            self,
            openmetrics=openmetrics,
            include_timestamps=include_timestamps,
        )


__all__ = [
    "DEFAULT_HISTOGRAM_BUCKETS",
    "DEFAULT_MAX_SERIES_PER_METRIC",
    "DEFAULT_SUMMARY_QUANTILES",
    "Clock",
    "Counter",
    "Enum",
    "Gauge",
    "Histogram",
    "Info",
    "MetricRegistry",
    "RandomSource",
    "Summary",
    "estimate_histogram_quantile",
    "estimate_summary_quantile",
    "histogram_quantile",
    "summary_quantile",
]

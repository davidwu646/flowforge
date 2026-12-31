"""Child series wrappers and internal per-series containers for metrics."""

from __future__ import annotations

from dataclasses import dataclass, field

from ._quantiles import estimate_histogram_quantile, estimate_summary_quantile
from ._utils import (
    SeriesKey,
    clock_now,
    format_number,
    validate_finite_number,
    validate_nonnegative_number,
)


def _validate_timestamp(value: object) -> float | None:
    if value is None:
        return None
    return validate_finite_number(value, field_name="timestamp")


@dataclass(slots=True)
class _SummarySeries:
    count: int = 0
    total: float = 0.0
    samples: list[tuple[float, float]] = field(default_factory=list)
    seen: int = 0
    timestamp: float | None = None


class _LabeledMetric:
    def __init__(self, parent: object, key: SeriesKey) -> None:
        self._parent = parent
        self._key = key

    @property
    def parent(self) -> object:
        return self._parent

    @property
    def labels(self) -> dict[str, str]:
        return dict(self._key)

    @property
    def name(self) -> str:
        return self._parent.name  # type: ignore[attr-defined]


class _LabeledCounter(_LabeledMetric):
    def inc(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        return self._parent._inc_key(self._key, amount, timestamp)  # type: ignore[attr-defined]

    def value(self) -> float:
        with self._parent._lock:  # type: ignore[attr-defined]
            return self._parent._values.get(self._key, 0.0)  # type: ignore[attr-defined]


class _LabeledGauge(_LabeledMetric):
    def set(self, value: float, *, timestamp: float | None = None) -> float:
        return self._parent._set_key(self._key, value, timestamp)  # type: ignore[attr-defined]

    def inc(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        increment = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_timestamp(timestamp)
        parent = self._parent
        with parent._lock:  # type: ignore[attr-defined]
            parent._ensure_cardinality_locked(parent._values, self._key)  # type: ignore[attr-defined]
            value = parent._values.get(self._key, 0.0) + increment  # type: ignore[attr-defined]
            parent._values[self._key] = value  # type: ignore[attr-defined]
            if stamp is not None or self._key not in parent._timestamps:  # type: ignore[attr-defined]
                parent._timestamps[self._key] = stamp  # type: ignore[attr-defined]
            return value

    def dec(self, amount: float = 1.0, *, timestamp: float | None = None) -> float:
        decrement = validate_nonnegative_number(amount, field_name="amount")
        stamp = _validate_timestamp(timestamp)
        parent = self._parent
        with parent._lock:  # type: ignore[attr-defined]
            parent._ensure_cardinality_locked(parent._values, self._key)  # type: ignore[attr-defined]
            value = parent._values.get(self._key, 0.0) - decrement  # type: ignore[attr-defined]
            parent._values[self._key] = value  # type: ignore[attr-defined]
            if stamp is not None or self._key not in parent._timestamps:  # type: ignore[attr-defined]
                parent._timestamps[self._key] = stamp  # type: ignore[attr-defined]
            return value

    def set_to_current_time(self) -> float:
        return self._parent._set_to_current_time_key(self._key)  # type: ignore[attr-defined]

    def value(self) -> float:
        with self._parent._lock:  # type: ignore[attr-defined]
            return self._parent._values.get(self._key, 0.0)  # type: ignore[attr-defined]


class _LabeledHistogram(_LabeledMetric):
    def observe(self, value: float, *, timestamp: float | None = None) -> None:
        self._parent._observe_key(self._key, value, timestamp)  # type: ignore[attr-defined]

    def count(self) -> int:
        with self._parent._lock:  # type: ignore[attr-defined]
            series = self._parent._series_for_key_locked(self._key)  # type: ignore[attr-defined]
            return series.count if series is not None else 0

    def sum(self) -> float:
        with self._parent._lock:  # type: ignore[attr-defined]
            series = self._parent._series_for_key_locked(self._key)  # type: ignore[attr-defined]
            return series.total if series is not None else 0.0

    def bucket_counts(self) -> tuple[tuple[float, int], ...]:
        with self._parent._lock:  # type: ignore[attr-defined]
            return tuple(self._parent._distributions_for_key_locked(self._key))  # type: ignore[attr-defined]

    def quantile(self, quantile: float) -> float | None:
        with self._parent._lock:  # type: ignore[attr-defined]
            distributions = self._parent._distributions_for_key_locked(self._key)  # type: ignore[attr-defined]
        return estimate_histogram_quantile(quantile, distributions)


class _LabeledSummary(_LabeledMetric):
    def observe(self, value: float, *, timestamp: float | None = None) -> None:
        self._parent._observe_key(self._key, value, timestamp)  # type: ignore[attr-defined]

    def _active_values(self) -> list[float]:
        now = clock_now(self._parent._clock)  # type: ignore[attr-defined]
        with self._parent._lock:  # type: ignore[attr-defined]
            return self._parent._active_values_locked(  # type: ignore[attr-defined]
                self._parent._series.get(self._key), now  # type: ignore[attr-defined]
            )

    def count(self) -> int:
        with self._parent._lock:  # type: ignore[attr-defined]
            series = self._parent._series.get(self._key)  # type: ignore[attr-defined]
            return series.count if series is not None else 0

    def sum(self) -> float:
        with self._parent._lock:  # type: ignore[attr-defined]
            series = self._parent._series.get(self._key)  # type: ignore[attr-defined]
            return series.total if series is not None else 0.0

    def active_sample_count(self) -> int:
        return len(self._active_values())

    def quantile(self, quantile: float) -> float | None:
        return estimate_summary_quantile(quantile, self._active_values())

    def quantiles(self) -> dict[str, float | None]:
        values = self._active_values()
        return {
            format_number(q): estimate_summary_quantile(q, values)
            for q in self._parent._quantiles  # type: ignore[attr-defined]
        }


class _LabeledInfo(_LabeledMetric):
    def set(self, *, value: float = 1.0, timestamp: float | None = None) -> float:
        return self._parent._set_key(self._key, value, timestamp)  # type: ignore[attr-defined]

    def value(self) -> float:
        with self._parent._lock:  # type: ignore[attr-defined]
            return self._parent._values.get(self._key, 0.0)  # type: ignore[attr-defined]


class _LabeledEnum(_LabeledMetric):
    def set(self, state: str, *, timestamp: float | None = None) -> str:
        return self._parent._set_key(self._key, state, timestamp)  # type: ignore[attr-defined]

    def state(self) -> str | None:
        with self._parent._lock:  # type: ignore[attr-defined]
            return self._parent._values.get(self._key)  # type: ignore[attr-defined]


__all__ = [
    "_LabeledCounter",
    "_LabeledEnum",
    "_LabeledGauge",
    "_LabeledHistogram",
    "_LabeledInfo",
    "_LabeledMetric",
    "_LabeledSummary",
    "_SummarySeries",
]

"""Pure histogram and summary quantile estimation functions."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from ._utils import validate_finite_number
from .errors import MetricValidationError


def estimate_histogram_quantile(
    quantile: float,
    buckets: Sequence[tuple[float, int]] | Mapping[float, int],
) -> float | None:
    """Estimate a quantile from cumulative histogram buckets via interpolation.

    ``buckets`` contains cumulative ``(upper_bound, count)`` pairs. An optional
    final ``(+Inf, count)`` bucket may be supplied; interpolation in that bucket
    reuses the width of the last finite bucket. Returns ``None`` for an empty
    histogram.
    """

    q = validate_finite_number(quantile, field_name="quantile")
    if not 0.0 <= q <= 1.0:
        raise MetricValidationError(
            "quantile must be in [0, 1]",
            details={"field": "quantile", "value": q},
        )
    items = list(buckets.items()) if isinstance(buckets, Mapping) else list(buckets)
    finite: list[tuple[float, int]] = []
    total_inf: int | None = None
    previous_count = 0
    for raw_bound, raw_count in items:
        if raw_bound == math.inf:
            bound = math.inf
        else:
            bound = validate_finite_number(raw_bound, field_name="upper_bound")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            raise MetricValidationError(
                "bucket count must be a non-negative integer",
                details={"field": "count", "value": repr(raw_count)},
            )
        if raw_count < previous_count:
            raise MetricValidationError(
                "bucket counts must be cumulative and non-decreasing",
                details={"bound": bound, "previous": previous_count, "count": raw_count},
            )
        previous_count = raw_count
        if bound == math.inf:
            total_inf = raw_count
            continue
        if finite and bound <= finite[-1][0]:
            raise MetricValidationError(
                "bucket upper bounds must be strictly increasing",
                details={"bound": bound, "previous": finite[-1][0]},
            )
        finite.append((bound, raw_count))
    total = total_inf if total_inf is not None else (finite[-1][1] if finite else 0)
    if total <= 0:
        return None
    if q == 0.0 or not finite:
        return 0.0
    target = q * total
    for index, (upper_bound, cumulative) in enumerate(finite):
        if cumulative >= target or index == len(finite) - 1:
            lower_bound = finite[index - 1][0] if index > 0 else 0.0
            lower_count = finite[index - 1][1] if index > 0 else 0
            bucket_count = cumulative - lower_count
            if bucket_count <= 0:
                return upper_bound
            fraction = min(1.0, max(0.0, (target - lower_count) / bucket_count))
            return lower_bound + (upper_bound - lower_bound) * fraction
    return finite[-1][0]


def estimate_summary_quantile(quantile: float, samples: Sequence[float]) -> float | None:
    """Estimate a quantile from samples with linear interpolation."""

    q = validate_finite_number(quantile, field_name="quantile")
    if not 0.0 <= q <= 1.0:
        raise MetricValidationError(
            "quantile must be in [0, 1]",
            details={"field": "quantile", "value": q},
        )
    values = sorted(validate_finite_number(value, field_name="sample") for value in samples)
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    position = q * (len(values) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    fraction = position - lower
    return values[lower] + (values[upper] - values[lower]) * fraction


histogram_quantile = estimate_histogram_quantile
summary_quantile = estimate_summary_quantile


__all__ = [
    "estimate_histogram_quantile",
    "estimate_summary_quantile",
    "histogram_quantile",
    "summary_quantile",
]

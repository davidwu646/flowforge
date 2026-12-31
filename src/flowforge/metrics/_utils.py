"""Shared validation, label, and Prometheus formatting helpers."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeAlias

from .errors import MetricValidationError

MetricLabels: TypeAlias = Mapping[str, str]
LabelPair: TypeAlias = tuple[str, str]
SeriesKey: TypeAlias = tuple[LabelPair, ...]
Clock: TypeAlias = Callable[[], float]

METRIC_NAME_PATTERN = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]*$")
LABEL_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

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
DEFAULT_SUMMARY_QUANTILES: tuple[float, ...] = (0.5, 0.9, 0.99)


def _error(message: str, **details: Any) -> MetricValidationError:
    return MetricValidationError(message, details=details)


def validate_metric_name(name: object) -> str:
    if not isinstance(name, str) or METRIC_NAME_PATTERN.fullmatch(name) is None:
        raise _error(
            "Metric name must match [a-zA-Z_:][a-zA-Z0-9_:]*",
            field="name",
            value=repr(name),
        )
    return name


def validate_help_text(help_text: object) -> str:
    if not isinstance(help_text, str):
        raise _error(
            "Metric help text must be a string",
            field="help_text",
            value_type=type(help_text).__name__,
        )
    return help_text


def validate_label_name(name: object, *, reserved: Iterable[str] = ()) -> str:
    if not isinstance(name, str) or LABEL_NAME_PATTERN.fullmatch(name) is None:
        raise _error(
            "Label name must match [A-Za-z_][A-Za-z0-9_]*",
            field="label_name",
            value=repr(name),
        )
    if name.startswith("__") or name in reserved:
        raise _error(
            f"Label name {name!r} is reserved",
            field="label_name",
            label_name=name,
        )
    return name


def validate_label_names(
    label_names: Iterable[str] | None,
    *,
    reserved: Iterable[str] = (),
) -> tuple[str, ...] | None:
    if label_names is None:
        return None
    if isinstance(label_names, (str, bytes)) or not isinstance(label_names, Iterable):
        raise _error(
            "label_names must be an iterable of strings or None",
            field="label_names",
            value_type=type(label_names).__name__,
        )
    reserved_set = set(reserved)
    result: list[str] = []
    seen: set[str] = set()
    for raw_name in label_names:
        name = validate_label_name(raw_name, reserved=reserved_set)
        if name in seen:
            raise _error(
                f"Duplicate label name {name!r} in metric definition",
                field="label_names",
                label_name=name,
            )
        seen.add(name)
        result.append(name)
    return tuple(result)


def collect_labels(labels: object, *, metric_name: str) -> dict[str, str]:
    if labels is None:
        return {}
    if not isinstance(labels, Mapping):
        raise _error(
            "labels must be a mapping of strings or None",
            metric_name=metric_name,
            value_type=type(labels).__name__,
        )
    collected: dict[str, str] = {}
    for raw_key, raw_value in labels.items():
        key = validate_label_name(raw_key)
        if not isinstance(raw_value, str):
            raise _error(
                f"Label {key!r} value must be a string",
                metric_name=metric_name,
                label_name=key,
                value_type=type(raw_value).__name__,
            )
        collected[key] = raw_value
    return collected


def validate_finite_number(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(
            f"{field_name} must be a finite number",
            field=field_name,
            value=repr(value),
        )
    number = float(value)
    if not math.isfinite(number):
        raise _error(
            f"{field_name} must be finite",
            field=field_name,
            value=repr(value),
        )
    return number


def validate_nonnegative_number(value: object, *, field_name: str) -> float:
    number = validate_finite_number(value, field_name=field_name)
    if number < 0.0:
        raise _error(
            f"{field_name} must be non-negative",
            field=field_name,
            value=number,
        )
    return number


def validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _error(
            f"{field_name} must be a positive integer",
            field=field_name,
            value=repr(value),
        )
    return value


def validate_clock(clock: object, *, field_name: str = "clock") -> Clock:
    if clock is None:
        import time

        return time.time
    if not callable(clock):
        raise _error(
            f"{field_name} must be callable or None",
            field=field_name,
            value_type=type(clock).__name__,
        )
    return clock  # type: ignore[return-value]


def clock_now(clock: Clock, *, field_name: str = "clock") -> float:
    value = clock()
    return validate_finite_number(value, field_name=field_name)


def format_number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0.0 else "-Inf"
    return repr(float(value))


def escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def escape_help_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


__all__ = [
    "Clock",
    "DEFAULT_HISTOGRAM_BUCKETS",
    "DEFAULT_MAX_SERIES_PER_METRIC",
    "DEFAULT_SUMMARY_QUANTILES",
    "LabelPair",
    "MetricLabels",
    "SeriesKey",
    "clock_now",
    "collect_labels",
    "escape_help_text",
    "escape_label_value",
    "format_number",
    "validate_clock",
    "validate_finite_number",
    "validate_help_text",
    "validate_label_name",
    "validate_label_names",
    "validate_metric_name",
    "validate_nonnegative_number",
    "validate_positive_int",
]

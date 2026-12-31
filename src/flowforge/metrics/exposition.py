"""Prometheus text exposition rendering and parsing."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from ._utils import escape_help_text, escape_label_value, format_number
from .errors import ExpositionParseError, MetricValidationError

_METRIC_NAME_RE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_LABEL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VALUE_RE = re.compile(
    r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|Inf|NaN)",
    re.IGNORECASE,
)
_TIMESTAMP_RE = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)
_PROMETHEUS_TYPES = frozenset({"counter", "gauge", "histogram", "summary", "untyped"})


@dataclass(frozen=True, slots=True)
class Sample:
    """One parsed metric sample."""

    name: str
    labels: dict[str, str]
    value: float


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    rendered = ",".join(
        f'{name}="{escape_label_value(value)}"' for name, value in labels.items()
    )
    return "{" + rendered + "}"


def render_exposition(
    registry: Any,
    *,
    openmetrics: bool = False,
    include_timestamps: bool = False,
) -> str:
    """Render a metric registry in Prometheus or OpenMetrics text format."""

    if not hasattr(registry, "metric_items"):
        raise MetricValidationError(
            "registry must provide metric_items()",
            details={"value_type": type(registry).__name__},
        )

    lines: list[str] = []
    for _, metric in registry.metric_items():
        metric_type = metric.type
        exposed_type = (
            metric_type
            if openmetrics or metric_type in _PROMETHEUS_TYPES
            else "gauge"
        )
        lines.append(f"# HELP {metric.name} {escape_help_text(metric.help_text)}")
        lines.append(f"# TYPE {metric.name} {exposed_type}")
        for sample_name, labels, value, timestamp in metric._expose_samples(
            include_timestamps=include_timestamps
        ):
            line = f"{sample_name}{_format_labels(labels)} {format_number(value)}"
            if include_timestamps and timestamp is not None:
                line += f" {format_number(timestamp)}"
            lines.append(line)

    if openmetrics:
        lines.append("# EOF")
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _skip_whitespace(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _parse_quoted_label_value(
    text: str,
    index: int,
    line_number: int,
) -> tuple[str, int]:
    if index >= len(text) or text[index] != '"':
        raise ExpositionParseError("Expected quoted label value", line_number=line_number)
    index += 1
    characters: list[str] = []
    while index < len(text):
        character = text[index]
        if character == '"':
            return "".join(characters), index + 1
        if character == "\\":
            if index + 1 >= len(text):
                raise ExpositionParseError(
                    "Unterminated escape sequence in label value",
                    line_number=line_number,
                )
            escaped = text[index + 1]
            if escaped == "n":
                characters.append("\n")
            elif escaped == "\\":
                characters.append("\\")
            elif escaped == '"':
                characters.append('"')
            else:
                raise ExpositionParseError(
                    f"Unknown escape sequence '\\{escaped}' in label value",
                    line_number=line_number,
                )
            index += 2
            continue
        characters.append(character)
        index += 1
    raise ExpositionParseError("Unterminated quoted label value", line_number=line_number)


def _parse_labels(
    text: str,
    index: int,
    line_number: int,
) -> tuple[dict[str, str], int]:
    labels: dict[str, str] = {}
    index += 1
    while True:
        index = _skip_whitespace(text, index)
        if index >= len(text):
            raise ExpositionParseError("Unterminated label block", line_number=line_number)
        if text[index] == "}":
            return labels, index + 1

        match = _LABEL_NAME_RE.match(text, index)
        if match is None:
            raise ExpositionParseError("Expected label name", line_number=line_number)
        label_name = match.group(0)
        index = _skip_whitespace(text, match.end())
        if index >= len(text) or text[index] != "=":
            raise ExpositionParseError(
                f"Expected '=' after label {label_name!r}",
                line_number=line_number,
            )
        index = _skip_whitespace(text, index + 1)
        label_value, index = _parse_quoted_label_value(text, index, line_number)
        if label_name in labels:
            raise ExpositionParseError(
                f"Duplicate label {label_name!r}",
                line_number=line_number,
            )
        labels[label_name] = label_value
        index = _skip_whitespace(text, index)
        if index >= len(text):
            raise ExpositionParseError("Unterminated label block", line_number=line_number)
        if text[index] == ",":
            index += 1
            continue
        if text[index] == "}":
            return labels, index + 1
        raise ExpositionParseError(
            "Expected ',' or '}' in label block",
            line_number=line_number,
        )


def _parse_value(token: str, line_number: int) -> float:
    if _VALUE_RE.fullmatch(token) is None:
        raise ExpositionParseError(
            f"Invalid sample value {token!r}",
            line_number=line_number,
        )
    try:
        return float(token)
    except ValueError as error:  # pragma: no cover - guarded by the regex
        raise ExpositionParseError(
            f"Invalid sample value {token!r}",
            line_number=line_number,
        ) from error


def _parse_timestamp(token: str, line_number: int) -> None:
    if _TIMESTAMP_RE.fullmatch(token) is None:
        raise ExpositionParseError(
            f"Invalid timestamp {token!r}",
            line_number=line_number,
        )
    value = float(token)
    if not math.isfinite(value):
        raise ExpositionParseError(
            f"Invalid timestamp {token!r}",
            line_number=line_number,
        )


def _parse_sample_line(text: str, line_number: int) -> Sample:
    match = _METRIC_NAME_RE.match(text)
    if match is None:
        raise ExpositionParseError("Expected metric name", line_number=line_number)
    name = match.group(0)
    index = match.end()

    had_whitespace = False
    while index < len(text) and text[index].isspace():
        had_whitespace = True
        index += 1

    labels: dict[str, str] = {}
    if index < len(text) and text[index] == "{":
        labels, index = _parse_labels(text, index, line_number)
        had_whitespace = False
        while index < len(text) and text[index].isspace():
            had_whitespace = True
            index += 1

    if index >= len(text):
        raise ExpositionParseError("Missing sample value", line_number=line_number)
    if not had_whitespace:
        raise ExpositionParseError(
            "Expected whitespace before sample value",
            line_number=line_number,
        )

    value_end = index
    while value_end < len(text) and not text[value_end].isspace():
        value_end += 1
    value_token = text[index:value_end]
    value = _parse_value(value_token, line_number)
    index = _skip_whitespace(text, value_end)

    if index < len(text) and text[index] != "#":
        timestamp_end = index
        while timestamp_end < len(text) and not text[timestamp_end].isspace():
            timestamp_end += 1
        _parse_timestamp(text[index:timestamp_end], line_number)
        index = _skip_whitespace(text, timestamp_end)

    if index < len(text) and text[index] != "#":
        raise ExpositionParseError(
            f"Unexpected trailing content {text[index:]!r}",
            line_number=line_number,
        )
    return Sample(name=name, labels=labels, value=value)


def parse_exposition(text: str) -> list[Sample]:
    """Parse Prometheus text exposition into samples, reporting 1-based line numbers."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")

    samples: list[Sample] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        samples.append(_parse_sample_line(line, line_number))
    return samples


__all__ = ["Sample", "parse_exposition", "render_exposition"]

"""Structured errors raised by the FlowForge tracing package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class TracingError(FlowForgeError):
    """Base class for all FlowForge tracing failures."""

    code = "TRACING_ERROR"


class TracingValidationError(TracingError, ValueError):
    """Raised when a tracing value or operation is invalid."""

    code = "TRACING_VALIDATION_ERROR"


class InvalidTraceIdError(TracingValidationError):
    """Raised when a trace ID is not a non-zero 128-bit lowercase hex value."""

    code = "INVALID_TRACE_ID"

    def __init__(self, value: object) -> None:
        self.value = value
        super().__init__(
            "TraceId must be 32 lowercase hexadecimal characters and must not be all zero",
            details={
                "field": "trace_id",
                "value": value if isinstance(value, str) else repr(value),
            },
        )


class InvalidSpanIdError(TracingValidationError):
    """Raised when a span ID is not a non-zero 64-bit lowercase hex value."""

    code = "INVALID_SPAN_ID"

    def __init__(self, value: object) -> None:
        self.value = value
        super().__init__(
            "SpanId must be 16 lowercase hexadecimal characters and must not be all zero",
            details={
                "field": "span_id",
                "value": value if isinstance(value, str) else repr(value),
            },
        )


class InvalidTraceParentError(TracingValidationError):
    """Raised when a W3C ``traceparent`` header cannot be parsed."""

    code = "INVALID_TRACEPARENT"

    def __init__(self, message: str, *, value: object = None) -> None:
        self.value = value
        details: dict[str, Any] = {}
        if value is not None:
            details["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=details)


class InvalidTraceStateError(TracingValidationError):
    """Raised when a W3C ``tracestate`` header is malformed."""

    code = "INVALID_TRACESTATE"

    def __init__(self, message: str, *, value: object = None) -> None:
        self.value = value
        details: dict[str, Any] = {}
        if value is not None:
            details["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=details)


class InvalidBaggageError(TracingValidationError):
    """Raised when baggage keys, values, or headers are invalid."""

    code = "INVALID_BAGGAGE"

    def __init__(self, message: str, *, value: object = None) -> None:
        self.value = value
        details: dict[str, Any] = {}
        if value is not None:
            details["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=details)


class InvalidSpanNameError(TracingValidationError):
    """Raised when a span name is empty, blank, or not a string."""

    code = "INVALID_SPAN_NAME"

    def __init__(self, value: object) -> None:
        self.value = value
        super().__init__(
            "Span name must be a non-empty string",
            details={"field": "name", "value": repr(value)},
        )


class SpanStateError(TracingError, RuntimeError):
    """Raised when an operation is invalid for the current span or tracer state."""

    code = "SPAN_STATE_ERROR"


class SamplingError(TracingValidationError):
    """Raised when a sampler configuration is invalid."""

    code = "SAMPLING_ERROR"


class ExporterError(TracingError):
    """Raised when spans cannot be exported or serialized."""

    code = "EXPORTER_ERROR"


class ExporterClosedError(ExporterError, RuntimeError):
    """Raised when an exporter or processor is used after shutdown."""

    code = "EXPORTER_CLOSED"


class TraceSerializationError(ExporterError):
    """Raised when a span payload cannot be serialized to JSON."""

    code = "TRACE_SERIALIZATION_ERROR"


__all__ = [
    "ExporterClosedError",
    "ExporterError",
    "InvalidBaggageError",
    "InvalidSpanIdError",
    "InvalidSpanNameError",
    "InvalidTraceIdError",
    "InvalidTraceParentError",
    "InvalidTraceStateError",
    "SamplingError",
    "SpanStateError",
    "TraceSerializationError",
    "TracingError",
    "TracingValidationError",
]

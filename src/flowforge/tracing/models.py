"""Immutable tracing identifiers, propagation carriers, and span snapshots."""

from __future__ import annotations

import json
import math
import re
import secrets
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import (
    InvalidSpanIdError,
    InvalidSpanNameError,
    InvalidTraceIdError,
    InvalidTraceParentError,
    InvalidTraceStateError,
    TraceSerializationError,
    TracingValidationError,
)

_LOWER_HEX_32 = re.compile(r"^[0-9a-f]{32}$")
_LOWER_HEX_16 = re.compile(r"^[0-9a-f]{16}$")
_LOWER_HEX_2 = re.compile(r"^[0-9a-f]{2}$")
_LOWER_HEX_ANY = re.compile(r"^[0-9a-f]+$")
_TRACESTATE_SIMPLE_KEY = re.compile(r"^[a-z][a-z0-9_\-*/]{0,255}$")
_TRACESTATE_TENANT_KEY = re.compile(
    r"^[a-z0-9][a-z0-9_\-*/]{0,240}@[a-z][a-z0-9_\-*/]{0,13}$"
)
_TRACESTATE_VALUE = re.compile(r"^[\x20-\x2b\x2d-\x3c\x3e-\x7e]{0,255}$")
MAX_TRACESTATE_MEMBERS = 32

SpanAttributeScalar = bool | int | float | str
SpanAttributeValue = SpanAttributeScalar | tuple[SpanAttributeScalar, ...]


class SpanKind(StrEnum):
    """Semantic role of a span."""

    INTERNAL = "internal"
    SERVER = "server"
    CLIENT = "client"
    PRODUCER = "producer"
    CONSUMER = "consumer"


class SpanStatus(StrEnum):
    """Final status of a span."""

    UNSET = "unset"
    OK = "ok"
    ERROR = "error"


def ensure_utc(value: datetime, *, field_name: str = "timestamp") -> datetime:
    """Validate and normalize a datetime to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise TracingValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_timestamp(value: datetime | None) -> str | None:
    """Format an optional datetime as an ISO-8601 UTC string."""

    if value is None:
        return None
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


class TraceId(str):
    """A non-zero 128-bit trace identifier rendered as 32 lowercase hex digits."""

    __slots__ = ()

    def __new__(cls, value: str | TraceId) -> TraceId:
        if (
            not isinstance(value, str)
            or _LOWER_HEX_32.fullmatch(value) is None
            or value == "0" * 32
        ):
            raise InvalidTraceIdError(value)
        return str.__new__(cls, value)

    @classmethod
    def generate(cls) -> TraceId:
        """Generate a cryptographically random, non-zero trace ID."""

        while True:
            candidate = secrets.token_hex(16)
            if candidate != "0" * 32:
                return cls(candidate)


class SpanId(str):
    """A non-zero 64-bit span identifier rendered as 16 lowercase hex digits."""

    __slots__ = ()

    def __new__(cls, value: str | SpanId) -> SpanId:
        if (
            not isinstance(value, str)
            or _LOWER_HEX_16.fullmatch(value) is None
            or value == "0" * 16
        ):
            raise InvalidSpanIdError(value)
        return str.__new__(cls, value)

    @classmethod
    def generate(cls) -> SpanId:
        """Generate a cryptographically random, non-zero span ID."""

        while True:
            candidate = secrets.token_hex(8)
            if candidate != "0" * 16:
                return cls(candidate)


def _is_attribute_scalar(value: object) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str)


def freeze_attribute_value(value: object, *, key: str) -> SpanAttributeValue:
    """Validate and freeze one span attribute value."""

    if _is_attribute_scalar(value):
        return value  # type: ignore[return-value]
    if isinstance(value, (list, tuple)):
        frozen: list[SpanAttributeScalar] = []
        for index, item in enumerate(value):
            if not _is_attribute_scalar(item):
                raise TracingValidationError(
                    f"Span attribute {key!r}[{index}] has an unsupported value",
                    details={"field": "attributes", "key": key, "index": index},
                )
            frozen.append(item)  # type: ignore[arg-type]
        return tuple(frozen)
    raise TracingValidationError(
        f"Span attribute {key!r} has an unsupported value type",
        details={
            "field": "attributes",
            "key": key,
            "value_type": type(value).__name__,
        },
    )


def freeze_attributes(
    attributes: Mapping[str, object] | None,
) -> Mapping[str, SpanAttributeValue]:
    """Validate and return an immutable span-attribute mapping."""

    if attributes is None:
        return MappingProxyType({})
    if not isinstance(attributes, Mapping):
        raise TracingValidationError(
            "Span attributes must be a mapping",
            details={"value_type": type(attributes).__name__},
        )
    normalized: dict[str, SpanAttributeValue] = {}
    for key, value in attributes.items():
        if not isinstance(key, str) or not key.strip():
            raise TracingValidationError(
                "Span attribute keys must be non-empty strings",
                details={"key": repr(key)},
            )
        normalized[key] = freeze_attribute_value(value, key=key)
    return MappingProxyType(normalized)


def thaw_attributes(attributes: Mapping[str, SpanAttributeValue]) -> dict[str, Any]:
    """Return a JSON-compatible mutable copy of frozen attributes."""

    return {
        key: list(value) if isinstance(value, tuple) else value
        for key, value in attributes.items()
    }


def _validate_tracestate_key(key: object) -> str:
    if not isinstance(key, str) or (
        _TRACESTATE_SIMPLE_KEY.fullmatch(key) is None
        and _TRACESTATE_TENANT_KEY.fullmatch(key) is None
    ):
        raise InvalidTraceStateError(f"Invalid tracestate key {key!r}")
    return key


def _validate_tracestate_value(value: object) -> str:
    if (
        not isinstance(value, str)
        or _TRACESTATE_VALUE.fullmatch(value) is None
        or value.startswith(" ")
        or value.endswith(" ")
    ):
        raise InvalidTraceStateError(f"Invalid tracestate value {value!r}")
    return value


def _normalize_tracestate_entries(
    entries: Mapping[str, str] | Sequence[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    if isinstance(entries, Mapping):
        raw_items = list(entries.items())
    elif isinstance(entries, (list, tuple)):
        raw_items = list(entries)
    else:
        raise InvalidTraceStateError("Tracestate entries must be a mapping or sequence")
    if len(raw_items) > MAX_TRACESTATE_MEMBERS:
        raise InvalidTraceStateError(
            f"Tracestate cannot contain more than {MAX_TRACESTATE_MEMBERS} members"
        )
    seen: set[str] = set()
    normalized: list[tuple[str, str]] = []
    for item in raw_items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise InvalidTraceStateError("Each tracestate member must be a key/value pair")
        key = _validate_tracestate_key(item[0])
        value = _validate_tracestate_value(item[1])
        if key in seen:
            raise InvalidTraceStateError(f"Duplicate tracestate key {key!r}")
        seen.add(key)
        normalized.append((key, value))
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class TraceState:
    """Immutable, order-preserving W3C ``tracestate`` carrier."""

    entries: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", _normalize_tracestate_entries(self.entries))

    @classmethod
    def from_header(cls, value: str | None) -> TraceState:
        """Parse and validate a W3C tracestate header value."""

        if value is None or not value.strip():
            return cls()
        if not isinstance(value, str):
            raise InvalidTraceStateError("Tracestate header must be a string", value=value)
        entries: list[tuple[str, str]] = []
        for raw_member in value.split(","):
            member = raw_member.lstrip()
            if not member or "=" not in member:
                raise InvalidTraceStateError(
                    "Each tracestate member must be key=value",
                    value=value,
                )
            key, member_value = member.split("=", 1)
            if "=" in member_value:
                raise InvalidTraceStateError(
                    "Tracestate member value cannot contain '='",
                    value=value,
                )
            entries.append((key, member_value))
        return cls(tuple(entries))

    def to_header(self) -> str:
        """Serialize to the W3C tracestate header value."""

        return ",".join(f"{key}={value}" for key, value in self.entries)

    def get(self, key: str, default: str | None = None) -> str | None:
        for entry_key, value in self.entries:
            if entry_key == key:
                return value
        return default

    def __getitem__(self, key: str) -> str:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        return any(entry_key == key for entry_key, _ in self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def as_dict(self) -> dict[str, str]:
        return dict(self.entries)


@dataclass(frozen=True, slots=True)
class TraceParent:
    """Parsed representation of a W3C traceparent header."""

    trace_id: TraceId
    span_id: SpanId
    sampled: bool = True
    version: str = "00"

    def __post_init__(self) -> None:
        if not isinstance(self.trace_id, TraceId):
            object.__setattr__(self, "trace_id", TraceId(self.trace_id))
        if not isinstance(self.span_id, SpanId):
            object.__setattr__(self, "span_id", SpanId(self.span_id))
        if not isinstance(self.sampled, bool):
            raise InvalidTraceParentError("traceparent sampled flag must be a boolean")
        if (
            not isinstance(self.version, str)
            or _LOWER_HEX_2.fullmatch(self.version) is None
            or self.version == "ff"
        ):
            raise InvalidTraceParentError(
                f"Unsupported traceparent version {self.version!r}",
                value=self.version,
            )

    def to_header(self) -> str:
        """Format this traceparent as a W3C header value."""

        flags = "01" if self.sampled else "00"
        return f"{self.version}-{self.trace_id}-{self.span_id}-{flags}"


def format_traceparent(
    trace_id: TraceId | str,
    span_id: SpanId | str,
    *,
    sampled: bool = True,
    version: str = "00",
) -> str:
    """Format a W3C traceparent header."""

    return TraceParent(TraceId(trace_id), SpanId(span_id), sampled, version).to_header()


def parse_traceparent(value: str) -> TraceParent:
    """Parse and strictly validate a W3C traceparent header value."""

    if not isinstance(value, str):
        raise InvalidTraceParentError("traceparent header must be a string", value=value)
    if not value or value != value.strip():
        raise InvalidTraceParentError("traceparent header cannot contain surrounding whitespace", value=value)
    parts = value.split("-")
    if len(parts) < 4:
        raise InvalidTraceParentError("traceparent must contain four dash-separated fields", value=value)
    version, raw_trace_id, raw_span_id, raw_flags, *extra = parts
    if _LOWER_HEX_2.fullmatch(version) is None or version == "ff":
        raise InvalidTraceParentError(f"Unsupported traceparent version {version!r}", value=value)
    if version == "00" and (extra or len(parts) != 4):
        raise InvalidTraceParentError("Version 00 traceparent must contain exactly four fields", value=value)
    if version != "00" and any(part == "" or _LOWER_HEX_ANY.fullmatch(part) is None for part in extra):
        raise InvalidTraceParentError("Future traceparent fields must be lowercase hexadecimal", value=value)
    if _LOWER_HEX_32.fullmatch(raw_trace_id) is None or raw_trace_id == "0" * 32:
        raise InvalidTraceParentError("traceparent contains an invalid trace-id", value=value)
    if _LOWER_HEX_16.fullmatch(raw_span_id) is None or raw_span_id == "0" * 16:
        raise InvalidTraceParentError("traceparent contains an invalid parent-id", value=value)
    if _LOWER_HEX_2.fullmatch(raw_flags) is None:
        raise InvalidTraceParentError("traceparent trace-flags must be two lowercase hex digits", value=value)
    return TraceParent(
        trace_id=TraceId(raw_trace_id),
        span_id=SpanId(raw_span_id),
        sampled=bool(int(raw_flags, 16) & 0x01),
        version=version,
    )


@dataclass(frozen=True, slots=True)
class SpanContext:
    """Immutable context identifying a span across process boundaries."""

    trace_id: TraceId
    span_id: SpanId
    sampled: bool = True
    tracestate: TraceState = field(default_factory=TraceState)

    def __post_init__(self) -> None:
        if not isinstance(self.trace_id, TraceId):
            object.__setattr__(self, "trace_id", TraceId(self.trace_id))
        if not isinstance(self.span_id, SpanId):
            object.__setattr__(self, "span_id", SpanId(self.span_id))
        if not isinstance(self.sampled, bool):
            raise TracingValidationError("SpanContext.sampled must be a boolean")
        if not isinstance(self.tracestate, TraceState):
            if isinstance(self.tracestate, Mapping):
                object.__setattr__(self, "tracestate", TraceState(tuple(self.tracestate.items())))
            elif isinstance(self.tracestate, Sequence):
                object.__setattr__(self, "tracestate", TraceState(tuple(self.tracestate)))
            else:
                raise TracingValidationError("SpanContext.tracestate must be a TraceState")

    def to_traceparent(self) -> str:
        """Format this context as a W3C traceparent header."""

        return format_traceparent(self.trace_id, self.span_id, sampled=self.sampled)

    @classmethod
    def from_traceparent(
        cls,
        value: str,
        *,
        tracestate: TraceState | str | None = None,
    ) -> SpanContext:
        """Build a span context from a traceparent and optional tracestate."""

        parent = parse_traceparent(value)
        state = (
            tracestate
            if isinstance(tracestate, TraceState)
            else TraceState.from_header(tracestate)
        )
        return cls(
            trace_id=parent.trace_id,
            span_id=parent.span_id,
            sampled=parent.sampled,
            tracestate=state,
        )

    def is_remote_parent(self) -> bool:
        """Return whether this context represents a parent span ID."""

        return True


@dataclass(frozen=True, slots=True)
class SpanEvent:
    """Immutable timestamped event attached to a span."""

    name: str
    timestamp: datetime
    attributes: Mapping[str, SpanAttributeValue] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise InvalidSpanNameError(self.name)
        object.__setattr__(self, "timestamp", ensure_utc(self.timestamp, field_name="event.timestamp"))
        object.__setattr__(self, "attributes", freeze_attributes(self.attributes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "timestamp": format_timestamp(self.timestamp),
            "attributes": thaw_attributes(self.attributes),
        }


@dataclass(frozen=True, slots=True)
class ExceptionRecord:
    """Immutable structured snapshot of an exception recorded on a span."""

    type: str
    message: str
    stacktrace: str = ""
    escaped: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type:
            raise TracingValidationError("ExceptionRecord.type must be a non-empty string")
        if not isinstance(self.message, str):
            raise TracingValidationError("ExceptionRecord.message must be a string")
        if not isinstance(self.stacktrace, str):
            raise TracingValidationError("ExceptionRecord.stacktrace must be a string")
        if not isinstance(self.escaped, bool):
            raise TracingValidationError("ExceptionRecord.escaped must be a boolean")

    @classmethod
    def from_exception(
        cls,
        error: BaseException,
        *,
        escaped: bool = False,
        capture_stacktrace: bool = True,
    ) -> ExceptionRecord:
        """Capture type, message, and optional stack trace from an exception."""

        if not isinstance(error, BaseException):
            raise TracingValidationError(
                "record_exception expects a BaseException",
                details={"value_type": type(error).__name__},
            )
        stacktrace = ""
        if capture_stacktrace:
            stacktrace = "".join(
                traceback.format_exception(type(error), error, error.__traceback__)
            )
        return cls(
            type=type(error).__name__,
            message=str(error) or type(error).__name__,
            stacktrace=stacktrace,
            escaped=escaped,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "message": self.message,
            "stacktrace": self.stacktrace,
            "escaped": self.escaped,
        }


@dataclass(frozen=True, slots=True)
class SpanSnapshot:
    """Immutable, JSON-serializable snapshot of a completed or active span."""

    trace_id: TraceId
    span_id: SpanId
    parent_id: SpanId | None
    name: str
    kind: SpanKind
    start_time: datetime
    end_time: datetime | None = None
    duration_ns: int | None = None
    status: SpanStatus = SpanStatus.UNSET
    attributes: Mapping[str, SpanAttributeValue] = field(
        default_factory=lambda: MappingProxyType({})
    )
    events: tuple[SpanEvent, ...] = ()
    exceptions: tuple[ExceptionRecord, ...] = ()
    resource: Mapping[str, SpanAttributeValue] = field(
        default_factory=lambda: MappingProxyType({})
    )
    sampled: bool = True
    tracestate: TraceState = field(default_factory=TraceState)

    def __post_init__(self) -> None:
        if not isinstance(self.trace_id, TraceId):
            object.__setattr__(self, "trace_id", TraceId(self.trace_id))
        if not isinstance(self.span_id, SpanId):
            object.__setattr__(self, "span_id", SpanId(self.span_id))
        if self.parent_id is not None and not isinstance(self.parent_id, SpanId):
            object.__setattr__(self, "parent_id", SpanId(self.parent_id))
        if not isinstance(self.name, str) or not self.name.strip():
            raise InvalidSpanNameError(self.name)
        if not isinstance(self.kind, SpanKind):
            object.__setattr__(self, "kind", SpanKind(self.kind))
        if not isinstance(self.status, SpanStatus):
            object.__setattr__(self, "status", SpanStatus(self.status))
        object.__setattr__(self, "start_time", ensure_utc(self.start_time, field_name="start_time"))
        if self.end_time is not None:
            object.__setattr__(self, "end_time", ensure_utc(self.end_time, field_name="end_time"))
            if self.end_time < self.start_time:
                raise TracingValidationError("Span end_time cannot precede start_time")
        if self.duration_ns is not None and (
            isinstance(self.duration_ns, bool) or not isinstance(self.duration_ns, int) or self.duration_ns < 0
        ):
            raise TracingValidationError("Span duration_ns must be a non-negative integer")
        object.__setattr__(self, "attributes", freeze_attributes(self.attributes))
        object.__setattr__(self, "resource", freeze_attributes(self.resource))
        object.__setattr__(self, "events", tuple(self.events))
        object.__setattr__(self, "exceptions", tuple(self.exceptions))
        if not isinstance(self.sampled, bool):
            raise TracingValidationError("SpanSnapshot.sampled must be a boolean")
        if not isinstance(self.tracestate, TraceState):
            raise TracingValidationError("SpanSnapshot.tracestate must be a TraceState")

    @property
    def traceparent(self) -> str:
        """Return the W3C traceparent identifying this span as a child."""

        return format_traceparent(self.trace_id, self.span_id, sampled=self.sampled)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this snapshot to JSON-compatible primitives."""

        return {
            "trace_id": str(self.trace_id),
            "span_id": str(self.span_id),
            "parent_id": str(self.parent_id) if self.parent_id is not None else None,
            "name": self.name,
            "kind": self.kind.value,
            "start_time": format_timestamp(self.start_time),
            "end_time": format_timestamp(self.end_time),
            "duration_ns": self.duration_ns,
            "status": self.status.value,
            "attributes": thaw_attributes(self.attributes),
            "events": [event.to_dict() for event in self.events],
            "exceptions": [record.to_dict() for record in self.exceptions],
            "resource": thaw_attributes(self.resource),
            "sampled": self.sampled,
            "tracestate": self.tracestate.to_header(),
            "traceparent": self.traceparent,
        }


def serialize_span(snapshot: SpanSnapshot) -> str:
    """Serialize one span snapshot as compact, deterministic JSON."""

    if not isinstance(snapshot, SpanSnapshot):
        raise TraceSerializationError(
            "Only SpanSnapshot instances can be serialized",
            details={"value_type": type(snapshot).__name__},
        )
    try:
        return json.dumps(
            snapshot.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TraceSerializationError(
            "Failed to serialize span snapshot",
            details={"error": str(exc)},
        ) from exc


__all__ = [
    "ExceptionRecord",
    "MAX_TRACESTATE_MEMBERS",
    "SpanAttributeScalar",
    "SpanAttributeValue",
    "SpanContext",
    "SpanEvent",
    "SpanId",
    "SpanKind",
    "SpanSnapshot",
    "SpanStatus",
    "TraceId",
    "TraceParent",
    "TraceState",
    "ensure_utc",
    "format_timestamp",
    "format_traceparent",
    "freeze_attribute_value",
    "freeze_attributes",
    "parse_traceparent",
    "serialize_span",
    "thaw_attributes",
]

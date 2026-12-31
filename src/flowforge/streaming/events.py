"""Immutable run events used by the streaming event hub and SSE encoder."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any


class StreamingError(Exception):
    """Base error for streaming primitives."""


class EventValidationError(StreamingError, ValueError):
    """Raised when a run event or one of its fields is invalid."""


class RunEventType(StrEnum):
    RUN_SUBMITTED = "run_submitted"
    RUN_STARTED = "run_started"
    RUN_CLAIMED = "run_claimed"
    RUN_RETRY_SCHEDULED = "run_retry_scheduled"
    RUN_FINISHED = "run_finished"
    RUN_CANCELLED = "run_cancelled"
    LEASE_EXPIRED = "lease_expired"
    NODE_STARTED = "node_started"
    NODE_FINISHED = "node_finished"
    NODE_FAILED = "node_failed"
    NODE_SKIPPED = "node_skipped"
    NODE_CANCELLED = "node_cancelled"
    HEARTBEAT = "heartbeat"


RUN_SUBMITTED = RunEventType.RUN_SUBMITTED
RUN_STARTED = RunEventType.RUN_STARTED
RUN_CLAIMED = RunEventType.RUN_CLAIMED
RUN_RETRY_SCHEDULED = RunEventType.RUN_RETRY_SCHEDULED
RUN_FINISHED = RunEventType.RUN_FINISHED
RUN_CANCELLED = RunEventType.RUN_CANCELLED
LEASE_EXPIRED = RunEventType.LEASE_EXPIRED
NODE_STARTED = RunEventType.NODE_STARTED
NODE_FINISHED = RunEventType.NODE_FINISHED
NODE_FAILED = RunEventType.NODE_FAILED
NODE_SKIPPED = RunEventType.NODE_SKIPPED
NODE_CANCELLED = RunEventType.NODE_CANCELLED
HEARTBEAT = RunEventType.HEARTBEAT

EVENT_TYPES: tuple[str, ...] = tuple(item.value for item in RunEventType)
TERMINAL_RUN_EVENTS: frozenset[RunEventType] = frozenset(
    {
        RunEventType.RUN_FINISHED,
        RunEventType.RUN_CANCELLED,
    }
)


def _validate_text(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise EventValidationError(f"{field_name} must be a string")
    if not allow_empty and not value:
        raise EventValidationError(f"{field_name} must be non-empty")
    if "\x00" in value:
        raise EventValidationError(f"{field_name} must not contain NUL characters")
    return value


def validate_seq(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EventValidationError("seq must be a positive integer")
    return value


def validate_timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EventValidationError("ts must be a finite non-negative number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise EventValidationError("ts must be a finite non-negative number")
    return number


def validate_event_type(value: object) -> RunEventType:
    if isinstance(value, RunEventType):
        return value
    if not isinstance(value, str):
        raise EventValidationError("type must be a RunEventType or event type string")
    try:
        return RunEventType(value)
    except ValueError as exc:
        raise EventValidationError(f"unknown event type {value!r}") from exc


def freeze_payload(value: Any, *, _active: set[int] | None = None) -> Any:
    """Return a recursively immutable copy of a JSON-like payload."""

    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EventValidationError("payload numbers must be finite")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise EventValidationError("payload must not contain binary values")
    if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        raise EventValidationError(f"payload value is not JSON-compatible: {type(value).__name__}")

    active = set() if _active is None else _active
    object_id = id(value)
    if object_id in active:
        raise EventValidationError("payload must not contain circular references")
    active.add(object_id)
    try:
        if isinstance(value, Mapping):
            frozen: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise EventValidationError("payload keys must be strings")
                if "\x00" in key:
                    raise EventValidationError("payload keys must not contain NUL characters")
                frozen[key] = freeze_payload(item, _active=active)
            return MappingProxyType(frozen)
        if isinstance(value, (list, tuple)):
            return tuple(freeze_payload(item, _active=active) for item in value)
        try:
            items = tuple(freeze_payload(item, _active=active) for item in value)
            return frozenset(items)
        except TypeError as exc:
            raise EventValidationError("payload sets must contain hashable values") from exc
    finally:
        active.remove(object_id)


def thaw_payload(value: Any) -> Any:
    """Convert a frozen payload back into plain Python containers."""

    if isinstance(value, Mapping):
        return {key: thaw_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_payload(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [thaw_payload(item) for item in sorted(value, key=repr)]
    return value


@dataclass(frozen=True)
class RunEvent:
    run_id: str
    seq: int
    type: RunEventType | str
    ts: float = 0.0
    node_id: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _validate_text(self.run_id, "run_id"))
        object.__setattr__(self, "seq", validate_seq(self.seq))
        object.__setattr__(self, "type", validate_event_type(self.type))
        object.__setattr__(self, "ts", validate_timestamp(self.ts))
        if self.node_id is not None:
            object.__setattr__(self, "node_id", _validate_text(self.node_id, "node_id"))
        if not isinstance(self.payload, Mapping):
            raise EventValidationError("payload must be a mapping")
        object.__setattr__(self, "payload", freeze_payload(dict(self.payload)))

    @property
    def event(self) -> str:
        return str(self.type.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "type": self.type.value,
            "ts": self.ts,
            "node_id": self.node_id,
            "payload": thaw_payload(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunEvent:
        if not isinstance(data, Mapping):
            raise EventValidationError("event data must be a mapping")
        allowed = {"run_id", "seq", "type", "ts", "node_id", "payload"}
        unknown = set(data) - allowed
        if unknown:
            raise EventValidationError(f"unknown event fields: {sorted(unknown)!r}")
        missing = {"run_id", "seq", "type"} - set(data)
        if missing:
            raise EventValidationError(f"missing event fields: {sorted(missing)!r}")
        payload = data.get("payload", {})
        if payload is None:
            payload = {}
        return cls(
            run_id=data["run_id"],
            seq=data["seq"],
            type=data["type"],
            ts=data.get("ts", 0.0),
            node_id=data.get("node_id"),
            payload=payload,
        )


__all__ = [
    "EVENT_TYPES",
    "EventValidationError",
    "HEARTBEAT",
    "LEASE_EXPIRED",
    "NODE_CANCELLED",
    "NODE_FAILED",
    "NODE_FINISHED",
    "NODE_SKIPPED",
    "NODE_STARTED",
    "RUN_CANCELLED",
    "RUN_CLAIMED",
    "RUN_FINISHED",
    "RUN_RETRY_SCHEDULED",
    "RUN_STARTED",
    "RUN_SUBMITTED",
    "RunEvent",
    "RunEventType",
    "StreamingError",
    "TERMINAL_RUN_EVENTS",
    "freeze_payload",
    "thaw_payload",
    "validate_event_type",
    "validate_seq",
    "validate_timestamp",
]

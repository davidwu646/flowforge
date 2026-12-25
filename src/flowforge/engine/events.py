"""Execution events and observer callback types."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .models import _format_timestamp, _thaw_json


class EventType(StrEnum):
    """Event names emitted while a workflow run executes."""

    RUN_STARTED = "run.started"
    RUN_SUCCEEDED = "run.succeeded"
    RUN_FAILED = "run.failed"
    RUN_SKIPPED = "run.skipped"
    RUN_CANCELLED = "run.cancelled"
    NODE_STARTED = "node.started"
    NODE_SUCCEEDED = "node.succeeded"
    NODE_FAILED = "node.failed"
    NODE_SKIPPED = "node.skipped"
    NODE_CANCELLED = "node.cancelled"


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    """Immutable event delivered to observers."""

    event_type: EventType
    run_id: str
    workflow_id: str
    timestamp: datetime
    node_id: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_type", EventType(self.event_type))
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to JSON-compatible primitives."""

        return {
            "event_type": self.event_type.value,
            "run_id": self.run_id,
            "workflow_id": self.workflow_id,
            "timestamp": _format_timestamp(self.timestamp),
            "node_id": self.node_id,
            "data": _thaw_json(self.data),
        }


EventObserver = Callable[[ExecutionEvent], None]

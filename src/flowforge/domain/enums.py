"""Enumerations shared by the FlowForge domain model."""

from enum import StrEnum
from typing import Final


class NodeType(StrEnum):
    """High-level execution behavior of a workflow node."""

    TRIGGER = "trigger"
    ACTION = "action"
    CONDITION = "condition"
    LOOP = "loop"
    SUBFLOW = "subflow"
    DELAY = "delay"


class RunStatus(StrEnum):
    """Lifecycle state of a workflow run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"

    @property
    def is_terminal(self) -> bool:
        """Return whether the status represents a completed run."""

        return self in _TERMINAL_RUN_STATUSES


_TERMINAL_RUN_STATUSES: Final[frozenset[RunStatus]] = frozenset(
    {
        RunStatus.SUCCEEDED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.SKIPPED,
    }
)

"""Structured errors raised by the FlowForge execution engine."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.enums import NodeType
from ..domain.errors import FlowForgeError


class EngineError(FlowForgeError):
    """Base class for all execution engine errors."""

    code = "ENGINE_ERROR"


class DuplicateHandlerError(EngineError):
    """Raised when a handler is registered twice for the same node type."""

    code = "DUPLICATE_NODE_HANDLER"

    def __init__(self, node_type: NodeType, *, kind: str | None = None) -> None:
        self.node_type = node_type
        self.kind = kind
        target = (
            f"node type {node_type.value!r} and kind {kind!r}"
            if kind is not None
            else f"node type {node_type.value!r}"
        )
        details: dict[str, Any] = {"node_type": node_type.value}
        if kind is not None:
            details["kind"] = kind
        super().__init__(
            f"A handler is already registered for {target}",
            details=details,
        )


class UnknownNodeHandlerError(EngineError):
    """Raised when no handler is registered for a node type."""

    code = "NODE_HANDLER_NOT_FOUND"

    def __init__(self, node_type: NodeType, *, node_id: str | None = None) -> None:
        self.node_type = node_type
        self.node_id = node_id
        location = f" for node {node_id!r}" if node_id is not None else ""
        details: dict[str, Any] = {"node_type": node_type.value}
        if node_id is not None:
            details["node_id"] = node_id
        super().__init__(
            f"No handler registered for node type {node_type.value!r}{location}",
            details=details,
        )


class UnknownNodeKindError(EngineError):
    """Raised when a config kind is missing or has no registered handler."""

    code = "UNKNOWN_NODE_KIND"

    def __init__(
        self,
        node_type: NodeType,
        kind: object,
        *,
        node_id: str | None = None,
        allowed: tuple[str, ...] = (),
    ) -> None:
        self.node_type = node_type
        self.kind = kind
        self.node_id = node_id
        location = f" for node {node_id!r}" if node_id is not None else ""
        if kind is None:
            message = (
                f"Node type {node_type.value!r}{location} requires a config 'kind'"
            )
            reason = "missing_kind"
        else:
            message = (
                f"No handler registered for node type {node_type.value!r} "
                f"and kind {kind!r}{location}"
            )
            reason = "unknown_kind"
        details: dict[str, Any] = {
            "node_type": node_type.value,
            "kind": kind if isinstance(kind, str) else repr(kind),
            "reason": reason,
            "allowed_kinds": list(allowed),
        }
        if node_id is not None:
            details["node_id"] = node_id
        super().__init__(message, details=details)


class InvalidRunIdError(EngineError):
    """Raised when a caller-supplied run ID is malformed."""

    code = "INVALID_RUN_ID"

    def __init__(self, run_id: object, *, pattern: str) -> None:
        self.run_id = run_id
        rendered = run_id if isinstance(run_id, str) else repr(run_id)
        super().__init__(
            f"Invalid run_id {run_id!r}: must match {pattern}",
            details={"run_id": rendered, "pattern": pattern},
        )


class TemplateResolutionError(EngineError):
    """Raised when a variable or template reference cannot be resolved safely."""

    code = "TEMPLATE_RESOLUTION_ERROR"

    def __init__(
        self,
        reference: str,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reference = reference
        self.reason = reason
        merged: dict[str, Any] = {"reference": reference, "reason": reason}
        if details is not None:
            merged.update(details)
        super().__init__(
            f"Unable to resolve template reference {reference!r}: {reason}",
            details=merged,
        )


class RunDeadlineExceededError(EngineError):
    """Raised internally when a workflow run exceeds its configured deadline."""

    code = "RUN_DEADLINE_EXCEEDED"

    def __init__(
        self,
        message: str = "Workflow execution exceeded its deadline",
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)

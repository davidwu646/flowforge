"""Structured domain errors for FlowForge."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from .enums import NodeType


class FlowForgeError(Exception):
    """Base class for all structured FlowForge errors."""

    code = "FLOWFORGE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.details: Mapping[str, Any] = MappingProxyType(
            dict(details) if details is not None else {}
        )
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the error."""

        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


class DomainError(FlowForgeError):
    """Base class for errors raised by domain operations."""

    code = "DOMAIN_ERROR"


class ValidationError(DomainError, ValueError):
    """Raised when a domain object or operation receives invalid input."""

    code = "VALIDATION_ERROR"


class InvalidIdentifierError(ValidationError):
    """Raised when a workflow, node, or edge identifier is malformed."""

    code = "INVALID_IDENTIFIER"

    def __init__(self, identifier: object, *, kind: str, pattern: str) -> None:
        self.identifier = identifier
        self.kind = kind
        self.pattern = pattern
        identifier_detail = identifier if isinstance(identifier, str) else repr(identifier)
        super().__init__(
            f"Invalid {kind} identifier {identifier!r}: must match {pattern}",
            details={
                "identifier": identifier_detail,
                "kind": kind,
                "pattern": pattern,
            },
        )


class DuplicateNodeError(ValidationError):
    """Raised when a workflow declares the same node ID more than once."""

    code = "DUPLICATE_NODE_ID"

    def __init__(
        self,
        node_id: str,
        *,
        first_index: int,
        duplicate_index: int,
    ) -> None:
        self.node_id = node_id
        self.first_index = first_index
        self.duplicate_index = duplicate_index
        super().__init__(
            f"Duplicate node id {node_id!r} at index {duplicate_index} "
            f"(first declared at index {first_index})",
            details={
                "node_id": node_id,
                "first_index": first_index,
                "duplicate_index": duplicate_index,
            },
        )


class EdgeReferenceError(ValidationError):
    """Raised when an edge references a node that is not in the workflow."""

    code = "EDGE_REFERENCE_NOT_FOUND"

    def __init__(
        self,
        *,
        source: str,
        target: str,
        missing_node_id: str,
        edge_index: int,
    ) -> None:
        self.source = source
        self.target = target
        self.missing_node_id = missing_node_id
        self.edge_index = edge_index
        super().__init__(
            f"Edge #{edge_index} ({source!r} -> {target!r}) references "
            f"unknown node {missing_node_id!r}",
            details={
                "source": source,
                "target": target,
                "missing_node_id": missing_node_id,
                "edge_index": edge_index,
            },
        )


class SelfLoopError(ValidationError):
    """Raised when an edge connects a node to itself."""

    code = "SELF_LOOP"

    def __init__(self, node_id: str, *, edge_index: int) -> None:
        self.node_id = node_id
        self.edge_index = edge_index
        super().__init__(
            f"Edge #{edge_index} creates a self-loop on node {node_id!r}",
            details={"node_id": node_id, "edge_index": edge_index},
        )


class DuplicateEdgeError(ValidationError):
    """Raised when the same directed edge is declared more than once."""

    code = "DUPLICATE_EDGE"

    def __init__(
        self,
        source: str,
        target: str,
        *,
        first_index: int,
        duplicate_index: int,
    ) -> None:
        self.source = source
        self.target = target
        self.first_index = first_index
        self.duplicate_index = duplicate_index
        super().__init__(
            f"Duplicate edge {source!r} -> {target!r} at index {duplicate_index} "
            f"(first declared at index {first_index})",
            details={
                "source": source,
                "target": target,
                "first_index": first_index,
                "duplicate_index": duplicate_index,
            },
        )


class NodeNotFoundError(ValidationError):
    """Raised when a graph query targets an unknown node ID."""

    code = "NODE_NOT_FOUND"

    def __init__(self, node_id: object, *, operation: str) -> None:
        self.node_id = node_id
        self.operation = operation
        node_detail = node_id if isinstance(node_id, str) else repr(node_id)
        super().__init__(
            f"Unknown node {node_id!r} while computing {operation}",
            details={"node_id": node_detail, "operation": operation},
        )


class InvalidNodeTypeError(ValidationError):
    """Raised when a node type is not a supported NodeType value."""

    code = "INVALID_NODE_TYPE"

    def __init__(self, node_type: object, *, node_id: str | None = None) -> None:
        self.node_type = node_type
        self.node_id = node_id
        value_detail = node_type if isinstance(node_type, str) else repr(node_type)
        location = f" for node {node_id!r}" if node_id is not None else ""
        super().__init__(
            f"Unsupported node type {node_type!r}{location}",
            details={
                "node_type": value_detail,
                "node_id": node_id,
                "allowed": [member.value for member in NodeType],
            },
        )


class CycleError(ValidationError):
    """Raised when a workflow graph contains a directed cycle."""

    code = "CYCLE_DETECTED"

    def __init__(self, cycle: Sequence[str]) -> None:
        path = tuple(cycle)
        if path and path[0] != path[-1]:
            path = (*path, path[0])
        self.cycle = path
        self.cycle_path = path
        self.cycle_length = max(0, len(path) - 1)
        rendered = " -> ".join(path)
        super().__init__(
            f"Workflow contains a cycle: {rendered}",
            details={
                "cycle": list(path),
                "cycle_length": self.cycle_length,
            },
        )


class SerializationError(ValidationError):
    """Raised when a dictionary payload cannot be deserialized safely."""

    code = "SERIALIZATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        value: object | None = None,
    ) -> None:
        self.field = field
        details: dict[str, Any] = {}
        if field is not None:
            details["field"] = field
        if value is not None:
            details["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=details)

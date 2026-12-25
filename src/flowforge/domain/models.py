"""Immutable workflow definition models and JSON serialization."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType
from typing import Any, TypeVar, cast

from .enums import NodeType
from .errors import (
    DuplicateEdgeError,
    DuplicateNodeError,
    EdgeReferenceError,
    InvalidIdentifierError,
    InvalidNodeTypeError,
    SelfLoopError,
    SerializationError,
    ValidationError,
)

IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

_NODE_FIELDS = frozenset({"id", "type", "name", "config"})
_EDGE_FIELDS = frozenset({"source", "target"})
_WORKFLOW_FIELDS = frozenset({"id", "name", "nodes", "edges", "version", "description"})

_ItemT = TypeVar("_ItemT")


def _validate_identifier(value: object, *, kind: str) -> None:
    if not isinstance(value, str) or IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise InvalidIdentifierError(
            value,
            kind=kind,
            pattern=IDENTIFIER_PATTERN.pattern,
        )


def _validate_string(value: object, *, field_name: str, model: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(
            f"{model}.{field_name} must be a string",
            details={
                "model": model,
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


def _coerce_node_type(value: object, *, node_id: str | None = None) -> NodeType:
    if isinstance(value, NodeType):
        return value
    if isinstance(value, str):
        try:
            return NodeType(value)
        except ValueError as exc:
            raise InvalidNodeTypeError(value, node_id=node_id) from exc
    raise InvalidNodeTypeError(value, node_id=node_id)


def _freeze_json_value(value: Any, *, path: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValidationError(
                f"Config value at {path} must be a finite JSON number",
                details={"field": "config", "path": path, "value": repr(value)},
            )
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValidationError(
                    f"Config object keys must be strings (at {path})",
                    details={
                        "field": "config",
                        "path": path,
                        "key_type": type(key).__name__,
                    },
                )
            frozen[key] = _freeze_json_value(nested, path=f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json_value(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    raise ValidationError(
        f"Config value at {path} is not JSON-compatible: {type(value).__name__}",
        details={
            "field": "config",
            "path": path,
            "value_type": type(value).__name__,
        },
    )


def _thaw_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json_value(item) for item in value]
    return value


def _make_hashable_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return frozenset(
            (key, _make_hashable_json(nested)) for key, nested in value.items()
        )
    if isinstance(value, (list, tuple)):
        return tuple(_make_hashable_json(item) for item in value)
    return value


def _ensure_payload(data: object, *, model: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise SerializationError(f"{model} payload must be a mapping")
    for key in data:
        if not isinstance(key, str):
            raise SerializationError(f"{model} payload contains a non-string key")
    return cast(Mapping[str, Any], data)


def _reject_unknown_fields(
    data: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    model: str,
) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise SerializationError(
            f"{model} payload contains unknown field(s): {', '.join(unknown)}",
            field=unknown[0],
        )


def _required_string(data: Mapping[str, Any], field_name: str, *, model: str) -> str:
    if field_name not in data:
        raise SerializationError(
            f"Missing required field {field_name!r} for {model}",
            field=field_name,
        )
    value = data[field_name]
    if not isinstance(value, str):
        raise SerializationError(
            f"{model}.{field_name} must be a string",
            field=field_name,
            value=value,
        )
    return value


def _optional_string(
    data: Mapping[str, Any],
    field_name: str,
    *,
    model: str,
    default: str,
) -> str:
    if field_name not in data:
        return default
    value = data[field_name]
    if not isinstance(value, str):
        raise SerializationError(
            f"{model}.{field_name} must be a string",
            field=field_name,
            value=value,
        )
    return value


def _empty_config() -> Mapping[str, Any]:
    return MappingProxyType({})


def _normalize_items(
    value: object,
    *,
    expected_type: type[_ItemT],
    field_name: str,
) -> tuple[_ItemT, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ValidationError(
            f"WorkflowDefinition.{field_name} must be a sequence of "
            f"{expected_type.__name__} instances",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    items = tuple(value)
    for index, item in enumerate(items):
        if not isinstance(item, expected_type):
            raise ValidationError(
                f"WorkflowDefinition.{field_name}[{index}] must be a "
                f"{expected_type.__name__} instance",
                details={
                    "field": field_name,
                    "index": index,
                    "value_type": type(item).__name__,
                },
            )
    return items


@dataclass(frozen=True, slots=True)
class NodeDefinition:
    """Immutable declaration of one workflow node."""

    id: str
    type: NodeType
    name: str = ""
    config: Mapping[str, Any] = field(default_factory=_empty_config)

    def __post_init__(self) -> None:
        _validate_identifier(self.id, kind="node")
        _validate_string(self.name, field_name="name", model="NodeDefinition")
        node_type = _coerce_node_type(self.type, node_id=self.id)
        object.__setattr__(self, "type", node_type)

        if not isinstance(self.config, Mapping):
            raise ValidationError(
                "NodeDefinition.config must be a mapping",
                details={"field": "config", "value_type": type(self.config).__name__},
            )
        frozen_config = _freeze_json_value(dict(self.config), path="config")
        object.__setattr__(self, "config", frozen_config)

    def __hash__(self) -> int:
        return hash(
            (self.id, self.type, self.name, _make_hashable_json(self.config))
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the node to JSON-compatible primitives."""

        return {
            "id": self.id,
            "type": self.type.value,
            "name": self.name,
            "config": _thaw_json_value(self.config),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NodeDefinition:
        """Deserialize and validate a node definition."""

        payload = _ensure_payload(data, model="NodeDefinition")
        _reject_unknown_fields(payload, _NODE_FIELDS, model="NodeDefinition")
        node_id = _required_string(payload, "id", model="NodeDefinition")
        if "type" not in payload:
            raise SerializationError(
                "Missing required field 'type' for NodeDefinition",
                field="type",
            )
        raw_type = payload["type"]
        if not isinstance(raw_type, (NodeType, str)):
            raise SerializationError(
                "NodeDefinition.type must be a string or NodeType",
                field="type",
                value=raw_type,
            )
        name = _optional_string(payload, "name", model="NodeDefinition", default="")
        raw_config = payload.get("config", {})
        if not isinstance(raw_config, Mapping):
            raise SerializationError(
                "NodeDefinition.config must be a mapping",
                field="config",
                value=raw_config,
            )
        return cls(
            id=node_id,
            type=_coerce_node_type(raw_type, node_id=node_id),
            name=name,
            config=raw_config,
        )


@dataclass(frozen=True, slots=True)
class EdgeDefinition:
    """Immutable directed edge between two workflow nodes."""

    source: str
    target: str

    def __post_init__(self) -> None:
        _validate_identifier(self.source, kind="edge source")
        _validate_identifier(self.target, kind="edge target")

    def to_dict(self) -> dict[str, str]:
        """Serialize the edge to JSON-compatible primitives."""

        return {"source": self.source, "target": self.target}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EdgeDefinition:
        """Deserialize and validate an edge definition."""

        payload = _ensure_payload(data, model="EdgeDefinition")
        _reject_unknown_fields(payload, _EDGE_FIELDS, model="EdgeDefinition")
        source = _required_string(payload, "source", model="EdgeDefinition")
        target = _required_string(payload, "target", model="EdgeDefinition")
        return cls(source=source, target=target)


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    """Immutable workflow graph with structural and DAG validation helpers."""

    id: str
    name: str = ""
    nodes: tuple[NodeDefinition, ...] = ()
    edges: tuple[EdgeDefinition, ...] = ()
    version: str = "1"
    description: str = ""

    def __post_init__(self) -> None:
        _validate_identifier(self.id, kind="workflow")
        _validate_string(self.name, field_name="name", model="WorkflowDefinition")
        _validate_string(self.version, field_name="version", model="WorkflowDefinition")
        _validate_string(
            self.description,
            field_name="description",
            model="WorkflowDefinition",
        )

        nodes = _normalize_items(
            self.nodes,
            expected_type=NodeDefinition,
            field_name="nodes",
        )
        edges = _normalize_items(
            self.edges,
            expected_type=EdgeDefinition,
            field_name="edges",
        )
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "edges", edges)

        node_indexes: dict[str, int] = {}
        for index, node in enumerate(nodes):
            if node.id in node_indexes:
                raise DuplicateNodeError(
                    node.id,
                    first_index=node_indexes[node.id],
                    duplicate_index=index,
                )
            node_indexes[node.id] = index

        node_ids = frozenset(node_indexes)
        edge_indexes: dict[tuple[str, str], int] = {}
        for index, edge in enumerate(edges):
            if edge.source == edge.target:
                raise SelfLoopError(edge.source, edge_index=index)
            if edge.source not in node_ids:
                raise EdgeReferenceError(
                    source=edge.source,
                    target=edge.target,
                    missing_node_id=edge.source,
                    edge_index=index,
                )
            if edge.target not in node_ids:
                raise EdgeReferenceError(
                    source=edge.source,
                    target=edge.target,
                    missing_node_id=edge.target,
                    edge_index=index,
                )
            edge_key = (edge.source, edge.target)
            if edge_key in edge_indexes:
                raise DuplicateEdgeError(
                    edge.source,
                    edge.target,
                    first_index=edge_indexes[edge_key],
                    duplicate_index=index,
                )
            edge_indexes[edge_key] = index

    def validate(self) -> None:
        """Run all workflow-level validation, including cycle detection."""

        self.validate_dag()

    def validate_dag(self) -> None:
        """Validate that the workflow graph is acyclic."""

        from . import dag

        dag.validate_dag(self)

    def topological_sort(self) -> tuple[str, ...]:
        """Return node IDs in deterministic topological order."""

        from . import dag

        return dag.topological_sort(self)

    def indegree(self, node_id: str) -> int:
        """Return the number of direct incoming edges for a node."""

        from . import dag

        return dag.indegree(self, node_id)

    def outdegree(self, node_id: str) -> int:
        """Return the number of direct outgoing edges for a node."""

        from . import dag

        return dag.outdegree(self, node_id)

    def upstream(self, node_id: str, *, transitive: bool = False) -> tuple[str, ...]:
        """Return direct or transitive upstream node IDs in sorted order."""

        from . import dag

        return dag.upstream_nodes(self, node_id, transitive=transitive)

    def downstream(self, node_id: str, *, transitive: bool = False) -> tuple[str, ...]:
        """Return direct or transitive downstream node IDs in sorted order."""

        from . import dag

        return dag.downstream_nodes(self, node_id, transitive=transitive)

    @property
    def entry_nodes(self) -> tuple[str, ...]:
        """Return node IDs with no incoming edges, sorted lexicographically."""

        from . import dag

        return dag.entry_nodes(self)

    @property
    def exit_nodes(self) -> tuple[str, ...]:
        """Return node IDs with no outgoing edges, sorted lexicographically."""

        from . import dag

        return dag.exit_nodes(self)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the workflow to JSON-compatible primitives."""

        return {
            "id": self.id,
            "name": self.name,
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "version": self.version,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowDefinition:
        """Deserialize and validate a workflow definition."""

        payload = _ensure_payload(data, model="WorkflowDefinition")
        _reject_unknown_fields(payload, _WORKFLOW_FIELDS, model="WorkflowDefinition")
        workflow_id = _required_string(payload, "id", model="WorkflowDefinition")
        name = _optional_string(
            payload,
            "name",
            model="WorkflowDefinition",
            default="",
        )
        version = _optional_string(
            payload,
            "version",
            model="WorkflowDefinition",
            default="1",
        )
        description = _optional_string(
            payload,
            "description",
            model="WorkflowDefinition",
            default="",
        )

        raw_nodes = payload.get("nodes", [])
        if isinstance(raw_nodes, (str, bytes, bytearray)) or not isinstance(
            raw_nodes, Sequence
        ):
            raise SerializationError(
                "WorkflowDefinition.nodes must be a sequence",
                field="nodes",
                value=raw_nodes,
            )
        nodes: list[NodeDefinition] = []
        for index, raw_node in enumerate(raw_nodes):
            if not isinstance(raw_node, Mapping):
                raise SerializationError(
                    f"WorkflowDefinition.nodes[{index}] must be a mapping",
                    field=f"nodes[{index}]",
                    value=raw_node,
                )
            nodes.append(NodeDefinition.from_dict(raw_node))

        raw_edges = payload.get("edges", [])
        if isinstance(raw_edges, (str, bytes, bytearray)) or not isinstance(
            raw_edges, Sequence
        ):
            raise SerializationError(
                "WorkflowDefinition.edges must be a sequence",
                field="edges",
                value=raw_edges,
            )
        edges: list[EdgeDefinition] = []
        for index, raw_edge in enumerate(raw_edges):
            if not isinstance(raw_edge, Mapping):
                raise SerializationError(
                    f"WorkflowDefinition.edges[{index}] must be a mapping",
                    field=f"edges[{index}]",
                    value=raw_edge,
                )
            edges.append(EdgeDefinition.from_dict(raw_edge))

        return cls(
            id=workflow_id,
            name=name,
            nodes=tuple(nodes),
            edges=tuple(edges),
            version=version,
            description=description,
        )

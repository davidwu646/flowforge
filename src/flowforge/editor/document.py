"""Immutable visual editor document model and pure functional updates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from ._core import (
    freeze_json,
    hashable_json,
    normalize_timestamp,
    require_bool,
    require_non_empty_string,
    require_string,
    utc_now,
)
from .errors import (
    EditorDuplicateError,
    EditorNotFoundError,
    EditorValidationError,
)
from .geometry import Point, Size, Viewport, coerce_point, coerce_size
from ._validation import normalize_models, validate_document_graph

DEFAULT_NODE_SIZE = Size(200.0, 80.0)
DEFAULT_GROUP_COLOR = "#6366f1"
DEFAULT_SOURCE_PORT = "out"
DEFAULT_TARGET_PORT = "in"


def _normalize_ports(value: object, *, field_name: str) -> tuple[EditorPort, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise EditorValidationError(
            f"EditorNode.{field_name} must be a sequence of ports",
            details={
                "field": field_name,
                "model": "EditorNode",
                "value_type": type(value).__name__,
            },
        )
    if not isinstance(value, Iterable):
        raise EditorValidationError(
            f"EditorNode.{field_name} must be a sequence of ports",
            details={
                "field": field_name,
                "model": "EditorNode",
                "value_type": type(value).__name__,
            },
        )
    ports: list[EditorPort] = []
    indexes: dict[str, int] = {}
    for index, item in enumerate(value):
        if isinstance(item, EditorPort):
            port = item
        elif isinstance(item, str):
            port = EditorPort(id=item)
        elif isinstance(item, Mapping):
            if "id" not in item:
                raise EditorValidationError(
                    f"EditorNode.{field_name}[{index}] requires a port id",
                    details={"field": f"{field_name}[{index}]", "reason": "missing_id"},
                )
            port = EditorPort(
                id=item["id"],
                label=item.get("label", ""),
                type=item.get("type", "any"),
                required=item.get("required", False),
            )
        else:
            raise EditorValidationError(
                f"EditorNode.{field_name}[{index}] must be an EditorPort or string",
                details={
                    "field": f"{field_name}[{index}]",
                    "value_type": type(item).__name__,
                },
            )
        if port.id in indexes:
            raise EditorDuplicateError(
                "port",
                port.id,
                first_index=indexes[port.id],
                duplicate_index=index,
                details={"field": field_name},
            )
        indexes[port.id] = index
        ports.append(port)
    return tuple(ports)


@dataclass(frozen=True, slots=True)
class EditorPort:
    """Declaration of one input or output port on an editor node."""

    id: str
    label: str = ""
    type: str = "any"
    required: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            require_non_empty_string(self.id, field="id", model="EditorPort"),
        )
        object.__setattr__(
            self,
            "label",
            require_string(self.label, field="label", model="EditorPort"),
        )
        object.__setattr__(
            self,
            "type",
            require_non_empty_string(self.type, field="type", model="EditorPort"),
        )
        object.__setattr__(
            self,
            "required",
            require_bool(self.required, field="required", model="EditorPort"),
        )

    @property
    def data_type(self) -> str:
        """Alias for the declared port data type."""

        return self.type


@dataclass(frozen=True, slots=True)
class EditorNode:
    """Immutable node rendered on the visual editor canvas."""

    id: str
    type: str
    label: str = ""
    position: Point = field(default_factory=Point)
    size: Size = field(default_factory=lambda: DEFAULT_NODE_SIZE)
    config: Mapping[str, Any] = field(default_factory=dict)
    inputs: tuple[EditorPort, ...] = ()
    outputs: tuple[EditorPort, ...] = ()
    disabled: bool = False
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            require_non_empty_string(self.id, field="id", model="EditorNode"),
        )
        object.__setattr__(
            self,
            "type",
            require_non_empty_string(self.type, field="type", model="EditorNode"),
        )
        object.__setattr__(
            self,
            "label",
            require_string(self.label, field="label", model="EditorNode"),
        )
        object.__setattr__(
            self,
            "position",
            coerce_point(self.position, field="position", model="EditorNode"),
        )
        object.__setattr__(
            self,
            "size",
            coerce_size(self.size, field="size", model="EditorNode"),
        )
        if not isinstance(self.config, Mapping):
            raise EditorValidationError(
                "EditorNode.config must be a mapping",
                details={
                    "field": "config",
                    "model": "EditorNode",
                    "value_type": type(self.config).__name__,
                },
            )
        object.__setattr__(self, "config", freeze_json(self.config, path="config"))
        object.__setattr__(self, "inputs", _normalize_ports(self.inputs, field_name="inputs"))
        object.__setattr__(
            self, "outputs", _normalize_ports(self.outputs, field_name="outputs")
        )
        object.__setattr__(
            self,
            "disabled",
            require_bool(self.disabled, field="disabled", model="EditorNode"),
        )
        object.__setattr__(
            self,
            "notes",
            require_string(self.notes, field="notes", model="EditorNode"),
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.id,
                self.type,
                self.label,
                self.position,
                self.size,
                hashable_json(self.config),
                self.inputs,
                self.outputs,
                self.disabled,
                self.notes,
            )
        )

    @property
    def input_ids(self) -> tuple[str, ...]:
        """Return declared input port IDs in declaration order."""

        return tuple(port.id for port in self.inputs)

    @property
    def output_ids(self) -> tuple[str, ...]:
        """Return declared output port IDs in declaration order."""

        return tuple(port.id for port in self.outputs)

    def with_position(self, position: Point) -> EditorNode:
        """Return a copy of this node moved to an absolute position."""

        return replace(self, position=position)


@dataclass(frozen=True, slots=True)
class EditorEdge:
    """Immutable connection between two node ports."""

    id: str
    source: str
    target: str
    source_port: str = DEFAULT_SOURCE_PORT
    target_port: str = DEFAULT_TARGET_PORT
    label: str = ""
    condition: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            require_non_empty_string(self.id, field="id", model="EditorEdge"),
        )
        object.__setattr__(
            self,
            "source",
            require_non_empty_string(self.source, field="source", model="EditorEdge"),
        )
        object.__setattr__(
            self,
            "target",
            require_non_empty_string(self.target, field="target", model="EditorEdge"),
        )
        object.__setattr__(
            self,
            "source_port",
            require_non_empty_string(
                self.source_port, field="source_port", model="EditorEdge"
            ),
        )
        object.__setattr__(
            self,
            "target_port",
            require_non_empty_string(
                self.target_port, field="target_port", model="EditorEdge"
            ),
        )
        object.__setattr__(
            self,
            "label",
            require_string(self.label, field="label", model="EditorEdge"),
        )
        if self.condition is not None and not isinstance(self.condition, str):
            raise EditorValidationError(
                "EditorEdge.condition must be a string or None",
                details={
                    "field": "condition",
                    "model": "EditorEdge",
                    "value_type": type(self.condition).__name__,
                },
            )

    @property
    def source_node(self) -> str:
        """Alias for the source node identifier."""

        return self.source

    @property
    def target_node(self) -> str:
        """Alias for the target node identifier."""

        return self.target

    @property
    def connection_key(self) -> tuple[str, str, str, str]:
        """Return the endpoint/port tuple used for duplicate detection."""

        return (self.source, self.source_port, self.target, self.target_port)


@dataclass(frozen=True, slots=True)
class EditorGroup:
    """Immutable visual grouping of editor nodes."""

    id: str
    label: str = ""
    node_ids: tuple[str, ...] = ()
    color: str = DEFAULT_GROUP_COLOR
    collapsed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            require_non_empty_string(self.id, field="id", model="EditorGroup"),
        )
        object.__setattr__(
            self,
            "label",
            require_string(self.label, field="label", model="EditorGroup"),
        )
        object.__setattr__(
            self,
            "color",
            require_string(self.color, field="color", model="EditorGroup"),
        )
        object.__setattr__(
            self,
            "collapsed",
            require_bool(self.collapsed, field="collapsed", model="EditorGroup"),
        )
        if isinstance(self.node_ids, (str, bytes, bytearray, Mapping)):
            raise EditorValidationError(
                "EditorGroup.node_ids must be a sequence of node IDs",
                details={
                    "field": "node_ids",
                    "model": "EditorGroup",
                    "value_type": type(self.node_ids).__name__,
                },
            )
        if not isinstance(self.node_ids, Iterable):
            raise EditorValidationError(
                "EditorGroup.node_ids must be a sequence of node IDs",
                details={
                    "field": "node_ids",
                    "model": "EditorGroup",
                    "value_type": type(self.node_ids).__name__,
                },
            )
        indexes: dict[str, int] = {}
        normalized: list[str] = []
        for index, node_id in enumerate(self.node_ids):
            validated = require_non_empty_string(
                node_id, field=f"node_ids[{index}]", model="EditorGroup"
            )
            if validated in indexes:
                raise EditorDuplicateError(
                    "group node",
                    validated,
                    first_index=indexes[validated],
                    duplicate_index=index,
                    details={"field": "node_ids"},
                )
            indexes[validated] = index
            normalized.append(validated)
        object.__setattr__(self, "node_ids", tuple(normalized))


@dataclass(frozen=True, slots=True)
class EditorDocument:
    """Immutable, validated visual editor document with versioned updates."""

    id: str
    name: str = ""
    version: int = 1
    nodes: tuple[EditorNode, ...] = ()
    edges: tuple[EditorEdge, ...] = ()
    groups: tuple[EditorGroup, ...] = ()
    viewport: Viewport = field(default_factory=Viewport)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    created: datetime | str | None = None
    updated: datetime | str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            require_non_empty_string(self.id, field="id", model="EditorDocument"),
        )
        object.__setattr__(
            self,
            "name",
            require_string(self.name, field="name", model="EditorDocument"),
        )
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise EditorValidationError(
                "EditorDocument.version must be an integer",
                details={
                    "field": "version",
                    "model": "EditorDocument",
                    "value_type": type(self.version).__name__,
                },
            )
        if self.version < 1:
            raise EditorValidationError(
                "EditorDocument.version must be at least 1",
                details={"field": "version", "model": "EditorDocument", "value": self.version},
            )
        nodes = normalize_models(
            self.nodes, EditorNode, field_name="nodes", model="EditorDocument"
        )
        edges = normalize_models(
            self.edges, EditorEdge, field_name="edges", model="EditorDocument"
        )
        groups = normalize_models(
            self.groups, EditorGroup, field_name="groups", model="EditorDocument"
        )
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "edges", edges)
        object.__setattr__(self, "groups", groups)

        if isinstance(self.viewport, Viewport):
            viewport = self.viewport
        elif isinstance(self.viewport, Mapping):
            viewport = Viewport.from_dict(self.viewport)
        else:
            raise EditorValidationError(
                "EditorDocument.viewport must be a Viewport",
                details={
                    "field": "viewport",
                    "model": "EditorDocument",
                    "value_type": type(self.viewport).__name__,
                },
            )
        object.__setattr__(self, "viewport", viewport)
        if not isinstance(self.metadata, Mapping):
            raise EditorValidationError(
                "EditorDocument.metadata must be a mapping",
                details={
                    "field": "metadata",
                    "model": "EditorDocument",
                    "value_type": type(self.metadata).__name__,
                },
            )
        object.__setattr__(self, "metadata", freeze_json(self.metadata, path="metadata"))

        created_input, updated_input = self.created, self.updated
        if created_input is None and updated_input is None:
            created = updated = utc_now()
        elif created_input is None:
            created = updated = normalize_timestamp(updated_input, field_name="updated")
        elif updated_input is None:
            created = updated = normalize_timestamp(created_input, field_name="created")
        else:
            created = normalize_timestamp(created_input, field_name="created")
            updated = normalize_timestamp(updated_input, field_name="updated")
        if updated < created:
            raise EditorValidationError(
                "EditorDocument.updated must not be earlier than created",
                details={"field": "updated", "reason": "updated_before_created"},
            )
        object.__setattr__(self, "created", created)
        object.__setattr__(self, "updated", updated)

        validate_document_graph(nodes, edges, groups)

    def __hash__(self) -> int:
        return hash(
            (
                self.id,
                self.name,
                self.version,
                self.nodes,
                self.edges,
                self.groups,
                self.viewport,
                hashable_json(self.metadata),
                self.created,
                self.updated,
            )
        )

    def _evolve(self, **changes: Any) -> EditorDocument:
        now = utc_now()
        current = self.updated if isinstance(self.updated, datetime) else utc_now()
        updated = now if now >= current else current
        return replace(self, version=self.version + 1, updated=updated, **changes)

    def with_node(self, node: EditorNode) -> EditorDocument:
        """Add or replace a node by id and increment the document version."""

        if not isinstance(node, EditorNode):
            raise EditorValidationError(
                "with_node expects an EditorNode",
                details={"field": "node", "value_type": type(node).__name__},
            )
        nodes = list(self.nodes)
        for index, existing in enumerate(nodes):
            if existing.id == node.id:
                nodes[index] = node
                break
        else:
            nodes.append(node)
        return self._evolve(nodes=tuple(nodes))

    def without_node(self, node_id: str) -> EditorDocument:
        """Remove a node and cascade edge and group-reference cleanup."""

        remaining_nodes = tuple(node for node in self.nodes if node.id != node_id)
        if len(remaining_nodes) == len(self.nodes):
            raise EditorNotFoundError("node", node_id, operation="without_node")
        remaining_edges = tuple(
            edge for edge in self.edges if edge.source != node_id and edge.target != node_id
        )
        remaining_groups = tuple(
            replace(
                group,
                node_ids=tuple(member for member in group.node_ids if member != node_id),
            )
            for group in self.groups
        )
        return self._evolve(
            nodes=remaining_nodes,
            edges=remaining_edges,
            groups=remaining_groups,
        )

    def move_node(self, node_id: str, position: Point) -> EditorDocument:
        """Move a node to an absolute position and increment the version."""

        moved = False
        nodes: list[EditorNode] = []
        for node in self.nodes:
            if node.id == node_id:
                nodes.append(node.with_position(position))
                moved = True
            else:
                nodes.append(node)
        if not moved:
            raise EditorNotFoundError("node", node_id, operation="move_node")
        return self._evolve(nodes=tuple(nodes))

    def with_edge(self, edge: EditorEdge) -> EditorDocument:
        """Add or replace an edge by id and increment the document version."""

        if not isinstance(edge, EditorEdge):
            raise EditorValidationError(
                "with_edge expects an EditorEdge",
                details={"field": "edge", "value_type": type(edge).__name__},
            )
        edges = list(self.edges)
        for index, existing in enumerate(edges):
            if existing.id == edge.id:
                edges[index] = edge
                break
        else:
            edges.append(edge)
        return self._evolve(edges=tuple(edges))

    def without_edge(self, edge_id: str) -> EditorDocument:
        """Remove an edge by id and increment the document version."""

        remaining = tuple(edge for edge in self.edges if edge.id != edge_id)
        if len(remaining) == len(self.edges):
            raise EditorNotFoundError("edge", edge_id, operation="without_edge")
        return self._evolve(edges=remaining)

    def with_group(self, group: EditorGroup) -> EditorDocument:
        """Add or replace a group by id and increment the document version."""

        if not isinstance(group, EditorGroup):
            raise EditorValidationError(
                "with_group expects an EditorGroup",
                details={"field": "group", "value_type": type(group).__name__},
            )
        groups = list(self.groups)
        for index, existing in enumerate(groups):
            if existing.id == group.id:
                groups[index] = group
                break
        else:
            groups.append(group)
        return self._evolve(groups=tuple(groups))

    def without_group(self, group_id: str) -> EditorDocument:
        """Remove a group by id and increment the document version."""

        remaining = tuple(group for group in self.groups if group.id != group_id)
        if len(remaining) == len(self.groups):
            raise EditorNotFoundError("group", group_id, operation="without_group")
        return self._evolve(groups=remaining)

    def with_viewport(self, viewport: Viewport) -> EditorDocument:
        """Replace the viewport and increment the document version."""

        if not isinstance(viewport, Viewport):
            raise EditorValidationError(
                "with_viewport expects a Viewport",
                details={"field": "viewport", "value_type": type(viewport).__name__},
            )
        return self._evolve(viewport=viewport)

    def with_metadata(self, metadata: Mapping[str, Any]) -> EditorDocument:
        """Replace frozen metadata and increment the document version."""

        if not isinstance(metadata, Mapping):
            raise EditorValidationError(
                "with_metadata expects a mapping",
                details={"field": "metadata", "value_type": type(metadata).__name__},
            )
        return self._evolve(metadata=metadata)

    def with_name(self, name: str) -> EditorDocument:
        """Rename the document and increment the version."""

        return self._evolve(
            name=require_string(name, field="name", model="EditorDocument")
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the document using the editor serialization module."""

        from .serialization import document_to_dict

        return document_to_dict(self)


__all__ = [
    "DEFAULT_GROUP_COLOR",
    "DEFAULT_NODE_SIZE",
    "DEFAULT_SOURCE_PORT",
    "DEFAULT_TARGET_PORT",
    "EditorDocument",
    "EditorEdge",
    "EditorGroup",
    "EditorNode",
    "EditorPort",
]

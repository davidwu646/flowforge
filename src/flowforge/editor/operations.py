"""Serializable command objects for pure editor document mutations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, ClassVar, TypeVar

from ._core import coerce_finite_float, freeze_json, require_non_empty_string, require_string, thaw_json
from ._operation_helpers import capture_removed_node, operation_to_dict as _serialize_operation, parse_operation
from .document import EditorDocument, EditorEdge, EditorGroup, EditorNode
from .errors import EditorError, EditorOperationError
from .geometry import Point, Viewport
from .serialization import _edge_to_dict, _group_to_dict, _node_to_dict, _parse_edge, _parse_group, _parse_viewport

_OpT = TypeVar("_OpT", bound="Operation")


def _error(operation: str, exc: Exception) -> EditorOperationError:
    if isinstance(exc, EditorOperationError): return exc
    details: dict[str, Any] = {"cause": type(exc).__name__}
    if isinstance(exc, EditorError): details["cause_details"] = dict(exc.details)
    return EditorOperationError(f"{operation} failed: {exc}", operation=operation, details=details)


def _doc(document: object, operation: str) -> EditorDocument:
    if not isinstance(document, EditorDocument): raise EditorOperationError(f"{operation} expects an EditorDocument", operation=operation, details={"value_type": type(document).__name__})
    return document


def _ids(values: object, *, operation: str) -> tuple[str, ...]:
    if isinstance(values, str):
        items = [values]
    elif isinstance(values, (bytes, bytearray, Mapping)) or not isinstance(values, Iterable):
        raise EditorOperationError(f"{operation}.node_ids must be an iterable", operation=operation)
    else:
        items = list(values)
    result: list[str] = []
    for item in items:
        try:
            value = require_non_empty_string(item, field="node_ids", model=operation)
        except EditorError as exc:
            raise _error(operation, exc) from exc
        if value not in result:
            result.append(value)
    if not result:
        raise EditorOperationError(f"{operation}.node_ids must not be empty", operation=operation, details={"reason": "empty"})
    return tuple(result)


def _sequence(value: object, operation: str, field: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable): raise EditorOperationError(f"{operation}.{field} must be an iterable", operation=operation)
    return tuple(value)


def _node(doc: EditorDocument, node_id: str, operation: str) -> EditorNode:
    node = next((item for item in doc.nodes if item.id == node_id), None)
    if node is not None: return node
    raise EditorOperationError(f"node {node_id!r} was not found during {operation}", operation=operation, details={"resource": "node", "identifier": node_id})


def _parse_node_payload(value: object, *, operation: str, field: str = "node") -> EditorNode:
    from .serialization import _parse_node
    try: return _parse_node(value, path=field)
    except EditorError as exc:
        raise _error(operation, exc) from exc


def _evolve(document: EditorDocument, *, nodes: Any = None, edges: Any = None, groups: Any = None) -> EditorDocument:
    changes = {key: value for key, value in (("nodes", nodes), ("edges", edges), ("groups", groups)) if value is not None}
    return document._evolve(**changes)


class Operation(ABC):
    """Command interface with pure apply, inverse generation, and serialization."""

    type_name: ClassVar[str] = "operation"

    @abstractmethod
    def apply(self, document: EditorDocument) -> EditorDocument: ...

    @abstractmethod
    def invert(self, document_before: EditorDocument) -> Operation: ...

    @abstractmethod
    def describe(self) -> str: ...

    @abstractmethod
    def to_dict(self) -> dict[str, Any]: ...

    @classmethod
    def from_dict(cls: type[_OpT], data: Mapping[str, Any]) -> _OpT:
        operation = parse_operation(data, globals())
        if cls is not Operation and not isinstance(operation, cls):
            raise EditorOperationError(f"Expected {cls.__name__}, got {type(operation).__name__}", operation="Operation.from_dict")
        return operation  # type: ignore[return-value]


class _DeleteMarker:
    __slots__ = ()

    def __repr__(self) -> str:
        return "DELETE"


DELETE = _DeleteMarker()


@dataclass(frozen=True, slots=True)
class AddNode(Operation):
    node: EditorNode
    type_name: ClassVar[str] = "add_node"

    def __post_init__(self) -> None:
        if not isinstance(self.node, EditorNode): raise EditorOperationError("AddNode.node must be an EditorNode", operation="add_node")

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "add_node")
        try:
            if any(item.id == self.node.id for item in doc.nodes):
                raise EditorOperationError(f"node {self.node.id!r} already exists", operation="add_node", details={"resource": "node", "identifier": self.node.id})
            return doc.with_node(self.node)
        except Exception as exc:
            raise _error("add_node", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        _doc(document_before, "add_node.invert")
        return RemoveNode(self.node.id)

    def describe(self) -> str:
        return f"Add node {self.node.id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "node": _node_to_dict(self.node)}


@dataclass(frozen=True, slots=True)
class RestoreNode(Operation):
    """Restore a node with edges and group memberships removed by a cascade."""

    node: EditorNode
    edges: tuple[EditorEdge, ...] = ()
    groups: tuple[EditorGroup, ...] = ()
    type_name: ClassVar[str] = "restore_node"

    def __post_init__(self) -> None:
        if not isinstance(self.node, EditorNode): raise EditorOperationError("RestoreNode.node must be an EditorNode", operation="restore_node")
        object.__setattr__(self, "edges", _sequence(self.edges, "restore_node", "edges"))
        object.__setattr__(self, "groups", _sequence(self.groups, "restore_node", "groups"))
        if any(not isinstance(item, EditorEdge) for item in self.edges) or any(not isinstance(item, EditorGroup) for item in self.groups):
            raise EditorOperationError("RestoreNode snapshots must contain EditorEdge and EditorGroup values", operation="restore_node")

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "restore_node")
        try:
            if any(item.id == self.node.id for item in doc.nodes):
                raise EditorOperationError(f"node {self.node.id!r} already exists", operation="restore_node")
            edges = list(doc.edges)
            edge_ids = {item.id for item in edges}
            for edge in self.edges:
                if edge.id in edge_ids:
                    raise EditorOperationError(f"edge {edge.id!r} already exists", operation="restore_node")
                edge_ids.add(edge.id)
                edges.append(edge)
            groups = list(doc.groups)
            group_indexes = {item.id: index for index, item in enumerate(groups)}
            for group in self.groups:
                index = group_indexes.get(group.id)
                if index is None:
                    raise EditorOperationError(f"group {group.id!r} was not found during restore_node", operation="restore_node")
                groups[index] = group
            return _evolve(doc, nodes=(*doc.nodes, self.node), edges=tuple(edges), groups=tuple(groups))
        except Exception as exc:
            raise _error("restore_node", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        _doc(document_before, "restore_node.invert")
        return RemoveNode(self.node.id)

    def describe(self) -> str:
        return f"Restore node {self.node.id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "node": _node_to_dict(self.node), "edges": [_edge_to_dict(item) for item in self.edges], "groups": [_group_to_dict(item) for item in self.groups]}


@dataclass(frozen=True, slots=True)
class RemoveNode(Operation):
    node_id: str
    type_name: ClassVar[str] = "remove_node"

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "node_id", require_non_empty_string(self.node_id, field="node_id", model="RemoveNode"))
        except EditorError as exc:
            raise _error("remove_node", exc) from exc

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "remove_node")
        try:
            _node(doc, self.node_id, "remove_node")
            nodes = tuple(item for item in doc.nodes if item.id != self.node_id)
            edges = tuple(item for item in doc.edges if item.source != self.node_id and item.target != self.node_id)
            groups = tuple(replace(group, node_ids=tuple(member for member in group.node_ids if member != self.node_id)) for group in doc.groups)
            return _evolve(doc, nodes=nodes, edges=edges, groups=groups)
        except Exception as exc:
            raise _error("remove_node", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "remove_node.invert")
        try:
            node, edges, groups = capture_removed_node(doc, self.node_id, "remove_node.invert")
            return RestoreNode(node, edges, groups)
        except Exception as exc:
            raise _error("remove_node.invert", exc) from exc

    def describe(self) -> str:
        return f"Remove node {self.node_id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "node_id": self.node_id}


@dataclass(frozen=True, slots=True)
class MoveNodes(Operation):
    node_ids: tuple[str, ...]
    dx: float = 0.0
    dy: float = 0.0
    targets: tuple[tuple[str, Point], ...] = ()
    type_name: ClassVar[str] = "move_nodes"

    def __post_init__(self) -> None:
        normalized = _ids(self.node_ids, operation="MoveNodes")
        object.__setattr__(self, "node_ids", normalized)
        try:
            dx = coerce_finite_float(self.dx, field="dx", model="MoveNodes")
            dy = coerce_finite_float(self.dy, field="dy", model="MoveNodes")
        except EditorError as exc:
            raise _error("move_nodes", exc) from exc
        object.__setattr__(self, "dx", dx); object.__setattr__(self, "dy", dy)
        pairs = _sequence(self.targets, "move_nodes", "targets")
        if not pairs:
            object.__setattr__(self, "targets", ())
            return
        targets: list[tuple[str, Point]] = []
        for item in pairs:
            if not isinstance(item, Sequence) or len(item) != 2 or not isinstance(item[1], Point):
                raise EditorOperationError("MoveNodes targets must be (node_id, Point) pairs", operation="move_nodes")
            try:
                node_id = require_non_empty_string(item[0], field="targets", model="MoveNodes")
            except EditorError as exc:
                raise _error("move_nodes", exc) from exc
            if any(existing == node_id for existing, _ in targets):
                raise EditorOperationError(f"duplicate MoveNodes target {node_id!r}", operation="move_nodes")
            targets.append((node_id, item[1]))
        if dx != 0.0 or dy != 0.0 or {item[0] for item in targets} != set(normalized):
            raise EditorOperationError("MoveNodes targets must match node_ids and cannot combine with a delta", operation="move_nodes")
        object.__setattr__(self, "targets", tuple(targets))

    @property
    def delta(self) -> Point:
        return Point(self.dx, self.dy)

    @property
    def positions(self) -> tuple[tuple[str, Point], ...]:
        return self.targets

    @classmethod
    def relative(cls, node_ids: Iterable[str] | str, dx: float, dy: float) -> MoveNodes:
        return cls(_ids(node_ids, operation="MoveNodes"), dx=dx, dy=dy)

    by = relative
    from_delta = relative

    @classmethod
    def absolute(cls, positions: Mapping[str, Point] | Iterable[tuple[str, Point]]) -> MoveNodes:
        pairs = list(positions.items()) if isinstance(positions, Mapping) else list(positions)
        if not pairs:
            raise EditorOperationError("MoveNodes.absolute requires at least one position", operation="move_nodes")
        return cls(_ids([item[0] for item in pairs], operation="MoveNodes"), targets=tuple(pairs))

    to = absolute
    from_positions = absolute

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "move_nodes")
        try:
            targets = dict(self.targets)
            selected = set(self.node_ids)
            for node_id in self.node_ids:
                _node(doc, node_id, "move_nodes")
            nodes = tuple(
                item.with_position(targets[item.id] if targets else Point(item.position.x + self.dx, item.position.y + self.dy)) if item.id in selected else item
                for item in doc.nodes
            )
            return _evolve(doc, nodes=nodes)
        except Exception as exc:
            raise _error("move_nodes", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "move_nodes.invert")
        if self.targets:
            return MoveNodes.absolute([(node_id, _node(doc, node_id, "move_nodes.invert").position) for node_id, _ in self.targets])
        return MoveNodes.relative(self.node_ids, -self.dx, -self.dy)

    def describe(self) -> str:
        ids = ", ".join(self.node_ids)
        return f"Move nodes {ids} to absolute positions" if self.targets else f"Move nodes {ids} by ({self.dx:g}, {self.dy:g})"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": self.type_name, "node_ids": list(self.node_ids)}
        if self.targets:
            payload["targets"] = [{"node_id": node_id, "position": point.to_dict()} for node_id, point in self.targets]
        else:
            payload.update({"dx": self.dx, "dy": self.dy})
        return payload


@dataclass(frozen=True, slots=True)
class UpdateNodeConfig(Operation):
    node_id: str
    patch: Mapping[str, Any]
    delete_keys: tuple[str, ...] = ()
    type_name: ClassVar[str] = "update_node_config"

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "node_id", require_non_empty_string(self.node_id, field="node_id", model="UpdateNodeConfig"))
            if not isinstance(self.patch, Mapping):
                raise EditorOperationError("UpdateNodeConfig.patch must be a mapping", operation="update_node_config")
            raw: dict[str, Any] = {}
            marked: list[str] = []
            for key, value in self.patch.items():
                if not isinstance(key, str):
                    raise EditorOperationError("UpdateNodeConfig.patch keys must be strings", operation="update_node_config")
                if value is DELETE:
                    marked.append(key)
                else:
                    raw[key] = value
            object.__setattr__(self, "patch", freeze_json(raw, path="patch"))
        except EditorError as exc:
            raise _error("update_node_config", exc) from exc
        if isinstance(self.delete_keys, (str, bytes, bytearray, Mapping)) or not isinstance(self.delete_keys, Iterable):
            raise EditorOperationError("UpdateNodeConfig.delete_keys must be an iterable of keys", operation="update_node_config")
        keys: list[str] = []
        for key in [*self.delete_keys, *marked]:
            if not isinstance(key, str):
                raise EditorOperationError("UpdateNodeConfig.delete_keys must contain strings", operation="update_node_config")
            if key not in keys:
                keys.append(key)
        object.__setattr__(self, "delete_keys", tuple(keys))

    @property
    def deletes(self) -> tuple[str, ...]:
        return self.delete_keys

    def _merged(self, before: Mapping[str, Any]) -> dict[str, Any]:
        result = thaw_json(before)
        result.update(thaw_json(self.patch))
        for key in self.delete_keys:
            result.pop(key, None)
        return result

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "update_node_config")
        try:
            node = _node(doc, self.node_id, "update_node_config")
            return doc.with_node(replace(node, config=self._merged(node.config)))
        except Exception as exc:
            raise _error("update_node_config", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "update_node_config.invert")
        before = thaw_json(_node(doc, self.node_id, "update_node_config.invert").config)
        after = self._merged(before)
        restore = {key: value for key, value in before.items() if key not in after or after[key] != value}
        added = tuple(key for key in after if key not in before)
        return UpdateNodeConfig(self.node_id, restore, added)

    def describe(self) -> str:
        return f"Update config for node {self.node_id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "node_id": self.node_id, "patch": thaw_json(self.patch), "delete_keys": list(self.delete_keys)}


@dataclass(frozen=True, slots=True)
class RenameNode(Operation):
    node_id: str
    label: str
    type_name: ClassVar[str] = "rename_node"

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "node_id", require_non_empty_string(self.node_id, field="node_id", model="RenameNode"))
            object.__setattr__(self, "label", require_string(self.label, field="label", model="RenameNode"))
        except EditorError as exc:
            raise _error("rename_node", exc) from exc

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "rename_node")
        try:
            return doc.with_node(replace(_node(doc, self.node_id, "rename_node"), label=self.label))
        except Exception as exc:
            raise _error("rename_node", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "rename_node.invert")
        return RenameNode(self.node_id, _node(doc, self.node_id, "rename_node.invert").label)

    def describe(self) -> str:
        return f"Rename node {self.node_id} to {self.label!r}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "node_id": self.node_id, "label": self.label}


@dataclass(frozen=True, slots=True)
class AddEdge(Operation):
    edge: EditorEdge
    type_name: ClassVar[str] = "add_edge"

    def __post_init__(self) -> None:
        if not isinstance(self.edge, EditorEdge):
            raise EditorOperationError("AddEdge.edge must be an EditorEdge", operation="add_edge")

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "add_edge")
        try:
            if any(item.id == self.edge.id for item in doc.edges):
                raise EditorOperationError(f"edge {self.edge.id!r} already exists", operation="add_edge")
            return doc.with_edge(self.edge)
        except Exception as exc:
            raise _error("add_edge", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        _doc(document_before, "add_edge.invert")
        return RemoveEdge(self.edge.id)

    def describe(self) -> str:
        return f"Add edge {self.edge.id} ({self.edge.source} -> {self.edge.target})"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "edge": _edge_to_dict(self.edge)}


@dataclass(frozen=True, slots=True)
class RemoveEdge(Operation):
    edge_id: str
    type_name: ClassVar[str] = "remove_edge"

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "edge_id", require_non_empty_string(self.edge_id, field="edge_id", model="RemoveEdge"))
        except EditorError as exc:
            raise _error("remove_edge", exc) from exc

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "remove_edge")
        try:
            return doc.without_edge(self.edge_id)
        except Exception as exc:
            raise _error("remove_edge", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "remove_edge.invert")
        edge = next((item for item in doc.edges if item.id == self.edge_id), None)
        if edge is None:
            raise EditorOperationError(f"edge {self.edge_id!r} was not found during remove_edge.invert", operation="remove_edge.invert")
        return AddEdge(edge)

    def describe(self) -> str:
        return f"Remove edge {self.edge_id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "edge_id": self.edge_id}


@dataclass(frozen=True, slots=True)
class AddGroup(Operation):
    group: EditorGroup
    type_name: ClassVar[str] = "add_group"

    def __post_init__(self) -> None:
        if not isinstance(self.group, EditorGroup):
            raise EditorOperationError("AddGroup.group must be an EditorGroup", operation="add_group")

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "add_group")
        try:
            if any(item.id == self.group.id for item in doc.groups):
                raise EditorOperationError(f"group {self.group.id!r} already exists", operation="add_group")
            return doc.with_group(self.group)
        except Exception as exc:
            raise _error("add_group", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        _doc(document_before, "add_group.invert")
        return RemoveGroup(self.group.id)

    def describe(self) -> str:
        return f"Add group {self.group.id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "group": _group_to_dict(self.group)}


@dataclass(frozen=True, slots=True)
class RemoveGroup(Operation):
    group_id: str
    type_name: ClassVar[str] = "remove_group"

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "group_id", require_non_empty_string(self.group_id, field="group_id", model="RemoveGroup"))
        except EditorError as exc:
            raise _error("remove_group", exc) from exc

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "remove_group")
        try:
            return doc.without_group(self.group_id)
        except Exception as exc:
            raise _error("remove_group", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        doc = _doc(document_before, "remove_group.invert")
        group = next((item for item in doc.groups if item.id == self.group_id), None)
        if group is None:
            raise EditorOperationError(f"group {self.group_id!r} was not found during remove_group.invert", operation="remove_group.invert")
        return AddGroup(group)

    def describe(self) -> str:
        return f"Remove group {self.group_id}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "group_id": self.group_id}


@dataclass(frozen=True, slots=True)
class SetViewport(Operation):
    viewport: Viewport
    type_name: ClassVar[str] = "set_viewport"

    def __post_init__(self) -> None:
        if isinstance(self.viewport, Mapping):
            try:
                object.__setattr__(self, "viewport", _parse_viewport(self.viewport, path="viewport"))
            except EditorError as exc:
                raise _error("set_viewport", exc) from exc
        elif not isinstance(self.viewport, Viewport):
            raise EditorOperationError("SetViewport.viewport must be a Viewport", operation="set_viewport")

    def apply(self, document: EditorDocument) -> EditorDocument:
        doc = _doc(document, "set_viewport")
        try:
            return doc.with_viewport(self.viewport)
        except Exception as exc:
            raise _error("set_viewport", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        return SetViewport(_doc(document_before, "set_viewport.invert").viewport)

    def describe(self) -> str:
        return f"Set viewport zoom={self.viewport.zoom:g}"

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "viewport": self.viewport.to_dict()}


@dataclass(frozen=True, slots=True)
class CompositeOperation(Operation):
    operations: tuple[Operation, ...]
    type_name: ClassVar[str] = "composite"

    def __post_init__(self) -> None:
        operations = _sequence(self.operations, self.type_name, "operations")
        if any(not isinstance(item, Operation) for item in operations):
            raise EditorOperationError("CompositeOperation.operations must contain Operation values", operation="composite")
        object.__setattr__(self, "operations", operations)

    @property
    def commands(self) -> tuple[Operation, ...]:
        return self.operations

    def apply(self, document: EditorDocument) -> EditorDocument:
        current = _doc(document, "composite")
        try:
            for operation in self.operations:
                current = operation.apply(current)
            return current
        except Exception as exc:
            raise _error("composite", exc) from exc

    def invert(self, document_before: EditorDocument) -> Operation:
        current = _doc(document_before, "composite.invert")
        inverses: list[Operation] = []
        try:
            for operation in self.operations:
                inverses.append(operation.invert(current))
                current = operation.apply(current)
        except Exception as exc:
            raise _error("composite.invert", exc) from exc
        return CompositeOperation(tuple(reversed(inverses)))

    def describe(self) -> str:
        if not self.operations:
            return "Composite (empty)"
        return f"Composite ({len(self.operations)}): " + "; ".join(item.describe() for item in self.operations)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "operations": [operation_to_dict(item) for item in self.operations]}


@dataclass(frozen=True, slots=True)
class BatchOperation(CompositeOperation):
    type_name: ClassVar[str] = "batch"

    def __post_init__(self) -> None:
        CompositeOperation.__post_init__(self)
        if not self.operations:
            raise EditorOperationError("BatchOperation requires at least one operation", operation="batch", details={"reason": "empty_batch"})

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type_name, "operations": [operation_to_dict(item) for item in self.operations]}

    def invert(self, document_before: EditorDocument) -> Operation:
        inverted = CompositeOperation.invert(self, document_before)
        assert isinstance(inverted, CompositeOperation)
        return BatchOperation(inverted.operations)


def operation_to_dict(operation: Operation) -> dict[str, Any]:
    """Serialize an operation to a fresh JSON-compatible mapping."""
    return _serialize_operation(operation, Operation)


def operation_from_dict(data: Mapping[str, Any]) -> Operation:
    """Deserialize an operation from its JSON-compatible mapping."""
    return parse_operation(data, globals())


__all__ = [
    "AddEdge", "AddGroup", "AddNode", "BatchOperation", "CompositeOperation", "DELETE",
    "MoveNodes", "Operation", "RemoveEdge", "RemoveGroup", "RemoveNode", "RenameNode",
    "RestoreNode", "SetViewport", "UpdateNodeConfig", "operation_from_dict", "operation_to_dict",
]

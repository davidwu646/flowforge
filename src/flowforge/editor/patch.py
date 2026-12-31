"""Structured, reversible patches between editor documents."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, ClassVar, Literal

from ._core import format_timestamp, normalize_timestamp, require_non_empty_string, thaw_json
from .document import EditorDocument, EditorEdge, EditorGroup, EditorNode, EditorPort
from .errors import EditorError, EditorOperationError, EditorPatchConflictError
from .geometry import Point, Size, Viewport
from .serialization import _edge_to_dict, _group_to_dict, _node_to_dict, _parse_edge, _parse_group, _parse_node

PATCH_SCHEMA_VERSION = 1
ChangeType = Literal["added", "removed", "changed"]


def _error(message: str, operation: str = "patch", **details: Any) -> EditorOperationError:
    return EditorOperationError(message, operation=operation, details=details)


def _mapping(value: object, operation: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _error("expected a mapping", operation, value_type=type(value).__name__)
    return value


def _required(payload: Mapping[str, Any], key: str, operation: str) -> Any:
    if key not in payload:
        raise _error(f"missing required field {key!r}", operation, field=key)
    return payload[key]


def _doc(document: object, operation: str) -> EditorDocument:
    if not isinstance(document, EditorDocument):
        raise _error(f"{operation} expects an EditorDocument", operation, value_type=type(document).__name__)
    return document


def _tuple_field(value: object, field: str, operation: str = "DocumentPatch") -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise _error(f"{operation}.{field} must be an iterable", operation, field=field)
    return tuple(value)


def _order_changed(before: tuple[str, ...], after: tuple[str, ...]) -> bool:
    return bool(before) and set(before) == set(after) and before != after


def _point(value: object, operation: str) -> Point:
    try:
        return Point.from_dict(_mapping(value, operation))
    except EditorError as exc:
        raise _error(f"invalid point: {exc}", operation) from exc


def _ports(value: object, operation: str) -> tuple[EditorPort, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        raise _error("expected a port sequence", operation)
    result: list[EditorPort] = []
    for item in value:
        payload = _mapping(item, operation)
        try:
            result.append(EditorPort(id=payload["id"], label=payload.get("label", ""), type=payload.get("type", "any"), required=payload.get("required", False)))
        except (KeyError, EditorError) as exc:
            raise _error(f"invalid port: {exc}", operation) from exc
    return tuple(result)


@dataclass(frozen=True, slots=True)
class FieldChange:
    """A changed node, edge, group, or document field."""

    field: str
    before: Any
    after: Any
    change_type: ChangeType = "changed"

    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not self.field:
            raise _error("FieldChange.field must be non-empty", "FieldChange")
        if self.change_type not in {"added", "removed", "changed"}:
            raise _error(f"invalid field change type {self.change_type!r}", "FieldChange")

    @property
    def path(self) -> str:
        return self.field

    def inverted(self) -> FieldChange:
        kind: ChangeType = "added" if self.change_type == "removed" else ("removed" if self.change_type == "added" else "changed")
        return FieldChange(self.field, self.after, self.before, kind)

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "change_type": self.change_type, "before": self.before, "after": self.after}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FieldChange:
        payload = _mapping(data, "FieldChange.from_dict")
        return cls(_required(payload, "field", "FieldChange.from_dict"), payload.get("before"), payload.get("after"), payload.get("change_type", "changed"))


@dataclass(frozen=True, slots=True)
class ConfigChange:
    """A key-level change inside node config."""

    key: str
    change_type: ChangeType
    before: Any = None
    after: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key or self.change_type not in {"added", "removed", "changed"}:
            raise _error("ConfigChange has an invalid key or change type", "ConfigChange")

    def inverted(self) -> ConfigChange:
        kind: ChangeType = "added" if self.change_type == "removed" else ("removed" if self.change_type == "added" else "changed")
        return ConfigChange(self.key, kind, self.after, self.before)

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "change_type": self.change_type, "before": self.before, "after": self.after}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConfigChange:
        payload = _mapping(data, "ConfigChange.from_dict")
        return cls(_required(payload, "key", "ConfigChange.from_dict"), _required(payload, "change_type", "ConfigChange.from_dict"), payload.get("before"), payload.get("after"))


@dataclass(frozen=True, slots=True)
class NodeChange:
    node_id: str
    changes: tuple[FieldChange, ...] = ()
    position_before: Point | None = None
    position_after: Point | None = None
    config_changes: tuple[ConfigChange, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id:
            raise _error("NodeChange.node_id must be non-empty", "NodeChange")
        object.__setattr__(self, "changes", _tuple_field(self.changes, "changes", "NodeChange"))
        object.__setattr__(self, "config_changes", _tuple_field(self.config_changes, "config_changes", "NodeChange"))

    @property
    def has_position_change(self) -> bool:
        return self.position_before is not None and self.position_after is not None

    def inverted(self) -> NodeChange:
        return NodeChange(self.node_id, tuple(item.inverted() for item in self.changes), self.position_after, self.position_before, tuple(item.inverted() for item in self.config_changes))

    def to_dict(self) -> dict[str, Any]:
        position = {"before": self.position_before.to_dict(), "after": self.position_after.to_dict()} if self.has_position_change else None
        return {"node_id": self.node_id, "fields": [item.to_dict() for item in self.changes], "position": position, "config": [item.to_dict() for item in self.config_changes]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NodeChange:
        payload = _mapping(data, "NodeChange.from_dict")
        raw = payload.get("position")
        before = after = None
        if raw is not None:
            position = _mapping(raw, "NodeChange.from_dict")
            before = _point(_required(position, "before", "NodeChange.from_dict"), "NodeChange.from_dict")
            after = _point(_required(position, "after", "NodeChange.from_dict"), "NodeChange.from_dict")
        fields = _tuple_field(payload.get("fields", ()), "fields", "NodeChange.from_dict")
        config = _tuple_field(payload.get("config", ()), "config", "NodeChange.from_dict")
        return cls(_required(payload, "node_id", "NodeChange.from_dict"), tuple(FieldChange.from_dict(item) for item in fields), before, after, tuple(ConfigChange.from_dict(item) for item in config))


@dataclass(frozen=True, slots=True)
class EdgeChange:
    edge_id: str
    changes: tuple[FieldChange, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.edge_id, str) or not self.edge_id:
            raise _error("EdgeChange.edge_id must be non-empty", "EdgeChange")
        object.__setattr__(self, "changes", _tuple_field(self.changes, "changes", "EdgeChange"))

    def inverted(self) -> EdgeChange:
        return EdgeChange(self.edge_id, tuple(item.inverted() for item in self.changes))

    def to_dict(self) -> dict[str, Any]:
        return {"edge_id": self.edge_id, "fields": [item.to_dict() for item in self.changes]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EdgeChange:
        payload = _mapping(data, "EdgeChange.from_dict")
        fields = _tuple_field(payload.get("fields", ()), "fields", "EdgeChange.from_dict")
        return cls(_required(payload, "edge_id", "EdgeChange.from_dict"), tuple(FieldChange.from_dict(item) for item in fields))


@dataclass(frozen=True, slots=True)
class GroupChange:
    group_id: str
    changes: tuple[FieldChange, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.group_id, str) or not self.group_id:
            raise _error("GroupChange.group_id must be non-empty", "GroupChange")
        object.__setattr__(self, "changes", _tuple_field(self.changes, "changes", "GroupChange"))

    def inverted(self) -> GroupChange:
        return GroupChange(self.group_id, tuple(item.inverted() for item in self.changes))

    def to_dict(self) -> dict[str, Any]:
        return {"group_id": self.group_id, "fields": [item.to_dict() for item in self.changes]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GroupChange:
        payload = _mapping(data, "GroupChange.from_dict")
        fields = _tuple_field(payload.get("fields", ()), "fields", "GroupChange.from_dict")
        return cls(_required(payload, "group_id", "GroupChange.from_dict"), tuple(FieldChange.from_dict(item) for item in fields))


def _diff_fields(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[FieldChange, ...]:
    result: list[FieldChange] = []
    for key in before:
        if key not in after:
            result.append(FieldChange(key, before[key], None, "removed"))
        elif before[key] != after[key]:
            result.append(FieldChange(key, before[key], after[key]))
    for key in after:
        if key not in before:
            result.append(FieldChange(key, None, after[key], "added"))
    return tuple(result)


def _diff_config(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[ConfigChange, ...]:
    result: list[ConfigChange] = []
    for key in before:
        if key not in after:
            result.append(ConfigChange(key, "removed", thaw_json(before[key]), None))
        elif before[key] != after[key]:
            result.append(ConfigChange(key, "changed", thaw_json(before[key]), thaw_json(after[key])))
    for key in after:
        if key not in before:
            result.append(ConfigChange(key, "added", None, thaw_json(after[key])))
    return tuple(result)


def _node_fields(node: EditorNode) -> dict[str, Any]:
    serialize_port = lambda port: {"id": port.id, "label": port.label, "type": port.type, "required": port.required}
    return {"type": node.type, "label": node.label, "size": node.size.to_dict(), "inputs": [serialize_port(item) for item in node.inputs], "outputs": [serialize_port(item) for item in node.outputs], "disabled": node.disabled, "notes": node.notes}


def _edge_fields(edge: EditorEdge) -> dict[str, Any]:
    return {"source": edge.source, "target": edge.target, "source_port": edge.source_port, "target_port": edge.target_port, "label": edge.label, "condition": edge.condition}


def _group_fields(group: EditorGroup) -> dict[str, Any]:
    return {"label": group.label, "node_ids": list(group.node_ids), "color": group.color, "collapsed": group.collapsed}


@dataclass(frozen=True, slots=True)
class DocumentPatch:
    """Reversible structural diff between two editor document versions."""

    document_id: str
    base_version: int
    target_version: int
    added_nodes: tuple[EditorNode, ...] = ()
    removed_nodes: tuple[EditorNode, ...] = ()
    changed_nodes: tuple[NodeChange, ...] = ()
    added_edges: tuple[EditorEdge, ...] = ()
    removed_edges: tuple[EditorEdge, ...] = ()
    changed_edges: tuple[EdgeChange, ...] = ()
    added_groups: tuple[EditorGroup, ...] = ()
    removed_groups: tuple[EditorGroup, ...] = ()
    changed_groups: tuple[GroupChange, ...] = ()
    name_change: FieldChange | None = None
    viewport_change: FieldChange | None = None
    metadata_changes: tuple[FieldChange, ...] = ()
    node_order: tuple[str, ...] = ()
    edge_order: tuple[str, ...] = ()
    group_order: tuple[str, ...] = ()
    base_node_order: tuple[str, ...] = ()
    base_edge_order: tuple[str, ...] = ()
    base_group_order: tuple[str, ...] = ()
    base_created: datetime | None = None
    base_updated: datetime | None = None
    target_created: datetime | None = None
    target_updated: datetime | None = None
    schema_version: ClassVar[int] = PATCH_SCHEMA_VERSION

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "document_id", require_non_empty_string(self.document_id, field="document_id", model="DocumentPatch"))
        except EditorError as exc:
            raise _error(str(exc), "DocumentPatch") from exc
        for name in ("base_version", "target_version"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise _error(f"DocumentPatch.{name} must be an integer >= 1", "DocumentPatch")
        for name in ("added_nodes", "removed_nodes", "changed_nodes", "added_edges", "removed_edges", "changed_edges", "added_groups", "removed_groups", "changed_groups", "metadata_changes", "node_order", "edge_order", "group_order", "base_node_order", "base_edge_order", "base_group_order"):
            object.__setattr__(self, name, _tuple_field(getattr(self, name), name))
        for name in ("base_created", "base_updated", "target_created", "target_updated"):
            value = getattr(self, name)
            if value is not None:
                try:
                    object.__setattr__(self, name, normalize_timestamp(value, field_name=name))
                except EditorError as exc:
                    raise _error(str(exc), "DocumentPatch") from exc

    @property
    def before_version(self) -> int:
        return self.base_version

    @property
    def after_version(self) -> int:
        return self.target_version

    @property
    def is_empty(self) -> bool:
        return not self.has_changes

    @property
    def has_changes(self) -> bool:
        return bool(self.added_nodes or self.removed_nodes or self.changed_nodes or self.added_edges or self.removed_edges or self.changed_edges or self.added_groups or self.removed_groups or self.changed_groups or self.name_change is not None or self.viewport_change is not None or self.metadata_changes or self.base_node_order != self.node_order or self.base_edge_order != self.edge_order or self.base_group_order != self.group_order)

    def summary(self) -> dict[str, Any]:
        nodes = {"added": len(self.added_nodes), "removed": len(self.removed_nodes), "changed": len(self.changed_nodes)}
        edges = {"added": len(self.added_edges), "removed": len(self.removed_edges), "changed": len(self.changed_edges)}
        groups = {"added": len(self.added_groups), "removed": len(self.removed_groups), "changed": len(self.changed_groups)}
        order_changes = sum(_order_changed(before, after) for before, after in ((self.base_node_order, self.node_order), (self.base_edge_order, self.edge_order), (self.base_group_order, self.group_order)))
        document_changes = int(self.name_change is not None) + int(self.viewport_change is not None) + len(self.metadata_changes) + order_changes
        return {"document_id": self.document_id, "base_version": self.base_version, "target_version": self.target_version, "has_changes": self.has_changes, "nodes": nodes, "edges": edges, "groups": groups, "document_changes": document_changes, "total": sum(nodes.values()) + sum(edges.values()) + sum(groups.values()) + document_changes}

    def to_dict(self) -> dict[str, Any]:
        stamp = lambda value: None if value is None else format_timestamp(value)
        return {
            "schema_version": PATCH_SCHEMA_VERSION, "document_id": self.document_id, "base_version": self.base_version, "target_version": self.target_version,
            "added_nodes": [_node_to_dict(item) for item in self.added_nodes], "removed_nodes": [_node_to_dict(item) for item in self.removed_nodes], "changed_nodes": [item.to_dict() for item in self.changed_nodes],
            "added_edges": [_edge_to_dict(item) for item in self.added_edges], "removed_edges": [_edge_to_dict(item) for item in self.removed_edges], "changed_edges": [item.to_dict() for item in self.changed_edges],
            "added_groups": [_group_to_dict(item) for item in self.added_groups], "removed_groups": [_group_to_dict(item) for item in self.removed_groups], "changed_groups": [item.to_dict() for item in self.changed_groups],
            "name_change": None if self.name_change is None else self.name_change.to_dict(), "viewport_change": None if self.viewport_change is None else self.viewport_change.to_dict(), "metadata_changes": [item.to_dict() for item in self.metadata_changes],
            "node_order": list(self.node_order), "edge_order": list(self.edge_order), "group_order": list(self.group_order),
            "base_node_order": list(self.base_node_order), "base_edge_order": list(self.base_edge_order), "base_group_order": list(self.base_group_order),
            "base_created": stamp(self.base_created), "base_updated": stamp(self.base_updated), "target_created": stamp(self.target_created), "target_updated": stamp(self.target_updated),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DocumentPatch:
        payload = _mapping(data, "DocumentPatch.from_dict")
        version = payload.get("schema_version", PATCH_SCHEMA_VERSION)
        if isinstance(version, bool) or version != PATCH_SCHEMA_VERSION:
            raise _error(f"unsupported patch schema version {version!r}", "DocumentPatch.from_dict", schema_version=version)
        parse_node = lambda item: _parse_node(item, path="node")
        parse_edge = lambda item: _parse_edge(item, path="edge")
        parse_group = lambda item: _parse_group(item, path="group")
        sequence = lambda key: _tuple_field(payload.get(key, ()), key, "DocumentPatch.from_dict")
        try:
            return cls(
                document_id=_required(payload, "document_id", "DocumentPatch.from_dict"), base_version=_required(payload, "base_version", "DocumentPatch.from_dict"), target_version=_required(payload, "target_version", "DocumentPatch.from_dict"),
                added_nodes=tuple(parse_node(item) for item in sequence("added_nodes")), removed_nodes=tuple(parse_node(item) for item in sequence("removed_nodes")), changed_nodes=tuple(NodeChange.from_dict(item) for item in sequence("changed_nodes")),
                added_edges=tuple(parse_edge(item) for item in sequence("added_edges")), removed_edges=tuple(parse_edge(item) for item in sequence("removed_edges")), changed_edges=tuple(EdgeChange.from_dict(item) for item in sequence("changed_edges")),
                added_groups=tuple(parse_group(item) for item in sequence("added_groups")), removed_groups=tuple(parse_group(item) for item in sequence("removed_groups")), changed_groups=tuple(GroupChange.from_dict(item) for item in sequence("changed_groups")),
                name_change=None if payload.get("name_change") is None else FieldChange.from_dict(payload["name_change"]), viewport_change=None if payload.get("viewport_change") is None else FieldChange.from_dict(payload["viewport_change"]), metadata_changes=tuple(FieldChange.from_dict(item) for item in sequence("metadata_changes")),
                node_order=sequence("node_order"), edge_order=sequence("edge_order"), group_order=sequence("group_order"), base_node_order=sequence("base_node_order"), base_edge_order=sequence("base_edge_order"), base_group_order=sequence("base_group_order"),
                base_created=payload.get("base_created"), base_updated=payload.get("base_updated"), target_created=payload.get("target_created"), target_updated=payload.get("target_updated"),
            )
        except (EditorError, TypeError) as exc:
            raise _error(f"invalid patch payload: {exc}", "DocumentPatch.from_dict") from exc


def diff_documents(before: EditorDocument, after: EditorDocument) -> DocumentPatch:
    """Compute a deterministic structural patch from ``before`` to ``after``."""
    before_doc, after_doc = _doc(before, "diff_documents"), _doc(after, "diff_documents")
    if before_doc.id != after_doc.id:
        raise EditorPatchConflictError(expected_version=before_doc.version, actual_version=after_doc.version, details={"reason": "document_id_mismatch", "before_id": before_doc.id, "after_id": after_doc.id})
    before_nodes = {item.id: item for item in before_doc.nodes}
    after_nodes = {item.id: item for item in after_doc.nodes}
    changed_nodes: list[NodeChange] = []
    for node_id in before_nodes:
        if node_id in after_nodes:
            old, new = before_nodes[node_id], after_nodes[node_id]
            fields = _diff_fields(_node_fields(old), _node_fields(new))
            config = _diff_config(old.config, new.config)
            position_changed = old.position != new.position
            if fields or config or position_changed:
                changed_nodes.append(NodeChange(node_id, fields, old.position if position_changed else None, new.position if position_changed else None, config))
    before_edges = {item.id: item for item in before_doc.edges}
    after_edges = {item.id: item for item in after_doc.edges}
    changed_edges = tuple(EdgeChange(edge_id, fields) for edge_id in before_edges if edge_id in after_edges for fields in [_diff_fields(_edge_fields(before_edges[edge_id]), _edge_fields(after_edges[edge_id]))] if fields)
    before_groups = {item.id: item for item in before_doc.groups}
    after_groups = {item.id: item for item in after_doc.groups}
    changed_groups = tuple(GroupChange(group_id, fields) for group_id in before_groups if group_id in after_groups for fields in [_diff_fields(_group_fields(before_groups[group_id]), _group_fields(after_groups[group_id]))] if fields)
    return DocumentPatch(
        document_id=before_doc.id, base_version=before_doc.version, target_version=after_doc.version,
        added_nodes=tuple(after_nodes[key] for key in after_nodes if key not in before_nodes), removed_nodes=tuple(before_nodes[key] for key in before_nodes if key not in after_nodes), changed_nodes=tuple(changed_nodes),
        added_edges=tuple(after_edges[key] for key in after_edges if key not in before_edges), removed_edges=tuple(before_edges[key] for key in before_edges if key not in after_edges), changed_edges=changed_edges,
        added_groups=tuple(after_groups[key] for key in after_groups if key not in before_groups), removed_groups=tuple(before_groups[key] for key in before_groups if key not in after_groups), changed_groups=changed_groups,
        name_change=None if before_doc.name == after_doc.name else FieldChange("name", before_doc.name, after_doc.name),
        viewport_change=None if before_doc.viewport == after_doc.viewport else FieldChange("viewport", before_doc.viewport.to_dict(), after_doc.viewport.to_dict()),
        metadata_changes=_diff_fields(thaw_json(before_doc.metadata), thaw_json(after_doc.metadata)),
        node_order=tuple(item.id for item in after_doc.nodes), edge_order=tuple(item.id for item in after_doc.edges), group_order=tuple(item.id for item in after_doc.groups),
        base_node_order=tuple(item.id for item in before_doc.nodes), base_edge_order=tuple(item.id for item in before_doc.edges), base_group_order=tuple(item.id for item in before_doc.groups),
        base_created=before_doc.created, base_updated=before_doc.updated, target_created=after_doc.created, target_updated=after_doc.updated,
    )


def _apply_node_change(node: EditorNode, change: NodeChange) -> EditorNode:
    try:
        values: dict[str, Any] = {}
        for item in change.changes:
            if item.field == "size":
                values["size"] = Size.from_dict(_mapping(item.after, "apply_patch"))
            elif item.field in {"inputs", "outputs"}:
                values[item.field] = _ports(item.after, "apply_patch")
            elif item.field in {"type", "label", "disabled", "notes"}:
                values[item.field] = item.after
            else:
                raise _error(f"unsupported node field {item.field!r}", "apply_patch")
        if change.has_position_change:
            values["position"] = change.position_after
        if change.config_changes:
            config = thaw_json(node.config)
            for item in change.config_changes:
                if item.change_type == "removed":
                    config.pop(item.key, None)
                else:
                    config[item.key] = thaw_json(item.after)
            values["config"] = config
        return replace(node, **values)
    except EditorOperationError:
        raise
    except (EditorError, TypeError) as exc:
        raise _error(f"invalid node update: {exc}", "apply_patch") from exc


def apply_patch(document: EditorDocument, patch: DocumentPatch) -> EditorDocument:
    """Apply a patch atomically after checking document ID and base version."""
    doc = _doc(document, "apply_patch")
    if not isinstance(patch, DocumentPatch):
        raise _error("apply_patch expects a DocumentPatch", "apply_patch", value_type=type(patch).__name__)
    if doc.id != patch.document_id or doc.version != patch.base_version:
        raise EditorPatchConflictError(expected_version=patch.base_version, actual_version=doc.version, details={"reason": "document_mismatch", "expected_document_id": patch.document_id, "actual_document_id": doc.id})
    nodes = {item.id: item for item in doc.nodes}
    for item in patch.removed_nodes:
        if item.id not in nodes:
            raise _error(f"cannot remove missing node {item.id!r}", "apply_patch")
        del nodes[item.id]
    for item in patch.added_nodes:
        if item.id in nodes:
            raise _error(f"cannot add existing node {item.id!r}", "apply_patch")
        nodes[item.id] = item
    for change in patch.changed_nodes:
        if change.node_id not in nodes:
            raise _error(f"cannot change missing node {change.node_id!r}", "apply_patch")
        nodes[change.node_id] = _apply_node_change(nodes[change.node_id], change)
    edges = {item.id: item for item in doc.edges}
    for item in patch.removed_edges:
        if item.id not in edges:
            raise _error(f"cannot remove missing edge {item.id!r}", "apply_patch")
        del edges[item.id]
    for item in patch.added_edges:
        if item.id in edges:
            raise _error(f"cannot add existing edge {item.id!r}", "apply_patch")
        edges[item.id] = item
    for change in patch.changed_edges:
        edge = edges.get(change.edge_id)
        if edge is None:
            raise _error(f"cannot change missing edge {change.edge_id!r}", "apply_patch")
        try:
            edges[change.edge_id] = replace(edge, **{item.field: item.after for item in change.changes})
        except (EditorError, TypeError) as exc:
            raise _error(f"invalid edge update: {exc}", "apply_patch") from exc
    groups = {item.id: item for item in doc.groups}
    for item in patch.removed_groups:
        if item.id not in groups:
            raise _error(f"cannot remove missing group {item.id!r}", "apply_patch")
        del groups[item.id]
    for item in patch.added_groups:
        if item.id in groups:
            raise _error(f"cannot add existing group {item.id!r}", "apply_patch")
        groups[item.id] = item
    for change in patch.changed_groups:
        group = groups.get(change.group_id)
        if group is None:
            raise _error(f"cannot change missing group {change.group_id!r}", "apply_patch")
        values = {item.field: tuple(item.after) if item.field == "node_ids" else item.after for item in change.changes}
        try:
            groups[change.group_id] = replace(group, **values)
        except (EditorError, TypeError) as exc:
            raise _error(f"invalid group update: {exc}", "apply_patch") from exc
    node_order, edge_order, group_order = patch.node_order or tuple(nodes), patch.edge_order or tuple(edges), patch.group_order or tuple(groups)
    if set(node_order) != set(nodes) or set(edge_order) != set(edges) or set(group_order) != set(groups):
        raise _error("patch ordering does not match entity IDs", "apply_patch")
    metadata = thaw_json(doc.metadata)
    for change in patch.metadata_changes:
        if change.change_type == "removed":
            metadata.pop(change.field, None)
        else:
            metadata[change.field] = change.after
    try:
        name = doc.name if patch.name_change is None else patch.name_change.after
        viewport = doc.viewport if patch.viewport_change is None else Viewport.from_dict(_mapping(patch.viewport_change.after, "apply_patch"))
        return EditorDocument(id=doc.id, name=name, version=patch.target_version, nodes=tuple(nodes[key] for key in node_order), edges=tuple(edges[key] for key in edge_order), groups=tuple(groups[key] for key in group_order), viewport=viewport, metadata=metadata, created=patch.target_created if patch.target_created is not None else doc.created, updated=patch.target_updated if patch.target_updated is not None else doc.updated)
    except EditorOperationError:
        raise
    except (EditorError, TypeError) as exc:
        raise _error(f"patched document is invalid: {exc}", "apply_patch") from exc


def invert_patch(patch: DocumentPatch, document: EditorDocument | None = None) -> DocumentPatch:
    """Return the patch that restores the base document from the target."""
    if not isinstance(patch, DocumentPatch):
        raise _error("invert_patch expects a DocumentPatch", "invert_patch")
    if document is not None:
        doc = _doc(document, "invert_patch")
        if doc.id != patch.document_id or doc.version != patch.target_version:
            raise EditorPatchConflictError(expected_version=patch.target_version, actual_version=doc.version, details={"reason": "inverse_base_mismatch", "expected_document_id": patch.document_id})
    viewport = None if patch.viewport_change is None else FieldChange("viewport", patch.viewport_change.after, patch.viewport_change.before)
    return DocumentPatch(
        document_id=patch.document_id, base_version=patch.target_version, target_version=patch.base_version,
        added_nodes=patch.removed_nodes, removed_nodes=patch.added_nodes, changed_nodes=tuple(item.inverted() for item in patch.changed_nodes),
        added_edges=patch.removed_edges, removed_edges=patch.added_edges, changed_edges=tuple(item.inverted() for item in patch.changed_edges),
        added_groups=patch.removed_groups, removed_groups=patch.added_groups, changed_groups=tuple(item.inverted() for item in patch.changed_groups),
        name_change=None if patch.name_change is None else patch.name_change.inverted(), viewport_change=viewport, metadata_changes=tuple(item.inverted() for item in patch.metadata_changes),
        node_order=patch.base_node_order, edge_order=patch.base_edge_order, group_order=patch.base_group_order,
        base_node_order=patch.node_order, base_edge_order=patch.edge_order, base_group_order=patch.group_order,
        base_created=patch.target_created, base_updated=patch.target_updated, target_created=patch.base_created, target_updated=patch.base_updated,
    )


diff = diff_documents


__all__ = [
    "ChangeType", "ConfigChange", "DocumentPatch", "EdgeChange", "FieldChange", "GroupChange",
    "NodeChange", "PATCH_SCHEMA_VERSION", "apply_patch", "diff", "diff_documents", "invert_patch",
]

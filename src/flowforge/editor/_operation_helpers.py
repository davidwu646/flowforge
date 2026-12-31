"""Private helpers shared by operation and patch serialization."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .document import EditorDocument, EditorEdge, EditorGroup, EditorNode
from .errors import EditorError, EditorOperationError
from .geometry import Point


@dataclass(frozen=True, slots=True)
class RemovedNodeSnapshot:
    node: EditorNode
    edges: tuple[EditorEdge, ...]
    groups: tuple[EditorGroup, ...]


def capture_removed_node(
    document: EditorDocument, node_id: str, operation: str
) -> tuple[EditorNode, tuple[EditorEdge, ...], tuple[EditorGroup, ...]]:
    node = next((item for item in document.nodes if item.id == node_id), None)
    if node is None:
        raise EditorOperationError(
            f"node {node_id!r} was not found during {operation}",
            operation=operation,
            details={"resource": "node", "identifier": node_id},
        )
    edges = tuple(
        edge for edge in document.edges if edge.source == node_id or edge.target == node_id
    )
    groups = tuple(group for group in document.groups if node_id in group.node_ids)
    return node, edges, groups


def parse_operation(data: Mapping[str, Any], namespace: Mapping[str, Any]) -> object:
    """Parse an operation using public classes from ``namespace``."""

    def payload_of(value: object, operation: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise EditorOperationError(
                f"{operation}.from_dict expects a mapping",
                operation=operation,
                details={"value_type": type(value).__name__},
            )
        return value

    def required(payload: Mapping[str, Any], key: str, operation: str) -> Any:
        if key not in payload:
            raise EditorOperationError(
                f"{operation} payload is missing {key!r}",
                operation=operation,
                details={"field": key},
            )
        return payload[key]

    payload = payload_of(data, "Operation.from_dict")
    raw_type = required(payload, "type", "Operation.from_dict")
    if not isinstance(raw_type, str):
        raise EditorOperationError(
            "operation type must be a string", operation="Operation.from_dict"
        )
    normalized = raw_type.strip()
    if normalized and normalized[0].isupper():
        normalized = "".join(
            f"_{char.lower()}" if char.isupper() and index > 0 else char.lower()
            for index, char in enumerate(normalized)
        )
    types = {
        "add_node": namespace["AddNode"],
        "restore_node": namespace["RestoreNode"],
        "remove_node": namespace["RemoveNode"],
        "move_nodes": namespace["MoveNodes"],
        "update_node_config": namespace["UpdateNodeConfig"],
        "rename_node": namespace["RenameNode"],
        "add_edge": namespace["AddEdge"],
        "remove_edge": namespace["RemoveEdge"],
        "add_group": namespace["AddGroup"],
        "remove_group": namespace["RemoveGroup"],
        "set_viewport": namespace["SetViewport"],
        "composite": namespace["CompositeOperation"],
        "composite_operation": namespace["CompositeOperation"],
        "batch": namespace["BatchOperation"],
        "batch_operation": namespace["BatchOperation"],
    }
    operation_cls = types.get(normalized)
    if operation_cls is None:
        raise EditorOperationError(
            f"unsupported operation type {raw_type!r}",
            operation="Operation.from_dict",
            details={"type": raw_type},
        )
    parse_node = namespace["_parse_node_payload"]
    parse_edge = namespace["_parse_edge"]
    parse_group = namespace["_parse_group"]
    parse_viewport = namespace["_parse_viewport"]
    normalize_ids = namespace["_ids"]
    try:
        if operation_cls is namespace["AddNode"]:
            return operation_cls(parse_node(required(payload, "node", "add_node"), operation="add_node"))
        if operation_cls is namespace["RestoreNode"]:
            node = parse_node(required(payload, "node", "restore_node"), operation="restore_node")
            edges = tuple(parse_edge(item, path=f"edges[{i}]") for i, item in enumerate(payload.get("edges", ())))
            groups = tuple(parse_group(item, path=f"groups[{i}]") for i, item in enumerate(payload.get("groups", ())))
            return operation_cls(node, edges, groups)
        if operation_cls is namespace["RemoveNode"]:
            return operation_cls(required(payload, "node_id", "remove_node"))
        if operation_cls is namespace["MoveNodes"]:
            ids = normalize_ids(required(payload, "node_ids", "move_nodes"), operation="MoveNodes")
            raw_targets = payload.get("targets")
            if raw_targets is not None:
                pairs = []
                for item in raw_targets:
                    entry = payload_of(item, "move_nodes")
                    pairs.append((required(entry, "node_id", "move_nodes"), Point.from_dict(required(entry, "position", "move_nodes"))))
                return operation_cls(ids, targets=tuple(pairs))
            return operation_cls(ids, dx=payload.get("dx", 0.0), dy=payload.get("dy", 0.0))
        if operation_cls is namespace["UpdateNodeConfig"]:
            return operation_cls(required(payload, "node_id", "update_node_config"), required(payload, "patch", "update_node_config"), payload.get("delete_keys", ()))
        if operation_cls is namespace["RenameNode"]:
            return operation_cls(required(payload, "node_id", "rename_node"), required(payload, "label", "rename_node"))
        if operation_cls is namespace["AddEdge"]:
            return operation_cls(parse_edge(required(payload, "edge", "add_edge"), path="edge"))
        if operation_cls is namespace["RemoveEdge"]:
            return operation_cls(required(payload, "edge_id", "remove_edge"))
        if operation_cls is namespace["AddGroup"]:
            return operation_cls(parse_group(required(payload, "group", "add_group"), path="group"))
        if operation_cls is namespace["RemoveGroup"]:
            return operation_cls(required(payload, "group_id", "remove_group"))
        if operation_cls is namespace["SetViewport"]:
            return operation_cls(parse_viewport(required(payload, "viewport", "set_viewport"), path="viewport"))
        if operation_cls is namespace["BatchOperation"]:
            return operation_cls(tuple(parse_operation(item, namespace) for item in payload.get("operations", ())))
        if operation_cls is namespace["CompositeOperation"]:
            return operation_cls(tuple(parse_operation(item, namespace) for item in payload.get("operations", ())))
    except EditorOperationError:
        raise
    except (EditorError, TypeError) as exc:
        raise EditorOperationError(
            f"{normalized} failed: {exc}",
            operation=normalized,
            details={"cause": type(exc).__name__},
        ) from exc
    raise EditorOperationError(f"unsupported operation type {raw_type!r}", operation="Operation.from_dict")


def operation_to_dict(operation: object, operation_cls: type[object]) -> dict[str, Any]:
    """Invoke operation serialization after validating the public base type."""

    if not isinstance(operation, operation_cls):
        raise EditorOperationError(
            "operation_to_dict expects an Operation", operation="operation_to_dict"
        )
    return operation.to_dict()  # type: ignore[attr-defined]

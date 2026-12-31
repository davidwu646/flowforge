"""Private sequence normalization and graph validation for editor documents."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from .errors import EditorDuplicateError, EditorValidationError

if TYPE_CHECKING:
    from .document import EditorEdge, EditorGroup, EditorNode


def normalize_models(
    value: object,
    expected: type[Any],
    *,
    field_name: str,
    model: str,
) -> tuple[Any, ...]:
    """Normalize an iterable of model instances into a tuple."""

    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(
        value, Iterable
    ):
        raise EditorValidationError(
            f"{model}.{field_name} must be a sequence of {expected.__name__} items",
            details={
                "field": field_name,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    items = tuple(value)
    for index, item in enumerate(items):
        if not isinstance(item, expected):
            raise EditorValidationError(
                f"{model}.{field_name}[{index}] must be {expected.__name__}",
                details={
                    "field": f"{field_name}[{index}]",
                    "model": model,
                    "value_type": type(item).__name__,
                },
            )
    return items


def validate_document_graph(
    nodes: tuple[EditorNode, ...],
    edges: tuple[EditorEdge, ...],
    groups: tuple[EditorGroup, ...],
) -> None:
    """Validate node uniqueness, edge endpoints/ports, and group references."""

    node_by_id: dict[str, EditorNode] = {}
    node_indexes: dict[str, int] = {}
    for index, node in enumerate(nodes):
        if node.id in node_indexes:
            raise EditorDuplicateError(
                "node",
                node.id,
                first_index=node_indexes[node.id],
                duplicate_index=index,
                details={"field": f"nodes[{index}].id"},
            )
        node_indexes[node.id] = index
        node_by_id[node.id] = node

    edge_indexes: dict[str, int] = {}
    connection_indexes: dict[tuple[str, str, str, str], int] = {}
    for index, edge in enumerate(edges):
        if edge.id in edge_indexes:
            raise EditorDuplicateError(
                "edge",
                edge.id,
                first_index=edge_indexes[edge.id],
                duplicate_index=index,
                details={"field": f"edges[{index}].id"},
            )
        edge_indexes[edge.id] = index
        if edge.source == edge.target:
            raise EditorValidationError(
                f"Edge {edge.id!r} creates a self-loop on node {edge.source!r}",
                details={
                    "field": f"edges[{index}]",
                    "reason": "self_loop",
                    "edge_id": edge.id,
                    "node_id": edge.source,
                },
            )
        source_node = node_by_id.get(edge.source)
        if source_node is None:
            raise EditorValidationError(
                f"Edge {edge.id!r} references unknown source node {edge.source!r}",
                details={
                    "field": f"edges[{index}].source",
                    "reason": "missing_source_node",
                    "edge_id": edge.id,
                    "node_id": edge.source,
                },
            )
        target_node = node_by_id.get(edge.target)
        if target_node is None:
            raise EditorValidationError(
                f"Edge {edge.id!r} references unknown target node {edge.target!r}",
                details={
                    "field": f"edges[{index}].target",
                    "reason": "missing_target_node",
                    "edge_id": edge.id,
                    "node_id": edge.target,
                },
            )
        if edge.source_port not in source_node.output_ids:
            raise EditorValidationError(
                f"Edge {edge.id!r} references unknown source port "
                f"{edge.source_port!r} on node {edge.source!r}",
                details={
                    "field": f"edges[{index}].source_port",
                    "reason": "missing_source_port",
                    "edge_id": edge.id,
                    "node_id": edge.source,
                    "port_id": edge.source_port,
                },
            )
        if edge.target_port not in target_node.input_ids:
            raise EditorValidationError(
                f"Edge {edge.id!r} references unknown target port "
                f"{edge.target_port!r} on node {edge.target!r}",
                details={
                    "field": f"edges[{index}].target_port",
                    "reason": "missing_target_port",
                    "edge_id": edge.id,
                    "node_id": edge.target,
                    "port_id": edge.target_port,
                },
            )
        if edge.connection_key in connection_indexes:
            raise EditorDuplicateError(
                "edge connection",
                f"{edge.source}.{edge.source_port}->{edge.target}.{edge.target_port}",
                first_index=connection_indexes[edge.connection_key],
                duplicate_index=index,
                details={
                    "field": f"edges[{index}]",
                    "reason": "duplicate_connection",
                },
            )
        connection_indexes[edge.connection_key] = index

    group_indexes: dict[str, int] = {}
    for group_index, group in enumerate(groups):
        if group.id in group_indexes:
            raise EditorDuplicateError(
                "group",
                group.id,
                first_index=group_indexes[group.id],
                duplicate_index=group_index,
                details={"field": f"groups[{group_index}].id"},
            )
        group_indexes[group.id] = group_index
        for node_index, node_id in enumerate(group.node_ids):
            if node_id not in node_by_id:
                raise EditorValidationError(
                    f"Group {group.id!r} references unknown node {node_id!r}",
                    details={
                        "field": f"groups[{group_index}].node_ids[{node_index}]",
                        "reason": "missing_group_node",
                        "group_id": group.id,
                        "node_id": node_id,
                    },
                )


__all__ = ["normalize_models", "validate_document_graph"]

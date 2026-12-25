"""DAG validation, traversal, and deterministic topological sorting."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import CycleError, NodeNotFoundError

if TYPE_CHECKING:
    from .models import WorkflowDefinition


@dataclass(frozen=True, slots=True)
class _GraphIndex:
    node_ids: tuple[str, ...]
    adjacency: Mapping[str, tuple[str, ...]]
    reverse: Mapping[str, tuple[str, ...]]


def _build_index(workflow: WorkflowDefinition) -> _GraphIndex:
    node_ids = tuple(node.id for node in workflow.nodes)
    adjacency_lists: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    reverse_lists: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for edge in workflow.edges:
        adjacency_lists[edge.source].append(edge.target)
        reverse_lists[edge.target].append(edge.source)
    return _GraphIndex(
        node_ids=node_ids,
        adjacency={
            node_id: tuple(sorted(targets))
            for node_id, targets in adjacency_lists.items()
        },
        reverse={
            node_id: tuple(sorted(sources))
            for node_id, sources in reverse_lists.items()
        },
    )


def _require_node(index: _GraphIndex, node_id: str, *, operation: str) -> None:
    if not isinstance(node_id, str) or node_id not in index.adjacency:
        raise NodeNotFoundError(node_id, operation=operation)


def _find_cycle(index: _GraphIndex, remaining: set[str]) -> tuple[str, ...]:
    color: dict[str, int] = {node_id: 0 for node_id in remaining}
    for start in sorted(remaining):
        if color[start] != 0:
            continue
        color[start] = 1
        path: list[str] = [start]
        positions: dict[str, int] = {start: 0}
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node_id, next_neighbor = stack[-1]
            neighbors = index.adjacency[node_id]
            if next_neighbor < len(neighbors):
                stack[-1] = (node_id, next_neighbor + 1)
                neighbor = neighbors[next_neighbor]
                if neighbor not in remaining:
                    continue
                state = color[neighbor]
                if state == 0:
                    color[neighbor] = 1
                    positions[neighbor] = len(path)
                    path.append(neighbor)
                    stack.append((neighbor, 0))
                elif state == 1:
                    cycle_start = positions[neighbor]
                    return (*path[cycle_start:], neighbor)
            else:
                stack.pop()
                path.pop()
                positions.pop(node_id)
                color[node_id] = 2
    raise RuntimeError("Internal error: cyclic residual graph has no cycle")


def topological_sort(workflow: WorkflowDefinition) -> tuple[str, ...]:
    """Return a deterministic topological ordering or raise CycleError."""

    index = _build_index(workflow)
    indegrees = {
        node_id: len(parents) for node_id, parents in index.reverse.items()
    }
    ready = [node_id for node_id, degree in indegrees.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []

    while ready:
        node_id = heapq.heappop(ready)
        order.append(node_id)
        for child in index.adjacency[node_id]:
            indegrees[child] -= 1
            if indegrees[child] == 0:
                heapq.heappush(ready, child)

    if len(order) != len(index.node_ids):
        remaining = set(index.node_ids) - set(order)
        raise CycleError(_find_cycle(index, remaining))
    return tuple(order)


def validate_dag(workflow: WorkflowDefinition) -> None:
    """Validate that a workflow contains no directed cycles."""

    topological_sort(workflow)


def indegree(workflow: WorkflowDefinition, node_id: str) -> int:
    """Return the number of direct incoming edges for a node."""

    index = _build_index(workflow)
    _require_node(index, node_id, operation="indegree")
    return len(index.reverse[node_id])


def outdegree(workflow: WorkflowDefinition, node_id: str) -> int:
    """Return the number of direct outgoing edges for a node."""

    index = _build_index(workflow)
    _require_node(index, node_id, operation="outdegree")
    return len(index.adjacency[node_id])


def upstream_nodes(
    workflow: WorkflowDefinition,
    node_id: str,
    *,
    transitive: bool = False,
) -> tuple[str, ...]:
    """Return sorted direct or transitive upstream node IDs."""

    index = _build_index(workflow)
    _require_node(index, node_id, operation="upstream")
    direct = set(index.reverse[node_id])
    if not transitive:
        return tuple(sorted(direct))

    visited = set(direct)
    stack = list(direct)
    while stack:
        current = stack.pop()
        for parent in index.reverse[current]:
            if parent not in visited:
                visited.add(parent)
                stack.append(parent)
    return tuple(sorted(visited))


def downstream_nodes(
    workflow: WorkflowDefinition,
    node_id: str,
    *,
    transitive: bool = False,
) -> tuple[str, ...]:
    """Return sorted direct or transitive downstream node IDs."""

    index = _build_index(workflow)
    _require_node(index, node_id, operation="downstream")
    direct = set(index.adjacency[node_id])
    if not transitive:
        return tuple(sorted(direct))

    visited = set(direct)
    stack = list(direct)
    while stack:
        current = stack.pop()
        for child in index.adjacency[current]:
            if child not in visited:
                visited.add(child)
                stack.append(child)
    return tuple(sorted(visited))


def entry_nodes(workflow: WorkflowDefinition) -> tuple[str, ...]:
    """Return sorted node IDs with no incoming edges."""

    index = _build_index(workflow)
    return tuple(
        sorted(node_id for node_id in index.node_ids if not index.reverse[node_id])
    )


def exit_nodes(workflow: WorkflowDefinition) -> tuple[str, ...]:
    """Return sorted node IDs with no outgoing edges."""

    index = _build_index(workflow)
    return tuple(
        sorted(node_id for node_id in index.node_ids if not index.adjacency[node_id])
    )

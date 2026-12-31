"""Static diagnostics for visual workflow editor documents."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from .document import EditorDocument, EditorNode

Severity = Literal["error", "warning", "info"]

_SEVERITY_ORDER: dict[str, int] = {"error": 0, "warning": 1, "info": 2}


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """One deterministic editor lint or compilation diagnostic."""

    code: str
    severity: Severity
    message: str
    node_id: str | None = None
    edge_id: str | None = None
    suggestion: str | None = None

    def __post_init__(self) -> None:
        if self.severity not in _SEVERITY_ORDER:
            raise ValueError(f"unsupported diagnostic severity: {self.severity!r}")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary representation."""

        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "node_id": self.node_id,
            "edge_id": self.edge_id,
            "suggestion": self.suggestion,
        }


def _sort_diagnostics(diagnostics: Iterable[Diagnostic]) -> tuple[Diagnostic, ...]:
    return tuple(
        sorted(
            diagnostics,
            key=lambda diagnostic: (
                _SEVERITY_ORDER[diagnostic.severity],
                diagnostic.code,
                diagnostic.node_id or "",
                diagnostic.edge_id or "",
                diagnostic.message,
                diagnostic.suggestion or "",
            ),
        )
    )


def has_errors(diagnostics: Iterable[Diagnostic]) -> bool:
    """Return whether any diagnostic has error severity."""

    return any(diagnostic.severity == "error" for diagnostic in diagnostics)


def _node_bounds(node: EditorNode) -> tuple[float, float, float, float]:
    left = float(node.position.x)
    top = float(node.position.y)
    return (
        left,
        top,
        left + float(node.size.width),
        top + float(node.size.height),
    )


def _rectangles_intersect(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> bool:
    left_a, top_a, right_a, bottom_a = first
    left_b, top_b, right_b, bottom_b = second
    return (
        left_a < right_b
        and right_a > left_b
        and top_a < bottom_b
        and bottom_a > top_b
    )


def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
    if not nodes:
        return ()
    start = min(range(len(nodes)), key=lambda index: nodes[index])
    return tuple(nodes[start:] + nodes[:start])


def _detect_cycles(node_ids: list[str], adjacency: dict[str, set[str]]) -> list[tuple[str, ...]]:
    state = {node_id: 0 for node_id in node_ids}
    cycles: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()

    for start in node_ids:
        if state[start] != 0:
            continue
        path: list[str] = [start]
        positions = {start: 0}
        state[start] = 1
        stack: list[tuple[str, Any]] = [(start, iter(sorted(adjacency[start])))]

        while stack:
            node_id, neighbors = stack[-1]
            try:
                neighbor = next(neighbors)
            except StopIteration:
                stack.pop()
                positions.pop(node_id, None)
                path.pop()
                state[node_id] = 2
                continue

            neighbor_state = state.get(neighbor, 0)
            if neighbor_state == 0:
                state[neighbor] = 1
                positions[neighbor] = len(path)
                path.append(neighbor)
                stack.append((neighbor, iter(sorted(adjacency.get(neighbor, ())))))
            elif neighbor_state == 1:
                cycle = _canonical_cycle(path[positions[neighbor] :])
                if cycle not in seen:
                    seen.add(cycle)
                    cycles.append(cycle)

    return cycles


def lint(document: EditorDocument) -> tuple[Diagnostic, ...]:
    """Run all structural lint rules and return stably sorted diagnostics."""

    if not document.nodes:
        return (
            Diagnostic(
                code="EMPTY_DOCUMENT",
                severity="error",
                message="Document contains no nodes.",
                suggestion="Add at least one node before compiling the workflow.",
            ),
        )

    diagnostics: list[Diagnostic] = []
    nodes = list(document.nodes)
    by_id = {node.id: node for node in nodes}
    node_ids = sorted(by_id)

    all_incident: dict[str, int] = defaultdict(int)
    valid_edges = []
    for edge in document.edges:
        all_incident[edge.source] += 1
        all_incident[edge.target] += 1
        if edge.source in by_id and edge.target in by_id:
            valid_edges.append(edge)

    adjacency: dict[str, set[str]] = {node_id: set() for node_id in node_ids}
    reverse_adjacency: dict[str, set[str]] = {node_id: set() for node_id in node_ids}
    for edge in valid_edges:
        adjacency[edge.source].add(edge.target)
        reverse_adjacency[edge.target].add(edge.source)

    for cycle in _detect_cycles(node_ids, adjacency):
        cycle_path = " -> ".join((*cycle, cycle[0]))
        diagnostics.append(
            Diagnostic(
                code="CYCLE_DETECTED",
                severity="error",
                message=f"Cycle detected: {cycle_path}",
                node_id=cycle[0],
                suggestion="Break the cycle by removing or redirecting an edge.",
            )
        )

    for node_id in node_ids:
        if all_incident[node_id] == 0:
            diagnostics.append(
                Diagnostic(
                    code="ISOLATED_NODE",
                    severity="warning",
                    message=f"Node {node_id!r} is isolated and has no connections.",
                    node_id=node_id,
                    suggestion="Connect the node to the workflow or remove it.",
                )
            )

    labels: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        if node.label:
            labels[node.label].append(node.id)
    for label in sorted(labels):
        node_group = sorted(labels[label])
        if len(node_group) < 2:
            continue
        diagnostics.append(
            Diagnostic(
                code="DUPLICATE_LABEL",
                severity="warning",
                message=(
                    f"Duplicate node label {label!r} on nodes: "
                    + ", ".join(node_group)
                ),
                node_id=node_group[0],
                suggestion="Give each node a unique label.",
            )
        )

    entries = [node_id for node_id in node_ids if not reverse_adjacency[node_id]]
    reachable = set(entries)
    pending = list(entries)
    while pending:
        node_id = pending.pop()
        for target in adjacency[node_id]:
            if target not in reachable:
                reachable.add(target)
                pending.append(target)
    for node_id in node_ids:
        if node_id not in reachable:
            diagnostics.append(
                Diagnostic(
                    code="UNREACHABLE_NODE",
                    severity="warning",
                    message=f"Node {node_id!r} is not reachable from any entry node.",
                    node_id=node_id,
                    suggestion="Connect an entry node to this node or add it to the entry set.",
                )
            )

    for node_id in node_ids:
        if not adjacency[node_id]:
            diagnostics.append(
                Diagnostic(
                    code="DEAD_END_NODE",
                    severity="warning",
                    message=f"Node {node_id!r} has no outgoing edges.",
                    node_id=node_id,
                    suggestion="Connect the node to a successor or mark it as an exit node.",
                )
            )

    for node_id in node_ids:
        node = by_id[node_id]
        if node.disabled and all_incident[node_id] > 0:
            diagnostics.append(
                Diagnostic(
                    code="DISABLED_NODE_CONNECTED",
                    severity="info",
                    message=(
                        f"Disabled node {node_id!r} still has "
                        f"{all_incident[node_id]} connection(s)."
                    ),
                    node_id=node_id,
                    suggestion="Disconnect the node or re-enable it if it should run.",
                )
            )

    for index, first_id in enumerate(node_ids):
        first_bounds = _node_bounds(by_id[first_id])
        for second_id in node_ids[index + 1 :]:
            if _rectangles_intersect(first_bounds, _node_bounds(by_id[second_id])):
                diagnostics.append(
                    Diagnostic(
                        code="NODE_OVERLAP",
                        severity="warning",
                        message=f"Nodes {first_id!r} and {second_id!r} overlap.",
                        node_id=first_id,
                        suggestion="Move one of the overlapping nodes apart.",
                    )
                )

    return _sort_diagnostics(diagnostics)


__all__ = ["Diagnostic", "Severity", "has_errors", "lint"]

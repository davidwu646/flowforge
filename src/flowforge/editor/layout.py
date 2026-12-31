"""Deterministic Sugiyama-lite layered layout for editor documents."""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from ._core import coerce_non_negative_float, require_non_empty_string
from .document import EditorDocument, EditorNode
from .errors import EditorLayoutError, EditorValidationError
from .geometry import Point, Rect, coerce_point


def _validate_direction(value: object) -> str:
    if not isinstance(value, str):
        raise EditorValidationError(
            "LayoutOptions.direction must be 'LR' or 'TB'",
            details={"field": "direction", "value_type": type(value).__name__},
        )
    normalized = value.strip().upper()
    if normalized not in {"LR", "TB"}:
        raise EditorValidationError(
            f"Unsupported layout direction {value!r}",
            details={"field": "direction", "value": value, "allowed": ["LR", "TB"]},
        )
    return normalized


def _validate_align(value: object) -> str:
    if not isinstance(value, str):
        raise EditorValidationError(
            "LayoutOptions.align must be 'start', 'center', or 'end'",
            details={"field": "align", "value_type": type(value).__name__},
        )
    aliases = {"middle": "center", "centre": "center"}
    normalized = aliases.get(value.strip().lower(), value.strip().lower())
    if normalized not in {"start", "center", "end"}:
        raise EditorValidationError(
            f"Unsupported layout alignment {value!r}",
            details={"field": "align", "value": value, "allowed": ["start", "center", "end"]},
        )
    return normalized


def _validate_pinned(value: object) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise EditorValidationError(
            "LayoutOptions.pinned must be a sequence or set of node IDs",
            details={"field": "pinned", "value_type": type(value).__name__},
        )
    if not isinstance(value, Iterable):
        raise EditorValidationError(
            "LayoutOptions.pinned must be a sequence or set of node IDs",
            details={"field": "pinned", "value_type": type(value).__name__},
        )
    return frozenset(
        require_non_empty_string(item, field="pinned", model="LayoutOptions")
        for item in value
    )


@dataclass(frozen=True, slots=True)
class LayoutOptions:
    """Configuration for deterministic layered layout."""

    direction: str = "LR"
    layer_gap: float = 80.0
    node_gap: float = 40.0
    margin: float = 20.0
    align: str = "start"
    component_gap: float | None = None
    barycenter_sweeps: int = 4
    pinned: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "direction", _validate_direction(self.direction))
        object.__setattr__(
            self,
            "layer_gap",
            coerce_non_negative_float(
                self.layer_gap, field="layer_gap", model="LayoutOptions"
            ),
        )
        object.__setattr__(
            self,
            "node_gap",
            coerce_non_negative_float(
                self.node_gap, field="node_gap", model="LayoutOptions"
            ),
        )
        object.__setattr__(
            self,
            "margin",
            coerce_non_negative_float(self.margin, field="margin", model="LayoutOptions"),
        )
        object.__setattr__(self, "align", _validate_align(self.align))
        component_gap = (
            self.layer_gap
            if self.component_gap is None
            else coerce_non_negative_float(
                self.component_gap,
                field="component_gap",
                model="LayoutOptions",
            )
        )
        object.__setattr__(self, "component_gap", component_gap)
        if isinstance(self.barycenter_sweeps, bool) or not isinstance(
            self.barycenter_sweeps, int
        ):
            raise EditorValidationError(
                "LayoutOptions.barycenter_sweeps must be an integer",
                details={
                    "field": "barycenter_sweeps",
                    "value_type": type(self.barycenter_sweeps).__name__,
                },
            )
        if self.barycenter_sweeps < 0:
            raise EditorValidationError(
                "LayoutOptions.barycenter_sweeps must not be negative",
                details={"field": "barycenter_sweeps", "value": self.barycenter_sweeps},
            )
        object.__setattr__(self, "pinned", _validate_pinned(self.pinned))

    @property
    def sweeps(self) -> int:
        """Alias for the number of down/up barycenter sweep pairs."""

        return self.barycenter_sweeps


@dataclass(frozen=True, slots=True)
class LayoutResult:
    """Positions, bounds, layer membership, and crossing count from layout."""

    positions: Mapping[str, Point]
    bounds: Rect
    layers: tuple[tuple[str, ...], ...]
    crossings: int

    def __post_init__(self) -> None:
        if not isinstance(self.positions, Mapping):
            raise EditorValidationError(
                "LayoutResult.positions must be a mapping",
                details={"field": "positions", "value_type": type(self.positions).__name__},
            )
        normalized: dict[str, Point] = {}
        for node_id, position in self.positions.items():
            key = require_non_empty_string(node_id, field="positions", model="LayoutResult")
            normalized[key] = coerce_point(position, field=key, model="LayoutResult")
        object.__setattr__(self, "positions", MappingProxyType(normalized))
        if not isinstance(self.bounds, Rect):
            raise EditorValidationError(
                "LayoutResult.bounds must be a Rect",
                details={"field": "bounds", "value_type": type(self.bounds).__name__},
            )
        normalized_layers: list[tuple[str, ...]] = []
        for index, layer in enumerate(self.layers):
            if isinstance(layer, (str, bytes, bytearray, Mapping)):
                raise EditorValidationError(
                    "LayoutResult.layers entries must be node ID sequences",
                    details={"field": f"layers[{index}]"},
                )
            normalized_layers.append(
                tuple(
                    require_non_empty_string(
                        node_id, field=f"layers[{index}]", model="LayoutResult"
                    )
                    for node_id in layer
                )
            )
        object.__setattr__(self, "layers", tuple(normalized_layers))
        if isinstance(self.crossings, bool) or not isinstance(self.crossings, int):
            raise EditorValidationError(
                "LayoutResult.crossings must be an integer",
                details={"field": "crossings", "value_type": type(self.crossings).__name__},
            )
        if self.crossings < 0:
            raise EditorValidationError(
                "LayoutResult.crossings must not be negative",
                details={"field": "crossings", "value": self.crossings},
            )

    @property
    def node_positions(self) -> Mapping[str, Point]:
        """Alias for the node ID to position mapping."""

        return self.positions

    @property
    def layer_index(self) -> Mapping[str, int]:
        """Return a read-only node ID to layer number mapping."""

        return MappingProxyType(
            {
                node_id: layer_number
                for layer_number, layer in enumerate(self.layers)
                for node_id in layer
            }
        )


def _node_rect(node: EditorNode, position: Point | None = None) -> Rect:
    origin = node.position if position is None else position
    return Rect(origin.x, origin.y, node.size.width, node.size.height)


def _unique_edges(document: EditorDocument) -> list[tuple[str, str]]:
    return list(dict.fromkeys((edge.source, edge.target) for edge in document.edges))


def _cycle_nodes(node_ids: list[str], edges: list[tuple[str, str]]) -> tuple[str, ...]:
    """Find all nodes that belong to a directed cycle using iterative Kosaraju."""

    adjacency: dict[str, list[str]] = {node_id: [] for node_id in sorted(node_ids)}
    reverse: dict[str, list[str]] = {node_id: [] for node_id in sorted(node_ids)}
    for source, target in edges:
        adjacency[source].append(target)
        reverse[target].append(source)
    for neighbors in adjacency.values():
        neighbors.sort()
    for neighbors in reverse.values():
        neighbors.sort()

    seen: set[str] = set()
    finish_order: list[str] = []
    for root in sorted(node_ids):
        if root in seen:
            continue
        seen.add(root)
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            current, index = stack[-1]
            neighbors = adjacency[current]
            if index < len(neighbors):
                stack[-1] = (current, index + 1)
                neighbor = neighbors[index]
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append((neighbor, 0))
            else:
                finish_order.append(current)
                stack.pop()

    assigned: set[str] = set()
    cyclic: set[str] = set()
    for root in reversed(finish_order):
        if root in assigned:
            continue
        component: list[str] = []
        assigned.add(root)
        stack = [root]
        while stack:
            current = stack.pop()
            component.append(current)
            for neighbor in reverse[current]:
                if neighbor not in assigned:
                    assigned.add(neighbor)
                    stack.append(neighbor)
        if len(component) > 1 or root in adjacency[root]:
            cyclic.update(component)
    return tuple(sorted(cyclic))


def _assign_layers(
    node_ids: list[str], edges: list[tuple[str, str]]
) -> tuple[dict[str, int], dict[str, list[str]], dict[str, list[str]]]:
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in sorted(node_ids)}
    predecessors: dict[str, list[str]] = {node_id: [] for node_id in sorted(node_ids)}
    indegree: dict[str, int] = {node_id: 0 for node_id in node_ids}
    for source, target in edges:
        adjacency[source].append(target)
        predecessors[target].append(source)
        indegree[target] += 1
    for values in adjacency.values():
        values.sort()
    for values in predecessors.values():
        values.sort()

    layer = {node_id: 0 for node_id in node_ids}
    ready = [node_id for node_id in sorted(node_ids) if indegree[node_id] == 0]
    heapq.heapify(ready)
    while ready:
        current = heapq.heappop(ready)
        for target in adjacency[current]:
            layer[target] = max(layer[target], layer[current] + 1)
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(ready, target)
    return layer, adjacency, predecessors


def _connected_components(
    node_ids: list[str], edges: list[tuple[str, str]]
) -> list[list[str]]:
    neighbors: dict[str, set[str]] = {node_id: set() for node_id in node_ids}
    for source, target in edges:
        neighbors[source].add(target)
        neighbors[target].add(source)
    node_index = {node_id: index for index, node_id in enumerate(node_ids)}
    remaining = set(node_ids)
    components: list[list[str]] = []
    for start in node_ids:
        if start not in remaining:
            continue
        remaining.remove(start)
        component: list[str] = []
        stack = [start]
        while stack:
            current = stack.pop()
            component.append(current)
            for neighbor in sorted(neighbors[current], reverse=True):
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    stack.append(neighbor)
        component.sort(key=node_index.__getitem__)
        components.append(component)
    components.sort(key=lambda component: node_index[component[0]])
    return components


def _order_component(
    component: list[str],
    layer: dict[str, int],
    adjacency: dict[str, list[str]],
    predecessors: dict[str, list[str]],
    sweeps: int,
) -> list[list[str]]:
    max_layer = max(layer[node_id] for node_id in component)
    layers: list[list[str]] = [[] for _ in range(max_layer + 1)]
    for node_id in component:
        layers[layer[node_id]].append(node_id)

    def sort_layer(
        layer_number: int, neighbor_map: dict[str, list[str]], reference: int
    ) -> None:
        positions = {
            node_id: index for index, node_id in enumerate(layers[reference])
        }
        decorated: list[tuple[float, int, str]] = []
        for old_index, node_id in enumerate(layers[layer_number]):
            references = [
                positions[neighbor]
                for neighbor in neighbor_map[node_id]
                if neighbor in positions
            ]
            score = (
                sum(references) / len(references)
                if references
                else float(old_index)
            )
            decorated.append((score, old_index, node_id))
        decorated.sort(key=lambda item: (item[0], item[1]))
        layers[layer_number] = [node_id for _, _, node_id in decorated]

    for _ in range(sweeps):
        for layer_number in range(1, len(layers)):
            sort_layer(layer_number, predecessors, layer_number - 1)
        for layer_number in range(len(layers) - 2, -1, -1):
            sort_layer(layer_number, adjacency, layer_number + 1)
    return layers


def _align_offset(align: str, extent: float, max_extent: float) -> float:
    if align == "center":
        return (max_extent - extent) / 2.0
    if align == "end":
        return max_extent - extent
    return 0.0


def _layout_component_positions(
    layers: list[list[str]],
    nodes: dict[str, EditorNode],
    options: LayoutOptions,
) -> tuple[dict[str, Point], float, float]:
    horizontal = options.direction == "LR"
    thicknesses: list[float] = []
    extents: list[float] = []
    for layer_nodes in layers:
        if horizontal:
            thicknesses.append(
                max((nodes[node_id].size.width for node_id in layer_nodes), default=0.0)
            )
            extent = sum(nodes[node_id].size.height for node_id in layer_nodes)
        else:
            thicknesses.append(
                max((nodes[node_id].size.height for node_id in layer_nodes), default=0.0)
            )
            extent = sum(nodes[node_id].size.width for node_id in layer_nodes)
        extents.append(extent + options.node_gap * max(0, len(layer_nodes) - 1))

    max_extent = max(extents, default=0.0)
    primary = 0.0
    positions: dict[str, Point] = {}
    for layer_number, layer_nodes in enumerate(layers):
        cross = _align_offset(options.align, extents[layer_number], max_extent)
        for node_id in layer_nodes:
            size = nodes[node_id].size
            if horizontal:
                node_primary = primary + _align_offset(
                    options.align, size.width, thicknesses[layer_number]
                )
                positions[node_id] = Point(node_primary, cross)
                cross += size.height + options.node_gap
            else:
                node_primary = primary + _align_offset(
                    options.align, size.height, thicknesses[layer_number]
                )
                positions[node_id] = Point(cross, node_primary)
                cross += size.width + options.node_gap
        primary += thicknesses[layer_number] + options.layer_gap
    total_primary = max(0.0, primary - options.layer_gap) if layers else 0.0
    if horizontal:
        return positions, total_primary, max_extent
    return positions, max_extent, total_primary


def _layout_isolated(
    node_ids: list[str], nodes: dict[str, EditorNode], options: LayoutOptions
) -> tuple[dict[str, Point], float, float]:
    horizontal = options.direction == "LR"
    positions: dict[str, Point] = {}
    cursor = 0.0
    max_thickness = 0.0
    for node_id in node_ids:
        size = nodes[node_id].size
        if horizontal:
            positions[node_id] = Point(0.0, cursor)
            cursor += size.height + options.node_gap
            max_thickness = max(max_thickness, size.width)
        else:
            positions[node_id] = Point(cursor, 0.0)
            cursor += size.width + options.node_gap
            max_thickness = max(max_thickness, size.height)
    total_cross = max(0.0, cursor - options.node_gap) if node_ids else 0.0
    if horizontal:
        return positions, max_thickness, total_cross
    return positions, total_cross, max_thickness


def _count_crossings(
    layer_orders: list[list[str]],
    layer: dict[str, int],
    edges: list[tuple[str, str]],
) -> int:
    total = 0
    for layer_number in range(max(0, len(layer_orders) - 1)):
        source_positions = {
            node_id: index for index, node_id in enumerate(layer_orders[layer_number])
        }
        target_positions = {
            node_id: index for index, node_id in enumerate(layer_orders[layer_number + 1])
        }
        between = [
            (source_positions[source], target_positions[target])
            for source, target in edges
            if layer[source] == layer_number and layer[target] == layer_number + 1
        ]
        for first in range(len(between)):
            for second in range(first + 1, len(between)):
                source_delta = between[first][0] - between[second][0]
                target_delta = between[first][1] - between[second][1]
                if source_delta * target_delta < 0:
                    total += 1
    return total


def _resolve_pinned_collisions(
    document: EditorDocument,
    nominal: dict[str, Point],
    options: LayoutOptions,
) -> dict[str, Point]:
    nodes = {node.id: node for node in document.nodes}
    final: dict[str, Point] = {}
    occupied: list[Rect] = []
    for node in document.nodes:
        if node.id in options.pinned:
            final[node.id] = node.position
            occupied.append(_node_rect(node, node.position))
    for node in document.nodes:
        if node.id in options.pinned:
            continue
        position = nominal[node.id]
        rect = _node_rect(node, position)
        guard = 0
        while True:
            collisions = [other for other in occupied if rect.intersects(other)]
            if not collisions:
                break
            guard += 1
            if guard > len(document.nodes) + 2:
                break
            if options.direction == "LR":
                next_y = max(other.bottom for other in collisions) + options.node_gap
                position = Point(position.x, next_y)
            else:
                next_x = max(other.right for other in collisions) + options.node_gap
                position = Point(next_x, position.y)
            rect = _node_rect(node, position)
        final[node.id] = position
        occupied.append(rect)
    return final


def layout_document(
    document: EditorDocument,
    options: LayoutOptions | None = None,
    *,
    pinned: Iterable[str] | None = None,
) -> LayoutResult:
    """Lay out a document DAG using deterministic longest-path layers."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "layout_document expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    resolved = LayoutOptions() if options is None else options
    if not isinstance(resolved, LayoutOptions):
        raise EditorValidationError(
            "layout_document options must be LayoutOptions",
            details={"field": "options", "value_type": type(options).__name__},
        )
    if pinned is not None:
        resolved = replace(resolved, pinned=resolved.pinned | _validate_pinned(pinned))
    if not document.nodes:
        return LayoutResult(
            positions=MappingProxyType({}),
            bounds=Rect(),
            layers=(),
            crossings=0,
        )

    node_ids = [node.id for node in document.nodes]
    nodes = {node.id: node for node in document.nodes}
    edges = _unique_edges(document)
    cyclic = _cycle_nodes(node_ids, edges)
    if cyclic:
        names = ", ".join(cyclic)
        raise EditorLayoutError(
            f"Layout requires an acyclic graph; cycle involves nodes: {names}",
            cycle_nodes=cyclic,
        )

    layer, adjacency, predecessors = _assign_layers(node_ids, edges)
    components = _connected_components(node_ids, edges)
    connected = [component for component in components if len(component) > 1]
    isolated_ids = [component[0] for component in components if len(component) == 1]

    executed: list[tuple[list[list[str]], dict[str, Point], float, float]] = []
    max_layer = max(layer.values(), default=0)
    for component in connected:
        ordered_layers = _order_component(
            component, layer, adjacency, predecessors, resolved.barycenter_sweeps
        )
        local, width, height = _layout_component_positions(ordered_layers, nodes, resolved)
        executed.append((ordered_layers, local, width, height))
    if isolated_ids:
        isolated_layers = [isolated_ids]
        local, width, height = _layout_isolated(isolated_ids, nodes, resolved)
        executed.append((isolated_layers, local, width, height))

    nominal: dict[str, Point] = {}
    cursor = resolved.margin
    if resolved.direction == "LR":
        for _, local, _, height in executed:
            for node_id, position in local.items():
                nominal[node_id] = Point(position.x + resolved.margin, position.y + cursor)
            cursor += height + resolved.component_gap
    else:
        for _, local, width, _ in executed:
            for node_id, position in local.items():
                nominal[node_id] = Point(position.x + cursor, position.y + resolved.margin)
            cursor += width + resolved.component_gap

    positions = _resolve_pinned_collisions(document, nominal, resolved)
    layer_orders: list[list[str]] = [[] for _ in range(max_layer + 2)]
    for ordered_layers, _, _, _ in executed:
        for layer_number, members in enumerate(ordered_layers):
            layer_orders[layer_number].extend(members)
    while layer_orders and not layer_orders[-1]:
        layer_orders.pop()

    node_rects = [_node_rect(node, positions[node.id]) for node in document.nodes]
    bounds = node_rects[0]
    for rect in node_rects[1:]:
        bounds = bounds.union(rect)
    bounds = bounds.expand(resolved.margin)
    result_layers = tuple(tuple(members) for members in layer_orders)
    return LayoutResult(
        positions=positions,
        bounds=bounds,
        layers=result_layers,
        crossings=_count_crossings(layer_orders, layer, edges),
    )


def apply_layout(document: EditorDocument, result: LayoutResult) -> EditorDocument:
    """Return a new document with all node positions replaced from a layout result."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "apply_layout expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    if not isinstance(result, LayoutResult):
        raise EditorValidationError(
            "apply_layout expects a LayoutResult",
            details={"field": "result", "value_type": type(result).__name__},
        )
    document_ids = {node.id for node in document.nodes}
    result_ids = set(result.positions)
    missing = sorted(document_ids - result_ids)
    extra = sorted(result_ids - document_ids)
    if missing or extra:
        raise EditorValidationError(
            "Layout result positions must match document nodes",
            details={"missing": missing, "extra": extra},
        )
    nodes = tuple(
        node.with_position(result.positions[node.id]) for node in document.nodes
    )
    return document._evolve(nodes=nodes)


layout = layout_document
layered_layout = layout_document
compute_layout = layout_document


__all__ = [
    "LayoutOptions",
    "LayoutResult",
    "apply_layout",
    "compute_layout",
    "layered_layout",
    "layout",
    "layout_document",
]

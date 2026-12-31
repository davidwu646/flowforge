"""Deterministic orthogonal edge routing with simplified obstacle detours."""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ._core import coerce_non_negative_float
from .document import EditorDocument, EditorNode
from .errors import EditorNotFoundError, EditorValidationError
from .geometry import Point, Rect, coerce_point

DEFAULT_ROUTE_MARGIN = 20.0


class PortSide(StrEnum):
    """Port position at the midpoint of a node rectangle side."""

    LEFT = "left"
    RIGHT = "right"
    TOP = "top"
    BOTTOM = "bottom"


_SIDE_NORMALS: dict[PortSide, tuple[int, int]] = {
    PortSide.LEFT: (-1, 0),
    PortSide.RIGHT: (1, 0),
    PortSide.TOP: (0, -1),
    PortSide.BOTTOM: (0, 1),
}


def _normalize_side(side: object) -> PortSide:
    if isinstance(side, PortSide):
        return side
    if not isinstance(side, str):
        raise EditorValidationError(
            "Port side must be left, right, top, or bottom",
            details={"field": "side", "value_type": type(side).__name__},
        )
    try:
        return PortSide(side.strip().lower())
    except ValueError as exc:
        raise EditorValidationError(
            f"Unsupported port side {side!r}",
            details={
                "field": "side",
                "value": side,
                "allowed": [member.value for member in PortSide],
            },
        ) from exc


def port_point(rect: Rect, side: PortSide | str) -> Point:
    """Return the midpoint of one rectangle side."""

    if not isinstance(rect, Rect):
        raise EditorValidationError(
            "port_point expects a Rect",
            details={"field": "rect", "value_type": type(rect).__name__},
        )
    normalized = _normalize_side(side)
    if normalized is PortSide.LEFT:
        return Point(rect.left, rect.center.y)
    if normalized is PortSide.RIGHT:
        return Point(rect.right, rect.center.y)
    if normalized is PortSide.TOP:
        return Point(rect.center.x, rect.top)
    return Point(rect.center.x, rect.bottom)


def _coerce_waypoints(waypoints: Iterable[object]) -> list[Point]:
    if isinstance(waypoints, Point):
        return [waypoints]
    if isinstance(waypoints, (str, bytes, bytearray, Mapping)):
        raise EditorValidationError(
            "waypoints must be an iterable of Point values",
            details={"field": "waypoints", "value_type": type(waypoints).__name__},
        )
    try:
        iterator = iter(waypoints)
    except TypeError as exc:
        raise EditorValidationError(
            "waypoints must be an iterable of Point values",
            details={"field": "waypoints", "value_type": type(waypoints).__name__},
        ) from exc
    return [coerce_point(item, field=f"waypoints[{index}]", model="path") for index, item in enumerate(iterator)]


def _collinear_between(first: Point, middle: Point, last: Point) -> bool:
    cross = (middle.x - first.x) * (last.y - middle.y) - (
        middle.y - first.y
    ) * (last.x - middle.x)
    if abs(cross) > 1e-9:
        return False
    dot = (middle.x - first.x) * (last.x - middle.x) + (
        middle.y - first.y
    ) * (last.y - middle.y)
    return dot > 0.0


def simplify_path(waypoints: Iterable[object]) -> tuple[Point, ...]:
    """Remove duplicate and redundant collinear waypoints from a path."""

    points = _coerce_waypoints(waypoints)
    simplified: list[Point] = []
    for point in points:
        if simplified and point == simplified[-1]:
            continue
        simplified.append(point)
        while len(simplified) >= 3 and _collinear_between(
            simplified[-3], simplified[-2], simplified[-1]
        ):
            simplified[-2] = simplified[-1]
            simplified.pop()
    return tuple(simplified)


def path_length(waypoints: Iterable[object]) -> float:
    """Return the polyline length of a path."""

    points = _coerce_waypoints(waypoints)
    return sum(
        math.hypot(right.x - left.x, right.y - left.y)
        for left, right in zip(points, points[1:])
    )


def path_bounds(waypoints: Iterable[object]) -> Rect:
    """Return the axis-aligned bounding rectangle of a path."""

    points = _coerce_waypoints(waypoints)
    if not points:
        return Rect()
    left = min(point.x for point in points)
    top = min(point.y for point in points)
    right = max(point.x for point in points)
    bottom = max(point.y for point in points)
    return Rect(left, top, right - left, bottom - top)


@dataclass(frozen=True, slots=True)
class _Endpoint:
    point: Point
    normal: tuple[int, int] | None


def _endpoint(rect: Rect, value: object) -> _Endpoint:
    if isinstance(value, Point) or (
        isinstance(value, (tuple, list)) and len(value) == 2
    ):
        return _Endpoint(coerce_point(value, field="port", model="route_edge"), None)
    side = _normalize_side(value)
    return _Endpoint(port_point(rect, side), _SIDE_NORMALS[side])


def _sign(value: float) -> int:
    if value > 0.0:
        return 1
    if value < 0.0:
        return -1
    return 0


def _simple_axis_route(
    start: Point,
    target: Point,
    source_normal: int,
    target_normal: int,
    detour: float,
    lane_above: float,
) -> list[Point]:
    if source_normal == -target_normal:
        forward = (target.x - start.x) * source_normal >= 0
        if forward:
            if start.y == target.y:
                return [start, target]
            middle_x = (start.x + target.x) / 2.0
            return [
                start,
                Point(middle_x, start.y),
                Point(middle_x, target.y),
                target,
            ]
    elif start.y != target.y:
        outer_x = (
            max(start.x, target.x) + detour
            if source_normal > 0
            else min(start.x, target.x) - detour
        )
        return [
            start,
            Point(outer_x, start.y),
            Point(outer_x, target.y),
            target,
        ]

    source_outer = start.x + source_normal * detour
    target_outer = target.x + target_normal * detour
    return [
        start,
        Point(source_outer, start.y),
        Point(source_outer, lane_above),
        Point(target_outer, lane_above),
        Point(target_outer, target.y),
        target,
    ]


def _simple_route(
    source: _Endpoint,
    target: _Endpoint,
    source_rect: Rect,
    target_rect: Rect,
    detour: float,
) -> list[Point]:
    start, end = source.point, target.point
    if start == end:
        return [start]
    source_normal, target_normal = source.normal, target.normal
    if source_normal is None and target_normal is None:
        if abs(end.x - start.x) >= abs(end.y - start.y):
            direction = 1 if end.x >= start.x else -1
            source_normal = (direction, 0)
            target_normal = (-direction, 0)
        else:
            direction = 1 if end.y >= start.y else -1
            source_normal = (0, direction)
            target_normal = (0, -direction)
    elif source_normal is None:
        if target_normal[0] != 0:
            source_normal = (-target_normal[0], 0)
        else:
            source_normal = (0, -target_normal[1])
    elif target_normal is None:
        if source_normal[0] != 0:
            target_normal = (-source_normal[0], 0)
        else:
            target_normal = (0, -source_normal[1])

    source_horizontal = source_normal[0] != 0
    target_horizontal = target_normal[0] != 0
    if source_horizontal and target_horizontal:
        return _simple_axis_route(
            start,
            end,
            source_normal[0],
            target_normal[0],
            detour,
            min(source_rect.top, target_rect.top) - detour,
        )
    if not source_horizontal and not target_horizontal:
        transformed = _simple_axis_route(
            Point(start.y, start.x),
            Point(end.y, end.x),
            source_normal[1],
            target_normal[1],
            detour,
            min(source_rect.left, target_rect.left) - detour,
        )
        return [Point(point.y, point.x) for point in transformed]

    if source_horizontal:
        source_x = source_normal[0]
        target_y = target_normal[1]
        delta_x = end.x - start.x
        delta_y = end.y - start.y
        if (delta_x == 0.0 or _sign(delta_x) == source_x) and (
            delta_y == 0.0 or _sign(delta_y) == -target_y
        ):
            return [start, Point(end.x, start.y), end]
        source_outer_x = start.x + source_x * detour
        target_outer_y = end.y + target_y * detour
        return [
            start,
            Point(source_outer_x, start.y),
            Point(source_outer_x, target_outer_y),
            Point(end.x, target_outer_y),
            end,
        ]

    source_y = source_normal[1]
    target_x = target_normal[0]
    delta_x = end.x - start.x
    delta_y = end.y - start.y
    if (delta_y == 0.0 or _sign(delta_y) == source_y) and (
        delta_x == 0.0 or _sign(delta_x) == -target_x
    ):
        return [start, Point(start.x, end.y), end]
    source_outer_y = start.y + source_y * detour
    target_outer_x = end.x + target_x * detour
    return [
        start,
        Point(start.x, source_outer_y),
        Point(target_outer_x, source_outer_y),
        Point(target_outer_x, end.y),
        end,
    ]


def _strictly_inside(rect: Rect, point: Point) -> bool:
    return rect.left < point.x < rect.right and rect.top < point.y < rect.bottom


def _segment_blocked(
    first: Point, second: Point, obstacle: Rect
) -> bool:
    if first.y == second.y:
        if not obstacle.top < first.y < obstacle.bottom:
            return False
        low, high = sorted((first.x, second.x))
        return max(low, obstacle.left) < min(high, obstacle.right)
    if first.x == second.x:
        if not obstacle.left < first.x < obstacle.right:
            return False
        low, high = sorted((first.y, second.y))
        return max(low, obstacle.top) < min(high, obstacle.bottom)
    return False


def _path_blocked(waypoints: Iterable[Point], obstacles: list[Rect]) -> bool:
    points = list(waypoints)
    return any(
        _segment_blocked(first, second, obstacle)
        for first, second in zip(points, points[1:])
        for obstacle in obstacles
    )


def _visibility_route(
    start: _Endpoint,
    target: _Endpoint,
    obstacles: list[Rect],
    simple: list[Point],
    detour: float,
) -> tuple[Point, ...] | None:
    x_values = {start.point.x, target.point.x}
    y_values = {start.point.y, target.point.y}
    for point in simple:
        x_values.add(point.x)
        y_values.add(point.y)
    for obstacle in obstacles:
        x_values.update((obstacle.left, obstacle.right))
        y_values.update((obstacle.top, obstacle.bottom))
    left_edge = min(obstacle.left for obstacle in obstacles)
    right_edge = max(obstacle.right for obstacle in obstacles)
    top_edge = min(obstacle.top for obstacle in obstacles)
    bottom_edge = max(obstacle.bottom for obstacle in obstacles)
    x_values.update((left_edge - detour, right_edge + detour, (start.point.x + target.point.x) / 2.0))
    y_values.update((top_edge - detour, bottom_edge + detour, (start.point.y + target.point.y) / 2.0))
    for endpoint in (start, target):
        if endpoint.normal is not None:
            x_values.add(endpoint.point.x + endpoint.normal[0] * detour)
            y_values.add(endpoint.point.y + endpoint.normal[1] * detour)
    xs = sorted(x_values)
    ys = sorted(y_values)
    x_index = {value: index for index, value in enumerate(xs)}
    y_index = {value: index for index, value in enumerate(ys)}

    def valid_point(xi: int, yi: int) -> bool:
        point = Point(xs[xi], ys[yi])
        return not any(_strictly_inside(obstacle, point) for obstacle in obstacles)

    def valid_segment(xi: int, yi: int, nxi: int, nyi: int) -> bool:
        if not valid_point(nxi, nyi):
            return False
        first = Point(xs[xi], ys[yi])
        second = Point(xs[nxi], ys[nyi])
        return not any(_segment_blocked(first, second, obstacle) for obstacle in obstacles)

    start_xi, start_yi = x_index[start.point.x], y_index[start.point.y]
    target_xi, target_yi = x_index[target.point.x], y_index[target.point.y]
    start_state = (start_xi, start_yi, -1)
    first_direction = (
        None
        if start.normal is None
        else _direction_index((start.normal[0], start.normal[1]))
    )
    end_direction = (
        None
        if target.normal is None
        else _direction_index((-target.normal[0], -target.normal[1]))
    )
    directions = ((1, 0), (-1, 0), (0, 1), (0, -1))
    distances: dict[tuple[int, int, int], float] = {start_state: 0.0}
    steps: dict[tuple[int, int, int], int] = {start_state: 0}
    previous: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    queue: list[tuple[float, int, int, int, int]] = [
        (0.0, 0, start_xi, start_yi, -1)
    ]
    goal: tuple[int, int, int] | None = None
    while queue:
        distance, step_count, xi, yi, direction = heapq.heappop(queue)
        state = (xi, yi, direction)
        if distance > distances.get(state, math.inf):
            continue
        if (xi, yi) == (target_xi, target_yi):
            if end_direction is None or direction == end_direction:
                goal = state
                break
            continue
        for next_direction, (dx, dy) in enumerate(directions):
            if direction == -1 and first_direction is not None:
                if next_direction != first_direction:
                    continue
            nxi, nyi = xi + dx, yi + dy
            if not 0 <= nxi < len(xs) or not 0 <= nyi < len(ys):
                continue
            if not valid_segment(xi, yi, nxi, nyi):
                continue
            if (nxi, nyi) == (target_xi, target_yi) and end_direction is not None:
                if next_direction != end_direction:
                    continue
            next_state = (nxi, nyi, next_direction)
            segment_length = abs(xs[nxi] - xs[xi]) + abs(ys[nyi] - ys[yi])
            next_distance = distance + segment_length
            next_steps = step_count + 1
            if next_distance > distances.get(next_state, math.inf):
                continue
            if next_distance == distances.get(next_state, math.inf):
                if next_steps >= steps.get(next_state, 1 << 60):
                    continue
            distances[next_state] = next_distance
            steps[next_state] = next_steps
            previous[next_state] = state
            heapq.heappush(
                queue, (next_distance, next_steps, nxi, nyi, next_direction)
            )
    if goal is None:
        return None
    coordinates: list[Point] = []
    state = goal
    while state != start_state:
        coordinates.append(Point(xs[state[0]], ys[state[1]]))
        state = previous[state]
    coordinates.append(start.point)
    coordinates.reverse()
    return simplify_path(coordinates)


def _direction_index(direction: tuple[int, int]) -> int:
    return {(1, 0): 0, (-1, 0): 1, (0, 1): 2, (0, -1): 3}[direction]


def route_edge(
    source: Rect,
    target: Rect,
    source_side: PortSide | str | Point | None = None,
    target_side: PortSide | str | Point | None = None,
    obstacles: Iterable[Rect] | Rect = (),
    margin: float = DEFAULT_ROUTE_MARGIN,
    *,
    source_port: PortSide | str | Point | None = None,
    target_port: PortSide | str | Point | None = None,
    obstacle_margin: float | None = None,
) -> tuple[Point, ...]:
    """Route one orthogonal polyline between two rectangle ports."""

    if not isinstance(source, Rect) or not isinstance(target, Rect):
        raise EditorValidationError(
            "route_edge expects Rect source and target",
            details={"field": "source/target"},
        )
    resolved_margin = coerce_non_negative_float(
        margin if obstacle_margin is None else obstacle_margin,
        field="margin",
        model="route_edge",
    )
    if isinstance(obstacles, Rect):
        obstacle_list = [obstacles]
    elif obstacles is None:
        obstacle_list = []
    elif isinstance(obstacles, (str, bytes, bytearray, Mapping)):
        raise EditorValidationError(
            "obstacles must be an iterable of Rect values",
            details={"field": "obstacles"},
        )
    else:
        obstacle_list = list(obstacles)
    for index, obstacle in enumerate(obstacle_list):
        if not isinstance(obstacle, Rect):
            raise EditorValidationError(
                "obstacles must contain Rect values",
                details={"field": f"obstacles[{index}]", "value_type": type(obstacle).__name__},
            )

    if source_side is not None and source_port is not None:
        raise EditorValidationError("Specify only one of source_side and source_port")
    if target_side is not None and target_port is not None:
        raise EditorValidationError("Specify only one of target_side and target_port")
    resolved_source_side = (
        source_port
        if source_side is None and source_port is not None
        else (PortSide.RIGHT if source_side is None else source_side)
    )
    resolved_target_side = (
        target_port
        if target_side is None and target_port is not None
        else (PortSide.LEFT if target_side is None else target_side)
    )
    start = _endpoint(source, resolved_source_side)
    end = _endpoint(target, resolved_target_side)
    detour = resolved_margin if resolved_margin > 0.0 else 1.0
    simple = _simple_route(start, end, source, target, detour)
    expanded = [obstacle.expand(resolved_margin) for obstacle in obstacle_list]
    effective = [
        obstacle
        for obstacle in expanded
        if not _strictly_inside(obstacle, start.point)
        and not _strictly_inside(obstacle, end.point)
    ]
    if not effective or not _path_blocked(simple, effective):
        return simplify_path(simple)
    routed = _visibility_route(start, end, effective, simple, detour)
    if routed is None:
        relaxed_start = _Endpoint(start.point, None)
        relaxed_end = _Endpoint(end.point, None)
        routed = _visibility_route(
            relaxed_start, relaxed_end, effective, simple, detour
        )
    return routed if routed is not None else simplify_path(simple)


def _node_rect(node: EditorNode) -> Rect:
    return Rect(node.position.x, node.position.y, node.size.width, node.size.height)


def _infer_sides(source: Rect, target: Rect) -> tuple[PortSide, PortSide]:
    if target.left >= source.right:
        return PortSide.RIGHT, PortSide.LEFT
    if source.left >= target.right:
        return PortSide.LEFT, PortSide.RIGHT
    if target.top >= source.bottom:
        return PortSide.BOTTOM, PortSide.TOP
    if source.top >= target.bottom:
        return PortSide.TOP, PortSide.BOTTOM
    delta_x = target.center.x - source.center.x
    delta_y = target.center.y - source.center.y
    if abs(delta_x) >= abs(delta_y):
        return (
            (PortSide.RIGHT, PortSide.LEFT)
            if delta_x >= 0.0
            else (PortSide.LEFT, PortSide.RIGHT)
        )
    return (
        (PortSide.BOTTOM, PortSide.TOP)
        if delta_y >= 0.0
        else (PortSide.TOP, PortSide.BOTTOM)
    )


def edge_waypoints(
    document: EditorDocument,
    edge_id: str,
    *,
    source_side: PortSide | str | Point | None = None,
    target_side: PortSide | str | Point | None = None,
    obstacles: Iterable[Rect] | None = None,
    margin: float = DEFAULT_ROUTE_MARGIN,
) -> tuple[Point, ...]:
    """Route one document edge, avoiding the other node rectangles by default."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "edge_waypoints expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    edge = next((candidate for candidate in document.edges if candidate.id == edge_id), None)
    if edge is None:
        raise EditorNotFoundError("edge", edge_id, operation="edge_waypoints")
    nodes = {node.id: node for node in document.nodes}
    source_node = nodes[edge.source]
    target_node = nodes[edge.target]
    source_rect = _node_rect(source_node)
    target_rect = _node_rect(target_node)
    inferred_source, inferred_target = _infer_sides(source_rect, target_rect)
    route_obstacles = (
        [
            _node_rect(node)
            for node in document.nodes
            if node.id not in {source_node.id, target_node.id}
        ]
        if obstacles is None
        else obstacles
    )
    return route_edge(
        source_rect,
        target_rect,
        inferred_source if source_side is None else source_side,
        inferred_target if target_side is None else target_side,
        obstacles=route_obstacles,
        margin=margin,
    )


def route_all(
    document: EditorDocument, *, margin: float = DEFAULT_ROUTE_MARGIN
) -> dict[str, tuple[Point, ...]]:
    """Return an ordered edge ID to waypoints mapping for a whole document."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "route_all expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    return {
        edge.id: edge_waypoints(document, edge.id, margin=margin)
        for edge in document.edges
    }


route_orthogonal = route_edge
route = route_edge
simplify_waypoints = simplify_path
polyline_length = path_length
waypoints_bounds = path_bounds


__all__ = [
    "DEFAULT_ROUTE_MARGIN",
    "PortSide",
    "edge_waypoints",
    "path_bounds",
    "path_length",
    "polyline_length",
    "port_point",
    "route",
    "route_all",
    "route_edge",
    "route_orthogonal",
    "simplify_path",
    "simplify_waypoints",
    "waypoints_bounds",
]

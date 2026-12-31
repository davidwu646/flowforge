"""Tests for orthogonal edge routing, simplification, and document helpers."""

from __future__ import annotations

import unittest

from flowforge.editor import (
    EditorDocument,
    EditorEdge,
    EditorNode,
    EditorNotFoundError,
    EditorValidationError,
    Point,
    PortSide,
    Rect,
    Size,
    edge_waypoints,
    path_bounds,
    path_length,
    port_point,
    route_all,
    route_edge,
    simplify_path,
)


def node(
    node_id: str,
    x: float,
    y: float,
    width: float = 100.0,
    height: float = 60.0,
) -> EditorNode:
    return EditorNode(
        node_id,
        "action",
        position=Point(x, y),
        size=Size(width, height),
        inputs=("in",),
        outputs=("out",),
    )


def make_doc(
    nodes: tuple[EditorNode, ...], edges: tuple[EditorEdge, ...] = ()
) -> EditorDocument:
    return EditorDocument("route-doc", nodes=nodes, edges=edges)


def assert_orthogonal(test: unittest.TestCase, path: tuple[Point, ...]) -> None:
    for first, second in zip(path, path[1:]):
        test.assertTrue(
            first.x == second.x or first.y == second.y,
            msg=f"segment {first} -> {second} is not orthogonal",
        )


def segment_enters_rect(first: Point, second: Point, rect: Rect) -> bool:
    if first.y == second.y:
        if not rect.top < first.y < rect.bottom:
            return False
        low, high = sorted((first.x, second.x))
        return max(low, rect.left) < min(high, rect.right)
    if first.x == second.x:
        if not rect.left < first.x < rect.right:
            return False
        low, high = sorted((first.y, second.y))
        return max(low, rect.top) < min(high, rect.bottom)
    return False


class PortPointTests(unittest.TestCase):
    def test_all_side_midpoints(self) -> None:
        rect = Rect(10, 20, 100, 60)
        self.assertEqual(port_point(rect, PortSide.LEFT), Point(10, 50))
        self.assertEqual(port_point(rect, "right"), Point(110, 50))
        self.assertEqual(port_point(rect, "top"), Point(60, 20))
        self.assertEqual(port_point(rect, "bottom"), Point(60, 80))

    def test_side_normalization(self) -> None:
        rect = Rect(0, 0, 40, 20)
        self.assertEqual(port_point(rect, " LEFT "), Point(0, 10))
        self.assertEqual(port_point(rect, PortSide.BOTTOM), Point(20, 20))

    def test_rejects_invalid_rect_and_side(self) -> None:
        with self.assertRaises(EditorValidationError):
            port_point("rect", "left")  # type: ignore[arg-type]
        for side in ("middle", 1, None):
            with self.subTest(side=side):
                with self.assertRaises(EditorValidationError):
                    port_point(Rect(0, 0, 10, 10), side)  # type: ignore[arg-type]


class SimpleShapeTests(unittest.TestCase):
    def test_direct_same_row(self) -> None:
        path = route_edge(Rect(0, 0, 100, 60), Rect(300, 0, 100, 60))
        self.assertEqual(path, (Point(100, 30), Point(300, 30)))

    def test_direct_reverse_left_to_right(self) -> None:
        path = route_edge(
            Rect(300, 0, 100, 60), Rect(0, 0, 100, 60), "left", "right"
        )
        self.assertEqual(path, (Point(300, 30), Point(100, 30)))

    def test_horizontal_z_shape(self) -> None:
        path = route_edge(Rect(0, 0, 100, 60), Rect(300, 140, 100, 60))
        self.assertEqual(
            path,
            (
                Point(100, 30),
                Point(200, 30),
                Point(200, 170),
                Point(300, 170),
            ),
        )
        assert_orthogonal(self, path)

    def test_vertical_direct_same_column(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60), Rect(0, 240, 100, 60), "bottom", "top"
        )
        self.assertEqual(path, (Point(50, 60), Point(50, 240)))

    def test_vertical_z_shape(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60), Rect(200, 300, 100, 60), "bottom", "top"
        )
        self.assertEqual(
            path,
            (
                Point(50, 60),
                Point(50, 180),
                Point(250, 180),
                Point(250, 300),
            ),
        )

    def test_u_shape_same_right_side(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60), Rect(300, 120, 100, 60), "right", "right"
        )
        self.assertEqual(
            path,
            (
                Point(100, 30),
                Point(420, 30),
                Point(420, 150),
                Point(400, 150),
            ),
        )

    def test_u_shape_same_left_side(self) -> None:
        path = route_edge(
            Rect(300, 0, 100, 60), Rect(0, 120, 100, 60), "left", "left"
        )
        self.assertEqual(path[1].x, -20.0)
        self.assertEqual(path[1].y, 30.0)
        self.assertEqual(path[-1], Point(0, 150))

    def test_backward_facing_ports_route_around_outside(self) -> None:
        path = route_edge(
            Rect(300, 0, 100, 60), Rect(0, 100, 100, 60), "right", "left"
        )
        self.assertGreater(len(path), 4)
        self.assertEqual(path[0], Point(400, 30))
        self.assertEqual(path[-1], Point(0, 130))
        assert_orthogonal(self, path)

    def test_same_side_and_same_y_uses_vertical_lane(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60), Rect(300, 0, 100, 60), "right", "right"
        )
        self.assertEqual(len(path), 6)
        self.assertEqual(path[2].y, -20.0)
        assert_orthogonal(self, path)

    def test_mixed_horizontal_to_vertical_l_shape(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60), Rect(300, 200, 100, 60), "right", "top"
        )
        self.assertEqual(
            path, (Point(100, 30), Point(350, 30), Point(350, 200))
        )

    def test_mixed_horizontal_to_vertical_dogleg(self) -> None:
        path = route_edge(
            Rect(300, 0, 100, 60), Rect(0, 200, 100, 60), "right", "top"
        )
        self.assertEqual(len(path), 5)
        self.assertEqual(path[-1], Point(50, 200))
        assert_orthogonal(self, path)

    def test_mixed_vertical_to_horizontal_dogleg(self) -> None:
        path = route_edge(
            Rect(0, 200, 100, 60), Rect(300, 0, 100, 60), "top", "right"
        )
        self.assertEqual(len(path), 5)
        self.assertEqual(path[0], Point(50, 200))
        self.assertEqual(path[-1], Point(400, 30))
        assert_orthogonal(self, path)

    def test_explicit_point_ports(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 100, 100, 60),
            Point(100, 30),
            Point(300, 130),
        )
        self.assertEqual(
            path,
            (
                Point(100, 30),
                Point(200, 30),
                Point(200, 130),
                Point(300, 130),
            ),
        )

    def test_explicit_point_and_side_port(self) -> None:
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            Point(100, 30),
            PortSide.LEFT,
        )
        self.assertEqual(path, (Point(100, 30), Point(300, 30)))

    def test_all_sixteen_side_combinations_are_orthogonal(self) -> None:
        source = Rect(0, 0, 100, 60)
        target = Rect(260, 160, 100, 60)
        sides = ("left", "right", "top", "bottom")
        for source_side in sides:
            for target_side in sides:
                with self.subTest(source=source_side, target=target_side):
                    path = route_edge(source, target, source_side, target_side)
                    assert_orthogonal(self, path)
                    self.assertEqual(path[0], port_point(source, source_side))
                    self.assertEqual(path[-1], port_point(target, target_side))

    def test_opposite_overlapping_nodes_are_handled(self) -> None:
        source = Rect(0, 0, 100, 60)
        target = Rect(50, 20, 100, 60)
        path = route_edge(source, target)
        assert_orthogonal(self, path)
        self.assertEqual(path[0], Point(100, 30))
        self.assertEqual(path[-1], Point(50, 50))
        self.assertTrue(all(math_point_finite(point) for point in path))

    def test_identical_endpoint_returns_single_point(self) -> None:
        path = route_edge(Rect(0, 0, 100, 60), Rect(0, 0, 100, 60), "right", "right")
        self.assertEqual(path, (Point(100, 30),))


def math_point_finite(point: Point) -> bool:
    return point.x == point.x and point.y == point.y


class PathUtilityTests(unittest.TestCase):
    def test_simplify_removes_collinear_and_duplicates(self) -> None:
        path = simplify_path(
            [Point(0, 0), Point(0, 0), Point(5, 0), Point(10, 0), Point(10, 8)]
        )
        self.assertEqual(path, (Point(0, 0), Point(10, 0), Point(10, 8)))

    def test_simplify_retains_direction_reversal(self) -> None:
        path = simplify_path([Point(0, 0), Point(10, 0), Point(5, 0)])
        self.assertEqual(len(path), 3)

    def test_simplify_accepts_tuple_coordinates(self) -> None:
        path = simplify_path([(0, 0), (4, 0), (4, 4)])
        self.assertEqual(path, (Point(0, 0), Point(4, 0), Point(4, 4)))

    def test_simplify_empty_and_single(self) -> None:
        self.assertEqual(simplify_path([]), ())
        self.assertEqual(simplify_path([(2, 3)]), (Point(2, 3),))

    def test_path_length_orthogonal_sum(self) -> None:
        path = (Point(0, 0), Point(10, 0), Point(10, 5))
        self.assertEqual(path_length(path), 15.0)

    def test_path_length_empty_and_diagonal(self) -> None:
        self.assertEqual(path_length(()), 0.0)
        self.assertAlmostEqual(path_length([Point(0, 0), Point(3, 4)]), 5.0)

    def test_path_bounds(self) -> None:
        self.assertEqual(
            path_bounds([Point(-5, 10), Point(20, -3), Point(20, 10)]),
            Rect(-5, -3, 25, 13),
        )

    def test_path_bounds_empty_single_point(self) -> None:
        self.assertEqual(path_bounds([]), Rect())
        self.assertEqual(path_bounds([Point(7, 9)]), Rect(7, 9, 0, 0))

    def test_path_utilities_reject_bad_values(self) -> None:
        for function in (simplify_path, path_length, path_bounds):
            with self.subTest(function=function.__name__):
                with self.assertRaises(EditorValidationError):
                    function("bad")  # type: ignore[arg-type]
                with self.assertRaises(EditorValidationError):
                    function([(0, 0), (1,)])  # type: ignore[list-item]

    def test_route_margin_validation(self) -> None:
        rect = Rect(0, 0, 10, 10)
        with self.assertRaises(EditorValidationError):
            route_edge(rect, Rect(50, 0, 10, 10), margin=-1)
        with self.assertRaises(EditorValidationError):
            route_edge(rect, "target")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            route_edge(rect, Rect(50, 0, 10, 10), obstacles=["x"])  # type: ignore[list-item]

    def test_route_edge_accepts_positional_obstacles_and_port_aliases(self) -> None:
        source = Rect(0, 0, 100, 60)
        target = Rect(300, 0, 100, 60)
        obstacle = Rect(150, 0, 50, 60)
        positional = route_edge(source, target, "right", "left", [obstacle], 10)
        aliased = route_edge(
            source,
            target,
            source_port="right",
            target_port="left",
            obstacles=[obstacle],
            margin=10,
        )
        self.assertEqual(positional, aliased)


class ObstacleRoutingTests(unittest.TestCase):
    def test_horizontal_obstacle_routes_along_expanded_outer_frame(self) -> None:
        obstacle = Rect(140, 0, 60, 60)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(350, 0, 100, 60),
            obstacles=[obstacle],
            margin=10,
        )
        expanded = obstacle.expand(10)
        assert_orthogonal(self, path)
        for first, second in zip(path, path[1:]):
            self.assertFalse(segment_enters_rect(first, second, expanded))
        self.assertLessEqual(path_bounds(path).top, -10.0)
        self.assertEqual(path[0], Point(100, 30))
        self.assertEqual(path[-1], Point(350, 30))

    def test_obstacle_margin_changes_detour_lane(self) -> None:
        obstacle = Rect(130, 0, 50, 60)
        narrow = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=[obstacle],
            margin=5,
        )
        wide = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=[obstacle],
            margin=15,
        )
        self.assertLessEqual(path_bounds(narrow).top, -5.0)
        self.assertLessEqual(path_bounds(wide).top, -15.0)
        self.assertNotEqual(narrow, wide)

    def test_obstacle_margin_keyword_overrides_margin(self) -> None:
        obstacle = Rect(130, 0, 50, 60)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=[obstacle],
            margin=5,
            obstacle_margin=25,
        )
        self.assertLessEqual(path_bounds(path).top, -25.0)

    def test_vertical_obstacle_routes_outside_side_frame(self) -> None:
        obstacle = Rect(0, 150, 60, 50)
        path = route_edge(
            Rect(0, 0, 60, 80),
            Rect(0, 300, 60, 80),
            "bottom",
            "top",
            obstacles=[obstacle],
            margin=10,
        )
        expanded = obstacle.expand(10)
        assert_orthogonal(self, path)
        for first, second in zip(path, path[1:]):
            self.assertFalse(segment_enters_rect(first, second, expanded))
        bounds = path_bounds(path)
        self.assertTrue(bounds.left <= -10.0 or bounds.right >= 70.0)

    def test_multiple_obstacles_are_all_avoided(self) -> None:
        obstacles = [Rect(120, 0, 50, 60), Rect(210, 0, 60, 60)]
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(350, 0, 100, 60),
            obstacles=obstacles,
            margin=10,
        )
        for obstacle in obstacles:
            expanded = obstacle.expand(10)
            for first, second in zip(path, path[1:]):
                self.assertFalse(segment_enters_rect(first, second, expanded))

    def test_single_obstacle_argument_is_accepted(self) -> None:
        obstacle = Rect(140, 0, 60, 60)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=obstacle,
            margin=10,
        )
        self.assertGreater(len(path), 2)

    def test_unblocked_obstacle_keeps_direct_route(self) -> None:
        obstacle = Rect(150, 160, 50, 50)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=[obstacle],
        )
        self.assertEqual(path, (Point(100, 30), Point(300, 30)))

    def test_zero_margin_obstacle_still_detours(self) -> None:
        obstacle = Rect(130, 0, 50, 60)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(300, 0, 100, 60),
            obstacles=[obstacle],
            margin=0,
        )
        self.assertGreater(len(path), 2)
        assert_orthogonal(self, path)

    def test_obstacle_containing_port_is_ignored_for_feasibility(self) -> None:
        overlapping = Rect(80, 0, 60, 60)
        path = route_edge(
            Rect(0, 0, 100, 60),
            Rect(200, 0, 100, 60),
            obstacles=[overlapping],
            margin=10,
        )
        self.assertEqual(path[0], Point(100, 30))
        self.assertEqual(path[-1], Point(200, 30))
        assert_orthogonal(self, path)


class DocumentRoutingTests(unittest.TestCase):
    def test_edge_waypoints_horizontal_document_edge(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 300, 0)), (EditorEdge("e1", "a", "b"),)
        )
        self.assertEqual(
            edge_waypoints(document, "e1"),
            (Point(100, 30), Point(300, 30)),
        )

    def test_edge_waypoints_vertical_document_edge(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 0, 300)), (EditorEdge("e1", "a", "b"),)
        )
        self.assertEqual(
            edge_waypoints(document, "e1"),
            (Point(50, 60), Point(50, 300)),
        )

    def test_edge_waypoints_avoids_third_node(self) -> None:
        middle = node("m", 150, 0, 60, 60)
        document = make_doc(
            (node("a", 0, 0), middle, node("b", 400, 0)),
            (EditorEdge("e1", "a", "b"),),
        )
        path = edge_waypoints(document, "e1", margin=10)
        expanded = Rect(140, -10, 80, 80)
        self.assertGreater(len(path), 2)
        for first, second in zip(path, path[1:]):
            self.assertFalse(segment_enters_rect(first, second, expanded))

    def test_edge_waypoints_explicit_side_override(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 300, 120)), (EditorEdge("e1", "a", "b"),)
        )
        path = edge_waypoints(document, "e1", source_side="right", target_side="right")
        self.assertEqual(path[0], Point(100, 30))
        self.assertEqual(path[-1], Point(400, 150))
        self.assertEqual(len(path), 4)

    def test_edge_waypoints_explicit_obstacles(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 300, 0)), (EditorEdge("e1", "a", "b"),)
        )
        obstacle = Rect(150, 0, 40, 60)
        blocked = edge_waypoints(document, "e1", obstacles=[obstacle], margin=5)
        clear = edge_waypoints(document, "e1", obstacles=[], margin=5)
        self.assertGreater(len(blocked), len(clear))

    def test_edge_waypoints_missing_edge_raises(self) -> None:
        document = make_doc((node("a", 0, 0),))
        with self.assertRaises(EditorNotFoundError) as caught:
            edge_waypoints(document, "missing")
        self.assertEqual(caught.exception.resource, "edge")
        self.assertEqual(caught.exception.operation, "edge_waypoints")

    def test_edge_waypoints_validates_document(self) -> None:
        with self.assertRaises(EditorValidationError):
            edge_waypoints("doc", "e1")  # type: ignore[arg-type]

    def test_route_all_returns_every_edge(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 300, 0), node("c", 0, 250)),
            (EditorEdge("e1", "a", "b"), EditorEdge("e2", "a", "c")),
        )
        routed = route_all(document)
        self.assertEqual(list(routed), ["e1", "e2"])
        self.assertEqual(routed["e1"], edge_waypoints(document, "e1"))
        self.assertEqual(routed["e2"], edge_waypoints(document, "e2"))

    def test_route_all_empty_document_returns_empty_mapping(self) -> None:
        self.assertEqual(route_all(make_doc(())), {})

    def test_route_all_is_deterministic(self) -> None:
        middle = node("m", 140, 0, 50, 60)
        document = make_doc(
            (node("a", 0, 0), middle, node("b", 320, 0), node("c", 0, 200)),
            (EditorEdge("e1", "a", "b"), EditorEdge("e2", "b", "c")),
        )
        self.assertEqual(route_all(document), route_all(document))

    def test_overlapping_document_nodes_route_without_error(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 40, 20)), (EditorEdge("e1", "a", "b"),)
        )
        path = edge_waypoints(document, "e1")
        assert_orthogonal(self, path)
        self.assertEqual(path[0], port_point(Rect(0, 0, 100, 60), "right"))
        self.assertEqual(path[-1], port_point(Rect(40, 20, 100, 60), "left"))

    def test_route_all_rejects_non_document(self) -> None:
        with self.assertRaises(EditorValidationError):
            route_all(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

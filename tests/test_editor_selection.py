"""Tests for hit testing, marquee selection, alignment, and distribution."""

from __future__ import annotations

import unittest

from flowforge.editor import (
    EditorDocument,
    EditorNode,
    EditorNotFoundError,
    EditorValidationError,
    Point,
    Rect,
    SelectionMode,
    Size,
    align_nodes,
    box_select,
    distribute_nodes,
    hit_test,
    hit_test_nodes,
    marquee_select,
    node_rect,
)


def node(
    node_id: str,
    x: float,
    y: float,
    width: float = 100.0,
    height: float = 40.0,
) -> EditorNode:
    return EditorNode(
        node_id,
        "action",
        position=Point(x, y),
        size=Size(width, height),
    )


def make_doc(nodes: tuple[EditorNode, ...]) -> EditorDocument:
    return EditorDocument("selection-doc", nodes=nodes)


class HitTestTests(unittest.TestCase):
    def test_point_hit_returns_topmost_node(self) -> None:
        bottom = node("bottom", 0, 0, 100, 60)
        top = node("top", 20, 10, 100, 60)
        document = make_doc((bottom, top))
        hit = hit_test(document, Point(50, 30))
        self.assertEqual(hit, top)
        self.assertEqual(hit.id, "top")

    def test_point_hit_uses_last_stacking_order(self) -> None:
        nodes = tuple(node(f"n{index}", 0, 0, 100, 60) for index in range(3))
        self.assertEqual(hit_test(make_doc(nodes), Point(10, 10)).id, "n2")

    def test_point_hit_includes_edges(self) -> None:
        item = node("a", 10, 20, 40, 30)
        document = make_doc((item,))
        for point in (Point(10, 20), Point(50, 35), Point(30, 50)):
            with self.subTest(point=point):
                self.assertEqual(hit_test(document, point), item)

    def test_point_hit_miss_returns_none(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        self.assertIsNone(hit_test(document, Point(-1, -1)))
        self.assertIsNone(hit_test(document, Point(51, 25)))

    def test_point_hit_can_return_id(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        self.assertEqual(hit_test(document, Point(10, 10), return_ids=True), "a")
        self.assertIsNone(hit_test(document, Point(80, 80), return_ids=True))

    def test_hit_test_nodes_returns_top_to_bottom(self) -> None:
        first = node("first", 0, 0, 100, 60)
        second = node("second", 20, 10, 100, 60)
        matches = hit_test_nodes(make_doc((first, second)), Point(30, 30))
        self.assertEqual([item.id for item in matches], ["second", "first"])

    def test_marquee_intersect_mode(self) -> None:
        document = make_doc(
            (
                node("a", 0, 0, 50, 50),
                node("b", 80, 40, 60, 60),
                node("c", 200, 200, 30, 30),
            )
        )
        selected = hit_test(document, Rect(0, 0, 100, 100), mode="intersect")
        self.assertEqual([item.id for item in selected], ["a", "b"])

    def test_marquee_contain_mode_requires_full_node(self) -> None:
        document = make_doc(
            (node("inside", 10, 10, 30, 30), node("partial", 80, 80, 40, 40))
        )
        selected = hit_test(document, Rect(0, 0, 100, 100), mode="contain")
        self.assertEqual([item.id for item in selected], ["inside"])

    def test_marquee_contain_accepts_contains_alias(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        selected = marquee_select(document, Rect(0, 0, 60, 60), mode="contains")
        self.assertEqual(selected, document.nodes)

    def test_marquee_touch_only_does_not_intersect(self) -> None:
        document = make_doc((node("edge", 100, 0, 50, 50),))
        self.assertEqual(hit_test(document, Rect(0, 0, 100, 100)), ())

    def test_marquee_returns_document_order(self) -> None:
        document = make_doc(
            (node("b", 100, 0, 20, 20), node("a", 0, 0, 20, 20))
        )
        selected = hit_test(document, Rect(0, 0, 200, 100))
        self.assertEqual([item.id for item in selected], ["b", "a"])

    def test_marquee_can_return_ids(self) -> None:
        document = make_doc((node("a", 0, 0, 20, 20), node("b", 50, 0, 20, 20)))
        self.assertEqual(
            hit_test(document, Rect(0, 0, 100, 50), return_ids=True), ("a", "b")
        )

    def test_selection_mode_enum_and_aliases(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        self.assertEqual(
            hit_test(document, Rect(0, 0, 100, 100), mode=SelectionMode.CONTAIN),
            document.nodes,
        )
        self.assertEqual(
            hit_test(document, Rect(0, 0, 100, 100), mode="intersections"),
            document.nodes,
        )

    def test_box_select_alias_matches_marquee_select(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        box = Rect(10, 10, 100, 100)
        self.assertEqual(box_select(document, box), marquee_select(document, box))

    def test_hit_test_rejects_invalid_arguments(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 50),))
        with self.assertRaises(EditorValidationError):
            hit_test(document, (1, 2))  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            hit_test(document, Rect(0, 0, 10, 10), mode="bad")
        with self.assertRaises(EditorValidationError):
            hit_test(document, Point(1, 1), return_ids=1)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            hit_test("document", Point(1, 1))  # type: ignore[arg-type]

    def test_node_rect_helper_and_validation(self) -> None:
        item = node("a", 5, 6, 30, 20)
        self.assertEqual(node_rect(item), Rect(5, 6, 30, 20))
        with self.assertRaises(EditorValidationError):
            node_rect("node")  # type: ignore[arg-type]


class AlignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = make_doc(
            (
                node("a", 0, 0, 100, 40),
                node("b", 100, 60, 60, 30),
                node("c", 40, 120, 80, 50),
            )
        )
        self.ids = ("a", "b", "c")

    def test_align_left_to_selection_bounds(self) -> None:
        positions = align_nodes(self.document, self.ids, "left")
        self.assertEqual({key: value.x for key, value in positions.items()}, {"a": 0, "b": 0, "c": 0})
        self.assertEqual({key: value.y for key, value in positions.items()}, {"a": 0, "b": 60, "c": 120})

    def test_align_right_to_selection_bounds(self) -> None:
        positions = align_nodes(self.document, self.ids, "right")
        self.assertEqual({key: value.x for key, value in positions.items()}, {"a": 60, "b": 100, "c": 80})

    def test_align_horizontal_center(self) -> None:
        positions = align_nodes(self.document, self.ids, "center_x")
        self.assertEqual({key: value.x for key, value in positions.items()}, {"a": 30, "b": 50, "c": 40})

    def test_align_center_alias_is_horizontal_by_default(self) -> None:
        positions = align_nodes(self.document, self.ids, "center")
        self.assertEqual(positions["a"].x, 30.0)
        self.assertEqual(positions["a"].y, 0.0)

    def test_align_top_to_selection_bounds(self) -> None:
        positions = align_nodes(self.document, self.ids, "top")
        self.assertEqual({key: value.y for key, value in positions.items()}, {"a": 0, "b": 0, "c": 0})

    def test_align_bottom_to_selection_bounds(self) -> None:
        positions = align_nodes(self.document, self.ids, "bottom")
        self.assertEqual({key: value.y for key, value in positions.items()}, {"a": 130, "b": 140, "c": 120})

    def test_align_vertical_center(self) -> None:
        positions = align_nodes(self.document, self.ids, "center_y")
        self.assertEqual({key: value.y for key, value in positions.items()}, {"a": 65, "b": 70, "c": 60})

    def test_align_center_with_vertical_axis(self) -> None:
        positions = align_nodes(self.document, self.ids, "center", axis="vertical")
        self.assertEqual(positions["a"].y, 65.0)
        self.assertEqual(positions["b"].y, 70.0)

    def test_align_middle_defaults_vertical(self) -> None:
        positions = align_nodes(self.document, self.ids, "middle")
        self.assertEqual(positions["c"].y, 60.0)

    def test_align_preserves_cross_axis(self) -> None:
        positions = align_nodes(self.document, ("a", "b"), "right")
        self.assertEqual(positions["a"].y, self.document.nodes[0].position.y)
        self.assertEqual(positions["b"].y, self.document.nodes[1].position.y)

    def test_align_subset_uses_subset_bounds(self) -> None:
        positions = align_nodes(self.document, ("a", "b"), "left")
        self.assertEqual(set(positions), {"a", "b"})
        self.assertEqual(positions["b"].x, 0.0)

    def test_align_returns_mapping_without_mutating_document(self) -> None:
        before = self.document
        positions = align_nodes(self.document, self.ids, "left")
        self.assertEqual(self.document, before)
        self.assertEqual(self.document.nodes[0].position, Point(0, 0))
        self.assertEqual(len(positions), 3)

    def test_align_empty_selection_returns_empty_mapping(self) -> None:
        self.assertEqual(align_nodes(self.document, (), "left"), {})

    def test_align_single_string_id(self) -> None:
        positions = align_nodes(self.document, "a", "right")
        self.assertEqual(positions, {"a": Point(0, 0)})

    def test_align_duplicate_ids_are_deduplicated(self) -> None:
        positions = align_nodes(self.document, ["a", "a"], "left")
        self.assertEqual(list(positions), ["a"])

    def test_alignment_keyword_is_supported(self) -> None:
        positions = align_nodes(self.document, self.ids, alignment="right")
        self.assertEqual(positions["a"].x, 60.0)

    def test_align_missing_node_raises(self) -> None:
        with self.assertRaises(EditorNotFoundError) as caught:
            align_nodes(self.document, ("a", "missing"), "left")
        self.assertEqual(caught.exception.identifier, "missing")

    def test_align_rejects_invalid_mode_axis_and_ids(self) -> None:
        with self.assertRaises(EditorValidationError):
            align_nodes(self.document, self.ids, "diagonal")
        with self.assertRaises(EditorValidationError):
            align_nodes(self.document, self.ids, "left", axis="vertical")
        with self.assertRaises(EditorValidationError):
            align_nodes(self.document, 123, "left")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            align_nodes("doc", self.ids, "left")  # type: ignore[arg-type]


class DistributionTests(unittest.TestCase):
    def test_horizontal_center_distribution(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 150, 20), node("c", 500, 40))
        )
        positions = distribute_nodes(document, ("a", "b", "c"), "horizontal")
        self.assertEqual(
            positions,
            {"a": Point(0, 0), "b": Point(250, 20), "c": Point(500, 40)},
        )

    def test_vertical_center_distribution(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 20, 150), node("c", 40, 500))
        )
        positions = distribute_nodes(document, ("a", "b", "c"), "vertical")
        self.assertEqual(
            positions,
            {"a": Point(0, 0), "b": Point(20, 250), "c": Point(40, 500)},
        )

    def test_four_nodes_get_even_center_intervals(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 10, 0), node("c", 100, 0), node("d", 300, 0))
        )
        positions = distribute_nodes(document, ("d", "a", "c", "b"), "x")
        self.assertEqual([positions[key].x for key in ("a", "b", "c", "d")], [0, 100, 200, 300])

    def test_fewer_than_three_nodes_stay_unchanged(self) -> None:
        document = make_doc((node("a", 5, 6), node("b", 200, 9)))
        self.assertEqual(
            distribute_nodes(document, ("a", "b"), "horizontal"),
            {"a": Point(5, 6), "b": Point(200, 9)},
        )

    def test_distribution_preserves_cross_axis(self) -> None:
        document = make_doc(
            (node("a", 0, 11), node("b", 100, 22), node("c", 300, 33))
        )
        positions = distribute_nodes(document, ("a", "b", "c"), "horizontal")
        self.assertEqual([positions[key].y for key in ("a", "b", "c")], [11, 22, 33])

    def test_distribution_with_varying_widths_uses_centers(self) -> None:
        document = make_doc(
            (
                node("a", 0, 0, 100, 20),
                node("b", 100, 0, 40, 20),
                node("c", 300, 0, 200, 20),
            )
        )
        positions = distribute_nodes(document, ("a", "b", "c"), "horizontal")
        centers = [positions[key].x + size / 2 for key, size in (("a", 100), ("b", 40), ("c", 200))]
        self.assertEqual(centers, [50.0, 225.0, 400.0])

    def test_gap_spacing_distributes_equal_edge_gaps(self) -> None:
        document = make_doc(
            (
                node("a", 0, 0, 100, 20),
                node("b", 80, 0, 50, 20),
                node("c", 300, 0, 100, 20),
            )
        )
        positions = distribute_nodes(
            document, ("a", "b", "c"), "horizontal", spacing="gap"
        )
        self.assertEqual(
            positions,
            {"a": Point(0, 0), "b": Point(175, 0), "c": Point(300, 0)},
        )

    def test_vertical_gap_spacing(self) -> None:
        document = make_doc(
            (
                node("a", 0, 0, 20, 100),
                node("b", 0, 80, 20, 50),
                node("c", 0, 300, 20, 100),
            )
        )
        positions = distribute_nodes(
            document, ("a", "b", "c"), "vertical", spacing="equal_gap"
        )
        self.assertEqual(positions["b"].y, 175.0)

    def test_distribution_keeps_endpoints(self) -> None:
        document = make_doc(
            (node("a", -50, 0), node("b", 10, 0), node("c", 450, 0))
        )
        positions = distribute_nodes(document, ("a", "b", "c"), "horizontal")
        self.assertEqual(positions["a"].x, -50.0)
        self.assertEqual(positions["c"].x, 450.0)
        self.assertEqual(positions["b"].x, 200.0)

    def test_distribution_is_deterministic_for_equal_positions(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 0, 20), node("c", 200, 40))
        )
        first = distribute_nodes(document, ("c", "b", "a"), "horizontal")
        second = distribute_nodes(document, ("c", "b", "a"), "horizontal")
        self.assertEqual(first, second)

    def test_distribution_does_not_mutate_document(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 40, 0), node("c", 200, 0))
        )
        distribute_nodes(document, ("a", "b", "c"), "horizontal")
        self.assertEqual([item.position.x for item in document.nodes], [0.0, 40.0, 200.0])

    def test_distribution_empty_selection(self) -> None:
        self.assertEqual(distribute_nodes(make_doc((node("a", 0, 0),)), (), "horizontal"), {})

    def test_distribution_rejects_bad_axis_spacing_and_document(self) -> None:
        document = make_doc((node("a", 0, 0),))
        with self.assertRaises(EditorValidationError):
            distribute_nodes(document, ("a",), "diagonal")
        with self.assertRaises(EditorValidationError):
            distribute_nodes(document, ("a",), "horizontal", spacing="random")
        with self.assertRaises(EditorValidationError):
            distribute_nodes("doc", ("a",), "horizontal")  # type: ignore[arg-type]

    def test_distribution_uses_axis_aliases(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 0, 50), node("c", 0, 200))
        )
        self.assertEqual(distribute_nodes(document, ("a", "b", "c"), "y"), distribute_nodes(document, ("a", "b", "c"), "vertical"))

    def test_distribution_orientation_keyword_is_supported(self) -> None:
        document = make_doc(
            (node("a", 0, 0), node("b", 0, 50), node("c", 0, 200))
        )
        self.assertEqual(
            distribute_nodes(document, ("a", "b", "c"), orientation="vertical"),
            distribute_nodes(document, ("a", "b", "c"), "vertical"),
        )

    def test_hit_test_result_flows_into_alignment(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 50, 20), node("b", 100, 50, 50, 20))
        )
        selected = hit_test(document, Rect(-10, -10, 300, 200))
        ids = [item.id for item in selected]
        self.assertEqual(align_nodes(document, ids, "left")["b"].x, 0.0)


if __name__ == "__main__":
    unittest.main()

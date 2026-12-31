"""Tests for deterministic layered layout and applying layout results."""

from __future__ import annotations

import unittest

from flowforge.editor import (
    EditorDocument,
    EditorEdge,
    EditorLayoutError,
    EditorNode,
    EditorValidationError,
    LayoutOptions,
    LayoutResult,
    Point,
    Rect,
    Size,
    apply_layout,
    layout_document,
)


def node(
    node_id: str,
    *,
    x: float = 0.0,
    y: float = 0.0,
    width: float = 100.0,
    height: float = 50.0,
) -> EditorNode:
    return EditorNode(
        node_id,
        "action",
        position=Point(x, y),
        size=Size(width, height),
        inputs=("in",),
        outputs=("out",),
    )


def edge(edge_id: str, source: str, target: str) -> EditorEdge:
    return EditorEdge(edge_id, source, target)


def make_doc(
    nodes: tuple[EditorNode, ...], edges: tuple[EditorEdge, ...] = ()
) -> EditorDocument:
    return EditorDocument("layout-doc", nodes=nodes, edges=edges)


class LayoutOptionsTests(unittest.TestCase):
    def test_defaults_and_direction_normalization(self) -> None:
        options = LayoutOptions(direction="lr")
        self.assertEqual(options.direction, "LR")
        self.assertEqual((options.layer_gap, options.node_gap, options.margin), (80.0, 40.0, 20.0))
        self.assertEqual(options.align, "start")
        self.assertEqual(options.component_gap, 80.0)
        self.assertEqual(options.barycenter_sweeps, 4)
        self.assertEqual(options.pinned, frozenset())

    def test_accepts_alignment_aliases_and_component_gap(self) -> None:
        center = LayoutOptions(align="centre", component_gap=12)
        self.assertEqual(center.align, "center")
        self.assertEqual(center.component_gap, 12.0)
        self.assertEqual(LayoutOptions(align="middle").align, "center")

    def test_rejects_invalid_options(self) -> None:
        invalid = (
            {"direction": "RL"},
            {"align": "diagonal"},
            {"layer_gap": -1},
            {"node_gap": float("nan")},
            {"margin": -0.1},
            {"barycenter_sweeps": 1.5},
            {"barycenter_sweeps": -1},
            {"pinned": "ab"},
            {"pinned": {1}},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    LayoutOptions(**kwargs)  # type: ignore[arg-type]

    def test_pinned_accepts_iterables_and_sweeps_alias(self) -> None:
        options = LayoutOptions(pinned=["a", "b"], barycenter_sweeps=0)
        self.assertEqual(options.pinned, frozenset({"a", "b"}))
        self.assertEqual(options.sweeps, 0)


class LayeringTests(unittest.TestCase):
    def test_empty_document(self) -> None:
        result = layout_document(make_doc(()))
        self.assertEqual(dict(result.positions), {})
        self.assertEqual(result.layers, ())
        self.assertEqual(result.bounds, Rect())
        self.assertEqual(result.crossings, 0)

    def test_linear_longest_path_layers_lr(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("e1", "a", "b"), edge("e2", "b", "c")),
        )
        result = layout_document(document)
        self.assertEqual(result.layers, (("a",), ("b",), ("c",)))
        self.assertLess(result.positions["a"].x, result.positions["b"].x)
        self.assertLess(result.positions["b"].x, result.positions["c"].x)
        self.assertEqual(result.layer_index, {"a": 0, "b": 1, "c": 2})

    def test_longest_path_uses_deepest_predecessor(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("ab", "a", "b"), edge("bc", "b", "c"), edge("ad", "a", "d"), edge("cd", "c", "d")),
        )
        result = layout_document(document)
        self.assertEqual(result.layers, (("a",), ("b",), ("c",), ("d",)))

    def test_direction_tb_uses_rows(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("e1", "a", "b"), edge("e2", "b", "c")),
        )
        result = layout_document(document, LayoutOptions(direction="TB", layer_gap=30))
        self.assertLess(result.positions["a"].y, result.positions["b"].y)
        self.assertLess(result.positions["b"].y, result.positions["c"].y)
        self.assertEqual(result.positions["a"].x, result.positions["b"].x)
        self.assertEqual(result.positions["b"].y - result.positions["a"].y, 80.0)

    def test_layer_gap_measured_between_layer_extents(self) -> None:
        document = make_doc(
            (node("a", width=70), node("b", width=130)),
            (edge("e1", "a", "b"),),
        )
        result = layout_document(
            document, LayoutOptions(layer_gap=25, margin=10)
        )
        self.assertEqual(result.positions["a"].x, 10.0)
        self.assertEqual(result.positions["b"].x, 105.0)

    def test_node_gap_between_siblings(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("e1", "a", "c"), edge("e2", "b", "c")),
        )
        result = layout_document(document, LayoutOptions(node_gap=17, margin=4))
        ordered = sorted(("a", "b"), key=lambda item: result.positions[item].y)
        first, second = (result.positions[item] for item in ordered)
        self.assertEqual(second.y - first.y, 67.0)

    def test_margin_offsets_layout_and_bounds(self) -> None:
        document = make_doc((node("a"),))
        result = layout_document(document, LayoutOptions(margin=12))
        self.assertEqual(result.positions["a"], Point(12.0, 12.0))
        self.assertEqual(result.bounds, Rect(0.0, 0.0, 124.0, 74.0))

    def test_align_start_center_end(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("e1", "a", "b"), edge("e2", "a", "c")),
        )
        start = layout_document(
            document, LayoutOptions(align="start", margin=0, node_gap=10)
        )
        center = layout_document(
            document, LayoutOptions(align="center", margin=0, node_gap=10)
        )
        end = layout_document(
            document, LayoutOptions(align="end", margin=0, node_gap=10)
        )
        self.assertEqual(start.positions["a"].y, 0.0)
        self.assertEqual(center.positions["a"].y, 30.0)
        self.assertEqual(end.positions["a"].y, 60.0)
        self.assertGreater(center.positions["c"].y, center.positions["b"].y)

    def test_align_centers_and_ends_narrow_nodes_inside_layer_band(self) -> None:
        document = make_doc(
            (node("wide", width=100), node("narrow", width=40), node("child", width=100)),
            (edge("e1", "wide", "child"), edge("e2", "narrow", "child")),
        )
        centered = layout_document(document, LayoutOptions(align="center", margin=0))
        ended = layout_document(document, LayoutOptions(align="end", margin=0))
        self.assertEqual(centered.positions["narrow"].x, 30.0)
        self.assertEqual(ended.positions["narrow"].x, 60.0)
        self.assertEqual(centered.positions["child"].x, 180.0)

    def test_single_node_with_zero_gaps(self) -> None:
        result = layout_document(
            make_doc((node("a", width=30, height=20),)),
            LayoutOptions(layer_gap=0, node_gap=0, margin=0),
        )
        self.assertEqual(result.positions["a"], Point(0.0, 0.0))
        self.assertEqual(result.bounds, Rect(0.0, 0.0, 30.0, 20.0))

    def test_varying_sizes_produce_no_overlap(self) -> None:
        document = make_doc(
            (node("a", width=70, height=90), node("b", width=120, height=30), node("c", width=50, height=60)),
            (edge("e1", "a", "c"), edge("e2", "b", "c")),
        )
        result = layout_document(document, LayoutOptions(node_gap=15))
        rects = [
            Rect(result.positions[item].x, result.positions[item].y, document.nodes[i].size.width, document.nodes[i].size.height)
            for i, item in enumerate(("a", "b", "c"))
        ]
        for first in range(len(rects)):
            for second in range(first + 1, len(rects)):
                self.assertFalse(rects[first].intersects(rects[second]))


class BarycenterTests(unittest.TestCase):
    def test_barycenter_reduces_two_layer_crossings(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("e1", "a", "d"), edge("e2", "b", "c"), edge("e3", "a", "c")),
        )
        optimized = layout_document(document, LayoutOptions(barycenter_sweeps=4))
        baseline = layout_document(document, LayoutOptions(barycenter_sweeps=0))
        self.assertEqual(baseline.crossings, 1)
        self.assertEqual(optimized.crossings, 0)
        self.assertLess(optimized.crossings, baseline.crossings)

    def test_barycenter_orders_targets_by_predecessors(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("x"), node("y")),
            (edge("1", "a", "y"), edge("2", "b", "x")),
        )
        result = layout_document(document)
        self.assertEqual(result.layers[1], ("y", "x"))
        self.assertEqual(result.crossings, 0)

    def test_crossing_count_with_multiple_edges(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "c"), edge("2", "a", "d"), edge("3", "b", "c")),
        )
        result = layout_document(document)
        self.assertEqual(result.crossings, 0)

    def test_crossings_zero_when_layers_do_not_connect(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("1", "a", "b"), edge("2", "b", "c")),
        )
        self.assertEqual(layout_document(document).crossings, 0)

    def test_duplicate_parallel_edges_do_not_duplicate_layout_work(self) -> None:
        source = EditorNode(
            "a", "action", size=Size(100, 50), outputs=("out", "alt")
        )
        target = EditorNode(
            "b", "action", size=Size(100, 50), inputs=("in", "alt")
        )
        document = make_doc(
            (source, target),
            (
                EditorEdge("1", "a", "b", "out", "in"),
                EditorEdge("2", "a", "b", "alt", "alt"),
            ),
        )
        result = layout_document(document)
        self.assertEqual(result.layers, (("a",), ("b",)))
        self.assertEqual(result.crossings, 0)

    def test_long_edge_does_not_crash_crossing_counter(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("1", "a", "b"), edge("2", "b", "c"), edge("3", "a", "c")),
        )
        result = layout_document(document)
        self.assertEqual(result.layers, (("a",), ("b",), ("c",)))
        self.assertEqual(result.crossings, 0)


class DeterminismAndComponentsTests(unittest.TestCase):
    def test_layout_is_deterministic(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "d"), edge("2", "b", "c")),
        )
        first = layout_document(document)
        second = layout_document(document)
        self.assertEqual(first, second)
        self.assertEqual(first.positions, second.positions)

    def test_barycenter_ties_are_stable(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "c"), edge("2", "a", "d"), edge("3", "b", "c"), edge("4", "b", "d")),
        )
        result = layout_document(document)
        self.assertEqual(result.layers, (("a", "b"), ("c", "d")))
        self.assertEqual(result.crossings, 1)

    def test_disconnected_components_stack_vertically_for_lr(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "b"), edge("2", "c", "d")),
        )
        result = layout_document(
            document, LayoutOptions(layer_gap=20, component_gap=35, margin=5)
        )
        self.assertEqual(result.positions["a"].x, 5.0)
        self.assertEqual(result.positions["c"].x, 5.0)
        self.assertEqual(result.positions["c"].y, 90.0)

    def test_disconnected_components_stack_horizontally_for_tb(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "b"), edge("2", "c", "d")),
        )
        result = layout_document(
            document, LayoutOptions(direction="TB", component_gap=30, margin=5)
        )
        self.assertEqual(result.positions["a"].y, 5.0)
        self.assertEqual(result.positions["c"].x, 135.0)

    def test_isolated_nodes_use_node_gap(self) -> None:
        document = make_doc((node("a"), node("b"), node("c")))
        result = layout_document(document, LayoutOptions(node_gap=7, margin=3))
        self.assertEqual([result.positions[key].y for key in ("a", "b", "c")], [3.0, 60.0, 117.0])
        self.assertEqual({result.positions[key].x for key in ("a", "b", "c")}, {3.0})

    def test_mixed_components_and_isolates_do_not_overlap(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("i1"), node("i2")),
            (edge("1", "a", "b"),),
        )
        result = layout_document(document)
        rects = [
            Rect(result.positions[item].x, result.positions[item].y, 100, 50)
            for item in ("a", "b", "i1", "i2")
        ]
        for index, rect in enumerate(rects):
            for other in rects[index + 1 :]:
                self.assertFalse(rect.intersects(other))

    def test_isolated_nodes_in_tb_flow_horizontally(self) -> None:
        result = layout_document(
            make_doc((node("a"), node("b"))),
            LayoutOptions(direction="TB", node_gap=10, margin=0),
        )
        self.assertEqual(result.positions["a"], Point(0.0, 0.0))
        self.assertEqual(result.positions["b"], Point(110.0, 0.0))

    def test_component_gap_defaults_to_layer_gap(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "b"), edge("2", "c", "d")),
        )
        result = layout_document(document, LayoutOptions(layer_gap=20, margin=0))
        self.assertEqual(result.positions["c"].y, 70.0)


class PinnedAndCycleTests(unittest.TestCase):
    def test_pinned_node_keeps_exact_position(self) -> None:
        document = make_doc(
            (node("a"), node("b", x=300, y=200)),
            (edge("1", "a", "b"),),
        )
        result = layout_document(document, LayoutOptions(pinned={"b"}))
        self.assertEqual(result.positions["b"], Point(300.0, 200.0))
        self.assertNotEqual(result.positions["a"], document.nodes[0].position)

    def test_unpinned_nodes_avoid_pinned_node(self) -> None:
        document = make_doc(
            (node("a"), node("b", x=0, y=0)),
            (edge("1", "a", "b"),),
        )
        result = layout_document(
            document, LayoutOptions(pinned={"b"}, node_gap=10, margin=5)
        )
        a_rect = Rect(result.positions["a"].x, result.positions["a"].y, 100, 50)
        b_rect = Rect(result.positions["b"].x, result.positions["b"].y, 100, 50)
        self.assertFalse(a_rect.intersects(b_rect))

    def test_pinned_keyword_is_merged_with_options(self) -> None:
        document = make_doc(
            (node("a"), node("b", x=50, y=60)),
            (edge("1", "a", "b"),),
        )
        result = layout_document(document, LayoutOptions(pinned={"a"}), pinned={"b"})
        self.assertEqual(result.positions["a"], Point(0.0, 0.0))
        self.assertEqual(result.positions["b"], Point(50.0, 60.0))

    def test_cycle_raises_layout_error_with_nodes(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c")),
            (edge("1", "a", "b"), edge("2", "b", "c"), edge("3", "c", "a")),
        )
        with self.assertRaises(EditorLayoutError) as caught:
            layout_document(document)
        self.assertEqual(caught.exception.cycle_nodes, ("a", "b", "c"))
        self.assertEqual(caught.exception.details["cycle_nodes"], ["a", "b", "c"])
        self.assertEqual(caught.exception.code, "EDITOR_LAYOUT_ERROR")
        self.assertIn("a, b, c", caught.exception.message)

    def test_cycle_detection_excludes_acyclic_tail(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "b"), edge("2", "b", "a"), edge("3", "b", "c"), edge("4", "c", "d")),
        )
        with self.assertRaises(EditorLayoutError) as caught:
            layout_document(document)
        self.assertEqual(caught.exception.cycle_nodes, ("a", "b"))

    def test_multiple_cycles_report_all_cyclic_nodes(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("c"), node("d")),
            (edge("1", "a", "b"), edge("2", "b", "a"), edge("3", "c", "d"), edge("4", "d", "c")),
        )
        with self.assertRaises(EditorLayoutError) as caught:
            layout_document(document)
        self.assertEqual(caught.exception.cycle_nodes, ("a", "b", "c", "d"))


class LayoutResultAndApplyTests(unittest.TestCase):
    def test_result_is_immutable_mapping(self) -> None:
        result = layout_document(make_doc((node("a"),)))
        with self.assertRaises(TypeError):
            result.positions["a"] = Point(1, 1)  # type: ignore[index]

    def test_apply_layout_returns_new_document(self) -> None:
        document = make_doc((node("a"), node("b")), (edge("1", "a", "b"),))
        result = layout_document(document)
        applied = apply_layout(document, result)
        self.assertIsNot(applied, document)
        self.assertEqual(applied.version, document.version + 1)
        self.assertEqual(document.nodes[0].position, Point(0.0, 0.0))
        for original, moved in zip(document.nodes, applied.nodes):
            self.assertEqual(moved.position, result.positions[original.id])

    def test_apply_layout_preserves_edges_and_groups(self) -> None:
        document = make_doc((node("a"), node("b")), (edge("1", "a", "b"),))
        applied = apply_layout(document, layout_document(document))
        self.assertEqual(applied.edges, document.edges)
        self.assertEqual(applied.groups, document.groups)
        self.assertEqual(applied.id, document.id)

    def test_apply_layout_rejects_missing_or_extra_positions(self) -> None:
        document = make_doc((node("a"), node("b")))
        missing = LayoutResult({"a": Point()}, Rect(0, 0, 100, 50), (("a", "b"),), 0)
        extra = LayoutResult({"a": Point(), "b": Point(), "z": Point()}, Rect(0, 0, 100, 50), (("a", "b"),), 0)
        for result in (missing, extra):
            with self.subTest(result=result):
                with self.assertRaises(EditorValidationError):
                    apply_layout(document, result)

    def test_apply_layout_requires_result_type(self) -> None:
        with self.assertRaises(EditorValidationError):
            apply_layout(make_doc((node("a"),)), {"a": Point()})  # type: ignore[arg-type]

    def test_layout_rejects_invalid_document_or_options(self) -> None:
        with self.assertRaises(EditorValidationError):
            layout_document("not-a-document")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            layout_document(make_doc((node("a"),)), {"direction": "TB"})  # type: ignore[arg-type]

    def test_bounds_include_far_pinned_node(self) -> None:
        document = make_doc(
            (node("a"), node("b", x=-100, y=-50)),
            (edge("1", "a", "b"),),
        )
        result = layout_document(document, LayoutOptions(pinned={"b"}, margin=5))
        self.assertEqual(result.bounds.left, -105.0)
        self.assertEqual(result.bounds.top, -55.0)
        self.assertTrue(result.bounds.contains(Rect(-100, -50, 100, 50)))

    def test_long_chain_is_deterministic_and_layered(self) -> None:
        nodes = tuple(node(f"n{i}") for i in range(12))
        edges = tuple(edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(11))
        result = layout_document(make_doc(nodes, edges), LayoutOptions(margin=0))
        self.assertEqual(len(result.layers), 12)
        self.assertEqual(result.crossings, 0)
        self.assertEqual(result.positions["n11"].x, 11 * 180.0)

    def test_two_roots_with_shared_child_reorders_cleanly(self) -> None:
        document = make_doc(
            (node("a"), node("b"), node("x"), node("y"), node("z")),
            (edge("1", "a", "y"), edge("2", "b", "x"), edge("3", "x", "z"), edge("4", "y", "z")),
        )
        result = layout_document(document)
        self.assertEqual(result.crossings, 0)
        self.assertEqual(result.layers[2], ("z",))


if __name__ == "__main__":
    unittest.main()

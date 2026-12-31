"""Tests for minimap projection, viewport mapping, and heatmap density."""

from __future__ import annotations

import math
import unittest

from flowforge.editor import (
    EditorDocument,
    EditorNode,
    EditorValidationError,
    FitTransform,
    Heatmap,
    Minimap,
    MinimapModel,
    MinimapOptions,
    Point,
    Rect,
    Size,
    Viewport,
    build_minimap,
    compute_heatmap,
    fit_bounds,
    fit_transform,
    minimap_bounds,
    minimap_heatmap,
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
    )


def make_doc(
    nodes: tuple[EditorNode, ...], viewport: Viewport | None = None
) -> EditorDocument:
    return EditorDocument(
        "minimap-doc", nodes=nodes, viewport=viewport or Viewport()
    )


class BoundsAndFitTests(unittest.TestCase):
    def test_bounds_empty_document(self) -> None:
        self.assertEqual(minimap_bounds(make_doc(())), Rect())

    def test_bounds_single_node(self) -> None:
        self.assertEqual(
            minimap_bounds(make_doc((node("a", 10, 20, 100, 50),))),
            Rect(10, 20, 100, 50),
        )

    def test_bounds_multiple_and_negative_nodes(self) -> None:
        document = make_doc(
            (node("a", -50, -20, 100, 50), node("b", 100, 60, 40, 30))
        )
        self.assertEqual(minimap_bounds(document), Rect(-50, -20, 190, 110))

    def test_bounds_validates_document(self) -> None:
        with self.assertRaises(EditorValidationError):
            minimap_bounds("doc")  # type: ignore[arg-type]

    def test_fit_wide_bounds(self) -> None:
        fitted = fit_bounds(Rect(0, 0, 400, 100), 200, 120, padding=10)
        self.assertEqual(fitted.scale, 0.45)
        self.assertEqual(fitted.offset, Point(10, 37.5))
        mapped = fitted.world_rect_to_map(Rect(0, 0, 400, 100))
        self.assertAlmostEqual(mapped.x, 10)
        self.assertAlmostEqual(mapped.y, 37.5)
        self.assertAlmostEqual(mapped.width, 180)
        self.assertAlmostEqual(mapped.height, 45)

    def test_fit_tall_bounds(self) -> None:
        fitted = fit_bounds(Rect(0, 0, 100, 400), 200, 120, padding=10)
        self.assertEqual(fitted.scale, 0.25)
        self.assertEqual(fitted.offset, Point(87.5, 10))
        mapped = fitted.world_rect_to_map(Rect(0, 0, 100, 400))
        self.assertEqual((mapped.x, mapped.y, mapped.width, mapped.height), (87.5, 10, 25, 100))

    def test_fit_centers_graph_in_inner_rect(self) -> None:
        fitted = fit_bounds(Rect(10, 20, 20, 10), 100, 100, padding=5)
        mapped = fitted.world_rect_to_map(Rect(10, 20, 20, 10))
        self.assertEqual(mapped.width, 90)
        self.assertEqual(mapped.height, 45)
        self.assertEqual(mapped.x, 5)
        self.assertEqual(mapped.y, 27.5)

    def test_fit_zero_dimension_point_maps_to_center(self) -> None:
        fitted = fit_bounds(Rect(10, 20, 0, 0), 200, 120, padding=10)
        self.assertEqual(fitted.scale, 1.0)
        self.assertEqual(fitted.world_to_map(Point(10, 20)), Point(100, 60))
        self.assertEqual(fitted.map_to_world(Point(100, 60)), Point(10, 20))

    def test_fit_zero_width_with_positive_height(self) -> None:
        fitted = fit_bounds(Rect(5, 0, 0, 100), 200, 120, padding=10)
        self.assertEqual(fitted.scale, 1.0)
        self.assertEqual(fitted.world_to_map(Point(5, 100)).y, 110.0)

    def test_fit_small_graph_upscales_uniformly(self) -> None:
        fitted = fit_bounds(Rect(0, 0, 10, 5), 200, 120, padding=10)
        self.assertEqual(fitted.scale, 18.0)
        self.assertTrue(fitted.world_to_map(Point(5, 2.5)) == Point(100, 60))

    def test_fit_transform_is_inverse(self) -> None:
        fitted = fit_bounds(Rect(-40, 30, 300, 200), 240, 160, padding=12)
        for point in (Point(-40, 30), Point(0, 0), Point(260, 230)):
            with self.subTest(point=point):
                self.assertEqual(fitted.map_to_world(fitted.world_to_map(point)), point)

    def test_fit_transform_rect_inverse(self) -> None:
        fitted = fit_bounds(Rect(-10, -20, 100, 80), 200, 100, padding=10)
        rect = Rect(-5, -10, 50, 20)
        inverse = fitted.map_rect_to_world(fitted.world_rect_to_map(rect))
        self.assertAlmostEqual(inverse.x, rect.x)
        self.assertAlmostEqual(inverse.y, rect.y)
        self.assertAlmostEqual(inverse.width, rect.width)
        self.assertAlmostEqual(inverse.height, rect.height)

    def test_fit_transform_alias(self) -> None:
        self.assertIs(fit_transform, fit_bounds)

    def test_fit_rejects_invalid_dimensions_and_padding(self) -> None:
        bounds = Rect(0, 0, 10, 10)
        for args in ((bounds, 0, 10, 0), (bounds, 10, -1, 0), (bounds, 10, 10, -1), (bounds, 10, 10, 5)):
            with self.subTest(args=args):
                with self.assertRaises(EditorValidationError):
                    fit_bounds(*args)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            fit_bounds("bounds", 10, 10)  # type: ignore[arg-type]

    def test_fit_transform_validates_positional_fields(self) -> None:
        with self.assertRaises(EditorValidationError):
            FitTransform(Rect(), 0, 10, 0, 1, Point())
        with self.assertRaises(EditorValidationError):
            FitTransform("bounds", 10, 10, 0, 1, Point())  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            FitTransform(Rect(), 10, 10, 0, 1, "offset")  # type: ignore[arg-type]


class MinimapModelTests(unittest.TestCase):
    def test_empty_document_minimap_centers_origin(self) -> None:
        minimap = Minimap(make_doc(()), width=200, height=120, padding=8)
        self.assertEqual(minimap.bounds, Rect())
        self.assertEqual(minimap.scale, 1.0)
        self.assertEqual(minimap.world_to_minimap(Point(0, 0)), Point(100, 60))
        self.assertEqual(dict(minimap.node_rects), {})

    def test_minimap_exact_one_to_one_projection(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 100, 50), node("b", 200, 0, 100, 50))
        )
        minimap = Minimap(document, width=300, height=50, padding=0)
        self.assertEqual(minimap.scale, 1.0)
        self.assertEqual(minimap.offset, Point(0, 0))
        self.assertEqual(minimap.node_rects["a"], Rect(0, 0, 100, 50))
        self.assertEqual(minimap.node_rects["b"], Rect(200, 0, 100, 50))

    def test_node_thumbnails_match_fit_transform(self) -> None:
        document = make_doc(
            (node("a", -50, 10, 100, 50), node("b", 150, 110, 80, 40))
        )
        minimap = Minimap(document, width=220, height=140, padding=10)
        for item in document.nodes:
            expected = minimap.fit.world_rect_to_map(
                Rect(item.position.x, item.position.y, item.size.width, item.size.height)
            )
            self.assertEqual(minimap.node_rects[item.id], expected)

    def test_node_rects_mapping_is_read_only(self) -> None:
        minimap = Minimap(make_doc((node("a", 0, 0),)))
        with self.assertRaises(TypeError):
            minimap.node_rects["a"] = Rect()  # type: ignore[index]

    def test_world_click_round_trip(self) -> None:
        document = make_doc(
            (node("a", -100, -40, 300, 180), node("b", 400, 260, 100, 60))
        )
        minimap = Minimap(document, width=320, height=180, padding=12)
        world = Point(123.5, -17.25)
        mapped = minimap.world_to_minimap(world)
        self.assertAlmostEqual(mapped.x, mapped.x, places=7)
        recovered = minimap.minimap_to_world(mapped)
        self.assertAlmostEqual(recovered.x, world.x, places=7)
        self.assertAlmostEqual(recovered.y, world.y, places=7)
        self.assertEqual(minimap.click_to_world(mapped), recovered)

    def test_minimap_to_world_clamps_click(self) -> None:
        document = make_doc((node("a", 0, 0, 300, 150),))
        minimap = Minimap(document, width=300, height=150, padding=0)
        self.assertEqual(minimap.minimap_to_world(Point(-20, -10), clamp=True), Point(0, 0))
        self.assertEqual(minimap.minimap_to_world(Point(400, 200), clamp=True), Point(300, 150))

    def test_viewport_rect_mapping_default_viewport(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 300, 150),),
            viewport=Viewport(pan=Point(0, 0), zoom=1, width=300, height=150),
        )
        minimap = Minimap(document, width=300, height=150, padding=0)
        self.assertEqual(minimap.viewport_rect, Rect(0, 0, 300, 150))

    def test_viewport_rect_mapping_with_pan_and_zoom(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 400, 300),),
            viewport=Viewport(pan=Point(-100, -50), zoom=2, width=300, height=200),
        )
        minimap = Minimap(document, width=200, height=150, padding=0)
        expected_world = document.viewport.visible_rect
        self.assertEqual(expected_world, Rect(50, 25, 150, 100))
        expected = minimap.fit.world_rect_to_map(expected_world)
        self.assertEqual(minimap.viewport_rect, expected)

    def test_map_viewport_for_arbitrary_viewport(self) -> None:
        document = make_doc((node("a", 0, 0, 300, 150),))
        minimap = Minimap(document, width=300, height=150, padding=0)
        viewport = Viewport(pan=Point(0, 0), zoom=1, width=100, height=50)
        self.assertEqual(minimap.map_viewport(viewport), Rect(0, 0, 100, 50))
        with self.assertRaises(EditorValidationError):
            minimap.map_viewport(Rect(0, 0, 10, 10))  # type: ignore[arg-type]

    def test_clipped_viewport_rect(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 100, 100),),
            viewport=Viewport(pan=Point(0, 0), zoom=1, width=200, height=200),
        )
        minimap = Minimap(document, width=100, height=100, padding=0)
        self.assertEqual(minimap.clipped_viewport_rect, Rect(0, 0, 100, 100))

    def test_negative_coordinate_graph_projects_inside_canvas(self) -> None:
        document = make_doc(
            (node("a", -500, -300, 100, 60), node("b", -100, -100, 100, 60))
        )
        minimap = Minimap(document, width=200, height=120, padding=8)
        for rect in minimap.node_rects.values():
            self.assertGreaterEqual(rect.left, 8)
            self.assertGreaterEqual(rect.top, 8)
            self.assertLessEqual(rect.right, 192)
            self.assertLessEqual(rect.bottom, 112)

    def test_minimap_properties_and_alias(self) -> None:
        document = make_doc((node("a", 0, 0, 100, 50),))
        minimap = Minimap(document)
        self.assertEqual(minimap.scale, minimap.fit.scale)
        self.assertEqual(minimap.offset, minimap.fit.offset)
        self.assertEqual(minimap.node_thumbnails, minimap.node_rects)
        self.assertIs(MinimapModel, Minimap)

    def test_minimap_options_and_builders(self) -> None:
        document = make_doc((node("a", 0, 0),))
        options = MinimapOptions(width=240, height=160, padding=10, grid_size=20)
        from_options = Minimap.from_options(document, options)
        built = build_minimap(document, options)
        explicit = build_minimap(document, width=240, height=160, padding=10, grid_size=20)
        self.assertEqual(from_options, built)
        self.assertEqual(built, explicit)

    def test_minimap_options_reject_invalid_values(self) -> None:
        for kwargs in ({"width": 0}, {"height": -1}, {"padding": -1}, {"padding": 60}, {"grid_size": 0}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    MinimapOptions(**kwargs)
        with self.assertRaises(EditorValidationError):
            build_minimap(make_doc(()), "options")  # type: ignore[arg-type]

    def test_minimap_validates_document(self) -> None:
        with self.assertRaises(EditorValidationError):
            Minimap("doc")  # type: ignore[arg-type]

    def test_minimap_to_dict(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 100, 50),),
            viewport=Viewport(pan=Point(0, 0), zoom=1, width=50, height=25),
        )
        payload = Minimap(document, width=200, height=120, padding=8).to_dict()
        self.assertEqual(payload["bounds"], {"x": 0.0, "y": 0.0, "width": 100.0, "height": 50.0})
        self.assertIn("a", payload["node_rects"])  # type: ignore[operator]
        self.assertEqual(payload["viewport_rect"]["width"], 92.0)
        self.assertEqual(payload["scale"], 1.84)


class HeatmapTests(unittest.TestCase):
    def test_heatmap_separated_nodes(self) -> None:
        document = make_doc(
            (node("a", 0, 0, 50, 50), node("b", 100, 0, 50, 50))
        )
        heatmap = compute_heatmap(document, rows=1, cols=3)
        self.assertEqual(heatmap.counts, ((1, 0, 1),))
        self.assertEqual(heatmap.densities, ((1.0, 0.0, 1.0),))
        self.assertEqual(heatmap.max_count, 1)
        self.assertEqual(heatmap.total, 2)
        self.assertEqual(heatmap.peak, (0, 0))

    def test_heatmap_node_spanning_multiple_cells(self) -> None:
        document = make_doc(
            (node("all", 0, 0, 100, 100), node("corner", 50, 50, 50, 50))
        )
        heatmap = compute_heatmap(document, rows=2, cols=2)
        self.assertEqual(heatmap.counts, ((1, 1), (1, 2)))
        self.assertEqual(heatmap.densities, ((0.5, 0.5), (0.5, 1.0)))
        self.assertEqual(heatmap.peak, (1, 1))

    def test_heatmap_rows_and_columns_shape(self) -> None:
        document = make_doc((node("a", 0, 0, 100, 60),))
        heatmap = compute_heatmap(document, rows=3, cols=4)
        self.assertEqual(len(heatmap.counts), 3)
        self.assertTrue(all(len(row) == 4 for row in heatmap.counts))
        self.assertEqual(len(heatmap.densities), 3)
        self.assertTrue(all(len(row) == 4 for row in heatmap.densities))

    def test_heatmap_empty_document_is_zero(self) -> None:
        heatmap = compute_heatmap(make_doc(()), rows=2, cols=3)
        self.assertEqual(heatmap.counts, ((0, 0, 0), (0, 0, 0)))
        self.assertEqual(heatmap.max_count, 0)
        self.assertIsNone(heatmap.peak)
        self.assertEqual(heatmap.total, 0)

    def test_heatmap_zero_size_node_uses_center_cell(self) -> None:
        document = make_doc((node("point", 100, 100, 0, 0),))
        heatmap = compute_heatmap(
            document, rows=2, cols=2, bounds=Rect(0, 0, 200, 200)
        )
        self.assertEqual(heatmap.counts, ((0, 0), (0, 1)))

    def test_heatmap_with_explicit_bounds(self) -> None:
        document = make_doc((node("a", 50, 50, 20, 20),))
        heatmap = compute_heatmap(
            document, rows=2, cols=2, bounds=Rect(0, 0, 100, 100)
        )
        self.assertEqual(heatmap.counts, ((0, 0), (0, 1)))

    def test_heatmap_default_minimap_grid_size(self) -> None:
        document = make_doc((node("a", 0, 0, 100, 60),))
        minimap = Minimap(document, width=200, height=120, grid_size=16)
        heatmap = minimap.heatmap()
        self.assertEqual(heatmap.rows, math.ceil(120 / 16))
        self.assertEqual(heatmap.cols, math.ceil(200 / 16))
        self.assertEqual(heatmap.total, heatmap.rows * heatmap.cols)

    def test_minimap_heatmap_explicit_shape(self) -> None:
        document = make_doc((node("a", 0, 0, 100, 60),))
        heatmap = Minimap(document).heatmap(rows=2, cols=3)
        self.assertEqual((heatmap.rows, heatmap.cols), (2, 3))

    def test_heatmap_alias_and_determinism(self) -> None:
        document = make_doc((node("a", 0, 0), node("b", 50, 30)))
        self.assertIs(minimap_heatmap, compute_heatmap)
        self.assertEqual(compute_heatmap(document), compute_heatmap(document))

    def test_heatmap_grid_size_and_sequence_access(self) -> None:
        document = make_doc((node("a", 0, 0, 100, 60),))
        heatmap = compute_heatmap(document, grid_size=50)
        self.assertEqual((heatmap.rows, heatmap.cols), (2, 2))
        self.assertEqual(heatmap[0], heatmap.counts[0])

    def test_heatmap_to_dict(self) -> None:
        heatmap = compute_heatmap(
            make_doc((node("a", 0, 0, 10, 10),)),
            rows=1,
            cols=2,
            bounds=Rect(0, 0, 20, 10),
        )
        self.assertEqual(
            heatmap.to_dict(),
            {
                "rows": 1,
                "cols": 2,
                "counts": [[1, 0]],
                "densities": [[1.0, 0.0]],
                "max_count": 1,
                "total": 1,
            },
        )

    def test_heatmap_rejects_invalid_grid_and_document(self) -> None:
        document = make_doc((node("a", 0, 0),))
        for kwargs in ({"rows": 0}, {"cols": -1}, {"rows": True}, {"cols": 1.5}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EditorValidationError):
                    compute_heatmap(document, **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            compute_heatmap("doc")  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            compute_heatmap(document, bounds="bounds")  # type: ignore[arg-type]

    def test_heatmap_direct_validation(self) -> None:
        valid_counts = ((1,),)
        valid_densities = ((1.0,),)
        with self.assertRaises(EditorValidationError):
            Heatmap(0, 1, (), (), 0)
        with self.assertRaises(EditorValidationError):
            Heatmap(2, 1, valid_counts, valid_densities, 1)
        with self.assertRaises(EditorValidationError):
            Heatmap(1, 2, valid_counts, valid_densities, 1)
        with self.assertRaises(EditorValidationError):
            Heatmap(1, 1, valid_counts, ((1.0, 2.0),), 1)

    def test_heatmap_cell_boundary_does_not_bleed(self) -> None:
        document = make_doc((node("a", 0, 0, 50, 100),))
        heatmap = compute_heatmap(
            document, rows=1, cols=2, bounds=Rect(0, 0, 100, 100)
        )
        self.assertEqual(heatmap.counts, ((1, 0),))

    def test_heatmap_partial_overlap_counts_both_cells(self) -> None:
        document = make_doc((node("a", 40, 0, 20, 100),))
        heatmap = compute_heatmap(document, rows=1, cols=2)
        self.assertEqual(heatmap.counts, ((1, 1),))


if __name__ == "__main__":
    unittest.main()

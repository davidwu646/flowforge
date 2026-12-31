"""Tests for editor geometry primitives, viewport transforms, and snapping."""

from __future__ import annotations

import math
import unittest
from dataclasses import FrozenInstanceError

from flowforge.editor import (
    EditorSerializationError,
    EditorValidationError,
    Point,
    Rect,
    Size,
    Viewport,
    snap,
)


class PointTests(unittest.TestCase):
    def test_defaults(self) -> None:
        point = Point()
        self.assertEqual((point.x, point.y), (0.0, 0.0))

    def test_accepts_ints_and_coerces_to_float(self) -> None:
        point = Point(3, -4)
        self.assertEqual(point, Point(3.0, -4.0))
        self.assertIsInstance(point.x, float)

    def test_rejects_nonfinite_and_non_numeric_values(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf"), True, "1", None):
            with self.subTest(value=value):
                with self.assertRaises(EditorValidationError):
                    Point(value, 0)  # type: ignore[arg-type]

    def test_is_immutable(self) -> None:
        point = Point(1, 2)
        with self.assertRaises(FrozenInstanceError):
            point.x = 9  # type: ignore[misc]

    def test_translate_and_distance(self) -> None:
        point = Point(3, 4)
        self.assertEqual(point.translate(2, -1), Point(5, 3))
        self.assertEqual(point.distance_to(Point(0, 0)), 5.0)
        with self.assertRaises(EditorValidationError):
            point.translate(float("nan"), 0)

    def test_distance_rejects_non_point(self) -> None:
        with self.assertRaises(EditorValidationError):
            Point().distance_to((1, 2))  # type: ignore[arg-type]

    def test_to_dict_and_from_dict_roundtrip(self) -> None:
        point = Point(1.5, -2.25)
        payload = point.to_dict()
        self.assertEqual(payload, {"x": 1.5, "y": -2.25})
        self.assertEqual(Point.from_dict(payload), point)

    def test_from_dict_ignores_unknown_fields(self) -> None:
        self.assertEqual(Point.from_dict({"x": 1, "y": 2, "extra": True}), Point(1, 2))

    def test_from_dict_reports_precise_path(self) -> None:
        with self.assertRaises(EditorSerializationError) as caught:
            Point.from_dict({"x": "bad", "y": 2}, path="nodes[1].position")
        self.assertEqual(caught.exception.path, "nodes[1].position.x")
        with self.assertRaises(EditorSerializationError) as missing:
            Point.from_dict({"x": 1}, path="point")
        self.assertEqual(missing.exception.path, "point.y")


class SizeTests(unittest.TestCase):
    def test_defaults_and_area(self) -> None:
        size = Size()
        self.assertEqual((size.width, size.height), (0.0, 0.0))
        self.assertEqual(size.area, 0.0)
        self.assertEqual(Size(10, 4).area, 40.0)

    def test_accepts_zero_dimensions(self) -> None:
        self.assertEqual(Size(0, 0), Size(0.0, 0.0))

    def test_rejects_negative_dimensions(self) -> None:
        for args in ((-1, 10), (10, -1)):
            with self.subTest(args=args):
                with self.assertRaises(EditorValidationError):
                    Size(*args)

    def test_rejects_nonfinite_and_non_numeric_values(self) -> None:
        for value in (float("nan"), float("inf"), True, "10"):
            with self.subTest(value=value):
                with self.assertRaises(EditorValidationError):
                    Size(value, 1)  # type: ignore[arg-type]

    def test_is_immutable(self) -> None:
        size = Size(10, 20)
        with self.assertRaises(FrozenInstanceError):
            size.width = 1  # type: ignore[misc]

    def test_to_dict_and_from_dict(self) -> None:
        size = Size(120, 48)
        self.assertEqual(size.to_dict(), {"width": 120.0, "height": 48.0})
        self.assertEqual(Size.from_dict({"width": 120, "height": 48, "x": 1}), size)
        with self.assertRaises(EditorSerializationError) as caught:
            Size.from_dict({"width": -1, "height": 2}, path="nodes[0].size")
        self.assertEqual(caught.exception.path, "nodes[0].size.width")


class RectTests(unittest.TestCase):
    def test_bounds_origin_size_center_area(self) -> None:
        rect = Rect(10, 20, 100, 50)
        self.assertEqual((rect.left, rect.top, rect.right, rect.bottom), (10, 20, 110, 70))
        self.assertEqual(rect.origin, Point(10, 20))
        self.assertEqual(rect.size, Size(100, 50))
        self.assertEqual(rect.center, Point(60, 45))
        self.assertEqual(rect.area, 5000.0)
        self.assertFalse(rect.is_empty)

    def test_zero_size_is_empty(self) -> None:
        self.assertTrue(Rect(1, 2, 0, 10).is_empty)
        self.assertTrue(Rect(1, 2, 10, 0).is_empty)
        self.assertEqual(Rect(0, 0, 0, 0).area, 0.0)

    def test_contains_point_including_edges(self) -> None:
        rect = Rect(0, 0, 10, 10)
        for point in (Point(0, 0), Point(5, 5), Point(10, 10), Point(0, 10), Point(10, 0)):
            with self.subTest(point=point):
                self.assertTrue(rect.contains(point))

    def test_contains_point_outside(self) -> None:
        rect = Rect(0, 0, 10, 10)
        self.assertFalse(rect.contains(Point(-0.1, 5)))
        self.assertFalse(rect.contains(Point(10.1, 5)))

    def test_contains_rect_full_and_partial(self) -> None:
        outer = Rect(0, 0, 100, 100)
        self.assertTrue(outer.contains(Rect(10, 10, 20, 20)))
        self.assertTrue(outer.contains(Rect(0, 0, 100, 100)))
        self.assertFalse(outer.contains(Rect(90, 90, 20, 20)))
        self.assertFalse(outer.contains(Rect(-1, 0, 5, 5)))

    def test_contains_rejects_invalid_type(self) -> None:
        with self.assertRaises(EditorValidationError):
            Rect().contains((0, 0))  # type: ignore[arg-type]

    def test_intersects_overlapping_and_disjoint(self) -> None:
        rect = Rect(0, 0, 10, 10)
        self.assertTrue(rect.intersects(Rect(5, 5, 10, 10)))
        self.assertTrue(rect.intersects(Rect(-5, -5, 10, 10)))
        self.assertFalse(rect.intersects(Rect(20, 20, 5, 5)))
        self.assertFalse(rect.intersects(Rect(-10, 0, 5, 5)))

    def test_intersects_touching_edges_is_false(self) -> None:
        rect = Rect(0, 0, 10, 10)
        self.assertFalse(rect.intersects(Rect(10, 0, 10, 10)))
        self.assertFalse(rect.intersects(Rect(0, 10, 10, 10)))

    def test_intersects_rejects_invalid_type(self) -> None:
        with self.assertRaises(EditorValidationError):
            Rect().intersects(Point())  # type: ignore[arg-type]

    def test_union(self) -> None:
        merged = Rect(0, 0, 10, 10).union(Rect(20, 5, 10, 20))
        self.assertEqual(merged, Rect(0, 0, 30, 25))
        self.assertEqual(Rect(0, 0, 0, 0).union(Rect(2, 3, 4, 5)), Rect(0, 0, 6, 8))

    def test_intersection_and_disjoint_none(self) -> None:
        self.assertEqual(Rect(0, 0, 10, 10).intersection(Rect(5, 5, 10, 10)), Rect(5, 5, 5, 5))
        self.assertIsNone(Rect(0, 0, 10, 10).intersection(Rect(20, 20, 5, 5)))

    def test_expand_uniform(self) -> None:
        self.assertEqual(Rect(10, 20, 30, 40).expand(5), Rect(5, 15, 40, 50))

    def test_expand_axes(self) -> None:
        self.assertEqual(Rect(10, 20, 30, 40).expand(5, 2), Rect(5, 18, 40, 44))

    def test_expand_shrink_and_negative_result_raises(self) -> None:
        self.assertEqual(Rect(10, 20, 30, 40).expand(-5), Rect(15, 25, 20, 30))
        with self.assertRaises(EditorValidationError):
            Rect(10, 20, 30, 40).expand(-16)

    def test_translate(self) -> None:
        self.assertEqual(Rect(1, 2, 3, 4).translate(10, -5), Rect(11, -3, 3, 4))
        with self.assertRaises(EditorValidationError):
            Rect().translate(float("inf"), 0)

    def test_rejects_negative_dimensions(self) -> None:
        with self.assertRaises(EditorValidationError):
            Rect(0, 0, -1, 1)
        with self.assertRaises(EditorValidationError):
            Rect(0, 0, 1, -1)

    def test_rejects_nonfinite_coordinates(self) -> None:
        for values in ((math.nan, 0, 1, 1), (0, math.inf, 1, 1), (0, 0, math.nan, 1)):
            with self.subTest(values=values):
                with self.assertRaises(EditorValidationError):
                    Rect(*values)

    def test_is_immutable(self) -> None:
        rect = Rect(0, 0, 10, 10)
        with self.assertRaises(FrozenInstanceError):
            rect.x = 5  # type: ignore[misc]

    def test_to_dict_roundtrip(self) -> None:
        rect = Rect(1, 2, 3, 4)
        self.assertEqual(rect.to_dict(), {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0})
        self.assertEqual(Rect.from_dict({**rect.to_dict(), "ignored": 1}), rect)

    def test_from_dict_error_path(self) -> None:
        with self.assertRaises(EditorSerializationError) as caught:
            Rect.from_dict({"x": 0, "y": 0, "width": "wide", "height": 1}, path="bounds")
        self.assertEqual(caught.exception.path, "bounds.width")


class ViewportTests(unittest.TestCase):
    def test_defaults(self) -> None:
        viewport = Viewport()
        self.assertEqual(viewport.pan, Point(0, 0))
        self.assertEqual(viewport.zoom, 1.0)
        self.assertEqual(viewport.size, Size(0, 0))

    def test_coerces_pan_sequence_and_mapping(self) -> None:
        self.assertEqual(Viewport(pan=(10, 20)).pan, Point(10, 20))
        self.assertEqual(Viewport(pan={"x": 5, "y": 6}).pan, Point(5, 6))  # type: ignore[arg-type]
        with self.assertRaises(EditorValidationError):
            Viewport(pan=(1,))  # type: ignore[arg-type]

    def test_rejects_invalid_zoom(self) -> None:
        for zoom in (0, -1, float("nan"), float("inf"), True, "2"):
            with self.subTest(zoom=zoom):
                with self.assertRaises(EditorValidationError):
                    Viewport(zoom=zoom)  # type: ignore[arg-type]

    def test_rejects_invalid_dimensions_and_pan(self) -> None:
        with self.assertRaises(EditorValidationError):
            Viewport(width=-1)
        with self.assertRaises(EditorValidationError):
            Viewport(height=float("nan"))
        with self.assertRaises(EditorValidationError):
            Viewport(pan={"x": 1})  # type: ignore[arg-type]

    def test_is_immutable(self) -> None:
        viewport = Viewport()
        with self.assertRaises(FrozenInstanceError):
            viewport.zoom = 2  # type: ignore[misc]

    def test_world_to_screen(self) -> None:
        viewport = Viewport(pan=Point(10, 20), zoom=2.0)
        self.assertEqual(viewport.world_to_screen(Point(3, 4)), Point(16, 28))

    def test_screen_to_world(self) -> None:
        viewport = Viewport(pan=Point(10, 20), zoom=2.0)
        self.assertEqual(viewport.screen_to_world(Point(16, 28)), Point(3, 4))

    def test_coordinate_roundtrip(self) -> None:
        viewport = Viewport(pan=Point(-35.5, 12.25), zoom=1.25, width=800, height=600)
        for point in (Point(0, 0), Point(123.5, -77.25), Point(-500, 900)):
            with self.subTest(point=point):
                self.assertEqual(viewport.screen_to_world(viewport.world_to_screen(point)), point)
                self.assertEqual(viewport.world_to_screen(viewport.screen_to_world(point)), point)

    def test_zoom_at_preserves_anchor_and_scales(self) -> None:
        viewport = Viewport(pan=Point(20, 10), zoom=2.0, width=800, height=600)
        anchor = Point(100, 80)
        world_anchor = viewport.screen_to_world(anchor)
        zoomed = viewport.zoom_at(anchor, 1.5)
        self.assertEqual(zoomed.zoom, 3.0)
        self.assertEqual(zoomed.screen_to_world(anchor), world_anchor)
        self.assertEqual(zoomed.world_to_screen(world_anchor), anchor)
        self.assertEqual((zoomed.width, zoomed.height), (800.0, 600.0))

    def test_zoom_at_repeated_preserves_anchor(self) -> None:
        viewport = Viewport(pan=Point(-12, 7), zoom=1.5, width=1024, height=768)
        anchor = Point(321, 234)
        world_anchor = viewport.screen_to_world(anchor)
        current = viewport
        for factor in (1.4, 0.8, 2.0, 0.5):
            current = current.zoom_at(anchor, factor)
            self.assertAlmostEqual(current.screen_to_world(anchor).x, world_anchor.x, places=9)
            self.assertAlmostEqual(current.screen_to_world(anchor).y, world_anchor.y, places=9)

    def test_set_zoom_at_absolute(self) -> None:
        viewport = Viewport(pan=Point(20, 10), zoom=2.0, width=800, height=600)
        anchor = Point(100, 80)
        world_anchor = viewport.screen_to_world(anchor)
        zoomed = viewport.set_zoom_at(anchor, 4.0)
        self.assertEqual(zoomed.zoom, 4.0)
        self.assertEqual(zoomed.screen_to_world(anchor), world_anchor)

    def test_zoom_at_rejects_invalid_factor(self) -> None:
        viewport = Viewport()
        for factor in (0, -1, float("nan"), float("inf")):
            with self.subTest(factor=factor):
                with self.assertRaises(EditorValidationError):
                    viewport.zoom_at(Point(10, 10), factor)

    def test_visible_rect(self) -> None:
        viewport = Viewport(pan=Point(100, 50), zoom=2.0, width=800, height=600)
        self.assertEqual(viewport.visible_rect, Rect(-50, -25, 400, 300))

    def test_screen_rect_and_size(self) -> None:
        viewport = Viewport(width=800, height=600)
        self.assertEqual(viewport.screen_rect, Rect(0, 0, 800, 600))
        self.assertEqual(viewport.size, Size(800, 600))

    def test_pan_by_and_with_pan(self) -> None:
        viewport = Viewport(pan=Point(10, 20), zoom=2.0, width=800, height=600)
        self.assertEqual(viewport.pan_by(5, -10), Viewport(pan=Point(15, 10), zoom=2.0, width=800, height=600))
        self.assertEqual(viewport.with_pan(Point(1, 2)).pan, Point(1, 2))
        with self.assertRaises(EditorValidationError):
            viewport.pan_by(float("nan"), 0)

    def test_to_dict_roundtrip(self) -> None:
        viewport = Viewport(pan=Point(10, 20), zoom=2.0, width=800, height=600)
        payload = viewport.to_dict()
        self.assertEqual(Viewport.from_dict(payload), viewport)

    def test_from_dict_defaults_and_error_path(self) -> None:
        self.assertEqual(Viewport.from_dict({}), Viewport())
        with self.assertRaises(EditorSerializationError) as caught:
            Viewport.from_dict({"pan": {"x": 1, "y": 2}, "zoom": "big"}, path="viewport")
        self.assertEqual(caught.exception.path, "viewport.zoom")


class SnapTests(unittest.TestCase):
    def test_snap_positive_integer_grid(self) -> None:
        self.assertEqual(snap(12.4, 5), 10.0)
        self.assertEqual(snap(12.6, 5), 15.0)

    def test_snap_fractional_grid_exact(self) -> None:
        self.assertEqual(snap(0.26, 0.1), 0.3)
        self.assertEqual(snap(0.24, 0.1), 0.2)

    def test_snap_negative_values(self) -> None:
        self.assertEqual(snap(-12.4, 5), -10.0)
        self.assertEqual(snap(-12.6, 5), -15.0)

    def test_snap_half_away_from_zero(self) -> None:
        self.assertEqual(snap(2.5, 1), 3.0)
        self.assertEqual(snap(-2.5, 1), -3.0)
        self.assertEqual(snap(25, 10), 30.0)

    def test_snap_zero_is_positive_zero(self) -> None:
        result = snap(-0.01, 1)
        self.assertEqual(result, 0.0)
        self.assertFalse(math.copysign(1.0, result) < 0)

    def test_snap_rejects_invalid_grid(self) -> None:
        for grid in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(grid=grid):
                with self.assertRaises(EditorValidationError):
                    snap(1, grid)  # type: ignore[arg-type]

    def test_snap_rejects_invalid_value(self) -> None:
        for value in (float("nan"), float("inf"), "1"):
            with self.subTest(value=value):
                with self.assertRaises(EditorValidationError):
                    snap(value, 1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

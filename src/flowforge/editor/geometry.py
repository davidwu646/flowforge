"""Immutable 2D geometry primitives, viewport transforms, and grid snapping."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ._core import (
    MISSING,
    coerce_finite_float,
    coerce_non_negative_float,
    coerce_positive_float,
    join_path,
    parse_finite_number,
)
from .errors import EditorSerializationError, EditorValidationError


def coerce_point(value: object, *, field: str = "point", model: str = "Point") -> Point:
    """Normalize a Point, mapping, or two-item sequence into a Point."""

    if isinstance(value, Point):
        return value
    if isinstance(value, Mapping):
        if "x" not in value or "y" not in value:
            raise EditorValidationError(
                f"{model}.{field} must define x and y",
                details={"field": field, "model": model},
            )
        x, y = value["x"], value["y"]
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        x, y = value
    else:
        raise EditorValidationError(
            f"{model}.{field} must be a Point, mapping, or (x, y) pair",
            details={
                "field": field,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    try:
        return Point(x, y)
    except EditorValidationError as exc:
        raise EditorValidationError(
            f"{model}.{field} is invalid: {exc.message}",
            details={"field": field, "model": model, "cause": dict(exc.details)},
        ) from exc


def coerce_size(value: object, *, field: str = "size", model: str = "Size") -> Size:
    """Normalize a Size, mapping, or two-item sequence into a Size."""

    if isinstance(value, Size):
        return value
    if isinstance(value, Mapping):
        if "width" not in value or "height" not in value:
            raise EditorValidationError(
                f"{model}.{field} must define width and height",
                details={"field": field, "model": model},
            )
        width, height = value["width"], value["height"]
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        width, height = value
    else:
        raise EditorValidationError(
            f"{model}.{field} must be a Size, mapping, or (width, height) pair",
            details={
                "field": field,
                "model": model,
                "value_type": type(value).__name__,
            },
        )
    try:
        return Size(width, height)
    except EditorValidationError as exc:
        raise EditorValidationError(
            f"{model}.{field} is invalid: {exc.message}",
            details={"field": field, "model": model, "cause": dict(exc.details)},
        ) from exc


def _require_type(value: object, expected: type, *, operation: str) -> None:
    if not isinstance(value, expected):
        raise EditorValidationError(
            f"{operation} expects {expected.__name__}, got {type(value).__name__}",
            details={
                "field": operation,
                "value_type": type(value).__name__,
            },
        )


@dataclass(frozen=True, slots=True)
class Point:
    """A point in screen or world coordinates."""

    x: float = 0.0
    y: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", coerce_finite_float(self.x, field="x", model="Point"))
        object.__setattr__(self, "y", coerce_finite_float(self.y, field="y", model="Point"))

    def translate(self, dx: float, dy: float) -> Point:
        """Return a new point offset by finite (dx, dy)."""

        return Point(
            self.x + coerce_finite_float(dx, field="dx", model="Point.translate"),
            self.y + coerce_finite_float(dy, field="dy", model="Point.translate"),
        )

    def distance_to(self, other: Point) -> float:
        """Return the Euclidean distance to another point."""

        _require_type(other, Point, operation="Point.distance_to")
        return math.hypot(self.x - other.x, self.y - other.y)

    def to_dict(self) -> dict[str, float]:
        """Serialize the point to JSON-compatible primitives."""

        return {"x": self.x, "y": self.y}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: str = "point") -> Point:
        """Deserialize a point from a mapping, ignoring unknown fields."""

        if not isinstance(data, Mapping):
            raise EditorSerializationError("expected a mapping", path=path)
        x = parse_finite_number(data.get("x", MISSING), path=join_path(path, "x"))
        y = parse_finite_number(data.get("y", MISSING), path=join_path(path, "y"))
        return cls(x=x, y=y)


@dataclass(frozen=True, slots=True)
class Size:
    """A non-negative width/height pair."""

    width: float = 0.0
    height: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "width",
            coerce_non_negative_float(self.width, field="width", model="Size"),
        )
        object.__setattr__(
            self,
            "height",
            coerce_non_negative_float(self.height, field="height", model="Size"),
        )

    @property
    def area(self) -> float:
        """Return width multiplied by height."""

        return self.width * self.height

    def to_dict(self) -> dict[str, float]:
        """Serialize the size to JSON-compatible primitives."""

        return {"width": self.width, "height": self.height}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: str = "size") -> Size:
        """Deserialize a size from a mapping, ignoring unknown fields."""

        if not isinstance(data, Mapping):
            raise EditorSerializationError("expected a mapping", path=path)
        width = parse_finite_number(
            data.get("width", MISSING),
            path=join_path(path, "width"),
            non_negative=True,
        )
        height = parse_finite_number(
            data.get("height", MISSING),
            path=join_path(path, "height"),
            non_negative=True,
        )
        return cls(width=width, height=height)


@dataclass(frozen=True, slots=True)
class Rect:
    """An axis-aligned rectangle in a y-down coordinate system."""

    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", coerce_finite_float(self.x, field="x", model="Rect"))
        object.__setattr__(self, "y", coerce_finite_float(self.y, field="y", model="Rect"))
        object.__setattr__(
            self,
            "width",
            coerce_non_negative_float(self.width, field="width", model="Rect"),
        )
        object.__setattr__(
            self,
            "height",
            coerce_non_negative_float(self.height, field="height", model="Rect"),
        )

    @property
    def left(self) -> float:
        """Return the minimum x coordinate."""

        return self.x

    @property
    def top(self) -> float:
        """Return the minimum y coordinate."""

        return self.y

    @property
    def right(self) -> float:
        """Return the maximum x coordinate."""

        return self.x + self.width

    @property
    def bottom(self) -> float:
        """Return the maximum y coordinate."""

        return self.y + self.height

    @property
    def origin(self) -> Point:
        """Return the top-left corner as a Point."""

        return Point(self.x, self.y)

    @property
    def size(self) -> Size:
        """Return the rectangle dimensions as a Size."""

        return Size(self.width, self.height)

    @property
    def center(self) -> Point:
        """Return the geometric center of the rectangle."""

        return Point(self.x + self.width / 2.0, self.y + self.height / 2.0)

    @property
    def area(self) -> float:
        """Return the rectangle area."""

        return self.width * self.height

    @property
    def is_empty(self) -> bool:
        """Return whether the rectangle has zero width or height."""

        return self.width == 0.0 or self.height == 0.0

    def contains(self, other: Point | Rect) -> bool:
        """Return whether this rectangle contains a point or another rectangle."""

        if isinstance(other, Point):
            return (
                self.left <= other.x <= self.right
                and self.top <= other.y <= self.bottom
            )
        if isinstance(other, Rect):
            return (
                self.left <= other.left
                and other.right <= self.right
                and self.top <= other.top
                and other.bottom <= self.bottom
            )
        raise EditorValidationError(
            "Rect.contains expects a Point or Rect",
            details={"field": "other", "value_type": type(other).__name__},
        )

    def intersects(self, other: Rect) -> bool:
        """Return whether two rectangles overlap with positive area."""

        _require_type(other, Rect, operation="Rect.intersects")
        return (
            self.left < other.right
            and other.left < self.right
            and self.top < other.bottom
            and other.top < self.bottom
        )

    def union(self, other: Rect) -> Rect:
        """Return the smallest rectangle containing both rectangles."""

        _require_type(other, Rect, operation="Rect.union")
        left = min(self.left, other.left)
        top = min(self.top, other.top)
        right = max(self.right, other.right)
        bottom = max(self.bottom, other.bottom)
        return Rect(left, top, right - left, bottom - top)

    def intersection(self, other: Rect) -> Rect | None:
        """Return the overlapping rectangle, or None when disjoint."""

        _require_type(other, Rect, operation="Rect.intersection")
        if not self.intersects(other):
            return None
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        return Rect(left, top, right - left, bottom - top)

    def expand(self, horizontal: float, vertical: float | None = None) -> Rect:
        """Grow or shrink all sides by horizontal and vertical margins."""

        h_margin = coerce_finite_float(
            horizontal, field="horizontal", model="Rect.expand"
        )
        v_margin = (
            h_margin
            if vertical is None
            else coerce_finite_float(vertical, field="vertical", model="Rect.expand")
        )
        return Rect(
            self.x - h_margin,
            self.y - v_margin,
            self.width + 2.0 * h_margin,
            self.height + 2.0 * v_margin,
        )

    def translate(self, dx: float, dy: float) -> Rect:
        """Return a translated copy of this rectangle."""

        delta_x = coerce_finite_float(dx, field="dx", model="Rect.translate")
        delta_y = coerce_finite_float(dy, field="dy", model="Rect.translate")
        return Rect(self.x + delta_x, self.y + delta_y, self.width, self.height)

    def to_dict(self) -> dict[str, float]:
        """Serialize the rectangle to JSON-compatible primitives."""

        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: str = "rect") -> Rect:
        """Deserialize a rectangle from a mapping, ignoring unknown fields."""

        if not isinstance(data, Mapping):
            raise EditorSerializationError("expected a mapping", path=path)
        x = parse_finite_number(data.get("x", MISSING), path=join_path(path, "x"))
        y = parse_finite_number(data.get("y", MISSING), path=join_path(path, "y"))
        width = parse_finite_number(
            data.get("width", MISSING),
            path=join_path(path, "width"),
            non_negative=True,
        )
        height = parse_finite_number(
            data.get("height", MISSING),
            path=join_path(path, "height"),
            non_negative=True,
        )
        return cls(x=x, y=y, width=width, height=height)


@dataclass(frozen=True, slots=True)
class Viewport:
    """Immutable pan/zoom camera using screen = world * zoom + pan."""

    pan: Point = field(default_factory=Point)
    zoom: float = 1.0
    width: float = 0.0
    height: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "pan", coerce_point(self.pan, field="pan", model="Viewport")
        )
        object.__setattr__(
            self,
            "zoom",
            coerce_positive_float(self.zoom, field="zoom", model="Viewport"),
        )
        object.__setattr__(
            self,
            "width",
            coerce_non_negative_float(self.width, field="width", model="Viewport"),
        )
        object.__setattr__(
            self,
            "height",
            coerce_non_negative_float(self.height, field="height", model="Viewport"),
        )

    @property
    def size(self) -> Size:
        """Return the viewport dimensions as a Size."""

        return Size(self.width, self.height)

    @property
    def screen_rect(self) -> Rect:
        """Return the viewport rectangle in screen coordinates."""

        return Rect(0.0, 0.0, self.width, self.height)

    def world_to_screen(self, point: Point) -> Point:
        """Transform a world-space point into screen coordinates."""

        world = coerce_point(point, field="point", model="Viewport.world_to_screen")
        return Point(
            world.x * self.zoom + self.pan.x,
            world.y * self.zoom + self.pan.y,
        )

    def screen_to_world(self, point: Point) -> Point:
        """Transform a screen-space point into world coordinates."""

        screen = coerce_point(point, field="point", model="Viewport.screen_to_world")
        return Point(
            (screen.x - self.pan.x) / self.zoom,
            (screen.y - self.pan.y) / self.zoom,
        )

    def pan_by(self, dx: float, dy: float) -> Viewport:
        """Return a viewport whose world origin moves by screen pixels."""

        delta_x = coerce_finite_float(dx, field="dx", model="Viewport.pan_by")
        delta_y = coerce_finite_float(dy, field="dy", model="Viewport.pan_by")
        return Viewport(
            pan=Point(self.pan.x + delta_x, self.pan.y + delta_y),
            zoom=self.zoom,
            width=self.width,
            height=self.height,
        )

    def with_pan(self, pan: Point) -> Viewport:
        """Return a viewport with an absolute pan offset."""

        return Viewport(pan=pan, zoom=self.zoom, width=self.width, height=self.height)

    def zoom_at(self, anchor: Point, factor: float) -> Viewport:
        """Zoom multiplicatively while keeping the screen anchor fixed."""

        scale = coerce_positive_float(factor, field="factor", model="Viewport.zoom_at")
        new_zoom = coerce_positive_float(
            self.zoom * scale, field="zoom", model="Viewport.zoom_at"
        )
        return self.set_zoom_at(anchor, new_zoom)

    def set_zoom_at(self, anchor: Point, zoom: float) -> Viewport:
        """Set an absolute zoom while keeping the screen anchor fixed."""

        fixed_anchor = coerce_point(
            anchor, field="anchor", model="Viewport.set_zoom_at"
        )
        new_zoom = coerce_positive_float(zoom, field="zoom", model="Viewport")
        world_anchor = self.screen_to_world(fixed_anchor)
        new_pan = Point(
            fixed_anchor.x - world_anchor.x * new_zoom,
            fixed_anchor.y - world_anchor.y * new_zoom,
        )
        return Viewport(
            pan=new_pan,
            zoom=new_zoom,
            width=self.width,
            height=self.height,
        )

    @property
    def visible_rect(self) -> Rect:
        """Return the world-space rectangle currently visible on screen."""

        top_left = self.screen_to_world(Point(0.0, 0.0))
        return Rect(
            top_left.x,
            top_left.y,
            self.width / self.zoom,
            self.height / self.zoom,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the viewport to JSON-compatible primitives."""

        return {
            "pan": self.pan.to_dict(),
            "zoom": self.zoom,
            "width": self.width,
            "height": self.height,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: str = "viewport") -> Viewport:
        """Deserialize a viewport, filling missing optional fields with defaults."""

        if not isinstance(data, Mapping):
            raise EditorSerializationError("expected a mapping", path=path)
        raw_pan = data.get("pan", MISSING)
        pan = Point() if raw_pan is MISSING else Point.from_dict(
            raw_pan, path=join_path(path, "pan")
        )
        zoom = (
            1.0
            if "zoom" not in data
            else parse_finite_number(
                data["zoom"], path=join_path(path, "zoom"), positive=True
            )
        )
        width = (
            0.0
            if "width" not in data
            else parse_finite_number(
                data["width"], path=join_path(path, "width"), non_negative=True
            )
        )
        height = (
            0.0
            if "height" not in data
            else parse_finite_number(
                data["height"], path=join_path(path, "height"), non_negative=True
            )
        )
        return cls(pan=pan, zoom=zoom, width=width, height=height)


def snap(value: float, grid: float) -> float:
    """Snap a finite value to the nearest multiple of a positive grid size.

    Ties are rounded half away from zero and decimal grid arithmetic is used to
    avoid binary floating-point artifacts such as 0.30000000000000004.
    """

    numeric = coerce_finite_float(value, field="value", model="snap")
    step = coerce_positive_float(grid, field="grid", model="snap")
    quotient = Decimal(str(numeric)) / Decimal(str(step))
    rounded = quotient.to_integral_value(rounding=ROUND_HALF_UP)
    result = float(rounded * Decimal(str(step)))
    if not math.isfinite(result):
        raise EditorValidationError(
            "snap result must be finite",
            details={"field": "value", "reason": "non_finite_result"},
        )
    return 0.0 if result == 0.0 else result


__all__ = [
    "Point",
    "Rect",
    "Size",
    "Viewport",
    "coerce_point",
    "coerce_size",
    "snap",
]

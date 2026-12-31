"""Minimap projection, viewport mapping, thumbnails, and density heatmaps."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ._core import (
    coerce_non_negative_float,
    coerce_positive_float,
)
from .document import EditorDocument, EditorNode
from .errors import EditorValidationError
from .geometry import Point, Rect, Viewport, coerce_point

DEFAULT_MINIMAP_WIDTH = 200.0
DEFAULT_MINIMAP_HEIGHT = 120.0
DEFAULT_MINIMAP_PADDING = 8.0
DEFAULT_HEATMAP_GRID_SIZE = 16.0


def _node_rect(node: EditorNode) -> Rect:
    return Rect(node.position.x, node.position.y, node.size.width, node.size.height)


def minimap_bounds(document: EditorDocument) -> Rect:
    """Return the tight world-space union of all node rectangles."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "minimap_bounds expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    if not document.nodes:
        return Rect()
    bounds = _node_rect(document.nodes[0])
    for node in document.nodes[1:]:
        bounds = bounds.union(_node_rect(node))
    return bounds


@dataclass(frozen=True, slots=True)
class FitTransform:
    """Uniform world-to-minimap scale and translation."""

    bounds: Rect
    width: float
    height: float
    padding: float
    scale: float
    offset: Point

    def __post_init__(self) -> None:
        if not isinstance(self.bounds, Rect):
            raise EditorValidationError(
                "FitTransform.bounds must be a Rect",
                details={"field": "bounds", "value_type": type(self.bounds).__name__},
            )
        object.__setattr__(
            self,
            "width",
            coerce_positive_float(self.width, field="width", model="FitTransform"),
        )
        object.__setattr__(
            self,
            "height",
            coerce_positive_float(self.height, field="height", model="FitTransform"),
        )
        object.__setattr__(
            self,
            "padding",
            coerce_non_negative_float(
                self.padding, field="padding", model="FitTransform"
            ),
        )
        object.__setattr__(
            self,
            "scale",
            coerce_positive_float(self.scale, field="scale", model="FitTransform"),
        )
        object.__setattr__(
            self,
            "offset",
            coerce_point(self.offset, field="offset", model="FitTransform"),
        )

    def world_to_map(self, point: Point) -> Point:
        """Project one world point into minimap coordinates."""

        world = coerce_point(point, field="point", model="FitTransform")
        return Point(
            world.x * self.scale + self.offset.x,
            world.y * self.scale + self.offset.y,
        )

    def map_to_world(self, point: Point) -> Point:
        """Invert a minimap coordinate back into world coordinates."""

        mapped = coerce_point(point, field="point", model="FitTransform")
        return Point(
            (mapped.x - self.offset.x) / self.scale,
            (mapped.y - self.offset.y) / self.scale,
        )

    def world_rect_to_map(self, rect: Rect) -> Rect:
        """Project a world rectangle into minimap coordinates."""

        if not isinstance(rect, Rect):
            raise EditorValidationError(
                "world_rect_to_map expects a Rect",
                details={"field": "rect", "value_type": type(rect).__name__},
            )
        top_left = self.world_to_map(Point(rect.left, rect.top))
        return Rect(
            top_left.x,
            top_left.y,
            rect.width * self.scale,
            rect.height * self.scale,
        )

    def map_rect_to_world(self, rect: Rect) -> Rect:
        """Invert a minimap rectangle back into world coordinates."""

        if not isinstance(rect, Rect):
            raise EditorValidationError(
                "map_rect_to_world expects a Rect",
                details={"field": "rect", "value_type": type(rect).__name__},
            )
        top_left = self.map_to_world(Point(rect.left, rect.top))
        return Rect(
            top_left.x,
            top_left.y,
            rect.width / self.scale,
            rect.height / self.scale,
        )


def fit_bounds(
    bounds: Rect,
    width: float,
    height: float,
    padding: float = 0.0,
) -> FitTransform:
    """Compute a uniform transform that centers and fits bounds in a canvas."""

    if not isinstance(bounds, Rect):
        raise EditorValidationError(
            "fit_bounds expects a Rect",
            details={"field": "bounds", "value_type": type(bounds).__name__},
        )
    canvas_width = coerce_positive_float(width, field="width", model="fit_bounds")
    canvas_height = coerce_positive_float(height, field="height", model="fit_bounds")
    inner_padding = coerce_non_negative_float(
        padding, field="padding", model="fit_bounds"
    )
    inner_width = canvas_width - 2.0 * inner_padding
    inner_height = canvas_height - 2.0 * inner_padding
    if inner_width <= 0.0 or inner_height <= 0.0:
        raise EditorValidationError(
            "minimap padding leaves no drawable area",
            details={
                "field": "padding",
                "padding": inner_padding,
                "width": canvas_width,
                "height": canvas_height,
            },
        )
    scale_candidates: list[float] = []
    if bounds.width > 0.0:
        scale_candidates.append(inner_width / bounds.width)
    if bounds.height > 0.0:
        scale_candidates.append(inner_height / bounds.height)
    scale = min(scale_candidates) if scale_candidates else 1.0
    offset = Point(
        inner_padding
        + (inner_width - bounds.width * scale) / 2.0
        - bounds.left * scale,
        inner_padding
        + (inner_height - bounds.height * scale) / 2.0
        - bounds.top * scale,
    )
    return FitTransform(
        bounds=bounds,
        width=canvas_width,
        height=canvas_height,
        padding=inner_padding,
        scale=scale,
        offset=offset,
    )


fit_transform = fit_bounds


@dataclass(frozen=True, slots=True)
class MinimapOptions:
    """Canvas and density-grid options for a minimap model."""

    width: float = DEFAULT_MINIMAP_WIDTH
    height: float = DEFAULT_MINIMAP_HEIGHT
    padding: float = DEFAULT_MINIMAP_PADDING
    grid_size: float = DEFAULT_HEATMAP_GRID_SIZE

    def __post_init__(self) -> None:
        width = coerce_positive_float(self.width, field="width", model="MinimapOptions")
        height = coerce_positive_float(self.height, field="height", model="MinimapOptions")
        padding = coerce_non_negative_float(
            self.padding, field="padding", model="MinimapOptions"
        )
        if width - 2.0 * padding <= 0.0 or height - 2.0 * padding <= 0.0:
            raise EditorValidationError(
                "minimap padding leaves no drawable area",
                details={"field": "padding", "padding": padding},
            )
        grid_size = coerce_positive_float(
            self.grid_size, field="grid_size", model="MinimapOptions"
        )
        object.__setattr__(self, "width", width)
        object.__setattr__(self, "height", height)
        object.__setattr__(self, "padding", padding)
        object.__setattr__(self, "grid_size", grid_size)


@dataclass(frozen=True, slots=True)
class Heatmap:
    """Row-major node density counts and normalized intensities."""

    rows: int
    cols: int
    counts: tuple[tuple[int, ...], ...]
    densities: tuple[tuple[float, ...], ...]
    max_count: int

    def __post_init__(self) -> None:
        for field_name in ("rows", "cols"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise EditorValidationError(
                    f"Heatmap.{field_name} must be a positive integer",
                    details={"field": field_name, "value": value},
                )
        normalized_counts: list[tuple[int, ...]] = []
        if len(self.counts) != self.rows:
            raise EditorValidationError("Heatmap.counts row count does not match rows")
        for row in self.counts:
            if len(row) != self.cols:
                raise EditorValidationError("Heatmap.counts column count does not match cols")
            normalized_counts.append(tuple(int(value) for value in row))
        object.__setattr__(self, "counts", tuple(normalized_counts))
        if len(self.densities) != self.rows or any(
            len(row) != self.cols for row in self.densities
        ):
            raise EditorValidationError("Heatmap.densities shape does not match grid")
        object.__setattr__(
            self,
            "densities",
            tuple(tuple(float(value) for value in row) for row in self.densities),
        )

    @property
    def total(self) -> int:
        """Return the sum of all cell occupancy counts."""

        return sum(sum(row) for row in self.counts)

    @property
    def peak(self) -> tuple[int, int] | None:
        """Return the first (row, column) reaching max_count, or None when empty."""

        if self.max_count <= 0:
            return None
        for row_index, row in enumerate(self.counts):
            for col_index, value in enumerate(row):
                if value == self.max_count:
                    return row_index, col_index
        return None

    @property
    def grid(self) -> tuple[tuple[int, ...], ...]:
        """Alias for the row-major occupancy grid."""

        return self.counts

    @property
    def normalized(self) -> tuple[tuple[float, ...], ...]:
        """Alias for normalized cell densities."""

        return self.densities

    def __getitem__(self, index: int) -> tuple[int, ...]:
        return self.counts[index]

    def to_dict(self) -> dict[str, object]:
        """Serialize row-major counts and densities."""

        return {
            "rows": self.rows,
            "cols": self.cols,
            "counts": [list(row) for row in self.counts],
            "densities": [list(row) for row in self.densities],
            "max_count": self.max_count,
            "total": self.total,
        }


def compute_heatmap(
    document: EditorDocument,
    *,
    rows: int | None = None,
    cols: int | None = None,
    bounds: Rect | None = None,
    grid_size: float | None = None,
) -> Heatmap:
    """Count node rectangle occupancy per grid cell over the document bounds."""

    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            "compute_heatmap expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    region = minimap_bounds(document) if bounds is None else bounds
    if not isinstance(region, Rect):
        raise EditorValidationError(
            "heatmap bounds must be a Rect",
            details={"field": "bounds", "value_type": type(region).__name__},
        )
    cell_size = (
        None
        if grid_size is None
        else coerce_positive_float(grid_size, field="grid_size", model="compute_heatmap")
    )
    resolved_rows = (
        max(1, int(math.ceil(region.height / cell_size)))
        if rows is None and cell_size is not None
        else (4 if rows is None else rows)
    )
    resolved_cols = (
        max(1, int(math.ceil(region.width / cell_size)))
        if cols is None and cell_size is not None
        else (6 if cols is None else cols)
    )
    for field_name, value in (("rows", resolved_rows), ("cols", resolved_cols)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise EditorValidationError(
                f"heatmap {field_name} must be a positive integer",
                details={"field": field_name, "value": value},
            )
    rows, cols = resolved_rows, resolved_cols
    counts = [[0 for _ in range(cols)] for _ in range(rows)]
    cell_width = region.width / cols
    cell_height = region.height / rows

    def index_for(value: float, origin: float, cell_size: float, limit: int) -> int:
        if cell_size <= 0.0:
            return 0
        raw = int(math.floor((value - origin) / cell_size))
        return max(0, min(limit - 1, raw))

    for node in document.nodes:
        rect = _node_rect(node)
        if region.width <= 0.0 or region.height <= 0.0 or rect.width <= 0.0 or rect.height <= 0.0:
            center = rect.center
            row = index_for(center.y, region.top, cell_height, rows)
            col = index_for(center.x, region.left, cell_width, cols)
            counts[row][col] += 1
            continue
        col_start = index_for(rect.left, region.left, cell_width, cols)
        col_last = int(math.ceil((rect.right - region.left) / cell_width - 1e-12)) - 1
        row_start = index_for(rect.top, region.top, cell_height, rows)
        row_last = int(math.ceil((rect.bottom - region.top) / cell_height - 1e-12)) - 1
        col_end = max(0, min(cols - 1, col_last))
        row_end = max(0, min(rows - 1, row_last))
        for row in range(row_start, row_end + 1):
            for col in range(col_start, col_end + 1):
                counts[row][col] += 1

    max_count = max((value for row in counts for value in row), default=0)
    densities = tuple(
        tuple(
            (value / max_count if max_count > 0 else 0.0) for value in row
        )
        for row in counts
    )
    return Heatmap(
        rows=rows,
        cols=cols,
        counts=tuple(tuple(row) for row in counts),
        densities=densities,
        max_count=max_count,
    )


@dataclass(frozen=True, slots=True)
class Minimap:
    """Fitted minimap projection for an immutable editor document."""

    document: EditorDocument
    width: float = DEFAULT_MINIMAP_WIDTH
    height: float = DEFAULT_MINIMAP_HEIGHT
    padding: float = DEFAULT_MINIMAP_PADDING
    grid_size: float = DEFAULT_HEATMAP_GRID_SIZE
    bounds: Rect = field(init=False)
    fit: FitTransform = field(init=False)
    node_rects: Mapping[str, Rect] = field(init=False)
    viewport_rect: Rect = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.document, EditorDocument):
            raise EditorValidationError(
                "Minimap expects an EditorDocument",
                details={"field": "document", "value_type": type(self.document).__name__},
            )
        options = MinimapOptions(
            width=self.width,
            height=self.height,
            padding=self.padding,
            grid_size=self.grid_size,
        )
        object.__setattr__(self, "width", options.width)
        object.__setattr__(self, "height", options.height)
        object.__setattr__(self, "padding", options.padding)
        object.__setattr__(self, "grid_size", options.grid_size)
        bounds = minimap_bounds(self.document)
        fitted = fit_bounds(bounds, options.width, options.height, options.padding)
        object.__setattr__(self, "bounds", bounds)
        object.__setattr__(self, "fit", fitted)
        thumbnails = {
            node.id: fitted.world_rect_to_map(_node_rect(node))
            for node in self.document.nodes
        }
        object.__setattr__(self, "node_rects", MappingProxyType(thumbnails))
        object.__setattr__(
            self,
            "viewport_rect",
            fitted.world_rect_to_map(self.document.viewport.visible_rect),
        )

    @classmethod
    def from_options(
        cls, document: EditorDocument, options: MinimapOptions
    ) -> Minimap:
        """Build a minimap using a validated options object."""

        if not isinstance(options, MinimapOptions):
            raise EditorValidationError(
                "Minimap.from_options expects MinimapOptions",
                details={"field": "options", "value_type": type(options).__name__},
            )
        return cls(
            document,
            width=options.width,
            height=options.height,
            padding=options.padding,
            grid_size=options.grid_size,
        )

    @classmethod
    def from_document(
        cls,
        document: EditorDocument,
        *,
        width: float = DEFAULT_MINIMAP_WIDTH,
        height: float = DEFAULT_MINIMAP_HEIGHT,
        padding: float = DEFAULT_MINIMAP_PADDING,
        grid_size: float = DEFAULT_HEATMAP_GRID_SIZE,
    ) -> Minimap:
        """Build a minimap directly from a document."""

        return cls(
            document,
            width=width,
            height=height,
            padding=padding,
            grid_size=grid_size,
        )

    @property
    def scale(self) -> float:
        """Return the uniform fit scale."""

        return self.fit.scale

    @property
    def fit_scale(self) -> float:
        """Alias for the fitted minimap scale."""

        return self.fit.scale

    @property
    def full_bounds(self) -> Rect:
        """Alias for the full graph world bounds."""

        return self.bounds

    @property
    def offset(self) -> Point:
        """Return the minimap-space offset of the world origin."""

        return self.fit.offset

    @property
    def node_thumbnails(self) -> Mapping[str, Rect]:
        """Alias for node ID to minimap thumbnail rectangle mapping."""

        return self.node_rects

    def world_to_minimap(self, point: Point) -> Point:
        """Project a world coordinate onto the minimap."""

        return self.fit.world_to_map(point)

    def world_to_map(self, point: Point) -> Point:
        """Alias for projecting a world point."""

        return self.world_to_minimap(point)

    def minimap_to_world(self, point: Point, *, clamp: bool = False) -> Point:
        """Convert a minimap click coordinate back into world coordinates."""

        mapped = coerce_point(point, field="point", model="Minimap")
        if clamp:
            mapped = Point(
                min(max(mapped.x, 0.0), self.width),
                min(max(mapped.y, 0.0), self.height),
            )
        return self.fit.map_to_world(mapped)

    def map_to_world(self, point: Point, *, clamp: bool = False) -> Point:
        """Alias for converting a minimap coordinate into world space."""

        return self.minimap_to_world(point, clamp=clamp)

    def click_to_world(self, point: Point, *, clamp: bool = False) -> Point:
        """Alias for converting a minimap click into world space."""

        return self.minimap_to_world(point, clamp=clamp)

    def map_viewport(self, viewport: Viewport) -> Rect:
        """Project an arbitrary viewport's visible world rectangle."""

        if not isinstance(viewport, Viewport):
            raise EditorValidationError(
                "map_viewport expects a Viewport",
                details={"field": "viewport", "value_type": type(viewport).__name__},
            )
        return self.fit.world_rect_to_map(viewport.visible_rect)

    @property
    def clipped_viewport_rect(self) -> Rect:
        """Return viewport_rect clipped to the minimap screen bounds."""

        screen = Rect(0.0, 0.0, self.width, self.height)
        clipped = screen.intersection(self.viewport_rect)
        return clipped if clipped is not None else Rect()

    def heatmap(
        self, *, rows: int | None = None, cols: int | None = None
    ) -> Heatmap:
        """Compute density counts using screen-derived grid dimensions by default."""

        resolved_rows = (
            max(1, int(math.ceil(self.height / self.grid_size)))
            if rows is None
            else rows
        )
        resolved_cols = (
            max(1, int(math.ceil(self.width / self.grid_size)))
            if cols is None
            else cols
        )
        return compute_heatmap(
            self.document, rows=resolved_rows, cols=resolved_cols, bounds=self.bounds
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize the minimap view model to finite JSON-compatible values."""

        return {
            "bounds": self.bounds.to_dict(),
            "width": self.width,
            "height": self.height,
            "padding": self.padding,
            "scale": self.scale,
            "offset": self.offset.to_dict(),
            "node_rects": {
                node_id: rect.to_dict() for node_id, rect in self.node_rects.items()
            },
            "viewport_rect": self.viewport_rect.to_dict(),
        }


MinimapModel = Minimap


def build_minimap(
    document: EditorDocument,
    options: MinimapOptions | None = None,
    *,
    width: float = DEFAULT_MINIMAP_WIDTH,
    height: float = DEFAULT_MINIMAP_HEIGHT,
    padding: float = DEFAULT_MINIMAP_PADDING,
    grid_size: float = DEFAULT_HEATMAP_GRID_SIZE,
) -> Minimap:
    """Construct a minimap from a document and either options or explicit sizes."""

    if options is not None:
        if not isinstance(options, MinimapOptions):
            raise EditorValidationError(
                "build_minimap options must be MinimapOptions",
                details={"field": "options", "value_type": type(options).__name__},
            )
        return Minimap.from_options(document, options)
    return Minimap(
        document,
        width=width,
        height=height,
        padding=padding,
        grid_size=grid_size,
    )


minimap_heatmap = compute_heatmap
heatmap = compute_heatmap


__all__ = [
    "DEFAULT_HEATMAP_GRID_SIZE",
    "DEFAULT_MINIMAP_HEIGHT",
    "DEFAULT_MINIMAP_PADDING",
    "DEFAULT_MINIMAP_WIDTH",
    "FitTransform",
    "Heatmap",
    "Minimap",
    "MinimapModel",
    "MinimapOptions",
    "build_minimap",
    "compute_heatmap",
    "fit_bounds",
    "fit_transform",
    "heatmap",
    "minimap_bounds",
    "minimap_heatmap",
]

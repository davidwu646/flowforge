"""Hit testing, marquee selection, alignment, and distribution helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum

from ._core import require_non_empty_string
from .document import EditorDocument, EditorNode
from .errors import EditorNotFoundError, EditorValidationError
from .geometry import Point, Rect


class SelectionMode(StrEnum):
    """Marquee selection inclusion strategy."""

    INTERSECT = "intersect"
    CONTAIN = "contain"


def _validate_document(document: object, operation: str) -> EditorDocument:
    if not isinstance(document, EditorDocument):
        raise EditorValidationError(
            f"{operation} expects an EditorDocument",
            details={"field": "document", "value_type": type(document).__name__},
        )
    return document


def node_rect(node: EditorNode) -> Rect:
    """Return the document-space rectangle occupied by a node."""

    if not isinstance(node, EditorNode):
        raise EditorValidationError(
            "node_rect expects an EditorNode",
            details={"field": "node", "value_type": type(node).__name__},
        )
    return Rect(node.position.x, node.position.y, node.size.width, node.size.height)


def _normalize_selection_mode(mode: SelectionMode | str) -> SelectionMode:
    if isinstance(mode, SelectionMode):
        return mode
    if not isinstance(mode, str):
        raise EditorValidationError(
            "Selection mode must be 'intersect' or 'contain'",
            details={"field": "mode", "value_type": type(mode).__name__},
        )
    aliases = {
        "intersect": SelectionMode.INTERSECT,
        "intersects": SelectionMode.INTERSECT,
        "intersection": SelectionMode.INTERSECT,
        "intersections": SelectionMode.INTERSECT,
        "any": SelectionMode.INTERSECT,
        "contain": SelectionMode.CONTAIN,
        "contains": SelectionMode.CONTAIN,
        "contained": SelectionMode.CONTAIN,
        "inside": SelectionMode.CONTAIN,
    }
    normalized = aliases.get(mode.strip().lower())
    if normalized is None:
        raise EditorValidationError(
            f"Unsupported selection mode {mode!r}",
            details={"field": "mode", "value": mode, "allowed": ["intersect", "contain"]},
        )
    return normalized


def hit_test_nodes(document: EditorDocument, point: Point) -> tuple[EditorNode, ...]:
    """Return all nodes under a point in top-to-bottom stacking order."""

    document = _validate_document(document, "hit_test_nodes")
    if not isinstance(point, Point):
        raise EditorValidationError(
            "hit_test_nodes expects a Point",
            details={"field": "point", "value_type": type(point).__name__},
        )
    return tuple(
        node for node in reversed(document.nodes) if node_rect(node).contains(point)
    )


def hit_test(
    document: EditorDocument,
    target: Point | Rect,
    *,
    mode: SelectionMode | str = SelectionMode.INTERSECT,
    return_ids: bool = False,
) -> EditorNode | tuple[EditorNode, ...] | str | tuple[str, ...] | None:
    """Hit-test a point for topmost selection or a rectangle for marquee selection."""

    document = _validate_document(document, "hit_test")
    if not isinstance(return_ids, bool):
        raise EditorValidationError(
            "return_ids must be a boolean",
            details={"field": "return_ids", "value_type": type(return_ids).__name__},
        )
    if isinstance(target, Point):
        matches = hit_test_nodes(document, target)
        topmost = matches[0] if matches else None
        if return_ids:
            return None if topmost is None else topmost.id
        return topmost
    if not isinstance(target, Rect):
        raise EditorValidationError(
            "hit_test expects a Point or Rect",
            details={"field": "target", "value_type": type(target).__name__},
        )
    selection_mode = _normalize_selection_mode(mode)
    matched: list[EditorNode] = []
    for node in document.nodes:
        rect = node_rect(node)
        selected = (
            target.contains(rect)
            if selection_mode is SelectionMode.CONTAIN
            else target.intersects(rect)
        )
        if selected:
            matched.append(node)
    if return_ids:
        return tuple(node.id for node in matched)
    return tuple(matched)


def marquee_select(
    document: EditorDocument, rect: Rect, *, mode: SelectionMode | str = SelectionMode.INTERSECT
) -> tuple[EditorNode, ...]:
    """Return nodes selected by a marquee rectangle."""

    result = hit_test(document, rect, mode=mode)
    assert isinstance(result, tuple)
    return result


def _resolve_nodes(
    document: EditorDocument, node_ids: Iterable[str] | str, operation: str
) -> list[EditorNode]:
    if isinstance(node_ids, str):
        identifiers = [node_ids]
    elif isinstance(node_ids, (bytes, bytearray, Mapping)):
        raise EditorValidationError(
            f"{operation} node_ids must be an iterable of node IDs",
            details={"field": "node_ids", "value_type": type(node_ids).__name__},
        )
    else:
        try:
            identifiers = list(node_ids)
        except TypeError as exc:
            raise EditorValidationError(
                f"{operation} node_ids must be an iterable of node IDs",
                details={"field": "node_ids", "value_type": type(node_ids).__name__},
            ) from exc
    normalized: list[str] = []
    seen: set[str] = set()
    for identifier in identifiers:
        value = require_non_empty_string(
            identifier, field="node_ids", model=operation
        )
        if value not in seen:
            seen.add(value)
            normalized.append(value)
    by_id = {node.id: node for node in document.nodes}
    resolved: list[EditorNode] = []
    for identifier in normalized:
        node = by_id.get(identifier)
        if node is None:
            raise EditorNotFoundError("node", identifier, operation=operation)
        resolved.append(node)
    return resolved


def _normalize_axis(value: object, *, field: str = "axis") -> str:
    if not isinstance(value, str):
        raise EditorValidationError(
            f"{field} must be horizontal or vertical",
            details={"field": field, "value_type": type(value).__name__},
        )
    normalized = value.strip().lower()
    if normalized in {"horizontal", "h", "x"}:
        return "horizontal"
    if normalized in {"vertical", "v", "y"}:
        return "vertical"
    raise EditorValidationError(
        f"Unsupported axis {value!r}",
        details={"field": field, "value": value, "allowed": ["horizontal", "vertical"]},
    )


def _normalize_align(mode: object, axis: object | None) -> tuple[str, str | None]:
    if not isinstance(mode, str):
        raise EditorValidationError(
            "align mode must be a string",
            details={"field": "mode", "value_type": type(mode).__name__},
        )
    normalized_axis = None if axis is None else _normalize_axis(axis)
    value = mode.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "left": ("left", "horizontal"),
        "right": ("right", "horizontal"),
        "top": ("top", "vertical"),
        "bottom": ("bottom", "vertical"),
        "hcenter": ("hcenter", "horizontal"),
        "h_center": ("hcenter", "horizontal"),
        "horizontal_center": ("hcenter", "horizontal"),
        "center_horizontal": ("hcenter", "horizontal"),
        "center_x": ("hcenter", "horizontal"),
        "middle_x": ("hcenter", "horizontal"),
        "vcenter": ("vcenter", "vertical"),
        "v_center": ("vcenter", "vertical"),
        "vertical_center": ("vcenter", "vertical"),
        "center_vertical": ("vcenter", "vertical"),
        "center_y": ("vcenter", "vertical"),
        "middle_y": ("vcenter", "vertical"),
    }
    if value in aliases:
        result, result_axis = aliases[value]
    elif value in {"start", "end"}:
        result_axis = normalized_axis or "horizontal"
        result = (
            ("left" if value == "start" else "right")
            if result_axis == "horizontal"
            else ("top" if value == "start" else "bottom")
        )
    elif value in {"center", "centre", "middle"}:
        result_axis = normalized_axis or (
            "vertical" if value == "middle" else "horizontal"
        )
        result = "hcenter" if result_axis == "horizontal" else "vcenter"
    else:
        raise EditorValidationError(
            f"Unsupported alignment mode {mode!r}",
            details={"field": "mode", "value": mode},
        )
    if normalized_axis is not None and normalized_axis != result_axis:
        raise EditorValidationError(
            f"Alignment mode {mode!r} does not match axis {axis!r}",
            details={"field": "axis", "value": axis, "mode": mode},
        )
    return result, normalized_axis


def align_nodes(
    document: EditorDocument,
    node_ids: Iterable[str] | str,
    mode: str | None = None,
    *,
    alignment: str | None = None,
    axis: str | None = None,
) -> dict[str, Point]:
    """Align selected nodes to their shared bounding box and return new positions."""

    document = _validate_document(document, "align_nodes")
    nodes = _resolve_nodes(document, node_ids, "align_nodes")
    if mode is not None and alignment is not None:
        raise EditorValidationError("Specify only one of mode and alignment")
    selected_mode = mode if mode is not None else (alignment or "left")
    normalized_alignment, _ = _normalize_align(selected_mode, axis)
    if not nodes:
        return {}
    rects = [node_rect(node) for node in nodes]
    bounds = rects[0]
    for rect in rects[1:]:
        bounds = bounds.union(rect)
    positions: dict[str, Point] = {}
    for node, rect in zip(nodes, rects):
        x, y = node.position.x, node.position.y
        if normalized_alignment == "left":
            x = bounds.left
        elif normalized_alignment == "hcenter":
            x = bounds.center.x - node.size.width / 2.0
        elif normalized_alignment == "right":
            x = bounds.right - node.size.width
        elif normalized_alignment == "top":
            y = bounds.top
        elif normalized_alignment == "vcenter":
            y = bounds.center.y - node.size.height / 2.0
        elif normalized_alignment == "bottom":
            y = bounds.bottom - node.size.height
        positions[node.id] = Point(x, y)
    return positions


def distribute_nodes(
    document: EditorDocument,
    node_ids: Iterable[str] | str,
    axis: str | None = None,
    *,
    orientation: str | None = None,
    spacing: str = "center",
) -> dict[str, Point]:
    """Distribute selected nodes at equal intervals and return new positions."""

    document = _validate_document(document, "distribute_nodes")
    nodes = _resolve_nodes(document, node_ids, "distribute_nodes")
    supplied = [value for value in (axis, orientation) if value is not None]
    if len(supplied) > 1:
        raise EditorValidationError("Specify only one of axis and orientation")
    normalized_axis = _normalize_axis(supplied[0] if supplied else "horizontal")
    if not isinstance(spacing, str):
        raise EditorValidationError(
            "spacing must be 'center' or 'gap'",
            details={"field": "spacing", "value_type": type(spacing).__name__},
        )
    spacing_mode = spacing.strip().lower()
    if spacing_mode in {"centre", "centers", "centres"}:
        spacing_mode = "center"
    if spacing_mode in {"gaps", "equal_gap", "edge", "edges"}:
        spacing_mode = "gap"
    if spacing_mode not in {"center", "gap"}:
        raise EditorValidationError(
            f"Unsupported distribution spacing {spacing!r}",
            details={"field": "spacing", "value": spacing, "allowed": ["center", "gap"]},
        )
    if not nodes:
        return {}
    original_order = {node.id: index for index, node in enumerate(nodes)}
    ordered = sorted(
        nodes,
        key=lambda node: (
            node.position.x + node.size.width / 2.0
            if normalized_axis == "horizontal"
            else node.position.y + node.size.height / 2.0,
            node.position.x if normalized_axis == "horizontal" else node.position.y,
            original_order[node.id],
        ),
    )
    positions = {node.id: node.position for node in nodes}
    if len(ordered) < 3:
        return positions

    if normalized_axis == "horizontal":
        centers = [node.position.x + node.size.width / 2.0 for node in ordered]
        sizes = [node.size.width for node in ordered]
    else:
        centers = [node.position.y + node.size.height / 2.0 for node in ordered]
        sizes = [node.size.height for node in ordered]

    if spacing_mode == "center":
        step = (centers[-1] - centers[0]) / (len(ordered) - 1)
        for index, node in enumerate(ordered):
            center = centers[0] + step * index
            if normalized_axis == "horizontal":
                positions[node.id] = Point(center - node.size.width / 2.0, node.position.y)
            else:
                positions[node.id] = Point(node.position.x, center - node.size.height / 2.0)
        return positions

    first_start = centers[0] - sizes[0] / 2.0
    last_end = centers[-1] + sizes[-1] / 2.0
    gap = (last_end - first_start - sum(sizes)) / (len(ordered) - 1)
    cursor = first_start
    for node, size in zip(ordered, sizes):
        if normalized_axis == "horizontal":
            positions[node.id] = Point(cursor, node.position.y)
        else:
            positions[node.id] = Point(node.position.x, cursor)
        cursor += size + gap
    return positions


box_select = marquee_select


def marquee_select_ids(
    document: EditorDocument,
    rect: Rect,
    *,
    mode: SelectionMode | str = SelectionMode.INTERSECT,
) -> tuple[str, ...]:
    """Return node IDs selected by a marquee rectangle."""

    return hit_test(document, rect, mode=mode, return_ids=True)  # type: ignore[return-value]


def hit_test_ids(
    document: EditorDocument,
    target: Point | Rect,
    *,
    mode: SelectionMode | str = SelectionMode.INTERSECT,
) -> str | tuple[str, ...] | None:
    """Hit-test a point or rectangle and return node IDs only."""

    return hit_test(document, target, mode=mode, return_ids=True)  # type: ignore[return-value]


__all__ = [
    "SelectionMode",
    "align_nodes",
    "box_select",
    "distribute_nodes",
    "hit_test",
    "hit_test_ids",
    "hit_test_nodes",
    "marquee_select",
    "marquee_select_ids",
    "node_rect",
]

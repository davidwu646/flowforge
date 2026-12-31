"""Build, lay out, lint, and compile a compact editor workflow."""

from __future__ import annotations

import json
from typing import Any

from flowforge.editor import (
    EditorDocument,
    EditorEdge,
    EditorNode,
    EditorPort,
    LayoutOptions,
    apply_layout,
    compile_document,
    has_errors,
    layout,
    lint,
)


def _point_dict(point: Any) -> dict[str, float]:
    return {"x": point.x, "y": point.y}


def _rect_dict(rect: Any) -> dict[str, float]:
    return {
        "x": rect.x,
        "y": rect.y,
        "width": rect.width,
        "height": rect.height,
    }


def _severity_value(severity: Any) -> str:
    return str(getattr(severity, "value", severity))


def build_document() -> EditorDocument:
    input_port = EditorPort("in")
    output_port = EditorPort("out")
    document = EditorDocument(
        id="editor-example",
        name="Three Node Editor Workflow",
        nodes=(
            EditorNode(
                "fetch",
                "manual_trigger",
                "Fetch Orders",
                config={"source": "orders-api"},
                outputs=(output_port,),
            ),
            EditorNode(
                "transform",
                "transform",
                "Normalize Orders",
                config={"mapping": {"total": "amount"}},
                inputs=(input_port,),
                outputs=(output_port,),
            ),
            EditorNode(
                "publish",
                "webhook",
                "Publish Summary",
                config={"url": "https://example.test/orders"},
                inputs=(input_port,),
            ),
        ),
        edges=(
            EditorEdge("fetch-to-transform", "fetch", "transform"),
            EditorEdge("transform-to-publish", "transform", "publish"),
        ),
    )
    return document


def main() -> dict[str, Any]:
    document = build_document()
    options = LayoutOptions(direction="LR", layer_gap=100.0, node_gap=40.0, margin=20.0)
    layout_result = layout(document, options)
    laid_out_document = apply_layout(document, layout_result)
    diagnostics = lint(laid_out_document)
    compile_result = compile_document(laid_out_document)
    compiled = compile_result.workflow

    return {
        "document": {
            "id": laid_out_document.id,
            "name": laid_out_document.name,
            "version": laid_out_document.version,
            "node_count": len(laid_out_document.nodes),
            "edge_count": len(laid_out_document.edges),
        },
        "layout": {
            "direction": options.direction,
            "positions": {
                node_id: _point_dict(point)
                for node_id, point in layout_result.positions.items()
            },
            "bounds": _rect_dict(layout_result.bounds),
            "layers": [list(layer) for layer in layout_result.layers],
            "crossings": layout_result.crossings,
        },
        "lint": {
            "has_errors": has_errors(diagnostics),
            "count": len(diagnostics),
            "error_count": sum(
                1 for item in diagnostics if _severity_value(item.severity) == "error"
            ),
            "codes": [item.code for item in diagnostics],
            "findings": [
                {
                    "code": item.code,
                    "severity": _severity_value(item.severity),
                    "message": item.message,
                    "node_id": item.node_id,
                    "edge_id": item.edge_id,
                }
                for item in diagnostics
            ],
        },
        "compile": {
            "ok": compile_result.ok,
            "order": list(compiled.order) if compiled is not None else [],
            "entry_nodes": list(compiled.entry_nodes) if compiled is not None else [],
            "exit_nodes": list(compiled.exit_nodes) if compiled is not None else [],
            "source_hash": compiled.source_hash if compiled is not None else None,
            "diagnostic_count": len(compile_result.diagnostics),
        },
    }


if __name__ == "__main__":
    print(json.dumps(main(), indent=2, sort_keys=True))

"""Execute a three-node workflow with the FlowForge runtime."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from flowforge.runtime import CompiledWorkflow, Edge, NodeContext, NodeExecutor, NodeSpec


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def fetch(ctx: NodeContext) -> dict[str, Any]:
    return {"items": [2, 4, 6]}


def transform(ctx: NodeContext) -> dict[str, Any]:
    items = ctx.inputs["fetch"]["items"]
    doubled = [item * 2 for item in items]
    return {"items": doubled, "total": sum(doubled)}


def publish(ctx: NodeContext) -> dict[str, Any]:
    transformed = ctx.inputs["transform"]
    return {
        "published": True,
        "total": transformed["total"],
        "items": transformed["items"],
    }


def build_workflow() -> CompiledWorkflow:
    return CompiledWorkflow(
        "orders-pipeline",
        nodes=(
            NodeSpec("fetch", handler="fetch"),
            NodeSpec("transform", handler="transform"),
            NodeSpec("publish", handler="publish"),
        ),
        edges=(
            Edge("fetch", "transform"),
            Edge("transform", "publish"),
        ),
    )


def main() -> dict[str, Any]:
    workflow = build_workflow()
    executor = NodeExecutor(
        {
            "fetch": fetch,
            "transform": transform,
            "publish": publish,
        }
    )
    result = executor.execute(workflow, run_id="runtime-example-run")
    node_outputs = {
        node_id: _plain(node_result.output)
        for node_id, node_result in result.node_results.items()
    }
    node_statuses = {
        node_id: node_result.status.value
        for node_id, node_result in result.node_results.items()
    }

    return {
        "workflow_id": result.workflow_id,
        "run_id": result.run_id,
        "status": result.status.value,
        "attempt": result.attempt,
        "completed_order": list(result.completed_order),
        "node_count": len(result.node_results),
        "node_statuses": node_statuses,
        "node_outputs": node_outputs,
        "final_output": node_outputs["publish"],
    }


if __name__ == "__main__":
    print(json.dumps(main(), indent=2, sort_keys=True))

"""Index workflows, run a search query, and render Prometheus metrics."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from flowforge.metrics import MetricRegistry, render_exposition
from flowforge.search import InvertedIndex, SearchDocument


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def build_index() -> InvertedIndex:
    index = InvertedIndex()
    index.add(
        SearchDocument(
            "wf-deploy",
            {
                "title": "Production Deployment",
                "body": "Deploy the release safely",
                "tags": ["ops", "deploy"],
            },
        )
    )
    index.add(
        SearchDocument(
            "wf-backup",
            {
                "title": "Nightly Backup",
                "body": "Back up database snapshots",
                "tags": ["ops", "backup"],
            },
        )
    )
    index.add(
        SearchDocument(
            "wf-onboarding",
            {
                "title": "Customer Onboarding",
                "body": "Welcome new customers",
                "tags": ["customer"],
            },
        )
    )
    return index


def build_metrics() -> tuple[MetricRegistry, Any, Any, Any]:
    registry = MetricRegistry()
    runs = registry.counter(
        "flowforge_runs_total",
        "Workflow executions by status.",
        label_names=("status",),
    )
    runs.inc(labels={"status": "succeeded"})
    runs.inc(labels={"status": "succeeded"})
    runs.inc(labels={"status": "failed"})

    queue_depth = registry.gauge("flowforge_queue_depth", "Queued workflow runs.")
    queue_depth.set(4)
    queue_depth.dec(1)

    latency = registry.histogram(
        "flowforge_node_duration_seconds",
        "Node execution duration in seconds.",
    )
    latency.observe(0.25)
    latency.observe(0.5)
    return registry, runs, queue_depth, latency


def main() -> dict[str, Any]:
    index = build_index()
    result = index.search(
        "deploy",
        page_size=10,
        highlight_fields=("title", "body"),
    )
    stats = index.stats().to_dict()
    registry, runs, queue_depth, latency = build_metrics()
    exposition = render_exposition(registry)

    return {
        "search": {
            "query": "deploy",
            "total": result.total,
            "page": result.page,
            "page_size": result.page_size,
            "hits": [
                {
                    "id": hit.id,
                    "score": round(hit.score, 6),
                    "highlights": _plain(hit.highlights),
                    "fields": _plain(hit.fields),
                }
                for hit in result.hits
            ],
            "suggestions": list(index.suggest("depl", limit=5)),
            "stats": {
                "document_count": stats["document_count"],
                "term_count": stats["term_count"],
                "token_count": stats["token_count"],
            },
        },
        "metrics": {
            "runs_succeeded": runs.value(labels={"status": "succeeded"}),
            "runs_failed": runs.value(labels={"status": "failed"}),
            "queue_depth": queue_depth.value(),
            "latency_count": latency.count(),
            "latency_sum": latency.sum(),
            "exposition": exposition,
        },
    }


if __name__ == "__main__":
    print(json.dumps(main(), indent=2, sort_keys=True))

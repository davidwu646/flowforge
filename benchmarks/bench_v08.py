"""Standard-library performance baseline for the FlowForge v0.8 packages."""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
from typing import Callable

from flowforge.editor import (
    EditorDocument,
    EditorEdge,
    EditorNode,
    EditorPort,
    Point,
    Size,
    compile_document,
    layout_document,
)
from flowforge.metrics import MetricRegistry, render_exposition
from flowforge.search import InvertedIndex


@dataclass(frozen=True)
class BenchmarkResult:
    name: str
    scale: str
    iterations: int
    best_ms: float
    average_ms: float


def _measure(
    name: str,
    scale: str,
    operation: Callable[[], object],
    *,
    iterations: int,
    repeat: int,
) -> BenchmarkResult:
    samples: list[float] = []
    for _ in range(repeat):
        started = time.perf_counter()
        for _ in range(iterations):
            operation()
        samples.append((time.perf_counter() - started) * 1000.0 / iterations)
    return BenchmarkResult(
        name=name,
        scale=scale,
        iterations=iterations,
        best_ms=min(samples),
        average_ms=sum(samples) / len(samples),
    )


def _dag_document(node_count: int) -> EditorDocument:
    nodes = tuple(
        EditorNode(
            id=f"n{index}",
            type="task",
            label=f"Node {index}",
            position=Point((index % 10) * 240.0, (index // 10) * 120.0),
            size=Size(180.0, 72.0),
            inputs=(EditorPort(id="in"),),
            outputs=(EditorPort(id="out"),),
        )
        for index in range(node_count)
    )
    edges: list[EditorEdge] = []
    edge_index = 0
    for index in range(node_count - 1):
        edges.append(
            EditorEdge(
                id=f"e{edge_index}",
                source=f"n{index}",
                target=f"n{index + 1}",
            )
        )
        edge_index += 1
        if index + 2 < node_count and index % 3 == 0:
            edges.append(
                EditorEdge(
                    id=f"e{edge_index}",
                    source=f"n{index}",
                    target=f"n{index + 2}",
                )
            )
            edge_index += 1
    return EditorDocument(id=f"bench-{node_count}", nodes=nodes, edges=tuple(edges))


def _search_index(document_count: int) -> InvertedIndex:
    index = InvertedIndex(stem=False)
    vocabulary = (
        "workflow",
        "deploy",
        "service",
        "queue",
        "retry",
        "webhook",
        "schedule",
        "transform",
        "notify",
        "audit",
        "cache",
        "stream",
        "metrics",
        "search",
        "policy",
        "runtime",
    )
    for number in range(document_count):
        title = vocabulary[number % len(vocabulary)]
        body = " ".join(
            vocabulary[(number + offset) % len(vocabulary)]
            for offset in range(1, 8)
        )
        index.add(
            f"doc-{number}",
            {"title": title, "body": body, "tags": [vocabulary[(number * 3) % len(vocabulary)]]},
        )
    return index


def _registry(metric_count: int) -> MetricRegistry:
    registry = MetricRegistry(clock=lambda: 1000.0)
    counter = registry.counter("bench_requests_total", "Benchmark requests", label_names=["route"])
    for number in range(metric_count):
        route = f"route-{number % 8}"
        counter.labels(route=route).inc(1)
        registry.gauge(f"bench_gauge_{number}", "Benchmark gauge").set(float(number))
        registry.histogram(
            f"bench_histogram_{number}",
            "Benchmark histogram",
            buckets=[0.1, 0.5, 1.0],
        ).observe((number % 10) / 10.0)
    return registry


def _format_table(results: list[BenchmarkResult]) -> str:
    headers = ("benchmark", "scale", "runs", "best ms", "avg ms", "ops/s")
    rows = [
        (
            result.name,
            result.scale,
            str(result.iterations),
            f"{result.best_ms:.3f}",
            f"{result.average_ms:.3f}",
            f"{(1000.0 / result.best_ms) if result.best_ms else 0.0:.1f}",
        )
        for result in results
    ]
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]

    def render(row: tuple[str, ...]) -> str:
        return " | ".join(value.ljust(widths[index]) for index, value in enumerate(row))

    separator = "-+-".join("-" * width for width in widths)
    return "\n".join((render(headers), separator, *(render(row) for row in rows)))


def run_benchmarks(*, quick: bool) -> list[BenchmarkResult]:
    if quick:
        layout_sizes = (25, 100)
        search_documents = 250
        compile_nodes = 100
        metric_count = 20
        iterations = 5
        repeat = 3
    else:
        layout_sizes = (100, 500)
        search_documents = 1000
        compile_nodes = 500
        metric_count = 100
        iterations = 3
        repeat = 3

    results: list[BenchmarkResult] = []
    for node_count in layout_sizes:
        document = _dag_document(node_count)
        results.append(
            _measure(
                "layout",
                f"{node_count} nodes",
                lambda document=document: layout_document(document),
                iterations=iterations,
                repeat=repeat,
            )
        )

    index = _search_index(search_documents)
    results.append(
        _measure(
            "search.query",
            f"{search_documents} docs",
            lambda: index.search("workflow deploy retry", page_size=20, highlight=False),
            iterations=max(iterations * 5, 20),
            repeat=repeat,
        )
    )

    compile_document_source = _dag_document(compile_nodes)
    results.append(
        _measure(
            "compile",
            f"{compile_nodes} nodes",
            lambda: compile_document(compile_document_source),
            iterations=iterations,
            repeat=repeat,
        )
    )

    registry = _registry(metric_count)
    results.append(
        _measure(
            "metrics.render",
            f"{metric_count} metrics",
            lambda: render_exposition(registry),
            iterations=max(iterations * 10, 50),
            repeat=repeat,
        )
    )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick",
        action="store_true",
        help="use reduced workloads suitable for a sub-30-second smoke baseline",
    )
    args = parser.parse_args()
    mode = "quick" if args.quick else "full"
    results = run_benchmarks(quick=args.quick)
    print(f"FlowForge v0.8 benchmarks ({mode})")
    print(_format_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

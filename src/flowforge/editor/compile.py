"""Deterministic compilation of editor documents into executable plans."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .diagnostics import Diagnostic, _sort_diagnostics, has_errors, lint
from .document import EditorDocument
from .serialization import document_hash

DisabledPolicy = Literal["skip", "error", "include"]

_DISABLED_POLICIES = {"skip", "error", "include"}


def _plain_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain_value(item) for item in value]
    if isinstance(value, list):
        return [_plain_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class CompiledWorkflow:
    """Compiled, deterministic workflow representation."""

    document_id: str
    document_version: int
    order: tuple[str, ...]
    dependencies: Mapping[str, tuple[str, ...]]
    node_configs: Mapping[str, Mapping[str, Any]]
    entry_nodes: tuple[str, ...]
    exit_nodes: tuple[str, ...]
    source_hash: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary representation."""

        return {
            "document_id": self.document_id,
            "document_version": self.document_version,
            "order": list(self.order),
            "dependencies": {
                node_id: list(dependencies)
                for node_id, dependencies in self.dependencies.items()
            },
            "node_configs": {
                node_id: _plain_value(config)
                for node_id, config in self.node_configs.items()
            },
            "entry_nodes": list(self.entry_nodes),
            "exit_nodes": list(self.exit_nodes),
            "source_hash": self.source_hash,
        }


@dataclass(frozen=True, slots=True)
class CompileResult:
    """Outcome of compiling a document."""

    ok: bool
    workflow: CompiledWorkflow | None
    diagnostics: tuple[Diagnostic, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary representation."""

        return {
            "ok": self.ok,
            "workflow": self.workflow.to_dict() if self.workflow is not None else None,
            "diagnostics": [diagnostic.to_dict() for diagnostic in self.diagnostics],
        }


def compile_document(
    document: EditorDocument,
    *,
    disabled_policy: DisabledPolicy = "skip",
) -> CompileResult:
    """Compile a document into a topologically ordered workflow."""

    if disabled_policy not in _DISABLED_POLICIES:
        raise ValueError(
            "disabled_policy must be one of 'skip', 'error', or 'include'; "
            f"got {disabled_policy!r}"
        )

    diagnostics = list(lint(document))
    if has_errors(diagnostics):
        return CompileResult(False, None, tuple(diagnostics))

    disabled_nodes = sorted(
        (node for node in document.nodes if node.disabled),
        key=lambda node: node.id,
    )
    if disabled_policy == "error" and disabled_nodes:
        for node in disabled_nodes:
            diagnostics.append(
                Diagnostic(
                    code="DISABLED_NODE",
                    severity="error",
                    message=(
                        f"Node {node.id!r} is disabled while disabled_policy='error'."
                    ),
                    node_id=node.id,
                    suggestion=(
                        "Re-enable the node, remove it, or use disabled_policy='skip' "
                        "or 'include'."
                    ),
                )
            )
        return CompileResult(False, None, _sort_diagnostics(diagnostics))

    by_id = {node.id: node for node in document.nodes}
    active_ids = {
        node_id
        for node_id, node in by_id.items()
        if disabled_policy == "include" or not node.disabled
    }

    incoming: dict[str, set[str]] = {node_id: set() for node_id in active_ids}
    outgoing: dict[str, set[str]] = {node_id: set() for node_id in active_ids}
    for edge in document.edges:
        if edge.source in active_ids and edge.target in active_ids:
            incoming[edge.target].add(edge.source)
            outgoing[edge.source].add(edge.target)

    indegree = {node_id: len(incoming[node_id]) for node_id in active_ids}
    ready = [node_id for node_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        node_id = heapq.heappop(ready)
        order.append(node_id)
        for target in sorted(outgoing[node_id]):
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(ready, target)

    if len(order) != len(active_ids):
        diagnostics.append(
            Diagnostic(
                code="CYCLE_DETECTED",
                severity="error",
                message="The active workflow graph contains a cycle.",
                suggestion="Break the cycle before compiling.",
            )
        )
        return CompileResult(False, None, _sort_diagnostics(diagnostics))

    dependencies = {
        node_id: tuple(sorted(incoming[node_id])) for node_id in sorted(active_ids)
    }
    node_configs = {
        node_id: dict(by_id[node_id].config) for node_id in sorted(active_ids)
    }
    entry_nodes = tuple(
        sorted(node_id for node_id in active_ids if not incoming[node_id])
    )
    exit_nodes = tuple(
        sorted(node_id for node_id in active_ids if not outgoing[node_id])
    )
    workflow = CompiledWorkflow(
        document_id=document.id,
        document_version=document.version,
        order=tuple(order),
        dependencies=dependencies,
        node_configs=node_configs,
        entry_nodes=entry_nodes,
        exit_nodes=exit_nodes,
        source_hash=document_hash(document),
    )
    return CompileResult(True, workflow, tuple(diagnostics))


__all__ = [
    "CompileResult",
    "CompiledWorkflow",
    "DisabledPolicy",
    "compile_document",
]

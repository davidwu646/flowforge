from __future__ import annotations

import heapq
import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable

from .models import (
    ConfigurationError,
    DuplicateHandlerError,
    ErrorKind,
    ExecutionStatus,
    FailurePolicy,
    NodeCancelledError,
    NodeStatus,
    NodeTimeoutError,
    RetryPolicy,
    RunCancelledError,
    RuntimeEvent,
    RuntimeEventType,
    WorkflowExecutionError,
    WorkflowValidationError,
    callable_arity,
    classify_exception,
    emit_event,
    error_text,
    freeze_value,
    read_clock,
    resolve_clock,
    thaw_value,
    validate_callable,
)


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    mapping: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise WorkflowValidationError("edge source must be a non-empty string")
        if not isinstance(self.target, str) or not self.target:
            raise WorkflowValidationError("edge target must be a non-empty string")
        if self.mapping is not None:
            if not isinstance(self.mapping, Mapping):
                raise WorkflowValidationError("edge mapping must be a mapping")
            normalized = {}
            for key, value in self.mapping.items():
                if not isinstance(key, str) or not key:
                    raise WorkflowValidationError("edge mapping keys must be non-empty strings")
                if value is not None and not isinstance(value, str):
                    raise WorkflowValidationError("edge mapping values must be strings or None")
                normalized[key] = value
            object.__setattr__(self, "mapping", MappingProxyType(normalized))

    @classmethod
    def from_definition(cls, value: Edge | Mapping[str, Any] | Sequence[Any]) -> Edge:
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            data = dict(value)
            source = data.pop("source", data.pop("from", None))
            target = data.pop("target", data.pop("to", None))
            mapping = data.pop("mapping", data.pop("inputs", None))
            if data:
                raise WorkflowValidationError(f"unknown edge fields: {', '.join(sorted(data))}")
            return cls(source, target, mapping)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            if len(value) == 2:
                return cls(value[0], value[1])
            if len(value) == 3:
                return cls(value[0], value[1], value[2])
        raise WorkflowValidationError("edge must be an Edge, mapping, or 2/3-item sequence")


@dataclass(frozen=True)
class NodeSpec:
    node_id: str
    handler: str | None = None
    inputs: Mapping[str, Any] | None = None
    timeout: float | None = None
    on_failure: FailurePolicy | str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id:
            raise WorkflowValidationError("node_id must be a non-empty string")
        if self.handler is not None and (not isinstance(self.handler, str) or not self.handler):
            raise WorkflowValidationError("handler must be a non-empty string")
        if self.inputs is not None:
            if not isinstance(self.inputs, Mapping):
                raise WorkflowValidationError("node inputs must be a mapping")
            object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))
        if self.timeout is not None:
            if (
                isinstance(self.timeout, bool)
                or not isinstance(self.timeout, (int, float))
                or not math.isfinite(self.timeout)
                or self.timeout <= 0
            ):
                raise WorkflowValidationError("node timeout must be a positive number")
            object.__setattr__(self, "timeout", float(self.timeout))
        if self.on_failure is not None:
            try:
                policy = FailurePolicy(self.on_failure)
            except ValueError as exc:
                raise WorkflowValidationError(f"invalid node failure policy: {self.on_failure!r}") from exc
            object.__setattr__(self, "on_failure", policy)
        if not isinstance(self.metadata, Mapping):
            raise WorkflowValidationError("node metadata must be a mapping")
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def id(self) -> str:
        return self.node_id

    @property
    def handler_name(self) -> str:
        return self.handler or self.node_id

    @classmethod
    def from_definition(cls, value: NodeSpec | Mapping[str, Any] | str) -> NodeSpec:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(value)
        if isinstance(value, Mapping):
            data = dict(value)
            node_id = data.pop("node_id", data.pop("id", data.pop("name", None)))
            handler = data.pop("handler", data.pop("handler_name", None))
            inputs = data.pop("inputs", None)
            timeout = data.pop("timeout", data.pop("timeout_seconds", None))
            on_failure = data.pop("on_failure", data.pop("failure_policy", None))
            metadata = data.pop("metadata", data)
            return cls(node_id, handler, inputs, timeout, on_failure, metadata)
        raise WorkflowValidationError("node must be a NodeSpec, mapping, or string")


@dataclass(frozen=True)
class CompiledWorkflow:
    workflow_id: str
    nodes: tuple[NodeSpec, ...]
    edges: tuple[Edge, ...]
    topological_order: tuple[str, ...]
    incoming: Mapping[str, tuple[tuple[Edge, NodeSpec], ...]]
    outgoing: Mapping[str, tuple[Edge, ...]]
    node_map: Mapping[str, NodeSpec]

    def __init__(
        self,
        workflow_id: str,
        nodes: Sequence[NodeSpec | Mapping[str, Any] | str] = (),
        edges: Sequence[Edge | Mapping[str, Any] | Sequence[Any]] = (),
    ) -> None:
        if not isinstance(workflow_id, str) or not workflow_id:
            raise WorkflowValidationError("workflow_id must be a non-empty string")
        if isinstance(nodes, (str, bytes, Mapping)):
            raise WorkflowValidationError("nodes must be a sequence")
        if isinstance(edges, (str, bytes, Mapping)):
            raise WorkflowValidationError("edges must be a sequence")
        normalized_nodes = tuple(NodeSpec.from_definition(item) for item in nodes)
        if not normalized_nodes:
            raise WorkflowValidationError("workflow must contain at least one node")
        node_map = {node.node_id: node for node in normalized_nodes}
        if len(node_map) != len(normalized_nodes):
            raise WorkflowValidationError("node ids must be unique")
        normalized_edges: list[Edge] = []
        seen_edges: set[tuple[str, str, tuple[tuple[str, Any], ...]]] = set()
        for item in edges:
            edge = Edge.from_definition(item)
            if edge.source not in node_map:
                raise WorkflowValidationError(f"edge source {edge.source!r} is not a node")
            if edge.target not in node_map:
                raise WorkflowValidationError(f"edge target {edge.target!r} is not a node")
            if edge.source == edge.target:
                raise WorkflowValidationError("self edges are not allowed")
            key = (edge.source, edge.target, tuple(sorted((edge.mapping or {}).items())))
            if key not in seen_edges:
                seen_edges.add(key)
                normalized_edges.append(edge)
        incoming: dict[str, list[tuple[Edge, NodeSpec]]] = {node_id: [] for node_id in node_map}
        outgoing: dict[str, list[Edge]] = {node_id: [] for node_id in node_map}
        for edge in normalized_edges:
            incoming[edge.target].append((edge, node_map[edge.source]))
            outgoing[edge.source].append(edge)
        order = self._topological_order(normalized_nodes, node_map, incoming)
        object.__setattr__(self, "workflow_id", workflow_id)
        object.__setattr__(self, "nodes", normalized_nodes)
        object.__setattr__(self, "edges", tuple(normalized_edges))
        object.__setattr__(self, "topological_order", order)
        object.__setattr__(self, "incoming", MappingProxyType({key: tuple(value) for key, value in incoming.items()}))
        object.__setattr__(self, "outgoing", MappingProxyType({key: tuple(value) for key, value in outgoing.items()}))
        object.__setattr__(self, "node_map", MappingProxyType(node_map))

    @staticmethod
    def _topological_order(
        nodes: tuple[NodeSpec, ...],
        node_map: Mapping[str, NodeSpec],
        incoming: Mapping[str, list[tuple[Edge, NodeSpec]]],
    ) -> tuple[str, ...]:
        index = {node.node_id: position for position, node in enumerate(nodes)}
        indegree = {node_id: len(entries) for node_id, entries in incoming.items()}
        ready = [(index[node_id], node_id) for node_id, degree in indegree.items() if degree == 0]
        heapq.heapify(ready)
        order: list[str] = []
        outgoing_edges: dict[str, list[str]] = {node_id: [] for node_id in node_map}
        for target, entries in incoming.items():
            for edge, _source in entries:
                outgoing_edges[edge.source].append(target)
        while ready:
            _position, node_id = heapq.heappop(ready)
            order.append(node_id)
            for target in outgoing_edges[node_id]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    heapq.heappush(ready, (index[target], target))
        if len(order) != len(nodes):
            raise WorkflowValidationError("workflow graph contains a cycle")
        return tuple(order)

    @property
    def id(self) -> str:
        return self.workflow_id

    def downstream(self, node_id: str) -> set[str]:
        if node_id not in self.node_map:
            raise WorkflowValidationError(f"unknown node {node_id!r}")
        found: set[str] = set()
        stack = [node_id]
        while stack:
            current = stack.pop()
            for edge in self.outgoing[current]:
                if edge.target not in found:
                    found.add(edge.target)
                    stack.append(edge.target)
        return found

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "nodes": [
                {
                    "node_id": node.node_id,
                    "handler": node.handler,
                    "inputs": thaw_value(node.inputs),
                    "timeout": node.timeout,
                    "on_failure": node.on_failure.value if node.on_failure else None,
                    "metadata": thaw_value(node.metadata),
                }
                for node in self.nodes
            ],
            "edges": [
                {"source": edge.source, "target": edge.target, "mapping": thaw_value(edge.mapping)}
                for edge in self.edges
            ],
        }


class HandlerRegistry:
    def __init__(self, handlers: Mapping[str, Callable[..., Any]] | None = None, *, overwrite: bool = False) -> None:
        self._handlers: dict[str, Callable[..., Any]] = {}
        self._lock = threading.RLock()
        self._overwrite = bool(overwrite)
        if handlers is not None:
            if not isinstance(handlers, Mapping):
                raise ConfigurationError("handlers must be a mapping")
            for name, handler in handlers.items():
                self.register(name, handler)

    def register(self, name: str, handler: Callable[..., Any], *, overwrite: bool | None = None) -> Callable[..., Any]:
        if not isinstance(name, str) or not name:
            raise ConfigurationError("handler name must be a non-empty string")
        validate_callable(handler, "handler")
        allow_overwrite = self._overwrite if overwrite is None else overwrite
        with self._lock:
            if name in self._handlers and not allow_overwrite:
                raise DuplicateHandlerError(f"handler {name!r} is already registered")
            self._handlers[name] = handler
        return handler

    def unregister(self, name: str) -> bool:
        with self._lock:
            return self._handlers.pop(name, None) is not None

    def get(self, name: str) -> Callable[..., Any] | None:
        with self._lock:
            return self._handlers.get(name)

    def require(self, name: str) -> Callable[..., Any]:
        handler = self.get(name)
        if handler is None:
            raise WorkflowValidationError(f"handler {name!r} is not registered")
        return handler

    def __contains__(self, name: object) -> bool:
        with self._lock:
            return name in self._handlers

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._handlers)

    def copy(self) -> HandlerRegistry:
        snapshot = HandlerRegistry(overwrite=self._overwrite)
        with self._lock:
            snapshot._handlers.update(self._handlers)
        return snapshot


@dataclass(frozen=True)
class NodeContext:
    workflow_id: str
    run_id: str
    node_id: str
    attempt: int
    inputs: Mapping[str, Any]
    upstream_outputs: Mapping[str, Any]
    outputs: Mapping[str, Any]
    metadata: Mapping[str, Any]
    started_at: float
    deadline: float | None
    clock: Callable[[], float] = field(repr=False, compare=False)
    cancellation: Any = field(default=None, repr=False, compare=False)
    event_callback: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in ("inputs", "upstream_outputs", "outputs", "metadata"):
            object.__setattr__(self, name, freeze_value(dict(getattr(self, name))))

    @property
    def config(self) -> Mapping[str, Any]:
        return self.metadata

    def output(self, node_id: str, default: Any = None) -> Any:
        return self.outputs.get(node_id, default)

    def upstream(self, node_id: str, default: Any = None) -> Any:
        return self.upstream_outputs.get(node_id, default)

    def elapsed(self) -> float:
        return max(0.0, float(self.clock()) - self.started_at)

    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - float(self.clock()))

    def is_cancelled(self) -> bool:
        cancellation = self.cancellation
        if cancellation is None:
            return False
        if callable(cancellation):
            return bool(cancellation())
        if hasattr(cancellation, "is_set"):
            return bool(cancellation.is_set())
        return bool(cancellation)

    @property
    def node(self) -> str:
        return self.node_id

    def get_input(self, name: str, default: Any = None) -> Any:
        return self.inputs.get(name, default)

    def record_output(self, output: Any) -> None:
        self.emit(RuntimeEventType.NODE_FINISHED, {"output": output, "partial": True})

    def log(self, message: str, **fields: Any) -> None:
        self.emit(RuntimeEventType.NODE_STARTED, {"log": message, **fields})

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise NodeCancelledError(f"node {self.node_id!r} observed cancellation")

    def check_timeout(self) -> None:
        if self.deadline is not None and float(self.clock()) >= self.deadline:
            raise NodeTimeoutError(f"node {self.node_id!r} exceeded its time budget")

    def checkpoint(self) -> None:
        self.check_cancelled()
        self.check_timeout()

    def emit(self, event_type: RuntimeEventType | str, data: Mapping[str, Any] | None = None) -> None:
        emit_event(
            self.event_callback,
            RuntimeEvent(
                event_type=event_type,
                run_id=self.run_id,
                node_id=self.node_id,
                timestamp=float(self.clock()),
                attempt=self.attempt,
                data=dict(data or {}),
            ),
        )


@dataclass(frozen=True)
class NodeExecutionResult:
    node_id: str
    status: NodeStatus
    output: Any = None
    error: str | None = None
    error_kind: ErrorKind | None = None
    attempt: int = 1
    started_at: float = 0.0
    finished_at: float = 0.0
    skipped_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is NodeStatus.SUCCEEDED

    @property
    def duration(self) -> float:
        return max(0.0, self.finished_at - self.started_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "status": self.status.value,
            "output": thaw_value(self.output),
            "error": self.error,
            "error_kind": self.error_kind.value if self.error_kind else None,
            "attempt": self.attempt,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "skipped_reason": self.skipped_reason,
        }


@dataclass(frozen=True)
class ExecutionResult:
    workflow_id: str
    run_id: str
    status: ExecutionStatus
    node_results: Mapping[str, NodeExecutionResult]
    completed_order: tuple[str, ...]
    started_at: float
    finished_at: float
    attempt: int = 1
    outputs: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_results", MappingProxyType(dict(self.node_results)))
        object.__setattr__(self, "outputs", freeze_value(dict(self.outputs)))

    @property
    def succeeded(self) -> bool:
        return self.status is ExecutionStatus.SUCCEEDED

    @property
    def ok(self) -> bool:
        return self.succeeded

    @property
    def failed(self) -> bool:
        return self.status in {ExecutionStatus.FAILED, ExecutionStatus.PARTIAL_FAILURE}

    @property
    def partial_failure(self) -> bool:
        return self.status is ExecutionStatus.PARTIAL_FAILURE

    @property
    def cancelled(self) -> bool:
        return self.status is ExecutionStatus.CANCELLED

    @property
    def duration(self) -> float:
        return max(0.0, self.finished_at - self.started_at)

    @property
    def failed_nodes(self) -> tuple[str, ...]:
        return tuple(node_id for node_id in self.node_results if self.node_results[node_id].status is NodeStatus.FAILED)

    @property
    def skipped_nodes(self) -> tuple[str, ...]:
        return tuple(node_id for node_id in self.node_results if self.node_results[node_id].status is NodeStatus.SKIPPED)

    def output(self, node_id: str, default: Any = None) -> Any:
        return self.outputs.get(node_id, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "status": self.status.value,
            "node_results": {node_id: result.to_dict() for node_id, result in self.node_results.items()},
            "completed_order": list(self.completed_order),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "attempt": self.attempt,
            "outputs": thaw_value(self.outputs),
        }


class NodeExecutor:
    def __init__(
        self,
        handlers: Mapping[str, Callable[..., Any]] | HandlerRegistry | None = None,
        *,
        failure_policy: FailurePolicy | str = FailurePolicy.FAIL_FAST,
        retry_policy: RetryPolicy | None = None,
        clock: Any = None,
        event_callback: Any = None,
        exception_classifier: Any = None,
        handlers_overwrite: bool = False,
    ) -> None:
        self._registry = handlers.copy() if isinstance(handlers, HandlerRegistry) else HandlerRegistry(handlers, overwrite=handlers_overwrite)
        self._failure_policy = FailurePolicy(failure_policy)
        self._retry_policy = retry_policy or RetryPolicy()
        self._clock_source = clock
        self._clock = resolve_clock(clock)
        self._event_callback = event_callback
        self._exception_classifier = exception_classifier

    @property
    def handlers(self) -> HandlerRegistry:
        return self._registry

    @property
    def failure_policy(self) -> FailurePolicy:
        return self._failure_policy

    def register(self, name: str, handler: Callable[..., Any], *, overwrite: bool | None = None) -> Callable[..., Any]:
        return self._registry.register(name, handler, overwrite=overwrite)

    def _emit(
        self,
        callback: Any,
        event_type: RuntimeEventType,
        run_id: str,
        node_id: str | None = None,
        *,
        attempt: int = 0,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        event = RuntimeEvent(
            event_type=event_type,
            run_id=run_id,
            node_id=node_id,
            timestamp=float(self._clock()),
            attempt=attempt,
            data=dict(data or {}),
        )
        emit_event(self._event_callback, event)
        if callback is not self._event_callback:
            emit_event(callback, event)

    @staticmethod
    def _resolve_reference(reference: Any, outputs: Mapping[str, Any], inputs: Mapping[str, Any]) -> Any:
        if isinstance(reference, Mapping):
            source = reference.get("node", reference.get("source"))
            field_name = reference.get("field", reference.get("output"))
            default = reference.get("default")
            value = outputs.get(source, default)
            if field_name is not None and isinstance(value, Mapping):
                return value.get(field_name, default)
            return value
        if isinstance(reference, str):
            if reference.startswith("inputs."):
                return inputs.get(reference[7:])
            if "." in reference:
                node_id, field_name = reference.split(".", 1)
                value = outputs.get(node_id)
                if isinstance(value, Mapping):
                    return value.get(field_name)
                return value
            if reference in outputs:
                return outputs[reference]
            if reference in inputs:
                return inputs[reference]
            return None
        return reference

    def _build_node_inputs(
        self,
        workflow: CompiledWorkflow,
        node: NodeSpec,
        outputs: Mapping[str, Any],
        inputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        node_inputs: dict[str, Any] = {}
        for edge, _source_spec in workflow.incoming[node.node_id]:
            source_output = outputs[edge.source]
            if edge.mapping is None:
                node_inputs[edge.source] = source_output
                continue
            for input_name, output_field in edge.mapping.items():
                if output_field is None:
                    node_inputs[input_name] = source_output
                elif isinstance(source_output, Mapping):
                    if output_field not in source_output:
                        raise KeyError(f"edge {edge.source}->{edge.target} cannot map missing output field {output_field!r}")
                    node_inputs[input_name] = source_output[output_field]
                else:
                    raise KeyError(f"edge {edge.source}->{edge.target} cannot map field {output_field!r} from non-mapping output")
        if node.inputs:
            for input_name, reference in node.inputs.items():
                node_inputs[input_name] = self._resolve_reference(reference, outputs, inputs)
        return node_inputs

    def execute(
        self,
        workflow: CompiledWorkflow | Mapping[str, Any],
        *,
        run_id: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        attempt: int = 1,
        cancellation: Any = None,
        event_callback: Any = None,
        completed_outputs: Mapping[str, Any] | None = None,
        completed_nodes: Sequence[str] = (),
        skip_nodes: Mapping[str, str] | Sequence[str] | None = None,
        resume_from: Mapping[str, Any] | None = None,
    ) -> ExecutionResult:
        if isinstance(workflow, Mapping):
            data = dict(workflow)
            workflow = CompiledWorkflow(
                data.pop("workflow_id", data.pop("id", None)),
                data.pop("nodes", ()),
                data.pop("edges", ()),
            )
        if not isinstance(workflow, CompiledWorkflow):
            raise WorkflowValidationError("workflow must be a CompiledWorkflow or mapping")
        if not isinstance(inputs, Mapping) and inputs is not None:
            raise TypeError("inputs must be a mapping")
        if resume_from is not None:
            if not isinstance(resume_from, Mapping):
                raise TypeError("resume_from must be a mapping")
            if completed_outputs is not None:
                raise ValueError("completed_outputs and resume_from are mutually exclusive")
            if resume_from.get("workflow_id", workflow.workflow_id) != workflow.workflow_id:
                raise WorkflowValidationError("resume snapshot workflow id does not match workflow")
            resume_nodes = resume_from.get("nodes", resume_from.get("node_results", {}))
            if not isinstance(resume_nodes, Mapping):
                raise WorkflowValidationError("resume_from nodes must be a mapping")
            restored_outputs: dict[str, Any] = {}
            restored_nodes: list[str] = []
            restored_skips: dict[str, str] = {}
            for node_id in workflow.topological_order:
                saved = resume_nodes.get(node_id)
                if saved is None:
                    continue
                if isinstance(saved, Mapping):
                    saved_status = saved.get("status")
                    if saved_status in {"succeeded", "completed"}:
                        if "output" not in saved:
                            raise WorkflowValidationError(f"resume node {node_id!r} has no output")
                        restored_outputs[node_id] = saved["output"]
                        restored_nodes.append(node_id)
                    elif saved_status in {"skipped", "cancelled"}:
                        restored_skips[node_id] = str(saved.get("skipped_reason") or saved_status)
                else:
                    restored_outputs[node_id] = saved
                    restored_nodes.append(node_id)
            completed_outputs = restored_outputs
            completed_nodes = tuple(restored_nodes)
            if skip_nodes is None:
                skip_nodes = restored_skips
            else:
                merged_skips = dict(restored_skips)
                if isinstance(skip_nodes, Mapping):
                    merged_skips.update(skip_nodes)
                else:
                    merged_skips.update({node_id: "skipped" for node_id in skip_nodes})
                skip_nodes = merged_skips
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise ValueError("run_id must be a non-empty string")
        run_id = run_id or f"run-{workflow.workflow_id}"
        start = float(self._clock())
        base_inputs = dict(inputs or {})
        outputs = dict(completed_outputs or {})
        results: dict[str, NodeExecutionResult] = {}
        completed_order: list[str] = []
        skip_map = dict(skip_nodes) if isinstance(skip_nodes, Mapping) else {node_id: "skipped" for node_id in (skip_nodes or ())}
        skipped_due_failure: set[str] = set()
        self._emit(event_callback, RuntimeEventType.RUN_STARTED, run_id, attempt=attempt, data={"workflow_id": workflow.workflow_id})

        def cancelled() -> bool:
            if cancellation is None:
                return False
            if callable(cancellation):
                return bool(cancellation())
            if hasattr(cancellation, "is_set"):
                return bool(cancellation.is_set())
            return bool(cancellation)

        for node_id in completed_nodes:
            if node_id not in workflow.node_map:
                raise WorkflowValidationError(f"completed node {node_id!r} is not in workflow")
            if node_id not in outputs:
                raise WorkflowValidationError(f"completed node {node_id!r} has no output")
            results[node_id] = NodeExecutionResult(
                node_id,
                NodeStatus.SUCCEEDED,
                output=outputs[node_id],
                attempt=attempt,
                started_at=start,
                finished_at=start,
            )
            completed_order.append(node_id)

        policy_failed = False
        for node_id in workflow.topological_order:
            if node_id in completed_nodes:
                continue
            node = workflow.node_map[node_id]
            node_start = float(self._clock())
            if cancelled():
                results[node_id] = NodeExecutionResult(node_id, NodeStatus.CANCELLED, error="run cancelled", error_kind=ErrorKind.CANCELLED, attempt=attempt, started_at=node_start, finished_at=node_start)
                self._emit(event_callback, RuntimeEventType.NODE_CANCELLED, run_id, node_id, attempt=attempt)
                continue
            if node_id in skip_map:
                reason = skip_map[node_id]
                results[node_id] = NodeExecutionResult(node_id, NodeStatus.SKIPPED, skipped_reason=reason, attempt=attempt, started_at=node_start, finished_at=node_start)
                self._emit(event_callback, RuntimeEventType.NODE_SKIPPED, run_id, node_id, attempt=attempt, data={"reason": reason})
                continue
            predecessors = [edge.source for edge, _source in workflow.incoming[node_id]]
            failed_predecessors = [source for source in predecessors if results.get(source) and results[source].status in {NodeStatus.FAILED, NodeStatus.CANCELLED, NodeStatus.SKIPPED}]
            if failed_predecessors or any(source in skipped_due_failure for source in predecessors):
                reason = "upstream_failed" if failed_predecessors else "fail_fast"
                skipped_due_failure.add(node_id)
                results[node_id] = NodeExecutionResult(node_id, NodeStatus.SKIPPED, skipped_reason=reason, attempt=attempt, started_at=node_start, finished_at=node_start)
                self._emit(event_callback, RuntimeEventType.NODE_SKIPPED, run_id, node_id, attempt=attempt, data={"reason": reason})
                continue
            if policy_failed:
                results[node_id] = NodeExecutionResult(node_id, NodeStatus.SKIPPED, skipped_reason="fail_fast", attempt=attempt, started_at=node_start, finished_at=node_start)
                self._emit(event_callback, RuntimeEventType.NODE_SKIPPED, run_id, node_id, attempt=attempt, data={"reason": "fail_fast"})
                continue

            try:
                node_inputs = self._build_node_inputs(workflow, node, outputs, base_inputs)
            except Exception as exc:
                kind = classify_exception(exc, self._exception_classifier)
                results[node_id] = NodeExecutionResult(node_id, NodeStatus.FAILED, error=error_text(exc), error_kind=kind, attempt=attempt, started_at=node_start, finished_at=float(self._clock()))
                if self._failure_policy is FailurePolicy.FAIL_FAST or node.on_failure is FailurePolicy.FAIL_FAST:
                    policy_failed = True
                    skipped_due_failure.update(workflow.downstream(node_id))
                else:
                    skipped_due_failure.update(workflow.downstream(node_id))
                self._emit(event_callback, RuntimeEventType.NODE_FAILED, run_id, node_id, attempt=attempt, data={"error": error_text(exc), "error_kind": kind.value})
                continue

            handler = self._registry.require(node.handler_name)
            deadline = node_start + node.timeout if node.timeout is not None else None
            context = NodeContext(
                workflow_id=workflow.workflow_id,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                inputs=node_inputs,
                upstream_outputs={edge.source: outputs[edge.source] for edge, _source in workflow.incoming[node_id]},
                outputs=outputs,
                metadata=node.metadata,
                started_at=node_start,
                deadline=deadline,
                clock=self._clock,
                cancellation=cancellation,
                event_callback=event_callback,
            )
            self._emit(event_callback, RuntimeEventType.NODE_STARTED, run_id, node_id, attempt=attempt, data={"handler": node.handler_name})
            try:
                context.checkpoint()
                handler_context = context
                if callable_arity(handler) == 0:
                    output = handler()
                else:
                    output = handler(handler_context)
                context.checkpoint()
            except BaseException as exc:
                kind = classify_exception(exc, self._exception_classifier)
                is_cancel = kind is ErrorKind.CANCELLED or cancelled()
                status = NodeStatus.CANCELLED if is_cancel else NodeStatus.FAILED
                kind = ErrorKind.CANCELLED if is_cancel else kind
                finished = float(self._clock())
                results[node_id] = NodeExecutionResult(node_id, status, error=error_text(exc), error_kind=kind, attempt=attempt, started_at=node_start, finished_at=finished)
                event_type = RuntimeEventType.NODE_CANCELLED if is_cancel else RuntimeEventType.NODE_FAILED
                self._emit(event_callback, event_type, run_id, node_id, attempt=attempt, data={"error": error_text(exc), "error_kind": kind.value})
                if not is_cancel:
                    skipped_due_failure.update(workflow.downstream(node_id))
                    if self._failure_policy is FailurePolicy.FAIL_FAST or node.on_failure is FailurePolicy.FAIL_FAST:
                        policy_failed = True
                continue
            finished = float(self._clock())
            outputs[node_id] = output
            results[node_id] = NodeExecutionResult(node_id, NodeStatus.SUCCEEDED, output=output, attempt=attempt, started_at=node_start, finished_at=finished)
            completed_order.append(node_id)
            self._emit(event_callback, RuntimeEventType.NODE_FINISHED, run_id, node_id, attempt=attempt, data={"output": output})

        statuses = {result.status for result in results.values()}
        if cancelled() or NodeStatus.CANCELLED in statuses:
            status = ExecutionStatus.CANCELLED
        elif NodeStatus.FAILED in statuses:
            success_count = sum(result.status is NodeStatus.SUCCEEDED for result in results.values())
            if self._failure_policy is FailurePolicy.CONTINUE_INDEPENDENT and success_count:
                status = ExecutionStatus.PARTIAL_FAILURE
            else:
                status = ExecutionStatus.FAILED
        else:
            status = ExecutionStatus.SUCCEEDED
        end = float(self._clock())
        result = ExecutionResult(
            workflow_id=workflow.workflow_id,
            run_id=run_id,
            status=status,
            node_results=results,
            completed_order=tuple(completed_order),
            started_at=start,
            finished_at=end,
            attempt=attempt,
            outputs={node_id: outputs[node_id] for node_id in workflow.node_map if node_id in outputs},
        )
        self._emit(event_callback, RuntimeEventType.RUN_FINISHED, run_id, attempt=attempt, data={"status": status.value, "failed_nodes": list(result.failed_nodes), "skipped_nodes": list(result.skipped_nodes)})
        return result

    def run(self, workflow: CompiledWorkflow | Mapping[str, Any], **kwargs: Any) -> ExecutionResult:
        return self.execute(workflow, **kwargs)

    def execute_ready(
        self,
        workflow: CompiledWorkflow | Mapping[str, Any],
        *,
        completed_outputs: Mapping[str, Any] | None = None,
        completed_nodes: Sequence[str] = (),
        **kwargs: Any,
    ) -> ExecutionResult:
        return self.execute(
            workflow,
            completed_outputs=completed_outputs,
            completed_nodes=completed_nodes,
            **kwargs,
        )


def make_workflow(
    workflow_id: str,
    nodes: Sequence[NodeSpec | Mapping[str, Any] | str],
    edges: Sequence[Edge | Mapping[str, Any] | Sequence[Any]] = (),
) -> CompiledWorkflow:
    return CompiledWorkflow(workflow_id, nodes, edges)

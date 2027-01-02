"""Workflow execution tracing helpers and span decorators."""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, ParamSpec, TypeVar

from .context import Baggage, use_baggage
from .errors import TracingValidationError
from .exporters import SpanExporter, SpanProcessor
from .models import SpanContext, SpanKind, SpanStatus
from .sampling import AlwaysOnSampler, Sampler
from .tracer import Span, Tracer, _UNSET, current_span

LOGGER = logging.getLogger(__name__)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def get_tracer(
    name: str = "flowforge",
    *,
    sampler: Sampler | None = None,
    processors: Sequence[SpanProcessor] = (),
    exporter: SpanExporter | None = None,
    resource: Mapping[str, object] | None = None,
    clock: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> Tracer:
    """Create a configured tracer."""

    return Tracer(
        name=name,
        sampler=sampler,
        processors=processors,
        exporter=exporter,
        resource=resource,
        clock=clock,
        monotonic=monotonic,
    )


def start_span(
    tracer: Tracer,
    name: str,
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    context: SpanContext | None | object = _UNSET,
    parent: Span | SpanContext | None | object = _UNSET,
    attributes: Mapping[str, object] | None = None,
    start_time: datetime | None = None,
) -> Span:
    """Module-level helper to start a span on a supplied tracer."""

    return tracer.start_span(
        name,
        kind=kind,
        context=context,
        parent=parent,
        attributes=attributes,
        start_time=start_time,
    )


@contextmanager
def start_as_current_span(
    tracer: Tracer,
    name: str,
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    context: SpanContext | None | object = _UNSET,
    parent: Span | SpanContext | None | object = _UNSET,
    attributes: Mapping[str, object] | None = None,
    start_time: datetime | None = None,
) -> Iterator[Span]:
    """Module-level context manager for an active automatically-ended span."""

    with tracer.start_as_current_span(
        name,
        kind=kind,
        context=context,
        parent=parent,
        attributes=attributes,
        start_time=start_time,
    ) as span:
        yield span


@contextmanager
def span_scope(
    tracer: Tracer,
    name: str,
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    attributes: Mapping[str, object] | None = None,
    baggage: Baggage | None = None,
) -> Iterator[Span]:
    """Create a node-scoped active span with optional baggage propagation."""

    if baggage is None:
        with tracer.start_as_current_span(name, kind=kind, attributes=attributes) as span:
            yield span
    else:
        with use_baggage(baggage):
            with tracer.start_as_current_span(name, kind=kind, attributes=attributes) as span:
                yield span


def query_span(
    tracer: Tracer,
    name: str,
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    attributes: Mapping[str, object] | None = None,
    baggage: Baggage | None = None,
) -> Any:
    """Decorator-like factory returning a context manager that always cleans up."""

    return span_scope(
        tracer,
        name,
        kind=kind,
        attributes=attributes,
        baggage=baggage,
    )


def trace_span(
    tracer: Tracer,
    name: str | None = None,
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    attributes: Mapping[str, object] | None = None,
    baggage: Baggage | None = None,
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Decorate a node handler or function with an automatically managed span."""

    def decorator(function: Callable[_P, _R]) -> Callable[_P, _R]:
        span_name = name if name is not None else function.__qualname__

        @functools.wraps(function)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with span_scope(
                tracer,
                span_name,
                kind=kind,
                attributes=attributes,
                baggage=baggage,
            ):
                return function(*args, **kwargs)

        return wrapper

    return decorator


def trace_node(
    tracer: Tracer,
    node_name: str | None = None,
    *,
    attributes: Mapping[str, object] | None = None,
    baggage: Baggage | None = None,
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Alias for :func:`trace_span` with consumer span semantics."""

    return trace_span(
        tracer,
        node_name,
        kind=SpanKind.CONSUMER,
        attributes=attributes,
        baggage=baggage,
    )


def run_in_span(
    tracer: Tracer,
    name: str,
    function: Callable[[Span], _R],
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    attributes: Mapping[str, object] | None = None,
    baggage: Baggage | None = None,
) -> _R:
    """Execute ``function`` with an active node span in the current context."""

    with span_scope(
        tracer,
        name,
        kind=kind,
        attributes=attributes,
        baggage=baggage,
    ) as span:
        return function(span)


def span_from_headers(
    tracer: Tracer,
    name: str,
    headers: Mapping[str, str],
    *,
    kind: SpanKind | str = SpanKind.INTERNAL,
    attributes: Mapping[str, object] | None = None,
) -> Span:
    """Start a span from extracted trace parents and active baggage."""

    from .context import extract_headers

    extracted = extract_headers(headers)
    return tracer.start_span(
        name,
        kind=kind,
        parent=extracted.context,
        attributes=attributes,
    )


def trace_workflow_node(
    tracer: Tracer,
    *,
    workflow_id: str | None = None,
    run_id: str | None = None,
    baggage: Baggage | None = None,
) -> Callable[[Callable[..., _R]], Callable[..., _R]]:
    """Decorate an engine node handler, adding workflow and node attributes."""

    def decorator(function: Callable[..., _R]) -> Callable[..., _R]:
        node_name = getattr(function, "__name__", "node")

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> _R:
            attributes: dict[str, object] = {"flowforge.node": node_name}
            if workflow_id is not None:
                attributes["flowforge.workflow_id"] = workflow_id
            if run_id is not None:
                attributes["flowforge.run_id"] = run_id
            return run_in_span(
                tracer,
                f"workflow.node {node_name}",
                lambda span: function(*args, **kwargs),
                kind=SpanKind.CONSUMER,
                attributes=attributes,
                baggage=baggage,
            )

        return wrapper

    return decorator


class WorkflowTraceObserver:
    """Engine-compatible observer translating execution events into spans."""

    def __init__(
        self,
        tracer: Tracer,
        *,
        include_node_attributes: bool = True,
    ) -> None:
        if not isinstance(tracer, Tracer):
            raise TracingValidationError("WorkflowTraceObserver.tracer must be a Tracer")
        self._tracer = tracer
        self._include_node_attributes = bool(include_node_attributes)
        self._lock = threading.RLock()
        self._run_spans: dict[str, Span] = {}
        self._node_spans: dict[tuple[str, str], Span] = {}

    @property
    def tracer(self) -> Tracer:
        return self._tracer

    def __call__(self, event: Any) -> None:
        """Consume an engine ExecutionEvent without modifying engine code."""

        event_type = str(getattr(getattr(event, "event_type", ""), "value", getattr(event, "event_type", "")))
        run_id = str(getattr(event, "run_id", ""))
        workflow_id = str(getattr(event, "workflow_id", ""))
        node_id = getattr(event, "node_id", None)
        data = getattr(event, "data", {}) or {}
        timestamp = getattr(event, "timestamp", None)
        if event_type == "run.started":
            span = self._tracer.start_span(
                f"workflow.run {workflow_id}",
                kind=SpanKind.INTERNAL,
                parent=None,
                attributes={
                    "flowforge.run_id": run_id,
                    "flowforge.workflow_id": workflow_id,
                    "flowforge.node_count": data.get("node_count", 0),
                },
                start_time=timestamp,
            )
            with self._lock:
                self._run_spans[run_id] = span
            return
        if event_type in {"node.started", "node.succeeded", "node.failed", "node.skipped", "node.cancelled"}:
            if node_id is None:
                return
            key = (run_id, str(node_id))
            with self._lock:
                node_span = self._node_spans.get(key)
                run_span = self._run_spans.get(run_id)
            if event_type == "node.started":
                attributes: dict[str, object] = {
                    "flowforge.run_id": run_id,
                    "flowforge.workflow_id": workflow_id,
                    "flowforge.node_id": str(node_id),
                }
                if self._include_node_attributes:
                    for attr_key in ("node_type", "idempotency_key", "attempt"):
                        if attr_key in data:
                            attributes[f"flowforge.{attr_key}"] = data[attr_key]
                span = self._tracer.start_span(
                    f"workflow.node {node_id}",
                    kind=SpanKind.CONSUMER,
                    parent=run_span if run_span is not None else None,
                    attributes=attributes,
                    start_time=timestamp,
                )
                with self._lock:
                    self._node_spans[key] = span
                return
            if node_span is None:
                return
            if "attempts" in data:
                node_span.set_attribute("flowforge.attempts", data["attempts"])
            if "duration" in data:
                node_span.set_attribute("flowforge.duration", data["duration"])
            if "reason" in data:
                node_span.set_attribute("flowforge.skip_reason", data["reason"])
            error_payload = data.get("error")
            if isinstance(error_payload, Mapping):
                message = str(error_payload.get("message", "node failed"))
                error = RuntimeError(message)
                node_span.record_exception(error, escaped=False, capture_stacktrace=False)
                node_span.set_attribute(
                    "flowforge.error_code",
                    str(error_payload.get("code", "NODE_EXECUTION_ERROR")),
                )
                node_span.set_status(SpanStatus.ERROR)
            elif event_type in {"node.failed", "node.cancelled"}:
                node_span.set_status(SpanStatus.ERROR)
            else:
                node_span.set_status(SpanStatus.OK)
            node_span.end(end_time=timestamp)
            with self._lock:
                self._node_spans.pop(key, None)
            return
        if event_type in {"run.succeeded", "run.failed", "run.skipped", "run.cancelled"}:
            with self._lock:
                run_span = self._run_spans.pop(run_id, None)
            if run_span is None:
                return
            if "duration" in data:
                run_span.set_attribute("flowforge.duration", data["duration"])
            error_payload = data.get("error")
            if isinstance(error_payload, Mapping):
                error = RuntimeError(str(error_payload.get("message", "run failed")))
                run_span.record_exception(error, escaped=False, capture_stacktrace=False)
                run_span.set_attribute(
                    "flowforge.error_code",
                    str(error_payload.get("code", "RUN_EXECUTION_ERROR")),
                )
                run_span.set_status(SpanStatus.ERROR)
            elif event_type == "run.succeeded":
                run_span.set_status(SpanStatus.OK)
            elif event_type in {"run.failed", "run.cancelled"}:
                run_span.set_status(SpanStatus.ERROR)
            else:
                run_span.set_status(SpanStatus.UNSET)
            run_span.end(end_time=timestamp)


def observe_workflow(tracer: Tracer, runner: Any, **kwargs: Any) -> WorkflowTraceObserver:
    """Attach a WorkflowTraceObserver to an existing engine runner."""

    observer = WorkflowTraceObserver(tracer, **kwargs)
    runner.add_observer(observer)
    return observer


class DefaultTracer:
    """Small helper owning a tracer with an always-on in-memory default."""

    def __init__(
        self,
        tracer: Tracer | None = None,
        *,
        sampler: Sampler | None = None,
        resource: Mapping[str, object] | None = None,
    ) -> None:
        self._tracer = tracer if tracer is not None else Tracer(
            sampler=sampler if sampler is not None else AlwaysOnSampler(),
            resource=resource,
        )

    @property
    def tracer(self) -> Tracer:
        return self._tracer

    def __enter__(self) -> Tracer:
        return self._tracer

    def __exit__(self, *exc_info: Any) -> None:
        self._tracer.shutdown()


__all__ = [
    "DefaultTracer",
    "WorkflowTraceObserver",
    "current_span",
    "get_tracer",
    "observe_workflow",
    "query_span",
    "run_in_span",
    "span_from_headers",
    "span_scope",
    "start_as_current_span",
    "start_span",
    "trace_node",
    "trace_span",
    "trace_workflow_node",
]

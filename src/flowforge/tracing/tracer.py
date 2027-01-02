"""Tracer and span lifecycle management."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any

from .context import attach_context, detach_context, get_current_context, inject_headers
from .errors import (
    InvalidSpanNameError,
    SpanStateError,
    TracingValidationError,
)
from .exporters import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanProcessor,
)
from .models import (
    ExceptionRecord,
    SpanAttributeValue,
    SpanContext,
    SpanEvent,
    SpanId,
    SpanKind,
    SpanSnapshot,
    SpanStatus,
    TraceId,
    TraceState,
    ensure_utc,
    freeze_attribute_value,
    freeze_attributes,
)
from .sampling import ParentBasedSampler, Sampler

LOGGER = logging.getLogger(__name__)
_UNSET = object()
_CURRENT_SPAN: ContextVar["Span | None"] = ContextVar(
    "flowforge_tracing_current_span",
    default=None,
)


def _coerce_span_status(value: SpanStatus | str) -> SpanStatus:
    if isinstance(value, SpanStatus):
        return value
    try:
        return SpanStatus(value)
    except (TypeError, ValueError) as exc:
        raise TracingValidationError(
            f"Unsupported span status {value!r}",
            details={"allowed": [status.value for status in SpanStatus]},
        ) from exc


def current_span() -> Span | None:
    """Return the active span in the current execution context."""

    return _CURRENT_SPAN.get()


class Span:
    """Mutable, thread-safe span handle that emits an immutable snapshot at end."""

    __slots__ = (
        "_attributes", "_ended", "_events", "_exceptions", "_lock",
        "_monotonic_start", "_parent_id", "_resource", "_span_id",
        "_start_time", "_status", "_trace_id", "_tracer", "_tracestate",
        "_sampled", "_name", "_kind", "_end_time", "_duration_ns",
        "_context_tokens",
    )

    def __init__(
        self, *, tracer: Tracer, name: str, trace_id: TraceId, span_id: SpanId,
        parent_id: SpanId | None, kind: SpanKind, sampled: bool,
        tracestate: TraceState, start_time: datetime, monotonic_start: float,
        resource: Mapping[str, SpanAttributeValue],
        attributes: Mapping[str, SpanAttributeValue] | None = None,
    ) -> None:
        self._tracer, self._name = tracer, name
        self._trace_id, self._span_id = trace_id, span_id
        self._parent_id, self._kind = parent_id, kind
        self._sampled, self._tracestate = sampled, tracestate
        self._start_time = ensure_utc(start_time, field_name="start_time")
        self._monotonic_start, self._resource = monotonic_start, resource
        self._attributes: dict[str, SpanAttributeValue] = dict(attributes or {})
        self._events: list[SpanEvent] = []
        self._exceptions: list[ExceptionRecord] = []
        self._status, self._ended = SpanStatus.UNSET, False
        self._end_time: datetime | None = None
        self._duration_ns: int | None = None
        self._lock = threading.RLock()
        self._context_tokens: list[tuple[Token[SpanContext | None], Token[Span | None]]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def kind(self) -> SpanKind:
        return self._kind

    @property
    def trace_id(self) -> TraceId:
        return self._trace_id

    @property
    def span_id(self) -> SpanId:
        return self._span_id

    @property
    def parent_id(self) -> SpanId | None:
        return self._parent_id

    @property
    def start_time(self) -> datetime:
        return self._start_time

    @property
    def end_time(self) -> datetime | None:
        with self._lock:
            return self._end_time

    @property
    def duration_ns(self) -> int | None:
        with self._lock:
            return self._duration_ns

    @property
    def status(self) -> SpanStatus:
        with self._lock:
            return self._status

    @property
    def sampled(self) -> bool:
        return self._sampled

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._sampled and not self._ended

    @property
    def is_ended(self) -> bool:
        with self._lock:
            return self._ended

    @property
    def context(self) -> SpanContext:
        return SpanContext(
            trace_id=self._trace_id,
            span_id=self._span_id,
            sampled=self._sampled,
            tracestate=self._tracestate,
        )

    @property
    def tracer(self) -> Tracer:
        return self._tracer

    @property
    def attributes(self) -> Mapping[str, SpanAttributeValue]:
        with self._lock:
            return freeze_attributes(self._attributes)

    @property
    def events(self) -> tuple[SpanEvent, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def exceptions(self) -> tuple[ExceptionRecord, ...]:
        with self._lock:
            return tuple(self._exceptions)

    @property
    def traceparent(self) -> str:
        return self.context.to_traceparent()

    def start(self) -> Span:
        """Return this already-started span, rejecting ended spans."""

        with self._lock:
            if self._ended:
                raise SpanStateError(f"Span {self._name!r} has already ended")
        return self

    def set_attribute(self, key: str, value: object) -> bool:
        """Set one attribute; return False when the span is not recording."""

        if not isinstance(key, str) or not key.strip():
            raise TracingValidationError(
                "Span attribute keys must be non-empty strings",
                details={"key": repr(key)},
            )
        frozen = freeze_attribute_value(value, key=key)
        with self._lock:
            if not self._sampled or self._ended:
                return False
            self._attributes[key] = frozen
            return True

    def set_attributes(self, attributes: Mapping[str, object]) -> bool:
        """Set several attributes; return False when the span is not recording."""

        frozen = freeze_attributes(attributes)
        with self._lock:
            if not self._sampled or self._ended:
                return False
            self._attributes.update(frozen)
            return True

    def add_event(
        self,
        name: str,
        attributes: Mapping[str, object] | None = None,
        *,
        timestamp: datetime | None = None,
    ) -> bool:
        """Attach a timestamped event to the span."""

        event_time = ensure_utc(
            self._tracer._clock() if timestamp is None else timestamp,
            field_name="event.timestamp",
        )
        event = SpanEvent(name=name, timestamp=event_time, attributes=freeze_attributes(attributes))
        with self._lock:
            if not self._sampled or self._ended:
                return False
            self._events.append(event)
            return True

    def record_exception(
        self,
        error: BaseException,
        *,
        attributes: Mapping[str, object] | None = None,
        escaped: bool = False,
        capture_stacktrace: bool = True,
    ) -> bool:
        """Record an exception snapshot and a corresponding exception event."""

        record = ExceptionRecord.from_exception(
            error,
            escaped=escaped,
            capture_stacktrace=capture_stacktrace,
        )
        event_attributes: dict[str, object] = {
            "exception.type": record.type,
            "exception.message": record.message,
            "exception.escaped": record.escaped,
        }
        if attributes is not None:
            event_attributes.update(attributes)
        event_time = self._tracer._clock()
        with self._lock:
            if not self._sampled or self._ended:
                return False
            self._exceptions.append(record)
            self._events.append(
                SpanEvent(
                    name="exception",
                    timestamp=event_time,
                    attributes=freeze_attributes(event_attributes),
                )
            )
            return True

    def set_status(self, status: SpanStatus | str) -> bool:
        """Set the final span status."""

        normalized = _coerce_span_status(status)
        with self._lock:
            if not self._sampled or self._ended:
                return False
            self._status = normalized
            return True

    def snapshot(self) -> SpanSnapshot:
        """Return an immutable snapshot of the span as it currently stands."""

        with self._lock:
            return SpanSnapshot(
                trace_id=self._trace_id, span_id=self._span_id, parent_id=self._parent_id,
                name=self._name, kind=self._kind, start_time=self._start_time,
                end_time=self._end_time, duration_ns=self._duration_ns, status=self._status,
                attributes=freeze_attributes(self._attributes), events=tuple(self._events),
                exceptions=tuple(self._exceptions), resource=self._resource,
                sampled=self._sampled, tracestate=self._tracestate,
            )

    def to_dict(self) -> dict[str, Any]:
        return self.snapshot().to_dict()

    def end(
        self,
        *,
        end_time: datetime | None = None,
        status: SpanStatus | str | None = None,
        exception: BaseException | None = None,
    ) -> SpanSnapshot | None:
        """Finish the span once and notify processors for sampled spans."""

        with self._lock:
            if self._ended:
                return None
            resolved_end = ensure_utc(
                self._tracer._clock() if end_time is None else end_time,
                field_name="end_time",
            )
            if resolved_end < self._start_time:
                raise TracingValidationError("Span end_time cannot precede start_time")
            elapsed_seconds = max(0.0, self._tracer._monotonic() - self._monotonic_start)
            if end_time is not None:
                elapsed_seconds = max(0.0, (resolved_end - self._start_time).total_seconds())
            if exception is not None:
                record = ExceptionRecord.from_exception(exception, escaped=True)
                self._exceptions.append(record)
                self._events.append(
                    SpanEvent(
                        name="exception",
                        timestamp=resolved_end,
                        attributes={
                            "exception.type": record.type,
                            "exception.message": record.message,
                            "exception.escaped": True,
                        },
                    )
                )
                self._status = SpanStatus.ERROR
            if status is not None:
                self._status = _coerce_span_status(status)
            elif self._exceptions and self._status == SpanStatus.UNSET:
                self._status = SpanStatus.ERROR
            self._end_time = resolved_end
            self._duration_ns = max(0, int(round(elapsed_seconds * 1_000_000_000)))
            self._ended = True
            snapshot = self.snapshot()
        if self._sampled:
            self._tracer._notify_end(snapshot)
        return snapshot

    def __enter__(self) -> Span:
        context_token = attach_context(self.context)
        span_token = _CURRENT_SPAN.set(self)
        with self._lock:
            self._context_tokens.append((context_token, span_token))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: Any,
    ) -> None:
        try:
            if exc is not None:
                self.record_exception(exc, escaped=True, capture_stacktrace=True)
                self.set_status(SpanStatus.ERROR)
            elif self.status == SpanStatus.UNSET:
                self.set_status(SpanStatus.OK)
            self.end()
        finally:
            with self._lock:
                context_token, span_token = self._context_tokens.pop()
            _CURRENT_SPAN.reset(span_token)
            detach_context(context_token)


class Tracer:
    """Creates spans, applies sampling, and dispatches them to processors."""

    def __init__(
        self, *, sampler: Sampler | None = None, processors: Sequence[SpanProcessor] = (),
        exporter: SpanExporter | None = None, resource: Mapping[str, object] | None = None,
        name: str = "flowforge", clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        if sampler is not None and not isinstance(sampler, Sampler):
            raise TracingValidationError("Tracer.sampler must implement Sampler")
        if isinstance(processors, (str, bytes)) or not isinstance(processors, Sequence):
            raise TracingValidationError("Tracer.processors must be a sequence")
        if any(not isinstance(item, SpanProcessor) for item in processors):
            raise TracingValidationError("Tracer processors must implement SpanProcessor")
        if exporter is not None and not isinstance(exporter, SpanExporter):
            raise TracingValidationError("Tracer.exporter must implement SpanExporter")
        if not isinstance(name, str) or not name.strip():
            raise TracingValidationError("Tracer.name must be a non-empty string")
        if clock is not None and not callable(clock):
            raise TracingValidationError("Tracer.clock must be callable")
        if monotonic is not None and not callable(monotonic):
            raise TracingValidationError("Tracer.monotonic must be callable")
        processor_list = list(processors)
        if exporter is not None:
            processor_list.append(SimpleSpanProcessor(exporter))
        self._sampler = sampler if sampler is not None else ParentBasedSampler()
        self._processors = processor_list
        self._resource = freeze_attributes(resource)
        self._name = name
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._shutdown = False
        self._lock = threading.RLock()

    name = property(lambda self: self._name)
    sampler = property(lambda self: self._sampler)

    @property
    def resource(self) -> Mapping[str, SpanAttributeValue]:
        return self._resource

    @property
    def processors(self) -> tuple[SpanProcessor, ...]:
        with self._lock:
            return tuple(self._processors)

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def add_processor(self, processor: SpanProcessor) -> None:
        if not isinstance(processor, SpanProcessor):
            raise TracingValidationError(
                "processor must implement SpanProcessor",
                details={"value_type": type(processor).__name__},
            )
        with self._lock:
            if self._shutdown:
                raise SpanStateError("Tracer is shut down")
            self._processors.append(processor)

    def _notify_start(self, snapshot: SpanSnapshot) -> None:
        for processor in self.processors:
            try:
                processor.on_start(snapshot)
            except Exception:
                LOGGER.exception("FlowForge span processor failed during on_start")

    def _notify_end(self, snapshot: SpanSnapshot) -> None:
        for processor in self.processors:
            try:
                processor.on_end(snapshot)
            except Exception:
                LOGGER.exception("FlowForge span processor failed during on_end")

    def _resolve_parent(
        self, context: SpanContext | None | object,
        parent: Span | SpanContext | None | object,
    ) -> SpanContext | None:
        explicit = context if context is not _UNSET else parent
        if isinstance(explicit, Span):
            return explicit.context
        if isinstance(explicit, SpanContext):
            return explicit
        if explicit is None:
            return None
        if explicit is _UNSET:
            return get_current_context()
        raise TracingValidationError(
            "Span parent must be a Span, SpanContext, or None",
            details={"value_type": type(explicit).__name__},
        )

    def start_span(
        self,
        name: str,
        *,
        kind: SpanKind | str = SpanKind.INTERNAL,
        context: SpanContext | None | object = _UNSET,
        parent: Span | SpanContext | None | object = _UNSET,
        attributes: Mapping[str, object] | None = None,
        start_time: datetime | None = None,
    ) -> Span:
        """Start a span immediately, inheriting the active parent by default."""

        with self._lock:
            if self._shutdown:
                raise SpanStateError("Tracer is shut down")
        if not isinstance(name, str) or not name.strip():
            raise InvalidSpanNameError(name)
        if not isinstance(kind, SpanKind):
            try:
                kind = SpanKind(kind)
            except (TypeError, ValueError) as exc:
                raise TracingValidationError(
                    f"Unsupported span kind {kind!r}",
                    details={"allowed": [item.value for item in SpanKind]},
                ) from exc
        parent_context = self._resolve_parent(context, parent)
        trace_id = (
            TraceId.generate() if parent_context is None else parent_context.trace_id
        )
        parent_id = None if parent_context is None else parent_context.span_id
        parent_sampled = None if parent_context is None else parent_context.sampled
        tracestate = TraceState() if parent_context is None else parent_context.tracestate
        span_id = self._next_span_id(parent_id)
        frozen_attributes = freeze_attributes(attributes)
        sampled = self._sampler.should_sample(
            trace_id,
            parent_sampled=parent_sampled,
            name=name,
            attributes=frozen_attributes,
        )
        resolved_start = ensure_utc(
            self._clock() if start_time is None else start_time,
            field_name="start_time",
        )
        span = Span(
            tracer=self,
            name=name,
            trace_id=trace_id,
            span_id=span_id,
            parent_id=parent_id,
            kind=kind,
            sampled=bool(sampled),
            tracestate=tracestate,
            start_time=resolved_start,
            monotonic_start=self._monotonic(),
            resource=self._resource,
            attributes=frozen_attributes,
        )
        if span.sampled:
            self._notify_start(span.snapshot())
        return span

    def _next_span_id(self, parent_id: SpanId | None) -> SpanId:
        span_id = SpanId.generate()
        return SpanId.generate() if span_id == parent_id else span_id

    @contextmanager
    def use_span(
        self,
        span: Span,
        *,
        end_on_exit: bool = False,
        set_status_on_exception: bool = True,
    ) -> Iterator[Span]:
        """Make a span the active context without automatically ending it."""

        if not isinstance(span, Span) or span.tracer is not self:
            raise TracingValidationError("use_span requires a span from this tracer")
        context_token = attach_context(span.context)
        span_token = _CURRENT_SPAN.set(span)
        try:
            yield span
        except BaseException as exc:
            if end_on_exit and span.is_recording:
                span.record_exception(exc, escaped=True)
                if set_status_on_exception:
                    span.set_status(SpanStatus.ERROR)
            raise
        else:
            if end_on_exit and span.status == SpanStatus.UNSET:
                span.set_status(SpanStatus.OK)
        finally:
            if end_on_exit:
                span.end()
            _CURRENT_SPAN.reset(span_token)
            detach_context(context_token)

    @contextmanager
    def start_as_current_span(
        self, name: str,
        *,
        kind: SpanKind | str = SpanKind.INTERNAL,
        context: SpanContext | None | object = _UNSET,
        parent: Span | SpanContext | None | object = _UNSET,
        attributes: Mapping[str, object] | None = None,
        start_time: datetime | None = None,
    ) -> Iterator[Span]:
        """Start and activate a span, ending it automatically on context exit."""

        span = self.start_span(
            name,
            kind=kind,
            context=context,
            parent=parent,
            attributes=attributes,
            start_time=start_time,
        )
        with self.use_span(span, end_on_exit=True):
            yield span

    def inject_headers(
        self, carrier: Mapping[str, str] | None = None,
        *, context: SpanContext | None = None,
    ) -> dict[str, str]:
        """Convenience wrapper around propagation header injection."""

        return inject_headers(dict(carrier or {}), context)

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        """Force all registered processors to flush queued spans."""

        return all(
            processor.force_flush(timeout_millis) for processor in self.processors
        )

    def shutdown(self) -> None:
        """Shut down all processors once."""

        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            processors = tuple(self._processors)
        for processor in processors:
            try:
                processor.shutdown()
            except Exception:
                LOGGER.exception("FlowForge shutdown failed")

    def __enter__(self) -> Tracer:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: Any,
    ) -> None:
        self.shutdown()


__all__ = [
    "Span",
    "Tracer",
    "current_span",
]

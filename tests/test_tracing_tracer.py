"""Unit tests for tracer/span lifecycle, context propagation, and bridge helpers."""

from __future__ import annotations

import contextvars
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import MappingProxyType, SimpleNamespace
from typing import Any

from flowforge.tracing import (
    AlwaysOffSampler, Baggage, BAGGAGE_HEADER, BatchSpanProcessor, DefaultTracer,
    ExceptionRecord, InMemorySpanExporter, InvalidBaggageError, InvalidSpanNameError,
    InvalidTraceParentError, ParentBasedSampler, SimpleSpanProcessor, Span, SpanContext,
    SpanId, SpanKind, SpanProcessor, SpanStateError, SpanStatus, TRACEPARENT_HEADER,
    TRACESTATE_HEADER, TraceId, Tracer, TracingValidationError, WorkflowTraceObserver,
    attach_baggage, attach_context, current_span, detach_baggage, detach_context,
    extract_baggage, extract_context, extract_headers, get_current_baggage,
    get_current_context, get_tracer, inject_headers, observe_workflow, query_span,
    run_in_span, set_current_baggage, set_current_context, span_from_headers, span_scope,
    start_as_current_span, start_span, trace_node, trace_span, trace_workflow_node,
    use_baggage, use_context,
)

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN_ID = "00f067aa0ba902b7"
PARENT = f"00-{TRACE_ID}-{SPAN_ID}-01"
START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def fixed_clock(moment: datetime = START):
    return lambda: moment


def make_event(
    event_type: str,
    *,
    run_id: str = "run-1",
    workflow_id: str = "wf-1",
    node_id: str | None = None,
    data: dict[str, Any] | None = None,
    timestamp: datetime | None = START,
) -> SimpleNamespace:
    return SimpleNamespace(
        event_type=event_type, run_id=run_id, workflow_id=workflow_id,
        node_id=node_id, data=data or {}, timestamp=timestamp,
    )


class RecordingProcessor(SpanProcessor):
    def __init__(self) -> None:
        self.started: list[Any] = []; self.ended: list[Any] = []
        self.flushed = 0; self.shutdowns = 0

    def on_start(self, span: Any) -> None:
        self.started.append(span)

    def on_end(self, span: Any) -> None:
        self.ended.append(span)

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        self.flushed += 1; return True

    def shutdown(self, timeout_millis: int | None = None) -> None:
        self.shutdowns += 1


class FailingProcessor(SpanProcessor):
    def on_start(self, span: Any) -> None:
        raise RuntimeError("start failed")

    def on_end(self, span: Any) -> None:
        raise RuntimeError("end failed")

    def shutdown(self, timeout_millis: int | None = None) -> None:
        raise RuntimeError("shutdown failed")


class ContextPropagationTests(unittest.TestCase):
    def test_defaults_and_set_attach_detach_context(self) -> None:
        self.assertIsNone(get_current_context()); self.assertEqual(get_current_baggage(), Baggage())
        context = SpanContext.from_traceparent(PARENT)
        token = set_current_context(context); self.assertIs(get_current_context(), context)
        detach_context(token); token = attach_context(context)
        self.assertIs(get_current_context(), context); detach_context(token)
        self.assertIsNone(get_current_context())

    def test_use_context_nested_and_exception_safe(self) -> None:
        outer = SpanContext.from_traceparent(PARENT)
        inner = SpanContext(TraceId("a" * 32), SpanId("b" * 16))
        with use_context(outer):
            with use_context(inner):
                self.assertIs(get_current_context(), inner)
            self.assertIs(get_current_context(), outer)
        with self.assertRaises(ValueError):
            with use_context(outer):
                raise ValueError("boom")
        self.assertIsNone(get_current_context())

    def test_baggage_set_attach_use_and_invalid_type(self) -> None:
        outer = Baggage((("outer", "1"),)); inner = Baggage((("inner", "2"),))
        token = set_current_baggage(outer); self.assertIs(get_current_baggage(), outer)
        detach_baggage(token); token = attach_baggage(outer); detach_baggage(token)
        with use_baggage(outer):
            with use_baggage(inner):
                self.assertIs(get_current_baggage(), inner)
            self.assertIs(get_current_baggage(), outer)
        self.assertEqual(get_current_baggage(), Baggage())
        with self.assertRaises(InvalidBaggageError):
            set_current_baggage({"a": "b"})  # type: ignore[arg-type]

    def test_contextvar_does_not_leak_to_other_threads(self) -> None:
        seen: list[Any] = []
        token = set_current_context(SpanContext.from_traceparent(PARENT))
        worker = threading.Thread(target=lambda: seen.append(get_current_context()))
        worker.start(); worker.join(); detach_context(token); self.assertEqual(seen, [None])

    def test_copied_context_propagates_to_other_threads(self) -> None:
        context = SpanContext.from_traceparent(PARENT); baggage = Baggage((("tenant", "acme"),))
        with use_context(context), use_baggage(baggage):
            copied = contextvars.copy_context()
            observed: list[Any] = []
            target = lambda: observed.append((get_current_context(), get_current_baggage()))
            worker = threading.Thread(target=lambda: copied.run(target))
            worker.start(); worker.join()
        self.assertEqual(observed, [(context, baggage)])

    def test_inject_headers_from_active_state(self) -> None:
        context = SpanContext.from_traceparent(PARENT, tracestate="vendor=value")
        baggage = Baggage((("tenant", "acme"),))
        with use_context(context), use_baggage(baggage):
            headers = inject_headers()
        self.assertEqual(headers, {
            TRACEPARENT_HEADER: PARENT,
            TRACESTATE_HEADER: "vendor=value",
            BAGGAGE_HEADER: "tenant=acme",
        })

    def test_inject_headers_carrier_and_optional_headers(self) -> None:
        carrier = {
            "x-request-id": "123",
            TRACESTATE_HEADER: "stale=value",
            BAGGAGE_HEADER: "stale=value",
        }
        result = inject_headers(carrier, SpanContext.from_traceparent(PARENT), include_baggage=False)
        self.assertIsNot(result, carrier)
        self.assertEqual(carrier["x-request-id"], "123")
        self.assertEqual(carrier[TRACEPARENT_HEADER], PARENT)
        self.assertNotIn(TRACESTATE_HEADER, result)
        self.assertEqual(result[BAGGAGE_HEADER], "stale=value")
        result = inject_headers(context=SpanContext.from_traceparent(PARENT))
        self.assertEqual(result[TRACEPARENT_HEADER], PARENT)

    def test_inject_headers_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            inject_headers(MappingProxyType({"x": "y"}))  # type: ignore[arg-type]
        with self.assertRaises(InvalidTraceParentError):
            inject_headers(context="invalid")  # type: ignore[arg-type]
        with self.assertRaises(InvalidBaggageError):
            inject_headers(context=SpanContext.from_traceparent(PARENT), baggage={"a": "b"})  # type: ignore[arg-type]

    def test_extract_headers_case_insensitive_roundtrip(self) -> None:
        extracted = extract_headers({
            "TraceParent": PARENT, "TraceState": "vendor=value",
            "Baggage": "tenant=acme,city=%E5%8C%97%E4%BA%AC",
        })
        self.assertEqual(extracted.trace_id, TRACE_ID); self.assertEqual(extracted.span_id, SPAN_ID)
        self.assertTrue(extracted.sampled)
        self.assertEqual(extracted.tracestate["vendor"], "value")
        self.assertEqual(extracted.baggage["city"], "北京")
        context, baggage = extracted
        self.assertIs(context, extracted.context); self.assertIs(baggage, extracted.baggage)
        self.assertEqual(extracted.traceparent, PARENT)

    def test_extract_missing_headers_are_empty(self) -> None:
        self.assertIsNone(extract_context({})); self.assertEqual(extract_baggage({}), Baggage())
        extracted = extract_headers({})
        self.assertIsNone(extracted.trace_id); self.assertIsNone(extracted.span_id)
        self.assertIsNone(extracted.sampled); self.assertIsNone(extracted.tracestate)
        self.assertIsNone(extracted.traceparent)

    def test_extract_ignore_invalid_and_default_raise(self) -> None:
        bad_parent = {TRACEPARENT_HEADER: "bad"}
        bad_state = {TRACEPARENT_HEADER: PARENT, TRACESTATE_HEADER: "Bad=value"}
        bad_baggage = {BAGGAGE_HEADER: "broken"}
        self.assertIsNone(extract_context(bad_parent, ignore_invalid=True))
        self.assertIsNone(extract_context(bad_state, ignore_invalid=True))
        self.assertEqual(extract_baggage(bad_baggage, ignore_invalid=True), Baggage())
        with self.assertRaises(InvalidTraceParentError): extract_context(bad_parent)
        with self.assertRaises(InvalidBaggageError):
            extract_headers({TRACEPARENT_HEADER: PARENT, BAGGAGE_HEADER: "broken"})

    def test_context_validation_errors(self) -> None:
        with self.assertRaises(InvalidTraceParentError): set_current_context("invalid")  # type: ignore[arg-type]
        with self.assertRaises(InvalidTraceParentError): extract_context([])  # type: ignore[arg-type]
        with self.assertRaises(InvalidTraceParentError):
            extract_context({TRACEPARENT_HEADER: 123})  # type: ignore[dict-item]


class SpanLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.tracer = Tracer(
            exporter=self.exporter, clock=fixed_clock(), monotonic=lambda: 10.0,
            resource={"service.name": "tests"},
        )

    def tearDown(self) -> None:
        self.tracer.shutdown()

    def test_start_span_properties_kind_and_start_time(self) -> None:
        span = self.tracer.start_span("operation", kind=SpanKind.SERVER, attributes={"a": 1})
        self.assertIsInstance(span.trace_id, TraceId); self.assertIsInstance(span.span_id, SpanId)
        self.assertIsNone(span.parent_id); self.assertEqual(span.name, "operation")
        self.assertIs(span.kind, SpanKind.SERVER)
        self.assertEqual(span.attributes["a"], 1)
        self.assertEqual(span.start_time, START)
        self.assertTrue(span.is_recording); self.assertFalse(span.is_ended)
        span.end()
        span = self.tracer.start_span("client", kind="client", start_time=datetime(2026, 1, 2, 3, 4, 5))
        self.assertIs(span.kind, SpanKind.CLIENT); self.assertEqual(span.start_time, START)
        span.end()
        with self.assertRaises(TracingValidationError):
            self.tracer.start_span("operation", kind="unknown")

    def test_span_name_validation(self) -> None:
        for name in ("", "   "):
            with self.subTest(name=name), self.assertRaises(InvalidSpanNameError):
                self.tracer.start_span(name)

    def test_start_returns_self_and_rejects_ended(self) -> None:
        span = self.tracer.start_span("operation")
        self.assertIs(span.start(), span); span.end()
        with self.assertRaises(SpanStateError): span.start()

    def test_end_returns_snapshot_with_times(self) -> None:
        span = self.tracer.start_span("operation")
        snapshot = span.end(end_time=START + timedelta(seconds=2))
        self.assertEqual((snapshot.end_time, snapshot.duration_ns), (START + timedelta(seconds=2), 2_000_000_000))  # type: ignore[union-attr]
        self.assertEqual(span.duration_ns, 2_000_000_000); self.assertTrue(span.is_ended)

    def test_end_uses_monotonic_duration_without_end_time(self) -> None:
        ticks = iter((10.0, 10.25))
        tracer = Tracer(clock=fixed_clock(), monotonic=lambda: next(ticks))
        snapshot = tracer.start_span("operation").end()
        self.assertEqual(snapshot.duration_ns, 250_000_000)  # type: ignore[union-attr]

    def test_end_is_idempotent_and_validates_time(self) -> None:
        span = self.tracer.start_span("operation", start_time=START)
        with self.assertRaises(TracingValidationError):
            span.end(end_time=START - timedelta(seconds=1))
        self.assertFalse(span.is_ended); self.assertIsNotNone(span.end())
        self.assertIsNone(span.end())
        self.assertEqual(len(self.exporter.get_finished_spans()), 1)

    def test_end_status_and_exception_options(self) -> None:
        snapshot = self.tracer.start_span("error").end(status=SpanStatus.ERROR, exception=ValueError("bad"))
        self.assertIs(snapshot.status, SpanStatus.ERROR)  # type: ignore[union-attr]
        self.assertEqual(snapshot.exceptions[0].type, "ValueError")  # type: ignore[union-attr]
        self.assertEqual(snapshot.events[0].name, "exception")  # type: ignore[union-attr]

    def test_snapshot_context_resource_and_to_dict(self) -> None:
        span = self.tracer.start_span("operation", attributes={"key": "value"})
        snapshot = span.snapshot()
        self.assertIsNone(snapshot.end_time); self.assertEqual(snapshot.attributes["key"], "value")
        self.assertEqual(snapshot.resource["service.name"], "tests")
        self.assertEqual(span.context.trace_id, span.trace_id); self.assertEqual(span.context.span_id, span.span_id)
        self.assertEqual(span.traceparent, span.context.to_traceparent())
        self.assertEqual(span.to_dict(), snapshot.to_dict())
        span.end()

    def test_child_inherits_parent_and_context(self) -> None:
        parent = self.tracer.start_span("parent")
        child = self.tracer.start_span("child", parent=parent)
        self.assertEqual((child.trace_id, child.parent_id), (parent.trace_id, parent.span_id))
        self.assertNotEqual(child.span_id, parent.span_id)
        child.end(); parent.end()
        context = SpanContext.from_traceparent(PARENT, tracestate="vendor=value")
        remote_child = self.tracer.start_span("remote", parent=context)
        self.assertEqual((remote_child.trace_id, remote_child.parent_id), (context.trace_id, context.span_id))
        self.assertEqual(remote_child.context.tracestate["vendor"], "value")
        remote_child.end()

    def test_parent_none_context_precedence_and_validation(self) -> None:
        parent = self.tracer.start_span("parent")
        root = self.tracer.start_span("root", parent=None)
        self.assertIsNone(root.parent_id); self.assertNotEqual(root.trace_id, parent.trace_id)
        root.end()
        parent.end()
        explicit = SpanContext.from_traceparent(PARENT)
        span = self.tracer.start_span("child", context=explicit, parent=None)
        self.assertEqual(span.trace_id, TRACE_ID); self.assertEqual(span.parent_id, SPAN_ID)
        span.end()
        with self.assertRaises(TracingValidationError):
            self.tracer.start_span("child", parent=object())

    def test_set_attribute_scalars_sequences_and_read_only_view(self) -> None:
        span = self.tracer.start_span("operation")
        values = {"bool": True, "int": 3, "float": 1.5, "str": "text", "list": [1, "a"]}
        for key, value in values.items(): self.assertTrue(span.set_attribute(key, value))
        self.assertEqual(span.attributes["list"], (1, "a"))
        with self.assertRaises(TypeError): span.attributes["a"] = 2  # type: ignore[index]
        span.end()

    def test_set_attribute_validation_and_after_end(self) -> None:
        span = self.tracer.start_span("operation")
        invalid = [("bad", float("nan")), ("bad", float("inf")), ("bad", float("-inf")),
                   ("nested", [[1]]), ("", "value"), ("   ", "value")]
        for index, (key, value) in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(TracingValidationError): span.set_attribute(key, value)
        span.end()
        self.assertFalse(span.set_attribute("a", 1)); self.assertFalse(span.set_attributes({"a": 1}))

    def test_set_attributes_updates_and_validates_mapping(self) -> None:
        span = self.tracer.start_span("operation")
        self.assertTrue(span.set_attributes({"a": 1, "b": "two"}))
        self.assertEqual((span.attributes["a"], span.attributes["b"]), (1, "two"))
        with self.assertRaises(TracingValidationError): span.set_attributes([("a", 1)])  # type: ignore[arg-type]
        span.end()

    def test_add_event_uses_clock_custom_time_and_validates(self) -> None:
        span = self.tracer.start_span("operation")
        self.assertTrue(span.add_event("checkpoint", {"step": 1}))
        timestamp = START + timedelta(seconds=5)
        self.assertTrue(span.add_event("late", timestamp=timestamp))
        self.assertEqual(span.events[0].timestamp, START); self.assertEqual(span.events[0].attributes["step"], 1)
        self.assertEqual(span.events[1].timestamp, timestamp)
        with self.assertRaises(InvalidSpanNameError): span.add_event(" ")
        span.end()
        self.assertFalse(span.add_event("late"))

    def test_record_exception_fields_options_and_validation(self) -> None:
        span = self.tracer.start_span("operation")
        self.assertTrue(span.record_exception(KeyError("missing"), escaped=True, attributes={"extra": "yes"}))
        record = span.exceptions[0]
        self.assertIsInstance(record, ExceptionRecord)
        self.assertEqual(record.type, "KeyError"); self.assertTrue(record.escaped)
        self.assertTrue(record.stacktrace); self.assertEqual(span.events[0].attributes["extra"], "yes")
        span.record_exception(RuntimeError("x"), capture_stacktrace=False)
        self.assertEqual(span.exceptions[1].stacktrace, "")
        with self.assertRaises(TracingValidationError): span.record_exception("bad")  # type: ignore[arg-type]
        span.end()
        self.assertFalse(span.record_exception(RuntimeError("late")))

    def test_set_status_string_invalid_and_after_end(self) -> None:
        span = self.tracer.start_span("operation")
        self.assertTrue(span.set_status("ok"))
        self.assertIs(span.status, SpanStatus.OK)
        with self.assertRaises(TracingValidationError): span.set_status("unknown")
        span.end()
        self.assertFalse(span.set_status(SpanStatus.ERROR))

    def test_span_context_manager_restores_state(self) -> None:
        self.assertIsNone(current_span())
        with self.tracer.start_span("operation") as span:
            self.assertIs(current_span(), span)
            self.assertEqual(get_current_context(), span.context)
        self.assertIsNone(current_span()); self.assertIsNone(get_current_context())
        self.assertIs(span.status, SpanStatus.OK); self.assertTrue(span.is_ended)

    def test_span_context_manager_marks_exception_span_error(self) -> None:
        with self.assertRaises(ValueError):
            with self.tracer.start_span("operation") as span:
                raise ValueError("boom")
        self.assertIs(span.status, SpanStatus.ERROR); self.assertTrue(span.exceptions[0].escaped)

    def test_nested_start_as_current_span_inherits_parent(self) -> None:
        with self.tracer.start_as_current_span("parent") as parent:
            with self.tracer.start_as_current_span("child") as child:
                self.assertEqual((child.trace_id, child.parent_id), (parent.trace_id, parent.span_id))
                self.assertIs(current_span(), child)
            self.assertIs(current_span(), parent)
        self.assertIsNone(current_span())

    def test_use_span_without_end_and_foreign_span(self) -> None:
        span = self.tracer.start_span("operation")
        with self.tracer.use_span(span) as active:
            self.assertIs(active, span)
        self.assertFalse(span.is_ended); span.end()
        foreign = Tracer().start_span("foreign")
        with self.assertRaises(TracingValidationError):
            with self.tracer.use_span(foreign):
                pass
        foreign.end()


class TracerConfigurationTests(unittest.TestCase):
    def test_default_tracer_properties(self) -> None:
        tracer = Tracer()
        self.assertEqual(tracer.name, "flowforge"); self.assertIsInstance(tracer.sampler, ParentBasedSampler)
        self.assertEqual(tracer.processors, ()); self.assertFalse(tracer.is_shutdown)
        self.assertEqual(dict(tracer.resource), {})

    def test_invalid_configuration_rejected(self) -> None:
        cases = ({"sampler": object()}, {"processors": "bad"}, {"processors": None}, {"processors": (object(),)},
                 {"exporter": object()}, {"name": " "}, {"clock": "clock"}, {"monotonic": 123})
        for index, kwargs in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(TracingValidationError): Tracer(**kwargs)  # type: ignore[arg-type]

    def test_add_processor_and_shutdown_rules(self) -> None:
        tracer = Tracer(); processor = RecordingProcessor()
        tracer.add_processor(processor)
        self.assertEqual(tracer.processors, (processor,))
        with self.assertRaises(TracingValidationError):
            tracer.add_processor(object())  # type: ignore[arg-type]
        tracer.shutdown()
        with self.assertRaises(SpanStateError): tracer.add_processor(RecordingProcessor())
        with self.assertRaises(SpanStateError): tracer.start_span("operation")

    def test_processors_receive_start_and_end(self) -> None:
        processor = RecordingProcessor(); tracer = Tracer(processors=(processor,), clock=fixed_clock())
        span = tracer.start_span("operation")
        span.end()
        self.assertEqual(len(processor.started), 1)
        self.assertEqual(processor.ended[0].span_id, span.span_id)

    def test_unsampled_span_does_not_notify_processors(self) -> None:
        processor = RecordingProcessor()
        tracer = Tracer(sampler=AlwaysOffSampler(), processors=(processor,))
        tracer.start_span("operation").end()
        self.assertEqual(processor.started, [])
        self.assertEqual(processor.ended, [])

    def test_processor_failures_are_isolated(self) -> None:
        processor = RecordingProcessor(); tracer = Tracer(processors=(FailingProcessor(), processor), clock=fixed_clock())
        with self.assertLogs("flowforge.tracing.tracer", level="ERROR"):
            tracer.start_span("operation").end()
        self.assertEqual((len(processor.started), len(processor.ended)), (1, 1))

    def test_force_flush_shutdown_and_context_manager(self) -> None:
        processor = RecordingProcessor(); tracer = Tracer(processors=(processor,))
        self.assertTrue(tracer.force_flush(100))
        tracer.shutdown(); tracer.shutdown()
        self.assertEqual(processor.flushed, 1); self.assertEqual(processor.shutdowns, 1)
        self.assertTrue(tracer.is_shutdown)
        failing = Tracer(processors=(FailingProcessor(),))
        with self.assertLogs("flowforge.tracing.tracer", level="ERROR"):
            failing.shutdown()
        self.assertTrue(failing.is_shutdown)
        with Tracer(processors=(RecordingProcessor(),)) as managed:
            self.assertFalse(managed.is_shutdown)
        self.assertTrue(managed.is_shutdown)

    def test_tracer_inject_headers_uses_active_context(self) -> None:
        tracer = Tracer()
        with tracer.start_as_current_span("operation") as span:
            headers = tracer.inject_headers({"x-id": "1"})
        self.assertEqual(headers["x-id"], "1")
        self.assertEqual(headers[TRACEPARENT_HEADER], span.traceparent)

    def test_simple_and_batch_processor_integration(self) -> None:
        simple_exporter = InMemorySpanExporter()
        simple_tracer = Tracer(processors=(SimpleSpanProcessor(simple_exporter),), clock=fixed_clock())
        simple_tracer.start_span("operation").end()
        self.assertEqual(len(simple_exporter.get_finished_spans()), 1)
        batch_exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(batch_exporter, schedule_delay_millis=60_000)
        batch_tracer = Tracer(processors=(processor,), clock=fixed_clock())
        batch_tracer.start_span("operation").end()
        self.assertTrue(batch_tracer.force_flush())
        self.assertEqual(len(batch_exporter.get_finished_spans()), 1)
        batch_tracer.shutdown()


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.tracer = Tracer(exporter=self.exporter, clock=fixed_clock())

    def tearDown(self) -> None:
        self.tracer.shutdown()

    def test_get_tracer_configures_tracer(self) -> None:
        exporter = InMemorySpanExporter()
        tracer = get_tracer("custom", exporter=exporter, resource={"env": "test"})
        self.assertEqual(tracer.name, "custom"); self.assertEqual(tracer.resource["env"], "test")
        tracer.start_span("operation").end()
        self.assertEqual(len(exporter.get_finished_spans()), 1)
        tracer.shutdown()

    def test_module_start_span_and_context_manager(self) -> None:
        span = start_span(self.tracer, "operation")
        self.assertIsInstance(span, Span); span.end()
        with start_as_current_span(self.tracer, "scoped") as scoped:
            self.assertIs(current_span(), scoped)
        self.assertTrue(scoped.is_ended)

    def test_span_scope_propagates_and_restores_baggage(self) -> None:
        baggage = Baggage((("tenant", "acme"),))
        with span_scope(self.tracer, "operation", baggage=baggage) as span:
            self.assertIs(current_span(), span)
            self.assertEqual(get_current_baggage(), baggage)
            self.assertIn("tenant=acme", inject_headers()[BAGGAGE_HEADER])
        self.assertEqual(get_current_baggage(), Baggage()); self.assertTrue(span.is_ended)

    def test_query_span_returns_context_manager(self) -> None:
        with query_span(self.tracer, "query", attributes={"sql": "select 1"}) as span:
            self.assertEqual(span.attributes["sql"], "select 1")
        self.assertTrue(span.is_ended)

    def test_trace_span_decorator_metadata_and_result(self) -> None:
        @trace_span(self.tracer, "decorated", attributes={"component": "api"})
        def add(left: int, right: int) -> int:
            """Add two numbers."""
            return left + right
        self.assertEqual(add(2, 3), 5); self.assertEqual(add.__name__, "add")
        self.assertEqual(add.__doc__, "Add two numbers.")
        exported = self.exporter.get_finished_spans()[0]
        self.assertEqual(exported.name, "decorated")
        self.assertEqual(exported.attributes["component"], "api")
        self.assertIs(exported.status, SpanStatus.OK)

    def test_trace_span_default_name_and_exception(self) -> None:
        @trace_span(self.tracer)
        def named_function() -> None:
            pass
        named_function()
        self.assertIn("named_function", self.exporter.get_finished_spans()[0].name)
        @trace_span(self.tracer, "failing")
        def fail() -> None:
            raise ValueError("failed")
        with self.assertRaises(ValueError):
            fail()
        exported = self.exporter.get_finished_spans()[1]
        self.assertIs(exported.status, SpanStatus.ERROR); self.assertTrue(exported.exceptions[0].escaped)

    def test_trace_span_baggage_node_and_run_in_span(self) -> None:
        baggage = Baggage((("region", "eu"),))
        observed: list[Baggage] = []
        @trace_span(self.tracer, "with-baggage", baggage=baggage)
        def handler() -> None:
            observed.append(get_current_baggage())
        @trace_node(self.tracer, "node")
        def node_handler() -> None:
            pass
        with use_baggage(Baggage((("outer", "1"),))):
            handler()
            self.assertEqual(get_current_baggage()["outer"], "1")
        self.assertEqual(observed, [baggage])
        node_handler()
        seen: list[Span] = []
        result = run_in_span(
            self.tracer, "work", lambda span: (seen.append(span) or span.name),
            kind=SpanKind.PRODUCER, attributes={"queue": "jobs"},
        )
        self.assertEqual(result, "work"); self.assertIs(seen[0].kind, SpanKind.PRODUCER)
        self.assertTrue(seen[0].is_ended)
        self.assertIs(self.exporter.get_finished_spans()[1].kind, SpanKind.CONSUMER)

    def test_trace_workflow_node_adds_attributes(self) -> None:
        @trace_workflow_node(self.tracer, workflow_id="wf-1", run_id="run-1")
        def node(payload: str) -> str:
            return payload.upper()
        self.assertEqual(node("abc"), "ABC")
        exported = self.exporter.get_finished_spans()[0]
        self.assertEqual(exported.name, "workflow.node node")
        self.assertEqual(exported.attributes["flowforge.node"], "node")
        self.assertEqual(exported.attributes["flowforge.workflow_id"], "wf-1")
        self.assertEqual(exported.attributes["flowforge.run_id"], "run-1")
        self.assertIs(exported.kind, SpanKind.CONSUMER)

    def test_span_from_headers_inherits_remote_parent(self) -> None:
        span = span_from_headers(self.tracer, "remote", {TRACEPARENT_HEADER: PARENT})
        self.assertEqual(span.trace_id, TRACE_ID); self.assertEqual(span.parent_id, SPAN_ID)
        span.end()

    def test_default_tracer_and_observe_workflow(self) -> None:
        with DefaultTracer() as tracer:
            self.assertIsInstance(tracer, Tracer)
            self.assertTrue(tracer.start_span("operation").sampled)
        self.assertTrue(tracer.is_shutdown)
        observers: list[Any] = []
        runner = SimpleNamespace(add_observer=observers.append)
        self.assertEqual(observe_workflow(self.tracer, runner), observers[0])
        with self.assertRaises(TracingValidationError):
            WorkflowTraceObserver(object())  # type: ignore[arg-type]

    def test_workflow_observer_complete_run_and_node(self) -> None:
        observer = WorkflowTraceObserver(self.tracer)
        observer(make_event("run.started", data={"node_count": 1}))
        observer(make_event(
            "node.started", node_id="node-a",
            data={"node_type": "http", "idempotency_key": "k", "attempt": 1},
            timestamp=START + timedelta(milliseconds=10),
        ))
        observer(make_event(
            "node.succeeded", node_id="node-a", data={"attempts": 1, "duration": 5},
            timestamp=START + timedelta(milliseconds=20),
        ))
        observer(make_event(
            "run.succeeded", data={"duration": 20},
            timestamp=START + timedelta(milliseconds=30),
        ))
        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        self.assertEqual(set(spans), {"workflow.run wf-1", "workflow.node node-a"})
        node_span = spans["workflow.node node-a"]
        self.assertEqual(node_span.parent_id, spans["workflow.run wf-1"].span_id)
        self.assertEqual(node_span.attributes["flowforge.node_type"], "http")
        self.assertEqual(node_span.attributes["flowforge.attempts"], 1)
        self.assertIs(node_span.status, SpanStatus.OK)
        self.assertIs(spans["workflow.run wf-1"].status, SpanStatus.OK)

    def test_workflow_observer_error_payloads(self) -> None:
        observer = WorkflowTraceObserver(self.tracer)
        observer(make_event("run.started"))
        observer(make_event("node.started", node_id="n"))
        observer(make_event(
            "node.failed", node_id="n",
            data={"error": {"code": "E_BAD", "message": "broken"}},
            timestamp=START + timedelta(seconds=1),
        ))
        observer(make_event(
            "run.failed", data={"error": {"code": "E_RUN", "message": "run broke"}},
            timestamp=START + timedelta(seconds=2),
        ))
        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        node_span, run_span = spans["workflow.node n"], spans["workflow.run wf-1"]
        self.assertIs(node_span.status, SpanStatus.ERROR)
        self.assertEqual(node_span.exceptions[0].message, "broken")
        self.assertEqual(node_span.attributes["flowforge.error_code"], "E_BAD")
        self.assertIs(run_span.status, SpanStatus.ERROR)
        self.assertEqual(run_span.attributes["flowforge.error_code"], "E_RUN")

    def test_workflow_observer_skipped_missing_and_optional_attributes(self) -> None:
        observer = WorkflowTraceObserver(self.tracer, include_node_attributes=False)
        observer(make_event("node.succeeded", run_id="missing", node_id="n"))
        observer(make_event("run.succeeded", run_id="missing"))
        observer(make_event("node.started", node_id=None))
        observer(make_event("run.started"))
        observer(make_event("node.started", node_id="n2", data={"node_type": "http"}))
        observer(make_event(
            "node.skipped", node_id="n2", data={"reason": "condition"},
            timestamp=START + timedelta(seconds=1),
        ))
        observer(make_event("run.skipped", timestamp=START + timedelta(seconds=2)))
        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        self.assertEqual(set(spans), {"workflow.run wf-1", "workflow.node n2"})
        self.assertEqual(spans["workflow.node n2"].attributes["flowforge.skip_reason"], "condition")
        self.assertNotIn("flowforge.node_type", spans["workflow.node n2"].attributes)


if __name__ == "__main__":
    unittest.main()

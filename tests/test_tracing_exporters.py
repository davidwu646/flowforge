"""Unit tests for span exporters and simple/batch processors."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from flowforge.tracing import (
    BatchProcessor,
    BatchSpanProcessor,
    ExporterClosedError,
    ExporterError,
    FileSpanExporter,
    InMemoryExporter,
    InMemorySpanExporter,
    JSONLinesSpanExporter,
    JsonLinesExporter,
    JsonLinesFileSpanExporter,
    JsonLinesSpanExporter,
    SimpleProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanId,
    SpanKind,
    SpanProcessor,
    SpanSnapshot,
    SpanStatus,
    TraceId,
    TraceSerializationError,
    TraceState,
)

TRACE_ID = TraceId("4bf92f3577b34da6a3ce929d0e0e4736")
SPAN_ID = SpanId("00f067aa0ba902b7")
START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
END = datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc)


def make_snapshot(name: str = "operation", *, span_digit: str = "1") -> SpanSnapshot:
    return SpanSnapshot(
        trace_id=TRACE_ID,
        span_id=SpanId(span_digit * 16),
        parent_id=None,
        name=name,
        kind=SpanKind.INTERNAL,
        start_time=START,
        end_time=END,
        duration_ns=1_000_000_000,
        status=SpanStatus.OK,
        attributes={"service.name": "flowforge", "city": "北京"},
        resource={"deployment.environment": "test"},
        sampled=True,
        tracestate=TraceState((("vendor", "value"),)),
    )


class FailingExporter(SpanExporter):
    def __init__(self) -> None:
        self.calls: list[list[SpanSnapshot]] = []
        self.shutdown_called = 0

    def export(self, spans: Sequence[SpanSnapshot]) -> None:
        self.calls.append(list(spans))
        raise RuntimeError("export failed")

    def shutdown(self) -> None:
        self.shutdown_called += 1


class GatedExporter(SpanExporter):
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.batches: list[list[SpanSnapshot]] = []

    def export(self, spans: Sequence[SpanSnapshot]) -> None:
        self.started.set()
        if not self.release.wait(timeout=5.0):
            raise RuntimeError("gate timed out")
        self.batches.append(list(spans))


class InMemoryExporterTests(unittest.TestCase):
    def test_defaults(self) -> None:
        exporter = InMemorySpanExporter()
        self.assertIsNone(exporter.max_spans)
        self.assertFalse(exporter.closed)
        self.assertEqual(exporter.dropped_spans, 0)

    def test_invalid_negative_max_spans_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            InMemorySpanExporter(max_spans=-1)

    def test_invalid_boolean_max_spans_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            InMemorySpanExporter(max_spans=True)

    def test_invalid_string_max_spans_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            InMemorySpanExporter(max_spans="10")  # type: ignore[arg-type]

    def test_export_retains_spans_in_order(self) -> None:
        exporter = InMemorySpanExporter()
        first = make_snapshot("first", span_digit="1")
        second = make_snapshot("second", span_digit="2")
        exporter.export((first, second))
        self.assertEqual(exporter.get_finished_spans(), (first, second))

    def test_get_spans_is_alias(self) -> None:
        exporter = InMemorySpanExporter()
        span = make_snapshot()
        exporter.export((span,))
        self.assertEqual(exporter.get_spans(), (span,))

    def test_get_finished_spans_returns_tuple_copy(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.export((make_snapshot(),))
        self.assertIsInstance(exporter.get_finished_spans(), tuple)

    def test_export_empty_sequence(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.export(())
        self.assertEqual(exporter.get_finished_spans(), ())

    def test_max_spans_drops_overflow(self) -> None:
        exporter = InMemorySpanExporter(max_spans=2)
        spans = tuple(make_snapshot(str(i), span_digit=f"{i + 1:x}") for i in range(4))
        exporter.export(spans)
        self.assertEqual(len(exporter.get_finished_spans()), 2)
        self.assertEqual(exporter.dropped_spans, 2)

    def test_max_spans_zero_drops_everything(self) -> None:
        exporter = InMemorySpanExporter(max_spans=0)
        exporter.export((make_snapshot(), make_snapshot()))
        self.assertEqual(exporter.get_finished_spans(), ())
        self.assertEqual(exporter.dropped_spans, 2)

    def test_drop_count_accumulates_across_exports(self) -> None:
        exporter = InMemorySpanExporter(max_spans=1)
        exporter.export((make_snapshot(),))
        exporter.export((make_snapshot(), make_snapshot()))
        self.assertEqual(exporter.dropped_spans, 2)

    def test_clear_removes_spans_and_resets_counters(self) -> None:
        exporter = InMemorySpanExporter(max_spans=1)
        exporter.export((make_snapshot(), make_snapshot()))
        exporter.clear()
        self.assertEqual(exporter.get_finished_spans(), ())
        self.assertEqual(exporter.dropped_spans, 0)

    def test_invalid_item_raises_exporter_error(self) -> None:
        exporter = InMemorySpanExporter()
        with self.assertRaises(ExporterError):
            exporter.export((object(),))  # type: ignore[list-item]

    def test_shutdown_marks_closed(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.shutdown()
        self.assertTrue(exporter.closed)

    def test_shutdown_is_idempotent(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.shutdown()
        exporter.shutdown()
        self.assertTrue(exporter.closed)

    def test_export_after_shutdown_raises_closed_error(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.shutdown()
        with self.assertRaises(ExporterClosedError):
            exporter.export((make_snapshot(),))

    def test_clear_after_shutdown_is_allowed(self) -> None:
        exporter = InMemorySpanExporter()
        exporter.shutdown()
        exporter.clear()
        self.assertEqual(exporter.get_finished_spans(), ())

    def test_context_manager_shuts_down(self) -> None:
        with InMemorySpanExporter() as exporter:
            exporter.export((make_snapshot(),))
        self.assertTrue(exporter.closed)

    def test_aliases(self) -> None:
        self.assertIs(InMemoryExporter, InMemorySpanExporter)


class JsonLinesExporterTests(unittest.TestCase):
    def test_path_property(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            self.assertEqual(JsonLinesSpanExporter(path).path, path)

    def test_invalid_empty_encoding_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            JsonLinesSpanExporter("spans.jsonl", encoding="")

    def test_invalid_non_string_encoding_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            JsonLinesSpanExporter("spans.jsonl", encoding=123)  # type: ignore[arg-type]

    def test_export_writes_one_json_line_per_span(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path)
            exporter.export((make_snapshot("one", span_digit="1"), make_snapshot("two", span_digit="2")))
            exporter.shutdown()
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["name"], "one")
            self.assertEqual(json.loads(lines[1])["name"], "two")

    def test_export_appends_to_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            first = JsonLinesSpanExporter(path)
            first.export((make_snapshot("first"),))
            first.shutdown()
            second = JsonLinesSpanExporter(path)
            second.export((make_snapshot("second", span_digit="2"),))
            second.shutdown()
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 2)

    def test_export_creates_parent_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "dir" / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path)
            exporter.export((make_snapshot(),))
            exporter.shutdown()
            self.assertTrue(path.exists())

    def test_disabled_parent_creation_raises_exporter_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing" / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path, create_parents=False)
            with self.assertRaises(ExporterError):
                exporter.export((make_snapshot(),))

    def test_line_is_deterministic_compact_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path)
            exporter.export((make_snapshot(),))
            exporter.shutdown()
            line = path.read_text(encoding="utf-8").rstrip("\n")
            payload = json.loads(line)
            self.assertEqual(line, json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    def test_utf8_content_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path)
            exporter.export((make_snapshot(),))
            exporter.shutdown()
            text = path.read_text(encoding="utf-8")
            self.assertIn("北京", text)
            self.assertEqual(json.loads(text)["attributes"]["city"], "北京")

    def test_exported_spans_counter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(Path(directory) / "spans.jsonl")
            exporter.export((make_snapshot(), make_snapshot()))
            self.assertEqual(exporter.exported_spans, 2)
            exporter.shutdown()

    def test_exported_spans_counter_accumulates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(Path(directory) / "spans.jsonl")
            exporter.export((make_snapshot(),))
            exporter.export((make_snapshot(),))
            self.assertEqual(exporter.exported_spans, 2)
            exporter.shutdown()

    def test_flush_each_false_writes_after_flush(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path, flush_each=False)
            exporter.export((make_snapshot(),))
            exporter.flush()
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)
            exporter.shutdown()

    def test_flush_without_open_stream_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            JsonLinesSpanExporter(Path(directory) / "spans.jsonl").flush()

    def test_shutdown_marks_closed_and_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            exporter = JsonLinesSpanExporter(path, flush_each=False)
            exporter.export((make_snapshot(),))
            exporter.shutdown()
            self.assertTrue(exporter.closed)
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)

    def test_shutdown_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(Path(directory) / "spans.jsonl")
            exporter.shutdown()
            exporter.shutdown()
            self.assertTrue(exporter.closed)

    def test_export_after_shutdown_raises_closed_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(Path(directory) / "spans.jsonl")
            exporter.shutdown()
            with self.assertRaises(ExporterClosedError):
                exporter.export((make_snapshot(),))

    def test_context_manager_shuts_down(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spans.jsonl"
            with JsonLinesSpanExporter(path) as exporter:
                exporter.export((make_snapshot(),))
            self.assertTrue(exporter.closed)

    def test_invalid_span_raises_serialization_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(Path(directory) / "spans.jsonl")
            with self.assertRaises(TraceSerializationError):
                exporter.export((object(),))  # type: ignore[list-item]
            exporter.shutdown()

    def test_export_to_directory_raises_exporter_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            exporter = JsonLinesSpanExporter(directory)
            with self.assertRaises(ExporterError):
                exporter.export((make_snapshot(),))

    def test_aliases(self) -> None:
        self.assertIs(JsonLinesExporter, JsonLinesSpanExporter)
        self.assertIs(JsonLinesFileSpanExporter, JsonLinesSpanExporter)
        self.assertIs(JSONLinesSpanExporter, JsonLinesSpanExporter)
        self.assertIs(FileSpanExporter, JsonLinesSpanExporter)


class SimpleSpanProcessorTests(unittest.TestCase):
    def test_invalid_exporter_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            SimpleSpanProcessor(object())  # type: ignore[arg-type]

    def test_exporter_property(self) -> None:
        exporter = InMemorySpanExporter()
        self.assertIs(SimpleSpanProcessor(exporter).exporter, exporter)

    def test_on_end_exports_immediately(self) -> None:
        exporter = InMemorySpanExporter()
        processor = SimpleSpanProcessor(exporter)
        span = make_snapshot()
        processor.on_end(span)
        self.assertEqual(exporter.get_finished_spans(), (span,))
        self.assertEqual(processor.exported_spans, 1)

    def test_force_flush_returns_true(self) -> None:
        self.assertTrue(SimpleSpanProcessor(InMemorySpanExporter()).force_flush())

    def test_failure_is_reported_to_callback(self) -> None:
        exporter = FailingExporter()
        errors: list[BaseException] = []
        processor = SimpleSpanProcessor(exporter, on_error=lambda error, spans: errors.append(error))
        processor.on_end(make_snapshot())
        self.assertEqual(len(errors), 1)
        self.assertEqual(processor.failed_exports, 1)
        self.assertEqual(processor.exported_spans, 0)

    def test_failure_callback_receives_batch(self) -> None:
        exporter = FailingExporter()
        batches: list[Sequence[SpanSnapshot]] = []
        processor = SimpleSpanProcessor(exporter, on_error=lambda error, spans: batches.append(spans))
        span = make_snapshot()
        processor.on_end(span)
        self.assertEqual(list(batches[0]), [span])  # type: ignore[index]

    def test_failure_without_callback_does_not_raise(self) -> None:
        processor = SimpleSpanProcessor(FailingExporter())
        with self.assertLogs("flowforge.tracing.exporters", level="ERROR"):
            processor.on_end(make_snapshot())
        self.assertEqual(processor.failed_exports, 1)

    def test_shutdown_shuts_down_exporter(self) -> None:
        exporter = InMemorySpanExporter()
        processor = SimpleSpanProcessor(exporter)
        processor.shutdown()
        self.assertTrue(exporter.closed)

    def test_shutdown_is_idempotent(self) -> None:
        exporter = FailingExporter()
        processor = SimpleSpanProcessor(exporter)
        processor.shutdown()
        processor.shutdown()
        self.assertEqual(exporter.shutdown_called, 1)

    def test_on_end_after_shutdown_raises(self) -> None:
        processor = SimpleSpanProcessor(InMemorySpanExporter())
        processor.shutdown()
        with self.assertRaises(ExporterClosedError):
            processor.on_end(make_snapshot())

    def test_context_manager_shuts_down(self) -> None:
        exporter = InMemorySpanExporter()
        with SimpleSpanProcessor(exporter):
            pass
        self.assertTrue(exporter.closed)

    def test_alias(self) -> None:
        self.assertIs(SimpleProcessor, SimpleSpanProcessor)


class BatchSpanProcessorTests(unittest.TestCase):
    def test_invalid_exporter_rejected(self) -> None:
        with self.assertRaises(ExporterError):
            BatchSpanProcessor(object())  # type: ignore[arg-type]

    def test_invalid_queue_size_rejected(self) -> None:
        for value in (0, -1, True, "3"):
            with self.subTest(value=value):
                with self.assertRaises(ExporterError):
                    BatchSpanProcessor(InMemorySpanExporter(), max_queue_size=value)  # type: ignore[arg-type]

    def test_invalid_batch_size_rejected(self) -> None:
        for value in (0, -2, False, "3"):
            with self.subTest(value=value):
                with self.assertRaises(ExporterError):
                    BatchSpanProcessor(InMemorySpanExporter(), max_export_batch_size=value)  # type: ignore[arg-type]

    def test_invalid_schedule_delay_rejected(self) -> None:
        for value in (-1, True, "10"):
            with self.subTest(value=value):
                with self.assertRaises(ExporterError):
                    BatchSpanProcessor(InMemorySpanExporter(), schedule_delay_millis=value)  # type: ignore[arg-type]

    def test_zero_schedule_delay_allowed(self) -> None:
        self.assertEqual(BatchSpanProcessor(InMemorySpanExporter(), schedule_delay_millis=0).schedule_delay_millis, 0.0)

    def test_properties(self) -> None:
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(
            exporter, max_queue_size=10, max_export_batch_size=4, schedule_delay_millis=25
        )
        self.assertIs(processor.exporter, exporter)
        self.assertEqual(processor.max_queue_size, 10)
        self.assertEqual(processor.max_export_batch_size, 4)
        self.assertEqual(processor.schedule_delay_millis, 25.0)
        self.assertFalse(processor.is_shutdown)

    def test_flush_exports_queued_spans(self) -> None:
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(exporter)
        spans = [make_snapshot(str(i), span_digit=f"{i + 1:x}") for i in range(3)]
        for span in spans:
            processor.on_end(span)
        self.assertTrue(processor.flush())
        self.assertEqual(list(exporter.get_finished_spans()), spans)
        self.assertEqual(processor.exported_spans, 3)
        processor.shutdown()

    def test_max_export_batch_size_limits_batches(self) -> None:
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(exporter, max_export_batch_size=2, schedule_delay_millis=0)
        for index in range(5):
            processor.on_end(make_snapshot(str(index), span_digit=f"{index + 1:x}"))
        self.assertTrue(processor.flush())
        self.assertEqual(len(exporter.get_finished_spans()), 5)
        processor.shutdown()

    def test_queue_full_drops_and_counts(self) -> None:
        exporter = GatedExporter()
        processor = BatchSpanProcessor(
            exporter,
            max_queue_size=2,
            max_export_batch_size=1,
            schedule_delay_millis=60_000,
        )
        try:
            processor.on_end(make_snapshot("blocking", span_digit="1"))
            self.assertTrue(exporter.started.wait(timeout=2.0))
            processor.on_end(make_snapshot("queued-1", span_digit="2"))
            processor.on_end(make_snapshot("queued-2", span_digit="3"))
            processor.on_end(make_snapshot("dropped", span_digit="4"))
            self.assertEqual(processor.dropped_spans, 1)
            exporter.release.set()
            self.assertTrue(processor.flush())
            self.assertEqual(sum(len(batch) for batch in exporter.batches), 3)
        finally:
            exporter.release.set()
            processor.shutdown()

    def test_force_flush_times_out_when_exporter_blocked(self) -> None:
        exporter = GatedExporter()
        processor = BatchSpanProcessor(
            exporter,
            max_queue_size=10,
            schedule_delay_millis=60_000,
        )
        try:
            processor.on_end(make_snapshot())
            self.assertTrue(exporter.started.wait(timeout=2.0))
            self.assertFalse(processor.force_flush(timeout_millis=10))
        finally:
            exporter.release.set()
            processor.shutdown()

    def test_force_flush_without_worker_returns_true(self) -> None:
        processor = BatchSpanProcessor(InMemorySpanExporter())
        self.assertTrue(processor.force_flush())
        processor.shutdown()

    def test_shutdown_drains_pending_spans(self) -> None:
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(exporter, schedule_delay_millis=60_000)
        processor.on_end(make_snapshot())
        processor.shutdown()
        self.assertTrue(processor.is_shutdown)
        self.assertEqual(len(exporter.get_finished_spans()), 1)
        self.assertTrue(exporter.closed)

    def test_shutdown_is_idempotent(self) -> None:
        exporter = FailingExporter()
        processor = BatchSpanProcessor(exporter)
        processor.shutdown()
        processor.shutdown()
        self.assertEqual(exporter.shutdown_called, 1)

    def test_on_end_after_shutdown_raises(self) -> None:
        processor = BatchSpanProcessor(InMemorySpanExporter())
        processor.shutdown()
        with self.assertRaises(ExporterClosedError):
            processor.on_end(make_snapshot())

    def test_export_failure_counts_and_reports_batch(self) -> None:
        exporter = FailingExporter()
        errors: list[tuple[BaseException, Sequence[SpanSnapshot]]] = []
        processor = BatchSpanProcessor(
            exporter,
            on_error=lambda error, batch: errors.append((error, batch)),
            schedule_delay_millis=60_000,
        )
        try:
            processor.on_end(make_snapshot())
            self.assertTrue(processor.flush())
            self.assertEqual(processor.failed_exports, 1)
            self.assertEqual(processor.exported_spans, 0)
            self.assertEqual(len(errors), 1)
            self.assertEqual(len(errors[0][1]), 1)
        finally:
            processor.shutdown()

    def test_failure_without_callback_logs(self) -> None:
        processor = BatchSpanProcessor(FailingExporter(), schedule_delay_millis=60_000)
        try:
            with self.assertLogs("flowforge.tracing.exporters", level="ERROR"):
                processor.on_end(make_snapshot())
                self.assertTrue(processor.flush())
        finally:
            processor.shutdown()

    def test_schedule_delay_exports_without_flush(self) -> None:
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(exporter, schedule_delay_millis=5)
        try:
            processor.on_end(make_snapshot())
            deadline = time.monotonic() + 2.0
            while not exporter.get_finished_spans() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(exporter.get_finished_spans()), 1)
        finally:
            processor.shutdown()

    def test_context_manager_shuts_down(self) -> None:
        exporter = InMemorySpanExporter()
        with BatchSpanProcessor(exporter) as processor:
            processor.on_end(make_snapshot())
        self.assertTrue(processor.is_shutdown)
        self.assertEqual(len(exporter.get_finished_spans()), 1)

    def test_force_flush_after_shutdown_reports_drained_state(self) -> None:
        processor = BatchSpanProcessor(InMemorySpanExporter())
        processor.on_end(make_snapshot())
        processor.shutdown()
        self.assertTrue(processor.force_flush())

    def test_alias(self) -> None:
        self.assertIs(BatchProcessor, BatchSpanProcessor)

    def test_processor_base_classes_are_abstract_where_needed(self) -> None:
        self.assertTrue(issubclass(BatchSpanProcessor, SpanProcessor))
        with self.assertRaises(TypeError):
            SpanProcessor()  # type: ignore[abstract]
        with self.assertRaises(TypeError):
            SpanExporter()  # type: ignore[abstract]


if __name__ == "__main__":
    unittest.main()

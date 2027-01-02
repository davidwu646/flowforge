"""Span exporters and simple/batch export processors."""

from __future__ import annotations

import logging
import queue
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from types import TracebackType
from typing import TextIO

from .errors import ExporterClosedError, ExporterError
from .models import SpanSnapshot, serialize_span

LOGGER = logging.getLogger(__name__)


class SpanExporter(ABC):
    """Interface for synchronous span exporters."""

    @abstractmethod
    def export(self, spans: Sequence[SpanSnapshot]) -> None:
        """Export a batch of completed span snapshots."""

    def shutdown(self) -> None:
        """Release resources held by the exporter."""

    def __enter__(self) -> SpanExporter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.shutdown()


class InMemorySpanExporter(SpanExporter):
    """Thread-safe exporter retaining snapshots in memory."""

    def __init__(self, *, max_spans: int | None = None) -> None:
        if max_spans is not None and (
            isinstance(max_spans, bool) or not isinstance(max_spans, int) or max_spans < 0
        ):
            raise ExporterError("InMemorySpanExporter.max_spans must be a non-negative integer or None")
        self._max_spans = max_spans
        self._spans: list[SpanSnapshot] = []
        self._lock = threading.RLock()
        self._closed = False
        self._dropped_spans = 0

    @property
    def max_spans(self) -> int | None:
        return self._max_spans

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def dropped_spans(self) -> int:
        with self._lock:
            return self._dropped_spans

    def export(self, spans: Sequence[SpanSnapshot]) -> None:
        with self._lock:
            if self._closed:
                raise ExporterClosedError("InMemorySpanExporter is shut down")
            for span in spans:
                if not isinstance(span, SpanSnapshot):
                    raise ExporterError(
                        "InMemorySpanExporter only accepts SpanSnapshot instances",
                        details={"value_type": type(span).__name__},
                    )
                if self._max_spans is not None and len(self._spans) >= self._max_spans:
                    self._dropped_spans += 1
                    continue
                self._spans.append(span)

    def get_finished_spans(self) -> tuple[SpanSnapshot, ...]:
        """Return exported spans in export order."""

        with self._lock:
            return tuple(self._spans)

    def get_spans(self) -> tuple[SpanSnapshot, ...]:
        """Alias for :meth:`get_finished_spans`."""

        return self.get_finished_spans()

    def clear(self) -> None:
        """Remove all retained spans and reset counters."""

        with self._lock:
            self._spans.clear()
            self._dropped_spans = 0

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True


class JsonLinesSpanExporter(SpanExporter):
    """Append each span as one deterministic JSON object per line."""

    def __init__(
        self,
        path: str | Path,
        *,
        encoding: str = "utf-8",
        flush_each: bool = True,
        create_parents: bool = True,
    ) -> None:
        self._path = Path(path)
        if not isinstance(encoding, str) or not encoding:
            raise ExporterError("JsonLinesSpanExporter.encoding must be a non-empty string")
        self._encoding = encoding
        self._flush_each = bool(flush_each)
        self._create_parents = bool(create_parents)
        self._lock = threading.RLock()
        self._stream: TextIO | None = None
        self._closed = False
        self._exported_spans = 0

    @property
    def path(self) -> Path:
        return self._path

    @property
    def exported_spans(self) -> int:
        with self._lock:
            return self._exported_spans

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _open(self) -> TextIO:
        if self._closed:
            raise ExporterClosedError("JsonLinesSpanExporter is shut down")
        if self._stream is not None:
            return self._stream
        if self._create_parents:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._stream = self._path.open("a", encoding=self._encoding, newline="\n")
        except OSError as exc:
            raise ExporterError(
                f"Unable to open span export file {self._path}",
                details={"path": str(self._path), "error": str(exc)},
            ) from exc
        return self._stream

    def export(self, spans: Sequence[SpanSnapshot]) -> None:
        with self._lock:
            stream = self._open()
            try:
                for span in spans:
                    stream.write(serialize_span(span) + "\n")
                    self._exported_spans += 1
                if self._flush_each:
                    stream.flush()
            except OSError as exc:
                raise ExporterError(
                    f"Unable to write span export file {self._path}",
                    details={"path": str(self._path), "error": str(exc)},
                ) from exc

    def flush(self) -> None:
        with self._lock:
            if self._stream is not None and not self._stream.closed:
                self._stream.flush()

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._stream is not None:
                try:
                    self._stream.flush()
                finally:
                    self._stream.close()
                    self._stream = None


class SpanProcessor(ABC):
    """Interface for span lifecycle processors owned by a tracer."""

    def on_start(self, span: SpanSnapshot) -> None:
        """Observe a sampled span at start."""

    @abstractmethod
    def on_end(self, span: SpanSnapshot) -> None:
        """Observe a span at end."""

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        """Flush queued spans; return True when successful."""

        return True

    def shutdown(self, timeout_millis: int | None = None) -> None:
        """Release processor resources."""

    def __enter__(self) -> SpanProcessor:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.shutdown()


class SimpleSpanProcessor(SpanProcessor):
    """Export every finished span immediately on the caller thread."""

    def __init__(
        self,
        exporter: SpanExporter,
        *,
        on_error: Callable[[BaseException, Sequence[SpanSnapshot]], None] | None = None,
    ) -> None:
        if not isinstance(exporter, SpanExporter):
            raise ExporterError(
                "SimpleSpanProcessor.exporter must be a SpanExporter",
                details={"value_type": type(exporter).__name__},
            )
        self._exporter = exporter
        self._on_error = on_error
        self._lock = threading.RLock()
        self._shutdown = False
        self._exported_spans = 0
        self._failed_exports = 0

    @property
    def exporter(self) -> SpanExporter:
        return self._exporter

    @property
    def exported_spans(self) -> int:
        with self._lock:
            return self._exported_spans

    @property
    def failed_exports(self) -> int:
        with self._lock:
            return self._failed_exports

    def on_end(self, span: SpanSnapshot) -> None:
        batch = (span,)
        with self._lock:
            if self._shutdown:
                raise ExporterClosedError("SimpleSpanProcessor is shut down")
            try:
                self._exporter.export(batch)
            except Exception as exc:
                self._failed_exports += 1
                if self._on_error is not None:
                    self._on_error(exc, batch)
                else:
                    LOGGER.exception("FlowForge span exporter failed")
            else:
                self._exported_spans += 1

    def shutdown(self, timeout_millis: int | None = None) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            self._exporter.shutdown()


class BatchSpanProcessor(SpanProcessor):
    """Bounded-queue background exporter with explicit drop accounting."""

    def __init__(
        self,
        exporter: SpanExporter,
        *,
        max_queue_size: int = 2048,
        max_export_batch_size: int = 512,
        schedule_delay_millis: float = 5000.0,
        on_error: Callable[[BaseException, Sequence[SpanSnapshot]], None] | None = None,
    ) -> None:
        if not isinstance(exporter, SpanExporter):
            raise ExporterError(
                "BatchSpanProcessor.exporter must be a SpanExporter",
                details={"value_type": type(exporter).__name__},
            )
        for field_name, value, allow_zero in (
            ("max_queue_size", max_queue_size, False),
            ("max_export_batch_size", max_export_batch_size, False),
            ("schedule_delay_millis", schedule_delay_millis, True),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ExporterError(
                    f"BatchSpanProcessor.{field_name} must be a number",
                    details={"field": field_name, "value_type": type(value).__name__},
                )
            if (value <= 0 and not allow_zero) or value < 0:
                raise ExporterError(
                    f"BatchSpanProcessor.{field_name} is out of range",
                    details={"field": field_name, "value": value},
                )
        self._exporter = exporter
        self._max_queue_size = int(max_queue_size)
        self._max_export_batch_size = int(max_export_batch_size)
        self._schedule_delay_seconds = float(schedule_delay_millis) / 1000.0
        self._on_error = on_error
        self._queue: queue.Queue[SpanSnapshot] = queue.Queue(maxsize=self._max_queue_size)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._shutdown = False
        self._thread: threading.Thread | None = None
        self._dropped_spans = 0
        self._exported_spans = 0
        self._failed_exports = 0
        self._in_flight = 0
        self._flush_generation = 0
        self._flushed_generation = 0
        self._shutdown_error: BaseException | None = None

    @property
    def exporter(self) -> SpanExporter:
        return self._exporter

    @property
    def max_queue_size(self) -> int:
        return self._max_queue_size

    @property
    def max_export_batch_size(self) -> int:
        return self._max_export_batch_size

    @property
    def schedule_delay_millis(self) -> float:
        return self._schedule_delay_seconds * 1000.0

    @property
    def dropped_spans(self) -> int:
        with self._lock:
            return self._dropped_spans

    @property
    def exported_spans(self) -> int:
        with self._lock:
            return self._exported_spans

    @property
    def failed_exports(self) -> int:
        with self._lock:
            return self._failed_exports

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def _ensure_worker(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="flowforge-span-batch-exporter",
            daemon=True,
        )
        self._thread.start()

    def on_end(self, span: SpanSnapshot) -> None:
        with self._lock:
            if self._shutdown:
                raise ExporterClosedError("BatchSpanProcessor is shut down")
            self._ensure_worker()
            try:
                self._queue.put_nowait(span)
            except queue.Full:
                self._dropped_spans += 1
                return
            self._condition.notify_all()

    def _drain_batch(self) -> list[SpanSnapshot]:
        batch: list[SpanSnapshot] = []
        while len(batch) < self._max_export_batch_size:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _export_batch(self, batch: list[SpanSnapshot]) -> None:
        if not batch:
            return
        with self._lock:
            self._in_flight = len(batch)
        try:
            self._exporter.export(batch)
        except Exception as exc:
            with self._lock:
                self._failed_exports += 1
                self._in_flight = 0
            if self._on_error is not None:
                self._on_error(exc, batch)
            else:
                LOGGER.exception("FlowForge batch span exporter failed")
        else:
            with self._lock:
                self._exported_spans += len(batch)
                self._in_flight = 0
        finally:
            with self._condition:
                self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._queue.empty() and not self._shutdown:
                    self._condition.wait_for(
                        lambda: (
                            not self._queue.empty()
                            or self._shutdown
                            or self._flush_generation > self._flushed_generation
                        ),
                        timeout=self._schedule_delay_seconds,
                    )
                    if self._queue.empty() and not self._shutdown:
                        self._flushed_generation = max(
                            self._flushed_generation,
                            self._flush_generation,
                        )
                        self._condition.notify_all()
                        continue
                if self._queue.empty() and self._shutdown:
                    self._flushed_generation = max(
                        self._flushed_generation,
                        self._flush_generation,
                    )
                    self._condition.notify_all()
                    return
                batch = self._drain_batch()
            self._export_batch(batch)
            with self._condition:
                if self._queue.empty():
                    self._flushed_generation = max(
                        self._flushed_generation,
                        self._flush_generation,
                    )
                    self._condition.notify_all()

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        timeout_seconds = None if timeout_millis is None else max(0.0, timeout_millis / 1000.0)
        with self._condition:
            if self._shutdown:
                return self._queue.empty() and self._in_flight == 0
            self._flush_generation += 1
            target_generation = self._flush_generation
            if self._thread is None or not self._thread.is_alive():
                self._flushed_generation = target_generation
                return True
            self._condition.notify_all()
            completed = self._condition.wait_for(
                lambda: (
                    self._queue.empty()
                    and self._in_flight == 0
                    and self._flushed_generation >= target_generation
                ),
                timeout=timeout_seconds,
            )
        return bool(completed)

    def shutdown(self, timeout_millis: int | None = None) -> None:
        with self._condition:
            if self._shutdown:
                return
            self._shutdown = True
            self._condition.notify_all()
            thread = self._thread
        timeout_seconds = None if timeout_millis is None else max(0.0, timeout_millis / 1000.0)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_seconds)
        self._exporter.shutdown()

    def flush(self) -> bool:
        """Flush without a timeout, suitable for deterministic callers."""

        return self.force_flush()


InMemoryExporter = InMemorySpanExporter
JsonLinesExporter = JsonLinesSpanExporter
JsonLinesFileSpanExporter = JsonLinesSpanExporter
JSONLinesSpanExporter = JsonLinesSpanExporter
FileSpanExporter = JsonLinesSpanExporter
SimpleProcessor = SimpleSpanProcessor
BatchProcessor = BatchSpanProcessor


__all__ = [
    "BatchProcessor",
    "BatchSpanProcessor",
    "FileSpanExporter",
    "InMemoryExporter",
    "InMemorySpanExporter",
    "JSONLinesSpanExporter",
    "JsonLinesExporter",
    "JsonLinesFileSpanExporter",
    "JsonLinesSpanExporter",
    "SimpleProcessor",
    "SimpleSpanProcessor",
    "SpanExporter",
    "SpanProcessor",
]

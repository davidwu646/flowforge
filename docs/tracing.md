# Distributed Tracing

The `flowforge.tracing` package provides standard-library-only distributed
tracing with W3C `traceparent`, `tracestate`, and `baggage` propagation,
deterministic samplers, immutable span snapshots, in-memory and JSONL
exporters, and synchronous or batch span processors.

## Quick Start

```python
from flowforge.tracing import (
    Baggage,
    InMemorySpanExporter,
    ParentBasedSampler,
    TraceIdRatioSampler,
    Tracer,
    inject_headers,
    trace_span,
    use_baggage,
)

exporter = InMemorySpanExporter()
tracer = Tracer(
    name="orders",
    sampler=ParentBasedSampler(TraceIdRatioSampler(0.25)),
    exporter=exporter,
    resource={"service.name": "orders-api", "deployment.environment": "prod"},
)

@trace_span(tracer, "POST /orders", attributes={"http.method": "POST"})
def create_order(customer_id: str) -> dict[str, str]:
    return {"customer_id": customer_id}

with use_baggage(Baggage((("tenant", "acme"), ("region", "eu-west")))):
    result = create_order("cus_123")
    outgoing_headers = inject_headers()

print(outgoing_headers["baggage"])
tracer.force_flush()
tracer.shutdown()

for span in exporter.get_finished_spans():
    print(span.name, span.status, span.duration_ns)
```

`trace_span` creates a new trace for root calls and automatically inherits the
active parent when called inside an existing span. Exceptions are recorded on
the span, the span status becomes `error`, and the exception is re-raised.
`trace_node` is a shorthand for `kind="consumer"`, while `trace_workflow_node`
also adds `flowforge.node`, `flowforge.workflow_id`, and `flowforge.run_id`
attributes.

## Manual Spans

```python
from flowforge.tracing import SpanKind, SpanStatus

with tracer.start_as_current_span("load-order", kind=SpanKind.CLIENT) as span:
    span.set_attribute("order.id", "ord_42")
    span.set_attributes({"db.system": "postgresql", "db.rows": 1})
    span.add_event("cache-miss", {"cache.key": "order:42"})
    try:
        load_order("ord_42")
    except TimeoutError as exc:
        span.record_exception(exc, escaped=False)
        span.set_status(SpanStatus.ERROR)
```

`Tracer.start_span(...)` creates a span without activating it. Ending is
idempotent; the first call returns a `SpanSnapshot` and later calls return
`None`. Unsampled or already-ended spans ignore attribute, event, exception,
and status updates (`False` is returned). Invalid attribute values, blank
attribute keys, invalid span names, and non-monotonic timestamps raise
validation errors.

Use `parent=` or `context=` to choose an explicit parent (`Span`,
`SpanContext`, or `None`). Without either argument, the tracer uses the active
context. A parent span propagates its trace ID, tracestate, and sampling
context to children.

## Context and Header Propagation

`flowforge.tracing` stores the active `SpanContext` and `Baggage` in
`contextvars.ContextVar` values. Changes are isolated per thread and asyncio
task; use `contextvars.copy_context()` when deliberately carrying values into
worker threads.

```python
from flowforge.tracing import (
    Baggage,
    extract_headers,
    inject_headers,
    use_baggage,
    use_context,
)

incoming = {
    "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "tracestate": "vendor=value",
    "baggage": "tenant=acme,note=a%20b%2Cc%3Dd,city=%E5%8C%97%E4%BA%AC",
}

extracted = extract_headers(incoming)
with use_context(extracted.context), use_baggage(extracted.baggage):
    child = tracer.start_span("handle-request")
    outgoing = inject_headers({"x-request-id": "req_1"})
    child.end()
```

Header lookup is case-insensitive. `extract_headers` returns an
`ExtractedContext` with `.context`, `.baggage`, and convenience properties
such as `.trace_id`, `.sampled`, and `.traceparent`. Pass
`ignore_invalid=True` to treat malformed propagation headers as absent.

### traceparent

`traceparent` follows the W3C format:

```text
00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01
```

Trace IDs are non-zero 128-bit lowercase hex values and span IDs are non-zero
64-bit lowercase hex values. Version `ff` is rejected. Future versions must
use lowercase hexadecimal extension fields; for version `00`, exactly four
fields are required. The parsed sampling flag is exposed as `.sampled`, and
`SpanContext.to_traceparent()` formats a context for outbound requests.

Use `format_traceparent(...)` to construct a header directly and
`parse_traceparent(...)` for strict validation.

### tracestate

`TraceState` is an ordered, immutable collection of up to 32 `key=value`
members. Keys may be simple vendor keys (`vendor`) or tenant keys
(`tenant@vendor`). Leading/trailing whitespace around a member value and
duplicate keys are rejected. Invalid headers raise `InvalidTraceStateError`.

```python
from flowforge.tracing import TraceState

state = TraceState.from_header("vendor=value,tenant@vendor=opaque")
state = TraceState(state.entries + (("other", "data"),))
```

### baggage

`Baggage` preserves insertion order and accepts mappings or sequences of
`(key, value)` pairs. Values are UTF-8 strings; spaces, commas, equals signs,
`@`, percent signs, and non-ASCII characters are percent-encoded when
serialized to a header and decoded on extraction.

```python
from flowforge.tracing import Baggage

baggage = Baggage((("note", "a b,c=d"), ("city", "北京")))
header = baggage.to_header()
# note=a%20b%2Cc%3Dd,city=%E5%8C%97%E4%BA%AC
assert Baggage.from_header(header) == baggage

baggage = baggage.set("tenant", "acme").delete("note")
```

Control characters in values, invalid keys, duplicate keys, malformed
percent-encoding, and malformed members/properties raise `InvalidBaggageError`.
Baggage is propagated automatically by `inject_headers()` and
`extract_headers()`; pass `include_baggage=False` to omit it.

## Sampling

Samplers are deterministic and implement `should_sample(trace_id, *,
parent_sampled, name, attributes) -> bool`.

```python
from flowforge.tracing import (
    AlwaysOffSampler,
    AlwaysOnSampler,
    ParentBasedSampler,
    TraceIdRatioSampler,
)

always_on = AlwaysOnSampler()
always_off = AlwaysOffSampler()
ten_percent = TraceIdRatioSampler(0.10)
parent_aware = ParentBasedSampler(root=ten_percent)
```

`TraceIdRatioSampler` compares the numeric trace ID against a fixed threshold
derived from the ratio. The same trace ID always receives the same decision in
every process and worker. Ratios must be finite numbers in `[0.0, 1.0]`.

`ParentBasedSampler` honors a known parent decision (`parent_sampled=True` or
`False`) and delegates root spans (or unknown parents) to its `root` sampler.
Use `sampled_parent=` and `unsampled_parent=` to override either branch. The
tracer defaults to `ParentBasedSampler(AlwaysOnSampler())`.

Unsampled spans still expose valid IDs/context for propagation, but do not
record updates, notify processors, or get exported.

## Processors and Exporters

Exporters implement `SpanExporter.export(spans)` and receive immutable
`SpanSnapshot` objects. Processors connect a tracer to one or more exporters.

```python
from pathlib import Path

from flowforge.tracing import (
    BatchSpanProcessor,
    InMemorySpanExporter,
    JsonLinesSpanExporter,
    SimpleSpanProcessor,
    Tracer,
)

memory = InMemorySpanExporter(max_spans=1000)
jsonl = JsonLinesSpanExporter(
    Path("var/traces/spans.jsonl"),
    encoding="utf-8",
    flush_each=True,
    create_parents=True,
)

tracer = Tracer(
    processors=(
        SimpleSpanProcessor(memory),
        BatchSpanProcessor(
            jsonl,
            max_queue_size=2048,
            max_export_batch_size=512,
            schedule_delay_millis=5000,
        ),
    )
)
```

### InMemorySpanExporter

`InMemorySpanExporter(max_spans=None)` is thread-safe and ideal for tests or
local inspection. `get_finished_spans()` returns spans in export order.
When `max_spans` is reached, additional spans are dropped and counted in
`dropped_spans`. `clear()` removes retained spans and resets drop counters.
Shutting down makes further exports raise `ExporterClosedError`.

### JsonLinesSpanExporter

`JsonLinesSpanExporter(path, encoding="utf-8", flush_each=True,
create_parents=True)` appends one deterministic compact JSON object per line.
Each snapshot includes IDs, parent, name, kind, timestamps, duration, status,
attributes, events, exceptions, resource, sampling flag, tracestate, and
traceparent. Snapshots with unsupported values raise
`TraceSerializationError`.

Aliases are provided for convenience: `JsonLinesExporter`,
`JsonLinesFileSpanExporter`, `JSONLinesSpanExporter`, and `FileSpanExporter`.

### SimpleSpanProcessor

`SimpleSpanProcessor(exporter, on_error=None)` exports each span immediately
on the caller thread. Export failures are counted in `failed_exports` and sent
to `on_error(error, batch)`; without a callback they are logged. Shutdown is
idempotent and shuts down the underlying exporter.

### BatchSpanProcessor

`BatchSpanProcessor(exporter, max_queue_size=2048,
max_export_batch_size=512, schedule_delay_millis=5000, on_error=None)` exports
finished spans on a background daemon thread in bounded batches.
`max_queue_size` and `max_export_batch_size` must be positive;
`schedule_delay_millis` must be non-negative.

When the queue is full, incoming spans are dropped immediately and counted in
`dropped_spans`. Monitor `exported_spans`, `failed_exports`, and `queue_size`
for backpressure and export health. Call `force_flush(timeout_millis=...)` or
`flush()` before process exit; `shutdown()` drains pending spans and is
idempotent.

## Shutdown and Resource Management

Exporters, processors, and tracers support context-manager shutdown:

```python
with Tracer(processors=(SimpleSpanProcessor(memory),)) as tracer:
    with tracer.start_as_current_span("job") as span:
        span.set_attribute("job.id", "job_42")
```

Prefer `Tracer.shutdown()` (or the context manager) in services so queued
batches are flushed and files are closed. Shutdown failures are logged without
preventing remaining processors from shutting down.

## Errors

All tracing errors derive from `TracingError`; validation errors also derive
from `ValueError`, while state/closed errors also derive from `RuntimeError`.
Common exceptions include:

- `InvalidTraceIdError`, `InvalidSpanIdError`, `InvalidTraceParentError`
- `InvalidTraceStateError`, `InvalidBaggageError`, `InvalidSpanNameError`
- `SamplingError`, `SpanStateError`, `ExporterError`, `ExporterClosedError`
- `TraceSerializationError`, `TracingValidationError`

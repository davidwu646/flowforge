# FlowForge Streaming

`flowforge.streaming` provides dependency-free run-event streaming for the
FlowForge runtime. All public symbols are re-exported from the package root.

## Components

- `events.py`: immutable `RunEvent` records, event type constants and `StrEnum`
  validation, sequence/timestamp checks, JSON payload freezing, and the
  `StreamingError` / `EventValidationError` hierarchy.
- `hub.py`: thread-safe `EventHub` publish/subscribe with per-run history and
  replay, bounded subscriptions, slow-consumer policies (`drop_oldest`,
  `disconnect`, `block_timeout`), statistics, heartbeat tracking, and clean
  close/unsubscribe semantics.
- `sse.py`: Server-Sent Events encoding and incremental UTF-8 decoding,
  `Last-Event-ID` / sequence resume helpers, multi-line `data:` support,
  comments, retry hints, and heartbeat framing.
- `wsgi_stream.py`: WSGI adapter built on the hub and SSE codec. It emits
  `text/event-stream` headers, replays from `from_seq` or `last_event_id`,
  streams live events, sends heartbeats, and terminates after terminal run
  events by default.

## Basic Flow

```python
from flowforge.streaming import EventHub, RUN_STARTED, RunEvent, encode_run_event

hub = EventHub()
subscription = hub.subscribe("run-1")
hub.publish(RunEvent(run_id="run-1", seq=1, type=RUN_STARTED))
event = subscription.get(timeout=1.0)
frame = encode_run_event(event)
```

For HTTP streaming, use `make_wsgi_stream_app(hub, run_id)` or
`wsgi_stream_response(hub, run_id, start_response, ...)`. Both rely on the same replay and
backpressure behavior as direct hub subscriptions.

## Verification

```bash
PYTHONPATH=src python3 -m unittest \
  tests.test_streaming_hub tests.test_streaming_sse tests.test_streaming_wsgi -q
```

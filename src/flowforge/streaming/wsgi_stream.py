"""WSGI-compatible Server-Sent Events stream generation."""

from __future__ import annotations

import queue
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from .events import EventValidationError, RunEvent, TERMINAL_RUN_EVENTS
from .hub import EventHub, Subscription, SubscriptionClosed
from .sse import (
    DEFAULT_HEARTBEAT_COMMENT,
    encode_comment,
    encode_event,
    parse_last_event_seq,
)

HeaderList = list[tuple[str, str]]
StartResponse = Callable[[str, HeaderList, Any], Any]


def sse_response_headers(
    extra_headers: Iterable[tuple[str, str]] | Mapping[str, str] | None = None,
    *,
    content_type: str = "text/event-stream; charset=utf-8",
    cache_control: str = "no-cache",
    x_accel_buffering: str = "no",
) -> HeaderList:
    """Build SSE response headers with proxy buffering disabled."""

    headers: HeaderList = [
        ("Content-Type", content_type),
        ("Cache-Control", cache_control),
        ("X-Accel-Buffering", x_accel_buffering),
    ]
    if extra_headers is None:
        return headers
    additions = extra_headers.items() if isinstance(extra_headers, Mapping) else extra_headers
    existing = {name.lower() for name, _value in headers}
    for name, value in additions:
        if not isinstance(name, str) or not name or "\r" in name or "\n" in name:
            raise EventValidationError("header name must be a valid non-empty string")
        if not isinstance(value, str) or "\r" in value or "\n" in value:
            raise EventValidationError("header value must be a valid string")
        lower_name = name.lower()
        if lower_name in existing:
            headers = [(key, val) for key, val in headers if key.lower() != lower_name]
        headers.append((name, value))
        existing.add(lower_name)
    return headers


def stream_run_events(
    hub: EventHub,
    run_id: str,
    *,
    from_seq: int | None = None,
    last_event_id: str | None = None,
    replay: bool = True,
    heartbeat_interval: float | None = None,
    heartbeat_comment: str = DEFAULT_HEARTBEAT_COMMENT,
    poll_interval: float = 0.05,
    stop_on_terminal: bool = True,
    clock: Callable[[], float] | None = None,
    max_events: int | None = None,
) -> Iterator[bytes]:
    """Yield SSE bytes for a run, replaying history before live events.

    ``from_seq`` is inclusive (the first replayed event has ``seq >= from_seq``).
    ``last_event_id`` follows HTTP semantics: the identified event was already
    received, so replay starts at ``seq + 1``.
    """

    if not isinstance(run_id, str) or not run_id:
        raise EventValidationError("run_id must be a non-empty string")
    if from_seq is not None and (
        isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq < 0
    ):
        raise EventValidationError("from_seq must be a non-negative integer")
    if last_event_id is not None and from_seq is not None:
        raise EventValidationError("pass either from_seq or last_event_id, not both")
    if last_event_id is not None:
        parsed = parse_last_event_seq(last_event_id)
        from_seq = 0 if parsed is None else parsed + 1
    elif from_seq is None:
        from_seq = 0 if replay else None
    if heartbeat_interval is not None:
        if isinstance(heartbeat_interval, bool) or not isinstance(heartbeat_interval, (int, float)):
            raise EventValidationError("heartbeat_interval must be a positive number or None")
        if heartbeat_interval <= 0:
            raise EventValidationError("heartbeat_interval must be a positive number or None")
        heartbeat_interval = float(heartbeat_interval)
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
        raise EventValidationError("poll_interval must be a positive number")
    poll_interval = float(poll_interval)
    if max_events is not None and (
        isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 0
    ):
        raise EventValidationError("max_events must be a non-negative integer or None")
    clock_fn = time.monotonic if clock is None else clock

    def iterate() -> Iterator[bytes]:
        last_sent = clock_fn()
        emitted = 0
        subscription: Subscription | None = None
        try:
            subscription = hub.subscribe(run_id, from_seq=from_seq)
            while True:
                if max_events is not None and emitted >= max_events:
                    return
                try:
                    event = subscription.get(timeout=poll_interval)
                except queue.Empty:
                    now = clock_fn()
                    if heartbeat_interval is not None and now - last_sent >= heartbeat_interval:
                        last_sent = now
                        yield encode_comment(heartbeat_comment)
                    continue
                except SubscriptionClosed:
                    return
                emitted += 1
                last_sent = clock_fn()
                yield encode_event(event)
                if stop_on_terminal and (
                    event.type in TERMINAL_RUN_EVENTS
                    or (event.payload.get("type") in TERMINAL_RUN_EVENTS)
                    or (event.payload.get("event") in TERMINAL_RUN_EVENTS)
                ):
                    return
        finally:
            if subscription is not None:
                subscription.unsubscribe()

    return iterate()


def wsgi_stream_response(
    hub: EventHub,
    run_id: str,
    start_response: StartResponse,
    *,
    from_seq: int | None = None,
    last_event_id: str | None = None,
    replay: bool = True,
    heartbeat_interval: float | None = None,
    heartbeat_comment: str = DEFAULT_HEARTBEAT_COMMENT,
    poll_interval: float = 0.05,
    stop_on_terminal: bool = True,
    clock: Callable[[], float] | None = None,
    max_events: int | None = None,
    extra_headers: Iterable[tuple[str, str]] | Mapping[str, str] | None = None,
    status: str = "200 OK",
) -> Iterator[bytes]:
    """Start a WSGI SSE response and return its byte iterator."""

    headers = sse_response_headers(extra_headers)
    iterator = stream_run_events(
        hub,
        run_id,
        from_seq=from_seq,
        last_event_id=last_event_id,
        replay=replay,
        heartbeat_interval=heartbeat_interval,
        heartbeat_comment=heartbeat_comment,
        poll_interval=poll_interval,
        stop_on_terminal=stop_on_terminal,
        clock=clock,
        max_events=max_events,
    )
    start_response(status, headers)
    return iterator


def make_wsgi_stream_app(
    hub: EventHub,
    run_id: str,
    **options: Any,
) -> Callable[[Mapping[str, Any], StartResponse], Iterator[bytes]]:
    """Create a minimal WSGI application streaming one run's events."""

    def app(environ: Mapping[str, Any], start_response: StartResponse) -> Iterator[bytes]:
        header = environ.get("HTTP_LAST_EVENT_ID") if isinstance(environ, Mapping) else None
        options_with_resume = dict(options)
        if header and "from_seq" not in options_with_resume and "last_event_id" not in options_with_resume:
            options_with_resume["last_event_id"] = str(header)
        return wsgi_stream_response(hub, run_id, start_response, **options_with_resume)

    return app


__all__ = [
    "HeaderList",
    "StartResponse",
    "make_wsgi_stream_app",
    "sse_response_headers",
    "stream_run_events",
    "wsgi_stream_response",
]

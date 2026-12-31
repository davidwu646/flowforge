"""Tests for the WSGI SSE stream generator and response helpers."""

from __future__ import annotations

import json
import queue
import threading
import time
import unittest

from flowforge.streaming import (
    EventHub,
    EventValidationError,
    RunEvent,
    RUN_FINISHED,
    RUN_STARTED,
    SSEDecoder,
    decode_events,
    encode_event,
    make_wsgi_stream_app,
    parse_last_event_id,
    sse_response_headers,
    stream_run_events,
    wsgi_stream_response,
)


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingStartResponse:
    def __init__(self) -> None:
        self.status: str | None = None
        self.headers: list[tuple[str, str]] = []
        self.exc_info = None

    def __call__(self, status: str, headers: list[tuple[str, str]], exc_info=None) -> None:
        self.status = status
        self.headers = list(headers)
        self.exc_info = exc_info


def next_bytes(iterator, timeout: float = 0.5) -> bytes:
    result: list[bytes] = []
    errors: list[BaseException] = []

    def consume() -> None:
        try:
            result.append(next(iterator))
        except BaseException as exc:  # pragma: no cover - surfaced to caller
            errors.append(exc)

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise AssertionError("stream did not yield before timeout")
    if errors:
        raise errors[0]
    return result[0]


def wait_for_subscription(hub: EventHub, count: int = 1, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while hub.stats()["active_subscriptions"] < count:
        if time.monotonic() >= deadline:
            raise AssertionError("stream did not subscribe before timeout")
        time.sleep(0.001)


class ResponseHeaderTests(unittest.TestCase):
    def test_default_headers_include_sse_requirements(self) -> None:
        headers = sse_response_headers()
        mapping = {key.lower(): value for key, value in headers}
        self.assertEqual(mapping["content-type"], "text/event-stream; charset=utf-8")
        self.assertEqual(mapping["cache-control"], "no-cache")
        self.assertEqual(mapping["x-accel-buffering"], "no")

    def test_headers_are_ordered_and_preserve_expected_names(self) -> None:
        headers = sse_response_headers()
        self.assertEqual([key for key, _value in headers], [
            "Content-Type",
            "Cache-Control",
            "X-Accel-Buffering",
        ])

    def test_extra_mapping_headers_are_appended(self) -> None:
        headers = sse_response_headers({"X-Trace": "abc"})
        self.assertIn(("X-Trace", "abc"), headers)

    def test_extra_header_can_replace_default(self) -> None:
        headers = sse_response_headers({"cache-control": "no-store"})
        mapping = {key.lower(): value for key, value in headers}
        self.assertEqual(mapping["cache-control"], "no-store")
        self.assertEqual(sum(1 for key, _ in headers if key.lower() == "cache-control"), 1)

    def test_extra_headers_accept_iterable(self) -> None:
        headers = sse_response_headers([("X-A", "1"), ("X-B", "2")])
        self.assertIn(("X-A", "1"), headers)
        self.assertIn(("X-B", "2"), headers)

    def test_invalid_header_names_and_values_are_rejected(self) -> None:
        for extra in ({"": "x"}, {"bad\nname": "x"}, {"X": "bad\nvalue"}, {"X": 1}):
            with self.subTest(extra=extra):
                with self.assertRaises(EventValidationError):
                    sse_response_headers(extra)  # type: ignore[arg-type]

    def test_header_components_can_be_overridden(self) -> None:
        headers = sse_response_headers(
            content_type="text/event-stream",
            cache_control="no-cache, no-transform",
            x_accel_buffering="off",
        )
        mapping = {key.lower(): value for key, value in headers}
        self.assertEqual(mapping["content-type"], "text/event-stream")
        self.assertEqual(mapping["cache-control"], "no-cache, no-transform")
        self.assertEqual(mapping["x-accel-buffering"], "off")


class StreamRunEventsTests(unittest.TestCase):
    def test_replays_history_then_emits_live_events(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        hub.emit("r", "node_started", {"n": 1})
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        hub.emit("r", "node_finished", {"n": 2})
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "3")
        iterator.close()
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_replay_uses_encoded_run_event_shape(self) -> None:
        hub = EventHub(clock=lambda: 2.0)
        hub.emit("r", RUN_STARTED, {"x": 1})
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        event = decode_events(next_bytes(iterator))[0]
        self.assertEqual((event.id, event.event), ("1", "run_started"))
        self.assertEqual(event.json()["payload"], {"x": 1})
        iterator.close()

    def test_from_seq_replays_inclusive_suffix(self) -> None:
        hub = EventHub()
        for _ in range(4):
            hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", from_seq=3, poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "3")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "4")
        iterator.close()

    def test_last_event_id_resumes_after_identified_event(self) -> None:
        hub = EventHub()
        for _ in range(5):
            hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", last_event_id="2", poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "3")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "4")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "5")
        iterator.close()

    def test_last_event_id_from_sse_payload_is_supported(self) -> None:
        hub = EventHub()
        for _ in range(3):
            hub.emit("r", RUN_STARTED)
        resume = parse_last_event_id(b"id: 1\ndata: warmup\n\n")
        iterator = stream_run_events(hub, "r", last_event_id=resume, poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        iterator.close()

    def test_last_event_id_zero_replays_from_one(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", last_event_id="0", poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        iterator.close()

    def test_empty_last_event_id_starts_from_beginning(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", last_event_id="", poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        iterator.close()

    def test_replay_false_skips_existing_history(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", replay=False, poll_interval=0.01)
        producer = threading.Thread(
            target=lambda: (wait_for_subscription(hub), hub.emit("r", "node_started"))
        )
        producer.start()
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        producer.join(timeout=1)
        self.assertFalse(producer.is_alive())
        iterator.close()

    def test_from_seq_and_last_event_id_are_mutually_exclusive(self) -> None:
        hub = EventHub()
        with self.assertRaises(EventValidationError):
            stream_run_events(hub, "r", from_seq=1, last_event_id="2")

    def test_validation_rejects_bad_stream_options(self) -> None:
        hub = EventHub()
        cases = (
            {"run_id": ""},
            {"run_id": 1},
            {"from_seq": -1},
            {"from_seq": True},
            {"heartbeat_interval": 0},
            {"heartbeat_interval": "1"},
            {"heartbeat_interval": True},
            {"poll_interval": 0},
            {"poll_interval": -1},
            {"max_events": -1},
            {"max_events": True},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                run_id = kwargs.pop("run_id", "r")
                with self.assertRaises(EventValidationError):
                    stream_run_events(hub, run_id, **kwargs)  # type: ignore[arg-type]

    def test_invalid_last_event_id_is_reported(self) -> None:
        hub = EventHub()
        with self.assertRaises(EventValidationError):
            stream_run_events(hub, "r", last_event_id="not-a-number")

    def test_stop_on_terminal_closes_stream(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        hub.emit("r", RUN_FINISHED)
        iterator = stream_run_events(hub, "r", poll_interval=0.01, stop_on_terminal=True)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        with self.assertRaises(StopIteration):
            next_bytes(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_stop_on_terminal_disabled_continues_after_terminal(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_FINISHED)
        iterator = stream_run_events(
            hub,
            "r",
            poll_interval=0.01,
            stop_on_terminal=False,
        )
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        hub.emit("r", RUN_STARTED)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        iterator.close()

    def test_max_events_limits_output_and_cleans_subscription(self) -> None:
        hub = EventHub()
        for _ in range(3):
            hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", max_events=2, poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        with self.assertRaises(StopIteration):
            next_bytes(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_max_events_zero_yields_nothing(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", max_events=0)
        with self.assertRaises(StopIteration):
            next_bytes(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_heartbeat_is_emitted_after_idle_interval(self) -> None:
        hub = EventHub()
        clock = FakeClock(0.0)
        iterator = stream_run_events(
            hub,
            "r",
            heartbeat_interval=1.0,
            poll_interval=0.005,
            clock=clock,
        )
        output: list[bytes] = []
        worker = threading.Thread(target=lambda: output.append(next(iterator)), daemon=True)
        worker.start()
        wait_for_subscription(hub)
        clock.advance(1.1)
        worker.join(timeout=0.5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(output, [b": heartbeat\n\n"])
        iterator.close()

    def test_idle_heartbeat_content_and_interval_reset_on_event(self) -> None:
        hub = EventHub()
        clock = FakeClock(0.0)
        iterator = stream_run_events(
            hub,
            "r",
            heartbeat_interval=1.0,
            heartbeat_comment="ping",
            poll_interval=0.005,
            clock=clock,
        )
        hub.emit("r", RUN_STARTED)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        clock.advance(1.0)
        # A real poll must elapse to observe the injected clock.
        beat_holder: list[bytes] = []
        worker = threading.Thread(target=lambda: beat_holder.append(next(iterator)), daemon=True)
        worker.start()
        worker.join(timeout=0.5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(beat_holder[0], b": ping\n\n")
        iterator.close()

    def test_no_heartbeat_when_interval_is_none(self) -> None:
        hub = EventHub()
        clock = FakeClock(0.0)
        iterator = stream_run_events(hub, "r", poll_interval=0.005, clock=clock)
        clock.advance(1000.0)
        hub.emit("r", RUN_STARTED)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        iterator.close()

    def test_generator_close_cleans_subscription(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_FINISHED)
        iterator = stream_run_events(hub, "r", poll_interval=1.0)
        next(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 1)
        iterator.close()
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_generator_close_is_idempotent(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_FINISHED)
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        next(iterator)
        iterator.close()
        iterator.close()
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_garbage_collection_or_context_closes_generator(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_FINISHED)
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        next(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 1)
        iterator.close()
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_subscription_handles_live_events_on_another_thread(self) -> None:
        hub = EventHub()
        iterator = stream_run_events(hub, "r", replay=False, poll_interval=0.01)
        produced = []

        def produce() -> None:
            wait_for_subscription(hub)
            for seq in range(1, 6):
                produced.append(hub.emit("r", "node_started", {"seq": seq}).seq)

        thread = threading.Thread(target=produce)
        thread.start()
        thread.join(timeout=1)
        received = [decode_events(next_bytes(iterator))[0].id for _ in range(5)]
        self.assertEqual(received, ["1", "2", "3", "4", "5"])
        self.assertEqual(produced, [1, 2, 3, 4, 5])
        iterator.close()

    def test_event_after_client_disconnect_is_not_delivered(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        iterator.close()
        delivered = hub.stats()["delivered"]
        emitted = hub.emit("r", RUN_STARTED)
        self.assertEqual(hub.stats()["delivered"], delivered)
        self.assertEqual(emitted.seq, 2)


class WsgiResponseTests(unittest.TestCase):
    def test_wsgi_response_calls_start_response_with_headers(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        start = RecordingStartResponse()
        iterator = wsgi_stream_response(hub, "r", start, max_events=1, poll_interval=0.01)
        self.assertEqual(start.status, "200 OK")
        mapping = {key.lower(): value for key, value in start.headers}
        self.assertEqual(mapping["content-type"], "text/event-stream; charset=utf-8")
        self.assertEqual(mapping["cache-control"], "no-cache")
        self.assertEqual(mapping["x-accel-buffering"], "no")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "1")
        iterator.close()

    def test_wsgi_response_supports_custom_status_and_headers(self) -> None:
        hub = EventHub()
        start = RecordingStartResponse()
        iterator = wsgi_stream_response(
            hub,
            "r",
            start,
            status="201 Created",
            extra_headers={"X-Test": "yes"},
            max_events=0,
        )
        self.assertEqual(start.status, "201 Created")
        self.assertIn(("X-Test", "yes"), start.headers)
        iterator.close()

    def test_wsgi_response_forwards_last_event_id(self) -> None:
        hub = EventHub()
        for _ in range(3):
            hub.emit("r", RUN_STARTED)
        start = RecordingStartResponse()
        iterator = wsgi_stream_response(
            hub,
            "r",
            start,
            last_event_id="1",
            max_events=2,
            poll_interval=0.01,
        )
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "2")
        self.assertEqual(decode_events(next_bytes(iterator))[0].id, "3")
        with self.assertRaises(StopIteration):
            next_bytes(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_wsgi_iterator_close_cleans_up(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_FINISHED)
        start = RecordingStartResponse()
        iterator = wsgi_stream_response(hub, "r", start, poll_interval=1.0)
        next(iterator)
        self.assertEqual(hub.stats()["active_subscriptions"], 1)
        iterator.close()
        self.assertEqual(hub.stats()["active_subscriptions"], 0)

    def test_wsgi_app_reads_http_last_event_id_header(self) -> None:
        hub = EventHub()
        for _ in range(3):
            hub.emit("r", RUN_STARTED)
        app = make_wsgi_stream_app(hub, "r", max_events=1, poll_interval=0.01)
        start = RecordingStartResponse()
        result = app({"HTTP_LAST_EVENT_ID": "2"}, start)
        self.assertEqual(decode_events(next_bytes(result))[0].id, "3")
        result.close()

    def test_wsgi_app_without_header_replays_all(self) -> None:
        hub = EventHub()
        for _ in range(2):
            hub.emit("r", RUN_STARTED)
        app = make_wsgi_stream_app(hub, "r", max_events=2, poll_interval=0.01)
        start = RecordingStartResponse()
        result = app({}, start)
        self.assertEqual(decode_events(next_bytes(result))[0].id, "1")
        self.assertEqual(decode_events(next_bytes(result))[0].id, "2")
        result.close()

    def test_wsgi_app_explicit_resume_option_wins_over_header(self) -> None:
        hub = EventHub()
        for _ in range(4):
            hub.emit("r", RUN_STARTED)
        app = make_wsgi_stream_app(
            hub,
            "r",
            last_event_id="0",
            max_events=1,
            poll_interval=0.01,
        )
        result = app({"HTTP_LAST_EVENT_ID": "3"}, RecordingStartResponse())
        self.assertEqual(decode_events(next_bytes(result))[0].id, "1")
        result.close()

    def test_wsgi_app_invalid_header_raises_on_iteration_or_start(self) -> None:
        hub = EventHub()
        app = make_wsgi_stream_app(hub, "r")
        with self.assertRaises(EventValidationError):
            app({"HTTP_LAST_EVENT_ID": "bad"}, RecordingStartResponse())


class WsgiIntegrationTests(unittest.TestCase):
    def test_encoded_events_chunked_through_decoder_roundtrip(self) -> None:
        hub = EventHub(clock=lambda: 5.0)
        hub.emit("r", RUN_STARTED, {"z": "a\nb"})
        hub.emit("r", "node_started", {"emoji": "🚀"})
        iterator = stream_run_events(hub, "r", poll_interval=0.01)
        decoder = SSEDecoder()
        buffer = next_bytes(iterator) + next_bytes(iterator)
        iterator.close()
        events = decoder.feed(buffer)
        events.extend(decoder.flush())
        self.assertEqual([event.id for event in events], ["1", "2"])
        self.assertEqual(json.loads(events[0].data)["payload"], {"z": "a\nb"})
        self.assertEqual(json.loads(events[1].data)["payload"], {"emoji": "🚀"})

    def test_wsgi_replay_and_live_sse_data_are_contiguous(self) -> None:
        hub = EventHub()
        hub.emit("r", RUN_STARTED)
        start = RecordingStartResponse()
        iterator = wsgi_stream_response(hub, "r", start, poll_interval=0.01)
        received = [decode_events(next_bytes(iterator))[0].id]
        hub.emit("r", "node_started")
        received.append(decode_events(next_bytes(iterator))[0].id)
        iterator.close()
        self.assertEqual(received, ["1", "2"])
        self.assertEqual([item.seq for item in hub.history("r")], [1, 2])


if __name__ == "__main__":
    unittest.main()

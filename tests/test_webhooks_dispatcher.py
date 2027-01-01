"""Tests for webhook fan-out, delivery, retries, breakers, stats, and stores."""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flowforge.webhooks import (
    CircuitOpenError,
    CircuitState,
    Delivery,
    DeliveryError,
    DeliveryStatus,
    EndpointNotFoundError,
    InvalidWebhookUrlError,
    RetryPolicy,
    SecretNotFoundError,
    Transport,
    WebhookDispatcher,
    WebhookEndpoint,
    WebhookEvent,
    WebhookRequest,
    WebhookResponse,
    WebhookValidationError,
    event_matches,
    parse_signature_header,
    verify_signature,
)
from flowforge.webhooks.breaker import CircuitBreaker
from flowforge.webhooks.store import InMemoryDeliveryStore

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current += timedelta(seconds=seconds)
        return self.current


class FakeTransport:
    def __init__(self, responses: list[object] | None = None, default: object | None = None) -> None:
        self.responses = list(responses or [])
        self.default = default if default is not None else WebhookResponse(200, {}, b"ok")
        self.requests: list[WebhookRequest] = []

    def __call__(self, request: WebhookRequest) -> object:
        self.requests.append(request)
        if self.responses:
            response = self.responses.pop(0)
        else:
            response = self.default
        if isinstance(response, BaseException):
            raise response
        return response


class SendTransport:
    def __init__(self) -> None:
        self.requests: list[WebhookRequest] = []

    def send(self, request: WebhookRequest) -> WebhookResponse:
        self.requests.append(request)
        return WebhookResponse(200, {}, b"sent")


def make_endpoint(
    endpoint_id: str = "ep-1",
    *,
    tenant_id: str = "tenant-1",
    patterns: tuple[str, ...] = ("workflow.*",),
    url: str = "https://hooks.example.com/events",
    max_attempts: int = 5,
    secret_id: str = "secret-1",
    **overrides: object,
) -> WebhookEndpoint:
    values: dict[str, object] = {
        "id": endpoint_id,
        "tenant_id": tenant_id,
        "url": url,
        "event_patterns": patterns,
        "secret_id": secret_id,
        "created_at": NOW,
        "max_attempts": max_attempts,
    }
    values.update(overrides)
    return WebhookEndpoint(**values)  # type: ignore[arg-type]


def make_event(event_id: str = "ev-1", event_type: str = "workflow.created", tenant_id: str = "tenant-1") -> WebhookEvent:
    return WebhookEvent(
        event_id,
        event_type,
        tenant_id,
        {"b": 2, "a": 1},
        NOW,
        f"idem-{event_id}",
    )


def make_dispatcher(
    transport: object | None = None,
    *,
    clock: FakeClock | None = None,
    policy: RetryPolicy | None = None,
    endpoints: list[WebhookEndpoint] | None = None,
    **kwargs: object,
) -> tuple[WebhookDispatcher, FakeTransport, FakeClock]:
    fake_transport = transport if isinstance(transport, FakeTransport) else FakeTransport()
    fake_clock = clock or FakeClock()
    dispatcher = WebhookDispatcher(
        transport=fake_transport,  # type: ignore[arg-type]
        clock=fake_clock,
        retry_policy=policy
        or RetryPolicy(base_delay_seconds=10, max_delay_seconds=100, max_attempts=5),
        rng=kwargs.pop("rng", lambda: 0.5),
        secret_store=kwargs.pop("secret_store", {"secret-1": "s3cr3t"}),
        **kwargs,
    )
    if endpoints is not None:
        dispatcher.set_endpoint_source(endpoints)
    return dispatcher, fake_transport, fake_clock


class DispatcherConfigurationTests(unittest.TestCase):
    def test_invalid_configuration_matrix(self) -> None:
        transport = FakeTransport()
        cases = (
            {"transport": None},
            {"transport": 123},
            {"response_excerpt_length": -1},
            {"response_excerpt_length": True},
            {"store": object()},
            {"secret_resolver": "not-callable"},
            {"secret_store": []},
            {"retry_policy": object()},
            {"failure_threshold": 0},
            {"circuit_open_seconds": 0},
        )
        for overrides in cases:
            values: dict[str, object] = {"transport": transport}
            values.update(overrides)
            with self.subTest(overrides=overrides):
                with self.assertRaises(WebhookValidationError):
                    WebhookDispatcher(**values)  # type: ignore[arg-type]

    def test_transport_protocol_and_object_send(self) -> None:
        transport = SendTransport()
        self.assertIsInstance(transport, Transport)
        dispatcher = WebhookDispatcher(
            transport=transport,
            clock=FakeClock(),
            secret_store={"secret-1": "s3cr3t"},
        )
        endpoint = make_endpoint()
        dispatcher.set_endpoint_source([endpoint])
        dispatcher.dispatch_event(make_event())
        done = dispatcher.deliver_due()
        self.assertEqual(done[0].status, DeliveryStatus.DELIVERED)
        self.assertEqual(len(transport.requests), 1)

    def test_dispatch_without_endpoint_source_raises(self) -> None:
        dispatcher, _, _ = make_dispatcher()
        with self.assertRaises(WebhookValidationError):
            dispatcher.dispatch_event(make_event())

    def test_secret_set_and_missing_secret(self) -> None:
        dispatcher, transport, _ = make_dispatcher(secret_store={})
        endpoint = make_endpoint()
        dispatcher.set_endpoint_source([endpoint])
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.status, DeliveryStatus.FAILED)
        self.assertEqual(first.attempts, ())
        self.assertEqual(transport.requests, [])
        dispatcher.set_secret("secret-1", "new-secret")
        dispatcher.enqueue_for_endpoint(make_event("ev-2"), endpoint)
        second = dispatcher.deliver_due()[0]
        self.assertEqual(second.status, DeliveryStatus.DELIVERED)


class FanOutTests(unittest.TestCase):
    def test_fan_out_filters_tenant_enabled_and_pattern(self) -> None:
        endpoints = [
            make_endpoint("ep-match", patterns=("workflow.*",)),
            make_endpoint("ep-other-tenant", tenant_id="tenant-2"),
            make_endpoint("ep-disabled", enabled=False),
            make_endpoint("ep-nonmatch", patterns=("run.*",)),
            make_endpoint("ep-exact", patterns=("workflow.created",)),
        ]
        dispatcher, _, _ = make_dispatcher(endpoints=endpoints)
        result = dispatcher.dispatch_event(make_event())
        self.assertEqual(result.matched_endpoint_ids, ("ep-match", "ep-exact"))
        self.assertEqual(len(result.deliveries), 2)
        for delivery in result.deliveries:
            self.assertEqual(delivery.status, DeliveryStatus.PENDING)
            self.assertEqual(delivery.next_attempt_at, NOW)
        self.assertEqual(dispatcher.pending_deliveries(), result.deliveries)

    def test_fan_out_event_matches_helpers(self) -> None:
        self.assertTrue(event_matches(("workflow.*", "run.*"), "workflow.created"))
        self.assertFalse(event_matches(("workflow.*",), "run.created"))
        with self.assertRaises(WebhookValidationError):
            event_matches("workflow.*", "workflow.created")

    def test_dispatch_rejects_invalid_arguments(self) -> None:
        dispatcher, _, _ = make_dispatcher()
        with self.assertRaises(WebhookValidationError):
            dispatcher.dispatch_event("not-an-event")  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            dispatcher.dispatch_event_to_endpoints(make_event(), "not-endpoints")  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            dispatcher.dispatch_event_to_endpoints(make_event(), ["not-endpoint"])  # type: ignore[list-item]

    def test_dispatch_ssrf_guard_blocks_private_endpoint(self) -> None:
        endpoint = make_endpoint(url="http://127.0.0.1:8080/hook")
        dispatcher, _, _ = make_dispatcher(endpoints=[endpoint])
        with self.assertRaises(InvalidWebhookUrlError) as caught:
            dispatcher.dispatch_event(make_event())
        self.assertEqual(caught.exception.reason, "private_or_loopback_host")
        self.assertEqual(dispatcher.stats().total, 0)

    def test_dispatch_allows_private_when_configured(self) -> None:
        endpoint = make_endpoint(url="http://127.0.0.1:8080/hook")
        dispatcher, _, _ = make_dispatcher(
            endpoints=[endpoint],
            allow_private_networks=True,
        )
        result = dispatcher.dispatch_event(make_event())
        self.assertEqual(len(result.deliveries), 1)

    def test_duplicate_event_same_content_is_idempotent(self) -> None:
        endpoint = make_endpoint()
        dispatcher, _, _ = make_dispatcher(endpoints=[endpoint])
        first = dispatcher.dispatch_event(make_event())
        second = dispatcher.dispatch_event(make_event())
        self.assertEqual(len(first.deliveries), 1)
        self.assertEqual(len(second.deliveries), 1)
        self.assertEqual(len(dispatcher.store), 2)

    def test_duplicate_event_conflict_raises(self) -> None:
        endpoint = make_endpoint()
        dispatcher, _, _ = make_dispatcher(endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        changed = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"different": True}, NOW)
        with self.assertRaises(WebhookValidationError):
            dispatcher.dispatch_event(changed)

    def test_enqueue_bypasses_filters(self) -> None:
        endpoint = make_endpoint(patterns=("run.*",), enabled=False)
        dispatcher, _, _ = make_dispatcher(endpoints=[endpoint])
        delivery = dispatcher.enqueue_for_endpoint(make_event(), endpoint)
        self.assertEqual(delivery.endpoint_id, endpoint.id)
        self.assertEqual(dispatcher.stats().pending, 1)


class DeliveryExecutionTests(unittest.TestCase):
    def test_successful_delivery_headers_and_signature(self) -> None:
        endpoint = make_endpoint(headers={"X-Custom": "custom"})
        dispatcher, transport, clock = make_dispatcher(endpoints=[endpoint])
        dispatcher.registration_after = LIST = []  # type: ignore[attr-defined]
        event = make_event()
        dispatcher.dispatch_event(event)
        done = dispatcher.deliver_due()
        self.assertEqual(len(done), 1)
        delivery = done[0]
        self.assertEqual(delivery.status, DeliveryStatus.DELIVERED)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertEqual(len(delivery.attempts), 1)
        attempt = delivery.attempts[0]
        self.assertEqual(attempt.status_code, 200)
        self.assertTrue(attempt.succeeded)
        self.assertIsNone(attempt.error)
        self.assertEqual(attempt.response_excerpt, "ok")
        request = transport.requests[0]
        self.assertEqual(request.url, endpoint.url)
        self.assertEqual(request.header("Content-Type"), "application/json")
        self.assertEqual(request.header("X-Custom"), "custom")
        self.assertEqual(request.header("X-FlowForge-Event"), "workflow.created")
        self.assertEqual(request.header("X-FlowForge-Event-Id"), "ev-1")
        self.assertEqual(request.header("X-FlowForge-Delivery"), delivery.id)
        self.assertEqual(request.header("X-FlowForge-Attempt"), "1")
        self.assertEqual(request.header("Idempotency-Key"), "idem-ev-1")
        header = request.header("X-FlowForge-Signature")
        self.assertIsNotNone(header)
        self.assertTrue(verify_signature(request.body, header or "", "s3cr3t", now=NOW))
        self.assertEqual(request.body, event.to_canonical_body())
        _ = clock, LIST

    def test_delivery_is_not_due_before_scheduled_time(self) -> None:
        endpoint = make_endpoint()
        dispatcher, _, clock = make_dispatcher(endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        self.assertEqual(dispatcher.deliver_due(clock() - timedelta(seconds=1)), ())
        self.assertEqual(dispatcher.deliver_due(clock()), dispatcher.pending_deliveries()[:0] or dispatcher.list_deliveries(status="delivered"))

    def test_response_excerpt_truncation(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport([WebhookResponse(200, {}, "0123456789")])
        dispatcher, _, _ = make_dispatcher(
            transport,
            endpoints=[endpoint],
            response_excerpt_length=5,
        )
        dispatcher.dispatch_event(make_event())
        delivery = dispatcher.deliver_due()[0]
        self.assertEqual(delivery.attempts[0].response_excerpt, "01234")

    def test_retry_on_500_then_success(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport([WebhookResponse(500, {}, b"busy"), WebhookResponse(200, {}, b"ok")])
        dispatcher, _, clock = make_dispatcher(transport, endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.status, DeliveryStatus.PENDING)
        self.assertEqual(first.attempt_count, 1)
        self.assertEqual(first.attempts[0].status_code, 500)
        self.assertEqual(first.attempts[0].error, "HTTP 500")
        self.assertEqual(first.next_attempt_at, clock() + timedelta(seconds=5))
        self.assertEqual(dispatcher.deliver_due(clock() + timedelta(seconds=4)), ())
        clock.advance(5)
        second = dispatcher.deliver_due()[0]
        self.assertEqual(second.status, DeliveryStatus.DELIVERED)
        self.assertEqual(second.attempt_count, 2)
        self.assertEqual([attempt.number for attempt in second.attempts], [1, 2])

    def test_retryable_status_matrix_delivery(self) -> None:
        for status in (408, 429, 500, 502, 503, 599):
            with self.subTest(status=status):
                endpoint = make_endpoint()
                transport = FakeTransport([WebhookResponse(status, {}, b"retry")])
                dispatcher, _, _ = make_dispatcher(transport, endpoints=[endpoint])
                dispatcher.dispatch_event(make_event())
                delivery = dispatcher.deliver_due()[0]
                self.assertEqual(delivery.status, DeliveryStatus.PENDING)
                self.assertEqual(delivery.next_attempt_at, NOW + timedelta(seconds=5))

    def test_permanent_status_matrix_delivery(self) -> None:
        for status in (400, 401, 403, 404, 409, 410, 422, 451):
            with self.subTest(status=status):
                endpoint = make_endpoint()
                transport = FakeTransport([WebhookResponse(status, {}, b"no")])
                dispatcher, _, _ = make_dispatcher(transport, endpoints=[endpoint])
                dispatcher.dispatch_event(make_event())
                delivery = dispatcher.deliver_due()[0]
                self.assertEqual(delivery.status, DeliveryStatus.FAILED)
                self.assertEqual(delivery.attempt_count, 1)
                self.assertIsNone(delivery.next_attempt_at)

    def test_dead_letter_after_max_attempts(self) -> None:
        endpoint = make_endpoint(max_attempts=2)
        transport = FakeTransport([WebhookResponse(503), WebhookResponse(503)])
        dispatcher, _, clock = make_dispatcher(transport, endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.status, DeliveryStatus.PENDING)
        clock.advance(5)
        second = dispatcher.deliver_due()[0]
        self.assertEqual(second.status, DeliveryStatus.DEAD)
        self.assertEqual(second.attempt_count, 2)
        self.assertIsNone(second.next_attempt_at)
        self.assertEqual(dispatcher.deliver_due(clock()), ())

    def test_retry_after_header_seconds_and_date(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport(
            [
                WebhookResponse(429, {"Retry-After": "9"}, b"slow"),
                WebhookResponse(200, {}, b"ok"),
            ]
        )
        dispatcher, _, clock = make_dispatcher(transport, endpoints=[endpoint], rng=lambda: 0.0)
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.next_attempt_at, NOW + timedelta(seconds=9))
        self.assertEqual(dispatcher.deliver_due(clock() + timedelta(seconds=8)), ())
        clock.advance(9)
        self.assertEqual(dispatcher.deliver_due()[0].status, DeliveryStatus.DELIVERED)

    def test_retry_after_http_date_delivery(self) -> None:
        endpoint = make_endpoint()
        future = NOW + timedelta(seconds=30)
        header = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        transport = FakeTransport([WebhookResponse(503, {"Retry-After": header}), WebhookResponse(200)])
        dispatcher, _, _ = make_dispatcher(transport, endpoints=[endpoint], rng=lambda: 0.0)
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.next_attempt_at, future)

    def test_transport_exception_is_retryable_delivery_error(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport([RuntimeError("connection reset"), WebhookResponse(200)])
        dispatcher, _, clock = make_dispatcher(transport, endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.status, DeliveryStatus.PENDING)
        self.assertIn("connection reset", first.attempts[0].error or "")
        self.assertIsNone(first.attempts[0].status_code)
        clock.advance(5)
        self.assertEqual(dispatcher.deliver_due()[0].status, DeliveryStatus.DELIVERED)

    def test_explicit_delivery_error_retryability(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport(
            [
                DeliveryError("permanent", retryable=False, status_code=400),
                DeliveryError("temporary", retryable=True, status_code=502),
            ]
        )
        dispatcher, _, clock = make_dispatcher(transport, endpoints=[endpoint])
        dispatcher.enqueue_for_endpoint(make_event("ev-1"), endpoint)
        first = dispatcher.deliver_due()[0]
        self.assertEqual(first.status, DeliveryStatus.FAILED)
        dispatcher.enqueue_for_endpoint(make_event("ev-2"), endpoint)
        second = dispatcher.deliver_due()[0]
        self.assertEqual(second.status, DeliveryStatus.PENDING)
        self.assertEqual(second.attempts[0].status_code, 502)
        _ = clock

    def test_mapping_transport_response(self) -> None:
        endpoint = make_endpoint()

        def transport(request: WebhookRequest) -> dict[str, object]:
            return {"status_code": 204, "headers": {}, "body": b""}

        dispatcher = WebhookDispatcher(
            transport=transport,
            clock=FakeClock(),
            secret_store={"secret-1": "s3cr3t"},
        )
        dispatcher.set_endpoint_source([endpoint])
        dispatcher.dispatch_event(make_event())
        self.assertEqual(dispatcher.deliver_due()[0].status, DeliveryStatus.DELIVERED)

    def test_invalid_transport_response_is_retryable_error(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport(["not-a-response"])
        dispatcher, _, _ = make_dispatcher(transport, endpoints=[endpoint])
        dispatcher.dispatch_event(make_event())
        delivery = dispatcher.deliver_due()[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING)
        self.assertIn("invalid response", delivery.attempts[0].error or "")

    def test_delivery_missing_endpoint_marks_failed(self) -> None:
        dispatcher, _, _ = make_dispatcher()
        dispatcher.enqueue_for_endpoint(make_event(), make_endpoint("missing"))
        delivery = dispatcher.deliver_due()[0]
        self.assertEqual(delivery.status, DeliveryStatus.FAILED)
        with self.assertRaises(EndpointNotFoundError):
            dispatcher._find_endpoint("missing")  # type: ignore[attr-defined]

    def test_deliver_due_ignores_future_and_terminal(self) -> None:
        endpoint = make_endpoint()
        dispatcher, _, clock = make_dispatcher(endpoints=[endpoint])
        dispatcher.enqueue_for_endpoint(
            make_event(),
            endpoint,
            next_attempt_at=clock() + timedelta(seconds=100),
        )
        self.assertEqual(dispatcher.deliver_due(), ())
        clock.advance(100)
        self.assertEqual(len(dispatcher.deliver_due()), 1)
        self.assertEqual(dispatcher.deliver_due(), ())


class CircuitBreakerTests(unittest.TestCase):
    def test_transitions_closed_open_half_open_closed(self) -> None:
        endpoint = make_endpoint(max_attempts=5)
        transport = FakeTransport(
            [
                WebhookResponse(500),
                WebhookResponse(500),
                WebhookResponse(200),
            ]
        )
        dispatcher, _, clock = make_dispatcher(
            transport,
            endpoints=[endpoint],
            failure_threshold=2,
            circuit_open_seconds=60,
        )
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.CLOSED)
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.CLOSED)
        clock.advance(5)
        second = dispatcher.deliver_due()[0]
        self.assertEqual(second.status, DeliveryStatus.PENDING)
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.OPEN)
        self.assertEqual(dispatcher.circuit_open_until("ep-1"), clock() + timedelta(seconds=60))
        self.assertEqual(second.next_attempt_at, clock() + timedelta(seconds=60))
        clock.advance(60)
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.HALF_OPEN)
        third = dispatcher.deliver_due()[0]
        self.assertEqual(third.status, DeliveryStatus.DELIVERED)
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.CLOSED)
        self.assertIsNone(dispatcher.circuit_open_until("ep-1"))

    def test_half_open_failure_reopens_circuit(self) -> None:
        endpoint = make_endpoint(max_attempts=5)
        transport = FakeTransport([WebhookResponse(500), WebhookResponse(500), WebhookResponse(500)])
        dispatcher, _, clock = make_dispatcher(
            transport,
            endpoints=[endpoint],
            failure_threshold=2,
            circuit_open_seconds=60,
        )
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        clock.advance(5)
        dispatcher.deliver_due()
        clock.advance(60)
        third = dispatcher.deliver_due()[0]
        self.assertEqual(third.status, DeliveryStatus.PENDING)
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.OPEN)
        self.assertEqual(dispatcher.circuit_open_until("ep-1"), clock() + timedelta(seconds=60))

    def test_dispatch_during_open_schedules_for_open_until(self) -> None:
        endpoint = make_endpoint()
        transport = FakeTransport([WebhookResponse(500), WebhookResponse(500), WebhookResponse(200)])
        dispatcher, _, clock = make_dispatcher(
            transport,
            endpoints=[endpoint],
            failure_threshold=1,
            circuit_open_seconds=30,
        )
        dispatcher.dispatch_event(make_event("ev-1"))
        dispatcher.deliver_due()
        self.assertEqual(dispatcher.circuit_state("ep-1"), CircuitState.OPEN)
        result = dispatcher.dispatch_event(make_event("ev-2"))
        self.assertEqual(result.deliveries[0].next_attempt_at, clock() + timedelta(seconds=30))

    def test_breaker_direct_probe_in_flight_rejects_concurrent(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, open_seconds=10)
        breaker.record_failure("ep-1", now=NOW)
        self.assertEqual(breaker.state("ep-1", now=NOW), CircuitState.OPEN)
        self.assertEqual(breaker.state("ep-1", now=NOW + timedelta(seconds=10)), CircuitState.HALF_OPEN)
        breaker.acquire("ep-1", now=NOW + timedelta(seconds=10))
        with self.assertRaises(CircuitOpenError) as caught:
            breaker.acquire("ep-1", now=NOW + timedelta(seconds=10))
        self.assertEqual(caught.exception.reason, "half_open_probe_in_flight")
        breaker.release_probe("ep-1")
        breaker.acquire("ep-1", now=NOW + timedelta(seconds=10))
        breaker.record_success("ep-1")
        self.assertEqual(breaker.state("ep-1", now=NOW + timedelta(seconds=10)), CircuitState.CLOSED)

    def test_breaker_acquire_open_raises_with_retry_after(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, open_seconds=30)
        breaker.record_failure("ep-1", now=NOW)
        with self.assertRaises(CircuitOpenError) as caught:
            breaker.acquire("ep-1", now=NOW + timedelta(seconds=5))
        self.assertEqual(caught.exception.retry_after_seconds, 25.0)
        self.assertEqual(caught.exception.open_until, NOW + timedelta(seconds=30))

    def test_breaker_reset_and_unknown_endpoint(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, open_seconds=10)
        self.assertEqual(breaker.state("unknown", now=NOW), CircuitState.CLOSED)
        breaker.record_failure("ep-1", now=NOW)
        breaker.reset("ep-1")
        self.assertEqual(breaker.state("ep-1", now=NOW), CircuitState.CLOSED)
        breaker.record_failure("ep-1", now=NOW)
        breaker.reset()
        self.assertEqual(breaker.state("ep-1", now=NOW), CircuitState.CLOSED)

    def test_breaker_configuration_validation(self) -> None:
        with self.assertRaises(WebhookValidationError):
            CircuitBreaker(failure_threshold=0)
        with self.assertRaises(WebhookValidationError):
            CircuitBreaker(open_seconds=0)


class SignatureRotationDeliveryTests(unittest.TestCase):
    def test_dual_signatures_during_rotation_then_current_only(self) -> None:
        endpoint = make_endpoint(
            previous_secret_id="secret-old",
            rotation_until=NOW + timedelta(seconds=10),
        )
        dispatcher, transport, clock = make_dispatcher(
            endpoints=[endpoint],
            secret_store={"secret-1": "new", "secret-old": "old"},
        )
        dispatcher.dispatch_event(make_event("ev-1"))
        dispatcher.deliver_due()
        header = transport.requests[0].header("X-FlowForge-Signature") or ""
        self.assertEqual(len(parse_signature_header(header)[1]), 2)
        body = transport.requests[0].body
        self.assertTrue(verify_signature(body, header, "new", now=NOW))
        self.assertTrue(verify_signature(body, header, "old", now=NOW))
        clock.advance(11)
        dispatcher.dispatch_event(make_event("ev-2"))
        dispatcher.deliver_due()
        later_header = transport.requests[1].header("X-FlowForge-Signature") or ""
        later_body = transport.requests[1].body
        self.assertEqual(len(parse_signature_header(later_header)[1]), 1)
        self.assertTrue(verify_signature(later_body, later_header, "new", now=clock()))
        self.assertFalse(verify_signature(later_body, later_header, "old", now=clock()))

    def test_missing_previous_secret_falls_back_to_current(self) -> None:
        endpoint = make_endpoint(
            previous_secret_id="missing-old",
            rotation_until=NOW + timedelta(seconds=10),
        )
        dispatcher, transport, _ = make_dispatcher(
            endpoints=[endpoint],
            secret_store={"secret-1": "new"},
        )
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        header = transport.requests[0].header("X-FlowForge-Signature") or ""
        self.assertEqual(len(parse_signature_header(header)[1]), 1)


class DeliveryQueryAndStatsTests(unittest.TestCase):
    def test_queries_by_endpoint_event_and_status(self) -> None:
        ep1 = make_endpoint("ep-1")
        ep2 = make_endpoint("ep-2")
        transport = FakeTransport([WebhookResponse(200), WebhookResponse(404)])
        dispatcher, _, _ = make_dispatcher(
            transport,
            endpoints=[ep1, ep2],
            allow_private_networks=False,
        )
        result = dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        self.assertEqual(len(dispatcher.deliveries_for_event("ev-1")), 2)
        self.assertEqual(len(dispatcher.deliveries_for_endpoint("ep-1")), 1)
        self.assertEqual(len(dispatcher.deliveries_by_status(DeliveryStatus.DELIVERED)), 1)
        self.assertEqual(len(dispatcher.deliveries_by_status("failed")), 1)
        self.assertEqual(len(dispatcher.list_deliveries(status="pending")), 0)
        self.assertEqual(len(dispatcher.list_deliveries(event_id="ev-1", endpoint_id="ep-1")), 1)
        self.assertIsNotNone(dispatcher.get_delivery(result.deliveries[0].id))
        self.assertIsNone(dispatcher.get_delivery("missing"))

    def test_invalid_status_query_raises(self) -> None:
        dispatcher, _, _ = make_dispatcher()
        with self.assertRaises(WebhookValidationError):
            dispatcher.deliveries_by_status("bogus")

    def test_stats_counts_success_rate_and_endpoint_timestamps(self) -> None:
        ep1 = make_endpoint("ep-1")
        ep2 = make_endpoint("ep-2")
        transport = FakeTransport([WebhookResponse(200), WebhookResponse(404)])
        dispatcher, _, _ = make_dispatcher(transport, endpoints=[ep1, ep2])
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        stats = dispatcher.stats()
        self.assertEqual(stats.total, 2)
        self.assertEqual(stats.delivered, 1)
        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.dead, 0)
        self.assertEqual(stats.pending, 0)
        self.assertEqual(stats.success_rate, 0.5)
        self.assertEqual(stats.counts["total"], 2)
        self.assertEqual(stats.by_status["delivered"], 1)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats.per_endpoint["ep-1"].delivered, 1)
        self.assertEqual(stats.per_endpoint["ep-1"].last_success_at, NOW)
        self.assertIsNone(stats.per_endpoint["ep-1"].last_failure_at)
        self.assertEqual(stats.per_endpoint["ep-2"].failed, 1)
        self.assertIsNone(stats.per_endpoint["ep-2"].last_success_at)
        self.assertEqual(stats.per_endpoint["ep-2"].last_failure_at, NOW)
        data = stats.to_dict()
        self.assertEqual(data["endpoints"]["ep-1"]["delivered"], 1)
        self.assertEqual(data["per_endpoint"]["ep-2"]["failed"], 1)

    def test_stats_empty_and_dead(self) -> None:
        dispatcher, _, clock = make_dispatcher()
        self.assertEqual(dispatcher.stats().success_rate, 0.0)
        self.assertEqual(dispatcher.stats().counts["total"], 0)
        endpoint = make_endpoint(max_attempts=1)
        dispatcher.set_endpoint_source([endpoint])
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        dispatcher.stats()
        _ = clock

    def test_stats_mixed_dead_and_success_success_rate(self) -> None:
        ep_dead = make_endpoint("ep-dead", max_attempts=1)
        ep_ok = make_endpoint("ep-ok")
        transport = FakeTransport([WebhookResponse(500), WebhookResponse(200)])
        dispatcher, _, _ = make_dispatcher(transport, endpoints=[ep_dead, ep_ok])
        dispatcher.dispatch_event(make_event())
        dispatcher.deliver_due()
        stats = dispatcher.stats()
        self.assertEqual(stats.dead, 1)
        self.assertEqual(stats.delivered, 1)
        self.assertEqual(stats.success_rate, 0.5)

    def test_store_due_order_and_filters(self) -> None:
        store = InMemoryDeliveryStore()
        first = Delivery("del-2", "ep-1", "ev-1", next_attempt_at=NOW + timedelta(seconds=5), created_at=NOW)
        second = Delivery("del-1", "ep-2", "ev-1", next_attempt_at=NOW, created_at=NOW)
        third = Delivery("del-3", "ep-1", "ev-2", status=DeliveryStatus.DELIVERED, created_at=NOW)
        store.add_delivery(first)
        store.add_delivery(second)
        store.add_delivery(third)
        self.assertEqual([item.id for item in store.due_deliveries(NOW)], ["del-1"])
        self.assertEqual(len(store.due_deliveries(NOW + timedelta(seconds=5))), 2)
        self.assertEqual(len(store.list_deliveries(endpoint_id="ep-1")), 2)
        self.assertEqual(len(store.list_deliveries(event_id="ev-1")), 2)
        self.assertEqual(len(store.list_deliveries(status="delivered")), 1)
        self.assertEqual(len(store), 3)
        self.assertEqual(len(store.due_deliveries(NOW + timedelta(seconds=30))), 2)

    def test_store_duplicate_and_missing_updates(self) -> None:
        store = InMemoryDeliveryStore()
        delivery = Delivery("del-1", "ep-1", "ev-1", created_at=NOW)
        store.add_delivery(delivery)
        with self.assertRaises(WebhookValidationError):
            store.add_delivery(delivery)
        with self.assertRaises(WebhookValidationError):
            store.update_delivery(Delivery("missing", "ep-1", "ev-1", created_at=NOW))
        with self.assertRaises(WebhookValidationError):
            store.add_delivery("bad")  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            store.update_delivery("bad")  # type: ignore[arg-type]

    def test_store_event_and_merge_semantics(self) -> None:
        store = InMemoryDeliveryStore()
        event = make_event()
        store.add_event(event)
        store.add_event(event)
        self.assertEqual(store.get_event("ev-1"), event)
        self.assertEqual(len(store.list_events()), 1)
        changed = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"changed": True}, NOW)
        with self.assertRaises(WebhookValidationError):
            store.add_event(changed)
        with self.assertRaises(WebhookValidationError):
            store.add_event("bad")  # type: ignore[arg-type]
        delivery = Delivery("del-1", "ep-1", "ev-1", created_at=NOW)
        store.merge_contents([event], [delivery])
        store.merge_contents([event], [delivery])
        self.assertEqual(len(store), 1)
        with self.assertRaises(WebhookValidationError):
            store.merge_contents([changed], [])
        with self.assertRaises(WebhookValidationError):
            store.merge_contents([event], [delivery, delivery])
        store.replace_contents([event], [])
        self.assertEqual(len(store), 0)


class ConcurrencyAndIsolationTests(unittest.TestCase):
    def test_parallel_dispatch_creates_unique_deliveries(self) -> None:
        endpoint = make_endpoint()
        dispatcher, _, _ = make_dispatcher(endpoints=[endpoint])
        barrier = threading.Barrier(10)

        def worker(index: int) -> int:
            barrier.wait()
            result = dispatcher.dispatch_event(make_event(f"ev-{index}"))
            return len(result.deliveries)

        with ThreadPoolExecutor(max_workers=10) as executor:
            counts = list(executor.map(worker, range(10)))
        self.assertEqual(counts, [1] * 10)
        self.assertEqual(len(dispatcher.pending_deliveries()), 10)
        self.assertEqual(len({delivery.id for delivery in dispatcher.pending_deliveries()}), 10)

    def test_parallel_deliver_due_does_not_double_transport(self) -> None:
        endpoint = make_endpoint()
        calls = 0
        lock = threading.Lock()

        def slow_transport(request: WebhookRequest) -> WebhookResponse:
            nonlocal calls
            with lock:
                calls += 1
            return WebhookResponse(200, {}, b"ok")

        dispatcher = WebhookDispatcher(
            transport=slow_transport,
            clock=FakeClock(),
            secret_store={"secret-1": "s3cr3t"},
        )
        dispatcher.set_endpoint_source([endpoint])
        dispatcher.dispatch_event(make_event())
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: dispatcher.deliver_due(), range(4)))
        self.assertEqual(calls, 1)
        self.assertEqual(sum(len(item) for item in results), 1)
        self.assertEqual(dispatcher.stats().delivered, 1)


if __name__ == "__main__":
    unittest.main()

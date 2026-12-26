"""Standard-library tests for the FlowForge webhook trigger module."""

from __future__ import annotations

import hashlib
import hmac
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.triggers import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    EndpointDisabledError,
    IDEMPOTENCY_KEY_HEADER,
    InvalidPayloadError,
    InvalidSignatureError,
    MethodNotAllowedError,
    PayloadTooLargeError,
    ReplayError,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookEndpoint,
    WebhookEvent,
    WebhookReceiver,
)


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current


def make_endpoint(**overrides: object) -> WebhookEndpoint:
    values: dict[str, object] = {
        "endpoint_id": "orders-hook",
        "workflow_id": "orders-workflow",
        "secret": "top-secret-value",
    }
    values.update(overrides)
    return WebhookEndpoint(**values)  # type: ignore[arg-type]


def sign(secret: str, body: bytes, timestamp: str | None = None) -> str:
    signed_content = body
    if timestamp is not None:
        signed_content = timestamp.encode("utf-8") + b"." + body
    digest = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class WebhookEndpointTests(unittest.TestCase):
    def test_defaults_and_secret_is_excluded_from_repr(self) -> None:
        secret = "never-render-this-secret"
        endpoint = make_endpoint(secret=secret)

        self.assertEqual(endpoint.allowed_methods, ("POST",))
        self.assertEqual(endpoint.max_payload_bytes, DEFAULT_MAX_PAYLOAD_BYTES)
        self.assertTrue(endpoint.enabled)
        self.assertTrue(endpoint.require_signature)
        self.assertNotIn(secret, repr(endpoint))
        self.assertNotIn("secret", repr(endpoint))

        with self.assertRaises(FrozenInstanceError):
            endpoint.enabled = False  # type: ignore[misc]

    def test_allowed_methods_are_normalized(self) -> None:
        endpoint = make_endpoint(allowed_methods=["post", "PUT", "post"])
        self.assertEqual(endpoint.allowed_methods, ("POST", "PUT"))


class WebhookSignatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.clock = FixedClock(self.now)
        self.receiver = WebhookReceiver(clock=self.clock)
        self.endpoint = make_endpoint()
        self.body = b'{"order_id":"ord-1"}'

    def test_valid_signature_is_accepted_with_case_insensitive_headers(self) -> None:
        event = self.receiver.receive(
            self.endpoint,
            "post",
            {
                "content-type": "application/json",
                "x-webhook-signature": sign(self.endpoint.secret, self.body),
            },
            self.body,
        )

        self.assertIsInstance(event, WebhookEvent)
        self.assertEqual(event.endpoint_id, "orders-hook")
        self.assertEqual(event.workflow_id, "orders-workflow")
        self.assertEqual(event.received_at, self.now)
        self.assertEqual(event.payload, {"order_id": "ord-1"})
        self.assertEqual(event.content_type, "application/json")

    def test_wrong_signature_is_rejected(self) -> None:
        with self.assertRaises(InvalidSignatureError) as caught:
            self.receiver.receive(
                self.endpoint,
                "POST",
                {
                    "Content-Type": "application/json",
                    SIGNATURE_HEADER: sign("wrong-secret", self.body),
                },
                self.body,
            )
        self.assertEqual(caught.exception.code, "INVALID_SIGNATURE")
        self.assertNotIn(self.endpoint.secret, str(caught.exception))

    def test_missing_and_malformed_signatures_are_rejected(self) -> None:
        with self.assertRaises(InvalidSignatureError):
            self.receiver.receive(self.endpoint, "POST", {}, self.body)
        with self.assertRaises(InvalidSignatureError):
            self.receiver.receive(
                self.endpoint,
                "POST",
                {SIGNATURE_HEADER: "not-a-signature"},
                self.body,
            )

    def test_timestamp_signature_is_accepted_and_expired_timestamp_is_rejected(self) -> None:
        timestamp = str(int(self.now.timestamp()))
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(self.endpoint.secret, self.body, timestamp),
            TIMESTAMP_HEADER: timestamp,
        }
        event = self.receiver.receive(self.endpoint, "POST", headers, self.body)
        self.assertEqual(event.payload, {"order_id": "ord-1"})

        iso_timestamp = self.now.isoformat()
        iso_event = self.receiver.receive(
            self.endpoint,
            "POST",
            {
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sign(self.endpoint.secret, self.body, iso_timestamp),
                TIMESTAMP_HEADER: iso_timestamp,
            },
            self.body,
        )
        self.assertEqual(iso_event.payload, {"order_id": "ord-1"})

        expired = str(int((self.now - timedelta(seconds=301)).timestamp()))
        with self.assertRaises(ReplayError) as caught:
            self.receiver.receive(
                self.endpoint,
                "POST",
                {
                    "Content-Type": "application/json",
                    SIGNATURE_HEADER: sign(self.endpoint.secret, self.body, expired),
                    TIMESTAMP_HEADER: expired,
                },
                self.body,
            )
        self.assertEqual(caught.exception.code, "REPLAY_ERROR")

    def test_empty_secret_requires_explicit_opt_out(self) -> None:
        endpoint = make_endpoint(secret="", require_signature=False)
        event = self.receiver.receive(
            endpoint,
            "POST",
            {"Content-Type": "text/plain"},
            b"hello",
        )
        self.assertEqual(event.payload, "hello")

        required_endpoint = make_endpoint(secret="", require_signature=True)
        with self.assertRaises(InvalidSignatureError):
            self.receiver.receive(required_endpoint, "POST", {}, b"hello")


class WebhookRequestValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.receiver = WebhookReceiver(clock=FixedClock(self.now))
        self.body = b"payload"

    def test_method_not_allowed(self) -> None:
        endpoint = make_endpoint(allowed_methods=("POST",))
        with self.assertRaises(MethodNotAllowedError) as caught:
            self.receiver.receive(endpoint, "GET", {}, self.body)
        self.assertEqual(caught.exception.code, "METHOD_NOT_ALLOWED")

    def test_payload_too_large(self) -> None:
        endpoint = make_endpoint(max_payload_bytes=4)
        with self.assertRaises(PayloadTooLargeError) as caught:
            self.receiver.receive(endpoint, "POST", {}, b"12345")
        self.assertEqual(caught.exception.code, "PAYLOAD_TOO_LARGE")

    def test_disabled_endpoint(self) -> None:
        endpoint = make_endpoint(enabled=False)
        with self.assertRaises(EndpointDisabledError) as caught:
            self.receiver.receive(endpoint, "POST", {}, self.body)
        self.assertEqual(caught.exception.code, "ENDPOINT_DISABLED")


class WebhookPayloadAndIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.receiver = WebhookReceiver(clock=FixedClock(self.now))
        self.endpoint = make_endpoint()

    def signed_headers(self, body: bytes, **extra: str) -> dict[str, str]:
        headers = {SIGNATURE_HEADER: sign(self.endpoint.secret, body)}
        headers.update(extra)
        return headers

    def test_json_payload_with_charset_and_non_json_text_payload(self) -> None:
        json_body = b'{"nested":{"ok":true}}'
        json_event = self.receiver.receive(
            self.endpoint,
            "POST",
            self.signed_headers(json_body, **{"Content-Type": "application/json; charset=utf-8"}),
            json_body,
        )
        self.assertEqual(json_event.payload, {"nested": {"ok": True}})
        self.assertEqual(json_event.content_type, "application/json; charset=utf-8")

        text_body = "plain text body".encode("utf-8")
        text_event = self.receiver.receive(
            self.endpoint,
            "POST",
            self.signed_headers(text_body, **{"Content-Type": "text/plain"}),
            text_body,
        )
        self.assertEqual(text_event.payload, "plain text body")
        self.assertEqual(text_event.content_type, "text/plain")

    def test_invalid_json_payload_is_rejected(self) -> None:
        body = b"{not-json"
        with self.assertRaises(InvalidPayloadError) as caught:
            self.receiver.receive(
                self.endpoint,
                "POST",
                self.signed_headers(body, **{"Content-Type": "application/json"}),
                body,
            )
        self.assertEqual(caught.exception.code, "INVALID_PAYLOAD")

    def test_idempotency_key_prefers_header(self) -> None:
        body = b"same-body"
        event = self.receiver.receive(
            self.endpoint,
            "POST",
            self.signed_headers(body, **{IDEMPOTENCY_KEY_HEADER: "provider-key-123"}),
            body,
        )
        self.assertEqual(event.idempotency_key, "provider-key-123")

    def test_idempotency_key_falls_back_to_deterministic_hash(self) -> None:
        body = b"deterministic-body"
        headers = self.signed_headers(body)
        first = self.receiver.receive(self.endpoint, "POST", headers, body)
        second = self.receiver.receive(self.endpoint, "POST", headers, body)
        different_body = self.receiver.receive(
            self.endpoint,
            "POST",
            self.signed_headers(b"other-body"),
            b"other-body",
        )
        other_endpoint = make_endpoint(endpoint_id="other-hook")
        other_endpoint_event = self.receiver.receive(
            other_endpoint,
            "POST",
            {SIGNATURE_HEADER: sign(other_endpoint.secret, body)},
            body,
        )

        self.assertEqual(first.idempotency_key, second.idempotency_key)
        self.assertNotEqual(first.idempotency_key, different_body.idempotency_key)
        self.assertNotEqual(first.idempotency_key, other_endpoint_event.idempotency_key)
        self.assertTrue(first.idempotency_key.startswith("webhook:orders-hook:"))


if __name__ == "__main__":
    unittest.main()

"""Tests for webhook models, URL/SSRF validation, patterns, and headers."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from flowforge.webhooks import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    InvalidEventPatternError,
    InvalidHeaderError,
    InvalidWebhookUrlError,
    PayloadTooLargeError,
    WebhookEndpoint,
    WebhookEvent,
    WebhookRequest,
    WebhookValidationError,
)
from flowforge.webhooks._validation import validate_webhook_url

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_endpoint(**overrides: object) -> WebhookEndpoint:
    values: dict[str, object] = {
        "id": "ep-1",
        "tenant_id": "tenant-1",
        "url": "https://hooks.example.com/events",
        "event_patterns": ("workflow.*",),
        "secret_id": "secret-1",
    }
    values.update(overrides)
    return WebhookEndpoint(**values)  # type: ignore[arg-type]


class WebhookUrlValidationTests(unittest.TestCase):
    VALID = (
        "https://hooks.example.com/events",
        "http://hooks.example.com:8080/events?source=flowforge",
        "https://hooks.example.com/path%20with%20space",
        "https://8.8.8.8/hook",
        "http://93.184.216.34:80/hook",
        "https://[2606:4700:4700::1111]/hook",
        "https://sub.domain.example.co.uk/a/b/c",
    )
    INVALID = (
        ("", "empty"),
        ("ftp://example.com/hook", "unsupported_scheme"),
        ("file:///etc/passwd", "unsupported_scheme"),
        ("javascript:alert(1)", "unsupported_scheme"),
        ("example.com/hook", "unsupported_scheme"),
        ("//example.com/hook", "unsupported_scheme"),
        ("https://", "missing_host"),
        ("https:///path", "missing_host"),
        ("https://user@example.com/hook", "credentials_not_allowed"),
        ("https://user:pass@example.com/hook", "credentials_not_allowed"),
        ("https://:pass@example.com/hook", "credentials_not_allowed"),
        ("https://example.com/hook#fragment", "fragment_not_allowed"),
        ("https://example.com:0/hook", "invalid_host_or_port"),
        ("https://example.com:65536/hook", "invalid_host_or_port"),
        ("https://example.com:abc/hook", "invalid_host_or_port"),
        ("https://exa mple.com/hook", "invalid_characters"),
        (" https://example.com/hook", "invalid_characters"),
        ("https://example.com/hook\n", "invalid_characters"),
        ("https://example.com/\x00", "invalid_characters"),
        ("https://-example.com/hook", "invalid_host"),
        ("https://example-.com/hook", "invalid_host"),
        ("https://exa_mple.com/hook", "invalid_host"),
        ("https://example..com/hook", "invalid_host"),
        ("https://.example.com/hook", "invalid_host"),
        ("https://999.999.999.999/hook", "invalid_host"),
        ("https://2130706433/hook", "non_canonical_ip"),
        ("https://0x7f000001/hook", "non_canonical_ip"),
        ("https://127.0.0.1/hook", "private_or_loopback_host"),
        ("https://127.0.0.2/hook", "private_or_loopback_host"),
        ("https://10.0.0.1/hook", "private_or_loopback_host"),
        ("https://172.16.0.1/hook", "private_or_loopback_host"),
        ("https://192.168.1.10/hook", "private_or_loopback_host"),
        ("https://169.254.169.254/latest/meta-data", "private_or_loopback_host"),
        ("https://100.64.0.1/hook", "private_or_loopback_host"),
        ("https://0.0.0.0/hook", "private_or_loopback_host"),
        ("https://[::1]/hook", "private_or_loopback_host"),
        ("https://[fc00::1]/hook", "private_or_loopback_host"),
        ("https://[fe80::1]/hook", "private_or_loopback_host"),
        ("https://localhost/hook", "private_or_loopback_host"),
        ("https://LOCALHOST/hook", "private_or_loopback_host"),
        ("https://api.localhost/hook", "private_or_loopback_host"),
        ("https://printer.local/hook", "private_or_loopback_host"),
        ("https://metadata.google.internal/computeMetadata/v1", "private_or_loopback_host"),
        ("https://" + "a" * 2040 + ".com/hook", "too_long"),
        ("https://example.com/" + "x" * 2040, "too_long"),
    )

    def test_valid_urls_are_accepted(self) -> None:
        for url in self.VALID:
            with self.subTest(url=url):
                self.assertEqual(validate_webhook_url(url), url)

    def test_invalid_url_matrix(self) -> None:
        for url, reason in self.INVALID:
            with self.subTest(url=url, reason=reason):
                with self.assertRaises(InvalidWebhookUrlError) as caught:
                    validate_webhook_url(url)
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(caught.exception.code, "INVALID_WEBHOOK_URL")

    def test_non_string_url_is_rejected_without_leaking_values(self) -> None:
        for value in (None, 42, b"https://example.com", ["https://example.com"]):
            with self.subTest(value=value):
                with self.assertRaises(InvalidWebhookUrlError) as caught:
                    validate_webhook_url(value)
                self.assertEqual(caught.exception.reason, "not_a_string")

    def test_private_networks_can_be_enabled_explicitly(self) -> None:
        for url in (
            "http://127.0.0.1:8080/hook",
            "http://10.1.2.3/hook",
            "http://localhost:3000/hook",
            "http://[::1]/hook",
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    validate_webhook_url(url, allow_private_networks=True),
                    url,
                )

    def test_error_redacts_url_credentials(self) -> None:
        with self.assertRaises(InvalidWebhookUrlError) as caught:
            validate_webhook_url("ftp://alice:topsecret@example.com/hook")
        self.assertNotIn("topsecret", caught.exception.url)
        self.assertNotIn("topsecret", str(caught.exception))
        self.assertEqual(caught.exception.reason, "unsupported_scheme")


class EventPatternTests(unittest.TestCase):
    def test_wildcard_matching_matrix(self) -> None:
        cases = (
            ("workflow.*", "workflow.created", True),
            ("workflow.*", "workflow.deleted", True),
            ("workflow.*", "workflow.step.completed", True),
            ("workflow.*", "workflow", False),
            ("workflow.*", "run.created", False),
            ("workflow.*", "Workflow.created", False),
            ("workflow.created", "workflow.created", True),
            ("workflow.created", "workflow.created.v2", False),
            ("*", "workflow.created", True),
            ("*", "run.step.completed", True),
            ("*", "invalid", True),
            ("*.created", "workflow.created", True),
            ("*.created", "run.created", True),
            ("*.created", "run.created.v2", False),
            ("workflow.*.completed", "workflow.step.completed", True),
            ("workflow.*.completed", "workflow.a.b.completed", True),
            ("workflow.*.completed", "workflow.completed", False),
            ("workflow.cre*", "workflow.created", True),
            ("workflow.c*d", "workflow.created", True),
            ("workflow.c*d", "workflow.crex", False),
            ("a.*.*", "a.b.c", True),
            ("*.step.*", "run.step.completed", True),
            ("*.step.*", "run.step", False),
        )
        for pattern, event_type, expected in cases:
            with self.subTest(pattern=pattern, event_type=event_type):
                self.assertEqual(make_endpoint(event_patterns=(pattern,)).matches(event_type), expected)

    def test_disabled_or_wrong_tenant_never_matches(self) -> None:
        endpoint = make_endpoint(enabled=False)
        self.assertFalse(endpoint.matches("workflow.created"))
        endpoint = make_endpoint()
        self.assertTrue(endpoint.matches("workflow.created", tenant_id="tenant-1"))
        self.assertFalse(endpoint.matches("workflow.created", tenant_id="tenant-2"))

    def test_invalid_patterns_are_rejected(self) -> None:
        for pattern in (
            "",
            ".workflow",
            "workflow.",
            "workflow..created",
            "Workflow.created",
            "workflow.Created",
            "workflow/created",
            "workflow.**",
            "*.",
            "1workflow.created",
            "workflow.1created",
            "workflow.created ",
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaises(InvalidEventPatternError):
                    make_endpoint(event_patterns=(pattern,))

    def test_invalid_event_types_are_rejected(self) -> None:
        for event_type in ("", "workflow.*", "*", "Workflow.created", "workflow..created", "workflow.created."):
            with self.subTest(event_type=event_type):
                with self.assertRaises(InvalidEventPatternError):
                    WebhookEvent("ev-1", event_type, "tenant-1")

    def test_duplicate_patterns_are_removed_and_immutable(self) -> None:
        endpoint = make_endpoint(event_patterns=["workflow.*", "workflow.*", "*"])
        self.assertEqual(endpoint.event_patterns, ("workflow.*", "*"))
        self.assertIsInstance(endpoint.event_patterns, tuple)


class WebhookEndpointTests(unittest.TestCase):
    def test_frozen_and_defaults(self) -> None:
        endpoint = make_endpoint(created_at=NOW)
        self.assertEqual(endpoint.timeout_seconds, 10.0)
        self.assertEqual(endpoint.max_attempts, 5)
        self.assertTrue(endpoint.enabled)
        with self.assertRaises(FrozenInstanceError):
            endpoint.enabled = False  # type: ignore[misc]

    def test_repr_and_to_dict_expose_only_secret_id(self) -> None:
        endpoint = make_endpoint(created_at=NOW)
        rendered = repr(endpoint)
        self.assertIn("secret-1", rendered)
        self.assertNotIn("super-secret-value", rendered)
        data = endpoint.to_dict()
        self.assertEqual(data["secret_id"], "secret-1")
        self.assertNotIn("secret", {key for key in data if key != "secret_id"})
        self.assertEqual(endpoint.to_dict()["created_at"], NOW.isoformat())

    def test_validates_core_fields(self) -> None:
        bad_fields = (
            {"id": ""},
            {"id": "bad id"},
            {"id": "x" * 129},
            {"tenant_id": ""},
            {"tenant_id": "tenant id"},
            {"secret_id": ""},
            {"secret_id": "bad secret"},
            {"enabled": "yes"},
            {"timeout_seconds": 0},
            {"timeout_seconds": -1},
            {"timeout_seconds": True},
            {"timeout_seconds": 301},
            {"timeout_seconds": float("nan")},
            {"max_attempts": 0},
            {"max_attempts": 21},
            {"max_attempts": True},
            {"event_patterns": ()},
            {"event_patterns": "workflow.*"},
            {"created_at": "2027-01-01T00:00:00Z"},
            {"previous_secret_id": "secret-1"},
        )
        for overrides in bad_fields:
            with self.subTest(overrides=overrides):
                with self.assertRaises(WebhookValidationError):
                    make_endpoint(**overrides)

    def test_accepts_naive_datetime_as_utc(self) -> None:
        endpoint = make_endpoint(created_at=datetime(2027, 1, 1, 12, 0))
        self.assertEqual(endpoint.created_at.tzinfo, timezone.utc)

    def test_custom_header_validation_matrix(self) -> None:
        endpoint = make_endpoint(headers={"X-Custom": "value", "Authorization": "Bearer token"})
        self.assertEqual(endpoint.headers["X-Custom"], "value")
        self.assertEqual(endpoint.custom_headers["Authorization"], "Bearer token")
        invalid_headers = (
            {"": "value"},
            {"Bad Header": "value"},
            {"X-Custom": 123},
            {"X-Custom": "line\nbreak"},
            {"X-Custom": "bad\x00value"},
            {"X-Custom": "x" * 2049},
            {"Host": "example.com"},
            {"Content-Length": "10"},
            {"Content-Type": "text/plain"},
            {"Connection": "close"},
            {"Proxy-Authorization": "Basic abc"},
            {"Transfer-Encoding": "chunked"},
            {"Upgrade": "websocket"},
            {"X-FlowForge-Signature": "forged"},
            {"x-flowforge-event": "forged"},
            {"X-Dup": "a", "x-dup": "b"},
            {"A": "1", "B": "2", "C": "3", "D": "4", "E": "5", "F": "6", "G": "7", "H": "8", "I": "9", "J": "10", "K": "11", "L": "12", "M": "13", "N": "14", "O": "15", "P": "16", "Q": "17", "R": "18", "S": "19", "T": "20", "U": "21", "V": "22", "W": "23", "X": "24", "Y": "25", "Z": "26", "AA": "27", "AB": "28", "AC": "29", "AD": "30", "AE": "31", "AF": "32", "AG": "33"},
        )
        for headers in invalid_headers:
            with self.subTest(headers=headers):
                with self.assertRaises(InvalidHeaderError):
                    make_endpoint(headers=headers)
        with self.assertRaises(InvalidHeaderError):
            make_endpoint(headers=["not", "mapping"])

    def test_endpoint_dict_round_trip_and_unknown_fields(self) -> None:
        endpoint = make_endpoint(created_at=NOW, headers={"X-Custom": "value"})
        restored = WebhookEndpoint.from_dict(endpoint.to_dict())
        self.assertEqual(restored, endpoint)
        data = endpoint.to_dict()
        data["unexpected"] = True
        with self.assertRaises(WebhookValidationError):
            WebhookEndpoint.from_dict(data)
        data = endpoint.to_dict()
        data["created_at"] = 42
        with self.assertRaises(WebhookValidationError):
            WebhookEndpoint.from_dict(data)
        data = endpoint.to_dict()
        data["event_patterns"] = "workflow.*"
        with self.assertRaises(WebhookValidationError):
            WebhookEndpoint.from_dict(data)


class WebhookEventTests(unittest.TestCase):
    def test_payload_is_copied_and_deeply_immutable(self) -> None:
        source = {"nested": {"x": 1}, "items": [1, 2]}
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", source, NOW)
        source["nested"]["x"] = 99
        self.assertEqual(event.payload["nested"]["x"], 1)
        with self.assertRaises(TypeError):
            event.payload["x"] = 1  # type: ignore[index]

    def test_canonical_body_sorts_keys_and_is_compact(self) -> None:
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"b": 1, "a": 2}, NOW)
        body = event.to_canonical_body().decode("utf-8")
        self.assertEqual(
            body,
            '{"id":"ev-1","idempotency_key":null,"occurred_at":"2027-01-01T12:00:00+00:00","payload":{"a":2,"b":1},"tenant_id":"tenant-1","type":"workflow.created"}',
        )

    def test_payload_validation_rejects_bad_types_cycles_and_nan(self) -> None:
        payloads = (
            None,
            [],
            "text",
            {1: "non-string-key"},
            {"bad": object()},
            {"bad": float("inf")},
            {"bad": float("nan")},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(WebhookValidationError):
                    WebhookEvent("ev-1", "workflow.created", "tenant-1", payload)  # type: ignore[arg-type]
        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        with self.assertRaises(WebhookValidationError):
            WebhookEvent("ev-1", "workflow.created", "tenant-1", cyclic)

    def test_payload_size_and_depth_limits(self) -> None:
        with self.assertRaises(PayloadTooLargeError):
            WebhookEvent("ev-1", "workflow.created", "tenant-1", {"data": "x" * (1024 * 1024 + 10)})
        nested: dict[str, object] = {"leaf": 1}
        for _ in range(40):
            nested = {"next": nested}
        with self.assertRaises(WebhookValidationError):
            WebhookEvent("ev-1", "workflow.created", "tenant-1", nested)

    def test_idempotency_key_validation(self) -> None:
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", {}, NOW, "idem-1")
        self.assertEqual(event.idempotency_key, "idem-1")
        for key in ("", "x" * 257, "bad\nkey", 123):
            with self.subTest(key=key):
                with self.assertRaises(WebhookValidationError):
                    WebhookEvent("ev-1", "workflow.created", "tenant-1", {}, NOW, key)  # type: ignore[arg-type]

    def test_event_dict_round_trip_and_unknown_fields(self) -> None:
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"a": 1}, NOW)
        self.assertEqual(WebhookEvent.from_dict(event.to_dict()), event)
        raw = event.to_dict()
        raw["unknown"] = 1
        with self.assertRaises(WebhookValidationError):
            WebhookEvent.from_dict(raw)
        raw = event.to_dict()
        raw["occurred_at"] = "not-a-date"
        with self.assertRaises(WebhookValidationError):
            WebhookEvent.from_dict(raw)


class DeliveryModelTests(unittest.TestCase):
    def test_attempt_validation_and_excerpt_truncation(self) -> None:
        attempt = DeliveryAttempt(1, NOW, NOW + timedelta(seconds=1), 500, "boom", "x" * 1000)
        self.assertEqual(len(attempt.response_excerpt), 512)
        self.assertFalse(attempt.succeeded)
        self.assertTrue(DeliveryAttempt(1, NOW, NOW, 204, None, "").succeeded)
        self.assertFalse(DeliveryAttempt(1, NOW, NOW, 199, None, "").succeeded)
        for kwargs in (
            {"number": 0},
            {"number": True},
            {"started_at": "bad"},
            {"finished_at": NOW - timedelta(seconds=1)},
            {"status_code": 99},
            {"status_code": 600},
            {"status_code": True},
        ):
            values: dict[str, object] = {
                "number": 1,
                "started_at": NOW,
                "finished_at": NOW,
                "status_code": 200,
            }
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    DeliveryAttempt(**values)  # type: ignore[arg-type]

    def test_attempt_round_trip(self) -> None:
        attempt = DeliveryAttempt(1, NOW, NOW + timedelta(seconds=2), 503, "unavailable", "busy")
        self.assertEqual(DeliveryAttempt.from_dict(attempt.to_dict()), attempt)
        raw = attempt.to_dict()
        raw["extra"] = 1
        with self.assertRaises(WebhookValidationError):
            DeliveryAttempt.from_dict(raw)

    def test_delivery_defaults_and_attempt_sequence_validation(self) -> None:
        delivery = Delivery("del-1", "ep-1", "ev-1", created_at=NOW)
        self.assertEqual(delivery.status, DeliveryStatus.PENDING)
        self.assertEqual(delivery.attempts, ())
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIsNone(delivery.last_attempt)
        self.assertFalse(delivery.terminal)
        attempt = DeliveryAttempt(1, NOW, NOW, 200)
        delivered = Delivery("del-1", "ep-1", "ev-1", DeliveryStatus.DELIVERED, (attempt,), None, NOW)
        self.assertTrue(delivered.terminal)
        self.assertEqual(delivered.last_attempt, attempt)
        with self.assertRaises(WebhookValidationError):
            Delivery("del-1", "ep-1", "ev-1", attempts=(DeliveryAttempt(2, NOW, NOW, 200),))
        with self.assertRaises(WebhookValidationError):
            Delivery("del-1", "ep-1", "ev-1", status="unknown")

    def test_delivery_round_trip_and_invalid_shapes(self) -> None:
        delivery = Delivery(
            "del-1",
            "ep-1",
            "ev-1",
            DeliveryStatus.FAILED,
            (DeliveryAttempt(1, NOW, NOW, 404, "HTTP 404", "missing"),),
            None,
            NOW,
        )
        self.assertEqual(Delivery.from_dict(delivery.to_dict()), delivery)
        raw = delivery.to_dict()
        raw["attempts"] = "not-a-list"
        with self.assertRaises(WebhookValidationError):
            Delivery.from_dict(raw)

    def test_request_and_response_validation(self) -> None:
        request = WebhookRequest(
            "https://example.com/hook",
            {"Content-Type": "application/json"},
            b"{}",
            10.0,
            "ep-1",
            "ev-1",
            "del-1",
            1,
        )
        self.assertEqual(request.header("content-type"), "application/json")
        self.assertEqual(request.method, "POST")
        for kwargs in (
            {"method": "GET"},
            {"attempt_number": 0},
            {"timeout_seconds": 0},
            {"body": "text"},
        ):
            values = {
                "url": "https://example.com/hook",
                "headers": {},
                "body": b"{}",
                "timeout_seconds": 10.0,
                "endpoint_id": "ep-1",
                "event_id": "ev-1",
                "delivery_id": "del-1",
                "attempt_number": 1,
            }
            values.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    WebhookRequest(**values)


if __name__ == "__main__":
    unittest.main()

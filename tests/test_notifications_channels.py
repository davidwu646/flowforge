from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from email.message import EmailMessage

from flowforge.notifications import (
    HMAC_SIGNATURE_HEADER,
    Channel,
    DeliveryResult,
    EmailChannel,
    InMemoryChannel,
    Notification,
    Priority,
    SlackChannel,
    WebhookChannel,
)


class NotificationModelTests(unittest.TestCase):
    def test_defaults_generate_id_and_timestamps(self):
        before = datetime.now(timezone.utc)
        notification = Notification()
        after = datetime.now(timezone.utc)
        self.assertTrue(notification.id)
        self.assertIsInstance(notification.created_at, datetime)
        self.assertIsNotNone(notification.created_at.tzinfo)
        self.assertGreaterEqual(notification.created_at, before)
        self.assertLessEqual(notification.created_at, after)
        self.assertEqual(notification.channel, "")
        self.assertEqual(notification.recipient, "")
        self.assertEqual(notification.metadata, {})

    def test_accepts_explicit_fields(self):
        created = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        notification = Notification(
            id="n-1",
            channel="email",
            recipient="a@example.com",
            subject="Subject",
            body="Body",
            priority="high",
            metadata={"run_id": "r1"},
            created_at=created,
        )
        self.assertEqual(notification.id, "n-1")
        self.assertEqual(notification.channel, "email")
        self.assertEqual(notification.recipient, "a@example.com")
        self.assertEqual(notification.subject, "Subject")
        self.assertEqual(notification.body, "Body")
        self.assertIs(notification.priority, Priority.HIGH)
        self.assertEqual(notification.metadata, {"run_id": "r1"})
        self.assertEqual(notification.created_at, created)

    def test_priority_values(self):
        self.assertEqual([item.value for item in Priority], ["low", "normal", "high", "urgent"])

    def test_priority_coerces_case_and_whitespace(self):
        self.assertIs(Priority.coerce("  URGENT "), Priority.URGENT)
        self.assertIs(Priority.coerce("Medium"), Priority.NORMAL)

    def test_priority_aliases(self):
        self.assertIs(Priority.coerce("critical"), Priority.URGENT)
        self.assertIs(Priority.coerce("lowest"), Priority.LOW)

    def test_invalid_priority_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "unknown priority"):
            Notification(priority="impossible")

    def test_non_string_priority_raises_type_error(self):
        with self.assertRaisesRegex(TypeError, "Priority or string"):
            Notification(priority=3)

    def test_bypass_priority_property(self):
        self.assertFalse(Priority.LOW.bypasses_quiet_hours)
        self.assertFalse(Priority.NORMAL.bypasses_quiet_hours)
        self.assertTrue(Priority.HIGH.bypasses_quiet_hours)
        self.assertTrue(Priority.URGENT.bypasses_quiet_hours)

    def test_empty_id_is_replaced(self):
        first = Notification(id="")
        second = Notification(id="")
        self.assertTrue(first.id)
        self.assertNotEqual(first.id, second.id)

    def test_metadata_copy_is_made(self):
        source = {"a": 1}
        notification = Notification(metadata=source)
        source["b"] = 2
        self.assertEqual(notification.metadata, {"a": 1})

    def test_none_metadata_becomes_empty_dict(self):
        notification = Notification(metadata=None)
        self.assertEqual(notification.metadata, {})

    def test_to_payload_serializes_public_fields(self):
        created = datetime(2025, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
        notification = Notification(
            id="id-1",
            channel="webhook",
            recipient="user",
            subject="Sub",
            body="Body",
            priority=Priority.LOW,
            metadata={"x": 1},
            created_at=created,
        )
        self.assertEqual(
            notification.to_payload(),
            {
                "id": "id-1",
                "channel": "webhook",
                "recipient": "user",
                "subject": "Sub",
                "body": "Body",
                "priority": "low",
                "metadata": {"x": 1},
                "created_at": "2025-02-03T04:05:06+00:00",
            },
        )


class DeliveryResultTests(unittest.TestCase):
    def test_delivered_factory_populates_fields(self):
        notification = Notification(id="n-1", recipient="user")
        result = DeliveryResult.delivered(
            notification,
            "email",
            message_id="m-1",
            metadata={"queued": True},
        )
        self.assertTrue(result.success)
        self.assertTrue(result.ok)
        self.assertEqual(result.channel, "email")
        self.assertEqual(result.recipient, "user")
        self.assertEqual(result.notification_id, "n-1")
        self.assertEqual(result.message_id, "m-1")
        self.assertEqual(result.metadata, {"queued": True})
        self.assertIsNotNone(result.delivered_at)

    def test_delivered_factory_accepts_explicit_timestamp(self):
        timestamp = datetime(2025, 1, 1, tzinfo=timezone.utc)
        result = DeliveryResult.delivered(
            Notification(id="n-1"),
            "email",
            delivered_at=timestamp,
        )
        self.assertEqual(result.delivered_at, timestamp)

    def test_failed_factory_populates_error(self):
        notification = Notification(id="n-2", recipient="user")
        result = DeliveryResult.failed(
            notification,
            "sms",
            "gateway down",
            retryable=True,
            metadata={"attempt": 1},
        )
        self.assertFalse(result.success)
        self.assertFalse(result.ok)
        self.assertEqual(result.channel, "sms")
        self.assertEqual(result.recipient, "user")
        self.assertEqual(result.notification_id, "n-2")
        self.assertEqual(result.error, "gateway down")
        self.assertTrue(result.retryable)
        self.assertEqual(result.metadata, {"attempt": 1})
        self.assertIsNotNone(result.delivered_at)

    def test_failed_factory_defaults(self):
        result = DeliveryResult.failed(Notification(id="n-3"), "sms", "bad")
        self.assertFalse(result.retryable)
        self.assertEqual(result.metadata, {})
        self.assertIsNone(result.message_id)

    def test_delivery_result_is_frozen(self):
        result = DeliveryResult(success=True)
        with self.assertRaises(FrozenInstanceError):
            result.success = False

    def test_channel_protocol_accepts_in_memory_channel(self):
        self.assertIsInstance(InMemoryChannel(), Channel)


class WebhookChannelTests(unittest.TestCase):
    def make_notification(self):
        return Notification(
            id="n-1",
            channel="webhook",
            recipient="endpoint",
            subject="Alert",
            body="Run failed",
            priority=Priority.HIGH,
            metadata={"run": "r1"},
            created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        )

    def test_initialization_and_channel_alias(self):
        channel = WebhookChannel("ops", "https://example.test/hook", lambda *_: None)
        self.assertEqual(channel.name, "ops")
        self.assertEqual(channel.channel, "ops")
        self.assertEqual(channel.url, "https://example.test/hook")
        self.assertIsNone(channel.secret)
        self.assertEqual(channel.signature_header, HMAC_SIGNATURE_HEADER)

    def test_rejects_empty_name(self):
        with self.assertRaisesRegex(ValueError, "channel name"):
            WebhookChannel("", "https://example.test", lambda *_: None)

    def test_rejects_empty_url(self):
        with self.assertRaisesRegex(ValueError, "webhook url"):
            WebhookChannel("ops", "", lambda *_: None)

    def test_rejects_non_callable_poster(self):
        with self.assertRaisesRegex(TypeError, "poster"):
            WebhookChannel("ops", "https://example.test", object())

    def test_build_payload_matches_notification(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None)
        payload = channel.build_payload(self.make_notification())
        self.assertEqual(payload["id"], "n-1")
        self.assertEqual(payload["subject"], "Alert")
        self.assertEqual(payload["priority"], "high")

    def test_serialize_payload_is_compact_sorted_utf8(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None)
        encoded = channel.serialize_payload({"z": 1, "a": "你好"})
        self.assertEqual(encoded, '{"a":"你好","z":1}'.encode("utf-8"))

    def test_sign_without_secret_returns_empty(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None)
        self.assertEqual(channel.sign(b"payload"), "")

    def test_sign_uses_hmac_sha256(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None, secret="secret")
        body = b'{"a":1}'
        expected = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertEqual(channel.sign(body), f"sha256={expected}")

    def test_build_headers_without_secret(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None)
        self.assertEqual(channel.build_headers({"a": 1}), {"Content-Type": "application/json"})

    def test_build_headers_with_secret_signs_serialized_payload(self):
        channel = WebhookChannel(
            "ops",
            "https://example.test",
            lambda *_: None,
            secret="secret",
            signature_header="X-Custom-Signature",
        )
        payload = {"b": 2, "a": 1}
        headers = channel.build_headers(payload)
        expected = channel.sign(b'{"a":1,"b":2}')
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["X-Custom-Signature"], expected)
        self.assertNotIn(HMAC_SIGNATURE_HEADER, headers)

    def test_send_passes_url_payload_and_headers(self):
        calls = []

        def poster(url, payload, headers):
            calls.append((url, payload, headers))
            return {"status_code": 200, "message_id": "hook-1"}

        channel = WebhookChannel("ops", "https://example.test/hook", poster, secret="key")
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "hook-1")
        self.assertEqual(result.channel, "ops")
        self.assertEqual(calls[0][0], "https://example.test/hook")
        self.assertEqual(calls[0][1]["id"], "n-1")
        self.assertIn(HMAC_SIGNATURE_HEADER, calls[0][2])

    def test_send_accepts_mapping_success_status(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"status": 201})
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.metadata["status"], 201)

    def test_send_accepts_string_status(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"status_code": "204"})
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.metadata["status"], 204)

    def test_send_accepts_boolean_success(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: True)
        self.assertTrue(channel.send(self.make_notification()).success)

    def test_send_boolean_false_is_failure(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: False)
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertIn("False", result.error)

    def test_send_none_means_success(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: None)
        self.assertTrue(channel.send(self.make_notification()).success)

    def test_send_returns_supplied_delivery_result(self):
        expected = DeliveryResult(success=True, channel="ops", message_id="explicit")
        channel = WebhookChannel("ops", "https://example.test", lambda *_: expected)
        self.assertIs(channel.send(self.make_notification()), expected)

    def test_send_fills_channel_on_unscoped_delivery_result(self):
        supplied = DeliveryResult(success=False, error="nope")
        channel = WebhookChannel("ops", "https://example.test", lambda *_: supplied)
        result = channel.send(self.make_notification())
        self.assertEqual(result.channel, "ops")
        self.assertEqual(result.notification_id, "n-1")
        self.assertEqual(result.error, "nope")

    def test_send_http_500_is_retryable(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"status_code": 500})
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)
        self.assertEqual(result.error, "HTTP 500")

    def test_send_http_429_is_retryable(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"status_code": 429})
        self.assertTrue(channel.send(self.make_notification()).retryable)

    def test_send_http_400_is_not_retryable(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"status_code": 400})
        self.assertFalse(channel.send(self.make_notification()).retryable)

    def test_send_exception_is_retryable(self):
        def poster(*_):
            raise TimeoutError("timed out")

        channel = WebhookChannel("ops", "https://example.test", poster)
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)
        self.assertIn("TimeoutError: timed out", result.error)

    def test_send_response_object(self):
        class Response:
            status_code = 202
            message_id = "m-9"
            metadata = {"region": "eu"}

        channel = WebhookChannel("ops", "https://example.test", lambda *_: Response())
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "m-9")
        self.assertEqual(result.metadata, {"status": 202, "region": "eu"})

    def test_mapping_explicit_failure(self):
        channel = WebhookChannel(
            "ops",
            "https://example.test",
            lambda *_: {"success": False, "error": "rejected"},
        )
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertEqual(result.error, "rejected")

    def test_mapping_ok_false_without_error_gets_default(self):
        channel = WebhookChannel("ops", "https://example.test", lambda *_: {"ok": False})
        result = channel.send(self.make_notification())
        self.assertEqual(result.error, "sender reported failure")

    def test_mapping_metadata_is_preserved(self):
        channel = WebhookChannel(
            "ops",
            "https://example.test",
            lambda *_: {"status": 200, "metadata": {"trace_id": "t1"}},
        )
        self.assertEqual(
            channel.send(self.make_notification()).metadata,
            {"status": 200, "trace_id": "t1"},
        )


class SlackChannelTests(unittest.TestCase):
    def make_notification(self, subject="Deploy done", body="Version 1.2"):
        return Notification(
            id="n-slack",
            recipient="#ops",
            subject=subject,
            body=body,
        )

    def test_inherits_webhook_configuration(self):
        channel = SlackChannel("slack", "https://slack.test", lambda *_: None, secret="s")
        self.assertIsInstance(channel, WebhookChannel)
        self.assertEqual(channel.name, "slack")
        self.assertEqual(channel.secret, "s")

    def test_payload_contains_text_blocks_header_and_section(self):
        channel = SlackChannel("slack", "https://slack.test", lambda *_: None)
        payload = channel.build_payload(self.make_notification())
        self.assertEqual(payload["text"], "Deploy done")
        self.assertEqual(payload["blocks"][0]["type"], "header")
        self.assertEqual(payload["blocks"][0]["text"]["text"], "Deploy done")
        self.assertEqual(payload["blocks"][1]["type"], "section")
        self.assertEqual(payload["blocks"][1]["text"]["text"], "Version 1.2")

    def test_payload_truncates_header_to_150_characters(self):
        channel = SlackChannel("slack", "https://slack.test", lambda *_: None)
        payload = channel.build_payload(self.make_notification(subject="x" * 200))
        self.assertEqual(len(payload["blocks"][0]["text"]["text"]), 150)

    def test_payload_without_subject_uses_body_as_fallback(self):
        channel = SlackChannel("slack", "https://slack.test", lambda *_: None)
        payload = channel.build_payload(self.make_notification(subject="", body="Only body"))
        self.assertEqual(payload["text"], "Only body")
        self.assertEqual(len(payload["blocks"]), 1)
        self.assertEqual(payload["blocks"][0]["type"], "section")
        self.assertEqual(payload["blocks"][0]["text"]["text"], "Only body")

    def test_section_falls_back_to_subject_when_body_empty(self):
        channel = SlackChannel("slack", "https://slack.test", lambda *_: None)
        payload = channel.build_payload(self.make_notification(subject="Only subject", body=""))
        self.assertEqual(payload["blocks"][1]["text"]["text"], "Only subject")

    def test_signed_slack_request(self):
        captured = {}

        def poster(url, payload, headers):
            captured.update(url=url, payload=payload, headers=headers)
            return {"ok": True, "ts": "123.456"}

        channel = SlackChannel("slack", "https://slack.test", poster, secret="sign")
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "123.456")
        self.assertIn(HMAC_SIGNATURE_HEADER, captured["headers"])
        self.assertEqual(captured["payload"]["blocks"][0]["type"], "header")

    def test_slack_ok_false_fails(self):
        channel = SlackChannel(
            "slack",
            "https://slack.test",
            lambda *_: {"ok": False, "error": "channel_not_found"},
        )
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertEqual(result.error, "channel_not_found")

    def test_slack_exception_fails_retryably(self):
        def poster(*_):
            raise OSError("network")

        channel = SlackChannel("slack", "https://slack.test", poster)
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)


class EmailChannelTests(unittest.TestCase):
    def make_notification(self):
        return Notification(
            recipient="to@example.com",
            subject="Hello",
            body="Line one\nLine two",
        )

    def test_initialization_and_alias(self):
        channel = EmailChannel(lambda message: None, "mail", "from@example.com")
        self.assertEqual(channel.name, "mail")
        self.assertEqual(channel.channel, "mail")
        self.assertEqual(channel.from_address, "from@example.com")

    def test_default_name_and_from_address(self):
        channel = EmailChannel(lambda message: None)
        self.assertEqual(channel.name, "email")
        self.assertIsNone(channel.from_address)

    def test_accepts_legacy_name_first_argument_order(self):
        sender = lambda message: None
        channel = EmailChannel("mail", sender)
        self.assertEqual(channel.name, "mail")
        self.assertIs(channel.sender, sender)

    def test_rejects_missing_callable_sender(self):
        with self.assertRaisesRegex(TypeError, "callable smtp sender"):
            EmailChannel("not-callable")

    def test_build_message_creates_text_email(self):
        channel = EmailChannel(lambda message: None, from_address="from@example.com")
        message = channel.build_message(self.make_notification())
        self.assertIsInstance(message, EmailMessage)
        self.assertEqual(message["To"], "to@example.com")
        self.assertEqual(message["From"], "from@example.com")
        self.assertEqual(message["Subject"], "Hello")
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertIn("Line one", message.get_content())

    def test_build_message_omits_empty_from_header(self):
        channel = EmailChannel(lambda message: None)
        message = channel.build_message(self.make_notification())
        self.assertNotIn("From", message)

    def test_send_passes_email_message_to_sender(self):
        captured = []

        def sender(message):
            captured.append(message)
            return {"status_code": 250, "message_id": "smtp-1"}

        channel = EmailChannel(sender, "mail")
        result = channel.send(self.make_notification())
        self.assertTrue(result.success)
        self.assertEqual(result.channel, "mail")
        self.assertEqual(result.message_id, "smtp-1")
        self.assertEqual(captured[0]["To"], "to@example.com")

    def test_send_sender_false_is_failure(self):
        channel = EmailChannel(lambda message: False)
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertIn("False", result.error)

    def test_send_exception_is_retryable(self):
        def sender(message):
            raise ConnectionError("smtp down")

        channel = EmailChannel(sender)
        result = channel.send(self.make_notification())
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)
        self.assertIn("ConnectionError: smtp down", result.error)

    def test_send_accepts_delivery_result(self):
        expected = DeliveryResult(success=True, channel="email", message_id="explicit")
        channel = EmailChannel(lambda message: expected)
        self.assertIs(channel.send(self.make_notification()), expected)

    def test_send_accepts_response_object(self):
        class Response:
            status_code = 250

        channel = EmailChannel(lambda message: Response())
        self.assertTrue(channel.send(self.make_notification()).success)


class InMemoryChannelTests(unittest.TestCase):
    def test_default_initialization(self):
        channel = InMemoryChannel()
        self.assertEqual(channel.name, "memory")
        self.assertEqual(channel.channel, "memory")
        self.assertEqual(channel.sent, [])
        self.assertEqual(channel.messages, [])
        self.assertEqual(channel.deliveries, [])

    def test_rejects_empty_name(self):
        with self.assertRaisesRegex(ValueError, "channel name"):
            InMemoryChannel("")

    def test_send_records_notification_and_delivery(self):
        channel = InMemoryChannel("fake")
        notification = Notification(id="n-1", recipient="user")
        result = channel.send(notification)
        self.assertTrue(result.success)
        self.assertEqual(result.channel, "fake")
        self.assertEqual(result.message_id, "fake-1")
        self.assertEqual(channel.sent, [notification])
        self.assertEqual(channel.deliveries, [result])

    def test_message_ids_increment(self):
        channel = InMemoryChannel("fake")
        first = channel.send(Notification(id="1"))
        second = channel.send(Notification(id="2"))
        self.assertEqual(first.message_id, "fake-1")
        self.assertEqual(second.message_id, "fake-2")
        self.assertEqual(len(channel.messages), 2)

    def test_clear_removes_history(self):
        channel = InMemoryChannel("fake")
        channel.send(Notification())
        channel.clear()
        self.assertEqual(channel.sent, [])
        self.assertEqual(channel.deliveries, [])

    def test_send_returns_delivery_result(self):
        result = InMemoryChannel("fake").send(Notification(id="n-1"))
        self.assertIsInstance(result, DeliveryResult)
        self.assertEqual(result.notification_id, "n-1")


if __name__ == "__main__":
    unittest.main()

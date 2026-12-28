"""Standard-library tests for webhook and chat notification nodes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import unittest
import urllib.error
import urllib.parse
from typing import Any, Mapping

from flowforge import (
    ExecutionContext,
    HandlerRegistry,
    HttpNetworkError,
    HttpStatusError,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    UnsafeUrlError,
    WorkflowDefinition,
)
from flowforge.nodes.notify import (
    SIGNATURE_HEADER,
    ChatWebhookNode,
    SlackNotifyNode,
    WebhookNotifyNode,
    register_handlers,
)


def make_context(
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
    node_outputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="node", type="action", config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        node_outputs=node_outputs or {},
        idempotency_key="test-flow:run-1:node",
    )


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        body: bytes = b'{"accepted": true}',
    ) -> None:
        self.status = status
        self.headers = dict(headers or {"Content-Type": "application/json"})
        self._body = body
        self.closed = False

    def read(self, limit: int = -1) -> bytes:
        if limit is None or limit < 0:
            chunk = self._body
            self._body = b""
            return chunk
        chunk = self._body[:limit]
        self._body = self._body[limit:]
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self, response: FakeResponse | None = None, error: BaseException | None = None) -> None:
        self.response = response if response is not None else FakeResponse()
        self.error = error
        self.calls: list[tuple[Any, float]] = []

    def __call__(self, request: Any, timeout: float) -> FakeResponse:
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response


def request_headers(request: Any) -> dict[str, str]:
    return {key.lower(): value for key, value in request.header_items()}


def request_json(request: Any) -> Any:
    return json.loads(request.data.decode("utf-8"))


class NotifyNodeTests(unittest.TestCase):
    def test_webhook_notify_posts_json_and_parses_response(self) -> None:
        response = FakeResponse(status=202, body=b'{"accepted": true}')
        transport = FakeTransport(response)
        result = WebhookNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events/42",
                    "payload": {"event": "created", "count": 2},
                    "headers": {"X-Trace": "trace-1"},
                    "timeout": 3.5,
                }
            )
        )

        self.assertEqual(len(transport.calls), 1)
        request, timeout = transport.calls[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://hooks.example.com/events/42")
        self.assertEqual(request_json(request), {"event": "created", "count": 2})
        headers = request_headers(request)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["x-trace"], "trace-1")
        self.assertEqual(timeout, 3.5)
        self.assertEqual(
            result,
            {
                "ok": True,
                "status": 202,
                "headers": {"content-type": "application/json"},
                "body": {"accepted": True},
                "content_type": "application/json",
            },
        )
        self.assertTrue(response.closed)

    def test_webhook_notify_renders_templates_and_defaults(self) -> None:
        transport = FakeTransport()
        WebhookNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events",
                    "payload": {
                        "message": "Hello {{ inputs.user }} (#{{ inputs.count }})",
                        "count": "{{ inputs.count }}",
                        "fallback": "{{ missing.value ?? 'fallback' }}",
                    },
                },
                inputs={"user": "Ada", "count": 3},
            )
        )

        self.assertEqual(
            request_json(transport.calls[0][0]),
            {"message": "Hello Ada (#3)", "count": 3, "fallback": "fallback"},
        )

    def test_webhook_notify_signs_exact_body_with_custom_hmac_header(self) -> None:
        transport = FakeTransport()
        secret = "webhook-signing-secret"
        WebhookNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events",
                    "payload": {"event": "updated", "id": 7},
                    "hmac_secret": secret,
                    "hmac_header": "X-Flow-Signature",
                    "headers": {"X-Flow-Signature": "stale", "X-Trace": "trace-1"},
                }
            )
        )

        request = transport.calls[0][0]
        headers = request_headers(request)
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), request.data, hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-flow-signature"], expected)
        self.assertEqual(headers["x-trace"], "trace-1")
        self.assertNotIn(SIGNATURE_HEADER.lower(), headers)

    def test_webhook_notify_supports_json_body_alias_and_rejects_ambiguous_payload(self) -> None:
        transport = FakeTransport()
        WebhookNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events",
                    "json_body": {"ok": True},
                }
            )
        )
        self.assertEqual(request_json(transport.calls[0][0]), {"ok": True})

        with self.assertRaises(NodeConfigError) as caught:
            WebhookNotifyNode(transport=FakeTransport())(
                make_context(
                    {
                        "kind": "webhook_notify",
                        "url": "https://hooks.example.com/events",
                        "payload": {"a": 1},
                        "json_body": {"b": 2},
                    }
                )
            )
        self.assertEqual(caught.exception.details["field"], "payload/json_body/json")

    def test_webhook_notify_rejects_ssrf_urls_and_redacts_error_details(self) -> None:
        cases = [
            ("https://127.0.0.1/private", UnsafeUrlError),
            ("http://localhost/internal", UnsafeUrlError),
            ("file:///etc/passwd", UnsafeUrlError),
            ("https://example.com/hook with space", NodeConfigError),
            ("https://user:topsecret@127.0.0.1/secret-path?token=abc123", UnsafeUrlError),
        ]
        for url, exc_type in cases:
            with self.subTest(url=url):
                transport = FakeTransport()
                with self.assertRaises(exc_type) as caught:
                    WebhookNotifyNode(transport=transport)(
                        make_context({"kind": "webhook_notify", "url": url})
                    )
                self.assertEqual(transport.calls, [])
                if exc_type is UnsafeUrlError:
                    for sensitive in ("topsecret", "secret-path", "abc123"):
                        if sensitive in url:
                            self.assertNotIn(sensitive, repr(caught.exception.details))

    def test_webhook_notify_allows_private_target_only_with_opt_in(self) -> None:
        transport = FakeTransport()
        WebhookNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "http://127.0.0.1:8765/hook",
                    "allow_private": True,
                    "payload": {"ping": True},
                }
            )
        )
        self.assertEqual(transport.calls[0][0].full_url, "http://127.0.0.1:8765/hook")
        self.assertEqual(request_json(transport.calls[0][0]), {"ping": True})

    def test_webhook_notify_handles_non_2xx_with_and_without_raise(self) -> None:
        failing = FakeTransport(
            FakeResponse(status=500, headers={"Content-Type": "text/plain"}, body=b"upstream down")
        )
        with self.assertRaises(HttpStatusError) as caught:
            WebhookNotifyNode(transport=failing)(
                make_context(
                    {
                        "kind": "webhook_notify",
                        "url": "https://hooks.example.com/events",
                        "payload": {"ping": True},
                    }
                )
            )
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(caught.exception.details["status"], 500)
        self.assertEqual(caught.exception.response_body, "upstream down")
        self.assertTrue(failing.response.closed)

        non_raising = FakeTransport(
            FakeResponse(status=500, headers={"Content-Type": "text/plain"}, body=b"upstream down")
        )
        result = WebhookNotifyNode(transport=non_raising)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events",
                    "payload": {"ping": True},
                    "raise_for_status": False,
                }
            )
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 500)
        self.assertEqual(result["body"], "upstream down")
        self.assertEqual(result["content_type"], "text/plain")

    def test_webhook_notify_redacts_secrets_in_status_errors_and_results(self) -> None:
        secret = "super-secret-token"
        headers = {
            "Content-Type": "text/plain",
            "Set-Cookie": f"session={secret}",
            "X-Echo": f"server saw {secret}",
        }
        body = f"rejected {secret}".encode("utf-8")
        transport = FakeTransport(FakeResponse(status=503, headers=headers, body=body))
        with self.assertRaises(HttpStatusError) as caught:
            WebhookNotifyNode(transport=transport)(
                make_context(
                    {
                        "kind": "webhook_notify",
                        "url": "https://hooks.example.com/events",
                        "payload": {"text": "hello"},
                        "hmac_secret": secret,
                    }
                )
            )
        details = caught.exception.details
        self.assertEqual(details["response_headers"]["set-cookie"], "[REDACTED]")
        self.assertEqual(details["response_headers"]["x-echo"], "server saw [REDACTED]")
        self.assertEqual(details["response_body"], "rejected [REDACTED]")
        self.assertNotIn(secret, repr(details))

        non_raising = FakeTransport(FakeResponse(status=503, headers=headers, body=body))
        result = WebhookNotifyNode(transport=non_raising)(
            make_context(
                {
                    "kind": "webhook_notify",
                    "url": "https://hooks.example.com/events",
                    "payload": {"text": "hello"},
                    "hmac_secret": secret,
                    "raise_for_status": False,
                }
            )
        )
        self.assertEqual(result["headers"]["set-cookie"], "[REDACTED]")
        self.assertEqual(result["headers"]["x-echo"], "server saw [REDACTED]")
        self.assertEqual(result["body"], "rejected [REDACTED]")

    def test_webhook_notify_redacts_secrets_from_urllib_http_errors(self) -> None:
        secret = "http-error-secret"
        error = urllib.error.HTTPError(
            "https://hooks.example.com/events",
            502,
            "Bad Gateway",
            {"Content-Type": "text/plain", "X-Echo": secret},
            io.BytesIO(f"echo {secret}".encode("utf-8")),
        )
        with self.assertRaises(HttpStatusError) as caught:
            WebhookNotifyNode(transport=FakeTransport(error=error))(
                make_context(
                    {
                        "kind": "webhook_notify",
                        "url": "https://hooks.example.com/events",
                        "payload": {"text": "hello"},
                        "hmac_secret": secret,
                    }
                )
            )
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.details["response_body"], "echo [REDACTED]")
        self.assertEqual(caught.exception.details["response_headers"]["x-echo"], "[REDACTED]")
        self.assertNotIn(secret, repr(caught.exception.details))

    def test_webhook_notify_wraps_transport_failures_without_leaking_messages(self) -> None:
        secret = "transport-secret"
        cases = [
            (TimeoutError(f"timed out {secret}"), "timeout", True),
            (OSError(f"network {secret}"), "network_error:OSError", False),
            (RuntimeError(f"boom {secret}"), "transport_error:RuntimeError", False),
        ]
        for error, reason, timed_out in cases:
            with self.subTest(reason=reason):
                transport = FakeTransport(error=error)
                with self.assertRaises(HttpNetworkError) as caught:
                    WebhookNotifyNode(transport=transport)(
                        make_context(
                            {
                                "kind": "webhook_notify",
                                "url": "https://hooks.example.com/private/events",
                                "payload": {"ping": True},
                            }
                        )
                    )
                details = caught.exception.details
                self.assertEqual(details["reason"], reason)
                self.assertIs(details["timed_out"], timed_out)
                self.assertNotIn(secret, repr(details))
                self.assertNotIn("private", repr(details))

    def test_webhook_notify_validates_configuration(self) -> None:
        base = {"kind": "webhook_notify", "url": "https://hooks.example.com/events"}
        cases = [
            ({"kind": "webhook_notify"}, "url"),
            ({**base, "url": "   "}, "url"),
            ({**base, "timeout": 0}, "timeout"),
            ({**base, "timeout": True}, "timeout"),
            ({**base, "timeout": 301}, "timeout"),
            ({**base, "headers": ["bad"]}, "headers"),
            ({**base, "headers": {"Bad Header": "value"}}, "headers"),
            ({**base, "headers": {"X-Test": "line1\nline2"}}, "headers"),
            ({**base, "payload": {"a": 1}, "json_body": {"b": 2}}, "payload/json_body/json"),
            ({**base, "hmac_secret": ""}, "hmac_secret"),
            ({**base, "hmac_header": "Bad Header"}, "hmac_header"),
        ]
        for config, field in cases:
            with self.subTest(field=field, config=config):
                with self.assertRaises(NodeConfigError) as caught:
                    WebhookNotifyNode(transport=FakeTransport())(make_context(config))
                self.assertEqual(caught.exception.details.get("field"), field)

        with self.assertRaises(NodeConfigError) as non_json:
            WebhookNotifyNode(transport=FakeTransport())(
                make_context({**base, "payload": "{{ inputs.payload }}"}, inputs={"payload": object()})
            )
        self.assertEqual(non_json.exception.details["field"], "payload")
        self.assertEqual(non_json.exception.details["value_type"], "object")

        with self.assertRaises(NodeConfigError) as non_finite:
            WebhookNotifyNode(transport=FakeTransport())(
                make_context({**base, "payload": "{{ inputs.payload }}"}, inputs={"payload": float("nan")})
            )
        self.assertEqual(non_finite.exception.details["field"], "payload")

    def test_slack_notify_builds_text_and_validated_blocks_payload(self) -> None:
        transport = FakeTransport()
        result = SlackNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "slack_notify",
                    "url": "https://hooks.slack.com/services/T/B/X",
                    "text": "Deploying {{ inputs.version }}",
                    "blocks": [
                        {
                            "type": "header",
                            "block_id": "title",
                            "text": {"type": "plain_text", "text": "Deploy"},
                        },
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": "Version {{ inputs.version }}"},
                        },
                        {"type": "divider"},
                    ],
                },
                inputs={"version": "v1"},
            )
        )

        self.assertTrue(result["ok"])
        self.assertEqual(
            request_json(transport.calls[0][0]),
            {
                "text": "Deploying v1",
                "blocks": [
                    {
                        "type": "header",
                        "block_id": "title",
                        "text": {"type": "plain_text", "text": "Deploy"},
                    },
                    {"type": "section", "text": {"type": "mrkdwn", "text": "Version v1"}},
                    {"type": "divider"},
                ],
            },
        )

    def test_slack_notify_allows_blocks_only_and_validates_blocks(self) -> None:
        transport = FakeTransport()
        SlackNotifyNode(transport=transport)(
            make_context(
                {
                    "kind": "slack_notify",
                    "url": "https://hooks.slack.com/services/T/B/X",
                    "blocks": [{"type": "divider"}],
                }
            )
        )
        self.assertEqual(request_json(transport.calls[0][0]), {"blocks": [{"type": "divider"}]})

        base = {"kind": "slack_notify", "url": "https://hooks.slack.com/services/T/B/X"}
        cases = [
            (base, "text/blocks"),
            ({**base, "text": "hello", "blocks": []}, "blocks"),
            (
                {**base, "text": "hello", "blocks": [{"type": "image", "image_url": "https://x"}]},
                "blocks[0]",
            ),
            (
                {**base, "text": "hello", "blocks": [{"type": "divider", "text": "no"}]},
                "blocks[0]",
            ),
            ({**base, "text": "hello", "message": "also hello"}, "text/message"),
        ]
        for config, field in cases:
            with self.subTest(field=field, config=config):
                with self.assertRaises(NodeConfigError) as caught:
                    SlackNotifyNode(transport=FakeTransport())(make_context(config))
                self.assertEqual(caught.exception.details.get("field"), field)

    def test_slack_notify_rejects_conflicting_provider_configuration(self) -> None:
        with self.assertRaises(NodeConfigError) as caught:
            SlackNotifyNode(transport=FakeTransport())(
                make_context(
                    {
                        "kind": "slack_notify",
                        "url": "https://hooks.slack.com/services/T/B/X",
                        "provider": "generic",
                        "text": "hello",
                    }
                )
            )
        self.assertEqual(caught.exception.details["field"], "provider")

    def test_chat_webhook_builds_feishu_and_lark_payloads(self) -> None:
        for provider in ("feishu", "lark"):
            with self.subTest(provider=provider):
                transport = FakeTransport()
                ChatWebhookNode(transport=transport)(
                    make_context(
                        {
                            "kind": "chat_webhook",
                            "provider": provider,
                            "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                            "text": "Build {{ inputs.build }} finished",
                        },
                        inputs={"build": "42"},
                    )
                )
                self.assertEqual(
                    request_json(transport.calls[0][0]),
                    {"msg_type": "text", "text": {"content": "Build 42 finished"}},
                )

    def test_chat_webhook_signs_dingtalk_url_and_uses_generic_payload(self) -> None:
        transport = FakeTransport()
        secret = "dingtalk-signing-secret"
        ChatWebhookNode(
            transport=transport,
            provider="dingtalk",
            clock=lambda: 1700000000.123,
        )(
            make_context(
                {
                    "kind": "chat_webhook",
                    "url": "https://oapi.dingtalk.com/robot/send?access_token=abc123",
                    "text": "Hello DingTalk",
                    "secret": secret,
                }
            )
        )

        request = transport.calls[0][0]
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))
        timestamp = "1700000000123"
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
        expected_sign = base64.b64encode(digest).decode("ascii")
        self.assertEqual(query["access_token"], "abc123")
        self.assertEqual(query["timestamp"], timestamp)
        self.assertEqual(query["sign"], expected_sign)
        self.assertEqual(
            request_json(request),
            {"msg_type": "text", "text": {"content": "Hello DingTalk"}},
        )

    def test_chat_webhook_validates_dingtalk_clock_and_secret_scope(self) -> None:
        with self.assertRaises(NodeExecutionError) as invalid_clock:
            ChatWebhookNode(
                transport=FakeTransport(),
                provider="dingtalk",
                clock=lambda: float("nan"),
            )(
                make_context(
                    {
                        "kind": "chat_webhook",
                        "url": "https://oapi.dingtalk.com/robot/send",
                        "text": "Hello",
                        "secret": "dingtalk-secret",
                    }
                )
            )
        self.assertEqual(invalid_clock.exception.details["reason"], "invalid_clock")

        with self.assertRaises(NodeConfigError) as wrong_provider:
            ChatWebhookNode(transport=FakeTransport())(
                make_context(
                    {
                        "kind": "chat_webhook",
                        "provider": "generic",
                        "url": "https://hooks.example.com/chat",
                        "text": "Hello",
                        "dingtalk_secret": "secret",
                    }
                )
            )
        self.assertEqual(wrong_provider.exception.details["field"], "dingtalk_secret")

        with self.assertRaises(NodeConfigError) as ambiguous_secret:
            ChatWebhookNode(transport=FakeTransport(), provider="dingtalk")(
                make_context(
                    {
                        "kind": "chat_webhook",
                        "url": "https://oapi.dingtalk.com/robot/send",
                        "text": "Hello",
                        "secret": "one",
                        "dingtalk_secret": "two",
                    }
                )
            )
        self.assertIn("secret", ambiguous_secret.exception.details["fields"])

    def test_chat_webhook_generic_hmac_and_provider_validation(self) -> None:
        transport = FakeTransport()
        secret = "generic-chat-secret"
        ChatWebhookNode(transport=transport)(
            make_context(
                {
                    "kind": "chat_webhook",
                    "provider": "generic",
                    "url": "https://hooks.example.com/chat",
                    "text": "Hello",
                    "secret": secret,
                }
            )
        )
        request = transport.calls[0][0]
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), request.data, hashlib.sha256).hexdigest()
        self.assertEqual(request_headers(request)[SIGNATURE_HEADER.lower()], expected)
        self.assertEqual(request_json(request), {"msg_type": "text", "text": {"content": "Hello"}})

        base = {"kind": "chat_webhook", "url": "https://hooks.example.com/chat", "text": "Hello"}
        invalid_configs = [
            ({**base, "provider": "telegram"}, "provider"),
            ({**base, "provider": "slack", "platform": "slack"}, "provider/platform"),
            ({**base, "provider": "generic", "msg_type": "markdown"}, "msg_type"),
            ({**base, "provider": "generic", "blocks": [{"type": "divider"}]}, "blocks"),
            ({**base, "provider": "generic", "message": "duplicate"}, "text/message"),
            ({**base, "provider": "   "}, "provider"),
        ]
        for config, field in invalid_configs:
            with self.subTest(field=field, config=config):
                with self.assertRaises(NodeConfigError) as caught:
                    ChatWebhookNode(transport=FakeTransport())(make_context(config))
                self.assertEqual(caught.exception.details.get("field"), field)

    def test_notify_constructors_and_registration(self) -> None:
        with self.assertRaises(NodeConfigError):
            WebhookNotifyNode(transport="not-callable")
        with self.assertRaises(NodeConfigError):
            WebhookNotifyNode(allow_private=1)
        with self.assertRaises(NodeConfigError):
            ChatWebhookNode(transport=object())
        with self.assertRaises(NodeConfigError):
            ChatWebhookNode(provider="telegram")
        with self.assertRaises(NodeConfigError):
            ChatWebhookNode(clock="now")

        registry = HandlerRegistry()
        register_handlers(registry, transport=FakeTransport())
        self.assertEqual(
            set(registry.registered_kinds[NodeType.ACTION]),
            {"webhook_notify", "slack_notify", "chat_webhook"},
        )


if __name__ == "__main__":
    unittest.main()

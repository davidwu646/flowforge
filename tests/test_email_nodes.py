"""Standard-library tests for FlowForge email nodes and SMTP transport."""

from __future__ import annotations

import smtplib
import unittest
from collections.abc import Mapping
from email.message import EmailMessage as MIMEEmailMessage
from typing import Any
from unittest.mock import patch

from flowforge import (
    EdgeDefinition,
    EmailMessage,
    EmailTransport,
    ExecutionContext,
    HandlerRegistry,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    RunStatus,
    SendEmailNode,
    SmtpTransport,
    WorkflowDefinition,
    WorkflowRunner,
    find_node_spec,
    register_builtin_nodes,
    send_email,
)
from flowforge.nodes.email_nodes import (
    MAX_BODY_BYTES,
    MAX_RECIPIENTS,
    MAX_SUBJECT_LENGTH,
    build_mime_message,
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


def base_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "kind": "send_email",
        "from": "sender@example.com",
        "to": "recipient@example.com",
        "subject": "Hello",
        "text": "Plain body",
    }
    config.update(overrides)
    return config


class FakeEmailTransport:
    def __init__(self, result: object = "<transport-1@example.com>") -> None:
        self.messages: list[EmailMessage] = []
        self.result = result

    def send(self, message: EmailMessage) -> Any:
        self.messages.append(message)
        return self.result


class FakeSMTP:
    instances: list["FakeSMTP"] = []
    fail_on: str | None = None

    def __init__(self, host: str, port: int, *, timeout: float) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_contexts: list[object] = []
        self.login_args: tuple[str, str] | None = None
        self.sent_message: MIMEEmailMessage | None = None
        self.closed = False
        self.ehlo_called = False
        self.events: list[str] = ["connect"]
        FakeSMTP.instances.append(self)

    def starttls(self, *, context: object = None) -> None:
        self.events.append("starttls")
        self.starttls_contexts.append(context)
        if FakeSMTP.fail_on == "starttls":
            raise smtplib.SMTPNotSupportedError("STARTTLS unavailable")

    def ehlo(self) -> tuple[int, bytes]:
        self.events.append("ehlo")
        self.ehlo_called = True
        return 250, b"ok"

    def login(self, username: str, password: str) -> tuple[int, bytes]:
        self.events.append("login")
        self.login_args = (username, password)
        if FakeSMTP.fail_on == "login":
            raise smtplib.SMTPAuthenticationError(535, b"authentication failed")
        return 235, b"ok"

    def send_message(self, message: MIMEEmailMessage) -> dict[str, object]:
        self.events.append("send_message")
        self.sent_message = message
        if FakeSMTP.fail_on == "send_message":
            raise smtplib.SMTPServerDisconnected("connection dropped")
        return {}

    def close(self) -> None:
        self.events.append("close")
        self.closed = True


class FakeSMTPSSL(FakeSMTP):
    instances: list["FakeSMTPSSL"] = []

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        context: object = None,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self.ssl_context = context
        self.events = ["ssl_connect"]
        FakeSMTPSSL.instances.append(self)


class EmailRegistrationAndCatalogTests(unittest.TestCase):
    def test_catalog_contains_send_email_spec_and_schema(self) -> None:
        spec = find_node_spec("action", "send_email")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.to_dict()["key"], "action.send_email")
        self.assertEqual(spec.config_schema["required"], ["from", "to", "subject"])
        properties = spec.config_schema["properties"]
        self.assertEqual(properties["subject"]["maxLength"], 998)
        self.assertIn("text", properties)
        self.assertIn("html", properties)
        self.assertIn("reply_to", properties)

    def test_register_builtin_nodes_injects_transport_and_keeps_defaults(self) -> None:
        transport = FakeEmailTransport()
        registry = register_builtin_nodes(
            HandlerRegistry(),
            email_transport=transport,
        )
        self.assertIn("send_email", registry.registered_kinds[NodeType.ACTION])

        workflow = WorkflowDefinition(
            id="email-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="email",
                    type="action",
                    config=base_config(
                        to="{{node_inputs.start.recipient}}",
                        subject="Run {{inputs.run}}",
                        text="Hi {{inputs.name}}",
                    ),
                ),
            ),
            edges=(EdgeDefinition(source="start", target="email"),),
        )
        run = WorkflowRunner(registry).run(
            workflow,
            {"run": 42, "name": "Ada", "recipient": "ada@example.com"},
        )
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.outputs["email"]["recipients"], 1)
        self.assertEqual(run.outputs["email"]["subject"], "Run 42")
        self.assertEqual(len(transport.messages), 1)
        sent = transport.messages[0]
        self.assertEqual(sent.to, ("ada@example.com",))
        self.assertEqual(sent.text, "Hi Ada")
        self.assertIsInstance(sent, EmailMessage)

    def test_missing_email_transport_raises_node_config_error(self) -> None:
        registry = register_builtin_nodes(HandlerRegistry())
        node = NodeDefinition(id="node", type="action", config=base_config())
        handler = registry.get_for_node(node)
        with self.assertRaises(NodeConfigError) as caught:
            handler(make_context(base_config()))
        self.assertEqual(caught.exception.details["field"], "email_transport")
        self.assertEqual(caught.exception.details["reason"], "missing_email_transport")
        self.assertIn("email_transport", str(caught.exception))


class SendEmailNodeTests(unittest.TestCase):
    def test_sends_text_email_with_transport_message_id(self) -> None:
        transport = FakeEmailTransport("<sent-123@example.com>")
        output = send_email(
            make_context(base_config()),
            email_transport=transport,
        )
        self.assertEqual(
            output,
            {
                "message_id": "<sent-123@example.com>",
                "recipients": 1,
                "subject": "Hello",
            },
        )
        message = transport.messages[0]
        self.assertEqual(message.from_addr, "sender@example.com")
        self.assertEqual(message.to, ("recipient@example.com",))
        self.assertEqual(message.cc, ())
        self.assertEqual(message.subject, "Hello")
        self.assertEqual(message.text, "Plain body")
        self.assertIsNone(message.html)
        self.assertIsNone(message.reply_to)

    def test_sends_html_with_cc_templates_and_generates_message_id(self) -> None:
        transport = FakeEmailTransport(None)
        output = send_email(
            make_context(
                {
                    "kind": "send_email",
                    "from": "Team <{{inputs.sender}}>",
                    "to": ["{{inputs.primary}}", "second@example.com"],
                    "cc": "Copy <{{inputs.copy}}>",
                    "subject": "Report {{inputs.month}}",
                    "html": "<p>Hello {{inputs.name}}</p>",
                    "reply_to": "Support <{{inputs.reply}}>",
                },
                inputs={
                    "sender": "sender@example.com",
                    "primary": "primary@example.com",
                    "copy": "copy@example.com",
                    "month": "December",
                    "name": "Ada",
                    "reply": "reply@example.com",
                },
            ),
            email_transport=transport,
        )
        self.assertTrue(output["message_id"])
        self.assertIn("@flowforge.local>", output["message_id"])
        self.assertEqual(output["recipients"], 3)
        self.assertEqual(output["subject"], "Report December")
        message = transport.messages[0]
        self.assertEqual(message.from_addr, "Team <sender@example.com>")
        self.assertEqual(
            message.to,
            ("primary@example.com", "second@example.com"),
        )
        self.assertEqual(message.cc, ("Copy <copy@example.com>",))
        self.assertEqual(message.html, "<p>Hello Ada</p>")
        self.assertIsNone(message.text)
        self.assertEqual(message.reply_to, "Support <reply@example.com>")

    def test_transport_mapping_or_object_message_id_is_supported(self) -> None:
        mapping = send_email(
            make_context(base_config()),
            email_transport=FakeEmailTransport({"message_id": "<map@example.com>"}),
        )
        self.assertEqual(mapping["message_id"], "<map@example.com>")

        class Result:
            message_id = "<obj@example.com>"

        obj = send_email(
            make_context(base_config()),
            email_transport=FakeEmailTransport(Result()),
        )
        self.assertEqual(obj["message_id"], "<obj@example.com>")

    def test_rejects_header_injection_in_addresses_and_subject(self) -> None:
        transport = FakeEmailTransport()
        bad_values = [
            {"from": "sender@example.com\r\nBcc: evil@example.com"},
            {"to": "recipient@example.com\nBcc: evil@example.com"},
            {"cc": "copy@example.com\rBcc: evil@example.com"},
            {"reply_to": "reply@example.com\tBcc: evil@example.com"},
            {"subject": "Hello\r\nBcc: evil@example.com"},
            {"subject": "Hello\nX-Injected: yes"},
            {"subject": "Hello\x00World"},
            {"to": "Alice\r\n <recipient@example.com>"},
        ]
        for overrides in bad_values:
            with self.subTest(overrides=overrides):
                with self.assertRaises(NodeConfigError) as caught:
                    send_email(
                        make_context(base_config(**overrides)),
                        email_transport=transport,
                    )
                self.assertEqual(caught.exception.details["reason"], "header_injection")
                self.assertNotIn("evil@example.com", str(caught.exception))
                self.assertNotIn("evil@example.com", repr(caught.exception.details))
        self.assertEqual(transport.messages, [])

    def test_rejects_invalid_addresses_and_recipient_forms(self) -> None:
        transport = FakeEmailTransport()
        invalid_addresses = [
            "not-an-email",
            "missing@",
            "@example.com",
            "a@localhost",
            "a@b..com",
            ".a@example.com",
            "a.@example.com",
            "a..b@example.com",
            "a@b.com, c@example.com",
            "Alice <not-an-email>",
            "a b@example.com",
            "a@[127.0.0.1]",
        ]
        for field in ("from", "to", "cc", "reply_to"):
            for value in invalid_addresses:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(NodeConfigError) as caught:
                        send_email(
                            make_context(base_config(**{field: value})),
                            email_transport=transport,
                        )
                    self.assertEqual(caught.exception.details["field"], field)
                    self.assertIn(
                        caught.exception.details["reason"],
                        {"empty_address", "invalid_address", "missing_field"},
                    )
        for bad_to in (123, {"address": "a@example.com"}):
            with self.subTest(bad_to=bad_to):
                with self.assertRaises(NodeConfigError):
                    send_email(
                        make_context(base_config(to=bad_to)),
                        email_transport=transport,
                    )
        with self.assertRaises(NodeConfigError) as caught_to:
            send_email(
                make_context(base_config(to="")),
                email_transport=transport,
            )
        self.assertEqual(caught_to.exception.details["reason"], "missing_recipients")
        self.assertEqual(transport.messages, [])

    def test_transport_failures_are_wrapped_and_password_is_not_leaked(self) -> None:
        secret = "super-secret-password"

        class FailingTransport:
            def send(self, message: EmailMessage) -> None:
                raise TimeoutError(f"timed out while authenticating with {secret}")

        with self.assertRaises(NodeExecutionError) as caught:
            send_email(
                make_context(base_config()),
                email_transport=FailingTransport(),
            )
        self.assertEqual(caught.exception.code, "NODE_EXECUTION_ERROR")
        self.assertEqual(caught.exception.details, {"reason": "timeout"})
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(secret, repr(caught.exception.details))

        class OthersFail(RuntimeError):
            pass

        class CategoryFailTransport:
            def send(self, message: EmailMessage) -> None:
                raise OthersFail(f"boom {secret}")

        with self.assertRaises(NodeExecutionError) as caught_category:
            send_email(
                make_context(base_config()),
                email_transport=CategoryFailTransport(),
            )
        self.assertEqual(
            caught_category.exception.details["reason"],
            "transport_error:OthersFail",
        )
        self.assertNotIn(secret, str(caught_category.exception))

    def test_recipient_subject_and_body_limits(self) -> None:
        transport = FakeEmailTransport()
        recipients = [f"user{index}@example.com" for index in range(MAX_RECIPIENTS + 1)]
        with self.assertRaises(NodeConfigError) as caught:
            send_email(
                make_context(base_config(to=recipients)),
                email_transport=transport,
            )
        self.assertEqual(caught.exception.details["reason"], "too_many_recipients")
        self.assertEqual(caught.exception.details["maximum"], MAX_RECIPIENTS)

        with self.assertRaises(NodeConfigError) as caught_cc:
            send_email(
                make_context(
                    base_config(
                        to=recipients[: MAX_RECIPIENTS // 2],
                        cc=recipients[MAX_RECIPIENTS // 2 :],
                    )
                ),
                email_transport=transport,
            )
        self.assertEqual(caught_cc.exception.details["reason"], "too_many_recipients")

        with self.assertRaises(NodeConfigError) as caught_subject:
            send_email(
                make_context(
                    base_config(subject="x" * (MAX_SUBJECT_LENGTH + 1)),
                ),
                email_transport=transport,
            )
        self.assertEqual(caught_subject.exception.details["reason"], "subject_too_long")
        self.assertEqual(caught_subject.exception.details["maximum"], MAX_SUBJECT_LENGTH)

        with self.assertRaises(NodeConfigError) as caught_body:
            send_email(
                make_context(
                    base_config(
                        text="a" * MAX_BODY_BYTES,
                        html="<p>b</p>",
                    )
                ),
                email_transport=transport,
            )
        self.assertEqual(caught_body.exception.details["reason"], "body_too_large")
        self.assertEqual(caught_body.exception.details["maximum"], MAX_BODY_BYTES)

        utf8_body = "界" * ((MAX_BODY_BYTES // 3) + 1)
        with self.assertRaises(NodeConfigError) as caught_utf8:
            send_email(
                make_context(base_config(text=utf8_body)),
                email_transport=transport,
            )
        self.assertEqual(caught_utf8.exception.details["reason"], "body_too_large")
        self.assertEqual(transport.messages, [])

    def test_requires_body_and_accepts_minimum_recipient_count(self) -> None:
        transport = FakeEmailTransport()
        with self.assertRaises(NodeConfigError) as caught:
            send_email(
                make_context(
                    {
                        "kind": "send_email",
                        "from": "sender@example.com",
                        "to": "recipient@example.com",
                        "subject": "No body",
                    }
                ),
                email_transport=transport,
            )
        self.assertEqual(caught.exception.details["reason"], "missing_body")

        recipients = [f"user{index}@example.com" for index in range(MAX_RECIPIENTS)]
        output = send_email(
            make_context(base_config(to=recipients)),
            email_transport=transport,
        )
        self.assertEqual(output["recipients"], MAX_RECIPIENTS)
        self.assertEqual(len(transport.messages), 1)


class SmtpTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeSMTP.instances = []
        FakeSMTP.fail_on = None
        FakeSMTPSSL.instances = []
        self._password = "smtp-password-123"
        self.message = EmailMessage(
            from_addr="sender@example.com",
            to=("to@example.com",),
            cc=("cc@example.com",),
            reply_to="reply@example.com",
            subject="SMTP subject",
            text="Plain body",
            html="<p>HTML body</p>",
        )

    def test_smtp_starttls_builds_mime_and_passes_timeout_and_credentials(self) -> None:
        transport = SmtpTransport(
            "smtp.example.com",
            port=587,
            username="smtp-user",
            password=self._password,
            use_tls=True,
            timeout=12.5,
        )
        self.assertNotIn(self._password, repr(transport))

        with patch("smtplib.SMTP", FakeSMTP):
            result = transport.send(self.message)

        self.assertIsNone(result)
        self.assertEqual(len(FakeSMTP.instances), 1)
        client = FakeSMTP.instances[0]
        self.assertEqual(client.host, "smtp.example.com")
        self.assertEqual(client.port, 587)
        self.assertEqual(client.timeout, 12.5)
        self.assertEqual(
            client.events,
            ["connect", "starttls", "ehlo", "login", "send_message", "close"],
        )
        self.assertTrue(client.ehlo_called)
        self.assertEqual(len(client.starttls_contexts), 1)
        self.assertIsNotNone(client.starttls_contexts[0])
        self.assertEqual(client.login_args, ("smtp-user", self._password))
        self.assertTrue(client.closed)

        mime = client.sent_message
        assert mime is not None
        self.assertEqual(mime["From"], "sender@example.com")
        self.assertEqual(mime["To"], "to@example.com")
        self.assertEqual(mime["Cc"], "cc@example.com")
        self.assertEqual(mime["Reply-To"], "reply@example.com")
        self.assertEqual(mime["Subject"], "SMTP subject")
        self.assertEqual(mime.get_content_type(), "multipart/alternative")
        parts = list(mime.iter_parts())
        self.assertEqual([part.get_content_type() for part in parts], ["text/plain", "text/html"])
        self.assertEqual(parts[0].get_content().strip(), "Plain body")
        self.assertEqual(parts[1].get_content().strip(), "<p>HTML body</p>")

    def test_smtp_ssl_branch_and_plain_branch(self) -> None:
        ssl_transport = SmtpTransport(
            "smtp.example.com",
            port=465,
            use_ssl=True,
            timeout=7,
        )
        with patch("smtplib.SMTP_SSL", FakeSMTPSSL):
            ssl_transport.send(self.message)
        ssl_client = FakeSMTPSSL.instances[0]
        self.assertEqual(ssl_client.port, 465)
        self.assertEqual(ssl_client.timeout, 7.0)
        self.assertIsNotNone(ssl_client.ssl_context)
        self.assertEqual(ssl_client.events, ["ssl_connect", "send_message", "close"])

        FakeSMTP.instances = []
        plain_transport = SmtpTransport("smtp.example.com", port=25)
        with patch("smtplib.SMTP", FakeSMTP):
            plain_transport.send(self.message)
        plain_client = FakeSMTP.instances[0]
        self.assertEqual(plain_client.events, ["connect", "send_message", "close"])
        self.assertIsNone(plain_client.login_args)

    def test_smtp_failure_is_wrapped_redacted_and_closes_connection(self) -> None:
        transport = SmtpTransport(
            "smtp.example.com",
            username="smtp-user",
            password=self._password,
            use_tls=True,
        )
        FakeSMTP.fail_on = "login"
        with patch("smtplib.SMTP", FakeSMTP):
            with self.assertRaises(NodeExecutionError) as caught:
                transport.send(self.message)
        self.assertEqual(
            caught.exception.details,
            {"reason": "smtp_authentication_error"},
        )
        self.assertNotIn(self._password, str(caught.exception))
        self.assertNotIn(self._password, repr(caught.exception.details))
        self.assertTrue(FakeSMTP.instances[0].closed)

    def test_smtp_starttls_and_send_failures_close_connection(self) -> None:
        transport = SmtpTransport("smtp.example.com", use_tls=True)
        FakeSMTP.fail_on = "starttls"
        with patch("smtplib.SMTP", FakeSMTP):
            with self.assertRaises(NodeExecutionError) as caught:
                transport.send(self.message)
        self.assertEqual(caught.exception.details["reason"], "smtp_error:SMTPNotSupportedError")
        self.assertTrue(FakeSMTP.instances[0].closed)

        FakeSMTP.instances = []
        FakeSMTP.fail_on = "send_message"
        with patch("smtplib.SMTP", FakeSMTP):
            with self.assertRaises(NodeExecutionError) as caught_send:
                SmtpTransport("smtp.example.com").send(self.message)
        self.assertEqual(
            caught_send.exception.details["reason"],
            "smtp_server_disconnected",
        )
        self.assertTrue(FakeSMTP.instances[0].closed)

    def test_smtp_constructor_and_mime_validation(self) -> None:
        with self.assertRaises(NodeConfigError):
            SmtpTransport("")
        with self.assertRaises(NodeConfigError):
            SmtpTransport("smtp.example.com", 0)
        with self.assertRaises(NodeConfigError):
            SmtpTransport("smtp.example.com", use_tls=True, use_ssl=True)
        with self.assertRaises(NodeConfigError):
            SmtpTransport("smtp.example.com", password="secret")
        with self.assertRaises(NodeExecutionError):
            SmtpTransport("smtp.example.com").send(object())  # type: ignore[arg-type]

        mime = build_mime_message(
            EmailMessage(
                from_addr="sender@example.com",
                to=("to@example.com",),
                subject="HTML only",
                html="<b>HTML</b>",
            )
        )
        self.assertEqual(mime.get_content_type(), "text/html")
        self.assertEqual(mime.get_content().strip(), "<b>HTML</b>")
        with self.assertRaises(NodeConfigError):
            build_mime_message(
                EmailMessage(
                    from_addr="sender@example.com",
                    to=("to@example.com",),
                    subject="Empty",
                )
            )


if __name__ == "__main__":
    unittest.main()

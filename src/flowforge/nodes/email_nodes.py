"""Standard-library email action node with an injectable transport port."""

from __future__ import annotations

import hashlib
import math
import re
import smtplib
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage as MIMEEmailMessage
from email.utils import parseaddr
from typing import Any, Protocol

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError
from .paths import resolve_value

MAX_RECIPIENTS = 50
MAX_SUBJECT_LENGTH = 998
MAX_BODY_BYTES = 1024 * 1024
DEFAULT_SMTP_TIMEOUT = 10.0
MAX_SMTP_TIMEOUT = 300.0

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True, slots=True)
class EmailMessage:
    """Immutable email payload passed to an :class:`EmailTransport`."""

    from_addr: str
    to: tuple[str, ...]
    subject: str
    text: str | None = None
    html: str | None = None
    cc: tuple[str, ...] = ()
    reply_to: str | None = None


class EmailTransport(Protocol):
    """Hexagonal port for delivering one validated :class:`EmailMessage`."""

    def send(self, message: EmailMessage) -> str | None: ...


class SmtpTransport:
    """Deliver email through the standard-library :mod:`smtplib` client.

    Passwords are accepted only through the constructor and are never copied
    into the immutable message, exception details, logs, or repr output.
    """

    __slots__ = (
        "_host",
        "_port",
        "_username",
        "_password",
        "_use_tls",
        "_use_ssl",
        "_timeout",
    )

    def __init__(
        self,
        host: str,
        port: int = 587,
        username: str | None = None,
        password: str | None = None,
        *,
        use_tls: bool = False,
        use_ssl: bool = False,
        timeout: float = DEFAULT_SMTP_TIMEOUT,
    ) -> None:
        if not isinstance(host, str) or not host.strip():
            raise NodeConfigError(
                "SmtpTransport requires a non-empty host",
                details={"field": "host"},
            )
        host = host.strip()
        if _CONTROL_CHARS.search(host) or any(char.isspace() for char in host):
            raise NodeConfigError(
                "SmtpTransport host must not contain whitespace or control characters",
                details={"field": "host"},
            )
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise NodeConfigError(
                "SmtpTransport port must be an integer between 1 and 65535",
                details={"field": "port"},
            )
        if not isinstance(use_tls, bool):
            raise NodeConfigError(
                "SmtpTransport use_tls must be a boolean",
                details={"field": "use_tls"},
            )
        if not isinstance(use_ssl, bool):
            raise NodeConfigError(
                "SmtpTransport use_ssl must be a boolean",
                details={"field": "use_ssl"},
            )
        if use_tls and use_ssl:
            raise NodeConfigError(
                "SmtpTransport accepts either use_tls or use_ssl, not both",
                details={"field": "use_tls/use_ssl"},
            )
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or float(timeout) <= 0
            or float(timeout) > MAX_SMTP_TIMEOUT
        ):
            raise NodeConfigError(
                f"SmtpTransport timeout must be a positive number <= {MAX_SMTP_TIMEOUT}",
                details={"field": "timeout"},
            )
        if username is not None and not isinstance(username, str):
            raise NodeConfigError(
                "SmtpTransport username must be a string",
                details={"field": "username"},
            )
        if password is not None and not isinstance(password, str):
            raise NodeConfigError(
                "SmtpTransport password must be a string",
                details={"field": "password"},
            )
        if password is not None and username is None:
            raise NodeConfigError(
                "SmtpTransport password requires username",
                details={"field": "password", "reason": "missing_username"},
            )
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._use_tls = use_tls
        self._use_ssl = use_ssl
        self._timeout = float(timeout)

    def __repr__(self) -> str:
        password = "[REDACTED]" if self._password is not None else None
        return (
            f"SmtpTransport(host={self._host!r}, port={self._port!r}, "
            f"username={self._username!r}, password={password!r}, "
            f"use_tls={self._use_tls!r}, use_ssl={self._use_ssl!r}, "
            f"timeout={self._timeout!r})"
        )

    def send(self, message: EmailMessage) -> str | None:
        """Construct MIME, connect to SMTP, and send one message."""

        if not isinstance(message, EmailMessage):
            raise NodeExecutionError(
                "SmtpTransport expects an EmailMessage",
                details={
                    "reason": "invalid_message",
                    "value_type": type(message).__name__,
                },
            )
        mime_message = build_mime_message(message)
        client: smtplib.SMTP | None = None
        try:
            if self._use_ssl:
                client = smtplib.SMTP_SSL(
                    self._host,
                    self._port,
                    timeout=self._timeout,
                    context=ssl.create_default_context(),
                )
            else:
                client = smtplib.SMTP(
                    self._host,
                    self._port,
                    timeout=self._timeout,
                )
            if self._use_tls:
                client.starttls(context=ssl.create_default_context())
                ehlo = getattr(client, "ehlo", None)
                if callable(ehlo):
                    ehlo()
            if self._username is not None:
                client.login(self._username, self._password or "")
            client.send_message(mime_message)
        except Exception as exc:
            raise NodeExecutionError(
                "SMTP transport failed to send email",
                details={"reason": _smtp_failure_reason(exc)},
            ) from None
        finally:
            if client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        message_id = mime_message.get("Message-ID")
        if not isinstance(message_id, str) or not message_id:
            return None
        return message_id


class SendEmailNode:
    """Validate and deliver one email through an injected transport."""

    def __init__(self, transport: EmailTransport | None = None) -> None:
        if transport is not None and not callable(getattr(transport, "send", None)):
            raise NodeConfigError(
                "email_transport must provide a callable send() method",
                details={
                    "field": "email_transport",
                    "value_type": type(transport).__name__,
                },
            )
        self._transport = transport

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        transport = self._require_transport()
        message = parse_email_config(context)
        try:
            result = transport.send(message)
            message_id = _transport_message_id(result)
        except NodeExecutionError:
            raise
        except Exception as exc:
            raise NodeExecutionError(
                "Email transport failed to send message",
                details={"reason": _transport_failure_reason(exc)},
            ) from None
        if not message_id:
            message_id = _fallback_message_id(context, message)
        return {
            "message_id": message_id,
            "recipients": len(message.to) + len(message.cc),
            "subject": message.subject,
        }

    def _require_transport(self) -> EmailTransport:
        if self._transport is None:
            raise NodeConfigError(
                "Email nodes require a configured email_transport; pass "
                "email_transport=... to register_builtin_nodes",
                details={
                    "field": "email_transport",
                    "reason": "missing_email_transport",
                },
            )
        return self._transport


def send_email(
    context: ExecutionContext,
    *,
    email_transport: EmailTransport | None = None,
) -> dict[str, Any]:
    """Run one email handler with an optional injected transport."""

    return SendEmailNode(email_transport)(context)


def parse_email_config(context: ExecutionContext) -> EmailMessage:
    """Resolve and validate email node config into an immutable message."""

    config = context.config
    from_addr = _parse_address_field(
        _resolve_field(config.get("from"), context),
        field="from",
    )
    to = _parse_recipient_field(
        _resolve_field(config.get("to"), context),
        field="to",
    )
    if not to:
        raise NodeConfigError(
            "send_email requires at least one 'to' recipient",
            details={"field": "to", "reason": "missing_recipients"},
        )
    cc = _parse_recipient_field(
        _resolve_field(config.get("cc"), context),
        field="cc",
        optional=True,
    )
    if len(to) + len(cc) > MAX_RECIPIENTS:
        raise NodeConfigError(
            f"send_email supports at most {MAX_RECIPIENTS} recipients",
            details={
                "field": "to/cc",
                "reason": "too_many_recipients",
                "recipient_count": len(to) + len(cc),
                "maximum": MAX_RECIPIENTS,
            },
        )
    used_recipients = {address.lower() for address in (*to, *cc)}
    if len(used_recipients) != len(to) + len(cc):
        raise NodeConfigError(
            "send_email recipients must not contain duplicates",
            details={"field": "to/cc", "reason": "duplicate_recipients"},
        )

    subject = _parse_subject(_resolve_field(config.get("subject"), context))
    text, html = _parse_bodies(config, context)
    reply_raw = _resolve_field(config.get("reply_to"), context)
    reply_to = (
        None
        if reply_raw is None or reply_raw == ""
        else _parse_address_field(reply_raw, field="reply_to")
    )
    return EmailMessage(
        from_addr=from_addr,
        to=to,
        cc=cc,
        reply_to=reply_to,
        subject=subject,
        text=text,
        html=html,
    )


def build_mime_message(message: EmailMessage) -> MIMEEmailMessage:
    """Build a standard-library :class:`EmailMessage` MIME payload."""

    mime = MIMEEmailMessage(policy=policy.SMTP)
    mime["From"] = message.from_addr
    mime["To"] = ", ".join(message.to)
    if message.cc:
        mime["Cc"] = ", ".join(message.cc)
    mime["Subject"] = message.subject
    if message.reply_to is not None:
        mime["Reply-To"] = message.reply_to

    if message.text is not None and message.html is not None:
        mime.set_content(message.text, subtype="plain", charset="utf-8")
        mime.add_alternative(message.html, subtype="html", charset="utf-8")
    elif message.html is not None:
        mime.set_content(message.html, subtype="html", charset="utf-8")
    elif message.text is not None:
        mime.set_content(message.text, subtype="plain", charset="utf-8")
    else:
        raise NodeConfigError(
            "send_email requires non-empty 'text' or 'html' content",
            details={"field": "text/html", "reason": "missing_body"},
        )
    return mime


def register_handlers(
    registry: Any,
    *,
    email_transport: EmailTransport | None = None,
) -> None:
    """Register the email action kind on a HandlerRegistry."""

    registry.register_kind(
        "action",
        "send_email",
        SendEmailNode(email_transport),
    )


def _resolve_field(value: Any, context: ExecutionContext) -> Any:
    return resolve_value(value, context, source=context.node_inputs)


def _parse_recipient_field(
    value: object,
    *,
    field: str,
    optional: bool = False,
) -> tuple[str, ...]:
    if value is None or value == "" or value == [] or value == ():
        if optional:
            return ()
        raise NodeConfigError(
            f"send_email requires at least one '{field}' recipient",
            details={"field": field, "reason": "missing_recipients"},
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        values = list(value)
        if not values:
            if optional:
                return ()
            raise NodeConfigError(
                f"send_email requires at least one '{field}' recipient",
                details={"field": field, "reason": "missing_recipients"},
            )
        return tuple(
            _parse_one_address(item, field=field, index=index)
            for index, item in enumerate(values)
        )
    return (_parse_one_address(value, field=field, index=0),)


def _parse_address_field(value: object, *, field: str) -> str:
    if value is None:
        raise NodeConfigError(
            f"send_email requires '{field}'",
            details={"field": field, "reason": "missing_field"},
        )
    return _parse_one_address(value, field=field, index=0)


def _parse_one_address(value: object, *, field: str, index: int) -> str:
    details = {"field": field, "index": index}
    if not isinstance(value, str):
        raise NodeConfigError(
            f"{field} address must be a string",
            details={**details, "reason": "invalid_type"},
        )
    candidate = value.strip()
    if not candidate:
        raise NodeConfigError(
            f"{field} address must not be empty",
            details={**details, "reason": "empty_address"},
        )
    if _CONTROL_CHARS.search(candidate):
        raise NodeConfigError(
            f"{field} address contains forbidden control characters",
            details={**details, "reason": "header_injection"},
        )
    display_name, addr_spec = parseaddr(candidate, strict=True)
    if not addr_spec or "," in addr_spec:
        raise NodeConfigError(
            f"{field} contains an invalid email address",
            details={**details, "reason": "invalid_address"},
        )
    if _CONTROL_CHARS.search(addr_spec) or any(
        char.isspace() for char in addr_spec
    ):
        raise NodeConfigError(
            f"{field} contains an invalid email address",
            details={**details, "reason": "invalid_address"},
        )
    if not _valid_addr_spec(addr_spec):
        raise NodeConfigError(
            f"{field} contains an invalid email address",
            details={**details, "reason": "invalid_address"},
        )
    if display_name and _CONTROL_CHARS.search(display_name):
        raise NodeConfigError(
            f"{field} display name contains forbidden control characters",
            details={**details, "reason": "header_injection"},
        )
    try:
        mime = MIMEEmailMessage(policy=policy.SMTP)
        mime[field.title()] = candidate
    except (TypeError, ValueError):
        raise NodeConfigError(
            f"{field} address is not a valid header value",
            details={**details, "reason": "invalid_address"},
        ) from None
    return candidate


def _valid_addr_spec(addr_spec: str) -> bool:
    if "@" not in addr_spec or addr_spec.count("@") != 1:
        return False
    local_part, domain = addr_spec.rsplit("@", 1)
    if not local_part or not domain:
        return False
    if len(local_part) > 64 or len(domain) > 253:
        return False
    try:
        parsed = Address(addr_spec=addr_spec)
    except Exception:
        return False
    if parsed.username != local_part or parsed.domain != domain:
        return False
    if local_part.startswith(".") or local_part.endswith("."):
        return False
    if ".." in local_part:
        return False
    if domain.startswith("[") or domain.endswith("]"):
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label) is None:
            return False
    return True


def _parse_subject(value: object) -> str:
    if not isinstance(value, str):
        raise NodeConfigError(
            "send_email requires 'subject' as a string",
            details={"field": "subject", "reason": "invalid_type"},
        )
    if "\r" in value or "\n" in value or _CONTROL_CHARS.search(value):
        raise NodeConfigError(
            "send_email subject contains forbidden control characters",
            details={"field": "subject", "reason": "header_injection"},
        )
    if len(value) > MAX_SUBJECT_LENGTH:
        raise NodeConfigError(
            f"send_email subject exceeds {MAX_SUBJECT_LENGTH} characters",
            details={
                "field": "subject",
                "reason": "subject_too_long",
                "length": len(value),
                "maximum": MAX_SUBJECT_LENGTH,
            },
        )
    return value


def _parse_bodies(
    config: Mapping[str, Any],
    context: ExecutionContext,
) -> tuple[str | None, str | None]:
    raw_text = _resolve_field(config.get("text"), context)
    raw_html = _resolve_field(config.get("html"), context)
    text = _parse_body(raw_text, field="text")
    html = _parse_body(raw_html, field="html")
    if text is None and html is None:
        raise NodeConfigError(
            "send_email requires 'text' or 'html' content",
            details={"field": "text/html", "reason": "missing_body"},
        )
    total_bytes = 0
    for body in (text, html):
        if body is not None:
            total_bytes += len(body.encode("utf-8"))
    if total_bytes > MAX_BODY_BYTES:
        raise NodeConfigError(
            f"send_email body exceeds the {MAX_BODY_BYTES} byte limit",
            details={
                "field": "text/html",
                "reason": "body_too_large",
                "size": total_bytes,
                "maximum": MAX_BODY_BYTES,
            },
        )
    return text, html


def _parse_body(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise NodeConfigError(
            f"send_email '{field}' content must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    return value


def _transport_message_id(result: object) -> str | None:
    if isinstance(result, str):
        return result.strip() or None
    if isinstance(result, Mapping):
        raw = result.get("message_id")
    else:
        raw = getattr(result, "message_id", None)
    if raw is None:
        return None
    return str(raw).strip() or None


def _fallback_message_id(context: ExecutionContext, message: EmailMessage) -> str:
    digest = hashlib.sha256()
    for part in (
        context.run_id,
        context.idempotency_key,
        message.from_addr,
        *message.to,
        *message.cc,
    ):
        digest.update(part.encode("utf-8", errors="replace"))
        digest.update(b"\x00")
    digest.update(message.subject.encode("utf-8", errors="replace"))
    return f"<{digest.hexdigest()[:32]}@flowforge.local>"


def _transport_failure_reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "smtp_authentication_error"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "smtp_recipients_refused"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "smtp_sender_refused"
    if isinstance(exc, smtplib.SMTPDataError):
        return "smtp_data_error"
    if isinstance(exc, smtplib.SMTPResponseException):
        return "smtp_response_error"
    if isinstance(exc, smtplib.SMTPConnectError):
        return "smtp_connect_error"
    if isinstance(exc, smtplib.SMTPHeloError):
        return "smtp_helo_error"
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "smtp_server_disconnected"
    if isinstance(exc, smtplib.SMTPException):
        return f"smtp_error:{type(exc).__name__}"
    category = type(exc).__name__
    return f"transport_error:{category}"


def _smtp_failure_reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "smtp_authentication_error"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "smtp_recipients_refused"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "smtp_sender_refused"
    if isinstance(exc, smtplib.SMTPDataError):
        return "smtp_data_error"
    if isinstance(exc, smtplib.SMTPResponseException):
        return "smtp_response_error"
    if isinstance(exc, smtplib.SMTPConnectError):
        return "smtp_connect_error"
    if isinstance(exc, smtplib.SMTPHeloError):
        return "smtp_helo_error"
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "smtp_server_disconnected"
    if isinstance(exc, smtplib.SMTPException):
        return f"smtp_error:{type(exc).__name__}"
    if isinstance(exc, (TimeoutError, OSError)):
        return f"network_error:{type(exc).__name__}"
    return f"smtp_error:{type(exc).__name__}"


__all__ = [
    "DEFAULT_SMTP_TIMEOUT",
    "MAX_BODY_BYTES",
    "MAX_RECIPIENTS",
    "MAX_SMTP_TIMEOUT",
    "MAX_SUBJECT_LENGTH",
    "EmailMessage",
    "EmailTransport",
    "SendEmailNode",
    "SmtpTransport",
    "build_mime_message",
    "parse_email_config",
    "register_handlers",
    "send_email",
]

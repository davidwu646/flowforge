from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, runtime_checkable


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Priority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    @classmethod
    def _missing_(cls, value: object) -> Priority | None:
        if isinstance(value, str):
            aliases = {
                "medium": cls.NORMAL,
                "critical": cls.URGENT,
                "lowest": cls.LOW,
            }
            return aliases.get(value.strip().lower())
        return None

    @classmethod
    def coerce(cls, value: Priority | str) -> Priority:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError as exc:
                allowed = ", ".join(item.value for item in cls)
                raise ValueError(f"unknown priority {value!r}; expected one of: {allowed}") from exc
        raise TypeError(f"priority must be a Priority or string, got {type(value).__name__}")

    @property
    def bypasses_quiet_hours(self) -> bool:
        return self in (Priority.HIGH, Priority.URGENT)


@dataclass
class Notification:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    channel: str = ""
    recipient: str = ""
    subject: str = ""
    body: str = ""
    priority: Priority | str = Priority.NORMAL
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=_utcnow)

    def __post_init__(self) -> None:
        self.priority = Priority.coerce(self.priority)
        if not self.id:
            self.id = uuid.uuid4().hex
        if self.metadata is None:
            self.metadata = {}
        else:
            self.metadata = dict(self.metadata)
        if self.created_at is None:
            self.created_at = _utcnow()

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "channel": self.channel,
            "recipient": self.recipient,
            "subject": self.subject,
            "body": self.body,
            "priority": self.priority.value,
            "metadata": self.metadata,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True)
class DeliveryResult:
    success: bool
    channel: str = ""
    recipient: str = ""
    notification_id: str | None = None
    message_id: str | None = None
    error: str | None = None
    retryable: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)
    delivered_at: datetime | None = None

    @classmethod
    def delivered(cls, notification: Notification, channel: str, **kwargs: Any) -> DeliveryResult:
        return cls(
            success=True,
            channel=channel,
            recipient=notification.recipient,
            notification_id=notification.id,
            delivered_at=kwargs.pop("delivered_at", _utcnow()),
            **kwargs,
        )

    @classmethod
    def failed(
        cls,
        notification: Notification,
        channel: str,
        error: str,
        *,
        retryable: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> DeliveryResult:
        return cls(
            success=False,
            channel=channel,
            recipient=notification.recipient,
            notification_id=notification.id,
            error=error,
            retryable=retryable,
            metadata={} if metadata is None else metadata,
            delivered_at=_utcnow(),
        )

    @property
    def ok(self) -> bool:
        return self.success


@runtime_checkable
class Channel(Protocol):
    name: str

    def send(self, notification: Notification) -> DeliveryResult:
        ...


HttpPoster = Callable[[str, Mapping[str, Any], Mapping[str, str]], Any]
EmailSender = Callable[[EmailMessage], Any]

HMAC_SIGNATURE_HEADER = "X-FlowForge-Signature"


def _result_from_response(
    response: Any,
    notification: Notification,
    channel: str,
) -> DeliveryResult:
    if response is None:
        return DeliveryResult.delivered(notification, channel)
    if isinstance(response, DeliveryResult):
        if response.channel:
            return response
        return DeliveryResult(
            success=response.success,
            channel=channel,
            recipient=response.recipient or notification.recipient,
            notification_id=response.notification_id or notification.id,
            message_id=response.message_id,
            error=response.error,
            retryable=response.retryable,
            metadata=response.metadata,
            delivered_at=response.delivered_at,
        )
    if isinstance(response, bool):
        if response:
            return DeliveryResult.delivered(notification, channel)
        return DeliveryResult.failed(notification, channel, "sender returned False")

    status: int | None = None
    message_id: str | None = None
    error: str | None = None
    success: bool | None = None
    extra_metadata: dict[str, Any] = {}

    if isinstance(response, Mapping):
        if "success" in response:
            success = bool(response["success"])
        elif "ok" in response:
            success = bool(response["ok"])
        raw_status = response.get("status_code", response.get("status"))
        if raw_status is not None:
            try:
                status = int(raw_status)
            except (TypeError, ValueError):
                status = None
        error_value = response.get("error")
        if error_value is not None:
            error = str(error_value)
        message_id_value = response.get("message_id", response.get("id", response.get("ts")))
        if message_id_value is not None:
            message_id = str(message_id_value)
        extra_metadata = dict(response.get("metadata", {}))
    else:
        raw_status = getattr(response, "status_code", getattr(response, "status", None))
        if raw_status is not None:
            try:
                status = int(raw_status)
            except (TypeError, ValueError):
                status = None
        error_value = getattr(response, "error", None)
        if error_value is not None:
            error = str(error_value)
        message_id_value = getattr(response, "message_id", getattr(response, "id", None))
        if message_id_value is not None:
            message_id = str(message_id_value)
        response_metadata = getattr(response, "metadata", None)
        if isinstance(response_metadata, Mapping):
            extra_metadata = dict(response_metadata)

    if status is not None:
        status_success = status < 400
        success = status_success if success is None else success and status_success
        if not status_success and error is None:
            error = f"HTTP {status}"
    if success is None:
        success = error is None
    if not success and error is None:
        error = "sender reported failure"

    retryable = status in (408, 425, 429) or (status is not None and status >= 500)
    metadata = {"status": status} if status is not None else {}
    metadata.update(extra_metadata)
    if success:
        return DeliveryResult.delivered(
            notification,
            channel,
            message_id=message_id,
            metadata=metadata,
        )
    return DeliveryResult.failed(
        notification,
        channel,
        error,
        retryable=retryable,
        metadata=metadata,
    )


class WebhookChannel:
    def __init__(
        self,
        name: str,
        url: str,
        poster: HttpPoster,
        secret: str | None = None,
        *,
        signature_header: str = HMAC_SIGNATURE_HEADER,
    ) -> None:
        if not name:
            raise ValueError("channel name must not be empty")
        if not url:
            raise ValueError("webhook url must not be empty")
        if not callable(poster):
            raise TypeError("poster must be callable")
        self.name = name
        self.url = url
        self.poster = poster
        self.secret = secret
        self.signature_header = signature_header

    @property
    def channel(self) -> str:
        return self.name

    def build_payload(self, notification: Notification) -> dict[str, Any]:
        return notification.to_payload()

    def serialize_payload(self, payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")

    def sign(self, payload_bytes: bytes) -> str:
        if self.secret is None:
            return ""
        digest = hmac.new(self.secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    def build_headers(self, payload: Mapping[str, Any]) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.secret is not None:
            headers[self.signature_header] = self.sign(self.serialize_payload(payload))
        return headers

    def send(self, notification: Notification) -> DeliveryResult:
        payload = self.build_payload(notification)
        headers = self.build_headers(payload)
        try:
            response = self.poster(self.url, payload, headers)
        except Exception as exc:
            return DeliveryResult.failed(
                notification,
                self.name,
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
        return _result_from_response(response, notification, self.name)


class SlackChannel(WebhookChannel):
    def build_payload(self, notification: Notification) -> dict[str, Any]:
        blocks: list[dict[str, Any]] = []
        fallback_text = notification.subject or notification.body
        if notification.subject:
            blocks.append(
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": notification.subject[:150]},
                }
            )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": notification.body or notification.subject},
            }
        )
        return {"text": fallback_text, "blocks": blocks}

    def send(self, notification: Notification) -> DeliveryResult:
        payload = self.build_payload(notification)
        headers = self.build_headers(payload)
        try:
            response = self.poster(self.url, payload, headers)
        except Exception as exc:
            return DeliveryResult.failed(
                notification,
                self.name,
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
        return _result_from_response(response, notification, self.name)


class EmailChannel:
    def __init__(
        self,
        sender: EmailSender | str,
        name: str | EmailSender = "email",
        from_address: str | None = None,
    ) -> None:
        if callable(sender):
            if not isinstance(name, str):
                raise TypeError("channel name must be a string")
            self.sender = sender
            self.name = name or "email"
        elif isinstance(sender, str) and callable(name):
            self.name = sender or "email"
            self.sender = name
        else:
            raise TypeError("EmailChannel requires a callable smtp sender")
        self.from_address = from_address

    @property
    def channel(self) -> str:
        return self.name

    def build_message(self, notification: Notification) -> EmailMessage:
        message = EmailMessage()
        if self.from_address:
            message["From"] = self.from_address
        message["To"] = notification.recipient
        message["Subject"] = notification.subject
        message.set_content(notification.body)
        return message

    def send(self, notification: Notification) -> DeliveryResult:
        message = self.build_message(notification)
        try:
            response = self.sender(message)
        except Exception as exc:
            return DeliveryResult.failed(
                notification,
                self.name,
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
        return _result_from_response(response, notification, self.name)


class InMemoryChannel:
    def __init__(self, name: str = "memory") -> None:
        if not name:
            raise ValueError("channel name must not be empty")
        self.name = name
        self.sent: list[Notification] = []
        self.deliveries: list[DeliveryResult] = []

    @property
    def channel(self) -> str:
        return self.name

    @property
    def messages(self) -> list[Notification]:
        return self.sent

    def send(self, notification: Notification) -> DeliveryResult:
        self.sent.append(notification)
        result = DeliveryResult.delivered(
            notification,
            self.name,
            message_id=f"{self.name}-{len(self.sent)}",
        )
        self.deliveries.append(result)
        return result

    def clear(self) -> None:
        self.sent.clear()
        self.deliveries.clear()


__all__ = [
    "Channel",
    "DeliveryResult",
    "EmailChannel",
    "EmailSender",
    "HMAC_SIGNATURE_HEADER",
    "HttpPoster",
    "InMemoryChannel",
    "Notification",
    "Priority",
    "SlackChannel",
    "WebhookChannel",
]

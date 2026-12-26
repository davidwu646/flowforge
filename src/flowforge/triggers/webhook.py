"""Immutable webhook endpoint models and signature-validating receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..domain.errors import ValidationError
from ..engine.clock import Clock, SystemClock
from .errors import (
    EndpointDisabledError,
    InvalidPayloadError,
    InvalidSignatureError,
    MethodNotAllowedError,
    PayloadTooLargeError,
    ReplayError,
)

DEFAULT_MAX_PAYLOAD_BYTES: int = 1024 * 1024
DEFAULT_TIMESTAMP_TOLERANCE: float = 300.0

SIGNATURE_HEADER: str = "X-Webhook-Signature"
TIMESTAMP_HEADER: str = "X-Webhook-Timestamp"
IDEMPOTENCY_KEY_HEADER: str = "Idempotency-Key"

_SIGNATURE_HEADER_NAMES = (
    SIGNATURE_HEADER.lower(),
    "webhook-signature",
    "x-flowforge-signature",
    "x-hub-signature-256",
    "x-webhook-signature-256",
    "x-signature-256",
    "x-signature",
    "signature",
)
_TIMESTAMP_HEADER_NAMES = (
    TIMESTAMP_HEADER.lower(),
    "webhook-timestamp",
    "x-flowforge-timestamp",
    "x-timestamp",
    "timestamp",
)
_IDEMPOTENCY_HEADER_NAMES = (
    IDEMPOTENCY_KEY_HEADER.lower(),
    "x-idempotency-key",
)


def _validate_non_empty_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"WebhookEndpoint.{field_name} must be a non-empty string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


def _normalize_methods(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        raw_methods: tuple[object, ...] = (value,)
    elif isinstance(value, (bytes, bytearray)) or not isinstance(value, Iterable):
        raise ValidationError(
            "WebhookEndpoint.allowed_methods must be an iterable of HTTP methods",
            details={
                "field": "allowed_methods",
                "value_type": type(value).__name__,
            },
        )
    else:
        raw_methods = tuple(value)

    if not raw_methods:
        raise ValidationError(
            "WebhookEndpoint.allowed_methods must contain at least one method",
            details={"field": "allowed_methods"},
        )

    methods: list[str] = []
    for raw_method in raw_methods:
        if not isinstance(raw_method, str) or not raw_method.strip():
            raise ValidationError(
                "WebhookEndpoint.allowed_methods entries must be non-empty strings",
                details={
                    "field": "allowed_methods",
                    "value_type": type(raw_method).__name__,
                },
            )
        method = raw_method.strip().upper()
        if method not in methods:
            methods.append(method)
    return tuple(methods)


@dataclass(frozen=True, slots=True)
class WebhookEndpoint:
    """Immutable webhook endpoint configuration.

    ``secret`` is held only in memory and excluded from ``repr``. It is still
    used for equality and hashing so endpoints configured with different
    secrets remain distinct values.
    """

    endpoint_id: str
    workflow_id: str
    secret: str = field(default="", repr=False)
    enabled: bool = True
    allowed_methods: tuple[str, ...] = ("POST",)
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
    require_signature: bool = True

    def __post_init__(self) -> None:
        _validate_non_empty_text(self.endpoint_id, field_name="endpoint_id")
        _validate_non_empty_text(self.workflow_id, field_name="workflow_id")
        if not isinstance(self.secret, str):
            raise ValidationError(
                "WebhookEndpoint.secret must be a string",
                details={"field": "secret", "value_type": type(self.secret).__name__},
            )
        if not isinstance(self.enabled, bool):
            raise ValidationError(
                "WebhookEndpoint.enabled must be a boolean",
                details={"field": "enabled", "value_type": type(self.enabled).__name__},
            )
        object.__setattr__(
            self,
            "allowed_methods",
            _normalize_methods(self.allowed_methods),
        )
        if (
            isinstance(self.max_payload_bytes, bool)
            or not isinstance(self.max_payload_bytes, int)
            or self.max_payload_bytes < 1
        ):
            raise ValidationError(
                "WebhookEndpoint.max_payload_bytes must be a positive integer",
                details={
                    "field": "max_payload_bytes",
                    "value": repr(self.max_payload_bytes),
                },
            )
        if not isinstance(self.require_signature, bool):
            raise ValidationError(
                "WebhookEndpoint.require_signature must be a boolean",
                details={
                    "field": "require_signature",
                    "value_type": type(self.require_signature).__name__,
                },
            )


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """Immutable event produced from an accepted webhook request."""

    endpoint_id: str
    workflow_id: str
    received_at: datetime
    payload: Any
    content_type: str
    idempotency_key: str

    def __post_init__(self) -> None:
        _validate_non_empty_text(self.endpoint_id, field_name="endpoint_id")
        _validate_non_empty_text(self.workflow_id, field_name="workflow_id")
        if not isinstance(self.received_at, datetime):
            raise ValidationError(
                "WebhookEvent.received_at must be a timezone-aware datetime",
                details={"field": "received_at"},
            )
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValidationError(
                "WebhookEvent.received_at must be a timezone-aware datetime",
                details={"field": "received_at"},
            )
        if not isinstance(self.content_type, str):
            raise ValidationError(
                "WebhookEvent.content_type must be a string",
                details={"field": "content_type"},
            )
        _validate_non_empty_text(self.idempotency_key, field_name="idempotency_key")


def make_webhook_idempotency_key(endpoint_id: str, raw_body: bytes) -> str:
    """Build a deterministic idempotency key from endpoint ID and raw body."""

    _validate_non_empty_text(endpoint_id, field_name="endpoint_id")
    if not isinstance(raw_body, bytes):
        raise ValidationError(
            "raw_body must be bytes",
            details={"field": "raw_body", "value_type": type(raw_body).__name__},
        )
    digest = hashlib.sha256(
        endpoint_id.encode("utf-8") + b"\x00" + raw_body
    ).hexdigest()
    return f"webhook:{endpoint_id}:{digest}"


class WebhookReceiver:
    """Validate and decode incoming webhook requests."""

    __slots__ = ("_clock", "_require_timestamp", "_timestamp_tolerance")

    def __init__(
        self,
        clock: Clock | Callable[[], datetime] | None = None,
        timestamp_tolerance: float = DEFAULT_TIMESTAMP_TOLERANCE,
        *,
        require_timestamp: bool = False,
    ) -> None:
        if clock is None:
            clock = SystemClock()
        if not callable(clock) and not callable(getattr(clock, "now", None)):
            raise ValidationError(
                "clock must provide now() or be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        if (
            isinstance(timestamp_tolerance, bool)
            or not isinstance(timestamp_tolerance, (int, float))
            or not math.isfinite(float(timestamp_tolerance))
            or float(timestamp_tolerance) < 0.0
        ):
            raise ValidationError(
                "timestamp_tolerance must be a finite non-negative number",
                details={
                    "field": "timestamp_tolerance",
                    "value": repr(timestamp_tolerance),
                },
            )
        if not isinstance(require_timestamp, bool):
            raise ValidationError(
                "require_timestamp must be a boolean",
                details={
                    "field": "require_timestamp",
                    "value_type": type(require_timestamp).__name__,
                },
            )

        self._clock = clock
        self._timestamp_tolerance = float(timestamp_tolerance)
        self._require_timestamp = require_timestamp

    @property
    def timestamp_tolerance(self) -> float:
        """Return the configured replay tolerance in seconds."""

        return self._timestamp_tolerance

    def receive(
        self,
        endpoint: WebhookEndpoint,
        method: str,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> WebhookEvent:
        """Validate a request and convert it into a ``WebhookEvent``."""

        if not isinstance(endpoint, WebhookEndpoint):
            raise ValidationError(
                "endpoint must be a WebhookEndpoint",
                details={"field": "endpoint", "value_type": type(endpoint).__name__},
            )
        if not isinstance(method, str) or not method.strip():
            raise ValidationError(
                "method must be a non-empty string",
                details={"field": "method", "value_type": type(method).__name__},
            )
        if not isinstance(raw_body, bytes):
            raise ValidationError(
                "raw_body must be bytes",
                details={"field": "raw_body", "value_type": type(raw_body).__name__},
            )
        normalized_headers = _normalize_headers(headers)

        if not endpoint.enabled:
            raise EndpointDisabledError(endpoint.endpoint_id)

        normalized_method = method.strip().upper()
        if normalized_method not in endpoint.allowed_methods:
            raise MethodNotAllowedError(normalized_method, endpoint.allowed_methods)

        if len(raw_body) > endpoint.max_payload_bytes:
            raise PayloadTooLargeError(len(raw_body), endpoint.max_payload_bytes)

        received_at = self._now()
        signature = _get_header(normalized_headers, _SIGNATURE_HEADER_NAMES)
        timestamp = _get_header(normalized_headers, _TIMESTAMP_HEADER_NAMES)

        if timestamp is None and self._require_timestamp:
            raise InvalidSignatureError("missing timestamp header")
        self._verify_signature(
            endpoint,
            signature=signature,
            timestamp=timestamp,
            raw_body=raw_body,
            received_at=received_at,
        )

        content_type = normalized_headers.get("content-type", "").strip()
        payload = _parse_payload(content_type, raw_body)
        idempotency_key = _resolve_idempotency_key(
            normalized_headers,
            endpoint_id=endpoint.endpoint_id,
            raw_body=raw_body,
        )
        return WebhookEvent(
            endpoint_id=endpoint.endpoint_id,
            workflow_id=endpoint.workflow_id,
            received_at=received_at,
            payload=payload,
            content_type=content_type,
            idempotency_key=idempotency_key,
        )

    def _verify_signature(
        self,
        endpoint: WebhookEndpoint,
        *,
        signature: str | None,
        timestamp: str | None,
        raw_body: bytes,
        received_at: datetime,
    ) -> None:
        if signature is None:
            if endpoint.require_signature:
                raise InvalidSignatureError("missing signature header")
            return

        if not endpoint.secret:
            raise InvalidSignatureError("endpoint secret is empty")

        stripped_signature = signature.strip()
        prefix = "sha256="
        if not stripped_signature.lower().startswith(prefix):
            raise InvalidSignatureError("signature header must use sha256=<hex> format")
        provided_hex = stripped_signature[len(prefix) :]

        signed_content = raw_body
        stripped_timestamp: str | None = None
        if timestamp is not None:
            stripped_timestamp = timestamp.strip()
            if not stripped_timestamp:
                raise InvalidSignatureError("timestamp header is empty")
            signed_content = stripped_timestamp.encode("utf-8") + b"." + raw_body

        expected_hex = hmac.new(
            endpoint.secret.encode("utf-8"),
            signed_content,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(
            provided_hex.lower().encode("utf-8"),
            expected_hex.encode("ascii"),
        ):
            raise InvalidSignatureError("signature mismatch")

        if stripped_timestamp is not None:
            self._validate_timestamp(stripped_timestamp, received_at=received_at)

    def _validate_timestamp(self, timestamp: str, *, received_at: datetime) -> None:
        try:
            timestamp_seconds = float(timestamp)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(timestamp)
            except ValueError as exc:
                raise InvalidSignatureError(
                    "timestamp must be a Unix timestamp or ISO-8601 datetime"
                ) from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise InvalidSignatureError(
                    "timestamp must be a timezone-aware ISO-8601 datetime"
                ) from None
            timestamp_seconds = parsed.timestamp()
        if not math.isfinite(timestamp_seconds):
            raise InvalidSignatureError("timestamp must be a finite Unix timestamp")

        skew = abs(received_at.timestamp() - timestamp_seconds)
        if skew > self._timestamp_tolerance:
            raise ReplayError(
                timestamp=timestamp,
                received_at=received_at.astimezone(timezone.utc).isoformat(),
                tolerance_seconds=self._timestamp_tolerance,
            )

    def _now(self) -> datetime:
        clock = self._clock
        if callable(getattr(clock, "now", None)):
            now = clock.now()  # type: ignore[union-attr]
        else:
            now = clock()  # type: ignore[operator]
        if not isinstance(now, datetime):
            raise ValidationError(
                "clock must return a timezone-aware datetime",
                details={"field": "clock", "value_type": type(now).__name__},
            )
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValidationError(
                "clock must return a timezone-aware datetime",
                details={"field": "clock", "value": now.isoformat()},
            )
        return now


def _normalize_headers(headers: object) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        raise ValidationError(
            "headers must be a mapping",
            details={"field": "headers", "value_type": type(headers).__name__},
        )
    normalized: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValidationError(
                "header names and values must be strings",
                details={"field": "headers"},
            )
        normalized[key.lower()] = value
    return normalized


def _get_header(headers: Mapping[str, str], names: tuple[str, ...]) -> str | None:
    for name in names:
        if name in headers:
            return headers[name]
    return None


def _is_json_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return (
        media_type in {"application/json", "text/json"}
        or media_type.endswith("+json")
    )


def _parse_payload(content_type: str, raw_body: bytes) -> Any:
    if _is_json_content_type(content_type):
        try:
            return json.loads(raw_body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise InvalidPayloadError(content_type, str(exc)) from exc
    return raw_body.decode("utf-8", errors="replace")


def _resolve_idempotency_key(
    headers: Mapping[str, str],
    *,
    endpoint_id: str,
    raw_body: bytes,
) -> str:
    supplied = _get_header(headers, _IDEMPOTENCY_HEADER_NAMES)
    if supplied is not None and supplied.strip():
        return supplied.strip()
    return make_webhook_idempotency_key(endpoint_id, raw_body)


__all__ = [
    "DEFAULT_MAX_PAYLOAD_BYTES",
    "DEFAULT_TIMESTAMP_TOLERANCE",
    "IDEMPOTENCY_KEY_HEADER",
    "SIGNATURE_HEADER",
    "TIMESTAMP_HEADER",
    "WebhookEndpoint",
    "WebhookEvent",
    "WebhookReceiver",
    "make_webhook_idempotency_key",
]

"""Structured errors for outbound webhook delivery."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


def _redact_url(url: object) -> str:
    if not isinstance(url, str):
        return repr(url)
    if "://" not in url or "@" not in url.split("://", 1)[1].split("/", 1)[0]:
        return url
    scheme, rest = url.split("://", 1)
    authority = rest.split("/", 1)[0]
    host = authority.rsplit("@", 1)[-1]
    suffix = rest[len(authority):]
    return f"{scheme}://***@{host}{suffix}"


class WebhookError(FlowForgeError):
    """Base class for all webhook subsystem failures."""

    code = "WEBHOOK_ERROR"


class WebhookValidationError(WebhookError, ValueError):
    """Raised when webhook input or persisted state fails validation."""

    code = "WEBHOOK_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged = dict(details) if details is not None else {}
        if field is not None:
            merged.setdefault("field", field)
        if reason is not None:
            merged.setdefault("reason", reason)
        super().__init__(message, details=merged)


class InvalidWebhookUrlError(WebhookValidationError):
    """Raised when a webhook endpoint URL is malformed or unsafe."""

    code = "INVALID_WEBHOOK_URL"

    def __init__(self, url: object, *, reason: str) -> None:
        self.url = _redact_url(url)
        self.reason = reason
        super().__init__(
            f"Invalid webhook URL ({reason})",
            field="url",
            reason=reason,
            details={"url": self.url, "reason": reason},
        )


class InvalidEndpointError(WebhookValidationError):
    """Raised when an endpoint definition or operation is invalid."""

    code = "INVALID_WEBHOOK_ENDPOINT"

    def __init__(self, endpoint_id: object, *, reason: str, message: str | None = None) -> None:
        self.endpoint_id = str(endpoint_id)
        self.reason = reason
        super().__init__(
            message or f"Invalid webhook endpoint {self.endpoint_id!r}: {reason}",
            field="endpoint_id",
            reason=reason,
            details={"endpoint_id": self.endpoint_id, "reason": reason},
        )


class InvalidEventPatternError(WebhookValidationError):
    """Raised when an event type or subscription pattern is malformed."""

    code = "INVALID_EVENT_PATTERN"

    def __init__(self, pattern: object, *, reason: str) -> None:
        self.pattern = pattern
        self.reason = reason
        super().__init__(
            f"Invalid webhook event pattern {pattern!r}: {reason}",
            field="event_patterns",
            reason=reason,
            details={"pattern": repr(pattern), "reason": reason},
        )


class InvalidHeaderError(WebhookValidationError):
    """Raised when custom webhook headers are malformed or unsafe."""

    code = "INVALID_WEBHOOK_HEADER"

    def __init__(self, header: object, *, reason: str) -> None:
        self.header = header if isinstance(header, str) else repr(header)
        self.reason = reason
        super().__init__(
            f"Invalid webhook header {self.header!r}: {reason}",
            field="headers",
            reason=reason,
            details={"header": self.header, "reason": reason},
        )


class SignatureError(WebhookError):
    """Raised when an incoming webhook signature cannot be verified."""

    code = "WEBHOOK_SIGNATURE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_signature",
        timestamp: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.timestamp = timestamp
        merged = dict(details) if details is not None else {}
        merged.setdefault("reason", reason)
        if timestamp is not None:
            merged.setdefault("timestamp", timestamp)
        super().__init__(message, details=merged)


class DeliveryError(WebhookError, RuntimeError):
    """Raised by transports to report a webhook delivery failure."""

    code = "WEBHOOK_DELIVERY_ERROR"

    def __init__(
        self,
        message: str,
        *,
        endpoint_id: str | None = None,
        status_code: int | None = None,
        retryable: bool = True,
        reason: str = "delivery_failed",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.endpoint_id = endpoint_id
        self.status_code = status_code
        self.retryable = retryable
        self.reason = reason
        merged = dict(details) if details is not None else {}
        merged.setdefault("reason", reason)
        if endpoint_id is not None:
            merged.setdefault("endpoint_id", endpoint_id)
        if status_code is not None:
            merged.setdefault("status_code", status_code)
        super().__init__(message, details=merged)


class CircuitOpenError(WebhookError):
    """Raised when an endpoint circuit breaker rejects a delivery."""

    code = "WEBHOOK_CIRCUIT_OPEN"

    def __init__(
        self,
        endpoint_id: str,
        *,
        retry_after_seconds: float,
        open_until: Any = None,
        reason: str = "circuit_open",
    ) -> None:
        self.endpoint_id = endpoint_id
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        self.retry_after = self.retry_after_seconds
        self.open_until = open_until
        self.reason = reason
        details: dict[str, Any] = {
            "endpoint_id": endpoint_id,
            "retry_after_seconds": self.retry_after_seconds,
            "reason": reason,
        }
        if open_until is not None:
            details["open_until"] = open_until.isoformat() if hasattr(open_until, "isoformat") else open_until
        super().__init__(
            f"Circuit breaker is open for webhook endpoint {endpoint_id!r}",
            details=details,
        )


class PayloadTooLargeError(WebhookError):
    """Raised when an event payload exceeds the configured byte limit."""

    code = "WEBHOOK_PAYLOAD_TOO_LARGE"

    def __init__(self, size_bytes: int, max_bytes: int) -> None:
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes
        super().__init__(
            f"Webhook payload is {size_bytes} bytes; maximum is {max_bytes} bytes",
            details={"size_bytes": size_bytes, "max_bytes": max_bytes},
        )


class WebhookNotFoundError(WebhookError):
    """Base class for missing webhook resources."""

    code = "WEBHOOK_NOT_FOUND"


class EndpointNotFoundError(WebhookNotFoundError):
    """Raised when an endpoint ID is not registered."""

    code = "WEBHOOK_ENDPOINT_NOT_FOUND"

    def __init__(self, endpoint_id: object) -> None:
        self.endpoint_id = str(endpoint_id)
        super().__init__(
            f"Webhook endpoint {self.endpoint_id!r} was not found",
            details={"endpoint_id": self.endpoint_id},
        )


class DeliveryNotFoundError(WebhookNotFoundError):
    """Raised when a delivery ID is not present in the delivery store."""

    code = "WEBHOOK_DELIVERY_NOT_FOUND"

    def __init__(self, delivery_id: object) -> None:
        self.delivery_id = str(delivery_id)
        super().__init__(
            f"Webhook delivery {self.delivery_id!r} was not found",
            details={"delivery_id": self.delivery_id},
        )


class DuplicateEndpointError(WebhookError):
    """Raised when an endpoint ID is registered more than once."""

    code = "DUPLICATE_WEBHOOK_ENDPOINT"

    def __init__(self, endpoint_id: object) -> None:
        self.endpoint_id = str(endpoint_id)
        super().__init__(
            f"Webhook endpoint {self.endpoint_id!r} already exists",
            details={"endpoint_id": self.endpoint_id},
        )


class SecretNotFoundError(WebhookError):
    """Raised when a referenced signing secret ID cannot be resolved.

    Only the non-secret identifier is retained and included in the error.
    """

    code = "WEBHOOK_SECRET_NOT_FOUND"

    def __init__(self, secret_id: object) -> None:
        self.secret_id = str(secret_id)
        super().__init__(
            f"Webhook signing secret {self.secret_id!r} was not found",
            details={"secret_id": self.secret_id},
        )


class WebhookStateError(WebhookError):
    """Raised when exported webhook state is malformed or inconsistent."""

    code = "WEBHOOK_STATE_INVALID"

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_state",
        field: str | None = None,
        cause: Exception | None = None,
    ) -> None:
        self.reason = reason
        self.field = field
        self.cause = cause
        details: dict[str, Any] = {"reason": reason}
        if field is not None:
            details["field"] = field
        if cause is not None and hasattr(cause, "code"):
            details["cause_code"] = cause.code
        super().__init__(message, details=details)


StateImportError = WebhookStateError
InvalidUrlError = InvalidWebhookUrlError
InvalidSecretError = WebhookValidationError


__all__ = [
    "CircuitOpenError",
    "DeliveryError",
    "DeliveryNotFoundError",
    "DuplicateEndpointError",
    "EndpointNotFoundError",
    "InvalidEndpointError",
    "InvalidEventPatternError",
    "InvalidHeaderError",
    "InvalidSecretError",
    "InvalidUrlError",
    "InvalidWebhookUrlError",
    "PayloadTooLargeError",
    "SecretNotFoundError",
    "SignatureError",
    "StateImportError",
    "WebhookError",
    "WebhookNotFoundError",
    "WebhookStateError",
    "WebhookValidationError",
]

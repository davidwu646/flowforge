"""Structured errors raised by FlowForge trigger components."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..domain.errors import FlowForgeError


class WebhookError(FlowForgeError):
    """Base class for errors raised while receiving webhook requests."""

    code = "WEBHOOK_ERROR"


class EndpointDisabledError(WebhookError):
    """Raised when a request targets a disabled webhook endpoint."""

    code = "ENDPOINT_DISABLED"

    def __init__(self, endpoint_id: str) -> None:
        self.endpoint_id = endpoint_id
        super().__init__(
            f"Webhook endpoint {endpoint_id!r} is disabled",
            details={"endpoint_id": endpoint_id},
        )


class MethodNotAllowedError(WebhookError):
    """Raised when the HTTP method is not enabled for an endpoint."""

    code = "METHOD_NOT_ALLOWED"

    def __init__(self, method: str, allowed_methods: Sequence[str]) -> None:
        self.method = method
        self.allowed_methods = tuple(allowed_methods)
        super().__init__(
            f"Method {method!r} is not allowed for this webhook endpoint",
            details={
                "method": method,
                "allowed_methods": list(self.allowed_methods),
            },
        )


class PayloadTooLargeError(WebhookError):
    """Raised when a webhook body exceeds the endpoint's configured limit."""

    code = "PAYLOAD_TOO_LARGE"

    def __init__(self, size: int, max_payload_bytes: int) -> None:
        self.size = size
        self.max_payload_bytes = max_payload_bytes
        super().__init__(
            f"Webhook payload is {size} bytes, exceeding the {max_payload_bytes}-byte limit",
            details={
                "size": size,
                "max_payload_bytes": max_payload_bytes,
            },
        )


class InvalidSignatureError(WebhookError):
    """Raised when a webhook signature is missing, malformed, or invalid."""

    code = "INVALID_SIGNATURE"

    def __init__(self, reason: str = "invalid signature") -> None:
        self.reason = reason
        super().__init__(
            f"Webhook signature validation failed: {reason}",
            details={"reason": reason},
        )


class ReplayError(WebhookError):
    """Raised when a webhook timestamp falls outside the replay tolerance."""

    code = "REPLAY_ERROR"

    def __init__(
        self,
        *,
        timestamp: str,
        received_at: str,
        tolerance_seconds: float,
    ) -> None:
        self.timestamp = timestamp
        self.received_at = received_at
        self.tolerance_seconds = tolerance_seconds
        details: dict[str, Any] = {
            "timestamp": timestamp,
            "received_at": received_at,
            "tolerance_seconds": tolerance_seconds,
        }
        super().__init__(
            "Webhook timestamp is outside the allowed replay window",
            details=details,
        )


class InvalidPayloadError(WebhookError, ValueError):
    """Raised when a JSON webhook body cannot be decoded or parsed."""

    code = "INVALID_PAYLOAD"

    def __init__(self, content_type: str, reason: str = "invalid JSON payload") -> None:
        self.content_type = content_type
        self.reason = reason
        super().__init__(
            f"Invalid webhook payload for content type {content_type!r}: {reason}",
            details={"content_type": content_type, "reason": reason},
        )


__all__ = [
    "EndpointDisabledError",
    "InvalidPayloadError",
    "InvalidSignatureError",
    "MethodNotAllowedError",
    "PayloadTooLargeError",
    "ReplayError",
    "WebhookError",
]

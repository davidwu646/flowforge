"""Notification channels, routing, templating, quiet hours, and deduplication."""

from .channels import (
    HMAC_SIGNATURE_HEADER,
    Channel,
    DeliveryResult,
    EmailChannel,
    EmailSender,
    HttpPoster,
    InMemoryChannel,
    Notification,
    Priority,
    SlackChannel,
    WebhookChannel,
)
from .service import Clock, NotificationService, QuietHours, SendSummary, render

__all__ = [
    "Channel",
    "Clock",
    "DeliveryResult",
    "EmailChannel",
    "EmailSender",
    "HMAC_SIGNATURE_HEADER",
    "HttpPoster",
    "InMemoryChannel",
    "Notification",
    "NotificationService",
    "Priority",
    "QuietHours",
    "SendSummary",
    "SlackChannel",
    "WebhookChannel",
    "render",
]

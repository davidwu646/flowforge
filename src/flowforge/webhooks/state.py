"""JSON-compatible webhook state encoding and strict validation."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from ._validation import validate_identifier, validate_webhook_url
from .errors import SecretNotFoundError, WebhookStateError, WebhookValidationError
from .models import Delivery, WebhookEndpoint, WebhookEvent
from .retry import RetryPolicy

STATE_FORMAT = "flowforge.webhooks.state"
STATE_SCHEMA_VERSION = 1


def decode_state(state: Mapping[str, Any] | str | bytes | bytearray) -> Mapping[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise WebhookStateError(
                    f"Webhook state contains duplicate JSON key {key!r}",
                    reason="duplicate_key",
                )
            result[key] = value
        return result

    if isinstance(state, Mapping):
        return state
    if isinstance(state, (bytes, bytearray)):
        try:
            text = bytes(state).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WebhookStateError(
                "Webhook state must be UTF-8 JSON",
                reason="invalid_encoding",
                cause=exc,
            ) from exc
    elif isinstance(state, str):
        text = state
    else:
        raise WebhookStateError(
            "Webhook state must be a mapping or JSON text",
            reason="invalid_type",
        )
    try:
        decoded = json.loads(text, object_pairs_hook=reject_duplicates)
    except WebhookStateError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise WebhookStateError(
            "Webhook state is not valid JSON",
            reason="invalid_json",
            cause=exc,
        ) from exc
    if not isinstance(decoded, Mapping):
        raise WebhookStateError(
            "Webhook state root must be a JSON object",
            reason="invalid_root",
        )
    return decoded


def build_state(
    *,
    endpoints: tuple[WebhookEndpoint, ...],
    events: tuple[WebhookEvent, ...],
    deliveries: tuple[Delivery, ...],
    secret_ids: list[str],
    retry_policy: RetryPolicy,
) -> dict[str, Any]:
    return {
        "format": STATE_FORMAT,
        "version": STATE_SCHEMA_VERSION,
        "endpoints": [endpoint.to_dict() for endpoint in endpoints],
        "events": [event.to_dict() for event in events],
        "deliveries": [delivery.to_dict() for delivery in deliveries],
        "secret_ids": secret_ids,
        "retry_policy": retry_policy.to_dict(),
    }


def parse_state(
    state: Mapping[str, Any] | str | bytes | bytearray,
    *,
    secret_getter: Callable[[str], str],
    allow_private_networks: bool,
) -> tuple[
    tuple[WebhookEndpoint, ...],
    tuple[WebhookEvent, ...],
    tuple[Delivery, ...],
    tuple[str, ...],
    RetryPolicy | None,
]:
    parsed = decode_state(state)
    allowed_top = {
        "format",
        "version",
        "endpoints",
        "events",
        "deliveries",
        "secret_ids",
        "retry_policy",
    }
    unknown = sorted(set(parsed) - allowed_top)
    if unknown:
        raise WebhookStateError(
            f"Webhook state contains unknown field {unknown[0]!r}",
            reason="unknown_field",
            field=unknown[0],
        )
    if parsed.get("format") != STATE_FORMAT:
        raise WebhookStateError(
            "Unsupported webhook state format",
            reason="unsupported_format",
            field="format",
        )
    version = parsed.get("version")
    if isinstance(version, bool) or version != STATE_SCHEMA_VERSION:
        raise WebhookStateError(
            "Unsupported webhook state version",
            reason="unsupported_version",
            field="version",
        )
    raw_endpoints = parsed.get("endpoints")
    raw_events = parsed.get("events")
    raw_deliveries = parsed.get("deliveries")
    raw_secret_ids = parsed.get("secret_ids", [])
    if not isinstance(raw_endpoints, list):
        raise WebhookStateError(
            "Webhook state endpoints must be a list",
            reason="invalid_endpoints",
            field="endpoints",
        )
    if not isinstance(raw_events, list):
        raise WebhookStateError(
            "Webhook state events must be a list",
            reason="invalid_events",
            field="events",
        )
    if not isinstance(raw_deliveries, list):
        raise WebhookStateError(
            "Webhook state deliveries must be a list",
            reason="invalid_deliveries",
            field="deliveries",
        )
    if not isinstance(raw_secret_ids, list) or not all(
        isinstance(item, str) for item in raw_secret_ids
    ):
        raise WebhookStateError(
            "Webhook state secret_ids must be a list of strings",
            reason="invalid_secret_ids",
            field="secret_ids",
        )
    secret_ids: list[str] = []
    for secret_id in raw_secret_ids:
        try:
            normalized = validate_identifier(secret_id, field_name="secret_id")
        except WebhookValidationError as exc:
            raise WebhookStateError(
                "Webhook state contains an invalid secret ID",
                reason="invalid_secret_id",
                field="secret_ids",
                cause=exc,
            ) from exc
        if normalized in secret_ids:
            raise WebhookStateError(
                f"Duplicate secret ID {normalized!r} in webhook state",
                reason="duplicate_secret_id",
                field="secret_ids",
            )
        secret_ids.append(normalized)

    endpoints: list[WebhookEndpoint] = []
    seen_endpoint_ids: set[str] = set()
    for raw in raw_endpoints:
        try:
            endpoint = WebhookEndpoint.from_dict(raw)
            validate_webhook_url(
                endpoint.url,
                allow_private_networks=allow_private_networks,
            )
        except WebhookValidationError as exc:
            raise WebhookStateError(
                f"Invalid endpoint in webhook state: {getattr(exc, 'message', str(exc))}",
                reason="invalid_endpoint",
                field="endpoints",
                cause=exc,
            ) from exc
        if endpoint.id in seen_endpoint_ids:
            raise WebhookStateError(
                f"Duplicate endpoint ID {endpoint.id!r} in webhook state",
                reason="duplicate_endpoint",
                field="endpoints",
            )
        seen_endpoint_ids.add(endpoint.id)
        endpoints.append(endpoint)

    events: list[WebhookEvent] = []
    seen_event_ids: set[str] = set()
    for raw in raw_events:
        try:
            event = WebhookEvent.from_dict(raw)
        except WebhookValidationError as exc:
            raise WebhookStateError(
                f"Invalid event in webhook state: {getattr(exc, 'message', str(exc))}",
                reason="invalid_event",
                field="events",
                cause=exc,
            ) from exc
        if event.id in seen_event_ids:
            raise WebhookStateError(
                f"Duplicate event ID {event.id!r} in webhook state",
                reason="duplicate_event",
                field="events",
            )
        seen_event_ids.add(event.id)
        events.append(event)

    deliveries: list[Delivery] = []
    seen_delivery_ids: set[str] = set()
    for raw in raw_deliveries:
        try:
            delivery = Delivery.from_dict(raw)
        except WebhookValidationError as exc:
            raise WebhookStateError(
                f"Invalid delivery in webhook state: {getattr(exc, 'message', str(exc))}",
                reason="invalid_delivery",
                field="deliveries",
                cause=exc,
            ) from exc
        if delivery.id in seen_delivery_ids:
            raise WebhookStateError(
                f"Duplicate delivery ID {delivery.id!r} in webhook state",
                reason="duplicate_delivery",
                field="deliveries",
            )
        if delivery.endpoint_id not in seen_endpoint_ids:
            raise WebhookStateError(
                f"Delivery {delivery.id!r} references unknown endpoint {delivery.endpoint_id!r}",
                reason="unknown_endpoint_reference",
                field="deliveries",
            )
        if delivery.event_id not in seen_event_ids:
            raise WebhookStateError(
                f"Delivery {delivery.id!r} references unknown event {delivery.event_id!r}",
                reason="unknown_event_reference",
                field="deliveries",
            )
        seen_delivery_ids.add(delivery.id)
        deliveries.append(delivery)

    referenced: set[str] = set()
    for endpoint in endpoints:
        referenced.add(endpoint.secret_id)
        if endpoint.previous_secret_id is not None:
            referenced.add(endpoint.previous_secret_id)
    missing_declared = sorted(referenced - set(secret_ids))
    if missing_declared:
        raise WebhookStateError(
            f"Webhook state is missing secret ID {missing_declared[0]!r}",
            reason="missing_secret_id",
            field="secret_ids",
        )
    for secret_id in secret_ids:
        try:
            secret_getter(secret_id)
        except SecretNotFoundError as exc:
            raise WebhookStateError(
                f"Webhook secret {secret_id!r} is not present in the secret store",
                reason="missing_secret",
                field="secret_ids",
                cause=exc,
            ) from exc

    retry_policy: RetryPolicy | None = None
    raw_policy = parsed.get("retry_policy")
    if raw_policy is not None:
        try:
            retry_policy = RetryPolicy.from_dict(raw_policy)
        except WebhookValidationError as exc:
            raise WebhookStateError(
                "Invalid retry_policy in webhook state",
                reason="invalid_retry_policy",
                field="retry_policy",
                cause=exc,
            ) from exc
    return (
        tuple(endpoints),
        tuple(events),
        tuple(deliveries),
        tuple(secret_ids),
        retry_policy,
    )


__all__ = [
    "STATE_FORMAT",
    "STATE_SCHEMA_VERSION",
    "build_state",
    "decode_state",
    "parse_state",
]

"""Immutable models for webhook endpoints, events, attempts, and deliveries."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ._validation import (
    MAX_ERROR_LENGTH,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    MAX_RESPONSE_EXCERPT_LENGTH,
    canonical_json_bytes,
    ensure_utc,
    normalize_json_value,
    truncate_text,
    utc_now,
    validate_bool,
    validate_event_pattern,
    validate_event_type,
    validate_headers,
    validate_identifier,
    validate_max_attempts,
    validate_payload,
    validate_timeout,
    validate_webhook_url,
)
from .errors import (
    InvalidEndpointError,
    InvalidEventPatternError,
    WebhookValidationError,
)


class DeliveryStatus(StrEnum):
    """Lifecycle state of one endpoint delivery."""

    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD = "dead"


class CircuitState(StrEnum):
    """State of a per-endpoint circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def _timestamp_to_iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _parse_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise WebhookValidationError(
            f"{field_name} must be an ISO-8601 timestamp string",
            field=field_name,
            reason="invalid_datetime",
        )
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise WebhookValidationError(
            f"{field_name} must be an ISO-8601 timestamp string",
            field=field_name,
            reason="invalid_datetime",
        ) from None
    return ensure_utc(parsed, field_name=field_name)


def _require_known_fields(raw: Mapping[str, Any], cls: type[Any], *, field_name: str) -> None:
    allowed = {item.name for item in fields(cls)}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise WebhookValidationError(
            f"{field_name} contains unknown field {unknown[0]!r}",
            field=field_name,
            reason="unknown_field",
        )


def event_pattern_matches(pattern: str, event_type: str) -> bool:
    """Return whether *pattern* matches *event_type* using ``*`` wildcards."""

    normalized_pattern = validate_event_pattern(pattern)
    try:
        normalized_event = validate_event_type(event_type)
    except InvalidEventPatternError:
        return False
    regex = "^" + ".*".join(re.escape(part) for part in normalized_pattern.split("*")) + "$"
    return re.match(regex, normalized_event) is not None


def event_matches(patterns: object, event_type: str) -> bool:
    """Return whether any pattern in *patterns* matches *event_type*."""

    if isinstance(patterns, str) or not hasattr(patterns, "__iter__"):
        raise WebhookValidationError(
            "event patterns must be an iterable of strings",
            field="event_patterns",
            reason="invalid_patterns",
        )
    try:
        normalized_event = validate_event_type(event_type)
    except InvalidEventPatternError:
        return False
    return any(event_pattern_matches(pattern, normalized_event) for pattern in patterns)  # type: ignore[union-attr]


@dataclass(frozen=True, slots=True)
class WebhookEndpoint:
    """Immutable endpoint registration. Secrets are referenced by ID only."""

    id: str
    tenant_id: str
    url: str
    event_patterns: tuple[str, ...] = ("*",)
    secret_id: str = ""
    enabled: bool = True
    created_at: datetime = field(default_factory=utc_now)
    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    timeout_seconds: float = 10.0
    max_attempts: int = 5
    previous_secret_id: str | None = None
    rotation_until: datetime | None = None

    def __post_init__(self) -> None:
        endpoint_id = validate_identifier(self.id, field_name="id")
        tenant_id = validate_identifier(self.tenant_id, field_name="tenant_id")
        url = validate_webhook_url(self.url, allow_private_networks=True)
        if isinstance(self.event_patterns, str) or not hasattr(self.event_patterns, "__iter__"):
            raise InvalidEndpointError(endpoint_id, reason="invalid_event_patterns")
        patterns: list[str] = []
        for pattern in self.event_patterns:
            validated = validate_event_pattern(pattern)
            if validated not in patterns:
                patterns.append(validated)
        if not patterns:
            raise InvalidEndpointError(endpoint_id, reason="missing_event_patterns")
        secret_id = self.secret_id
        if not secret_id:
            raise InvalidEndpointError(endpoint_id, reason="missing_secret_id")
        secret_id = validate_identifier(secret_id, field_name="secret_id")
        enabled = validate_bool(self.enabled, field_name="enabled")
        created_at = ensure_utc(self.created_at, field_name="created_at")
        headers = validate_headers(self.headers)
        timeout_seconds = validate_timeout(self.timeout_seconds)
        max_attempts = validate_max_attempts(self.max_attempts)
        previous_secret_id = self.previous_secret_id
        if previous_secret_id is not None:
            previous_secret_id = validate_identifier(
                previous_secret_id,
                field_name="previous_secret_id",
            )
            if previous_secret_id == secret_id:
                raise InvalidEndpointError(endpoint_id, reason="previous_secret_must_differ")
        rotation_until = self.rotation_until
        if rotation_until is not None:
            rotation_until = ensure_utc(rotation_until, field_name="rotation_until")
        if previous_secret_id is not None and rotation_until is None:
            raise InvalidEndpointError(endpoint_id, reason="rotation_until_required")
        object.__setattr__(self, "id", endpoint_id)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "event_patterns", tuple(patterns))
        object.__setattr__(self, "secret_id", secret_id)
        object.__setattr__(self, "enabled", enabled)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "headers", headers)
        object.__setattr__(self, "timeout_seconds", timeout_seconds)
        object.__setattr__(self, "max_attempts", max_attempts)
        object.__setattr__(self, "previous_secret_id", previous_secret_id)
        object.__setattr__(self, "rotation_until", rotation_until)

    @property
    def event_types(self) -> tuple[str, ...]:
        """Alias for :attr:`event_patterns`."""

        return self.event_patterns

    @property
    def secret_reference_id(self) -> str:
        """Alias for :attr:`secret_id`."""

        return self.secret_id

    @property
    def secret_ref(self) -> str:
        return self.secret_id

    @property
    def custom_headers(self) -> Mapping[str, str]:
        return self.headers

    def matches(self, event_type: str, *, tenant_id: str | None = None) -> bool:
        if not self.enabled:
            return False
        if tenant_id is not None and tenant_id != self.tenant_id:
            return False
        return event_matches(self.event_patterns, event_type)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "url": self.url,
            "event_patterns": list(self.event_patterns),
            "secret_id": self.secret_id,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat(),
            "headers": dict(self.headers),
            "timeout_seconds": self.timeout_seconds,
            "max_attempts": self.max_attempts,
            "previous_secret_id": self.previous_secret_id,
            "rotation_until": _timestamp_to_iso(self.rotation_until),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WebhookEndpoint:
        if not isinstance(raw, Mapping):
            raise WebhookValidationError(
                "endpoint state must be an object",
                field="endpoints",
                reason="not_a_mapping",
            )
        _require_known_fields(raw, cls, field_name="endpoint")
        raw_patterns = raw.get("event_patterns", ())
        if not isinstance(raw_patterns, (list, tuple)):
            raise WebhookValidationError(
                "endpoint event_patterns must be a list",
                field="endpoints",
                reason="invalid_event_patterns",
            )
        raw_created_at = raw.get("created_at")
        if raw_created_at is not None and not isinstance(raw_created_at, str):
            raise WebhookValidationError(
                "endpoint created_at must be an ISO-8601 timestamp string",
                field="endpoints",
                reason="invalid_datetime",
            )
        try:
            return cls(
                id=raw.get("id"),  # type: ignore[arg-type]
                tenant_id=raw.get("tenant_id"),  # type: ignore[arg-type]
                url=raw.get("url"),  # type: ignore[arg-type]
                event_patterns=tuple(raw_patterns),
                secret_id=raw.get("secret_id"),  # type: ignore[arg-type]
                enabled=raw.get("enabled", True),
                created_at=(
                    utc_now()
                    if raw_created_at in (None, "")
                    else _parse_datetime(raw_created_at, field_name="created_at")
                ),
                headers=raw.get("headers", {}),
                timeout_seconds=raw.get("timeout_seconds", 10.0),
                max_attempts=raw.get("max_attempts", 5),
                previous_secret_id=raw.get("previous_secret_id"),
                rotation_until=(
                    None
                    if raw.get("rotation_until") is None
                    else _parse_datetime(raw.get("rotation_until"), field_name="rotation_until")
                ),
            )
        except InvalidEndpointError:
            raise
        except WebhookValidationError as exc:
            if exc.field == "endpoints":
                raise
            raise WebhookValidationError(
                f"Invalid endpoint state: {exc.message}",
                field="endpoints",
                reason=exc.reason or "invalid_endpoint",
            ) from exc


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """Immutable event to fan out to subscribed endpoints."""

    id: str
    type: str
    tenant_id: str
    payload: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    occurred_at: datetime = field(default_factory=utc_now)
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        event_id = validate_identifier(self.id, field_name="id")
        event_type = validate_event_type(self.type)
        tenant_id = validate_identifier(self.tenant_id, field_name="tenant_id")
        payload = validate_payload(self.payload)
        occurred_at = ensure_utc(self.occurred_at, field_name="occurred_at")
        idempotency_key = self.idempotency_key
        if idempotency_key is not None:
            if (
                not isinstance(idempotency_key, str)
                or not idempotency_key
                or len(idempotency_key) > MAX_IDEMPOTENCY_KEY_LENGTH
                or any(ord(char) < 32 or ord(char) == 127 for char in idempotency_key)
            ):
                raise WebhookValidationError(
                    "idempotency_key must be a non-empty printable string",
                    field="idempotency_key",
                    reason="invalid_idempotency_key",
                )
        object.__setattr__(self, "id", event_id)
        object.__setattr__(self, "type", event_type)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "occurred_at", occurred_at)
        object.__setattr__(self, "idempotency_key", idempotency_key)

    def to_payload(self) -> dict[str, Any]:
        normalized = normalize_json_value(dict(self.payload), field_name="payload")
        return {
            "id": self.id,
            "type": self.type,
            "tenant_id": self.tenant_id,
            "payload": normalized,
            "occurred_at": self.occurred_at.isoformat(),
            "idempotency_key": self.idempotency_key,
        }

    def to_canonical_body(self) -> bytes:
        return canonical_json_bytes(self.to_payload(), field_name="event")

    def to_dict(self) -> dict[str, Any]:
        return self.to_payload()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WebhookEvent:
        if not isinstance(raw, Mapping):
            raise WebhookValidationError(
                "event must be an object",
                field="event",
                reason="not_a_mapping",
            )
        _require_known_fields(raw, cls, field_name="event")
        return cls(
            id=raw.get("id"),  # type: ignore[arg-type]
            type=raw.get("type"),  # type: ignore[arg-type]
            tenant_id=raw.get("tenant_id"),  # type: ignore[arg-type]
            payload=raw.get("payload", {}),
            occurred_at=(
                utc_now()
                if raw.get("occurred_at") in (None, "")
                else _parse_datetime(raw.get("occurred_at"), field_name="occurred_at")
            ),
            idempotency_key=raw.get("idempotency_key"),
        )


@dataclass(frozen=True, slots=True)
class DeliveryAttempt:
    """Immutable record of one webhook transport attempt."""

    number: int
    started_at: datetime
    finished_at: datetime
    status_code: int | None = None
    error: str | None = None
    response_excerpt: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.number, bool) or not isinstance(self.number, int) or self.number < 1:
            raise WebhookValidationError(
                "attempt number must be a positive integer",
                field="number",
                reason="invalid_attempt_number",
            )
        started_at = ensure_utc(self.started_at, field_name="started_at")
        finished_at = ensure_utc(self.finished_at, field_name="finished_at")
        if finished_at < started_at:
            raise WebhookValidationError(
                "finished_at must not precede started_at",
                field="finished_at",
                reason="invalid_time_range",
            )
        status_code = self.status_code
        if status_code is not None and (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or not 100 <= status_code <= 599
        ):
            raise WebhookValidationError(
                "status_code must be between 100 and 599 or None",
                field="status_code",
                reason="invalid_status_code",
            )
        error = self.error
        if error is not None:
            if not isinstance(error, str):
                error = str(error)
            error = error[:MAX_ERROR_LENGTH]
        excerpt = truncate_text(self.response_excerpt, MAX_RESPONSE_EXCERPT_LENGTH)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "status_code", status_code)
        object.__setattr__(self, "error", error)
        object.__setattr__(self, "response_excerpt", excerpt)

    @property
    def succeeded(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "status_code": self.status_code,
            "error": self.error,
            "response_excerpt": self.response_excerpt,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DeliveryAttempt:
        _require_known_fields(raw, cls, field_name="attempt")
        return cls(
            number=raw.get("number"),  # type: ignore[arg-type]
            started_at=_parse_datetime(raw.get("started_at"), field_name="started_at"),
            finished_at=_parse_datetime(raw.get("finished_at"), field_name="finished_at"),
            status_code=raw.get("status_code"),
            error=raw.get("error"),
            response_excerpt=raw.get("response_excerpt", ""),
        )


@dataclass(frozen=True, slots=True)
class Delivery:
    """Immutable delivery state for one endpoint/event pair."""

    id: str
    endpoint_id: str
    event_id: str
    status: DeliveryStatus | str = DeliveryStatus.PENDING
    attempts: tuple[DeliveryAttempt, ...] = ()
    next_attempt_at: datetime | None = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        delivery_id = validate_identifier(self.id, field_name="id")
        endpoint_id = validate_identifier(self.endpoint_id, field_name="endpoint_id")
        event_id = validate_identifier(self.event_id, field_name="event_id")
        try:
            status = DeliveryStatus(self.status) if not isinstance(self.status, DeliveryStatus) else self.status
        except ValueError:
            raise WebhookValidationError(
                f"unknown delivery status {self.status!r}",
                field="status",
                reason="invalid_status",
            ) from None
        if isinstance(self.attempts, str) or not hasattr(self.attempts, "__iter__"):
            raise WebhookValidationError(
                "attempts must be an iterable of DeliveryAttempt",
                field="attempts",
                reason="invalid_attempts",
            )
        attempts = tuple(self.attempts)
        if any(not isinstance(item, DeliveryAttempt) for item in attempts):
            raise WebhookValidationError(
                "attempts must contain DeliveryAttempt instances",
                field="attempts",
                reason="invalid_attempts",
            )
        expected = tuple(range(1, len(attempts) + 1))
        if tuple(item.number for item in attempts) != expected:
            raise WebhookValidationError(
                "attempt numbers must be sequential starting at 1",
                field="attempts",
                reason="non_sequential_attempts",
            )
        created_at = ensure_utc(self.created_at, field_name="created_at")
        next_attempt_at = self.next_attempt_at
        if next_attempt_at is not None:
            next_attempt_at = ensure_utc(next_attempt_at, field_name="next_attempt_at")
        object.__setattr__(self, "id", delivery_id)
        object.__setattr__(self, "endpoint_id", endpoint_id)
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "next_attempt_at", next_attempt_at)
        object.__setattr__(self, "created_at", created_at)

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def last_attempt(self) -> DeliveryAttempt | None:
        return self.attempts[-1] if self.attempts else None

    @property
    def terminal(self) -> bool:
        return self.status in (DeliveryStatus.DELIVERED, DeliveryStatus.FAILED, DeliveryStatus.DEAD)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "endpoint_id": self.endpoint_id,
            "event_id": self.event_id,
            "status": self.status.value,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "next_attempt_at": _timestamp_to_iso(self.next_attempt_at),
            "created_at": self.created_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Delivery:
        _require_known_fields(raw, cls, field_name="delivery")
        raw_attempts = raw.get("attempts", [])
        if not isinstance(raw_attempts, list):
            raise WebhookValidationError(
                "delivery attempts must be a list",
                field="attempts",
                reason="invalid_attempts",
            )
        return cls(
            id=raw.get("id"),  # type: ignore[arg-type]
            endpoint_id=raw.get("endpoint_id"),  # type: ignore[arg-type]
            event_id=raw.get("event_id"),  # type: ignore[arg-type]
            status=raw.get("status", DeliveryStatus.PENDING),
            attempts=tuple(DeliveryAttempt.from_dict(item) for item in raw_attempts),
            next_attempt_at=(
                None
                if raw.get("next_attempt_at") is None
                else _parse_datetime(raw.get("next_attempt_at"), field_name="next_attempt_at")
            ),
            created_at=_parse_datetime(raw.get("created_at"), field_name="created_at"),
        )


@dataclass(frozen=True, slots=True)
class WebhookRequest:
    """Transport-independent outbound HTTP request for a webhook attempt."""

    url: str
    headers: Mapping[str, str]
    body: bytes
    timeout_seconds: float
    endpoint_id: str
    event_id: str
    delivery_id: str
    attempt_number: int
    method: str = "POST"

    def __post_init__(self) -> None:
        url = validate_webhook_url(self.url, allow_private_networks=True)
        headers = validate_headers(self.headers, allow_reserved=True)
        if not isinstance(self.body, (bytes, bytearray)):
            raise WebhookValidationError("body must be bytes", field="body", reason="invalid_body")
        timeout = validate_timeout(self.timeout_seconds, field_name="timeout_seconds")
        endpoint_id = validate_identifier(self.endpoint_id, field_name="endpoint_id")
        event_id = validate_identifier(self.event_id, field_name="event_id")
        delivery_id = validate_identifier(self.delivery_id, field_name="delivery_id")
        if isinstance(self.attempt_number, bool) or not isinstance(self.attempt_number, int) or self.attempt_number < 1:
            raise WebhookValidationError(
                "attempt_number must be a positive integer",
                field="attempt_number",
                reason="invalid_attempt_number",
            )
        if self.method != "POST":
            raise WebhookValidationError("method must be POST", field="method", reason="invalid_method")
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "headers", headers)
        object.__setattr__(self, "body", bytes(self.body))
        object.__setattr__(self, "timeout_seconds", timeout)
        object.__setattr__(self, "endpoint_id", endpoint_id)
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "delivery_id", delivery_id)

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None


@dataclass(frozen=True, slots=True)
class WebhookResponse:
    """Transport-independent HTTP response returned by a webhook transport."""

    status_code: int
    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    body: bytes | str = b""

    def __post_init__(self) -> None:
        if (
            isinstance(self.status_code, bool)
            or not isinstance(self.status_code, int)
            or not 100 <= self.status_code <= 599
        ):
            raise WebhookValidationError(
                "status_code must be between 100 and 599",
                field="status_code",
                reason="invalid_status_code",
            )
        if not isinstance(self.headers, Mapping):
            raise WebhookValidationError(
                "response headers must be a mapping",
                field="headers",
                reason="invalid_headers",
            )
        normalized: dict[str, str] = {}
        for key, value in self.headers.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise WebhookValidationError(
                    "response headers must map strings to strings",
                    field="headers",
                    reason="invalid_headers",
                )
            normalized[key] = value
        if not isinstance(self.body, (bytes, bytearray, str)):
            raise WebhookValidationError(
                "response body must be bytes or a string",
                field="body",
                reason="invalid_body",
            )
        object.__setattr__(self, "headers", MappingProxyType(normalized))
        object.__setattr__(
            self,
            "body",
            bytes(self.body) if isinstance(self.body, bytearray) else self.body,
        )

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None


__all__ = [
    "CircuitState",
    "Delivery",
    "DeliveryAttempt",
    "DeliveryStatus",
    "WebhookEndpoint",
    "WebhookEvent",
    "WebhookRequest",
    "WebhookResponse",
    "event_matches",
    "event_pattern_matches",
]

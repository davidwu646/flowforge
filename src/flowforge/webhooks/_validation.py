"""Internal validation and serialization helpers for webhooks."""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from .errors import (
    InvalidEventPatternError,
    InvalidHeaderError,
    InvalidWebhookUrlError,
    PayloadTooLargeError,
    WebhookValidationError,
)

ClockLike = Callable[[], datetime] | Any

MAX_IDENTIFIER_LENGTH = 128
MAX_URL_LENGTH = 2048
MAX_HEADERS = 32
MAX_HEADER_KEY_LENGTH = 128
MAX_HEADER_VALUE_LENGTH = 2048
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_PAYLOAD_DEPTH = 32
MAX_RESPONSE_EXCERPT_LENGTH = 512
MAX_ERROR_LENGTH = 1000
MAX_SECRET_LENGTH = 4096
MAX_IDEMPOTENCY_KEY_LENGTH = 256

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]*$")
_SEGMENT_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_PATTERN_SEGMENT_PATTERN = re.compile(r"^(?!.*\*\*)(?:\*|[a-z][a-z0-9*_-]*)$")
_HOST_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_RESERVED_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "host",
        "proxy-authorization",
        "transfer-encoding",
        "upgrade",
    }
)
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
    }
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise WebhookValidationError(
            f"{field_name} must be a datetime",
            field=field_name,
            reason="invalid_datetime",
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    if clock is None:
        return utc_now
    if callable(clock):
        source = clock
    elif hasattr(clock, "now") and callable(clock.now):
        source = clock.now
    else:
        raise WebhookValidationError(
            "clock must be a callable or expose now()",
            field="clock",
            reason="invalid_clock",
        )

    def current() -> datetime:
        return ensure_utc(source(), field_name="clock")

    return current


def validate_identifier(value: object, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_IDENTIFIER_LENGTH
        or _IDENTIFIER_PATTERN.fullmatch(value) is None
    ):
        raise WebhookValidationError(
            f"{field_name} must be a non-empty identifier of at most "
            f"{MAX_IDENTIFIER_LENGTH} characters",
            field=field_name,
            reason="invalid_identifier",
        )
    return value


def validate_secret(value: object, *, field_name: str = "secret") -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_SECRET_LENGTH
        or "\x00" in value
    ):
        raise WebhookValidationError(
            f"{field_name} must be a non-empty string of at most "
            f"{MAX_SECRET_LENGTH} characters",
            field=field_name,
            reason="invalid_secret",
        )
    return value


def validate_timeout(value: object, *, field_name: str = "timeout_seconds") -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
        or float(value) > 300.0
    ):
        raise WebhookValidationError(
            f"{field_name} must be a finite number between 0 and 300 seconds",
            field=field_name,
            reason="invalid_timeout",
        )
    return float(value)


def validate_max_attempts(value: object, *, field_name: str = "max_attempts") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
        raise WebhookValidationError(
            f"{field_name} must be an integer between 1 and 20",
            field=field_name,
            reason="invalid_max_attempts",
        )
    return value


def validate_bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise WebhookValidationError(
            f"{field_name} must be a boolean",
            field=field_name,
            reason="invalid_boolean",
        )
    return value


def validate_segment(value: str, *, allow_wildcard: bool, field_name: str) -> str:
    pattern = _PATTERN_SEGMENT_PATTERN if allow_wildcard else _SEGMENT_PATTERN
    if pattern.fullmatch(value) is None:
        raise InvalidEventPatternError(value, reason=f"invalid_{field_name}")
    return value


def validate_event_type(value: object, *, field_name: str = "type") -> str:
    if not isinstance(value, str) or not value or len(value) > 200:
        raise InvalidEventPatternError(value, reason="invalid_event_type")
    segments = value.split(".")
    if any(not segment for segment in segments):
        raise InvalidEventPatternError(value, reason="empty_segment")
    for segment in segments:
        validate_segment(segment, allow_wildcard=False, field_name="event_type")
    return value


def validate_event_pattern(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 200:
        raise InvalidEventPatternError(value, reason="invalid_pattern")
    segments = value.split(".")
    if any(not segment for segment in segments):
        raise InvalidEventPatternError(value, reason="empty_segment")
    for segment in segments:
        validate_segment(segment, allow_wildcard=True, field_name="pattern")
    return value


def validate_headers(value: object, *, allow_reserved: bool = False) -> Mapping[str, str]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise InvalidHeaderError(value, reason="not_a_mapping")
    if len(value) > MAX_HEADERS:
        raise InvalidHeaderError("headers", reason="too_many_headers")
    normalized: dict[str, str] = {}
    seen: set[str] = set()
    for raw_key, raw_item in value.items():
        if not isinstance(raw_key, str) or not raw_key:
            raise InvalidHeaderError(raw_key, reason="invalid_name")
        if len(raw_key) > MAX_HEADER_KEY_LENGTH or _TOKEN_PATTERN.fullmatch(raw_key) is None:
            raise InvalidHeaderError(raw_key, reason="invalid_name")
        lowered = raw_key.lower()
        if not allow_reserved and (
            lowered in _RESERVED_HEADERS or lowered.startswith("x-flowforge-")
        ):
            raise InvalidHeaderError(raw_key, reason="reserved_header")
        if lowered in seen:
            raise InvalidHeaderError(raw_key, reason="duplicate_header")
        if not isinstance(raw_item, str):
            raise InvalidHeaderError(raw_key, reason="value_not_string")
        if len(raw_item) > MAX_HEADER_VALUE_LENGTH:
            raise InvalidHeaderError(raw_key, reason="value_too_long")
        if any(ord(char) < 32 or ord(char) == 127 for char in raw_item):
            raise InvalidHeaderError(raw_key, reason="control_character")
        normalized[raw_key] = raw_item
        seen.add(lowered)
    return MappingProxyType(normalized)


def is_private_address(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def validate_webhook_url(
    value: object,
    *,
    allow_private_networks: bool = False,
) -> str:
    if not isinstance(value, str):
        raise InvalidWebhookUrlError(value, reason="not_a_string")
    if not value:
        raise InvalidWebhookUrlError(value, reason="empty")
    if len(value) > MAX_URL_LENGTH:
        raise InvalidWebhookUrlError(value, reason="too_long")
    if value != value.strip() or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise InvalidWebhookUrlError(value, reason="invalid_characters")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise InvalidWebhookUrlError(value, reason="malformed") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidWebhookUrlError(value, reason="unsupported_scheme")
    if not parsed.netloc:
        raise InvalidWebhookUrlError(value, reason="missing_host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise InvalidWebhookUrlError(value, reason="credentials_not_allowed")
    if parsed.fragment:
        raise InvalidWebhookUrlError(value, reason="fragment_not_allowed")
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise InvalidWebhookUrlError(value, reason="invalid_host_or_port") from None
    if not hostname:
        raise InvalidWebhookUrlError(value, reason="missing_host")
    host = hostname.lower().rstrip(".")
    if not host or "%" in host:
        raise InvalidWebhookUrlError(value, reason="invalid_host")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidWebhookUrlError(value, reason="invalid_host_or_port")
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if not is_ip_literal:
        labels = host.split(".")
        if host.startswith("0x") or host.isdigit():
            raise InvalidWebhookUrlError(value, reason="non_canonical_ip")
        if all(label.isdigit() for label in labels):
            if len(labels) == 4 and all(int(label) <= 255 for label in labels):
                raise InvalidWebhookUrlError(value, reason="invalid_host")
            if len(labels) == 4:
                raise InvalidWebhookUrlError(value, reason="invalid_host")
            raise InvalidWebhookUrlError(value, reason="non_canonical_ip")
        if any(not label or _HOST_LABEL_PATTERN.fullmatch(label) is None for label in labels):
            raise InvalidWebhookUrlError(value, reason="invalid_host")
    if not allow_private_networks:
        if (
            (is_ip_literal and is_private_address(host))
            or host in _BLOCKED_HOSTNAMES
            or host.endswith(".localhost")
            or host.endswith(".local")
        ):
            raise InvalidWebhookUrlError(value, reason="private_or_loopback_host")
    return value


def normalize_json_value(
    value: Any,
    *,
    field_name: str,
    path: str = "$",
    depth: int = 0,
    seen: set[int] | None = None,
) -> Any:
    if depth > MAX_PAYLOAD_DEPTH:
        raise WebhookValidationError(
            f"{field_name} exceeds maximum nesting depth {MAX_PAYLOAD_DEPTH}",
            field=field_name,
            reason="payload_too_deep",
        )
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WebhookValidationError(
                f"{field_name} contains a non-finite number at {path}",
                field=field_name,
                reason="non_finite_number",
            )
        return value
    active = set() if seen is None else seen
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in active:
            raise WebhookValidationError(
                f"{field_name} contains a cycle at {path}",
                field=field_name,
                reason="cyclic_payload",
            )
        active.add(marker)
        try:
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise WebhookValidationError(
                        f"{field_name} keys must be strings at {path}",
                        field=field_name,
                        reason="non_string_key",
                    )
                normalized[key] = normalize_json_value(
                    item,
                    field_name=field_name,
                    path=f"{path}.{key}",
                    depth=depth + 1,
                    seen=active,
                )
            return normalized
        finally:
            active.remove(marker)
    if isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in active:
            raise WebhookValidationError(
                f"{field_name} contains a cycle at {path}",
                field=field_name,
                reason="cyclic_payload",
            )
        active.add(marker)
        try:
            return [
                normalize_json_value(
                    item,
                    field_name=field_name,
                    path=f"{path}[{index}]",
                    depth=depth + 1,
                    seen=active,
                )
                for index, item in enumerate(value)
            ]
        finally:
            active.remove(marker)
    raise WebhookValidationError(
        f"{field_name} contains unsupported type {type(value).__name__} at {path}",
        field=field_name,
        reason="unsupported_type",
    )


def canonical_json_bytes(payload: Any, *, field_name: str = "payload") -> bytes:
    normalized = normalize_json_value(payload, field_name=field_name)
    try:
        text = json.dumps(
            normalized,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise WebhookValidationError(
            f"{field_name} cannot be encoded as canonical JSON",
            field=field_name,
            reason="invalid_json",
        ) from exc
    return text.encode("utf-8")


def validate_payload(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise WebhookValidationError(
            "payload must be a mapping",
            field="payload",
            reason="not_a_mapping",
        )
    normalized = normalize_json_value(value, field_name="payload")
    encoded = canonical_json_bytes(normalized, field_name="payload")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise PayloadTooLargeError(len(encoded), MAX_PAYLOAD_BYTES)
    return MappingProxyType(normalized)


def encode_body(body: bytes | bytearray | str) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    raise WebhookValidationError(
        "body must be bytes or a string",
        field="body",
        reason="invalid_body_type",
    )


def truncate_text(value: bytes | str | None, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit]


__all__ = [
    "ClockLike",
    "MAX_ERROR_LENGTH",
    "MAX_HEADERS",
    "MAX_HEADER_KEY_LENGTH",
    "MAX_HEADER_VALUE_LENGTH",
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "MAX_PAYLOAD_DEPTH",
    "MAX_RESPONSE_EXCERPT_LENGTH",
    "MAX_SECRET_LENGTH",
    "MAX_URL_LENGTH",
    "canonical_json_bytes",
    "encode_body",
    "ensure_utc",
    "is_private_address",
    "normalize_json_value",
    "resolve_clock",
    "truncate_text",
    "utc_now",
    "validate_bool",
    "validate_event_pattern",
    "validate_event_type",
    "validate_headers",
    "validate_identifier",
    "validate_max_attempts",
    "validate_payload",
    "validate_secret",
    "validate_timeout",
    "validate_webhook_url",
]

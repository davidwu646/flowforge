"""Validated models and helpers for transactional outbox records."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

from .errors import OutboxSerializationError, OutboxValidationError

MAX_IDENTIFIER_LENGTH = 255
MAX_IDEMPOTENCY_KEY_LENGTH = 255
MAX_PARTITION_KEY_LENGTH = 255
MAX_ERROR_LENGTH = 4_000
MAX_PAYLOAD_BYTES = 64 * 1024
MAX_PAYLOAD_DEPTH = 16
MAX_HEADERS = 64
MAX_HEADER_KEY_LENGTH = 128
MAX_HEADER_VALUE_LENGTH = 2_048
MAX_HEADERS_BYTES = 16 * 1024
DEFAULT_MAX_ATTEMPTS = 5

ClockLike = Callable[[], datetime] | Any


class OutboxState(StrEnum):
    """Lifecycle state of an outbox message."""

    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    DEAD = "dead"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def normalize_utc(value: object, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC, treating naive values as UTC."""

    if not isinstance(value, datetime):
        raise OutboxValidationError(
            f"OutboxMessage.{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    """Resolve a callable or ``now()``-style clock into a UTC datetime callable."""

    if clock is None:
        return utc_now
    if hasattr(clock, "now") and callable(getattr(clock, "now")):
        source = clock.now
    elif callable(clock):
        source = clock
    else:
        raise OutboxValidationError(
            "clock must provide now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read_now() -> datetime:
        return normalize_utc(source(), field_name="clock()")

    return read_now


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
    allow_control: bool = False,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OutboxValidationError(
            f"OutboxMessage.{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise OutboxValidationError(
            f"OutboxMessage.{field_name} exceeds {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if not allow_control and any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise OutboxValidationError(
            f"OutboxMessage.{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return value


def _optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    allow_control: bool = False,
) -> str | None:
    if value is None:
        return None
    return _validate_text(
        value,
        field_name=field_name,
        max_length=max_length,
        allow_control=allow_control,
    )


def _normalize_json(value: Any, *, path: str, depth: int, active: set[int]) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise OutboxValidationError(
                f"payload at {path} must contain only finite numbers",
                details={"field": "payload", "path": path, "value": repr(value)},
            )
        return value
    if depth > MAX_PAYLOAD_DEPTH:
        raise OutboxValidationError(
            f"payload exceeds maximum nesting depth {MAX_PAYLOAD_DEPTH}",
            details={"field": "payload", "path": path, "max_depth": MAX_PAYLOAD_DEPTH},
        )
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise OutboxValidationError(
                "payload must not contain circular references",
                details={"field": "payload", "path": path},
            )
        active.add(identity)
        try:
            normalized: dict[str, Any] = {}
            for key, nested in value.items():
                if not isinstance(key, str):
                    raise OutboxValidationError(
                        "payload keys must be strings",
                        details={"field": "payload", "path": path, "key_type": type(key).__name__},
                    )
                normalized[key] = _normalize_json(
                    nested,
                    path=f"{path}.{key}",
                    depth=depth + 1,
                    active=active,
                )
            return normalized
        finally:
            active.remove(identity)
    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in active:
            raise OutboxValidationError(
                "payload must not contain circular references",
                details={"field": "payload", "path": path},
            )
        active.add(identity)
        try:
            return [
                _normalize_json(item, path=f"{path}[{index}]", depth=depth + 1, active=active)
                for index, item in enumerate(value)
            ]
        finally:
            active.remove(identity)
    raise OutboxValidationError(
        f"payload at {path} is not JSON-compatible: {type(value).__name__}",
        details={"field": "payload", "path": path, "value_type": type(value).__name__},
    )


def canonical_json(value: Any) -> str:
    """Serialize JSON-compatible data deterministically for hashing and sizing."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _normalize_headers(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OutboxValidationError(
            "OutboxMessage.headers must be a mapping of strings",
            details={"field": "headers", "value_type": type(value).__name__},
        )
    if len(value) > MAX_HEADERS:
        raise OutboxValidationError(
            f"OutboxMessage.headers exceeds {MAX_HEADERS} entries",
            details={"field": "headers", "count": len(value), "max_headers": MAX_HEADERS},
        )
    normalized: dict[str, str] = {}
    for key, header_value in value.items():
        normalized_key = _validate_text(
            key,
            field_name="headers key",
            max_length=MAX_HEADER_KEY_LENGTH,
        )
        if not isinstance(header_value, str):
            raise OutboxValidationError(
                "OutboxMessage header values must be strings",
                details={"field": "headers", "key": normalized_key},
            )
        if len(header_value) > MAX_HEADER_VALUE_LENGTH:
            raise OutboxValidationError(
                f"OutboxMessage header {normalized_key!r} is too long",
                details={"field": "headers", "key": normalized_key},
            )
        if "\r" in header_value or "\n" in header_value:
            raise OutboxValidationError(
                "OutboxMessage header values must not contain CR or LF",
                details={"field": "headers", "key": normalized_key},
            )
        normalized[normalized_key] = header_value
    if len(canonical_json(normalized).encode("utf-8")) > MAX_HEADERS_BYTES:
        raise OutboxValidationError(
            f"OutboxMessage.headers exceeds {MAX_HEADERS_BYTES} serialized bytes",
            details={"field": "headers", "max_bytes": MAX_HEADERS_BYTES},
        )
    return normalized


def _normalize_payload(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OutboxValidationError(
            "OutboxMessage.payload must be a dict",
            details={"field": "payload", "value_type": type(value).__name__},
        )
    normalized = _normalize_json(value, path="payload", depth=1, active=set())
    try:
        size = len(canonical_json(normalized).encode("utf-8"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise OutboxValidationError(
            "OutboxMessage.payload must be finite JSON-compatible data",
            details={"field": "payload"},
        ) from exc
    if size > MAX_PAYLOAD_BYTES:
        raise OutboxValidationError(
            f"OutboxMessage.payload exceeds {MAX_PAYLOAD_BYTES} serialized bytes",
            details={"field": "payload", "size_bytes": size, "max_bytes": MAX_PAYLOAD_BYTES},
        )
    return normalized


def _parse_datetime(value: object, *, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return normalize_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise OutboxSerializationError(
            f"OutboxMessage.{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise OutboxSerializationError(
            f"OutboxMessage.{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name, "value": value},
        ) from exc
    return normalize_utc(parsed, field_name=field_name)


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    """Immutable, validated record stored in an outbox.

    ``attempts`` counts started delivery attempts: claiming increments it, and
    ``fencing_token`` advances on every successful claim. Payloads are copied
    and validated as finite JSON limited to :data:`MAX_PAYLOAD_BYTES`.
    """

    message_id: str
    aggregate_type: str
    aggregate_id: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    created_at: datetime | None = None
    available_at: datetime | None = None
    attempts: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    state: OutboxState | str = OutboxState.PENDING
    claimed_by: str | None = None
    claim_expires_at: datetime | None = None
    fencing_token: int = 0
    last_error: str | None = None
    delivered_at: datetime | None = None
    idempotency_key: str | None = None
    partition_key: str | None = None

    def __post_init__(self) -> None:
        message_id = _validate_text(self.message_id, field_name="message_id")
        aggregate_type = _validate_text(self.aggregate_type, field_name="aggregate_type")
        aggregate_id = _validate_text(self.aggregate_id, field_name="aggregate_id")
        event_type = _validate_text(self.event_type, field_name="event_type")
        payload = _normalize_payload(self.payload)
        headers = _normalize_headers(self.headers)

        created_at = utc_now() if self.created_at is None else normalize_utc(self.created_at, field_name="created_at")
        available_at = created_at if self.available_at is None else normalize_utc(self.available_at, field_name="available_at")
        if available_at < created_at:
            raise OutboxValidationError(
                "OutboxMessage.available_at cannot precede created_at",
                details={
                    "created_at": created_at.isoformat(),
                    "available_at": available_at.isoformat(),
                },
            )
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise OutboxValidationError(
                "OutboxMessage.attempts must be a non-negative integer",
                details={"field": "attempts", "value": repr(self.attempts)},
            )
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or self.max_attempts < 1
        ):
            raise OutboxValidationError(
                "OutboxMessage.max_attempts must be a positive integer",
                details={"field": "max_attempts", "value": repr(self.max_attempts)},
            )
        if self.attempts > self.max_attempts:
            raise OutboxValidationError(
                "OutboxMessage.attempts cannot exceed max_attempts",
                details={"attempts": self.attempts, "max_attempts": self.max_attempts},
            )
        if isinstance(self.fencing_token, bool) or not isinstance(self.fencing_token, int) or self.fencing_token < 0:
            raise OutboxValidationError(
                "OutboxMessage.fencing_token must be a non-negative integer",
                details={"field": "fencing_token", "value": repr(self.fencing_token)},
            )

        try:
            state = self.state if isinstance(self.state, OutboxState) else OutboxState(self.state)
        except (TypeError, ValueError) as exc:
            raise OutboxValidationError(
                "OutboxMessage.state must be pending, claimed, delivered, or dead",
                details={"field": "state", "value": repr(self.state)},
            ) from exc

        claimed_by = _optional_text(self.claimed_by, field_name="claimed_by", max_length=255)
        claim_expires_at = (
            None
            if self.claim_expires_at is None
            else normalize_utc(self.claim_expires_at, field_name="claim_expires_at")
        )
        last_error = _optional_text(
            self.last_error,
            field_name="last_error",
            max_length=MAX_ERROR_LENGTH,
            allow_control=True,
        )
        delivered_at = (
            None
            if self.delivered_at is None
            else normalize_utc(self.delivered_at, field_name="delivered_at")
        )
        if delivered_at is not None and delivered_at < created_at:
            raise OutboxValidationError(
                "OutboxMessage.delivered_at cannot precede created_at",
                details={"field": "delivered_at"},
            )
        idempotency_key = _optional_text(
            self.idempotency_key,
            field_name="idempotency_key",
            max_length=MAX_IDEMPOTENCY_KEY_LENGTH,
        )
        partition_key = _optional_text(
            self.partition_key,
            field_name="partition_key",
            max_length=MAX_PARTITION_KEY_LENGTH,
        )

        if state is OutboxState.PENDING and (
            claimed_by is not None or claim_expires_at is not None or delivered_at is not None
        ):
            raise OutboxValidationError("Pending messages must not have claim or delivery fields")
        if state is OutboxState.CLAIMED and (
            claimed_by is None
            or claim_expires_at is None
            or delivered_at is not None
            or self.fencing_token < 1
        ):
            raise OutboxValidationError("Claimed messages require owner, expiry, and fencing token")
        if state is OutboxState.DELIVERED and (
            delivered_at is None or claimed_by is not None or claim_expires_at is not None
        ):
            raise OutboxValidationError("Delivered messages require delivered_at and no active claim")
        if state is OutboxState.DEAD and (
            delivered_at is not None or claimed_by is not None or claim_expires_at is not None
        ):
            raise OutboxValidationError("Dead messages must not have claim or delivery fields")

        for name, value in (
            ("message_id", message_id),
            ("aggregate_type", aggregate_type),
            ("aggregate_id", aggregate_id),
            ("event_type", event_type),
            ("payload", payload),
            ("headers", headers),
            ("created_at", created_at),
            ("available_at", available_at),
            ("state", state),
            ("claimed_by", claimed_by),
            ("claim_expires_at", claim_expires_at),
            ("last_error", last_error),
            ("delivered_at", delivered_at),
            ("idempotency_key", idempotency_key),
            ("partition_key", partition_key),
        ):
            object.__setattr__(self, name, value)

    @property
    def is_terminal(self) -> bool:
        """Return whether the message is delivered or dead-lettered."""

        return self.state in (OutboxState.DELIVERED, OutboxState.DEAD)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible dictionary representation."""

        return {
            "message_id": self.message_id,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "event_type": self.event_type,
            "payload": copy.deepcopy(self.payload),
            "headers": dict(self.headers),
            "created_at": self.created_at.isoformat(),
            "available_at": self.available_at.isoformat(),
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "state": self.state.value,
            "claimed_by": self.claimed_by,
            "claim_expires_at": None if self.claim_expires_at is None else self.claim_expires_at.isoformat(),
            "fencing_token": self.fencing_token,
            "last_error": self.last_error,
            "delivered_at": None if self.delivered_at is None else self.delivered_at.isoformat(),
            "idempotency_key": self.idempotency_key,
            "partition_key": self.partition_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OutboxMessage:
        """Build and validate a message from a dictionary representation."""

        if not isinstance(data, Mapping):
            raise OutboxSerializationError(
                "Outbox message data must be a mapping",
                details={"value_type": type(data).__name__},
            )
        allowed = {
            "message_id", "aggregate_type", "aggregate_id", "event_type", "payload", "headers",
            "created_at", "available_at", "attempts", "max_attempts", "state", "claimed_by",
            "claim_expires_at", "fencing_token", "last_error", "delivered_at",
            "idempotency_key", "partition_key",
        }
        unknown = set(data) - allowed
        if unknown:
            raise OutboxSerializationError(
                f"Unknown outbox message fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        for required in ("message_id", "aggregate_type", "aggregate_id", "event_type"):
            if required not in data:
                raise OutboxSerializationError(
                    f"Missing required outbox message field {required!r}",
                    details={"field": required},
                )
        parsed = dict(data)
        for timestamp_field in ("created_at", "available_at", "claim_expires_at", "delivered_at"):
            value = parsed.get(timestamp_field)
            if value is not None:
                parsed[timestamp_field] = _parse_datetime(value, field_name=timestamp_field)
        return cls(**parsed)

    def clone(self) -> OutboxMessage:
        """Return a deep, independently mutable copy of this record."""

        return type(self).from_dict(self.to_dict())


def compute_message_fingerprint(message: OutboxMessage) -> str:
    """Hash the logical event content used for idempotent append checks."""

    logical = {
        "aggregate_type": message.aggregate_type,
        "aggregate_id": message.aggregate_id,
        "event_type": message.event_type,
        "payload": message.payload,
        "headers": message.headers,
        "partition_key": message.partition_key,
    }
    return hashlib.sha256(canonical_json(logical).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OutboxStats:
    """Aggregate outbox state counts and oldest pending age."""

    pending: int = 0
    claimed: int = 0
    delivered: int = 0
    dead: int = 0
    total: int = 0
    oldest_pending_at: datetime | None = None
    oldest_pending_age_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible statistics dictionary."""

        return {
            "pending": self.pending,
            "claimed": self.claimed,
            "delivered": self.delivered,
            "dead": self.dead,
            "total": self.total,
            "oldest_pending_at": (
                None if self.oldest_pending_at is None else self.oldest_pending_at.isoformat()
            ),
            "oldest_pending_age_seconds": self.oldest_pending_age_seconds,
        }


def duration_delta(value: object, *, field_name: str) -> timedelta:
    """Validate a non-negative finite duration in seconds or as a timedelta."""

    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OutboxValidationError(
            f"{field_name} must be a non-negative finite number of seconds",
            details={"field": field_name, "value": repr(value)},
        )
    else:
        seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise OutboxValidationError(
            f"{field_name} must be a non-negative finite number of seconds",
            details={"field": field_name, "value": repr(value)},
        )
    return timedelta(seconds=seconds)


__all__ = [
    "ClockLike",
    "DEFAULT_MAX_ATTEMPTS",
    "MAX_ERROR_LENGTH",
    "MAX_HEADERS",
    "MAX_HEADERS_BYTES",
    "MAX_HEADER_KEY_LENGTH",
    "MAX_HEADER_VALUE_LENGTH",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "MAX_PARTITION_KEY_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "MAX_PAYLOAD_DEPTH",
    "OutboxMessage",
    "OutboxState",
    "OutboxStats",
    "canonical_json",
    "compute_message_fingerprint",
    "duration_delta",
    "normalize_utc",
    "resolve_clock",
    "utc_now",
]

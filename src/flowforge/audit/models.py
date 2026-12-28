"""Immutable audit-event models and canonical SHA-256 chain hashing."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import Any

from .errors import AuditSerializationError, AuditValidationError

GENESIS_HASH = "0" * 64
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")

_AUDIT_EVENT_FIELDS = frozenset(
    {
        "sequence",
        "event_id",
        "occurred_at",
        "actor_id",
        "action",
        "resource_type",
        "resource_id",
        "outcome",
        "request_id",
        "metadata",
        "previous_hash",
        "event_hash",
    }
)


class AuditOutcome(StrEnum):
    """Supported audit-event outcomes."""

    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise AuditValidationError(
            f"AuditEvent.{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime) -> str:
    """Format a datetime as a stable UTC ISO-8601 timestamp."""

    normalized = ensure_utc(value, field_name="occurred_at")
    return normalized.isoformat(timespec="microseconds")


def _parse_utc(value: object, *, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise AuditSerializationError(
            f"AuditEvent.{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            value=value,
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditSerializationError(
            f"AuditEvent.{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            value=value,
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def freeze_json(value: Any, *, path: str = "metadata") -> Any:
    """Recursively validate and freeze JSON-compatible metadata."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise AuditValidationError(
                f"Audit metadata at {path} must be a finite JSON number",
                details={"field": "metadata", "path": path, "value": repr(value)},
            )
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise AuditValidationError(
                    f"Audit metadata keys must be strings (at {path})",
                    details={
                        "field": "metadata",
                        "path": path,
                        "key_type": type(key).__name__,
                    },
                )
            frozen[key] = freeze_json(nested, path=f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            freeze_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    raise AuditValidationError(
        f"Audit metadata at {path} is not JSON-compatible: {type(value).__name__}",
        details={
            "field": "metadata",
            "path": path,
            "value_type": type(value).__name__,
        },
    )


def thaw_json(value: Any) -> Any:
    """Return a mutable copy of frozen JSON-compatible data."""

    if isinstance(value, Mapping):
        return {key: thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Serialize JSON data deterministically for hashing."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _validate_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuditValidationError(
            f"AuditEvent.{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_hash(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise AuditValidationError(
            f"AuditEvent.{field_name} must be a 64-character lowercase "
            "hexadecimal SHA-256 digest",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
                "expected_pattern": SHA256_HEX_PATTERN.pattern,
            },
        )
    return value


def _coerce_outcome(value: object) -> AuditOutcome:
    if isinstance(value, AuditOutcome):
        return value
    try:
        return AuditOutcome(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise AuditValidationError(
            "AuditEvent.outcome must be one of: success, failure, denied",
            details={
                "field": "outcome",
                "value": value if isinstance(value, str) else repr(value),
            },
        ) from exc


def event_hash_payload(
    *,
    sequence: int,
    event_id: str,
    occurred_at: datetime,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    outcome: AuditOutcome | str,
    request_id: str | None,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the canonical payload that is hashed for one audit event."""

    return {
        "sequence": sequence,
        "event_id": event_id,
        "occurred_at": format_utc(occurred_at),
        "actor_id": actor_id,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "outcome": _coerce_outcome(outcome).value,
        "request_id": request_id,
        "metadata": thaw_json(metadata),
    }


def compute_event_hash(
    *,
    sequence: int,
    event_id: str,
    occurred_at: datetime,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    outcome: AuditOutcome | str,
    request_id: str | None,
    metadata: Mapping[str, Any],
    previous_hash: str,
) -> str:
    """Compute ``SHA-256(previous_hash + canonical JSON payload)``."""

    validated_previous = _validate_hash(previous_hash, field_name="previous_hash")
    payload = event_hash_payload(
        sequence=sequence,
        event_id=event_id,
        occurred_at=occurred_at,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        outcome=outcome,
        request_id=request_id,
        metadata=metadata,
    )
    material = validated_previous + canonical_json(payload)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Immutable, hash-chained audit record."""

    sequence: int
    event_id: str
    occurred_at: datetime
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    outcome: AuditOutcome | str
    request_id: str | None
    metadata: Mapping[str, Any]
    previous_hash: str
    event_hash: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.sequence, bool)
            or not isinstance(self.sequence, int)
            or self.sequence < 1
        ):
            raise AuditValidationError(
                "AuditEvent.sequence must be a positive integer",
                details={
                    "field": "sequence",
                    "value": repr(self.sequence),
                },
            )
        _validate_text(self.event_id, field_name="event_id")
        _validate_text(self.actor_id, field_name="actor_id")
        _validate_text(self.action, field_name="action")
        _validate_text(self.resource_type, field_name="resource_type")
        _validate_text(self.resource_id, field_name="resource_id")
        if self.request_id is not None and not isinstance(self.request_id, str):
            raise AuditValidationError(
                "AuditEvent.request_id must be a string or None",
                details={
                    "field": "request_id",
                    "value_type": type(self.request_id).__name__,
                },
            )
        object.__setattr__(self, "outcome", _coerce_outcome(self.outcome))
        object.__setattr__(
            self,
            "occurred_at",
            ensure_utc(self.occurred_at, field_name="occurred_at"),
        )
        if not isinstance(self.metadata, Mapping):
            raise AuditValidationError(
                "AuditEvent.metadata must be a mapping",
                details={
                    "field": "metadata",
                    "value_type": type(self.metadata).__name__,
                },
            )
        object.__setattr__(self, "metadata", freeze_json(self.metadata))
        _validate_hash(self.previous_hash, field_name="previous_hash")
        _validate_hash(self.event_hash, field_name="event_hash")

    def __hash__(self) -> int:
        return hash((self.sequence, self.event_id, self.event_hash))

    def calculate_hash(self) -> str:
        """Recompute the expected SHA-256 hash from this event's content."""

        return compute_event_hash(
            sequence=self.sequence,
            event_id=self.event_id,
            occurred_at=self.occurred_at,
            actor_id=self.actor_id,
            action=self.action,
            resource_type=self.resource_type,
            resource_id=self.resource_id,
            outcome=self.outcome,
            request_id=self.request_id,
            metadata=self.metadata,
            previous_hash=self.previous_hash,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to JSON-compatible primitives."""

        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "occurred_at": format_utc(self.occurred_at),
            "actor_id": self.actor_id,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "outcome": self.outcome.value,
            "request_id": self.request_id,
            "metadata": thaw_json(self.metadata),
            "previous_hash": self.previous_hash,
            "event_hash": self.event_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditEvent:
        """Deserialize and strictly validate an audit event dictionary."""

        if not isinstance(data, Mapping):
            raise AuditSerializationError("AuditEvent payload must be a mapping")
        if any(not isinstance(key, str) for key in data):
            raise AuditSerializationError("AuditEvent payload keys must be strings")
        unknown = sorted(set(data) - _AUDIT_EVENT_FIELDS)
        if unknown:
            raise AuditSerializationError(
                f"AuditEvent payload contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
            )
        required = _AUDIT_EVENT_FIELDS - {"request_id", "metadata"}
        for field_name in sorted(required):
            if field_name not in data:
                raise AuditSerializationError(
                    f"Missing required field {field_name!r} for AuditEvent",
                    field=field_name,
                )

        sequence = data["sequence"]
        if (
            isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence < 1
        ):
            raise AuditSerializationError(
                "AuditEvent.sequence must be a positive integer",
                field="sequence",
                value=sequence,
            )

        text_values: dict[str, str] = {}
        for field_name in (
            "event_id",
            "actor_id",
            "action",
            "resource_type",
            "resource_id",
        ):
            value = data[field_name]
            if not isinstance(value, str) or not value.strip():
                raise AuditSerializationError(
                    f"AuditEvent.{field_name} must be a non-empty string",
                    field=field_name,
                    value=value,
                )
            text_values[field_name] = value

        request_id = data.get("request_id")
        if request_id is not None and not isinstance(request_id, str):
            raise AuditSerializationError(
                "AuditEvent.request_id must be a string or null",
                field="request_id",
                value=request_id,
            )

        occurred_at = _parse_utc(data["occurred_at"], field_name="occurred_at")
        try:
            outcome = AuditOutcome(data["outcome"])
        except (TypeError, ValueError) as exc:
            raise AuditSerializationError(
                "AuditEvent.outcome must be one of: success, failure, denied",
                field="outcome",
                value=data["outcome"],
            ) from exc

        metadata = data.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise AuditSerializationError(
                "AuditEvent.metadata must be a mapping",
                field="metadata",
                value=metadata,
            )
        try:
            frozen_metadata = freeze_json(metadata)
        except AuditValidationError as exc:
            raise AuditSerializationError(
                exc.message,
                field="metadata",
                value=metadata,
            ) from exc

        previous_hash = data["previous_hash"]
        event_hash = data["event_hash"]
        for field_name, value in (
            ("previous_hash", previous_hash),
            ("event_hash", event_hash),
        ):
            if (
                not isinstance(value, str)
                or SHA256_HEX_PATTERN.fullmatch(value) is None
            ):
                raise AuditSerializationError(
                    f"AuditEvent.{field_name} must be a 64-character lowercase "
                    "hexadecimal SHA-256 digest",
                    field=field_name,
                    value=value,
                )

        try:
            return cls(
                sequence=sequence,
                event_id=text_values["event_id"],
                occurred_at=occurred_at,
                actor_id=text_values["actor_id"],
                action=text_values["action"],
                resource_type=text_values["resource_type"],
                resource_id=text_values["resource_id"],
                outcome=outcome,
                request_id=request_id,
                metadata=frozen_metadata,
                previous_hash=previous_hash,
                event_hash=event_hash,
            )
        except AuditValidationError as exc:
            raise AuditSerializationError(exc.message) from exc

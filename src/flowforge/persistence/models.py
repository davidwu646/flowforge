"""Persistence models shared by in-memory and SQLite adapters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite
from types import MappingProxyType
from typing import Any

from ..domain.errors import SerializationError, ValidationError

_OUTBOX_FIELDS = frozenset(
    {
        "id",
        "aggregate",
        "event_type",
        "payload",
        "created_at",
        "published_at",
        "attempts",
        "next_attempt_at",
    }
)


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Return a timezone-aware UTC datetime."""

    if not isinstance(value, datetime):
        raise ValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime | None) -> str | None:
    """Format a timestamp in a stable, lexicographically sortable UTC form."""

    if value is None:
        return None
    return ensure_utc(value, field_name="timestamp").isoformat(timespec="microseconds")


def parse_utc(value: object, *, field_name: str) -> datetime | None:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""

    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise SerializationError(
            f"OutboxEvent.{field_name} must be an ISO-8601 timestamp or null",
            field=field_name,
            value=value,
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SerializationError(
            f"OutboxEvent.{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            value=value,
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def freeze_json(value: Any, *, path: str = "payload") -> Any:
    """Recursively freeze JSON-compatible data for immutable payloads."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValidationError(
                f"Outbox payload at {path} must be a finite JSON number",
                details={"field": "payload", "path": path},
            )
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValidationError(
                    f"Outbox payload keys must be strings (at {path})",
                    details={"field": "payload", "path": path},
                )
            frozen[key] = freeze_json(nested, path=f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            freeze_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    raise ValidationError(
        f"Outbox payload at {path} is not JSON-compatible: {type(value).__name__}",
        details={"field": "payload", "path": path},
    )


def thaw_json(value: Any) -> Any:
    """Return a mutable copy of frozen JSON-compatible data."""

    if isinstance(value, Mapping):
        return {key: thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value


def _required_text(value: object, *, field_name: str, model: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SerializationError(
            f"{model}.{field_name} must be a non-empty string",
            field=field_name,
            value=value,
        )
    return value


@dataclass(frozen=True, slots=True)
class OutboxEvent:
    """Immutable outbox event with delivery state."""

    id: str
    aggregate: str
    event_type: str
    payload: Mapping[str, Any]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    published_at: datetime | None = None
    attempts: int = 0
    next_attempt_at: datetime | None = None

    def __post_init__(self) -> None:
        _required_text(self.id, field_name="id", model="OutboxEvent")
        _required_text(self.aggregate, field_name="aggregate", model="OutboxEvent")
        _required_text(self.event_type, field_name="event_type", model="OutboxEvent")
        if not isinstance(self.payload, Mapping):
            raise ValidationError(
                "OutboxEvent.payload must be a mapping",
                details={"field": "payload", "value_type": type(self.payload).__name__},
            )
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int):
            raise ValidationError(
                "OutboxEvent.attempts must be a non-negative integer",
                details={"field": "attempts", "value_type": type(self.attempts).__name__},
            )
        if self.attempts < 0:
            raise ValidationError(
                "OutboxEvent.attempts must be non-negative",
                details={"field": "attempts", "value": self.attempts},
            )
        object.__setattr__(self, "payload", freeze_json(dict(self.payload)))
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="created_at"),
        )
        if self.published_at is not None:
            object.__setattr__(
                self,
                "published_at",
                ensure_utc(self.published_at, field_name="published_at"),
            )
        if self.next_attempt_at is not None:
            object.__setattr__(
                self,
                "next_attempt_at",
                ensure_utc(self.next_attempt_at, field_name="next_attempt_at"),
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to JSON-compatible primitives."""

        return {
            "id": self.id,
            "aggregate": self.aggregate,
            "event_type": self.event_type,
            "payload": thaw_json(self.payload),
            "created_at": format_utc(self.created_at),
            "published_at": format_utc(self.published_at),
            "attempts": self.attempts,
            "next_attempt_at": format_utc(self.next_attempt_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OutboxEvent:
        """Deserialize and validate an outbox event."""

        if not isinstance(data, Mapping):
            raise SerializationError("OutboxEvent payload must be a mapping")
        unknown = sorted(set(data) - _OUTBOX_FIELDS)
        if unknown:
            raise SerializationError(
                f"OutboxEvent payload contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
            )
        for required in ("id", "aggregate", "event_type"):
            if required not in data:
                raise SerializationError(
                    f"Missing required field {required!r} for OutboxEvent",
                    field=required,
                )
        payload = data.get("payload", {})
        if not isinstance(payload, Mapping):
            raise SerializationError(
                "OutboxEvent.payload must be a mapping",
                field="payload",
                value=payload,
            )
        created_at = parse_utc(data.get("created_at"), field_name="created_at")
        if created_at is None:
            created_at = datetime.now(timezone.utc)
        attempts = data.get("attempts", 0)
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise SerializationError(
                "OutboxEvent.attempts must be a non-negative integer",
                field="attempts",
                value=attempts,
            )
        return cls(
            id=_required_text(data["id"], field_name="id", model="OutboxEvent"),
            aggregate=_required_text(
                data["aggregate"],
                field_name="aggregate",
                model="OutboxEvent",
            ),
            event_type=_required_text(
                data["event_type"],
                field_name="event_type",
                model="OutboxEvent",
            ),
            payload=payload,
            created_at=created_at,
            published_at=parse_utc(data.get("published_at"), field_name="published_at"),
            attempts=attempts,
            next_attempt_at=parse_utc(
                data.get("next_attempt_at"),
                field_name="next_attempt_at",
            ),
        )

"""Immutable alert models, label matchers, and shared value helpers."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from numbers import Real
from types import MappingProxyType
from typing import Any, Protocol, TypeAlias, cast

from .errors import AlertValidationError


UTC = timezone.utc
MAX_LABEL_NAME_LENGTH = 256
MAX_LABEL_VALUE_LENGTH = 4_096
MAX_TEXT_LENGTH = 2_000
MAX_GENERATOR_URL_LENGTH = 2_048
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}
_UNSET = object()


class Clock(Protocol):
    """Clock interface accepted by alerting components."""

    def now(self) -> datetime:
        """Return the current timestamp."""


ClockLike: TypeAlias = Clock | Callable[[], datetime]


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def coerce_timestamp(value: object, *, field_name: str = "timestamp") -> datetime:
    """Normalize a datetime or Unix timestamp into timezone-aware UTC."""

    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, bool) or not isinstance(value, Real):
        raise AlertValidationError(
            f"{field_name} must be a datetime or finite Unix timestamp",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    seconds = float(value)
    if not math.isfinite(seconds):
        raise AlertValidationError(
            f"{field_name} must be finite",
            details={"field": field_name, "value": repr(value)},
        )
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise AlertValidationError(
            f"{field_name} is outside the supported datetime range",
            details={"field": field_name, "value": repr(value)},
        ) from exc


def parse_timestamp(value: object, *, field_name: str = "timestamp") -> datetime:
    """Parse a datetime or ISO-8601 string into timezone-aware UTC."""

    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise AlertValidationError(
                f"{field_name} must not be empty",
                details={"field": field_name},
            )
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AlertValidationError(
                f"{field_name} must be an ISO-8601 timestamp",
                details={"field": field_name},
            ) from exc
        return coerce_timestamp(parsed, field_name=field_name)
    return coerce_timestamp(value, field_name=field_name)


def format_timestamp(value: datetime) -> str:
    """Format a timestamp as stable UTC ISO-8601 with microseconds."""

    return coerce_timestamp(value).isoformat(timespec="microseconds")


def resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    """Resolve a callable or ``now()`` clock into a UTC timestamp callable."""

    if clock is None:
        return utc_now
    source: object = clock
    now_reader = getattr(source, "now", None)
    if callable(now_reader):
        reader = now_reader
    elif callable(source):
        reader = source
    else:
        raise AlertValidationError(
            "clock must be callable or expose now()",
            details={"value_type": type(clock).__name__},
        )

    def read_now() -> datetime:
        return coerce_timestamp(reader(), field_name="clock()")

    return read_now


def coerce_duration(
    value: object,
    *,
    field_name: str,
    allow_zero: bool = False,
    allow_none: bool = False,
) -> timedelta | None:
    """Validate a timedelta or finite numeric number of seconds."""

    if value is None and allow_none:
        return None
    if isinstance(value, timedelta):
        result = value
    elif isinstance(value, Real) and not isinstance(value, bool):
        seconds = float(value)
        if not math.isfinite(seconds):
            raise AlertValidationError(
                f"{field_name} must be finite",
                details={"field": field_name, "value": repr(value)},
            )
        result = timedelta(seconds=seconds)
    else:
        raise AlertValidationError(
            f"{field_name} must be a timedelta or number of seconds",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    minimum = timedelta(0) if allow_zero else timedelta(0)
    if result < minimum or (not allow_zero and result == timedelta(0)):
        qualifier = "non-negative" if allow_zero else "positive"
        raise AlertValidationError(
            f"{field_name} must be {qualifier}",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def validate_text(
    value: object,
    *,
    field_name: str,
    allow_empty: bool = True,
    max_length: int = MAX_TEXT_LENGTH,
) -> str:
    """Validate a string field and reject control characters."""

    if not isinstance(value, str):
        raise AlertValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise AlertValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    if len(value) > max_length:
        raise AlertValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if any(character in _CONTROL_CHARACTERS for character in value):
        raise AlertValidationError(
            f"{field_name} contains unsupported control characters",
            details={"field": field_name},
        )
    return value


def _optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_TEXT_LENGTH,
) -> str | None:
    if value is None:
        return None
    return validate_text(value, field_name=field_name, max_length=max_length)


def _normalize_labels(
    value: object,
    *,
    field_name: str = "labels",
    require_non_empty: bool = True,
) -> MappingProxyType[str, str]:
    if not isinstance(value, Mapping):
        raise AlertValidationError(
            f"{field_name} must be a mapping of strings to strings",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    normalized: dict[str, str] = {}
    for key, label_value in value.items():
        normalized_key = validate_text(
            key,
            field_name=f"{field_name} key",
            allow_empty=False,
            max_length=MAX_LABEL_NAME_LENGTH,
        )
        normalized_value = validate_text(
            label_value,
            field_name=f"{field_name}[{normalized_key!r}]",
            max_length=MAX_LABEL_VALUE_LENGTH,
        )
        normalized[normalized_key] = normalized_value
    if require_non_empty and not normalized:
        raise AlertValidationError(
            f"{field_name} must contain at least one label",
            details={"field": field_name},
        )
    return MappingProxyType(normalized)


def compute_fingerprint(labels: Mapping[str, str]) -> str:
    """Compute a deterministic SHA-256 fingerprint from alert labels."""

    normalized = _normalize_labels(labels, field_name="labels", require_non_empty=True)
    canonical = json.dumps(
        dict(sorted(normalized.items())),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


fingerprint_from_labels = compute_fingerprint
alert_fingerprint = compute_fingerprint


class AlertSeverity(StrEnum):
    """Severity levels ordered from highest to lowest priority."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    DEBUG = "debug"

    @property
    def rank(self) -> int:
        """Return a numeric priority where critical is highest."""

        return {
            AlertSeverity.CRITICAL: 4,
            AlertSeverity.ERROR: 3,
            AlertSeverity.WARNING: 2,
            AlertSeverity.INFO: 1,
            AlertSeverity.DEBUG: 0,
        }[self]

    @classmethod
    def coerce(cls, value: AlertSeverity | str) -> AlertSeverity:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            try:
                return cls(normalized)
            except ValueError:
                pass
        raise AlertValidationError(
            f"Unsupported alert severity {value!r}",
            details={"allowed": [member.value for member in cls]},
        )


class AlertStatus(StrEnum):
    """Lifecycle states for an alert."""

    FIRING = "firing"
    RESOLVED = "resolved"
    ACKNOWLEDGED = "acknowledged"

    @classmethod
    def coerce(cls, value: AlertStatus | str) -> AlertStatus:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        raise AlertValidationError(
            f"Unsupported alert status {value!r}",
            details={"allowed": [member.value for member in cls]},
        )


AlertState = AlertStatus
Severity = AlertSeverity
Status = AlertStatus


@dataclass(frozen=True, slots=True)
class Alert:
    """Immutable alert snapshot with a label-derived fingerprint."""

    labels: Mapping[str, str]
    severity: AlertSeverity | str = AlertSeverity.WARNING
    status: AlertStatus | str = AlertStatus.FIRING
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    annotations: Mapping[str, str] = field(default_factory=dict)
    generator_url: str | None = None
    fingerprint: str | None = None
    acknowledged_at: datetime | None = None
    acknowledged_by: str | None = None
    ack_note: str | None = None

    def __post_init__(self) -> None:
        labels = _normalize_labels(self.labels)
        annotations = _normalize_labels(
            self.annotations,
            field_name="annotations",
            require_non_empty=False,
        )
        severity = AlertSeverity.coerce(self.severity)
        status = AlertStatus.coerce(self.status)
        starts_at = coerce_timestamp(
            utc_now() if self.starts_at is None else self.starts_at,
            field_name="starts_at",
        )
        ends_at = None if self.ends_at is None else coerce_timestamp(
            self.ends_at,
            field_name="ends_at",
        )
        if ends_at is not None and ends_at < starts_at:
            raise AlertValidationError(
                "ends_at must not be earlier than starts_at",
                details={"starts_at": format_timestamp(starts_at), "ends_at": format_timestamp(ends_at)},
            )
        generator_url = _optional_text(
            self.generator_url,
            field_name="generator_url",
            max_length=MAX_GENERATOR_URL_LENGTH,
        )
        acknowledged_at = None if self.acknowledged_at is None else coerce_timestamp(
            self.acknowledged_at,
            field_name="acknowledged_at",
        )
        acknowledged_by = _optional_text(self.acknowledged_by, field_name="acknowledged_by")
        ack_note = _optional_text(self.ack_note, field_name="ack_note")
        derived_fingerprint = compute_fingerprint(labels)
        if self.fingerprint is not None:
            validate_text(self.fingerprint, field_name="fingerprint", allow_empty=False)
            if self.fingerprint != derived_fingerprint:
                raise AlertValidationError(
                    "fingerprint does not match the supplied labels",
                    details={"fingerprint": self.fingerprint, "expected": derived_fingerprint},
                )
        object.__setattr__(self, "labels", labels)
        object.__setattr__(self, "annotations", annotations)
        object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "starts_at", starts_at)
        object.__setattr__(self, "ends_at", ends_at)
        object.__setattr__(self, "generator_url", generator_url)
        object.__setattr__(self, "fingerprint", derived_fingerprint)
        object.__setattr__(self, "acknowledged_at", acknowledged_at)
        object.__setattr__(self, "acknowledged_by", acknowledged_by)
        object.__setattr__(self, "ack_note", ack_note)

    @property
    def is_active(self) -> bool:
        """Whether the alert has not been resolved."""

        return self.status is not AlertStatus.RESOLVED

    @property
    def is_firing(self) -> bool:
        """Whether the alert is in the literal firing state."""

        return self.status is AlertStatus.FIRING

    @property
    def is_acknowledged(self) -> bool:
        """Whether the alert has been acknowledged."""

        return self.status is AlertStatus.ACKNOWLEDGED

    @property
    def is_resolved(self) -> bool:
        """Whether the alert has been resolved."""

        return self.status is AlertStatus.RESOLVED

    @property
    def note(self) -> str | None:
        """Alias for the acknowledgement note."""

        return self.ack_note

    def label(self, name: str, default: str | None = None) -> str | None:
        """Return one label value or a default."""

        return self.labels.get(name, default)

    def __hash__(self) -> int:
        return hash(
            (
                self.fingerprint,
                self.severity,
                self.status,
                self.starts_at,
                self.ends_at,
                tuple(sorted(self.annotations.items())),
                self.generator_url,
                self.acknowledged_at,
                self.acknowledged_by,
                self.ack_note,
            )
        )

    def with_status(
        self,
        status: AlertStatus | str,
        *,
        ends_at: datetime | None | object = _UNSET,
        acknowledged_at: datetime | None | object = _UNSET,
        acknowledged_by: str | None | object = _UNSET,
        ack_note: str | None | object = _UNSET,
        annotations: Mapping[str, str] | object = _UNSET,
    ) -> Alert:
        """Return a copy with lifecycle fields replaced."""

        return Alert(
            labels=self.labels,
            severity=self.severity,
            status=status,
            starts_at=self.starts_at,
            ends_at=cast(datetime | None, self.ends_at if ends_at is _UNSET else ends_at),
            annotations=cast(Mapping[str, str], self.annotations if annotations is _UNSET else annotations),
            generator_url=self.generator_url,
            fingerprint=self.fingerprint,
            acknowledged_at=cast(
                datetime | None,
                self.acknowledged_at if acknowledged_at is _UNSET else acknowledged_at,
            ),
            acknowledged_by=cast(
                str | None,
                self.acknowledged_by if acknowledged_by is _UNSET else acknowledged_by,
            ),
            ack_note=cast(str | None, self.ack_note if ack_note is _UNSET else ack_note),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the alert."""

        return {
            "fingerprint": self.fingerprint,
            "labels": dict(sorted(self.labels.items())),
            "annotations": dict(sorted(self.annotations.items())),
            "severity": self.severity.value,
            "status": self.status.value,
            "starts_at": format_timestamp(cast(datetime, self.starts_at)),
            "ends_at": None if self.ends_at is None else format_timestamp(self.ends_at),
            "generator_url": self.generator_url,
            "acknowledged_at": (
                None if self.acknowledged_at is None else format_timestamp(self.acknowledged_at)
            ),
            "acknowledged_by": self.acknowledged_by,
            "ack_note": self.ack_note,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Alert:
        """Build an alert from :meth:`to_dict` output or equivalent data."""

        if not isinstance(payload, Mapping):
            raise AlertValidationError(
                "alert payload must be a mapping",
                details={"value_type": type(payload).__name__},
            )
        if "labels" not in payload:
            raise AlertValidationError("alert payload requires labels", details={"field": "labels"})
        starts_at = payload.get("starts_at")
        ends_at = payload.get("ends_at")
        acknowledged_at = payload.get("acknowledged_at")
        return cls(
            labels=payload["labels"],
            severity=payload.get("severity", AlertSeverity.WARNING),
            status=payload.get("status", AlertStatus.FIRING),
            starts_at=None if starts_at is None else parse_timestamp(starts_at, field_name="starts_at"),
            ends_at=None if ends_at is None else parse_timestamp(ends_at, field_name="ends_at"),
            annotations=payload.get("annotations", {}),
            generator_url=payload.get("generator_url"),
            fingerprint=payload.get("fingerprint"),
            acknowledged_at=(
                None
                if acknowledged_at is None
                else parse_timestamp(acknowledged_at, field_name="acknowledged_at")
            ),
            acknowledged_by=payload.get("acknowledged_by"),
            ack_note=payload.get("ack_note", payload.get("note")),
        )

    def to_json(self) -> str:
        """Serialize the alert to canonical JSON."""

        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, payload: str) -> Alert:
        """Deserialize an alert from JSON."""

        try:
            decoded = json.loads(payload)
        except (TypeError, json.JSONDecodeError) as exc:
            raise AlertValidationError("invalid alert JSON", details={"error": str(exc)}) from exc
        return cls.from_dict(decoded)


@dataclass(frozen=True, slots=True)
class Acknowledgement:
    """Immutable acknowledgement history record."""

    fingerprint: str
    acknowledged_at: datetime
    actor: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        validate_text(self.fingerprint, field_name="fingerprint", allow_empty=False)
        object.__setattr__(
            self,
            "acknowledged_at",
            coerce_timestamp(self.acknowledged_at, field_name="acknowledged_at"),
        )
        object.__setattr__(self, "actor", _optional_text(self.actor, field_name="actor"))
        object.__setattr__(self, "note", _optional_text(self.note, field_name="note"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "acknowledged_at": format_timestamp(self.acknowledged_at),
            "actor": self.actor,
            "note": self.note,
        }


def alert_from_payload(payload: Alert | Mapping[str, Any]) -> Alert:
    """Coerce an alert instance or mapping into :class:`Alert`."""

    if isinstance(payload, Alert):
        return payload
    if isinstance(payload, Mapping):
        return Alert.from_dict(payload)
    raise AlertValidationError(
        "alert must be an Alert or mapping",
        details={"value_type": type(payload).__name__},
    )


def copy_alert(alert: Alert, **changes: Any) -> Alert:
    """Return an immutable copy of an alert using validated changes."""

    allowed = {item.name for item in fields(Alert)}
    unknown = set(changes) - allowed
    if unknown:
        raise AlertValidationError(
            "unknown alert fields",
            details={"fields": sorted(unknown)},
        )
    return replace(alert, **changes)


_MATCHER_EXPORTS = frozenset(
    {
        "LabelMatcher",
        "MatcherOp",
        "MatcherOperator",
        "coerce_matcher",
        "coerce_matchers",
        "matchers_match",
    }
)


def __getattr__(name: str) -> Any:
    if name in _MATCHER_EXPORTS:
        from . import routing

        return getattr(routing, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "Acknowledgement",
    "Alert",
    "AlertSeverity",
    "AlertState",
    "AlertStatus",
    "Clock",
    "ClockLike",
    "LabelMatcher",
    "MatcherOp",
    "MatcherOperator",
    "Severity",
    "Status",
    "UTC",
    "alert_fingerprint",
    "alert_from_payload",
    "coerce_matcher",
    "coerce_matchers",
    "coerce_duration",
    "coerce_timestamp",
    "compute_fingerprint",
    "copy_alert",
    "fingerprint_from_labels",
    "format_timestamp",
    "matchers_match",
    "parse_timestamp",
    "resolve_clock",
    "utc_now",
    "validate_text",
]

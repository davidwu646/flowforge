"""Immutable usage, quota, and reporting models for FlowForge metering."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import MeteringValidationError

MAX_IDENTIFIER_LENGTH = 128
MAX_EVENT_ID_LENGTH = 128
MAX_METADATA_ITEMS = 32
MAX_METADATA_VALUE_LENGTH = 256
DEFAULT_SLIDING_WINDOW_SECONDS = 3_600

_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}
_SAFE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")


class UsageMetric(StrEnum):
    """Billable usage dimensions recorded by the metering service."""

    REQUESTS = "requests"
    RUNS = "runs"
    NODE_EXECUTIONS = "node_executions"


class WindowType(StrEnum):
    """Supported aggregation and quota windows."""

    SLIDING = "sliding"
    DAILY = "daily"
    MONTHLY = "monthly"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise MeteringValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def validate_identifier(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    """Validate an opaque identifier without echoing its value in errors."""

    if not isinstance(value, str) or not value.strip():
        raise MeteringValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise MeteringValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={
                "field": field_name,
                "length": len(value),
                "max_length": max_length,
            },
        )
    if (
        any(character in _CONTROL_CHARACTERS for character in value)
        or _SAFE_IDENTIFIER_PATTERN.fullmatch(value) is None
    ):
        raise MeteringValidationError(
            f"{field_name} contains unsupported characters",
            details={"field": field_name},
        )
    return value


def validate_optional_identifier(
    value: object,
    *,
    field_name: str,
) -> str | None:
    """Validate an optional identifier."""

    if value is None:
        return None
    return validate_identifier(value, field_name=field_name)


def validate_non_negative_int(value: object, *, field_name: str) -> int:
    """Validate a non-negative integer, rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise MeteringValidationError(
            f"{field_name} must be a non-negative integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value < 0:
        raise MeteringValidationError(
            f"{field_name} must be a non-negative integer",
            details={"field": field_name, "value": value},
        )
    return value


def validate_positive_int(value: object, *, field_name: str) -> int:
    """Validate an integer strictly greater than zero."""

    normalized = validate_non_negative_int(value, field_name=field_name)
    if normalized == 0:
        raise MeteringValidationError(
            f"{field_name} must be greater than zero",
            details={"field": field_name, "value": normalized},
        )
    return normalized


def coerce_metric(value: object) -> UsageMetric:
    """Coerce a string or enum member to :class:`UsageMetric`."""

    if isinstance(value, UsageMetric):
        return value
    if not isinstance(value, str):
        raise MeteringValidationError(
            "metric must be a UsageMetric or string",
            details={"field": "metric", "value_type": type(value).__name__},
        )
    try:
        return UsageMetric(value)
    except ValueError as exc:
        raise MeteringValidationError(
            "metric is not a supported usage metric",
            details={
                "field": "metric",
                "allowed": tuple(metric.value for metric in UsageMetric),
            },
        ) from exc


def coerce_window(value: object) -> WindowType:
    """Coerce a string or enum member to :class:`WindowType`."""

    if isinstance(value, WindowType):
        return value
    if not isinstance(value, str):
        raise MeteringValidationError(
            "window must be a WindowType or string",
            details={"field": "window", "value_type": type(value).__name__},
        )
    try:
        return WindowType(value)
    except ValueError as exc:
        raise MeteringValidationError(
            "window is not a supported window type",
            details={
                "field": "window",
                "allowed": tuple(window.value for window in WindowType),
            },
        ) from exc


def _freeze_metadata(metadata: object) -> Mapping[str, str | int | float | bool | None]:
    if metadata is None:
        return MappingProxyType({})
    if not isinstance(metadata, Mapping):
        raise MeteringValidationError(
            "metadata must be a mapping or None",
            details={"field": "metadata", "value_type": type(metadata).__name__},
        )
    if len(metadata) > MAX_METADATA_ITEMS:
        raise MeteringValidationError(
            f"metadata must contain at most {MAX_METADATA_ITEMS} items",
            details={"field": "metadata", "max_items": MAX_METADATA_ITEMS},
        )
    frozen: dict[str, str | int | float | bool | None] = {}
    for key, value in metadata.items():
        if (
            not isinstance(key, str)
            or not key
            or len(key) > 64
            or any(character in _CONTROL_CHARACTERS for character in key)
        ):
            raise MeteringValidationError(
                "metadata keys must be short, non-empty strings",
                details={"field": "metadata"},
            )
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise MeteringValidationError(
                "metadata values must be JSON scalar values",
                details={"field": "metadata", "key": key},
            )
        if isinstance(value, str) and len(value) > MAX_METADATA_VALUE_LENGTH:
            raise MeteringValidationError(
                f"metadata string values must be at most {MAX_METADATA_VALUE_LENGTH} characters",
                details={"field": "metadata", "key": key},
            )
        frozen[key] = value
    return MappingProxyType(frozen)


@dataclass(frozen=True, slots=True)
class UsageEvent:
    """One immutable metered usage event attributed to a principal/API key."""

    event_id: str
    principal_id: str
    api_key_id: str | None
    occurred_at: datetime
    requests: int = 0
    runs: int = 0
    node_executions: int = 0
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "event_id",
            validate_identifier(
                self.event_id,
                field_name="event_id",
                max_length=MAX_EVENT_ID_LENGTH,
            ),
        )
        object.__setattr__(
            self,
            "principal_id",
            validate_identifier(self.principal_id, field_name="principal_id"),
        )
        object.__setattr__(
            self,
            "api_key_id",
            validate_optional_identifier(self.api_key_id, field_name="api_key_id"),
        )
        object.__setattr__(
            self,
            "occurred_at",
            ensure_utc(self.occurred_at, field_name="occurred_at"),
        )
        object.__setattr__(
            self,
            "requests",
            validate_non_negative_int(self.requests, field_name="requests"),
        )
        object.__setattr__(
            self,
            "runs",
            validate_non_negative_int(self.runs, field_name="runs"),
        )
        object.__setattr__(
            self,
            "node_executions",
            validate_non_negative_int(
                self.node_executions,
                field_name="node_executions",
            ),
        )
        if self.requests + self.runs + self.node_executions == 0:
            raise MeteringValidationError(
                "usage event must record at least one unit",
                details={"field": "usage"},
            )
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    def count_for(self, metric: UsageMetric) -> int:
        """Return the recorded quantity for *metric*."""

        if metric is UsageMetric.REQUESTS:
            return self.requests
        if metric is UsageMetric.RUNS:
            return self.runs
        return self.node_executions


@dataclass(frozen=True, slots=True)
class UsageAggregate:
    """Aggregated usage counters across one or more events."""

    requests: int = 0
    runs: int = 0
    node_executions: int = 0
    events: int = 0

    def __post_init__(self) -> None:
        for field_name in ("requests", "runs", "node_executions", "events"):
            object.__setattr__(
                self,
                field_name,
                validate_non_negative_int(
                    getattr(self, field_name),
                    field_name=field_name,
                ),
            )

    @classmethod
    def from_events(cls, events: Iterable[UsageEvent]) -> UsageAggregate:
        """Aggregate an iterable of usage events."""

        requests = runs = node_executions = event_count = 0
        for event in events:
            requests += event.requests
            runs += event.runs
            node_executions += event.node_executions
            event_count += 1
        return cls(
            requests=requests,
            runs=runs,
            node_executions=node_executions,
            events=event_count,
        )

    def count_for(self, metric: UsageMetric) -> int:
        """Return the aggregate quantity for *metric*."""

        if metric is UsageMetric.REQUESTS:
            return self.requests
        if metric is UsageMetric.RUNS:
            return self.runs
        return self.node_executions

    @property
    def total_units(self) -> int:
        """Return the sum of all metered units."""

        return self.requests + self.runs + self.node_executions

    def __add__(self, other: UsageAggregate) -> UsageAggregate:
        if not isinstance(other, UsageAggregate):
            return NotImplemented
        return UsageAggregate(
            requests=self.requests + other.requests,
            runs=self.runs + other.runs,
            node_executions=self.node_executions + other.node_executions,
            events=self.events + other.events,
        )


@dataclass(frozen=True, slots=True)
class QuotaDefinition:
    """A usage quota, optionally scoped to a principal and/or API key.

    A hard quota rejects usage that would push the projected count above
    ``limit``. A soft quota at or below ``limit`` is allowed and emits a
    :class:`QuotaWarning` when the threshold is crossed.
    """

    quota_id: str
    metric: UsageMetric
    window: WindowType
    limit: int
    soft_limit: int | None = None
    hard_limit: bool = True
    enabled: bool = True
    principal_id: str | None = None
    api_key_id: str | None = None
    window_seconds: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "quota_id",
            validate_identifier(self.quota_id, field_name="quota_id"),
        )
        object.__setattr__(self, "metric", coerce_metric(self.metric))
        object.__setattr__(self, "window", coerce_window(self.window))
        object.__setattr__(
            self,
            "limit",
            validate_positive_int(self.limit, field_name="limit"),
        )
        if self.soft_limit is not None:
            soft_limit = validate_positive_int(self.soft_limit, field_name="soft_limit")
            if soft_limit > self.limit:
                raise MeteringValidationError(
                    "soft_limit must not exceed limit",
                    details={"field": "soft_limit", "value": soft_limit, "limit": self.limit},
                )
            object.__setattr__(self, "soft_limit", soft_limit)
        for field_name in ("hard_limit", "enabled"):
            if not isinstance(getattr(self, field_name), bool):
                raise MeteringValidationError(
                    f"{field_name} must be a boolean",
                    details={
                        "field": field_name,
                        "value_type": type(getattr(self, field_name)).__name__,
                    },
                )
        object.__setattr__(
            self,
            "principal_id",
            validate_optional_identifier(self.principal_id, field_name="principal_id"),
        )
        object.__setattr__(
            self,
            "api_key_id",
            validate_optional_identifier(self.api_key_id, field_name="api_key_id"),
        )
        if self.window_seconds is not None:
            if self.window is not WindowType.SLIDING:
                raise MeteringValidationError(
                    "window_seconds is only valid for sliding windows",
                    details={"field": "window_seconds", "window": self.window.value},
                )
            object.__setattr__(
                self,
                "window_seconds",
                validate_positive_int(self.window_seconds, field_name="window_seconds"),
            )

    @property
    def warning_threshold(self) -> int | None:
        """Return the threshold at which this quota warns, if any."""

        if self.soft_limit is not None:
            return self.soft_limit
        if not self.hard_limit:
            return self.limit
        return None

    def applies_to(self, principal_id: str, api_key_id: str | None) -> bool:
        """Return whether this quota applies to the given attribution."""

        if not self.enabled:
            return False
        if self.principal_id is not None and self.principal_id != principal_id:
            return False
        if self.api_key_id is not None and self.api_key_id != api_key_id:
            return False
        return True


@dataclass(frozen=True, slots=True)
class QuotaUsage:
    """Effective status of one quota at a point in time."""

    quota_id: str
    metric: UsageMetric
    window: WindowType
    limit: int
    soft_limit: int | None
    hard_limit: bool
    used: int

    @property
    def remaining(self) -> int:
        """Units remaining before ``limit`` is reached."""

        return max(self.limit - self.used, 0)

    @property
    def warning_threshold(self) -> int | None:
        """Threshold at which the quota is considered warned."""

        if self.soft_limit is not None:
            return self.soft_limit
        if not self.hard_limit:
            return self.limit
        return None

    @property
    def warned(self) -> bool:
        """Whether usage has reached the warning threshold."""

        threshold = self.warning_threshold
        return threshold is not None and self.used >= threshold

    @property
    def at_limit(self) -> bool:
        """Whether usage has reached the configured limit."""

        return self.used >= self.limit

    @property
    def exceeded(self) -> bool:
        """Whether usage is strictly above the configured limit."""

        return self.used > self.limit


@dataclass(frozen=True, slots=True)
class QuotaWarning:
    """Non-sensitive warning emitted when usage crosses a soft threshold."""

    quota_id: str
    metric: UsageMetric
    window: WindowType
    limit: int
    threshold: int
    used: int
    projected: int
    hard_limit: bool


@dataclass(frozen=True, slots=True)
class QuotaCheckResult:
    """Read-only result of checking a projected usage increment."""

    allowed: bool
    warnings: tuple[QuotaWarning, ...]
    quotas: tuple[QuotaUsage, ...]
    violations: tuple[QuotaUsage, ...]


@dataclass(frozen=True, slots=True)
class QuotaEvaluation:
    """Internal/public evaluation payload passed through atomic store hooks."""

    allowed: bool
    warnings: tuple[QuotaWarning, ...] = ()
    quotas: tuple[QuotaUsage, ...] = ()
    violations: tuple[QuotaUsage, ...] = ()


@dataclass(frozen=True, slots=True)
class AtomicRecordResult:
    """Outcome of an atomic store check-and-append operation."""

    recorded: bool
    duplicate: bool
    evaluation: QuotaEvaluation | None = None
    existing_event: UsageEvent | None = None


@dataclass(frozen=True, slots=True)
class WindowBounds:
    """Resolved half-open or half-closed time bounds for a metering window."""

    window: WindowType
    start: datetime
    end: datetime
    start_inclusive: bool
    end_inclusive: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "window", coerce_window(self.window))
        object.__setattr__(self, "start", ensure_utc(self.start, field_name="start"))
        object.__setattr__(self, "end", ensure_utc(self.end, field_name="end"))
        if self.start > self.end:
            raise MeteringValidationError(
                "window start must not be later than end",
                details={"field": "start"},
            )
        for field_name in ("start_inclusive", "end_inclusive"):
            if not isinstance(getattr(self, field_name), bool):
                raise MeteringValidationError(
                    f"{field_name} must be a boolean",
                    details={"field": field_name},
                )

    def contains(self, timestamp: datetime) -> bool:
        """Return whether *timestamp* falls within these window bounds."""

        normalized = ensure_utc(timestamp, field_name="timestamp")
        after_start = (
            normalized >= self.start
            if self.start_inclusive
            else normalized > self.start
        )
        before_end = (
            normalized <= self.end
            if self.end_inclusive
            else normalized < self.end
        )
        return after_start and before_end


@dataclass(frozen=True, slots=True)
class WindowUsage:
    """Aggregated usage with the resolved half-open window boundaries."""

    window: WindowType
    start: datetime
    end: datetime
    usage: UsageAggregate

    def __post_init__(self) -> None:
        object.__setattr__(self, "window", coerce_window(self.window))
        object.__setattr__(self, "start", ensure_utc(self.start, field_name="start"))
        object.__setattr__(self, "end", ensure_utc(self.end, field_name="end"))


@dataclass(frozen=True, slots=True)
class MeteringDecision:
    """Result of an atomic quota check and usage record operation."""

    event: UsageEvent
    recorded: bool
    duplicate: bool
    warnings: tuple[QuotaWarning, ...]
    quotas: tuple[QuotaUsage, ...]

    @property
    def allowed(self) -> bool:
        """A decision only exists when the increment was allowed."""

        return True


@dataclass(frozen=True, slots=True)
class DailyUsageRow:
    """One day's aggregated usage in a report."""

    day: date
    usage: UsageAggregate


@dataclass(frozen=True, slots=True)
class KeyUsageRow:
    """One API-key/principal aggregation row in a usage report."""

    principal_id: str
    api_key_id: str | None
    usage: UsageAggregate


@dataclass(frozen=True, slots=True)
class UsageReport:
    """Usage report with daily and per-key aggregations."""

    start: datetime
    end: datetime
    principal_id: str | None
    api_key_id: str | None
    total: UsageAggregate
    by_day: tuple[DailyUsageRow, ...]
    by_key: tuple[KeyUsageRow, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", ensure_utc(self.start, field_name="start"))
        object.__setattr__(self, "end", ensure_utc(self.end, field_name="end"))
        if self.start >= self.end:
            raise MeteringValidationError(
                "report start must be earlier than end",
                details={"field": "start"},
            )

"""Notification contracts, deduplication, retry backoff, and dispatch."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from .errors import AlertNotificationError, AlertValidationError
from .grouping import GroupKey
from .models import (
    Alert,
    ClockLike,
    alert_from_payload,
    coerce_duration,
    coerce_timestamp,
    format_timestamp,
    resolve_clock,
    validate_text,
)


def _normalize_alerts(alerts: Alert | Iterable[Alert]) -> tuple[Alert, ...]:
    if isinstance(alerts, Alert):
        return (alerts,)
    if isinstance(alerts, Iterable) and not isinstance(alerts, (str, bytes, bytearray)):
        normalized = tuple(alerts)
    else:
        raise AlertNotificationError("alerts must be an Alert or iterable of alerts")
    if not normalized:
        raise AlertNotificationError("a notification requires at least one alert")
    if not all(isinstance(alert, Alert) for alert in normalized):
        raise AlertNotificationError("every notification alert must be an Alert")
    return normalized


def _normalize_group_key(group_key: object | None) -> GroupKey | None:
    if group_key is None:
        return None
    if isinstance(group_key, (str, bytes, bytearray)):
        raise AlertNotificationError("group_key must be a tuple of label values")
    if isinstance(group_key, Iterable):
        return tuple(str(item) for item in group_key)
    raise AlertNotificationError("group_key must be iterable or None")


@dataclass(frozen=True, slots=True)
class Notification:
    """An immutable notification destined for one receiver."""

    receiver: str
    alerts: tuple[Alert, ...]
    group_key: GroupKey | None = None
    reason: str = "firing"
    created_at: datetime | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            receiver = validate_text(
                self.receiver,
                field_name="receiver",
                allow_empty=False,
                max_length=256,
            )
            alerts = _normalize_alerts(self.alerts)
            group_key = _normalize_group_key(self.group_key)
            reason = validate_text(
                self.reason,
                field_name="notification reason",
                allow_empty=False,
                max_length=256,
            )
            created_at = None if self.created_at is None else coerce_timestamp(
                self.created_at,
                field_name="created_at",
            )
            if not isinstance(self.metadata, Mapping):
                raise AlertNotificationError("notification metadata must be a mapping")
            metadata: dict[str, str] = {}
            for key, value in self.metadata.items():
                metadata_key = validate_text(
                    key,
                    field_name="metadata key",
                    allow_empty=False,
                    max_length=256,
                )
                metadata[metadata_key] = validate_text(
                    value,
                    field_name=f"metadata[{metadata_key!r}]",
                    max_length=2_000,
                )
        except AlertValidationError as exc:
            if isinstance(exc, AlertNotificationError):
                raise
            raise AlertNotificationError(exc.message, details=dict(exc.details)) from exc
        object.__setattr__(self, "receiver", receiver)
        object.__setattr__(self, "alerts", alerts)
        object.__setattr__(self, "group_key", group_key)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "metadata", MappingProxyType(metadata))

    @property
    def fingerprints(self) -> tuple[str, ...]:
        return tuple(alert.fingerprint for alert in self.alerts)

    @property
    def dedupe_key(self) -> str:
        return notification_dedupe_key(self)

    def with_created_at(self, timestamp: datetime) -> Notification:
        return replace(
            self,
            created_at=coerce_timestamp(timestamp, field_name="created_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receiver": self.receiver,
            "alerts": [alert.to_dict() for alert in self.alerts],
            "group_key": None if self.group_key is None else list(self.group_key),
            "reason": self.reason,
            "created_at": None if self.created_at is None else format_timestamp(self.created_at),
            "metadata": dict(self.metadata),
            "dedupe_key": self.dedupe_key,
        }


def notification_dedupe_key(
    receiver: str | Notification,
    alerts: Alert | Iterable[Alert] | None = None,
    *,
    group_key: GroupKey | None = None,
    reason: str | None = None,
) -> str:
    """Compute a deterministic notification key from receiver and alert content."""

    if isinstance(receiver, Notification):
        notification = receiver
    else:
        if alerts is None:
            raise AlertNotificationError("alerts are required when computing a notification key")
        notification = Notification(
            receiver=receiver,
            alerts=_normalize_alerts(alerts),
            group_key=group_key,
            reason="firing" if reason is None else reason,
        )
    alert_payloads = []
    for alert in sorted(notification.alerts, key=lambda item: item.fingerprint):
        starts_at = coerce_timestamp(alert.starts_at)
        alert_payloads.append(
            {
                "fingerprint": alert.fingerprint,
                "status": alert.status.value,
                "severity": alert.severity.value,
                "starts_at": format_timestamp(starts_at),
                "ends_at": None if alert.ends_at is None else format_timestamp(alert.ends_at),
                "annotations": dict(sorted(alert.annotations.items())),
            }
        )
    canonical = json.dumps(
        {
            "receiver": notification.receiver,
            "reason": notification.reason,
            "group_key": None if notification.group_key is None else list(notification.group_key),
            "alerts": alert_payloads,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@runtime_checkable
class Notifier(Protocol):
    """Protocol implemented by notification sinks."""

    def send(self, notification: Notification) -> None:
        """Deliver one notification."""


class InMemoryNotifier:
    """Thread-safe in-memory notifier that records delivered notifications."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._notifications: list[Notification] = []

    def send(self, notification: Notification) -> None:
        if not isinstance(notification, Notification):
            raise AlertNotificationError(
                "notifier requires a Notification instance",
                details={"value_type": type(notification).__name__},
            )
        with self._lock:
            self._notifications.append(notification)

    @property
    def notifications(self) -> list[Notification]:
        with self._lock:
            return list(self._notifications)

    @property
    def records(self) -> tuple[Notification, ...]:
        with self._lock:
            return tuple(self._notifications)

    @property
    def sent(self) -> list[Notification]:
        return self.notifications

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._notifications)

    @property
    def last(self) -> Notification | None:
        with self._lock:
            return self._notifications[-1] if self._notifications else None

    def by_receiver(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {}
            for notification in self._notifications:
                counts[notification.receiver] = counts.get(notification.receiver, 0) + 1
            return counts

    def clear(self) -> int:
        with self._lock:
            count = len(self._notifications)
            self._notifications.clear()
        return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._notifications)

    def __iter__(self) -> Iterable[Notification]:
        return iter(self.notifications)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Exponential retry policy with deterministic capped backoff."""

    max_attempts: int = 3
    base_delay: timedelta | float = timedelta(seconds=1)
    factor: float = 2.0
    max_delay: timedelta | float = timedelta(minutes=5)

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int):
            raise AlertNotificationError("max_attempts must be an integer")
        if self.max_attempts < 1:
            raise AlertNotificationError("max_attempts must be at least 1")
        base = coerce_duration(self.base_delay, field_name="base_delay")
        maximum = coerce_duration(self.max_delay, field_name="max_delay")
        if base is None or maximum is None:
            raise AlertNotificationError("retry delays must be positive")
        if maximum < base:
            raise AlertNotificationError("max_delay must be greater than or equal to base_delay")
        if isinstance(self.factor, bool) or not isinstance(self.factor, (int, float)):
            raise AlertNotificationError("factor must be a finite number >= 1")
        factor = float(self.factor)
        if not math.isfinite(factor) or factor < 1.0:
            raise AlertNotificationError("factor must be a finite number >= 1")
        object.__setattr__(self, "base_delay", base)
        object.__setattr__(self, "max_delay", maximum)
        object.__setattr__(self, "factor", factor)

    def delay_for(self, attempt: int) -> timedelta:
        """Return the backoff delay after the given 1-based failed attempt."""

        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise AlertNotificationError("attempt must be an integer >= 1")
        base = self.base_delay
        maximum = self.max_delay
        assert isinstance(base, timedelta) and isinstance(maximum, timedelta)
        try:
            seconds = base.total_seconds() * (self.factor ** (attempt - 1))
        except OverflowError:
            return maximum
        return timedelta(seconds=min(seconds, maximum.total_seconds()))

    def should_retry(self, attempt: int) -> bool:
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise AlertNotificationError("attempt must be an integer >= 1")
        return attempt < self.max_attempts

    def next_retry_at(self, attempt: int, now: datetime) -> datetime | None:
        if not self.should_retry(attempt):
            return None
        current = coerce_timestamp(now, field_name="now")
        return current + self.delay_for(attempt)

    def to_dict(self) -> dict[str, Any]:
        base = self.base_delay
        maximum = self.max_delay
        assert isinstance(base, timedelta) and isinstance(maximum, timedelta)
        return {
            "max_attempts": self.max_attempts,
            "base_delay_seconds": base.total_seconds(),
            "factor": self.factor,
            "max_delay_seconds": maximum.total_seconds(),
        }


def retry_backoff(
    attempt: int,
    base_delay: timedelta | float = timedelta(seconds=1),
    factor: float = 2.0,
    max_delay: timedelta | float = timedelta(minutes=5),
) -> timedelta:
    """Pure exponential backoff calculation for a 1-based failed attempt."""

    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise AlertNotificationError("attempt must be an integer >= 1")
    policy = RetryPolicy(
        max_attempts=max(attempt, 1),
        base_delay=base_delay,
        factor=factor,
        max_delay=max_delay,
    )
    return policy.delay_for(attempt)


compute_backoff = retry_backoff
backoff_delay = retry_backoff


class NotificationDeduplicator:
    """Suppress identical notifications inside an injectable time window."""

    def __init__(
        self,
        window: timedelta | float = timedelta(minutes=5),
        *,
        clock: ClockLike | None = None,
        max_entries: int = 10_000,
    ) -> None:
        normalized = coerce_duration(window, field_name="window", allow_zero=True)
        if normalized is None:
            raise AlertNotificationError("dedupe window is required")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise AlertNotificationError("max_entries must be an integer >= 1")
        self._window = normalized
        self._clock = resolve_clock(clock)
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._seen: dict[str, datetime] = {}

    @property
    def window(self) -> timedelta:
        return self._window

    def _now(self, now: datetime | None) -> datetime:
        return self._clock() if now is None else coerce_timestamp(now, field_name="now")

    def _key(self, target: Notification | str) -> str:
        if isinstance(target, Notification):
            return target.dedupe_key
        if isinstance(target, str) and target:
            return target
        raise AlertNotificationError("dedupe target must be a Notification or non-empty key")

    def is_duplicate(self, notification: Notification | str, *, now: datetime | None = None) -> bool:
        current = self._now(now)
        key = self._key(notification)
        with self._lock:
            last = self._seen.get(key)
            if last is None:
                return False
            if current - last < self._window:
                return True
            del self._seen[key]
            return False

    def should_send(self, notification: Notification | str, *, now: datetime | None = None) -> bool:
        return not self.is_duplicate(notification, now=now)

    def mark_sent(self, notification: Notification | str, *, now: datetime | None = None) -> None:
        current = self._now(now)
        key = self._key(notification)
        with self._lock:
            self._seen[key] = current
            if len(self._seen) > self._max_entries:
                oldest = min(self._seen, key=lambda item: (self._seen[item], item))
                del self._seen[oldest]

    record = mark_sent

    def accept(self, notification: Notification | str, *, now: datetime | None = None) -> bool:
        if self.is_duplicate(notification, now=now):
            return False
        self.mark_sent(notification, now=now)
        return True

    def prune(self, *, now: datetime | None = None) -> int:
        current = self._now(now)
        with self._lock:
            expired = [
                key for key, last in self._seen.items() if current - last >= self._window
            ]
            for key in expired:
                del self._seen[key]
        return len(expired)

    def forget(self, notification: Notification | str) -> bool:
        key = self._key(notification)
        with self._lock:
            return self._seen.pop(key, None) is not None

    def clear(self) -> int:
        with self._lock:
            count = len(self._seen)
            self._seen.clear()
        return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


NotificationDeduper = NotificationDeduplicator


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Outcome of attempting to deliver one notification."""

    notification: Notification
    delivered: bool
    deduplicated: bool = False
    attempts: int = 0
    retry_delays: tuple[timedelta, ...] = ()
    next_retry_at: datetime | None = None
    error: str | None = None

    @property
    def success(self) -> bool:
        return self.delivered

    @property
    def deduped(self) -> bool:
        return self.deduplicated


class NotificationDispatcher:
    """Deliver notifications with dedupe and non-blocking retry attempts."""

    def __init__(
        self,
        notifier: Notifier | Callable[[Notification], None],
        *,
        deduplicator: NotificationDeduplicator | None = None,
        retry_policy: RetryPolicy | None = None,
        clock: ClockLike | None = None,
        dedupe_window: timedelta | float = timedelta(minutes=5),
        dedupe: bool = True,
    ) -> None:
        if not callable(getattr(notifier, "send", None)) and not callable(notifier):
            raise AlertNotificationError("notifier must expose send() or be callable")
        self._notifier = notifier
        self._clock = resolve_clock(clock)
        self._dedupe_enabled = dedupe
        self._deduplicator = (
            deduplicator
            if deduplicator is not None
            else NotificationDeduplicator(dedupe_window, clock=clock)
        )
        self._retry_policy = RetryPolicy() if retry_policy is None else retry_policy
        if not isinstance(self._retry_policy, RetryPolicy):
            raise AlertNotificationError("retry_policy must be a RetryPolicy")

    @property
    def deduplicator(self) -> NotificationDeduplicator:
        return self._deduplicator

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._retry_policy

    def _now(self, now: datetime | None) -> datetime:
        return self._clock() if now is None else coerce_timestamp(now, field_name="now")

    def _send(self, notification: Notification) -> None:
        send = getattr(self._notifier, "send", None)
        if callable(send):
            send(notification)
            return
        if callable(self._notifier):
            self._notifier(notification)
            return
        raise AlertNotificationError("notifier is not callable")

    def dispatch(self, notification: Notification, *, now: datetime | None = None) -> DispatchResult:
        if not isinstance(notification, Notification):
            raise AlertNotificationError(
                "dispatch requires a Notification instance",
                details={"value_type": type(notification).__name__},
            )
        current = self._now(now)
        prepared = (
            notification.with_created_at(current)
            if notification.created_at is None
            else notification
        )
        if self._dedupe_enabled and self._deduplicator.is_duplicate(prepared, now=current):
            return DispatchResult(
                notification=prepared,
                delivered=False,
                deduplicated=True,
                attempts=0,
            )
        policy = self._retry_policy
        retry_delays: list[timedelta] = []
        last_error: str | None = None
        for attempt in range(1, policy.max_attempts + 1):
            try:
                self._send(prepared)
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
                if attempt < policy.max_attempts:
                    retry_delays.append(policy.delay_for(attempt))
                    continue
                next_retry = current + policy.delay_for(attempt)
                return DispatchResult(
                    notification=prepared,
                    delivered=False,
                    attempts=attempt,
                    retry_delays=tuple(retry_delays),
                    next_retry_at=next_retry,
                    error=last_error,
                )
            if self._dedupe_enabled:
                self._deduplicator.mark_sent(prepared, now=current)
            return DispatchResult(
                notification=prepared,
                delivered=True,
                attempts=attempt,
                retry_delays=tuple(retry_delays),
            )
        return DispatchResult(
            notification=prepared,
            delivered=False,
            attempts=policy.max_attempts,
            retry_delays=tuple(retry_delays),
            error=last_error or "notification delivery failed",
        )

    send = dispatch

    def dispatch_many(
        self,
        notifications: Iterable[Notification],
        *,
        now: datetime | None = None,
    ) -> tuple[DispatchResult, ...]:
        return tuple(self.dispatch(notification, now=now) for notification in notifications)

    def notify(
        self,
        receiver: str,
        alerts: Alert | Iterable[Alert],
        *,
        group_key: GroupKey | None = None,
        reason: str = "firing",
        metadata: Mapping[str, str] | None = None,
        now: datetime | None = None,
    ) -> DispatchResult:
        normalized_alerts = _normalize_alerts(alerts)
        notification = Notification(
            receiver=receiver,
            alerts=normalized_alerts,
            group_key=group_key,
            reason=reason,
            metadata={} if metadata is None else metadata,
        )
        return self.dispatch(notification, now=now)


__all__ = [
    "DispatchResult",
    "InMemoryNotifier",
    "Notification",
    "NotificationDeduplicator",
    "NotificationDeduper",
    "NotificationDispatcher",
    "Notifier",
    "RetryPolicy",
    "backoff_delay",
    "compute_backoff",
    "notification_dedupe_key",
    "retry_backoff",
]

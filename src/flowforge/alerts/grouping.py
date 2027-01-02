"""Alert grouping and pure notification schedule computation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, TypeAlias

from .errors import AlertGroupNotFoundError, AlertGroupingError, AlertValidationError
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


GroupKey: TypeAlias = tuple[str, ...]
_DEFAULT_GROUP_WAIT = timedelta(seconds=30)
_DEFAULT_GROUP_INTERVAL = timedelta(minutes=5)
_DEFAULT_REPEAT_INTERVAL = timedelta(hours=4)


def _normalize_group_by(group_by: Iterable[str] | str) -> tuple[str, ...]:
    if isinstance(group_by, str):
        raw: Iterable[str] = tuple(
            part.strip() for part in group_by.split(",") if part.strip()
        ) if "," in group_by else (group_by,)
    elif isinstance(group_by, Iterable) and not isinstance(group_by, (bytes, bytearray)):
        raw = group_by
    else:
        raise AlertGroupingError("group_by must be a label name or iterable of label names")
    normalized: list[str] = []
    seen: set[str] = set()
    for label in raw:
        try:
            validated = validate_text(
                label,
                field_name="group_by label",
                allow_empty=False,
                max_length=256,
            )
        except AlertValidationError as exc:
            raise AlertGroupingError(exc.message, details=dict(exc.details)) from exc
        if validated not in seen:
            seen.add(validated)
            normalized.append(validated)
    return tuple(normalized)


def group_key_for(alert: Alert, group_by: Iterable[str] | str) -> GroupKey:
    """Return the tuple of group label values for an alert."""

    labels = alert.labels if isinstance(alert, Alert) else alert
    if not isinstance(labels, Mapping):
        raise AlertGroupingError("group_key_for requires an Alert or label mapping")
    return tuple(str(labels.get(label, "")) for label in _normalize_group_by(group_by))


def group_alerts(
    alerts: Iterable[Alert],
    group_by: Iterable[str] | str = ("alertname",),
) -> dict[GroupKey, list[Alert]]:
    """Purely partition alerts by group labels while preserving input order."""

    normalized_group_by = _normalize_group_by(group_by)
    grouped: dict[GroupKey, list[Alert]] = {}
    for alert in alerts:
        if not isinstance(alert, Alert):
            raise AlertGroupingError("group_alerts requires Alert instances")
        key = group_key_for(alert, normalized_group_by)
        grouped.setdefault(key, []).append(alert)
    return grouped


def compute_next_notification(
    first_seen: datetime,
    *,
    last_notified_at: datetime | None = None,
    changed: bool = True,
    group_wait: timedelta | float = _DEFAULT_GROUP_WAIT,
    group_interval: timedelta | float = _DEFAULT_GROUP_INTERVAL,
    repeat_interval: timedelta | float = _DEFAULT_REPEAT_INTERVAL,
) -> datetime:
    """Compute the next notification time without reading a clock."""

    try:
        start = coerce_timestamp(first_seen, field_name="first_seen")
        wait = coerce_duration(group_wait, field_name="group_wait", allow_zero=True)
        interval = coerce_duration(group_interval, field_name="group_interval", allow_zero=True)
        repeat = coerce_duration(repeat_interval, field_name="repeat_interval", allow_zero=True)
    except AlertValidationError as exc:
        raise AlertGroupingError(exc.message, details=dict(exc.details)) from exc
    assert wait is not None and interval is not None and repeat is not None
    if last_notified_at is None:
        return start + wait
    notified = coerce_timestamp(last_notified_at, field_name="last_notified_at")
    return notified + (interval if changed else repeat)


next_notification_time = compute_next_notification
compute_next_notification_at = compute_next_notification


@dataclass(frozen=True, slots=True)
class AlertGroup:
    """Immutable snapshot of an alert group and its next notification time."""

    key: GroupKey
    labels: Mapping[str, str]
    alerts: tuple[Alert, ...]
    first_seen: datetime
    last_seen: datetime
    last_notified_at: datetime | None
    next_notify_at: datetime
    pending: bool

    @property
    def fingerprints(self) -> tuple[str, ...]:
        return tuple(alert.fingerprint for alert in self.alerts)

    def is_due(self, now: datetime) -> bool:
        return self.next_notify_at <= coerce_timestamp(now, field_name="now")

    @property
    def next_due_at(self) -> datetime:
        return self.next_notify_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": list(self.key),
            "labels": dict(self.labels),
            "fingerprints": list(self.fingerprints),
            "first_seen": format_timestamp(self.first_seen),
            "last_seen": format_timestamp(self.last_seen),
            "last_notified_at": (
                None if self.last_notified_at is None else format_timestamp(self.last_notified_at)
            ),
            "next_notify_at": format_timestamp(self.next_notify_at),
            "pending": self.pending,
        }


@dataclass(slots=True)
class _GroupState:
    key: GroupKey
    labels: dict[str, str]
    alerts: dict[str, Alert]
    first_seen: datetime
    last_seen: datetime
    last_notified_at: datetime | None
    notified_alerts: dict[str, Alert]


class Grouping:
    """Stateful grouping scheduler driven by an injectable clock and explicit now."""

    def __init__(
        self,
        group_by: Iterable[str] | str = ("alertname",),
        group_wait: timedelta | float = _DEFAULT_GROUP_WAIT,
        group_interval: timedelta | float = _DEFAULT_GROUP_INTERVAL,
        repeat_interval: timedelta | float = _DEFAULT_REPEAT_INTERVAL,
        *,
        clock: ClockLike | None = None,
    ) -> None:
        self._group_by = _normalize_group_by(group_by)
        try:
            wait = coerce_duration(group_wait, field_name="group_wait", allow_zero=True)
            interval = coerce_duration(group_interval, field_name="group_interval", allow_zero=True)
            repeat = coerce_duration(repeat_interval, field_name="repeat_interval", allow_zero=True)
        except AlertValidationError as exc:
            raise AlertGroupingError(exc.message, details=dict(exc.details)) from exc
        assert wait is not None and interval is not None and repeat is not None
        self._group_wait = wait
        self._group_interval = interval
        self._repeat_interval = repeat
        self._clock = resolve_clock(clock)
        self._groups: dict[GroupKey, _GroupState] = {}

    @property
    def group_by(self) -> tuple[str, ...]:
        return self._group_by

    @property
    def group_wait(self) -> timedelta:
        return self._group_wait

    @property
    def group_interval(self) -> timedelta:
        return self._group_interval

    @property
    def repeat_interval(self) -> timedelta:
        return self._repeat_interval

    def _now(self, now: datetime | None) -> datetime:
        return self._clock() if now is None else coerce_timestamp(now, field_name="now")

    def group_key(self, alert: Alert) -> GroupKey:
        if not isinstance(alert, Alert):
            raise AlertGroupingError("group_key requires an Alert")
        return group_key_for(alert, self._group_by)

    def group_labels(self, alert: Alert) -> Mapping[str, str]:
        if not isinstance(alert, Alert):
            raise AlertGroupingError("group_labels requires an Alert")
        return MappingProxyType(
            {label: alert.labels.get(label, "") for label in self._group_by}
        )

    def group_alerts(self, alerts: Iterable[Alert]) -> dict[GroupKey, list[Alert]]:
        return group_alerts(alerts, self._group_by)

    def _next_due(self, state: _GroupState) -> datetime:
        if state.last_notified_at is None:
            return state.first_seen + self._group_wait
        changed = state.alerts != state.notified_alerts
        interval = self._group_interval if changed else self._repeat_interval
        return state.last_notified_at + interval

    def _snapshot(self, state: _GroupState) -> AlertGroup:
        pending = state.last_notified_at is None or state.alerts != state.notified_alerts
        return AlertGroup(
            key=state.key,
            labels=MappingProxyType(dict(state.labels)),
            alerts=tuple(state.alerts.values()),
            first_seen=state.first_seen,
            last_seen=state.last_seen,
            last_notified_at=state.last_notified_at,
            next_notify_at=self._next_due(state),
            pending=pending,
        )

    def ingest(self, alert: Alert | Mapping[str, Any], *, now: datetime | None = None) -> AlertGroup:
        """Add or update an alert in its group and return the new snapshot."""

        normalized = alert_from_payload(alert)
        current = self._now(now)
        key = self.group_key(normalized)
        state = self._groups.get(key)
        if state is None:
            state = _GroupState(
                key=key,
                labels={label: normalized.labels.get(label, "") for label in self._group_by},
                alerts={normalized.fingerprint: normalized},
                first_seen=current,
                last_seen=current,
                last_notified_at=None,
                notified_alerts={},
            )
            self._groups[key] = state
        else:
            state.alerts[normalized.fingerprint] = normalized
            if current > state.last_seen:
                state.last_seen = current
        return self._snapshot(state)

    add = ingest
    record = ingest
    observe = ingest
    schedule = ingest

    def _coerce_key(self, key: GroupKey | Alert | Iterable[str]) -> GroupKey:
        if isinstance(key, Alert):
            return self.group_key(key)
        if isinstance(key, (str, bytes, bytearray)):
            raise AlertGroupingError("group key must be a tuple of label values")
        try:
            normalized = tuple(key)
        except TypeError as exc:
            raise AlertGroupingError("group key must be iterable") from exc
        if len(normalized) != len(self._group_by):
            raise AlertGroupingError(
                "group key length does not match group_by",
                details={"expected": len(self._group_by), "actual": len(normalized)},
            )
        return tuple(str(value) for value in normalized)

    def get(self, key: GroupKey | Alert | Iterable[str]) -> AlertGroup:
        normalized = self._coerce_key(key)
        try:
            state = self._groups[normalized]
        except KeyError as exc:
            raise AlertGroupNotFoundError(normalized) from exc
        return self._snapshot(state)

    def next_notification_at(
        self,
        key: GroupKey | Alert | Iterable[str],
        *,
        now: datetime | None = None,
    ) -> datetime | None:
        """Return the next due time for a group without mutating it."""

        if now is not None:
            coerce_timestamp(now, field_name="now")
        normalized = self._coerce_key(key)
        state = self._groups.get(normalized)
        return None if state is None else self._next_due(state)

    def is_due(
        self,
        key: GroupKey | Alert | Iterable[str],
        *,
        now: datetime | None = None,
    ) -> bool:
        current = self._now(now)
        normalized = self._coerce_key(key)
        state = self._groups.get(normalized)
        return state is not None and self._next_due(state) <= current

    def due_groups(self, *, now: datetime | None = None) -> tuple[AlertGroup, ...]:
        """Return groups due at ``now`` without changing notification state."""

        current = self._now(now)
        due_states = [
            state
            for state in self._groups.values()
            if self._next_due(state) <= current
        ]
        due_states.sort(key=lambda state: (self._next_due(state), state.key))
        return tuple(self._snapshot(state) for state in due_states)

    due = due_groups

    def notify_due(self, *, now: datetime | None = None) -> tuple[AlertGroup, ...]:
        """Return due groups and mark them notified at ``now``."""

        current = self._now(now)
        due_states = [
            state
            for state in self._groups.values()
            if self._next_due(state) <= current
        ]
        due_states.sort(key=lambda state: (self._next_due(state), state.key))
        snapshots: list[AlertGroup] = []
        for state in due_states:
            state.last_notified_at = current
            state.notified_alerts = dict(state.alerts)
            snapshots.append(self._snapshot(state))
        return tuple(snapshots)

    def mark_notified(
        self,
        key: GroupKey | Alert | Iterable[str],
        *,
        now: datetime | None = None,
    ) -> AlertGroup:
        current = self._now(now)
        normalized = self._coerce_key(key)
        try:
            state = self._groups[normalized]
        except KeyError as exc:
            raise AlertGroupNotFoundError(normalized) from exc
        state.last_notified_at = current
        state.notified_alerts = dict(state.alerts)
        return self._snapshot(state)

    def groups(self) -> tuple[AlertGroup, ...]:
        snapshots = [self._snapshot(state) for state in self._groups.values()]
        snapshots.sort(key=lambda group: (group.first_seen, group.key))
        return tuple(snapshots)

    def pending_groups(self) -> tuple[AlertGroup, ...]:
        return tuple(group for group in self.groups() if group.pending)

    def next_due(self) -> tuple[tuple[GroupKey, datetime], ...]:
        entries = [(state.key, self._next_due(state)) for state in self._groups.values()]
        entries.sort(key=lambda item: (item[1], item[0]))
        return tuple(entries)

    def remove_group(self, key: GroupKey | Alert | Iterable[str]) -> bool:
        normalized = self._coerce_key(key)
        return self._groups.pop(normalized, None) is not None

    def clear(self) -> None:
        self._groups.clear()

    def __len__(self) -> int:
        return len(self._groups)


GroupingScheduler = Grouping


__all__ = [
    "AlertGroup",
    "GroupKey",
    "Grouping",
    "GroupingScheduler",
    "compute_next_notification",
    "compute_next_notification_at",
    "group_alerts",
    "group_key_for",
    "next_notification_time",
]

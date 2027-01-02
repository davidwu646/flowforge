"""In-memory alert lifecycle manager with deduplication and querying."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from .errors import AlertNotFoundError, AlertStateError, AlertValidationError
from .grouping import Grouping
from .inhibition import Inhibition
from .models import (
    Acknowledgement,
    Alert,
    AlertSeverity,
    AlertStatus,
    ClockLike,
    alert_from_payload,
    coerce_duration,
    coerce_timestamp,
    compute_fingerprint,
    resolve_clock,
    validate_text,
)
from .notify import NotificationDispatcher, Notifier
from .routing import Routing, coerce_matchers
from .silences import SilenceManager


class AlertManager:
    """Thread-safe in-memory lifecycle manager for deduplicated alerts."""

    def __init__(
        self,
        *,
        clock: ClockLike | None = None,
        expiry: timedelta | float | None = None,
        resolve_after: timedelta | float | None = None,
        default_ttl: timedelta | float | None = None,
        ttl: timedelta | float | None = None,
        routing: Routing | None = None,
        silences: SilenceManager | None = None,
        inhibition: Inhibition | None = None,
        grouping: Grouping | None = None,
        notifier: Notifier | None = None,
        dispatcher: NotificationDispatcher | None = None,
    ) -> None:
        supplied_expiry = [
            value for value in (expiry, resolve_after, default_ttl, ttl) if value is not None
        ]
        if len(supplied_expiry) > 1:
            raise AlertValidationError(
                "specify only one of expiry, resolve_after, default_ttl, or ttl"
            )
        normalized_expiry = (
            None
            if not supplied_expiry
            else coerce_duration(supplied_expiry[0], field_name="expiry", allow_zero=True)
        )
        if routing is not None and not isinstance(routing, Routing):
            raise AlertValidationError("routing must be a Routing instance")
        if silences is not None and not isinstance(silences, SilenceManager):
            raise AlertValidationError("silences must be a SilenceManager instance")
        if inhibition is not None and not isinstance(inhibition, Inhibition):
            raise AlertValidationError("inhibition must be an Inhibition instance")
        if grouping is not None and not isinstance(grouping, Grouping):
            raise AlertValidationError("grouping must be a Grouping instance")
        if dispatcher is not None and not isinstance(dispatcher, NotificationDispatcher):
            raise AlertValidationError("dispatcher must be a NotificationDispatcher instance")
        self._clock = resolve_clock(clock)
        self._expiry = normalized_expiry
        self._routing = routing
        self._silences = silences
        self._inhibition = inhibition
        self._grouping = grouping
        self._notifier = notifier
        self._dispatcher = dispatcher
        self._lock = threading.RLock()
        self._alerts: dict[str, Alert] = {}
        self._ack_history: dict[str, list[Acknowledgement]] = {}

    @property
    def routing(self) -> Routing | None:
        return self._routing

    @property
    def silences(self) -> SilenceManager | None:
        return self._silences

    @property
    def inhibition(self) -> Inhibition | None:
        return self._inhibition

    @property
    def grouping(self) -> Grouping | None:
        return self._grouping

    def _now(self, now: datetime | None) -> datetime:
        return self._clock() if now is None else coerce_timestamp(now, field_name="now")

    @staticmethod
    def _fingerprint(value: str | Alert) -> str:
        if isinstance(value, Alert):
            return value.fingerprint
        return validate_text(
            value,
            field_name="fingerprint",
            allow_empty=False,
            max_length=256,
        )

    def _require_locked(self, fingerprint: str) -> Alert:
        try:
            return self._alerts[fingerprint]
        except KeyError as exc:
            raise AlertNotFoundError(fingerprint) from exc

    def _expire_due_locked(self, current: datetime) -> list[Alert]:
        resolved: list[Alert] = []
        for fingerprint, alert in list(self._alerts.items()):
            if alert.is_active and alert.ends_at is not None and alert.ends_at <= current:
                updated = alert.with_status(AlertStatus.RESOLVED, ends_at=alert.ends_at)
                self._alerts[fingerprint] = updated
                resolved.append(updated)
        return resolved

    def _merge(self, existing: Alert, incoming: Alert, current: datetime) -> Alert:
        annotations = dict(existing.annotations)
        annotations.update(incoming.annotations)
        generator_url = incoming.generator_url or existing.generator_url
        new_episode = existing.is_resolved and incoming.is_active
        if new_episode:
            starts_at = incoming.starts_at
            status = incoming.status
            ends_at = incoming.ends_at
            if ends_at is None and self._expiry is not None:
                ends_at = starts_at + self._expiry
            ack_at = incoming.acknowledged_at
            ack_by = incoming.acknowledged_by
            ack_note = incoming.ack_note
        elif existing.is_resolved and incoming.is_resolved:
            starts_at = existing.starts_at
            status = AlertStatus.RESOLVED
            ends_at = incoming.ends_at if incoming.ends_at is not None else existing.ends_at
            ack_at = incoming.acknowledged_at or existing.acknowledged_at
            ack_by = incoming.acknowledged_by if incoming.acknowledged_by is not None else existing.acknowledged_by
            ack_note = incoming.ack_note if incoming.ack_note is not None else existing.ack_note
        else:
            starts_at = min(existing.starts_at, incoming.starts_at)
            if incoming.status is AlertStatus.RESOLVED:
                status = AlertStatus.RESOLVED
                ends_at = (
                    incoming.ends_at
                    if incoming.ends_at is not None
                    else (existing.ends_at if existing.ends_at is not None else current)
                )
            elif existing.status is AlertStatus.ACKNOWLEDGED and incoming.status is AlertStatus.FIRING:
                status = AlertStatus.ACKNOWLEDGED
                ends_at = incoming.ends_at if incoming.ends_at is not None else existing.ends_at
            elif incoming.status is AlertStatus.ACKNOWLEDGED:
                status = AlertStatus.ACKNOWLEDGED
                ends_at = incoming.ends_at if incoming.ends_at is not None else existing.ends_at
            else:
                status = AlertStatus.FIRING
                ends_at = incoming.ends_at if incoming.ends_at is not None else existing.ends_at
                if ends_at is None and self._expiry is not None:
                    ends_at = starts_at + self._expiry
            if status is AlertStatus.ACKNOWLEDGED:
                ack_at = incoming.acknowledged_at or existing.acknowledged_at
                ack_by = (
                    incoming.acknowledged_by
                    if incoming.acknowledged_by is not None
                    else existing.acknowledged_by
                )
                ack_note = incoming.ack_note if incoming.ack_note is not None else existing.ack_note
            elif status is AlertStatus.RESOLVED:
                ack_at = existing.acknowledged_at or incoming.acknowledged_at
                ack_by = (
                    existing.acknowledged_by
                    if existing.acknowledged_by is not None
                    else incoming.acknowledged_by
                )
                ack_note = existing.ack_note if existing.ack_note is not None else incoming.ack_note
            else:
                ack_at = incoming.acknowledged_at
                ack_by = incoming.acknowledged_by
                ack_note = incoming.ack_note
        return Alert(
            labels=existing.labels,
            severity=incoming.severity,
            status=status,
            starts_at=starts_at,
            ends_at=ends_at,
            annotations=annotations,
            generator_url=generator_url,
            fingerprint=existing.fingerprint,
            acknowledged_at=ack_at,
            acknowledged_by=ack_by,
            ack_note=ack_note,
        )

    def receive(self, alert: Alert | Mapping[str, Any], *, now: datetime | None = None) -> Alert:
        """Receive an alert, deduplicating and merging by label fingerprint."""

        incoming = alert_from_payload(alert)
        current = self._now(now)
        with self._lock:
            self._expire_due_locked(current)
            existing = self._alerts.get(incoming.fingerprint)
            if existing is None:
                stored = incoming
                if stored.is_active and stored.ends_at is None and self._expiry is not None:
                    stored = Alert(
                        labels=stored.labels,
                        severity=stored.severity,
                        status=stored.status,
                        starts_at=stored.starts_at,
                        ends_at=stored.starts_at + self._expiry,
                        annotations=stored.annotations,
                        generator_url=stored.generator_url,
                        fingerprint=stored.fingerprint,
                        acknowledged_at=stored.acknowledged_at,
                        acknowledged_by=stored.acknowledged_by,
                        ack_note=stored.ack_note,
                    )
            else:
                stored = self._merge(existing, incoming, current)
            self._alerts[stored.fingerprint] = stored
            self._expire_due_locked(current)
            return self._alerts[stored.fingerprint]

    ingest = receive
    process = receive
    add = receive
    upsert = receive

    def expire(self, *, now: datetime | None = None) -> tuple[Alert, ...]:
        """Auto-resolve active alerts whose scheduled end time has passed."""

        current = self._now(now)
        with self._lock:
            return tuple(self._expire_due_locked(current))

    expire_due = expire
    tick = expire

    def get(self, fingerprint: str | Alert, *, now: datetime | None = None) -> Alert:
        """Return one alert, auto-expiring due alerts before lookup."""

        key = self._fingerprint(fingerprint)
        current = self._now(now)
        with self._lock:
            self._expire_due_locked(current)
            return self._require_locked(key)

    def get_by_labels(
        self,
        labels: Mapping[str, str],
        *,
        now: datetime | None = None,
    ) -> Alert:
        return self.get(compute_fingerprint(labels), now=now)

    def find(self, fingerprint: str | Alert) -> Alert | None:
        key = self._fingerprint(fingerprint)
        with self._lock:
            return self._alerts.get(key)

    def ack(
        self,
        fingerprint: str | Alert,
        note: str | None = None,
        *,
        actor: str | None = None,
        acknowledged_by: str | None = None,
        by: str | None = None,
        now: datetime | None = None,
    ) -> Alert:
        """Acknowledge a firing alert and record an optional note and actor."""

        key = self._fingerprint(fingerprint)
        actors = [value for value in (actor, acknowledged_by, by) if value is not None]
        if len(actors) > 1 and len(set(actors)) > 1:
            raise AlertValidationError("specify only one of actor, acknowledged_by, or by")
        actor_value = actors[0] if actors else None
        if actor_value is not None:
            actor_value = validate_text(actor_value, field_name="actor", max_length=256)
        if note is not None:
            note = validate_text(note, field_name="ack note")
        current = self._now(now)
        with self._lock:
            self._expire_due_locked(current)
            existing = self._require_locked(key)
            if existing.is_resolved:
                raise AlertStateError(
                    "cannot acknowledge a resolved alert",
                    details={"fingerprint": key, "status": existing.status.value},
                )
            if existing.is_acknowledged and note is None and actor_value is None:
                return existing
            acknowledged_at = existing.acknowledged_at or current
            updated = existing.with_status(
                AlertStatus.ACKNOWLEDGED,
                acknowledged_at=acknowledged_at,
                acknowledged_by=(
                    actor_value if actor_value is not None else existing.acknowledged_by
                ),
                ack_note=note if note is not None else existing.ack_note,
            )
            self._alerts[key] = updated
            history = self._ack_history.setdefault(key, [])
            if not history or history[-1].note != updated.ack_note or history[-1].actor != updated.acknowledged_by:
                history.append(
                    Acknowledgement(
                        fingerprint=key,
                        acknowledged_at=acknowledged_at,
                        actor=updated.acknowledged_by,
                        note=updated.ack_note,
                    )
                )
            return updated

    acknowledge = ack

    def ack_history(self, fingerprint: str | Alert) -> tuple[Acknowledgement, ...]:
        key = self._fingerprint(fingerprint)
        with self._lock:
            return tuple(self._ack_history.get(key, ()))

    def resolve(
        self,
        fingerprint: str | Alert,
        *,
        now: datetime | None = None,
        ends_at: datetime | None = None,
        note: str | None = None,
    ) -> Alert:
        """Resolve an active alert, preserving acknowledgement metadata."""

        del note
        key = self._fingerprint(fingerprint)
        current = self._now(now)
        with self._lock:
            self._expire_due_locked(current)
            existing = self._require_locked(key)
            if existing.is_resolved:
                return existing
            resolved_at = current if ends_at is None else coerce_timestamp(ends_at, field_name="ends_at")
            if resolved_at < existing.starts_at:
                raise AlertValidationError("ends_at must not be earlier than starts_at")
            updated = existing.with_status(AlertStatus.RESOLVED, ends_at=resolved_at)
            self._alerts[key] = updated
            return updated

    @staticmethod
    def _coerce_enum_filter(
        value: object | None,
        enum_type: type[AlertStatus] | type[AlertSeverity],
        field_name: str,
    ) -> frozenset[AlertStatus] | frozenset[AlertSeverity] | None:
        if value is None:
            return None
        if isinstance(value, (enum_type, str)):
            raw: tuple[object, ...] = (value,)
        elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
            raw = tuple(value)
        else:
            raise AlertValidationError(f"{field_name} filter must be a value or iterable")
        return frozenset(enum_type.coerce(item) for item in raw)  # type: ignore[attr-defined]

    def query(
        self,
        *,
        status: AlertStatus | str | Iterable[AlertStatus | str] | None = None,
        severity: AlertSeverity | str | Iterable[AlertSeverity | str] | None = None,
        labels: Mapping[str, str] | None = None,
        matchers: object | None = None,
        fingerprint: str | None = None,
        active_only: bool = False,
        include_resolved: bool = True,
        starts_after: datetime | None = None,
        starts_before: datetime | None = None,
        ends_after: datetime | None = None,
        ends_before: datetime | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        order: str = "asc",
        now: datetime | None = None,
    ) -> list[Alert]:
        """Query stored alerts with lifecycle, label, and time filters."""

        current = self._now(now)
        status_filter = self._coerce_enum_filter(status, AlertStatus, "status")
        severity_filter = self._coerce_enum_filter(severity, AlertSeverity, "severity")
        if labels is not None and not isinstance(labels, Mapping):
            raise AlertValidationError("labels filter must be a mapping")
        label_filter = {} if labels is None else dict(labels)
        matcher_filter = coerce_matchers(matchers)
        if since is not None:
            if starts_after is not None:
                raise AlertValidationError("specify only one of starts_after and since")
            starts_after = since
        if until is not None:
            if starts_before is not None:
                raise AlertValidationError("specify only one of starts_before and until")
            starts_before = until
        normalized_starts_after = (
            None if starts_after is None else coerce_timestamp(starts_after, field_name="starts_after")
        )
        normalized_starts_before = (
            None if starts_before is None else coerce_timestamp(starts_before, field_name="starts_before")
        )
        normalized_ends_after = (
            None if ends_after is None else coerce_timestamp(ends_after, field_name="ends_after")
        )
        normalized_ends_before = (
            None if ends_before is None else coerce_timestamp(ends_before, field_name="ends_before")
        )
        if isinstance(limit, bool) or (limit is not None and (not isinstance(limit, int) or limit < 0)):
            raise AlertValidationError("limit must be a non-negative integer or None")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise AlertValidationError("offset must be a non-negative integer")
        normalized_order = order.strip().lower() if isinstance(order, str) else ""
        if normalized_order in ("desc", "descending"):
            descending = True
        elif normalized_order in ("asc", "ascending"):
            descending = False
        else:
            raise AlertValidationError("order must be asc or desc")
        with self._lock:
            self._expire_due_locked(current)
            candidates = list(self._alerts.values())
        results: list[Alert] = []
        for alert in candidates:
            if fingerprint is not None and alert.fingerprint != fingerprint:
                continue
            if status_filter is not None and alert.status not in status_filter:
                continue
            if severity_filter is not None and alert.severity not in severity_filter:
                continue
            if active_only and alert.is_resolved:
                continue
            if not include_resolved and status_filter is None and alert.is_resolved:
                continue
            if any(alert.labels.get(key) != value for key, value in label_filter.items()):
                continue
            if matcher_filter and not all(matcher.matches(alert.labels) for matcher in matcher_filter):
                continue
            if normalized_starts_after is not None and alert.starts_at < normalized_starts_after:
                continue
            if normalized_starts_before is not None and alert.starts_at > normalized_starts_before:
                continue
            if normalized_ends_after is not None and (
                alert.ends_at is None or alert.ends_at < normalized_ends_after
            ):
                continue
            if normalized_ends_before is not None and (
                alert.ends_at is None or alert.ends_at > normalized_ends_before
            ):
                continue
            results.append(alert)
        results.sort(key=lambda item: (item.starts_at, item.fingerprint), reverse=descending)
        if offset:
            results = results[offset:]
        if limit is not None:
            results = results[:limit]
        return results

    list = query
    all = query

    def active(self, *, now: datetime | None = None) -> list[Alert]:
        return self.query(active_only=True, now=now)

    def firing(self, *, now: datetime | None = None) -> list[Alert]:
        return self.query(status=AlertStatus.FIRING, now=now)

    def resolved(self, *, now: datetime | None = None) -> list[Alert]:
        return self.query(status=AlertStatus.RESOLVED, now=now)

    def acknowledged(self, *, now: datetime | None = None) -> list[Alert]:
        return self.query(status=AlertStatus.ACKNOWLEDGED, now=now)

    def route_alert(self, alert: Alert) -> list[str]:
        if self._routing is None:
            return []
        return self._routing.route(alert)

    def is_silenced(self, alert: Alert, *, now: datetime | None = None) -> bool:
        if self._silences is None:
            return False
        return self._silences.is_silenced(alert, now=self._now(now))

    def is_inhibited(self, alert: Alert, *, now: datetime | None = None) -> bool:
        if self._inhibition is None:
            return False
        active_alerts = self.query(active_only=True, now=now)
        return self._inhibition.is_inhibited(alert, active_alerts, exclude_self=True)

    def suppressed(self, alert: Alert, *, now: datetime | None = None) -> bool:
        return self.is_silenced(alert, now=now) or self.is_inhibited(alert, now=now)

    def stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        alerts = self.query(now=now)
        by_status = {status.value: 0 for status in AlertStatus}
        by_severity = {severity.value: 0 for severity in AlertSeverity}
        for alert in alerts:
            by_status[alert.status.value] += 1
            by_severity[alert.severity.value] += 1
        return {"total": len(alerts), "by_status": by_status, "by_severity": by_severity}

    def remove(self, fingerprint: str | Alert) -> bool:
        key = self._fingerprint(fingerprint)
        with self._lock:
            self._ack_history.pop(key, None)
            return self._alerts.pop(key, None) is not None

    def clear(self) -> int:
        with self._lock:
            count = len(self._alerts)
            self._alerts.clear()
            self._ack_history.clear()
        return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._alerts)

    def __contains__(self, target: object) -> bool:
        if isinstance(target, Alert):
            key = target.fingerprint
        elif isinstance(target, str):
            key = target
        else:
            return False
        with self._lock:
            return key in self._alerts


__all__ = ["AlertManager"]

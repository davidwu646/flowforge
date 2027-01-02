"""Time-windowed alert silences and matching notification suppression."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

from .errors import (
    AlertSilenceError,
    AlertValidationError,
    SilenceExistsError,
    SilenceNotFoundError,
)
from .models import (
    Alert,
    ClockLike,
    coerce_duration,
    coerce_timestamp,
    format_timestamp,
    parse_timestamp,
    resolve_clock,
    utc_now,
    validate_text,
)
from .routing import LabelMatcher, coerce_matchers, matchers_match


class SilenceStatus(StrEnum):
    """Derived lifecycle state of a silence at a point in time."""

    PENDING = "pending"
    ACTIVE = "active"
    EXPIRED = "expired"


def _silence_error(error: AlertValidationError) -> AlertSilenceError:
    if isinstance(error, AlertSilenceError):
        return error
    return AlertSilenceError(error.message, details=dict(error.details))


@dataclass(frozen=True, slots=True, init=False)
class Silence:
    """An immutable label matcher silence with a half-open time window."""

    id: str
    matchers: tuple[LabelMatcher, ...]
    starts_at: datetime
    ends_at: datetime
    created_by: str | None
    comment: str | None

    def __init__(
        self,
        matchers: object,
        starts_at: object,
        ends_at: object,
        *,
        id: str | None = None,
        silence_id: str | None = None,
        created_by: str | None = None,
        comment: str | None = None,
    ) -> None:
        if id is not None and silence_id is not None and id != silence_id:
            raise AlertSilenceError("id and silence_id must match when both are supplied")
        identifier = silence_id if silence_id is not None else id
        if identifier is None:
            identifier = f"silence-{uuid4().hex}"
        try:
            validated_id = validate_text(
                identifier,
                field_name="silence id",
                allow_empty=False,
                max_length=256,
            )
            normalized_matchers = coerce_matchers(matchers)
        except AlertValidationError as exc:
            raise _silence_error(exc) from exc
        if not normalized_matchers:
            raise AlertSilenceError("a silence requires at least one matcher")
        try:
            normalized_start = coerce_timestamp(starts_at, field_name="starts_at")
            normalized_end = coerce_timestamp(ends_at, field_name="ends_at")
        except AlertValidationError as exc:
            raise _silence_error(exc) from exc
        if normalized_end <= normalized_start:
            raise AlertSilenceError(
                "silence ends_at must be later than starts_at",
                details={
                    "starts_at": format_timestamp(normalized_start),
                    "ends_at": format_timestamp(normalized_end),
                },
            )
        try:
            validated_creator = None if created_by is None else validate_text(
                created_by,
                field_name="created_by",
                max_length=256,
            )
            validated_comment = None if comment is None else validate_text(
                comment,
                field_name="comment",
            )
        except AlertValidationError as exc:
            raise _silence_error(exc) from exc
        object.__setattr__(self, "id", validated_id)
        object.__setattr__(self, "matchers", normalized_matchers)
        object.__setattr__(self, "starts_at", normalized_start)
        object.__setattr__(self, "ends_at", normalized_end)
        object.__setattr__(self, "created_by", validated_creator)
        object.__setattr__(self, "comment", validated_comment)

    def matches(self, target: Mapping[str, str] | Alert) -> bool:
        """Return whether all silence matchers match the target labels."""

        labels = target.labels if isinstance(target, Alert) else target
        if not isinstance(labels, Mapping):
            raise AlertSilenceError(
                "silence target must be an Alert or label mapping",
                details={"value_type": type(target).__name__},
            )
        return matchers_match(self.matchers, labels)

    def is_pending(self, now: datetime | None = None) -> bool:
        current = utc_now() if now is None else coerce_timestamp(now)
        return current < self.starts_at

    def is_active(self, now: datetime | None = None) -> bool:
        current = utc_now() if now is None else coerce_timestamp(now)
        return self.starts_at <= current < self.ends_at

    def is_expired(self, now: datetime | None = None) -> bool:
        current = utc_now() if now is None else coerce_timestamp(now)
        return current >= self.ends_at

    def status_at(self, now: datetime | None = None) -> SilenceStatus:
        current = utc_now() if now is None else coerce_timestamp(now)
        if current < self.starts_at:
            return SilenceStatus.PENDING
        if current >= self.ends_at:
            return SilenceStatus.EXPIRED
        return SilenceStatus.ACTIVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "matchers": [matcher.to_dict() for matcher in self.matchers],
            "starts_at": format_timestamp(self.starts_at),
            "ends_at": format_timestamp(self.ends_at),
            "created_by": self.created_by,
            "comment": self.comment,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Silence:
        if not isinstance(payload, Mapping):
            raise AlertSilenceError("silence payload must be a mapping")
        if "matchers" not in payload or "starts_at" not in payload or "ends_at" not in payload:
            raise AlertSilenceError("silence payload requires matchers, starts_at, and ends_at")
        raw_matchers = payload["matchers"]
        if isinstance(raw_matchers, Mapping):
            matchers = coerce_matchers(raw_matchers)
        else:
            matchers = tuple(
                LabelMatcher.from_dict(item) if isinstance(item, Mapping) else item
                for item in raw_matchers
            )
        return cls(
            matchers=matchers,
            starts_at=parse_timestamp(payload["starts_at"], field_name="starts_at"),
            ends_at=parse_timestamp(payload["ends_at"], field_name="ends_at"),
            id=payload.get("id"),
            created_by=payload.get("created_by"),
            comment=payload.get("comment"),
        )


class SilenceManager:
    """In-memory, thread-safe silence registry with lazy time expiration."""

    def __init__(self, *, clock: ClockLike | None = None) -> None:
        self._clock = resolve_clock(clock)
        self._lock = threading.RLock()
        self._silences: dict[str, Silence] = {}

    def _now(self, now: datetime | None) -> datetime:
        return self._clock() if now is None else coerce_timestamp(now, field_name="now")

    def create(
        self,
        matchers: object,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        *,
        id: str | None = None,
        silence_id: str | None = None,
        created_by: str | None = None,
        comment: str | None = None,
        duration: timedelta | float | None = None,
        ttl: timedelta | float | None = None,
        now: datetime | None = None,
    ) -> Silence:
        """Create and store a silence, optionally using a relative duration."""

        if duration is not None and ttl is not None:
            raise AlertSilenceError("specify only one of duration and ttl")
        current = self._now(now)
        try:
            normalized_start = current if starts_at is None else coerce_timestamp(starts_at, field_name="starts_at")
        except AlertValidationError as exc:
            raise _silence_error(exc) from exc
        if ends_at is not None and (duration is not None or ttl is not None):
            raise AlertSilenceError("supply ends_at or duration/ttl, not both")
        if ends_at is None:
            relative = duration if duration is not None else ttl
            if relative is None:
                raise AlertSilenceError("silence requires ends_at or duration/ttl")
            try:
                normalized_duration = coerce_duration(relative, field_name="duration")
            except AlertValidationError as exc:
                raise _silence_error(exc) from exc
            if normalized_duration is None:
                raise AlertSilenceError("silence duration is required")
            normalized_end = normalized_start + normalized_duration
        else:
            try:
                normalized_end = coerce_timestamp(ends_at, field_name="ends_at")
            except AlertValidationError as exc:
                raise _silence_error(exc) from exc
        silence = Silence(
            matchers=matchers,
            starts_at=normalized_start,
            ends_at=normalized_end,
            id=id,
            silence_id=silence_id,
            created_by=created_by,
            comment=comment,
        )
        return self.add(silence)

    def add(self, silence: Silence) -> Silence:
        """Store a pre-built silence and reject duplicate identifiers."""

        if not isinstance(silence, Silence):
            raise AlertSilenceError(
                "silence must be a Silence instance",
                details={"value_type": type(silence).__name__},
            )
        with self._lock:
            if silence.id in self._silences:
                raise SilenceExistsError(
                    f"Silence {silence.id!r} already exists",
                    details={"silence_id": silence.id},
                )
            self._silences[silence.id] = silence
        return silence

    def get(self, silence_id: str) -> Silence:
        """Return one silence or raise :class:`SilenceNotFoundError`."""

        validated = validate_text(
            silence_id,
            field_name="silence id",
            allow_empty=False,
            max_length=256,
        )
        with self._lock:
            try:
                return self._silences[validated]
            except KeyError as exc:
                raise SilenceNotFoundError(validated) from exc

    def find(self, silence_id: str) -> Silence | None:
        with self._lock:
            return self._silences.get(silence_id)

    def delete(self, silence_id: str) -> bool:
        """Delete a silence, returning whether it existed."""

        with self._lock:
            return self._silences.pop(silence_id, None) is not None

    def remove(self, silence_id: str) -> bool:
        return self.delete(silence_id)

    def expire(self, now: datetime | None = None) -> tuple[Silence, ...]:
        """Remove and return all silences whose window has ended."""

        current = self._now(now)
        with self._lock:
            expired_ids = sorted(
                silence_id
                for silence_id, silence in self._silences.items()
                if current >= silence.ends_at
            )
            expired = tuple(self._silences.pop(silence_id) for silence_id in expired_ids)
        return expired

    expire_due = expire

    def list(
        self,
        *,
        now: datetime | None = None,
        include_pending: bool = True,
        include_expired: bool = False,
        active_only: bool = False,
    ) -> tuple[Silence, ...]:
        """List stored silences filtered by their state at ``now``."""

        current = self._now(now)
        with self._lock:
            silences = list(self._silences.values())
        result: list[Silence] = []
        for silence in silences:
            if active_only or (not include_pending and not include_expired):
                if not silence.is_active(current):
                    continue
                result.append(silence)
                continue
            if silence.is_expired(current) and not include_expired:
                continue
            if silence.is_pending(current) and not include_pending:
                continue
            result.append(silence)
        result.sort(key=lambda item: (item.starts_at, item.id))
        return tuple(result)

    def active(self, now: datetime | None = None) -> tuple[Silence, ...]:
        return self.list(now=now, active_only=True)

    def matching(
        self,
        target: Mapping[str, str] | Alert,
        *,
        now: datetime | None = None,
    ) -> tuple[Silence, ...]:
        """Return active silences matching an alert or label mapping."""

        current = self._now(now)
        return tuple(
            silence
            for silence in self.active(current)
            if silence.matches(target)
        )

    def is_silenced(
        self,
        target: Mapping[str, str] | Alert,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return whether any active silence matches the target."""

        return bool(self.matching(target, now=now))

    def suppresses(
        self,
        target: Mapping[str, str] | Alert,
        *,
        now: datetime | None = None,
    ) -> bool:
        return self.is_silenced(target, now=now)

    def clear(self) -> int:
        with self._lock:
            count = len(self._silences)
            self._silences.clear()
        return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._silences)

    def __contains__(self, silence_id: object) -> bool:
        return isinstance(silence_id, str) and silence_id in self._silences


Silences = SilenceManager


__all__ = [
    "Silence",
    "SilenceManager",
    "SilenceStatus",
    "Silences",
]

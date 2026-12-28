"""Thread-safe in-memory audit log with tamper-evident hash chaining."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from threading import RLock
from typing import Any

from .errors import AuditChainError, AuditValidationError
from .models import (
    GENESIS_HASH,
    SHA256_HEX_PATTERN,
    AuditEvent,
    AuditOutcome,
    compute_event_hash,
    ensure_utc,
    freeze_json,
)

REDACTED_VALUE = "***"
_SENSITIVE_KEY_FRAGMENTS = (
    "secret",
    "password",
    "token",
    "apikey",
    "authorization",
)


def _is_sensitive_key(key: str) -> bool:
    compact = "".join(char for char in key.lower() if char.isalnum())
    return any(fragment in compact for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_metadata(value: Any) -> Any:
    """Return a copy of JSON-compatible metadata with sensitive values masked."""

    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise AuditValidationError(
                    "Audit metadata keys must be strings",
                    details={
                        "field": "metadata",
                        "key_type": type(key).__name__,
                    },
                )
            redacted[key] = (
                REDACTED_VALUE
                if _is_sensitive_key(key)
                else redact_metadata(nested)
            )
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_metadata(item) for item in value]
    return value


def _validate_required_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuditValidationError(
            f"AuditEvent.{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _validate_optional_text(value: object, *, field_name: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise AuditValidationError(
            f"AuditEvent.{field_name} must be a string or None",
            details={"field": field_name, "value_type": type(value).__name__},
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


def _validate_pagination(limit: object, offset: object) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise AuditValidationError(
            "limit must be a positive integer",
            details={
                "field": "limit",
                "value": limit if isinstance(limit, int) else repr(limit),
            },
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise AuditValidationError(
            "offset must be a non-negative integer",
            details={
                "field": "offset",
                "value": offset if isinstance(offset, int) else repr(offset),
            },
        )
    return limit, offset


def _normalize_time_filter(
    value: datetime | None,
    *,
    field_name: str,
) -> datetime | None:
    if value is None:
        return None
    return ensure_utc(value, field_name=field_name)


def _clone_event(event: AuditEvent) -> AuditEvent:
    return AuditEvent.from_dict(event.to_dict())


def _validate_anchor(anchor_hash: object, anchor_sequence: object) -> tuple[str, int]:
    if not isinstance(anchor_hash, str) or SHA256_HEX_PATTERN.fullmatch(anchor_hash) is None:
        raise AuditValidationError(
            "anchor_hash must be a 64-character lowercase hexadecimal SHA-256 digest",
            details={
                "field": "anchor_hash",
                "value_type": type(anchor_hash).__name__,
            },
        )
    if (
        isinstance(anchor_sequence, bool)
        or not isinstance(anchor_sequence, int)
        or anchor_sequence < 0
    ):
        raise AuditValidationError(
            "anchor_sequence must be a non-negative integer",
            details={
                "field": "anchor_sequence",
                "value": repr(anchor_sequence),
            },
        )
    if anchor_sequence == 0 and anchor_hash != GENESIS_HASH:
        raise AuditValidationError(
            "anchor_hash must be GENESIS_HASH when anchor_sequence is 0",
            details={"field": "anchor_hash"},
        )
    return anchor_hash, anchor_sequence


def _validate_import_batch(
    batch: Sequence[AuditEvent],
    *,
    anchor_hash: str,
    anchor_sequence: int,
) -> list[AuditEvent]:
    for index, event in enumerate(batch):
        if not isinstance(event, AuditEvent):
            raise AuditChainError(
                f"Audit chain entry at index {index} is not an AuditEvent",
                reason="invalid_event",
                sequence=None,
                index=index,
                expected_sequence=anchor_sequence + index + 1,
            )
    cloned = [_clone_event(event) for event in batch]
    previous_hash = anchor_hash
    for index, event in enumerate(cloned):
        expected_sequence = anchor_sequence + index + 1
        if event.sequence != expected_sequence:
            raise AuditChainError(
                f"Audit event sequence gap or reordering at index {index}: "
                f"expected sequence {expected_sequence}, got {event.sequence}",
                reason="sequence_mismatch",
                sequence=event.sequence,
                index=index,
                event_id=event.event_id,
                expected_sequence=expected_sequence,
                expected=str(expected_sequence),
                actual=str(event.sequence),
            )
        if event.previous_hash != previous_hash:
            raise AuditChainError(
                f"Audit event sequence {event.sequence} has an invalid "
                "previous_hash link",
                reason="previous_hash_mismatch",
                sequence=event.sequence,
                index=index,
                event_id=event.event_id,
                expected=previous_hash,
                actual=event.previous_hash,
            )
        calculated_hash = event.calculate_hash()
        if event.event_hash != calculated_hash:
            raise AuditChainError(
                f"Audit event sequence {event.sequence} failed hash verification",
                reason="event_hash_mismatch",
                sequence=event.sequence,
                index=index,
                event_id=event.event_id,
                expected=calculated_hash,
                actual=event.event_hash,
            )
        previous_hash = event.event_hash
    return cloned


class InMemoryAuditLog:
    """Append-only, thread-safe in-memory audit log.

    The log normally starts from :data:`GENESIS_HASH`.  After retention
    archival has removed a valid prefix, it can be constructed with the
    archived chain head so that appends continue from the retained anchor
    without rewriting existing hashes.
    """

    def __init__(
        self,
        *,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> None:
        self._lock = RLock()
        (
            self._anchor_hash,
            self._anchor_sequence,
        ) = _validate_anchor(anchor_hash, anchor_sequence)
        self._events: list[AuditEvent] = []

    def append(
        self,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: AuditOutcome | str,
        request_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append one event, extending the hash chain atomically."""

        normalized_actor = _validate_required_text(actor_id, field_name="actor_id")
        normalized_action = _validate_required_text(action, field_name="action")
        normalized_resource_type = _validate_required_text(
            resource_type,
            field_name="resource_type",
        )
        normalized_resource_id = _validate_required_text(
            resource_id,
            field_name="resource_id",
        )
        normalized_outcome = _coerce_outcome(outcome)
        normalized_request_id = _validate_optional_text(
            request_id,
            field_name="request_id",
        )
        if metadata is not None and not isinstance(metadata, Mapping):
            raise AuditValidationError(
                "AuditEvent.metadata must be a mapping",
                details={
                    "field": "metadata",
                    "value_type": type(metadata).__name__,
                },
            )
        redacted_metadata = freeze_json(
            redact_metadata({} if metadata is None else metadata)
        )
        timestamp = (
            datetime.now(timezone.utc)
            if occurred_at is None
            else ensure_utc(occurred_at, field_name="occurred_at")
        )

        with self._lock:
            sequence = (
                self._events[-1].sequence
                if self._events
                else self._anchor_sequence
            ) + 1
            previous_hash = (
                self._events[-1].event_hash
                if self._events
                else self._anchor_hash
            )
            event_id = uuid.uuid4().hex
            event_hash = compute_event_hash(
                sequence=sequence,
                event_id=event_id,
                occurred_at=timestamp,
                actor_id=normalized_actor,
                action=normalized_action,
                resource_type=normalized_resource_type,
                resource_id=normalized_resource_id,
                outcome=normalized_outcome,
                request_id=normalized_request_id,
                metadata=redacted_metadata,
                previous_hash=previous_hash,
            )
            event = AuditEvent(
                sequence=sequence,
                event_id=event_id,
                occurred_at=timestamp,
                actor_id=normalized_actor,
                action=normalized_action,
                resource_type=normalized_resource_type,
                resource_id=normalized_resource_id,
                outcome=normalized_outcome,
                request_id=normalized_request_id,
                metadata=redacted_metadata,
                previous_hash=previous_hash,
                event_hash=event_hash,
            )
            self._events.append(event)
            return _clone_event(event)

    def get(self, sequence: int) -> AuditEvent | None:
        """Return the event with *sequence*, or ``None`` when absent."""

        if (
            isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence < 1
        ):
            raise AuditValidationError(
                "sequence must be a positive integer",
                details={"field": "sequence", "value": repr(sequence)},
            )
        with self._lock:
            if sequence <= self._anchor_sequence:
                return None
            index = sequence - self._anchor_sequence - 1
            if index < 0 or index >= len(self._events):
                return None
            return _clone_event(self._events[index])

    def list(
        self,
        *,
        actor_id: str | None = None,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        outcome: AuditOutcome | str | None = None,
        occurred_after: datetime | None = None,
        occurred_before: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditEvent]:
        """Return a filtered page of events in sequence order."""

        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        normalized_outcome = None if outcome is None else _coerce_outcome(outcome)
        after = _normalize_time_filter(
            occurred_after,
            field_name="occurred_after",
        )
        before = _normalize_time_filter(
            occurred_before,
            field_name="occurred_before",
        )
        with self._lock:
            selected = self._matching_locked(
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome=normalized_outcome,
                occurred_after=after,
                occurred_before=before,
            )
            page = selected[normalized_offset : normalized_offset + normalized_limit]
            return [_clone_event(event) for event in page]

    def query(
        self,
        *,
        actor_id: str | None = None,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        outcome: AuditOutcome | str | None = None,
        occurred_after: datetime | None = None,
        occurred_before: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditEvent]:
        """Alias for :meth:`list`."""

        return self.list(
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            occurred_after=occurred_after,
            occurred_before=occurred_before,
            limit=limit,
            offset=offset,
        )

    def _matching_locked(
        self,
        *,
        actor_id: str | None,
        action: str | None,
        resource_type: str | None,
        resource_id: str | None,
        outcome: AuditOutcome | None,
        occurred_after: datetime | None,
        occurred_before: datetime | None,
    ) -> list[AuditEvent]:
        return [
            event
            for event in self._events
            if (actor_id is None or event.actor_id == actor_id)
            and (action is None or event.action == action)
            and (resource_type is None or event.resource_type == resource_type)
            and (resource_id is None or event.resource_id == resource_id)
            and (outcome is None or event.outcome == outcome)
            and (occurred_after is None or event.occurred_at >= occurred_after)
            and (occurred_before is None or event.occurred_at <= occurred_before)
        ]

    def count(
        self,
        *,
        actor_id: str | None = None,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        outcome: AuditOutcome | str | None = None,
        occurred_after: datetime | None = None,
        occurred_before: datetime | None = None,
    ) -> int:
        """Count events matching the supplied filters."""

        normalized_outcome = None if outcome is None else _coerce_outcome(outcome)
        after = _normalize_time_filter(
            occurred_after,
            field_name="occurred_after",
        )
        before = _normalize_time_filter(
            occurred_before,
            field_name="occurred_before",
        )
        with self._lock:
            return len(
                self._matching_locked(
                    actor_id=actor_id,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    outcome=normalized_outcome,
                    occurred_after=after,
                    occurred_before=before,
                )
            )

    def latest_hash(self) -> str:
        """Return the current head hash, or the retained anchor when empty."""

        with self._lock:
            return (
                self._events[-1].event_hash
                if self._events
                else self._anchor_hash
            )

    @property
    def anchor_hash(self) -> str:
        """Hash immediately preceding the first retained event."""

        return self._anchor_hash

    @property
    def anchor_sequence(self) -> int:
        """Sequence number immediately preceding the first retained event."""

        return self._anchor_sequence

    def verify_chain(
        self,
        events: Iterable[AuditEvent] | None = None,
    ) -> None:
        """Verify sequence continuity, previous-hash links, and event hashes."""

        with self._lock:
            if events is None:
                chain = list(self._events)
                anchor_hash = self._anchor_hash
                anchor_sequence = self._anchor_sequence
            else:
                chain = list(events)
                anchor_hash = GENESIS_HASH
                anchor_sequence = 0
            self._verify_chain_locked(
                chain,
                anchor_hash=anchor_hash,
                anchor_sequence=anchor_sequence,
            )

    def _verify_chain_locked(
        self,
        chain: Sequence[object],
        *,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> None:
        previous_hash = anchor_hash
        for index, raw_event in enumerate(chain):
            expected_sequence = anchor_sequence + index + 1
            if not isinstance(raw_event, AuditEvent):
                raise AuditChainError(
                    f"Audit chain entry at index {index} is not an AuditEvent",
                    reason="invalid_event",
                    sequence=None,
                    index=index,
                    expected_sequence=expected_sequence,
                )
            event = raw_event
            if event.sequence != expected_sequence:
                raise AuditChainError(
                    f"Audit event sequence gap or reordering at index {index}: "
                    f"expected sequence {expected_sequence}, got {event.sequence}",
                    reason="sequence_mismatch",
                    sequence=event.sequence,
                    index=index,
                    event_id=event.event_id,
                    expected_sequence=expected_sequence,
                    expected=str(expected_sequence),
                    actual=str(event.sequence),
                )
            if event.previous_hash != previous_hash:
                raise AuditChainError(
                    f"Audit event sequence {event.sequence} has an invalid "
                    "previous_hash link",
                    reason="previous_hash_mismatch",
                    sequence=event.sequence,
                    index=index,
                    event_id=event.event_id,
                    expected=previous_hash,
                    actual=event.previous_hash,
                )
            calculated_hash = event.calculate_hash()
            if event.event_hash != calculated_hash:
                raise AuditChainError(
                    f"Audit event sequence {event.sequence} failed hash verification",
                    reason="event_hash_mismatch",
                    sequence=event.sequence,
                    index=index,
                    event_id=event.event_id,
                    expected=calculated_hash,
                    actual=event.event_hash,
                )
            previous_hash = event.event_hash

    def snapshot(
        self,
        *,
        after_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> tuple[AuditEvent, ...]:
        """Return an immutable, ordered snapshot of retained events.

        ``after_sequence`` and ``through_sequence`` are inclusive-exclusive
        sequence bounds.  The method is used by the audit service to obtain a
        consistent view for verification, export, and archival.
        """

        if after_sequence is not None and (
            isinstance(after_sequence, bool)
            or not isinstance(after_sequence, int)
            or after_sequence < 0
        ):
            raise AuditValidationError(
                "after_sequence must be a non-negative integer or None",
                details={
                    "field": "after_sequence",
                    "value": repr(after_sequence),
                },
            )
        if through_sequence is not None and (
            isinstance(through_sequence, bool)
            or not isinstance(through_sequence, int)
            or through_sequence < 0
        ):
            raise AuditValidationError(
                "through_sequence must be a non-negative integer or None",
                details={
                    "field": "through_sequence",
                    "value": repr(through_sequence),
                },
            )
        if (
            after_sequence is not None
            and through_sequence is not None
            and after_sequence > through_sequence
        ):
            raise AuditValidationError(
                "after_sequence must not exceed through_sequence",
                details={
                    "field": "after_sequence",
                    "after_sequence": after_sequence,
                    "through_sequence": through_sequence,
                },
            )
        with self._lock:
            return tuple(
                _clone_event(event)
                for event in self._events
                if (after_sequence is None or event.sequence > after_sequence)
                and (
                    through_sequence is None
                    or event.sequence <= through_sequence
                )
            )

    def verify_chain_with_anchor(
        self,
        events: Sequence[AuditEvent],
        *,
        anchor_hash: str,
        anchor_sequence: int,
    ) -> None:
        """Verify an externally supplied chain against an explicit anchor."""

        _validate_anchor(anchor_hash, anchor_sequence)
        self._verify_chain_locked(
            list(events),
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
        )

    def import_events(self, events: Iterable[AuditEvent]) -> tuple[AuditEvent, ...]:
        """Validate and append a contiguous batch of chained events.

        The entire batch is verified against the current head before any
        event is added.  Invalid, duplicate, or conflicting input leaves the
        log untouched.
        """

        batch = list(events)
        with self._lock:
            temp = _validate_import_batch(
                batch,
                anchor_hash=self.latest_hash(),
                anchor_sequence=(
                    self._events[-1].sequence
                    if self._events
                    else self._anchor_sequence
                ),
            )
            self._events.extend(temp)
            return tuple(_clone_event(event) for event in temp)

    def trim_to(self, sequence: int) -> tuple[AuditEvent, ...]:
        """Remove a verified prefix and advance the chain anchor.

        This operation is intended for retention archival.  It only accepts a
        boundary that leaves the retained suffix contiguous and valid.  The
        cut is atomic under the log lock and returns the removed events so a
        caller can verify/persist them before treating the operation as
        completed.
        """

        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise AuditValidationError(
                "sequence must be a non-negative integer",
                details={"field": "sequence", "value": repr(sequence)},
            )
        with self._lock:
            if sequence <= self._anchor_sequence:
                return ()
            if sequence > len(self._events) + self._anchor_sequence:
                raise AuditValidationError(
                    "sequence exceeds the retained chain head",
                    details={
                        "field": "sequence",
                        "sequence": sequence,
                        "head_sequence": len(self._events)
                        + self._anchor_sequence,
                    },
                )
            index = sequence - self._anchor_sequence
            removed = tuple(self._events[:index])
            if removed:
                self._anchor_hash = removed[-1].event_hash
                self._anchor_sequence = removed[-1].sequence
                del self._events[:index]
            return tuple(_clone_event(event) for event in removed)

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


__all__ = [
    "InMemoryAuditLog",
    "REDACTED_VALUE",
    "redact_metadata",
]

"""Transactional outbox store protocol and thread-safe in-memory backend."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from .errors import (
    OutboxDuplicateMessageError,
    OutboxFencingError,
    OutboxIdempotencyConflictError,
    OutboxLeaseExpiredError,
    OutboxNotFoundError,
    OutboxSnapshotError,
    OutboxStateError,
    OutboxValidationError,
)
from .models import (
    DEFAULT_MAX_ATTEMPTS,
    MAX_ERROR_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    ClockLike,
    OutboxMessage,
    OutboxState,
    OutboxStats,
    compute_message_fingerprint,
    duration_delta,
    normalize_utc,
    resolve_clock,
)

SNAPSHOT_FORMAT = "flowforge.outbox.snapshot"
SNAPSHOT_VERSION = 1


@runtime_checkable
class OutboxStore(Protocol):
    """Storage contract for transactional outbox messages."""

    def append(self, message: OutboxMessage) -> OutboxMessage:
        """Append idempotently and return the stored message."""

    def get(self, message_id: str) -> OutboxMessage | None:
        """Return one message by ID or ``None``."""

    def claim_batch(
        self, worker_id: str, limit: int, lease_seconds: float, *,
        ordered_partitions: bool | None = None, max_attempts: int | None = None,
    ) -> list[OutboxMessage]:
        """Claim an available batch under a lease."""

    def reclaim_expired(self, now: datetime | None = None) -> int:
        """Reclaim expired leases and return the transition count."""

    def mark_delivered(
        self, message_id: str, fencing_token: int | None = None, *,
        worker_id: str | None = None, delivered_at: datetime | None = None,
    ) -> OutboxMessage:
        """Mark a fenced claimed message delivered."""

    def mark_failed(
        self, message_id: str, error: BaseException | str,
        fencing_token: int | None = None, *, worker_id: str | None = None,
        delay_seconds: float | None = None, available_at: datetime | None = None,
        max_attempts: int | None = None,
    ) -> OutboxMessage:
        """Retry or dead-letter a fenced claimed message."""

    def reschedule(
        self, message_id: str, delay_seconds: float | None = None, *,
        fencing_token: int | None = None, available_at: datetime | None = None,
    ) -> OutboxMessage:
        """Move a queued or claimed message to a later availability time."""

    def list_dead_letters(
        self, *, limit: int | None = None, offset: int = 0,
        aggregate_type: str | None = None, event_type: str | None = None,
    ) -> list[OutboxMessage]:
        """Return dead-lettered messages in deterministic order."""

    def requeue(
        self, message_id: str, *, reset_attempts: bool = True,
        available_at: datetime | None = None,
    ) -> OutboxMessage:
        """Return a dead-lettered message to pending."""

    def purge_delivered(
        self, cutoff: datetime | timedelta | int | float | None = None, *,
        older_than: datetime | timedelta | int | float | None = None,
        before: datetime | None = None, now: datetime | None = None,
    ) -> int:
        """Delete delivered messages older than a cutoff."""

    def stats(self, now: datetime | None = None) -> OutboxStats:
        """Return state counts and oldest pending age."""

    def export_snapshot(self) -> str:
        """Export all messages as deterministic JSON."""

    def import_snapshot(
        self, data: str | bytes | Mapping[str, Any], *, replace: bool = True,
    ) -> int:
        """Atomically import a JSON snapshot."""


def _validate_worker(worker_id: object) -> str:
    if (not isinstance(worker_id, str) or not worker_id.strip()
            or len(worker_id) > MAX_IDENTIFIER_LENGTH
            or any(ord(char) < 32 or ord(char) == 127 for char in worker_id)):
        raise OutboxValidationError(
            "worker_id must be a non-empty printable string of at most 255 characters",
            details={"field": "worker_id", "value_type": type(worker_id).__name__},
        )
    return worker_id


def _positive_seconds(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OutboxValidationError(f"{field_name} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise OutboxValidationError(
            f"{field_name} must be a positive finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return number


def _positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise OutboxValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _format_error(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        detail = str(error)
        text = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
    elif isinstance(error, str):
        text = error.strip() or "delivery failed"
    else:
        raise OutboxValidationError("error must be an exception or string")
    return text[:MAX_ERROR_LENGTH]


def _conflict(message: str, **details: Any) -> OutboxSnapshotError:
    return OutboxSnapshotError(message, details=details)


class InMemoryOutboxStore:
    """Thread-safe in-memory implementation of :class:`OutboxStore`."""

    def __init__(
        self, *, clock: ClockLike | None = None, ordered_partitions: bool = False,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(ordered_partitions, bool):
            raise OutboxValidationError("ordered_partitions must be a boolean")
        if id_factory is not None and not callable(id_factory):
            raise OutboxValidationError("id_factory must be callable")
        self._now = resolve_clock(clock)
        self._ordered_partitions = ordered_partitions
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._lock = RLock()
        self._messages: dict[str, OutboxMessage] = {}
        self._order: dict[str, int] = {}
        self._idempotency: dict[str, str] = {}
        self._next_order = 0

    @property
    def ordered_partitions(self) -> bool:
        """Return whether partition ordering is enabled by default."""

        return self._ordered_partitions

    def __len__(self) -> int:
        with self._lock:
            return len(self._messages)

    def append(
        self, message: OutboxMessage | None = None, *, message_id: str | None = None,
        aggregate_type: str | None = None, aggregate_id: str | None = None,
        event_type: str | None = None, payload: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None, created_at: datetime | None = None,
        available_at: datetime | None = None, attempts: int = 0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        state: OutboxState | str = OutboxState.PENDING, claimed_by: str | None = None,
        claim_expires_at: datetime | None = None, fencing_token: int = 0,
        last_error: str | None = None, delivered_at: datetime | None = None,
        idempotency_key: str | None = None, partition_key: str | None = None,
    ) -> OutboxMessage:
        """Append a message or field arguments with idempotency-key deduplication.

        Repeating an idempotency key with identical logical event content returns
        the original message; different content raises a conflict.
        """

        if message is not None:
            if not isinstance(message, OutboxMessage):
                raise OutboxValidationError("message must be an OutboxMessage")
            extra = any(value is not None for value in (
                message_id, aggregate_type, aggregate_id, event_type, payload, headers,
                created_at, available_at, claimed_by, claim_expires_at, last_error,
                delivered_at, idempotency_key, partition_key,
            ))
            if extra or attempts != 0 or max_attempts != DEFAULT_MAX_ATTEMPTS or state != OutboxState.PENDING or fencing_token != 0:
                raise OutboxValidationError("Provide either message or field arguments, not both")
            stored = message.clone()
        else:
            if aggregate_type is None or aggregate_id is None or event_type is None:
                raise OutboxValidationError("aggregate_type, aggregate_id, and event_type are required")
            now = self._now()
            created = now if created_at is None else normalize_utc(created_at, field_name="created_at")
            available = created if available_at is None else normalize_utc(available_at, field_name="available_at")
            stored = OutboxMessage(
                message_id=self._id_factory() if message_id is None else message_id,
                aggregate_type=aggregate_type, aggregate_id=aggregate_id, event_type=event_type,
                payload={} if payload is None else dict(payload),
                headers={} if headers is None else dict(headers), created_at=created,
                available_at=available, attempts=attempts, max_attempts=max_attempts,
                state=state, claimed_by=claimed_by, claim_expires_at=claim_expires_at,
                fencing_token=fencing_token, last_error=last_error, delivered_at=delivered_at,
                idempotency_key=idempotency_key, partition_key=partition_key,
            )
        with self._lock:
            existing = self._messages.get(stored.message_id)
            if existing is not None:
                same_event = (
                    stored.idempotency_key is not None
                    and stored.idempotency_key == existing.idempotency_key
                    and compute_message_fingerprint(stored) == compute_message_fingerprint(existing)
                )
                if same_event:
                    return existing.clone()
                raise OutboxDuplicateMessageError(stored.message_id)
            if stored.idempotency_key is not None:
                existing_id = self._idempotency.get(stored.idempotency_key)
                if existing_id is not None:
                    existing = self._messages[existing_id]
                    if compute_message_fingerprint(existing) == compute_message_fingerprint(stored):
                        return existing.clone()
                    raise OutboxIdempotencyConflictError(stored.idempotency_key, existing_id)
                self._idempotency[stored.idempotency_key] = stored.message_id
            self._messages[stored.message_id] = stored
            self._order[stored.message_id] = self._next_order
            self._next_order += 1
            return stored.clone()

    def get(self, message_id: str) -> OutboxMessage | None:
        """Return a safe clone of one message, or ``None``."""

        with self._lock:
            message = self._messages.get(message_id)
            return None if message is None else message.clone()

    def _require_locked(self, message_id: object) -> OutboxMessage:
        if not isinstance(message_id, str) or not message_id.strip():
            raise OutboxValidationError("message_id must be a non-empty string")
        message = self._messages.get(message_id)
        if message is None:
            raise OutboxNotFoundError(message_id)
        return message

    def _reclaim_locked(self, now: datetime, max_attempts: int | None) -> int:
        reclaimed = 0
        for message_id, message in tuple(self._messages.items()):
            if message.state is not OutboxState.CLAIMED or message.claim_expires_at is None:
                continue
            if message.claim_expires_at > now:
                continue
            effective = message.max_attempts if max_attempts is None else min(message.max_attempts, max_attempts)
            if message.attempts >= effective:
                updated = replace(
                    message, state=OutboxState.DEAD, claimed_by=None, claim_expires_at=None,
                    last_error=message.last_error or "claim lease expired after maximum attempts",
                )
            else:
                updated = replace(
                    message, state=OutboxState.PENDING, claimed_by=None, claim_expires_at=None,
                )
            self._messages[message_id] = updated
            reclaimed += 1
        return reclaimed

    def reclaim_expired(self, now: datetime | None = None) -> int:
        """Reclaim expired leases, returning the transition count."""

        current = self._now() if now is None else normalize_utc(now, field_name="now")
        with self._lock:
            return self._reclaim_locked(current, None)

    def claim_batch(
        self, worker_id: str, limit: int, lease_seconds: float, *,
        ordered_partitions: bool | None = None, max_attempts: int | None = None,
    ) -> list[OutboxMessage]:
        """Claim pending messages, automatically reclaiming expired leases."""

        worker = _validate_worker(worker_id)
        batch_limit = _positive_int(limit, field_name="limit")
        lease = _positive_seconds(lease_seconds, field_name="lease_seconds")
        if max_attempts is not None:
            max_attempts = _positive_int(max_attempts, field_name="max_attempts")
        ordering = self._ordered_partitions if ordered_partitions is None else ordered_partitions
        if not isinstance(ordering, bool):
            raise OutboxValidationError("ordered_partitions must be a boolean")
        now = self._now()
        with self._lock:
            self._reclaim_locked(now, max_attempts)
            for message_id, message in tuple(self._messages.items()):
                if message.state is not OutboxState.PENDING:
                    continue
                effective = message.max_attempts if max_attempts is None else min(message.max_attempts, max_attempts)
                if message.attempts >= effective:
                    self._messages[message_id] = replace(
                        message, state=OutboxState.DEAD,
                        last_error=message.last_error or "maximum attempts exhausted",
                    )
            pending = [
                message for message in self._messages.values()
                if message.state is OutboxState.PENDING and message.available_at <= now
                and message.attempts < (message.max_attempts if max_attempts is None else min(message.max_attempts, max_attempts))
            ]
            if ordering:
                heads: dict[str, OutboxMessage] = {}
                for message_id in sorted(self._messages, key=self._order.__getitem__):
                    message = self._messages[message_id]
                    if (message.state in (OutboxState.PENDING, OutboxState.CLAIMED)
                            and message.partition_key is not None
                            and message.partition_key not in heads):
                        heads[message.partition_key] = message
                pending = [
                    message for message in pending
                    if message.partition_key is None or heads.get(message.partition_key) is message
                ]
            pending.sort(key=lambda item: (item.available_at, item.created_at, self._order[item.message_id]))
            claimed: list[OutboxMessage] = []
            expires_at = now + timedelta(seconds=lease)
            for message in pending[:batch_limit]:
                updated = replace(
                    message, state=OutboxState.CLAIMED, claimed_by=worker,
                    claim_expires_at=expires_at, attempts=message.attempts + 1,
                    fencing_token=message.fencing_token + 1,
                )
                self._messages[updated.message_id] = updated
                claimed.append(updated.clone())
            return claimed

    def _check_claimed_locked(
        self, message_id: str, fencing_token: int | None,
        worker_id: str | None, now: datetime,
    ) -> OutboxMessage:
        message = self._require_locked(message_id)
        if message.state is not OutboxState.CLAIMED:
            raise OutboxStateError(message_id, message.state.value, "acknowledge")
        if fencing_token is None or isinstance(fencing_token, bool) or not isinstance(fencing_token, int):
            raise OutboxValidationError("fencing_token must be an integer")
        if fencing_token != message.fencing_token:
            raise OutboxFencingError(
                message_id, expected=message.fencing_token,
                actual=fencing_token, worker_id=worker_id,
            )
        if worker_id is not None and worker_id != message.claimed_by:
            raise OutboxFencingError(
                message_id, expected=message.fencing_token, actual=fencing_token,
                reason="worker_mismatch", worker_id=worker_id,
            )
        if message.claim_expires_at is None or message.claim_expires_at <= now:
            raise OutboxLeaseExpiredError(
                message_id, worker_id=message.claimed_by,
                fencing_token=message.fencing_token,
            )
        return message

    def mark_delivered(
        self, message_id: str, fencing_token: int | None = None, *,
        worker_id: str | None = None, delivered_at: datetime | None = None,
    ) -> OutboxMessage:
        """Mark a currently leased message delivered after fencing validation."""

        now = self._now()
        delivered = now if delivered_at is None else normalize_utc(delivered_at, field_name="delivered_at")
        with self._lock:
            message = self._check_claimed_locked(message_id, fencing_token, worker_id, now)
            updated = replace(
                message, state=OutboxState.DELIVERED, claimed_by=None,
                claim_expires_at=None, last_error=None, delivered_at=delivered,
            )
            self._messages[message_id] = updated
            return updated.clone()

    def mark_failed(
        self, message_id: str, error: BaseException | str,
        fencing_token: int | None = None, *, worker_id: str | None = None,
        delay_seconds: float | None = None, available_at: datetime | None = None,
        max_attempts: int | None = None,
    ) -> OutboxMessage:
        """Record failure, scheduling a retry or transitioning to dead-letter."""

        if delay_seconds is not None and available_at is not None:
            raise OutboxValidationError("Specify delay_seconds or available_at, not both")
        if max_attempts is not None:
            max_attempts = _positive_int(max_attempts, field_name="max_attempts")
        error_text = _format_error(error)
        now = self._now()
        next_available = now
        if delay_seconds is not None:
            next_available = now + duration_delta(delay_seconds, field_name="delay_seconds")
        elif available_at is not None:
            next_available = normalize_utc(available_at, field_name="available_at")
        with self._lock:
            message = self._check_claimed_locked(message_id, fencing_token, worker_id, now)
            effective = message.max_attempts if max_attempts is None else min(message.max_attempts, max_attempts)
            if message.attempts >= effective:
                updated = replace(
                    message, state=OutboxState.DEAD, claimed_by=None,
                    claim_expires_at=None, last_error=error_text,
                )
            else:
                updated = replace(
                    message, state=OutboxState.PENDING, claimed_by=None,
                    claim_expires_at=None, available_at=next_available, last_error=error_text,
                )
            self._messages[message_id] = updated
            return updated.clone()

    def reschedule(
        self, message_id: str, delay_seconds: float | None = None, *,
        fencing_token: int | None = None, available_at: datetime | None = None,
    ) -> OutboxMessage:
        """Reschedule a pending or fenced claimed message."""

        if delay_seconds is not None and available_at is not None:
            raise OutboxValidationError("Specify delay_seconds or available_at, not both")
        if delay_seconds is None and available_at is None:
            raise OutboxValidationError("delay_seconds or available_at is required")
        now = self._now()
        target = (
            now + duration_delta(delay_seconds, field_name="delay_seconds")
            if delay_seconds is not None else normalize_utc(available_at, field_name="available_at")
        )
        with self._lock:
            message = self._require_locked(message_id)
            if message.is_terminal:
                raise OutboxStateError(message_id, message.state.value, "reschedule")
            if message.state is OutboxState.CLAIMED:
                message = self._check_claimed_locked(message_id, fencing_token, None, now)
            elif fencing_token is not None and fencing_token != message.fencing_token:
                raise OutboxFencingError(message_id, expected=message.fencing_token, actual=fencing_token)
            updated = replace(
                message, state=OutboxState.PENDING, available_at=target,
                claimed_by=None, claim_expires_at=None,
            )
            self._messages[message_id] = updated
            return updated.clone()

    def list_dead_letters(
        self, *, limit: int | None = None, offset: int = 0,
        aggregate_type: str | None = None, event_type: str | None = None,
    ) -> list[OutboxMessage]:
        """Return dead-lettered messages ordered by creation and append order."""

        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise OutboxValidationError("limit must be a non-negative integer or None")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise OutboxValidationError("offset must be a non-negative integer")
        with self._lock:
            dead = [
                message for message in self._messages.values()
                if message.state is OutboxState.DEAD
                and (aggregate_type is None or message.aggregate_type == aggregate_type)
                and (event_type is None or message.event_type == event_type)
            ]
            dead.sort(key=lambda item: (item.created_at, self._order[item.message_id]))
            dead = dead[offset:] if limit is None else dead[offset:offset + limit]
            return [message.clone() for message in dead]

    dead_letters = list_dead_letters

    def requeue(
        self, message_id: str, *, reset_attempts: bool = True,
        available_at: datetime | None = None,
    ) -> OutboxMessage:
        """Return a dead-lettered message to pending with a fresh retry budget."""

        if not isinstance(reset_attempts, bool):
            raise OutboxValidationError("reset_attempts must be a boolean")
        now = self._now()
        available = now if available_at is None else normalize_utc(available_at, field_name="available_at")
        with self._lock:
            message = self._require_locked(message_id)
            if message.state is not OutboxState.DEAD:
                raise OutboxStateError(message_id, message.state.value, "requeue")
            updated = replace(
                message, state=OutboxState.PENDING,
                attempts=0 if reset_attempts else message.attempts,
                available_at=available, claimed_by=None, claim_expires_at=None,
                last_error=None, delivered_at=None,
            )
            self._messages[message_id] = updated
            return updated.clone()

    def purge_delivered(
        self, cutoff: datetime | timedelta | int | float | None = None, *,
        older_than: datetime | timedelta | int | float | None = None,
        before: datetime | None = None, now: datetime | None = None,
    ) -> int:
        """Delete delivered rows older than an absolute cutoff or relative age."""

        choices = [value for value in (cutoff, older_than, before) if value is not None]
        if len(choices) != 1:
            raise OutboxValidationError("Specify exactly one of cutoff, older_than, or before")
        current = self._now() if now is None else normalize_utc(now, field_name="now")
        raw = choices[0]
        if isinstance(raw, datetime):
            resolved_cutoff = normalize_utc(raw, field_name="cutoff")
        else:
            resolved_cutoff = current - duration_delta(raw, field_name="older_than")
        removed = 0
        with self._lock:
            for message_id, message in tuple(self._messages.items()):
                if (message.state is OutboxState.DELIVERED and message.delivered_at is not None
                        and message.delivered_at < resolved_cutoff):
                    del self._messages[message_id]
                    self._order.pop(message_id, None)
                    for key, indexed_id in tuple(self._idempotency.items()):
                        if indexed_id == message_id:
                            del self._idempotency[key]
                    removed += 1
        return removed

    def stats(self, now: datetime | None = None) -> OutboxStats:
        """Return counts by state and oldest pending message age."""

        current = self._now() if now is None else normalize_utc(now, field_name="now")
        counts = {state: 0 for state in OutboxState}
        oldest: datetime | None = None
        with self._lock:
            for message in self._messages.values():
                counts[message.state] += 1
                if message.state is OutboxState.PENDING:
                    oldest = message.created_at if oldest is None else min(oldest, message.created_at)
            return OutboxStats(
                pending=counts[OutboxState.PENDING], claimed=counts[OutboxState.CLAIMED],
                delivered=counts[OutboxState.DELIVERED], dead=counts[OutboxState.DEAD],
                total=len(self._messages), oldest_pending_at=oldest,
                oldest_pending_age_seconds=(None if oldest is None else max(0.0, (current - oldest).total_seconds())),
            )

    def export_snapshot(self) -> str:
        """Export all messages in append order as a deterministic JSON snapshot."""

        with self._lock:
            ordered = sorted(self._messages, key=self._order.__getitem__)
            snapshot = {
                "format": SNAPSHOT_FORMAT, "version": SNAPSHOT_VERSION,
                "messages": [self._messages[message_id].to_dict() for message_id in ordered],
            }
        return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def import_snapshot(
        self, data: str | bytes | Mapping[str, Any], *, replace: bool = True,
    ) -> int:
        """Atomically replace or merge with a validated JSON snapshot."""

        if not isinstance(replace, bool):
            raise OutboxValidationError("replace must be a boolean")
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _conflict("snapshot bytes must be UTF-8 JSON") from exc
        if isinstance(data, str):
            try:
                document = json.loads(data)
            except json.JSONDecodeError as exc:
                raise _conflict("snapshot is not valid JSON", position=exc.pos) from exc
        elif isinstance(data, Mapping):
            document = dict(data)
        else:
            raise _conflict("snapshot must be JSON text, bytes, or a mapping")
        if not isinstance(document, Mapping):
            raise _conflict("snapshot root must be a JSON object")
        if document.get("format") != SNAPSHOT_FORMAT:
            raise _conflict("snapshot format is not supported")
        version = document.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SNAPSHOT_VERSION:
            raise _conflict("snapshot version is not supported", version=version, supported=SNAPSHOT_VERSION)
        raw_messages = document.get("messages")
        if not isinstance(raw_messages, list):
            raise _conflict("snapshot messages must be a list")
        parsed: list[OutboxMessage] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for index, item in enumerate(raw_messages):
            try:
                message = OutboxMessage.from_dict(item)
            except Exception as exc:
                raise _conflict(f"invalid outbox message at index {index}", index=index, reason=str(exc)) from exc
            if message.message_id in seen_ids:
                raise _conflict("snapshot contains duplicate message IDs", message_id=message.message_id)
            seen_ids.add(message.message_id)
            if message.idempotency_key is not None:
                if message.idempotency_key in seen_keys:
                    raise _conflict("snapshot contains duplicate idempotency keys", idempotency_key=message.idempotency_key)
                seen_keys.add(message.idempotency_key)
            parsed.append(message)
        with self._lock:
            if replace:
                messages: dict[str, OutboxMessage] = {}
                order: dict[str, int] = {}
                idempotency: dict[str, str] = {}
                next_order = 0
            else:
                messages, order = dict(self._messages), dict(self._order)
                idempotency, next_order = dict(self._idempotency), self._next_order
            for message in parsed:
                if message.message_id in messages:
                    raise _conflict("snapshot message ID conflicts with existing store", message_id=message.message_id)
                if message.idempotency_key is not None and message.idempotency_key in idempotency:
                    raise _conflict(
                        "snapshot idempotency key conflicts with existing store",
                        idempotency_key=message.idempotency_key,
                    )
                messages[message.message_id] = message
                order[message.message_id] = next_order
                next_order += 1
                if message.idempotency_key is not None:
                    idempotency[message.idempotency_key] = message.message_id
            self._messages, self._order, self._idempotency = messages, order, idempotency
            self._next_order = next_order
        return len(parsed)


__all__ = ["InMemoryOutboxStore", "OutboxStore", "SNAPSHOT_FORMAT", "SNAPSHOT_VERSION"]

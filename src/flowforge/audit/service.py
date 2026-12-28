"""Audit queries, chain verification reports, JSONL transfer, and archives."""

from __future__ import annotations

import hashlib
import io
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from enum import StrEnum
from typing import IO, Any

from .errors import (
    AuditArchiveError,
    AuditArchiveIntegrityError,
    AuditChainError,
    AuditExportError,
    AuditImportError,
    AuditValidationError,
)
from .export import (
    AuditArchiveManifest,
    AuditArchiveStore,
    InMemoryAuditArchiveStore,
    read_jsonl,
    verify_event_chain,
    write_jsonl,
)
from .models import (
    GENESIS_HASH,
    SHA256_HEX_PATTERN,
    AuditEvent,
    AuditOutcome,
    ensure_utc,
    format_utc,
)
from .store import InMemoryAuditLog


class AuditSortOrder(StrEnum):
    """Supported audit-event ordering for query results."""

    ASCENDING = "asc"
    DESCENDING = "desc"


def _validate_text_filter(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise AuditValidationError(
            f"{field_name} must be a non-empty string or None",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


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


def _validate_time_range(
    occurred_after: datetime | None,
    occurred_before: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    after = (
        None
        if occurred_after is None
        else ensure_utc(occurred_after, field_name="occurred_after")
    )
    before = (
        None
        if occurred_before is None
        else ensure_utc(occurred_before, field_name="occurred_before")
    )
    if after is not None and before is not None and after > before:
        raise AuditValidationError(
            "occurred_after must not be later than occurred_before",
            details={
                "field": "occurred_after",
                "occurred_after": format_utc(after),
                "occurred_before": format_utc(before),
            },
        )
    return after, before


def _validate_sequence_bound(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AuditValidationError(
            f"{field_name} must be a non-negative integer or None",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _to_primitive(value: Any) -> Any:
    """Convert frozen result dataclasses into JSON-compatible structures."""

    if isinstance(value, datetime):
        return format_utc(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, AuditEvent):
        return value.to_dict()
    if isinstance(value, AuditArchiveManifest):
        return _to_primitive(value.summary)
    if is_dataclass(value):
        return {
            field.name: _to_primitive(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _to_primitive(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_primitive(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class AuditQueryResult:
    """One filtered and ordered page of audit events."""

    items: tuple[AuditEvent, ...]
    total: int
    limit: int
    offset: int
    sort_order: AuditSortOrder

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        """Alias for ``items`` matching the log terminology."""

        return self.items

    @property
    def has_more(self) -> bool:
        """Whether more matching events exist after this page."""

        return self.offset + len(self.items) < self.total

    def to_dict(self) -> dict[str, Any]:
        """Serialize the query result to JSON-compatible primitives."""

        payload = _to_primitive(self)
        payload["has_more"] = self.has_more
        return payload


@dataclass(frozen=True, slots=True)
class AuditChainIssue:
    """The first detected break in an audit hash chain."""

    index: int | None
    sequence: int | None
    event_id: str | None
    reason: str
    message: str
    expected: str | None = None
    actual: str | None = None
    expected_sequence: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the issue to JSON-compatible primitives."""

        return {
            key: value
            for key, value in _to_primitive(self).items()
            if value is not None
        }


@dataclass(frozen=True, slots=True)
class AuditChainReport:
    """Result of checking one audit chain snapshot or imported chain."""

    valid: bool
    checked_events: int
    anchor_sequence: int
    anchor_hash: str
    head_sequence: int
    head_hash: str
    first_issue: AuditChainIssue | None
    issues: tuple[AuditChainIssue, ...] = ()

    @property
    def broken_at_sequence(self) -> int | None:
        """Sequence of the first broken event, if the chain is invalid."""

        return None if self.first_issue is None else self.first_issue.sequence

    def to_dict(self) -> dict[str, Any]:
        """Serialize the verification report to JSON-compatible primitives."""

        return _to_primitive(self)


@dataclass(frozen=True, slots=True)
class AuditExportResult:
    """Complete JSONL export payload and its certificate metadata."""

    jsonl: str
    metadata: Mapping[str, Any]
    footer: Mapping[str, Any]

    @property
    def event_count(self) -> int:
        """Number of event records in the export."""

        return int(self.metadata["event_count"])

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-compatible export details for callers and logs."""

        return _to_primitive(self)


@dataclass(frozen=True, slots=True)
class AuditImportResult:
    """Outcome of importing a verified JSONL export into a log."""

    imported: tuple[AuditEvent, ...]
    metadata: Mapping[str, Any]
    footer: Mapping[str, Any]

    @property
    def imported_count(self) -> int:
        """Number of events appended to the target audit log."""

        return len(self.imported)

    @property
    def first_sequence(self) -> int | None:
        """First imported sequence, or ``None`` for an empty import."""

        return None if not self.imported else self.imported[0].sequence

    @property
    def last_sequence(self) -> int | None:
        """Last imported sequence, or ``None`` for an empty import."""

        return None if not self.imported else self.imported[-1].sequence

    def to_dict(self) -> dict[str, Any]:
        """Serialize the import outcome to JSON-compatible primitives."""

        payload = _to_primitive(self)
        payload["imported_count"] = self.imported_count
        return payload


@dataclass(frozen=True, slots=True)
class AuditArchivePlan:
    """Prepared retention archive manifest and the events it covers."""

    manifest: AuditArchiveManifest
    events: tuple[AuditEvent, ...]

    @property
    def archive_id(self) -> str:
        """Stable identifier of the prepared archive."""

        return self.manifest.archive_id

    @property
    def sha256(self) -> str:
        """SHA-256 digest of the archived JSONL segment."""

        return self.manifest.jsonl_sha256

    @property
    def event_count(self) -> int:
        """Number of events covered by the archive."""

        return self.manifest.event_count

    @property
    def first_sequence(self) -> int:
        """First archived sequence."""

        return self.manifest.first_sequence

    @property
    def last_sequence(self) -> int:
        """Last archived sequence."""

        return self.manifest.last_sequence

    def to_dict(self) -> dict[str, Any]:
        """Serialize the archive plan, including segment checksum metadata."""

        return {
            "archive_id": self.archive_id,
            "sha256": self.sha256,
            "event_count": self.event_count,
            "first_sequence": self.first_sequence,
            "last_sequence": self.last_sequence,
            "manifest": self.manifest.summary,
        }


@dataclass(frozen=True, slots=True)
class AuditArchiveVerification:
    """Verification result for a stored archive manifest and rebuild."""

    valid: bool
    archive_id: str
    sha256: str
    event_count: int
    first_sequence: int
    last_sequence: int
    manifest: AuditArchiveManifest
    error: str | None = None
    first_broken_sequence: int | None = None

    @property
    def jsonl_sha256(self) -> str:
        """Alias for the manifest's segment SHA-256 digest."""

        return self.sha256

    def to_dict(self) -> dict[str, Any]:
        """Serialize archive verification details."""

        return _to_primitive(self)


@dataclass(frozen=True, slots=True)
class AuditRetentionPolicy:
    """Retention window used to select the prefix eligible for archival."""

    max_age: float | None = None
    retain_count: int | None = None
    retain_latest: int | None = None

    def __post_init__(self) -> None:
        retain_latest = (
            self.retain_latest
            if self.retain_latest is not None
            else self.retain_count
        )
        if self.max_age is not None:
            if isinstance(self.max_age, bool) or not isinstance(self.max_age, (int, float)):
                raise AuditValidationError(
                    "max_age must be a non-negative number or None",
                    details={"field": "max_age", "value": repr(self.max_age)},
                )
            if self.max_age < 0:
                raise AuditValidationError(
                    "max_age must be a non-negative number or None",
                    details={"field": "max_age", "value": self.max_age},
                )
        if retain_latest is not None and (
            isinstance(retain_latest, bool)
            or not isinstance(retain_latest, int)
            or retain_latest < 0
        ):
            raise AuditValidationError(
                "retain_latest must be a non-negative integer or None",
                details={"field": "retain_latest", "value": repr(retain_latest)},
            )

    @property
    def keep_latest(self) -> int:
        """Normalized number of most recent events to keep."""

        return (
            self.retain_latest
            if self.retain_latest is not None
            else self.retain_count or 0
        )

    def select_cutoff(
        self,
        events: Sequence[AuditEvent],
        *,
        now: datetime | None = None,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> tuple[AuditEvent, ...]:
        """Return the contiguous prefix that may be archived."""

        _validate_anchor(anchor_hash, anchor_sequence)
        if not events:
            return ()
        for index, event in enumerate(events):
            if not isinstance(event, AuditEvent):
                raise AuditValidationError(
                    "events must contain only AuditEvent instances",
                    details={"field": "events", "index": index},
                )
            if event.sequence != anchor_sequence + index + 1:
                raise AuditValidationError(
                    "events must form a contiguous sequence starting after anchor_sequence",
                    details={
                        "field": "events",
                        "index": index,
                    },
                )
        keep_latest = self.keep_latest
        eligible_count = max(0, len(events) - keep_latest)
        if self.max_age is not None:
            cutoff_now = (
                datetime.now(timezone.utc)
                if now is None
                else ensure_utc(now, field_name="now")
            )
            age_limit = cutoff_now.timestamp() - self.max_age
            age_eligible = 0
            for event in events[:eligible_count]:
                if event.occurred_at.timestamp() > age_limit:
                    break
                age_eligible += 1
            eligible_count = min(eligible_count, age_eligible)
        return tuple(events[:eligible_count])


def _validate_anchor(anchor_hash: object, anchor_sequence: object) -> tuple[str, int]:
    if not isinstance(anchor_hash, str) or SHA256_HEX_PATTERN.fullmatch(anchor_hash) is None:
        raise AuditValidationError(
            "anchor_hash must be a 64-character lowercase hexadecimal SHA-256 digest",
            details={"field": "anchor_hash", "value_type": type(anchor_hash).__name__},
        )
    if (
        isinstance(anchor_sequence, bool)
        or not isinstance(anchor_sequence, int)
        or anchor_sequence < 0
    ):
        raise AuditValidationError(
            "anchor_sequence must be a non-negative integer",
            details={"field": "anchor_sequence", "value": repr(anchor_sequence)},
        )
    if anchor_sequence == 0 and anchor_hash != GENESIS_HASH:
        raise AuditValidationError(
            "anchor_hash must be GENESIS_HASH when anchor_sequence is 0",
            details={"field": "anchor_hash"},
        )
    return anchor_hash, anchor_sequence


class AuditService:
    """Higher-level audit operations over an immutable hash-chained log."""

    def __init__(
        self,
        log: InMemoryAuditLog | None = None,
        *,
        archive_store: AuditArchiveStore | None = None,
        clock: object | None = None,
    ) -> None:
        if log is None:
            log = InMemoryAuditLog()
        if not isinstance(log, InMemoryAuditLog):
            raise AuditValidationError(
                "log must be an InMemoryAuditLog",
                details={"field": "log", "value_type": type(log).__name__},
            )
        if archive_store is not None and not isinstance(archive_store, AuditArchiveStore):
            raise AuditValidationError(
                "archive_store must implement AuditArchiveStore",
                details={"field": "archive_store", "value_type": type(archive_store).__name__},
            )
        self._log = log
        self._archives: AuditArchiveStore = (
            archive_store
            if archive_store is not None
            else InMemoryAuditArchiveStore()
        )
        self._clock = clock

    @property
    def log(self) -> InMemoryAuditLog:
        """Underlying append-only audit log."""

        return self._log

    @property
    def archive_store(self) -> AuditArchiveStore:
        """Archive store used by retention operations."""

        return self._archives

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
        """Append an event directly to the backing log."""

        return self._log.append(
            actor_id,
            action,
            resource_type,
            resource_id,
            outcome,
            request_id=request_id,
            metadata=metadata,
            occurred_at=occurred_at,
        )

    def query(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        occurred_from: datetime | None = None,
        occurred_to: datetime | None = None,
        outcome: AuditOutcome | str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        sort_order: AuditSortOrder | str = AuditSortOrder.ASCENDING,
        actor_id: str | None = None,
        occurred_after: datetime | None = None,
        occurred_before: datetime | None = None,
    ) -> AuditQueryResult:
        """Query events with filters, ordering, and offset pagination."""

        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        normalized_actor = _validate_text_filter(
            actor if actor is not None else actor_id,
            field_name="actor",
        )
        normalized_action = _validate_text_filter(action, field_name="action")
        normalized_resource_type = _validate_text_filter(
            resource_type,
            field_name="resource_type",
        )
        normalized_resource_id = _validate_text_filter(
            resource_id,
            field_name="resource_id",
        )
        normalized_outcome = None
        if outcome is not None:
            if isinstance(outcome, AuditOutcome):
                normalized_outcome = outcome
            else:
                try:
                    normalized_outcome = AuditOutcome(outcome)
                except (TypeError, ValueError) as exc:
                    raise AuditValidationError(
                        "outcome must be one of: success, failure, denied",
                        details={
                            "field": "outcome",
                            "value": outcome if isinstance(outcome, str) else repr(outcome),
                        },
                    ) from exc
        after, before = _validate_time_range(
            occurred_from if occurred_from is not None else occurred_after,
            occurred_to if occurred_to is not None else occurred_before,
        )
        try:
            order = (
                sort_order
                if isinstance(sort_order, AuditSortOrder)
                else AuditSortOrder(sort_order)
            )
        except (TypeError, ValueError) as exc:
            raise AuditValidationError(
                "sort_order must be one of: asc, desc",
                details={
                    "field": "sort_order",
                    "value": sort_order if isinstance(sort_order, str) else repr(sort_order),
                },
            ) from exc
        total = self._log.count(
            actor_id=normalized_actor,
            action=normalized_action,
            resource_type=normalized_resource_type,
            resource_id=normalized_resource_id,
            outcome=normalized_outcome,
            occurred_after=after,
            occurred_before=before,
        )
        if order is AuditSortOrder.ASCENDING or total == 0:
            items = tuple(
                self._log.list(
                    actor_id=normalized_actor,
                    action=normalized_action,
                    resource_type=normalized_resource_type,
                    resource_id=normalized_resource_id,
                    outcome=normalized_outcome,
                    occurred_after=after,
                    occurred_before=before,
                    limit=normalized_limit,
                    offset=normalized_offset,
                )
            )
        else:
            matching = self._log.list(
                actor_id=normalized_actor,
                action=normalized_action,
                resource_type=normalized_resource_type,
                resource_id=normalized_resource_id,
                outcome=normalized_outcome,
                occurred_after=after,
                occurred_before=before,
                limit=total,
                offset=0,
            )
            reversed_items = list(reversed(matching))
            items = tuple(
                reversed_items[
                    normalized_offset : normalized_offset + normalized_limit
                ]
            )
        return AuditQueryResult(
            items=items,
            total=total,
            limit=normalized_limit,
            offset=normalized_offset,
            sort_order=order,
        )

    def verify_chain(
        self,
        events: Iterable[AuditEvent] | None = None,
        *,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> AuditChainReport:
        """Verify a chain and report the first break without raising."""

        if events is None:
            chain = self._log.snapshot()
            actual_anchor_hash = self._log.anchor_hash
            actual_anchor_sequence = self._log.anchor_sequence
        else:
            chain = tuple(events)
            actual_anchor_hash, actual_anchor_sequence = _validate_anchor(
                anchor_hash,
                anchor_sequence,
            )
        return self.verify_events(
            chain,
            anchor_hash=actual_anchor_hash,
            anchor_sequence=actual_anchor_sequence,
        )

    def verify_events(
        self,
        events: Sequence[AuditEvent],
        *,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> AuditChainReport:
        """Verify an explicit chain snapshot against an explicit anchor."""

        actual_anchor_hash, actual_anchor_sequence = _validate_anchor(
            anchor_hash,
            anchor_sequence,
        )
        snapshot = tuple(events)
        head_sequence = actual_anchor_sequence
        head_hash = actual_anchor_hash
        for event in snapshot:
            if isinstance(event, AuditEvent):
                head_sequence = event.sequence
                head_hash = event.event_hash
        try:
            verify_event_chain(
                snapshot,
                anchor_hash=actual_anchor_hash,
                anchor_sequence=actual_anchor_sequence,
            )
        except AuditChainError as exc:
            issue = AuditChainIssue(
                index=exc.index,
                sequence=exc.sequence,
                event_id=exc.event_id,
                reason=exc.reason,
                message=exc.message,
                expected=exc.expected,
                actual=exc.actual,
                expected_sequence=exc.expected_sequence,
            )
            return AuditChainReport(
                valid=False,
                checked_events=len(snapshot),
                anchor_sequence=actual_anchor_sequence,
                anchor_hash=actual_anchor_hash,
                head_sequence=head_sequence,
                head_hash=head_hash,
                first_issue=issue,
                issues=(issue,),
            )
        return AuditChainReport(
            valid=True,
            checked_events=len(snapshot),
            anchor_sequence=actual_anchor_sequence,
            anchor_hash=actual_anchor_hash,
            head_sequence=head_sequence,
            head_hash=head_hash,
            first_issue=None,
            issues=(),
        )

    def verify_chain_or_raise(
        self,
        events: Iterable[AuditEvent] | None = None,
        *,
        anchor_hash: str = GENESIS_HASH,
        anchor_sequence: int = 0,
    ) -> AuditChainReport:
        """Verify a chain and raise :class:`AuditChainError` when broken."""

        report = self.verify_chain(
            events,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
        )
        if not report.valid:
            issue = report.first_issue
            assert issue is not None
            raise AuditChainError(
                issue.message,
                reason=issue.reason,
                sequence=issue.sequence,
                index=issue.index,
                event_id=issue.event_id,
                expected=issue.expected,
                actual=issue.actual,
                expected_sequence=issue.expected_sequence,
            )
        return report

    def export_jsonl(
        self,
        *,
        after_sequence: int | None = None,
        through_sequence: int | None = None,
        exported_at: datetime | None = None,
    ) -> AuditExportResult:
        """Export a verified contiguous chain range as complete JSONL."""

        after = _validate_sequence_bound(after_sequence, field_name="after_sequence")
        through = _validate_sequence_bound(through_sequence, field_name="through_sequence")
        if after is not None and through is not None and after > through:
            raise AuditValidationError(
                "after_sequence must not exceed through_sequence",
                details={
                    "field": "after_sequence",
                    "after_sequence": after,
                    "through_sequence": through,
                },
            )
        events = self._log.snapshot(
            after_sequence=after,
            through_sequence=through,
        )
        anchor_hash = self._log.anchor_hash
        anchor_sequence = self._log.anchor_sequence
        head_sequence = anchor_sequence + len(self._log)
        if after is not None and after > head_sequence:
            raise AuditExportError(
                "after_sequence exceeds the retained chain head",
                details={
                    "field": "after_sequence",
                    "after_sequence": after,
                    "head_sequence": head_sequence,
                },
            )
        if not events and after is not None and after > anchor_sequence:
            previous = self._log.get(after)
            if previous is None:
                raise AuditExportError(
                    "after_sequence is not available in the retained chain",
                    details={"field": "after_sequence", "after_sequence": after},
                )
            anchor_hash = previous.event_hash
            anchor_sequence = previous.sequence
        elif events and events[0].sequence != anchor_sequence + 1:
            previous = self._log.get(events[0].sequence - 1)
            if previous is None:
                raise AuditExportError(
                    "exported range cannot be linked to a retained predecessor",
                    details={"first_sequence": events[0].sequence},
                )
            anchor_hash = previous.event_hash
            anchor_sequence = previous.sequence
        self.verify_chain_or_raise(
            events,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
        )
        timestamp = self._now() if exported_at is None else exported_at
        stream = io.StringIO()
        write_jsonl(
            stream,
            events,
            exported_at=timestamp,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
        )
        payload = stream.getvalue()
        parsed_metadata, parsed_events, footer = read_jsonl(io.StringIO(payload))
        if len(parsed_events) != len(events):
            raise AuditExportError("Exported JSONL failed round-trip validation")
        return AuditExportResult(
            jsonl=payload,
            metadata=parsed_metadata,
            footer=footer,
        )

    def export_to_stream(
        self,
        stream: IO[str],
        *,
        after_sequence: int | None = None,
        through_sequence: int | None = None,
        exported_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Write a verified JSONL export to a caller-provided text stream."""

        export = self.export_jsonl(
            after_sequence=after_sequence,
            through_sequence=through_sequence,
            exported_at=exported_at,
        )
        if not hasattr(stream, "write") or not callable(stream.write):
            raise AuditExportError("stream must provide a writable write() method")
        stream.write(export.jsonl)
        return dict(export.metadata)

    def validate_export(
        self,
        source: str | bytes | Iterable[str | bytes] | IO[str] | IO[bytes],
    ) -> tuple[dict[str, Any], tuple[AuditEvent, ...], dict[str, Any]]:
        """Parse and verify a JSONL export without appending it to the log."""

        metadata, events, footer = read_jsonl(self._as_readable_stream(source))
        return dict(metadata), tuple(events), dict(footer)

    def import_jsonl(
        self,
        source: str | bytes | Iterable[str | bytes] | IO[str] | IO[bytes],
        *,
        verify: bool = True,
    ) -> AuditImportResult:
        """Validate a JSONL export and append it atomically to the log."""

        if not isinstance(verify, bool):
            raise AuditValidationError(
                "verify must be a boolean",
                details={"field": "verify", "value_type": type(verify).__name__},
            )
        if not verify:
            raise AuditValidationError(
                "JSONL imports must be verified before they can be appended",
                details={"field": "verify"},
            )
        metadata, events, footer = self.validate_export(source)
        imported = self._log.import_events(events)
        return AuditImportResult(
            imported=tuple(imported),
            metadata=metadata,
            footer=footer,
        )

    def archive(
        self,
        *,
        policy: AuditRetentionPolicy | None = None,
        before: datetime | None = None,
        retain_latest: int | None = None,
        archive_id: str | None = None,
        created_at: datetime | None = None,
        trim: bool = False,
        max_events: int | None = None,
    ) -> AuditArchivePlan:
        """Build a SHA-256-certified retention archive manifest."""

        if policy is not None and not isinstance(policy, AuditRetentionPolicy):
            raise AuditValidationError(
                "policy must be an AuditRetentionPolicy or None",
                details={"field": "policy", "value_type": type(policy).__name__},
            )
        if not isinstance(trim, bool):
            raise AuditValidationError(
                "trim must be a boolean",
                details={"field": "trim", "value_type": type(trim).__name__},
            )
        if max_events is not None and (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or max_events < 1
        ):
            raise AuditValidationError(
                "max_events must be a positive integer or None",
                details={"field": "max_events", "value": repr(max_events)},
            )
        if policy is None:
            if retain_latest is None and before is None and max_events is None:
                raise AuditValidationError(
                    "archive requires a policy, before, retain_latest, or max_events",
                    details={"field": "policy"},
                )
            policy = AuditRetentionPolicy(
                max_age=None,
                retain_latest=retain_latest,
            )
        now = self._now()
        events = self._log.snapshot()
        selected = policy.select_cutoff(
            events,
            now=now,
            anchor_hash=self._log.anchor_hash,
            anchor_sequence=self._log.anchor_sequence,
        )
        if before is not None:
            cutoff = ensure_utc(before, field_name="before")
            bounded: list[AuditEvent] = []
            for event in selected:
                if event.occurred_at >= cutoff:
                    break
                bounded.append(event)
            selected = tuple(bounded)
        if max_events is not None:
            selected = selected[:max_events]
        if not selected:
            raise AuditArchiveError(
                "No audit events satisfy the retention policy",
                details={"event_count": 0},
            )
        anchor_hash = self._log.anchor_hash
        anchor_sequence = self._log.anchor_sequence
        if selected[0].sequence != anchor_sequence + 1:
            raise AuditArchiveError(
                "Retention archive must start at the retained chain anchor",
                details={
                    "anchor_sequence": anchor_sequence,
                    "first_sequence": selected[0].sequence,
                },
            )
        self.verify_chain_or_raise(
            selected,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
        )
        segment_stream = io.StringIO()
        write_jsonl(
            segment_stream,
            selected,
            exported_at=now,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
            head_hash=selected[-1].event_hash,
            head_sequence=selected[-1].sequence,
        )
        jsonl = segment_stream.getvalue()
        encoded = jsonl.encode("utf-8")
        manifest = AuditArchiveManifest(
            archive_id=(
                archive_id
                if archive_id is not None
                else self._default_archive_id(selected, encoded)
            ),
            created_at=now if created_at is None else created_at,
            anchor_hash=anchor_hash,
            anchor_sequence=anchor_sequence,
            first_sequence=selected[0].sequence,
            last_sequence=selected[-1].sequence,
            first_hash=selected[0].event_hash,
            last_hash=selected[-1].event_hash,
            head_hash=selected[-1].event_hash,
            head_sequence=selected[-1].sequence,
            event_count=len(selected),
            jsonl_sha256=hashlib.sha256(encoded).hexdigest(),
            jsonl_bytes=len(encoded),
            jsonl=jsonl,
        )
        stored = self._archives.write(manifest)
        if trim:
            self._log.trim_to(selected[-1].sequence)
        return AuditArchivePlan(manifest=stored, events=tuple(selected))

    def verify_archive(
        self,
        archive: AuditArchiveManifest | str,
    ) -> AuditArchiveVerification:
        """Verify archive digest, embedded JSONL, and hash-chain continuity."""

        if isinstance(archive, str):
            manifest = self._archives.get(archive)
            if manifest is None:
                raise AuditArchiveError(
                    "Audit archive was not found",
                    details={"archive_id": archive},
                )
        elif isinstance(archive, AuditArchiveManifest):
            manifest = archive
        else:
            raise AuditValidationError(
                "archive must be an AuditArchiveManifest or archive_id",
                details={"field": "archive", "value_type": type(archive).__name__},
            )

        try:
            encoded = manifest.jsonl.encode("utf-8")
            actual_sha = hashlib.sha256(encoded).hexdigest()
            if len(encoded) != manifest.jsonl_bytes or actual_sha != manifest.jsonl_sha256:
                raise AuditArchiveIntegrityError(
                    "Audit archive segment digest does not match manifest",
                    details={
                        "archive_id": manifest.archive_id,
                        "expected_sha256": manifest.jsonl_sha256,
                        "actual_sha256": actual_sha,
                    },
                )
            metadata, events, footer = read_jsonl(io.StringIO(manifest.jsonl))
            if metadata["event_count"] != manifest.event_count:
                raise AuditArchiveIntegrityError(
                    "Audit archive event_count does not match manifest",
                    details={"archive_id": manifest.archive_id},
                )
            if (
                metadata["first_sequence"] != manifest.first_sequence
                or metadata["last_sequence"] != manifest.last_sequence
                or metadata["first_hash"] != manifest.first_hash
                or metadata["last_hash"] != manifest.last_hash
            ):
                raise AuditArchiveIntegrityError(
                    "Audit archive segment bounds do not match manifest",
                    details={"archive_id": manifest.archive_id},
                )
            if footer.get("record_type") != "footer":
                raise AuditArchiveIntegrityError(
                    "Audit archive segment is missing its footer",
                    details={"archive_id": manifest.archive_id},
                )
            return AuditArchiveVerification(
                valid=True,
                archive_id=manifest.archive_id,
                sha256=manifest.jsonl_sha256,
                event_count=len(events),
                first_sequence=manifest.first_sequence,
                last_sequence=manifest.last_sequence,
                manifest=manifest,
                error=None,
                first_broken_sequence=None,
            )
        except AuditChainError as exc:
            return AuditArchiveVerification(
                valid=False,
                archive_id=manifest.archive_id,
                sha256=manifest.jsonl_sha256,
                event_count=manifest.event_count,
                first_sequence=manifest.first_sequence,
                last_sequence=manifest.last_sequence,
                manifest=manifest,
                error=exc.message,
                first_broken_sequence=exc.sequence,
            )
        except (AuditArchiveError, AuditImportError) as exc:
            message = getattr(exc, "message", str(exc))
            broken_sequence = None
            details = getattr(exc, "details", {})
            candidate = details.get("sequence") if isinstance(details, Mapping) else None
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                broken_sequence = candidate
            return AuditArchiveVerification(
                valid=False,
                archive_id=manifest.archive_id,
                sha256=manifest.jsonl_sha256,
                event_count=manifest.event_count,
                first_sequence=manifest.first_sequence,
                last_sequence=manifest.last_sequence,
                manifest=manifest,
                error=message,
                first_broken_sequence=broken_sequence,
            )

    def verify_all_archives(self) -> tuple[AuditArchiveVerification, ...]:
        """Verify every manifest currently stored in the archive store."""

        return tuple(
            self.verify_archive(manifest)
            for manifest in self._archives.list()
        )

    def list_archives(self) -> tuple[AuditArchiveManifest, ...]:
        """Return all stored archive manifests ordered by chain position."""

        return tuple(self._archives.list())

    def get_archive(self, archive_id: str) -> AuditArchiveManifest | None:
        """Return one stored archive manifest by id."""

        return self._archives.get(archive_id)

    def _now(self) -> datetime:
        clock = self._clock
        if clock is None:
            return datetime.now(timezone.utc)
        if callable(clock):
            value = clock()
        elif hasattr(clock, "now") and callable(clock.now):
            value = clock.now()
        else:
            raise AuditValidationError(
                "clock must be callable or expose a zero-argument now() method",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        if not isinstance(value, datetime):
            raise AuditValidationError(
                "clock must return a datetime",
                details={"field": "clock", "value_type": type(value).__name__},
            )
        return ensure_utc(value, field_name="clock")

    @staticmethod
    def _default_archive_id(
        events: Sequence[AuditEvent],
        encoded: bytes,
    ) -> str:
        digest = hashlib.sha256(encoded).hexdigest()[:16]
        return f"audit-{events[0].sequence}-{events[-1].sequence}-{digest}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _as_readable_stream(
        source: str | bytes | Iterable[str | bytes] | IO[str] | IO[bytes],
    ) -> Iterable[str | bytes]:
        if isinstance(source, str):
            return io.StringIO(source)
        if isinstance(source, bytes):
            try:
                return io.StringIO(source.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise AuditImportError(
                    "JSONL bytes must be valid UTF-8",
                    details={"line": 1},
                ) from exc
        if hasattr(source, "read") and callable(source.read):
            return source  # type: ignore[return-value]
        if isinstance(source, Iterable):
            return source
        raise AuditImportError(
            "JSONL source must be a string, bytes, iterable of lines, or readable stream",
            details={"value_type": type(source).__name__},
        )


__all__ = [
    "AuditArchivePlan",
    "AuditArchiveVerification",
    "AuditChainIssue",
    "AuditChainReport",
    "AuditExportResult",
    "AuditImportResult",
    "AuditQueryResult",
    "AuditRetentionPolicy",
    "AuditService",
    "AuditSortOrder",
]

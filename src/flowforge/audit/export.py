"""Streaming JSONL export and validation for audit hash chains."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from typing import IO, Any
from typing import Protocol, runtime_checkable

from .errors import (
    AuditArchiveError,
    AuditArchiveIntegrityError,
    AuditChainError,
    AuditExportError,
    AuditImportError,
)
from .models import (
    GENESIS_HASH,
    SHA256_HEX_PATTERN,
    AuditEvent,
    ensure_utc,
    format_utc,
)
from .store import InMemoryAuditLog

JSONL_FORMAT = "flowforge.audit.jsonl"
JSONL_VERSION = 1
HEADER_RECORD_TYPE = "header"
EVENT_RECORD_TYPE = "event"
FOOTER_RECORD_TYPE = "footer"
ARCHIVE_FORMAT = "flowforge.audit.archive"
ARCHIVE_VERSION = 1


def _json_line(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _validate_optional_sequence(
    value: object,
    *,
    field_name: str,
    allow_none: bool = True,
) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AuditExportError(
            f"Audit export {field_name} must be a non-negative integer",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _validate_optional_hash(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise AuditExportError(
            f"Audit export {field_name} must be a SHA-256 hex digest or null",
            details={"field": field_name},
        )
    return value


def _validate_optional_time(value: object, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise AuditExportError(
            f"Audit export {field_name} must be an ISO-8601 timestamp or null",
            details={"field": field_name},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditExportError(
            f"Audit export {field_name} must be an ISO-8601 timestamp or null",
            details={"field": field_name},
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def _read_line_record(line: str, *, line_number: int) -> dict[str, Any]:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        raise AuditImportError(
            f"Invalid JSON at JSONL line {line_number}",
            details={"line": line_number},
        ) from exc
    if not isinstance(payload, dict):
        raise AuditImportError(
            f"JSONL record at line {line_number} must be a JSON object",
            details={"line": line_number},
        )
    return payload


def _iter_non_empty_lines(stream: Iterable[str | bytes]) -> Iterator[tuple[int, str]]:
    for line_number, raw_line in enumerate(stream, start=1):
        if isinstance(raw_line, bytes):
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise AuditImportError(
                    f"Invalid UTF-8 at JSONL line {line_number}",
                    details={"line": line_number},
                ) from exc
        elif isinstance(raw_line, str):
            line = raw_line
        else:
            raise AuditImportError(
                f"Invalid JSONL stream item at line {line_number}",
                details={"line": line_number},
            )
        if not line.strip():
            continue
        yield line_number, line


def _event_from_record(record: Mapping[str, Any], *, line_number: int) -> AuditEvent:
    event_payload = dict(record)
    record_type = event_payload.pop("record_type", EVENT_RECORD_TYPE)
    if record_type != EVENT_RECORD_TYPE:
        raise AuditImportError(
            f"Expected event record at JSONL line {line_number}",
            details={"line": line_number, "record_type": str(record_type)},
        )
    try:
        return AuditEvent.from_dict(event_payload)
    except Exception as exc:
        message = getattr(exc, "message", "Invalid audit event payload")
        raise AuditImportError(
            f"Invalid audit event at JSONL line {line_number}: {message}",
            details={"line": line_number},
        ) from exc


def serialize_event_line(event: AuditEvent) -> str:
    """Serialize one audit event as a single JSONL record."""

    if not isinstance(event, AuditEvent):
        raise AuditExportError(
            "Only AuditEvent instances can be exported",
            details={"value_type": type(event).__name__},
        )
    return _json_line({"record_type": EVENT_RECORD_TYPE, **event.to_dict()})


def write_jsonl(
    stream: IO[str],
    events: Iterable[AuditEvent],
    *,
    exported_at: datetime,
    anchor_hash: str = GENESIS_HASH,
    anchor_sequence: int = 0,
    head_hash: str | None = None,
    head_sequence: int | None = None,
) -> dict[str, Any]:
    """Write a complete JSONL chain export and return its header metadata.

    The function writes one header, one record per event, and one footer
    without buffering the whole chain in memory.  A caller that wants to
    verify the stream before exposing it can write to a temporary stream or
    provide events already verified by :class:`AuditService`.
    """

    if not hasattr(stream, "write") or not callable(stream.write):
        raise AuditExportError("stream must provide a writable write() method")
    if not isinstance(anchor_hash, str) or SHA256_HEX_PATTERN.fullmatch(anchor_hash) is None:
        raise AuditExportError("anchor_hash must be a SHA-256 hex digest")
    anchor_seq = _validate_optional_sequence(
        anchor_sequence,
        field_name="anchor_sequence",
        allow_none=False,
    )
    assert anchor_seq is not None
    if anchor_seq == 0 and anchor_hash != GENESIS_HASH:
        raise AuditExportError("anchor_hash must be GENESIS_HASH when anchor_sequence is 0")

    buffered_events: list[AuditEvent] = []
    for event in events:
        if not isinstance(event, AuditEvent):
            raise AuditExportError(
                "Audit stream contains a non-AuditEvent value",
                details={"value_type": type(event).__name__},
            )
        buffered_events.append(event)

    previous_hash = anchor_hash
    expected_sequence = anchor_seq + 1
    for event in buffered_events:
        if event.sequence != expected_sequence:
            raise AuditChainError(
                f"Audit event sequence gap or reordering during export: "
                f"expected {expected_sequence}, got {event.sequence}",
                reason="sequence_mismatch",
                sequence=event.sequence,
                expected_sequence=expected_sequence,
                expected=str(expected_sequence),
                actual=str(event.sequence),
            )
        if event.previous_hash != previous_hash:
            raise AuditChainError(
                f"Audit event sequence {event.sequence} has an invalid previous_hash",
                reason="previous_hash_mismatch",
                sequence=event.sequence,
                event_id=event.event_id,
                expected=previous_hash,
                actual=event.previous_hash,
            )
        calculated = event.calculate_hash()
        if calculated != event.event_hash:
            raise AuditChainError(
                f"Audit event sequence {event.sequence} failed hash verification",
                reason="event_hash_mismatch",
                sequence=event.sequence,
                event_id=event.event_id,
                expected=calculated,
                actual=event.event_hash,
            )
        previous_hash = event.event_hash
        expected_sequence += 1

    count = len(buffered_events)
    first_sequence = buffered_events[0].sequence if buffered_events else None
    last_sequence = buffered_events[-1].sequence if buffered_events else None
    first_hash = buffered_events[0].event_hash if buffered_events else None
    last_hash = buffered_events[-1].event_hash if buffered_events else None
    header = {
        "record_type": HEADER_RECORD_TYPE,
        "format": JSONL_FORMAT,
        "version": JSONL_VERSION,
        "exported_at": format_utc(exported_at),
        "anchor_hash": anchor_hash,
        "anchor_sequence": anchor_seq,
        "first_sequence": first_sequence,
        "last_sequence": last_sequence,
        "first_hash": first_hash,
        "last_hash": last_hash,
        "event_count": count,
    }
    stream.write(_json_line(header) + "\n")

    previous_hash = anchor_hash
    for event in buffered_events:
        stream.write(serialize_event_line(event) + "\n")
        previous_hash = event.event_hash

    selected_head_hash = previous_hash if head_hash is None else head_hash
    selected_head_sequence = last_sequence if head_sequence is None else head_sequence
    if head_hash is not None and previous_hash != head_hash:
        raise AuditChainError(
            "Exported events do not match the supplied head_hash",
            reason="previous_hash_mismatch",
            sequence=last_sequence,
            expected=previous_hash,
            actual=head_hash,
        )
    if (
        head_sequence is not None
        and selected_head_sequence != (last_sequence or anchor_seq)
    ):
        raise AuditChainError(
            "Exported events do not match the supplied head_sequence",
            reason="sequence_mismatch",
            sequence=last_sequence,
            expected_sequence=last_sequence or anchor_seq,
            actual=str(head_sequence),
        )

    metadata = {
        **header,
        "head_hash": selected_head_hash,
        "head_sequence": selected_head_sequence,
    }
    footer = {
        "record_type": FOOTER_RECORD_TYPE,
        "event_count": count,
        "first_sequence": first_sequence,
        "last_sequence": last_sequence,
        "first_hash": first_hash,
        "last_hash": last_hash,
        "head_hash": selected_head_hash,
        "head_sequence": selected_head_sequence,
    }
    stream.write(_json_line(footer) + "\n")
    return metadata


def read_header(stream: Iterable[str | bytes]) -> dict[str, Any]:
    """Read and validate the first non-empty JSONL record as a header."""

    for line_number, line in _iter_non_empty_lines(stream):
        record = _read_line_record(line, line_number=line_number)
        if record.get("record_type") != HEADER_RECORD_TYPE:
            raise AuditImportError(
                "JSONL export must begin with a header record",
                details={"line": line_number},
            )
        return record
    raise AuditImportError("JSONL export is empty")


def validate_header(header: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a JSONL header record."""

    if header.get("record_type") != HEADER_RECORD_TYPE:
        raise AuditImportError("Invalid audit export header record_type")
    if header.get("format") != JSONL_FORMAT:
        raise AuditImportError(
            "Unsupported audit export format",
            details={"field": "format"},
        )
    if header.get("version") != JSONL_VERSION:
        raise AuditImportError(
            "Unsupported audit export version",
            details={"field": "version"},
        )
    try:
        anchor_hash = _validate_optional_hash(
            header.get("anchor_hash"),
            field_name="anchor_hash",
        )
        anchor_sequence = _validate_optional_sequence(
            header.get("anchor_sequence"),
            field_name="anchor_sequence",
            allow_none=False,
        )
        first_sequence = _validate_optional_sequence(
            header.get("first_sequence"),
            field_name="first_sequence",
        )
        last_sequence = _validate_optional_sequence(
            header.get("last_sequence"),
            field_name="last_sequence",
        )
        first_hash = _validate_optional_hash(
            header.get("first_hash"),
            field_name="first_hash",
        )
        last_hash = _validate_optional_hash(
            header.get("last_hash"),
            field_name="last_hash",
        )
        exported_at = _validate_optional_time(
            header.get("exported_at"),
            field_name="exported_at",
        )
        event_count = _validate_optional_sequence(
            header.get("event_count"),
            field_name="event_count",
            allow_none=False,
        )
    except AuditExportError as exc:
        raise AuditImportError(exc.message, details=dict(exc.details)) from exc
    if anchor_hash is None:
        raise AuditImportError("Audit export header is missing anchor_hash")
    assert anchor_sequence is not None
    if anchor_sequence == 0 and anchor_hash != GENESIS_HASH:
        raise AuditImportError("anchor_hash must be GENESIS_HASH when anchor_sequence is 0")
    if exported_at is None:
        raise AuditImportError("Audit export header is missing exported_at")
    assert event_count is not None
    return {
        "format": JSONL_FORMAT,
        "version": JSONL_VERSION,
        "exported_at": exported_at,
        "anchor_hash": anchor_hash,
        "anchor_sequence": anchor_sequence,
        "first_sequence": first_sequence,
        "last_sequence": last_sequence,
        "first_hash": first_hash,
        "last_hash": last_hash,
        "event_count": event_count,
    }


def validate_export_header(stream: Iterable[str | bytes]) -> dict[str, Any]:
    """Read and validate a JSONL export header in one call."""

    return validate_header(read_header(stream))


def read_jsonl(
    stream: Iterable[str | bytes],
) -> tuple[dict[str, Any], list[AuditEvent], dict[str, Any]]:
    """Read, parse, and automatically verify a complete JSONL export.

    The returned tuple is ``(metadata, events, footer)``.  Structural and
    chain errors are reported as :class:`AuditImportError` /``AuditChainError``
    before any caller can import the events.
    """

    lines = _iter_non_empty_lines(stream)
    try:
        header_line_number, header_line = next(lines)
    except StopIteration as exc:
        raise AuditImportError("JSONL export is empty") from exc
    raw_header = _read_line_record(header_line, line_number=header_line_number)
    metadata = validate_header(raw_header)
    events: list[AuditEvent] = []
    footer: dict[str, Any] | None = None
    for line_number, line in lines:
        record = _read_line_record(line, line_number=line_number)
        record_type = record.get("record_type")
        if record_type == EVENT_RECORD_TYPE:
            if footer is not None:
                raise AuditImportError(
                    "JSONL footer must be the final record",
                    details={"line": line_number},
                )
            events.append(_event_from_record(record, line_number=line_number))
        elif record_type == FOOTER_RECORD_TYPE:
            if footer is not None:
                raise AuditImportError(
                    "JSONL export contains more than one footer",
                    details={"line": line_number},
                )
            footer = dict(record)
        else:
            raise AuditImportError(
                f"Unknown JSONL record_type {record_type!r} at line {line_number}",
                details={"line": line_number},
            )
    if footer is None:
        raise AuditImportError("JSONL export is missing its footer")

    _validate_footer(footer, metadata)
    try:
        verify_event_chain(
            events,
            anchor_hash=metadata["anchor_hash"],
            anchor_sequence=metadata["anchor_sequence"],
        )
    except AuditChainError as exc:
        raise AuditImportError(
            f"Audit export failed chain verification: {exc.message}",
            details={"reason": exc.reason, "sequence": exc.sequence},
        ) from exc
    return metadata, events, footer


def _validate_footer(footer: Mapping[str, Any], metadata: Mapping[str, Any]) -> None:
    if footer.get("record_type") != FOOTER_RECORD_TYPE:
        raise AuditImportError("Invalid audit export footer record_type")
    event_count = _validate_optional_sequence(
        footer.get("event_count"),
        field_name="event_count",
        allow_none=False,
    )
    if event_count != metadata["event_count"]:
        raise AuditImportError(
            "Audit export footer event_count does not match header",
            details={
                "header_event_count": metadata["event_count"],
                "footer_event_count": event_count,
            },
        )
    for field_name in (
        "first_sequence",
        "last_sequence",
        "first_hash",
        "last_hash",
    ):
        if footer.get(field_name) != metadata[field_name]:
            raise AuditImportError(
                f"Audit export footer {field_name} does not match header",
                details={"field": field_name},
            )


def event_chain_digest(
    events: Sequence[AuditEvent],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Compute a stable SHA-256 digest for an event sequence and header."""

    digest = hashlib.sha256()
    if metadata is not None:
        digest.update(canonical_metadata_json(metadata).encode("utf-8"))
    for event in events:
        digest.update(serialize_event_line(event).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def canonical_metadata_json(metadata: Mapping[str, Any]) -> str:
    """Serialize export metadata deterministically for manifest hashing."""

    return _json_line(dict(metadata))


def verify_event_chain(
    events: Iterable[AuditEvent],
    *,
    anchor_hash: str = GENESIS_HASH,
    anchor_sequence: int = 0,
) -> None:
    """Verify event sequence, previous-hash links, and event content hashes."""

    chain = list(events)
    InMemoryAuditLog().verify_chain_with_anchor(
        chain,
        anchor_hash=anchor_hash,
        anchor_sequence=anchor_sequence,
    )


def _validate_manifest_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuditArchiveIntegrityError(
            f"AuditArchiveManifest.{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    return value


def _validate_manifest_hash(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise AuditArchiveIntegrityError(
            f"AuditArchiveManifest.{field_name} must be a SHA-256 hex digest",
            details={"field": field_name},
        )
    return value


def _validate_manifest_count(
    value: object,
    *,
    field_name: str,
    minimum: int = 0,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise AuditArchiveIntegrityError(
            f"AuditArchiveManifest.{field_name} must be an integer >= {minimum}",
            details={"field": field_name, "value": repr(value)},
        )
    return value


@dataclass(frozen=True, slots=True)
class AuditArchiveManifest:
    """Immutable archive manifest with an embedded JSONL segment digest."""

    archive_id: str
    created_at: datetime
    anchor_hash: str
    anchor_sequence: int
    first_sequence: int
    last_sequence: int
    first_hash: str
    last_hash: str
    head_hash: str
    head_sequence: int
    event_count: int
    jsonl_sha256: str
    jsonl_bytes: int
    jsonl: str
    format: str = ARCHIVE_FORMAT
    version: int = ARCHIVE_VERSION

    def __post_init__(self) -> None:
        if self.format != ARCHIVE_FORMAT:
            raise AuditArchiveIntegrityError(
                "Unsupported audit archive format",
                details={"field": "format"},
            )
        if self.version != ARCHIVE_VERSION:
            raise AuditArchiveIntegrityError(
                "Unsupported audit archive version",
                details={"field": "version"},
            )
        _validate_manifest_text(self.archive_id, field_name="archive_id")
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="created_at"),
        )
        _validate_manifest_hash(self.anchor_hash, field_name="anchor_hash")
        _validate_manifest_hash(self.first_hash, field_name="first_hash")
        _validate_manifest_hash(self.last_hash, field_name="last_hash")
        _validate_manifest_hash(self.head_hash, field_name="head_hash")
        _validate_manifest_hash(self.jsonl_sha256, field_name="jsonl_sha256")
        for field_name in (
            "anchor_sequence",
            "first_sequence",
            "last_sequence",
            "head_sequence",
            "jsonl_bytes",
        ):
            _validate_manifest_count(
                getattr(self, field_name),
                field_name=field_name,
            )
        _validate_manifest_count(
            self.event_count,
            field_name="event_count",
            minimum=1,
        )
        if self.first_sequence != self.anchor_sequence + 1:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest.first_sequence must immediately follow anchor_sequence",
                details={"field": "first_sequence"},
            )
        if self.last_sequence != self.first_sequence + self.event_count - 1:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest sequence range does not match event_count",
                details={"field": "last_sequence"},
            )
        if self.head_sequence != self.last_sequence or self.head_hash != self.last_hash:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest head must match its final event",
                details={"field": "head_hash"},
            )
        if not isinstance(self.jsonl, str) or not self.jsonl:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest.jsonl must be a non-empty string",
                details={"field": "jsonl"},
            )
        encoded = self.jsonl.encode("utf-8")
        if len(encoded) != self.jsonl_bytes:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest.jsonl_bytes does not match payload",
                details={"field": "jsonl_bytes"},
            )
        actual_sha = hashlib.sha256(encoded).hexdigest()
        if actual_sha != self.jsonl_sha256:
            raise AuditArchiveIntegrityError(
                "AuditArchiveManifest.jsonl_sha256 does not match payload",
                details={"field": "jsonl_sha256"},
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the manifest to JSON-compatible primitives."""

        return {
            "format": self.format,
            "version": self.version,
            "archive_id": self.archive_id,
            "created_at": format_utc(self.created_at),
            "anchor_hash": self.anchor_hash,
            "anchor_sequence": self.anchor_sequence,
            "first_sequence": self.first_sequence,
            "last_sequence": self.last_sequence,
            "first_hash": self.first_hash,
            "last_hash": self.last_hash,
            "head_hash": self.head_hash,
            "head_sequence": self.head_sequence,
            "event_count": self.event_count,
            "jsonl_sha256": self.jsonl_sha256,
            "jsonl_bytes": self.jsonl_bytes,
            "jsonl": self.jsonl,
        }

    @property
    def summary(self) -> dict[str, Any]:
        """Return manifest metadata without the embedded JSONL payload."""

        payload = self.to_dict()
        payload.pop("jsonl")
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditArchiveManifest:
        """Deserialize and strictly validate an archive manifest."""

        if not isinstance(data, Mapping):
            raise AuditArchiveIntegrityError("Audit archive manifest must be a mapping")
        required = {
            "format",
            "version",
            "archive_id",
            "created_at",
            "anchor_hash",
            "anchor_sequence",
            "first_sequence",
            "last_sequence",
            "first_hash",
            "last_hash",
            "head_hash",
            "head_sequence",
            "event_count",
            "jsonl_sha256",
            "jsonl_bytes",
            "jsonl",
        }
        missing = sorted(required - set(data))
        if missing:
            raise AuditArchiveIntegrityError(
                f"Audit archive manifest is missing field {missing[0]!r}",
                details={"field": missing[0]},
            )
        created_at = _validate_optional_time(
            data["created_at"],
            field_name="created_at",
        )
        assert created_at is not None
        try:
            return cls(
                format=data["format"],
                version=data["version"],
                archive_id=data["archive_id"],
                created_at=created_at,
                anchor_hash=data["anchor_hash"],
                anchor_sequence=data["anchor_sequence"],
                first_sequence=data["first_sequence"],
                last_sequence=data["last_sequence"],
                first_hash=data["first_hash"],
                last_hash=data["last_hash"],
                head_hash=data["head_hash"],
                head_sequence=data["head_sequence"],
                event_count=data["event_count"],
                jsonl_sha256=data["jsonl_sha256"],
                jsonl_bytes=data["jsonl_bytes"],
                jsonl=data["jsonl"],
            )
        except AuditArchiveIntegrityError:
            raise
        except Exception as exc:
            raise AuditArchiveIntegrityError(
                "Audit archive manifest contains an invalid value",
                details={"error_type": type(exc).__name__},
            ) from exc


@runtime_checkable
class AuditArchiveStore(Protocol):
    """Port for immutable archive manifests and segments."""

    def write(self, manifest: AuditArchiveManifest) -> AuditArchiveManifest:
        """Persist a manifest idempotently and return the stored snapshot."""

    def get(self, archive_id: str) -> AuditArchiveManifest | None:
        """Return one archive manifest or ``None`` when absent."""

    def list(self) -> tuple[AuditArchiveManifest, ...]:
        """Return all archive manifests ordered by chain position."""


class InMemoryAuditArchiveStore:
    """Thread-safe, immutable in-memory archive store for tests and local use."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._archives: dict[str, AuditArchiveManifest] = {}

    @staticmethod
    def _clone(manifest: AuditArchiveManifest) -> AuditArchiveManifest:
        return AuditArchiveManifest.from_dict(manifest.to_dict())

    def write(self, manifest: AuditArchiveManifest) -> AuditArchiveManifest:
        if not isinstance(manifest, AuditArchiveManifest):
            raise AuditArchiveError("manifest must be an AuditArchiveManifest")
        validated = self._clone(manifest)
        with self._lock:
            existing = self._archives.get(validated.archive_id)
            if existing is not None:
                if (
                    existing.anchor_hash == validated.anchor_hash
                    and existing.anchor_sequence == validated.anchor_sequence
                    and existing.first_sequence == validated.first_sequence
                    and existing.last_sequence == validated.last_sequence
                    and existing.first_hash == validated.first_hash
                    and existing.last_hash == validated.last_hash
                    and existing.event_count == validated.event_count
                ):
                    return self._clone(existing)
                raise AuditArchiveIntegrityError(
                    "An archive with this id already exists with different chain data",
                    details={"archive_id": validated.archive_id},
                )
            self._archives[validated.archive_id] = validated
            return self._clone(validated)

    def get(self, archive_id: str) -> AuditArchiveManifest | None:
        if not isinstance(archive_id, str) or not archive_id.strip():
            raise AuditArchiveError(
                "archive_id must be a non-empty string",
                details={"field": "archive_id"},
            )
        with self._lock:
            manifest = self._archives.get(archive_id)
            return None if manifest is None else self._clone(manifest)

    def list(self) -> tuple[AuditArchiveManifest, ...]:
        with self._lock:
            manifests = sorted(
                self._archives.values(),
                key=lambda item: (item.first_sequence, item.archive_id),
            )
            return tuple(self._clone(item) for item in manifests)

    def __len__(self) -> int:
        with self._lock:
            return len(self._archives)


__all__ = [
    "ARCHIVE_FORMAT",
    "ARCHIVE_VERSION",
    "EVENT_RECORD_TYPE",
    "FOOTER_RECORD_TYPE",
    "HEADER_RECORD_TYPE",
    "JSONL_FORMAT",
    "JSONL_VERSION",
    "AuditArchiveManifest",
    "AuditArchiveStore",
    "InMemoryAuditArchiveStore",
    "canonical_metadata_json",
    "event_chain_digest",
    "read_header",
    "read_jsonl",
    "serialize_event_line",
    "validate_export_header",
    "validate_header",
    "verify_event_chain",
    "write_jsonl",
]

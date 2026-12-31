"""Document store protocol and dependency-free in-memory implementation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Generic, Protocol, TypeVar, runtime_checkable

from ..editor import EditorDocument
from .errors import Conflict, NotFound, ValidationError, version_conflict

ItemT = TypeVar("ItemT")


@dataclass(frozen=True, slots=True)
class Page(Generic[ItemT]):
    """One page of store results with pagination metadata."""

    items: tuple[ItemT, ...]
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total

    def to_dict(self, serializer: Any | None = None) -> dict[str, Any]:
        def serialize(item: ItemT) -> Any:
            if serializer is not None:
                return serializer(item)
            method = getattr(item, "to_dict", None)
            return method() if callable(method) else item

        return {
            "items": [serialize(item) for item in self.items],
            "total": self.total,
            "limit": self.limit,
            "offset": self.offset,
            "has_more": self.has_more,
        }


@dataclass(frozen=True, slots=True)
class DocumentSnapshot:
    """Immutable historical version of one document."""

    version: int
    document: EditorDocument
    saved_at: datetime
    action: str = "update"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "action": self.action,
            "saved_at": self.saved_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "document": self.document.to_dict(),
        }


@runtime_checkable
class EditorDocumentStore(Protocol):
    """Persistence boundary used by :class:`EditorService`."""

    def create(self, document: EditorDocument) -> EditorDocument: ...

    def get(
        self,
        document_id: str,
        *,
        include_deleted: bool = False,
    ) -> EditorDocument | None: ...

    def update(
        self,
        document: EditorDocument,
        *,
        expected_version: int | None = None,
        action: str = "update",
    ) -> EditorDocument: ...

    def delete(
        self,
        document_id: str,
        *,
        expected_version: int | None = None,
    ) -> EditorDocument: ...

    def restore(
        self,
        document_id: str,
        *,
        expected_version: int | None = None,
    ) -> EditorDocument: ...

    def list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        search: str | None = None,
        include_deleted: bool = False,
    ) -> Page[EditorDocument]: ...

    def snapshots(self, document_id: str) -> tuple[DocumentSnapshot, ...]: ...

    def rollback(
        self,
        document_id: str,
        *,
        version: int | None = None,
        expected_version: int | None = None,
    ) -> EditorDocument: ...


@dataclass(slots=True)
class _Record:
    document: EditorDocument
    deleted: bool = False
    deleted_at: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _positive_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError(
            f"{field} must be a positive integer",
            details={"field": field, "value": repr(value)},
        )
    return value


def _non_negative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(
            f"{field} must be a non-negative integer",
            details={"field": field, "value": repr(value)},
        )
    return value


class InMemoryEditorStore:
    """Thread-safe in-memory editor store with soft deletion and snapshots."""

    def __init__(self, *, history_limit: int = 20) -> None:
        self._history_limit = _positive_int(history_limit, field="history_limit")
        self._lock = RLock()
        self._records: dict[str, _Record] = {}
        self._snapshots: dict[str, list[DocumentSnapshot]] = {}

    @property
    def history_limit(self) -> int:
        return self._history_limit

    @staticmethod
    def _require_document(document: object) -> EditorDocument:
        if not isinstance(document, EditorDocument):
            raise TypeError("document must be an EditorDocument")
        return document

    @staticmethod
    def _next_version(document: EditorDocument, current: EditorDocument) -> EditorDocument:
        version = current.version + 1
        if document.version > current.version:
            version = document.version
        updated = document.updated if isinstance(document.updated, datetime) else _utc_now()
        current_updated = current.updated if isinstance(current.updated, datetime) else _utc_now()
        if updated < current_updated:
            updated = current_updated
        return replace(document, version=version, updated=updated)

    def _add_snapshot(self, document: EditorDocument, action: str) -> None:
        history = self._snapshots.setdefault(document.id, [])
        history.append(
            DocumentSnapshot(
                version=document.version,
                document=document,
                saved_at=_utc_now(),
                action=action,
            )
        )
        overflow = len(history) - self._history_limit
        if overflow > 0:
            del history[:overflow]

    def create(self, document: EditorDocument) -> EditorDocument:
        document = self._require_document(document)
        with self._lock:
            if document.id in self._records:
                raise Conflict(
                    f"Editor document {document.id!r} already exists",
                    code="DOCUMENT_ALREADY_EXISTS",
                    details={"resource": "editor_document", "id": document.id},
                )
            self._records[document.id] = _Record(document=document)
            self._snapshots[document.id] = []
            self._add_snapshot(document, "create")
            return document

    def get(
        self,
        document_id: str,
        *,
        include_deleted: bool = False,
    ) -> EditorDocument | None:
        with self._lock:
            record = self._records.get(document_id)
            if record is None:
                return None
            if record.deleted and not include_deleted:
                return None
            return record.document

    def exists(self, document_id: str, *, include_deleted: bool = True) -> bool:
        with self._lock:
            record = self._records.get(document_id)
            return record is not None and (include_deleted or not record.deleted)

    def _active_record(
        self,
        document_id: str,
        *,
        include_deleted: bool = False,
    ) -> _Record:
        record = self._records.get(document_id)
        if record is None or (record.deleted and not include_deleted):
            raise NotFound(document_id)
        return record

    def _check_version(self, document: EditorDocument, expected_version: int | None) -> None:
        if expected_version is None:
            return
        expected = _non_negative_int(expected_version, field="expected_version")
        if document.version != expected:
            raise version_conflict(document.id, expected, document.version)

    def update(
        self,
        document: EditorDocument,
        *,
        expected_version: int | None = None,
        action: str = "update",
    ) -> EditorDocument:
        document = self._require_document(document)
        if not isinstance(action, str) or not action.strip():
            raise ValidationError("action must be a non-empty string")
        with self._lock:
            record = self._active_record(document.id)
            current = record.document
            self._check_version(current, expected_version)
            saved = self._next_version(document, current)
            record.document = saved
            self._add_snapshot(saved, action)
            return saved

    save = update

    def delete(
        self,
        document_id: str,
        *,
        expected_version: int | None = None,
    ) -> EditorDocument:
        with self._lock:
            record = self._active_record(document_id)
            current = record.document
            self._check_version(current, expected_version)
            deleted = replace(current, version=current.version + 1, updated=_utc_now())
            record.document = deleted
            record.deleted = True
            record.deleted_at = _utc_now()
            return deleted

    def restore(
        self,
        document_id: str,
        *,
        expected_version: int | None = None,
    ) -> EditorDocument:
        with self._lock:
            record = self._active_record(document_id, include_deleted=True)
            current = record.document
            self._check_version(current, expected_version)
            if not record.deleted:
                raise Conflict(
                    f"Editor document {document_id!r} is not deleted",
                    code="DOCUMENT_NOT_DELETED",
                    details={"resource": "editor_document", "id": document_id},
                )
            restored = replace(current, version=current.version + 1, updated=_utc_now())
            record.document = restored
            record.deleted = False
            record.deleted_at = None
            return restored

    def list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        search: str | None = None,
        include_deleted: bool = False,
    ) -> Page[EditorDocument]:
        normalized_limit = _positive_int(limit, field="limit")
        if normalized_limit > 500:
            raise ValidationError("limit must be at most 500", details={"field": "limit"})
        normalized_offset = _non_negative_int(offset, field="offset")
        if search is not None and not isinstance(search, str):
            raise ValidationError("search must be a string", details={"field": "search"})
        needle = (search or "").strip().casefold()
        with self._lock:
            records = [
                record
                for record in self._records.values()
                if include_deleted or not record.deleted
            ]
            if needle:
                records = [
                    record
                    for record in records
                    if needle in record.document.name.casefold()
                ]
            records.sort(key=lambda record: (record.document.name.casefold(), record.document.id))
            total = len(records)
            items = tuple(record.document for record in records[offset : offset + normalized_limit])
        return Page(items=items, total=total, limit=normalized_limit, offset=normalized_offset)

    def snapshots(self, document_id: str) -> tuple[DocumentSnapshot, ...]:
        with self._lock:
            if document_id not in self._records:
                raise NotFound(document_id)
            return tuple(self._snapshots.get(document_id, ()))

    def rollback(
        self,
        document_id: str,
        *,
        version: int | None = None,
        expected_version: int | None = None,
    ) -> EditorDocument:
        with self._lock:
            record = self._active_record(document_id)
            current = record.document
            self._check_version(current, expected_version)
            history = self._snapshots.get(document_id, [])
            if not history:
                raise Conflict(
                    f"Editor document {document_id!r} has no snapshots",
                    code="NO_SNAPSHOTS",
                    details={"resource": "editor_document", "id": document_id},
                )
            if version is None:
                candidates = [snap for snap in history if snap.version < current.version]
                if not candidates:
                    raise Conflict(
                        f"Editor document {document_id!r} has no earlier snapshot",
                        code="NO_PREVIOUS_VERSION",
                        details={"resource": "editor_document", "id": document_id},
                    )
                target = candidates[-1]
            else:
                target_version = _positive_int(version, field="version")
                matches = [snap for snap in history if snap.version == target_version]
                if not matches:
                    raise NotFound(document_id, message=(
                        f"Snapshot version {target_version} was not found for document {document_id!r}"
                    ))
                target = matches[-1]
            rolled_back = replace(
                target.document,
                id=document_id,
                version=current.version + 1,
                created=current.created,
                updated=_utc_now(),
            )
            record.document = rolled_back
            self._add_snapshot(rolled_back, f"rollback:{target.version}")
            return rolled_back


__all__ = [
    "DocumentSnapshot",
    "EditorDocumentStore",
    "InMemoryEditorStore",
    "Page",
]

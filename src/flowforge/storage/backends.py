"""Storage backend protocol plus in-memory and local-disk implementations."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Protocol, runtime_checkable

from .errors import (
    InvalidStorageKeyError,
    StorageObjectNotFoundError,
    StorageSerializationError,
    StorageValidationError,
)
from .models import (
    KEY_PREFIX,
    ObjectMetadata,
    StorageClass,
    StorageKey,
    freeze_metadata,
    normalize_utc,
    sha256_hex,
    utc_now,
    validate_content_type,
)

DEFAULT_CONTENT_TYPE = "application/octet-stream"
_META_DIR = ".flowforge-meta"


@runtime_checkable
class StorageBackend(Protocol):
    """Low-level byte object store addressed by :class:`StorageKey`."""

    def put(
        self,
        key: StorageKey,
        data: bytes,
        *,
        content_type: str = DEFAULT_CONTENT_TYPE,
        custom_metadata: Mapping[str, str] | None = None,
        storage_class: StorageClass = StorageClass.STANDARD,
        now: datetime | None = None,
    ) -> ObjectMetadata: ...

    def get(self, key: StorageKey) -> bytes: ...

    def head(self, key: StorageKey) -> ObjectMetadata: ...

    def delete(self, key: StorageKey) -> bool: ...

    def exists(self, key: StorageKey) -> bool: ...

    def list(
        self,
        *,
        tenant: str | None = None,
        prefix: str = "",
    ) -> list[ObjectMetadata]: ...


def _validate_put_args(
    key: object,
    data: object,
    content_type: object,
    now: datetime | None,
) -> tuple[StorageKey, bytes, str, datetime]:
    if not isinstance(key, StorageKey):
        raise StorageValidationError("key must be a StorageKey")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise StorageValidationError(
            "data must be bytes-like",
            details={"value_type": type(data).__name__},
        )
    payload = bytes(data)
    validated_type = validate_content_type(content_type)
    timestamp = utc_now() if now is None else normalize_utc(now, field_name="now")
    return key, payload, validated_type, timestamp


def _normalize_storage_class(value: object) -> StorageClass:
    if isinstance(value, StorageClass):
        return value
    if isinstance(value, str):
        try:
            return StorageClass(value)
        except ValueError as exc:
            raise StorageValidationError(
                "storage_class must be STANDARD or ARCHIVE",
                details={"storage_class": value},
            ) from exc
    raise StorageValidationError("storage_class must be a StorageClass")


def _build_metadata(
    previous: ObjectMetadata | None,
    *,
    key: StorageKey,
    payload: bytes,
    content_type: str,
    custom_metadata: Mapping[str, str] | None,
    storage_class: StorageClass,
    now: datetime,
) -> ObjectMetadata:
    created_at = previous.created_at if previous is not None else now
    updated_at = now if previous is not None else created_at
    if updated_at < created_at:
        updated_at = created_at
    return ObjectMetadata(
        key=key,
        size=len(payload),
        content_type=content_type,
        etag=sha256_hex(payload),
        created_at=created_at,
        updated_at=updated_at,
        custom_metadata=freeze_metadata(custom_metadata),
        storage_class=storage_class,
    )


def _metadata_matches_prefix(
    metadata: ObjectMetadata, *, tenant: str | None, prefix: str
) -> bool:
    if tenant is not None and metadata.key.tenant != tenant:
        return False
    if not prefix:
        return True
    return metadata.key.key.startswith(prefix)


class InMemoryBackend:
    """Thread-safe in-memory backend with copy-on-read isolation."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._objects: dict[str, tuple[bytes, ObjectMetadata]] = {}

    def put(
        self,
        key: StorageKey,
        data: bytes,
        *,
        content_type: str = DEFAULT_CONTENT_TYPE,
        custom_metadata: Mapping[str, str] | None = None,
        storage_class: StorageClass = StorageClass.STANDARD,
        now: datetime | None = None,
    ) -> ObjectMetadata:
        key, payload, validated_type, timestamp = _validate_put_args(
            key, data, content_type, now
        )
        storage_class = _normalize_storage_class(storage_class)
        with self._lock:
            existing = self._objects.get(key.key)
            metadata = _build_metadata(
                existing[1] if existing is not None else None,
                key=key,
                payload=payload,
                content_type=validated_type,
                custom_metadata=custom_metadata,
                storage_class=storage_class,
                now=timestamp,
            )
            self._objects[key.key] = (bytes(payload), metadata)
            return metadata

    def get(self, key: StorageKey) -> bytes:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        with self._lock:
            stored = self._objects.get(key.key)
            if stored is None:
                raise StorageObjectNotFoundError(key.key)
            return bytes(stored[0])

    def head(self, key: StorageKey) -> ObjectMetadata:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        with self._lock:
            stored = self._objects.get(key.key)
            if stored is None:
                raise StorageObjectNotFoundError(key.key)
            return replace(stored[1], custom_metadata=dict(stored[1].custom_metadata))

    def delete(self, key: StorageKey) -> bool:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        with self._lock:
            return self._objects.pop(key.key, None) is not None

    def exists(self, key: StorageKey) -> bool:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        with self._lock:
            return key.key in self._objects

    def list(
        self,
        *,
        tenant: str | None = None,
        prefix: str = "",
    ) -> list[ObjectMetadata]:
        if not isinstance(prefix, str):
            raise StorageValidationError("prefix must be a string")
        with self._lock:
            selected = [
                metadata
                for _, metadata in self._objects.values()
                if _metadata_matches_prefix(metadata, tenant=tenant, prefix=prefix)
            ]
        return sorted(selected, key=lambda item: item.key.key)

    def object_count(self) -> int:
        """Return the number of stored objects."""

        with self._lock:
            return len(self._objects)

    def clear(self) -> None:
        """Remove all stored objects."""

        with self._lock:
            self._objects.clear()


class LocalDiskBackend:
    """Filesystem backend with atomic writes and root-confined paths."""

    def __init__(self, root: str | os.PathLike[str], *, fsync: bool = False) -> None:
        if not isinstance(root, (str, os.PathLike)):
            raise StorageValidationError("root must be a path")
        self._root = Path(root).expanduser().resolve()
        if self._root.exists() and not self._root.is_dir():
            raise StorageValidationError(
                "root must be a directory", details={"root": str(self._root)}
            )
        self._root.mkdir(parents=True, exist_ok=True)
        self._dependencies_lock = RLock()
        self._fsync = bool(fsync)

    @property
    def root(self) -> Path:
        """Return the resolved root directory."""

        return self._root

    @property
    def fsync(self) -> bool:
        """Return whether writes fsync file data before replacement."""

        return self._fsync

    def resolve_path(self, raw_key: str) -> Path:
        """Resolve a raw key to a path guaranteed to stay within the root."""

        key = StorageKey.parse(raw_key)
        return self._safe_target(key, relative=key.path)

    def _safe_target(self, key: StorageKey, *, relative: str) -> Path:
        try:
            key = StorageKey.parse(key.key) if isinstance(key, StorageKey) else key
        except InvalidStorageKeyError:
            raise
        candidate = (self._root / KEY_PREFIX / key.tenant / relative).resolve()
        root = self._root.resolve()
        if candidate != root and not candidate.is_relative_to(root):
            raise InvalidStorageKeyError(
                key.key, reason="resolved path escapes storage root"
            )
        if candidate == root or candidate.is_relative_to(self._meta_root()):
            raise InvalidStorageKeyError(
                key.key, reason="path targets reserved storage location"
            )
        return candidate

    def _object_path(self, key: StorageKey) -> Path:
        return self._safe_target(key, relative=key.path)

    def _meta_root(self) -> Path:
        return self._root / _META_DIR

    def _meta_path(self, key: StorageKey) -> Path:
        candidate = (self._meta_root() / key.key).resolve()
        root = self._root.resolve()
        if not candidate.is_relative_to(root):
            raise InvalidStorageKeyError(
                key.key, reason="metadata path escapes storage root"
            )
        return candidate

    def _write_atomic(self, target: Path, payload: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".ff-tmp-", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                if self._fsync:
                    os.fsync(handle.fileno())
            os.replace(temp_name, target)
            if self._fsync:
                self._fsync_dir(target.parent)
        except BaseException:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _serialize_metadata(self, metadata: ObjectMetadata) -> bytes:
        return json.dumps(
            metadata.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def _read_metadata(self, key: StorageKey, path: Path) -> ObjectMetadata:
        meta_path = self._meta_path(key)
        if meta_path.exists():
            try:
                payload = json.loads(meta_path.read_text(encoding="utf-8"))
                return ObjectMetadata.from_dict(payload)
            except (OSError, ValueError, StorageSerializationError) as exc:
                raise StorageSerializationError(
                    f"Corrupt metadata for {key.key!r}",
                    details={"key": key.key},
                ) from exc
        stat = path.stat()
        raw = path.read_bytes()
        timestamp = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        return ObjectMetadata(
            key=key,
            size=len(raw),
            content_type=DEFAULT_CONTENT_TYPE,
            etag=sha256_hex(raw),
            created_at=timestamp,
            updated_at=timestamp,
        )

    def put(
        self,
        key: StorageKey,
        data: bytes,
        *,
        content_type: str = DEFAULT_CONTENT_TYPE,
        custom_metadata: Mapping[str, str] | None = None,
        storage_class: StorageClass = StorageClass.STANDARD,
        now: datetime | None = None,
    ) -> ObjectMetadata:
        key, payload, validated_type, timestamp = _validate_put_args(
            key, data, content_type, now
        )
        storage_class = _normalize_storage_class(storage_class)
        path = self._object_path(key)
        previous: ObjectMetadata | None = None
        if path.exists():
            try:
                previous = self._read_metadata(key, path)
            except StorageSerializationError:
                previous = None
        metadata = _build_metadata(
            previous,
            key=key,
            payload=payload,
            content_type=validated_type,
            custom_metadata=custom_metadata,
            storage_class=storage_class,
            now=timestamp,
        )
        with self._dependencies_lock:
            self._write_atomic(path, payload)
            self._write_atomic(self._meta_path(key), self._serialize_metadata(metadata))
        return metadata

    def get(self, key: StorageKey) -> bytes:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        path = self._object_path(key)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise StorageObjectNotFoundError(key.key) from exc
        except IsADirectoryError as exc:
            raise StorageObjectNotFoundError(key.key) from exc

    def head(self, key: StorageKey) -> ObjectMetadata:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        path = self._object_path(key)
        if not path.is_file():
            raise StorageObjectNotFoundError(key.key)
        try:
            return self._read_metadata(key, path)
        except FileNotFoundError as exc:
            raise StorageObjectNotFoundError(key.key) from exc

    def delete(self, key: StorageKey) -> bool:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        path = self._object_path(key)
        meta_path = self._meta_path(key)
        removed = False
        with self._dependencies_lock:
            try:
                path.unlink()
                removed = True
            except FileNotFoundError:
                removed = False
            try:
                meta_path.unlink()
            except FileNotFoundError:
                pass
            self._prune_empty_directories(path.parent)
        return removed

    def _prune_empty_directories(self, start: Path) -> None:
        tenant_root = self._root / KEY_PREFIX
        current = start
        while current != tenant_root and current.is_relative_to(tenant_root):
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    def exists(self, key: StorageKey) -> bool:
        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        return self._object_path(key).is_file()

    def list(
        self,
        *,
        tenant: str | None = None,
        prefix: str = "",
    ) -> list[ObjectMetadata]:
        if not isinstance(prefix, str):
            raise StorageValidationError("prefix must be a string")
        base = self._root / KEY_PREFIX
        if tenant is not None:
            key = StorageKey.parse(f"{KEY_PREFIX}/{tenant}/placeholder")
            base = base / key.tenant
        if not base.is_dir():
            return []
        selected: list[ObjectMetadata] = []
        for key in self._walk_keys(base):
            metadata = self._read_metadata(key, self._object_path(key))
            if _metadata_matches_prefix(metadata, tenant=tenant, prefix=prefix):
                selected.append(metadata)
        return sorted(selected, key=lambda item: item.key.key)

    def _walk_keys(self, base: Path) -> Iterable[StorageKey]:
        for current_root, dirnames, filenames in os.walk(base):
            dirnames.sort()
            filenames.sort()
            root_path = Path(current_root)
            for filename in filenames:
                if filename.startswith(".ff-tmp-"):
                    continue
                candidate = root_path / filename
                if not candidate.is_file():
                    continue
                relative = candidate.relative_to(self._root).as_posix()
                try:
                    yield StorageKey.parse(relative)
                except InvalidStorageKeyError:
                    continue


def backend_usage(backend: StorageBackend, *, tenant: str) -> tuple[int, int]:
    """Return ``(object_count, total_bytes)`` for a tenant."""

    items = backend.list(tenant=tenant)
    return len(items), sum(item.size for item in items)


def remove_tree(path: str | os.PathLike[str]) -> None:
    """Remove a temporary directory tree if it exists."""

    shutil.rmtree(path, ignore_errors=True)


__all__ = [
    "DEFAULT_CONTENT_TYPE",
    "InMemoryBackend",
    "LocalDiskBackend",
    "StorageBackend",
    "backend_usage",
    "remove_tree",
]

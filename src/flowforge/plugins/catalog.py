"""Local plugin catalog indexing, search, and package integrity checks."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from threading import RLock
from typing import Any, Final, cast, overload

from .adapter import SDK_API_VERSION
from .errors import (
    PluginConflictError,
    PluginError,
    PluginNotFoundError,
)
from .manifest import PluginManifest, _parse_semver, _semver_key

SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")

_ENTRY_REQUIRED_FIELDS: Final[tuple[str, ...]] = (
    "manifest",
    "source",
    "sha256",
)
_ENTRY_SIZE_FIELDS: Final[tuple[str, ...]] = ("size_bytes", "size", "file_size")
_ENTRY_FIELDS: Final[frozenset[str]] = frozenset(
    (*_ENTRY_REQUIRED_FIELDS, *_ENTRY_SIZE_FIELDS, "published_at", "tags")
)
_CATALOG_FIELDS: Final[frozenset[str]] = frozenset({"entries"})


class CatalogSortField(StrEnum):
    """Supported fields for deterministic catalog search ordering."""

    NAME = "name"
    VERSION = "version"
    PUBLISHED_AT = "published_at"


CATALOG_SORT_FIELDS: Final[frozenset[str]] = frozenset(
    field.value for field in CatalogSortField
)


class PluginCatalogError(PluginError, ValueError):
    """Raised when catalog entries, queries, or payloads fail validation."""

    code = "PLUGIN_CATALOG_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            merged["field"] = field
        if reason is not None:
            merged["reason"] = reason
        super().__init__(message, details=merged)


class PluginCatalogConflictError(PluginConflictError):
    """Raised when a catalog entry with the same name and version exists."""

    code = "PLUGIN_CATALOG_CONFLICT"

    def __init__(self, name: str, version: str) -> None:
        self.name = name
        self.version = version
        PluginError.__init__(
            self,
            f"Plugin {name!r} version {version!r} is already present in the catalog",
            details={
                "name": name,
                "version": version,
                "reason": "duplicate_version",
            },
        )


class PluginChecksumError(PluginCatalogError):
    """Raised when downloaded plugin bytes do not match the entry checksum."""

    code = "PLUGIN_CHECKSUM_ERROR"

    def __init__(
        self,
        name: str,
        version: str,
        expected_sha256: str,
        *,
        reason: str = "checksum_mismatch",
    ) -> None:
        self.name = name
        self.version = version
        self.expected_sha256 = expected_sha256
        super().__init__(
            f"Checksum verification failed for plugin {name!r} version {version!r}",
            field="sha256",
            reason=reason,
            details={
                "name": name,
                "version": version,
                "expected_sha256": expected_sha256,
            },
        )


PluginChecksumMismatchError = PluginChecksumError


def _detail_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _ensure_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise PluginCatalogError(
            f"Catalog entry {field_name} must be a datetime or ISO-8601 string",
            field=field_name,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coerce_published_at(
    value: object,
    *,
    allow_datetime: bool,
) -> datetime | None:
    if value is None:
        return None
    if allow_datetime and isinstance(value, datetime):
        return _ensure_utc(value, field_name="published_at")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise PluginCatalogError(
                "Catalog entry published_at must be a non-empty ISO-8601 timestamp",
                field="published_at",
                reason="invalid_timestamp",
                details={"value": value},
            )
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PluginCatalogError(
                "Catalog entry published_at must be an ISO-8601 timestamp",
                field="published_at",
                reason="invalid_timestamp",
                details={"value": value},
            ) from exc
        return _ensure_utc(parsed, field_name="published_at")
    raise PluginCatalogError(
        "Catalog entry published_at must be a datetime, ISO-8601 string, or None",
        field="published_at",
        reason="invalid_type",
        details={"value_type": type(value).__name__},
    )


def _format_published_at(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _ensure_utc(value, field_name="published_at").isoformat(
        timespec="microseconds"
    )


def _validate_size(value: object, *, field_name: str = "size_bytes") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PluginCatalogError(
            "Catalog entry file size must be a non-negative integer",
            field=field_name,
            reason="invalid_size",
            details={
                "value_type": type(value).__name__,
                "value": value if isinstance(value, int) else _detail_value(value),
            },
        )
    return value


def _normalize_sha256(value: object) -> str:
    if not isinstance(value, str) or SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise PluginCatalogError(
            "Catalog entry sha256 must be a 64-character hexadecimal digest",
            field="sha256",
            reason="invalid_sha256",
            details={
                "value_type": type(value).__name__,
                "pattern": SHA256_HEX_PATTERN.pattern,
            },
        )
    return value.lower()


def _normalize_tags(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise PluginCatalogError(
            "Catalog entry tags must be a collection of strings",
            field="tags",
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise PluginCatalogError(
            "Catalog entry tags must be a collection of strings",
            field="tags",
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        ) from exc
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise PluginCatalogError(
                "Catalog entry tags must contain strings only",
                field="tags",
                reason="invalid_tag",
                details={"value_type": type(item).__name__},
            )
        tag = item.strip().casefold()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
    return tuple(normalized)


def _version_sort_key(
    version: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    return _semver_key(_parse_semver(version, field_name="version"))


def _version_sorted_descending(entry: CatalogEntry) -> tuple[
    tuple[int, int, int, int, tuple[tuple[int, int | str], ...]],
    str,
]:
    return (_version_sort_key(entry.manifest.version), entry.manifest.name)


def _normalize_sort_field(value: object) -> CatalogSortField:
    if isinstance(value, CatalogSortField):
        return value
    if isinstance(value, str):
        try:
            return CatalogSortField(value.strip().lower())
        except ValueError:
            pass
    raise PluginCatalogError(
        "sort_by must be one of: name, version, published_at",
        field="sort_by",
        reason="invalid_sort_by",
        details={
            "value": _detail_value(value),
            "allowed": sorted(CATALOG_SORT_FIELDS),
        },
    )


def _validate_limit_offset(limit: object, offset: object) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise PluginCatalogError(
            "limit must be a positive integer",
            field="limit",
            reason="invalid_limit",
            details={
                "value": limit if isinstance(limit, int) else _detail_value(limit),
            },
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise PluginCatalogError(
            "offset must be a non-negative integer",
            field="offset",
            reason="invalid_offset",
            details={
                "value": offset if isinstance(offset, int) else _detail_value(offset),
            },
        )
    return limit, offset


@dataclass(frozen=True, slots=True, init=False)
class CatalogEntry:
    """Immutable metadata for one downloadable plugin artifact.

    Args:
        manifest: Validated plugin manifest describing the artifact.
        source: Non-empty download URL, path, or registry source identifier.
        sha256: 64-character hexadecimal SHA-256 checksum of the artifact.
        size_bytes: Non-negative artifact size in bytes. ``size`` and
            ``file_size`` are accepted as keyword aliases.
        published_at: Optional publication timestamp, normalized to UTC.
        tags: Optional iterable of tags, normalized to lowercase and deduplicated.
    """

    manifest: PluginManifest
    source: str
    sha256: str
    size_bytes: int
    published_at: datetime | None = None
    tags: tuple[str, ...] = ()

    def __init__(
        self,
        manifest: PluginManifest,
        source: str,
        sha256: str,
        size_bytes: int | None = None,
        published_at: datetime | str | None = None,
        tags: Iterable[str] | None = None,
        *,
        size: int | None = None,
        file_size: int | None = None,
    ) -> None:
        if not isinstance(manifest, PluginManifest):
            raise PluginCatalogError(
                "Catalog entry manifest must be a PluginManifest",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(manifest).__name__},
            )
        if not isinstance(source, str) or not source.strip():
            raise PluginCatalogError(
                "Catalog entry source must be a non-empty string",
                field="source",
                reason="invalid_source",
                details={
                    "value_type": type(source).__name__,
                    "value": _detail_value(source),
                },
            )
        normalized_sha256 = _normalize_sha256(sha256)
        provided_sizes = [
            ("size_bytes", size_bytes),
            ("size", size),
            ("file_size", file_size),
        ]
        present_sizes = [(name, value) for name, value in provided_sizes if value is not None]
        if not present_sizes:
            raise PluginCatalogError(
                "Catalog entry requires a non-negative file size",
                field="size_bytes",
                reason="missing",
                details={"required_field": "size_bytes"},
            )
        if len(present_sizes) > 1:
            raise PluginCatalogError(
                "Catalog entry file size must be provided once",
                field=present_sizes[1][0],
                reason="duplicate_field",
                details={"fields": [name for name, _ in present_sizes]},
            )
        size_field, raw_size = present_sizes[0]
        normalized_size = _validate_size(raw_size, field_name=size_field)
        normalized_published_at = _coerce_published_at(
            published_at,
            allow_datetime=True,
        )
        normalized_tags = _normalize_tags(tags)
        object.__setattr__(self, "manifest", manifest)
        object.__setattr__(self, "source", source.strip())
        object.__setattr__(self, "sha256", normalized_sha256)
        object.__setattr__(self, "size_bytes", normalized_size)
        object.__setattr__(self, "published_at", normalized_published_at)
        object.__setattr__(self, "tags", normalized_tags)

    @property
    def name(self) -> str:
        """Return the plugin name from the manifest."""

        return self.manifest.name

    @property
    def version(self) -> str:
        """Return the plugin version from the manifest."""

        return self.manifest.version

    @property
    def size(self) -> int:
        """Alias for :attr:`size_bytes`."""

        return self.size_bytes

    @property
    def file_size(self) -> int:
        """Alias for :attr:`size_bytes`."""

        return self.size_bytes

    @property
    def checksum(self) -> str:
        """Alias for :attr:`sha256`."""

        return self.sha256

    def verify_checksum(self, data: bytes | bytearray | memoryview) -> bool:
        """Verify artifact bytes against this entry and return ``True``."""

        return verify_checksum(self, data)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this catalog entry."""

        return {
            "manifest": self.manifest.to_dict(),
            "source": self.source,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "published_at": _format_published_at(self.published_at),
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CatalogEntry:
        """Build and strictly validate a catalog entry from a mapping payload."""

        if not isinstance(data, Mapping):
            raise PluginCatalogError(
                "Catalog entry payload must be a mapping",
                field="entry",
                reason="invalid_type",
                details={"value_type": type(data).__name__},
            )
        for key in data:
            if not isinstance(key, str):
                raise PluginCatalogError(
                    "Catalog entry payload contains a non-string field name",
                    field="entry",
                    reason="invalid_field_name",
                    details={"field_type": type(key).__name__},
                )
        unknown = sorted(set(data) - _ENTRY_FIELDS)
        if unknown:
            raise PluginCatalogError(
                f"Catalog entry contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
                reason="unknown_field",
                details={"unknown_fields": unknown},
            )
        for required in _ENTRY_REQUIRED_FIELDS:
            if required not in data:
                raise PluginCatalogError(
                    f"Catalog entry is missing required field {required!r}",
                    field=required,
                    reason="missing",
                    details={"missing_fields": [required]},
                )
        size_fields = [field_name for field_name in _ENTRY_SIZE_FIELDS if field_name in data]
        if not size_fields:
            raise PluginCatalogError(
                "Catalog entry is missing required field 'size_bytes'",
                field="size_bytes",
                reason="missing",
                details={"missing_fields": ["size_bytes"]},
            )
        if len(size_fields) > 1:
            raise PluginCatalogError(
                "Catalog entry file size must be provided once",
                field=size_fields[1],
                reason="duplicate_field",
                details={"fields": size_fields},
            )
        raw_manifest = data["manifest"]
        if not isinstance(raw_manifest, Mapping):
            raise PluginCatalogError(
                "Catalog entry manifest must be a mapping",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(raw_manifest).__name__},
            )
        raw_tags = data.get("tags", ())
        if not isinstance(raw_tags, (list, tuple)):
            raise PluginCatalogError(
                "Catalog entry tags must be a list of strings",
                field="tags",
                reason="invalid_type",
                details={"value_type": type(raw_tags).__name__},
            )
        return cls(
            manifest=PluginManifest.from_dict(raw_manifest),
            source=data["source"],
            sha256=data["sha256"],
            size_bytes=data[size_fields[0]],
            published_at=_coerce_published_at(
                data.get("published_at"),
                allow_datetime=False,
            ),
            tags=raw_tags,
        )


def verify_checksum(
    entry: CatalogEntry,
    data: bytes | bytearray | memoryview,
) -> bool:
    """Verify artifact bytes against ``entry.sha256`` using SHA-256.

    Args:
        entry: Catalog entry whose expected checksum is used.
        data: Downloaded artifact bytes to hash.

    Returns:
        ``True`` when the digest matches the entry checksum.

    Raises:
        PluginCatalogError: If ``entry`` or ``data`` has an invalid type.
        PluginChecksumError: If the computed digest does not match. The error
            never includes the supplied data bytes or the computed digest.
    """

    if not isinstance(entry, CatalogEntry):
        raise PluginCatalogError(
            "verify_checksum expects a CatalogEntry",
            field="entry",
            reason="invalid_type",
            details={"value_type": type(entry).__name__},
        )
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise PluginCatalogError(
            "verify_checksum data must be bytes-like",
            field="data",
            reason="invalid_type",
            details={"value_type": type(data).__name__},
        )
    actual_sha256 = hashlib.sha256(bytes(data)).hexdigest()
    if not hmac.compare_digest(actual_sha256, entry.sha256):
        raise PluginChecksumError(
            entry.manifest.name,
            entry.manifest.version,
            entry.sha256,
        )
    return True


@dataclass(frozen=True, slots=True)
class CatalogSearchResult:
    """One deterministic page of catalog search results."""

    items: tuple[CatalogEntry, ...]
    total: int
    limit: int
    offset: int

    @property
    def entries(self) -> tuple[CatalogEntry, ...]:
        """Alias for :attr:`items`."""

        return self.items

    @property
    def results(self) -> tuple[CatalogEntry, ...]:
        """Alias for :attr:`items`."""

        return self.items

    @property
    def has_more(self) -> bool:
        """Return whether additional matching entries follow this page."""

        return self.offset + len(self.items) < self.total

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[CatalogEntry]:
        return iter(self.items)

    @overload
    def __getitem__(self, index: int) -> CatalogEntry: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[CatalogEntry, ...]: ...

    def __getitem__(
        self,
        index: int | slice,
    ) -> CatalogEntry | tuple[CatalogEntry, ...]:
        """Return one page item or a slice of page items."""

        return self.items[index]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the search page."""

        return {
            "items": [entry.to_dict() for entry in self.items],
            "total": self.total,
            "limit": self.limit,
            "offset": self.offset,
            "has_more": self.has_more,
        }


class PluginCatalog:
    """Thread-safe in-memory index of versioned local plugin artifacts."""

    def __init__(self, entries: Iterable[CatalogEntry] = ()) -> None:
        """Create a catalog optionally populated with validated entries."""

        self._lock = RLock()
        self._entries: dict[str, dict[str, CatalogEntry]] = {}
        for entry in entries:
            self.add(entry)

    def add(self, entry: CatalogEntry) -> CatalogEntry:
        """Add one entry, rejecting duplicate name/version pairs.

        Different versions of the same plugin name may coexist in the catalog.

        Raises:
            PluginCatalogError: If ``entry`` is not a :class:`CatalogEntry`.
            PluginCatalogConflictError: If the name/version pair is already present.
        """

        if not isinstance(entry, CatalogEntry):
            raise PluginCatalogError(
                "PluginCatalog.add expects a CatalogEntry",
                field="entry",
                reason="invalid_type",
                details={"value_type": type(entry).__name__},
            )
        name = entry.manifest.name
        version = entry.manifest.version
        with self._lock:
            versions = self._entries.get(name)
            if versions is None:
                self._entries[name] = {version: entry}
            else:
                if version in versions:
                    raise PluginCatalogConflictError(name, version)
                versions[version] = entry
        return entry

    def remove(
        self,
        name: str,
        version: str | None = None,
    ) -> CatalogEntry:
        """Remove and return one entry.

        When ``version`` is omitted, the highest semantic version is removed,
        matching :meth:`get` selection semantics.

        Raises:
            PluginNotFoundError: If the plugin or requested version is absent.
        """

        with self._lock:
            versions = self._require_versions_locked(name)
            selected = self._select_locked(versions, version)
            del versions[selected.manifest.version]
            if not versions:
                self._entries.pop(name, None)
            return selected

    def remove_all(self, name: str) -> tuple[CatalogEntry, ...]:
        """Remove and return every version of a plugin.

        Raises:
            PluginNotFoundError: If the plugin name is absent.
        """

        with self._lock:
            versions = self._require_versions_locked(name)
            removed = tuple(
                sorted(
                    versions.values(),
                    key=lambda entry: (
                        _version_sort_key(entry.manifest.version),
                        entry.manifest.version,
                    ),
                )
            )
            del self._entries[name]
            return removed

    def get(self, name: str, version: str | None = None) -> CatalogEntry:
        """Return one entry, selecting the highest semantic version by default.

        Raises:
            PluginNotFoundError: If the plugin or requested version is absent.
        """

        with self._lock:
            versions = self._require_versions_locked(name)
            return self._select_locked(versions, version)

    def list_entries(self, name: str | None = None) -> list[CatalogEntry]:
        """Return catalog entries ordered by plugin name and semantic version."""

        with self._lock:
            if name is not None:
                if not isinstance(name, str):
                    raise PluginNotFoundError(name)
                versions = self._entries.get(name)
                if versions is None:
                    return []
                entries = list(versions.values())
            else:
                entries = [
                    entry
                    for versions in self._entries.values()
                    for entry in versions.values()
                ]
        return sorted(
            entries,
            key=lambda entry: (
                entry.manifest.name,
                _version_sort_key(entry.manifest.version),
                entry.manifest.version,
            ),
        )

    def search(
        self,
        query: str | None = None,
        *,
        capability: str | None = None,
        only_compatible_with: str | None = None,
        sort_by: str | CatalogSortField = CatalogSortField.NAME,
        ascending: bool = True,
        descending: bool | None = None,
        reverse: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> CatalogSearchResult:
        """Search, filter, order, and paginate catalog entries.

        Args:
            query: Case-insensitive substring matched against plugin name,
                description, and tags.
            capability: Optional capability that entries must declare.
            only_compatible_with: Optional FlowForge version used with
                :meth:`PluginManifest.is_compatible` and the current SDK API.
            sort_by: One of ``name``, ``version``, or ``published_at``.
            ascending: Sort in ascending order when true.
            descending: Optional explicit direction override; ``True`` sorts
                descending and ``False`` sorts ascending.
            reverse: Optional alias for ``descending``.
            limit: Maximum number of entries in the returned page.
            offset: Number of matching entries to skip before the page.

        Returns:
            A :class:`CatalogSearchResult` containing the selected page and
            the total number of matching entries before pagination.
        """

        normalized_limit, normalized_offset = _validate_limit_offset(limit, offset)
        sort_field = _normalize_sort_field(sort_by)
        if not isinstance(ascending, bool):
            raise PluginCatalogError(
                "ascending must be a boolean",
                field="ascending",
                reason="invalid_type",
                details={"value_type": type(ascending).__name__},
            )
        for alias_name, alias_value in (("descending", descending), ("reverse", reverse)):
            if alias_value is not None and not isinstance(alias_value, bool):
                raise PluginCatalogError(
                    f"{alias_name} must be a boolean or None",
                    field=alias_name,
                    reason="invalid_type",
                    details={"value_type": type(alias_value).__name__},
                )
        if descending is not None:
            effective_descending = descending
        elif reverse is not None:
            effective_descending = reverse
        else:
            effective_descending = not ascending

        needle = ""
        if query is not None:
            if not isinstance(query, str):
                raise PluginCatalogError(
                    "query must be a string or None",
                    field="query",
                    reason="invalid_type",
                    details={"value_type": type(query).__name__},
                )
            needle = query.strip().casefold()

        normalized_capability: str | None = None
        if capability is not None:
            if not isinstance(capability, str) or not capability.strip():
                raise PluginCatalogError(
                    "capability must be a non-empty string or None",
                    field="capability",
                    reason="invalid_capability",
                    details={"value_type": type(capability).__name__},
                )
            normalized_capability = capability.strip().casefold()

        flowforge_version: str | None = None
        if only_compatible_with is not None:
            if not isinstance(only_compatible_with, str) or not only_compatible_with.strip():
                raise PluginCatalogError(
                    "only_compatible_with must be a version string or None",
                    field="only_compatible_with",
                    reason="invalid_type",
                    details={"value_type": type(only_compatible_with).__name__},
                )
            flowforge_version = only_compatible_with.strip()
            _parse_semver(flowforge_version, field_name="only_compatible_with")

        with self._lock:
            candidates = [
                entry
                for versions in self._entries.values()
                for entry in versions.values()
            ]

        matches: list[CatalogEntry] = []
        for entry in candidates:
            manifest = entry.manifest
            if (
                normalized_capability is not None
                and normalized_capability not in manifest.capabilities
            ):
                continue
            if needle:
                haystacks = (
                    manifest.name.casefold(),
                    manifest.description.casefold(),
                    *(tag.casefold() for tag in entry.tags),
                )
                if not any(needle in haystack for haystack in haystacks):
                    continue
            if flowforge_version is not None and not manifest.is_compatible(
                flowforge_version,
                SDK_API_VERSION,
            ):
                continue
            matches.append(entry)

        if sort_field is CatalogSortField.VERSION:
            matches.sort(
                key=_version_sorted_descending,
                reverse=effective_descending,
            )
        elif sort_field is CatalogSortField.PUBLISHED_AT:
            dated = [entry for entry in matches if entry.published_at is not None]
            undated = [entry for entry in matches if entry.published_at is None]
            dated.sort(
                key=lambda entry: (
                    cast(datetime, entry.published_at),
                    entry.manifest.name.casefold(),
                    entry.manifest.name,
                    _version_sort_key(entry.manifest.version),
                    entry.manifest.version,
                ),
                reverse=effective_descending,
            )
            undated.sort(
                key=lambda entry: (
                    entry.manifest.name.casefold(),
                    entry.manifest.name,
                    _version_sort_key(entry.manifest.version),
                    entry.manifest.version,
                )
            )
            matches = dated + undated
        else:
            matches.sort(
                key=lambda entry: (
                    entry.manifest.name.casefold(),
                    entry.manifest.name,
                    _version_sort_key(entry.manifest.version),
                    entry.manifest.version,
                ),
                reverse=effective_descending,
            )

        total = len(matches)
        page = tuple(matches[normalized_offset : normalized_offset + normalized_limit])
        return CatalogSearchResult(
            items=page,
            total=total,
            limit=normalized_limit,
            offset=normalized_offset,
        )

    def verify_checksum(
        self,
        entry: CatalogEntry,
        data: bytes | bytearray | memoryview,
    ) -> bool:
        """Verify artifact bytes against one catalog entry."""

        return verify_checksum(entry, data)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the entire catalog."""

        return {"entries": [entry.to_dict() for entry in self.list_entries()]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginCatalog:
        """Build and strictly validate a catalog from a mapping payload."""

        if not isinstance(data, Mapping):
            raise PluginCatalogError(
                "Plugin catalog payload must be a mapping",
                field="catalog",
                reason="invalid_type",
                details={"value_type": type(data).__name__},
            )
        for key in data:
            if not isinstance(key, str):
                raise PluginCatalogError(
                    "Plugin catalog payload contains a non-string field name",
                    field="catalog",
                    reason="invalid_field_name",
                    details={"field_type": type(key).__name__},
                )
        unknown = sorted(set(data) - _CATALOG_FIELDS)
        if unknown:
            raise PluginCatalogError(
                f"Plugin catalog contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
                reason="unknown_field",
                details={"unknown_fields": unknown},
            )
        if "entries" not in data:
            raise PluginCatalogError(
                "Plugin catalog is missing required field 'entries'",
                field="entries",
                reason="missing",
                details={"missing_fields": ["entries"]},
            )
        raw_entries = data["entries"]
        if not isinstance(raw_entries, (list, tuple)):
            raise PluginCatalogError(
                "Plugin catalog entries must be a list",
                field="entries",
                reason="invalid_type",
                details={"value_type": type(raw_entries).__name__},
            )
        catalog = cls()
        for index, raw_entry in enumerate(raw_entries):
            if not isinstance(raw_entry, Mapping):
                raise PluginCatalogError(
                    f"Plugin catalog entry at index {index} must be a mapping",
                    field="entries",
                    reason="invalid_type",
                    details={
                        "index": index,
                        "value_type": type(raw_entry).__name__,
                    },
                )
            catalog.add(CatalogEntry.from_dict(raw_entry))
        return catalog

    def __contains__(self, name: object) -> bool:
        with self._lock:
            return isinstance(name, str) and name in self._entries

    def __len__(self) -> int:
        with self._lock:
            return sum(len(versions) for versions in self._entries.values())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PluginCatalog):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def _require_versions_locked(self, name: object) -> dict[str, CatalogEntry]:
        versions = self._entries.get(name) if isinstance(name, str) else None
        if versions is None:
            raise PluginNotFoundError(name)
        return versions

    def _select_locked(
        self,
        versions: dict[str, CatalogEntry],
        version: str | None,
    ) -> CatalogEntry:
        if version is None:
            return max(
                versions.values(),
                key=lambda entry: (
                    _version_sort_key(entry.manifest.version),
                    entry.manifest.version,
                ),
            )
        if not isinstance(version, str):
            raise PluginNotFoundError(version)
        entry = versions.get(version)
        if entry is None:
            raise PluginNotFoundError(version)
        return entry


__all__ = [
    "CATALOG_SORT_FIELDS",
    "CatalogEntry",
    "CatalogSearchResult",
    "CatalogSortField",
    "PluginCatalog",
    "PluginCatalogConflictError",
    "PluginCatalogError",
    "PluginChecksumError",
    "PluginChecksumMismatchError",
    "SHA256_HEX_PATTERN",
    "verify_checksum",
]

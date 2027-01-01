"""Validated models for tenant-scoped object storage."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import (
    InvalidStorageKeyError,
    StorageSerializationError,
    StorageValidationError,
)

KEY_PREFIX = "tenants"
MAX_KEY_LENGTH = 1024
MAX_SEGMENT_LENGTH = 255
TENANT_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
HEX_DIGITS = frozenset("0123456789abcdef")
MAX_CUSTOM_METADATA_ENTRIES = 32
MAX_CUSTOM_METADATA_KEY_LENGTH = 128
MAX_CUSTOM_METADATA_VALUE_LENGTH = 2048
MAX_CUSTOM_METADATA_BYTES = 8 * 1024
MIN_PART_SIZE = 64 * 1024
MAX_PART_SIZE = 64 * 1024 * 1024
MAX_PARTS = 10_000
MAX_OBJECT_SIZE = 5 * 1024 * 1024 * 1024 * 1024
MAX_CONTENT_TYPE_LENGTH = 255
DEFAULT_PRESIGN_TTL_SECONDS = 900
INTERNAL_PATH_PREFIX = "_multipart"
ClockLike = Callable[[], datetime] | Any


class StorageClass(StrEnum):
    """Lifecycle storage class marker attached to an object."""

    STANDARD = "STANDARD"
    ARCHIVE = "ARCHIVE"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def resolve_clock(clock: ClockLike | None) -> Callable[[], datetime]:
    """Resolve a callable or ``now()``-style clock into a UTC datetime callable."""

    if clock is None:
        return utc_now
    if hasattr(clock, "now") and callable(getattr(clock, "now")):
        source = clock.now
    elif callable(clock):
        source = clock
    else:
        raise StorageValidationError(
            "clock must provide now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read_now() -> datetime:
        return normalize_utc(source(), field_name="clock()")

    return read_now


def normalize_utc(value: object, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC, treating naive values as UTC."""

    if not isinstance(value, datetime):
        raise StorageValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime) -> str:
    """Format a UTC timestamp in a stable ISO-8601 form."""

    return normalize_utc(value, field_name="timestamp").isoformat(timespec="microseconds")


def parse_utc(value: object, *, field_name: str) -> datetime:
    """Parse an ISO-8601 timestamp into timezone-aware UTC."""

    if not isinstance(value, str) or not value:
        raise StorageSerializationError(
            f"{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StorageSerializationError(
            f"{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name},
        ) from exc
    if parsed.tzinfo is None:
        raise StorageSerializationError(
            f"{field_name} must include a timezone offset",
            details={"field": field_name},
        )
    return parsed.astimezone(timezone.utc)


def sha256_hex(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""

    return hashlib.sha256(data).hexdigest()


def normalize_sha256(value: object, *, field_name: str = "sha256") -> str:
    """Validate and lowercase a SHA-256 hex digest."""

    if not isinstance(value, str) or len(value) != 64:
        raise StorageValidationError(
            f"{field_name} must be a 64-character hex string",
            details={"field": field_name},
        )
    normalized = value.lower()
    if not set(normalized) <= HEX_DIGITS:
        raise StorageValidationError(
            f"{field_name} must contain only hexadecimal characters",
            details={"field": field_name},
        )
    return normalized


def _validate_segment(segment: str, *, original: str) -> None:
    if not segment:
        raise InvalidStorageKeyError(original, reason="empty path segment")
    if segment in {".", ".."}:
        raise InvalidStorageKeyError(original, reason="relative path segment not allowed")
    if "\\" in segment:
        raise InvalidStorageKeyError(original, reason="backslashes are not allowed")
    if any(ord(char) < 32 or ord(char) == 127 for char in segment):
        raise InvalidStorageKeyError(original, reason="control characters are not allowed")
    if len(segment) > MAX_SEGMENT_LENGTH:
        raise InvalidStorageKeyError(original, reason="path segment exceeds maximum length")


def validate_key_string(raw: object) -> tuple[str, str]:
    """Validate a raw storage key and return ``(tenant, path)``."""

    if not isinstance(raw, str):
        raise InvalidStorageKeyError(raw, reason="key must be a string")
    if not raw:
        raise InvalidStorageKeyError(raw, reason="key must not be empty")
    if len(raw) > MAX_KEY_LENGTH:
        raise InvalidStorageKeyError(raw, reason="key exceeds maximum length")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise InvalidStorageKeyError(raw, reason="control characters are not allowed")
    if "\\" in raw:
        raise InvalidStorageKeyError(raw, reason="backslashes are not allowed")
    if raw.startswith("/"):
        raise InvalidStorageKeyError(raw, reason="absolute paths are not allowed")
    if raw.endswith("/"):
        raise InvalidStorageKeyError(raw, reason="trailing slash is not allowed")
    segments = raw.split("/")
    if "" in segments:
        raise InvalidStorageKeyError(raw, reason="empty path segment")
    for segment in segments:
        _validate_segment(segment, original=raw)
    if len(segments) < 3:
        raise InvalidStorageKeyError(
            raw, reason="key must follow tenants/<tenant>/<path>"
        )
    if segments[0] != KEY_PREFIX:
        raise InvalidStorageKeyError(raw, reason="key must start with 'tenants/'")
    tenant = segments[1]
    if not TENANT_PATTERN.match(tenant):
        raise InvalidStorageKeyError(raw, reason="invalid tenant identifier")
    path = "/".join(segments[2:])
    return tenant, path


def validate_relative_prefix(value: object, *, field_name: str = "prefix") -> str:
    """Validate a tenant-relative listing or lifecycle prefix (trailing slash allowed)."""

    if not isinstance(value, str):
        raise InvalidStorageKeyError(value, reason=f"{field_name} must be a string")
    if not value:
        return ""
    if len(value) > MAX_KEY_LENGTH:
        raise InvalidStorageKeyError(value, reason=f"{field_name} exceeds maximum length")
    if value.startswith("/"):
        raise InvalidStorageKeyError(value, reason="absolute paths are not allowed")
    if "\\" in value:
        raise InvalidStorageKeyError(value, reason="backslashes are not allowed")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InvalidStorageKeyError(value, reason="control characters are not allowed")
    if value.endswith("//"):
        raise InvalidStorageKeyError(value, reason="empty path segment")
    trimmed = value[:-1] if value.endswith("/") else value
    if not trimmed:
        raise InvalidStorageKeyError(value, reason="empty path segment")
    for segment in trimmed.split("/"):
        _validate_segment(segment, original=value)
    return value


def tenant_of_key(value: object) -> str:
    """Return the tenant identifier from any accepted key representation."""

    if isinstance(value, StorageKey):
        return value.tenant
    raw = str(value) if not isinstance(value, str) else value
    if raw.startswith(f"{KEY_PREFIX}/"):
        segments = raw.split("/")
        if len(segments) >= 2:
            return segments[1]
    return raw


@dataclass(frozen=True, slots=True, order=True)
class StorageKey:
    """Tenant-scoped storage key rendered as ``tenants/<tenant>/<path>``."""

    tenant: str
    path: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant, str) or not TENANT_PATTERN.match(self.tenant):
            raise InvalidStorageKeyError(self.tenant, reason="invalid tenant identifier")
        if not isinstance(self.path, str) or not self.path:
            raise InvalidStorageKeyError(self.path, reason="path must be non-empty")
        full = f"{KEY_PREFIX}/{self.tenant}/{self.path}"
        validate_key_string(full)

    @property
    def key(self) -> str:
        """Return the canonical full key string."""

        return f"{KEY_PREFIX}/{self.tenant}/{self.path}"

    @property
    def parts(self) -> tuple[str, ...]:
        """Return the path segments below the tenant."""

        return tuple(self.path.split("/"))

    @property
    def basename(self) -> str:
        """Return the final path segment."""

        return self.parts[-1]

    @classmethod
    def parse(cls, raw: object) -> StorageKey:
        """Validate and construct a key from its full string form."""

        tenant, path = validate_key_string(raw)
        return cls(tenant=tenant, path=path)

    @classmethod
    def from_tenant_path(cls, tenant: str, path: str) -> StorageKey:
        """Build a key from a tenant and relative path."""

        if not isinstance(path, str):
            raise InvalidStorageKeyError(path, reason="path must be a string")
        return cls.parse(f"{KEY_PREFIX}/{tenant}/{path}")

    def __str__(self) -> str:
        return self.key


def freeze_metadata(
    metadata: Mapping[str, str] | None,
) -> Mapping[str, str]:
    """Validate and freeze custom object metadata."""

    if metadata is None:
        return MappingProxyType({})
    if not isinstance(metadata, Mapping):
        raise StorageValidationError(
            "custom_metadata must be a mapping",
            details={"value_type": type(metadata).__name__},
        )
    if len(metadata) > MAX_CUSTOM_METADATA_ENTRIES:
        raise StorageValidationError(
            f"custom metadata supports at most {MAX_CUSTOM_METADATA_ENTRIES} entries",
            details={"entries": len(metadata)},
        )
    frozen: dict[str, str] = {}
    total_bytes = 0
    for key, value in metadata.items():
        if not isinstance(key, str) or not key:
            raise StorageValidationError(
                "custom metadata keys must be non-empty strings"
            )
        if len(key) > MAX_CUSTOM_METADATA_KEY_LENGTH:
            raise StorageValidationError(
                "custom metadata key exceeds maximum length",
                details={"key_length": len(key)},
            )
        if any(ord(char) < 32 or ord(char) == 127 for char in key):
            raise StorageValidationError(
                "custom metadata keys must not contain control characters"
            )
        if not isinstance(value, str):
            raise StorageValidationError(
                "custom metadata values must be strings",
                details={"key": key, "value_type": type(value).__name__},
            )
        if len(value) > MAX_CUSTOM_METADATA_VALUE_LENGTH:
            raise StorageValidationError(
                "custom metadata value exceeds maximum length",
                details={"key": key, "value_length": len(value)},
            )
        if any(ord(char) < 32 and char not in "\t\n\r" for char in value) or "\x7f" in value:
            raise StorageValidationError(
                "custom metadata values contain forbidden control characters",
                details={"key": key},
            )
        total_bytes += len(key.encode("utf-8")) + len(value.encode("utf-8"))
        frozen[key] = value
    if total_bytes > MAX_CUSTOM_METADATA_BYTES:
        raise StorageValidationError(
            "custom metadata exceeds maximum serialized size",
            details={"bytes": total_bytes, "limit": MAX_CUSTOM_METADATA_BYTES},
        )
    return MappingProxyType(frozen)


def validate_content_type(value: object) -> str:
    """Validate a MIME content type string."""

    if not isinstance(value, str) or not value.strip():
        raise StorageValidationError("content_type must be a non-empty string")
    normalized = value.strip()
    if len(normalized) > MAX_CONTENT_TYPE_LENGTH:
        raise StorageValidationError("content_type exceeds maximum length")
    if "/" not in normalized:
        raise StorageValidationError("content_type must be a MIME type with subtype")
    main_type, _, subtype = normalized.partition("/")
    if not main_type.strip() or not subtype.strip() or "/" in subtype:
        raise StorageValidationError("content_type must be a MIME type with subtype")
    if any(ord(char) < 32 or ord(char) == 127 or char in "\r\n" for char in normalized):
        raise StorageValidationError("content_type contains control characters")
    return normalized


@dataclass(frozen=True, slots=True)
class ObjectMetadata:
    """Immutable metadata describing a stored object."""

    key: StorageKey
    size: int
    content_type: str
    etag: str
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime | None = None
    custom_metadata: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    storage_class: StorageClass = StorageClass.STANDARD

    def __post_init__(self) -> None:
        if not isinstance(self.key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        if isinstance(self.size, bool) or not isinstance(self.size, int):
            raise StorageValidationError("size must be a non-negative integer")
        if self.size < 0:
            raise StorageValidationError(
                "size must be non-negative", details={"size": self.size}
            )
        object.__setattr__(
            self, "content_type", validate_content_type(self.content_type)
        )
        object.__setattr__(
            self, "etag", normalize_sha256(self.etag, field_name="etag")
        )
        created = normalize_utc(self.created_at, field_name="created_at")
        updated = (
            created
            if self.updated_at is None
            else normalize_utc(self.updated_at, field_name="updated_at")
        )
        if updated < created:
            raise StorageValidationError(
                "updated_at must not precede created_at",
                details={"created_at": format_utc(created), "updated_at": format_utc(updated)},
            )
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)
        object.__setattr__(self, "custom_metadata", freeze_metadata(self.custom_metadata))
        if isinstance(self.storage_class, str):
            try:
                storage_class = StorageClass(self.storage_class)
            except ValueError as exc:
                raise StorageValidationError(
                    "storage_class must be STANDARD or ARCHIVE",
                    details={"storage_class": self.storage_class},
                ) from exc
            object.__setattr__(self, "storage_class", storage_class)
        elif not isinstance(self.storage_class, StorageClass):
            raise StorageValidationError("storage_class must be a StorageClass")

    def with_class(
        self, storage_class: StorageClass, *, updated_at: datetime
    ) -> ObjectMetadata:
        """Return a copy with a new storage class and update timestamp."""

        return replace(self, storage_class=storage_class, updated_at=updated_at)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "key": self.key.key,
            "size": self.size,
            "content_type": self.content_type,
            "etag": self.etag,
            "created_at": format_utc(self.created_at),
            "updated_at": format_utc(self.updated_at or self.created_at),
            "custom_metadata": dict(self.custom_metadata),
            "storage_class": self.storage_class.value,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ObjectMetadata:
        """Build metadata from a serialized mapping."""

        if not isinstance(payload, Mapping):
            raise StorageSerializationError("ObjectMetadata payload must be a mapping")
        allowed = {
            "key",
            "size",
            "content_type",
            "etag",
            "created_at",
            "updated_at",
            "custom_metadata",
            "storage_class",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise StorageSerializationError(
                "ObjectMetadata payload has unknown fields",
                details={"unknown": sorted(unknown)},
            )
        try:
            key = StorageKey.parse(payload.get("key"))
            metadata = payload.get("custom_metadata", {})
            if not isinstance(metadata, Mapping):
                raise StorageSerializationError(
                    "custom_metadata must be a mapping"
                )
            storage_class_raw = payload.get("storage_class", "STANDARD")
            try:
                storage_class = StorageClass(storage_class_raw)
            except ValueError as exc:
                raise StorageSerializationError(
                    "Unknown storage_class",
                    details={"storage_class": storage_class_raw},
                ) from exc
            created_at = parse_utc(payload.get("created_at"), field_name="created_at")
            raw_updated = payload.get("updated_at")
            updated_at = (
                created_at
                if raw_updated is None
                else parse_utc(raw_updated, field_name="updated_at")
            )
            return cls(
                key=key,
                size=payload.get("size", 0),
                content_type=payload.get("content_type", ""),
                etag=payload.get("etag", ""),
                created_at=created_at,
                updated_at=updated_at,
                custom_metadata={str(k): str(v) for k, v in metadata.items()},
                storage_class=storage_class,
            )
        except StorageSerializationError:
            raise
        except (StorageValidationError, InvalidStorageKeyError) as exc:
            raise StorageSerializationError(
                f"Invalid ObjectMetadata payload: {exc}",
                details={"reason": exc.code},
            ) from exc


@dataclass(frozen=True, slots=True)
class UploadPart:
    """A received multipart upload part."""

    size: int
    sha256: str

    def __post_init__(self) -> None:
        if isinstance(self.size, bool) or not isinstance(self.size, int) or self.size < 0:
            raise StorageValidationError("part size must be a non-negative integer")
        object.__setattr__(
            self, "sha256", normalize_sha256(self.sha256, field_name="part sha256")
        )

    def to_dict(self) -> dict[str, Any]:
        return {"size": self.size, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> UploadPart:
        if not isinstance(payload, Mapping):
            raise StorageSerializationError("UploadPart payload must be a mapping")
        return cls(size=payload.get("size", 0), sha256=payload.get("sha256", ""))


def _freeze_parts(
    parts: Mapping[int, UploadPart | Mapping[str, Any] | tuple[int, str]],
) -> Mapping[int, UploadPart]:
    if not isinstance(parts, Mapping):
        raise StorageValidationError("parts must be a mapping")
    frozen: dict[int, UploadPart] = {}
    for number, value in parts.items():
        if isinstance(number, bool) or not isinstance(number, int):
            raise StorageValidationError("part numbers must be integers")
        if number < 1 or number > MAX_PARTS:
            raise StorageValidationError(
                "part number out of bounds",
                details={"part_number": number, "max_parts": MAX_PARTS},
            )
        if isinstance(value, UploadPart):
            part = value
        elif isinstance(value, Mapping):
            part = UploadPart.from_dict(value)
        elif isinstance(value, tuple) and len(value) == 2:
            part = UploadPart(size=value[0], sha256=value[1])
        else:
            raise StorageValidationError(
                "part value must be an UploadPart, mapping, or (size, sha256) tuple"
            )
        frozen[number] = part
    return MappingProxyType(frozen)


@dataclass(frozen=True, slots=True)
class UploadSession:
    """Immutable snapshot of a multipart upload session."""

    id: str
    key: StorageKey
    total_size: int
    part_size: int
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None
    parts: Mapping[int, UploadPart] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise StorageValidationError("UploadSession.id must be a non-empty string")
        if len(self.id) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in self.id):
            raise StorageValidationError("UploadSession.id contains invalid characters")
        if not isinstance(self.key, StorageKey):
            raise StorageValidationError("UploadSession.key must be a StorageKey")
        if isinstance(self.total_size, bool) or not isinstance(self.total_size, int):
            raise StorageValidationError("total_size must be an integer")
        if self.total_size < 0 or self.total_size > MAX_OBJECT_SIZE:
            raise StorageValidationError(
                "total_size out of bounds",
                details={"total_size": self.total_size, "max": MAX_OBJECT_SIZE},
            )
        if isinstance(self.part_size, bool) or not isinstance(self.part_size, int):
            raise StorageValidationError("part_size must be an integer")
        if self.part_size < MIN_PART_SIZE or self.part_size > MAX_PART_SIZE:
            raise StorageValidationError(
                "part_size out of bounds",
                details={
                    "part_size": self.part_size,
                    "min": MIN_PART_SIZE,
                    "max": MAX_PART_SIZE,
                },
            )
        expected_parts = self.expected_part_count
        if expected_parts > MAX_PARTS:
            raise StorageValidationError(
                "upload would require too many parts",
                details={"required_parts": expected_parts, "max_parts": MAX_PARTS},
            )
        created = normalize_utc(self.created_at, field_name="created_at")
        object.__setattr__(self, "created_at", created)
        if self.expires_at is not None:
            expires = normalize_utc(self.expires_at, field_name="expires_at")
            if expires <= created:
                raise StorageValidationError(
                    "expires_at must be after created_at",
                    details={
                        "created_at": format_utc(created),
                        "expires_at": format_utc(expires),
                    },
                )
            object.__setattr__(self, "expires_at", expires)
        frozen_parts = _freeze_parts(self.parts)
        for number in frozen_parts:
            if number > expected_parts:
                raise StorageValidationError(
                    "part number exceeds expected part count",
                    details={"part_number": number, "expected_parts": expected_parts},
                )
        object.__setattr__(self, "parts", frozen_parts)

    @property
    def expected_part_count(self) -> int:
        """Return the number of parts required to assemble the object."""

        if self.total_size == 0:
            return 0
        return (self.total_size + self.part_size - 1) // self.part_size

    @property
    def next_part_number(self) -> int:
        """Return the lowest part number that has not been received."""

        for number in range(1, self.expected_part_count + 1):
            if number not in self.parts:
                return number
        return self.expected_part_count + 1

    @property
    def received_bytes(self) -> int:
        """Return the total size of all received parts."""

        return sum(part.size for part in self.parts.values())

    @property
    def is_complete(self) -> bool:
        """Return whether every required part has been received."""

        return len(self.parts) == self.expected_part_count

    def is_expired(self, now: datetime) -> bool:
        """Return whether the session has expired at ``now``."""

        if self.expires_at is None:
            return False
        return normalize_utc(now, field_name="now") >= self.expires_at

    def with_part(self, part_number: int, part: UploadPart) -> UploadSession:
        """Return a copy with ``part`` recorded at ``part_number``."""

        updated = dict(self.parts)
        updated[part_number] = part
        return replace(self, parts=updated)

    def without_parts(self) -> UploadSession:
        """Return a copy with all received parts cleared."""

        return replace(self, parts={})

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "id": self.id,
            "key": self.key.key,
            "total_size": self.total_size,
            "part_size": self.part_size,
            "created_at": format_utc(self.created_at),
            "expires_at": format_utc(self.expires_at) if self.expires_at else None,
            "parts": {
                str(number): part.to_dict()
                for number, part in sorted(self.parts.items())
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> UploadSession:
        """Build a session from a serialized mapping."""

        if not isinstance(payload, Mapping):
            raise StorageSerializationError("UploadSession payload must be a mapping")
        allowed = {"id", "key", "total_size", "part_size", "created_at", "expires_at", "parts"}
        unknown = set(payload) - allowed
        if unknown:
            raise StorageSerializationError(
                "UploadSession payload has unknown fields",
                details={"unknown": sorted(unknown)},
            )
        try:
            raw_parts = payload.get("parts", {})
            if not isinstance(raw_parts, Mapping):
                raise StorageSerializationError("parts must be a mapping")
            parts: dict[int, UploadPart] = {}
            for raw_number, raw_part in raw_parts.items():
                try:
                    number = int(raw_number)
                except (TypeError, ValueError) as exc:
                    raise StorageSerializationError(
                        "part numbers must be integers"
                    ) from exc
                if isinstance(raw_part, Mapping):
                    parts[number] = UploadPart.from_dict(raw_part)
                else:
                    raise StorageSerializationError(
                        "part payload must be a mapping"
                    )
            raw_expires = payload.get("expires_at")
            return cls(
                id=payload.get("id", ""),
                key=StorageKey.parse(payload.get("key")),
                total_size=payload.get("total_size", 0),
                part_size=payload.get("part_size", 0),
                created_at=parse_utc(payload.get("created_at"), field_name="created_at"),
                expires_at=(
                    parse_utc(raw_expires, field_name="expires_at")
                    if raw_expires is not None
                    else None
                ),
                parts=parts,
            )
        except StorageSerializationError:
            raise
        except (StorageValidationError, InvalidStorageKeyError) as exc:
            raise StorageSerializationError(
                f"Invalid UploadSession payload: {exc}",
                details={"reason": exc.code},
            ) from exc


__all__ = [
    "ClockLike",
    "DEFAULT_PRESIGN_TTL_SECONDS",
    "INTERNAL_PATH_PREFIX",
    "KEY_PREFIX",
    "MAX_CONTENT_TYPE_LENGTH",
    "MAX_CUSTOM_METADATA_BYTES",
    "MAX_CUSTOM_METADATA_ENTRIES",
    "MAX_CUSTOM_METADATA_KEY_LENGTH",
    "MAX_CUSTOM_METADATA_VALUE_LENGTH",
    "MAX_KEY_LENGTH",
    "MAX_OBJECT_SIZE",
    "MAX_PARTS",
    "MAX_PART_SIZE",
    "MAX_SEGMENT_LENGTH",
    "MIN_PART_SIZE",
    "ObjectMetadata",
    "StorageClass",
    "StorageKey",
    "UploadPart",
    "UploadSession",
    "format_utc",
    "freeze_metadata",
    "normalize_sha256",
    "normalize_utc",
    "parse_utc",
    "resolve_clock",
    "sha256_hex",
    "tenant_of_key",
    "utc_now",
    "validate_content_type",
    "validate_key_string",
    "validate_relative_prefix",
]

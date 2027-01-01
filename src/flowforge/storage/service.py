"""Tenant-scoped storage service with quotas, presigning, and lifecycle."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import mimetypes
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from threading import RLock
from typing import Any

from .backends import DEFAULT_CONTENT_TYPE, StorageBackend
from .errors import (
    ChecksumMismatchError,
    CrossTenantOperationError,
    InvalidContinuationTokenError,
    InvalidStorageKeyError,
    PresignError,
    QuotaExceededError,
    StorageObjectNotFoundError,
    StorageSerializationError,
    StorageValidationError,
)
from .models import (
    DEFAULT_PRESIGN_TTL_SECONDS,
    INTERNAL_PATH_PREFIX,
    MAX_OBJECT_SIZE,
    ClockLike,
    ObjectMetadata,
    StorageClass,
    StorageKey,
    format_utc,
    normalize_sha256,
    normalize_utc,
    parse_utc,
    resolve_clock,
    sha256_hex,
    tenant_of_key,
    validate_content_type,
    validate_relative_prefix,
)

STATE_FORMAT = "flowforge.storage"
STATE_VERSION = 1
DEFAULT_LIFECYCLE_DAYS = 30
MAX_LIFECYCLE_DAYS = 36500
MAX_PAGE_SIZE = 1000
EXPORT_VERSION = 1


@dataclass(frozen=True, slots=True)
class TenantQuota:
    """Per-tenant object count and byte limits."""

    max_bytes: int | None = None
    max_objects: int | None = None

    def __post_init__(self) -> None:
        for field_name in ("max_bytes", "max_objects"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise StorageValidationError(f"{field_name} must be an integer or None")
            if value < 0:
                raise StorageValidationError(
                    f"{field_name} must be non-negative",
                    details={"field": field_name, "value": value},
                )

    def to_dict(self) -> dict[str, int | None]:
        return {"max_bytes": self.max_bytes, "max_objects": self.max_objects}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> TenantQuota:
        if not isinstance(payload, Mapping):
            raise StorageSerializationError("TenantQuota payload must be a mapping")
        allowed = {"max_bytes", "max_objects"}
        unknown = set(payload) - allowed
        if unknown:
            raise StorageSerializationError(
                "TenantQuota payload has unknown fields",
                details={"unknown": sorted(unknown)},
            )
        try:
            return cls(
                max_bytes=payload.get("max_bytes"),
                max_objects=payload.get("max_objects"),
            )
        except StorageValidationError as exc:
            raise StorageSerializationError(
                f"Invalid TenantQuota payload: {exc}",
                details={"reason": getattr(exc, "code", "invalid_quota")},
            ) from exc


@dataclass(frozen=True, slots=True)
class TenantUsage:
    """Current usage snapshot for one tenant."""

    tenant: str
    objects: int
    bytes: int
    quota: TenantQuota

    @property
    def remaining_bytes(self) -> int | None:
        if self.quota.max_bytes is None:
            return None
        return max(0, self.quota.max_bytes - self.bytes)

    @property
    def remaining_objects(self) -> int | None:
        if self.quota.max_objects is None:
            return None
        return max(0, self.quota.max_objects - self.objects)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "objects": self.objects,
            "bytes": self.bytes,
            "quota": self.quota.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ListPage:
    """One page of listing results with optional delimiter grouping."""

    keys: tuple[ObjectMetadata, ...] = ()
    common_prefixes: tuple[str, ...] = ()
    next_token: str | None = None
    truncated: bool = False

    @property
    def items(self) -> tuple[ObjectMetadata, ...]:
        return self.keys

    def to_dict(self) -> dict[str, Any]:
        return {
            "keys": [item.to_dict() for item in self.keys],
            "common_prefixes": list(self.common_prefixes),
            "next_token": self.next_token,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class PresignedUrl:
    """A presigned request descriptor bound to method, key, and expiry."""

    url: str
    method: str
    key: str
    expires_at: datetime
    signature: str
    expires_in: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "method": self.method,
            "key": self.key,
            "expires_at": format_utc(self.expires_at),
            "signature": self.signature,
            "expires_in": self.expires_in,
        }


@dataclass(frozen=True, slots=True)
class LifecycleRule:
    """Declarative lifecycle rule for one tenant-relative prefix."""

    prefix: str = ""
    expire_after_days: int | None = None
    transition_after_days: int | None = None
    target_storage_class: StorageClass = StorageClass.ARCHIVE

    def __post_init__(self) -> None:
        validated = validate_relative_prefix(self.prefix, field_name="lifecycle prefix")
        object.__setattr__(self, "prefix", validated)
        if self.expire_after_days is None and self.transition_after_days is None:
            raise StorageValidationError(
                "lifecycle rule must define expire_after_days or transition_after_days"
            )
        for field_name in ("expire_after_days", "transition_after_days"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise StorageValidationError(f"{field_name} must be an integer")
            if value < 0 or value > MAX_LIFECYCLE_DAYS:
                raise StorageValidationError(
                    f"{field_name} out of bounds",
                    details={"field": field_name, "value": value},
                )
        if isinstance(self.target_storage_class, str):
            try:
                target = StorageClass(self.target_storage_class)
            except ValueError as exc:
                raise StorageValidationError(
                    "target_storage_class must be STANDARD or ARCHIVE"
                ) from exc
            object.__setattr__(self, "target_storage_class", target)
        elif not isinstance(self.target_storage_class, StorageClass):
            raise StorageValidationError("target_storage_class must be a StorageClass")
        if self.target_storage_class is StorageClass.STANDARD:
            raise StorageValidationError(
                "target_storage_class must be ARCHIVE for lifecycle transitions"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "expire_after_days": self.expire_after_days,
            "transition_after_days": self.transition_after_days,
            "target_storage_class": self.target_storage_class.value,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> LifecycleRule:
        if not isinstance(payload, Mapping):
            raise StorageSerializationError("LifecycleRule payload must be a mapping")
        allowed = {
            "prefix",
            "expire_after_days",
            "transition_after_days",
            "target_storage_class",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise StorageSerializationError(
                "LifecycleRule payload has unknown fields",
                details={"unknown": sorted(unknown)},
            )
        try:
            target_raw = payload.get("target_storage_class", "ARCHIVE")
            return cls(
                prefix=payload.get("prefix", ""),
                expire_after_days=payload.get("expire_after_days"),
                transition_after_days=payload.get("transition_after_days"),
                target_storage_class=StorageClass(target_raw),
            )
        except (StorageValidationError, InvalidStorageKeyError, ValueError) as exc:
            raise StorageSerializationError(
                f"Invalid LifecycleRule payload: {exc}",
                details={"reason": getattr(exc, "code", "invalid_lifecycle_rule")},
            ) from exc


class LifecycleAction(StrEnum):
    """Action taken by a lifecycle sweep."""

    EXPIRE = "expire"
    TRANSITION = "transition"


@dataclass(frozen=True, slots=True)
class LifecycleResult:
    """Record of one lifecycle action applied to an object."""

    action: LifecycleAction
    key: StorageKey
    timestamp: datetime
    previous_storage_class: StorageClass
    new_storage_class: StorageClass | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "key": self.key.key,
            "timestamp": format_utc(self.timestamp),
            "previous_storage_class": self.previous_storage_class.value,
            "new_storage_class": (
                self.new_storage_class.value if self.new_storage_class else None
            ),
        }


def _is_internal_key(key: StorageKey) -> bool:
    return key.tenant == "_internal" or key.path.startswith(
        f"{INTERNAL_PATH_PREFIX}/"
    )


class StorageService:
    """Tenant-scoped storage facade with quota accounting and lifecycle."""

    def __init__(
        self,
        backend: StorageBackend,
        *,
        clock: ClockLike | None = None,
        presign_secret: str | bytes | None = None,
        presign_base_url: str = "https://storage.flowforge.local",
        presign_ttl_seconds: int = DEFAULT_PRESIGN_TTL_SECONDS,
        default_quota: TenantQuota | None = None,
    ) -> None:
        if presign_secret is not None and not isinstance(presign_secret, (str, bytes)):
            raise StorageValidationError("presign_secret must be str, bytes, or None")
        if isinstance(presign_ttl_seconds, bool) or not isinstance(
            presign_ttl_seconds, int
        ):
            raise StorageValidationError("presign_ttl_seconds must be an integer")
        if presign_ttl_seconds < 1 or presign_ttl_seconds > 7 * 86_400:
            raise StorageValidationError("presign_ttl_seconds out of bounds")
        self._backend = backend
        self._clock = resolve_clock(clock)
        self._presign_secret = (
            presign_secret.encode("utf-8") if isinstance(presign_secret, str) else presign_secret
        )
        self._presign_base_url = presign_base_url.rstrip("/")
        self._presign_ttl_seconds = presign_ttl_seconds
        self._default_quota = default_quota or TenantQuota()
        self._quotas: dict[str, TenantQuota] = {}
        self._lifecycle_rules: dict[str, list[LifecycleRule]] = {}
        self._imported_metadata: dict[str, ObjectMetadata] = {}
        self._lock = RLock()

    @property
    def backend(self) -> StorageBackend:
        return self._backend

    @property
    def presign_ttl_seconds(self) -> int:
        return self._presign_ttl_seconds

    def _now(self) -> datetime:
        return self._clock()

    def _parse_tenant_key(self, tenant: str, key: str | StorageKey) -> StorageKey:
        if not isinstance(tenant, str) or not tenant:
            raise StorageValidationError("tenant must be a non-empty string")
        parsed = key if isinstance(key, StorageKey) else StorageKey.parse(
            f"tenants/{tenant}/{key}" if not str(key).startswith("tenants/") else key
        )
        if parsed.tenant != tenant:
            raise CrossTenantOperationError(
                source_tenant=tenant, destination_tenant=parsed.tenant
            )
        return parsed

    def _ensure_tenant_quota(self, tenant: str) -> TenantQuota:
        validate_tenant = StorageKey.parse(f"tenants/{tenant}/quota-check")
        assert validate_tenant.tenant == tenant
        return self._quotas.get(tenant, self._default_quota)

    def set_quota(self, tenant: str, quota: TenantQuota) -> None:
        """Set or replace the quota for a tenant."""

        if not isinstance(quota, TenantQuota):
            raise StorageValidationError("quota must be a TenantQuota")
        self._ensure_tenant_quota(tenant)
        with self._lock:
            self._quotas[tenant] = quota

    def get_quota(self, tenant: str) -> TenantQuota:
        """Return the effective quota for a tenant."""

        with self._lock:
            return self._ensure_tenant_quota(tenant)

    def usage(self, tenant: str) -> TenantUsage:
        """Return current object count and bytes for a tenant."""

        with self._lock:
            quota = self._ensure_tenant_quota(tenant)
            items = self._tenant_objects(tenant)
            return TenantUsage(
                tenant=tenant,
                objects=len(items),
                bytes=sum(item.size for item in items),
                quota=quota,
            )

    def _tenant_objects(self, tenant: str) -> list[ObjectMetadata]:
        merged: dict[str, ObjectMetadata] = {}
        for item in self._backend.list(tenant=tenant):
            if not _is_internal_key(item.key):
                merged[item.key.key] = item
        for key, metadata in self._imported_metadata.items():
            if metadata.key.tenant == tenant and key not in merged:
                merged[key] = metadata
        return sorted(merged.values(), key=lambda item: item.key.key)

    def _check_quota(
        self,
        tenant: str,
        *,
        new_size: int,
        previous_size: int | None,
    ) -> None:
        usage = self.usage(tenant)
        quota = usage.quota
        replacing = previous_size is not None
        projected_objects = usage.objects if replacing else usage.objects + 1
        projected_bytes = usage.bytes - (previous_size or 0) + new_size
        if quota.max_objects is not None and projected_objects > quota.max_objects:
            raise QuotaExceededError(
                tenant=tenant,
                resource="objects",
                limit=quota.max_objects,
                current=usage.objects,
                requested=0 if replacing else 1,
                projected=projected_objects,
            )
        if quota.max_bytes is not None and projected_bytes > quota.max_bytes:
            raise QuotaExceededError(
                tenant=tenant,
                resource="bytes",
                limit=quota.max_bytes,
                current=usage.bytes,
                requested=new_size,
                projected=projected_bytes,
            )

    def put(
        self,
        tenant: str,
        key: str | StorageKey,
        data: bytes,
        *,
        content_type: str | None = None,
        custom_metadata: Mapping[str, str] | None = None,
        sha256: str | None = None,
        storage_class: StorageClass = StorageClass.STANDARD,
    ) -> ObjectMetadata:
        """Store an object, enforcing checksum, quota, and content-type rules."""

        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise StorageValidationError(
                "data must be bytes-like",
                details={"value_type": type(data).__name__},
            )
        payload = bytes(data)
        if len(payload) > MAX_OBJECT_SIZE:
            raise StorageValidationError("object exceeds maximum size")
        storage_key = self._parse_tenant_key(tenant, key)
        expected = (
            normalize_sha256(sha256, field_name="sha256") if sha256 is not None else None
        )
        actual = sha256_hex(payload)
        if expected is not None and actual != expected:
            raise ChecksumMismatchError(
                storage_key.key, expected=expected, actual=actual
            )
        resolved_type = (
            self.guess_content_type(storage_key)
            if content_type is None
            else validate_content_type(content_type)
        )
        with self._lock:
            previous: int | None = None
            if self._backend.exists(storage_key):
                previous = self._backend.head(storage_key).size
            self._check_quota(
                tenant, new_size=len(payload), previous_size=previous
            )
            return self._backend.put(
                storage_key,
                payload,
                content_type=resolved_type,
                custom_metadata=custom_metadata,
                storage_class=storage_class,
                now=self._now(),
            )

    def get(self, tenant: str, key: str | StorageKey) -> bytes:
        """Fetch object bytes within a tenant."""

        storage_key = self._parse_tenant_key(tenant, key)
        return self._backend.get(storage_key)

    def head(self, tenant: str, key: str | StorageKey) -> ObjectMetadata:
        """Fetch object metadata within a tenant."""

        storage_key = self._parse_tenant_key(tenant, key)
        try:
            return self._backend.head(storage_key)
        except StorageObjectNotFoundError:
            imported = self._imported_metadata.get(storage_key.key)
            if imported is not None:
                return imported
            raise

    def exists(self, tenant: str, key: str | StorageKey) -> bool:
        """Return whether an object exists within a tenant."""

        storage_key = self._parse_tenant_key(tenant, key)
        return self._backend.exists(storage_key)

    def delete(self, tenant: str, key: str | StorageKey) -> bool:
        """Delete an object within a tenant."""

        storage_key = self._parse_tenant_key(tenant, key)
        with self._lock:
            return self._backend.delete(storage_key)

    def guess_content_type(self, key: str | StorageKey) -> str:
        """Guess a MIME type from the key's extension."""

        parsed = key if isinstance(key, StorageKey) else StorageKey.parse(key)
        guessed, _ = mimetypes.guess_type(parsed.basename)
        return guessed or DEFAULT_CONTENT_TYPE

    def copy(
        self,
        tenant: str,
        source_key: str | StorageKey,
        destination_key: str | StorageKey,
        *,
        content_type: str | None = None,
    ) -> ObjectMetadata:
        """Copy an object within the same tenant."""

        source = self._parse_tenant_key(tenant, source_key)
        destination = self._parse_tenant_key(tenant, destination_key)
        with self._lock:
            data = self._backend.get(source)
            source_meta = self._backend.head(source)
            resolved_type = content_type or source_meta.content_type
            return self.put(
                tenant,
                destination,
                data,
                content_type=resolved_type,
                custom_metadata=dict(source_meta.custom_metadata),
                sha256=source_meta.etag,
            )

    def move(
        self,
        tenant: str,
        source_key: str | StorageKey,
        destination_key: str | StorageKey,
    ) -> ObjectMetadata:
        """Move an object within the same tenant."""

        source = self._parse_tenant_key(tenant, source_key)
        destination = self._parse_tenant_key(tenant, destination_key)
        if source == destination:
            return self._backend.head(source)
        with self._lock:
            metadata = self.copy(tenant, source, destination)
            self._backend.delete(source)
            return metadata

    def list(
        self,
        tenant: str,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 100,
        continuation_token: str | None = None,
    ) -> ListPage:
        """List objects with optional delimiter grouping and opaque pagination."""

        self._ensure_tenant_quota(tenant)
        normalized_prefix = validate_relative_prefix(prefix)
        if delimiter is not None:
            if not isinstance(delimiter, str) or len(delimiter) != 1:
                raise StorageValidationError("delimiter must be a single character")
            if delimiter in {"/", "\\"} and delimiter == "\\":
                raise StorageValidationError("delimiter '\\' is not supported")
        if isinstance(max_keys, bool) or not isinstance(max_keys, int):
            raise StorageValidationError("max_keys must be an integer")
        if max_keys < 1 or max_keys > MAX_PAGE_SIZE:
            raise StorageValidationError(
                "max_keys out of bounds",
                details={"max_keys": max_keys, "max": MAX_PAGE_SIZE},
            )
        start_after = (
            self._decode_token(tenant, normalized_prefix, delimiter, continuation_token)
            if continuation_token is not None
            else None
        )
        full_prefix = f"tenants/{tenant}/{normalized_prefix}"
        candidates = [
            item
            for item in self._backend.list(tenant=tenant, prefix=full_prefix)
            if not _is_internal_key(item.key)
        ]
        candidates.sort(key=lambda item: item.key.key)
        entries: list[tuple[str, ObjectMetadata | None]] = []
        seen_prefixes: set[str] = set()
        for item in candidates:
            if start_after is not None and item.key.key <= start_after:
                continue
            suffix = item.key.path[len(normalized_prefix) :]
            if delimiter is not None and delimiter in suffix:
                head, _, _ = suffix.partition(delimiter)
                common = f"{normalized_prefix}{head}{delimiter}"
                common_full = f"tenants/{tenant}/{common}"
                if start_after is not None and common_full <= start_after:
                    continue
                if common_full in seen_prefixes:
                    continue
                seen_prefixes.add(common_full)
                entries.append((common_full, None))
            else:
                entries.append((item.key.key, item))
        page_entries = entries[:max_keys]
        has_more = len(entries) > max_keys
        keys = tuple(item for _, item in page_entries if item is not None)
        common_prefixes = tuple(
            name.split("/", 2)[2]
            for name, item in page_entries
            if item is None
        )
        next_token = (
            self._encode_token(tenant, normalized_prefix, delimiter, page_entries[-1][0])
            if has_more and page_entries
            else None
        )
        return ListPage(
            keys=keys,
            common_prefixes=common_prefixes,
            next_token=next_token,
            truncated=has_more,
        )

    @staticmethod
    def _token_payload(
        tenant: str, prefix: str, delimiter: str | None, last_key: str
    ) -> dict[str, Any]:
        return {
            "v": 1,
            "tenant": tenant,
            "prefix": prefix,
            "delimiter": delimiter,
            "last": last_key,
        }

    def _encode_token(
        self,
        tenant: str,
        prefix: str,
        delimiter: str | None,
        last_key: str,
    ) -> str:
        raw = json.dumps(
            self._token_payload(tenant, prefix, delimiter, last_key),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def _decode_token(
        self,
        tenant: str,
        prefix: str,
        delimiter: str | None,
        token: str,
    ) -> str:
        if not isinstance(token, str) or not token:
            raise InvalidContinuationTokenError(str(token), reason="empty token")
        padded = token + "=" * (-len(token) % 4)
        try:
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            payload = json.loads(decoded.decode("utf-8"))
        except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
            raise InvalidContinuationTokenError(token, reason="malformed_token") from exc
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise InvalidContinuationTokenError(token, reason="unsupported_token")
        if payload.get("tenant") != tenant:
            raise InvalidContinuationTokenError(token, reason="tenant_mismatch")
        if payload.get("prefix") != prefix:
            raise InvalidContinuationTokenError(token, reason="prefix_mismatch")
        if payload.get("delimiter") != delimiter:
            raise InvalidContinuationTokenError(token, reason="delimiter_mismatch")
        last = payload.get("last")
        if not isinstance(last, str) or not last:
            raise InvalidContinuationTokenError(token, reason="missing_cursor")
        try:
            if last.endswith("/"):
                StorageKey.parse(last + "__listing_cursor__")
            else:
                StorageKey.parse(last)
        except InvalidStorageKeyError as exc:
            raise InvalidContinuationTokenError(token, reason="invalid_cursor") from exc
        return last

    @staticmethod
    def _canonical_signature_input(
        method: str, key: str, expires_at: int
    ) -> bytes:
        return f"{method}\n{key}\n{expires_at}".encode("utf-8")

    def _require_presign_secret(self) -> bytes:
        if not self._presign_secret:
            raise PresignError(
                "Presigning requires a configured secret",
                reason="missing_secret",
            )
        return self._presign_secret

    def presign(
        self,
        tenant: str,
        method: str,
        key: str | StorageKey,
        *,
        expires_in: int | None = None,
    ) -> PresignedUrl:
        """Generate an HMAC-SHA256 presigned URL descriptor."""

        storage_key = self._parse_tenant_key(tenant, key)
        normalized_method = method.upper() if isinstance(method, str) else ""
        if normalized_method not in {"GET", "PUT", "DELETE"}:
            raise PresignError(
                "Presigning supports GET, PUT, and DELETE only",
                reason="unsupported_method",
                method=str(method),
                key=storage_key.key,
            )
        ttl = self._presign_ttl_seconds if expires_in is None else expires_in
        if isinstance(ttl, bool) or not isinstance(ttl, int):
            raise StorageValidationError("expires_in must be an integer")
        if ttl < 1 or ttl > 7 * 86_400:
            raise StorageValidationError("expires_in out of bounds")
        secret = self._require_presign_secret()
        expires_at = self._now() + timedelta(seconds=ttl)
        epoch = int(expires_at.timestamp())
        signature = hmac.new(
            secret,
            self._canonical_signature_input(normalized_method, storage_key.key, epoch),
            hashlib.sha256,
        ).hexdigest()
        url = (
            f"{self._presign_base_url}/{storage_key.key}"
            f"?method={normalized_method}&expires={epoch}&signature={signature}"
        )
        return PresignedUrl(
            url=url,
            method=normalized_method,
            key=storage_key.key,
            expires_at=expires_at,
            signature=signature,
            expires_in=ttl,
        )

    def verify_presigned(
        self,
        tenant: str,
        method: str,
        key: str | StorageKey,
        signature: str,
        expires_at: int | datetime,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Verify a presigned request signature, method, and expiry."""

        storage_key = self._parse_tenant_key(tenant, key)
        normalized_method = method.upper() if isinstance(method, str) else str(method)
        secret = self._require_presign_secret()
        if isinstance(expires_at, datetime):
            epoch = int(normalize_utc(expires_at, field_name="expires_at").timestamp())
        elif isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise PresignError(
                "expires_at must be an integer epoch or datetime",
                reason="invalid_expiry",
                key=storage_key.key,
                method=normalized_method,
            )
        else:
            epoch = expires_at
        expected = hmac.new(
            secret,
            self._canonical_signature_input(normalized_method, storage_key.key, epoch),
            hashlib.sha256,
        ).hexdigest()
        provided = signature if isinstance(signature, str) else ""
        if not hmac.compare_digest(expected, provided.lower()):
            raise PresignError(
                "Presigned signature is invalid",
                reason="signature_mismatch",
                key=storage_key.key,
                method=normalized_method,
            )
        current = self._now() if now is None else normalize_utc(now, field_name="now")
        if current.timestamp() > epoch:
            raise PresignError(
                "Presigned URL has expired",
                reason="expired",
                key=storage_key.key,
                method=normalized_method,
            )
        return True

    def add_lifecycle_rule(self, tenant: str, rule: LifecycleRule) -> None:
        """Register a lifecycle rule for a tenant."""

        if not isinstance(rule, LifecycleRule):
            raise StorageValidationError("rule must be a LifecycleRule")
        self._ensure_tenant_quota(tenant)
        with self._lock:
            rules = self._lifecycle_rules.setdefault(tenant, [])
            rules.append(rule)

    def list_lifecycle_rules(self, tenant: str) -> tuple[LifecycleRule, ...]:
        """Return registered lifecycle rules for a tenant."""

        with self._lock:
            return tuple(self._lifecycle_rules.get(tenant, ()))

    def run_lifecycle(self, now: datetime | None = None) -> tuple[LifecycleResult, ...]:
        """Evaluate lifecycle rules for all tenants and apply resulting actions."""

        timestamp = self._now() if now is None else normalize_utc(now, field_name="now")
        results: list[LifecycleResult] = []
        with self._lock:
            for tenant in sorted(self._lifecycle_rules):
                rules = sorted(
                    self._lifecycle_rules[tenant],
                    key=lambda item: len(item.prefix),
                    reverse=True,
                )
                items = [
                    item
                    for item in self._backend.list(tenant=tenant)
                    if not _is_internal_key(item.key)
                ]
                known = {item.key.key for item in items}
                imported = [
                    metadata
                    for key, metadata in self._imported_metadata.items()
                    if metadata.key.tenant == tenant and key not in known
                ]
                items.extend(imported)
                known.update(item.key.key for item in imported)
                for metadata in sorted(items, key=lambda entry: entry.key.key):
                    rule = next(
                        (
                            candidate
                            for candidate in rules
                            if metadata.key.path.startswith(candidate.prefix)
                        ),
                        None,
                    )
                    if rule is None:
                        continue
                    age = timestamp - metadata.created_at
                    if (
                        rule.expire_after_days is not None
                        and age >= timedelta(days=rule.expire_after_days)
                    ):
                        deleted = self._backend.delete(metadata.key)
                        if deleted:
                            results.append(
                                LifecycleResult(
                                    action=LifecycleAction.EXPIRE,
                                    key=metadata.key,
                                    timestamp=timestamp,
                                    previous_storage_class=metadata.storage_class,
                                    new_storage_class=None,
                                )
                            )
                        continue
                    if (
                        rule.transition_after_days is not None
                        and metadata.storage_class is not rule.target_storage_class
                        and age >= timedelta(days=rule.transition_after_days)
                    ):
                        if self._backend.exists(metadata.key):
                            payload = self._backend.get(metadata.key)
                            updated = self._backend.put(
                                metadata.key,
                                payload,
                                content_type=metadata.content_type,
                                custom_metadata=dict(metadata.custom_metadata),
                                storage_class=rule.target_storage_class,
                                now=timestamp,
                            )
                        else:
                            updated = replace(
                                metadata,
                                storage_class=rule.target_storage_class,
                                updated_at=timestamp,
                            )
                            self._imported_metadata[metadata.key.key] = updated
                        results.append(
                            LifecycleResult(
                                action=LifecycleAction.TRANSITION,
                                key=updated.key,
                                timestamp=timestamp,
                                previous_storage_class=metadata.storage_class,
                                new_storage_class=updated.storage_class,
                            )
                        )
        return tuple(results)

    def export_state(self) -> dict[str, Any]:
        """Export metadata and configuration (never object bytes) as JSON data."""

        with self._lock:
            quotas = {
                tenant: quota.to_dict()
                for tenant, quota in sorted(self._quotas.items())
            }
            rules = {
                tenant: [rule.to_dict() for rule in tenant_rules]
                for tenant, tenant_rules in sorted(self._lifecycle_rules.items())
            }
            objects = [
                metadata.to_dict()
                for metadata in self._backend.list()
                if not _is_internal_key(metadata.key)
            ]
            present = {item["key"] for item in objects}
            for key, metadata in sorted(self._imported_metadata.items()):
                if key not in present:
                    objects.append(metadata.to_dict())
        return {
            "format": STATE_FORMAT,
            "version": STATE_VERSION,
            "quotas": quotas,
            "default_quota": self._default_quota.to_dict(),
            "lifecycle_rules": rules,
            "objects": objects,
        }

    def export_state_json(self, *, indent: int | None = None) -> str:
        """Serialize exported state to JSON text."""

        return json.dumps(
            self.export_state(),
            ensure_ascii=False,
            sort_keys=True,
            indent=indent,
            allow_nan=False,
        )

    def import_state(self, payload: Mapping[str, Any] | str) -> int:
        """Import metadata and quota/lifecycle config, returning object count."""

        if isinstance(payload, str):
            try:
                loaded = json.loads(payload)
            except json.JSONDecodeError as exc:
                raise StorageSerializationError("State payload is not valid JSON") from exc
        else:
            loaded = payload
        if not isinstance(loaded, Mapping):
            raise StorageSerializationError("State payload must be a mapping")
        allowed = {
            "format",
            "version",
            "quotas",
            "default_quota",
            "lifecycle_rules",
            "objects",
        }
        unknown = set(loaded) - allowed
        if unknown:
            raise StorageSerializationError(
                "State payload has unknown fields",
                details={"unknown": sorted(unknown)},
            )
        if loaded.get("format") != STATE_FORMAT:
            raise StorageSerializationError(
                "Unsupported storage state format",
                details={"format": loaded.get("format")},
            )
        if loaded.get("version") != STATE_VERSION:
            raise StorageSerializationError(
                "Unsupported storage state version",
                details={"version": loaded.get("version")},
            )
        raw_quotas = loaded.get("quotas", {})
        raw_default = loaded.get("default_quota", {})
        raw_rules = loaded.get("lifecycle_rules", {})
        raw_objects = loaded.get("objects", [])
        if not isinstance(raw_quotas, Mapping):
            raise StorageSerializationError("quotas must be a mapping")
        if not isinstance(raw_rules, Mapping):
            raise StorageSerializationError("lifecycle_rules must be a mapping")
        if not isinstance(raw_objects, list):
            raise StorageSerializationError("objects must be a list")
        default_quota = TenantQuota.from_dict(raw_default)
        quotas: dict[str, TenantQuota] = {}
        for tenant, raw_quota in raw_quotas.items():
            if not isinstance(tenant, str):
                raise StorageSerializationError("quota tenants must be strings")
            StorageKey.parse(f"tenants/{tenant}/quota-check")
            quotas[tenant] = TenantQuota.from_dict(raw_quota)
        rules: dict[str, list[LifecycleRule]] = {}
        for tenant, raw_tenant_rules in raw_rules.items():
            if not isinstance(tenant, str):
                raise StorageSerializationError("lifecycle tenants must be strings")
            StorageKey.parse(f"tenants/{tenant}/rule-check")
            if not isinstance(raw_tenant_rules, list):
                raise StorageSerializationError(
                    "lifecycle rules per tenant must be a list"
                )
            rules[tenant] = [LifecycleRule.from_dict(item) for item in raw_tenant_rules]
        objects = [ObjectMetadata.from_dict(item) for item in raw_objects]
        with self._lock:
            self._default_quota = default_quota
            self._quotas = quotas
            self._lifecycle_rules = rules
            self._imported_metadata = {item.key.key: item for item in objects}
            return len(objects)


__all__ = [
    "DEFAULT_LIFECYCLE_DAYS",
    "EXPORT_VERSION",
    "MAX_PAGE_SIZE",
    "STATE_FORMAT",
    "STATE_VERSION",
    "LifecycleAction",
    "LifecycleResult",
    "LifecycleRule",
    "ListPage",
    "PresignedUrl",
    "StorageService",
    "TenantQuota",
    "TenantUsage",
]

"""Structured errors raised by the FlowForge storage package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class StorageError(FlowForgeError):
    """Base class for all object-storage failures."""

    code = "STORAGE_ERROR"


class StorageValidationError(StorageError, ValueError):
    """Raised when storage input or configuration is invalid."""

    code = "STORAGE_VALIDATION_ERROR"


class StorageSerializationError(StorageError):
    """Raised when storage state cannot be serialized or deserialized."""

    code = "STORAGE_SERIALIZATION_ERROR"


class StorageObjectNotFoundError(StorageError):
    """Raised when an operation targets an object that does not exist."""

    code = "STORAGE_OBJECT_NOT_FOUND"

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"Storage object {key!r} was not found",
            details={"key": key},
        )


class InvalidStorageKeyError(StorageError, ValueError):
    """Raised when a storage key fails validation or path safety checks."""

    code = "INVALID_STORAGE_KEY"

    def __init__(self, key: object, *, reason: str) -> None:
        self.key = key
        self.reason = reason
        rendered = key if isinstance(key, str) else repr(key)
        super().__init__(
            f"Invalid storage key {rendered!r}: {reason}",
            details={"key": rendered, "reason": reason},
        )


class QuotaExceededError(StorageError):
    """Raised when a tenant quota would be exceeded by a write."""

    code = "STORAGE_QUOTA_EXCEEDED"

    def __init__(
        self,
        *,
        tenant: str,
        resource: str,
        limit: int,
        current: int,
        requested: int,
        projected: int,
    ) -> None:
        self.tenant = tenant
        self.resource = resource
        self.limit = limit
        self.current = current
        self.requested = requested
        self.projected = projected
        super().__init__(
            f"Tenant {tenant!r} {resource} quota exceeded: "
            f"limit {limit}, current {current}, requested {requested}, "
            f"projected {projected}",
            details={
                "tenant": tenant,
                "resource": resource,
                "limit": limit,
                "current": current,
                "requested": requested,
                "projected": projected,
            },
        )


class ChecksumMismatchError(StorageError):
    """Raised when a payload checksum does not match the expected digest."""

    code = "STORAGE_CHECKSUM_MISMATCH"

    def __init__(self, key: str, *, expected: str, actual: str) -> None:
        self.key = key
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Checksum mismatch for {key!r}: expected {expected}, got {actual}",
            details={"key": key, "expected": expected, "actual": actual},
        )


class UploadStateError(StorageError):
    """Base class for multipart upload state and part failures."""

    code = "STORAGE_UPLOAD_STATE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        session_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.session_id = session_id
        payload: dict[str, Any] = dict(details or {})
        if session_id is not None:
            payload["session_id"] = session_id
        super().__init__(message, details=payload)


class UploadSessionNotFoundError(UploadStateError):
    """Raised when a multipart upload session does not exist."""

    code = "STORAGE_UPLOAD_NOT_FOUND"

    def __init__(self, session_id: str) -> None:
        super().__init__(
            f"Upload session {session_id!r} was not found",
            session_id=session_id,
            details={"reason": "not_found"},
        )


class UploadSessionExpiredError(UploadStateError):
    """Raised when an operation targets an expired upload session."""

    code = "STORAGE_UPLOAD_EXPIRED"

    def __init__(self, session_id: str, *, expires_at: str) -> None:
        super().__init__(
            f"Upload session {session_id!r} expired at {expires_at}",
            session_id=session_id,
            details={"reason": "expired", "expires_at": expires_at},
        )


class InvalidUploadPartError(UploadStateError):
    """Raised when a multipart upload part is out of bounds or wrongly sized."""

    code = "STORAGE_INVALID_UPLOAD_PART"

    def __init__(
        self,
        message: str,
        *,
        session_id: str | None = None,
        part_number: int | None = None,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.part_number = part_number
        self.reason = reason
        payload: dict[str, Any] = dict(details or {})
        payload["reason"] = reason
        if part_number is not None:
            payload["part_number"] = part_number
        super().__init__(message, session_id=session_id, details=payload)


class UploadIncompleteError(UploadStateError):
    """Raised when a multipart upload cannot be completed as-is."""

    code = "STORAGE_UPLOAD_INCOMPLETE"

    def __init__(
        self,
        session_id: str,
        *,
        reason: str,
        missing_parts: tuple[int, ...] = (),
        expected_size: int | None = None,
        actual_size: int | None = None,
    ) -> None:
        self.reason = reason
        self.missing_parts = missing_parts
        self.expected_size = expected_size
        self.actual_size = actual_size
        details: dict[str, Any] = {"reason": reason}
        if missing_parts:
            details["missing_parts"] = list(missing_parts)
        if expected_size is not None:
            details["expected_size"] = expected_size
        if actual_size is not None:
            details["actual_size"] = actual_size
        super().__init__(
            f"Upload session {session_id!r} is incomplete: {reason}",
            session_id=session_id,
            details=details,
        )


class PresignError(StorageError):
    """Raised when presigned URL generation or verification fails."""

    code = "STORAGE_PRESIGN_ERROR"

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        key: str | None = None,
        method: str | None = None,
    ) -> None:
        self.reason = reason
        self.key = key
        self.method = method
        details: dict[str, Any] = {"reason": reason}
        if key is not None:
            details["key"] = key
        if method is not None:
            details["method"] = method
        super().__init__(message, details=details)


class InvalidContinuationTokenError(StorageError):
    """Raised when a listing continuation token is malformed or invalid."""

    code = "STORAGE_INVALID_CONTINUATION_TOKEN"

    def __init__(self, token: str, *, reason: str) -> None:
        self.token = token
        self.reason = reason
        super().__init__(
            f"Invalid continuation token {token!r}: {reason}",
            details={"token": token, "reason": reason},
        )


class CrossTenantOperationError(StorageError):
    """Raised when copy or move crosses a tenant boundary."""

    code = "STORAGE_CROSS_TENANT_OPERATION"

    def __init__(self, *, source_tenant: str, destination_tenant: str) -> None:
        self.source_tenant = source_tenant
        self.destination_tenant = destination_tenant
        super().__init__(
            f"Cannot copy or move between tenants {source_tenant!r} and "
            f"{destination_tenant!r}",
            details={
                "source_tenant": source_tenant,
                "destination_tenant": destination_tenant,
            },
        )


__all__ = [
    "ChecksumMismatchError",
    "CrossTenantOperationError",
    "InvalidContinuationTokenError",
    "InvalidStorageKeyError",
    "InvalidUploadPartError",
    "PresignError",
    "QuotaExceededError",
    "StorageError",
    "StorageObjectNotFoundError",
    "StorageSerializationError",
    "StorageValidationError",
    "UploadIncompleteError",
    "UploadSessionExpiredError",
    "UploadSessionNotFoundError",
    "UploadStateError",
]

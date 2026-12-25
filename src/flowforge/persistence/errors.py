"""Structured errors raised by persistence adapters and secret vaults."""

from __future__ import annotations

from ..domain.errors import FlowForgeError


class PersistenceError(FlowForgeError):
    """Base class for persistence and secret-vault failures."""

    code = "PERSISTENCE_ERROR"


class VersionConflictError(PersistenceError):
    """Raised when an optimistic concurrency check fails."""

    code = "VERSION_CONFLICT"

    def __init__(
        self,
        record_id: str,
        *,
        expected_version: int,
        actual_version: int,
        repository: str,
    ) -> None:
        self.record_id = record_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.repository = repository
        super().__init__(
            f"Version conflict for {record_id!r} in {repository}: "
            f"expected {expected_version}, actual {actual_version}",
            details={
                "record_id": record_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
                "repository": repository,
            },
        )


class DuplicateRecordError(PersistenceError):
    """Raised when a unique record identifier already exists."""

    code = "DUPLICATE_RECORD"

    def __init__(self, record_id: str, *, collection: str) -> None:
        self.record_id = record_id
        self.collection = collection
        super().__init__(
            f"Record {record_id!r} already exists in {collection}",
            details={"record_id": record_id, "collection": collection},
        )


class RecordNotFoundError(PersistenceError):
    """Raised when an operation targets a missing record."""

    code = "RECORD_NOT_FOUND"

    def __init__(self, record_id: str, *, collection: str) -> None:
        self.record_id = record_id
        self.collection = collection
        super().__init__(
            f"Record {record_id!r} was not found in {collection}",
            details={"record_id": record_id, "collection": collection},
        )


class SecretVaultError(PersistenceError):
    """Base class for secret-vault failures that never contain secret values."""

    code = "SECRET_VAULT_ERROR"


class SecretNotFoundError(SecretVaultError):
    """Raised when a referenced secret does not exist in the vault."""

    code = "SECRET_NOT_FOUND"

    def __init__(self, reference: str) -> None:
        self.reference = reference
        super().__init__(
            f"Secret reference {reference!r} was not found",
            details={"reference": reference},
        )


class SecretResolutionError(SecretVaultError):
    """Raised when a ``secret://`` reference is malformed or unsupported."""

    code = "SECRET_RESOLUTION_ERROR"

    def __init__(self, *, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f"Unable to resolve secret reference: {reason}",
            details={"reason": reason},
        )

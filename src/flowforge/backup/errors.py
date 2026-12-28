"""Structured errors for FlowForge backup and restore operations."""

from __future__ import annotations

from typing import Any

from ..domain.errors import FlowForgeError


class BackupError(FlowForgeError):
    """Base class for backup and restore failures."""

    code = "BACKUP_ERROR"


class BackupValidationError(BackupError, ValueError):
    """Raised when backup or restore input is invalid."""

    code = "BACKUP_VALIDATION_ERROR"


class BackupIntegrityError(BackupError):
    """Raised when a backup package fails integrity verification."""

    code = "BACKUP_INTEGRITY_ERROR"


class BackupVersionError(BackupError):
    """Raised when a backup package uses an unsupported format or version."""

    code = "BACKUP_VERSION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        supported_version: int,
        actual_version: object,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.supported_version = supported_version
        self.actual_version = actual_version
        payload: dict[str, Any] = {
            "supported_version": supported_version,
            "actual_version": actual_version,
        }
        if details:
            payload.update(details)
        super().__init__(message, details=payload)


class BackupRestoreConflictError(BackupError):
    """Raised when restore conflicts cannot be resolved by the chosen policy."""

    code = "BACKUP_RESTORE_CONFLICT"

    def __init__(
        self,
        *,
        section: str,
        record_id: str,
        policy: str,
    ) -> None:
        self.section = section
        self.record_id = record_id
        self.policy = policy
        super().__init__(
            f"Restore conflict for {section} record {record_id!r} under policy {policy!r}",
            details={
                "section": section,
                "record_id": record_id,
                "policy": policy,
            },
        )


class BackupAtomicityError(BackupError):
    """Raised when a restore failure cannot be rolled back safely."""

    code = "BACKUP_ATOMICITY_ERROR"


__all__ = [
    "BackupAtomicityError",
    "BackupError",
    "BackupIntegrityError",
    "BackupRestoreConflictError",
    "BackupValidationError",
    "BackupVersionError",
]

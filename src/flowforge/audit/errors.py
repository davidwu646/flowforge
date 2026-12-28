"""Structured errors for immutable audit logs and hash-chain verification."""

from __future__ import annotations

from typing import Any

from ..domain.errors import FlowForgeError, SerializationError, ValidationError


class AuditError(FlowForgeError):
    """Base class for audit-log failures."""

    code = "AUDIT_ERROR"


class AuditValidationError(ValidationError, AuditError):
    """Raised when an audit event or query receives invalid input."""

    code = "AUDIT_VALIDATION_ERROR"


class AuditSerializationError(SerializationError, AuditError):
    """Raised when an audit event dictionary cannot be deserialized safely."""

    code = "AUDIT_SERIALIZATION_ERROR"


class AuditChainError(AuditError):
    """Raised when an audit hash chain fails verification."""

    code = "AUDIT_CHAIN_BROKEN"

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        sequence: int | None,
        index: int | None = None,
        event_id: str | None = None,
        expected: str | None = None,
        actual: str | None = None,
        expected_sequence: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.sequence = sequence
        self.index = index
        self.event_id = event_id
        self.expected = expected
        self.actual = actual
        self.expected_sequence = expected_sequence
        payload: dict[str, Any] = {
            "reason": reason,
            "sequence": sequence,
            "index": index,
            "event_id": event_id,
        }
        if expected_sequence is not None:
            payload["expected_sequence"] = expected_sequence
        if expected is not None:
            payload["expected"] = expected
        if actual is not None:
            payload["actual"] = actual
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class AuditExportError(AuditError):
    """Raised when an audit chain cannot be exported or serialized safely."""

    code = "AUDIT_EXPORT_ERROR"


class AuditImportError(AuditError):
    """Raised when an audit export conflicts with the target chain."""

    code = "AUDIT_IMPORT_ERROR"


class AuditArchiveError(AuditError):
    """Raised when audit archive storage or retention fails."""

    code = "AUDIT_ARCHIVE_ERROR"


class AuditArchiveIntegrityError(AuditArchiveError):
    """Raised when an audit archive manifest or segment is invalid."""

    code = "AUDIT_ARCHIVE_INTEGRITY_ERROR"

"""Structured errors raised by the FlowForge privacy and compliance toolkit."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class PrivacyError(FlowForgeError):
    """Base class for privacy, retention, subject, and consent failures."""

    code = "PRIVACY_ERROR"


class PrivacyValidationError(ValidationError, PrivacyError):
    """Raised when privacy inputs, policies, or configuration are invalid."""

    code = "PRIVACY_VALIDATION_ERROR"


class PrivacySerializationError(PrivacyValidationError):
    """Raised when privacy state or exported data cannot be serialized safely."""

    code = "PRIVACY_SERIALIZATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        value: object | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        payload: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            payload["field"] = field
        if value is not None:
            payload["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=payload)


class InvalidPolicyError(PrivacyValidationError):
    """Raised when a retention policy or purpose definition is invalid."""

    code = "PRIVACY_INVALID_POLICY"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        value: object | None = None,
        category: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.category = category
        payload: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            payload["field"] = field
        if category is not None:
            payload["category"] = category
        if value is not None:
            payload["value"] = value if isinstance(value, str) else repr(value)
        super().__init__(message, details=payload)


class UnknownSubjectError(PrivacyError):
    """Raised when an operation targets a subject with no known data."""

    code = "PRIVACY_UNKNOWN_SUBJECT"

    def __init__(
        self,
        subject_id: str,
        *,
        operation: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.operation = operation
        payload: dict[str, Any] = {"subject_id": subject_id}
        if operation is not None:
            payload["operation"] = operation
        if details is not None:
            payload.update(details)
        super().__init__(
            f"Unknown subject {subject_id!r}"
            + (f" for {operation}" if operation is not None else ""),
            details=payload,
        )


class UnknownCategoryError(PrivacyError):
    """Raised when a data category has no registered retention policy."""

    code = "PRIVACY_UNKNOWN_CATEGORY"

    def __init__(
        self,
        category: str,
        *,
        operation: str | None = None,
        record_id: str | None = None,
        known: Sequence[str] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.category = category
        self.operation = operation
        self.record_id = record_id
        self.known = tuple(known)
        payload: dict[str, Any] = {"category": category, "known_categories": list(self.known)}
        if operation is not None:
            payload["operation"] = operation
        if record_id is not None:
            payload["record_id"] = record_id
        if details is not None:
            payload.update(details)
        super().__init__(
            f"Unknown privacy data category {category!r}"
            + (f" for {operation}" if operation is not None else ""),
            details=payload,
        )


class UnknownSourceError(PrivacyError):
    """Raised when a subject registry operation targets an unknown source."""

    code = "PRIVACY_UNKNOWN_SOURCE"

    def __init__(self, source: str, *, operation: str | None = None) -> None:
        self.source = source
        self.operation = operation
        payload: dict[str, Any] = {"source": source}
        if operation is not None:
            payload["operation"] = operation
        super().__init__(
            f"Unknown data source {source!r}"
            + (f" for {operation}" if operation is not None else ""),
            details=payload,
        )


class DuplicateSourceError(PrivacyError):
    """Raised when a subject registry source name is registered twice."""

    code = "PRIVACY_DUPLICATE_SOURCE"

    def __init__(self, source: str) -> None:
        self.source = source
        super().__init__(
            f"Data source {source!r} is already registered",
            details={"source": source},
        )


class PrivacyExportError(PrivacyError):
    """Raised when subject data cannot be exported or serialized safely."""

    code = "PRIVACY_EXPORT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        subject_id: str | None = None,
        source: str | None = None,
        reason: str | None = None,
        error_type: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.source = source
        self.reason = reason
        self.error_type = error_type
        payload: dict[str, Any] = {}
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if source is not None:
            payload["source"] = source
        if reason is not None:
            payload["reason"] = reason
        if error_type is not None:
            payload["error_type"] = error_type
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class PrivacyErasureError(PrivacyError):
    """Base class for subject erasure failures."""

    code = "PRIVACY_ERASURE_ERROR"


class ErasureBlockedError(PrivacyErasureError):
    """Raised when legal holds prevent all or requested erasure work."""

    code = "PRIVACY_ERASURE_BLOCKED"

    def __init__(
        self,
        subject_id: str,
        *,
        sources: Sequence[str] = (),
        reason: str = "legal_hold",
        certificate_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.sources = tuple(sources)
        self.reason = reason
        self.certificate_id = certificate_id
        payload: dict[str, Any] = {
            "subject_id": subject_id,
            "sources": list(self.sources),
            "reason": reason,
        }
        if certificate_id is not None:
            payload["certificate_id"] = certificate_id
        if details is not None:
            payload.update(details)
        super().__init__(
            f"Erasure for subject {subject_id!r} is blocked: {reason}",
            details=payload,
        )


class CertificateNotFoundError(PrivacyError):
    """Raised when an erasure certificate ID cannot be found."""

    code = "PRIVACY_CERTIFICATE_NOT_FOUND"

    def __init__(self, certificate_id: str) -> None:
        self.certificate_id = certificate_id
        super().__init__(
            f"Erasure certificate {certificate_id!r} was not found",
            details={"certificate_id": certificate_id},
        )


class ConsentError(PrivacyError):
    """Base class for consent registry and receipt failures."""

    code = "PRIVACY_CONSENT_ERROR"


class ConsentValidationError(PrivacyValidationError, ConsentError):
    """Raised when a purpose, consent event, or receipt input is invalid."""

    code = "PRIVACY_CONSENT_VALIDATION_ERROR"


class UnknownPurposeError(ConsentValidationError):
    """Raised when a consent operation references an unknown purpose."""

    code = "PRIVACY_UNKNOWN_PURPOSE"

    def __init__(self, purpose_id: str, *, operation: str | None = None) -> None:
        self.purpose_id = purpose_id
        self.operation = operation
        payload: dict[str, Any] = {"purpose_id": purpose_id}
        if operation is not None:
            payload["operation"] = operation
        super().__init__(
            f"Unknown consent purpose {purpose_id!r}"
            + (f" for {operation}" if operation is not None else ""),
            details=payload,
        )


class ConsentRequiredError(ConsentError):
    """Raised when a required purpose has not been granted for a subject."""

    code = "PRIVACY_CONSENT_REQUIRED"

    def __init__(self, subject_id: str, purpose_id: str) -> None:
        self.subject_id = subject_id
        self.purpose_id = purpose_id
        super().__init__(
            f"Consent purpose {purpose_id!r} is required for subject {subject_id!r}",
            details={"subject_id": subject_id, "purpose_id": purpose_id},
        )

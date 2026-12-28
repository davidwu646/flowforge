"""Structured errors raised by credential management operations."""

from __future__ import annotations

from datetime import datetime

from ..domain.errors import FlowForgeError, ValidationError


class CredentialError(FlowForgeError):
    """Base class for credential-management failures."""

    code = "CREDENTIAL_ERROR"


class CredentialValidationError(ValidationError, CredentialError):
    """Raised when credential metadata, fields, or operation input is invalid."""

    code = "CREDENTIAL_VALIDATION_ERROR"


class CredentialNotFoundError(CredentialError):
    """Raised when a credential name does not exist."""

    code = "CREDENTIAL_NOT_FOUND"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Credential {name!r} was not found", details={"name": name})


class CredentialAlreadyExistsError(CredentialError):
    """Raised when creating a credential whose name is already registered."""

    code = "CREDENTIAL_ALREADY_EXISTS"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Credential {name!r} already exists", details={"name": name})


class CredentialConflictError(CredentialError):
    """Raised when optimistic concurrency detects a stale revision."""

    code = "CREDENTIAL_CONFLICT"

    def __init__(
        self,
        name: str,
        *,
        expected_revision: int,
        actual_revision: int,
    ) -> None:
        self.name = name
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"Credential {name!r} was modified concurrently",
            details={
                "name": name,
                "expected_revision": expected_revision,
                "actual_revision": actual_revision,
            },
        )


class CredentialVersionError(CredentialError):
    """Base class for errors involving a specific credential version."""

    code = "CREDENTIAL_VERSION_ERROR"

    def __init__(self, name: str, version: int, *, reason: str) -> None:
        self.name = name
        self.version = version
        self.reason = reason
        super().__init__(
            f"Credential {name!r} version {version} is {reason.replace('_', ' ')}",
            details={"name": name, "version": version, "reason": reason},
        )


class CredentialVersionNotFoundError(CredentialVersionError):
    """Raised when a requested credential version does not exist."""

    code = "CREDENTIAL_VERSION_NOT_FOUND"

    def __init__(self, name: str, version: int) -> None:
        super().__init__(name, version, reason="not_found")


class CredentialVersionRetiredError(CredentialVersionError):
    """Raised when a previous credential version is no longer usable."""

    code = "CREDENTIAL_VERSION_RETIRED"

    def __init__(self, name: str, version: int, *, reason: str = "retired") -> None:
        super().__init__(name, version, reason=reason)


class CredentialExpiredError(CredentialError):
    """Raised when resolving a credential whose expiry time has passed."""

    code = "CREDENTIAL_EXPIRED"

    def __init__(self, name: str, version: int, expires_at: datetime) -> None:
        self.name = name
        self.version = version
        self.expires_at = expires_at
        super().__init__(
            f"Credential {name!r} version {version} has expired",
            details={
                "name": name,
                "version": version,
                "expires_at": expires_at.isoformat(),
            },
        )


class CredentialResolutionError(CredentialError):
    """Raised when a credential reference or field cannot be resolved safely."""

    code = "CREDENTIAL_RESOLUTION_ERROR"

    def __init__(
        self,
        *,
        reason: str,
        name: str | None = None,
        field: str | None = None,
    ) -> None:
        self.reason = reason
        self.name = name
        self.field = field
        details: dict[str, object] = {"reason": reason}
        if name is not None:
            details["name"] = name
        if field is not None:
            details["field"] = field
        super().__init__(
            f"Unable to resolve credential reference: {reason}",
            details=details,
        )


class CredentialVaultError(CredentialError):
    """Raised when the backing secret vault cannot complete an operation."""

    code = "CREDENTIAL_VAULT_ERROR"

    def __init__(
        self,
        *,
        reason: str,
        name: str | None = None,
        version: int | None = None,
    ) -> None:
        self.reason = reason
        self.name = name
        self.version = version
        details: dict[str, object] = {"reason": reason}
        if name is not None:
            details["name"] = name
        if version is not None:
            details["version"] = version
        super().__init__(f"Credential vault operation failed: {reason}", details=details)


class CredentialRepositoryError(CredentialError):
    """Raised when the metadata repository fails without leaking payloads."""

    code = "CREDENTIAL_REPOSITORY_ERROR"

    def __init__(self, *, reason: str, name: str | None = None) -> None:
        self.reason = reason
        self.name = name
        details: dict[str, object] = {"reason": reason}
        if name is not None:
            details["name"] = name
        super().__init__(
            f"Credential repository operation failed: {reason}",
            details=details,
        )


class CredentialAuditError(CredentialError):
    """Raised when a credential audit event cannot be recorded."""

    code = "CREDENTIAL_AUDIT_ERROR"

    def __init__(self) -> None:
        super().__init__("Unable to record credential audit event")


__all__ = [
    "CredentialAlreadyExistsError",
    "CredentialAuditError",
    "CredentialConflictError",
    "CredentialError",
    "CredentialExpiredError",
    "CredentialNotFoundError",
    "CredentialRepositoryError",
    "CredentialResolutionError",
    "CredentialValidationError",
    "CredentialVaultError",
    "CredentialVersionError",
    "CredentialVersionNotFoundError",
    "CredentialVersionRetiredError",
]

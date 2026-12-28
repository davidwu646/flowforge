"""Structured errors raised by FlowForge API-key authentication."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class AuthError(FlowForgeError):
    """Base class for authentication and authorization failures."""

    code = "AUTH_ERROR"


class InvalidApiKeyError(AuthError):
    """Raised when an API key is malformed or fails verification.

    Error messages and details intentionally omit the supplied credential.
    """

    code = "INVALID_API_KEY"

    def __init__(self, *, reason: str = "invalid_api_key") -> None:
        self.reason = reason
        super().__init__(
            "Invalid API key",
            details={"reason": reason},
        )


class ApiKeyNotFoundError(AuthError):
    """Raised when metadata is requested for an unknown key identifier."""

    code = "API_KEY_NOT_FOUND"

    def __init__(self, key_id: str) -> None:
        self.key_id = key_id
        super().__init__(
            f"API key {key_id!r} was not found",
            details={"key_id": key_id},
        )


class PrincipalNotFoundError(AuthError):
    """Raised when an operation references an unknown principal."""

    code = "PRINCIPAL_NOT_FOUND"

    def __init__(self, principal_id: str) -> None:
        self.principal_id = principal_id
        super().__init__(
            f"Principal {principal_id!r} was not found",
            details={"principal_id": principal_id},
        )


class ApiKeyExpiredError(InvalidApiKeyError):
    """Raised when a verified API key is past its expiry time."""

    code = "API_KEY_EXPIRED"

    def __init__(self, key_id: str) -> None:
        self.key_id = key_id
        self.reason = "expired"
        AuthError.__init__(
            self,
            f"API key {key_id!r} has expired",
            details={"key_id": key_id, "reason": "expired"},
        )


class ApiKeyRevokedError(InvalidApiKeyError):
    """Raised when a verified API key has been revoked."""

    code = "API_KEY_REVOKED"

    def __init__(self, key_id: str) -> None:
        self.key_id = key_id
        self.reason = "revoked"
        AuthError.__init__(
            self,
            f"API key {key_id!r} has been revoked",
            details={"key_id": key_id, "reason": "revoked"},
        )


class PrincipalDisabledError(InvalidApiKeyError):
    """Raised when the principal owning an API key is disabled."""

    code = "PRINCIPAL_DISABLED"

    def __init__(self, principal_id: str) -> None:
        self.principal_id = principal_id
        self.reason = "principal_disabled"
        AuthError.__init__(
            self,
            f"Principal {principal_id!r} is disabled",
            details={"principal_id": principal_id, "reason": "principal_disabled"},
        )


class InsufficientScopeError(AuthError):
    """Raised when a principal lacks a required scope."""

    code = "INSUFFICIENT_SCOPE"

    def __init__(self, required_scope: str) -> None:
        self.required_scope = required_scope
        super().__init__(
            f"Missing required scope {required_scope!r}",
            details={"required_scope": required_scope},
        )


class ScopeValidationError(ValidationError):
    """Raised when a scope name or scope collection is malformed."""

    code = "INVALID_SCOPE"


__all__ = [
    "ApiKeyExpiredError",
    "ApiKeyNotFoundError",
    "ApiKeyRevokedError",
    "AuthError",
    "InsufficientScopeError",
    "InvalidApiKeyError",
    "PrincipalNotFoundError",
    "PrincipalDisabledError",
    "ScopeValidationError",
]

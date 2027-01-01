"""Structured errors raised by FlowForge user identity management."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..domain.errors import FlowForgeError


def _violation_code(violation: object) -> str:
    code = getattr(violation, "code", None)
    if code is not None:
        return str(code)
    if isinstance(violation, Mapping):
        return str(violation.get("code", "unknown"))
    return str(violation)


def _violation_to_dict(violation: object) -> dict[str, Any]:
    to_dict = getattr(violation, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    if isinstance(violation, Mapping):
        return dict(violation)
    return {
        "code": _violation_code(violation),
        "message": str(getattr(violation, "message", "")),
    }


class IdentityError(FlowForgeError):
    """Base class for identity lifecycle failures."""

    code = "IDENTITY_ERROR"


class IdentityValidationError(IdentityError, ValueError):
    """Raised when identity input or stored state is malformed."""

    code = "IDENTITY_VALIDATION_ERROR"


class InvalidEmailError(IdentityValidationError):
    """Raised when an email address is malformed."""

    code = "INVALID_EMAIL"

    def __init__(self, email: object, *, reason: str = "invalid_format") -> None:
        self.email = email if isinstance(email, str) else repr(email)
        self.reason = reason
        super().__init__(
            f"Invalid email address: {reason}",
            details={"reason": reason},
        )


class WeakPasswordError(IdentityValidationError):
    """Raised when a password fails policy or password-history checks."""

    code = "WEAK_PASSWORD"

    def __init__(
        self,
        violations: Sequence[object],
        *,
        message: str | None = None,
    ) -> None:
        normalized = tuple(violations)
        self.violations = normalized
        self.codes = tuple(_violation_code(violation) for violation in normalized)
        super().__init__(
            message or "Password does not meet identity policy",
            details={
                "codes": list(self.codes),
                "violations": [_violation_to_dict(item) for item in normalized],
            },
        )


class DuplicateUserError(IdentityError):
    """Raised when a user id or normalized email already exists."""

    code = "DUPLICATE_USER"

    def __init__(self, email: str, *, user_id: str | None = None) -> None:
        self.email = email
        self.user_id = user_id
        details: dict[str, Any] = {"email": email}
        if user_id is not None:
            details["user_id"] = user_id
        super().__init__(
            f"User with email {email!r} already exists",
            details=details,
        )


class AuthenticationError(IdentityError):
    """Base class for failed authentication attempts."""

    code = "AUTHENTICATION_ERROR"


class InvalidCredentialsError(AuthenticationError):
    """Raised when supplied credentials are not valid."""

    code = "INVALID_CREDENTIALS"

    def __init__(self, *, reason: str = "invalid_credentials") -> None:
        self.reason = reason
        super().__init__(
            "Invalid email or password",
            details={"reason": reason},
        )


class UnknownUserError(InvalidCredentialsError):
    """Raised when an operation references an unknown user.

    Authentication callers receive a generic message so the error text does
    not leak whether the email exists.
    """

    code = "UNKNOWN_USER"

    def __init__(self, identifier: str, *, operation: str = "lookup") -> None:
        self.identifier = identifier
        self.operation = operation
        self.reason = "unknown_user"
        message = (
            "Invalid email or password"
            if operation == "authenticate"
            else "User was not found"
        )
        IdentityError.__init__(
            self,
            message,
            details={"reason": "unknown_user", "operation": operation},
        )


class AccountLockedError(IdentityError):
    """Raised when a user is locked out after repeated failed logins."""

    code = "ACCOUNT_LOCKED"

    def __init__(
        self,
        user_id: str,
        *,
        locked_until: datetime,
        retry_after_seconds: float = 0.0,
    ) -> None:
        self.user_id = user_id
        self.locked_until = locked_until
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            "Account is temporarily locked",
            details={
                "user_id": user_id,
                "locked_until": locked_until.isoformat(),
                "retry_after_seconds": retry_after_seconds,
            },
        )


class AccountDisabledError(AuthenticationError):
    """Raised when an inactive or disabled user attempts to authenticate."""

    code = "ACCOUNT_DISABLED"

    def __init__(self, user_id: str, *, status: str = "disabled") -> None:
        self.user_id = user_id
        self.status = status
        super().__init__(
            "Account is not active",
            details={"user_id": user_id, "status": status},
        )


class TokenError(IdentityError):
    """Base class for malformed, expired, or revoked tokens."""

    code = "TOKEN_ERROR"

    def __init__(self, message: str, *, token_type: str = "token", reason: str = "invalid_token", details: Mapping[str, Any] | None = None) -> None:
        self.token_type = token_type
        self.reason = reason
        merged: dict[str, Any] = {"token_type": token_type, "reason": reason}
        if details:
            merged.update(details)
        super().__init__(message, details=merged)


class InvalidTokenError(TokenError):
    """Raised when a token is malformed or unknown."""

    code = "INVALID_TOKEN"

    def __init__(self, *, token_type: str = "token", reason: str = "invalid_token", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"Invalid {token_type} token", token_type=token_type, reason=reason, details=details)


class TokenExpiredError(TokenError):
    """Raised when a token is past its expiry time."""

    code = "TOKEN_EXPIRED"

    def __init__(self, *, token_type: str = "token", reason: str = "expired", expired_at: datetime | None = None, details: Mapping[str, Any] | None = None) -> None:
        self.expired_at = expired_at
        merged = dict(details or {})
        if expired_at is not None:
            merged["expired_at"] = expired_at.isoformat()
        super().__init__(f"{token_type.capitalize()} token has expired", token_type=token_type, reason=reason, details=merged)


class TokenRevokedError(TokenError):
    """Raised when a token has been revoked."""

    code = "TOKEN_REVOKED"

    def __init__(self, *, token_type: str = "token", reason: str = "revoked", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{token_type.capitalize()} token has been revoked", token_type=token_type, reason=reason, details=details)


class SessionError(IdentityError):
    """Base class for session lifecycle failures."""

    code = "SESSION_ERROR"


class SessionNotFoundError(SessionError, InvalidTokenError):
    """Raised when a session identifier is unknown."""

    code = "SESSION_NOT_FOUND"

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.token_type = "session"
        self.reason = "not_found"
        IdentityError.__init__(
            self,
            "Session was not found",
            details={
                "session_id": session_id,
                "token_type": "session",
                "reason": "not_found",
            },
        )


class SessionExpiredError(SessionError, TokenExpiredError):
    """Raised when a session is past its idle or absolute expiry."""

    code = "SESSION_EXPIRED"

    def __init__(
        self,
        session_id: str,
        *,
        expired_at: datetime,
        reason: str = "expired",
    ) -> None:
        self.session_id = session_id
        self.token_type = "session"
        self.reason = reason
        self.expired_at = expired_at
        IdentityError.__init__(self, "Session has expired", details={"session_id": session_id, "token_type": "session", "reason": reason, "expired_at": expired_at.isoformat()})


class SessionRevokedError(SessionError, TokenRevokedError):
    """Raised when a session has been revoked."""

    code = "SESSION_REVOKED"

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.token_type = "session"
        self.reason = "revoked"
        IdentityError.__init__(self, "Session has been revoked", details={"session_id": session_id, "token_type": "session", "reason": "revoked"})


class SessionLimitError(SessionError):
    """Raised when a user exceeds the concurrent session limit."""

    code = "SESSION_LIMIT_EXCEEDED"

    def __init__(self, user_id: str, *, limit: int, active_count: int | None = None) -> None:
        self.user_id = user_id
        self.limit = limit
        self.active_count = active_count
        details: dict[str, Any] = {"user_id": user_id, "limit": limit}
        if active_count is not None:
            details["active_count"] = active_count
        super().__init__(f"Concurrent session limit of {limit} reached", details=details)


class SessionFingerprintMismatchError(SessionError):
    """Raised when strict session fingerprint binding rejects a mismatch."""

    code = "SESSION_FINGERPRINT_MISMATCH"

    def __init__(self, session_id: str, mismatches: Sequence[str], *, policy: str = "reject") -> None:
        normalized = tuple(mismatches)
        self.session_id = session_id
        self.mismatches = normalized
        self.policy = policy
        super().__init__(
            "Session fingerprint mismatch: " + ", ".join(normalized),
            details={
                "session_id": session_id,
                "mismatches": list(normalized),
                "policy": policy,
            },
        )


class InvitationError(IdentityError):
    """Base class for invitation lifecycle failures."""

    code = "INVITATION_ERROR"


class InvitationStateError(InvitationError):
    """Base class for invitations in an invalid lifecycle state."""

    code = "INVITATION_STATE_ERROR"


class InvitationNotFoundError(InvitationError, InvalidTokenError):
    """Raised when an invitation id or token is unknown."""

    code = "INVITATION_NOT_FOUND"

    def __init__(
        self,
        invitation_id: str | None = None,
        *,
        reason: str = "not_found",
    ) -> None:
        self.invitation_id = invitation_id
        self.token_type = "invitation"
        self.reason = reason
        IdentityError.__init__(
            self,
            "Invitation was not found",
            details={
                "invitation_id": invitation_id,
                "token_type": "invitation",
                "reason": reason,
            },
        )


class InvitationExpiredError(InvitationError, TokenExpiredError):
    """Raised when an invitation is past its expiry time."""

    code = "INVITATION_EXPIRED"

    def __init__(self, invitation_id: str, *, expired_at: datetime) -> None:
        self.invitation_id = invitation_id
        self.token_type = "invitation"
        self.reason = "expired"
        self.expired_at = expired_at
        IdentityError.__init__(
            self,
            "Invitation has expired",
            details={
                "invitation_id": invitation_id,
                "token_type": "invitation",
                "reason": "expired",
                "expired_at": expired_at.isoformat(),
            },
        )


class InvitationRevokedError(InvitationError, TokenRevokedError):
    """Raised when an invitation has been revoked."""

    code = "INVITATION_REVOKED"

    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        self.token_type = "invitation"
        self.reason = "revoked"
        IdentityError.__init__(
            self,
            "Invitation has been revoked",
            details={
                "invitation_id": invitation_id,
                "token_type": "invitation",
                "reason": "revoked",
            },
        )


class InvitationAlreadyAcceptedError(InvitationStateError):
    """Raised when an accepted invitation is used again."""

    code = "INVITATION_ALREADY_ACCEPTED"

    def __init__(self, invitation_id: str, *, accepted_at: datetime | None = None) -> None:
        self.invitation_id = invitation_id
        self.accepted_at = accepted_at
        details: dict[str, Any] = {"invitation_id": invitation_id}
        if accepted_at is not None:
            details["accepted_at"] = accepted_at.isoformat()
        super().__init__(
            "Invitation has already been accepted",
            details=details,
        )


class InvitationEmailMismatchError(InvitationError):
    """Raised when acceptance email does not match the invitation email."""

    code = "INVITATION_EMAIL_MISMATCH"

    def __init__(
        self,
        invitation_id: str,
        *,
        provided_email: str,
        expected_email: str,
    ) -> None:
        self.invitation_id = invitation_id
        self.provided_email = provided_email
        self.expected_email = expected_email
        super().__init__(
            "Invitation email does not match",
            details={
                "invitation_id": invitation_id,
                "provided_email": provided_email,
                "expected_email": expected_email,
            },
        )


class InvitationResendLimitError(InvitationError):
    """Raised when an invitation has been resent too many times."""

    code = "INVITATION_RESEND_LIMIT"

    def __init__(
        self,
        invitation_id: str,
        *,
        max_resends: int,
        resend_count: int,
    ) -> None:
        self.invitation_id = invitation_id
        self.max_resends = max_resends
        self.resend_count = resend_count
        super().__init__(
            "Invitation resend limit reached",
            details={
                "invitation_id": invitation_id,
                "max_resends": max_resends,
                "resend_count": resend_count,
            },
        )


class InvitationResendCooldownError(InvitationError):
    """Raised when an invitation is resent before the cooldown expires."""

    code = "INVITATION_RESEND_COOLDOWN"

    def __init__(
        self,
        invitation_id: str,
        *,
        retry_after_seconds: float,
    ) -> None:
        self.invitation_id = invitation_id
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            "Invitation resend cooldown is active",
            details={
                "invitation_id": invitation_id,
                "retry_after_seconds": retry_after_seconds,
            },
        )


class MfaError(IdentityError):
    """Base class for multi-factor authentication failures."""

    code = "MFA_ERROR"


class MfaRequiredError(MfaError):
    """Raised when authentication requires an MFA code."""

    code = "MFA_REQUIRED"

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        super().__init__(
            "Multi-factor authentication code is required",
            details={"user_id": user_id},
        )


class MfaNotEnabledError(MfaError):
    """Raised when MFA is not enrolled or not enabled for a user."""

    code = "MFA_NOT_ENABLED"

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        super().__init__(
            "MFA is not enabled for this user",
            details={"user_id": user_id},
        )


class MfaAlreadyEnabledError(MfaError):
    """Raised when MFA enrollment is attempted for an enabled user."""

    code = "MFA_ALREADY_ENABLED"

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        super().__init__(
            "MFA is already enabled for this user",
            details={"user_id": user_id},
        )


class InvalidMfaSecretError(MfaError):
    """Raised when a TOTP secret is not valid base32."""

    code = "INVALID_MFA_SECRET"

    def __init__(self, *, reason: str = "invalid_base32") -> None:
        self.reason = reason
        super().__init__(
            "Invalid MFA secret",
            details={"reason": reason},
        )


class InvalidMfaCodeError(MfaError):
    """Raised when a TOTP code is malformed, wrong, or replayed."""

    code = "INVALID_MFA_CODE"

    def __init__(self, user_id: str, *, reason: str = "invalid_code") -> None:
        self.user_id = user_id
        self.reason = reason
        super().__init__(
            "Invalid MFA code",
            details={"user_id": user_id, "reason": reason},
        )


class BackupCodeError(MfaError):
    """Base class for backup recovery code failures."""

    code = "BACKUP_CODE_ERROR"


class InvalidBackupCodeError(BackupCodeError):
    """Raised when a backup code is malformed, wrong, or already used."""

    code = "INVALID_BACKUP_CODE"

    def __init__(self, user_id: str, *, reason: str = "invalid_or_used") -> None:
        self.user_id = user_id
        self.reason = reason
        super().__init__(
            "Invalid backup code",
            details={"user_id": user_id, "reason": reason},
        )


class StateImportError(IdentityError):
    """Raised when exported identity state cannot be imported atomically."""

    code = "STATE_IMPORT_ERROR"

    def __init__(
        self,
        message: str = "Identity state failed validation",
        *,
        reason: str = "invalid_state",
        field: str | None = None,
    ) -> None:
        self.reason = reason
        self.field = field
        details: dict[str, Any] = {"reason": reason}
        if field is not None:
            details["field"] = field
        super().__init__(message, details=details)


__all__ = [
    "AccountDisabledError", "AccountLockedError", "AuthenticationError", "BackupCodeError",
    "DuplicateUserError", "IdentityError", "IdentityValidationError", "InvalidBackupCodeError",
    "InvalidCredentialsError", "InvalidEmailError", "InvalidMfaCodeError", "InvalidMfaSecretError",
    "InvalidTokenError", "InvitationAlreadyAcceptedError", "InvitationEmailMismatchError", "InvitationError",
    "InvitationExpiredError", "InvitationNotFoundError", "InvitationResendCooldownError", "InvitationResendLimitError",
    "InvitationRevokedError", "InvitationStateError", "MfaAlreadyEnabledError", "MfaError",
    "MfaNotEnabledError", "MfaRequiredError", "SessionError", "SessionExpiredError",
    "SessionFingerprintMismatchError", "SessionLimitError", "SessionNotFoundError", "SessionRevokedError",
    "StateImportError", "TokenError", "TokenExpiredError", "TokenRevokedError",
    "UnknownUserError", "WeakPasswordError",
]

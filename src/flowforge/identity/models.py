"""Immutable identity models, email normalization, and password policy."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._validation import (
    CONTROL_CHARACTERS,
    IDENTIFIER_MAX_LENGTH,
    datetime_from_iso,
    datetime_to_iso,
    ensure_utc,
    optional_text,
    require_key,
    require_mapping,
    utc_now,
    validate_identifier,
)
from .errors import IdentityValidationError, InvalidEmailError
from .passwords import PasswordPolicy, PasswordViolation

EMAIL_MAX_LENGTH = 254
LOCAL_PART_MAX_LENGTH = 64
DOMAIN_MAX_LENGTH = 253
DISPLAY_NAME_MAX_LENGTH = 128
SESSION_ID_MAX_LENGTH = 256
USER_AGENT_MAX_LENGTH = 512

_EMAIL_LOCAL_PATTERN = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$"
)
_DOMAIN_LABEL_PATTERN = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
_TLD_PATTERN = re.compile(r"^[A-Za-z]{2,63}$")
_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class UserStatus(StrEnum):
    """Lifecycle status of a user account."""

    ACTIVE = "active"
    DISABLED = "disabled"
    PENDING = "pending"


class InvitationStatus(StrEnum):
    """Lifecycle status of an invitation."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    EXPIRED = "expired"
    REVOKED = "revoked"


class FingerprintPolicy(StrEnum):
    """How session binding reacts to IP or user-agent mismatches."""

    ALLOW = "allow"
    WARN = "warn"
    REJECT = "reject"


def validate_display_name(value: object) -> str:
    """Validate and trim a user display name."""

    if not isinstance(value, str):
        raise IdentityValidationError(
            "display_name must be a string",
            details={"field": "display_name", "value_type": type(value).__name__},
        )
    normalized = value.strip()
    if not normalized:
        raise IdentityValidationError(
            "display_name must not be empty",
            details={"field": "display_name"},
        )
    if len(normalized) > DISPLAY_NAME_MAX_LENGTH:
        raise IdentityValidationError(
            f"display_name exceeds {DISPLAY_NAME_MAX_LENGTH} characters",
            details={"field": "display_name", "max_length": DISPLAY_NAME_MAX_LENGTH},
        )
    if any(char in CONTROL_CHARACTERS for char in normalized):
        raise IdentityValidationError(
            "display_name must not contain control characters",
            details={"field": "display_name"},
        )
    return normalized


def normalize_email(value: object) -> str:
    """Normalize and validate an email address.

    The result is Unicode NFC-normalized, trimmed, and lower-cased. The local
    part and domain are validated with pragmatic ASCII rules that reject
    whitespace, control characters, missing dots, and malformed labels.
    """

    if not isinstance(value, str):
        raise InvalidEmailError(value, reason="not_string")
    if any(char in CONTROL_CHARACTERS for char in value):
        raise InvalidEmailError(value, reason="control_character")
    normalized = unicodedata.normalize("NFC", value.strip()).lower()
    if not normalized:
        raise InvalidEmailError(value, reason="empty")
    if len(normalized) > EMAIL_MAX_LENGTH:
        raise InvalidEmailError(value, reason="too_long")
    if any(char.isspace() for char in normalized):
        raise InvalidEmailError(value, reason="whitespace")
    if normalized.count("@") != 1:
        raise InvalidEmailError(value, reason="invalid_format")
    local_part, domain = normalized.split("@", 1)
    if not local_part:
        raise InvalidEmailError(value, reason="missing_local_part")
    if len(local_part) > LOCAL_PART_MAX_LENGTH:
        raise InvalidEmailError(value, reason="local_part_too_long")
    if not domain:
        raise InvalidEmailError(value, reason="missing_domain")
    if len(domain) > DOMAIN_MAX_LENGTH:
        raise InvalidEmailError(value, reason="domain_too_long")
    if not local_part.isascii() or not domain.isascii():
        raise InvalidEmailError(value, reason="non_ascii")
    if _EMAIL_LOCAL_PATTERN.fullmatch(local_part) is None:
        raise InvalidEmailError(value, reason="invalid_local_part")
    labels = domain.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        raise InvalidEmailError(value, reason="invalid_domain")
    if any(_DOMAIN_LABEL_PATTERN.fullmatch(label) is None for label in labels):
        raise InvalidEmailError(value, reason="invalid_domain")
    if _TLD_PATTERN.fullmatch(labels[-1]) is None:
        raise InvalidEmailError(value, reason="invalid_tld")
    return normalized


def is_sha256_hex(value: object) -> bool:
    """Return whether *value* is a lowercase 64-character SHA-256 digest."""

    return isinstance(value, str) and _SHA256_HEX_PATTERN.fullmatch(value) is not None


def coerce_user_status(value: object) -> UserStatus:
    """Validate and coerce a user status."""

    if isinstance(value, UserStatus):
        return value
    if isinstance(value, str):
        try:
            return UserStatus(value)
        except ValueError as exc:
            raise IdentityValidationError(
                "status must be one of: active, disabled, pending",
                details={"field": "status"},
            ) from exc
    raise IdentityValidationError(
        "status must be a UserStatus or string",
        details={"field": "status", "value_type": type(value).__name__},
    )


def coerce_invitation_status(value: object) -> InvitationStatus:
    """Validate and coerce an invitation status."""

    if isinstance(value, InvitationStatus):
        return value
    if isinstance(value, str):
        try:
            return InvitationStatus(value)
        except ValueError as exc:
            raise IdentityValidationError(
                "status must be one of: pending, accepted, expired, revoked",
                details={"field": "status"},
            ) from exc
    raise IdentityValidationError(
        "status must be an InvitationStatus or string",
        details={"field": "status", "value_type": type(value).__name__},
    )


def coerce_fingerprint_policy(value: object) -> FingerprintPolicy:
    """Validate and coerce a session fingerprint policy."""

    if isinstance(value, FingerprintPolicy):
        return value
    if isinstance(value, str):
        try:
            return FingerprintPolicy(value)
        except ValueError as exc:
            raise IdentityValidationError(
                "fingerprint_policy must be one of: allow, warn, reject",
                details={"field": "fingerprint_policy"},
            ) from exc
    raise IdentityValidationError(
        "fingerprint_policy must be a FingerprintPolicy or string",
        details={"field": "fingerprint_policy", "value_type": type(value).__name__},
    )


@dataclass(frozen=True)
class User:
    """An immutable user identity record."""

    id: str
    email: str
    display_name: str
    status: UserStatus = UserStatus.ACTIVE
    created_at: datetime = field(default_factory=utc_now)
    last_login_at: datetime | None = None
    failed_login_count: int = 0
    locked_until: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_identifier(self.id, field_name="id"))
        object.__setattr__(self, "email", normalize_email(self.email))
        object.__setattr__(
            self,
            "display_name",
            validate_display_name(self.display_name),
        )
        object.__setattr__(self, "status", coerce_user_status(self.status))
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="created_at"),
        )
        if self.last_login_at is not None:
            object.__setattr__(
                self,
                "last_login_at",
                ensure_utc(self.last_login_at, field_name="last_login_at"),
            )
        if self.locked_until is not None:
            object.__setattr__(
                self,
                "locked_until",
                ensure_utc(self.locked_until, field_name="locked_until"),
            )
        if (
            isinstance(self.failed_login_count, bool)
            or not isinstance(self.failed_login_count, int)
            or self.failed_login_count < 0
        ):
            raise IdentityValidationError(
                "failed_login_count must be a non-negative integer",
                details={"field": "failed_login_count"},
            )

    @property
    def is_active(self) -> bool:
        return self.status is UserStatus.ACTIVE

    def is_locked(self, now: datetime | None = None) -> bool:
        if self.locked_until is None:
            return False
        current = ensure_utc(now if now is not None else utc_now(), field_name="now")
        return current < self.locked_until

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "email": self.email, "display_name": self.display_name,
                "status": self.status.value, "created_at": self.created_at.isoformat(),
                "last_login_at": datetime_to_iso(self.last_login_at),
                "failed_login_count": self.failed_login_count,
                "locked_until": datetime_to_iso(self.locked_until)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> User:
        m = require_mapping(data, field_name="user")
        return cls(
            id=require_key(m, "id", field_name="user"),
            email=require_key(m, "email", field_name="user"),
            display_name=require_key(m, "display_name", field_name="user"),
            status=m.get("status", UserStatus.ACTIVE.value),
            created_at=datetime_from_iso(require_key(m, "created_at", field_name="user"), field_name="created_at", required=True),
            last_login_at=datetime_from_iso(m.get("last_login_at"), field_name="last_login_at"),
            failed_login_count=m.get("failed_login_count", 0),
            locked_until=datetime_from_iso(m.get("locked_until"), field_name="locked_until"),
        )


@dataclass(frozen=True)
class Session:
    """An immutable session record with idle and absolute expiry."""

    id: str
    user_id: str
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    ip: str | None = None
    user_agent: str | None = None
    revoked: bool = False
    absolute_expires_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            validate_identifier(self.id, field_name="id", max_length=SESSION_ID_MAX_LENGTH),
        )
        object.__setattr__(
            self,
            "user_id",
            validate_identifier(self.user_id, field_name="user_id"),
        )
        created_at = ensure_utc(self.created_at, field_name="created_at")
        expires_at = ensure_utc(self.expires_at, field_name="expires_at")
        last_seen_at = ensure_utc(self.last_seen_at, field_name="last_seen_at")
        if expires_at < created_at:
            raise IdentityValidationError(
                "expires_at must not be before created_at",
                details={"field": "expires_at"},
            )
        absolute = (
            ensure_utc(self.absolute_expires_at, field_name="absolute_expires_at")
            if self.absolute_expires_at is not None
            else None
        )
        if absolute is not None and absolute < created_at:
            raise IdentityValidationError(
                "absolute_expires_at must not be before created_at",
                details={"field": "absolute_expires_at"},
            )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "expires_at", expires_at)
        object.__setattr__(self, "last_seen_at", last_seen_at)
        object.__setattr__(self, "absolute_expires_at", absolute)
        object.__setattr__(
            self,
            "ip",
            optional_text(self.ip, field_name="ip", max_length=128),
        )
        object.__setattr__(
            self,
            "user_agent",
            optional_text(
                self.user_agent,
                field_name="user_agent",
                max_length=USER_AGENT_MAX_LENGTH,
            ),
        )
        if not isinstance(self.revoked, bool):
            raise IdentityValidationError(
                "revoked must be a boolean",
                details={"field": "revoked"},
            )

    def is_active(self, now: datetime | None = None) -> bool:
        if self.revoked:
            return False
        current = ensure_utc(now if now is not None else utc_now(), field_name="now")
        if current >= self.expires_at:
            return False
        if self.absolute_expires_at is not None and current >= self.absolute_expires_at:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "user_id": self.user_id,
                "created_at": self.created_at.isoformat(), "expires_at": self.expires_at.isoformat(),
                "last_seen_at": self.last_seen_at.isoformat(), "ip": self.ip,
                "user_agent": self.user_agent, "revoked": self.revoked,
                "absolute_expires_at": datetime_to_iso(self.absolute_expires_at)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Session:
        m = require_mapping(data, field_name="session")
        return cls(
            id=require_key(m, "id", field_name="session"),
            user_id=require_key(m, "user_id", field_name="session"),
            created_at=datetime_from_iso(require_key(m, "created_at", field_name="session"), field_name="created_at", required=True),
            expires_at=datetime_from_iso(require_key(m, "expires_at", field_name="session"), field_name="expires_at", required=True),
            last_seen_at=datetime_from_iso(require_key(m, "last_seen_at", field_name="session"), field_name="last_seen_at", required=True),
            ip=m.get("ip"), user_agent=m.get("user_agent"), revoked=m.get("revoked", False),
            absolute_expires_at=datetime_from_iso(m.get("absolute_expires_at"), field_name="absolute_expires_at"),
        )


@dataclass(frozen=True)
class Invitation:
    """An immutable invitation storing only a SHA-256 token hash."""

    id: str
    email: str
    tenant_id: str
    role: str
    token_hash: str
    invited_by: str
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None = None
    status: InvitationStatus = InvitationStatus.PENDING
    resend_count: int = 0
    last_resent_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_identifier(self.id, field_name="id"))
        object.__setattr__(self, "email", normalize_email(self.email))
        object.__setattr__(
            self,
            "tenant_id",
            validate_identifier(self.tenant_id, field_name="tenant_id"),
        )
        object.__setattr__(self, "role", validate_identifier(self.role, field_name="role"))
        object.__setattr__(
            self,
            "invited_by",
            validate_identifier(self.invited_by, field_name="invited_by"),
        )
        if not is_sha256_hex(self.token_hash):
            raise IdentityValidationError(
                "token_hash must be a lowercase SHA-256 hex digest",
                details={"field": "token_hash", "reason": "invalid_token_hash"},
            )
        created_at = ensure_utc(self.created_at, field_name="created_at")
        expires_at = ensure_utc(self.expires_at, field_name="expires_at")
        if expires_at < created_at:
            raise IdentityValidationError(
                "expires_at must not be before created_at",
                details={"field": "expires_at"},
            )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "expires_at", expires_at)
        accepted_at = (
            ensure_utc(self.accepted_at, field_name="accepted_at")
            if self.accepted_at is not None
            else None
        )
        object.__setattr__(self, "accepted_at", accepted_at)
        last_resent_at = (
            ensure_utc(self.last_resent_at, field_name="last_resent_at")
            if self.last_resent_at is not None
            else None
        )
        object.__setattr__(self, "last_resent_at", last_resent_at)
        status = coerce_invitation_status(self.status)
        if status is InvitationStatus.ACCEPTED and accepted_at is None:
            raise IdentityValidationError(
                "accepted invitations require accepted_at",
                details={"field": "accepted_at"},
            )
        if accepted_at is not None and status is not InvitationStatus.ACCEPTED:
            raise IdentityValidationError(
                "accepted_at is only valid for accepted invitations",
                details={"field": "status"},
            )
        object.__setattr__(self, "status", status)
        if (
            isinstance(self.resend_count, bool)
            or not isinstance(self.resend_count, int)
            or self.resend_count < 0
        ):
            raise IdentityValidationError(
                "resend_count must be a non-negative integer",
                details={"field": "resend_count"},
            )

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.status is InvitationStatus.EXPIRED:
            return True
        if self.status is not InvitationStatus.PENDING:
            return False
        current = ensure_utc(now if now is not None else utc_now(), field_name="now")
        return current >= self.expires_at

    def is_pending(self, now: datetime | None = None) -> bool:
        if self.status is not InvitationStatus.PENDING:
            return False
        current = ensure_utc(now if now is not None else utc_now(), field_name="now")
        return current < self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "email": self.email, "tenant_id": self.tenant_id,
                "role": self.role, "token_hash": self.token_hash, "invited_by": self.invited_by,
                "created_at": self.created_at.isoformat(), "expires_at": self.expires_at.isoformat(),
                "accepted_at": datetime_to_iso(self.accepted_at), "status": self.status.value,
                "resend_count": self.resend_count, "last_resent_at": datetime_to_iso(self.last_resent_at)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Invitation:
        m = require_mapping(data, field_name="invitation")
        return cls(
            id=require_key(m, "id", field_name="invitation"),
            email=require_key(m, "email", field_name="invitation"),
            tenant_id=require_key(m, "tenant_id", field_name="invitation"),
            role=require_key(m, "role", field_name="invitation"),
            token_hash=require_key(m, "token_hash", field_name="invitation"),
            invited_by=require_key(m, "invited_by", field_name="invitation"),
            created_at=datetime_from_iso(require_key(m, "created_at", field_name="invitation"), field_name="created_at", required=True),
            expires_at=datetime_from_iso(require_key(m, "expires_at", field_name="invitation"), field_name="expires_at", required=True),
            accepted_at=datetime_from_iso(m.get("accepted_at"), field_name="accepted_at"),
            status=m.get("status", InvitationStatus.PENDING.value),
            resend_count=m.get("resend_count", 0),
            last_resent_at=datetime_from_iso(m.get("last_resent_at"), field_name="last_resent_at"),
        )


@dataclass(frozen=True)
class IssuedInvitation:
    """An invitation paired with a raw token that is shown exactly once."""

    invitation: Invitation
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.token, str) or not self.token:
            raise IdentityValidationError(
                "invitation token must be a non-empty string",
                details={"field": "token"},
            )


@dataclass(frozen=True)
class LoginAttempt:
    """An immutable authentication attempt audit record."""

    email: str
    succeeded: bool
    attempted_at: datetime
    user_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "email", normalize_email(self.email))
        if not isinstance(self.succeeded, bool):
            raise IdentityValidationError(
                "succeeded must be a boolean",
                details={"field": "succeeded"},
            )
        object.__setattr__(
            self,
            "attempted_at",
            ensure_utc(self.attempted_at, field_name="attempted_at"),
        )
        if self.user_id is not None:
            object.__setattr__(
                self,
                "user_id",
                validate_identifier(self.user_id, field_name="user_id"),
            )
        object.__setattr__(
            self,
            "ip",
            optional_text(self.ip, field_name="ip", max_length=128),
        )
        object.__setattr__(
            self,
            "user_agent",
            optional_text(
                self.user_agent,
                field_name="user_agent",
                max_length=USER_AGENT_MAX_LENGTH,
            ),
        )
        if self.reason is not None:
            object.__setattr__(
                self,
                "reason",
                optional_text(self.reason, field_name="reason", max_length=64),
            )

    def to_dict(self) -> dict[str, Any]:
        return {"email": self.email, "succeeded": self.succeeded,
                "attempted_at": self.attempted_at.isoformat(), "user_id": self.user_id,
                "ip": self.ip, "user_agent": self.user_agent, "reason": self.reason}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LoginAttempt:
        m = require_mapping(data, field_name="login_attempt")
        return cls(
            email=require_key(m, "email", field_name="login_attempt"),
            succeeded=require_key(m, "succeeded", field_name="login_attempt"),
            attempted_at=datetime_from_iso(require_key(m, "attempted_at", field_name="login_attempt"), field_name="attempted_at", required=True),
            user_id=m.get("user_id"), ip=m.get("ip"),
            user_agent=m.get("user_agent"), reason=m.get("reason"),
        )


__all__ = [
    "DISPLAY_NAME_MAX_LENGTH",
    "DOMAIN_MAX_LENGTH",
    "EMAIL_MAX_LENGTH",
    "IDENTIFIER_MAX_LENGTH",
    "LOCAL_PART_MAX_LENGTH",
    "SESSION_ID_MAX_LENGTH",
    "USER_AGENT_MAX_LENGTH",
    "FingerprintPolicy",
    "Invitation",
    "InvitationStatus",
    "IssuedInvitation",
    "LoginAttempt",
    "PasswordPolicy",
    "PasswordViolation",
    "Session",
    "User",
    "UserStatus",
    "coerce_fingerprint_policy",
    "coerce_invitation_status",
    "coerce_user_status",
    "ensure_utc",
    "is_sha256_hex",
    "normalize_email",
    "utc_now",
    "validate_display_name",
    "validate_identifier",
]

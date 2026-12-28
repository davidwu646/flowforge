"""Immutable multi-tenancy models, roles, permissions, and quotas."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType

from .errors import TenancyValidationError

DEFAULT_MAX_WORKFLOWS = 100
DEFAULT_MAX_CONCURRENT_RUNS = 10
MAX_NAME_LENGTH = 128
MAX_IDENTIFIER_LENGTH = 128
MAX_SLUG_LENGTH = 64
MIN_INVITATION_TOKEN_LENGTH = 32
MAX_INVITATION_TOKEN_LENGTH = 256

_WORKSPACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+\-]{0,127}$")
_SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_INVITATION_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}


class Role(StrEnum):
    """Workspace membership roles ordered from least to most privileged."""

    VIEWER = "viewer"
    EDITOR = "editor"
    ADMIN = "admin"
    OWNER = "owner"


class Permission(StrEnum):
    """Fine-grained permissions granted through the workspace role matrix."""

    WORKSPACE_READ = "workspace:read"
    WORKSPACE_WRITE = "workspace:write"
    WORKSPACE_DELETE = "workspace:delete"
    MEMBERS_READ = "members:read"
    MEMBERS_WRITE = "members:write"
    WORKFLOWS_READ = "workflows:read"
    WORKFLOWS_WRITE = "workflows:write"
    WORKFLOWS_DELETE = "workflows:delete"
    RUNS_READ = "runs:read"
    RUNS_EXECUTE = "runs:execute"
    RUNS_CANCEL = "runs:cancel"


class InvitationStatus(StrEnum):
    """Lifecycle state of a workspace invitation."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REVOKED = "revoked"
    EXPIRED = "expired"


_VIEWER_PERMISSIONS = frozenset(
    {
        Permission.WORKSPACE_READ,
        Permission.MEMBERS_READ,
        Permission.WORKFLOWS_READ,
        Permission.RUNS_READ,
    }
)
_EDITOR_PERMISSIONS = _VIEWER_PERMISSIONS | frozenset(
    {
        Permission.WORKFLOWS_WRITE,
        Permission.RUNS_EXECUTE,
        Permission.RUNS_CANCEL,
    }
)
_ADMIN_PERMISSIONS = _EDITOR_PERMISSIONS | frozenset(
    {
        Permission.WORKSPACE_WRITE,
        Permission.MEMBERS_WRITE,
        Permission.WORKFLOWS_DELETE,
    }
)
_OWNER_PERMISSIONS = _ADMIN_PERMISSIONS | frozenset({Permission.WORKSPACE_DELETE})

ROLE_PERMISSIONS: Mapping[Role, frozenset[Permission]] = MappingProxyType(
    {
        Role.VIEWER: _VIEWER_PERMISSIONS,
        Role.EDITOR: _EDITOR_PERMISSIONS,
        Role.ADMIN: _ADMIN_PERMISSIONS,
        Role.OWNER: _OWNER_PERMISSIONS,
    }
)


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise TenancyValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def coerce_role(value: object) -> Role:
    """Validate and coerce a role name or enum value."""

    if isinstance(value, Role):
        return value
    if isinstance(value, str):
        try:
            return Role(value)
        except ValueError as exc:
            raise TenancyValidationError(
                "role must be one of: owner, admin, editor, viewer",
                details={"field": "role"},
            ) from exc
    raise TenancyValidationError(
        "role must be a Role or string",
        details={"field": "role", "value_type": type(value).__name__},
    )


def coerce_permission(value: object) -> Permission:
    """Validate and coerce a workspace permission."""

    if isinstance(value, Permission):
        return value
    if isinstance(value, str):
        try:
            return Permission(value)
        except ValueError as exc:
            raise TenancyValidationError(
                "permission is not recognized",
                details={"field": "permission"},
            ) from exc
    raise TenancyValidationError(
        "permission must be a Permission or string",
        details={"field": "permission", "value_type": type(value).__name__},
    )


def role_permissions(role: Role | str) -> frozenset[Permission]:
    """Return the immutable permission set granted to *role*."""

    return ROLE_PERMISSIONS[coerce_role(role)]


def role_allows(role: Role | str, permission: Permission | str) -> bool:
    """Return whether *role* grants *permission*."""

    return coerce_permission(permission) in role_permissions(role)


def validate_workspace_id(value: object) -> str:
    """Validate a workspace identifier without echoing unsafe input."""

    if not isinstance(value, str) or _WORKSPACE_ID_PATTERN.fullmatch(value) is None:
        raise TenancyValidationError(
            "workspace_id must be 1-64 characters and start with an alphanumeric",
            details={"field": "workspace_id", "value_type": type(value).__name__},
        )
    return value


def validate_identifier(value: object, *, field_name: str) -> str:
    """Validate a principal or invitation identifier without echoing its value."""

    if not isinstance(value, str) or _IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise TenancyValidationError(
            f"{field_name} is not a valid identifier",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def validate_slug(value: object) -> str:
    """Validate a lower-case workspace slug."""

    if not isinstance(value, str) or _SLUG_PATTERN.fullmatch(value) is None:
        raise TenancyValidationError(
            "slug must contain lowercase letters, digits, and internal hyphens",
            details={"field": "slug", "value_type": type(value).__name__},
        )
    return value


def validate_display_name(value: object, *, field_name: str = "name") -> str:
    """Validate a human-readable workspace name."""

    if not isinstance(value, str):
        raise TenancyValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    normalized = value.strip()
    if not normalized or len(normalized) > MAX_NAME_LENGTH:
        raise TenancyValidationError(
            f"{field_name} must be 1-{MAX_NAME_LENGTH} characters",
            details={"field": field_name, "length": len(normalized)},
        )
    if any(character in _CONTROL_CHARACTERS for character in normalized):
        raise TenancyValidationError(
            f"{field_name} contains unsupported control characters",
            details={"field": field_name},
        )
    return normalized


def slugify_workspace_name(name: str) -> str:
    """Derive an ASCII slug from a workspace name."""

    ascii_name = name.casefold().encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")
    return (slug[:MAX_SLUG_LENGTH].rstrip("-") or "workspace")


def validate_invitation_token(token: object) -> str:
    """Validate a high-entropy invitation token without echoing it."""

    if not isinstance(token, str) or _INVITATION_TOKEN_PATTERN.fullmatch(token) is None:
        raise TenancyValidationError(
            "invitation token is malformed",
            details={
                "field": "token",
                "value_type": type(token).__name__,
            },
        )
    return token


def hash_invitation_token(token: str) -> str:
    """Return the lowercase SHA-256 digest stored for an invitation token."""

    validated = validate_invitation_token(token)
    return hashlib.sha256(validated.encode("utf-8")).hexdigest()


def _validate_token_hash(value: object) -> str:
    if not isinstance(value, str) or _SHA256_PATTERN.fullmatch(value) is None:
        raise TenancyValidationError(
            "invitation token_hash must be a lowercase SHA-256 digest",
            details={"field": "token_hash"},
        )
    return value


def _validate_quota_limit(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TenancyValidationError(
            f"{field_name} must be a non-negative integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


@dataclass(frozen=True, slots=True)
class Workspace:
    """Immutable tenant boundary owning workflows, runs, and memberships."""

    workspace_id: str
    name: str
    slug: str
    owner_id: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        validate_workspace_id(self.workspace_id)
        object.__setattr__(self, "name", validate_display_name(self.name))
        validate_slug(self.slug)
        validate_identifier(self.owner_id, field_name="owner_id")
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="Workspace.created_at"),
        )


@dataclass(frozen=True, slots=True)
class Membership:
    """Immutable principal-to-workspace role assignment."""

    workspace_id: str
    principal_id: str
    role: Role
    joined_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        validate_workspace_id(self.workspace_id)
        validate_identifier(self.principal_id, field_name="principal_id")
        object.__setattr__(self, "role", coerce_role(self.role))
        object.__setattr__(
            self,
            "joined_at",
            ensure_utc(self.joined_at, field_name="Membership.joined_at"),
        )

    @property
    def permissions(self) -> frozenset[Permission]:
        """Return the permissions granted by this membership role."""

        return role_permissions(self.role)

    def has_permission(self, permission: Permission | str) -> bool:
        """Return whether this membership satisfies *permission*."""

        return role_allows(self.role, permission)


@dataclass(frozen=True, slots=True)
class WorkspaceQuota:
    """Immutable per-workspace workflow and concurrent-run limits."""

    workspace_id: str
    max_workflows: int = DEFAULT_MAX_WORKFLOWS
    max_concurrent_runs: int = DEFAULT_MAX_CONCURRENT_RUNS

    def __post_init__(self) -> None:
        validate_workspace_id(self.workspace_id)
        object.__setattr__(
            self,
            "max_workflows",
            _validate_quota_limit(self.max_workflows, field_name="max_workflows"),
        )
        object.__setattr__(
            self,
            "max_concurrent_runs",
            _validate_quota_limit(
                self.max_concurrent_runs,
                field_name="max_concurrent_runs",
            ),
        )


@dataclass(frozen=True, slots=True)
class Invitation:
    """Stored invitation metadata containing only a hashed bearer token."""

    invitation_id: str
    workspace_id: str
    invitee_id: str
    role: Role
    token_hash: str = field(repr=False)
    invited_by: str
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None = None
    accepted_by: str | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.invitation_id, field_name="invitation_id")
        validate_workspace_id(self.workspace_id)
        validate_identifier(self.invitee_id, field_name="invitee_id")
        object.__setattr__(self, "role", coerce_role(self.role))
        _validate_token_hash(self.token_hash)
        validate_identifier(self.invited_by, field_name="invited_by")
        created_at = ensure_utc(self.created_at, field_name="Invitation.created_at")
        expires_at = ensure_utc(self.expires_at, field_name="Invitation.expires_at")
        if expires_at <= created_at:
            raise TenancyValidationError(
                "Invitation.expires_at must be later than created_at",
                details={"field": "expires_at"},
            )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "expires_at", expires_at)
        accepted_at = (
            ensure_utc(self.accepted_at, field_name="Invitation.accepted_at")
            if self.accepted_at is not None
            else None
        )
        revoked_at = (
            ensure_utc(self.revoked_at, field_name="Invitation.revoked_at")
            if self.revoked_at is not None
            else None
        )
        if (accepted_at is None) != (self.accepted_by is None):
            raise TenancyValidationError(
                "Invitation.accepted_at and accepted_by must be set together",
                details={"field": "accepted_at"},
            )
        if accepted_at is not None and self.accepted_by is not None:
            validate_identifier(self.accepted_by, field_name="accepted_by")
        if accepted_at is not None and accepted_at < created_at:
            raise TenancyValidationError(
                "Invitation.accepted_at must not precede created_at",
                details={"field": "accepted_at"},
            )
        if revoked_at is not None and revoked_at < created_at:
            raise TenancyValidationError(
                "Invitation.revoked_at must not precede created_at",
                details={"field": "revoked_at"},
            )
        if accepted_at is not None and revoked_at is not None:
            raise TenancyValidationError(
                "Invitation cannot be both accepted and revoked",
                details={"field": "revoked_at"},
            )
        object.__setattr__(self, "accepted_at", accepted_at)
        object.__setattr__(self, "revoked_at", revoked_at)

    def status(self, now: datetime | None = None) -> InvitationStatus:
        """Return the lifecycle status at *now* (defaults to the current UTC time)."""

        if self.revoked_at is not None:
            return InvitationStatus.REVOKED
        if self.accepted_at is not None:
            return InvitationStatus.ACCEPTED
        current = ensure_utc(utc_now() if now is None else now, field_name="now")
        if current >= self.expires_at:
            return InvitationStatus.EXPIRED
        return InvitationStatus.PENDING

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return whether this invitation is expired and not already consumed."""

        return self.status(now) == InvitationStatus.EXPIRED


@dataclass(frozen=True, slots=True)
class IssuedInvitation:
    """Invitation metadata plus the one-time plaintext token.

    The token is excluded from ``repr`` and is never persisted by the service.
    """

    invitation: Invitation
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        validated = validate_invitation_token(self.token)
        if hash_invitation_token(validated) != self.invitation.token_hash:
            raise TenancyValidationError(
                "invitation token does not match the stored token hash",
                details={"field": "token"},
            )


__all__ = [
    "DEFAULT_MAX_CONCURRENT_RUNS",
    "DEFAULT_MAX_WORKFLOWS",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_INVITATION_TOKEN_LENGTH",
    "MAX_NAME_LENGTH",
    "MAX_SLUG_LENGTH",
    "MIN_INVITATION_TOKEN_LENGTH",
    "ROLE_PERMISSIONS",
    "Invitation",
    "InvitationStatus",
    "IssuedInvitation",
    "Membership",
    "Permission",
    "Role",
    "Workspace",
    "WorkspaceQuota",
    "coerce_permission",
    "coerce_role",
    "ensure_utc",
    "hash_invitation_token",
    "role_allows",
    "role_permissions",
    "slugify_workspace_name",
    "utc_now",
    "validate_display_name",
    "validate_identifier",
    "validate_invitation_token",
    "validate_slug",
    "validate_workspace_id",
]
